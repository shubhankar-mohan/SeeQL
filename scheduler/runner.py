"""
Scheduler for MySQL DBA Agent.

Uses APScheduler to run collection loops at configured intervals:
    - Fast loop (30s): processlist, locks, transactions, metadata locks
    - Medium loop (5m): query digests, wait events, table IO, InnoDB, global status
    - Slow loop (30m): schema snapshots, DDL detection, indexes, variables
    - Agent analysis (15m): LLM-powered analysis of collected data
    - Retention (24h): delete old data

Multi-server fleet resilience (P1b-4): each loop runs its servers
concurrently (a ThreadPoolExecutor, up to 4 at once) so one slow or
unreachable server cannot starve the others within a single cycle — see
_run_loop_over_servers. A loop waits for its servers for at most 90% of its
interval; a server still running then finishes in the background and is
skipped by that loop until it has. A server that fails EVERY collector for 3
consecutive cycles trips a per-server circuit breaker and is skipped
entirely for `scheduler.circuit_reset_cycles` (default 10) further cycles,
instead of being retried (and re-timing-out) every time.

Shutdown: SIGTERM (Docker) and SIGINT (Ctrl+C) trigger a graceful shutdown
via a threading.Event. In-flight jobs finish, then the SQLite WAL is
checkpointed (TRUNCATE) to guarantee no pending writes are lost on restart.
"""

import logging
import signal
import threading
from concurrent.futures import Future, ThreadPoolExecutor, wait

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from collectors.fast_loop import run_fast_loop
from collectors.medium_loop import run_medium_loop
from collectors.slow_loop import run_slow_loop
from config import get_config, get_intervals
from storage.retention import retention_first_run_at, run_retention_cleanup

logger = logging.getLogger(__name__)

_scheduler_instance: BackgroundScheduler | None = None
_shutdown_event = threading.Event()

# ---------------------------------------------------------------------------
# Fleet resilience: per-server circuit breaker (P1b-4)
# ---------------------------------------------------------------------------
# A fully unreachable server can burn (MAX_RETRIES + 1) x connect_timeout
# PER COLLECTOR in BaseCollector.run()'s retry loop — long enough to eat
# most of a single fast-loop interval if collectors are tried in turn. Two
# independent mitigations, both scoped by server_id only (not per loop type
# — connectivity is a property of the server, not of which loop noticed it
# first):
#
#   1. Per-server work within one loop invocation runs concurrently (see
#      _run_loop_over_servers), so one stuck server can't delay the others.
#   2. A server that fails EVERY collector for CIRCUIT_FAILURE_THRESHOLD
#      consecutive cycles is skipped entirely ("circuit open") for
#      `scheduler.circuit_reset_cycles` more cycles rather than retried (and
#      re-timing-out) every single cycle.
#
# "Cycle" is one shared counter incremented once per call to _run_fast /
# _run_medium / _run_slow, whichever fires next — it is not partitioned by
# loop type, matching the per-server (not per-loop) dicts below.
CIRCUIT_FAILURE_THRESHOLD = 3
DEFAULT_CIRCUIT_RESET_CYCLES = 10

_server_failures: dict[str, int] = {}
_server_skip_until: dict[str, int] = {}
_cycle_count = 0
_circuit_lock = threading.Lock()

# (loop name, server_id) -> that server's run of that loop, until it is done.
# A loop stops waiting for its servers after _loop_budget() seconds; a server
# still running then is not started again by that loop until it finishes.
_in_flight: dict[tuple[str, str], Future] = {}
_in_flight_lock = threading.Lock()
_BUDGET_SHARE = 0.9
_DEFAULT_INTERVALS = {"fast": 30, "medium": 300, "slow": 1800}


def _loop_budget(loop_name: str) -> float:
    """Seconds a loop waits for its servers: 90% of its interval, so the
    loop returns before its next run is due."""
    interval = get_intervals().get(f"{loop_name}_loop", _DEFAULT_INTERVALS.get(loop_name, 60))
    return _BUDGET_SHARE * float(interval)


