"""The MCP server Claude Code talks to.

Run (Claude Code does this automatically once configured in Phase 6):

    uv run --directory <path-to-rememory> -m memory_mcp.server

(The package is `memory_mcp`, not `mcp`: a local package named `mcp` would
shadow the official SDK package of the same name and break its own imports.)

Uses FastMCP from the official `mcp` SDK: each @tool function's signature and
docstring become the tool schema Claude sees. The docstrings below are written
FOR CLAUDE -- they are the only documentation the model gets when deciding
which tool to call, so they say when to use each tool, not just what it does.

stdout discipline: stdio transport means stdout carries JSON-RPC. Nothing here
may print() to stdout; diagnostics go to stderr.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any, Literal

# Auto-update check FIRST, before any project module is imported: if a newer
# version is pulled, the process re-execs so the freshly pulled code -- not a
# mix of old loaded modules and new files -- is what serves the client.
# Stdlib-only; every failure is a silent skip (see updater.py).
# This one MUST stay synchronous -- it re-execs the process -- but it is
# bounded by GIT_TIMEOUT (8s) and throttled to one check per 15 minutes.
from .health import ensure_services
from .updater import maybe_update

maybe_update()

# Self-healing runs in the BACKGROUND. It shells out to docker, which on a
# cold or wedged Docker Desktop can take well over a minute (30s for `docker
# info`, 60s for `docker start`, then a readiness wait). Doing that here at
# import time meant the server had not finished starting when the client sent
# its first tool call, and the call died with "MCP error -32001: Request timed
# out" -- while the heal itself was working fine.
#
# Nothing depends on the heal having finished: every tool is wrapped in _guard,
# which reports a clear "database is offline" message if Qdrant is not up yet.
# Healing concurrently just means the next call succeeds instead.
threading.Thread(target=ensure_services, name="rememory-heal", daemon=True).start()

from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from indexer.config import CONFIG_DIR as ROOT_CONFIG  # noqa: E402
from indexer.config import load_config  # noqa: E402
from indexer.discovery import duplicate_report  # noqa: E402

from . import dream  # noqa: E402
from .automemory import add_notes  # noqa: E402
from .briefing import excerpt_lines  # noqa: E402
from .memories import MemoryError, MemoryStore  # noqa: E402
from .search import INTENT_POOL, Searcher, intent_types, prefer_types  # noqa: E402

cfg = load_config()
app = FastMCP(
    "rememory",
    # With tool search on, this text and the tool NAMES are all Claude sees at
    # startup, so the words it would search for come first. Kept free of
    # anything that varies between sessions: it sits in the cached prefix.
    instructions=(
        "Project memory and code search: past decisions, bug root causes, known "
        "error fixes, recipes, session handoffs, source code, specs and docs, for "
        f"the registered projects {', '.join(sorted(cfg.projects))}. "
        "Find past work: search_memory before non-trivial work, lookup_error when a "
        "command or test fails, get_memory for one memory in full. "
        "Find code: search_code (by meaning or name), get_symbol (one function plus "
        "its callers, instead of a whole file), tests_for (the tests covering a "
        "file, instead of the full suite). Find specs, ADRs and guides: search_docs. "
        "Repo facts: repo_facts (migration heads, CI gates, commands, next ID "
        "numbers), reserve_id (take an ID). "
        "Parallel agents in one tree: claim_files before editing, list_claims, "
        "release_files. "
        "Session start: get_briefing, unless a 'rememory briefing' is already in "
        "context; find_project tells which project a directory belongs to, and "
        "register_project adds one (offer it, never re-register). "
        "After significant work: store_memory; when wrapping up: save_session. "
        "Memories can go stale: when one contradicts the code or a newer decision, "
        "believe the newer source and fix it with update_memory or retire_memory."
    ),
)

searcher = Searcher(cfg)
memory_store = MemoryStore(cfg)


def _tool(**kwargs):
    """app.tool, text only.

    From a `-> str` signature FastMCP derives an output schema and sends every
    result twice: as text, and as {"result": "<the same text>"}. Claude Code
    shows the model the second copy, in which our JSON is a string with every
    quote and newline escaped. Text only is what the tools mean to return.
    """
    return app.tool(structured_output=False, **kwargs)


def _text(value: str | int | list[str] | None) -> str | None:
    """A list or number where text is expected. One save_session in five was
    failing schema validation on a list of next steps, and the agent then had
    to send the whole handoff again."""
    if isinstance(value, list):
        return "\n".join(f"{i}. {v}" for i, v in enumerate(value, 1))
    return None if value is None else str(value)


def _reload_config() -> None:
    """Hot-reload configuration after register_project edits projects.yaml.

    load_config() is lru_cached and this module captured `cfg` at import; a
    freshly registered project would otherwise be rejected by every tool until
    the client restarts the server -- the exact papercut register_project
    exists to remove.
    """
    global cfg, _REGISTRY_MTIME
    load_config.cache_clear()
    _REGISTRY_MTIME = _registry_mtime()
    cfg = load_config()
    searcher.cfg = cfg
    memory_store.cfg = cfg


def _registry_mtime() -> float:
    try:
        return (ROOT_CONFIG / "projects.yaml").stat().st_mtime
    except OSError:
        return 0.0


_REGISTRY_MTIME = _registry_mtime()


def _dump(data: Any) -> str:
    # Compact: the reader is a model, and indentation is billed as tokens.
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


# Search results carry the best hits whole and only the opening of the rest.
# Over 21 real queries the old "every body whole" answers averaged 20,000 chars
# and one passed 50,000, where Claude Code saves the result to a file instead
# of showing it. 12,000 chars of bodies is a typical memory search uncut, or
# the two largest code chunks.
BODY_BUDGET = 12_000
FIRST_BODY_MAX = 24_000  # the top hit may exceed the budget (expand=true), not without end
EXCERPT_CHARS = 400
WEAK_RERANK = 0.3        # the reranker says it does not answer the query

_REST = {
    "code": "get_symbol returns a whole symbol, or read the file at `location`",
    "docs": "read the file at `location`",
    "memory": "get_memory(id), or the file at `location`, has the whole text",
}


def _pack(results, detail: str = "full") -> tuple[list[dict[str, Any]], bool]:
    """Results as dicts within BODY_BUDGET, and whether any body was cut."""
    items, cut, room = [], False, BODY_BUDGET
    for i, r in enumerate(results):
        item = r.to_dict()
        size = len(r.content)
        whole = detail == "full" and (
            size <= FIRST_BODY_MAX if i == 0
            else size <= room and r.extra.get("rerank", 1.0) >= WEAK_RERANK)
        if whole or size <= EXCERPT_CHARS:
            room -= size
        else:
            item["excerpt"] = excerpt_lines(item.pop("content"), EXCERPT_CHARS)
            cut = True
        items.append(item)
    return items, cut


def _results(results, collection: str, detail: str = "full", note: str | None = None) -> str:
    if not results:
        return "No results. Try broader wording, or drop filters."
    items, cut = _pack(results, detail)
    notes = [note] if note else []
    if cut:
        notes.append(f"Hits with `excerpt` are cut: {_REST[collection]}.")
    return _dump({"note": " ".join(notes), "results": items} if notes else items)


def _is_connection_error(exc: BaseException) -> bool:
    """Is this exception (or anything in its cause/context chain) a transport
    failure, i.e. 'the database is unreachable' rather than a real bug?

    Typed checks first -- qdrant-client wraps httpx, whose transport errors
    (ConnectError, ConnectTimeout, ReadTimeout...) all derive from
    httpx.TransportError, and OS-level failures are ConnectionError/TimeoutError.
    The substring test survives only as a last resort for wrapper exceptions
    whose chain was severed; it no longer fires on arbitrary messages that
    merely contain the word 'connection'.
    """
    import httpx as _httpx

    seen: set[int] = set()
    e: BaseException | None = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        # Deliberately NOT bare OSError: a permission error on some file must
        # not masquerade as "the database is down".
        if isinstance(e, _httpx.TransportError | ConnectionError | TimeoutError):
            return True
        e = e.__cause__ or e.__context__
    text = str(exc).lower()
    return "connection refused" in text or "failed to connect" in text or "timed out" in text


def _guard(fn):
    """Convert infrastructure failures into actionable guidance for Claude.

    Without this, a stopped Docker Desktop or Ollama surfaces as a raw
    exception traceback in the tool result -- alarming, and useless for
    deciding what to do next. The message names the broken dependency and the
    exact command that fixes it, so Claude can relay it (or, for Ollama pulls,
    fix it itself).
    """
    import functools

    from indexer.embedder import EmbeddingError

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        # Another session (or the app) may have added, renamed or moved a
        # project since this server started. One stat per call.
        if _registry_mtime() != _REGISTRY_MTIME:
            try:
                _reload_config()
            except (Exception, SystemExit) as exc:
                # A half-saved hand edit must not end the server; the last good
                # configuration serves until the file changes again.
                print(f"projects.yaml not reloaded: {exc}", file=sys.stderr)
        if isinstance(kwargs.get("project"), str):
            kwargs["project"] = cfg.resolve(kwargs["project"])
        try:
            return fn(*args, **kwargs)
        except EmbeddingError as exc:
            return (
                "SERVICE DOWN (Ollama): cannot embed the query. "
                "Ollama is probably not running -- it normally starts at login; "
                "starting the Ollama app (or `ollama serve`) fixes this. "
                f"Detail: {exc}"
            )
        except Exception as exc:
            if _is_connection_error(exc):
                return (
                    "SERVICE DOWN (Qdrant): cannot reach the vector database. "
                    "Docker Desktop is probably not running. "
                    "Fix: start Docker Desktop, or run "
                    "docker compose -f docker/compose.yml up -d (from the rememory folder). "
                    f"Detail: {type(exc).__name__}: {exc}"
                )
            raise

    return wrapper


def _clamp(value: int, lo: int, hi: int) -> int:
    """Bound caller-supplied sizes. An unclamped limit=100000 would flood the
    model's context with an entire collection -- a self-inflicted denial of
    usefulness the schema alone does not prevent."""
    return max(lo, min(hi, value))


def _bad_project(project: str | None) -> str | None:
    """A typo'd project name would otherwise return an empty result set that
    is indistinguishable from 'nothing matched' -- fail loudly instead."""
    if project is None or project in cfg.projects:
        return None
    return (
        f"REJECTED: unknown project {project!r}. "
        f"Registered: {', '.join(cfg.projects)}. "
        f"If this is a new (or broken) project, register_project creates or "
        f"repairs its knowledge base in one call."
    )


# ---------------------------------------------------------------------- search
_FRESH_SYNC_WAIT = 12.0  # seconds a search may spend re-syncing stale hits
# A file that keeps failing to index would make EVERY search re-sync and wait.
# After one attempt for a given set of stale files, later searches within the
# cooldown just flag them (and nudge a background sync) instead of waiting.
_FRESH_COOLDOWN = 120.0
_FRESH_TRIED: dict[str, tuple[float, frozenset]] = {}


def _fresh_search(collection: str, query: str, project: str, *, limit: int,
                  filters: dict, expand: bool, detail: str) -> str:
    """Search, verify the hits against the files on disk, and if any are
    stale re-sync the project and search again -- so agents no longer need to
    remember sync_index, and stop acting on code that has since changed."""
    root = cfg.projects[project].root

    def run():
        res = searcher.search(collection, query, project=project, limit=limit,
                              filters=filters, expand=expand)
        return res, searcher.mark_freshness(res, root)

    results, stale = run()
    note = None
    stale_paths = frozenset(r.source_path for r in results if r.extra.get("stale"))
    tried = _FRESH_TRIED.get(project)
    if stale and tried and tried[1] == stale_paths and time.time() - tried[0] < _FRESH_COOLDOWN:
        _start_sync(project)  # background only; do not make this search wait again
        note = (f"{stale} result(s) come from files edited since indexing (marked `stale`); "
                f"a re-sync just ran without clearing them -- read those files directly.")
    elif stale:
        _FRESH_TRIED[project] = (time.time(), stale_paths)
        job = _start_sync(project)
        if not job["thread"].is_alive():
            # A job that had ALREADY finished (uncollected) predates these
            # edits: collect it and start a fresh one.
            with _SYNC_LOCK:
                if _SYNC_JOBS.get(project) is job:
                    _sync_finish(project, job)
            job = _start_sync(project)
        job["thread"].join(timeout=_FRESH_SYNC_WAIT)
        if job["thread"].is_alive():
            note = (f"{stale} result(s) come from files edited since indexing (marked "
                    f"`stale`). A re-sync is running in the background; read those "
                    f"files directly before relying on them.")
        else:
            with _SYNC_LOCK:
                if _SYNC_JOBS.get(project) is job:
                    _sync_finish(project, job)
            results, stale = run()
            if stale:
                _start_sync(project)  # the job we waited on may have predated the edit
            note = ("Files had changed since indexing; the project was re-synced and "
                    "these results reflect the current files." if not stale else
                    f"Re-synced, but {stale} result(s) are still flagged `stale` (another "
                    f"sync was busy or a file failed) -- read those files directly.")
    return _results(results, collection, detail, note)


@_tool(title="Search code", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def search_code(
    query: str,
    project: str,
    language: str | None = None,
    symbol_type: str | None = None,
    limit: int = 6,
    expand: bool = False,
    detail: Literal["full", "concise"] = "full",
) -> str:
    """Search source code by meaning or exact name: find where something is
    implemented, existing functions, classes, patterns and wiring, before
    writing new code. Returns file:line locations you can open directly.

    query: natural language ("how are calls routed to an agent") or a symbol
    ("VoiceRouter"). Filters: language ("python", "typescript"), symbol_type
    ("function", "class", "method", "interface", "module"). expand=true merges
    each hit with its neighbouring chunks.
    detail: "full" gives the best hits whole and weaker ones as an `excerpt`;
    "concise" gives excerpts only (locating, not reading).

    `rerank` (0-1) judges whether the hit answers the query; doubt anything
    below ~0.3. Changed files are re-synced before answering; a hit still marked
    `stale` was not, so read the actual file before relying on it.
    """
    if err := _bad_project(project):
        return err
    return _fresh_search(
        "code", query, project, limit=_clamp(limit, 1, 25),
        filters={"language": language, "symbol_type": symbol_type}, expand=expand,
        detail=detail,
    )


@_tool(title="Search docs", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def search_docs(
    query: str,
    project: str,
    doc_type: str | None = None,
    limit: int = 6,
    expand: bool = False,
    detail: Literal["full", "concise"] = "full",
) -> str:
    """Search documentation: specs, requirements, ADRs, READMEs, guides, schema and
    API docs -- "what did we specify / decide / document about X". `symbol` is
    the heading trail ("TRD > Telephony > Fallback"), so you can cite the section.

    doc_type narrows to: readme, adr, openapi, schema, guide, changelog.
    expand=true includes each hit's neighbouring sections.
    detail: "full" gives the best hits whole and weaker ones as an `excerpt`;
    "concise" gives excerpts only.
    `rerank` (0-1) judges whether the section answers the query. A hit marked
    `stale` changed since it was indexed: read the actual file.
    """
    if err := _bad_project(project):
        return err
    return _fresh_search(
        "docs", query, project, limit=_clamp(limit, 1, 25),
        filters={"doc_type": doc_type}, expand=expand, detail=detail,
    )


@_tool(title="Search memory", meta={"anthropic/alwaysLoad": True},
       annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def search_memory(
    query: str,
    project: str | None = None,
    memory_type: str | None = None,
    include_superseded: bool = False,
    limit: int = 6,
    detail: Literal["full", "concise"] = "full",
) -> str:
    """Search project memory: past decisions and why, bug root causes, fixes,
    recipes, feature/API summaries, deployment and vendor notes from earlier
    sessions. CHECK THIS FIRST when starting non-trivial work -- the decision may
    be made or the problem solved already. Omit `project` to search all projects.

    memory_type narrows to: decision, feature, api, bug, deployment,
    implementation, design, fix, recipe, vendor. Superseded versions are left out
    unless include_superseded=true. "How do I ..." queries put recipes first and
    error queries put fixes first.
    detail: "full" gives the best hits whole and weaker ones as an `excerpt`
    (get_memory returns the rest); "concise" gives excerpts only.

    A memory is a claim from the past, not ground truth. Check `age_days`,
    `evidence` and any SUSPECT or EXPIRED label; if one disagrees with the code,
    CLAUDE.md or a newer memory, believe the newer source and fix the memory
    (update_memory / retire_memory). `rerank` below ~0.3 means it probably does
    not answer the query.
    """
    if err := _bad_project(project):
        return err
    filters: dict[str, Any] = {"memory_type": memory_type}
    if not include_superseded:
        filters["status"] = "active"
    limit = _clamp(limit, 1, 25)
    wanted = None if memory_type else intent_types(query)
    if wanted:
        # Search a wider pool once and lift the wanted type to the front. A
        # second type-filtered search would always return SOMETHING of that
        # type, relevant or not; staying inside one pool keeps relevance.
        pool = searcher.search("memory", query, project=project,
                               limit=max(limit * 2, INTENT_POOL), filters=filters)
        results = prefer_types(pool, wanted, limit)
    else:
        results = searcher.search("memory", query, project=project,
                                  limit=limit, filters=filters)
    _label_memories(results)
    results = add_notes(searcher, results, query, project, limit, memory_type)
    return _results(results, "memory", detail)


def _label_memories(results) -> None:
    """Attach the trust signals a reader needs next to each memory result."""
    from datetime import UTC, datetime

    from .briefing import _age_days

    now = datetime.now(UTC)
    today = now.date().isoformat()
    ids = [r.id for r in results]
    payloads = {}
    if ids:
        try:
            for pt in memory_store.client.retrieve(
                    collection_name="memory", ids=ids,
                    with_payload=["suspect", "evidence", "verified_at", "recheck_after",
                                  "source_url", "read_at", "error_signature", "depends_on"]):
                payloads[str(pt.id)] = pt.payload or {}
        except Exception as exc:
            print(f"label lookup failed: {exc}", file=sys.stderr)
    for r in results:
        age = _age_days(r.extra.get("created_at"), now)
        if age is not None:
            r.extra["age_days"] = age
        p = payloads.get(r.id, {})
        for key in ("evidence", "source_url", "read_at", "error_signature"):
            if p.get(key):
                r.extra[key] = p[key]
        if p.get("verified_at"):
            r.extra["verified_days_ago"] = _age_days(p["verified_at"], now)
        if p.get("depends_on"):
            r.extra["depends_on"] = [d.get("ref") for d in p["depends_on"]]
        if p.get("suspect"):
            r.extra["SUSPECT"] = (f"{p['suspect']} -- check the code before trusting this, "
                                  f"then confirm_memory / update_memory / retire_memory")
        if p.get("recheck_after"):
            r.extra["recheck_after"] = str(p["recheck_after"])[:10]
            if str(p["recheck_after"])[:10] < today:
                r.extra["EXPIRED"] = "past its recheck date -- re-read the source first"


# ---------------------------------------------------------------------- memory
def _ignored_deps(m) -> dict[str, Any]:
    if not m.ignored_depends_on:
        return {}
    return {"ignored_depends_on": m.ignored_depends_on,
            "depends_on_note": f"Saved without these. If one is a typo, "
                               f"update_memory({m.id[:8]!r}, depends_on=[the full correct list])."}


@_tool(title="Store memory", meta={"anthropic/alwaysLoad": True},
       annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
@_guard
def store_memory(
    project: str,
    memory_type: str,
    title: str,
    content: str,
    tags: list[str] | None = None,
    allow_duplicate: bool = False,
    supersedes: str | None = None,
    depends_on: list[str] | None = None,
    evidence: str | None = None,
    source_url: str | None = None,
    recheck_after: str | int | None = None,
    error_signature: str | None = None,
) -> str:
    """Save knowledge to project memory for future sessions: a decision and its WHY,
    a bug root cause, an error fix, a working recipe, a feature or API summary,
    deployment findings. Use after significant work. Write it self-contained (the
    next session has none of this conversation) and store conclusions, not
    transcripts, trivia or what the code already says.

    memory_type: decision | feature | api | bug | deployment | implementation | design
      | fix (needs error_signature: the distinctive error text, for lookup_error)
      | recipe (an exact command sequence that WORKED)
      | vendor (a third-party price/rate/API behaviour; needs source_url and
        evidence, expires after 30 days unless recheck_after says otherwise).
    content: 40-8000 chars, one topic. tags: 2-5, lowercase.
    depends_on: EXISTING repo-relative paths (optionally path::Symbol) this is
      about; when one changes the memory is flagged suspect.
    evidence: tested | read-at-source | reported | inferred.
    recheck_after: ISO date, or days from now.
    supersedes: id of the memory this one REPLACES; it is retired in the same
      call. Writing "supersedes D-123" in the content does the same for the
      active memory whose title carries that id.

    A near-duplicate is rejected with the existing id: update_memory that one, or
    retry with allow_duplicate=true if the facts are genuinely distinct. READ the
    `related` memories in the response and retire_memory or update_memory any
    that this one makes wrong.
    """
    if supersedes:
        try:
            supersedes = memory_store.resolve_id(supersedes)
            old = memory_store._get(supersedes)
        except MemoryError as exc:
            return f"REJECTED: {exc}"
        if (old.payload or {}).get("project") != project:
            return "REJECTED: supersedes must name a memory in the same project."
        if (old.payload or {}).get("status") != "active":
            return f"REJECTED: memory {supersedes} is already superseded."
    try:
        m = memory_store.store(
            project=project, memory_type=memory_type, title=title,
            content=content, tags=tags, allow_duplicate=allow_duplicate,
            supersedes=supersedes, depends_on=depends_on, evidence=evidence,
            source_url=source_url, recheck_after=_text(recheck_after),
            error_signature=error_signature,
        )
    except MemoryError as exc:
        return f"REJECTED: {exc}"
    out: dict[str, Any] = {"stored": m.id, "title": m.title, "type": m.memory_type,
                           "project": m.project}
    out |= _ignored_deps(m)
    auto = m.auto_superseded or {}
    if auto.get("retired"):
        out["auto_superseded"] = auto["retired"]
    if auto.get("candidates"):
        out["supersede_candidates"] = auto["candidates"]
        out["supersede_note"] = ("Several active memories start with the id you said this "
                                 "replaces, so none was retired automatically. Retire the "
                                 "right one with retire_memory(id, reason, replaced_by).")
    if supersedes:
        memory_store.client.set_payload(
            collection_name="memory", payload={"superseded_by": m.id},
            points=[supersedes], wait=True,
        )
        out["superseded"] = supersedes
    if m.related:
        out["related"] = m.related
        out["check"] = ("These active memories cover the same topic. If the one you just "
                        "stored makes any of them outdated, retire_memory(id, reason, "
                        "replaced_by) or update_memory it now.")
    return _dump(out)


@_tool(title="Update memory",
       annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
@_guard
def update_memory(
    memory_id: str,
    title: str | None = None,
    content: str | None = None,
    tags: list[str] | None = None,
    depends_on: list[str] | None = None,
    evidence: str | None = None,
    source_url: str | None = None,
    recheck_after: str | int | None = None,
    error_signature: str | None = None,
    fix_paths: dict[str, str] | None = None,
) -> str:
    """Edit, correct or rewrite an existing memory that is outdated or wrong.

    Give only the fields that change. New content creates a new active version
    with a NEW id (returned) and keeps the old one as superseded history;
    changing ONLY title/tags keeps the id. Find the id with search_memory or
    list_memories first.

    fix_paths: {"old/path.py": "new/path.py"} rewrites file references after a
    rename or move, in place (same id), in the content and depends_on. Use it
    alone, without other fields.
    """
    if fix_paths:
        if any(v is not None for v in (title, content, tags, depends_on, evidence,
                                       source_url, recheck_after, error_signature)):
            return "REJECTED: use fix_paths on its own (then update other fields separately)."
        try:
            return _dump(memory_store.fix_paths(memory_id, fix_paths))
        except MemoryError as exc:
            return f"REJECTED: {exc}"
    try:
        m = memory_store.update(memory_id, title=title, content=content, tags=tags,
                                depends_on=depends_on, evidence=evidence,
                                source_url=source_url, recheck_after=_text(recheck_after),
                                error_signature=error_signature)
    except MemoryError as exc:
        return f"REJECTED: {exc}"
    if m.id == memory_store.resolve_id(memory_id):
        return _dump({"updated_in_place": m.id, "title": m.title,
                      "note": "Only the title/tags changed, so the id is unchanged."})
    return _dump({"superseded": memory_id, "new_id": m.id, "title": m.title,
                  **_ignored_deps(m)})


@_tool(title="Get memory", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def get_memory(memory_id: str) -> str:
    """Read ONE memory in full by id (full or 8-character short form): content,
    metadata, dependencies and revision links.

    Use it when a search result was cut to an `excerpt`, before update_memory,
    or to follow supersedes / superseded_by through a memory's history.
    """
    try:
        point = memory_store._get(memory_id)
    except MemoryError as exc:
        return f"REJECTED: {exc}"
    payload = dict(point.payload or {})
    payload["id"] = str(point.id)
    return _dump(payload)


@_tool(title="Delete memory permanently", meta={"anthropic/requiresUserInteraction": True},
       annotations=ToolAnnotations(destructiveHint=True, openWorldHint=False))
@_guard
def delete_memory(memory_id: str) -> str:
    """Permanently delete ONE memory by id. Irreversible; Claude Code
    asks the user to approve every call.

    Only for memories that are harmful (wrong AND misleading) or stored by
    mistake. For outdated knowledge use retire_memory or update_memory, which
    keep history. There is deliberately no bulk delete.
    """
    try:
        result = memory_store.delete(memory_id)
    except MemoryError as exc:
        return f"REJECTED: {exc}"
    return _dump(result)


@_tool(title="Retire memory",
       annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
@_guard
def retire_memory(memory_id: str, reason: str, replaced_by: str | None = None) -> str:
    """Mark a memory as outdated / no longer true, WITHOUT writing a replacement.

    For when there is nothing to rewrite it into: the feature was removed, the
    file is gone, or another memory reversed it (pass that id as replaced_by).
    Non-destructive: content and reason stay in history
    (include_superseded=true), but it stops appearing in searches and
    briefings. Prefer this over delete_memory. Short 8-character ids work.
    """
    try:
        return _dump(memory_store.retire(memory_id, reason=reason, replaced_by=replaced_by))
    except MemoryError as exc:
        return f"REJECTED: {exc}"


@_tool(title="Confirm memory",
       annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True, openWorldHint=False))
@_guard
def confirm_memory(memory_id: str) -> str:
    """Verify a flagged (suspect, stale, expired) memory: record that you checked it
    against the current code/docs and it is STILL TRUE, so review_memories and
    briefings stop flagging it.

    Files it names that are missing right now are accepted (only one that goes
    missing later re-flags it), a passed recheck date is cleared, dependency
    hashes are refreshed. A newer memory that replaces it still flags it.
    """
    try:
        return _dump(memory_store.confirm(memory_id))
    except MemoryError as exc:
        return f"REJECTED: {exc}"


@_tool(title="Review stale memories",
       annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def review_memories(project: str, limit: int = 15, memory_id: str | None = None) -> str:
    """Find stale, outdated or contradicted memories, each with the reason it is
    probably wrong. Use when the briefing shows 'Check before trusting', or
    after a big change lands.

    Flags: a newer memory replaces or restates it, its title says SUPERSEDED
    while it is active, a file it depends on changed, its recheck date passed,
    it names files that no longer exist, or an operational note is old and never
    re-confirmed. Strongest evidence first; `total` is how many are flagged in
    all. Pass memory_id (full or short) to see why one memory is flagged.

    Check each against the code / CLAUDE.md, then update_memory (rewrite),
    retire_memory (no longer true) or confirm_memory (still true).
    """
    if err := _bad_project(project):
        return err
    root = cfg.projects[project].root
    if memory_id:
        items = memory_store.review(project, root=root, memory_id=memory_id)
        if not items:
            return f"Memory {memory_id} is not flagged as stale."
        return _dump({"count": 1, "items": items})
    items = memory_store.review(project, root=root, limit=_clamp(limit, 1, 50))
    if not items:
        return "No likely-stale memories found."
    return _dump({"count": len(items), "total": memory_store.review_total(project, root=root),
                  "items": items,
                  "next": "For each: update_memory, retire_memory, or confirm_memory."})


@_tool(title="List memories", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def list_memories(
    project: str | None = None,
    memory_type: str | None = None,
    include_superseded: bool = False,
    limit: int = 30,
    offset: int = 0,
) -> str:
    """Browse stored memories, newest first, without a search query: see what is
    known about a project, or find a memory's id.

    Filters: project, memory_type, include_superseded (revision history).
    Paginated: the response carries total/has_more; pass offset for the next page.
    """
    if err := _bad_project(project):
        return err
    items, page = memory_store.list_memories(
        project=project, memory_type=memory_type,
        include_superseded=include_superseded,
        # offset is bounded too: the pagination over-fetch reads offset+limit
        # rows, so an absurd offset would drag the whole collection through
        # one scroll.
        limit=_clamp(limit, 1, 100), offset=_clamp(offset, 0, 10_000),
        with_page=True,
    )
    if not items and offset == 0:
        return "No memories stored yet."
    return _dump({
        "total": page["total"],
        "count": len(items),
        "offset": page["offset"],
        "has_more": page["has_more"],
        "items": items,
    })


# ---------------------------------------------------------------- error fixes
@_tool(title="Look up an error",
       annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def lookup_error(error: str, project: str | None = None, limit: int = 5) -> str:
    """Look up an error message, exception or failed command/test/CI step: has it
    been seen and fixed before? CALL THIS FIRST when something fails, before
    investigating.

    Paste the distinctive part of the error (a message, code, or the last line
    of a traceback). Recorded error signatures match first, then similar stored
    fixes. When you fix a NEW error, store it: store_memory(memory_type='fix',
    error_signature=<error text>, content=<cause + fix>).
    """
    if err := _bad_project(project):
        return err
    import re as _re

    from qdrant_client import models as qm

    def norm(t: str) -> str:
        t = _re.sub(r"0x[0-9a-f]+|\b\d+\b", "#", t.lower())
        return " ".join(_re.sub(r"[\\/][\w.\\/-]+", "/PATH", t).split())

    needle = norm(error)[:400]
    if len(needle) < 4:
        return "REJECTED: paste the distinctive part of the error (a message or code)."
    must = [qm.FieldCondition(key="memory_type", match=qm.MatchValue(value="fix")),
            qm.FieldCondition(key="status", match=qm.MatchValue(value="active"))]
    if project:
        must.append(qm.FieldCondition(key="project", match=qm.MatchValue(value=project)))
    points, _ = memory_store.client.scroll(
        collection_name="memory", scroll_filter=qm.Filter(must=must), limit=2000,
        with_payload=True, with_vectors=False)
    exact = []
    for pt in points:
        sig = norm((pt.payload or {}).get("error_signature") or "")
        # sig-in-needle: the stored signature appears in the pasted output.
        # needle-in-sig only for a needle long enough to be distinctive --
        # "error" is a substring of almost every signature.
        if sig and (sig in needle or (len(needle) >= 12 and needle in sig)):
            pl = pt.payload or {}
            exact.append({"id": str(pt.id), "match": "error signature",
                          "project": pl.get("project"), "title": pl.get("title"),
                          "error_signature": pl.get("error_signature"),
                          "fix": pl.get("content")})
    semantic = searcher.search("memory", error, project=project, limit=_clamp(limit, 1, 10),
                               filters={"memory_type": "fix", "status": "active"})
    seen = {e["id"] for e in exact}
    sem, cut = _pack([r for r in semantic
                      if r.id not in seen and r.extra.get("rerank", 1) >= 0.25][:limit])
    if not exact and not sem:
        return ("No known fix recorded for this error. Investigate; once fixed, store it with "
                "store_memory(memory_type='fix', error_signature=..., content=cause + fix).")
    out = {"known_fixes": exact[:limit], "similar": sem}
    if cut:
        out["note"] = f"Hits with `excerpt` are cut: {_REST['memory']}."
    return _dump(out)


# ------------------------------------------------------------------ repo facts
@_tool(title="Repo facts", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def repo_facts(project: str, topic: str | None = None) -> str:
    """Repo facts read live, never guessed: the alembic/migration head (use as
    down_revision), CI gates, toolchain and commands, the next free decision/ID
    number per sequence (plus pending reservations), configured constants (e.g.
    append-only tables) and cross-file checks (e.g. rows an alarm code still needs).

    topic narrows the answer: alembic | ci | ids | constants | checks | notes, or
    the name of one configured constant/check. Take ID numbers with reserve_id,
    never from here.
    """
    if err := _bad_project(project):
        return err
    from . import facts as _facts
    from . import localdb

    proj = cfg.projects[project]
    out = _facts.collect(
        proj, topic,
        reservations_fn=lambda seq, above: localdb.reservations(project, seq, above))
    return _dump(out)


@_tool(title="Reserve an ID",
       annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
@_guard
def reserve_id(project: str, sequence: str, agent: str = "", note: str = "") -> str:
    """Reserve the next free number in an ID sequence (e.g. the next decision or ADR
    number, D-791) atomically, so parallel agents never collide.

    Goes above the highest number in the repo AND every earlier reservation on
    this machine. Say who you are (agent) and what it is for (note); use the
    returned id, do not compute your own.
    """
    if err := _bad_project(project):
        return err
    from . import facts as _facts
    from . import localdb

    proj = cfg.projects[project]
    try:
        floor = _facts.sequence_floor(proj, sequence)
    except KeyError:
        known = list((proj.facts or {}).get("id_sequences") or {})
        return (f"REJECTED: no id sequence {sequence!r} configured for {project}. "
                f"Configured: {', '.join(known) or 'none'} (add one under facts.id_sequences "
                f"in config/projects.yaml).")
    number = localdb.reserve(project, sequence, floor, agent=agent, note=note)
    ident = _facts.sequence_format(proj, sequence).format(n=number)
    return _dump({"reserved": ident, "highest_in_repo_was": floor,
                  "note": "Yours. Write it into the repo soon; the reservation keeps other "
                          "agents off it meanwhile."})


# ---------------------------------------------------------------- test mapping
@_tool(title="Tests covering a file",
       annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def tests_for(project: str, path: str, start_line: int | None = None,
              end_line: int | None = None) -> str:
    """Find which tests cover a file (or a line range). Use BEFORE running a slow
    suite: run just these to check a change in minutes, not hours.

    Answered from per-test coverage data, ingested automatically from the
    project's .coverage; without that, a clearly-labelled heuristic (tests that
    import the module or share its name) plus how to record contexts.
    path is repo-relative, e.g. apps/api/engine/router.py.
    """
    if err := _bad_project(project):
        return err
    from . import testmap

    proj = cfg.projects[project]
    testmap.auto_ingest(project, proj.root)
    from .symbols import inside

    if not inside(proj.root, path):
        return f"REJECTED: {path!r} is not inside {project}'s root; pass a repo-relative path."
    return _dump(testmap.tests_for(project, proj.root, path, start_line, end_line))


# ------------------------------------------------------------- symbol lookup
@_tool(title="Get symbol", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def get_symbol(project: str, name: str, path: str | None = None,
               include_callers: bool = True, max_lines: int = 250) -> str:
    """Get a function, class or method definition: its current body with line
    numbers, its callers / usages, what it raises and what it calls -- instead of
    reading the whole file.

    name: 'route_call', 'VoiceRouter' or 'VoiceRouter.route'. path: optional
    repo-relative file to disambiguate. The body is read LIVE from disk, so it is
    fresh even before the index syncs; use its line range for edits.
    """
    if err := _bad_project(project):
        return err
    from pathlib import Path as _Path

    from qdrant_client import models as qm

    from . import symbols

    proj = cfg.projects[project]
    root = _Path(proj.root)
    last = name.split(".")[-1]
    must = [qm.FieldCondition(key="project", match=qm.MatchValue(value=project))]
    if path:
        must.append(qm.FieldCondition(key="source_path",
                                      match=qm.MatchValue(value=path.replace("\\", "/"))))
    candidates: list[tuple[str, int | None]] = []
    for sym in dict.fromkeys([name, last]):
        pts, _ = searcher.client.scroll(
            collection_name="code",
            scroll_filter=qm.Filter(must=must + [qm.FieldCondition(
                key="symbol_name", match=qm.MatchValue(value=sym))]),
            limit=20, with_payload=["source_path", "start_line", "symbol_name"],
            with_vectors=False)
        for p in pts:
            pl = p.payload or {}
            candidates.append((pl.get("source_path"), pl.get("start_line")))
    if not candidates:
        hits = searcher.search("code", name, project=project, limit=10, rerank=False,
                               filters={"source_path": path.replace("\\", "/")} if path else None)
        for r in hits:
            if r.symbol and (r.symbol == name or r.symbol.split(".")[-1] == last):
                candidates.append((r.source_path, r.start_line))
    if path and not candidates:
        candidates.append((path.replace("\\", "/"), None))
    seen, defs = set(), []
    for rel, line in candidates:
        if not rel or rel in seen:
            continue
        seen.add(rel)
        span = symbols.locate(root, rel, last, line)
        if span:
            defs.append((rel, span))
    if not defs:
        return (f"No definition of {name!r} found in {project}. Try search_code for a fuzzy "
                f"match, or pass path= if you know the file.")
    out: dict[str, Any] = {"definitions": []}
    for rel, (a, b) in defs[:3]:
        lines = (root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
        body_lines = lines[a - 1:b]
        shown = body_lines[:max(20, min(max_lines, 1000))]
        body = "\n".join(f"{a + i:>5}  {t}" for i, t in enumerate(shown))
        entry: dict[str, Any] = {"location": f"{rel}:{a}-{b}", "lines": b - a + 1,
                                 "body": body}
        if len(shown) < len(body_lines):
            entry["truncated"] = f"showing {len(shown)} of {len(body_lines)} lines"
        entry.update(symbols.analyse_body("\n".join(body_lines), rel.endswith(".py"), name))
        if include_callers:
            entry["callers"] = symbols.callers(root, name, exclude=(rel, a, b))
        out["definitions"].append(entry)
    if len(defs) > 3:
        out["more_definitions"] = [f"{r}:{s[0]}" for r, s in defs[3:10]]
    return _dump(out)


# ------------------------------------------------------------------ file claims
@_tool(title="Claim files", annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
@_guard
def claim_files(project: str, agent: str, paths: list[str], note: str = "",
                ttl_minutes: int = 120, force: bool = False) -> str:
    """Claim (lock) files or folders you are about to edit, so parallel agents in the
    same tree stay off them. CALL BEFORE EDITING when other agents may be working.

    agent: a stable name for yourself ('emails-agent'). paths: repo-relative; a
    folder covers everything below it. Paths another agent holds come back as
    `conflicts` and are NOT taken -- wait, pick other work, or coordinate;
    force=true only with the user's say-so. Claims expire after ttl_minutes;
    release_files when done.
    """
    if err := _bad_project(project):
        return err
    if not agent.strip():
        return "REJECTED: give agent a stable name so others know who holds the claim."
    from . import localdb

    res = localdb.claim(project, agent.strip(), paths, note=note,
                        ttl_minutes=_clamp(ttl_minutes, 5, 24 * 60), force=force)
    return _dump(res)


@_tool(title="Release files",
       annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True, openWorldHint=False))
@_guard
def release_files(project: str, agent: str, paths: list[str] | None = None) -> str:
    """Release (unlock) your file claims when the edit is done -- all of yours if
    paths is omitted. Do this before finishing so others are not blocked.
    """
    if err := _bad_project(project):
        return err
    from . import localdb

    return _dump({"released": localdb.release(project, agent.strip(), paths)})


@_tool(title="List file claims",
       annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def list_claims(project: str, paths: list[str] | None = None) -> str:
    """List file claims: which agent is editing what right now. Pass paths to ask
    about specific files (e.g. before stopping a run or touching a shared module).
    """
    if err := _bad_project(project):
        return err
    from . import localdb

    claims = localdb.list_claims(project, paths)
    return _dump({"claims": claims}) if claims else "No active claims."


# ---------------------------------------------------------------- registration
@_tool(title="Find project", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def find_project(path: str | None = None) -> str:
    """Find which registered project a directory belongs to: the name to pass as
    `project` to every other tool. Use at session start, before registering
    anything. path defaults to the directory Claude Code was opened in.

    If it matches, continue with get_briefing and do NOT register again. If not,
    the directory has no knowledge base yet: offer the user register_project.
    """
    from pathlib import Path as _Path

    # Claude Code sets this for the servers it starts. Our own working directory
    # says nothing: it is rememory's folder in every session.
    path = path or os.environ.get("CLAUDE_PROJECT_DIR")
    if not path:
        return "REJECTED: pass path, the session's working directory."
    try:
        target = _Path(path).expanduser().resolve()
    except OSError:
        return f"REJECTED: cannot resolve path {path!r}."

    for name, proj in cfg.projects.items():
        try:
            root = proj.root.resolve()
        except OSError:
            continue
        if target == root or root in target.parents:
            return _dump({
                "project": name,
                "root": str(root),
                "description": proj.description,
                "next": f"Call get_briefing(project='{name}') to load its context "
                        f"-- this directory's knowledge base already exists.",
            })
    gone = [f"{n} ({p.root})" for n, p in cfg.projects.items() if not p.root.exists()]
    moved = (f"The folder of {', '.join(gone)} no longer exists; if this is that project, "
             f"rename_project(project, new_root=...) keeps its memories. ") if gone else ""
    return (
        f"NOT REGISTERED: no knowledge base covers {target}. "
        f"Registered projects: {', '.join(cfg.projects)}. {moved}"
        f"Offer the user to create one with register_project."
    )



@_tool(title="Register project",
       annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True, openWorldHint=False))
@_guard
def register_project(
    name: str,
    root: str,
    description: str,
) -> str:
    """Register a project: create (or repair) its rememory knowledge base and index
    it. For "create a knowledge base for this project", "add this project to
    rememory", or a project that is not registered -- offer it. Also the one-step
    FIX when a registration is broken or its folder moved: re-register with the
    correct root.

    name: short lowercase slug (letters/digits/hyphens), e.g. "my-app"; it becomes
      the `project` argument of every other tool.
    root: ABSOLUTE path to the project folder.
    description: 1-2 sentences on what the project is, shown in briefings.

    Idempotent: an existing name is updated and re-indexed incrementally. The
    first index runs now; background sync keeps it current afterwards.
    """
    from .projects import ProjectError, register

    existed = name.strip().lower() in cfg.projects
    try:
        slug = register(name, root, description)
    except ProjectError as exc:
        return f"REJECTED: {exc}"
    _reload_config()

    # First index right away, under the shared writer lock.
    from indexer.embedder import Embedder as _Embedder
    from indexer.lockfile import index_lock
    from indexer.pipeline import Pipeline as _Pipeline
    from indexer.store import Store as _Store

    with index_lock() as acquired:
        if not acquired:
            return _dump({
                "registered": slug,
                "updated_existing": existed,
                "indexed": False,
                "note": "Another sync is running; the background sync will index "
                        "this project within 30 minutes, or call sync_index shortly.",
            })
        store = _Store(cfg)
        store.verify()
        with _Embedder(cfg.embedding) as embedder:
            embedder.health()
            stats = _Pipeline(cfg).index_project(
                cfg.projects[slug], store, embedder, only_changed=True
            )

    from .aftersync import after_sync
    from .hooks import install_git_hooks

    after_sync(cfg, slug, stats.changed_paths, memory_store)
    try:
        hooks_status = install_git_hooks(slug, cfg.projects[slug].root)
    except Exception as exc:  # never fail a registration over automation
        hooks_status = f"git hooks not installed: {exc}"

    return _dump({
        "registered": slug,
        "updated_existing": existed,
        "root": str(cfg.projects[slug].root),
        "files_indexed": stats.files_indexed,
        "chunks": stats.chunks,
        "secrets_redacted": stats.secrets_redacted,
        "failed": stats.files_failed,
        "auto_sync": hooks_status,
        "note": f"Knowledge base ready. Use project='{slug}' with search_code/"
                f"search_docs/store_memory/get_briefing. Background sync keeps "
                f"it current from here.",
    })


@_tool(title="Rename or move project",
       annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
@_guard
def rename_project(project: str, new_name: str | None = None, new_root: str | None = None) -> str:
    """Rename a project, point it at a folder that moved, or both, keeping its
    memories, index, claims and reserved ids.

    Use this when the user renames a product or repo, or moves its folder.
    Never register the folder again under a new name instead: that would start
    an empty knowledge base next to the old one.

    new_name: short lowercase slug. The old name keeps working as an alias, so
      notes and open sessions that still use it reach the same project.
    new_root: ABSOLUTE path of the folder's new location (it must exist; this
      does not move files).
    """
    from .projects import ProjectError
    from .projects import rename_project as _rename

    try:
        out = _rename(project, new_name, new_root)
    except ProjectError as exc:
        return f"REJECTED: {exc}"
    _reload_config()
    _start_sync(out["project"])  # git may have moved files along with the folder
    return _dump(out)


# --------------------------------------------------------------------- session
@_tool(title="Save session handoff",
       annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
@_guard
def save_session(
    project: str,
    summary: str,
    next_steps: str | list[str] | None = None,
    files: str | list[str] | None = None,
) -> str:
    """Save a session handoff (where we left off, next steps) so the NEXT session can
    continue without re-reading the project.

    CALL THIS WHEN WORK IS WRAPPING UP: the user says goodbye / that's it for
    today, a milestone lands, or context is getting tight. Write it for a
    colleague with zero context.

    summary: what was worked on, its current state, what was decided, what is
      unfinished (self-contained prose).
    next_steps: the concrete next actions, most important first.
    files: repo-relative paths to read first -- 3 files instead of 30.

    Replaces the project's previous handoff (kept in history as superseded). The
    next session gets this at the top of get_briefing.
    """
    if err := _bad_project(project):
        return err

    parts = [summary.strip()]
    if next_steps:
        parts.append("NEXT STEPS:\n" + _text(next_steps).strip())
    if files:
        names = files.replace(",", "\n").splitlines() if isinstance(files, str) else files
        parts.append("FILES TO READ FIRST:\n" + "\n".join(
            f"- {f.strip().removeprefix('- ')}" for f in names if f.strip()))
    content = "\n\n".join(parts)

    from datetime import UTC, datetime

    title = f"Session handoff ({datetime.now(UTC).strftime('%Y-%m-%d %H:%M')} UTC)"

    # Exactly one active handoff per project: supersede the previous one.
    previous = memory_store.list_memories(project=project, memory_type="session", limit=1)
    try:
        m = memory_store.store(
            project=project,
            memory_type="session",
            title=title,
            content=content,
            tags=["session-handoff"],
            supersedes=previous[0]["id"] if previous else None,
            allow_duplicate=True,  # consecutive handoffs legitimately resemble each other
        )
    except MemoryError as exc:
        return f"REJECTED: {exc}"
    return _dump({
        "saved": m.id,
        "replaces": previous[0]["id"] if previous else None,
        "note": "The next session will see this at the top of get_briefing.",
    })


# -------------------------------------------------------------------- briefing
@_tool(title="Project briefing",
       annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def get_briefing(project: str, budget: int = 5000) -> str:
    """Get the project briefing (context, where we left off, recent decisions). CALL
    ONCE AT SESSION START on a registered project; skip it if a "rememory
    briefing" block is already in context.

    Within ~budget characters (default 5000, max 40000): the latest handoff with
    its open tasks and files to read first, decisions added or retired since,
    warnings (index behind the last commit, suspect or replaced memories, files
    other agents claimed), key repo facts (migration head, next decision number),
    the 10 newest active decisions as excerpts, titles of verified recipes.
    It is an index, not an archive: follow up with get_memory / search_memory.
    """
    if err := _bad_project(project):
        return err
    return _briefing_text(project, budget)


def _briefing_text(project: str, budget: int) -> str:
    from . import facts as _facts
    from . import localdb
    from .briefing import build_briefing

    proj = cfg.projects[project]
    try:
        review = memory_store.review(project, root=proj.root, limit=10)
    except Exception as exc:  # advisory -- never fail the briefing over it
        print(f"review failed: {exc}", file=sys.stderr)
        review = []
    facts: dict[str, Any] = {}
    try:
        facts.update(_facts.collect(proj, "alembic"))
        facts.update(_facts.collect(
            proj, "ids",
            reservations_fn=lambda seq, above: localdb.reservations(project, seq, above)))
    except Exception as exc:
        print(f"facts failed: {exc}", file=sys.stderr)
    try:
        claims = localdb.list_claims(project)
    except Exception:
        claims = []
    waiting = dream.status_line(project, searcher.client)
    return build_briefing(cfg, searcher.client, memory_store, project, max_chars=budget,
                          review=review, facts=facts, claims=claims,
                          notices=[waiting] if waiting else None)


@app.prompt(name="kickoff", description="Load the project briefing and start work with full context")  # noqa: E501
def kickoff_prompt(project: str) -> str:
    """Exposed as a slash command in Claude Code (/mcp__rememory__kickoff)."""
    return (
        f"Call get_briefing for project '{project}' on the rememory MCP server and "
        f"read it carefully. If it contains a 'Where you left off' section, continue "
        f"that work: read the listed files first, then confirm in two sentences what "
        f"you are resuming and what the next step is. Otherwise summarize the active "
        f"decisions in two sentences. Treat stored decisions as binding constraints. "
        f"When this session wraps up, call save_session so the next one can continue."
    )


# ---------------------------------------------------------------------- status
@_tool(title="Memory system status",
       annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
@_guard
def memory_system_status() -> str:
    """Check rememory's health and inventory: registered projects, how much is indexed
    for each, and when it was last indexed. Use when search results seem stale or
    empty -- it tells 'nothing indexed' from 'nothing matched'.
    """
    from qdrant_client import models as qm

    out: dict[str, Any] = {"projects": {}}
    for name, proj in cfg.projects.items():
        stats: dict[str, Any] = {"root": str(proj.root)}
        for coll in ("code", "docs", "memory"):
            stats[coll] = searcher.client.count(
                collection_name=coll,
                count_filter=qm.Filter(
                    must=[qm.FieldCondition(key="project", match=qm.MatchValue(value=name))]
                ),
                exact=True,
            ).count
        # Newest indexed_at gives "last indexed" without a separate ledger.
        # order_by is essential: an unordered limit-1 scroll returns an
        # ARBITRARY point, which made this field report a random past
        # timestamp. indexed_at has a datetime payload index, so ordering by
        # it is cheap.
        newest = ""
        for coll in ("code", "docs"):
            points, _ = searcher.client.scroll(
                collection_name=coll,
                scroll_filter=qm.Filter(
                    must=[qm.FieldCondition(key="project", match=qm.MatchValue(value=name))]
                ),
                limit=1,
                order_by=qm.OrderBy(key="indexed_at", direction=qm.Direction.DESC),
                with_payload=["indexed_at"],
                with_vectors=False,
            )
            for p in points:
                newest = max(newest, (p.payload or {}).get("indexed_at", ""))
        stats["last_indexed"] = newest or None
        if copies := duplicate_report(name):
            stats["duplicate_files"] = copies
        out["projects"][name] = stats
    out["model"] = cfg.embedding.name
    out["reindex_hint"] = "call sync_index to refresh the index for a project"
    return _dump(out)


# Background sync bookkeeping. A sync that outlives the client's request
# timeout must not be lost or duplicated: the thread keeps running and the
# next sync_index call collects its result. The lock makes check-then-register
# atomic -- FastMCP can serve tool calls concurrently, and without it two
# near-simultaneous calls could both see "no job" and start two threads.
_SYNC_JOBS: dict[str, dict] = {}
_SYNC_LOCK = threading.Lock()
# Comfortably under the MCP client request timeout, so a slow sync is reported
# as "still running" by us rather than as a timeout error by the client.
_SYNC_GRACE_SECONDS = 20.0


def _sync_job(project: str) -> dict | None:
    return _SYNC_JOBS.get(project)


def _sync_finish(project: str, job: dict) -> dict:
    """Collect a completed job's result and clear it."""
    _SYNC_JOBS.pop(project, None)
    out = dict(job.get("result") or {})
    out.setdefault("project", project)
    out["took_seconds"] = round(time.time() - job["started"], 1)
    return out


