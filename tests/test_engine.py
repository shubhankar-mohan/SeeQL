"""Tests for alerting/engine.py.

A fired alert always starts its rule's cooldown and is stored once. When a
real channel (Slack, webhook) fails, the SAME alert is re-sent to that
channel with backoff on later evaluations -- the rule is not re-fired.

History: P1c-6 made the cooldown depend on delivery so a Slack outage would
not swallow the alert. But "not delivered" also covers "no real channel
enabled" (Slack off, the log-only setup), so every firing rule wrote a row
and a log line on every 30 s evaluation, ~3,170 rows a day per rule. The log
channel is still a fallback when the configured channels fail, and still
does not count towards `delivered`.
"""

import sqlite3
from datetime import timedelta
from pathlib import Path

import config as config_module
from config import server_registry as server_registry_module

SCHEMA_SQL_PATH = Path(__file__).parent.parent / "storage" / "schema.sql"


def _seed_lock_cascade(db_path):
    """Seed enough lock_wait_snapshots rows to deterministically fire
    evaluate_lock_cascade (default rule config: min_count=3, min_wait_seconds=10)."""
    conn = sqlite3.connect(str(db_path))
    for _ in range(3):
        conn.execute(
            "INSERT INTO lock_wait_snapshots (snapshot_time, server_id, wait_seconds) "
            "VALUES (strftime('%Y-%m-%dT%H:%M:%f','now'), 'default', 15)"
        )
    conn.commit()
    conn.close()


class _EngineTestBase:
    """Shared setup: real temp monitoring DB, alerting enabled with only
    lock_cascade active (deterministic, cheap to seed), rule channels
    deliberately excluding "log" so `delivered` reflects only the real
    (mocked) channel outcome."""

    def _setup(self, tmp_path, test_config, rule_channels):
        db_path = tmp_path / "engine_test.db"
        self._db = db_path
        test_config["monitoring_db"]["path"] = str(db_path)
        test_config["alerting"] = {
            "enabled": True,
            "default_cooldown_minutes": 15,
            "channels": {
                "slack": {"enabled": True, "webhook_url": "https://hooks.slack.test/webhook"},
                "log": {"enabled": True},
            },
            "rules": {
                "lock_cascade": {
                    "enabled": True,
                    "min_count": 3,
                    "min_wait_seconds": 10,
                    "cooldown_minutes": 15,
                    "channels": rule_channels,
                },
                "threads_running_spike": {"enabled": False},
                "query_regression": {"enabled": False},
                "ddl_change": {"enabled": False},
                "high_cpu": {"enabled": False},
                "high_memory": {"enabled": False},
                "deadlock_detected": {"enabled": False},
                "anomaly_detection": {"enabled": False},
            },
        }
        config_module._config = test_config

        conn = sqlite3.connect(str(db_path))
        conn.executescript(SCHEMA_SQL_PATH.read_text())
        conn.commit()
        conn.close()
        _seed_lock_cascade(db_path)

        from storage.connection import reset_connections
        reset_connections()

        # ServerRegistry is a module-level singleton; force a fresh load
        # from our test config (no `servers:` key -> single "default" server).
        self._prev_registry = server_registry_module._registry
        server_registry_module._registry = None

        import alerting.engine as engine
        engine._cooldowns.clear()
        engine._pending.clear()
        engine._initialized = False
        self.engine = engine

    def _teardown(self):
        server_registry_module._registry = self._prev_registry
        from storage.connection import reset_connections
        reset_connections()


def _history(rule="lock_cascade:default"):
    from storage.connection import get_mon_reader
    with get_mon_reader() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, delivered FROM alert_history WHERE rule_name = ? ORDER BY id", (rule,))]


