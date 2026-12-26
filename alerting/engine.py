"""
Alert engine — evaluates rules and dispatches to channels.

Called after each collection loop. Manages cooldowns to prevent
alert storms.
"""

import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from alerting.models import Alert
from alerting.rules import RULE_EVALUATORS, RULE_LOOPS
from alerting.channels import AlertChannel, LogChannel, SlackChannel, WebhookChannel
from config import get_config
from storage.connection import get_mon_connection, get_mon_reader

logger = logging.getLogger(__name__)

# In-memory cooldown tracker: {rule_name: last_fired_iso}
_cooldowns: dict[str, str] = {}
_initialized = False

# A fired alert whose real channel (Slack, webhook) failed is re-sent to that
# channel after these delays, in minutes; the rule itself stays in cooldown
# and is not re-fired. In memory only: a restart drops pending retries, and
# _init_cooldowns then lets the rule fire afresh (see there).
_RETRY_BACKOFF_MINUTES = (1, 2, 4, 8, 16)


@dataclass
class _PendingDelivery:
    alert: Alert
    row_id: int | None       # alert_history row, marked delivered on success
    channels: list[str]      # real channels still to deliver to
    attempts: int            # retries made so far
    next_at: datetime        # naive UTC


# {scoped rule key: pending delivery}; a re-fire replaces the entry.
_pending: dict[str, _PendingDelivery] = {}
# The fast and medium jobs can evaluate at the same time; only one of them
# works through the retries, so an alert is never re-sent twice at once.
_retry_lock = threading.Lock()


