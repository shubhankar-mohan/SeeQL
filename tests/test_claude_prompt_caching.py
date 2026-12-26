"""Prompt-cache breakpoints on Claude requests (Anthropic API and Vertex).

Every tool round re-sends the tool definitions, the system prompt and the
whole conversation so far. Without cache_control markers each of those
requests was billed at the full input price. The Claude loop now marks the
last tool definition, the system prompt and the newest message, so a later
round reads the earlier prefix from the cache.

The markers are plain `cache_control` keys on request dicts, which every
supported `anthropic` SDK version passes through unchanged. Only the
provider client is mocked; it records a deep copy of each request because
the loop keeps appending to the same messages list.
"""

import copy

import anthropic
import pytest

from agent import llm_agent
from agent.tools import TOOL_DEFINITIONS

EPHEMERAL = {"type": "ephemeral"}


def _message(content, stop_reason):
    return anthropic.types.Message.model_validate({
        "id": "msg", "type": "message", "role": "assistant", "model": "claude-x",
        "stop_reason": stop_reason, "stop_sequence": None, "content": content,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    })


def _tool_round(n):
    return _message(
        [{"type": "tool_use", "id": f"t{n}", "name": "get_lock_graph", "input": {}}],
        "tool_use",
    )


FINAL = _message([{"type": "text", "text": "### Severity: info\n### Findings\nok"}], "end_turn")


class _RecordingClient:
    def __init__(self, responses):
        self.requests = []
        self._responses = list(responses)
        self.messages = self

    def create(self, **kw):
        self.requests.append(copy.deepcopy(kw))
        return self._responses.pop(0)


def _breakpoints(request) -> list[str]:
    """Where cache_control markers sit: 'tool:<name>', 'system', 'message:<i>'."""
    found = [f"tool:{t['name']}" for t in request["tools"] if "cache_control" in t]
    system = request["system"]
    if isinstance(system, list):
        found += ["system" for block in system if "cache_control" in block]
    for i, m in enumerate(request["messages"]):
        if isinstance(m["content"], list):
            found += [f"message:{i}" for b in m["content"]
                      if isinstance(b, dict) and "cache_control" in b]
    return found


@pytest.fixture
def no_tools(monkeypatch):
    monkeypatch.setattr(llm_agent, "execute_tool", lambda name, args: '{"lock_waits": []}')


def _run(client, **kw):
    return llm_agent._run_claude_loop(
        client, "claude-x", max_tokens=100, user_msg="state report", **kw,
    )


def test_system_prompt_is_a_cached_text_block(no_tools):
    client = _RecordingClient([FINAL])
    _run(client, max_rounds=3, system_prompt="PER-SERVER PROMPT")

    assert client.requests[0]["system"] == [
        {"type": "text", "text": "PER-SERVER PROMPT", "cache_control": EPHEMERAL},
    ]


def test_last_tool_definition_carries_the_marker(no_tools):
    client = _RecordingClient([FINAL])
    _run(client, max_rounds=3)

    tools = client.requests[0]["tools"]
    assert [t["name"] for t in tools] == [t["name"] for t in TOOL_DEFINITIONS]
    assert tools[-1]["cache_control"] == EPHEMERAL
    assert all("cache_control" not in t for t in tools[:-1])
    # The shared definitions (also converted for Gemini/OpenAI and listed by
    # MCP) are not modified.
    assert all("cache_control" not in t for t in TOOL_DEFINITIONS)


def test_only_the_newest_message_carries_the_conversation_marker(no_tools):
    """One moving breakpoint on the newest message caches the conversation
    so far; the next round's request finds it within the lookback window.
    Markers must not pile up on older messages: the API allows four."""
    client = _RecordingClient([_tool_round(1), _tool_round(2), FINAL])
    _run(client, max_rounds=5)

    assert len(client.requests) == 3
    for request in client.requests:
        last = len(request["messages"]) - 1
        assert _breakpoints(request) == [
            f"tool:{TOOL_DEFINITIONS[-1]['name']}", "system", f"message:{last}",
        ]
    first_user = client.requests[0]["messages"][0]["content"]
    assert first_user == [{"type": "text", "text": "state report", "cache_control": EPHEMERAL}]
    # In later requests the same first message is sent unmarked, as the
    # plain string it was; the marker moved to the newest tool results.
    assert client.requests[2]["messages"][0] == {"role": "user", "content": "state report"}
    newest = client.requests[2]["messages"][-1]["content"]
    assert newest[-1]["type"] == "tool_result"
    assert newest[-1]["cache_control"] == EPHEMERAL


def test_finalize_call_keeps_the_cached_prefix(no_tools):
    """The tools-disabled final call still sends the same tool definitions
    and system block, so it reads the tools and system cache."""
    client = _RecordingClient([_tool_round(1), FINAL])
    _run(client, max_rounds=1, system_prompt="P")

    final = client.requests[-1]
    assert final["tool_choice"] == {"type": "none"}
    assert final["tools"] == client.requests[0]["tools"]
    assert final["system"] == client.requests[0]["system"]
    nudge = final["messages"][-1]
    assert nudge["role"] == "user"
    assert nudge["content"] == [
        {"type": "text", "text": llm_agent._FINALIZE_NUDGE, "cache_control": EPHEMERAL},
    ]


def test_vertex_claude_requests_carry_the_same_markers(no_tools, monkeypatch):
    client = _RecordingClient([_tool_round(1), FINAL])
    constructed = {}

    def _vertex(**kwargs):
        constructed.update(kwargs)
        return client

    monkeypatch.setattr(anthropic, "AnthropicVertex", _vertex)

    llm_agent._run_vertex_claude_loop(
        {"model": "claude-x", "project_id": "p", "region": "us-east5"},
        100, 3, "state report", "VERTEX PROMPT",
    )

    assert constructed == {"project_id": "p", "region": "us-east5"}
    assert len(client.requests) == 2
    for request in client.requests:
        assert "system" in _breakpoints(request)
        assert request["system"][0]["text"] == "VERTEX PROMPT"
        assert request["tools"][-1]["cache_control"] == EPHEMERAL
        assert request["messages"][-1]["content"][-1]["cache_control"] == EPHEMERAL


def test_markers_validate_against_the_sdk_request_types():
    """The installed SDK's own TypedDicts know the cache_control field, so
    the markers are part of its supported request surface."""
    from anthropic.types import TextBlockParam, ToolParam, ToolResultBlockParam

    assert "cache_control" in TextBlockParam.__annotations__
    assert "cache_control" in ToolParam.__annotations__
    assert "cache_control" in ToolResultBlockParam.__annotations__
