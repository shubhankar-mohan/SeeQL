"""JSON API endpoints for dashboard charts and data tables."""

import logging
import math
from datetime import datetime

from fastapi import APIRouter, Query as QueryParam
from api.digest_window import increases, latest_in_window, regressions, window_totals
from api.query_helpers import (
    cached_read, cached_window_read, parse_time_range, query_rows, query_single,
    resolve_server_id,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["dashboard-api"])


def _sf(server: str | None) -> str:
    """Build a server_id SQL filter clause."""
    return "AND server_id = ?" if server else ""


def _sp(server: str | None, *other_params) -> tuple:
    """Build params tuple, prepending server_id if present."""
    if server:
        return (server,) + tuple(other_params)
    return tuple(other_params)


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

_TOP_COUNTERS = ("exec_count", "total_time_sec", "rows_examined", "rows_sent", "full_scans",
                 "no_index_used", "tmp_tables", "tmp_disk_tables")


@router.get("/queries/top",
    summary="Top-N queries by metric",
    tags=["queries"])
def queries_top(
    range: str = QueryParam(default="24h", description="Preset: 1h/6h/24h/7d/30d"),
    from_ts: str = QueryParam(default=None, alias="from", description="Custom start (ISO8601)"),
    to_ts: str = QueryParam(default=None, alias="to", description="Custom end (ISO8601)"),
    sort: str = QueryParam(default="total_time_sec"),
    limit: int = QueryParam(default=20, le=100),
    server: str = QueryParam(default=None),
    schema: str = QueryParam(default=None, description="Filter by schema_name"),
    table: str = QueryParam(default=None, description="Filter by table name (LIKE on digest_text)"),
):
    """
    Top-N queries in the time range, grouped by digest, sorted by metric.

    The `from`/`to` params override `range` for custom windows. `schema` and
    `table` filter the results; `table` uses LIKE on `digest_text` and is
    best-effort (digest texts don't carry structured table info).
    """
    server = resolve_server_id(server)
    start, end = parse_time_range(range, from_ts, to_ts)
    allowed_sorts = {
        "total_time_sec", "avg_time_sec", "exec_count",
        "rows_examined", "full_scans", "no_index_used",
    }
    sort_col = sort if sort in allowed_sorts else "total_time_sec"

    # Window values from cumulative counters: see api/digest_window.py.
    params: dict = {"start": start, "end": end, "limit": limit}
    where = ""
    if server:
        where += " AND server_id = :sid"
        params["sid"] = server
    if schema:
        where += " AND schema_name = :schema"
        params["schema"] = schema
    if table:
        where += " AND digest_text LIKE :table"
        params["table"] = f"%{table}%"

    sql = f"""
        WITH agg AS ({window_totals(_TOP_COUNTERS, ":start", ":end", where)})
        SELECT a.digest, l.digest_text, l.schema_name,
               a.exec_count, a.total_time_sec, a.avg_time_sec, a.max_time_sec,
               a.rows_examined, a.rows_sent, a.full_scans, a.no_index_used,
               a.tmp_tables, a.tmp_disk_tables, l.last_seen
        FROM (SELECT * FROM agg ORDER BY {sort_col} DESC, digest LIMIT :limit) a
        JOIN query_digest_snapshots l ON l.id = {latest_in_window(
            "a.digest", ":start", ":end", "AND +server_id = :sid" if server else "")}
        ORDER BY a.{sort_col} DESC, a.digest
    """
    key = {"range": range, "from": from_ts, "to": to_ts, "sort": sort_col, "limit": limit,
           "server": server, "schema": schema, "table": table}
    return cached_window_read("queries_top", start, end, key, lambda: query_rows(sql, params))


