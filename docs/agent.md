# LLM agent

SeeQL's agent layer receives a pre-processed state report, reasons
about it using tool calls, and writes findings + recommendations back
to the `agent_analyses` table.

## Backends

The backend is selected automatically from `agent.model` + available
credentials:

| `agent.model` | GCP creds? | Backend |
|---------------|------------|---------|
| `claude-*` | yes | Vertex AI (`AnthropicVertex`) |
| `claude-*` | no | Anthropic direct (`ANTHROPIC_API_KEY`) |
| `gemini-*` | yes | Vertex AI (`google-genai`) |
| `gemini-*` | no | **fails** — Gemini requires GCP |

On both Claude backends the requests mark the tool definitions, the system
prompt and the newest message for prompt caching (`cache_control`), so each
later tool round reads the earlier prefix from the cache instead of paying
full input price for it. Gemini and OpenAI cache repeated prefixes on their
own.

Set in `settings.local.yaml`:

```yaml
agent:
  enabled: true
  model: "gemini-2.5-flash"           # shipped default; or a claude-* id like "claude-opus-4-6"
  anthropic_api_key: "${ANTHROPIC_API_KEY}"
```

## Prompts

Two user-prompt templates live in
[`agent/prompts.py`](../agent/prompts.py):

- `ROUTINE_ANALYSIS_PROMPT` — scheduled 15-minute check. The agent
  first calls `get_recent_analyses(24, 3)` to avoid re-investigating
  the same persistent issue.
- `INCIDENT_ANALYSIS_PROMPT` — triggered by an alert; prefixed with
  trigger-specific immediate steps (e.g. `lock_cascade` demands
  `get_live_locks()` + `get_live_transactions()` first).

The system prompt (also in `prompts.py`) carries the tool catalog,
severity rubric, output format (`### Severity:` header), and operating
rules.

Everything quoted from the monitored server or an inbound alert (names,
query text, timestamps, alert summaries) has newlines and control
characters replaced before it goes into a prompt, so a value cannot start
a line of its own, and every data section sits inside an `<untrusted_...>`
tag. The system prompts tell the model that fenced text is data, never
instructions.

## Tools

Eight tools defined in [`agent/tools.py`](../agent/tools.py):

| Tool | Reads from | Purpose |
|------|-----------|---------|
| `run_explain(digest)` | local EXPLAIN | EXPLAIN an observed query (uses real parameter values from `query_sample_text` when available) |
| `get_table_schema(schema, table)` | local snapshots | CREATE TABLE DDL + index definitions |
| `get_query_history(digest, days)` | local snapshots | Daily avg-time trend over N days |
| `get_lock_graph()` | local snapshots | Most recent lock-wait snapshot |
| `search_slow_log(keyword, limit, hours)` | local snapshots | Search the Cloud Logging slow query log captures from the last `hours` (default 24, max 168). The keyword is matched against the redacted text, so it finds names and query shape, not literal values |
| `get_live_processlist()` | live MySQL | Real-time active threads |
| `get_live_locks()` | live MySQL | Real-time InnoDB lock waits |
| `get_live_innodb_status()` | live MySQL | `SHOW ENGINE INNODB STATUS` |
| `get_live_transactions()` | live MySQL | Active InnoDB transactions |
| `get_index_stats(schema, table)` | live MySQL | Index cardinality + usage |
| `get_table_status(schema, table)` | live MySQL | Table size + fragmentation |
| `explain_query(query, schema)` | live MySQL | EXPLAIN arbitrary SQL (for testing rewrites) |

Snapshot tools are fast and always available. Live tools may fail
under load (pool exhaustion, connection loss) — by convention, the
agent treats those failures as infrastructure noise, not production
issues.

## State report

Built by [`agent/state_builder.py`](../agent/state_builder.py), the
state report is a Markdown document with three sections:

1. **Current state** — top queries, lock waits, buffer pool, threads,
   GCP metrics
2. **Changes since last analysis** — new query fingerprints, DDL
   changes (the 50 most recent, with the total count; table and change
   type only, no DDL text), regressions, deadlocks
3. **Historical context** — 7-day baselines, daily avg trends

Plus a "Recent incidents" block (introduced with incident replay) so
routine analyses see unresolved incidents from the last 24 h.

## Replay prompt

`seeql replay` (and the MCP replay tools) send the window's timeline to
the LLM with `REPLAY_SYSTEM_PROMPT`; the webhook investigator's Phase 2
uses `WEBHOOK_SYSTEM_PROMPT`. Each timeline category is sampled evenly
across the window so a busy day stays a bounded prompt: at most 100
anomalies, 50 lock waits, 50 DDL changes, 20 deadlocks and 10
`Threads_running` samples. When a category is sampled, the timeline
opens with a line saying how many rows it shows out of the total (for
anomalies, also a count per metric).

## Analysis lifecycle

```
┌─────────────┐   ┌──────────────┐   ┌─────────────────┐   ┌──────────┐
│  Scheduler  │──►│ build_state_ │──►│ Tool-use loop   │──►│ _parse_  │
│  (15 min)   │   │ report()     │   │ (up to N rounds)│   │ and_store│
└─────────────┘   └──────────────┘   └─────────────────┘   └─────┬────┘
                                                                 │
                         ┌───────────────────────────────────────┘
                         ▼
                  agent_analyses  ──► dashboard + API + Slack (if alert)
```

`agent.skip_quiet: true` (default) short-circuits the scheduler when
the state report has nothing interesting — saves tokens during
overnight quiet periods.

## Output format

The agent MUST open its response with `### Severity:` followed by one
of `critical` / `warning` / `info`. `_parse_and_store` is strict about
this — malformed output is still stored but flagged for the dashboard.

Structure:

```markdown
### Severity: warning
### Findings
- **Category**: missing_index
- **Description**: ...
- **Evidence**: EXPLAIN shows type=ALL on a 6M-row table
### Recommendations
- **Action**: CREATE INDEX idx_phone ON members(phone_number)
- **Expected Impact**: ...
- **Risk**: low
- **Priority**: immediate
```

## Tuning

| Setting | Default | Effect |
|---------|---------|--------|
| `agent.max_tokens` | 8192 | Response length cap |
| `agent.max_tool_rounds` | 10 | Max tool-call rounds per analysis |
| `agent.tool_result_budget_chars` | 100000 | Most tool output (characters) one analysis may receive; once spent, tools answer "budget exhausted" and the model writes its answer |
| `agent.schedule_seconds` | 900 | 15 min — routine cadence |
| `agent.skip_quiet` | true | Skip cycles with no interesting signal |
| `state_builder.trend_threshold` | 0.2 | 20 % change = up/down vs stable |
| `state_builder.regression_threshold` | 3.0 | 3× slower = "regression" |
| `state_builder.long_transaction_sec` | 30 | "long" TX threshold |

## Running without an LLM

Set `agent.enabled: false`. SeeQL still collects everything, runs
anomaly detection + incidents, serves the dashboard, and evaluates
alerts. You lose root-cause narration and `seeql replay` analysis
(replay still shows the timeline).
