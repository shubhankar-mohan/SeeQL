# Configuration reference

SeeQL is configured by a **single YAML file you mount** (Prometheus-style).
Built-in defaults are baked into the image; your file overrides only what you set.

Load order (lowest → highest precedence):

1. [`config/settings.yaml`](../config/settings.yaml) — built-in operational
   defaults (intervals, retention, anomaly thresholds, alert rules), shipped in
   the image; you rarely touch it.
2. Your **config file** — resolved from `--config <path>` → `SEEQL_CONFIG` env →
   `/etc/seeql/seeql.yml` → (legacy) `settings.local.yaml`. Deep-merged over the
   defaults. Copy [`seeql.example.yml`](../seeql.example.yml) to start.
3. `${VAR}` substitution — secrets only, pulled from the environment.

Connections and the server list live **only** in the config file — there are no
`PROD_DB_*` / `SEEQL_SERVER_*` env overrides. Pass secrets into the file as
`${VAR}` (e.g. `password: ${PROD_DB_PASSWORD}`).

A few **operational** knobs stay as env vars (like Prometheus's `--storage.*` /
`--log.level` flags): `SEEQL_CONFIG`, `SEEQL_AGENT_ENABLED`, `SEEQL_API_PORT`,
`SEEQL_MON_DB_PATH`, `SEEQL_DB_MAX_SIZE_MB`, `SEEQL_LOG_MAX_SIZE_MB`,
`SEEQL_RETENTION_DAYS`, `SEEQL_LOG_LEVEL`, `SEEQL_PROM_CACHE_TTL`, `SEEQL_ENV`.

## Production database (required)

```yaml
production_db:
  host: "10.0.0.1"                    # Cloud SQL private IP, RDS endpoint, or localhost
  port: 3306
  user: "dba_agent"
  password: "${PROD_DB_PASSWORD}"     # Resolved from env
  database: "your_database"           # Default schema for EXPLAIN
  pool_size: 5                        # Collectors + agent live-tools need headroom
  connect_timeout: 10
  lock_wait_timeout: 5                # s; metadata-lock wait per SeeQL session (0 = off)
  max_execution_time_ms: 10000        # SELECT run-time cap per SeeQL session (0 = off)
  read_timeout: 30                    # s; socket read/write timeouts
  write_timeout: 30
```

The session limits are set again on every pool checkout, because the pool's
session reset clears them.

This `production_db:` block configures a single host inside your config file.
Secrets come from the environment via `${VAR}` — there are no `PROD_DB_*`
overrides. For more than one host, use a `servers:` block instead (below).

> One MySQL **instance** with many databases needs only the single block above —
> all schemas in the instance are monitored automatically (use `excluded_schemas`
> to skip any). `database` is only the default schema for `EXPLAIN`.

## Multiple hosts

One entry per MySQL **instance** (host:port). All databases/schemas inside an
instance are monitored automatically — you do not need an entry per database.
Add a second entry only for a second host.

```yaml
servers:
  prod-primary:
    display_name: "Prod Primary"
    environment: production           # production | staging | dev (UI grouping)
    role: primary                     # primary | replica
    host: 10.0.0.1
    user: dba_agent
    password: ${PROD_DB_PASSWORD}     # from the environment
    database: app_db                  # optional: default schema for EXPLAIN
    # Per-server GCP (Cloud SQL metrics + slow log); omit for non-GCP MySQL:
    # gcp: { project_id: my-proj, cloud_sql_instance_id: prod-primary, region: asia-south1 }
  analytics-replica:
    role: replica
    cluster_id: prod
    primary_server_id: prod-primary
    host: 10.0.0.2
    user: dba_agent
    password: ${ANALYTICS_DB_PASSWORD}
```

Per-server fields: `display_name, environment, role, cluster_id,
primary_server_id, host, port, user, password, database, pool_size,
connect_timeout, lock_wait_timeout, max_execution_time_ms, read_timeout,
write_timeout, gcp`. The scheduler runs every active server and the dashboard
gets a per-server dropdown. (A single host may use a top-level `production_db:`
block instead of `servers:`.)

