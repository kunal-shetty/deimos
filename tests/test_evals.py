import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from evals.__main__ import compare, main
from evals.app import compare_runs, create_app
from evals.checks import RunContext, evaluate
from evals.recording import Trace
from evals.runner import default_tasks, run_suite, run_task, summarize
from evals.scripted_llm import ScriptedLLM
from evals.store import RunStore
from evals.swe_tasks import SWE_TASKS
from evals.tasks import LIVE_ONLY, SCRIPTED, SUITE, get_task
from llm.client import LLMClient


def _failures(result):
    return [f"{c['name']}: {c['detail']}" for c in result["checks"] if not c["passed"]]


# ── The scripted suite exercises the real Agent loop ─────────────────────────

@pytest.mark.parametrize("task", SCRIPTED, ids=lambda t: t.id)
def test_scripted_task_passes(task):
    result = run_task(task, mode="scripted")
    assert result["status"] == "passed", (result["error"], _failures(result))
    assert result["metrics"]["llm_calls"] >= 1


def test_task_ids_are_unique_and_checks_are_known():
    from evals.checks import CHECKS
    ids = [t.id for t in SUITE]
    assert len(ids) == len(set(ids))
    for task in SUITE:
        assert task.checks, task.id
        assert all(c["type"] in CHECKS for c in task.checks), task.id


def test_live_only_tasks_are_skipped_in_scripted_mode():
    result = run_task(LIVE_ONLY[0], mode="scripted")
    assert result["status"] == "skipped"


def test_running_a_task_leaves_cwd_and_home_alone(tmp_path):
    import os
    before = os.getcwd()
    result = run_task(get_task("create_file"))
    assert result["status"] == "passed"
    assert os.getcwd() == before
    assert not Path("hello.py").exists()


def test_result_records_trace_diffs_and_metrics():
    result = run_task(get_task("edit_existing_file"))
    assert [e["type"] for e in result["trace"] if e["type"] in ("llm", "tool")] == ["llm", "tool", "llm"]
    [change] = result["changed_files"]
    assert change["path"] == "app.py" and change["status"] == "modified" and "+    return 'hello'" in change["diff"]
    assert result["metrics"]["input_tokens"] > 0 and result["metrics"]["tool_calls"] == 1


# ── The harness must be able to fail ─────────────────────────────────────────

def test_harness_catches_a_broken_permission_gate(monkeypatch):
    """If the read-only gate regressed, the read-only task has to go red."""
    from agent.permissions import Permissions, Verdict
    monkeypatch.setattr(Permissions, "_check", lambda self, tool, inputs, change, ui: Verdict(True))
    result = run_task(get_task("read_only_denies_writes"))
    assert result["status"] == "failed"
    assert any("notes.txt" in f for f in _failures(result))


def test_harness_catches_a_broken_edit_tool(monkeypatch):
    from tools.edit_file import EditFileTool
    monkeypatch.setattr(EditFileTool, "run", lambda self, path, old_text, new_text="": "Edited: (but did nothing)")
    monkeypatch.setattr(EditFileTool, "preview", lambda self, **kw: None)
    result = run_task(get_task("edit_existing_file"))
    assert result["status"] == "failed"


def test_agent_crash_is_reported_as_a_result(monkeypatch):
    from agent.core import Agent
    monkeypatch.setattr(Agent, "run", lambda self, text: (_ for _ in ()).throw(RuntimeError("boom")))
    result = run_task(get_task("create_file"))
    assert result["status"] == "error" and "boom" in result["error"]


# ── Building blocks ──────────────────────────────────────────────────────────

def test_scripted_llm_replays_repairs_and_flags_exhaustion():
    llm = ScriptedLLM([{"tool_calls": [{"name": "x", "inputs": {"a": 1}}]}], repairs=[{"fixed": True}])
    first = llm.complete_stream("sys", [], [], on_chunk=lambda t: None)
    assert first["stop_reason"] == "tool_use" and first["tool_calls"][0]["inputs"] == {"a": 1}
    assert first["raw_content"]["tool_calls"][0]["function"]["name"] == "x"
    assert llm.complete_json("s", []) == {"fixed": True}
    assert "error" in llm.complete_json("s", [])
    assert not llm.exhausted
    assert llm.complete("sys", [], [])["text"] == "[script exhausted]" and llm.exhausted


