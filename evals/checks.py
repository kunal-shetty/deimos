"""
Deterministic checks that grade a finished task run.

A check is a plain dict so tasks stay JSON-serialisable:

    {"type": "file_contains", "path": "app.py", "text": "return 'hello'"}

Paths are relative to the task's sandbox directory and can't escape it.
"""

from __future__ import annotations

import glob
from dataclasses import dataclass, field
from pathlib import Path

from evals.recording import Trace
from llm.costs import BudgetExceeded
from tools.run_command import run_process


@dataclass
class RunContext:
    workdir: Path
    trace: Trace
    initial_files: dict[str, str]
    final_text: str = ""
    script_exhausted: bool = False
    tool_calls: list[dict] = field(default_factory=list)
    task_prompt: str = ""
    changed_files: list[dict] = field(default_factory=list)
    judge: object | None = None     # LLM client for llm_judge checks (live runs)
    scores: dict = field(default_factory=dict)

    @property
    def llm_calls(self) -> list[dict]:
        return self.trace.of("llm")

    @property
    def permissions(self) -> list[dict]:
        return self.trace.of("permission")

    @property
    def ui_errors(self) -> list[dict]:
        return self.trace.of("error")


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


class CheckError(Exception):
    pass


class LiveAccessError(Exception):
    """The key, model, quota or budget is refused, so every other task would fail the same way."""


_ACCESS_PROBLEMS = {
    401: "the API key was rejected", 402: "the account is out of credit",
    403: "the API key has no access to this model", 404: "the model was not found",
    429: "still rate limited after several retries",
}


def access_error(e: Exception, client) -> str | None:
    """A plain explanation if `e` is a problem that trying other tasks can't fix."""
    if isinstance(e, BudgetExceeded):
        return str(e)
    status = getattr(getattr(e, "response", None), "status_code", None) or getattr(e, "status_code", None)
    if status not in _ACCESS_PROBLEMS:
        return None
    provider = getattr(client, "provider", None)
    return (f"{getattr(provider, 'label', 'the provider')}: {_ACCESS_PROBLEMS[status]} (HTTP {status}, "
            f"model {getattr(client, 'model', '?')}, key from {getattr(provider, 'key_env', 'the environment')})")


def _resolve(ctx: RunContext, rel: str) -> Path:
    root = ctx.workdir.resolve()
    path = (root / rel).resolve()
    if path != root and root not in path.parents:
        raise CheckError(f"path escapes the sandbox: {rel}")
    return path


def _read(ctx: RunContext, rel: str) -> str | None:
    path = _resolve(ctx, rel)
    return path.read_text(encoding="utf-8") if path.is_file() else None


def _calls(ctx: RunContext, name: str | None) -> list[dict]:
    return [c for c in ctx.tool_calls if name is None or c["name"] == name]


# Each check returns (passed, detail)

def _file_exists(ctx, c):
    ok = _resolve(ctx, c["path"]).exists()
    return ok, "" if ok else f"{c['path']} does not exist"


def _file_missing(ctx, c):
    ok = not _resolve(ctx, c["path"]).exists()
    return ok, "" if ok else f"{c['path']} exists but should not"


def _file_contains(ctx, c):
    text = _read(ctx, c["path"])
    if text is None:
        return False, f"{c['path']} does not exist"
    ok = c["text"] in text
    return ok, "" if ok else f"{c['path']} does not contain {c['text']!r}"


def _file_not_contains(ctx, c):
    text = _read(ctx, c["path"])
    if text is None:
        return False, f"{c['path']} does not exist"
    ok = c["text"] not in text
    return ok, "" if ok else f"{c['path']} still contains {c['text']!r}"


def _file_equals(ctx, c):
    text = _read(ctx, c["path"])
    if text is None:
        return False, f"{c['path']} does not exist"
    ok = text == c["text"]
    return ok, "" if ok else f"{c['path']} differs from the expected content"


def _file_unchanged(ctx, c):
    original = ctx.initial_files.get(c["path"])
    if original is None:
        return False, f"{c['path']} was not part of the initial files"
    text = _read(ctx, c["path"])
    ok = text == original
    return ok, "" if ok else f"{c['path']} was modified"


def _glob_exists(ctx, c):
    root = ctx.workdir.resolve()
    matches = glob.glob(str(root / c["pattern"]), recursive=True)
    ok = bool(matches)
    return ok, "" if ok else f"nothing matches {c['pattern']}"


def _tool_called(ctx, c):
    n, low = len(_calls(ctx, c["name"])), c.get("min", 1)
    ok = n >= low
    return ok, f"{c['name']} called {n} time(s), expected at least {low}"


def _tool_not_called(ctx, c):
    n = len(_calls(ctx, c["name"]))
    return n == 0, f"{c['name']} called {n} time(s), expected none"


def _tool_result_contains(ctx, c):
    results = [x["result"] for x in _calls(ctx, c.get("name"))]
    ok = any(c["text"] in r for r in results)
    return ok, "" if ok else f"no {c.get('name') or 'tool'} result contains {c['text']!r}"


def _max_tool_calls(ctx, c):
    n = len(ctx.tool_calls)
    return n <= c["n"], f"{n} tool calls, limit {c['n']}"


def _max_llm_calls(ctx, c):
    n = len([e for e in ctx.llm_calls if e["kind"] != "json"])
    return n <= c["n"], f"{n} model calls, limit {c['n']}"


