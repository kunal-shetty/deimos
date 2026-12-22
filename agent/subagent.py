"""
Sub-agents: run independent tasks in parallel, each in a fresh context.

The main agent calls the `delegate` tool with a list of self-contained tasks.
Each runs in a SubAgent with its own conversation, the same tools (minus
`delegate`), the same permission mode and checkpoints, and reports back a
short summary. Up to `subagents.max_parallel` run at once.

Approval prompts from sub-agents are queued and shown one at a time on the
main thread. The first sub-agent to edit a file claims it; others are told
to leave it alone, so parallel edits never collide.
"""

from __future__ import annotations

import os
import queue
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from agent.context import MAX_TRUNCATIONS, TRUNCATED_NOTE, Context, bad_arguments
from agent.untrusted import failure_text
from tools.base import BaseTool

MAX_SUB_ITERATIONS = 20
SUB_CONTEXT_TOKENS = 60000

SUBAGENT_PROMPT = (
    "## You are a sub-agent\n"
    "The main Deimos agent gave you one task, which you are doing in parallel with other "
    "sub-agents working on other tasks. Do only your task, and don't change files outside its "
    "scope: another sub-agent may be editing them. You can't ask the user questions; make "
    "reasonable choices and note them. When you're done, reply with a short report: what you "
    "did, which files you changed, and anything left unresolved."
)


WORKTREE_PROMPT = (
    "## Your workspace\n"
    "You are working in your own git worktree, a private copy of the project at {path}. "
    "Relative paths and commands resolve there, and nobody else is editing it. When you "
    "finish, your changes are merged back into the main project automatically; don't commit."
)


@dataclass
class SubAgentReport:
    label: str
    task: str
    summary: str
    ok: bool = True
    worktree: object | None = None  # agent.worktree.Worktree when isolated


class FileClaims:
    """The first sub-agent to edit a file owns it for the rest of the delegation."""

    def __init__(self):
        self._owners: dict[str, str] = {}
        self._lock = threading.Lock()

    def claim(self, path: str, owner: str) -> str | None:
        """Claim `path` for `owner`. Returns the other owner if someone else has it."""
        import os
        key = os.path.normcase(os.path.abspath(path))
        with self._lock:
            current = self._owners.setdefault(key, owner)
        return None if current == owner else current


class PromptBroker:
    """Runs UI prompts requested by worker threads on the main thread, one at a time."""

    def __init__(self):
        self._requests: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._closed = False

    def ask(self, fn, *args, **kwargs):
        """Called from a worker: block until the main thread has run fn(*args, **kwargs)."""
        done, box = threading.Event(), {}
        with self._lock:
            if self._closed:
                raise RuntimeError("interrupted by the user")
            self._requests.put((fn, args, kwargs, box, done))
        done.wait()
        if "error" in box:
            raise box["error"]
        return box["value"]

    def close(self):
        """Stop answering: fail waiting prompts and later ones, so no worker blocks forever."""
        with self._lock:
            self._closed = True
            while not self._requests.empty():
                *_, box, done = self._requests.get_nowait()
                box["error"] = RuntimeError("interrupted by the user")
                done.set()

    def serve(self, futures, before=None, after=None):
        """Called on the main thread: answer prompts until every future is done."""
        while not all(f.done() for f in futures):
            try:
                fn, args, kwargs, box, done = self._requests.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                if before:
                    before()
                box["value"] = fn(*args, **kwargs)
            except BaseException as e:  # hand Ctrl+C and errors back to the worker
                box["error"] = e
            finally:
                done.set()  # first: `after` may raise (Ctrl+C) and the worker is waiting
                if after:
                    after()


