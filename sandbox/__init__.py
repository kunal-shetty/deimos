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

_lock = threading.Lock()
_sessions: dict[str, Backend] = {}


def get_backend(cwd: str | None = None) -> Backend:
    """The session's backend for a workspace, started on first use and reused after."""
    root = os.path.abspath(cwd or os.getcwd())
    with _lock:
        backend = _sessions.get(root)
        if backend is None:
            backend = select_backend(load_policy(root))
            _sessions[root] = backend
        return backend


def close_all():
    with _lock:
        for backend in _sessions.values():
            try:
                backend.close()
            except Exception:
                pass
        _sessions.clear()


atexit.register(close_all)

__all__ = ["Backend", "ExecResult", "SandboxPolicy", "availability", "close_all", "get_backend",
           "load_policy", "select_backend"]
