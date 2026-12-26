"""The same-hour baseline reads only the hours it uses.

It used to select its rows with strftime('%w'/'%H') on the timestamp, which
the (server_id, time) index cannot use: every cycle, for each same-hour
metric, it walked every row of the last 28 days (every variable of
global_status_snapshots) and kept about 2% of them, twice. It now reads the
matching weekday-hour ranges (five weeks x the +/-1 hour band) as index range
reads. The rows chosen, the incident exclusion and so the baseline must be
exactly what the old query produced; the old query is kept below, verbatim,
as the reference.
"""

import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import alerting.anomaly as anomaly
import config as config_module
from storage.connection import reset_connections
from tests.history_helpers import StepCounter, count_steps
from tests.test_time_window_index_use import _REAL_CONNECT

SCHEMA_SQL_PATH = Path(__file__).parent.parent / "storage" / "schema.sql"
SID = "srv-a"

# A Wednesday; every test "now" is on this day.
DAY = datetime(2026, 3, 18)
OTHER_VARIABLES = ("Threads_running", "Threads_connected", "Com_select", "Com_insert",
                   "Innodb_rows_read")

# --- the baseline query before this change, verbatim (WINDOW_LOOKBACK inlined) ---
_OLD_TS = "REPLACE({time_col}, 'T', ' ')"
_OLD_EXCLUDE = """
      AND NOT EXISTS (
          SELECT 1 FROM incident_windows iw
          WHERE iw.server_id = {table}.server_id
            AND iw.start_time >= strftime('%Y-%m-%dT%H:%M:%f', {time_col}, '-1440 minutes')
            AND {time_col}
                BETWEEN iw.start_time AND iw.end_time
      )
"""
_OLD_SAME_HOUR = """
SELECT AVG(val) as mean,
       CASE WHEN COUNT(*) > 1
            THEN SQRT(SUM((val - avg_sub.avg_val) * (val - avg_sub.avg_val)) / (COUNT(*) - 1))
            ELSE 0 END as stddev,
       COUNT(*) as cnt
FROM (
    SELECT {value_col} as val
    FROM {table}
    WHERE {time_col} >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-28 days')
      AND {time_col} < strftime('%Y-%m-%dT%H:%M:%f', 'now', '-10 minutes')
      AND strftime('%w', """ + _OLD_TS + """) = strftime('%w', 'now')
      AND strftime('%H', """ + _OLD_TS + """) IN ({hour_band})
      {extra_where}""" + _OLD_EXCLUDE + """
) sub
CROSS JOIN (
    SELECT AVG({value_col}) as avg_val
    FROM {table}
    WHERE {time_col} >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-28 days')
      AND {time_col} < strftime('%Y-%m-%dT%H:%M:%f', 'now', '-10 minutes')
      AND strftime('%w', """ + _OLD_TS + """) = strftime('%w', 'now')
      AND strftime('%H', """ + _OLD_TS + """) IN ({hour_band})
      {extra_where}""" + _OLD_EXCLUDE + """
) avg_sub
"""


def _old_same_hour(conn, metric, now):
    """Run the old query with SQLite's 'now' pinned to `now`."""
    h = now.hour
    band = ", ".join(f"'{x:02d}'" for x in ((h - 1) % 24, h, (h + 1) % 24))
    sql = _OLD_SAME_HOUR.format(hour_band=band, **anomaly.METRIC_CONFIGS[metric])
    pinned = "'" + now.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "'"
    sql = sql.replace("'now'", pinned)
    return conn.execute(sql, (SID, SID)).fetchone()


def _stamp(dt, i):
    """Vary the stored format the way collectors do: plain, with a
    fraction, with a +00:00 suffix. Rows land exactly on hour boundaries too."""
    if i % 3 == 0:
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    if i % 3 == 1:
        return (dt + timedelta(milliseconds=250)).isoformat()
    return dt.replace(tzinfo=timezone.utc).isoformat()


@pytest.fixture(scope="module")
def history_db(tmp_path_factory):
    """37 days of 5-minute samples of six status variables, and an incident
    window of 40 minutes every 6 hours on this server (about 11% of the
    time), plus one on another server that covers everything. Read-only."""
    db = tmp_path_factory.mktemp("same_hour") / "same_hour.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(SCHEMA_SQL_PATH.read_text())
    start = DAY - timedelta(days=36)
    rows = []
    for i in range(37 * 288):
        dt = start + timedelta(minutes=5 * i)
        ts = _stamp(dt, i)
        qps = 1000 + 300 * math.sin(i / 37.0) + (i * 7919) % 211 - 105
        rows.append((ts, SID, "Queries", i, qps))
        for v in OTHER_VARIABLES:
            rows.append((ts, SID, v, i % 97, None))
    conn.executemany("INSERT INTO global_status_snapshots (snapshot_time, server_id,"
                     " variable_name, raw_value, per_second) VALUES (?, ?, ?, ?, ?)", rows)
    windows = []
    t = start + timedelta(hours=2)
    while t < DAY + timedelta(days=1):
        windows.append((SID, t.isoformat(), (t + timedelta(minutes=40)).isoformat()))
        t += timedelta(hours=6)
    windows.append(("other-server", start.isoformat(), (DAY + timedelta(days=1)).isoformat()))
    conn.executemany("INSERT INTO incident_windows (server_id, start_time, end_time, severity,"
                     " involved_metrics, event_count, status) VALUES (?, ?, ?, 'warning',"
                     " '[\"qps\"]', 1, 'resolved')", windows)
    conn.commit()
    conn.close()
    return db


