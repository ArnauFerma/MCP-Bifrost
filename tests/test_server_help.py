"""`mcp-bifrost -h` must explain, not start a server that waits on stdin."""

import subprocess
import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent


class ServerHelpTest(unittest.TestCase):
    def run_server(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "mcp_bifrost.server", *args],
            cwd=_REPO, stdin=subprocess.PIPE, capture_output=True,
            text=True, timeout=10)

    def test_help_flags_print_usage_and_exit_without_starting(self):
        for flag in ("-h", "--help", "help"):
            with self.subTest(flag=flag):
                proc = self.run_server(flag)
                self.assertEqual(0, proc.returncode, proc.stderr)
                self.assertIn("claude mcp add", proc.stdout)
                self.assertIn("vor -h", proc.stdout)
                self.assertNotIn("configured from", proc.stderr)


if __name__ == "__main__":
    unittest.main()
