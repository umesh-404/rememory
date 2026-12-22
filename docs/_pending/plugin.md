## README

### Claude Code plugin

The repo is also a Claude Code plugin marketplace. The plugin replaces the hand-registered MCP
server and the Claude Code hooks, and adds commands. It does **not** replace setup: it runs the
rememory folder on your machine, so clone and set up first, then add that folder:

```bash
claude plugin marketplace add C:\path\to\rememory     # or /path/to/rememory
claude plugin install rememory@rememory
claude mcp remove --scope user rememory               # only if you registered it by hand before
```

Restart your Claude Code sessions. Added from the folder, the plugin is used in place: it finds
rememory by itself and is always the same version as the server, including after automatic updates.

If you add it from GitHub instead (`claude plugin marketplace add umesh-404/rememory`), Claude Code
keeps its own copy, so it has to be told where your rememory folder is:
`/plugin configure rememory@rememory`. If the folder is missing or not set up, you get one sentence
saying so when a session starts.

| Command | Does |
|---|---|
| `/rememory:handoff` | Saves where this work stands for the next session |
| `/rememory:recall <topic>` | What past sessions recorded about a topic, with sources |
| `/rememory:review` | Checks the memories most likely to be stale and corrects them |
| `/rememory:dream` | Proposes merges and corrections; nothing changes until you approve |

It also brings a skill that explains when and how to use memory, and a `rememory:memory-curator`
agent that checks memories against the code but cannot change them.

**Moving from the older setup.** Hooks written by `scripts/install_hooks.py` stay in
`~/.claude/settings.json`. Nothing fires twice: the plugin skips every hook the installer already
registered. Re-run `uv run scripts/install_hooks.py` once with the plugin enabled to clean them out.
A server registered with `claude mcp add` is different: both run, and every tool is listed twice.
A message at session start tells you when that is the case.

**Claude Desktop app users.** Code sessions inside the desktop app also receive the server from
`claude_desktop_config.json`, which regular desktop chats still need, so rememory would be listed
twice there. Switch the plugin's copy off in `/mcp` (a per-project setting); its hooks, commands and agent work with either
server. On Windows the hooks need Git for Windows (its Git Bash), and other clients (Codex, Cursor,
...) keep using `scripts/connect.py` and `scripts/install_hooks.py`.

Uninstall: `claude plugin uninstall rememory@rememory`. Memories are not touched.

## ARCHITECTURE

### The Claude Code plugin (`plugin/`, `.claude-plugin/marketplace.json`)

A thin shell around an existing checkout. It carries no Python dependency and no copy of the server,
because the server needs the checkout's `.venv`, `config/`, `data/` and Compose file.

**Finding the checkout.** `plugin/scripts/rememory` (POSIX sh) and `rememory.cmd` resolve, in order:
the `rememory_home` plugin option, then the folder above the plugin. The second case covers a
marketplace added from a local path, which Claude Code loads in place (`${CLAUDE_PLUGIN_ROOT}` is
`<checkout>/plugin`). A marketplace added from GitHub is copied to a cache, where only the option can
point back.

**One declaration, two platforms.** `.mcp.json` names `scripts/rememory`. Unix executes it; on
Windows, Claude Code resolves the name through PATHEXT to `rememory.cmd`. No Python has to be on
PATH, and `uv` is never in the launch path (see `memory_mcp/clients.py` for what that did). The
launcher starts the server from the checkout folder, so a `json.py` in the user's project cannot
shadow a module.

**Hooks.** `hooks/hooks.json` *sources* the sh launcher (`set -- hook <mode>; . ".../rememory"`)
because executing it would start one more shell per event on Windows. The launcher picks the base
interpreter's `pythonw.exe` from `pyvenv.cfg`, as `memory_mcp/hooks.py` does, and runs
`plugin/scripts/hook.py`, which runs `scripts/agent_hook.py <mode> --client claude` in-process.

**No double firing.** `hook.py` yields, per mode, when `settings.json` already contains
`agent_hook.py <mode> --client claude`; so a half-migrated machine gets each event once. At session
start it also reports a `rememory` server in `.claude.json`: Claude Code only merges duplicate
servers whose command is identical, which these are not.

**Limits.** Claude Code gives `SessionEnd` hooks 1.5 s in total, and a plugin's own `timeout` cannot
raise it. A `release` that is cut off leaves the claims to expire by their TTL. Tools are called
`mcp__plugin_rememory_rememory__*` when the plugin provides the server, so permission rules written
for `mcp__rememory__*` do not apply to them; the skills and the agent list both names.

`plugin.json` carries the version from `pyproject.toml`; `tests/test_plugin.py` fails when they differ.
