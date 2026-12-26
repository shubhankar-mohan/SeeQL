"""Window values of performance_schema's cumulative digest counters.

query_digest_snapshots.exec_count, total_time_sec, rows_examined, ... are
totals since the digest was first seen. Readers SUMmed them over a window,
multiplying each by the number of snapshots: three snapshots at 1,000,000 /
1,000,100 / 1,000,200 executions showed as 3,000,300 instead of 200.

Every reader now adds up the increases between consecutive snapshots of a
series (the first one in the window compared with the last one before it; a
decrease is a reset and counts the new value), and avg time is the increase
in total time over the increase in executions. See api/digest_window.py.
"""

import html
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import config as config_module

SID = "srv-1"
NOW = datetime.now(timezone.utc).replace(tzinfo=None)


def _ts(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f")


def _series(conn, digest, points, schema="shop", text=None, avg=None, server=SID):
    """points: [(minutes_ago, exec_count, total_time_sec, rows_examined, rows_sent,
    full_scans, no_index_used)], cumulative as performance_schema reports them."""
    for m, execs, total, exam, sent, scans, noidx in points:
        conn.execute(
            "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
            "schema_name, exec_count, total_time_sec, avg_time_sec, max_time_sec, rows_examined, "
            "rows_sent, full_scans, no_index_used, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_ts(m), server, digest, text or f"SELECT * FROM orders WHERE {digest}_col = ?",
             schema, execs, total, avg if avg is not None else total / max(execs, 1), 0.5,
             exam, sent, scans, noidx, _ts(m)))
    conn.commit()


# One snapshot before the 1h window, five in it, with a counter reset (a
# server restart) between the 3rd and 4th: increases 100+100+100+50+100.
CUM = [
    (70, 1_000_000, 1000.0, 50_000_000, 1_000_000, 900_000, 900_000),
    (50, 1_000_100, 1001.0, 50_010_000, 1_000_100, 900_100, 900_100),
    (40, 1_000_200, 1002.0, 50_020_000, 1_000_200, 900_200, 900_200),
    (30, 1_000_300, 1003.0, 50_030_000, 1_000_300, 900_300, 900_300),
    (20, 50, 0.5, 5_000, 50, 50, 50),       # reset: the new value is the increase
    (10, 150, 1.5, 15_000, 150, 150, 150),
]
EXECS, TOTAL, EXAM, SENT, SCANS = 450, 4.5, 45_000, 450, 450


@pytest.fixture
def db(mon_db):
    conn, db_path = mon_db
    config_module._config = {
        "servers": {SID: {"display_name": "S1", "environment": "production", "role": "primary",
                          "host": "127.0.0.1", "port": 3306, "user": "x", "password": "x",
                          "database": "x"}},
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "agent": {"enabled": False},
    }
    import config.server_registry as sr
    sr._registry = None
    yield conn
    sr._registry = None


@pytest.fixture
def client(db):
    from api.app import create_app
    return TestClient(create_app())


def _top(client, **q):
    qs = "&".join(f"{k}={v}" for k, v in {"range": "1h", **q}.items())
    return {r["digest"]: r for r in client.get(f"/api/v1/queries/top?{qs}").json()}


def test_top_queries_add_up_increases_not_snapshots(client, db):
    _series(db, "cum", CUM)
    r = _top(client)["cum"]
    assert r["exec_count"] == EXECS
    assert r["total_time_sec"] == pytest.approx(TOTAL)
    assert r["avg_time_sec"] == pytest.approx(TOTAL / EXECS)
    assert (r["rows_examined"], r["rows_sent"], r["full_scans"], r["no_index_used"]) == (
        EXAM, SENT, SCANS, SCANS)
    assert r["digest_text"].startswith("SELECT * FROM orders")
    assert r["schema_name"] == "shop"


def test_first_snapshot_ever_adds_nothing_but_a_prior_one_counts(client, db):
    _series(db, "lonely", [(5, 1_000_000, 50.0, 10, 10, 0, 0)])
    _series(db, "pair", [(90, 1_000_000, 50.0, 10, 10, 0, 0), (5, 1_000_040, 52.0, 50, 50, 0, 0)])
    top = _top(client)
    assert top["lonely"]["exec_count"] == 0
    assert top["lonely"]["avg_time_sec"] is None
    assert top["pair"]["exec_count"] == 40
    assert top["pair"]["avg_time_sec"] == pytest.approx(2.0 / 40)


def test_series_in_two_schemas_are_not_mixed(client, db):
    """performance_schema keys digests by (schema, digest): two series, each
    increasing on its own, must not read as resets of each other."""
    _series(db, "both", [(50, 1000, 1.0, 0, 0, 0, 0), (30, 1010, 1.1, 0, 0, 0, 0),
                         (10, 1020, 1.2, 0, 0, 0, 0)], schema="a")
    _series(db, "both", [(45, 10, 0.1, 0, 0, 0, 0), (25, 15, 0.2, 0, 0, 0, 0),
                         (5, 20, 0.3, 0, 0, 0, 0)], schema="b")
    assert _top(client)["both"]["exec_count"] == 20 + 10


def test_top_queries_sort_and_filters_use_window_values(client, db):
    _series(db, "cum", CUM)
    # Huge lifetime totals, few executions in the window.
    _series(db, "old", [(55, 9_000_000, 90_000.0, 0, 0, 0, 0), (15, 9_000_001, 90_000.5, 0, 0, 0, 0)])
    order = list(_top(client, sort="exec_count"))
    assert order.index("cum") < order.index("old")
    assert list(_top(client, schema="nope")) == []
    assert list(_top(client, table="cum_col")) == ["cum"]
    assert _top(client, sort="total_time_sec")["old"]["total_time_sec"] == pytest.approx(0.5)


