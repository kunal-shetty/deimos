import pytest

from agent.permissions import Permissions
from tools.registry import ToolRegistry
from ui.terminal import tool_summary

pytest.importorskip("strands_shell")

from tools.sandbox_shell import SandboxShellTool  # noqa: E402
from tests.test_phase2 import FakeUI, _safe_decider  # noqa: E402


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text("def main():\n    pass  # TODO: real work\n", encoding="utf-8")
    (tmp_path / "package.json").write_text('{"scripts": {"test": "jest"}}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_grep_sed_and_jq_run_over_the_project(project):
    tool = SandboxShellTool()
    assert tool.run(command="grep -rn TODO .") == "app.py:2:    pass  # TODO: real work"
    assert tool.run(command="sed -n 1p app.py | sed 's/main/start/'") == "def start():"
    assert tool.run(command="jq -r .scripts.test package.json") == "jest"


def test_project_is_read_only_but_tmp_is_writable(project):
    tool = SandboxShellTool()
    assert tool.run(command="echo x > app.py").startswith("[exit ")
    assert tool.run(command="echo x > new.txt").startswith("[exit ")
    assert (project / "app.py").read_text(encoding="utf-8").startswith("def main")
    assert not (project / "new.txt").exists()
    assert tool.run(command="echo scratch > /tmp/a && cat /tmp/a") == "scratch"


def test_host_programs_and_environment_are_hidden(project, monkeypatch):
    monkeypatch.setenv("DEIMOS_TEST_SECRET", "hunter2")
    tool = SandboxShellTool()
    assert "hunter2" not in tool.run(command="env")
    assert tool.run(command="python --version").startswith("[exit 127]")


def test_shell_follows_the_working_directory(project, tmp_path_factory, monkeypatch):
    tool = SandboxShellTool()
    assert "app.py" in tool.run(command="ls")
    other = tmp_path_factory.mktemp("other")
    (other / "readme.md").write_text("hi", encoding="utf-8")
    monkeypatch.chdir(other)
    assert tool.run(command="ls") == "readme.md"


def test_registered_and_confirmed_like_a_command():
    tool = ToolRegistry().get("sandbox_shell")
    assert tool is not None and tool.kind == "exec"
    assert tool_summary("sandbox_shell", {"command": "grep -rn x ."}) == "grep -rn x ."

    ui = FakeUI(("a", None))
    perms = Permissions(ui, mode="ask", decider=_safe_decider())
    assert perms.check(tool, {"command": "grep -rn foo ."}).allowed
    assert perms.check(tool, {"command": "grep -n bar app.py"}).allowed
    assert len(ui.asked) == 1 and ui.asked[0]["always"] == "sandboxed `grep` commands"

    assert not Permissions(FakeUI(), mode="read-only").check(tool, {"command": "ls"}).allowed
