"""
Anomaly detection — statistical baseline comparison.

Computes baselines from historical data and detects deviations.
Uses same-hour-same-weekday comparisons and rolling averages to
account for natural traffic patterns.

Metrics monitored:
  - QPS (queries per second)
  - Threads_running
  - Threads_connected
  - CPU utilization
  - Memory utilization
  - Lock wait frequency
  - Buffer pool hit ratio (drop detection)

(Query latency per-digest is planned but not yet implemented; 7 metrics
are active in METRIC_CONFIGS.)
"""

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from alerting.incidents import WINDOW_LOOKBACK
from alerting.models import Alert, Severity
from storage.connection import get_mon_reader

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Per-cycle cache (Phase 1.2)
# ---------------------------------------------------------------------------
# detect_anomalies() is called twice every medium loop:
#   1. scheduler.runner's anomaly pipeline (no z override) — persists events
#   2. the anomaly_detection alert rule, evaluate_anomaly() (z override)
# A full baseline pass costs tens of millions of SQLite VM steps on months of
# history, so it is done once. What is cached is the z-independent part —
# each metric's Baseline, per server — and each caller's thresholds are
# applied on top. (The cache used to hold finished results keyed on the z
# override, so the rule never reused the pipeline's pass.) An entry is
# reused for half a medium-loop interval: long enough for the alert pass
# that follows the pipeline, short enough that the next cycle recomputes.
_detect_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()
_clock = time.monotonic


def _cache_ttl_seconds() -> float:
    try:
        from config import get_config
        medium = float((get_config().get("intervals") or {}).get("medium_loop", 300))
    except Exception:
        medium = 300.0
    return medium / 2


def _clear_cache():
    """Used by tests."""
    with _cache_lock:
        _detect_cache.clear()


@dataclass
class Baseline:
    """Statistical baseline for a metric."""
    metric: str
    mean: float
    stddev: float
    sample_count: int
    current: float = 0.0

    @property
    def z_score(self) -> float:
        """How many standard deviations from the mean."""
        if self.stddev == 0:
            return 0.0 if self.current == self.mean else float('inf')
        return (self.current - self.mean) / self.stddev

    @property
    def pct_change(self) -> float:
        """Percentage change from baseline mean."""
        if self.mean == 0:
            return 0.0
        return ((self.current - self.mean) / self.mean) * 100


@dataclass
class AnomalyResult:
    """A detected anomaly."""
    metric: str
    current: float
    baseline_mean: float
    baseline_stddev: float
    z_score: float
    pct_change: float
    direction: str  # "high" or "low"
    severity: str   # "warning" or "critical"
    server_id: str = "default"
    detected_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


# ---------------------------------------------------------------------------
# Baseline computation queries
# ---------------------------------------------------------------------------

# Excludes samples that fall inside a recorded incident window on the same
# server (P1c-2). Without this, the DETECTION baseline is poisoned by the
# very incident data it should be comparing the current value against — an
# ongoing lock cascade inflates its own baseline mean/stddev, which can mask
# the next incident or blow up the "normal" band. Mirrors the exclusion the
# display query already uses (agent/queries.py BASELINE_THREADS_RUNNING /
# BASELINE_QPS), but correlates via `{table}.server_id` — a plain column
# reference, not a bound parameter — instead of a fresh `?`. `{table}` has no
# alias in these templates, so qualifying by its real name is the only way to
# reach the outer row from inside the NOT EXISTS subquery, and it always
# matches whichever server_id the enclosing `{extra_where}` already filtered
# on. This keeps the existing (server_id, server_id) param tuples in
# _query_baseline() unchanged — no new `?` to thread through.
_EXCLUDE_INCIDENTS = """
      AND NOT EXISTS (
          SELECT 1 FROM incident_windows iw
          WHERE iw.server_id = {table}.server_id
            AND iw.start_time >= strftime('%Y-%m-%dT%H:%M:%f', {time_col}, '""" + WINDOW_LOOKBACK + """')
            AND {time_col}
                BETWEEN iw.start_time AND iw.end_time
      )
"""


