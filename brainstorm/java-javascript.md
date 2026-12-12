# Adding Java and JavaScript — what it would take

**Status: exploration, nothing implemented.** Written on the `Hoenir`
branch, 2026-08-29, against v0.1.10.

`docs/architecture.md` §14 asked this question once already, for Python,
before Python existed: "little, if prepared for now; a lot, if improvised
later." Python and PHP both answered it the same way — one official parser,
no third-party grammar, bytes throughout. Java and JavaScript are the first
two languages where that answer does not come for free, for two different
reasons, and this document is about naming the reasons before either gets
built rather than discovering them mid-implementation the way §4's byte rule
was discovered (calibration, Finding 1, 6 of 9 cases).

Nothing below changes `gates.py`, `patcher.py`, `log.py`, `heimdall.py`, or
`patch_group` — every one of them operates on bytes and symbol lists, not on
what produced them, exactly as §14 found for Python. The whole cost sits in
`LanguageAdapter` and two small pieces of `hooks.py`
(`ADAPTED_EXTENSIONS`, `engine.ADAPTERS`).

---

## 1. Java

### 1.1 Extraction

There is no `javac -l`-shaped one-liner, but there is an official parser:
the compiler's own front end, reachable through `javax.tools` /
`com.sun.source.tree.*`. It is not `tree-sitter-java` — it is the same
lexer and parser `javac` runs — but it lives in the `com.sun.*` namespace,
meaning the JDK does not guarantee its shape across releases the way it
guarantees `javac`'s command-line behaviour. That is a real departure from
"official tooling, no third-party grammar" (§12), smaller than it looks
(this API has been stable since Java 8) but worth naming rather than
smuggling in.

The shape mirrors `extract.php` closely enough to reuse the same design:

- a small Java source file (`Extract.java`) that calls `JavacTask.parse()`
  and walks the resulting `CompilationUnitTree`, emitting the same JSON
  shape `Symbol` already expects;
- run with `java Extract.java <file>` — JDK 11's single-file source-launch
  mode, so no separate compile step, matching `php extract.php` for
  operational simplicity;
- classes, interfaces, enums, records, and annotation types are containers,
  same as PHP's class/interface/trait/enum; methods and constructors are
  `kind="function"`.

**Only `.parse()`, never `.analyze()`.** Full compilation needs a classpath
and resolves every import; a single file lifted out of a real project
almost never compiles on its own. Gate 1 for every other language is
syntax-only ("a call to a method that does not exist parses cleanly" — §12,
§5 gate 1), and the parse phase alone gives exactly that: a syntax tree,
with no attempt to resolve `Foo` in `import com.example.Foo`. This is
actually a closer fit to this project's stated gate boundary than `php -l`
or `ast.parse()`, both of which already stop at syntax for the same reason.

### 1.2 Offsets

`SourcePositions.getStartPosition()` reports positions in a `CharSequence`
— characters, not bytes. This is Python's problem (§8, `ast`'s
`col_offset`) in the same shape: convert against the file's bytes, never
against a decoded string, or every symbol after the first multi-byte
character (a `//` comment with an accent, a string literal with one) shifts
silently. The Python adapter's `_line_starts` approach — byte offset of
each line start, looked up once — transfers directly.

### 1.3 Indentation

Brace-delimited, like PHP — not semantic, so none of §8's `normalise()`
round-trip machinery is needed. The complication is different: PHP has one
dominant style (PSR-12) to hardcode as `indent_unit`; Java does not. Google
Java Style (2 spaces) and the older Sun/Oracle convention (4 spaces) are
both common in the wild, and a file's own style should win over a
project-wide constant. `blank_lines` and `indent_unit` may need to be
*read from the file's existing symbols* rather than hardcoded, the way
`insert_symbol` already prefers copying a sibling's indentation over
consulting `indent_unit` at all (`LanguageAdapter.indent_unit`'s own
docstring: "only consulted when a container has no member to copy from").
Java may be the first language where that fallback path gets exercised
often enough to matter.

### 1.4 Dependency

`java`/`javac` on `PATH` — the same shape as the PHP adapter's dependency
on `php`, including the same failure story (`PhpBinaryMissing` has a direct
Java analogue: a clear error naming the missing binary and the install
command, not a bare `FileNotFoundError` surfacing as a resolve failure).

---

## 2. JavaScript

### 2.1 Extraction — the harder problem, honestly

There is no official parser exposed for scripting. `node --check` gives a
genuine official syntax check (line/column of the failure) — the direct
analogue of `php -l` — but there is nothing equivalent to `ast.parse()` or
`token_get_all()` that hands back a symbol map with positions.

Getting one means taking a dependency this project has so far refused on
principle (§12's table rejected `tree-sitter-php` specifically for not
being official). The realistic candidate is **Acorn**: small, dependency-free
itself, ECMAScript-spec-compliant, and the parser underneath ESLint and
Webpack — closer to a de facto standard than any alternative, but a
third-party grammar all the same. This should be a decision made
explicitly by the author, not a default this document picks on its own —
it is the one place JavaScript support costs something PHP and Python did
not.

