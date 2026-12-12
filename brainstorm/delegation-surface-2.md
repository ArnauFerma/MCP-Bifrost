# Widening the delegation surface, round two — what is *still* undelegated

**Status: Tier 1 and Tier 2 implemented in v0.1.12.** Written by an
independent Opus review against v0.1.11 on `Hoenir`, as the successor to
`brainstorm/delegation-surface.md` (v0.1.7). Everything that document
proposed had already shipped by the time this one was written: read-only
tools and `classify_symbols` (0.1.9), semantic review reachable from a real
client (0.1.10), bounded retry on `verify` (0.1.11). None of it is restated
here.

Kept as the working record this project's convention asks for
(`brainstorm/README.md`) — what was proposed, judged, and why — even though
by the time this file was committed every Tier 1/2 item below had already
been built. The measured claims (Java's per-write subprocess count, the
Vör label bug) held up under implementation; the two open questions in §5
and §3.3 are still open.

---

## 1. The frame, narrowed

The predecessor asked "what else can the worker do?" and answered it by
adding *new kinds* of call. That surface is now largely taken: reading,
classifying, reviewing and writing are all delegated, and the ruled-out list
(choosing targets, writing instructions, authoring prose, multi-turn
autonomy) still holds and still holds for the same reasons.

What is left is a different question, and it is the cheaper one:

> **The worker already produces work the orchestrator never receives, and
> already-built gate machinery is wired to only some of the paths that
> could use it.**

Almost every candidate below is of that shape. That is deliberate — per the
brief's own rule, a candidate that reuses `fix_symbols`' fan-out, `_run`'s
retry loop, or `revert(path, blob_before)` is structurally free, and a
candidate needing new infrastructure has to justify itself against an
architecture question (§5) that is still open.

Two costs are counted for every candidate: orchestrator tokens/turns saved,
and what gate could catch the worker being wrong. A third is counted where
it applies: **subprocess spawns per write**, because JS and Java are
already over the project's own threshold.

---

## 2. Tier 1 — implemented

### 2.1 `verify` on the three write paths that did not have it — **done**

`verify` existed on `fix_symbol` and `create_file` only. `fix_range`,
`insert_symbol` and `insert_case` could not be gated on a caller-supplied
check at all, and `patch_group`'s dispatch table only forwarded `verify`
for the two tools that already had it.

**What it saves.** An insertion that compiles and does nothing used to come
back `OK +12/-0`, and the orchestrator had to run the suite itself, read
the failure, work out which of the batch caused it, and re-issue.

**The gate.** It already existed in each function: `_generate` and
`_insert_case` both already called `revert(path, applied.blob_before)` when
the symbol-set/case-set gate failed. Adding `verify` inserted one more
rejection after that one, with the rollback verb already in scope.

**Why `fix_range` was the most valuable of the three, not the least.** It
is the thinnest-gated write path in the system: `op != "fix_symbol"` skips
`check_extraction`, `check_single_symbol` *and* the post-write
`check_symbol_set`. Its only gates were size, offsets, syntax and
Heimdall — `verify` is the only gate that restores parity.

Shipped: `mcp_bifrost/engine.py` (`fix_range`, `insert_symbol`/`_generate`,
`insert_case`/`_insert_case`), `patch_group`'s dispatch table, and the
matching `server.py` tool schemas. Tests: `tests/test_tier_upgrades.py`.

### 2.2 Retry on the gates whose rejections are actionable, not only on `verify` — **done**

0.1.11's changelog stated the restriction plainly: *"only a `verify`
failure retries, because it is the only one that hands back a reason a
second attempt could act on."* That claim was too strong. `check_syntax`
returns the language's own parser error with a line number.
`check_single_symbol` returns *"block defines 2 symbols, expected 1"*.
`check_symbol_set` returns *"expected 1 new symbol(s), got 2"*.
`check_substance` names exactly which calls vanished. Each of those is a
more specific, more actionable reason than a 4,000-byte truncated pytest
dump.

