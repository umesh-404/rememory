"""Sparse (BM25-weighted) vectors for hybrid search.

Why we need these at all
------------------------
Dense embeddings capture meaning but blur exact strings. Ask for
`UserRepository` and a dense model returns things that are *about* user data
access -- often not the class itself. Code search needs both: semantics for
"how do we refresh tokens", and lexical precision for "find UserRepository".

Why we build them by hand rather than adding a BM25 library
-----------------------------------------------------------
Qdrant's `modifier: idf` (set on the `lexical` vector in collections.yaml) makes
the SERVER compute inverse-document-frequency across the collection at query
time. That is the hard half of BM25, and the half that needs corpus-wide
statistics we do not have while streaming files one at a time. All the client
must supply is the other half per chunk: term frequency, saturated and
normalised by length. That is a dozen lines of standard library, so pulling in
fastembed (and its model downloads) would buy nothing.

Why the weights are saturated (raw counts are not enough)
---------------------------------------------------------
Until Dec 2026 the values were plain counts. A test file that mentions
`parse_invoice` thirty times then scored thirty times higher than the one place
that defines it, and long chunks beat short ones simply by being long. Measured
on 55k chunks of three projects, lexical search alone put the defining file
first for 16% of exact identifier queries; with the BM25 formula below, 94%.

The hashing trick
-----------------
Qdrant sparse vectors are (uint32 index -> float weight) pairs, so tokens must
become integers. We use CRC32 rather than Python's built-in `hash()`, because
`hash()` on strings is randomly salted per process: identical text would embed
to different sparse ids on every run, so nothing would ever match. Determinism
across runs and machines is a hard requirement here, not a nicety.
"""

from __future__ import annotations

import re
import zlib
from collections import Counter

from .config import SparseConfig

# Split on anything that is not alphanumeric or underscore.
TOKEN_SPLIT = re.compile(r"[^A-Za-z0-9_]+")
# camelCase / PascalCase boundaries, including acronym runs like `HTTPServer`.
CAMEL_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

# BM25 at its textbook settings. The average length is a constant because a
# chunk is weighted before the corpus is known; results are the same anywhere
# between 150 and 250 (chunks average ~130 weighted terms).
BM25_K1 = 1.2
BM25_B = 0.75
AVERAGE_LENGTH = 250.0
# Every indexed text opens with one line saying what it is: `path :: function
# name`, `path :: heading`, or a memory's title. Those terms count this many
# times, which is what makes the definition outrank its callers.
FIRST_LINE_WEIGHT = 3

# Words so common in code that they carry no discriminating signal.
STOPWORDS = frozenset(
    """
    the a an and or if is are was were be been being to of in on at for with by from as
    this that these those it its not no yes do does did done have has had will would can
    could should may might must return returns import from export default const let var
    function def class self this new public private static void true false null none
    """.split()  # noqa: SIM905 -- multiline string reads better than a 60-item literal
)


def _count(text: str, cfg: SparseConfig, weight: float, counts: Counter[str]) -> None:
    for raw in TOKEN_SPLIT.split(text):
        if not raw:
            continue
        lowered = raw.lower()
        if len(lowered) < cfg.min_token_len or lowered in STOPWORDS:
            continue

        # Keep the whole identifier: exact-symbol search depends on it.
        counts[lowered] += weight

        if cfg.split_identifiers:
            # ...and also its parts, so "user repository" finds UserRepository.
            parts = [p for chunk in raw.split("_") for p in CAMEL_SPLIT.split(chunk)]
            if len(parts) > 1:
                for part in parts:
                    lp = part.lower()
                    if len(lp) >= cfg.min_token_len and lp not in STOPWORDS:
                        # Sub-tokens weigh less than the full identifier: an
                        # exact match should always outrank a partial one.
                        counts[lp] += 0.5 * weight


def build_sparse_vector(text: str, cfg: SparseConfig, *,
                        bm25: bool = True) -> tuple[list[int], list[float]]:
    """Return (indices, values) for one chunk or query, ready for Qdrant.

    bm25=False gives plain counts, which is what stored memories keep: on 254
    real memory searches BM25 weights lowered MRR by 0.036 (95% CI 0.019-0.064)."""
    counts: Counter[str] = Counter()
    first, _, rest = text.partition("\n")
    _count(first, cfg, FIRST_LINE_WEIGHT if bm25 else 1, counts)
    _count(rest, cfg, 1, counts)

    if not counts:
        return [], []

    # Cap the vocabulary per chunk. A long file otherwise produces a huge sparse
    # vector dominated by incidental words; the most frequent terms are the
    # ones carrying the topic.
    top = counts.most_common(cfg.max_tokens_per_chunk)
    length = sum(count for _, count in top)
    norm = BM25_K1 * (1 - BM25_B + BM25_B * length / AVERAGE_LENGTH)

    indices: list[int] = []
    values: list[float] = []
    seen: set[int] = set()
    for token, count in top:
        weight = count * (BM25_K1 + 1) / (count + norm) if bm25 else float(count)
        # Mask to 31 bits: Qdrant wants uint32, and this avoids any sign
        # ambiguity across client versions.
        idx = zlib.crc32(token.encode("utf-8")) & 0x7FFFFFFF
        if idx in seen:  # hash collision -- merge rather than emit a duplicate
            values[indices.index(idx)] += weight
            continue
        seen.add(idx)
        indices.append(idx)
        values.append(weight)

    return indices, values