def _install_signal_handlers():
    """Register SIGTERM + SIGINT handlers that set the shutdown event."""
    def _handle(signum, _frame):
        name = signal.Signals(signum).name if hasattr(signal, "Signals") else str(signum)
        logger.info(f"Received {name}, initiating graceful shutdown...")
        _shutdown_event.set()

    try:
        signal.signal(signal.SIGTERM, _handle)
        signal.signal(signal.SIGINT, _handle)
    except ValueError:
        # signal.signal only works in the main thread. If we're not in the
        # main thread (e.g. pytest, certain uvicorn workers), silently skip —
        # the caller will handle shutdown some other way.
        logger.debug("Not in main thread; skipping signal handler install")


def _flush_sqlite():
    """Checkpoint the SQLite WAL so pending writes are durable before exit."""
    try:
        from storage.connection import get_mon_connection
        with get_mon_connection() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        logger.info("SQLite WAL checkpointed (TRUNCATE)")
    except Exception as e:
        logger.warning(f"WAL checkpoint failed: {e}")


def request_shutdown():
    """Public entry point for other code paths (e.g. uvicorn lifespan) to
    trigger the same graceful shutdown."""
    _shutdown_event.set()


def _get_server_contexts():
    """Get ServerContext for all active servers."""
    from config.server_registry import get_server_registry
    registry = get_server_registry()
    return [s.to_context() for s in registry.get_active_servers()]


def _get_circuit_reset_cycles() -> int:
    return int(
        get_config().get("scheduler", {}).get(
            "circuit_reset_cycles", DEFAULT_CIRCUIT_RESET_CYCLES
        )
    )


def _next_cycle() -> int:
    """Advance and return the shared fleet-resilience cycle counter."""
    global _cycle_count
    with _circuit_lock:
        _cycle_count += 1
        return _cycle_count


def _is_circuit_open(sid: str, cycle: int) -> bool:
    """Whether `sid` is currently circuit-skipped.

    Also closes the circuit (pops the stale entry) once its cycle window has
    elapsed. Without this, a server that fails again right after the retry
    would stay permanently exempt from re-tripping: `_record_server_failure`
    only opens the circuit when `sid not in _server_skip_until`, and a
    lingering expired entry would satisfy "sid in _server_skip_until"
    forever even though `_is_circuit_open` itself no longer reports it open.
    """
    with _circuit_lock:
        skip_until = _server_skip_until.get(sid)
        if skip_until is None:
            return False
        if cycle >= skip_until:
            del _server_skip_until[sid]
            return False
        return True


def _record_server_success(sid: str) -> None:
    """At least one collector succeeded this cycle: reset the failure streak
    and close the circuit if one was open."""
    with _circuit_lock:
        _server_failures.pop(sid, None)
        was_open = _server_skip_until.pop(sid, None) is not None
    if was_open:
        logger.info(f"circuit closed for {sid}: collection succeeded again")


def _record_server_failure(sid: str, cycle: int) -> None:
    """EVERY collector failed this cycle: extend the failure streak, opening
    the circuit once it reaches CIRCUIT_FAILURE_THRESHOLD consecutive
    all-fail cycles."""
    reset_cycles = _get_circuit_reset_cycles()
    should_open = False
    with _circuit_lock:
        count = _server_failures.get(sid, 0) + 1
        _server_failures[sid] = count
        if count >= CIRCUIT_FAILURE_THRESHOLD and sid not in _server_skip_until:
            _server_skip_until[sid] = cycle + reset_cycles
            should_open = True
    if should_open:
        logger.warning(f"circuit open for {sid}: skipping {reset_cycles} cycles")


