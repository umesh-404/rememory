# Pending: search

## README

*Retrieval quality.* Add after the pipeline paragraph:

> The lexical half is real BM25: repeated words saturate, long chunks are normalised, and the line that
> names a chunk (its path and symbol) counts three times. A name or path (`parseInvoice`,
> `billing/invoice.ts`) is answered from it directly, without the reranker, in about 0.1 s; questions
> lean on meaning and are reranked.

*Updating.* Add:

> **Updating from a version before Dec 2026?** Run `uv run scripts/reweight_lexical.py` once. It converts
> the lexical vectors of everything already indexed, without re-embedding (a few minutes per 100,000
> chunks, plus some background work in Qdrant), and it can be interrupted and re-run. Until then search
> works as before; the ranking of names and paths is what improves.

*Troubleshooting.* Add a row:

> | Which Qdrant version runs here? | `docker/.env` (`REMEMORY_QDRANT_TAG=...`), or the default in `docker/compose.yml` when that file does not exist. Never lower or skip minor versions on existing data. |

## ARCHITECTURE

*Why each component*: replace the "No BM25 library" row:

> | **No BM25 library** | Sparse vectors are a page of stdlib: CRC32-hashed tokens (deterministic across processes; Python's `hash()` is salted and would never match), weighted with BM25's term saturation and length normalisation (k1 1.2, b 0.75). Qdrant applies IDF server-side. |

*Retrieval pipeline*: add these points:

> - **Who leads the fusion** is decided by the query's shape (`is_identifier_query`, search.py). Code
>   and docs: dense counts double. A name or path of up to four words, on code: lexical counts double and
>   the reranker is skipped. It never sees the path, so it demotes the right file on path queries, and on names
>   it only repeats what BM25 already knew. Memory: equal weights.
> - **Existing data.** Until Dec 2026 the lexical vectors held raw term counts. The query side works with
>   both, and new chunks get the new weights as they are indexed. The lexical lead needs every vector converted, so
>   it is switched on by `lexical: bm25` in the collection's metadata, which `scripts/reweight_lexical.py`
>   writes when it finishes and `create_collections.py` writes on new collections.
> - **Qdrant's version is a per-machine fact**, kept in the gitignored `docker/.env`. The compose default stays
>   at the version old installs were created with, because `git pull` + `compose up -d` (the app's Start
>   button, the self-heal) would otherwise upgrade their storage by itself, skipping versions.

*Evaluation*: add a section "Lexical weights, Dec 2026":

> 966 generated queries over three projects (55k chunks): 330 symbol names, 120 in a short phrase, 120
> paths, 240 docstring lines, 98 commit subjects, 58 hand-written questions that avoid the code's own words.
> First-stage R@1 / R@5 in %:
>
> | | names | name in a phrase | paths | docstrings | commits | paraphrased |
> |---|---|---|---|---|---|---|
> | lexical only, raw counts | 16 / 50 | 7 / 30 | 8 / 22 | 6 / 25 | 14 / 31 | 2 / 9 |
> | lexical only, BM25 | 94 / 100 | 94 / 100 | 88 / 98 | 93 / 99 | 32 / 73 | 5 / 17 |
> | Qdrant 1.20 text index, `code` tokenizer | 70 / 96 | 76 / 96 | 13 / 31 | 92 / 99 | 26 / 68 | 2 / 12 |
>
> With reranking where it applies (396 of those queries):
>
> | | names | name in a phrase | paths | docstrings | commits | paraphrased |
> |---|---|---|---|---|---|---|
> | before | 94 / 98 | 89 / 100 | 51 / 80 | 58 / 77 | 33 / 52 | 22 / 43 |
> | after | 97 / 100 | 89 / 100 | 89 / 100 | 62 / 98 | 39 / 68 | 21 / 53 |
>
> Docstring lines occur word for word in their target, which flatters every lexical method; the commit and
> paraphrased columns do not have that problem.
>
> Tried and not adopted:
> - *Qdrant 1.20's BM25 text index with the `code` tokenizer.* It indexes the stored text, which has no path or
>   symbol line, so paths are lost. It also needs qdrant-client 1.20: an older client cannot parse
>   the collection description once such an index exists, which stops indexing.
> - *Server-side MMR instead of the per-file cap.* R@5 fell from 95% to 84-88%: MMR ranks by the dense vector and
>   discards the fusion.
> - *Server-side decay instead of `_recency_bias`.* It would run before the reranker, which then reorders
>   everything, so the client code has to stay.
> - *Per-project IDF (1.19).* Within one point everywhere.
> - *Resident-memory limit* (strict mode, now the quota API). It protects nothing by itself: it
>   rejects writes, so a sync fails whenever another container has used up the VM.
