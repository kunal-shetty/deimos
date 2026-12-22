import os
import re
import time
from typing import Optional
from .base import BaseTool
from .read_file import ReadFileTool
from .write_file import WriteFileTool
from .run_command import RunCommandTool
from .sandbox_shell import SandboxShellTool, available as sandbox_shell_available
from .sandbox_run import SandboxRunTool
from .code_index import FindSymbolTool, ListSymbolsTool, FindReferencesTool
from .browser import BrowserCheckTool, available as browser_available
from .a2a_client import AskAgentTool
from .load_tools import LoadToolsTool, CORE_TOOLS
from .list_directory import ListDirectoryTool
from .search_codebase import SearchCodebaseTool
from .edit_file import EditFileTool
from .list_skills import ListSkillsTool
from .read_skill import ReadSkillTool
from .create_docx import CreateDocxTool
from .web_tools import WebSearchTool, WebReadTool
from .web_fetch import FetchUrlTool
from .git_tools import GitStatusTool, GitAddTool, GitCommitTool, GitPushTool, GitBranchTool, GitHubPRTool



class ToolRegistry:
    """
    Central registry that holds all available tools and dispatches calls.
    Supports dynamic registration/unregistration so MCP server tools can be
    added when a server connects and removed when it disconnects, without
    restarting the agent.
    """

    def __init__(self):
        self._tools: dict[str, BaseTool] = {}
        self._mcp_tool_names: set[str] = set()  # tracks which tools came from MCP
        self._loaded: list[str] = []            # deferred tools loaded this session, in order
        self._register_defaults()

    def _register_defaults(self):
        for tool in [
            ReadFileTool(),
            WriteFileTool(),
            EditFileTool(),
            RunCommandTool(),
            ListDirectoryTool(),
            SearchCodebaseTool(),
            ListSkillsTool(),
            ReadSkillTool(),
            CreateDocxTool(),
            WebSearchTool(),
            WebReadTool(),
            FetchUrlTool(),
            GitStatusTool(),
            GitAddTool(),
            GitCommitTool(),
            GitPushTool(),
            GitBranchTool(),
            GitHubPRTool(),
        ]:
            self.register(tool)
        if sandbox_shell_available():
            self.register(SandboxShellTool())
        for tool in (SandboxRunTool(), FindSymbolTool(), ListSymbolsTool(), FindReferencesTool()):
            self.register(tool)
        if browser_available():
            self.register(BrowserCheckTool())
        self.register(AskAgentTool())
        self.register(LoadToolsTool(self))

    def register(self, tool: BaseTool, is_mcp: bool = False):
        self._tools[tool.name] = tool
        if is_mcp:
            self._mcp_tool_names.add(tool.name)

    def register_mcp_tools(self, tools: list[BaseTool]):
        """Register a batch of MCP-derived tools."""
        for tool in tools:
            self.register(tool, is_mcp=True)

    def unregister_mcp_tools(self):
        """Remove all currently-registered MCP tools (e.g. on /mcp disconnect)."""
        for name in list(self._mcp_tool_names):
            self._tools.pop(name, None)
        self._mcp_tool_names.clear()

    def get(self, name: str) -> Optional[BaseTool]:
        return self._tools.get(name)

    def all_schemas(self) -> list[dict]:
        return [t.to_schema() for t in self._tools.values() if t.name != LoadToolsTool.name]

    # ── Progressive disclosure ────────────────────────────────────────────────
    # Only core tools are sent with every request; the rest are listed by name
    # in load_tools and their full schemas sent once the agent loads them.
    # Loaded tools are appended after the core ones, so the start of the tool
    # list (and the prompt-cache prefix in front of it) stays the same.

    def is_deferred(self, name: str) -> bool:
        return name in self._tools and name not in CORE_TOOLS and name != LoadToolsTool.name

    def deferred(self, include_loaded: bool = True) -> list[BaseTool]:
        """Deferred tools. The catalog lists loaded ones too, so its text (and the cache) stays stable."""
        return [t for t in self._tools.values()
                if self.is_deferred(t.name) and (include_loaded or t.name not in self._loaded)]

    def load(self, names: list[str]) -> tuple[list[str], list[str]]:
        loaded, unknown = [], []
        for name in names:
            if self.is_deferred(name):
                if name not in self._loaded:
                    self._loaded.append(name)
                loaded.append(name)
            elif name not in self._tools:
                unknown.append(name)
        return loaded, unknown

    def active_schemas(self, progressive: bool | None = None) -> list[dict]:
        if progressive is None:
            from settings import load_settings
            progressive = bool((load_settings().get("tools") or {}).get("progressive", True))
        if not progressive:
            return self.all_schemas()
        core = [t.to_schema() for t in self._tools.values() if t.name in CORE_TOOLS]
        extra = [self._tools[n].to_schema() for n in self._loaded if n in self._tools]
        catalog = [self._tools[LoadToolsTool.name].to_schema()] if self.deferred() else []
        return core + catalog + extra

    def mcp_tool_names(self) -> list[str]:
        return sorted(self._mcp_tool_names)

    def dispatch(self, name: str, inputs: dict) -> str:
        tool = self.get(name)
        if not tool:
            return f"Error: Unknown tool '{name}'"
        if self.is_deferred(name) and name not in self._loaded:
            self._loaded.append(name)  # called by name without loading: load it for later turns
        inputs = inputs or {}
        try:
            result = tool.run(**inputs)
        except TypeError as e:
            return f"Error: Bad tool inputs for '{name}': {e}"
        except Exception as e:
            return f"Error running tool '{name}': {e}"
        return limit_output(name, result if isinstance(result, str) else str(result))


OUTPUT_DIR_NAME = os.path.join(".deimos", "outputs")
KEEP_OUTPUT_FILES = 50


def limit_output(tool_name: str, result: str, limit: int | None = None, cwd: str | None = None) -> str:
    """
    Keep tool results from flooding the context window. Results longer than
    the limit keep their head and tail inline; the full text is saved under
    .deimos/outputs/ so the agent can page through it with read_file.
    """
    if limit is None:
        from settings import load_settings
        limit = int(load_settings()["tool_output_limit"])
    if limit <= 0 or len(result) <= limit:
        return result

    path = _save_full_output(tool_name, result, cwd)
    head = result[: int(limit * 0.6)]
    tail = result[-int(limit * 0.4):]
    omitted = len(result) - len(head) - len(tail)
    where = (
        f"Full output ({result.count(chr(10)) + 1} lines) saved to {path}; "
        "use read_file with offset/limit to view specific lines."
        if path else "Full output could not be saved."
    )
    return f"{head}\n\n[... {omitted} characters omitted. {where} ...]\n\n{tail}"


def _save_full_output(tool_name: str, result: str, cwd: str | None) -> str | None:
    try:
        out_dir = os.path.join(cwd or os.getcwd(), OUTPUT_DIR_NAME)
        os.makedirs(out_dir, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", tool_name)
        ns = time.time_ns()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(ns // 1_000_000_000)) + f"-{ns % 1_000_000_000:09d}"
        path = os.path.join(out_dir, f"{stamp}-{safe}.txt")
        with open(path, "w", encoding="utf-8", errors="replace") as f:
            f.write(result)
        _prune(out_dir)
        return os.path.relpath(path, cwd or os.getcwd())
    except OSError:
        return None


def _prune(out_dir: str):
    files = sorted(
        (os.path.join(out_dir, f) for f in os.listdir(out_dir) if f.endswith(".txt")),
        key=os.path.getmtime,
    )
    for old in files[:-KEEP_OUTPUT_FILES]:
        try:
            os.remove(old)
        except OSError:
            pass