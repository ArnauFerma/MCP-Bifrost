# Calibration results, Java — 2026-08-30

30 cases, real methods from `google/gson` (cloned at HEAD,
`gson/src/main/java/**`), `deepseek-chat`, `temperature=0`, the same schema
PHP, Python and JavaScript were calibrated with. Phase JV-3 of
`brainstorm/java-javascript-final-plan.md`.

Corpus: 122 real files, 1,174 addressable symbols (`brainstorm/jv2-results.md`'s
own extraction run — zero aborts, zero self-check failures). No first-party
Java exists anywhere on this machine (`brainstorm/jv1-probes.md`,
`brainstorm/jv2-results.md` §9.9's anticipated gap) — Gson is the honest
substitute, named as such rather than presented as evidence this tool has
been proven against anything it will actually be pointed at.

## Verdict

**The premise holds for Java too — and, as with JavaScript, getting a
trustworthy number took a real harness bug, not a worker failure.** The bug
was more fundamental than either of JavaScript's regex gaps: `sig_ok` was
wrong in a way that would have scored *every* container-kind pick as a
failure, forever, on any language, the moment a calibration corpus happened
to select one.

## Final run

```
json_ok        30/30    valid JSON with out/why/diff_stat
offsets_ok     30/30    the block on disk is what we sent
syntax_ok      30/30    the resulting file passes JavacTask.parse()
sig_ok         27/27    signature intact — 3 cases correctly excluded, see Finding 1
perimeter_ok   30/30    (kept only to demonstrate RF-1 empirically — means nothing)
indent_ok      29/30    see Finding 2 — cosmetic, matches PHP's own historical record
identity_ok    10/10    ← the question that decided the project, asked again
no_loss        10/10    no original line lost on additive (phpdoc) tasks
latency        mean 2,032 ms, max 3,474 ms
tokens         in 17,613 / out 7,866 (30 calls)
corpus-scan    ~110 s to extract symbols from all 122 files before picking
               cases — Java's per-file extraction cost (§JV-1 probe 3)
               applies here too, not only to the write path
```

---

## 🔴 Finding 1 — `sig_ok` scored every container-kind pick as a failure, on any language

**First real run: 27/30, all three failures showing `sig_before: null ->
sig_after: null`.** The three fqns — `JsonToken`, `ExclusionStrategy`,
`JsonSerializationContext` — are not methods. They are whole interface and
enum *declarations* that `pick_cases`' 4–60-line filter is happy to select,
because nothing in that filter distinguishes a container from a function.
`signature()` correctly finds no `name(params)` shape in a bare interface
declaration and returns `None` for both the before and after block — and
`sig_ok = sig_before is not None and sig_before == sig_after` scores
`None`/`None` as **false**, because `sig_before is not None` is false,
regardless of what `sig_after` is.

This is not a Java-specific bug in the sense of needing Java-specific code
to fix — it is a **gap in what "not applicable" means** that happens to be
exposed by Java's corpus rather than caused by it. PHP and Python's own
calibration runs never happened to pick a class-shaped case small enough to
trigger it; JavaScript's didn't either. Interfaces and enums under 60 lines
are far more common in a typical Java codebase (Gson's `src/main/java`
alone has dozens) than a correspondingly-sized PHP class or Python class,
so Java's corpus was the one that finally exercised a code path every prior
language's calibration walked past.

**Fix:** `Case` gained a `kind` field (mirroring the `lang` field Phase 0
already added), populated from the adapter's own `Symbol.kind`. `sig_ok` is
now computed — and only reported at all — when `case.kind == "function"`;
a container-kind pick contributes no `sig_ok` key, the same pattern
`identity_ok`/`no_loss` already use for task-conditional metrics. `main()`'s
summary loop already filtered on `porta in r`, so no reporting code needed
to change to make the metric honest once the key itself stopped being
force-populated.

**What this means beyond the fix:** `brainstorm/calibration-js.md`'s own
closing point — "the harness needs the same scrutiny the worker gets" —
generalises one level further here: a bug can sit dormant across three
languages' calibration runs not because those runs were lucky, but because
the corpus shape that exposes it never came up. The fix was applied to the
shared `evaluate()` function, so it protects every future language's
calibration too, not only Java's.

---

## 🟡 Finding 2 — `indent_ok` slipped on 1 of 30, all `phpdoc` tasks — the same shape PHP's own history already recorded

Four `phpdoc`-task cases showed `indent_ok: false` across the two runs
before and after Finding 1's fix (the metric is independent of it). Every
one is the worker prepending a Javadoc block that does not preserve the
original method's leading indentation exactly.

This is not a new finding — it is `brainstorm/calibration-results.md`'s own
**Finding 3**, word for word: *"the returned block doesn't start with the
same indentation as the original... Mitigation confirmed as correct:
normalize the block's indentation to 0 before sending it and reapply it on
receipt."* That mitigation (`normalise()`, `mcp_bifrost/languages/__init__.py`)
already runs on every real write, for every language, unconditionally —
`indent_ok` is diagnostic-only in `calibra.py`, never a live gate, precisely
because the real write path was already built assuming the worker would get
this wrong sometimes. It did, at almost exactly the same rate the original
2026-08-23 PHP run recorded (1/9 there, ~1-4/30 here). Recorded because the
number is worth having, not because it changes anything.

---

## 🟢 Finding 3 — the question that decided the project, asked again, same answer

> Given a real method from the target codebase, does the worker return code
> that can be applied without breaking anything?

**Yes. 10/10 identity tasks, byte for byte.** Same margin PHP's original
3/3, JavaScript's 10/10, and Python's own record all showed. 10/10
additive (`phpdoc`) tasks lost no original line.

Other observations, all clean:
- **0/30 with markdown fences** across both runs.
- **30/30 valid JSON, 30/30 `syntax_ok`** — `JavacTask.parse()` over a real
  reconstructed file never produced a false rejection across 60 real writes
  (both runs combined).
- **Reduction: 93.3% of the whole file, mean** — in line with every other
  language's own figure; the context-saving premise transfers to Java
  unchanged, same as it did to JavaScript.
- **The corpus-scan cost is real and worth naming separately from the
  per-write cost `brainstorm/jv2-results.md` already measured.** Selecting
  30 cases out of 122 files took roughly as long as making all 30 API
  calls, because `pick_cases` extracts every file's symbols before picking
  any — at Java's ~1s/file extraction cost (JV-1 probe 3), a 122-file scan
  is not free the way it is for PHP or Python. Not a defect in this
  harness; a fact about Java's per-invocation cost showing up in a second
  place.

---

## What this changes in the plan

| # | Change | Source |
|---|---|---|
| 1 | `evaluate()`'s `sig_ok` computation is gated on `case.kind == "function"`; `Case` carries `kind`. Fixes every future language's calibration, not only Java's. | Finding 1 |
| 2 | Nothing changes about `normalise()` or the write path — Finding 2 confirms the existing mitigation (built for PHP, applied everywhere) already covers Java's version of the same slip. | Finding 2 |
| 3 | The corpus-scan cost (§Finding 3) joins the per-write cost already flagged as an open architecture question in `CLAUDE.md`'s Pending section — both are downstream of the same `JavacTask`-construction overhead `brainstorm/jv1-probes.md` probe 3 measured first. | Probe 3, extended |

---

## Cost

30 calls (×2 runs while fixing Finding 1 = 60 total), roughly 35,000 input
and 15,500 output tokens combined. Cents — the same order of magnitude
every other language's calibration cost, for a harness bug that would
otherwise have silently mis-scored every future language's container-kind
picks.

## Reproduce

```bash
git clone --depth 1 https://github.com/google/gson.git /tmp/gson
source .bifrost.env   # DEEPSEEK_API_KEY
BIFROST_TARGET=/tmp/gson/gson/src/main/java \
  BIFROST_TARGET_GLOB="**/*.java" \
  python3 calibratge/calibra.py --cases 30
```
