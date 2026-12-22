"""Service-free tests for the Claude Code plugin: manifests, hook wiring, and
the launcher that finds the rememory folder from wherever the plugin runs.

Builds a throwaway venv in a temp folder; needs git (for its shell on Windows)
but NO Qdrant, NO Ollama, NO Claude Code:

    uv run tests/test_plugin.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugin"
MODES = {"session-start", "prompt", "post-edit", "claimed", "tool-failure", "pre-compact",
         "subagent-start", "pre-edit", "release"}
WINDOWS = sys.platform == "win32"

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}{f' -- {detail}' if detail else ''}")
    if not condition:
        failures.append(label)


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _hooks() -> list[tuple[str, dict, dict]]:
    events = _json(PLUGIN / "hooks" / "hooks.json")["hooks"]
    return [(event, group, hook) for event, groups in events.items()
            for group in groups for hook in group["hooks"]]


def _frontmatter(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("---")[1]


# ----------------------------------------------------------------- manifests
def test_manifests() -> None:
    market = _json(ROOT / ".claude-plugin" / "marketplace.json")
    plugin = _json(PLUGIN / ".claude-plugin" / "plugin.json")
    entry = market["plugins"][0]
    check("marketplace points at the plugin",
          entry["name"] == plugin["name"] == "rememory"
          and (ROOT / entry["source"]).resolve() == PLUGIN)
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    check("plugin version matches pyproject", plugin["version"] == version,
          f"{plugin['version']} vs {version}")
    server = _json(PLUGIN / ".mcp.json")["mcpServers"]["rememory"]
    launcher = PLUGIN / server["command"].replace("${CLAUDE_PLUGIN_ROOT}/", "")
    check("server launcher exists for both platforms",
          launcher.is_file() and launcher.with_name(launcher.name + ".cmd").is_file())
    keys = set(re.findall(r"user_config\.(\w+)", json.dumps(server)))
    check("server only uses declared options", keys == set(plugin["userConfig"]), str(keys))
    check("sh launcher has LF endings", b"\r" not in launcher.read_bytes())


def test_hooks_json() -> None:
    seen = {}
    for event, group, hook in _hooks():
        m = re.fullmatch(r'set -- hook ([a-z-]+); \. "\$\{CLAUDE_PLUGIN_ROOT\}/scripts/rememory"',
                         hook["command"])
        seen[(event, m.group(1) if m else hook["command"])] = (group.get("matcher"), hook)
    check("every hook runs a known mode", {mode for _, mode in seen} == MODES,
          str({mode for _, mode in seen} ^ MODES))
    check("re-index after edits runs in the background",
          seen[("PostToolUse", "post-edit")][1].get("async") is True)
    claimed = seen[("PostToolUse", "claimed")][0]
    check("claim hook matches the plugin's and a hand-registered server",
          all(re.search(claimed, f"mcp__{s}__claim_files")
              for s in ("rememory", "plugin_rememory_rememory"))
          and not re.search(claimed, "mcp__other__claim_files"))


def test_text_components() -> None:
    server = (ROOT / "memory_mcp" / "server.py").read_text(encoding="utf-8")
    # Built by the consolidation pass (memory_mcp/dream.py), not in server.py.
    dream = {"consolidation_candidates", "propose_memory_change", "list_proposals"}
    agent = _frontmatter(PLUGIN / "agents" / "memory-curator.md")
    tools = set(re.findall(r"mcp__rememory__(\w+)", agent))
    check("curator tools exist", all(f"def {t}(" in server for t in tools - dream),
          str([t for t in tools - dream if f"def {t}(" not in server]))
    check("curator has the same tools under both server names",
          tools == set(re.findall(r"mcp__plugin_rememory_rememory__(\w+)", agent)))
    check("curator cannot change memory or files",
          not re.search(r"store_|update_|retire_|delete_|confirm_|apply_|save_|\bWrite|\bEdit|Bash",
                        agent.split("tools:")[1]))
    names = {p.parent.name for p in (PLUGIN / "skills").glob("*/SKILL.md")}
    check("skills and commands present",
          names == {"rememory", "handoff", "review", "recall", "dream"}, str(names))
    for name in sorted(names):
        path = PLUGIN / "skills" / name / "SKILL.md"
        fm = _frontmatter(path)
        only_user = "disable-model-invocation: true" in fm
        check(f"skill {name}: named after its folder, right audience",
              f"name: {name}\n" in fm and only_user == (name != "rememory"))
    lines = (PLUGIN / "skills" / "rememory" / "SKILL.md").read_text(encoding="utf-8").count("\n")
    check("main skill stays short", lines < 120, f"{lines} lines")


# ------------------------------------------------------------------ launcher
def _sh() -> str | None:
    """A POSIX shell. On Windows Git's own, as Claude Code uses; `bash` on
    PATH may be WSL's."""
    if not WINDOWS:
        return "/bin/sh"
    git = shutil.which("git")
    for parent in Path(git).resolve().parents if git else ():
        if (parent / "bin" / "bash.exe").is_file():
            return str(parent / "bin" / "bash.exe")
    return None


