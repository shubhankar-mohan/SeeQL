# HTTP API reference

SeeQL serves a FastAPI app at `http://<host>:8080/` — dashboard at `/`,
Prometheus metrics at `/metrics`, programmatic endpoints under
`/api/v1/*`. All responses are JSON unless stated otherwise.

## Authentication

With no `api.auth_token` (the default) the API is open; keep it on a
private network or loopback. Either way, a `POST`/`PUT`/`PATCH`/`DELETE`
from a browser page on another site is refused (`403`): when the request
carries `Origin` (else `Referer`), its host must be this server's (the
`Host` header, a proxy's `X-Forwarded-Host`, or one of
`api.trusted_origins`). Clients that send neither header — curl, scripts,
scrapers — are unaffected.

With a token set, every state-changing request needs
`Authorization: Bearer <token>`; with `api.protect_reads: true` every read
does too — dashboard pages, partials, `/data/*`, `/api/v1/*`, `/docs`.
`/health`, `/metrics`, `/static/*` and `/webhooks/*` (HMAC-signed) stay
open. A browser signs in once at `/login` (a form, or
`/login?token=<token>&next=/dashboard`), which sets an HttpOnly,
SameSite=Strict session cookie accepted like the header for 7 days;
changing the token signs every browser out. Unauthenticated page loads are
redirected to `/login`; other requests get `401`.

## Health & ops

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/health` | Liveness + MySQL and SQLite connectivity probe |
| `GET` | `/metrics` | Prometheus scrape endpoint |
| `GET` | `/status` | Scheduler job status + next run times |

### `GET /health`

```json
{
  "status": "healthy",          // "healthy" | "degraded" | "unhealthy"
  "mysql": true,
  "monitoring_db": true
}
```

`degraded` = one of MySQL / SQLite is unreachable but the process is
still running. `unhealthy` = the process itself is broken (rare — the
healthcheck usually can't respond in that state).

## Collection triggers

Mostly for testing, debugging, or external schedulers.

| Method | Path | Runs |
|--------|------|------|
| `POST` | `/collect/fast` | Fast loop (processlist + locks + transactions) |
| `POST` | `/collect/medium` | Medium loop (digests, wait events, InnoDB, etc.) |
| `POST` | `/collect/slow` | Slow loop (schema, indexes, variables) |
| `POST` | `/collect/all` | All three in sequence |

Response:

```json
{
  "loop": "medium",
  "server_id": "default",
  "results": {
    "query_digests": true,
    "wait_events": true,
    "gcp_metrics": false,          // skipped (no GCP creds) or failed
    ...
  }
}
```

## Query / metric reads

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/data/queries?limit=50` | Latest query digest snapshots |
| `GET` | `/data/locks` | Latest lock wait snapshots |
| `GET` | `/data/schema-changes` | DDL change history |
| `GET` | `/data/global-status` | Latest global status deltas |
| `GET` | `/api/v1/queries/top` | Top queries by total time |
| `GET` | `/api/v1/queries/regressions` | Queries whose last-hour average time is `threshold` (default 3) times the 7-day baseline's |
| `GET` | `/api/v1/queries/{digest}/trend` | Per snapshot: executions, time and rows since the previous snapshot, and their average time |
| `GET` | `/api/v1/locks/history` | Lock waits over a time window, per `bucket=1m\|5m\|1h` (default `5m`) |
| `GET` | `/api/v1/schema/table-sizes` | Table sizes + row counts |
| `GET` | `/api/v1/schemas` | Distinct schemas + tables observed in digests / table-IO |
| `GET` | `/api/v1/metrics/threads` | `Threads_running` / `Threads_connected` time series |

Most query endpoints accept:

- `range=1h|24h|7d|30d` — preset window
- `from=<ISO>&to=<ISO>` — custom window, UTC unless an offset is given;
  at most 30 days (a longer one keeps `to` and starts 30 days before it);
  a bound that isn't ISO8601 is a `422`
- `server=<id>` — multi-server deployments
- `schema=<name>&table=<name>` — filter (approximate for lock queries)
- `limit=<n>` — row cap

