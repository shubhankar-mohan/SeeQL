"""Retention must be safe on a large, long-neglected monitoring DB.

An install can hold months of history (tens of GB) by the time retention
first runs. Three properties matter at that size:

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
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

import config as config_module
import storage.connection as connection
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


class _BatchRecorder:
    """Stands in for the writer lock and records how many rows each hold
    deleted (counted by a delete trigger). Rows, not seconds, so the tests do
    not depend on how loaded the machine is: a slower machine only makes the
    batches smaller."""

    def __init__(self, counter):
        self._lock = threading.Lock()
        self._counter = counter
        self.batches: list[int] = []

    def __enter__(self):
        self._lock.acquire()
        self._before = self._counter[0]

    def __exit__(self, *exc):
        rows = self._counter[0] - self._before
        if rows:
            self.batches.append(rows)
        self._lock.release()


class TestBatchesAreTimeBounded:
    """A 10,000-row batch held the writer lock for up to 5.9 s on a six-month
    DB (indexes whose keys are spread across the table make each deleted row
    touch its own page). Collectors waited up to 5.4 s, and other processes,
    whose busy timeout is 5 s, fail. A slow batch must shrink the next one."""

    def _slow_deletes(self, monkeypatch, per_row_us):
        """Each deleted row busy-waits ``per_row_us``; returns the row counter."""
        counter = [0]

        def pause(us):
            counter[0] += 1
            end = time.perf_counter() + us / 1e6
            while time.perf_counter() < end:
                pass

        with get_mon_connection() as conn:
            conn.create_function("pause_us", 1, pause)
            conn.execute("CREATE TEMP TRIGGER slow_delete AFTER DELETE ON "
                         f"global_status_snapshots BEGIN SELECT pause_us({per_row_us}); END")
        recorder = _BatchRecorder(counter)
        monkeypatch.setattr(connection, "_mon_lock", recorder)
        return recorder

    def test_slow_batches_shrink_so_each_holds_the_lock_briefly(self, mon_db, monkeypatch):
        _, db_path = mon_db
        _configure(db_path, retention={"batch_rows": 16000})
        monkeypatch.setattr(retention, "_BATCH_TARGET_SEC", 0.1)
        monkeypatch.setattr(retention, "RETENTION_TABLES",
                            {"global_status_snapshots": "snapshot_time"})
        _seed_status_rows(8000, days_ago=200)
        # ~0.2 ms per deleted row: ~500 rows fit the 0.1 s target.
        recorder = self._slow_deletes(monkeypatch, 200)

        results = retention.run_retention_cleanup()

        assert results["global_status_snapshots"] == 8000
        first, *rest = recorder.batches
        assert first == 4000, "the first batch is a quarter of batch_rows"
        assert rest and max(rest) <= 1000, f"later batches stay large: {recorder.batches}"

    def test_a_slow_table_starts_its_next_pass_at_the_size_it_learned(self, mon_db, monkeypatch):
        """The size guard re-runs the purge several times in one run. A table
        whose deletes are slow must not start each pass with a big batch."""
        _, db_path = mon_db
        _configure(db_path, retention={"batch_rows": 8000})
        monkeypatch.setattr(retention, "_BATCH_TARGET_SEC", 0.1)
        monkeypatch.setattr(retention, "RETENTION_TABLES",
                            {"global_status_snapshots": "snapshot_time"})
        _seed_status_rows(3000, days_ago=200)
        _seed_status_rows(3000, days_ago=100)
        recorder = self._slow_deletes(monkeypatch, 300)   # ~330 rows per 0.1 s
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        sizers: dict = {}
        retention._delete_older_than(150, now, sizers)
        first_pass = len(recorder.batches)

        retention._delete_older_than(50, now, sizers)

        assert _count_status_rows() == 0
        second = recorder.batches[first_pass:]
        assert second[0] <= 1000, (
            f"second pass started with a {second[0]}-row batch: {recorder.batches}")

    def test_batch_size_shrinks_after_a_slow_batch_and_grows_back_slowly(self, monkeypatch):
        monkeypatch.setattr(retention, "_BATCH_TARGET_SEC", 0.5)
        sizer = retention._BatchSizer(10_000)
        assert sizer.rows == 2_500              # starts at a quarter

        sizer.update(0.01)                      # fast: grow by a quarter
        assert sizer.rows == 3_125
        for _ in range(50):
            sizer.update(0.01)
        assert sizer.rows == 10_000             # never above batch_rows

        sizer.update(5.0)                       # 10x too slow
        assert sizer.rows == 1_000
        sizer.update(50.0)                      # never below the floor
        assert sizer.rows == retention._MIN_BATCH_ROWS
        sizer.update(0.4)                       # near the target: keep
        assert sizer.rows == retention._MIN_BATCH_ROWS

    def test_floor_never_exceeds_a_small_configured_batch(self):
        sizer = retention._BatchSizer(100)
        assert sizer.rows == 100
        assert sizer.update(9.0) == 100


@pytest.fixture(autouse=True)
def _reset_after():
    yield
    reset_connections()
