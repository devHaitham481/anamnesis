# LOG.md - Implementation Log

## 2026-11-05 — Sprint 1: Setup & Core Gateway

- **Project setup:** `pyproject.toml` (Python ≥3.11, litellm, pydantic, python-dotenv; dev: pytest, pytest-asyncio, ruff, mypy). Package skeleton `src/{core,providers,cli,web}`, `tests/`, `.gitignore`, `.env.example`. Dev env: `uv venv -p 3.13 .venv && uv pip install -e ".[dev]"` (system Python is 3.9).
- **Config (`src/config.py`):** `load_settings()` merges `.env` with the process environment (env wins); keys stored as `SecretStr`; `Settings.require_key()` raises `MissingAPIKeyError`. Model defaults overridable via `NEXUS_CLAUDE_MODEL` / `NEXUS_GEMINI_MODEL`.
- **Router (`src/providers/router.py`):** `ProviderRouter` (alias `ProviderManager`) resolves `claude`/`gemini` aliases or `anthropic/…`/`gemini/…` strings, injects the key, and normalizes LiteLLM output into `CompletionResult` / `StreamChunk` (`src/providers/models.py`). Completion function is injectable for testing.
- **Tests:** 16 unit tests (config + router via LiteLLM `mock_response`, no network). 4 live integration tests for Claude & Gemini (complete + stream) are **skipped** — no `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` in the environment. Add them to `.env` and run `pytest -m integration`.
- **Open item:** default model IDs (`anthropic/claude-sonnet-5-5`, `gemini/gemini-2.5-flash`) are unverified against live APIs until keys are provided.

## 2026-11-05 — Sprint 2: Local Memory & Context

- **`src/core/db.py`:** async SQLite (`aiosqlite`, WAL, FK cascade) with `providers`, `threads`, `messages` tables + FTS5 keyword index kept in sync by triggers. Monotonic message ids enable cross-process change polling (`messages_after`, `threads_signature`).
- **`src/core/vector.py`:** LanceDB index (cosine) keyed by message id. Default embedder is local `fastembed` (`BAAI/bge-small-en-v1.5`, ~10 ms/embed, cached under `<data_dir>/models`); `HashEmbedder` for tests. Auto-rebuilds if embedding dimension changes.
- **`src/core/context.py`:** `assemble_prompt()` = one system message (prompt + retrieved snippets) + recent history within a char budget, always starting on a user turn.
- **`src/core/chat.py`:** `ChatService` — single orchestrator for TUI and web: persists user msg → retrieves cross-thread snippets (excluding in-window history, min cosine 0.6, calibrated on bge-small) → streams via router → persists assistant msg (partial + note if interrupted) → indexes. Degrades gracefully to keyword-only memory if the embedder can't load; `backfill_index()` catches up on start.
- **Tests:** 26 new (db, vector, context, chat) incl. <50 ms latency checks for DB lookups and vector search.

## 2026-11-05 — Sprint 3: Terminal UI

- **`src/cli/app.py`** (`python -m src.cli` / `nexus`): Textual app with thread sidebar, model `Select` + `Ctrl+T` toggle, streaming Markdown chat canvas (`Markdown.get_stream`), `Ctrl+N` new thread. Talks only to `ChatService` (no direct DB access). Logs to `<data_dir>/nexus.log` so nothing corrupts the terminal.
- **Slash commands** (`src/cli/commands.py`): `/help /new /model /history /search /open N /rename /delete (confirm) /quit`.
- **Live sync:** polls the service change feed (message ids + thread signature) every second so messages/threads written by the web UI or another terminal appear automatically; handles deletion of the open thread elsewhere.
- **Robustness:** missing API key → inline guidance, input preserved, no request sent; provider errors shown inline; switching threads mid-stream keeps the stream persisting.
- **Bug caught by tests:** `MarkdownStream.write` is a coroutine — un-awaited it rendered nothing. Fixed, and pytest now treats `RuntimeWarning` as an error. Verified visually via SVG screenshot.
- **Tests:** 11 pilot-driven TUI tests + 8 command-parser tests.

## 2026-11-05 — Sprint 4: Web Dashboard & Sync

