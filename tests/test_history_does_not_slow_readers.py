"""Old history must not make the background readers do more work either.

test_history_does_not_slow_pages.py covers the HTTP routes. The same SQLite
file is also read by the agent (its snapshot tools), the MCP sidecar, the
alert rules, anomaly detection, incident windows and the missing-index
correlator. Production keeps tens of millions of rows over 90 days, so a reader that walks
all of it stalls the agent and the sidecar the way the dashboard stalled.

Each reader's work is measured in SQLite VM steps before and after copying
rows to 60-100 days ago in EVERY table with a time column (rows are made up
for tables the demo DB leaves empty), so a table added later is covered too.
"""

import inspect
from datetime import datetime, timedelta, timezone
from functools import partial

from tests.history_helpers import (
    ALLOWED_EXTRA_TICKS,
    SERVER,
    StepCounter,
    add_history_to_every_table,
    count_steps,
)
from tests.test_time_window_index_use import _REAL_CONNECT, demo_db  # noqa: F401 (fixture)

# Readers of a whole table that holds one row per incident or per
# investigation (3,243 and 1 rows in production after half a year): reading
# it all is cheap and they need every row. The sweep runs once, at startup.
WHOLE_SMALL_TABLE = {"mcp list_incidents", "mcp list_investigations",
                     "sweep_stale_investigations"}


def _readers(conn):
    import agent.tools as agent_tools
    import alerting.anomaly as anomaly
    import alerting.incidents as incidents
    import alerting.phase3 as phase3
    import alerting.rules as rules
    from alerting.correlators.missing_index import correlate_missing_index
    from mcp_server.tools import correlators as m_corr
    from mcp_server.tools import incidents as m_inc
    from mcp_server.tools import investigations as m_inv
    from mcp_server.tools import query as m_query
    from mcp_server.tools import schema as m_schema
    from mcp_server.tools import state as m_state

    digest = conn.execute("SELECT digest FROM query_digest_snapshots LIMIT 1").fetchone()[0]
    schema, table = conn.execute(
        "SELECT table_schema, table_name FROM schema_snapshots LIMIT 1").fetchone()
    now = datetime.now(timezone.utc)
    hour_ago = (now - timedelta(hours=1)).isoformat()

    r = {
        "agent run_explain": partial(agent_tools.execute_tool, "run_explain", {"digest": digest}),
        "agent get_table_schema": partial(agent_tools.execute_tool, "get_table_schema",
                                          {"schema_name": schema, "table_name": table}),
        "agent get_query_history": partial(agent_tools.execute_tool, "get_query_history",
                                           {"digest": digest, "days": 7}),
        "agent get_lock_graph": partial(agent_tools.execute_tool, "get_lock_graph", {}),
        "agent search_slow_log": partial(agent_tools.execute_tool, "search_slow_log",
                                         {"keyword": "SELECT", "limit": 10}),
        "agent get_recent_analyses": partial(agent_tools.execute_tool, "get_recent_analyses",
                                             {"hours": 24, "limit": 10}),
        "mcp query_history": partial(m_query._query_history_impl, digest, 7),
        "mcp run_explain": partial(m_query._run_explain_impl, digest),
        "mcp search_slow_log": partial(m_query._search_slow_log_impl, "SELECT", 10),
        "mcp recent_analyses": partial(m_query._recent_analyses_impl, 24, 10),
        "mcp table_schema": partial(m_schema._get_table_schema_impl, schema, table, None),
        "mcp unused_indexes": partial(m_schema._list_unused_indexes_impl, None, 20),
        "mcp redundant_indexes": partial(m_schema._list_redundant_indexes_impl, None, 20),
        "mcp recent_ddl": partial(m_schema._recent_ddl_impl, 24, None, 20),
        "mcp lock_graph": m_schema._lock_graph_impl,
        "mcp list_servers": m_state._list_servers_impl,
        "mcp state_report": partial(m_state._state_report_impl, None),
        "mcp list_incidents": partial(m_inc._list_incidents_impl, None, None, 20),
        "mcp list_investigations": partial(m_inv._list_investigations_impl, None, None, 20),
        "mcp missing_index": partial(m_corr._find_missing_index_impl, None, None, None, None, 5),
        "correlate_missing_index": partial(correlate_missing_index, SERVER, hour_ago,
                                           now.isoformat()),
        "detect_anomalies": partial(anomaly.detect_anomalies, SERVER),
        "incidents.update_windows": partial(incidents.update_windows, SERVER),
        "phase3 cleared_high_cpu": partial(phase3._cleared_high_cpu, SERVER, {}),
        "phase3 cleared_threads": partial(phase3._cleared_threads, None, SERVER),
        "phase3 cleared_deadlock": partial(phase3._cleared_deadlock, SERVER, 0),
        "phase3 index_delta": partial(phase3._sqlite_index_delta, SERVER, [digest]),
        "sweep_stale_investigations": phase3.sweep_stale_investigations,
    }
    for metric in ("total_time_sec", "avg_time_sec", "exec_count", "rows_examined", "ratio"):
        r[f"mcp top_queries {metric}"] = partial(m_query._top_queries_impl, metric, None, 10)
    for name, fn in inspect.getmembers(rules, inspect.isfunction):
        if name.startswith("evaluate_"):
            r[f"rule {name}"] = partial(fn, {}, SERVER)
    return r


def _work(readers):
    from alerting.anomaly import _clear_cache
    work, errors = {}, {}
    for name, fn in readers.items():
        _clear_cache()  # a cached detection would hide the work in either round
        StepCounter.ticks = 0
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - reported below, not swallowed
            errors[name] = f"{type(e).__name__}: {e}"
        work[name] = StepCounter.ticks
    return work, errors


def test_old_history_does_not_add_work_to_background_readers(demo_db, monkeypatch):  # noqa: F811
    count_steps(monkeypatch)
    conn = _REAL_CONNECT(demo_db)
    readers = _readers(conn)
    conn.close()

    _work(readers)  # warm-up: lazy imports, first-use schema checks
    before, errors = _work(readers)
    assert not errors, "readers failed on the demo DB:\n" + "\n".join(
        f"{k}: {v}" for k, v in errors.items())

    covered = add_history_to_every_table(demo_db)
    assert {"query_digest_snapshots", "innodb_metric_snapshots", "metadata_lock_snapshots",
            "agent_analyses", "incident_windows"} <= set(covered)

    after, errors = _work(readers)
    assert not errors, "readers failed with old history:\n" + "\n".join(
        f"{k}: {v}" for k, v in errors.items())
    slower = {n: (before[n], after[n]) for n in readers
              if n not in WHOLE_SMALL_TABLE and after[n] > before[n] + ALLOWED_EXTRA_TICKS}
    assert not slower, "old history added work (k VM steps before -> after):\n" + "\n".join(
        f"{n}: {b} -> {a}" for n, (b, a) in sorted(slower.items(), key=lambda x: -x[1][1]))
