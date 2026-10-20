import os
from pathlib import Path
from dotenv import load_dotenv

# Paths
ROOT_DIR = Path(__file__).parent
PROMPTS_DIR = ROOT_DIR / "prompts"
LOCAL_DIR = Path.home() / ".deimos"
ENV_FILE = LOCAL_DIR / ".env"  # written by `deimos setup`

# Settings come from the environment first, then a .env next to the source
# (a development checkout), then ~/.deimos/.env (an installed copy).
# load_dotenv never overrides a variable that is already set.
load_dotenv(ROOT_DIR / ".env")
load_dotenv(ENV_FILE)

# LLM: users bring a key for one provider (see llm/providers.py)
from llm.providers import PROVIDERS, get_provider  # noqa: E402  (needs the env loaded above)


def provider_key(name: str) -> str | None:
    return os.getenv(PROVIDERS[name].key_env) if name in PROVIDERS else None


# LLM_PROVIDER, else the first provider whose key is set
LLM_PROVIDER = (os.getenv("LLM_PROVIDER") or next(
    (name for name in PROVIDERS if provider_key(name)), "groq")).strip().lower()
if LLM_PROVIDER not in PROVIDERS:
    LLM_PROVIDER = "groq"
LLM_API_KEY = provider_key(LLM_PROVIDER)
LLM_MODEL = os.getenv("LLM_MODEL") or get_provider(LLM_PROVIDER).main_model
# Smaller, cheaper model for side jobs: titles, summaries, fact extraction,
# clarifying questions and the fallback for structured decisions
LLM_MODEL_FAST = os.getenv("LLM_MODEL_FAST") or get_provider(LLM_PROVIDER).fast_model

# Structured decisions (TypeSafe Jev): users may add their own key; without
# one, decisions use the fast model of their LLM provider.
TYPESAFE_API_KEY = os.getenv("TYPESAFE_API_KEY")
JEV_MODEL = os.getenv("JEV_MODEL", "jev-latest")

# Web Search
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY")

# Agent
MAX_ITERATIONS = int(os.getenv("MAX_ITERATIONS", "30"))
CONTEXT_SAFE_LIMIT = int(os.getenv("CONTEXT_SAFE_LIMIT", "100000")) # tokens

# Supabase / Memory: Deimos' hosted project. The anon key is meant to be
# public: Row Level Security limits every signed-in user to their own rows
# (memory/migrations/002_auth_rls.sql). SUPABASE_URL / SUPABASE_KEY in the
# environment point Deimos at a different (self-hosted) project instead.
HOSTED_SUPABASE_URL = "https://mnmsgizhwuicufgiofmg.supabase.co"
HOSTED_SUPABASE_ANON_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Im1ubXNnaXpod3VpY3VmZ2lvZm1nIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODEzNTY2NTAsImV4cCI6MjA5NjkzMjY1MH0.lvdKLAk7lsHV-FRsHjO5SZRvbCFiqffAdXjmqdU6h9g"
SUPABASE_URL = os.getenv("SUPABASE_URL") or HOSTED_SUPABASE_URL or None
SUPABASE_KEY = os.getenv("SUPABASE_KEY") or HOSTED_SUPABASE_ANON_KEY or None
SESSION_FILE = LOCAL_DIR / "session.json"  # signed-in account (deimos login)

# Local files (input history, etc — not synced to Supabase)
INPUT_HISTORY_FILE = LOCAL_DIR / "input_history"
MODEL_FILE = LOCAL_DIR / "model.json"     # /model choices, per provider
_LEGACY_MODEL_FILE = LOCAL_DIR / "model.txt"


def saved_models() -> dict:
    import json
    try:
        data = json.loads(MODEL_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        pass
    try:  # model.txt from older versions held a Groq model name
        legacy = _LEGACY_MODEL_FILE.read_text(encoding="utf-8").strip()
        return {"groq": legacy} if legacy else {}
    except OSError:
        return {}


# A model chosen with /model overrides the default for that provider
if saved_models().get(LLM_PROVIDER) and not os.getenv("LLM_MODEL"):
    LLM_MODEL = saved_models()[LLM_PROVIDER]

# Dashboard (FastAPI)
DASHBOARD_HOST = os.getenv("DASHBOARD_HOST", "127.0.0.1")
DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8420"))

# MCP servers — comma-separated list of server URLs the user has configured
MCP_SERVERS_FILE = LOCAL_DIR / "mcp_servers.json"

# Plan mode
PLAN_MODE_DEFAULT = os.getenv("PLAN_MODE_DEFAULT", "true").lower() == "true"