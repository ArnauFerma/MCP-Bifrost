# Java and JavaScript — the plan to actually follow

**Status: reconciled, ready to execute.** Written 2026-08-30 on `Hoenir`
against v0.1.10, reconciling [`java-javascript-plan.md`](./java-javascript-plan.md)
(the design, written by one pass) with
[`java-javascript-critical-review.md`](./java-javascript-critical-review.md)
(14 RF-numbered findings against it, written by a second, independent pass
that re-ran every measurable claim on this machine).

This document does not re-derive the reasoning in either source — both are
kept, unedited, as the record. What follows is **what actually changes as a
result, and the corrected, executable sequence.** Read the plan for the
design and the review for why each correction below is not optional.

The review's own verdict: *"Nothing here requires rethinking the plan from
scratch... It is wrong about its own corpus, and that is the one error that
propagates into every exit criterion downstream."* Three corrections are
stop-the-line — nothing in §3 below starts before they land. The rest are
real but do not block the start of Phase JS-1.

---

## 1. Three corrections that gate everything else

### 1.1 A symbol-set gate on the *replace* path, not just insertion (RF-2)

**The finding.** A worker that normalises away a trailing semicolon on a
`const`-bound function — exactly the behaviour §9.4 of the plan already
predicts cheap models exhibit — merges the declaration with the statement
that follows it under ASI. Reproduced: `const render = function(){...}`
followed by `[1,2].forEach(...)` becomes one statement; `render` silently
stops being a function and starts being the *result of calling* it. Every
existing gate passes: offsets unchanged (0), `node --check` returns 0 (1),
`count_symbols` on the bare replacement block still returns 1 (2), substance
is off by default (3). `check_symbol_set` — the gate that would catch it,
because `render` drops out of the addressable set — **is only wired to the
insertion path** (`engine.py:796`), not to `fix_symbol`/`fix_range`'s
replace path (`engine.py:942`).

**The fix.** Run `check_symbol_set(before, after, expected_new=0)` on
replacement too. This is language-agnostic, costs one extra `symbols()`
call per write (foldable into the re-resolve the engine already does before
writing), and needs no new adapter method — every adapter already computes
`symbols()`.

**Lands in:** Phase 0. Before any language, current or new. **Test:**
reproduce the ASI-merge scenario against a fixture, show the new gate
refuses it, and show — by reverting the gate in the test itself — that it
would have passed silently before this change. This is not a JavaScript
feature; it is a bug in the current gate wiring that JavaScript happened to
expose.

### 1.2 The corpus is 36 files, not 150 (RF-1)

**The finding.** Every JS exit criterion in the plan (§7.1, JS-1, JS-3)
assumes a first-party corpus of ≥150 files / ≥1,000 symbols. The actual
target — `FixemBCN-APPv02/public/js/**`, first-party, non-minified — is
**36 files, 34,204 lines, 1,058 top-level symbols**. The file count is
missed by 4×; reaching 150 by counting the archived `OLD_28_0426/` duplicate
tree measures the same code twice, and reaching it by importing an
unrelated open-source package means 76% of the calibration corpus is code
the tool will never touch — the exact standard §9.9 of the plan applies to
Java and, per the review, exempts JavaScript from without noticing.

**The fix.** Rewrite every JS exit criterion against **36 files, 1,058
symbols**, stated honestly in `CHANGELOG.md` the way PHP's decisive
calibration run was nine cases. Of the six required "real file" shapes
(§3.5.2 of the plan), only the astral-character case exists in this
corpus (24/36 files) and the template-literal case (35/36). **BOM, CRLF,
hashbang, ESM, and CommonJS do not occur anywhere in the target** and must
be covered as synthetic unit-test fixtures in `tests/test_javascript_adapter.py`
(§8 of the plan already writes most of these tests) — not manufactured by
padding the calibration corpus with unrelated code.

**Lands in:** the JS-1 exit criterion, rewritten, and `CHANGELOG.md`'s
JS-3 entry, written honestly. No code change.

### 1.3 `validate()` uses a temp file, not stdin (RF-3)

**The finding.** The plan's §3.5 "source-type inference" — walking to the
nearest `package.json`, falling back between module/script — exists to work
around a trap the plan introduced itself: bare `node --check` **on stdin**
rejects valid ESM. The same file checked **as a path** passes under either
extension, because Node runs its own module-syntax detection when given a
path and skips it when given stdin. The temp file the exploration document
originally proposed, and the plan rejected as redundant, never had this
problem — and is measured faster (353 ms vs. 401 ms, stdin is 14% slower on
the operation the plan calls a design constraint).

