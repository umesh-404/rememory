## README

**Claude Code gets more than the briefing.** With the hooks installed (by `setup`, or by the
rememory plugin; never both), rememory also helps without being called:

* **Recall on each prompt.** Up to three stored memories that answer the message are added next to
  it, each once per session. It stays silent for "yes, push it", for prompts that name no subject,
  and whenever it is not sure, which is most of the time. It runs only while both Ollama models are
  in memory, which is for about 10 minutes after any rememory search. Expect 1-2 s on prompts that
  are looked up. `REMEMORY_PROMPT_RECALL=warm` in the environment lets a prompt load the models
  (about 4 GB of GPU memory; never while another model is loaded), and `0` turns recall off.
* **Known fixes.** When a shell command fails and a stored fix's `error_signature` is in the
  output, the fix is shown with the error.
* **File claims are enforced.** An edit to a file claimed by another session or subagent is refused,
  naming the holder, the note and the minutes left. If the holder's session is unknown (a claim
  from another client), the agent is only told. A linked git worktree is a separate copy and
  never conflicts. Claims end with the subagent or session that took them.
* **Subagents** start with the project name, the latest handoff's title and other agents' claims.
* **Compaction** is told what the summary must keep: decisions, open tasks, claims, memory ids.

Other clients keep the briefing and the re-index after edits. If you switch to the plugin, run
`scripts/install_hooks.py` once: it removes the hooks it had added for Claude Code.

## ARCHITECTURE

**Hook modes.** `scripts/agent_hook.py <mode>` runs in a fresh process per event, several of them on
every prompt, edit or failed command. So a mode exits before importing anything slow: the project is
found from `projects.yaml` alone, claims need only SQLite, and `memory_mcp/recall.py` speaks REST
through `runtime.direct_urlopen`, because importing `qdrant_client` takes 2-3 s and httpx 0.4 s.

| Mode | Event | Output |
|---|---|---|
| `prompt` | UserPromptSubmit | at most 3 memories |
| `tool-failure` | PostToolUseFailure (Bash, PowerShell) | a fix whose signature is in the output |
| `pre-edit` | PreToolUse (file edits) | refusal, or a note when the holder is unknown |
| `claimed` | PostToolUse (`claim_files`) | none; records which session/subagent holds the claim |
| `release` | SubagentStop, SessionEnd | none |
| `subagent-start` | SubagentStart | mini briefing |
| `pre-compact` | PreCompact | plain text: guidance for the summary |

**Why recall needs the cross-encoder.** Replayed on real prompts, neither the cosine nor the lexical
score separated "same subject" from "answers this". So the four best fused hits are reranked and only
scores of 0.93 and up are shown; without the reranker loaded nothing is. The other half of the noise
was prompts that steer the session ("run the tests and push"): they match notes about earlier pushes
closely, so a prompt needs three words outside `NOT_SUBJECT` and must share one with the memory. The
list is English; in other languages only the score filters.

**Who holds a claim.** A claim carries the name the model chose; a hook sees `session_id` and
`agent_id`. `claim_owners` in `data/rememory-local.sqlite` joins the two and records the checkout the
holder works in. Rows that match no live claim (released, expired, taken over) are dropped with the
next claim or release. A subagent editing under its parent's claim is told, not refused: claiming and
then delegating is the usual pattern. `session_seen` holds what a session was already shown; it
expires after 14 days and is cleared after a compaction, which removes that text from the context.

**Session start is bounded.** The staleness review walks git history and every memory's files; with
~2,000 memories it takes 7 s, more on a busy machine, and past the client's 30 s limit the whole
briefing is discarded. So the hook waits 2 s for a fresh review and otherwise shows the last
finished one (`data/review/<project>.json`, minus memories confirmed or retired since), while a
detached `agent_hook.py review <project>` updates it for the next session.
