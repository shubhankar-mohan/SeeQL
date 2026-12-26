"""Stored names must never be interpolated into inline event handlers.

The To-Do page's "ADD PK" button was
`onclick="SeeQL.copyToClipboard('ALTER TABLE `{{schema}}`.`{{table}}` ...')"`.
Jinja escapes `'` to `&#39;`, but the browser decodes attribute entities
before running the handler, so a table named `o'brien_notes` broke the
button and one named `x',alert(document.cookie),'` ran script. The copy text
now lives in an element's textContent, like the other copy buttons.
"""

import html
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import config as config_module

TEMPLATES = Path(__file__).parent.parent / "templates"
NAMES = ["o'brien_notes", "x',alert(document.cookie),'", "back`tick"]


@pytest.fixture
def client(mon_db):
    conn, db_path = mon_db
    # One snapshot: the To-Do page reads only the rows at MAX(snapshot_time),
    # so a per-row 'now' that crossed a millisecond dropped earlier tables.
    snapshot = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
    for name in NAMES:
        conn.execute(
            "INSERT INTO schema_snapshots (snapshot_time, server_id, table_schema, table_name, "
            "create_stmt, schema_hash, index_hash) VALUES "
            "(?, 'default', 'crm', ?, 'CREATE TABLE t (a int)', 'h', 'i')",
            (snapshot, name))
    conn.commit()
    config_module._config = {"monitoring_db": {"path": str(db_path)}, "agent": {"enabled": False}}
    import config.server_registry as sr
    sr._registry = None
    from api.app import create_app
    yield TestClient(create_app())
    sr._registry = None


def _handlers(page):
    """Every inline on*= handler, as the browser would run it (entities decoded)."""
    return [html.unescape(v) for v in re.findall(r'\son\w+="([^"]*)"', page)]


def test_todo_handlers_carry_no_table_names(client):
    page = client.get("/dashboard/todo").text
    for name in NAMES:
        assert name in html.unescape(page), "the table is listed"
        for handler in _handlers(page):
            assert name not in handler, handler


def test_add_pk_copy_text_quotes_identifiers(client):
    page = client.get("/dashboard/todo").text
    text = html.unescape(page)
    assert "ALTER TABLE `crm`.`o'brien_notes` ADD COLUMN id" in text
    assert "ALTER TABLE `crm`.`back``tick` ADD COLUMN id" in text


def test_no_template_puts_jinja_output_inside_an_inline_handler():
    offenders = []
    for path in TEMPLATES.rglob("*.html"):
        for m in re.finditer(r'\son\w+="([^"]*)"', path.read_text()):
            if "{{" in m.group(1):
                offenders.append(f"{path.name}: {m.group(0)[:100]}")
    assert not offenders, offenders
