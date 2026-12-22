"""The consolidation ("dreaming") pass: find memories that no longer earn their
place, queue what should happen to them, and change nothing until a person says so.

    candidates -> the calling Claude judges -> proposals (SQLite) -> user approves -> apply

Three rules shape it:

* No model calls here. rememory finds groups worth a look with arithmetic over
  what is already stored; the Claude in the conversation is the judge.
* A judgement is remembered by the TEXT of the memories it covered, so a settled
  group stays settled until one of them is rewritten. Without that, every pass
  over a large project would re-read the same top candidates.
* Applying goes through MemoryStore, so old versions survive in the supersede
  chain. A proposal refuses to run if a memory changed after it was written: the
  person approved a change to a text that no longer exists.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from qdrant_client import models

from . import localdb
from .memories import (
    _GONE_RE,
    _PATH_RE,
    COLLECTION,
    MemoryError,
    MemoryStore,
    _said_gone,
    _same_series,
    dependency_hash,
)

ACTIONS = ("merge", "update", "retire", "confirm", "keep")
OPEN = ("pending", "applying")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    n          INTEGER PRIMARY KEY AUTOINCREMENT,
    slug       TEXT NOT NULL,
    project    TEXT NOT NULL,
    action     TEXT NOT NULL,
    memory_ids TEXT NOT NULL,
    seen       TEXT NOT NULL,
    scope      TEXT NOT NULL DEFAULT '',
    replaced_by TEXT,
    title      TEXT,
    content    TEXT,
    reason     TEXT NOT NULL,
    status     TEXT NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    result     TEXT,
    created_at REAL NOT NULL,
    lease_until REAL NOT NULL DEFAULT 0,
    decided_at REAL
);
CREATE INDEX IF NOT EXISTS proposals_by_project ON proposals (project, status);
"""
# seen: {memory id: [version of its text, verified_at]} for every memory the
# judge had in view, not only the ones the action touches.


@contextmanager
def _db(path: Path | None = None):
    with localdb.connect(path) as conn:
        conn.executescript(_SCHEMA)
        conn.row_factory = sqlite3.Row
        yield conn


def version(payload: dict) -> str:
    """Identity of what a memory SAYS. Not updated_at: tag edits and staleness
    flags move that without changing anything that was judged."""
    text = f"{payload.get('title')}\n{payload.get('content')}"
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def _stamp(payload: dict) -> list:
    return [version(payload), payload.get("verified_at")]


# --------------------------------------------------------------- the finder
# Raw cosine is a poor judge inside one project: a few hub memories (a vendor's
# weekly emails) sit close to everything. Two corrections make the ranking
# usable: closeness is measured against each memory's own usual closeness, and
# the pair must share RARE words, not merely the project's vocabulary.
NEIGHBOURS = 8
PAIR_SCORE = 0.46         # below this, more than half were merely on the same topic
CLUSTER_SCORE = 0.36      # weaker links may only extend a group
MAX_GROUP = 6
MAX_GROUP_CHARS = 9000    # the merged page must fit in one memory (8000)
NAMES_MIN_AGE_DAYS = 14   # younger ones may name code still on another branch
BATCH_CHARS = 16000       # excerpts in one consolidation_candidates answer

_WORD_RE = re.compile(r"[a-z_][a-z0-9_]{2,}|[a-z]+-\d+")
# Names only code has: snake_case, camelCase, PascalCase, UPPER_CASE.
_NAME_RE = re.compile(
    r"(?<![\w./-])(?:[a-z][a-z0-9]*_[a-z0-9_]+|[a-z]+(?:[A-Z][a-z0-9]+)+"
    r"|(?:[A-Z][a-z0-9]+){2,}|[A-Z][A-Z0-9]+_[A-Z0-9_]+)(?![\w/-]|\.\w)")
_MEMORY_ID = r"[0-9a-f]{8}(?:-[0-9a-f-]{27})?"
# Active voice only: "superseded by memory X" is a note already corrected.
_CORRECTS_RE = re.compile(
    r"\b(?:supersedes|corrects|correction\s+(?:of|to)|amends|replaces|reverses|overturns|"
    r"overrides|updates|contradicts|outdates|obsoletes)\b"
    rf"([^\n]{{0,100}}?\b{_MEMORY_ID}\b(?:\s*(?:,|and|&|/)\s*{_MEMORY_ID}\b)*)", re.I)
_CODE_EXT = frozenset((
    "py", "pyi", "js", "jsx", "ts", "tsx", "mjs", "cjs", "vue", "svelte", "go", "rs", "java",
    "kt", "cs", "rb", "php", "swift", "c", "h", "cc", "cpp", "hpp", "sql", "sh", "ps1", "yml",
    "yaml", "toml", "json", "css", "scss", "html"))


