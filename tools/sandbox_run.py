from .base import BaseTool


class SandboxRunTool(BaseTool):
    """
    Run a command inside the sandbox (Docker container, E2B microVM, or the
    unisolated local fallback). Access is set by the sandbox policy in the
    settings files, which the agent cannot change.
    """

    name = "sandbox_run"
    kind = "exec"
    description = (
        "Run a shell command inside the sandbox: tests, builds, installs, scripts you wrote. "
        "The project is mounted at the working directory; network access is limited to an "
        "allowlist of package registries and GitHub, and only approved secrets are present. "
        "The workspace is snapshotted first, so a command that breaks things can be rolled back. "
        "Prefer this over run_command for anything that executes code."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "Shell command (sh in Docker/E2B, the OS shell locally)."},
            "timeout": {"type": "integer", "description": "Seconds before the command is stopped (optional)."},
        },
        "required": ["command"],
    }

    def backend(self, cwd: str | None = None):
        from sandbox import get_backend
        return get_backend(cwd)

    def run(self, command: str, timeout: int | None = None, cwd: str | None = None) -> str:
        # `cwd` is not in the schema: it's set for sub-agents working in a worktree
        try:
            backend = self.backend(cwd)
            return backend.run(command, timeout=timeout).to_text()
        except Exception as e:
            return f"Error: sandbox failed: {e}"
