"""
Sandbox policy: what a sandboxed command may touch, fixed before it runs.

The policy comes from the "sandbox" block of the settings files (user and
project), never from the agent. It is frozen once loaded, and guardrails stop
the agent from editing the settings files that define it, so the agent can't
widen its own access mid-task (the same rule Docker uses for its sandboxes:
file access, network and secrets are decided outside the agent).

    "sandbox": {
      "backend": "auto",              # auto | docker | e2b | local
      "workspace": "rw",              # rw | ro: how the project is mounted
      "egress": ["pypi.org", "*.github.com"],   # [] blocks the network entirely
      "secrets": ["NPM_TOKEN"],       # host env vars passed in; nothing else is
      "image": "python:3.12-slim",
      "runtime": null,                # docker runtime: runsc (gVisor), kata (microVM)
      "timeout": 120, "cpus": 2, "memory": "2g"
    }
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# Package registries and GitHub: enough to install dependencies and clone.
DEFAULT_EGRESS = (
    "pypi.org", "files.pythonhosted.org",
    "registry.npmjs.org", "registry.yarnpkg.com",
    "github.com", "*.github.com", "*.githubusercontent.com", "codeload.github.com",
    "crates.io", "static.crates.io", "index.crates.io", "proxy.golang.org", "sum.golang.org",
)

BACKENDS = ("auto", "docker", "e2b", "local")


@dataclass(frozen=True)
class SandboxPolicy:
    workspace: str
    backend: str = "auto"
    workspace_mode: str = "rw"
    egress: tuple[str, ...] = DEFAULT_EGRESS
    secrets: tuple[str, ...] = ()
    image: str = "python:3.12-slim"
    runtime: str | None = None
    timeout: int = 120
    cpus: float = 2
    memory: str = "2g"
    extra: dict = field(default_factory=dict, compare=False, hash=False)

    @property
    def network_enabled(self) -> bool:
        return bool(self.egress)

    def allows_host(self, host: str) -> bool:
        """Exact or wildcard (`*.example.com`) match. A wildcard also covers the bare domain."""
        from sandbox.egress import host_allowed
        return host_allowed(host, self.egress)

    def secret_env(self, environ: dict | None = None) -> dict[str, str]:
        """Only the named secrets, and only those that are set."""
        environ = os.environ if environ is None else environ
        return {name: environ[name] for name in self.secrets if name in environ}

    def describe(self) -> str:
        net = "blocked" if not self.egress else f"allowlist ({len(self.egress)} hosts)"
        return (f"backend={self.backend} workspace={self.workspace_mode} network={net} "
                f"secrets={len(self.secrets)} timeout={self.timeout}s")


def settings_root(cwd: str | None = None) -> str:
    """
    The directory whose .deimos/settings.json governs `cwd`. A linked git
    worktree (background jobs, sub-agents) has no copy of that uncommitted
    file, so it falls back to the main checkout's instead of the defaults.
    """
    root = os.path.abspath(cwd or os.getcwd())
    if os.path.isfile(os.path.join(root, ".deimos", "settings.json")):
        return root
    try:
        link = Path(root, ".git").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return root  # not a linked worktree
    if not link.startswith("gitdir:"):
        return root
    git_dir = Path(root, link[len("gitdir:"):].strip())
    if git_dir.parent.name == "worktrees" and git_dir.parent.parent.name == ".git":
        return os.path.abspath(git_dir.parent.parent.parent)
    return root


def _strings(value) -> tuple[str, ...]:
    if isinstance(value, str):  # "pypi.org" means one host, not eight characters
        value = [value] if value.strip() else []
    return tuple(str(v) for v in value or ())


def load_policy(cwd: str | None = None, overrides: dict | None = None,
                settings_cwd: str | None = None) -> SandboxPolicy:
    """The policy for workspace `cwd`. `settings_cwd` reads the settings of another directory."""
    from settings import load_settings
    raw = dict(load_settings(settings_root(settings_cwd or cwd)).get("sandbox") or {})
    raw.update(overrides or {})
    backend = str(raw.get("backend", "auto")).lower()
    if backend not in BACKENDS:
        backend = "auto"
    # Anything that isn't clearly read-write is read-only, so a typo can't widen access
    mode = "rw" if str(raw.get("workspace", "rw")).strip().lower() in ("rw", "read-write", "readwrite") else "ro"
    return SandboxPolicy(
        workspace=os.path.abspath(cwd or os.getcwd()),
        backend=backend,
        workspace_mode=mode,
        egress=_strings(raw.get("egress", DEFAULT_EGRESS)),
        secrets=_strings(raw.get("secrets")),
        image=str(raw.get("image") or "python:3.12-slim"),
        runtime=raw.get("runtime") or None,
        timeout=int(raw.get("timeout") or 120),
        cpus=float(raw.get("cpus") or 2),
        memory=str(raw.get("memory") or "2g"),
    )
