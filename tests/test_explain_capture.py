"""explain_capture collector: bounded waits and single-statement EXPLAINs.

The MySQL connection is a fake that records statements; everything else
(collector, query building, the sample-text guard) is the real code.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from mysql.connector import errors

import config as config_module
from collectors.explain_capture import ExplainCaptureCollector

PLAN = '{"query_block": {"select_id": 1}}'


@pytest.fixture(autouse=True)
def _config():
    config_module._config = {
        "limits": {"explain_top_n": 10, "digest_text_max_len": 200},
        "excluded_schemas": ["mysql", "sys"],
    }


class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self._result = None

    def execute(self, sql, *args):
        self.conn.executed.append(sql)
        if sql.startswith("EXPLAIN"):
            if self.conn.explain_error is not None:
                raise self.conn.explain_error
            self._result = {"EXPLAIN": PLAN}
        elif sql.startswith("USE"):
            self._result = None
        else:
            self._result = self.conn.top_queries

    def fetchall(self):
        return self._result

    def fetchone(self):
        return self._result


class _Conn:
    def __init__(self, top_queries, explain_error=None):
        self.top_queries = top_queries
        self.explain_error = explain_error
        self.executed = []

    def cursor(self, *args, **kwargs):
        return _Cursor(self)

    def explains(self):
        return [s for s in self.executed if s.startswith("EXPLAIN")]


def _ctx(conn):
    ctx = MagicMock()
    ctx.server_id = "srv"
    ctx.get_connection.return_value.__enter__.return_value = conn
    ctx.get_connection.return_value.__exit__.return_value = False
    return ctx


def _query(i, sql=None):
    return {
        "digest": f"d{i:02d}" * 8,
        "digest_text": f"SELECT * FROM t{i} WHERE id = ?",
        "query_sample_text": sql or f"SELECT * FROM t{i} WHERE id = {i}",
        "schema_name": "shop",
        "total_time_sec": 10.0 - i, "avg_time_sec": 0.1, "exec_count": 100,
    }


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class TestMetadataLockWait:
    def test_lock_wait_timeout_stops_the_remaining_explains(self, caplog):
        """A pending ALTER makes every EXPLAIN on that table wait the full
        lock_wait_timeout. One such wait per cycle is enough: the rest of
        the top-N are skipped instead of each waiting in turn."""
        conn = _Conn(
            [_query(i) for i in range(10)],
            explain_error=errors.DatabaseError(
                msg="Lock wait timeout exceeded; try restarting transaction", errno=1205,
            ),
        )
        data = ExplainCaptureCollector().collect(_now(), _ctx(conn))
        assert data == {"explain_captures": []}
        assert len(conn.explains()) == 1
        assert "lock" in caplog.text.lower()

    def test_other_explain_errors_skip_only_that_query(self):
        conn = _Conn(
            [_query(i) for i in range(3)],
            explain_error=errors.ProgrammingError(msg="Unknown column", errno=1054),
        )
        ExplainCaptureCollector().collect(_now(), _ctx(conn))
        assert len(conn.explains()) == 3


class TestSingleStatementOnly:
    @pytest.mark.parametrize("sample", [
        "SELECT 1; SET GLOBAL read_only = 1",
        "SELECT * FROM t WHERE id = 1;DROP TABLE t",
        "SELECT * FROM t WHERE note = 'x'; SELECT 2",
        "WITH c AS (SELECT 1) SELECT * FROM c; DO SLEEP(5);",
    ])
    def test_sample_with_a_second_statement_is_not_explained(self, sample):
        conn = _Conn([_query(0, sample)])
        data = ExplainCaptureCollector().collect(_now(), _ctx(conn))
        assert conn.explains() == []
        assert data == {"explain_captures": []}

    @pytest.mark.parametrize("sample", [
        "SELECT * FROM t WHERE id = 1",
        "SELECT * FROM t WHERE id = 1;",
        "SELECT * FROM t WHERE id = 1 ;  \n",
    ])
    def test_single_statement_is_explained(self, sample):
        conn = _Conn([_query(0, sample)])
        data = ExplainCaptureCollector().collect(_now(), _ctx(conn))
        assert len(conn.explains()) == 1
        assert ";" not in conn.explains()[0]
        assert len(data["explain_captures"]) == 1
