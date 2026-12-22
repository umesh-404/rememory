"""Judge retrieval changes on REAL searches, not on a hand-written golden set.

Claude Code already writes every rememory search to its transcripts: the
arguments, the results, and what the agent opened next. So nothing has to be
logged in the hot path, and there are months of traffic to replay.

    mine      transcripts -> data/eval/cases.jsonl (incremental)
    run       replay a fixed sample through one or more configurations
    compare   two saved runs, query by query

    python scripts/eval_replay.py mine
    python scripts/eval_replay.py run --save before
    python scripts/eval_replay.py run --config rerank --config "wide:candidates=30"
    python scripts/eval_replay.py compare before after

What a label is, and what it is not
-----------------------------------
Nobody marked these results as good or bad. A target is a file the agent
opened (or a memory it fetched, updated or cited) shortly after the search:

* inside   the search had returned it. Biased towards whatever ranking was
           live that day: the agent can only pick from what it was shown.
* outside  the search had NOT returned it, and the transcript had not mentioned
           it before the search. A likely miss, and the only label that can
           reward a ranker for finding something the old one did not. It is
           also noisier: the agent may simply have moved on to another file, so
           a file counts only when its name shares a word with the query.
* lookup   not a rememory search at all: the agent grepped for a definition
           (`grep -rn "def foo"`), and grep's own output says which file has
           it. No ranker had a hand in it, so it is the one unbiased label. It
           only speaks for exact-identifier queries.

Absolute numbers are therefore soft (today's index also holds files and
memories that did not exist when the query was asked). Differences between two
configurations on the same queries are what this is for.

data/eval/ holds real queries and paths from the user's projects: it is
gitignored and must stay that way.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import mmap
import os
import random
import re
import shlex
import statistics
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from functools import cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from indexer.sparse import CAMEL_SPLIT, STOPWORDS, TOKEN_SPLIT  # noqa: E402

DATA = Path(__file__).resolve().parent.parent / "data" / "eval"
FORMAT = 1            # bump when the meaning of a mined record changes: forces a full re-mine
WINDOW = 10           # assistant turns after a search in which an open counts as its result
CITE_WINDOW = 40      # ... and in which quoting a returned memory's id counts
CHARS_PER_TOKEN = 2.1  # measured: context growth after 400 lone search results, 2026-12

# ------------------------------------------------------------------ transcripts
SEARCHES = {"search_code": "code", "search_docs": "docs", "search_memory": "memory"}
MEMORY_TOUCH = {"get_memory", "update_memory", "confirm_memory"}
FILE_TOOLS = {"Read": "file_path", "Edit": "file_path", "MultiEdit": "file_path",
              "Grep": "path", "NotebookEdit": "notebook_path"}
OURS = (*SEARCHES, *MEMORY_TOUCH, "get_symbol", "tests_for", "lookup_error", "get_briefing",
        "repo_facts", "list_memories", "store_memory", "review_memories")
OUR_CALL = re.compile(rf'"name":\s*"\w[\w\-]*__(?:{"|".join(OURS)})"')
SEARCH_CALL = re.compile(rb'"name":\s*"\w[\w\-]*__search_(?:code|docs|memory)"')
MESSAGE_ID = re.compile(r'"id":\s*"(msg_\w+)"')
RESULT_ID = re.compile(r'"id":\s*"([0-9a-f]{8}-[0-9a-f-]{27})"')
SHORT_ID = re.compile(r"\b[0-9a-f]{8}\b")
RESULT_LOCATION = re.compile(r'"location":\s*"([^"]+)"')
# A recursive grep for where something is defined: `grep -rn "def foo"`.
DEFINITION = r"(?:def|class|function|interface|enum|struct|func|fn|type|const)"
DEFINITION_GREP = re.compile(
    r"\b(?:grep\s[^|;&\n]*?-\w*r|rg\s|git\s+grep\s)[^|;&\n]*?\b"
    + DEFINITION + r"\s+([A-Za-z_]\w{4,})")
SAVED_TO = re.compile(r"saved to:?\s+(\S[^\n]*?\.(?:txt|json))")

# Agents read files through the shell far more often than through Read. Only
# commands that LOOK at a file count: `git add x` or `pytest x` says nothing
# about what a search should have returned.
READERS = frozenset(("cat", "head", "tail", "sed", "awk", "grep", "egrep", "rg", "nl", "less",
                     "more", "bat", "get-content", "select-string", "gc", "type"))
# One command of a pipeline or list; a quoted "a|b" does not end it.
SHELL_SEGMENT = re.compile(r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|[^"'|;&\n])+""")
GIT_READERS = frozenset(("show", "diff", "blame", "log", "grep"))


def tokens(text: str) -> set[str]:
    """Lowercase words of a query or path, identifiers split into their parts."""
    words = (p.lower() for raw in TOKEN_SPLIT.split(text)
             for piece in raw.split("_") for p in CAMEL_SPLIT.split(piece))
    return {w for w in words if len(w) > 2 and w not in STOPWORDS}


# Path words that say nothing about a file's subject.
GENERIC = frozenset(("test", "tests", "src", "app", "apps", "lib", "index", "main", "page",
                     "route", "routes", "docs", "utils", "common", "core"))


