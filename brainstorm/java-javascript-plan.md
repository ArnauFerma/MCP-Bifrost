# Adding Java and JavaScript — implementation plan

**Status: plan, nothing implemented.** Written on the `Hoenir` branch,
2026-08-30, against v0.1.10. Supersedes the sequencing recommendation in
[`java-javascript.md`](./java-javascript.md) §4 and corrects four of its
cost estimates.

That document surveyed the terrain and deliberately left one decision to a
human: whether "official tooling only" is a hard rule. This document decides
it, and then says exactly what gets built, in what order, and what number has
to come out of each step before the next one starts.

Everything asserted here about JavaScript was measured on this machine
(Node v22.22.1, PHP 8.5.4) on 2026-08-30. Everything asserted about Java was
**not**: there is no JDK on this machine, which is itself a finding and is
handled in §2 and §6. Measured claims are marked as such; Java's are marked
as assumptions with a probe attached.

---

## 1. The open question, decided

### 1.1 The rule this project actually holds

§12 of `docs/architecture.md` is usually read as "official tooling, no
third-party grammar". That is a description of what happened twice, not a
rule that was ever tested against a language where it costs something. Read
the table again: `tree-sitter-php` lost to `token_get_all()` on four
counts — no dependency, the interpreter's own lexer, it installed on the
machine, and 128/128 files parsed. Officiality was one of four reasons, and
the other three were about fidelity and cost. Nothing in that comparison says
what to do when no official option exists at all; PHP and Python simply never
posed the question.

So the question is not "does the rule bend for JavaScript". It is "what was
the rule protecting, and does a third-party parser threaten it".

What it was protecting is a two-part claim, and the two parts have very
different strengths:

> **Validation must be the runtime's own answer.** A second opinion about
> whether a file is valid is worth nothing. The thing that will execute the
> code is the only authority on whether it can be executed, and any
> disagreement between our parser and the runtime's is resolved in the
> runtime's favour by definition. This is absolute and does not bend.

> **Extraction must be the most faithful answer obtainable, and must be able
> to say "I do not know."** Officiality here is a proxy for fidelity, not the
> thing itself.

The second half is where the evidence bites, and it points the opposite way
from the intuition. **The official tokenizer did not prevent the corruption.**
§13 records two extraction bugs found on the way to Phase 0's exit criterion,
one of which "produced a genuinely corrupt patch before it was caught" — the
`"{$var}"` interpolation brace, where `token_get_all()` reported exactly the
right tokens and our walk over them counted wrong. `token_get_all()` was
official, faithful, and irrelevant to that failure. What eventually made PHP
extraction trustworthy was `extract.php`'s own reconstruction check (exit 4)
and a calibration run over 128 real files, and both of those are things we
build ourselves and would have to build regardless of the parser's
provenance.

That matters because of a gap worth stating plainly, since the exploration
document leans on the gate chain in a way the gate chain does not support:

> 🔴 **No gate catches a mis-extraction.** Gate 0 compares
> `current[start:end]` against the bytes we extracted from the same file at
> the same offsets. If nothing has touched the file in between, it compares a
> value with itself — it detects staleness, not wrongness. Gate 1 sees a file
> that parses, because a block spliced back into the hole it came from usually
> does. Gate 2 counts symbols in the worker's output, not in our slice. The
> symbol-set gate compares before and after, and a truncated extraction
> corrupts both sides equally.

Extraction is the one place in this system where being wrong is not caught
downstream. That is an argument for a self-check and a calibration pass — §3.4
and §7 — and it is *not* an argument about which parser produces the tree,
because the parser was never what failed.

### 1.2 The evidence specific to Acorn

Three facts, measured today:

**Node ships Acorn inside the binary.** `require.resolve` under
`--expose-internals` resolves `internal/deps/acorn/acorn/dist/acorn` to the
identifier itself rather than to a path, which is what a builtin does, and it
reports version 8.16.0. It is a distinct object from the system copy Debian
installs at `/usr/share/nodejs/acorn/dist/acorn.js`, so this is Node's own
vendored parser and not the distribution's. Refusing Acorn on principle while
shelling out to a binary that carries Acorn is a distinction with no
consequence.

**It is reachable only through an unsupported flag.** `--expose-internals` is
exactly the kind of thing the exploration document was right to worry about
in the `com.sun.*` case, and worse: it is undocumented, unsupported, and
disabled in some builds. So Node's copy is evidence about Acorn's standing,
not a way to use it. We ship our own.

**There is no second candidate worth the comparison.** Espree wraps Acorn.
Meriyah and swc are less widely exercised or drag a native binary. The
TypeScript compiler API is a much larger dependency and is not official for
JavaScript either. Writing a JavaScript tokenizer ourselves is the
`tree-sitter` fidelity argument in reverse and would be the worst option on
the table by a wide margin.

### 1.3 The decision

| | JavaScript | Java |
|---|---|---|
| Extraction | **Acorn, vendored** | `javax.tools` + `com.sun.source.*` |
| Validation | **`node --check`, always** | `JavacTask.parse()`, parse phase only |

**Accepted for JavaScript: Acorn, vendored rather than depended upon.** A
single pinned MIT-licensed file committed under
`mcp_bifrost/languages/vendor/acorn.js`, shipped by the same `package-data`
mechanism that already ships `extract.php`, with its version and SHA-256
recorded next to it and asserted by a test. `pyproject.toml`'s
`dependencies = []` stays literally true, there is no `npm install` step, no
resolution at install time, no version drift between machines, and no
supply-chain surface beyond the one commit that introduces it. The comment in
`pyproject.toml` that currently justifies the empty dependency list by saying
each language is parsed by its own official tooling becomes false the day
this lands, and rewriting it honestly is part of the change, not an
afterthought.

**Not accepted:** an `npm`-resolved dependency, `node_modules` anywhere in the
runtime path, TypeScript or JSX (§10), or any use of Acorn for validation.

**For Java the question does not arise, and the exploration document
overstated the cost.** `com.sun.source.*` is not `com.sun.tools.javac.*`. The
Compiler Tree API is an exported package of the `jdk.compiler` module,
documented in the JDK API docs and reachable with no `--add-exports`, and it
is the supported way to do exactly this. The internal implementation package
underneath it is the one with no stability contract, and this plan never
touches it. The "principle cost: small" row of the exploration document's
table should read **zero**, and the "low-medium" for symbol extraction should
read **low**, conditional on the probes in §6.

### 1.4 What would falsify this, and the guard that runs continuously

The decision rests on the claim that Acorn and Node agree about what
JavaScript is. That is checkable rather than assumable, so it gets checked:
the calibration harness records, for every file in the corpus, whether Acorn's
accept/reject verdict matches `node --check`'s under the same source-type
(§3.5). Any disagreement is a defect in our source-type selection or a real
divergence, and either way the file is refused rather than guessed at. A
disagreement rate above zero on a real corpus is grounds to reopen §1.3, and
the number goes in `CHANGELOG.md` where it can be argued with.

---

## 2. Sequencing: JavaScript first

The exploration document recommends Java first, on the grounds that its worst
problem is a bounded engineering risk while JavaScript's is a decision about
principle. That was correct while the decision was open. It is now closed, and
with it closed the ordering reverses on five counts.

