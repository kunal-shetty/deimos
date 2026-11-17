"""
Sandbox backends: where `sandbox_run` commands execute.

  docker  A long-lived container per session with the project bind-mounted at
          /workspace, all capabilities dropped, no-new-privileges and a pid
          limit. With an empty egress list it gets --network none; otherwise it
          sits on an --internal Docker network whose only way out is the egress
          proxy sidecar. Set sandbox.runtime to "runsc" (gVisor) or a Kata
          runtime to give each sandbox its own kernel (Kata runs a microVM per
          container, Firecracker-backed when configured that way).
  e2b     A Firecracker microVM in E2B's cloud (needs `pip install e2b` and
          E2B_API_KEY). The project is uploaded once and files the command
          changes are copied back. The egress allowlist is enforced by E2B
          (deny_out all, allow_out the policy's hosts) with SDK 2.x.
  local   Plain subprocess on this machine. NOT isolated: it only scrubs the
          environment down to the allowed secrets and points HTTP(S)_PROXY at
          the egress proxy, which programs may ignore. Used when nothing else
          is available, and the permission system treats it as unsandboxed.

"auto" picks docker, then e2b, then local.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from sandbox.egress import EgressProxy, proxy_env
from sandbox.policy import SandboxPolicy

CONTAINER_WORKSPACE = "/workspace"
PROXY_PORT = 3128
SKIP_DIRS = {".git", ".deimos", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache",
             ".mypy_cache", "dist", "build", ".tox", "target"}
MAX_UPLOAD_BYTES = 200 * 1024 * 1024


@dataclass
class ExecResult:
    exit_code: int
    output: str
    backend: str
    timed_out: bool = False
    blocked_hosts: list[str] = field(default_factory=list)

    def to_text(self) -> str:
        out = self.output.strip()
        if self.timed_out:
            text = f"Error: command timed out (sandbox: {self.backend})\n{out}".rstrip()
        elif self.exit_code != 0:
            text = f"[exit {self.exit_code}]\n{out}" if out else f"[exit {self.exit_code}]"
        else:
            text = out or "(no output)"
        if self.blocked_hosts:
            text += ("\n\n[sandbox] Network access was blocked for: " + ", ".join(sorted(set(self.blocked_hosts)))
                     + ". Only hosts in sandbox.egress are reachable; ask the user to add one if it is needed.")
        return text


class Backend(ABC):
    name = "base"
    isolated = False

    def __init__(self, policy: SandboxPolicy):
        self.policy = policy

    @classmethod
    @abstractmethod
    def available(cls) -> tuple[bool, str]:
        ...

    @abstractmethod
    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        ...

    def close(self):
        pass

    def describe(self) -> str:
        return f"{self.name} ({'isolated' if self.isolated else 'NOT isolated'})"


# ── local ───────────────────────────────────────────────────────────────────

_BASE_ENV = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR", "TEMP", "TMP",
             "HOME", "USERPROFILE", "LANG", "LC_ALL", "TERM", "APPDATA", "LOCALAPPDATA",
             "PROGRAMDATA", "PROGRAMFILES", "PYTHONIOENCODING")


class LocalBackend(Backend):
    name = "local"
    isolated = False

    def __init__(self, policy: SandboxPolicy):
        super().__init__(policy)
        self._proxy: EgressProxy | None = None
        self._ro_copy: str | None = None

    @classmethod
    def available(cls) -> tuple[bool, str]:
        return True, "always available (not isolated)"

    def env(self) -> dict[str, str]:
        env = {k: os.environ[k] for k in _BASE_ENV if k in os.environ}
        env.update(self.policy.secret_env())
        if self.policy.network_enabled:
            if self._proxy is None:
                self._proxy = EgressProxy(self.policy.egress).start()
            env.update(proxy_env(self._proxy.url))
        else:
            # No allowlist: point everything at a proxy that refuses all hosts
            if self._proxy is None:
                self._proxy = EgressProxy(()).start()
            env.update(proxy_env(self._proxy.url))
        return env

    def _cwd(self) -> str:
        if self.policy.workspace_mode == "rw":
            return self.policy.workspace
        if self._ro_copy is None:
            self._ro_copy = tempfile.mkdtemp(prefix="deimos-ro-")
            shutil.copytree(self.policy.workspace, self._ro_copy, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(*SKIP_DIRS))
        return self._ro_copy

    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        timeout = timeout or self.policy.timeout
        before = len(self._proxy.events) if self._proxy else 0
        try:
            proc = subprocess.run(command, shell=True, cwd=self._cwd(), env=self.env(), capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=timeout)
            result = ExecResult(proc.returncode, (proc.stdout or "") + (proc.stderr or ""), self.name)
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            result = ExecResult(-1, out, self.name, timed_out=True)
        if self._proxy:
            result.blocked_hosts = [e.host for e in self._proxy.events[before:] if not e.allowed]
        return result

    def close(self):
        if self._proxy:
            self._proxy.stop()
            self._proxy = None
        if self._ro_copy:
            shutil.rmtree(self._ro_copy, ignore_errors=True)
            self._ro_copy = None


# ── docker ──────────────────────────────────────────────────────────────────

def _docker(*args, timeout: int = 60, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, check=check)


class DockerBackend(Backend):
    name = "docker"
    isolated = True

    def __init__(self, policy: SandboxPolicy, session_id: str | None = None):
        super().__init__(policy)
        self.id = session_id or uuid.uuid4().hex[:10]
        self.container = f"deimos-sbx-{self.id}"
        self.network = f"deimos-net-{self.id}"
        self.proxy = f"deimos-egress-{self.id}"
        self._started = False

    @classmethod
    def available(cls) -> tuple[bool, str]:
        if not shutil.which("docker"):
            return False, "docker is not installed"
        try:
            ok = _docker("info", "--format", "{{.ServerVersion}}", timeout=15).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        return (True, "docker daemon reachable") if ok else (False, "docker daemon is not running")

    # Command construction is separate from execution so it can be tested
    def proxy_commands(self) -> list[list[str]]:
        egress_py = str(Path(__file__).with_name("egress.py"))
        allow = [a for host in self.policy.egress for a in ("--allow", host)]
        return [
            ["network", "create", "--internal", self.network],
            ["run", "-d", "--rm", "--name", self.proxy, "--cap-drop", "ALL", "--security-opt",
             "no-new-privileges", "-v", f"{egress_py}:/egress.py:ro", "python:3.12-alpine",
             "python", "/egress.py", "--port", str(PROXY_PORT), *allow],
            ["network", "connect", self.network, self.proxy],
        ]

    def container_command(self) -> list[list[str]]:
        p = self.policy
        mount = f"{p.workspace}:{CONTAINER_WORKSPACE}" + (":ro" if p.workspace_mode == "ro" else "")
        cmd = ["run", "-d", "--rm", "--name", self.container,
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "512",
               "--cpus", str(p.cpus), "--memory", p.memory,
               "-v", mount, "-w", CONTAINER_WORKSPACE]
        if p.runtime:
            cmd += ["--runtime", p.runtime]
        if hasattr(os, "getuid"):
            cmd += ["--user", f"{os.getuid()}:{os.getgid()}"]
        if p.network_enabled:
            cmd += ["--network", self.network]
            proxy_url = f"http://{self.proxy}:{PROXY_PORT}"
            for k, v in proxy_env(proxy_url).items():
                cmd += ["-e", f"{k}={v}"]
        else:
            cmd += ["--network", "none"]
        for name in p.secret_env():
            cmd += ["-e", name]  # value comes from this process's environment, not the command line
        cmd += [p.image, "sleep", "infinity"]
        return [cmd]

    def _start(self):
        if self._started:
            return
        steps = (self.proxy_commands() if self.policy.network_enabled else []) + self.container_command()
        for step in steps:
            proc = _docker(*step, timeout=300)
            if proc.returncode != 0:
                self.close()
                raise RuntimeError(f"docker {' '.join(step[:2])} failed: {proc.stderr.strip()[-400:]}")
        self._started = True

    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        timeout = timeout or self.policy.timeout
        self._start()
        try:
            proc = _docker("exec", self.container, "sh", "-lc", command, timeout=timeout)
            result = ExecResult(proc.returncode, (proc.stdout or "") + (proc.stderr or ""), self.name)
        except subprocess.TimeoutExpired:
            _docker("restart", "-t", "0", self.container, timeout=60)
            return ExecResult(-1, "", self.name, timed_out=True)
        # The sidecar answers refused hosts with a 403 naming the host; tools like
        # curl and pip echo it, which is how a block shows up here.
        result.blocked_hosts = re.findall(r"Blocked by Deimos egress policy: ([\w.-]+)", result.output)
        return result

    def close(self):
        for args in (["rm", "-f", self.container], ["rm", "-f", self.proxy], ["network", "rm", self.network]):
            try:
                _docker(*args, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                pass
        self._started = False


# ── e2b ─────────────────────────────────────────────────────────────────────

class E2BBackend(Backend):
    name = "e2b"
    isolated = True
    REMOTE = "/home/user/workspace"

    def __init__(self, policy: SandboxPolicy):
        super().__init__(policy)
        self._sbx = None
        self._mark = 0.0

    @classmethod
    def available(cls) -> tuple[bool, str]:
        try:
            import e2b  # noqa: F401
        except ImportError:
            return False, "the e2b package is not installed (pip install e2b)"
        if not os.getenv("E2B_API_KEY"):
            return False, "E2B_API_KEY is not set"
        return True, "E2B API key found"

    def network_opts(self) -> dict | None:
        """E2B egress rules: deny everything, then allow the policy's hosts (wildcards supported)."""
        egress = list(self.policy.egress)
        if "*" in egress:
            return None  # unrestricted
        return {"deny_out": ["0.0.0.0/0"], **({"allow_out": egress} if egress else {})}

    def _start(self):
        if self._sbx is not None:
            return
        from e2b import Sandbox
        kwargs = {"timeout": max(300, self.policy.timeout * 4), "envs": self.policy.secret_env()}
        network = self.network_opts()
        if hasattr(Sandbox, "create"):  # SDK 2.x: egress allowlist enforced by E2B
            self._sbx = Sandbox.create(network=network, **kwargs) if network else Sandbox.create(**kwargs)
        else:  # SDK 1.x: network on/off only
            self._sbx = Sandbox(allow_internet_access=self.policy.network_enabled, **kwargs)
        self._upload()

    def _upload(self):
        buf = io.BytesIO()
        total = 0
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in _walk(self.policy.workspace):
                total += path.stat().st_size
                if total > MAX_UPLOAD_BYTES:
                    raise RuntimeError("project is too large to upload to E2B (over 200 MB)")
                zf.write(path, path.relative_to(self.policy.workspace).as_posix())
        self._sbx.files.write("/tmp/workspace.zip", buf.getvalue())
        self._sbx.commands.run(f"mkdir -p {self.REMOTE} && cd {self.REMOTE} && "
                               "python3 -m zipfile -e /tmp/workspace.zip . && touch /tmp/.deimos-mark")

    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        self._start()
        timeout = timeout or self.policy.timeout
        try:
            r = self._sbx.commands.run(command, cwd=self.REMOTE, timeout=timeout)
            code, out = r.exit_code, (r.stdout or "") + (r.stderr or "")
        except Exception as e:  # the SDK raises on non-zero exit
            if hasattr(e, "exit_code"):
                code, out = e.exit_code, (getattr(e, "stdout", "") or "") + (getattr(e, "stderr", "") or "")
            else:
                code, out = 1, f"E2B error: {e}"
        if self.policy.workspace_mode == "rw":
            self._sync_back()
        return ExecResult(code, out, self.name)

    def _sync_back(self):
        listing = self._sbx.commands.run(
            f"cd {self.REMOTE} && find . -type f -newer /tmp/.deimos-mark -not -path './.git/*'; "
            "touch /tmp/.deimos-mark")
        for rel in (listing.stdout or "").split():
            rel = rel[2:] if rel.startswith("./") else rel
            if not rel or rel.split("/")[0] in SKIP_DIRS:
                continue
            data = self._sbx.files.read(f"{self.REMOTE}/{rel}", format="bytes")
            target = Path(self.policy.workspace, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(bytes(data))

    def close(self):
        if self._sbx is not None:
            try:
                self._sbx.kill()
            except Exception:
                pass
            self._sbx = None


def _walk(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            yield Path(dirpath, name)


BACKEND_CLASSES = {"docker": DockerBackend, "e2b": E2BBackend, "local": LocalBackend}


def select_backend(policy: SandboxPolicy) -> Backend:
    """The configured backend, or for "auto" the most isolated one available."""
    if policy.backend != "auto":
        cls = BACKEND_CLASSES[policy.backend]
        ok, reason = cls.available()
        if not ok:
            raise RuntimeError(f"sandbox backend {policy.backend!r} is unavailable: {reason}")
        return cls(policy)
    for name in ("docker", "e2b"):
        if BACKEND_CLASSES[name].available()[0]:
            return BACKEND_CLASSES[name](policy)
    return LocalBackend(policy)


def availability() -> dict[str, tuple[bool, str]]:
    return {name: cls.available() for name, cls in BACKEND_CLASSES.items()}