def related(query: str, path: str) -> bool:
    """Do the query and the file's own name (or its folder) share a word?
    Compared by first five letters, so `voices.py` matches "voice"."""
    name = tokens(" ".join(path.rsplit(".", 1)[0].split("/")[-2:])) - GENERIC
    return bool({w[:5] for w in name} & {w[:5] for w in tokens(query) - GENERIC})


def same_topic(a: str, b: str) -> bool:
    x, y = tokens(a), tokens(b)
    return bool(x and y) and len(x & y) / min(len(x), len(y)) >= 0.5


def result_text(content) -> str:
    """The text of a tool result, following Claude Code's overflow file."""
    text = content if isinstance(content, str) else "".join(
        b.get("text", "") for b in content or () if isinstance(b, dict))
    if len(text) < 6000 and (m := SAVED_TO.search(text)):
        with contextlib.suppress(OSError):  # cleaned up since: the preview has the top hits
            text = Path(m[1]).read_text(encoding="utf-8", errors="replace")
    return text


def parse_results(text: str) -> list[dict] | None:
    """[{id, location}] in rank order, from every shape the server has used:
    a bare list, {"results": [...]}, either of them as a string inside
    {"result": ...}, and a truncated preview. None = not a search result."""
    data = text
    for _ in range(3):
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                break
        if isinstance(data, dict):
            data = data.get("results", data.get("result"))
        if isinstance(data, list):
            return [{"id": r.get("id", ""), "location": r.get("location", "")}
                    for r in data if isinstance(r, dict)]
    if isinstance(data, str) and data.startswith("No "):
        return []
    # Truncated or mixed with prose: ids and locations alternate in rank order.
    flat = text.replace('\\"', '"')
    ids, locations = RESULT_ID.findall(flat), RESULT_LOCATION.findall(flat)
    return [{"id": i, "location": loc}
            for i, loc in zip(ids, locations, strict=False)] or None


def _native(path: str) -> str:
    """Forward slashes, and Git Bash's /d/x as d:/x (left alone off Windows)."""
    path = path.replace("\\", "/")
    if os.name == "nt" and (m := re.match(r"/([a-zA-Z])(/|$)", path)):
        path = f"{m[1]}:/{path[3:]}"
    return path


def shell_files(command: str, cwd: str) -> tuple[list[str], str]:
    """Absolute paths a shell command looks at (candidates; existence is checked
    later), and the folder it ends up in."""
    out: list[str] = []
    here = _native(cwd)
    # A heredoc body is a script or a document, not a list of files being read.
    command = re.split(r"<<-?\s*['\"]?\w+", command, maxsplit=1)[0]
    for segment in SHELL_SEGMENT.findall(command):
        try:
            words = shlex.split(segment.replace("\\", "/"), comments=True)
        except ValueError:
            words = segment.split()
        while words and ("=" in words[0] or words[0] in ("sudo", "time", "do", "then", "(")):
            words.pop(0)
        if not words:
            continue
        verb = words[0].lower().lstrip("(")
        if verb in ("cd", "pushd", "set-location") and len(words) > 1:
            here = _join(here, words[1])
            continue
        if verb == "git":
            args = words[1:]
            if args[:1] == ["-C"] and len(args) > 1:
                here, args = _join(here, args[1]), args[2:]
            if not args or args[0] not in GIT_READERS:
                continue
            words = [w.split(":", 1)[-1] if re.match(r"[\w./~^-]{2,}:", w) else w for w in args]
        elif verb not in READERS:
            continue
        out += [_join(here, w) for w in words[1:]
                if re.search(r"\.\w+$", w) and not re.search(r"[*?${}<>|]", w)
                and not w.startswith("-")]
    return out, here


def _join(base: str, path: str) -> str:
    path = _native(path)
    absolute = path.startswith("/") or re.match(r"[a-zA-Z]:", path)
    return os.path.normpath(path if absolute else f"{base}/{path}").replace("\\", "/")


@cache
def _former_root(cwd: str) -> str | None:
    """The topmost folder of a session's cwd that no longer exists. A project
    folder renamed since then is still the same project; files are only
    accepted if they exist under today's root."""
    path = Path(_native(cwd))
    gone = [p for p in (path, *path.parents) if not p.exists()]
    return gone[-1].as_posix() if gone else None


@cache
def project_path(path: str, root: str, cwd: str) -> str | None:
    """`path` relative to the project root as the index names it, or None when
    it is outside the project or gone. Worktrees and scratch copies map back to
    the main tree: the index holds the project, not its copies."""
    path = _join(cwd, path)
    for base in filter(None, (_native(root).rstrip("/"), _former_root(cwd))):
        if not path.lower().startswith(base.lower() + "/"):
            continue
        rel = path[len(base) + 1:]
        rel = re.sub(r"^\.claude/[^/]+/[^/]+/", "", rel)
        return rel if (Path(root) / rel).is_file() else None
    return None


def mine_file(path: str, roots: dict[str, str]) -> dict:
    """Every rememory search in one transcript, with what the agent did next."""
    size = os.path.getsize(path)
    empty = {"cases": [], "costs": {}}
    if not size:
        return empty
    with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as raw:
        if raw.find(b"__search_") < 0 or not SEARCH_CALL.search(raw):
            return empty
        return _mine(raw, path, roots)


