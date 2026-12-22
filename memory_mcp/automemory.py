"""Claude Code's own notes ("auto memory"), searchable next to rememory's.

Claude Code writes notes for itself, per repository, in
<config dir>/projects/<slug>/memory/: a MEMORY.md index plus one topic file per
note (code.claude.com/docs/en/memory). They hold what rememory does not -- user
preferences, feedback, project background -- so without this an agent has two
places to look. This module reads them; it never writes there.

Why in process, not in Qdrant
-----------------------------
A repository has tens of notes, a few dozen KB. Kept in this process, keyed by
file mtime, they need no extra Qdrant query, no purge rules, and no stored copy
that can go stale or be mistaken for an irreplaceable memory. The files stay
the single source of truth; a search re-reads only the ones that changed.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from indexer.redact import redact
from indexer.sparse import build_sparse_vector

from .search import SearchResult

MAX_FILE_BYTES = 256_000
CHUNK_CHARS = 1800
CANDIDATES = 3        # notes the reranker scores per search
MAX_NOTES = 2         # notes one search may return
MIN_SCORE = 0.1       # rerank score; "related but not answering" lands near 0.02
LABEL = "Claude Code auto-memory note (read-only; the whole note is the file at `location`)"

_FIELD_RE = re.compile(r"^\s*(name|description|type|modified):\s*(.+?)\s*$", re.M)
_INDEX_LINK_RE = re.compile(r"\]\(([^)\s]+\.md)\)")

# path -> ((mtime_ns, size), chunks). A chunk's vector is filled in on first use.
_CACHE: dict[Path, tuple[tuple[int, int], list[dict]]] = {}


# --------------------------------------------------------------------- where
def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _setting(path: Path, key: str):
    try:
        return json.loads(path.read_text(encoding="utf-8")).get(key)
    except (OSError, ValueError, AttributeError):
        return None


def _main_root(root: Path) -> Path:
    """The repository's main checkout. Claude Code keys notes on it, so every
    worktree and subdirectory shares one folder. Read from the .git files: this
    runs on each search, and a git process would cost more than the search."""
    if not root.is_dir():
        return root  # a former root: its .git moved away with it
    for d in (root, *root.parents):
        git = d / ".git"
        if git.is_dir():
            return d
        if git.is_file():
            try:
                link = git.read_text(encoding="utf-8").partition("gitdir:")[2].strip()
                gitdir = (d / link).resolve()
                common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip())
                return common.resolve().parent
            except OSError:
                return d  # a submodule: its own repository, no commondir file
    return root


def _slug_dir(path: Path) -> Path:
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(path))
    projects = config_dir() / "projects"
    if len(slug) > 200:  # Claude Code cuts it and appends a hash of the path
        return next(iter(sorted(projects.glob(slug[:200] + "-*"))), projects / slug[:200])
    return projects / slug


def note_dir(root) -> Path | None:
    """The folder with Claude Code's notes for this project, if it exists.

    autoMemoryDirectory is honoured from the user's settings only: a repository
    can ship its own, which Claude Code obeys only once the folder is trusted,
    and rememory cannot see that decision."""
    custom = _setting(config_dir() / "settings.json", "autoMemoryDirectory")
    name = os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME", "")
    if isinstance(custom, str) and custom:
        found = Path(custom).expanduser()
    elif os.environ.get("CLAUDE_CONFIG_DIR") and re.fullmatch(r"[\w-]{1,64}", name, re.A):
        found = config_dir() / "projects" / name / "memory"
    else:
        found = _slug_dir(_main_root(Path(root))) / "memory"
    return found if found.is_dir() else None


def _project_notes(project) -> list[dict]:
    """Notes of a project, including those written before its folder moved:
    Claude Code starts an empty folder for the new path and leaves the old one
    behind. Where both have a file, the current folder's copy wins."""
    chunks: dict[str, list[dict]] = {}
    folders = [note_dir(r) for r in (project.root, *getattr(project, "former_roots", ()))]
    for folder in dict.fromkeys(f for f in folders if f):
        for name, found in _notes(folder).items():
            chunks.setdefault(name, found)
    return [c for found in chunks.values() for c in found]


