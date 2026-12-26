"""The Queries page and /api/v1/queries/top keep long-window results for 60 s.

A 7- or 30-day window aggregates every snapshot in it, the slowest read the
dashboard makes, and the numbers barely move between two views a minute
apart. Results for windows of 7 days or more are kept for CACHE_TTL seconds,
keyed by every parameter and the server; shorter windows are always read
fresh. New rows show up once the entry expires.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import config as config_module

NOW = datetime.now(timezone.utc).replace(tzinfo=None)
SERVERS = ("srv-a", "srv-b")


def _ts(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f")


def _digest(conn, digest, server, execs_per_snapshot, schema="shop", days=10):
    """A cumulative series: a snapshot every 6 h for `days` days."""
    execs = total = 0
    for m in range(days * 1440, 0, -360):
        execs, total = execs + execs_per_snapshot, total + execs_per_snapshot * 0.01
        conn.execute(
            "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
            "schema_name, exec_count, total_time_sec, avg_time_sec, last_seen) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (_ts(m), server, digest, f"SELECT {digest}", schema, execs, total, total / execs, _ts(m)))
    conn.commit()


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    import api.query_helpers as qh
    c = Clock()
    monkeypatch.setattr(qh, "_clock", c, raising=False)
    return c


@pytest.fixture
def db(mon_db, clock):
    conn, db_path = mon_db
    config_module._config = {
        "servers": {s: {"display_name": s, "environment": "production", "role": "primary",
                        "host": "127.0.0.1", "port": 3306, "user": "x", "password": "x",
                        "database": "x"} for s in SERVERS},
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "agent": {"enabled": False},
    }
    import config.server_registry as sr
    sr._registry = None
    _digest(conn, "old_a", "srv-a", 100)
    _digest(conn, "old_b", "srv-b", 100)
    yield conn
    sr._registry = None


@pytest.fixture
def client(db):
    from api.app import create_app
    return TestClient(create_app())


def _top(client, qs):
    return [r["digest"] for r in client.get(f"/api/v1/queries/top?{qs}").json()]


def _page(client, qs):
    return client.get(f"/dashboard/queries?{qs}").text


@pytest.mark.parametrize("range_", ["7d", "30d"])
def test_long_window_api_result_is_kept_for_the_ttl(client, db, clock, range_):
    assert _top(client, f"range={range_}&server=srv-a") == ["old_a"]
    _digest(db, "new_a", "srv-a", 1000)
    clock.t += 59
    assert _top(client, f"range={range_}&server=srv-a") == ["old_a"]
    clock.t += 2
    assert _top(client, f"range={range_}&server=srv-a") == ["new_a", "old_a"]


def test_short_windows_are_always_fresh(client, db):
    assert _top(client, "range=24h&server=srv-a") == ["old_a"]
    _digest(db, "new_a", "srv-a", 1000)
    assert _top(client, "range=24h&server=srv-a") == ["new_a", "old_a"]
    frm, to = _ts(6 * 1440), _ts(0)          # a custom window under 7 days
    assert _top(client, f"from={frm}&to={to}&server=srv-a") == ["new_a", "old_a"]
    _digest(db, "newer_a", "srv-a", 5000)
    assert _top(client, f"from={frm}&to={to}&server=srv-a")[0] == "newer_a"


def test_every_parameter_and_the_server_are_part_of_the_key(client, db):
    assert _top(client, "range=7d&server=srv-a") == ["old_a"]
    _digest(db, "new_a", "srv-a", 1000, schema="crm")
    _digest(db, "new_b", "srv-b", 1000)
    # Cached: same parameters.
    assert _top(client, "range=7d&server=srv-a") == ["old_a"]
    # Any other parameter or server is its own entry, read now.
    assert _top(client, "range=7d&server=srv-b") == ["new_b", "old_b"]
    assert _top(client, "range=7d&server=srv-a&limit=5") == ["new_a", "old_a"]
    assert _top(client, "range=7d&server=srv-a&sort=exec_count") == ["new_a", "old_a"]
    assert _top(client, "range=7d&server=srv-a&schema=crm") == ["new_a"]
    assert _top(client, "range=30d&server=srv-a") == ["new_a", "old_a"]
    frm, to = _ts(8 * 1440), _ts(0)
    assert _top(client, f"from={frm}&to={to}&server=srv-a") == ["new_a", "old_a"]


def test_default_server_and_named_default_share_nothing_stale(client, db):
    """No ?server= means the default server; its entry is that server's."""
    assert _top(client, "range=7d") == ["old_a"]
    assert _top(client, "range=7d&server=srv-b") == ["old_b"]


def test_queries_page_long_window_is_kept_for_the_ttl(client, db, clock):
    assert "SELECT old_a" in _page(client, "range=30d&server=srv-a")
    _digest(db, "new_a", "srv-a", 1000)
    clock.t += 30
    assert "SELECT new_a" not in _page(client, "range=30d&server=srv-a")
    # Other parameters are read now.
    assert "SELECT new_a" in _page(client, "range=30d&server=srv-a&sort=exec_count")
    assert "SELECT new_a" in _page(client, "range=24h&server=srv-a")
    clock.t += 31
    assert "SELECT new_a" in _page(client, "range=30d&server=srv-a")


def test_queries_page_cache_is_per_server(client, db):
    assert "SELECT old_a" in _page(client, "range=7d&server=srv-a")
    page_b = _page(client, "range=7d&server=srv-b")
    assert "SELECT old_b" in page_b and "SELECT old_a" not in page_b


def _regress(conn, server):
    """Baseline at 10 ms over the past week, the last hour at 100 ms."""
    execs, total = 1000, 10.0
    for m, per in ((3 * 1440, 0.01), (2 * 1440, 0.01), (40, 0.1), (10, 0.1)):
        execs, total = execs + 100, total + 100 * per
        conn.execute(
            "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
            "schema_name, exec_count, total_time_sec, avg_time_sec, last_seen) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (_ts(m), server, "slow", "SELECT slow", "shop", execs, total, total / execs, _ts(m)))
    conn.commit()


def test_regression_reads_are_kept_for_the_ttl(client, db, clock):
    """The regression check always reads a 7-day window: the regressions
    API, the Queries page flags and the To-Do list keep it for the TTL."""
    assert client.get("/api/v1/queries/regressions?server=srv-a").json() == []
    assert "query regression" not in _page(client, "range=24h&server=srv-a")
    assert "x regression:" not in client.get("/dashboard/todo?server=srv-a").text
    _regress(db, "srv-a")
    clock.t += 59
    assert client.get("/api/v1/queries/regressions?server=srv-a").json() == []
    assert "query regression" not in _page(client, "range=24h&server=srv-a")
    assert "x regression:" not in client.get("/dashboard/todo?server=srv-a").text
    # Per server and threshold.
    _regress(db, "srv-b")
    assert [r["digest"] for r in client.get("/api/v1/queries/regressions?server=srv-b").json()] \
        == ["slow"]
    assert [r["digest"] for r in client.get(
        "/api/v1/queries/regressions?server=srv-a&threshold=2").json()] == ["slow"]
    clock.t += 2
    assert [r["digest"] for r in client.get("/api/v1/queries/regressions?server=srv-a").json()] \
        == ["slow"]
    assert "1 query regression detected" in _page(client, "range=24h&server=srv-a")
    assert "x regression:" in client.get("/dashboard/todo?server=srv-a").text
