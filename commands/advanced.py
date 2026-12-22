"""
Slash commands for the sandbox, rollback, specs, orchestration, background
jobs, tracing, MCP and memory features.
"""

from __future__ import annotations

import os
import time

from commands.base import Command


def _ago(t: float) -> str:
    s = int(time.time() - t)
    return f"{s}s ago" if s < 60 else f"{s // 60}m ago" if s < 3600 else f"{s // 3600}h ago" if s < 86400 \
        else f"{s // 86400}d ago"


# ── sandbox and safety ───────────────────────────────────────────────────────

class SandboxCommand(Command):
    name = "sandbox"
    description = "Show the sandbox backend, its policy and blocked network requests"

    def run(self, args, state):
        from sandbox import availability, load_policy
        from sandbox.backends import select_backend
        policy = load_policy()
        state.ui.info(f"Policy: {policy.describe()}")
        state.ui.info(f"Egress allowlist: {', '.join(policy.egress) if policy.egress else '(network blocked)'}")
        for name, (ok, reason) in availability().items():
            state.ui.info(f"  {name:<7} {'available' if ok else 'unavailable'}: {reason}")
        try:
            backend = select_backend(policy)
            state.ui.info(f"sandbox_run uses: {backend.describe()}")
            if not backend.isolated:
                state.ui.info("The local fallback is not isolated: install Docker (or set E2B_API_KEY) for a real "
                              "sandbox. Sandbox commands then run without asking in auto-edit/auto modes.")
        except RuntimeError as e:
            state.ui.error(str(e))
        from sandbox import _sessions
        for backend in _sessions.values():
            proxy = getattr(backend, "_proxy", None)
            blocked = proxy.blocked() if proxy else []
            for e in blocked[-10:]:
                state.ui.info(f"  blocked {e.method} {e.host}:{e.port} {_ago(e.time)}")


class GuardrailsCommand(Command):
    name = "guardrails"
    description = "List the deterministic rules checked before every tool call"

    def run(self, args, state):
        for rule in state.agent.permissions.guardrails.rules:
            match = " ".join(f"{k}={v}" for k, v in (("tool", rule.tool), ("kind", rule.kind), ("path", rule.path),
                                                     ("command", rule.command)) if v)
            if rule.outside_project:
                match += " outside_project"
            origin = "built-in" if rule.builtin else "settings"
            state.ui.info(f"{rule.action:<5} {rule.id:<20} [{origin}] {rule.reason}")
            state.ui.info(f"      {match[:150]}")


class SnapshotsCommand(Command):
    name = "snapshots"
    description = "List workspace snapshots that /rollback can restore"

    def run(self, args, state):
        snaps = state.agent.snapshots.list(20)
        if not snaps:
            state.ui.info("No workspace snapshots yet. Deimos takes one before edits and commands.")
            return
        for i, s in enumerate(snaps, 1):
            state.ui.info(f"{i:>3}  {s.id[:10]}  {_ago(s.created_at):>8}  {s.label[:80]}")
        state.ui.info("Restore one with /rollback <number or id>.")


class RollbackCommand(Command):
    name = "rollback"
    description = "Restore the whole workspace (including command side effects) to a snapshot"
    usage = "/rollback [number|id]"

    def run(self, args, state):
        from agent.snapshots import SnapshotError
        ref = args.strip() or "1"
        try:
            sha = state.agent.snapshots.resolve(ref)
            state.agent.snapshots.take("before /rollback")  # so the rollback itself can be undone
            changed = state.agent.rollback(sha)
        except SnapshotError as e:
            state.ui.error(str(e))
            return
        if not changed:
            state.ui.info("The workspace already matches that snapshot.")
            return
        for path in changed[:40]:
            state.ui.success(f"Restored {path}")
        if len(changed) > 40:
            state.ui.info(f"... and {len(changed) - 40} more")
        state.ui.info("Files ignored by .gitignore are not covered by snapshots.")


# ── specs and orchestration ──────────────────────────────────────────────────