If that dependency is accepted, `count_symbols`, `symbols()`, and `find()`
follow the same shape as the other two adapters: walk the AST, collect
`FunctionDeclaration` / `ClassDeclaration` / method definitions inside a
class body, record byte offsets.

### 2.2 Offsets — a third unit, not a second

PHP: bytes. Python: bytes vs. characters (§4, §8). JavaScript adds a third
wrinkle on top of the second: Acorn's `node.start`/`node.end` are indices
into a JS string, and **JS strings are UTF-16 code units**, not Unicode
codepoints and not bytes. A single astral character — an emoji in a
comment or string literal, not a hypothetical — occupies one array
position in Python's `str` but two in a JS string, and one to four bytes
in the UTF-8 file on disk. Three different rulers, and §4's rule ("adapters
speak bytes, never str") has to be re-derived against UTF-16 specifically
rather than assumed to transfer from the Python case. This is exactly the
kind of thing calibration caught for PHP interpolation braces before
production, and is the first thing any JavaScript calibration run should
target deliberately rather than hope surfaces on its own.

### 2.3 Validation

`node --check <file>` — genuinely official, genuinely cheap, no dependency
beyond Node itself. This part of the JavaScript story is strictly better
than PHP's: no temp file needed if stdin is used, though a temp file keeps
the same shape as the other two adapters' `validate()` and is not worth
deviating for.

### 2.4 Indentation

Not semantic, but with even less of a single convention than Java: 2-space,
4-space and tab-indented codebases are all common, and unlike Python/PEP 8
or PHP/PSR-12 there is no single style document to hardcode as
`indent_unit`. The "copy a sibling's indentation" fallback path
(`insert_symbol`) is not optional here the way it is optional (backed by a
constant) for the other three languages — it is the primary mechanism, and
`indent_unit` becomes a last resort with no strong claim to being right for
any given file.

### 2.5 Explicitly out of scope

TypeScript is a different parser and a different decision (it needs type
stripping or a TS-aware grammar even to get an AST at all), already noted
out of scope for Java in §13's roadmap and worth stating just as plainly
here: this document is about `.js` files only. JSX is the same call.
CommonJS vs. ESM affects what counts as a "top-level" export, not
extraction, and does not block anything above.

---

## 3. Cost, side by side with §14's table

| Piece | Java | JavaScript |
|---|---|---|
| Symbol extraction | low-medium — official parser API, but `com.sun.*` namespace, not a stable public contract | medium — no official parser exists; needs a named third-party dependency (Acorn) |
| Syntax validation | low — `JavacTask.parse()` | very low — `node --check` is official and cheap |
| Offsets | low — bytes vs. chars, same shape as Python | medium — bytes vs. UTF-16 code units, a new failure mode, not a repeat of Python's |
| Indentation | low — brace-delimited like PHP, but no single style convention to hardcode | low — same, and with even less of a convention |
| Perimeter/structural gates, log, rollback, `patch_group` | zero | zero |
| Worker prompt | low-medium — one variant, same as every other language | low-medium |
| Secrets gate | zero | zero |
| Principle cost | small — `com.sun.*` is JDK-internal, not third-party | real — first accepted third-party grammar in the project |

---

## 4. Sequencing

**Java first, if only one gets built.** Its worst problem (`com.sun.*`
stability) is a documented, bounded risk against a moving target that
moves slowly; JavaScript's worst problem (no official parser at all) is
a decision about the project's own stated principle, not an engineering
problem extraction work can solve. Doing Java first also produces a second
data point on the bytes-vs-characters offset problem before JavaScript's
harder, third variant of it has to be debugged from scratch.

**Before either:** decide, explicitly, whether "official tooling only" is
a hard rule or a strong preference. PHP and Python both happened to have an
official answer; that was fortunate, not guaranteed, and JavaScript is
where the project finds out which one it actually is.

---

## 5. What stays exactly the same

- `LanguageAdapter`'s shape (§12: "what varies is the implementation, not
  the shape") — no protocol change for either language.
- Gates 0 through 3, the log schema, git-object rollback, `patch_group` —
  all byte- and symbol-list-based, blind to which adapter produced them.
- The registration cost: two dict entries (`engine.ADAPTERS`) and two
  extensions added to `hooks.py`'s `ADAPTED_EXTENSIONS` — and
  `tests/test_hooks.py`'s existing assertion that the two stay in sync
  needs no change to keep doing its job.
- Calibration methodology: run `calibratge/registre.py`-style measurement
  against a real codebase in the target language before trusting either
  adapter in production, the same discipline that caught PHP's
  interpolation-brace bug and Python's indentation-padding bug before they
  reached a real file. Whatever a JavaScript calibration run finds first
  should be assumed to rhyme with those two, not be assumed absent.

Per this project's one rule: **every test written for either adapter must
be able to fail** — an assertion that holds by construction checks nothing,
which is the whole reason RF-1 exists.