def _run_loop_over_servers(run_loop_fn, loop_name: str, per_server_hook=None) -> None:
    """Run `run_loop_fn(ctx)` for every active, non-circuit-open server.

    Each server's collectors run in their own worker thread
    (max_workers=min(4, N)) so one unreachable server — which can burn most
    of a fast-loop interval retrying — cannot delay the others (P1b-4).

    Thread-safety: `run_loop_fn` (run_fast_loop / run_medium_loop /
    run_slow_loop) receives server identity ONLY through the explicit `ctx`
    argument passed to it here — never through a ContextVar or module
    global — and each collector opens its own MySQL connection off that
    `ctx` (see ServerContext.get_connection / collectors/base.py). So each
    worker thread reads/writes only data reachable from its own `ctx`; there
    is no shared mutable per-server state for two workers to race on. The
    module-level circuit-breaker dicts ARE shared, but every access goes
    through _circuit_lock above. storage.writer's write_* functions (called
    from `store()`) serialize through the monitoring DB's own connection
    handling, same as before this change — collectors were never guaranteed
    single-threaded there, only single-server-at-a-time.

    `per_server_hook`, if given, runs synchronously in the same worker right
    after that server's loop call returns (the medium loop's anomaly
    pipeline). It sets/resets the agent.tools server ContextVar itself,
    scoped to its own call and reset in a `finally` (see
    agent/llm_agent.py's run_analysis) — safe to invoke from whichever
    worker thread happens to run it, since a ContextVar written in one
    thread is invisible to another thread's Context by default, and the
    thread that sets it is also the one that resets it. A hook exception is
    caught here and logged; it does not affect this server's circuit-breaker
    outcome (only run_loop_fn's own result decides success/failure).
    """
    cycle = _next_cycle()
    label = loop_name.title()

    eligible = []
    for ctx in _get_server_contexts():
        if _is_circuit_open(ctx.server_id, cycle):
            logger.debug(f"{label} loop: circuit open for {ctx.server_id}, skipping this cycle")
            continue
        with _in_flight_lock:
            running = _in_flight.get((loop_name, ctx.server_id))
        if running is not None and not running.done():
            logger.warning(
                f"{label} loop: {ctx.server_id} is still running from an earlier "
                f"cycle; skipping it this cycle"
            )
            continue
        eligible.append(ctx)

    if not eligible:
        return

    def _process(ctx) -> None:
        sid = ctx.server_id
        total_failure = True
        try:
            results = run_loop_fn(ctx)
            total_failure = bool(results) and all(not ok for ok in results.values())
            failures = [name for name, ok in results.items() if not ok]
            if failures:
                logger.warning(f"{label} loop failures [{sid}]: {failures}")
        except Exception as e:
            logger.error(f"{label} loop failed for {sid}: {e}")

        if total_failure:
            _record_server_failure(sid, cycle)
        else:
            _record_server_success(sid)

        if per_server_hook is not None:
            try:
                per_server_hook(sid)
            except Exception as e:
                logger.error(f"{label} loop post-hook failed for {sid}: {e}")

    pool = ThreadPoolExecutor(max_workers=min(4, len(eligible)),
                              thread_name_prefix=f"seeql-{loop_name}")
    futures = {}
    with _in_flight_lock:
        for ctx in eligible:
            future = pool.submit(_process, ctx)
            futures[future] = ctx.server_id
            _in_flight[(loop_name, ctx.server_id)] = future
    # Don't block on the pool: a server still running after the budget
    # finishes in its worker thread while this loop returns.
    pool.shutdown(wait=False)

    budget = _loop_budget(loop_name)
    done, not_done = wait(futures, timeout=budget)
    for future in done:
        try:
            future.result()
        except Exception as e:
            logger.error(f"{label} loop: unexpected error processing {futures[future]}: {e}")
    if not_done:
        logger.warning(
            f"{label} loop: {sorted(futures[f] for f in not_done)} still running after "
            f"{budget:.0f}s; not waiting for them, they are skipped until they finish"
        )


def wait_for_collection(timeout: float) -> bool:
    """Wait up to `timeout` seconds for server runs a loop stopped waiting
    for (shutdown, before the final WAL checkpoint). True if none is left."""
    with _in_flight_lock:
        pending = [f for f in _in_flight.values() if not f.done()]
    if not pending:
        return True
    _, not_done = wait(pending, timeout=timeout)
    return not not_done


def _run_alerts(loop_name: str = "fast"):
    """Evaluate alert rules after a collection loop."""
    try:
        from alerting.engine import evaluate
        evaluate(loop_name)
    except Exception as e:
        logger.warning(f"Alert evaluation failed: {e}")


def _update_prom_metrics():
    """Update Prometheus metric gauges from latest data."""
    try:
        from api.prometheus import update_metrics
        update_metrics()
    except Exception:
        pass  # prometheus_client may not be installed


def _run_fast():
    _run_loop_over_servers(run_fast_loop, "fast")
    _run_alerts("fast")
    _update_prom_metrics()


