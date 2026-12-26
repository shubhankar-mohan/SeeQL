"""Regressions compare the last hour's average with the baseline's, both
measured from the increases of the cumulative counters.

query_digest_snapshots.avg_time_sec is performance_schema's lifetime average
(total time / executions since the digest was first seen). Every regression
check averaged it over "the last hour" and over "7 days to 1 hour ago", so
both sides were almost the same number for any query with a long history: a
query that went from 10 ms to 100 ms per execution in the last hour moved its
lifetime average from 0.01000 s to 0.01002 s and was never reported.

Each window's average is now (increase in total time) / (increase in
executions) over that window (api/digest_window.py). The history below is a
query with 10 million earlier executions at 10 ms, one week of baseline at
10 ms, and the last hour at 100 ms: a 10x regression that the lifetime
averages hide (they differ by 0.2 %).
"""

import html
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import config as config_module

SID = "srv-1"
NOW = datetime.now(timezone.utc).replace(tzinfo=None)
TEXT = "SELECT * FROM orders WHERE customer_id = ?"


def _ts(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f")


def _snap(conn, digest, minutes_ago, execs, total):
    """One snapshot as performance_schema reports it: cumulative counters
    and the lifetime average."""
    conn.execute(
        "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
        "schema_name, exec_count, total_time_sec, avg_time_sec, rows_examined, rows_sent, "
        "last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (_ts(minutes_ago), SID, digest, TEXT, "shop", execs, total, total / execs,
         execs, execs, _ts(minutes_ago)))


def _history(conn, digest, recent_per_exec, baseline_per_exec=0.01):
    """Lifetime: 10M executions at 10 ms. Then a snapshot every 6 h for a
    week, +1000 executions each at `baseline_per_exec`; then two snapshots in
    the last hour, +1000 executions each at `recent_per_exec`."""
    execs, total = 10_000_000, 100_000.0
    for m in range(7 * 24 * 60 - 30, 120, -360):
        execs, total = execs + 1000, total + 1000 * baseline_per_exec
        _snap(conn, digest, m, execs, total)
    for m in (40, 10):
        execs, total = execs + 1000, total + 1000 * recent_per_exec
        _snap(conn, digest, m, execs, total)
    conn.commit()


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
    _history(conn, "slower", recent_per_exec=0.10)
    _history(conn, "steady", recent_per_exec=0.01)
    yield conn
    sr._registry = None


@pytest.fixture
def client(db):
    from api.app import create_app
    return TestClient(create_app())


def test_lifetime_averages_hide_the_regression(db):
    """The premise: the stored averages barely move."""
    rows = db.execute("SELECT avg_time_sec FROM query_digest_snapshots WHERE digest = 'slower' "
                      "ORDER BY snapshot_time").fetchall()
    assert rows[-1][0] / rows[-3][0] < 1.01


def test_regressions_api(client):
    rows = {r["digest"]: r for r in client.get("/api/v1/queries/regressions").json()}
    assert set(rows) == {"slower"}
    r = rows["slower"]
    assert r["recent_avg"] == pytest.approx(0.10)
    assert r["baseline_avg"] == pytest.approx(0.01)
    assert r["regression_factor"] == pytest.approx(10.0)
    assert r["recent_execs"] == 2000
    assert r["digest_text"] == TEXT


def test_queries_page_flags_the_regression(client):
    page = client.get("/dashboard/queries?range=24h").text
    assert "1 query regression detected" in page
    row = re.search(r'<tr class="severity-red cursor-pointer"[^>]*>(.*?)</tr>', page, re.S)
    assert row and "orders" in row.group(1)


def test_todo_lists_the_regression(client):
    page = html.unescape(client.get("/dashboard/todo").text)
    assert "10.0x regression: 0.0100s -> 0.1000s" in page
    assert "2,000 execs in last hour" in page
    assert page.count("x regression:") == 1


def test_optimize_list_recommends_the_regression(db):
    from api.remediation import get_queries_to_optimize
    recs = {q["digest"]: q["recommendations"] for q in get_queries_to_optimize(SID)}
    assert any("REGRESSION: 10.0x slower than 7-day baseline (0.0100s -> 0.1000s)" in r
               for r in recs["slower"])
    assert not any("REGRESSION" in r for r in recs.get("steady", []))


def test_agent_regressions(db):
    import agent.queries as Q
    rows = {r["digest"]: dict(r) for r in db.execute(Q.QUERY_REGRESSIONS, (SID, SID, 3.0, 0.01))}
    assert set(rows) == {"slower"}
    assert rows["slower"]["regression_factor"] == pytest.approx(10.0)
    assert rows["slower"]["recent_execs"] == 2000
    assert rows["slower"]["digest_text"] == TEXT


def test_alert_rule_fires_on_the_regression(db):
    from alerting.rules import evaluate_query_regression
    alert = evaluate_query_regression({"threshold": 5.0}, SID)
    assert alert is not None
    assert alert.context["digest"] == "slower"
    assert alert.context["factor"] == pytest.approx(10.0)
    assert alert.context["recent_avg"] == pytest.approx(0.10)
    assert alert.context["baseline_avg"] == pytest.approx(0.01)


def test_alert_rule_quiet_without_a_regression(mon_db):
    conn, db_path = mon_db
    config_module._config = {"monitoring_db": {"path": str(db_path)}}
    _history(conn, "steady", recent_per_exec=0.012)
    from alerting.rules import evaluate_query_regression
    assert evaluate_query_regression({"threshold": 5.0}, SID) is None


def test_agent_30_day_trend_is_daily_window_averages(db):
    """Three days at 10 ms, then a day at 50 ms: the daily averages show it;
    the lifetime averages would read ~0.0100 every day."""
    import agent.queries as Q
    execs, total = 10_000_000, 100_000.0
    for m in range(4 * 1440, 0, -120):
        per = 0.05 if m <= 1440 - 60 else 0.01
        execs, total = execs + 500, total + 500 * per
        _snap(db, "trend", m, execs, total)
    db.commit()
    days = [dict(r) for r in db.execute(Q.QUERY_30D_TREND, ("trend", SID))]
    assert days[0]["daily_avg"] == pytest.approx(0.01)
    # The last calendar day is (almost) all slow, wherever midnight falls.
    assert days[-1]["daily_avg"] > 0.04
    assert all(d["daily_avg"] is not None for d in days)


def test_query_trend_api_is_per_interval(client):
    points = client.get("/api/v1/queries/slower/trend?range=24h").json()
    assert points[-1]["avg_time_sec"] == pytest.approx(0.10)
    assert points[-1]["exec_count"] == 1000
    assert points[0]["avg_time_sec"] == pytest.approx(0.01)


def test_regression_sql_reads_snapshots_only_through_indexes(db):
    import agent.queries as Q
    for sql, params in ((Q.QUERY_REGRESSIONS, (SID, SID, 3.0, 0.01)),
                        (Q.QUERY_30D_TREND, ("trend", SID))):
        plan = [r[-1] for r in db.execute("EXPLAIN QUERY PLAN " + sql, params)]
        scans = [p for p in plan if re.match(r"SCAN (query_digest_snapshots|s|p|l)\b", p)]
        assert not scans, scans
        # The text row is one rowid lookup per digest, not a walk of an index.
        assert not [p for p in plan if p.startswith("SEARCH l USING INDEX")], plan