**The toolchain.** Measured today: `node` is present at v22.22.1; `java` and
`javac` are not on `PATH` at all. Java support cannot be written, run, tested
or calibrated on this machine until a JDK is installed, and every claim in the
exploration document's §1 is currently unverified as a result. JavaScript can
start today against a parser whose behaviour is already measured.

**There is a target.** `plan.md` §4.4 lists the sequence every new feature in
the deployment codebase follows, and step 4 is `public/js/…`. The frontend of
the one production application this tool exists to serve is JavaScript that
Bifrost currently cannot touch, so a `.js` adapter has a caller waiting.
Nothing in this repository names a Java codebase, and §13 has listed Java as
out of scope since v0.1. Building the adapter with a corpus is how PHP got
trustworthy; building one without a corpus produces a plausible adapter and no
evidence.

**The hard problem should get undivided attention.** JavaScript has the
third offset ruler, and this project's history says the offset bug is the one
that reaches disk (6 of 9 cases, silently, §4). Doing the harder of the two
first — while it is the only one in flight — is how it gets the scrutiny PHP's
byte bug needed and did not get until calibration forced it.

**The reverse-transfer argument is weaker than it looks.** The exploration
document argues Java first produces a second data point on bytes-versus-chars
before JavaScript's harder variant. But Java's variant *is* Python's variant —
character positions against a `CharSequence`, and `PythonAdapter._line_starts`
already solves it. There is no new information in doing it a second time.
JavaScript's UTF-16 variant is the one that is genuinely new, and solving it
first makes Java's a special case of an already-written conversion rather than
the other way round.

**Java's risks are the unmeasured ones.** Four of the five probes in §6,
Phase JV-1 could each force a redesign, and none of them can be answered from
here. A plan that starts with its unverified half is the thing §13's exit
criteria exist to prevent.

**Order: Phase 0 (shared debt) → JS-1 … JS-4 → JV-1 … JV-3.** Eight phases.
Java's probe phase can run early and cheaply as soon as a JDK exists, and
should, because a "no" answer there changes this document.

---

## 3. The JavaScript adapter

### 3.1 What gets created

| File | What it is |
|---|---|
| `mcp_bifrost/languages/javascript.py` | `JavaScriptAdapter`, `NodeBinaryMissing`, `_run()` — the shape of `php.py`, which is the adapter that already shells out |
| `mcp_bifrost/languages/extract.js` | the extractor and the counter, one process, three subcommands |
| `mcp_bifrost/languages/vendor/acorn.js` | pinned Acorn, UMD build, committed verbatim |
| `mcp_bifrost/languages/vendor/ACORN-LICENSE` | MIT text, required by the licence |
| `mcp_bifrost/languages/vendor/PROVENANCE.md` | version, upstream URL, SHA-256, date, and why it is vendored (§1.3) |
| `tests/test_javascript_adapter.py` | §8 |
| `tests/test_vendor.py` | the hash pin, and that the installed wheel contains the file |

### 3.2 What counts as a symbol

PHP had one answer (`function`, plus four container keywords) and Python had
two (`FunctionDef`, `ClassDef`). JavaScript has roughly a dozen ways to bind a
function to a name, and the difference between handling three of them and
handling seven is the difference between an adapter that works on a real
frontend and one that appears to work on a fixture. This is the most
consequential design table in the document.

| Source form | Addressable | `kind` | `fqn` | Symbol starts at |
|---|---|---|---|---|
| `function foo() {}` | yes | function | `foo` | `function` |
| `async function* foo() {}` | yes | function | `foo` | `async` |
| `class Foo {}` | yes | class | `Foo` | `class` |
| `bar() {}` in a class body | yes | function | `Foo.bar` | `bar` |
| `static bar() {}`, `#bar() {}` | yes | function | `Foo.bar`, `Foo.#bar` | the modifier |
| `get x() {}` / `set x() {}` | yes | function | `Foo.get x` / `Foo.set x` | `get`/`set` |
| `bar = () => {}` (class field) | yes | function | `Foo.bar` | `bar` |
| `const foo = () => {}` | yes, single declarator only | function | `foo` | `const` |
| `const foo = function () {}` | yes, single declarator only | function | `foo` | `const` |
| `export function foo() {}` | yes | function | `foo` | **`export`** |
| `export default function foo() {}` | yes | function | `foo` | `export` |
| `export default class Foo {}` | yes | class | `Foo` | `export` |
| `const a = 1, foo = () => {}` | **no** | — | — | — |
| `Foo.prototype.bar = function () {}` | **no**, phase 1 | — | — | — |
| `module.exports.foo = function () {}` | **no**, phase 1 | — | — | — |
| methods in an object literal | **no**, phase 1 | — | — | — |
| anonymous functions, IIFEs, callbacks | never | — | — | — |

Three of those rows are decisions rather than observations and each has a
reason worth keeping.

**The export wrapper is part of the symbol.** Measured: for
`export function foo(){}`, Acorn's `ExportNamedDeclaration` starts at the
`export` keyword and its `.declaration` starts seven characters later. Taking
the inner node is the Python decorator bug in a new costume — the worker
receives a block beginning `function foo`, returns one beginning
`export function foo` because that is what the surrounding file looks like,
and the splice produces `export export function foo`. Gate 1 catches that
particular one, which is luck rather than design; the same slip in the other
direction silently un-exports a symbol and gate 1 sees nothing wrong. Take the
outer node, as Python takes the decorator, and test both directions.

**Multi-declarator statements are refused, not guessed.** Replacing `foo` in
`const a = 1, foo = () => {}` means splicing inside a statement, and the
worker cannot be handed a block that reproduces it — there is no `const` to
return. `find()` raises `ExtractionError` naming the statement, which is the
same posture as PHP's ambiguity error: an error the orchestrator can act on
beats a patch it cannot see.

**Assignment-bound methods are out of phase 1 and said so out loud.** In a
CommonJS-era codebase `Foo.prototype.bar = function () {}` may be most of the
file. The assignment target is an arbitrary member expression, so "which
container does this belong to" has no answer a parser gives you — it is a
convention, and conventions are what calibration is for. The honest move is to
ship without them, measure what fraction of the real corpus they represent
(§7), and decide with the number in hand. What must not happen is that they are
silently absent and `summarise_file` reports a mostly-empty file as if that
were the file.

### 3.3 Offsets: three rulers, one contract

The exploration document's §2.2 is right that this is a third unit and not a
repeat of Python's. Here it is reproduced, today, before anything is built —
the same demonstration §4 makes for PHP:

```
// 🚀 launch
function alpha() { return 1 }

acorn node.start (UTF-16 code units):  13
codepoint index of the same position:  12
byte offset of the same position:      15

slice the file's BYTES at acorn's 13 → "h\nfunction alpha() {"
```

Three rulers, one rocket, and the corruption looks like code. A comment with
an emoji in it is not a hypothetical in a frontend codebase.

**The contract is the same one `extract.php` states in its header: the
extractor emits byte offsets and nothing else.** No UTF-16 index ever crosses
into Python. The conversion happens in `extract.js`, where the string and the
buffer are both in hand, and `javascript.py` receives a JSON document
indistinguishable in shape from `extract.php`'s.

The algorithm mirrors `PythonAdapter._line_starts` in structure, with the
per-line lookup that Python does not need because `ast` already gives it a
line number:

```
build once, one pass over the decoded string:
    lineStartsU16[]   u16 index of the first unit of each line
    lineStartsByte[]  byte offset of the first byte of each line

byteOf(u16Index):
    i = binary search in lineStartsU16 for the line containing u16Index
    return lineStartsByte[i]
         + Buffer.byteLength(text.slice(lineStartsU16[i], u16Index), "utf8")
```

