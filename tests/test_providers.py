import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from llm.anthropic_client import AnthropicClient, to_anthropic_messages
from llm.client import LLMClient, _convert_messages
from llm.providers import create_client


# ── Provider selection ───────────────────────────────────────────────────────

@pytest.mark.parametrize("provider, cls, model", [
    ("anthropic", AnthropicClient, "claude-opus-5-5"),
    ("openai", LLMClient, "gpt-5.4"),
    ("openrouter", LLMClient, "openai/gpt-oss-120b"),
])
def test_create_client_per_provider(monkeypatch, provider, cls, model):
    monkeypatch.setattr("config.provider_key", lambda name: "test-key")
    monkeypatch.setattr("config.LLM_PROVIDER", "groq")
    client = create_client(provider=provider)
    assert isinstance(client, cls) and client.model == model and client.provider.name == provider
    assert create_client(provider=provider, fast=True).model != model  # fast model differs


def test_openai_uses_max_completion_tokens_and_no_temperature():
    client = LLMClient(model="gpt-5.4", provider="openai", api_key="k")
    with patch("llm.client.requests.post") as post:
        post.return_value = MagicMock(status_code=200, json=lambda: {
            "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]})
        client.complete(system="s", messages=[{"role": "user", "content": "x"}], tools=[], max_tokens=100)
    url, payload = post.call_args.args[0], post.call_args.kwargs["json"]
    assert url == "https://api.openai.com/v1/chat/completions"
    assert payload["max_completion_tokens"] == 100 and "max_tokens" not in payload and "temperature" not in payload


def test_openrouter_url_and_headers():
    client = LLMClient(model="openai/gpt-oss-120b", provider="openrouter", api_key="k")
    assert client._url == "https://openrouter.ai/api/v1/chat/completions"
    assert client._headers["X-Title"] == "Deimos"


def test_missing_key_names_the_provider(monkeypatch):
    monkeypatch.setattr("llm.client.LLM_PROVIDER", "groq")
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        LLMClient(provider="openai", api_key=None)


def test_openai_format_drops_claude_blocks():
    history = [{"role": "assistant", "content": {"role": "assistant", "content": "hi", "_anthropic": [{"type": "text"}]}}]
    assert _convert_messages(history) == [{"role": "assistant", "content": "hi"}]


# ── Claude message conversion ────────────────────────────────────────────────

def _assistant_with_tools():
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": "t1", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "a"})}},
        {"id": "t2", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "b"})}},
    ]}


def test_history_converts_to_claude_turns():
    history = [
        {"role": "assistant", "content": "leftover reply"},              # history can start with assistant after trimming
        {"role": "user", "content": "read both"},
        {"role": "assistant", "content": _assistant_with_tools()},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "A"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "Error: missing"}]},
        {"role": "user", "content": "[System: checks failed]"},
    ]
    turns = to_anthropic_messages(history)

    assert turns[0]["role"] == "user"  # must start with a user turn
    assert [t["role"] for t in turns] == ["user", "assistant", "user", "assistant", "user"]
    assert turns[3]["content"][0] == {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}
    last = turns[4]["content"]  # both results in one user turn, results before text
    assert [b["type"] for b in last] == ["tool_result", "tool_result", "text"]
    assert last[1]["is_error"] is True


def test_claude_blocks_are_replayed_verbatim():
    blocks = [{"type": "thinking", "thinking": "", "signature": "sig=="}, {"type": "text", "text": "done"}]
    history = [{"role": "user", "content": "go"},
               {"role": "assistant", "content": {"role": "assistant", "content": "done", "_anthropic": blocks}}]
    assert to_anthropic_messages(history)[1]["content"] == blocks


# ── Claude requests and responses ────────────────────────────────────────────

def _client(model="claude-opus-5-5"):
    with patch("llm.anthropic_client.anthropic.Anthropic"):
        return AnthropicClient(model=model, api_key="sk-ant")


def test_request_sets_thinking_binding_effort_and_fallback():
    kwargs = _client()._request("sys", [{"role": "user", "content": "x"}],
                                [{"name": "read_file", "description": "d", "input_schema": {"type": "object"}}],
                                64000, "medium", stream=True)
    assert kwargs["extra_body"]["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assert kwargs["output_config"] == {"effort": "medium"}
    assert kwargs["fallbacks"] == "default"
    assert set(kwargs["betas"]) == {"thinking-binding-controls-2026-08-01", "server-side-fallback-2026-07-01"}
    assert kwargs["tools"][0]["eager_input_streaming"] is True
    assert "tool_choice" not in kwargs


def test_haiku_gets_no_server_side_fallback():
    kwargs = _client("claude-haiku-5-5")._request("s", [{"role": "user", "content": "x"}], [], 4096, "low", stream=False)
    assert "fallbacks" not in kwargs and kwargs["betas"] == ["thinking-binding-controls-2026-08-01"]


def _message(blocks, stop_reason="end_turn", category=None):
    content = [SimpleNamespace(to_dict=lambda b=b: dict(b)) for b in blocks]
    return SimpleNamespace(content=content, stop_reason=stop_reason,
                           stop_details=SimpleNamespace(category=category) if category else None,
                           usage=SimpleNamespace(input_tokens=10, output_tokens=5,
                                                 cache_read_input_tokens=90, cache_creation_input_tokens=0))


def test_tool_use_response_is_normalized_and_blocks_kept():
    client = _client()
    blocks = [{"type": "thinking", "thinking": "", "signature": "s"},
              {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}]
    out = client._normalize(_message(blocks, "tool_use"))
    assert out["stop_reason"] == "tool_use" and out["tool_calls"] == [{"id": "t1", "name": "read_file", "inputs": {"path": "a"}}]
    assert out["raw_content"]["_anthropic"] == blocks
    assert client.total_input_tokens == 100 and client.total_output_tokens == 5


def test_refusal_is_reported_and_runs_no_tools():
    out = _client()._normalize(_message([{"type": "tool_use", "id": "t1", "name": "x", "input": {}}], "refusal", "cyber"))
    assert out["tool_calls"] == [] and "declined" in out["text"] and "cyber" in out["text"]


def test_truncated_tool_call_is_not_run():
    out = _client()._normalize(_message([{"type": "tool_use", "id": "t1", "name": "write_file", "input": {"path": "a"}}],
                                        "max_tokens"))
    assert out["tool_calls"] == [] and "token limit" in out["text"]
    assert all(b["type"] != "tool_use" for b in out["raw_content"]["_anthropic"])


# ── Turn context goes into the turn, not the system prompt ───────────────────

def test_git_and_recall_notes_are_added_to_the_turn(tmp_path, monkeypatch):
    from agent.core import Agent
    from agent.permissions import Permissions
    monkeypatch.chdir(tmp_path)
    memory = MagicMock()
    memory.build_memory_context.return_value = None
    memory.load_resumed_messages.return_value = []
    memory.recall.return_value = "## Relevant memory\n- (fact) editor: vim"
    agent = Agent(ui=MagicMock(), llm=MagicMock(), tools=MagicMock(), system_prompt="base",
                  memory=memory, plan_mode=False, permissions=Permissions(MagicMock()))
    monkeypatch.setattr(agent, "_git_context", lambda: "### Git\n- Branch: main")
    before = agent.ctx.system_prompt

    message = agent._turn_message("fix the bug")

    assert message.endswith("[User message]\nfix the bug")
    assert "Branch: main" in message and "editor: vim" in message
    assert agent.ctx.system_prompt == before
