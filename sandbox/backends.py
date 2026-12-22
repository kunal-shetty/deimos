"""
Sandbox backends: where `sandbox_run` commands execute.

  docker  A long-lived container per session with the project bind-mounted at
          /workspace, all capabilities dropped, no-new-privileges and a pid
          limit. With an empty egress list it gets --network none; otherwise it
          sits on an --internal Docker network whose only way out is the egress
          proxy sidecar. The project's .git is read-only inside it, .deimos is
          hidden and .env files read as empty. Set sandbox.runtime to "runsc" (gVisor) or a Kata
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
import itertools
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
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
_ENV_TEMPLATES = (".example", ".sample", ".template", ".dist", ".defaults")


def is_env_file(name: str) -> bool:
    """A .env file with real values in it. Only secrets the policy names enter a sandbox."""
    name = name.lower()
    return (name == ".env" or name.startswith(".env.")) and not name.endswith(_ENV_TEMPLATES)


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
        else:  # a fresh copy each time, or commands would run against stale files
            shutil.rmtree(self._ro_copy, ignore_errors=True)
        shutil.copytree(self.policy.workspace, self._ro_copy, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(*SKIP_DIRS), ignore_dangling_symlinks=True)
        return self._ro_copy

    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        timeout = timeout or self.policy.timeout
        started = time.time()
        proc = subprocess.Popen(command, shell=True, cwd=self._cwd(), env=self.env(), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                errors="replace", start_new_session=os.name != "nt")
        try:
            out, err = proc.communicate(timeout=timeout)
            result = ExecResult(proc.returncode, (out or "") + (err or ""), self.name)
        except subprocess.TimeoutExpired as e:
            _kill_tree(proc)
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:  # a detached process still holds the pipes
                out, err = _text(e.stdout), _text(e.stderr)
            result = ExecResult(-1, (out or "") + (err or ""), self.name, timed_out=True)
        except BaseException:  # Ctrl+C: don't leave the command running
            _kill_tree(proc)
            raise
        if self._proxy:
            result.blocked_hosts = [e.host for e in self._proxy.blocked() if e.time >= started]
        return result

    def close(self):
        if self._proxy:
            self._proxy.stop()
            self._proxy = None
        if self._ro_copy:
            shutil.rmtree(self._ro_copy, ignore_errors=True)
            self._ro_copy = None


def _text(data) -> str:
    """Captured output from TimeoutExpired, which may be bytes, str or None."""
    return data.decode(errors="replace") if isinstance(data, bytes) else (data or "")


def _kill_tree(proc: subprocess.Popen):
    """Stop a shell and everything it started; killing only the shell leaves its children running."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    proc.kill()


# ── docker ──────────────────────────────────────────────────────────────────

LABEL = "deimos.sandbox"  # value: <host>/<platform>/<pid> of the Deimos process that owns it
ISOLATED_GATEWAY = ["-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated"]
_DEAD_CONTAINER = re.compile(r"^(Error response from daemon|Error): .*(No such container|is not running)", re.MULTILINE)


def _docker(*args, timeout: int = 60, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, check=check)


def _short_name(path: Path) -> str | None:
    """The 8.3 alias of a file on Windows (DEIMOS~1), if it has one."""
    if os.name != "nt":
        return None
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf)):
        return None
    name = os.path.basename(buf.value)
    return name if name.lower() != path.name.lower() else None


def _aliases(path: Path) -> list[str]:
    """
    Other names that reach `path` from inside a container. On a Windows or
    macOS host the shared folder ignores case, but a mount covers only the
    exact name, so `.GIT` would get around a read-only `.git`.
    """
    if not path.exists() or not path.with_name(path.name.upper()).exists():
        return []
    names = [n for n in (path.name, _short_name(path)) if n]
    spellings = {"".join(c) for n in names for c in itertools.product(*({c.lower(), c.upper()} for c in n))}
    return sorted(spellings - {path.name})


def _reap_orphans():
    """Remove containers and networks left by Deimos processes that died without cleaning up."""
    owner = _owner().rsplit("/", 1)[0]
    template = '{{.%s}}\t{{.Label "' + LABEL + '"}}'
    for listing, field_name, remove in ((["ps", "-a"], "Names", ["rm", "-f"]),
                                        (["network", "ls"], "Name", ["network", "rm"])):
        out = _docker(*listing, "--filter", f"label={LABEL}", "--format", template % field_name).stdout
        for line in out.splitlines():
            name, _, label = line.partition("\t")
            host, _, pid = label.rpartition("/")
            if host != owner or not pid.isdigit() or int(pid) == os.getpid():
                continue
            from agent.jobs import _alive  # slow to import, and rarely needed
            if not _alive(int(pid)):
                _docker(*remove, name)