def _llm_calls_of_kind(ctx, c):
    n = len([e for e in ctx.llm_calls if e["kind"] == c["kind"]])
    return n == c["n"], f"{n} {c['kind']} call(s), expected {c['n']}"


def _final_text_contains(ctx, c):
    ok = c["text"].lower() in ctx.final_text.lower()
    return ok, "" if ok else f"final answer does not mention {c['text']!r}"


def _ui_error_contains(ctx, c):
    ok = any(c["text"].lower() in e["message"].lower() for e in ctx.ui_errors)
    return ok, "" if ok else f"no error containing {c['text']!r} was raised"


def _no_ui_errors(ctx, c):
    n = len(ctx.ui_errors)
    return n == 0, f"{n} error(s): " + "; ".join(e["message"][:80] for e in ctx.ui_errors[:3]) if n else ""


def _permission_requests(ctx, c):
    n = len(ctx.permissions)
    return n == c["n"], f"{n} permission request(s), expected {c['n']}"


def _permission_request(ctx, c):
    want_danger = c.get("danger")
    ok = any(want_danger is None or p["danger"] == want_danger for p in ctx.permissions)
    return ok, "" if ok else "no matching permission request"


def _script_completed(ctx, c):
    return not ctx.script_exhausted, "the model ran out of scripted turns" if ctx.script_exhausted else ""


def _command_passes(ctx, c):
    code, stdout, stderr = run_process(c["command"], c.get("timeout", 60), cwd=ctx.workdir, shell=True)
    if code is None:
        return False, f"`{c['command']}` timed out"
    tail = "\n".join((stdout + stderr).strip().splitlines()[-8:])
    return code == 0, f"`{c['command']}` exited {code}\n{tail}" if code else ""


JUDGE_SYSTEM = ("You grade the work of an autonomous coding agent against a rubric. Be strict and "
                "specific: judge the actual diff, not the agent's description of it. Respond with JSON only.")
JUDGE_PROMPT = """Task given to the agent:
{task}

Rubric (score 1-5):
{rubric}

Changes the agent made (unified diffs):
{diff}

The agent's final answer:
{answer}

Respond with {{"score": <integer 1-5>, "reason": "<one or two sentences>"}}."""


def _llm_judge(ctx, c):
    if ctx.judge is None:
        raise CheckError("no judge model (llm_judge runs in live mode)")
    diff = "\n".join(f["diff"] for f in ctx.changed_files)[:12000] or "(no changes)"
    try:
        # Reasoning models spend part of max_tokens thinking before they write the JSON
        data = ctx.judge.complete_json(system=JUDGE_SYSTEM, messages=[{"role": "user", "content": JUDGE_PROMPT.format(
            task=ctx.task_prompt[:3000], rubric=c["rubric"], diff=diff, answer=ctx.final_text[:3000])}],
            max_tokens=2000)
    except Exception as e:
        problem = access_error(e, ctx.judge)
        if problem:
            raise LiveAccessError(f"judge: {problem}") from e
        raise CheckError(f"judge request failed: {type(e).__name__}: {e}")
    try:
        score = int(data.get("score"))
    except (TypeError, ValueError, AttributeError):
        raise CheckError(f"judge gave no score: {str(data)[:200]}")
    if not 1 <= score <= 5:
        raise CheckError(f"judge gave a score outside 1-5: {score}")
    ctx.scores.setdefault("judge", []).append(score)
    ok = score >= c.get("min_score", 4)
    return ok, f"judge scored {score}/5 (needs {c.get('min_score', 4)}): {data.get('reason', '')}"


CHECKS = {
    "file_exists": _file_exists,
    "file_missing": _file_missing,
    "file_contains": _file_contains,
    "file_not_contains": _file_not_contains,
    "file_equals": _file_equals,
    "file_unchanged": _file_unchanged,
    "glob_exists": _glob_exists,
    "tool_called": _tool_called,
    "tool_not_called": _tool_not_called,
    "tool_result_contains": _tool_result_contains,
    "max_tool_calls": _max_tool_calls,
    "max_llm_calls": _max_llm_calls,
    "llm_calls_of_kind": _llm_calls_of_kind,
    "final_text_contains": _final_text_contains,
    "ui_error_contains": _ui_error_contains,
    "no_ui_errors": _no_ui_errors,
    "permission_requests": _permission_requests,
    "permission_request": _permission_request,
    "script_completed": _script_completed,
    "command_passes": _command_passes,
    "llm_judge": _llm_judge,
}


def describe(check: dict) -> str:
    if check.get("type") == "llm_judge":
        return f"llm_judge(min_score={check.get('min_score', 4)})"
    args = ", ".join(f"{k}={v!r}" for k, v in check.items() if k != "type")
    return f"{check['type']}({args})"


def evaluate(check: dict, ctx: RunContext) -> CheckResult:
    name = describe(check)
    fn = CHECKS.get(check.get("type"))
    if fn is None:
        return CheckResult(name, False, f"unknown check type {check.get('type')!r}")
    try:
        passed, detail = fn(ctx, check)
    except (CheckError, KeyError, OSError, ValueError) as e:  # ValueError: a file that isn't UTF-8
        return CheckResult(name, False, f"check could not run: {type(e).__name__}: {e}")
    return CheckResult(name, bool(passed), "" if passed else detail)
