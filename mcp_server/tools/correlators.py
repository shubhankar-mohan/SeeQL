"""
Correlator tools — thin wrappers around alerting.correlators.
"""

import logging
from datetime import datetime, timedelta, timezone

from mcp_server.safety import MCPSafety, wrap_tool

logger = logging.getLogger(__name__)

# The correlator runs several SQLite reads per suspect digest; a client once
# passed 5,000 and got 6 MB back. Same ceiling as top_n.
MAX_SUSPECT_DIGESTS = 20


def register(mcp, safety: MCPSafety) -> None:
    @mcp.tool(
        name="seeql_find_missing_index_candidates",
        description=(
            "Run the missing-index correlator over a time window. Joins "
            "rows_examined/rows_sent ratios, cached EXPLAIN plans, recent "
            "DDL (including dropped indexes), unused indexes, and "
            "redundant indexes into structured evidence. Essential tool "
            "for 'why did this query get slow?' — returns per-digest "
            "evidence with a confidence score. Zero MySQL cost. "
            f"`suspect_digests` is de-duplicated and capped at "
            f"{MAX_SUSPECT_DIGESTS}."
        ),
    )
    def find_missing_index_candidates_tool(
        server: str | None = None,
        window_start: str | None = None,
        window_end: str | None = None,
        suspect_digests: list[str] | None = None,
        top_n: int = 5,
    ) -> dict:
        def _impl(
            server=server,
            window_start=window_start,
            window_end=window_end,
            suspect_digests=suspect_digests,
            top_n=top_n,
        ):
            return _find_missing_index_impl(
                server, window_start, window_end, suspect_digests, top_n,
            )
        return wrap_tool(safety, "seeql_find_missing_index_candidates", _impl)(
            server=server,
            window_start=window_start,
            window_end=window_end,
            suspect_digests=suspect_digests,
            top_n=top_n,
        )


def _find_missing_index_impl(
    server: str | None,
    window_start: str | None,
    window_end: str | None,
    suspect_digests: list[str] | None,
    top_n: int,
) -> dict:
    from alerting.correlators.missing_index import correlate_missing_index
    from mcp_server.tools.schema import ddl_index_diff
    sid = server or _default_server()
    now = datetime.now(timezone.utc)
    ws = window_start or (now - timedelta(hours=1)).isoformat()
    we = window_end or now.isoformat()

    dropped = 0
    if suspect_digests:
        unique = list(dict.fromkeys(str(x) for x in suspect_digests if x))
        dropped = max(0, len(unique) - MAX_SUSPECT_DIGESTS)
        suspect_digests = unique[:MAX_SUSPECT_DIGESTS]

    correlation = correlate_missing_index(
        server_id=sid,
        window_start=ws,
        window_end=we,
        suspect_digests=suspect_digests,
        top_n=max(1, min(top_n, 20)),
    )
    d = correlation.to_dict()
    # Index names instead of the full old/new CREATE TABLE text per DDL row.
    for ev in d.get("evidence") or []:
        slim = []
        for change in ev.get("recent_ddl") or []:
            row = {k: v for k, v in change.items() if k not in ("old_ddl", "new_ddl")}
            row.update(ddl_index_diff(change.get("old_ddl"), change.get("new_ddl")))
            slim.append(row)
        ev["recent_ddl"] = slim
    if dropped:
        d["suspect_digests_dropped"] = dropped
    d["markdown"] = correlation.to_markdown()
    return d


def _default_server() -> str:
    from config.server_registry import get_server_registry
    return get_server_registry().get_default_server_id()
