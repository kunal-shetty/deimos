"""
Layered settings for behaviour that varies per user or per project.

Precedence (later wins): built-in defaults < ~/.deimos/settings.json
< <project>/.deimos/settings.json. Nested objects are merged key by key,
so a project file only needs the keys it changes. Secrets stay in .env.
In a linked git worktree (background jobs, sub-agents) without its own file,
the project is the main checkout.
"""

import copy
import json
import os
import sys
from pathlib import Path

from config import LOCAL_DIR

DEFAULTS = {
    "permission_mode": "ask",       # ask | auto-edit | read-only
    "models": {"fast": None},       # None -> LLM_MODEL_FAST from .env
    "jev": {"enabled": True},       # needs TYPESAFE_API_KEY; falls back to Groq
    "tool_output_limit": 8000,      # characters kept inline per tool result
    "command_timeout": 60,          # seconds for run_command, which also runs the verify checks (max 1800)
    "hooks": {"pre_tool": [], "post_tool": [], "post_edit": [], "on_stop": []},
    "verify": {"enabled": True, "commands": [], "max_attempts": 2, "rollback_on_fail": True,
               "lint": True, "test_quality": True},
    "subagents": {"max_parallel": 2, "worktrees": True},
    # Sandbox policy, fixed before the agent runs (sandbox/policy.py)
    "sandbox": {"backend": "auto", "workspace": "rw", "secrets": [], "image": "python:3.12-slim",
                "runtime": None, "timeout": 120},
    "guardrails": {"rules": []},    # extra deterministic rules (agent/guardrails.py)
    "snapshots": {"enabled": True, "max_files": 20000},
    "tools": {"progressive": True},  # load rarely used tool schemas on demand
    "routing": {"enabled": False},   # cheap model for simple steps (llm/router.py)
    # Spending limits in US dollars (llm/costs.py); a project file can lower yours, not raise them
    "budget": {"task": None, "session": None, "prices": {}},
    "tracing": {"enabled": True},    # OpenTelemetry GenAI spans under .deimos/traces
    "untrusted": {"wrap": True},     # mark file/web content as data, not instructions
    "memory": {"procedural": True, "consolidate": True},  # learn how-tos; tidy memory between sessions
}

_cache: dict[str, dict] = {}


def main_checkout(cwd: str | None = None) -> str:
    """The main checkout if `cwd` is the top of a linked git worktree, else `cwd` itself."""
    root = os.path.abspath(cwd or os.getcwd())
    try:
        link = Path(root, ".git").read_text(encoding="utf-8").strip()  # a directory in a normal checkout
        if not link.startswith("gitdir:"):
            return root
        git_dir = Path(root, link[len("gitdir:"):].strip())
        # git records the link in both directions; a copied or made-up .git file has no way back
        back = Path(git_dir, "gitdir").read_text(encoding="utf-8").strip()
        if not os.path.samefile(os.path.join(git_dir, back), os.path.join(root, ".git")):
            return root
    except (OSError, ValueError):
        return root
    if git_dir.parent.name == "worktrees" and git_dir.parent.parent.name == ".git":
        return os.path.abspath(git_dir.parent.parent.parent)
    return root


def settings_root(cwd: str | None = None) -> str:
    """
    The directory whose .deimos/settings.json governs `cwd`. A linked worktree
    has no copy of that file if it isn't committed: use the main checkout's
    instead of falling back to the defaults.
    """
    root = os.path.abspath(cwd or os.getcwd())
    if os.path.isfile(os.path.join(root, ".deimos", "settings.json")):
        return root
    return main_checkout(root)


def load_settings(cwd: str | None = None) -> dict:
    """Return the merged settings for a project directory (cached per directory)."""
    root = os.path.abspath(cwd or os.getcwd())
    if root not in _cache:
        merged = copy.deepcopy(DEFAULTS)
        for path in (LOCAL_DIR / "settings.json", Path(settings_root(root)) / ".deimos" / "settings.json"):
            _deep_merge(merged, _read(path))
        _cache[root] = merged
    return _cache[root]


def load_layers(cwd: str | None = None) -> tuple[dict, dict, Path]:
    """(user settings, project settings, project settings path), unmerged and without defaults."""
    project_file = Path(settings_root(cwd)) / ".deimos" / "settings.json"
    return _read(LOCAL_DIR / "settings.json"), _read(project_file), project_file


def reload_settings():
    """Forget cached settings so the next load re-reads the files."""
    _cache.clear()


def _read(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"Warning: ignoring invalid settings file {path}: {e}", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        print(f"Warning: ignoring settings file {path}: top level must be an object", file=sys.stderr)
        return {}
    return data


def _deep_merge(base: dict, override: dict):
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
