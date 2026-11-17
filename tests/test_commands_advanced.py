from unittest.mock import MagicMock

import pytest

from commands import AppState, build_registry
from tests.test_phase4 import _agent, _reply, _scripted_llm, _tool_call, home  # noqa: F401


@pytest.fixture
def state(home, monkeypatch):
    monkeypatch.setattr("config.MCP_SERVERS_FILE", home.user_dir / "mcp_servers.json")
    agent = _agent(_scripted_llm(_tool_call("write_file", {"path": "a.py", "content": "def f():\n    pass\n"}, "c1"),
                                 _reply("Wrote a.py.")))
    agent.run("write a.py")
    ui = agent.ui
    return AppState(ui=ui, llm=agent.llm, tools=agent.tools, system_prompt="s", agent=agent)


def _said(ui) -> str:
    calls = ui.info.call_args_list + ui.success.call_args_list + ui.error.call_args_list
    return "\n".join(str(c.args[0]) for c in calls if c.args)


@pytest.mark.parametrize("command,expect", [
    ("/sandbox", "sandbox_run uses:"),
    ("/guardrails", "deimos-config"),
    ("/snapshots", "turn: write a.py"),
    ("/trace", "execute_tool write_file"),
    ("/index f", "a.py:1  function f"),
    ("/procedures", "No procedures learned"),
    ("/mcp", "No MCP servers configured"),
    ("/spec list", "No specs yet"),
])
def test_commands_run(state, command, expect):
    assert build_registry().dispatch(command, state)
    assert expect in _said(state.ui)


def test_rollback_restores_the_snapshot(state, home):
    (home.project / "a.py").write_text("changed by a command\n", encoding="utf-8")
    (home.project / "junk.txt").write_text("x", encoding="utf-8")
    build_registry().dispatch("/rollback 1", state)  # the newest snapshot: before the write_file step
    assert not (home.project / "a.py").exists() and not (home.project / "junk.txt").exists()


def test_spec_flow(state, home):
    state.llm.complete_json = MagicMock(return_value={"title": "T", "goal": "g", "acceptance_criteria": ["c"]})
    registry = build_registry()
    registry.dispatch("/spec add a thing", state)
    assert state.agent.pending_spec is not None
    state.agent.run = MagicMock()
    registry.dispatch("/spec approve", state)
    prompt = state.agent.run.call_args.args[0]
    assert "Implement the approved spec" in prompt and "add a thing" in prompt
    assert "Status: built" in open(next((home.project / ".deimos" / "specs").iterdir()), encoding="utf-8").read()
