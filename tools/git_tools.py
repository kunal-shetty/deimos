import os
import shlex
from typing import List, Optional
from tools.base import BaseTool
from tools.run_command import run_process

TIMEOUT_SECONDS = 600  # hooks and pushes can be slow, but must not hang forever

class GitToolBase(BaseTool):
    """Base class for Git tools to share common execution logic."""

    def _run_git(self, args: List[str]) -> str:
        try:
            code, out, err = run_process(["git"] + args, TIMEOUT_SECONDS)
            if code is None:
                return f"Git error: stopped after {TIMEOUT_SECONDS}s\n{err or out}"
            if code != 0:
                return f"Git error: {err or out}"
            return out if out else "Command executed successfully (no output)."
        except FileNotFoundError:
            return "Error: 'git' command not found. Please ensure Git is installed."

class GitStatusTool(GitToolBase):
    kind = "read"
    """Get the current status of the git repository."""

    @property
    def name(self) -> str:
        return "git_status"

    @property
    def description(self) -> str:
        return "Show the current status of the git repository (staged, unstaged, and untracked files)."

    @property
    def input_schema(self) -> dict:
        return {"type": "object", "properties": {}}

    def run(self, **kwargs) -> str:
        return self._run_git(["status", "--short"])

class GitAddTool(GitToolBase):
    """Stage files for commit."""

    @property
    def name(self) -> str:
        return "git_add"

    @property
    def description(self) -> str:
        return "Stage files for commit. Use '.' to stage all changes."

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "string",
                    "description": "Space-separated list of paths to stage, or '.' for all. Quote paths that contain spaces."
                }
            },
            "required": ["paths"]
        }

    def run(self, paths: str) -> str:
        if isinstance(paths, str):
            if paths.strip() in ("-A", "--all"):
                paths = [":/"]  # the whole repository
            elif os.path.exists(paths):
                paths = [paths]  # one path, spaces and all
            else:
                try:  # posix=False keeps Windows backslashes, but also the quotes
                    paths = [p.strip("\"'") for p in shlex.split(paths, posix=False)]
                except ValueError:  # an apostrophe in a name, say
                    paths = paths.split()
        return self._run_git(["add", "--", *map(str, paths)])

class GitCommitTool(GitToolBase):
    """Commit staged changes."""

    @property
    def name(self) -> str:
        return "git_commit"

    @property
    def description(self) -> str:
        return "Commit staged changes with a descriptive message."

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "The commit message"
                }
            },
            "required": ["message"]
        }

    def run(self, message: str) -> str:
        return self._run_git(["commit", "-m", message])

class GitPushTool(GitToolBase):
    outward = True
    """Push commits to the remote repository."""

    @property
    def name(self) -> str:
        return "git_push"

    @property
    def description(self) -> str:
        return "Push local commits to the remote repository."

    @property
    def input_schema(self) -> dict:
        return {"type": "object", "properties": {}}

    def run(self, **kwargs) -> str:
        return self._run_git(["push"])

class GitBranchTool(GitToolBase):
    """Create or switch git branches."""

    @property
    def name(self) -> str:
        return "git_branch"

    @property
    def description(self) -> str:
        return "Create a new branch, switch to an existing one, or list branches."

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "switch", "list"],
                    "description": "Action to perform"
                },
                "branch_name": {
                    "type": "string",
                    "description": "The name of the branch"
                }
            },
            "required": ["action"]
        }

    def run(self, action: str, branch_name: Optional[str] = None) -> str:
        if branch_name and branch_name.startswith("-"):
            return f"Error: Invalid branch name: {branch_name}"
        # `git switch`, not `git checkout`: given a file name, checkout discards its changes
        if action == "create":
            if not branch_name:
                return "Error: branch_name is required for 'create' action."
            return self._run_git(["switch", "-c", branch_name])
        elif action == "switch":
            if not branch_name:
                return "Error: branch_name is required for 'switch' action."
            return self._run_git(["switch", branch_name])
        elif action == "list":
            return self._run_git(["branch"])
        return "Error: Invalid action."

class GitHubPRTool(GitToolBase):
    outward = True
    """Manage GitHub Pull Requests using the gh CLI."""

    @property
    def name(self) -> str:
        return "github_pr"

    @property
    def description(self) -> str:
        return "Create, list, or merge GitHub pull requests using the 'gh' CLI."

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "list", "merge"],
                    "description": "Action to perform"
                },
                "title": {
                    "type": "string",
                    "description": "PR title (for create)"
                },
                "body": {
                    "type": "string",
                    "description": "PR body (for create)"
                },
                "pr_number": {
                    "type": "string",
                    "description": "PR number (for merge)"
                },
                "method": {
                    "type": "string",
                    "enum": ["merge", "squash", "rebase"],
                    "description": "How to merge (default merge)"
                }
            },
            "required": ["action"]
        }

    def _run_gh(self, args: List[str]) -> str:
        try:
            code, out, err = run_process(["gh"] + args, TIMEOUT_SECONDS)
            if code is None:
                return f"GitHub CLI error: stopped after {TIMEOUT_SECONDS}s\n{err or out}"
            if code != 0:
                return f"GitHub CLI error: {err or out}"
            return out if out else "Command executed successfully."
        except FileNotFoundError:
            return "Error: 'gh' (GitHub CLI) not found. Please install it to use PR features."

    def run(self, action: str, **kwargs) -> str:
        if action == "create":
            title = kwargs.get("title") or "New PR"
            body = kwargs.get("body") or ""
            return self._run_gh(["pr", "create", "--title", str(title), "--body", str(body)])
        elif action == "list":
            return self._run_gh(["pr", "list"])
        elif action == "merge":
            pr_number = str(kwargs.get("pr_number") or "").strip().lstrip("#")
            if not pr_number:
                return "Error: pr_number is required for 'merge' action."
            if not (pr_number.isascii() and pr_number.isdigit()):  # e.g. "--admin" would be an option
                return f"Error: pr_number must be a number, got {pr_number!r}"
            method = kwargs.get("method") or "merge"
            if method not in ("merge", "squash", "rebase"):
                return "Error: method must be merge, squash or rebase."
            # gh refuses to merge without a method when it can't prompt
            return self._run_gh(["pr", "merge", pr_number, f"--{method}"])
        return "Error: Invalid action."
