"""Metric chart APIs return about 500 points per series, whatever the range.

Every /api/v1/metrics/* endpoint returned one point per snapshot, so a 30-day
chart sent (and drew) tens of thousands of points. Longer windows are now cut
into equal time buckets in SQL: rates (QPS) are averaged, thread counts keep
the bucket's peak, cumulative counters and page counts keep the bucket's last
snapshot. A window with fewer snapshots than buckets is returned as before.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import config as config_module

SID = "srv-1"
NOW = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
STEP = timedelta(minutes=10)
N = 30 * 24 * 6          # 30 days of snapshots, one every 10 minutes
MAX_POINTS = 501         # 500 buckets, plus one where the window's edges cut a bucket
SPIKE_AT = 3 * 24 * 6    # snapshot index (from newest) of a single Threads_running spike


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
    status, pools, innodb = [], [], []
    for i in range(N):                       # i = 0 is the newest snapshot
        t = _ts(NOW - timedelta(minutes=1) - i * STEP)
        qps = 200.0 if i < N // 2 else 100.0  # stepped up half-way through
        running = 500 if i == SPIKE_AT else 5
        n = N - i                              # counters grow with time
        status += [(t, SID, "Queries", 0, qps), (t, SID, "Threads_running", running, None),
                   (t, SID, "Threads_connected", 50, None),
                   (t, SID, "Innodb_buffer_pool_reads", n, None),
                   (t, SID, "Innodb_buffer_pool_read_requests", 1000 * n, None)]
        pools += [(t, SID, p, n, 100, 1000) for p in (0, 1)]
        innodb += [(t, SID, "rows_read", 10 * n), (t, SID, "rows_inserted", n)]
    conn.executemany("INSERT INTO global_status_snapshots (snapshot_time, server_id, variable_name, "
                     "raw_value, per_second) VALUES (?,?,?,?,?)", status)
    conn.executemany("INSERT INTO buffer_pool_snapshots (snapshot_time, server_id, pool_id, "
                     "dirty_pages, free_buffers, database_pages) VALUES (?,?,?,?,?,?)", pools)
    conn.executemany("INSERT INTO innodb_metric_snapshots (snapshot_time, server_id, metric_name, "
                     "count_value) VALUES (?,?,?,?)", innodb)
    conn.commit()
    yield conn
    sr._registry = None


@pytest.fixture
def client(db):
    from api.app import create_app
    return TestClient(create_app())


def _series(client, path):
    """{series name: [points]} for each endpoint's response shape."""
    body = client.get(path).json()
    if "metrics/threads" in path:
        return body
    if "metrics/innodb" in path:
        out = {}
        for p in body:
            out.setdefault(p["metric_name"], []).append(p)
        return out
    return {"all": body}


ENDPOINTS = ["/api/v1/metrics/qps", "/api/v1/metrics/threads", "/api/v1/metrics/buffer-pool",
             "/api/v1/metrics/buffer-pool-pages", "/api/v1/metrics/innodb"]


@pytest.mark.parametrize("path", ENDPOINTS)
@pytest.mark.parametrize("range_", ["7d", "30d"])
def test_long_ranges_return_about_500_points_per_series(client, path, range_):
    series = _series(client, f"{path}?range={range_}")
    assert series and all(series.values())
    for name, points in series.items():
        assert 400 <= len(points) <= MAX_POINTS, (name, len(points))


@pytest.mark.parametrize("path", ENDPOINTS)
def test_custom_ranges_are_downsampled_too(client, path):
    frm, to = _ts(NOW - timedelta(days=20)), _ts(NOW)
    for name, points in _series(client, f"{path}?range=30d&from={frm}&to={to}").items():
        assert len(points) <= MAX_POINTS, (name, len(points))


@pytest.mark.parametrize("path", ENDPOINTS)
def test_short_ranges_keep_every_snapshot(client, path):
    """24h at one snapshot every 10 min: 144 points, the stored values."""
    series = _series(client, f"{path}?range=24h")
    for name, points in series.items():
        assert len(points) == 144, (name, len(points))
    if path.endswith("qps"):
        assert {p["value"] for p in series["all"]} == {200.0}
    if path.endswith("buffer-pool-pages"):
        first = series["all"][0]
        assert (first["free_buffers"], first["database_pages"]) == (200, 2000)


def test_points_are_in_time_order(client):
    for path in ENDPOINTS:
        for name, points in _series(client, f"{path}?range=30d").items():
            times = [p.get("snapshot_time") or p.get("t") for p in points]
            assert times == sorted(times), (path, name)


def test_qps_buckets_average_the_rate(client):
    values = [p["value"] for p in client.get("/api/v1/metrics/qps?range=30d").json()]
    # The step from 100 to 200 qps survives: the first and last buckets are
    # pure, and at most one bucket straddles the step.
    assert values[0] == pytest.approx(100.0) and values[-1] == pytest.approx(200.0)
    assert sum(1 for v in values if v not in (pytest.approx(100.0), pytest.approx(200.0))) <= 1


def test_threads_buckets_keep_the_peak(client):
    body = client.get("/api/v1/metrics/threads?range=30d").json()
    assert max(p["v"] for p in body["running"]) == 500
    assert sum(1 for p in body["running"] if p["v"] == 500) == 1
    assert {p["v"] for p in body["connected"]} == {50}
    # Both lines share the time axis (the chart labels it from `running`).
    assert [p["t"] for p in body["running"]] == [p["t"] for p in body["connected"]]


def test_counter_buckets_keep_their_last_snapshot(client, db):
    """Cumulative values and page counts are a bucket's newest snapshot."""
    stored = {r[0]: r[1] for r in db.execute(
        "SELECT snapshot_time, count_value FROM innodb_metric_snapshots "
        "WHERE metric_name = 'rows_read'")}
    points = [p for p in client.get("/api/v1/metrics/innodb?range=30d&metrics=rows_read").json()]
    assert all(stored[p["snapshot_time"]] == p["count_value"] for p in points)
    pages = client.get("/api/v1/metrics/buffer-pool-pages?range=30d").json()
    assert all(p["free_buffers"] == 200 for p in pages)
    ratio = client.get("/api/v1/metrics/buffer-pool?range=30d").json()
    assert all(p["hit_ratio"] == pytest.approx(99.9) for p in ratio)
