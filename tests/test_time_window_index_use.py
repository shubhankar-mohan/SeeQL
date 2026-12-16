"""Time-window filters must be correct AND able to use the time indexes.

Timestamps are stored as ISO-8601 with a 'T' (``2026-12-14T19:39:47.813``,
sometimes with ``+00:00``). ``datetime('now', ...)`` returns a space, so a
raw ``col >= datetime('now', '-1 hour')`` string compare matches every row
of the same calendar day. Wrapping the column, as in
``datetime(REPLACE(col,'T',' '))``, is correct but hides the column from the
index, so every "last hour" query scans the whole table: millions of rows
on a long-running install.

The indexable and correct form compares the raw column against a cutoff in
the stored format: ``col >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-1 hour')``.
"""

import importlib.util
import inspect
import pathlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import config as config_module
from storage.connection import reset_connections

REPO = pathlib.Path(__file__).resolve().parent.parent
PROD_DIRS = ["agent", "alerting", "api", "collectors", "parsers", "storage",
             "scheduler", "config", "mcp_server", "seeql"]

# Snapshot tables that grow by millions of rows on a busy server.
BIG_TABLES = ["query_digest_snapshots", "global_status_snapshots", "processlist_snapshots",
              "transaction_snapshots", "table_io_snapshots", "wait_event_snapshots",
              "innodb_metric_snapshots", "explain_captures", "slow_query_log",
              "metadata_lock_snapshots", "gcp_metric_snapshots", "execution_stage_snapshots"]

CUTOFF = "strftime('%Y-%m-%dT%H:%M:%f', 'now', '-1 hour')"


def test_no_function_wrapped_time_columns_in_production_sql():
    pattern = re.compile(r"datetime\(\s*REPLACE\(")
    bad = []
    for d in PROD_DIRS:
        for path in sorted((REPO / d).rglob("*.py")):
            for i, line in enumerate(path.read_text().splitlines(), 1):
                if pattern.search(line):
                    bad.append(f"{path.relative_to(REPO)}:{i}: {line.strip()}")
    assert not bad, "time column wrapped in datetime(REPLACE(...)) — not indexable:\n" + "\n".join(bad)


@pytest.mark.parametrize("stored", [
    lambda dt: dt.isoformat(),                        # collectors: naive UTC
    lambda dt: dt.replace(tzinfo=timezone.utc).isoformat(),  # +00:00 suffix
])
def test_cutoff_form_buckets_rows_correctly(stored):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if now.hour < 3:
        pytest.skip("too close to UTC midnight for a same-day check")
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE t (ts TEXT)")
    c.executemany("INSERT INTO t VALUES (?)", [
        (stored(now - timedelta(minutes=30)),),   # inside the last hour
        (stored(now - timedelta(hours=2)),),      # same day, outside it
    ])
    n = c.execute(f"SELECT COUNT(*) FROM t WHERE ts >= {CUTOFF}").fetchone()[0]
    assert n == 1


# ---------------------------------------------------------------------------
# Plan check: every now-relative window on a big table must use an index.
# ---------------------------------------------------------------------------

# The fixture patches sqlite3.connect to record SQL. The checks below must use
# the real one: recording their own EXPLAINs would grow the list being checked.
_REAL_CONNECT = sqlite3.connect


class _Recorder(sqlite3.Connection):
    statements: list = []

    def execute(self, sql, *args):
        _Recorder.statements.append((sql, args[0] if args else ()))
        return super().execute(sql, *args)


@pytest.fixture
def demo_db(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("seed_demo", REPO / "scripts" / "seed_demo.py")
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)
    db = str(tmp_path / "demo.db")
    seed.build(db)

    config_module._config = {
        "servers": {"grandline-prod": {"display_name": "GL", "environment": "production",
                                       "role": "primary", "host": "127.0.0.1", "port": 3306,
                                       "user": "x", "password": "x", "database": "x"}},
        "monitoring_db": {"path": db, "wal_mode": False, "busy_timeout_ms": 5000},
        "agent": {"enabled": False},
    }
    import api.query_helpers as qh
    import config.server_registry as sr
    monkeypatch.setattr(qh, "_reader_conn", None)
    monkeypatch.setattr(sr, "_registry", None)
    reset_connections()

    _Recorder.statements = []
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: _REAL_CONNECT(*a, factory=_Recorder, **k))
    yield db
    reset_connections()


def _full_scans_of_big_tables(db, statements):
    plan_conn = _REAL_CONNECT(db)
    offenders = []
    for sql, params in dict(statements).items():  # one plan per distinct SQL
        if "'now'" not in sql or not any(t in sql for t in BIG_TABLES):
            continue
        try:
            plan = plan_conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
        except sqlite3.Error:
            continue
        for row in plan:
            detail = row[-1]
            m = re.match(r"SCAN (\w+)", detail)
            # "SCAN t USING INDEX idx_digest" counts too: walking a whole index to
            # avoid a GROUP BY sort still reads every row ever collected.
            if m and m.group(1) in BIG_TABLES:
                offenders.append((" ".join(sql.split())[:200], detail))
    return offenders


def test_api_time_windows_use_an_index(demo_db):
    from api.app import create_app
    app = create_app()
    client = TestClient(app)
    digest = _REAL_CONNECT(demo_db).execute(
        "SELECT digest FROM query_digest_snapshots LIMIT 1").fetchone()[0]
    for r in app.routes:
        if "GET" not in getattr(r, "methods", set()) or r.path.startswith(("/docs", "/redoc")):
            continue
        path = r.path.replace("{digest}", digest)
        if "{" in path:
            continue
        client.get(path)

    offenders = _full_scans_of_big_tables(demo_db, _Recorder.statements)
    assert not offenders, "full scans in now-relative windows:\n" + "\n".join(map(str, offenders))


def test_alerting_time_windows_use_an_index(demo_db):
    import alerting.anomaly as anomaly
    import alerting.rules as rules
    for name, fn in inspect.getmembers(rules, inspect.isfunction):
        if name.startswith("evaluate_"):
            try:
                fn({}, "grandline-prod")
            except Exception:
                pass
    anomaly.detect_anomalies("grandline-prod")

    offenders = _full_scans_of_big_tables(demo_db, _Recorder.statements)
    assert not offenders, "full scans in now-relative windows:\n" + "\n".join(map(str, offenders))
