"""
Data retention cleanup for the monitoring SQLite database.

Runs on schedule (daily) to delete old data and keep the database
from growing unbounded. Default retention: 90 days.

Each table has its own timestamp column name, so we handle them
individually.

Deletes run in small committed batches and the file is never VACUUMed:
freed pages go to SQLite's freelist and are reused by new inserts, so the
file stops growing without being rewritten. See run_retention_cleanup().
"""

import os
import threading
import time
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import get_config
from storage.connection import get_mon_connection

logger = logging.getLogger(__name__)

# table_name -> timestamp_column
RETENTION_TABLES = {
    "query_digest_snapshots": "snapshot_time",
    "processlist_snapshots": "snapshot_time",
    "lock_wait_snapshots": "snapshot_time",
    "transaction_snapshots": "snapshot_time",
    "metadata_lock_snapshots": "snapshot_time",
    "global_status_snapshots": "snapshot_time",
    "innodb_metric_snapshots": "snapshot_time",
    "wait_event_snapshots": "snapshot_time",
    "table_io_snapshots": "snapshot_time",
    "schema_snapshots": "snapshot_time",
    "ddl_changes": "detected_at",
    "buffer_pool_snapshots": "snapshot_time",
    "agent_analyses": "analyzed_at",
    "gcp_metric_snapshots": "snapshot_time",
    "slow_query_log": "snapshot_time",
    "unused_index_snapshots": "snapshot_time",
    "redundant_index_snapshots": "snapshot_time",
    "global_variable_snapshots": "snapshot_time",
    "innodb_status_snapshots": "snapshot_time",
    "execution_stage_snapshots": "snapshot_time",
    "explain_captures": "captured_at",
    "alert_history": "fired_at",
    "replication_lag_snapshots": "snapshot_time",
    "anomaly_events": "detected_at",
    "incident_windows": "start_time",
    "inbound_alerts": "received_at",
    "investigations": "started_at",
    "investigation_samples": "sampled_at",
    "investigation_findings": "created_at",
}

# Per-table retention overrides. If a table is listed here, it uses its own
# retention period (in days) regardless of the global default. Incident
# records and DDL history are postmortem evidence — worth keeping longer than
# raw metrics.
PER_TABLE_RETENTION_DAYS = {
    "incident_windows": 365,    # 1 year — incidents are high-value history
    "anomaly_events": 90,       # 3 months — raw anomaly events
    "ddl_changes": 365,         # 1 year — schema history
    "agent_analyses": 180,      # 6 months — LLM reasoning log
    "alert_history": 180,       # 6 months
    "inbound_alerts": 180,      # 6 months — raw webhook payloads (debug)
    "investigations": 180,      # 6 months — investigation records
    "investigation_samples": 30,  # 1 month — Phase 3 sampling data
    "investigation_findings": 180,  # 6 months — per-phase findings
}


# Rows deleted per committed batch. Each batch holds the writer lock only for
# its own DELETE, so collectors keep writing while a large backlog is purged.
DEFAULT_BATCH_ROWS = 10_000

# Pause between batches so threads waiting on the writer lock get it.
# threading.Lock is not FIFO: without a pause the purge loop re-acquires the
# lock immediately and collectors still starve.
_BATCH_PAUSE_SEC = 0.05

# Seconds from process start to the first run (``retention.start_delay_seconds``),
# then every ``intervals.retention_loop``. A bare daily interval first ran a
# full day after start, and every restart reset that clock.
DEFAULT_START_DELAY_SEC = 300

# Held for a whole run: a second run in this process skips instead of
# deleting alongside the first.
_run_lock = threading.Lock()


def _retention_for(table: str, default_days: int) -> int:
    """Resolve retention for a table, applying per-table overrides first.

    Config can also override via `retention.overrides` in settings.yaml:

        retention:
          days: 90
          overrides:
            incident_windows: 180
    """
    cfg_overrides = get_config().get("retention", {}).get("overrides", {}) or {}
    if table in cfg_overrides:
        try:
            return int(cfg_overrides[table])
        except (TypeError, ValueError):
            # A malformed override (e.g. a YAML typo like `alert_history: ninety`)
            # must not abort the whole retention run — fall back to the default.
            logger.warning(
                "Invalid retention override for %r (%r); using default %d days",
                table, cfg_overrides[table], default_days,
            )
            return default_days
    if table in PER_TABLE_RETENTION_DAYS:
        return PER_TABLE_RETENTION_DAYS[table]
    return default_days