def _mine(raw, path: str, roots: dict[str, str]) -> dict:
    searches: list[dict] = []
    opens: list[dict] = []          # {step, at, kind, ref, via, cwd}
    pending: dict[str, dict] = {}   # tool_use id -> search, or a call whose size we want
    lookups: list[dict | None] = []
    cited: dict[str, list[int]] = defaultdict(list)  # memory id prefix -> turns naming it
    live: list[list] = []           # [tool, chars, step] still in the agent's context
    costs: dict[str, list] = defaultdict(lambda: [0, 0, 0])  # tool: calls, chars, chars*turns
    step, last_message, offset, context = 0, None, 0, 0

    def leave_context() -> None:
        for tool, chars, since in live:
            row = costs[tool]
            row[0] += 1
            row[1] += chars
            row[2] += chars * max(step - since - 1, 0)
        live.clear()

    for line in iter(raw.readline, b""):
        at, offset = offset, offset + len(line)
        assistant = b'"type":"assistant"' in line
        result = not assistant and pending and b'"tool_result"' in line
        if not assistant and not result:
            if b'"compact_boundary"' in line:
                leave_context()
                context = at
            continue
        text = line.decode("utf-8", "replace")
        if result and not any(i in text for i in pending):
            continue
        if assistant:
            if (m := MESSAGE_ID.search(text)) and m[1] != last_message:
                last_message, step = m[1], step + 1
            if searches:
                for short in set(SHORT_ID.findall(text)):
                    cited[short].append(step)
            if '"tool_use"' not in text or not (
                    OUR_CALL.search(text) or
                    (searches and step - searches[-1]["step"] <= WINDOW)):
                continue
        try:
            record = json.loads(text)
            blocks = record["message"]["content"]
        except (ValueError, KeyError, TypeError):
            continue
        cwd = record.get("cwd") or ""
        for b in blocks if isinstance(blocks, list) else ():
            if b.get("type") == "tool_result" and b.get("tool_use_id") in pending:
                call = pending.pop(b["tool_use_id"])
                body = result_text(b.get("content"))
                if call["tool"] == "lookup":
                    lookups.append(_lookup(call, body, roots))
                    continue
                live.append([call["tool"], len(body), step])
                if call["tool"] in SEARCHES:
                    call["results"] = parse_results(body)
                    call["chars"] = len(body)
                    call["ms"] = _elapsed(call["ts"], record.get("timestamp"))
                elif call["tool"] == "get_symbol":
                    flat = body.replace('\\"', '"').split('"references"')[0]
                    opens += [{**call, "ref": loc.rsplit(":", 1)[0]}
                              for loc in RESULT_LOCATION.findall(flat)[:1]]
            elif b.get("type") == "tool_use":
                name, args = b.get("name") or "", b.get("input") or {}
                tool = name.rsplit("__", 1)[-1] if name.startswith("mcp__") else name
                call = {"tool": tool, "step": step, "at": at, "cwd": cwd, "via": tool,
                        "kind": "file"}
                if name.startswith("mcp__") and tool in OURS:
                    # Another server may also have a `search_docs`; ours always
                    # takes a registered project (optional for memories only).
                    if tool in SEARCHES and not (args.get("query") and (
                            args.get("project") in roots or
                            (tool == "search_memory" and not args.get("project")))):
                        continue
                    pending[b["id"]] = call
                if tool in SEARCHES and b.get("id") in pending:
                    call.update(uid=b["id"], args=args, ts=record.get("timestamp", ""),
                                context=context)
                    searches.append(call)
                elif tool in MEMORY_TOUCH and args.get("memory_id"):
                    opens.append({**call, "kind": "memory", "ref": args["memory_id"][:8]})
                elif tool in FILE_TOOLS and args.get(FILE_TOOLS[tool]):
                    opens.append({**call, "ref": args[FILE_TOOLS[tool]]})
                elif tool in ("Bash", "PowerShell"):
                    command = args.get("command") or ""
                    files, here = shell_files(command, cwd)
                    opens += [{**call, "ref": f} for f in files]
                    if m := DEFINITION_GREP.search(command):
                        pending[b["id"]] = {**call, "tool": "lookup", "uid": b["id"],
                                            "query": m[1], "cwd": here, "session_cwd": cwd,
                                            "ts": record.get("timestamp", "")}
    leave_context()
    cases = [c for s in searches if s.get("results") is not None
             for c in [_label(s, searches, opens, cited, raw, roots)]]
    cases += filter(None, lookups)
    for c in cases:
        c["session"] = Path(path).stem  # one agent's work: its queries are not independent
    return {"cases": cases, "costs": dict(costs)}