O(n) to build, O(line length) per lookup, and the per-line slice is short
enough that the native `byteLength` fast path is the right tool. The naive
version — `Buffer.byteLength(text.slice(0, i))` per symbol — is correct and
quadratic, which is fine on a 200-symbol file and is not fine on the bundled
artefacts §9 warns about.

Two things the line table must get right, both measured as real:

**A BOM is one UTF-16 unit and three bytes.** `fs.readFileSync().toString()`
keeps `﻿`; Acorn reports the first node of `﻿export function…` at
u16 index 1, with 3 bytes preceding it. Do not strip it — stripping changes
the byte offsets of the whole file relative to what is on disk, which is the
one thing that must not happen. Carry it as a 3-byte, 1-unit first character
and let the conversion do its job.

**CRLF changes nothing and must be shown not to.** Byte offsets are byte
offsets, and `strip_indent`/`apply_indent` split on `\n` and leave the `\r`
at the end of each line where it was. This is a case where the right answer is
already implemented and the risk is that someone later "fixes" it; a test with
a CRLF fixture is the cheapest way to nail it down.

### 3.4 The extractor's self-check — the gate that does not exist yet

§1.1 established that nothing downstream catches a mis-extraction. PHP
answered this with `extract.php`'s reconstruction check and exit code 4.
`extract.js` gets the same discipline in the form the AST allows, and it is
mandatory, not decorative:

1. `Buffer.byteLength(text, "utf8") === buf.length` — the file round-trips
   through UTF-8. A lone surrogate or a mis-declared encoding fails here
   rather than producing offsets that are wrong by a variable amount.
2. For every emitted symbol,
   `buf.slice(startByte, endByte).toString("utf8") === text.slice(startU16, endU16)`.
   This is the conversion checking itself against the two representations it
   sits between, per symbol, and it is what an off-by-one in `byteOf` fails.
3. Symbols are emitted sorted by `start_byte`, and no two overlap except by
   containment.

Any failure exits 4 with a message naming the symbol, and `javascript.py`
surfaces it as `ExtractionError` — "the offsets are not trustworthy" rather
than a symbol map that looks fine.

**And a proposal that outlives this document.** The self-check above is
per-language and internal. There is a cheap, language-agnostic gate that would
have caught the PHP interpolation bug *before* it corrupted a file, and it
does not exist:

> **Extraction self-parse.** Before a block is sent to the worker, the
> extracted bytes must themselves parse and declare exactly one symbol, whose
> name matches the one that was asked for. `adapter.count_symbols(block) == 1`
> is already implemented for every adapter; this is the same call, applied to
> our slice instead of the worker's output.

A truncated symbol does not parse. A symbol that swallowed its neighbour
declares two. This can fail, it can be shown to fail by mutation, and it costs
one parse — free in Python, and free in JavaScript and Java if it is folded
into the same subprocess invocation as the extraction (§3.7). It belongs in
`gates.py` as `check_extraction`, called from `engine.py` at resolve time, and
it is worth landing in Phase 0 for all four languages rather than as a
JavaScript detail.

### 3.5 Module or script — the decision gate 1 has to agree with

This is the trap the exploration document missed, and it is a
gate-that-cannot-pass rather than a gate that cannot fail. Measured:

```
node --check < esm.js                          rc=1   ← rejects valid ESM
node --check --input-type=module   < esm.js    rc=0
node --check --input-type=commonjs < esm.js    rc=1
```

A perfectly ordinary `.js` file containing `import x from "y"` is rejected by
bare `node --check` on stdin. Ship that as gate 1 and every ESM file in the
target codebase becomes permanently unwritable: extraction succeeds, the
worker returns good code, and the syntax gate refuses it forever with an error
about an unexpected token that has nothing to do with what was changed.

So the source type is a decision the adapter makes once, per file, and then
uses for **both** extraction and validation:

1. `.mjs` → module. `.cjs` → script.
2. `.js` → the nearest `package.json` walking upward: `"type": "module"` →
   module, otherwise script.
3. If the chosen type fails to parse and the other succeeds, use the other and
   record that it was inferred — Node 22 does its own detection, so a file can
   legitimately disagree with its `package.json`.
4. If neither parses, raise `ExtractionError`. Never guess.

`validate()` then passes `--input-type=module|commonjs` explicitly, so the two
halves cannot drift. The equivalence check in §1.4 is what proves they have
not.

### 3.6 Validation

`node --check` with the source type from §3.5, over stdin. Measured: stdin
works and reports the right exit code in both directions (rc=1 on a syntax
error, rc=0 on a good file); my first attempt at measuring this read the exit
status of a pipeline instead of Node's, and got the wrong answer, which is
worth recording because it is exactly how a validator that always passes gets
shipped. The test in §8 asserts the failure direction, not the success
direction.

No temp file. The exploration document suggests one "to keep the same shape as
the other two adapters", and that is the wrong tie-breaker: PHP uses a temp
file because `php -l` demands a path, and Python uses none because `ast.parse`
takes bytes. The shape that is actually shared is "hand the official tool the
whole reconstructed file and believe it", and stdin does that with one less
failure mode.

Syntax only, as everywhere else. `node --check` does not resolve a single
import, does not know whether `lodash` is installed, and passes a call to a
function that does not exist — the same boundary `php -l` and `ast.parse`
draw, for the same reason.

Diagnostics: Node writes the offending line, a caret, and
`SyntaxError: <message>` to stderr, prefixed `[stdin]:<line>`. Take the
`SyntaxError:` line and the `[stdin]:N` line and drop the rest, the same
surgery `PhpAdapter.validate` performs on `php -l`'s output and for the same
reason — an unactionable rejection forces the file re-read this project exists
to avoid.

### 3.7 One process per question

Measured on this machine, 20 invocations each:

| Operation | Per call |
|---|---|
| `ast.parse` (in-process) | 0.04 ms |
| `php -l` | 76 ms |
| bare `node -e "0"` | 352 ms |
| `node --check <file>` | 345 ms |
| `node` + require Acorn + parse | 420 ms |

Node's startup dominates completely; `--check` is not measurably more
expensive than starting Node and doing nothing. The exploration document
scores JavaScript validation "very low — `node --check` is official and cheap".
Against `ast.parse` it is four orders of magnitude more expensive, and against
`php -l` it is 4.5×.

This is a design constraint, not a footnote. A single `fix_symbol` currently
calls `symbols()` to resolve, `validate()` for gate 1, and `count_symbols()`
for gate 2, plus a re-resolve before the write; insertions add another
`symbols()` for the symbol-set gate. At 350 ms of interpreter startup each,
that is 1.4–2.1 s of pure process spawning per write, against a worker call
measured at 2.6 s. JavaScript writes would be roughly twice as slow as PHP
writes for reasons that have nothing to do with the work.

Two responses, in order:

**Fold the questions together.** `extract.js` answers `symbols`, `count` and
`validate` as subcommands, and the adapter asks for everything it needs in one
invocation where the engine's call pattern allows — `symbols` returns the
symbol map *and* the extraction self-parse result (§3.4) in one document.
`PhpAdapter` already pays this cost twice by calling the extractor separately
in `symbols()` and `cases()`; at 76 ms that is tolerable and at 350 ms it is
not, so JavaScript does not copy that shape.