def _scroll_active(store: MemoryStore, project: str) -> dict[str, dict]:
    out, offset = {}, None
    while True:
        page, offset = store.client.scroll(
            collection_name=COLLECTION, scroll_filter=_active(project), limit=2000,
            offset=offset, with_payload=True, with_vectors=False)
        out.update((str(p.id), p.payload or {}) for p in page)
        if offset is None:
            return out


def _active(project: str) -> models.Filter:
    def is_(key: str, value: str) -> models.FieldCondition:
        return models.FieldCondition(key=key, match=models.MatchValue(value=value))

    return models.Filter(must=[is_("project", project), is_("status", "active")],
                         must_not=[is_("memory_type", "session")])


def _similar_pairs(store: MemoryStore, project: str) -> dict[tuple[str, str], float]:
    """Each memory's nearest neighbours, computed inside Qdrant from the stored
    vectors: nothing is re-embedded and no vectors cross the wire."""
    pairs = store.client.search_matrix_pairs(
        collection_name=COLLECTION, query_filter=_active(project), sample=20000,
        limit=NEIGHBOURS, using="dense").pairs
    return {tuple(sorted((str(p.a), str(p.b)))): p.score for p in pairs}


def _score_pairs(mems: dict[str, dict], sims: dict) -> dict[tuple[str, str], float]:
    words = {i: set(_WORD_RE.findall(f"{p.get('title')} {p.get('content')}".lower()))
             for i, p in mems.items()}
    df = Counter(w for ws in words.values() for w in ws)
    weight = {w: math.log((len(mems) + 1) / c) ** 2 for w, c in df.items()}
    norm = {i: math.sqrt(sum(weight[w] for w in ws)) or 1.0 for i, ws in words.items()}
    near = defaultdict(list)
    for (a, b), s in sims.items():
        near[a].append(s)
        near[b].append(s)
    usual = {i: sum(sorted(v)[-6:]) / min(6, len(v)) for i, v in near.items()}
    out = {}
    for (a, b), s in sims.items():
        if a not in mems or b not in mems or _same_series(mems[a].get("title") or "",
                                                          mems[b].get("title") or ""):
            continue
        shared = sum(weight[w] for w in words[a] & words[b]) / (norm[a] * norm[b])
        out[a, b] = shared + 2 * s - usual[a] - usual[b]
    return out


def _corrections(mems: dict[str, dict]) -> dict[str, tuple[str, str]]:
    """{older id: (newer id, the sentence)} where a newer memory names the older
    one by id and says it corrects or replaces something in it."""
    by_short = {i[:8]: i for i in mems}
    out: dict[str, tuple[str, str]] = {}
    for i, p in mems.items():
        text = f"{p.get('title')}\n{p.get('content')}"
        for m in _CORRECTS_RE.finditer(text):
            for ref in re.findall(rf"\b{_MEMORY_ID}\b", m.group(1)):
                old = by_short.get(ref[:8])
                if (old and old != i and _when(mems[old]) < _when(p)
                        and (mems[old].get("verified_at") or "") < _when(p)):
                    out[old] = (i, " ".join(text[max(0, m.start() - 60):m.end() + 80].split()))
    return out


def _when(payload: dict) -> str:
    return payload.get("created_at") or ""


def _git(root, *args: str) -> str:
    quiet = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=30,
                           check=False, stdin=subprocess.DEVNULL, **quiet)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def _code_now(root) -> tuple[dict[str, str], set[str]]:
    """({deleted file: when}, every longer word in today's tracked code)."""
    if root is None:
        return {}, set()
    tracked = [f for f in _git(root, "ls-files", "-z").split("\0") if f]

    def words(rel: str) -> set[bytes]:
        try:
            path = Path(root) / rel
            return set() if path.stat().st_size > 2_000_000 else \
                set(re.findall(rb"\w{8,}", path.read_bytes()))
        except OSError:
            return set()

    found: set[bytes] = set()
    with ThreadPoolExecutor(8) as pool:
        log = pool.submit(_git, root, "-c", "core.quotepath=off", "log", "-M", "--diff-filter=D",
                          "--name-only", "--format=@@%cI")
        for ws in pool.map(words, [f for f in tracked if f.rpartition(".")[2] in _CODE_EXT]):
            found |= ws
    gone, when, present = {}, "", set(tracked)
    for line in log.result().splitlines():
        if line.startswith("@@"):
            when = line[2:]
        elif line and line not in present:
            gone.setdefault(line, when)
    return gone, {w.decode("utf-8", "replace") for w in found}


