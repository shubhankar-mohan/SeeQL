"""
Index Analysis Collectors — runs in the slow loop.

Detects unused and redundant indexes using the sys schema.
These are the low-hanging fruit for the LLM agent to recommend
index cleanup.

Each list is stored in full under one snapshot_time, but only when it
differs from the last list stored or that one is older than
slow_loop.snapshot_heartbeat_hours. Readers keep taking the newest
snapshot_time as the current list.

Above slow_loop.max_tables_per_cycle tables, the unused-index query covers
that many tables per cycle, round-robin, and its result replaces those
tables' entries in the last list; the redundant-index query can't be
limited to some tables, so it runs once per ceil(N / cap) cycles.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from collectors.base import BaseCollector
from collectors import queries
from collectors.rotation import (
    TableRotation, max_tables_per_cycle, rotation_cycles, table_filter_clause,
)
from config import get_config, get_excluded_schemas_sql
from storage import writer
from storage.connection import get_mon_reader
from storage.schema_tables import snapshot_heartbeat

if TYPE_CHECKING:
    from config.server_context import ServerContext

logger = logging.getLogger(__name__)


def _normalize(value):
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    return None if value is None else str(value)


class _LastWritten:
    """The last list stored per server (as a set of row tuples) and when.

    Seeded from the newest stored snapshot on first use, so a restart does
    not store an unchanged list again.
    """

    def __init__(self, table: str, columns: list[str]):
        self.table = table
        self.columns = columns
        self._last: dict[str, tuple[frozenset, datetime | None]] = {}

    def _key(self, rows: list[dict]) -> frozenset:
        return frozenset(tuple(_normalize(r.get(c)) for c in self.columns) for r in rows)

    def _load(self, sid: str) -> tuple[frozenset, datetime | None]:
        try:
            with get_mon_reader() as conn:
                rows = conn.execute(
                    f"SELECT {', '.join(self.columns)}, snapshot_time FROM {self.table} "
                    f"WHERE server_id = ? AND snapshot_time = "
                    f"(SELECT MAX(snapshot_time) FROM {self.table} WHERE server_id = ?)",
                    (sid, sid),
                ).fetchall()
            if not rows:
                return frozenset(), None
            return (self._key([dict(r) for r in rows]),
                    datetime.fromisoformat(rows[0]["snapshot_time"]))
        except Exception as e:
            logger.debug(f"No stored {self.table} list for '{sid}': {e}")
            return frozenset(), None

    def rows(self, sid: str) -> list[dict]:
        """The last list stored, as row dicts (values as strings)."""
        if sid not in self._last:
            self._last[sid] = self._load(sid)
        return [dict(zip(self.columns, values)) for values in self._last[sid][0]]

    def should_write(self, sid: str, rows: list[dict], now: datetime) -> bool:
        if sid not in self._last:
            self._last[sid] = self._load(sid)
        last, written_at = self._last[sid]
        if self._key(rows) != last:
            return True
        return bool(rows) and (written_at is None or now - written_at >= snapshot_heartbeat())

    def mark_written(self, sid: str, rows: list[dict], now: datetime) -> None:
        self._last[sid] = (self._key(rows), now if rows else None)


class UnusedIndexCollector(BaseCollector):
    """Indexes that exist but have never been used since server start."""

    def __init__(self):
        super().__init__()
        self._written = _LastWritten(
            "unused_index_snapshots", ["object_schema", "table_name", "index_name"])
        self._rotation = TableRotation("unused_indexes")

    @property
    def name(self) -> str:
        return "unused_indexes"

    def collect(self, now: datetime, ctx: ServerContext) -> dict:
        excluded = get_excluded_schemas_sql()
        sid = ctx.server_id
        cap = max_tables_per_cycle(get_config().get("slow_loop", {}) or {})

        with ctx.get_connection() as conn:
            cursor = conn.cursor(dictionary=True)
            cursor.execute(queries.TABLE_DISCOVERY.format(excluded_schemas=excluded))
            existing = {(r["table_schema"], r["table_name"]) for r in cursor.fetchall()}
            selected, position = self._rotation.select(sid, existing, cap)
            table_filter, params = table_filter_clause(
                selected or [], columns=("object_schema", "object_name"))
            sql = queries.UNUSED_INDEXES.format(
                excluded_schemas=excluded, table_filter=table_filter)
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            rows = cursor.fetchall()

        if selected is not None:
            # This cycle checked `selected` only: keep the last list's
            # entries for the other tables that still exist.
            checked = set(selected)
            rows = rows + [
                r for r in self._written.rows(sid)
                if (r["object_schema"], r["table_name"]) not in checked
                and (r["object_schema"], r["table_name"]) in existing
            ]

        for row in rows:
            row["snapshot_time"] = now
            row["server_id"] = sid

        return {"unused_indexes": rows, "sid": sid, "now": now,
                "write": self._written.should_write(sid, rows, now),
                "rotation_position": position}

    def store(self, data: dict) -> None:
        if data.get("write", True):
            writer.write_unused_indexes(data["unused_indexes"])
            if "sid" in data:
                self._written.mark_written(data["sid"], data["unused_indexes"], data["now"])
        if "sid" in data:
            self._rotation.advance(data["sid"], data.get("rotation_position"))


class RedundantIndexCollector(BaseCollector):
    """Indexes that are fully covered by another index on the same table."""

    def __init__(self):
        super().__init__()
        self._written = _LastWritten("redundant_index_snapshots", [
            "table_schema", "table_name", "redundant_index_name", "redundant_index_columns",
            "dominant_index_name", "dominant_index_columns", "subpart_exists",
            "sql_drop_index",
        ])
        # server_id → cycles left before the next query, on schemas over the cap
        self._skip: dict[str, int] = {}

    @property
    def name(self) -> str:
        return "redundant_indexes"

    def collect(self, now: datetime, ctx: ServerContext) -> dict:
        excluded = get_excluded_schemas_sql()
        sid = ctx.server_id
        cap = max_tables_per_cycle(get_config().get("slow_loop", {}) or {})

        with ctx.get_connection() as conn:
            cursor = conn.cursor(dictionary=True)
            # sys.schema_redundant_indexes reads every table whatever the
            # filter; above the cap, run it once per rotation of the others.
            cursor.execute(queries.TABLE_DISCOVERY.format(excluded_schemas=excluded))
            cycles = rotation_cycles(len(cursor.fetchall()), cap)
            if self._skip.get(sid, 0) > 0:
                self._skip[sid] -= 1
                return {"redundant_indexes": [], "write": False}
            self._skip[sid] = cycles - 1
            cursor.execute(queries.REDUNDANT_INDEXES.format(excluded_schemas=excluded))
            rows = cursor.fetchall()

        for row in rows:
            row["snapshot_time"] = now
            row["server_id"] = ctx.server_id
            # Convert boolean to int for SQLite
            row["subpart_exists"] = 1 if row.get("subpart_exists") else 0

        return {"redundant_indexes": rows, "sid": ctx.server_id, "now": now,
                "write": self._written.should_write(ctx.server_id, rows, now)}

    def store(self, data: dict) -> None:
        if not data.get("write", True):
            return
        writer.write_redundant_indexes(data["redundant_indexes"])
        if "sid" in data:
            self._written.mark_written(data["sid"], data["redundant_indexes"], data["now"])


_unused_index_collector = UnusedIndexCollector()
_redundant_index_collector = RedundantIndexCollector()
