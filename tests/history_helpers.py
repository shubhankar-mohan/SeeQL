"""Shared by the tests that check old history does not add work to a reader.

Work is counted in SQLite VM steps (a progress-handler tick every
STEPS_PER_TICK steps), not seconds, so the checks are deterministic.
"""

import sqlite3
from datetime import datetime, timedelta, timezone

from tests.test_time_window_index_use import _REAL_CONNECT

STEPS_PER_TICK = 1000
OLD_ROWS = 20_000
# One full scan of OLD_ROWS rows costs well over 20k VM steps (20 ticks).
ALLOWED_EXTRA_TICKS = 20
SERVER = "grandline-prod"

# First match wins: the column retention and the readers filter on.
_TIME_COLS = ("snapshot_time", "captured_at", "detected_at", "analyzed_at", "fired_at",
              "received_at", "started_at", "start_time", "sampled_at", "created_at")
_NOT_HISTORY = {"servers"}
# Old rows look like a long-running install's: anomaly events already grouped into an
# incident, incidents resolved, investigations finished.
_OLD_ROW_VALUES = {
    "anomaly_events": {"incident_id": 1},
    "incident_windows": {"status": "resolved"},
    "investigations": {"status": "completed"},
}


class StepCounter(sqlite3.Connection):
    ticks = 0

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.set_progress_handler(self._tick, STEPS_PER_TICK)

    @staticmethod
    def _tick():
        StepCounter.ticks += 1
        return 0


def count_steps(monkeypatch):
    """Route every sqlite3.connect through StepCounter."""
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: _REAL_CONNECT(*a, factory=StepCounter, **k))


def _time_column(conn, table):
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    return next((c for c in _TIME_COLS if c in cols), None)


def _made_up_row(info, ts_col, ts, i):
    row = []
    for _cid, name, ctype, _notnull, _default, _pk in info:
        ctype = (ctype or "").upper()
        if name == ts_col or name.endswith(("_time", "_at")):
            row.append(ts)
        elif name == "server_id":
            row.append(SERVER)
        elif name.endswith("_id"):
            row.append(10_000_000 + i)  # never a real parent row
        elif "INT" in ctype:
            row.append(1)
        elif "REAL" in ctype or "FLOA" in ctype or "DOUB" in ctype:
            row.append(1.0)
        else:
            row.append("x")
    return row


def add_history_to_every_table(db, rows=OLD_ROWS):
    """Add `rows` rows dated 60-100 days ago to every table with a time column.

    Existing rows are copied with old timestamps; a table the DB leaves empty
    gets made-up rows, so every table, including ones added later, is covered.
    Returns the tables that got history.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    conn = _REAL_CONNECT(db)
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    covered = []
    for table in tables:
        ts_col = _time_column(conn, table)
        if table in _NOT_HISTORY or not ts_col:
            continue
        info = [r for r in conn.execute(f"PRAGMA table_info({table})") if r[1] != "id"]
        cols = [r[1] for r in info]
        sample = conn.execute(f"SELECT {','.join(cols)} FROM {table} LIMIT 200").fetchall()
        fixed = {cols.index(c): v for c, v in _OLD_ROW_VALUES.get(table, {}).items()}
        ts_i = cols.index(ts_col)

        def gen():
            for i in range(rows):
                ts = (now - timedelta(days=100 - 40 * i / rows)).isoformat()
                if sample:
                    row = list(sample[i % len(sample)])
                    row[ts_i] = ts
                else:
                    row = _made_up_row(info, ts_col, ts, i)
                for j, v in fixed.items():
                    row[j] = v
                yield row

        conn.executemany(f"INSERT OR IGNORE INTO {table} ({','.join(cols)}) "
                         f"VALUES ({','.join('?' * len(cols))})", gen())
        covered.append(table)
    conn.commit()
    conn.close()
    return covered
