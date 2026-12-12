# Phase JV-1 — the probes, answered

Measured 2026-08-30 on OpenJDK 25.0.4 (`openjdk version "25.0.4" 2026-07-21`),
the first time a JDK existed on this development machine. Per
`brainstorm/java-javascript-final-plan.md`, these five questions were
blocked until now and a "no" on probes 1 or 5 would have re-planned JV-2
before it started. All five came back favourably — nothing here changes the
design in `brainstorm/java-javascript-plan.md` §4, though probe 3 sharpens
one of its recommendations into a measured requirement rather than a
guess.

## Probe 4 — does `com.sun.source.*` resolve with no `--add-exports`?

**Yes.** `javac Probe4.java` compiled and ran clean with zero special flags.
`ToolProvider.getSystemJavaCompiler()` → `getTask(...)` → `JavacTask.parse()`
returned a `CompilationUnitTree`
(`com.sun.tools.javac.tree.JCTree$JCCompilationUnit`) with no
`--add-exports`, no module warnings, nothing. Confirms
`brainstorm/java-javascript-final-plan.md` §1.3's claim directly: the
Compiler Tree API is an exported, documented package on this JDK, not an
internal one requiring a workaround — the "principle cost: small" the
exploration document assigned it should indeed read zero.

## Probe 1 — does `getEndPosition()` return real positions by default?

**Yes**, no `-Xjcov` or any other option needed. Against a trivial
`Sample.java` (`public int add(int a, int b) { return a + b; }`),
`Trees.getSourcePositions().getEndPosition(cu, methodTree)` returned `84`,
not `-1` (`NOPOS`). Verified by slicing the actual file at
`[start=26:end=84]`: byte-for-byte the exact method text,
`public int add(int a, int b) {\n        return a + b;\n    }`.

This was named the single highest-value probe in the plan, because a "no"
here would have meant symbol boundaries needing a second mechanism
entirely. It is a clean yes.

## Probe 2 — does the start position include modifiers and annotations?

**Yes.** Against a method with two annotations and three modifiers
(`@Deprecated`, `@SuppressWarnings("unchecked")`, `public static final`),
the reported start position (`27`) points at the `@` of `@Deprecated` — the
very first character of the preamble — not at `public` and not at the
return type `int`. Verified by slicing: the reported range is exactly
`@Deprecated\n    @SuppressWarnings("unchecked")\n    public static final int add(...) {...}`.

This means Java needs none of PHP's `leadingContext()` back-walk (module
tokens, then a docblock or an attribute list, counting brackets) and none
of Python's forward-scan for a leading comment run. The parser hands over
the whole preamble as part of the node for free — closer to Python's
decorator handling than to PHP's, and simpler than either.

## Probe 5 — does `parse()` tolerate unresolved imports cleanly?

**Yes**, once the test fixture's own bug was fixed. First attempt used the
reserved word `package` as a path segment inside an import
(`com.totally.fake.package.X`) — a genuine syntax error, and `parse()`
correctly reported it (`<identifier> expected`), which is not what this
probe was asking. Corrected to a syntactically valid but non-existent path
(`com.totally.fake.pkg.X`): **zero diagnostics**, and the tree was fully
walkable — a method using an unresolvable parameter and return type
(`ThisClassDoesNotExist`) was found and reported normally.

Confirms `.parse()` never attempts symbol resolution, matching every other
language's gate-1 boundary exactly: syntax only, the same boundary
`php -l`, `ast.parse()`, and `node --check` all draw. A single `.java` file
lifted out of a real project — imports pointing at classes this process
never compiles — is exactly the shape gate 1 needs to accept.

## Probe 3 — source-launch vs. precompiled cost

Measured on the same trivial probe program, 5 runs each, this machine:

| Mode | Mean |
|---|---|
| `java Extract.java <file>` (source-launch, recompiles every call) | **2.13 s** |
| `java Extract <file>` (precompiled `.class`, cache hit) | **0.97 s** |
| bare `java -version` (JVM startup alone, for reference) | **0.06 s** |

Source-launch mode is **~2.2× slower** than precompiled — confirms the
plan's §4.7 recommendation outright: compile once into a cache directory
keyed by JDK version, never use single-file source-launch in the write
path.

**A finding the plan did not have a number for:** even precompiled,
per-invocation cost (0.97 s) is **sixteen times bare JVM startup** (0.06 s),
not close to it. JVM startup itself is cheap on this machine — much cheaper
than this session's measured Node startup (~350 ms, RF-13) — but
`ToolProvider.getSystemJavaCompiler().getTask(...)` sets up the full
compiler-task machinery (file manager, diagnostic listener, classpath
scanning) before a single token is read, and that setup is the real cost,
not JVM boot. This is the Java-side equivalent of §3.7's "Node startup
dominates" finding, arrived at by the same discipline: measured, not
assumed. It means JV-2's own version of §3.7 ("fold the questions
together") is not optional polish — the compiler-task setup cost, paid once
per invocation regardless of file size, is large enough that resolving
`symbols`, `count`, and validation-adjacent checks in as few `JavacTask`
constructions as possible should be a JV-2 design constraint from the
start, not a retrofit.

## What this changes in the plan

Nothing in `brainstorm/java-javascript-plan.md` §4's design needs to be
re-planned — that was the condition for probes 1 and 5, and both came back
clean. Two things sharpen from "recommendation" to "measured requirement":

1. The compile-once cache (§4.7) is not a nice-to-have; source-launch is
   measured at more than double the cost.
2. JV-2's `Extract.java` should answer as many of `symbols()`/`count()`
   in one `JavacTask` construction as the call pattern allows, for the same
   reason `extract.js` folds `symbols` and the self-check into one `node`
   invocation (§3.7) — the fixed per-call setup cost here is even larger
   relative to bare interpreter startup than Node's was.
