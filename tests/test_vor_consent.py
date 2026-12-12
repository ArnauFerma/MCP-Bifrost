"""
Per-project consent: `mcp-bifrost-vor enable | disable | status`, the
.gitignore it maintains, and the per-call banner the server prints.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from mcp_bifrost import config, vor, vorcli
from mcp_bifrost.engine import Outcome
from mcp_bifrost.server import Server


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.project = self.tmp / "my-project"
        self.project.mkdir()
        # Use the real per-project locations, not the suite's sandbox.
        orig = (vor.CONSENT_PATH, vor.DB_PATH)
        vor.CONSENT_PATH = vor.DB_PATH = None
        self.addCleanup(lambda: (setattr(vor, "CONSENT_PATH", orig[0]),
                                 setattr(vor, "DB_PATH", orig[1])))
        old_root = vor._project_root_override
        vor.set_project_root(self.project)
        self.addCleanup(vor.set_project_root, old_root)
        old_cfg = os.environ["BIFROST_CONFIG"]
        self.addCleanup(os.environ.__setitem__, "BIFROST_CONFIG", old_cfg)
        self.cfg_path = self.tmp / "config.toml"
        os.environ["BIFROST_CONFIG"] = str(self.cfg_path)

    def central(self, url="http://100.64.0.1:8797"):
        self.cfg_path.write_text(
            f'[vor]\nstore = "central"\n[central]\nurl = "{url}"\n')

    def enable(self, typed, tty=True):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = vorcli.enable(self.project, input_fn=lambda prompt: typed,
                               is_tty=lambda: tty, out=lambda s="": print(s))
        return rc, out.getvalue()

    @property
    def consent_file(self):
        return self.project / ".bifrost" / "vor-consent.json"


class EnableTest(Base):
    def test_it_refuses_without_a_terminal_and_writes_nothing(self):
        rc, out = self.enable("y", tty=False)
        self.assertEqual(3, rc)
        self.assertIn("interactive terminal", out)
        self.assertFalse(self.consent_file.exists())
        self.assertFalse(vor.is_active())

    def test_main_refuses_when_stdin_is_not_a_terminal(self):
        # The real entry point, under a test runner whose stdin is no tty.
        import sys
        self.assertFalse(sys.stdin.isatty())
        out = io.StringIO()
        with redirect_stdout(out):
            rc = vorcli.main(["enable", "--project", str(self.project)])
        self.assertEqual(3, rc)
        self.assertFalse(self.consent_file.exists())

    def test_any_other_answer_writes_nothing(self):
        for typed in ("", "n", "no", "my-project", "yy", "ok", "y es"):
            with self.subTest(typed=typed):
                rc, out = self.enable(typed)
                self.assertEqual(1, rc)
                self.assertFalse(self.consent_file.exists())
        self.assertFalse((self.project / ".gitignore").exists())

    def test_y_yes_s_si_are_accepted_case_and_space_insensitive(self):
        for typed in ("y", "Y", "yes", "YES", "s", "si", "sí", "Sí", " y \n"):
            with self.subTest(typed=typed):
                self.consent_file.unlink(missing_ok=True)
                rc, out = self.enable(typed)
                self.assertEqual(0, rc)
                self.assertTrue(self.consent_file.is_file())

    def test_the_question_names_project_and_destination(self):
        prompts = []
        vorcli.enable(self.project, input_fn=lambda p: prompts.append(p) or "n",
                      is_tty=lambda: True, out=lambda s="": None)
        self.assertEqual(
            ["Turn Vör on for my-project → local? [y/N] "], prompts)
        self.central()
        prompts.clear()
        vorcli.enable(self.project, input_fn=lambda p: prompts.append(p) or "n",
                      is_tty=lambda: True, out=lambda s="": None)
        self.assertEqual(["Turn Vör on for my-project → "
                          "http://100.64.0.1:8797? [y/N] "], prompts)

    def test_the_explanation_is_at_most_six_lines(self):
        for central in (False, True):
            with self.subTest(central=central):
                if central:
                    self.central()
                text = vorcli.explanation(self.project, config.load())
                self.assertLessEqual(len(text.splitlines()), 6)
                self.assertIn("vor off", text)
        # even with a changed destination
        self.assertLessEqual(len(vorcli.explanation(
            self.project, config.load(), changed_from="local").splitlines()), 6)

    def test_already_on_says_so_without_asking(self):
        self.enable("y")
        before = self.consent_file.read_text()
        asked = []
        out = io.StringIO()
        with redirect_stdout(out):
            rc = vorcli.enable(self.project,
                               input_fn=lambda p: asked.append(p) or "y",
                               is_tty=lambda: True, out=lambda s="": print(s))
        self.assertEqual(0, rc)
        self.assertEqual([], asked)
        self.assertIn("already on", out.getvalue())
        self.assertEqual(before, self.consent_file.read_text())

    def test_a_changed_destination_is_shown_in_the_explanation_and_asked_again(self):
        self.enable("y")
        self.central()
        asked = []
        out = io.StringIO()
        with redirect_stdout(out):
            rc = vorcli.enable(self.project,
                               input_fn=lambda p: asked.append(p) or "y",
                               is_tty=lambda: True, out=lambda s="": print(s))
        self.assertEqual(0, rc)
        self.assertEqual(1, len(asked))
        self.assertIn("destination changed: local → http://100.64.0.1:8797",
                      out.getvalue())
        self.assertEqual("central",
                         json.loads(self.consent_file.read_text())["store"])
        self.assertTrue(vor.is_active())

    def test_the_vor_console_script_is_declared(self):
        text = (Path(__file__).resolve().parent.parent
                / "pyproject.toml").read_text()
        self.assertRegex(text, r'(?m)^vor\s*=\s*"mcp_bifrost\.vorcli:vor_main"')
        self.assertTrue(callable(vorcli.vor_main))

    def test_bare_vor_is_status_and_on_off_are_aliases(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(0, vorcli.vor_main(["--project", str(self.project)]))
        self.assertIn("Vör: inactive", out.getvalue())
        # `on` has no terminal under the test runner: same refusal as enable
        with redirect_stdout(io.StringIO()):
            self.assertEqual(3, vorcli.vor_main(
                ["on", "--project", str(self.project)]))
        self.assertFalse(self.consent_file.exists())

    def test_the_right_name_writes_a_complete_private_consent_file(self):
        rc, out = self.enable("y")
        self.assertEqual(0, rc)
        self.assertTrue(self.consent_file.is_file())
        self.assertEqual(0o600, stat.S_IMODE(self.consent_file.stat().st_mode))
        self.assertEqual(
            0o700, stat.S_IMODE(self.consent_file.parent.stat().st_mode))
        rec = json.loads(self.consent_file.read_text())
        self.assertEqual(1, rec["version"])
        self.assertRegex(rec["agreed_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertTrue(rec["os_user"])
        self.assertTrue(rec["hostname"])
        self.assertEqual("my-project", rec["project"])
        self.assertEqual("local", rec["store"])
        self.assertIsNone(rec["central_url"])
        shown = vorcli.explanation(self.project, config.load())
        self.assertEqual(hashlib.sha256(shown.encode()).hexdigest(),
                         rec["explanation_sha256"])
        # What was printed is what was hashed.
        self.assertIn(shown, out)
        self.assertTrue(vor.is_active())

    def test_the_explanation_names_the_stakes(self):
        rc, out = self.enable("y")
        for needle in ("source code", "instructions", "answers", "masked",
                       "not guaranteed", "vor off"):
            self.assertIn(needle, out)
        self.assertIn(str(self.project / ".bifrost" / "vor.db"), out)
        self.assertNotIn("shipped to", out)  # local: nothing leaves

    def test_central_explanation_says_where_rows_go_and_how_to_delete(self):
        self.central()
        rc, out = self.enable("y")
        self.assertEqual(0, rc)
        self.assertIn("shipped to http://100.64.0.1:8797", out)
        self.assertIn("collector", out)
        rec = json.loads(self.consent_file.read_text())
        self.assertEqual("central", rec["store"])
        self.assertEqual("http://100.64.0.1:8797", rec["central_url"])

    def test_a_broken_config_blocks_enabling_with_the_reason(self):
        self.cfg_path.write_text('[vor]\nstore = "mars"\n')
        rc, out = self.enable("y")
        self.assertEqual(2, rc)
        self.assertIn("store must be", out)
        self.assertFalse(self.consent_file.exists())


class GitignoreTest(Base):
    def gi(self):
        return (self.project / ".gitignore").read_text()

    def test_it_is_appended_when_absent_and_said_so(self):
        rc, out = self.enable("y")
        self.assertEqual(".bifrost/\n", self.gi())
        self.assertIn("Added .bifrost/", out)

    def test_it_is_appended_after_existing_lines_without_a_trailing_newline(self):
        (self.project / ".gitignore").write_text("node_modules")
        self.enable("y")
        self.assertEqual("node_modules\n.bifrost/\n", self.gi())

    def test_it_is_left_alone_when_already_ignored(self):
        (self.project / ".gitignore").write_text("/.bifrost/\n")
        rc, out = self.enable("y")
        self.assertEqual("/.bifrost/\n", self.gi())
        self.assertIn("already ignored", out)

    def test_a_real_repo_that_ignores_it_elsewhere_is_respected(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        info = self.project / ".git" / "info" / "exclude"
        info.write_text(".bifrost/\n")
        rc, out = self.enable("y")
        self.assertFalse((self.project / ".gitignore").exists())
        self.assertIn("already ignored", out)


class DisableAndStatusTest(Base):
    def test_disable_deletes_the_consent_and_keeps_the_data(self):
        self.enable("y")
        vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="s", payload={}, response="r", model="m",
            tokens_in=1, tokens_out=1, ms=1)
        db = self.project / ".bifrost" / "vor.db"
        self.assertTrue(db.is_file())
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(0, vorcli.disable(self.project,
                                               out=lambda s="": print(s)))
        self.assertFalse(self.consent_file.exists())
        self.assertFalse(vor.is_active())
        self.assertTrue(db.is_file())
        self.assertIn("rm ", out.getvalue())

    def test_off_deletes_the_consent_without_a_prompt_in_one_line(self):
        self.enable("y")
        out = io.StringIO()
        with redirect_stdout(out):
            # no tty and no input: `off` must not need either
            rc = vorcli.vor_main(["off", "--project", str(self.project)])
        self.assertEqual(0, rc)
        self.assertFalse(self.consent_file.exists())
        self.assertFalse(vor.is_active())
        self.assertEqual(1, len(out.getvalue().strip().splitlines()))
        self.assertIn("off", out.getvalue())

    def test_off_with_data_says_how_to_delete_it(self):
        self.enable("y")
        vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="s", payload={}, response="r", model="m",
            tokens_in=1, tokens_out=1, ms=1)
        out = io.StringIO()
        with redirect_stdout(out):
            vorcli.vor_main(["off", "--project", str(self.project)])
        self.assertIn("rm ", out.getvalue())
        self.assertIn("vor.db", out.getvalue())

    def test_a_changed_destination_is_stated_with_the_fix_in_status(self):
        self.enable("y")
        self.central()
        text = "\n".join(vorcli.status_lines(self.project))
        self.assertIn("Vör: inactive", text)
        self.assertIn("destination changed to http://100.64.0.1:8797: "
                      "run `vor on`", text)
        self.assertFalse(vor.is_active())
        self.assertIn("run `vor on`", vor.inactive_reason())

    def test_no_consent_status_points_at_vor_on(self):
        self.assertIn("run `vor on`", vor.inactive_reason())

    def test_consent_in_another_project_does_not_activate_this_one(self):
        other = self.tmp / "other"
        other.mkdir()
        vor.write_consent(other / ".bifrost" / "vor-consent.json",
                          project="other", store="local", central_url=None,
                          explanation="x")
        self.assertFalse(vor.is_active())

    def test_status_lines_report_state_store_and_counts(self):
        text = "\n".join(vorcli.status_lines(self.project))
        self.assertIn("Vör: inactive", text)
        self.assertIn("store: local; destination: local", text)
        self.enable("y")
        vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="s", payload={}, response="r", model="m",
            tokens_in=1, tokens_out=1, ms=1)
        text = "\n".join(vorcli.status_lines(self.project))
        self.assertIn("Vör: active", text)
        self.assertIn("interactions=1", text)
        self.assertIn("consent:", text)

    def test_status_lines_show_unsynced_when_central(self):
        self.central()
        self.enable("y")
        vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="s", payload={}, response="r", model="m",
            tokens_in=1, tokens_out=1, ms=1)
        text = "\n".join(vorcli.status_lines(self.project))
        self.assertIn("destination: http://100.64.0.1:8797", text)
        self.assertIn("unsynced:", text)
        self.assertIn("interactions=1", text.split("unsynced:")[1])
        self.assertIn("last successful sync: never", text)


class _Engine:
    """Just enough engine for Server._call."""
    worker = None

    def fix_symbol(self, *a, **k):
        return Outcome(True, "done")

    def revert_session(self):
        return Outcome(True, "reverted")


class BannerPerCallTest(Base):
    def call(self, name, args):
        resp = Server(_Engine())._call(name, args)
        return resp["content"][0]["text"]

    def test_every_worker_backed_response_carries_the_line_while_active(self):
        self.enable("y")
        args = {"file_path": "x", "symbol_name": "f", "instruction": "i"}
        line = "Vör recording: this call's code and answer are stored (local)."
        for _ in range(3):  # not once per process
            self.assertTrue(self.call("fix_symbol", args).startswith(line))

    def test_calls_that_never_reach_the_worker_do_not_carry_it(self):
        self.enable("y")
        self.assertNotIn("Vör recording", self.call("revert_session", {}))

    def test_no_line_when_inactive_or_after_disable(self):
        args = {"file_path": "x", "symbol_name": "f", "instruction": "i"}
        self.assertNotIn("Vör recording", self.call("fix_symbol", args))
        self.enable("y")
        self.assertIn("Vör recording", self.call("fix_symbol", args))
        vorcli.disable(self.project, out=lambda s="": None)
        self.assertNotIn("Vör recording", self.call("fix_symbol", args))

    def test_the_line_names_the_central_url(self):
        self.central()
        self.enable("y")
        args = {"file_path": "x", "symbol_name": "f", "instruction": "i"}
        self.assertIn("(http://100.64.0.1:8797)",
                      self.call("fix_symbol", args))


if __name__ == "__main__":
    unittest.main()