**Measure before optimising further.** A persistent Node process behind a
line-delimited protocol removes the startup cost entirely and adds a lifecycle,
a hang, and a new failure mode to a system whose selling point is that nothing
reaches disk broken. It is not phase-1 work. Phase JS-2's exit criterion
records the per-write wall time so the decision has a number attached; the
threshold for revisiting it is stated there.

### 3.8 Indentation and blank lines

Not semantic, so §8's `normalise()` round-trip machinery is not load-bearing
the way it is in Python — but it is not idle either. A JavaScript method
containing a template literal whose body starts at column zero is the exact
shape of the Python triple-quoted-string case that `normalise()` was written
for, and re-indenting it changes the program's data. That guard is byte-level
and language-agnostic, so it already covers this; what is missing is a test
proving it covers it, which §8 supplies. Assuming a generic guard handles a
new case is how the guard stops handling it.

`indent_unit = "  "` — two spaces, because that is what Prettier's default and
the Airbnb and StandardJS styles all produce, and it is only ever consulted
when a container has no member to copy from. The exploration document is right
that this fallback has no strong claim to correctness in JavaScript. The
correct response is to make the number an observation rather than a taste:
Phase JS-3's calibration reports the modal indentation of the corpus, and if
it is not two spaces the constant changes and the reason goes in
`CHANGELOG.md`.

`blank_lines(indent)` → 1 everywhere, PSR-12-style rather than PEP 8-style.
Prettier does not insert blank lines between class members or top-level
declarations, so one is the smallest choice that reads as deliberate.
Calibration reports the modal gap and this changes if the corpus disagrees.

### 3.9 `count_symbols`

Same contract as everywhere: how many symbols the block declares **at its own
level**, containers counting as one. Python parses the block as a module and
counts top-level definitions; PHP wraps it in a probe class and falls back to
bare. JavaScript needs the same two-stage attempt for the same reason — a
class method (`bar() {}`) is not a valid program on its own:

1. Parse the block bare, in the file's source type. If it parses, count
   top-level function/class declarations and single-declarator function-bound
   variable declarations, unwrapping `export` nodes.
2. If it does not parse, wrap it in `class __BifrostProbe { … }` and count the
   probe's direct members.
3. If neither parses, raise `ExtractionError` naming the syntax error — which
   is what gate 2 turns into "block not parsable".

Both attempts happen inside one Node invocation, per §3.7.

---

## 4. The Java adapter

Everything in this section is unverified. It is written as a design so that
Phase JV-1's probes have something specific to confirm or refute, and each
subsection names what would break it.

### 4.1 What gets created

| File | What it is |
|---|---|
| `mcp_bifrost/languages/java.py` | `JavaAdapter`, `JavaBinaryMissing`, `_run()` |
| `mcp_bifrost/languages/Extract.java` | the extractor, `javax.tools` + `com.sun.source.*` |
| `tests/test_java_adapter.py` | §8 |

### 4.2 Extraction

`ToolProvider.getSystemJavaCompiler()` → `getTask(...)` with a
`SimpleJavaFileObject` reading the file → `JavacTask.parse()` →
`CompilationUnitTree`, walked with a `TreeScanner`. `Trees.instance(task)
.getSourcePositions()` supplies positions.

**`.parse()` only, never `.analyze()`.** The exploration document is right and
the reason is worth restating in this project's terms: `.analyze()` resolves
every import, needs a classpath, and a single file lifted out of a real
project almost never resolves. Gate 1 is syntax-only in every other language
by deliberate choice; the parse phase gives exactly that boundary and nothing
more.

| Java construct | `kind` | Notes |
|---|---|---|
| `class`, `interface`, `enum`, `record`, `@interface` | container | mirrors PHP's four container keywords |
| method, constructor | function | constructor's name is the class name |
| static/instance initialiser blocks | not addressable | they have no name, like PHP closures |
| anonymous classes, lambdas | not addressable | same |
| local classes inside a method body | not addressable, phase 1 | reachable, but the fqn shape is unsettled |

Nesting uses `.` as the separator — `Outer.Inner.method` — because that is
Java's own source syntax, where PHP uses `::` for the same relationship.
`check_symbol_set`'s root detection already handles both separators.

### 4.3 Overloading — the first thing that forces a change above the adapter

The exploration document's §5 says "no protocol change for either language".
That is true for JavaScript and false for Java.

`Symbol.fqn` is a string of the form `Class::method` or `Class.method`, and
`find()` treats two matches as an ambiguity the caller must resolve by
qualifying. In PHP and Python there is always a qualification that works,
because neither language permits two methods of the same name in one class.
Java does. `Foo.bar(int)` and `Foo.bar(String)` are different methods with
identical fully-qualified names, and no amount of qualifying at the class level
separates them — so `fix_symbol("Foo.bar")` would raise "ambiguous, qualify it"
and then list two identical alternatives. The error is unactionable, and the
symbol is unaddressable by the tool's primary mode.

The fix is small but it is above the adapter: **when and only when a name is
overloaded within its class, the Java adapter emits the parameter type list as
part of the fqn** — `Foo.bar(int)`, `Foo.bar(java.lang.String)` — using the
declared (not erased) types as written in the source, so the orchestrator can
produce the string by reading the signature it already has. Unique names keep
the plain `Class.method` form, so nothing else changes shape.

Two things this touches:

- `find()` in `java.py` matches on fqn first and bare name second, exactly as
  the other two adapters do. A bare `Foo.bar` against two overloads still
  raises — but now the alternatives it lists are distinct and pasteable,
  which is the whole point.
- `check_symbol_set`'s root detection walks `n.startswith(other + sep)` for
  `sep in (".", "::")`. `Foo.bar(int)` does not begin with `Foo.bar.`, so
  overloads correctly count as separate roots. Verified by reading; a test
  makes it stay true.

Constructors take the class name as their method name — `Foo.Foo`, or
`Foo.Foo(int)` when overloaded — rather than a synthetic `<init>`, because the
orchestrator writes these strings by looking at source.

### 4.4 Offsets

`SourcePositions.getStartPosition()` and `getEndPosition()` return positions
in a `CharSequence`: characters, not bytes, and not UTF-16 units in the
JavaScript sense — Java's `char` *is* a UTF-16 unit, so a supplementary
character occupies two positions here as well. In practice
`Extract.java` reads the file as bytes, decodes once, and converts with the
same line-table approach as §3.3, emitting byte offsets and nothing else. The
JavaScript conversion is the general case; Java is the same code in a
different language.

**The probe that matters:** `getEndPosition()` returns `NOPOS` unless the
compilation was configured to record end positions. Several tools pass
`-Xjcov` for exactly this. If the probe in Phase JV-1 finds end positions
absent by default, the option list changes and the plan is otherwise
unaffected; if `-Xjcov` does not supply them either, the design changes
materially and JV-2 is re-planned before it starts. This is the single
highest-value probe in the phase.

### 4.5 The preamble — Javadoc is not in the tree

PHP's `extract.php` finds the docblock because `token_get_all()` emits
`T_DOC_COMMENT` as a token. Python's adapter finds a leading comment block by
scanning lines backwards. Javac does neither: comments are discarded during
parse and are not nodes. `DocTrees.getDocCommentTree()` can recover the text,
but its position requires `DocSourcePositions` and a lot more ceremony than
this needs.

