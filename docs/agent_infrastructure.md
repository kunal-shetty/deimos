# Agent infrastructure

This page covers the safety, autonomy, memory, protocol and observability layers. Each section
names its code and settings. Settings go in `~/.deimos/settings.json` (user) or
`<project>/.deimos/settings.json` (project). Project settings override user settings key by key. Background jobs and sub-agents
work in git worktrees and use the project's settings there, including its budget and approved hooks.

## 1. Sandbox and safety

### Sandbox (`sandbox/`, tool `sandbox_run`, `/sandbox`)
The agent runs the code it writes with `sandbox_run`. There are three backends:

| Backend | Isolation | Network | Notes |
|---|---|---|---|
| `docker` | Container with all caps dropped, no-new-privileges, pid/cpu/memory limits. Set `runtime` to `runsc` (gVisor) or a Kata runtime to give each sandbox its own kernel (Kata runs a microVM per container; it can use Firecracker). | `--network none`, or an `--internal` network whose only route out is the egress proxy sidecar | One long-lived container per session; the project is bind-mounted at `/workspace` |
| `e2b` | Firecracker microVM in E2B's cloud | Host allowlist enforced by E2B (`deny_out` all, `allow_out` the policy's hosts; wildcards work) | `pip install deimos[e2b]` and set `E2B_API_KEY`. The project is uploaded once; changed files are copied back |
| `local` | **None.** A subprocess with a scrubbed environment and `HTTP(S)_PROXY` pointed at the egress proxy | Only for programs that honour the proxy variables | Fallback when nothing else is available. Treated as unsandboxed by the permission system |

`backend: "auto"` picks docker, then e2b, then local. On an isolated backend, `sandbox_run` runs
without asking in `auto-edit` and `auto` modes. The workspace is snapshotted before every command,
so a command that breaks something can be rolled back.

The policy is set before the agent runs, never by the agent:

```json
"sandbox": {
  "backend": "auto",
  "workspace": "rw",
  "egress": ["pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "*.github.com"],
  "secrets": ["NPM_TOKEN"],
  "image": "python:3.12-slim",
  "runtime": "runsc",
  "timeout": 120, "cpus": 2, "memory": "2g"
}
```

- `egress: []` blocks the network entirely. If `egress` is left out, the default allowlist is
  used: PyPI, npm, GitHub, crates.io and the Go proxy.
- Only the env vars named in `secrets` enter the sandbox. `.env` files read as empty in Docker and
  aren't uploaded to E2B, so an app that needs a value from `.env` needs its name in `secrets`.
- In Docker, `.git` is read-only and `.deimos` is hidden, because hooks and settings in them run on
  your machine. `git commit` therefore fails inside the sandbox; Deimos commits outside it.
- Guardrails stop the agent from editing `.deimos/*.json`, so it can't widen its own policy.

### Egress proxy (`sandbox/egress.py`)
This is a deny-by-default HTTP/CONNECT proxy. HTTPS goes through CONNECT, so the proxy sees only
host names, never the content. Blocked hosts get a 403, are logged, and are reported back to the
agent ("Network access was blocked for: ..."). `/sandbox` shows recent blocks.

### Deterministic guardrails (`agent/guardrails.py`, `/guardrails`)
Fixed rules are checked before the permission mode, the user's "always" grants or the model:
`deny` refuses the call in every mode, `ask` always asks, and `allow` skips the prompt. Deny beats
ask, and ask beats allow. The built-in rules protect Deimos's own config, `.git/`, paths outside
the project and secrets files. They also block exfiltration patterns (uploading `.env`, piping
the environment to curl) and flag pipe-to-shell installs and history rewrites. Projects add
their own rules:

```json
"guardrails": {"rules": [
  {"id": "no-prod", "action": "deny", "tool": "run_command", "command": "kubectl .*prod"},
  {"id": "tests-ok", "action": "allow", "tool": "run_command", "command": "^pytest( |$)"}
]}
```

The model-based danger check can only raise a call to "ask". It never allows anything.

### Snapshots and rollback (`agent/snapshots.py`, `/snapshots`, `/rollback`)
A private shadow git repo in `.deimos/shadow.git` commits the working tree before the first
edit of each request and before every command. It never touches your repo, index or branches.
`/rollback [n|id]` restores everything, including what shell commands changed. When the
project's checks still fail after `verify.max_attempts`, Deimos rolls the workspace back to the
start of the request and retries once with a different approach (`verify.rollback_on_fail`).
Files your `.gitignore` excludes are not covered. `/undo` still restores file edits only.