`/api/v1/queries/top` and `/dashboard/queries` keep the result for a
window of 7 days or more for 60 seconds (per parameter set and server), so
repeated views of a long window do not re-read every snapshot in it. The
regression check (a 7-day read) behind `/api/v1/queries/regressions`, the
Queries page flags and the To-Do list is kept the same way.

The `/api/v1/metrics/*` series return about 500 points each, whatever the
window: a window with more snapshots is cut into 500 equal time buckets.
QPS is the bucket's average, thread counts its peak, and cumulative
counters (InnoDB metrics, the buffer pool hit ratio) and page counts its
last snapshot; each point is labelled with the bucket's last snapshot time.

## Anomalies, incidents, alerts

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/v1/anomalies` | Current statistical anomalies (z-score > threshold) |
| `GET` | `/api/v1/incidents/recent` | Detected incident windows (gap-clustered) |
| `GET` | `/api/v1/alerts` | Alert history (rule evaluations that fired) |
| `GET` | `/api/v1/alerts/rules` | Configured rules (with current thresholds) |
| `POST` | `/api/v1/alerts/test` | Fire a test alert to every enabled channel |

### `GET /api/v1/incidents/recent`

```json
[
  {
    "id": 42,
    "start_time": "2026-04-10T03:12:00+00:00",
    "end_time": "2026-04-10T03:47:00+00:00",
    "duration_minutes": 35,
    "severity": "critical",
    "involved_metrics": ["threads_running", "lock_frequency"],
    "event_count": 8,
    "status": "detected"              // detected | analyzed | resolved
  }
]
```

## Investigations

Webhook-triggered root-cause investigations (see `webhooks:` and
`investigator:` in `settings.yaml`). An inbound alert creates an
`investigations` row and runs a 3-phase pipeline: zero-query triage,
budgeted LLM tool calls, then continuous sampling with a load guard.
Sampling (Phase 3) runs on the scheduler; a server started with
`--no-scheduler` completes its investigations after Phase 2. Each server
runs at most `investigator.max_concurrent_per_server` investigations at a
time (`429` beyond that). Phase 2 is bounded by `phase2_max_tool_rounds`
and its tool caps, Phase 3 by `phase3_max_duration_seconds`.
`investigator.queue_depth`, `phase1_timeout_seconds`,
`phase2_timeout_seconds`, `load_guard_cpu_threshold` and
`webhooks.callback_enabled` were never used and are no longer in
`settings.yaml`; a config that still sets one logs a warning.

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/webhooks/{provider}` | Inbound alert webhook — verifies signature, dedups, and schedules an investigation |
| `GET` | `/api/v1/investigations/recent` | Recent investigations (same data as the dashboard widget) |
| `GET` | `/api/v1/investigations/{investigation_id}` | Investigation detail: findings + sample counts |

### `POST /webhooks/{provider}`

`{provider}` is one of the configured `webhooks.providers` keys (e.g.
`generic`, `gcp`, `pagerduty`, `grafana`). Requires
`webhooks.enabled: true` and `webhooks.providers.<provider>.enabled:
true`, or the endpoint 404s. The raw request body is signature-verified
(HMAC secret, or OIDC for the `gcp` provider) **before** JSON parsing.
A provider whose `secret` is empty or still an unset `${VAR}` placeholder
refuses every request with `503` (and logs why), unless it is `gcp` with
OIDC configured.

Response (`202 Accepted`):

```json
{
  "investigation_id": 17,
  "inbound_alert_id": 42,
  "status": "accepted",
  "alert_type": "lock_cascade",
  "server_id": "default"
}
```

**Which server.** The alert must name a server SeeQL monitors (a
configured, active entry under `servers:`). The name is read from, in
order, the alert's `server_id`, `instance`, `host` or `database_id` label,
then its top-level `server_id`, `instance` or `host` field. A Cloud SQL
server is also named by its database id, `<project_id>:<cloud_sql_instance_id>`
(the resource label GCP alerts carry). An alert that names no server goes
to `webhooks.providers.<provider>.default_server_id`, or to the primary
server when that is empty. Anything else, including an unknown or inactive
server, is refused with `422` before it is stored, so an alert can't open
investigations for servers that don't exist: at most
`max_concurrent_per_server` per monitored server run at once.

If the same `(provider, external_id)` arrives again within
`webhooks.dedup_window_minutes`, it attaches to the existing
investigation instead of creating a new one:

