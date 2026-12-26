# Changelog

All notable changes to SeeQL will be documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security
- Patched the fixable HIGH/CRITICAL CVEs published since 0.2.1: `PyJWT` →
  2.14.0, `anyio` → 4.14.2, `certifi` → 2026.10.18, `mcp` → 1.30.0, `pyasn1` →
  0.6.5, `urllib3` → 2.8.0. The image now also installs Debian security updates.
- Connections to the monitored MySQL run one statement per call, and SQL sent
  there for EXPLAIN (agent tools and auto-EXPLAIN) is rejected if it holds a
  second statement.
- An unset `${...}` secret is never used as the secret: a webhook provider
  without a real secret refuses requests (503), and the MCP HTTP server refuses
  to start off loopback without a real `SEEQL_MCP_TOKEN`.
- The incident and investigation widgets are rendered and escaped on the
  server, and the To-Do "ADD PK" copy button no longer puts table names into
  inline script.
- SQL comment text and unquoted email addresses are redacted before statement
  text reaches the LLM or MCP clients.
- `mcp.allowed_servers` is enforced on the server a call actually reads, for
  every MCP tool and resource.
- Browsers can no longer be used for cross-site writes: a state-changing
  request whose `Origin`/`Referer` names another site is refused (403), with or
  without a token. Optional `api.trusted_origins` for proxies.
- `api.protect_reads` now covers the dashboard, `/data/*` and the API docs;
  browsers sign in once at `/login` (HttpOnly, SameSite=Strict cookie).
- Dashboard pages mask literal values in the SQL they show (lock waits,
  transactions, slow log, samples, EXPLAIN conditions); set
  `dashboard.show_sql_literals: true` to see them as captured. Query digests
  reach chart scripts as JSON literals.
- Names, query text and alert fields can no longer add lines to LLM prompts,
  and every data section of a prompt is fenced as untrusted data.
- `search_slow_log` / `seeql_search_slow_log` match the keyword against the
  redacted SQL, so they cannot reveal whether a literal value was logged.
- MySQL error text returned to the LLM and to MCP clients is redacted like SQL
  (errors that quote only names, such as an unknown column, keep the names).
- Inbound webhook alerts must name a monitored server (422 otherwise).
  `seeql_trigger_investigation` applies the same check and the per-server
  investigation cap, and is refused while `investigator.enabled` is false.

### Fixed
- The To-Do page's tables-without-a-primary-key list looks for each table's
  stored CREATE TABLE only in the 8 days before its newest row. It used to read
  back through the table's whole history when no recent copy existed, as on a
  database upgraded from an older build, so the page grew slower with history.
- The "Detected N new incident(s)" and "Resolved N incident(s)" log lines list
  at most 20 ids and a count of the rest.
- Retention is safe on a large backlog: deletes run in committed batches
  (`retention.batch_rows`, default 10,000) so collectors keep writing, and
  `VACUUM` is gone. Freed pages are reused, so the file stops growing but does
  not shrink. `monitoring_db.max_size_mb` now caps live data, not file size.
- `seeql serve` aborts investigations orphaned by a restart, as `seeql run` did.
- Dashboard, API, agent and alert queries no longer read the whole history:
  time windows use the time indexes, and "has data" checks stop at the first row.
- The "7 day" execution count on `/dashboard/todo` summed all history.
- Anomaly baselines looked up every incident window ever recorded for each
  sample they read, so the dashboard, health bar, anomalies API, state report
  and alert cycle slowed as incidents accumulated. The lookup now covers
  windows that started in the day before the sample.
- Resolving quiet incidents read every anomaly event once per open incident
  while holding the writer lock. It now uses the `incident_id` index.
- Agent tools, MCP tools and the missing-index correlator no longer walk a
  server's whole history to find a digest's latest EXPLAIN, digest text or
  30-day trend.
- Table Hotspots on `/dashboard/todo` showed one line summing every table.
- `config/settings.yaml` had per-table retention keys directly under
  `retention:`, where nothing reads them. They are removed; retention now logs
  any such key and points to `retention.overrides`.

