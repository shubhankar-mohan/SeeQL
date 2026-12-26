"""Every backend's tool loop, driven through run_llm_analysis.

The default deployment runs Gemini on Vertex AI, and the OpenAI loop serves
every OpenAI-compatible endpoint, yet run_llm_analysis(system_prompt=) was
only ever tested end to end on the Claude path. These tests go through the
real run_llm_analysis -> _detect_backend -> backend loop -> execute_tool ->
SQLite path and mock only the provider client at the SDK boundary. The fake
clients answer with the SDKs' own response types, so a shape the real SDK
would not produce fails here.

Covered per backend: the system prompt that reaches the model (the per-server
default and an explicit one), a tool call and its result making the round
trip, the 16 KB per-result cap, and the per-run budget on cumulative tool
output (agent.tool_result_budget_chars).
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import config as config_module
from agent import llm_agent
from agent.prompts import WEBHOOK_SYSTEM_PROMPT
from storage.connection import reset_connections

SCHEMA_SQL_PATH = Path(__file__).parent.parent / "storage" / "schema.sql"

FINAL_TEXT = (
    "### Severity: warning\n### Findings\n- slow scans on orders\n"
    "### Recommendations\n- add an index\n### Confidence: 0.7 likely\n"
)

PER_RESULT_CAP = 16384


def _iso(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).replace(
        tzinfo=None
    ).isoformat()


def _long_sql(i: int) -> str:
    """A slow-log statement that stays long after literal redaction: it is
    almost all identifiers, which redaction leaves alone."""
    cols = ", ".join(f"orders.column_{k:03d}" for k in range(60))
    return f"SELECT {cols} FROM orders WHERE orders.id = {i}"


@pytest.fixture
def llm_db(tmp_path, monkeypatch):
    db_path = tmp_path / "llm.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA_SQL_PATH.read_text())
    conn.execute(
        "INSERT INTO global_variable_snapshots (snapshot_time, server_id, variable_name, "
        "variable_value) VALUES (?, 'default', 'version', '8.0.99-test')",
        (_iso(1),),
    )
    conn.execute(
        "INSERT INTO agent_analyses (analyzed_at, server_id, analysis_type, severity, "
        "findings, recommendations) VALUES (?, 'default', 'routine', 'info', ?, ?)",
        (_iso(30), json.dumps("orders scan"), json.dumps("watch it")),
    )
    conn.executemany(
        "INSERT INTO slow_query_log (snapshot_time, server_id, user, host, query_time_sec, "
        "lock_time_sec, rows_sent, rows_examined, sql_text) "
        "VALUES (?, 'default', 'app', '10.0.0.1', ?, 0, 1, 1000, ?)",
        [(_iso(10 + i), 5.0 - i * 0.01, _long_sql(i)) for i in range(60)],
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/nonexistent/fake.json")
    config_module._config = {
        "monitoring_db": {"path": str(db_path), "wal_mode": False, "busy_timeout_ms": 5000},
        "agent": {"max_tool_rounds": 10, "max_tokens": 1000},
        "gcp": {"project_id": "test-project"},
    }
    reset_connections()
    yield db_path
    reset_connections()


def _use_backend(**agent_cfg):
    config_module._config["agent"].update(agent_cfg)


# ---------------------------------------------------------------------------
# Fake provider clients (boundary mocks returning real SDK types)
# ---------------------------------------------------------------------------

class _Script:
    """Decides each response from the request: `tool_calls(request, n)` returns
    the tool calls to make on request n (0-based), or None to answer with
    FINAL_TEXT. A request without tools always gets FINAL_TEXT."""

    def __init__(self, tool_calls=None):
        self.requests = []
        self._tool_calls = tool_calls or (lambda request, n: None)

    def next_calls(self, request, tools_offered: bool):
        n = len(self.requests)
        self.requests.append(request)
        return self._tool_calls(request, n) if tools_offered else None


@pytest.fixture
def fake_gemini(monkeypatch):
    from google import genai
    from google.genai import types

    script = _Script()

    class _Models:
        def generate_content(self, **kw):
            calls = script.next_calls(kw, bool(kw["config"].tools))
            if calls:
                parts = [
                    types.Part(function_call=types.FunctionCall(id=cid, name=name, args=args))
                    for cid, name, args in calls
                ]
            else:
                parts = [types.Part(text=FINAL_TEXT)]
            return types.GenerateContentResponse(candidates=[types.Candidate(
                content=types.Content(role="model", parts=parts),
                finish_reason=types.FinishReason.STOP,
            )])

    class _Client:
        def __init__(self, **kwargs):
            self.models = _Models()

    monkeypatch.setattr(genai, "Client", _Client)
    _use_backend(provider="gemini", model="gemini-2.5-flash")
    return script


@pytest.fixture
def fake_openai(monkeypatch):
    import openai
    from openai.types.chat import ChatCompletion

    script = _Script()

    class _Completions:
        def create(self, **kw):
            calls = script.next_calls(kw, "tools" in kw)
            if calls:
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": cid, "type": "function",
                     "function": {"name": name, "arguments": json.dumps(args)}}
                    for cid, name, args in calls
                ]}
                finish = "tool_calls"
            else:
                message = {"role": "assistant", "content": FINAL_TEXT}
                finish = "stop"
            return ChatCompletion.model_validate({
                "id": f"cmpl-{len(script.requests)}", "object": "chat.completion",
                "created": 0, "model": kw["model"],
                "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            })

    class _Client:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=_Completions())

    monkeypatch.setattr(openai, "OpenAI", _Client)
    _use_backend(provider="openai", model="gpt-4o", openai_api_key="sk-test")
    return script


@pytest.fixture
def fake_anthropic(monkeypatch):
    import anthropic

    script = _Script()

    class _Messages:
        def create(self, **kw):
            tools_offered = kw.get("tool_choice") != {"type": "none"}
            calls = script.next_calls(kw, tools_offered)
            if calls:
                content = [{"type": "tool_use", "id": cid, "name": name, "input": args}
                           for cid, name, args in calls]
                stop = "tool_use"
            else:
                content = [{"type": "text", "text": FINAL_TEXT}]
                stop = "end_turn"
            return anthropic.types.Message.model_validate({
                "id": f"msg-{len(script.requests)}", "type": "message",
                "role": "assistant", "model": kw["model"], "stop_reason": stop,
                "stop_sequence": None, "content": content,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            })

    class _Client:
        def __init__(self, *args, **kwargs):
            self.messages = _Messages()

    monkeypatch.setattr(anthropic, "Anthropic", _Client)
    _use_backend(provider="anthropic", model="claude-test", anthropic_api_key="sk-test")
    return script


# ---------------------------------------------------------------------------
# Per-backend views of a recorded request
# ---------------------------------------------------------------------------

def _gemini_system(request):
    return request["config"].system_instruction


def _openai_system(request):
    first = request["messages"][0]
    assert first["role"] == "system"
    return first["content"]


def _claude_system(request):
    system = request["system"]
    if isinstance(system, str):
        return system
    return "".join(block["text"] for block in system)


def _gemini_tool_results(request):
    """[(call_id, result)] for every function response sent so far."""
    out = []
    for content in request["contents"]:
        for part in content.parts or []:
            if part.function_response is not None:
                out.append((part.function_response.id, part.function_response.response["result"]))
    return out


def _openai_tool_results(request):
    return [(m["tool_call_id"], m["content"]) for m in request["messages"]
            if isinstance(m, dict) and m.get("role") == "tool"]


def _claude_tool_results(request):
    out = []
    for m in request["messages"]:
        if m["role"] == "user" and isinstance(m["content"], list):
            for block in m["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    out.append((block["tool_use_id"], block["content"]))
    return out


def _result_size(result) -> int:
    """Characters of tool output the model receives for one result."""
    return len(result if isinstance(result, str) else json.dumps(result))


BACKENDS = {
    "gemini": ("fake_gemini", _gemini_system, _gemini_tool_results),
    "openai": ("fake_openai", _openai_system, _openai_tool_results),
    "anthropic": ("fake_anthropic", _claude_system, _claude_tool_results),
}


@pytest.fixture(params=sorted(BACKENDS))
def backend(request, llm_db):
    fixture_name, system_of, tool_results_of = BACKENDS[request.param]
    script = request.getfixturevalue(fixture_name)
    return SimpleNamespace(
        name=request.param, script=script,
        system_of=system_of, tool_results_of=tool_results_of,
    )


# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

def test_default_system_prompt_is_the_per_server_prompt(backend):
    result = llm_agent.run_llm_analysis("look at orders", analysis_type="replay",
                                        server_id="default")

    expected = llm_agent.build_system_prompt("default")
    assert "8.0.99-test" in expected
    assert backend.system_of(backend.script.requests[0]) == expected
    assert result["analysis_id"] is not None
    assert result["severity"] == "warning"


def test_explicit_system_prompt_reaches_every_request(backend):
    backend.script._tool_calls = lambda request, n: (
        [("call-1", "get_recent_analyses", {"hours": 24, "limit": 3})] if n == 0 else None
    )

    llm_agent.run_llm_analysis("investigate", analysis_type="investigation",
                               server_id="default", system_prompt=WEBHOOK_SYSTEM_PROMPT)

    assert len(backend.script.requests) == 2
    for request in backend.script.requests:
        assert backend.system_of(request) == WEBHOOK_SYSTEM_PROMPT


# ---------------------------------------------------------------------------
# Tool calls round-trip
# ---------------------------------------------------------------------------

def test_tool_call_and_result_round_trip(backend):
    backend.script._tool_calls = lambda request, n: (
        [("call-1", "get_recent_analyses", {"hours": 24, "limit": 3})] if n == 0 else None
    )

    result = llm_agent.run_llm_analysis("look", analysis_type="replay", server_id="default")

    assert result["tool_calls"] == 1
    assert result["text"] == FINAL_TEXT
    sent = backend.tool_results_of(backend.script.requests[1])
    assert len(sent) == 1
    call_id, payload = sent[0]
    assert call_id == "call-1"
    data = payload if isinstance(payload, dict) else json.loads(payload)
    assert data["count"] == 1
    assert data["analyses"][0]["findings"] == "orders scan"


def test_each_tool_result_is_capped_at_16kb(backend):
    backend.script._tool_calls = lambda request, n: (
        [("call-1", "search_slow_log", {"keyword": "orders", "limit": 50, "hours": 24})]
        if n == 0 else None
    )

    llm_agent.run_llm_analysis("look", analysis_type="replay", server_id="default")

    (call_id, payload), = backend.tool_results_of(backend.script.requests[1])
    assert isinstance(payload, str)  # cut mid-JSON, so passed on as text
    assert PER_RESULT_CAP < len(payload) <= PER_RESULT_CAP + 100
    assert "truncated" in payload[PER_RESULT_CAP:]


# ---------------------------------------------------------------------------
# Per-run budget on cumulative tool output
# ---------------------------------------------------------------------------

def _always_search(request, n):
    return [(f"call-{n}", "search_slow_log", {"keyword": "orders", "limit": 50, "hours": 24})]


def test_tool_result_budget_ends_the_loop(backend):
    """A model that keeps asking for 16 KB results used to grow every request
    until max_tool_rounds. With a budget, the result that crosses it is cut
    to what is left, and the loop goes straight to a final answer with tools
    disabled."""
    _use_backend(tool_result_budget_chars=20_000)
    backend.script._tool_calls = _always_search

    result = llm_agent.run_llm_analysis("look", analysis_type="replay", server_id="default")

    # Two tool rounds, then one final request with tools disabled.
    assert len(backend.script.requests) == 3
    assert result["tool_calls"] == 2
    assert result["text"] == FINAL_TEXT
    sent = backend.tool_results_of(backend.script.requests[-1])
    assert len(sent) == 2
    total = sum(_result_size(payload) for _, payload in sent)
    assert total <= 20_000 + 200
    last = sent[-1][1]
    assert "budget" in (last if isinstance(last, str) else json.dumps(last))


def test_without_a_budget_the_same_model_runs_to_max_rounds(backend):
    """Control for the test above: the default budget is large enough that a
    few full-size results pass untouched."""
    _use_backend(max_tool_rounds=3)
    backend.script._tool_calls = _always_search

    result = llm_agent.run_llm_analysis("look", analysis_type="replay", server_id="default")

    assert len(backend.script.requests) == 4  # 3 tool rounds + finalize
    assert result["tool_calls"] == 3
    sent = backend.tool_results_of(backend.script.requests[-1])
    assert all("budget" not in (p if isinstance(p, str) else json.dumps(p)) for _, p in sent)


def test_calls_after_the_budget_is_spent_are_not_executed(backend, monkeypatch):
    """Parallel calls in the round that spends the budget get the short
    'budget exhausted' result instead of running."""
    _use_backend(tool_result_budget_chars=20_000)
    backend.script._tool_calls = lambda request, n: [
        (f"call-{n}-{k}", "search_slow_log", {"keyword": "orders", "limit": 50, "hours": 24})
        for k in range(3)
    ]
    executed = []
    real_execute = llm_agent.execute_tool

    def _counting(name, args):
        executed.append(name)
        return real_execute(name, args)

    monkeypatch.setattr(llm_agent, "execute_tool", _counting)

    result = llm_agent.run_llm_analysis("look", analysis_type="replay", server_id="default")

    assert len(executed) == 2          # the third call never ran
    assert result["tool_calls"] == 3
    assert len(backend.script.requests) == 2  # one tool round, then finalize
    sent = backend.tool_results_of(backend.script.requests[-1])
    third = sent[2][1]
    third = third if isinstance(third, dict) else json.loads(third)
    assert third["budget_exhausted"] is True
    assert "conclude" in third["error"]


@pytest.mark.parametrize("value", [None, 0, -5, "lots"])
def test_bad_budget_setting_falls_back_to_the_default(llm_db, value):
    _use_backend(tool_result_budget_chars=value)
    assert llm_agent._tool_result_budget_chars() == llm_agent.DEFAULT_TOOL_RESULT_BUDGET_CHARS


def test_budget_setting_is_read_from_config(llm_db):
    _use_backend(tool_result_budget_chars=5000)
    assert llm_agent._tool_result_budget_chars() == 5000
    assert llm_agent._tool_result_budget_chars(1234) == 1234