def _label(s: dict, searches, opens, cited, raw, roots) -> dict:
    """Turn one search into a case: its results, and the targets it led to."""
    collection, args = SEARCHES[s["tool"]], s["args"]
    root = roots.get(args.get("project") or "")
    kind = "memory" if collection == "memory" else "file"

    def ref_of(o: dict) -> str | None:
        return o["ref"] if kind == "memory" else project_path(o["ref"], root, o["cwd"])

    def shown(search: dict) -> list[str]:
        """What a search returned, in the terms targets use."""
        if kind == "memory":
            return [r["id"][:8] for r in search.get("results") or ()]
        return [re.sub(r":\d+-\d+$", "", r["location"]) for r in search.get("results") or ()]

    peers = [x for x in searches if x is not s and SEARCHES[x["tool"]] == collection]
    rephrased = next((x for x in peers if s["step"] < x["step"] <= s["step"] + WINDOW
                      and same_topic(args["query"], x["args"]["query"])), None)
    end = rephrased["step"] if rephrased else s["step"] + WINDOW

    ranked = shown(s)
    targets: dict[str, dict] = {}
    for o in opens:
        if o["kind"] != kind or o["at"] <= s["at"] or o["step"] <= s["step"]:
            continue
        # The better wording found it and the agent opened it: this one missed it.
        via_rephrase = rephrased and end < o["step"] <= rephrased["step"] + WINDOW
        if o["step"] > end and not via_rephrase:
            continue
        ref = ref_of(o)
        if not ref or ref in targets:
            continue
        inside = ref in ranked
        if via_rephrase and (inside or ref not in shown(rephrased)):
            continue
        if not inside:
            if not via_rephrase and any(ref in shown(x) for x in peers if x["at"] < o["at"]):
                continue  # a different search led there; it says nothing about this one
            if _mentioned(raw, ref, s["context"], s["at"]):
                continue  # the agent knew it already, so opening it is not a miss
        targets[ref] = {"ref": ref, "inside": inside, "via": "rephrase" if via_rephrase else
                        o["via"], "after": o["step"] - s["step"],
                        "related": kind == "memory" or related(args["query"], ref)}
    if kind == "memory":
        # Results carry the full text, so agents rarely fetch a memory: they
        # quote its id in their answer, a hand-over or a new memory instead.
        for ref in ranked:
            hit = next((n for n in cited.get(ref, ()) if 0 < n - s["step"] <= CITE_WINDOW), None)
            if ref not in targets and hit is not None:
                targets[ref] = {"ref": ref, "inside": True, "via": "cite",
                                "after": hit - s["step"], "related": True}
    return {"uid": s["uid"], "ts": s["ts"], "collection": collection,
            "project": args.get("project"), "query": args["query"],
            "filters": {k: args[k] for k in ("language", "symbol_type", "doc_type",
                                             "memory_type", "include_superseded") if args.get(k)},
            "limit": args.get("limit", 6), "results": ranked, "chars": s["chars"], "ms": s["ms"],
            "targets": list(targets.values())}


def _elapsed(start: str, end: str | None) -> int | None:
    try:
        return round((datetime.fromisoformat(end) - datetime.fromisoformat(start))
                     .total_seconds() * 1000)
    except (TypeError, ValueError):
        return None


def _lookup(call: dict, output: str, roots: dict[str, str]) -> dict | None:
    """A case from a definition grep, if its output names one or two files."""
    defined = re.compile(r"^((?:[A-Za-z]:)?[^:\n]+):\d+:.*\b"
                         + DEFINITION + r"\s+" + re.escape(call["query"]) + r"\b", re.M)
    hits = {_join(call["cwd"], p) for p in defined.findall(output)}
    for name, root in roots.items():
        refs = {ref for p in hits if (ref := project_path(p, root, call["session_cwd"]))}
        if 1 <= len(refs) <= 2:
            return {"uid": call["uid"], "ts": call["ts"], "collection": "code",
                    "project": name, "query": call["query"], "filters": {}, "limit": None,
                    "results": [], "chars": 0,
                    "targets": [{"ref": ref, "inside": False, "via": "lookup", "after": 0,
                                 "related": True} for ref in sorted(refs)]}
    return None


def _mentioned(raw, ref: str, start: int, before: int) -> bool:
    """Was `ref` in the agent's context before the search (prompt, briefing, an
    earlier listing), i.e. since the last compaction? Windows paths appear JSON-escaped, once or twice."""
    forms = {ref.replace("/", sep).encode() for sep in ("/", "\\\\", "\\\\\\\\")}
    return any(raw.find(f, start, before) >= 0 for f in forms)


# ------------------------------------------------------------------------ mine
def transcripts(base: Path) -> list[Path]:
    return [Path(d) / f for d, _, files in os.walk(base) for f in files if f.endswith(".jsonl")]


def mine(base: Path, out: Path, roots: dict[str, str], workers: int) -> dict:
    """Update the dataset. A transcript is re-read only when its size or mtime
    changed; cases from transcripts Claude Code has since deleted are kept."""
    out.mkdir(parents=True, exist_ok=True)
    store, cursor_file = out / "cases.jsonl", out / "cursor.json"
    key = [FORMAT, WINDOW, CITE_WINDOW, sorted(roots.items())]
    old: dict[str, dict] = {}
    if store.exists() and cursor_file.exists():
        saved = json.loads(cursor_file.read_text(encoding="utf-8"))
        if saved["key"] == json.loads(json.dumps(key)):
            old = saved["files"]
    mined = {}
    if old:
        for line in store.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            mined[row["file"]] = row

    seen, todo = dict(old), []
    for p in transcripts(base):
        try:
            st = p.stat()
        except OSError:
            continue
        name, mark = p.relative_to(base).as_posix(), [st.st_size, st.st_mtime_ns]
        if old.get(name) != mark:
            todo.append((name, str(p), st.st_size))
            seen[name] = mark
    todo.sort(key=lambda t: -t[2])  # the giants first, so no worker ends on one
    with ProcessPoolExecutor(max_workers=workers) as pool:
        jobs = [(name, pool.submit(mine_file, p, roots)) for name, p, _ in todo]
        for name, job in jobs:
            try:
                row = job.result()
            except OSError as exc:  # rotated or locked while we were reading
                print(f"skipped one transcript: {exc.strerror}", file=sys.stderr)
                seen.pop(name)
                continue
            mined.pop(name, None)
            if row["cases"] or row["costs"]:
                mined[name] = {"file": name, **row}
    tmp = store.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in mined.values()),
                   encoding="utf-8")
    tmp.replace(store)
    cursor_file.write_text(json.dumps({"key": key, "files": seen}), encoding="utf-8")
    return {"read": len(todo), "unchanged": len(seen) - len(todo)}


