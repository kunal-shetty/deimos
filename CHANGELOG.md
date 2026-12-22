# Changelog

Notable changes to Deimos. This project follows
[Semantic Versioning](https://semver.org/).

## Unreleased

### Added

- Cost budgets: live cost per request and per session, and dollar limits with `/budget`,
  `--budget` or `"budget"` in settings
- `command_timeout` setting, and a `timeout` for single commands
- Live evals: `--repeat` for pass rates and `--budget` for a cost limit
- A snapshot is saved before `/undo` and before every rollback, so both can be reversed

### Security

- Reading a search pattern can no longer start a program, and file contents can no longer pass
  as tool calls or end their "untrusted data" markers early
- `fetch_url` and `browser_check` refuse private network addresses
- The Docker sandbox can no longer change git hooks, git config or Deimos settings on your machine,
  reach the host, or read `.env` files
- Guardrails see through quoting, links and chained commands; an "always allow" for one command no
  longer covers others chained to it

### Changed

- `git commit` doesn't work inside the Docker sandbox, where `.git` is now read-only

### Fixed

- MCP servers work with version 2 of the MCP SDK
- The sign-in page starts without a reverse-DNS lookup, which could stall on macOS
- Other websites can no longer read or inject into the local dashboard
- Losing the memory database no longer interrupts the agent
- Secrets are removed from text before it is saved to memory
- Ctrl+C no longer hangs while a sub-agent waits for approval, or breaks the conversation
- A check that times out no longer rolls back the agent's work
- Commands that time out are stopped together with everything they started
- Rollback no longer deletes ignored files when `.gitignore` has changed
- Background jobs follow the project's budget, checks, hooks and guardrails, and resume reliably
- Live evals work with every provider
- Edits keep a file's line endings

## 0.2.0 - 2026-11-04

First tagged release.

### Added

- Permission modes with diff previews before edits
- File checkpoints and `/undo` for each agent turn
- Verification loop: runs your tests before a turn can finish and sends failures
  back to the agent
- Hooks around tool calls, configured in `settings.json`
- Parallel sub-agents
- Plan mode with a dependency graph of steps that you approve before work starts
- One-line installers for macOS, Linux, WSL and Windows, plus `deimos setup`
- Optional long-term memory on Supabase, with Postgres full-text recall
- `DEIMOS.md` project instructions, tool output limits and a rolling session summary
- Settings file and a fast model for side jobs
- Eval harness with sandboxed tasks, deterministic checks, traces and a dashboard
- Terminal interface with slash commands
- MIT license, CI on Linux, macOS and Windows, contributing guide and issue templates

### Changed

- Deimos now works without Supabase; long-term memory is off until you connect it
- Tests no longer need a real `GROQ_API_KEY`
- Scripted evals now run on Windows, where `python3` does not exist

### Fixed

- Startup crash, context trimming, self-healing retries and plan tracking
- `DEIMOS_SOURCE` now accepts a local path, as documented, in both installers
- The website's install button pointed at a domain this project does not control; it
  now uses the official installer on GitHub