class SubAgentUI:
    """A sub-agent's view of the terminal: compact, prefixed lines and brokered prompts."""

    def __init__(self, ui, label: str, broker: PromptBroker, lock: threading.Lock):
        self.ui = ui
        self.label = label
        self.broker = broker
        self.lock = lock
        self.verbose = False

    def _line(self, text: str):
        import sys
        with self.lock:
            sys.stdout.write(f"\r\033[K{text}\n")
            sys.stdout.flush()

    def tool_call(self, name: str, inputs: dict):
        from ui.terminal import ACCENT_DIM, BOLD, GREY, RESET, _fit, _term_width, tool_label, tool_summary
        room = max(10, _term_width() - len(self.label) - len(tool_label(name)) - 12)
        self._line(f"  {ACCENT_DIM}[{self.label}]{RESET} {BOLD}{tool_label(name)}{RESET}"
                   f"{GREY}({_fit(tool_summary(name, inputs), room, pad=False)}){RESET}")

    def tool_result(self, result: str):
        from ui.terminal import _FAIL_PREFIXES, ACCENT_DIM, FAINT, RED, RESET, _fit, _term_width
        if result.startswith(_FAIL_PREFIXES):
            first = (result.strip().splitlines() or [""])[0]
            self._line(f"  {ACCENT_DIM}[{self.label}]{RESET} {FAINT}⎿{RESET} {RED}{_fit(first, _term_width() - 20, pad=False)}{RESET}")

    def show_change(self, change, max_lines: int = 20):
        from ui.terminal import ACCENT_DIM, FAINT, RESET, diff_headline
        self._line(f"  {ACCENT_DIM}[{self.label}]{RESET} {FAINT}⎿{RESET} {diff_headline(change)}")

    def ask_permission(self, title, detail=None, change=None, danger=False, always_label=None, question=None):
        return self.broker.ask(self.ui.ask_permission, f"[{self.label}] {title}", detail, change=change,
                               danger=danger, always_label=always_label, question=question)

    def info(self, message: str):
        from ui.terminal import ACCENT_DIM, GREY, RESET
        self._line(f"  {ACCENT_DIM}[{self.label}]{RESET} {GREY}{message}{RESET}")

    error = info

    def tool_running(self, name: str):
        pass

    def _stop_spinner(self):
        pass


ORCHESTRATION_TOOLS = {"delegate", "best_of_n"}


class SubAgent:
    def __init__(self, parent, label: str, task: str, ui: SubAgentUI, stop: threading.Event, llm,
                 worktree=None):
        self.parent = parent
        self.label = label
        self.task = task
        self.ui = ui
        self.stop = stop
        self.llm = llm
        self.worktree = worktree

    def _report(self, summary: str, ok: bool = True) -> SubAgentReport:
        return SubAgentReport(self.label, self.task, summary, ok=ok, worktree=self.worktree)

    def run(self) -> SubAgentReport:
        from agent.worktree import WORKTREE_UNSAFE_TOOLS

        prompt = self.parent.ctx.system_prompt + "\n\n" + SUBAGENT_PROMPT
        blocked = set(ORCHESTRATION_TOOLS)
        if self.worktree is not None:
            prompt += "\n\n" + WORKTREE_PROMPT.format(path=self.worktree.path)
            blocked |= WORKTREE_UNSAFE_TOOLS
        ctx = Context(prompt)
        ctx.add_user(self.task)
        schemas = [s for s in self.parent.tools.all_schemas() if s["name"] not in blocked]
        last_text = ""
        truncations = 0
        try:
            for _ in range(MAX_SUB_ITERATIONS):
                if self.stop.is_set():
                    return self._report("Stopped before finishing. " + last_text, ok=False)
                if ctx.truncate(limit_tokens=SUB_CONTEXT_TOKENS):
                    # the task was the first message, so it is the first thing trimmed
                    ctx.set_transient("task", f"## Your task (older messages were trimmed)\n{self.task}")
                response = self.llm.complete(system=ctx.system_prompt, messages=ctx.messages, tools=schemas)
                ctx.add_assistant(response["raw_content"])
                last_text = response["text"] or last_text
                truncations = truncations + 1 if response.get("truncated") else 0
                if 0 < truncations <= MAX_TRUNCATIONS:
                    ctx.add_user(TRUNCATED_NOTE)
                    continue
                if not response["tool_calls"]:
                    return self._report(last_text.strip() or "(no report)")
                for call in response["tool_calls"]:
                    self.ui.tool_call(call["name"], call["inputs"])
                    if call["name"] in blocked:
                        result = f"Error: {call['name']} isn't available to sub-agents."
                    elif bad_arguments(call):
                        result = bad_arguments(call)
                    elif self.worktree is not None:
                        inputs = self.worktree.rebase_inputs(call["name"], call["inputs"])
                        result = self.parent._execute_tool(call["name"], inputs, ui=self.ui, owner=self.label,
                                                           isolated=True)
                        tool = self.parent.tools.get(call["name"])
                        if tool is not None and tool.kind == "edit" and not result.startswith(("Error", "Denied", "User")):
                            self.worktree.touched.update(os.path.abspath(p) for p in tool.target_paths(**inputs))
                    else:
                        result = self.parent._execute_tool(call["name"], call["inputs"], ui=self.ui, owner=self.label)
                    self.ui.tool_result(failure_text(result))
                    ctx.add_tool_result(call["id"], result)
        except KeyboardInterrupt:  # Ctrl+C at one of this worker's prompts stops them all
            self.stop.set()
            return self._report("Stopped by the user. " + last_text, ok=False)
        except Exception as e:
            return self._report(f"Failed: {e}. Last progress: {last_text}", ok=False)
        return self._report(f"Stopped after {MAX_SUB_ITERATIONS} steps without finishing. Last progress: {last_text}",
                            ok=False)