**What it saves.** The most common worker failure modes — the helpfully
added sibling function gate 2 was built for, a dropped brace, a stray
fence — used to terminate the call and hand the problem back to the
orchestrator. This converts the majority of gate rejections into something
the orchestrator never sees.

**The gate.** Unchanged. The retry loop is the *same* loop: `_run` (and now
`_generate`/`_insert_case`) already carry an `attempt_context`, a counter
and `self.verify_retries`, and already revert between attempts so offsets
stay valid. Shipped as a shared `_reject()` closure inside each of the
three functions, plus a module-level `_RETRIABLE_GATES` set.

**Where the line was drawn, exactly as scoped.** Retry:
`syntax`, `single_symbol`, `symbol_set`, `case_set`, `substance`,
`new_calls` (§3.2), `nonempty` (create_file only). Do **not** retry:
`heimdall` / `heimdall-restore` (a blocked credential is not a thing a
second generation fixes), `budget`, `offsets` (the file changed underneath
us — re-resolve, don't regenerate), `extraction` (our own bug, checked once
before the loop even starts), and `semantic_review` (a reviewer that
rejects on principle would burn the whole retry budget every time, and
reviewing the retry is a second reviewer call per attempt).

Shipped in `mcp_bifrost/engine.py`'s `_run`, `_generate`, `_insert_case`,
and `create_file`. Tests: `tests/test_tier_upgrades.py`
(`RetryOnSingleSymbolGateTest`, `RetryOnSubstanceGateTest`).

### 2.3 A multi-file fan-out for the cheapest read-only tool — **done, narrowly**

`describe_symbol` and `summarise_file` took one target each, so "summarise
these twelve files" cost twelve MCP round trips — each one a full
assistant turn plus a tool result, which dwarfs the tokens.

**The cost distinction that decided the shape.** These are not equally
cheap per language: `summarise_file` calls **no adapter method at all** —
it reads bytes and sends them. A multi-file fan-out costs zero subprocesses
in every language, including Java. `describe_symbol`/`classify_symbols`
call `find()`/`symbols()`, one extraction per file —
`brainstorm/calibration-java.md` Finding 3 measured that selecting 30 cases
from 122 Java files took roughly as long as making all 30 API calls,
because extraction is ~1s/file and runs serially before any call goes out.

**What shipped.** `summarise_files`, fanning out over `summarise_file`
unconditionally — reuses `classify_symbols`' `ThreadPoolExecutor` pattern
verbatim, including collecting rejections off the pool thread (PatchLog's
connection is single-threaded).

**What did NOT ship, deliberately.** A symbol-level fan-out
(`describe_symbol`/`classify_symbols` across many files) — that needs the
enumeration step to run *inside* the same pool as the worker calls, or
Java's fan-out is dominated by a serial scan, which is a real design
constraint discovered by measurement, not a preference. Left for a future
round once that's worth the added complexity.

Shipped: `Engine.summarise_files`, `server.py`'s `summarise_files` tool.
Tests: `tests/test_tier_upgrades.py::SummariseFilesTest`.

### 2.4 The worker's `why`, surfaced on success — **done, labelled as a claim**

Every `WorkerResult` carries `why`. It was stored as `rationale` in the log
and exported by `export_docs`, but never reached the orchestrator —
`Outcome.render()` returned `f"OK {self.diff_stat}"` for anything with a
diff stat.

**The honest caveat, kept.** It is the worker's self-report on its own
work — "a worker marking its own homework is not a gate" applies to
reading as much as to writing. A confidently wrong `why` is worse than
blindness, because blindness at least announces itself. Two things made it
defensible anyway: it is not load-bearing (the write already passed every
gate before `why` is shown, so it informs, it does not authorise), and it
is labelled explicitly as the worker's own claim rather than this tool's
verdict — `OK +3/-1 — worker: <why, truncated to ~160 chars>`, never bare.

