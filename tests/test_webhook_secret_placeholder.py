"""An unset webhook secret must not become a usable, public secret.

settings.yaml defaults each provider's secret to `${SEEQL_*_SECRET}` and the
config loader keeps an unresolved placeholder as literal text. The router used
that text as the secret, so a body HMAC-signed with the string
`${SEEQL_GENERIC_WEBHOOK_SECRET}` was accepted and started an investigation,
and Grafana accepted `Bearer ${SEEQL_GRAFANA_SECRET}`. A provider with no real
secret now refuses every request.
"""

import hashlib
import hmac
import json
import logging

import pytest
from fastapi.testclient import TestClient

import config as config_module
from storage.connection import reset_connections


GENERIC_PLACEHOLDER = "${SEEQL_GENERIC_WEBHOOK_SECRET}"
GRAFANA_PLACEHOLDER = "${SEEQL_GRAFANA_SECRET}"


def _client_with(mon_db, providers):
    _, db_path = mon_db
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "webhooks": {"enabled": True, "providers": providers},
        "investigator": {"max_concurrent_per_server": 2},
        "alerting": {"enabled": False},
    }
    reset_connections()
    from api.webhook_routes import _reset_rate_limiter_for_tests
    _reset_rate_limiter_for_tests()
    from api.app import create_app
    return TestClient(create_app())


@pytest.fixture(autouse=True)
def _no_investigations(monkeypatch):
    import api.webhook_routes as wr
    monkeypatch.setattr(wr, "_enqueue_investigation", lambda inv_id: None)


def _alert_rows(mon_db):
    conn, _ = mon_db
    return conn.execute("SELECT COUNT(*) FROM inbound_alerts").fetchone()[0]


def _generic_body():
    return json.dumps({"external_id": "forged-1", "alert_type": "high_cpu",
                       "severity": "critical", "summary": "forged"}).encode()


@pytest.mark.parametrize("secret", [GENERIC_PLACEHOLDER, "", None, 12345])
def test_generic_without_a_real_secret_refuses_even_a_placeholder_signature(mon_db, caplog, secret):
    client = _client_with(mon_db, {"generic": {"enabled": True, "secret": secret}})
    body = _generic_body()
    sig = hmac.new(GENERIC_PLACEHOLDER.encode(), body, hashlib.sha256).hexdigest()
    with caplog.at_level(logging.ERROR, logger="api.webhook_routes"):
        resp = client.post("/webhooks/generic", content=body,
                           headers={"X-SeeQL-Signature": "sha256=" + sig})
    assert resp.status_code == 503
    assert _alert_rows(mon_db) == 0
    assert any("generic" in r.getMessage() and "secret" in r.getMessage()
               for r in caplog.records)


def test_grafana_placeholder_bearer_is_refused(mon_db):
    client = _client_with(mon_db, {"grafana": {"enabled": True, "secret": GRAFANA_PLACEHOLDER}})
    body = json.dumps({"alerts": [{"status": "firing", "labels": {"alertname": "x"},
                                   "annotations": {"summary": "forged"}}]}).encode()
    resp = client.post("/webhooks/grafana", content=body,
                       headers={"Authorization": f"Bearer {GRAFANA_PLACEHOLDER}"})
    assert resp.status_code == 503
    assert _alert_rows(mon_db) == 0


def test_a_real_secret_still_authenticates(mon_db):
    client = _client_with(mon_db, {"generic": {"enabled": True, "secret": "s3cret"}})
    body = _generic_body()
    sig = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    resp = client.post("/webhooks/generic", content=body,
                       headers={"X-SeeQL-Signature": "sha256=" + sig})
    assert resp.status_code == 202
    assert _alert_rows(mon_db) == 1


def test_gcp_with_oidc_only_is_not_refused_up_front(mon_db):
    """GCP can authenticate with Google-signed OIDC and no HMAC secret."""
    client = _client_with(mon_db, {"gcp": {
        "enabled": True, "secret": "${SEEQL_GCP_WEBHOOK_SECRET}",
        "oidc_audience": "https://seeql.example.com/webhooks/gcp",
        "oidc_allowed_sa": ["alerts@example.iam.gserviceaccount.com"]}})
    resp = client.post("/webhooks/gcp", content=b"{}")
    assert resp.status_code == 401  # reaches verification; no token, so 401


def test_gcp_without_oidc_or_secret_is_refused(mon_db):
    client = _client_with(mon_db, {"gcp": {"enabled": True, "secret": "${SEEQL_GCP_WEBHOOK_SECRET}"}})
    resp = client.post("/webhooks/gcp", content=b"{}")
    assert resp.status_code == 503


@pytest.mark.parametrize("value, expected", [
    ("${SEEQL_X}", None), ("prefix-${SEEQL_X}", None), ("", None), (None, None),
    (483920104857, None), ("real-secret", "real-secret"), ("has $ and {braces}", "has $ and {braces}"),
])
def test_configured_secret(value, expected):
    from api.auth import configured_secret
    assert configured_secret(value) == expected