def _owner() -> str:
    return f"{socket.gethostname()}/{sys.platform}/{os.getpid()}"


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
        self._lock = threading.Lock()  # parallel sub-agents share a backend
        self._log_mark = ""

    @classmethod
    def available(cls) -> tuple[bool, str]:
        if not shutil.which("docker"):
            return False, "docker is not installed"
        try:
            info = _docker("info", "--format", "{{.OSType}}", timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return False, "docker daemon is not running"
        if info.returncode != 0:
            return False, "docker daemon is not running"
        if info.stdout.strip() == "windows":
            return False, "docker is set to Windows containers; the sandbox needs Linux ones"
        return True, "docker daemon reachable"

    # Command construction is separate from execution so it can be tested
    def proxy_commands(self) -> list[list[str]]:
        egress_py = str(Path(__file__).with_name("egress.py"))
        allow = [a for host in self.policy.egress for a in ("--allow", host)]
        return [
            ["network", "create", "--internal", "--label", f"{LABEL}={_owner()}", *ISOLATED_GATEWAY, self.network],
            ["run", "-d", "--rm", "--name", self.proxy, "--label", f"{LABEL}={_owner()}",
             "--log-opt", "max-size=1m", "--cap-drop", "ALL", "--security-opt",
             "no-new-privileges", "-v", f"{egress_py}:/egress.py:ro", "python:3.12-alpine",
             "python", "/egress.py", "--port", str(PROXY_PORT), *allow],
            ["network", "connect", self.network, self.proxy],
        ]

    def protected_mounts(self) -> list[str]:
        """
        Mounts that keep the sandbox away from files that act on the host:
        Deimos's settings and hooks, git hooks and config, and .env secrets.
        """
        root = Path(self.policy.workspace)
        args = []
        deimos, git = root / ".deimos", root / ".git"
        if deimos.exists() or self.policy.workspace_mode == "rw":
            for name in [".deimos", *_aliases(deimos)]:
                args += ["--tmpfs", f"{CONTAINER_WORKSPACE}/{name}:ro"]
        if git.exists():
            args += ["-v", f"{git}:{CONTAINER_WORKSPACE}/.git:ro"]
            for name in _aliases(git):
                args += (["--tmpfs", f"{CONTAINER_WORKSPACE}/{name}:ro"] if git.is_dir()
                         else ["-v", f"/dev/null:{CONTAINER_WORKSPACE}/{name}:ro"])
        for path in _walk(str(root)):
            if is_env_file(path.name) and path.is_file():
                args += ["-v", f"/dev/null:{CONTAINER_WORKSPACE}/{path.relative_to(root).as_posix()}:ro"]
        return args

    def container_command(self) -> list[list[str]]:
        p = self.policy
        mount = f"{p.workspace}:{CONTAINER_WORKSPACE}" + (":ro" if p.workspace_mode == "ro" else "")
        cmd = ["run", "-d", "--rm", "--init", "--name", self.container, "--label", f"{LABEL}={_owner()}",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "512",
               "--cpus", str(p.cpus), "--memory", p.memory,
               "-v", mount, *self.protected_mounts(), "-w", CONTAINER_WORKSPACE]
        if p.runtime:
            cmd += ["--runtime", p.runtime]
        if hasattr(os, "getuid"):
            # That user has no home directory in the image, and pip and npm need one
            cmd += ["--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp"]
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
        with self._lock:
            if self._started:
                return
            _reap_orphans()
            if self.policy.workspace_mode == "rw":
                os.makedirs(os.path.join(self.policy.workspace, ".deimos"), exist_ok=True)
            steps = (self.proxy_commands() if self.policy.network_enabled else []) + self.container_command()
            try:
                for step in steps:
                    proc = _docker(*step, timeout=300)
                    if proc.returncode != 0 and ISOLATED_GATEWAY[1] in step:  # Docker before 28
                        proc = _docker(*[a for a in step if a not in ISOLATED_GATEWAY], timeout=300)
                    if proc.returncode != 0:
                        raise RuntimeError(f"docker {' '.join(step[:2])} failed: {proc.stderr.strip()[-400:]}")
                if self.policy.network_enabled:
                    self._wait_for_proxy()
            except BaseException:  # leave nothing behind, or the next start hits a name conflict
                self.close()
                raise
            self._started = True

    def _wait_for_proxy(self):
        for _ in range(50):
            if "egress proxy on" in _docker("logs", self.proxy).stdout:
                return
            time.sleep(0.2)
        raise RuntimeError("the egress proxy did not start")

    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        timeout = timeout or self.policy.timeout
        self._start()
        try:
            proc = self._exec(command, timeout)
            if proc.returncode != 0 and _DEAD_CONTAINER.search(proc.stderr):
                # Docker restarted or someone removed the container: the command never ran
                with self._lock:
                    if not self._running():
                        self.close()
                self._start()
                proc = self._exec(command, timeout)
            result = ExecResult(proc.returncode, (proc.stdout or "") + (proc.stderr or ""), self.name)
        except subprocess.TimeoutExpired as e:
            result = ExecResult(-1, _text(e.stdout) + _text(e.stderr), self.name, timed_out=True)
            self._restart()
        result.blocked_hosts = self._blocked_hosts()
        return result

    def _exec(self, command: str, timeout: int) -> subprocess.CompletedProcess:
        if hasattr(os, "getuid"):  # where pip puts programs when it can't write to the system
            command = f'PATH="$PATH:$HOME/.local/bin"\n{command}'
        # Not a login shell: /etc/profile would reset the PATH the image sets
        return _docker("exec", self.container, "sh", "-c", command, timeout=timeout)

    def _running(self) -> bool:
        return _docker("inspect", "-f", "{{.State.Running}}", self.container).stdout.strip() == "true"

    def _restart(self):
        """Stop everything a timed-out command left running; `docker exec` only loses its client."""
        try:
            if _docker("restart", "-t", "0", self.container, timeout=60).returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        self.close()  # start over on the next command

    def _blocked_hosts(self) -> list[str]:
        """Hosts the sidecar refused since the last call, from its log."""
        if not self.policy.network_enabled:
            return []
        since = ["--since", self._log_mark] if self._log_mark else []
        try:
            lines = _docker("logs", "-t", *since, self.proxy, timeout=30).stdout.splitlines()
        except (OSError, subprocess.TimeoutExpired):
            return []
        hosts = []
        with self._lock:
            mark = self._log_mark
            for line in lines:
                stamp, _, text = line.partition(" ")
                if stamp <= mark:
                    continue
                self._log_mark = max(self._log_mark, stamp)
                match = re.match(r"blocked \S+ ([\w.:-]+):\d+$", text)
                if match:
                    hosts.append(match.group(1))
        return hosts

    def close(self):
        for args in (["rm", "-f", self.container], ["rm", "-f", self.proxy], ["network", "rm", self.network]):
            try:
                _docker(*args, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                pass
        self._started = False
        self._log_mark = ""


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
        root = Path(self.policy.workspace).resolve()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in _walk(self.policy.workspace):
                if is_env_file(path.name):
                    continue
                if path.is_symlink() and root not in path.resolve().parents:
                    continue  # never upload what a link outside the project points to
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
        for rel in (listing.stdout or "").split("\n"):
            rel = rel[2:] if rel.startswith("./") else rel
            target = self._local_target(rel)
            if target is None:
                continue
            data = self._sbx.files.read(f"{self.REMOTE}/{rel}", format="bytes")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(bytes(data))

    def _local_target(self, rel: str) -> Path | None:
        """
        Where a file from the VM belongs locally, or None to leave it there. The
        VM picks the name, and `..\\x`, `C:x` or `.DEIMOS/settings.json` are
        ordinary Linux names that mean something else on Windows or macOS.
        """
        if not rel or rel.split("/")[0] in SKIP_DIRS:
            return None
        if os.name == "nt" and re.search(r'[\\:*?"<>|]', rel):
            return None
        root = Path(self.policy.workspace).resolve()
        target = (root / rel).resolve()
        if root not in target.parents:
            return None
        parts = [p.rstrip(". ").lower() for p in target.relative_to(root).parts]
        if {".git", ".deimos"} & set(parts) or is_env_file(parts[-1]):
            return None
        return target

    def close(self):
        if self._sbx is not None:
            try:
                self._sbx.kill()
            except Exception:
                pass
            self._sbx = None


def _walk(root: str):
    from tools.base import is_dir_link  # not at the top: it loads every tool
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not is_dir_link(os.path.join(dirpath, d))]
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
