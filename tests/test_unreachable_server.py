"""A server that can't be reached costs one collector's retries per cycle.

Before: each collector retried the connection on its own (3 attempts, 1 s +
2 s of backoff), so a dead server cost 4 x 3 s of backoff per fast cycle
(more with connect timeouts) and the same again in every other loop. Now
the first connection-level failure (refused, timed out, unknown host,
pool exhausted) skips that server's remaining MySQL collectors for the
cycle. Collectors that don't use MySQL (Cloud Monitoring) still run.

The dead server here is a real closed port on 127.0.0.1.
"""

import socket
from unittest.mock import create_autospec, patch

import pytest
from mysql.connector import errors, pooling
from mysql.connector.connection import MySQLConnection

import config as config_module
import config.server_registry as server_registry
from collectors import base
from collectors.base import BaseCollector, run_collectors
from collectors.fast_loop import FAST_COLLECTORS, run_fast_loop
from storage import connection as connection_module
from storage.connection import get_connection_manager


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def servers(mon_db, monkeypatch):
    _, db_path = mon_db
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "excluded_schemas": ["mysql", "sys"],
        "limits": {"processlist_query_max_len": 500},
        "servers": {
            "dead": {"host": "127.0.0.1", "port": _closed_port(), "user": "u",
                     "password": "p", "pool_size": 1, "connect_timeout": 2},
            "busy": {"host": "127.0.0.1", "port": _closed_port(), "user": "u",
                     "password": "p", "pool_size": 1},
        },
    }
    server_registry._registry = None
    monkeypatch.setattr(base, "RETRY_BACKOFF_SEC", 0.01)
    checkouts = []
    real_checkout = connection_module.ConnectionManager.checkout

    def counting_checkout(self, server_id):
        checkouts.append(server_id)
        return real_checkout(self, server_id)

    monkeypatch.setattr(connection_module.ConnectionManager, "checkout", counting_checkout)
    yield checkouts
    server_registry._registry = None


def _ctx(server_id):
    return server_registry.get_server_registry().get_server(server_id).to_context()


def test_refused_connection_skips_the_rest_of_the_loop(servers):
    results = run_fast_loop(_ctx("dead"))
    assert set(results) == {c.name for c in FAST_COLLECTORS}
    assert not any(results.values())
    # One collector's attempts (1 + MAX_RETRIES), not one per collector.
    assert len(servers) == base.MAX_RETRIES + 1


def test_exhausted_pool_skips_the_rest_of_the_loop(servers):
    def _connect(*args, **kwargs):
        cnx = create_autospec(MySQLConnection, instance=True)
        cnx.is_connected.return_value = True
        return cnx

    with patch.object(pooling, "connect", side_effect=_connect):
        pool = pooling.MySQLConnectionPool(
            pool_name="busy_pool", pool_size=1, host="127.0.0.1", user="u", password="p")
    get_connection_manager()._pools["busy"] = pool
    held = pool.get_connection()                              # every slot in use
    try:
        results = run_fast_loop(_ctx("busy"))
    finally:
        held.close()
        get_connection_manager()._pools.pop("busy", None)
    assert not any(results.values())
    assert len(servers) == base.MAX_RETRIES + 1


class _Probe(BaseCollector):
    def __init__(self, name, error=None, uses_mysql=True):
        super().__init__()
        self._name, self.error, self.uses_mysql, self.calls = name, error, uses_mysql, 0

    @property
    def name(self):
        return self._name

    def collect(self, now, ctx):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return {}

    def store(self, data):
        pass


def test_cloud_collectors_still_run_when_mysql_is_unreachable(monkeypatch):
    monkeypatch.setattr(base, "RETRY_BACKOFF_SEC", 0.01)
    refused = errors.InterfaceError("Can't connect to MySQL server (111 Connection refused)",
                                    errno=2003)
    first, second = _Probe("digests", refused), _Probe("waits")
    cloud, third = _Probe("gcp_metrics", uses_mysql=False), _Probe("innodb")
    results = run_collectors([first, second, cloud, third], ctx=object())
    assert results == {"digests": False, "waits": False, "gcp_metrics": True, "innodb": False}
    assert (first.calls, second.calls, cloud.calls, third.calls) == (3, 0, 1, 0)


def test_a_query_error_does_not_skip_the_others(monkeypatch):
    denied = errors.ProgrammingError("SELECT command denied", errno=1142)
    first, second = _Probe("lock_waits", denied), _Probe("transactions")
    results = run_collectors([first, second], ctx=object())
    assert results == {"lock_waits": False, "transactions": True}
    assert (first.calls, second.calls) == (1, 1)
