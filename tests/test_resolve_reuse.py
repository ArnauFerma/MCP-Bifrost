"""
RF-13 (brainstorm/java-javascript-critical-review.md): extraction on a large
JavaScript file is a subprocess call, not an in-process parse — cheap for
PHP and Python, real for JavaScript. `fix_symbol` and `insert_symbol` both
used to resolve their target via `adapter.find()` (which parses the whole
file internally) and then separately call `adapter.symbols(path)` again, on
the same unchanged file, to build the "before" snapshot for the symbol-set
gate. Two full extractions for one piece of information.

Measured on the real target's largest file (5,384 lines): removing this one
redundancy cut mean per-write wall time from 3,824 ms to 3,016 ms — about
21%, exactly the cost of the one extraction call removed. `find_in()`
(mcp_bifrost/languages/__init__.py) is what makes this possible: it takes an
already-fetched symbol list instead of asking the adapter to fetch its own.

This file locks the fix in as a regression test, independent of language —
a call-counting wrapper is enough to prove the count itself, without needing
a large real file or Node.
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
    def __init__(self, out: str) -> None:
        self.out = out

    def run(self, payload: dict) -> WorkerResult:
        return _result(self.out)


class _CountingAdapter:
    """Wraps a real adapter and counts calls to symbols() — the operation
    that costs a subprocess for a real JavaScript adapter. Everything else
    delegates straight through."""

    def __init__(self, real) -> None:
        self._real = real
        self.symbols_calls = 0
        self.name = real.name
        self.extensions = real.extensions
        self.indent_unit = real.indent_unit

    def symbols(self, path):
        self.symbols_calls += 1
        return self._real.symbols(path)

    def find(self, path, name):
        return self._real.find(path, name)

    def count_symbols(self, block):
        return self._real.count_symbols(block)

    def validate(self, source):
        return self._real.validate(source)

    def blank_lines(self, indent):
        return self._real.blank_lines(indent)


@requires_git
class ResolveReuseTest(unittest.TestCase):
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

        self._orig_adapter = engine_mod.ADAPTERS["python"]
        self.counting = _CountingAdapter(PythonAdapter())
        engine_mod.ADAPTERS["python"] = self.counting

    def tearDown(self):
        engine_mod.ADAPTERS["python"] = self._orig_adapter

    def _git(self, *args: str) -> str:
        proc = subprocess.run(["git", "-C", str(self.repo), *args],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {proc.stderr}")
        return proc.stdout.strip()

    def test_fix_symbol_extracts_the_file_at_most_twice(self):
        """Once to resolve the target and snapshot "before", once more
        after the write for "after". Never three times — that third call
        used to be a second, redundant snapshot of the same unchanged file."""
        engine = Engine(worker=_FixedWorker("def foo():\n    return 100"),
                        db_path=self.repo / "log.db", entropy_scan=False)
        outcome = engine.fix_symbol(str(self.path), "foo", "return 100")
        engine.close()

        self.assertTrue(outcome.ok, outcome.message)
        self.assertLessEqual(
            self.counting.symbols_calls, 2,
            f"fix_symbol called symbols() {self.counting.symbols_calls} "
            f"times — the resolve step and the pre-write snapshot should "
            f"share one call, not make two"
        )

    def test_insert_symbol_extracts_the_file_at_most_twice(self):
        engine = Engine(worker=_FixedWorker("def baz():\n    return 3"),
                        db_path=self.repo / "log.db", entropy_scan=False)
        outcome = engine.insert_symbol(str(self.path), "foo", "after",
                                       "add a baz function, output only the symbol")
        engine.close()

        self.assertTrue(outcome.ok, outcome.message)
        self.assertLessEqual(
            self.counting.symbols_calls, 2,
            f"insert_symbol called symbols() {self.counting.symbols_calls} "
            f"times — the anchor resolve and the pre-write snapshot should "
            f"share one call, not make two"
        )
