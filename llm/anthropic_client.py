"""
Claude client on the official Anthropic SDK, with the same interface as
llm.client.LLMClient (complete / complete_stream / complete_json / chat).

Deimos keeps conversation history in an OpenAI-shaped form; this client
converts it to Messages API content blocks on each request, and keeps each
Claude reply's original blocks under "_anthropic" so they are replayed
verbatim (thinking blocks must come back unchanged).

Deimos edits its history (it trims old turns when the context fills up), so
requests set thinking.block_binding.prefix_mismatch_behavior = "drop_block":
reasoning the edit invalidated is dropped instead of failing the request.
"""

from __future__ import annotations

import json

import anthropic

from config import LLM_MODEL
from llm.client import parse_json_text
from llm.costs import METER

MAIN_EFFORT = "medium"      # Opus 5.5's own default; the agent loop's setting
SIDE_EFFORT = "low"         # titles, summaries, decisions, JSON side jobs
STREAM_MAX_TOKENS = 64000   # thinking counts toward max_tokens
CALL_MAX_TOKENS = 16000
MIN_SIDE_TOKENS = 4096

BINDING_BETA = "thinking-binding-controls-2026-08-01"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that take adaptive thinking + effort, and those that accept fallbacks: "default"
ADAPTIVE_PREFIXES = ("claude-opus-5", "claude-sonnet-5", "claude-haiku-5", "claude-fable-5", "claude-mythos-5",
                     "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-4-6")
FALLBACK_MODELS = ("claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5")


class AnthropicClient:
    def __init__(self, model: str | None = None, api_key: str | None = None):
        from llm.providers import get_provider
        self.provider = get_provider("anthropic")
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY is not set. Run `deimos setup` to add your Claude key.")
        self._client = anthropic.Anthropic(api_key=api_key, max_retries=5, timeout=600)
        self.model = model or LLM_MODEL
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_cached_tokens = 0

    def reset_usage(self):
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_cached_tokens = 0

    def set_model(self, model_name: str):
        self.model = model_name

    # ── Public interface ─────────────────────────────────────────────────────

    def complete(self, system: str, messages: list[dict], tools: list[dict],
                 max_tokens: int = 4096, temperature: float = 1.0) -> dict:
        kwargs = self._request(system, messages, tools, max(max_tokens, CALL_MAX_TOKENS), MAIN_EFFORT, stream=False)
        return self._normalize(self._client.beta.messages.create(**kwargs))

    def complete_stream(self, system: str, messages: list[dict], tools: list[dict], on_chunk,
                        max_tokens: int = 4096, temperature: float = 1.0) -> dict:
        kwargs = self._request(system, messages, tools, max(max_tokens, STREAM_MAX_TOKENS), MAIN_EFFORT, stream=True)
        with self._client.beta.messages.stream(**kwargs) as stream:
            for event in stream:
                if event.type == "text" and event.text:
                    on_chunk(event.text)
            final = stream.get_final_message()
        return self._normalize(final)

    def complete_json(self, system: str, messages: list[dict], max_tokens: int = 1000,
                      temperature: float = 0.2) -> dict:
        system = system + "\n\nRespond with ONLY a valid JSON object. Do not include markdown fences or extra text."
        kwargs = self._request(system, messages, [], max(max_tokens, MIN_SIDE_TOKENS), SIDE_EFFORT, stream=False)
        result = self._normalize(self._client.beta.messages.create(**kwargs))
        try:
            parsed = parse_json_text(result["text"] or "")
        except ValueError:
            return {"error": "Failed to parse LLM response as JSON", "raw": result["text"]}
        return parsed if isinstance(parsed, dict) else {"error": "Expected a JSON object", "raw": result["text"]}

    def chat(self, system: str, user: str, max_tokens: int = 512, temperature: float = 0.3) -> str | None:
        if not user.strip():
            return None
        try:
            kwargs = self._request(system, [{"role": "user", "content": user}], [],
                                   max(max_tokens, MIN_SIDE_TOKENS), SIDE_EFFORT, stream=False)
            text = self._normalize(self._client.beta.messages.create(**kwargs))["text"]
        except Exception:
            return None
        return (text or "").strip() or None

    # ── Request / response ───────────────────────────────────────────────────

    def _request(self, system, messages, tools, max_tokens, effort, stream) -> dict:
        METER.check(self.provider.name, self.model)
        kwargs = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": to_anthropic_messages(messages),
            "cache_control": {"type": "ephemeral"},  # cache the stable prefix automatically
        }
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = [to_anthropic_tool(t, eager=stream) for t in tools]
        betas = []
        if self.model.startswith(ADAPTIVE_PREFIXES):
            betas.append(BINDING_BETA)
            kwargs["output_config"] = {"effort": effort}
            # Sent through extra_body so block_binding reaches the API as written
            kwargs["extra_body"] = {"thinking": {
                "type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            }}
        if self.model in FALLBACK_MODELS:
            betas.append(FALLBACK_BETA)
            kwargs["fallbacks"] = "default"  # retry declined requests on Anthropic's recommended model
        elif any(b.get("type") == "fallback" for m in kwargs["messages"] for b in m["content"]):
            betas.append(FALLBACK_BETA)  # replayed fallback blocks need the beta even without `fallbacks`
        if betas:
            kwargs["betas"] = betas
        return kwargs

    def _normalize(self, message) -> dict:
        usage = message.usage
        self.total_input_tokens += ((usage.input_tokens or 0) + (getattr(usage, "cache_read_input_tokens", 0) or 0)
                                    + (getattr(usage, "cache_creation_input_tokens", 0) or 0))
        self.total_output_tokens += usage.output_tokens or 0
        self.total_cached_tokens += getattr(usage, "cache_read_input_tokens", 0) or 0
        # After a fallback, `usage` covers only the model that answered; `iterations` lists every
        # attempt. A declined attempt isn't always billed, so this can be slightly too high.
        for attempt in getattr(usage, "iterations", None) or [usage]:
            get = attempt.get if isinstance(attempt, dict) else lambda k, a=attempt: getattr(a, k, None)
            METER.record(self.provider.name, get("model") or getattr(message, "model", None) or self.model,
                         input=get("input_tokens") or 0, output=get("output_tokens") or 0,
                         cached=get("cache_read_input_tokens") or 0,
                         cache_write=get("cache_creation_input_tokens") or 0)

        blocks = _after_fallback([b.to_dict() for b in message.content])
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        tool_uses = [b for b in blocks if b.get("type") == "tool_use"]
        truncated = message.stop_reason in ("max_tokens", "model_context_window_exceeded") and bool(tool_uses)

        if message.stop_reason == "refusal":
            category = getattr(getattr(message, "stop_details", None), "category", None)
            text = (text + "\n\n" if text else "") + (
                f"(Claude declined this request{f' [{category}]' if category else ''}. Try rephrasing it.)")
            blocks = [b for b in blocks if b.get("type") != "tool_use"]
            tool_uses = []
        elif truncated:
            # A tool input cut off at the limit can parse as a partial object; never run it
            notice = "(The response hit the token limit before finishing a tool call.)"
            blocks = [b for b in blocks if b.get("type") != "tool_use"] + [{"type": "text", "text": notice}]
            tool_uses = []
            text = (text + "\n\n" if text else "") + notice

        tool_calls = [{"id": b["id"], "name": b["name"], "inputs": b["input"] if isinstance(b.get("input"), dict) else {}}
                      for b in tool_uses]
        raw = {"role": "assistant", "content": text or None, "_anthropic": blocks}
        if tool_calls:
            raw["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": json.dumps(c["inputs"])}}
                                 for c in tool_calls]
        return {
            "stop_reason": "tool_use" if tool_calls else "end_turn",
            "text": text or None,
            "tool_calls": tool_calls,
            "raw_content": raw,
            "truncated": truncated,
        }