@router.get("/queries/{digest}/trend")
def query_trend(
    digest: str,
    range: str = QueryParam(default="24h"),
    server: str = QueryParam(default=None),
):
    """Latency trend for a specific query digest: per snapshot, the
    executions, time and rows since the previous snapshot, and their
    average time (not the stored lifetime average; api/digest_window.py)."""
    server = resolve_server_id(server)
    start, end = parse_time_range(range)
    counters = ["exec_count", "total_time_sec", "rows_examined", "rows_sent"]
    sql = f"""
        SELECT snapshot_time,
               SUM(d_total_time_sec) / NULLIF(SUM(d_exec_count), 0) AS avg_time_sec,
               SUM(d_exec_count) AS exec_count, SUM(d_total_time_sec) AS total_time_sec,
               SUM(d_rows_examined) AS rows_examined, SUM(d_rows_sent) AS rows_sent
        FROM ({increases(counters, ":start", ":end",
                         where="AND digest = :digest AND +server_id = :sid")})
        GROUP BY snapshot_time
        ORDER BY snapshot_time ASC
    """
    return query_rows(sql, {"digest": digest, "start": start, "end": end, "sid": server})


@router.get("/queries/{digest}/explain")
def query_explain(digest: str, server: str = QueryParam(default=None)):
    """Latest EXPLAIN capture for a query digest."""
    server = resolve_server_id(server)
    # +server_id keeps SQLite on the (digest, captured_at) index; on the
    # server_id one it walks back through history until the digest turns up.
    sql = f"""
        SELECT captured_at, digest_text, schema_name, explain_json,
               total_time_sec, avg_time_sec, exec_count
        FROM explain_captures
        WHERE digest = ?
          {"AND +server_id = ?" if server else ""}
        ORDER BY captured_at DESC
        LIMIT 1
    """
    return query_single(sql, (digest, *_sp(server)))


@router.get("/queries/regressions")
def query_regressions(
    threshold: float = QueryParam(default=3.0),
    server: str = QueryParam(default=None),
):
    """Queries whose average time in the last hour is `threshold` times the
    7-day baseline's, both from counter increases (api/digest_window.py)."""
    server = resolve_server_id(server)
    sql = f"""
        SELECT digest, digest_text, recent_avg, baseline_avg, regression_factor, recent_execs
        FROM ({regressions("AND server_id = ?", min_factor="?", min_recent_avg="0.01")})
    """
    # A 7-day read, kept for a minute (api/query_helpers.py).
    return cached_read("query_regressions", {"server": server, "threshold": threshold},
                       lambda: query_rows(sql, (server, threshold)))


# ---------------------------------------------------------------------------
# Metrics (for charts)
# ---------------------------------------------------------------------------

# A chart gets about MAX_POINTS points per series: the window is cut into
# that many equal time buckets in SQL, so a 30-day chart is no bigger than a
# 1-day one. A window with fewer snapshots than buckets keeps every snapshot.
MAX_POINTS = 500


def _bucket(start: str, end: str) -> str:
    """SQL expression numbering the MAX_POINTS time buckets of [start, end]
    that snapshot_time falls in."""
    span = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    width = max(1, math.ceil(span / MAX_POINTS))
    return f"CAST(strftime('%s', snapshot_time) AS INTEGER) / {width}"


@router.get("/metrics/qps",
    summary="Queries per second time series",
    tags=["metrics"])
def metrics_qps(
    range: str = QueryParam(default="1h"),
    from_ts: str = QueryParam(default=None, alias="from"),
    to_ts: str = QueryParam(default=None, alias="to"),
    server: str = QueryParam(default=None),
):
    """Queries per second over time from global status deltas: each point
    is a time bucket's average rate, labelled with its last snapshot."""
    server = resolve_server_id(server)
    start, end = parse_time_range(range, from_ts, to_ts)
    sql = f"""
        SELECT MAX(snapshot_time) AS snapshot_time, AVG(per_second) as value
        FROM global_status_snapshots
        WHERE variable_name = 'Queries'
          AND snapshot_time BETWEEN ? AND ?
          {_sf(server)}
        GROUP BY {_bucket(start, end)}
        ORDER BY snapshot_time ASC
    """
    return query_rows(sql, (start, end, *_sp(server)))


@router.get("/metrics/threads",
    summary="Threads_running and Threads_connected time series",
    tags=["metrics"])
