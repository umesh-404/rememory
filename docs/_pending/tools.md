## README

**Search results are sized for the model.** `search_code`, `search_docs` and `search_memory` return the
best hits in full and the weaker ones as an `excerpt`, about 12,000 characters of text in all. Whatever was
cut is one call away: `get_symbol`, `get_memory`, or the file at the given lines. Pass `detail="concise"`
to get excerpts only.

**Tools load on demand.** Claude Code shows Claude only the tool names and a short introduction at startup
and loads the rest when needed. `search_memory` and `store_memory`, the two used in most sessions, are always
loaded. To defer those too, set `"alwaysLoad": false` on the rememory entry in your MCP configuration.

**Deleting a memory always asks you**, in every permission mode, even if you allowed the tool. Unattended
runs (`claude -p`, `dontAsk`) cannot delete; they can still `retire_memory`, which keeps the history.

## ARCHITECTURE

**Tool surface (Claude Code tool search).** At startup the client sees tool names and the server
`instructions`; a description is found by matching the start of its text, and `instructions` plus the
descriptions of upfront tools are cut at 4,096 characters. Hence: `instructions` lists every tool family,
key words first, with nothing in it that varies between sessions; each description opens with the words an
agent would search for. `_meta["anthropic/alwaysLoad"]` is on `search_memory` and `store_memory` only.
Over 45 days of transcripts (789 sessions that used rememory) they appeared in 60% and 83% of sessions,
against 15% for `get_briefing` (the hook usually injects it) and 2% for `search_code`. Together they cost
about 1,200 tokens upfront.

**Result size.** `server._pack` spends `BODY_BUDGET` (12,000 characters) on whole bodies in rank order. The
top hit is always whole; a hit the reranker scores below 0.3 is always an excerpt. Measured on 21 real
queries, mean characters per answer, before and after: memory 15,900 -> 12,700, code 25,600 -> 9,900, docs
23,900 -> 11,200. The largest fell from 50,400 (past the 50,000 at which Claude Code writes a result to a
file instead of showing it) to 16,900. `SearchResult.to_dict` decides which fields the model sees.

**Why validation problems are still `REJECTED: ...` results, not `isError`.** In those transcripts agents
called the same tool again within five calls after 97% of rejected `store_memory` calls, so an error flag has
little left to improve, and the end-to-end test matches on the prefix.

**Index lock.** The server syncs in a daemon thread, so a client closing mid-sync ends the process with
`data/.index.lock` still there, even on a clean exit. The lock holds the owner's pid; a lock whose owner is
gone is taken over at once, and the five-minute age rule remains for pids that cannot be judged. A killed
sync corrupts nothing: a file caught between its delete and its write has no points, so the next sync sees
it as new and indexes it.