def _run(cmd: list[str], plugin: Path, home: str = "", stdin: str = "{}", **env: str):
    full = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "UV_", "PYTHON"))}
    full |= {"CLAUDE_PLUGIN_ROOT": str(plugin), "REMEMORY_HOME": home,
             "CLAUDE_PLUGIN_OPTION_REMEMORY_HOME": home, **env}
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=full, timeout=60)


def _hook(sh: str, mode: str, plugin: Path, home: str = "", **env: str):
    command = next(h["command"] for _, _, h in _hooks() if f" {mode};" in h["command"])
    command = command.replace("${CLAUDE_PLUGIN_ROOT}", plugin.as_posix())
    return _run([sh, "-c", command], plugin, home, **env)


def _server(plugin: Path, home: str = ""):
    script = plugin / "scripts" / ("rememory.cmd" if WINDOWS else "rememory")
    return _run([str(script), "server"], plugin, home)


def _checkout(root: Path) -> Path:
    (root / "memory_mcp").mkdir(parents=True)
    (root / "memory_mcp" / "server.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps([sys.prefix, os.getcwd(), os.environ['UV_CACHE_DIR']]))\n", encoding="utf-8")
    (root / "memory_mcp" / "__init__.py").touch()
    (root / "scripts").mkdir()
    (root / "scripts" / "agent_hook.py").write_text(
        "import json, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'exe': sys.executable, 'in': sys.stdin.read()}))\n"
        "sys.exit(0)\n", encoding="utf-8")
    return root


