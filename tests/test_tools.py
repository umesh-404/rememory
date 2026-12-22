"""Service-free tests for the MCP tool surface: what Claude Code's tool search
sees, how search results are cut to size, lenient arguments, and the index
lock of a holder that died.

    uv run tests/test_tools.py
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["REMEMORY_NO_HEAL"] = "1"
os.environ["REMEMORY_AUTO_UPDATE"] = "0"

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}{f' -- {detail}' if detail else ''}")
    if not condition:
        failures.append(label)


def _hit(content: str, *, rerank: float | None = 0.9, **extra):
    from memory_mcp.search import SearchResult

    if rerank is not None:
        extra["rerank"] = rerank
    return SearchResult(id="0f" * 16, score=0.512345, project="my-app", source_path="src/a.py",
                        start_line=3, end_line=9, content=content, symbol="route",
                        extra={"chunk_index": 1, "chunk_total": 4, "git_commit": "abc",
                               "language": "python", "symbol_type": "function", **extra})


# ----------------------------------------------------------------- tool search
def test_surface(server) -> None:
    tools = {t.name: t for t in asyncio.run(server.app.list_tools())}
    limit = 4096  # where Claude Code cuts instructions and upfront descriptions
    check("instructions fit", len(server.app.instructions) < limit // 2,
          str(len(server.app.instructions)))
    check("project list is sorted", "projects an-app, my-app." in server.app.instructions)
    unknown = [w for w in ("search_memory", "lookup_error", "get_symbol", "tests_for",
                           "search_docs", "repo_facts", "claim_files", "get_briefing",
                           "store_memory", "save_session") if w not in server.app.instructions]
    check("instructions name each tool family", not unknown, str(unknown))
    long = [n for n, t in tools.items() if len(t.description) > limit]
    check("no description is cut", not long, str(long))
    check("every tool has a title", all(t.title for t in tools.values()))
    # The client matches a query against the start of the description.
    for name, words in {"get_symbol": ("function", "class", "definition", "callers"),
                        "lookup_error": ("error", "failed", "fixed"),
                        "tests_for": ("tests", "cover"),
                        "claim_files": ("claim", "lock", "edit"),
                        "search_memory": ("decisions", "bug", "recipes")}.items():
        head = tools[name].description[:200].lower()
        check(f"{name} leads with its search words", all(w in head for w in words))

    def marked(key: str) -> set[str]:
        return {n for n, t in tools.items()
                if t.model_dump(by_alias=True).get("_meta", {}) and t.meta.get(key) is True}

    check("only the two hot tools load upfront",
          marked("anthropic/alwaysLoad") == {"search_memory", "store_memory"})
    check("only deleting and applying a proposal always ask the user",
          marked("anthropic/requiresUserInteraction") == {"delete_memory", "apply_proposal"})


# --------------------------------------------------------------- result size
def test_results(server) -> None:
    from memory_mcp.search import SearchResult

    d = _hit("x").to_dict()
    check("code hit drops bookkeeping",
          set(d) == {"location", "symbol", "rerank", "symbol_type", "content"}, str(sorted(d)))
    check("fusion score only without a rerank", "score" in _hit("x", rerank=None).to_dict())
    mem = SearchResult(id="0f" * 16, score=0.5, project="my-app", source_path="memory/fix/x",
                       start_line=None, end_line=None, content="c", symbol=None,
                       extra={"memory_type": "fix", "title": "T", "status": "active",
                              "created_at": "2026-10-01T10:00:00+00:00",
                              "updated_at": "2026-10-01T10:00:09+00:00",
                              "rerank": 0.9, "SUSPECT": "changed"}).to_dict()
    check("memory hit keeps id, title and trust labels",
          mem["id"] == "0f" * 16 and mem["title"] == "T" and "SUSPECT" in mem)
    check("memory hit drops the obvious", not {"status", "updated_at", "location"} & set(mem)
          and mem["created_at"] == "2026-10-01", str(mem))
    check("labels come before the body", list(mem)[-1] == "content")

    body = "\n".join(f"line {i} of the body" for i in range(230))  # ~5,000 chars
    out = json.loads(server._results([_hit(body) for _ in range(8)], "code"))
    whole = ["content" in r for r in out["results"]]
    check("best hits whole, the tail as excerpts", whole == [True, True] + [False] * 6, str(whole))
    check("a cut result says how to get the rest", "get_symbol" in out["note"], out["note"])
    check("excerpts are short and keep lines",
          all(len(r["excerpt"]) <= 410 and "\n" in r["excerpt"] for r in out["results"][2:]))
    check("nothing cut, no note: a plain list",
          isinstance(json.loads(server._results([_hit("short")] * 3, "code")), list))
    out = json.loads(server._results([_hit(body), _hit(body, rerank=0.05), _hit(body)], "docs"))
    check("a weak hit does not spend the budget",
          ["content" in r for r in out["results"]] == [True, False, True])
    out = json.loads(server._results([_hit(body, rerank=0.1)], "memory"))
    check("the top hit is whole even when weak", isinstance(out, list) and "content" in out[0])
    out = json.loads(server._results([_hit(body)] * 2, "memory", "concise"))
    check("concise is excerpts only", not any("content" in r for r in out["results"])
          and "get_memory" in out["note"])
    worst = server._results([_hit(body * 4, SUSPECT="s" * 200)] + [_hit(body)] * 24, "code")
    check("worst case stays under the 50,000-char spill", len(worst) < 50_000, str(len(worst)))
    check("a sync note is kept beside the cut note",
          json.loads(server._results([_hit(body)] * 5, "code", note="Re-synced."))["note"]
          .startswith("Re-synced. Hits"))


# ------------------------------------------------------------ argument handling
def test_arguments(server) -> None:
    check("a list of steps becomes text", server._text(["a", "b"]) == "1. a\n2. b")
    check("numbers and None pass", server._text(30) == "30" and server._text(None) is None)

    saved: dict = {}

    class _Store:
        def list_memories(self, **_kw):
            return []

        def store(self, **kw):
            saved.update(kw)
            return type("M", (), {"id": "x"})()

    real, server.memory_store = server.memory_store, _Store()
    try:
        asyncio.run(server.app.call_tool("save_session", {
            "project": "my-app", "summary": "Did things.", "next_steps": ["ship", "rest"],
            "files": "src/a.py, src/b.py"}))
        check("save_session takes a list of steps and a string of files",
              "NEXT STEPS:\n1. ship\n2. rest" in saved["content"]
              and saved["content"].endswith("FIRST:\n- src/a.py\n- src/b.py"), str(saved))
    finally:
        server.memory_store = real

    before = os.environ.pop("CLAUDE_PROJECT_DIR", None)
    try:
        check("find_project without a path asks for one",
              server.find_project().startswith("REJECTED"))
        os.environ["CLAUDE_PROJECT_DIR"] = tempfile.gettempdir()
        check("find_project defaults to CLAUDE_PROJECT_DIR",
              str(Path(tempfile.gettempdir()).resolve()) in server.find_project())
        os.environ["CLAUDE_PROJECT_DIR"] = str(ROOT / "docs")
        check("... and resolves a folder inside a project",
              '"project":"my-app"' in server.find_project())
    finally:
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
        if before is not None:
            os.environ["CLAUDE_PROJECT_DIR"] = before


# ------------------------------------------------------------------ index lock
def test_lock() -> None:
    from indexer import lockfile

    real = lockfile.LOCK_PATH
    with tempfile.TemporaryDirectory() as tmp:
        lockfile.LOCK_PATH = Path(tmp) / ".index.lock"
        try:
            # What a client closing mid-sync does: stdin ends, the process
            # exits, and the daemon thread holding the lock never releases it.
            holder = subprocess.Popen(
                [sys.executable, "-c",
                 "import sys, threading, time, pathlib\n"
                 "from indexer import lockfile\n"
                 "lockfile.LOCK_PATH = pathlib.Path(sys.argv[1])\n"
                 "def hold():\n"
                 "    with lockfile.index_lock() as ok:\n"
                 "        print(ok, flush=True); time.sleep(60)\n"
                 "threading.Thread(target=hold, daemon=True).start()\n"
                 "sys.stdin.read()\n", str(lockfile.LOCK_PATH)],
                cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            check("holder took the lock", holder.stdout.readline().strip() == "True")
            with lockfile.index_lock() as ok:
                check("a living holder keeps it", not ok)
            holder.stdin.close()
            holder.wait(timeout=10)
            check("a closed session leaves the lock behind", lockfile.LOCK_PATH.exists())
            with lockfile.index_lock() as ok:
                check("the next session takes it at once", ok)
            check("and releases it", not lockfile.LOCK_PATH.exists())
            holder.stdout.close()

            lockfile.LOCK_PATH.write_text("")  # created, pid not written yet
            with lockfile.index_lock() as ok:
                check("a lock without a pid is not stolen", not ok)
            lockfile.LOCK_PATH.write_text(str(os.getpid()))
            with lockfile.index_lock() as ok:
                check("our own live pid is not stolen", not ok)

            from scripts.scheduled import _take_worker

            worker = Path(tmp) / ".sync-worker"
            check("a sync worker takes its lock", _take_worker(worker))
            check("a living worker keeps it", not _take_worker(worker))
            worker.write_text(str(holder.pid))
            check("a dead worker's lock is taken at once", _take_worker(worker))
        finally:
            lockfile.LOCK_PATH = real


def _server(config_dir: Path):
    """The server module on a registry of its own: CI has no projects.yaml,
    and nothing here may depend on (or touch) this machine's projects."""
    import shutil

    from indexer import config

    for f in config.CONFIG_DIR.glob("*.yaml"):
        shutil.copy(f, config_dir)
    (config_dir / "projects.yaml").write_text(json.dumps({"projects": {
        "my-app": {"root": str(ROOT), "description": "Test project."},
        "an-app": {"root": str(ROOT / "tests"), "description": "Sorts first."}}}),
        encoding="utf-8")
    config.CONFIG_DIR = config_dir
    from memory_mcp import server

    return server


