"""
The current table list in ``schema_snapshots``.

The schema collector writes a table's row only when something about it
changed (hashes, a meaningful size change, a stored CREATE TABLE) or its last
row is older than ``slow_loop.snapshot_heartbeat_hours``. So the newest
``snapshot_time`` no longer holds every table: a reader that wants "every
table as of now" takes each table's newest row within a window of
``2 x heartbeat`` before the server's newest row. A table that disappears
gets one last row with ``schema_hash = DROPPED`` and drops out at once.

The window is measured from the newest row, not from the clock, so a stopped
collector leaves the last known list in place, as the old "latest snapshot"
readers did.
"""

from datetime import timedelta

from config import get_config

# schema_hash of the row written when a table is no longer there. A real
# schema_hash is an MD5 hex digest, so it can never equal this.
DROPPED = "dropped"

DEFAULT_HEARTBEAT_HOURS = 6.0
# Readers look back two heartbeats: every live table has a row at most one
# heartbeat plus one cycle older than the newest row.
_WINDOW_HEARTBEATS = 2
_MIN_WINDOW = timedelta(hours=1)


def snapshot_heartbeat() -> timedelta:
    """``slow_loop.snapshot_heartbeat_hours``: an unchanged table, or an
    unchanged unused/redundant index list, is written again this often."""
    raw = (get_config().get("slow_loop") or {}).get(
        "snapshot_heartbeat_hours", DEFAULT_HEARTBEAT_HOURS)
    try:
        hours = max(0.0, float(raw))
    except (TypeError, ValueError):
        hours = DEFAULT_HEARTBEAT_HOURS
    return timedelta(hours=hours)


def reader_window() -> timedelta:
    return max(_MIN_WINDOW, _WINDOW_HEARTBEATS * snapshot_heartbeat())


def current_tables_sql(*, server_scoped: bool = True, sid: str = "?") -> str:
    """A subquery with one row per current table: its newest
    ``schema_snapshots`` row in the window (columns server_id, table_schema,
    table_name, schema_hash, index_hash, table_rows, data_mb, index_mb,
    snapshot_time), dropped tables left out.

    ``server_scoped`` takes two parameters, both the server_id, written as
    ``sid`` (``"?"``, or a named parameter such as ``":sid"`` for a query
    that passes a dict). Without it
    the window starts from the newest row of any server and each server's
    tables are listed.

    It uses SQLite's documented MAX() rule: the other columns come from the
    row holding the maximum ``snapshot_time``.
    """
    seconds = int(reader_window().total_seconds())
    if server_scoped:
        where = f"server_id = {sid} AND snapshot_time >= ("
        newest = f"FROM schema_snapshots WHERE server_id = {sid})"
        group = "table_schema, table_name"
    else:
        where = "snapshot_time >= ("
        newest = "FROM schema_snapshots)"
        group = "server_id, table_schema, table_name"
    return f"""
        SELECT * FROM (
            SELECT server_id, table_schema, table_name, schema_hash, index_hash,
                   table_rows, data_mb, index_mb, MAX(snapshot_time) AS snapshot_time
            FROM schema_snapshots
            WHERE {where}
                SELECT strftime('%Y-%m-%dT%H:%M:%f', MAX(snapshot_time), '-{seconds} seconds')
                {newest}
            GROUP BY {group}
        ) WHERE schema_hash != '{DROPPED}'
    """


# The collector stores a table's CREATE TABLE when it changes and at least
# every 7 days (collectors.slow_loop._DDL_REFRESH); a day more covers a
# capture that waits a few cycles behind the per-cycle cap.
DDL_LOOKBACK_DAYS = 8

# The newest stored CREATE TABLE of a current-table row aliased `c` (most rows
# carry none). It looks back DDL_LOOKBACK_DAYS from the table's newest row,
# not further: history written by an older build, which seldom stored one,
# would otherwise be walked row by row for every table without a recent copy.
LAST_CREATE_STMT_SQL = f"""(
    SELECT s.create_stmt FROM schema_snapshots s
    WHERE s.table_schema = c.table_schema AND s.table_name = c.table_name
      AND s.server_id = c.server_id AND s.create_stmt IS NOT NULL
      AND s.snapshot_time >= strftime('%Y-%m-%dT%H:%M:%f', c.snapshot_time,
                                      '-{DDL_LOOKBACK_DAYS} days')
    ORDER BY s.snapshot_time DESC LIMIT 1
)"""
