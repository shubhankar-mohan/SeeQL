"""
GCP Cloud Logging Slow Query Log Collector — runs in the medium loop.

Fetches slow query logs from Cloud Logging (Cloud SQL writes them there
when slow_query_log=ON). Parses the log entries into structured data.

Each entry is stored once, stamped with its own timestamp. A per-server
high-water mark (newest stored entry time plus the insertIds near it) says
where the next read starts; it lives in memory and is seeded from the newest
stored row when the process starts. Entries are read oldest first, page by
page, up to a per-cycle cap; the next cycle resumes where the cap stopped.
"""

from __future__ import annotations

import re
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from google.cloud import logging as cloud_logging

from collectors import get_monitoring_credentials
from collectors.base import BaseCollector
from config import get_config
from storage import writer
from storage.connection import get_mon_reader

if TYPE_CHECKING:
    from config.server_context import ServerContext

logger = logging.getLogger(__name__)

# Pattern to parse slow query log entries
# Example: "# Query_time: 1.234 Lock_time: 0.001 Rows_sent: 100 Rows_examined: 50000"
SLOW_LOG_PATTERN = re.compile(
    r"Query_time:\s*([\d.]+)\s+"
    r"Lock_time:\s*([\d.]+)\s+"
    r"Rows_sent:\s*(\d+)\s+"
    r"Rows_examined:\s*(\d+)"
)

USER_HOST_PATTERN = re.compile(
    r"User@Host:\s*(\S+)\[.*?\]\s*@\s*(\S*)"
)

# Log-only lines MySQL writes before the statement: the schema switch and
# the session's timestamp (sometimes with last_insert_id/insert_id).
_USE_LINE = re.compile(r"^use\s+[^;]+;$", re.IGNORECASE)
_SET_TIMESTAMP_LINE = re.compile(r"^SET\s+(?:\w+=\d+,\s*)*timestamp=\d+;$", re.IGNORECASE)

# Cloud Logging serves at most 1000 entries per page.
_PAGE_SIZE = 1000
# Entries stored per cycle at most; the rest are picked up next cycle.
_MAX_ENTRIES_PER_CYCLE = 5000
# How far back the very first read goes when nothing is stored yet.
_INITIAL_LOOKBACK = timedelta(minutes=10)
# Re-read this far behind the high-water mark: entries can reach Cloud
# Logging after newer ones did. Entries already stored are skipped by insertId.
_LATE_ARRIVAL_WINDOW = timedelta(minutes=2)


@dataclass
class _HighWater:
    newest: datetime | None = None              # newest stored entry, naive UTC
    seen: dict[str, datetime] = field(default_factory=dict)  # insertId -> time, near newest
    floor: datetime | None = None               # stored by an earlier process: skip up to here


def _entry_time(entry, fallback: datetime) -> datetime:
    """The entry's own timestamp as naive UTC (the collectors' format)."""
    ts = getattr(entry, "timestamp", None)
    if ts is None:
        return fallback
    if ts.tzinfo is not None:
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    return ts


