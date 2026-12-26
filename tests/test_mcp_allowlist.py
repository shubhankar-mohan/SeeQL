"""mcp.allowed_servers is checked against the server a call actually reads.

The allowlist was only checked when a tool got an explicit `server`
argument. Leaving it out fell back to the registry default without a check,
tools with no `server` parameter (query history, slow log, lock graph, ...)
skipped it, list tools without `server` listed every server, id-based tools
(incident, investigation, replay) never looked at the row's server, and
resources were never checked at all.

Here the registry default is a server that is NOT allowed, which is the case
the old code let through.
"""

import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

import config as config_module
from storage import writer
from storage.connection import reset_connections

ALLOWED = "allowed-db"
SECRET = "secret-db"


def _iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).isoformat()


@contextmanager
def _config_for(db_path, mcp_cfg):
    prev = config_module._config
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "mcp": mcp_cfg,
        "agent": {},
        "gcp": {},
    }
    reset_connections()
    try:
        yield
    finally:
        config_module._config = prev
        reset_connections()


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _call(mcp, tool, args=None):
    result = _run(mcp.call_tool(tool, args or {}))
    content, structured = result if isinstance(result, tuple) else (result, None)
    if isinstance(structured, dict) and "result" in structured:
        return structured["result"]
    if structured is not None:
        return structured
    texts = [getattr(b, "text", None) for b in content or []]
    parsed = [json.loads(t) for t in texts if t]
    return parsed[0] if len(parsed) == 1 else parsed


def _read(mcp, uri):
    blobs = list(_run(mcp.read_resource(uri)))
    return getattr(blobs[0], "content", None) or getattr(blobs[0], "text", None)


def _rejected(res) -> bool:
    if isinstance(res, list):
        return len(res) == 1 and res[0].get("rejected_by") == "mcp_safety"
    return isinstance(res, dict) and res.get("rejected_by") == "mcp_safety"


@pytest.fixture
def two_servers(mon_db, monkeypatch):
    """Seed the same kinds of rows for an allowed and a secret server; the
    registry default is the secret one."""
    conn, db_path = mon_db
    now = datetime.now(timezone.utc)
    ids = {}
    for sid in (ALLOWED, SECRET):
        conn.execute(
            "INSERT INTO servers (server_id, display_name, environment, role, host, port, "
            "is_active, created_at, updated_at) VALUES (?, ?, 'production', 'primary', 'h', "
            "3306, 1, ?, ?)",
            (sid, sid, _iso(), _iso()),
        )
        cur = conn.execute(
            "INSERT INTO incident_windows (server_id, start_time, end_time, severity, "
            "involved_metrics, event_count, status) VALUES (?, ?, ?, 'critical', '[]', 1, "
            "'detected')",
            (sid, _iso(now - timedelta(minutes=30)), _iso(now - timedelta(minutes=20))),
        )
        ids[f"incident:{sid}"] = cur.lastrowid
        conn.execute(
            "INSERT INTO lock_wait_snapshots (snapshot_time, server_id, waiting_pid, "
            "blocking_pid, waiting_query, blocking_query) VALUES (?, ?, 1, 2, ?, 'x')",
            (_iso(now - timedelta(minutes=1)), sid, f"SELECT * FROM {sid.replace('-', '_')}"),
        )
    conn.commit()

    with _config_for(db_path, {}):
        for sid in (ALLOWED, SECRET):
            alert = writer.write_inbound_alert({
                "provider": "generic", "received_at": _iso(), "server_id": sid,
                "external_id": f"x-{sid}", "alert_type": "default", "severity": "warning",
                "summary": f"alert on {sid}", "payload": "{}", "signature_verified": 1,
            })
            ids[f"investigation:{sid}"] = writer.write_investigation({
                "inbound_alert_id": alert, "server_id": sid, "started_at": _iso(),
                "status": "phase2",
            })

    import mcp_server.safety as safety_mod
    monkeypatch.setattr(safety_mod, "_default_server", lambda: SECRET, raising=False)
    from mcp_server.tools import state, replay, query, schema, correlators, live, action
    for mod in (replay, query, schema, correlators, live, action):
        monkeypatch.setattr(mod, "_default_server", lambda: SECRET)
    monkeypatch.setattr(state, "_resolve_server", lambda s: s or SECRET)
    return db_path, ids


def _server(db_path, **extra):
    cfg = {"allowed_servers": [ALLOWED], "budget": {"tools_per_minute": 1000}, **extra}
    return _config_for(db_path, cfg)


class TestServerScopedTools:
    @pytest.mark.parametrize("tool,args", [
        ("seeql_get_state_report", {}),
        ("seeql_top_queries", {}),
        ("seeql_list_unused_indexes", {}),
        ("seeql_get_recent_ddl_changes", {}),
        ("seeql_find_missing_index_candidates", {}),
        ("seeql_replay_window", {"from_ts": "2026-06-01T00:00:00", "to_ts": "2026-06-01T01:00:00"}),
        # No `server` parameter at all: they read the default server.
        ("seeql_get_query_history", {"digest": "abc123"}),
        ("seeql_run_explain", {"digest": "abc123"}),
        ("seeql_search_slow_log", {"keyword": "x"}),
        ("seeql_get_recent_analyses", {}),
        ("seeql_get_lock_graph", {}),
    ])
    def test_default_server_outside_allowlist_is_rejected(self, two_servers, tool, args):
        db_path, _ = two_servers
        with _server(db_path):
            from mcp_server.server import create_server
            res = _call(create_server(), tool, args)
        assert _rejected(res), res
        assert "allowed_servers" in json.dumps(res)

    def test_explicit_allowed_server_still_works(self, two_servers):
        db_path, _ = two_servers
        with _server(db_path):
            from mcp_server.server import create_server
            res = _call(create_server(), "seeql_get_state_report", {"server": ALLOWED})
        assert not _rejected(res)
        assert res["server_id"] == ALLOWED

    def test_param_less_tool_reads_the_checked_server(self, two_servers, monkeypatch):
        db_path, _ = two_servers
        import mcp_server.safety as safety_mod
        monkeypatch.setattr(safety_mod, "_default_server", lambda: ALLOWED, raising=False)
        with _server(db_path):
            from mcp_server.server import create_server
            res = _call(create_server(), "seeql_get_lock_graph", {})
        text = json.dumps(res)
        assert "allowed_db" in text and "secret_db" not in text

    def test_no_allowlist_keeps_old_behaviour(self, two_servers):
        db_path, _ = two_servers
        with _config_for(db_path, {"budget": {"tools_per_minute": 1000}}):
            from mcp_server.server import create_server
            res = _call(create_server(), "seeql_get_state_report", {})
        assert not _rejected(res)
        assert res["server_id"] == SECRET


