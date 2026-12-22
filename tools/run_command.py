import locale
import os
import re
import signal
import subprocess
import tempfile
import time
from .base import BaseTool

TIMEOUT_SECONDS = 60         # default; "command_timeout" in settings changes it
MAX_TIMEOUT_SECONDS = 1800
MAX_OUTPUT_BYTES = 50_000_000  # a command that prints more than this is stopped

# Patterns that indicate a potentially destructive/irreversible command.
# Checked by agent/core.py BEFORE dispatching, so the user can confirm.
DANGEROUS_PATTERNS = [
    r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f",   # rm -rf, rm -fr, rm -Rf, etc.
    r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r",
    r"\brm\s+--recursive",
    r"\brm\s+(-\S+\s+)*-[a-z]*r[a-z]*\s+(-\S+\s+)*-[a-z]*f",  # rm -r -f
    r"\brm\s+(-\S+\s+)*-[a-z]*f[a-z]*\s+(-\S+\s+)*-[a-z]*r",
    r"\brm\s+(-\S+\s+)+-[a-z]*(r[a-z]*f|f[a-z]*r)",          # rm -v -rf
    r"\b(rmdir|rd|del|erase)\s+([^\s&|;]+\s+)*/s\b",         # Windows: whole trees
    r"\b(Remove-Item|ri|rm|del)\b[^&|;]*\s-Recurse\b",
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",  # fork bomb
    r"\bdd\s+if=",
    r"\bmkfs",
    r">\s*/dev/sd",
    r"\bchmod\s+-R\s+777\s+/",
    r"\bchown\s+-R.*\s+/",
    r"\bgit\s+push\s+.*(-f\b|--force)",
    r"\bgit\s+reset\s+--hard",
    r"\bgit\s+clean\s+-[a-zA-Z]*d[a-zA-Z]*f",  # git clean -df, -fdx, etc.
    r"\bgit\s+clean\s+-[a-zA-Z]*f[a-zA-Z]*d",
    r"\btruncate\s+-s\s*0",
    r"\bDROP\s+(TABLE|DATABASE)\b",
    r"\bsudo\s+rm\b",
    r">\s*/etc/",
]

_compiled_patterns = [re.compile(p, re.IGNORECASE) for p in DANGEROUS_PATTERNS]


def is_dangerous(command: str) -> bool:
    """Return True if the command matches a known destructive pattern."""
    return any(p.search(command) for p in _compiled_patterns)


def kill_tree(proc: subprocess.Popen):
    """Kill a process and everything it started (killing only the shell leaves the real program running)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                       capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # run_process gives it its own process group
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
    proc.wait()


def decode_output(data: bytes) -> str:
    """UTF-8 (what most tools print), else the system's own encoding."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode(locale.getpreferredencoding(False), errors="replace")
    return text.replace("\r\n", "\n")


def run_process(args, timeout: float, cwd=None, shell: bool = False) -> tuple[int | None, str, str]:
    """
    Run to completion and return (exit code, stdout, stderr); the code is None
    if it had to be stopped. Output goes to files, not pipes, so a background
    process that keeps them open can't block the call. There is no stdin.
    """
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(args, shell=shell, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                start_new_session=os.name != "nt")
        deadline = time.monotonic() + timeout
        code = None
        try:
            while code is None:
                left = deadline - time.monotonic()
                if left <= 0 or max(os.fstat(f.fileno()).st_size for f in (out, err)) > MAX_OUTPUT_BYTES:
                    break
                try:
                    code = proc.wait(timeout=min(left, 0.5))
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if code is None:  # timed out, printed too much, or Ctrl+C
                kill_tree(proc)
        texts = []
        for f in (out, err):
            f.seek(0)
            texts.append(decode_output(f.read(MAX_OUTPUT_BYTES)))
        return code, texts[0], texts[1]


def _timeout(requested) -> int:
    """The call's own timeout, else the one in settings, else the default; never above the maximum."""
    from settings import load_settings
    for value in (requested, load_settings().get("command_timeout")):
        try:
            if value is not None and int(value) > 0:
                return min(int(value), MAX_TIMEOUT_SECONDS)
        except (TypeError, ValueError):
            pass
    return TIMEOUT_SECONDS


class RunCommandTool(BaseTool):
    name = "run_command"
    description = (
        "Execute a shell command and return its stdout + stderr output. "
        "Use for running scripts, compilers, package managers (npm, pip, cargo), "
        "git operations, and any other terminal command. "
        "Destructive commands (rm -rf, force pushes, etc.) will prompt the user "
        "for confirmation before running. There is no stdin, and commands are stopped "
        "when their timeout is up: raise it for slow builds or test suites, and start "
        "servers in the background."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The shell command to execute.",
            },
            "cwd": {
                "type": "string",
                "description": "Working directory to run the command in (optional).",
            },
            "timeout": {
                "type": "integer",
                "description": f"Seconds to allow (optional, at most {MAX_TIMEOUT_SECONDS}).",
            },
        },
        "required": ["command"],
    }

    def run(self, command: str, cwd: str = None, timeout: int = None) -> str:
        try:
            seconds = _timeout(timeout)
            started = time.monotonic()
            code, out, err = run_process(command, seconds, cwd=cwd or None, shell=True)
            output = (out + err).strip()
            if code is None:
                # agent/verify.py recognises "Error: Command timed out"
                why = (f"timed out after {seconds}s" if time.monotonic() - started >= seconds
                       else "printed too much output")
                return f"Error: Command {why} and was stopped\n{output}".rstrip()
            if code != 0:
                return f"[exit {code}]\n{output}" if output else f"[exit {code}]"
            return output if output else "(no output)"
        except Exception as e:
            return f"Error running command: {e}"