@_tool(title="Sync index", annotations=ToolAnnotations(idempotentHint=True, openWorldHint=False))
@_guard
def sync_index(project: str) -> str:
    """Refresh / re-index one project so search reflects the current files, e.g. right
    after writing files you want findable. search_code and search_docs already do
    this for stale hits.

    Incremental: unchanged files are skipped, deleted files are purged. Returns
    after a short wait even if a large index is still running in the background;
    call it again for progress and the final counts. It never starts a second
    sync for the same project.
    """
    if project not in cfg.projects:
        return f"REJECTED: unknown project {project!r}. Registered: {', '.join(cfg.projects)}"
    proj = cfg.projects[project]
    if not proj.root.exists():
        return f"REJECTED: project root does not exist: {proj.root}"

    earlier = _sync_job(project)
    job = _start_sync(project)

    # Wait briefly: the common case (a warm project with few changes) finishes
    # in well under a second, and answering with the real counts is much more
    # useful than telling the caller to check back.
    thread = job["thread"]
    if thread.is_alive():
        thread.join(timeout=_SYNC_GRACE_SECONDS)
    if thread.is_alive():
        return _dump({
            "project": project,
            "status": "running",
            "elapsed_seconds": round(time.time() - job["started"], 1),
            "note": "Still indexing in the background rather than timing out "
                    "this request. Call sync_index again for the final counts; "
                    "searches already work against whatever has been written "
                    "so far.",
        })
    with _SYNC_LOCK:
        out = _sync_finish(project, job)
    if job is earlier:
        # Someone else's job (a search or a rename started it), which may have
        # looked at the files before the caller's last edit. Its counts are
        # worth reporting, but only a run started now can be called current.
        job = _start_sync(project)
        job["thread"].join(timeout=_SYNC_GRACE_SECONDS)
        if job["thread"].is_alive():
            return _dump({"project": project, "status": "running", "earlier_run": out,
                          "note": "Picking up the latest edits in the background."})
        with _SYNC_LOCK:
            out = {**_sync_finish(project, job), "earlier_run": out}
    return _dump(out)


