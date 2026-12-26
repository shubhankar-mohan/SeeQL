"""`investigator.enabled: false` stops webhook alerts from starting
investigations.

settings.yaml ships `investigator.enabled` (the demo config sets it false),
but nothing read it: with webhooks on, every alert started an
investigation whatever it said. The webhook route now refuses alerts with
503 while it is off, before anything is stored. A missing key means on, as
before.
"""

import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

import config as config_module
import config.server_registry as server_registry
from alerting import investigator
from api import webhook_routes as routes
from api.app import create_app
from storage.connection import get_mon_reader, reset_connections

SECRET = "switch-secret"
UNSET = object()


@pytest.fixture
def post(mon_db, monkeypatch):
    _, db_path = mon_db
    monkeypatch.setattr(investigator, "run_investigation", lambda inv_id: None)
    monkeypatch.setattr(server_registry, "_registry", None)

    def _post(enabled):
        inv_cfg = {"max_concurrent_per_server": 2}
        if enabled is not UNSET:
            inv_cfg["enabled"] = enabled
        config_module._config = {
            "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
            "servers": {"db-0": {"role": "primary"}},
            "webhooks": {"enabled": True, "providers": {"generic": {"enabled": True,
                                                                    "secret": SECRET}}},
            "investigator": inv_cfg,
            "alerting": {"enabled": False},
        }
        reset_connections()
        routes._reset_rate_limiter_for_tests()
        body = json.dumps({"alert_type": "high_cpu", "severity": "warning", "summary": "s",
                           "external_id": "one"}).encode()
        sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        with TestClient(create_app()) as client:
            r = client.post("/webhooks/generic", content=body, headers={
                "Content-Type": "application/json", "X-SeeQL-Signature": sig})
        with get_mon_reader() as conn:
            stored = conn.execute("SELECT COUNT(*) FROM inbound_alerts").fetchone()[0]
        reset_connections()
        return r.status_code, r.json(), stored

    return _post


def test_off_refuses_the_alert_and_stores_nothing(post):
    code, body, stored = post(False)
    assert (code, body["detail"], stored) == (503, "investigator disabled", 0)


@pytest.mark.parametrize("enabled", [True, UNSET])
def test_on_or_unset_starts_an_investigation(post, enabled):
    code, body, stored = post(enabled)
    assert (code, body["status"], stored) == (202, "accepted", 1)
