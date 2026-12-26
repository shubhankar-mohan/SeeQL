"""Monitored-MySQL connection pool: slot accounting, session limits, client flags.

These tests drive mysql-connector's real ``MySQLConnectionPool`` and
``PooledMySQLConnection``. Only the MySQL boundary is faked: the pool's
``connect()`` hands out autospec'd ``MySQLConnection`` objects, so no server
(and no Docker) is needed.
"""

from unittest.mock import MagicMock, create_autospec, patch

import pytest
from mysql.connector import errors, pooling
from mysql.connector.connection import MySQLConnection

from storage.connection import get_connection_manager, get_prod_connection


POOL_SIZE = 3


def _fake_cnx():
    cnx = create_autospec(MySQLConnection, instance=True)
    cnx.is_connected.return_value = True
    return cnx


@pytest.fixture
def fake_pool():
    """A real MySQLConnectionPool whose connections are fakes, registered
    with the connection manager under server id ``srv``."""
    created = []

    def _connect(*args, **kwargs):
        cnx = _fake_cnx()
        created.append(cnx)
        return cnx

    with patch.object(pooling, "connect", side_effect=_connect):
        pool = pooling.MySQLConnectionPool(
            pool_name="test_pool", pool_size=POOL_SIZE, pool_reset_session=True,
            host="127.0.0.1", user="u", password="p",
        )
    get_connection_manager()._pools["srv"] = pool
    yield pool, created
    get_connection_manager()._pools.pop("srv", None)


def _kill_session(pooled_conn):
    """What a KILL or server restart does to a checked-out connection: the
    socket is gone, so is_connected() is False and the pool's reset fails."""
    cnx = pooled_conn._cnx
    cnx.is_connected.return_value = False
    cnx.reset_session.side_effect = errors.OperationalError("MySQL Connection not available")


class TestLostConnectionReturnsPoolSlot:
    def test_connection_lost_mid_query_does_not_leak_a_slot(self, fake_pool):
        pool, _ = fake_pool

        # More kills than the pool has slots: before the fix each one leaked
        # a slot, and the (POOL_SIZE + 1)th checkout raised "pool exhausted".
        for _ in range(POOL_SIZE + 2):
            with pytest.raises(errors.OperationalError) as exc_info:
                with get_prod_connection("srv") as conn:
                    _kill_session(conn)
                    raise errors.OperationalError(
                        msg="Lost connection to MySQL server during query", errno=2013,
                    )
            # The caller sees the original error, not the failed pool reset.
            assert exc_info.value.errno == 2013
            assert pool._cnx_queue.qsize() == POOL_SIZE

    def test_next_checkout_reconnects_the_dead_connection(self, fake_pool):
        pool, created = fake_pool

        with pytest.raises(errors.OperationalError):
            with get_prod_connection("srv") as conn:
                dead = conn._cnx
                _kill_session(conn)
                raise errors.OperationalError(msg="Lost connection", errno=2013)

        # Cycle the queue until the dead connection comes round again.
        for _ in range(POOL_SIZE):
            with get_prod_connection("srv") as conn:
                if conn._cnx is dead:
                    break
        dead.reconnect.assert_called()
        assert pool._cnx_queue.qsize() == POOL_SIZE

    def test_health_check_on_dead_connection_does_not_leak_a_slot(self, fake_pool):
        pool, created = fake_pool
        for cnx in created:
            cursor = cnx.cursor.return_value
            cursor.execute.side_effect = errors.OperationalError(
                msg="Lost connection to MySQL server during query", errno=2013,
            )
            cnx.is_connected.return_value = False
            cnx.reset_session.side_effect = errors.OperationalError(
                "MySQL Connection not available"
            )

        for _ in range(POOL_SIZE + 2):
            assert get_connection_manager().health_check("srv") is False
            assert pool._cnx_queue.qsize() == POOL_SIZE


class TestTransientPoolErrorsAreRetried:
    """A PoolError (pool momentarily exhausted) and an errno-less
    OperationalError ("MySQL Connection not available") are connection
    churn, not a broken query: the collector retries them."""

    @staticmethod
    def _flaky(raises):
        from collectors.base import BaseCollector

        class Flaky(BaseCollector):
            name = "flaky"

            def __init__(self):
                self.raises = list(raises)
                self.calls = 0
                self.stored = []

            def collect(self, now, ctx):
                self.calls += 1
                if self.raises:
                    raise self.raises.pop(0)
                return {"ok": 1}

            def store(self, data):
                self.stored.append(data)

        return Flaky()

    @pytest.fixture(autouse=True)
    def _no_backoff(self, monkeypatch):
        import collectors.base as base
        monkeypatch.setattr(base, "RETRY_BACKOFF_SEC", 0)

    @pytest.mark.parametrize("err", [
        errors.PoolError("Failed getting connection; pool exhausted"),
        errors.OperationalError("MySQL Connection not available"),
    ], ids=["pool_exhausted", "connection_not_available"])
    def test_retried_then_succeeds(self, err):
        collector = self._flaky([err])
        assert collector.run(MagicMock(server_id="srv")) is True
        assert collector.calls == 2
        assert collector.stored == [{"ok": 1}]

    def test_query_error_is_not_retried(self):
        collector = self._flaky([errors.ProgrammingError(msg="syntax", errno=1064)])
        assert collector.run(MagicMock(server_id="srv")) is False
        assert collector.calls == 1

