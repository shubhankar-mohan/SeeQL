"""Incident LLM analyses and incident Slack posts must be bounded.

Each NEW incident window triggers one LLM "incident" analysis (in the medium
loop) and one Slack post. Two ways that ran away:

  - a condition outlasting incident_max_duration_minutes is split into a new
    window every 2 h: a 3-day condition gave 35 analyses and 35 posts;
  - a metric that flaps (anomalous one cycle in four) opens a new window
    each time it returns: 72 analyses and 72 posts a day.

A window that opens within the continuation period (max of the gap and the
resolve quiet period) after a window on the same server with an overlapping
metric is a continuation: no analysis, no post. On top of that, incident
analyses are capped per server by agent.incident_analysis_cooldown_minutes.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

import config as config_module
from alerting.anomaly import AnomalyResult
from alerting.anomaly_store import persist
from alerting.incidents import update_windows
from storage.connection import reset_connections

SCHEMA_SQL_PATH = Path(__file__).parent.parent / "storage" / "schema.sql"
SID = "default"


@pytest.fixture
def caps_db(tmp_path):
    db_path = tmp_path / "incident_caps.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA_SQL_PATH.read_text())
    conn.commit()
    conn.close()
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "alerting": {
            "enabled": True,  # incident posts follow the master switch
            "incident_gap_minutes": 15,
            "incident_max_duration_minutes": 120,
            "incident_resolve_quiet_minutes": 30,
            "channels": {"slack": {"enabled": True,
                                   "webhook_url": "https://hooks.slack.test/x"}},
        },
        "agent": {"enabled": True},
        "gcp": {},
    }
    reset_connections()
    yield db_path
    reset_connections()


@pytest.fixture
def llm():
    """run_analysis replaced at the LLM boundary; records each call."""
    with mock.patch("agent.llm_agent.run_analysis", autospec=True, return_value=None) as m:
        yield m


@pytest.fixture(autouse=True)
def slack():
    """Slack replaced at the network boundary in every test here."""
    with mock.patch("alerting.channels.SlackChannel.send", autospec=True, return_value=True) as m:
        yield m


def _result(minutes_ago, metric="threads_running", severity="critical", server_id=SID):
    ts = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return AnomalyResult(metric=metric, current=90.0, baseline_mean=15.0, baseline_stddev=4.0,
                         z_score=18.7, pct_change=500.0, direction="high", severity=severity,
                         server_id=server_id, detected_at=ts.isoformat())


def _windows(db_path):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM incident_windows ORDER BY id")]
    finally:
        conn.close()


def _insert_analysis(db_path, minutes_ago, server_id=SID, analysis_type="incident"):
    conn = sqlite3.connect(str(db_path))
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).replace(tzinfo=None)
    aid = conn.execute(
        "INSERT INTO agent_analyses (analyzed_at, server_id, analysis_type, severity) "
        "VALUES (?, ?, ?, 'warning')", (ts.isoformat(), server_id, analysis_type)).lastrowid
    conn.commit()
    conn.close()
    return aid


def _run_cycles(event_minutes_ago, metric="threads_running"):
    """One anomaly event per medium cycle, through the real windowing and the
    real scheduler trigger. Returns every id update_windows reported new."""
    from scheduler import runner
    reported = []
    for m in event_minutes_ago:
        persist([_result(m, metric)])
        new = update_windows(SID)
        if new:
            runner._trigger_incident_analyses(SID, new)
            reported += new
    return reported


# ---------------------------------------------------------------------------
# The reviewer's scenarios, replayed cycle by cycle (cooldown off, so only the
# continuation rule is at work)
# ---------------------------------------------------------------------------
class TestLongAndFlappingConditions:
    def test_condition_outlasting_max_duration_gets_one_analysis_and_one_post(
            self, caps_db, llm, slack):
        config_module._config["agent"]["incident_analysis_cooldown_minutes"] = 0
        # 6 hours, one event every 5 minutes, ending now.
        reported = _run_cycles(range(360, 0, -5))
        assert len(_windows(caps_db)) >= 3, "max-duration split must still close windows"
        assert len(reported) == 1
        assert llm.call_count == 1
        assert slack.call_count == 1

    def test_metric_flapping_every_20_minutes_gets_one_analysis_a_day(self, caps_db, llm, slack):
        config_module._config["agent"]["incident_analysis_cooldown_minutes"] = 0
        _run_cycles(range(24 * 60, 0, -20))
        assert len(_windows(caps_db)) == 72
        assert llm.call_count == 1
        assert slack.call_count == 1

    def test_separate_incidents_are_still_analyzed(self, caps_db, llm, slack):
        """Control: returns 50 minutes apart are past the quiet period, so
        each is a new incident (the cooldown, not continuation, caps these)."""
        config_module._config["agent"]["incident_analysis_cooldown_minutes"] = 0
        _run_cycles(range(400, 0, -50))
        assert llm.call_count == 8
        assert slack.call_count == 8


# ---------------------------------------------------------------------------
# Continuation rule
# ---------------------------------------------------------------------------
class TestContinuation:
    def test_return_within_quiet_period_with_same_metric_is_a_continuation(self, caps_db, slack):
        persist([_result(25, "threads_running")])
        assert len(update_windows(SID)) == 1
        persist([_result(5, "threads_running")])  # 20 min later: beyond the gap
        assert update_windows(SID) == []
        assert len(_windows(caps_db)) == 2
        assert slack.call_count == 1

    def test_different_metric_is_a_new_incident(self, caps_db, slack):
        persist([_result(25, "threads_running")])
        update_windows(SID)
        persist([_result(5, "qps")])
        assert len(update_windows(SID)) == 1
        assert slack.call_count == 2

    def test_overlap_is_judged_on_the_whole_new_window(self, caps_db):
        """One cycle writes several events with the same timestamp; the window
        they form overlaps its predecessor even if the first one did not."""
        persist([_result(25, "threads_running")])
        update_windows(SID)
        persist([_result(5, "qps"), _result(5, "threads_running")])
        assert update_windows(SID) == []

    def test_return_after_quiet_period_is_a_new_incident(self, caps_db):
        persist([_result(45, "threads_running")])
        update_windows(SID)
        persist([_result(5, "threads_running")])  # 40 min later
        assert len(update_windows(SID)) == 1

    def test_other_server_is_not_a_predecessor(self, caps_db):
        persist([_result(25, "threads_running", server_id="other")])
        update_windows("other")
        persist([_result(5, "threads_running")])
        assert len(update_windows(SID)) == 1

    def test_continuation_inherits_the_predecessors_analysis(self, caps_db):
        from alerting.incidents import set_incident_analysis
        persist([_result(25, "threads_running")])
        first = update_windows(SID)[0]
        aid = _insert_analysis(caps_db, 20)
        assert set_incident_analysis(first, aid)
        persist([_result(5, "threads_running")])
        update_windows(SID)
        second = _windows(caps_db)[-1]
        assert second["id"] != first
        assert second["analysis_id"] == aid
        assert second["status"] == "analyzed"
        assert json.loads(second["involved_metrics"]) == ["threads_running"]


# ---------------------------------------------------------------------------
# Per-server cooldown on incident analyses
# ---------------------------------------------------------------------------
def _incident(db_path, server_id=SID):
    conn = sqlite3.connect(str(db_path))
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    iid = conn.execute(
        "INSERT INTO incident_windows (server_id, start_time, end_time, severity, "
        "involved_metrics, status) VALUES (?, ?, ?, 'critical', '[\"qps\"]', 'detected')",
        (server_id, now, now)).lastrowid
    conn.commit()
    conn.close()
    return iid


class TestIncidentAnalysisCooldown:
    def _trigger(self, server_id, ids):
        from scheduler import runner
        runner._trigger_incident_analyses(server_id, ids)

    def test_recent_incident_analysis_blocks_the_next(self, caps_db, llm):
        _insert_analysis(caps_db, 20)
        self._trigger(SID, [_incident(caps_db)])
        llm.assert_not_called()

    def test_analysis_older_than_cooldown_does_not_block(self, caps_db, llm):
        _insert_analysis(caps_db, 61)
        iid = _incident(caps_db)
        self._trigger(SID, [iid])
        assert llm.call_count == 1
        assert llm.call_args.kwargs["incident_id"] == iid

    def test_default_cooldown_is_sixty_minutes(self, caps_db, llm):
        _insert_analysis(caps_db, 59)
        self._trigger(SID, [_incident(caps_db)])
        llm.assert_not_called()

    def test_cooldown_is_configurable(self, caps_db, llm):
        config_module._config["agent"]["incident_analysis_cooldown_minutes"] = 15
        _insert_analysis(caps_db, 20)
        self._trigger(SID, [_incident(caps_db)])
        assert llm.call_count == 1

    def test_routine_analysis_does_not_count(self, caps_db, llm):
        _insert_analysis(caps_db, 5, analysis_type="routine")
        self._trigger(SID, [_incident(caps_db)])
        assert llm.call_count == 1

    def test_cooldown_is_per_server(self, caps_db, llm):
        _insert_analysis(caps_db, 5, server_id="other")
        self._trigger(SID, [_incident(caps_db)])
        assert llm.call_count == 1

    def test_several_new_incidents_get_one_analysis_for_the_newest(self, caps_db, llm):
        ids = [_incident(caps_db) for _ in range(3)]
        self._trigger(SID, ids)
        assert llm.call_count == 1
        assert llm.call_args.kwargs["incident_id"] == ids[-1]

    def test_zero_disables_the_cooldown(self, caps_db, llm):
        config_module._config["agent"]["incident_analysis_cooldown_minutes"] = 0
        _insert_analysis(caps_db, 1)
        ids = [_incident(caps_db) for _ in range(3)]
        self._trigger(SID, ids)
        assert [c.kwargs["incident_id"] for c in llm.call_args_list] == ids
