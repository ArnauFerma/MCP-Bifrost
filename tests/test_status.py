"""
Test suite for mcp_bifrost/status.py — the `status` tool's reporting layer —
and Engine.status()/the server dispatch that exposes it.

stdlib unittest only. Every assertion here is meant to be able to fail: where
an assertion would hold purely by construction of the code path under test,
it is not included.

NEVER makes a real network call: every worker used here is a local stub
returning WorkerResult directly.

Run: python3 -m unittest discover tests -v   (from the repo root)
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.support import requires_git, requires_php  # noqa: E402

from mcp_bifrost.budget import Budget  # noqa: E402
from mcp_bifrost.engine import Engine  # noqa: E402
from mcp_bifrost.languages.php import PhpAdapter  # noqa: E402
from mcp_bifrost.server import Server  # noqa: E402
from mcp_bifrost.status import (  # noqa: E402
    _duration,
    _worker_identity,
    estimated_saving,
    format_report,
)
from mcp_bifrost.worker import WorkerResult  # noqa: E402


# ===================================================================== #
#  1. estimated_saving
# ===================================================================== #

class EstimatedSavingTest(unittest.TestCase):
    def test_the_upper_bound_formula(self):
        row = {"src_b": 350, "out_b": 350, "in_b": 35, "resp_b": 35}
        # (350+350)/3.5 - (35+35)/3.5 = 200 - 20 = 180
        self.assertAlmostEqual(180.0, estimated_saving(row))

    def test_a_present_but_null_column_counts_as_zero_not_a_crash(self):
        """The bug this guards: sqlite hands back None for a column that
        EXISTS on the row but was never set — e.g. a read-only op that
        predates recording byte counts. `.get(key, 0)` does not catch that,
        only an absent key. See CHANGELOG 0.1.9."""
        row = {"src_b": None, "out_b": None, "in_b": 10, "resp_b": None}
        self.assertAlmostEqual(-10 / 3.5, estimated_saving(row))

    def test_a_missing_column_also_counts_as_zero(self):
        self.assertEqual(0.0, estimated_saving({}))


# ===================================================================== #
#  2. _duration
# ===================================================================== #

class DurationTest(unittest.TestCase):
    def test_seconds_only(self):
        self.assertEqual("45s", _duration(45))

    def test_minutes_and_seconds(self):
        self.assertEqual("1m30s", _duration(90))

    def test_hours_and_minutes(self):
        self.assertEqual("1h01m", _duration(3661))

    def test_negative_is_clamped_to_zero(self):
        """A clock adjustment or a float rounding slip should read as '0s',
        not produce a negative duration nobody asked for."""
        self.assertEqual("0s", _duration(-5))


# ===================================================================== #
#  3. _worker_identity
# ===================================================================== #

class _Worker:
    def __init__(self, model=None, base_url=None):
        if model is not None:
            self.model = model
        if base_url is not None:
            self.base_url = base_url


class WorkerIdentityTest(unittest.TestCase):
    def test_a_remote_worker_names_its_endpoint(self):
        w = _Worker(model="deepseek-chat", base_url="https://api.deepseek.com")
        text = _worker_identity(w)
        self.assertIn("deepseek-chat", text)
        self.assertIn("https://api.deepseek.com", text)

    def test_a_local_endpoint_is_called_out(self):
        w = _Worker(model="qwen2.5-coder", base_url="http://localhost:11434/v1")
        text = _worker_identity(w)
        self.assertIn("local endpoint", text)

    def test_a_worker_with_neither_attribute_degrades_gracefully(self):
        """A fake worker used in another test's fixtures has no `.model` or
        `.base_url` — this must never raise AttributeError."""
        text = _worker_identity(object())
        self.assertIn("unknown", text)


# ===================================================================== #
#  4. format_report
# ===================================================================== #

def _row(**over) -> dict:
    base = dict(session="s1", op="fix_symbol", fitxer="a.php", estat="ok",
               porta=None, src_b=100, out_b=100, in_b=10, resp_b=10,
               tin=50, tout=50, ms=200, prompt_ver="v1")
    base.update(over)
    return base


class FormatReportTest(unittest.TestCase):
    def test_session_and_all_time_blocks_both_appear_by_default(self):
        rows = [_row(), _row(session="s2", fitxer="b.php")]
        text = format_report(rows, session="s1", started_at=time.time() - 5,
                             budget=Budget())
        self.assertIn("This session:", text)
        self.assertIn("All-time (this log, 2 session(s)):", text)

    def test_session_only_skips_the_all_time_block(self):
        rows = [_row(), _row(session="s2", fitxer="b.php")]
        text = format_report(rows, session="s1", started_at=time.time(),
                             session_only=True)
        self.assertIn("This session:", text)
        self.assertNotIn("All-time", text)

    def test_a_session_only_sees_its_own_jobs_not_anothers(self):
        rows = [_row(), _row(), _row(session="s2", fitxer="b.php")]
        text = format_report(rows, session="s1", started_at=time.time())
        # "This session" block for s1 must report 2 jobs, not 3.
        this_session = text.split("All-time")[0]
        self.assertIn("jobs             2", this_session)

    def test_rejections_are_counted_and_named_by_gate(self):
        rows = [_row(estat="ok"),
               _row(estat="rebutjat", porta="heimdall"),
               _row(estat="rebutjat", porta="heimdall")]
        text = format_report(rows, session="s1", started_at=time.time())
        self.assertIn("heimdall (2)", text)

    def test_budget_is_shown_when_supplied_and_omitted_when_not(self):
        rows = [_row()]
        with_budget = format_report(rows, session="s1",
                                    started_at=time.time(), budget=Budget())
        without_budget = format_report(rows, session="s1",
                                       started_at=time.time())
        self.assertIn("budget", with_budget)
        self.assertNotIn("budget", without_budget)

    def test_saving_reflects_the_upper_bound_formula(self):
        rows = [_row(src_b=350, out_b=350, in_b=35, resp_b=35)]
        text = format_report(rows, session="s1", started_at=time.time())
        self.assertIn("~180", text)


# ===================================================================== #
#  5. Engine.status() / server dispatch
# ===================================================================== #

def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True)


def make_git_repo(root: Path) -> Path:
    proc = _git(root, "init", "-q")
    assert proc.returncode == 0, proc.stderr
    _git(root, "config", "user.email", "bifrost-tests@example.com")
    _git(root, "config", "user.name", "Bifrost Tests")
    return root


def commit_file(repo: Path, rel_path: str, content: bytes) -> Path:
    path = repo / rel_path
    path.write_bytes(content)
    proc = _git(repo, "add", rel_path)
    assert proc.returncode == 0, proc.stderr
    proc = _git(repo, "commit", "-q", "-m", "fixture")
    assert proc.returncode == 0, proc.stderr
    return path


class FixedWorker:
    def __init__(self, out: str) -> None:
        self.out = out
        self.model = "test-model"
        self.base_url = "http://localhost:9999"

    def run(self, payload: dict) -> WorkerResult:
        return WorkerResult(
            ok=True, out=self.out, why="stub", diff_stat="+0/-0", error=None,
            ms=1, tokens_in=5, tokens_out=5, cache_hit=0, request_bytes=0,
            response_bytes=0, prompt_ver="v1",
        )


SIMPLE_PHP = b"""<?php