## Monitoring database

SQLite — local disk, WAL mode.

```yaml
monitoring_db:
  path: "data/mysql_monitor.db"
  wal_mode: true
  busy_timeout_ms: 5000
  max_size_mb: 5000                    # 5 GB of live data — see the retention size guard below
  wal_max_mb: 64                       # rewind the WAL once it passes this size
```

Env: `SEEQL_DB_MAX_SIZE_MB`.

**WAL size.** SQLite rewinds the WAL to its start only when no reader is
still using it, so readers that overlap back to back (dashboard, API, MCP,
agent) keep it growing, fastest during a retention purge. Once the `-wal`
file passes `wal_max_mb`, the writer runs a `RESTART` checkpoint after its
commit: it copies the pages back and waits, for at most 2 s, for the queries
already running to finish (collectors wait meanwhile; new readers don't).
The next write then starts the WAL over, and `journal_size_limit` (half of
`wal_max_mb`) cuts the file back. If readers outlast the 2 s, the next try
is when the WAL has grown by another `wal_max_mb` (logged at INFO). `0`
turns this off.

## Collection intervals

```yaml
intervals:
  fast_loop: 30           # seconds — processlist, locks, transactions
  medium_loop: 300        # query digests, wait events, global status, InnoDB
  slow_loop: 1800         # schema fingerprints, index analysis, variables
  retention_loop: 86400   # daily cleanup; first run retention.start_delay_seconds after start
```

Env: `SEEQL_FAST_INTERVAL`, `SEEQL_MEDIUM_INTERVAL`, `SEEQL_SLOW_INTERVAL`.

## Scheduler / fleet resilience

```yaml
scheduler:
  circuit_reset_cycles: 10            # See below
```

Each loop runs its servers concurrently (up to 4 at once) so one slow or
unreachable server can't delay the others within a cycle. A loop waits for
its servers for at most 90% of its interval; a server still running then
finishes in the background, and that loop skips it (with a warning) until it
has, so the other servers keep their schedule. Within a server's cycle, once
a collector fails because MySQL can't be reached (connection refused or
timed out, unknown host, pool exhausted), the remaining MySQL collectors are
skipped for that cycle instead of each retrying; Cloud Monitoring collectors
still run. On top of that, a
server that fails **every** collector for 3 consecutive cycles trips a
per-server circuit breaker and is skipped entirely — no connection attempts
at all — for `circuit_reset_cycles` further cycles, instead of being
retried (and re-timing-out) every single time. "Cycles" are shared across
the fast/medium/slow loops (whichever runs next advances the counter), not
counted separately per loop. A successful cycle for a server resets its
failure streak immediately.

## Collection limits

```yaml
limits:
  top_queries: 50                     # How many query digests to capture each cycle
  explain_top_n: 10                   # How many to auto-EXPLAIN
  processlist_query_max_len: 500      # Truncate long queries in processlist
  digest_text_max_len: 1024
  max_batch_size: 500                 # Rows per SQLite batch insert
```

## Slow-loop guardrails

```yaml
slow_loop:
  max_tables_per_cycle: 2000          # Large-schema guardrail, see below
  snapshot_heartbeat_hours: 6         # Store unchanged tables / index lists again after this long
  size_change_pct: 1                  # A size move over 1% of the last stored size...
  size_change_min_mb: 1               # ...and at least 1 MB stores a new row
```

`schema_snapshots` gets a row for a table only when its column or index
fingerprint changes, its size (data + index MB) moves by more than
`size_change_pct` of the last stored size and at least `size_change_min_mb`, a
`CREATE TABLE` is stored, or its last row is `snapshot_heartbeat_hours` old.
A table that is no longer found gets one row with `schema_hash = 'dropped'`.
The unused and redundant index lists are stored in full, but only when they
differ from the last list stored or that one is a heartbeat old. Readers take
each table's newest row from the last two heartbeats, and the newest index
list. A larger heartbeat stores less; table sizes in the dashboard can then be
that much older when they moved by less than the thresholds.

