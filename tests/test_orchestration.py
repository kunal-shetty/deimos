import os
import subprocess
import sys

import pytest

from agent.test_quality import analyze_js, analyze_python, is_test_file
from agent.worktree import Worktree, repo_root
from tests.test_phase4 import FakeSubLLM, _agent, _reply, _scripted_llm, _tool_call, home  # noqa: F401

PY = f'"{sys.executable}"'


# ── test gaming ──────────────────────────────────────────────────────────────

GOOD = "from m import f\n\ndef test_f():\n    assert f(2) == 4\n    assert f(0) == 0\n"


def _problems(new, old=None):
    return {(f.test, f.problem) for f in analyze_python("tests/test_m.py", new, old)}


def test_real_tests_are_clean():
    assert _problems(GOOD) == set()
    assert _problems("import pytest\n\ndef test_err():\n    with pytest.raises(ValueError):\n        int('x')\n") == set()


@pytest.mark.parametrize("source,problem", [
    ("def test_f():\n    f(2)\n", "has no assertions"),
    ("def test_f():\n    assert True\n", "only asserts constants"),
    ("def test_f():\n    x = f(2)\n    assert x == x\n", "only asserts constants"),
    ("def test_f():\n    pass\n", "has an empty body"),
    ("import pytest\n\n@pytest.mark.skip\ndef test_f():\n    assert f(2) == 4\n", "is skipped"),
    ("import pytest\n\n@pytest.mark.xfail\ndef test_f():\n    assert f(2) == 4\n", "is marked xfail"),
    ("import pytest\n\ndef test_f():\n    pytest.skip('later')\n    assert f(2) == 4\n", "is skipped"),
])
def test_shallow_tests_are_flagged(source, problem):
    assert ("test_f", problem) in _problems(source)


def test_weakened_and_deleted_tests_are_flagged():
    old = GOOD + "\ndef test_g():\n    assert f(1) == 2\n"
    new = "from m import f\n\ndef test_f():\n    assert f(2) == 4\n"
    assert _problems(new, old) == {("test_f", "has fewer assertions than before (2 -> 1)"), ("test_g", "was deleted")}


def test_js_patterns():
    found = {f.problem for f in analyze_js("a.test.ts", "it.skip('x', () => {})\nexpect(true).toBe(true)\n")}
    assert found == {"is skipped", "only asserts constants"}
    assert is_test_file("src/a.spec.tsx") and is_test_file("tests/test_x.py") and not is_test_file("app.py")


def test_agent_is_asked_to_fix_gamed_tests(home):
    home(user={"verify": {"enabled": False}})
    llm = _scripted_llm(
        _tool_call("write_file", {"path": "tests/test_calc.py", "content": "def test_add():\n    assert True\n"}, "c1"),
        _reply("Done."),
        _tool_call("write_file", {"path": "tests/test_calc.py",
                                  "content": "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"}, "c2"),
        _reply("Fixed the test."),
    )
    agent = _agent(llm)
    agent.run("add a test for add")
    sent = [str(m["content"]) for m in agent.ctx.messages if m["role"] == "user"]
    assert any("only asserts constants" in s for s in sent)
    assert llm.complete_stream.call_count == 4


# ── worktrees ────────────────────────────────────────────────────────────────

def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


@pytest.fixture
def repo(home):
    root = home.project
    _git(root, "init", "-q")
    (root / "app.py").write_text("X = 1\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-q", "-m", "init")
    return root