**The fix.** `validate()` writes to `mkstemp(suffix=<real extension>)`,
exactly `PhpAdapter.validate`'s shape, and lets Node's own detection answer
the module-vs-script question. §3.5's four-step inference rule shrinks to
the **extraction** half only (Acorn still needs a `sourceType` to parse
with) — validation no longer needs to duplicate the decision. The one
narrow gap this leaves (a nominally-ESM file containing a sloppy-mode-only
construct could pass Node's either-type check and fail at runtime) is
accepted and named, not solved — it is strictly narrower than the trap it
replaces.

**Lands in:** `javascript.py`'s `validate()`, Phase JS-2, before the 12
chained corrections exit criterion runs against it.

---

## 2. Corrections folded into the design (not stop-the-line, but land before the phase that needs them)

| # | What changes | Where | Why (RF) |
|---|---|---|---|
| 1 | `static bar(){}` and instance `bar(){}` in one class collide under `Foo.bar` exactly like Java overloads do. Give statics an `fqn` prefix (`static Foo.bar`, or PHP's `::` convention), same treatment §3.2 already gives `get`/`set`. §11's "protocol changes once" becomes "twice" | §3.2's symbol table, before JS-2 | RF-8 |
| 2 | §3.2 defers `Foo.prototype.bar = …` as the risky exclusion. Measured: it is **0%** of the corpus. Object-literal methods are **25.2%** — already at the plan's own "roughly a quarter, table changes" threshold, before any calibration spend. Decide explicitly whether phase 1 covers object-literal methods (recommended: still defer — "which container" has no parser-given answer there either — but say so loudly in `summarise_file`'s output rather than reporting a mostly-empty file as the whole file, per §3.2's own stated rule) | §3.2, before JS-1's design is final | RF-9 |
| 3 | 7.8% of the corpus's functions are nested declarations, reachable only by rewriting their parent. Not a bug — `count_symbols`' contract already says a nested helper belongs to its parent — but undocumented in §3.2's table and unmentioned by `summarise_file` | §3.2, doc only | RF-9 |
| 4 | §3.4's self-check does a per-symbol correspondence check, not a tiling check. It **cannot** catch a wrong boundary — the exact PHP interpolation-brace failure mode — only a wrong byte/UTF-16 conversion of an already-wrong boundary. Add a reconstruction check over emitted symbol ranges + the gaps between them, mirroring `extract.php`'s exit 4 | `extract.js`'s self-check, before JS-1's exit criterion is claimed met | RF-5 |
| 5 | §1.4's "continuous guard" (Acorn↔`node --check` agreement) checks accept/reject verdicts, which were never in doubt — Acorn is the de facto reference parser. It cannot see boundary disagreement, which is the actual risk in vendoring a parser. Re-describe it as descriptive, not as the safety guarantee for §1.3's decision; put that weight on the tiling check (item 4) and calibration instead | §1.4's framing, doc only | RF-6 |
| 6 | On the real corpus this metric is 36/36 script-type files agreeing with themselves — zero ESM, no `package.json` to even walk to. It is currently a check that cannot fail. Add one synthetic ESM fixture so the metric is ever exercised, and report it in `CHANGELOG.md` as "36/36 script-type files agreed," not "Acorn and Node agree about JavaScript" | Phase JS-3's calibration report | RF-4 |
| 7 | §1.1 shows officiality is *not sufficient* (the official PHP tokenizer didn't stop the interpolation bug) and argues from there to *not necessary*. Keep the extraction/validation split — it's the right shape — but add the missing sentence: this accepts a class of risk (parser-boundary divergence) PHP and Python never carried, and items 4–6 above are what substitutes for it | §1.1, doc only | RF-7 |
| 8 | `ADAPTED_EXTENSIONS += .js, .mjs, .cjs` and the path/size exclusion predicate are assigned to JS-4 in the plan's §5, but `tests/test_hooks.py`'s exact-set-equality assertion means registering the adapter in `ADAPTERS` (JS-2) without also updating the constant **fails the suite immediately** — JS-2's own exit criterion ("full suite green") is unmeetable as written | §3 below — moved into JS-2 | RF-10 |
| 9 | The exclusion predicate's proposed clauses (`node_modules/`, `dist/`, `build/`, `.min.js`, `vendor/`) are **all dead** against the actual target — none of those paths exist there. The one live clause, a byte-size ceiling, would exclude the three largest first-party files in the frontend (up to 271 KB / 5,384 lines) — exactly the files the tool exists to serve, and the source of JS-2's own "largest file ≥800 lines" exit criterion. Replace the size ceiling with a minification-shaped-content heuristic (mean line length) or set it well above the corpus's real largest file, and keep the path clauses as cheap insurance for the next project rather than as this one's actual defense | the exclusion predicate's design, before JS-2 | RF-14 |
| 10 | §9.1's proposed remedy test ("a deleted `if`/`else` branch is detected") **passes against the current, unmodified gate** — `_CALL`/`_KEYWORD` already catch it in JavaScript. The premise (gate 3 is PHP-shaped) is correct; the test doesn't prove it. Target the pattern's actual blind spots instead: a block that loses only an `await`, a `for…of`, or an `instanceof` | Phase 0's gate-3 test | RF-11 |
| 11 | "Four orders of magnitude" (`node --check` vs. `ast.parse`) compares a whole-file subprocess call to a 2-line snippet parse. On comparable input sizes it's **≈10×**, not 10,000×. The design conclusion — Node startup dominates, fold calls together — is unaffected; only the headline number in §3.7/§11 needs correcting | doc only | RF-12 |
| 12 | The 352 ms Node-startup figure is a property of Debian's non-snapshotted `nodejs` package, not of Node in general (an upstream/nvm build starts in tens of ms). Record `process.execPath` and `node_use_node_snapshot` next to every timing measurement, and re-measure on the actual deployment host before opening or closing the persistent-process question in §3.7/§10 | JS-2's exit criterion, and `CHANGELOG.md` | RF-13 |

---

## 3. The executable phase sequence

Order unchanged from the plan (§2): **Phase 0 → JS-1 → JS-2 → JS-3 → JS-4 →
JV-1 → JV-2 → JV-3.** The review confirmed JS-first for better reasons than
the plan gave — Java has no JDK, no corpus, and no caller on this machine;
JavaScript has 1,058 real addressable symbols and 24 files already carrying
the exact UTF-16 offset trap this project's history says is the one that
reaches disk.

### Phase 0 — shared debt (no Node, no JDK needed)

Everything the plan's §5 marks phase 0, **plus §1.1 above**:

- `gates.py`: new `check_extraction`; **`check_symbol_set` now also runs on
  the replace path** (§1.1); per-language `_VAR`/`_KEYWORD` for
  `check_substance`, tested against a blind spot the current pattern
  actually misses (§2 item 10), not one it already catches.
- `worker.py`: `strip_fences` accepts `js`, `jsx`, `javascript`, `mjs`,
  `java`; per-language prompt rules (no semicolon/quote-style churn for JS,
  no worker-added imports for Java).
- `heimdall.py`: `credential-literal`'s quote class gains the backtick.
- `calibratge/calibra.py`: generalised through `engine.adapter_for` —
  `php_ok` → `syntax_ok`, `php_symbols()`/`php_lint()` routed through the
  adapter, `TARGET_GLOB` already an env var.

**Exit:** every change has a test that fails on the parent commit and
passes after, demonstrated by actually running it there. `check_extraction`
rejects the historical PHP interpolation truncation. **The new
`check_symbol_set`-on-replace gate refuses the ASI-merge fixture from §1.1,
and is shown, by temporarily reverting it, to have passed that fixture
silently before this phase.** `calibra.py --dry-run` resolves a Python
corpus through `adapter_for` with no `extract.php` on the path.

### Phase JS-1 — the extractor, alone

`extract.js`, vendored Acorn, `javascript.py`'s `symbols()`/`find()`. No
engine registration, no gates, no worker.

**Exit (corrected numbers, §1.2):**
- Extraction over the real corpus — **36 files, 1,058 symbols** —
  zero extractor aborts, **100%** passing the strengthened self-check
  (§2 item 4: tiling + per-symbol correspondence, not correspondence alone).
- BOM, CRLF, hashbang, ESM and CommonJS covered as **synthetic fixtures**
  in `tests/test_javascript_adapter.py`, stated as such — not claimed as
  corpus coverage they cannot be.
- The astral-character trap (24/36 files) and the template-literal case
  (35/36 files) verified against the **real corpus**, since both are
  genuinely present there.
- The self-check demonstrated able to fail: an injected off-by-one in
  `byteOf` aborts the run; reverted afterward.

### Phase JS-2 — the adapter behind the gates, stub worker

Registration in `ADAPTERS`, all four gates (including the Phase 0 addition),
`fix_symbol`, `fix_range`, `fix_symbols`, `revert_session`. `validate()`
via temp file (§1.3). **`ADAPTED_EXTENSIONS += .js, .mjs, .cjs` and the
resized exclusion predicate (§2 items 8–9) land in this phase, not JS-4** —
required for `test_hooks.py`'s sync assertion to pass at all once the
adapter is registered.

**Exit:**
- **12 chained `fix_symbol` corrections against the real largest first-party
  file (5,384 lines)**, 12/12 applied, `node --check` clean after each via
  the temp-file path, symbol set unchanged, gate 0 verified at every step,
  `revert_session` restoring the file byte for byte.
- The full suite green **including `test_hooks.py`'s sync assertion**, from
  this phase onward — not deferred to JS-4.
- Per-write wall time recorded **alongside `process.execPath` and
  snapshot status** (§2 item 12); re-measured on the deployment host before
  the persistent-process question in §3.7 is opened or closed.
- The `static`/instance collision (§2 item 1) resolves to two distinct,
  addressable symbols; `fix_symbol` on the ambiguous bare name lists two
  distinct alternatives.

### Phase JS-3 — calibration against the real worker

Against the honestly-scoped 36-file, 1,058-symbol corpus (§1.2). Metrics
per the plan's §7.3, with the Acorn/`node --check` agreement metric
reframed as descriptive (§2 item 6) and exercised by one added synthetic
ESM fixture rather than reported as 100% on a corpus with zero ESM files.

**Exit:** the plan's §7.3 thresholds met on the real corpus, and
`brainstorm/calibration-js.md` written in the shape of
`calibration-results.md` — findings, refutations, what changes as a result.

### Phase JS-4 — generation and documentation

`insert_symbol`, `create_file`, `patch_group` for `.js`; the ASI-at-insertion
test (plan §9.5, already covered by the existing `check_symbol_set` on the
insert path); documentation updates (`README.md`, `docs/manual.md`,
`server.json`, `docs/architecture.md`).

**Exit:** unchanged from the plan's JS-4 — a module generated by analogy,
applied and reverted; the ASI-at-insertion gate test; the exclusion
predicate tested per case against the corrected clauses.

### Phase JV-1 — the probes (blocked on a JDK existing)

Unchanged from the plan's five probes. Cheap, and a "no" on probe 1 or 5
re-plans JV-2 before it starts.

### Phase JV-2 — extractor and adapter

Unchanged from the plan, **plus**: the `fqn` overload disambiguation is now
explicitly "the second time this protocol changes" (§2 item 1 made it the
first), not the first and only time as the plan's §11 originally stated.

### Phase JV-3 — calibration and generation

Unchanged from the plan. The review's closing point applies here without
modification: Java has no corpus and no caller on this machine, that is not
a reason to refuse to build it, and it is a reason the `CHANGELOG` entry
must say so rather than imply production-readiness on a green suite alone.

---

## 4. Before Phase JS-1 begins — sign-off checklist

- [ ] §1.1 — `check_symbol_set` runs on the replace path; ASI-merge fixture
      test written, shown to fail on the parent commit, passes after.
- [ ] §1.2 — every JS exit criterion in this document (not the original
      plan) rewritten against 36 files / 1,058 symbols; `CHANGELOG.md`
      draft language prepared stating the real corpus size.
- [ ] §1.3 — `validate()` design finalised as temp-file based; §3.5's
      inference rule scoped to extraction only.
- [ ] §2 items 1–2 — `static`/instance fqn handling and the object-literal
      deferral both decided and written into `javascript.py`'s design
      before extraction code is written, not discovered mid-implementation.
- [ ] §2 item 9 — exclusion predicate's size clause redesigned against the
      corpus's real largest file (5,384 lines), not a generic ceiling.

Once these are checked, Phase JS-1 proceeds exactly as `java-javascript-plan.md`
describes it, with the numbers and gates corrected here.