class SpecCommand(Command):
    name = "spec"
    description = "Write a spec for a task, review/edit it, then approve to build it"
    usage = "/spec <task> | approve | reject | list"

    def run(self, args, state):
        from agent.spec import build_prompt, list_specs, write_spec
        agent, arg = state.agent, args.strip()
        pending = getattr(agent, "pending_spec", None)
        if arg in ("", "list"):
            specs = list_specs()
            if pending:
                state.ui.info(f"Pending: {os.path.relpath(pending.path)}  (/spec approve or /spec reject)")
            for name, title, status in specs[:15]:
                state.ui.info(f"  {status:<9} {title}  ({name})")
            if not specs:
                state.ui.info("No specs yet. Usage: /spec <what to build>")
            return
        if arg == "reject":
            if not pending:
                state.ui.info("No spec is pending.")
                return
            pending.set_status("rejected")
            agent.pending_spec = None
            state.ui.info("Spec rejected.")
            return
        if arg == "approve":
            if not pending:
                state.ui.info("No spec is pending. Write one with /spec <task>.")
                return
            agent.pending_spec = None
            pending.set_status("approved")
            state.ui.success(f"Building from {os.path.relpath(pending.path)} (your edits included).")
            agent.run(build_prompt(pending))
            pending.set_status("built")
            return
        state.ui.thinking("Writing a spec")
        try:
            spec = write_spec(state.llm, arg, context=agent._git_context() or "")
        finally:
            state.ui._stop_spinner()
        agent.pending_spec = spec
        state.ui.agent_response(spec.read())
        state.ui.info(f"Saved to {os.path.relpath(spec.path)}. Edit it if you like, then /spec approve "
                      "(or /spec reject).")


class BestOfCommand(Command):
    name = "best"
    description = "Run a task as N parallel attempts in worktrees and keep the one whose checks pass"
    usage = "/best [N] <task>"

    def run(self, args, state):
        from agent.best_of_n import run_best_of_n
        parts = args.strip().split(maxsplit=1)
        n = 3
        if parts and parts[0].isdigit():
            n = int(parts[0])
            parts = parts[1:]
        if not parts:
            state.ui.error(f"Usage: {self.usage}")
            return
        state.ui.agent_response(run_best_of_n(state.agent, parts[0], n))


# ── background jobs ──────────────────────────────────────────────────────────

class BgCommand(Command):
    name = "bg"
    description = "Run a task in the background on its own branch (add --pr to open a pull request)"
    usage = "/bg [--pr] <task>"

    def run(self, args, state):
        from agent import jobs
        text = args.strip()
        open_pr = text.startswith("--pr ")
        if open_pr:
            text = text[5:].strip()
        if not text:
            state.ui.error(f"Usage: {self.usage}")
            return
        from llm.costs import METER
        try:
            job = jobs.submit(text, open_pr=open_pr, budget=METER.override("task"))
        except RuntimeError as e:
            state.ui.error(str(e))
            return
        state.ui.success(f"Started background job {job.id} on branch {job.branch}.")
        state.ui.info("Check on it with /jobs, or `deimos jobs show " + job.id + "` from any terminal.")


class JobsCommand(Command):
    name = "jobs"
    description = "List background jobs, or show one"
    usage = "/jobs [id]"

    def run(self, args, state):
        from agent import jobs
        out = jobs.cli_show(args.strip()) if args.strip() else jobs.cli_list()
        for line in out.splitlines():
            state.ui.info(line)


# ── observability ────────────────────────────────────────────────────────────

class BudgetCommand(Command):
    name = "budget"
    description = "Show what this session has cost, or set a spending limit in dollars"
    usage = "/budget [amount | task <amount> | session <amount> | off]"

    def run(self, args, state):
        from llm.costs import METER, SCOPES, format_usd, parse_usd
        words = args.lower().split()
        if not words:
            self._show(state)
            return
        scopes = (words.pop(0),) if words[0] in SCOPES else ()
        if len(words) != 1:
            state.ui.error(f"Usage: {self.usage}")
            return
        try:
            amount = None if words[0] == "off" else parse_usd(words[0])
        except ValueError as e:
            state.ui.error(f"{e}. Usage: {self.usage}")
            return
        # A bare amount limits each request; a bare "off" lifts both limits
        for scope in scopes or (SCOPES if amount is None else ("task",)):
            METER.set_limit(scope, amount)
            what = "each request" if scope == "task" else "the whole session"
            state.ui.success(f"Limit for {what}: {format_usd(amount) if amount else 'none'} (until you quit Deimos)")

    def _show(self, state):
        from llm.costs import METER, BudgetExceeded, format_usd
        try:
            limits = METER.limits()
        except BudgetExceeded as e:
            state.ui.error(str(e))
            return
        state.ui.info(f"This session: {METER.session.describe()}. Last request: {METER.task_totals.describe()}.")
        for model, u in sorted(METER.session.models.items(), key=lambda m: -m[1].cost):
            cost = "price unknown" if u.unpriced == u.calls else format_usd(u.cost) + ("+" if u.unpriced else "")
            state.ui.info(f"  {model}: {cost}, {u.calls} call{'s' if u.calls != 1 else ''}, "
                          f"{u.input_tokens:,} tokens in, {u.output_tokens:,} out")
        shown = {scope: format_usd(v) if v else "none" for scope, v in limits.items()}
        state.ui.info(f"Limits: {shown['task']} per request, {shown['session']} per session. {self.usage}")


