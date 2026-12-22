## README

**Judge a change on your own searches.** Claude Code's transcripts already hold
every rememory search, its results, and what the agent opened next.
`scripts/eval_replay.py` turns them into a test set and replays it:

```
uv run scripts/eval_replay.py mine                 # build or update the test set (under a minute)
uv run scripts/eval_replay.py run --save before    # score a fixed sample, with and without reranking
#   ... change the model, the ranking or the config ...
uv run scripts/eval_replay.py run --save after
uv run scripts/eval_replay.py compare before after # wins, losses, and whether it could be noise
uv run scripts/eval_replay.py cost                 # what each tool's results cost in context
```

`run --config "wide:candidates=30"` tries a setting without editing anything,
and `--all` uses every labelled query. A default run takes one to four minutes,
nearly all of it reranking. The test set stays in `data/eval/`, which
is gitignored: it contains your real queries and file paths.

## ARCHITECTURE

### Replaying real searches (`scripts/eval_replay.py`)

`tests/eval_retrieval.py` is a guard rail: a small golden set over this repo,
which fails when retrieval breaks. It cannot say whether a new model is better
on real work. The replay can, and logs nothing in the hot path, because the
transcripts already have the data.

**Labels are inferred, so they are biased, and the tool keeps the kinds apart.**

| Label | Meaning | Trust |
|---|---|---|
| inside | the agent opened a file, or cited/updated a memory, that the search returned | relevant, but favours the ranking that was live: agents pick from what they are shown |
| outside | it opened something the search did not return and its context had not mentioned | a likely miss; roughly half are the agent moving on, so files must share a word with the query |
| lookup | it grepped for a definition, and grep's output names the file | unbiased and exact, but only speaks for identifier queries |

Read the *difference* between two configurations on the same queries, not the
absolute score: today's index also holds files and memories that did not exist
when the query was asked. Intervals resample whole agents rather than queries,
because one agent's queries are about one topic. "Better" needs both the
interval and the sign test to agree.

**Baseline, 23 Dec 2026** (375 queries, one machine, top 10, 0.6B models):

| | top hit is a target | MRR | R@5 | p50 |
|---|---|---|---|---|
| definition lookups, reranked | 81% | 0.85 | 0.89 | 2.1 s |
| definition lookups, not reranked | 49% | 0.63 | 0.85 | 0.4 s |
| memories, reranked | 31% | 0.48 | 0.59 | 1.7 s |
| memories, not reranked | 32% | 0.48 | 0.53 | 0.2 s |

The reranker clearly earns its time on identifiers. On memories it does not
change the first hit, only slightly what makes the top five, and that gain leans
on inside labels it helped to create. Natural-language code search has only 17
labelled queries here: too few to choose an embedding model for code on.

Two settings were tried on 98 of those queries. Reranking 20 candidates instead of
10 took 2.7 s longer with no clear gain. Asking for 6 results instead of 10 halved
the tokens (15.3k to 7.5k), left the first five alone, and cost 3 points of R@10.

The latencies are from a busy machine. Almost all of the reranker's share was
per-request overhead inside Ollama (its `load_duration`, 0.2-0.6 s with the model
already in memory) rather than scoring (0.03-0.12 s).

The `cost` report counts a result once when written to the prompt cache (1.25x)
and 0.1x for every later turn that re-reads it, until compaction. Tokens are
estimated at 2.1 characters each, measured from how much the context grew after
search results that arrived alone (in the older, indented format; compact output
may run slightly higher).