_RETENTION_KEYS = {"days", "batch_rows", "overrides", "start_delay_seconds"}


def _warn_ignored_retention_keys(retention_cfg: dict) -> None:
    """Per-table days written directly under `retention:` do nothing.

    The shipped settings.yaml itself once had `processlist_snapshots: 7` and
    `lock_snapshots: 30` there, so everything was quietly kept for the global
    default. Say so instead of ignoring them silently.
    """
    ignored = sorted(set(retention_cfg) - _RETENTION_KEYS)
    if ignored:
        logger.warning(
            "Ignoring retention keys %s: per-table days belong under retention.overrides "
            "(keyed by table name)", ignored)
    unknown = sorted(set(retention_cfg.get("overrides") or {}) - set(RETENTION_TABLES))
    if unknown:
        logger.warning("retention.overrides names unknown tables %s; they are ignored", unknown)


def _get_db_path() -> Path:
    """Resolve the monitoring DB file path."""
    config = get_config()
    return Path(config.get("monitoring_db", {}).get("path", "data/mysql_monitor.db"))


def retention_start_delay() -> float:
    """Seconds from process start to the first run (``retention.start_delay_seconds``)."""
    raw = get_config().get("retention", {}).get("start_delay_seconds", DEFAULT_START_DELAY_SEC)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        logger.warning("Invalid retention.start_delay_seconds %r; using %d",
                       raw, DEFAULT_START_DELAY_SEC)
        return DEFAULT_START_DELAY_SEC


def retention_first_run_at() -> datetime:
    """When the scheduler should run retention first: a few minutes from now."""
    return datetime.now(timezone.utc) + timedelta(seconds=retention_start_delay())


def _batch_rows() -> int:
    """Rows per committed DELETE batch (``retention.batch_rows``)."""
    raw = get_config().get("retention", {}).get("batch_rows", DEFAULT_BATCH_ROWS)
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        logger.warning("Invalid retention.batch_rows %r; using %d", raw, DEFAULT_BATCH_ROWS)
        return DEFAULT_BATCH_ROWS


def _delete_table_older_than(table: str, ts_col: str, cutoff: str, batch_rows: int) -> int:
    """Delete rows with ``ts_col < cutoff`` in batches, committing each one.

    Every batch takes and releases the writer lock through its own
    ``get_mon_connection()`` block, so a backlog of millions of rows never
    holds the lock (and every collector) for the whole purge, and a failure
    part-way through keeps the batches already committed. Raises on failure.
    """
    deleted_total = 0
    while True:
        with get_mon_connection() as conn:
            cursor = conn.execute(
                f"DELETE FROM {table} WHERE rowid IN ("
                f"SELECT rowid FROM {table} WHERE {ts_col} < ? LIMIT ?)",
                (cutoff, batch_rows),
            )
            deleted = cursor.rowcount
        deleted_total += deleted
        if deleted < batch_rows:
            return deleted_total
        time.sleep(_BATCH_PAUSE_SEC)


def _delete_older_than(retention_days: int, now: datetime | None = None) -> dict[str, int]:
    """Delete rows older than ``retention_days`` from every retention table,
    respecting per-table overrides.

    Returns table -> rows deleted, or -1 for a table whose cleanup failed.
    One table failing does not stop the others.
    """
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    batch_rows = _batch_rows()
    results: dict[str, int] = {}

    for table, ts_col in RETENTION_TABLES.items():
        table_days = _retention_for(table, retention_days)
        cutoff = (now - timedelta(days=table_days)).isoformat()
        started = time.monotonic()
        try:
            deleted = _delete_table_older_than(table, ts_col, cutoff, batch_rows)
        except Exception as e:
            logger.warning(f"  {table}: cleanup failed: {e}")
            results[table] = -1
            continue
        results[table] = deleted
        if deleted > 0:
            logger.info(
                f"  {table}: deleted {deleted} rows (kept {table_days}d) "
                f"in {time.monotonic() - started:.1f}s"
            )

    return results


