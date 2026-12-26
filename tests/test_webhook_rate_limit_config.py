"""`rate_limit_per_minute: 0` turns the per-provider limit off.

The route read the value as `int(x or 60)`, so 0 (falsy) became 60 and the
limit couldn't be turned off, while a negative value fell through to the
token bucket's "<= 0 means unlimited" and turned it off by accident. Now 0
means no limit; a missing, negative or non-numeric value means the
default. `ip_rate_limit_per_minute` (default 240) follows the same rule.

Each case sends one signed alert repeatedly with the clock frozen, so no
token refills: after the first, each repeat attaches to the same
investigation (dedup) unless a limit refuses it.
"""

import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import config as config_module
import config.server_registry as server_registry
from alerting import investigator
from api import webhook_routes as routes
from api.app import create_app
from storage.connection import reset_connections

SECRET = "rate-secret"
UNSET = object()


@pytest.fixture
def send(mon_db, monkeypatch):
    _, db_path = mon_db
    monkeypatch.setattr(routes, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    monkeypatch.setattr(investigator, "run_investigation", lambda inv_id: None)
    monkeypatch.setattr(server_registry, "_registry", None)

    def _send(n, rate=UNSET, ip_rate=UNSET):
        webhooks = {"enabled": True, "providers": {"generic": {"enabled": True,
                                                               "secret": SECRET}}}
        if rate is not UNSET:
            webhooks["rate_limit_per_minute"] = rate
        if ip_rate is not UNSET:
            webhooks["ip_rate_limit_per_minute"] = ip_rate
        config_module._config = {
            "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
            "servers": {"db-0": {"role": "primary"}},
            "webhooks": webhooks,
            "alerting": {"enabled": False},
        }
        reset_connections()
        routes._reset_rate_limiter_for_tests()
        body = json.dumps({"alert_type": "high_cpu", "severity": "warning", "summary": "s",
                           "external_id": "same-alert"}).encode()
        sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        codes = []
        with TestClient(create_app()) as client:
            for _ in range(n):
                codes.append(client.post("/webhooks/generic", content=body, headers={
                    "Content-Type": "application/json", "X-SeeQL-Signature": sig}).status_code)
        reset_connections()
        return codes.count(202), codes.count(429)

    return _send


@pytest.mark.parametrize("rate, allowed", [
    (0, 100),          # off
    (UNSET, 60),       # default
    (None, 60),
    (-5, 60),
    ("lots", 60),
    (10, 10),
    ("10", 10),
])
def test_provider_rate_limit(send, rate, allowed):
    assert send(100, rate=rate) == (allowed, 100 - allowed)


@pytest.mark.parametrize("ip_rate, allowed", [
    (0, 300),          # off
    (UNSET, 240),      # default
    (-1, 240),
    (50, 50),
])
def test_ip_rate_limit(send, ip_rate, allowed):
    assert send(300, rate=0, ip_rate=ip_rate) == (allowed, 300 - allowed)