class TestCooldownOnDeliveryFailure(_EngineTestBase):
    def test_cooldown_and_log_fallback_when_all_channels_fail(self, tmp_path, test_config, monkeypatch):
        # Rule is configured with "slack" only -- deliberately excludes "log"
        # so a failing Slack channel leaves `delivered` False.
        self._setup(tmp_path, test_config, rule_channels=["slack"])
        try:
            monkeypatch.setattr("alerting.channels.SlackChannel.send", lambda self, alert: False)

            log_calls = []
            monkeypatch.setattr(
                "alerting.channels.LogChannel.send",
                lambda self, alert: log_calls.append(alert) or True,
            )

            fired = self.engine.evaluate()
            assert len(fired) == 1
            assert fired[0].delivered is False
            assert "lock_cascade:default" in self.engine._cooldowns
            # Fallback: log channel must still have been invoked even though
            # the rule's configured channels didn't include "log".
            assert len(log_calls) == 1

            # Next cycle: the rule is in cooldown, so it does not fire again
            # (no second row, no second log line). Delivery is retried
            # separately, see TestDeliveryRetry.
            assert self.engine.evaluate() == []
            assert len(_history()) == 1
            assert len(log_calls) == 1
        finally:
            self._teardown()

    def test_alert_row_still_stored_with_delivered_zero(self, tmp_path, test_config, monkeypatch):
        self._setup(tmp_path, test_config, rule_channels=["slack"])
        try:
            monkeypatch.setattr("alerting.channels.SlackChannel.send", lambda self, alert: False)

            self.engine.evaluate()

            from storage.connection import get_mon_reader
            with get_mon_reader() as conn:
                row = conn.execute(
                    "SELECT delivered FROM alert_history WHERE rule_name = ?",
                    ("lock_cascade:default",),
                ).fetchone()
            assert row is not None
            assert row["delivered"] == 0
        finally:
            self._teardown()


class TestShippedSlackLogConfigStillRetries(_EngineTestBase):
    """Regression guard for the CRITICAL review finding: the shipped config
    uses `channels: [slack, log]` for every rule. Because LogChannel.send()
    always returns True and was walked in the same loop as Slack, `delivered`
    became True even when Slack failed and the failure was never retried.
    `delivered` must reflect ONLY real (non-log) channels, and the failed
    Slack delivery must be retried."""

    def test_slack_fails_with_log_configured_still_retries(self, tmp_path, test_config, monkeypatch):
        # EXACTLY the shipped channel list: [slack, log].
        self._setup(tmp_path, test_config, rule_channels=["slack", "log"])
        try:
            slack_calls = []
            monkeypatch.setattr("alerting.channels.SlackChannel.send",
                                lambda self, alert: slack_calls.append(alert) and False)

            fired = self.engine.evaluate()
            assert len(fired) == 1
            # log succeeded, but log must NOT count as delivery.
            assert fired[0].delivered is False
            assert _history() == [{"id": 1, "delivered": 0}]

            # Two minutes on: same alert re-sent to Slack, rule not re-fired.
            later = self.engine._utcnow() + timedelta(minutes=2)
            monkeypatch.setattr(self.engine, "_utcnow", lambda: later)
            assert self.engine.evaluate() == []
            assert len(slack_calls) == 2 and slack_calls[1] is slack_calls[0]
            assert len(_history()) == 1
        finally:
            self._teardown()

    def test_slack_ok_with_log_configured_sets_cooldown(self, tmp_path, test_config, monkeypatch):
        # [slack, log] with Slack healthy: delivered True, cooldown set,
        # next cycle suppressed -- the fix must not break the happy path.
        self._setup(tmp_path, test_config, rule_channels=["slack", "log"])
        try:
            monkeypatch.setattr("alerting.channels.SlackChannel.send", lambda self, alert: True)

            fired = self.engine.evaluate()
            assert len(fired) == 1
            assert fired[0].delivered is True
            assert "lock_cascade:default" in self.engine._cooldowns

            fired2 = self.engine.evaluate()
            assert fired2 == []
        finally:
            self._teardown()


class TestCooldownSetOnDeliverySuccess(_EngineTestBase):
    def test_cooldown_set_and_second_cycle_suppressed(self, tmp_path, test_config, monkeypatch):
        # Slack succeeds this time -- delivered should be True and the
        # cooldown should suppress the very next cycle.
        self._setup(tmp_path, test_config, rule_channels=["slack"])
        try:
            monkeypatch.setattr("alerting.channels.SlackChannel.send", lambda self, alert: True)

            fired = self.engine.evaluate()
            assert len(fired) == 1
            assert fired[0].delivered is True
            assert "lock_cascade:default" in self.engine._cooldowns

            # Cooldown is 15 minutes -- immediate re-evaluation must be suppressed.
            fired2 = self.engine.evaluate()
            assert fired2 == []
        finally:
            self._teardown()


