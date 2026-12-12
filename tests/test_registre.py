"""
Test suite for calibratge/registre.py — mostly its consolidation onto
mcp_bifrost.status's shared aggregation (status._summarise/format_alltime),
which used to be duplicated by hand here (see CHANGELOG, the "registre.py
duplicates status.py" entry).

stdlib unittest only. Every assertion here is meant to be able to fail: where
an assertion would hold purely by construction of the code path under test,
it is not included -- see brainstorm/README.md.

Run: python3 -m unittest discover tests -v   (from the repo root)
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from calibratge import registre  # noqa: E402
from mcp_bifrost.log import PatchLog  # noqa: E402
from mcp_bifrost.status import _summarise, format_alltime  # noqa: E402


def _seed(db_path: Path) -> None:
    """
    Five rows, a known mix: three applied (two on prompt_ver v1, one on v2),
    one rejected by heimdall (v1), one rejected as a worker error (v2).
    """
    log = PatchLog(db_path, session="s1")
    log.record(op="fix_symbol", fitxer="a.php", estat="ok", prompt_ver="v1",
              tin=10, tout=5, ms=100, src_b=50, out_b=40, in_b=5, resp_b=0)
    log.record(op="fix_symbol", fitxer="b.php", estat="ok", prompt_ver="v1",
              tin=10, tout=5, ms=100, src_b=50, out_b=40, in_b=5, resp_b=0)
    log.record(op="fix_symbol", fitxer="c.php", estat="ok", prompt_ver="v2",
              tin=10, tout=5, ms=100, src_b=50, out_b=40, in_b=5, resp_b=0)
    log.record(op="fix_symbol", fitxer="d.php", estat="rebutjat",
              porta="heimdall", prompt_ver="v1", tin=0, tout=0)
    log.record(op="fix_symbol", fitxer="e.php", estat="error",
              porta="worker", prompt_ver="v2", tin=0, tout=0)
    log.close()


def _run_main(*argv: str) -> str:
    old_argv = sys.argv
    sys.argv = ["registre.py", *argv]
    out = io.StringIO()
    try:
        with redirect_stdout(out):
            registre.main()
    finally:
        sys.argv = old_argv
    return out.getvalue()


class TotalsSurviveTheMoveToTheSharedSummaryTest(unittest.TestCase):
    """
    The characterisation test: written against the current registre.py
    (whether hand-rolled or already refactored onto status.py), it reads
    real numbers out of real output, so it fails if the seeded mix above
    is misreported by either implementation.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "history.db"
        _seed(self.db_path)

    def test_the_totals_survive_the_move_to_the_shared_summary(self):
        out = _run_main(str(self.db_path))
        self.assertIn("jobs             5  (3 applied, 2 rejected)", out)
        self.assertIn("v1", out)
        self.assertIn("v2", out)
        self.assertIn("2/3 passed (67%)", out)
        self.assertIn("1/2 passed (50%)", out)


class KeyMappingCoversTheSharedSummaryTest(unittest.TestCase):
    """
    The analogue of AdaptedExtensionsSyncTests (tests/test_hooks.py): the
    actual drift guard for the boundary translation between registre's own
    column vocabulary and the log's. If _as_log_rows stops mapping a column
    _summarise/estimated_saving reads, this is what notices.
    """

    def test_the_key_mapping_covers_every_column_the_shared_summary_reads(self):
        entry = {k: None for k in registre.FIELDS}
        mapped = registre._as_log_rows([entry])[0]
        needed = {"estat", "fitxer", "op", "porta", "prompt_ver",
                 "src_b", "out_b", "in_b", "resp_b", "tin", "tout", "ms"}
        missing = needed - mapped.keys()
        self.assertEqual(set(), missing,
                         f"_as_log_rows output is missing columns the "
                         f"shared summary reads: {missing}")


class DatabaseAndJsonlExportAgreeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "history.db"
        self.jsonl_path = Path(self._tmp.name) / "efficacy.jsonl"
        _seed(self.db_path)

    def _strip_source_specific_lines(self, text: str) -> str:
        # "Log: <path>" and "log size ... bytes" name the source itself
        # (a .db file's path and byte size necessarily differ from its
        # .jsonl export's), so they are excluded from the "same report"
        # claim -- everything else (jobs, pass rates, gate breakdowns)
        # must match exactly.
        return "\n".join(
            line for line in text.splitlines()
            if not line.startswith("Log: ") and "log size" not in line
        )

    def test_a_database_and_its_jsonl_export_produce_the_same_report(self):
        _run_main(str(self.db_path), "--export", str(self.jsonl_path))
        from_db = self._strip_source_specific_lines(_run_main(str(self.db_path)))
        from_jsonl = self._strip_source_specific_lines(_run_main(str(self.jsonl_path)))
        self.assertEqual(from_db, from_jsonl)


class RejectionsGroupedByGateAndPromptVersionTest(unittest.TestCase):
    def test_rejections_are_grouped_by_gate_and_prompt_version(self):
        rows = [
            {"estat": "ok", "porta": None, "prompt_ver": "v1"},
            {"estat": "rebutjat", "porta": "heimdall", "prompt_ver": "v1"},
            {"estat": "error", "porta": "worker", "prompt_ver": "v2"},
        ]
        text = format_alltime(rows, detail=True)
        self.assertIn("Rejections by gate x prompt version:", text)
        self.assertIn("heimdall", text)
        self.assertIn("worker", text)


class StatusToolOutputUnchangedByTheNewSectionTest(unittest.TestCase):
    def test_the_status_tools_output_is_unchanged_by_the_new_section(self):
        rows = [
            {"estat": "ok", "porta": None, "prompt_ver": "v1"},
            {"estat": "rebutjat", "porta": "heimdall", "prompt_ver": "v1"},
        ]
        text = format_alltime(rows)
        self.assertNotIn("Rejections by gate x prompt version:", text)


class SessionlessExportDoesNotClaimOneSessionTest(unittest.TestCase):
    def test_a_sessionless_export_does_not_claim_one_session(self):
        rows = [{"estat": "ok", "op": "fix_symbol", "fitxer": "a.php"}]
        text = format_alltime(rows)
        self.assertNotIn("1 session(s)", text)
        self.assertIn("All-time (this log):", text)


if __name__ == "__main__":
    unittest.main()
