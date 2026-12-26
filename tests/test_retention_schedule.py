"""SeeQL's own retention must run soon after start, and never twice at once.

The daily job used a bare 24 h IntervalTrigger, so its first run came a full
day after process start, and every restart reset that clock: after a deploy
the database got no retention for a day, and a container restarted more often
than daily never ran it at all.
"""

import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import create_autospec

import pytest

import config as config_module
import scheduler.runner as runner
import storage.retention as retention
from storage.connection import get_mon_connection, get_mon_reader, reset_connections


def _config(db_path, **retention_cfg):
    return {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "intervals": {"fast_loop": 3600, "medium_loop": 3600, "slow_loop": 3600,
                      "retention_loop": 86400},
        "retention": {"days": 90, **retention_cfg},
        "agent": {"enabled": False},
    }


class TestRetentionRunsSoonAfterStart:
    def test_first_run_is_minutes_after_start_then_daily(self, tmp_path):
        config_module._config = _config(tmp_path / "m.db")
        sched = runner.create_scheduler()
        sched.start(paused=True)
        try:
            job = sched.get_job("retention_loop")
            first = job.next_run_time
            wait = (first - datetime.now(timezone.utc)).total_seconds()
            assert 0 < wait <= retention.DEFAULT_START_DELAY_SEC + 5, (
                f"first retention run is {wait / 3600:.1f} h after start")
            assert job.trigger.get_next_fire_time(first, first) - first == timedelta(days=1)
        finally:
            sched.shutdown(wait=False)

    def test_start_delay_is_configurable(self, tmp_path):
        config_module._config = _config(tmp_path / "m.db", start_delay_seconds=600)
        sched = runner.create_scheduler()
        sched.start(paused=True)
        try:
            wait = (sched.get_job("retention_loop").next_run_time
                    - datetime.now(timezone.utc)).total_seconds()
            assert 590 < wait <= 605
        finally:
            sched.shutdown(wait=False)

    def test_first_run_really_fires(self, tmp_path, monkeypatch):
        config_module._config = _config(tmp_path / "m.db", start_delay_seconds=0)
        fired = threading.Event()
        fake = create_autospec(retention.run_retention_cleanup,
                               side_effect=lambda: fired.set() or {})
        monkeypatch.setattr(runner, "run_retention_cleanup", fake)
        sched = runner.create_scheduler()
        sched.start()
        try:
            assert fired.wait(5), "retention did not run within 5 s of start"
        finally:
            sched.shutdown(wait=True)
        assert fake.call_count == 1

    def test_late_first_run_still_runs(self, tmp_path):
        """A long startup (initial collection on a big DB) or a busy thread
        pool can start the job after its slot. The scheduler's default 60 s
        misfire grace would drop it and wait another day."""
        config_module._config = _config(tmp_path / "m.db")
        sched = runner.create_scheduler()
        sched.start(paused=True)
        try:
            job = sched.get_job("retention_loop")
            assert job.misfire_grace_time is None
            assert job.max_instances == 1
        finally:
            sched.shutdown(wait=False)

    def test_bad_delay_falls_back_to_default(self, tmp_path):
        config_module._config = _config(tmp_path / "m.db", start_delay_seconds="soon")
        assert retention.retention_start_delay() == retention.DEFAULT_START_DELAY_SEC


class TestRetentionRunsDoNotOverlap:
    def test_second_run_while_one_is_in_progress_is_skipped(self, mon_db):
        _, db_path = mon_db
        config_module._config = _config(db_path, batch_rows=100)
        reset_connections()
        stale = (datetime.now(timezone.utc) - timedelta(days=200)).replace(tzinfo=None).isoformat()
        with get_mon_connection() as conn:
            conn.executemany(
                "INSERT INTO global_status_snapshots "
                "(snapshot_time, server_id, variable_name, raw_value) VALUES (?,?,?,?)",
                [(stale, "default", "Threads_running", "1")] * 1000,
            )
            # Each deleted row costs ~1 ms, so the first run lasts about a second.
            conn.create_function("pause_ms", 1, lambda ms: time.sleep(ms / 1000))
            conn.execute(
                "CREATE TEMP TRIGGER slow_delete AFTER DELETE ON global_status_snapshots "
                "BEGIN SELECT pause_ms(1); END")

        first: dict = {}
        t = threading.Thread(target=lambda: first.update(r=retention.run_retention_cleanup()))
        t.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with get_mon_reader() as r:
                if r.execute("SELECT COUNT(*) FROM global_status_snapshots").fetchone()[0] < 1000:
                    break
            time.sleep(0.01)

        t0 = time.monotonic()
        second = retention.run_retention_cleanup()
        took = time.monotonic() - t0
        t.join(30)

        assert second == {}, "a second run must not start while one is in progress"
        assert took < 0.3
        assert first["r"]["global_status_snapshots"] == 1000


@pytest.fixture(autouse=True)
def _reset_after():
    yield
    reset_connections()
