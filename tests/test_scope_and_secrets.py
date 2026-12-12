"""
B4, C1 and C2 of brainstorm/security-reliability-review.md.

B4  Vör (the training-data recorder) must never store an unredacted secret,
    on the normal path, on the `allow_secrets` override path, or when the
    secret is in the instruction rather than the code.
C1  `fix_symbols` has the same gates as `fix_symbol`: the callee gate, the
    Heimdall scan even with redaction off, per-target override recorded, and
    pre-write rejections left as log rows.
C2  Every path an entry point accepts must resolve (symlinks and `..`
    followed) inside the project root, or the call is refused with the
    `scope` gate before anything is read or sent.

Every test here has to be able to fail: each one was run against the code
before the fix and watched to fail for the reason it states.
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import mcp_bifrost.vor as vor  # noqa: E402
from mcp_bifrost.engine import Engine  # noqa: E402
from mcp_bifrost.worker import WorkerResult  # noqa: E402
from tests.support import requires_git  # noqa: E402

KEY = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jL5"
assert re.fullmatch(r"ghp_[0-9A-Za-z]{36}", KEY)

# Matches a Heimdall pattern that is detectable but NOT redactable: the
# marker is not the credential, so substitution cannot remove it.
UNREDACTABLE = '{"type": "service_account"}'

SOURCE = (
    "def connect():\n"
    f"    token = \"{KEY}\"\n"
    "    return token\n"
    "\n"
    "\n"
    "def plain():\n"
    "    return 1\n"
)
MADE = "def made():\n    return 1\n"
CLEAN = "def plain():\n    return 1\n\n\ndef other():\n    return 2\n"


def result(out, ok=True, error=None, why="stub"):
    return WorkerResult(ok=ok, out=out, why=why, diff_stat="+0/-0",
                        error=error, ms=1, tokens_in=5, tokens_out=5,
                        cache_hit=0, request_bytes=0, response_bytes=0)


class ScriptedWorker:
    """Answers with `fn(payload)`; records every payload it was sent."""

    def __init__(self, fn=None):
        self.fn = fn or (lambda p: p["src"])
        self.payloads: list[dict] = []

    def run(self, payload):
        self.payloads.append(payload)
        out = self.fn(payload)
        if isinstance(out, WorkerResult):
            return out
        return result(out)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True)


@requires_git
class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # resolve(): on macOS /tmp is itself a symlink, and these tests are
        # about what a symlink does.
        self.tmp = Path(self._tmp.name).resolve()
        self.repo = self.tmp / "project"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "T")
        self.outside = self.tmp / "elsewhere"
        self.outside.mkdir()
        self.db = self.tmp / "log.db"

    def put(self, directory: Path, name: str, text: str) -> Path:
        p = directory / name
        p.write_text(text, encoding="utf-8")
        return p

    def committed(self, name: str, text: str) -> Path:
        p = self.put(self.repo, name, text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", f"add {name}")
        return p

    def engine(self, worker, **kw) -> Engine:
        kw.setdefault("entropy_scan", False)
        kw.setdefault("root", self.repo)
        e = Engine(worker=worker, db_path=self.db, **kw)
        self.addCleanup(e.close)
        return e

    def log_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM patches")]
        finally:
            conn.close()

    def log_text(self) -> str:
        return repr(self.log_rows())


# =================================================================== B4

class VorBase(Base):
    def setUp(self):
        super().setUp()
        self._orig = (vor.CONSENT_PATH, vor.DB_PATH)
        vor.CONSENT_PATH = self.tmp / "vor-consent.json"
        vor.DB_PATH = self.tmp / "vor.db"
        vor.write_consent(vor.CONSENT_PATH, project="t", store="local",
                          central_url=None, explanation="t")
        self.addCleanup(self._restore)

    def _restore(self):
        vor.CONSENT_PATH, vor.DB_PATH = self._orig

    def vor_dump(self) -> str:
        if not vor.DB_PATH.exists():
            return ""
        conn = sqlite3.connect(vor.DB_PATH)
        try:
            return "\n".join(conn.iterdump())
        finally:
            conn.close()

    def vor_rows(self) -> int:
        if not vor.DB_PATH.exists():
            return 0
        conn = sqlite3.connect(vor.DB_PATH)
        try:
            return conn.execute("SELECT COUNT(*) FROM interactions").fetchone()[0]
        finally:
            conn.close()


class VorNeverStoresASecretTest(VorBase):
    def test_a_key_in_the_code_is_not_recorded_on_the_normal_path(self):
        target = self.committed("m.py", SOURCE)
        eng = self.engine(ScriptedWorker())
        out = eng.fix_symbol(str(target), "connect", "add a docstring")
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.vor_rows(), 1, "the call must be recorded at all")
        self.assertNotIn(KEY, self.vor_dump())

    def test_a_key_in_the_code_is_not_recorded_with_allow_secrets(self):
        target = self.committed("m.py", SOURCE)
        worker = ScriptedWorker()
        eng = self.engine(worker)
        out = eng.fix_symbol(str(target), "connect", "add a docstring",
                             allow_secrets=True)
        self.assertTrue(out.ok, out.message)
        # The override really did send it in clear...
        self.assertIn(KEY, worker.payloads[0]["src"])
        # ...and Vör still recorded the call, with a placeholder instead.
        self.assertEqual(self.vor_rows(), 1)
        self.assertNotIn(KEY, self.vor_dump())
        self.assertIn("__BIFROST_SECRET_", self.vor_dump())

    def test_an_unredactable_span_under_allow_secrets_skips_recording(self):
        src = f"def connect():\n    cfg = '{UNREDACTABLE}'\n    return cfg\n"
        target = self.committed("m.py", src)
        eng = self.engine(ScriptedWorker())
        out = eng.fix_symbol(str(target), "connect", "add a docstring",
                             allow_secrets=True)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.vor_rows(), 0)
        self.assertNotIn("service_account", self.vor_dump())

    def test_a_secret_the_worker_echoes_back_is_not_recorded(self):
        # The worker was handed the key in clear (override); whatever it says
        # back is recorded too, and may repeat it.
        target = self.committed("m.py", SOURCE)
        eng = self.engine(ScriptedWorker())  # echoes src, key included
        out = eng.fix_symbol(str(target), "connect", "tidy", allow_secrets=True)
        self.assertTrue(out.ok, out.message)
        conn = sqlite3.connect(vor.DB_PATH)
        responses = [r[0] for r in conn.execute("SELECT response FROM interactions")]
        conn.close()
        self.assertTrue(responses and all(r is not None for r in responses))
        self.assertFalse(any(KEY in r for r in responses))

    def test_a_key_in_a_read_only_call_is_not_recorded(self):
        target = self.committed("m.py", SOURCE)
        eng = self.engine(ScriptedWorker(lambda p: "it connects"))
        out = eng.describe_symbol(str(target), "connect", allow_secrets=True)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.vor_rows(), 1)
        self.assertNotIn(KEY, self.vor_dump())


class InstructionIsScannedTest(VorBase):
    def test_a_key_in_the_instruction_is_redacted_before_it_is_sent(self):
        target = self.committed("m.py", CLEAN)
        worker = ScriptedWorker()
        eng = self.engine(worker)
        out = eng.fix_symbol(str(target), "plain", f"return {KEY} instead")
        self.assertTrue(out.ok, out.message)
        self.assertNotIn(KEY, worker.payloads[0]["intent"])
        self.assertIn("__BIFROST_SECRET_", worker.payloads[0]["intent"])

    def test_a_key_in_the_instruction_never_reaches_vor_or_the_patch_log(self):
        target = self.committed("m.py", CLEAN)
        eng = self.engine(ScriptedWorker())
        out = eng.fix_symbol(str(target), "plain", f"return {KEY} instead")
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.vor_rows(), 1)
        self.assertNotIn(KEY, self.vor_dump())
        self.assertNotIn(KEY, self.log_text())

    def test_with_allow_secrets_the_instruction_is_sent_but_not_recorded(self):
        target = self.committed("m.py", CLEAN)
        worker = ScriptedWorker()
        eng = self.engine(worker)
        out = eng.fix_symbol(str(target), "plain", f"return {KEY} instead",
                             allow_secrets=True)
        self.assertTrue(out.ok, out.message)
        self.assertIn(KEY, worker.payloads[0]["intent"])
        self.assertNotIn(KEY, self.vor_dump())
        self.assertNotIn(KEY, self.log_text())
        self.assertIn("overridden", self.log_rows()[-1]["override"])

    def test_a_secret_the_worker_echoes_from_the_instruction_is_restored(self):
        target = self.committed("m.py", CLEAN)

        def worker_fn(p):
            m = re.search(r"__BIFROST_SECRET_\d+__", p["intent"])
            token = m.group(0) if m else "NO-PLACEHOLDER-IN-INTENT"
            return f"def plain():\n    return \"{token}\""

        eng = self.engine(ScriptedWorker(worker_fn))
        out = eng.fix_symbol(str(target), "plain", f"return {KEY} instead")
        self.assertTrue(out.ok, out.message)
        self.assertIn(KEY, target.read_text())
        self.assertNotIn(KEY, self.vor_dump())

    def test_a_worker_that_ignores_the_instruction_secret_is_not_an_error(self):
        target = self.committed("m.py", CLEAN)
        eng = self.engine(ScriptedWorker())
        out = eng.fix_symbol(str(target), "plain", f"be careful, {KEY} is live")
        self.assertTrue(out.ok, out.message)
        self.assertNotIn("__BIFROST_SECRET_", target.read_text())

    def test_an_unredactable_secret_in_the_instruction_blocks(self):
        target = self.committed("m.py", CLEAN)
        worker = ScriptedWorker()
        eng = self.engine(worker)
        out = eng.fix_symbol(str(target), "plain", f"use {UNREDACTABLE}")
        self.assertFalse(out.ok)
        self.assertEqual(out.gate, "heimdall")
        self.assertEqual(worker.payloads, [])
        self.assertNotIn("service_account", self.log_text())

    def test_allow_secrets_overrides_an_unredactable_instruction_but_vor_skips(self):
        target = self.committed("m.py", CLEAN)
        worker = ScriptedWorker()
        eng = self.engine(worker)
        out = eng.fix_symbol(str(target), "plain", f"use {UNREDACTABLE}",
                             allow_secrets=True)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(len(worker.payloads), 1)
        self.assertEqual(self.vor_rows(), 0)
        self.assertNotIn("service_account", self.log_text())

    def test_a_key_in_a_read_only_question_is_redacted_and_not_recorded(self):
        target = self.committed("m.py", CLEAN)
        worker = ScriptedWorker(lambda p: "fine")
        eng = self.engine(worker)
        out = eng.describe_symbol(str(target), "plain", f"is {KEY} used here?")
        self.assertTrue(out.ok, out.message)
        self.assertNotIn(KEY, worker.payloads[0]["intent"])
        self.assertNotIn(KEY, self.vor_dump())
        self.assertNotIn(KEY, self.log_text())

    def test_a_key_in_a_create_file_instruction_blocks(self):
        worker = ScriptedWorker(lambda p: MADE)
        eng = self.engine(worker)
        out = eng.create_file(str(self.repo / "new.py"), f"set token {KEY}")
        self.assertFalse(out.ok)
        self.assertEqual(out.gate, "heimdall")
        self.assertEqual(worker.payloads, [])
        self.assertFalse((self.repo / "new.py").exists())

    def test_a_key_in_a_fix_symbols_instruction_is_redacted(self):
        target = self.committed("m.py", CLEAN)
        worker = ScriptedWorker()
        eng = self.engine(worker)
        out = eng.fix_symbols([{"file_path": str(target), "symbol_name": "plain"}],
                              f"return {KEY}")
        self.assertTrue(out.ok, out.message)
        self.assertNotIn(KEY, worker.payloads[0]["intent"])
        self.assertNotIn(KEY, self.vor_dump())
        self.assertNotIn(KEY, self.log_text())


class BannerIsTrueTest(VorBase):
    def test_the_banner_no_longer_claims_secrets_are_never_recorded(self):
        banner = vor.warning_banner()
        self.assertIsNotNone(banner)
        self.assertNotIn("secrets are never recorded", banner)
        self.assertNotIn("in full", banner)

    def test_the_consent_text_states_what_is_and_is_not_covered(self):
        # The one-line banner cannot carry the caveats; what the person read
        # before agreeing must, and must not overclaim.
        from mcp_bifrost import config, vorcli
        text = vorcli.explanation(self.tmp, config.Config(path=self.tmp))
        self.assertIn("masked", text)
        self.assertIn("not guaranteed", text)  # a pattern match, not a promise
        self.assertIn("unknown", text)  # shapes Heimdall has no pattern for


# =================================================================== C1

class FixSymbolsParityTest(Base):
    def test_an_invented_callee_is_rejected_when_the_gate_is_armed(self):
        target = self.committed("m.py", "def f():\n    return 1\n")
        worker = ScriptedWorker(lambda p: "def f():\n    return self.frobnicate()")
        eng = self.engine(worker, callee_gate=True)
        out = eng.fix_symbols([{"file_path": str(target), "symbol_name": "f"}],
                              "use a helper")
        self.assertFalse(out.ok)
        self.assertEqual(target.read_text(), "def f():\n    return 1\n")
        rows = [r for r in self.log_rows() if r["porta"] == "new_calls"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["estat"], "rebutjat")

    def test_the_callee_gate_is_off_by_default_for_batches_too(self):
        target = self.committed("m.py", "def f():\n    return 1\n")
        worker = ScriptedWorker(lambda p: "def f():\n    return self.frobnicate()")
        eng = self.engine(worker)
        out = eng.fix_symbols([{"file_path": str(target), "symbol_name": "f"}],
                              "use a helper")
        self.assertTrue(out.ok, out.message)

    def test_a_known_sibling_call_passes_the_batch_callee_gate(self):
        target = self.committed(
            "m.py", "def helper():\n    return 1\n\n\ndef f():\n    return 1\n")
        worker = ScriptedWorker(lambda p: "def f():\n    return helper()")
        eng = self.engine(worker, callee_gate=True)
        out = eng.fix_symbols([{"file_path": str(target), "symbol_name": "f"}],
                              "call helper")
        self.assertTrue(out.ok, out.message)

    def test_heimdall_still_scans_when_redaction_is_off(self):
        target = self.committed("m.py", SOURCE)
        worker = ScriptedWorker()
        eng = self.engine(worker, redact_secrets=False)
        out = eng.fix_symbols([{"file_path": str(target), "symbol_name": "connect"}],
                              "add a docstring")
        self.assertFalse(out.ok)
        self.assertEqual(worker.payloads, [], "nothing may be sent")
        self.assertEqual(target.read_text(), SOURCE)

    def test_a_per_target_override_is_honoured_and_recorded(self):
        target = self.committed("m.py", SOURCE)
        worker = ScriptedWorker()
        eng = self.engine(worker, redact_secrets=False)
        out = eng.fix_symbols(
            [{"file_path": str(target), "symbol_name": "connect",
              "allow_secrets": True}], "add a docstring")
        self.assertTrue(out.ok, out.message)
        self.assertEqual(len(worker.payloads), 1)
        ok_rows = [r for r in self.log_rows() if r["estat"] == "ok"]
        self.assertEqual(len(ok_rows), 1)
        self.assertIsNotNone(ok_rows[0]["override"])
        self.assertIn("overridden", ok_rows[0]["override"])

    def test_a_pre_write_heimdall_block_leaves_a_log_row(self):
        target = self.committed("m.py", SOURCE)
        eng = self.engine(ScriptedWorker(), redact_secrets=False)
        eng.fix_symbols([{"file_path": str(target), "symbol_name": "connect"}],
                        "add a docstring")
        rows = self.log_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["estat"], "rebutjat")
        self.assertEqual(rows[0]["porta"], "heimdall")
        self.assertNotIn(KEY, self.log_text())

    def test_a_worker_error_leaves_a_log_row_and_counts_its_tokens(self):
        target = self.committed("m.py", "def f():\n    return 1\n")
        worker = ScriptedWorker(lambda p: result(None, ok=False, error="boom"))
        eng = self.engine(worker)
        out = eng.fix_symbols([{"file_path": str(target), "symbol_name": "f"}],
                              "x")
        self.assertFalse(out.ok)
        rows = self.log_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["estat"], rows[0]["porta"]), ("error", "worker"))
        self.assertEqual(eng.budget.tokens_in + eng.budget.tokens_out, 10)

    def test_the_tool_schema_advertises_the_per_target_override(self):
        from mcp_bifrost.server import TOOLS
        schema = next(t for t in TOOLS if t["name"] == "fix_symbols")
        self.assertIn("allow_secrets", repr(schema))


# =================================================================== C2

class ScopeBase(Base):
    def setUp(self):
        super().setUp()
        self.inside = self.committed("inside.py", CLEAN)
        self.far = self.put(self.outside, "far.py", CLEAN)
        self.worker = ScriptedWorker(lambda p: p["src"] or MADE)
        self.eng = self.engine(self.worker)

    def assertScope(self, out, *, sent_nothing=True):
        self.assertFalse(out.ok, out.message)
        self.assertEqual(out.gate, "scope", out.message)
        if sent_nothing:
            self.assertEqual(self.worker.payloads, [])


class OutsideTheRootIsRefusedTest(ScopeBase):
    def test_fix_symbol(self):
        self.assertScope(self.eng.fix_symbol(str(self.far), "plain", "x"))

    def test_fix_range(self):
        self.assertScope(self.eng.fix_range(str(self.far), 1, 2, "x"))

    def test_describe_symbol(self):
        self.assertScope(self.eng.describe_symbol(str(self.far), "plain"))

    def test_summarise_file(self):
        self.assertScope(self.eng.summarise_file(str(self.far)))

    def test_summarise_files_refuses_the_whole_call(self):
        self.assertScope(self.eng.summarise_files(
            [str(self.inside), str(self.far)]))

    def test_classify_symbols(self):
        self.assertScope(self.eng.classify_symbols(str(self.far), "q?"))

    def test_insert_symbol(self):
        self.assertScope(self.eng.insert_symbol(
            str(self.far), "plain", "after", "add one"))

    def test_insert_case(self):
        self.assertScope(self.eng.insert_case(str(self.far), "a", "add one"))

    def test_create_file_destination(self):
        dest = self.outside / "deep" / "new.py"
        self.assertScope(self.eng.create_file(str(dest), "make it"))
        self.assertFalse(dest.exists())
        self.assertFalse((self.outside / "deep").exists(),
                         "no parent directories may be created outside")

    def test_create_file_model_from(self):
        self.assertScope(self.eng.create_file(
            str(self.repo / "new.py"), "make it", model_from=str(self.far)))
        self.assertFalse((self.repo / "new.py").exists())

    def test_create_file_model_from_a_non_source_file(self):
        secret = self.put(self.outside, "passwd.txt", "root:x:0:0\n")
        self.assertScope(self.eng.create_file(
            str(self.repo / "new.py"), "make it", model_from=str(secret)))

    def test_fix_symbols_target(self):
        out = self.eng.fix_symbols(
            [{"file_path": str(self.far), "symbol_name": "plain"}], "x")
        self.assertFalse(out.ok)
        self.assertIn("scope", out.message)
        self.assertEqual(self.worker.payloads, [])

    def test_export_docs_output_path(self):
        dest = self.outside / "docs" / "CHANGES.md"
        self.eng.fix_symbol(str(self.inside), "plain", "x")  # something to export
        self.assertScope(self.eng.export_docs(str(dest)), sent_nothing=False)
        self.assertFalse(dest.exists())
        self.assertFalse(dest.parent.exists())

    def test_patch_group_applies_nothing_if_any_path_is_outside(self):
        before = self.inside.read_text()
        out = self.eng.patch_group([
            {"op": "fix_symbol", "file_path": str(self.inside),
             "symbol_name": "plain", "instruction": "x"},
            {"op": "create_file", "file_path": str(self.outside / "n.py"),
             "instruction": "make it"},
        ])
        self.assertFalse(out.ok)
        self.assertIn("scope", out.message)
        self.assertEqual(self.worker.payloads, [],
                         "validated up front: not even the first op runs")
        self.assertEqual(self.inside.read_text(), before)
        self.assertFalse((self.outside / "n.py").exists())

    def test_patch_group_checks_model_from(self):
        out = self.eng.patch_group([
            {"op": "create_file", "file_path": str(self.repo / "n.py"),
             "instruction": "make it", "model_from": str(self.far)},
        ])
        self.assertFalse(out.ok)
        self.assertIn("scope", out.message)
        self.assertEqual(self.worker.payloads, [])

    def test_dot_dot_traversal_is_refused(self):
        sneaky = self.repo / ".." / "elsewhere" / "far.py"
        self.assertScope(self.eng.summarise_file(str(sneaky)))


class SymlinksPointingOutsideAreRefusedTest(ScopeBase):
    def setUp(self):
        super().setUp()
        self.link = self.repo / "link.py"
        self.link.symlink_to(self.far)
        self.dirlink = self.repo / "dirlink"
        self.dirlink.symlink_to(self.outside, target_is_directory=True)

    def test_a_file_symlink_is_refused_for_a_write(self):
        before = self.far.read_text()
        self.assertScope(self.eng.fix_symbol(str(self.link), "plain", "x"))
        self.assertEqual(self.far.read_text(), before)

    def test_a_file_symlink_is_refused_for_a_read(self):
        self.assertScope(self.eng.summarise_file(str(self.link)))

    def test_create_file_through_a_directory_symlink(self):
        dest = self.dirlink / "new.py"
        self.assertScope(self.eng.create_file(str(dest), "make it"))
        self.assertFalse((self.outside / "new.py").exists())

    def test_model_from_a_symlink(self):
        self.assertScope(self.eng.create_file(
            str(self.repo / "new.py"), "make it", model_from=str(self.link)))

    def test_export_docs_through_a_directory_symlink(self):
        self.eng.fix_symbol(str(self.inside), "plain", "x")
        dest = self.dirlink / "CHANGES.md"
        self.assertScope(self.eng.export_docs(str(dest)), sent_nothing=False)
        self.assertFalse((self.outside / "CHANGES.md").exists())


class InsideTheRootStillWorksTest(ScopeBase):
    def test_a_file_inside_is_edited(self):
        out = self.eng.fix_symbol(str(self.inside), "plain", "x")
        self.assertTrue(out.ok, out.message)

    def test_a_relative_path_inside_is_accepted(self):
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        out = self.eng.summarise_file("inside.py")
        self.assertTrue(out.ok, out.message)

    def test_a_new_file_in_a_new_subdirectory_inside_is_created(self):
        out = self.eng.create_file(str(self.repo / "sub" / "new.py"), "make it")
        self.assertTrue(out.ok, out.message)

    def test_a_symlink_that_stays_inside_is_fine(self):
        link = self.repo / "alias.py"
        link.symlink_to(self.inside)
        out = self.eng.summarise_file(str(link))
        self.assertTrue(out.ok, out.message)

    def test_export_docs_inside_is_written(self):
        self.eng.fix_symbol(str(self.inside), "plain", "x")
        dest = self.repo / "docs" / "CHANGES.md"
        out = self.eng.export_docs(str(dest))
        self.assertTrue(out.ok, out.message)
        self.assertTrue(dest.exists())

    def test_an_engine_without_a_root_does_not_confine(self):
        eng = self.engine(self.worker, root=None)
        out = eng.summarise_file(str(self.far))
        self.assertTrue(out.ok, out.message)


if __name__ == "__main__":
    unittest.main()
