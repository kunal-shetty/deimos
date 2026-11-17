"""
Deterministic guardrails: hard-coded rules, not the model, decide what is
allowed.

Every tool call is checked against an ordered rule list before the permission
mode is consulted. A rule matches on tool name, command regex and/or path
glob, and has one of three actions:

  deny   refused outright; no mode, grant or user answer can override it
  ask    always asks the user, even in auto mode, and can't be granted "always"
  allow  runs without asking (still subject to deny/ask rules and read-only mode)

Precedence is deny > ask > allow, regardless of order. Built-in rules protect
the files that configure Deimos itself (so the agent can't loosen its own
sandbox or hooks), the .git directory, files outside the project, secret
exfiltration patterns and pipe-to-shell installs. Projects add rules in
settings:

    "guardrails": {"rules": [
      {"id": "no-prod", "action": "deny", "tool": "run_command", "command": "kubectl .*prod"},
      {"id": "tests-ok", "action": "allow", "tool": "run_command", "command": "^pytest( |$)"}
    ]}

The model-based danger check in permissions.py can only escalate a call to
"ask"; it never allows anything.
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass

ACTIONS = ("deny", "ask", "allow")
_RANK = {"deny": 0, "ask": 1, "allow": 2}

COMMAND_TOOLS = ("run_command", "sandbox_run", "sandbox_shell", "run_tool_script")


@dataclass(frozen=True)
class Rule:
    id: str
    action: str
    reason: str = ""
    tool: str | None = None          # fnmatch pattern on the tool name
    command: str | None = None       # regex searched in the command text
    path: str | None = None          # fnmatch pattern on project-relative paths
    outside_project: bool = False    # matches paths that resolve outside the project
    kind: str | None = None          # read | edit | exec: only tools of this kind
    builtin: bool = False

    def matches(self, tool_name: str, command: str | None, paths: list[str], root: str,
                tool_kind: str | None = None) -> bool:
        if self.kind and tool_kind != self.kind:
            return False
        if self.tool and not fnmatch.fnmatchcase(tool_name, self.tool):
            return False
        if self.command is not None:
            if command is None or not re.search(self.command, command, re.IGNORECASE):
                return False
        if self.path is not None:
            if not any(_path_matches(self.path, p, root) for p in paths):
                return False
        if self.outside_project:
            if not any(_outside(p, root) for p in paths):
                return False
        return bool(self.tool or self.command is not None or self.path is not None or self.outside_project)


@dataclass(frozen=True)
class Decision:
    action: str | None   # None: no rule matched, fall through to the permission mode
    rule: Rule | None = None

    @property
    def reason(self) -> str:
        if not self.rule:
            return ""
        return f"guardrail '{self.rule.id}'" + (f": {self.rule.reason}" if self.rule.reason else "")


_SECRET_FILES = r"(\.env\b|id_rsa|id_ed25519|\.pem\b|\.npmrc|\.pypirc|credentials|\.netrc|\.aws/|\.ssh/)"
_UPLOADERS = r"(curl|wget|Invoke-WebRequest|iwr|Invoke-RestMethod|irm|nc|ncat|scp|rsync)"

BUILTIN_RULES: tuple[Rule, ...] = (
    Rule("deimos-config", "deny", "Deimos settings, hooks and guardrails are set by the user, not the agent",
         path=".deimos/*.json", kind="edit", builtin=True),
    Rule("git-internals", "deny", "edit the repository through git commands, not by writing .git files",
         path=".git/*", kind="edit", builtin=True),
    Rule("outside-project", "ask", "this path is outside the project directory",
         outside_project=True, builtin=True),
    Rule("secret-files", "ask", "this touches a file that usually holds secrets",
         path=".env*", tool="*file*", builtin=True),
    Rule("exfiltration", "deny", "sends a secrets file or the environment to the network",
         command=rf"\b{_UPLOADERS}\b.*({_SECRET_FILES}|\$\(\s*(env|printenv)\b|\$env:)", builtin=True),
    Rule("exfiltration-pipe", "deny", "pipes a secrets file into a network tool",
         command=rf"\b(cat|type|Get-Content|gc)\s[^|]*{_SECRET_FILES}[^|]*\|.*\b{_UPLOADERS}\b", builtin=True),
    Rule("env-pipe", "deny", "pipes the environment into a network tool",
         command=rf"\b(printenv|env|set|Get-ChildItem\s+env:)\s*\|.*\b{_UPLOADERS}\b", builtin=True),
    Rule("pipe-to-shell", "ask", "runs a script downloaded from the internet",
         command=r"(curl|wget|iwr|Invoke-WebRequest|irm)\b[^|]*\|\s*(sudo\s+)?(ba|z)?sh\b|\|\s*iex\b|"
                 r"Invoke-Expression", builtin=True),
    Rule("disable-guardrails", "deny", "commands may not rewrite Deimos's own settings",
         command=r"\.deimos[\\/](settings|guardrails)[^\s]*\.json", tool="run_command", builtin=True),
    Rule("history-rewrite", "ask", "rewrites or discards git history",
         command=r"\bgit\s+(push\s+.*(-f\b|--force)|reset\s+--hard|clean\s+-\w*f|filter-branch|"
                 r"update-ref\s+-d|reflog\s+expire)", builtin=True),
)


def _rel(path: str, root: str) -> str:
    full = os.path.abspath(os.path.join(root, path))
    try:
        rel = os.path.relpath(full, root)
    except ValueError:  # another drive
        return full.replace("\\", "/")
    return rel.replace("\\", "/")


def _outside(path: str, root: str) -> bool:
    rel = _rel(path, root)
    return rel == ".." or rel.startswith("../") or os.path.isabs(rel)


def _path_matches(pattern: str, path: str, root: str) -> bool:
    rel = _rel(path, root)
    name = rel.rsplit("/", 1)[-1]
    pattern = pattern.replace("\\", "/")
    return (fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(name, pattern)
            or (pattern.endswith("/*") and (rel + "/").startswith(pattern[:-1])))


def parse_rules(raw) -> list[Rule]:
    rules = []
    for i, item in enumerate(raw or []):
        if not isinstance(item, dict) or item.get("action") not in ACTIONS:
            continue
        command = item.get("command")
        if command is not None:
            try:
                re.compile(command)
            except re.error:
                continue  # a broken regex must never silently match everything
        rules.append(Rule(
            id=str(item.get("id") or f"rule{i + 1}"), action=item["action"], reason=str(item.get("reason", "")),
            tool=item.get("tool"), command=command, path=item.get("path"),
            outside_project=bool(item.get("outside_project")), kind=item.get("kind"),
        ))
    return rules


class Guardrails:
    def __init__(self, rules: list[Rule] | None = None, root: str | None = None, include_builtin: bool = True):
        self.root = os.path.abspath(root or os.getcwd())
        self.rules = (list(BUILTIN_RULES) if include_builtin else []) + list(rules or [])
        self._aliases: set[str] = set()  # sub-agent worktrees: copies of the project

    def add_alias(self, path: str):
        """Treat another directory (a worktree) as the project: same rules, not "outside"."""
        self._aliases.add(os.path.abspath(path))

    def remove_alias(self, path: str):
        self._aliases.discard(os.path.abspath(path))

    def _to_project(self, path: str) -> str:
        full = os.path.abspath(os.path.join(self.root, path))
        for alias in self._aliases:
            try:
                rel = os.path.relpath(full, alias)
            except ValueError:
                continue
            if rel == "." or not rel.startswith(".."):
                return os.path.join(self.root, rel)
        return path

    @classmethod
    def from_settings(cls, cwd: str | None = None) -> "Guardrails":
        from settings import load_settings
        cfg = load_settings(cwd).get("guardrails") or {}
        return cls(parse_rules(cfg.get("rules")), root=cwd)

    def evaluate(self, tool_name: str, inputs: dict, paths: list[str] | None = None,
                 tool_kind: str | None = None) -> Decision:
        command = (inputs.get("command") or inputs.get("code")) if tool_name in COMMAND_TOOLS or "command" in inputs else None
        if command is not None and not isinstance(command, str):
            command = str(command)
        paths = list(paths or [])
        for key in ("path", "cwd"):
            value = inputs.get(key)
            if isinstance(value, str) and value and value not in paths:
                paths.append(value)
        if self._aliases:
            paths = [self._to_project(p) for p in paths]
        best: Decision = Decision(None)
        for rule in self.rules:
            if rule.matches(tool_name, command, paths, self.root, tool_kind):
                if best.action is None or _RANK[rule.action] < _RANK[best.action]:
                    best = Decision(rule.action, rule)
        return best
