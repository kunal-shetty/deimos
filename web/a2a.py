"""
A2A server: other agents can hand Deimos coding tasks over the Agent2Agent
protocol.

    deimos a2a [--port 8421]            # serves this repository

Serves an agent card at /.well-known/agent-card.json (and the older
/.well-known/agent.json) and a JSON-RPC 2.0 endpoint at / with:

  message/send   start a task (runs as a background job: own worktree and
                 branch, headless, journaled); blocking=true waits for it
  tasks/get      current state, and the final answer as a text artifact
  tasks/cancel   stop a task that hasn't finished

Tasks run code, so the server binds to 127.0.0.1 and requires the bearer
token stored in ~/.deimos/a2a_token (created on first start).
"""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from auth.manager import write_private
from config import LOCAL_DIR

TOKEN_FILE = LOCAL_DIR / "a2a_token"
PROTOCOL_VERSION = "0.3.0"
STATE = {"queued": "submitted", "running": "working", "interrupted": "working", "done": "completed",
         "failed": "failed", "cancelled": "canceled"}


def load_token() -> str:
    try:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if token:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(32)
    write_private(TOKEN_FILE, token)
    return token


def agent_card(base_url: str) -> dict:
    try:
        from importlib.metadata import version
        ver = version("deimos")
    except Exception:
        ver = "dev"
    return {
        "name": "Deimos",
        "description": ("Autonomous coding agent. Give it a coding task for the repository it serves; it works "
                        "on a new git branch, runs the project's checks and reports what it changed."),
        "url": base_url.rstrip("/") + "/",
        "version": ver,
        "protocolVersion": PROTOCOL_VERSION,
        "preferredTransport": "JSONRPC",
        "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
        "security": [{"bearer": []}],
        "skills": [{
            "id": "coding-task",
            "name": "Coding task",
            "description": "Implement a feature, fix a bug or refactor code in the served repository.",
            "tags": ["code", "git", "tests"],
            "examples": ["Fix the failing test in tests/test_dates.py", "Add a --json flag to the CLI"],
        }],
    }


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat()


def job_to_task(job) -> dict:
    state = STATE.get(job.status, "unknown")
    task = {"kind": "task", "id": job.id, "contextId": job.id,
            "status": {"state": state, "timestamp": _iso(job.updated)},
            "metadata": {"branch": job.branch, "pr": job.pr_url}}
    if job.status == "done":
        task["artifacts"] = [{"artifactId": f"{job.id}-answer", "name": "answer",
                              "parts": [{"kind": "text", "text": job.result or "(no answer)"}]}]
    if job.status == "failed":
        task["status"]["message"] = {"role": "agent", "kind": "message", "messageId": f"{job.id}-error",
                                     "parts": [{"kind": "text", "text": job.error or "failed"}]}
    return task


def _error(id_, code: int, message: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}})


def create_app(token: str | None = None, store=None, submit=None, wait_timeout: int = 1800) -> FastAPI:
    from agent import jobs as jobs_mod

    store = store or jobs_mod.JobStore()
    submit = submit or (lambda text: jobs_mod.submit(text, store=store))
    token = token or load_token()
    app = FastAPI(title="Deimos A2A")

    @app.get("/.well-known/agent-card.json")
    @app.get("/.well-known/agent.json")
    def card(request: Request):
        return agent_card(str(request.base_url))

    @app.post("/")
    async def rpc(request: Request):
        if request.headers.get("authorization") != f"Bearer {token}":
            return JSONResponse({"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32001, "message": "missing or wrong bearer token"}},
                                status_code=401)
        try:
            body = await request.json()
        except ValueError:
            return _error(None, -32700, "parse error")
        if not isinstance(body, dict):
            return _error(None, -32600, "invalid request")
        id_, method, params = body.get("id"), body.get("method"), body.get("params") or {}
        if not isinstance(params, dict):
            return _error(id_, -32602, "params must be an object")
        if method == "message/send":
            message = params.get("message")
            parts = message.get("parts") if isinstance(message, dict) else None
            text = "\n".join(str(p.get("text") or "") for p in (parts if isinstance(parts, list) else [])
                             if isinstance(p, dict) and p.get("kind", p.get("type")) == "text").strip()
            if not text:
                return _error(id_, -32602, "message has no text parts")
            try:
                job = submit(text)
            except Exception as e:
                return _error(id_, -32603, f"could not start the task: {e}")
            configuration = params.get("configuration")
            if isinstance(configuration, dict) and configuration.get("blocking"):
                deadline = time.time() + wait_timeout
                while time.time() < deadline:
                    job = store.refresh(store.get(job.id))
                    if job.status in ("done", "failed", "cancelled"):
                        break
                    await asyncio.sleep(2)
            return {"jsonrpc": "2.0", "id": id_, "result": job_to_task(store.get(job.id))}
        if method in ("tasks/get", "tasks/cancel"):
            job = store.get(str(params.get("id", "")))
            if job is None:
                return _error(id_, -32001, "task not found")
            if method == "tasks/cancel":
                job = store.refresh(job)
                if job.status in ("done", "failed", "cancelled"):
                    return _error(id_, -32002, "task is not cancelable")
                if job.status == "running":  # otherwise the pid may belong to another program by now
                    _terminate(job.pid)
                store.update(job.id, status="cancelled")
                job = store.get(job.id)
            return {"jsonrpc": "2.0", "id": id_, "result": job_to_task(store.refresh(job))}
        return _error(id_, -32601, f"method not found: {method}")

    return app


def _terminate(pid: int | None):
    if not pid:
        return
    import signal
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def serve(port: int = 8421, host: str = "127.0.0.1"):
    import uvicorn
    token = load_token()
    print(f"Deimos A2A agent at http://{host}:{port}/ (agent card: /.well-known/agent-card.json)")
    print(f"Clients must send: Authorization: Bearer <token in {TOKEN_FILE}>")
    uvicorn.run(create_app(token), host=host, port=port)
