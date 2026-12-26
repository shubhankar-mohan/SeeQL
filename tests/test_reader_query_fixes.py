"""Behaviour of the reader queries rewritten so their cost no longer grows
with total history (see test_history_does_not_slow_readers.py for the cost
side). Each test pins what the query must still return.
"""

import logging
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import config as config_module
from tests.history_helpers import SERVER, StepCounter, count_steps
from tests.test_time_window_index_use import _REAL_CONNECT, demo_db  # noqa: F401 (fixture)


def _ago(**kw):
    return (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(**kw)).isoformat()


def _ago_utc(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


# --- /dashboard/todo: Table Hotspots ------------------------------------------

def test_table_hotspots_lists_each_table(demo_db):  # noqa: F811
    """SUM() without GROUP BY collapsed every table into one line."""
    conn = _REAL_CONNECT(demo_db)
    conn.execute("DELETE FROM table_io_snapshots")
    ts = _ago(seconds=1)
    for table, io in (("hot_alpha", 9.0), ("hot_beta", 5.0)):
        conn.execute(
            "INSERT INTO table_io_snapshots (snapshot_time, server_id, object_schema, table_name,"
            " count_read, count_write, total_io_sec) VALUES (?, ?, 'shop', ?, 100, 10, ?)",
            (ts, SERVER, table, io))
    conn.commit()
    from api.app import create_app
    html = TestClient(create_app()).get("/dashboard/todo").text
    assert "shop.hot_alpha" in html and "shop.hot_beta" in html


# --- slow log search -----------------------------------------------------------

def _slow(conn, sql, **ago):
    conn.execute("INSERT INTO slow_query_log (snapshot_time, server_id, query_time_sec, sql_text)"
                 " VALUES (?, ?, 3.0, ?)", (_ago(**ago), SERVER, sql))


def test_slow_log_search_covers_recent_hours_only(demo_db):  # noqa: F811
    from agent.tools import _tool_search_slow_log
    conn = _REAL_CONNECT(demo_db)
    _slow(conn, "SELECT zqx_recent", hours=2)
    _slow(conn, "SELECT zqx_3d", days=3)
    _slow(conn, "SELECT zqx_10d", days=10)
    conn.commit()

    def found(**extra):
        out = _tool_search_slow_log({"keyword": "zqx", **extra})
        return {e["sql"].split("_", 1)[1] for e in out["entries"]}, out["hours"]

    assert found() == ({"recent"}, 24)
    assert found(hours=96) == ({"recent", "3d"}, 96)
    assert found(hours=100_000) == ({"recent", "3d"}, 168)   # capped at 7 days


def test_mcp_slow_log_search_passes_hours(demo_db):  # noqa: F811
    from mcp_server.tools.query import _search_slow_log_impl
    conn = _REAL_CONNECT(demo_db)
    _slow(conn, "SELECT zqy_3d", days=3)
    conn.commit()
    assert _search_slow_log_impl("zqy", 10)["match_count"] == 0
    assert _search_slow_log_impl("zqy", 10, hours=96)["match_count"] == 1


# --- unused / redundant indexes: latest snapshot only --------------------------

def _unused(conn, ts, index, table="orders", schema="shop"):
    conn.execute("INSERT INTO unused_index_snapshots (snapshot_time, server_id, object_schema,"
                 " table_name, index_name) VALUES (?, ?, ?, ?, ?)",
                 (ts, SERVER, schema, table, index))


def _redundant(conn, ts, index, table="orders", schema="shop"):
    conn.execute("INSERT INTO redundant_index_snapshots (snapshot_time, server_id, table_schema,"
                 " table_name, redundant_index_name, redundant_index_columns,"
                 " dominant_index_name, dominant_index_columns, sql_drop_index)"
                 " VALUES (?, ?, ?, ?, ?, 'a', 'PRIMARY', 'a,b', 'DROP')",
                 (ts, SERVER, schema, table, index))


@pytest.fixture
def two_index_snapshots(demo_db):  # noqa: F811
    """An index unused (and redundant) a week ago but used now, and one still unused."""
    conn = _REAL_CONNECT(demo_db)
    conn.execute("DELETE FROM unused_index_snapshots")
    conn.execute("DELETE FROM redundant_index_snapshots")
    old, new = _ago(days=7), _ago(seconds=5)
    _unused(conn, old, "idx_used_again")
    _unused(conn, old, "idx_still_unused")
    _unused(conn, new, "idx_still_unused")
    _unused(conn, new, "idx_other_table", table="carts")
    _redundant(conn, old, "idx_dropped_since")
    _redundant(conn, new, "idx_still_redundant")
    conn.commit()
    conn.close()
    return demo_db


def test_mcp_unused_indexes_are_the_current_ones(two_index_snapshots):
    from mcp_server.tools.schema import _list_unused_indexes_impl
    rows = _list_unused_indexes_impl(None, 50)
    assert {r["index_name"] for r in rows} == {"idx_still_unused", "idx_other_table"}


def test_mcp_redundant_indexes_are_the_current_ones(two_index_snapshots):
    from mcp_server.tools.schema import _list_redundant_indexes_impl
    rows = _list_redundant_indexes_impl(None, 50)
    assert {r["redundant_index_name"] for r in rows} == {"idx_still_redundant"}


@pytest.mark.parametrize("schema, expected", [
    (None, {"idx_still_unused"}),
    ("shop", {"idx_still_unused"}),
    ("other_db", set()),
])
def test_correlator_unused_indexes_are_the_current_ones(two_index_snapshots, schema, expected):
    from alerting.correlators.missing_index import _fetch_unused_indexes
    conn = _REAL_CONNECT(two_index_snapshots)
    conn.row_factory = __import__("sqlite3").Row
    assert {r["index_name"] for r in _fetch_unused_indexes(conn, SERVER, schema, "orders")} \
        == expected


@pytest.mark.parametrize("schema, expected", [
    (None, {"idx_still_redundant"}),
    ("shop", {"idx_still_redundant"}),
    ("other_db", set()),
])
def test_correlator_redundant_indexes_are_the_current_ones(two_index_snapshots, schema, expected):
    from alerting.correlators.missing_index import _fetch_redundant_indexes
    conn = _REAL_CONNECT(two_index_snapshots)
    conn.row_factory = __import__("sqlite3").Row
    assert {r["redundant_index_name"]
            for r in _fetch_redundant_indexes(conn, SERVER, schema, "orders")} == expected


# --- incident windows ------------------------------------------------------------

def _window(conn, start, minutes, status="detected"):
    end = (datetime.fromisoformat(start) + timedelta(minutes=minutes)).isoformat()
    cur = conn.execute(
        "INSERT INTO incident_windows (server_id, start_time, end_time, severity,"
        " involved_metrics, event_count, status) VALUES (?, ?, ?, 'warning', '[]', 1, ?)",
        (SERVER, start, end, status))
    return cur.lastrowid, end


def _event(conn, detected_at, incident_id):
    conn.execute(
        "INSERT INTO anomaly_events (detected_at, server_id, metric_name, current_value,"
        " baseline_mean, baseline_stddev, z_score, direction, severity, incident_id)"
        " VALUES (?, ?, 'qps', 1, 1, 1, 3, 'high', 'warning', ?)",
        (detected_at, SERVER, incident_id))


def test_baseline_exclusion_still_covers_the_end_of_a_long_window(demo_db):  # noqa: F811
    """The lookup is now bounded to windows that started at most a day before
    the sample; a sample near the end of a maximal window is still excluded."""
    from alerting.anomaly import _IN_INCIDENT
    conn = _REAL_CONNECT(demo_db)
    conn.execute("DELETE FROM incident_windows")
    start = _ago_utc(hours=5)
    _window(conn, start, minutes=119)
    t0 = datetime.fromisoformat(start).replace(tzinfo=None)
    inside = (t0 + timedelta(minutes=118)).isoformat()
    after = (t0 + timedelta(minutes=121)).isoformat()
    for ts in (inside, after):
        conn.execute("INSERT INTO global_status_snapshots (snapshot_time, server_id,"
                     " variable_name, raw_value) VALUES (?, ?, 'zz_probe', 1)", (ts, SERVER))
    sql = ("SELECT snapshot_time FROM global_status_snapshots WHERE variable_name = 'zz_probe'"
           " AND NOT " + _IN_INCIDENT.format(table="global_status_snapshots",
                                             time_col="global_status_snapshots.snapshot_time"))
    assert [r[0] for r in conn.execute(sql)] == [after]


def test_incident_max_duration_is_capped_at_a_day(monkeypatch):
    import alerting.incidents as incidents
    monkeypatch.setattr(config_module, "_config",
                        {"alerting": {"incident_max_duration_minutes": 5000}})
    assert incidents._max_duration_minutes() == incidents.MAX_WINDOW_MINUTES == 1440


def test_resolving_stale_incidents_does_not_read_every_event(demo_db, monkeypatch):  # noqa: F811
    """After the upgrade every window the old build opened is still 'detected'
    (thousands on a long-running install), and each later event belongs to a later window.
    Resolving them must not read every event once per window."""
    from alerting.incidents import resolve_returned_to_baseline
    conn = _REAL_CONNECT(demo_db)
    conn.execute("DELETE FROM incident_windows")
    conn.execute("DELETE FROM anomaly_events")
    t0 = datetime.now(timezone.utc) - timedelta(days=60)
    ids = []
    for i in range(300):
        start = (t0 + timedelta(hours=3 * i)).isoformat()
        wid, end = _window(conn, start, minutes=30)
        _event(conn, start, wid)
        _event(conn, end, wid)
        ids.append(wid)
    conn.commit()

    def work():
        conn.execute("UPDATE incident_windows SET status = 'detected'")
        conn.commit()
        StepCounter.ticks = 0
        resolved = resolve_returned_to_baseline(SERVER)
        assert sorted(resolved) == ids
        return StepCounter.ticks

    count_steps(monkeypatch)
    before = work()
    # 20k more events, each in some other (later) incident.
    conn.executemany(
        "INSERT INTO anomaly_events (detected_at, server_id, metric_name, current_value,"
        " baseline_mean, baseline_stddev, z_score, direction, severity, incident_id)"
        " VALUES (?, ?, 'qps', 1, 1, 1, 3, 'high', 'warning', 999999)",
        [((t0 + timedelta(minutes=i)).isoformat(), SERVER) for i in range(20_000)])
    conn.commit()
    assert work() <= before + 20


@pytest.mark.parametrize("newer_event_of, stays_open", [
    ("this incident", True),
    ("no incident yet", True),       # not grouped yet: may still extend it
    ("another incident", False),     # P1-8: must not pin this one open
])
def test_resolve_after_quiet_period(demo_db, newer_event_of, stays_open):  # noqa: F811
    from alerting.incidents import resolve_returned_to_baseline
    conn = _REAL_CONNECT(demo_db)
    conn.execute("DELETE FROM incident_windows")
    conn.execute("DELETE FROM anomaly_events")
    wid, end = _window(conn, _ago_utc(hours=3), minutes=30)
    owner = {"this incident": wid, "no incident yet": None, "another incident": 999999}
    _event(conn, (datetime.fromisoformat(end) + timedelta(minutes=5)).isoformat(),
           owner[newer_event_of])
    conn.commit()
    assert resolve_returned_to_baseline(SERVER) == ([] if stays_open else [wid])


# --- phase 3 high-CPU clearance --------------------------------------------------

def test_cpu_clearance_ignores_a_stale_reading(demo_db):  # noqa: F811
    from alerting.phase3 import _cleared_high_cpu
    conn = _REAL_CONNECT(demo_db)
    conn.execute("DELETE FROM gcp_metric_snapshots")
    conn.execute("INSERT INTO gcp_metric_snapshots (snapshot_time, server_id, metric_name,"
                 " metric_type, value) VALUES (?, ?, 'cpu_utilization', 'gauge', 0.1)",
                 (_ago(hours=2), SERVER))
    conn.commit()
    assert _cleared_high_cpu(SERVER, {"cpu_pct": 0.5}) is False
    conn.execute("INSERT INTO gcp_metric_snapshots (snapshot_time, server_id, metric_name,"
                 " metric_type, value) VALUES (?, ?, 'cpu_utilization', 'gauge', 0.1)",
                 (_ago(minutes=1), SERVER))
    conn.commit()
    assert _cleared_high_cpu(SERVER, {"cpu_pct": 0.5}) is True


# --- retention config ---------------------------------------------------------------

def test_misplaced_retention_keys_are_reported(caplog):
    from storage.retention import _warn_ignored_retention_keys
    with caplog.at_level(logging.WARNING, logger="storage.retention"):
        _warn_ignored_retention_keys({"days": 90, "processlist_snapshots": 7,
                                      "overrides": {"processlist_snapshot": 7}})
    text = caplog.text
    assert "processlist_snapshots" in text and "retention.overrides" in text
    assert "processlist_snapshot'" in text   # the misspelt table name


def test_shipped_settings_have_no_ignored_retention_keys():
    import pathlib

    import yaml

    from storage.retention import _RETENTION_KEYS, RETENTION_TABLES
    cfg = yaml.safe_load((pathlib.Path(__file__).parent.parent / "config" / "settings.yaml")
                         .read_text())["retention"]
    assert set(cfg) <= _RETENTION_KEYS
    assert set(cfg.get("overrides") or {}) <= set(RETENTION_TABLES)