Above `max_tables_per_cycle` tables, the schema-snapshot collector (DDL
fingerprinting) checks that many tables per cycle, taken round-robin in
(schema, table) order from where the last cycle stopped. The position is
kept in the monitoring DB (`seeql_state`), so a restart continues instead of
starting over, and every table is checked within
`ceil(tables / max_tables_per_cycle)` cycles: a DDL change is detected, as
an old→new `ddl_changes` diff, at most that many cycles late. The
unused-index query is limited to the same kind of slice and merged into the
stored list. `sys.schema_redundant_indexes` can't be limited to some
tables, so above the cap it runs once per rotation. This bounds the
per-cycle cost on schemas with many thousands of tables. Schemas at or
under the cap run the same unlimited queries every cycle.

## Retention

Global default + per-table overrides.

The job runs `start_delay_seconds` (default 300) after the process starts,
then every `intervals.retention_loop`, so a restart does not postpone it by
a day. Only one run is in progress at a time. `seeql run --once` has no
scheduler; it runs retention itself when the last successful run is more
than 24 h old.

```yaml
retention:
  days: 90                            # global default
  start_delay_seconds: 300            # first run 5 min after start, then daily
  overrides:
    ddl_changes: 365                  # schema history is high-value, keep longer
    incident_windows: 365
    anomaly_events: 90
    lock_wait_snapshots: 30
    processlist_snapshots: 7          # very high volume, keep shorter
```

Env: `SEEQL_RETENTION_DAYS`.

Rows a kept incident window still refers to stay with it: its
`anomaly_events` and its linked `agent_analyses` row (also an analysis an
investigation links to) are kept as long as the window, so a year of
incidents keeps its events and root-cause analysis.

**Size guard.** `monitoring_db.max_size_mb` caps *live* data: the file size
minus free pages. Once live data passes 90% of it, the run shortens the
default retention just enough to bring it back to about 90%. It measures live
bytes per day of history and cuts that many days, so after the first cut each
run removes about one day and the history kept holds steady. It never keeps
less than 1 day or more than `days`, and does not shorten tables with their own
retention (`overrides`, or built-in ones such as `incident_windows`). Each run
logs the result, e.g. `Retention: effective retention 24.6d (configured 90d,
shortened to fit max_size_mb)`, and `GET /health` shows the last run under
`retention` (under `seeql serve`, where the scheduler shares the process).
For the full `days` of history, set `max_size_mb` above what that much
history needs.

**The file does not shrink.** Retention never runs `VACUUM`: on a multi-GB
file it needs as much free disk again and locks out every writer for minutes.
Deleted rows' pages are reused by new rows, so the file stops growing but
keeps its size. To give the space back, in a maintenance window stop SeeQL
and write a compacted copy (needs free disk about the size of the live data):

```sh
sqlite3 data/mysql_monitor.db "VACUUM INTO 'data/mysql_monitor.compact.db'"
mkdir -p data/old && mv data/mysql_monitor.db* data/old/   # the DB and its -wal/-shm
mv data/mysql_monitor.compact.db data/mysql_monitor.db
```

## Schemas to ignore

```yaml
excluded_schemas:
  - mysql
  - performance_schema
  - sys
  - information_schema
```

System schemas are always excluded from query digest / table-IO /
schema-snapshot collectors.

## GCP (optional — `[gcp]` extra)

```yaml
gcp:
  project_id: "your-gcp-project-id"
  cloud_sql_instance_id: "your-instance-id"
  region: "us-central1"
  vertex_region: "us-east5"                                 # Claude on Vertex lives in us-east5
  monitoring_credentials_file: "${MONITORING_APPLICATION_CREDENTIALS}"
```