def test_queries_page_shows_window_values(client, db):
    _series(db, "cum", CUM)
    page = client.get("/dashboard/queries?range=1h").text
    cells = re.findall(r'<td class="px-4 py-3 text-right font-heading">([^<]*)</td>', page)
    assert "450" in cells
    assert "3,000,800" not in cells  # the sum of the five in-window snapshots


def test_query_detail_shows_window_values(client, db):
    _series(db, "cum", CUM)
    page = html.unescape(client.get("/dashboard/partials/query-detail/cum").text)
    assert re.search(r"Total execs: <strong[^>]*>450</strong>", page)
    assert re.search(r"Rows examined: <strong[^>]*>45,000</strong>", page)


def test_frequency_is_hourly_increases(client, db):
    _series(db, "cum", CUM)
    rows = client.get("/api/v1/queries/cum/frequency?range=24h").json()
    assert sum(r["execs"] for r in rows) == EXECS
    assert all(r["avg_time"] is None or r["avg_time"] < 1 for r in rows)


def _regressing(db):
    # Baseline (1h-7d ago) runs at 0.01 s; the last hour at 0.05 s.
    _series(db, "reg", [(600, 1_000_000, 10_000.0, 0, 0, 0, 0),
                        (300, 1_000_100, 10_001.0, 0, 0, 0, 0),
                        (30, 1_000_200, 10_006.0, 0, 0, 0, 0),
                        (10, 1_000_400, 10_016.0, 0, 0, 0, 0)])


def test_regression_api_recent_execs(client, db):
    _regressing(db)
    rows = {r["digest"]: r for r in client.get("/api/v1/queries/regressions").json()}
    assert rows["reg"]["recent_execs"] == 300


def test_todo_regression_frequency(client, db):
    _regressing(db)
    page = client.get("/dashboard/todo").text
    assert "300 execs in last hour" in page


def test_agent_regressions_recent_execs(db):
    import agent.queries as Q
    _regressing(db)
    rows = [dict(r) for r in db.execute(Q.QUERY_REGRESSIONS, (SID, SID, 3.0, 0.01))]
    assert [r["recent_execs"] for r in rows if r["digest"] == "reg"] == [300]


def _day_series(digest, per_step, steps, start_minutes, total_per_exec=0.01):
    """Cumulative snapshots every 30 min from start_minutes ago to now."""
    out, execs = [], 0
    for i in range(steps):
        execs += per_step
        out.append((start_minutes - 30 * i, 5_000_000 + execs, 1.0 + execs * total_per_exec,
                    (5_000_000 + execs) * 1000, 5_000_000 + execs, 5_000_000 + execs, 0))
    return out


def test_optimize_list_and_frequency_use_increases(db):
    from api.remediation import get_queries_to_optimize
    # 24h window: 47 steps of 10 executions after the first snapshot ever.
    _series(db, "opt", _day_series("opt", 10, 48, 48 * 30 - 15),
            text="SELECT * FROM orders WHERE customer_id = ?")
    q = next(q for q in get_queries_to_optimize() if q["digest"] == "opt")
    in_24h = 10 * sum(1 for i in range(1, 48) if (48 * 30 - 15) - 30 * i <= 24 * 60)
    assert q["exec_count"] == in_24h
    assert q["rows_examined"] == in_24h * 1000
    assert q["avg_time"] == pytest.approx(0.01)
    assert (q["freq_1h"], q["freq_24h"], q["freq_7d"]) == (20, in_24h, 470)


def test_index_suggestions_use_increases(db):
    from api.remediation import suggest_indexes
    _series(db, "sug", _day_series("sug", 10, 10, 9 * 30 + 5),
            text="SELECT * FROM orders WHERE customer_id = ?")
    s = next(s for s in suggest_indexes() if s["query_digest"] == "sug")
    assert s["exec_count"] == 90
    assert s["rows_examined"] == 90 * 1000 and s["rows_sent"] == 90
    assert "900,000" not in s["impact"] and "90 execs" in s["impact"]


def test_window_sql_reads_snapshots_only_through_indexes(db):
    """Cost must follow the window, not the history: every read of
    query_digest_snapshots (aliases s/p/l included) is an index SEARCH."""
    import agent.queries as Q
    from api.digest_window import increases, latest_in_window, window_totals
    c2 = ["exec_count", "total_time_sec"]
    week = "strftime('%Y-%m-%dT%H:%M:%f', 'now', '-7 days')"
    named = {"start": "2026-01-01", "end": "2026-02-01", "sid": SID, "digest": "d"}
    cases = [
        (window_totals(c2, ":start", ":end"), named),
        (window_totals(c2, ":start", ":end", "AND server_id = :sid"), named),
        (f"SELECT * FROM ({increases(c2, ':start', ':end', where='AND digest = :digest')})", named),
        (f"SELECT * FROM ({increases(c2, week, where='AND digest = ?')})", ("d",)),
        (f"SELECT {latest_in_window(':digest', ':start', ':end')}", named),
        (Q.QUERY_REGRESSIONS, (SID, SID, 3.0, 0.01)),
    ]
    for sql, params in cases:
        plan = [r[-1] for r in db.execute("EXPLAIN QUERY PLAN " + sql, params)]
        scans = [p for p in plan if re.match(r"SCAN (query_digest_snapshots|s|p|l)\b", p)]
        assert not scans, (scans, " ".join(sql.split())[:200])
