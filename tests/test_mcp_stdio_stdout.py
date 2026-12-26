"""In stdio mode stdout is the JSON-RPC channel, so logs must go elsewhere.

main.py's console log handler wrote to stdout for every command, including
`seeql mcp`, and a short session put dozens of log lines into the protocol
stream; clients fail to parse them ("Failed to parse JSONRPC message").

Spawns `main.py mcp` with the current interpreter, speaks raw JSON-RPC over
its stdin/stdout, and checks that every stdout line is a JSON-RPC message
and that the logs went to stderr.
"""

import json
import pathlib
import queue
import sqlite3
import subprocess
import sys
import threading

import pytest

pytest.importorskip("mcp")

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _prepare(tmp_path: pathlib.Path) -> dict:
    db_path = tmp_path / "mcp_stdout.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript((REPO_ROOT / "storage" / "schema.sql").read_text())
    conn.commit()
    conn.close()
    cfg = tmp_path / "seeql.yml"
    cfg.write_text(
        "monitoring_db:\n"
        f"  path: \"{db_path}\"\n"
        "  wal_mode: false\n"
        "logging:\n"
        "  level: INFO\n"
        f"  file: \"{tmp_path / 'seeql.log'}\"\n"
    )
    env = {
        k: v for k, v in __import__("os").environ.items()
        if not k.startswith("SEEQL_") and k not in (
            "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
        )
    }
    env["SEEQL_CONFIG"] = str(cfg)
    env["SEEQL_LOG_LEVEL"] = "INFO"
    return env


def test_stdio_stdout_carries_only_jsonrpc(tmp_path):
    env = _prepare(tmp_path)
    stderr_path = tmp_path / "stderr.txt"
    with open(stderr_path, "w") as stderr:
        proc = subprocess.Popen(
            [sys.executable, str(REPO_ROOT / "main.py"), "mcp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
            text=True, env=env, cwd=str(tmp_path),
        )
        lines: queue.Queue = queue.Queue()

        def _reader():
            for line in proc.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=_reader, daemon=True).start()
        seen: list[str] = []

        def _send(msg):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def _await(msg_id):
            while True:
                line = lines.get(timeout=60)
                assert line is not None, f"server exited early; stdout so far: {seen}"
                seen.append(line)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == msg_id:
                    return msg

        try:
            _send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"}}})
            assert "result" in _await(1)
            _send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            # A tool that logs while it runs (replay without an LLM backend).
            _send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "seeql_replay_window",
                "arguments": {"from_ts": "2026-06-01T00:00:00", "to_ts": "2026-06-01T01:00:00",
                              "server": "e2e"}}})
            assert "result" in _await(2)
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        while True:
            try:
                line = lines.get(timeout=5)
            except queue.Empty:
                break
            if line is None:
                break
            seen.append(line)

    bad = []
    for line in seen:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            bad.append(line)
            continue
        if not (isinstance(msg, dict) and msg.get("jsonrpc") == "2.0"):
            bad.append(line)
    assert bad == [], f"non-JSON-RPC lines on stdout: {bad[:5]}"
    assert "Starting SeeQL MCP server (stdio)" in stderr_path.read_text()
