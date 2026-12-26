"""Old history must not make a dashboard page or API endpoint do more work.

With months of history `/dashboard/todo` and `/api/v1/state-report` took
minutes, because some queries read every row ever collected: a COUNT(*) used as a "has any data" check, a LIKE over every
saved EXPLAIN plan, a "last 7 days" sum with no time bound.

Work is measured in SQLite VM steps, not seconds, so this is deterministic.
Every table with a time column gets old rows, incident windows included: the
anomaly baseline's incident lookup read all of them for every sample.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.history_helpers import (
    ALLOWED_EXTRA_TICKS,
    StepCounter,
    add_history_to_every_table,
    count_steps,
)
from tests.test_time_window_index_use import _REAL_CONNECT, demo_db  # noqa: F401 (fixture)


@pytest.fixture
def counted_app(demo_db, monkeypatch):  # noqa: F811
    count_steps(monkeypatch)
    from api.app import create_app
    return demo_db, create_app()


def _work_per_endpoint(app, digest):
    from alerting.anomaly import _clear_cache
    client = TestClient(app)
    work = {}
    for r in app.routes:
        if "GET" not in getattr(r, "methods", set()) or r.path.startswith(("/docs", "/redoc")):
            continue
        path = r.path.replace("{digest}", digest).replace("{investigation_id}", "1")
        assert "{" not in path, f"no test value for a parameter of {r.path}"
        _clear_cache()
        StepCounter.ticks = 0
        client.get(path)
        work[path] = StepCounter.ticks
    return work


def test_old_history_does_not_add_work(counted_app):
    db, app = counted_app
    conn = _REAL_CONNECT(db)
    digest = conn.execute("SELECT digest FROM query_digest_snapshots LIMIT 1").fetchone()[0]
    conn.close()

    before = _work_per_endpoint(app, digest)
    add_history_to_every_table(db)
    after = _work_per_endpoint(app, digest)

    slower = {p: (before[p], after[p]) for p in before
              if after[p] > before[p] + ALLOWED_EXTRA_TICKS}
    assert not slower, "old history added work (k steps before, after):\n" + "\n".join(
        f"{p}: {b} -> {a}" for p, (b, a) in sorted(slower.items(), key=lambda x: -x[1][1]))


def _insert_digest(conn, digest, days_ago, execs=1, total=1e9):
    ts = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days_ago)).isoformat()
    conn.execute(
        "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
        "exec_count, avg_time_sec, total_time_sec, rows_examined, rows_sent, full_scans) "
        "VALUES (?, 'grandline-prod', ?, 'SELECT * FROM t WHERE a = ?', ?, 2.0, ?, 5000, 1, 1)",
        (ts, digest, execs, total))
    conn.commit()


def test_seven_day_frequency_excludes_older_rows(demo_db):  # noqa: F811
    """Counters are cumulative: the 40-day-old snapshot is only the baseline
    for the first one in the 7 days, its 5000 executions are not counted."""
    from api.remediation import get_queries_to_optimize
    conn = _REAL_CONNECT(demo_db)
    _insert_digest(conn, "freq", days_ago=0.01, execs=5110, total=3e9)
    _insert_digest(conn, "freq", days_ago=3, execs=5100, total=2e9)
    _insert_digest(conn, "freq", days_ago=40, execs=5000, total=1e9)

    q = next(q for q in get_queries_to_optimize() if q["digest"] == "freq")
    assert (q["freq_1h"], q["freq_24h"], q["freq_7d"]) == (10, 10, 110)


def test_new_fingerprints_are_only_digests_never_seen_before(demo_db):  # noqa: F811
    import agent.queries as Q
    conn = _REAL_CONNECT(demo_db)
    _insert_digest(conn, "brand-new", days_ago=0.01)
    _insert_digest(conn, "known", days_ago=0.01)
    _insert_digest(conn, "known", days_ago=80)
    sid = "grandline-prod"
    found = {r[0] for r in conn.execute(Q.NEW_QUERY_FINGERPRINTS, (sid, sid))}
    assert "brand-new" in found and "known" not in found


def test_unknown_table_schema_lookup_does_not_read_history(counted_app):
    from api.remediation import _guess_schema
    db, _ = counted_app
    add_history_to_every_table(db)
    StepCounter.ticks = 0
    assert _guess_schema("no_such_table") == ""
    assert StepCounter.ticks < ALLOWED_EXTRA_TICKS


def test_has_data_checks_do_not_count_every_row():
    """COUNT(*) reads the whole index (seconds on a large DB) but takes few VM steps, so
    the work test above cannot see it. Use SELECT EXISTS(SELECT 1 FROM t)."""
    import pathlib
    import re
    src = (pathlib.Path(__file__).parent.parent / "api" / "dashboard_routes.py").read_text()
    assert not re.findall(r"SELECT COUNT\(\*\)[^\"]*FROM \w+\"", src)


@pytest.mark.parametrize("path", ["/dashboard", "/dashboard/partials/active-alerts"])
def test_zero_data_state_still_detected(counted_app, path):
    db, app = counted_app
    client = TestClient(app)
    with_data = client.get(path).text
    conn = _REAL_CONNECT(db)
    conn.execute("DELETE FROM query_digest_snapshots")
    conn.commit()
    assert client.get(path).text != with_data
