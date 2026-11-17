import subprocess
from unittest.mock import MagicMock

import pytest

from agent import jobs
from agent.jobs import JobStore, RESUME_NOTE, _sanitize, run_job
from agent.spec import build_prompt, list_specs, write_spec
from tests.test_phase4 import _reply, _scripted_llm, _tool_call, home  # noqa: F401


# ── specs ────────────────────────────────────────────────────────────────────

def test_spec_is_written_and_user_edits_are_built(tmp_path):
    llm = MagicMock()
    llm.complete_json.return_value = {
        "title": "Add retries", "goal": "Retry failed uploads.",
        "requirements": ["retry 3 times"], "acceptance_criteria": ["test_upload_retries passes"],
        "files": ["upload.py: add retry loop"], "test_plan": ["add test_upload_retries"],
        "out_of_scope": [], "open_questions": [],
    }
    spec = write_spec(llm, "make uploads retry", cwd=str(tmp_path))
    text = spec.read()
    assert "# Spec: Add retries" in text and "Status: draft" in text
    assert "- [ ] test_upload_retries passes" in text and "Out of scope" not in text
    assert spec.acceptance_criteria() == ["test_upload_retries passes"]

    with open(spec.path, "a", encoding="utf-8") as f:  # the user edits the spec on disk
        f.write("\n## Extra\n- use exponential backoff\n")
    spec.set_status("approved")
    prompt = build_prompt(spec)
    assert "exponential backoff" in prompt and "Status: approved" in prompt and "[met]" in prompt
    assert list_specs(str(tmp_path))[0][1:] == ("Add retries", "approved")


# ── jobs ─────────────────────────────────────────────────────────────────────

def test_sanitize_drops_an_unfinished_tool_step():
    msgs = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "x", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "ok"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "2", "name": "x", "input": {}}]},
    ]
    out = _sanitize(msgs)
    assert len(out) == 4 and out[-1] == {"role": "assistant", "content": "(interrupted)"}
    assert out[2]["content"][0]["tool_use_id"] == "1"


def test_store_tracks_jobs_and_events(tmp_path):
    store = JobStore(tmp_path / "jobs.db")
    job = store.create("do it", str(tmp_path), "abc")
    store.update(job.id, status="running", pid=999999, messages=[{"role": "user", "content": "do it"}])
    store.add_event(job.id, "info", {"message": "hello"})
    again = store.refresh(store.get(job.id[:4]))
    assert again.status == "interrupted"  # its process isn't alive
    assert again.messages == [{"role": "user", "content": "do it"}]
    assert store.events(job.id)[0]["message"] == "hello"


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(home):
    root = home.project
    _git(root, "init", "-q")
    (root / "app.py").write_text("X = 1\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-q", "-m", "init")
    return root


def test_job_runs_in_a_branch_and_commits(repo, home, tmp_path, monkeypatch):
    home(user={"verify": {"enabled": False}})
    store = JobStore(tmp_path / "jobs.db")
    job = jobs.submit("add notes.txt", store=store, spawn=False)
    llm = _scripted_llm(_tool_call("write_file", {"path": "notes.txt", "content": "hi\n"}, "c1"), _reply("Added notes.txt."))
    monkeypatch.chdir(repo)

    done = run_job(job.id, store=store, llm=llm)

    assert done.status == "done", done.error
    assert done.result == "Added notes.txt."
    assert not (repo / "notes.txt").exists()  # the main checkout is untouched
    assert _git(repo, "show", f"{done.branch}:notes.txt") == "hi"
    kinds = [e["kind"] for e in store.events(job.id)]
    assert "tool_call" in kinds and kinds[-1] == "finished"
    _git(repo, "worktree", "remove", "--force", done.worktree)


def test_interrupted_job_resumes_from_saved_messages(repo, home, tmp_path, monkeypatch):
    home(user={"verify": {"enabled": False}})
    store = JobStore(tmp_path / "jobs.db")
    job = jobs.submit("two steps", store=store, spawn=False)
    saved = [{"role": "user", "content": "two steps"},
             {"role": "assistant", "content": "Step one is done; continuing."}]
    store.update(job.id, status="interrupted", messages=saved)
    llm = _scripted_llm(_reply("Finished step two."))
    monkeypatch.chdir(repo)

    done = run_job(job.id, store=store, llm=llm)

    assert done.status == "done" and done.attempts == 1
    sent = llm.complete_stream.call_args.kwargs["messages"]
    assert sent[0]["content"] == "two steps" and RESUME_NOTE in str(sent[2]["content"])
    assert "resumed" in [e["kind"] for e in store.events(job.id)]
    _git(repo, "worktree", "remove", "--force", done.worktree)
