"""
Test suite for the widened delegation surface: the read-only tools
(describe_symbol, summarise_file, classify_symbols) and the semantic-review
gate (Engine.semantic_review / gates.check_semantic_review), all added on
the `Hoenir` branch per brainstorm/delegation-surface.md.

stdlib unittest only. Every assertion here is meant to be able to fail: where
an assertion would hold purely by construction of the code path under test,
it is not included.

NEVER makes a real network call: every worker used here is a local stub
returning WorkerResult directly.

Run: python3 -m unittest discover tests -v   (from the repo root)
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.support import requires_git, requires_php  # noqa: E402

from mcp_bifrost.budget import Budget, BudgetExceeded  # noqa: E402
from mcp_bifrost.engine import Engine, Outcome  # noqa: E402
from mcp_bifrost.languages.php import PhpAdapter  # noqa: E402
from mcp_bifrost.worker import WorkerResult  # noqa: E402


# ===================================================================== #
#  Fixtures / helpers shared by this file
# ===================================================================== #

def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
    )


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
    proc = _git(repo, "add", rel_path)
    assert proc.returncode == 0, proc.stderr
    proc = _git(repo, "commit", "-q", "-m", "fixture")
    assert proc.returncode == 0, proc.stderr
    return path


def ok_result(out: str, why: str | None = None,
             prompt_ver: str = "testver") -> WorkerResult:
    return WorkerResult(
        ok=True, out=out, why=why or "stub", diff_stat="+0/-0", error=None,
        ms=1, tokens_in=5, tokens_out=5, cache_hit=0, request_bytes=0,
        response_bytes=0, prompt_ver=prompt_ver,
    )


def error_result(error: str) -> WorkerResult:
    return WorkerResult(
        ok=False, out=None, why=None, diff_stat=None, error=error, ms=1,
        tokens_in=0, tokens_out=0, cache_hit=0, request_bytes=0,
        response_bytes=0,
    )


class FixedWorker:
    """Always returns the same successful output. Records every payload."""

    def __init__(self, out: str, prompt_ver: str = "testver") -> None:
        self.out = out
        self.prompt_ver = prompt_ver
        self.calls: list[dict] = []

    def run(self, payload: dict) -> WorkerResult:
        self.calls.append(payload)
        return ok_result(self.out, prompt_ver=self.prompt_ver)


class ScriptedWorker:
    """Returns a different result per call, keyed by payload['sym']."""

    def __init__(self, by_sym: dict[str, WorkerResult]) -> None:
        self.by_sym = by_sym
        self.calls: list[dict] = []

    def run(self, payload: dict) -> WorkerResult:
        self.calls.append(payload)
        sym = payload["sym"]
        if sym not in self.by_sym:
            raise AssertionError(
                f"ScriptedWorker got unscripted sym {sym!r}; "
                f"known: {sorted(self.by_sym)}"
            )
        return self.by_sym[sym]


class ModeAwareWorker:
    """
    A different scripted result per payload['mode']. What ScriptedWorker
    (keyed by sym) cannot do: the write call and its semantic-review call
    share the same `sym`, so they need to be told apart by mode instead.
    """

    def __init__(self, transform: str | None = None, query: str | None = None,
                review_verdict: str = "pass", review_why: str | None = None,
                review_ok: bool = True, review_error: str | None = None) -> None:
        self.calls: list[dict] = []
        self.transform, self.query = transform, query
        self.review_verdict, self.review_why = review_verdict, review_why
        self.review_ok, self.review_error = review_ok, review_error

    def run(self, payload: dict) -> WorkerResult:
        self.calls.append(payload)
        mode = payload.get("mode", "transform")
        if mode == "review":
            if not self.review_ok:
                return error_result(self.review_error or "review failed")
            return ok_result(self.review_verdict, why=self.review_why,
                             prompt_ver="reviewver")
        if mode == "query":
            return ok_result(self.query, prompt_ver="queryver")
        return ok_result(self.transform, prompt_ver="transformver")


class NeverCalledWorker:
    """Fails the test immediately if the engine ever reaches the worker."""

    def run(self, payload: dict) -> WorkerResult:  # pragma: no cover
        raise AssertionError(f"worker.run() must not be called, got {payload!r}")


class EngineTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = make_git_repo(Path(self._tmp.name))
        self.php = PhpAdapter()

    def tearDown(self):
        self._tmp.cleanup()

    def make_engine(self, worker, **kwargs) -> Engine:
        db_path = Path(self._tmp.name) / "log.sqlite3"
        kwargs.setdefault("entropy_scan", False)
        return Engine(worker=worker, db_path=db_path, **kwargs)


THREE_METHOD_PHP = b"""<?php