def _live_data_bytes() -> int:
    """Bytes of the DB file holding live data: pages minus the freelist.

    The file itself never shrinks without VACUUM, so the size guard must
    measure this instead of ``os.path.getsize``.
    """
    with get_mon_connection() as conn:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return (page_count - freelist) * page_size


def _truncate_wal() -> None:
    """Checkpoint and truncate the WAL after a purge.

    A large purge grows the -wal file, and SQLite keeps reusing it at that
    size. A TRUNCATE checkpoint gives the space back. Best effort: if a
    reader blocks the checkpoint, the next one completes it.
    """
    try:
        with get_mon_connection() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception as e:
        logger.debug(f"WAL checkpoint after retention skipped: {e}")


def check_db_size() -> bool:
    """
    Check if the live data in the SQLite DB exceeds the configured max size.

    If it does, aggressively reduce retention (halving days each round)
    until live data is under the limit or retention hits 1 day.

    Live data is page_count minus freelist pages: retention never VACUUMs, so
    the file keeps its size and freed pages are reused instead.

    Returns True if the DB is within limits, False if it could not be
    brought under the limit.
    """
    config = get_config()

    # Env var wins over config
    max_size_mb = int(os.environ.get(
        "SEEQL_DB_MAX_SIZE_MB",
        config.get("monitoring_db", {}).get("max_size_mb", 5000),
    ))
    max_size_bytes = max_size_mb * 1024 * 1024

    db_path = _get_db_path()
    if not db_path.exists():
        return True

    current_size = _live_data_bytes()
    if current_size <= max_size_bytes:
        return True

    logger.warning(
        f"DB live data {current_size / (1024*1024):.1f} MB exceeds limit of {max_size_mb} MB. "
        f"Running aggressive retention cleanup."
    )

    # Start with configured retention, halve each round
    retention_days = config.get("retention", {}).get("days", 90)

    while current_size > max_size_bytes and retention_days > 1:
        retention_days = max(1, retention_days // 2)
        logger.warning(f"Aggressive cleanup: trimming to {retention_days} day(s) retention")
        _delete_older_than(retention_days)
        current_size = _live_data_bytes()
        logger.info(f"DB live data after cleanup: {current_size / (1024*1024):.1f} MB")

    _truncate_wal()

    if current_size > max_size_bytes:
        logger.error(
            f"DB live data {current_size / (1024*1024):.1f} MB still exceeds limit of "
            f"{max_size_mb} MB after aggressive cleanup with 1-day retention."
        )
        return False

    return True


def run_retention_cleanup() -> dict[str, int]:
    """
    Delete rows older than the configured retention period, respecting
    per-table overrides.

    Deletes run in committed batches of ``retention.batch_rows`` (default
    10,000), releasing the writer lock between batches. The file is not
    VACUUMed: on a multi-GB DB that needs as much free disk again, locks out
    every writer for minutes, and with ``temp_store = MEMORY`` builds its copy
    in RAM. Freed pages are reused, so the file stops growing instead.

    Only one run at a time: a call made while another is in progress logs
    and returns an empty dict.

    Returns:
        Dict of table_name -> rows_deleted (-1 if that table's cleanup failed).
    """
    if not _run_lock.acquire(blocking=False):
        logger.warning("Retention cleanup already running; skipping this run")
        return {}
    try:
        return _run_retention_cleanup()
    finally:
        _run_lock.release()


def _run_retention_cleanup() -> dict[str, int]:
    config = get_config()
    retention_days = config.get("retention", {}).get("days", 90)
    _warn_ignored_retention_keys(config.get("retention", {}) or {})

    logger.info(
        f"Running retention cleanup: default {retention_days}d "
        f"(per-table overrides: {PER_TABLE_RETENTION_DAYS})"
    )

    results = _delete_older_than(retention_days)
    total_deleted = sum(n for n in results.values() if n > 0)
    if total_deleted:
        _truncate_wal()

    logger.info(f"Retention cleanup complete: {total_deleted} total rows deleted")

    # Check DB size limits after normal cleanup
    check_db_size()

    return results
