"""One hook entry point for every agentic IDE/CLI that has lifecycle hooks.

    agent_hook.py session-start --client claude|codex|copilot|gemini|cursor|kiro|plain
    agent_hook.py post-edit     --client <same>
    agent_hook.py prompt | tool-failure | pre-compact | subagent-start |
                  pre-edit | claimed | release   --client claude

session-start: prints the compact rememory briefing for the project the
session is in, in the output shape that client injects into the model's
context. Fires at startup and -- where the client supports it -- after
context compaction, which is exactly when an agent loses its picture of the
project mid-session.

post-edit: the agent just wrote a file. Mark that file's project dirty and
start (detached, windowless) the coalescing per-project sync, then return at
once -- several clients expect edit hooks to finish in ~100 ms.

The rest are Claude Code events (code.claude.com/docs/en/hooks). Several run on
every prompt, edit or failed command, so each leaves before importing anything
slow when it has nothing to do, and says nothing unless it is sure:
  prompt          at most 3 stored memories that answer this message
  tool-failure    the stored fix whose error signature is in the output
  pre-compact     what the compaction summary has to keep
  subagent-start  a mini briefing; subagents never see session-start's
  pre-edit        refuses an edit to a file another agent has claimed
  claimed         after claim_files: which session/subagent holds the claim
  release         a finished subagent or session gives its claims back

Rules every client imposes, honoured here:
* never block the agent: any failure exits 0 with empty/neutral output;
* stdout carries ONLY the payload (Gemini rejects anything but one JSON
  object); diagnostics go to stderr;
* text is phrased as facts, not instructions -- injected context that reads
  like commands trips prompt-injection defences.

Input field names differ per client (cwd / workspace_roots / GEMINI_CWD;
tool_input.file_path / file_path / tool_info.file_path); all are accepted.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

STARTED = time.monotonic()
ROOT = Path(__file__).resolve().parent.parent
BRIEFING_BUDGET = 4500
REVIEW_SECONDS = 10   # with no saved review to fall back on
QUICK_REVIEW = 1.0    # a project whose review takes longer shows the saved one
PROMPT_SECONDS = 2.6  # the user is waiting: later than this, say nothing

# Run under the BASE interpreter (no console window on Windows) but with the
# venv's packages importable.
for _sp in (ROOT / ".venv" / "Lib" / "site-packages",
            *sorted((ROOT / ".venv" / "lib").glob("python3*/site-packages"))):
    if _sp.is_dir() and str(_sp) not in sys.path:
        import site

        site.addsitedir(str(_sp))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

JSON_CLIENTS = {"claude", "codex", "copilot", "gemini"}


def _read_stdin() -> dict:
    try:
        if sys.stdin is None or sys.stdin.closed:
            return {}
        # Clients send UTF-8; text mode would decode it as the Windows code page.
        raw = sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


def _cwd(data: dict) -> str:
    roots = data.get("workspace_roots") or []
    return (data.get("cwd") or (roots[0] if roots else None)
            or (data.get("tool_info") or {}).get("cwd")
            or os.environ.get("GEMINI_CWD") or os.environ.get("CLAUDE_PROJECT_DIR")
            or os.getcwd())


def _edited_file(data: dict) -> str | None:
    ti = data.get("tool_input") or {}
    info = data.get("tool_info") or {}
    for v in (ti.get("file_path"), ti.get("path"), ti.get("notebook_path"),
              data.get("file_path"), info.get("file_path")):
        if isinstance(v, str) and v:
            return v
    return None


def _project_for(path: str) -> tuple[str, Path] | tuple[None, None]:
    """(name, root) of the registered project containing path, deepest root
    first. Reads projects.yaml alone: load_config() takes twice as long, and
    most calls end here, in a folder that is no project of ours."""
    import yaml

    try:
        target = Path(path).expanduser().resolve()
        registry = yaml.safe_load((ROOT / "config" / "projects.yaml").read_text(encoding="utf-8"))
    except OSError:
        return None, None
    best = (None, None)
    for name, spec in ((registry or {}).get("projects") or {}).items():
        try:
            root = (ROOT / spec["root"]).resolve()
        except OSError:
            continue
        if (target == root or root in target.parents) and (
                best[1] is None or len(str(root)) > len(str(best[1]))):
            best = (name, root)
    return best


def _worktree(path: Path, root: Path) -> Path:
    """The linked git worktree of the project that holds `path`, else its root."""
    for folder in (path, *path.parents):
        if folder == root:
            break
        try:
            if "/worktrees/" in (folder / ".git").read_text(encoding="utf-8").replace("\\", "/"):
                return folder
        except OSError:  # no .git here, or a directory: an ordinary checkout
            continue
    return root


def _me(data: dict) -> tuple[str, str]:
    """(session, subagent); the subagent is "" in the main conversation."""
    return data.get("session_id") or "", data.get("agent_id") or ""


def _config():
    from indexer.config import load_config

    return load_config()


def _spawn(*args: str) -> None:
    """Start a detached, windowless Python and do not wait for it."""
    from memory_mcp.hooks import _windowless_python

    flags = {}
    if sys.platform == "win32":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        flags["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000
    else:
        flags["start_new_session"] = True
    subprocess.Popen(
        [str(_windowless_python()), *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, cwd=str(ROOT), close_fds=True, **flags,
    )


def _emit(client: str, event: str, text: str) -> None:
    if client in JSON_CLIENTS:
        out = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}} \
            if text else {}
        sys.stdout.write(json.dumps(out))
    elif client == "cursor":
        sys.stdout.write(json.dumps({"additional_context": text} if text else {}))
    elif text:
        sys.stdout.write(text)
    sys.stdout.flush()


# ----------------------------------------------------------- session start
def _review_file(name: str) -> Path:
    return ROOT / "data" / "review" / f"{name}.json"


def _save_review(name: str, found: list[dict], took: float) -> None:
    path = _review_file(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"at": time.time(), "took": took, "found": [
        {k: r[k] for k in ("id", "title", "reason")} for r in found[:40]]}), encoding="utf-8")
    os.replace(tmp, path)


def _saved_review(store, name: str) -> list[dict] | None:
    """The last finished review, minus what was dealt with since. None if there
    is none, or if a new one is quick."""
    from datetime import UTC, datetime

    try:
        saved = json.loads(_review_file(name).read_text(encoding="utf-8"))
        if saved["took"] < QUICK_REVIEW:
            return None
        at = datetime.fromtimestamp(saved["at"], UTC).isoformat()
        now = {str(p.id): p.payload or {} for p in store.client.retrieve(
            "memory", [r["id"] for r in saved["found"]],
            with_payload=["status", "verified_at"])} if saved["found"] else {}
    except Exception:
        return None
    return [r for r in saved["found"] if now.get(r["id"], {}).get("status") == "active"
            and (now[r["id"]].get("verified_at") or "") < at]


def review(client: str, data: dict) -> None:
    """Started by session_start when the review took too long to wait for."""
    from memory_mcp.memories import MemoryStore

    cfg, name, started = _config(), sys.argv[2], time.monotonic()
    found = MemoryStore(cfg).review(name, root=cfg.projects[name].root, limit=40)
    _save_review(name, found, time.monotonic() - started)


def session_start(client: str, data: dict) -> None:
    name, _root = _project_for(_cwd(data))
    if name is None:
        _emit(client, "SessionStart", "")
        return
    cfg = _config()
    from memory_mcp import dream, localdb
    from memory_mcp import facts as _facts
    from memory_mcp.briefing import build_briefing
    from memory_mcp.memories import MemoryStore

    store = MemoryStore(cfg)
    proj = cfg.projects[name]
    # The staleness review reads git history and every memory's files: 7 s with
    # ~2,000 memories, more on a busy machine, and past the client's timeout the
    # whole briefing is lost. So a large project shows the last finished review
    # and a detached process brings it up to date for the next session. (Not a
    # thread: it would slow down everything else done here.)
    found = _saved_review(store, name)
    fresh: list[list[dict]] = []

    def run_review() -> None:
        started = time.monotonic()
        with contextlib.suppress(Exception):
            fresh.append(store.review(name, root=proj.root, limit=40))
            _save_review(name, fresh[0], time.monotonic() - started)

    worker = threading.Thread(target=run_review, daemon=True)
    if found is None:
        worker.start()
    deadline = time.monotonic() + REVIEW_SECONDS
    facts: dict = {}
    try:
        facts.update(_facts.collect(proj, "alembic"))
        facts.update(_facts.collect(
            proj, "ids", reservations_fn=lambda s, a: localdb.reservations(name, s, a)))
    except Exception:
        pass
    try:
        claims = localdb.list_claims(name)
    except Exception:
        claims = []
    if found is None:
        worker.join(max(0.0, deadline - time.monotonic()))
    if not fresh:
        _spawn(str(Path(__file__).resolve()), "review", name)
    found = (fresh[0] if fresh else found or [])[:10]
    waiting = dream.status_line(name, store.client)
    body = build_briefing(cfg, store.client, store, name, max_chars=BRIEFING_BUDGET,
                          review=found, facts=facts, claims=claims,
                          notices=[waiting] if waiting else None)
    source = data.get("source") or ""
    if source == "compact" and data.get("session_id"):
        localdb.forget_seen(data["session_id"])
    lead = (f"rememory briefing for project '{name}' (loaded automatically"
            + (" after context compaction" if source == "compact" else "")
            + f"; the rememory MCP tools take project='{name}'; get_briefing is not "
              f"needed again this session).")
    _emit(client, "SessionStart", lead + "\n\n" + body)


# --------------------------------------------------------------- post edit
def post_edit(client: str, data: dict) -> None:
    path = _edited_file(data)
    if path:
        if not Path(path).is_absolute():
            path = str(Path(_cwd(data)) / path)
        name, _root = _project_for(path)
        if name is not None:
            _spawn(str(ROOT / "scripts" / "scheduled.py"), "sync", name)
    if client in JSON_CLIENTS or client == "cursor":
        sys.stdout.write("{}")
        sys.stdout.flush()


# ------------------------------------------------------------------ prompt
MIN_SUBJECT = 3
# Words that steer the session or hold a sentence together. "Push it and let the
# tests run while more agents fix bugs" names no subject, yet notes about earlier
# pushes and agent runs match it closely -- the main source of useless recalls
# when real prompts were replayed. A prompt needs MIN_SUBJECT other words.
NOT_SUBJECT = frozenset("""
    about above actually after again agent agents all already also and another any anything are ask
    asap audit audits back background because been before being both branch bug bugs build building
    built but can carry change changes check code command commands commit complete completed completely
    completes continue continuing correctly could create deep deploy deployed deploying did does
    doing done each end error errors even every everything few file files find finding finish finished first
    fix fixed fixes fixing for free from get give goes going good got had has have help here how
    instead into issue issues its just keep know latest left let like line lines look main make many
    merge merged missing more most much multiple need needs new next not now off okay once one only
    open other our out over own parallel part parts patch perfectly phase please plan prod
    production properly pull push pushed ready really recommendations remaining rest right run
    running same say see server session sessions should show some something start started status step
    steps still stop sure take tell test testing tests than that the their them then there these
    they thing things think this those three through time together too two until update updated use
    using very wait want was wave way well were what when where which while who why will wire wired
    wiring with without work working works would wrong yes yet you your