- A lost MySQL connection (restart, failover, KILL) no longer uses up a pool
  slot for good; before, one restart could stop all collection until SeeQL
  itself restarted. Collectors retry "pool exhausted" and "connection not
  available".
- Monitoring sessions give up after 5 s on a metadata lock and 10 s on a
  SELECT and use 30 s socket timeouts (configurable under `production_db:`),
  so EXPLAIN queued behind a pending ALTER no longer stalls the medium loop.
- Dashboard pages no longer fail or queue when several requests read at once:
  each request thread has its own SQLite reader (4 MB cache each).
- Query stats for a time window (Queries page, top-queries API, query detail,
  frequency, To-Do lists, recent executions in regressions) count only what
  happened inside the window instead of adding up lifetime counters.
- Replay and the webhook investigator's Phase 2 reach the LLM again (a merge
  had dropped `run_llm_analysis`'s `system_prompt` parameter); replay
  timelines are sampled per category with exact counts.
- Incident LLM analyses and Slack posts no longer repeat for a long or
  flapping condition: continuations of a recent window are not re-analysed,
  and analyses are capped per server by `agent.incident_analysis_cooldown_minutes`
  (default 60).
- Anomaly detection: late events no longer join a window that started after
  them; small relative moves on steady high-volume metrics no longer score as
  critical; `lock_frequency` compares like with like (5-minute buckets) and can
  fire; a current value older than two medium-loop cycles is not scored.
- Alert rules (when alerting is enabled): each DDL change alerts once instead
  of about 77 times; a rule's cooldown starts even when no channel delivered,
  and failed deliveries are retried with backoff; rules run on the loop that
  collects their data, and the anomaly rule reuses the pipeline's baselines.
- Retention first runs `retention.start_delay_seconds` (default 300) after
  start, then daily, instead of 24 h after every restart; runs never overlap.
- The `max_size_mb` guard trims history to about 90% of the cap, about a day
  at a time, instead of halving retention (90→45→22…); the effective retention
  is logged and shown in `/health`.
- Retention delete batches shrink when one holds the writer lock over 0.5 s,
  so collectors no longer wait seconds behind a purge.
- Incident windows kept for a year keep their anomaly events and linked
  analysis.
- The GCP slow-log collector stores each entry once, at its own timestamp, no
  longer drops entries above 100 per cycle, and catches up after a late run.
- `ddl_changes.old_ddl` holds the previous CREATE TABLE, so the "dropped index
  caused the regression" check can fire.
- MCP: every tool response is capped at `mcp.max_response_bytes` (default
  64 KB); `seeql_replay_window` accepts at most 24 h; DDL lists show index names
  instead of full DDL; `seeql_get_index_stats` and `seeql_get_table_status`
  work again; stdio mode logs to stderr so stdout carries only JSON-RPC.
- Agent: `get_query_history` leads with a summary and the latest EXPLAIN and
  keeps the newest points when cut; the state report lists at most 50 DDL
  changes.
- Metrics APIs: custom ranges are validated (UTC, at most 30 days),
  `bucket=5m` is real, and buffer-pool pages are summed across instances.
- Slow loop: schema and index snapshots are stored when they change, or every
  `slow_loop.snapshot_heartbeat_hours` (6 h), instead of in full every 30
  minutes: about 40 MB/day becomes about 4 MB/day at 1000 tables. Dropped
  tables leave the dashboard and API lists.
- Slow loop: above `max_tables_per_cycle`, every table is checked round-robin
  within ceil(N/cap) cycles (the position survives restarts). Before, the same
  N tables were checked every cycle and DDL on the rest was never seen.
- Collectors: once a server cannot be reached, its other MySQL collectors are
  skipped for that cycle, and a loop waits at most 90% of its interval for a
  slow or hung server, so one dead server no longer delays the others.
- `seeql run --once` runs retention when the last successful run is more than
  24 h old.
