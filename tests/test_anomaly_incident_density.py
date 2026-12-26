"""Baselines when incident windows cover much of the baseline window.

Incident samples are left out of a baseline so an incident does not raise its
own bar (P1c-2). When incidents cover most of the window, that leaves the
quiet minority: in a synthetic 6-month history with frequent incidents the
exclusion removed 75-96% of the samples (qps kept 35 of 141), the stddev
shrank, ordinary values scored as anomalies, which opened more incidents,
which excluded more samples. And when the exclusion left fewer than
min_samples, the fallback baseline excluded nothing at all.

The rule now: if incident windows cover more than half of a baseline's
window, the baseline keeps every sample; otherwise it excludes incident
samples. The fallback baseline applies the same rule.
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import alerting.anomaly as anomaly
import config as config_module
from storage.connection import reset_connections

SCHEMA_SQL_PATH = Path(__file__).parent.parent / "storage" / "schema.sql"


def _fmt(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


@pytest.fixture
def db(tmp_path, test_config, monkeypatch):
    path = tmp_path / "density.db"
    test_config["monitoring_db"]["path"] = str(path)
    test_config["intervals"]["medium_loop"] = 300
    config_module._config = test_config
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA_SQL_PATH.read_text())
    # One clock for seeding and for the code under test, so a run that
    # straddles an hour boundary cannot shift the same-hour band.
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    monkeypatch.setattr(anomaly, "_utcnow", lambda: now)
    yield conn, now
    conn.close()
    reset_connections()


def _status(conn, ts, variable, value):
    conn.execute("INSERT INTO global_status_snapshots (snapshot_time, variable_name, raw_value)"
                 " VALUES (?, ?, ?)", (_fmt(ts), variable, value))


def _incident(conn, start, end):
    conn.execute("INSERT INTO incident_windows (server_id, start_time, end_time, severity,"
                 " involved_metrics, event_count, status) VALUES ('default', ?, ?, 'warning',"
                 " '[\"threads_running\"]', 1, 'resolved')", (_fmt(start), _fmt(end)))


def _seed_same_hour(conn, now, incident_minutes):
    """Weeks 1-3 back: Threads_running every 5 minutes across the whole
    +/-1 hour band (36 samples a week). The first `incident_minutes` of each
    band are inside an incident window, with busy values 22-38; the rest are
    quiet, 9-11. The current value, 30, is an ordinary busy-time reading."""
    for week in (1, 2, 3):
        band = (now - timedelta(days=7 * week)).replace(minute=0, second=0) - timedelta(hours=1)
        _incident(conn, band, band + timedelta(minutes=incident_minutes, seconds=-1))
        for i in range(36):
            ts = band + timedelta(minutes=5 * i)
            busy = 5 * i < incident_minutes
            _status(conn, ts, "Threads_running", 22 + 4 * (i % 5) if busy else 9 + i % 3)
    _status(conn, now - timedelta(seconds=30), "Threads_running", 30)
    conn.commit()
    reset_connections()


def _baseline(metric="threads_running"):
    return anomaly.compute_baseline(metric, anomaly.METRIC_CONFIGS[metric])


def _flagged():
    return {a.metric: a for a in anomaly.detect_anomalies(max_age_seconds=0)}


class TestSameHourBaseline:
    def test_dense_incidents_keep_every_sample(self, db):
        """Incidents cover 150 of each band's 180 minutes, 450 of the 710
        minutes in the window (63%): the baseline keeps all 108 samples and
        a busy-time reading is not an anomaly."""
        conn, now = db
        _seed_same_hour(conn, now, incident_minutes=150)
        b = _baseline()
        assert b.sample_count == 108
        assert b.mean == pytest.approx((90 * 30 + 18 * 10) / 108, rel=0.02)
        assert "threads_running" not in _flagged()

    def test_sparse_incidents_are_still_excluded(self, db):
        """Incidents cover 30 of each band's 180 minutes (13% of the window):
        incident samples stay out, and the same reading is an anomaly."""
        conn, now = db
        _seed_same_hour(conn, now, incident_minutes=30)
        b = _baseline()
        assert b.sample_count == 90
        assert b.mean == pytest.approx(10.0, abs=0.01)
        assert _flagged()["threads_running"].severity == "critical"


class TestFallbackBaseline:
    def test_fallback_excludes_incident_samples_too(self, db):
        """Nothing in the same-hour band, so the 28-day fallback is used. Every
        fifth hourly sample is inside a short incident with a 10x value; the
        fallback used to exclude nothing and average them in."""
        conn, now = db
        clean = 0
        for k in range(3, 63):  # 3..62 hours ago: never in today's band
            ts = now - timedelta(hours=k)
            if k % 5 == 0:
                _incident(conn, ts - timedelta(minutes=1), ts + timedelta(minutes=1))
                _status(conn, ts, "Threads_running", 100)
            else:
                _status(conn, ts, "Threads_running", 10)
                clean += 1
        _status(conn, now - timedelta(seconds=30), "Threads_running", 40)
        conn.commit()
        reset_connections()
        b = _baseline()
        assert b.sample_count == clean
        assert b.mean == pytest.approx(10.0)

    def test_fallback_keeps_every_sample_when_incidents_are_dense(self, db):
        """The same rule in the fallback: incidents cover 20 of the last 28
        days, so their samples stay in."""
        conn, now = db
        _incident(conn, now - timedelta(days=21), now - timedelta(days=20, hours=1))
        start = now - timedelta(days=20)
        for d in range(20):  # back-to-back windows of under a day
            _incident(conn, start + timedelta(days=d), start + timedelta(days=d + 1, seconds=-1))
        total = 0
        for k in range(3, 63):
            _status(conn, now - timedelta(hours=k), "Threads_running", 20 + k % 7)
            total += 1
        _status(conn, now - timedelta(seconds=30), "Threads_running", 22)
        conn.commit()
        reset_connections()
        b = _baseline()
        assert b.sample_count == total


class TestLockFrequencyBaseline:
    """lock_frequency counts lock-wait rows per 5-minute bucket; a bucket
    with no lock waits has no row. Density is judged by the share of the
    window's TIME inside incidents, not by the share of these buckets: one
    lock storm fills many buckets in a few hours (see
    TestCustomBaselineIncidentExclusion in test_anomaly.py, where it must
    stay excluded)."""

    def _lock(self, conn, ts, n):
        conn.executemany("INSERT INTO lock_wait_snapshots (snapshot_time, server_id, wait_seconds)"
                         " VALUES (?, 'default', 5)",
                         [(_fmt(ts + timedelta(seconds=10 * i)),) for i in range(n)])

    def test_dense_incidents_keep_every_bucket(self, db):
        conn, now = db
        top = now.replace(minute=0, second=0)
        # Incidents cover days 1-6 back, 6 x 24h of the ~167.5h window (86%).
        for d in range(1, 7):
            end = top - timedelta(days=d - 1, hours=1)
            _incident(conn, end - timedelta(hours=23, minutes=59), end)
        buckets = []
        for m in range(60, 7 * 24 * 60 - 60, 10):  # every other 5-minute bucket
            ts = top - timedelta(minutes=m)
            inside = top - timedelta(days=6, hours=1) <= ts <= top - timedelta(hours=1)
            n = 20 if inside else 2
            self._lock(conn, ts, n)
            buckets.append(n)
        # Current: 20 lock waits in the last 5 minutes, as in most buckets.
        self._lock(conn, datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=4), 20)
        conn.commit()
        reset_connections()
        b = _baseline("lock_frequency")
        assert b.sample_count == len(buckets)
        assert b.mean == pytest.approx(sum(buckets) / len(buckets))
        assert "lock_frequency" not in _flagged()


class TestIncidentCoverage:
    def test_overlaps_are_merged_and_clipped_to_the_window(self, db):
        conn, now = db
        t0 = now.replace(minute=0, second=0) - timedelta(days=2)
        _incident(conn, t0 - timedelta(hours=1), t0 + timedelta(minutes=30))   # 30 min inside
        _incident(conn, t0 + timedelta(minutes=15), t0 + timedelta(minutes=45))  # overlaps: +15
        _incident(conn, t0 + timedelta(minutes=90), t0 + timedelta(hours=3))    # 30 min inside
        _incident(conn, t0 + timedelta(minutes=60), t0 + timedelta(minutes=60))  # zero length
        conn.execute("INSERT INTO incident_windows (server_id, start_time, end_time, severity,"
                     " involved_metrics, event_count, status) VALUES ('other', ?, ?, 'warning',"
                     " '[]', 1, 'resolved')", (_fmt(t0), _fmt(t0 + timedelta(hours=2))))
        conn.commit()
        reset_connections()
        ranges = [(_fmt(t0), _fmt(t0 + timedelta(hours=2)))]
        from storage.connection import get_mon_reader
        with get_mon_reader() as reader:
            assert anomaly._incident_coverage(reader, "default", ranges) == pytest.approx(75 / 120)