def _utcnow() -> datetime:
    """Naive UTC now (the format fired_at is stored in)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _init_cooldowns():
    """Load last fire times from alert_history on first run.

    Only seeds from rows where delivered=1. A delivered=0 row may be an alert
    whose Slack/webhook delivery was still being retried when the process
    stopped; the retry queue is in memory, so seeding that row would swallow
    the alert for a whole cooldown. Instead the rule may fire once more after
    a restart (P1c-6 across restart).
    """
    global _initialized
    if _initialized:
        return
    _initialized = True

    try:
        with get_mon_reader() as conn:
            rows = conn.execute("""
                SELECT rule_name, MAX(fired_at) as last_fired
                FROM alert_history
                WHERE delivered = 1
                GROUP BY rule_name
            """).fetchall()
            for row in rows:
                _cooldowns[row["rule_name"]] = row["last_fired"]
    except Exception:
        pass  # Table might not exist yet


def _build_channels(config: dict) -> dict[str, AlertChannel]:
    """Build channel instances from config."""
    channels = {}
    ch_config = config.get("channels", {})

    # Log channel is always available
    channels["log"] = LogChannel()

    slack = ch_config.get("slack", {})
    if slack.get("enabled") and slack.get("webhook_url"):
        url = slack["webhook_url"]
        if not url.startswith("${"):
            channels["slack"] = SlackChannel(url)

    webhook = ch_config.get("webhook", {})
    if webhook.get("enabled") and webhook.get("url"):
        url = webhook["url"]
        if not url.startswith("${"):
            channels["webhook"] = WebhookChannel(url, webhook.get("headers", {}))

    return channels


def evaluate(loop_name: str | None = None) -> list[Alert]:
    """
    Evaluate the enabled alert rules across all servers and dispatch fired
    alerts.

    Args:
        loop_name: Which loop just completed ("fast" or "medium"). Only the
                   rules RULE_LOOPS assigns to that loop are evaluated (a rule
                   missing from it runs on "medium"). None evaluates every
                   rule.

    Returns:
        List of alerts that were fired across all servers.

    Multi-server: each rule is evaluated once per active server. Cooldowns
    are tracked per (rule_name, server_id) via the rule-name namespacing the
    rules themselves apply — e.g. "lock_cascade:prod-primary" and
    "lock_cascade:prod-replica" have independent cooldowns.
    """
    alert_config = get_config().get("alerting", {})
    if not alert_config.get("enabled", False):
        return []

    _init_cooldowns()

    default_cooldown = alert_config.get("default_cooldown_minutes", 15)
    rules_config = alert_config.get("rules", {})
    channels = _build_channels(alert_config)
    _retry_deliveries(channels)

    # Fan out across all active servers. One server failing does not stop
    # evaluation for others.
    from config.server_registry import get_server_registry
    try:
        servers = get_server_registry().get_active_servers()
    except Exception as e:
        logger.warning(f"Failed to load server registry; falling back to 'default': {e}")
        servers = []

    if not servers:
        class _DefaultServer:
            server_id = "default"
        servers = [_DefaultServer()]

    fired = []
    for server in servers:
        sid = server.server_id
        for rule_name, evaluator in RULE_EVALUATORS.items():
            if loop_name is not None and RULE_LOOPS.get(rule_name, "medium") != loop_name:
                continue
            rule_cfg = rules_config.get(rule_name, {})
            if not rule_cfg.get("enabled", True):
                continue

            # Cooldown key includes the server (rules namespace their alerts
            # as "rule_name:sid", so the tracker effectively scopes per pair).
            scoped_key = f"{rule_name}:{sid}"
            cooldown_min = rule_cfg.get("cooldown_minutes", default_cooldown)
            if _in_cooldown(scoped_key, cooldown_min):
                continue

            try:
                alert = evaluator(rule_cfg, sid)
            except Exception as e:
                logger.warning(f"Rule {rule_name} evaluation failed for {sid}: {e}")
                continue

            if alert is None:
                continue

            # Set channels from config
            alert.channels = rule_cfg.get("channels", ["log"])
            failed = _dispatch(alert, channels)

            # The cooldown starts whether or not a real channel delivered.
            # Gating it on delivery (P1c-6) meant a rule with Slack disabled
            # or down re-fired -- a new row and log line -- on every 30 s
            # evaluation. A failed delivery is retried instead (see
            # _retry_deliveries), without re-firing the rule.
            _cooldowns[scoped_key] = alert.fired_at
            row_id = _store_alert(alert)
            if failed:
                _pending[scoped_key] = _PendingDelivery(
                    alert, row_id, failed, 0,
                    _utcnow() + timedelta(minutes=_RETRY_BACKOFF_MINUTES[0]),
                )
            else:
                _pending.pop(scoped_key, None)
            fired.append(alert)

    if fired:
        logger.info(f"Fired {len(fired)} alert(s): {[a.rule_name for a in fired]}")

    return fired


def _dispatch(alert: Alert, channels: dict[str, AlertChannel]) -> list[str]:
    """Send `alert` to its configured channels. Returns the real channels
    that failed (to retry). A configured channel that is not enabled is
    skipped, not failed: there is nothing to deliver to.

    `alert.delivered` reflects ONLY real notification channels -- never
    "log". The log channel always succeeds and is a *record*, not a
    delivery; the shipped config uses `channels: [slack, log]`.
    """
    delivered = False
    failed = []
    for ch_name in alert.channels:
        channel = channels.get(ch_name)
        if channel is None:
            continue
        if channel.send(alert):
            if ch_name != "log":
                delivered = True
        elif ch_name != "log":
            failed.append(ch_name)

    # If no real channel delivered and "log" wasn't already in the rule's
    # channel list, still log the alert as a visibility fallback (LogChannel
    # never fails). This does NOT count towards `delivered`.
    if not delivered and "log" not in alert.channels:
        log_channel = channels.get("log")
        if log_channel:
            log_channel.send(alert)

    alert.delivered = delivered
    return failed


def _retry_deliveries(channels: dict[str, AlertChannel]) -> None:
    """Re-send pending alerts whose backoff has elapsed to the channels that
    failed. On success mark the stored row delivered; give up after
    len(_RETRY_BACKOFF_MINUTES) retries."""
    if not _retry_lock.acquire(blocking=False):
        return
    try:
        _retry_due(channels)
    finally:
        _retry_lock.release()


def _retry_due(channels: dict[str, AlertChannel]) -> None:
    now = _utcnow()
    for key, pending in list(_pending.items()):
        if pending.next_at > now:
            continue
        still_failing = []
        sent = False
        for ch_name in pending.channels:
            channel = channels.get(ch_name)
            if channel is None:
                continue  # channel disabled since: nothing left to deliver to
            if channel.send(pending.alert):
                sent = True
            else:
                still_failing.append(ch_name)
        if sent and not pending.alert.delivered:
            pending.alert.delivered = True
            _mark_delivered(pending.row_id)
        pending.attempts += 1
        if not still_failing:
            _drop_pending(key, pending)
        elif pending.attempts >= len(_RETRY_BACKOFF_MINUTES):
            logger.warning(
                f"Giving up delivering {pending.alert.rule_name} (fired {pending.alert.fired_at}) "
                f"to {still_failing} after {pending.attempts} retries"
            )
            _drop_pending(key, pending)
        else:
            pending.channels = still_failing
            pending.next_at = now + timedelta(minutes=_RETRY_BACKOFF_MINUTES[pending.attempts])


def _drop_pending(key: str, pending: _PendingDelivery) -> None:
    """Remove `pending` unless a re-fire has already replaced it."""
    if _pending.get(key) is pending:
        _pending.pop(key, None)


def _mark_delivered(row_id: int | None) -> None:
    if row_id is None:
        return
    try:
        with get_mon_connection() as conn:
            conn.execute("UPDATE alert_history SET delivered = 1 WHERE id = ?", (row_id,))
    except Exception as e:
        logger.warning(f"Failed to mark alert {row_id} delivered: {e}")


def _in_cooldown(rule_name: str, cooldown_minutes: int) -> bool:
    """Check if a rule is in its cooldown period."""
    if cooldown_minutes <= 0:
        return False

    last_fired = _cooldowns.get(rule_name)
    if not last_fired:
        return False

    try:
        last_dt = datetime.fromisoformat(last_fired)
        return _utcnow() - last_dt < timedelta(minutes=cooldown_minutes)
    except (ValueError, TypeError):
        return False


def _store_alert(alert: Alert) -> int | None:
    """Write alert to alert_history table. Returns the row id (None if the
    write failed)."""
    row_id = None
    try:
        # Extract server_id from context (rules populate it). Fallback to
        # 'default' so the NOT NULL column is always satisfied.
        sid = (alert.context or {}).get("server_id", "default")
        with get_mon_connection() as conn:
            row_id = conn.execute(
                """INSERT INTO alert_history
                   (fired_at, server_id, rule_name, severity, message,
                    context_json, channel, delivered)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    alert.fired_at,
                    sid,
                    alert.rule_name,
                    alert.severity.value,
                    alert.message,
                    json.dumps(alert.context, default=str),
                    ",".join(alert.channels),
                    1 if alert.delivered else 0,
                ),
            ).lastrowid

        # Prometheus counter (P1c-4). Guarded so the engine still works
        # without the `api` extra installed (prometheus_client/FastAPI absent).
        try:
            from api.prometheus import seeql_alerts_fired
            seeql_alerts_fired.labels(rule=alert.rule_name).inc()
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Failed to store alert: {e}")
    return row_id
