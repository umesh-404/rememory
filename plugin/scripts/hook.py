"""Run one rememory hook for the plugin:  hook.py <rememory folder> <mode>

Started by the `rememory` launcher with the install's own interpreter. Runs
<rememory folder>/scripts/agent_hook.py in this process, except when the
installer (scripts/install_hooks.py) already registered the same mode in the
user's settings.json: Claude Code fires both, so the plugin's copy yields.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import runpy
import sys
from pathlib import Path


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ""


def _config_files() -> tuple[Path, Path]:
    """(settings.json, .claude.json) of the Claude Code that started us."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    if base:
        return Path(base) / "settings.json", Path(base) / ".claude.json"
    return Path.home() / ".claude" / "settings.json", Path.home() / ".claude.json"


def installer_has(mode: str, settings: Path) -> bool:
    """Is this mode already registered in settings.json by the installer?"""
    text = _read(settings)
    if "agent_hook.py" not in text:
        return False
    try:
        events = json.loads(text)["hooks"].values()
        commands = [h.get("command", "") for groups in events for g in groups
                    for h in g.get("hooks", [])]
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
    return any("agent_hook.py" in c and f" {mode} --client claude" in c for c in commands)


def second_server(claude_json: Path) -> bool:
    """Is a `rememory` server also registered by hand (claude mcp add)?"""
    text = _read(claude_json)
    if '"rememory"' not in text:
        return False
    try:
        return "rememory" in json.loads(text).get("mcpServers", {})
    except (ValueError, TypeError, AttributeError):
        return False


def main() -> int:
    home, mode = Path(sys.argv[1]).resolve(), sys.argv[2]
    settings, claude_json = _config_files()
    script = home / "scripts" / "agent_hook.py"
    if installer_has(mode, settings) or not script.is_file():
        return 0
    sys.argv = [str(script), mode, "--client", "claude"]
    if mode != "session-start" or not second_server(claude_json):
        runpy.run_path(str(script), run_name="__main__")
        return 0
    # Two servers means every tool twice in the model's list. Only the user can
    # remove one, so say it next to the briefing (stdout must stay one JSON object).
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
        runpy.run_path(str(script), run_name="__main__")
    try:
        payload = json.loads(out.getvalue() or "{}")
    except ValueError:
        payload = {}
    payload["systemMessage"] = (
        "rememory runs twice: the plugin provides the server, and it is also registered by "
        "hand. Remove the old one with: claude mcp remove --scope user rememory")
    sys.stdout.write(json.dumps(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
