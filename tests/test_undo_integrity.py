"""
Rollback and log integrity: findings A1-A6 of brainstorm/security-reliability-review.md.

Each test here was run against the unfixed code and failed for the reason it
names before the fix was written.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost.budget import Budget  # noqa: E402
from mcp_bifrost.log import PatchLog  # noqa: E402
from mcp_bifrost.status import _summarise  # noqa: E402
from mcp_bifrost.worker import DeepSeekWorker  # noqa: E402
from tests.support import StubWorkerServer, requires_git  # noqa: E402
from tests.test_range_revert import (  # noqa: E402
    EchoWorker, FixedWorker, RepoTestBase)

PAYLOAD = {"lang": "python", "sym": "K.a", "intent": "do it",
           "ctx": [], "src": "def a(self):\n    return 1", "indent": "    "}

SUM_BLOCK = "def compute(values):\n    return sum(values)"


@requires_git
class A1RevertRefusesToDiscardLaterWorkTest(RepoTestBase):
    def _two_patches(self, engine):
        engine.worker = FixedWorker(SUM_BLOCK)
        first = engine.fix_symbol(str(self.path), "compute", "use sum()")
        self.assertTrue(first.ok, first.message)
        engine.worker = FixedWorker(
            "def compute(values):\n    return sum(values) + 1")
        second = engine.fix_symbol(str(self.path), "compute", "add one")
        self.assertTrue(second.ok, second.message)
        return first, second

    def test_reverting_an_older_patch_over_a_newer_one_is_refused(self):
        engine = self.engine(EchoWorker())
        first, second = self._two_patches(engine)
        after_both = self.path.read_bytes()

        out = engine.revert_patch(first.patch_id)
        engine.close()

        self.assertFalse(out.ok, out.message)
        self.assertEqual("revert", out.gate)
        self.assertIn("changed since", out.message)
        self.assertEqual(after_both, self.path.read_bytes(),
                         "the refused revert still touched the file")

    def test_a_hand_edit_after_the_patch_blocks_the_revert(self):
        engine = self.engine(FixedWorker(SUM_BLOCK))
        applied = engine.fix_symbol(str(self.path), "compute", "use sum()")
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write("\n# my own edit\n")
        edited = self.path.read_bytes()

        out = engine.revert_patch(applied.patch_id)
        engine.close()

        self.assertFalse(out.ok)
        self.assertEqual(edited, self.path.read_bytes())

    def test_force_overrides_the_refusal(self):
        before = self.path.read_bytes()
        engine = self.engine(EchoWorker())
        first, _ = self._two_patches(engine)

        out = engine.revert_patch(first.patch_id, force=True)
        engine.close()

        self.assertTrue(out.ok, out.message)
        self.assertEqual(before, self.path.read_bytes())

    def test_a_row_without_the_sha_is_refused_unless_forced(self):
        before = self.path.read_bytes()
        engine = self.engine(FixedWorker(SUM_BLOCK))
        applied = engine.fix_symbol(str(self.path), "compute", "use sum()")
        engine.log.conn.execute("UPDATE patches SET sha_despres = NULL")
        engine.log.conn.commit()

        refused = engine.revert_patch(applied.patch_id)
        self.assertFalse(refused.ok)
        self.assertNotEqual(before, self.path.read_bytes())

        forced = engine.revert_patch(applied.patch_id, force=True)
        engine.close()
        self.assertTrue(forced.ok, forced.message)
        self.assertEqual(before, self.path.read_bytes())

    def test_revert_session_stops_at_the_first_refusal_and_says_which(self):
        engine = self.engine(EchoWorker())
        first, second = self._two_patches(engine)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write("\n# hand edit\n")
        edited = self.path.read_bytes()

        out = engine.revert_session()
        engine.close()

        self.assertFalse(out.ok)
        self.assertIn(second.patch_id[:8], out.message)
        self.assertIn("reverted 0", out.message)
        self.assertEqual(edited, self.path.read_bytes())

    def test_a_creation_edited_afterwards_is_not_deleted(self):
        created = self.repo / "gen.py"
        engine = self.engine(FixedWorker("def made():\n    return 1"))
        applied = engine.create_file(str(created), "write it")
        created.write_text("def made():\n    return 'mine'\n", encoding="utf-8")

        out = engine.revert_patch(applied.patch_id)
        engine.close()

        self.assertFalse(out.ok)
        self.assertTrue(created.exists())


@requires_git
class A2PatchGroupAbortsOnAnyExceptionTest(RepoTestBase):
    def test_an_unexpected_exception_rolls_back_the_applied_operations(self):
        before = self.path.read_bytes()
        engine = self.engine(FixedWorker(SUM_BLOCK))
        weird = self.repo / "notes.xyz"
        weird.write_text("hello\n", encoding="utf-8")

        out = engine.patch_group([
            {"op": "fix_symbol", "file_path": str(self.path),
             "symbol_name": "compute", "instruction": "use sum()"},
            {"op": "fix_symbol", "file_path": str(weird),
             "symbol_name": "x", "instruction": "boom"},
        ])
        engine.close()

        self.assertFalse(out.ok)
        self.assertEqual("group", out.gate)
        self.assertEqual(before, self.path.read_bytes(),
                         "operation 1 stayed on disk after operation 2 raised")
        self.assertIn("Rolled back 1/1", out.message)


@requires_git
class A3NoWriteWithoutALogRowTest(RepoTestBase):
    def test_a_non_string_why_is_a_worker_error(self):
        with StubWorkerServer([{"out": "x", "why": ["a", "b"]}]) as stub:
            res = DeepSeekWorker(base_url=stub.base_url).run(PAYLOAD)
        self.assertFalse(res.ok)
        self.assertIn("why", res.error)

    def test_a_non_string_diff_stat_is_a_worker_error(self):
        with StubWorkerServer([{"out": "x", "diff_stat": {"a": 1}}]) as stub:
            res = DeepSeekWorker(base_url=stub.base_url).run(PAYLOAD)
        self.assertFalse(res.ok)
        self.assertIn("diff_stat", res.error)

    @staticmethod
    def _lock_on_ok(engine):
        real = engine.log.record

        def flaky(**fields):
            if fields.get("estat") == "ok":
                raise sqlite3.OperationalError("database is locked")
            return real(**fields)

        return mock.patch.object(engine.log, "record", side_effect=flaky)

    def test_a_record_failure_restores_the_file_and_reports_an_error(self):
        before = self.path.read_bytes()
        engine = self.engine(FixedWorker(SUM_BLOCK))
        with self._lock_on_ok(engine):
            out = engine.fix_symbol(str(self.path), "compute", "use sum()")
        engine.close()

        self.assertFalse(out.ok)
        self.assertTrue(out.render().startswith("ERROR"))
        self.assertEqual(before, self.path.read_bytes(),
                         "the write stayed on disk with no log row")

    def test_a_record_failure_on_create_file_deletes_the_file(self):
        created = self.repo / "gen.py"
        engine = self.engine(FixedWorker("def made():\n    return 1"))
        with self._lock_on_ok(engine):
            out = engine.create_file(str(created), "write it")
        engine.close()

        self.assertFalse(out.ok)
        self.assertFalse(created.exists())


@requires_git
class A4RevertsAreRecordedTest(RepoTestBase):
    def _applied(self, engine):
        engine.worker = FixedWorker(SUM_BLOCK)
        out = engine.fix_symbol(str(self.path), "compute", "use sum()")
        self.assertTrue(out.ok, out.message)
        return out

    def test_revert_patch_marks_the_row_reverted(self):
        engine = self.engine(EchoWorker())
        applied = self._applied(engine)
        engine.revert_patch(applied.patch_id)
        row = engine.log.get(applied.patch_id)
        engine.close()

        self.assertEqual("reverted", row["estat"])
        self.assertEqual("revert_patch", row["reverted_by"])
        self.assertTrue(row["reverted_at"])

    def test_a_second_revert_is_a_noop_that_says_so(self):
        engine = self.engine(EchoWorker())
        applied = self._applied(engine)
        engine.revert_patch(applied.patch_id)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write("\n# newer work\n")
        current = self.path.read_bytes()

        again = engine.revert_patch(applied.patch_id, force=True)
        engine.close()

        self.assertIn("already reverted", again.message)
        self.assertEqual(current, self.path.read_bytes())

    def test_revert_session_twice_does_not_restore_old_blobs_again(self):
        engine = self.engine(EchoWorker())
        self._applied(engine)
        first = engine.revert_session()
        self.assertTrue(first.ok, first.message)
        self.assertEqual("revert_session",
                         engine.log.all_patches()[0]["reverted_by"])
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write("\n# work done after the revert\n")
        current = self.path.read_bytes()

        engine.revert_session()
        engine.close()

        self.assertEqual(current, self.path.read_bytes(),
                         "the second revert_session overwrote newer work")

    def test_status_counts_neither_ok_nor_rejected_for_a_reverted_patch(self):
        engine = self.engine(EchoWorker())
        applied = self._applied(engine)
        engine.revert_patch(applied.patch_id)
        rows = engine.log.all_patches()
        engine.close()

        s = _summarise(rows)
        self.assertEqual(0, s["ok"])
        self.assertEqual(0, sum(s["by_gate"].values()),
                         "a reverted patch was counted as a rejection")
        self.assertEqual(set(), s["files"])

    def test_export_docs_and_session_files_exclude_a_reverted_patch(self):
        engine = self.engine(EchoWorker())
        applied = self._applied(engine)
        self.assertEqual([str(self.path)], engine.session_files())
        engine.revert_patch(applied.patch_id)
        files = engine.session_files()
        docs = engine.export_docs()
        engine.close()

        self.assertEqual([], files)
        self.assertNotIn("compute", docs.message)


class A4MigrationTest(unittest.TestCase):
    def test_an_old_database_gets_the_new_columns(self):
        d = Path(tempfile.mkdtemp())
        con = sqlite3.connect(d / "h.db")
        con.execute("CREATE TABLE patches (id TEXT PRIMARY KEY, ts TEXT NOT NULL, "
                    "session TEXT, grup TEXT, op TEXT NOT NULL, fitxer TEXT NOT NULL, "
                    "simbol TEXT, start_byte INTEGER, end_byte INTEGER, "
                    "estat TEXT NOT NULL, porta TEXT, blob_abans TEXT)")
        con.commit()
        con.close()
        log = PatchLog(d / "h.db")
        cols = {r[1] for r in log.conn.execute("PRAGMA table_info(patches)")}
        log.close()
        self.assertLessEqual({"sha_despres", "reverted_at", "reverted_by"}, cols)


class A5IdPrefixTest(unittest.TestCase):
    def setUp(self):
        self.log = PatchLog(Path(tempfile.mkdtemp()) / "h.db")

    def tearDown(self):
        self.log.close()

    def _row(self, pid):
        self.log.record(id=pid, op="fix_symbol", fitxer="f.py", estat="ok")

    def test_a_unique_eight_char_prefix_finds_the_row(self):
        self._row("abcdef0123456789" * 2)
        row = self.log.get("abcdef01")
        self.assertIsNotNone(row)
        self.assertEqual("abcdef0123456789" * 2, row["id"])

    def test_a_prefix_shorter_than_eight_is_not_accepted(self):
        self._row("abcdef0123456789" * 2)
        self.assertIsNone(self.log.get("abcdef0"))

    def test_an_ambiguous_prefix_is_an_error_that_says_so(self):
        self._row("abcdef01" + "1" * 24)
        self._row("abcdef01" + "2" * 24)
        with self.assertRaises(ValueError) as cm:
            self.log.get("abcdef01")
        self.assertIn("ambiguous", str(cm.exception))

    def test_the_full_id_still_works(self):
        self._row("abcdef01" + "1" * 24)
        self._row("abcdef01" + "2" * 24)
        self.assertIsNotNone(self.log.get("abcdef01" + "2" * 24))


@requires_git
class A5EngineAcceptsThePrintedIdTest(RepoTestBase):
    def test_revert_patch_takes_the_eight_char_id_the_server_prints(self):
        before = self.path.read_bytes()
        engine = self.engine(FixedWorker(SUM_BLOCK))
        applied = engine.fix_symbol(str(self.path), "compute", "use sum()")
        out = engine.revert_patch(applied.patch_id[:8])
        engine.close()
        self.assertTrue(out.ok, out.message)
        self.assertEqual(before, self.path.read_bytes())

    def test_an_ambiguous_prefix_comes_back_as_an_error_outcome(self):
        engine = self.engine(EchoWorker())
        for tail in ("1", "2"):
            engine.log.record(id="abcdef01" + tail * 24, op="fix_symbol",
                              fitxer="f.py", estat="ok")
        out = engine.revert_patch("abcdef01")
        engine.close()
        self.assertFalse(out.ok)
        self.assertIn("ambiguous", out.message)


@requires_git
class A6UnlimitedBudgetTest(RepoTestBase):
    def test_fix_symbols_with_max_calls_zero_is_not_refused(self):
        engine = self.engine(FixedWorker(SUM_BLOCK))
        engine.budget = Budget(max_calls=0)
        out = engine.fix_symbols([{"file_path": str(self.path),
                                   "symbol_name": "compute"}], "use sum()")
        engine.close()
        self.assertNotEqual("budget", out.gate, out.message)

    def test_classify_symbols_with_max_calls_zero_is_not_refused(self):
        engine = self.engine(FixedWorker("yes"))
        engine.budget = Budget(max_calls=0)
        out = engine.classify_symbols(str(self.path), "is it a function?")
        engine.close()
        self.assertNotEqual("budget", out.gate, out.message)

    def test_summarise_files_with_max_calls_zero_is_not_refused(self):
        engine = self.engine(FixedWorker("a file"))
        engine.budget = Budget(max_calls=0)
        out = engine.summarise_files([str(self.path)])
        engine.close()
        self.assertNotEqual("budget", out.gate, out.message)

    def test_a_finite_limit_still_refuses_an_oversized_batch(self):
        engine = self.engine(FixedWorker(SUM_BLOCK))
        engine.budget = Budget(max_calls=1)
        out = engine.fix_symbols([{"file_path": str(self.path),
                                   "symbol_name": "compute"}] * 2, "x")
        engine.close()
        self.assertEqual("budget", out.gate)


class ServerForceTest(unittest.TestCase):
    def test_revert_patch_tool_declares_force(self):
        from mcp_bifrost import server as server_mod
        tool = next(t for t in server_mod.TOOLS if t["name"] == "revert_patch")
        self.assertIn("force", tool["inputSchema"]["properties"])

    def test_revert_patch_passes_force_to_the_engine(self):
        from mcp_bifrost import server as server_mod
        from tests.test_server import RecordingEngine
        eng = RecordingEngine()
        srv = server_mod.Server(eng)
        srv._call("revert_patch", {"patch_id": "abcdef01", "force": True})
        name, args, kwargs = eng.calls[-1]
        self.assertEqual("revert_patch", name)
        self.assertTrue(kwargs.get("force") or (len(args) > 1 and args[1]))


if __name__ == "__main__":
    unittest.main()