class TestRestartSafeCooldown(_EngineTestBase):
    """P1c-6 across a process restart.

    Live, a failed delivery is retried from an in-memory queue. A restart
    loses that queue, so `_init_cooldowns()` must not seed a cooldown from a
    delivered=0 row (e.g. the process restarted mid-Slack-outage): that would
    swallow the alert for a full cooldown window. The rule may fire again
    instead.
    """

    def test_restart_does_not_reseed_cooldown_from_failed_delivery(
        self, tmp_path, test_config, monkeypatch
    ):
        # Rule configured with "slack" only so a failing Slack channel
        # leaves `delivered` False and stores a delivered=0 alert_history row.
        self._setup(tmp_path, test_config, rule_channels=["slack"])
        try:
            monkeypatch.setattr("alerting.channels.SlackChannel.send", lambda self, alert: False)

            fired = self.engine.evaluate()
            assert len(fired) == 1
            assert fired[0].delivered is False
            # Live, the rule is now in cooldown and the delivery is queued for
            # retry (TestDeliveryRetry). The retry queue is in memory, so what
            # matters here is the NEXT process start.

            # Simulate a restart: a fresh process has an empty in-memory
            # _cooldowns dict and _initialized=False, so the next evaluate()
            # (or a direct call) re-populates it from alert_history.
            self.engine._cooldowns.clear()
            self.engine._initialized = False
            self.engine._init_cooldowns()

            # The only alert_history row for this rule has delivered=0 -- it
            # must NOT seed a cooldown. Otherwise the rule is re-suppressed
            # for the full cooldown window even though nothing was ever
            # actually delivered.
            assert "lock_cascade:default" not in self.engine._cooldowns
        finally:
            self._teardown()

    def test_restart_does_reseed_cooldown_from_delivered_alert(
        self, tmp_path, test_config, monkeypatch
    ):
        """Sanity check the other direction: a genuinely delivered alert
        MUST still survive a restart and keep suppressing -- otherwise the
        fix would just be disabling restart-seeding altogether."""
        self._setup(tmp_path, test_config, rule_channels=["slack"])
        try:
            monkeypatch.setattr("alerting.channels.SlackChannel.send", lambda self, alert: True)

            fired = self.engine.evaluate()
            assert len(fired) == 1
            assert fired[0].delivered is True
            assert "lock_cascade:default" in self.engine._cooldowns

            # Simulate a restart.
            self.engine._cooldowns.clear()
            self.engine._initialized = False
            self.engine._init_cooldowns()

            assert "lock_cascade:default" in self.engine._cooldowns
        finally:
            self._teardown()


class TestLogOnlySetup(_EngineTestBase):
    """Slack disabled (the shipped default): only the log channel exists.
    A rule whose condition persists must write one row and one log line per
    cooldown, not one per evaluation."""

    def test_persisting_condition_is_recorded_once_per_cooldown(self, tmp_path, test_config, monkeypatch):
        self._setup(tmp_path, test_config, rule_channels=["slack", "log"])
        test_config["alerting"]["channels"]["slack"]["enabled"] = False
        try:
            log_calls = []
            monkeypatch.setattr("alerting.channels.LogChannel.send",
                                lambda self, alert: log_calls.append(alert) or True)
            for _ in range(10):  # 5 minutes of fast loops
                self.engine.evaluate()
            assert len(_history()) == 1
            assert len(log_calls) == 1
            assert self.engine._pending == {}  # nothing to retry: no real channel
        finally:
            self._teardown()


