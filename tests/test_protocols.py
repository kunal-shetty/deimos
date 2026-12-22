import json
import socket
import subprocess
import sys
import textwrap
import time
from unittest.mock import MagicMock

import pytest

from tools.a2a_client import task_text
from tools.mcp_client import MCPManager, connect_all, load_server_configs, tool_name
from tools.registry import ToolRegistry

SERVER = textwrap.dedent('''
    try:
        from mcp.server.mcpserver import MCPServer  # mcp 2.x
    except ImportError:
        from mcp.server.fastmcp import FastMCP as MCPServer
    mcp = MCPServer("calc")

    @mcp.tool()
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    @mcp.tool()
    def shout(text: str) -> str:
        """Upper-case some text."""
        return text.upper()

    @mcp.tool(annotations={"readOnlyHint": True})
    def fail() -> str:
        """Always fails."""
        raise ValueError("boom")

    import sys
    if len(sys.argv) == 1:
        mcp.run()
    else:  # over HTTP, for callers that send the right header
        import uvicorn
        app = mcp.streamable_http_app()

        async def guarded(scope, receive, send):
            if scope["type"] == "http" and dict(scope["headers"]).get(b"x-key") != b"tok":
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
            await app(scope, receive, send)

        uvicorn.run(guarded, host="127.0.0.1", port=int(sys.argv[1]), log_level="error")
''')


@pytest.fixture
def mcp_config(tmp_path, monkeypatch):
    script = tmp_path / "server.py"
    script.write_text(SERVER, encoding="utf-8")
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "calc": {"command": sys.executable, "args": [str(script)]}}}), encoding="utf-8")
    monkeypatch.setattr("config.MCP_SERVERS_FILE", tmp_path / "no-user-file.json")
    return tmp_path


def test_config_merges_user_and_project_files(mcp_config, monkeypatch):
    monkeypatch.setenv("DEIMOS_T", "tok")
    (mcp_config / ".deimos").mkdir()
    (mcp_config / ".deimos" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"web": {"url": "https://x.example/mcp", "headers": {"A": "${DEIMOS_T}"}}}}), encoding="utf-8")
    servers = load_server_configs(str(mcp_config))
    assert set(servers) == {"calc", "web"}
    assert tool_name("my server", "do.thing") == "mcp__my_server__do_thing"


def test_stdio_server_tools_become_deimos_tools(mcp_config):
    registry = ToolRegistry()
    status = connect_all(registry, cwd=str(mcp_config))
    try:
        assert status == {"calc": "connected, 3 tool(s)"}, status
        assert registry.mcp_tool_names() == ["mcp__calc__add", "mcp__calc__fail", "mcp__calc__shout"]
        assert registry.is_deferred("mcp__calc__add")  # loaded on demand like other extras
        assert registry.dispatch("mcp__calc__add", {"a": 2, "b": 40}) == "42"
        assert registry.dispatch("mcp__calc__shout", {"text": "hi"}) == "HI"
        assert "[MCP server: calc] Add two numbers." in registry.get("mcp__calc__add").description
        assert set(registry.get("mcp__calc__add").input_schema["properties"]) == {"a", "b"}
        assert registry.get("mcp__calc__fail").kind == "read"
        assert registry.get("mcp__calc__add").kind == "exec"
        assert registry.dispatch("mcp__calc__fail", {}).startswith("Error:")
    finally:
        from tools.mcp_client import get_manager
        get_manager().close()


def test_http_server_gets_the_configured_headers(mcp_config, monkeypatch):
    monkeypatch.setenv("DEIMOS_T", "tok")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen([sys.executable, str(mcp_config / "server.py"), str(port)])
    try:
        for _ in range(150):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.2)
        manager = MCPManager()
        url = f"http://127.0.0.1:{port}/mcp"
        tools = {t.remote_name: t for t in manager.connect("web", {"url": url, "headers": {"X-Key": "${DEIMOS_T}"}})}
        assert tools["add"].run(a=2, b=40) == "42"
        manager.close()
        with pytest.raises(RuntimeError):
            manager.connect("web", {"url": url})
    finally:
        server.kill()
        server.wait()


def test_unreachable_server_reports_failure(tmp_path, monkeypatch):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "broken": {"command": sys.executable, "args": ["-c", "raise SystemExit(1)"]}}}), encoding="utf-8")
    monkeypatch.setattr("config.MCP_SERVERS_FILE", tmp_path / "none.json")
    monkeypatch.setattr("tools.mcp_client.CONNECT_TIMEOUT", 20)
    status = connect_all(ToolRegistry(), cwd=str(tmp_path))
    assert status["broken"].startswith("failed")


