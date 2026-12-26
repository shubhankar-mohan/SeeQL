"""A storm of inbound webhook alerts through the real route and investigator.

The limits each have a unit test (test_webhook_routes.py); this fires 100
signed alerts at once and checks they hold together: the per-provider rate
limit (60/min), the 5-minute dedup window, max_concurrent_per_server: 2, and
that nothing is left behind once the storm has passed: no investigation
threads, no investigation stuck open, no scheduler jobs, and the server
accepts the next alert.

Mocked only at the boundaries: the LLM (no backend configured; the first
investigations are held in Phase 2 until the burst is over, so every count
is deterministic) and production MySQL for Phase 3. The rate limiter's
clock is frozen so the burst cannot earn refill tokens.
"""

import hashlib
import hmac
import json
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import api.webhook_routes as routes
import config as config_module
import config.server_registry as server_registry
import scheduler.runner as runner
from api.app import create_app
from storage.connection import get_mon_reader, reset_connections

SECRET = "storm-secret"
OPEN = ("queued", "phase1", "phase2", "phase3", "load_guard_paused")


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


@pytest.fixture
def storm(mon_db, monkeypatch):
    _, db_path = mon_db
    monkeypatch.setattr(server_registry, "_registry", None)
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "servers": {"db-0": {"role": "primary"}, "db-1": {"role": "replica"}},
        "webhooks": {
            "enabled": True,
            "dedup_window_minutes": 5,
            "rate_limit_per_minute": 60,
            "providers": {"generic": {"enabled": True, "secret": SECRET,
                                      "default_server_id": "db-0"}},
        },
        "investigator": {
            "enabled": True,
            "max_concurrent_per_server": 2,
            "phase3_sampling_interval_seconds": 1,
            "phase3_max_duration_seconds": 3,
            "load_guard_threads_running_threshold": 40,
            "load_guard_pause_seconds": 1,
            "query_budget_per_minute": 20,
        },
        "alerting": {"enabled": False},
        "agent": {"enabled": False},
    }
    reset_connections()
    routes._reset_rate_limiter_for_tests()
    clock = [1000.0]
    monkeypatch.setattr(routes, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    # LLM boundary: no backend. The first investigations wait here, in
    # Phase 2, until the burst is over.
    release = threading.Event()

    def no_backend(_config):
        release.wait(timeout=20)
        return None

    monkeypatch.setattr(runner, "_scheduler_instance", None)
    with mock.patch("agent.llm_agent._detect_backend", autospec=True,
                    side_effect=no_backend), \
            TestClient(create_app()) as client:
        yield SimpleNamespace(client=client, release=release, clock=clock)
    release.set()
    reset_connections()


def _post(client, external_id, server_id):
    body = json.dumps({"alert_type": "lock_cascade", "severity": "critical",
                       "summary": "lock storm", "external_id": external_id,
                       "server_id": server_id}).encode()
    r = client.post("/webhooks/generic", content=body,
                    headers={"Content-Type": "application/json", "X-SeeQL-Signature": _sign(body)})
    detail = r.json().get("detail", "") if r.status_code != 202 else r.json()["status"]
    return r.status_code, detail, r.json()


def _burst(client):
    """20 distinct alerts on two servers, each sent 5 times: 100 posts."""
    out = {"accepted": [], "dedup": [], "rate": 0, "cap": 0}
    for _ in range(5):
        for i in range(20):
            code, detail, body = _post(client, f"storm-{i}", f"db-{i % 2}")
            if code == 202:
                out[detail].append((f"storm-{i}", body["investigation_id"]))
            elif code == 429 and "rate limit" in detail:
                out["rate"] += 1
            elif code == 429 and "too many active investigations" in detail:
                out["cap"] += 1
            else:
                raise AssertionError(f"unexpected {code}: {detail}")
    return out


def _investigation_threads():
    return [t for t in threading.enumerate() if t.name.startswith("inv-")]


def _rows(sql, *params):
    with get_mon_reader() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _wait_until(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _check_burst(out):
    # The rate limit lets 60 through; of those, the first two alerts per
    # server start investigations, their repeats attach to them, and every
    # other new alert is refused by the per-server cap.
    assert out["rate"] == 40
    assert [e for e, _ in out["accepted"]] == ["storm-0", "storm-1", "storm-2", "storm-3"]
    assert out["cap"] == 48
    assert len(out["dedup"]) == 8
    ids = dict(out["accepted"])
    assert all(inv == ids[ext] for ext, inv in out["dedup"])
    rows = _rows("SELECT server_id, COUNT(*) AS n FROM investigations GROUP BY server_id")
    assert {r["server_id"]: r["n"] for r in rows} == {"db-0": 2, "db-1": 2}


def test_storm_without_a_scheduler_leaves_nothing_open(storm):
    """API-only mode (`--api-only`, or the MCP sidecar): no scheduler, so
    investigations run on a thread each. Phase 3 needs the scheduler; an
    investigation that wanted it used to sit in 'phase3' forever, holding
    one of its server's two slots, so after two such alerts the server
    refused every new alert until a restart."""
    out = _burst(storm.client)
    _check_burst(out)
    assert len(_investigation_threads()) == 4

    storm.release.set()
    assert _wait_until(lambda: not _investigation_threads(), timeout=15), \
        f"investigation threads still running: {_investigation_threads()}"
    stuck = _rows(f"SELECT id, status FROM investigations WHERE status IN {OPEN}")
    assert not stuck, f"investigations left open: {stuck}"

    storm.clock[0] += 60  # a minute later the rate limit has refilled
    code, detail, _ = _post(storm.client, "after-the-storm", "db-0")
    assert (code, detail) == (202, "accepted")


def test_storm_with_the_scheduler_runs_phase3_to_the_end(storm, monkeypatch):
    """Normal mode: jobs on a real APScheduler. Phase 3 samples every second
    against a server whose lock waits never clear, until the 3-second cap;
    then every investigation is closed and no job is left."""
    from apscheduler.schedulers.background import BackgroundScheduler

    from alerting import phase3

    sched = BackgroundScheduler(timezone="UTC")
    sched.start()
    monkeypatch.setattr(runner, "_scheduler_instance", sched)

    cursor = mock.MagicMock()
    cursor.fetchall.return_value = [{"lock_count": 5, "max_wait_seconds": 30}]
    conn = mock.MagicMock()
    conn.cursor.return_value = cursor
    prod = mock.MagicMock()
    prod.return_value.__enter__.return_value = conn
    monkeypatch.setattr(phase3, "get_prod_connection", prod)

    try:
        out = _burst(storm.client)
        _check_burst(out)
        storm.release.set()
        assert _wait_until(lambda: not _rows(
            f"SELECT id FROM investigations WHERE status IN {OPEN}"), timeout=20), \
            _rows("SELECT id, status, started_at FROM investigations")
        assert _wait_until(lambda: not sched.get_jobs(), timeout=5), sched.get_jobs()
    finally:
        sched.shutdown(wait=True)

    for inv_id in dict(out["accepted"]).values():
        notes = [json.loads(r["content"]).get("note") for r in _rows(
            "SELECT content FROM investigation_findings WHERE investigation_id = ? AND phase = 3",
            inv_id)]
        assert notes == ["max_duration_reached"], (inv_id, notes)
        sampled = sorted({r["sampled_at"] for r in _rows(
            "SELECT sampled_at FROM investigation_samples WHERE investigation_id = ?", inv_id)})
        assert 1 <= len(sampled) <= 4, sampled
    assert not _investigation_threads()
