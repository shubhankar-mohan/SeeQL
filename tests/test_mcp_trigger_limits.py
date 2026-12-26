"""seeql_trigger_investigation follows the webhook route's limits.

The MCP trigger tool stored an inbound alert and queued an investigation
for whatever `server` it was given. With `mcp.allowed_servers` empty nothing
checked that the server was one SeeQL monitors, and the investigator's
per-server concurrency cap (`investigator.max_concurrent_per_server`) was
not applied, so a client could queue any number of investigations, of any
server name, at once.

Like an inbound webhook alert, a trigger must now name an active,
configured server (by id, or a Cloud SQL server by its `project:instance`
database id) and that server must have fewer than the cap open
investigations. Otherwise it is refused before anything is stored.
"""

import asyncio
import json

import pytest

import config as config_module
import config.server_registry as server_registry
from storage.connection import get_mon_reader, reset_connections
from storage import writer

CAP = 2
SERVERS = {
    "db-main": {"role": "primary"},
    "db-replica": {"role": "replica",
                   "gcp": {"project_id": "demo-proj", "cloud_sql_instance_id": "replica-1"}},
    "db-retired": {"role": "replica", "is_active": False},
}


def _call(mcp, tool_name, arguments=None):
    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(mcp.call_tool(tool_name, arguments or {}))
        content, structured = result if isinstance(result, tuple) else (result, None)
        if structured is not None:
            return structured
        for block in content or []:
            text = getattr(block, "text", None)
            if text:
                return json.loads(text)
        return None
    finally:
        loop.close()


@pytest.fixture
def trigger(mon_db, monkeypatch):
    """Call seeql_trigger_investigation through the real MCP server; the
    scheduler hand-off is recorded instead of run."""
    _, db_path = mon_db
    prev = config_module._config

    def configure(cap=CAP, allowed_servers=None, investigator_enabled=None):
        mcp_cfg = {"action_tools_enabled": True, "allow_trigger": True}
        if allowed_servers is not None:
            mcp_cfg["allowed_servers"] = allowed_servers
        config_module._config = {
            "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
            "servers": SERVERS,
            "investigator": {"max_concurrent_per_server": cap},
            "mcp": mcp_cfg,
        }
        if investigator_enabled is not None:
            config_module._config["investigator"]["enabled"] = investigator_enabled
        reset_connections()
        monkeypatch.setattr(server_registry, "_registry", None)

    import mcp_server.tools.action as action
    enqueued = []
    monkeypatch.setattr(action, "_enqueue", enqueued.append)

    def call(**arguments):
        from mcp_server.server import create_server
        return _call(create_server(), "seeql_trigger_investigation",
                     {"alert_type": "missing_index", **arguments})

    configure()
    call.configure = configure
    call.enqueued = enqueued
    yield call
    config_module._config = prev
    reset_connections()


def _open(server_id, status="queued"):
    alert_id = writer.write_inbound_alert({
        "provider": "generic", "received_at": "2026-01-01T00:00:00+00:00",
        "server_id": server_id, "external_id": f"seed-{server_id}-{status}",
        "alert_type": "lock_cascade", "severity": "warning", "summary": "seed",
        "payload": "{}", "signature_verified": 1,
    })
    return writer.write_investigation({
        "inbound_alert_id": alert_id, "server_id": server_id,
        "started_at": "2026-01-01T00:00:00+00:00", "status": status,
    })


def _counts():
    with get_mon_reader() as conn:
        return (
            conn.execute("SELECT COUNT(*) FROM inbound_alerts").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM investigations").fetchone()[0],
        )


# ---------------------------------------------------------------------------
# Which server
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("server", ["no-such-db", "db-retired", "default", "  "])
def test_unknown_or_inactive_server_is_refused(trigger, server):
    """An empty mcp.allowed_servers used to accept any name."""
    res = trigger(server=server)
    assert res.get("rejected_by") == "mcp_safety", res
    assert "not a monitored server" in res["error"]
    assert _counts() == (0, 0)
    assert trigger.enqueued == []


