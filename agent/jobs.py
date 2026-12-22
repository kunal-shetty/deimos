"""
Background jobs: hand Deimos a task, close the terminal, get a branch (or PR).

    deimos bg "fix the flaky date test" [--pr] [--mode auto]
    deimos jobs                    # list jobs and their status
    deimos jobs show <id>          # the job's journal and final answer
    deimos jobs resume <id|--all>  # restart jobs a crash or reboot interrupted

Each job runs in a detached process, in its own git worktree on a new branch
`deimos/job-<id>`, starting from the project as it was when the job was
submitted (uncommitted work included). It runs headless (agent/headless.py)
in "auto" mode: edits and ordinary commands go ahead, anything that would
need a person's approval is declined and listed in the final answer.

Durable execution: after every model step the conversation is saved to
~/.deimos/jobs.db (SQLite, WAL), along with an event journal. If the process
dies, `deimos jobs resume` restarts it from the last saved step instead of
from scratch. This is a local substitute for a workflow engine such as
Temporal or Inngest: one machine, no retries across hosts.

When the agent finishes, its changes are committed to the job branch. With
--pr the branch is pushed and a pull request opened with the GitHub CLI.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

from config import LOCAL_DIR

DB_FILE = LOCAL_DIR / "jobs.db"
LOG_DIR = LOCAL_DIR / "jobs"
RESUME_NOTE = ("[System: Deimos restarted after an interruption. Continue the task from where you left "
               "off. Check the current state of the files first: the last step may not have finished.]")

SCHEMA = """
create table if not exists jobs (
  id text primary key, task text not null, repo text not null, base text, branch text,
  worktree text, mode text default 'auto', open_pr integer default 0, status text not null,
  pid integer, messages text, result text, pr_url text, error text, attempts integer default 0,
  created real, updated real, budget real
);
create table if not exists job_events (
  job_id text not null, seq integer not null, time real, kind text, data text,
  primary key (job_id, seq)
);
"""


@dataclass
class Job:
    id: str
    task: str
    repo: str
    base: str | None
    branch: str | None
    worktree: str | None
    mode: str
    open_pr: bool
    status: str
    pid: int | None
    messages: list | None
    result: str | None
    pr_url: str | None
    error: str | None
    attempts: int
    created: float
    updated: float
    budget: float | None = None  # US dollars per run; None -> the limit in settings


class JobStore:
    def __init__(self, path=None):
        self.path = str(path or DB_FILE)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as db:
            db.executescript(SCHEMA)
            if "budget" not in {row["name"] for row in db.execute("pragma table_info(jobs)")}:
                db.execute("alter table jobs add column budget real")  # databases from before 0.3

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("pragma journal_mode=wal")
        db.row_factory = sqlite3.Row
        return db

    def create(self, task: str, repo: str, base: str | None, mode: str = "auto", open_pr: bool = False,
               budget: float | None = None) -> Job:
        job_id = uuid.uuid4().hex[:8]
        now = time.time()
        with self._lock, self._connect() as db:
            db.execute("insert into jobs (id, task, repo, base, branch, mode, open_pr, status, created, updated, "
                       "budget) values (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
                       (job_id, task, repo, base, f"deimos/job-{job_id}", mode, int(open_pr), now, now, budget))
        return self.get(job_id)

    def get(self, job_id: str) -> Job | None:
        with self._connect() as db:
            row = db.execute("select * from jobs where id = ? or id like ?", (job_id, f"{job_id}%")).fetchone()
        return _job(row) if row else None

    def list(self, limit: int = 30) -> list[Job]:
        with self._connect() as db:
            rows = db.execute("select * from jobs order by created desc limit ?", (limit,)).fetchall()
        return [_job(r) for r in rows]

    def update(self, job_id: str, **fields):
        if "messages" in fields and not isinstance(fields["messages"], (str, type(None))):
            fields["messages"] = json.dumps(fields["messages"], default=str)
        fields["updated"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._lock, self._connect() as db:
            db.execute(f"update jobs set {cols} where id = ?", (*fields.values(), job_id))

    def add_event(self, job_id: str, kind: str, data: dict):
        with self._lock, self._connect() as db:
            seq = db.execute("select coalesce(max(seq), 0) + 1 from job_events where job_id = ?",
                             (job_id,)).fetchone()[0]
            db.execute("insert into job_events values (?, ?, ?, ?, ?)",
                       (job_id, seq, data.get("time", time.time()), kind, _event_json(data)))

    def events(self, job_id: str, limit: int = 200) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("select * from job_events where job_id = ? order by seq desc limit ?",
                              (job_id, limit)).fetchall()
        return [{"seq": r["seq"], "time": r["time"], "kind": r["kind"], **_event_data(r["data"])}
                for r in reversed(rows)]

    def refresh(self, job: Job) -> Job:
        """Mark a running job whose process is gone as interrupted."""
        if job.status == "running" and (not _alive(job.pid) or self._lock_is_free(job.id)):
            self.update(job.id, status="interrupted")
            job.status = "interrupted"
        return job

    # ── one process per job ──────────────────────────────────────────────────
    # The process running a job holds an OS lock on a file. The system drops it
    # when the process dies, however it dies, so unlike a pid it can't go stale.

    def _lock_file(self, job_id: str) -> str:
        return os.path.join(os.path.dirname(self.path), "jobs", f"{job_id}.lock")

    @contextmanager
    def running(self, job_id: str, wait: float = 2.0):
        """Hold the job's lock. Yields False if another process is running the job."""
        path = self._lock_file(job_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a+b") as f:
            deadline = time.time() + wait  # refresh() may be testing the lock for a moment
            while not (held := _try_lock(f)) and time.time() < deadline:
                time.sleep(0.1)
            try:
                yield held
            finally:
                if held:
                    _unlock(f)

    def _lock_is_free(self, job_id: str) -> bool:
        if not os.path.exists(self._lock_file(job_id)):
            return False  # never locked (started by an older version): go by the pid alone
        with self.running(job_id, wait=0) as free:
            return free


def _try_lock(f) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(f):
    if os.name == "nt":
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_UN)