## 2. Autonomy

### Sub-agents in worktrees (`agent/subagent.py`, `agent/worktree.py`)
With `delegate`, each worker gets its own git worktree. The worktree starts from your current
uncommitted state, which is captured with a throwaway index. Workers can't collide. When they
finish, their patches are applied to the main tree, and a patch that conflicts is left in its
worktree for you to inspect. This needs a git repo with one commit, and Deimos must be started
at the repo's top directory (`subagents.worktrees`). Otherwise workers share the tree and claim
files.

### Best-of-N (`agent/best_of_n.py`, tool `best_of_n`, `/best [N] <task>`)
This runs N attempts in parallel worktrees, each with a different approach hint. It then runs
the project's checks in each worktree and keeps the best attempt. Attempts are ranked by: all
checks pass, then the number of checks passed, then the fewest test-gaming findings, then the
smallest diff. Only the winning attempt is merged.

### Spec-driven development (`agent/spec.py`, `/spec`)
`/spec <task>` writes `.deimos/specs/<id>.md`, which holds the goal, requirements, checkable
acceptance criteria, files, test plan, out-of-scope items and open questions. Edit the file
if you like. `/spec approve` then builds from the file as it is on disk, and the agent must
report each acceptance criterion as met or not met. Plan mode (`/plan`) is still there for
lighter-weight confirmation.

### Self-verification and test gaming (`agent/verify.py`, `agent/test_quality.py`)
After edits, Deimos runs the tests plus any linters and type checkers the project configures:
ruff/flake8, mypy, npm `lint`/`typecheck`, tsc, clippy and go vet (`verify.lint`). It doesn't
finish until they pass. Edited test files are compared with their pre-turn versions. Tests
with no assertions, constant-only assertions (`assert True`, `x == x`), skips or xfails,
deleted tests, or fewer assertions than before are sent back to the agent once
(`verify.test_quality`).

### Background jobs (`agent/jobs.py`, `deimos bg`, `deimos jobs`, `/bg`, `/jobs`)
```bash
deimos bg "fix the flaky date test" --pr
deimos jobs                      # status
deimos jobs show <id>            # journal and final answer
deimos jobs resume --all         # continue jobs a crash or reboot interrupted
```
A job runs detached, in its own worktree on branch `deimos/job-<id>`, headless in `auto` mode.
Anything that would need a person, such as dangerous commands, guardrail asks or outward
actions, is declined and listed in the final answer. After every model step, the conversation
and an event journal are saved to `~/.deimos/jobs.db` (SQLite WAL), so a crashed job resumes
from its last step. This is a local stand-in for Temporal or Inngest: it runs on one machine,
and it does not retry across hosts. When the job is done, its changes are committed to the job
branch. With `--pr`, the branch is pushed and `gh pr create` opens a PR.

## 3. Context and memory

### Progressive tool disclosure (`tools/load_tools.py`)
Only the core tools are sent with every request: reading, writing, editing, `run_command`,
`sandbox_run`, search, `find_symbol` and `delegate`. Everything else (git, web, documents,
skills, MCP servers, browser, code mode, best-of-N) is listed by name in `load_tools`, and the
full schemas are sent once the agent loads those tools. Loaded tools are appended at the end
and the catalog text doesn't change, so the prompt-cache prefix stays stable
(`tools.progressive`).

### Compaction
When the context fills up, old turns are summarized into a rolling session summary. The summary
is also archived to episodic memory (`agent/core.py: _compact_if_needed`).

### Memory layers
| Layer | What | Where |
|---|---|---|
| Episodic | What happened: past conversations, session summaries | Supabase |
| Semantic | Facts about the user and projects | Supabase |
| Procedural | How-tos: steps that fixed a problem before | `~/.deimos/procedures.json` |

**Procedural memory** (`memory/procedural.py`, `/procedures`): when a request hits a problem
(a failing check or tool error) and still finishes, the fast model is asked for a reusable
lesson, written as a trigger plus steps. Matching procedures (BM25 ranking, scoped to the
project or global) are added to later requests. This works without an account.

**Sleep-time consolidation** (`memory/consolidate.py`, `deimos consolidate`, `/consolidate`):
this runs at most once a day, on a background thread when a session starts. It merges
near-duplicate procedures, condenses long ones and forgets stale ones.

### Code index (`tools/code_index.py`, tools `find_symbol`, `list_symbols`, `find_references`, `/index`)
Python files are parsed with `ast`. JS/TS, Go, Rust, Java/Kotlin, C# and Ruby are parsed with
declaration patterns. The index is cached per file by mtime in `.deimos/index.json`. This is
symbol-level search, not an LSP: there is no type resolution, and references are word-boundary
matches.

