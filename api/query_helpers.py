"""Shared query helpers for dashboard routes and API endpoints."""

import sqlite3
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException

from config import get_mon_db_config

logger = logging.getLogger(__name__)

# Time range presets
RANGE_MAP = {
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
# Longest window a custom from/to may ask for: the largest preset.
MAX_RANGE = RANGE_MAP["30d"]


def _parse_utc(value: str, name: str) -> datetime:
    """An ISO8601 bound as naive UTC; a 422 if it isn't one."""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422,
                            detail=f"'{name}' must be an ISO8601 timestamp")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt

# One read-only connection per thread (separate from the writer). FastAPI runs
# sync routes on a thread pool; a single connection shared by every request
# made concurrent requests corrupt each other's statements ("bad parameter or
# other API misuse") and queue behind each other. The pool's idle threads exit
# after a few seconds, which closes their connections, so the number open
# follows the number of requests actually running.
_local = threading.local()
_generation = 0


def reset_reader() -> None:
    """Make every thread open a fresh reader on its next query (tests)."""
    global _generation
    _generation += 1


def _get_reader() -> sqlite3.Connection:
    """This thread's read-only SQLite connection for dashboard queries."""
    db_path = str(Path(get_mon_db_config()["path"]))
    key = (db_path, _generation)
    conn = getattr(_local, "conn", None)
    if conn is not None and _local.key == key:
        return conn
    if conn is not None:
        conn.close()

    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    # 4 MB per thread: the server can run up to 40 request threads, and the
    # OS page cache already holds the file, so a bigger cache only adds memory.
    conn.execute("PRAGMA cache_size = -4000")
    _local.conn, _local.key = conn, key
    return conn


def parse_time_range(
    range_str: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
) -> tuple[str, str]:
    """Parse a time range spec into (start_iso, end_iso).

    Two modes:
    1. Preset: `range_str` in {"1h","6h","24h","7d","30d"} → last N from now.
    2. Custom: `from_ts` + `to_ts` as ISO8601 → that window, in naive UTC
       (the stored format; no offset means UTC). A window longer than
       MAX_RANGE keeps its end and is cut to MAX_RANGE; an unparseable
       bound is a 422 (compared as text, `from=0&to=9` matched everything).

    If both are supplied, custom wins. If neither, defaults to 24h.
    """
    if from_ts and to_ts:
        start, end = _parse_utc(from_ts, "from"), _parse_utc(to_ts, "to")
        start = max(start, end - MAX_RANGE)
        return start.isoformat(), end.isoformat()
    delta = RANGE_MAP.get(range_str)
    if delta is None:
        delta = RANGE_MAP["24h"]
    now = datetime.now(timezone.utc)
    start = now - delta
    return start.isoformat(), now.isoformat()


# Window filters over the snapshot tables follow two rules, so that cost depends
# on the window and not on how much history exists:
#   * compare the raw column to strftime('%Y-%m-%dT%H:%M:%f', 'now', ...), the
#     stored format; wrapping the column in a function hides it from the index
#   * write GROUP BY +digest; with a plain GROUP BY digest, SQLite walks the
#     whole (digest, snapshot_time) index to avoid a sort, ignoring the window


# Results of reads over a window of LONG_WINDOW or more (the Queries page and
# /api/v1/queries/top at 7d/30d, and the regression check's 7-day baseline,
# aggregate every snapshot in it: the slowest reads the dashboard makes) are
# kept for CACHE_TTL seconds: two views a minute apart show the same numbers. Keyed by the caller's name, every
# parameter (the preset or custom bounds, not the now-relative start/end)
# and the monitoring DB; one thread computes a missing entry while others
# asking for it wait, so a burst of requests runs the read once.
CACHE_TTL = 60.0
LONG_WINDOW = timedelta(days=7)
_CACHE_MAX = 64
_clock = time.monotonic
_cache: dict = {}
_cache_locks: dict = {}
_cache_guard = threading.Lock()


def cached_window_read(name: str, start: str, end: str, params: dict, compute):
    """compute(), or its result from the last CACHE_TTL seconds when the
    window [start, end] is LONG_WINDOW or more. `params` must name every
    input of compute() other than start/end (range or from/to, server, ...)."""
    if datetime.fromisoformat(end) - datetime.fromisoformat(start) < LONG_WINDOW:
        return compute()
    return cached_read(name, params, compute)


def cached_read(name: str, params: dict, compute):
    """compute(), or its result from the last CACHE_TTL seconds, for a read
    whose window is always LONG_WINDOW or more. `params` as for
    cached_window_read."""
    key = (name, str(Path(get_mon_db_config()["path"])), _generation,
           tuple(sorted(params.items())))
    with _cache_guard:
        hit = _cache.get(key)
        if hit and hit[0] > _clock():
            return hit[1]
        key_lock = _cache_locks.setdefault(key, threading.Lock())
    with key_lock:
        with _cache_guard:
            hit = _cache.get(key)
            if hit and hit[0] > _clock():
                return hit[1]
        value = compute()
        with _cache_guard:
            now = _clock()
            for k in [k for k, (expiry, _) in _cache.items() if expiry <= now]:
                del _cache[k]
                _cache_locks.pop(k, None)
            while len(_cache) >= _CACHE_MAX:
                oldest = min(_cache, key=lambda k: _cache[k][0])
                del _cache[oldest]
                _cache_locks.pop(oldest, None)
            _cache[key] = (now + CACHE_TTL, value)
        return value