- The WAL is rewound once it passes `monitoring_db.wal_max_mb` (64), so
  readers that overlap back to back no longer make it grow without bound.
- `seeql serve` waits for running collections before its final flush.
- Query regressions (dashboard, API, To-Do list, agent, `query_regression`
  alert) compare the last hour's average with the previous week's, each from
  the counters' increases. Lifetime averages hid slowdowns of queries with a
  long history.
- Every dashboard page and partial shows only the selected server's data
  (`?server=`, default server otherwise).
- Anomaly baselines keep incident-time samples when incidents cover more than
  half the baseline window, so frequent incidents no longer narrow the
  baseline to the quiet minority; the 28-day fallback follows the same rule.
- The same-hour anomaly baseline reads only the matching hours through the
  index instead of 28 days per metric, and around midnight its band uses the
  neighbouring hour of the adjacent day.
- Incident Slack posts and investigation findings are sent only while
  `alerting.enabled` is on. Investigations that reach Phase 3 send their
  findings when sampling ends, once.
- Investigations started without a scheduler (`serve --no-scheduler`, the MCP
  server, `investigations trigger`) complete after Phase 2 instead of holding
  one of the server's slots for good; an abort during Phase 2 or 3 sticks; on
  startup, investigations that were in Phase 3 are closed whatever their age.
- `webhooks.rate_limit_per_minute` and `ip_rate_limit_per_minute`: 0 turns the
  limit off; missing, negative or non-numeric values use the default.
- `investigator.enabled: false` now stops webhook investigations
  (`POST /webhooks/*` answers 503).
- Agent: the tool output one analysis can collect is capped
  (`agent.tool_result_budget_chars`, default 100000); then the model is asked
  to conclude. `get_table_schema` finds the stored CREATE TABLE behind
  heartbeat rows instead of querying MySQL.

### Changed
- `/api/v1/schemas` lists schemas and tables from the latest snapshots only.
- Query detail totals cover the last 30 days. Full-scan index suggestions use
  query plans captured in the last 24 hours.
- `search_slow_log` (agent) and `seeql_search_slow_log` (MCP) search the last
  `hours` of the slow log: default 24, at most 168.
- `seeql_list_unused_indexes`, `seeql_list_redundant_indexes` and the
  missing-index correlator report the latest snapshot, not every index ever
  seen unused or redundant.
- The anomaly baseline's bootstrap fallback reads at most 28 days.
- A phase-3 high-CPU check ignores CPU readings older than 15 minutes.
- `alerting.incident_max_duration_minutes` is capped at 1440.
- `/api/v1/metrics/*` return about 500 points per series for any range (QPS
  averaged, thread counts at their peak, counters at their last value).
- `/api/v1/queries/{digest}/trend` returns per-interval averages.
- The Queries page and `/api/v1/queries/top` keep 7- and 30-day results, and
  the dashboard's regression check, for 60 seconds.
- Claude requests (Anthropic API and Vertex) mark the tool definitions, system
  prompt and newest message for prompt caching.
- Removed the never-read settings `investigator.queue_depth`,
  `phase1_timeout_seconds`, `phase2_timeout_seconds`,
  `load_guard_cpu_threshold` and `webhooks.callback_enabled`; a config that
  still sets one logs a warning.
- The shipped webhook `default_server_id` is empty: an alert that names no
  server goes to the primary server.
- Docs: the webhook rate limits are per process.

## [0.2.1] — 2026-09-04

### Security
- Patched all fixable HIGH/CRITICAL CVEs Trivy flagged in the 0.2.0 image and
  pinned dependency set: `starlette` → 1.6.0, `cryptography` → 50.0.1, `mcp` →
  1.28.1 (still on the v1 FastMCP API), `PyJWT` → 2.13.0, `pyasn1` → 0.6.4,
  `python-multipart` → 0.0.32, `msgpack` → 1.2.1; `pip` and `setuptools`
  upgraded to patched versions in the Docker image. `fastapi` moved to 0.141.1
  to carry the patched Starlette.