class GCPSlowLogCollector(BaseCollector):
    """Fetches slow query logs from GCP Cloud Logging."""

    uses_mysql = False  # still runs when MySQL can't be reached

    def __init__(self):
        super().__init__()
        self._client = None
        self._high_water: dict[str, _HighWater] = {}

    @property
    def name(self) -> str:
        return "gcp_slow_log"

    def _get_client(self):
        if self._client is None:
            gcp_config = get_config().get("gcp") or {}
            project_id = gcp_config.get("project_id")
            creds = get_monitoring_credentials()
            if not project_id or creds is None:
                return None
            self._client = cloud_logging.Client(project=project_id, credentials=creds)
        return self._client

    def collect(self, now: datetime, ctx: ServerContext) -> dict:
        gcp_config = ctx.gcp_config or {}
        project_id = gcp_config.get("project_id")
        instance_id = gcp_config.get("cloud_sql_instance_id")
        if not project_id or not instance_id:
            return {"slow_queries": []}

        client = self._get_client()
        if client is None:
            return {"slow_queries": []}

        sid = ctx.server_id
        mark = self._high_water.get(sid) or self._load_high_water(sid)
        if mark.newest is None:
            start = now - _INITIAL_LOOKBACK
        else:
            start = mark.newest - _LATE_ARRIVAL_WINDOW

        log_filter = (
            f'resource.type="cloudsql_database" '
            f'resource.labels.database_id="{project_id}:{instance_id}" '
            f'log_id("cloudsql.googleapis.com/mysql-slow.log") '
            f'timestamp>="{start.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}"'
        )

        rows = []
        newest = mark.newest
        seen = dict(mark.seen)
        taken = 0
        try:
            entries = client.list_entries(
                filter_=log_filter,
                order_by=cloud_logging.ASCENDING,
                page_size=_PAGE_SIZE,
            )

            for entry in entries:
                ts = _entry_time(entry, now)
                payload = entry.payload if isinstance(entry.payload, str) else str(entry.payload)
                key = getattr(entry, "insert_id", None) or f"{ts.isoformat()}|{hash(payload)}"
                if key in seen or (mark.floor is not None and ts <= mark.floor):
                    continue
                if taken >= _MAX_ENTRIES_PER_CYCLE:
                    logger.warning(
                        f"gcp_slow_log[{sid}]: hit the cap of {_MAX_ENTRIES_PER_CYCLE} "
                        f"entries this cycle; resuming from {newest.isoformat()} next cycle"
                    )
                    break
                taken += 1
                seen[key] = ts
                if newest is None or ts > newest:
                    newest = ts
                parsed = self._parse_slow_entry(payload, ts)
                if parsed:
                    parsed["server_id"] = sid
                    rows.append(parsed)

        except Exception as e:
            logger.warning(f"Failed to fetch slow query logs: {e}")

        if newest is not None:
            keep_from = newest - _LATE_ARRIVAL_WINDOW
            seen = {k: t for k, t in seen.items() if t >= keep_from}
        return {
            "slow_queries": rows,
            "server_id": sid,
            "high_water": _HighWater(newest=newest, seen=seen, floor=mark.floor),
        }

    def store(self, data: dict) -> None:
        if data["slow_queries"]:
            writer.write_slow_queries(data["slow_queries"])
        # Advance only after the rows are written, so a failed write is
        # read again next cycle instead of being skipped.
        if "high_water" in data:
            self._high_water[data["server_id"]] = data["high_water"]

    def _load_high_water(self, server_id: str) -> _HighWater:
        """Seed from the newest stored row: everything at or before it was
        stored by an earlier process (insertIds aren't stored, so the
        boundary is by time)."""
        try:
            with get_mon_reader() as conn:
                row = conn.execute(
                    "SELECT MAX(snapshot_time) FROM slow_query_log WHERE server_id = ?",
                    (server_id,),
                ).fetchone()
            if row and row[0]:
                newest = datetime.fromisoformat(row[0])
                return _HighWater(newest=newest, floor=newest)
        except Exception as e:
            logger.debug(f"No stored slow-log high-water mark for '{server_id}': {e}")
        return _HighWater()

    def _parse_slow_entry(self, text: str, entry_time: datetime) -> dict | None:
        """Parse a slow query log entry into structured data."""
        stats_match = SLOW_LOG_PATTERN.search(text)
        if not stats_match:
            return None

        user_match = USER_HOST_PATTERN.search(text)
        host = user_match.group(2).strip("[]") if user_match else ""

        # Extract the actual SQL (everything after the stats line)
        lines = [line.strip() for line in text.strip().split("\n")]
        sql_lines = [
            line for line in lines
            if line and not line.startswith("#")
            and not _USE_LINE.match(line) and not _SET_TIMESTAMP_LINE.match(line)
        ]
        sql = " ".join(sql_lines).strip()
        if len(sql) > 1000:
            sql = sql[:1000]

        return {
            "snapshot_time": entry_time,
            "user": user_match.group(1) if user_match else None,
            "host": host or None,
            "query_time_sec": float(stats_match.group(1)),
            "lock_time_sec": float(stats_match.group(2)),
            "rows_sent": int(stats_match.group(3)),
            "rows_examined": int(stats_match.group(4)),
            "sql_text": sql or None,
        }


_gcp_slow_log_collector = GCPSlowLogCollector()
