"""`seeql run --once` runs retention, at most once a day.

Cron-driven deployments only ever run `--once`, and retention used to run
only from the scheduler, so their monitoring DB was never cleaned up. Now
--once runs retention when the last successful run (kept in the monitoring
DB, so it survives between invocations) is more than 24 h old.

The monitored server is a closed port: the collectors fail fast, retention
works on the real SQLite file.
"""

import socket
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import config as config_module
import config.server_registry as server_registry
import main
from collectors import base
from storage import retention
from storage.connection import reset_connections
from storage.state import get_state, set_state


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def once_env(mon_db, monkeypatch):
    _, db_path = mon_db
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "excluded_schemas": ["mysql", "sys"],
        "limits": {"processlist_query_max_len": 500, "top_digests": 10},
        "retention": {"days": 90},
        "gcp": {"project_id": ""},
        "servers": {"srv": {"host": "127.0.0.1", "port": _closed_port(), "user": "u",
                            "password": "p", "pool_size": 1}},
    }
    server_registry._registry = None
    reset_connections()
    monkeypatch.setattr(base, "RETRY_BACKOFF_SEC", 0.01)
    yield db_path
    server_registry._registry = None
    reset_connections()


def _old_rows(db_path) -> int:
    with sqlite3.connect(db_path) as c:
        return c.execute(
            "SELECT COUNT(*) FROM global_status_snapshots WHERE snapshot_time < ?",
            ((_utcnow() - timedelta(days=90)).isoformat(),)).fetchone()[0]


def _add_old_row(db_path):
    with sqlite3.connect(db_path) as c:
        c.execute(
            "INSERT INTO global_status_snapshots (snapshot_time, server_id, variable_name, "
            "raw_value) VALUES (?, 'srv', 'Questions', 1)",
            ((_utcnow() - timedelta(days=200)).isoformat(),))


def test_once_runs_retention_on_a_fresh_db(once_env, capsys):
    _add_old_row(once_env)
    main.cmd_once()
    assert _old_rows(once_env) == 0
    assert get_state(retention.LAST_SUCCESS_KEY) is not None
    assert "Retention" in capsys.readouterr().out


def test_once_skips_retention_run_less_than_a_day_ago(once_env):
    set_state(retention.LAST_SUCCESS_KEY,
              (_utcnow() - timedelta(hours=23)).isoformat())
    _add_old_row(once_env)
    main.cmd_once()
    assert _old_rows(once_env) == 1


def test_once_runs_retention_again_after_a_day(once_env):
    set_state(retention.LAST_SUCCESS_KEY,
              (_utcnow() - timedelta(hours=25)).isoformat())
    _add_old_row(once_env)
    main.cmd_once()
    assert _old_rows(once_env) == 0
    last = datetime.fromisoformat(get_state(retention.LAST_SUCCESS_KEY))
    assert _utcnow() - last < timedelta(minutes=5)


def test_a_failed_run_is_not_recorded(once_env, monkeypatch):
    def failing(*args, **kwargs):
        return {"global_status_snapshots": -1}

    monkeypatch.setattr(retention, "_delete_older_than", failing)
    retention.run_retention_cleanup()
    assert get_state(retention.LAST_SUCCESS_KEY) is None


def test_the_scheduled_run_records_its_success_too(once_env):
    retention.run_retention_cleanup()
    assert get_state(retention.LAST_SUCCESS_KEY) is not None