```json
{
  "investigation_id": 17,
  "status": "dedup",
  "message": "attached to existing investigation within 5-minute window"
}
```

Errors: `401` bad signature, `404` webhooks/provider disabled or unknown
provider, `422` the alert names no monitored server, `429` rate-limited or
too many concurrent investigations for the server, `503` the provider has
no secret configured or `investigator.enabled` is `false` (the alert is
not stored; `seeql investigations trigger` and the MCP trigger tool still
work).

**Rate limits.** Two token buckets guard the endpoint:
`webhooks.ip_rate_limit_per_minute` (default 240) per client IP, checked
before the signature, and `webhooks.rate_limit_per_minute` (default 60)
per provider, checked after it, so unsigned floods can't use up the
provider's budget. `0` turns a limit off; a missing, negative or
non-numeric value means the default.

The buckets live in the API process's memory, so the limits are per
process: `seeql serve` runs one, but behind several uvicorn workers (or
several API processes) each keeps its own buckets and N workers let
through N times the configured rate. Dedup and the per-server cap are read
from the monitoring database and hold across processes, except that each
is a check followed by an insert: the same alert, or alerts for the same
server, arriving at the same moment on different workers can each pass.

### `GET /api/v1/investigations/recent`

Query params: `limit` (default 10, max 50), `status`, `server`.

```json
[
  {
    "id": 17,
    "server_id": "default",
    "status": "phase3",
    "started_at": "2026-04-10T03:12:05+00:00",
    "ended_at": null,
    "confidence": null,
    "root_cause_summary": null,
    "provider": "gcp",
    "alert_type": "high_cpu",
    "severity": "warning",
    "summary": "CPU utilization above threshold",
    "duration_seconds": 340
  }
]
```

### `GET /api/v1/investigations/{investigation_id}`

Full detail: the `investigations` row (joined with its triggering
`inbound_alerts` row), every `investigation_findings` entry, and sample
counts grouped by `sample_type`. `404` if the id doesn't exist.

```json
{
  "investigation": {
    "id": 17,
    "status": "completed",
    "confidence": 0.82,
    "root_cause_summary": "...",
    "provider": "gcp",
    "alert_type": "high_cpu",
    "alert_severity": "warning",
    "...": "..."
  },
  "findings": [
    {
      "id": 1,
      "phase": "phase2",
      "kind": "root_cause",
      "severity": "warning",
      "content": "{...}",
      "content_parsed": { "...": "..." },
      "created_at": "2026-04-10T03:14:00+00:00"
    }
  ],
  "samples": [
    {
      "sample_type": "processlist",
      "n": 12,
      "first_at": "2026-04-10T03:12:20+00:00",
      "last_at": "2026-04-10T03:19:40+00:00",
      "query_count": 240
    }
  ]
}
```

**See:** [CLI: `seeql investigations`](cli.md) for the equivalent
terminal workflow.

