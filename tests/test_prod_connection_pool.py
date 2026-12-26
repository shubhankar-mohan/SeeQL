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

import storage.connection as connection_module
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



def _executed(cnx):
    return [c.args[0] for c in cnx.cursor.return_value.execute.call_args_list]


class TestSessionLimitsOnEveryCheckout:
    """Monitoring sessions must not wait indefinitely on a metadata lock
    (server default lock_wait_timeout is a year) or run an unbounded SELECT.
    The pool's session reset wipes session variables, so the limits are
    applied on every checkout, before the caller's first statement."""

    @pytest.fixture(autouse=True)
    def _config(self):
        import config as config_module
        config_module._config = {"production_db": {}}

    def test_defaults_applied_on_each_checkout(self, fake_pool):
        pool, _ = fake_pool
        seen = []
        for _ in range(POOL_SIZE + 1):
            with get_prod_connection("srv") as conn:
                seen.append(_executed(conn._cnx)[-1])
                conn.cursor().execute("SELECT 1")
        assert seen == [
            "SET SESSION lock_wait_timeout = 5, max_execution_time = 10000"
        ] * (POOL_SIZE + 1)
        assert pool._cnx_queue.qsize() == POOL_SIZE

    def test_limits_come_from_server_config(self, fake_pool):
        mgr = get_connection_manager()
        mgr._session_sql["srv"] = connection_module._session_limits_sql(
            {"lock_wait_timeout": 3, "max_execution_time_ms": 0}
        )
        with get_prod_connection("srv") as conn:
            assert _executed(conn._cnx) == ["SET SESSION lock_wait_timeout = 3"]

    def test_per_server_limits_survive_the_registry(self):
        from config.server_registry import ServerRegistry
        registry = ServerRegistry()
        registry.load_from_config({"servers": {"a": {
            "host": "h", "user": "u", "password": "p",
            "lock_wait_timeout": 2, "max_execution_time_ms": 4000,
        }}})
        db_config = registry.get_server("a").db_config
        assert connection_module._session_limits_sql(db_config) == (
            "SET SESSION lock_wait_timeout = 2, max_execution_time = 4000"
        )

    def test_server_rejecting_the_set_does_not_block_monitoring(self, fake_pool, caplog):
        pool, created = fake_pool
        for cnx in created:
            cnx.cursor.return_value.execute.side_effect = errors.DatabaseError(
                msg="Unknown system variable 'max_execution_time'", errno=1193,
            )
        for _ in range(3):
            with get_prod_connection("srv") as conn:
                assert conn is not None
        assert pool._cnx_queue.qsize() == POOL_SIZE
        assert caplog.text.count("Could not set session limits") == 1

    def test_dead_connection_during_set_raises_and_returns_slot(self, fake_pool):
        pool, created = fake_pool
        for cnx in created:
            cnx.cursor.return_value.execute.side_effect = errors.OperationalError(
                msg="Lost connection to MySQL server during query", errno=2013,
            )
        with pytest.raises(errors.OperationalError):
            with get_prod_connection("srv"):
                pass
        assert pool._cnx_queue.qsize() == POOL_SIZE


class TestPoolConnectionOptions:
    def _create_pool_kwargs(self, db_config=None):
        import config as config_module
        config_module._config = {"production_db": {}}
        cfg = {"host": "127.0.0.1", "user": "u", "password": "p"}
        cfg.update(db_config or {})
        with patch.object(connection_module.pooling, "MySQLConnectionPool", autospec=True) as pool_cls:
            connection_module.ConnectionManager()._create_pool("srv", cfg)
        return pool_cls.call_args.kwargs

    def test_network_read_and_write_timeouts_are_set(self):
        kwargs = self._create_pool_kwargs()
        assert kwargs["read_timeout"] == 30
        assert kwargs["write_timeout"] == 30

    def test_network_timeouts_follow_config(self):
        kwargs = self._create_pool_kwargs({"read_timeout": 12, "write_timeout": 7})
        assert (kwargs["read_timeout"], kwargs["write_timeout"]) == (12, 7)

    def test_settings_yaml_ships_the_defaults(self):
        import config as config_module
        config_module._config = None
        prod = config_module.load_config().get("production_db", {})
        assert prod.get("lock_wait_timeout") == 5
        assert prod.get("max_execution_time_ms") == 10000
        assert prod.get("read_timeout") == 30
        assert prod.get("write_timeout") == 30


class TestSingleStatementConnections:
    """mysql-connector 9.x sends CLIENT_MULTI_STATEMENTS by default, so
    ``EXPLAIN ... SELECT 1; SET GLOBAL read_only = 1`` would run both
    statements. The monitored-MySQL pool must not ask for it."""

    def test_pool_config_disables_multi_statements(self):
        from mysql.connector.constants import ClientFlag
        kwargs = TestPoolConnectionOptions()._create_pool_kwargs()
        assert -ClientFlag.MULTI_STATEMENTS in kwargs["client_flags"]

    @pytest.mark.parametrize("impl", ["pure", "cext"])
    def test_connection_built_from_pool_config_lacks_the_flag(self, impl):
        from mysql.connector.constants import ClientFlag
        if impl == "pure":
            from mysql.connector.connection import MySQLConnection as cls
        else:
            cls = pytest.importorskip("mysql.connector.connection_cext").CMySQLConnection
        kwargs = TestPoolConnectionOptions()._create_pool_kwargs()
        for pool_arg in ("pool_name", "pool_size", "pool_reset_session"):
            kwargs.pop(pool_arg, None)
        cnx = cls()                 # not connected; config() only records options
        cnx.config(**kwargs)
        assert not cnx.client_flags & ClientFlag.MULTI_STATEMENTS
        assert cnx.client_flags & ClientFlag.MULTI_RESULTS