- Two remaining findings (setuptools/msgpack inside pip's vendored `_vendor`
  build machinery) are documented and ignored in `.trivyignore` — they are not
  reachable at container runtime.

### Changed
- CI and the Docker build now install with `-c constraints.txt` (reproducible,
  pinned dependency set), and the container image scan (Trivy, HIGH/CRITICAL,
  gating) now runs on pull requests too — previously only on release tags.

## [0.2.0] — 2026-07-25

### Changed
- **Default agent model is now `gemini-2.5-flash`** (was `claude-opus-4-6`). The
  previous default required Vertex AI / a valid Opus id and would not resolve on
  a plain Anthropic-API setup; Gemini is the lowest-friction default and other
  models are a one-line config change.
- **Configuration is now a single mounted YAML file (Prometheus-style).** Mount
  your config at `/etc/seeql/seeql.yml` (or pass `--config` / set `SEEQL_CONFIG`);
  copy `seeql.example.yml` to start. Connections and the multi-server list live
  only in this file — use a `servers:` block for multiple hosts — with secrets
  injected via `${VAR}`. **Breaking:** the `PROD_DB_*` and `SEEQL_SERVER_*`
  environment overrides were removed; move those into the config file. A small
  set of operational env vars remains (`SEEQL_CONFIG`, `SEEQL_AGENT_ENABLED`,
  `SEEQL_MON_DB_PATH`, `SEEQL_DB_MAX_SIZE_MB`, `SEEQL_LOG_MAX_SIZE_MB`,
  `SEEQL_RETENTION_DAYS`, `SEEQL_LOG_LEVEL`, `SEEQL_ENV`).
- **`seeql run`/`serve` now self-initialize the monitoring schema.** Startup
  previously ran only migrations, which never created the 30-table base schema,
  so a fresh deployment needed a separate `seeql init-db`. The idempotent
  `schema.sql` is now applied on every startup, so the default `seeql serve`
  works against an empty monitoring DB with no manual init step.

### Added
- **OpenAI + any OpenAI-compatible LLM backend.** The agent now supports OpenAI
  (`gpt-*`, `o*`) alongside Claude and Gemini, and — by setting
  `agent.openai_base_url` — any OpenAI-compatible endpoint (Azure OpenAI, Ollama,
  vLLM, Groq, OpenRouter, LM Studio, …), i.e. "bring your own / any other LLM".
  Backend selection is model-name-driven or forced via `agent.provider`
  (`openai` | `anthropic` | `vertex-claude` | `gemini`). Install with the new
  `[openai]` extra (`pip install 'seeql[openai]'`; bundled in the Docker image).
- **Incident replay** (`seeql replay --from X --to Y`, `--incident N`, `--latest`)
  — chronological timeline reconstruction + optional LLM root cause narration
  with graceful timeline-only fallback when no LLM backend is configured.
- **Incident windowing** (`alerting/incidents.py`) — gap-based clustering of
  anomaly events with a max-duration cap. Configurable via
  `alerting.incident_gap_minutes` (default 15) and
  `alerting.incident_max_duration_minutes` (default 120).
- **Anomaly event persistence** — anomaly events now land in a new
  `anomaly_events` table, grouped into `incident_windows`. Backfills
  gracefully on upgrade via the idempotent migration.
- **`seeql incidents list`** — browse detected incidents with status/server/
  limit filtering.
- **Dashboard incidents widget** on the overview page with HTMX auto-refresh
  and ARIA live regions.
- **Slack notifications** for newly-detected incidents (not for extensions).
- **Argparse subparsers** — `seeql check / run / serve / replay / incidents /
  init-db` with legacy `--check / --once / --api` flags still working for
  backward compatibility (deprecation warning emitted).
- **`seeql` console script** via `pyproject.toml` entry point — `pip install
  -e .` gives you a real `seeql` command.
- **LICENSE (Apache 2.0)**, **CHANGELOG.md**, metadata polish in `pyproject.toml`.
- Recent Incidents section in the LLM state report so routine analyses see
  unresolved incident windows from the last 24h.

