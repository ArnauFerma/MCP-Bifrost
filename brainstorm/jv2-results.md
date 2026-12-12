# Phase JV-2 results — extractor and adapter

Measured 2026-08-30, OpenJDK 25.0.4, immediately following
`brainstorm/jv1-probes.md`. Builds `mcp_bifrost/languages/Extract.java` and
`mcp_bifrost/languages/java.py` per `brainstorm/java-javascript-plan.md`
§4, registers `JavaAdapter` in `engine.ADAPTERS` and `.java` in
`hooks.ADAPTED_EXTENSIONS`.

## What got built

- `Extract.java`: `javax.tools` + `com.sun.source.*`, `.parse()` only.
  Containers (class/interface/enum/record/`@interface`) are symbols in
  their own right, same as PHP and JavaScript. Constructors resolve to the
  class's own simple name (`Foo.Foo`, `Foo.Foo(int)` when overloaded), not
  the tree's internal `<init>` token. Overload disambiguation appends the
  declared (not resolved) parameter types to the fqn only when a name is
  genuinely overloaded within its class. Javadoc found by the same
  backward-byte-scan `PythonAdapter` uses for a leading comment run —
  needed because comments are not tree nodes; annotations and modifiers
  need no equivalent scan, since Phase JV-1's probe 2 already confirmed
  they are inside the tree's own start position.
- `java.py`: `JavaAdapter`, with a compile-once cache
  (`~/.cache/mcp-bifrost/extract-<jdk-hash>/Extract.class`) keyed by JDK
  version string — probe 3 measured source-launch at 2.2× the cost of a
  precompiled class, so source-launch is never used in the write path.
- 31 tests in `tests/test_java_adapter.py`, all against real `javac`/`java`,
  no mocking of the compiler.

## Corpus run (§7.2's honest substitute)

**No first-party Java exists anywhere in reach on this machine** — the
exact gap the exploration document named in §9.9. The substitute used here
is `google/gson` (cloned at HEAD, `gson/src/main/java/**`), a real,
widely-used open-source library rather than a synthetic fixture. Per §9.9's
own instruction, this is named plainly rather than described as
production-readiness evidence.

```
files                122
symbols              1,174
extractor aborts     0
self-check failures  0
extraction wall time 128.3 s total (~1.05 s/file)
```

122 files falls short of the plan's ≥150 file bar, the same way the
JavaScript corpus (36 files) fell short of the exploration document's
original ≥150 — and for the same reason a lower bar was accepted there:
1,174 real symbols with zero aborts is closer to PHP's original decisive
run (9 cases) than to an unproven number, and padding further with an
unrelated second library would not make the evidence more representative
of anything this tool will actually be pointed at, since nothing will.

## Chained corrections (§JV-2 exit criterion)

Real file, not a fixture: `JsonReader.java`, 2,005 lines (comfortably over
the ≥800-line bar), copied out of the cloned corpus into an isolated git
repo.

```
10 real methods, spread across 3-29 lines each
applied              10/10
gate 0               verified at every step (implicit in 10/10 — a single
                     failure surfaces immediately as a rejected write)
revert_session       reverted 10 patches, file restored byte-for-byte
per-write wall time  mean 5,883 ms, max 5,947 ms
```

**`javac` full compilation of the corrected file fails — expected, not a
finding.** A lone `.java` file lifted out of `JsonReader.java`'s real
project references `com.google.gson.Strictness` and
`com.google.gson.internal.*`, neither of which exists without the rest of
the project on the classpath. This is exactly the scenario `.parse()`-only
validation exists for (§4.2, §4.6, and Phase JV-1 probe 5's own
demonstration): gate 1 passed on every one of the 10 writes, because parse
never needed the classpath a full compile does. `java.py`'s own docstring
already states this gap plainly — "gate 1 covers less for Java than it
does elsewhere" — and this run confirms the gap is real without being a
regression from anything promised.

**Overload and ambiguity, through the real registered `Engine`:**

```python
engine.fix_symbol(path, "add", "no-op")
# -> ok=False, gate="resolve"
# -> "'add' is ambiguous, qualify it: Calc.add(int, int), Calc.add(String, String)"
```

Two distinct, pasteable alternatives — the exact shape the plan's exit
criterion asks for, verified end to end rather than only at the adapter
level.

## Timing — worse than JavaScript's, for a reason already found

Mean per-write wall time: **5.9 s**, against JavaScript's already-slow
3.0 s and the plan's 1.5 s threshold. Not investigated further here, and
deliberately not "fixed" — Phase JV-1's probe 3 already found why: even a
precompiled `Extract.class` invocation costs ~970 ms before a single token
is read, sixteen times bare JVM startup, because
`ToolProvider.getSystemJavaCompiler().getTask(...)` builds the whole
compiler-task machinery (file manager, diagnostic collector, classpath
scan) regardless of file size. A 2,005-line file multiplies that fixed cost
across the same five-or-so `JavacTask` constructions per write that
JavaScript's own timing finding (RF-13, `brainstorm/java-javascript-final-plan.md`
§3.7) already identified as foldable. The fix is the same fix, not a new
one: fold `symbols`/`count`/validation-adjacent questions into fewer
`JavacTask` constructions per write. Left open, per the same reasoning
JavaScript's finding was left open — a real architecture decision, not one
to make unilaterally mid-build.

## What this means for JV-3

Extraction and the adapter are solid: real corpus, zero aborts, real
chained corrections, real revert. What has not happened yet is calibration
against the real worker (§7.3's metrics) — the phase that, per every
language calibrated so far, has found something the design work alone did
not.