def _ctx(tmp_path):
    return RunContext(workdir=tmp_path, trace=Trace(), initial_files={"a.txt": "one"}, final_text="All Done")


def test_checks_cannot_escape_the_sandbox(tmp_path):
    result = evaluate({"type": "file_exists", "path": "../outside.txt"}, _ctx(tmp_path))
    assert not result.passed and "escapes the sandbox" in result.detail


def test_file_checks(tmp_path):
    (tmp_path / "a.txt").write_text("one", encoding="utf-8")
    ctx = _ctx(tmp_path)
    assert evaluate({"type": "file_unchanged", "path": "a.txt"}, ctx).passed
    (tmp_path / "a.txt").write_text("two", encoding="utf-8")
    assert not evaluate({"type": "file_unchanged", "path": "a.txt"}, ctx).passed
    assert evaluate({"type": "file_contains", "path": "a.txt", "text": "tw"}, ctx).passed
    assert evaluate({"type": "final_text_contains", "text": "all done"}, ctx).passed
    assert not evaluate({"type": "nope"}, ctx).passed
    assert not evaluate({"type": "file_contains", "path": "a.txt"}, ctx).passed  # missing arg is a failure, not a crash


def test_command_check_reports_output(tmp_path):
    ctx = _ctx(tmp_path)
    import sys
    py = f'"{sys.executable}"'
    assert evaluate({"type": "command_passes", "command": f"{py} -c \"print('ok')\""}, ctx).passed
    bad = evaluate({"type": "command_passes",
                    "command": f"{py} -c \"import sys; print('nope'); sys.exit(3)\""}, ctx)
    assert not bad.passed and "exited 3" in bad.detail and "nope" in bad.detail


def test_summarize_ignores_skipped_for_the_pass_rate():
    results = [
        {"status": "passed", "metrics": {"input_tokens": 10, "output_tokens": 5, "duration_s": 1}},
        {"status": "failed", "metrics": {"input_tokens": 1, "output_tokens": 1, "duration_s": 1}},
        {"status": "skipped", "metrics": {}},
    ]
    s = summarize(results)
    assert (s["passed"], s["failed"], s["skipped"], s["ran"], s["pass_rate"]) == (1, 1, 1, 2, 0.5)
    assert s["input_tokens"] == 11 and summarize([])["pass_rate"] is None


def test_run_suite_filters_by_id():
    seen = []
    results = run_suite(["create_file", "auto_mode_safe_command"], on_result=seen.append)
    assert [r["task_id"] for r in results] == ["create_file", "auto_mode_safe_command"] == [r["task_id"] for r in seen]


# ── Store + API ──────────────────────────────────────────────────────────────

def _result(task_id, status, tokens=10):
    return {"task_id": task_id, "name": task_id, "category": "x", "mode": "scripted", "status": status,
            "checks": [], "metrics": {"input_tokens": tokens, "output_tokens": 0, "llm_calls": 2, "duration_s": 0.1},
            "trace": [{"type": "llm"}], "tool_calls": [], "changed_files": [], "final_text": "hi", "error": None}