- **`src/web/main.py`** (`python -m src.web` / `uvicorn src.web.main:app`): REST (`/api/health`, `/api/models`, `/api/threads` CRUD, `/api/threads/{id}/messages`, `/api/search`), SSE turn streaming (`POST /api/threads/{id}/chat`), WebSocket `/ws` (send/ping; broadcasts `stream_start`/`delta`/`message`/`stream_end`/`threads_changed` to every browser).
- **Cross-process sync:** a watcher polls the SQLite change feed and pushes writes from the TUI (or any process) to browsers; clients dedupe by message id.
- **Security (local-first):** binds 127.0.0.1 by default; `TrustedHostMiddleware` (DNS-rebinding), WebSocket Origin check (cross-site WS hijacking), optional `NEXUS_AUTH_TOKEN` bearer auth for LAN/multi-device use.
- **Frontend** (`src/web/static`, no build step): threads sidebar, live streaming, model select with missing-key banner, search, rename (double-click title), delete, deep links, reconnect with catch-up, light/dark, mobile drawer. Markdown renderer escapes all HTML first.
- **Bugs caught by e2e (Playwright) test:** (1) null deref dropped the user bubble when a stream had started; (2) sending right after "+ New" went to the previous thread. Both fixed with regression coverage.
- **Validated for real:** `python -m src.web` with real fastembed embeddings + curl smoke test; `python -m src.cli` launched in a pty against the same data dir.

## 2026-11-05 — Independent review fixes

An independent review agent audited the codebase; all findings fixed with regression tests (`tests/test_review_regressions.py`):

1. **SQLite lock leak (confirmed):** a failed/cancelled write left sqlite3's implicit transaction open, holding the WAL write lock and blocking the other process. All writes now go through `Database._write()` (commit or always-rollback).
2. **LanceDB cross-process staleness + duplicates (confirmed):** connect with `read_consistency_interval=0`; `add` is an upsert (`merge_insert` on `message_id`); search dedupes.
3. **TUI crash on Ctrl+Q mid-stream (confirmed):** UI refresh no longer runs in the cancelled worker's `finally`. Mutation-tested: the regression test fails without the fix.
4. **Interleaved concurrent turns on one thread:** `ChatService` allows one turn per thread (`ThreadBusyError`, atomic check-and-claim). Web: SSE → 409; WS → error to the sender only; a rejected turn broadcasts nothing.
5. **WS reconnect unlocked Send mid-stream:** server sends `{"type":"active","thread_ids":[...]}` on connect; client keeps threads busy across disconnects and reconciles on reconnect.
- Lower priority: provider HTTP stream is closed promptly on cancel (`aclosing` + `aclose`), broadcasts are concurrent with a per-socket timeout, stale `loadThreads` responses are ignored, partial-save tolerates a thread deleted mid-stream.
- **Known limitation:** the per-thread lock is per process; simultaneous sends to the *same* thread from TUI and web at the same instant are not serialized across processes.
- Tests: 78 passed, 4 skipped (live provider tests — no API keys in this environment).

## 2026-11-05 — First live run with real API keys

- **Gemini:** `gemini-2.5-flash` was retired for new users (404), so the default is now `gemini/gemini-3.8-flash`, the model Google recommends. During testing 3.8-flash often returned 503 "high demand", so the full live run used `gemini-3.5-flash`. Web server → SSE → DB → assistant reply worked, and a *new* thread correctly recalled a fact from another thread via RAG.
- **Claude:** the key authenticates, but the account has no API credit (400 "credit balance is too low"). This needs action on the account side.
- **Hardening from the live run:**
  - Provider requests now have a bounded `timeout` (`NEXUS_REQUEST_TIMEOUT`, default 120 s) and `num_retries` (`NEXUS_MAX_RETRIES`, default 2). An overloaded provider previously hung a turn for minutes.
  - LiteLLM exceptions (before or mid-stream) become a one-line `ProviderError`, e.g. "Gemini is temporarily unavailable: …", "Claude request failed: Your credit balance is too low…". TUI and web show it without a class name or JSON dump and log it as a warning, without a traceback.
  - `pytest` now excludes live tests by default (they cost money and depend on provider uptime); run them with `pytest -m integration`.
- Tests: 90 passed (+12 router error tests). Ruff and mypy clean.

## 2026-11-06 — Sprint 5: shared memory across all AI tools

**Direction change (user):** NexusAI is meant to be one memory underneath every AI tool the user already uses, not a gateway where you pick a model. The chat gateway is kept as a side feature.

