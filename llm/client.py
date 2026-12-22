import json
import re
import threading
import time
import uuid
import requests
from config import LLM_API_KEY, LLM_MODEL, LLM_PROVIDER
from llm.costs import METER
from llm.providers import get_provider

RETRY_ATTEMPTS = 5
RETRY_BASE_DELAY = 2   # seconds — doubles each attempt
MAX_RETRY_WAIT = 120   # a longer retry-after (a daily quota) fails now instead of hanging
REQUEST_TIMEOUT = 180  # (connect, read) seconds — never hang forever on a stuck connection


class LLMClient:
    """Client for OpenAI-compatible chat-completions APIs: Groq, OpenAI, OpenRouter."""

    def __init__(self, model: str | None = None, provider: str | None = None, api_key: str | None = None):
        self.provider = get_provider(provider or LLM_PROVIDER)
        key = api_key or (LLM_API_KEY if self.provider.name == LLM_PROVIDER else None)
        if not key:
            raise ValueError(f"{self.provider.key_env} is not set. Run `deimos setup` to add your {self.provider.label} key.")
        self._url = f"{self.provider.base_url}/chat/completions"
        self._headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        if self.provider.name == "openrouter":
            self._headers.update({"HTTP-Referer": "https://github.com/kunal-shetty/deimos", "X-Title": "Deimos"})
        self.model = model or (LLM_MODEL if self.provider.name == LLM_PROVIDER else self.provider.main_model)
        # Cumulative token usage for the session (updated on every call)
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_cached_tokens = 0  # prompt tokens served from the provider's prompt cache

    def reset_usage(self):
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_cached_tokens = 0

    def _track_usage(self, usage: dict | None):
        if not usage:
            return
        self.total_input_tokens += usage.get("prompt_tokens") or 0
        self.total_output_tokens += usage.get("completion_tokens") or 0
        details = usage.get("prompt_tokens_details") or {}
        cached = (details.get("cached_tokens") if isinstance(details, dict) else 0) or 0
        self.total_cached_tokens += cached
        METER.record(self.provider.name, self.model, input=max(0, (usage.get("prompt_tokens") or 0) - cached),
                     output=usage.get("completion_tokens") or 0, cached=cached, cost=usage.get("cost"))

    def set_model(self, model_name: str):
        """Switch the model used for subsequent completions."""
        self.model = model_name

    def _limits(self, max_tokens: int, temperature: float | None) -> dict:
        """Token limit and sampling fields, in the form this provider accepts."""
        if self.provider.name == "openai":
            # OpenAI's reasoning models take max_completion_tokens and only the default temperature
            return {"max_completion_tokens": max_tokens}
        fields = {"max_tokens": max_tokens}
        if temperature is not None:
            fields["temperature"] = temperature
        return fields

    def complete(self, system: str, messages: list[dict], tools: list[dict], max_tokens: int = 4096, temperature: float = 1.0) -> dict:
        """
        Send a completion request to Groq with automatic retry on 429.
        Returns a normalized response dict:
          {
            "stop_reason": "end_turn" | "tool_use",
            "text": str | None,
            "tool_calls": [{"id": str, "name": str, "inputs": dict}],
            "raw_content": dict,   # raw assistant message for history
          }
        """
        oai_tools = [_to_oai_tool(t) for t in tools]
        oai_messages = [{"role": "system", "content": system}] + _convert_messages(messages)

        payload = {
            "model": self.model,
            **self._limits(max_tokens, temperature),
            "messages": oai_messages,
        }
        if oai_tools:
            payload["tools"] = oai_tools
            payload["tool_choice"] = "auto"

        response = self._post_with_retry(payload)
        data = response.json()

        self._track_usage(data.get("usage"))

        choice = _first_choice(data)
        msg = choice.get("message") or {}
        calls = [{"id": tc.get("id"), **{k: (tc.get("function") or {}).get(k) for k in ("name", "arguments")}}
                 for tc in msg.get("tool_calls") or []]
        return _normalize(msg.get("content"), calls, choice.get("finish_reason"))

    def complete_stream(self, system: str, messages: list[dict], tools: list[dict], on_chunk, max_tokens: int = 4096, temperature: float = 1.0) -> dict:
        """
        Send a streaming completion request to Groq.
        `on_chunk(text)` is called for each text delta as it arrives.
        Returns the same normalized response dict shape as complete(), built
        up from the accumulated stream.
        """
        oai_tools = [_to_oai_tool(t) for t in tools]
        oai_messages = [{"role": "system", "content": system}] + _convert_messages(messages)

        payload = {
            "model": self.model,
            **self._limits(max_tokens, temperature),
            "messages": oai_messages,
            "stream": True,
        }
        if self.provider.name in ("openai", "openrouter"):
            payload["stream_options"] = {"include_usage": True}
        if oai_tools:
            payload["tools"] = oai_tools
            payload["tool_choice"] = "auto"

        response = self._post_with_retry(payload, stream=True)

        text_parts = []
        tool_calls_acc: dict[int, dict] = {}
        finish_reason = None
        done = False
        usage = None  # the last report counts; some providers send it twice

        try:
            for line in response.iter_lines():
                if not line:
                    continue
                line = line.decode("utf-8")
                if not line.startswith("data:"):
                    continue

                data_str = line[len("data:"):].strip()
                if data_str == "[DONE]":
                    done = True
                    break

                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                usage = chunk.get("usage") or (chunk.get("x_groq") or {}).get("usage") or usage
                if chunk.get("error"):  # providers report failures after the 200 inside the stream
                    raise RuntimeError(f"The model stream failed: {_error_text(chunk['error'])}")

                choices = chunk.get("choices") or []
                if not choices:
                    continue

                choice = choices[0]
                delta = choice.get("delta") or {}

                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]

                content = delta.get("content")
                if content:
                    text_parts.append(content)
                    on_chunk(content)

                for tc_delta in delta.get("tool_calls") or []:
                    idx = tc_delta.get("index") or 0
                    if idx not in tool_calls_acc:
                        tool_calls_acc[idx] = {"id": "", "name": "", "arguments": ""}

                    if tc_delta.get("id"):
                        tool_calls_acc[idx]["id"] = tc_delta["id"]

                    fn = tc_delta.get("function") or {}
                    if fn.get("name"):
                        tool_calls_acc[idx]["name"] += fn["name"]
                    if fn.get("arguments"):
                        tool_calls_acc[idx]["arguments"] += fn["arguments"]
        finally:  # a reply that broke off is billed too
            self._track_usage(usage)
        if not done and finish_reason is None:
            raise RuntimeError("The model stream ended early (connection lost)")
        return _normalize("".join(text_parts), [tool_calls_acc[i] for i in sorted(tool_calls_acc)], finish_reason)

    def complete_json(self, system: str, messages: list[dict], max_tokens: int = 1000, temperature: float = 0.2) -> dict:
        """
        Send a request that expects and returns a parsed JSON object.
        Forces JSON mode by updating the system prompt and setting response_format.
        """
        system_json = system + "\n\nRespond with ONLY a valid JSON object. Do not include markdown fences or extra text."

        # Use complete() but with empty tools and JSON response format
        # Note: Groq supports response_format: {"type": "json_object"}
        oai_messages = [{"role": "system", "content": system_json}] + _convert_messages(messages)

        payload = {
            "model": self.model,
            **self._limits(max_tokens, temperature),
            "messages": oai_messages,
            "response_format": {"type": "json_object"},
        }

        try:
            response = self._post_with_retry(payload)
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code != 400:
                raise
            payload.pop("response_format")  # some models behind OpenRouter don't take JSON mode
            response = self._post_with_retry(payload)
        data = response.json()
        self._track_usage(data.get("usage"))
        content = (_first_choice(data).get("message") or {}).get("content") or "{}"

        try:
            parsed = parse_json_text(content)
        except ValueError:
            return {"error": "Failed to parse LLM response as JSON", "raw": content}
        return parsed if isinstance(parsed, dict) else {"error": "Expected a JSON object", "raw": content}

    def chat(self, system: str, user: str, max_tokens: int = 512, temperature: float = 0.3) -> str | None:
        """Plain one-shot text completion (no tools). Returns None on any failure."""
        if not user.strip():
            return None
        try:
            res = self.complete(system=system, messages=[{"role": "user", "content": user}],
                                tools=[], max_tokens=max_tokens, temperature=temperature)
        except Exception:
            return None
        text = (res.get("text") or "").strip()
        return text or None

    def _post_with_retry(self, payload: dict, stream: bool = False) -> requests.Response:
        """
        POST with exponential backoff on rate limits, server errors and dropped
        connections. Raises BudgetExceeded over budget, also between retries:
        sub-agents may have spent the rest while this call was waiting.
        """
        delay = RETRY_BASE_DELAY
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            last = attempt == RETRY_ATTEMPTS
            wait = delay
            METER.check(self.provider.name, self.model)
            try:
                response = requests.post(self._url, headers=self._headers, json=payload,
                                         stream=stream, timeout=REQUEST_TIMEOUT)
            except requests.ConnectionError:
                if last:
                    raise
                reason = "Connection failed"
            else:
                if response.status_code != 429 and response.status_code < 500:
                    response.raise_for_status()
                    return response
                reason = "Rate limited" if response.status_code == 429 else f"Server error {response.status_code}"
                wait = _retry_after(response.headers.get("retry-after"), delay)
                if last or wait > MAX_RETRY_WAIT:
                    response.raise_for_status()

            print(f"\r  \033[2m{reason}, retrying in {wait:.0f}s (attempt {attempt}/{RETRY_ATTEMPTS})...\033[0m",
                  end="", flush=True)
            time.sleep(wait)
            delay *= 2