# ---------------------------------------------------------------------- read
def _split(text: str) -> list[tuple[int, str]]:
    """(offset of first line, text) pieces of at most ~CHUNK_CHARS, cut at
    blank lines where possible. Most notes are one piece."""
    out: list[tuple[int, str]] = []
    start, size, buf = 0, 0, []
    for i, line in enumerate(text.split("\n")):
        full = size + len(line) > CHUNK_CHARS
        if buf and (full or (not line.strip() and size > CHUNK_CHARS * 0.7)):
            out.append((start, "\n".join(buf)))
            start, size, buf = i, 0, []
        buf.append(line)
        size += len(line) + 1
    out.append((start, "\n".join(buf)))
    # Without the blank lines around a piece, so its line numbers are exact.
    return [(at + len(t) - len(t.lstrip("\n")), t.strip("\n")) for at, t in out if t.strip()]


def _parse(path: Path) -> list[dict]:
    raw = path.read_bytes()[:MAX_FILE_BYTES].decode("utf-8", "replace").replace("\r\n", "\n")
    text, _ = redact(raw)
    meta, body, first = {}, text, 1
    if text.startswith("---\n") and (end := text.find("\n---", 4)) != -1:
        # Not a YAML parse: a description with a colon in it is common here and
        # invalid YAML, and four flat fields are all that is needed.
        meta = {k: v.strip("\"'") for k, v in _FIELD_RE.findall(text[4:end])}
        cut = text.find("\n", end + 1)
        body = text[cut + 1:] if cut != -1 else ""
        first = text[: cut + 1].count("\n") + 1 if cut != -1 else 1
    if path.name == "MEMORY.md":
        # Its one-liners repeat the topic files' own descriptions.
        body = "\n".join("" if any((path.parent / f).is_file()
                                   for f in _INDEX_LINK_RE.findall(ln)) else ln
                         for ln in body.split("\n"))
        if len(re.sub(r"(?m)^#.*$|\s", "", body)) < 40:
            return []
    head = meta.get("description", "")
    chunks = []
    for at, piece in _split(body) or ([(0, "")] if head else []):
        chunks.append({
            "path": path, "text": text,
            "title": meta.get("name") or path.stem, "type": meta.get("type"),
            "modified": meta.get("modified"),
            "content": f"{head}\n\n{piece}".strip(),
            "lines": (first + at, first + at + piece.count("\n")),
        })
    return chunks


def _notes(folder: Path) -> dict[str, list[dict]]:
    """{file path inside the folder: its chunks}, re-reading only changed files."""
    out: dict[str, list[dict]] = {}
    for path in sorted(folder.rglob("*.md")):
        try:
            st = path.stat()
            key = (st.st_mtime_ns, st.st_size)
            hit = _CACHE.get(path)
            if hit is None or hit[0] != key:
                hit = _CACHE[path] = (key, _parse(path))
                for c in hit[1]:
                    c["modified"] = c["modified"] or datetime.fromtimestamp(
                        st.st_mtime, UTC).isoformat()
            out[path.relative_to(folder).as_posix()] = hit[1]
        except OSError:
            continue
    return out


# -------------------------------------------------------------------- search
def _best(searcher, query: str, chunks: list[dict]) -> list[dict]:
    """Top CANDIDATES by rank fusion of meaning and shared words, the same two
    signals (and the same model and tokenizer) the memory search uses."""
    new = [c for c in chunks if "vec" not in c]
    if new:
        vectors = searcher.embedder.embed_documents(
            [f"{c['title']}\n{c['content']}" for c in new])
        for c, v in zip(new, vectors, strict=True):
            c["vec"] = np.asarray(v, dtype=np.float32) / (np.linalg.norm(v) or 1.0)
            c["words"] = set(build_sparse_vector(f"{c['title']} {c['content']}",
                                                 searcher.cfg.sparse)[0])
    dense = np.stack([c["vec"] for c in chunks]) @ np.asarray(
        searcher.embedder.embed_query(query), dtype=np.float32)
    words = set(build_sparse_vector(query, searcher.cfg.sparse)[0])
    rarity = {w: 1 / (1 + sum(w in c["words"] for c in chunks)) for w in words}
    lexical = [sum(rarity[w] for w in words & c["words"]) for c in chunks]
    score = np.zeros(len(chunks))
    for signal in (dense, np.asarray(lexical)):
        for rank, i in enumerate(np.argsort(-signal, kind="stable")):
            if signal[i] > 0:
                score[i] += 1 / (60 + rank)
    return [{**chunks[i], "all_words": bool(words) and words <= chunks[i]["words"]}
            for i in np.argsort(-score, kind="stable")[:CANDIDATES]]


