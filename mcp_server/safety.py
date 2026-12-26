"""
MCP server safety rails.

Four complementary guards:

1. **Server allowlist** — every tool and resource checks the server it
   will actually read against `mcp.allowed_servers`: an explicit `server`,
   otherwise the registry default (also for tools without a `server`
   parameter), or the row's server for id-based tools (incident,
   investigation, replay, abort). List tools without `server` only list
   allowed servers. Empty list = any server SeeQL knows about is allowed.

2. **Session budget** — counts live-MySQL and explain_query calls against
   caps. Reuses the same mental model as `alerting.budget.Budget` (used by
   the webhook investigator). For MCP stdio there's exactly one session;
   for HTTP we use a module-level budget for MVP (per-session is a
   follow-up).

3. **Action-tool gate** — trigger/abort/explain_query are off by default.
   Individual flags allow enabling each without unlocking everything.

4. **Rate limiter** — per-tool-name token bucket to stop a runaway Claude
   loop from hammering any single tool (including snapshot tools).

5. **Response cap** — every tool result is cut to `mcp.max_response_bytes`
   (default 64 KB of JSON) with an explicit `_truncated` marker, so one call
   can't push megabytes into the client's context or memory.

All guards return structured error messages the MCP client sees as normal
tool errors — the LLM naturally backs off, same pattern `agent.tools`
already uses for other tool failures.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)


# Same classification as alerting.budget — kept in sync manually (tools
# don't change often). Snapshot tools are always free (SQLite-only).
LIVE_TOOLS: set[str] = {
    "seeql_get_live_processlist",
    "seeql_get_live_locks",
    "seeql_get_live_transactions",
    "seeql_get_live_innodb_status",
    "seeql_get_index_stats",
    "seeql_get_table_status",
    # These read cached/snapshot data first but fall through to a LIVE query
    # against production on a miss, so they must count against the live budget
    # (otherwise an MCP client can exhaust the explain budget and then issue
    # uncapped live EXPLAIN / SHOW CREATE TABLE via these).
    "seeql_run_explain",
    "seeql_get_table_schema",
}
EXPENSIVE_TOOL = "seeql_explain_query"
ACTION_TOOLS: set[str] = {
    "seeql_trigger_investigation",
    "seeql_abort_investigation",
}
# Cache-first tools: charged against the live budget ONLY when they actually
# hit production (result source=='live'); a cache/snapshot hit is free so a
# read-only session can keep reading cached plans.
_CACHE_FIRST_TOOLS: set[str] = {"seeql_run_explain", "seeql_get_table_schema"}

# Default cap on one tool response, measured as indented JSON (the form
# FastMCP sends as text content). About 16k tokens.
DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024


# ---------------------------------------------------------------------------
# MCPSafety — single object, constructed once per server instance
# ---------------------------------------------------------------------------

@dataclass
class MCPSafety:
    """Runtime-configurable safety context for the MCP server."""

    allowed_servers: list[str] = field(default_factory=list)
    live_calls_per_session: int = 30
    explain_calls_per_session: int = 5
    tools_per_minute: int = 60
    action_tools_enabled: bool = False
    allow_trigger: bool = False
    allow_abort: bool = False
    allow_explain_query: bool = False
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES

    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _live_used: int = field(default=0, init=False)
    _explain_used: int = field(default=0, init=False)
    _buckets: dict[str, dict] = field(default_factory=dict, init=False)
    _session_started_at: float = field(default_factory=time.monotonic, init=False)

    # -----------------------------------------------------------------
    # Server allowlist
    # -----------------------------------------------------------------

    def is_allowed(self, server_id: str | None) -> bool:
        return not self.allowed_servers or server_id in self.allowed_servers

    def require_allowed(self, server_id: str | None) -> None:
        """Raise ToolRejected unless `server_id` (a resolved id) is allowed."""
        if not self.is_allowed(server_id):
            raise ToolRejected(
                f"server '{server_id}' is not in mcp.allowed_servers. "
                f"Allowed: {sorted(self.allowed_servers)}"
            )

    def resolve_server(self, server: str | None) -> str | None:
        """The server a call will read, checked against the allowlist.

        With an allowlist, None resolves to the registry default and that id
        is checked (it used to skip the check and read the default anyway).
        With no allowlist `server` is returned unchanged, and the tool
        resolves None itself as before.
        """
        if not self.allowed_servers:
            return server
        sid = server or _default_server()
        self.require_allowed(sid)
        return sid

    def check_server(self, server: str | None) -> None:
        """Raise ToolRejected if `server` (None = the registry default)
        isn't allowed."""
        self.resolve_server(server)

    def allowed_or_none(self) -> list[str] | None:
        """The allowlist for SQL filters, or None when every server is allowed."""
        return sorted(self.allowed_servers) or None

    # -----------------------------------------------------------------
    # Session budget
    # -----------------------------------------------------------------

    def check_budget(self, tool_name: str) -> None:
        """Raise ToolRejected if `tool_name` is budget-exhausted."""
        with self._lock:
            if tool_name == EXPENSIVE_TOOL and self._explain_used >= self.explain_calls_per_session:
                raise ToolRejected(
                    f"session budget exhausted for EXPLAIN calls "
                    f"({self._explain_used}/{self.explain_calls_per_session}). "
                    f"Rely on EXPLAIN plans already captured in snapshots instead."
                )
            if tool_name in LIVE_TOOLS and self._live_used >= self.live_calls_per_session:
                raise ToolRejected(
                    f"session budget exhausted for live-MySQL tools "
                    f"({self._live_used}/{self.live_calls_per_session}). "
                    f"Use read-only SQLite tools instead."
                )

    def record_call(self, tool_name: str) -> None:
        with self._lock:
            if tool_name == EXPENSIVE_TOOL:
                self._explain_used += 1
            elif tool_name in LIVE_TOOLS:
                self._live_used += 1

    # -----------------------------------------------------------------
    # Action-tool gate
    # -----------------------------------------------------------------

    def check_action(self, tool_name: str) -> None:
        if tool_name not in ACTION_TOOLS and tool_name != EXPENSIVE_TOOL:
            return
        if tool_name == EXPENSIVE_TOOL:
            if not (self.action_tools_enabled and self.allow_explain_query):
                raise ToolRejected(
                    "seeql_explain_query is disabled. Set "
                    "mcp.action_tools_enabled=true and mcp.allow_explain_query=true "
                    "to enable (arbitrary-SQL EXPLAIN is high-risk)."
                )
            return
        if not self.action_tools_enabled:
            raise ToolRejected(
                f"{tool_name} is disabled. Set mcp.action_tools_enabled=true "
                f"in settings.yaml to allow action tools."
            )
        if tool_name == "seeql_trigger_investigation" and not self.allow_trigger:
            raise ToolRejected("trigger_investigation is disabled (mcp.allow_trigger=false).")
        if tool_name == "seeql_abort_investigation" and not self.allow_abort:
            raise ToolRejected("abort_investigation is disabled (mcp.allow_abort=false).")

    # -----------------------------------------------------------------
    # Rate limiter (per-tool-name token bucket)
    # -----------------------------------------------------------------

    def check_rate(self, tool_name: str) -> None:
        if self.tools_per_minute <= 0:
            return
        now = time.monotonic()
        with self._lock:
            b = self._buckets.get(tool_name)
            if b is None:
                b = {"tokens": float(self.tools_per_minute), "last": now}
                self._buckets[tool_name] = b
            else:
                elapsed = now - b["last"]
                refill = elapsed * (self.tools_per_minute / 60.0)
                b["tokens"] = min(float(self.tools_per_minute), b["tokens"] + refill)
                b["last"] = now
            if b["tokens"] >= 1.0:
                b["tokens"] -= 1.0
                return
        raise ToolRejected(
            f"rate limit exceeded for {tool_name} "
            f"({self.tools_per_minute}/min). Slow down."
        )

    # -----------------------------------------------------------------
    # Combined gate — called from the tool wrapper
    # -----------------------------------------------------------------

    def authorize(self, tool_name: str, server: str | None) -> None:
        """
        Run all four checks in order. Raises ToolRejected on first failure.
        """
        self.check_rate(tool_name)
        self.check_action(tool_name)
        self.check_server(server)
        self.check_budget(tool_name)

    # -----------------------------------------------------------------
    # Introspection (used by tests + a `seeql_mcp_status` debug tool)
    # -----------------------------------------------------------------

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "live_used": self._live_used,
                "live_cap": self.live_calls_per_session,
                "explain_used": self._explain_used,
                "explain_cap": self.explain_calls_per_session,
                "action_tools_enabled": self.action_tools_enabled,
                "allow_trigger": self.allow_trigger,
                "allow_abort": self.allow_abort,
                "allow_explain_query": self.allow_explain_query,
                "allowed_servers": list(self.allowed_servers),
                "tools_per_minute": self.tools_per_minute,
                "max_response_bytes": self.max_response_bytes,
                "session_age_seconds": int(time.monotonic() - self._session_started_at),
            }