So Java uses Python's approach, scanning bytes backwards from the symbol's
start over whitespace:

- if the preceding non-whitespace bytes end `*/`, walk back to the matching
  `/*` or `/**` and take that offset as `doc_start_byte`;
- otherwise, absorb a contiguous run of `//` line comments the way
  `PythonAdapter` absorbs a run of `#` lines;
- annotations need no special handling **if** javac's start position for a
  declaration includes its modifiers and annotations, which is the second
  probe in Phase JV-1. If it does, `@Override` is inside the symbol, matching
  Python's treatment of decorators. If it does not, the start must be walked
  back over the annotation list explicitly, and the `@ deco` lesson from
  `python.py` applies verbatim: find the `@` character, do not compute it.

### 4.6 Validation

The same `JavacTask.parse()`, over the reconstructed file, reporting the first
diagnostic with its line number. A `DiagnosticCollector` gives structured
diagnostics, which is better than either `php -l`'s stderr scraping or
`node --check`'s.

What it does not check is worth naming because the gap is wider here than in
the other three languages. Java is statically typed and separately compiled, so
the population of worker mistakes that are syntactically valid and still fatal
is much larger: a missing `import`, a wrong type, an unhandled checked
exception, a method that does not exist on the receiver. In PHP and Python
those are runtime errors that a smoke test can find; in Java they are compile
errors that gate 1 will pass and that no test can find because the project no
longer builds.

The mitigation is real but is not phase-1 work: an optional gate 1.5 running
`javac -d <tmp> -cp <classpath>` when a classpath can be discovered, off by
default, because discovering it means understanding Maven or Gradle and that
is a different project. What phase 1 owes is honesty in the tool description:
for Java, gate 1 covers less than it does elsewhere.

### 4.7 The compile-once cache

The exploration document proposes `java Extract.java <file>` — JDK 11
single-file source-launch mode — "so no separate compile step, matching
`php extract.php` for operational simplicity". Operationally it is not
matching: single-file source launch **compiles the source in memory on every
invocation**, on top of JVM startup. Node's 350 ms is already a design
constraint (§3.7); a JVM start plus a compile per call is likely worse, and
the extractor is called two to five times per write.

Design: compile once on first use into a cache directory keyed by JDK version
(`~/.cache/mcp-bifrost/extract-<jdk>/`), fall back to source-launch if the
cache cannot be written, and never ship prebuilt `.class` files in the wheel —
bytecode is tied to the JDK that produced it, and a stale class file is a
worse failure than a slow one. Phase JV-1's third probe measures both paths so
the choice is made on a number.

### 4.8 Indentation

Brace-delimited, so `normalise()` is not load-bearing — except for text blocks
(`"""`), Java 15+, which are the Python triple-quoted case again. Java strips
incidental indentation relative to the least-indented line of the block, so
uniformly re-indenting every line is semantically neutral *if* the closing
delimiter moves with the body, and the `normalise()` round-trip guard refuses
the transformation when it would not be reversible. Safe by construction and
tested rather than assumed, same as §3.8.

`indent_unit = "    "` — four spaces, the Oracle/Sun convention, over Google
Java Style's two. The tie-break is that this constant is consulted only when a
container has no member to copy from, i.e. for an empty class, and being wrong
there costs one badly-indented first method that the next `insert_symbol`
copies correctly. Calibration reports the modal indentation of the corpus and
the constant follows the number.

---

## 5. Everything that gets edited

| File | Change | Phase |
|---|---|---|
| `mcp_bifrost/engine.py` | import the adapters; `ADAPTERS["javascript"] = JavaScriptAdapter()`, `ADAPTERS["java"] = JavaAdapter()`. `adapter_for()` needs no change — it already iterates `extensions` | JS-2, JV-2 |
| `mcp_bifrost/engine.py` | call the new `gates.check_extraction` at resolve time in `fix_symbol`, `fix_symbols`, `insert_symbol` | 0 |
| `mcp_bifrost/gates.py` | new `check_extraction`; per-language `_VAR`/`_KEYWORD` for `check_substance` (§9.1) | 0 |
| `mcp_bifrost/worker.py` | `strip_fences` — the accepted fence tags are `("", "php", "python", "py")`; add `js`, `jsx`, `javascript`, `mjs`, `java`. A fenced `js` block currently keeps its opening fence and is then rejected by gate 1 | 0 |
| `mcp_bifrost/worker.py` | per-language notes in the system prompt (§9.4) | JS-3, JV-3 |
| `mcp_bifrost/heimdall.py` | `credential-literal`'s quote class is `['"]`; add the backtick so a secret in a JavaScript template literal is seen (§9.2) | 0 |
| `mcp_bifrost/hooks.py` | `ADAPTED_EXTENSIONS` += `.js`, `.mjs`, `.cjs`, `.java`; new exclusion predicate for generated and vendored JavaScript (§9.3) | JS-4, JV-3 |
| `tests/test_hooks.py` | the ADAPTERS↔ADAPTED_EXTENSIONS sync assertion needs **no change** and must not be given one — it fails the moment an adapter is registered without the constant, which is the design working. New tests for the exclusion predicate | JS-4 |
| `pyproject.toml` | `package-data` += `"*.js"`, `"*.java"`, `"vendor/*"`; classifiers += Java, JavaScript; rewrite the `dependencies = []` comment, which currently justifies the empty list with a claim §1.3 makes false | JS-2 |
| `calibratge/calibra.py` | `php_symbols()`/`php_lint()` → route through `engine.adapter_for`; `php_ok` → `syntax_ok`; `sig_ok`'s signature regex per language; `TARGET_GLOB` already an env var | 0 |
| `server.json` | the description says "PHP and Python" | JS-4, JV-3 |
| `README.md`, `docs/manual.md` | the language list, and the note about which binaries each language needs | JS-4, JV-3 |
| `docs/architecture.md` | §2's table, §12 (the officiality rule as §1.1 restates it), §13 (Java leaves "out of scope"), and the measured numbers from §7 | end of each language |
| `CHANGELOG.md` | per phase, with the calibration numbers | every |

---

## 6. Phases and exit criteria

§13's phases each have a number that has to come out right. These do too. A
criterion that reads "works correctly" is not one.

### Phase 0 — the language-agnostic debt

Everything in §5 marked phase 0. All of it is work on the existing four-column
system, none of it needs Java or Node, and all of it is currently invisible
because PHP and Python happen not to expose it.

**Exit:** every change has a test that fails against the current code and
passes after — demonstrated by running the new tests on the parent commit, not
asserted. `check_extraction` rejects a deliberately truncated PHP symbol
containing `"{$var}"` interpolation, which is the 0.1.x corruption reproduced
and caught. `calibra.py --dry-run` picks cases from a Python corpus through
`adapter_for`, with no `extract.php` on the path.

### Phase JS-1 — the extractor, alone

`extract.js`, the vendored Acorn, `javascript.py`'s `symbols()`/`find()`, and
nothing else. No engine registration, no gates, no worker.

**Exit:**
- Extraction over a first-party JavaScript corpus of **≥150 files and ≥1,000
  symbols** (§7), with **zero** extractor aborts and **100%** of symbols
  passing the §3.4 self-check.
- The corpus contains, as real files rather than fixtures, at least one file
  with a BOM, one with CRLF line endings, one with an astral character before
  a symbol, one hashbang script, one ESM file and one CommonJS file.
