# The central register — decisions, and why

Written during the session that built steps 1–3. The decisions below came out
of a conversation rather than the code, so they are recorded here before they
are lost.

## The problem

One person, several machines, several projects, one MCP server process per
project. Each writes its own local SQLite log. Nothing aggregates. Later,
possibly, several *people* — each on their own machine, some at home —
wanting the same thing pooled for an organisation.

## The decision that shapes everything else: two datasets, not one

| | operational log | Vör |
|---|---|---|
| file | `<project>/.bifrost/history.db` | `<install>/training-data/vor.db` |
| holds | numbers, paths, instructions, gate outcomes | **the source code itself** |
| purpose | what did this cost, which gate rejects most | training a smaller worker model |
| identity | **keeps** machine + project | **keeps project only** |
| default | on | off |

They were already two files with two switches. That is not a compromise
engineered after the fact — it is the shape the system already had, and it
means "pool the statistics, don't pool the code" costs nothing to support.

## Identity: what each dataset carries, and why

**The operational log keeps `machine` and `project`.** "What did this box
cost me" is the entire question it answers; without the tag there is no
answer. Added in step 2, before any collector existed, because a row written
without an origin can never be re-attributed.

**Vör keeps `project` and nothing else.** Machine, operator and person are
useless for training: a fine-tuning pair is (input, output) and identity
contributes nothing to it. `project` is kept for exactly one reason —
**revocability**. Without a grouping key the only possible deletions are
"everything" and "nothing", so a later "take my repo out" is unanswerable.
That is a delete handle, not traceability.

Two known weaknesses of that key, accepted deliberately:

- `project_id` falls back to the directory name when there is no git remote,
  so two remote-less projects with the same basename collide.
- A renamed or moved repository yields a new key, so deleting "the project"
  misses rows filed under the old name.

## What Vör must keep besides the code

Identity is droppable. Data-describing metadata is not, and one field is
load-bearing:

- **`gate_outcome` / `porta` — the training label.** Whether that response
  passed the gates or which one rejected it. In one measured session, 53 of
  165 responses were rejected. Without this column a third of the corpus is
  indistinguishable negative examples, and training on it teaches the model
  to reproduce the failures.
- **`prompt_ver`** — the system prompt changes; responses produced under an
  older contract teach the wrong one.
- **`mode`** — transform, query and review are three tasks with three
  prompts. Untagged, one model is trained badly on all three.
- **`lang`, `model`** — to balance by language and to distil from the better
  model rather than averaging two.

## What anonymisation does not buy

Stripping identity is right on data-minimisation grounds. It does **not**
make a pooled corpus safe: `payload` *is* the source code. Removing "which
machine" from a row holding a whole function from a private repository barely
changes the exposure.

Two consequences:

1. For an organisation the real question stays "should this code be pooled at
   all", which is a per-project consent decision, not something
   anonymisation solves.
2. The corpus is less anonymous than the schema suggests. There is no
   file-path column, but **instruction text routinely names paths** — in
   practice nearly every call does.

## Consent — the fault found in the existing design

`vor.warning_banner()` is prepended to a *tool response*, so it reaches the
orchestrating model and depends on that model relaying it. Its own docstring
already names the risk: a warning an agent reads and does not relay creates
the appearance of consent that was never given.

**That failure was then demonstrated in the session that wrote this.** The
banner fired on the first tool call; it was relayed hours later, buried in a
summary, long after recording had begun. The mechanism worked as designed and
the design was not good enough.

Changing the frequency does not fix it, because the channel is the problem —
and "every time the MCP loads" is rarer than it sounds: the server starts once
per client session and stays up. Two processes on this machine had been up 11
and 25 hours.

Worse: **the marker file is a `touch`.** Nothing prevents an agent from
enabling Vör, and afterwards there is no evidence a human ever agreed.

### The fix (step 6)

Consent moves to **the moment of enabling**, the only point at which a human
is reliably present and reading:

1. `mcp-bifrost-vor enable` prints the full explanation — that actual source
   code is recorded, where it is written, and the sync destination if one is
   configured — and requires typed confirmation.
2. The marker file stops being empty. It records what was agreed to and when,
   so "was consent given" is answerable and an agent-created marker is
   distinguishable from a human one.
3. `status` reports Vör's state, because that is a surface the human actually
   invokes and reads.
4. The runtime banner remains as a backstop, but repeated per call rather than
   once per process. This reverses `vor.py`'s original reasoning that
   repetition gets habituated past — habituation applies to the *model*, and
   the cost of the model tuning it out is lower than the cost of the human
   never hearing it once.

## Collector: append-only, and why deletion is not an endpoint

The collector ingests and never serves rows back over HTTP. An endpoint that
could also read would turn one leaked token into disclosure of every
machine's code. Reading is local — `sqlite3`, or `mcp-bifrost-report`.

Deletion by project is therefore also **a local operation on the collector
host**, not an HTTP route. Slightly less convenient; keeps the remote attack
surface at exactly one write-only endpoint.

## Multi-person, deferred

Per-client tokens mapping to an operator identity were designed and then set
aside: with identity dropped from Vör and the operational log serving one
person's own machines, a single shared token on a private network is
adequate. The mechanism is worth building when there is a second person, not
before. What must not be deferred is anything unbackfillable — which is why
the identity columns landed in step 2 regardless.

## Build order

1. **done** — Vör's write guards catch `sqlite3.Error`, not just `OSError`.
   Contention is the normal case once one installation serves several
   projects, and a locked database was surfacing as a failed patch.
2. **done** — `machine` / `project` on `patches` and `health`, plus a
   `sessions` table. Landed before any collector existed, because origin
   cannot be backfilled.
3. **in progress** — `mcp-bifrost-collector`. Loopback by default, refuses a
   non-loopback bind with no token, append-only, `UNIQUE(machine, id)` so a
   retry cannot duplicate. Carries a fourth table, `interactions`, with
   `project` and deliberately no `machine`.
4. **next** — `mcp-bifrost-sync`. Local-first: the write path never touches
   the network, and a separate timer ships unsent rows with a high-water
   mark. Two shapes, not one — the statistics path stamps `machine`, the Vör
   path does not.
5. `mcp-bifrost-report` over the central store.
6. **Consent at the moment of enabling**, per the section above: an `enable`
   command that explains and requires typed confirmation, a marker file that
   records what was agreed and when, Vör's state in `status`, and the runtime
   banner repeated per call rather than once per process. Only then does the
   Vör half of sync get switched on.

Steps 1 and 2 were worth doing whether or not the rest is ever built: one
fixed a live bug, the other closed a gap that could not be closed later.
