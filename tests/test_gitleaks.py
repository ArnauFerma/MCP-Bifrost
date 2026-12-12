"""
Heimdall's optional second pass: gitleaks over what is about to be sent.

Most of these run against a FAKE gitleaks (a small script written per test),
so they hold on every machine and can force the failures a real binary
rarely produces: a crash, a timeout, an unreadable report. One class runs
the real binary and is skipped without it.

Every test here must be able to fail: each was checked by breaking the code
it covers (see the commit that added this file).

Run: python3 -m unittest tests.test_gitleaks
"""

from __future__ import annotations

import json
import os
import random
import shutil
import stat
import string
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost import heimdall  # noqa: E402
from tests.test_scope_and_secrets import Base, ScriptedWorker  # noqa: E402

# A value the fake puts in its report's Match/Secret fields. If it ever shows
# up in a finding, a message or the log, the pass repeated what it saw.
SENTINEL = "SENTINEL_SECRET_TEXT_9f3a"

# GitHub key Heimdall redacts: what gitleaks receives must be the redacted text.
GH_KEY = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jL5"


def fake_gitleaks(directory: Path, *, report=None, rc=None, sleep=0.0,
                  raw: str | None = None, has_stdin: bool = True) -> Path:
    """
    Write an executable that behaves like `gitleaks stdin`: stores its argv
    and stdin beside itself, counts its calls, then prints `report` (a list
    of (RuleID, StartLine)) or `raw`, and exits with `rc` (default: 1 if
    the report is non-empty, else 0).
    """
    report = report or []
    body = json.dumps([{"RuleID": r, "StartLine": ln, "Match": SENTINEL,
                        "Secret": SENTINEL} for r, ln in report])
    out = raw if raw is not None else body
    code = rc if rc is not None else (1 if report else 0)
    script = directory / "gitleaks"
    script.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, sys, time
        from pathlib import Path
        here = Path(__file__).parent
        if sys.argv[1:2] == ["version"]:
            print("8.0.0-fake"); sys.exit(0)
        if sys.argv[1:] == ["stdin", "--help"]:
            sys.exit({0 if has_stdin else 1!r})
        calls = here / "calls"
        calls.write_text(str(int(calls.read_text()) + 1 if calls.exists() else 1))
        (here / "argv.json").write_text(json.dumps(sys.argv[1:]))
        (here / "stdin.txt").write_bytes(sys.stdin.buffer.read())
        time.sleep({sleep!r})
        sys.stdout.write({out!r})
        sys.exit({code!r})
        """))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def calls(directory: Path) -> int:
    f = directory / "calls"
    return int(f.read_text()) if f.exists() else 0


class FakeBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def gl(self, **kw) -> heimdall.Gitleaks:
        return heimdall.Gitleaks(str(fake_gitleaks(self.dir, **kw)))


class ScanTest(FakeBase):
    def test_findings_map_back_to_the_part_and_its_own_line(self):
        # src is 2 lines, context 0 is 3 lines, the instruction 1.
        g = self.gl(report=[("rule-a", 2), ("rule-b", 5), ("rule-c", 6)])
        found = g.scan([("", "a\nb\n"), (" [context 0]", "c\nd\ne"),
                        (" [instruction]", "f")])
        self.assertEqual(
            [(f.pattern, f.line, f.hint) for f in found],
            [("gitleaks:rule-a", 2, "gitleaks rule rule-a"),
             ("gitleaks:rule-b", 3, "gitleaks rule rule-b [context 0]"),
             ("gitleaks:rule-c", 1, "gitleaks rule rule-c [instruction]")])

    def test_one_invocation_with_redact_and_all_parts_on_stdin(self):
        g = self.gl()
        self.assertEqual(g.scan([("", "x = 1"), (" [context 0]", "y = 2")]), [])
        self.assertEqual(calls(self.dir), 1)
        argv = json.loads((self.dir / "argv.json").read_text())
        self.assertEqual(argv[0], "stdin")
        self.assertIn("--redact", argv)
        self.assertEqual((self.dir / "stdin.txt").read_text(), "x = 1\ny = 2\n")

    def test_what_gitleaks_saw_is_never_repeated(self):
        g = self.gl(report=[("rule-a", 1)])
        found = g.scan([("", "anything")])
        self.assertTrue(found)
        text = heimdall.describe(found) + repr(found)
        self.assertNotIn(SENTINEL, text)
        self.assertIsNone(found[0].span)

    def test_project_config_is_passed_and_gitleaks_env_is_not(self):
        cfg = self.dir / ".gitleaks.toml"
        cfg.write_text("")
        fake_gitleaks(self.dir)
        g = heimdall.Gitleaks(str(self.dir / "gitleaks"), config=cfg)
        with mock.patch.dict(os.environ, {"GITLEAKS_CONFIG": "/elsewhere"}):
            g.scan([("", "x")])
        argv = json.loads((self.dir / "argv.json").read_text())
        self.assertEqual(argv[argv.index("--config") + 1], str(cfg))

    def test_empty_parts_cost_nothing(self):
        g = self.gl()
        self.assertEqual(g.scan([("", ""), (" [instruction]", "")]), [])
        self.assertEqual(calls(self.dir), 0)


class FailClosedTest(FakeBase):
    def assertFailsClosed(self, found):
        self.assertEqual([f.pattern for f in found], ["gitleaks-error"])

    def test_unexpected_exit_status(self):
        self.assertFailsClosed(self.gl(rc=2).scan([("", "x")]))

    def test_unreadable_report(self):
        self.assertFailsClosed(self.gl(raw="not json", rc=0).scan([("", "x")]))

    def test_leaks_reported_but_none_listed(self):
        self.assertFailsClosed(self.gl(raw="[]", rc=1).scan([("", "x")]))

    def test_timeout(self):
        fake_gitleaks(self.dir, sleep=5)
        g = heimdall.Gitleaks(str(self.dir / "gitleaks"), timeout=0.5)
        self.assertFailsClosed(g.scan([("", "x")]))

    def test_binary_gone(self):
        g = heimdall.Gitleaks(str(self.dir / "no-such-gitleaks"))
        self.assertFailsClosed(g.scan([("", "x")]))


class ModeTest(FakeBase):
    def test_off_is_off_even_when_installed(self):
        fake_gitleaks(self.dir)
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
            self.assertIsNone(heimdall.Gitleaks.from_mode("off"))

    def test_auto_uses_it_when_on_path_and_skips_it_when_not(self):
        fake_gitleaks(self.dir)
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
            self.assertIsNotNone(heimdall.Gitleaks.from_mode(None))
        empty = self.dir / "empty"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            self.assertIsNone(heimdall.Gitleaks.from_mode("auto"))

    def test_required_without_the_binary_refuses(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
            with self.assertRaises(RuntimeError):
                heimdall.Gitleaks.from_mode("required")

    def test_a_gitleaks_without_stdin_is_not_used(self):
        # Ubuntu's packaged 8.16: exits 1 with an empty report on every call.
        # Used anyway, fail-closed would refuse every send.
        fake_gitleaks(self.dir, has_stdin=False)
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
            g, why = heimdall.Gitleaks.resolve("auto")
            self.assertIsNone(g)
            self.assertIn("too old", why)
            with self.assertRaises(RuntimeError):
                heimdall.Gitleaks.resolve("required")

    def test_unknown_mode_refuses(self):
        with self.assertRaises(ValueError):
            heimdall.Gitleaks.from_mode("ture")

    def test_project_gitleaks_toml_is_picked_up(self):
        fake_gitleaks(self.dir)
        root = self.dir / "proj"
        root.mkdir()
        (root / ".gitleaks.toml").write_text("")
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
            g = heimdall.Gitleaks.from_mode("auto", root)
        self.assertEqual(g.config, root / ".gitleaks.toml")


class PayloadTest(FakeBase):
    def test_redacted_text_is_what_gitleaks_scans(self):
        g = self.gl()
        src = f'token = "{GH_KEY}"\n'
        _s, _c, _i, vault, blocked = heimdall.redact_payload_full(
            src, None, "do it", entropy=False, external=g)
        self.assertEqual((blocked, len(vault)), ([], 1))
        sent = (self.dir / "stdin.txt").read_text()
        self.assertNotIn(GH_KEY, sent)
        self.assertIn("__BIFROST_SECRET_0__", sent)

    def test_a_gitleaks_finding_blocks_the_redacted_payload(self):
        g = self.gl(report=[("postman-api-token", 1)])
        *_, blocked = heimdall.redact_payload_full(
            "x = 1\n", None, None, entropy=False, external=g)
        self.assertEqual([f.pattern for f in blocked],
                         ["gitleaks:postman-api-token"])

    def test_not_run_when_heimdall_already_blocks(self):
        g = self.gl()
        *_, blocked = heimdall.redact_payload_full(
            '{"type": "service_account"}\n', None, None, entropy=False,
            external=g)
        self.assertTrue(blocked)
        self.assertEqual(calls(self.dir), 0)

    def test_scan_payload_includes_the_pass(self):
        g = self.gl(report=[("rule-a", 1)])
        found = heimdall.scan_payload("x\n", ["y"], entropy=False,
                                      intent="z", external=g)
        self.assertEqual([f.pattern for f in found], ["gitleaks:rule-a"])


class EngineTest(Base):
    """The pass sits in front of the worker, on the write and read paths."""

    def setUp(self):
        super().setUp()
        self.gdir = self.tmp / "bin"
        self.gdir.mkdir()

    def test_write_path_refuses_and_the_worker_is_never_called(self):
        g = heimdall.Gitleaks(str(fake_gitleaks(
            self.gdir, report=[("postman-api-token", 1)])))
        worker = ScriptedWorker()
        p = self.committed("m.py", "def f():\n    return 1\n")
        out = self.engine(worker, gitleaks=g).fix_symbol(
            str(p), "f", "return 2")
        self.assertFalse(out.ok)
        self.assertEqual(out.gate, "heimdall")
        self.assertIn("gitleaks:postman-api-token", out.message)
        self.assertEqual(worker.payloads, [])
        self.assertNotIn(SENTINEL, self.log_text())

    def test_read_path_refuses_too(self):
        g = heimdall.Gitleaks(str(fake_gitleaks(
            self.gdir, report=[("slack-app-token", 1)])))
        worker = ScriptedWorker(lambda p: "an answer")
        p = self.committed("m.py", "def f():\n    return 1\n")
        out = self.engine(worker, gitleaks=g).describe_symbol(str(p), "f")
        self.assertFalse(out.ok)
        self.assertEqual(out.gate, "heimdall")
        self.assertEqual(worker.payloads, [])

    def test_clean_pass_lets_the_write_through(self):
        g = heimdall.Gitleaks(str(fake_gitleaks(self.gdir)))
        worker = ScriptedWorker(lambda p: "def f():\n    return 2")
        p = self.committed("m.py", "def f():\n    return 1\n")
        out = self.engine(worker, gitleaks=g).fix_symbol(
            str(p), "f", "return 2")
        self.assertTrue(out.ok, out.message)
        self.assertEqual(calls(self.gdir), 1)

    def test_status_says_which_passes_run(self):
        g = heimdall.Gitleaks(str(fake_gitleaks(self.gdir)))
        on = self.engine(ScriptedWorker(), gitleaks=g).status().message
        self.assertIn("Heimdall + gitleaks 8.0.0-fake", on)
        off = self.engine(ScriptedWorker(),
                          gitleaks_off="no `gitleaks` on PATH").status().message
        self.assertIn("Heimdall only (gitleaks pass off: no `gitleaks` on PATH)",
                      off)


def _rand(rng, n, alphabet=string.ascii_letters + string.digits):
    return "".join(rng.choice(alphabet) for _ in range(n))


@unittest.skipUnless(shutil.which("gitleaks"),
                     "requires the gitleaks binary (https://github.com/gitleaks/gitleaks)")
class RealGitleaksTest(unittest.TestCase):
    """The reason the pass exists: shapes Heimdall's own list does not know."""

    def test_catches_what_heimdall_alone_lets_through(self):
        rng = random.Random(11)
        hexd = "0123456789abcdef"
        tokens = {
            "postman-api-token":
                f"PMAK-{_rand(rng, 24, hexd)}-{_rand(rng, 34, hexd)}",
            "slack-app-token":
                f"xapp-1-A{_rand(rng, 10, string.ascii_uppercase + string.digits)}"
                f"-{_rand(rng, 13, string.digits)}-{_rand(rng, 64, hexd)}",
        }
        g = heimdall.Gitleaks.from_mode("required")
        for rule, token in tokens.items():
            src = f"h = '{token}'\n"
            with self.subTest(rule=rule):
                # No pattern of Heimdall's knows the shape. (The entropy
                # check may or may not catch a given random draw, which is
                # exactly why it is not relied on here.)
                self.assertEqual(heimdall.scan(src.encode(), entropy=False), [])
                *_, blocked = heimdall.redact_payload_full(
                    src, None, None, entropy=False, external=g)
                self.assertEqual([f.pattern for f in blocked],
                                 [f"gitleaks:{rule}"])

    def test_heimdall_placeholders_are_not_flagged(self):
        g = heimdall.Gitleaks.from_mode("required")
        src = ('api_key = "__BIFROST_SECRET_0__"\n'
               '$password = "__BIFROST_SECRET_12__";\n'
               'Authorization: Bearer __BIFROST_SECRET_3__\n')
        self.assertEqual(g.scan([("", src)]), [])


if __name__ == "__main__":
    unittest.main()