- Acorn and `node --check` agree on validity for **100%** of the corpus under
  the §3.5 source-type rule. Any disagreement is investigated before JS-2, not
  after.
- The self-check is shown to be able to fail: an injected off-by-one in
  `byteOf` makes the run abort. Recorded, then reverted.

### Phase JS-2 — the adapter behind the gates, stub worker

Registration in `ADAPTERS`, all four gates, `fix_symbol`, `fix_range`,
`fix_symbols`, `revert_session`. `StubWorkerServer`, no API key.

**Exit:**
- **12 chained `fix_symbol` corrections against the largest first-party `.js`
  file in the corpus (≥800 lines)**, 12/12 applied, `node --check` clean after
  each, the symbol set unchanged, gate 0 verified at every step, and
  `revert_session` restoring the file byte for byte.
- The full existing suite green with `.js` registered, including
  `tests/test_hooks.py`'s sync assertion.
- Per-write wall time recorded. **If a single `fix_symbol` spends more than
  1.5 s in Node subprocesses**, §3.7's persistent-process question is opened
  with that number attached; below it, it stays closed and the number goes in
  `CHANGELOG.md` so the next person does not have to re-measure.

### Phase JS-3 — calibration against the real worker

§7. The first phase that spends money and the first that can refute anything.

**Exit:** the numbers in §7.3 met, and `brainstorm/calibration-js.md` written
in the shape of `calibration-results.md` — findings, refutations, and what
changes in this plan as a result.

### Phase JS-4 — generation, and enrolment in the hook

`insert_symbol`, `create_file`, `patch_group` for `.js`; `ADAPTED_EXTENSIONS`
and the exclusion predicate; documentation.

**Exit:**
- A new module generated by analogy from a real sibling, passing gate 1, the
  nonempty gate and the project's own lint, applied and reverted.
- **`insert_symbol` after a symbol that ends without a semicolon** is
  exercised deliberately (§9.5) and the symbol-set gate refuses the block that
  ASI would have swallowed — a test that fails if the gate is removed.
- The hook's exclusion predicate refuses to block `node_modules/`, `dist/`,
  `*.min.js`, and any file over the size threshold, with a test per case, and
  blocks an ordinary first-party module.

### Phase JV-1 — the probes

Blocked on a JDK existing. Cheap, and it changes this document.

Five questions, each answered by a recorded command and its output:

1. Does `getEndPosition()` return real positions by default from a
   `JavacTask.parse()`, or is `-Xjcov` (or another option) required? (§4.4)
2. Does `getStartPosition()` for a method or class include its modifiers and
   annotations? (§4.5)
3. What does `java Extract.java <file>` cost per invocation, against a
   precompiled class, on a real file? (§4.7)
4. Does `com.sun.source.*` resolve with no `--add-exports` on JDK 17 and JDK
   21? (§1.3)
5. Does `parse()` on a file whose imports do not resolve produce a clean tree
   and no diagnostics? (§4.2)

**Exit:** all five answered and recorded in the phase's commit message. A
"no" on 1 or 5 re-plans JV-2 before it starts.

### Phase JV-2 — extractor and adapter

`Extract.java`, `java.py`, registration, gates, the overload fqn (§4.3).

**Exit:** the same shape as JS-1 and JS-2 combined, against a Java corpus
(§7.2) — ≥150 files, ≥1,000 symbols, zero aborts, 100% self-check, plus **10
chained corrections against a real file of ≥800 lines** with zero corruption
and gate 0 verified at every step. Additionally: a class containing two
overloads of one name resolves to two distinct addressable symbols, and
`fix_symbol` on the ambiguous bare name lists two distinct alternatives.

### Phase JV-3 — calibration and generation

As JS-3 and JS-4.

**Exit:** §7.3's numbers on the Java corpus, plus one generated class that
compiles against its project (not merely parses) — the one place where the
gap in §4.6 is checked by hand because no gate checks it.

---

## 7. Calibration

`calibra.py` exists because "does the worker do this job on real code" is not
answerable by reading. It found the byte bug for PHP before a single line of
the server was written, at a cost of cents. Neither new language is trusted
without the same pass.

### 7.1 The JavaScript corpus

The frontend of the deployment codebase named in `plan.md` §4.4 step 4:
`public/js/**`, first-party only, `node_modules/`, `dist/`, `vendor/` and
`*.min.js` excluded. If it does not reach 150 files or 1,000 symbols, top up
with a widely-used open-source package that is plain JavaScript rather than
compiled output — the requirement is *real code written by people*, since
generated bundles have neither the comments nor the encoding variety that
produce the bugs worth finding.

### 7.2 The Java corpus

There is no first-party Java anywhere in reach, and this is the honest weak
point of Java support (§2). The substitute is a real open-source project of
comparable shape — a business application rather than a library, since the
symbol-size distribution is what makes the calibration representative. It is a
substitute, and the `CHANGELOG` entry says so.

### 7.3 What each run must produce

Reusing `calibra.py`'s metric names, generalised per Phase 0:

| Metric | Threshold | Why this threshold |
|---|---|---|
| `json_ok` | ≥ 95% | measured 9/9 for PHP; a drop is a prompt problem |
| `offsets_ok` | **100%, no exceptions** | anything less is our bug, not the worker's. This is the metric that failed 6/9 for PHP and it is a stop-the-line defect |
| `syntax_ok` | ≥ 90% | the retry path exists for the rest |
| `sig_ok` | ≥ 95% | |
| `identity_ok` | ≥ 9/10 on the identity task | the question that decided the project, asked again per language |
| `no_loss` | 100% on additive tasks | 3/3 for PHP; a failure here promotes the substance gate |
| `indent_ok` | recorded, not gated | `normalise()` makes this cosmetic; the number decides `indent_unit` and `blank_lines` |
| fences | recorded | a non-zero rate means §5's `strip_fences` list is doing real work |
| Acorn↔`node --check` agreement | **100%** | JavaScript only; §1.4 |

Fewer than 30 cases proves little — PHP's 9 were enough to find one
catastrophic bug and not enough to rule out the substance risk, which is why
gate 3 is still off by default. 30 cases spread across the size buckets
`calibra.py` already implements, at a few cents, is the right size.

### 7.4 The bug classes each run is hunting

Calibration finds what it looks for plus one thing nobody expected; PHP's
interpolation brace and Python's triple-quoted string were the "plus one" in
each case. The list of what to look for deliberately is:

**JavaScript.**

- 🔴 *Offsets under UTF-16.* An emoji or any astral character in a comment or
  string before a symbol. This is the direct analogue of PHP's Finding 1 and
  it has the same silent signature: the block still looks like code. The demo
  in §3.3 is the shape; the corpus must contain the real thing.
- 🔴 *The BOM.* One unit, three bytes, at offset zero, shifting every symbol
  in the file by two.
- 🔴 *Template literals.* The Python triple-quote bug, exactly: a multi-line
  string whose body sits at a shallower indentation than the block, where
  re-indenting changes the program's data and no gate can see it. Whether
  `normalise()`'s round-trip guard actually catches this in JavaScript is a
  measurement, not a deduction.
- 🟡 *ASI at insertion boundaries.* §9.5.
- 🟡 *Source-type disagreement.* §3.5, measured as the agreement metric.
- 🟡 *Coverage of assignment-bound functions.* Not a bug but a number: what
  fraction of the corpus's real functions are `Foo.prototype.bar = …` or
  object-literal methods, i.e. invisible to phase 1 (§3.2). Above roughly a
  quarter, the exclusion is not defensible and the table changes.