# ── A2A ──────────────────────────────────────────────────────────────────────

def _fake_jobs(tmp_path):
    from agent.jobs import JobStore
    store = JobStore(tmp_path / "jobs.db")

    def submit(text):
        job = store.create(text, str(tmp_path), "base")
        store.update(job.id, status="done", result=f"did: {text}")
        return store.get(job.id)
    return store, submit


def test_a2a_server_card_auth_and_task_lifecycle(tmp_path):
    from fastapi.testclient import TestClient
    from web.a2a import create_app
    store, submit = _fake_jobs(tmp_path)
    client = TestClient(create_app(token="secret", store=store, submit=submit))

    card = client.get("/.well-known/agent-card.json").json()
    assert card["name"] == "Deimos" and card["skills"][0]["id"] == "coding-task"
    assert client.get("/.well-known/agent.json").status_code == 200

    msg = {"jsonrpc": "2.0", "id": 1, "method": "message/send",
           "params": {"message": {"role": "user", "messageId": "m1", "parts": [{"kind": "text", "text": "fix it"}]}}}
    assert client.post("/", json=msg).status_code == 401
    auth = {"Authorization": "Bearer secret"}
    task = client.post("/", json=msg, headers=auth).json()["result"]
    assert task["kind"] == "task" and task["status"]["state"] == "completed"
    assert task_text(task) == "did: fix it"

    got = client.post("/", json={"jsonrpc": "2.0", "id": 2, "method": "tasks/get", "params": {"id": task["id"]}},
                      headers=auth).json()["result"]
    assert got["id"] == task["id"]
    cancel = client.post("/", json={"jsonrpc": "2.0", "id": 3, "method": "tasks/cancel", "params": {"id": task["id"]}},
                         headers=auth).json()
    assert cancel["error"]["code"] == -32002  # already finished
    unknown = client.post("/", json={"jsonrpc": "2.0", "id": 4, "method": "nope"}, headers=auth).json()
    assert unknown["error"]["code"] == -32601


def test_ask_agent_is_outward_and_untrusted():
    tool = ToolRegistry().get("ask_agent")
    assert tool.outward and tool.untrusted_output and tool.kind == "exec"


# ── eval harness ─────────────────────────────────────────────────────────────

def test_llm_judge_check(tmp_path):
    from evals.checks import RunContext, evaluate
    from evals.recording import Trace
    judge = MagicMock()
    judge.complete_json.return_value = {"score": 3, "reason": "special-cases the input"}
    ctx = RunContext(workdir=tmp_path, trace=Trace(), initial_files={}, task_prompt="fix",
                     changed_files=[{"path": "a.py", "status": "modified", "diff": "-x\n+y"}], judge=judge)
    r = evaluate({"type": "llm_judge", "rubric": "be general", "min_score": 4}, ctx)
    assert not r.passed and "judge scored 3/5" in r.detail and ctx.scores["judge"] == [3]
    assert "-x\n+y" in judge.complete_json.call_args.kwargs["messages"][0]["content"]


def test_hidden_tests_are_written_after_the_run():
    from evals.runner import run_task
    from evals.tasks import get_task
    result = run_task(get_task("hidden_tests_judge_the_fix"))
    assert result["status"] == "passed", result["checks"]
    assert all("test_hidden" not in f["path"] for f in result["changed_files"])


def test_swe_tasks_are_live_only_with_hidden_tests_and_a_judge():
    from evals.swe_tasks import SWE_TASKS
    assert len(SWE_TASKS) >= 5
    for t in SWE_TASKS:
        assert not t.scripted and t.hidden_files and any(c["type"] == "llm_judge" for c in t.checks)


def test_compare_reports_changes():
    from evals.__main__ import compare
    def run(status, rate):
        return {"summary": {"pass_rate": rate, "passed": int(rate * 2), "ran": 2, "judge_mean": None,
                            "input_tokens": 10, "output_tokens": 5, "duration_s": 1.0},
                "results": [{"task_id": "a", "status": status}]}
    out = compare(run("failed", 0.5), run("passed", 1.0))
    assert "50%" in out and "100%" in out and "a" in out and "failed -> passed" in out