### Fixed (release audit)
- Retention cleanup now commits before `VACUUM` so deletes are no longer lost.
- Timestamp window comparisons corrected (stored ISO-`T` timestamps vs
  `datetime('now')`).
- DDL capture no longer truncates large `SHOW CREATE TABLE` output.
- Lock-cascade / deadlock storm detection hardened (baselines, cooldowns,
  incident exclusion).
- Agent defaults corrected (ships disabled with a resolvable default model).
- API bearer-token auth middleware added for non-public endpoints.
- SQL literal redaction (default-on) before query text reaches the LLM.

### Fixed
- **`/dashboard/todo` returned a 500 on an empty or sparse database.** The
  route formatted SQL aggregates (`AVG`/`SUM`/`MAX` over query digests, table
  IO, slow-log repeaters, and storage) with format specs like `:.2f` / `:,`;
  when those aggregates came back `NULL` it raised `TypeError: unsupported
  format string passed to NoneType`. Every formatted aggregate is now
  None-coalesced.
- **NULL `digest_text` crashed several views and the state report.**
  `digest_text` is the only nullable column in `query_digest_snapshots`, and
  multiple call sites used `row.get('digest_text', default)[:N]` — where `.get`
  returns `None` for an explicit-NULL value (the default only applies to a
  *missing* key) and the slice then raised `TypeError: 'NoneType' object is not
  subscriptable`. Fixed across the state report (`/api/v1/state-report`), the
  to-do regression list (`/dashboard/todo`), the query-detail partial, and the
  EXPLAIN-failure log line by coalescing before slicing. Added regression tests
  that seed a NULL-`digest_text` row for each surface.
- **LLM agent provider layer hardened.** (1) Gemini responses with no
  `candidates` (safety/recitation blocks, or `MAX_TOKENS` with no content) raised
  `IndexError` and silently killed the analysis — now guarded. (2) Claude-via-
  Vertex failed with a cryptic `No module named 'google.auth'` on a core-only
  install (google-auth ships with the `[gcp]` extra) — now an actionable error
  pointing at `pip install 'seeql[gcp]'`. (3) An unsupported model (e.g. `gpt-4o`)
  was silently swapped for Claude/Gemini — now logs a warning. (4) Replay/RCA
  analyses stored an empty `recommendations` column because the prompt uses a
  singular `### Recommendation` header the parser didn't match — parsing now
  handles both formats. Added the first direct tests for the provider loops.
- **Spurious CRITICAL anomaly when the buffer-pool hit ratio *improved*.**
  `buffer_pool_hit_ratio` intentionally disables high-side detection (a high hit
  ratio is good), but the alert-path z override re-enabled it via `override or
  config["high_z"]`, firing a critical alert — and disagreeing with the state
  report, which used no override. The override now only tightens a side that is
  already active, mirroring the existing `low_z` handling.
- **One malformed `retention.overrides` value aborted the entire daily cleanup.**
  A non-numeric override (e.g. a YAML typo `alert_history: ninety`) raised
  `ValueError` outside the per-table try/except, so no table was cleaned and the
  DB grew unbounded. Bad overrides now fall back to the default with a warning.
- **`query_regression` rule dropped real alerts on NULL `digest_text`.** The
  message sliced `digest_text[:60]` unguarded; a NULL value raised TypeError that
  the engine swallowed, silently discarding a genuine regression alert. Guarded.
- **`seeql doctor` reported the wrong MySQL host.** The "Config loads" and
  "Production MySQL reachable" lines read the legacy `production_db` section for
  display while the actual reachability test used the `servers:` registry, so an
  install configured the documented way showed the stock default `10.0.0.1`. Both
  lines now read the registry's default server.
- **`seeql serve` / `seeql mcp` without their extras printed a raw traceback**
  instead of a friendly "install the `[api]` / `[mcp]` extra" message. Now a
  clear, actionable error.
