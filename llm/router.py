"""
Model routing: a cheap model for simple steps, the strong one for thinking.

RoutingLLM wraps two clients with the normal client interface. For each
agent step it picks one with fixed rules (no extra model call to decide):

  strong  the first step of a request (planning), any step after a failure
          (tool error, failed check, denied call, system feedback), and
          every side call that asks for JSON (plans, specs, repairs)
  fast    steps that follow only successful read-only tool calls (the
          agent is gathering context), at most `max_fast_streak` in a row

Enable with "routing": {"enabled": true, "fast_model": "...", "max_fast_streak": 3}
in settings. Prompt caching still applies per model: Anthropic requests mark
the stable prefix with cache_control, and OpenAI-compatible providers cache
long shared prefixes automatically; cached prompt tokens are reported in
traces (gen_ai.usage.cache_read.input_tokens).
"""

from __future__ import annotations

READ_TOOLS = {"read_file", "list_directory", "search_codebase", "find_symbol", "list_symbols",
              "find_references", "git_status", "list_skills", "read_skill", "load_tools", "sandbox_shell"}
FAIL_PREFIXES = ("Error", "[exit", "Denied", "User declined", "[System:")


def _last_tool_round(messages: list[dict]) -> tuple[list[str], list[str]] | None:
    """(tool names called in the last assistant step, their results), or None if the last message isn't tool results."""
    if not messages:
        return None
    last = messages[-1]
    if last["role"] != "user" or not isinstance(last["content"], list):
        return None
    results = [str(b.get("content", "")) for b in last["content"]
               if isinstance(b, dict) and b.get("type") == "tool_result"]
    if not results:
        return None
    names = []
    for msg in reversed(messages[:-1]):
        if msg["role"] != "assistant":
            # several tool results may follow one assistant message as separate user turns
            if isinstance(msg["content"], list) and any(isinstance(b, dict) and b.get("type") == "tool_result"
                                                         for b in msg["content"]):
                results += [str(b.get("content", "")) for b in msg["content"]
                            if isinstance(b, dict) and b.get("type") == "tool_result"]
                continue
            break
        content = msg["content"]
        if isinstance(content, dict):
            names = [c.get("function", {}).get("name", "") for c in content.get("tool_calls") or []]
        elif isinstance(content, list):
            names = [b.get("name", "") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
        break
    return names, results


def choose(messages: list[dict], fast_streak: int, max_fast_streak: int = 3) -> str:
    """'fast' or 'strong' for the next step."""
    if fast_streak >= max_fast_streak:
        return "strong"
    round_ = _last_tool_round(messages)
    if round_ is None:
        return "strong"  # a new request or system feedback: plan with the strong model
    names, results = round_
    if not names or any(n not in READ_TOOLS for n in names):
        return "strong"
    if any(r.lstrip().startswith(FAIL_PREFIXES) for r in results):
        return "strong"
    return "fast"


class RoutingLLM:
    def __init__(self, strong, fast, max_fast_streak: int = 3):
        self.strong, self.fast = strong, fast
        self.max_fast_streak = max_fast_streak
        self._streak = 0
        self.last_choice = "strong"
        self.last_model = getattr(strong, "model", None)
        self.routed = {"strong": 0, "fast": 0}

    def _pick(self, messages):
        choice = choose(messages, self._streak, self.max_fast_streak)
        self._streak = self._streak + 1 if choice == "fast" else 0
        self.last_choice = choice
        self.routed[choice] += 1
        client = self.fast if choice == "fast" else self.strong
        self.last_model = getattr(client, "model", None)
        return client

    def complete(self, system, messages, tools, **kwargs):
        return self._pick(messages).complete(system=system, messages=messages, tools=tools, **kwargs)

    def complete_stream(self, system, messages, tools, on_chunk, **kwargs):
        return self._pick(messages).complete_stream(system=system, messages=messages, tools=tools,
                                                    on_chunk=on_chunk, **kwargs)

    def complete_json(self, *args, **kwargs):
        return self.strong.complete_json(*args, **kwargs)

    def chat(self, *args, **kwargs):
        return self.fast.chat(*args, **kwargs)

    # usage: the sum of both clients; sub-agent totals are added to the strong one
    def _total(self, attr):
        return (getattr(self.strong, attr, 0) or 0) + (getattr(self.fast, attr, 0) or 0)

    @property
    def total_input_tokens(self):
        return self._total("total_input_tokens")

    @total_input_tokens.setter
    def total_input_tokens(self, value):
        self.strong.total_input_tokens = value - (self.fast.total_input_tokens or 0)

    @property
    def total_output_tokens(self):
        return self._total("total_output_tokens")

    @total_output_tokens.setter
    def total_output_tokens(self, value):
        self.strong.total_output_tokens = value - (self.fast.total_output_tokens or 0)

    @property
    def total_cached_tokens(self):
        return self._total("total_cached_tokens")

    @property
    def model(self):
        return self.strong.model

    def set_model(self, name):
        self.strong.set_model(name)

    def reset_usage(self):
        self.strong.reset_usage()
        self.fast.reset_usage()

    def __getattr__(self, name):
        return getattr(self.strong, name)


def maybe_route(llm):
    """Wrap the main client when routing is enabled in settings."""
    from settings import load_settings
    cfg = load_settings().get("routing") or {}
    if not cfg.get("enabled"):
        return llm
    from llm.providers import create_client
    provider = getattr(getattr(llm, "provider", None), "name", None)
    fast = create_client(model=cfg.get("fast_model") or None, provider=provider, fast=True)
    return RoutingLLM(llm, fast, int(cfg.get("max_fast_streak", 3)))
