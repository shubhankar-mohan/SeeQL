"""GCP slow-log collector: every entry stored once, at its own time.

Cloud Logging is faked at the client boundary (``cloud_logging.Client``);
the fake honours the filter's ``timestamp>=`` bound, ``order_by``,
``page_size`` and ``max_results`` like the real API and pages lazily.
Rows go to a real monitoring SQLite database.
"""

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

pytest.importorskip("google.cloud.logging")

import config as config_module  # noqa: E402
import collectors.gcp_slow_log as g  # noqa: E402
from config.server_context import ServerContext  # noqa: E402

START = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
CTX = ServerContext(server_id="gcp-srv", display_name="x",
                    gcp_config={"project_id": "p", "cloud_sql_instance_id": "i"})


def _payload(i, ts):
    return (
        f"# Time: {ts.strftime('%Y-%m-%dT%H:%M:%S.%fZ')}\n"
        f"# User@Host: app[app] @  [10.0.0.{i % 250}]  Id: {1000 + i}\n"
        f"# Query_time: 2.{i % 1000:03d}  Lock_time: 0.000100 Rows_sent: 1  "
        f"Rows_examined: {50000 + i}\n"
        f"use shop;\nSET timestamp={int(ts.timestamp())};\n"
        f"SELECT * FROM orders WHERE email = 'user{i}@example.com';"
    )


class _Entry:
    def __init__(self, i, ts, visible_at=None):
        self.insert_id = f"id{i:06d}"
        self.timestamp = ts
        self.payload = _payload(i, ts)
        self.visible_at = visible_at or ts


class FakeLogging:
    """Stands in for google.cloud.logging.Client."""

    entries: list = []
    clock = START
    fetched = 0
    calls: list = []

    def __init__(self, *args, **kwargs):
        pass

    def list_entries(self, *, filter_=None, order_by=None, max_results=None,
                     page_size=None, **kwargs):
        FakeLogging.calls.append({"filter": filter_, "order_by": order_by,
                                  "max_results": max_results, "page_size": page_size})
        raw = re.search(r'timestamp>="([^"]+)"', filter_).group(1)
        cutoff = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        rows = [e for e in FakeLogging.entries
                if e.timestamp >= cutoff and e.visible_at <= FakeLogging.clock]
        rows.sort(key=lambda e: e.timestamp, reverse=(order_by == g.cloud_logging.DESCENDING))
        if max_results is not None:
            rows = rows[:max_results]

        def _gen():
            for e in rows:
                FakeLogging.fetched += 1
                yield e
        return _gen()


class _Clock(datetime):
    """Wall clock pinned to the fake's clock, in case the collector reads it."""

    @classmethod
    def now(cls, tz=None):
        return FakeLogging.clock if tz else FakeLogging.clock.replace(tzinfo=None)


@pytest.fixture
def env(mon_db):
    _, db_path = mon_db
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "gcp": {"project_id": "p"},
    }
    FakeLogging.entries = []
    FakeLogging.clock = START
    FakeLogging.fetched = 0
    FakeLogging.calls = []
    with patch.object(g.cloud_logging, "Client", FakeLogging), \
         patch.object(g, "get_monitoring_credentials", lambda: object()), \
         patch.object(g, "datetime", _Clock):
        yield db_path


def _stream(per_minute, minutes, start=START, first=0):
    out = []
    for n in range(per_minute * minutes):
        ts = start + timedelta(seconds=n * 60.0 / per_minute, microseconds=137)
        out.append(_Entry(first + n, ts))
    return out


def _run(collector, at):
    FakeLogging.clock = at
    data = collector.collect(at.replace(tzinfo=None), CTX)
    collector.store(data)
    return data


def _run_every_5_min(collector, minutes, start=START):
    t = start
    while t <= start + timedelta(minutes=minutes):
        _run(collector, t)
        t += timedelta(minutes=5)


def _rows(db_path):
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM slow_query_log ORDER BY snapshot_time").fetchall()
    con.close()
    return rows


