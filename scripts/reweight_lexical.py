"""Rebuild the lexical (BM25) vectors of everything already indexed, in place.

    uv run scripts/reweight_lexical.py            # code and docs
    uv run scripts/reweight_lexical.py memory     # memories back to plain counts

Why this is needed
------------------
indexer/sparse.py used to store plain term counts; it now stores BM25 weights,
which rank far better (numbers in its docstring). New and edited files get the
new weights as they are indexed, but old chunks keep their counts until then,
and a raw count outranks a BM25 weight. This converts the old ones without
re-embedding anything: only the `lexical` vector is written, computed from the
payload, so dense vectors and the notes themselves are never touched.

When a collection is done it is marked `lexical: bm25` in its metadata, and
search starts trusting the lexical side more for identifier queries
(memory_mcp/search.py). The daily backup job runs this by itself, once, right
after it has exported the memories. Safe to interrupt and to re-run: points that already
hold the right weights are skipped.
"""

from __future__ import annotations

import argparse
import sys
import time

from qdrant_client import QdrantClient, models

from indexer.config import load_config
from indexer.lockfile import heartbeat, index_lock
from indexer.sparse import build_sparse_vector
from indexer.store import BM25_METADATA, indexed_text


def reweight(client: QdrantClient, cfg, collection: str) -> int:
    changed = seen = 0
    offset = None
    started = time.perf_counter()
    while True:
        points, offset = client.scroll(collection, limit=256, offset=offset,
                                       with_payload=True, with_vectors=["lexical"])
        updates = []
        for p in points:
            indices, values = build_sparse_vector(
                indexed_text(collection, p.payload or {}, cfg), cfg.sparse,
                bm25=collection != "memory")
            old = (p.vector or {}).get("lexical")
            # Qdrant hands indices back sorted and values as float32.
            have = dict(zip(old.indices, old.values, strict=True)) if old else {}
            want = dict(zip(indices, values, strict=True))
            if not indices or (have.keys() == want.keys()
                               and all(abs(have[i] - want[i]) < 1e-4 for i in want)):
                continue
            updates.append(models.PointVectors(id=p.id, vector={
                "lexical": models.SparseVector(indices=indices, values=values)}))
        if updates:
            client.update_vectors(collection, points=updates, wait=True)
            changed += len(updates)
        seen += len(points)
        heartbeat()
        print(f"\r  {collection}: {seen} checked, {changed} rewritten, "
              f"{time.perf_counter() - started:.0f}s", end="", flush=True)
        if offset is None:
            break
    print()
    if collection != "memory":
        client.update_collection(collection, metadata=BM25_METADATA)
    return changed


def main() -> int:
    names = ("code", "docs", "memory")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("collections", nargs="*", metavar="COLLECTION",
                        help="code or docs (default: both); memory puts plain counts back")
    parser.add_argument("--if-needed", action="store_true",
                        help="skip collections already marked as converted")
    args = parser.parse_args()
    chosen = args.collections or ("code", "docs")
    if unknown := set(chosen) - set(names):
        parser.error(f"unknown collection: {', '.join(sorted(unknown))}")
    cfg = load_config()
    client = QdrantClient(url=cfg.qdrant_url, timeout=120)
    if args.if_needed:
        chosen = [n for n in chosen if not BM25_METADATA.items() <= (
            client.get_collection(n).config.metadata or {}).items()]
        if not chosen:
            print("lexical vectors: nothing to convert")
            return 0
    with index_lock() as acquired:
        if not acquired:
            print("An index or sync is running; try again when it is done.", file=sys.stderr)
            return 1
        for name in chosen:
            reweight(client, cfg, name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