def worktrees_available(parent=None) -> bool:
    """Worktrees need a git repo with a commit, with Deimos running at its top directory."""
    import os
    from agent.worktree import repo_root
    from settings import load_settings
    if not load_settings()["subagents"].get("worktrees", True):
        return False
    root = repo_root()
    return bool(root) and os.path.normcase(root) == os.path.normcase(os.path.abspath(os.getcwd()))


def run_subagents(parent, tasks: list[dict], max_parallel: int, worktrees: bool | None = None,
                  merge: bool = True) -> list[SubAgentReport]:
    """
    Run tasks in parallel sub-agents, serving their prompts on this (the main)
    thread. With worktrees, each works in its own checkout; with merge, their
    patches are applied to the main tree afterwards (otherwise the caller
    gets the worktrees on the reports and must remove them).
    """
    from llm.providers import create_client
    from agent.worktree import Worktree, WorktreeError, capture_tree

    broker, stop, lock = PromptBroker(), threading.Event(), threading.Lock()
    labels = _labels(tasks)
    parent.claims = FileClaims()
    provider = getattr(getattr(parent.llm, "provider", None), "name", None)
    clients = [create_client(model=parent.llm.model, provider=provider) for _ in tasks]

    if worktrees is None:
        worktrees = worktrees_available(parent)
    trees: list = [None] * len(tasks)
    if worktrees:
        import os
        try:
            base = capture_tree(os.getcwd())
            for i, label in enumerate(labels):  # one by one, so a failure can remove the earlier ones
                trees[i] = Worktree.create(os.getcwd(), label, base=base)
            for wt in trees:
                parent.permissions.guardrails.add_alias(wt.path)
        except (WorktreeError, OSError, subprocess.SubprocessError) as e:
            _discard(parent, trees)
            trees = [None] * len(tasks)
            parent.ui.info(f"Couldn't create worktrees ({e}); sub-agents will share the working tree.")
        except BaseException:
            _discard(parent, trees)
            raise

    agents = [
        SubAgent(parent, label, str(t["task"]), SubAgentUI(parent.ui, label, broker, lock), stop, client, wt)
        for label, t, client, wt in zip(labels, tasks, clients, trees)
    ]
    reports: list[SubAgentReport] = []
    try:
        futures = _run_all(parent, agents, clients, broker, stop, max_parallel)
        for agent, future in zip(agents, futures):
            if future.cancelled():
                reports.append(agent._report("Cancelled before it started.", ok=False))
            else:
                reports.append(future.result())
        if merge:
            for report in reports:
                merge_report(parent, report)
    except BaseException:  # e.g. a second Ctrl+C: leave no worktrees behind, except ones already handled
        handled = {r.label for r in reports if r.worktree is None}
        _discard(parent, [a.worktree for a in agents if a.label not in handled])
        raise
    return reports