@pytest.fixture
def history(history_db):
    db = history_db
    config_module._config = {
        "monitoring_db": {"path": str(db), "wal_mode": False, "busy_timeout_ms": 5000},
        "intervals": {"medium_loop": 300},
    }
    reset_connections()
    yield db
    reset_connections()


def _pin_clock(monkeypatch, now):
    monkeypatch.setattr(anomaly, "_utcnow", lambda: now)


# At 00:xx and 23:xx the old query wrapped the hour but not the weekday (see
# test_band_around_midnight_is_the_neighbouring_hours); every other hour must match.
@pytest.mark.parametrize("hour", range(1, 23))
def test_same_rows_and_same_baseline_as_the_old_query(history, monkeypatch, hour):
    now = DAY + timedelta(hours=hour, minutes=37, seconds=12, milliseconds=345)
    conn = _REAL_CONNECT(str(history))
    conn.row_factory = sqlite3.Row
    old = _old_same_hour(conn, "qps", now)
    conn.close()
    assert old["cnt"] > 100

    _pin_clock(monkeypatch, now)
    new = anomaly.compute_baseline("qps", anomaly.METRIC_CONFIGS["qps"], server_id=SID)
    assert new is not None
    assert new.sample_count == old["cnt"]
    assert new.mean == pytest.approx(old["mean"], rel=1e-12)
    assert new.stddev == pytest.approx(old["stddev"], rel=1e-9)


@pytest.mark.parametrize("hour, inside, outside", [
    # 00:37 on a Wednesday: 23:00-24:00 on Tuesday is a neighbour, not
    # Wednesday 23:00, almost a day away.
    (0, timedelta(minutes=-30), timedelta(hours=23, minutes=30)),
    # 23:37: Thursday 00:xx is the neighbour, not Wednesday 00:xx.
    (23, timedelta(hours=24, minutes=30), timedelta(minutes=30)),
])
def test_band_around_midnight_is_the_neighbouring_hours(hour, inside, outside):
    """The +/-1 hour band is the three hours around this time of the week.
    The old strftime('%w'/'%H') filter wrapped the hour but kept the
    weekday, so at 00:xx it took 23:00 at the END of the same weekday."""
    now = DAY + timedelta(hours=hour, minutes=37)
    ranges = anomaly._same_hour_ranges(now)
    week_ago = DAY - timedelta(days=7)

    def covered(dt):
        ts = dt.strftime("%Y-%m-%dT%H:%M:%S")
        return any(lo <= ts < hi for lo, hi in ranges)

    assert covered(week_ago + inside)
    assert not covered(week_ago + outside)
    assert len(ranges) == 5 and all(lo < hi for lo, hi in ranges)


def test_rows_on_an_hour_boundary_are_kept_as_before(history, monkeypatch):
    """A row stamped exactly HH:00:00 without a fraction belongs to hour HH:
    the old strftime('%H') said so, and a range bound written as HH:00:00.000
    would sort after it and drop it."""
    now = DAY + timedelta(hours=10, minutes=37)
    _pin_clock(monkeypatch, now)
    ranges = anomaly._same_hour_ranges(now)
    boundary = (DAY - timedelta(days=7)).strftime("%Y-%m-%dT09:00:00")
    assert any(lo <= boundary < hi for lo, hi in ranges)


def test_reads_a_small_fraction_of_the_old_work(history, monkeypatch):
    now = DAY + timedelta(hours=13, minutes=37, seconds=12, milliseconds=345)
    conn = _REAL_CONNECT(str(history), factory=StepCounter)
    conn.row_factory = sqlite3.Row
    StepCounter.ticks = 0
    _old_same_hour(conn, "qps", now)
    old_ticks = StepCounter.ticks
    conn.close()

    count_steps(monkeypatch)
    reset_connections()
    _pin_clock(monkeypatch, now)
    StepCounter.ticks = 0
    assert anomaly.compute_baseline("qps", anomaly.METRIC_CONFIGS["qps"], server_id=SID)
    new_ticks = StepCounter.ticks
    # 15 of the 672 hours in 28 days, read once instead of twice.
    assert old_ticks > 500
    assert new_ticks * 10 < old_ticks, f"old {old_ticks}k steps, new {new_ticks}k steps"


def test_every_baseline_read_is_an_index_range(history, monkeypatch):
    """The plan check in test_time_window_index_use only sees SQL with a
    'now' in it; these bounds are bound parameters, so check them here."""
    seen = []

    class Recorder(sqlite3.Connection):
        def execute(self, sql, *args):
            seen.append((sql, args[0] if args else ()))
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: _REAL_CONNECT(*a, factory=Recorder, **k))
    reset_connections()
    _pin_clock(monkeypatch, DAY + timedelta(hours=9, minutes=5))
    for metric in ("qps", "threads_running"):
        anomaly.compute_baseline(metric, anomaly.METRIC_CONFIGS[metric], server_id=SID)
    plans = []
    plan_conn = _REAL_CONNECT(str(history))
    for sql, params in seen:
        if "ranges" in sql:
            plans += [r[-1] for r in plan_conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
    plan_conn.close()
    assert any(p.startswith("SEARCH global_status_snapshots USING INDEX") for p in plans)
    assert not [p for p in plans if p.startswith("SCAN global_status_snapshots")], plans