def _outdated(mems: dict[str, dict], gone: dict[str, str],
              names_now: set[str]) -> dict[str, tuple[float, list[str], list[str]]]:
    """{id: (strength, deleted files, vanished names)}: the code a memory
    describes is no longer there. A merely CHANGED file is not evidence enough
    (most edits leave the knowledge true); review_memories lists those."""
    if not names_now:
        return {}  # not a git checkout: absence would prove nothing
    settled = (datetime.now(UTC) - timedelta(days=NAMES_MIN_AGE_DAYS)).isoformat()
    out = {}
    for i, p in mems.items():
        text, checked = p.get("content") or "", max(_when(p), p.get("verified_at") or "")
        if _GONE_RE.search(p.get("title") or "") or checked > settled:
            continue
        paths = {f for f in {*_PATH_RE.findall(text), *(p.get("depends_paths") or [])}
                 if f.rpartition(".")[2] in _CODE_EXT}
        dead = sorted(f for f in paths if f in gone and _utc(gone[f]) > checked
                      and not _said_gone(text, f))
        names = {w for w in _NAME_RE.findall(text) if len(w) >= 8}
        lost = sorted(w for w in names - names_now if not _said_gone(text, w))
        lost_share = len(lost) / len(names) if names else 0.0
        dead_share = len(dead) / len(paths) if paths else 0.0
        # Names count only where the memory points into this repo (a vendor's API
        # fields never were in it), and a test file that merely moved is no sign.
        named_gone = paths and len(lost) >= 3 and lost_share >= 0.5
        files_gone = dead_share >= 0.5 and (lost or any("test" not in f.lower() for f in dead))
        if named_gone or files_gone:
            out[i] = (lost_share + dead_share + 0.05 * min(len(lost) + len(dead), 10), dead, lost)
    return out


def _utc(stamp: str) -> str:
    return datetime.fromisoformat(stamp).astimezone(UTC).isoformat()


def _group(scores: dict, mems: dict[str, dict]) -> list[tuple[float, list[str]]]:
    """Strong pairs, grown one memory at a time while the newcomer is linked to
    at least half the group and the merged page would still fit."""
    links = defaultdict(dict)
    for (a, b), s in scores.items():
        links[a][b] = links[b][a] = s
    used: set[str] = set()
    out = []
    for (a, b), s in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0])):
        if s < PAIR_SCORE:
            break
        if a in used or b in used:
            continue
        group = [a, b]
        while len(group) < MAX_GROUP:
            room = MAX_GROUP_CHARS - sum(len(mems[g].get("content") or "") for g in group)
            fits = []
            for c in {c for g in group for c in links[g]} - used - set(group):
                strong = [links[c][g] for g in group if links[c].get(g, 0) >= CLUSTER_SCORE]
                if 2 * len(strong) >= len(group) and len(mems[c].get("content") or "") <= room:
                    fits.append((sum(strong) / len(group), c))
            if not fits:
                break
            group.append(max(fits)[1])
        used.update(group)
        out.append((s, sorted(group, key=lambda i: _when(mems[i]))))
    return out


def _judged(rows: list[sqlite3.Row], mems: dict[str, dict]):
    """(busy ids, settled pairs, settled re-checks) from past proposals. A
    judgement counts only for memories whose text is still the one judged."""
    busy: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    rechecks: set[str] = set()
    for r in rows:
        ids = json.loads(r["memory_ids"])
        if r["status"] in OPEN:
            busy.update(ids)
        same = [i for i, (v, _) in json.loads(r["seen"]).items()
                if i in mems and version(mems[i]) == v]
        if r["scope"] != "recheck":
            pairs.update((a, b) for a in same for b in same if a < b)
        if r["scope"] != "compare" or r["action"] != "keep":
            rechecks.update(i for i in same if i in ids)
    return busy, pairs, rechecks


