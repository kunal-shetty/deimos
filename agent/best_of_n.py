"""
Best-of-N: run the same task N times in parallel worktrees, keep the attempt
whose checks pass.

Each attempt is a sub-agent in its own git worktree (see worktree.py), told
it is one of N independent tries. When they finish, Deimos runs the
project's verification commands inside every worktree and checks edited
tests for gaming, then ranks attempts by:

  1. all checks passed
  2. number of checks passed
  3. fewest test-quality problems
  4. smallest change (fewer changed lines)

Only the winner's patch is applied to the main tree; the others are thrown
away.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field

from tools.base import BaseTool

MAX_N = 5
APPROACH_HINTS = (
    "Take the most straightforward approach.",
    "Before changing code, read the surrounding code and tests carefully; prefer the smallest correct change.",
    "Consider an alternative design to the obvious one if it is cleaner or more robust.",
    "Focus on edge cases and error handling as you implement it.",
    "Write or update tests first, then make them pass.",
)


@dataclass
class Attempt:
    label: str
    report: object
    checks: list[tuple[str, bool]] = field(default_factory=list)
    quality: list = field(default_factory=list)
    changed_lines: int = 0
    files: list[str] = field(default_factory=list)

    @property
    def passed(self) -> int:
        return sum(ok for _, ok in self.checks)

    @property
    def all_passed(self) -> bool:
        return bool(self.files) and all(ok for _, ok in self.checks)

    def score(self) -> tuple:
        return (bool(self.files), self.all_passed, self.passed, -len(self.quality), -self.changed_lines)


def _changed_lines(wt) -> int:
    try:
        out = subprocess.run(["git", "diff", "--cached", "--numstat", wt.base], cwd=wt.path,
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    total = 0
    for line in out.splitlines():
        added, removed, *_ = line.split("\t") + ["", ""]
        total += int(added) if added.isdigit() else 0
        total += int(removed) if removed.isdigit() else 0
    return total


def _original(wt, rel: str) -> str | None:
    proc = subprocess.run(["git", "show", f"{wt.base}:{rel}"], cwd=wt.path, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    return proc.stdout if proc.returncode == 0 else None


def evaluate_attempt(parent, attempt: Attempt, commands: list[str] | None = None):
    from agent.test_quality import analyze_file, is_test_file
    from agent.verify import check_passed, detect_commands, detect_lint_commands

    wt = attempt.report.worktree
    if wt is None:
        return
    wt.seal()  # what the checks write (reports, caches) isn't part of the attempt
    attempt.files = wt.changed_files()
    attempt.changed_lines = _changed_lines(wt)
    if not attempt.files:
        return
    if commands is None:
        commands = parent.hooks.verify_commands() or (detect_commands(wt.path) + detect_lint_commands(wt.path))
    for command in commands:
        result = parent._execute_tool("run_command", {"command": command, "cwd": wt.path}, isolated=True)
        attempt.checks.append((command, check_passed(command, result)))
    for rel in attempt.files:
        if is_test_file(rel):
            attempt.quality += analyze_file(os.path.join(wt.path, rel), _original(wt, rel))


def run_best_of_n(parent, task: str, n: int = 3) -> str:
    from agent.subagent import merge_report, run_subagents, worktrees_available

    n = max(2, min(int(n or 3), MAX_N))
    if not worktrees_available(parent):
        return ("Error: best_of_n needs a git repository with at least one commit, with Deimos started "
                "at its top directory, and subagents.worktrees enabled.")
    tasks = [{"id": f"try{i + 1}",
              "task": f"{task}\n\n(You are attempt {i + 1} of {n}, each working independently in its own "
                      f"copy of the project. {APPROACH_HINTS[i % len(APPROACH_HINTS)]} Make sure the "
                      "project's tests pass when you're done.)"}
             for i in range(n)]
    parent.hooks.ensure_trust()
    from settings import load_settings
    max_parallel = int(load_settings()["subagents"].get("max_parallel", 2))
    reports = run_subagents(parent, tasks, max(max_parallel, n), worktrees=True, merge=False)
    if not any(r.worktree for r in reports):
        return "Error: could not create worktrees for the attempts.\n\n" + "\n".join(r.summary for r in reports)

    try:
        return _keep_best(parent, reports)
    finally:  # Ctrl+C while checking: don't leave worktrees behind
        for report in reports:
            merge_report(parent, report, apply=False)


def _keep_best(parent, reports: list) -> str:
    """Check every attempt, merge the winner and describe the result."""
    from agent.subagent import merge_report

    attempts = [Attempt(r.label, r) for r in reports]
    parent.ui.info(f"Checking {len(attempts)} attempts...")
    for attempt in attempts:
        try:
            evaluate_attempt(parent, attempt)
        except Exception as e:
            attempt.checks.append((f"evaluation error: {e}", False))

    ranked = sorted(attempts, key=lambda a: a.score(), reverse=True)
    winner = ranked[0] if ranked[0].files else None
    lines = ["| attempt | checks passed | test problems | changed lines | files |", "|---|---|---|---|---|"]
    for a in attempts:
        mark = " (kept)" if a is winner else ""
        checks = f"{a.passed}/{len(a.checks)}" if a.checks else ("no changes" if not a.files else "none run")
        lines.append(f"| {a.label}{mark} | {checks} | {len(a.quality)} | {a.changed_lines} | {len(a.files)} |")

    for a in attempts:
        merge_report(parent, a.report, apply=a is winner)

    if winner is None:
        return "None of the attempts changed anything.\n\n" + "\n".join(lines)
    verdict = ("no checks were run, so nothing confirms it works" if not winner.checks
               else "all checks passed" if winner.all_passed
               else "no attempt passed every check; kept the one that passed the most")
    failed = [c for c, ok in winner.checks if not ok]
    return (f"Kept {winner.label}: {verdict}.\n\n" + "\n".join(lines)
            + (f"\n\nStill failing in the kept attempt: {', '.join(failed)}" if failed else "")
            + f"\n\n## {winner.label} report\n{winner.report.summary}")


class BestOfNTool(BaseTool):
    name = "best_of_n"
    kind = "read"  # orchestration only; each attempt's tool calls are permission-checked
    description = (
        "Run the same coding task as N independent attempts in parallel (each in its own git "
        "worktree), run the project's tests in each, and keep only the attempt whose checks pass. "
        "Use it for tricky bugs or features where the first approach might not work. Give complete "
        "instructions: the attempts see none of this conversation. Needs a git repository."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "Full, self-contained instructions for each attempt."},
            "n": {"type": "integer", "minimum": 2, "maximum": MAX_N, "description": "Number of attempts (default 3)."},
        },
        "required": ["task"],
    }

    def __init__(self, agent):
        self.agent = agent

    def run(self, task: str, n: int = 3) -> str:
        return run_best_of_n(self.agent, task, n)
