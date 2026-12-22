#!/usr/bin/env python3
"""
Deimos — Autonomous Coding Agent

Usage:
  deimos [--verbose] [--no-plan] [--mode MODE]     start the agent (same as `deimos assemble`)
  deimos setup                                     choose your LLM provider and enter API keys
  deimos login | logout | whoami                   your Deimos account (keeps memory across sessions)
  deimos update                                    update to the latest version
  deimos dashboard [--port PORT]                   launch the local web dashboard
  deimos bg [--pr] "<task>"                        run a task in the background on its own branch
  deimos jobs [show ID | resume ID|--all]          list, inspect or resume background jobs
  deimos a2a [--port PORT]                         serve this repo to other agents over A2A
  deimos consolidate                               tidy learned memory now

Type / in the prompt to see all available in-session commands.
"""

import sys
import os
import json
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from config import (PROMPTS_DIR, PLAN_MODE_DEFAULT, DASHBOARD_HOST, DASHBOARD_PORT,
                    LLM_PROVIDER, LLM_API_KEY, CONTEXT_SAFE_LIMIT, ROOT_DIR, SUPABASE_URL, SUPABASE_KEY)
from agent.core import Agent
from agent.permissions import MODES, Permissions
from settings import load_settings
from llm.costs import METER, parse_usd
from llm.providers import create_client, get_provider
from tools.registry import ToolRegistry
from ui.terminal import TerminalUI
from memory.manager import MemoryManager
from memory.null import NullMemory
from commands import build_registry, AppState

REPO_ZIP = "https://github.com/kunal-shetty/deimos/archive/refs/heads/main.zip"
SUBCOMMANDS = ("assemble", "dashboard", "update", "setup", "login", "logout", "whoami",
               "bg", "jobs", "job-run", "a2a", "consolidate")


def load_system_prompt() -> str:
    path = PROMPTS_DIR / "system.txt"
    base = path.read_text(encoding="utf-8") if path.exists() else "You are Deimos, an autonomous coding agent."
    cwd = os.getcwd()
    return base + f"\n\n## Current working directory\n{cwd}\nAll relative file paths refer to this directory."


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("deimos")
    except Exception:
        return "dev"