EVENT_LIMIT = 20000


def _event_json(data: dict) -> str:
    """An event as JSON of limited size. Long strings are clipped, never the JSON itself."""
    def clip(v, limit):
        if isinstance(v, str):
            return v if len(v) <= limit else v[:limit] + " [...]"
        if isinstance(v, dict):
            return {k: clip(x, limit) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [clip(x, limit) for x in v[:50]]
        return v

    for limit in (EVENT_LIMIT, 2000, 200):
        text = json.dumps(clip(data, limit), default=str)
        if len(text) <= EVENT_LIMIT:
            return text
    return json.dumps({"message": text[:EVENT_LIMIT // 4]})


def _event_data(text: str) -> dict:
    try:
        return json.loads(text)
    except ValueError:  # cut off by an older version
        return {"message": text[:200]}


def _job(row) -> Job:
    d = dict(row)
    d["messages"] = json.loads(d["messages"]) if d.get("messages") else None
    d["open_pr"] = bool(d.get("open_pr"))
    return Job(**d)


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ── submitting ───────────────────────────────────────────────────────────────

def submit(task: str, open_pr: bool = False, mode: str = "auto", store: JobStore | None = None,
           spawn: bool = True, budget: float | None = None) -> Job:
    from agent.worktree import capture_tree, repo_root
    root = repo_root()
    if not root:
        raise RuntimeError("background jobs need a git repository with at least one commit")
    store = store or JobStore()
    job = store.create(task, root, capture_tree(root), mode=mode, open_pr=open_pr, budget=budget)
    if spawn:
        start_process(job.id)
    return job


def start_process(job_id: str):
    """Launch `deimos job-run <id>` detached from this terminal."""
    os.makedirs(LOG_DIR, exist_ok=True)
    log = open(LOG_DIR / f"{job_id}.log", "ab")
    main_py = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")
    kwargs = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([sys.executable, main_py, "job-run", job_id], **kwargs)


# ── running (inside the detached process) ───────────────────────────────────

def _sanitize(messages: list) -> list:
    """Drop a trailing tool call whose result was never saved (the crash happened mid-step)."""
    from agent.context import _count_tool_calls, _count_tool_results
    msgs = list(messages or [])
    while msgs:
        last = msgs[-1]
        if last["role"] == "assistant" and _count_tool_calls(last):
            msgs.pop()
            continue
        if last["role"] == "user" and not _count_tool_results(last):
            msgs.pop()  # an unanswered user message: it gets re-sent as the resume note
            continue
        break
    if msgs and msgs[-1]["role"] == "user":
        msgs.append({"role": "assistant", "content": "(interrupted)"})
    return msgs


def _git(cwd, *args, check=True):
    proc = subprocess.run(["git", "-c", "user.name=Deimos", "-c", "user.email=deimos@localhost",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=300)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {(proc.stderr or proc.stdout).strip()[-400:]}")
    return proc.stdout.strip()


def prepare_worktree(job: Job, store: JobStore) -> str:
    import tempfile
    path = job.worktree or os.path.join(tempfile.gettempdir(), "deimos-jobs", f"{os.path.basename(job.repo)}-{job.id}")
    if os.path.isfile(os.path.join(path, ".git")) \
            and _git(path, "rev-parse", "--verify", "-q", "HEAD", check=False):
        store.update(job.id, worktree=path)  # may be missing if the crash came right after creating it
        return path
    if os.path.isdir(path) and os.listdir(path):  # no longer a checkout: keep the files, start a new one
        shutil.move(path, f"{path}.old-{int(time.time())}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _git(job.repo, "worktree", "prune")  # a deleted folder stays registered and blocks its branch
    branch_exists = _git(job.repo, "rev-parse", "--verify", "-q", f"refs/heads/{job.branch}", check=False)
    if branch_exists:
        _git(job.repo, "worktree", "add", "--quiet", path, job.branch)
    else:
        _git(job.repo, "worktree", "add", "--quiet", "-b", job.branch, path, job.base or "HEAD")
    store.update(job.id, worktree=path)
    return path


def build_headless_agent(ui, mode: str = "auto", llm=None):
    from agent.core import Agent
    from agent.permissions import Permissions
    from llm.providers import create_client
    from main import load_system_prompt
    from memory.null import NullMemory
    from tools.registry import ToolRegistry
    return Agent(ui=ui, llm=llm or create_client(), tools=ToolRegistry(), system_prompt=load_system_prompt(),
                 memory=NullMemory("background job"), plan_mode=False, permissions=Permissions(ui, mode=mode))


def _title(job: Job) -> str:
    return (job.task.strip().splitlines() or ["(no description)"])[0]


def finish(job: Job, worktree: str) -> tuple[str | None, str | None]:
    """Commit the job's changes; push and open a PR if asked. Returns (commit sha, PR url)."""
    _git(worktree, "add", "-A", "--", ".", ":(exclude).deimos")  # not its traces, checkpoints and saved outputs
    if _git(worktree, "diff", "--cached", "--name-only"):
        _git(worktree, "commit", "-q", "-m", f"Deimos: {_title(job)[:60]}\n\nBackground job {job.id}.")
    elif not job.base or _git(worktree, "rev-parse", "HEAD") == job.base:
        return None, None  # nothing now, and nothing committed by the agent or an earlier run
    sha = _git(worktree, "rev-parse", "HEAD")
    if not job.open_pr:
        return sha, None
    _git(worktree, "push", "-u", "origin", job.branch)
    body = (f"Opened by a Deimos background job ({job.id}).\n\nTask:\n\n> "
            + job.task.replace("\n", "\n> ") + "\n\nReview the changes before merging.")
    proc = subprocess.run(["gh", "pr", "create", "--head", job.branch, "--title", _title(job)[:70],
                           "--body", body], cwd=worktree, capture_output=True, text=True)
    if proc.returncode != 0:
        existing = re.search(r"https://\S+/pull/\d+", proc.stderr or "")
        if existing and "already exists" in proc.stderr:  # opened by an earlier run of this job
            return sha, existing.group(0)
        raise RuntimeError(f"gh pr create failed: {(proc.stderr or proc.stdout).strip()[-400:]}")
    return sha, proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else None


class BudgetReached(Exception):
    pass


def run_job(job_id: str, store: JobStore | None = None, llm=None) -> Job:
    store = store or JobStore()
    job = store.get(job_id)
    if job is None:
        raise RuntimeError(f"no job {job_id}")
    with store.running(job.id) as mine:
        job = store.get(job.id)
        return _run_locked(job, store, llm) if mine else job


def _run_locked(job: Job, store: JobStore, llm=None) -> Job:
    from agent.headless import HeadlessUI
    from llm.costs import METER
    import settings as settings_mod

    if job.status in ("done", "failed", "cancelled"):
        return job
    store.update(job.id, status="running", pid=os.getpid(), attempts=job.attempts + 1, error=None)
    ui = HeadlessUI(on_event=lambda kind, data: store.add_event(job.id, kind, data))
    original_cwd = os.getcwd()
    try:
        worktree = prepare_worktree(job, store)
        os.chdir(worktree)
        settings_mod.reload_settings()
        agent = build_headless_agent(ui, mode=job.mode, llm=llm)
        agent.on_iteration = lambda: store.update(job.id, messages=agent.ctx.messages)
        prompt = job.task
        if job.messages:
            for msg in _sanitize(job.messages):
                agent.ctx._messages.append(msg)
            prompt = f"{RESUME_NOTE}\n\nThe task:\n{job.task}"  # the saved history may no longer start with it
            store.add_event(job.id, "resumed", {"messages": len(agent.ctx.messages)})
        if job.budget:
            METER.set_limit("task", job.budget)
        agent.run(prompt)
        if agent.budget_stop:  # unfinished: don't commit it or open a PR; `jobs resume` continues it
            store.update(job.id, messages=agent.ctx.messages)
            raise BudgetReached(f"{agent.budget_stop}. The unfinished work is in {worktree}. "
                                f"Continue with: deimos jobs resume {job.id} --budget <amount>")
        sha, pr = finish(job, worktree)
        store.update(job.id, status="done", result=ui.final_text, pr_url=pr, messages=agent.ctx.messages)
        store.add_event(job.id, "finished", {"commit": sha, "pr": pr})
    except BaseException as e:
        store.update(job.id, status="failed", error=f"{type(e).__name__}: {e}")
        store.add_event(job.id, "failed", {"error": str(e)})
        if not isinstance(e, Exception):
            raise
    finally:
        os.chdir(original_cwd)
        settings_mod.reload_settings()
    return store.get(job.id)


# ── CLI ──────────────────────────────────────────────────────────────────────

def _ago(t: float) -> str:
    s = int(time.time() - t)
    return f"{s}s" if s < 60 else f"{s // 60}m" if s < 3600 else f"{s // 3600}h" if s < 86400 else f"{s // 86400}d"


def cli_list(store: JobStore | None = None) -> str:
    store = store or JobStore()
    jobs = [store.refresh(j) for j in store.list()]
    if not jobs:
        return "No background jobs. Start one with: deimos bg \"<task>\""
    lines = [f"{'id':<9} {'status':<12} {'age':>5}  task"]
    for j in jobs:
        extra = f"  {j.pr_url}" if j.pr_url else (f"  branch {j.branch}" if j.status == "done" else "")
        lines.append(f"{j.id:<9} {j.status:<12} {_ago(j.created):>5}  {_title(j)[:60]}{extra}")
    if any(j.status == "interrupted" for j in jobs):
        lines.append("\nInterrupted jobs can continue from their last step: deimos jobs resume --all")
    return "\n".join(lines)


def cli_show(job_id: str, store: JobStore | None = None) -> str:
    store = store or JobStore()
    job = store.get(job_id)
    if not job:
        return f"No job {job_id}."
    job = store.refresh(job)
    out = [f"Job {job.id}: {job.status}", f"Task: {job.task}", f"Branch: {job.branch}",
           f"Worktree: {job.worktree or '-'}", f"Runs: {job.attempts}"]
    if job.pr_url:
        out.append(f"PR: {job.pr_url}")
    if job.error:
        out.append(f"Error: {job.error}")
    out.append("\nJournal:")
    for e in store.events(job.id, limit=40):
        detail = e.get("name") or e.get("message") or e.get("text") or e.get("result") or e.get("error") or ""
        out.append(f"  {time.strftime('%H:%M:%S', time.localtime(e['time']))} {e['kind']:<20} {str(detail)[:90]}")
    if job.result:
        out.append("\nFinal answer:\n" + job.result)
    return "\n".join(out)


def cli_resume(target: str, store: JobStore | None = None, budget: float | None = None) -> str:
    store = store or JobStore()
    jobs = [store.refresh(j) for j in store.list(200)] if target == "--all" else [
        store.refresh(j) for j in [store.get(target)] if j]
    started = []
    for job in jobs:
        if job and job.status in ("interrupted", "queued") or (job and target != "--all" and job.status == "failed"):
            if job.status == "failed":
                store.update(job.id, status="interrupted")
            if budget:
                store.update(job.id, budget=budget)
            start_process(job.id)
            started.append(job.id)
    return f"Resumed: {', '.join(started)}" if started else "Nothing to resume."
