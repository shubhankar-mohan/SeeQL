"""
Slow Loop Collector — runs every 30 minutes.

Captures slowly-changing structural data:
    - Table sizes and row counts
    - Schema fingerprints (for DDL change detection)
    - Full DDL when changes are detected

A table's schema_snapshots row is written only when something about it
changed or its last row is older than slow_loop.snapshot_heartbeat_hours;
see storage/schema_tables.py for how readers get the current table list.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from collectors.base import BaseCollector
from collectors import queries
from config import get_config, get_excluded_schemas_sql
from storage.connection import get_mon_reader
from storage import writer
from storage.schema_tables import DROPPED, current_tables_sql, snapshot_heartbeat

if TYPE_CHECKING:
    from config.server_context import ServerContext

logger = logging.getLogger(__name__)

DEFAULT_MAX_TABLES_PER_CYCLE = 2000

# A table's CREATE TABLE is stored when it changes, when it first appears,
# and otherwise once per _DDL_REFRESH, so a detected change can always diff
# against the last known DDL (ddl_changes.old_ddl) and retention never
# prunes the only stored copy. Keep it well below schema_snapshots retention.
_DDL_REFRESH = timedelta(days=7)
# A failed SHOW CREATE TABLE is retried after this long, not every cycle.
_DDL_RETRY_AFTER_FAILURE = timedelta(days=1)
# First captures and refreshes per cycle (changed and new tables don't
# count), so a large schema's first capture spreads over a few cycles.
_MAX_BACKGROUND_DDL_PER_CYCLE = 250

# A table's size (data + index MB) moved enough to store a new row when the
# change is over size_change_pct of the last stored size and at least
# size_change_min_mb. Smaller moves wait for the heartbeat.
DEFAULT_SIZE_CHANGE_PCT = 1.0
DEFAULT_SIZE_CHANGE_MIN_MB = 1.0


def _float_setting(cfg: dict, key: str, default: float) -> float:
    try:
        return max(0.0, float(cfg.get(key, default)))
    except (TypeError, ValueError):
        return default


def _total_mb(row: dict) -> float:
    return float(row.get("data_mb") or 0) + float(row.get("index_mb") or 0)


def _size_moved(prev_mb: float | None, cur_mb: float, pct: float, min_mb: float) -> bool:
    if prev_mb is None:
        return True
    return abs(cur_mb - prev_mb) >= max(min_mb, prev_mb * pct / 100.0) and cur_mb != prev_mb


def _cap_tables_by_recency(
    rows: list[dict], max_tables: int
) -> tuple[list[tuple[str, str]], int]:
    """Order discovered tables by UPDATE_TIME DESC with NULLS LAST, and cap
    to at most `max_tables` (P1b-7 large-schema guardrail).

    NULLS LAST: a table with no UPDATE_TIME (MEMORY tables, or any storage
    engine/case that doesn't track it) sorts after every timestamped table
    instead of winning "most recently changed" purely by missing data.

    Splitting into two lists + concatenating avoids trying to encode both a
    descending sort (recent first) AND an ascending "is-it-null" sort in a
    single tuple key/reverse flag, which conflict; it's also agnostic to
    whether update_time is a real datetime (production) or an
    ISO-formatted string (test fixtures) — both support plain `<`/`>`.

    Returns (selected_keys, deferred_count): `selected_keys` is the ordered,
    capped list of (table_schema, table_name); `deferred_count` is how many
    discovered tables did NOT make the cut this cycle.
    """
    with_ts = [r for r in rows if r.get("update_time") is not None]
    without_ts = [r for r in rows if r.get("update_time") is None]
    with_ts.sort(key=lambda r: r["update_time"], reverse=True)
    ordered = with_ts + without_ts

    selected = ordered[:max_tables]
    deferred_count = max(0, len(ordered) - max_tables)
    selected_keys = [(r["table_schema"], r["table_name"]) for r in selected]
    return selected_keys, deferred_count


def _table_filter_clause(selected_keys: list[tuple[str, str]]) -> tuple[str, list]:
    """Build a parameterized `(TABLE_SCHEMA, TABLE_NAME) IN (...)` clause
    restricting a query to an explicit table subset, plus its flat param
    list (schema, table, schema, table, ...).

    Returns `("", [])` for an empty subset — the common case where the
    schema is under the cap and no restriction is needed at all — so the
    caller can render `{table_filter}` as a no-op blank line and leave the
    query byte-for-byte what it was before this guardrail existed.
    """
    if not selected_keys:
        return "", []
    placeholders = ", ".join(["(%s, %s)"] * len(selected_keys))
    params = [value for pair in selected_keys for value in pair]
    return f"AND (TABLE_SCHEMA, TABLE_NAME) IN ({placeholders})", params


def _run_filtered_query(cursor, template: str, excluded: str, table_filter: str, params: list):
    """Render `template` with the excluded-schemas + table-filter clauses
    and execute it, passing `params` only when the filter is non-empty —
    keeps the common (unfiltered) call an exact `cursor.execute(sql)`, same
    as before this guardrail existed."""
    sql = template.format(excluded_schemas=excluded, table_filter=table_filter)
    if params:
        cursor.execute(sql, params)
    else:
        cursor.execute(sql)
    return cursor.fetchall()


class SchemaSnapshotCollector(BaseCollector):
    """
    Captures schema fingerprints and detects DDL changes.

    Workflow:
        1. Load each table's last stored row from the monitoring DB (first
           run only, per server).
        2. Discover the full table population and cap it to at most
           `slow_loop.max_tables_per_cycle` tables, ordered by UPDATE_TIME
           DESC / NULLS LAST (P1b-7 — large-schema guardrail; deferred
           tables are logged, never silently dropped).
        3. Compute MD5 hash of column + index definitions per selected table.
        4. Compare with previous hashes.
        5. If changed → capture full SHOW CREATE TABLE and log the change,
           with the last stored CREATE TABLE as old_ddl.
        6. Store a CREATE TABLE for tables without a recent one (first
           sight, or older than _DDL_REFRESH), capped per cycle.
        7. Write a row only for tables that changed (hashes, a meaningful
           size move, a stored CREATE TABLE), are new, or whose last row is
           older than the heartbeat; a table no longer found gets one
           DROPPED row. Deferred tables due a heartbeat get their last
           known row again, so every existing table has a recent row.
        8. Update the cache for the next run.

    Multi-server: hashes are keyed by (server_id, schema, table).
    """

    def __init__(self):
        super().__init__()
        # server_id → {(schema, table): last stored row: schema_hash,
        # index_hash, table_rows, data_mb, index_mb, written_at}
        self._previous_hashes: dict[str, dict[tuple[str, str], dict]] = {}
        self._initialized: set[str] = set()
        # server_id → {(schema, table): when its CREATE TABLE was last stored}
        self._ddl_stored_at: dict[str, dict[tuple[str, str], datetime]] = {}

    @property
    def name(self) -> str:
        return "schema_snapshot"

    def collect(self, now: datetime, ctx: ServerContext) -> dict:
        excluded = get_excluded_schemas_sql()
        sid = ctx.server_id
        slow_cfg = get_config().get("slow_loop", {}) or {}
        max_tables = slow_cfg.get("max_tables_per_cycle", DEFAULT_MAX_TABLES_PER_CYCLE)
        heartbeat = snapshot_heartbeat()
        size_pct = _float_setting(slow_cfg, "size_change_pct", DEFAULT_SIZE_CHANGE_PCT)
        size_min_mb = _float_setting(slow_cfg, "size_change_min_mb", DEFAULT_SIZE_CHANGE_MIN_MB)

        # On first run for this server, load previous hashes from monitoring DB
        if sid not in self._initialized:
            self._load_previous_hashes(sid)
            self._load_ddl_stored_at(sid, now)
            self._initialized.add(sid)

        prev_hashes = self._previous_hashes.get(sid, {})
        ddl_stored_at = self._ddl_stored_at.setdefault(sid, {})
        background_ddl = 0

        def heartbeat_due(prev: dict) -> bool:
            written_at = prev.get("written_at")
            return written_at is None or now - written_at >= heartbeat

        with ctx.get_connection() as conn:
            cursor = conn.cursor(dictionary=True)

            # MySQL's default group_concat_max_len (1024) silently truncates the
            # column/index fingerprint on wide tables — a column added past the
            # boundary would never change the hash (missed DDL). 1 MiB is enough
            # for any real table definition. Session-scoped; no privilege needed.
            cursor.execute("SET SESSION group_concat_max_len = 1048576")

            # 0. Discover the full table population first (P1b-7 large-schema
            # guardrail): a cheap, non-aggregating scan (no GROUP_CONCAT) whose
            # row count tells us whether the fingerprint/size queries below —
            # the genuinely expensive, per-column/per-index aggregations — need
            # to be capped for this server this cycle.
            cursor.execute(queries.TABLE_DISCOVERY.format(excluded_schemas=excluded))
            discovered = cursor.fetchall()
            existing = {(r["table_schema"], r["table_name"]) for r in discovered}
            selected_keys, deferred_count = _cap_tables_by_recency(discovered, max_tables)
            if deferred_count:
                logger.warning(
                    f"slow_loop[{sid}]: {len(discovered)} tables found, processing "
                    f"{len(selected_keys)} this cycle (slow_loop.max_tables_per_cycle="
                    f"{max_tables}), deferring {deferred_count} to a later cycle"
                )
            # Only restrict the queries below when capping actually happened —
            # the common case (schema at or under the cap) runs the exact same
            # SQL as before this guardrail existed.
            table_filter, table_filter_params = _table_filter_clause(
                selected_keys if deferred_count else []
            )

            # 1. Schema fingerprints
            schema_fps = {
                (r["table_schema"], r["table_name"]): r["schema_hash"]
                for r in _run_filtered_query(
                    cursor, queries.SCHEMA_FINGERPRINT, excluded,
                    table_filter, table_filter_params,
                )
            }

            # 2. Index fingerprints
            index_fps = {
                (r["table_schema"], r["table_name"]): r["index_hash"]
                for r in _run_filtered_query(
                    cursor, queries.INDEX_FINGERPRINT, excluded,
                    table_filter, table_filter_params,
                )
            }

            # 3. Table sizes
            table_sizes = {
                (r["table_schema"], r["table_name"]): r
                for r in _run_filtered_query(
                    cursor, queries.TABLE_SIZES, excluded,
                    table_filter, table_filter_params,
                )
            }

            # 4. Detect changes and capture DDL
            changes = []
            snapshot_rows = []

            all_tables = set(schema_fps.keys()) | set(index_fps.keys())

            for key in all_tables:
                schema, table = key
                s_hash = schema_fps.get(key, "")
                i_hash = index_fps.get(key, "")
                size_info = table_sizes.get(key, {})

                snapshot_row = {
                    "snapshot_time": now,
                    "server_id": sid,
                    "table_schema": schema,
                    "table_name": table,
                    "schema_hash": s_hash,
                    "index_hash": i_hash,
                    "create_stmt": None,
                    "table_rows": size_info.get("table_rows", 0) or 0,
                    "data_mb": size_info.get("data_mb", 0) or 0,
                    "index_mb": size_info.get("index_mb", 0) or 0,
                }

                fetched = False
                prev = prev_hashes.get(key)
                # Compare against previous snapshot
                if prev is not None:
                    schema_changed = prev.get("schema_hash") != s_hash
                    index_changed = prev.get("index_hash") != i_hash

                    if schema_changed or index_changed:
                        ddl = self._get_create_table(conn, schema, table)
                        snapshot_row["create_stmt"] = ddl
                        fetched = True

                        change_type = (
                            "both" if (schema_changed and index_changed) else
                            "schema" if schema_changed else "index"
                        )

                        changes.append({
                            "detected_at": now,
                            "server_id": sid,
                            "table_schema": schema,
                            "table_name": table,
                            "change_type": change_type,
                            "old_schema_hash": prev.get("schema_hash"),
                            "new_schema_hash": s_hash,
                            "old_index_hash": prev.get("index_hash"),
                            "new_index_hash": i_hash,
                            "old_ddl": (
                                self._last_stored_ddl(sid, schema, table)
                                or prev.get("create_stmt")
                            ),
                            "new_ddl": ddl,
                        })

                        logger.warning(
                            f"DDL change detected on `{schema}`.`{table}`: "
                            f"{change_type} changed"
                        )

                # New table (not in previous snapshot)
                elif prev_hashes:
                    ddl = self._get_create_table(conn, schema, table)
                    snapshot_row["create_stmt"] = ddl
                    fetched = True
                    logger.info(f"New table detected: `{schema}`.`{table}`")

                # No recent CREATE TABLE stored for this table: store one now,
                # so its next change has an old_ddl to diff against.
                last = ddl_stored_at.get(key)
                if (
                    not fetched
                    and (last is None or now - last >= _DDL_REFRESH)
                    and background_ddl < _MAX_BACKGROUND_DDL_PER_CYCLE
                ):
                    background_ddl += 1
                    ddl = self._get_create_table(conn, schema, table)
                    snapshot_row["create_stmt"] = ddl
                    if ddl is None:
                        ddl_stored_at[key] = now - _DDL_REFRESH + _DDL_RETRY_AFTER_FAILURE

                if (
                    prev is None
                    or fetched
                    or snapshot_row["create_stmt"] is not None
                    or heartbeat_due(prev)
                    or _size_moved(prev.get("total_mb"), _total_mb(snapshot_row),
                                   size_pct, size_min_mb)
                ):
                    snapshot_rows.append(snapshot_row)

        # 5. Tables not fingerprinted this cycle. Deferred ones (still found
        # by discovery) get their last known row again once it is a
        # heartbeat old, so readers' "newest row per table" window always
        # holds them. Tables no longer found get one DROPPED row and leave
        # the readers' lists.
        dropped = []
        for key, prev in prev_hashes.items():
            if key in all_tables:
                continue
            if key in existing:
                if heartbeat_due(prev):
                    snapshot_rows.append({
                        "snapshot_time": now, "server_id": sid,
                        "table_schema": key[0], "table_name": key[1],
                        "schema_hash": prev.get("schema_hash", ""),
                        "index_hash": prev.get("index_hash", ""),
                        "create_stmt": None,
                        "table_rows": prev.get("table_rows", 0) or 0,
                        "data_mb": prev.get("data_mb", 0) or 0,
                        "index_mb": prev.get("index_mb", 0) or 0,
                    })
                continue
            dropped.append(key)
            snapshot_rows.append({
                "snapshot_time": now, "server_id": sid,
                "table_schema": key[0], "table_name": key[1],
                "schema_hash": DROPPED, "index_hash": "", "create_stmt": None,
                "table_rows": 0, "data_mb": 0, "index_mb": 0,
            })
        if dropped:
            logger.info(f"slow_loop[{sid}]: {len(dropped)} table(s) no longer found: "
                        f"{sorted(dropped)[:10]}")

        # 6. Build the next-cycle hash cache, but do NOT install it yet.
        # (P1b-6) self._previous_hashes must only advance once store() has
        # durably written these rows — installing it here, before store()
        # even runs, means a store() failure (crash, disk full, SQLite
        # error) still leaves the cache pointing at the new hashes, so the
        # next cycle diffs against a change it never actually recorded and
        # the DDL change is lost forever. store() assigns this after a
        # successful write.
        new_hashes = dict(prev_hashes)
        for r in snapshot_rows:
            key = (r["table_schema"], r["table_name"])
            if r["schema_hash"] == DROPPED:
                new_hashes.pop(key, None)
                continue
            new_hashes[key] = _cache_entry(r, now)

        if background_ddl:
            logger.info(
                f"slow_loop[{sid}]: stored CREATE TABLE for {background_ddl} table(s) "
                f"without a recent copy"
            )

        return {
            "snapshots": snapshot_rows,
            "changes": changes,
            "new_hashes": new_hashes,
            "ddl_stored": {
                (r["table_schema"], r["table_name"]): now
                for r in snapshot_rows if r.get("create_stmt")
            },
            "sid": sid,
        }

    def store(self, data: dict) -> None:
        # Single transaction for both tables (P1b-6) — see
        # storage.writer.write_schema_and_changes for why.
        writer.write_schema_and_changes(data["snapshots"], data["changes"])
        # Only advance the cache after the write above returns successfully
        # — if it raised, this line never runs and self._previous_hashes
        # stays at its pre-store value, so the next collect() re-detects
        # the same change instead of silently losing it.
        self._previous_hashes[data["sid"]] = data["new_hashes"]
        self._ddl_stored_at.setdefault(data["sid"], {}).update(data.get("ddl_stored", {}))
        if data["changes"]:
            logger.info(f"Logged {len(data['changes'])} DDL change(s)")

    def _get_create_table(self, conn, schema: str, table: str) -> str | None:
        """Fetch SHOW CREATE TABLE. Returns None on error."""
        try:
            cursor = conn.cursor()
            cursor.execute(f"SHOW CREATE TABLE `{schema}`.`{table}`")
            row = cursor.fetchone()
            return row[1] if row else None
        except Exception as e:
            logger.warning(f"Failed to get CREATE TABLE for `{schema}`.`{table}`: {e}")
            return None

    def _last_stored_ddl(self, server_id: str, schema: str, table: str) -> str | None:
        """The most recent CREATE TABLE stored for a table (before this
        cycle's rows are written), or None."""
        try:
            with get_mon_reader() as conn:
                row = conn.execute("""
                    SELECT create_stmt FROM schema_snapshots
                    WHERE server_id = ? AND table_schema = ? AND table_name = ?
                      AND create_stmt IS NOT NULL
                    ORDER BY snapshot_time DESC
                    LIMIT 1
                """, (server_id, schema, table)).fetchone()
            return row["create_stmt"] if row else None
        except Exception as e:
            logger.warning(f"Could not read the last CREATE TABLE for `{schema}`.`{table}`: {e}")
            return None

    def _load_ddl_stored_at(self, server_id: str, now: datetime) -> None:
        """Which tables already have a CREATE TABLE stored within
        _DDL_REFRESH (read once per process, so a restart doesn't fetch
        them all again). Older copies don't count: they are refreshed."""
        stored: dict[tuple[str, str], datetime] = {}
        try:
            with get_mon_reader() as conn:
                rows = conn.execute("""
                    SELECT table_schema, table_name, MAX(snapshot_time) AS stored_at
                    FROM schema_snapshots
                    WHERE server_id = ? AND snapshot_time >= ?
                      AND create_stmt IS NOT NULL
                    GROUP BY table_schema, table_name
                """, (server_id, (now - _DDL_REFRESH).isoformat())).fetchall()
            for row in rows:
                stored[(row["table_schema"], row["table_name"])] = (
                    datetime.fromisoformat(row["stored_at"])
                )
        except Exception as e:
            logger.warning(f"Could not read stored CREATE TABLE times for '{server_id}': {e}")
        self._ddl_stored_at[server_id] = stored

    def _load_previous_hashes(self, server_id: str) -> None:
        """Load each current table's newest row from the monitoring DB (the
        newest snapshot_time alone holds only what changed last)."""
        try:
            with get_mon_reader() as conn:
                rows = conn.execute(current_tables_sql(), (server_id, server_id)).fetchall()
            hashes = {}
            for row in rows:
                key = (row["table_schema"], row["table_name"])
                hashes[key] = _cache_entry(
                    dict(row), datetime.fromisoformat(row["snapshot_time"]))
            self._previous_hashes[server_id] = hashes
            logger.info(
                f"Loaded {len(hashes)} previous schema hashes "
                f"from monitoring DB for server '{server_id}'"
            )
        except Exception as e:
            logger.warning(f"Could not load previous hashes for '{server_id}' (first run?): {e}")


def _cache_entry(row: dict, written_at: datetime) -> dict:
    """What the collector remembers of a table's last stored row."""
    return {
        "schema_hash": row["schema_hash"],
        "index_hash": row["index_hash"],
        "table_rows": row.get("table_rows", 0) or 0,
        "data_mb": row.get("data_mb", 0) or 0,
        "index_mb": row.get("index_mb", 0) or 0,
        "total_mb": _total_mb(row),
        "written_at": written_at,
    }


# ---------------------------------------------------------------------------
# Composite runner
# ---------------------------------------------------------------------------

_schema_collector = SchemaSnapshotCollector()

# Import slow-loop collectors from other modules
from collectors.index_analysis import _unused_index_collector, _redundant_index_collector
from collectors.global_variables import _global_variable_collector

SLOW_COLLECTORS = [
    _schema_collector,
    _unused_index_collector,
    _redundant_index_collector,
    _global_variable_collector,
]


def run_slow_loop(ctx: ServerContext | None = None) -> dict[str, bool]:
    """Run all slow-loop collectors independently."""
    results = {}
    for collector in SLOW_COLLECTORS:
        results[collector.name] = collector.run(ctx)
    return results
