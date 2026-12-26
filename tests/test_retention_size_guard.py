"""The max_size_mb guard must converge on the cap, not saw through history.

It used to halve retention from the configured days until live data fit
(90 -> 45 -> 22 -> 11 -> 5 ...). Those steps are so coarse that "90-day
retention" became a sawtooth: on a 6.6 GB copy of six months of history with a
5000 MB cap the first run went 90 -> 45 -> 22 and deleted 3.8 M rows in the last
pass, and in a 120-day time-lapse history grew 22 -> 28 days and was then cut
back to 22 in one run, every 7 days.

The guard now sizes the cut from the measured live bytes per day of history, so
each run removes about what one day adds.
"""

from datetime import datetime, timedelta

import pytest

import config as config_module
import storage.retention as retention
from storage.connection import get_mon_connection, reset_connections

ROWS_PER_DAY = 1000          # ~1.4 MB of live data per day with the indexes
BASE = datetime(2026, 1, 1)


def _configure(db_path, max_size_mb, days=90):
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000,
                          "max_size_mb": max_size_mb},
        "retention": {"days": days, "batch_rows": 500},
    }
    reset_connections()


def _insert_day(day: int) -> None:
    start = BASE + timedelta(days=day)
    step = 86400 / ROWS_PER_DAY
    with get_mon_connection() as conn:
        conn.executemany(
            "INSERT INTO global_status_snapshots "
            "(snapshot_time, server_id, variable_name, raw_value) VALUES (?,?,?,?)",
            [((start + timedelta(seconds=i * step)).isoformat(), "default",
              f"var{i % 40}", "x" * 1000) for i in range(ROWS_PER_DAY)],
        )


def _history_days(now: datetime) -> float:
    with get_mon_connection() as conn:
        oldest = conn.execute("SELECT MIN(snapshot_time) FROM global_status_snapshots").fetchone()[0]
    return (now - datetime.fromisoformat(oldest)).total_seconds() / 86400


def _rows() -> int:
    with get_mon_connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM global_status_snapshots").fetchone()[0]


def _live_mb() -> float:
    return retention._live_data_bytes() / 2**20


@pytest.fixture(autouse=True)
def _no_env_cap(monkeypatch):
    monkeypatch.delenv("SEEQL_DB_MAX_SIZE_MB", raising=False)
    yield
    reset_connections()


class TestGuardConverges:
    def test_daily_runs_settle_instead_of_sawing(self, mon_db):
        """25 simulated days, one day of data and one retention run per day.
        Once the cap is reached every run must remove about one day, and the
        history kept must hold steady."""
        _, db_path = mon_db
        _configure(db_path, max_size_mb=10)

        deleted, history = [], []
        for day in range(25):
            _insert_day(day)
            now = BASE + timedelta(days=day + 1)
            before = _rows()
            retention.run_retention_cleanup(now=now)
            deleted.append(before - _rows())
            history.append(_history_days(now))
            assert _live_mb() <= 10, f"day {day + 1}: live data over the cap"

        first_cut = next(i for i, n in enumerate(deleted) if n)
        assert max(deleted) <= 1.5 * ROWS_PER_DAY, (
            f"one run deleted {max(deleted)} rows ({max(deleted) / ROWS_PER_DAY:.1f} days): "
            f"history per day {[round(h, 1) for h in history]}")
        settled = history[first_cut:]
        assert max(settled) - min(settled) <= 1.5, (
            f"history swings {min(settled):.1f}..{max(settled):.1f} days")

    def test_first_run_on_a_large_backlog_lands_near_the_cap(self, mon_db):
        """40 days of history, a 12 MB cap that fits about 8: one run must
        keep close to what fits. Halving went 90 -> 45 -> 22 -> 11 -> 5 days."""
        _, db_path = mon_db
        _configure(db_path, max_size_mb=12)
        for day in range(40):
            _insert_day(day)
        now = BASE + timedelta(days=40)

        retention.run_retention_cleanup(now=now)

        assert 0.8 * 12 <= _live_mb() <= 12, (
            f"live {_live_mb():.1f} MB, {_history_days(now):.1f} days kept after the first run")

    def test_never_below_one_day(self, mon_db):
        """A cap smaller than one day of data keeps one day and reports failure."""
        _, db_path = mon_db
        _configure(db_path, max_size_mb=1)
        for day in range(5):
            _insert_day(day)
        now = BASE + timedelta(days=5)

        assert retention.check_db_size(now=now) is False
        assert _history_days(now) == pytest.approx(1.0, abs=0.01)

    def test_never_above_configured_days(self, mon_db):
        _, db_path = mon_db
        _configure(db_path, max_size_mb=100, days=3)
        for day in range(10):
            _insert_day(day)
        now = BASE + timedelta(days=10)

        retention.run_retention_cleanup(now=now)

        assert _history_days(now) == pytest.approx(3.0, abs=0.01)
        assert retention.retention_status()["effective_days"] == 3


class TestEffectiveRetentionIsVisible:
    def test_status_reports_the_size_limited_retention(self, mon_db, caplog):
        _, db_path = mon_db
        _configure(db_path, max_size_mb=10)
        for day in range(20):
            _insert_day(day)
        now = BASE + timedelta(days=20)

        with caplog.at_level("INFO", logger="storage.retention"):
            retention.run_retention_cleanup(now=now)

        status = retention.retention_status()
        assert status["configured_days"] == 90
        assert status["size_limited"] is True
        assert status["effective_days"] == pytest.approx(_history_days(now), abs=0.15)
        assert 5 < status["effective_days"] < 9
        assert status["max_size_mb"] == 10
        assert status["live_mb"] == pytest.approx(_live_mb(), abs=0.1)
        assert any("effective retention" in r.getMessage() for r in caplog.records)

    def test_health_endpoint_shows_it(self, mon_db, monkeypatch):
        from unittest.mock import create_autospec

        from fastapi.testclient import TestClient

        import api.routes
        from api.app import create_app

        _, db_path = mon_db
        _configure(db_path, max_size_mb=10)
        for day in range(20):
            _insert_day(day)
        retention.run_retention_cleanup(now=BASE + timedelta(days=20))
        monkeypatch.setattr(api.routes, "check_prod_connection", create_autospec(
            api.routes.check_prod_connection, return_value=True))

        body = TestClient(create_app()).get("/health").json()

        assert body["retention"]["size_limited"] is True
        assert body["retention"]["effective_days"] == retention.retention_status()["effective_days"]
