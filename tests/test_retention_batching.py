"""Retention must be safe on a large, long-neglected monitoring DB.

Production had 5.5 months / ~19 GB of history when retention first started
working. Three properties matter at that size:

* Deletes are committed in bounded batches. One giant DELETE holds the
  writer lock (and every collector behind it) for as long as the purge
  takes, and a failure part-way through throws the whole purge away.
* No VACUUM. On a multi-GB file it needs as much free space again, holds
  an exclusive lock for minutes, and with ``temp_store = MEMORY`` builds
  its temporary copy in RAM, which OOM-kills a memory-capped container.
  Freed pages go to the freelist and are reused, so the file stops growing.
* The ``max_size_mb`` guard measures live data, not the file size. Without
  VACUUM the file never shrinks, so a file-size guard would keep halving
  retention down to one day and delete nearly all history.
"""

import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

import config as config_module
import storage.retention as retention
from storage.connection import get_mon_connection, reset_connections


def _configure(db_path, **extra):
    cfg = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "retention": {"days": 90},
    }
    for section, values in extra.items():
        cfg.setdefault(section, {}).update(values)
    config_module._config = cfg
    reset_connections()


def _iso_days_ago(days: float) -> str:
    return (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)).isoformat()


def _seed_status_rows(n: int, days_ago: float, payload: str = "1"):
    with get_mon_connection() as conn:
        conn.executemany(
            "INSERT INTO global_status_snapshots "
            "(snapshot_time, server_id, variable_name, raw_value) VALUES (?,?,?,?)",
            [(_iso_days_ago(days_ago), "default", "Threads_running", payload)] * n,
        )


def _count_status_rows() -> int:
    with get_mon_connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM global_status_snapshots").fetchone()[0]


class TestBatchedRetention:
    def test_deletes_stale_rows_across_many_batches_and_keeps_fresh(self, mon_db):
        _, db_path = mon_db
        _configure(db_path, retention={"batch_rows": 100})
        _seed_status_rows(1050, days_ago=200)
        _seed_status_rows(30, days_ago=1)

        results = retention.run_retention_cleanup()

        assert results["global_status_snapshots"] == 1050
        assert _count_status_rows() == 30

    def test_each_batch_is_committed_before_the_next(self, mon_db, monkeypatch):
        """A failure in batch 3 must not undo batches 1 and 2: proof that the
        purge is not one long transaction holding the writer lock."""
        _, db_path = mon_db
        _configure(db_path, retention={"batch_rows": 100})
        _seed_status_rows(500, days_ago=200)

        real = retention.get_mon_connection
        calls = {"n": 0}

        @contextmanager
        def failing_third_batch():
            calls["n"] += 1
            with real() as conn:
                if calls["n"] == 3:
                    raise RuntimeError("simulated failure in batch 3")
                yield conn

        monkeypatch.setattr(retention, "get_mon_connection", failing_third_batch)
        monkeypatch.setattr(retention, "RETENTION_TABLES",
                            {"global_status_snapshots": "snapshot_time"})
        retention.run_retention_cleanup()
        monkeypatch.setattr(retention, "get_mon_connection", real)

        assert _count_status_rows() == 300

    def test_freed_pages_stay_on_the_freelist(self, mon_db):
        """No VACUUM: the deleted rows' pages are kept for reuse."""
        _, db_path = mon_db
        _configure(db_path, retention={"batch_rows": 500})
        _seed_status_rows(3000, days_ago=200, payload="x" * 200)

        retention.run_retention_cleanup()

        with get_mon_connection() as conn:
            assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 0

    def test_wal_is_truncated_after_cleanup(self, mon_db):
        _, db_path = mon_db
        _configure(db_path, monitoring_db={"wal_mode": True}, retention={"batch_rows": 500})
        _seed_status_rows(3000, days_ago=200, payload="x" * 200)

        retention.run_retention_cleanup()

        wal = f"{db_path}-wal"
        assert not os.path.exists(wal) or os.path.getsize(wal) == 0


class TestSizeGuardUsesLiveData:
    def test_file_bloated_by_freed_pages_does_not_trigger_aggressive_cleanup(self, mon_db):
        """3 MB file, almost all of it freelist. Live data is far below the
        1 MB limit, so 8-day-old rows must survive."""
        _, db_path = mon_db
        _configure(db_path, monitoring_db={"max_size_mb": 1})
        _seed_status_rows(3000, days_ago=200, payload="x" * 1000)
        with get_mon_connection() as conn:
            conn.execute("DELETE FROM global_status_snapshots")
        assert os.path.getsize(db_path) > 1024 * 1024
        _seed_status_rows(10, days_ago=8)

        assert retention.check_db_size() is True
        assert _count_status_rows() == 10

    def test_live_data_over_the_limit_is_trimmed(self, mon_db):
        _, db_path = mon_db
        _configure(db_path, monitoring_db={"max_size_mb": 1}, retention={"batch_rows": 500})
        _seed_status_rows(3000, days_ago=60, payload="x" * 1000)
        _seed_status_rows(5, days_ago=0.01)

        assert retention.check_db_size() is True
        assert _count_status_rows() == 5


@pytest.fixture(autouse=True)
def _reset_after():
    yield
    reset_connections()
