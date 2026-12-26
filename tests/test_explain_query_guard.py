import agent.tools as tools


def _opened_conn_mock():
    """Return (sentinel, mock). The sentinel flips to True the instant
    get_prod_connection is called — BEFORE the mock raises. Because the
    flip happens outside of _tool_explain_query's try/except, it is
    observable even though the mock's exception itself gets swallowed by
    that except Exception block. This is what makes the rejection tests
    non-hollow: removing the guard clause causes the mock to be invoked,
    flipping the sentinel, and the assertion below catches it regardless
    of what error dict the function ends up returning.
    """
    opened = {"v": False}

    def _mock(*a, **k):
        opened["v"] = True
        raise AssertionError("must NOT open a prod connection for a non-runnable query")

    return opened, _mock


def test_rejects_parameterized_query(monkeypatch):
    opened, mock = _opened_conn_mock()
    monkeypatch.setattr(tools, "get_prod_connection", mock)
    r = tools._tool_explain_query({"query": "SELECT x FROM t WHERE id = ?"})
    assert "error" in r and ("?" in r["error"] or "placeholder" in r["error"].lower())
    assert opened["v"] is False, "get_prod_connection was called for a non-runnable query"


def test_rejects_truncated_ellipsis(monkeypatch):
    opened, mock = _opened_conn_mock()
    monkeypatch.setattr(tools, "get_prod_connection", mock)
    r = tools._tool_explain_query({"query": "SELECT a, b, c FROM orders WHERE created_at > ..."})
    assert "error" in r
    assert opened["v"] is False, "get_prod_connection was called for a non-runnable query"


def test_rejects_unicode_ellipsis(monkeypatch):
    opened, mock = _opened_conn_mock()
    monkeypatch.setattr(tools, "get_prod_connection", mock)
    r = tools._tool_explain_query({"query": "SELECT a FROM t WHERE k IN (…)"})
    assert "error" in r
    assert opened["v"] is False, "get_prod_connection was called for a non-runnable query"


def test_allows_clean_select(monkeypatch):
    called = {}
    class FakeCur:
        def execute(self, *a, **k): called["ran"] = True
        def fetchone(self): return {"EXPLAIN": '{"query_block":{"select_id":1}}'}
    class FakeConn:
        def cursor(self, **k): return FakeCur()
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(tools, "get_prod_connection", lambda *_a, **_k: FakeConn())
    r = tools._tool_explain_query({"query": "SELECT id FROM users WHERE email = 'a@b.com'"})
    assert r.get("source") == "live" and called.get("ran")


# ---------------------------------------------------------------------------
# Stacked statements: the guard is shared by every path that sends SQL to
# prod, including run_explain's live fallback on a stored query sample.
# ---------------------------------------------------------------------------

STACKED = "SELECT 1; SET GLOBAL read_only = 1"


def test_shared_guard_rejects_stacked_statements():
    r = tools._reject_non_runnable_sql(STACKED)
    assert r and "multiple statements" in r["error"].lower()


def test_shared_guard_allows_trailing_semicolon():
    assert tools._reject_non_runnable_sql("SELECT id FROM t WHERE x = 1 ;  \n") is None


def test_shared_guard_rejects_semicolon_inside_quotes_too():
    # Deliberately conservative: whether a quote ends where we think it does
    # depends on the server's sql_mode (NO_BACKSLASH_ESCAPES), so a `;` inside
    # an apparent string literal is not trusted either.
    r = tools._reject_non_runnable_sql(r"SELECT 'a\'; SET GLOBAL read_only = 1; -- '")
    assert r and "multiple statements" in r["error"].lower()


def test_explain_query_rejects_stacked_statements(monkeypatch):
    opened, mock = _opened_conn_mock()
    monkeypatch.setattr(tools, "get_prod_connection", mock)
    r = tools._tool_explain_query({"query": STACKED})
    assert "error" in r
    assert opened["v"] is False


def test_run_explain_rejects_stacked_statement_in_stored_sample(mon_db, monkeypatch):
    """run_explain's live fallback sends the stored query_sample_text to prod.
    It skipped the multi-statement check explain_query has, so a stored
    sample of `SELECT 1; SET GLOBAL read_only = 1` went out in one execute()."""
    import config as config_module
    conn, db_path = mon_db
    conn.execute(
        "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
        "query_sample_text, schema_name, exec_count, total_time_sec, avg_time_sec) "
        "VALUES ('2026-07-01T00:00:00', 'default', 'd1', 'SELECT ?', ?, 'shop', 1, 1, 1)",
        (STACKED,),
    )
    conn.commit()
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
    }
    opened, mock = _opened_conn_mock()
    monkeypatch.setattr(tools, "get_prod_connection", mock)
    tools.set_current_server("default")
    try:
        r = tools._tool_run_explain({"digest": "d1"})
    finally:
        tools.set_current_server(None)
    assert "multiple statements" in r["error"].lower()
    assert opened["v"] is False, "a stacked statement reached production"
