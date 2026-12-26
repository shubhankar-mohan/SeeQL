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

import math
import os
import threading
import time
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import get_config
from storage.connection import get_mon_connection, get_mon_reader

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
    "anomaly_events": 90,       # 3 months — raw anomaly events (longer while their window is kept)
    "ddl_changes": 365,         # 1 year — schema history
    "agent_analyses": 180,      # 6 months — LLM reasoning log (longer while a kept window links it)
    "alert_history": 180,       # 6 months
    "inbound_alerts": 180,      # 6 months — raw webhook payloads (debug)
    "investigations": 180,      # 6 months — investigation records
    "investigation_samples": 30,  # 1 month — Phase 3 sampling data
    "investigation_findings": 180,  # 6 months — per-phase findings
}

# Rows past their own cutoff that a kept parent still refers to stay with it.
# incident_windows (365 d) outlive their anomaly_events (90 d) and the
# agent_analyses they link to (180 d); without this a year of incidents
# showed event counts with no events and linked to deleted analyses. These
# tables are purged after the others, so a parent and the rows it refers to
# go in the same run.
_KEEP_WHILE_REFERENCED = {
    "anomaly_events": (
        "incident_id IS NOT NULL AND incident_id IN (SELECT id FROM incident_windows)"),
    "agent_analyses": (
        "id IN (SELECT analysis_id FROM incident_windows WHERE analysis_id IS NOT NULL) "
        "OR id IN (SELECT analysis_id FROM investigations WHERE analysis_id IS NOT NULL)"),
}

# Rows deleted per committed batch. Each batch holds the writer lock only for
# its own DELETE, so collectors keep writing while a large backlog is purged.
DEFAULT_BATCH_ROWS = 10_000

# A batch should hold the writer lock about this long. Deleting from an index
# whose keys are spread across the table touches one page per row, so 10,000
# rows can hold the lock for seconds: collectors wait, and other processes
# (MCP server, external scripts) give up after their 5 s busy timeout.
_BATCH_TARGET_SEC = 0.5
_MIN_BATCH_ROWS = 500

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

DEFAULT_MAX_SIZE_MB = 5000
# The size guard brings live data back to this fraction of max_size_mb, so a
# day's growth still fits under the limit before the next run.
_SIZE_LOW_WATER = 0.9
_MIN_RETENTION_DAYS = 1.0
# Each guard pass re-estimates from the new size and cuts at least 10% more
# history, so a few are enough; the bound keeps one run from looping on a DB
# whose size sits mostly in tables with their own retention.
_MAX_GUARD_PASSES = 10

# Outcome of the last run in this process; see retention_status().
_status: dict = {}

# seeql_state key holding when the last run that had no failed table ended
# (UTC, ISO). `seeql run --once` runs retention when it is a day old.
LAST_SUCCESS_KEY = "retention.last_success"
ONCE_INTERVAL = timedelta(hours=24)


def _override_days(table: str) -> int | None:
    """A table's own retention in days, or None if it follows the default."""
    cfg_overrides = get_config().get("retention", {}).get("overrides", {}) or {}
    if table in cfg_overrides:
        try:
            return int(cfg_overrides[table])
        except (TypeError, ValueError):
            # A malformed override (e.g. a YAML typo like `alert_history: ninety`)
            # must not abort the whole retention run — fall back to the default.
            logger.warning(
                "Invalid retention override for %r (%r); using the default",
                table, cfg_overrides[table],
            )
            return None
    return PER_TABLE_RETENTION_DAYS.get(table)


def _retention_for(table: str, default_days: int) -> int:
    """Resolve retention for a table, applying per-table overrides first.

    Config can also override via `retention.overrides` in settings.yaml:

        retention:
          days: 90
          overrides:
            incident_windows: 180
    """
    days = _override_days(table)
    return default_days if days is None else days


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


