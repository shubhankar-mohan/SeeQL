"""The WAL stays bounded while readers overlap back to back.

SQLite rewinds the WAL to its start only when no reader is still using it.
With readers that overlap back to back (dashboard, API, MCP and agent
queries), some reader always is, so the automatic PASSIVE checkpoints copy
pages back but never rewind it, and the WAL grows for as long as the reads
continue: with collector-like writes, and much faster during a retention
purge (here about ten times the size of the database).

Real SQLite file, real reader connections and threads; nothing is mocked.
`monitoring_db.wal_max_mb` is set low so a small database shows it.
"""

import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import config as config_module
import storage.retention as retention
from storage.connection import get_mon_connection, get_mon_reader, reset_connections

WAL_MAX_MB = 2


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days_ago)).isoformat()


def _seed(db_path, old_rows, recent_rows):
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": True, "busy_timeout_ms": 5000,
                          "wal_max_mb": WAL_MAX_MB},
        "retention": {"days": 90, "batch_rows": 500},
    }
    reset_connections()
    with get_mon_connection() as conn:
        for n, days in ((old_rows, 200), (recent_rows, 0.5)):
            if n:
                conn.execute(
                    "WITH RECURSIVE s(i) AS (SELECT 0 UNION ALL SELECT i + 1 FROM s WHERE i < ?) "
                    "INSERT INTO global_status_snapshots "
                    "(snapshot_time, server_id, variable_name, raw_value, per_second) "
                    "SELECT ?, 'srv', 'Var_' || (i % 300) || '_' || hex(randomblob(12)), i, i * 0.5 "
                    "FROM s", (n - 1, _iso(days)))
    with get_mon_connection() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


@contextmanager
def _readers_and_collector(db_path, rows_per_write=50):
    """Three readers overlapping back to back, a collector writing, and the
    WAL's peak size."""
    wal = f"{db_path}-wal"
    since = _iso(1)
    stop = threading.Event()
    stats = {"reads": [0, 0, 0], "peak": 0, "writes": 0}

    def reader(k):
        time.sleep(0.01 * k)                         # staggered: they overlap
        while not stop.is_set():
            with get_mon_reader() as conn:
                conn.execute(
                    "SELECT substr(variable_name, 1, 7), COUNT(*), AVG(per_second) "
                    "FROM global_status_snapshots WHERE snapshot_time >= ? "
                    "GROUP BY 1", (since,)).fetchall()
            stats["reads"][k] += 1

    def collector():
        while not stop.is_set():
            with get_mon_connection() as conn:
                conn.executemany(
                    "INSERT INTO global_status_snapshots "
                    "(snapshot_time, server_id, variable_name, raw_value) VALUES (?, 'srv', ?, 1)",
                    [(_iso(0), f"Var_{j}_{stats['writes']}") for j in range(rows_per_write)])
            stats["writes"] += 1
            time.sleep(0.01)

    def sampler():
        while not stop.is_set():
            if os.path.exists(wal):
                stats["peak"] = max(stats["peak"], os.path.getsize(wal))
            time.sleep(0.02)

    threads = [threading.Thread(target=reader, args=(k,)) for k in range(3)]
    threads += [threading.Thread(target=collector), threading.Thread(target=sampler)]
    for t in threads:
        t.start()
    try:
        time.sleep(0.2)
        yield stats
        time.sleep(0.3)
    finally:
        stop.set()
        for t in threads:
            t.join(10)
        reset_connections()


def test_wal_stays_bounded_during_a_purge(mon_db):
    _, db_path = mon_db
    _seed(db_path, old_rows=20_000, recent_rows=10_000)
    db_size = os.path.getsize(db_path)
    with _readers_and_collector(db_path) as stats:
        results = retention.run_retention_cleanup()

    assert results["global_status_snapshots"] == 20_000
    assert min(stats["reads"]) > 5, "the readers did not run during the purge"
    # Before: about ten times the database.
    assert stats["peak"] < db_size, (
        f"WAL peaked at {stats['peak'] / 2**20:.1f} MB; database is {db_size / 2**20:.1f} MB")


def test_wal_stays_bounded_under_steady_writes(mon_db):
    _, db_path = mon_db
    _seed(db_path, old_rows=0, recent_rows=10_000)
    with _readers_and_collector(db_path, rows_per_write=200) as stats:
        time.sleep(2)

    assert min(stats["reads"]) > 5 and stats["writes"] > 20
    assert stats["peak"] < 3 * WAL_MAX_MB * 2**20, (
        f"WAL peaked at {stats['peak'] / 2**20:.1f} MB with wal_max_mb {WAL_MAX_MB}")
