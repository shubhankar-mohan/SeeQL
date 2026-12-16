"""Old history must not make a dashboard page or API endpoint do more work.

On a 5.5-month production DB `/dashboard/todo` took 125 s and
`/api/v1/state-report` 103 s, because some queries read every row ever
collected: a COUNT(*) used as a "has any data" check, a LIKE over every
saved EXPLAIN plan, a "last 7 days" sum with no time bound.

Work is measured in SQLite VM steps, not seconds, so this is deterministic.
"""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.test_time_window_index_use import _REAL_CONNECT, demo_db  # noqa: F401 (fixture)

STEPS_PER_TICK = 1000
OLD_ROWS = 20_000
TIME_COLS = {
    "query_digest_snapshots": "snapshot_time",
    "global_status_snapshots": "snapshot_time",
    "processlist_snapshots": "snapshot_time",
    "transaction_snapshots": "snapshot_time",
    "table_io_snapshots": "snapshot_time",
    "wait_event_snapshots": "snapshot_time",
    "schema_snapshots": "snapshot_time",
    "unused_index_snapshots": "snapshot_time",
    "redundant_index_snapshots": "snapshot_time",
    "slow_query_log": "snapshot_time",
    "lock_wait_snapshots": "snapshot_time",
    "explain_captures": "captured_at",
}


class _StepCounter(sqlite3.Connection):
    ticks = 0

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.set_progress_handler(self._tick, STEPS_PER_TICK)

    @staticmethod
    def _tick():
        _StepCounter.ticks += 1
        return 0


def _add_old_history(db):
    """Copy existing rows to 60-100 days ago: beyond every window in use."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    conn = _REAL_CONNECT(db)
    for table, ts_col in TIME_COLS.items():
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})") if r[1] != "id"]
        sample = conn.execute(f"SELECT {','.join(cols)} FROM {table} LIMIT 200").fetchall()
        if not sample:
            continue
        ts_i = cols.index(ts_col)

        def rows():
            for i in range(OLD_ROWS):
                row = list(sample[i % len(sample)])
                row[ts_i] = (now - timedelta(days=100 - 40 * i / OLD_ROWS)).isoformat()
                yield row

        conn.executemany(
            f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", rows())
    conn.commit()
    conn.close()


@pytest.fixture
def counted_app(demo_db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: _REAL_CONNECT(*a, factory=_StepCounter, **k))
    from api.app import create_app
    return demo_db, create_app()


def _work_per_endpoint(app, digest):
    from alerting.anomaly import _clear_cache
    client = TestClient(app)
    work = {}
    for r in app.routes:
        if "GET" not in getattr(r, "methods", set()) or r.path.startswith(("/docs", "/redoc")):
            continue
        path = r.path.replace("{digest}", digest)
        if "{" in path:
            continue
        _clear_cache()
        _StepCounter.ticks = 0
        client.get(path)
        work[path] = _StepCounter.ticks
    return work


def test_old_history_does_not_add_work(counted_app):
    db, app = counted_app
    conn = _REAL_CONNECT(db)
    digest = conn.execute("SELECT digest FROM query_digest_snapshots LIMIT 1").fetchone()[0]
    conn.close()

    before = _work_per_endpoint(app, digest)
    _add_old_history(db)
    after = _work_per_endpoint(app, digest)

    # One full scan of OLD_ROWS rows costs well over 20k steps (20 ticks).
    slower = {p: (before[p], after[p]) for p in before if after[p] > before[p] + 20}
    assert not slower, "old history added work (k steps before, after):\n" + "\n".join(
        f"{p}: {b} -> {a}" for p, (b, a) in sorted(slower.items(), key=lambda x: -x[1][1]))


def _insert_digest(conn, digest, days_ago, execs=1):
    ts = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days_ago)).isoformat()
    conn.execute(
        "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
        "exec_count, avg_time_sec, total_time_sec, rows_examined, rows_sent, full_scans) "
        "VALUES (?, 'grandline-prod', ?, 'SELECT * FROM t WHERE a = ?', ?, 2.0, 1e9, 5000, 1, 1)",
        (ts, digest, execs))
    conn.commit()


def test_seven_day_frequency_excludes_older_rows(demo_db):  # noqa: F811
    from api.remediation import get_queries_to_optimize
    conn = _REAL_CONNECT(demo_db)
    _insert_digest(conn, "freq", days_ago=0.01, execs=10)
    _insert_digest(conn, "freq", days_ago=3, execs=100)
    _insert_digest(conn, "freq", days_ago=40, execs=5000)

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
    _add_old_history(db)
    _StepCounter.ticks = 0
    assert _guess_schema("no_such_table") == ""
    assert _StepCounter.ticks < 20


def test_has_data_checks_do_not_count_every_row():
    """COUNT(*) reads the whole index (9 s on prod) but takes few VM steps, so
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
