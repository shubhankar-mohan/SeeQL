"""Per-digest activity in a time window, from cumulative digest counters.

exec_count, total_time_sec, rows_examined and the other SUM_*/COUNT_* columns
of query_digest_snapshots are performance_schema's CUMULATIVE counters: each
snapshot holds the total since the digest was first seen (or since the last
TRUNCATE / restart / digest-table eviction). Summing them over a window
multiplies each by the number of snapshots: three snapshots of a digest at
1,000,000 / 1,000,100 / 1,000,200 executions are 200 executions, not
3,000,300.

The window value of a counter is the sum of its increases between
consecutive snapshots of the same (server, schema, digest) series:

* the first snapshot in the window is compared with the last snapshot before
  the window, when one exists;
* a decrease means the counters were reset, so the new value is the increase;
* a snapshot with no earlier snapshot at all (the first SeeQL ever took of
  the series) adds nothing: its counters cover an unknown stretch of time
  before it. A digest seen only once, with nothing before it, therefore
  shows 0 until its second snapshot.

Average time over the window is (increase in total time) / (increase in
executions). max_time_sec stays the counter's own maximum, i.e. since the
counters last reset, as performance_schema keeps no per-window maximum.
"""

from collections.abc import Sequence

COUNTERS = (
    "exec_count", "total_time_sec", "rows_examined", "rows_sent", "rows_affected",
    "tmp_tables", "tmp_disk_tables", "full_joins", "full_scans", "no_index_used",
    "no_good_index_used", "sort_merge_passes", "sum_errors", "sum_warnings",
)


def increases(counters: Sequence[str], start: str, end: str | None = None,
              where: str = "", carry: Sequence[str] = ()) -> str:
    """SELECT returning one row per snapshot in the window, with `d_<counter>`
    = that counter's increase since the series' previous snapshot (NULL for
    a series' first snapshot ever; see the module docstring).

    `start`/`end` are SQL expressions (a `?`/`:name` placeholder or a
    strftime('now', ...) call); with no `end` the window is open-ended.
    `start` appears twice in the SQL, so give it as a named parameter or an
    expression, never as `?`. `where` is extra `AND ...` filters on the
    in-window rows (column names unqualified). `carry` names more columns to
    pass through from each in-window row.

    Output columns: server_id, schema_name, digest, snapshot_time,
    max_time_sec, *carry, d_<counter>... . Group by digest and SUM the
    d_ columns (SUM skips the NULLs).

    Cost: one range read of the window (the time index) sorted by series,
    two rowid reads per row, and one index seek per series for the snapshot
    before the window. Only ids go through the window sort: a LAG per
    counter made the 30-day Queries page twice as slow.
    """
    bad = [c for c in (*counters, *carry) if not c.isidentifier()]
    if bad or any(c not in COUNTERS for c in counters):
        raise ValueError(f"not a digest counter: {bad or counters}")
    window = (f"snapshot_time BETWEEN {start} AND {end}" if end
              else f"snapshot_time >= {start}")
    deltas = ",\n       ".join(
        f"CASE WHEN s.{c} < p.{c} THEN s.{c} ELSE s.{c} - p.{c} END AS d_{c}"
        for c in counters)
    carried = "".join(f", s.{c}" for c in carry)
    return f"""
SELECT s.server_id, s.schema_name, s.digest, s.snapshot_time, s.max_time_sec{carried},
       {deltas}
FROM (
    SELECT id, LAG(id) OVER w AS prev_id
    FROM query_digest_snapshots
    WHERE {window}
      {where}
    WINDOW w AS (PARTITION BY server_id, schema_name, digest ORDER BY snapshot_time)
) k
JOIN query_digest_snapshots s ON s.id = k.id
-- The previous snapshot of the series; for its first one in the window, the
-- last one before the window (one index seek per series).
LEFT JOIN query_digest_snapshots p ON p.id = CASE WHEN k.prev_id IS NOT NULL
    THEN k.prev_id ELSE (
        SELECT id FROM query_digest_snapshots
        WHERE digest = s.digest AND +server_id = s.server_id
          AND schema_name IS s.schema_name AND snapshot_time < {start}
        ORDER BY snapshot_time DESC LIMIT 1) END
"""


