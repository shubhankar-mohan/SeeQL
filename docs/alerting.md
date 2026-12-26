# Alerting

SeeQL ships **7 deterministic rules** plus **1 statistical anomaly
detection rule** = 8 configured. All are individually toggleable,
tunable, and per-channel routable.

Each rule is evaluated after the loop that collects its data:
`lock_cascade` after every fast loop (default every 30 s), the other rules
after every medium loop (default every 5 min). `anomaly_detection` reuses
the baselines the medium loop's anomaly pipeline just computed, so it adds
no queries. Firings land in `alert_history` and optionally fan out to
Slack, a generic webhook, or the log.

## Rule catalog

### `lock_cascade` — critical

**Triggers when:** `lock_wait_snapshots.lock_count >= min_count`
**AND** `max_wait_seconds >= min_wait_seconds`.

```yaml
lock_cascade:
  enabled: true
  severity: critical
  min_count: 3
  min_wait_seconds: 10
  cooldown_minutes: 5
  channels: [slack, log]
```

Tune `min_count` up if you normally run with many concurrent
short-lived locks; tune `min_wait_seconds` down to catch cascades
earlier (but risk noise).

### `threads_running_spike` — warning

**Triggers when:** current `Threads_running` exceeds `multiplier` ×
the 24-hour baseline average.

```yaml
threads_running_spike:
  enabled: true
  severity: warning
  multiplier: 4                       # 4× baseline
  cooldown_minutes: 15
  channels: [slack, log]
```

### `query_regression` — warning

**Triggers when:** any query digest's average time in the last hour is
`threshold` × its average over the 7 days before, and at least
`min_recent_avg_sec` (default 0.01 s). Each average is the window's
increase in total time divided by its increase in executions, not the
lifetime average MySQL reports, which barely moves for a query with a
long history.

```yaml
query_regression:
  enabled: true
  severity: warning
  threshold: 5.0                      # 5× slower
  cooldown_minutes: 30
  channels: [slack, log]
```

### `ddl_change` — info

**Triggers when:** schema snapshot detects a change in any table —
column added/removed, index added/removed, type changed. Stored in
`ddl_changes` with before/after DDL. Each change is alerted once: the
rule only reports changes newer than the newest one it already alerted
(kept in `alert_history`, so a restart does not repeat them).

```yaml
ddl_change:
  enabled: true
  severity: info
  cooldown_minutes: 0                 # Every DDL is notable; each alerts once
  channels: [slack, log]
```

### `high_cpu` — warning

**Triggers when:** Cloud SQL CPU utilization exceeds `threshold` (0–1).
Requires the `[gcp]` extra + `gcp.project_id` configured; otherwise
this rule is a no-op.

```yaml
high_cpu:
  enabled: true
  severity: warning
  threshold: 0.85                     # 85 %
  cooldown_minutes: 15
  channels: [slack, log]
```

### `high_memory` — warning

**Triggers when:** Cloud SQL memory utilization exceeds `threshold`
(0–1). Same GCP dependency as `high_cpu` — requires the `[gcp]` extra +
`gcp.project_id` configured; otherwise this rule is a no-op.

```yaml
high_memory:
  enabled: true
  severity: warning
  threshold: 0.85                     # 85 %
  cooldown_minutes: 15
  channels: [slack, log]
```

### `deadlock_detected` — critical

**Triggers when:** the `SHOW ENGINE INNODB STATUS` parser finds a new
"LATEST DETECTED DEADLOCK" section since the last cycle.

```yaml
deadlock_detected:
  enabled: true
  severity: critical
  cooldown_minutes: 5
  channels: [slack, log]
```

### `anomaly_detection` — warning

**Triggers when:** any of 7 tracked metrics has a z-score above
`z_threshold` vs its same-hour-same-weekday baseline over 28 days
(with fallbacks to 24-hour and all-data baselines for cold starts).
Escalates to `critical` when z ≥ 1.5× `z_threshold`.

```yaml
anomaly_detection:
  enabled: true
  severity: warning
  z_threshold: 3.0                    # Standard deviations
  cooldown_minutes: 30
  channels: [slack, log]
```

