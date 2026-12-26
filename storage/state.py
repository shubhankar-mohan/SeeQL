"""
Small persisted values, by key, in the monitoring DB's ``seeql_state`` table:
state that must outlive the process (when retention last completed, where
the slow loop's table rotation stands).
"""

import logging
from datetime import datetime, timezone

from storage.connection import get_mon_connection, get_mon_reader

logger = logging.getLogger(__name__)

_CREATE = """
    CREATE TABLE IF NOT EXISTS seeql_state (
        key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
    )
"""


def get_state(key: str) -> str | None:
    """The stored value, or None if there is none (or it can't be read)."""
    try:
        with get_mon_reader() as conn:
            row = conn.execute("SELECT value FROM seeql_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None
    except Exception as e:
        logger.debug(f"Could not read state {key!r}: {e}")
        return None


def set_state(key: str, value: str) -> None:
    """Store a value (raises if the write fails)."""
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    with get_mon_connection() as conn:
        conn.execute(_CREATE)
        conn.execute(
            "INSERT INTO seeql_state (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, value, now),
        )
