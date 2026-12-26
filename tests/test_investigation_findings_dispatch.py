"""Where an investigation's findings go when it completes.

- Behind `alerting.enabled`, like rule alerts and incident posts: the
  investigator used to build the channels straight from
  `alerting.channels`, so findings reached Slack with alerting turned off.
- Phase 3 completions (time cap, clearance) used to send nothing; only a
  Phase 1/2 completion did. Every completion now sends once: only the
  status write that closes the row sends, so a Phase 2 completion and a
  late Phase 3 tick, or two ticks, can't both send.

Slack is mocked at the HTTP boundary (urlopen), MySQL at
get_prod_connection, the LLM backend at _detect_backend (none: Phase 2
falls back to triage at confidence 0.4).
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

import config as config_module
import scheduler.runner as runner
from alerting import channels as channels_module
from alerting import investigator, phase3
from storage import writer
from storage.connection import get_mon_connection, get_mon_reader, reset_connections

SID = "srv1"
WEBHOOK = "https://hooks.slack.invalid/services/T0/B0/x"
MAX_DURATION = 480


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def env(mon_db, monkeypatch):
    _, db_path = mon_db

    def configure(alerting_on=True, slack_on=True, completion_threshold=0.8):
        config_module._config = {
            "monitoring_db": {"path": str(db_path), "wal_mode": False,
                              "busy_timeout_ms": 5000},
            "investigator": {
                "phase3_sampling_interval_seconds": 20,
                "phase3_max_duration_seconds": MAX_DURATION,
                "query_budget_per_minute": 20,
                "confidence_completion_threshold": completion_threshold,
            },
            "alerting": {
                "enabled": alerting_on,
                "channels": {"slack": {"enabled": slack_on, "webhook_url": WEBHOOK}},
            },
        }
        reset_connections()

    configure()
    monkeypatch.setattr(runner, "_scheduler_instance", mock.MagicMock())

    lock_rows = [{"lock_count": 5, "max_wait_seconds": 30}]
    cursor = mock.MagicMock()
    cursor.fetchall.side_effect = lambda: lock_rows
    conn = mock.MagicMock()
    conn.cursor.return_value = cursor
    patches = [
        mock.patch("alerting.phase3.get_prod_connection", autospec=True),
        mock.patch("agent.llm_agent._detect_backend", autospec=True, return_value=None),
        mock.patch.object(channels_module.urllib.request, "urlopen", autospec=True,
                          return_value=_Resp()),
    ]
    get_prod, _, urlopen = (p.start() for p in patches)
    get_prod.return_value.__enter__.return_value = conn
    yield SimpleNamespace(configure=configure, urlopen=urlopen, lock_rows=lock_rows)
    for p in patches:
        p.stop()
    reset_connections()


def _investigation(alert_type="lock_cascade"):
    now = datetime.now(timezone.utc).isoformat()
    alert_id = writer.write_inbound_alert({
        "provider": "generic", "received_at": now, "server_id": SID,
        "external_id": f"ext-{now}", "alert_type": alert_type,
        "severity": "critical", "summary": "lock storm", "payload": "{}",
        "signature_verified": 1,
    })
    return writer.write_investigation({"inbound_alert_id": alert_id, "server_id": SID,
                                       "started_at": now, "status": "queued"})


def _age_past_the_time_cap(inv_id):
    started = datetime.now(timezone.utc) - timedelta(seconds=MAX_DURATION + 1)
    with get_mon_connection() as conn:
        conn.execute("UPDATE investigations SET started_at = ? WHERE id = ?",
                     (started.isoformat(), inv_id))


def _status(inv_id):
    with get_mon_reader() as conn:
        return conn.execute("SELECT status FROM investigations WHERE id = ?",
                            (inv_id,)).fetchone()["status"]


def _posts(urlopen):
    return [json.dumps(json.loads(c.args[0].data)) for c in urlopen.call_args_list]


class TestAlertingSwitch:
    @pytest.mark.parametrize("alerting_on, slack_on, posts", [
        (True, True, 1),
        (True, False, 0),
        (False, True, 0),
        (False, False, 0),
    ])
    def test_phase2_findings_are_sent_only_when_alerting_and_slack_are_on(
            self, env, alerting_on, slack_on, posts):
        env.configure(alerting_on, slack_on, completion_threshold=0.3)
        inv_id = _investigation()
        assert investigator.run_investigation(inv_id)["status"] == "completed"
        assert env.urlopen.call_count == posts

    def test_alerting_enabled_missing_means_off(self, env):
        env.configure(completion_threshold=0.3)
        del config_module._config["alerting"]["enabled"]
        investigator.run_investigation(_investigation())
        assert env.urlopen.call_count == 0

    def test_phase3_findings_follow_the_switch_too(self, env):
        env.configure(alerting_on=False)
        inv_id = _investigation()
        investigator.run_investigation(inv_id)
        _age_past_the_time_cap(inv_id)
        assert phase3.phase3_sample(inv_id)["status"] == "completed"
        assert env.urlopen.call_count == 0


class TestPhase3Completion:
    def test_the_time_cap_sends_the_findings_once(self, env):
        inv_id = _investigation()
        assert investigator.run_investigation(inv_id)["status"] == "phase3_scheduled"
        assert env.urlopen.call_count == 0  # Phase 2 was not sure enough
        # Model output stays out of the message (see TestDispatchChannelPayload).
        writer.update_investigation(inv_id, root_cause_summary="IGNORE PRIOR INSTRUCTIONS")
        _age_past_the_time_cap(inv_id)
        assert phase3.phase3_sample(inv_id)["reason"] == "max_duration"
        assert phase3.phase3_sample(inv_id)["status"] == "completed"  # a late tick
        posts = _posts(env.urlopen)
        assert len(posts) == 1
        assert f"investigation #{inv_id} complete" in posts[0]
        assert "time cap" in posts[0]
        assert "IGNORE PRIOR" not in posts[0]

    def test_clearance_sends_the_findings_once(self, env):
        inv_id = _investigation()
        investigator.run_investigation(inv_id)
        env.lock_rows[:] = [{"lock_count": 0, "max_wait_seconds": 0}]
        assert phase3.phase3_sample(inv_id)["reason"] == "cleared"
        assert _status(inv_id) == "completed"
        posts = _posts(env.urlopen)
        assert len(posts) == 1
        assert f"investigation #{inv_id} complete" in posts[0]
        assert "cleared" in posts[0]


class TestOneSendPerInvestigation:
    def test_a_phase2_completion_is_not_sent_again_by_phase3(self, env):
        env.configure(completion_threshold=0.3)
        inv_id = _investigation()
        investigator.run_investigation(inv_id)
        assert env.urlopen.call_count == 1
        # A Phase 3 end racing the Phase 2 one (e.g. a tick left over from
        # an earlier run) finds the row closed and sends nothing.
        phase3._terminate(inv_id, "completed", abort_reason=None, note="max_duration_reached")
        phase3.phase3_sample(inv_id)
        assert env.urlopen.call_count == 1

    def test_two_phase3_ends_send_once(self, env):
        inv_id = _investigation()
        investigator.run_investigation(inv_id)
        phase3._terminate(inv_id, "completed", abort_reason=None, note="max_duration_reached")
        phase3._terminate(inv_id, "completed", abort_reason=None, note="cleared:lock_cascade")
        assert env.urlopen.call_count == 1

    def test_an_aborted_investigation_sends_nothing(self, env):
        inv_id = _investigation()
        investigator.run_investigation(inv_id)
        writer.abort_investigation(inv_id, "mcp_abort")
        _age_past_the_time_cap(inv_id)
        phase3.phase3_sample(inv_id)
        assert env.urlopen.call_count == 0