class _BatchSizer:
    """Rows per DELETE batch, sized so one batch holds the writer lock for
    about ``_BATCH_TARGET_SEC``.

    Starts at a quarter of ``retention.batch_rows``. After a slow batch the
    next one shrinks in proportion at once (not below ``_MIN_BATCH_ROWS``);
    after a fast one it grows back by a quarter, up to ``batch_rows``. Each
    table has its own, kept for the whole run, so a table whose deletes are
    slow starts each size-guard pass at the size it learned.
    """

    def __init__(self, max_rows: int):
        self.max_rows = max_rows
        self.floor = min(_MIN_BATCH_ROWS, max_rows)
        self.rows = max(self.floor, max_rows // 4)

    def update(self, held_sec: float) -> int:
        if held_sec > _BATCH_TARGET_SEC:
            self.rows = max(self.floor, int(self.rows * _BATCH_TARGET_SEC / held_sec))
        elif held_sec < _BATCH_TARGET_SEC / 2:
            self.rows = min(self.max_rows, self.rows + max(1, self.rows // 4))
        return self.rows


def _delete_table_older_than(table: str, ts_col: str, cutoff: str, sizer: _BatchSizer) -> int:
    """Delete rows with ``ts_col < cutoff`` in batches, committing each one.

    Every batch takes and releases the writer lock through its own
    ``get_mon_connection()`` block, so a backlog of millions of rows never
    holds the lock (and every collector) for the whole purge, and a failure
    part-way through keeps the batches already committed. Each batch's lock
    hold sizes the next (see ``_BatchSizer``). Raises on failure.
    """
    keep = _KEEP_WHILE_REFERENCED.get(table)
    where = f"{ts_col} < ?" + (f" AND NOT ({keep})" if keep else "")
    deleted_total = 0
    while True:
        batch_rows = sizer.rows
        with get_mon_connection() as conn:
            held_from = time.monotonic()
            cursor = conn.execute(
                f"DELETE FROM {table} WHERE rowid IN ("
                f"SELECT rowid FROM {table} WHERE {where} LIMIT ?)",
                (cutoff, batch_rows),
            )
            deleted = cursor.rowcount
        sizer.update(time.monotonic() - held_from)  # includes the commit
        deleted_total += deleted
        if deleted < batch_rows:
            return deleted_total
        time.sleep(_BATCH_PAUSE_SEC)


def _delete_older_than(retention_days: float, now: datetime | None = None,
                       sizers: dict[str, _BatchSizer] | None = None) -> dict[str, int]:
    """Delete rows older than ``retention_days`` from every retention table,
    respecting per-table overrides. ``sizers`` (table -> batch sizer) carries
    batch sizes from one pass of a run to the next.

    Returns table -> rows deleted, or -1 for a table whose cleanup failed.
    One table failing does not stop the others.
    """
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    sizers = {} if sizers is None else sizers
    max_rows = _batch_rows()
    results: dict[str, int] = {}

    # Parents first: a table that keeps rows a parent refers to goes last.
    for table, ts_col in sorted(RETENTION_TABLES.items(),
                                key=lambda item: item[0] in _KEEP_WHILE_REFERENCED):
        table_days = _retention_for(table, retention_days)
        cutoff = (now - timedelta(days=table_days)).isoformat()
        started = time.monotonic()
        try:
            sizer = sizers.setdefault(table, _BatchSizer(max_rows))
            deleted = _delete_table_older_than(table, ts_col, cutoff, sizer)
        except Exception as e:
            logger.warning(f"  {table}: cleanup failed: {e}")
            results[table] = -1
            continue
        results[table] = deleted
        if deleted > 0:
            logger.info(
                f"  {table}: deleted {deleted} rows (kept {table_days:g}d) "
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


def _max_size_mb() -> float:
    """``monitoring_db.max_size_mb``; the ``SEEQL_DB_MAX_SIZE_MB`` env var wins."""
    raw = os.environ.get(
        "SEEQL_DB_MAX_SIZE_MB",
        get_config().get("monitoring_db", {}).get("max_size_mb", DEFAULT_MAX_SIZE_MB),
    )
    try:
        return float(raw)
    except (TypeError, ValueError):
        logger.warning("Invalid max_size_mb %r; using %d", raw, DEFAULT_MAX_SIZE_MB)
        return float(DEFAULT_MAX_SIZE_MB)


def _history_days(now: datetime) -> float | None:
    """Age in days of the oldest row in the tables that follow the default
    retention (the ones the size guard shortens). None if they are empty.

    One MIN() per table on its time index: cheap at any size.
    """
    oldest = None
    with get_mon_reader() as conn:
        for table, ts_col in RETENTION_TABLES.items():
            if _override_days(table) is not None:
                continue
            value = conn.execute(f"SELECT MIN({ts_col}) FROM {table}").fetchone()[0]
            try:
                ts = datetime.fromisoformat(str(value)[:19]) if value else None
            except ValueError:
                ts = None
            if ts is not None and (oldest is None or ts < oldest):
                oldest = ts
    if oldest is None:
        return None
    return max(0.0, (now - oldest).total_seconds() / 86400)


def _size_guard(now: datetime, results: dict[str, int],
                sizers: dict[str, _BatchSizer] | None = None) -> tuple[bool, float | None]:
    """Shorten the default retention until live data fits ``max_size_mb``.

    Once live data passes ``_SIZE_LOW_WATER`` of the limit, cut history back
    to the days that hold that much: live bytes per day of history is
    measured, not guessed, so a run removes about what the days since the
    last run added and the kept history holds steady. A cut that frees less
    than expected (sparse old history, size in tables with their own
    retention) is re-estimated from the new size, at most
    ``_MAX_GUARD_PASSES`` times. Never below one day, never above the
    configured days; tables with their own retention are not shortened.

    Adds its deletions to ``results``. Returns (live data within the limit,
    the shortened retention in days or None if it did not cut).
    """
    configured = get_config().get("retention", {}).get("days", 90)
    max_mb = _max_size_mb()
    max_bytes = max_mb * 2**20
    low_water = max_bytes * _SIZE_LOW_WATER
    live = _live_data_bytes()
    if live <= low_water:
        return True, None

    logger.info(
        f"DB live data {live / 2**20:.1f} MB is over {_SIZE_LOW_WATER:.0%} of the "
        f"{max_mb:g} MB limit; shortening retention to fit"
    )
    effective = None
    for _ in range(_MAX_GUARD_PASSES):
        history = _history_days(now)
        if history is None:
            break
        target = math.floor(history * low_water / live * 10) / 10
        target = max(_MIN_RETENTION_DAYS, min(float(configured), target))
        if target >= history:
            break  # at the one-day floor: nothing more to cut
        for table, n in _delete_older_than(target, now, sizers).items():
            if n < 0:
                results[table] = -1
            elif results.get(table, 0) >= 0:
                results[table] = results.get(table, 0) + n
        effective = target
        live = _live_data_bytes()
        logger.info(f"Size guard: kept {target:g} days, live data now {live / 2**20:.1f} MB")
        if live <= max_bytes:
            break

    if live > max_bytes:
        logger.error(
            f"DB live data {live / 2**20:.1f} MB still exceeds the {max_mb:g} MB limit "
            f"after shortening retention to {effective or configured:g} day(s)"
        )
        return False, effective
    return True, effective


def check_db_size(now: datetime | None = None) -> bool:
    """
    Check if the live data in the SQLite DB exceeds the configured max size,
    shortening retention to fit if it does (see ``_size_guard``).

    Live data is page_count minus freelist pages: retention never VACUUMs, so
    the file keeps its size and freed pages are reused instead.

    Returns True if the DB is within limits, False if it could not be
    brought under the limit.
    """
    if not _get_db_path().exists():
        return True
    results: dict[str, int] = {}
    ok, _ = _size_guard(now or datetime.now(timezone.utc).replace(tzinfo=None), results)
    if any(n > 0 for n in results.values()):
        _truncate_wal()
    return ok


def retention_status() -> dict:
    """The last run's outcome, cheap to read (e.g. for a health endpoint or
    `seeql doctor`). Empty until the first run in this process.

    ``effective_days`` is the cutoff applied to tables that follow the
    default retention: ``configured_days``, or less when ``size_limited``.
    ``history_days`` is the age of the oldest row now kept in those tables.
    """
    return dict(_status)


def run_retention_cleanup(now: datetime | None = None) -> dict[str, int]:
    """
    Delete rows older than the configured retention period, respecting
    per-table overrides.

    Then the size guard shortens the default retention if live data is near
    ``monitoring_db.max_size_mb`` (see ``_size_guard``); the result is logged
    and kept for ``retention_status()``.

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
        return _run_retention_cleanup(now)
    finally:
        _run_lock.release()


def _run_retention_cleanup(now: datetime | None) -> dict[str, int]:
    config = get_config()
    retention_days = config.get("retention", {}).get("days", 90)
    _warn_ignored_retention_keys(config.get("retention", {}) or {})
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)

    logger.info(
        f"Running retention cleanup: default {retention_days}d "
        f"(per-table overrides: {PER_TABLE_RETENTION_DAYS})"
    )

    sizers: dict[str, _BatchSizer] = {}
    results = _delete_older_than(retention_days, now, sizers)
    within_limit, shortened = (
        _size_guard(now, results, sizers) if _get_db_path().exists() else (True, None))
    total_deleted = sum(n for n in results.values() if n > 0)
    if not any(n < 0 for n in results.values()):
        from storage.state import set_state
        set_state(LAST_SUCCESS_KEY, datetime.now(timezone.utc).replace(tzinfo=None).isoformat())
    if total_deleted:
        _truncate_wal()

    logger.info(f"Retention cleanup complete: {total_deleted} total rows deleted")
    _record_status(now, retention_days, shortened, within_limit)
    return results


def retention_due(now: datetime | None = None) -> bool:
    """Whether the last successful retention run is over a day old (or there
    was none). For `seeql run --once`, which has no scheduler to run it."""
    from storage.state import get_state

    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    last = get_state(LAST_SUCCESS_KEY)
    if not last:
        return True
    try:
        return now - datetime.fromisoformat(last) >= ONCE_INTERVAL
    except ValueError:
        return True


def _record_status(now: datetime, configured: float, shortened: float | None,
                   within_limit: bool) -> None:
    """Log the effective retention and keep it for retention_status()."""
    effective = configured if shortened is None else shortened
    try:
        history = _history_days(now)
        live_mb = _live_data_bytes() / 2**20
    except Exception as e:
        logger.debug(f"Retention status not recorded: {e}")
        return
    _status.clear()
    _status.update(
        ran_at=now.isoformat(),
        configured_days=configured,
        effective_days=effective,
        size_limited=shortened is not None,
        within_limit=within_limit,
        history_days=None if history is None else round(history, 1),
        live_mb=round(live_mb, 1),
        max_size_mb=_max_size_mb(),
    )
    log = logger.warning if shortened is not None else logger.info
    log(
        f"Retention: effective retention {effective:g}d (configured {configured:g}d"
        f"{', shortened to fit max_size_mb' if shortened is not None else ''}); "
        f"oldest kept row {_status['history_days']}d old; live data {live_mb:.1f} MB "
        f"of {_status['max_size_mb']:g} MB"
    )
