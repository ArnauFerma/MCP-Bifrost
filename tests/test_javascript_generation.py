"""
Phase JS-4 (brainstorm/java-javascript-final-plan.md): `create_file` and
`insert_symbol` for JavaScript, through the real, registered Engine — not
just the adapter in isolation.

The ASI-at-insertion test is the one that matters most here. §9.5 of the
plan: `insert_symbol` splices a new block after an anchor. If the anchor
ends without a semicolon and the inserted block begins with `(`, automatic
semicolon insertion does not fire, and the two statements merge — the
anchor's own declaration becomes a call whose argument is whatever the
worker returned. The file still parses; nothing about it looks wrong.

What saves this, per the plan, is that `check_symbol_set` counts roots, not
names: after the merge, the new symbol never existed as a root at all (it
became an argument to a call), so "expected 1 new symbol, got 0" — or, as
measured here, the merge instead reads as the anchor itself vanishing,
depending on the exact on-disk formatting. Either way the gate refuses and
the file is left untouched. This is coverage the gate has *by accident* —
it was built for insertion in general, not for ASI specifically — which is
exactly why it needs a test: an accidental protection is the first one to
break when someone "simplifies" the gate that provides it.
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

from mcp_bifrost.engine import Engine  # noqa: E402
from mcp_bifrost.worker import WorkerResult  # noqa: E402
from tests.support import requires_git, requires_node  # noqa: E402


def _result(out: str) -> WorkerResult:
    return WorkerResult(ok=True, out=out, why="stub", diff_stat="+0/-0",
                        error=None, ms=1, tokens_in=5, tokens_out=5,
                        cache_hit=0, request_bytes=0, response_bytes=0)


class _FixedWorker:
    def __init__(self, out: str) -> None:
        self.out = out

    def run(self, payload: dict) -> WorkerResult:
        return _result(self.out)


class _NeverCalledWorker:
    def run(self, payload: dict) -> WorkerResult:
        raise AssertionError("the worker should never have been called")


@requires_node
@requires_git
class JavaScriptEngineTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.invalid")
        self._git("config", "user.name", "Test")

    def tearDown(self):
        self._tmp.cleanup()

    def _git(self, *args: str) -> str:
        proc = subprocess.run(["git", "-C", str(self.repo), *args],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {proc.stderr}")
        return proc.stdout.strip()

    def commit_file(self, relative: str, content: str) -> Path:
        path = self.repo / relative
        path.write_text(content, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-qm", relative)
        return path

    def engine(self, worker, **kwargs) -> Engine:
        kwargs.setdefault("entropy_scan", False)
        return Engine(worker=worker, db_path=self.repo / "log.db", **kwargs)


class CreateFileTest(JavaScriptEngineTestBase):
    def test_creates_a_valid_module_passes_gates_applied_and_reverted(self):
        target = self.repo / "fresh.js"
        worker = _FixedWorker(
            "function greet(name) {\n"
            "  return `Hello, ${name}!`;\n"
            "}\n\n"
            "module.exports = { greet };\n"
        )
        engine = self.engine(worker)

        outcome = engine.create_file(str(target), "create a greet helper module")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertTrue(target.is_file())
        content = target.read_bytes()
        self.assertIn(b"function greet", content)

        # node --check (gate 1) and the nonempty gate (count_symbols > 0)
        # both had to pass for this to have landed at all; confirm directly
        # too, since a gate that silently no-ops would still leave a file.
        proc = subprocess.run(["node", "--check", str(target)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        revert_outcome = engine.revert_patch(outcome.patch_id)
        self.assertTrue(revert_outcome.ok, revert_outcome.message)
        self.assertFalse(target.exists(),
                         "reverting a creation should delete the file, not "
                         "restore empty content")
        engine.close()

    def test_refuses_empty_worker_response_and_creates_no_file(self):
        target = self.repo / "empty.js"
        worker = _FixedWorker("")
        engine = self.engine(worker)

        outcome = engine.create_file(str(target), "create something")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.gate, "nonempty")
        self.assertFalse(target.exists())
        engine.close()

    def test_refuses_when_target_already_exists(self):
        original = "function existing() { return 1; }\n"
        target = self.commit_file("already.js", original)
        engine = self.engine(_NeverCalledWorker())

        outcome = engine.create_file(str(target), "overwrite it")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.gate, "absent")
        self.assertEqual(target.read_text(encoding="utf-8"), original)
        engine.close()


class InsertSymbolAsiTest(JavaScriptEngineTestBase):
    def test_asi_merge_is_refused_and_the_file_is_untouched(self):
        """The anchor ends with no semicolon; the worker returns a block
        beginning with `(`. Reproduced directly with Acorn before this test
        was written: the two statements merge into one, and the inserted
        text never becomes an addressable root at all."""
        path = self.commit_file(
            "subject.js", "const render = function(){ return 1 }\n")
        before = path.read_bytes()
        worker = _FixedWorker("(function(){ return 2; })();")
        engine = self.engine(worker)

        outcome = engine.insert_symbol(
            str(path), "render", "after",
            "add a helper function, output only the symbol")

        self.assertFalse(outcome.ok, "the ASI merge should have been refused")
        self.assertEqual("symbol_set", outcome.gate)
        self.assertEqual(before, path.read_bytes(),
                         "a refused insertion must leave the file untouched")
        engine.close()

    def test_an_ordinary_insertion_after_the_same_anchor_still_works(self):
        """The control: nothing about the anchor itself is the problem —
        only a worker output shaped to trigger ASI is refused."""
        path = self.commit_file(
            "subject.js", "const render = function(){ return 1 }\n")
        worker = _FixedWorker("function helper() {\n  return 2;\n}")
        engine = self.engine(worker)

        outcome = engine.insert_symbol(
            str(path), "render", "after",
            "add a helper function, output only the symbol")

        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn(b"function helper", path.read_bytes())
        engine.close()
