"""MySQL error text is redacted before it reaches the LLM or an MCP client.

The EXPLAIN tools returned `EXPLAIN failed: {e}`, and execute_tool / the MCP
wrapper returned `str(e)` for any other failure. A MySQL syntax error quotes
the statement from the point it stopped parsing ("... near 'alice@example.com'
AND ...'"), and other errors quote values ("Duplicate entry '...'"), so the
literals that agent.redact_sql_literals masks in SQL came back verbatim in
the error. Errors now go through agent.redact.maybe_redact_error.
"""

import json
from contextlib import contextmanager
from unittest.mock import patch

import mysql.connector.errors as mysql_errors
import pytest

import config as config_module
from agent import tools
from agent.redact import maybe_redact_error, redact_error

EMAIL = "alice@example.com"
SECRET = "hunter2-secret"

# MySQL prints the rest of the statement after `near` between single quotes
# without escaping the quotes inside it, so the quoting is unbalanced.
SYNTAX = (
    "You have an error in your SQL syntax; check the manual that corresponds to "
    f"your MySQL server version for the right syntax to use near "
    f"''{SECRET}' AND email = '{EMAIL}' LIMT 5' at line 1"
)


def _mysql_error(msg, errno=1064, sqlstate="42000"):
    return mysql_errors.ProgrammingError(msg=msg, errno=errno, sqlstate=sqlstate)


@pytest.fixture(autouse=True)
def _cfg():
    prev = config_module._config
    config_module._config = {"agent": {}}
    yield
    config_module._config = prev


# ---------------------------------------------------------------------------
# redact_error
# ---------------------------------------------------------------------------

class TestRedactError:
    def test_syntax_error_with_unbalanced_quotes(self):
        out = redact_error(str(_mysql_error(SYNTAX)))
        assert SECRET not in out and EMAIL not in out and "alice" not in out
        assert out.startswith("1064 (42000): You have an error in your SQL syntax")
        assert "near '?'" in out

    def test_duplicate_entry(self):
        out = redact_error(f"1062 (23000): Duplicate entry '{EMAIL}' for key 'users.email'")
        assert EMAIL not in out
        assert out.startswith("1062 (23000): Duplicate entry '?'")

    def test_contraction_kept_readable(self):
        out = redact_error(f"1062 (23000): Duplicate entry '{EMAIL}' doesn't fit")
        assert out == "1062 (23000): Duplicate entry '?' doesn't fit"

    # Errors whose quoted parts are always names, not values: the model needs
    # the name to correct its statement, and names are never masked elsewhere.
    @pytest.mark.parametrize("text", [
        "1146 (42S02): Table 'shop.orders' doesn't exist",
        "1054 (42S22): Unknown column 'creatd_at' in 'where clause'",
        "1054 (42S22): Unknown column 'o.total' in 'field list'",
        "1049 (42000): Unknown database 'analytics'",
        "1176 (42000): Key 'idx_status' doesn't exist in table 'orders'",
        "1052 (23000): Column 'id' in field list is ambiguous",
    ])
    def test_identifier_errors_keep_the_names(self, text):
        assert redact_error(text) == text

    @pytest.mark.parametrize("text", [
        f"1054 (42S22): Unknown column '{EMAIL}' in 'where clause'",
        f"1054 (42S22): Unknown column '{SECRET} x' in 'field list'",
        "1054 (42S22): Unknown column '4111111111111111' in 'where clause'",
        f"1146 (42S02): Table 'a' doesn't exist near '{SECRET}'",
        f"1142 (42000): SELECT command denied to user 'app'@'{EMAIL}' for table 'orders'",
    ])
    def test_identifier_errors_with_values_still_masked(self, text):
        out = redact_error(text)
        assert EMAIL not in out and SECRET not in out and "4111111111111111" not in out

    def test_unterminated_quote_masked_to_end(self):
        out = redact_error(f"near 'x = '{EMAIL}")
        assert EMAIL not in out

    def test_unquoted_values_masked_like_sql(self):
        out = redact_error(f"bad value {EMAIL} at offset 1234 \"{SECRET}\"")
        assert EMAIL not in out and SECRET not in out and "1234" not in out

    def test_plain_errors_unchanged(self):
        assert redact_error("kapow") == "kapow"
        assert redact_error("2013 (HY000): Lost connection to MySQL server during query") == \
            "2013 (HY000): Lost connection to MySQL server during query"
        assert redact_error("") == "" and redact_error(None) is None

    def test_config_off_returns_raw_text(self):
        config_module._config = {"agent": {"redact_sql_literals": False}}
        raw = f"Duplicate entry '{EMAIL}'"
        assert maybe_redact_error(_mysql_error(raw, 1062)) == f"1062 (42000): {raw}"

    def test_accepts_exceptions(self):
        assert EMAIL not in maybe_redact_error(_mysql_error(SYNTAX))