- **Storage:** threads carry `source`, `project` and `external_id`; messages carry `external_id`. Old databases migrate in place. `import_conversation` is idempotent through unique indexes, so re-scanning a grown transcript adds only the tail.
- **Importers** (`src/ingest`):
  - Claude Code: verified against the real `~/.claude/projects` (44 sessions, ~6k messages).
  - Codex, Gemini CLI, Cursor: built from their current source/format docs. These tools are not installed here, so they are covered by fixture tests only.
  - Web exports: ChatGPT (the visible branch only), claude.ai, Gemini Takeout (grouped into sessions).
  - Plumbing (tool calls and results, thinking, injected context, task notifications, sidechains) is filtered out.
- **MCP server** (`nexus mcp` / `python -m src.memory_mcp`, MCP SDK 2.3): tested end to end over real stdio from a foreign working directory. `.env` falls back to the project's copy when launched elsewhere.
- **`nexus connect`:** merges into Claude Desktop/Cursor/Gemini JSON configs and Codex TOML, with `.bak` backups and a refusal to touch invalid files. Claude Code is registered via `claude mcp add --scope user`.
- **Performance:** the first real sync took 11 minutes because embedding full-length messages runs ~10/s on this CPU. Fixes:
  - text is imported first (searchable immediately), and embedding runs separately in batches with progress;
  - only the first 1,000 chars are embedded;
  - messages under 20 chars are skipped.
  - A cross-process `flock` keeps several MCP servers (one per agent window) from syncing at once.
- **Search:** keyword search drops filler words. Previously "why did we pick X" matched every "why"/"we".
- **Flaky TUI test fixed (pre-existing, ~1/12):** the poller and a finished reply could rebuild the sidebar concurrently. Rebuilds are now serialized by a lock.
- Tests: 121 passed (3 runs). Ruff and mypy clean.

## 2026-11-11 — Memory across computers

**Goal (user):** any new computer, account or Claude Code instance automatically has the same memory. The user chose a synced folder (iCloud Drive by default) over a hosted relay for now.

- **`src/core/devices.py`:** every device writes only its own subfolder of immutable segments (`000001.nxs`, …), each one a gzipped JSONL of conversations, AES-256-GCM encrypted with the device id as associated data.
  - Other devices import the segments in order through the same idempotent upsert as local history, so a missing segment pauses that device's import rather than being skipped.
  - Messages record their `origin` device, so received memory is never echoed back.
  - Native threads get a stable cross-device `external_id`, so a chat continued on another computer merges into the same thread.
- **Pairing:** the key exists only in the pairing code and in `~/.nexus-ai/sync.json` (mode 600). `meta.json` holds an HMAC check, so a wrong code is rejected. The tests check that the key never appears in the folder.
- **Integration:** runs as part of every background sync (MCP server, web server, TUI) and `nexus sync`. iCloud placeholders are downloaded via `brctl`.
- **Bug found by tests:** a corrupted later segment hid the messages already imported from earlier segments in the report. Progress is now reported per segment, alongside the error.
- **Verified:**
  - Unit tests cover two- and three-device flows, merges, echo-freedom, gaps, tampering and an unreachable folder.
  - An end-to-end CLI run with two data dirs: share, then join, then search on the second computer.
  - Tests: 126 passed (3 runs).
- **Not yet:** deletions don't propagate across devices, and there is no hosted relay (the segment format is designed so one can be added without changes).

## 2026-11-11 — Renamed to Anamnesis; new landing page
- NexusAI is now **Anamnesis** (Plato: learning is recollection). CLI `anam` (`anam-web`, `anam-mcp`), package `anamnesis`, MCP server `anamnesis`, data in `~/.anamnesis`.
- Backward compatible: `~/.nexus-ai` (and `nexus.db`) is moved on first run; `NEXUS_*` env vars still work as fallbacks; native chats stored with source `nexus` are relabelled `anamnesis`.
- `site/index.html` rebuilt after a REA capture of exe.dev: left rail, paper sheets, serif + typewriter type, live terminal demos with replay/tabs, Greek-key bands and a terracotta/black-figure palette.

## 2026-11-12 — Single purpose: chat gateway removed
**Direction (user):** "we dont want the chat gateway at all. we need this tool to be a single purpose driven." Anamnesis is only the shared memory; it never calls a model.