class Widget
{
    public function methodOne(): int
    {
        return 1;
    }
}
"""


@requires_php
@requires_git
class EngineStatusTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = make_git_repo(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def make_engine(self, worker, **kwargs) -> Engine:
        db_path = Path(self._tmp.name) / "log.sqlite3"
        kwargs.setdefault("entropy_scan", False)
        return Engine(worker=worker, db_path=db_path, **kwargs)

    def test_a_fresh_engine_reports_zero_jobs(self):
        engine = self.make_engine(FixedWorker("irrelevant"))
        outcome = engine.status()
        self.assertTrue(outcome.ok)
        self.assertIn("jobs             0", outcome.message)
        engine.close()

    def test_a_successful_patch_is_reflected_in_the_report(self):
        path = commit_file(self.repo, "widget.php", SIMPLE_PHP)
        worker = FixedWorker(
            "public function methodOne(): int\n{\n    return 2;\n}")
        engine = self.make_engine(worker)

        engine.fix_symbol(str(path), "Widget::methodOne", "bump it")
        outcome = engine.status()

        self.assertIn("jobs             1  (1 applied, 0 rejected)",
                      outcome.message)
        self.assertIn("fix_symbol", outcome.message)
        engine.close()

    def test_the_worker_identity_line_is_present(self):
        engine = self.make_engine(FixedWorker("x"))
        outcome = engine.status()
        self.assertIn("test-model", outcome.message)
        engine.close()

    def test_status_never_calls_the_worker(self):
        class _ExplodingWorker:
            model = "boom"
            base_url = "http://x"

            def run(self, payload):  # pragma: no cover
                raise AssertionError("status() must not call the worker")

        engine = self.make_engine(_ExplodingWorker())
        outcome = engine.status()
        self.assertTrue(outcome.ok, outcome.message)
        engine.close()

    def test_session_only_omits_the_all_time_block(self):
        engine = self.make_engine(FixedWorker("x"))
        outcome = engine.status(session_only=True)
        self.assertNotIn("All-time", outcome.message)
        engine.close()


class StatusDispatchTest(unittest.TestCase):
    """The server layer: `status` reaches the engine and the default for
    `session_only` is False when the argument is omitted entirely."""

    def test_status_dispatches_with_the_declared_default(self):
        class RecordingEngine:
            def __init__(self):
                self.calls = []

            def status(self, session_only):
                self.calls.append(session_only)
                from mcp_bifrost.engine import Outcome
                return Outcome(True, "report")

        engine = RecordingEngine()
        server = Server(engine)
        result = server._call("status", {})
        self.assertFalse(result["isError"])
        self.assertEqual([False], engine.calls)

    def test_status_dispatches_session_only_true(self):
        class RecordingEngine:
            def __init__(self):
                self.calls = []

            def status(self, session_only):
                self.calls.append(session_only)
                from mcp_bifrost.engine import Outcome
                return Outcome(True, "report")

        engine = RecordingEngine()
        server = Server(engine)
        server._call("status", {"session_only": True})
        self.assertEqual([True], engine.calls)


if __name__ == "__main__":
    unittest.main()
