"""Memory retrieval for lifecycle hooks: the few memories worth showing unasked.

A hook runs in a fresh process on every prompt, or on every failed command, so
two things differ from search.py:

* Speed. Importing qdrant_client takes seconds and httpx ~0.4 s, so this
  module speaks plain REST through runtime.direct_urlopen.
* Precision. Nobody asked for this text, so a wrong memory is worse than none.
  Neither the cosine nor the lexical score separates "about the same subject"
  from "answers this" (measured on real prompts); only the cross-encoder does.
  Without it loaded, nothing is recalled.

known_fixes() is also what the lookup_error tool uses.
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from indexer.runtime import direct_urlopen
from indexer.sparse import build_sparse_vector

from .briefing import _age_days, excerpt
from .rerank import Reranker

# Chosen by replaying real prompts: both wrong recalls in the held-out set scored 0.90.
MIN_RERANK = 0.93
RERANKED = 4         # best hits of dense + lexical; one GPU round
QUERY_CHARS = 1000
DOC_CHARS = 600
LABELS = ["title", "content", "memory_type", "created_at", "verified_at", "suspect",
          "recheck_after"]


def _post(url: str, body: dict | None, deadline: float) -> dict:
    from urllib.request import Request

    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("hook time budget spent")
    data = None if body is None else json.dumps(body).encode()
    with direct_urlopen(Request(url, data, {"Content-Type": "application/json"}),
                        timeout=left) as resp:
        return json.load(resp)


def _filter(project: str | None, **match) -> dict:
    match["status"] = "active"
    if project:
        match["project"] = project
    return {"must": [{"key": k, "match": {"value": v}} for k, v in match.items()]}


# ------------------------------------------------------------------ fixes
def _norm_error(text: str) -> str:
    """Numbers, addresses and paths differ between two runs of one error."""
    text = re.sub(r"0x[0-9a-f]+|\b\d+\b", "#", text.lower())
    return " ".join(re.sub(r"(?:\b[a-z]:)?[\\/][\w.\\/-]+", "/PATH", text).split())


def known_fixes(cfg, error: str, project: str | None = None, *, loose: bool = True,
                seconds: float = 30) -> list[dict]:
    """Stored fixes whose error_signature occurs in `error`. loose also accepts
    the reverse: a short pasted message that is part of a longer signature."""
    deadline = time.monotonic() + seconds
    needle = _norm_error(error)
    points = f"{cfg.qdrant_url}/collections/memory/points"
    # Signatures first and the text of the matches after: hundreds of fixes in
    # full would be the slow part of a lookup that usually finds nothing.
    found = _post(f"{points}/scroll", {
        "filter": _filter(project, memory_type="fix"), "limit": 2000,
        "with_payload": ["error_signature"]}, deadline)["result"]["points"]
    ids = []
    for pt in found:
        sig = _norm_error(pt["payload"].get("error_signature") or "")
        # The reverse needs a distinctive needle -- "error" is a substring of
        # almost every signature.
        if sig and (sig in needle or (loose and len(needle) >= 12 and needle in sig)):
            ids.append(pt["id"])
    if not ids:
        return []
    return _post(points, {"ids": ids, "with_payload": True}, deadline)["result"]


# ----------------------------------------------------------------- recall
def models_loaded(cfg, seconds: float = 0.5) -> tuple[bool, bool]:
    """(ready, may_load): both of our models are in memory; nothing but ours
    is, so loading them would not push out a model the user is running."""
    names = {m["name"].removesuffix(":latest") for m in _post(
        f"{cfg.embedding.base_url}/api/ps", None, time.monotonic() + seconds)["models"]}
    ours = {cfg.embedding.name.removesuffix(":latest"),
            Reranker(cfg).model.removesuffix(":latest")}
    return ours <= names, names <= ours


def load_models(cfg) -> None:
    """Load both, so the next prompt finds them ready. Ollama gives a load up
    when its caller disconnects, hence a process of its own (agent_hook warm)."""
    deadline = time.monotonic() + 60
    _embed(cfg, "warm", deadline)
    ranker = Reranker(cfg)
    if ranker.enabled:
        _post(f"{ranker.base_url}/api/generate", ranker.request("warm", "warm"), deadline)


def _embed(cfg, text: str, deadline: float) -> list[float]:
    return _post(f"{cfg.embedding.base_url}/api/embed", {
        "model": cfg.embedding.name, "input": [cfg.embedding.query_prefix + text],
        "keep_alive": cfg.embedding.keep_alive}, deadline)["embeddings"][0]


def _expired(payload: dict) -> bool:
    """Past the date by which its source had to be read again."""
    return str(payload.get("recheck_after") or "9999")[:10] < datetime.now(UTC).date().isoformat()


def relevant(cfg, project: str, text: str, *, limit: int = 3, seconds: float) -> list[dict]:
    """Memories that answer or constrain `text`, best first; usually none.
    Left out: handoffs (the session briefing carries the latest) and memories
    past their recheck date."""
    deadline = time.monotonic() + seconds
    ranker = Reranker(cfg)
    if not ranker.enabled:
        return []
    text = text[:QUERY_CHARS]
    where = _filter(project) | {"must_not": [{"key": "memory_type",
                                              "match": {"value": "session"}}]}
    indices, values = build_sparse_vector(text, cfg.sparse)
    prefetch = [{"query": _embed(cfg, text, deadline), "using": "dense",
                 "filter": where, "limit": 6}]
    if indices:
        prefetch.append({"query": {"indices": indices, "values": values}, "using": "lexical",
                         "filter": where, "limit": 6})
    points = _post(f"{cfg.qdrant_url}/collections/memory/points/query", {
        "prefetch": prefetch, "query": {"fusion": "rrf"}, "limit": RERANKED,
        "with_payload": LABELS}, deadline)["result"]["points"]

    def score(pt: dict) -> float:
        doc = f"{pt['payload']['title']}\n\n{pt['payload']['content'][:DOC_CHARS]}"
        return ranker.probability(_post(f"{ranker.base_url}/api/generate",
                                        ranker.request(text, doc), deadline)) or 0.0

    with ThreadPoolExecutor(RERANKED) as pool:
        scored = sorted(zip(pool.map(score, points), points, strict=True), key=lambda s: -s[0])
    return [pt for s, pt in scored if s >= MIN_RERANK and not _expired(pt["payload"])][:limit]


def latest_handoff(cfg, project: str, seconds: float = 1.0) -> dict | None:
    points = _post(f"{cfg.qdrant_url}/collections/memory/points/scroll", {
        "filter": _filter(project, memory_type="session"), "limit": 1,
        "order_by": {"key": "created_at", "direction": "desc"}, "with_payload": LABELS},
        time.monotonic() + seconds)["result"]["points"]
    return points[0] if points else None


def line(point: dict, chars: int = 240) -> str:
    """One memory as one line: type, title, id, what bears on trusting it, text."""
    p, now = point["payload"], datetime.now(UTC)
    marks = [point["id"][:8]]
    for key, label in (("created_at", "{}d old"), ("verified_at", "verified {}d ago")):
        age = _age_days(p.get(key), now)
        if age is not None:
            marks.append(label.format(age))
    if p.get("suspect"):
        marks.append(f"SUSPECT: {excerpt(p['suspect'], 80)}")
    if _expired(p):
        marks.append("EXPIRED: past its recheck date")
    return (f"- [{p.get('memory_type')}] {excerpt(p.get('title') or '', 140)} "
            f"({', '.join(marks)}): {excerpt(p.get('content') or '', chars)}")