- **Removed:** `src/providers` (LiteLLM router), `src/core/chat.py` (chat turns, streaming, prompt assembly), `src/core/context.py`, the `litellm` dependency, provider API keys and model settings, the providers table usage.
- **`MemoryService`** (`src/core/memory.py`) replaces `ChatService` as the one entry point: import, remember, search, browse, rename/delete, change feed.
- **TUI:** a memory browser. Typing searches all memory; `/history`, `/open`, `/rename`, `/delete`, `/sync`. No composer, model picker, `/new` or `/model`.
- **Web:** browse, search, source filter, rename/delete, live updates over `/ws`. Removed `/api/models`, `POST /api/threads`, the SSE chat endpoint and WebSocket `send`.
- **Config:** `ANAMNESIS_RAG*` became `ANAMNESIS_SEMANTIC_SEARCH` / `ANAMNESIS_SEMANTIC_MIN_SCORE` (old names still read). Old `.env` files with API keys still load; the keys are ignored.
- **Existing data:** chats made with the old built-in chat stay in memory (source `anamnesis`, shown as "Anamnesis chat (legacy)") and still sync across devices. The unused `threads.model` / `system_prompt` columns and `providers` table stay in old databases.
- **Verified:** 83 tests pass (3 runs), including the Playwright browser e2e and MCP over stdio. Ruff and mypy clean. `anam status` and `anam search` work against the real `~/.anamnesis` database.

## 2026-11-12 — Always-on node (self-hosted) + web-chat connectors
**Goal (user):** claude.ai / ChatGPT can use the memory, without a Mac that must stay awake. For other people too: open source, self-hosted (no Anamnesis cloud). Chosen: Docker + Fly.io, the node replaces folder sync as the recommended setup, password sign-in.

- **Sync stores (`src/core/devices.py`):** the same encrypted segments now live in a `FolderStore` (iCloud, Dropbox…) or a `NodeStore` (HTTPS). Sync progress is keyed per store (node URL + key), so switching from a folder to a node, or re-linking after a wipe, re-uploads correctly. **Scope** per computer: everything / everything except project folders / notes only. Changing it re-exports (idempotent).
- **Node (`src/node/app.py`, `anam node serve`):** one Starlette app. `/sync/*` hub API (append-only, segments must decrypt, device ids validated), `/mcp` remote MCP, `/consent` sign-in page, `/admin/*` status/activity/revoke/wipe. The node is itself a sync device: it imports every computer's uploads and publishes notes that web apps save. Indexing for semantic search runs in its own task, so a large first upload never delays new syncs.
- **OAuth (`src/node/auth.py`):** the node is its own authorization server (MCP SDK provider): dynamic client registration, PKCE, consent page with the node password and a "may save notes" checkbox (scopes `memory:read` / `memory:write`), rotating refresh tokens, tokens stored hashed, rate-limited password attempts, every tool call logged.
- **CLI:** `anam node deploy fly | link | scope | status | activity | revoke | wipe | serve`, `anam connect claude-web | chatgpt-web`.
- **Deploy:** `Dockerfile` (non-root, healthcheck), `docker-compose.yml` with Caddy for automatic HTTPS, `fly.toml`. Fly.io has no general "deploy button" (only its dashboard "Launch from GitHub" flow), so `anam node deploy fly` does it in one command.
- **Bugs found by tests:** after a wipe, re-linking reused old sync progress, so nothing was re-uploaded (fixed: progress keyed on URL + key). The read-only refusal reached the model as a generic error (fixed: `ToolError`).
- **Verified:**
  - 11 node tests over real HTTP: linking, two computers syncing through the node, scope, rejected/forged requests, rate limiting, the full OAuth flow as claude.ai does it, MCP over HTTP, read-only enforcement, activity, revoke, refresh rotation, wipe + re-link, and the CLI.
  - Built the Docker image (1.09 GB) and ran it: link + sync of a 6.5k-message history, and a note arriving in ~2 s during indexing.
  - Under `--cpus=1 --memory=1g` (a Fly machine) the first-upload indexing peaked at ~760 MB without being killed, and the node answered in under 1 s.
  - Full suite: 94 passed (3 runs). Ruff and mypy clean.
