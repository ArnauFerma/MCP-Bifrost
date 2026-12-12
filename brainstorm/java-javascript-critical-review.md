# Critical review — `java-javascript-plan.md`

**Date:** 2026-08-30 · on `brainstorm/java-javascript-plan.md`, written the
same day, against v0.1.10 on `Hoenir`.
📊 **Checked against the machine and the code**, in the discipline
[`critical-review.md`](./critical-review.md) set and the plan itself claims:
every empirical assertion in the plan that could be re-run was re-run (Node
v22.22.1, PHP 8.5.4, Acorn 8.16.0), and every assertion about `gates.py`,
`engine.py`, `hooks.py`, `worker.py`, `heimdall.py`, `php.py` and
`tests/test_hooks.py` was read rather than taken on trust.

**Premise:** the plan overturns the exploration document's recommendation on
the strength of measurements made on one machine. My job is to re-run them
and to ask whether "measurable here" was allowed to stand in for "right".

**Short verdict up front:** JS-first survives, Acorn-vendored survives, and
the plan's arithmetic mostly survives — but **the assumption the plan itself
flagged as riskiest is false**, and the machinery it built its case around
(§3.5's source-type inference, §1.4's continuous guard) turns out to be
aimed at a file shape the target codebase does not contain. Separately there
is one concrete silent-corruption path (RF-2) that the plan walked right up
to and then looked past.

---

## 🔴 RF-1 — The JavaScript corpus does not exist at the size every exit criterion assumes

**The plan says** (§7.1) the corpus is `public/js/**` of the deployment
codebase, and (§2) that "there is a target" is one of the five counts on
which sequencing reverses. Phase JS-1's exit demands **≥150 files and ≥1,000
symbols**; JV-2 reuses the same bar. §7.1 concedes the top-up case in one
sentence.

### Measured, today

The codebase `plan.md` §4.4 step 4 names is
`~/projects/FixemBCN-APPv02`:

| | |
|---|---|
| `.js` under `public/js/**`, first-party, non-minified | **36 files** |
| total lines | 34,204 |
| top-level `function` declarations (Acorn 8.16.0, `sourceType: script`) | **1,058** |
| whole repo, excluding `node_modules`/`.git`/`*.min.js` | 70 files |
| …of which live under `OLD_28_0426/` (an archived duplicate tree) | 34 |

So the symbol bar is comfortably met and **the file bar is missed by a factor
of four**. The 70-file figure only reaches half the bar by counting an
archived copy of the same application — calibrating on it would measure the
same code twice and report it as breadth.

Worse, JS-1's second bullet asks the corpus to contain, *"as real files
rather than fixtures"*, six specific shapes. Measured across all 36:

| Required by JS-1 | Present in the corpus |
|---|---|
| a file with a BOM | **0** |
| a file with CRLF line endings | **0** |
| a hashbang script | **0** |
| an ESM file | **0** |
| a CommonJS file | **0** |
| an astral character before a symbol | **24 files** ✅ |

Five of six requirements are unmeetable against the corpus the plan names.
Only the offset trap — the one that actually matters, and the one the plan
targeted hardest — is genuinely present, in two thirds of the files.

### Why this is more than a number

The plan's §7.1 escape is "top up with a widely-used open-source package".
Taking that seriously means 114 of 150 files — 76% of the corpus — come from
code the tool will never be pointed at. That is precisely the standard the
plan condemns in §9.9 for Java: *"Java would be calibrated against a
stranger's code and deployed against nothing… resist the temptation to
describe it as production-ready on the strength of a green test suite."* The
plan applies that standard to Java and exempts JavaScript from it without
noticing.