def _utcnow() -> datetime:
    """Naive UTC now: the clock the baseline windows and freshness use."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso_ms(dt: datetime) -> str:
    """`dt` as strftime('%Y-%m-%dT%H:%M:%f') would write it."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def _same_hour_ranges(now: datetime) -> list[tuple[str, str]]:
    """[lo, hi) timestamp ranges of the same-hour baseline: on today's weekday
    in each of the last five weeks, the current UTC hour and the hours either
    side of it, clipped to the last 28 days and to 10 minutes ago.

    P1c-10: an exact-hour match over a 28-day same-weekday window yields only
    ~4 samples (one per matching weekday) -- too thin for a stable stddev. A
    +/-1-hour band roughly triples that to ~12. The band wraps the hour but
    stays on the same weekday (at 00:xx it is 00, 01 and 23 of that day), as
    the old strftime('%w'/'%H') filter did.

    Each range is read off the (server_id, time) index. Testing strftime of
    every row instead walked all 28 days to keep 15 hours of them. Bounds are
    strings in the stored format and compare as strings, as the 28-day /
    10-minute cutoffs always have; an hour bound is written without a
    fraction ('T09:00:00') so a row stamped exactly 'T09:00:00' still sorts
    inside its hour. Rows are stored in UTC, so the string's hour is the
    UTC hour.
    """
    lower = _iso_ms(now - timedelta(days=28))
    upper = _iso_ms(now - timedelta(minutes=10))
    hours = sorted({(now.hour + d) % 24 for d in (-1, 0, 1)})
    ranges: list[tuple[str, str]] = []
    for week in range(5):
        day = (now - timedelta(days=7 * week)).replace(hour=0, minute=0, second=0,
                                                         microsecond=0)
        for h in hours:
            lo = max((day + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S"), lower)
            hi = min((day + timedelta(hours=h + 1)).strftime("%Y-%m-%dT%H:%M:%S"), upper)
            if lo >= hi:
                continue
            if ranges and ranges[-1][1] == lo:
                ranges[-1] = (ranges[-1][0], hi)
            else:
                ranges.append((lo, hi))
    return ranges


def _ranges_cte(ranges: list[tuple[str, str]]) -> str:
    return "WITH ranges(lo, hi) AS (VALUES " + ", ".join(["(?, ?)"] * len(ranges)) + ")"


# Same hour (+/- 1h band), same day-of-week, last 4 weeks: the rows inside
# _same_hour_ranges(), one index range read per range. `{ranges_cte}` binds
# the ranges first, then each {extra_where} takes its server_id.
_BASELINE_SAME_HOUR_DOW = """
{ranges_cte}
SELECT AVG(val) as mean,
       CASE WHEN COUNT(*) > 1
            THEN SQRT(SUM((val - avg_sub.avg_val) * (val - avg_sub.avg_val)) / (COUNT(*) - 1))
            ELSE 0 END as stddev,
       COUNT(*) as cnt
FROM (
    SELECT {value_col} as val
    FROM ranges CROSS JOIN {table}
    WHERE {time_col} >= ranges.lo AND {time_col} < ranges.hi
      {extra_where}""" + _EXCLUDE_INCIDENTS + """
) sub
CROSS JOIN (
    SELECT AVG({value_col}) as avg_val
    FROM ranges CROSS JOIN {table}
    WHERE {time_col} >= ranges.lo AND {time_col} < ranges.hi
      {extra_where}""" + _EXCLUDE_INCIDENTS + """
) avg_sub
"""

# Rolling 24-hour baseline (for metrics without strong weekly patterns)
_BASELINE_24H = """
SELECT AVG(val) as mean,
       CASE WHEN COUNT(*) > 1
            THEN SQRT(SUM((val - avg_sub.avg_val) * (val - avg_sub.avg_val)) / (COUNT(*) - 1))
            ELSE 0 END as stddev,
       COUNT(*) as cnt
FROM (
    SELECT {value_col} as val
    FROM {table}
    WHERE {time_col} >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-24 hours')
      AND {time_col} < strftime('%Y-%m-%dT%H:%M:%f', 'now', '-30 minutes')
      {extra_where}""" + _EXCLUDE_INCIDENTS + """
) sub
CROSS JOIN (
    SELECT AVG({value_col}) as avg_val
    FROM {table}
    WHERE {time_col} >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-24 hours')
      AND {time_col} < strftime('%Y-%m-%dT%H:%M:%f', 'now', '-30 minutes')
      {extra_where}""" + _EXCLUDE_INCIDENTS + """
) avg_sub
"""

# Fallback while history is thin (bootstrapping): everything up to 10 minutes
# ago, but no further back than the same-hour baseline's 28 days, so a metric
# that keeps falling back does not read its whole history every cycle.
_BASELINE_ALL = """
SELECT AVG(val) as mean,
       CASE WHEN COUNT(*) > 1
            THEN SQRT(SUM((val - avg_sub.avg_val) * (val - avg_sub.avg_val)) / (COUNT(*) - 1))
            ELSE 0 END as stddev,
       COUNT(*) as cnt
FROM (
    SELECT {value_col} as val
    FROM {table}
    WHERE {time_col} >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-28 days')
      AND {time_col} < strftime('%Y-%m-%dT%H:%M:%f', 'now', '-10 minutes')
      {extra_where}
) sub
CROSS JOIN (
    SELECT AVG({value_col}) as avg_val
    FROM {table}
    WHERE {time_col} >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-28 days')
      AND {time_col} < strftime('%Y-%m-%dT%H:%M:%f', 'now', '-10 minutes')
      {extra_where}
) avg_sub
"""


# ---------------------------------------------------------------------------
# Metric definitions
# ---------------------------------------------------------------------------

# lock_frequency counts lock-wait rows per bucket of this many minutes. The
# current value and the baseline must use the same bucket: the current count
# used to cover 5 minutes while the baseline averaged whole hours, so the
# threshold sat ~12x above anything the current value could reach.
_LOCK_BUCKET_MINUTES = 5
_LOCK_BUCKET = (
    "strftime('%Y-%m-%d %H', snapshot_time), "
    f"CAST(strftime('%M', snapshot_time) AS INTEGER) / {_LOCK_BUCKET_MINUTES}"
)

#
# METRIC_CONFIGS — every query includes `AND server_id = ?` so a multi-server
# deployment computes independent baselines per server. The `extra_where`
# strings are used TWICE in the baseline templates (once in `sub`, once in
# `avg_sub`), so any caller of compute_baseline passes (server_id, server_id).
# current_query / baseline_query take a single (server_id,). A current_query
# that reads one sample also returns its `ts`, so compute_baseline can drop a
# value too old to describe the server now (see _is_stale).
#
METRIC_CONFIGS = {
    "qps": {
        "table": "global_status_snapshots",
        "time_col": "snapshot_time",
        "value_col": "per_second",
        "extra_where": "AND server_id = ? AND variable_name = 'Queries' AND per_second IS NOT NULL",
        "current_query": """
            SELECT per_second as val, snapshot_time as ts FROM global_status_snapshots
            WHERE variable_name = 'Queries' AND per_second IS NOT NULL
              AND server_id = ?
            ORDER BY snapshot_time DESC LIMIT 1
        """,
        "baseline_type": "same_hour",
        "high_z": 3.0,
        "low_z": -3.0,
        "min_samples": 3,
        "description": "Queries per second",
    },
    "threads_running": {
        "table": "global_status_snapshots",
        "time_col": "snapshot_time",
        "value_col": "raw_value",
        "extra_where": "AND server_id = ? AND variable_name = 'Threads_running'",
        "current_query": """
            SELECT raw_value as val, snapshot_time as ts FROM global_status_snapshots
            WHERE variable_name = 'Threads_running'
              AND server_id = ?
            ORDER BY snapshot_time DESC LIMIT 1
        """,
        "baseline_type": "same_hour",
        "high_z": 3.0,
        "low_z": None,  # low threads_running is fine
        "min_samples": 3,
        "description": "Active threads",
    },
    "threads_connected": {
        "table": "global_status_snapshots",
        "time_col": "snapshot_time",
        "value_col": "raw_value",
        "extra_where": "AND server_id = ? AND variable_name = 'Threads_connected'",
        "current_query": """
            SELECT raw_value as val, snapshot_time as ts FROM global_status_snapshots
            WHERE variable_name = 'Threads_connected'
              AND server_id = ?
            ORDER BY snapshot_time DESC LIMIT 1
        """,
        "baseline_type": "24h",
        "high_z": 3.0,
        "low_z": None,
        "min_samples": 5,
        "description": "Connected threads",
    },
    "cpu_utilization": {
        "table": "gcp_metric_snapshots",
        "time_col": "snapshot_time",
        "value_col": "value",
        "extra_where": "AND server_id = ? AND metric_name = 'cpu_utilization'",
        "current_query": """
            SELECT value as val, snapshot_time as ts FROM gcp_metric_snapshots
            WHERE metric_name = 'cpu_utilization'
              AND +server_id = ?
            ORDER BY snapshot_time DESC LIMIT 1
        """,
        "baseline_type": "same_hour",
        "high_z": 2.5,
        "low_z": None,
        "min_samples": 3,
        "description": "CPU utilization",
        # Absolute danger floor (Phase P1.2): a z-score spike measured off a
        # low, low-variance baseline (e.g. 6.6% CPU) must not read as
        # 'critical'. GCP CPU utilization is a 0..1 fraction. See
        # _apply_cpu_floor().
        "abs_floor": 0.50,
    },
    "memory_utilization": {
        "table": "gcp_metric_snapshots",
        "time_col": "snapshot_time",
        "value_col": "value",
        "extra_where": "AND server_id = ? AND metric_name = 'memory_utilization'",
        "current_query": """
            SELECT value as val, snapshot_time as ts FROM gcp_metric_snapshots
            WHERE metric_name = 'memory_utilization'
              AND +server_id = ?
            ORDER BY snapshot_time DESC LIMIT 1
        """,
        "baseline_type": "24h",
        "high_z": 2.5,
        "low_z": None,
        "min_samples": 5,
        "description": "Memory utilization",
    },
    "lock_frequency": {
        "table": "lock_wait_snapshots",
        "time_col": "snapshot_time",
        "value_col": "cnt",
        "extra_where": "AND server_id = ?",
        "current_query": """
            SELECT COUNT(*) as val FROM lock_wait_snapshots
            WHERE snapshot_time >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-""" + str(_LOCK_BUCKET_MINUTES) + """ minutes')
              AND server_id = ?
        """,
        # P1c-2: baseline_type=="custom" bypasses the _BASELINE_* templates
        # (and their _EXCLUDE_INCIDENTS splice) entirely -- _query_baseline
        # runs this string verbatim. The exclusion has to be hand-rolled
        # here, at the level that actually selects raw lock_wait_snapshots
        # ROWS (before GROUP BY collapses them into per-bucket counts), so a
        # bucket fully consumed by an incident just vanishes from the
        # GROUP BY result instead of contributing an inflated count. Buckets
        # with no lock waits produce no row, so the mean is over buckets that
        # had at least one (the conservative side for a high-only metric). Same
        # REPLACE-wrapped BETWEEN correlation as _EXCLUDE_INCIDENTS, but
        # correlating on the bare table name (no alias here) instead of a
        # `{table}` template placeholder, and with no new `?` -- server_id
        # is a plain column reference, so _query_baseline's
        # `n = q.count("?")` / `[server_id] * n` still binds correctly (2
        # placeholders, unchanged).
        "baseline_query": """
            SELECT AVG(val) as mean,
                   CASE WHEN COUNT(*) > 1
                        THEN SQRT(SUM((val - avg_sub.avg_val) * (val - avg_sub.avg_val)) / (COUNT(*) - 1))
                        ELSE 0 END as stddev,
                   COUNT(*) as cnt
            FROM (
                SELECT COUNT(*) as val
                FROM lock_wait_snapshots
                WHERE snapshot_time >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-7 days')
                  AND snapshot_time < strftime('%Y-%m-%dT%H:%M:%f', 'now', '-30 minutes')
                  AND server_id = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM incident_windows iw
                      WHERE iw.server_id = lock_wait_snapshots.server_id
                        AND iw.start_time >= strftime('%Y-%m-%dT%H:%M:%f',
                            lock_wait_snapshots.snapshot_time, '""" + WINDOW_LOOKBACK + """')
                        AND lock_wait_snapshots.snapshot_time
                            BETWEEN iw.start_time AND iw.end_time
                  )
                GROUP BY """ + _LOCK_BUCKET + """
            ) sub
            CROSS JOIN (
                SELECT AVG(val) as avg_val FROM (
                    SELECT COUNT(*) as val
                    FROM lock_wait_snapshots
                    WHERE snapshot_time >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-7 days')
                      AND snapshot_time < strftime('%Y-%m-%dT%H:%M:%f', 'now', '-30 minutes')
                      AND server_id = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM incident_windows iw
                          WHERE iw.server_id = lock_wait_snapshots.server_id
                            AND iw.start_time >= strftime('%Y-%m-%dT%H:%M:%f',
                                lock_wait_snapshots.snapshot_time, '""" + WINDOW_LOOKBACK + """')
                            AND lock_wait_snapshots.snapshot_time
                                BETWEEN iw.start_time AND iw.end_time
                      )
                    GROUP BY """ + _LOCK_BUCKET + """
                )
            ) avg_sub
        """,
        "baseline_type": "custom",
        "high_z": 2.5,
        "low_z": None,
        "min_samples": 3,
        "description": "Lock waits per 5 minutes",
    },
    # IMPORTANT: buffer_pool_hit_ratio deliberately bypasses the stale
    # buffer_pool_snapshots.hit_ratio column (see Phase 0.5 / audit finding #4).
    # HIT_RATE in INNODB_BUFFER_POOL_STATS is an instantaneous ~1-second
    # sample and returns 0 on idle intervals — broken for anomaly detection.
    # Both current_query and baseline_query compute the cumulative ratio
    # from Innodb_buffer_pool_reads / _read_requests in global_status_snapshots,
    # matching what api.query_helpers.latest_hit_ratio_pct does for the UI.
    "buffer_pool_hit_ratio": {
        "table": "global_status_snapshots",
        "time_col": "snapshot_time",
        "value_col": "val",  # unused; custom queries compute their own val
        "extra_where": "",   # unused; baseline_type=custom skips templates
        "current_query": """
            SELECT
                1.0 - (CAST(reads.raw_value AS REAL) / NULLIF(requests.raw_value, 0))
                AS val,
                reads.snapshot_time AS ts
            FROM global_status_snapshots reads
            JOIN global_status_snapshots requests
              ON requests.snapshot_time = reads.snapshot_time
             AND requests.server_id = reads.server_id
            WHERE reads.variable_name = 'Innodb_buffer_pool_reads'
              AND requests.variable_name = 'Innodb_buffer_pool_read_requests'
              AND reads.server_id = ?
              AND requests.raw_value > 0
            ORDER BY reads.snapshot_time DESC LIMIT 1
        """,
        # P1c-2: same gap as lock_frequency above -- baseline_type=="custom"
        # bypasses _EXCLUDE_INCIDENTS entirely. Here the exclusion only
        # needs to appear ONCE, inside the `ratios` CTE's WHERE clause,
        # because both downstream references (`FROM ratios` and avg_sub's
        # `FROM ratios`) read the same already-filtered CTE -- unlike
        # lock_frequency, which repeats the raw SELECT per branch. Still no
        # new `?`: correlates on the `reads` alias already in scope, so
        # _query_baseline's placeholder count (1) is unchanged.
        "baseline_query": """
            WITH ratios AS (
                SELECT
                    1.0 - (CAST(reads.raw_value AS REAL) / NULLIF(requests.raw_value, 0))
                        AS val
                FROM global_status_snapshots reads
                JOIN global_status_snapshots requests
                  ON requests.snapshot_time = reads.snapshot_time
                 AND requests.server_id = reads.server_id
                WHERE reads.variable_name = 'Innodb_buffer_pool_reads'
                  AND requests.variable_name = 'Innodb_buffer_pool_read_requests'
                  AND reads.server_id = ?
                  AND requests.raw_value > 0
                  AND reads.snapshot_time >= strftime('%Y-%m-%dT%H:%M:%f', 'now', '-24 hours')
                  AND reads.snapshot_time < strftime('%Y-%m-%dT%H:%M:%f', 'now', '-30 minutes')
                  AND NOT EXISTS (
                      SELECT 1 FROM incident_windows iw
                      WHERE iw.server_id = reads.server_id
                        AND iw.start_time >= strftime('%Y-%m-%dT%H:%M:%f',
                            reads.snapshot_time, '""" + WINDOW_LOOKBACK + """')
                        AND reads.snapshot_time
                            BETWEEN iw.start_time AND iw.end_time
                  )
            )
            SELECT AVG(val) as mean,
                   CASE WHEN COUNT(*) > 1
                        THEN SQRT(SUM((val - avg_sub.avg_val) * (val - avg_sub.avg_val)) / (COUNT(*) - 1))
                        ELSE 0 END as stddev,
                   COUNT(*) as cnt
            FROM ratios
            CROSS JOIN (SELECT AVG(val) as avg_val FROM ratios) avg_sub
        """,
        "baseline_type": "custom",  # escapes the format-string templates
        "high_z": None,  # high hit ratio is good
        "low_z": -2.5,   # detect drops
        "min_samples": 5,
        "description": "Buffer pool hit ratio",
    },
}


# ---------------------------------------------------------------------------
# Core detection logic
# ---------------------------------------------------------------------------

def _resolve_server_id(server_id: str | None) -> str:
    if server_id:
        return server_id
    try:
        from config.server_registry import get_server_registry
        return get_server_registry().get_default_server_id()
    except Exception:
        return "default"


# Variance-floor constants (P1c-3). A flat/near-flat baseline makes a raw
# z-score explode on a near-zero denominator — the fallback this replaces
# (stddev = mean * 0.01) could turn a trivial wobble into z=100+. _MIN_STDDEV
# floors the stddev so the resulting z-score stays finite. _MIN_ABS_DELTA is
# an ADDITIONAL gate for integer count metrics only (threads_running,
# threads_connected, qps): below that absolute move, don't even call it an
# anomaly. It intentionally has no entry — and no mean-relative fallback —
# for bounded-ratio metrics (buffer_pool_hit_ratio, cpu/memory_utilization):
# on a 0..1 scale a "50% of the mean" absolute move is structurally
# impossible, which would suppress a real catastrophic move (e.g. hit ratio
# 0.999 -> 0.95); those metrics rely on the floored stddev alone.
_MIN_STDDEV = {
    "qps": 1.0,
    "threads_running": 2.0,
    "threads_connected": 5.0,
    "cpu_utilization": 0.02,
    "memory_utilization": 0.02,
    "buffer_pool_hit_ratio": 0.005,
    "lock_frequency": 1.0,
}
_MIN_ABS_DELTA = {
    "threads_running": 5,
    "threads_connected": 20,
    "qps": 50,
}
# Relative stddev floor, as a fraction of the baseline mean, for the
# unbounded count/rate metrics. A history steadier than this (QPS 1000 +/- 5)
# is too thin to score against: without it a +5% move reads as z~10,
# critical. Bounded-ratio metrics are left out for the reason given above.
_REL_STDDEV_FLOOR = 0.05
_BOUNDED_RATIO_METRICS = {"buffer_pool_hit_ratio", "cpu_utilization", "memory_utilization"}


# A current value older than this many medium-loop cycles is ignored. Every
# metric's current value is collected by the medium loop, so a fresh one is at
# most one cycle old; an older one means collection stopped (server down,
# collectors failing), and re-scoring the last spike every cycle would keep an
# incident open for the whole outage.
_FRESH_CYCLES = 2
_MIN_FRESH_SECONDS = 600


def _max_current_age_seconds() -> float:
    try:
        from config import get_config
        medium = float((get_config().get("intervals") or {}).get("medium_loop", 300))
    except Exception:
        medium = 300.0
    return max(_FRESH_CYCLES * medium, _MIN_FRESH_SECONDS)


def _is_stale(ts) -> bool:
    """True when sample timestamp `ts` is older than _max_current_age_seconds().
    An unparseable timestamp counts as fresh: freshness must never hide data."""
    try:
        when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    age = _utcnow() - when
    return age.total_seconds() > _max_current_age_seconds()


def compute_baseline(
    metric_name: str,
    config: dict,
    server_id: str | None = None,
) -> Baseline | None:
    """Compute statistical baseline for a metric on a specific server.

    Tries the preferred baseline window first, then falls back to all
    available data if there aren't enough samples (bootstrapping phase).
    """
    sid = _resolve_server_id(server_id)
    min_samples = config.get("min_samples", 3)

    try:
        with get_mon_reader() as conn:
            # Get current value (current_query has exactly one `?` for server_id)
            row = conn.execute(config["current_query"], (sid,)).fetchone()
            if not row or row["val"] is None:
                return None
            if "ts" in row.keys() and _is_stale(row["ts"]):
                return None
            current = float(row["val"])

            # Try primary baseline
            brow = _query_baseline(conn, config, sid)

            # Fall back to all available data if insufficient samples
            if not brow or brow["cnt"] < min_samples:
                if config["baseline_type"] != "custom":
                    query = _BASELINE_ALL.format(**config)
                    # _BASELINE_ALL uses {extra_where} twice → two server_id params
                    brow = conn.execute(query, (sid, sid)).fetchone()

            if not brow or brow["cnt"] < min_samples:
                return None

            mean = float(brow["mean"] or 0)
            stddev = float(brow["stddev"] or 0)

            # Variance floor (P1c-3): flat/near-flat history would make a raw
            # z-score explode on a near-zero denominator, so floor the stddev
            # to the larger of the absolute floor and 5% of the mean.
            # INTEGER count metrics (those with a _MIN_ABS_DELTA entry) also
            # require a material absolute move — a 1->3 threads blip is noise.
            # Bounded-ratio metrics (hit_ratio, cpu, memory) use the absolute
            # stddev floor ALONE: 5% of a 0.999 hit ratio is 0.05, which
            # would hide a catastrophic 0.999->0.95 drop.
            floor = _MIN_STDDEV.get(metric_name, 1.0)
            if metric_name not in _BOUNDED_RATIO_METRICS:
                floor = max(floor, abs(mean) * _REL_STDDEV_FLOOR)
            if stddev < floor:
                abs_delta_floor = _MIN_ABS_DELTA.get(metric_name)
                if abs_delta_floor is not None and abs(current - mean) < abs_delta_floor:
                    return None
                stddev = floor

            return Baseline(
                metric=metric_name,
                mean=mean,
                stddev=stddev,
                sample_count=int(brow["cnt"]),
                current=current,
            )
    except Exception as e:
        logger.debug(f"Baseline computation failed for {metric_name}/{sid}: {e}")
        return None


def _query_baseline(conn, config: dict, server_id: str):
    """Run the primary baseline query for a specific server.

    For custom baseline_query, we count placeholders and pass server_id
    that many times — different custom queries have different numbers of
    `server_id = ?` clauses (lock_frequency has 2, buffer_pool_hit_ratio
    has 1 via a CTE).
    """
    if config["baseline_type"] == "custom":
        q = config["baseline_query"]
        n = q.count("?")
        params = tuple([server_id] * n)
        return conn.execute(q, params).fetchone()
    elif config["baseline_type"] == "same_hour":
        ranges = _same_hour_ranges(_utcnow())
        query = _BASELINE_SAME_HOUR_DOW.format(ranges_cte=_ranges_cte(ranges), **config)
        # the ranges, then {extra_where} (inlined twice in the template)
        params = [b for r in ranges for b in r] + [server_id, server_id]
        return conn.execute(query, params).fetchone()
    else:  # 24h
        query = _BASELINE_24H.format(**config)
        return conn.execute(query, (server_id, server_id)).fetchone()


def _apply_cpu_floor(severity: str, current_value: float | None, floor: float = 0.50) -> str:
    """Downgrade a CPU anomaly that is below an absolute danger floor.

    A z-score spike measured off a low, low-variance baseline (e.g. 6.6% CPU)
    must not read as 'critical'. GCP CPU is a 0..1 fraction.
    """
    if current_value is not None and current_value < floor and severity == "critical":
        return "warning"
    return severity


def _baselines(server_id: str, max_age_seconds: float | None) -> dict:
    """{metric: Baseline or None} for one server, from the cache when the
    entry is younger than `max_age_seconds` (default: _cache_ttl_seconds();
    0 forces a fresh pass)."""
    ttl = _cache_ttl_seconds() if max_age_seconds is None else max_age_seconds
    now = _clock()
    with _cache_lock:
        hit = _detect_cache.get(server_id)
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    baselines = {
        metric_name: compute_baseline(metric_name, config, server_id=server_id)
        for metric_name, config in METRIC_CONFIGS.items()
    }
    with _cache_lock:
        _detect_cache[server_id] = (now, baselines)
    return baselines


def _classify(
    server_id: str,
    baselines: dict,
    z_threshold_override: float | None,
) -> list[AnomalyResult]:
    """Apply each metric's thresholds (or the override) to its baseline."""
    anomalies = []
    ts = datetime.now(timezone.utc).isoformat()

    for metric_name, config in METRIC_CONFIGS.items():
        baseline = baselines.get(metric_name)
        if baseline is None:
            continue

        # A metric with high_z/low_z = None has opted OUT of that side of
        # detection (e.g. buffer_pool_hit_ratio disables high-side because a high
        # hit ratio is good). An alert-path z override must not re-enable it —
        # only tighten/loosen a side that is already active.
        high_z = config.get("high_z")
        low_z = config.get("low_z")
        if z_threshold_override and high_z is not None:
            high_z = z_threshold_override
        if z_threshold_override and low_z is not None:
            low_z = -z_threshold_override

        z = baseline.z_score
        pct = baseline.pct_change

        # Check for high anomaly
        if high_z is not None and z >= high_z:
            severity = "critical" if z >= high_z * 1.5 else "warning"
            if metric_name == "cpu_utilization":
                severity = _apply_cpu_floor(
                    severity, baseline.current, config.get("abs_floor", 0.50)
                )
            anomalies.append(AnomalyResult(
                metric=metric_name,
                current=baseline.current,
                baseline_mean=baseline.mean,
                baseline_stddev=baseline.stddev,
                z_score=z,
                pct_change=pct,
                direction="high",
                severity=severity,
                server_id=server_id,
                detected_at=ts,
            ))

        # Check for low anomaly
        elif low_z is not None and z <= low_z:
            severity = "critical" if z <= low_z * 1.5 else "warning"
            anomalies.append(AnomalyResult(
                metric=metric_name,
                current=baseline.current,
                baseline_mean=baseline.mean,
                baseline_stddev=baseline.stddev,
                z_score=z,
                pct_change=pct,
                direction="low",
                severity=severity,
                server_id=server_id,
                detected_at=ts,
            ))

    # Sort: critical first, then by absolute z-score
    anomalies.sort(key=lambda a: (0 if a.severity == "critical" else 1, -abs(a.z_score)))
    return anomalies


def detect_anomalies(
    server_id: str | None = None,
    z_threshold_override: float | None = None,
    max_age_seconds: float | None = None,
) -> list[AnomalyResult]:
    """
    Run anomaly detection across all configured metrics for a specific server.

    Baselines are cached per server (see _detect_cache): a call within half a
    medium-loop interval of the last pass reuses it and only re-applies the
    thresholds, so the alert rule after the pipeline costs no queries.
    `max_age_seconds=0` forces a fresh pass (the pipeline does).
    """
    sid = _resolve_server_id(server_id)
    return _classify(sid, _baselines(sid, max_age_seconds), z_threshold_override)


# ---------------------------------------------------------------------------
# Alert rule integration
# ---------------------------------------------------------------------------

def evaluate_anomaly(rule_config: dict, server_id: str | None = None) -> Alert | None:
    """
    Alert rule: fire if any metric has a statistical anomaly.

    Integrates with the existing alerting engine via RULE_EVALUATORS. Runs in
    the medium loop right after the anomaly pipeline and reuses that pass's
    baselines (see _detect_cache), applying its own z_threshold.
    """
    sid = _resolve_server_id(server_id)
    z_threshold = rule_config.get("z_threshold", 3.0)
    anomalies = detect_anomalies(server_id=sid, z_threshold_override=z_threshold)

    if not anomalies:
        return None

    # Build message from worst anomaly
    worst = anomalies[0]

    message_parts = []
    for a in anomalies[:3]:  # Top 3 in message
        d = METRIC_CONFIGS.get(a.metric, {}).get("description", a.metric)
        dir_w = "above" if a.direction == "high" else "below"
        message_parts.append(
            f"{d}: {a.current:.2f} ({a.pct_change:+.0f}% {dir_w} baseline, z={a.z_score:.1f})"
        )

    sev = Severity.CRITICAL if worst.severity == "critical" else Severity.WARNING

    # Namespace the rule_name by server so cooldowns on one server don't
    # suppress alerts on another. The alerting engine's cooldown tracker keys
    # on rule_name, so the namespace has to happen here.
    return Alert(
        rule_name=f"anomaly_detection:{sid}",
        severity=sev,
        message=f"Anomaly detected on {sid} — {'; '.join(message_parts)}",
        context={
            "server_id": sid,
            "anomaly_count": len(anomalies),
            "anomalies": [
                {
                    "metric": a.metric,
                    "current": a.current,
                    "baseline_mean": a.baseline_mean,
                    "baseline_stddev": a.baseline_stddev,
                    "z_score": a.z_score,
                    "pct_change": a.pct_change,
                    "direction": a.direction,
                    "severity": a.severity,
                }
                for a in anomalies
            ],
        },
    )