# ---------------------------------------------------------------------------
# ToolRejected — the single shape tools raise when a guard fails
# ---------------------------------------------------------------------------

class ToolRejected(Exception):
    """Raised by MCPSafety when a tool call is refused.

    The MCP tool wrapper catches this and returns the message as a normal
    tool error result, so the client sees it like any other failure.
    """

    pass


# ---------------------------------------------------------------------------
# Wrapper helper — used by every tool registration
# ---------------------------------------------------------------------------

def _default_server() -> str:
    from config.server_registry import get_server_registry
    return get_server_registry().get_default_server_id()


def wrap_tool(
    safety: MCPSafety,
    tool_name: str,
    fn: Callable[..., Any],
    *,
    server_scoped: bool = True,
    returns_list: bool = False,
) -> Callable[..., Any]:
    """
    Wrap a tool callable so every invocation goes through MCPSafety.

    `server_scoped` (the default) is for tools that read one server: an
    explicit `server` kwarg or, when it is None or the tool has none, the
    registry default. That resolved id is checked against the allowlist,
    passed on as `server`, and bound as agent.tools' current server for the
    call, so a tool without a `server` parameter reads the id that was
    checked. Pass `server_scoped=False` for list and id-based tools, which
    check an explicit `server` here and filter or check rows themselves.

    On ToolRejected: returns `{"error": <msg>, "rejected_by": "mcp_safety"}`
    (wrapped in a list when `returns_list`, so list-typed tools still return
    a list) so the MCP client/LLM receives a structured error.
    """
    from functools import wraps

    def _reject(msg: str, by: str):
        err = {"error": msg, "rejected_by": by}
        return [err] if returns_list else err

    @wraps(fn)
    def _wrapped(*args, **kwargs):
        resolved = None
        try:
            safety.check_rate(tool_name)
            safety.check_action(tool_name)
            if server_scoped:
                resolved = safety.resolve_server(kwargs.get("server"))
                if "server" in kwargs:
                    kwargs["server"] = resolved
            elif kwargs.get("server") is not None:
                safety.require_allowed(kwargs["server"])
            safety.check_budget(tool_name)
        except ToolRejected as e:
            logger.info(f"MCP tool {tool_name} rejected: {e}")
            return _reject(str(e), "mcp_safety")

        token = _bind_server(resolved)
        try:
            result = fn(*args, **kwargs)
            # Cache-first tools only consume the live budget when they actually
            # hit production (result source=='live'); a cache/snapshot hit is
            # free, so a read-only session can keep reading cached plans.
            if tool_name not in _CACHE_FIRST_TOOLS or (
                isinstance(result, dict) and result.get("source") == "live"
            ):
                safety.record_call(tool_name)
            return cap_response(result, safety.max_response_bytes)
        except ToolRejected as e:
            logger.info(f"MCP tool {tool_name} rejected: {e}")
            return _reject(str(e), "mcp_safety")
        except Exception as e:
            logger.exception(f"MCP tool {tool_name} raised: {e}")
            # MySQL errors quote statement text and values: mask them as
            # the SQL itself is masked (agent.redact_sql_literals).
            from agent.redact import maybe_redact_error
            return _reject(maybe_redact_error(e), "tool_exception")
        finally:
            _unbind_server(token)

    return _wrapped