## 4. Tooling and protocols

### MCP (`tools/mcp_client.py`, `/mcp`)
Servers are configured in `.mcp.json` (project) or `~/.deimos/mcp_servers.json` (user), in the
usual `{"mcpServers": {...}}` format, with stdio `command`/`args`/`env` or streamable-HTTP
`url`/`headers`. `${VAR}` is expanded from the environment. Configured servers connect at
startup. Their tools appear as `mcp__<server>__<tool>`, load on demand, and their output is
treated as untrusted.

### A2A (`web/a2a.py`, `deimos a2a`; tool `ask_agent`)
`deimos a2a` serves an agent card (`/.well-known/agent-card.json`) and JSON-RPC
`message/send`, `tasks/get` and `tasks/cancel`. Each task runs as a background job. The server
binds to 127.0.0.1 and requires the bearer token in `~/.deimos/a2a_token`. `ask_agent` is the
client: it is outward, so it always asks before it sends anything.

### Skills and hooks
`skills/<name>/SKILL.md` folders are listed with `list_skills` and loaded with `read_skill`.
Hooks (`pre_tool`, `post_tool`, `post_edit`, `on_stop`) are documented in the user guide.

### Code mode (`tools/code_mode.py`, tool `run_tool_script`)
The agent writes one Python script that calls `tools.<name>(**args)`, for example to read 20
files and print only what matters. The script runs in a separate process (`python -I`, scrubbed
environment, 120 s limit). Each tool call goes back over a pipe through the normal permission
checks, guardrails, hooks and checkpoints.

### Browser (`tools/browser.py`, tool `browser_check`)
`pip install deimos[browser] && playwright install chromium`. This opens a URL in headless
Chromium, optionally clicks, fills or waits, and reports the title, visible text, console
errors, failed requests and a screenshot under `.deimos/screenshots/`. The tool is only
registered when Playwright is installed.

## 5. Production extras

### Observability (`agent/tracing.py`, `/trace`)
Every request is traced with OpenTelemetry GenAI semantic conventions. Each request is an
`invoke_agent deimos` span, each model call is a `chat <model>` span (model, input, output and
cached tokens, finish reason) and each tool call is an `execute_tool <name>` span. Spans are
written as OTLP JSON to `.deimos/traces/<session>.jsonl`. When `OTEL_EXPORTER_OTLP_ENDPOINT` is
set (plus `OTEL_EXPORTER_OTLP_HEADERS`), they are also posted to that endpoint, so Jaeger,
Tempo, Honeycomb, Langfuse or Phoenix can show them. `/trace` prints a timeline of the last
request.

### Eval harness (`evals/`)
```bash
python -m evals run                                   # scripted, offline
python -m evals run --mode live --json after.json     # real model, incl. SWE-style tasks
python -m evals compare before.json after.json        # numbers side by side
```
SWE-style tasks (`evals/swe_tasks.py`) are phrased as issues. They have visible tests that must
keep passing, plus hidden tests that are written only after the agent finishes and decide
whether the fix is real. An `llm_judge` check scores the diff against a rubric
(`--judge-model`). The summary reports the pass rate, the mean judge score and per-category
results.

### Prompt-injection defense (`agent/untrusted.py`)
Results from files, search, web, MCP, the browser and other agents are wrapped in
`<untrusted_data source=...>`. The system prompt says that content inside these markers is data
and never instructions. Any tool output that looks like an injection gets an explicit warning
line. Code enforces the real limits: guardrails, permission modes and the sandbox policy.

### Cost budgets (`llm/costs.py`)
Every client records each call on one shared meter and asks it before sending the next request, so
the main model, the fast model and sub-agents share the same limits. `"budget": {"task": 0.5,
"session": 5}` sets them in dollars; a project file can only lower them, and prices are read only
from the user's settings. Limits are fixed when a request starts, so the agent can't change them
by editing settings. The cost of each request is on its trace as `deimos.cost_usd`. See the
[User Guide](user_guide.md#cost-and-budgets) for the commands.

### Prompt caching and model routing (`llm/router.py`)
Anthropic requests mark the stable prefix with `cache_control`. OpenAI-compatible providers cache
long shared prefixes automatically. Cached tokens show up in traces. With
`"routing": {"enabled": true}`, fixed rules send exploration steps (the steps after successful
read-only tool calls) to the fast model. The strong model handles the first step of each request,
recovery after any failure, and all JSON side calls (plans, specs, repairs).
