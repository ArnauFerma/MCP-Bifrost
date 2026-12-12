"""The global configuration (mcp_bifrost/config.py)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from mcp_bifrost import config


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "config.toml"
        old = os.environ["BIFROST_CONFIG"]
        self.addCleanup(os.environ.__setitem__, "BIFROST_CONFIG", old)
        os.environ["BIFROST_CONFIG"] = str(self.path)

    def write(self, text: str) -> config.Config:
        self.path.write_text(text, encoding="utf-8")
        return config.load()

    def test_a_missing_file_means_the_defaults(self):
        cfg = config.load()
        self.assertIsNone(cfg.error)
        self.assertEqual("local", cfg.store)
        self.assertFalse(cfg.central)
        self.assertEqual("local", cfg.destination)
        self.assertEqual(60, cfg.sync_interval)

    def test_a_central_configuration_is_read(self):
        cfg = self.write(
            '[vor]\nstore = "central"\n'
            '[central]\nurl = "http://100.64.0.1:8797/"\n'
            'token_file = "~/.config/bifrost/central.token"\n'
            'viewer_token_file = "/etc/viewer"\nsync_interval = 15\n')
        self.assertIsNone(cfg.error)
        self.assertTrue(cfg.central)
        self.assertEqual("http://100.64.0.1:8797", cfg.url)  # no trailing /
        self.assertEqual(15, cfg.sync_interval)
        self.assertEqual(Path("/etc/viewer"), cfg.viewer_token_file)
        self.assertEqual(Path.home() / ".config/bifrost/central.token",
                         cfg.token_file)
        self.assertEqual("http://100.64.0.1:8797", cfg.destination)

    def test_a_changed_file_is_picked_up(self):
        self.assertEqual("local", self.write('[vor]\nstore = "local"\n').store)
        cfg = self.write('[vor]\nstore = "central"\n'
                         '[central]\nurl = "https://h:1"\nsync_interval = 99\n')
        self.assertEqual("central", cfg.store)

    def test_invalid_values_give_a_clear_error_not_an_exception(self):
        for text, needle in (
            ('[vor]\nstore = "everywhere"\n', "store must be"),
            ('[vor]\nstore = "central"\n', "needs [central] url"),
            ('[central]\nurl = "ftp://x"\n', "http(s) URL"),
            ('[central]\nurl = "https://h:1"\nsync_interval = 0\n',
             "sync_interval"),
            ('[central]\nurl = "https://h:1"\nsync_interval = "soon"\n',
             "sync_interval"),
            ('[vor\nstore =', "not valid TOML"),
        ):
            with self.subTest(text=text):
                cfg = self.write(text)
                self.assertIn(needle, cfg.error)
                self.assertIn(str(self.path), cfg.error)
                self.assertFalse(cfg.central)

    def test_plain_http_only_for_loopback_tailscale_and_ts_net(self):
        for url in ("http://127.0.0.1:8797", "http://127.9.9.9", "http://[::1]:8797",
                    "http://localhost:8797", "http://100.64.0.1:8797",
                    "http://100.127.255.254", "http://box.tail1234.ts.net:8797",
                    "https://example.com", "https://8.8.8.8:8797"):
            with self.subTest(url=url):
                self.assertIsNone(config.url_problem(url), url)
                cfg = self.write(f'[central]\nurl = "{url}"\n')
                self.assertIsNone(cfg.error, url)
        for url in ("http://example.com", "http://192.168.1.5:8797", "http://10.0.0.1",
                    "http://100.63.255.255", "http://100.128.0.1", "http://8.8.8.8",
                    "http://evil.ts.net.example.com", "http://ts.net", "ftp://localhost"):
            with self.subTest(url=url):
                self.assertIsNotNone(config.url_problem(url), url)
                cfg = self.write(f'[central]\nurl = "{url}"\n')
                self.assertIn("central", cfg.error)
                self.assertIn(url, cfg.error)
        self.assertIn("https://", config.url_problem("http://example.com"))

    def test_read_token_strips_and_reports_missing(self):
        tok = self.dir / "t"
        tok.write_text("  abc123\n")
        self.assertEqual("abc123", config.read_token(tok))
        self.assertIsNone(config.read_token(self.dir / "nope"))
        tok.write_text("\n")
        self.assertIsNone(config.read_token(tok))


if __name__ == "__main__":
    unittest.main()