def find_groups(store: MemoryStore, project: str, db: Path | None = None) -> list[dict]:
    """Every group worth judging, best first, kinds interleaved."""
    with ThreadPoolExecutor(3) as pool:
        code = pool.submit(_code_now, store._root(project))
        sims = pool.submit(_similar_pairs, store, project)
        mems = _scroll_active(store, project)
        outdated, sims = _outdated(mems, *code.result()), sims.result()
    with _db(db) as conn:
        rows = conn.execute("SELECT * FROM proposals WHERE project=? AND status != 'stale'",
                            (project,)).fetchall()
    busy, settled, rechecked = _judged(rows, mems)

    def open_pair(a: str, b: str) -> bool:
        return not ({a, b} & busy) and tuple(sorted((a, b))) not in settled

    corrected: dict[str, list] = defaultdict(list)
    for old, (new, quote) in _corrections(mems).items():
        if open_pair(old, new):
            corrected[new].append((old, quote))
    replaced = [{
        "kind": "replaced", "scope": "compare",
        "ids": [*(o for o, _ in olds[:MAX_GROUP - 1]), new],
        "reason": f"{new[:8]} says it corrects the older one(s): \"{olds[0][1]}\"",
    } for new, olds in sorted(corrected.items(), key=lambda kv: _when(mems[kv[0]]),
                              reverse=True)]

    taken = {i for g in replaced for i in g["ids"]}
    scores = {pair: s for pair, s in _score_pairs(mems, sims).items()
              if open_pair(*pair) and not taken & set(pair)}
    duplicates, clusters = [], []
    for _, ids in _group(scores, mems):
        if len(ids) > 2:
            clusters.append({"kind": "cluster", "scope": "compare", "ids": ids, "reason":
                             f"{len(ids)} memories about one subject; one page may serve better"})
        else:
            duplicates.append({"kind": "duplicate", "scope": "compare", "ids": ids, "reason":
                               "same subject and wording; the newer may restate, finish or "
                               "contradict the older"})

    today = date.today().isoformat()
    ranked, by_site, by_file = [], defaultdict(list), defaultdict(list)
    for i, p in mems.items():
        if i not in busy | rechecked and (p.get("recheck_after") or today)[:10] < today:
            # One visit to a vendor's site settles all that was read there.
            by_site[(p.get("source_url") or i).split("/")[:3][-1]].append(i)
    dated = {i for ids in by_site.values() for i in ids}
    for ids in by_site.values():
        for start in range(0, len(ids), MAX_GROUP):
            part = ids[start:start + MAX_GROUP]
            ranked.append((1.0, {
                "kind": "recheck", "scope": "recheck", "ids": part,
                "reason": "recheck date has passed; read the source again",
                "sources": sorted({mems[i]["source_url"] for i in part
                                   if mems[i].get("source_url")})}))
    for i, (strength, dead, lost) in sorted(outdated.items(), key=lambda kv: -kv[1][0]):
        if i not in busy | rechecked | dated:
            # Memories that lost the same file are one look at the code, not several.
            by_file[dead[0] if dead else i].append((i, strength, dead, lost))
    for hits in by_file.values():
        for start in range(0, len(hits), MAX_GROUP):
            part = hits[start:start + MAX_GROUP]
            dead = sorted({f for h in part for f in h[2]})
            lost = sorted({w for h in part for w in h[3]})
            ranked.append((part[0][1], {
                "kind": "recheck", "scope": "recheck", "ids": [h[0] for h in part],
                "reason": "the code it describes is gone: " + "; ".join(
                    ([f"deleted {', '.join(dead[:4])}"] if dead else [])
                    + ([f"names found nowhere in the code: {', '.join(lost[:8])}"]
                       if lost else [])),
                "files": sorted({f for h in part for f in mems[h[0]].get("depends_paths") or []
                                 if f not in dead})[:6]}))
    rechecks = [g for _, g in sorted(ranked, key=lambda sg: -sg[0])]

    # Interleaved, so a small batch shows every kind instead of one kind's tail.
    queues = [q for q in (replaced, duplicates, rechecks, clusters) if q]
    out = [q[n] for n in range(max(map(len, queues), default=0)) for q in queues if n < len(q)]
    for g in out:
        g["mems"] = {i: mems[i] for i in g["ids"]}
    return out


def _excerpt(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit].rstrip() + " [...]"


def candidates(store: MemoryStore, project: str, limit: int, db: Path | None = None) -> dict:
    found = find_groups(store, project, db)
    batch = found[:limit]
    share = BATCH_CHARS // max(1, sum(len(g["ids"]) for g in batch))
    groups = []
    for g in batch:
        members = []
        for i in g["ids"]:
            p = g["mems"][i]
            m = {"id": i[:8], "title": p.get("title"), "type": p.get("memory_type"),
                 "created": _when(p)[:10], "text": _excerpt(p.get("content"), max(200, share))}
            if p.get("suspect"):
                m["suspect"] = _excerpt(p["suspect"], 160)
            members.append(m)
        groups.append({"group": f"{g['scope']}:{'+'.join(i[:8] for i in g['ids'])}",
                       "kind": g["kind"], "reason": g["reason"],
                       **{k: g[k] for k in ("files", "sources") if g.get(k)},
                       "members": members})
    return {"groups": groups, "not_shown": dict(Counter(g["kind"] for g in found[limit:]))}


# ------------------------------------------------------------- the proposals
def _key(row: sqlite3.Row) -> str:
    return f"{row['n']}-{row['slug']}"


def _row(conn: sqlite3.Connection, proposal_id: str) -> sqlite3.Row:
    """Only the exact id. It spells out the action and the memory, and it is
    all a permission prompt shows, so a shortened one must not work."""
    number = proposal_id.strip().partition("-")[0]
    row = conn.execute("SELECT * FROM proposals WHERE n=?",
                       (int(number) if number.isascii() and number.isdigit() else -1,)).fetchone()
    if row is None or _key(row) != proposal_id.strip():
        raise MemoryError(f"No proposal {proposal_id!r}. Copy the full id from list_proposals.")
    return row


def _load(store: MemoryStore, project: str, ids: list[str]) -> dict[str, dict]:
    out = {}
    for i in ids:
        point = store._get(i)
        p = point.payload or {}
        if p.get("project") != project:
            raise MemoryError(f"Memory {i} belongs to {p.get('project')!r}, not {project!r}.")
        if p.get("status") != "active":
            raise MemoryError(f"Memory {i} is not active; propose on the current version.")
        out[str(point.id)] = p
    return out


