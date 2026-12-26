"""search_slow_log / seeql_search_slow_log match the keyword against the
REDACTED statement text.

The search used to run `sql_text LIKE %keyword%` on the raw statement and
redact only the rows it returned. The SQL shown was masked, but whether a
row came back at all still told the caller whether a literal value (an
email, a phone number) appeared in the slow log: a yes/no oracle on data
redaction is meant to hide. Now a row is returned only when its redacted
text contains the keyword, so a literal can no longer be found, while
table names, columns and query shape still can. The hours window and the
result limit are unchanged.
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config as config_module
from agent import tools
from storage.connection import reset_connections

SCHEMA_SQL_PATH = Path(__file__).parent.parent / "storage" / "schema.sql"


def _iso(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).replace(
        tzinfo=None
    ).isoformat()


ROWS = [
    # (minutes ago, query_time_sec, sql_text)
    (10, 9.0, "SELECT * FROM users WHERE email = 'alice@example.com' AND phone = '5550101'"),
    (20, 8.0, "/* user=bob@example.com */ SELECT id FROM orders WHERE customer_id = 734512"),
    (30, 7.0, "SELECT * FROM t734512_archive WHERE note = \"top secret\""),
    (40, 6.0, "UPDATE users SET last_login = NOW() WHERE id = 42"),
    (60 * 30, 5.0, "SELECT * FROM users WHERE email = 'old@example.com'"),  # 30 h ago
]


@pytest.fixture
def slow_db(tmp_path):
    db_path = tmp_path / "slow.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA_SQL_PATH.read_text())
    conn.executemany(
        "INSERT INTO slow_query_log (snapshot_time, server_id, user, host, query_time_sec, "
        "lock_time_sec, rows_sent, rows_examined, sql_text) "
        "VALUES (?, 'default', 'app', '10.0.0.1', ?, 0, 1, 100, ?)",
        [(_iso(m), qt, sql) for m, qt, sql in ROWS],
    )
    conn.commit()
    conn.close()
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "agent": {},
    }
    reset_connections()
    tools.set_current_server("default")
    yield db_path
    tools.set_current_server(None)
    reset_connections()


def _search(keyword, **kw):
    return tools._tool_search_slow_log({"keyword": keyword, **kw})


def _sqls(result):
    return [e["sql"] for e in result["entries"]]


@pytest.mark.parametrize("literal", [
    "alice@example.com", "alice", "example.com", "5550101",   # quoted string literals
    "bob@example.com", "bob",                                  # inside a comment
    "top secret", "secret",                                     # double-quoted literal
    "42",                                                       # a number literal
])
def test_a_literal_value_cannot_be_found(slow_db, literal):
    result = _search(literal, hours=24)
    assert result["match_count"] == 0, _sqls(result)
    assert result["entries"] == []


def test_a_number_inside_an_identifier_is_still_found(slow_db):
    """734512 is a literal in one statement and part of a table name in
    another: only the table name matches."""
    result = _search("734512", hours=24)
    assert _sqls(result) == ["SELECT * FROM t734512_archive WHERE note = '?'"]


def test_table_and_column_names_are_found(slow_db):
    assert _sqls(_search("users", hours=24)) == [
        "SELECT * FROM users WHERE email = '?' AND phone = '?'",
        "UPDATE users SET last_login = NOW() WHERE id = ?",
    ]
    assert len(_search("customer_id", hours=24)["entries"]) == 1


def test_keyword_matching_the_masked_shape(slow_db):
    """Text that exists only after redaction ('?' placeholders) matches the
    way the caller sees it."""
    assert _sqls(_search("email = '?'", hours=24)) == [
        "SELECT * FROM users WHERE email = '?' AND phone = '?'",
    ]
    assert len(_search("/* ? */", hours=24)["entries"]) == 1


def test_case_insensitive_like_before(slow_db):
    assert len(_search("USERS", hours=24)["entries"]) == 2


def test_hours_window_and_limit_are_kept(slow_db):
    assert len(_search("users", hours=24)["entries"]) == 2
    assert len(_search("users", hours=48)["entries"]) == 3  # the 30 h old row
    limited = _search("users", hours=48, limit=1)
    assert limited["match_count"] == 1
    assert limited["entries"][0]["query_time_sec"] == 9.0  # slowest first
    assert _search("users", hours=10_000)["hours"] == 168


def test_without_redaction_the_raw_text_is_searched(slow_db):
    """agent.redact_sql_literals: false shows raw SQL anyway, so searching
    it hides nothing."""
    config_module._config["agent"]["redact_sql_literals"] = False
    result = _search("alice@example.com", hours=24)
    assert result["match_count"] == 1
    assert "alice@example.com" in result["entries"][0]["sql"]


def test_scan_is_bounded(slow_db, monkeypatch):
    """At most _SLOW_LOG_SCAN_ROWS candidates are read and redacted per
    search, slowest first."""
    monkeypatch.setattr(tools, "_SLOW_LOG_SCAN_ROWS", 2)
    # 'users' appears in the slowest (9.0 s) and 4th-slowest (6.0 s) rows;
    # with a keyword that can't be prefiltered, only the 2 slowest rows of
    # the window are candidates.
    assert len(_search("users WHERE email = '?'", hours=24)["entries"]) == 1
    assert _search("SET last_login = NOW() WHERE id = ?", hours=24)["entries"] == []


def test_mcp_search_slow_log_has_no_literal_oracle(slow_db):
    from mcp_server.tools.query import _search_slow_log_impl

    assert _search_slow_log_impl("alice@example.com", 10, 24)["entries"] == []
    found = _search_slow_log_impl("users", 10, 24)["entries"]
    assert [e["sql"] for e in found][0] == "SELECT * FROM users WHERE email = '?' AND phone = '?'"