Shipped: `Outcome.why` field, `Outcome.render()`, populated on every
successful write path (`_run`, `_generate`, `_insert_case`, `create_file`,
`_land`). Tests: `tests/test_tier_upgrades.py::WhySurfacingTest`.

---

## 3. Tier 2 — implemented

### 3.1 One `verify` per batch, with whole-batch rollback — **done**

`fix_symbols` — the tool the project exists for — had no `verify` on any
path. Forty per-target verifications would be absurd; **one** run after
all forty writes land is not, and its failure mode is exactly the
transaction `patch_group`'s `_abort` already implements.

**Where it stops, kept honest.** Which of the forty broke it is a
bisection, and bisection is N/2 test-suite runs — a real cost with an
unbounded worst case, not smuggled in behind an all-or-nothing gate.
Shipped the all-or-nothing version only; attribution is left to the caller,
which can re-run the batch in halves through the same tool if it wants to
localise the failure.

Shipped: `Engine.fix_symbols(..., verify=...)`, reusing `_abort` directly
rather than building a second rollback path. Tests:
`tests/test_tier_upgrades.py::FixSymbolsBatchVerifyTest`.

### 3.2 The callee-existence check gate 1 has been owed since day one — **done, off by default**

`docs/architecture.md` §5 named it: *"Cheap future mitigation: check that
every `$this->x(` and `Class::x(` in the new block exists in the symbol map
`extract.php` already produces."* It had never been built.

**The narrow version that survives contact with reality.** A general
callee-existence check fails closed wrongly and often — inherited methods
live in a parent class the file's own symbol map does not contain, and
dynamic dispatch defeats it entirely. Restricting to calls the edit itself
**introduced** (present in the new block, absent in the old one) narrows
the question to the one RF-13 actually found: did the worker invent a
function that does not exist, rather than legitimately call one that lives
elsewhere.

Shipped as `gates.check_new_calls_exist` plus `Engine(callee_gate=False)`
(env: `BIFROST_CALLEE_GATE`), armed for `fix_symbol` only — `before_syms`
was already being computed there for the symbol-set gate, so the known-name
set costs nothing extra to build. **Off by default, like `substance_gate`**:
its false-positive rate on real code has not been measured yet, and that
measurement should happen before anyone turns it on for bulk use. Tests:
`tests/test_tier_upgrades.py::CalleeGateTest`.

### 3.3 Vör: the label the whole training corpus depends on was never written — **fixed**

`vor.py`'s `interactions` table has `gate_outcome` and `porta` columns.
**Nothing ever wrote them.** The one call site (`_vor_record`, now renamed
in spirit if not in name) fired immediately after `self.worker.run(...)`,
before any gate had run.

`brainstorm/training-data-format.md` names filtering on
`gate_outcome == "ok"` as the entire reason `meta` exists, and as the
precondition for preference-style training on an `ok`/`rejected` pair for
the same input. As it stood, every row in the training corpus was
unlabelled, and the label was being computed a few lines later and
dropped.