def _after_fallback(blocks: list[dict]) -> list[dict]:
    """
    After a refusal partway through a stream, another model takes over at a
    "fallback" block. The first model's tool calls and thinking before it must
    be neither run nor sent back; its text and the fallback block stay.
    """
    last = max((i for i, b in enumerate(blocks) if b.get("type") == "fallback"), default=0)
    return [b for i, b in enumerate(blocks)
            if i >= last or b.get("type") not in ("tool_use", "thinking", "redacted_thinking", "connector_text")]


def to_anthropic_tool(tool: dict, eager: bool = False) -> dict:
    out = {"name": tool["name"], "description": tool["description"], "input_schema": tool["input_schema"]}
    if eager:
        out["eager_input_streaming"] = True  # stream large inputs (file contents) as they're generated
    return out


def to_anthropic_messages(messages: list[dict]) -> list[dict]:
    """Deimos' history -> Messages API turns: content blocks, same-role turns merged, user first."""
    out: list[dict] = []
    for m in messages:
        blocks = _user_blocks(m["content"]) if m["role"] == "user" else _assistant_blocks(m["content"])
        if not blocks:
            continue
        if out and out[-1]["role"] == m["role"]:
            out[-1]["content"].extend(blocks)  # e.g. parallel tool results belong in one user turn
        else:
            out.append({"role": m["role"], "content": list(blocks)})
    if out and out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "(continuing the conversation)"}]})
    for turn in out:  # tool results must lead a user turn
        if turn["role"] == "user":
            turn["content"].sort(key=lambda b: b.get("type") != "tool_result")
    return out


def _user_blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    blocks = []
    for b in content if isinstance(content, list) else [content]:
        if isinstance(b, dict) and b.get("type") == "tool_result":
            body = str(b.get("content") or "(no output)")
            block = {"type": "tool_result", "tool_use_id": b["tool_use_id"], "content": body}
            if body.startswith("Error"):
                block["is_error"] = True
            blocks.append(block)
        elif isinstance(b, dict) and b.get("type") == "text" and str(b.get("text", "")).strip():
            blocks.append({"type": "text", "text": b["text"]})
        elif b is not None and str(b).strip():
            blocks.append({"type": "text", "text": str(b)})
    return blocks


def _assistant_blocks(content) -> list[dict]:
    if isinstance(content, dict):
        if content.get("_anthropic"):
            return list(content["_anthropic"])  # Claude's own blocks, replayed unchanged
        blocks = [{"type": "text", "text": content["content"]}] if (content.get("content") or "").strip() else []
        for tc in content.get("tool_calls") or []:
            fn = tc.get("function", {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = {}
            blocks.append({"type": "tool_use", "id": tc["id"], "name": fn.get("name", ""),
                           "input": args if isinstance(args, dict) else {}})
        return blocks
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    return []