class Widget
{
    public function methodOne(): int
    {
        return 1;
    }

    public function methodTwo(): int
    {
        return 2;
    }

    public function methodThree(): int
    {
        return 3;
    }
}
"""

SECRET_METHOD_PHP = b"""<?php

class Config
{
    public function methodOne(): int
    {
        return 1;
    }

    public function withSecret(): string
    {
        return "AKIAABCDEFGHIJKLMNOP";
    }
}
"""

PRIVATE_KEY_METHOD_PHP = b"""<?php

class Config
{
    public function methodOne(): int
    {
        return 1;
    }

    public function withPrivateKey(): string
    {
        // A header with no END marker: the key's extent is unknown, so
        // Heimdall cannot redact it and must block. A complete PEM block
        // is redacted whole since B2.
        return "-----BEGIN PRIVATE KEY-----\\nMIIBVQIBADANBgkqhkiG";
    }
}
"""


class _FailingWorker:
    def run(self, payload: dict) -> WorkerResult:
        return error_result("the model timed out")


# ===================================================================== #
#  1. describe_symbol
# ===================================================================== #

@requires_php
@requires_git
class DescribeSymbolTest(EngineTestBase):
    def test_success_returns_the_workers_answer_with_no_patch_id(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = FixedWorker("Returns the constant 1.")
        engine = self.make_engine(worker)

        outcome = engine.describe_symbol(
            str(self.repo / "widget.php"), "Widget::methodOne")

        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual("Returns the constant 1.", outcome.message)
        self.assertIsNone(outcome.patch_id)
        engine.close()

    def test_the_payload_carries_query_mode_and_the_symbol_body(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = FixedWorker("a description")
        engine = self.make_engine(worker)

        engine.describe_symbol(str(self.repo / "widget.php"),
                               "Widget::methodOne", question="what returns?")

        self.assertEqual(1, len(worker.calls))
        payload = worker.calls[0]
        self.assertEqual("query", payload["mode"])
        self.assertEqual("what returns?", payload["intent"])
        self.assertIn("return 1", payload["src"])
        engine.close()

    def test_a_missing_file_is_refused_before_any_call(self):
        engine = self.make_engine(NeverCalledWorker())
        outcome = engine.describe_symbol("/no/such/file.php", "f")
        self.assertFalse(outcome.ok)
        self.assertEqual("input", outcome.gate)
        engine.close()

    def test_an_unknown_symbol_is_refused_before_any_call(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        engine = self.make_engine(NeverCalledWorker())
        outcome = engine.describe_symbol(
            str(self.repo / "widget.php"), "Widget::nope")
        self.assertFalse(outcome.ok)
        self.assertEqual("resolve", outcome.gate)
        engine.close()

    def test_a_redactable_secret_is_sent_as_a_placeholder_not_refused(self):
        commit_file(self.repo, "config.php", SECRET_METHOD_PHP)
        worker = FixedWorker("reads a key")
        engine = self.make_engine(worker, entropy_scan=False)
        outcome = engine.describe_symbol(
            str(self.repo / "config.php"), "Config::withSecret")
        self.assertTrue(outcome.ok, outcome.message)
        payload = worker.calls[0]
        self.assertIn("__BIFROST_SECRET_0__", payload["src"])
        self.assertNotIn("AKIAABCDEFGHIJKLMNOP", payload["src"])
        engine.close()

    def test_an_unredactable_secret_still_blocks(self):
        commit_file(self.repo, "config.php", PRIVATE_KEY_METHOD_PHP)
        engine = self.make_engine(NeverCalledWorker(), entropy_scan=False)
        outcome = engine.describe_symbol(
            str(self.repo / "config.php"), "Config::withPrivateKey")
        self.assertFalse(outcome.ok)
        self.assertEqual("heimdall", outcome.gate)
        engine.close()

    def test_the_answer_keeps_the_placeholder_and_never_the_secret(self):
        commit_file(self.repo, "config.php", SECRET_METHOD_PHP)
        worker = FixedWorker("The value is __BIFROST_SECRET_0__.")
        engine = self.make_engine(worker, entropy_scan=False)
        outcome = engine.describe_symbol(
            str(self.repo / "config.php"), "Config::withSecret")
        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn("__BIFROST_SECRET_0__", outcome.message)
        self.assertNotIn("AKIAABCDEFGHIJKLMNOP", outcome.message)
        engine.close()

    def test_a_redaction_is_recorded_in_the_log(self):
        commit_file(self.repo, "config.php", SECRET_METHOD_PHP)
        worker = FixedWorker("reads a key")
        engine = self.make_engine(worker, entropy_scan=False)
        engine.describe_symbol(str(self.repo / "config.php"), "Config::withSecret")
        rows = engine.log.by_file(str((self.repo / "config.php").resolve()))
        self.assertEqual(1, len(rows))
        self.assertIn("redacted", rows[0]["override"])
        engine.close()

    def test_redact_secrets_false_restores_the_blocking_posture(self):
        commit_file(self.repo, "config.php", SECRET_METHOD_PHP)
        engine = self.make_engine(NeverCalledWorker(), entropy_scan=False,
                                  redact_secrets=False)
        outcome = engine.describe_symbol(
            str(self.repo / "config.php"), "Config::withSecret")
        self.assertFalse(outcome.ok)
        self.assertEqual("heimdall", outcome.gate)
        engine.close()

    def test_allow_secrets_overrides_the_block(self):
        commit_file(self.repo, "config.php", SECRET_METHOD_PHP)
        worker = FixedWorker("reads an AWS key")
        engine = self.make_engine(worker, entropy_scan=False)
        outcome = engine.describe_symbol(
            str(self.repo / "config.php"), "Config::withSecret",
            allow_secrets=True)
        self.assertTrue(outcome.ok, outcome.message)
        engine.close()

    def test_a_worker_failure_is_reported_not_written_anywhere(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        engine = self.make_engine(_FailingWorker())
        outcome = engine.describe_symbol(
            str(self.repo / "widget.php"), "Widget::methodOne")
        self.assertFalse(outcome.ok)
        self.assertEqual("worker", outcome.gate)
        engine.close()

    def test_the_answer_and_prompt_ver_are_logged(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = FixedWorker("a logged description", prompt_ver="v-desc")
        engine = self.make_engine(worker)

        engine.describe_symbol(str(self.repo / "widget.php"),
                               "Widget::methodOne")

        rows = engine.log.by_file(str((self.repo / "widget.php").resolve()))
        self.assertEqual(1, len(rows))
        self.assertEqual("describe_symbol", rows[0]["op"])
        self.assertEqual("ok", rows[0]["estat"])
        self.assertEqual("a logged description", rows[0]["rationale"])
        self.assertEqual("v-desc", rows[0]["prompt_ver"])
        engine.close()


# ===================================================================== #
#  2. summarise_file
# ===================================================================== #

@requires_php
@requires_git
class SummariseFileTest(EngineTestBase):
    def test_success_returns_the_workers_answer(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = FixedWorker("A widget with three trivial getters.")
        engine = self.make_engine(worker)

        outcome = engine.summarise_file(str(self.repo / "widget.php"))

        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual("A widget with three trivial getters.",
                         outcome.message)
        self.assertIsNone(outcome.patch_id)
        engine.close()

    def test_the_payload_carries_the_whole_file(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = FixedWorker("a summary")
        engine = self.make_engine(worker)

        engine.summarise_file(str(self.repo / "widget.php"))

        payload = worker.calls[0]
        self.assertEqual("query", payload["mode"])
        self.assertIn("methodOne", payload["src"])
        self.assertIn("methodThree", payload["src"])
        engine.close()

    def test_a_missing_file_is_refused_before_any_call(self):
        engine = self.make_engine(NeverCalledWorker())
        outcome = engine.summarise_file("/no/such/file.php")
        self.assertFalse(outcome.ok)
        self.assertEqual("input", outcome.gate)
        engine.close()

    def test_a_redactable_secret_anywhere_in_the_file_is_sent_as_a_placeholder(self):
        commit_file(self.repo, "config.php", SECRET_METHOD_PHP)
        worker = FixedWorker("a summary")
        engine = self.make_engine(worker, entropy_scan=False)
        outcome = engine.summarise_file(str(self.repo / "config.php"))
        self.assertTrue(outcome.ok, outcome.message)
        payload = worker.calls[0]
        self.assertIn("__BIFROST_SECRET_0__", payload["src"])
        self.assertNotIn("AKIAABCDEFGHIJKLMNOP", payload["src"])
        engine.close()

    def test_an_unredactable_secret_anywhere_in_the_file_still_blocks(self):
        commit_file(self.repo, "config.php", PRIVATE_KEY_METHOD_PHP)
        engine = self.make_engine(NeverCalledWorker(), entropy_scan=False)
        outcome = engine.summarise_file(str(self.repo / "config.php"))
        self.assertFalse(outcome.ok)
        self.assertEqual("heimdall", outcome.gate)
        engine.close()


# ===================================================================== #
#  3. classify_symbols
# ===================================================================== #

@requires_php
@requires_git
class ClassifySymbolsTest(EngineTestBase):
    def test_by_default_only_leaf_symbols_are_classified(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ScriptedWorker({
            "Widget::methodOne": ok_result("yes, returns a literal"),
            "Widget::methodTwo": ok_result("no, unrelated"),
            "Widget::methodThree": ok_result("no, unrelated"),
        })
        engine = self.make_engine(worker)

        outcome = engine.classify_symbols(
            str(self.repo / "widget.php"), "does it return exactly 1?")

        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn("Widget::methodOne", outcome.message)
        self.assertNotIn("Widget::methodTwo", outcome.message)
        # The class itself is a container, never sent to the worker.
        self.assertNotIn("Widget", [c["sym"] for c in worker.calls])
        engine.close()

    def test_symbol_names_restricts_the_candidate_set(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ScriptedWorker({
            "Widget::methodTwo": ok_result("yes"),
        })
        engine = self.make_engine(worker)

        outcome = engine.classify_symbols(
            str(self.repo / "widget.php"), "anything",
            symbol_names=["methodTwo"])

        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(1, len(worker.calls))
        self.assertIn("Widget::methodTwo", outcome.message)
        engine.close()

    def test_an_empty_candidate_set_is_refused_before_any_call(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        engine = self.make_engine(NeverCalledWorker())
        outcome = engine.classify_symbols(
            str(self.repo / "widget.php"), "anything",
            symbol_names=["doesNotExist"])
        self.assertFalse(outcome.ok)
        self.assertEqual("input", outcome.gate)
        engine.close()

    def test_a_redactable_secret_no_longer_removes_a_symbol_from_the_batch(self):
        commit_file(self.repo, "config.php", SECRET_METHOD_PHP)
        worker = ScriptedWorker({
            "Config::methodOne": ok_result("no"),
            "Config::withSecret": ok_result("yes"),
        })
        engine = self.make_engine(worker, entropy_scan=False)

        outcome = engine.classify_symbols(
            str(self.repo / "config.php"), "reads a credential?")

        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn("Config::methodOne", [c["sym"] for c in worker.calls])
        self.assertIn("Config::withSecret", [c["sym"] for c in worker.calls])
        engine.close()

    def test_an_unredactable_secret_in_one_symbol_does_not_block_the_others(self):
        commit_file(self.repo, "config.php", PRIVATE_KEY_METHOD_PHP)
        worker = ScriptedWorker({
            "Config::methodOne": ok_result("no"),
        })
        engine = self.make_engine(worker, entropy_scan=False)

        outcome = engine.classify_symbols(
            str(self.repo / "config.php"), "reads a credential?")

        self.assertFalse(outcome.ok)  # one symbol could not be classified
        self.assertEqual("classify", outcome.gate)
        self.assertIn("Config::methodOne", [c["sym"] for c in worker.calls])
        self.assertNotIn("Config::withPrivateKey",
                         [c["sym"] for c in worker.calls])
        engine.close()

    def test_a_worker_failure_is_logged_as_a_rejection_not_only_reported(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ScriptedWorker({
            "Widget::methodOne": ok_result("yes"),
            "Widget::methodTwo": error_result("the model timed out"),
            "Widget::methodThree": ok_result("no"),
        })
        engine = self.make_engine(worker)

        engine.classify_symbols(
            str(self.repo / "widget.php"), "anything")

        rows = engine.log.by_file(str((self.repo / "widget.php").resolve()))
        failed = [r for r in rows if r["simbol"] == "Widget::methodTwo"]
        self.assertEqual(1, len(failed))
        self.assertEqual("error", failed[0]["estat"])
        self.assertEqual("worker", failed[0]["porta"])
        engine.close()

    def test_a_heimdall_block_is_logged_with_the_gate_that_caused_it(self):
        commit_file(self.repo, "config.php", PRIVATE_KEY_METHOD_PHP)
        worker = ScriptedWorker({
            "Config::methodOne": ok_result("no"),
        })
        engine = self.make_engine(worker, entropy_scan=False)

        engine.classify_symbols(
            str(self.repo / "config.php"), "reads a credential?")

        rows = engine.log.by_file(str((self.repo / "config.php").resolve()))
        blocked = [r for r in rows if r["simbol"] == "Config::withPrivateKey"]
        self.assertEqual(1, len(blocked))
        self.assertEqual("rebutjat", blocked[0]["estat"])
        self.assertEqual("heimdall", blocked[0]["porta"])
        engine.close()

    def test_the_logged_rejection_never_contains_the_secret_itself(self):
        commit_file(self.repo, "config.php", PRIVATE_KEY_METHOD_PHP)
        worker = ScriptedWorker({
            "Config::methodOne": ok_result("no"),
        })
        engine = self.make_engine(worker, entropy_scan=False)

        engine.classify_symbols(
            str(self.repo / "config.php"), "reads a credential?")

        rows = engine.log.by_file(str((self.repo / "config.php").resolve()))
        blocked = [r for r in rows if r["simbol"] == "Config::withPrivateKey"]
        self.assertEqual(1, len(blocked))
        self.assertIn("private-key", blocked[0]["rationale"])
        self.assertNotIn("BEGIN PRIVATE KEY", blocked[0]["rationale"])
        engine.close()

    def test_a_failed_call_still_spends_its_budget(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ScriptedWorker({
            "Widget::methodOne": ok_result("yes"),
            "Widget::methodTwo": error_result("the model timed out"),
            "Widget::methodThree": ok_result("no"),
        })
        engine = self.make_engine(worker)

        engine.classify_symbols(str(self.repo / "widget.php"), "anything")

        self.assertEqual(3, engine.budget.calls)
        engine.close()

    def test_the_gate_report_counts_this_tools_rejections(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ScriptedWorker({
            "Widget::methodOne": ok_result("yes"),
            "Widget::methodTwo": error_result("the model timed out"),
            "Widget::methodThree": ok_result("no"),
        })
        engine = self.make_engine(worker)

        engine.classify_symbols(str(self.repo / "widget.php"), "anything")
        report = engine.status().message

        self.assertIn("worker", report)
        engine.close()

    def test_a_batch_that_would_exceed_the_call_limit_is_refused(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        engine = self.make_engine(NeverCalledWorker(),
                                  budget=Budget(max_calls=2))
        outcome = engine.classify_symbols(
            str(self.repo / "widget.php"), "anything")
        self.assertFalse(outcome.ok)
        self.assertEqual("budget", outcome.gate)
        engine.close()

    def test_matches_and_prompt_ver_are_logged_per_symbol(self):
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ScriptedWorker({
            "Widget::methodOne": ok_result("yes", prompt_ver="v-cls"),
            "Widget::methodTwo": ok_result("no", prompt_ver="v-cls"),
            "Widget::methodThree": ok_result("no", prompt_ver="v-cls"),
        })
        engine = self.make_engine(worker)

        engine.classify_symbols(str(self.repo / "widget.php"), "anything")

        rows = engine.log.by_file(str((self.repo / "widget.php").resolve()))
        self.assertEqual(3, len(rows))
        self.assertTrue(all(r["op"] == "classify_symbols" for r in rows))
        self.assertTrue(all(r["prompt_ver"] == "v-cls" for r in rows))
        engine.close()

    def test_byte_counts_are_logged_so_registre_py_can_measure_it(self):
        """calibratge/registre.py's saving() does `src_b + out_b`; a row
        with either left NULL crashed the whole report the first time this
        tool logged one, since sqlite hands back None, not 0, for a column
        that exists but was never set on that row."""
        commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ScriptedWorker({
            "Widget::methodOne": ok_result("yes"),
            "Widget::methodTwo": ok_result("no"),
            "Widget::methodThree": ok_result("no"),
        })
        engine = self.make_engine(worker)

        engine.classify_symbols(str(self.repo / "widget.php"), "anything")

        rows = engine.log.by_file(str((self.repo / "widget.php").resolve()))
        self.assertEqual(3, len(rows))
        for row in rows:
            self.assertIsNotNone(row["src_b"])
            self.assertIsNotNone(row["out_b"])
            self.assertGreater(row["src_b"], 0)
        engine.close()


# ===================================================================== #
#  4. semantic_review (gate 3, worker-judged)
# ===================================================================== #

@requires_php
@requires_git
class SemanticReviewTest(EngineTestBase):
    def test_a_pass_verdict_lets_the_write_through(self):
        path = commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ModeAwareWorker(
            transform="public function methodOne(): int\n{\n    return 11;\n}",
            review_verdict="pass")
        engine = self.make_engine(worker, semantic_review=True)

        outcome = engine.fix_symbol(str(path), "Widget::methodOne", "bump it")

        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn(b"return 11", path.read_bytes())
        engine.close()

    def test_the_review_calls_own_cost_is_logged_not_just_the_writes(self):
        """The review call used to spend budget and call the worker with no logged row at all, so status/registre.py's token totals silently excluded it whenever semantic_review was on."""
        path = commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ModeAwareWorker(transform="public function methodOne(): int\n{\n    return 11;\n}", review_verdict="pass")
        engine = self.make_engine(worker, semantic_review=True)
        engine.fix_symbol(str(path), "Widget::methodOne", "bump it")
        rows = engine.log.by_file(str(path.resolve()))
        review_rows = [r for r in rows if r["op"] == "review"]
        self.assertEqual(1, len(review_rows), "the review call must be logged as its own row")
        self.assertEqual("ok", review_rows[0]["estat"])
        self.assertEqual(str(path.resolve()), review_rows[0]["fitxer"])
        self.assertIsNotNone(review_rows[0]["tin"])
        engine.close()

    def test_a_fail_verdict_rejects_the_write_and_leaves_the_file_alone(self):
        path = commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        original = path.read_bytes()
        worker = ModeAwareWorker(
            transform="public function methodOne(): int\n{\n    return 1;\n}",
            review_verdict="fail", review_why="dropped the validation branch")
        engine = self.make_engine(worker, semantic_review=True)

        outcome = engine.fix_symbol(str(path), "Widget::methodOne", "bump it")

        self.assertFalse(outcome.ok)
        self.assertEqual("semantic_review", outcome.gate)
        self.assertIn("dropped the validation branch", outcome.message)
        self.assertEqual(original, path.read_bytes())
        engine.close()

    def test_a_broken_review_call_fails_closed(self):
        path = commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        original = path.read_bytes()
        worker = ModeAwareWorker(
            transform="public function methodOne(): int\n{\n    return 1;\n}",
            review_ok=False, review_error="HTTP 500")
        engine = self.make_engine(worker, semantic_review=True)

        outcome = engine.fix_symbol(str(path), "Widget::methodOne", "bump it")

        self.assertFalse(outcome.ok)
        self.assertEqual("semantic_review", outcome.gate)
        self.assertIn("HTTP 500", outcome.message)
        self.assertEqual(original, path.read_bytes())
        engine.close()

    def test_off_by_default_the_review_call_never_happens(self):
        path = commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ModeAwareWorker(
            transform="public function methodOne(): int\n{\n    return 1;\n}",
            review_ok=False)  # would fail the write if ever called
        engine = self.make_engine(worker)  # semantic_review defaults False

        outcome = engine.fix_symbol(str(path), "Widget::methodOne", "bump it")

        self.assertTrue(outcome.ok, outcome.message)
        self.assertTrue(all(c.get("mode") != "review" for c in worker.calls))
        engine.close()

    def test_the_logged_prompt_ver_is_the_writes_not_the_reviewers(self):
        path = commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ModeAwareWorker(
            transform="public function methodOne(): int\n{\n    return 1;\n}",
            review_verdict="pass")
        engine = self.make_engine(worker, semantic_review=True)

        engine.fix_symbol(str(path), "Widget::methodOne", "bump it")

        rows = engine.log.by_file(str(path.resolve()))
        self.assertEqual(2, len(rows))
        by_op = {r["op"]: r["prompt_ver"] for r in rows}
        self.assertEqual("transformver", by_op["fix_symbol"])
        self.assertEqual("reviewver", by_op["review"])
        engine.close()

    def test_a_secret_is_never_sent_raw_to_the_review_call(self):
        path = commit_file(self.repo, "widget.php", b"<?php\nclass Widget {\n    public function methodOne()\n    {\n        $apiKey = \"AKIAIOSFODNN7EXAMPLE\";\n        return 1;\n    }\n}\n")
        worker = ModeAwareWorker(transform="public function methodOne()\n{\n    $apiKey = \"__BIFROST_SECRET_0__\";\n    return 2;\n}", review_verdict="pass")
        engine = self.make_engine(worker, semantic_review=True)
        outcome = engine.fix_symbol(str(path), "Widget::methodOne", "bump it")
        self.assertTrue(outcome.ok, outcome.message)
        review_calls = [c for c in worker.calls if c.get("mode") == "review"]
        self.assertEqual(1, len(review_calls))
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", review_calls[0]["before"])
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", review_calls[0]["after"])
        engine.close()

    def test_budget_exhaustion_before_the_review_call_is_reported(self):
        path = commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ModeAwareWorker(
            transform="public function methodOne(): int\n{\n    return 1;\n}",
            review_verdict="pass")
        engine = self.make_engine(worker, semantic_review=True,
                                  budget=Budget(max_calls=1))

        outcome = engine.fix_symbol(str(path), "Widget::methodOne", "bump it")

        self.assertFalse(outcome.ok)
        self.assertEqual("budget", outcome.gate)
        engine.close()

    def test_the_fix_symbols_batch_path_is_reviewed_too(self):
        path = commit_file(self.repo, "widget.php", THREE_METHOD_PHP)
        worker = ModeAwareWorker(
            transform="public function methodOne(): int\n{\n    return 1;\n}",
            review_verdict="fail", review_why="lost a branch")
        engine = self.make_engine(worker, semantic_review=True)

        outcome = engine.fix_symbols(
            [{"file_path": str(path), "symbol_name": "Widget::methodOne"}],
            instruction="bump it")

        self.assertFalse(outcome.ok)
        self.assertIn("lost a branch", outcome.message)
        engine.close()


