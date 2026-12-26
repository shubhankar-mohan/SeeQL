"""Dashboard pages mask literal values in the SQL they display.

The Locks page, the current-locks and active-transactions partials, the
active-alerts partial, the To-Do page and the query detail showed statement
text exactly as captured: lock waits, open transactions, slow-log samples
and performance_schema's query samples carry the workload's values, so
emails, passwords and card numbers appeared on every page view.

Displayed SQL now goes through agent.redact.redact_sql (strings, numbers,
comments and emails masked; keywords and identifiers kept) unless
`dashboard.show_sql_literals: true`. Statements the dashboard builds for the
operator to copy and run (KILL, ALTER TABLE ... ADD INDEX / PRIMARY KEY)
keep their identifiers and ids.
"""

import html
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import config as config_module

SID = "srv-1"
NOW = datetime.now(timezone.utc).replace(tzinfo=None)
PII = ["hunter2", "priya.sharma@example.com", "4111 1111 1111 1111", "98765"]
WAITING = "UPDATE users SET pw = 'hunter2' WHERE email = 'priya.sharma@example.com'"
BLOCKING = "SELECT * FROM cards WHERE num = '4111 1111 1111 1111' /* user=priya.sharma@example.com */"
TRX = "UPDATE accounts SET phone = 9876543210 WHERE pass = \"hunter2\""
SLOW = "SELECT * FROM users WHERE email = 'priya.sharma@example.com' -- hunter2"
SAMPLE = "SELECT * FROM orders_2 WHERE customer_id = 98765 AND note = 'hunter2'"
EXPLAIN = {"query_block": {"table": {
    "table_name": "orders_2", "access_type": "ALL", "rows_examined_per_scan": 5000,
    "attached_condition": "(`shop`.`orders_2`.`note` = 'hunter2')",
    "cost_info": {"read_cost": "1.25"}}}}


def _ts(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f")


def _seed(conn):
    now = _ts(1)
    conn.execute(
        "INSERT INTO lock_wait_snapshots (snapshot_time, server_id, waiting_pid, waiting_query, "
        "wait_seconds, blocking_pid, blocking_query) VALUES (?, ?, 11, ?, 45, 12345, ?)",
        (now, SID, WAITING, BLOCKING))
    conn.execute(
        "INSERT INTO transaction_snapshots (snapshot_time, server_id, trx_id, trx_state, age_sec, "
        "pid, trx_query) VALUES (?, ?, 't1', 'RUNNING', 200, 23456, ?)", (now, SID, TRX))
    for _ in range(3):
        conn.execute("INSERT INTO slow_query_log (snapshot_time, server_id, query_time_sec, "
                     "sql_text) VALUES (?, ?, 2.0, ?)", (now, SID, SLOW))
    conn.execute(
        "INSERT INTO schema_snapshots (snapshot_time, server_id, table_schema, table_name, "
        "schema_hash, index_hash, create_stmt) VALUES (?, ?, 'shop', 't2024_orders', 'h', 'i', "
        "'CREATE TABLE t2024_orders (a int)')", (now, SID))
    for m, execs in ((50, 1000), (1, 1100)):
        conn.execute(
            "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
            "query_sample_text, schema_name, exec_count, total_time_sec, avg_time_sec, "
            "rows_examined, rows_sent, full_scans, no_index_used, last_seen) "
            "VALUES (?, ?, 'dg1', 'SELECT * FROM orders_2 WHERE customer_id = ? AND note = ?', "
            "?, 'shop', ?, ?, 0.5, ?, ?, ?, ?, ?)",
            (_ts(m), SID, SAMPLE, execs, execs * 0.5, execs * 5000, execs, execs, execs, _ts(m)))
    conn.execute(
        "INSERT INTO explain_captures (captured_at, server_id, digest, digest_text, schema_name, "
        "explain_json) VALUES (?, ?, 'dg1', 'x', 'shop', ?)", (now, SID, json.dumps(EXPLAIN)))
    conn.commit()


@pytest.fixture
def make_client(mon_db):
    conn, db_path = mon_db
    _seed(conn)

    def _make(dashboard=None):
        config_module._config = {
            "servers": {SID: {"display_name": "S1", "environment": "production",
                              "role": "primary", "host": "127.0.0.1", "port": 3306,
                              "user": "x", "password": "x", "database": "x"}},
            "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
            "agent": {"enabled": False},
            **({"dashboard": dashboard} if dashboard is not None else {}),
        }
        import config.server_registry as sr
        sr._registry = None
        from api.app import create_app
        return TestClient(create_app())

    yield _make
    import config.server_registry as sr
    sr._registry = None


PAGES = ["/dashboard", "/dashboard/locks", "/dashboard/partials/current-locks",
         "/dashboard/partials/active-transactions", "/dashboard/partials/active-alerts",
         "/dashboard/todo", "/dashboard/partials/query-detail/dg1"]


def _page(client, url):
    resp = client.get(url)
    assert resp.status_code == 200, resp.text[:300]
    return html.unescape(resp.text)


@pytest.mark.parametrize("url", PAGES)
def test_pages_mask_sql_literals_by_default(make_client, url):
    page = _page(make_client(), url)
    shown = [v for v in PII if v in page]
    assert not shown, f"{url} shows literal values: {shown}"


def test_masked_text_keeps_the_statement_shape(make_client):
    client = make_client()
    locks = _page(client, "/dashboard/partials/current-locks")
    assert "UPDATE users SET pw = '?' WHERE email = '?'" in locks
    assert "SELECT * FROM cards WHERE num = '?' /* ? */" in locks
    assert "UPDATE accounts SET phone = ? WHERE pass = '?'" in _page(
        client, "/dashboard/partials/active-transactions")
    assert "SELECT * FROM users WHERE email = '?' -- ?" in _page(client, "/dashboard/todo")
    detail = _page(client, "/dashboard/partials/query-detail/dg1")
    assert "SELECT * FROM orders_2 WHERE customer_id = ? AND note = '?'" in detail
    # EXPLAIN: the condition's literal is masked, the plan itself is not.
    assert "`shop`.`orders_2`.`note` = '?'" in detail
    assert '"read_cost": "1.25"' in detail
    assert "Full table scan on `orders_2`" in detail


def test_copyable_statements_keep_identifiers_and_ids(make_client):
    client = make_client()
    todo = _page(client, "/dashboard/todo")
    assert "KILL 12345;" in todo
    assert "KILL 23456;" in todo
    assert "ALTER TABLE `shop`.`t2024_orders` ADD COLUMN id" in todo
    assert "ALTER TABLE `shop`.`orders_2` ADD INDEX idx_customer_id_note (`customer_id`, `note`);" in todo
    assert "KILL 12345;" in _page(client, "/dashboard/partials/active-alerts")


def test_show_sql_literals_opts_out(make_client):
    client = make_client({"show_sql_literals": True})
    assert WAITING in _page(client, "/dashboard/partials/current-locks")
    assert TRX in _page(client, "/dashboard/partials/active-transactions")
    assert SAMPLE in _page(client, "/dashboard/partials/query-detail/dg1")
