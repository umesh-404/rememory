---
name: rememory
description: How to use rememory, the local memory shared by every session on this machine. Use when looking for a past decision, fix or recipe, deciding whether something learned is worth storing, correcting a memory that turned out stale, handing work to the next session, or editing files alongside other agents.
user-invocable: false
---

# Working with rememory

rememory holds what the code cannot say: why a choice was made, what an error turned out to
be, which command sequence worked, where the last session stopped. It also indexes the code
and docs themselves. Every tool takes the `project` name; the session briefing states it, and
`find_project` resolves it from a directory.

## Looking things up

- `search_memory` before non-trivial work, because a past session may have settled the question
  or tried the obvious answer and backed out. Leave `project` out to ask whether any project has
  solved it.
- `lookup_error` when a command, test or CI step fails, before investigating. A recorded fix
  costs one call; rediscovering it costs an hour.
- `search_code` and `search_docs` find things by meaning; `get_symbol` returns one function with
  its callers. For an exact string you already know, plain grep is just as good.
- `repo_facts` for migration heads, CI gates and ID numbers, which are easy to guess wrong.
  `reserve_id` when you need the next number, so that two agents never take the same one.

A memory is a claim from the past, dated by `age_days`. When it disagrees with the code, the
project's CLAUDE.md or a newer memory, the newer source wins, and the memory needs correcting.

## What deserves storing

The test is whether a future session, with no access to this conversation, would act differently
for knowing it. Decisions with their reasons, root causes, vendor behaviour, commands that finally
worked: yes. Anything a reader gets from the code or git log in a minute, progress notes and
transcripts: no. A store full of the second kind buries the first.

`store_memory` fields that decide whether the entry still helps in six months:

- `content` stands alone: names, numbers, the reason, and what was rejected.
- `depends_on` lists the repo paths (optionally `path::Symbol`) the knowledge is about. When one
  changes, the memory is flagged for checking. Without it, nothing notices the drift.
- `evidence` says how you know: `tested`, `read-at-source`, `reported` or `inferred`. An honest
  `inferred` is useful; a guess recorded as fact is how a store goes bad.
- `supersedes` takes the id this one replaces, so the reversed decision stops being served.
- A `fix` needs `error_signature`, the distinctive error text: that is what `lookup_error` matches.
- A `vendor` fact needs `source_url` and `evidence`, and expires after 30 days by default.

If the store is rejected as a near-duplicate, the existing memory is usually the one to update.
The reply also lists `related` memories; if the new one makes any of them wrong, this is the
moment to fix it, while you know why.

Secrets, tokens and customer data do not belong in memory.

## Keeping it true

`review_memories` lists the entries most likely to be stale, with the reason. After checking one
against the code:

- `confirm_memory`: still true as written. It silences the flag, so it means "I checked".
- `update_memory`: the subject still matters but the content is wrong or incomplete. History is
  kept, and the new version gets a new id. After a file move, `fix_paths` rewrites references in
  place.
- `retire_memory`: no longer true and nothing to rewrite it into. Pass `replaced_by` if another
  memory took over.
- `delete_memory` cannot be undone; it is for entries stored by mistake.

Correcting a memory you just proved wrong is part of the task that proved it. Otherwise the next
session trusts it again.

## Handing over

`save_session` is what the next session reads first. Write it for a capable colleague with no
context: the state things are really in (including what is broken or unverified), what was decided,
the next concrete actions in order, and the few files to open first. Each save replaces the
previous handoff, so carry forward whatever is still open. Good moments are the end of the work, a
milestone, or before context runs out. Lasting knowledge goes into `store_memory`; a handoff is
soon overwritten.

## Working beside other agents

Claims are how agents in one working tree avoid overwriting each other. `claim_files` with a
stable agent name before editing shared files, folders included; `release_files` when done, so
nobody waits on finished work. A path returned under `conflicts` belongs to someone else for now:
take other work or coordinate. `force` overrides a live agent, which is the user's call.
`list_claims` shows who holds what, and is worth a look before stopping a process or running
something that rewrites many files.