def load_cases(out: Path) -> list[dict]:
    """Unique searches. A resumed session copies its history into a new file and
    sibling agents repeat the same query, so both are merged: repeats would
    otherwise count one opinion many times."""
    merged: dict[tuple, dict] = {}
    uids: set[str] = set()
    for line in (out / "cases.jsonl").read_text(encoding="utf-8").splitlines():
        for c in json.loads(line)["cases"]:
            if c["uid"] in uids:
                continue
            uids.add(c["uid"])
            key = (c["collection"], c["project"], " ".join(c["query"].lower().split()),
                   json.dumps(c["filters"], sort_keys=True))
            if key not in merged:
                merged[key] = c
            else:
                have = {t["ref"]: t for t in merged[key]["targets"]}
                for t in c["targets"]:
                    # Shown to one agent and not to another is still "shown".
                    if t["ref"] not in have or t["inside"]:
                        have[t["ref"]] = t
                merged[key]["targets"] = list(have.values())
    return sorted(merged.values(), key=lambda c: c["uid"])


# ------------------------------------------------------------------------- run
# Add a configuration here, or on the command line as "name:key=value,...".
# `candidates` and `limit` are ours; any other key goes to Searcher.search().
# A model or Qdrant change is a separate run (edit config/embedding.yaml, or set
# REMEMORY_QDRANT_PORT) with its own --save, then `compare`.
CONFIGS: dict[str, dict] = {
    "rerank": {},
    "no-rerank": {"rerank": False},
    "candidates-20": {"candidates": 20},
    "limit-6": {"limit": 6},
}
DEPTH = 10  # results asked for when a configuration does not say: metrics go to @10


def parse_config(spec: str) -> tuple[str, dict]:
    name, _, rest = spec.partition(":")
    if not rest:
        if name not in CONFIGS:
            raise SystemExit(f"unknown configuration {name!r}; built in: {', '.join(CONFIGS)}")
        return name, CONFIGS[name]
    options = {}
    for pair in rest.split(","):
        key, _, value = pair.partition("=")
        try:
            options[key] = json.loads(value)
        except ValueError:
            options[key] = value
    return name, options


def query_kind(query: str) -> str:
    """identifier: a few words, at least one shaped like code. text: the rest."""
    words = query.split()
    coded = [w for w in words if re.search(r"\w_\w|[a-z][A-Z]|\w\.\w|::|\(\)", w)]
    return "identifier" if coded and len(words) <= 3 else "text"


def metrics(ranks: list[int | None]) -> dict:
    """Scores for one query from the rank of each target (None = not returned)."""
    found = [r for r in ranks if r]
    gain = sum(1 / math.log2(r + 1) for r in found if r <= 10)
    ideal = sum(1 / math.log2(i + 2) for i in range(min(len(ranks), 10)))
    return {"top": float(1 in found),
            **{f"r{k}": sum(r <= k for r in found) / len(ranks) for k in (1, 5, 10)},
            "mrr": 1 / min(found) if found else 0.0, "ndcg": gain / ideal}


def search_like_server(searcher, case: dict, options: dict) -> list:
    """What the MCP tool does with this query, minus re-syncing stale files."""
    from memory_mcp.search import INTENT_POOL, intent_types, prefer_types

    options = dict(options)
    limit = options.pop("limit", DEPTH)
    filters = dict(case["filters"])
    wanted = None
    if case["collection"] == "memory":
        if not filters.pop("include_superseded", False):
            filters["status"] = "active"
        wanted = None if filters.get("memory_type") else intent_types(case["query"])
    fetch = max(limit * 2, INTENT_POOL) if wanted else limit
    results = searcher.search(case["collection"], case["query"], project=case["project"],
                              limit=fetch, filters=filters, **options)
    return prefer_types(results, wanted, limit) if wanted else results


