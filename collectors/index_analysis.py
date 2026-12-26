"""
Index Analysis Collectors — runs in the slow loop.

Detects unused and redundant indexes using the sys schema.
These are the low-hanging fruit for the LLM agent to recommend
index cleanup.

Each list is stored in full under one snapshot_time, but only when it
differs from the last list stored or that one is older than
slow_loop.snapshot_heartbeat_hours. Readers keep taking the newest
snapshot_time as the current list.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from collectors.base import BaseCollector
from collectors import queries
from config import get_excluded_schemas_sql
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

    @property
    def name(self) -> str:
        return "unused_indexes"

    def collect(self, now: datetime, ctx: ServerContext) -> dict:
        excluded = get_excluded_schemas_sql()
        sql = queries.UNUSED_INDEXES.format(excluded_schemas=excluded)

        with ctx.get_connection() as conn:
            cursor = conn.cursor(dictionary=True)
            cursor.execute(sql)
            rows = cursor.fetchall()

        for row in rows:
            row["snapshot_time"] = now
            row["server_id"] = ctx.server_id

        return {"unused_indexes": rows, "sid": ctx.server_id, "now": now,
                "write": self._written.should_write(ctx.server_id, rows, now)}

    def store(self, data: dict) -> None:
        if not data.get("write", True):
            return
        writer.write_unused_indexes(data["unused_indexes"])
        if "sid" in data:
            self._written.mark_written(data["sid"], data["unused_indexes"], data["now"])


class RedundantIndexCollector(BaseCollector):
    """Indexes that are fully covered by another index on the same table."""

    def __init__(self):
        super().__init__()
        self._written = _LastWritten("redundant_index_snapshots", [
            "table_schema", "table_name", "redundant_index_name", "redundant_index_columns",
            "dominant_index_name", "dominant_index_columns", "subpart_exists",
            "sql_drop_index",
        ])

    @property
    def name(self) -> str:
        return "redundant_indexes"

    def collect(self, now: datetime, ctx: ServerContext) -> dict:
        excluded = get_excluded_schemas_sql()
        sql = queries.REDUNDANT_INDEXES.format(excluded_schemas=excluded)

        with ctx.get_connection() as conn:
            cursor = conn.cursor(dictionary=True)
            cursor.execute(sql)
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