**For the author to decide:** either drop the ≥150-file bar to what the real
corpus supports and say in `CHANGELOG.md` that JavaScript was calibrated on
36 files and 1,058 symbols (defensible — PHP's decisive run was nine cases),
or keep the bar and accept that the JavaScript calibration is three-quarters
a stranger's code. What must not happen is the bar staying written down and
being met by padding, because then the exit criterion reports a breadth the
run did not have.

---

## 🔴 RF-2 — ASI can silently corrupt a `fix_symbol`, and no gate sees it

**This is the failure the plan did not see.** It is the direct analogue of
the PHP interpolation-brace bug: valid-looking output, every gate green, the
program's meaning changed.

The plan gets remarkably close twice and never joins the two halves:

- §9.4 predicts the worker's behaviour: *"JavaScript's [prompt rule] is do
  not add or remove semicolons… a cheap model normalises to its training
  distribution."*
- §9.5 analyses ASI — but **only for `insert_symbol`**, and concludes the
  symbol-set gate saves it "by accident".

`fix_symbol` is the tool's primary mode and it runs no symbol-set gate.

### The scenario, measured

Acorn's `VariableDeclaration.end` **includes the trailing semicolon**
(verified: `"const f = function(){};"` → `node.end == 23 == len`). So under
§3.2's table the extracted block for a `const`-bound function carries its
`;`. Now let the worker return the block without it — exactly the
normalisation §9.4 predicts:

```js
// before                                    // after the splice
const render = function(){ return 1 };       const render = function(){ return 1 }
[1,2].forEach(function(n){ return n });      [1,2].forEach(function(n){ return n });
```

Parsed with Acorn 8.16.0:

```
WITH semicolon    -> statements: 2 | first decl init: FunctionExpression
WITHOUT semicolon -> statements: 1 | first decl init: CallExpression
```

The two statements merged. `render` now holds the *result of calling* the
function with the array as receiver; the `forEach` never runs as written.
Reproduced identically with a following `(`  (an IIFE) and with a following
backtick (which yields a `TaggedTemplateExpression`) — all three are ordinary
next-line starters in this corpus, which uses template literals in 35 of 36
files.

### Every gate passes

| Gate | Verdict | Why |
|---|---|---|
| 0 `check_offsets` | ✅ pass | the bytes at `[start:end]` are unchanged |
| 1 `check_syntax` | ✅ pass | **measured: `node --check` returns rc=0** |
| 2 `check_single_symbol` | ✅ pass | `count_symbols` on the bare block returns 1 |
| 3 `check_substance` | ✅ pass | off by default (`engine.py:102`); and nothing was lost |
| `check_symbol_set` | **not run** | `engine.py:942` runs `check_single_symbol` for `fix_symbol`; `check_symbol_set` is only reached on the insertion path (`engine.py:796`) |

The `check_extraction` gate the plan proposes in §3.4 does not help either —
it inspects *our slice before sending*, not the worker's output.

### The fix is cheap and the plan already owns the pieces

A symbol-set comparison **would** catch this: after corruption `render`'s
init is a `CallExpression`, so under §3.2's own table `render` ceases to be
an addressable symbol and the set loses a name. `check_symbol_set(before,
after, expected_new=0)` on the `fix_symbol` path costs one extra `symbols()`
call — which §3.7's "fold the questions together" already has to make
anyway, since the post-write re-resolve is in the same subprocess budget.

**Recommendation:** promote this from "a test that documents an accidental
coupling" (§9.5) to a gate that runs on replacement as well as insertion,
and land it in Phase 0 alongside `check_extraction`. It is language-agnostic
and it is the only thing standing between a semicolon-normalising worker and
a green, corrupt write.

---

## 🔴 RF-3 — The stdin trap in §3.5 is self-inflicted; the temp file the plan rejects does not have it

**The plan says** (§3.6): *"No temp file. The exploration document suggests
one 'to keep the same shape as the other two adapters', and that is the wrong
tie-breaker… stdin does that with one less failure mode."* §3.5 then presents
bare `node --check` on stdin rejecting valid ESM as *"the trap the
exploration document missed"* and builds a four-step source-type inference
rule to work around it.

The stdin measurement is correct. I reproduced it exactly:

```
node --check              < esm.js   rc=1   ← rejects valid ESM
node --check --input-type=module   < esm.js   rc=0
node --check --input-type=commonjs < esm.js   rc=1
```

**But the same file, checked as a file, passes:**

```
node --check esm.js    rc=0
node --check esm.mjs   rc=0
```

Node 22 runs its own module-syntax detection when it is given a path, and
does not when it is given stdin. The exploration document's temp file —
`mkstemp(suffix=".js")`, exactly the shape `PhpAdapter.validate` already
uses — never had the trap. The plan discovered a trap it introduced by its
own tie-break, then presented solving it as a finding against the document
that had avoided it.

The tie-break is also wrong on its own terms. Measured, 20 invocations each,
on a real 1,281-line corpus file:

| | median |
|---|---|
| `node --check <path>` | **353.3 ms** |
| `node --check` via stdin | **401.2 ms** |

Stdin is 48 ms **slower** per call — 14%, on the operation §3.7 has just
finished calling a design constraint.

### The honest form of the argument

Path-based checking is not free of judgement either: Node's detection accepts
a file if *either* source type parses, so a genuinely-ESM file containing a
sloppy-mode-only construct would pass the check and fail at runtime. That is
a real, narrow hole and it is worth naming. But it is a narrower hole than
"every ESM file in the target is permanently unwritable", and it does not
require §3.5's inference rule to plug.

**For the author to decide:** keep stdin and keep §3.5, or switch `validate()`
to a temp file with the source file's own extension and let Node answer the
question it already answers — in which case §3.5 shrinks to the extraction
half only, the 48 ms comes back, and §3.6's claim about failure modes has to
be rewritten in the other direction.

---

## 🔴 RF-4 — On this corpus, the source-type machinery never fires and its safety metric cannot fail

§1.4 makes Acorn↔`node --check` agreement the **continuous guard on the
whole Acorn decision** — *"A disagreement rate above zero on a real corpus is
grounds to reopen §1.3"* — and §7.3 lists it as a gated metric at **100%**.
§3.5's four-step rule exists to make the two halves agree.

Measured on all 36 corpus files with Acorn 8.16.0:

```
files: 36   parseFail: 0   sourceType: { module: 0, script: 36 }
```

Zero `import`/`export` statements. Zero `require(`/`module.exports`. Zero
`.mjs`/`.cjs`. **And no `package.json` anywhere in the target repository**,
so §3.5 step 2 ("the nearest `package.json` walking upward") has nothing to
walk to and every file falls through to `script` by default.

Consequences:

1. **§3.5's rule is unexercised.** Step 1 never fires (no `.mjs`/`.cjs`),
   step 2 has no input, step 3's disagreement case never arises, step 4 never
   triggers. The plan's headline "trap the exploration document missed" does
   not exist on the code that has a caller waiting.
2. **The §1.4/§7.3 agreement metric is a check that cannot fail.** Thirty-six
   plain scripts, both tools accept all of them, the number comes out 100%,
   and the plan records it as evidence that Acorn and Node agree about what
   JavaScript is. It is evidence of nothing — this is the RF-1 shape (*"a
   check that cannot fail is worse than no check: it emits a positive signal
   without inspecting anything"*), sitting in the plan's own top-line safety
   guarantee for the decision the whole document exists to make.

This does not mean §3.5 is wasted work — the moment anyone writes an ESM
module in `public/js/` it becomes load-bearing, and building it now is
cheaper than retrofitting. It means the **evidence** §1.4 promises will not
be produced by this corpus, and the CHANGELOG line must say "36/36
script-type files agreed" rather than "Acorn and Node agree about
JavaScript".

---

## 🟠 RF-5 — §3.4's self-check is materially weaker than `extract.php`'s, and exit 4 is credited with a catch it did not make

**The plan says** (§3.4): *"PHP answered this with `extract.php`'s
reconstruction check and exit code 4. `extract.js` gets the same
discipline."* And (§1.1): *"What eventually made PHP extraction trustworthy
was `extract.php`'s own reconstruction check (exit 4) and a calibration run
over 128 real files."*

Read what exit 4 actually checks (`extract.php:43-59`): it walks the **token
stream**, accumulates `strlen` per token, and aborts if the total differs
from `strlen($src)`. It is a *tiling* check over the whole file — the tokens
must partition the source with no gap and no overlap.

§3.4's proposed check 2 is a different animal:

```
buf.slice(startByte, endByte).toString("utf8") === text.slice(startU16, endU16)
```

That is a **per-symbol correspondence** check between two representations of
the *same* pair of boundaries. If `byteOf()` is correct but the symbol's
`endU16` is wrong, `endByte` is wrong in the matching way and the comparison
passes. It catches an off-by-one in the *conversion*; it cannot catch a
wrong *boundary*, and a wrong boundary is what the PHP interpolation bug
was. Check 3 ("sorted, no overlap except by containment") is also weaker
than tiling: it forbids overlap, not gaps.

Note further that exit 4 **did not catch the interpolation bug**. §13 records
that the bug "produced a genuinely corrupt patch before it was caught" — by
calibration. The token stream tiled the file perfectly; the brace-counting
walk over those correct tokens closed the symbol early. §1.1 credits exit 4
with a save it did not make, and then uses that credit to argue that the
parser's provenance was never what failed. The second half of that argument
is sound (RF-7); the evidence offered for it is not.

**What to add:** the cheap version of the real check is available in
JavaScript and is not in the plan — assert that the emitted symbol ranges,
plus the gaps between them, reconstruct the file byte for byte, the way
`extract.php` does over tokens. Combined with §3.4's proposed `check_extraction`
(`count_symbols(slice) == 1`, name matches), that closes the gap. And
`check_extraction` does work: measured against the real `PhpAdapter`, a block
truncated in the 0.1.x interpolation shape returns `count = 0`, so the gate
rejects it. Phase 0's exit criterion holds — but the test must assert the
count, not an exception, because `token_get_all()` does not raise on
unbalanced input.

---

## 🟠 RF-6 — §1.4's guard checks the one property that was never at risk

The risk in vendoring Acorn is not that Acorn disagrees with V8 about
*whether* a file is JavaScript. It is that Acorn's **node boundaries** differ
from what V8 would consider the extent of a declaration — because boundaries
are what become byte offsets, and byte offsets are what reach disk.

§1.4's guard compares accept/reject verdicts. Two parsers can agree on every
verdict over a million files and still disagree about where a node starts:
ASI placement, the regex-vs-division lexing decision, whether a trailing
semicolon or a leading decorator belongs to the node. Verdict agreement is a
necessary condition that was never in doubt (Acorn is the reference
implementation ESLint, Webpack, Rollup and Babel's parser lineage all track);
boundary agreement is the property at risk, and V8 exposes no AST to compare
against, so it cannot be checked directly at all.

That is not a reason to refuse Acorn. It is a reason to stop describing
verdict agreement as *"the guard that runs continuously"* on the §1.3
decision, and to move that weight onto the checks that can see boundaries:
the tiling check of RF-5, `check_extraction`, and a corpus-wide splice
round-trip. Those are things we build ourselves — which, as §1.1 correctly
argues, is where the safety was always going to come from.

---

## 🟠 RF-7 — The officiality argument proves insufficiency and concludes unnecessity

§1.1's central move: *"The official tokenizer did not prevent the
corruption… `token_get_all()` was official, faithful, and irrelevant to that
failure."*

That is true, and it establishes that officiality is **not sufficient**. The
plan then treats it as establishing that officiality is **not necessary**.
Those are different claims and the evidence supports only the first. The
failure mode officiality guards against is *the tokens themselves being
wrong*; the failure mode PHP actually suffered was *our walk over correct
tokens*. Observing that the guard did not stop an unrelated failure says
nothing about how often it stops the failure it is for.

The split the plan proposes — validation absolute, extraction a fidelity
proxy — is nonetheless the right shape, and I would keep it. What is missing
is the sentence that makes it honest: *we are accepting a class of risk
(parser-level divergence in node boundaries) that PHP and Python did not
carry, in exchange for JavaScript support at all, and here is the check that
substitutes for it.* Right now §1.4 offers verdict agreement as that
substitute, and RF-6 shows it is not one.

Two smaller inaccuracies in the same section, both in the direction of the
plan's conclusion:

- *"tree-sitter-php lost… on four counts"* — the §12 table has **three**
  rows (Dependencies, Fidelity, Tested on the target). The fourth count is
  produced by splitting one row in half.
- The plan reads §12 as describing "what happened twice, not a rule". §12's
  own closing sentence is normative about extraction, not just validation:
  *"each language is analysed with its own official tooling, which turns out
  more coherent than forcing a common third-party grammar."* Overturning it
  is defensible; presenting the overturn as a re-reading of what was already
  there is not.

---

## 🟠 RF-8 — JavaScript forces the same `Symbol.fqn` change the plan attributes to Java alone

**The plan says** (§4.3): *"The exploration document's §5 says 'no protocol
change for either language'. That is true for JavaScript and false for
Java."* §11 records the answer as *"Yes, once: Java overloads force parameter
types into `Symbol.fqn`."*

JavaScript permits a static and an instance member of the same name in one
class body. Measured with Acorn 8.16.0:

```
class Foo { static bar(){} bar(){} }
  PARSES. members: static bar, bar
```

Under §3.2's own table, `static bar(){}` → `Foo.bar` and `bar(){}` →
`Foo.bar`. `find()` (which `javascript.py` copies from `php.py:107-129`)
matches on fqn, gets two hits, and raises *"is ambiguous, qualify it: Foo.bar,
Foo.bar"* — two identical alternatives, unactionable, the symbol unaddressable
by the tool's primary mode. That is the exact failure §4.3 describes and
says only Java produces.

`Foo.create()` / `static Foo.create()` is not a contrived pairing; it is the
ordinary factory-plus-instance idiom. §3.2 already resolves the *other*
same-name collision in a class body (`get x` / `set x`, by putting the
accessor keyword in the fqn); it needs the same treatment here — a `static `
prefix, or `Foo::bar` for statics mirroring PHP's own `::` — and §3.2's table
row for `static bar()` needs correcting from `Foo.bar`.

Two consequences beyond the table: §11's answer becomes "yes, twice", and
JS-2's exit criteria should acquire the same distinct-alternatives assertion
JV-2 already carries.

---

## 🟠 RF-9 — The number §3.2 defers to calibration is measurable today, and it is on the wrong side of the plan's own line

§3.2 excludes assignment-bound and object-literal methods from phase 1,
honestly, and §7.4 defers the decision: *"what fraction of the corpus's real
functions are `Foo.prototype.bar = …` or object-literal methods… Above
roughly a quarter, the exclusion is not defensible and the table changes."*

That fraction does not need Phase JS-3. Measured now, over all 36 corpus
files with Acorn:

| Form | Count | Share | Addressable in phase 1? |
|---|---|---|---|
| top-level `function` declaration | 1,058 | 66.0% | yes |
| **object-literal method** | **405** | **25.2%** | **no** |
| nested `function` declaration (inside a function) | 125 | 7.8% | not in §3.2's table at all |
| class member | 8 | 0.5% | yes |
| `const`/`let`/`var` = function | 7 | 0.4% | yes |
| class declaration | 1 | 0.1% | yes |
| **`Foo.prototype.bar = …` / `module.exports.foo = …`** | **0** | **0%** | no |

Three things fall out:

1. **The exclusion is at the plan's own threshold on day one.** 25.2% is
   "roughly a quarter". §3.2's stated consequence — "the table changes" —
   is already due, before a single calibration dollar is spent.
2. **The plan named the wrong exclusion as the risky one.** §3.2 and §7.4
   both lead with `Foo.prototype.bar = function(){}` and treat object-literal
   methods as a trailing item in the same row. In the actual target there are
   **zero** prototype assignments and **405** object-literal methods. The
   design attention is on the empty case.
3. **The priority is inverted.** §3.2 calls itself *"the most consequential
   design table in the document"* and spends five of its rows on class-body
   forms — statics, `#private`, `get`/`set`, class-field arrows — which
   together cover **8 sites, 0.5%** of this corpus, while deferring the 25%.

The 125 nested function declarations are a smaller but separate gap: the
`count_symbols` contract ("a nested helper belongs to its parent") makes them
part of their enclosing symbol, which is correct and consistent, but §3.2's
table never says so, and 7.8% of the corpus's functions being reachable only
by rewriting a whole parent is a fact `summarise_file`'s output should not
hide. §3.2's own warning applies to it: *"What must not happen is that they
are silently absent and `summarise_file` reports a mostly-empty file as if
that were the file."*

---

## 🟡 RF-10 — JS-2's exit criterion is unmeetable given the plan's own phase table

§5 assigns `engine.py`'s `ADAPTERS["javascript"] = JavaScriptAdapter()` to
**JS-2**, and `hooks.py`'s `ADAPTED_EXTENSIONS += .js, .mjs, .cjs` to
**JS-4**.

JS-2's exit criterion reads: *"The full existing suite green with `.js`
registered, including `tests/test_hooks.py`'s sync assertion."*

`tests/test_hooks.py:200-209`:

```python
registered = set()
for adapter in mcp_bifrost.engine.ADAPTERS.values():
    registered.update(adapter.extensions)
self.assertEqual(registered, set(ADAPTED_EXTENSIONS))
```

Exact set equality, both directions. Register the adapter in JS-2 without the
constant and this test **fails** — which is, as §5 correctly says, "the design
working". It also means JS-2 cannot pass the exit criterion the plan writes
for it. Either the constant moves into JS-2 (which drags §9.3's exclusion
predicate forward with it, since the plan insists that lands "in the same
commit as the extension. Not a follow-up"), or JS-2's criterion has to say
"green except the sync assertion, which is expected red until JS-4" — and a
knowingly-red suite across a phase boundary is exactly the state §13's
criteria exist to prevent.

The same collision applies to JV-2/JV-3.

---

## 🟡 RF-11 — §9.1 overstates gate 3's breakage, and the remedy test it proposes cannot fail

**The plan says** (§9.1): *"a third of the gate silently compares nothing and
reports agreement… This is the RF-1 failure mode reintroduced by omission — a
check that cannot fail, emitting a positive signal."* Remedy: *"a test per
language asserting that a deleted `if` branch is actually detected."*

The premise checks out. `_VAR = rb"\$([A-Za-z_]\w*)"` finds **2 distinct
matches in all 34,204 lines** of the corpus (`$gw`, `$rows`). For practical
purposes that set is empty on both sides, and `_KEYWORD` is indeed missing
`do`, `await`, `of`, `instanceof` and `=>`.

The conclusion does not. Run against the current code:

```
before: function f(a){ let n = 0; if (a) { n = compute(a); } else { n = fallback(); } return n; }
after:  function f(a){ let n = 0; if (a) { n = compute(a); } return n; }

check_substance -> ok=False, "the block lost calls: fallback; keywords: else"
```

Gate 3 catches a dropped `else` branch in JavaScript today, unmodified,
through `_CALL` and `_KEYWORD`. (`_CALL` also incidentally matches `if (`,
`while (`, `for (` — it is doing double duty as a keyword detector, which is
why even the `do`/`while` omission partly self-heals.) One of three
sub-checks is inert; the gate as a whole is not.

Which makes the proposed remedy test the very thing §9.1 is accusing the gate
of being: **"a deleted `if` branch is actually detected" passes against the
unpatched code**, so it proves nothing about the per-language patterns the
finding asks for. Per this project's one rule, that test must be written
against something `_CALL`/`_KEYWORD` genuinely miss — a block that loses only
an `await`, or only a `for…of`, or only `instanceof` — and it must be run
against the parent commit to watch it fail. The finding is worth keeping; its
exit criterion needs replacing.

---

## 🟡 RF-12 — "Four orders of magnitude" is a snippet measured against a file

§3.7's table and §11's summary both rest on `ast.parse` at **0.04 ms**, and
§3.7 concludes *"Against `ast.parse` it is four orders of magnitude more
expensive."*

Re-measured:

| Input | `ast.parse` median |
|---|---|
| a 2-line snippet | **0.032 ms** ← the plan's number |
| `gates.py`, 325 lines | 3.95 ms |
| `engine.py`, 1,382 lines | **33.0 ms** |

`node --check` was timed against a real 1,281-line file. Compared on inputs
of comparable size, the ratio is **353 ms vs 33 ms ≈ 10.7×** — one order of
magnitude, not four. The `php -l` comparison is sound: 76 ms vs 353 ms = 4.6×,
matching the plan's 4.5×.

The design conclusion — that Node startup dominates and must shape the call
pattern — survives intact and is the right conclusion. Only the rhetoric is
inflated, by about a factor of 1,000, and §11's summary row repeats it as a
headline answer.

---

## 🟡 RF-13 — The 352 ms is a property of this Node build, not of Node

§3.7 elevates 352 ms to *"a design constraint, not a footnote"*, §10 defers
the persistent-process decision to it, and JS-2's exit threshold (1.5 s) is
derived from it.

I reproduced it, including outside the sandbox (5 sequential runs, 1.748 s
total = 350 ms each). But the breakdown points at the build, not at Node:

```
node -e 0            353 ms
node --v8-options     84 ms    ← exits before the JS bootstrap
php -r '0;'           74 ms
python3 -c 0          42 ms
/bin/true              2 ms
```

~270 ms of the 353 is JS bootstrap. This machine runs Debian's `nodejs`
package — a 26 KB launcher dynamically linked against
`/usr/lib/x86_64-linux-gnu/libnode.so.127` — which is built without V8's
startup snapshot. Upstream Node binaries (nodejs.org, `nvm`, the official
Docker images) ship the snapshot and start in tens of milliseconds.

If the deployment host runs an upstream Node, most of §3.7's constraint
evaporates and JS-2's 1.5 s threshold is met with room to spare; if it runs
Debian's, the plan's number is exactly right. The plan does not say which,
and generalises from one build.

**Cheap fix:** record `process.execPath` and `process.config.variables.node_use_node_snapshot`
next to the timing in `CHANGELOG.md`, and re-measure on the deployment host
before the persistent-process question is either opened or closed. Note also
that with stdin (the plan's chosen mechanism, 401 ms — RF-3) four calls per
write is 1.6 s, over the threshold before any folding.

---

## 🟡 RF-14 — §9.3's exclusion predicate is shaped for a project the target is not

§9.3 argues the `.js` blast radius comes from *"vendored bundles, minified
artefacts, build output, generated files, and configuration that happens to
be JavaScript (`eslint.config.js`, `webpack.config.js`)"*, and specifies the
predicate as `node_modules/`, `dist/`, `build/`, `.min.js`, `vendor/`, plus a
byte-size ceiling.

In the actual target (`FixemBCN-APPv02`, which does carry a `.mcp.json`, so
the hook's scope condition is live there):

- no `node_modules/`
- no `package.json`, hence no `eslint.config.js`/`webpack.config.js`
- no `dist/`, no `build/`
- no `*.min.js`

Every path clause is dead. The one clause that would fire is the size
ceiling — and the three largest `.js` files in the project are **271 KB /
5,384 lines**, **170 KB / 3,569 lines** and **169 KB / 3,225 lines**, all
first-party, hand-written, and the busiest files in the frontend. A byte-size
ceiling excludes exactly the files the tool exists to serve, and it is also
the only place JS-2 can source its "largest first-party `.js` file (≥800
lines)" exit criterion.

The reasoning in §9.3 is sound *in general* — a JavaScript project usually
does contain all of that, and shipping the predicate before the first such
project appears is cheap insurance. But it should be sized against the target
rather than against the stereotype, its size clause needs a much higher
ceiling than "large file" intuition suggests (or should key on
minification-shaped content — mean line length — rather than bytes), and
§9.3's claim that the size gate would refuse such a file is a category
error: `check_size` is per-symbol at 150 lines (`engine.py:101`), not
per-file, and with ~1,058 top-level functions across 34,204 lines the
average symbol here is ~32 lines.

---

## 🟢 Claims that survive scrutiny

Re-run and confirmed, with no qualification:

- **The §3.3 offset demonstration is exact.** `// 🚀 launch\nfunction alpha…`
  → Acorn `node.start` = **13** (UTF-16), codepoint index **12**, byte offset
  **15**, and slicing the file's bytes at 13 yields **`"h\nfunction alpha() {"`**.
  Every digit matches. This is the best-evidenced paragraph in the plan.
- **The BOM claim.** `﻿export function foo(){}` → first node at u16 index 1,
  3 bytes preceding. Confirmed, and the "do not strip it" conclusion is right.
- **The export-wrapper claim.** `ExportNamedDeclaration.start` = 0,
  `.declaration.start` = 7 — "seven characters later", exactly as written.
  Taking the outer node is the correct call.
- **Java is absent.** No `java`, no `javac`, no `/usr/lib/jvm`. §4 is
  honestly labelled as unverified throughout, and the five JV-1 probes are
  well-chosen — probe 1 (`getEndPosition()`/`NOPOS`) genuinely is the
  highest-value one.
- **Acorn's standing inside Node.** `require.resolve("internal/deps/acorn/acorn/dist/acorn")`
  under `--expose-internals` resolves to the identifier itself and reports
  **8.16.0**; without the flag it throws. Debian's system copy at
  `/usr/share/nodejs/acorn/dist/acorn.js` also reports 8.16.0. The conclusion
  — evidence about Acorn's standing, not a usable path, so vendor our own —
  is correct.
- **`node --check` reports failure correctly**, rc=1 on a syntax error via
  both stdin and path. §3.6's note about having first misread a pipeline's
  exit status is the kind of self-report this project should keep asking for.
- **`php -l` at 76 ms** and the 4.5× ratio to `node --check`.
- **The heimdall backtick hole is real.** Measured:
  `const apiKey = "sk_live_abcdefgh1234";` → `['credential-literal']`;
  the identical line with backticks → `[]`. One character class, as §9.2 says.
- **`check_symbol_set`'s separator handling.** `for sep in (".", "::")` at
  `gates.py:252` — `Foo.bar(int)` does not start with `Foo.bar.`, so §4.3's
  overload reasoning holds.
- **`PhpAdapter` really does shell out twice** (`symbols()` at php.py:68,
  `cases()` at php.py:133), so §3.7's "JavaScript does not copy that shape"
  is well founded.
- **`calibra.py` really is PHP-hardcoded** (§9.6): `php_symbols()`,
  `php_lint()`, `EXTRACT_PHP` by path, `TARGET_GLOB` defaulting to `**/*.php`,
  a `php_ok` result key, a PHP signature regex. `TARGET_GLOB` is already an
  env var, as §5 says. This finding is entirely correct and is the one piece
  of Phase 0 that genuinely blocks the only phase that can refute anything.
- **`adapter_for()` needs no change** — `engine.py:31-39` iterates
  `a.extensions`. Correct.
- **Phase 0's `check_extraction` exit criterion is meetable.** A PHP block
  truncated in the 0.1.x interpolation shape yields `count_symbols == 0`
  against the real adapter, so the gate rejects (see RF-5 for the caveat
  about asserting the count rather than an exception).
- **`normalise()`'s round-trip guard is genuinely robust for template
  literals**, including the cases the plan does not enumerate: a
  whitespace-only line inside a template survives as whitespace-only through
  `strip_indent` but is left unpadded by `apply_indent` (which skips blank
  lines), so the round trip fails and normalisation is correctly skipped.
  §3.8's instinct — "assuming a generic guard handles a new case is how the
  guard stops handling it" — is right, and the test it asks for will pass.
- **The corpus does contain the bug the plan hunted hardest.** 24 of 36 files
  carry astral characters; 35 of 36 use template literals. The two 🔴 items at
  the top of §7.4's JavaScript list are live, in the majority of the target.

---

## Verdict

**JS-first survives. Acorn-vendored survives. Both need specific changes
before Phase JS-1 starts, and one of them is a stop-the-line correction.**

The sequencing decision is right, and right for better reasons than the plan
gives. Java is unbuildable here, unmeasurable here, and has no corpus and no
caller; JavaScript has 1,058 addressable symbols, 24 files carrying the exact
UTF-16 offset trap this project's history says is the one that reaches disk,
and a production frontend waiting. The charge that the plan optimised for
what is measurable on this machine does not stick — but the *related* charge
does: the plan measured what was easy to measure (Node startup, `node --check`
on stdin, Acorn on a synthetic string) and did not measure the corpus, which
is the assumption it correctly identified as riskiest. Half an hour with
`find` and Acorn — the tools already on the machine — would have turned up
RF-1, RF-4 and RF-9 before the document was written. That is the discipline
`calibration-results.md` established and this plan invoked; it should be
applied to the plan's own premises, not only to the worker's output.

Vendoring Acorn is the right call and the reasoning for it is 80% right. The
20% that is wrong matters: §1.1 proves officiality insufficient and concludes
it unnecessary (RF-7), §1.4 installs a guard aimed at a property that was
never at risk (RF-6), and §3.4 promises `extract.php`'s discipline while
specifying something materially weaker (RF-5). Fix those three and the
decision stands on evidence rather than on a good instinct.

Three things I would change before JS-1 begins, in order:

1. **RF-2 — run a symbol-set gate on the `fix_symbol` path**, for every
   language, in Phase 0. This is a live silent-corruption path, all gates
   green, triggered by the exact worker behaviour §9.4 predicts, in the tool's
   primary mode. Everything else on this list can wait for a phase boundary;
   this cannot ship without it.
2. **RF-1 — re-scope the corpus honestly**, and rewrite JS-1's exit criteria
   against 36 real files rather than 150 aspirational ones. A criterion that
   is met by padding is softer than no criterion.
3. **RF-3 — reopen the stdin-vs-temp-file tie-break**, since the temp file is
   faster, has no ESM trap, and would let §3.5 shrink to the extraction half.

And two smaller corrections that should not survive into the next draft:
§3.2's `static bar()` row and §11's "the protocol changes once" (RF-8), and
§3.7/§11's "four orders of magnitude" (RF-12).

Nothing here requires rethinking the plan from scratch. It is a strong
document — better evidenced than the exploration it supersedes, honest about
what it did not verify, and right about the two decisions it was written to
make. It is wrong about its own corpus, and that is the one error that
propagates into every exit criterion downstream.