def usable_targets(cases: list[dict], client) -> list[dict]:
    """Keep the targets today's index could return: files that are indexed in the
    collection searched, memories that are active (a replaced one counts as its
    replacement). Asking a ranker for anything else only adds noise."""
    from qdrant_client import models

    memories, offset = {}, None
    while True:
        points, offset = client.scroll("memory", limit=1000, offset=offset,
                                       with_payload=["status", "superseded_by", "project"])
        memories.update({str(p.id): p.payload for p in points})
        if offset is None:
            break
    by_short = {i[:8]: i for i in memories}

    def memory(short: str, project: str | None) -> str | None:
        full = by_short.get(short)
        for _ in range(20):
            payload = memories.get(full)
            if not payload or (project and payload.get("project") != project):
                return None
            if payload.get("status") == "active":
                return full
            full = payload.get("superseded_by")
        return None

    wanted = defaultdict(set)
    for c in cases:
        if c["collection"] != "memory":
            wanted[c["collection"], c["project"]] |= {t["ref"] for t in c["targets"]}
    indexed = {}
    for (collection, project), paths in wanted.items():
        match = [models.FieldCondition(key="project", match=models.MatchValue(value=project)),
                 models.FieldCondition(key="source_path", match=models.MatchAny(any=list(paths)))]
        hits = client.facet(collection, key="source_path", limit=len(paths), exact=True,
                            facet_filter=models.Filter(must=match), timeout=60).hits
        indexed[collection, project] = {h.value for h in hits}

    kept = []
    for c in cases:
        targets: dict[str, dict] = {}
        for t in c["targets"]:
            if not (t["inside"] or t["related"]):
                continue
            ref = (memory(t["ref"], c["project"]) if c["collection"] == "memory"
                   else t["ref"] if t["ref"] in indexed[c["collection"], c["project"]]
                   else None)
            if ref and (ref not in targets or t["inside"]):
                targets[ref] = t
        if targets:
            kept.append({**c, "targets": targets})
    return kept


def segment(case: dict) -> str:
    lookup = any(t["via"] == "lookup" for t in case["targets"].values())
    return f"{case['collection']}{' lookup' if lookup else ''}"


def sample(cases: list[dict], per_segment: int, seed: int) -> list[dict]:
    """The same queries on every run: stratified, so the busiest tool does not
    crowd out the others."""
    groups = defaultdict(list)
    for c in cases:
        groups[segment(c)].append(c)
    rng = random.Random(seed)
    return [c for name in sorted(groups)
            for c in rng.sample(groups[name], min(per_segment, len(groups[name])))]


def replay(searcher, cases: list[dict], configs: dict[str, dict]) -> list[dict]:
    default_candidates = searcher.reranker.candidates
    rows = []
    for n, case in enumerate(cases):
        row = {"uid": case["uid"], "session": case["session"], "query": case["query"],
               "segment": segment(case), "kind": query_kind(case["query"]),
               "labels": ["lookup" if t["via"] == "lookup" else
                          "inside" if t["inside"] else "outside"
                          for t in case["targets"].values()], "by": {}}
        # Rotate who goes first: other work on the GPU drifts over a run, and a
        # fixed order would charge that drift to one configuration.
        names = list(configs)
        for name in names[n % len(names):] + names[:n % len(names)]:
            options = dict(configs[name])
            searcher.reranker.candidates = options.pop("candidates", default_candidates)
            getattr(searcher.embedder, "_query_cache", {}).clear()
            log = io.StringIO()
            started = time.perf_counter()
            try:
                with contextlib.redirect_stderr(log):
                    results = search_like_server(searcher, case, options)
            except Exception as exc:  # a busy Qdrant timing out must not lose the whole run
                print(f"  query left out: {type(exc).__name__}", file=sys.stderr)
                break
            ms = (time.perf_counter() - started) * 1000
            # Ranked as the agent sees them, one line per result, repeats included.
            order = [r.id if case["collection"] == "memory" else r.source_path for r in results]
            ranks = [order.index(t) + 1 if t in order else None for t in case["targets"]]
            row["by"][name] = {
                "ranks": ranks, **metrics(ranks), "ms": round(ms, 1),
                "chars": len(json.dumps([r.to_dict() for r in results], ensure_ascii=False,
                                        separators=(",", ":"))),
                "degraded": "failed" in log.getvalue()}
        if len(row["by"]) == len(configs):  # paired comparisons need every configuration
            rows.append(row)
        if (n + 1) % 50 == 0:
            print(f"  {n + 1}/{len(cases)}", file=sys.stderr)
    searcher.reranker.candidates = default_candidates
    return rows


# ---------------------------------------------------------------------- report
COLUMNS = (("top", "top hit"), ("r1", "R@1"), ("r5", "R@5"), ("r10", "R@10"),
           ("mrr", "MRR"), ("ndcg", "nDCG10"))


def quantile(values: list[float], q: float) -> float:
    values = sorted(values)
    return values[min(int(len(values) * q), len(values) - 1)]


def table(rows: list[dict], names: list[str]) -> str:
    groups = [("all", rows)]
    for key in ("segment", "kind"):
        groups += [(v, [r for r in rows if r[key] == v]) for v in sorted({r[key] for r in rows})]
    out = [f"{'':<14}{'n':>4}  {'configuration':<16}" + "".join(f"{h:>8}" for _, h in COLUMNS)
           + f"{'p50 ms':>8}{'p95 ms':>8}{'tokens':>8}"]
    for label, group in groups:
        for name in names:
            got = [r["by"][name] for r in group]
            out.append(f"{label:<14}{len(got):>4}  {name:<16}"
                       + "".join(f"{statistics.fmean(g[c] for g in got):>8.3f}"
                                 for c, _ in COLUMNS)
                       + f"{quantile([g['ms'] for g in got], .5):>8.0f}"
                       + f"{quantile([g['ms'] for g in got], .95):>8.0f}"
                       + f"{statistics.fmean(g['chars'] for g in got) / CHARS_PER_TOKEN:>8.0f}")
            label = ""
    out.append("\ntargets found in the top 10, by kind of label (see the top of this file):")
    for name in names:
        hits = {"inside": [], "outside": [], "lookup": []}
        for r in rows:
            for label, rank in zip(r["labels"], r["by"][name]["ranks"], strict=True):
                hits[label].append(bool(rank and rank <= 10))
        out.append(f"  {name:<16}" + "   ".join(
            f"{k} {sum(v)}/{len(v)}" for k, v in hits.items() if v))
        if bad := sum(r["by"][name]["degraded"] for r in rows):
            out.append(f"  {'':<16}WARNING: {bad} searches fell back (reranker or hybrid failed)")
    return "\n".join(out)


