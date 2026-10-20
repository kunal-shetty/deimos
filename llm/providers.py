"""
LLM providers. Users bring their own key for one of these; Deimos picks the
provider from LLM_PROVIDER, or the first provider whose key is set.

Groq, OpenAI and OpenRouter speak the OpenAI chat-completions protocol and
share llm.client.LLMClient; Anthropic uses llm.anthropic_client.AnthropicClient
(the official SDK). Both expose the same complete / complete_stream /
complete_json / chat interface.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Provider:
    name: str
    label: str
    key_env: str
    main_model: str
    fast_model: str
    base_url: str | None = None   # OpenAI-compatible providers only
    keys_url: str = ""


PROVIDERS: dict[str, Provider] = {
    "groq": Provider("groq", "Groq", "GROQ_API_KEY", "openai/gpt-oss-120b", "openai/gpt-oss-20b",
                     "https://api.groq.com/openai/v1", "https://console.groq.com/keys"),
    "anthropic": Provider("anthropic", "Anthropic (Claude)", "ANTHROPIC_API_KEY", "claude-opus-5-5", "claude-haiku-5-5",
                          None, "https://platform.claude.com/settings/keys"),
    "openai": Provider("openai", "OpenAI", "OPENAI_API_KEY", "gpt-5.4", "gpt-5.4-mini",
                       "https://api.openai.com/v1", "https://platform.openai.com/api-keys"),
    "openrouter": Provider("openrouter", "OpenRouter", "OPENROUTER_API_KEY", "openai/gpt-oss-120b", "openai/gpt-oss-20b",
                           "https://openrouter.ai/api/v1", "https://openrouter.ai/settings/keys"),
}


def get_provider(name: str | None) -> Provider:
    return PROVIDERS.get((name or "groq").lower(), PROVIDERS["groq"])


def create_client(model: str | None = None, provider: str | None = None, fast: bool = False):
    """A client for the configured provider (or `provider`), on its main or fast model."""
    from config import LLM_PROVIDER, LLM_MODEL, LLM_MODEL_FAST, provider_key

    p = get_provider(provider or LLM_PROVIDER)
    if model is None:
        same = p.name == LLM_PROVIDER
        model = (LLM_MODEL_FAST if fast else LLM_MODEL) if same else (p.fast_model if fast else p.main_model)
    key = provider_key(p.name)
    if p.name == "anthropic":
        from llm.anthropic_client import AnthropicClient
        return AnthropicClient(model=model, api_key=key)
    from llm.client import LLMClient
    return LLMClient(model=model, provider=p.name, api_key=key)
