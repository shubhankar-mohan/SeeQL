"""
Auto-EXPLAIN Collector — runs in the medium loop.

Automatically captures EXPLAIN JSON for the top-N most expensive
queries by total time. This gives the LLM agent the ability to:
    - See full scan vs index scan
    - Detect missing indexes
    - Identify suboptimal join strategies
    - Track plan changes over time

Safety:
    - Uses EXPLAIN only (read-only, never executes the query)
    - Skips DDL, DML, and non-SELECT statements
    - Skips sample text holding more than one statement (the monitored-MySQL
      pool also disables multi-statement execution)
    - Stops for the cycle after one EXPLAIN times out on a metadata lock
    - Truncates large plans to 64KB
    - Has its own error handling per query
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING

from collectors.base import BaseCollector
from collectors import queries
from config import get_excluded_schemas_sql, get_limits
from storage import writer

if TYPE_CHECKING:
    from config.server_context import ServerContext

logger = logging.getLogger(__name__)

# Statements safe to EXPLAIN
_EXPLAINABLE_PREFIXES = ("SELECT", "WITH")

# Max EXPLAIN JSON size to store
_MAX_EXPLAIN_SIZE = 65536

# ER_LOCK_WAIT_TIMEOUT: the session's lock_wait_timeout ran out, e.g. queued
# behind a pending ALTER on the table.
_LOCK_WAIT_TIMEOUT_ERRNO = 1205


class _LockWaitTimeout(Exception):
    """An EXPLAIN gave up waiting for a metadata lock."""


def _single_statement(sql_text: str) -> str | None:
    """The statement without a trailing ';', or None if the text holds more
    than one statement. Any other ';' counts, even inside a quoted literal:
    skipping one EXPLAIN is cheaper than parsing quotes and comments well
    enough to be sure."""
    sql = sql_text.strip()
    if sql.endswith(";"):
        sql = sql[:-1].rstrip()
    if ";" in sql:
        return None
    return sql


class ExplainCaptureCollector(BaseCollector):
    """Captures EXPLAIN JSON for top-N expensive queries."""

    @property
    def name(self) -> str:
        return "explain_capture"

    def collect(self, now: datetime, ctx: ServerContext) -> dict:
        limits = get_limits()
        excluded = get_excluded_schemas_sql()
        top_n = limits.get("explain_top_n", 10)

        # Get top-N queries by total time
        digest_sql = queries.QUERY_DIGESTS.format(
            excluded_schemas=excluded,
            max_digest_len=limits.get("digest_text_max_len", 200),
            limit=top_n,
        )

        with ctx.get_connection() as conn:
            cursor = conn.cursor(dictionary=True)
            cursor.execute(digest_sql)
            top_queries = cursor.fetchall()

            rows = []
            for q in top_queries:
                # Prefer query_sample_text (real SQL with values) over digest_text
                # digest_text has ? placeholders and is truncated — can't be EXPLAINed
                sql_text = q.get("query_sample_text") or q.get("digest_text") or ""
                if not sql_text:
                    continue

                # Only EXPLAIN SELECT/WITH statements
                normalized = sql_text.strip().upper()
                if not normalized.startswith(_EXPLAINABLE_PREFIXES):
                    continue
                sql_text = _single_statement(sql_text)
                if sql_text is None:
                    logger.debug(
                        "skipping EXPLAIN for %s — sample text holds more than one statement",
                        (q.get("digest") or "?")[:16],
                    )
                    continue

                schema_name = q.get("schema_name")
                digest = q.get("digest") or ""
                if not schema_name:
                    # P1b-10: a NULL/empty schema_name means we don't know
                    # which database this query ran against. EXPLAINing it
                    # anyway would silently run under whatever schema a
                    # previous iteration's `USE` left active on this shared
                    # connection, producing a plan for the wrong schema
                    # instead of no plan at all.
                    logger.debug("skipping EXPLAIN for %s — no schema recorded", digest[:16])
                    continue

                try:
                    explain_json = self._run_explain(conn, q, sql_text)
                except _LockWaitTimeout as e:
                    # Every other EXPLAIN on that table would wait just as
                    # long; one wait per cycle keeps the medium loop moving.
                    logger.warning(
                        f"explain_capture: EXPLAIN on `{schema_name}` timed out waiting "
                        f"for a metadata lock (pending DDL?); skipping the remaining "
                        f"EXPLAINs this cycle: {e}"
                    )
                    break
                if explain_json:
                    rows.append({
                        "captured_at": now,
                        "server_id": ctx.server_id,
                        "digest": q.get("digest"),
                        "digest_text": q.get("digest_text", ""),
                        "schema_name": schema_name,
                        "explain_json": explain_json,
                        "total_time_sec": q.get("total_time_sec"),
                        "avg_time_sec": q.get("avg_time_sec"),
                        "exec_count": q.get("exec_count"),
                    })

        logger.info(
            f"explain_capture: captured {len(rows)} EXPLAIN plan(s) this cycle "
            f"(top_n={top_n}, candidates={len(top_queries)})"
        )
        return {"explain_captures": rows}

    def store(self, data: dict) -> None:
        if data["explain_captures"]:
            writer.write_explain_captures(data["explain_captures"])

    def _run_explain(self, conn, query_info: dict, sql_text: str) -> str | None:
        """Run EXPLAIN FORMAT=JSON on a query. Returns JSON string or None."""
        schema = query_info.get("schema_name")

        try:
            cursor = conn.cursor(dictionary=True)

            # Switch to the query's schema if known
            if schema:
                cursor.execute(f"USE `{schema}`")

            explain_sql = queries.EXPLAIN_PREFIX + sql_text
            cursor.execute(explain_sql)
            result = cursor.fetchone()

            if not result:
                return None

            # EXPLAIN FORMAT=JSON returns a single column named 'EXPLAIN'
            explain_output = result.get("EXPLAIN", "")
            if len(explain_output) > _MAX_EXPLAIN_SIZE:
                explain_output = explain_output[:_MAX_EXPLAIN_SIZE]

            # Validate it's actual JSON
            json.loads(explain_output)
            return explain_output

        except Exception as e:
            if getattr(e, "errno", None) == _LOCK_WAIT_TIMEOUT_ERRNO:
                raise _LockWaitTimeout(str(e)) from e
            logger.debug(
                f"EXPLAIN failed for digest {(query_info.get('digest') or '?')[:16]}: {e}"
            )
            return None


_explain_capture_collector = ExplainCaptureCollector()
