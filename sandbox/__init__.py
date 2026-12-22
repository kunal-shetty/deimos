"""
Sandboxed execution for agent-written code. See backends.py for the options
and policy.py for how access is fixed before the agent runs.
"""

from __future__ import annotations

import atexit
import os
import threading

from sandbox.backends import Backend, ExecResult, availability, select_backend
from sandbox.policy import SandboxPolicy, load_policy

_PROTECTED = {".git", ".deimos"}

_lock = threading.Lock()
_sessions: dict[str, Backend] = {}


def get_backend(cwd: str | None = None) -> Backend:
    """The session's backend for a workspace, started on first use and reused after."""
    root = os.path.abspath(cwd or os.getcwd())
    _refuse_protected(root)
    with _lock:
        for gone in [r for r in _sessions if r != root and not os.path.isdir(r)]:
            _close(_sessions.pop(gone))  # a sub-agent's worktree that was removed
        backend = _sessions.get(root)
        if backend is None:
            # The project's policy also covers its worktrees and subdirectories
            backend = select_backend(load_policy(root, settings_cwd=os.getcwd()))
            _sessions[root] = backend
        return backend


def _refuse_protected(root: str):
    """Mounting .git or .deimos itself as the workspace would make it writable."""
    try:
        rel = os.path.relpath(os.path.realpath(root), os.path.realpath(os.getcwd()))
    except ValueError:  # another drive
        return
    if _PROTECTED & {part.lower() for part in rel.replace("\\", "/").split("/")}:
        raise RuntimeError("the sandbox can't use .git or .deimos as its workspace")


def _close(backend: Backend):
    try:
        backend.close()
    except Exception:
        pass


def close_all():
    with _lock:
        for backend in _sessions.values():
            _close(backend)
        _sessions.clear()


atexit.register(close_all)

__all__ = ["Backend", "ExecResult", "SandboxPolicy", "availability", "close_all", "get_backend",
           "load_policy", "select_backend"]