def _run_medium():
    # Anomaly pipeline (detect → persist → group into incidents) runs as
    # this loop's per_server_hook: same worker thread as that server's
    # collectors, right after they complete, so one slow detector still
    # can't block another SERVER — it can only add to its own server's time.
    _run_loop_over_servers(run_medium_loop, "medium", per_server_hook=_run_anomaly_pipeline)
    _run_alerts("medium")
    _update_prom_metrics()


def _id_list(ids, limit: int = 20) -> str:
    """Incident ids for a log line: all of them when few, else the first
    `limit` and a count. The first cycle after an upgrade can resolve
    thousands of windows an older build left open."""
    ids = list(ids)
    if len(ids) <= limit:
        return str(ids)
    shown = ", ".join(str(i) for i in ids[:limit])
    return f"[{shown}, ... and {len(ids) - limit} more]"


def _run_anomaly_pipeline(server_id: str):
    """Detect anomalies, persist them, and group them into incident windows.

    Detection always does a fresh baseline pass here (max_age_seconds=0) and
    caches it per server (see alerting.anomaly._detect_cache); the
    anomaly_detection rule in the _run_alerts("medium") that follows reuses
    it instead of querying again.
    """
    try:
        from alerting.anomaly import detect_anomalies
        from alerting.anomaly_store import persist
        from alerting.incidents import update_windows
    except ImportError as e:
        logger.debug(f"Anomaly pipeline modules not available: {e}")
        return

    try:
        results = detect_anomalies(server_id=server_id, max_age_seconds=0)
    except Exception as e:
        logger.warning(f"Anomaly detection failed for {server_id}: {e}")
        return

    try:
        persist(results)
    except Exception as e:
        logger.warning(f"Anomaly persistence failed for {server_id}: {e}")
        # Even if persistence fails, still try to group any previously-persisted
        # ungrouped events. Windowing is idempotent.

    try:
        new_incident_ids = update_windows(server_id)
        if new_incident_ids:
            logger.info(
                f"Detected {len(new_incident_ids)} new incident(s) on {server_id}: "
                f"{_id_list(new_incident_ids)}"
            )
            _trigger_incident_analyses(server_id, new_incident_ids)
    except Exception as e:
        logger.warning(f"Incident windowing failed for {server_id}: {e}")

    try:
        from alerting.incidents import resolve_returned_to_baseline
        resolved = resolve_returned_to_baseline(server_id)
        if resolved:
            logger.info(f"Resolved {len(resolved)} incident(s) on {server_id}: {_id_list(resolved)}")
    except Exception as e:
        logger.debug(f"Incident baseline-resolution sweep failed for {server_id}: {e}")


# Maps an incident's dominant anomaly metric (alerting.anomaly.METRIC_CONFIGS
# key) to a tailored INCIDENT_TRIGGERS playbook (agent/prompts.py). A metric
# with no tailored playbook here falls back to "default" (P3-3).
_METRIC_TO_TRIGGER_TYPE = {
    "threads_running": "threads_running_spike",
    "cpu_utilization": "high_cpu",
    "lock_frequency": "lock_cascade",
}


def _derive_trigger_type(incident_id: int) -> str:
    """Pick the INCIDENT_TRIGGERS playbook for an incident from its dominant
    (most-frequent) anomaly_events.metric_name (P3-3).

    The 8 tailored playbooks in INCIDENT_TRIGGERS were dead code before this
    — trigger_type was never passed from the scheduler, so every incident
    analysis got the generic "default" instructions regardless of what
    actually triggered it. Falls back to "default" when the metric has no
    tailored playbook, the incident has no events yet, or the lookup itself
    fails for any reason (never blocks the analysis from running).
    """
    try:
        from alerting.incidents import get_dominant_metric
        metric = get_dominant_metric(incident_id)
    except Exception as e:
        logger.debug(f"Could not derive trigger_type for incident {incident_id}: {e}")
        return "default"
    return _METRIC_TO_TRIGGER_TYPE.get(metric, "default")


DEFAULT_INCIDENT_ANALYSIS_COOLDOWN_MINUTES = 60


