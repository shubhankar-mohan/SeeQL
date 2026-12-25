# Changelog

All notable changes to SeeQL will be documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security
- Patched the fixable HIGH/CRITICAL CVEs published since 0.2.1: `PyJWT` →
  2.14.0, `anyio` → 4.14.2, `certifi` → 2026.10.18, `mcp` → 1.30.0, `pyasn1` →
  0.6.5, `urllib3` → 2.8.0. The image now also installs Debian security updates.

### Fixed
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
