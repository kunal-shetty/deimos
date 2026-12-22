"""
`deimos setup`: choose an LLM provider, enter its API key, and optionally
the model and other keys. Saved to ~/.deimos/.env.

Keys are checked with the provider before saving, and the chosen model is
checked against the provider's model list when it can be fetched. Press
enter to keep a value that's already saved. Secrets are typed without echo
and the file is readable only by the current user on macOS/Linux.
"""

import os
from getpass import getpass

import requests
from dotenv import dotenv_values, set_key, unset_key

from config import ENV_FILE, LLM_PROVIDER
from llm.providers import PROVIDERS, get_provider

# (variable, prompt) for the optional extras
OPTIONAL_KEYS = [
    ("TAVILY_API_KEY", "Tavily API key for web search (optional)"),
    ("TYPESAFE_API_KEY", "TypeSafe API key for Jev structured decisions (optional)"),
]


def run_setup(env_file=ENV_FILE) -> bool:
    """Interactive setup. Returns True when a key for the chosen provider ends up saved."""
    existing = dotenv_values(env_file) if env_file.exists() else {}
    print(f"Deimos setup: settings are saved to {env_file}")
    print("Press enter to keep the current value or skip an optional one.\n")

    values, removed = {}, []
    try:
        provider = _ask_provider(existing.get("LLM_PROVIDER") or LLM_PROVIDER)
        values["LLM_PROVIDER"] = provider.name

        current_key = existing.get(provider.key_env) or os.environ.get(provider.key_env) or ""
        models = None
        while True:
            key = _ask(f"{provider.label} API key (from {provider.keys_url})", current_key, secret=True)
            if not key:
                print("  An API key is required.")
                continue
            ok, models = check_key(provider.name, key)
            if ok is False:
                print(f"  {provider.label} rejected that key. Check it and try again.")
                current_key = ""
                continue
            break
        values[provider.key_env] = key

        switched = provider.name != (existing.get("LLM_PROVIDER") or LLM_PROVIDER)
        current_model = "" if switched else (existing.get("LLM_MODEL") or "")
        if models is not None and provider.main_model not in models and not current_model:
            print(f"  Note: {provider.label} doesn't list the default model {provider.main_model}.")
            print(f"  Available models include: {', '.join(sorted(models)[:8])}")
        model = _ask_model(provider, current_model, models)
        if model and model != provider.main_model:
            values["LLM_MODEL"] = model
        elif existing.get("LLM_MODEL"):
            removed.append("LLM_MODEL")
        if switched and existing.get("LLM_MODEL_FAST"):
            removed.append("LLM_MODEL_FAST")  # it belonged to the previous provider

        for name, label in OPTIONAL_KEYS:
            value = _ask(label, existing.get(name) or os.environ.get(name) or "", secret=True)
            if value:
                values[name] = value
    except (EOFError, KeyboardInterrupt):
        print("\nSetup cancelled; nothing was changed.")
        return False

    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.touch(exist_ok=True)
    if os.name != "nt":
        os.chmod(env_file, 0o600)
    for name, value in values.items():
        if value != existing.get(name):
            set_key(str(env_file), name, value, quote_mode="never")
    for name in removed:
        unset_key(str(env_file), name)

    print(f"\nSaved. Deimos will use {provider.label} ({values.get('LLM_MODEL') or provider.main_model}).")
    return True


def check_key(provider: str, key: str) -> tuple[bool | None, set[str] | None]:
    """(key accepted?, available model ids). None means it couldn't be checked (e.g. offline)."""
    p = get_provider(provider)
    if not key.isascii():  # e.g. pasted with smart quotes; it can't even be sent
        return False, None
    if p.name == "anthropic":
        import anthropic
        try:
            page = anthropic.Anthropic(api_key=key, max_retries=1, timeout=15).models.list(limit=100)
            return True, {m.id for m in page.data}
        except anthropic.AuthenticationError:
            return False, None
        except Exception:
            return None, None
    headers = {"Authorization": f"Bearer {key}"}
    try:
        if p.name == "openrouter":  # the model list is public there, so check the key itself
            r = requests.get(f"{p.base_url}/key", headers=headers, timeout=15)
            if r.status_code in (401, 403):
                return False, None
        r = requests.get(f"{p.base_url}/models", headers=headers, timeout=15)
    except requests.RequestException:
        return None, None
    if r.status_code in (401, 403):
        return False, None
    if r.status_code != 200:
        return None, None
    try:
        return True, {m["id"] for m in r.json().get("data", []) if isinstance(m, dict) and m.get("id")}
    except (ValueError, AttributeError):
        return True, None


def _ask_provider(current: str):
    names = list(PROVIDERS)
    current = current if current in PROVIDERS else "groq"
    print("Which model provider do you have an API key for?")
    for i, name in enumerate(names, 1):
        marker = "  (current)" if name == current else ""
        print(f"  {i}. {PROVIDERS[name].label}{marker}")
    while True:
        answer = input(f"Provider [{names.index(current) + 1}]: ").strip().lower()
        if not answer:
            return PROVIDERS[current]
        if answer.isdigit() and 1 <= int(answer) <= len(names):
            return PROVIDERS[names[int(answer) - 1]]
        for name, p in PROVIDERS.items():
            if answer in (name, p.label.lower()):
                return p
        print(f"  Choose 1-{len(names)}.")


def _ask_model(provider, current: str, models: set[str] | None) -> str:
    default = current or provider.main_model
    while True:
        model = input(f"Model [{default}]: ").strip() or default
        if models is None or model in models or model == provider.main_model:
            return model
        print(f"  {provider.label} doesn't list {model}. Check the name, or press enter for {default}.")


def _ask(label: str, current: str, secret: bool) -> str:
    if current:
        shown = f"{current[:4]}…{current[-4:]}" if secret and len(current) > 12 else ("set" if secret else current)
        label = f"{label} [{shown}]"
    from ui.terminal import stdin_is_terminal
    reader = getpass if secret and stdin_is_terminal() else input
    return reader(f"{label}: ").strip() or current
