import json
import os
import re
import subprocess
import threading
import time

import requests
from config import MAX_ITERATIONS, DASHBOARD_HOST, DASHBOARD_PORT
from agent.best_of_n import BestOfNTool
from agent.checkpoints import CheckpointStore
from agent.context import MAX_TRUNCATIONS, TRUNCATED_NOTE, Context, bad_arguments
from agent.hooks import HookRunner
from agent.instructions import load_instructions
from agent.permissions import Permissions
from agent.snapshots import Snapshot, SnapshotError, WorkspaceSnapshots
from agent.subagent import DelegateTool, FileClaims, run_subagents
from agent.test_quality import analyze_file, gaming_message, is_test_file
from agent.tracing import Tracer
from memory.procedural import get_store as get_procedures
from agent.untrusted import (SYSTEM_RULE as UNTRUSTED_RULE, failure_text, is_untrusted, source_of,
                             wrap as wrap_untrusted, wrap_failure)
from agent.verify import (check_passed, detect_commands, detect_lint_commands, failure_message, needs_verification,
                          timed_out)
from agent.planner import Planner, StepStatus, AnalysisResult
from llm.client import LLMClient
from llm.costs import METER, BudgetExceeded
from settings import load_settings
from tools.base import FileChange
from tools.code_mode import RunToolScriptTool
from tools.registry import ToolRegistry
from ui.terminal import TerminalUI
from memory.manager import MemoryManager

def _display_path(path: str) -> str:
    """Path relative to the working directory when it's inside it, else absolute."""
    try:
        rel = os.path.relpath(path)
    except ValueError:  # another drive on Windows
        return path
    return path if rel.startswith("..") else rel


GIT_STATUS_LINES = 30

SESSION_SUMMARY_KEY = "session_summary"
SESSION_SUMMARY_HEADER = (
    "## Earlier in this session\n"
    "Older messages were trimmed to fit the context window. Summary of them:\n"
)
CURRENT_REQUEST_KEY = "current_request"
CURRENT_REQUEST_CHARS = 8000