## Agent

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/v1/state-report` | Full state report the LLM would receive (Markdown + JSON) |
| `POST` | `/api/v1/agent/analyze` | Trigger an LLM analysis now |
| `GET` | `/api/v1/agent/analyses` | Recent analysis history |

### `POST /api/v1/agent/analyze`

Runs a synchronous analysis (up to `agent.max_tool_rounds` tool calls
— can take 30–120 s). Accepts an optional body:

```json
{
  "trigger_type": "lock_cascade",   // triggers the incident prompt template
  "server_id": "db-prod-west"
}
```

Returns the parsed result:

```json
{
  "id": 108,
  "started_at": "2026-04-10T03:15:12",
  "severity": "critical",
  "findings": [ ... ],
  "recommendations": [ ... ],
  "raw_response": "### Severity: critical\n..."
}
```

## Dashboard

`GET /` redirects to `/dashboard`, which renders the overview page.
Dashboard pages are server-rendered HTMX templates:

- `/dashboard` — overview: health bar, active alerts, incidents timeline, top queries, live locks
- `/dashboard/queries` — top queries + regressions
- `/dashboard/locks` — current + historical locks
- `/dashboard/schema` — DDL changes + table sizes + indexes
- `/dashboard/server` — system metrics
- `/dashboard/todo` — Action Center: emergency triage, diagnostics, query/index remediation

There's no standalone incidents page — the incident window timeline
renders as a widget on `/dashboard`. See [dashboard.md](dashboard.md)
for a per-page tour.

HTMX partials live under `/dashboard/partials/*` and are not intended
for direct API consumption.

Every page and partial takes `?server=<id>` (default: the default server)
and shows only that server's data.

Statement text the dashboard displays (lock waits, open transactions,
slow-log repeaters, query samples and the conditions in EXPLAIN plans) has
its literal values masked: strings, numbers, comments and emails become
`?`, keywords and identifiers stay. Set `dashboard.show_sql_literals: true`
to show it as captured. Statements offered for copying (`KILL <pid>`,
`ALTER TABLE ... ADD INDEX`) are built from ids and identifiers and are
never masked. The JSON endpoints (`/data/*`, `/api/v1/*`) return stored
text unchanged; protect them with `api.protect_reads`.

## Prometheus metrics

`GET /metrics` exposes ~20 gauges + counters. Every `mysql_*` gauge below
carries a `server` label (the configured `server_id`) so a multi-server
install gets independent time series per server instead of one gauge
flapping between them, e.g. `mysql_threads_running{server="db-prod-west"}`.

| Metric | Type | Description |
|--------|------|-------------|
| `mysql_threads_running` | Gauge (`server`) | Active threads |
| `mysql_threads_connected` | Gauge (`server`) | Total connections |
| `mysql_queries_per_second` | Gauge (`server`) | QPS from SHOW GLOBAL STATUS delta |
| `mysql_slow_queries_per_second` | Gauge (`server`) | Slow queries per second |
| `mysql_lock_waits_current` | Gauge (`server`) | Active InnoDB lock waits |
| `mysql_lock_wait_max_seconds` | Gauge (`server`) | Longest lock wait duration |
| `mysql_buffer_pool_hit_ratio` | Gauge (`server`) | Cumulative hit ratio, target > 0.99 |
| `mysql_buffer_pool_dirty_pages` | Gauge (`server`) | Dirty pages |
| `mysql_buffer_pool_free_buffers` | Gauge (`server`) | Free buffers |
| `mysql_cpu_utilization` | Gauge (`server`) | Cloud SQL CPU (0-1) — requires `[gcp]` |
| `mysql_memory_utilization` | Gauge (`server`) | Cloud SQL memory (0-1) — requires `[gcp]` |
| `mysql_disk_utilization` | Gauge (`server`) | Cloud SQL disk (0-1) — requires `[gcp]` |
| `mysql_disk_read_ops` | Gauge (`server`) | Disk read ops — requires `[gcp]` |
| `mysql_disk_write_ops` | Gauge (`server`) | Disk write ops — requires `[gcp]` |
| `mysql_network_connections` | Gauge (`server`) | Connections — requires `[gcp]` |
| `mysql_unused_indexes_count` | Gauge (`server`) | Detected unused indexes |
| `mysql_redundant_indexes_count` | Gauge (`server`) | Detected redundant indexes |
| `mysql_innodb_rows_read_per_sec` | Gauge (`server`) | InnoDB rows read/s |
| `mysql_innodb_row_lock_waits_per_sec` | Gauge (`server`) | InnoDB row lock waits/s |
| `seeql_collection_last_timestamp` | Gauge (`loop`) | Unix timestamp of last collection; `loop="metrics_cache"` is set on every scrape as a liveness signal |
| `seeql_alerts_fired_total` | Counter (`rule`) | Alerts fired, labelled by rule |

Each `mysql_*` gauge above is only set for a server when that server's
backing SQLite row is fresh (within 10 minutes) — once a server's collector
stops writing, its label is simply absent from the next scrape instead of
serving a frozen last-known value forever.

`SEEQL_PROM_CACHE_TTL` (default 10 s) controls the re-read cadence
from SQLite.

## OpenAPI / generated reference

FastAPI serves the OpenAPI schema at `/openapi.json` and Swagger UI at
`/docs` (disable in production by setting `SEEQL_ENV=production`
— the Swagger path is the only difference). Use the generated schema
as the authoritative reference when writing clients:

```bash
curl -s http://localhost:8080/openapi.json | jq '.paths | keys'
```