# ---------------------------------------------------------------------------
# Agent tools
# ---------------------------------------------------------------------------

class _FailingCursor:
    """Fails the statement whose text starts with `fail_on`."""

    def __init__(self, fail_on, error):
        self.fail_on, self.error = fail_on, error

    def execute(self, sql, params=()):
        if sql.lstrip().upper().startswith(self.fail_on):
            raise self.error

    def fetchone(self):
        return None

    def fetchall(self):
        return []


def _prod(fail_on, error):
    @contextmanager
    def fake(server_id=None):
        class Conn:
            def cursor(self, *a, **kw):
                return _FailingCursor(fail_on, error)
        yield Conn()
    return fake


def _assert_clean(result):
    text = json.dumps(result)
    assert EMAIL not in text and SECRET not in text, text


class TestAgentTools:
    def test_explain_query_error(self):
        query = f"SELECT * FROM users WHERE note = '{SECRET}' AND email = '{EMAIL}' LIMT 5"
        with patch.object(tools, "get_prod_connection", _prod("EXPLAIN", _mysql_error(SYNTAX))):
            result = tools._tool_explain_query({"query": query})
        assert result["error"].startswith("EXPLAIN failed: 1064 (42000)")
        _assert_clean(result)

    def test_run_explain_live_error(self, mon_db):
        conn, db_path = mon_db
        conn.execute(
            "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
            "schema_name, query_sample_text) VALUES ('2026-01-01T00:00:00', 'default', 'd1', "
            "'SELECT * FROM users WHERE email = ?', 'shop', ?)",
            (f"SELECT * FROM users WHERE email = '{EMAIL}' AND note = '{SECRET}'",),
        )
        conn.commit()
        config_module._config = {
            "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
            "agent": {},
        }
        from storage.connection import reset_connections
        reset_connections()
        tools.set_current_server("default")
        try:
            with patch.object(tools, "get_prod_connection", _prod("EXPLAIN", _mysql_error(SYNTAX))):
                result = tools._tool_run_explain({"digest": "d1"})
        finally:
            tools.set_current_server(None)
            reset_connections()
        assert result["error"].startswith("EXPLAIN failed:")
        _assert_clean(result)

    def test_get_table_schema_error(self, mon_db):
        conn, db_path = mon_db
        config_module._config = {
            "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
            "agent": {},
        }
        from storage.connection import reset_connections
        reset_connections()
        err = _mysql_error(f"SELECT command denied for value '{EMAIL}'", 1142)
        try:
            with patch.object(tools, "get_prod_connection", _prod("SELECT", err)):
                result = tools._tool_get_table_schema({"schema_name": "shop", "table_name": "users"})
        finally:
            reset_connections()
        assert result["error"].startswith("Failed to get schema: 1142 (42000)")
        _assert_clean(result)

    def test_execute_tool_generic_error(self):
        """A live tool whose query fails: execute_tool returns the error."""
        err = _mysql_error(f"Incorrect value: '{EMAIL}' for column 'x' at row 1", 1366, "HY000")
        with patch.object(tools, "get_prod_connection", _prod("SELECT", err)):
            out = json.loads(tools.execute_tool("get_live_processlist", {}))
        assert out["error"].startswith("1366 (HY000): Incorrect value: '?'")
        _assert_clean(out)


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------

class TestMCP:
    def test_wrap_tool_exception_is_redacted(self):
        from mcp_server.safety import MCPSafety, wrap_tool

        def blow_up():
            raise _mysql_error(SYNTAX)

        out = wrap_tool(MCPSafety(), "seeql_list_servers", blow_up)()
        assert out["rejected_by"] == "tool_exception"
        assert out["error"].startswith("1064 (42000): You have an error")
        _assert_clean(out)

    def test_seeql_explain_query_error(self):
        from mcp_server.tools.action import _explain_query_impl

        query = f"SELECT * FROM users WHERE email = '{EMAIL}' LIMT 5"
        with patch.object(tools, "get_prod_connection", _prod("EXPLAIN", _mysql_error(SYNTAX))):
            result = _explain_query_impl(query, None, "default")
        assert result["error"].startswith("EXPLAIN failed:")
        _assert_clean(result)