class Agent:
    """
    The core Deimos agent loop.
    think → act → observe → repeat until task complete.

    Plan mode: for multi-step tasks, a Planner proposes a short plan and
    persists it under .deimos/plans/ before any tool runs. The agent then
    waits for the user's next input as confirmation (any message proceeds;
    /plan-reject cancels) before executing.
    """

    def __init__(self, ui: TerminalUI, llm: LLMClient, tools: ToolRegistry,
                 system_prompt: str, memory: MemoryManager, plan_mode: bool = True,
                 permissions: Permissions | None = None):
        self.ui = ui
        self.llm = llm
        self.tools = tools
        self.memory = memory
        self.plan_mode = plan_mode
        self.planner = Planner(llm_client=llm)
        self.permissions = permissions or Permissions(ui, mode=load_settings()["permission_mode"])
        self.checkpoints = CheckpointStore()
        self.snapshots = WorkspaceSnapshots()
        self._snapshots_ok: bool | None = None  # checked lazily on first use
        self._turn_snapshot: Snapshot | None = None
        self._rolled_back = False
        self._turn_label = ""
        self._turn_request: dict | None = None  # this turn's user message in the history
        self._check_timed_out = False
        self._quality_flagged = self._quality_warned = False
        self.on_iteration = None  # callback after each model step (background jobs)
        self._turn_failures: list[str] = []
        self._gave_up = False
        self.budget_stop: str | None = None  # why the last request stopped early, if a budget ran out
        self.hooks = HookRunner(ui)
        self.claims: FileClaims | None = None  # set while sub-agents are running
        self._turn_edits: set[str] = set()     # files edited this turn (hooks)
        self._unverified: set[str] = set()     # edited since the last passing check
        self._edits_lock = threading.Lock()
        self._verify_attempts = self._stop_retries = 0
        self.tools.register(DelegateTool(self))
        self.tools.register(BestOfNTool(self))
        self.tools.register(RunToolScriptTool(self))

        self._pending_plan = None  # Plan awaiting confirmation
        self._pending_task = None  # the original task text, replayed on confirm
        self.active_plan = None    # Currently executing workflow
        self.waiting_for_clarification = False
        self._clarification_questions = []
        self._clarification_task = None

        settings = load_settings()
        self.tracer = Tracer(enabled=bool((settings.get("tracing") or {}).get("enabled", True)))
        memory_block = memory.build_memory_context()
        enriched_system = system_prompt
        if (settings.get("untrusted") or {}).get("wrap", True):
            enriched_system += f"\n\n{UNTRUSTED_RULE}"
        if memory_block:
            enriched_system += f"\n\n{memory_block}"
            ui.memory_loaded()

        self.ctx = Context(enriched_system)
        self.reload_instructions()

        resumed_messages = memory.load_resumed_messages()
        for msg in resumed_messages:
            if msg["role"] == "user":
                self.ctx.add_user(msg["content"])
            else:
                self.ctx.add_assistant(msg["content"])
        if resumed_messages:
            ui.conversation_resumed(len(resumed_messages))

    # ── Plan mode entry point ────────────────────────────────────────────────

    def handle_input(self, user_input: str):
        """
        Top-level entry point from main.py. Routes between clarification,
        plan confirmation, and normal execution.
        """
        try:
            with METER.task():  # planning counts toward the request's budget too
                self._handle_input(user_input)
        except BudgetExceeded as e:
            self._stop_for_budget(e)

    def _handle_input(self, user_input: str):
        if self.waiting_for_clarification:
            # User is answering a clarification question: combine it with the
            # original request so neither the planner nor the agent loses it.
            questions = "\n".join(f"- {q}" for q in self._clarification_questions)
            user_input = (
                f"{self._clarification_task}\n\n"
                f"Clarifying questions asked:\n{questions}\n\n"
                f"User's answer: {user_input}"
            )
            self.waiting_for_clarification = False
            self._clarification_questions = []
            self._clarification_task = None
            # Fall through to the planner to see if we can now proceed

        if self._pending_plan is not None:
            self._resolve_pending_plan(user_input)
            return

        if self.plan_mode:
            self.ui.thinking()
            analysis = self.planner.maybe_plan(user_input)

            if analysis.decision == AnalysisResult.CLARIFY:
                self.waiting_for_clarification = True
                self._clarification_task = user_input
                self._clarification_questions = analysis.questions or ["Could you provide more details?"]
                self.ui.agent_response(
                    "I need a bit more information before I can plan this effectively:\n\n" +
                    "\n".join(f"- {q}" for q in self._clarification_questions)
                )
                return

            if analysis.decision == AnalysisResult.PLAN and analysis.plan:
                plan = analysis.plan
                self.planner.save(plan, cwd=None)
                self._pending_plan = plan
                self._pending_task = user_input
                self.ui.print_plan(plan)
                return

            # Decision is EXECUTE or PLAN failed to generate a plan -> proceed to run

        self.run(user_input)

    def _resolve_pending_plan(self, user_input: str):
        if user_input.strip().lower() in ("/plan-reject", "/reject"):
            self.planner.update_status(self._pending_plan, "rejected")
            self.ui.plan_rejected()
            self._pending_plan = None
            self._pending_task = None
            return

        # Any other input confirms the plan and proceeds with the original task
        self.planner.update_status(self._pending_plan, "confirmed")
        self.ui.plan_confirmed()
        task = self._pending_task
        self.active_plan = self._pending_plan
        self._pending_plan = None
        self._pending_task = None
        self.run(task)

    # ── Core execution loop ──────────────────────────────────────────────────

    def _git_context(self) -> str | None:
        """A short snapshot of the git state: branch, changed files, recent commits."""
        def git(*cmd):
            return subprocess.check_output(["git", *cmd], text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
        try:
            branch = git("branch", "--show-current")
            status = git("status", "--short").splitlines()
            log = git("log", "--oneline", "-5")
        except Exception:
            return None  # not a git repo, or git isn't installed
        lines = [f"### Git", f"- Branch: {branch or '(detached)'}"]
        if status:
            shown = "\n".join(f"  {s}" for s in status[:GIT_STATUS_LINES])
            more = f"\n  ... {len(status) - GIT_STATUS_LINES} more" if len(status) > GIT_STATUS_LINES else ""
            lines.append(f"- Uncommitted changes:\n{shown}{more}")
        if log:
            lines.append(f"- Recent commits:\n" + "\n".join(f"  {l}" for l in log.splitlines()))
        return "\n".join(lines)

    def _turn_message(self, user_input: str) -> str:
        """
        The user's message plus this turn's context (git state, recalled
        memories). Context goes into the turn itself rather than the system
        prompt, so earlier turns and the system prompt never change: that keeps
        the prompt cache warm and, on Claude, earlier thinking valid.
        """
        notes = []
        try:
            recalled = self.memory.recall(user_input)
        except Exception:
            recalled = None
        procedures = None
        if (load_settings().get("memory") or {}).get("procedural", True):
            try:
                procedures = get_procedures().recall_block(user_input, os.getcwd())
            except Exception:
                procedures = None
        for block in (self._git_context(), recalled, procedures):
            if isinstance(block, str) and block.strip():
                notes.append(block)
        if not notes:
            return user_input
        return ("[Context added by Deimos for this message, not written by the user]\n"
                + "\n\n".join(notes) + "\n\n[User message]\n" + user_input)

    def _inject_workflow_status(self):
        """Expose the active plan (and how to report progress) as a transient system block."""
        if not self.active_plan:
            self.ctx.set_transient("workflow", None)
            return
        self.ctx.set_transient("workflow", (
            "## Current Workflow Status\n"
            f"{self.active_plan.to_markdown()}\n"
            "Work through the steps in dependency order. When two or more steps are ready (their "
            "dependencies are completed) and touch different files, run them in parallel with the "
            "`delegate` tool, one task per step with full instructions. When you finish a step, "
            "write `[Step <id> completed]` (e.g. `[Step s1 completed]`) on its own line."
        ))

    def run(self, user_input: str):
        conversation = getattr(self.memory, "conversation_id", None)
        with self.tracer.span("invoke_agent deimos", gen_ai__operation__name="invoke_agent",
                              gen_ai__agent__name="deimos",
                              gen_ai__conversation__id=conversation if isinstance(conversation, str) else None,
                              gen_ai__request__model=getattr(self.llm, "model", None),
                              deimos__request=user_input[:300]) as span:
            self.budget_stop = None
            with METER.task():
                start = time.time()
                try:
                    return self._run(user_input)
                except BudgetExceeded as e:
                    self._stop_for_budget(e)
                    self.ui.turn_end({"seconds": time.time() - start, "cost": METER.progress("task")})
                finally:
                    if METER.task_totals.calls:
                        span.set(deimos__cost_usd=round(METER.task_totals.cost, 6))

    def _stop_for_budget(self, reason: BudgetExceeded):
        """End the request cleanly: files stay as they are and the conversation can continue."""
        self.budget_stop = str(reason)
        message = f"Stopped: {reason}. Changes made so far are kept (/undo reverts them)."
        if self._unverified:
            message += " They have not been checked."
        self.ui.error(message + " Raise the limit with /budget, then say \"continue\".")
        self.ctx.close_open_calls()
        if self.ctx.messages and self.ctx.messages[-1]["role"] == "user":
            self.ctx.add_assistant("(Stopped here because the spending limit was reached. The work isn't finished.)")

    def _run(self, user_input: str):
        start_time = time.time()
        start_in = self.llm.total_input_tokens
        start_out = self.llm.total_output_tokens

        self.checkpoints.begin(user_input)
        self._turn_edits.clear()
        self._unverified.clear()
        self._verify_attempts = self._stop_retries = 0
        self._turn_snapshot = None
        self._rolled_back = False
        self._quality_flagged = self._quality_warned = False
        self._turn_label = user_input
        self._turn_failures: list[str] = []   # problems hit this turn (procedural memory)
        self._gave_up = self._check_timed_out = False
        truncations = 0
        self.ctx.close_open_calls()  # the previous turn may have been interrupted inside a step
        self.ctx.set_transient(CURRENT_REQUEST_KEY, None)
        self.memory.detect_and_inject_project(user_input, self.ctx)
        self.ctx.add_user(self._turn_message(user_input))
        self._turn_request = self.ctx.messages[-1]
        self.memory.save_message("user", user_input)

        # If we have an active plan, inject its current state into the context
        self._inject_workflow_status()

        for iterations in range(1, MAX_ITERATIONS + 1):
            self._compact_if_needed()
            self.ui.thinking()
            response = self._stream_or_complete()
            warning = METER.warning()

            raw_content = response["raw_content"]
            text = response["text"] or ""
            self.ctx.add_assistant(raw_content)
            self.memory.save_message("assistant", raw_content)
            if self._streamed:
                self.ui.stream_end()
            elif text:
                self.ui.agent_response(text)
            if warning:
                self.ui.info(warning)

            # --- Dashboard Real-time Push ---
            try:
                push_url = f"http://{DASHBOARD_HOST}:{DASHBOARD_PORT}/api/push"

                # Determine update type
                update_type = "thought"
                if response["tool_calls"]:
                    update_type = "tool"
                elif "completed" in text.lower():
                    update_type = "workflow"

                message = text or ", ".join(c["name"] for c in response["tool_calls"])
                requests.post(push_url, json={
                    "type": update_type,
                    "message": message[:500] + "..." if len(message) > 500 else message
                }, timeout=0.1)
            except Exception:
                pass

            # --- Workflow Tracking ---
            if self.active_plan:
                matches = re.findall(r"\[Step\s+([\w.-]+)\s+completed\]", text)
                for step_id in matches:
                    for step in self.active_plan.steps:
                        if step.id == step_id:
                            step.status = StepStatus.COMPLETED
                            self.ui.info(f"Workflow: Step {step_id} marked as completed.")

                if all(s.status == StepStatus.COMPLETED for s in self.active_plan.steps):
                    self.active_plan.status = "completed"
                    self.planner.save(self.active_plan)
                    self.ui.info("Workflow complete! All steps finished.")
                    self.active_plan = None
                else:
                    self.planner.save(self.active_plan)
                self._inject_workflow_status()

            truncations = truncations + 1 if response.get("truncated") else 0
            if 0 < truncations <= MAX_TRUNCATIONS:
                self.ui.info("The reply was cut off at the token limit; asking Deimos to continue in smaller steps.")
                self.ctx.add_user(TRUNCATED_NOTE)
                self._iteration_done()
                continue

            if response["stop_reason"] == "end_turn" or not response["tool_calls"]:
                follow_up = self._before_finishing(user_input)
                if follow_up:
                    self.ctx.add_user(follow_up)
                    self._iteration_done()
                    continue
                self._iteration_done()
                self._maybe_learn(user_input, text)
                self.ui.turn_end({
                    "turns": iterations,
                    "input_tokens": self.llm.total_input_tokens - start_in,
                    "output_tokens": self.llm.total_output_tokens - start_out,
                    "seconds": time.time() - start_time,
                    "cost": METER.progress("task") if METER.task_totals.calls else None,
                })
                return

            for call in response["tool_calls"]:
                self.ui.tool_call(call["name"], call["inputs"])

                # --- Self-Healing Loop ---
                result = bad_arguments(call) or self._execute_tool(call["name"], call["inputs"])
                retries = 0
                while result.startswith("Error:") and retries < 3:
                    self.ui.info(f"Self-healing: Tool {call['name']} failed. Attempting fix {retries+1}/3...")

                    # Ask for corrected inputs in a standalone request: the main history
                    # still has this tool call unanswered, which the API would reject.
                    tool = self.tools.get(call["name"])
                    fix_prompt = (
                        f"The tool `{call['name']}` failed with error: {result}\n"
                        f"Inputs used: {json.dumps(call['inputs'])}\n"
                        f"Input schema: {json.dumps(tool.input_schema) if tool else 'unknown'}\n"
                        "Respond with corrected inputs as a JSON object matching the schema."
                    )
                    try:
                        new_inputs = self.llm.complete_json(
                            system="You repair failed tool calls for an autonomous coding agent.",
                            messages=[{"role": "user", "content": fix_prompt}],
                        )
                        if new_inputs and "error" not in new_inputs:
                            call["inputs"] = new_inputs
                            result = self._execute_tool(call["name"], new_inputs)
                    except BudgetExceeded:
                        break  # keep the failed result, so the call is answered; the next step stops the turn
                    except Exception:
                        pass  # fall through to the retry counter below

                    retries += 1

                if result.startswith(("Error", "[exit")):
                    self._turn_failures.append(f"{call['name']} failed: " + "\n".join(result.splitlines()[-12:]))
                self.ui.tool_result(failure_text(result))
                self.ctx.add_tool_result(call["id"], result)
                self.memory.save_message("tool", {
                    "tool_call_id": call["id"], "name": call["name"], "content": result,
                })
            self._iteration_done()


        self.ui.error(f"Reached max iterations ({MAX_ITERATIONS}). Stopping.")

    def _execute_tool(self, name: str, inputs: dict, ui=None, owner: str | None = None,
                      isolated: bool = False) -> str:
        with self.tracer.span(f"execute_tool {name}", gen_ai__operation__name="execute_tool",
                              gen_ai__tool__name=name, gen_ai__tool__type="function",
                              deimos__subagent=owner) as span:
            result = self._execute_tool_inner(name, inputs, ui, owner, isolated)
            outcome = ("denied" if result.startswith(("Denied", "User declined"))
                       else "error" if result.startswith(("Error", "[exit")) else "ok")
            span.set(deimos__tool__outcome=outcome, deimos__tool__result_chars=len(result))
            if outcome == "error":
                span.fail(result.splitlines()[0][:200] if result else "error")
            return result

    def _execute_tool_inner(self, name: str, inputs: dict, ui=None, owner: str | None = None,
                            isolated: bool = False) -> str:
        """
        Run one tool call through the permission gate and hooks. Edit tools
        show their diff (asking first unless the mode allows edits) and the
        files they touch are checkpointed so /undo can restore them.
        `ui` and `owner` are set when a sub-agent makes the call; `isolated`
        when it works in its own worktree (no main-tree snapshots or edit
        tracking: its changes are merged back as a patch).
        """
        ui = ui or self.ui
        tool = self.tools.get(name)
        if tool is None:
            return self.tools.dispatch(name, inputs)

        change = None
        paths = tool.target_paths(**inputs) if tool.kind == "edit" else []
        if tool.kind == "edit":
            if owner and self.claims:
                for path in paths:
                    other = self.claims.claim(path, owner)
                    if other:
                        return f"Error: {path} is being edited by sub-agent {other}; leave it to them."
            preview = tool.preview(**inputs)
            if isinstance(preview, str):
                return preview  # the edit would fail; report it without asking
            change = preview

        verdict = self.permissions.check(tool, inputs, change, ui=ui)
        if not verdict.allowed:
            return verdict.message
        if isinstance(change, FileChange) and not verdict.prompted:
            ui.show_change(change)

        blocked = [r for r in self.hooks.run("pre_tool", name, inputs, files=paths) if r.failed]
        if blocked:
            return f"Denied: a pre_tool hook blocked this call. {blocked[0].describe()}"

        if tool.kind == "edit" and not isolated:
            try:
                self.checkpoints.snapshot(paths)
            except OSError as e:
                return f"Error: could not checkpoint files before editing ({e}); edit not applied."
        if tool.kind in ("edit", "exec") and not isolated:
            self._snapshot_before(name, inputs, every_call=tool.kind == "exec")

        ui.tool_running(name)
        try:
            result = self.tools.dispatch(name, inputs)
        finally:
            ui._stop_spinner()

        succeeded = not result.startswith(("Error", "[exit"))
        notes = [r for r in self.hooks.run("post_tool", name, inputs, files=paths, result=result) if r.failed]
        if tool.kind == "edit" and succeeded and not isolated:
            with self._edits_lock:
                self._turn_edits.update(os.path.abspath(p) for p in paths)
                self._unverified.update(os.path.abspath(p) for p in paths)
            notes += [r for r in self.hooks.run("post_edit", name, inputs, files=paths, result=result) if r.failed]
        for note in notes:
            result += f"\n\n[{note.hook.command} reported a problem] {note.describe()}"
        if (load_settings().get("untrusted") or {}).get("wrap", True):
            wrap = wrap_untrusted if succeeded else wrap_failure
            result = wrap(name, result, source_of(name, inputs), mark=is_untrusted(tool))
        return result

    def _maybe_learn(self, request: str, final_text: str):
        """After a turn that hit problems and still finished, save any reusable how-to (background)."""
        if not self._turn_failures or self._gave_up:
            return
        if not (load_settings().get("memory") or {}).get("procedural", True):
            return
        from llm.client import LLMClient
        try:
            from llm.anthropic_client import AnthropicClient
        except Exception:  # the SDK is optional at import time
            AnthropicClient = LLMClient
        if isinstance(self.llm, (LLMClient, AnthropicClient)):
            from llm.client import fast_llm
            side = fast_llm  # a factory: the client is created on the background thread
        else:
            side = self.llm   # scripted or wrapped clients (evals, tests) answer side jobs themselves
        files = sorted(_display_path(p) for p in self._turn_edits)
        get_procedures().learn_async(side, request, list(self._turn_failures), files, final_text, os.getcwd())

    def _iteration_done(self):
        """Called after every model step: background jobs persist the conversation here."""
        if self.on_iteration:
            try:
                self.on_iteration()
            except Exception as e:
                self.ui.error(f"Could not save progress: {e}")

    def _snapshot_before(self, name: str, inputs: dict, every_call: bool):
        """
        Snapshot the whole workspace before a risky step: once per turn before
        the first edit, and before every command (unchanged trees are reused).
        """
        cfg = load_settings().get("snapshots") or {}
        if not cfg.get("enabled", True):
            return
        if not every_call and self._turn_snapshot is not None:
            return
        if self._snapshots_ok is None:
            self._snapshots_ok = self.snapshots.available(int(cfg.get("max_files", 20000)))
        if not self._snapshots_ok:
            return
        from ui.terminal import tool_summary
        label = f"before {name}: {tool_summary(name, inputs)}" if every_call else f"turn: {self._turn_label}"
        try:
            with self._edits_lock:
                snap = self.snapshots.take(label[:120])
                if self._turn_snapshot is None:
                    self._turn_snapshot = snap
        except (SnapshotError, OSError, subprocess.SubprocessError) as e:
            self._snapshots_ok = False
            self.ui.info(f"Workspace snapshots are off for this session: {e}")

    def rollback(self, snapshot_id: str) -> list[str]:
        """Restore the workspace to a snapshot (the /rollback command and the verify loop)."""
        changed = self.snapshots.restore(snapshot_id)
        if changed:
            self.ctx.add_user(
                "[System: the workspace was rolled back to an earlier snapshot. These files changed: "
                + ", ".join(changed[:30]) + (" ..." if len(changed) > 30 else "")
                + ". Re-read them before editing again.]"
            )
            self.ctx.add_assistant("Understood. I'll re-read those files before making further changes.")
        return changed

    def delegate(self, tasks: list) -> str:
        """Run independent tasks in parallel sub-agents (the `delegate` tool)."""
        tasks = [t for t in tasks or [] if isinstance(t, dict) and str(t.get("task", "")).strip()]
        if not tasks:
            return "Error: delegate needs at least one task with instructions."
        self.hooks.ensure_trust()  # ask now, on the main thread, before workers start
        reports = run_subagents(self, tasks, int(load_settings()["subagents"].get("max_parallel", 2)))
        done = sum(r.ok for r in reports)
        self.ui.success(f"Sub-agents finished: {done}/{len(reports)} completed")
        return "\n\n".join(
            f"## {r.label}: {'done' if r.ok else 'not finished'}\nTask: {r.task[:300]}\n\n{r.summary}"
            for r in reports
        )

    def _before_finishing(self, request: str) -> str | None:
        """
        Gates the end of a turn: failing on_stop hooks or failing verification
        produce a message for the agent to act on before it may finish.
        """
        settings = load_settings()["verify"]
        max_attempts = int(settings.get("max_attempts", 2))

        if self._stop_retries < max_attempts:
            failed = [r for r in self.hooks.run("on_stop", files=sorted(self._turn_edits)) if r.failed]
            if failed:
                self._stop_retries += 1
                self.ui.info(f"An on_stop hook failed; asking Deimos to fix it ({self._stop_retries}/{max_attempts}).")
                return ("[System: an on_stop hook failed:\n" + "\n\n".join(r.describe() for r in failed)
                        + "\nFix the problem, then finish your answer.]")

        if settings.get("test_quality", True):
            findings = [f for p in sorted(self._turn_edits) if is_test_file(p)
                        for f in analyze_file(p, self.checkpoints.original(p))]
            if findings and not self._quality_flagged:
                self._quality_flagged = True
                self.ui.info(f"{len(findings)} test problem(s) look like test gaming; asking Deimos to fix them.")
                return gaming_message(findings)
            if findings and not self._quality_warned:
                self._quality_warned = True
                self.ui.info("Some edited tests may still not check real behaviour: "
                             + "; ".join(str(f) for f in findings[:3]))

        if not settings.get("enabled", True) or not self._unverified:
            return None
        if self._verify_attempts >= max_attempts:
            if (settings.get("rollback_on_fail", True) and self._turn_snapshot is not None
                    and not self._rolled_back and not self._check_timed_out):
                try:
                    changed = self.snapshots.restore(self._turn_snapshot.id)
                except (SnapshotError, OSError) as e:
                    changed = None
                    self.ui.error(f"Could not roll back the workspace: {e}")
                if changed is not None:
                    self._rolled_back = True
                    self._quality_flagged = self._quality_warned = False
                    self._verify_attempts = 0
                    self._unverified.clear()
                    with self._edits_lock:
                        self._turn_edits.clear()
                    self.ui.info(f"Checks kept failing; rolled the workspace back to the start of this "
                                 f"request ({len(changed)} file(s)) to try a different approach.")
                    return (
                        f"[System: the checks still failed after {max_attempts} fix attempts, so Deimos rolled "
                        "the workspace back to its state at the start of this request. All changes from that "
                        "attempt are gone: " + (", ".join(changed[:30]) or "no files") + ". Re-read the files "
                        "and try a different approach. Don't weaken or delete tests to make them pass.]"
                    )
            self.ui.error(f"Checks still failing after {max_attempts} attempts; stopping here.")
            self._unverified.clear()
            self._gave_up = True
            return None
        commands = self.hooks.verify_commands()
        if not commands:  # nothing configured: tests, plus configured linters/type checkers
            commands = detect_commands()
            if settings.get("lint", True):
                commands += [c for c in detect_lint_commands() if c not in commands]
        if not commands:
            return None
        files = sorted(_display_path(p) for p in self._unverified)
        if not needs_verification(files, request):
            self._unverified.clear()
            return None

        self.ui.info("Checking the changes...")
        for command in commands:
            self.ui.tool_call("run_command", {"command": command})
            result = self._execute_tool("run_command", {"command": command})
            self.ui.tool_result(failure_text(result))
            if result.startswith(("User declined", "Denied")):
                self._unverified.clear()  # the user chose not to run checks
                return None
            if not check_passed(command, result):
                self._verify_attempts += 1
                self._check_timed_out = timed_out(result)  # says nothing about the work: never roll back for it
                self._turn_failures.append(f"check `{command}` failed: " + "\n".join(result.splitlines()[-15:]))
                return failure_message(command, result, self._verify_attempts, max_attempts)
        self._unverified.clear()
        self.ui.success(f"Checks passed: {', '.join(commands)}")
        return None

    def undo_last_turn(self):
        """Restore the files changed in the most recent checkpointed turn."""
        if self.checkpoints.list():
            # Undo overwrites edits the user made since; a snapshot keeps those recoverable
            self._snapshot_before("/undo", {}, every_call=True)
        result = self.checkpoints.undo()
        if result and (result.restored or result.deleted):
            files = ", ".join(result.restored + result.deleted)
            self.ctx.add_user(
                f"[System: the user ran /undo. These files were restored to their state before "
                f"the turn \"{result.checkpoint.label}\": {files}. Re-read them before editing again.]"
            )
            self.ctx.add_assistant("Understood. I'll re-read those files before making further changes.")
        return result

    def _compact_if_needed(self):
        """
        When the history outgrows the context budget, trim the oldest messages
        and fold them into a rolling session summary on the system prompt, so
        the agent keeps the gist of what it already did this session.
        """
        removed_msgs = self.ctx.truncate()
        if not removed_msgs:
            return
        if any(m is self._turn_request for m in removed_msgs):
            # the task itself was trimmed; a summary may be missing or lose its details
            self.ctx.set_transient(CURRENT_REQUEST_KEY, "## The user's current request\n"
                                   + self._turn_label[:CURRENT_REQUEST_CHARS])
        self.ui.info(f"Context limit reached. Summarizing {len(removed_msgs)} old messages...")
        prior = self.ctx.get_transient(SESSION_SUMMARY_KEY)
        summary = self.memory.summarize_segment(
            removed_msgs, prior_summary=prior[len(SESSION_SUMMARY_HEADER):] if prior else None,
        )
        if not summary:
            self.ui.info("Could not summarize the trimmed messages; continuing without them.")
            return
        self.ctx.set_transient(SESSION_SUMMARY_KEY, SESSION_SUMMARY_HEADER + summary)
        try:
            # Also archive in episodic memory: end-of-session summaries only see what's left
            self.memory.save_segment_summary(summary)
        except Exception:
            pass
        self.ui.info("Older messages summarized and archived to memory.")

    def _stream_or_complete(self) -> dict:
        llm = self.llm
        before = (llm.total_input_tokens, llm.total_output_tokens, getattr(llm, "total_cached_tokens", 0))
        provider = getattr(getattr(llm, "provider", None), "name", None)
        with self.tracer.span(f"chat {getattr(llm, 'model', '')}", kind=3, gen_ai__operation__name="chat",
                              gen_ai__provider__name=provider if isinstance(provider, str) else None,
                              gen_ai__request__model=getattr(llm, "model", None)) as span:
            response = self._stream_or_complete_inner()
            span.set(gen_ai__usage__input_tokens=llm.total_input_tokens - before[0],
                     gen_ai__usage__output_tokens=llm.total_output_tokens - before[1],
                     gen_ai__usage__cache_read__input_tokens=(getattr(llm, "total_cached_tokens", 0) or 0) - (before[2] or 0),
                     gen_ai__response__model=getattr(llm, "last_model", None) or getattr(llm, "model", None),
                     gen_ai__response__finish_reasons=[response.get("stop_reason") or "unknown"],
                     deimos__tool_calls=len(response.get("tool_calls") or []))
            return response

    def _stream_or_complete_inner(self) -> dict:
        self._streamed = False
        stream_started = False

        def on_chunk(text: str):
            nonlocal stream_started
            if not stream_started:
                self.ui.stream_start()
                stream_started = True
            self.ui.stream_chunk(text)

        try:
            response = self.llm.complete_stream(
                system=self.ctx.system_prompt, messages=self.ctx.messages,
                tools=self.tools.active_schemas(), on_chunk=on_chunk,
            )
            if stream_started:
                self._streamed = True
            return response
        except BudgetExceeded:
            raise
        except Exception:
            # Network/API hiccup — retry once before giving up to the caller.
            if stream_started:  # close the partial reply; the retry starts a new one
                self.ui.stream_end()
                stream_started = False
            try:
                response = self.llm.complete_stream(
                    system=self.ctx.system_prompt, messages=self.ctx.messages,
                    tools=self.tools.active_schemas(), on_chunk=on_chunk,
                )
                if stream_started:
                    self._streamed = True
                return response
            except BudgetExceeded:
                raise
            except Exception:
                if stream_started:
                    self.ui.stream_end()
                return self.llm.complete(
                    system=self.ctx.system_prompt, messages=self.ctx.messages,
                    tools=self.tools.active_schemas(),
                )

    def shutdown(self):
        self.ui.saving_memory()
        return self.memory.end_session(self.ctx.messages)

    def reload_instructions(self) -> bool:
        """(Re)load DEIMOS.md files into the system prompt. Returns True if any were found."""
        block = load_instructions()
        self.ctx.set_transient("instructions", block)
        return block is not None

    def reset(self):
        self.ctx.reset()
        self.reload_instructions()
        self.pending_spec = None
        self._pending_plan = None
        self._pending_task = None
        self.active_plan = None
        self.waiting_for_clarification = False
        self._clarification_questions = []
        self._clarification_task = None