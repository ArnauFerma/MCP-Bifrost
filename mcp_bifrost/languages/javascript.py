"""
JavaScript adapter.

Extraction goes through `extract.js`, which uses Acorn — vendored, not
`npm`-installed (see `vendor/PROVENANCE.md`), because there is no official
AST-producing tool for JavaScript the way `token_get_all()` and `ast` are
official for PHP and Python. Validation needs no such compromise: `node
--check` against a real file on disk is Node's own answer to "is this
syntactically valid", genuinely official and genuinely free of the
compromise extraction has to make.

See brainstorm/java-javascript-final-plan.md §1 for the full reasoning
behind that split, and §3 for the design this module implements.

Two things differ from PHP and Python and both are traps:

1. **A third offset unit.** PHP is bytes, Python's `ast` is characters.
   Acorn's positions are UTF-16 code units — a JS string's own indexing —
   which is neither. `extract.js` does the conversion and this module never
   sees a UTF-16 index; see that file's own header for the algorithm.

2. **Module or script is a real fork, not a formality.** A file containing
   `import`/`export` parses only as "module"; a plain CommonJS file usually
   parses as either. Passing the wrong one to Acorn is a parse failure, not
   a warning. `_preferred_source_type` picks a first guess from the
   extension and the nearest `package.json`; `extract.js` itself retries
   the other type if the first guess fails, so a wrong guess costs a
   second parse, not a rejection.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

from . import ExtractionError, Symbol, find_in

EXTRACTOR = Path(__file__).parent / "extract.js"


class NodeBinaryMissing(ExtractionError):
    """`node` is not on PATH. Not a parse failure — nothing was parsed."""


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """
    Every shell-out to `node` goes through here — the same reasoning as
    `php.py`'s `_run`: a bare `FileNotFoundError` surfaced by the engine
    reads like a bug in the code rather than a missing binary. It is a
    missing binary, and this is the one place that can say so before the
    errno reaches anybody.
    """
    try:
        return subprocess.run(cmd, **kwargs)
    except FileNotFoundError as e:
        raise NodeBinaryMissing(
            f"`{cmd[0]}` is not on PATH: JavaScript support needs a Node.js "
            f"runtime (Debian/Ubuntu: `apt install nodejs`; macOS: "
            f"`brew install node`). PHP and Python files need nothing "
            f"beyond their own official tooling."
        ) from e


def _preferred_source_type(path: Path) -> str:
    """
    A first guess at module vs. script, per §3.5 of the final plan.

    `.mjs` and `.cjs` are unambiguous by convention. A bare `.js` file's
    type is decided by the nearest `package.json`'s `"type"` field, walking
    upward — the same rule Node itself uses to decide how to run a `.js`
    file. This is only ever a first guess: `extract.js` retries the other
    type on a parse failure, so being wrong here costs a second parse, not
    a wrong answer.
    """
    suffix = path.suffix.lower()
    if suffix == ".mjs":
        return "module"
    if suffix == ".cjs":
        return "script"
    for directory in (path.parent, *path.parent.parents):
        candidate = directory / "package.json"
        try:
            with candidate.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("type") == "module":
                return "module"
            if isinstance(data, dict):
                return "script"  # a package.json exists and says nothing -> CommonJS, Node's own default
        except (OSError, json.JSONDecodeError, AttributeError, TypeError):
            continue
    return "script"  # no package.json anywhere above: Node's own default


class JavaScriptAdapter:
    name = "javascript"
    extensions = (".js", ".mjs", ".cjs")

    # Prettier's default, and what the Airbnb and StandardJS style guides
    # all produce. Only consulted when a container has no member to copy
    # indentation from — see LanguageAdapter.indent_unit's own docstring.
    indent_unit = "  "

    def __init__(self, node_binary: str = "node") -> None:
        self.node = node_binary

    # ------------------------------------------------------------ extraction

    def symbols(self, path: Path) -> list[Symbol]:
        source_type = _preferred_source_type(path)
        proc = _run(
            [self.node, str(EXTRACTOR), "symbols", str(path),
             f"--source-type={source_type}"],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            # Exit 4 is extract.js's own self-check refusing to trust the
            # offsets it computed; exit 3 is neither source type parsing.
            # Either way the message on stderr already says which.
            raise ExtractionError(
                f"{path}: extract.js exited {proc.returncode}: "
                f"{proc.stderr.strip()}"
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
                # Preamble tracking (docblocks/decorators) is not yet
                # implemented for JavaScript — every symbol starts exactly
                # at its own keyword, JSDoc comments included in nothing.
                # A later pass can add doc_start_byte the way PHP and
                # Python both do; nothing here forecloses it.
                indent="",
                abstract=s["abstract"],
                doc_start_byte=s["doc_start_byte"],
                kind=s.get("kind", "function"),
            )
            for s in data["symbols"]
        ]

    def find(self, path: Path, name: str) -> Symbol:
        """
        Resolve one symbol by name or by `Class.method`.

        Ambiguity is an error, never a guess — the same posture as PHP and
        Python. A name that extract.js reported as `unaddressable` (a
        multi-declarator statement, most commonly) gets a specific error
        naming why, rather than the generic "no symbol named" a caller
        would otherwise have to guess at.
        """
        syms = self.symbols(path)
        try:
            return find_in(syms, name, path)
        except ExtractionError as e:
            if "is ambiguous" in str(e):
                raise
            unaddressable = self._unaddressable(path)
            for u in unaddressable:
                if u["name"] == name:
                    raise ExtractionError(
                        f"{path}: {name!r} is not addressable: {u['reason']} "
                        f"(line {u['start_line']}). Use fix_range instead."
                    ) from e
            raise

    def _unaddressable(self, path: Path) -> list[dict]:
        source_type = _preferred_source_type(path)
        proc = _run(
            [self.node, str(EXTRACTOR), "symbols", str(path),
             f"--source-type={source_type}"],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            return []
        try:
            return json.loads(proc.stdout).get("unaddressable", [])
        except json.JSONDecodeError:
            return []

    # ------------------------------------------------------------ validation

    def validate(self, source: bytes) -> tuple[bool, str]:
        """
        `node --check` against a real file on disk — the officially correct
        way to ask Node whether a file is syntactically valid, and, per the
        final plan's RF-3, genuinely simpler than it looks: given a real
        path, Node runs its own module-vs-script detection and accepts
        whichever one the content actually is, with no `--input-type` flag
        needed and no risk of the flag rejecting valid ESM the way it does
        against stdin. The temp file's own extension carries no information
        Node uses for this beyond "is this .mjs or not"; anything ending in
        anything else is treated as ordinary, auto-detected JavaScript.

        Syntax only, like every other language's gate 1: a call to a
        function that does not exist parses cleanly here.
        """
        fd, tmp = tempfile.mkstemp(suffix=".js")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(source)
            proc = _run([self.node, "--check", tmp],
                       capture_output=True, text=True)
            if proc.returncode == 0:
                return True, ""
            # Node puts "<path>:<line>", the offending source line, a caret,
            # a blank line, then "SyntaxError: <message>" and a stack trace
            # on stderr. The path line and the SyntaxError line are the
            # whole diagnostic; the rest is noise a worker cannot act on.
            lines = [l.strip() for l in proc.stderr.splitlines() if l.strip()]
            where = next((l for l in lines if l.startswith(tmp)), None)
            what = next((l for l in lines if l.startswith("SyntaxError:")), None)
            if where and what:
                msg = f"{where.replace(tmp, '<file>')}: {what}"
            elif what:
                msg = what
            else:
                msg = lines[0] if lines else "node --check failed"
            return False, msg
        finally:
            os.unlink(tmp)

    def blank_lines(self, indent: str) -> int:
        """
        One, everywhere. Prettier — the de facto formatter for most
        JavaScript this tool will touch — does not insert a blank line
        between class members or between top-level declarations, so one is
        the smallest gap that still reads as deliberate rather than
        cosmetic. Calibration (Phase JS-3) reports the modal gap in the
        real corpus; this constant follows the number if it disagrees.
        """
        return 1

    def count_symbols(self, block: bytes) -> int:
        """
        How many symbols a standalone block declares AT ITS OWN LEVEL.

        Delegates entirely to `extract.js count`, which mirrors PHP's
        two-stage attempt: parse the block bare (a top-level function,
        class, or const-bound arrow — possibly still carrying its `export`
        wrapper), and if that fails, wrap it in a probe class the way
        `PhpAdapter` wraps a bare method, for the same reason: a class
        member like `bar() {}` is not a valid program on its own.
        """
        proc = _run([self.node, str(EXTRACTOR), "count"],
                   input=block.decode("utf-8"), capture_output=True, text=True)
        if proc.returncode != 0:
            raise ExtractionError(
                f"block is not parsable on its own: {proc.stderr.strip()}"
            )
        try:
            return json.loads(proc.stdout)["count"]
        except (json.JSONDecodeError, KeyError) as e:
            raise ExtractionError(f"unparsable count response: {e}") from e
