"""Phase 3 and investigation lifecycle: interval, time cap, load guard, abort
and cleanup, driven through the scheduler hook.

test_phase3.py calls phase3_sample() once per case and looks at the row. Here
each tick's reschedule is captured from the scheduler (a recorder standing in
for APScheduler's add_job) so the chain of ticks is followed to its end, and
an abort is issued mid-flight the way the MCP abort tool does it
(writer.abort_investigation). Production MySQL is mocked at
get_prod_connection.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

import config as config_module
import scheduler.runner as runner
from alerting import investigator, phase3
from storage import writer
from storage.connection import get_mon_connection, get_mon_reader, reset_connections

SID = "srv1"
INTERVAL = 20
PAUSE = 60
MAX_DURATION = 480


class _Scheduler:
    """Records add_job calls; never runs anything."""

    def __init__(self):
        self.jobs = []

    def add_job(self, func, trigger=None, args=None, id=None, **kw):
        self.jobs.append(SimpleNamespace(func=func, run_date=trigger.run_date, args=args, id=id))


@pytest.fixture
def env(mon_db, monkeypatch):
    _, db_path = mon_db
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "investigator": {
            "phase3_sampling_interval_seconds": INTERVAL,
            "phase3_max_duration_seconds": MAX_DURATION,
            "query_budget_per_minute": 20,
            "load_guard_threads_running_threshold": 40,
            "load_guard_pause_seconds": PAUSE,
            "confidence_completion_threshold": 0.8,
        },
        "alerting": {"enabled": False},
    }
    reset_connections()
    sched = _Scheduler()
    monkeypatch.setattr(runner, "_scheduler_instance", sched)

    executed = []
    cursor = mock.MagicMock()
    cursor.execute.side_effect = lambda sql, params=(): executed.append(sql)
    cursor.fetchall.return_value = [{"lock_count": 5, "max_wait_seconds": 30}]
    conn = mock.MagicMock()
    conn.cursor.return_value = cursor
    prod = mock.patch("alerting.phase3.get_prod_connection", autospec=True)
    get_prod = prod.start()
    get_prod.return_value.__enter__.return_value = conn
    yield SimpleNamespace(sched=sched, executed=executed, cursor=cursor)
    prod.stop()
    reset_connections()


def _now():
    return datetime.now(timezone.utc)


def _seed(status="phase3", started_ago=timedelta(minutes=1), alert_type="lock_cascade"):
    started = (_now() - started_ago).isoformat()
    alert_id = writer.write_inbound_alert({
        "provider": "generic", "received_at": started, "server_id": SID,
        "external_id": f"ext-{status}-{started}", "alert_type": alert_type,
        "severity": "critical", "summary": "lock storm", "payload": "{}",
        "signature_verified": 1,
    })
    return writer.write_investigation({"inbound_alert_id": alert_id, "server_id": SID,
                                       "started_at": started, "status": status})


def _inv(inv_id):
    with get_mon_reader() as conn:
        return dict(conn.execute("SELECT * FROM investigations WHERE id = ?", (inv_id,)).fetchone())


def _threads_running(value, ago=timedelta(seconds=5)):
    with get_mon_connection() as conn:
        conn.execute("INSERT INTO global_status_snapshots (server_id, snapshot_time, variable_name,"
                     " raw_value) VALUES (?, ?, 'Threads_running', ?)",
                     (SID, (_now() - ago).isoformat(), value))


def _live_queries(executed):
    return [s for s in executed if not s.startswith("SET SESSION")]


def _assert_next_tick(env, inv_id, delay):
    assert len(env.sched.jobs) == 1, env.sched.jobs
    job = env.sched.jobs.pop()
    assert job.func is phase3.phase3_sample and job.args == [inv_id]
    assert job.id == f"investigation:{inv_id}:phase3"
    assert abs((job.run_date - _now()).total_seconds() - delay) < 5


class TestSampling:
    def test_a_tick_samples_and_schedules_the_next_one_interval_later(self, env):
        inv_id = _seed()
        assert phase3.phase3_sample(inv_id)["status"] == "sampled"
        _assert_next_tick(env, inv_id, INTERVAL)
        assert len(_live_queries(env.executed)) == 2  # processlist + lock waits
        inv = _inv(inv_id)
        assert inv["status"] == "phase3" and inv["query_count_total"] == 2

    def test_the_time_cap_ends_the_chain(self, env):
        inv_id = _seed(started_ago=timedelta(seconds=MAX_DURATION + 1))
        assert phase3.phase3_sample(inv_id)["reason"] == "max_duration"
        assert env.sched.jobs == [] and env.executed == []
        inv = _inv(inv_id)
        assert inv["status"] == "completed" and inv["ended_at"]


class TestLoadGuard:
    def test_pauses_without_querying_mysql_then_resumes(self, env):
        inv_id = _seed()
        _threads_running(90)
        assert phase3.phase3_sample(inv_id)["status"] == "load_guard_paused"
        _assert_next_tick(env, inv_id, PAUSE)
        assert env.executed == []
        assert _inv(inv_id)["status"] == "load_guard_paused"

        _threads_running(10, ago=timedelta(seconds=1))
        assert phase3.phase3_sample(inv_id)["status"] == "sampled"
        _assert_next_tick(env, inv_id, INTERVAL)
        assert _inv(inv_id)["status"] == "phase3"

    def test_a_pause_does_not_outlive_the_time_cap(self, env):
        inv_id = _seed(status="load_guard_paused",
                       started_ago=timedelta(seconds=MAX_DURATION + 1))
        _threads_running(90)
        assert phase3.phase3_sample(inv_id)["reason"] == "max_duration"
        assert env.sched.jobs == []
        assert _inv(inv_id)["status"] == "completed"


class TestAbort:
    def test_abort_between_ticks_stops_the_chain(self, env):
        inv_id = _seed()
        assert writer.abort_investigation(inv_id, "mcp_abort") == 1
        assert phase3.phase3_sample(inv_id)["status"] == "aborted"
        assert env.sched.jobs == [] and env.executed == []

    def test_abort_during_a_tick_is_not_undone(self, env):
        """The operator aborts while the tick is querying MySQL. The tick
        used to finish by writing status='phase3' over 'aborted' and
        scheduling the next tick, so sampling went on."""
        inv_id = _seed()

        def abort_on_lock_query(sql, params=()):
            env.executed.append(sql)
            if "data_lock_waits" in sql:
                writer.abort_investigation(inv_id, "mcp_abort")

        env.cursor.execute.side_effect = abort_on_lock_query
        phase3.phase3_sample(inv_id)
        inv = _inv(inv_id)
        assert (inv["status"], inv["abort_reason"]) == ("aborted", "mcp_abort")
        assert env.sched.jobs == []

    def test_abort_during_a_paused_tick_is_not_undone(self, env):
        inv_id = _seed()
        _threads_running(90)
        with mock.patch.object(phase3, "threads_running_from_snapshot", autospec=True,
                               side_effect=lambda sid: writer.abort_investigation(
                                   inv_id, "mcp_abort") and 90):
            phase3.phase3_sample(inv_id)
        assert _inv(inv_id)["status"] == "aborted"
        assert env.sched.jobs == []

    def test_abort_during_phase2_is_not_undone(self, env):
        """Phase 2 (the LLM) is the long phase, so the likely moment for an
        abort. run_investigation used to write status='phase3' over it and
        schedule sampling anyway."""
        inv_id = _seed(status="queued")

        def abort_then_no_backend(_config):
            writer.abort_investigation(inv_id, "mcp_abort")
            return None

        with mock.patch("alerting.investigator._should_proceed", autospec=True,
                        return_value=True), \
                mock.patch("agent.llm_agent._detect_backend", autospec=True,
                           side_effect=abort_then_no_backend):
            investigator.run_investigation(inv_id)
        inv = _inv(inv_id)
        assert (inv["status"], inv["abort_reason"]) == ("aborted", "mcp_abort")
        assert env.sched.jobs == []


class TestNoScheduler:
    def test_phase3_is_skipped_and_the_investigation_completes(self, env, monkeypatch):
        """API-only mode, the MCP sidecar, the CLI: no scheduler in the
        process, so Phase 3 cannot run. The investigation used to be left in
        'phase3' for good, holding one of its server's concurrency slots."""
        monkeypatch.setattr(runner, "_scheduler_instance", None)
        inv_id = _seed(status="queued")
        with mock.patch("agent.llm_agent._detect_backend", autospec=True, return_value=None):
            out = investigator.run_investigation(inv_id)
        assert out["status"] == "completed"
        inv = _inv(inv_id)
        assert inv["status"] == "completed" and inv["ended_at"]
        assert inv["root_cause_summary"]
        with get_mon_reader() as conn:
            notes = [json.loads(r["content"]).get("note") for r in conn.execute(
                "SELECT content FROM investigation_findings WHERE investigation_id = ?"
                " AND phase = 3", (inv_id,))]
        assert notes == ["phase3_skipped: no scheduler in this process"]


class TestRestart:
    def test_startup_sweep_closes_phase3_rows_of_any_age(self, env):
        """Phase 3 ticks live in the scheduler's in-memory job store, so after
        a restart no tick will ever come for an investigation that was
        sampling. The startup sweep only closed rows older than 10 minutes;
        a younger one stayed in 'phase3' (holding a concurrency slot) until
        the next restart."""
        sampling = _seed(status="phase3", started_ago=timedelta(minutes=2))
        paused = _seed(status="load_guard_paused", started_ago=timedelta(minutes=2))
        triage = _seed(status="phase1", started_ago=timedelta(minutes=2))
        phase3.sweep_stale_investigations(max_age_minutes=10)
        assert _inv(sampling)["status"] == "aborted"
        assert _inv(paused)["status"] == "aborted"
        # Phase 1/2 may be running on a thread in another process (API-only,
        # MCP sidecar); those keep the age rule.
        assert _inv(triage)["status"] == "phase1"