def query_rows(sql: str, params: tuple = ()) -> list[dict]:
    """Execute a read query and return list of dicts."""
    conn = _get_reader()
    cursor = conn.execute(sql, params)
    rows = cursor.fetchall()
    return [dict(row) for row in rows]


def query_single(sql: str, params: tuple = ()) -> dict | None:
    """Execute a read query and return a single dict or None."""
    conn = _get_reader()
    cursor = conn.execute(sql, params)
    row = cursor.fetchone()
    return dict(row) if row else None


def has_query_data(server_id: str | None = None) -> bool:
    """True once any query snapshot exists (for `server_id`, when given).
    EXISTS stops at the first row; COUNT(*) would read the whole index (9 s
    on a multi-million-row table)."""
    if server_id is None:
        row = query_single("SELECT EXISTS(SELECT 1 FROM query_digest_snapshots) AS has_data")
    else:
        row = query_single("SELECT EXISTS(SELECT 1 FROM query_digest_snapshots "
                           "WHERE server_id = ?) AS has_data", (server_id,))
    return bool(row and row["has_data"])


def resolve_server_id(server: str | None) -> str:
    """Resolve a server_id from the query param, defaulting to the primary server."""
    if server:
        return server
    from config.server_registry import get_server_registry
    return get_server_registry().get_default_server_id()


def inject_server_filter(sql: str, params: tuple, server_id: str | None,
                         table_alias: str = "") -> tuple[str, tuple]:
    """Inject 'AND server_id = ?' into a SQL query if server_id is provided.

    Looks for WHERE clause and appends the filter. If no WHERE exists,
    the caller must handle it. Works for most dashboard queries.
    """
    if not server_id:
        return sql, params

    col = f"{table_alias}.server_id" if table_alias else "server_id"

    # Try to inject after WHERE
    if "WHERE" in sql.upper():
        # Insert after the first WHERE keyword
        idx = sql.upper().index("WHERE") + 5
        sql = sql[:idx] + f" {col} = ? AND" + sql[idx:]
        params = (server_id,) + params
    else:
        # No WHERE — caller needs to handle this case
        pass

    return sql, params


def latest_hit_ratio_pct(server_id: str | None = None, conn=None) -> float | None:
    """
    Compute the cumulative InnoDB buffer pool hit ratio as a percentage
    (0.0–100.0) from the latest global_status_snapshots row.

    ``buffer_pool_snapshots.hit_ratio`` (from
    ``information_schema.INNODB_BUFFER_POOL_STATS.HIT_RATE``) is an
    instantaneous sample over the last ~1 second and returns 0 when no page
    gets occur in that window — unreliable on any real workload. This helper
    uses ``SHOW GLOBAL STATUS`` counters instead, which are cumulative since
    server start:

        hit_ratio = 1 - (Innodb_buffer_pool_reads / Innodb_buffer_pool_read_requests)

    Returns a percentage in [0.0, 100.0], or ``None`` if we don't have both
    counters (first run, or counters rolled over).
    """
    sql = """
        SELECT
            MAX(CASE WHEN variable_name='Innodb_buffer_pool_reads'
                     THEN raw_value END) AS reads,
            MAX(CASE WHEN variable_name='Innodb_buffer_pool_read_requests'
                     THEN raw_value END) AS requests
        FROM global_status_snapshots
        WHERE variable_name IN ('Innodb_buffer_pool_reads','Innodb_buffer_pool_read_requests')
          AND server_id = ?
          AND snapshot_time = (
              SELECT MAX(snapshot_time) FROM global_status_snapshots
              WHERE variable_name = 'Innodb_buffer_pool_read_requests'
                AND server_id = ?
          )
    """
    sid = server_id
    if sid is None:
        from config.server_registry import get_server_registry
        sid = get_server_registry().get_default_server_id()

    if conn is None:
        conn = _get_reader()
    row = conn.execute(sql, (sid, sid)).fetchone()
    if not row or row["reads"] is None or row["requests"] is None:
        return None
    if row["requests"] <= 0:
        return None
    return 100.0 * (1.0 - (float(row["reads"]) / float(row["requests"])))


def get_all_servers_for_ui() -> dict:
    """Get server list grouped by environment for the UI dropdown."""
    from config.server_registry import get_server_registry
    registry = get_server_registry()
    return {
        "servers": [
            {
                "server_id": s.server_id,
                "display_name": s.display_name,
                "environment": s.environment,
                "role": s.role,
                "cluster_id": s.cluster_id,
                "is_active": s.is_active,
            }
            for s in registry.get_all_servers()
        ],
        "grouped": {
            env: [
                {"server_id": s.server_id, "display_name": s.display_name, "role": s.role}
                for s in servers
            ]
            for env, servers in registry.get_servers_grouped_by_env().items()
        },
        "default": registry.get_default_server_id(),
    }
