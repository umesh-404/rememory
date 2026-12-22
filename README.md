# rememory

[![CI](https://github.com/umesh-404/rememory/actions/workflows/ci.yml/badge.svg)](https://github.com/umesh-404/rememory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)

**Local, private, zero-cloud development memory for AI coding assistants.**

rememory gives your AI assistant long-term memory across sessions and
projects: it indexes your source code and documentation, stores the knowledge
the assistant produces while working (architecture decisions, bug root causes,
session handoffs), and serves all of it back through fast, precise search.

It speaks standard **MCP over stdio**, so it works with **any MCP-capable
client** — Claude Code, Claude Desktop, Cursor, Windsurf, VS Code, or anything
else. Everything runs on your machine: no cloud, no API keys, no telemetry,
nothing leaves your computer.

```
your MCP client ── stdio ── rememory ──┬── Qdrant  (vector DB, Docker, 127.0.0.1 only)
(Claude Code, Cursor, ...)             └── Ollama  (embedding + reranker models, local)

your repos ── indexer ── tree-sitter symbol chunks ── hybrid search ── reranked results
```

---

## Why

AI coding assistants forget everything between sessions. Every new session
re-reads the same files, re-derives the same architecture, and occasionally
re-makes a decision you already rejected months ago. rememory fixes that:

- **"Have we decided this before?"** → one search across every project.
- **"Continue where we left off yesterday"** → the assistant saves a handoff
  at the end of a session and resumes from it at the start of the next,
  reading only the files that matter instead of the whole repo.
- **"How does X work in this codebase?"** → answered with `file:line`
  citations from an index that stays current automatically.

---

## What your assistant gets

**25 tools + 1 prompt**, all annotated per the MCP spec (read-only tools
declare `readOnlyHint`; the single destructive tool declares
`destructiveHint`). Works with any MCP client — Claude Code / Desktop,
Codex, Cursor, VS Code Copilot, Windsurf, Gemini CLI, Kiro, JetBrains, Zed.

**Search and context**

| Tool | What it does |
|---|---|
| `search_code` | Hybrid (semantic + exact-identifier) search over source code, cross-encoder reranked, `file:line` citations. **Self-refreshing:** every returned file is re-checked against disk; if any changed since indexing, the project re-syncs and the search re-runs before answering |
| `search_docs` | Same, over documentation — results carry the heading trail (`Guide > Setup > Docker`) |
| `get_symbol` | Exactly one function/class: its **live** body with line numbers, who calls it (attributed to the enclosing function), what it raises and calls — instead of reading a 600-line file |
| `get_briefing` | Session-start context within a **character budget** (default 5k, was unbounded): latest handoff + open tasks + files to read first, decisions added/retired since that handoff, staleness warnings, active file claims, migration head + next decision number, the 10 newest decisions |
| `repo_facts` | Facts agents guess wrong, read live: migration heads (Alembic, Django, Prisma, Rails, Drizzle, Laravel, EF Core, Flyway, …), CI gates (GitHub/GitLab/CircleCI/Azure/Bitbucket, pre-commit, Makefile, package.json, just, Taskfile, tox/nox, poe/hatch/pdm), toolchain + exact test/lint/typecheck commands, ID sequences (ADRs, `D-123` logs), configured constants and cross-file checks |
| `tests_for` | Which tests cover this file / these lines — from per-test coverage data when available, else a labelled import/name heuristic (plus `vitest related` / `jest --findRelatedTests` for JS) — run 80 tests instead of the suite |
| `find_project` / `register_project` | Directory → knowledge base / create or repair one from a prompt |
| `sync_index` / `memory_system_status` | Manual re-index (rarely needed now) / inventory + last-indexed times |

**Memory that knows when it is out of date**

| Tool | What it does |
|---|---|
| `search_memory` | Past-session knowledge, cross-project, recency-aware. Every result carries `age_days`, its evidence class, and **SUSPECT** / **EXPIRED** labels when a file it depends on changed or its recheck date passed. "How do I…" queries put matching recipes first; error queries put matching fixes first |
| `store_memory` | Save a decision / bug / fix / recipe / vendor fact. Optional `depends_on` (files or `file::Symbol`, content-hashed — a change flags the memory suspect on the next sync), `evidence` (tested / read-at-source / reported / inferred), `recheck_after`, `supersedes`. Writing "supersedes D-123" retires the memory titled D-123 automatically. Returns `related` memories on the same topic so stale ones get fixed in the same step |
| `update_memory` / `retire_memory` / `confirm_memory` | Rewrite (old version kept) / mark no-longer-true without a rewrite / record "checked, still true". Ids can be the 8-character short form briefings show. Title/tag-only edits and `fix_paths` (repoint a renamed file) keep the id |
| `review_memories` | Probably-stale memories with reasons: a newer memory that says it replaces this one (or restates it), a title still marked SUPERSEDED, changed or deleted dependencies, missing files it names, expired recheck dates. Sharing a topic alone is not a flag |
| `lookup_error` | Paste an error → known fixes (`memory_type='fix'` with an `error_signature`; numbers/paths normalised) before investigating |
| `get_memory` / `list_memories` / `delete_memory` / `save_session` | Full text by id / browse / remove one by id / where-we-left-off handoff |

**Parallel agents**

| Tool | What it does |
|---|---|
| `claim_files` / `release_files` / `list_claims` | Agents claim files or folders before editing; others see the conflict instead of clobbering work. Atomic across processes, auto-expiring |
| `reserve_id` | Atomically take the next decision/ADR number so two agents never pick the same one |
| `/kickoff` (prompt) | In Claude Code: `/mcp__rememory__kickoff <project>` loads the briefing and resumes work |

### Automation — nothing to remember

`setup` (and Repair) runs `scripts/install_hooks.py`, which installs, idempotently:

* **Git hooks** in every registered project (`post-commit`, `post-merge`,
  `post-checkout`, `post-rewrite`): a background, windowless incremental sync
  of that project. A tracked hooks folder (husky, lefthook) is never touched.
* **Agent hooks** in every installed IDE/CLI that supports them — Claude Code,
  Codex, Cursor, VS Code Copilot, Gemini CLI, Kiro (session start), plus
  Windsurf (edits only): the budgeted briefing is injected when a session
  starts **and after context compaction**, and every file the agent writes
  triggers a re-index. Existing configs are merged, never replaced, with a
  `.rememory-backup`. Clients without hooks (Zed, Junie) follow the MCP
  server instructions instead.

Bursts of events coalesce: twenty saves or a rebase cost one or two syncs.

### Cost-conscious by design

* A sync stats files and hashes only those whose mtime/size changed (a git-index-style stat cache) — a no-change sync of a 5k-file repo takes ~0.4 s instead of ~1.9 s.
* Code/docs vectors are int8-quantized in RAM with full-precision rescoring (measured: identical top hit on 100% of test queries, 99.5% top-10 overlap); the irreplaceable `memory` collection stays exact.
* Search freshness checks compare mtimes first and hash only files that look changed.
* The stale-memory review is cached per project and invalidated on every write.
* Ollama models are released after 15 min (embedder) / 10 min (reranker) idle instead of 30.

## The desktop app

Setup installs a small **tray app + dashboard** so rememory is controllable
without touching a terminal. Find **rememory** in your Start menu (or let it
launch at login).

- **Tray icon** — always-on status at a glance: the dot turns green when
  everything is running, amber when something is down, and the tooltip shows
  your live chunk counts. Right-click for Start, Stop, Sync, Back up, Check
  for updates, Repair, Quit.
- **Dashboard** — four tabs: **Overview** (service cards, index stats, quick
  actions), **Projects** (add a project with a folder picker, sync/re-index/
  remove, per-project chunk counts and last-indexed time), **Memories**
  (browse and search stored knowledge through the real retrieval pipeline;
  expand or delete any entry), **Connect** (copy-paste config for every
  client), **Settings** (launch at login, auto-updates, quick links to your
  folders).
- **Self-updating** — when a new version is pushed, the app shows an update
  banner and the tray menu offers to install it; one click pulls, re-syncs
  dependencies and restarts the app on the new version.

The app is optional: everything works from the CLI and the MCP tools without
it. On Linux/macOS launch it with `uv run --extra app -m app.main`.

## Retrieval quality

The pipeline follows current production-RAG practice, fully locally:
**tree-sitter symbol-aware chunking** (a chunk is a whole function, class, or
doc section — never a severed fragment) → contextual breadcrumb headers →
**hybrid dense + sparse retrieval** fused with RRF → **local cross-encoder
reranking** → per-file diversity. On the built-in golden-set eval, reranking
lifts Recall@1 from 50% to 92% and Recall@3 to 100% — and
`uv run tests/eval_retrieval.py` measures it on *your* machine, not ours.

Secrets are **redacted at ingestion**: known token formats (AWS, GitHub,
OpenAI, Slack, …), private-key blocks and secret-named assignments are
replaced with `[REDACTED]` before anything is embedded or stored, and
credential files (`.env*`, `id_rsa`, `*.pem`, …) are never indexed at all.
See [SECURITY.md](SECURITY.md) for the full model.

---

## Installation

### 1. Prerequisites (one-time, normal installers)

| | Why rememory needs it |
|---|---|
| [Docker](https://docs.docker.com/get-docker/) | Runs Qdrant, the vector database (bound to 127.0.0.1 only) |
| [Ollama](https://ollama.com/download) | Runs the two small local AI models (embedding + reranker) |
| git | To clone this repo |

Make sure Docker and Ollama are **running** before setup.

### 2. Clone and run the master setup

Clone it to a **local, non-synced folder** — `C:\rememory`, `~/rememory`, or
anywhere on a second drive. Do *not* clone into OneDrive, Dropbox, or Google
Drive: the install writes tens of thousands of files into `.venv`, which a sync
client uploads one by one until setup appears to hang, and the vector database
is memory-mapped, so syncing it mid-write corrupts it. Setup refuses to run
from a synced folder and tells you so.

```bash
git clone https://github.com/umesh-404/rememory
cd rememory
```

**Windows:**

```bash
powershell -ExecutionPolicy Bypass -File setup.ps1
```

**macOS / Linux:**

```bash
./setup.sh
```

Setup shows progress for every step (`[1/11] ... [11/11]`) so you always know
what's happening. What it does:

1. **Checks prerequisites** — fails immediately with the fix if Docker or
   Ollama isn't running.
2. **Installs `uv`** (the Python toolchain manager) if missing — it manages a
   private, pinned Python 3.12 for rememory; your system Python is untouched.
3. **Pulls the two models** into Ollama (~1.9 GB, first run only; Ollama
   shows its own download progress).
4. **Starts Qdrant** in Docker, with all data stored inside this repo's
   `data/` folder — loopback-only, unreachable from your network.
5. **Builds the Python environment** from the lockfile (reproducible).
6. **Creates the vector collections** (`code`, `docs`, `memory`).
7. **Creates your project registry** (`config/projects.yaml`) from the
   example.
8. **Indexes rememory itself** (proving the whole pipeline), seeds example
   memories, and registers background automation (Windows: scheduled tasks
   for 30-minute incremental sync and daily backup; Unix: a suggested cron
   line is printed).
9. **Runs the verification test suite.**
10. **Creates one Start-menu shortcut** -- `rememory`, the app itself
    (Start, Stop, Status and Repair all live inside it).

**Ports:** setup probes for a free port instead of assuming one. If 6333 is
already taken (another Qdrant, a corporate agent, an unrelated dev service),
it picks the next free one and records the choice in `config/runtime.json` --
every part of the system reads the port from there, so nothing else needs
changing. You can also force one with the `REMEMORY_QDRANT_PORT` environment
variable.

Setup is **idempotent** -- if anything fails, fix the cause and re-run;
completed steps become fast no-ops.

### 3. The one manual step: connect your client

At the end, setup prints (and saves to `mcp-config.json`) the exact
connection config **with your machine's real paths filled in** — nothing to
hand-edit. Re-print it anytime with:

```bash
uv run scripts/connect.py
```

Pick your client:

- **Claude Code** — one CLI command (printed for you). It starts the server
  with the Python in rememory's own `.venv`. Don't register it through
  `uv run`: started without rememory's own settings, uv can rebuild that
  environment on a different Python and break every running session.
- **Claude Desktop** — paste the JSON into `claude_desktop_config.json`
  (Settings → Developer → Edit Config), then fully quit and reopen the app.
  Note: Claude Code and Claude Desktop keep **separate** MCP registries —
  registering one does not register the other.
- **Cursor** — paste into `~/.cursor/mcp.json` (or a project's
  `.cursor/mcp.json`).
- **Windsurf** — paste into `~/.codeium/windsurf/mcp_config.json`.
- **VS Code (Copilot agent mode)** — add to `.vscode/mcp.json` with
  `"type": "stdio"`.
- **Anything else** — point it at the printed command; stdio transport, no
  env vars, no keys.

Multiple clients can be connected at once — each spawns its own server
process, all share the same local data, and writes are serialized by an
index lock.

### 4. Register your projects — just ask your assistant

The easiest way: open your project in your connected client and say

> **"Create a knowledge base for this project in rememory."**

The assistant calls the `register_project` tool, which validates the folder,
writes the registry entry, and runs the first index — the project is
searchable seconds later, no restart needed. In every later session, the
assistant resolves your working directory to the existing knowledge base
automatically (`find_project`) — you register once, ever; a directory can
never be registered twice under different names. The same one prompt is also the
**repair path**: if a registration ever breaks (folder moved, registry
mangled), asking again re-registers and re-indexes it. Your assistant will
also *offer* to create a knowledge base when it notices the project you're
working on isn't registered yet.

Prefer doing it by hand? The equivalent is:

```yaml
# config/projects.yaml  (yours; gitignored)
projects:
  my-app:
    root: C:\code\my-app        # or /home/you/code/my-app
    description: >-
      One or two sentences about what this project is.
```

```bash
uv run -m indexer.cli index --project my-app
```

From then on the background sync keeps it current (changed files re-indexed
by content hash, deleted files purged, renames handled) — and the assistant
can also call `sync_index` itself, but rarely needs to: git and agent hooks
re-index on every commit and edit, and searches re-sync stale files on their own.

---

## Automatic updates

Every time the server starts (i.e. whenever a client session begins),
rememory quietly checks this repo's GitHub origin. If new commits exist you
see, in the client's server log:

```
rememory: new update available (a1b2c3d)
rememory: updating [############################] 100%
rememory: updated successfully (a1b2c3d)
```

…and the session continues on the fresh version. The details that keep this
safe:

- **Never blocks startup** — offline or unreachable GitHub is a silent skip.
- **Never touches your changes** — the pull is fast-forward-only, and if you
  have modified tracked files the updater stands down and tells you how to
  update manually.
- **Throttled** — at most one check per 15 minutes even if several clients
  launch servers at once.
- **Opt-out** — set the environment variable `REMEMORY_AUTO_UPDATE=0` in
  your MCP client's server config to disable it entirely.

---

## Use-case scenarios

### Scenario 1 — continuing yesterday's work in a fresh session

*Monday evening, wrapping up:*

> **You:** That's it for today.
> **Assistant:** *(calls `save_session`)* Saved a handoff: we migrated the
> auth middleware to the new token format; `refresh_flow.py` passes tests but
> `legacy_shim.py` still fails two cases. Next steps and the 3 relevant files
> are recorded.

*Tuesday morning, brand-new session with zero context:*

> **You:** `/mcp__rememory__kickoff my-app`
> **Assistant:** *(calls `get_briefing`)* Resuming: the auth-middleware
> migration. `legacy_shim.py` has two failing cases around expiry handling —
> I'll read the three files from the handoff and continue from there.

The new session reads **3 files instead of 30**, and starts with every
architecture decision the project has accumulated — not just yesterday's
diff.

### Scenario 2 — the decision you made four months ago, on another project

> **You:** How should tenant data be isolated in this new service?
> **Assistant:** *(calls `search_memory` with no project filter)* On your
> `acme-crm` project you decided to enforce isolation in the database with
> forced row-level security rather than in application code — the recorded
> rationale was that one missed WHERE clause would otherwise leak client
> data. Recommend the same pattern here; want me to apply it?

The decision — *with its why* — outlives the session, the project, and your
own recollection of having made it.

---

## Starting and stopping — no terminal needed

Normally there is nothing to start: Qdrant restarts with Docker, Ollama
starts at login, and the memory server itself is spawned by your client on
demand. Two layers cover the exceptions:

- **Self-healing** — if the database container is stopped when a session
  begins (reboot, Docker restarted without it), the server quietly starts it
  itself: you just see `rememory: starting the local database... ready.` in
  the log. If the container is *gone entirely* — you ran `docker system
  prune`, cleared Docker's volumes and images, reinstalled Docker Desktop —
  it recreates it from `docker/compose.yml`, re-pulling the database image if
  that was deleted too, and creates any missing collections. Your index and
  memories survive all of this: they live in `data/` on your disk as a bind
  mount, not inside a Docker volume, so Docker cleanup cannot reach them.
  Most "it isn't running" cases fix themselves this way.
- **The app** (Start menu -> **rememory**): Start and Stop live in the tray
  menu and the dashboard sidebar, and both are surgically scoped. **Stop**
  stops only the `rememory-qdrant` container and unloads only rememory's own
  two models from memory -- other containers, other Ollama models and Ollama
  itself keep running, because you share them with other work. **Start**
  brings the container back and pre-warms our models so the first search is
  instant.

On macOS/Linux, launch the same app with `uv run --extra app -m app.main`.

**If the app says a service is offline but it looks fine to you**, run the
diagnostic. It changes nothing, and it tells you which specific thing is
wrong — a stopped container, a port the app and the container disagree about,
an environment variable overriding your config, or something other than Qdrant
listening on the port:

```bash
python scripts/diagnose.py
```

It is stdlib-only and imports nothing from the project, so it still works when
the virtualenv is broken — which is exactly when you need it. The same report
is one click away in the app: Overview → Quick actions → **Diagnose**.

### Troubleshooting — symptoms seen on real installs

Setup handles most of these automatically now; this table exists so you can
recognise what happened and know that re-running setup is usually the answer.

| What you see | What it actually is | What to do |
|---|---|---|
| Setup crawls forever at "Building the Python environment", often on `proxy-tools` | The clone is inside OneDrive/Dropbox/Google Drive — the sync client intercepts every one of the thousands of files `uv sync` writes | Move the folder somewhere local (e.g. `C:\rememory`) and re-run. Setup now refuses these paths up front |
| `docker compose` dies with `Bind for 127.0.0.1:63xx failed: port is already allocated` | A container from a previous failed run still holds the port | Just re-run setup — it now removes the stale container first. All data survives; it lives in `data\`, not in the container |
| Qdrant restarts forever; logs say `Failed to load local shard … expected struct StoredDocument` | A torn index — on Windows the bind-mounted storage doesn't get the write ordering Qdrant expects, and an unclean shutdown can corrupt it | Re-run setup: it detects this, deletes only the rebuildable `code`/`docs` collections, and re-indexes. Your `memory` collection is never touched; if *it* is the damaged one, restore with `uv run scripts/import_memory.py` |
| `unable to get image … request returned 500 Internal Server Error for API route and version` | Docker Desktop's CLI is answering but the Linux engine behind it isn't ready (or is wedged) | Setup now waits for the engine and retries the pull. If it still fails: quit Docker Desktop fully and restart it; stubborn cases need `wsl --shutdown`, then start Docker Desktop again |
| `SETUP FAILED … Ollama is installed but not responding` | Ollama isn't running — commonly right after a reboot | Setup now starts Ollama itself and waits. If it still fails, open the Ollama app once by hand |
| Dashboard shows Database "Offline" / Docker flickering while everything looks fine in Docker Desktop | A proxy (corporate, VPN) was swallowing loopback requests, or a probe timed out on a cold WSL2 port-forward | Fixed in the app — it bypasses proxies for 127.0.0.1 and rides out single blips. If you still see it, run **Diagnose**: it names the exact cause, including proxy settings |
| A dark window titled `rememory` or `Select rememory` with nothing in it | Not the dashboard — an old console window from a pre-`ee8eb25` shortcut. Clicking inside it froze the app (Windows QuickEdit) | `git pull`, then re-run setup once so the Start-menu shortcut is recreated to launch via `pythonw.exe` (pulling code alone does not update the shortcut) |
| Nothing works after clearing Docker volumes/images (or `docker system prune`) | The container and image were deleted. Your data was not — it is a bind mount in `data/`, not a Docker volume | Just open the rememory app (or start any client session): it recreates the container, re-pulls the image and rebuilds missing collections by itself. If Qdrant then crash-loops with `Failed to load local shard`, the derived index was torn mid-write — run `uv run --no-project scripts/recover_storage.py --yes`, then `uv run -m indexer.cli sync`. Your `memory` collection is never touched |
| Crash popups from `WavesSvc64.exe` or other `*.exe` you don't recognise | A third-party service on your machine (Waves MaxxAudio ships with Dell/HP audio drivers) — unrelated to rememory or Docker | Update the audio driver, or disable the Waves service in `services.msc`. Nothing in rememory needs changing |

**If anything ever breaks** — weeks later, after an OS update, whatever —
use **Repair** in the app (Overview -> Quick actions, or the tray menu), or
re-run `setup.ps1` / `./setup.sh`. Every setup step is idempotent and
self-verifying, so repair rebuilds exactly what's broken while leaving your
memories, index and settings untouched -- and it takes a safety backup of
your memories first.

## Day-to-day commands

Mostly you need none — sync and backup run on their own. When you want them:

```bash
uv run -m indexer.cli status                      # what's indexed, per project
uv run -m indexer.cli sync                        # incremental sync, all projects
uv run -m indexer.cli search "query" --project X  # search from the terminal
uv run -m indexer.cli explain <path> --project X  # why isn't this file indexed?
uv run -m indexer.cli chunks <path> --project X   # preview how a file is chunked
uv run tests/eval_retrieval.py                    # retrieval-quality scoreboard
uv run scripts/export_memory.py                   # manual backup now
uv run scripts/import_memory.py --dry-run         # preview a restore
uv run scripts/connect.py                         # re-print client config
```

Backups: the `memory` collection (the only irreplaceable data) is exported
daily to plain JSON in `data/backups/` — payload-only, so it can be restored
into any future version *or any future embedding model* (vectors are
recomputed on import).

---

## What it saves you

The point isn't only fewer tokens -- it's that the context Claude *does* load
is nearly all signal. Rough figures from everyday use:

| Scenario | Without rememory | With rememory | Change |
|---|---|---|---|
| Session start (resume work) | 30-60k re-reading files to rebuild context | ~3k briefing + 3 targeted files (~10k) | **~70-80% less** |
| "Where is X implemented?" | 20-50k grepping + reading candidates | ~2k (6 reranked chunks) | **~90% less** |
| "What did we decide about Y?" | 15-40k reading docs, or a wrong guess | ~1.5k | **~90% less** |
| Writing new code in a known area | 25k reading surrounding files | ~8k (search + read 1-2 files) | **~65% less** |
| Small isolated edit | 3k | 3k + ~2.5k tool schemas | **worse by ~2.5k** |

A normal working day lands around **40-60% fewer input tokens**. The honest
caveat is the last row: the tool schemas cost ~2-3k tokens in every session
whether used or not, so on a trivial one-file task rememory is pure overhead.
It pays for itself from roughly the second file read onward -- and the freed
context is worth more than the saved tokens, since a session that used to
spend 60k rebuilding state now spends 10k and keeps the rest for real work.

## Design, security, contributing

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — every design decision with
  the alternatives that were rejected and why.
- [SECURITY.md](SECURITY.md) — threat model, defenses, and honest residual
  risks.
- [CONTRIBUTING.md](CONTRIBUTING.md) — test matrix and the invariants you
  must not break.

One deliberate deviation from MCP naming guidance, documented here for
reviewers: tool names are unprefixed (`search_code`, not
`rememory_search_code`) because every major client already namespaces tools
by server name — prefixing would render as `mcp__rememory__rememory_search_code`.

## Requirements

- Windows 10/11, macOS, or Linux
- Docker, Ollama, ~3 GB disk (models + index), git
- A GPU helps (the two models total ~2.7 GB VRAM) but CPU works

## Uninstall

```bash
docker compose -f docker/compose.yml down
claude mcp remove --scope user rememory       # if you registered Claude Code
# Windows also:
schtasks /Delete /TN RememorySync /F
schtasks /Delete /TN RememoryBackup /F
# and remove the Start-menu shortcut:
#   %AppData%/Microsoft/Windows/Start Menu/Programs/rememory.lnk
# then delete the repo folder (data/ holds your memories -- export first!)
```

## License

MIT — see [LICENSE](LICENSE).