def propose(store: MemoryStore, project: str, action: str, memory_ids: list[str], reason: str,
            title: str | None = None, content: str | None = None,
            replaced_by: str | None = None, group: str | None = None,
            db: Path | None = None) -> dict:
    if action not in ACTIONS:
        raise MemoryError(f"action must be one of: {', '.join(ACTIONS)}")
    if len((reason or "").strip()) < 10:
        raise MemoryError("Give the reason a person needs to decide (at least 10 characters).")
    mems = _load(store, project, memory_ids)
    ids = list(mems)
    if not ids:
        raise MemoryError("memory_ids is empty.")
    if action == "merge":
        if len(ids) < 2 or not title or not content:
            raise MemoryError("merge needs two or more memory_ids, a title and the full merged "
                              "content.")
        signatures = {p["error_signature"] for p in mems.values() if p.get("error_signature")}
        if len(signatures) > 1:
            raise MemoryError("These record different error texts, and lookup_error finds a fix "
                              "by its one error text; merged, all but one would be lost. "
                              "Retire or keep them instead.")
    elif action == "update":
        if len(ids) != 1 or not (title or content):
            raise MemoryError("update needs exactly one memory id and a new title or content.")
    elif title or content:
        raise MemoryError(f"{action} takes no title or content; use update or merge.")
    if replaced_by and action != "retire":
        raise MemoryError("replaced_by only applies to retire.")
    first = mems[ids[0]]
    if title or content:
        store._validate(project, first["memory_type"], title or first["title"],
                        content or first["content"])
    seen = dict(mems)
    if replaced_by:
        other = _load(store, project, [replaced_by])
        replaced_by = next(iter(other))
        if replaced_by in ids:
            raise MemoryError("A memory cannot be replaced by itself.")
        seen.update(other)
    scope, _, others = (group or "").partition(":")
    if group and scope not in ("compare", "recheck"):
        raise MemoryError("group is the `group` value of a consolidation_candidates result.")
    for i in others.split("+") if others else []:
        if not any(s.startswith(i) for s in seen):
            with suppress(MemoryError):  # retired since the group was listed
                seen.update(_load(store, project, [i]))

    words = re.sub(r"[^a-z0-9]+", "-", (first.get("title") or "").lower()).strip("-")
    more = f"-and-{len(ids) - 1}-more" if len(ids) > 1 else ""
    slug = f"{action}-{ids[0][:8]}-{words[:48].strip('-')}{more}"
    with _db(db) as conn, localdb.write_txn(conn):
        if action != "keep":
            for r in conn.execute("SELECT * FROM proposals WHERE project=? AND status IN (?, ?)",
                                  (project, *OPEN)):
                if clash := set(json.loads(r["memory_ids"])) & {*ids, replaced_by}:
                    raise MemoryError(f"Memory {clash.pop()[:8]} is already in the open proposal "
                                      f"{_key(r)}. Reject that one first to replace it.")
        n = conn.execute(
            "INSERT INTO proposals (slug, project, action, memory_ids, seen, scope, replaced_by, "
            "title, content, reason, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (slug, project, action, json.dumps(ids),
             json.dumps({i: _stamp(p) for i, p in seen.items()}), scope, replaced_by, title,
             content, reason.strip(), "kept" if action == "keep" else "pending",
             time.time())).lastrowid
    return {"proposal": f"{n}-{slug}", "status": "kept" if action == "keep" else "pending"}


def _changed(row: sqlite3.Row, points: dict[str, dict]) -> str | None:
    """Why this proposal no longer fits the memories it was written for."""
    seen, ids = json.loads(row["seen"]), json.loads(row["memory_ids"])
    for i in [*ids, *([row["replaced_by"]] if row["replaced_by"] else [])]:
        p = points.get(i)
        if p is None or p.get("status") != "active":
            return f"memory {i[:8]} is no longer active"
        if version(p) != seen[i][0]:
            return f"memory {i[:8]} was rewritten"
        if i in ids and p.get("verified_at") != seen[i][1]:
            return f"memory {i[:8]} was confirmed"
    return None


class _ChangedMeanwhile(MemoryError):
    """Somebody else rewrote a memory between a crash and the resumed apply."""


