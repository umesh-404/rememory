---
name: dream
description: Consolidate memory by proposing merges and corrections for the user to approve
argument-hint: "[project]"
disable-model-invocation: true
---

Run a consolidation pass over this project's memories (or: $ARGUMENTS). Over months a store collects
near-duplicates, half-superseded decisions and facts that quietly contradict each other. Searches
then return several versions of one truth. This pass finds them and proposes repairs. The user
decides, and nothing in memory changes before that.

`consolidation_candidates(project)` returns groups worth judging. Similar is not the same as
redundant: parts of a series, one lesson in two contexts, or a decision and its later exception often
belong apart, and leaving a group alone is a normal result. Where entries disagree, find out which is
true now from the code, the docs and the dates; merging them into a compromise loses both.

A proposal (`propose_memory_change`) is worth queueing when it leaves the store smaller or truer
without losing a fact, a reason or an identifier someone may search for. State the evidence, because
the user judges from that. Pass the group's `group` value with every proposal, and record a group that
is fine as it is with action "keep": judged groups are not offered again. Many groups can go to the `rememory:memory-curator` agent, which can
propose but not apply. `list_proposals` shows what is already waiting, so that nothing is queued twice.

Then show the user the open proposals: what changes, what disappears, and why. Call `apply_proposal`
only for those they approve, by name or as a clear "all of them", and `reject_proposal` for those they
turn down. Anything they do not answer stays queued for another day.