def test_launcher(tmp: Path) -> None:
    sh = _sh()
    if sh is None:
        check("Git's shell found", False, "git for Windows is required")
        return
    # A path with a space and parentheses: what breaks careless quoting.
    home = _checkout(tmp / "dev (x86)" / "rememory")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(home / ".venv")], check=True)
    elsewhere = tmp / "cache" / "rememory" / "0.5.0"  # a plugin installed from GitHub
    shutil.copytree(PLUGIN, elsewhere)
    inside = home / "plugin"  # a marketplace added from the checkout itself
    shutil.copytree(PLUGIN, inside)

    for label, plugin, conf in (("configured folder", elsewhere, str(home)),
                                ("plugin inside the checkout", inside, "")):
        out = _server(plugin, conf)
        try:
            prefix, cwd, cache = (Path(p).resolve() for p in json.loads(out.stdout))
        except ValueError:
            check(f"server starts: {label}", False, out.stderr[-300:])
            continue
        check(f"server starts from the checkout's venv: {label}",
              prefix == (home / ".venv").resolve() and cwd == home.resolve()
              and cache == (home / ".uv-cache").resolve())
        out = _hook(sh, "prompt", plugin, conf, CLAUDE_CONFIG_DIR=str(tmp / "none"))
        got = json.loads(out.stdout or "{}")
        check(f"hook runs agent_hook.py with its mode and stdin: {label}",
              got.get("argv") == ["prompt", "--client", "claude"] and got.get("in") == "{}",
              out.stderr[-300:])
        if WINDOWS:
            check(f"hook uses the windowless base interpreter: {label}",
                  got.get("exe", "").lower().endswith("pythonw.exe")
                  and ".venv" not in got.get("exe", ""), got.get("exe", ""))

    # The other platform's venv layout, with a stub in place of the interpreter.
    for layout in ("bin/python", "Scripts/python.exe"):
        fake = _checkout(tmp / layout.replace("/", "-"))
        stub = fake / ".venv" / layout
        stub.parent.mkdir(parents=True)
        stub.write_text('#!/bin/sh\necho "$0 $*"\n', encoding="utf-8", newline="\n")
        stub.chmod(0o755)
        (fake / ".venv" / "pyvenv.cfg").write_text("home = /nowhere\r\n", encoding="utf-8")
        out = _run([sh, (elsewhere / "scripts" / "rememory").as_posix(), "server"],
                   elsewhere, fake.as_posix())
        check(f"interpreter found: .venv/{layout}",
              f"/.venv/{layout} -m memory_mcp.server" in out.stdout, out.stdout + out.stderr)

    # No install to be found: one sentence, no traceback.
    empty = tmp / "empty"
    empty.mkdir()
    (tmp / "unset-up").mkdir()
    no_venv = _checkout(tmp / "unset-up" / "rememory")
    for label, conf, words in (("missing folder", empty, "folder not found"),
                               ("setup never ran", no_venv, "run its setup script")):
        out = _server(elsewhere, str(conf))
        check(f"server, {label}: one clear line", out.returncode == 1 and words in out.stderr
              and len(out.stderr.strip().splitlines()) == 1 and not out.stdout, out.stderr)
        out = _hook(sh, "session-start", elsewhere, str(conf))
        check(f"session start, {label}: told to the user",
              out.returncode == 0 and words in json.loads(out.stdout)["systemMessage"], out.stdout)
        out = _hook(sh, "pre-edit", elsewhere, str(conf))
        check(f"other hooks, {label}: never block", out.returncode == 0 and not out.stdout)

    # The installer's hooks and a hand-registered server next to the plugin.
    conf_dir = tmp / "claude"
    conf_dir.mkdir()
    (conf_dir / "settings.json").write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [
        {"type": "command", "command": '"py" "D:\\x\\scripts\\agent_hook.py" session-start --client claude'}
    ]}]}}), encoding="utf-8")
    env = {"CLAUDE_CONFIG_DIR": str(conf_dir)}
    out = _hook(sh, "session-start", inside, **env)
    check("yields to the installer's hook for the same mode", out.returncode == 0 and not out.stdout)
    out = _hook(sh, "prompt", inside, **env)
    check("still runs the modes the installer does not have", '"prompt"' in out.stdout)
    (conf_dir / "settings.json").write_text("{ not json agent_hook.py", encoding="utf-8")
    (conf_dir / ".claude.json").write_text('{"mcpServers": {"rememory": {}}}', encoding="utf-8")
    out = _hook(sh, "session-start", inside, **env)
    payload = json.loads(out.stdout)
    check("reports a second, hand-registered server beside the briefing",
          "claude mcp remove" in payload.get("systemMessage", "") and payload["argv"][0] == "session-start")


def main() -> int:
    for fn in (test_manifests, test_hooks_json, test_text_components):
        print(f"\n{fn.__name__}")
        fn()
    print("\ntest_launcher")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        test_launcher(Path(tmp).resolve())
    print(f"\n{'ALL PASS' if not failures else 'FAILED: ' + ', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