def _gone_files(root: Path, chunk: dict) -> list[str]:
    """Repo files the note names that disappeared after it was written."""
    from .memories import _missing_refs, _path_history, _tracked_files

    payload = {"title": chunk["title"], "content": chunk["text"]}
    if not _missing_refs(root, payload, None):
        return []  # the usual case, without starting git
    missing = _missing_refs(root, payload, _tracked_files(root))
    history = _path_history(root, missing)
    try:
        written = datetime.fromisoformat(chunk["modified"])
        written = written if written.tzinfo else written.replace(tzinfo=UTC)
    except ValueError:
        return missing
    return [m for m in missing
            if not (when := history.get(m, (None, None))[0]) or when > written]


def _result(name: str, chunk: dict) -> SearchResult:
    from .briefing import _age_days

    extra = {"title": chunk["title"], "source": LABEL, "note_type": chunk["type"],
             "age_days": _age_days(chunk["modified"], datetime.now(UTC))}
    return SearchResult(
        id=f"claude-note:{chunk['path'].stem}", score=0.0, project=name,
        source_path=str(chunk["path"]), start_line=chunk["lines"][0],
        end_line=chunk["lines"][1], content=chunk["content"], symbol=None,
        extra={k: v for k, v in extra.items() if v is not None})


def add_notes(searcher, results: list, query: str, project: str | None, limit: int,
              memory_type: str | None = None) -> list:
    """`results` with up to MAX_NOTES of Claude Code's notes merged in by rerank
    score. Unchanged when there are no notes, when the caller asked for one kind
    of memory, or when anything here fails."""
    if memory_type:
        return results
    try:
        return _add_notes(searcher, results, query, project, limit)
    except Exception as exc:
        print(f"claude notes skipped: {type(exc).__name__}: {exc}", file=sys.stderr)
        return results


def _add_notes(searcher, results: list, query: str, project: str | None, limit: int) -> list:
    owner: dict[Path, str] = {}  # projects can share a folder (autoMemoryDirectory)
    chunks = []
    for name in [project] if project else searcher.cfg.projects:
        mine = [c for c in _project_notes(searcher.cfg.projects[name]) if c["path"] not in owner]
        owner.update((c["path"], name) for c in mine)
        chunks += mine
    if not chunks:
        return results
    best = _best(searcher, query, chunks)
    found = [_result(owner[c["path"]], c) for c in best]
    if len(results) < 2 or any("rerank" in r.extra for r in results):
        # The reranker leaves a list of one unscored, so a lone memory gets its
        # score here, and a lone note borrows a memory as the second entry.
        lone = 1 in (len(found), len(results))
        searcher.reranker.rerank(query, found + results[:1] if lone else found)
    if any("rerank" in r.extra for r in found):
        picked = [i for i, r in enumerate(found) if r.extra.get("rerank", 0) >= MIN_SCORE]
        picked.sort(key=lambda i: -found[i].extra["rerank"])
    else:
        # Nothing to compare by: only a note with every word of the query, last.
        picked = [i for i, c in enumerate(best) if c["all_words"]][:1]
    seen: set[Path] = set()
    out = list(results)
    for i in picked:
        note, path = found[i], best[i]["path"]
        if path in seen or len(seen) == MAX_NOTES:
            continue
        seen.add(path)
        score = note.extra.get("rerank")
        if score is None:
            out = out[:limit - 1] + [note]
            break
        # After the last result that scores at least as high, so the order the
        # memory search chose (recency, recipes first) stays as it is.
        at = max((k + 1 for k, r in enumerate(out) if r.extra.get("rerank", 0) >= score),
                 default=0)
        out.insert(at, note)
    out = out[:limit]
    for i, r in enumerate(found):
        if any(r is o for o in out):
            root = Path(searcher.cfg.projects[r.project].root)
            if gone := _gone_files(root, best[i]):
                r.extra["stale"] = "names files that no longer exist: " + ", ".join(gone[:4])
    return out