def window_totals(counters: Sequence[str], start: str, end: str | None = None,
                  where: str = "") -> str:
    """SELECT returning one row per digest seen in the window: each counter's
    increase over the window (0 when none was measured), avg_time_sec (when
    exec_count and total_time_sec are among `counters`), max_time_sec, and
    first_snapshot/last_snapshot, the digest's first and last snapshot times
    in the window. Arguments as for increases(); several servers and schemas
    sharing a digest are added together."""
    totals = ",\n       ".join(f"COALESCE(SUM(d_{c}), 0) AS {c}" for c in counters)
    avg = (",\n       SUM(d_total_time_sec) / NULLIF(SUM(d_exec_count), 0) AS avg_time_sec"
           if {"exec_count", "total_time_sec"} <= set(counters) else "")
    return f"""
SELECT digest,
       {totals}{avg},
       MAX(max_time_sec) AS max_time_sec,
       MIN(snapshot_time) AS first_snapshot,
       MAX(snapshot_time) AS last_snapshot
FROM ({increases(counters, start, end, where)})
GROUP BY digest
"""


def latest_in_window(digest: str, start: str, end: str | None = None,
                     where: str = "") -> str:
    """Scalar subquery: id of `digest`'s newest snapshot in the window, for
    its text columns (digest_text, schema_name, last_seen, ...). `digest` is
    an SQL expression, e.g. `a.digest`; `where` as for increases()."""
    window = (f"snapshot_time BETWEEN {start} AND {end}" if end
              else f"snapshot_time >= {start}")
    return f"""(
    SELECT id FROM query_digest_snapshots
    WHERE digest = {digest} AND {window} {where}
    ORDER BY snapshot_time DESC LIMIT 1)"""


# Regressions compare the last hour with the week before it.
HOUR_AGO = "strftime('%Y-%m-%dT%H:%M:%f', 'now', '-1 hour')"
WEEK_AGO = "strftime('%Y-%m-%dT%H:%M:%f', 'now', '-7 days')"


def recent_vs_baseline(where: str = "", recent: str = HOUR_AGO,
                       baseline: str = WEEK_AGO) -> str:
    """SELECT returning one row per digest with snapshots since `baseline`:
    recent_avg / recent_execs over [recent, now] and baseline_avg /
    baseline_execs over [baseline, recent), each average the increase in
    total time over the increase in executions (NULL with no executions),
    and last_id, the id of the digest's newest snapshot (for its text).

    Not avg_time_sec: that column is the lifetime average, so averaging it
    over a window barely moves for a digest with a long history. An increase
    belongs to the window of the snapshot that measured it. `where` as for
    increases()."""
    r = f"snapshot_time >= {recent}"
    return f"""
SELECT digest,
       SUM(CASE WHEN {r} THEN d_total_time_sec END)
           / NULLIF(SUM(CASE WHEN {r} THEN d_exec_count END), 0) AS recent_avg,
       COALESCE(SUM(CASE WHEN {r} THEN d_exec_count END), 0) AS recent_execs,
       SUM(CASE WHEN NOT {r} THEN d_total_time_sec END)
           / NULLIF(SUM(CASE WHEN NOT {r} THEN d_exec_count END), 0) AS baseline_avg,
       COALESCE(SUM(CASE WHEN NOT {r} THEN d_exec_count END), 0) AS baseline_execs,
       -- the bare id comes from the row holding the MAX
       id AS last_id, MAX(snapshot_time) AS last_snapshot
FROM ({increases(("exec_count", "total_time_sec"), baseline, where=where, carry=["id"])})
GROUP BY digest
"""


def regressions(where: str = "", text_where: str = "", min_factor: str = "?",
                min_recent_avg: str = "?", limit: int | None = 20) -> str:
    """SELECT of digests whose last-hour average is at least `min_factor`
    times the baseline's and at least `min_recent_avg` seconds (both SQL
    expressions), slowest-growing first: digest, digest_text, schema_name
    (from the newest snapshot), recent_avg, baseline_avg, regression_factor,
    recent_execs, baseline_execs. `where` filters the snapshots read (as for
    increases()); `text_where` is extra `AND ...` conditions on the newest
    snapshot `l`. Positional parameters bind in that order: `where`,
    `text_where`, `min_factor`, `min_recent_avg`."""
    return f"""
SELECT w.digest, l.digest_text, l.schema_name, w.recent_avg, w.baseline_avg,
       w.recent_avg / w.baseline_avg AS regression_factor,
       w.recent_execs, w.baseline_execs
-- CROSS JOIN keeps w the outer loop: one rowid lookup per digest, never a
-- walk of l through an index that `text_where` happens to match.
FROM ({recent_vs_baseline(where)}) w
CROSS JOIN query_digest_snapshots l ON l.id = w.last_id {text_where}
WHERE w.baseline_avg > 0
  AND w.recent_avg / w.baseline_avg >= {min_factor}
  AND w.recent_avg >= {min_recent_avg}
ORDER BY regression_factor DESC, w.digest
{f"LIMIT {int(limit)}" if limit else ""}
"""
