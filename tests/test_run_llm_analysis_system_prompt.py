"""run_llm_analysis(system_prompt=...) is part of the public signature.

Replay (agent/replay.py) and the webhook investigator (alerting/investigator.py)
both pass `system_prompt=`. A merge once dropped the parameter, so every call
raised TypeError; both callers catch broad exceptions, so replay silently fell
back to timeline-only and Phase 2 never reached the LLM. The tests that patched
run_llm_analysis with a plain MagicMock accepted any kwargs and missed it.

These tests go through the real function and mock only the LLM client (the
`anthropic` package), so a signature break fails here.
"""

import inspect
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import config as config_module
from agent import llm_agent
from agent.prompts import REPLAY_SYSTEM_PROMPT, WEBHOOK_SYSTEM_PROMPT
from storage.connection import reset_connections

SCHEMA_SQL_PATH = Path(__file__).parent.parent / "storage" / "schema.sql"

FAKE_RESPONSE = (
    "### Severity: warning\n### Findings\n- lock cascade on orders\n"
    "### Recommendations\n- add an index\n### Confidence: 0.7 likely\n"
)


@pytest.fixture
def llm_db(tmp_path):
    db_path = tmp_path / "llm.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA_SQL_PATH.read_text())
    conn.commit()
    conn.close()
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "agent": {"provider": "anthropic", "model": "claude-test", "anthropic_api_key": "sk-test"},
        "gcp": {},
    }
    reset_connections()
    yield db_path
    reset_connections()


@pytest.fixture
def fake_anthropic(monkeypatch):
    """Replace the `anthropic` package with a client that records each request."""
    calls = []

    class _Messages:
        def create(self, **kw):
            calls.append(kw)
            return SimpleNamespace(
                stop_reason="end_turn",
                content=[SimpleNamespace(type="text", text=FAKE_RESPONSE)],
            )

    class _Client:
        def __init__(self, *args, **kwargs):
            self.messages = _Messages()

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=_Client))
    return calls


def _system_text(request) -> str:
    """The system prompt of a recorded Claude request (sent as text blocks
    carrying a cache marker)."""
    return "".join(block["text"] for block in request["system"])


def _first_user_text(request) -> str:
    content = request["messages"][0]["content"]
    if isinstance(content, str):
        return content
    return "".join(block["text"] for block in content)


def _iso(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def test_signature_accepts_system_prompt():
    params = inspect.signature(llm_agent.run_llm_analysis).parameters
    assert "system_prompt" in params
    assert params["system_prompt"].default is None


def test_custom_system_prompt_reaches_the_backend(llm_db, fake_anthropic):
    result = llm_agent.run_llm_analysis(
        "investigate", analysis_type="investigation", server_id="default",
        system_prompt=WEBHOOK_SYSTEM_PROMPT,
    )
    assert result["analysis_id"] is not None
    assert _system_text(fake_anthropic[0]) == WEBHOOK_SYSTEM_PROMPT


def test_default_system_prompt_is_the_per_server_prompt(llm_db, fake_anthropic):
    llm_agent.run_llm_analysis("routine", analysis_type="replay", server_id="default")
    assert _system_text(fake_anthropic[0]) == llm_agent.build_system_prompt("default")


def test_replay_runs_the_llm_with_the_replay_system_prompt(llm_db, fake_anthropic):
    from agent.replay import run_replay

    conn = sqlite3.connect(str(llm_db))
    conn.execute(
        "INSERT INTO anomaly_events (detected_at, server_id, metric_name, current_value, "
        "baseline_mean, baseline_stddev, z_score, direction, severity) "
        "VALUES (?, 'default', 'threads_running', 40, 10, 2, 15, 'high', 'critical')",
        (_iso(5),),
    )
    conn.commit()
    conn.close()

    result = run_replay(from_ts=_iso(10), to_ts=_iso(1), server_id="default")

    assert len(fake_anthropic) == 1
    assert _system_text(fake_anthropic[0]) == REPLAY_SYSTEM_PROMPT
    assert result.analysis_md == FAKE_RESPONSE
    assert result.analysis_id is not None
    assert "threads_running" in _first_user_text(fake_anthropic[0])


def test_replay_prompt_is_bounded_for_a_busy_window(llm_db, fake_anthropic):
    """Once replay reaches the LLM again, the timeline is the prompt. A busy
    day (thousands of anomalies, deadlocks, DDL rows) must not turn into an
    unbounded prompt: each category is sampled, with the full counts kept."""
    from agent.replay import run_replay

    start = datetime.now(timezone.utc) - timedelta(hours=23)

    def ts(i, n):
        return (start + timedelta(seconds=i * (22 * 3600) // n)).isoformat()

    conn = sqlite3.connect(str(llm_db))
    conn.executemany(
        "INSERT INTO anomaly_events (detected_at, server_id, metric_name, current_value, "
        "baseline_mean, baseline_stddev, z_score, direction, severity) "
        "VALUES (?, 'default', ?, 40, 10, 2, 15, 'high', 'critical')",
        [(ts(i, 3000), "threads_running" if i % 3 else "lock_frequency") for i in range(3000)],
    )
    conn.executemany(
        "INSERT INTO innodb_status_snapshots (snapshot_time, server_id, section_name) "
        "VALUES (?, 'default', 'LATEST DETECTED DEADLOCK')",
        [(ts(i, 400),) for i in range(400)],
    )
    conn.executemany(
        "INSERT INTO ddl_changes (detected_at, server_id, table_schema, table_name, change_type) "
        "VALUES (?, 'default', 'shop', ?, 'index')",
        [(ts(i, 300), f"t_{i}") for i in range(300)],
    )
    conn.executemany(
        "INSERT INTO lock_wait_snapshots (snapshot_time, server_id, waiting_pid, blocking_pid, "
        "wait_seconds, waiting_query, blocking_query) VALUES (?, 'default', 1, 2, 5, "
        "'UPDATE orders SET status = 1 WHERE id = 2', 'UPDATE orders SET x = 1')",
        [(ts(i, 2000),) for i in range(2000)],
    )
    conn.executemany(
        "INSERT INTO global_status_snapshots (snapshot_time, server_id, variable_name, raw_value) "
        "VALUES (?, 'default', 'Threads_running', 7)",
        [(ts(i, 5000),) for i in range(5000)],
    )
    conn.commit()
    conn.close()

    result = run_replay(
        from_ts=start.isoformat(),
        to_ts=(start + timedelta(hours=23)).isoformat(),
        server_id="default",
    )

    # Full counts survive sampling.
    assert result.events_by_category["anomalies"] == 3000
    assert result.events_by_category["deadlocks"] == 400
    assert result.events_by_category["ddl_changes"] == 300
    # The timeline says what it left out.
    shown = re.search(r"showing (\d+) of 3000 anomalies", result.timeline_md)
    assert shown and 0 < int(shown.group(1)) <= 100
    assert result.timeline_md.count("**ANOMALY**") == int(shown.group(1))
    assert "threads_running: 2000" in result.timeline_md
    assert "of 400 deadlocks" in result.timeline_md
    # And the prompt the LLM receives stays bounded.
    prompt = _first_user_text(fake_anthropic[0])
    assert len(prompt) < 40_000, len(prompt)
