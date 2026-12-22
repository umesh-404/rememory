---
name: handoff
description: Save where this work stands so the next session can continue it
argument-hint: "[what to emphasise]"
disable-model-invocation: true
allowed-tools: mcp__plugin_rememory_rememory__save_session mcp__rememory__save_session mcp__plugin_rememory_rememory__find_project mcp__rememory__find_project
---

Save a handoff for this project with rememory's `save_session`, so that a session with none of
this conversation can pick the work up without rereading the project. $ARGUMENTS

It should tell the truth about the state: what works and how that was checked, what is broken,
half-done or unverified, what was decided and why, and the next actions in order of importance.
In `files`, name the few worth opening first. The save replaces the previous handoff, so anything
still open from the briefing belongs in it too.

If this session produced knowledge that outlives the task (a decision, a root cause, a recipe) and
it is not stored yet, store it separately. Release any files you claimed and have finished with.
Then show the user the handoff in a few lines, so they can correct it while they are here.
