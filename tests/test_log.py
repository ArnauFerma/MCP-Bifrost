"""
Test suite for PatchLog's schema migration (mcp_bifrost/log.py).

stdlib unittest only. Every assertion here is meant to be able to fail: where
an assertion would hold purely by construction of the code path under test,
it is not included.

Run: python3 -m unittest discover tests -v   (from the repo root)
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

from mcp_bifrost.log import PatchLog  # noqa: E402


class _PragmaHidingConnection:
    """
    Wraps a real sqlite3.Connection and filters `prompt_ver` out of the
    result of `PRAGMA table_info(patches)`, so a PatchLog opened through
    this wrapper believes the column is absent when it is actually present
    on disk — exactly the position the loser of the migration race is in.
    Every other call passes straight through to the real connection.
    """

    def __init__(self, real: sqlite3.Connection):
        self._real = real

    def execute(self, sql, *args):
        cursor = self._real.execute(sql, *args)
        if sql.strip().upper().startswith("PRAGMA TABLE_INFO"):
            rows = [row for row in cursor.fetchall() if row[1] != "prompt_ver"]
            return rows
        return cursor

    def __getattr__(self, name):
        return getattr(self._real, name)


class PromptVerMigrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "history.db"

    def _make_pre_migration_db(self):
        """A `patches` table shaped like it was before prompt_ver existed."""
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("""
            CREATE TABLE patches (
              id TEXT PRIMARY KEY, ts TEXT NOT NULL, session TEXT,
              grup TEXT, op TEXT NOT NULL, fitxer TEXT NOT NULL,
              simbol TEXT, start_byte INTEGER, end_byte INTEGER,
              estat TEXT NOT NULL, porta TEXT, blob_abans TEXT,
              head_sha TEXT, instruccio TEXT, rationale TEXT,
              src_b INTEGER, out_b INTEGER, in_b INTEGER, resp_b INTEGER,
              tin INTEGER, tout INTEGER, cache_hit INTEGER,
              override TEXT, ms INTEGER
            )
        """)
        conn.commit()
        conn.close()

    def test_a_pre_migration_database_gains_the_column(self):
        self._make_pre_migration_db()
        log = PatchLog(self.db_path)
        self.addCleanup(log.close)
        cols = {row[1] for row in log.conn.execute("PRAGMA table_info(patches)")}
        self.assertIn("prompt_ver", cols)
        log.record(op="fix_symbol", fitxer="a.php", estat="ok",
                  prompt_ver="v1")
        rows = log.all_patches()
        self.assertEqual(rows[0]["prompt_ver"], "v1")

    def test_a_lost_migration_race_is_not_an_error(self):
        # Migrate the database for real first...
        PatchLog(self.db_path).close()
        # ...then open it again through a connection that (falsely) reports
        # the column as absent, forcing PatchLog to re-run the ALTER against
        # a table that already has it. This is the reproduction: against the
        # unfixed log.py, this raises sqlite3.OperationalError("duplicate
        # column name: prompt_ver") from inside PatchLog.__init__.
        real_conn = sqlite3.connect(str(self.db_path))
        real_conn.row_factory = sqlite3.Row
        with mock.patch("mcp_bifrost.log.sqlite3.connect",
                        return_value=_PragmaHidingConnection(real_conn)):
            log = PatchLog(self.db_path)
        self.addCleanup(log.close)
        log.record(op="fix_symbol", fitxer="a.php", estat="ok")
        self.assertEqual(len(log.all_patches()), 1)

    def test_an_unrelated_operational_error_is_not_swallowed(self):
        class _BrokenConnection:
            def __init__(self, real):
                self._real = real

            def execute(self, sql, *args):
                if sql.strip().upper().startswith("ALTER TABLE"):
                    raise sqlite3.OperationalError("database is locked")
                return self._real.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._real, name)

        self._make_pre_migration_db()
        real_conn = sqlite3.connect(str(self.db_path))
        real_conn.row_factory = sqlite3.Row
        with mock.patch("mcp_bifrost.log.sqlite3.connect",
                        return_value=_BrokenConnection(real_conn)):
            with self.assertRaises(sqlite3.OperationalError):
                PatchLog(self.db_path)


class HealthTableTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "history.db"
        self.log = PatchLog(self.db_path)
        self.addCleanup(self.log.close)

    def test_records_and_reads_back_a_row(self):
        self.log.record_health(entity="qwen", state="up", ms=42)
        rows = self.log.health_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["entity"], "qwen")
        self.assertEqual(rows[0]["state"], "up")
        self.assertEqual(rows[0]["ms"], 42)
        self.assertIsInstance(rows[0]["ts"], str)
        self.assertTrue(rows[0]["ts"])

    def test_rows_come_back_in_timestamp_order(self):
        # status.py reads the LAST row as the current state, so the ordering
        # is load-bearing rather than cosmetic.
        self.log.record_health(entity="qwen", state="up", ms=1)
        self.log.record_health(entity="qwen", state="down", ms=2)
        self.log.record_health(entity="qwen", state="up", ms=3)
        rows = self.log.health_rows()
        self.assertEqual([r["state"] for r in rows], ["up", "down", "up"])

    def test_filters_by_entity(self):
        self.log.record_health(entity="qwen", state="up", ms=1)
        self.log.record_health(entity="other", state="down", ms=2)
        qwen_rows = self.log.health_rows("qwen")
        self.assertEqual(len(qwen_rows), 1)
        self.assertEqual(qwen_rows[0]["entity"], "qwen")
        all_rows = self.log.health_rows()
        self.assertEqual(len(all_rows), 2)

    def test_an_invalid_state_is_rejected(self):
        # A typo'd state would produce a health history that cannot be
        # grouped, and grouping is the entire purpose of the table, so this
        # is a hard error rather than a stored oddity.
        with self.assertRaises(ValueError):
            self.log.record_health(entity="q", state="maybe")

    def test_a_write_failure_does_not_propagate(self):
        # A probe is diagnostic and a briefly unwritable log must never fail
        # the patch the caller actually asked for. The ValueError check above
        # happens BEFORE this swallowing, which is why an invalid state still
        # raises even here.
        self.log.close()
        self.log.record_health(entity="q", state="up", ms=1)

    def test_health_rows_is_empty_for_a_fresh_log(self):
        self.assertEqual(self.log.health_rows(), [])

    def test_patches_are_unaffected_by_health_rows(self):
        # Mixing probes into `patches` would corrupt every per-patch
        # aggregate in `status.py`, which is why they are separate tables.
        self.log.record(op="fix_symbol", fitxer="a.php", estat="ok")
        self.log.record_health(entity="qwen", state="up", ms=1)
        self.assertEqual(len(self.log.all_patches()), 1)
        self.assertEqual(len(self.log.health_rows()), 1)


class OriginIdentityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "history.db"

    def test_patch_rows_carry_machine_and_project(self):
        log = PatchLog(self.db_path, machine="m-1", project="p-1")
        self.addCleanup(log.close)
        log.record(op="fix_symbol", fitxer="a.php", estat="ok")
        rows = log.all_patches()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["machine"], "m-1")
        self.assertEqual(rows[0]["project"], "p-1")

    def test_health_rows_carry_machine_and_project(self):
        # A pooled store must be able to tell one machine's outage from
        # another's.
        log = PatchLog(self.db_path, machine="m-1", project="p-1")
        self.addCleanup(log.close)
        log.record_health(entity="q", state="up")
        rows = log.health_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["machine"], "m-1")
        self.assertEqual(rows[0]["project"], "p-1")

    def test_an_explicit_value_wins_over_the_instance(self):
        # This is what lets a future importer replay rows from another
        # machine through the same method.
        log = PatchLog(self.db_path, machine="m-1", project="p-1")
        self.addCleanup(log.close)
        log.record(op="fix_symbol", fitxer="a.php", estat="ok", machine="other", project="elsewhere")
        rows = log.all_patches()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["machine"], "other")
        self.assertEqual(rows[0]["project"], "elsewhere")

    def test_a_session_row_is_written(self):
        log = PatchLog(self.db_path, session="sess-1")
        self.addCleanup(log.close)
        rows = log.conn.execute("SELECT id, machine, label, version FROM sessions").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "sess-1")
        self.assertTrue(rows[0][1])
        self.assertTrue(rows[0][2])
        self.assertTrue(rows[0][3])

    def test_the_session_row_records_the_package_version_by_default(self):
        # A fleet will not upgrade all at once, so which version wrote a
        # batch has to be recorded rather than assumed.
        from mcp_bifrost import __version__
        log = PatchLog(self.db_path, session="sess-1")
        self.addCleanup(log.close)
        rows = log.conn.execute("SELECT version FROM sessions").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], __version__)

    def test_an_explicit_version_wins(self):
        log = PatchLog(self.db_path, session="sess-1", version="explicit")
        self.addCleanup(log.close)
        rows = log.conn.execute("SELECT version FROM sessions").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "explicit")

    def test_reopening_the_same_session_does_not_duplicate_the_row(self):
        # INSERT OR IGNORE is what makes this safe, and it happens whenever
        # a second process opens the same file.
        log = PatchLog(self.db_path, session="sess-1")
        log.close()
        log = PatchLog(self.db_path, session="sess-1")
        self.addCleanup(log.close)
        rows = log.conn.execute("SELECT id FROM sessions").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "sess-1")

    def test_a_session_row_failure_does_not_break_the_log(self):
        # Recording who we are is descriptive, so a database that cannot
        # take the session row must still be usable for the patches that
        # are the actual job.
        log = PatchLog(self.db_path, session="sess-1")
        self.addCleanup(log.close)
        # Drop the sessions table through the first connection, then open a
        # second log against the same path; its INSERT OR IGNORE will fail.
        log.conn.execute("DROP TABLE sessions")
        log2 = PatchLog(self.db_path, session="sess-1")
        self.addCleanup(log2.close)
        log2.record(op="fix_symbol", fitxer="a.php", estat="ok")
        rows = log2.all_patches()
        self.assertEqual(len(rows), 1)




if __name__ == "__main__":
    unittest.main()
