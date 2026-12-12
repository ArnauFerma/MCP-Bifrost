"""
Java adapter.

Extraction goes through `Extract.java`, which uses `javax.tools` +
`com.sun.source.*` — the JDK's own Compiler Tree API, not a third-party
grammar. Unlike JavaScript, this needed no compromise: the Compiler Tree
API is an exported, documented package, reachable with no `--add-exports`
on JDK 25 (Phase JV-1, probe 4) — the exploration document's "principle
cost: small" for Java should have read zero from the start.

Two things differ from the other three languages and both were measured,
not assumed, before this was written (see brainstorm/jv1-probes.md):

1. **`.parse()` never resolves anything.** A single `.java` file lifted out
   of a real project almost never has a classpath that resolves its own
   imports. Probe 5 confirmed `.parse()` produces zero diagnostics and a
   fully walkable tree even when every type it uses is unresolvable — the
   same syntax-only boundary `php -l`, `ast.parse()` and `node --check`
   all draw, arrived at for a different reason (a missing classpath here,
   nothing to resolve at all in the other three).

2. **A third offset ruler, and it is JavaScript's.** `SourcePositions`
   reports positions in a `CharSequence`, and Java's `char` *is* a UTF-16
   code unit — the identical unit JavaScript's Acorn reports in. The
   byte-offset conversion in `Extract.java` is the same algorithm
   `extract.js` uses, not a new one.

**Two Java-specific problems, solved once each:**

- **Overloads.** `Foo.bar(int)` and `Foo.bar(String)` are different methods
  sharing one name — impossible in PHP or Python, ordinary in Java (and,
  RF-8 found, in JavaScript's static/instance case too). `Extract.java`
  appends the declared parameter types to the fqn only when a name is
  genuinely overloaded within its class; a unique name keeps the plain
  `Class.method` form.
- **The compile-once cache.** Single-file source launch (`java Extract.java
  <file>`) recompiles on every invocation; measured at 2.13s against 0.97s
  precompiled (Phase JV-1, probe 3) — source launch is never used here.
  `Extract.class` is compiled once per JDK version into a user cache
  directory and reused.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

from . import ExtractionError, Symbol, find_in

EXTRACT_SOURCE = Path(__file__).parent / "Extract.java"


class JavaBinaryMissing(ExtractionError):
    """`java`/`javac` are not on PATH. Not a parse failure — nothing was parsed."""


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """
    Every shell-out to `java`/`javac` goes through here — the same
    reasoning as `php.py`'s and `javascript.py`'s own `_run`: a bare
    `FileNotFoundError` surfaced by the engine reads like a bug in the code
    rather than a missing binary. It is a missing binary, and this is the
    one place that can say so before the errno reaches anybody.
    """
    try:
        return subprocess.run(cmd, **kwargs)
    except FileNotFoundError as e:
        raise JavaBinaryMissing(
            f"`{cmd[0]}` is not on PATH: Java support needs a JDK, not just "
            f"a JRE (Debian/Ubuntu: `apt install default-jdk`; macOS: "
            f"`brew install openjdk`). PHP, Python and JavaScript files need "
            f"nothing beyond their own official tooling."
        ) from e


def _cache_dir(java_binary: str) -> Path:
    """
    Where the compiled extractor lives, keyed by JDK version so a JDK
    upgrade cannot hand a newer runtime a `.class` file compiled by an
    older one — bytecode is tied to the JDK that produced it, and a stale
    class file is a worse failure than a slow one (the exploration
    document's own words, about not shipping prebuilt classes in the
    wheel; the same reasoning applies to a cache surviving a JDK upgrade).
    """
    proc = _run([java_binary, "-version"], capture_output=True, text=True)
    version_text = (proc.stderr or proc.stdout or "unknown").strip()
    key = hashlib.sha256(version_text.encode("utf-8")).hexdigest()[:16]
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "mcp-bifrost" / f"extract-{key}"


class JavaAdapter:
    name = "java"
    extensions = (".java",)

    # The Oracle/Sun convention. Only consulted when a container has no
    # member to copy indentation from — see LanguageAdapter.indent_unit's
    # own docstring.
    indent_unit = "    "

    def __init__(self, java_binary: str = "java", javac_binary: str = "javac") -> None:
        self.java = java_binary
        self.javac = javac_binary
        self._compiled_dir: Path | None = None

    # ------------------------------------------------------------ compile-once

    def _extractor_dir(self) -> Path:
        """
        Ensures `Extract.class` exists in the cache directory for this JDK,
        compiling it once if not, and returns the directory to put on
        `-cp`. Falls back to compiling into a temp directory (still
        precompiled, just not cached across processes) if the cache
        directory cannot be created or written — a permissions problem
        here should degrade to "slower" rather than "broken".
        """
        if self._compiled_dir is not None:
            return self._compiled_dir

        cache_dir = _cache_dir(self.java)
        class_file = cache_dir / "Extract.class"
        if class_file.exists():
            self._compiled_dir = cache_dir
            return cache_dir

        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            target_dir = cache_dir
        except OSError:
            target_dir = Path(tempfile.mkdtemp(prefix="bifrost-extract-"))

        proc = _run(
            [self.javac, "-d", str(target_dir), str(EXTRACT_SOURCE)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise ExtractionError(
                f"failed to compile {EXTRACT_SOURCE}: {proc.stderr.strip()}"
            )
        self._compiled_dir = target_dir
        return target_dir

    # ------------------------------------------------------------ extraction

    def symbols(self, path: Path) -> list[Symbol]:
        extractor_dir = self._extractor_dir()
        proc = _run(
            [self.java, "-cp", str(extractor_dir), "Extract", "symbols", str(path)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            # Exit 4 is Extract.java's own self-check refusing to trust the
            # offsets it computed; exit 3 is a genuine syntax error. Either
            # way the message on stderr already says which.
            raise ExtractionError(
                f"{path}: Extract exited {proc.returncode}: {proc.stderr.strip()}"
            )
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            raise ExtractionError(f"{path}: unparsable symbol map: {e}") from e

        return [
            Symbol(
                name=s["name"],
                fqn=s["fqn"],
                cls=s["class"],
                start_byte=s["start_byte"],
                end_byte=s["end_byte"],
                start_line=s["start_line"],
                end_line=s["end_line"],
                n_lines=s["n_lines"],
                indent="",
                abstract=s["abstract"],
                doc_start_byte=s["doc_start_byte"],
                kind=s.get("kind", "function"),
            )
            for s in data["symbols"]
        ]

    def find(self, path: Path, name: str) -> Symbol:
        """
        Resolve one symbol by fqn or bare name. Ambiguity is an error,
        never a guess — the same posture as every other adapter. For an
        overloaded method, `find_in` naturally reports every overload's
        fully-parameterised fqn as an alternative when the bare name is
        given, since disambiguation already happened in `Extract.java`
        before this ever sees the list.
        """
        return find_in(self.symbols(path), name, path)

    # ------------------------------------------------------------ validation

    def validate(self, source: bytes) -> tuple[bool, str]:
        """
        `JavacTask.parse()` over the reconstructed file — syntax only, like
        every other language's gate 1. Confirmed empirically (Phase JV-1):
        `.parse()` does not enforce "a public type's name must match its
        file's name", which is a later compilation-phase check, not a
        parse-phase one — so the temp file's name can be arbitrary, unlike
        a real `javac` compile.

        What this does not check is worth naming because the gap is wider
        here than in the other three languages: Java is statically typed
        and separately compiled, so a missing import, a wrong type, or a
        method that does not exist on the receiver are all syntactically
        valid and all fatal at actual compile time. Gate 1 covers less for
        Java than it does elsewhere, honestly stated rather than implied.
        """
        fd, tmp = tempfile.mkstemp(suffix=".java")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(source)
            extractor_dir = self._extractor_dir()
            # Reuses the same extractor binary as extraction: `symbols` on
            # a file that fails to parse exits 3 with the diagnostic on
            # stderr, which is exactly gate 1's contract — ok/message.
            proc = _run(
                [self.java, "-cp", str(extractor_dir), "Extract", "symbols", tmp],
                capture_output=True, text=True,
            )
            if proc.returncode == 0:
                return True, ""
            if proc.returncode != 3:
                # Exit 4 (self-check) or a crash: not a syntax verdict, and
                # saying so is more honest than reporting a false negative.
                return False, f"validation could not complete: {proc.stderr.strip()}"
            msg = proc.stderr.strip().replace(tmp, "<file>")
            return False, msg
        finally:
            os.unlink(tmp)

    def blank_lines(self, indent: str) -> int:
        """One, at every level — the common convention across the major
        Java style guides (Google, Oracle/Sun), same as PSR-12 for PHP."""
        return 1

    def count_symbols(self, block: bytes) -> int:
        """
        How many symbols a standalone block declares AT ITS OWN LEVEL.

        Delegates to `Extract.java count`, which mirrors PHP's two-stage
        attempt: a bare top-level type declaration first, then a probe
        class wrapping a bare member — a method or constructor is not a
        valid compilation unit on its own, the same reason PHP wraps a
        bare method in `__BifrostProbe`.
        """
        extractor_dir = self._extractor_dir()
        proc = _run(
            [self.java, "-cp", str(extractor_dir), "Extract", "count"],
            input=block.decode("utf-8"), capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise ExtractionError(
                f"block is not parsable on its own: {proc.stderr.strip()}"
            )
        try:
            return json.loads(proc.stdout)["count"]
        except (json.JSONDecodeError, KeyError) as e:
            raise ExtractionError(f"unparsable count response: {e}") from e