`project_id`, `region`, `cloud_sql_instance_id`, and `vertex_region` are
**file-only** — set them in the `gcp:` block above (or a per-server `gcp:`
block under `servers:`). There are no `GCP_*` env overrides.

Credentials, however, come from the environment:

| Variable | What |
|----------|------|
| `GOOGLE_APPLICATION_CREDENTIALS` | Service-account key path — read natively by the Google client libraries (Cloud Monitoring, Cloud Logging, Vertex AI) |
| `MONITORING_APPLICATION_CREDENTIALS` (via `${…}`) | Optional dedicated SA for Monitoring/Logging only, referenced from `monitoring_credentials_file` above |

When `gcp.project_id` is empty or left as the default placeholder
(`your-gcp-project-id`), GCP collectors register as no-ops.

## LLM agent (optional)

```yaml
agent:
  enabled: false                      # Set true after configuring a backend
  model: "gemini-2.5-flash"           # shipped default; or a claude-* id like "claude-opus-4-6"
  max_tokens: 8192
  max_tool_rounds: 10
  schedule_seconds: 900               # How often the routine analysis runs
  skip_quiet: true                    # Skip cycles with nothing interesting
  incident_analysis_cooldown_minutes: 60  # Max one incident analysis per server per N min (0 = off)
  anthropic_api_key: "${ANTHROPIC_API_KEY}"
  state_builder:
    trend_threshold: 0.2              # 20% change = "up" / "down"
    regression_threshold: 3.0         # 3× slowdown = regression
    long_transaction_sec: 30
    lookback_minutes: 5
```

Backend selection is model-name-driven — see [agent.md](agent.md) for
the matrix.

## Alerting

```yaml
alerting:
  enabled: false
  default_cooldown_minutes: 15
  incident_gap_minutes: 15            # Anomaly-to-incident window clustering
  incident_max_duration_minutes: 120   # at most 1440; baselines rely on that bound
  channels:
    slack:
      enabled: false
      webhook_url: "${SLACK_WEBHOOK_URL}"
    webhook:
      enabled: false
      url: "https://your-endpoint.com/alerts"
      headers:
        Authorization: "Bearer ${WEBHOOK_TOKEN}"
    log:
      enabled: true                   # Always-on fallback
  rules:
    lock_cascade:
      enabled: true
      severity: critical
      min_count: 3
      min_wait_seconds: 10
      cooldown_minutes: 5
      channels: [slack, log]
    # ... 6 more rules, see alerting.md
```

Full rule-by-rule tuning in [alerting.md](alerting.md).

## Prometheus

```yaml
prometheus:
  enabled: true
  cache_ttl_seconds: 10               # Match your scrape interval
```

Env: `SEEQL_PROM_CACHE_TTL`.

## Logging

```yaml
logging:
  level: "INFO"                       # DEBUG / INFO / WARNING / ERROR
  file: "logs/dba_agent.log"
  max_bytes: 10485760                 # 10 MB per log file
  backup_count: 5
  max_total_mb: 500                   # Total across rotating files
```

Env: `SEEQL_LOG_LEVEL`, `SEEQL_LOG_MAX_SIZE_MB`.

## Precedence examples

There is no env var for connection or interval settings — change them by
editing your config file and restarting:

```bash
# 1. Built-in default in config/settings.yaml: intervals.medium_loop: 300
# 2. Your seeql.yml overrides it:
$EDITOR seeql.yml        # intervals: { medium_loop: 600 }
docker restart seeql     # re-reads seeql.yml on startup → 600 wins
```

`${VAR}` substitution only fills placeholders you actually wrote into the
YAML (e.g. `password: "${PROD_DB_PASSWORD}"`). Setting an env var that isn't
referenced anywhere in your config file does nothing — SeeQL never reads
connection settings from the environment directly.

Your `seeql.yml` always wins over the built-in `config/settings.yaml`
defaults (deep-merged, key by key). The stock config is the last-resort
fallback.
