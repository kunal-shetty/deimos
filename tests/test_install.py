"""CLI entry points used by an installed copy: argument defaults, setup, optional memory."""

from unittest.mock import MagicMock

import pytest

import main
from commands import setup
from memory.null import NullMemory


@pytest.mark.parametrize("argv, command", [
    ([], "assemble"),
    (["--mode", "auto"], "assemble"),
    (["-v"], "assemble"),
    (["assemble", "--no-plan"], "assemble"),
    (["setup"], "setup"),
    (["update"], "update"),
    (["login", "--no-browser"], "login"),
    (["logout"], "logout"),
    (["whoami"], "whoami"),
])
def test_plain_deimos_starts_the_agent(argv, command):
    assert main.parse_args(argv).command == command


def test_assemble_flags_work_without_the_subcommand():
    args = main.parse_args(["--mode", "read-only", "--no-plan"])
    assert args.mode == "read-only" and args.no_plan


def _answers(monkeypatch, *values, key_ok=True, models=None):
    from llm.providers import PROVIDERS
    for p in PROVIDERS.values():  # don't offer the developer's real keys as defaults
        monkeypatch.delenv(p.key_env, raising=False)
    for name, _ in setup.OPTIONAL_KEYS:
        monkeypatch.delenv(name, raising=False)
    it = iter(values)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    monkeypatch.setattr(setup, "getpass", lambda prompt="": next(it))
    monkeypatch.setattr("ui.terminal.stdin_is_terminal", lambda: True)
    monkeypatch.setattr(setup, "check_key", lambda provider, key: (key != "bad-key" and key_ok, models))


def test_setup_picks_a_provider_and_validates_the_key(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    # provider 2 (Anthropic), a rejected key, then a good one, default model, tavily skipped, typesafe set
    _answers(monkeypatch, "2", "bad-key", "sk-ant-good", "", "", "ts-key")
    assert setup.run_setup(env)
    text = env.read_text()
    assert "LLM_PROVIDER=anthropic" in text and "ANTHROPIC_API_KEY=sk-ant-good" in text
    assert "TYPESAFE_API_KEY=ts-key" in text
    assert "LLM_MODEL" not in text and "TAVILY" not in text and "SUPABASE" not in text


def test_setup_checks_the_model_against_the_provider_list(tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env"
    _answers(monkeypatch, "3", "sk-openai", "gpt-made-up", "gpt-5.4-mini", "", "",
             models={"gpt-5.4", "gpt-5.4-mini"})
    assert setup.run_setup(env)
    assert "LLM_MODEL=gpt-5.4-mini" in env.read_text()
    assert "doesn't list gpt-made-up" in capsys.readouterr().out


def test_switching_provider_drops_the_old_model(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("LLM_PROVIDER=groq\nGROQ_API_KEY=gsk-old\nLLM_MODEL=llama-old\nOTHER=keep\n")
    _answers(monkeypatch, "4", "or-key", "", "", "")
    assert setup.run_setup(env)
    text = env.read_text()
    assert "LLM_PROVIDER=openrouter" in text and "OPENROUTER_API_KEY=or-key" in text
    assert "llama-old" not in text and "GROQ_API_KEY=gsk-old" in text and "OTHER=keep" in text


def test_setup_cancel_changes_nothing(tmp_path, monkeypatch):
    def no_more(prompt=""):
        raise EOFError
    monkeypatch.setattr("builtins.input", no_more)
    monkeypatch.setattr(setup, "getpass", no_more)
    assert not setup.run_setup(tmp_path / ".env")
    assert not (tmp_path / ".env").exists()


def test_memory_is_off_when_signed_out(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setattr(main, "SUPABASE_KEY", "anon")
    memory = main.open_memory(MagicMock(), None)
    assert isinstance(memory, NullMemory) and "signed in" in memory.reason


def test_memory_is_off_without_a_memory_service(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", None)
    memory = main.open_memory(MagicMock(), "user-1")
    assert isinstance(memory, NullMemory) and not memory.enabled


def test_memory_falls_back_when_supabase_is_unreachable(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setattr(main, "SUPABASE_KEY", "anon")
    monkeypatch.setattr(main, "MemoryManager", MagicMock(side_effect=ConnectionError("offline")))
    ui = MagicMock()
    memory = main.open_memory(ui, "user-1")
    assert isinstance(memory, NullMemory) and "offline" in memory.reason
    ui.error.assert_called_once()


def test_null_memory_supports_the_agent(tmp_path, monkeypatch):
    from agent.core import Agent
    from agent.permissions import Permissions
    monkeypatch.chdir(tmp_path)
    agent = Agent(ui=MagicMock(), llm=MagicMock(), tools=MagicMock(), system_prompt="s",
                  memory=NullMemory(), plan_mode=False, permissions=Permissions(MagicMock()))
    agent.memory.save_message("user", "hi")
    assert agent.memory.end_session(agent.ctx.messages) is None