def _run_all(parent, agents: list[SubAgent], clients: list, broker: PromptBroker, stop: threading.Event,
             max_parallel: int) -> list:
    """Run every sub-agent to the end, answering their prompts here. Returns their futures, all done."""
    message = f"Running {len(agents)} sub-agent{'s' if len(agents) != 1 else ''}"
    parent.ui.thinking(message)
    pool = ThreadPoolExecutor(max_workers=max(1, min(max_parallel, len(agents))))
    futures = [pool.submit(a.run) for a in agents]
    try:
        broker.serve(futures, before=parent.ui._stop_spinner, after=lambda: parent.ui.thinking(message))
    except KeyboardInterrupt:
        stop.set()
        parent.ui.info("Stopping sub-agents after their current step...")
        for f in futures:
            f.cancel()
    finally:
        broker.close()
        pool.shutdown(wait=True)
        parent.ui._stop_spinner()
        parent.claims = None
        for client in clients:  # count sub-agent usage in the session totals
            parent.llm.total_input_tokens += client.total_input_tokens
            parent.llm.total_output_tokens += client.total_output_tokens
    return futures


def _discard(parent, trees: list):
    for wt in trees:
        if wt is not None:
            parent.permissions.guardrails.remove_alias(wt.path)
            wt.remove()


def merge_report(parent, report: SubAgentReport, apply: bool = True):
    """Apply a worker's worktree patch to the main tree (if asked), then clean the worktree up."""
    wt = report.worktree
    if wt is None:
        return
    keep = False
    if apply:
        changed = []
        try:
            changed = [os.path.abspath(os.path.join(wt.main_root, p)) for p in wt.changed_files()]
            if changed:  # as before any edit: /undo, rollback and the test-gaming check need the originals
                parent.checkpoints.snapshot(changed)
                parent._snapshot_before("delegate", {}, every_call=False)
            ok, detail = wt.apply_to_main()
        except Exception as e:
            ok, detail = False, str(e)
        if ok:
            report.summary += f"\n\n[Merged from worktree: {detail}]"
            with parent._edits_lock:
                parent._turn_edits.update(changed)
                parent._unverified.update(changed)
        else:
            keep = True
            report.ok = False
            report.summary += (f"\n\n[Could not merge this worker's changes: {detail}. They are left in "
                               f"{wt.path} for you to inspect.]")
    parent.permissions.guardrails.remove_alias(wt.path)
    if not keep:
        wt.remove()
    report.worktree = None


def _labels(tasks: list[dict]) -> list[str]:
    labels, seen = [], set()
    for i, t in enumerate(tasks, 1):
        label = str(t.get("id") or f"t{i}")[:12]
        while label in seen:
            label += "'"
        seen.add(label)
        labels.append(label)
    return labels


class DelegateTool(BaseTool):
    name = "delegate"
    kind = "read"  # it only orchestrates; each sub-agent's own tool calls are permission-checked
    description = (
        "Run independent tasks in parallel, each in a fresh sub-agent with its own context and "
        "the same tools. Use it when two or more pieces of work don't depend on each other and "
        "touch different files (e.g. separate plan steps, implementing unrelated modules, "
        "investigating several areas). Give each task complete, self-contained instructions: the "
        "sub-agent sees none of this conversation. Returns each sub-agent's report. Don't use it "
        "for a single task or for steps that must happen in order."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "tasks": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Short label, e.g. a plan step id like s2."},
                        "task": {"type": "string", "description": "Full instructions for the sub-agent."},
                    },
                    "required": ["task"],
                },
            },
        },
        "required": ["tasks"],
    }

    def __init__(self, agent):
        self.agent = agent

    def run(self, tasks: list) -> str:
        return self.agent.delegate(tasks)