class BudgetCeilingTests(unittest.TestCase):
    """
    A ceiling of 0 means no ceiling.

    The budget is per-Engine and deliberately not persisted, so a long-lived
    server that trips it can only be freed by a restart. Zero — rather than
    None — because this is configured from the environment, where every value
    arrives as a string and "0" is the obvious way to write "off", and because
    it keeps the field an `int` so nothing downstream handles a None.
    """

    def test_zero_calls_means_no_call_ceiling(self):
        b = Budget(max_calls=0, max_tokens=100)
        b.calls = 10_000
        b.check()  # must not raise

    def test_zero_tokens_means_no_token_ceiling(self):
        b = Budget(max_calls=100, max_tokens=0)
        b.tokens_in = 9_000_000
        b.check()  # must not raise

    def test_the_two_ceilings_are_independent(self):
        """Lifting one must not lift the other — that would turn a request to
        stop counting calls into an unlimited bill."""
        b = Budget(max_calls=0, max_tokens=100)
        b.calls = 10_000
        b.tokens_in = 200
        with self.assertRaises(BudgetExceeded):
            b.check()

        b2 = Budget(max_calls=2, max_tokens=0)
        b2.calls = 5
        b2.tokens_in = 9_000_000
        with self.assertRaises(BudgetExceeded):
            b2.check()

    def test_defaults_are_unchanged(self):
        """The ceiling is opt-out, not opt-in: an installation that configures
        nothing keeps the protection it always had."""
        b = Budget()
        self.assertEqual(200, b.max_calls)
        self.assertEqual(400_000, b.max_tokens)
        b.calls = 200
        with self.assertRaises(BudgetExceeded):
            b.check()

    def test_summary_says_no_limit_rather_than_a_zero_denominator(self):
        """"165/0 calls" would read as a budget already blown rather than one
        deliberately removed."""
        b = Budget(max_calls=0, max_tokens=0)
        b.calls = 165
        b.tokens_in = 1234
        text = b.summary()
        self.assertIn("165 calls (no limit)", text)
        self.assertIn("1,234 tokens (no limit)", text)
        self.assertNotIn("/0", text)

    def test_counters_keep_running_when_a_ceiling_is_lifted(self):
        """Turning the ceiling off stops the refusal, not the measurement —
        `status` still reports what was spent."""
        b = Budget(max_calls=0, max_tokens=0)
        b.spend(10, 5)
        b.spend(20, 5)
        self.assertEqual(2, b.calls)
        self.assertEqual(30, b.tokens_in)
        self.assertEqual(10, b.tokens_out)


