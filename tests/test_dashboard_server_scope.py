"""Dashboard pages show the server picked in the selector, and only that one.

Every page accepted `?server=` and drew the selector from it, but none of
the SQL behind the pages and partials filtered by it: "latest snapshot"
reads took the newest snapshot of any server, and window reads mixed all
servers together. With two servers the Locks page of one showed the other's
lock waits, and the To-Do page listed both servers' slow queries.

Each server here has its own rows, tagged with its own word, in every table
a page reads. Server B's rows are the newest, so a read that ignores the
server shows B's data on A's pages.
"""

import html
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import config as config_module

A, B = "srv-a", "srv-b"
TAG = {A: "zalpha", B: "zbravo"}
NOW = datetime.now(timezone.utc).replace(tzinfo=None)


def _ts(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f")


def _seed(conn, sid, latest, threads, connected):
    """One server's rows; `latest` is how many minutes ago its newest
    snapshots were taken."""
    t = TAG[sid]
    now = _ts(latest)
    ins = lambda table, cols, vals: conn.execute(  # noqa: E731
        f"INSERT INTO {table} (server_id, {cols}) VALUES (?{', ?' * len(vals)})", (sid, *vals))
    for i in range(threads):
        ins("processlist_snapshots", "snapshot_time, pid, command, time_sec", (now, i, "Query", 1))
    ins("lock_wait_snapshots", "snapshot_time, waiting_pid, waiting_query, wait_seconds, "
        "blocking_pid, blocking_query", (now, 11, f"SELECT {t}_lock", 45, 12, f"UPDATE {t}_blk"))
    ins("transaction_snapshots", "snapshot_time, trx_id, trx_state, age_sec, pid, trx_query",
        (now, "t1", "RUNNING", 200, 13, f"UPDATE {t}_trx SET a = 1"))
    ins("metadata_lock_snapshots", "snapshot_time, object_schema, object_name, lock_type, "
        "lock_status", (now, "shop", f"{t}_mdl", "EXCLUSIVE", "PENDING"))
    ins("ddl_changes", "detected_at, table_schema, table_name, change_type, old_ddl, new_ddl",
        (now, "shop", f"{t}_ddl", "index", "CREATE TABLE a (x int)", "CREATE TABLE a (x int, KEY k (x))"))
    ins("schema_snapshots", "snapshot_time, table_schema, table_name, schema_hash, index_hash, "
        "create_stmt, table_rows, data_mb, index_mb",
        (now, "shop", f"{t}_tbl", "h", "i", "CREATE TABLE t (a int)", 1000, 50.0, 5.0))
    ins("unused_index_snapshots", "snapshot_time, object_schema, table_name, index_name",
        (now, "shop", "orders", f"{t}_unused"))
    ins("redundant_index_snapshots", "snapshot_time, table_schema, table_name, "
        "redundant_index_name, dominant_index_name, sql_drop_index",
        (now, "shop", "orders", f"{t}_redundant", "PRIMARY", f"ALTER TABLE orders DROP INDEX {t}_redundant"))
    ins("wait_event_snapshots", "snapshot_time, event_name, count_star, total_wait_sec, "
        "avg_wait_sec", (now, f"wait/io/{t}_event", 10, 5.0, 0.5))
    for _ in range(3):
        ins("slow_query_log", "snapshot_time, query_time_sec, sql_text", (now, 2.0, f"SELECT {t}_slow"))
    ins("table_io_snapshots", "snapshot_time, object_schema, table_name, count_read, count_write, "
        "total_io_sec", (now, "shop", f"{t}_io", 1000, 10, 3.0))
    ins("global_status_snapshots", "snapshot_time, variable_name, raw_value",
        (now, "Threads_connected", connected))
    ins("global_status_snapshots", "snapshot_time, variable_name, raw_value",
        (now, "Threads_running", threads))
    ins("global_variable_snapshots", "snapshot_time, variable_name, variable_value",
        (now, "max_connections", "100"))
    # A slow query of its own, and a digest both servers run: cumulative
    # counters, two snapshots each in the last hour.
    base = 1_000 if sid == A else 5_000
    step = 100 if sid == A else 900
    for digest, text, sample in ((f"dg_{t}", f"SELECT * FROM {t}_q WHERE id = ?", None),
                                 ("shared", "SELECT * FROM orders WHERE id = ?",
                                  f"SELECT * FROM orders WHERE id = 1 AND {t}_sample = 1")):
        for m, execs in ((latest + 50, base), (latest, base + step)):
            ins("query_digest_snapshots", "snapshot_time, digest, digest_text, query_sample_text, "
                "schema_name, exec_count, total_time_sec, avg_time_sec, rows_examined, rows_sent, "
                "full_scans, no_index_used, last_seen",
                (_ts(m), digest, text, sample, "shop", execs, execs * 2.0, 2.0, execs * 1000,
                 execs, execs, execs, _ts(m)))
    conn.commit()


@pytest.fixture
def client(mon_db):
    conn, db_path = mon_db
    _seed(conn, A, latest=2, threads=2, connected=10)
    _seed(conn, B, latest=1, threads=7, connected=95)
    server = {"environment": "production", "host": "127.0.0.1", "port": 3306, "user": "x",
              "password": "x", "database": "x"}
    config_module._config = {
        # A is listed first, so it is the default server.
        "servers": {A: {**server, "display_name": "Server one", "role": "primary"},
                    B: {**server, "display_name": "Server two", "role": "replica"}},
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "agent": {"enabled": False},
    }
    import config.server_registry as sr
    sr._registry = None
    from api.app import create_app
    yield TestClient(create_app())
    sr._registry = None


PAGES = {
    "/dashboard/locks": ["lock", "trx", "mdl"],
    "/dashboard/partials/current-locks": ["lock"],
    "/dashboard/partials/active-transactions": ["trx"],
    "/dashboard": ["trx", "ddl"],
    "/dashboard/partials/active-alerts": ["lock", "trx", "ddl"],
    "/dashboard/queries?range=1h": ["q"],
    "/dashboard/schema": ["ddl", "tbl", "unused", "redundant"],
    "/dashboard/server": ["event"],
    "/dashboard/todo": ["lock", "trx", "ddl", "q", "unused", "redundant", "tbl", "io", "slow"],
    "/dashboard/partials/query-detail/shared": ["sample"],
}


def _get(client, url, sid):
    if sid is not None:
        url += ("&" if "?" in url else "?") + f"server={sid}"
    resp = client.get(url)
    assert resp.status_code == 200, (url, resp.text[:300])
    return html.unescape(resp.text)


@pytest.mark.parametrize("url", list(PAGES))
@pytest.mark.parametrize("sid", [A, B, None], ids=["server-a", "server-b", "default"])
def test_page_shows_only_the_selected_server(client, url, sid):
    page = _get(client, url, sid)
    own, other = (TAG[sid or A], TAG[B if (sid or A) == A else A])
    missing = [f"{own}_{m}" for m in PAGES[url] if f"{own}_{m}" not in page]
    assert not missing, f"{url}: the selected server's rows are missing: {missing}"
    leaked = sorted(set(re.findall(rf"{other}_\w+", page)))
    assert not leaked, f"{url}: another server's rows are shown: {leaked}"


@pytest.mark.parametrize("sid,threads", [(A, 2), (B, 7), (None, 2)])
def test_health_bar_counts_the_selected_servers_threads(client, sid, threads):
    page = _get(client, "/dashboard/partials/health-bar", sid)
    assert re.search(rf"Threads: <strong[^>]*>{threads}</strong>", page)


def test_connection_emergency_is_per_server(client):
    assert "near max" not in _get(client, "/dashboard/todo", A)
    assert "Connections 95/100" in _get(client, "/dashboard/todo", B)


@pytest.mark.parametrize("sid,execs", [(A, 100), (B, 900), (None, 100)])
def test_query_detail_and_frequency_count_the_selected_server(client, sid, execs):
    page = _get(client, "/dashboard/partials/query-detail/shared", sid)
    assert re.search(rf"Total execs: <strong[^>]*>{execs:,}</strong>", page)
    qs = f"?range=24h&server={sid}" if sid else "?range=24h"
    rows = client.get(f"/api/v1/queries/shared/frequency{qs}").json()
    assert sum(r["execs"] for r in rows) == execs


@pytest.mark.parametrize("url", ["/dashboard", "/dashboard/locks", "/dashboard/queries?range=1h",
                                 "/dashboard/schema", "/dashboard/server", "/dashboard/todo"])
def test_page_links_and_refreshes_keep_the_server(client, url):
    page = client.get(url + ("&" if "?" in url else "?") + f"server={B}").text
    # HTMX refreshes, in-page links and chart fetches stay on server B.
    for target in re.findall(r'hx-get="([^"]*)"', page):
        assert f"server={B}" in html.unescape(target), target
    for target in re.findall(r'href="(/dashboard/[a-z]+\?[^"]*)"', page):
        assert f"server={B}" in html.unescape(target), target
    assert f'SeeQL.server = "{B}"' in page


def test_query_detail_chart_fetch_keeps_the_server(client):
    page = client.get(f"/dashboard/partials/query-detail/shared?server={B}").text
    script = re.search(r"<script>(.*?)</script>", page, re.DOTALL).group(1)
    assert "SeeQL.withServer(" in script
