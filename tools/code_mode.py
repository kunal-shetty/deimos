"""
Code mode: the agent writes one short Python script that calls several
tools, instead of a long series of separate JSON tool calls. Loops, filters
and joins happen in the script, and only what it prints comes back, which
saves many round trips and tokens on bulk work ("read these 20 files and
list the ones that import X").

The script runs in a separate Python process. Inside it, `tools.<name>(**args)`
sends a request to Deimos over the process's stdin/stdout and returns the
tool's result as a string. Every such call goes through the same permission
checks, guardrails, hooks and checkpoints as a direct tool call. The child
gets a scrubbed environment (no secrets) and a time limit.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading

from .base import BaseTool
from .run_command import kill_tree

TIMEOUT_SECONDS = 120
MAX_CALLS = 100
OUTPUT_LIMIT = 20000
BLOCKED = {"run_tool_script", "delegate", "best_of_n", "load_tools"}
_ENV_KEEP = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR", "TEMP", "TMP", "HOME",
             "USERPROFILE", "LANG", "LC_ALL")

# Requests start with a marker that is random per run: file content the script
# prints can't contain it, so it can't pass itself off as a tool call.
PRELUDE = r'''
import json as _json, sys as _sys
_out = _sys.stdout
_marker = "__MARKER__"   # not inline below: a traceback would print that line
class _ToolError(Exception):
    pass
class _Tools:
    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        def call(**kwargs):
            _out.write(_marker + _json.dumps({"tool": name, "args": kwargs}) + "\n")
            _out.flush()
            reply = _json.loads(_sys.stdin.readline() or '{"error": "Deimos closed the connection"}')
            if "error" in reply:
                raise _ToolError(reply["error"])
            return reply["result"]
        return call
tools = _Tools()
ToolError = _ToolError
del _Tools
'''


class RunToolScriptTool(BaseTool):
    name = "run_tool_script"
    kind = "exec"
    description = (
        "Code mode: run a short Python script that calls Deimos tools as functions, e.g. "
        "`for p in ['a.py', 'b.py']: print(p, 'TODO' in tools.read_file(path=p))`. "
        "Every tool is available as tools.<name>(**inputs) and returns its result string (failed "
        "calls return the error text; denied calls raise ToolError). Only what the script prints "
        "comes back to you, so use it for bulk or repetitive work over many files to save steps. "
        "Each tool call is permission-checked as usual."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python 3 source. Print the results you need."},
        },
        "required": ["code"],
    }

    def __init__(self, agent):
        self.agent = agent

    def run(self, code: str) -> str:
        marker = f"[deimos-rpc {secrets.token_hex(16)}] "
        fd, path = tempfile.mkstemp(prefix="deimos-script-", suffix=".py")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(PRELUDE.replace("__MARKER__", marker) + "\n" + code)
        env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
        env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
        proc = subprocess.Popen([sys.executable, "-I", path], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                env=env, cwd=os.getcwd(), bufsize=1, start_new_session=os.name != "nt")
        expired = threading.Event()
        timer = threading.Timer(TIMEOUT_SECONDS, lambda: (expired.set(), kill_tree(proc)))
        timer.start()
        output, calls = [], 0
        try:
            for line in proc.stdout:
                before, found, request = line.partition(marker)  # may follow print(..., end="")
                output.append(before)
                if not found:
                    continue
                calls += 1
                reply = self._handle(request, calls)
                try:
                    proc.stdin.write(json.dumps(reply) + "\n")
                    proc.stdin.flush()
                except OSError:
                    break
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                kill_tree(proc)
            try:
                os.remove(path)
            except OSError:
                pass
        text = "".join(output)
        if len(text) > OUTPUT_LIMIT:
            text = text[:OUTPUT_LIMIT] + f"\n[... output clipped at {OUTPUT_LIMIT} characters ...]"
        summary = f"[{calls} tool call(s)]"
        if expired.is_set():
            return f"Error: script stopped after {TIMEOUT_SECONDS}s {summary}\n{text}".rstrip()
        if proc.returncode != 0:
            return f"[exit {proc.returncode}] {summary}\n{text}".rstrip()
        return f"{summary}\n{text}".rstrip() if text.strip() else f"{summary} (script printed nothing)"

    def _handle(self, payload: str, calls: int) -> dict:
        try:
            req = json.loads(payload)
            name, args = str(req["tool"]), req.get("args") or {}
        except (ValueError, KeyError, TypeError):
            return {"error": "malformed tool request"}
        if calls > MAX_CALLS:
            return {"error": f"too many tool calls (limit {MAX_CALLS})"}
        if name in BLOCKED or self.agent.tools.get(name) is None:
            return {"error": f"tool {name!r} isn't available in scripts"}
        self.agent.ui.tool_call(name, args)
        result = self.agent._execute_tool(name, args)
        if result.startswith(("Denied", "User declined")):
            return {"error": result}
        return {"result": result}