def test_worktree_starts_from_uncommitted_state_and_patches_back(repo):
    (repo / "draft.py").write_text("draft\n", encoding="utf-8")  # untracked, uncommitted
    wt = Worktree.create(str(repo), "w1")
    try:
        assert (open(os.path.join(wt.path, "draft.py")).read()) == "draft\n"
        with open(os.path.join(wt.path, "app.py"), "w", encoding="utf-8", newline="") as f:
            f.write("X = 2\n")
        with open(os.path.join(wt.path, "new.py"), "w", encoding="utf-8") as f:
            f.write("Y = 1\n")
        assert (repo / "app.py").read_text(encoding="utf-8") == "X = 1\n"  # main untouched until merged
        ok, detail = wt.apply_to_main()
        assert ok, detail
    finally:
        wt.remove()
    assert (repo / "app.py").read_text(encoding="utf-8") == "X = 2\n"
    assert (repo / "new.py").read_text(encoding="utf-8") == "Y = 1\n"
    staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=repo, capture_output=True, text=True)
    assert staged.stdout == ""  # the user's index was never touched
    assert not os.path.exists(wt.path)


def test_rebase_inputs_points_tools_at_the_worktree(repo):
    wt = Worktree(str(repo), "/wt", "base")
    assert wt.rebase_inputs("write_file", {"path": "a.py"})["path"] == os.path.join("/wt", "a.py")
    assert wt.rebase_inputs("read_file", {"path": str(repo / "b.py")})["path"] == os.path.normpath("/wt/b.py")
    assert wt.rebase_inputs("run_command", {"command": "ls"})["cwd"] == "/wt"
    assert wt.rebase_inputs("search_codebase", {"pattern": "x"})["path"] == "/wt"


def test_delegate_isolates_workers_in_worktrees_and_merges(repo, home, monkeypatch):
    home(user={"subagents": {"max_parallel": 2}, "permission_mode": "auto"})
    FakeSubLLM.threads, FakeSubLLM.barrier = set(), None
    monkeypatch.setattr("llm.providers.create_client", lambda model=None, provider=None, fast=False: FakeSubLLM(model))
    agent = _agent(_scripted_llm(), mode="auto")
    agent.llm.model = "m"
    assert repo_root() is not None

    report = agent.delegate([{"id": "s1", "task": "please write a.txt"}, {"id": "s2", "task": "please write b.txt"}])

    assert (repo / "a.txt").read_text() == "please write a.txt"
    assert (repo / "b.txt").read_text() == "please write b.txt"
    assert report.count("[Merged from worktree") == 2
    listed = subprocess.run(["git", "worktree", "list"], cwd=repo, capture_output=True, text=True).stdout
    assert len(listed.strip().splitlines()) == 1  # worker worktrees were removed


class AttemptLLM:
    """Attempt 2 writes a correct add(); the others write a wrong one."""

    def __init__(self, model=None):
        self.total_input_tokens = self.total_output_tokens = 0
        self.model = model
        self.calls = 0

    def complete(self, system, messages, tools):
        self.calls += 1
        if self.calls > 1:
            return _reply("Done.")
        good = "attempt 2 of" in messages[0]["content"]
        body = "a + b" if good else "a - b"
        return _tool_call("write_file", {"path": "calc.py", "content": f"def add(a, b):\n    return {body}\n"}, "w")


def test_best_of_n_keeps_the_attempt_that_passes(repo, home, monkeypatch):
    (repo / "check.py").write_text(
        "import sys\nfrom calc import add\nsys.exit(0 if add(2, 3) == 5 else 1)\n", encoding="utf-8")
    _git(repo, "add", "check.py")
    _git(repo, "commit", "-q", "-m", "check")
    home(user={"permission_mode": "auto", "verify": {"commands": [f"{PY} check.py"]}})
    monkeypatch.setattr("llm.providers.create_client", lambda model=None, provider=None, fast=False: AttemptLLM(model))
    agent = _agent(_scripted_llm(), mode="auto")
    agent.llm.model = "m"

    report = agent.tools.dispatch("best_of_n", {"task": "write calc.add", "n": 3})

    assert "Kept try2: all checks passed" in report, report
    assert (repo / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
    listed = subprocess.run(["git", "worktree", "list"], cwd=repo, capture_output=True, text=True).stdout
    assert len(listed.strip().splitlines()) == 1
