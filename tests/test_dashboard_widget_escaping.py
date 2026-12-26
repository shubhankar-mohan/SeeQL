"""The overview's incident and investigation widgets must not run stored markup.

Both widgets used `hx-get` on a JSON endpoint with `hx-swap="innerHTML"`:
htmx 1.9 inserts the response into the page (and runs any <script> in it)
before `htmx:afterRequest`, where the card JS ran. A webhook summary of
`<script>alert('summary')</script>` therefore executed, and the card JS left
alert_type, provider, server_id, status, severity and metric names
unescaped. The widgets now load server-rendered, autoescaped partials.
"""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import config as config_module
from storage.connection import reset_connections

TEMPLATES = Path(__file__).parent.parent / "templates"
SID = "srv-1"
HOSTILE = "<script>alert('x')</script><img src=x onerror=alert(1)>"


@pytest.fixture
def client(mon_db):
    conn, db_path = mon_db
    conn.execute(
        "INSERT INTO inbound_alerts (id, provider, received_at, server_id, external_id, alert_type, "
        "severity, summary, payload) VALUES (1, ?, '2026-12-01T00:00:00', ?, 'e1', ?, ?, ?, '{}')",
        (HOSTILE, SID, HOSTILE, HOSTILE, HOSTILE))
    conn.execute(
        "INSERT INTO investigations (id, inbound_alert_id, server_id, started_at, ended_at, status, "
        "root_cause_summary, confidence) VALUES (7, 1, ?, '2026-12-01T00:00:00', "
        "'2026-12-01T00:02:05', ?, ?, 0.5)", (SID, HOSTILE, HOSTILE))
    conn.execute(
        "INSERT INTO incident_windows (id, server_id, start_time, end_time, severity, "
        "involved_metrics, event_count, status) VALUES (9, ?, '2026-12-01T00:00:00', "
        "'2026-12-01T00:30:00', ?, ?, 3, ?)",
        (SID, HOSTILE, json.dumps([HOSTILE, "threads_running"]), HOSTILE))
    conn.commit()
    config_module._config = {
        "servers": {SID: {"display_name": "S1", "environment": "production", "role": "primary",
                          "host": "127.0.0.1", "port": 3306, "user": "x", "password": "x",
                          "database": "x"}},
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "agent": {"enabled": False},
    }
    import config.server_registry as sr
    sr._registry = None
    reset_connections()
    from api.app import create_app
    yield TestClient(create_app())
    sr._registry = None


def _assert_no_live_markup(html):
    assert "<script>alert" not in html
    assert "<img src=x" not in html
    assert "&lt;script&gt;alert(" in html


def test_investigations_partial_escapes_every_field(client):
    resp = client.get("/dashboard/partials/investigations")
    assert resp.status_code == 200
    _assert_no_live_markup(resp.text)
    assert "Investigation #7" in resp.text
    assert "2m 5s" in resp.text


def test_incidents_partial_escapes_every_field(client):
    resp = client.get("/dashboard/partials/incidents")
    assert resp.status_code == 200
    _assert_no_live_markup(resp.text)
    assert "Incident #9" in resp.text
    assert "threads_running" in resp.text


def test_empty_widgets_say_so(mon_db):
    _, db_path = mon_db
    config_module._config = {"monitoring_db": {"path": str(db_path)}, "agent": {"enabled": False}}
    import config.server_registry as sr
    sr._registry = None
    from api.app import create_app
    c = TestClient(create_app())
    assert "No incidents detected" in c.get("/dashboard/partials/incidents").text
    assert "No investigations yet" in c.get("/dashboard/partials/investigations").text
    sr._registry = None


def test_overview_widgets_load_html_partials(client):
    html = client.get("/dashboard").text
    assert 'hx-get="/dashboard/partials/incidents?server=' in html
    assert 'hx-get="/dashboard/partials/investigations?server=' in html


def test_no_template_swaps_a_json_api_response_into_the_page():
    """An hx-get on /api/... must not put the JSON body into the DOM."""
    offenders = []
    for path in TEMPLATES.rglob("*.html"):
        for tag in re.findall(r"<[a-z]+\b[^>]*\bhx-get=\"/api/[^>]*>", path.read_text(), re.S):
            if 'hx-swap="none"' not in tag:
                offenders.append(f"{path.name}: {' '.join(tag.split())[:120]}")
    assert not offenders, offenders