class TestListTools:
    def test_lists_only_allowed_servers(self, two_servers):
        db_path, _ = two_servers
        with _server(db_path):
            from mcp_server.server import create_server
            mcp = create_server()
            incidents = _call(mcp, "seeql_list_incidents")
            investigations = _call(mcp, "seeql_list_investigations")
            servers = _call(mcp, "seeql_list_servers")
        assert {r["server_id"] for r in incidents} == {ALLOWED}
        assert {r["server_id"] for r in investigations} == {ALLOWED}
        assert {r["server_id"] for r in servers} == {ALLOWED}

    def test_explicit_disallowed_server_rejected_with_a_readable_error(self, two_servers):
        db_path, _ = two_servers
        with _server(db_path):
            from mcp_server.server import create_server
            res = _call(create_server(), "seeql_list_incidents", {"server": SECRET})
        assert _rejected(res), res


class TestIdTools:
    def test_rows_of_a_disallowed_server_are_rejected(self, two_servers, monkeypatch):
        db_path, ids = two_servers
        import agent.replay as replay_mod
        replayed = []
        monkeypatch.setattr(replay_mod, "run_replay", lambda **kw: replayed.append(kw))
        with _server(db_path):
            from mcp_server.server import create_server
            mcp = create_server()
            for tool, key in [
                ("seeql_get_incident", f"incident:{SECRET}"),
                ("seeql_get_investigation", f"investigation:{SECRET}"),
                ("seeql_replay_incident", f"incident:{SECRET}"),
            ]:
                res = _call(mcp, tool, {"id": ids[key]})
                assert _rejected(res), (tool, res)
        assert replayed == []

    def test_rows_of_an_allowed_server_are_returned(self, two_servers):
        db_path, ids = two_servers
        with _server(db_path):
            from mcp_server.server import create_server
            mcp = create_server()
            inc = _call(mcp, "seeql_get_incident", {"id": ids[f"incident:{ALLOWED}"]})
            inv = _call(mcp, "seeql_get_investigation", {"id": ids[f"investigation:{ALLOWED}"]})
        assert inc["window"]["server_id"] == ALLOWED
        assert inv["investigation"]["server_id"] == ALLOWED

    def test_abort_checks_the_investigation_server(self, two_servers):
        db_path, ids = two_servers
        with _server(db_path, action_tools_enabled=True, allow_abort=True):
            from mcp_server.server import create_server
            res = _call(create_server(), "seeql_abort_investigation",
                        {"id": ids[f"investigation:{SECRET}"]})
        assert _rejected(res), res
        import sqlite3
        conn = sqlite3.connect(str(db_path))
        status = conn.execute("SELECT status FROM investigations WHERE id = ?",
                              (ids[f"investigation:{SECRET}"],)).fetchone()[0]
        conn.close()
        assert status == "phase2"


class TestResources:
    def test_resources_respect_the_allowlist(self, two_servers, monkeypatch):
        db_path, ids = two_servers
        import agent.replay as replay_mod
        replayed = []
        monkeypatch.setattr(replay_mod, "run_replay", lambda **kw: replayed.append(kw))
        with _server(db_path):
            from mcp_server.server import create_server
            mcp = create_server()
            servers = json.loads(_read(mcp, "seeql://servers"))
            incidents = json.loads(_read(mcp, "seeql://incidents/recent"))
            investigations = json.loads(_read(mcp, "seeql://investigations/recent"))
            secret_incident = json.loads(_read(mcp, f"seeql://incidents/{ids[f'incident:{SECRET}']}"))
            secret_inv = json.loads(
                _read(mcp, f"seeql://investigations/{ids[f'investigation:{SECRET}']}"))
            secret_state = _read(mcp, f"seeql://state/{SECRET}.md")
            secret_replay = _read(mcp, f"seeql://incidents/{ids[f'incident:{SECRET}']}/replay.md")
            allowed_incident = json.loads(
                _read(mcp, f"seeql://incidents/{ids[f'incident:{ALLOWED}']}"))
        assert {r["server_id"] for r in servers} == {ALLOWED}
        assert {r["server_id"] for r in incidents} == {ALLOWED}
        assert {r["server_id"] for r in investigations} == {ALLOWED}
        assert "allowed_servers" in secret_incident["error"]
        assert "allowed_servers" in secret_inv["error"]
        assert "allowed_servers" in secret_state and "## Current State" not in secret_state
        assert "allowed_servers" in secret_replay
        assert replayed == []
        assert allowed_incident["window"]["server_id"] == ALLOWED
