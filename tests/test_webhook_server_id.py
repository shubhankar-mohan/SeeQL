"""An inbound alert must name a server SeeQL monitors.

The server_id came from the payload (or a label in it) and was used as is.
An alert for a server SeeQL doesn't know started an investigation of
nothing, and since the concurrency cap is per server_id, a sender could
open any number of investigations at once by inventing server ids. Now an
alert names a configured, active server (by id, or a Cloud SQL server by
its `project:instance` database id, the label GCP alerts carry), or it is
refused with 422 before anything is stored. An alert that names no server
goes to the provider's `default_server_id`, else the primary server.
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

SECRET = "server-id-secret"
CAP = 2
SERVERS = {
    "db-main": {"role": "primary"},
    "db-replica": {"role": "replica",
                   "gcp": {"project_id": "demo-proj", "cloud_sql_instance_id": "replica-1"}},
    "db-retired": {"role": "replica", "is_active": False},
}


@pytest.fixture
def post(mon_db, monkeypatch):
    _, db_path = mon_db

    def configure(default_server_id=None):
        generic = {"enabled": True, "secret": SECRET}
        if default_server_id is not None:
            generic["default_server_id"] = default_server_id
        config_module._config = {
            "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
            "servers": SERVERS,
            "webhooks": {"enabled": True, "rate_limit_per_minute": 0,
                         "providers": {"generic": generic}},
            "investigator": {"max_concurrent_per_server": CAP},
            "alerting": {"enabled": False},
        }
        reset_connections()
        monkeypatch.setattr(server_registry, "_registry", None)
        routes._reset_rate_limiter_for_tests()

    configure()
    # Investigations stay queued: nothing runs them.
    monkeypatch.setattr(investigator, "run_investigation", lambda inv_id: None)
    with TestClient(create_app()) as client:
        def _post(external_id, **fields):
            body = json.dumps({"alert_type": "lock_cascade", "severity": "critical",
                               "summary": "s", "external_id": external_id, **fields}).encode()
            sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
            return client.post("/webhooks/generic", content=body,
                               headers={"Content-Type": "application/json",
                                        "X-SeeQL-Signature": sig})
        _post.configure = configure
        yield _post
    reset_connections()


def _stored():
    with get_mon_reader() as conn:
        alerts = conn.execute("SELECT COUNT(*) FROM inbound_alerts").fetchone()[0]
        invs = conn.execute("SELECT server_id, COUNT(*) AS n FROM investigations"
                            " GROUP BY server_id").fetchall()
    return alerts, {r["server_id"]: r["n"] for r in invs}


def test_a_monitored_server_is_accepted(post):
    r = post("a", server_id="db-replica")
    assert r.status_code == 202 and r.json()["server_id"] == "db-replica"
    assert _stored() == (1, {"db-replica": 1})


@pytest.mark.parametrize("server_id", ["db-unknown", "db-retired"])
def test_any_other_server_is_refused_before_anything_is_stored(post, server_id):
    r = post("a", server_id=server_id)
    assert r.status_code == 422
    assert r.json()["detail"] == f"server_id '{server_id}' is not a monitored server"
    assert _stored() == (0, {})


def test_a_cloud_sql_database_id_names_its_server(post):
    r = post("a", labels={"database_id": "demo-proj:replica-1"})
    assert r.status_code == 202 and r.json()["server_id"] == "db-replica"
    assert post("b", labels={"database_id": "other-proj:replica-1"}).status_code == 422


def test_no_server_named_goes_to_the_provider_default(post):
    post.configure(default_server_id="db-replica")
    r = post("a")
    assert r.status_code == 202 and r.json()["server_id"] == "db-replica"


def test_no_server_named_and_no_provider_default_goes_to_the_primary_server(post):
    r = post("a")
    assert r.status_code == 202 and r.json()["server_id"] == "db-main"


def test_a_provider_default_that_is_not_monitored_is_refused(post):
    post.configure(default_server_id="default")
    r = post("a")
    assert r.status_code == 422
    assert r.json()["detail"] == "server_id 'default' is not a monitored server"


def test_invented_server_ids_cannot_raise_total_concurrency(post):
    for i in range(30):
        post(f"alert-{i}", server_id=f"made-up-{i}" if i % 3 else ("db-main", "db-replica")[i % 2])
    _, per_server = _stored()
    assert set(per_server) <= {"db-main", "db-replica"}
    assert sum(per_server.values()) <= CAP * 2
