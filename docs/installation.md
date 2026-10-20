# Installation Guide

This guide will walk you through setting up Deimos on your local machine.

## Prerequisites

- **Python 3.11+** from [python.org](https://www.python.org/downloads/). On Windows, tick
  "Add python.exe to PATH" in the installer.
- **An API key for one model provider:** [Groq](https://console.groq.com/keys),
  [Anthropic (Claude)](https://platform.claude.com/settings/keys),
  [OpenAI](https://platform.openai.com/api-keys) or [OpenRouter](https://openrouter.ai/settings/keys).
- Optional: a **Tavily** key (web search) and a **TypeSafe** key (Jev structured decisions).

## 1. Install

**macOS, Linux, WSL**

```bash
curl -fsSL https://raw.githubusercontent.com/kunal-shetty/deimos/main/scripts/install.sh | sh
```

**Windows (PowerShell)**

```powershell
irm https://raw.githubusercontent.com/kunal-shetty/deimos/main/scripts/install.ps1 | iex
```

The installer:

1. finds Python 3.11 or newer,
2. creates a private environment in `~/.deimos/venv` (so nothing touches your other Python projects),
3. installs the latest Deimos from GitHub into it, and
4. adds a `deimos` command to your PATH: a link in `~/.local/bin` on macOS/Linux, or
   `%USERPROFILE%\.deimos\bin` on Windows. Only `deimos` is added, not the environment's
   `python` or `pip`.

Open a new terminal afterwards so the command is found. Running the installer again updates an
existing install. Options (set as environment variables before running it): `DEIMOS_REF` to install
another branch, `DEIMOS_HOME` to change the install folder, `DEIMOS_NO_MODIFY_PATH=1` to leave your
PATH alone.

**Update:** `deimos update`. **Uninstall:** delete `~/.deimos` and the `deimos` command
(`~/.local/bin/deimos`, or remove `%USERPROFILE%\.deimos\bin` from your user PATH on Windows).

## 2. First run

The first time you run `deimos`:

1. **Pick your model provider and enter its key.** Deimos checks the key with the provider and
   saves it to `~/.deimos/.env`. Run `deimos setup` any time to switch providers or change keys.
2. **Sign in.** A sign-in page opens in your browser: create an account with your email and a
   password, or sign in to an existing one. Your account is what lets Deimos remember you and
   your projects between sessions; without it Deimos still works, with memory off. Manage it with
   `deimos login`, `deimos logout` and `deimos whoami`.

Settings are read from, in order of priority: environment variables, a `.env` next to the source
(for a development checkout), then `~/.deimos/.env`.

```env
# One provider (deimos setup writes these)
LLM_PROVIDER=anthropic                    # groq | anthropic | openai | openrouter
ANTHROPIC_API_KEY=your_key                # or GROQ_API_KEY / OPENAI_API_KEY / OPENROUTER_API_KEY

# Optional features
TAVILY_API_KEY=your_tavily_api_key        # web search
TYPESAFE_API_KEY=your_typesafe_api_key    # Jev structured decisions (else your provider's fast model)

# Optional tuning
LLM_MODEL=claude-opus-5-5                 # main model (default per provider)
LLM_MODEL_FAST=claude-haiku-5-5           # side jobs: titles, summaries, decisions
MAX_ITERATIONS=30
PLAN_MODE_DEFAULT=true
```

| Provider | Default model | Fast model |
|---|---|---|
| Groq | `openai/gpt-oss-120b` | `openai/gpt-oss-20b` |
| Anthropic | `claude-opus-5-5` | `claude-haiku-5-5` |
| OpenAI | `gpt-5.4` | `gpt-5.4-mini` |
| OpenRouter | `openai/gpt-oss-120b` | `openai/gpt-oss-20b` |

`/model <name>` switches the model inside a session and remembers it for that provider.

With Claude, a request the model declines is retried on Anthropic's recommended fallback model
(server-side fallbacks), and when Deimos trims old messages to fit the context window, Claude's
earlier reasoning for them is dropped rather than the request failing.

Behaviour settings (permission mode, tool output limit, hooks) live in `~/.deimos/settings.json`
or a project's `.deimos/settings.json`; see the [User Guide](user_guide.md).

## 3. Developing Deimos

```bash
git clone https://github.com/kunal-shetty/deimos && cd deimos
python -m pip install -e ".[dev]"
python -m pytest
```

In a git checkout, `deimos update` pulls and reinstalls the checkout instead of downloading.

## 4. Hosting the memory database

This section is for whoever runs the Supabase project behind Deimos accounts (the hosted project
is built in as `HOSTED_SUPABASE_URL` / `HOSTED_SUPABASE_ANON_KEY` in `config.py`; set
`SUPABASE_URL` and `SUPABASE_KEY` in the environment to point a copy of Deimos at your own).
Users never need any of this.

The anon key ships inside Deimos, which is how Supabase is designed to be used, **but only with
Row Level Security on**. Run every step below before distributing a build that contains the key.

1. Create the tables with the SQL below.
2. Run [`memory/migrations/001_search.sql`](../memory/migrations/001_search.sql) (memory search).
3. Run [`memory/migrations/002_auth_rls.sql`](../memory/migrations/002_auth_rls.sql): it creates a
   `users` row for every account and turns on Row Level Security so each signed-in user can read
   and change only their own rows. Without it, anyone with the anon key can read everyone's data.
4. In **Authentication > Sign In / Providers**, keep Email enabled. Decide whether new accounts
   must confirm their email (the default; the sign-in page tells users to check their inbox) and
   set **Site URL** so the confirmation link lands somewhere sensible.

Schema:

```sql
-- Users Table
CREATE TABLE users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at TIMESTAMPTZ DEFAULT now()
);

-- Conversations Table
CREATE TABLE conversations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID REFERENCES users(id) ON DELETE CASCADE,
    title TEXT,
    started_at TIMESTAMPTZ DEFAULT now(),
    ended_at TIMESTAMPTZ
);

-- Messages Table
CREATE TABLE messages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id UUID REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content JSONB,
    importance INT DEFAULT 0,
    summary TEXT,
    created_at TIMESTAMPTZ DEFAULT now()
);

-- Semantic Memory Table (General Facts)
CREATE TABLE semantic_memories (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID REFERENCES users(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    confidence FLOAT DEFAULT 0.75,
    frequency INT DEFAULT 1,
    last_updated TIMESTAMPTZ DEFAULT now()
);

-- Project Memory Table (Project-Specific Facts)
CREATE TABLE project_memories (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID REFERENCES users(id) ON DELETE CASCADE,
    project_name TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    confidence FLOAT DEFAULT 0.75,
    last_updated TIMESTAMPTZ DEFAULT now()
);

-- Episodic Memory Table (Session Summaries)
CREATE TABLE episodic_memories (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID REFERENCES users(id) ON DELETE CASCADE,
    conversation_id UUID REFERENCES conversations(id) ON DELETE CASCADE,
    summary TEXT,
    created_at TIMESTAMPTZ DEFAULT now()
);

-- Archive Memory Table (Compressed Long-term Context)
CREATE TABLE archive_memories (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID REFERENCES users(id) ON DELETE CASCADE,
    level INT NOT NULL,
    summary TEXT,
    source_ids UUID[],
    created_at TIMESTAMPTZ DEFAULT now()
);
```

### Memory search

Then run [`memory/migrations/001_search.sql`](../memory/migrations/001_search.sql) in the same SQL
editor (it's safe to run again). It adds full-text search columns and a `search_memories` function,
which lets Deimos recall only the memories relevant to each message: facts, project facts, earlier
session summaries and things you said before, ranked by relevance, confidence or importance, and
recency.

Without it, Deimos still works but loads every stored fact into the prompt at the start of each
session. **Upgrading an existing database:** run the migration once; nothing else changes.

## 5. Running Deimos

Once installed and configured, you can start the agent:

```bash
deimos
```

To launch the monitoring dashboard:
```bash
deimos dashboard
```
