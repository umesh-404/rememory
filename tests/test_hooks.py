"""The lifecycle hooks: recall, known fixes, claim enforcement, compaction,
subagent briefings, and what the installer writes. Service-free.

    python tests/test_hooks.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
sys.stdout.reconfigure(encoding="utf-8")

import agent_hook  # noqa: E402

from memory_mcp import hooks, localdb, recall  # noqa: E402

FAILURES: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print(f"  {'ok ' if cond else 'FAIL'} {label}{'' if cond else f'  {detail}'}")
    if not cond:
        FAILURES.append(label)


@contextlib.contextmanager
def patched(obj, **attrs):
    old = {k: getattr(obj, k) for k in attrs}
    for k, v in attrs.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


@contextlib.contextmanager
def project():
    """A registered project 'my-app' with a linked worktree, and an empty state DB."""
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        app = base / "my-app"
        tree = app / ".claude" / "worktrees" / "w1"
        (app / ".git").mkdir(parents=True)
        (app / "src").mkdir()
        (tree / "src").mkdir(parents=True)
        (tree / ".git").write_text(f"gitdir: {(app / '.git/worktrees/w1').as_posix()}\n")
        (base / "config").mkdir()
        (base / "config" / "projects.yaml").write_text(
            json.dumps({"projects": {"my-app": {"root": str(app)}}}))
        with patched(agent_hook, ROOT=base), patched(localdb, DB_PATH=base / "local.sqlite"):
            yield app, tree


def run(mode: str, data: dict) -> dict | str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        agent_hook.MODES[mode]("claude", data)
    text = out.getvalue()
    return json.loads(text)["hookSpecificOutput"] if text.startswith("{") else text


def point(id_: str, **payload) -> dict:
    return {"id": id_, "payload": {"title": "T", "content": "C", "memory_type": "fix", **payload}}


# ------------------------------------------------------------------ claims
def test_claims() -> None:
    with project() as (app, tree):
        def edit(folder: Path, session: str, agent: str = "", file: str = "src/a.py"):
            return run("pre-edit", {"session_id": session, "agent_id": agent, "cwd": str(app),
                                    "tool_input": {"file_path": str(folder / file)}})

        def claim(name: str, session: str, agent: str = "", cwd: Path = app, **kw) -> None:
            localdb.claim("my-app", name, ["src"], **kw)
            run("claimed", {"session_id": session, "agent_id": agent, "cwd": str(cwd),
                            "tool_input": {"project": "my-app", "agent": name, "paths": ["src"]}})

        check("no claim: no output", edit(app, "s1") == "")
        localdb.claim("my-app", "cursor-agent", ["src"], note="refactor")
        first = edit(app, "s1")
        check("unknown holder: context, never a refusal",
              "cursor-agent" in first["additionalContext"] and "permissionDecision" not in first,
              str(first))
        check("said once per file and session", edit(app, "s1") == "")
        check("a linked worktree is a separate copy", edit(tree, "s1") == "")
        localdb.release("my-app", "cursor-agent")

        claim("mailer", "s1", note="new templates")
        check("holder edits freely", edit(app, "s1") == "")
        denied = edit(app, "s2")
        check("another session is refused with who, why and the way out",
              denied.get("permissionDecision") == "deny" and all(
                  w in denied["permissionDecisionReason"]
                  for w in ("mailer", "new templates", "min left", "force=true")), str(denied))
        check("own subagent is told, not refused",
              "additionalContext" in edit(app, "s1", "sub1"))
        check("unclaimed file of the same project", edit(app, "s2", file="b.py") == "")
        check("edit in a worktree does not clash with the main tree", edit(tree, "s2") == "")

        claim("mailer-2", "s1", "sub1", force=True)
        check("takeover ends the old ownership",
              edit(app, "s1").get("permissionDecision") == "deny"
              and edit(app, "s1", "sub1") == "")
        check("sibling subagent is refused",
              edit(app, "s1", "sub2").get("permissionDecision") == "deny")

        run("release", {"session_id": "s1", "hook_event_name": "SubagentStop"})
        check("SubagentStop without an id releases nothing", localdb.list_claims("my-app") != [])
        run("release", {"session_id": "s1", "hook_event_name": "SubagentStop", "agent_id": "sub1"})
        check("a finished subagent's claims are released", localdb.list_claims("my-app") == [])

        claim("in-tree", "s3", cwd=tree)
        check("claimed in a worktree: main tree is free", edit(app, "s4") == "")
        check("claimed in a worktree: refused there",
              edit(tree, "s4").get("permissionDecision") == "deny")
        run("release", {"session_id": "s3", "hook_event_name": "SessionEnd", "reason": "other"})
        check("session end releases", localdb.list_claims("my-app") == [])

        claim("main", "s5")
        claim("main", "s6")
        localdb.release_owned("s5")
        check("one of two sessions sharing a name ends: claim stays",
              len(localdb.list_claims("my-app")) == 1)
        localdb.release("my-app", "main")
        check("release_files clears the ownership too", localdb.claim_owners("my-app") == {})


# ------------------------------------------------------------------ recall
def test_prompt_gate() -> None:
    typed = agent_hook._typed
    for text in ("yes", "continue with the next part", "/deploy staging",
                 "push it to production while the tests run in background",
                 "run multiple agents in parallel and fix all the bugs end to end",
                 "<task-notification>\n<summary>checkout webhook retry finished</summary>\n"
                 "</task-notification>",
                 "[Request interrupted by user] checkout webhook retry signature"):
        check(f"skipped: {text[:40]!r}", typed(text) == "")
    check("subject kept, paste dropped",
          typed('why does the <pasted_content id="a">long log</pasted_content id="a"> invoice '
                'webhook reject our signature?').startswith("why does the")
          and "long log" not in typed('invoice webhook signature '
                                      '<pasted_content id="a">long log</pasted_content id="a">'))


def test_prompt() -> None:
    hit = point("aaaaaaaa-1", title="Invoice webhook secret", memory_type="decision",
                content="Signature uses the raw body.", suspect="src/hook.py changed")
    ask = {"session_id": "s1", "prompt": "why does the invoice webhook reject our signature?"}
    spawned: list = []
    calls: list = []

    def relevant(cfg, name, text, **kw):
        calls.append(text)
        return [hit, point("bbbbbbbb-1", title="Unrelated", content="nothing shared")]

    with project() as (app, _tree), \
            patched(agent_hook, _config=lambda: None, _spawn=lambda *a: spawned.append(a)), \
            patched(recall, relevant=relevant, models_loaded=lambda cfg: (True, True)):
        ask["cwd"] = str(app)
        out = run("prompt", ask)
        text = out["additionalContext"]
        check("memory with id and trust label", "aaaaaaaa" in text and "SUSPECT" in text, text)
        check("a hit sharing no subject word is dropped", "Unrelated" not in text)
        check("not repeated in the session", run("prompt", ask) == "")
        check("shown again in another session", run("prompt", ask | {"session_id": "s2"}) != "")

        calls.clear()
        check("outside a project: nothing",
              run("prompt", ask | {"cwd": str(app.parent)}) == "" and not calls)
        os.environ["REMEMORY_PROMPT_RECALL"] = "0"
        try:
            check("off switch", run("prompt", ask | {"session_id": "s3"}) == "" and not calls)
        finally:
            del os.environ["REMEMORY_PROMPT_RECALL"]
        with patched(recall, models_loaded=lambda cfg: (False, True)):
            check("models cold: silent, and loads nothing unasked",
                  run("prompt", ask | {"session_id": "s4"}) == "" and not spawned and not calls)
        os.environ["REMEMORY_PROMPT_RECALL"] = "warm"
        try:
            with patched(recall, models_loaded=lambda cfg: (False, True)):
                check("asked to: loads them for next time",
                      run("prompt", ask | {"session_id": "s4"}) == "" and len(spawned) == 1
                      and spawned[0][-1] == "warm" and not calls)
            with patched(recall, models_loaded=lambda cfg: (False, False)):
                run("prompt", ask | {"session_id": "s4"})
                check("another model in memory: left alone", len(spawned) == 1)
        finally:
            del os.environ["REMEMORY_PROMPT_RECALL"]


def fake_config():
    from types import SimpleNamespace as NS

    from indexer.config import SparseConfig

    return NS(qdrant_url="http://q", sparse=SparseConfig(True, True, 2, 100),
              embedding=NS(base_url="http://o", name="emb", query_prefix="", keep_alive="1m"),
              reranker={"enabled": True, "model": "rank"})


def test_recall() -> None:
    from math import log

    scores = {"good": 0.97, "near": 0.9, "old": 0.99}

    def post(url, body, deadline):
        if url.endswith("/api/embed"):
            return {"embeddings": [[0.0]]}
        if url.endswith("/api/generate"):
            p = next(s for t, s in scores.items() if f"<Document>: {t}" in body["prompt"])
            return {"logprobs": [{"top_logprobs": [{"token": "yes", "logprob": log(p)},
                                                   {"token": "no", "logprob": log(1 - p)}]}]}
        return {"result": {"points": [
            point("1", title="near"), point("2", title="good"),
            point("3", title="old", recheck_after="2020-01-01")]}}

    with patched(recall, _post=post):
        got = [p["id"] for p in recall.relevant(fake_config(), "my-app", "query", seconds=5)]
        check("only confident, unexpired memories", got == ["2"], str(got))
    with patched(recall, _post=lambda *a: {"models": [{"name": "emb:latest"}, {"name": "rank"}]}):
        check("both models loaded", recall.models_loaded(fake_config()) == (True, True))
    with patched(recall, _post=lambda *a: {"models": [{"name": "chat:14b"}]}):
        check("a foreign model blocks loading",
              recall.models_loaded(fake_config()) == (False, False))


def test_known_fixes() -> None:
    stored = {"1": "KeyError: 'plan_7' in C:\\old\\billing.py", "2": "", "3": "connection reset"}

    def post(url, body, deadline):
        if url.endswith("/scroll"):
            return {"result": {"points": [{"id": k, "payload": {"error_signature": v}}
                                          for k, v in stored.items()]}}
        return {"result": [point(i, title=f"fix {i}") for i in body["ids"]]}

    with patched(recall, _post=post):
        def ids(error, **kw):
            return [p["id"] for p in recall.known_fixes(fake_config(), error, "my-app", **kw)]

        check("signature inside long output, other numbers and paths",
              ids("x" * 900 + "\nkeyerror: 'plan_7'  in D:/new/place.py\n") == ["1"])
        check("loose: part of a signature", ids("KeyError: 'plan_7'") == ["1"])
        check("strict: part of a signature is no match",
              ids("KeyError: 'plan_7'", loose=False) == [])
        check("short needle matches nothing", ids("error") == [])

        with project() as (app, _tree), patched(agent_hook, _config=fake_config):
            fail = {"session_id": "s1", "cwd": str(app), "error": "Exit code 1\nconnection reset"}
            out = run("tool-failure", fail)
            check("fix injected on a failed command", "fix 3" in out["additionalContext"], str(out))
            check("only once per session", run("tool-failure", fail) == "")
            check("bare exit code", run("tool-failure", fail | {"error": "Exit code 1"}) == "")
            check("no match: silent",
                  run("tool-failure", fail | {"error": "Exit code 2\nsomething else"}) == "")


# --------------------------------------------------- compaction, subagents
def test_compact_and_subagents() -> None:
    handoff = point("cccccccc-1", title="Handoff: checkout", memory_type="session")
    with project() as (app, _tree), patched(agent_hook, _config=lambda: None), \
            patched(recall, latest_handoff=lambda cfg, name: handoff):
        at = {"session_id": "s1", "cwd": str(app)}
        localdb.claim("my-app", "mailer", ["src/mail.py"])
        localdb.own_claims("my-app", "mailer", ["src/mail.py"], "s1")
        localdb.claim("my-app", "other", ["src/pay.py"])
        localdb.first_time("s1", ["memory dddddddd", "claim  src/x.py"])
        text = run("pre-compact", at)
        check("compaction keeps own claims and memory ids",
              "src/mail.py" in text and "dddddddd" in text and "src/pay.py" not in text, text)
        out = run("subagent-start", at | {"agent_id": "a1"})["additionalContext"]
        check("subagent briefing: project, handoff, others' claims",
              "my-app" in out and "Handoff: checkout" in out and "src/pay.py" in out
              and "src/mail.py" not in out and len(out) < 1300, out)

        def offline(cfg, name):
            raise ConnectionError("down")
        with patched(recall, latest_handoff=offline), contextlib.redirect_stderr(io.StringIO()):
            check("database down: the rest is still there",
                  "src/pay.py" in run("subagent-start", at)["additionalContext"])
        check("outside a project: silent",
              all(run(m, at | {"cwd": str(app.parent)}) == ""
                  for m in ("pre-compact", "subagent-start", "tool-failure", "claimed")))


def test_state() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "x.sqlite"
        check("first time", localdb.first_time("s", ["a", "b"], db) == ["a", "b"])
        check("only new items", localdb.first_time("s", ["b", "c"], db) == ["c"])
        with localdb.connect(db) as conn:
            conn.execute("UPDATE session_seen SET seen_at = ? WHERE item = 'a'",
                         (time.time() - (localdb.SEEN_DAYS + 1) * 86400,))
        localdb.first_time("other", ["z"], db)
        check("old state expires", localdb.seen("s", db) == ["b", "c"])
        localdb.forget_seen("s", db)
        check("forgotten after a compaction", localdb.seen("s", db) == [])


def test_process() -> None:
    """As Claude Code runs it: UTF-8 in, nothing out, no slow imports."""
    code = ("import sys, runpy; sys.argv = ['agent_hook.py', sys.argv[1], '--client', 'claude']\n"
            "try: runpy.run_path(r'%s', run_name='__main__')\n"
            "except SystemExit: pass\n"
            "print([m for m in ('qdrant_client', 'httpx', 'asyncio') if m in sys.modules], "
            "file=sys.stderr)" % (ROOT / "scripts" / "agent_hook.py"))
    data = json.dumps({"cwd": tempfile.gettempdir(), "session_id": "s", "error": "Exit code 1\n→ é",
                       "prompt": "why does the “invoice” webhook reject our signature?",
                       "tool_input": {"file_path": str(Path(tempfile.gettempdir()) / "ü.py")}},
                      ensure_ascii=False).encode("utf-8")
    for mode in ("prompt", "pre-edit", "tool-failure", "pre-compact"):
        r = subprocess.run([sys.executable, "-c", code, mode], input=data, capture_output=True,
                           check=False, env={**os.environ, "PYTHONPATH": str(ROOT)})
        check(f"{mode} outside a project: silent and light",
              r.returncode == 0 and r.stdout == b"" and r.stderr.strip() == b"[]",
              f"{r.stdout!r} {r.stderr[-300:]!r}")


# --------------------------------------------------------------- installer
def test_installer() -> None:
    mine = {"type": "command", "command": "my-own-check"}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "settings.json"
        path.write_text(json.dumps({"model": "x", "hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [mine]}]}}))
        os.environ["CLAUDE_CONFIG_DIR"] = tmp
        try:
            check("installs", "installed" in hooks._claude())
            data = json.loads(path.read_text())
            commands = [h["command"] for groups in data["hooks"].values() for g in groups
                        for h in g["hooks"]]
            modes = sorted(c.split("agent_hook.py\" ")[1] for c in commands if c != "my-own-check")
            check("every mode, in the shape the plugin looks for", modes == sorted(
                f"{m} --client claude" for m in (
                    "session-start", "prompt", "pre-edit", "post-edit", "claimed", "tool-failure",
                    "pre-compact", "subagent-start", "release", "release")), str(modes))
            check("every mode exists", all(m.split()[0] in agent_hook.MODES for m in modes))
            check("idempotent", "already current" in hooks._claude())

            import re
            matcher = next(g["matcher"] for g in data["hooks"]["PostToolUse"]
                           if "claimed" in g["hooks"][0]["command"])
            check("claimed matches both server names", all(re.search(matcher, t) for t in (
                "mcp__rememory__claim_files", "mcp__plugin_rememory_rememory__claim_files"))
                and not re.search(matcher, "mcp__rememory__list_claims"))

            data["enabledPlugins"] = {"rememory@rememory": True}
            path.write_text(json.dumps(data))
            check("plugin on: none added", "plugin" in hooks._claude())
            data = json.loads(path.read_text())
            check("plugin on: ours removed, the user's kept", data == {
                "model": "x", "enabledPlugins": {"rememory@rememory": True},
                "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [mine]}]}}, str(data))
            data["enabledPlugins"]["rememory@rememory"] = False
            path.write_text(json.dumps(data))
            check("plugin disabled again: installed", "installed" in hooks._claude())
        finally:
            del os.environ["CLAUDE_CONFIG_DIR"]


def test_saved_review() -> None:
    from types import SimpleNamespace as NS

    now = {"a": {"status": "active"}, "b": {"status": "superseded"},
           "c": {"status": "active", "verified_at": "2999-01-01"}}
    store = NS(client=NS(retrieve=lambda _c, ids, with_payload: [
        NS(id=i, payload=now[i]) for i in ids if i in now]))
    with project():
        check("nothing saved yet", agent_hook._saved_review(store, "my-app") is None)
        agent_hook._save_review("my-app", [
            {"id": i, "title": i, "reason": "r", "preview": "long"} for i in "abcd"], 7.0)
        kept = agent_hook._saved_review(store, "my-app")
        check("retired, confirmed and deleted ones are left out",
              kept == [{"id": "a", "title": "a", "reason": "r"}], str(kept))
        agent_hook._save_review("my-app", [], 0.2)
        check("a quick review is done anew", agent_hook._saved_review(store, "my-app") is None)
        agent_hook._review_file("my-app").write_text("{half")
        check("a damaged file counts as none", agent_hook._saved_review(store, "my-app") is None)


def main() -> int:
    for t in (test_claims, test_prompt_gate, test_prompt, test_recall, test_known_fixes,
              test_compact_and_subagents, test_state, test_process, test_installer,
              test_saved_review):
        print(t.__name__)
        t()
    print(f"\n{'ALL OK' if not FAILURES else f'{len(FAILURES)} FAILED: {FAILURES}'}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
