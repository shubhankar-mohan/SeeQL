"""Retention must not leave kept incidents pointing at deleted rows.

incident_windows are kept 365 days, but their anomaly_events only 90 and the
agent_analyses they link to 180. After one run on six months of history,
5,132 of 10,224 windows had event_count > 0 and no events left, and after
180 days incident_windows.analysis_id points at deleted analyses. Rows a kept
window (or investigation) still refers to are now kept with it.
"""

from datetime import datetime, timedelta, timezone

import pytest

import config as config_module
import storage.retention as retention
from storage.connection import get_mon_connection, reset_connections

NOW = datetime.now(timezone.utc).replace(tzinfo=None)


def _ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def _analysis(conn, days_ago: float, kind: str = "incident") -> int:
    return conn.execute(
        "INSERT INTO agent_analyses (analyzed_at, server_id, analysis_type, severity) "
        "VALUES (?, 'default', ?, 'warning')", (_ago(days_ago), kind)).lastrowid


def _window(conn, days_ago: float, analysis_id: int | None, events: int) -> int:
    wid = conn.execute(
        "INSERT INTO incident_windows (server_id, start_time, end_time, severity, "
        "involved_metrics, event_count, analysis_id, status) "
        "VALUES ('default', ?, ?, 'warning', '[\"threads_running\"]', ?, ?, 'analyzed')",
        (_ago(days_ago), _ago(days_ago - 0.01), events, analysis_id)).lastrowid
    for _ in range(events):
        _event(conn, days_ago, wid)
    return wid


def _event(conn, days_ago: float, incident_id: int | None) -> int:
    return conn.execute(
        "INSERT INTO anomaly_events (detected_at, server_id, metric_name, current_value, "
        "baseline_mean, baseline_stddev, z_score, direction, severity, incident_id) "
        "VALUES (?, 'default', 'threads_running', 50, 5, 2, 22.5, 'high', 'warning', ?)",
        (_ago(days_ago), incident_id)).lastrowid


def _ids(conn, table: str) -> set[int]:
    return {r[0] for r in conn.execute(f"SELECT id FROM {table}")}


@pytest.fixture
def db(mon_db):
    _, db_path = mon_db
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "retention": {"days": 90},
    }
    reset_connections()
    yield
    reset_connections()


class TestKeptIncidentsKeepWhatTheyReferTo:
    def test_kept_window_keeps_its_events_and_analysis(self, db):
        with get_mon_connection() as conn:
            kept_analysis = _analysis(conn, 200)
            kept = _window(conn, 200, kept_analysis, events=3)
            kept_events = _ids(conn, "anomaly_events")
            old_analysis = _analysis(conn, 400)
            old = _window(conn, 400, old_analysis, events=2)
            loose_event = _event(conn, 200, None)
            routine = _analysis(conn, 200, kind="scheduled")

        retention.run_retention_cleanup(now=NOW)

        with get_mon_connection() as conn:
            assert _ids(conn, "incident_windows") == {kept}
            assert _ids(conn, "anomaly_events") == kept_events, (
                "a kept window's events are deleted at 90 days")
            assert _ids(conn, "agent_analyses") == {kept_analysis}, (
                "a kept window's analysis is deleted at 180 days")
            assert old not in _ids(conn, "incident_windows")
            assert loose_event not in _ids(conn, "anomaly_events")
            assert routine not in _ids(conn, "agent_analyses")
            assert old_analysis not in _ids(conn, "agent_analyses")

    def test_no_window_is_left_with_missing_events_or_analysis(self, db):
        with get_mon_connection() as conn:
            for age in (30, 100, 150, 200, 300, 370, 400):
                _window(conn, age, _analysis(conn, age), events=2)

        retention.run_retention_cleanup(now=NOW)

        with get_mon_connection() as conn:
            empty = conn.execute(
                "SELECT COUNT(*) FROM incident_windows w WHERE event_count > 0 AND NOT EXISTS "
                "(SELECT 1 FROM anomaly_events a WHERE a.incident_id = w.id)").fetchone()[0]
            dangling = conn.execute(
                "SELECT COUNT(*) FROM incident_windows w WHERE analysis_id IS NOT NULL AND "
                "NOT EXISTS (SELECT 1 FROM agent_analyses x WHERE x.id = w.analysis_id)"
            ).fetchone()[0]
            orphans = conn.execute(
                "SELECT COUNT(*) FROM anomaly_events a WHERE incident_id IS NOT NULL AND "
                "NOT EXISTS (SELECT 1 FROM incident_windows w WHERE w.id = a.incident_id)"
            ).fetchone()[0]
            windows = conn.execute("SELECT COUNT(*) FROM incident_windows").fetchone()[0]
        assert windows == 5
        assert (empty, dangling, orphans) == (0, 0, 0)

    def test_investigation_keeps_its_analysis(self, db):
        config_module._config["retention"]["overrides"] = {"agent_analyses": 30}
        with get_mon_connection() as conn:
            analysis = _analysis(conn, 60)
            alert = conn.execute(
                "INSERT INTO inbound_alerts (provider, received_at, alert_type, severity, payload) "
                "VALUES ('generic', ?, 'high_cpu', 'warning', '{}')", (_ago(60),)).lastrowid
            conn.execute(
                "INSERT INTO investigations (inbound_alert_id, started_at, status, analysis_id) "
                "VALUES (?, ?, 'completed', ?)", (alert, _ago(60), analysis))

        retention.run_retention_cleanup(now=NOW)

        with get_mon_connection() as conn:
            assert _ids(conn, "agent_analyses") == {analysis}

    def test_external_script_interface_is_unchanged(self):
        """A production nightly script imports these two names."""
        config_module._config = {"retention": {}}
        assert retention.RETENTION_TABLES["anomaly_events"] == "detected_at"
        assert retention.RETENTION_TABLES["agent_analyses"] == "analyzed_at"
        assert retention._retention_for("anomaly_events", 7) == 90
        assert retention._retention_for("processlist_snapshots", 7) == 7