def metrics_threads(
    range: str = QueryParam(default="1h"),
    from_ts: str = QueryParam(default=None, alias="from"),
    to_ts: str = QueryParam(default=None, alias="to"),
    server: str = QueryParam(default=None),
):
    """
    Returns `{running: [{t, v}], connected: [{t, v}]}`.

    Threads_running is the load-bearing metric during lock cascades; a spike
    in running without a matching spike in connected is a strong incident
    signal. See Phase 2.11.3 in PLAN.md. Each point is a time bucket's
    peak, so a short spike survives a long range.
    """
    server = resolve_server_id(server)
    start, end = parse_time_range(range, from_ts, to_ts)
    bucket = _bucket(start, end)
    # Both series are labelled with the bucket's last snapshot of either
    # variable, so they share the chart's time axis.
    sql = f"""
        SELECT MAX(MAX(snapshot_time)) OVER (PARTITION BY {bucket}) AS snapshot_time,
               variable_name, MAX(raw_value) as value
        FROM global_status_snapshots
        WHERE variable_name IN ('Threads_running', 'Threads_connected')
          AND snapshot_time BETWEEN ? AND ?
          {_sf(server)}
        GROUP BY {bucket}, variable_name
        ORDER BY snapshot_time ASC
    """
    rows = query_rows(sql, (start, end, *_sp(server)))
    running = [{"t": r["snapshot_time"], "v": r["value"]} for r in rows if r["variable_name"] == "Threads_running"]
    connected = [{"t": r["snapshot_time"], "v": r["value"]} for r in rows if r["variable_name"] == "Threads_connected"]
    return {"running": running, "connected": connected}


@router.get("/metrics/buffer-pool")
def metrics_buffer_pool(
    range: str = QueryParam(default="1h"),
    server: str = QueryParam(default=None),
):
    """
    Buffer pool hit ratio over time.

    Computed from SHOW GLOBAL STATUS cumulative counters
    (`Innodb_buffer_pool_reads` / `Innodb_buffer_pool_read_requests`) because
    `information_schema.INNODB_BUFFER_POOL_STATS.HIT_RATE` is an instantaneous
    sample over the last ~1-second interval and returns 0 when no page gets
    occurred in that window — making it unreliable on any real workload. See
    PLAN.md Phase 0.5 for details.
    """
    server = resolve_server_id(server)
    start, end = parse_time_range(range)
    # One point per time bucket: its last snapshot (the bare reads/requests
    # come from the row holding MAX(snapshot_time)).
    sql = f"""
        WITH bucketed AS (
            SELECT snapshot_time,
                   MAX(CASE WHEN variable_name='Innodb_buffer_pool_reads'
                            THEN raw_value END) AS reads,
                   MAX(CASE WHEN variable_name='Innodb_buffer_pool_read_requests'
                            THEN raw_value END) AS requests
            FROM global_status_snapshots
            WHERE variable_name IN ('Innodb_buffer_pool_reads','Innodb_buffer_pool_read_requests')
              AND snapshot_time BETWEEN ? AND ?
              {_sf(server)}
            GROUP BY snapshot_time
        ),
        last_in_bucket AS (
            SELECT MAX(snapshot_time) AS snapshot_time, reads, requests
            FROM bucketed
            WHERE reads IS NOT NULL AND requests IS NOT NULL
            GROUP BY {_bucket(start, end)}
        )
        SELECT snapshot_time,
               CASE WHEN requests > 0
                    THEN 100.0 * (1.0 - (CAST(reads AS REAL) / requests))
                    ELSE NULL END AS hit_ratio
        FROM last_in_bucket
        ORDER BY snapshot_time ASC
    """
    return query_rows(sql, (start, end, *_sp(server)))