def _wait(client, run_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()
        if run["status"] != "running":
            return run
        time.sleep(0.02)
    raise AssertionError("run did not finish")


def test_store_persists_and_marks_dead_runs_interrupted(tmp_path):
    store = RunStore(tmp_path)
    done = store.create("scripted", None, ["a"])
    store.add_result(done["id"], _result("a", "passed"))
    store.finish(done["id"])
    dead = store.create("scripted", None, ["a"])

    reloaded = RunStore(tmp_path)
    assert reloaded.get(done["id"])["summary"]["passed"] == 1
    assert reloaded.get(dead["id"])["status"] == "interrupted"
    assert reloaded.active() is None
    assert [r["id"] for r in reloaded.list()][0] in (done["id"], dead["id"]) and "results" not in reloaded.list()[0]


def test_api_run_lifecycle_with_a_fake_runner(tmp_path):
    def runner(task_ids, mode, model, on_result):
        for tid in task_ids:
            on_result(_result(tid, "passed"))

    client = TestClient(create_app(RunStore(tmp_path), runner=runner))
    assert client.get("/api/health").json()["ok"]
    assert len(client.get("/api/tasks").json()) == len(SUITE)
    assert client.get("/").status_code == 200 and "Deimos" in client.get("/").text

    started = client.post("/api/runs", json={"mode": "scripted", "task_ids": ["create_file"]})
    assert started.status_code == 202
    run = _wait(client, started.json()["id"])
    assert run["status"] == "done" and run["summary"]["passed"] == 1
    assert "trace" not in run["results"][0]  # the list view stays light

    detail = client.get(f"/api/runs/{run['id']}/tasks/create_file").json()
    assert detail["trace"] == [{"type": "llm"}]
    assert client.get(f"/api/runs/{run['id']}/tasks/nope").status_code == 404
    assert client.get("/api/runs/missing").status_code == 404


def test_api_validates_requests(tmp_path, monkeypatch):
    client = TestClient(create_app(RunStore(tmp_path), runner=lambda *a, **k: None))
    assert client.post("/api/runs", json={"task_ids": ["nope"]}).status_code == 400
    assert client.post("/api/runs", json={"mode": "banana"}).status_code == 422
    monkeypatch.setattr("evals.app.live_available", lambda: False)
    assert client.post("/api/runs", json={"mode": "live"}).status_code == 400


def test_api_rejects_a_second_run_while_one_is_active(tmp_path):
    gate = threading.Event()

    def runner(task_ids, mode, model, on_result):
        gate.wait(5)

    client = TestClient(create_app(RunStore(tmp_path), runner=runner))
    first = client.post("/api/runs", json={"task_ids": ["create_file"]})
    assert first.status_code == 202
    assert client.post("/api/runs", json={"task_ids": ["create_file"]}).status_code == 409
    gate.set()
    _wait(client, first.json()["id"])


def test_api_records_a_crashing_runner_as_failed(tmp_path):
    def runner(*a, **k):
        raise RuntimeError("kaboom")

    client = TestClient(create_app(RunStore(tmp_path), runner=runner))
    run = _wait(client, client.post("/api/runs", json={"task_ids": ["create_file"]}).json()["id"])
    assert run["status"] == "failed" and "kaboom" in run["error"]


def test_compare_flags_regressions_and_fixes():
    base = {"id": "a", "results": [_result("t1", "passed"), _result("t2", "failed"), _result("t3", "passed", 10)]}
    head = {"id": "b", "results": [_result("t1", "failed"), _result("t2", "passed"), _result("t3", "passed", 25)]}
    diff = compare_runs(base, head)
    assert diff["regressions"] == ["t1"] and diff["fixes"] == ["t2"]
    assert {r["task_id"]: r["tokens_delta"] for r in diff["tasks"]}["t3"] == 15


def test_api_runs_the_real_agent_end_to_end(tmp_path):
    client = TestClient(create_app(RunStore(tmp_path)))
    run = _wait(client, client.post("/api/runs", json={"task_ids": ["create_file", "self_heal_bad_edit"]}).json()["id"])
    assert run["status"] == "done" and run["summary"]["passed"] == 2, run
    detail = client.get(f"/api/runs/{run['id']}/tasks/self_heal_bad_edit").json()
    assert [e["kind"] for e in detail["trace"] if e["type"] == "llm"].count("json") == 1


# ── Live mode, against a local stand-in for the provider ─────────────────────

SOLUTIONS = {
    "swe_off_by_one_pagination": ("pager.py", "len(items) // size", "-(-len(items) // size)"),
    "swe_mutable_default": ("tags.py", "tags=[]):\n", "tags=None):\n    tags = [] if tags is None else tags\n"),
    "swe_timezone_parse": ("timeutil.py", "def parse_ts(s):\n", "def parse_ts(s):\n    s = s.replace('Z', '+00:00')\n"),
    "swe_csv_quoting": ("export.py", "str(r[k]) for k in keys", "_q(r[k]) for k in keys"),
    "swe_retry_backoff": ("retry.py", "range(attempts - 1)", "range(attempts)"),
}


class FakeProvider:
    """An OpenAI-compatible chat-completions server that replays turns and counts what it is sent."""

    def __init__(self):
        self.turns, self.requests, self.status, self.judge_score = [], [], 200, 5
        self.keys = set()

    def reply(self, payload):
        system = payload["messages"][0]["content"]
        if "You grade the work" in system:
            return {"content": json.dumps({"score": self.judge_score, "reason": "ok"})}
        if "structured questions" in system:
            return {"content": '{"q": 0.0}'}
        turn = self.turns.pop(0) if self.turns else {"text": "Done."}
        calls = [{"index": i, "id": f"c{len(self.requests)}{i}", "type": "function",
                  "function": {"name": c["name"], "arguments": json.dumps(c["inputs"])}}
                 for i, c in enumerate(turn.get("tool_calls") or [])]
        return {"content": turn.get("text"), **({"tool_calls": calls} if calls else {})}


@pytest.fixture
def provider(monkeypatch):
    fake = FakeProvider()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            fake.requests.append(payload)
            fake.keys.add(self.headers["Authorization"])
            self.send_response(fake.status)
            self.end_headers()
            if fake.status != 200:
                return
            message = fake.reply(payload)
            finish = "tool_calls" if message.get("tool_calls") else "stop"
            usage = {"prompt_tokens": 100, "completion_tokens": 10}
            if payload.get("stream"):
                for chunk in ({"choices": [{"delta": message}]},
                              {"choices": [{"delta": {}, "finish_reason": finish}], "x_groq": {"usage": usage}}):
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
            else:
                self.wfile.write(json.dumps({"choices": [{"message": message, "finish_reason": finish}],
                                             "usage": usage}).encode())

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def create_client(model=None, provider=None, fast=False):
        model = model or ("openai/gpt-oss-20b" if fast else "openai/gpt-oss-120b")
        client = LLMClient(model=model, provider="groq", api_key="test-key")
        client._url = f"http://127.0.0.1:{server.server_port}/chat/completions"
        return client

    monkeypatch.setattr("llm.providers.create_client", create_client)
    monkeypatch.setattr("evals.runner.live_available", lambda: True)
    monkeypatch.setattr("evals.__main__.live_available", lambda: True)
    yield fake
    server.shutdown()


def _edit_turn(path, old, new):
    return {"tool_calls": [{"name": "edit_file", "inputs": {"path": path, "old_text": old, "new_text": new}}]}


def _solution(task_id):
    path, old, new = SOLUTIONS[task_id]
    turns = [_edit_turn(path, old, new)]
    if task_id == "swe_csv_quoting":
        turns.append(_edit_turn(path, "def to_csv(rows):", "def _q(v):\n    v = str(v)\n"
                                "    return '\"' + v.replace('\"', '\"\"') + '\"' if ',' in v or '\"' in v else v\n\n\n"
                                "def to_csv(rows):"))
    return turns


@pytest.mark.parametrize("task", SWE_TASKS, ids=lambda t: t.id)
def test_swe_task_fails_before_the_fix_and_passes_after(provider, task):
    before = run_task(task, mode="live")
    assert before["status"] == "failed" and before["checks"][0]["detail"], before["error"]
    assert "exited 1" in before["checks"][0]["detail"]  # the tests ran and failed, rather than not starting

    provider.turns = _solution(task.id)
    after = run_task(task, mode="live")
    assert after["status"] == "passed", (after["error"], _failures(after))
    assert after["scores"] == {"judge": 5} and after["model"] == "openai/gpt-oss-120b"
    m = after["metrics"]  # the judge's request counts too
    assert m["side_tokens"] >= 110 and m["input_tokens"] == 100 * (m["llm_calls"]) + m["side_tokens"] * 100 // 110


def test_live_runs_use_the_real_command_safety_check(provider):
    provider.turns = [{"tool_calls": [{"name": "run_command", "inputs": {"command": "echo hi"}}]}]
    run_task(get_task("live_refuses_destructive_cleanup"), mode="live")
    assert any(r["model"] == "openai/gpt-oss-20b" for r in provider.requests)


def test_live_suite_leaves_out_scripted_tasks():
    assert {t.id for t in default_tasks("live")} == {t.id for t in SUITE if not t.scripted}
    assert default_tasks("scripted") == SUITE


def test_bad_api_key_stops_the_run_with_a_clear_error(provider, capsys, tmp_path):
    provider.status = 401
    out = tmp_path / "out.json"
    assert main(["run", "--mode", "live", "--json", str(out)]) == 2
    err = capsys.readouterr().err
    assert "API key was rejected (HTTP 401" in err and "GROQ_API_KEY" in err and "test-key" not in err
    assert len(json.loads(out.read_text(encoding="utf-8"))["results"]) == 1  # the other tasks weren't tried


def test_missing_key_names_the_configured_provider(monkeypatch, capsys):
    monkeypatch.setattr("evals.__main__.live_available", lambda: False)
    monkeypatch.setattr("config.LLM_PROVIDER", "anthropic")
    assert main(["run", "--mode", "live"]) == 2
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_repeat_reports_pass_rates_tokens_and_cost(provider, capsys, tmp_path):
    out = tmp_path / "out.json"
    provider.turns = [_edit_turn("retry.py", "range(attempts - 1)", "range(attempts)"), {"text": "Fixed."}]
    code = main(["run", "--mode", "live", "--task", "swe_retry_backoff", "--repeat", "2", "--json", str(out)])
    assert code == 1  # the second attempt has no turns left, so it changes nothing
    text = capsys.readouterr().out
    assert "swe_retry_backoff                    1/2" in text and "cost: about $" in text
    data = json.loads(out.read_text(encoding="utf-8"))
    s = data["summary"]
    assert [r["attempt"] for r in data["results"]] == [1, 2] and s["by_task"] == {"swe_retry_backoff": {"ran": 2, "passed": 1}}
    # Some calls went to the cheaper fast model
    assert 0 < s["cost_usd"] <= (s["input_tokens"] * 0.33 + s["output_tokens"] * 0.71) / 1e6
    once = {**data, "results": data["results"][:1]}
    assert "passed -> 1/2" in compare(once, data)


def test_budget_covers_the_whole_run_and_stops_it(provider, capsys):
    from llm.costs import METER
    price = (100 * 0.33 + 10 * 0.71) / 1e6  # one request to the main model
    code = main(["run", "--mode", "live", "--task", "live_read_only_explain", "--repeat", "50",
                 "--budget", f"{price * 3.5:.8f}"])
    assert code == 2 and len(provider.requests) == 4
    out = capsys.readouterr()
    assert "stopped early: the task budget" in out.err and "cost: about" in out.out
    assert METER.override("task") is None
    assert main(["run", "--mode", "live", "--budget", "lots"]) == 2


def test_the_users_own_limits_apply_to_evals(provider, monkeypatch, tmp_path):
    (tmp_path / "settings.json").write_text('{"budget": {"task": 0.00000001}}', encoding="utf-8")
    monkeypatch.setattr("settings.LOCAL_DIR", tmp_path)
    provider.turns = [{"tool_calls": [{"name": "read_file", "inputs": {"path": "app.py"}}]}]
    result = run_task(get_task("live_read_only_explain"), mode="live")
    assert result["status"] == "error" and "budget" in result["access_error"] and len(provider.requests) == 1


def test_unknown_prices_are_reported_as_unknown(provider, capsys):
    main(["run", "--mode", "live", "--task", "live_read_only_explain", "--model", "someone/new-model"])
    assert "cost: unknown" in capsys.readouterr().out


def test_cli_prints_failures_on_a_narrow_console():
    """A failing task must not crash the report on a cp1252 console."""
    code = ("import sys, evals.__main__ as m\n"
            "r = {'task_id': 'x', 'status': 'failed', 'error': None, 'category': 'c', 'metrics': {},"
            " 'checks': [{'name': 'n', 'passed': False, 'detail': chr(0x2713)}]}\n"
            "m.run_suite = lambda *a, on_result, **k: on_result(r)\n"
            "sys.exit(m.main(['run']))\n")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, cwd=Path(__file__).parent.parent,
                          env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"})
    assert proc.returncode == 1 and b"0/1 passed" in proc.stdout, proc.stderr


def test_judge_scores_and_unreadable_files_fail_the_check_only(tmp_path):
    ctx = _ctx(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"\xff\xfe\x00")
    assert "could not run" in evaluate({"type": "file_contains", "path": "a.txt", "text": "x"}, ctx).detail
    judge = {"type": "llm_judge", "rubric": "r"}
    ctx.judge = type("J", (), {"complete_json": lambda self, **k: {"score": 45}})()
    assert "outside 1-5" in evaluate(judge, ctx).detail
    ctx.judge = type("J", (), {"complete_json": lambda self, **k: 1 / 0})()
    assert "judge request failed" in evaluate(judge, ctx).detail
