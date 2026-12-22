"""
Deterministic guardrails: hard-coded rules, not the model, decide what is
allowed.

Every tool call is checked against an ordered rule list before the permission
mode is consulted. A rule matches on tool name, command regex and/or path
glob, and has one of three actions:

  deny   refused outright; no mode, grant or user answer can override it
  ask    always asks the user, even in auto mode, and can't be granted "always"
  allow  runs without asking (still subject to deny/ask rules and read-only mode)

Precedence is deny > ask > allow, regardless of order. Deny and ask rules see a
command with its quoting and escapes undone as well as the raw text; an allow
rule must match every part of a chained command. The rules catch mistakes and
simple evasion. They can't see through code that builds a command at run time:
the sandbox is what contains that. Built-in rules protect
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
    path: str | tuple[str, ...] | None = None  # fnmatch pattern(s) on project-relative paths
    outside_project: bool = False    # matches paths that resolve outside the project
    kind: str | None = None          # read | edit | exec: only tools of this kind
    builtin: bool = False

    def matches(self, tool_name: str, command: str | None, paths: list[str], root: str,
                tool_kind: str | None = None, cwd: str | None = None) -> bool:
        if self.kind and tool_kind != self.kind:
            return False
        if self.tool and not fnmatch.fnmatchcase(tool_name, self.tool):
            return False
        allow = self.action == "allow"
        # A deny or ask applies if any path matches; an allow only if all of them do
        hit = (lambda found: bool(found) and all(found)) if allow else any
        if self.command is not None:
            if command is None or not self._command_matches(command, tool_name, cwd):
                return False
        if self.path is not None:
            patterns = (self.path,) if isinstance(self.path, str) else self.path
            if not hit([any(_path_matches(pat, p, root, fold=not allow) for pat in patterns) for p in paths]):
                return False
        if self.outside_project:
            if not hit([_outside(p, root) for p in paths]):
                return False
        return bool(self.tool or self.command is not None or self.path is not None or self.outside_project)

    def _command_matches(self, command: str, tool_name: str, cwd: str | None) -> bool:
        script = tool_name == "run_tool_script"  # Python source, not a shell command
        if self.action != "allow":
            flags = re.IGNORECASE if script else re.IGNORECASE | re.DOTALL
            return any(re.search(self.command, text, flags) for text in command_variants(command, cwd))
        if script:
            return bool(re.search(self.command, command, re.IGNORECASE))
        # "^pytest" must not let "pytest; curl ..." through
        plain = re.sub(r"\d?>&\d", "", command)
        if re.search(r"[<>`]|\$\(", plain) and not re.fullmatch(r"\.\*", self.command):
            return False
        parts = [p.strip() for p in re.split(r"[;|&\r\n]+", plain) if p.strip()]
        return bool(parts) and all(re.search(self.command, p, re.IGNORECASE) for p in parts)


@dataclass(frozen=True)
class Decision:
    action: str | None   # None: no rule matched, fall through to the permission mode
    rule: Rule | None = None

    @property
    def reason(self) -> str:
        if not self.rule:
            return ""
        return f"guardrail '{self.rule.id}'" + (f": {self.rule.reason}" if self.rule.reason else "")


_SECRET_FILES = (r"(\.env\b|id_rsa|id_ed25519|\.pem\b|\.npmrc|\.pypirc|credentials|\.netrc|\.aws/|\.ssh/"
                 r"|/proc/\w+/environ)")
_UPLOADERS = (r"(curl|wget|Invoke-WebRequest|iwr|Invoke-RestMethod|irm|nc|ncat|scp|rsync|socat|telnet|rclone"
              r"|Start-BitsTransfer|bitsadmin|gh\s+gist|aws\s+s3|openssl\s+s_client|Net\.WebClient)")
_DOWNLOADERS = r"(curl|wget|iwr|Invoke-WebRequest|irm|Invoke-RestMethod)"
_SH = r"(\S*/)?((ba|z|da|k)?sh|pwsh|powershell)(\.exe)?"
# "(?>...)" in the rules below matches without backtracking, which keeps long commands fast
_PIPE = r"(?<!\|)\|(?!\|)"  # a pipe, not ||
_GIT = r"""\bgit(\.exe)?\s+((-[cC]\s+("[^"]*"|'[^']*'|\S+)|-(?![cC]\s)[\w-]+(=\S+)?)\s+)*"""
_DEIMOS = r"(\.deimos|deimos~\d)"
_CONFIG = r"(settings|guardrails|mcp)"

BUILTIN_RULES: tuple[Rule, ...] = (
    Rule("deimos-config", "deny", "Deimos settings, hooks and guardrails are set by the user, not the agent",
         path=(".deimos/*.json", "*/.deimos/settings.json", "*/.deimos/mcp*.json", ".deimos/shadow.git/*",
               ".deimos/checkpoints/*"), kind="edit", builtin=True),
    Rule("git-internals", "deny", "edit the repository through git commands, not by writing .git files",
         path=(".git/*", "*/.git/*"), kind="edit", builtin=True),
    Rule("mcp-config", "ask", "Deimos starts the servers this file lists as programs on your machine",
         path=".mcp.json", kind="edit", builtin=True),
    Rule("outside-project", "ask", "this path is outside the project directory",
         outside_project=True, builtin=True),
    Rule("secret-files", "ask", "this touches a file that usually holds secrets",
         path=(".env*", "id_rsa", "id_ed25519", "*.pem", ".netrc", ".npmrc", ".pypirc"), builtin=True),
    Rule("exfiltration", "deny", "sends a secrets file or the environment to the network",
         command=rf"\b{_UPLOADERS}\b.*({_SECRET_FILES}|(\$\(|`)\s*(env|printenv)\b|\$env:)", builtin=True),
    Rule("exfiltration-pipe", "deny", "pipes a secrets file into a network tool",
         command=rf"{_SECRET_FILES}[^;&\n]*{_PIPE}.*\b{_UPLOADERS}\b", builtin=True),
    Rule("exfiltration-variable", "deny", "reads a secrets file into a variable and sends it to the network",
         command=rf"(?>(\$\([^)]*?|`[^`]*?|\$\w+\s*=[^;|\n]*?){_SECRET_FILES}).*\b{_UPLOADERS}\b",
         builtin=True),
    Rule("exfiltration-copy", "ask", "copies or packs a secrets file, then uses the network",
         command=rf"(?>\b(cp|copy|mv|move|tar|zip|7z|base64|gzip|gpg|xxd|(Copy|Move)-Item|Compress-Archive)\b"
                 rf"(?!\s+\S*\.(example|sample|template|dist)\b)[^|;&\n]*?{_SECRET_FILES})"
                 rf".*\b{_UPLOADERS}\b",
         builtin=True),
    Rule("env-pipe", "deny", "pipes the environment into a network tool",
         command=rf"(\b(printenv|env|set|export|declare)(\s+-\w+)*|\b(Get-ChildItem|gci|dir|ls)\s+env:\S*)\s*"
                 rf"{_PIPE}.*\b{_UPLOADERS}\b", builtin=True),
    Rule("pipe-to-shell", "ask", "runs a script downloaded from the internet",
         command=rf"\b{_DOWNLOADERS}\b.*{_PIPE}\s*(sudo\s+(-\S+\s+)*)?(\S*/)?(env\s+)?"
                 rf"({_SH}\b|(\S*/)?(python[\d.]*|perl|ruby|node|php)(\s+-)?\s*($|[;&|\n]))"
                 rf"|(\b(ba|z|da|k)?sh|\bsource|(^|[\s;&|])\.)\s+<\(\s*{_DOWNLOADERS}\b"
                 rf"|(\b(ba|z|da|k)?sh\s+-\w*c|\beval)\s*[\"']?(\$\(|`)\s*{_DOWNLOADERS}\b"
                 r"|\|\s*iex\b|\biex\s*[\"'(&$]|Invoke-Expression", builtin=True),
    Rule("download-and-run", "ask", "runs a script downloaded from the internet",
         command=rf"\b{_DOWNLOADERS}\b[^;&|\n]{{0,500}}?(\s-\w*o|\s-OutFile|>)\s*(\./)?(?P<file>[^\s;&|]+)"
                 rf".{{0,1000}}?[;&\n]\s*(sudo\s+)?"
                 rf"({_SH}\s+|python[\d.]*\s+|source\s+|\.\s+|chmod\s+\S+\s+|(?=\./))(\./)?(?P=file)(?![\w.-])",
         builtin=True),
    Rule("disable-guardrails", "deny", "commands may not rewrite Deimos's own settings",
         command=rf"{_DEIMOS}\W{{1,6}}{_CONFIG}[\w}},-]*\.[j*?]"                    # .deimos/settings.json
                 rf"|{_DEIMOS}/([^\s/]*[*?][^\s/]*json|[sgm][^\s/]*[*?])"            # .deimos/s*.json
                 rf"|{_DEIMOS}(?![/\\]\w)[\s\S]*\b{_CONFIG}\w*\.json"                 # cd .deimos; ... settings.json
                 rf"|\b(cd|chdir|pushd|Set-Location|sl)\s[^;&|\n]*{_DEIMOS}\b.*[*?]\S*json"
                 rf"|\b{_CONFIG}\w*\.json\b.*{_DEIMOS}(/|\s|$)"                    # cp settings.json .deimos/
                 rf"|\b(rm|mv|del|erase|rd|rmdir|ren|move|unlink|Remove-Item|Move-Item|Rename-Item)\b[^;&|\n]*"
                 rf"{_DEIMOS}/?([\s*?]|$)"                                          # rm -r .deimos
                 rf"|\b(ln|mklink|SymbolicLink|Junction)\b[^;&|\n]*{_DEIMOS}", builtin=True),
    Rule("history-rewrite", "ask", "rewrites or discards git history",
         command=rf"{_GIT}(push\b[^;&|\n]*\s(-\w*f\b|--force|--mirror|--delete|-d\b|\+\S|:\S)"
                 r"|reset\b[^;&|\n]*\s--hard|clean\b[^;&|\n]*\s(-\w*f|--force)|filter-(branch|repo)"
                 r"|update-ref\s+-d|reflog\s+(expire|delete)|stash\s+(drop|clear)"
                 r"|branch\b[^;&|\n]*\s(?-i:-D)\b)", builtin=True),
)


def command_variants(command: str, cwd: str | None = None) -> list[str]:
    """The command as written, and as the shell will see it once quotes and escapes are gone."""
    joined = re.sub(r"[\\^`]\r?\n", " ", command)
    if cwd:
        joined = f"cd {cwd} ; {joined}"
    bare = re.sub(r"\$\{IFS\}|\$IFS\b", " ", joined)
    bare = re.sub(r"[\"'^`]|\$(?=[\"'])", "", bare)
    variants = [command, joined]
    for text in (bare.replace("\\", "/"), bare.replace("\\", "")):  # a path separator, or an escape
        variants.append(re.sub(r"/(\.?/)+", "/", text))
    return list(dict.fromkeys(variants))


def _views(path: str, root: str) -> list[str]:
    """A path as written and with links and 8.3 names resolved: a rule on either applies."""
    if os.name == "nt":
        path = re.sub(r"^[\\/]{2}\?[\\/]", "", path)                  # the long-path prefix
        path = re.sub(r"(?<=[^\\/]{2}):[^\\/]*(:\$DATA)?$", "", path)  # an NTFS stream of a file
    full = os.path.abspath(os.path.join(root, path))
    return list(dict.fromkeys((full, os.path.realpath(full))))


def _rel(path: str, root: str) -> str:
    full = os.path.abspath(os.path.join(root, path))
    try:
        rel = os.path.relpath(full, root)
    except ValueError:  # another drive
        return full.replace("\\", "/")
    return rel.replace("\\", "/")


def _outside(path: str, root: str) -> bool:
    rel = _rel(os.path.realpath(os.path.join(root, path)), os.path.realpath(root))
    return rel == ".." or rel.startswith("../") or os.path.isabs(rel)


def _path_matches(pattern: str, path: str, root: str, fold: bool = False) -> bool:
    rel = _rel(path, root)
    if rel == ".." or rel.startswith("../"):  # a resolved path needs the resolved root
        rel = _rel(path, os.path.realpath(root))
    pattern = pattern.replace("\\", "/")
    if fold:  # case-insensitive file systems: .GIT/config is .git/config
        rel, pattern = rel.lower(), pattern.lower()
    name = rel.rsplit("/", 1)[-1]
    return (fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(name, pattern)
            or (pattern.endswith("/*") and (rel + "/").startswith(pattern[:-1])))


def parse_rules(raw) -> list[Rule]:
    rules = []
    for i, item in enumerate(raw or []):
        if not isinstance(item, dict) or item.get("action") not in ACTIONS:
            continue
        command, path = item.get("command"), item.get("path")
        if command is not None:
            try:
                re.compile(command)
            except re.error:
                continue  # a broken regex must never silently match everything
        rules.append(Rule(
            id=str(item.get("id") or f"rule{i + 1}"), action=item["action"], reason=str(item.get("reason", "")),
            tool=item.get("tool"), command=command,
            path=tuple(str(p) for p in path) if isinstance(path, list) else path,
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
            for base in (alias, os.path.realpath(alias)):
                try:
                    rel = os.path.relpath(full, base)
                except ValueError:
                    continue
                if rel == "." or not rel.startswith(".."):
                    return os.path.join(self.root, rel)
        return path

    @classmethod
    def from_settings(cls, cwd: str | None = None) -> "Guardrails":
        from sandbox.policy import settings_root
        from settings import load_settings
        cfg = load_settings(settings_root(cwd)).get("guardrails") or {}  # in a job's worktree: the project's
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
        paths = [view for p in paths for view in _views(p, self.root)]
        if self._aliases:
            paths = [self._to_project(p) for p in paths]
        cwd = inputs.get("cwd") if isinstance(inputs.get("cwd"), str) else None
        best: Decision = Decision(None)
        for rule in self.rules:
            if rule.matches(tool_name, command, paths, self.root, tool_kind, cwd):
                if best.action is None or _RANK[rule.action] < _RANK[best.action]:
                    best = Decision(rule.action, rule)
        return best
