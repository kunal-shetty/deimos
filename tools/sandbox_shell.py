import os
from .base import BaseTool

try:
    import strands_shell
except ImportError:  # optional: the tool is only registered when installed
    strands_shell = None

WORKSPACE = "/workspace"
TIMEOUT_SECONDS = 30


def available() -> bool:
    return strands_shell is not None


class SandboxShellTool(BaseTool):
    """
    A virtual POSIX shell (Strands Shell) over a read-only view of the project.

    Commands run in-process against built-in grep, sed, jq, find, etc., so they
    behave the same on Windows as on macOS/Linux. The project is mounted
    read-only at /workspace; host programs, host environment variables and the
    rest of the filesystem are not visible. Network is NOT blocked (the built-in
    curl can reach public URLs), so calls still go through the permission check.
    """

    name = "sandbox_shell"
    description = (
        "Run a POSIX shell pipeline in a sandbox over a READ-ONLY copy of the "
        f"project, mounted at {WORKSPACE} (the working directory). Built-in "
        "commands only: grep, sed, jq, find, ls, cat, head, tail, sort, uniq, "
        "wc, cut, tr, xargs and similar. Use it to search and inspect the "
        "codebase with pipelines, e.g. `grep -rn TODO . | sort | head -n 20` "
        "or `jq .scripts package.json`; it works the same on every OS. It "
        "cannot change project files (write scratch files under /tmp), cannot "
        "run python, npm, git or other programs (use run_command for those), "
        "and shell state such as cd and variables persists between calls."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The shell command or pipeline to run.",
            },
        },
        "required": ["command"],
    }

    def __init__(self):
        self._shell = None
        self._root = None

    def _get_shell(self):
        root = os.path.abspath(os.getcwd())
        if self._shell is None or self._root != root:
            self._shell = strands_shell.Shell(
                binds=[strands_shell.Bind(root, WORKSPACE, mode="direct", readonly=True)],
                timeout=TIMEOUT_SECONDS,
            )
            self._shell.run(f"cd {WORKSPACE}")
            self._root = root
        return self._shell

    def run(self, command: str) -> str:
        if strands_shell is None:
            return "Error: sandbox_shell needs the strands-shell package (pip install strands-shell)."
        try:
            result = self._get_shell().run(command)
        except Exception as e:
            return f"Error running sandboxed command: {e}"
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        if result.status != 0:
            return f"[exit {result.status}]\n{output}" if output else f"[exit {result.status}]"
        return output if output else "(no output)"
