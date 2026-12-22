"""
MCP client: use tools from Model Context Protocol servers.

Servers are configured in ~/.deimos/mcp_servers.json and/or the project's
.mcp.json, in the common format:

    {"mcpServers": {
       "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                  "env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}"}},
       "docs":   {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}
    }}

`${VAR}` is replaced from the environment. stdio servers get only the env
they're given plus PATH-like basics, not all of Deimos's environment.
Each server's tools become `mcp__<server>__<tool>` and are loaded on demand
(progressive disclosure). Results are untrusted data.

The SDK is async; one background event loop runs every connection, and
each connection lives in its own long-running task so its context managers
open and close in the same task.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from concurrent.futures import Future
from pathlib import Path

from .base import BaseTool

CALL_TIMEOUT = 120
CONNECT_TIMEOUT = 60
_BASE_ENV = ("PATH", "PATHEXT", "SYSTEMROOT", "COMSPEC", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE",
             "APPDATA", "LOCALAPPDATA", "LANG")


def _expand(value):
    if isinstance(value, str):
        return re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


def load_server_configs(cwd: str | None = None) -> dict[str, dict]:
    """User servers, then project servers (project wins on a name clash)."""
    from config import MCP_SERVERS_FILE
    servers: dict[str, dict] = {}
    for path in (Path(MCP_SERVERS_FILE), Path(cwd or os.getcwd()) / ".mcp.json",
                 Path(cwd or os.getcwd()) / ".deimos" / "mcp.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        block = data.get("mcpServers", data) if isinstance(data, dict) else {}
        for name, cfg in (block or {}).items():
            if isinstance(cfg, dict) and (cfg.get("command") or cfg.get("url")):
                servers[str(name)] = cfg
    return servers


def tool_name(server: str, tool: str) -> str:
    safe = lambda s: re.sub(r"[^A-Za-z0-9_-]", "_", s)
    return f"mcp__{safe(server)}__{safe(tool)}"[:64]


def _field(obj, name: str, default=None):
    """Read an SDK model field: snake_case in mcp 2.x, camelCase in 1.x."""
    head, *rest = name.split("_")
    value = getattr(obj, name, None)
    if value is None:
        value = getattr(obj, head + "".join(w.title() for w in rest), None)
    return default if value is None else value


def _result_text(result) -> str:
    parts = []
    for item in getattr(result, "content", None) or []:
        kind = getattr(item, "type", "")
        if kind == "text":
            parts.append(item.text)
        elif kind == "resource":
            res = getattr(item, "resource", None)
            parts.append(getattr(res, "text", None) or f"[resource {getattr(res, 'uri', '')}]")
        elif kind == "image":
            parts.append(f"[image {_field(item, 'mime_type', '')}]")
        else:
            parts.append(f"[{kind}]")
    structured = _field(result, "structured_content")
    if structured and not parts:
        parts.append(json.dumps(structured, indent=2)[:8000])
    text = "\n".join(parts) or "(no content)"
    return f"Error: {text}" if _field(result, "is_error", False) else text


class _Connection:
    def __init__(self, name: str, cfg: dict):
        self.name, self.cfg = name, cfg
        self.session = None
        self.tools: list = []
        self.stop: asyncio.Event | None = None
        self.error: str | None = None

    async def serve(self, ready: Future):
        from contextlib import AsyncExitStack
        from mcp import ClientSession
        self.stop = asyncio.Event()
        try:
            async with AsyncExitStack() as stack:
                cfg = _expand(self.cfg)
                if cfg.get("command"):
                    from mcp.client.stdio import StdioServerParameters, stdio_client
                    env = {k: os.environ[k] for k in _BASE_ENV if k in os.environ}
                    env.update({k: str(v) for k, v in (cfg.get("env") or {}).items()})
                    params = StdioServerParameters(command=cfg["command"], args=[str(a) for a in cfg.get("args") or []],
                                                   env=env, cwd=cfg.get("cwd"))
                    read, write = await stack.enter_async_context(stdio_client(params))
                else:
                    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
                    http = await stack.enter_async_context(
                        create_mcp_http_client(headers=cfg.get("headers") or None))
                    # mcp 1.x also yields a session-id callback
                    read, write, *_ = await stack.enter_async_context(
                        streamable_http_client(cfg["url"], http_client=http))
                self.session = await stack.enter_async_context(ClientSession(read, write))
                await self.session.initialize()
                self.tools = (await self.session.list_tools()).tools
                ready.set_result(self)
                await self.stop.wait()
        except BaseException as e:  # noqa: BLE001 - report any startup failure to the caller
            self.error = f"{type(e).__name__}: {e}"
            if not ready.done():
                ready.set_exception(RuntimeError(f"MCP server {self.name!r} failed to start: {self.error}"))
        finally:
            self.session = None


class MCPManager:
    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self.connections: dict[str, _Connection] = {}

    def _ensure_loop(self):
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._loop.run_forever, daemon=True, name="deimos-mcp")
            self._thread.start()

    def connect(self, name: str, cfg: dict) -> list["MCPTool"]:
        self.disconnect(name)
        self._ensure_loop()
        conn = _Connection(name, cfg)
        ready: Future = Future()
        asyncio.run_coroutine_threadsafe(conn.serve(ready), self._loop)
        ready.result(timeout=CONNECT_TIMEOUT)
        self.connections[name] = conn
        return [MCPTool(self, name, t) for t in conn.tools]

    def call(self, server: str, tool: str, args: dict) -> str:
        conn = self.connections.get(server)
        if conn is None or conn.session is None:
            return f"Error: MCP server {server!r} is not connected. Use /mcp connect {server}."
        future = asyncio.run_coroutine_threadsafe(conn.session.call_tool(tool, args or {}), self._loop)
        try:
            return _result_text(future.result(timeout=CALL_TIMEOUT))
        except TimeoutError:
            future.cancel()
            return f"Error: MCP tool {tool} timed out after {CALL_TIMEOUT}s"
        except Exception as e:
            return f"Error: MCP tool {tool} failed: {e}"

    def disconnect(self, name: str):
        conn = self.connections.pop(name, None)
        if conn and conn.stop and self._loop:
            self._loop.call_soon_threadsafe(conn.stop.set)

    def close(self):
        for name in list(self.connections):
            self.disconnect(name)


class MCPTool(BaseTool):
    untrusted_output = True

    def __init__(self, manager: MCPManager, server: str, tool):
        self.manager, self.server, self.remote_name = manager, server, tool.name
        self._name = tool_name(server, tool.name)
        self._description = f"[MCP server: {server}] " + (tool.description or tool.name)
        schema = _field(tool, "input_schema") or {"type": "object", "properties": {}}
        self._schema = schema if schema.get("type") == "object" else {"type": "object", "properties": {}}
        hints = getattr(tool, "annotations", None)
        self.kind = "read" if _field(hints, "read_only_hint", False) else "exec"

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def input_schema(self) -> dict:
        return self._schema

    def run(self, **kwargs) -> str:
        return self.manager.call(self.server, self.remote_name, kwargs)


_manager: MCPManager | None = None


def get_manager() -> MCPManager:
    global _manager
    if _manager is None:
        _manager = MCPManager()
    return _manager


def connect_all(registry, cwd: str | None = None, names: list[str] | None = None) -> dict[str, str]:
    """Connect configured servers and register their tools. Returns {server: status}."""
    status = {}
    manager = get_manager()
    for name, cfg in load_server_configs(cwd).items():
        if names and name not in names:
            continue
        try:
            tools = manager.connect(name, cfg)
            for t in [t for t in registry.mcp_tool_names() if t.startswith(tool_name(name, ""))]:
                registry._tools.pop(t, None)
            registry.register_mcp_tools(tools)
            status[name] = f"connected, {len(tools)} tool(s)"
        except Exception as e:
            status[name] = f"failed: {e}"
    return status