@router.get("/metrics/buffer-pool-pages")
def metrics_buffer_pool_pages(
    range: str = QueryParam(default="1h"),
    server: str = QueryParam(default=None),
):
    """
    Buffer pool page counts (dirty/free/database) over time.

    Split from `/metrics/buffer-pool` so the hit-ratio endpoint can read from
    global_status_snapshots while this one keeps reading the per-pool page
    counts from buffer_pool_snapshots.
    """
    server = resolve_server_id(server)
    start, end = parse_time_range(range)
    # One point per snapshot: MySQL reports a row per buffer-pool instance.
    # Then one per time bucket: its last snapshot (bare columns come from the
    # row holding MAX(snapshot_time)).
    sql = f"""
        WITH per_snapshot AS (
            SELECT snapshot_time, SUM(dirty_pages) AS dirty_pages,
                   SUM(free_buffers) AS free_buffers, SUM(database_pages) AS database_pages
            FROM buffer_pool_snapshots
            WHERE snapshot_time BETWEEN ? AND ?
              {_sf(server)}
            GROUP BY snapshot_time
        )
        SELECT MAX(snapshot_time) AS snapshot_time, dirty_pages, free_buffers, database_pages
        FROM per_snapshot
        GROUP BY {_bucket(start, end)}
        ORDER BY snapshot_time ASC
    """
    return query_rows(sql, (start, end, *_sp(server)))


@router.get("/metrics/innodb")
def metrics_innodb(
    range: str = QueryParam(default="1h"),
    metrics: str = QueryParam(default="rows_read,rows_inserted"),
    server: str = QueryParam(default=None),
):
    """InnoDB metric counters over time: per metric, each time bucket's last
    snapshot (the bare count_value comes from the row holding the MAX)."""
    server = resolve_server_id(server)
    start, end = parse_time_range(range)
    metric_list = [m.strip() for m in metrics.split(",")]
    placeholders = ",".join("?" * len(metric_list))
    sql = f"""
        SELECT MAX(snapshot_time) AS snapshot_time, metric_name, count_value
        FROM innodb_metric_snapshots
        WHERE metric_name IN ({placeholders})
          AND snapshot_time BETWEEN ? AND ?
          {_sf(server)}
        GROUP BY metric_name, {_bucket(start, end)}
        ORDER BY snapshot_time ASC
    """
    return query_rows(sql, (*metric_list, start, end, *_sp(server)))


# ---------------------------------------------------------------------------
# Locks
# ---------------------------------------------------------------------------

@router.get("/locks/history")
def locks_history(
    range: str = QueryParam(default="24h"),
    bucket: str = QueryParam(default="5m"),
    server: str = QueryParam(default=None),
):
    """Lock wait counts bucketed over time."""
    server = resolve_server_id(server)
    start, end = parse_time_range(range)
    # Bucket labels: 'YYYY-MM-DD HH:MM' (1m, and 5m floored to :00/:05/...)
    # or 'YYYY-MM-DD HH' (1h). Unknown values fall back to 5m.
    bucket_exprs = {
        "1m": "strftime('%Y-%m-%d %H:%M', snapshot_time)",
        "5m": ("strftime('%Y-%m-%d %H:', snapshot_time) || "
               "printf('%02d', CAST(strftime('%M', snapshot_time) AS INTEGER) / 5 * 5)"),
        "1h": "strftime('%Y-%m-%d %H', snapshot_time)",
    }
    expr = bucket_exprs.get(bucket, bucket_exprs["5m"])
    sql = f"""
        SELECT {expr} as bucket,
               COUNT(*) as lock_count,
               MAX(wait_seconds) as max_wait,
               AVG(wait_seconds) as avg_wait
        FROM lock_wait_snapshots
        WHERE snapshot_time BETWEEN ? AND ?
          {_sf(server)}
        GROUP BY 1
        ORDER BY bucket ASC
    """
    return query_rows(sql, (start, end, *_sp(server)))


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

@router.get("/schemas",
    summary="Distinct schemas and tables seen in the monitored DB",
    tags=["schema"])
