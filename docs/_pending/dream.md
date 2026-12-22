## README

### Cleaning up old memories (`/rememory:dream`)

After a few months a busy project holds hundreds of memories, and some of them repeat each other,
were corrected by a later one, or describe code that has since been deleted. The consolidation pass
works through those with you:

1. Claude asks rememory for a small batch of candidates, checks them against the code, and queues
   proposals: merge, update, retire, confirm, or keep as it is.
2. `list_proposals` shows each one with the text before and after.
3. You approve or reject them one by one. **No memory changes before that.** Claude Code shows a
   permission prompt for every `apply_proposal`, even in auto mode or with permissions bypassed,
   and the proposal's name says what it does (`12-retire-1a2b3c4d-old-queue-notes`). Other MCP
   clients use their own approval rules, so do not set `apply_proposal` to always-allow there.

Nothing is deleted: a merged or retired memory stays readable by its id. If a memory changes while
a proposal waits, the proposal is dropped as stale. What you kept or rejected is not offered again
until one of those memories is rewritten, so you can stop after any batch and go on another day.

rememory never starts this by itself, because it spends your tokens. The briefing mentions waiting
proposals and, at most one day a week, that many memories have piled up since the last pass.

## ARCHITECTURE

### Consolidation (`memory_mcp/dream.py`)

rememory finds, the calling Claude judges, the user approves. There are no model calls in the server.

**Finding** (`find_groups`) reads Qdrant and git only:

| Kind | Evidence |
|---|---|
| `replaced` | a newer memory names an older one's id after "corrects", "supersedes", "amends"... Active voice only: "superseded by" is a note already corrected |
| `duplicate`, `cluster` | Qdrant's distance matrix over the stored vectors, corrected for hub memories (closeness relative to each memory's usual closeness) plus shared rare words. Raw cosine ranked one vendor's weekly emails above every real duplicate |
| `recheck` | the files or most of the code names in the memory no longer exist in the checked-out tree, or `recheck_after` passed. A file that merely changed is not enough; `review_memories` lists those |

Kinds are interleaved so a small batch shows each of them. Groups stay small enough to merge into
one memory (8,000 characters).

**Remembering judgements.** A proposal stores, for every memory the judge had in view, a hash of its
title and content. A pair is settled while both hashes still match; a re-check is settled per
memory. Tag edits, confirmations and staleness flags do not change the hash.

**Applying** goes through `MemoryStore`, so the supersede chain holds the old versions. Qdrant and
SQLite cannot commit together: the row says `applying` before the first write and `applied` after
the last, and every step checks whether it already happened, so running `apply_proposal` again after
a crash finishes the job once. One such crash leaves an old version marked superseded with no
successor (`store()` writes in that order); the resumed apply reactivates it and starts over.
`store(auto_supersede=False)` keeps merged text that quotes "D-9 replaces D-4" from retiring a
memory the user was not asked about.

Fixes with different error texts cannot be merged: `lookup_error` matches one `error_signature` per
memory. The table lives in `data/rememory-local.sqlite` beside claims and reservations.
`tests/test_dream.py` runs without services, or against a throwaway Qdrant with
`REMEMORY_DREAM_LAB=<url>`.