def _bind_server(server_id: str | None):
    """Make `server_id` agent.tools' current server for one call (snapshot
    tools without a `server` parameter read it). Returns a reset token."""
    if server_id is None:
        return None
    from agent import tools as agent_tools
    return agent_tools._current_server_id.set(server_id)


def _unbind_server(token) -> None:
    if token is None:
        return
    from agent import tools as agent_tools
    try:
        agent_tools._current_server_id.reset(token)
    except ValueError:
        # Token from another context (shouldn't happen: set and reset run in
        # the same call). Clear rather than leak the id.
        agent_tools.set_current_server(None)


# ---------------------------------------------------------------------------
# Response cap — applied to every tool result by wrap_tool
# ---------------------------------------------------------------------------

_TRUNCATION_NOTE = (
    "Response exceeded mcp.max_response_bytes and was cut to fit. Narrow the "
    "request (shorter window, smaller limit, one server, digest or table) to "
    "see the rest."
)


def _json_size(obj: Any) -> int:
    return len(json.dumps(obj, default=str, indent=2, ensure_ascii=False).encode("utf-8"))


def _shrink(obj: Any, target: int) -> Any:
    """Return `obj` cut down to roughly `target` bytes of indented JSON.

    Strings are cut with a "[truncated]" suffix, lists keep their leading
    items plus a note saying how many were left out, and dicts shrink their
    largest field first, each to its proportional share of the budget, so
    small fields (ids, counts, timestamps) survive and large ones stay
    partly visible.
    """
    size = _json_size(obj)
    if size <= target:
        return obj
    if isinstance(obj, str):
        keep = max(0, len(obj) - (size - target) - 40)
        return obj[:keep] + " …[truncated]"
    if isinstance(obj, list):
        dicts = all(isinstance(i, dict) for i in obj)
        kept: list = []
        used = 4
        for item in obj:
            n = _json_size([item]) - 2
            if used + n > target - 80:
                break
            kept.append(item)
            used += n
        if not kept and obj:
            kept = [_shrink(obj[0], max(0, target - 80))]
        note = f"[{len(obj) - len(kept)} more items not shown]"
        kept.append({"_truncated": note} if dicts else note)
        return kept
    if isinstance(obj, dict):
        out = dict(obj)
        for _ in range(4 * len(out) + 16):
            size = _json_size(out)
            if size <= target or not out:
                break
            key = max(out, key=lambda k: _json_size(out[k]))
            vsize = _json_size(out[key])
            share = max(vsize - (size - target), vsize * target // size)
            new = _shrink(out[key], max(0, share - 16))
            if _json_size(new) >= vsize:
                break  # nothing left to cut in the largest field
            out[key] = new
        return out
    return obj


def cap_response(result: Any, max_bytes: int) -> Any:
    """Cut a tool result to at most about `max_bytes` of JSON.

    A cut result says so explicitly: a dict gets a leading `_truncated`
    field and a list ends with a `{"_truncated": {...}}` item, each carrying
    the original size, the cap, and what to do instead. `max_bytes <= 0`
    disables the cap.
    """
    if not max_bytes or max_bytes <= 0:
        return result
    try:
        size = _json_size(result)
    except Exception:
        return result
    if size <= max_bytes:
        return result

    marker = {
        "original_bytes": size,
        "max_bytes": max_bytes,
        "note": _TRUNCATION_NOTE,
    }
    budget = max_bytes - _json_size({"_truncated": marker}) - 128
    if isinstance(result, dict):
        out = {"_truncated": marker}
        out.update(_shrink(result, budget))
        if _json_size(out) > max_bytes:
            return {"_truncated": marker}
        return out
    if isinstance(result, list):
        kept = _shrink(result, budget)[:-1]
        while kept and _json_size(kept) > budget:
            kept.pop()
        tail = dict(marker, items_shown=len(kept), items_total=len(result))
        return kept + [{"_truncated": tail}]
    if isinstance(result, str):
        return _shrink(result, budget) + "\n\n[" + _TRUNCATION_NOTE + "]"
    return {"_truncated": marker}


# ---------------------------------------------------------------------------
# Config loader — consumed by server.create_server()
# ---------------------------------------------------------------------------

def load_safety_from_config() -> MCPSafety:
    try:
        from config import get_config
        cfg = dict((get_config().get("mcp") or {}))
    except Exception:
        cfg = {}

    budget = cfg.get("budget") or {}
    return MCPSafety(
        allowed_servers=list(cfg.get("allowed_servers") or []),
        live_calls_per_session=int(budget.get("live_calls_per_session", 30) or 30),
        explain_calls_per_session=int(budget.get("explain_calls_per_session", 5) or 5),
        tools_per_minute=int(budget.get("tools_per_minute", 60) or 60),
        action_tools_enabled=bool(cfg.get("action_tools_enabled", False)),
        allow_trigger=bool(cfg.get("allow_trigger", False)),
        allow_abort=bool(cfg.get("allow_abort", False)),
        allow_explain_query=bool(cfg.get("allow_explain_query", False)),
        max_response_bytes=int(
            cfg.get("max_response_bytes", DEFAULT_MAX_RESPONSE_BYTES)
            if cfg.get("max_response_bytes") is not None
            else DEFAULT_MAX_RESPONSE_BYTES
        ),
    )
