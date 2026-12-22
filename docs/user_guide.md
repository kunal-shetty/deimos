# User Guide

Welcome to Deimos. This guide will help you get the most out of your autonomous coding agent.

## 1. Starting a Session

Run `deimos assemble` to start the agent. You can use flags to customize the session:
- `--verbose`: See full tool output previews.
- `--no-plan`: Skip the planning phase for simple tasks.

## 2. Using Slash Commands

Deimos supports several in-session commands to manage your experience:

### Session Management
- `/help`: Show all available commands.
- `/reset`: Clear current context (memory is preserved).
- `/exit`: Save session and quit.
- `/status`: Show current session info (working dir, models, decision backend, plan mode).

### Keys
- `shift+tab`: cycle the permission mode (shown under the input box).
- `\` then `enter`, or `alt+enter`: start a new line in your message.
- `tab`: complete a `/command`.
- `ctrl+c`: interrupt the agent.
- At an approval panel: `↑`/`↓` or `1`-`3` to choose, `enter` to confirm, `esc` to decline.

### Permissions and Undo
- `/mode [ask|auto-edit|auto|read-only]`: Show or switch the permission mode.
  - `ask` (default): show a diff and ask before each file edit; ask before each command.
  - `auto-edit`: apply file edits automatically (the diff is still shown); ask before commands.
  - `auto`: apply edits and run commands automatically. Pushes and PRs still ask.
  - `read-only`: the agent can read and search but not edit files or run commands.
- At an approval prompt: `y` allows once, `a` allows that kind of action for the rest of the
  session (all edits, one tool, or one command program such as `pytest`), `n` declines, and
  typing anything else declines and passes your text to the agent as instructions.
- Commands that look destructive (a known pattern, or flagged by the safety check) always ask,
  in every mode, and can't be allowed with `a`.
- `/undo`: Restore the files changed in the last agent turn (files the agent created are
  deleted). Run it again to go further back. Changes made by shell commands aren't tracked.
- `/checkpoints`: List the turns `/undo` can restore.
- Start a session in a given mode with `deimos assemble --mode auto-edit`, or set
  `"permission_mode"` in `.deimos/settings.json`.

### Cost and Budgets
- `/budget`: Show what this session has cost, per model, and the current limits.
- `/budget 0.50`: Stop any single request once it has cost $0.50.
- `/budget session 5`: Stop once the whole session has cost $5.
- `/budget off`: Remove both limits (`/budget task off` or `/budget session off` for one).

These last until you quit. `deimos --budget 0.50` sets the request limit at startup, and
`deimos bg "<task>" --budget 1` limits a background job. To keep limits, put them in settings:

```json
{ "budget": { "task": 0.50, "session": 5 } }
```

- The cost of the running request shows next to the spinner, and the session's in the footer.
  You get a warning at 80% of a limit.
- When a limit is reached, Deimos stops before the next model call. File changes are kept. Raise
  the limit and say "continue" to go on. A background job is left uncommitted; continue it with
  `deimos jobs resume <id> --budget 2`.
- A model call already under way is never cut off, so the final cost can pass the limit by that
  call, or by one call for each sub-agent running at the time.
- Main model, fast model and sub-agent calls all count. The short model calls that save memory
  when you quit are counted but never blocked.
- A project's `.deimos/settings.json` can lower your limits but not raise them.

Costs are estimates from the list prices in `llm/costs.py`; OpenRouter reports the real cost of
each request. They leave out taxes, discounts and calls that were interrupted halfway. If a
model's price isn't known, Deimos won't run it under a limit until you add the price, in dollars
per million tokens, to `~/.deimos/settings.json`:

```json
{ "budget": { "prices": { "my-model": { "input": 1.0, "cached": 0.1, "output": 4.0 } } } }
```

### Project Instructions
- `/init [--force]`: Explore the project and write a `DEIMOS.md` with its commands, layout and conventions.
- `/instructions`: List the `DEIMOS.md` files loaded into this session.

Deimos loads `~/.deimos/DEIMOS.md` plus every `DEIMOS.md` from the filesystem root down to the
working directory; the closest one takes precedence. Edit them freely — `/reset` reloads them.

### Account
- `/account`: Show which account is signed in; `/account logout` signs out.
- Outside a session: `deimos login` (opens the sign-in page), `deimos logout`, `deimos whoami`.

### Memory & Projects
- `/memory`: Show what Deimos remembers about you globally.
- `/projects`: List all projects Deimos knows about.
- `/project <name>`: Show specific memory for a project.
- `/title <text>`: Rename the current conversation.
- `/recall <text>`: Show which memories Deimos would recall for that text. With memory search set
  up (see the [Installation Guide](installation.md#memory-search)), each message you send recalls
  the most relevant facts, project facts, past sessions and earlier messages automatically.

### Planning
- `/plan [on|off]`: Toggle the planning phase.
- `/plans`: List all plans created in the current project.
- `/plan-reject`: Reject a pending plan and ask the agent to rethink.

### System
- `/model <name>`: Switch the LLM model (e.g., `gpt-4o`, `claude-3-5-sonnet`).
- `/verbose`: Toggle verbose tool outputs.
- `/clear-screen`: Clear the terminal.

### Long Sessions
- Tool outputs longer than `tool_output_limit` characters (default 8000, set in
  `.deimos/settings.json`) are shortened to their start and end; the full text is saved under
  `.deimos/outputs/` and the agent can page through it with `read_file`.
- When the conversation outgrows the context window, older messages are folded into a running
  summary that stays in the prompt, and are archived to episodic memory.

## 3. Prompting Tips

Deimos is an autonomous agent, but it works best when given clear constraints.

### Good Prompts
- **Specific**: "Refactor the `Agent.run` method in `agent/core.py` to support async tool calls, ensuring that no breaking changes are made to the `BaseTool` interface."
- **Iterative**: "First, analyze the current implementation of the memory system. Then, suggest three ways to improve the compression logic. Finally, implement the best one."
- **Constraint-based**: "Implement a new tool for reading PDF files, but do not add any new external dependencies to `pyproject.toml`."

### Dealing with Ambiguity
If a request is too broad (e.g., "Fix the bugs in the project"), Deimos will enter a **Clarification Phase**. It will ask you specific questions to narrow down the scope before it starts planning. Answer these questions to get a more accurate result.

## 4. The Planning Process

When `plan_mode` is on, Deimos follows these steps:
1. **Analysis**: Analyzes your request.
2. **Proposal**: Generates a detailed plan (Workflow DAG).
3. **Confirmation**: Awaits your approval. You can simply reply "Yes", "Proceed", or provide feedback to refine the plan.
4. **Execution**: Executes the tasks in the plan, updating the dashboard in real-time. Steps
   that don't depend on each other and touch different files can run in parallel sub-agents.

## 5. Checking Its Own Work

After a turn that changed files, Deimos runs the project's checks before it finishes. If they
fail, it reads the failure, fixes the cause and checks again (up to `verify.max_attempts` times,
default 2), then tells you if they still fail.

- Checks come from `verify.commands` in settings, or are detected: `python -m pytest -q -x`,
  `npm test`, `cargo test`, `go test ./...`.
- Changes to documentation only (`.md`, `.rst`, `.txt`) skip the checks, and a quick decision
  skips them when a change can't affect what the tests cover (e.g. a reworded comment).
- The checks are ordinary commands, so the permission mode applies: in `ask` mode, choose
  "don't ask again" once for `pytest`.

```json
{ "verify": { "commands": ["python -m pytest -q", "ruff check ."], "max_attempts": 3 } }
```

Set `"verify": {"enabled": false}` to turn it off.

## 6. Parallel Sub-agents

Deimos can hand independent pieces of work to sub-agents that run at the same time, each with a
fresh context, the same tools and the same permission mode. It does this on its own for
independent plan steps, or when you ask (e.g. "use sub-agents to update the three services").
Their tool calls appear prefixed with the task label, like `[s2] Update(api/routes.py)`, and
approval prompts from them are shown one at a time.

- The first sub-agent to edit a file owns it; the others leave it alone.
- `ctrl+c` stops all of them after their current step.
- Run at most `subagents.max_parallel` at once (default 2). More parallel requests can hit the
  model provider's rate limits; Deimos waits and retries when that happens.

## 7. Hooks

Hooks are shell commands that run around tool calls, configured under `"hooks"` in
`~/.deimos/settings.json` or a project's `.deimos/settings.json`:

```json
{
  "hooks": {
    "pre_tool":  [{ "command": "python scripts/guard.py", "tools": ["run_command"] }],
    "post_edit": ["ruff format $DEIMOS_FILES"],
    "on_stop":   [{ "command": "npm run lint", "timeout": 120 }]
  }
}
```

| Event | Runs | A non-zero exit... |
|---|---|---|
| `pre_tool` | before a tool runs (after approval) | blocks the tool; the output is the reason |
| `post_tool` | after any tool | adds the output to the tool result |
| `post_edit` | after a file edit | adds the output to the tool result |
| `on_stop` | when Deimos is about to finish a turn | sends the output back and Deimos keeps working |

An entry is a command string or an object with `command`, optional `tools` (only run for these
tools) and `timeout` in seconds (default 60). Each hook gets `DEIMOS_EVENT`, `DEIMOS_TOOL`,
`DEIMOS_TOOL_INPUT` (JSON) and `DEIMOS_FILES` as environment variables, and the same details as
JSON on stdin.

**Trust:** hooks in your own `~/.deimos/settings.json` always run. Commands defined by a project
(its hooks and `verify.commands`) run only after you approve them once; Deimos remembers the
approval for that project until the commands change, so a cloned repository can't run commands
without your say-so.