def paired(pairs: list[tuple[str, float, float]], rounds: int = 2000) -> dict:
    """Is b better than a on the same queries? `pairs` = (session, a, b).

    The interval resamples whole sessions, not queries: one agent's queries
    share a topic, so treating them as independent would overstate certainty.
    The p-value is an exact two-sided sign test on the queries that changed."""
    diffs = defaultdict(list)
    for session, a, b in pairs:
        diffs[session].append(b - a)
    groups, rng, means = list(diffs.values()), random.Random(0), []
    for _ in range(rounds):
        drawn = [d for g in rng.choices(groups, k=len(groups)) for d in g]
        means.append(sum(drawn) / len(drawn))
    flat = [d for g in groups for d in g]
    wins, losses = sum(d > 1e-9 for d in flat), sum(d < -1e-9 for d in flat)
    n = wins + losses
    p = min(1.0, 2 * sum(math.comb(n, i) for i in range(min(wins, losses) + 1)) / 2 ** n)
    return {"mean": sum(flat) / len(flat), "low": quantile(means, .025),
            "high": quantile(means, .975), "wins": wins, "losses": losses,
            "ties": len(flat) - n, "p": p}


def verdict(p: dict) -> str:
    if p["low"] > 0 and p["p"] < 0.05:
        return "better"
    if p["high"] < 0 and p["p"] < 0.05:
        return "WORSE"
    return "no clear difference"


def versus(title: str, triples: list[tuple[dict, dict, dict]]) -> str:
    """`triples` = (row, scores before, scores after) for the same queries."""
    out = [title]
    for label in ("all", *sorted({r["segment"] for r, _, _ in triples})):
        group = [t for t in triples if label in ("all", t[0]["segment"])]
        for metric, name in (("mrr", "MRR"), ("r5", "R@5")):
            p = paired([(r["session"], a[metric], b[metric]) for r, a, b in group])
            out.append(f"  {label:<13}{name:<5}{p['mean']:>+7.3f}  95% CI [{p['low']:+.3f}, "
                       f"{p['high']:+.3f}]  {p['wins']} better, {p['losses']} worse, "
                       f"{p['ties']} same, p={p['p']:.3f}  {verdict(p)}")
    ms = [b["ms"] - a["ms"] for _, a, b in triples]
    size = [(b["chars"] - a["chars"]) / CHARS_PER_TOKEN for _, a, b in triples]
    out.append(f"  latency {statistics.median(ms):+.0f} ms (median), "
               f"result {statistics.fmean(size):+.0f} tokens (mean)")
    return "\n".join(out)


def compare(old: dict, new: dict, before: str, after: str, show: int = 8) -> str:
    """Two saved runs on the queries they share, plus the biggest changes."""
    olds = {r["uid"]: r for r in old["rows"]}
    triples = [(r, olds[r["uid"]]["by"][before], r["by"][after])
               for r in new["rows"] if r["uid"] in olds]
    if not triples:
        return "the two runs share no queries (different sample or dataset)"
    skipped = len(old["rows"]) + len(new["rows"]) - 2 * len(triples)
    out = [versus(f"{after} (new) against {before} (old), {len(triples)} shared queries"
                  + (f", {skipped} not shared" if skipped else ""), triples)]
    moved = sorted(triples, key=lambda t: t[2]["mrr"] - t[1]["mrr"])
    for title, picks in (("worst losses", moved[:show]), ("best wins", moved[::-1][:show])):
        out.append(f"\n{title} (target ranks old -> new)")
        out += [f"  {a['ranks']} -> {b['ranks']}  [{r['segment']}] {r['query'][:90]}"
                for r, a, b in picks if abs(b["mrr"] - a["mrr"]) > 1e-9]
    return "\n".join(out)


def cost_report(out: Path) -> str:
    """What results cost in context. Every later turn re-reads them from the
    prompt cache at a tenth of the input price; writing them there costs 1.25x."""
    totals = defaultdict(lambda: [0, 0, 0])
    for line in (out / "cases.jsonl").read_text(encoding="utf-8").splitlines():
        for tool, row in json.loads(line)["costs"].items():
            totals[tool] = [a + b for a, b in zip(totals[tool], row, strict=True)]
    lines = [f"{'tool':<18}{'calls':>7}{'tokens':>8}{'turns kept':>12}{'billed as':>11}"
             "   (per call; input-token equivalents, cache included)"]
    for tool, (calls, chars, kept) in sorted(totals.items(), key=lambda t: -t[1][2]):
        size = chars / calls / CHARS_PER_TOKEN
        billed = 1.25 * size + 0.1 * kept / calls / CHARS_PER_TOKEN
        lines.append(f"{tool:<18}{calls:>7}{size:>8.0f}{kept / max(chars, 1):>12.0f}"
                     f"{billed:>11.0f}")
    waits = defaultdict(list)
    for c in load_cases(out):
        if c.get("ms"):
            waits[c["collection"]].append(c["ms"])
    lines.append("\nwhat agents waited for a search at the time (call to result):")
    lines += [f"  {name:<8} p50 {quantile(ms, .5) / 1000:.1f}s   p95 {quantile(ms, .95) / 1000:.1f}s"
              f"   ({len(ms)} searches)" for name, ms in sorted(waits.items())]
    return "\n".join(lines)