def _last_incident_analysis_within(server_id: str, minutes: int) -> str | None:
    """analyzed_at of this server's newest incident analysis in the last
    `minutes`, or None. Read from agent_analyses (not kept in memory) so the
    cooldown survives a restart; bounded by the (server_id, analyzed_at)
    index to the cooldown window."""
    from datetime import datetime, timedelta, timezone

    from storage.connection import get_mon_reader
    since = (datetime.now(timezone.utc).replace(tzinfo=None)
             - timedelta(minutes=minutes)).isoformat()
    with get_mon_reader() as conn:
        row = conn.execute(
            "SELECT MAX(analyzed_at) AS last FROM agent_analyses "
            "WHERE server_id = ? AND analyzed_at >= ? AND analysis_type = 'incident'",
            (server_id, since),
        ).fetchone()
    return row["last"] if row else None


def _incidents_to_analyze(server_id: str, incident_ids: list[int]) -> list[int]:
    """Apply `agent.incident_analysis_cooldown_minutes` (default 60, 0 = off):
    at most one incident analysis per server per cooldown. Within one call
    only the newest incident is analyzed — the analysis reads the server's
    current state, so it describes the newest one best. Skipped incidents
    stay 'detected' and still appear in the routine analysis's state report."""
    cooldown = int(
        get_config().get("agent", {}).get(
            "incident_analysis_cooldown_minutes", DEFAULT_INCIDENT_ANALYSIS_COOLDOWN_MINUTES
        ) or 0
    )
    if cooldown <= 0 or not incident_ids:
        return incident_ids
    try:
        last = _last_incident_analysis_within(server_id, cooldown)
    except Exception as e:
        logger.debug(f"Incident-analysis cooldown lookup failed for {server_id}: {e}")
        last = None
    if last:
        logger.info(
            f"Skipping incident analysis for {incident_ids} on {server_id}: last incident "
            f"analysis at {last}, within agent.incident_analysis_cooldown_minutes={cooldown}"
        )
        return []
    if len(incident_ids) > 1:
        logger.info(
            f"Analyzing only incident {incident_ids[-1]} of {incident_ids} on {server_id} "
            f"(agent.incident_analysis_cooldown_minutes={cooldown})"
        )
    return incident_ids[-1:]


def _trigger_incident_analyses(server_id: str, incident_ids: list[int]):
    """Fire an LLM "incident" analysis for newly-created incident windows,
    at most one per server per `agent.incident_analysis_cooldown_minutes`
    (see _incidents_to_analyze).

    The resulting analysis is linked back to its incident_windows row
    (status -> "analyzed") inside `agent.llm_agent._parse_and_store`, since
    `incident_id` is threaded all the way through.

    Guarded on `agent.enabled` so a disabled agent / missing LLM key is a
    silent no-op, and each call is individually wrapped in try/except so one
    incident's analysis failure (e.g. no LLM backend configured) never breaks
    the anomaly pipeline running inside the medium loop.
    """
    if not get_config().get("agent", {}).get("enabled", False):
        return

    incident_ids = _incidents_to_analyze(server_id, incident_ids)
    for incident_id in incident_ids:
        try:
            from agent.llm_agent import run_analysis
            trigger_type = _derive_trigger_type(incident_id)
            run_analysis(
                "incident", trigger_type=trigger_type,
                server_id=server_id, incident_id=incident_id,
            )
        except Exception as e:
            logger.warning(
                f"Incident analysis failed for incident {incident_id} on {server_id}: {e}"
            )


def _run_slow():
    _run_loop_over_servers(run_slow_loop, "slow")


def _run_retention():
    try:
        run_retention_cleanup()
    except Exception as e:
        logger.error(f"Retention cleanup failed: {e}")


def _run_agent():
    """Run LLM agent analysis for each active server."""
    from config.server_registry import get_server_registry
    registry = get_server_registry()

    for server in registry.get_active_servers():
        try:
            from agent.llm_agent import run_analysis
            run_analysis("routine", server_id=server.server_id)
        except Exception as e:
            logger.error(f"Agent analysis failed for {server.server_id}: {e}")