_fast_client: LLMClient | None = None
_fast_lock = threading.Lock()


def fast_llm():
    """Shared client on the fast model, for side jobs that don't need the main model."""
    global _fast_client
    with _fast_lock:
        if _fast_client is None:
            from settings import load_settings
            from llm.providers import create_client
            _fast_client = create_client(model=load_settings()["models"].get("fast"), fast=True)
        return _fast_client


def parse_json_text(raw: str):
    """Parse a JSON reply, tolerating markdown fences. Raises ValueError on bad JSON."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return json.loads(text)


# ── helpers ──────────────────────────────────────────────────────────────────

def _retry_after(header: str | None, default: float) -> float:
    """Seconds from a retry-after header, which may also be an HTTP date."""
    try:
        return max(0.0, float(header))
    except (TypeError, ValueError):
        return default


def _error_text(error) -> str:
    return str(error.get("message") or error) if isinstance(error, dict) else str(error)


def _first_choice(data: dict) -> dict:
    """The first choice, or an error that says what the provider sent instead (some report errors with a 200)."""
    if not data.get("choices"):
        raise RuntimeError(f"The model returned no reply: {_error_text(data.get('error') or 'empty response')}")
    return data["choices"][0]


def _normalize(text: str | None, calls: list[dict], finish_reason: str | None) -> dict:
    """The response dict of complete(), from the reply's text and raw tool calls ({id, name, arguments})."""
    text = text or None
    truncated = finish_reason == "length" and bool(calls)
    if truncated:
        # Arguments cut off at the limit are incomplete; never run them
        notice = "(The response hit the token limit before finishing a tool call.)"
        text = f"{text}\n\n{notice}" if text else notice
        calls = []

    tool_calls = []
    for c in calls:
        arguments = c.get("arguments") or "{}"
        call = {"id": c.get("id") or f"call_{uuid.uuid4().hex[:12]}", "name": c.get("name") or "", "inputs": {}}
        try:
            inputs = json.loads(arguments)
        except (json.JSONDecodeError, TypeError):
            inputs = None
        if isinstance(inputs, dict):
            call["inputs"] = inputs
        elif inputs is not None or arguments != "null":
            call["invalid"] = arguments  # the agent reports this instead of running the tool
        tool_calls.append(call)

    raw_content = {"role": "assistant", "content": text}
    if tool_calls:
        raw_content["tool_calls"] = [
            {"id": c["id"], "type": "function",
             "function": {"name": c["name"], "arguments": json.dumps(c["inputs"])}}
            for c in tool_calls
        ]
    return {
        "stop_reason": "tool_use" if tool_calls else "end_turn",
        "text": text,
        "tool_calls": tool_calls,
        "raw_content": raw_content,
        "truncated": truncated,
    }


