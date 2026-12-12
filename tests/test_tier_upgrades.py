"""
Tests for the Tier 1/2 upgrades from brainstorm/delegation-surface-2.md:
verify on fix_range/insert_symbol/insert_case, retry broadened to gates
other than verify, summarise_files, the worker's own `why` surfaced on
success, batch verify on fix_symbols, and the off-by-default callee_gate.

stdlib unittest only. Every assertion here is meant to be able to fail:
where an assertion would hold purely by construction, it is not included.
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

from tests.support import requires_git, requires_php  # noqa: E402

from mcp_bifrost.engine import Engine  # noqa: E402
from mcp_bifrost.worker import WorkerResult  # noqa: E402


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True)


def make_git_repo(root: Path) -> Path:
    proc = _git(root, "init", "-q")
    assert proc.returncode == 0, proc.stderr
    _git(root, "config", "user.email", "bifrost-tests@example.com")
    _git(root, "config", "user.name", "Bifrost Tests")
    return root


def commit_file(repo: Path, rel_path: str, content: bytes) -> Path:
    path = repo / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    assert _git(repo, "add", rel_path).returncode == 0
    assert _git(repo, "commit", "-q", "-m", "fixture").returncode == 0
    return path


class FixedWorker:
    """Always returns the same successful output."""

    def __init__(self, out: str, why: str = "stub") -> None:
        self.out = out
        self.why = why

    def run(self, payload: dict) -> WorkerResult:
        return WorkerResult(
            ok=True, out=self.out, why=self.why, diff_stat="+0/-0", error=None,
            ms=1, tokens_in=5, tokens_out=5, cache_hit=0, request_bytes=0,
            response_bytes=0,
        )


class ScriptedWorker:
    """Returns a different output on each successive call, in order —
    the last one repeats if called more times than it has outputs for."""

    def __init__(self, outputs: list[str]) -> None:
        self.outputs = list(outputs)
        self.calls: list[dict] = []

    def run(self, payload: dict) -> WorkerResult:
        self.calls.append(payload)
        out = self.outputs[min(len(self.calls) - 1, len(self.outputs) - 1)]
        return WorkerResult(
            ok=True, out=out, why="stub", diff_stat="+0/-0", error=None,
            ms=1, tokens_in=5, tokens_out=5, cache_hit=0, request_bytes=0,
            response_bytes=0,
        )


MODULE = "def add(a, b):\n    return a + b\n"

SWITCH = (
    "<?php\n"
    "function route($action) {\n"
    "    switch ($action) {\n"
    "        case 'a':\n"
    "            return 1;\n"
    "    }\n"
    "}\n"
)


@requires_git
class EngineTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = make_git_repo(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def make_engine(self, worker, **kwargs) -> Engine:
        db_path = Path(self._tmp.name) / "log.sqlite3"
        return Engine(worker=worker, db_path=db_path, entropy_scan=False,
                     **kwargs)


# --------------------------------------------------------- Tier 1.1: verify
# on fix_range / insert_symbol / insert_case, which did not have it before.

class FixRangeVerifyTest(EngineTestBase):
    def test_verify_failure_reverts_fix_range(self):
        target = commit_file(self.repo, "config.py", b"DEBUG = False\nX = 1\n")
        engine = self.make_engine(FixedWorker("DEBUG = True"))
        outcome = engine.fix_range(
            str(target), 1, 1, "flip debug",
            verify="echo RANGE_MARKER 1>&2; exit 1")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.gate, "verify")
        self.assertIn("RANGE_MARKER", outcome.message)
        self.assertEqual(b"DEBUG = False\nX = 1\n", target.read_bytes())
        engine.close()

    def test_verify_success_on_fix_range(self):
        target = commit_file(self.repo, "config.py", b"DEBUG = False\nX = 1\n")
        engine = self.make_engine(FixedWorker("DEBUG = True"))
        outcome = engine.fix_range(str(target), 1, 1, "flip debug",
                                   verify="true")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn(b"DEBUG = True", target.read_bytes())
        engine.close()


class InsertSymbolVerifyTest(EngineTestBase):
    def test_verify_failure_reverts_the_insertion(self):
        target = commit_file(self.repo, "mod.py", MODULE.encode())
        engine = self.make_engine(FixedWorker("def sub(a, b):\n    return a - b"))
        outcome = engine.insert_symbol(
            str(target), "add", "after", "add a subtract function",
            verify="echo INSERT_MARKER 1>&2; exit 1")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.gate, "verify")
        self.assertIn("INSERT_MARKER", outcome.message)
        self.assertEqual(MODULE, target.read_text())
        engine.close()

    def test_verify_success_on_insert_symbol(self):
        target = commit_file(self.repo, "mod.py", MODULE.encode())
        engine = self.make_engine(FixedWorker("def sub(a, b):\n    return a - b"))
        outcome = engine.insert_symbol(
            str(target), "add", "after", "add a subtract function",
            verify="true")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn("def sub", target.read_text())
        engine.close()


@requires_php
class InsertCaseVerifyTest(EngineTestBase):
    def test_verify_failure_reverts_the_case(self):
        target = commit_file(self.repo, "route.php", SWITCH.encode())
        engine = self.make_engine(FixedWorker("case 'b':\n            return 2;"))
        outcome = engine.insert_case(
            str(target), "a", "add case b",
            verify="echo CASE_MARKER 1>&2; exit 1")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.gate, "verify")
        self.assertIn("CASE_MARKER", outcome.message)
        self.assertEqual(SWITCH, target.read_text())
        engine.close()

    def test_verify_success_on_insert_case(self):
        target = commit_file(self.repo, "route.php", SWITCH.encode())
        engine = self.make_engine(FixedWorker("case 'b':\n            return 2;"))
        outcome = engine.insert_case(str(target), "a", "add case b",
                                     verify="true")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn("case 'b'", target.read_text())
        engine.close()


# ------------------------------------------------- Tier 1.2: retry broadened
# past verify to gates whose message names something a second attempt can
# act on.

class RetryOnSingleSymbolGateTest(EngineTestBase):
    def test_a_gate_2_rejection_is_retried_with_the_reason_as_context(self):
        target = commit_file(self.repo, "calc.py", MODULE.encode())
        worker = ScriptedWorker([
            "def add(a, b):\n    return a + b\ndef sneaky():\n    pass",
            "def add(a, b):\n    return int(a) + int(b)",
        ])
        engine = self.make_engine(worker)
        outcome = engine.fix_symbol(str(target), "add", "coerce operands")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(2, len(worker.calls))
        self.assertTrue(
            any("single_symbol" in c for c in worker.calls[1]["ctx"]),
            worker.calls[1]["ctx"])
        self.assertIn("int(a) + int(b)", target.read_text())
        engine.close()

    def test_verify_retries_zero_does_not_retry_single_symbol_either(self):
        target = commit_file(self.repo, "calc.py", MODULE.encode())
        worker = ScriptedWorker([
            "def add(a, b):\n    return a + b\ndef sneaky():\n    pass",
        ])
        db_path = Path(self._tmp.name) / "log.sqlite3"
        engine = Engine(worker=worker, db_path=db_path, entropy_scan=False,
                        verify_retries=0)
        outcome = engine.fix_symbol(str(target), "add", "coerce operands")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.gate, "single_symbol")
        self.assertEqual(1, len(worker.calls))
        engine.close()


class RetryOnSubstanceGateTest(EngineTestBase):
    def test_a_substance_rejection_is_retried(self):
        original = "def f():\n    log_call()\n    return compute()\n"
        target = commit_file(self.repo, "mod.py", original.encode())
        worker = ScriptedWorker([
            "def f():\n    return compute()",  # dropped log_call()
            "def f():\n    log_call()\n    return compute()",
        ])
        engine = self.make_engine(worker, substance_gate=True)
        outcome = engine.fix_symbol(str(target), "f", "no-op")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(2, len(worker.calls))
        self.assertTrue(
            any("substance" in c for c in worker.calls[1]["ctx"]),
            worker.calls[1]["ctx"])
        engine.close()


# --------------------------------------------------- Tier 2.2: callee_gate,
# off by default.

class CalleeGateTest(EngineTestBase):
    def test_an_invented_call_is_rejected_when_the_gate_is_armed(self):
        target = commit_file(self.repo, "mod.py", b"def f():\n    return 1\n")
        worker = FixedWorker("def f():\n    return self.frobnicate()")
        engine = self.make_engine(worker, callee_gate=True, verify_retries=0)
        outcome = engine.fix_symbol(str(target), "f", "use a helper")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.gate, "new_calls")
        engine.close()

    def test_the_gate_is_off_by_default(self):
        target = commit_file(self.repo, "mod.py", b"def f():\n    return 1\n")
        worker = FixedWorker("def f():\n    return self.frobnicate()")
        engine = self.make_engine(worker)
        outcome = engine.fix_symbol(str(target), "f", "use a helper")
        self.assertTrue(outcome.ok, outcome.message)
        engine.close()

    def test_a_call_to_a_known_sibling_is_not_flagged(self):
        original = "def helper():\n    return 1\n\n\ndef f():\n    return 1\n"
        target = commit_file(self.repo, "mod.py", original.encode())
        worker = FixedWorker("def f():\n    return helper()")
        engine = self.make_engine(worker, callee_gate=True)
        outcome = engine.fix_symbol(str(target), "f", "call helper")
        self.assertTrue(outcome.ok, outcome.message)
        engine.close()


# ------------------------------------------------- Tier 1.4: the worker's
# own `why`, surfaced on success and labelled as its own claim.

class WhySurfacingTest(EngineTestBase):
    def test_why_is_surfaced_in_render_on_success(self):
        target = commit_file(self.repo, "mod.py", MODULE.encode())
        worker = FixedWorker("def add(a, b):\n    return int(a) + int(b)",
                             why="coerced both operands to int")
        engine = self.make_engine(worker)
        outcome = engine.fix_symbol(str(target), "add", "coerce operands")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual("coerced both operands to int", outcome.why)
        self.assertIn("worker: coerced both operands to int", outcome.render())
        engine.close()

    def test_why_is_absent_when_the_worker_gave_none(self):
        target = commit_file(self.repo, "mod.py", MODULE.encode())
        worker = FixedWorker("def add(a, b):\n    return int(a) + int(b)", why="")
        engine = self.make_engine(worker)
        outcome = engine.fix_symbol(str(target), "add", "coerce operands")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertIsNone(outcome.why)
        self.assertNotIn("worker:", outcome.render())
        engine.close()

    def test_why_is_truncated_to_a_short_claim(self):
        target = commit_file(self.repo, "mod.py", MODULE.encode())
        long_why = "x" * 500
        worker = FixedWorker("def add(a, b):\n    return int(a) + int(b)",
                             why=long_why)
        engine = self.make_engine(worker)
        outcome = engine.fix_symbol(str(target), "add", "coerce operands")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertLess(len(outcome.why), len(long_why))
        engine.close()


# ------------------------------------------------ Tier 2.1: one verify per
# batch on fix_symbols, with whole-batch rollback.

class FixSymbolsBatchVerifyTest(EngineTestBase):
    def test_verify_failure_rolls_back_every_write_in_the_batch(self):
        t1 = commit_file(self.repo, "a.py", b"def f():\n    return 1\n")
        t2 = commit_file(self.repo, "b.py", b"def g():\n    return 2\n")

        class PerFileWorker:
            def run(self, payload):
                out = ("def f():\n    return 10\n" if payload["sym"].endswith("f")
                      else "def g():\n    return 20\n")
                return WorkerResult(
                    ok=True, out=out, why="stub", diff_stat="+0/-0",
                    error=None, ms=1, tokens_in=1, tokens_out=1,
                    cache_hit=0, request_bytes=0, response_bytes=0)

        engine = self.make_engine(PerFileWorker())
        outcome = engine.fix_symbols(
            [{"file_path": str(t1), "symbol_name": "f"},
             {"file_path": str(t2), "symbol_name": "g"}],
            instruction="double the return value",
            verify="echo BATCH_MARKER 1>&2; exit 1")
        self.assertFalse(outcome.ok)
        self.assertIn("BATCH_MARKER", outcome.message)
        self.assertIn(b"return 1\n", t1.read_bytes())
        self.assertIn(b"return 2\n", t2.read_bytes())
        engine.close()

    def test_verify_success_keeps_every_write_in_the_batch(self):
        t1 = commit_file(self.repo, "a.py", b"def f():\n    return 1\n")
        worker = FixedWorker("def f():\n    return 10\n")
        engine = self.make_engine(worker)
        outcome = engine.fix_symbols(
            [{"file_path": str(t1), "symbol_name": "f",
              "instruction": "double it"}],
            verify="true")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn(b"return 10", t1.read_bytes())
        engine.close()


# ---------------------------------------------- Tier 1.3: summarise_files,
# the multi-file fan-out.

class SummariseFilesTest(EngineTestBase):
    def test_summarises_multiple_files_in_one_call(self):
        f1 = commit_file(self.repo, "a.py", b"def f():\n    return 1\n")
        f2 = commit_file(self.repo, "b.py", b"def g():\n    return 2\n")

        class PerFileWorker:
            def run(self, payload):
                text = f"summary of {payload['sym']}"
                return WorkerResult(
                    ok=True, out=text, why="stub", diff_stat=None,
                    error=None, ms=1, tokens_in=1, tokens_out=1,
                    cache_hit=0, request_bytes=0, response_bytes=0)

        engine = self.make_engine(PerFileWorker())
        outcome = engine.summarise_files([str(f1), str(f2)])
        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn("summary of a.py", outcome.message)
        self.assertIn("summary of b.py", outcome.message)
        engine.close()

    def test_missing_file_is_rejected_before_any_call(self):
        f1 = commit_file(self.repo, "a.py", b"def f():\n    return 1\n")
        engine = self.make_engine(FixedWorker("x"))
        outcome = engine.summarise_files(
            [str(f1), str(self.repo / "nope.py")])
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.gate, "input")
        engine.close()

    def test_no_files_is_rejected(self):
        engine = self.make_engine(FixedWorker("x"))
        outcome = engine.summarise_files([])
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.gate, "input")
        engine.close()

    def test_one_file_erroring_does_not_lose_the_others(self):
        f1 = commit_file(self.repo, "a.py", b"def f():\n    return 1\n")
        f2 = commit_file(self.repo, "b.py", b"def g():\n    return 2\n")

        class FlakyWorker:
            def run(self, payload):
                if payload["sym"] == "a.py":
                    return WorkerResult(
                        ok=False, out=None, why=None, diff_stat=None,
                        error="boom", ms=1, tokens_in=0, tokens_out=0,
                        cache_hit=0, request_bytes=0, response_bytes=0)
                return WorkerResult(
                    ok=True, out="summary of b", why="stub", diff_stat=None,
                    error=None, ms=1, tokens_in=1, tokens_out=1,
                    cache_hit=0, request_bytes=0, response_bytes=0)

        engine = self.make_engine(FlakyWorker())
        outcome = engine.summarise_files([str(f1), str(f2)])
        self.assertFalse(outcome.ok)
        self.assertIn("summary of b", outcome.message)
        self.assertIn("could not be summarised", outcome.message)
        engine.close()


# ------------------------------------------------ Tier 2.3: Vör records the
# gate outcome of a real write, not just the worker call.

class VorGateOutcomeIntegrationTest(EngineTestBase):
    """The unit-level record_interaction/update_outcome behaviour is covered
    in tests/test_vor.py; this checks the wiring in engine.py actually
    calls them with the right vor_id and the right label, end to end."""

    def setUp(self):
        super().setUp()
        import mcp_bifrost.vor as vor
        self.vor = vor
        self._orig_marker = vor.CONSENT_PATH
        self._orig_db = vor.DB_PATH
        vor.CONSENT_PATH = Path(self._tmp.name) / "vor-consent.json"
        vor.DB_PATH = Path(self._tmp.name) / "vor.db"
        vor.write_consent(vor.CONSENT_PATH, project="t", store="local",
                          central_url=None, explanation="t")

    def tearDown(self):
        self.vor.CONSENT_PATH = self._orig_marker
        self.vor.DB_PATH = self._orig_db
        super().tearDown()

    def _rows(self):
        import sqlite3
        conn = sqlite3.connect(self.vor.DB_PATH)
        rows = conn.execute(
            "SELECT op, gate_outcome, porta FROM interactions").fetchall()
        conn.close()
        return rows

    def test_a_successful_write_is_labelled_ok(self):
        target = commit_file(self.repo, "mod.py", MODULE.encode())
        engine = self.make_engine(
            FixedWorker("def add(a, b):\n    return int(a) + int(b)"))
        outcome = engine.fix_symbol(str(target), "add", "coerce operands")
        self.assertTrue(outcome.ok, outcome.message)
        rows = self._rows()
        self.assertEqual(1, len(rows))
        self.assertEqual(("fix_symbol", "ok", None), rows[0])
        engine.close()

    def test_a_gate_rejection_is_labelled_with_the_gate_name(self):
        target = commit_file(self.repo, "mod.py", MODULE.encode())
        worker = ScriptedWorker([
            "def add(a, b):\n    return a + b\ndef sneaky():\n    pass",
        ])
        db_path = Path(self._tmp.name) / "log.sqlite3"
        engine = Engine(worker=worker, db_path=db_path, entropy_scan=False,
                        verify_retries=0)
        outcome = engine.fix_symbol(str(target), "add", "coerce operands")
        self.assertFalse(outcome.ok)
        rows = self._rows()
        self.assertEqual(1, len(rows))
        self.assertEqual(("fix_symbol", "rebutjat", "single_symbol"), rows[0])
        engine.close()



if __name__ == "__main__":
    unittest.main()