def test_registry_reload(server, config_dir: Path) -> None:
    registry = config_dir / "projects.yaml"
    good = registry.read_text(encoding="utf-8")

    def save(text: str, tick: int) -> None:
        registry.write_text(text, encoding="utf-8")
        os.utime(registry, (tick, tick))

    save("projects: {half: [", 1_000)
    check("a broken registry keeps the last good one",
          "my-app" in server.find_project(path=str(ROOT)))
    data = json.loads(good)
    data["projects"]["renamed"] = {**data["projects"].pop("my-app"), "aliases": ["my-app"]}
    save(json.dumps(data), 2_000)
    check("a change by another process is picked up",
          json.loads(server.find_project(path=str(ROOT)))["project"] == "renamed")
    check("the former name still reaches the project",
          "REJECTED" not in server.list_claims(project="my-app"))


def test_bad_dependencies() -> None:
    """One wrong path must not cost the agent the whole memory again."""
    from types import SimpleNamespace

    from memory_mcp.memories import MemoryStore

    store = MemoryStore.__new__(MemoryStore)
    store.cfg = SimpleNamespace(projects={"my-app": SimpleNamespace(root=ROOT)})

    def deps(*refs: str) -> dict:
        return store._validate_extra("my-app", "design", "x", list(refs), None, None, None, None)

    got = deps("tests/test_tools.py", "tests/nope.py", "../../etc/passwd",
               "tests/test_tools.py::no_such_symbol", "tests/test_tools.py::check")
    check("good paths tracked", [d["ref"] for d in got["depends_on"]] == [
        "tests/test_tools.py", "tests/test_tools.py", "tests/test_tools.py::check"], str(got))
    check("each bad one reported", len(got["ignored_depends_on"]) == 3)
    check("paths outside the project never recorded",
          got["depends_paths"] == ["tests/test_tools.py"])
    check("all bad: stored without dependencies", "depends_on" not in deps("nope.py"))


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        server = _server(Path(tmp))
        print("\ntool surface")
        test_surface(server)
        print("results")
        test_results(server)
        print("arguments")
        test_arguments(server)
        print("registry")
        test_registry_reload(server, Path(tmp))
    print("dependencies")
    test_bad_dependencies()
    print("index lock")
    test_lock()
    print(f"\n{'FAILED: ' + ', '.join(failures) if failures else 'All checks passed.'}\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
