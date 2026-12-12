"""
Tests for mcp-bifrost-worker (mcp_bifrost/entitycli.py) — the command
that edits the entity configuration file.

The standing rule for every test in this module: it must be able to
fail.  These tests drive `main(argv)` directly with an explicit
`--config` path, so they never touch the developer's own
configuration, and they never reach a network or a model — this
command by design does neither.
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost import entitycli  # noqa: E402
from mcp_bifrost import entities  # noqa: E402


class _CliTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.cfg = self.dir / "entities.toml"
        self._saved_env = {}
        for var in ("BIFROST_WORKER_BASE_URL", "BIFROST_WORKER_MODEL",
                    "BIFROST_WORKER_API_KEY", "BIFROST_ENTITIES"):
            self._saved_env[var] = os.environ.get(var)
            os.environ.pop(var, None)

    def tearDown(self):
        for var, value in self._saved_env.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value

    def _cli(self, *args):
        # Not named `run` because unittest.TestCase.run is the method
        # the test runner itself invokes; shadowing it would break
        # every test in the class.
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            returncode = entitycli.main(["--config", str(self.cfg), *args])
        return returncode, out.getvalue(), err.getvalue()

    def _write_two_entities(self):
        self.cfg.write_text(
            "[entities.alpha]\n"
            "base_url = \"https://alpha.example.com\"\n"
            "model = \"alpha-model\"\n"
            "\n"
            "[entities.beta]\n"
            "base_url = \"https://beta.example.com\"\n"
            "model = \"beta-model\"\n"
            "\n"
            "[roles]\n"
            "transform = [\"alpha\", \"beta\"]\n"
        )


class InitTest(_CliTest):
    def test_init_creates_a_valid_file_with_all_roles(self):
        rc, out, err = self._cli("init")
        self.assertEqual(0, rc)
        self.assertTrue(self.cfg.exists())
        cfg = entities.load(self.cfg)
        self.assertEqual(set(cfg.roles.keys()), set(entities.ROLES))

    def test_init_file_has_no_literal_secret(self):
        self._cli("init")
        content = self.cfg.read_text()
        self.assertNotIn("sk-", content)
        self.assertIn("DEEPSEEK_API_KEY", content)
        # Referencing a key by variable name and never by value is the
        # property being protected.

    def test_second_init_fails_and_leaves_file_unchanged(self):
        self._cli("init")
        before = self.cfg.read_bytes()
        rc, out, err = self._cli("init")
        self.assertEqual(1, rc)
        self.assertIn("refusing to overwrite", err)
        after = self.cfg.read_bytes()
        self.assertEqual(before, after)


class ListTest(_CliTest):
    def test_list_with_no_file_is_not_an_error(self):
        rc, out, err = self._cli("list")
        self.assertEqual(0, rc)
        self.assertIn("no configuration file", out)

    def test_list_with_file_names_entity(self):
        self._write_two_entities()
        rc, out, err = self._cli("list")
        self.assertEqual(0, rc)
        self.assertIn("alpha", out)

    def test_list_with_model_env_shadows_file(self):
        self._write_two_entities()
        os.environ["BIFROST_WORKER_MODEL"] = "env-model"
        rc, out, err = self._cli("list")
        self.assertEqual(0, rc)
        self.assertIn("BIFROST_WORKER_MODEL", err)
        self.assertIn("Ignored (shadowed", out)
        self.assertIn("alpha", out)
        self.assertIn("environment", out)


class EnableDisableTest(_CliTest):
    def test_disable_then_enable_roundtrip(self):
        self._write_two_entities()
        rc, out, err = self._cli("disable", "alpha")
        self.assertEqual(0, rc)
        cfg = entities.load(self.cfg)
        self.assertFalse(cfg.entities["alpha"].enabled)
        rc, out, err = self._cli("enable", "alpha")
        self.assertEqual(0, rc)
        cfg = entities.load(self.cfg)
        self.assertTrue(cfg.entities["alpha"].enabled)

    def test_disable_affects_resolution_not_declaration(self):
        self._write_two_entities()
        self._cli("disable", "alpha")
        cfg = entities.load(self.cfg)
        self.assertEqual(cfg.roles["transform"], ["alpha", "beta"])
        self.assertEqual([e.name for e in cfg.order_for("transform")], ["beta"])
        # Disabling an entity must not silently edit the preference
        # order someone wrote; it must only be skipped when the order
        # is resolved.

    def test_enable_unknown_entity_fails_and_leaves_file(self):
        self._write_two_entities()
        before = self.cfg.read_bytes()
        rc, out, err = self._cli("enable", "nope")
        self.assertEqual(1, rc)
        self.assertIn("nope", err)
        self.assertEqual(before, self.cfg.read_bytes())


class UseTest(_CliTest):
    def test_use_sets_exact_order(self):
        self._write_two_entities()
        rc, out, err = self._cli("use", "transform", "beta", "alpha")
        self.assertEqual(0, rc)
        cfg = entities.load(self.cfg)
        self.assertEqual(cfg.roles["transform"], ["beta", "alpha"])

    def test_use_unknown_role_fails_and_leaves_file(self):
        self._write_two_entities()
        before = self.cfg.read_bytes()
        rc, out, err = self._cli("use", "bogus", "alpha")
        self.assertEqual(1, rc)
        self.assertEqual(before, self.cfg.read_bytes())

    def test_use_undefined_entity_fails_and_leaves_file(self):
        self._write_two_entities()
        before = self.cfg.read_bytes()
        rc, out, err = self._cli("use", "transform", "nope")
        self.assertEqual(1, rc)
        self.assertEqual(before, self.cfg.read_bytes())


class RoundTripTest(_CliTest):
    def test_use_preserves_all_entity_fields(self):
        self.cfg.write_text(
            "[entities.alpha]\n"
            "base_url = \"https://alpha.example.com\"\n"
            "model = \"alpha-model\"\n"
            "api_key_env = \"ALPHA_KEY\"\n"
            "timeout = 42\n"
            "\n"
            "[entities.beta]\n"
            "base_url = \"https://beta.example.com\"\n"
            "model = \"beta-model\"\n"
            "api_key_env = \"BETA_KEY\"\n"
            "timeout = 7\n"
            "\n"
            "[roles]\n"
            "transform = [\"alpha\", \"beta\"]\n"
        )
        before = entities.load(self.cfg)
        rc, out, err = self._cli("use", "transform", "beta", "alpha")
        self.assertEqual(0, rc)
        after = entities.load(self.cfg)
        for name in ("alpha", "beta"):
            b = before.entities[name]
            a = after.entities[name]
            self.assertEqual(a.base_url, b.base_url)
            self.assertEqual(a.model, b.model)
            self.assertEqual(a.api_key_env, b.api_key_env)
            self.assertEqual(a.timeout, b.timeout)
            self.assertEqual(a.enabled, b.enabled)


class AddTest(_CliTest):
    def test_add_creates_the_file_when_none_exists(self):
        rc, out, err = self._cli(
            "add", "qwen",
            "--base-url", "http://localhost:11434/v1",
            "--model", "qwen2.5-coder:7b",
        )
        self.assertEqual(0, rc)
        cfg = entities.load(self.cfg)
        self.assertIn("qwen", cfg.entities)
        ent = cfg.entities["qwen"]
        self.assertEqual(ent.base_url, "http://localhost:11434/v1")
        self.assertEqual(ent.model, "qwen2.5-coder:7b")
        for role in entities.ROLES:
            self.assertEqual(cfg.order_for(role), [ent])

    def test_add_into_an_existing_file_leaves_roles_alone(self):
        self.cfg.write_text(
            "[entities.local]\n"
            "base_url = \"http://localhost:11434/v1\"\n"
            "model = \"m\"\n"
            "\n"
            "[roles]\n"
            "transform = [\"local\"]\n"
        )
        before_roles = entities.load(self.cfg).roles
        rc, out, err = self._cli(
            "add", "extra",
            "--base-url", "http://other",
            "--model", "m2",
        )
        self.assertEqual(0, rc)
        cfg = entities.load(self.cfg)
        self.assertIn("local", cfg.entities)
        self.assertIn("extra", cfg.entities)
        self.assertEqual(cfg.roles, before_roles)

    def test_add_hints_when_the_entity_is_used_by_nothing(self):
        self.cfg.write_text(
            "[entities.local]\n"
            "base_url = \"http://localhost:11434/v1\"\n"
            "model = \"m\"\n"
            "\n"
            "[roles]\n"
            "transform = [\"local\"]\n"
        )
        rc, out, err = self._cli(
            "add", "extra",
            "--base-url", "http://other",
            "--model", "m2",
        )
        self.assertEqual(0, rc)
        self.assertIn("extra", out)
        self.assertIn("not used", out)
        self.assertIn("use", out)

    def test_duplicate_name_is_refused_and_the_file_is_unchanged(self):
        self.cfg.write_text(
            "[entities.local]\n"
            "base_url = \"http://localhost:11434/v1\"\n"
            "model = \"m\"\n"
            "\n"
            "[roles]\n"
            "transform = [\"local\"]\n"
        )
        before = self.cfg.read_bytes()
        rc, out, err = self._cli(
            "add", "local",
            "--base-url", "http://other",
            "--model", "other",
        )
        self.assertEqual(1, rc)
        self.assertIn("local", err)
        self.assertEqual(self.cfg.read_bytes(), before)

    def test_api_key_env_is_stored_by_name_only(self):
        sentinel = "SENTINEL_VALUE_12345"
        os.environ["MY_SECRET_VAR"] = sentinel
        try:
            rc, out, err = self._cli(
                "add", "remote",
                "--base-url", "https://api.example.com",
                "--model", "m",
                "--api-key-env", "MY_SECRET_VAR",
            )
            self.assertEqual(0, rc)
            cfg = entities.load(self.cfg)
            self.assertEqual(cfg.entities["remote"].api_key_env, "MY_SECRET_VAR")
            self.assertNotIn(sentinel, self.cfg.read_text())
        finally:
            os.environ.pop("MY_SECRET_VAR", None)

    def test_disabled_and_timeout_flags_are_honoured(self):
        rc, out, err = self._cli(
            "add", "slow",
            "--base-url", "http://x",
            "--model", "m",
            "--timeout", "300",
            "--disabled",
        )
        self.assertEqual(0, rc)
        cfg = entities.load(self.cfg)
        ent = cfg.entities["slow"]
        self.assertEqual(ent.timeout, 300)
        self.assertFalse(ent.enabled)
        self.assertEqual(cfg.order_for("transform"), [])

    def test_missing_required_flags_are_rejected(self):
        with self.assertRaises(SystemExit):
            self._cli("add", "qwen", "--model", "m")
        self.assertFalse(self.cfg.exists())
        # This is the test that would catch `_dump` dropping or
        # inventing a field, a mistake that has already happened once
        # in this file's history.


if __name__ == "__main__":
    unittest.main()
