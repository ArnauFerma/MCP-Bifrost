"""
The one command, `vor`: its one-screen help, `vor central URL` / `vor local`
(config only, scriptable), the hint when Vör is off, and setup.sh as a thin
wrapper over `vor central`.
"""

from __future__ import annotations

import io
import os
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from mcp_bifrost import config, status, vor, vorcli

REPO = Path(__file__).resolve().parent.parent


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cfg = self.tmp / "cfg" / "config.toml"
        old = os.environ["BIFROST_CONFIG"]
        self.addCleanup(os.environ.__setitem__, "BIFROST_CONFIG", old)
        os.environ["BIFROST_CONFIG"] = str(self.cfg)

    def run_vor(self, argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        fake = io.StringIO(stdin if stdin is not None else "")
        fake.isatty = lambda: False
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(sys, "stdin", fake):
            rc = vorcli.vor_main(argv)
        return rc, out.getvalue(), err.getvalue()


class HelpTest(Base):
    def test_help_forms_are_one_screen(self):
        for form in (["-h"], ["--help"], ["help"]):
            rc, out, _ = self.run_vor(form)
            self.assertEqual(rc, 0, form)
            self.assertLessEqual(len(out.splitlines()), 15, form)
            for needle in ("vor on", "vor off", "vor central URL",
                           "vor local", "vor export FILE", "off by default",
                           ".bifrost"):
                self.assertIn(needle.lower(), out.lower(), (form, needle))

    def test_unknown_subcommand_prints_help_and_exits_2(self):
        rc, out, err = self.run_vor(["frobnicate"])
        self.assertEqual(rc, 2)
        self.assertIn("vor central URL", out + err)
        self.assertIn("frobnicate", out + err)

    def test_subcommand_help_is_still_detailed(self):
        with redirect_stdout(io.StringIO()) as out, \
                self.assertRaises(SystemExit) as cm:
            vorcli.vor_main(["central", "-h"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("--token-file", out.getvalue())


class CentralTest(Base):
    def central_args(self):
        return ["central", "http://127.0.0.1:9"]

    def test_token_from_stdin_writes_config_and_0600_token(self):
        rc, out, _ = self.run_vor(self.central_args(), stdin="s3cret\n")
        self.assertEqual(rc, 0, out)
        cfg = config.load()
        self.assertEqual((cfg.store, cfg.url), ("central", "http://127.0.0.1:9"))
        tok = self.cfg.parent / "central.token"
        self.assertEqual(tok.read_text(), "s3cret")
        self.assertEqual(stat.S_IMODE(tok.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.cfg.parent.stat().st_mode), 0o700)
        self.assertIn("vor on", out.strip().splitlines()[-1])

    def test_token_from_file(self):
        f = self.tmp / "t"
        f.write_text("filetok\n")
        rc, _, _ = self.run_vor([*self.central_args(), "--token-file", str(f)])
        self.assertEqual(rc, 0)
        self.assertEqual((self.cfg.parent / "central.token").read_text(),
                         "filetok")

    def test_empty_token_is_refused_and_writes_nothing(self):
        rc, _, err = self.run_vor(self.central_args(), stdin="\n")
        self.assertNotEqual(rc, 0)
        self.assertFalse(self.cfg.exists())

    def test_bad_url_is_refused(self):
        rc, _, _ = self.run_vor(["central", "ftp://x"], stdin="t")
        self.assertEqual(rc, 2)
        self.assertFalse(self.cfg.exists())

    def test_plain_http_to_a_public_host_is_refused_and_https_is_accepted(self):
        rc, out, _ = self.run_vor(["central", "http://example.com:8797"], stdin="t")
        self.assertEqual(rc, 2)
        self.assertIn("https://", out)
        self.assertFalse(self.cfg.exists())
        with mock.patch.object(vorcli, "_healthz", return_value=True):
            rc, _, _ = self.run_vor(["central", "https://example.com"], stdin="t")
        self.assertEqual(rc, 0)

    def test_healthz_does_not_follow_a_redirect(self):
        import http.server
        import threading
        seen = []

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Target)

        class Redirector(Target):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_address[1]}/hit")
                self.send_header("Content-Length", "0")
                self.end_headers()

        front = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirector)
        for s in (target, front):
            threading.Thread(target=s.serve_forever, daemon=True).start()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        self.assertFalse(vorcli._healthz(f"http://127.0.0.1:{front.server_address[1]}"))
        self.assertEqual([], seen)

    def test_keeps_other_keys_and_backs_up(self):
        self.cfg.parent.mkdir(parents=True)
        old = ('[vor]\nstore = "local"\nextra = "keep"\n\n[central]\n'
               'sync_interval = 30\nviewer_token_file = "~/v.tok"\n\n'
               '[other]\nlist = [1, 2]\nflag = true\n')
        self.cfg.write_text(old)
        rc, _, _ = self.run_vor(self.central_args(), stdin="t")
        self.assertEqual(rc, 0)
        data = tomllib.loads(self.cfg.read_text())
        self.assertEqual(data["vor"], {"store": "central", "extra": "keep"})
        self.assertEqual(data["central"]["sync_interval"], 30)
        self.assertEqual(data["central"]["viewer_token_file"], "~/v.tok")
        self.assertEqual(data["central"]["url"], "http://127.0.0.1:9")
        self.assertEqual(data["other"], {"list": [1, 2], "flag": True})
        self.assertEqual((self.cfg.parent / "config.toml.bak").read_text(), old)

    def test_unreachable_url_does_not_hang_and_says_so(self):
        t0 = time.monotonic()
        rc, out, err = self.run_vor(self.central_args(), stdin="t")
        self.assertLess(time.monotonic() - t0, 8)
        self.assertEqual(rc, 0)
        self.assertIn("did not answer", out + err)

    def test_prompts_with_getpass_on_a_terminal(self):
        fake = io.StringIO()
        fake.isatty = lambda: True
        with redirect_stdout(io.StringIO()), mock.patch.object(
                sys, "stdin", fake), mock.patch(
                "getpass.getpass", return_value="typed") as gp:
            rc = vorcli.vor_main(self.central_args())
        self.assertEqual(rc, 0)
        gp.assert_called_once()
        self.assertEqual((self.cfg.parent / "central.token").read_text(),
                         "typed")


