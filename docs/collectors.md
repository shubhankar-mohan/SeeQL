# Collectors

SeeQL ships 19 collectors split across three schedulers. Each collector
extends `BaseCollector` (`collectors/base.py`), implements `name`,
`collect()`, and `store()`, and runs in its own try/except so one
failure doesn't cascade.

All collector SQL lives in [`collectors/queries.py`](../collectors/queries.py)
— nothing inline. Audit-friendly by design.

## Fast loop — every 30 s (4 collectors)

"Is the server on fire right now?" checks.

| Collector | Reads | Writes to | Purpose |
|-----------|-------|-----------|---------|
| `processlist` | `performance_schema.threads` | `processlist_snapshots` | Active threads, who's running what |
| `lock_waits` | `performance_schema.data_lock_waits` | `lock_wait_snapshots` | Current InnoDB lock waits with the waiting + blocking queries |
| `transactions` | `information_schema.innodb_trx` | `active_transactions` | Long-running transactions, rows locked |
| `metadata_locks` | `performance_schema.metadata_locks` | `metadata_locks` | DDL blocking detection |

## Medium loop — every 5 min (11 collectors)

Aggregated stats; the bulk of what the LLM agent sees.

| Collector | Reads | Writes to | Purpose |
|-----------|-------|-----------|---------|
| `query_digests` | `performance_schema.events_statements_summary_by_digest` | `query_digest_snapshots` | Query fingerprints with timing/row stats — the single most important data. Counters are cumulative; readers report a window as the sum of increases between snapshots ([api/digest_window.py](../api/digest_window.py)) |
| `wait_events` | `performance_schema.events_waits_summary_global_by_event_name` | `wait_event_snapshots` | What MySQL is waiting on |
| `table_io` | `performance_schema.table_io_waits_summary_by_table` | `table_io_snapshots` | Per-table read/write IO |
| `innodb_metrics` | `information_schema.INNODB_METRICS` | `innodb_metric_snapshots` | 300+ InnoDB counters |
| `buffer_pool` | `information_schema.INNODB_BUFFER_POOL_STATS` | `buffer_pool_snapshots` | Cache effectiveness |
| `global_status` | `SHOW GLOBAL STATUS` | `global_status_snapshots` | Cumulative counters → deltas for QPS / lock waits |
| `innodb_status` | `SHOW ENGINE INNODB STATUS` | `innodb_status_snapshots` | Deadlock parsing ([parsers/innodb_status.py](../parsers/innodb_status.py)) |
| `execution_stages` | `performance_schema.events_stages_summary_global_by_event_name` | `execution_stage_snapshots` | Time breakdown per execution stage |
| `explain_capture` | `EXPLAIN FORMAT=JSON <top queries>` | `explain_plans` | Auto-EXPLAIN for the top-N expensive queries |
| `gcp_metrics` (opt.) | Cloud Monitoring API | `gcp_metric_snapshots` | CPU, memory, disk, network for Cloud SQL |
| `gcp_slow_log` (opt.) | Cloud Logging API | `slow_query_log` | Cloud SQL slow query log: each entry once, at its own timestamp, up to 5000 per cycle (the rest next cycle) |

GCP collectors require the `[gcp]` extra AND a configured
`gcp.project_id` — see [E003](errors/E003.md) for fallbacks.

## Slow loop — every 30 min (4 collectors)

Schema + index analysis — rare events, heavy queries.

| Collector | Reads | Writes to | Purpose |
|-----------|-------|-----------|---------|
| `schema_snapshot` | `information_schema.COLUMNS` + `STATISTICS` + `SHOW CREATE TABLE` | `schema_snapshots`, `ddl_changes` | Schema + index fingerprints; diff against last snapshot to detect DDL changes. `SHOW CREATE TABLE` runs for changed and new tables, and once a week per table otherwise (at most 250 a cycle), so each `ddl_changes` row carries the previous CREATE TABLE as `old_ddl`. A table's row is stored only when it changed (fingerprints, a size move over 1% and 1 MB, a stored CREATE TABLE) or every `slow_loop.snapshot_heartbeat_hours` (6); a table no longer found gets one `dropped` row |
| `unused_indexes` | `sys.schema_unused_indexes` | `unused_index_snapshots` | Indexes with zero reads; the full list, stored when it changes or every heartbeat |
| `redundant_indexes` | `sys.schema_redundant_indexes` | `redundant_index_snapshots` | Prefix-duplicate indexes; stored like `unused_indexes` |
| `global_variables` | `SHOW GLOBAL VARIABLES` | `global_variable_snapshots` | Config drift detection |

## Retention loop — daily

Not a collector — a maintenance job. Deletes rows older than
`retention.days` (default 90) from every table. A few event tables keep
their own built-in period instead:

| Table | Built-in retention |
|-------|-------------------|
| `incident_windows`, `ddl_changes` | 365 d |
| `agent_analyses`, `alert_history`, `inbound_alerts`, `investigations`, `investigation_findings` | 180 d |
| `anomaly_events` | 90 d |
| `investigation_samples` | 30 d |
| everything else | `retention.days` (90 d) |

Anomaly events and analyses that a kept incident window links to are kept
as long as the window.

Any table can get its own period under `retention.overrides` (for
example `processlist_snapshots: 7`); an override wins over both.

Auto-shrink: when live data passes 90% of `monitoring_db.max_size_mb`
(default 5 GB), the tables on `retention.days` are shortened just enough
to fit; see [config.md](config.md#retention). Tables with a built-in or
overridden period keep it.

## Permissions

All MySQL collectors run as the `dba_agent` user with:

```sql
GRANT SELECT, PROCESS ON *.* TO 'dba_agent'@'%';
```

That's it. No writes, no `SUPER`, no DBA-level access.

## Adding a new collector

1. Subclass `BaseCollector` in the appropriate loop module
   (`fast_loop.py`, `medium_loop.py`, `slow_loop.py`).
2. Implement `name`, `collect()`, and `store()`.
3. Put any SQL in `collectors/queries.py` — never inline.
4. Add the schema to `storage/schema.sql` and a writer in
   `storage/writer.py`.
5. Register the instance in the loop's `*_COLLECTORS` list.
6. Write a test in `tests/test_collectors.py`.

See `collectors/query_digests.py` for a minimal reference.
