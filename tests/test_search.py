"""Service-free tests for query routing, BM25 term weights, and rebuilding the
indexed text from a stored payload.

Needs NO Qdrant, NO Ollama, NO Docker:

    uv run tests/test_search.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}{f' -- {detail}' if detail else ''}")
    if not condition:
        failures.append(label)


def test_identifier_queries() -> None:
    from memory_mcp.search import is_identifier_query

    for q in ("parseInvoice", "parse_invoice", "MAX_RETRIES", "billing/invoice.ts", "store.py",
              "src\\app\\main.py", "Billing::Invoice", "Invoice.total", "render()",
              "where is parseInvoice defined"):
        check(f"identifier: {q}", is_identifier_query(q))
    for q in ("pagination", "Invoice", "how are refunds calculated",
              "retry when the payment provider times out",
              "why does parseInvoice fail when the currency is missing", "", "???"):
        check(f"question: {q!r}", not is_identifier_query(q))


def test_bm25_weights() -> None:
    from indexer.config import SparseConfig
    from indexer.sparse import build_sparse_vector

    cfg = SparseConfig(enabled=True, split_identifiers=True, min_token_len=2,
                       max_tokens_per_chunk=512)

    def weight(doc: str, term: str) -> float:
        [index] = build_sparse_vector(term, cfg)[0]
        return dict(zip(*build_sparse_vector(doc, cfg), strict=True)).get(index, 0.0)

    once = weight("a.py :: x\n\ninvoice total", "invoice")
    check("repetition saturates", once < weight("a.py :: x\n\n" + "invoice " * 50, "invoice") < 2.2)
    check("long chunks do not win by length",
          weight("a.py :: x\n\ninvoice " + "filler words here " * 200, "invoice") < once)
    check("the defining line outranks a mention",
          weight("a.py :: function invoice\n\nbody", "invoice")
          > weight("a.py :: function other\n\ninvoice", "invoice"))
    counts = build_sparse_vector("invoice\n\ninvoice invoice", cfg, bm25=False)[1]
    check("memories keep plain counts", counts == [3.0], str(counts))
    check("empty text has no vector", build_sparse_vector("???", cfg) == ([], []))


def test_indexed_text() -> None:
    """reweight_lexical.py must see exactly what the indexer embedded."""
    from indexer.chunkers import Chunk
    from indexer.pipeline import Pipeline
    from indexer.store import indexed_text

    cfg = SimpleNamespace(chunking=SimpleNamespace(contextual_header=True))
    for label, kw in (("symbol", {"symbol_type": "function", "symbol_name": "f"}),
                      ("symbol without a type", {"symbol_name": "f"}),
                      ("heading", {"heading_path": "Guide > Setup"}), ("neither", {})):
        chunk = Chunk(content="body\n\nmore", start_line=1, end_line=3, **kw)
        header = Pipeline.header_for(SimpleNamespace(cfg=cfg), SimpleNamespace(rel_path="a/b.py"),
                                     chunk)
        payload = {"source_path": "a/b.py", "content": chunk.content, **kw}
        check(f"file text rebuilt: {label}",
              indexed_text("code", payload, cfg) == chunk.embed_text(header))
    check("memory text rebuilt", indexed_text("memory", {"title": "T", "content": "C"}, cfg)
          == "T\n\nC")
    check("memory error text rebuilt", indexed_text(
        "memory", {"title": "T", "content": "C", "error_signature": "E"}, cfg)
        == "T\n\nERROR: E\n\nC")


def test_routing() -> None:
    from indexer.config import SparseConfig
    from indexer.store import BM25_METADATA
    from memory_mcp.search import Searcher

    class Client:
        metadata: dict | None = None
        lookups = 0

        def get_collection(self, _name):
            self.lookups += 1
            return SimpleNamespace(config=SimpleNamespace(metadata=self.metadata))

        def query_points(self, **kw):
            self.weights = kw["query"].rrf.weights
            assert len(self.weights) == len(kw["prefetch"])
            return SimpleNamespace(points=[])

    class Reranker:
        candidates = 10
        used = False

        def rerank(self, _query, results, pool_size=None):
            self.used = True
            return results

    s = Searcher.__new__(Searcher)
    s.client, s._bm25 = Client(), set()
    s.embedder = SimpleNamespace(embed_query=lambda _q: [0.0])
    s.cfg = SimpleNamespace(sparse=SparseConfig(enabled=True, split_identifiers=True,
                                                min_token_len=2, max_tokens_per_chunk=512))

    def route(collection: str, query: str) -> tuple[list[float], bool]:
        s.reranker = Reranker()
        s.search(collection, query)
        return s.client.weights, s.reranker.used

    check("unconverted data: names stay dense-led and reranked",
          route("code", "parseInvoice") == ([2.0, 1.0], True))
    s.client.metadata = dict(BM25_METADATA)
    check("conversion noticed by a running process",
          route("code", "parseInvoice") == ([1.0, 2.0], False))
    n = s.client.lookups
    check("questions lean dense", route("code", "how are refunds paid") == ([2.0, 1.0], True))
    route("code", "parse_invoice")
    check("the answer is remembered", s.client.lookups == n)
    check("docs are always reranked", route("docs", "store.py") == ([2.0, 1.0], True))
    check("memory keeps equal weights", route("memory", "parseInvoice") == ([1.0, 1.0], True))
    check("a query with no terms has one branch", route("code", "???") == ([2.0], True))


def main() -> int:
    for test in (test_identifier_queries, test_bm25_weights, test_indexed_text, test_routing):
        print(f"\n{test.__name__}")
        test()
    print(f"\n{'FAILED: ' + ', '.join(failures) if failures else 'all passed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
