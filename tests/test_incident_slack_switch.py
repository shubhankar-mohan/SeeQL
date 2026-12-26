"""A new incident posts to Slack only when alerting is on.

`alerting.enabled` is the master switch: with it off, the alert rules never
run. The incident notifier checked only `alerting.channels.slack.enabled`, so
an operator who turned alerting off still got a Slack post for every new
incident. Slack is mocked at the HTTP boundary (urlopen).
"""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

import config as config_module
from alerting import channels as channels_module
from storage.connection import reset_connections

SCHEMA_SQL_PATH = Path(__file__).parent.parent / "storage" / "schema.sql"
WEBHOOK = "https://hooks.slack.invalid/services/T0/B0/x"


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "incident_slack.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA_SQL_PATH.read_text())
    conn.close()
    yield path
    reset_connections()


def _configure(db_path, alerting_on, slack_on):
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "alerting": {
            "enabled": alerting_on,
            "channels": {"slack": {"enabled": slack_on, "webhook_url": WEBHOOK}},
        },
    }
    reset_connections()


def _new_incident(db_path):
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO anomaly_events (detected_at, server_id, metric_name, current_value,"
        " baseline_mean, baseline_stddev, z_score, direction, severity)"
        " VALUES (?, 'default', 'qps', 900, 100, 10, 80, 'high', 'critical')",
        (datetime.now(timezone.utc).isoformat(),))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("alerting_on, slack_on, posts", [
    (True, True, 1),
    (True, False, 0),
    (False, True, 0),
    (False, False, 0),
])
def test_incident_posts_to_slack_only_when_alerting_and_slack_are_on(
        db, alerting_on, slack_on, posts):
    from alerting.incidents import update_windows
    _configure(db, alerting_on, slack_on)
    _new_incident(db)
    with mock.patch.object(channels_module.urllib.request, "urlopen", autospec=True,
                           return_value=_Resp()) as urlopen:
        new_ids = update_windows("default")
    assert len(new_ids) == 1, "the incident is recorded whatever the switches say"
    assert urlopen.call_count == posts
    if posts:
        req = urlopen.call_args.args[0]
        assert req.full_url == WEBHOOK
        assert "incident_detected:default" in json.dumps(json.loads(req.data))


def test_alerting_enabled_missing_means_off(db):
    """settings.yaml ships `alerting.enabled: false`; an override file that
    leaves the key out must not turn incident posts on."""
    from alerting.incidents import update_windows
    _configure(db, alerting_on=True, slack_on=True)
    del config_module._config["alerting"]["enabled"]
    _new_incident(db)
    with mock.patch.object(channels_module.urllib.request, "urlopen", autospec=True,
                           return_value=_Resp()) as urlopen:
        update_windows("default")
    assert urlopen.call_count == 0
