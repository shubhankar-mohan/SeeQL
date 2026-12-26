"""
Incident replay (Phase 1.6).

Rebuilds a chronological timeline from the persisted monitoring data for a
time window, then optionally passes it to the LLM for root-cause analysis.
If no LLM backend is configured, the timeline alone is still valuable — the
output is a complete postmortem primer a DevOps engineer can read in under
two minutes.

Entry points:
    run_replay(from_ts, to_ts, server_id=None, incident_id=None) -> ReplayResult
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from storage.connection import get_mon_reader
from agent.prompt_safety import one_line as _t
from agent.prompts import REPLAY_SYSTEM_PROMPT, build_replay_prompt
from agent.redact import maybe_redact

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------
@dataclass
class ReplayResult:
    from_ts: str
    to_ts: str
    server_id: str
    incident_id: int | None
    timeline_md: str
    analysis_md: str | None = None
    analysis_id: int | None = None
    severity: str | None = None
    events_by_category: dict[str, int] = field(default_factory=dict)

    def to_markdown(self) -> str:
        hdr = (
            f"# Incident Replay — {self.from_ts} → {self.to_ts}"
            f" ({self.server_id})"
        )
        if self.incident_id is not None:
            hdr += f"  — incident #{self.incident_id}"

        counts = ", ".join(
            f"{k}={v}" for k, v in self.events_by_category.items() if v > 0
        ) or "no events in window"

        body = [
            hdr,
            "",
            f"_Events: {counts}_",
            "",
            "## Timeline",
            "",
            self.timeline_md,
            "",
        ]

        if self.analysis_md:
            body += [
                "## Root Cause Analysis",
                "",
                self.analysis_md,
                "",
            ]
        else:
            body += [
                "## Root Cause Analysis",
                "",
                "_LLM analysis unavailable. Configure GCP credentials "
                "(GOOGLE_APPLICATION_CREDENTIALS + project_id) or "
                "ANTHROPIC_API_KEY for automated root cause narration. "
                "The timeline above is still a complete postmortem primer._",
                "",
            ]
        return "\n".join(body)


# ---------------------------------------------------------------------------
# Timeline builder
# ---------------------------------------------------------------------------
_TIMELINE_ANOMALIES = """
SELECT detected_at AS ts,
       metric_name, current_value, baseline_mean, z_score, severity, direction
FROM anomaly_events
WHERE server_id = ? AND detected_at BETWEEN ? AND ?
ORDER BY detected_at ASC
"""

_TIMELINE_LOCK_WAITS = """
SELECT snapshot_time AS ts,
       waiting_pid, blocking_pid, wait_seconds, waiting_query, blocking_query
FROM lock_wait_snapshots
WHERE server_id = ? AND snapshot_time BETWEEN ? AND ?
ORDER BY snapshot_time ASC
"""

_TIMELINE_DDL = """
SELECT detected_at AS ts,
       table_schema, table_name, change_type
FROM ddl_changes
WHERE server_id = ? AND detected_at BETWEEN ? AND ?
ORDER BY detected_at ASC
"""

_TIMELINE_DEADLOCKS = """
SELECT snapshot_time AS ts, section_name
FROM innodb_status_snapshots
WHERE server_id = ?
  AND section_name = 'LATEST DETECTED DEADLOCK'
  AND snapshot_time BETWEEN ? AND ?
ORDER BY snapshot_time ASC
"""

_TIMELINE_THREADS = """
SELECT snapshot_time AS ts, raw_value
FROM global_status_snapshots
WHERE server_id = ?
  AND variable_name = 'Threads_running'
  AND snapshot_time BETWEEN ? AND ?
