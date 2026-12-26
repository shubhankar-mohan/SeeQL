"""MCP tool output is bounded.

At 6 months of history a single tool call returned megabytes: a 6-month
seeql_replay_window was 19 MB, seeql_get_recent_ddl_changes at its maximum
850 KB (full old/new CREATE TABLE per row), and
seeql_find_missing_index_candidates with 5,000 suspect digests 6 MB. Over
stdio that drove client and server past 1.6 GB.

Every tool response now goes through a byte cap in wrap_tool with an explicit
truncation marker, the replay window is capped, and list outputs carry index
names instead of full DDL text.
"""

import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import config as config_module
from mcp_server.safety import MCPSafety, wrap_tool
from storage.connection import reset_connections


def _iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).isoformat()


def _size(obj) -> int:
    return len(json.dumps(obj, default=str, indent=2, ensure_ascii=False).encode("utf-8"))


@contextmanager
def _config_for(db_path, mcp_cfg=None):
    prev = config_module._config
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "mcp": mcp_cfg or {},
        "agent": {},
        "gcp": {},
    }
    reset_connections()
    try:
        yield
    finally:
        config_module._config = prev
        reset_connections()


def _call(mcp, tool_name, arguments=None):
    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(mcp.call_tool(tool_name, arguments or {}))
        content, structured = result if isinstance(result, tuple) else (result, None)
        if structured is not None:
            return structured.get("result", structured) if isinstance(structured, dict) else structured
        for block in content or []:
            text = getattr(block, "text", None)
            if text:
                try:
                    return json.loads(text)
                except Exception:
                    return text
        return None
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# wrap_tool byte cap
# ---------------------------------------------------------------------------

class TestWrapToolByteCap:
    def test_small_response_untouched(self):
        s = MCPSafety(max_response_bytes=4096)
        out = wrap_tool(s, "seeql_list_servers", lambda: {"a": 1, "b": "x"})()
        assert out == {"a": 1, "b": "x"}

    def test_large_dict_is_cut_with_a_marker(self):
        s = MCPSafety(max_response_bytes=4096)
        big = {"server_id": "prod", "markdown": "x" * 200_000, "rows": list(range(5000))}
        out = wrap_tool(s, "seeql_get_state_report", lambda: big)()
        assert _size(out) <= 4096
        marker = out["_truncated"]
        assert marker["original_bytes"] > 200_000
        assert marker["max_bytes"] == 4096
        assert "narrow" in marker["note"].lower()
        # Small fields survive; the large ones are cut, not dropped.
        assert out["server_id"] == "prod"
        assert out["markdown"].startswith("xxx")
        assert "truncated" in out["markdown"]

    def test_large_list_keeps_leading_items_and_ends_with_marker(self):
        s = MCPSafety(max_response_bytes=4096)
        rows = [{"id": i, "text": "y" * 100} for i in range(1000)]
        out = wrap_tool(s, "seeql_list_incidents", lambda: rows)()
        assert isinstance(out, list)
        assert _size(out) <= 4096
        assert out[0] == rows[0]
        marker = out[-1]["_truncated"]
        assert marker["items_total"] == 1000
        assert marker["items_shown"] == len(out) - 1
        assert 0 < marker["items_shown"] < 1000

    def test_zero_disables_the_cap(self):
        s = MCPSafety(max_response_bytes=0)
        big = {"markdown": "x" * 100_000}
        assert wrap_tool(s, "seeql_get_state_report", lambda: big)() == big

    def test_cap_loaded_from_config(self, mon_db):
        _, db_path = mon_db
        with _config_for(db_path, {"max_response_bytes": 12345}):
            from mcp_server.safety import load_safety_from_config
            assert load_safety_from_config().max_response_bytes == 12345
        with _config_for(db_path, {}):
            from mcp_server.safety import load_safety_from_config
            assert load_safety_from_config().max_response_bytes == 64 * 1024

    def test_cap_applies_through_the_mcp_server(self, mon_db):
        """End to end: a real tool over FastMCP, with many DDL rows."""
        conn, db_path = mon_db
        now = datetime.now(timezone.utc)
        conn.executemany(
            "INSERT INTO ddl_changes (detected_at, server_id, table_schema, table_name, "
            "change_type) VALUES (?, 'prod', 'shop', ?, 'index')",
            [(_iso(now - timedelta(minutes=i)), f"table_{i}") for i in range(300)],
        )
        conn.commit()
        with _config_for(db_path, {"max_response_bytes": 8192, "budget": {"tools_per_minute": 100}}):
            from mcp_server.server import create_server
            mcp = create_server()
            res = _call(mcp, "seeql_get_recent_ddl_changes",
                        {"hours": 24, "server": "prod", "limit": 300})
            assert isinstance(res, list)
            assert res[-1]["_truncated"]["items_total"] == 300
            assert _size(res) <= 8192


# ---------------------------------------------------------------------------
# Replay window
# ---------------------------------------------------------------------------

