"""Hybrid retrieval: dense (semantic) + sparse (lexical) with server-side fusion.

Why hybrid, concretely
----------------------
Dense vectors answer "what is this about?" -- they find `rotate_credentials`
for "how do we refresh expired tokens". But they blur exact strings: ask for
`VoiceRouter` and a dense model returns things that are *about* call routing,
not necessarily the class itself. Sparse term-frequency vectors have exactly
the opposite profile. Code search needs both at once.

Qdrant fuses the two result lists server-side with RRF (Reciprocal Rank
Fusion). RRF scores each point by its RANK in each list, not its raw score --
which matters because cosine similarities and BM25-ish scores live on
incomparable scales; rank is the only thing they share. The two lists are
weighted by the shape of the query (is_identifier_query): exact names lean lexical,
everything else leans dense.

The sparse query vector is built with the same tokenizer used at index time
(indexer/sparse.py) -- same CRC32 hashing, same identifier splitting. Any
drift between the two would silently break lexical matching, so it is the
same imported function, not a copy.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import Any

from qdrant_client import QdrantClient, models

from indexer.config import Config
from indexer.embedder import Embedder
from indexer.sparse import build_sparse_vector
from indexer.store import BM25_METADATA

# How many candidates each branch contributes before fusion. Fetching more than
# we return lets a hit that is mediocre in one branch but strong in the other
# surface after fusion.
PREFETCH_MULTIPLIER = 4

# Code/docs vectors are int8-quantized (config/collections.yaml). The HNSW
# walk uses the small copy; the top candidates are rescored against the
# full-precision originals, over-fetching 2x so a quantization near-miss is
# still caught. Measured: identical top hit on 100% of test queries. On a
# collection without quantization (memory) Qdrant simply ignores this.
QUANT_PARAMS = models.SearchParams(
    quantization=models.QuantizationSearchParams(rescore=True, oversampling=2.0)
)

# What only code contains: a path, a::b, a.b, snake_case, camelCase, call().
_CODE_TOKEN = re.compile(r"\w[/\\]\w|::|\w\.\w|[A-Za-z0-9]_[A-Za-z0-9]|[a-z0-9][A-Z]|\w\(\)")


def is_identifier_query(query: str) -> bool:
    """A symbol, dotted name or path, alone or in a few words ("where is
    parseInvoice defined"). A long question that mentions one is a question."""
    return len(query.split()) <= 4 and bool(_CODE_TOKEN.search(query))


@dataclass
class SearchResult:
    id: str  # point id -- for memory results this is what update/delete take
    score: float
    project: str
    source_path: str
    start_line: int | None
    end_line: int | None
    content: str
    symbol: str | None  # symbol_name or heading_path, whichever exists
    extra: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """What the model gets to see: only what it can act on, trust labels
        before the body they qualify. Index bookkeeping stays out, and so does
        whatever the call or the location already says (project, language)."""
        extra = dict(self.extra)
        for key in ("chunk_index", "chunk_total", "git_commit", "content_hash",
                    "last_modified", "expanded", "language"):
            extra.pop(key, None)
        if "memory_type" in extra:
            out = {"id": self.id, "project": self.project}
            if extra.get("status") == "active":
                del extra["status"]
            for key in ("created_at", "updated_at"):  # the day is enough
                if key in extra:
                    extra[key] = str(extra[key])[:10]
            if extra.get("updated_at") == extra.get("created_at"):
                extra.pop("updated_at", None)
        else:
            extra.pop("title", None)  # the file's stem
            out = {"location": (f"{self.source_path}:{self.start_line}-{self.end_line}"
                                if self.start_line else self.source_path)}
        if self.symbol:
            out["symbol"] = self.symbol
        if "rerank" not in extra:  # the fusion score only matters without a better one
            out["score"] = round(self.score, 4)
        return {**out, **extra, "content": self.content}


class Searcher:
    def __init__(self, config: Config) -> None:
        self.cfg = config
        self.client = QdrantClient(url=config.qdrant_url, timeout=30)
        self.embedder = Embedder(config.embedding)
        # Imported here (not at module top) to keep a clean layering: rerank
        # depends on config only, search depends on rerank.
        from .rerank import Reranker

        self.reranker = Reranker(config)
        self._bm25: set[str] = set()

    def _has_bm25(self, collection: str) -> bool:
        """Only a yes is remembered: this process may outlive the conversion."""
        if collection not in self._bm25:
            try:
                meta = self.client.get_collection(collection).config.metadata or {}
            except Exception:  # noqa: BLE001 -- the default weights work everywhere
                return False
            if BM25_METADATA.items() <= meta.items():
                self._bm25.add(collection)
        return collection in self._bm25

    def search(
        self,
        collection: str,
        query: str,
        *,
        project: str | None = None,
        limit: int = 6,
        filters: dict[str, Any] | None = None,
        rerank: bool = True,
        max_per_file: int = 2,
        expand: bool = False,
    ) -> list[SearchResult]:
        dense = self.embedder.embed_query(query)

        # The query goes through the SAME sparse builder as documents did.
        indices, values = build_sparse_vector(query, self.cfg.sparse)

        conditions: list[models.FieldCondition] = []
        if project:
            conditions.append(
                models.FieldCondition(key="project", match=models.MatchValue(value=project))
            )
        for key, value in (filters or {}).items():
            if value is None:
                continue
            if isinstance(value, list):
                conditions.append(
                    models.FieldCondition(key=key, match=models.MatchAny(any=value))
                )
            else:
                conditions.append(
                    models.FieldCondition(key=key, match=models.MatchValue(value=value))
                )
        query_filter = models.Filter(must=conditions) if conditions else None

        prefetch = [
            models.Prefetch(
                query=dense,
                using="dense",
                filter=query_filter,
                limit=limit * PREFETCH_MULTIPLIER,
                params=QUANT_PARAMS,
            )
        ]
        if indices:
            prefetch.append(
                models.Prefetch(
                    query=models.SparseVector(indices=indices, values=values),
                    using="lexical",
                    filter=query_filter,
                    limit=limit * PREFETCH_MULTIPLIER,
                )
            )

        # Who leads the fusion, measured on generated queries over three projects.
        # Questions put in other words than the code's need the dense side.
        # Names and paths need the lexical one, and are better off without the
        # reranker, which never sees the path -- but only where every vector
        # holds BM25 weights: raw term counts rank names worse than dense does.
        names = (collection == "code" and is_identifier_query(query)
                 and self._has_bm25(collection))
        rerank = rerank and not names
        weights = [1.0, 1.0] if collection == "memory" else [1.0, 2.0] if names else [2.0, 1.0]

        # Fetch enough fused candidates to feed the reranker, not just `limit`:
        # the whole point of two-stage retrieval is that stage 1 over-fetches
        # for recall and stage 2 restores precision.
        fetch = max(limit, self.reranker.candidates if rerank else limit)

        try:
            points = self.client.query_points(
                collection_name=collection,
                prefetch=prefetch,
                query=models.RrfQuery(rrf=models.Rrf(weights=weights[:len(prefetch)])),
                limit=fetch,
                with_payload=True,
            ).points
        except Exception as exc:
            # Sparse branch can fail on an empty-vocabulary query ("???").
            # Degrade to dense-only rather than erroring the tool call.
            print(f"hybrid search failed, retrying dense-only: {exc}", file=sys.stderr)
            points = self.client.query_points(
                collection_name=collection,
                query=dense,
                using="dense",
                query_filter=query_filter,
                limit=fetch,
                with_payload=True,
                search_params=QUANT_PARAMS,
            ).points

        results = [self._to_result(p) for p in points]

        # Stage 2: cross-encoder reranking (falls back to RRF order on any
        # failure -- see rerank.py for the policy). The scored window covers
        # the full requested limit, so every result the caller receives
        # carries a rerank score -- never a mixed scored/unscored list.
        if rerank:
            results = self.reranker.rerank(query, results, pool_size=limit)

        # Recency bias, memory collection only (the supermemory/Zep pattern):
        # when two memories are comparably relevant, the newer one should win
        # -- a 2026 deployment note beats a 2024 one about the same subject.
        # The factor is deliberately gentle (x0.85 at infinite age, x1.0
        # today, ~90-day half-life of the bonus): relevance still dominates,
        # recency only breaks near-ties. Code/docs skip this entirely --
        # old code that matches best IS the right answer.
        if collection == "memory":
            results = self._recency_bias(results)

        # Diversity: one file monopolizing the result list crowds out the
        # second-best *place* to look. Cap chunks per file, backfilling from
        # the remainder so the caller still gets `limit` results when possible.
        if max_per_file > 0:
            per_file: dict[str, int] = {}
            diverse: list[SearchResult] = []
            overflow: list[SearchResult] = []
            for r in results:
                key = f"{r.project}:{r.source_path}"
                if per_file.get(key, 0) < max_per_file:
                    per_file[key] = per_file.get(key, 0) + 1
                    diverse.append(r)
                else:
                    overflow.append(r)
            results = (diverse + overflow)[:limit]
        else:
            results = results[:limit]

        # Context expansion: merge each hit with its neighbouring chunks from
        # the same file, so the caller sees the surrounding code/prose without
        # a second round-trip.
        if expand and collection in ("code", "docs"):
            for r in results:
                self._expand(collection, r)

        return results

    @staticmethod
    def mark_freshness(results: list[SearchResult], root) -> int:
        """Flag code/docs hits whose file changed on disk since it was indexed.

        The index lags the working tree between syncs, and several agents
        editing at once make that window common. Hashing just the handful of
        files a search returned is cheap (they are already in the OS cache
        more often than not) and turns "silently outdated" into "flagged".
        Returns how many results are stale. Always strips content_hash, which
        is bookkeeping, not something the caller should see.
        """
        import hashlib
        from pathlib import Path

        checked: dict[str, str | None] = {}
        stale = 0
        from datetime import datetime

        for r in results:
            indexed = r.extra.pop("content_hash", None)
            indexed_mtime = r.extra.pop("last_modified", None)
            if root is None or not indexed:
                continue
            if r.source_path not in checked:
                path = Path(root) / r.source_path
                try:
                    st = path.stat()
                    # Same mtime as when indexed: unchanged, no read needed.
                    # (A rewrite that preserves mtime is caught by the next sync.)
                    same = False
                    if indexed_mtime:
                        try:
                            same = abs(datetime.fromisoformat(indexed_mtime).timestamp()
                                       - st.st_mtime) < 0.001
                        except (TypeError, ValueError):
                            same = False
                    checked[r.source_path] = (indexed if same else
                                              hashlib.sha256(path.read_bytes()).hexdigest())
                except FileNotFoundError:
                    checked[r.source_path] = "deleted"
                except OSError:
                    checked[r.source_path] = None
            current = checked[r.source_path]
            if current is None or current == indexed:
                continue
            stale += 1
            r.extra["stale"] = ("file deleted since indexing" if current == "deleted"
                                else "file edited since indexing -- read the real lines")
        return stale

    def _recency_bias(self, results: list[SearchResult]) -> list[SearchResult]:
        import math
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        scored: list[tuple[float, int, SearchResult]] = []
        for pos, r in enumerate(results):
            # Base relevance: rerank score when present (0-1), else a rank
            # proxy so RRF-only results still order sensibly.
            base = r.extra.get("rerank", 1.0 / (pos + 1))
            factor = 0.85
            created = r.extra.get("updated_at") or r.extra.get("created_at")
            if created:
                try:
                    stamp = datetime.fromisoformat(created)
                    if stamp.tzinfo is None:  # naive stamps would make the
                        stamp = stamp.replace(tzinfo=UTC)  # subtraction raise
                    age_days = (now - stamp).days
                    factor = 0.85 + 0.15 * math.exp(-max(age_days, 0) / 90)
                except (TypeError, ValueError):
                    # A malformed or non-string stamp keeps the floor factor;
                    # it must never escape into the tool call as a traceback.
                    pass
            scored.append((base * factor, pos, r))
        # pos as tiebreak keeps the sort stable for identical scores.
        scored.sort(key=lambda t: (-t[0], t[1]))
        return [r for _, _, r in scored]

    def _expand(self, collection: str, result: SearchResult) -> None:
        idx = result.extra.get("chunk_index")
        total = result.extra.get("chunk_total")
        if idx is None or total is None:
            return
        wanted = [i for i in (idx - 1, idx + 1) if 0 <= i < total]
        if not wanted:
            return
        try:
            # By field, not by derived id: ids are made from the project's name
            # at index time, and a project can be renamed.
            neighbours = self.client.scroll(
                collection_name=collection,
                scroll_filter=models.Filter(must=[
                    models.FieldCondition(key=k, match=models.MatchValue(value=v))
                    for k, v in (("project", result.project),
                                 ("source_path", result.source_path))
                ] + [models.FieldCondition(key="chunk_index", match=models.MatchAny(any=wanted))]),
                limit=2, with_payload=True,
            )[0]
        except Exception as exc:
            print(f"expand failed: {exc}", file=sys.stderr)
            return
        before, after = [], []
        for n in neighbours:
            p = n.payload or {}
            if p.get("chunk_index", -1) < idx:
                before.append(p)
            else:
                after.append(p)
        parts = []
        if before:
            parts.append(before[0].get("content", ""))
            result.start_line = before[0].get("start_line", result.start_line)
        parts.append(result.content)
        if after:
            parts.append(after[0].get("content", ""))
            result.end_line = after[0].get("end_line", result.end_line)
        result.content = "\n\n".join(parts)
        result.extra["expanded"] = True

    def _to_result(self, point) -> SearchResult:
        p = point.payload or {}
        extra: dict[str, Any] = {}
        for key in ("title", "language", "symbol_type", "doc_type", "memory_type", "tags",
                    "status", "created_at", "updated_at", "git_commit",
                    "chunk_index", "chunk_total", "content_hash", "last_modified"):
            if p.get(key) is not None:
                extra[key] = p[key]
        return SearchResult(
            id=str(point.id),
            score=point.score,
            project=p.get("project", "?"),
            source_path=p.get("source_path", "?"),
            start_line=p.get("start_line"),
            end_line=p.get("end_line"),
            content=p.get("content", ""),
            symbol=p.get("symbol_name") or p.get("heading_path"),
            extra=extra,
        )


# Queries that ask HOW to do something want the verified command sequence
# first; queries about an error want the recorded fix first.
INTENT_POOL = 12
INTENT_PROMOTE = 2
_INTENTS = (
    (re.compile(r"\b(?:recipes?|runbook|playbook|procedure|how\s+(?:do|can|should)\s+"
                r"(?:i|we|you)|how\s+to|steps?\s+(?:to|for)|commands?\s+(?:to|for))\b", re.I),
     ("recipe",)),
    (re.compile(r"\b(?:error|exception|traceback|fail(?:s|ed|ing|ure)?|fix(?:es)?\s+for|"
                r"broken|crash\w*|refused|denied)\b", re.I),
     ("fix",)),
)


def intent_types(query: str) -> tuple[str, ...] | None:
    for pattern, types in _INTENTS:
        if pattern.search(query):
            return types
    return None


def prefer_types(results: list, types: tuple[str, ...], limit: int) -> list:
    """Move up to INTENT_PROMOTE results of `types` from the top of the pool
    to the front, keeping every other result's order."""
    window = results[:INTENT_POOL]
    lifted = [r for r in window if r.extra.get("memory_type") in types][:INTENT_PROMOTE]
    ids = {id(r) for r in lifted}
    return (lifted + [r for r in results if id(r) not in ids])[:limit]
