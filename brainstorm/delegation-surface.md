# Widening the delegation surface — what else can go to the worker

**Status: exploration, nothing implemented.** Written on the `Hoenir`
branch, 2026-08-28, against v0.1.7 (RF-13 applied).

The question behind it: the worker is cheap and the orchestrator is not, so
every task that moves from one to the other is a saving. Which tasks can
move, and — the harder half — which of them can be caught being wrong?

"DeepSeek" throughout means *the delegated model*, whichever it is. Nothing
here depends on the vendor: the worker speaks an OpenAI-compatible endpoint
and `BIFROST_WORKER_BASE_URL` already points it anywhere.

---

## 1. The frame: the worker is a block writer

All six write-tools have one shape in common. The orchestrator has already
decided **what** and **where** — which symbol, which anchor, which
instruction — and the worker only writes the block:

| Tool | Orchestrator supplies | Worker returns |
|---|---|---|
| `fix_symbol` / `fix_range` | a located block + instruction | the rewritten block |
| `fix_symbols` | N located blocks + one instruction | N rewritten blocks |
| `insert_symbol` / `insert_case` | an anchor + instruction | one new block |
| `create_file` | a path + instruction (+ exemplar) | a whole file |
| `patch_group` | — | nothing; it is a transaction wrapper |

Everything else — choosing the targets, writing the instruction, reading the
code to understand it, judging the result — is paid for at orchestrator
rates. **That is the space left to explore, and this document is a map of
it.**

The second constraint is this project's own discipline: *nothing reaches
disk until a gate that can actually fail says so* (`brainstorm/README.md`).
So every candidate below is judged twice — on what it saves, and on what
could catch it being wrong.

---

## 2. Tier 1 — do these first

### 2.1 Test generation, gated by `verify`

**The gate already exists**, as of v0.1.7. `create_file(model_from=<sibling
test>, verify="pytest tests/test_x.py -q")` makes the worker write the test
*and* makes the test pass, or the file is deleted and the output comes back
instead of a success.

RF-13 documented exactly the failure this closes: a generated
`tests/test_rbl.py` invented function signatures that did not exist and
asserted the opposite of the specified contract, caught only because the
orchestrator happened to run the suite afterwards.

No new code. What is needed is to **use** it, and to measure whether the
worker's tests survive `verify` often enough to be worth the round trip.

### 2.2 Read-only tasks: `describe_symbol`, `summarise_file`

The structural argument, and the reason this is the cheapest expansion
available:

> **The entire gate apparatus exists to protect the file. A task that
> returns information touches no file, so it needs no gate at all.**

The worker reads a 150-line method in cheap tokens and returns three lines;
the orchestrator never loads it. That is the project's founding premise
applied to reading rather than writing — and reading is what the
orchestrator spends most of its context on.

Failure is bounded in a way writing is not: a wrong summary is noticed when
the orchestrator acts on it, and nothing has been written in the meantime.

### 2.3 Semantic review, as the gate 3 that regexes could not be

`check_substance` (`gates.py:130`) is **off by default**, and its own
docstring says why: a coarse regex gate that rejects good patches is worse
than one that is not armed. It compares sets of call names, variable names
and keywords — it cannot tell a dropped `if` branch from a refactor.

"Did this block lose logic the instruction did not ask to remove?" is
precisely the semantic judgment a regex cannot make and a model can.

The design detail that makes it honest: **the review is a separate call from
the one that wrote the block.** A worker marking its own homework is not a
gate; a second call that never saw the first one's reasoning is a genuine
second opinion.

---

## 3. Tier 2

### 3.1 Classify / filter across many symbols

*"Which of these 40 methods touch the database?"* The adapter enumerates
symbols for free (`symbols()` is AST-only, no API cost); the worker
classifies them in parallel and returns a list of names. The orchestrator
reads none of the 40 bodies.

The fan-out machinery this needs is already built and already the most
tested code in the project — `fix_symbols` runs worker calls in parallel and
writes in series.

### 3.2 A `prompt_ver` column in the log

This is the one that makes prompt self-tuning possible instead of anecdotal.

The log already records, per attempt: `instruccio`, `porta` (which gate
rejected it), `rationale`, tokens, timing. What it does **not** record is
*which prompt produced this result*. Without that, "did tightening rule 7
reduce the indentation failures?" cannot be answered from the log — only
from memory.

One column, and the existing `calibratge/registre.py` can then group
rejections by `porta` against prompt version, which is the whole feedback
loop: see where the worker needs guiding, guide it there, measure whether it
worked.

---

## 4. What should NOT be delegated, and why

Ruled out deliberately, not by omission.

**Choosing the targets** ("which symbols need this change"). The failure mode
is silent and unbounded: a missed symbol is invisible, and **no gate can
catch an omission** — every gate in `gates.py` inspects something that is
present. A bad block gets caught; a forgotten one does not.

**Writing the instruction.** That is the orchestrator's understanding of what
the user asked for. Delegating it means the worker guesses at intent, and
the gates all check *how* the change was made, never *whether it was the
change wanted*.

**`docgen` in prose.** `as_changelog` and `as_commit_message`
(`docgen.py:96`, `:139`) are pure templating on purpose — "Neither invents
anything: every line is either recorded fact or the worker's own stated
reason." `as_commit_message` explicitly refuses to let a machine write the
subject line, because it would produce *"Update 12 methods"*. There is a
narrow version worth considering — the worker may only **group and order**
entries thematically, never author a word — which preserves the no-invention
property. But it contradicts a stated principle, so it is a decision for the
author, not a default.

**Multi-turn autonomous editing.** A full agent changes the trust model:
Heimdall currently scans one payload before one send, and a worker that
loops would need every turn scanned. It also breaks the atomicity story,
where one call is one patch that lands or does not.

---

## 5. Why none of this needs an agentic worker

Every Tier 1 and Tier 2 item keeps the current one-shot shape:

    payload → Heimdall → worker → response

So Heimdall keeps covering them **by construction**, for free, and the trust
model does not change. That was the requirement this exploration started
from, and it turns out not to cost anything: the useful expansions are wider,
not deeper.

The one real functional gap against a subagent — that a subagent runs the
tests and iterates — is already half-closed by `verify` (v0.1.7). The
natural next step, if it is wanted, is a bounded retry: on `verify` failure,
send the test output back as `ctx` for one or two more attempts. That is
still not an agent; it is a loop with a counter and a gate at the end of
each pass.