class TestReplayWindowCap:
    def test_window_longer_than_24h_is_rejected(self, mon_db, monkeypatch):
        _, db_path = mon_db
        called = []
        import agent.replay as replay_mod
        monkeypatch.setattr(replay_mod, "run_replay", lambda **kw: called.append(kw))
        with _config_for(db_path):
            from mcp_server.server import create_server
            res = _call(create_server(), "seeql_replay_window", {
                "from_ts": "2026-06-01T00:00:00", "to_ts": "2026-12-31T00:00:00",
                "server": "prod",
            })
        assert "24" in res["error"]
        assert called == []

    def test_inverted_or_unparseable_window_is_rejected(self, mon_db):
        _, db_path = mon_db
        with _config_for(db_path):
            from mcp_server.server import create_server
            mcp = create_server()
            res = _call(mcp, "seeql_replay_window", {
                "from_ts": "2026-06-02T00:00:00", "to_ts": "2026-06-01T00:00:00",
                "server": "prod",
            })
            assert "error" in res
            res = _call(mcp, "seeql_replay_window", {
                "from_ts": "yesterday", "to_ts": "2026-06-01T00:00:00", "server": "prod",
            })
            assert "error" in res

    def test_window_within_24h_replays_once(self, mon_db):
        _, db_path = mon_db
        with _config_for(db_path):
            from mcp_server.server import create_server
            res = _call(create_server(), "seeql_replay_window", {
                "from_ts": "2026-06-01T00:00:00Z", "to_ts": "2026-06-01T23:00:00+00:00",
                "server": "prod",
            })
        assert "error" not in res
        assert res["server_id"] == "prod"
        assert "No events recorded" in res["timeline_md"]
        # The timeline is not sent twice (a pre-rendered markdown copy doubled
        # every replay response); the replay.md resource renders it instead.
        assert "markdown" not in res


# ---------------------------------------------------------------------------
# DDL text out of list outputs
# ---------------------------------------------------------------------------

OLD_DDL = (
    "CREATE TABLE `members` (\n  `id` bigint NOT NULL,\n  `phone` varchar(20),\n"
    "  `email` varchar(100),\n  PRIMARY KEY (`id`),\n  KEY `idx_phone` (`phone`)\n)"
)
NEW_DDL = (
    "CREATE TABLE `members` (\n  `id` bigint NOT NULL,\n  `phone` varchar(20),\n"
    "  `email` varchar(100),\n  PRIMARY KEY (`id`),\n  UNIQUE KEY `uk_email` (`email`)\n)"
)


class TestDdlListsCarryIndexNamesNotDdl:
    def test_recent_ddl_changes(self, mon_db):
        conn, db_path = mon_db
        conn.execute(
            "INSERT INTO ddl_changes (detected_at, server_id, table_schema, table_name, "
            "change_type, old_ddl, new_ddl) VALUES (?, 'prod', 'shop', 'members', 'index', ?, ?)",
            (_iso(), OLD_DDL, NEW_DDL),
        )
        conn.commit()
        with _config_for(db_path):
            from mcp_server.server import create_server
            res = _call(create_server(), "seeql_get_recent_ddl_changes",
                        {"hours": 24, "server": "prod"})
        assert len(res) == 1
        row = res[0]
        assert "old_ddl" not in row and "new_ddl" not in row
        assert row["indexes_added"] == ["uk_email"]
        assert row["indexes_dropped"] == ["idx_phone"]

    def test_missing_index_candidates_dedupes_caps_and_drops_ddl(self, mon_db):
        conn, db_path = mon_db
        now = datetime.now(timezone.utc)
        conn.execute(
            "INSERT INTO query_digest_snapshots (snapshot_time, server_id, digest, digest_text, "
            "schema_name, exec_count, total_time_sec, avg_time_sec, rows_examined, rows_sent, "
            "full_scans, no_index_used) VALUES (?, 'prod', 'abc123', "
            "'SELECT * FROM `members` WHERE `phone` = ?', 'shop', 10, 5, 0.5, 1000000, 1, 10, 10)",
            (_iso(now - timedelta(minutes=5)),),
        )
        conn.execute(
            "INSERT INTO ddl_changes (detected_at, server_id, table_schema, table_name, "
            "change_type, old_ddl, new_ddl) VALUES (?, 'prod', 'shop', 'members', 'index', ?, ?)",
            (_iso(now - timedelta(minutes=30)), OLD_DDL, NEW_DDL),
        )
        conn.commit()
        suspects = ["abc123"] * 50 + [f"{i:032x}" for i in range(5000)]
        with _config_for(db_path):
            from mcp_server.server import create_server
            res = _call(create_server(), "seeql_find_missing_index_candidates",
                        {"server": "prod", "suspect_digests": suspects})
        assert res["suspect_digests"][0] == "abc123"
        assert len(res["suspect_digests"]) <= 20
        assert res["suspect_digests_dropped"] == 5001 - len(res["suspect_digests"])
        ev = res["evidence"][0]
        assert ev["digest"] == "abc123"
        assert ev["dropped_index_hint"] == "idx_phone"
        ddl = ev["recent_ddl"][0]
        assert "old_ddl" not in ddl and "new_ddl" not in ddl
        assert ddl["indexes_dropped"] == ["idx_phone"]
        assert "CREATE TABLE" not in json.dumps(res)