**Baseline warm-up.** The same-hour-same-weekday baseline is only as good
as the history behind it, and it fills in gradually after install. Each
calendar week contributes just one instance of any given weekday, so a
genuinely representative same-hour baseline needs several weeks of data to
accumulate — up to the full 28-day window. To reach a usable sample count
sooner, the same-hour query matches a **±1-hour band** (the current UTC
hour and its two neighbours; around midnight that crosses into the
adjacent day) rather than an exact hour, tripling the rows that qualify
for each matching weekday. `min_samples` ranges from 3 to 5
depending on the metric (3 for most; `threads_connected`,
`memory_utilization`, and `buffer_pool_hit_ratio` require 5) — until the
preferred window holds at least that many samples, `compute_baseline()`
falls back to the all-data baseline (every sample of the last 28 days older
than 10 minutes), so anomaly detection works from early on but off a
coarser, non-seasonal band. In practice, sensitivity ramps up over roughly
the first few weeks as same-weekday history builds and detection shifts
onto the tighter weekly-seasonal baseline. (Metrics configured without a
weekly pattern — e.g. `threads_connected`, `memory_utilization` — use a
rolling 24-hour baseline as their primary window instead, with the same
all-data fallback.)

**Incident time in the baseline.** Samples inside a recorded incident
window are left out of a baseline, so an ongoing incident does not raise
the bar it is measured against. When incident windows cover more than half
of a baseline's window, every sample is kept instead: incidents that
frequent are what those hours normally look like, and leaving them out
would keep only the quiet minority, a stddev that shrinks with each new
incident until ordinary values read as anomalies. The all-data fallback
follows the same rule.

Tracked metrics (from `alerting/anomaly.py`):

- `threads_running`
- `threads_connected`
- `qps`
- `lock_frequency`
- `cpu_utilization` — GCP images only (`[gcp]` extra + `gcp.project_id`)
- `memory_utilization` — GCP images only (`[gcp]` extra + `gcp.project_id`)
- `buffer_pool_hit_ratio`

Anomaly events persist to `anomaly_events` and feed the incident
windowing logic — see [incidents.md](incidents.md).

## Channels

### Slack

```yaml
slack:
  enabled: true
  webhook_url: "${SLACK_WEBHOOK_URL}"
```

Messages use block-kit formatting with severity-coloured sidebars. New
incidents get their own Slack message; incident extensions do not.
Incident messages, like rule alerts, are sent only while `alerting.enabled`
is `true`.

Webhook investigations (see [api.md](api.md#investigations)) send one
message per investigation when it completes, whether that is after triage,
after the LLM phase, or when Phase 3 sampling ends (the problem cleared or
the time cap was reached). It goes to every enabled channel, again only
while `alerting.enabled` is `true`. Aborted investigations send nothing.

### Generic webhook

```yaml
webhook:
  enabled: true
  url: "https://your-endpoint.com/alerts"
  headers:
    Authorization: "Bearer ${WEBHOOK_TOKEN}"
```

POST body:

```json
{
  "rule": "lock_cascade",
  "severity": "critical",
  "server_id": "default",
  "triggered_at": "2026-04-10T03:12:00",
  "summary": "3 lock waits, max wait 14s",
  "details": { ... }
}
```

### Log

```yaml
log:
  enabled: true                       # Always-on fallback
```

Writes to `logs/dba_agent.log` at WARNING level. Useful as a
belt-and-suspenders when Slack / webhook channels fail silently.

## Cooldowns

Each rule's `cooldown_minutes` suppresses the same rule firing for the
same server within the window. Multi-server deployments track
cooldowns per `(rule, server_id)`, so one server's alert storm doesn't
silence another server.

The cooldown starts whenever a rule fires, whether or not a channel
delivered it, so a persisting condition is recorded once per cooldown
(one `alert_history` row, one log line) even with Slack disabled. If
Slack or the webhook fails, the same alert is re-sent to that channel
after 1, 2, 4, 8 and 16 minutes, without firing the rule again; a
successful retry marks the stored alert delivered. Retries are kept in
memory, so after a restart a rule whose last alert was never delivered
may fire once more.

## Testing

```bash
curl -X POST http://localhost:8080/api/v1/alerts/test
```

Fires a fake "test" alert to every enabled channel. Use this to verify
Slack webhooks, Bearer tokens, etc. without waiting for a real event.

## Disabling

Any rule can be `enabled: false`. The entire alerting layer can be
turned off with:

```yaml
alerting:
  enabled: false
```

Collectors, anomaly detection, and incident windowing continue running
— only the rule-firing / channel-fanout layer is skipped, including the
Slack message for a new incident (the incident is still recorded) and the
message for a completed investigation (the investigation still runs).
