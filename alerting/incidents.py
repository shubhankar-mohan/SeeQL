"""
Incident window builder (Phase 1.4).

Groups rows in `anomaly_events` into `incident_windows` using gap-based
clustering with a max-duration cap:

1. Query ungrouped events (incident_id IS NULL) for a server, ordered by time.
2. For each event, find the nearest OPEN incident for this server (status
   'detected' or 'analyzed' — i.e. not yet 'resolved') whose span widened by
   `incident_gap_minutes` on both sides contains the event AND whose total
   duration, with the event added, stays under
   `incident_max_duration_minutes`.
3. If found, extend that incident (widen start/end, merge metric, bump
   count, upgrade severity). Otherwise create a new one.
4. Set `incident_id` on the event.

All writes happen inside a single connection so `event_count` and
`anomaly_events.incident_id` can't drift on crash — SQLite's default
autocommit-on-exit gives us transaction semantics for the whole batch.

Returns the list of newly-created incident IDs so the scheduler can fire a
Slack notification (see Phase 1.11) and an LLM analysis only for *new*
incidents — not for extensions of existing ones, and not for continuations:
a window opened within the continuation period (the larger of the gap and
`incident_resolve_quiet_minutes`) after another window on the same server
that shares a metric is the same condition coming back — after a
max-duration split or a flap — so it is recorded but not announced (see
_continued_from).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from config import get_config
from storage.connection import get_mon_connection, get_mon_reader

logger = logging.getLogger(__name__)


# Severity ordering: higher rank overrides lower when merging events
_SEVERITY_RANK = {"warning": 1, "critical": 2}


def _gap_minutes() -> int:
    """Max gap (minutes) between consecutive events in one incident."""
    return int(
        get_config().get("alerting", {}).get("incident_gap_minutes", 15)
    )


def _later_timestamp(a: str, b: str) -> str:
    """Return whichever of two timestamp strings is later, without rewinding.

    Comparison is done on a format-normalized copy (the `T`/space date-time
    separator is unified) so a stray formatting difference between the two
    inputs can't flip the ordering, but the ORIGINAL (un-normalized) string of
    the later timestamp is what gets returned/stored — callers should not see
    their T-format rewritten. Plain string comparison is safe here because
    every timestamp in this codebase is zero-padded ISO-8601 in UTC, which
    sorts lexicographically in chronological order.
    """
    norm_a = a.replace("T", " ")
    norm_b = b.replace("T", " ")
    return a if norm_a >= norm_b else b


def _earlier_timestamp(a: str, b: str) -> str:
    """Mirror of _later_timestamp: whichever of two timestamps is earlier,
    returned in its original format."""
    return a if a.replace("T", " ") <= b.replace("T", " ") else b


# No incident window spans more than this, whatever the config says. Baseline
# queries rely on it: the windows that contain a moment t all started at or
# after t minus this, so they are found with a short index range instead of
# walking every window ever recorded (thousands, kept for a year).
MAX_WINDOW_MINUTES = 1440
# SQLite modifier for that lookback, for the queries that exclude incident time.
WINDOW_LOOKBACK = f"-{MAX_WINDOW_MINUTES} minutes"


def _max_duration_minutes() -> int:
    """Cap on total incident duration. Events beyond this start a new incident."""
    configured = int(
        get_config()
        .get("alerting", {})
        .get("incident_max_duration_minutes", 120)
    )
    if configured > MAX_WINDOW_MINUTES:
        logger.warning(
            "alerting.incident_max_duration_minutes=%d is above the %d-minute limit; using %d",
            configured, MAX_WINDOW_MINUTES, MAX_WINDOW_MINUTES,
        )
        return MAX_WINDOW_MINUTES
    return configured


def _resolve_quiet_minutes() -> int:
    """How long an incident's metrics must be quiet before it's auto-resolved."""
    return int(
        get_config()
        .get("alerting", {})
        .get("incident_resolve_quiet_minutes", 30)
    )


def _continuation_minutes() -> int:
    """How soon after a window ends a new window on the same metric still
    counts as the same condition. A max-duration split opens the next window
    within the gap; a flapping metric returns before the resolve sweep's
    quiet period has passed."""
    return max(_gap_minutes(), _resolve_quiet_minutes())


def update_windows(server_id: str) -> list[int]:
    """
    Process ungrouped anomaly events for one server.

    Returns:
        IDs of the NEWLY-CREATED incident windows that are new incidents
        (empty list if all events were attached to existing open incidents
        or only opened continuations of a recent window). Used by the
        scheduler to fire Slack notifications and LLM analyses only on new
        incidents.
    """
    gap_min = _gap_minutes()
    max_dur_min = _max_duration_minutes()
    new_ids: list[int] = []
    created_ids: list[int] = []

    with get_mon_connection() as conn:
        # Ordered oldest → newest so each event sees any incidents already
        # extended by earlier events in this batch.
        events = conn.execute(
            """
            SELECT id, detected_at, metric_name, severity
            FROM anomaly_events
            WHERE incident_id IS NULL AND +server_id = ?
            ORDER BY detected_at ASC
            """,
            (server_id,),
        ).fetchall()

        for event in events:
            incident_id, created = _attach_or_create(
                conn, server_id, event, gap_min, max_dur_min
            )
            if created and incident_id not in created_ids:
                created_ids.append(incident_id)

        # Judged after the whole batch so a window's metrics are complete
        # (one cycle writes several events with the same timestamp).
        within = _continuation_minutes()
        for incident_id in created_ids:
            previous = _continued_from(conn, server_id, incident_id, within)
            if previous is None:
                new_ids.append(incident_id)
            else:
                logger.info(
                    "Incident %d on %s continues incident %d (same metric within %d min); "
                    "no new analysis or notification", incident_id, server_id, previous, within,
                )

    if new_ids:
        _notify_slack(new_ids, server_id)

    return new_ids


def _attach_or_create(
    conn, server_id: str, event: Any, gap_min: int, max_dur_min: int
) -> tuple[int, bool]:
    """
    Attach an event to an open incident, or create a new one.

    Returns:
        (incident_id, was_created) — `was_created` is True when a new window
        was created for this event.
    """
    # Find the nearest open incident that:
    #   - belongs to this server
    #   - is still "open" — status 'detected' (not yet analyzed) OR 'analyzed'
    #     (an LLM analysis already fired for it, e.g. via the scheduler's
    #     same-cycle _trigger_incident_analyses, but the underlying condition
    #     hasn't gone quiet long enough for resolve_returned_to_baseline to
    #     mark it 'resolved'). Excluding 'analyzed' here would fragment a
    #     single ongoing incident into a new row every cycle it gets
    #     synchronously analyzed — see E1.
    #   - has [start_time - gap, end_time + gap] containing the event. Both
    #     sides matter: checking only the end let a backlog event from hours
    #     before a window's start join it (the old duration test,
    #     event - start < max, is also true when negative).
    #   - would still span less than the max duration with the event added
    # Nearest window first (0 when the event falls inside it), then the most
    # recent. The start_time lower bound is implied by the duration test
    # (no window spans more than MAX_WINDOW_MINUTES) and keeps the lookup
    # on the (server_id, start_time) index.
    ev = event["detected_at"]
    row = conn.execute(
        """
        SELECT id, start_time, end_time, severity, involved_metrics, event_count
        FROM incident_windows
        WHERE server_id = ?
          AND status IN ('detected', 'analyzed')
          AND start_time >= strftime('%Y-%m-%dT%H:%M:%f', ?, ?)
          AND datetime(end_time) >= datetime(?, ?)
          AND datetime(start_time) <= datetime(?, ?)
          AND (MAX(julianday(end_time), julianday(?))
               - MIN(julianday(start_time), julianday(?))) * 1440.0 < ?
        ORDER BY MAX(julianday(start_time) - julianday(?),
                     julianday(?) - julianday(end_time), 0.0) ASC,
                 end_time DESC
        LIMIT 1
        """,
        (
            server_id,
            ev, WINDOW_LOOKBACK,
            ev, f"-{gap_min} minutes",
            ev, f"+{gap_min} minutes",
            ev, ev, max_dur_min,
            ev, ev,
        ),
    ).fetchone()

    if row:
        # Extend the open incident
        metrics = json.loads(row["involved_metrics"])
        if event["metric_name"] not in metrics:
            metrics.append(event["metric_name"])

        new_severity = row["severity"]
        if _SEVERITY_RANK.get(event["severity"], 0) > _SEVERITY_RANK.get(
            new_severity, 0
        ):
            new_severity = event["severity"]

        # P1-20: an out-of-order event (e.g. a delayed write landing with an
        # older `detected_at` than the incident's current end_time) must
        # extend the incident without moving end_time BACKWARDS. Compare in
        # Python and keep whichever of the two is later.
        new_end_time = _later_timestamp(row["end_time"], event["detected_at"])
        # An event up to gap_min before the window's start joins it too; the
        # window's bounds must then cover it (baseline exclusion and replay
        # read [start_time, end_time]).
        new_start_time = _earlier_timestamp(row["start_time"], event["detected_at"])

        conn.execute(
            """
            UPDATE incident_windows
            SET start_time = ?,
                end_time = ?,
                severity = ?,
                involved_metrics = ?,
                event_count = event_count + 1
            WHERE id = ?
            """,
            (new_start_time, new_end_time, new_severity, json.dumps(metrics), row["id"]),
        )
        incident_id = row["id"]
        created = False
    else:
        # Create a new incident window
        cursor = conn.execute(
            """
            INSERT INTO incident_windows
              (server_id, start_time, end_time, severity, involved_metrics,
               event_count, status)
            VALUES (?, ?, ?, ?, ?, 1, 'detected')
            """,
            (
                server_id,
                event["detected_at"],
                event["detected_at"],
                event["severity"],
                json.dumps([event["metric_name"]]),
            ),
        )
        incident_id = cursor.lastrowid
        created = True

    # Tag the event so it won't be picked up again on the next pipeline run
    conn.execute(
        "UPDATE anomaly_events SET incident_id = ? WHERE id = ?",
        (incident_id, event["id"]),
    )

    return incident_id, created


def _continued_from(conn, server_id: str, incident_id: int, within_min: int) -> int | None:
    """The window `incident_id` continues, or None if it is a new incident.

    A predecessor is another window on the same server, in any status, that
    started before this one, ended no more than `within_min` before this one
    started, and shares at least one metric with it. When the predecessor
    has an analysis, this window is linked to it (status 'analyzed'): that
    analysis covers the same condition. No schema change: the link is the
    existing analysis_id column.
    """
    new = conn.execute(
        "SELECT start_time, involved_metrics FROM incident_windows WHERE id = ?",
        (incident_id,),
    ).fetchone()
    if new is None:
        return None
    metrics = set(json.loads(new["involved_metrics"]))
    start = new["start_time"]
    candidates = conn.execute(
        """
        SELECT id, analysis_id, involved_metrics
        FROM incident_windows
        WHERE server_id = ? AND id != ?
          AND start_time >= strftime('%Y-%m-%dT%H:%M:%f', ?, ?)
          AND julianday(start_time) <= julianday(?)
          AND julianday(end_time) >= julianday(?, ?)
        ORDER BY julianday(end_time) DESC, id DESC
        """,
        (
            server_id, incident_id,
            start, f"-{MAX_WINDOW_MINUTES + within_min} minutes",
            start,
            start, f"-{within_min} minutes",
        ),
    ).fetchall()
    for row in candidates:
        if metrics & set(json.loads(row["involved_metrics"])):
            if row["analysis_id"] is not None:
                conn.execute(
                    "UPDATE incident_windows SET analysis_id = ?, status = 'analyzed' "
                    "WHERE id = ? AND status = 'detected'",
                    (row["analysis_id"], incident_id),
                )
            return row["id"]
    return None


def get_dominant_metric(incident_id: int) -> str | None:
    """Return the most-frequent `anomaly_events.metric_name` for this incident
    window (P3-3), or None if the incident has no linked events yet.

    Used by the scheduler to pick a trigger-specific INCIDENT_TRIGGERS
    playbook (see agent/prompts.py) instead of always falling through to
    "default" — those tailored playbooks were dead code until trigger_type
    was wired all the way from here through to `run_analysis`.

    Ties (equal counts) break alphabetically on metric_name for a
    deterministic result.
    """
    with get_mon_reader() as conn:
        row = conn.execute(
            """
            SELECT metric_name, COUNT(*) as cnt
            FROM anomaly_events
            WHERE incident_id = ?
            GROUP BY metric_name
            ORDER BY cnt DESC, metric_name ASC
            LIMIT 1
            """,
            (incident_id,),
        ).fetchone()
        return row["metric_name"] if row else None


# ---------------------------------------------------------------------------
# Incident -> analysis lifecycle (P1.3 / E(a))
# ---------------------------------------------------------------------------
def set_incident_analysis(incident_id: int, analysis_id: int, status: str = "analyzed",
                          server_id: str | None = None) -> bool:
    """Link an analysis to an OPEN incident on the same server. Returns True if a row changed.
    Never resurrects resolved/closed incidents (post-mortems don't mutate lifecycle).

    Called by `agent.llm_agent._parse_and_store` / `run_llm_analysis` once an
    LLM analysis that addresses this incident has been persisted (those two
    call sites actually go through `storage.writer.write_agent_analysis_and_link`
    for atomicity — P1-21 — but it applies this exact same guard). Kept as a
    standalone function for replay/other callers that don't need the atomic
    insert+link.

    P1-4: the old version was a blind `UPDATE ... WHERE id = ?` — no status
    guard, no server scope — so a hallucinated self-report could flip an
    arbitrary incident to "analyzed", and re-linking a resolved incident
    (e.g. a replay post-mortem) would resurrect it.
    """
    with get_mon_connection() as conn:
        cur = conn.execute(
            "UPDATE incident_windows SET status = ?, analysis_id = ? "
            "WHERE id = ? AND status IN ('detected','analyzed')"
            + (" AND server_id = ?" if server_id else ""),
            (status, analysis_id, incident_id, *((server_id,) if server_id else ())),
        )
        return cur.rowcount > 0


def resolve_returned_to_baseline(server_id: str) -> list[int]:
    """
    Best-effort sweep: mark 'detected'/'analyzed' incident windows as
    'resolved' once they've been quiet for a while.

    An incident is considered "returned to baseline" when its `end_time` is
    older than `incident_resolve_quiet_minutes` (default 30) AND no newer
    `anomaly_events` row BELONGING TO THIS INCIDENT (or not yet grouped) has
    landed for this server since then — a fresh event for THIS incident means
    the underlying condition is still active, so we leave it open (it will
    simply get extended by `update_windows` on the next cycle instead).

    P1-8: the newer-event guard is scoped to this incident (`incident_id IS
    NULL OR incident_id = ?`) rather than to the whole server. Without that
    scoping, a newer anomaly already grouped into a DIFFERENT (e.g.
    superseding) incident on the same server would block this one from ever
    resolving, even though it has nothing to do with this incident's
    condition — superseded incidents would get stuck 'detected'/'analyzed'
    forever.

    Returns the list of incident IDs that were resolved.
    """
    quiet_min = _resolve_quiet_minutes()
    resolved_ids: list[int] = []

    with get_mon_connection() as conn:
        stale = conn.execute(
            """
            SELECT id, end_time
            FROM incident_windows
            WHERE server_id = ?
              AND status IN ('detected', 'analyzed')
              AND datetime(end_time) < datetime('now', ?)
            """,
            (server_id, f"-{quiet_min} minutes"),
        ).fetchall()

        for row in stale:
            # Two lookups, each on the incident_id index: this incident's own
            # events, then events not grouped yet. As one OR'd query over
            # datetime(detected_at) it read every event the server ever had,
            # once per stale incident, while holding the writer lock.
            newer_event = conn.execute(
                """
                SELECT 1 FROM anomaly_events
                WHERE incident_id = ? AND detected_at > ?
                UNION ALL
                SELECT 1 FROM anomaly_events
                WHERE incident_id IS NULL AND +server_id = ? AND detected_at > ?
                LIMIT 1
                """,
                (row["id"], row["end_time"], server_id, row["end_time"]),
            ).fetchone()
            if newer_event:
                continue

            conn.execute(
                "UPDATE incident_windows SET status = 'resolved' WHERE id = ?",
                (row["id"],),
            )
            resolved_ids.append(row["id"])

    return resolved_ids


# ---------------------------------------------------------------------------
# Slack notification (Phase 1.11)
# ---------------------------------------------------------------------------
def _notify_slack(new_ids: list[int], server_id: str) -> None:
    """
    Fire a Slack message for each newly-created incident window.

    Uses the existing SlackChannel wiring. Sent only when both
    `alerting.enabled` (the master switch, which also gates the alert rules)
    and `alerting.channels.slack.enabled` are on, and the webhook URL is
    resolved; otherwise silently skipped. The incident is recorded either way.
    """
    alerting = get_config().get("alerting") or {}
    if not alerting.get("enabled", False):
        return
    cfg = (alerting.get("channels") or {}).get("slack") or {}
    if not cfg.get("enabled"):
        return
    webhook = cfg.get("webhook_url") or ""
    if not webhook or webhook.startswith("${"):
        return

    try:
        from alerting.channels import SlackChannel
        from alerting.models import Alert, Severity
        from storage.connection import get_mon_reader
    except ImportError as e:
        logger.debug(f"Slack modules unavailable: {e}")
        return

    channel = SlackChannel(webhook)

    with get_mon_reader() as conn:
        for incident_id in new_ids:
            row = conn.execute(
                """
                SELECT id, start_time, severity, involved_metrics, event_count
                FROM incident_windows
                WHERE id = ?
                """,
                (incident_id,),
            ).fetchone()
            if not row:
                continue

            metrics = ", ".join(json.loads(row["involved_metrics"]))
            sev = (
                Severity.CRITICAL if row["severity"] == "critical" else Severity.WARNING
            )
            alert = Alert(
                rule_name=f"incident_detected:{server_id}",
                severity=sev,
                message=(
                    f":rotating_light: Incident detected — {row['severity']} "
                    f"on `{server_id}`\n"
                    f"Metrics: {metrics}\n"
                    f"Started: {row['start_time']}\n"
                    f"Events: {row['event_count']}\n"
                    f"Run: `python main.py replay --incident {row['id']}`"
                ),
                context={
                    "server_id": server_id,
                    "incident_id": row["id"],
                    "severity": row["severity"],
                    "metrics": metrics,
                },
            )
            try:
                channel.send(alert)
            except Exception as e:
                logger.warning(f"Slack send failed for incident {row['id']}: {e}")