class LocalTest(Base):
    def test_local_sets_store_and_leaves_tokens(self):
        self.run_vor(["central", "http://127.0.0.1:9"], stdin="keepme")
        rc, out, _ = self.run_vor(["local"])
        self.assertEqual(rc, 0)
        self.assertEqual(config.load().store, "local")
        self.assertEqual((self.cfg.parent / "central.token").read_text(),
                         "keepme")
        self.assertIn("local", out)

    def test_local_without_a_file_creates_one(self):
        rc, _, _ = self.run_vor(["local"])
        self.assertEqual(rc, 0)
        self.assertEqual(tomllib.loads(self.cfg.read_text())["vor"]["store"],
                         "local")


class HintTest(Base):
    def setUp(self):
        super().setUp()
        self.project = self.tmp / "proj"
        self.project.mkdir()
        orig = (vor.CONSENT_PATH, vor.DB_PATH)
        vor.CONSENT_PATH = vor.DB_PATH = None
        self.addCleanup(lambda: (setattr(vor, "CONSENT_PATH", orig[0]),
                                 setattr(vor, "DB_PATH", orig[1])))
        old = vor._project_root_override
        vor.set_project_root(self.project)
        self.addCleanup(vor.set_project_root, old)

    HINT = "turn on: `vor on` (details: `vor -h`)"

    def test_hint_when_off_in_status_and_bare_vor(self):
        self.assertTrue(status.vor_section(self.project).endswith(self.HINT))
        with redirect_stdout(io.StringIO()) as out, mock.patch.object(
                vorcli.config, "project_root", return_value=self.project):
            vorcli.vor_main([])
        self.assertTrue(out.getvalue().rstrip().endswith(self.HINT))

    def test_no_hint_when_on(self):
        vor.write_consent(vor.consent_path(self.project),
                          project="p", store="local", central_url=None,
                          explanation="x")
        self.assertNotIn("turn on", status.vor_section(self.project))


class SetupShTest(Base):
    def test_setup_sh_still_writes_the_same_files(self):
        home = self.tmp / "home"
        home.mkdir()
        env = {**os.environ, "HOME": str(home), "PYTHONPATH": str(REPO)}
        env.pop("BIFROST_CONFIG")
        r = subprocess.run(
            [str(REPO / "deploy/client/setup.sh"), "--url",
             "http://127.0.0.1:9"],
            input="tok123", text=True, env=env, capture_output=True,
            timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = home / ".config/bifrost"
        data = tomllib.loads((d / "config.toml").read_text())
        self.assertEqual(data["vor"]["store"], "central")
        self.assertEqual(data["central"]["url"], "http://127.0.0.1:9")
        self.assertEqual((d / "central.token").read_text(), "tok123")
        self.assertEqual(stat.S_IMODE((d / "central.token").stat().st_mode),
                         0o600)

    def test_setup_sh_requires_url(self):
        r = subprocess.run([str(REPO / "deploy/client/setup.sh")],
                           input="t", text=True, capture_output=True)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