def _start_sync(project: str) -> dict:
    """Find or start the background sync job for a project (never two at
    once). Shared by sync_index and the self-refreshing searches."""
    proj = cfg.projects[project]

    from indexer.pipeline import Pipeline
    from indexer.store import Store

    # One Store (and thus one QdrantClient connection pool) for the server's
    # lifetime. Creating a fresh client per sync_index call in a long-lived
    # process would accumulate unclosed connection pools -- a slow leak.
    global _SYNC_STORE, _SYNC_PIPELINE
    with _SYNC_LOCK:
        if "_SYNC_STORE" not in globals():
            _SYNC_STORE = Store(cfg)
            _SYNC_STORE.verify()
            _SYNC_PIPELINE = Pipeline(cfg)
    store = _SYNC_STORE

    # Same single-writer lock as the CLI and the scheduled task: without it,
    # Claude calling sync_index while the half-hourly sync runs would race
    # delete-then-write on the same points.
    from indexer.lockfile import holder_age_seconds, index_lock

    def _run_sync() -> dict:
        with index_lock() as acquired:
            if not acquired:
                age = holder_age_seconds() or 0.0
                return {
                    "project": project,
                    "busy": True,
                    "note": f"Another index/sync is already running ({age:.0f}s old). "
                            f"The index will be fresh when it finishes -- just retry "
                            f"the search; no action needed.",
                }
            stats = _SYNC_PIPELINE.index_project(
                proj, store, searcher.embedder, only_changed=True
            )
        from .aftersync import after_sync

        follow_up = after_sync(cfg, project, stats.changed_paths, memory_store)
        return {
            **follow_up,
            "project": project,
            "files_seen": stats.files_seen,
            "reindexed": stats.files_indexed,
            "unchanged": stats.files_skipped_unchanged,
            "deleted": stats.files_deleted,
            "renamed": stats.files_renamed,
            "failed": stats.files_failed,
            "new_chunks": stats.chunks,
            "secrets_redacted": stats.secrets_redacted,
            "errors": stats.errors[:5],
        }

    # Find-or-register atomically; the (potentially long) join happens outside
    # the lock so one slow sync never blocks tool calls for other projects.
    with _SYNC_LOCK:
        job = _sync_job(project)
        if job is None:
            job = {"started": time.time(), "result": {}, "done": False}

            def _worker() -> None:
                try:
                    job["result"].update(_run_sync())
                except Exception as exc:  # never let a thread die silently
                    job["result"].update(
                        {"project": project, "error": f"{type(exc).__name__}: {exc}"}
                    )
                finally:
                    job["done"] = True

            thread = threading.Thread(target=_worker, name=f"sync-{project}", daemon=True)
            job["thread"] = thread
            _SYNC_JOBS[project] = job
            thread.start()
    return job


dream.register(_tool, _guard, memory_store)


def main() -> None:
    print(f"rememory MCP server starting (projects: {', '.join(cfg.projects)})",
          file=sys.stderr)
    app.run()  # stdio transport


if __name__ == "__main__":
    main()
