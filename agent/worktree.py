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
from dataclasses import dataclass, field

# Tools that act on the process-wide cwd or the real repo and can't be redirected
WORKTREE_UNSAFE_TOOLS = {"git_status", "git_add", "git_commit", "git_push", "git_branch", "github_pr",
                         "sandbox_shell", "delegate", "best_of_n", "run_tool_script"}
_PATH_KEYS = ("path", "output_path")
_DEFAULT_PATH_TOOLS = {"search_codebase", "list_directory", "find_symbol", "list_symbols", "find_references"}
_CWD_TOOLS = {"run_command", "sandbox_run"}
# Never part of a worker's changes: Deimos' own state and compiled Python, which differ in every checkout
_NOT_WORK = (":(exclude).deimos", ":(exclude,glob)**/__pycache__/**")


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
    touched: set[str] = field(default_factory=set)  # files the worker's edit tools wrote (absolute)
    tree: str | None = None                         # the worker's result, once sealed

    @classmethod
    def create(cls, main_root: str, label: str, base: str | None = None) -> "Worktree":
        base = base or capture_tree(main_root)
        safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in label)[:24] or "wt"
        parent = os.path.join(tempfile.gettempdir(), "deimos-worktrees")
        os.makedirs(parent, exist_ok=True)
        path = os.path.join(parent, f"{os.path.basename(main_root)}-{safe}-{uuid.uuid4().hex[:6]}")
        wt = cls(main_root, os.path.abspath(path), base)
        try:
            _git(main_root, "worktree", "add", "--detach", "--quiet", path, base)
        except BaseException:
            wt.remove()
            raise
        return wt

    def _result_tree(self) -> str:
        """The worker's files as a git tree. Files it wrote on purpose count even when gitignored."""
        if self.tree:
            return self.tree
        _git(self.path, "add", "-A", "--", ".", *_NOT_WORK)
        written = [p for p in sorted(self.touched) if os.path.isfile(p)]
        if written:
            _git(self.path, "add", "-f", "--", *written)
        return _git(self.path, "write-tree").strip()

    def seal(self):
        """Fix the result as it is now, so what checks write here afterwards isn't merged."""
        self.tree = self._result_tree()

    def diff(self) -> bytes:
        """Everything the worker changed, as a binary-safe patch against the base (raw bytes: CRLFs matter)."""
        proc = subprocess.run(["git", "-c", "core.autocrlf=false", "diff", "--binary", "--no-color", "--no-ext-diff",
                               "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", self.base, self._result_tree()],
                              cwd=self.path, capture_output=True, timeout=180)
        if proc.returncode != 0:
            raise WorktreeError(f"git diff failed: {proc.stderr.decode(errors='replace').strip()[-400:]}")
        return proc.stdout

    def changed_files(self) -> list[str]:
        # -z: names come back as they are, not quoted and escaped
        out = _git(self.path, "diff", "--name-only", "--no-renames", "-z", self.base, self._result_tree())
        return [name for name in out.split("\0") if name]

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
            if os.path.normpath(p).split(os.sep)[0] != "..":
                return os.path.join(self.path, p)
            p = os.path.join(self.main_root, p)  # "../x" means next to the project, not next to the worktree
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
