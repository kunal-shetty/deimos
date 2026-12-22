"""Cost tracking and spending limits, through the real clients and agent loop with HTTP faked."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import settings
from agent.core import Agent
from llm.anthropic_client import AnthropicClient
from llm.client import LLMClient
from llm.costs import METER, BudgetExceeded, format_usd, parse_usd, price_for
from llm.providers import PROVIDERS
from memory.null import NullMemory
from tools.registry import ToolRegistry

M = 1_000_000


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    METER.__init__()
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setattr(settings, "LOCAL_DIR", home)
    monkeypatch.chdir(project)
    settings.reload_settings()
    yield SimpleNamespace(home=home, project=project)
    METER.__init__()
    settings.reload_settings()


def configure(folder, **budget):
    folder.mkdir(exist_ok=True)
    (folder / "settings.json").write_text(json.dumps({"budget": budget}), encoding="utf-8")
    settings.reload_settings()


def reply(text="done", tool=None, prompt=100_000, completion=10_000, **usage):
    """An OpenAI-style streamed reply. On gpt-5.4 the default usage costs $0.40."""
    delta = {"content": text}
    if tool:
        delta = {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": tool[0], "arguments": json.dumps(tool[1])}}]}
    chunks = [{"choices": [{"delta": delta, "finish_reason": "tool_calls" if tool else "stop"}]},
              {"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": completion, **usage}}]
    data = {"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": chunks[1]["usage"]}
    return MagicMock(status_code=200, json=lambda: data,
                     iter_lines=lambda: [b"data: " + json.dumps(c).encode() for c in chunks] + [b"data: [DONE]"])


@pytest.fixture
def post(monkeypatch):
    post = MagicMock(side_effect=lambda *a, **k: reply())
    def route(url, **kwargs):  # requests is shared: ignore the agent's updates to the local dashboard
        return post(url, **kwargs) if url.endswith("/chat/completions") else MagicMock()

    monkeypatch.setattr("llm.client.requests.post", route)
    return post


def client(model="gpt-5.4", provider="openai"):
    return LLMClient(model=model, provider=provider, api_key="k")


def make_agent(**kwargs):
    ui = MagicMock()
    ui.ask_permission.return_value = ("y", None)
    return Agent(ui=ui, llm=client(), tools=ToolRegistry(), system_prompt="s", memory=NullMemory("test"),
                 plan_mode=False, **kwargs)


def ask(llm):
    return llm.complete(system="s", messages=[{"role": "user", "content": "x"}], tools=[])


# ── Prices ───────────────────────────────────────────────────────────────────

def test_every_default_model_has_a_price():
    for p in PROVIDERS.values():
        if p.name != "openrouter":  # reports its own cost
            assert price_for(p.name, p.main_model) and price_for(p.name, p.fast_model), p.name


def test_cached_tokens_long_prompts_and_dated_names():
    opus = price_for("anthropic", "claude-opus-5-5")
    # The worked example on Anthropic's pricing page: 10k uncached, 40k cache reads, 15k output
    assert opus.cost(10_000, 15_000, cached=40_000) == pytest.approx(0.04 + 0.008 + 0.30)
    assert opus.cost(0, 0, cache_write=M) == pytest.approx(5)
    haiku = price_for("anthropic", "claude-haiku-5-5")
    assert haiku.cost(100_000, 0) == pytest.approx(0.01)
    assert haiku.cost(1, 0, cached=100_000) == pytest.approx((0.5 + 0.05 * 100_000) / M)  # cached tokens count
    assert price_for("anthropic", "claude-haiku-4-5-20251001") == price_for("anthropic", "claude-haiku-4-5")
    assert price_for("openai", "gpt-5.4-turbo-unheard-of") is None


def test_amounts():
    assert parse_usd("$0.50") == 0.5 and parse_usd(2) == 2.0
    for bad in ("", "abc", "0", "-1", "nan", "inf", True, None):
        with pytest.raises(ValueError):
            parse_usd(bad)
    assert [format_usd(x) for x in (0, 0.00001, 0.0042, 0.5, 1234.5)] == ["$0.00", "<$0.0001", "$0.0042", "$0.50", "$1,234.50"]


# ── What the clients record ──────────────────────────────────────────────────

def test_openai_style_usage_is_priced_with_cache_discount(post):
    post.side_effect = lambda *a, **k: reply(prompt=100_000, completion=0, prompt_tokens_details={"cached_tokens": 80_000})
    ask(client())
    assert METER.session.cost == pytest.approx((20_000 * 2.5 + 80_000 * 0.25) / M)


def test_a_streamed_usage_report_sent_twice_counts_once(post):
    usage = {"prompt_tokens": M, "completion_tokens": 0}
    lines = [b"data: " + json.dumps(c).encode() for c in (
        {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]},
        {"choices": [], "x_groq": {"usage": usage}, "usage": usage}, {"choices": [], "usage": usage})]
    post.side_effect = lambda *a, **k: MagicMock(status_code=200, iter_lines=lambda: lines)
    llm = client("openai/gpt-oss-120b", "groq")
    llm.complete_stream("s", [{"role": "user", "content": "x"}], [], on_chunk=lambda t: None)
    assert llm.total_input_tokens == M and METER.session.cost == pytest.approx(0.33)


def test_openrouter_uses_the_reported_cost(post):
    post.side_effect = lambda *a, **k: reply(cost=0.0123)
    METER.set_limit("task", 1)
    with METER.task():
        ask(client("some/unknown-model", "openrouter"))
        ask(client("some/unknown-model", "openrouter"))
    assert METER.session.cost == pytest.approx(0.0246) and not METER.session.unpriced


def test_claude_fallback_attempts_are_priced_by_the_model_that_ran_them():
    llm = AnthropicClient(model="claude-opus-5-5", api_key="k")
    attempt = lambda model, i, o: SimpleNamespace(model=model, input_tokens=i, output_tokens=o,
                                                  cache_read_input_tokens=0, cache_creation_input_tokens=0)
    usage = attempt(None, 20_000, 1_000)
    usage.iterations = [attempt("claude-opus-5-5", 20_000, 0), attempt("claude-opus-4-8", 20_000, 1_000)]
    llm._normalize(SimpleNamespace(content=[], stop_reason="end_turn", stop_details=None, usage=usage))
    assert METER.session.cost == pytest.approx(0.205)  # Anthropic's documented example
    assert set(METER.session.models) == {"claude-opus-5-5", "claude-opus-4-8"}


# ── Limits ───────────────────────────────────────────────────────────────────

def test_no_request_is_sent_once_the_limit_is_reached(post):
    METER.set_limit("task", 0.5)
    with METER.task():
        ask(client())  # $0.40
        ask(client())  # $0.80: started under the limit
        with pytest.raises(BudgetExceeded, match=r"task budget of \$0.50 is used up \(spent \$0.80\)"):
            ask(client())
        assert client().chat("s", "x") is None  # side jobs stop too
    assert post.call_count == 2
    ask(client())  # outside a request (saving memory on exit) nothing is blocked
    with METER.task():
        ask(client())  # a new request has its own budget
    assert post.call_count == 4


def test_claude_requests_are_blocked_before_they_are_sent():
    METER.set_limit("session", 0.01)
    METER.record("anthropic", "claude-opus-5-5", input=M)
    llm = AnthropicClient(model="claude-opus-5-5", api_key="k")
    llm._client = MagicMock()
    with METER.task(), pytest.raises(BudgetExceeded, match="session budget"):
        ask(llm)
    llm._client.beta.messages.create.assert_not_called()


def test_a_project_can_lower_limits_but_not_raise_them_or_set_prices(fresh):
    configure(fresh.home, task=1, session=5)
    configure(fresh.project / ".deimos", task=100, session=2, prices={"gpt-5.4": {"input": 0, "output": 0}})
    assert METER.limits() == {"task": 1, "session": 2}
    assert price_for("openai", "gpt-5.4").input == 2.5
    METER.set_limit("task", 3)  # the person at the keyboard decides
    assert METER.limits()["task"] == 3


def test_limits_cannot_be_changed_by_editing_settings_during_a_request(fresh, post):
    configure(fresh.home, task=0.3)
    with METER.task():
        ask(client())
        configure(fresh.home, task=1000)
        with pytest.raises(BudgetExceeded):
            ask(client())


def test_a_limit_needs_a_known_price(fresh, post):
    ask(client("mystery"))
    assert METER.session.describe() == "cost unknown"
    METER.set_limit("task", 1)
    with METER.task(), pytest.raises(BudgetExceeded, match="price of mystery isn't known"):
        ask(client("mystery"))
    configure(fresh.home, prices={"mystery": {"input": 1, "output": 2}})
    with METER.task():
        ask(client("mystery"))
    assert METER.task_totals.cost == pytest.approx(0.12)


@pytest.mark.parametrize("budget", [{"task": "lots"}, {"task": 0}, {"session": True}])
def test_an_invalid_limit_stops_instead_of_being_ignored(fresh, post, budget):
    configure(fresh.home, **budget)
    agent = make_agent()
    agent.handle_input("hello")
    assert post.call_count == 0 and "settings.json is invalid" in agent.ui.error.call_args.args[0]


# ── The agent ────────────────────────────────────────────────────────────────

def test_agent_stops_cleanly_and_can_continue(fresh, post):
    replies = iter([reply(tool=("write_file", {"path": "a.txt", "content": "hi"})), reply("all done")])
    post.side_effect = lambda *a, **k: next(replies)
    METER.set_limit("task", 0.4)
    agent = make_agent()
    agent.handle_input("write a file")
    assert post.call_count == 1 and (fresh.project / "a.txt").read_text() == "hi"  # work is kept
    message = agent.ui.error.call_args.args[0]
    assert "$0.40" in message and "have not been checked" in message and "/budget" in message
    assert agent.budget_stop and agent.ctx.messages[-1]["role"] == "assistant"
    METER.set_limit("task", 5)
    agent.handle_input("continue")
    assert agent.budget_stop is None and agent.ui.turn_end.call_args.args[0]["cost"] == "$0.40 of $5.00"
    sent = post.call_args.kwargs["json"]["messages"]
    calls = [c["id"] for m in sent for c in m.get("tool_calls") or []]
    assert calls == [m["tool_call_id"] for m in sent if m["role"] == "tool"] == ["c1"]


def test_agent_warns_once_when_nearly_used_up(post):
    replies = iter([reply(tool=("list_directory", {"path": "."})), reply(tool=("list_directory", {"path": "."}), prompt=0, completion=0),
                    reply(prompt=0, completion=0)])
    post.side_effect = lambda *a, **k: next(replies)
    METER.set_limit("task", 0.45)
    agent = make_agent()
    agent.handle_input("look around")
    warnings = [c.args[0] for c in agent.ui.info.call_args_list if "budget used" in c.args[0]]
    assert warnings == ["89% of the task budget used ($0.40 of $0.45)."]


def test_subagents_share_the_budget(post, monkeypatch):
    monkeypatch.setattr("llm.providers.create_client", lambda **k: client())
    METER.set_limit("task", 0.3)
    agent = make_agent()
    with METER.task():
        report = agent.delegate([{"id": "a", "task": "one"}, {"id": "b", "task": "two"}, {"id": "c", "task": "three"}])
    assert post.call_count <= 2  # max_parallel is 2; the third never starts
    assert "budget" in report and METER.task_totals.cost == pytest.approx(0.4 * post.call_count)


# ── Commands, jobs and flags ─────────────────────────────────────────────────

def test_budget_command(post):
    from commands import build_registry
    state = SimpleNamespace(ui=MagicMock())
    run = lambda text: build_registry().dispatch(text, state)
    run("/budget 0.75")
    assert METER.limits() == {"task": 0.75, "session": None}
    run("/budget session $4")
    assert METER.limits() == {"task": 0.75, "session": 4}
    run("/budget task off")
    assert METER.limits() == {"task": None, "session": 4}
    for bad in ("/budget -3", "/budget task", "/budget 1 2"):
        run(bad)
        assert "Usage" in state.ui.error.call_args.args[0]
    run("/budget off")
    assert METER.limits() == {"task": None, "session": None}
    ask(client())
    run("/budget")
    shown = " ".join(c.args[0] for c in state.ui.info.call_args_list)
    assert "This session: $0.40" in shown and "gpt-5.4: $0.40, 1 call," in shown


def test_flags():
    from main import parse_args
    assert parse_args(["--budget", "$0.5"]).budget == 0.5
    assert parse_args(["bg", "fix it", "--budget", "2"]).budget == 2
    with pytest.raises(SystemExit):
        parse_args(["--budget", "0"])


def test_job_databases_from_before_budgets_are_upgraded(tmp_path):
    import sqlite3
    from agent.jobs import SCHEMA, JobStore
    path = tmp_path / "jobs.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA.replace(", budget real", ""))
    old.execute("insert into jobs (id, task, repo, status, created, updated) values ('old', 't', 'r', 'done', 1, 1)")
    old.commit()
    old.close()
    store = JobStore(path)
    assert store.get("old").budget is None
    assert store.create("t", "r", None, budget=1.5).budget == 1.5
    JobStore(path)  # opening it again is fine


def test_a_job_that_runs_out_is_not_committed_and_can_resume(tmp_path, monkeypatch, post):
    import subprocess
    from agent import jobs
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=repo, check=True,
                                    capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    (repo / "x.txt").write_text("x")
    git("add", ".")
    git("commit", "-qm", "first")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("tempfile.tempdir", None)
    store = jobs.JobStore(tmp_path / "jobs.db")
    replies = iter([reply(tool=("write_file", {"path": "new.txt", "content": "half"})), reply("finished")])
    post.side_effect = lambda *a, **k: next(replies)
    job = jobs.submit("make new.txt", store=store, spawn=False, budget=0.1)

    job = jobs.run_job(job.id, store=store, llm=client())
    assert job.status == "failed" and "budget of $0.10 is used up" in job.error and "resume" in job.error
    assert git("rev-parse", job.branch) == job.base  # nothing committed

    monkeypatch.setattr(jobs, "start_process", lambda job_id: None)
    assert job.id in jobs.cli_resume(job.id, store=store, budget=5)
    job = jobs.run_job(job.id, store=store, llm=client())
    assert job.status == "done" and git("show", f"{job.branch}:new.txt") == "half"


def test_terminal_shows_cost(capsys):
    from ui.terminal import TerminalUI
    ui = TerminalUI()
    ui.turn_end({"turns": 2, "cost": "$0.12 of $0.50", "seconds": 3})
    assert "$0.12 of $0.50" in capsys.readouterr().out
    ui.set_status_provider(lambda: {"cost": "$0.45 of $0.50", "budget_used": 0.9})
    assert ("class:bottom-toolbar.warn", "$0.45 of $0.50") in ui._toolbar()