# ------------------------------------------------------------------------ main
def _load_run(name: str) -> dict:
    path = DATA / "runs" / f"{name}.json"
    if not path.exists():
        saved = sorted(p.stem for p in (DATA / "runs").glob("*.json"))
        raise SystemExit(f"no saved run {name!r}; saved: {', '.join(saved) or '(none)'}")
    return json.loads(path.read_text(encoding="utf-8"))


def _run(args) -> None:
    from indexer.config import load_config
    from indexer.lockfile import holder_age_seconds
    from memory_mcp.search import Searcher

    if not (DATA / "cases.jsonl").exists():
        raise SystemExit("no dataset yet: run `eval_replay.py mine` first")
    if holder_age_seconds() is not None:
        print("note: an index run is active; scores and latency will move with it")
    cfg = load_config()
    searcher = Searcher(cfg)
    configs = dict(parse_config(c) for c in args.config or ("rerank", "no-rerank"))
    known = [c | {"project": c["project"] and cfg.resolve(c["project"])}
             for c in load_cases(DATA) if c["targets"]]
    cases = usable_targets([c for c in known if c["project"] in {None, *cfg.projects}],
                           searcher.client)
    total = len(cases)
    if not args.all:
        cases = sample(cases, args.sample, args.seed)
    if not cases:
        raise SystemExit("no labelled search matches today's index")
    # Load both models before the clock starts.
    with contextlib.redirect_stderr(io.StringIO()):
        search_like_server(searcher, cases[0], {})
    started = time.perf_counter()
    rows = replay(searcher, cases, configs)
    names = list(configs)
    if not rows:
        raise SystemExit("every search failed: are Qdrant and Ollama running?")
    print(f"{len(rows)} of {total} labelled queries, {time.perf_counter() - started:.0f}s\n")
    print(table(rows, names))
    for name in names[1:]:
        print("\n" + versus(f"{name} against {names[0]}",
                            [(r, r["by"][names[0]], r["by"][name]) for r in rows]))
    counts = {c: searcher.client.count(c).count for c in SEARCHES.values()}
    runs = DATA / "runs"
    runs.mkdir(exist_ok=True)
    (runs / f"{args.save}.json").write_text(json.dumps({
        "at": time.strftime("%Y-%m-%d %H:%M"), "embedding": cfg.embedding.name,
        "reranker": searcher.reranker.model, "points": counts, "configs": configs,
        "rows": rows}, ensure_ascii=False), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("mine", help="build or update the dataset from transcripts")
    p.add_argument("--transcripts", type=Path, default=Path(
        os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects")
    p.add_argument("--workers", type=int, default=max(1, min(4, (os.cpu_count() or 2) // 3)))
    p = sub.add_parser("run", help="replay a sample and print the scores")
    p.add_argument("--config", action="append", metavar="NAME[:key=value,...]",
                   help=f"repeatable; the first is the reference. Built in: {', '.join(CONFIGS)}")
    p.add_argument("--sample", type=int, default=20, help="queries per kind of search")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--all", action="store_true", help="every labelled query")
    p.add_argument("--save", default="last", metavar="NAME")
    p = sub.add_parser("compare", help="two saved runs, query by query")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--config", help="configuration to compare (default: each run's first)")
    p.add_argument("--against", help="its counterpart in the old run, if named differently")
    sub.add_parser("cost", help="what each tool's results cost in context")
    args = ap.parse_args()
    with contextlib.suppress(AttributeError):  # queries hold any language; cp1252 does not
        sys.stdout.reconfigure(encoding="utf-8")

    if args.command == "mine":
        from indexer.config import load_config

        projects = load_config().projects
        roots = {name: str(p.root) for name, p in projects.items()}
        # Searches made before a rename used the old name.
        roots |= {old: str(p.root) for p in projects.values() for old in p.aliases}
        started = time.perf_counter()
        done = mine(args.transcripts, DATA, roots, args.workers)
        cases = load_cases(DATA)
        print(f"read {done['read']} transcripts ({done['unchanged']} unchanged) in "
              f"{time.perf_counter() - started:.0f}s: {len(cases)} different queries, "
              f"{sum(bool(c['targets']) for c in cases)} with a label")
    elif args.command == "run":
        _run(args)
    elif args.command == "compare":
        old, new = _load_run(args.old), _load_run(args.new)
        after = args.config or next(iter(new["configs"]))
        print(compare(old, new, args.against or args.config or next(iter(old["configs"])), after))
    else:
        print(cost_report(DATA))
    return 0


if __name__ == "__main__":
    sys.exit(main())