def _to_oai_tool(tool: dict) -> dict:
    """Convert Anthropic tool schema to OpenAI function tool format."""
    return {
        "type": "function",
        "function": {
            "name": tool["name"],
            "description": tool["description"],
            "parameters": tool["input_schema"],
        },
    }


def _convert_messages(messages: list[dict]) -> list[dict]:
    """
    Convert Anthropic-style message history to OpenAI format.
    Handles tool_result turns (Anthropic) → tool role messages (OpenAI).
    """
    oai = []
    for msg in messages:
        role = msg["role"]
        content = msg["content"]

        if role == "user":
            if isinstance(content, str):
                oai.append({"role": "user", "content": content})
            elif isinstance(content, list):
                for block in content:
                    if block.get("type") == "tool_result":
                        oai.append({
                            "role": "tool",
                            "tool_call_id": block["tool_use_id"],
                            "content": block["content"],
                        })
                    else:
                        oai.append({"role": "user", "content": str(block)})

        elif role == "assistant":
            if isinstance(content, str):
                oai.append({"role": "assistant", "content": content})
            elif isinstance(content, list):
                text = None
                tool_calls = []
                for block in content:
                    if hasattr(block, "type"):
                        if block.type == "text":
                            text = block.text
                        elif block.type == "tool_use":
                            tool_calls.append({
                                "id": block.id,
                                "type": "function",
                                "function": {
                                    "name": block.name,
                                    "arguments": json.dumps(block.input),
                                },
                            })
                oai.append({
                    "role": "assistant",
                    "content": text,
                    **({"tool_calls": tool_calls} if tool_calls else {}),
                })
            elif isinstance(content, dict):
                # drop provider-specific extras (e.g. "_anthropic" blocks) kept for replay
                oai.append({k: v for k, v in content.items() if not k.startswith("_")})

    return oai