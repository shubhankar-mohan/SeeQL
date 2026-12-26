"""Time-series APIs: bounded custom ranges, real 5-minute buckets, one point
per buffer-pool snapshot.

`/api/v1/metrics/threads?from=0&to=9` returned the whole history (the bounds
were compared as strings), `bucket=5m` used the 1-minute format, and
`/api/v1/metrics/buffer-pool-pages?range=30d` returned 7 MB: one row per
buffer-pool instance per snapshot.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import config as config_module

SID = "srv-1"


def _ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")


@pytest.fixture
def db(mon_db):
    conn, db_path = mon_db
    config_module._config = {
        "servers": {SID: {"display_name": "S1", "environment": "production", "role": "primary",
                          "host": "127.0.0.1", "port": 3306, "user": "x", "password": "x",
                          "database": "x"}},
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "agent": {"enabled": False},
    }
    import config.server_registry as sr
    sr._registry = None
    yield conn
    sr._registry = None


@pytest.fixture
def client(db):
    from api.app import create_app
    return TestClient(create_app())


# -- parse_time_range ---------------------------------------------------------

def test_custom_range_is_clamped_to_30_days():
    from api.query_helpers import parse_time_range
    start, end = parse_time_range(None, "2026-01-01T00:00:00", "2026-06-01T00:00:00")
    assert end == "2026-06-01T00:00:00"
    assert start == "2026-05-02T00:00:00"


def test_custom_range_within_limit_is_kept():
    from api.query_helpers import parse_time_range
    assert parse_time_range(None, "2026-04-10T03:00:00", "2026-04-10T05:00:00") == (
        "2026-04-10T03:00:00", "2026-04-10T05:00:00")


def test_custom_range_with_offset_is_compared_in_utc():
    from api.query_helpers import parse_time_range
    assert parse_time_range(None, "2026-04-10T08:30:00+05:30", "2026-04-10T10:30:00+05:30") == (
        "2026-04-10T03:00:00", "2026-04-10T05:00:00")


@pytest.mark.parametrize("bad", [("0", "9"), ("yesterday", "2026-04-10T05:00:00")])
def test_unparseable_custom_range_is_rejected(bad):
    from api.query_helpers import parse_time_range
    with pytest.raises(HTTPException) as exc:
        parse_time_range(None, *bad)
    assert exc.value.status_code == 422


def test_threads_api_does_not_return_full_history(client, db):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for days in (1, 60, 120):
        db.execute("INSERT INTO global_status_snapshots (snapshot_time, server_id, variable_name, "
                   "raw_value) VALUES (?, ?, 'Threads_running', 3)", (_ts(now - timedelta(days=days)), SID))
    db.commit()
    assert client.get("/api/v1/metrics/threads?from=0&to=9").status_code == 422
    body = client.get(f"/api/v1/metrics/threads?from=2000-01-01T00:00:00&to={_ts(now)}").json()
    assert len(body["running"]) == 1


# -- lock history buckets -----------------------------------------------------

def test_lock_history_5m_buckets_are_five_minutes(client, db):
    hour = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(
        tzinfo=None, minute=0, second=0, microsecond=0)
    for m in (0, 1, 4, 5, 7, 12):
        db.execute("INSERT INTO lock_wait_snapshots (snapshot_time, server_id, wait_seconds) "
                   "VALUES (?, ?, 1)", (_ts(hour + timedelta(minutes=m, seconds=30)), SID))
    db.commit()

    def history(bucket):
        return {r["bucket"]: r["lock_count"] for r in client.get(
            f"/api/v1/locks/history?range=24h&bucket={bucket}").json()}

    h = hour.strftime("%Y-%m-%d %H")
    assert history("5m") == {f"{h}:00": 3, f"{h}:05": 2, f"{h}:10": 1}
    assert len(history("1m")) == 6
    assert history("1h") == {h: 6}


# -- buffer pool --------------------------------------------------------------

def _seed_pools(db, when, instances=4):
    for pool in range(instances):
        db.execute("INSERT INTO buffer_pool_snapshots (snapshot_time, server_id, pool_id, "
                   "dirty_pages, free_buffers, database_pages) VALUES (?, ?, ?, 10, 100, 1000)",
                   (_ts(when), SID, pool))
    db.commit()


def test_buffer_pool_pages_has_one_point_per_snapshot(client, db):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    _seed_pools(db, now - timedelta(minutes=10))
    _seed_pools(db, now - timedelta(minutes=5))
    rows = client.get("/api/v1/metrics/buffer-pool-pages?range=1h").json()
    assert len(rows) == 2
    assert all((r["dirty_pages"], r["free_buffers"], r["database_pages"]) == (40, 400, 4000)
               for r in rows)


def test_prometheus_buffer_pool_gauges_cover_every_instance(client, db):
    _seed_pools(db, datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=30))
    import api.prometheus as prom
    prom._last_update = 0
    text = client.get("/metrics").text
    assert f'mysql_buffer_pool_dirty_pages{{server="{SID}"}} 40.0' in text
    assert f'mysql_buffer_pool_free_buffers{{server="{SID}"}} 400.0' in text