@pytest.mark.parametrize("per_minute", [5, 43])
def test_steady_stream_is_stored_once_with_nothing_lost(env, per_minute):
    FakeLogging.entries = _stream(per_minute, 60)
    _run_every_5_min(g.GCPSlowLogCollector(), 60)

    rows = _rows(env)
    texts = [r["sql_text"] for r in rows]
    assert len(texts) == len(set(texts)), "duplicates stored"
    assert len(rows) == per_minute * 60


def test_snapshot_time_is_the_entry_timestamp(env):
    FakeLogging.entries = _stream(1, 3)
    _run(g.GCPSlowLogCollector(), START + timedelta(minutes=5))

    rows = _rows(env)
    assert [r["snapshot_time"] for r in rows] == [
        e.timestamp.replace(tzinfo=None).isoformat() for e in FakeLogging.entries
    ]


def test_parsed_fields(env):
    FakeLogging.entries = _stream(1, 1)
    _run(g.GCPSlowLogCollector(), START + timedelta(minutes=5))

    (row,) = _rows(env)
    assert row["server_id"] == "gcp-srv"
    assert row["user"] == "app"
    assert row["host"] == "10.0.0.0"
    assert row["sql_text"] == "SELECT * FROM orders WHERE email = 'user0@example.com';"
    assert row["rows_examined"] == 50000


def test_per_cycle_cap_resumes_next_cycle_without_loss(env, monkeypatch, caplog):
    monkeypatch.setattr(g, "_MAX_ENTRIES_PER_CYCLE", 50)
    FakeLogging.entries = _stream(30, 5)        # 150 entries in one window
    collector = g.GCPSlowLogCollector()

    at = START + timedelta(minutes=5)
    _run(collector, at)
    assert len(_rows(env)) == 50
    assert "cap" in caplog.text.lower()
    # Lazy paging: the collector stops reading once the cap is reached.
    assert FakeLogging.fetched <= 50 + g._PAGE_SIZE

    _run(collector, at + timedelta(minutes=5))
    _run(collector, at + timedelta(minutes=10))
    texts = [r["sql_text"] for r in _rows(env)]
    assert len(texts) == 150 == len(set(texts))


def test_restart_does_not_store_again(env):
    FakeLogging.entries = _stream(5, 30)
    _run_every_5_min(g.GCPSlowLogCollector(), 15)
    stored = len(_rows(env))
    assert stored > 0

    # New process: the high-water mark comes from the stored rows.
    _run_every_5_min(g.GCPSlowLogCollector(), 15, start=START + timedelta(minutes=15))
    texts = [r["sql_text"] for r in _rows(env)]
    assert len(texts) == len(set(texts))
    assert len(texts) == len(FakeLogging.entries)


def test_late_arriving_entry_is_stored_once(env):
    collector = g.GCPSlowLogCollector()
    FakeLogging.entries = _stream(1, 5)
    late_ts = START + timedelta(minutes=4, seconds=30)
    late = _Entry(999, late_ts, visible_at=START + timedelta(minutes=6))
    FakeLogging.entries.append(late)

    _run(collector, START + timedelta(minutes=5))      # late entry not visible yet
    _run(collector, START + timedelta(minutes=10))
    _run(collector, START + timedelta(minutes=15))

    texts = [r["sql_text"] for r in _rows(env)]
    assert len(texts) == 6 == len(set(texts))
    assert "SELECT * FROM orders WHERE email = 'user999@example.com';" in texts


def test_a_late_cycle_loses_nothing(env):
    """A medium run delayed by more than the old 10-minute lookback."""
    FakeLogging.entries = _stream(5, 40)
    collector = g.GCPSlowLogCollector()
    _run(collector, START + timedelta(minutes=5))
    _run(collector, START + timedelta(minutes=40))     # 35 minutes later
    assert len(_rows(env)) == 200


def test_failed_store_does_not_advance_the_high_water_mark(env):
    FakeLogging.entries = _stream(1, 5)
    collector = g.GCPSlowLogCollector()
    FakeLogging.clock = START + timedelta(minutes=5)
    data = collector.collect(FakeLogging.clock.replace(tzinfo=None), CTX)
    with patch.object(g.writer, "write_slow_queries", autospec=True,
                      side_effect=RuntimeError("disk full")):
        with pytest.raises(RuntimeError):
            collector.store(data)

    _run(collector, START + timedelta(minutes=10))
    assert len(_rows(env)) == 5