class TraceCommand(Command):
    name = "trace"
    description = "Timeline of the last request: model calls, tool calls, tokens, timing"

    def run(self, args, state):
        from agent.tracing import timeline
        tracer = state.agent.tracer
        for line in timeline(tracer.last_turn).splitlines():
            state.ui.info(line)
        if tracer.enabled:
            state.ui.info(f"Spans (OTLP JSON): {os.path.relpath(tracer.file)}")
            if not (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")):
                state.ui.info("Set OTEL_EXPORTER_OTLP_ENDPOINT to also send them to a collector.")


# ── MCP ──────────────────────────────────────────────────────────────────────

class MCPCommand(Command):
    name = "mcp"
    description = "List, connect or disconnect MCP servers (.mcp.json, ~/.deimos/mcp_servers.json)"
    usage = "/mcp [connect [name] | disconnect <name>]"

    def run(self, args, state):
        from tools.mcp_client import connect_all, get_manager, load_server_configs, tool_name
        parts = args.split()
        manager = get_manager()
        if parts and parts[0] == "connect":
            for name, status in connect_all(state.tools, names=parts[1:] or None).items():
                (state.ui.success if status.startswith("connected") else state.ui.error)(f"{name}: {status}")
            return
        if parts and parts[0] == "disconnect" and len(parts) > 1:
            manager.disconnect(parts[1])
            prefix = tool_name(parts[1], "")
            for t in [t for t in state.tools.mcp_tool_names() if t.startswith(prefix)]:
                state.tools._tools.pop(t, None)
                state.tools._mcp_tool_names.discard(t)
            state.ui.info(f"Disconnected {parts[1]}.")
            return
        configs = load_server_configs()
        if not configs:
            state.ui.info("No MCP servers configured. Add them to .mcp.json or ~/.deimos/mcp_servers.json.")
            return
        for name, cfg in configs.items():
            conn = manager.connections.get(name)
            where = cfg.get("url") or " ".join([cfg.get("command", "")] + [str(a) for a in cfg.get("args") or []])
            status = f"connected, {len(conn.tools)} tool(s)" if conn and conn.session else "not connected"
            state.ui.info(f"{name:<16} {status:<22} {where[:70]}")


# ── memory ───────────────────────────────────────────────────────────────────

class ProceduresCommand(Command):
    name = "procedures"
    description = "List learned procedures (procedural memory), or forget one"
    usage = "/procedures [forget <id>]"

    def run(self, args, state):
        from memory.procedural import get_store
        store = get_store()
        parts = args.split()
        if len(parts) == 2 and parts[0] == "forget":
            ok = store.remove(parts[1])
            (state.ui.success if ok else state.ui.error)("Forgotten." if ok else f"No procedure {parts[1]}.")
            return
        items = store.all(os.getcwd())
        if not items:
            state.ui.info("No procedures learned for this project yet. Deimos saves one when it fixes a "
                          "problem it hit along the way.")
            return
        for p in sorted(items, key=lambda p: -p.uses):
            scope = "global" if p.project == "global" else "project"
            state.ui.info(f"{p.id}  [{scope}, used {p.uses}x]  When {p.trigger}")
            for i, step in enumerate(p.steps, 1):
                state.ui.info(f"      {i}. {step}")


class ConsolidateCommand(Command):
    name = "consolidate"
    description = "Tidy memory now: merge duplicate procedures, condense, forget stale ones"

    def run(self, args, state):
        from llm.client import fast_llm
        from memory.consolidate import consolidate
        try:
            llm = fast_llm()
        except Exception:
            llm = None
        r = consolidate(llm=llm)
        state.ui.success(f"Procedures: {r['before']} -> {r['after']} (merged {r['merged']}, condensed "
                         f"{r['condensed']}, forgot {r['forgotten']}).")


class IndexCommand(Command):
    name = "index"
    description = "Build or refresh the symbol index, or look a symbol up"
    usage = "/index [symbol]"

    def run(self, args, state):
        from tools.code_index import get_index
        index = get_index()
        if args.strip():
            found = index.find(args.strip())
            for s in found or []:
                state.ui.info(s.describe())
            if not found:
                state.ui.info(f"No symbol matching {args.strip()!r}.")
            return
        t0 = time.time()
        parsed = index.refresh()
        state.ui.success(f"Indexed {len(index.symbols())} symbols ({parsed} file(s) parsed) in {time.time() - t0:.1f}s.")


ADVANCED_COMMANDS = [
    SandboxCommand, GuardrailsCommand, SnapshotsCommand, RollbackCommand, SpecCommand, BestOfCommand,
    BgCommand, JobsCommand, BudgetCommand, TraceCommand, MCPCommand, ProceduresCommand, ConsolidateCommand, IndexCommand,
]
