# Calibration results, JavaScript — 2026-08-30

30 cases, real methods from `public/js/**` in the target codebase
(`~/projects/FixemBCN-APPv02`), `deepseek-chat`,
`temperature=0`, the same schema PHP and Python were calibrated with.
Phase JS-3 of `brainstorm/java-javascript-final-plan.md`.

Corpus: 36 first-party files, 1,074 addressable symbols (§JS-1's own
extraction run — zero aborts, zero self-check failures). This run drew 30
cases from it — comfortably fewer than the file count, so §1.2's honest-scope
correction (36 files, not the exploration document's original ≥150) is the
number this calibration actually rests on.

## Verdict

**The premise holds for JavaScript too, and by the same margin PHP and
Python showed.** But getting a *trustworthy* 30/30 took three real bugs
found and fixed along the way — two in the calibration harness itself, one
of them (§Finding 1) directly contradicting a claim the final plan made
about "spread across the real corpus." None were the worker's fault, and
none were found by reasoning about the code in advance — all three were
found by running it.

## Final run

```
json_ok        30/30    valid JSON with out/why/diff_stat
offsets_ok     30/30    the block on disk is what we sent
syntax_ok      30/30    the resulting file passes node --check
sig_ok         30/30    signature intact (after two harness bugs, see below)
perimeter_ok   30/30    (kept only to demonstrate RF-1 empirically — means nothing)
indent_ok      30/30
identity_ok    10/10    ← the question that decided the project, asked again
no_loss        10/10    no original line lost on additive (phpdoc) tasks
fences         0/30     never wrapped output in markdown
latency        mean 2,422 ms, max 4,765 ms
tokens         in 20,459 / out 11,060 (30 calls)
files touched  13 distinct files out of 36 in the corpus
```

Three runs preceded this one, each exposing a real defect rather than a
worker failure — kept below in the order they were found, not the order of
severity.

---

## 🔴 Finding 1 — `pick_cases` was never actually sampling the corpus

**The first real run put all 30 cases in one file out of 36.**

`pick_cases` builds its candidate pool by iterating files in alphabetical
order and appending every eligible symbol of one file before moving to the
next, so each size bucket ends up **file-clustered** — one file's symbols
sit together in a long run before the next file's begin. Popping "from the
middle, not the extremes" (the existing PHP-era comment, kept verbatim
through the generalisation) then keeps landing inside the same cluster for
many consecutive picks.

This was invisible on PHP by historical accident: PHP's own decisive
calibration run was explicitly against **one** large production file
(`docs/architecture.md` §13's Phase 0 exit criterion), so file-clustering
inside a single-file corpus was never a distinguishable failure mode. It
only became visible the moment a calibration corpus had more than one file
worth spreading across — which JavaScript's 36-file corpus is the first
adapter to actually exercise.

**Confirmed by checking what got sampled:** the one file that absorbed all
30 cases (`portal-admin-reforma.js`) does carry both traps this whole
exercise is built to hunt (an astral character and a template literal), so
this specific run was not blind to them by luck — but the *next* run had no
guarantee of that, and the final plan's own §7.1 claim ("36 files... spread
across the size buckets") was not true of what the harness actually did.

**Fix:** `random.shuffle(candidates)` once, right after the candidate pool
is built, before bucketing. No fixed seed — a fixed seed would make every
future calibration run sample the identical 30 methods forever, which is
its own kind of overfitting; per-run variety is the point of re-running
this harness at all. Re-running confirmed the fix: 13 distinct files across
30 cases on the very next run.

---

## 🔴 Finding 2 — the generalised `sig_ok` regex had two real gaps, both language-shaped

**Second run, 29/30 on `sig_ok`.** The one failure was `I18n.replaceParams`
— a class method, `replaceParams(text, params) {`, no `function` keyword
anywhere. Phase 0's `signature()` generalisation (§5 of the final plan:
"sig_ok's signature regex per language") wrote a JavaScript pattern that
*required* the literal word `function`, missing every bare class method and
every `const foo = () => {}` arrow binding — both ordinary, addressable
JavaScript symbols per §3.2's own table, and neither PHP nor Python has an
equivalent gap because both languages' declaration keyword is mandatory.

