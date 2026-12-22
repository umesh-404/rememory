---
name: review
description: Check the memories most likely to be stale and correct them
argument-hint: "[project or memory id]"
disable-model-invocation: true
---

Work through rememory's `review_memories` for this project (or for: $ARGUMENTS), so that what the
next sessions are told is true.

A flag is a reason to look, not a verdict. For each one, read what the memory claims (`get_memory`
has the full text), compare it with the code, docs and newer memories, and settle it: confirm,
update, or retire. Confirming silences the flag, so it should mean that you checked. What cannot be
settled from the repository, such as a vendor's price or something only the user knows, is a
question for the user.

The list is ordered by strength of evidence, and the first entries matter most. When there are more
than a handful, the `rememory:memory-curator` agent can do the checking and return verdicts with
their evidence, which keeps the reading out of this conversation; making the changes stays here.

Finish with what changed and why, one line each, and what is left (`total` counts every flag).