""".split())  # noqa: SIM905 -- a word list reads better than 200 literals


def _subject(text: str) -> set[str]:
    return set(re.findall(r"[^\W\d_]{3,}", text.lower())) - NOT_SUBJECT


def _typed(prompt: str) -> str:
    """What the user wrote: no pasted blocks, notifications or reminders, and
    nothing at all for slash commands and bracketed system lines."""
    text = re.sub(r"<([a-z][\w-]*)\b[^>]*>.*?</\1\b[^>]*>|<!--.*?-->|\[Image #\d+\]", " ",
                  prompt, flags=re.S).strip()
    if text.startswith(("/", "[", "<")):
        return ""
    return text if len(_subject(text)) >= MIN_SUBJECT else ""


def prompt(client: str, data: dict) -> None:
    text = _typed(data.get("prompt") or "")
    wanted = os.environ.get("REMEMORY_PROMPT_RECALL", "1").lower()
    if not text or wanted in ("0", "off", "false"):
        return
    name, _root = _project_for(_cwd(data))
    if name is None:
        return
    from memory_mcp import localdb, recall

    cfg = _config()
    ready, may_load = recall.models_loaded(cfg)
    if not ready:
        # ~4 GB of GPU memory because someone typed a prompt: only if asked to.
        if may_load and wanted == "warm":
            _spawn(str(Path(__file__).resolve()), "warm")
        return
    left = PROMPT_SECONDS - (time.monotonic() - STARTED)
    hits = [h for h in recall.relevant(cfg, name, text, seconds=left)
            if _subject(text) & _subject(f"{h['payload']['title']} {h['payload']['content']}")]
    new = localdb.first_time(_me(data)[0], [f"memory {h['id'][:8]}" for h in hits]) if hits else []
    lines = [recall.line(h) for h in hits if f"memory {h['id'][:8]}" in new]
    if lines:
        _emit(client, "UserPromptSubmit",
              f"Stored rememory notes for project '{name}' that match this message. They date "
              f"from earlier sessions: the user's words and the current code outrank them. "
              f"get_memory(id) has the full text.\n" + "\n".join(lines))


# ------------------------------------------------------------ tool failure
def tool_failure(client: str, data: dict) -> None:
    error = re.sub(r"\AExit code \d+\s*", "", data.get("error") or "").strip()
    if len(error) < 12 or data.get("is_interrupt"):  # a grep that found nothing
        return
    name, _root = _project_for(_cwd(data))
    if name is None:
        return
    from memory_mcp import localdb, recall

    fixes = recall.known_fixes(_config(), error, name, loose=False, seconds=2)[:2]
    new = localdb.first_time(_me(data)[0], [f"memory {f['id'][:8]}" for f in fixes]) \
        if fixes else []
    lines = [recall.line(f, 700) for f in fixes if f"memory {f['id'][:8]}" in new]
    if lines:
        _emit(client, "PostToolUseFailure",
              "This output contains an error with a fix stored in rememory (from an earlier "
              "session; the cause may differ this time):\n" + "\n".join(lines))


# ---------------------------------------------------- compaction, subagents
def pre_compact(client: str, data: dict) -> None:
    name, _root = _project_for(_cwd(data))
    if name is None:
        return
    from memory_mcp import localdb

    me = _me(data)
    owners = localdb.claim_owners(name)
    mine = [c for c in localdb.list_claims(name)
            if any(o[:2] == me for o in owners.get((c["path"], c["agent"]), []))]
    notes = [s.split()[1] for s in localdb.seen(me[0]) if s.startswith("memory ")]
    out = ["Work continues from this summary, so it needs to keep:",
           "- decisions made and the reason for each, including options that were rejected;",
           "- open tasks: what is done, what is half done, what is next;",
           "- rememory memory ids mentioned in the work, next to what each one is about"
           + (f" (shown this session: {', '.join(notes[-12:])})" if notes else "") + ";",
           f"- the rememory project name: '{name}'."]
    if mine:
        out.append(f"- files claimed as '{mine[0]['agent']}', still to be released: "
                   + ", ".join(c["path"] for c in mine[:20]) + ".")
    sys.stdout.write("\n".join(out))


def subagent_start(client: str, data: dict) -> None:
    name, _root = _project_for(_cwd(data))
    if name is None:
        return
    from memory_mcp import localdb, recall

    out = [f"This folder is the rememory project '{name}'; the rememory MCP tools take "
           f"project='{name}'. search_code and get_symbol find code without reading whole "
           f"files, search_memory holds past decisions and fixes, lookup_error the known fix "
           f"for an error. A memory that contradicts the code is stale."]
    try:
        handoff = recall.latest_handoff(_config(), name)
        if handoff:
            out.append("Latest handoff:\n" + recall.line(handoff, 200))
    except Exception as exc:
        print(f"rememory: no handoff title: {exc}", file=sys.stderr)
    # The parent's own claims are left out: they usually cover this very task.
    parent = (_me(data)[0], "")
    owners = localdb.claim_owners(name)
    claims = [c for c in localdb.list_claims(name)
              if not any(o[:2] == parent for o in owners.get((c["path"], c["agent"]), []))]
    if claims:
        out.append("Files other agents have claimed for editing:")
        out += [f"- {c['path']} by {c['agent']} ({c['minutes_left']} min left)" for c in claims[:6]]
        if len(claims) > 6:
            out.append(f"- ...{len(claims) - 6} more: list_claims(project='{name}')")
    _emit(client, "SubagentStart", "\n".join(out))


# ------------------------------------------------------------- file claims
def claimed(client: str, data: dict) -> None:
    ti = data.get("tool_input") or {}
    cwd = _cwd(data)
    name, root = _project_for(cwd)
    if name is None or not data.get("session_id"):
        return
    from memory_mcp import localdb

    localdb.own_claims(name, str(ti.get("agent") or "").strip(), ti.get("paths") or [],
                       *_me(data), tree=str(_worktree(Path(cwd).resolve(), root)))


def pre_edit(client: str, data: dict) -> None:
    path = _edited_file(data)
    if not path:
        return
    name, root = _project_for(path)
    if name is None:
        return
    from memory_mcp import localdb

    target = Path(path).resolve()
    tree = _worktree(target.parent, root)
    rel = target.relative_to(tree).as_posix()
    # A claim names the file relative to its checkout, but may also spell out
    # which copy it means, from the project root or in full.
    exact = [target.as_posix(), target.relative_to(root).as_posix()]
    claims = localdb.list_claims(name, [rel, *exact])
    if not claims:
        return
    me, owners = _me(data), localdb.claim_owners(name)
    notes = []
    for c in claims:
        who = owners.get((c["path"], c["agent"]), [])
        if any(o[:2] == me for o in who):
            continue
        if tree != root and not any(localdb._overlaps(c["path"], e) for e in exact):
            who = [o for o in who if o[2] == str(tree)]
            if not who:
                continue  # claimed in another checkout; this copy is separate
        elif who and not any(o[2] == str(tree) for o in who):
            continue
        held = (f"{rel} is claimed by '{c['agent']}'"
                + (f" ({c['note']})" if c["note"] else "")
                + f", {c['minutes_left']} min left")
        if not who:
            notes.append(f"{held}. Whether that is this session is not known.")
        elif me[1] and any(o[:2] == (me[0], "") for o in who):
            notes.append(f"{held}: the session that started this agent.")
        else:
            sys.stdout.write(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason":
                    f"{held}: another agent is working on it. The claim ends when that agent "
                    f"finishes or releases it; claim_files(force=true) takes it over, which "
                    f"is the user's decision."}}))
            return
    if notes and localdb.first_time(me[0], [f"claim {me[1]} {rel}"]):
        _emit(client, "PreToolUse", "\n".join(notes))


def release(client: str, data: dict) -> None:
    session, agent = _me(data)
    subagent = data.get("hook_event_name") == "SubagentStop"
    if not session or (subagent and not agent):
        return
    from memory_mcp import localdb

    localdb.release_owned(session, agent if subagent else None)


def warm(client: str, data: dict) -> None:
    from memory_mcp import recall

    recall.load_models(_config())


MODES = {"session-start": session_start, "post-edit": post_edit, "prompt": prompt,
         "tool-failure": tool_failure, "pre-compact": pre_compact,
         "subagent-start": subagent_start, "pre-edit": pre_edit, "claimed": claimed,
         "release": release, "warm": warm, "review": review}


def main() -> int:
    args = sys.argv[1:]
    mode = args[0] if args else ""
    client = "plain"
    if "--client" in args:
        i = args.index("--client")
        if i + 1 < len(args):
            client = args[i + 1].lower()
    data = _read_stdin()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        if mode in MODES:
            MODES[mode](client, data)
    except (Exception, SystemExit) as exc:  # never break the agent's session
        print(f"rememory hook ({mode}) skipped: {type(exc).__name__}: {exc}", file=sys.stderr)
        if mode == "session-start" and client in JSON_CLIENTS | {"cursor"}:
            sys.stdout.write("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