- **Startup crash where `cryptography`'s native bindings can't load.**
  `collectors/__init__.py` probed GCP availability with a module-level
  `import google.oauth2.service_account`, which eagerly loads the cryptography
  Rust OpenSSL bindings. Because every collection loop imports the package,
  `import collectors` — and therefore the scheduler, `seeql serve`, and the
  `/status` route — pulled in that crypto stack on startup, crashing anywhere
  those bindings can't initialize (e.g. some emulated arm64 environments).
  Availability is now probed with `importlib.util.find_spec` (no import) and
  the `service_account` import is deferred to the only path that needs it
  (loading a service-account key file); pure-MySQL and ADC deployments no
  longer load the crypto stack at all.
- **Buffer Pool Hit Ratio was always 0.** Root cause:
  `information_schema.INNODB_BUFFER_POOL_STATS.HIT_RATE` is an instantaneous
  sample over the last ~1 second and returns 0 when no page gets occur in
  that window. Replaced with a cumulative calculation from
  `Innodb_buffer_pool_reads` / `Innodb_buffer_pool_read_requests` (already
  collected via `SHOW GLOBAL STATUS`). Fix applied to the dashboard,
  Prometheus gauge, and LLM state report — all now show the correct ratio on
  any warm workload.
- **Query detail pane showed parameterized queries with `?` placeholders.**
  The collector was already storing `query_sample_text` (the real SQL with
  actual parameter values), but the dashboard only selected `digest_text`.
  Fixed `partial_query_detail` to prefer `query_sample_text` with a visual
  "sample (real values)" vs "pattern (placeholders)" label. The "Copy
  EXPLAIN" button now produces a runnable statement.
- **Graceful SIGTERM shutdown** — previous `run_scheduler` only caught
  `KeyboardInterrupt` and hard-exited on SIGTERM, risking WAL truncation.
  Now a module-level `threading.Event` + `PRAGMA wal_checkpoint(TRUNCATE)`
  guarantees pending SQLite writes are flushed before exit.
- **Multi-server alert isolation** — `detect_anomalies(server_id)` and all 6
  rule evaluators now accept `server_id`, preventing cross-server false
  positives. Cooldowns are namespaced by server so an alert on one server
  can't suppress the same alert on another.
- **Per-cycle anomaly cache** — `detect_anomalies()` was previously called
  twice per medium loop (once by `state_builder`, once by
  `evaluate_anomaly`) and recomputed all baselines. Now cached by
  `(server_id, z_override, cycle_minute)` with a natural wall-clock eviction.

### Schema
- Two new tables: `anomaly_events`, `incident_windows`. Brings the monitoring
  schema from 24 to 26 tables. Upgrades from older installs get the new
  tables via the idempotent migration on startup.
- Per-table retention overrides in `storage/retention.py`. `incident_windows`
  defaults to 365 days, `anomaly_events` to 90, `ddl_changes` to 365, etc.
  Configurable via `retention.overrides` in `settings.yaml`.

## [0.1.0] — 2026-04-11

Initial public release.

### Collection layer
- 19 collectors across fast (30s) / medium (5m) / slow (30m) loops.
- MySQL connection pooling with multi-server `ServerContext`.
- SQLite monitoring storage (WAL mode).
- `SHOW ENGINE INNODB STATUS` parser.
- GCP Cloud Monitoring API + Cloud Logging slow-query collectors.

### Agent layer
- Structured state builder for LLM consumption.
- LLM agent with tool-use (Gemini via Vertex AI + Claude via Anthropic).
- 8 agent tools for autonomous investigation.

### Alerting layer
- 6 built-in rules (lock_cascade, threads_running_spike, query_regression,
  ddl_change, high_cpu, deadlock_detected).
- 3 channels: Slack, webhook, log.
- Z-score anomaly detection with same-hour-same-weekday baselines.

### API + dashboard
- FastAPI routes + sketch-aesthetic HTMX dashboard.
- Prometheus `/metrics` endpoint with ~20 gauges/counters.
- Index analysis (unused + redundant index detection).