ORDER BY snapshot_time ASC
"""


def _pad_window(from_ts: str, to_ts: str, minutes: int = 5) -> tuple[str, str]:
    """Widen [from_ts, to_ts] by `minutes` on each side for the timeline
    queries below (P3-11). An exact BETWEEN was silently dropping boundary
    events -- e.g. the very anomaly that triggered the incident window,
    landing at/just before `from_ts`. The ORIGINAL from_ts/to_ts are still
    what the caller (run_replay) shows in the replay header; only the local
    copies used to query are padded.

    Falls back to the unpadded strings on any parse failure -- padding is a
    nice-to-have, not a correctness requirement.
    """
    try:
        start = datetime.fromisoformat(from_ts) - timedelta(minutes=minutes)
        end = datetime.fromisoformat(to_ts) + timedelta(minutes=minutes)
        return start.isoformat(), end.isoformat()
    except (ValueError, TypeError):
        return from_ts, to_ts


# Most lines each category contributes to the timeline. The timeline is
# the replay prompt, and a busy day has tens of thousands of anomaly rows and
# thousands of deadlock snapshots, so every category is sampled evenly
# across the window. The counts in events_by_category stay exact, and the
# timeline says how many lines it left out.
_MAX_TIMELINE_LINES = {
    "anomalies": 100,
    "lock_waits": 50,
    "ddl_changes": 50,
    "deadlocks": 20,
    "threads_samples": 10,
}


def _sample_evenly(rows, cap: int) -> tuple[list, int]:
    """Return (at most `cap` rows evenly spaced across `rows`, total count).

    Streams `rows` in one pass and keeps O(cap) of them: it keeps every
    `step`-th row and doubles `step` whenever the buffer passes 2*cap. The
    first row is always kept, so the event that opened the window is never
    dropped.
    """
    kept: list = []
    step = 1
    total = 0
    for i, row in enumerate(rows):
        total = i + 1
        if i % step == 0:
            kept.append(row)
            if len(kept) > 2 * cap:
                kept = kept[::2]
                step *= 2
    if len(kept) > cap:
        last = len(kept) - 1
        kept = [kept[round(k * last / (cap - 1))] for k in range(cap)] if cap > 1 else kept[:1]
    return kept, total


def _build_timeline(server_id: str, from_ts: str, to_ts: str) -> tuple[str, dict]:
    """Run all timeline queries, interleave by timestamp, return markdown + counts.

    Each category is capped at `_MAX_TIMELINE_LINES` (sampled evenly across
    the window); `counts` always carries the full per-category totals. Every
    value from the database goes through `_t` (prompt_safety.one_line), so
    a name holding a newline cannot start a timeline line of its own; the
    replay and investigator prompts fence the whole timeline.
    """
    events: list[tuple[str, str]] = []
    notes: list[str] = []
    counts = {
        "anomalies": 0,
        "lock_waits": 0,
        "ddl_changes": 0,
        "deadlocks": 0,
        "threads_samples": 0,
    }

    def _note_sampled(category: str, shown: int, total: int, detail: str = "") -> None:
        if shown < total:
            notes.append(
                f"_{category}: showing {shown} of {total} {category} "
                f"(evenly sampled across the window){detail}_"
            )

    q_from, q_to = _pad_window(from_ts, to_ts)

    with get_mon_reader() as conn:
        # Anomalies: sampled, plus a per-metric tally so the model still sees
        # which metrics dominated the window.
        by_metric: dict[str, list] = {}

        def _anomaly_rows():
            for row in conn.execute(_TIMELINE_ANOMALIES, (server_id, q_from, q_to)):
                tally = by_metric.setdefault(row["metric_name"], [0, 0.0])
                tally[0] += 1
                tally[1] = max(tally[1], abs(row["z_score"] or 0))
                yield row

        rows, total = _sample_evenly(_anomaly_rows(), _MAX_TIMELINE_LINES["anomalies"])
        counts["anomalies"] = total
        for row in rows:
            # current_value/baseline_mean/z_score are NOT NULL in schema.sql
            # today, but guard the format specs anyway (`or 0`) -- a NULL
            # here used to raise TypeError and take down the WHOLE timeline
            # via run_replay's broad except, not just this one line (P1-17).
            events.append((
                row["ts"],
                f"**ANOMALY** [{_t(row['severity'])}] `{_t(row['metric_name'])}` "
                f"= {row['current_value'] or 0:.2f} "
                f"(baseline {row['baseline_mean'] or 0:.2f}, "
                f"z={row['z_score'] or 0:.1f}, "
                f"{_t(row['direction'])})",
            ))
        top = sorted(by_metric.items(), key=lambda kv: -kv[1][0])[:10]
        _note_sampled(
            "anomalies", len(rows), total,
            "; by metric: " + ", ".join(
                f"{_t(name)}: {n} (max |z| {z:.1f})" for name, (n, z) in top
            ),
        )

        # Lock waits (P1-14): a real lock cascade -- the exact incident type
        # replay exists to explain -- produces one row per polling cycle.
        # Redact the waiting query text (P0-9) as it goes into the timeline.
        rows, total = _sample_evenly(
            conn.execute(_TIMELINE_LOCK_WAITS, (server_id, q_from, q_to)),
            _MAX_TIMELINE_LINES["lock_waits"],
        )
        counts["lock_waits"] = total
        for row in rows:
            wq = _t(maybe_redact(row["waiting_query"]), 80)
            events.append((
                row["ts"],
                f"**LOCK** pid={_t(row['waiting_pid'])} waiting {_t(row['wait_seconds'])}s "
                f"for pid={_t(row['blocking_pid'])} — `{wq}`",
            ))
        _note_sampled("lock_waits", len(rows), total)

        rows, total = _sample_evenly(
            conn.execute(_TIMELINE_DDL, (server_id, q_from, q_to)),
            _MAX_TIMELINE_LINES["ddl_changes"],
        )
        counts["ddl_changes"] = total
        for row in rows:
            events.append((
                row["ts"],
                f"**DDL** {_t(row['change_type'])} on "
                f"`{_t(row['table_schema'])}.{_t(row['table_name'])}`",
            ))
        _note_sampled("ddl_changes", len(rows), total)

        rows, total = _sample_evenly(
            conn.execute(_TIMELINE_DEADLOCKS, (server_id, q_from, q_to)),
            _MAX_TIMELINE_LINES["deadlocks"],
        )
        counts["deadlocks"] = total
        for row in rows:
            events.append((
                row["ts"],
                "**DEADLOCK** — see innodb_status_snapshots for full graph",
            ))
        _note_sampled("deadlocks", len(rows), total)

        # Threads: a handful of samples show the shape; more drown the LLM.
        rows, total = _sample_evenly(
            conn.execute(_TIMELINE_THREADS, (server_id, q_from, q_to)),
            _MAX_TIMELINE_LINES["threads_samples"],
        )
        counts["threads_samples"] = total
        for row in rows:
            events.append((
                row["ts"],
                f"_threads_running_ = {_t(row['raw_value'])}",
            ))

    events.sort(key=lambda e: e[0] or "")

    if not events:
        return ("_No events recorded in this window._", counts)

    lines = notes + ([""] if notes else []) + [f"- `{_t(ts)}` — {msg}" for ts, msg in events]
    return ("\n".join(lines), counts)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def run_replay(
    from_ts: str,
    to_ts: str,
    server_id: str | None = None,
    incident_id: int | None = None,
) -> ReplayResult:
    """
    Run a full replay: timeline + LLM analysis + incident linking.

    The replay is resilient to partial failures:
      - If timeline construction fails, we still return a (probably empty)
        ReplayResult — the caller can distinguish this from "no events".
      - If the LLM call fails or no backend is configured, we return the
        timeline-only form with analysis_md=None.
      - If the incident linking update fails, we log and continue — the
        replay output is still useful.
    """
    if server_id is None:
        try:
            from config.server_registry import get_server_registry
            server_id = get_server_registry().get_default_server_id()
        except Exception:
            server_id = "default"

    try:
        timeline_md, counts = _build_timeline(server_id, from_ts, to_ts)
    except Exception as e:
        logger.warning(f"Timeline build failed: {e}")
        timeline_md = f"_Timeline unavailable: {e}_"
        counts = {}

    result = ReplayResult(
        from_ts=from_ts,
        to_ts=to_ts,
        server_id=server_id,
        incident_id=incident_id,
        timeline_md=timeline_md,
        events_by_category=counts,
    )

    # LLM analysis — best-effort, never blocks returning the timeline
    try:
        from agent.llm_agent import run_llm_analysis

        # Window, server and timeline are one-lined / fenced by the builder.
        prompt = build_replay_prompt(
            from_ts=from_ts,
            to_ts=to_ts,
            server_id=server_id,
            incident_id=incident_id,
            timeline=timeline_md,
        )
        llm = run_llm_analysis(
            prompt=prompt,
            analysis_type="replay",
            server_id=server_id,
            incident_id=incident_id,
            system_prompt=REPLAY_SYSTEM_PROMPT,
        )
        result.analysis_md = llm.get("text")
        result.analysis_id = llm.get("analysis_id")
        result.severity = llm.get("severity")
        # Incident -> analysis linking (when incident_id is set) is handled
        # inside run_llm_analysis via alerting.incidents.set_incident_analysis.
    except RuntimeError as e:
        # _detect_backend returned None — no LLM configured
        logger.info(f"Replay LLM unavailable: {e} — timeline-only replay")
    except Exception as e:
        logger.warning(f"Replay LLM analysis failed: {e}")

    return result