def test_allowlisted_but_inactive_server_is_refused(trigger):
    trigger.configure(allowed_servers=["db-main", "db-retired"])
    res = trigger(server="db-retired")
    assert res.get("rejected_by") == "mcp_safety"
    assert "not a monitored server" in res["error"]
    assert _counts() == (0, 0)


def test_named_server_is_accepted(trigger):
    res = trigger(server="db-replica", summary="mcp trigger test")
    assert res["status"] == "accepted"
    assert res["server_id"] == "db-replica"
    assert trigger.enqueued == [res["investigation_id"]]
    with get_mon_reader() as conn:
        inv = conn.execute("SELECT * FROM investigations WHERE id = ?",
                           (res["investigation_id"],)).fetchone()
        alert = conn.execute("SELECT * FROM inbound_alerts WHERE id = ?",
                             (inv["inbound_alert_id"],)).fetchone()
    assert inv["status"] == "queued" and inv["server_id"] == "db-replica"
    assert alert["provider"] == "mcp" and alert["server_id"] == "db-replica"


def test_no_server_means_the_primary(trigger):
    res = trigger()
    assert res["status"] == "accepted"
    assert res["server_id"] == "db-main"


def test_cloud_sql_database_id_names_its_server(trigger):
    res = trigger(server="demo-proj:replica-1")
    assert res["status"] == "accepted"
    assert res["server_id"] == "db-replica"


# ---------------------------------------------------------------------------
# Concurrency cap
# ---------------------------------------------------------------------------

def test_refused_when_the_server_is_at_the_cap(trigger):
    _open("db-main", "queued")
    _open("db-main", "phase2")
    before = _counts()
    res = trigger(server="db-main")
    assert res.get("rejected_by") == "mcp_safety", res
    assert "max_concurrent_per_server" in res["error"]
    assert _counts() == before
    assert trigger.enqueued == []


@pytest.mark.parametrize("status", ["phase1", "phase3", "load_guard_paused"])
def test_every_open_status_holds_a_slot(trigger, status):
    _open("db-main", "queued")
    _open("db-main", status)
    assert trigger(server="db-main").get("rejected_by") == "mcp_safety"


def test_finished_investigations_do_not_count(trigger):
    _open("db-main", "queued")
    _open("db-main", "completed")
    _open("db-main", "aborted")
    res = trigger(server="db-main")
    assert res["status"] == "accepted"


def test_cap_is_per_server(trigger):
    _open("db-main", "queued")
    _open("db-main", "queued")
    assert trigger(server="db-main").get("rejected_by") == "mcp_safety"
    assert trigger(server="db-replica")["status"] == "accepted"


def test_cap_counts_a_cloud_sql_id_as_its_server(trigger):
    _open("db-replica", "queued")
    _open("db-replica", "queued")
    assert trigger(server="demo-proj:replica-1").get("rejected_by") == "mcp_safety"


def test_cap_is_read_from_config(trigger):
    trigger.configure(cap=1)
    assert trigger(server="db-main")["status"] == "accepted"
    assert trigger(server="db-main").get("rejected_by") == "mcp_safety"


# ---------------------------------------------------------------------------
# investigator.enabled
# ---------------------------------------------------------------------------

def test_investigator_off_refuses_the_trigger(trigger):
    """Webhooks answer 503 when the investigator is off; the MCP trigger
    must not be a way around that."""
    trigger.configure(investigator_enabled=False)
    res = trigger(server="db-main")
    assert res.get("rejected_by") == "mcp_safety", res
    assert "investigator" in res["error"] and "disabled" in res["error"]
    assert _counts() == (0, 0)
    assert trigger.enqueued == []


def test_investigator_on_or_unset_accepts(trigger):
    trigger.configure(investigator_enabled=True)
    assert trigger(server="db-main")["status"] == "accepted"