**What shipped.** `vor.record_interaction` now returns the inserted row's
id; a new `vor.update_outcome(id, gate_outcome, porta)` labels it once the
gate's decision is known. Every one of the eight `_vor_record` call sites
in `engine.py` (`_run`, `create_file`, `_generate`, `_insert_case`,
`_query`, `classify_symbols`' `one()`, `_review`, `_prepare_batch`/`_land`)
now threads the returned id to a matching `_vor_finish` call at its
terminal branch. Tests: `tests/test_vor.py` (unit level, `record_interaction`
/ `update_outcome`) and `tests/test_tier_upgrades.py::VorGateOutcomeIntegrationTest`
(engine-level wiring, end to end).

**The delegation candidate this gated, still not started.** The only
genuine Vör delegation is the distilled worker itself — the only proposal
in this document that makes the JS/Java latency problem *better*, since a
local endpoint via `BIFROST_WORKER_BASE_URL` removes the network round trip
entirely and needs no code change to use. It depends on training data that
could not be filtered until this fix landed. Still Tier 2 pointing at a
precondition, now cleared rather than open.

---

## 4. Ruled out deliberately, not by omission

**Letting the worker choose the `verify` command.** Superficially
attractive: the worker could infer `pytest tests/test_foo.py` from a path.
The failure mode is a command that passes trivially — `php -l` against the
wrong file exits 0, a glob matching nothing exits 0 under most runners.
That is a check that cannot fail, which is the exact pathology RF-1 deleted
a gate over and the one rule `brainstorm/README.md` asks of contributors.
**Delegating the choice of check is delegating whether the check can
fail.** The orchestrator writes the `verify` string, or there is no
`verify`.

**The worker as a Heimdall supplement** ("does this look like a
credential?"). Self-defeating by construction: the payload has to cross
the boundary to be judged, and stopping it from crossing is Heimdall's
entire job.

**Best-of-N: generate three candidates, have the worker pick.** Nothing in
`gates.py` can rank — every gate returns `GateResult(ok: bool)`, pass or
fail, and two candidates that both pass are indistinguishable to every
mechanism in the system. N× cost, no gate, no discrimination.

**Worker-curated training data** (dedup, quality scoring, difficulty
labelling of Vör's corpus). The gate that would catch a bad curation
decision is a training run, which is the most expensive check imaginable
and arrives months later. The cheap part of curation is SQL, and the
quality label is already produced for free by the gate that already ran —
§3.3 is about *recording* it, not inferring it.

**Everything §4 of the predecessor ruled out** — target selection,
instruction authoring, prose docgen, multi-turn autonomy — stands
unchanged, for the reasons given there.

---

## 5. What none of this decided: the persistent-process question

`CLAUDE.md` records it as open and it stays open here. Nothing implemented
in this round adds an adapter subprocess call to the happy path of any
write — §2.2's retry adds a whole second write attempt, but only on the
failure path, and shares `self.verify_retries` rather than getting a
budget of its own.

Two things worth adding to the record from this round:

**The measured latency figures almost certainly exclude the worker call.**
JS-2 and JV-2 were both specified against a stub worker, and JV-2's own
results noted that calibration against a real worker had not happened yet.
So JavaScript's 3.0s and Java's 5.9s are local subprocess cost, and real
per-write time is those figures **plus** the ~2.6s worker round trip —
roughly 5.6s and 8.5s. That makes the threshold breach substantially worse
than `CLAUDE.md` states, and it should be verified before anyone reasons
further from those numbers.

**Candidates that add worker calls add to the dimension that is already
parallelised** (`fix_symbols`/`classify_symbols`/`summarise_files` already
fan calls out six ways); **candidates that add adapter calls add to the
dimension that is already over threshold** (JS and Java each spawn an
interpreter five times per `fix_symbol` write: `symbols()` to resolve,
`count_symbols` twice for gates, `validate` inside `apply_block`,
`symbols()` again post-write). Nothing shipped in this round touches that
second dimension. The largest single efficiency win available to this
project is still not a delegation at all — three of those five spawns are
asking the same interpreter about the same file — and nothing here should
be read as deciding whether that is fixed by folding calls together or by
a persistent process.

---

## 6. How much is genuinely left, after this round

Very little, and that should be said plainly rather than padded. Both
rounds of this document opened by asking "what new kind of task can move to
the worker" and closed by finding the answer was "none, but here is
machinery built for one path and not wired to its neighbours." That seam
is now largely closed. What remains open is not a delegation question:
whether a distilled local worker is achievable (§3.3, now measurable) and
the persistent-process decision (§5) are both architecture calls with
numbers attached, not proposals waiting on a gate design.
