"""Service-free tests for Claude Code's notes in search_memory (memory_mcp/
automemory.py) and for the briefing's byte-for-byte stability.

Needs NO Qdrant, NO Ollama, NO Docker (git must be on PATH):

    uv run tests/test_automemory.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from indexer.config import SparseConfig  # noqa: E402
from memory_mcp import automemory, briefing  # noqa: E402
from memory_mcp.search import SearchResult  # noqa: E402

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}{f' -- {detail}' if detail else ''}")
    if not condition:
        failures.append(label)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _note(name: str, desc: str, body: str, modified: str = "2026-01-01T00:00:00.000Z") -> str:
    return (f"---\nname: {name}\ndescription: {desc}\nmetadata:\n  type: feedback\n"
            f"  modified: {modified}\n---\n\n{body}\n")


class _Embedder:
    """One dimension per topic word, so 'meaning' is predictable."""

    TOPICS = ("tabs", "deploy", "invoice")

    def __init__(self) -> None:
        self.documents = 0

    def _vec(self, text: str) -> list[float]:
        return [1.0 if t in text.lower() else 0.01 for t in self.TOPICS]

    def embed_documents(self, texts):
        self.documents += len(texts)
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


class _Reranker:
    """Scores 0.9 when a query topic is in the text; like the real one, it
    leaves lists shorter than two alone."""

    on = True

    def rerank(self, query, results, pool_size=None):
        if self.on and len(results) > 1:
            topics = [t for t in _Embedder.TOPICS if t in query.lower()]
            for r in results:
                r.extra["rerank"] = 0.9 if any(t in r.content.lower() for t in topics) else 0.01
        return results


def _searcher(**projects):
    sparse = SparseConfig(enabled=True, split_identifiers=True, min_token_len=2,
                          max_tokens_per_chunk=256)
    return SimpleNamespace(cfg=SimpleNamespace(projects=projects, sparse=sparse),
                           embedder=_Embedder(), reranker=_Reranker())


def _memory(i: int, score: float | None) -> SearchResult:
    extra = {} if score is None else {"rerank": score}
    return SearchResult(id=f"m{i}", score=0.5, project="my-app", source_path="memory",
                        start_line=None, end_line=None, content="a memory", symbol=None,
                        extra=extra)


def _folder(config: Path, root: Path) -> Path:
    return config / "projects" / automemory._slug_dir(root).name / "memory"


def test_folders(tmp: Path, config: Path) -> None:
    slug = automemory._slug_dir(Path("/srv/my-app/.claude/worktrees/a_b")).name
    check("slug: every non-alphanumeric becomes a dash",
          slug == "-srv-my-app--claude-worktrees-a-b", slug)
    long = "x" * 210
    cut = config / "projects" / ("-" + "x" * 199 + "-1a2b3c")
    cut.mkdir(parents=True)
    check("slug over 200 chars finds the hashed folder",
          automemory._slug_dir(Path("/" + long)) == cut)

    repo, tree = tmp / "my-app", tmp / "tree"
    (repo / "apps").mkdir(parents=True)
    _git(tmp, "init", "-q", str(repo))
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    _git(repo, "worktree", "add", "-q", str(tree))
    check("no folder, no notes", automemory.note_dir(repo) is None)
    folder = _folder(config, repo)
    folder.mkdir(parents=True)
    check("repo, subdirectory and worktree share one folder",
          automemory.note_dir(repo) == automemory.note_dir(repo / "apps")
          == automemory.note_dir(tree) == folder)

    custom = tmp / "elsewhere"
    custom.mkdir()
    setting = json.dumps({"autoMemoryDirectory": str(custom)})
    _write(config / "settings.json", setting)
    check("autoMemoryDirectory from user settings", automemory.note_dir(repo) == custom)
    (config / "settings.json").unlink()
    _write(repo / ".claude" / "settings.json", setting)
    check("a repository's own autoMemoryDirectory is ignored",
          automemory.note_dir(repo) == folder)
    os.environ["CLAUDE_CODE_PROJECT_DIR_NAME"] = "work"
    (config / "projects" / "work" / "memory").mkdir(parents=True)
    check("CLAUDE_CODE_PROJECT_DIR_NAME", automemory.note_dir(repo).parent.name == "work")
    del os.environ["CLAUDE_CODE_PROJECT_DIR_NAME"]


def test_search(tmp: Path, config: Path) -> None:
    repo = tmp / "my-app"
    _write(repo / "src" / "old.py", "x = 1\n")
    _write(repo / "src" / "kept.py", "x = 1\n")
    _git(repo, "add", "src")
    _git(repo, "commit", "-q", "-m", "files")
    folder = _folder(config, repo)
    fake_key = "ghp_" + "a" * 36
    _write(folder / "MEMORY.md", "# Memory\n\n- [Tabs](tabs.md) - tabs again\n")
    _write(folder / "tabs.md", _note("tabs", "Style: use tabs", f"Use tabs. Key {fake_key}. "
                                     f"See src/old.py and src/kept.py."))
    _write(folder / "deploy.md", _note("deploy", "How to deploy", "Deploy on Fridays."))
    s = _searcher(**{"my-app": SimpleNamespace(root=repo)})
    memories = [_memory(1, 0.95), _memory(2, 0.4), _memory(3, 0.2)]

    def run(query, results=memories, limit=6, **kw):
        return automemory.add_notes(s, results, query, kw.pop("project", "my-app"), limit, **kw)

    out = run("do we use tabs")
    check("a note lands where its score puts it",
          [r.id for r in out] == ["m1", "claude-note:tabs", "m2", "m3"], str([r.id for r in out]))
    note = out[1].to_dict()
    check("note is labelled: source, type, age, file and lines",
          note["source"] == automemory.LABEL and note["note_type"] == "feedback"
          and note["age_days"] > 0 and note["location"] == f"{folder / 'tabs.md'}:9-9",
          note["location"])
    check("secrets are redacted", fake_key not in note["content"]
          and "[REDACTED]" in note["content"])
    check("no label while the files exist", "stale" not in note)
    check("the index is not repeated as a note",
          not any("MEMORY" in c["path"].name for c in automemory._project_notes(
              s.cfg.projects["my-app"])))
    check("the limit holds", len(run("do we use tabs", limit=2)) == 2)
    check("an unrelated query is left alone", run("invoice totals") == memories)
    check("memory_type asks for memories only", run("tabs", memory_type="fix") is memories)
    check("no project searches all of them",
          "claude-note:tabs" in [r.id for r in run("do we use tabs", project=None)])

    lone = run("do we use tabs", results=[_memory(1, None)])
    check("a lone unscored memory is compared too", lone[0].id == "claude-note:tabs")
    check("notes alone still answer", [r.id for r in run("do we use tabs", results=[])]
          == ["claude-note:tabs"])
    s.reranker.on = False
    unscored = [_memory(i, None) for i in range(6)]
    check("without scores: only a note with every query word, last",
          [r.id for r in run("tabs style", results=unscored)][-1] == "claude-note:tabs"
          and run("tabs elsewhere", results=unscored) == unscored)
    s.reranker.on = True

    embedded = s.embedder.documents
    run("do we use tabs")
    check("unchanged notes are not embedded again", s.embedder.documents == embedded)
    _write(folder / "deploy.md", _note("deploy", "How to deploy", "Deploy on Mondays, please."))
    check("an edited note is picked up",
          "Mondays" in run("when do we deploy")[1].content
          and s.embedder.documents == embedded + 1)

    (repo / "src" / "old.py").unlink()
    _git(repo, "commit", "-qam", "drop old")
    stale = run("do we use tabs")[1].extra.get("stale", "")
    check("a note naming a deleted file is labelled",
          "src/old.py" in stale and "kept.py" not in stale, stale)
    later = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    _write(folder / "tabs.md", _note("tabs", "Style: use tabs", "Tabs, as in src/old.py.", later))
    check("not when it was written after the deletion",
          "stale" not in run("do we use tabs")[1].extra)

    # The project moved: the old path is gone, its notes folder is not.
    gone = tmp / "old-home"
    before = _folder(config, gone)
    _write(before / "tabs.md", _note("tabs", "Style: use tabs", "OLD tabs."))
    _write(before / "invoice.md", _note("invoice", "Invoice rules", "Invoice monthly."))
    s.cfg.projects["my-app"].former_roots = (gone,)
    check("notes from before a move are found",
          run("invoice rules")[1].id == "claude-note:invoice")
    tabs = [r for r in run("do we use tabs") if r.id == "claude-note:tabs"]
    check("the current folder's copy of a note wins",
          len(tabs) == 1 and "OLD" not in tabs[0].content)

    s.embedder = None
    _write(folder / "deploy.md", _note("deploy", "How to deploy", "Changed again."))
    check("a failure leaves the memory results alone", run("deploy") is memories)

    big = folder / "big.md"
    _write(big, _note("big", "Long", "\n\n".join(f"Paragraph {i} " + "word " * 60
                                                 for i in range(20))))
    chunks = automemory._parse(big)
    lines = big.read_text(encoding="utf-8").splitlines()
    check("a long note is split with correct line numbers", len(chunks) > 2 and all(
        c["content"].endswith("\n".join(lines[c["lines"][0] - 1: c["lines"][1]]).strip())
        for c in chunks), str(len(chunks)))


def test_briefing_is_stable() -> None:
    memories = [{"id": f"{i:032d}", "memory_type": kind, "status": "active",
                 "title": f"{kind} {i}", "created_at": "2026-10-15T10:00:00+00:00",
                 "updated_at": None, "content": "Because reasons. " * 30}
                for i, kind in enumerate(["session"] + ["decision"] * 14 + ["recipe"] * 4)]
    cfg = SimpleNamespace(projects={"my-app": SimpleNamespace(
        description="A test project.", root=Path(tempfile.gettempdir()))})

    def build(now: datetime, order=1, **kw) -> str:
        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        real, briefing.datetime = briefing.datetime, _Clock
        lag = briefing.last_commit_time, briefing.last_indexed
        briefing.last_commit_time = lambda _root: now.isoformat()
        briefing.last_indexed = lambda *_a: "2026-10-01T00:00:00+00:00"
        try:
            store = SimpleNamespace(list_memories=lambda **_k: memories[::order])
            return briefing.build_briefing(cfg, None, store, "my-app", max_chars=4500, **kw)
        finally:
            briefing.datetime = real
            briefing.last_commit_time, briefing.last_indexed = lag

    def live(minutes: int) -> dict:
        return {"claims": [{"agent": "a1", "path": "x.py", "minutes_left": minutes, "note": ""}],
                "review": [{"id": "r" * 32, "title": "Old note",
                            "reason": f"deployment note is {minutes} days old"}],
                "facts": {"id_sequences": {"D": {"next_free": 7}}},
                "notices": ["3 proposals wait for review."]}

    t0 = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
    first = build(t0, **live(50))
    check("same state, later time and other tie order: same bytes",
          first == build(t0 + timedelta(days=3, minutes=7), order=-1, **live(47)))
    quiet = build(t0)
    prefix = quiet[: quiet.index("## Right now")]
    check("claims, notices, review and ids only change the end", first.startswith(prefix))
    tail = first[len(prefix):]
    check("the live section holds them all", all(
        x in tail for x in ("Next D number: 7", "behind the latest commit", "3 proposals",
                            "Claimed by a1", "never re-confirmed")), tail)
    crowded = live(1)
    crowded["claims"] = [{"agent": "a", "path": "p/" * 60, "minutes_left": 1, "note": "n" * 300}
                         for _ in range(9)]
    check("the budget holds when the live section is crowded",
          len(build(t0, **crowded)) <= 4500)


def main() -> int:
    saved = os.environ.get("CLAUDE_CONFIG_DIR")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base = Path(tmp).resolve()
        os.environ["CLAUDE_CONFIG_DIR"] = str(base / "config")
        try:
            test_folders(base, base / "config")
            test_search(base, base / "config")
        finally:
            os.environ.pop("CLAUDE_CONFIG_DIR")
            if saved is not None:
                os.environ["CLAUDE_CONFIG_DIR"] = saved
    test_briefing_is_stable()
    print(f"\n{len(failures)} failure(s)" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
