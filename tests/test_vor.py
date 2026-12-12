"""
Tests for Vör (mcp_bifrost/vor.py), the training-data recorder.

Every test here monkeypatches `vor.CONSENT_PATH`/`vor.DB_PATH` to a temp
directory rather than touching a real project's `.bifrost/` —
the whole point of Vör is that it only ever activates on a deliberate,
visible action (a consent file existing), and a test suite creating that file
in a real project, even briefly, would be exactly the kind of silent
activation this design exists to prevent.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import mcp_bifrost.vor as vor  # noqa: E402
from tests.vorhelp import grant  # noqa: E402


class VorTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

        self._orig_marker = vor.CONSENT_PATH
        self._orig_db = vor.DB_PATH
        vor.CONSENT_PATH = self.dir / "vor-consent.json"
        vor.DB_PATH = self.dir / "vor.db"
        vor._warned_this_process = False

    def tearDown(self):
        vor.CONSENT_PATH = self._orig_marker
        vor.DB_PATH = self._orig_db
        vor._warned_this_process = False

    def _turn_on(self):
        grant(vor.CONSENT_PATH)

    # --------------------------------------------------------- is_active

    def test_inactive_by_default(self):
        self.assertFalse(vor.is_active())

    def test_active_the_instant_valid_consent_exists(self):
        self._turn_on()
        self.assertTrue(vor.is_active())

    def test_inactive_the_instant_the_consent_is_removed(self):
        self._turn_on()
        self.assertTrue(vor.is_active())
        vor.CONSENT_PATH.unlink()
        self.assertFalse(vor.is_active())

    def test_an_empty_or_malformed_consent_file_does_not_activate(self):
        vor.CONSENT_PATH.write_text("")
        self.assertFalse(vor.is_active())
        vor.CONSENT_PATH.write_text('{"version": 1}')
        self.assertFalse(vor.is_active())

    # ----------------------------------------------------- warning_banner

    def test_no_banner_when_inactive(self):
        self.assertIsNone(vor.warning_banner())

    def test_banner_is_one_short_line_on_every_call_while_active(self):
        self._turn_on()
        first = vor.warning_banner()
        second = vor.warning_banner()
        self.assertIsNotNone(first)
        self.assertEqual(first, second, "per call, not once per process")
        self.assertEqual(
            "Vör recording: this call's code and answer are stored (local).\n",
            first)

    def test_banner_names_the_central_destination(self):
        cfg = self.dir / "config.toml"
        cfg.write_text('[vor]\nstore = "central"\n'
                       '[central]\nurl = "http://100.64.0.1:8797"\n')
        self.addCleanup(os.environ.__setitem__, "BIFROST_CONFIG",
                        os.environ["BIFROST_CONFIG"])
        os.environ["BIFROST_CONFIG"] = str(cfg)
        grant(vor.CONSENT_PATH, store="central",
              url="http://100.64.0.1:8797")
        self.assertIn("(http://100.64.0.1:8797)", vor.warning_banner())

    def test_consent_for_another_destination_does_not_activate(self):
        # Consent said local; the configuration now says central.
        cfg = self.dir / "config.toml"
        cfg.write_text('[vor]\nstore = "central"\n'
                       '[central]\nurl = "http://100.64.0.1:8797"\n')
        self.addCleanup(os.environ.__setitem__, "BIFROST_CONFIG",
                        os.environ["BIFROST_CONFIG"])
        os.environ["BIFROST_CONFIG"] = str(cfg)
        self._turn_on()
        self.assertFalse(vor.is_active())
        self.assertIn("destination changed", vor.inactive_reason())

    def test_an_invalid_configuration_keeps_vor_off_and_says_why(self):
        cfg = self.dir / "config.toml"
        cfg.write_text('[vor]\nstore = "everywhere"\n')
        self.addCleanup(os.environ.__setitem__, "BIFROST_CONFIG",
                        os.environ["BIFROST_CONFIG"])
        os.environ["BIFROST_CONFIG"] = str(cfg)
        self._turn_on()
        self.assertFalse(vor.is_active())
        self.assertIn("store must be", vor.inactive_reason())

    # -------------------------------------------------- record_interaction

    def test_record_interaction_is_a_noop_when_inactive(self):
        vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="sp", payload={"src": "x"}, response="y",
            model="deepseek-chat", tokens_in=1, tokens_out=1, ms=1,
        )
        self.assertFalse(vor.DB_PATH.exists(),
                         "no database should be created while inactive")

    def test_record_interaction_writes_a_row_when_active(self):
        self._turn_on()
        vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="the system prompt", payload={"src": "def f(): pass"},
            response='{"out": "def f(): return 1"}', model="deepseek-chat",
            tokens_in=42, tokens_out=7, ms=123, prompt_ver="abc123",
        )
        conn = sqlite3.connect(vor.DB_PATH)
        rows = conn.execute(
            "SELECT lang, op, mode, model, tokens_in, tokens_out, ms,"
            " prompt_ver FROM interactions").fetchall()
        conn.close()
        self.assertEqual(1, len(rows))
        self.assertEqual(
            ("python", "fix_symbol", "transform", "deepseek-chat", 42, 7,
             123, "abc123"),
            rows[0])

    def test_the_recorded_payload_is_valid_json_and_round_trips(self):
        self._turn_on()
        vor.record_interaction(
            lang="javascript", op="insert_symbol", mode="transform",
            system_prompt="sp", payload={"src": "const x = 1;", "ctx": []},
            response="out", model="deepseek-chat",
            tokens_in=1, tokens_out=1, ms=1,
        )
        conn = sqlite3.connect(vor.DB_PATH)
        payload_text = conn.execute(
            "SELECT payload FROM interactions").fetchone()[0]
        conn.close()
        import json
        self.assertEqual({"src": "const x = 1;", "ctx": []},
                         json.loads(payload_text))

    def test_recording_survives_an_unwritable_database_directory(self):
        """A training-data database being briefly unwritable must never
        break the real write the caller is actually trying to make."""
        grant(vor.CONSENT_PATH)
        vor.DB_PATH = Path("/nonexistent-root-only-path/vor.db")
        try:
            vor.record_interaction(
                lang="python", op="fix_symbol", mode="transform",
                system_prompt="sp", payload={"src": "x"}, response="y",
                model="deepseek-chat", tokens_in=1, tokens_out=1, ms=1,
            )
        except Exception as e:  # noqa: BLE001
            self.fail(f"record_interaction raised instead of swallowing "
                      f"the OSError: {e!r}")

    def test_record_interaction_returns_none_when_inactive(self):
        result = vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="sp", payload={"src": "x"}, response="y",
            model="deepseek-chat", tokens_in=1, tokens_out=1, ms=1,
        )
        self.assertIsNone(result)

    def test_record_interaction_returns_the_row_id_when_active(self):
        self._turn_on()
        row_id = vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="sp", payload={"src": "x"}, response="y",
            model="deepseek-chat", tokens_in=1, tokens_out=1, ms=1,
        )
        self.assertIsInstance(row_id, int)
        conn = sqlite3.connect(vor.DB_PATH)
        stored_id = conn.execute("SELECT id FROM interactions").fetchone()[0]
        conn.close()
        self.assertEqual(stored_id, row_id)

    def test_update_outcome_is_a_noop_when_inactive(self):
        # Must not raise or create a database just because a caller passed
        # through an id from before Vör was turned off mid-session.
        vor.update_outcome(1, gate_outcome="ok", porta=None)
        self.assertFalse(vor.DB_PATH.exists())

    def test_update_outcome_labels_a_previously_recorded_row(self):
        self._turn_on()
        row_id = vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="sp", payload={"src": "x"}, response="y",
            model="deepseek-chat", tokens_in=1, tokens_out=1, ms=1,
        )
        conn = sqlite3.connect(vor.DB_PATH)
        before = conn.execute(
            "SELECT gate_outcome, porta FROM interactions WHERE id = ?",
            (row_id,)).fetchone()
        conn.close()
        self.assertEqual((None, None), before)

        vor.update_outcome(row_id, gate_outcome="rebutjat", porta="single_symbol")

        conn = sqlite3.connect(vor.DB_PATH)
        after = conn.execute(
            "SELECT gate_outcome, porta FROM interactions WHERE id = ?",
            (row_id,)).fetchone()
        conn.close()
        self.assertEqual(("rebutjat", "single_symbol"), after)

    def test_update_outcome_survives_an_unwritable_database_directory(self):
        grant(vor.CONSENT_PATH)
        vor.DB_PATH = Path("/nonexistent-root-only-path/vor.db")
        try:
            vor.update_outcome(1, gate_outcome="ok", porta=None)
        except Exception as e:  # noqa: BLE001
            self.fail(f"update_outcome raised instead of swallowing the "
                      f"OSError: {e!r}")




    # Heimdall's activity moved to the operational log (log.py `heimdall`);
    # its tests live in tests/test_vor_record.py and tests/test_log.py.
    def test_vor_no_longer_creates_a_heimdall_table(self):
        self._turn_on()
        vor.record_interaction(
            lang="php", op="fix_symbol", mode="transform", system_prompt="s",
            payload={}, response="r", model="m", tokens_in=1, tokens_out=1,
            ms=1)
        conn = sqlite3.connect(vor.DB_PATH)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        self.assertNotIn("heimdall_activity", tables)


class VorContentionTest(unittest.TestCase):
    """
    Vör's write guards, against the two ways SQLite refuses a write.

    These exist because `except OSError` was the wrong class. SQLite raises
    `sqlite3.OperationalError` for "database is locked" and
    `sqlite3.DatabaseError` for an unusable file, and `sqlite3.Error`
    inherits from `Exception`, NOT from `OSError` — so both escaped the
    handler entirely. `engine.py`'s `_vor_record` calls straight through
    with no guard of its own, so what escaped surfaced as a failed patch.

    That is not an edge case for this module. `DB_PATH` is install-relative,
    so every project served by one installation shares one file, and one MCP
    server process per project writes to it concurrently.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

        self._orig_marker = vor.CONSENT_PATH
        self._orig_db = vor.DB_PATH
        vor.CONSENT_PATH = self.dir / "vor-consent.json"
        vor.DB_PATH = self.dir / "vor.db"
        grant(vor.CONSENT_PATH)
        vor._warned_this_process = False

    def tearDown(self):
        vor.CONSENT_PATH = self._orig_marker
        vor.DB_PATH = self._orig_db
        vor._warned_this_process = False

    def _one_ordinary_call(self):
        """Bring the file and its schema into existence before breaking it."""
        return vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="p", payload={"src": "x"}, response="y",
            model="m", tokens_in=1, tokens_out=1, ms=1)

    def _hold_write_lock(self):
        """
        Take an exclusive write lock on Vör's own database from a second
        connection. Vör's connection carries a 5 s busy timeout, so a call
        made while this is held waits that long before failing — these tests
        are correspondingly slow, which is the correct trade for exercising
        the real contention path rather than a simulated one.

        ONE cleanup, not two: `addCleanup` runs LIFO, so registering
        `rollback` and `close` separately closes the connection first and
        then fails rolling back a closed database.
        """
        self._one_ordinary_call()
        conn = sqlite3.connect(str(vor.DB_PATH), timeout=0.1)
        conn.execute("BEGIN EXCLUSIVE")

        def _release():
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            conn.close()

        self.addCleanup(_release)
        return conn

    def _corrupt_the_database(self):
        """
        The fast half of the same bug. A file that is not a database makes
        `executescript` raise `sqlite3.DatabaseError` immediately, with no
        busy-timeout wait — a different `sqlite3.Error` subclass reaching
        the same handler.
        """
        vor.DB_PATH.write_bytes(b"this is emphatically not a database")

    def test_record_interaction_survives_a_locked_database(self):
        self._hold_write_lock()
        # Returns None rather than raising. Before the fix this raised
        # sqlite3.OperationalError straight out through _vor_record.
        self.assertIsNone(self._one_ordinary_call())

    def test_update_outcome_survives_an_unusable_database(self):
        self._corrupt_the_database()
        # No return value to check: the assertion is that it does not raise.
        vor.update_outcome(1, gate_outcome="ok", porta=None)

    def test_append_event_and_update_applied_survive_an_unusable_database(self):
        self._corrupt_the_database()
        vor.append_event("a" * 32, "reverted", {"by": "user"})
        vor.update_applied(1, applied_patch="d", files_after=[])

    def test_record_interaction_survives_an_unusable_database(self):
        self._corrupt_the_database()
        self.assertIsNone(self._one_ordinary_call())

    def test_busy_timeout_is_set_on_the_connection(self):
        """
        The handlers above are the last resort. This is the first line:
        ordinary brief contention waits and succeeds rather than reaching
        an error path at all.
        """
        conn = vor._connect()
        self.addCleanup(conn.close)
        self.assertEqual(5000, conn.execute("PRAGMA busy_timeout").fetchone()[0])