- **Not verified:** a real Fly.io deploy (flyctl isn't installed here), and real claude.ai / ChatGPT connectors (they need a public HTTPS node). The ChatGPT setup steps are written from memory of its UI and may need adjusting.


## 2026-11-12 — Sprint 8: Launch: Install & Setup

- **Package rename:** `src/*` moved to `src/anamnesis/*` and every import changed from `src.` to `anamnesis.`. A top-level `src` package clashed with any other tool that ships one. The MCP server command is now `python -m anamnesis.memory_mcp`. Two paths that counted parent directories (`PROJECT_ROOT`, the repo `.env`) were adjusted for the extra level.
- **`connect.py`:** each target has `current()`: connected *and* launching this install. `connect()` updates outdated entries in place (Codex: strips the old block, one `.bak` of the untouched file). `anam connect` lists them as "outdated".
- **`anam setup` (`cli/setup_cmd.py`):** tools found, then import (reuses `anam sync`), then one Y/n prompt to connect. With no terminal and no `--yes`, it never edits configs and prints `anam connect all` instead. Also added `anam disconnect all` and `anam --version`. Hugging Face download noise is silenced.
- **`site/install.sh`:** installs uv if missing, then `uv tool install --force --reinstall --refresh --python 3.12` from git, or from the source archive when git is absent. Then it runs `anam setup </dev/tty`. Tested in a clean `debian:bookworm-slim` with no Python: uv, Python, Anamnesis and setup all worked, and `anam` works in a new login shell.
- **Node image:** `.github/workflows/docker.yml` pushes `ghcr.io/devhaitham481/anamnesis` (latest, sha, semver tags; amd64 + arm64). `docker-compose.yml` uses it. `anam node deploy fly` deploys it by default (`--build` deploys a checkout). Built and smoke-tested locally (`/healthz` ok).
- **Tests:** +4 setup tests (fake home: no tools, connect + re-run, asks first and never edits without a terminal, disconnect all), stale-entry repair, and deploy-fly with a fake flyctl that records calls and the generated fly.toml.
- **Package name:** the distribution is now `anamnesis-cli`; `anamnesis` and `anamnesis-memory` are taken on PyPI. The command (`anam`) and the import package (`anamnesis`) are unchanged. `install.sh` removes a tool installed under the old name. `.github/workflows/release.yml` publishes to PyPI on a `v*` tag through trusted publishing; it needs a one-time pending publisher on pypi.org.

## 2026-11-13 — Terminal UI redesign

- **Patterns borrowed from Elia, Posting, Harlequin and lazygit:** titled rounded panels (the focused one lights up), the search box on top, two-line list rows, and color per category.
- **Look:**
  - An `anamnesis` theme in the website's palette: warm charcoal with a rust accent.
  - A slim top bar (wordmark + stats) replaces Textual's Header.
  - Conversation rows show a dot in the tool's color and the title, then "tool · project · 2h ago" dimmed.
  - The conversation panel shows the title in its border, and tool and project below.
- **Messages:** a colored bar per speaker (you in sand, each tool in its own color), the name in bold and a dimmed time.
- **Search:** one card per conversation (its best message), with a snippet centered on the match, the query words highlighted and Markdown markers removed. Results scroll into view.
- **Screenshots:** `scripts/screenshot.py` now renders `docs/screenshot.svg` and `docs/search.svg` from 11 sample conversations dated relative to today.

## 2026-11-13 — Terminal UI speed

Measured on a copy of a real memory (63 conversations, largest 1,833 messages):

| Action | Before | After |
|---|---|---|
| Open the largest conversation | 8.4 s | 0.26 s |
| Tab between panels | ~1.8 s | ~0.08 s CPU |
| Startup | 3.8 s | 0.26 s |

- **Message bodies:** rendered by Rich in a single Static each, header included. Textual's `Markdown` widget built a widget per block, so 200 messages made about 2,000 widgets. A Rich theme keeps the palette for code, headings and links.
- **Paging:** a conversation opens with its latest 40 messages. Earlier pages load when you scroll to the top, and the message you were reading stays in place.
- **Panel focus:** highlighted with inline border styles, not CSS `:focus-within`. That pseudo-class made Textual restyle the panel's whole subtree on every focus change.
- **Sidebar rows:** each renders itself, with no child widgets. A background change that leaves the order alone updates rows in place instead of rebuilding the list; the cursor no longer jumps.
- **Tests:** +2 (paging in order with nothing doubled; in-place updates keep the cursor).

## 2026-11-15 — The archive

Why: the research showed "memory for agents" is crowded (claude-mem, agentmemory, cass, UltraContext), and on the author's own machine agents called the memory twice in 38 sessions. A permanent, verbatim archive across coding agents and web chats is the gap nobody fills, and Claude Code's 30-day transcript deletion makes the loss concrete.

- **`anam status`:** the archive first: totals since the earliest message, per tool with "+N this week", "Kept N Claude Code sessions that Claude Code has since deleted" (imported files whose originals are gone), the week's agent lookups, and the web exports not imported yet. Empty leftover threads aren't counted.
- **Keeping Claude Code's own copies:** `anamnesis/retention.py` reads `cleanupPeriodDays` (default 30; honors `CLAUDE_CONFIG_DIR`). `anam setup` asks to set it to 36,500 days; `anam keep` does it any time. Merged, backed up, and an invalid settings file is left alone.
- **Lookups:** the local MCP server records each tool call in a `lookups` table (the node keeps its own activity log).
- **MCP instructions:** search before answering when a named project, ticket, system or earlier decision comes up; follow hits with `get_conversation`.
- **Copy:** README and website lead with "Never lose an AI conversation again."
- **Tests:** +6 (retention defaults and merge, a broken settings file, kept-after-deletion, archive summary, status and keep commands, the setup step) and lookups counted over real stdio.

## 2026-11-15 — A Lip Gloss-style look

- **`anamnesis/cli/look.py`:** one look for the CLI and the TUI, after Charm's Lip Gloss: solid "pill" labels, rounded padded cards, thin bars, quiet secondary text, in the rust/charcoal palette. The palette and text helpers moved here from `widgets.py`, so plain commands don't import Textual.
- **`anam status`:** an ARCHIVE card (totals, a bar per tool sorted by size, "+N this week", what was kept, Claude Code's deletion), then AGENTS, TOOLS (colored by state), WEB CHATS and SYNC sections.
- **`anam setup`:** numbered pill steps, colored ✓/✗ rows, ends with the same archive card.
- **TUI:** a pill wordmark; search results carry the tool as a colored label.
- **README:** the top image is now `docs/status.svg`, drawn by the status code itself (`scripts/status_screenshot.py`, sample data). The TUI moved to a "Browse it yourself" section. The landing page terminal uses the same pills.

## 2026-11-15 — `anam status` in under a second

`anam status` took 7.7 s: checking Claude Code ran `claude mcp get` twice, about 2.9 s each (the Bun CLI starts and health-checks the server). The entry is now read straight from `~/.claude.json` (`CLAUDE_CONFIG_DIR` honored), with the CLI kept as a fallback when that file can't be read. Now 0.76 s; `anam setup` and `anam connect` get faster too.

## 2026-11-15 — Speed pass, and vim keys in the TUI

Measured on a real memory (60 conversations, 7,000 messages), warm:

| | Before | After |
|---|---|---|
| `anam search` | 1.9 s (5.2 s cold) | 0.16–0.28 s |
| `anam status` | 7.7 s | 0.25 s |
| `anam devices` / `connect` | 0.54 / 0.22 s | 0.19 / 0.13 s |
| MCP server ready | 0.91 s | 0.55 s |
| MCP first search | 0.30 s | 0.11 s (then ~0.03 s) |
| TUI ready, conversation shown | | 0.24 s after import (0.39 s, mostly Textual) |

- **No LanceDB, pyarrow or fastembed.** Their imports alone cost ~1.3 s per command. Vectors now live in `vectors/embeddings.db` (SQLite) and are searched by brute-force cosine in numpy, with an in-memory matrix reloaded only when the table changes. The embedder runs the same ONNX model directly with onnxruntime + tokenizers (identical vectors: max difference 0.0 against fastembed) and embeds texts of similar length together. The old LanceDB index is removed and messages are re-embedded once in the background (about 4.5 min for 6,800 messages).
- **Long-running processes start at once:** the MCP server and the TUI load the model in the background (warmed up); anything needing it waits.
- **Light imports:** `anam search` no longer imports the MCP SDK (formatting moved to `core/formatting.py`); `core/devices.py` loads cryptography and MemoryService only when syncing; Claude Code's MCP entry is read from `~/.claude.json`.
- **`anam search`:** one result per conversation, styled like the TUI.
- **TUI vim keys:** `j`/`k`, `g`/`G`, `Ctrl+D`/`Ctrl+U` in the list and the conversation; `l` opens, `h` goes back; `/` jumps to the search box, where typing fuzzy-filters the list (fzf-style, on title, project and tool) and Enter searches every message; `Esc` clears, then returns to the list.
- **Tests:** +3 (vim keys, fuzzy filter, fuzzy ranking); 114 pass.

## 2026-11-17 — No tracebacks

- `anam` catches Ctrl+C ("Cancelled.", exit 130), broken pipes (`anam search … | head`) and unexpected errors: one line naming the error, where the full traceback was logged (`~/.anamnesis/anamnesis.log`) and where to report it. `ANAMNESIS_DEBUG=1` shows the traceback instead.
- Setup prompts load `readline`, so arrow keys edit the answer instead of printing `^[[D`.

## 2026-11-17 — On PyPI

- `anamnesis-cli` 0.1.0 is on PyPI (https://pypi.org/project/anamnesis-cli/), published by `release.yml` with trusted publishing when the `v0.1.0` tag was pushed. `uvx --from anamnesis-cli anam`, `uv tool install anamnesis-cli` and `pipx install anamnesis-cli` work.
- `install.sh` installs the latest PyPI release instead of `main` (`ANAMNESIS_SOURCE=git+https://github.com/devHaitham481/anamnesis` still gets main). README and website show the PyPI commands; README has a PyPI badge.
- Releasing from now on: bump `version` in pyproject.toml, commit, then `git tag vX.Y.Z && git push origin vX.Y.Z`.

## 2026-11-17 — Importers checked against current formats

Checked against open-source parsers and docs updated in 2025–26 (no Cursor install or exports on this machine yet; real exports pending).

- **Cursor:** long conversations keep their ordering in `composerConvHeaders:<id>:<n>` chunks and imported empty; they now import. Answers that also carry reasoning (`thinking`) were dropped; now only bubbles without visible text are skipped. Project falls back to `trackedGitRepos[0].repoPath`. Subagents are recognised by `subagentInfo.parentComposerId`. Keys are read by index range instead of `LIKE` (databases reach many GB).
- **ChatGPT:** voice turns (`audio_transcription`) kept, web-search citation markers stripped, images shown as `[image]`, and without `current_node` the newest leaf's branch is used instead of all branches mixed.
- **claude.ai:** the `text` fallback ("This block is not supported on your current device yet.") is only used when `content` is empty; pasted attachments are kept (up to 20,000 characters); a large export's download manifest gets a clear message.
- **Gemini Takeout:** records are grouped by their chat link (`gemini.google.com/app/<id>`), with the 30-minute rule only for records without one; "Used Gemini Apps", "Created …" etc. are no longer imported as prompts; more localized prompt prefixes; localized folder and file names work.
- Not yet imported: the Cursor agent CLI (`~/.cursor/chats/*/store.db`) and Cursor's `agent-transcripts` copies.
- **Gemini CLI (0.68):** user messages use `displayContent` (what you typed) instead of the prompt with `@file` contents inlined; `GEMINI_CLI_HOME` is honored; a legacy `.json` session migrated to `.jsonl` isn't read twice; `$rewindTo` an unknown id clears, and `orderIds` puts listed ids last, as upstream does.
- **Codex (0.170):** more injected context is filtered (`<user_shell_command>`, `<skill>`, `<subagent_notification>`, `<goal_context>`, …); `thread_rolled_back` drops the undone turns; a reverted thread's file (`…_<rollout>.jsonl`) gets its own message ids so new messages aren't lost; internal sessions (review, guardian, memory consolidation) and `phase: commentary` narration are skipped.
- Current-format fixtures from upstream sources in `tests/fixtures/{gemini_cli,codex}`.

## README: shorter first read

- One badge row plus the tool row; the name note is a two-line quote; install is one paragraph with the rest folded; one command block; the node is three commands; the duplicate TUI screenshot, keys text and commands list are gone; a Contributing section asks for importers (Antigravity, Cursor agent CLI). 248 to 179 lines.

## Sharper look: pixel wordmark

- `look.wordmark()` draws `> ANAMNESIS█` in 5x7 pixel letters with half blocks and a peach-to-rust gradient (62 columns, 4 rows).
- `anam status` opens with a titled frame: wordmark, divider, ARCHIVE (per tool) and MEMORY (conversations, messages, since, kept, agent lookups) columns, connected tools in the frame, then a hint bar. Section headings are uppercase labels instead of pills.
- The TUI header shows the wordmark and the numbers on terminals of 100x34 and larger, one line otherwise.

## 2026-12-07 — Release testing

- **Real data:** ran the current code against this Mac's real Claude Code history into a throwaway archive (deleted afterwards): 9,557 messages, first sync 3.7 min (embedding), incremental 0.6 s, CLI searches ~0.3 s, MCP calls 10–270 ms.
- **Search relevance:** nonsense queries returned results. Two causes: keyword search OR-ed the words (any message with "nothing" matched), and the semantic minimum (0.6) sat below unrelated queries' scores (0.57–0.69; real topics 0.70–0.83). Keyword search now returns messages with every word first and marks the rest `match="partial"` (shown as "partial match" to agents, "some of the words" in the CLI/TUI); the semantic minimum is 0.7.
- **MCP:** `get_conversation` with an unknown id now says where ids come from instead of a bare error.
- **CLI:** `anam-web` took no arguments (`--help` started the server); progress printed hundreds of `\r` updates into logs; `anam connect gemini` was "Unknown tool" (aliases now); `anam devices` showed same-named computers identically (short id added).
- **Clean installs (Linux container):** wheel install, setup, imports from Claude Code/Codex/Gemini CLI/ChatGPT export, connect/disconnect preserving other config, MCP over stdio, share/join both directions with ciphertext-only folder, web UI host check and CORS, semantic model download, upgrade from PyPI 0.1.1 data: all pass.
- **Node (Docker image):** link, upload, OAuth sign-in (PKCE + consent), MCP over HTTP search and remember, notes syncing back, read-only scope, bad token, activity, revoke, rate limiting: all pass.
- **Tests:** 124 → 134 (partial-match ranking, unknown-id error, tool aliases, `anam-web` arguments, quiet progress).

## 2026-12-26 — Setup doesn't wait for embedding

- `anam setup` imports text only (`anam sync --no-embed`, which doesn't load or download the model), so keyword search works when the step ends: 4.7 s for 7,876 real messages, down from ~4 min.
- It then starts a detached `anam sync` (own session, output in `embed.log`) that embeds everything; it holds the sync lock, so MCP servers started meanwhile don't embed the same messages too.
- `anam status` shows `semantic: preparing N%` or `ready`, read from the vector table without loading the model.
- Checked on a throwaway archive of this Mac's history: 19% after 45 s, `ready` when the background sync ended.
- Tests 134 → 137.

## 2026-12-26 — Web UI access key

- Other user accounts on the same computer could reach the web UI on 127.0.0.1 (the host check and missing CORS only keep websites out). Every `/api/` and `/ws` request now needs a key.
- The key is `ANAMNESIS_AUTH_TOKEN` if set, otherwise a random one created on first start in `web-token` in the data folder (0600, created with O_EXCL, permissions repaired if loosened). It stays the same across restarts, so bookmarks and the key the page remembers keep working; a per-run key would have broken both.
- `anam-web` prints `Open http://127.0.0.1:8000/?token=…`. The key is read when the server starts, so importing `anamnesis.web.main` writes nothing.
- The page, on a 401: forgets the stored key, shows "Locked" and says to open the printed link, and stops reconnecting.
- Checked live: no key 401, key 200, file `-rw-------`. Tests 137 → 141 (default lock, file repair, link, locked page in Chromium).

## 2026-12-27 — 0.1.3 released; tokenizers 1.0 broke semantic search on fresh installs

- 0.1.3 is on PyPI (release and Docker image workflows passed). CI failed in mypy: `tokenizers` 1.0.1 has no `enable_truncation` / `enable_padding` / `encode_batch`.
- Not only typing: a fresh install of 0.1.3 (and 0.1.2) gets tokenizers 1.0.1, loading the embedder raises, the error is caught, and semantic search is silently off (keyword search still works). Installs that already have tokenizers 0.x are unaffected.
- 0.1.4 pins `tokenizers>=0.15,<1`. Checked from a fresh venv with the built wheel: tokenizers 0.23.3, embeddings work (related 0.87, unrelated 0.48).