def list_schemas(server: str = QueryParam(default=None)):
    """
    Returns `{schemas: [names], tables: [{schema, name}]}` for the
    schema/table filter dropdowns on the dashboard, from the latest snapshot of
    `query_digest_snapshots`, `table_io_snapshots` and `schema_snapshots`.
    """
    server = resolve_server_id(server)

    def latest(table: str) -> str:
        return (f"AND snapshot_time = (SELECT MAX(snapshot_time) FROM {table} "
                f"WHERE server_id = ?)")

    schemas_sql = f"""
        SELECT name FROM (
            SELECT DISTINCT schema_name AS name
            FROM query_digest_snapshots
            WHERE schema_name IS NOT NULL
              {latest('query_digest_snapshots')}
              {_sf(server)}
            UNION
            SELECT DISTINCT object_schema AS name
            FROM table_io_snapshots
            WHERE object_schema IS NOT NULL
              {latest('table_io_snapshots')}
              {_sf(server)}
            UNION
            SELECT DISTINCT table_schema AS name
            FROM schema_snapshots
            WHERE table_schema IS NOT NULL
              {latest('schema_snapshots')}
              {_sf(server)}
        )
        ORDER BY name
    """
    schemas_params = (server,) * 6  # latest() + _sf() per source
    schemas = [r["name"] for r in query_rows(schemas_sql, schemas_params)]

    tables_sql = f"""
        SELECT schema, name FROM (
            SELECT object_schema AS schema, table_name AS name
            FROM table_io_snapshots
            WHERE object_schema IS NOT NULL
              {latest('table_io_snapshots')}
              {_sf(server)}
            UNION
            SELECT table_schema AS schema, table_name AS name
            FROM schema_snapshots
            WHERE table_schema IS NOT NULL
              {latest('schema_snapshots')}
              {_sf(server)}
        )
        GROUP BY schema, name
        ORDER BY schema, name
    """
    tables_params = (server,) * 4
    tables = query_rows(tables_sql, tables_params)

    return {"schemas": schemas, "tables": tables}


@router.get("/schema/table-sizes")
def schema_table_sizes(
    sort: str = QueryParam(default="total_mb"),
    server: str = QueryParam(default=None),
):
    """Latest table sizes from schema snapshots."""
    server = resolve_server_id(server)
    allowed = {"total_mb", "data_mb", "index_mb", "table_rows"}
    sort_col = sort if sort in allowed else "total_mb"
    order = "data_mb + index_mb" if sort_col == "total_mb" else sort_col
    sql = f"""
        SELECT table_schema, table_name, table_rows, data_mb, index_mb,
               data_mb + index_mb as total_mb
        FROM schema_snapshots
        WHERE snapshot_time = (
            SELECT MAX(snapshot_time) FROM schema_snapshots WHERE server_id = ?
        )
          AND server_id = ?
        ORDER BY {order} DESC
    """
    return query_rows(sql, (server, server))


# ---------------------------------------------------------------------------
# Server / Wait Events
# ---------------------------------------------------------------------------

@router.get("/server/wait-events/top")
def wait_events_top(
    limit: int = QueryParam(default=10),
    server: str = QueryParam(default=None),
):
    """Top wait events from latest snapshot."""
    server = resolve_server_id(server)
    sql = f"""
        SELECT event_name, count_star, total_wait_sec, avg_wait_sec
        FROM wait_event_snapshots
        WHERE snapshot_time = (
            SELECT MAX(snapshot_time) FROM wait_event_snapshots WHERE server_id = ?
        )
          AND server_id = ?
          AND total_wait_sec > 0
        ORDER BY total_wait_sec DESC
        LIMIT ?
    """
    return query_rows(sql, (server, server, limit))


# ---------------------------------------------------------------------------
# Incidents (Phase 1.10)
# ---------------------------------------------------------------------------

@router.get("/incidents/recent")
def incidents_recent(
    limit: int = QueryParam(default=10, le=50),
    status: str = QueryParam(default=None),
    server: str = QueryParam(default=None),
):
    """
    Recent incident windows for the overview-page widget.

    Returns an array of dicts with `involved_metrics` decoded from JSON
    (so the frontend doesn't re-parse) and `duration_minutes` computed from
    start/end timestamps.
    """
    import json as _json
    server = resolve_server_id(server)
    where = ["server_id = ?"]
    params: list = [server]
    if status:
        where.append("status = ?")
        params.append(status)
    sql = f"""
        SELECT id, start_time, end_time, severity, involved_metrics,
               event_count, status,
               CAST(ROUND((julianday(end_time) - julianday(start_time)) * 1440.0) AS INTEGER)
                 AS duration_minutes
        FROM incident_windows
        WHERE {' AND '.join(where)}
        ORDER BY start_time DESC
        LIMIT ?
    """
    params.append(limit)
    rows = query_rows(sql, tuple(params))
    for row in rows:
        try:
            row["involved_metrics"] = _json.loads(row["involved_metrics"])
        except (TypeError, ValueError):
            row["involved_metrics"] = []
    return rows


