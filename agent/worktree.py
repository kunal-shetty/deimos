"""
Git worktrees for sub-agents: each parallel worker gets its own checkout.

A worktree starts from the main working tree *as it is now* (uncommitted and
untracked files included), not just HEAD: the tree is captured with a
throwaway index and committed as a dangling commit, so the user's index,
branches and stash are untouched. Workers edit their worktree freely; when
they finish, their changes come back as a patch applied to the main tree.

Tool inputs from a worker are rewritten so relative paths (and absolute
paths inside the main project) land in its worktree, and commands run there.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass

# Tools that act on the process-wide cwd or the real repo and can't be redirected
WORKTREE_UNSAFE_TOOLS = {"git_status", "git_add", "git_commit", "git_push", "git_branch", "github_pr",
                         "sandbox_shell", "delegate", "best_of_n", "run_tool_script"}
_PATH_KEYS = ("path", "output_path")
_DEFAULT_PATH_TOOLS = {"search_codebase", "list_directory", "find_symbol", "list_symbols", "find_references"}
_CWD_TOOLS = {"run_command", "sandbox_run"}


class WorktreeError(Exception):
    pass


def _git(cwd: str, *args: str, env: dict | None = None, check: bool = True) -> str:
    proc = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "user.name=Deimos",
                           "-c", "user.email=deimos@localhost", "-c", "commit.gpgsign=false", *args],
                          cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=180, env={**os.environ, **(env or {})})
    if check and proc.returncode != 0:
        raise WorktreeError(f"git {args[0]} failed: {(proc.stderr or proc.stdout).strip()[-400:]}")
    return proc.stdout


def repo_root(cwd: str | None = None) -> str | None:
    """The top of the git repository containing cwd, if it has at least one commit."""
    cwd = cwd or os.getcwd()
    try:
        top = _git(cwd, "rev-parse", "--show-toplevel").strip()
        _git(cwd, "rev-parse", "--verify", "-q", "HEAD")
        return os.path.abspath(top)
    except (WorktreeError, OSError, subprocess.SubprocessError):
        return None


def capture_tree(root: str) -> str:
    """Commit the working tree (tracked + untracked, minus ignored) without touching the real index."""
    fd, index = tempfile.mkstemp(prefix="deimos-index-")
    os.close(fd)
    os.remove(index)  # git wants to create it
    env = {"GIT_INDEX_FILE": index}
    try:
        _git(root, "read-tree", "HEAD", env=env)
        _git(root, "add", "-A", "--", ".", ":(exclude).deimos", env=env)
        tree = _git(root, "write-tree", env=env).strip()
        return _git(root, "commit-tree", tree, "-p", "HEAD", "-m", "deimos: worktree base").strip()
    finally:
        if os.path.exists(index):
            os.remove(index)


@dataclass
class Worktree:
    main_root: str
    path: str
    base: str

    @classmethod
    def create(cls, main_root: str, label: str, base: str | None = None) -> "Worktree":
        base = base or capture_tree(main_root)
        safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in label)[:24] or "wt"
        parent = os.path.join(tempfile.gettempdir(), "deimos-worktrees")
        os.makedirs(parent, exist_ok=True)
        path = os.path.join(parent, f"{os.path.basename(main_root)}-{safe}-{uuid.uuid4().hex[:6]}")
        _git(main_root, "worktree", "add", "--detach", "--quiet", path, base)
        return cls(main_root, os.path.abspath(path), base)

    def diff(self) -> bytes:
        """Everything the worker changed, as a binary-safe patch against the base (raw bytes: CRLFs matter)."""
        _git(self.path, "add", "-A", "--", ".")
        proc = subprocess.run(["git", "-c", "core.autocrlf=false", "diff", "--cached", "--binary", "--no-color",
                               self.base], cwd=self.path, capture_output=True, timeout=180)
        if proc.returncode != 0:
            raise WorktreeError(f"git diff failed: {proc.stderr.decode(errors='replace').strip()[-400:]}")
        return proc.stdout

    def changed_files(self) -> list[str]:
        _git(self.path, "add", "-A", "--", ".")
        return [l for l in _git(self.path, "diff", "--cached", "--name-only", self.base).splitlines() if l]

    def apply_to_main(self) -> tuple[bool, str]:
        patch = self.diff()
        if not patch.strip():
            return True, "no changes"
        fd, patch_file = tempfile.mkstemp(prefix="deimos-patch-", suffix=".diff")
        with os.fdopen(fd, "wb") as f:
            f.write(patch)
        try:
            proc = subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--check", "--whitespace=nowarn",
                                   patch_file], cwd=self.main_root, capture_output=True, text=True)
            if proc.returncode != 0:  # conflicts: change nothing
                return False, (proc.stderr or proc.stdout).strip()[-600:]
            _git(self.main_root, "apply", "--whitespace=nowarn", patch_file)
            return True, f"applied changes to {len(self.changed_files())} file(s)"
        finally:
            os.remove(patch_file)

    def remove(self):
        try:
            _git(self.main_root, "worktree", "remove", "--force", self.path, check=False)
        finally:
            shutil.rmtree(self.path, ignore_errors=True)
            _git(self.main_root, "worktree", "prune", check=False)

    # ── tool input rewriting ──────────────────────────────────────────────────

    def map_path(self, p: str) -> str:
        if not os.path.isabs(p):
            return os.path.join(self.path, p)
        try:
            rel = os.path.relpath(os.path.abspath(p), self.main_root)
        except ValueError:
            return p
        if rel == "." or not rel.startswith(".."):
            return os.path.normpath(os.path.join(self.path, rel))
        return p  # outside the project: leave it (guardrails decide)

    def rebase_inputs(self, tool_name: str, inputs: dict) -> dict:
        out = dict(inputs or {})
        for key in _PATH_KEYS:
            if isinstance(out.get(key), str) and out[key]:
                out[key] = self.map_path(out[key])
        if tool_name in _DEFAULT_PATH_TOOLS and not out.get("path"):
            out["path"] = self.path
        if tool_name in _CWD_TOOLS:
            out["cwd"] = self.map_path(out["cwd"]) if out.get("cwd") else self.path
        return out