- 🟡 *Style drift.* Semicolons, quote style, arrow bodies. Cosmetic in PHP;
  in JavaScript the repository usually has a linter with an opinion, so the
  run records whether output is lint-clean, not just parse-clean.

**Java.**

- 🔴 *Offsets under `char` positions.* Python's bug in Java's clothing, plus
  the supplementary-character case that Python does not have.
- 🔴 *End positions absent.* If probe 1 was answered wrongly, every symbol
  ends at `NOPOS` and the failure is total rather than subtle. Cheap to
  detect, catastrophic to miss.
- 🔴 *Annotations detached.* The Java form of the PHP attribute bug and the
  Python decorator bug — a splice between `@Override` and the method it
  annotates passes every gate and only a human reading the diff sees it.
- 🔴 *Text blocks.* §4.8.
- 🟡 *Overloads.* Two methods, one name, one class: does `find()` produce two
  distinct, pasteable addresses (§4.3)?
- 🟡 *Generic methods.* `<T> void foo()` — where does the start position land
  relative to the type parameter list?
- 🟡 *The compile gap.* Record how many worker outputs pass `parse()` and fail
  `javac`. That number is the size of the hole §4.6 describes, and it is the
  one number that decides whether gate 1.5 is optional or mandatory.

---

## 8. Test plan

The rule is one line long and it is the only thing this project asks of
contributors: **every test must be able to fail.** For an adapter that means
each test names a specific input whose wrong handling produces a specific
wrong output, and — for the ones marked ⚑ — the test is run against
deliberately broken code once, to watch it fail, before being committed.

`tests/test_javascript_adapter.py`, in the shape of
`tests/test_python_adapter.py`:

*Offsets.*
- ⚑ `test_the_trap_is_armed` — the fixture actually contains an astral
  character before the first symbol, asserted directly, so the tests below
  cannot pass by testing ASCII. This is the pattern `test_python_adapter.py`
  already uses and it is the reason that file's other assertions mean
  anything.
- `test_extraction_lands_on_the_correct_bytes` — a symbol after an emoji
  comment slices to bytes beginning `function`, not `h\nfunction` (§3.3).
- `test_splice_roundtrip_is_byte_exact`.
- `test_a_bom_does_not_shift_every_symbol` — first symbol's `start_byte` is 3
  greater than its UTF-16 index would suggest.
- `test_crlf_line_endings_do_not_shift_offsets`.
- `test_a_file_without_a_trailing_newline_still_slices`.

*What is a symbol.*
- `test_the_export_keyword_is_part_of_the_block` — `export function foo(){}`
  starts at `export`, not at `function`.
- `test_export_default_class_is_one_container`.
- `test_an_arrow_bound_to_const_is_addressable` — and starts at `const`.
- ⚑ `test_a_multi_declarator_statement_is_refused_with_its_text` — raises,
  and the message names the statement. Fails if someone later makes it
  "helpfully" return the inner declarator.
- `test_a_class_field_arrow_is_a_method_of_its_class`.
- `test_a_getter_and_setter_of_one_name_do_not_collide`.
- `test_an_anonymous_iife_is_not_addressable`.
- `test_a_private_method_name_survives_the_hash`.
- `test_a_hashbang_script_parses`.

*Source type and validation.*
- ⚑ `test_esm_is_not_rejected_by_the_syntax_gate` — the measured trap in
  §3.5. Fails against a naive `node --check` with no `--input-type`, which is
  the implementation anyone would write first.
- `test_a_commonjs_file_with_require_validates`.
- ⚑ `test_a_syntax_error_is_actually_rejected` — the direction that matters.
  A validator that always returns True passes every other test in this file.
- `test_a_syntax_error_reports_its_line`.
- `test_syntax_only_a_call_to_nothing_still_parses`.
- `test_neither_source_type_parsing_raises_rather_than_guessing`.

*Counting and gates.*
- `test_one_function_is_one`, `test_a_class_with_methods_is_one`,
  `test_two_siblings_are_two`, `test_a_nested_helper_belongs_to_its_parent`,
  `test_an_unparsable_block_says_so` — the five `count_symbols` cases every
  adapter has.
- `test_a_bare_method_body_counts_through_the_probe_class`.
- ⚑ `test_a_template_literal_at_column_zero_is_sent_unnormalised` — asserts
  `normalise()` returns an empty indent for that block. Fails if the guard is
  removed, which is the point.
- ⚑ `test_asi_would_swallow_the_insertion_and_the_gate_refuses_it` (§9.5).

*The extractor's own honesty.*
- ⚑ `test_the_self_check_aborts_on_a_bad_offset` — runs `extract.js` with an
  injected conversion fault (via an env var the extractor honours only under
  a test flag, or a patched copy in a temp dir) and asserts exit code 4. A
  self-check nobody has watched fail is decoration.
- `test_invalid_utf8_is_refused_rather_than_mapped`.