def _usd(value: str) -> float:
    try:
        return parse_usd(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def parse_args(argv: list[str] | None = None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # `deimos` on its own (or with only assemble's flags) starts the agent
    if not argv or (argv[0] not in SUBCOMMANDS and argv[0] not in ("-h", "--help", "--version")):
        argv.insert(0, "assemble")

    parser = argparse.ArgumentParser(prog="deimos", description="Deimos — Autonomous Coding Agent")
    parser.add_argument("--version", action="version", version=f"deimos {_version()}")
    subparsers = parser.add_subparsers(dest="command")

    assemble = subparsers.add_parser("assemble", help="Start the Deimos agent")
    assemble.add_argument("--verbose", "-v", action="store_true", help="Show tool output previews")
    assemble.add_argument("--no-plan", action="store_true", help="Disable plan mode for this session")
    assemble.add_argument("--mode", choices=MODES, default=None,
                          help="Permission mode for this session (default: ask, or permission_mode in settings)")
    assemble.add_argument("--budget", type=_usd, metavar="USD", default=None,
                          help="Stop any request once it has cost this much, e.g. 0.50")

    dashboard = subparsers.add_parser("dashboard", help="Launch the local web dashboard")
    dashboard.add_argument("--port", type=int, default=DASHBOARD_PORT)

    subparsers.add_parser("update", help="Update Deimos to the latest version")
    subparsers.add_parser("setup", help="Choose your LLM provider and enter API keys (saved to ~/.deimos/.env)")
    login = subparsers.add_parser("login", help="Sign in or create your Deimos account in the browser")
    login.add_argument("--no-browser", action="store_true", help="Print the sign-in link instead of opening it")
    subparsers.add_parser("logout", help="Sign out of your Deimos account")
    subparsers.add_parser("whoami", help="Show which account is signed in")

    bg = subparsers.add_parser("bg", help="Run a task in the background on its own git branch")
    bg.add_argument("task", nargs="+")
    bg.add_argument("--pr", action="store_true", help="Push the branch and open a pull request when done")
    bg.add_argument("--mode", choices=MODES, default="auto", help="Permission mode for the job (default: auto)")
    bg.add_argument("--budget", type=_usd, metavar="USD", default=None, help="Stop the job once it has cost this much")
    jobs = subparsers.add_parser("jobs", help="List, show or resume background jobs")
    jobs.add_argument("action", nargs="?", choices=("list", "show", "resume"), default="list")
    jobs.add_argument("id", nargs="?")
    jobs.add_argument("--budget", type=_usd, metavar="USD", default=None, help="With resume: a new limit for the job")
    run = subparsers.add_parser("job-run", help="(internal) run a queued background job")
    run.add_argument("id")
    a2a = subparsers.add_parser("a2a", help="Serve this repository to other agents over the A2A protocol")
    a2a.add_argument("--port", type=int, default=8421)
    subparsers.add_parser("consolidate", help="Tidy learned memory: merge, condense and forget procedures")

    return parser.parse_args(argv)


def run_job_command(args) -> int:
    """`deimos bg`, `deimos jobs`, `deimos job-run`, `deimos a2a`, `deimos consolidate`."""
    from agent import jobs
    if args.command == "bg":
        try:
            job = jobs.submit(" ".join(args.task), open_pr=args.pr, mode=args.mode, budget=args.budget)
        except RuntimeError as e:
            print(f"Can't start a background job: {e}")
            return 1
        print(f"Started job {job.id} on branch {job.branch}. Check on it with: deimos jobs show {job.id}")
        return 0
    if args.command == "jobs":
        if args.action == "show" and args.id:
            print(jobs.cli_show(args.id))
        elif args.action == "resume":
            print(jobs.cli_resume(args.id or "--all", budget=args.budget))
        else:
            print(jobs.cli_list())
        return 0
    if args.command == "job-run":
        job = jobs.run_job(args.id)
        return 0 if job and job.status == "done" else 1
    if args.command == "a2a":
        from web.a2a import serve
        serve(port=args.port)
        return 0
    if args.command == "consolidate":
        from memory.consolidate import consolidate
        try:
            from llm.client import fast_llm
            llm = fast_llm()
        except Exception:
            llm = None
        r = consolidate(llm=llm)
        print(f"Procedures: {r['before']} -> {r['after']} (merged {r['merged']}, condensed {r['condensed']}, "
              f"forgot {r['forgotten']}).")
        return 0
    return 2


def run_update():
    """
    Update the copy of Deimos that is running. A git checkout pulls and
    reinstalls itself; an installed copy reinstalls from the latest source
    on GitHub into the same environment.
    """
    import subprocess

    pip = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check"]
    steps = []
    if (ROOT_DIR / ".git").exists():
        print(f"Updating the git checkout at {ROOT_DIR}...")
        steps.append(["git", "-C", str(ROOT_DIR), "pull", "--ff-only"])
        steps.append(pip + ["-e", str(ROOT_DIR)])
    else:
        print("Downloading the latest Deimos from GitHub...")
        steps.append(pip + ["--upgrade", "--force-reinstall", "--no-deps", f"deimos @ {REPO_ZIP}"])
        steps.append(pip + [f"deimos @ {REPO_ZIP}"])  # picks up any new dependencies

    if os.name == "nt":
        # Windows won't let pip replace deimos.exe while this process is running
        # from it, so a helper finishes the update after we exit.
        subprocess.Popen([sys.executable, "-c", _WINDOWS_UPDATER, str(os.getpid()), json.dumps(steps)])
        print("Finishing the update after this command exits...")
        return

    try:
        for step in steps:
            subprocess.run(step, check=True)
    except (subprocess.CalledProcessError, OSError) as e:
        print(f"Update failed: {e}")
        print("You can also re-run the install script, which updates an existing install.")
        sys.exit(1)
    print("Deimos is up to date. Restart any running sessions to use the new version.")


_WINDOWS_UPDATER = r"""
import ctypes, json, subprocess, sys, time
pid, steps = int(sys.argv[1]), json.loads(sys.argv[2])
handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
if handle:
    ctypes.windll.kernel32.WaitForSingleObject(handle, 60000)
    ctypes.windll.kernel32.CloseHandle(handle)
time.sleep(1.5)  # let the deimos.exe launcher that started us exit too
for step in steps:
    if subprocess.run(step).returncode != 0:
        print("\nDeimos update failed. Close any running Deimos sessions and run `deimos update` again,")
        print("or re-run the install script.")
        sys.exit(1)
print("\nDeimos is up to date.")
"""


def open_memory(ui, user_id, resume_id=None):
    """Long-term memory for the signed-in account, otherwise memory off."""
    if not (SUPABASE_URL and SUPABASE_KEY):
        return NullMemory("no memory service is configured")
    if not user_id:
        return NullMemory("you're not signed in")
    try:
        return MemoryManager(user_id=user_id, resume_id=resume_id)
    except Exception as e:
        ui.error(f"Long-term memory is unavailable, continuing without it: {e}")
        return NullMemory(str(e))


def run_account_command(args) -> int:
    """`deimos login`, `deimos logout`, `deimos whoami`. Returns the exit code."""
    from auth.manager import get_auth
    auth = get_auth()
    if not auth.configured:
        print("Deimos accounts aren't available: no memory service is configured.")
        return 1
    if args.command == "whoami":
        print(f"Signed in as {auth.get_email()} ({auth.get_user_id()})" if auth.is_authenticated()
              else "Not signed in. Run `deimos login`.")
        return 0
    if args.command == "logout":
        email = auth.get_email()
        auth.sign_out()
        print(f"Signed out{f' of {email}' if email else ''}.")
        return 0
    from auth.login_server import run_login
    if run_login(auth, open_browser=not args.no_browser):
        print(f"Signed in as {auth.get_email()}.")
        return 0
    print("Not signed in.")
    return 1


def _first_sign_in_offer() -> bool:
    """Open the sign-in page automatically only on the first run; afterwards just remind."""
    from config import LOCAL_DIR
    marker = LOCAL_DIR / ".sign_in_offered"
    if marker.exists():
        return False
    try:
        LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        pass
    return True


def run_dashboard(port: int):
    import uvicorn
    print(f"Starting Deimos dashboard at http://{DASHBOARD_HOST}:{port}")
    uvicorn.run("web.dashboard:app", host=DASHBOARD_HOST, port=port)


def _start_background_services(ui, tools):
    """Connect configured MCP servers and run between-session memory consolidation."""
    from tools.mcp_client import connect_all, load_server_configs
    if load_server_configs():
        for name, status in connect_all(tools).items():
            if not status.startswith("connected"):
                ui.error(f"MCP server {name}: {status}")
    if (load_settings().get("memory") or {}).get("consolidate", True):
        from memory.consolidate import consolidate_in_background
        try:
            from llm.client import fast_llm
            consolidate_in_background(llm=fast_llm())
        except Exception:
            consolidate_in_background(llm=None)


def build_agent(ui, llm, tools, system_prompt, plan_mode, user_id, permissions, resume_id=None) -> Agent:
    memory = open_memory(ui, user_id, resume_id)
    return Agent(ui=ui, llm=llm, tools=tools, system_prompt=system_prompt, memory=memory,
                 plan_mode=plan_mode, permissions=permissions)


def status_items(state) -> dict:
    """Footer under the input box: permission mode, model, context use, pending plan."""
    agent = state.agent
    return {
        "mode": agent.permissions.mode,
        "model": state.llm.model,
        "context": agent.ctx.estimated_tokens / CONTEXT_SAFE_LIMIT,
        "plan_pending": agent._pending_plan is not None,
        "cost": METER.progress("session") if METER.session.calls else None,
        "budget_used": METER.used("session"),
    }


def main():
    args = parse_args()

    if args.command == "dashboard":
        run_dashboard(args.port)
        return
    if args.command == "update":
        run_update()
        return
    if args.command == "setup":
        from commands.setup import run_setup
        sys.exit(0 if run_setup() else 1)
    if args.command in ("login", "logout", "whoami"):
        sys.exit(run_account_command(args))
    if args.command in ("bg", "jobs", "job-run", "a2a", "consolidate"):
        sys.exit(run_job_command(args))

    from ui.terminal import stdin_is_terminal
    if not LLM_API_KEY:
        from commands.setup import run_setup
        provider = get_provider(LLM_PROVIDER)
        if not stdin_is_terminal():
            print(f"Deimos needs an API key for {provider.label}. Run `deimos setup` in a terminal to add one.")
            sys.exit(1)
        print("Welcome to Deimos. Let's set up your model provider first.\n")
        if not run_setup():
            sys.exit(1)
        # Restart so the new keys are picked up by the config loaded at import
        import subprocess
        sys.exit(subprocess.call([sys.executable, "-m", "main", *sys.argv[1:]]))

    from auth.manager import get_auth
    auth = get_auth()
    if auth.configured and not auth.is_authenticated() and stdin_is_terminal() and _first_sign_in_offer():
        from auth.login_server import run_login
        print("Sign in to Deimos so it remembers you and your projects across sessions.")
        if run_login(auth):
            print(f"Signed in as {auth.get_email()}.\n")
        else:
            print("Skipped. Run `deimos login` any time to sign in.\n")

    if args.budget:
        METER.set_limit("task", args.budget)
    ui = TerminalUI(verbose=getattr(args, "verbose", False))
    permissions = Permissions(ui, mode=args.mode or load_settings()["permission_mode"])
    plan_mode = PLAN_MODE_DEFAULT and not getattr(args, "no_plan", False)
    registry = build_registry()

    try:
        from llm.router import maybe_route
        llm = maybe_route(create_client())
        tools = ToolRegistry()
        system_prompt = load_system_prompt()
    except Exception as e:
        ui.error(f"Failed to initialize Deimos: {e}")
        sys.exit(1)
    _start_background_services(ui, tools)

    ui.print_logo()
    ui.print_workdir(os.getcwd(), model=f"{llm.model} ({get_provider(LLM_PROVIDER).label})",
                     plan_mode=plan_mode, mode=permissions.mode, account=auth.get_email())

    try:
        agent = build_agent(ui, llm, tools, system_prompt, plan_mode, auth.get_user_id(), permissions)
    except Exception as e:
        ui.error(f"Failed to initialize Deimos: {e}")
        sys.exit(1)

    state = AppState(ui=ui, llm=llm, tools=tools, system_prompt=system_prompt, agent=agent)
    if not agent.memory.enabled:
        hint = " Run `deimos login` to sign in." if auth.configured and not auth.is_authenticated() else ""
        ui.info(f"Long-term memory is off: {agent.memory.reason}.{hint}")
    elif not agent.memory.search_available:
        ui.info("Memory search isn't set up, so all facts load up front. Run memory/migrations/001_search.sql "
                "in Supabase to recall only what's relevant (see docs/installation.md).")

    # Enable slash-command completion and the status bar before the first prompt
    ui.setup_input(registry.names_with_descriptions())
    ui.set_status_provider(lambda: status_items(state))
    ui.set_cost_provider(lambda: METER.progress("task") if METER.task_totals.calls else None)
    ui.set_mode_cycler(lambda: state.agent.permissions.cycle_mode())

    try:
        while state.running:
            user_input = ui.prompt()
            if not user_input:
                continue

            lowered = user_input.lower().strip()
            if lowered in ("exit", "quit", "q"):
                user_input = "/exit"
            elif lowered in ("reset", "clear"):
                user_input = "/reset"

            # If a plan is awaiting confirmation, route ALL input to the agent
            # first — any message confirms it, /plan-reject cancels it. This
            # takes priority over normal slash-command dispatch so a pending
            # plan can't be silently bypassed by an unrelated command.
            # Exception: /exit must still be able to quit immediately.
            if state.agent._pending_plan is not None and user_input != "/exit":
                try:
                    state.agent.handle_input(user_input)
                except Exception as e:
                    ui.error(f"Unexpected error: {e}")
                continue

            if registry.dispatch(user_input, state):
                continue

            try:
                state.agent.handle_input(user_input)
            except KeyboardInterrupt:
                ui.info("\nInterrupted.")
            except Exception as e:
                ui.error(f"Unexpected error: {e}")
    finally:
        state.shutdown_current_agent()


if __name__ == "__main__":
    main()