class LimitEnvTests(unittest.TestCase):
    """`server._limit`, which turns the ceiling from a code change into a
    configuration change in `.mcp.json`'s existing `env` block."""

    def setUp(self):
        self._saved = os.environ.get("BIFROST_MAX_CALLS")
        os.environ.pop("BIFROST_MAX_CALLS", None)

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("BIFROST_MAX_CALLS", None)
        else:
            os.environ["BIFROST_MAX_CALLS"] = self._saved

    def _limit(self, raw):
        from mcp_bifrost import server
        if raw is not None:
            os.environ["BIFROST_MAX_CALLS"] = raw
        return server._limit("BIFROST_MAX_CALLS", 200)

    def test_unset_uses_the_default(self):
        self.assertEqual(200, self._limit(None))

    def test_empty_uses_the_default(self):
        self.assertEqual(200, self._limit(""))

    def test_zero_is_read_as_zero_not_as_absent(self):
        """The bug this guards: treating "0" as falsy and falling back to the
        default would silently reinstate the ceiling someone just removed."""
        self.assertEqual(0, self._limit("0"))

    def test_an_integer_is_read(self):
        self.assertEqual(999, self._limit("999"))

    def test_surrounding_whitespace_is_tolerated(self):
        self.assertEqual(42, self._limit("  42 "))

    def test_a_negative_is_clamped_to_zero(self):
        """"Less than none" has no sensible reading, and refusing to start
        over it would be worse than doing the obvious thing."""
        self.assertEqual(0, self._limit("-5"))

    def test_an_unparseable_value_warns_and_falls_back(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            value = self._limit("abc")
        self.assertEqual(200, value)
        self.assertIn("BIFROST_MAX_CALLS", err.getvalue())


if __name__ == "__main__":
    unittest.main()
