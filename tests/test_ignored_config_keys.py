"""Config keys that nothing reads are gone from settings.yaml, and a config
that still sets one gets a warning.

`investigator.queue_depth`, `phase1_timeout_seconds`,
`phase2_timeout_seconds` and `load_guard_cpu_threshold`, and
`webhooks.callback_enabled`, were shipped in settings.yaml but never read:
there is no queue (an alert over the per-server cap gets 429), Phase 1 is a
few SQLite reads, Phase 2 is bounded by its tool budget and round cap, the
load guard reads Threads_running only, and nothing posts back to a
callback URL. Setting them changed nothing, silently.
"""

import logging
from pathlib import Path

import pytest
import yaml

import config as config_module
from alerting import investigator

SETTINGS = Path(__file__).parent.parent / "config" / "settings.yaml"
IGNORED = [
    ("investigator", "queue_depth"),
    ("investigator", "phase1_timeout_seconds"),
    ("investigator", "phase2_timeout_seconds"),
    ("investigator", "load_guard_cpu_threshold"),
    ("webhooks", "callback_enabled"),
]


@pytest.fixture(autouse=True)
def fresh_warnings(monkeypatch):
    monkeypatch.setattr(investigator, "_warned_ignored_keys", set())
    prev = config_module._config
    yield
    config_module._config = prev


def test_settings_yaml_sets_none_of_them():
    shipped = yaml.safe_load(SETTINGS.read_text())
    assert [(s, k) for s, k in IGNORED if k in (shipped.get(s) or {})] == []


def test_a_config_that_sets_them_gets_one_warning_per_key(caplog):
    config = {"investigator": {"max_concurrent_per_server": 2}, "webhooks": {}}
    for section, key in IGNORED:
        config[section][key] = 1
    config_module._config = config
    with caplog.at_level(logging.WARNING, logger="alerting.investigator"):
        investigator.warn_ignored_config()
        investigator.warn_ignored_config()
    warned = [r.getMessage() for r in caplog.records]
    assert len(warned) == len(IGNORED)
    for section, key in IGNORED:
        assert any(m.startswith(f"{section}.{key} ") and "ignored" in m for m in warned)


def test_no_warning_for_a_config_without_them(caplog):
    config_module._config = {"investigator": {"max_concurrent_per_server": 2},
                             "webhooks": {"enabled": True}}
    with caplog.at_level(logging.WARNING, logger="alerting.investigator"):
        investigator.warn_ignored_config()
    assert caplog.records == []


def test_running_an_investigation_warns(mon_db, caplog, monkeypatch):
    from storage.connection import reset_connections
    _, db_path = mon_db
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "investigator": {"phase2_timeout_seconds": 30},
    }
    reset_connections()
    with caplog.at_level(logging.WARNING, logger="alerting.investigator"):
        investigator.run_investigation(999)  # missing: returns early, still warns
    reset_connections()
    assert any(r.getMessage().startswith("investigator.phase2_timeout_seconds ")
               for r in caplog.records)
