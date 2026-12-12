"""
RF-2 (brainstorm/java-javascript-critical-review.md): a worker can return a
syntactically complete, single-symbol replacement block that still changes
the *file's* meaning once respliced, if the language lets a statement's
boundary depend on what follows it. JavaScript's automatic semicolon
insertion is the concrete case: a `const`-bound function loses its trailing
`;` and merges with the statement after it. Gate 2 (`check_single_symbol`)
cannot see this — it parses the returned block alone, and the block alone is
fine. Only a whole-file symbol-set comparison, taken after the write, can:
the symbol that got swallowed drops out of the file's addressable set.

No adapter in this repository can produce that failure yet. PHP and Python
both require balanced delimiters, so the equivalent ambiguous splice is a
parse error here rather than a silent merge — which is exactly why the bug
is JavaScript-specific (see the review's RF-2 for the measured reproduction).
What this file tests is the WIRING added to close it: `_run` and `_land` now
run `check_symbol_set` on the replace path too, not only on insertion, and
revert the write when the file's symbol set does not come back unchanged.

`_VanishingAdapter` stands in for "a language where the file's symbol set can
legitimately shrink from a syntactically valid, single-symbol replacement" by
wrapping a real adapter and making its second `symbols()` call — the
post-write one the new gate makes — report one fewer name than the first.
The real, JavaScript-shaped reproduction is Phase JS-1/JS-2's job; see
brainstorm/java-javascript-final-plan.md §1.1.

Manually confirmed against the pre-fix engine (`gates.check_symbol_set`
monkeypatched to always pass, simulating the replace path with no symbol-set
check at all): `test_a_symbol_that_vanishes_on_replace_is_refused_and_reverted`
fails — the write reports `ok=True` and the file is left with `bar` merged
away. Restoring the real gate makes it pass again. That is the "shown to
fail before this phase" step the plan's Phase 0 exit criterion asks for.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import mcp_bifrost.engine as engine_mod  # noqa: E402
from mcp_bifrost.engine import Engine  # noqa: E402
from mcp_bifrost.languages.python import PythonAdapter  # noqa: E402
from mcp_bifrost.worker import WorkerResult  # noqa: E402
from tests.support import requires_git  # noqa: E402


def _result(out: str) -> WorkerResult:
    return WorkerResult(ok=True, out=out, why="stub", diff_stat="+0/-0",
                        error=None, ms=1, tokens_in=5, tokens_out=5,
                        cache_hit=0, request_bytes=0, response_bytes=0)


class _FixedWorker:
    """Returns the same fixed block for every call. The block itself is
    ordinary, valid, single-symbol Python — the point is that nothing about
    it is wrong; only the file's symbol set, as reported by the adapter
    below, changes underneath it."""

    def __init__(self, out: str) -> None:
        self.out = out

    def run(self, payload: dict) -> WorkerResult:
        return _result(self.out)


class _VanishingAdapter:
    """Wraps a real adapter. Its SECOND `symbols()` call on a given path
    reports one fewer symbol than its first — simulating the post-write
    re-scan that a merge-under-ASI would produce in a real JavaScript
    adapter. Everything else (extraction, validation, counting) is the real
    adapter's own, so the rest of the pipeline runs unmodified."""

    def __init__(self, real, vanishing_fqn: str) -> None:
        self._real = real
        self._vanishing = vanishing_fqn
        self._calls = 0
        self.name = real.name
        self.extensions = real.extensions
        self.indent_unit = real.indent_unit

    def symbols(self, path):
        syms = self._real.symbols(path)
        self._calls += 1
        if self._calls == 1:
            return syms
        return [s for s in syms if s.fqn != self._vanishing]

    def find(self, path, name):
        return self._real.find(path, name)

    def count_symbols(self, block):
        return self._real.count_symbols(block)

    def validate(self, source):
        return self._real.validate(source)

    def blank_lines(self, indent):
        return self._real.blank_lines(indent)


@requires_git
class SymbolSetOnReplaceTest(unittest.TestCase):
    SOURCE = "def foo():\n    return 1\n\n\ndef bar():\n    return 2\n"

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.invalid")
        self._git("config", "user.name", "Test")
        self.path = self.repo / "subject.py"
        self.path.write_text(self.SOURCE, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-qm", "initial")

        # Swap the real Python adapter for the wrapper, for this test only.
        self._orig_adapter = engine_mod.ADAPTERS["python"]
        engine_mod.ADAPTERS["python"] = _VanishingAdapter(
            PythonAdapter(), vanishing_fqn="bar")

    def tearDown(self):
        engine_mod.ADAPTERS["python"] = self._orig_adapter

    def _git(self, *args: str) -> str:
        proc = subprocess.run(["git", "-C", str(self.repo), *args],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {proc.stderr}")
        return proc.stdout.strip()

    def _engine(self, worker) -> Engine:
        return Engine(worker=worker, db_path=self.repo / "log.db",
                     entropy_scan=False)

    def test_a_symbol_that_vanishes_on_replace_is_refused_and_reverted(self):
        engine = self._engine(_FixedWorker("def foo():\n    return 100"))
        before = self.path.read_bytes()
        outcome = engine.fix_symbol(str(self.path), "foo", "return a different value")
        engine.close()

        self.assertFalse(outcome.ok, "the write should have been refused")
        self.assertEqual("symbol_set", outcome.gate)
        self.assertEqual(before, self.path.read_bytes(),
                         "a refused write must leave the file untouched")

    def test_fix_symbols_batch_path_gets_the_same_check(self):
        """The same wiring, through `_land` rather than `_run`."""
        engine = self._engine(_FixedWorker("def foo():\n    return 100"))
        before = self.path.read_bytes()
        outcome = engine.fix_symbols(
            [{"file_path": str(self.path), "symbol_name": "foo"}],
            instruction="return a different value")
        engine.close()

        self.assertFalse(outcome.ok, "the batch write should have been refused")
        self.assertEqual(before, self.path.read_bytes(),
                         "a refused batch write must leave the file untouched")