class TestDeliveryRetry(_EngineTestBase):
    def _advance(self, monkeypatch, minutes):
        later = self.engine._utcnow() + timedelta(minutes=minutes)
        monkeypatch.setattr(self.engine, "_utcnow", lambda: later)

    def test_retry_waits_for_backoff(self, tmp_path, test_config, monkeypatch):
        self._setup(tmp_path, test_config, rule_channels=["slack"])
        try:
            calls = []
            monkeypatch.setattr("alerting.channels.SlackChannel.send",
                                lambda self, alert: calls.append(alert) and False)
            self.engine.evaluate()
            self.engine.evaluate()  # 30 s later: first retry not due yet
            assert len(calls) == 1
        finally:
            self._teardown()

    def test_successful_retry_marks_the_stored_alert_delivered(self, tmp_path, test_config, monkeypatch):
        self._setup(tmp_path, test_config, rule_channels=["slack"])
        try:
            outcome = [False]
            monkeypatch.setattr("alerting.channels.SlackChannel.send",
                                lambda self, alert: outcome[0])
            self.engine.evaluate()
            assert _history() == [{"id": 1, "delivered": 0}]

            outcome[0] = True
            self._advance(monkeypatch, 2)
            assert self.engine.evaluate() == []
            assert _history() == [{"id": 1, "delivered": 1}]
            assert self.engine._pending == {}
        finally:
            self._teardown()

    def test_retries_back_off_and_stop(self, tmp_path, test_config, monkeypatch):
        self._setup(tmp_path, test_config, rule_channels=["slack"])
        test_config["alerting"]["rules"]["lock_cascade"]["cooldown_minutes"] = 600
        try:
            calls = []
            monkeypatch.setattr("alerting.channels.SlackChannel.send",
                                lambda self, alert: calls.append(alert) and False)
            self.engine.evaluate()
            for _ in range(120):  # two hours, one evaluation a minute
                self._advance(monkeypatch, 1)
                self.engine.evaluate()
            retries = len(calls) - 1
            assert retries == len(self.engine._RETRY_BACKOFF_MINUTES)
            assert self.engine._pending == {}
            assert len(_history()) == 1
        finally:
            self._teardown()

    def test_refire_after_cooldown_replaces_the_pending_retry(self, tmp_path, test_config, monkeypatch):
        self._setup(tmp_path, test_config, rule_channels=["slack"])
        try:
            monkeypatch.setattr("alerting.channels.SlackChannel.send", lambda self, alert: False)
            self.engine.evaluate()
            first = self.engine._pending["lock_cascade:default"].alert
            _seed_lock_cascade(self._db)  # condition still active later on
            self._advance(monkeypatch, 16)  # past the 15 min cooldown
            fired = self.engine.evaluate()
            assert len(fired) == 1
            assert self.engine._pending["lock_cascade:default"].alert is fired[0] is not first
        finally:
            self._teardown()

    def test_concurrent_evaluation_does_not_resend(self, tmp_path, test_config, monkeypatch):
        """The fast and medium jobs can evaluate at the same moment; only one
        of them may work through the retries."""
        self._setup(tmp_path, test_config, rule_channels=["slack"])
        try:
            calls = []
            monkeypatch.setattr("alerting.channels.SlackChannel.send",
                                lambda self, alert: calls.append(alert) and False)
            self.engine.evaluate()
            self._advance(monkeypatch, 2)
            with self.engine._retry_lock:  # the other job is mid-retry
                self.engine.evaluate()
            assert len(calls) == 1
            self.engine.evaluate()
            assert len(calls) == 2
        finally:
            self._teardown()


class TestRulesRunOnTheirLoop(_EngineTestBase):
    """evaluate(loop_name) ignored loop_name, so every rule ran after every
    30 s fast loop as well as every medium loop -- including
    anomaly_detection, a full baseline pass per call. A rule now runs on the
    loop that collects its data: lock_cascade (lock waits) on the fast loop,
    the rest on the medium loop."""

    def test_fast_runs_lock_rules_and_medium_runs_the_rest(self, tmp_path, test_config, monkeypatch):
        self._setup(tmp_path, test_config, rule_channels=["log"])
        test_config["alerting"]["rules"]["high_cpu"] = {
            "enabled": True, "threshold": 0.85, "cooldown_minutes": 15, "channels": ["log"]}
        conn = sqlite3.connect(str(self._db))
        conn.execute(
            "INSERT INTO gcp_metric_snapshots (snapshot_time, server_id, metric_name, metric_type, value) "
            "VALUES (strftime('%Y-%m-%dT%H:%M:%f','now'), 'default', 'cpu_utilization', 'gauge', 0.95)")
        conn.commit()
        conn.close()
        try:
            assert [a.rule_name for a in self.engine.evaluate("fast")] == ["lock_cascade:default"]
            assert [a.rule_name for a in self.engine.evaluate("medium")] == ["high_cpu:default"]
        finally:
            self._teardown()

    def test_every_rule_has_a_loop(self):
        from alerting.rules import RULE_EVALUATORS, RULE_LOOPS
        assert set(RULE_LOOPS) == set(RULE_EVALUATORS)
        assert set(RULE_LOOPS.values()) <= {"fast", "medium"}
        assert RULE_LOOPS["anomaly_detection"] == "medium"
