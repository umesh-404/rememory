## README

**One search over both memories.** Claude Code keeps its own notes per repository (`~/.claude/projects/<project>/memory/`): your preferences, feedback, project background. `search_memory` now reads them too, so an agent has one place to look. A note shows up as `source: "Claude Code auto-memory note"` with its file, type and age, and with a `stale` label when it names a file that has since been deleted. rememory never writes to these notes and never copies them into its database or backups. Secrets are redacted before a note is returned. Asking for one `memory_type` searches rememory's own memories only.

Notes written before a project folder moved are found as well, once the project lists its former root.

**A briefing that caches.** The session briefing is byte-identical while the project's state is the same, and everything that changes between sessions (next free ids, index lag, file claims, stale memories) is in one last section, "Right now". Sessions in the same project can share the cached part.

## ARCHITECTURE

**`memory_mcp/automemory.py`: Claude Code's notes.**
- *Where.* The slug is the path of the repository's main checkout with every non-alphanumeric character replaced by `-` (cut at 200 characters plus a hash). Worktrees and subdirectories share it. The main checkout is read from the `.git` files, without starting git, because this runs on each search. `CLAUDE_CONFIG_DIR`, `CLAUDE_CODE_PROJECT_DIR_NAME` and `autoMemoryDirectory` are honoured, the last from user settings only: a repository can ship that setting, Claude Code obeys it only in a trusted folder, and rememory cannot see that decision.
- *Why in process, not in Qdrant.* A repository has tens of notes, a few dozen KB. Held in the server process and keyed by mtime they need no Qdrant query, no purge rule, no re-sync, no pseudo-project key, and no stored copy that could reach a backup, `review_memories` or the duplicate check. The price is that each server process embeds a project's notes once, on the first `search_memory` for that project.
- *Search.* Top 3 candidates by rank fusion of cosine and shared tokens (the same model and tokenizer as everything else), then the reranker. At most 2 notes scoring 0.1 or more are inserted after the last memory that scores at least as high, so recency and recipes-first ordering stay as they were. If the memory results carry no rerank scores, only a note containing every query word is added, last. Any failure returns the memory results unchanged.
- *`MEMORY.md`* is an index of the topic files' own descriptions, so only text in it that is not such an entry is searched.
- *Staleness* uses `_missing_refs` and `_path_history` from `memories.py`, on the returned notes only.

**Briefing order.** Prompt caching matches an exact prefix, so `build_briefing` prints no minutes or days and puts everything volatile in the last section. `LIVE_SHARE` (18% of the budget) is set aside even when that section is empty; otherwise a new claim would change how many decisions fit above it. `notices` takes one-line status strings for that section.

**Not done: hiding briefing lines that CLAUDE.md or MEMORY.md already say.** Measured on five real projects: none of 821 memory titles or ids appears in the files Claude Code loads, and no line there covers more than 28% of the words of any decision, recipe or note the briefing shows. The two stores do not overlap, so the check would only add file reads to every session start.
