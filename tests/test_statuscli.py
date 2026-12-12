"""
Tests for mcp-bifrost-status (mcp_bifrost/statuscli.py) — the cold,
no-live-server status report.

The one invariant worth a dedicated test: it must never construct a
PatchLog against a path that doesn't already exist, because
`PatchLog.__init__` creates the file and its schema on open — a status
check run against the wrong directory would otherwise silently
manufacture an empty `.bifrost/history.db` where none existed.
"""

from __future__ import annotations

import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost import statuscli  # noqa: E402
from mcp_bifrost.log import PatchLog  # noqa: E402
from tests.support import requires_git  # noqa: E402


class ResolveDbPathTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        # Remove BIFROST_DB so tests exercise the intended code path; otherwise they silently use the env var branch and fail only when it is set.
        import os
        old_db = os.environ.pop("BIFROST_DB", None)
        if old_db is not None:
            self.addCleanup(os.environ.__setitem__, "BIFROST_DB", old_db)

    def test_explicit_directory_argument(self):
        resolved = statuscli._resolve_db_path(str(self.root))
        self.assertEqual(resolved, self.root / ".bifrost" / "history.db")

    def test_explicit_file_argument(self):
        target = self.root / "somewhere.db"
        resolved = statuscli._resolve_db_path(str(target))
        self.assertEqual(resolved, target)

    def test_walks_upward_from_the_current_directory(self):
        (self.root / ".bifrost").mkdir()
        db = self.root / ".bifrost" / "history.db"
        db.touch()
        sub = self.root / "a" / "b" / "c"
        sub.mkdir(parents=True)
        cwd = Path.cwd()
        try:
            import os
            os.chdir(sub)
            resolved = statuscli._resolve_db_path(None)
        finally:
            os.chdir(cwd)
        self.assertEqual(resolved.resolve(), db.resolve())

    def test_bifrost_db_env_var_takes_precedence_over_the_walk(self):
        import os
        (self.root / ".bifrost").mkdir()
        (self.root / ".bifrost" / "history.db").touch()
        env_db = self.root / "elsewhere.db"
        old = os.environ.get("BIFROST_DB")
        os.environ["BIFROST_DB"] = str(env_db)
        try:
            resolved = statuscli._resolve_db_path(None)
        finally:
            if old is None:
                os.environ.pop("BIFROST_DB", None)
            else:
                os.environ["BIFROST_DB"] = old
        self.assertEqual(resolved, env_db.resolve())


class MainTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_reports_nonzero_and_no_file_created_when_no_log_exists(self):
        target_dir = self.root / "empty-project"
        target_dir.mkdir()
        marker = target_dir / ".bifrost" / "history.db"

        exit_code = statuscli.main([str(target_dir)])

        self.assertEqual(1, exit_code)
        self.assertFalse(marker.exists(),
                         "a status check must never create the log it "
                         "was trying to read")

    def test_reports_real_data_from_an_existing_log(self):
        db_path = self.root / "history.db"
        with PatchLog(db_path, session="s1") as log:
            log.record(op="fix_symbol", fitxer="a.py", simbol="f",
                      instruccio="x", estat="ok", tin=10, tout=5, ms=100)

        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = statuscli.main([str(db_path)])

        self.assertEqual(0, exit_code)
        output = buf.getvalue()
        self.assertIn("jobs             1", output)
        self.assertIn("fix_symbol", output)
        self.assertIn(str(db_path), output)

    @requires_git
    def test_worker_line_reads_env_without_an_api_key(self):
        """No DEEPSEEK_API_KEY is set anywhere in this test — constructing
        a real DeepSeekWorker would raise; this must not need one."""
        import os
        old = os.environ.pop("BIFROST_WORKER_MODEL", None)
        os.environ["BIFROST_WORKER_MODEL"] = "a-local-test-model"
        try:
            line = statuscli._worker_line_from_env()
        finally:
            if old is None:
                os.environ.pop("BIFROST_WORKER_MODEL", None)
            else:
                os.environ["BIFROST_WORKER_MODEL"] = old
        self.assertIn("a-local-test-model", line)