`tests/test_java_adapter.py` mirrors it: the annotation-attachment tests
(against `python.py`'s decorator suite), the overload-addressing tests (§4.3),
text blocks against the template-literal tests, `parse()`-not-`analyze()`
proven by a file whose imports do not resolve extracting cleanly, and a
`javac`-clean-but-`parse`-dirty pair proving gate 1 is syntax-only.

`tests/test_vendor.py`:
- `test_the_vendored_acorn_matches_its_recorded_hash` — the pin.
- `test_the_vendored_acorn_is_present_in_the_installed_package` — the same
  reasoning as the existing test that opens the installed `extract.php`: a
  wheel that installs cleanly and fails at runtime on every operation is the
  worst shape a packaging bug takes.

**One test this suite must not acquire.** `tests/support.py`'s
`requires_php`/`requires_git` skip guards are honest — "without `php` the PHP
half of the suite is not proven, and saying so is better than claiming a pass
it did not earn". Adding `requires_node` and `requires_java` in the same shape
is right, and it creates a hazard the existing two do not: on a machine with
no JDK, *the entire Java suite skips and the run is green*. A skipped test
cannot fail, so a whole language's worth of them can pass into the repository
untested. The mitigation is one test that can fail:

- ⚑ `test_the_java_suite_actually_ran` — under `BIFROST_REQUIRE_JAVA=1`,
  fails if zero Java tests executed. Set in CI and in the release checklist,
  unset on a laptop.

---

## 9. Risks the exploration document did not name

Its own risk table is not repeated. These are gaps in it, found by reading the
code it says is unaffected and by measuring the tools it says are cheap.

### 9.1 "Perimeter/structural gates: zero" is wrong — gate 3 is PHP-shaped

`gates.py` `check_substance` compares three sets before and after. One of them
is built by `_VAR = re.compile(rb"\$([A-Za-z_]\w*)")` — PHP sigil variables.
In Java and JavaScript that set is **always empty on both sides**, so a third
of the gate silently compares nothing and reports agreement. `_KEYWORD` is
likewise a PHP list: it carries `elseif`, `foreach` and `match`, and lacks
`instanceof`, `synchronized`, `do`, `await`, `of` and `=>`.

This is the RF-1 failure mode reintroduced by omission — a check that cannot
fail, emitting a positive signal. Gate 3 is off by default, which limits the
damage and does not excuse it, since `allow_removal=False` on an opt-in run is
precisely when someone is relying on it. Per-language patterns, in Phase 0,
with a test per language asserting that a deleted `if` branch is actually
detected.

### 9.2 The secrets gate has a JavaScript-shaped hole

`heimdall.py`'s `credential-literal` pattern requires the value to be in
`['"]`. JavaScript's third string delimiter is the backtick, and
``const apiKey = `sk_live_…` `` is ordinary modern code. Vendor-shaped secrets
still match their own patterns and the entropy check still runs, so this is a
narrowing rather than a hole in the floor — but `credential-literal` is the
pattern that catches the secrets with no recognisable shape, which is most of
them. One character class, one test, Phase 0. Java text blocks are the same
question and the same fix.

### 9.3 Enrolling `.js` in `ADAPTED_EXTENSIONS` has a blast radius `.php` did not

`hooks.py` denies raw `Edit`/`Write` to any existing file whose extension is
adapted, inside any project registering this server. `.php` and `.py` files in
such a project are, near enough, all first-party source. `.js` is not: a
JavaScript project contains vendored bundles, minified artefacts, build
output, generated files, and configuration that happens to be JavaScript
(`eslint.config.js`, `webpack.config.js`). Denying an edit to a 2 MB minified
bundle points the orchestrator at `fix_symbol` on a file where extraction
produces one enormous symbol, the size gate refuses it, and the only way
forward is the one-shot override — per edit.

The hook's honesty comes from being *narrow*, and adding the most common
source extension in the world without narrowing it further trades that away.
So: an exclusion predicate, matched on path and size rather than content
(`node_modules/`, `dist/`, `build/`, `.min.js`, `vendor/`, and a byte-size
ceiling), tested per case, landing in the same commit as the extension. Not a
follow-up.

### 9.4 `worker.py` is not untouched

`strip_fences` accepts exactly `("", "php", "python", "py")` as opening fence
tags, and deliberately removes nothing when the tag is unrecognised, because
half-removing a fence is worse. A worker returning a ```` ```js ```` block —
overwhelmingly the most likely fence tag for JavaScript — therefore keeps its
fence, fails gate 1, and burns a retry. It is a one-line list, it is invisible
until a real worker call is made, and the exploration document's "worker
prompt: low-medium" does not cover it because it is not the prompt.

The prompt itself needs a genuine per-language rule too, and one that is not
obvious: JavaScript's is *do not add or remove semicolons, and do not change
quote style* (a cheap model normalises to its training distribution, and the
result is a diff full of unrequested churn that no gate objects to). Java's is
*do not add imports* — the worker sees one method, cannot see the import
block, and a helpfully-added `import` inside a method body is a syntax error
while a silently-required missing one is a compile error nothing catches.

### 9.5 Automatic semicolon insertion at insertion boundaries

`insert_symbol` splices a block after an anchor. In JavaScript, if the anchor
ends without a semicolon — `const render = () => {…}` — and the inserted block
begins with `(` or `[` or a template literal backtick, ASI does not fire and
the two statements merge: the previous declaration becomes a call whose
argument is the inserted function. The file parses. The symbol set changes,
which is what saves it: the new function is no longer a top-level declaration,
so `check_symbol_set` sees "expected 1 new symbol, got 0" and refuses.

So the existing gate covers this — by accident, and only because it counts
roots rather than names. That is worth a test precisely because it is
accidental: the test documents the coupling, and it fails if anyone later
"simplifies" the root counting.

### 9.6 The calibration harness is PHP-hardcoded

The exploration document says calibration methodology stays the same and cites
`registre.py`. `registre.py` is the log reader and is already language-blind.
`calibra.py` is the harness that would actually run, and it calls
`php_symbols()` and `php_lint()` directly, reads `EXTRACT_PHP` by path,
defaults `TARGET_GLOB` to `**/*.php`, reports a result key called `php_ok`,
and extracts signatures with a PHP regex. Calibrating a new language means
generalising it through `adapter_for` first. It is a half-day, it blocks the
only phase that can refute anything, and it is not in anyone's estimate.

### 9.7 Two languages double the extractor surface, and extractors are where the corruption lives

Of the bugs recorded in `docs/architecture.md`, the two that reached or nearly
reached disk were both in the PHP extractor's walk, not in the parser and not
in the gates. This plan adds two more hand-written walks over two more ASTs,
in two languages, one of which cannot be run on the development machine. §3.4's
self-check and §7's calibration are the response, and they are the response
that worked before — but the honest framing is that adapter count is the
project's main defect surface, and this plan proposes to double it.

### 9.8 Nobody is measuring worker competence per language

The 9/9 and 3/3 numbers that justified this whole architecture were measured
against DeepSeek on PHP. JavaScript is plausibly the strongest language in any
code model's training distribution and Java is close behind, so the risk is
probably low — but "probably" is what §7 exists to replace, and until Phase
JS-3 runs, every claim about worker reliability in a new language is an
extrapolation from a different language, with a sample of nine.

### 9.9 The Java corpus does not exist

§7.2. Every other adapter in this project was calibrated against the codebase
it was built to serve. Java would be calibrated against a stranger's code and
deployed against nothing. That is not a reason to refuse to build it, but it
is a reason to keep it behind JavaScript, to say so in the CHANGELOG, and to
resist the temptation to describe it as production-ready on the strength of a
green test suite.

---

## 10. Out of scope, deliberately

**TypeScript.** A different parser, a different decision, and not reachable by
stretching this one: Acorn does not parse it, `node --check` rejects it, and
the honest options are the TypeScript compiler API or type-stripping, both of
which are their own project. `.ts` and `.tsx` are not added to
`ADAPTED_EXTENSIONS`, which matters more than it sounds — enrolling them
without an adapter would block raw edits to files no tool here can touch.

**JSX.** Acorn parses it only via `acorn-jsx`, a second vendored file and a
second decision. Same answer, revisitable on evidence from the corpus.

**Kotlin, Scala, Groovy** and anything else on the JVM. `Extract.java` is a
javac front-end, not a JVM front-end.

**A persistent Node or JVM process.** §3.7 — measured first, decided later,
with the threshold written down in advance so the decision is not made by
whoever is annoyed by the latency that day.

**Gate 1.5, the compile gate for Java.** §4.6. It needs build-system
discovery, which is a project rather than a gate.

---

## 11. What this document decided that the exploration did not

| Question | Answer |
|---|---|
| Is "official tooling only" a hard rule? | No — but "the runtime validates" is. Officiality is decisive for gate 1 and a fidelity proxy for extraction, where the real safety comes from a self-check and calibration (§1.1) |
| Acorn? | Accepted, vendored and hash-pinned, not depended upon (§1.3) |
| Which language first? | **JavaScript** — overturning the exploration document's §4, on toolchain availability, the existence of a target, and where the hard problem is (§2) |
| Does the protocol change? | Yes, once: Java overloads force parameter types into `Symbol.fqn` (§4.3) |
| Do the gates change? | Yes: gate 3 is PHP-shaped and silently no-ops elsewhere (§9.1), and a new extraction gate is proposed for all four languages (§3.4) |
| Is `node --check` cheap? | No: 345 ms, 4.5× `php -l` and four orders of magnitude above `ast.parse` (§3.7) |
| Is `com.sun.*` a principle cost? | No: `com.sun.source.*` is an exported, documented API. The cost is zero, not small (§1.3) |