def _points(store: MemoryStore, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    return {str(p.id): p.payload or {} for p in store.client.retrieve(
        collection_name=COLLECTION, ids=ids, with_payload=True)}


def _finish(conn, row, status: str, note: str = "", result: dict | None = None) -> None:
    conn.execute("UPDATE proposals SET status=?, note=?, result=?, decided_at=?, lease_until=0 "
                 "WHERE n=?", (status, note, json.dumps(result) if result else None,
                               time.time(), row["n"]))


def proposals(store: MemoryStore, project: str, status: str = "pending", limit: int = 10,
              db: Path | None = None) -> dict:
    wanted = OPEN if status == "pending" else (status,)
    with _db(db) as conn:
        rows = conn.execute(
            f"SELECT * FROM proposals WHERE project=? AND (?='all' OR status IN "
            f"({','.join('?' * len(wanted))})) ORDER BY n", (project, status, *wanted)).fetchall()
        # The queue is read oldest first; history is read newest first.
        points = _points(store, sorted({i for r in rows if r["status"] in OPEN
                                        for i in [*json.loads(r["memory_ids"]),
                                                  *([r["replaced_by"]] if r["replaced_by"]
                                                    else [])]}))
        fresh = []
        for r in rows:
            if r["status"] == "pending" and (why := _changed(r, points)):
                _finish(conn, r, "stale", why)
            else:
                fresh.append(r)
    if status != "pending":
        fresh.reverse()
    out = []
    for r in fresh[:limit]:
        item = {"proposal": _key(r), "action": r["action"], "reason": r["reason"],
                "proposed": time.strftime("%Y-%m-%d", time.localtime(r["created_at"]))}
        if r["status"] != "pending":
            item["status"] = r["status"]
        if r["note"]:
            item["note"] = r["note"]
        if r["status"] in OPEN:
            # A rewrite is compared line by line; for the rest an excerpt identifies it.
            room = 8000 if r["action"] == "update" else 1500 if r["action"] == "merge" else 600
            item["before"] = [
                {"id": i[:8], "title": points[i].get("title"), "created": _when(points[i])[:10],
                 "text": _excerpt(points[i].get("content"), room)}
                for i in json.loads(r["memory_ids"]) if i in points]
            if r["title"] or r["content"]:
                item["after"] = {k: r[k] for k in ("title", "content") if r[k]}
            if r["replaced_by"]:
                item["replaced_by"] = {"id": r["replaced_by"][:8],
                                       "title": points.get(r["replaced_by"], {}).get("title")}
        else:
            item["memories"] = [i[:8] for i in json.loads(r["memory_ids"])]
            if r["result"]:
                item["result"] = json.loads(r["result"])
        out.append(item)
    went_stale = len(rows) - len(fresh)
    return {"proposals": out, "total": len(fresh),
            **({"dropped_as_stale": went_stale} if went_stale else {})}


# ------------------------------------------------------------------ applying
LEASE = 180.0  # longer than an embedding call may take


def apply(store: MemoryStore, proposal_id: str, db: Path | None = None) -> dict:
    """Perform an approved proposal.

    Qdrant and SQLite cannot commit together, so the row says 'applying' before
    the first write and 'applied' after the last. A crash in between leaves
    'applying', and running it again finishes the job: every step first looks
    whether it already happened.
    """
    with _db(db) as conn:
        with localdb.write_txn(conn):
            row = _row(conn, proposal_id)
            if row["status"] not in OPEN:
                raise MemoryError(f"Proposal {proposal_id} is already {row['status']}."
                                  + (f" {row['note']}" if row["note"] else ""))
            if row["lease_until"] > time.time():
                raise MemoryError(f"Proposal {proposal_id} is being applied right now; if that "
                                  f"session died, try again in {LEASE / 60:.0f} minutes.")
            conn.execute("UPDATE proposals SET status='applying', lease_until=? WHERE n=?",
                         (time.time() + LEASE, row["n"]))
        ids = json.loads(row["memory_ids"])
        try:
            points = _points(store, [*ids, *([row["replaced_by"]] if row["replaced_by"] else [])])
            why = _changed(row, points)
            if why and row["status"] == "pending":
                _finish(conn, row, "stale", why)
                raise MemoryError(f"Not applied: {why} after this was proposed. "
                                  f"Judge it again and make a new proposal.")
            result = _perform(store, row, points)
        except _ChangedMeanwhile as exc:
            _finish(conn, row, "stale", str(exc))
            raise
        except BaseException:
            # Back to 'pending' if nothing was written, so it can still be rejected.
            try:
                untouched = _changed(row, _points(store, list(json.loads(row["seen"])))) is None
            except Exception:
                untouched = False
            conn.execute("UPDATE proposals SET status=?, lease_until=0 WHERE n=? AND "
                         "status='applying'", ("pending" if untouched else "applying", row["n"]))
            raise
        if new := result.get("new_id"):
            # Written with the others in view: do not offer it against them again.
            seen = json.loads(row["seen"]) | {new: _stamp(_points(store, [new])[new])}
            conn.execute("UPDATE proposals SET seen=? WHERE n=?", (json.dumps(seen), row["n"]))
        _finish(conn, row, "applied", result=result)
    return {"applied": proposal_id, **result}


def _perform(store: MemoryStore, row: sqlite3.Row, points: dict[str, dict]) -> dict:
    """Each step is skipped if this proposal already did it, and refused if
    somebody else changed the memory meanwhile."""
    ids, seen = json.loads(row["memory_ids"]), json.loads(row["seen"])
    proposed = datetime.fromtimestamp(row["created_at"], UTC).isoformat()

    def intact(i: str) -> None:
        p = points.get(i) or {}
        if p.get("status") != "active" or version(p) != seen[i][0]:
            raise _ChangedMeanwhile(f"Stopped part-way: memory {i[:8]} was changed by someone "
                                    f"else and was left alone.")

    if row["action"] == "confirm":
        for i in ids:
            if (points[i].get("verified_at") or "") < proposed:
                intact(i)
                store.confirm(i)
        return {"confirmed": [i[:8] for i in ids]}

    if row["action"] == "retire":
        _retire(store, ids, points, intact, row["reason"], row["replaced_by"])
        return {"retired": [i[:8] for i in ids]}

    first = points[ids[0]]
    if row["action"] == "update" and not row["content"]:
        if first.get("title") != row["title"]:
            intact(ids[0])
            store.update(ids[0], title=row["title"], content=None, tags=None)
        return {"renamed": ids[0][:8]}

    new = _successor(store, ids[0], proposed)
    if new is None:
        if first.get("status") == "superseded" and not (first.get("superseded_by")
                                                        or first.get("retired_reason")):
            # store() marks the old version before writing the new one; a crash
            # between the two leaves the knowledge in neither. Undo, then redo.
            store.client.set_payload(collection_name=COLLECTION, payload={"status": "active"},
                                     points=[ids[0]], wait=True)
            first["status"] = "active"
        for i in ids:
            intact(i)
        root = store._root(row["project"])
        deps = {d["ref"]: d for i in ids for d in points[i].get("depends_on") or []
                if d.get("ref") and (root is None or dependency_hash(root, d))}
        new = store.update(
            ids[0], title=row["title"], content=row["content"],
            tags=sorted({t for i in ids for t in points[i].get("tags") or []}),
            depends_on=list(deps)[:20],
            # Merged text may quote "D-9 replaces D-4"; only what the person
            # approved may be retired.
            auto_supersede=False).id
    elif not first.get("superseded_by"):
        store.client.set_payload(collection_name=COLLECTION, payload={"superseded_by": new},
                                 points=[ids[0]], wait=True)
    _retire(store, ids[1:], points, intact, row["reason"], new)
    return {"new_id": new, "old_versions": [i[:8] for i in ids]}


def _retire(store, ids, points, intact, reason: str, replaced_by: str | None) -> None:
    for i in ids:
        p = points.get(i) or {}
        if p.get("status") == "superseded" and p.get("retired_reason") == reason:
            continue
        intact(i)
        store.retire(i, reason=reason, replaced_by=replaced_by)


def _successor(store: MemoryStore, memory_id: str, since: str) -> str | None:
    """The version that already replaced memory_id, if one was written."""
    found, _ = store.client.scroll(
        collection_name=COLLECTION, limit=5, with_payload=["created_at"], with_vectors=False,
        scroll_filter=models.Filter(must=[models.FieldCondition(
            key="supersedes", match=models.MatchValue(value=memory_id))]))
    return next((str(p.id) for p in found if _when(p.payload or {}) >= since), None)


def reject(proposal_id: str, note: str = "", db: Path | None = None) -> dict:
    with _db(db) as conn, localdb.write_txn(conn):
        row = _row(conn, proposal_id)
        if row["status"] == "applying":
            raise MemoryError("This proposal is partly applied; apply_proposal finishes it.")
        if row["status"] != "pending":
            raise MemoryError(f"Proposal {proposal_id} is already {row['status']}.")
        _finish(conn, row, "rejected", note.strip())
    return {"rejected": proposal_id}


# ------------------------------------------------------------------ briefing
NEW_MEMORIES = 40   # fewer than this since the last pass is not worth a line
QUIET_DAYS = 14


def status_line(project: str, client=None, db: Path | None = None,
                today: date | None = None) -> str | None:
    """One fact for the briefing, or None. An open queue is always worth saying;
    "it has been a while" shows on one day a week, so it informs without nagging."""
    try:
        with _db(db) as conn:
            waiting, last = conn.execute(
                "SELECT COUNT(CASE WHEN status IN ('pending', 'applying') THEN 1 END), "
                "MAX(created_at) FROM proposals WHERE project=?", (project,)).fetchone()
        if waiting:
            return (f"{waiting} memory proposal{'s' if waiting != 1 else ''} "
                    f"await{'s' if waiting == 1 else ''} approval (list_proposals)")
        today = today or date.today()
        since = datetime.fromtimestamp(last or 0, UTC)
        if today.weekday() != 0 or (today - since.date()).days < QUIET_DAYS:
            return None
        if client is None:
            from qdrant_client import QdrantClient

            from indexer.config import load_config
            client = QdrantClient(url=load_config().qdrant_url, timeout=3)
        where = _active(project)
        where.must.append(models.FieldCondition(key="created_at",
                                                range=models.DatetimeRange(gt=since)))
        new = client.count(collection_name=COLLECTION, count_filter=where, exact=True).count
    except Exception:
        return None  # advisory: a briefing never fails over it
    if new < NEW_MEMORIES:
        return None
    return (f"memory consolidation last ran {since.date().isoformat()}; {new} new memories since"
            if last else f"memory consolidation has not run yet; {new} memories")


# --------------------------------------------------------------------- tools
def register(tool, guard, store: MemoryStore) -> None:
    """Add the tools. `tool` and `guard` are the server's own decorators."""
    from mcp.types import ToolAnnotations

    def answer(fn, project: str | None = None) -> str:
        if project is not None and project not in store.cfg.projects:
            return (f"REJECTED: unknown project {project!r}. "
                    f"Registered: {', '.join(store.cfg.projects)}.")
        try:
            return json.dumps(fn(), separators=(",", ":"), ensure_ascii=False)
        except MemoryError as exc:
            return f"REJECTED: {exc}"

    @tool(title="Find memories to clean up",
          annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    @guard
    def consolidation_candidates(project: str, limit: int = 8) -> str:
        """Find stored memories worth cleaning up: duplicates, corrected or
        outdated ones, and clusters that would be better as one page. Read-only;
        the first step of a consolidation ("dreaming") pass.

        Returns a small batch of groups, best first, for YOU to judge. Kinds:
        `replaced` (a newer memory says it corrects an older one), `duplicate`
        (two on the same thing), `recheck` (the code it describes is gone, or
        its recheck date passed), `cluster` (several on one subject).

        For each group: read the full text with get_memory where `text` is cut,
        check claims against the code, then call propose_memory_change with the
        group's `group` value. Groups that are fine as they are get action
        "keep". Judged groups are not offered again until a memory in them
        changes, so repeated calls work through the list.
        """
        return answer(lambda: candidates(store, project, max(1, min(25, limit))), project)

    @tool(title="Propose a memory change",
          annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
    @guard
    def propose_memory_change(
        project: str,
        action: str,
        memory_ids: list[str],
        reason: str,
        title: str | None = None,
        content: str | None = None,
        replaced_by: str | None = None,
        group: str | None = None,
    ) -> str:
        """Queue a cleanup of stored memories for the user to approve. Changes
        no memory: apply_proposal does that, after the user agrees.

        action:
        - merge: two or more memory_ids become one. Give title and the full
          merged content, keeping every fact that is still true. The result
          continues the FIRST id (its type and evidence); the others are
          retired and point to it.
        - update: rewrite one memory (title and/or full new content).
        - retire: no longer true or covered elsewhere (replaced_by = that id).
        - confirm: checked against the code just now, and still true.
        - keep: judged, leave alone. Nothing to approve; it is not offered again.

        reason is what the user reads to decide: say what you checked and found.
        group: the `group` value from consolidation_candidates, if it came from
        there. A proposal goes stale if one of its memories changes first.
        """
        return answer(lambda: propose(store, project, action, memory_ids, reason, title, content,
                                      replaced_by, group), project)

    @tool(title="List proposed memory changes",
          annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    @guard
    def list_proposals(project: str, status: str = "pending", limit: int = 10) -> str:
        """Memory changes waiting for the user's approval, with the text before
        and after. Show the user these (action, reason, what changes) before
        calling apply_proposal or reject_proposal on any of them.

        status: pending (default), applied, rejected, kept, stale or all.
        """
        if status not in ("pending", "applied", "rejected", "kept", "stale", "all"):
            return "REJECTED: status is pending, applied, rejected, kept, stale or all."
        return answer(lambda: proposals(store, project, status, max(1, min(50, limit))), project)

    # requiresUserInteraction: Claude Code asks the person on every call, in
    # every permission mode, and denies it where nobody can answer. Other
    # clients ignore it and fall back on destructiveHint and their own rules.
    @tool(title="Apply a proposed memory change",
          annotations=ToolAnnotations(destructiveHint=True, openWorldHint=False),
          meta={"anthropic/requiresUserInteraction": True})
    @guard
    def apply_proposal(proposal_id: str) -> str:
        """Carry out ONE queued memory change that the user has approved. The
        user approves each proposal individually, after seeing it from
        list_proposals; approval of one is not approval of the others.

        Old versions stay readable with get_memory (nothing is deleted).
        Refuses if a memory changed after the proposal was written. Needs the
        full proposal id.
        """
        return answer(lambda: apply(store, proposal_id))

    @tool(title="Reject a proposed memory change",
          annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
    @guard
    def reject_proposal(proposal_id: str, note: str = "") -> str:
        """Drop a queued memory change the user does not want. The memories stay
        as they are and the same group is not offered again. note: the user's
        reason, if they gave one.
        """
        return answer(lambda: reject(proposal_id, note))