def create_scheduler() -> BackgroundScheduler:
    """Create and configure the APScheduler instance (not yet started)."""
    intervals = get_intervals()
    config = get_config()

    scheduler = BackgroundScheduler(
        job_defaults={
            "max_instances": 1,
            "misfire_grace_time": 60,
            "coalesce": True,
        },
        executors={
            "default": {"type": "threadpool", "max_workers": 7},
        },
    )

    scheduler.add_job(
        _run_fast,
        trigger=IntervalTrigger(seconds=intervals.get("fast_loop", 30)),
        id="fast_loop",
        name="Fast Loop (processlist, locks, transactions)",
    )

    scheduler.add_job(
        _run_medium,
        trigger=IntervalTrigger(seconds=intervals.get("medium_loop", 300)),
        id="medium_loop",
        name="Medium Loop (digests, waits, IO, InnoDB, status, EXPLAIN)",
    )

    scheduler.add_job(
        _run_slow,
        trigger=IntervalTrigger(seconds=intervals.get("slow_loop", 1800)),
        id="slow_loop",
        name="Slow Loop (schema snapshots, DDL detection, indexes, variables)",
    )

    # Retention: first run a few minutes after start (retention.start_delay_seconds),
    # then daily. A bare interval trigger first fired a full day after start,
    # and every restart reset that clock. No misfire grace: a first run delayed
    # by a long startup or a busy pool still runs instead of waiting a day.
    # max_instances=1 + coalesce: two runs never overlap.
    scheduler.add_job(
        _run_retention,
        trigger=IntervalTrigger(seconds=intervals.get("retention_loop", 86400)),
        next_run_time=retention_first_run_at(),
        misfire_grace_time=None,
        max_instances=1,
        coalesce=True,
        id="retention_loop",
        name="Retention Cleanup (delete old data)",
    )

    # LLM Agent analysis (if enabled)
    agent_config = config.get("agent", {})
    if agent_config.get("enabled", False):
        agent_interval = agent_config.get("schedule_seconds", 900)
        scheduler.add_job(
            _run_agent,
            trigger=IntervalTrigger(seconds=agent_interval),
            id="agent_analysis",
            name="LLM Agent Analysis",
        )

    return scheduler


def run_startup_tasks() -> None:
    """Startup work shared by `seeql run` (run_scheduler) and `seeql serve`
    (main.cmd_api): one initial collection, then abort investigations that
    were mid-flight when the process died. Without the sweep they sit in
    phase1/phase2/phase3 forever with no scheduler job backing them.
    """
    logger.info("Running initial collection...")
    _run_fast()
    _run_medium()
    _run_slow()
    logger.info("Initial collection complete.")

    try:
        from alerting.phase3 import sweep_stale_investigations
        sweep_stale_investigations(max_age_minutes=10)
    except Exception as e:
        logger.warning(f"Stale-investigation sweep failed: {e}")


def run_scheduler():
    """Start the scheduler and block until interrupted (SIGTERM/SIGINT)."""
    global _scheduler_instance
    scheduler = create_scheduler()
    _scheduler_instance = scheduler

    logger.info("=" * 60)
    logger.info("MySQL DBA Agent — Starting collectors")
    logger.info("=" * 60)

    intervals = get_intervals()
    from config.server_registry import get_server_registry
    servers = get_server_registry().get_active_servers()
    logger.info(f"  Monitoring {len(servers)} server(s): {[s.server_id for s in servers]}")
    logger.info(f"  Fast loop:   every {intervals.get('fast_loop', 30)}s")
    logger.info(f"  Medium loop: every {intervals.get('medium_loop', 300)}s")
    logger.info(f"  Slow loop:   every {intervals.get('slow_loop', 1800)}s")

    run_startup_tasks()

    _install_signal_handlers()
    scheduler.start()
    logger.info("Scheduler started. Press Ctrl+C (or send SIGTERM) to stop.")

    try:
        # Wait on the shutdown event. This blocks until either SIGTERM/SIGINT
        # arrives and sets the event, or some other caller invokes
        # request_shutdown(). timeout= avoids dead-locking the main thread
        # in case a signal is missed by the interpreter.
        while not _shutdown_event.wait(timeout=60):
            pass
    finally:
        logger.info("Shutting down scheduler (waiting for in-flight jobs)...")
        try:
            scheduler.shutdown(wait=True)
        except Exception as e:
            logger.warning(f"Scheduler shutdown error: {e}")
        if not wait_for_collection(timeout=60):
            logger.warning("A server's collection was still running at shutdown")
        _flush_sqlite()
        logger.info("Scheduler stopped cleanly.")