Fixed the pattern to accept an optional `function`/`function*` prefix, an
optional `const`/`let`/`var` prefix for arrow/function-expression bindings,
static/get/set/async/export/default modifiers, and a leading `#` for
private members.

**Third run, 20/30 on `sig_ok` — worse, from the first fix.** Every failure
was a `phpdoc` task: the anchor (`^\s*...`) added to fix Finding 2's gap
now refused to look past a *legitimately prepended* JSDoc block, because
`\s*` skips whitespace, not comments — and prepending exactly that comment
is the whole point of the `phpdoc` task. `sig_after` came back `None` for
every case where the worker had done precisely what it was asked. This is
the same shape of self-inflicted trap the final plan's own RF-3 finding
described for `node --check` on stdin: a fix that manufactures the trap it
then appears to need solving.

Fixed by having the anchor skip any number of leading block or line
comments, interleaved with whitespace, before the rest of the pattern
proceeds unchanged. Fourth run: 30/30.

**What this means beyond the fix itself:** two calibration runs in a row
reported a false gate failure that had nothing to do with the worker, on a
harness explicitly built to catch exactly this class of thing in the
*system under test*. The harness needs the same scrutiny the worker gets,
not less — precisely the discipline `critical-review.md`'s closing verdict
already named ("the discipline `calibration-results.md` established... should
be applied to the plan's own premises, not only to the worker's output"),
extended one level further: to the calibration tool itself.

---

## 🟢 Finding 3 — the question that decided the project, asked again, same answer

> Given a real method from the target codebase, does the worker return code
> that can be applied without breaking anything?

**Yes. 10/10 identity tasks, byte for byte.** Same margin as PHP's original
3/3 and Python's equivalent run. And 10/10 additive (`phpdoc`) tasks lost no
original line — the failure mode `check_substance`/gate 3 exists for did
not manifest in this sample, same as PHP's history.

Other observations, all clean:
- **0/30 with markdown fences.** `strip_fences`' JS/JSX/mjs tag additions
  (Phase 0) were never even needed to fire — the worker never wrapped
  output in the first place, matching PHP and Python's own record.
- **30/30 valid JSON, 30/30 `syntax_ok`.** `node --check` over a real temp
  file (§1.3's RF-3 fix) never produced a false rejection across 30 real
  writes.
- **Reduction: 97.4% of the whole file, mean**, in line with PHP's
  original figure — the context-saving premise transfers to JavaScript
  unchanged.

---

## What this changes in the plan

| # | Change | Source |
|---|---|---|
| 1 | `pick_cases` shuffles its candidate pool once before bucketing (no fixed seed). Without it, "spread across the corpus" is not a property the harness actually has. | Finding 1 |
| 2 | The JavaScript `signature()` pattern accepts bare class methods and arrow/function-expression bindings, and skips leading comments before matching. Two fixes, not one — the second was caused by the first. | Finding 2 |
| 3 | The final plan's own §7.3 exit table (`sig_ok ≥ 95%`) is met (30/30) — but only after the harness itself was debugged. A future language's calibration should budget for this: expect the harness, not only the worker, to need at least one real run before it can be trusted. | Finding 2 |
| 4 | The Acorn↔`node --check` agreement metric (§1.4/§7.3, already flagged by RF-4 as vacuous on this corpus's 36/36 script-type files) was not instrumented in this run of `calibra.py` at all — it lives in `extract.js`'s own design, not in this harness. Still open, not closed by this run. | RF-4, unresolved |

---

## Cost

30 calls, 20,459 input tokens and 11,060 output. Cents — the same order of
magnitude PHP's original 9-case run cost, for more than three times the
cases.

The two runs that found Finding 2's regex bugs cost the same few cents each
they would have cost if they'd been clean — the bugs were free to find here
and would have been silent, wrong "signature changed" rejections in
production, on a gate whose whole job is refusing writes the orchestrator
never asked for.

## Reproduce

```bash
source .bifrost.env   # DEEPSEEK_API_KEY
BIFROST_TARGET=~/projects/FixemBCN-APPv02/public/js \
  BIFROST_TARGET_GLOB="**/*.js" \
  python3 calibratge/calibra.py --cases 30
```
