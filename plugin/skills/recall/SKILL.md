---
name: recall
description: What does rememory know about a topic?
argument-hint: "<topic>"
disable-model-invocation: true
allowed-tools: mcp__plugin_rememory_rememory__search_memory mcp__rememory__search_memory mcp__plugin_rememory_rememory__get_memory mcp__rememory__get_memory mcp__plugin_rememory_rememory__search_docs mcp__rememory__search_docs mcp__plugin_rememory_rememory__find_project mcp__rememory__find_project
---

Tell the user what past sessions recorded about: $ARGUMENTS

Search memory in this project first, then across all projects if that is thin, and open the full
text of whatever carries the answer. The project's docs are worth a search when the question is
what was specified rather than what was learned.

Give the answer itself, then where it comes from: memory ids, how old they are, and how the fact
was known at the time (`evidence`). Say so when entries disagree, look outdated, or do not really
cover the question. "Nothing recorded" is a useful answer; a stretched match is not.