# ---------------------------------------------------------------------------
# Investigations (webhook-triggered root-cause; CP7)
# ---------------------------------------------------------------------------

@router.get("/investigations/recent")
def investigations_recent(
    limit: int = QueryParam(default=10, le=50),
    status: str = QueryParam(default=None),
    server: str = QueryParam(default=None),
):
    """
    Recent investigations for the dashboard widget.

    Joins inbound_alerts for the alert metadata. Returns an array of
    dicts with ISO timestamps, alert type / severity, current status,
    and a duration_seconds if terminal.
    """
    server = resolve_server_id(server)
    where = ["i.server_id = ?"]
    params: list = [server]
    if status:
        where.append("i.status = ?")
        params.append(status)
    sql = f"""
        SELECT i.id, i.server_id, i.status, i.started_at, i.ended_at,
               i.confidence, i.root_cause_summary,
               a.provider, a.alert_type, a.severity, a.summary,
               CAST(ROUND((julianday(COALESCE(i.ended_at, strftime('%Y-%m-%dT%H:%M:%S','now')))
                           - julianday(i.started_at)) * 86400.0) AS INTEGER)
                 AS duration_seconds
        FROM investigations i
        JOIN inbound_alerts a ON i.inbound_alert_id = a.id
        WHERE {' AND '.join(where)}
        ORDER BY i.started_at DESC
        LIMIT ?
    """
    params.append(limit)
    return query_rows(sql, tuple(params))


@router.get("/investigations/{investigation_id}")
def investigation_detail(investigation_id: int):
    """
    Full detail: investigation row + findings + sample counts grouped by
    sample_type. Consumed by the dashboard detail view.
    """
    import json as _json
    inv_rows = query_rows(
        """
        SELECT i.*, a.provider, a.alert_type, a.severity AS alert_severity,
               a.summary, a.external_id, a.received_at
        FROM investigations i
        JOIN inbound_alerts a ON i.inbound_alert_id = a.id
        WHERE i.id = ?
        """,
        (investigation_id,),
    )
    if not inv_rows:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="investigation not found")
    inv = inv_rows[0]

    findings = query_rows(
        "SELECT id, phase, kind, severity, content, created_at "
        "FROM investigation_findings WHERE investigation_id = ? ORDER BY id",
        (investigation_id,),
    )
    for f in findings:
        try:
            f["content_parsed"] = _json.loads(f["content"] or "{}")
        except (TypeError, ValueError):
            f["content_parsed"] = None

    samples = query_rows(
        "SELECT sample_type, COUNT(*) AS n, "
        "       MIN(sampled_at) AS first_at, MAX(sampled_at) AS last_at, "
        "       SUM(query_count) AS query_count "
        "FROM investigation_samples WHERE investigation_id = ? "
        "GROUP BY sample_type ORDER BY sample_type",
        (investigation_id,),
    )
    return {"investigation": inv, "findings": findings, "samples": samples}


# ---------------------------------------------------------------------------
# Servers
# ---------------------------------------------------------------------------

@router.get("/servers")
def list_servers():
    """List all monitored servers with health status."""
    from config.server_registry import get_server_registry
    from storage.connection import check_prod_connection
    registry = get_server_registry()
    return [
        {
            "server_id": s.server_id,
            "display_name": s.display_name,
            "environment": s.environment,
            "role": s.role,
            "cluster_id": s.cluster_id,
            "tags": s.tags,
            "is_active": s.is_active,
            "healthy": check_prod_connection(s.server_id),
        }
        for s in registry.get_all_servers()
    ]
