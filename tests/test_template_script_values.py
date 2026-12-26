"""Stored values must reach inline <script> blocks only as JSON literals.

The To-Do frequency charts and the query-detail latency chart built their
fetch URLs as `fetch('/api/v1/queries/{{ q.digest }}/frequency')`. HTML
autoescaping does not make a value safe inside a script element: the
browser does not decode entities there, `\\` and line breaks are not escaped
at all, and the value lands inside a JS string literal. A digest is stored
text (collectors, imports), so it goes through `|tojson` (which escapes
quotes, `<`, `>` and `&` as \\uXXXX) and `encodeURIComponent` instead.
"""

import html
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from markupsafe import Markup
from jinja2.utils import htmlsafe_json_dumps

import config as config_module

TEMPLATES = Path(__file__).parent.parent / "templates"
SID = "srv-1"
NOW = datetime.now(timezone.utc).replace(tzinfo=None)
HOSTILE = "d1g'\"<b>\\"  # no "/": the detail route takes it as a path segment


def _ts(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f")


@pytest.fixture
def client(mon_db):
    conn, db_path = mon_db
    # Two snapshots in the last 24 h with full scans: listed under "Queries to
    # Optimize" (which draws a frequency chart) and given a query detail.
    for m, execs, total in ((120, 1000, 10.0), (10, 1100, 11.0)):
        conn.execute(
            "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
            "schema_name, exec_count, total_time_sec, avg_time_sec, max_time_sec, rows_examined, "
            "rows_sent, full_scans, no_index_used, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_ts(m), SID, HOSTILE, "SELECT * FROM orders WHERE customer_id = ?", "shop",
             execs, total, total / execs, 0.5, execs * 1000, execs, execs, execs, _ts(m)))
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
    from api.app import create_app
    yield TestClient(create_app())
    sr._registry = None


def _scripts(page):
    return re.findall(r"<script>(.*?)</script>", page, re.DOTALL)


def _assert_digest_only_as_json(page):
    scripts = _scripts(page)
    literal = str(htmlsafe_json_dumps(HOSTILE))
    assert any(literal in s for s in scripts), "the digest is passed to the chart script"
    for s in scripts:
        # Neither raw nor HTML-escaped: inside <script> neither is inert.
        assert HOSTILE not in s
        assert str(Markup.escape(HOSTILE)) not in s
        assert "<b>" not in html.unescape(s)


def test_todo_frequency_chart_gets_digest_as_json(client):
    page = client.get("/dashboard/todo").text
    assert "Queries to Optimize" in page
    _assert_digest_only_as_json(page)


def test_query_detail_trend_chart_gets_digest_as_json(client):
    page = client.get(f"/dashboard/partials/query-detail/{quote(HOSTILE, safe='')}").text
    assert "Latency Trend" in page
    _assert_digest_only_as_json(page)


def test_no_template_puts_unencoded_jinja_output_inside_a_script():
    offenders = []
    for path in TEMPLATES.rglob("*.html"):
        for block in re.findall(r"<script[^>]*>(.*?)</script>", path.read_text(), re.DOTALL):
            for expr in re.findall(r"\{\{(.*?)\}\}", block, re.DOTALL):
                if not re.search(r"\|\s*tojson\s*$", expr.strip()):
                    offenders.append(f"{path.name}: {{{{{expr}}}}}")
    assert not offenders, offenders
