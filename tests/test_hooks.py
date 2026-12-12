"""
Tests for the PreToolUse nudge and its settings.json wiring.

The scenario that motivates this file: a client lists mcp-bifrost's tools
only by name until something asks for the schema, and nothing about
repeating a manual edit prompts that ask on its own. `init_hook` is the fix
that ships with the package rather than living only in one person's global
config — these tests are mostly about it being safe to run against a
settings.json that already has other things in it.
"""

from __future__ import annotations

import io
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost.hooks import MARKER, hook_guard_output, init_hook  # noqa: E402
from mcp_bifrost.server import main  # noqa: E402


class HookGuardOutputTests(unittest.TestCase):

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _payload(self, tool="Edit"):
        return {"tool_name": tool, "tool_input": {"file_path": str(self.dir / "notes.txt")}}

    def test_shape(self):
        (self.dir / ".mcp.json").write_text(json.dumps({"mcpServers": {"bifrost": {"command": "python3"}}}))
        out = hook_guard_output(self._payload())
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"],
                         "PreToolUse")
        self.assertIn("mcp__bifrost__",
                      out["hookSpecificOutput"]["additionalContext"])

    def test_no_reminder_outside_a_bifrost_project(self):
        """The hook is global; the reminder names tools that do not exist in a project that never registered this server."""
        for tool in ("Edit", "Write"):
            out = hook_guard_output(self._payload(tool))
            self.assertNotIn("additionalContext", out["hookSpecificOutput"])
            self.assertNotIn("permissionDecision", out["hookSpecificOutput"])

    def test_no_reminder_with_no_payload(self):
        out = hook_guard_output()
        self.assertNotIn("additionalContext", out["hookSpecificOutput"])


class HookGuardDenyTests(unittest.TestCase):
    """
    RF-13's mechanical gate: `Write` to a file that does not exist, in a
    directory where >=3 siblings already share its extension, is denied
    rather than merely nudged — the one trigger the hook payload alone can
    prove without any judgment call.
    """

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _write_payload(self, file_path) -> dict:
        return {"tool_name": "Write", "tool_input": {"file_path": str(file_path)}}

    def _register_bifrost(self):
        (self.dir / ".mcp.json").write_text(json.dumps({"mcpServers": {"bifrost": {"command": "python3"}}}))

    def test_never_denies_a_new_file_in_a_project_that_does_not_register_bifrost(self):
        """C3: the hook is installed globally, and with no .mcp.json registering this server there is no override either, so the gate must not fire at all."""
        for name in ("alpha.py", "beta.py", "gamma.py"):
            (self.dir / name).write_text("# fixture\n")
        target = self.dir / "delta.py"

        out = hook_guard_output(self._write_payload(target))

        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])

    def test_ignores_an_mcp_json_that_registers_other_servers_only(self):
        (self.dir / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
        for name in ("alpha.py", "beta.py", "gamma.py"):
            (self.dir / name).write_text("# fixture\n")

        out = hook_guard_output(self._write_payload(self.dir / "delta.py"))

        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])

    def test_denies_a_new_file_matching_an_established_pattern(self):
        self._register_bifrost()
        for name in ("alpha.py", "beta.py", "gamma.py"):
            (self.dir / name).write_text("# fixture\n")
        target = self.dir / "delta.py"

        out = hook_guard_output(self._write_payload(target))

        spec = out["hookSpecificOutput"]
        self.assertEqual(spec.get("permissionDecision"), "deny")
        self.assertIn("create_file", spec["permissionDecisionReason"])
        self.assertIn("delta.py", spec["permissionDecisionReason"])

    def test_names_the_most_similarly_named_sibling_as_model_from(self):
        self._register_bifrost()
        (self.dir / "widget_alpha.py").write_text("# fixture\n")
        (self.dir / "widget_beta.py").write_text("# fixture\n")
        (self.dir / "totally_unrelated.py").write_text("# fixture\n")
        target = self.dir / "widget_gamma.py"

        out = hook_guard_output(self._write_payload(target))

        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("widget_", reason)
        self.assertNotIn("totally_unrelated.py", reason)

    def test_override_is_also_consumed_by_the_sibling_gate(self):
        """The sibling gate's own override check — the mechanism the module's docstring always claimed both triggers had, closing the gap where the marker was only ever wired into the adapted-file-edit trigger."""
        (self.dir / ".mcp.json").write_text(json.dumps({"mcpServers": {"bifrost": {"command": "python3"}}}))
        (self.dir / "alpha.py").write_text("# fixture\n")
        (self.dir / "beta.py").write_text("# fixture\n")
        (self.dir / "gamma.py").write_text("# fixture\n")
        marker_dir = self.dir / ".bifrost"
        marker_dir.mkdir()
        marker = marker_dir / "hook-override"
        marker.touch()
        target = self.dir / "delta.py"

        self.assertIsNone(hook_guard_output(self._write_payload(target))["hookSpecificOutput"].get("permissionDecision"))
        self.assertFalse(marker.exists())
        self.assertEqual(hook_guard_output(self._write_payload(target))["hookSpecificOutput"].get("permissionDecision"), "deny")

    def test_stays_advisory_below_the_sibling_threshold(self):
        self._register_bifrost()
        (self.dir / "alpha.py").write_text("# fixture\n")
        (self.dir / "beta.py").write_text("# fixture\n")  # only 2, need 3
        target = self.dir / "gamma.py"

        out = hook_guard_output(self._write_payload(target))

        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])
        self.assertIn("additionalContext", out["hookSpecificOutput"])

    def test_stays_advisory_when_the_target_already_exists(self):
        for name in ("alpha.py", "beta.py", "gamma.py"):
            (self.dir / name).write_text("# fixture\n")
        target = self.dir / "alpha.py"  # already exists — this is an edit

        out = hook_guard_output(self._write_payload(target))

        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])

    def test_stays_advisory_for_a_different_extension(self):
        for name in ("alpha.py", "beta.py", "gamma.py"):
            (self.dir / name).write_text("# fixture\n")
        target = self.dir / "config.json"  # no .json siblings

        out = hook_guard_output(self._write_payload(target))

        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])

    def test_stays_advisory_for_an_unadapted_extension(self):
        """The sibling gate must not fire for an extension create_file has no adapter for — denying a new Markdown file among Markdown siblings would block the Write and then name a tool that cannot produce it."""
        for name in ("alpha.md", "beta.md", "gamma.md"):
            (self.dir / name).write_text("# fixture\n")
        target = self.dir / "delta.md"

        out = hook_guard_output(self._write_payload(target))

        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])

    def test_stays_advisory_for_a_non_write_tool(self):
        for name in ("alpha.py", "beta.py", "gamma.py"):
            (self.dir / name).write_text("# fixture\n")
        target = self.dir / "delta.py"
        payload = {"tool_name": "Edit", "tool_input": {"file_path": str(target)}}

        out = hook_guard_output(payload)

        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])

    def test_stays_advisory_with_no_payload_at_all(self):
        out = hook_guard_output(None)
        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])


class AdaptedFileDenyTests(unittest.TestCase):
    """
    the gate the field evidence demanded — an existing .php/.py file inside a project whose .mcp.json registers this server. RF-13's new-file gate never fired for these, so every hand-edited switch case and method rewrite in the incident got only advisory text.
    """

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".mcp.json").write_text(json.dumps({"mcpServers": {"bifrost": {"command": "python3"}}}))
        (self.root / "src").mkdir()
        self.src = self.root / "src" / "calc.php"
        self.src.write_text("<?php\n")

    def _decision(self, payload):
        return hook_guard_output(payload)["hookSpecificOutput"].get("permissionDecision")

    def _edit(self, path, **extra):
        return {"tool_name": "Edit", "tool_input": {"file_path": str(path)}, **extra}

    def test_denies_an_edit_to_an_existing_adapted_file(self):
        self.assertEqual(self._decision(self._edit(self.src)), "deny")

    def test_reason_names_the_tool_for_each_shape(self):
        reason = hook_guard_output(self._edit(self.src))["hookSpecificOutput"]["permissionDecisionReason"]
        for shape in ("insert_case", "insert_symbol", "fix_symbol", "fix_range", "patch_group"):
            self.assertIn(shape, reason)

    def test_scoped_to_projects_that_register_the_server(self):
        # this is the guarantee that the globally installed hook cannot hold unrelated projects hostage
        with TemporaryDirectory() as other:
            other_root = Path(other)
            (other_root / "calc.php").write_text("<?php\n")
            self.assertIsNone(self._decision(self._edit(other_root / "calc.php")))

    def test_only_adapted_extensions(self):
        js = self.root / "src" / "app.rb"
        js.write_text("// fixture\n")
        self.assertIsNone(self._decision(self._edit(js)))

    def test_only_edit_and_write_tools(self):
        payload = {"tool_name": "Read", "tool_input": {"file_path": str(self.src)}}
        self.assertIsNone(self._decision(payload))

    def test_resolves_a_relative_path_against_cwd(self):
        payload = self._edit("calc.php", cwd=str(self.root / "src"))
        self.assertEqual(self._decision(payload), "deny")

    def test_resolves_a_relative_path_with_no_cwd_in_the_payload(self):
        old_cwd = os.getcwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(self.root / "src")
        payload = {"tool_name": "Edit", "tool_input": {"file_path": "calc.php"}}
        self.assertEqual(self._decision(payload), "deny")

    def test_an_empty_cwd_is_treated_as_absent(self):
        old_cwd = os.getcwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(self.root / "src")
        payload = {"tool_name": "Edit", "tool_input": {"file_path": "calc.php"}, "cwd": ""}
        self.assertEqual(self._decision(payload), "deny")

    def test_the_payloads_cwd_wins_over_the_hook_processs_own(self):
        old_cwd = os.getcwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(Path(self._tmp.name).parent)
        payload = {"tool_name": "Edit", "tool_input": {"file_path": "calc.php"}, "cwd": str(self.root / "src")}
        self.assertEqual(self._decision(payload), "deny")

    def test_a_relative_path_below_the_cwd_still_finds_the_project_root(self):
        old_cwd = os.getcwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(self.root)
        payload = {"tool_name": "Edit", "tool_input": {"file_path": "src/calc.php"}}
        self.assertEqual(self._decision(payload), "deny")

    def test_override_is_consumed_by_one_edit(self):
        override_dir = self.root / ".bifrost"
        override_dir.mkdir()
        marker = override_dir / "hook-override"
        marker.touch()
        self.assertIsNone(self._decision(self._edit(self.src)))
        self.assertFalse(marker.exists())
        self.assertEqual(self._decision(self._edit(self.src)), "deny")

    def test_write_to_an_existing_adapted_file_is_also_denied(self):
        payload = {"tool_name": "Write", "tool_input": {"file_path": str(self.src)}}
        self.assertEqual(self._decision(payload), "deny")

    def _js(self, relative, content="// fixture\nfunction foo() { return 1; }\n"):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_node_modules_js_is_not_denied(self):
        path = self._js("node_modules/pkg/index.js")
        self.assertIsNone(self._decision(self._edit(path)))

    def test_dist_js_is_not_denied(self):
        path = self._js("dist/bundle.js")
        self.assertIsNone(self._decision(self._edit(path)))

    def test_build_js_is_not_denied(self):
        path = self._js("build/output.js")
        self.assertIsNone(self._decision(self._edit(path)))

    def test_vendor_js_is_not_denied(self):
        path = self._js("vendor/lib.js")
        self.assertIsNone(self._decision(self._edit(path)))

    def test_min_js_is_not_denied(self):
        path = self._js("src/app.min.js")
        self.assertIsNone(self._decision(self._edit(path)))

    def test_minified_shaped_content_is_not_denied(self):
        path = self._js("src/bundle.js", content="var x=1;" * 50)
        self.assertIsNone(self._decision(self._edit(path)))

    def test_an_ordinary_first_party_module_is_still_denied(self):
        path = self._js("src/widget.js")
        self.assertEqual(self._decision(self._edit(path)), "deny")


class ConsentGuardTests(unittest.TestCase):
    """Agents may not write the Vör consent file or run the consent commands."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _spec(self, tool, **tool_input):
        return hook_guard_output(
            {"tool_name": tool, "tool_input": tool_input})["hookSpecificOutput"]

    def _denied(self, spec) -> bool:
        return spec.get("permissionDecision") == "deny"

    def test_every_edit_tool_is_denied_on_the_consent_file_anywhere(self):
        target = str(self.dir / ".bifrost" / "vor-consent.json")  # no .mcp.json here
        for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            key = "notebook_path" if tool == "NotebookEdit" else "file_path"
            spec = self._spec(tool, **{key: target})
            self.assertTrue(self._denied(spec), tool)
            self.assertIn("vor on", spec["permissionDecisionReason"])

    def test_the_one_shot_override_neither_lets_it_through_nor_is_consumed(self):
        (self.dir / ".mcp.json").write_text(json.dumps({"mcpServers": {"bifrost": {}}}))
        marker = self.dir / ".bifrost" / "hook-override"
        marker.parent.mkdir()
        marker.write_text("")
        spec = self._spec("Write", file_path=str(self.dir / ".bifrost" / "vor-consent.json"))
        self.assertTrue(self._denied(spec))
        self.assertTrue(marker.exists())

    def test_other_files_in_bifrost_dir_are_not_denied_by_this_rule(self):
        spec = self._spec("Write", file_path=str(self.dir / ".bifrost" / "vor.db.txt"))
        self.assertFalse(self._denied(spec))

    def test_bash_denied_commands(self):
        for cmd in ("vor on", "vor enable", "vor forget", "vor forget --yes",
                    "cd x && vor on", "mcp-bifrost-vor enable", "mcp-bifrost-vor on",
                    "mcp-bifrost-vor forget", "echo {} > .bifrost/vor-consent.json",
                    "cat ~/p/.bifrost/vor-consent.json", "rm vor-consent.json"):
            spec = self._spec("Bash", command=cmd)
            self.assertTrue(self._denied(spec), cmd)
            self.assertIn("terminal", spec["permissionDecisionReason"])

    def test_bash_allowed_commands_and_no_reminder(self):
        (self.dir / ".mcp.json").write_text(json.dumps({"mcpServers": {"bifrost": {}}}))
        for cmd in ("vor", "vor off", "vor export", "vor -h", "vor status",
                    "python3 -m unittest tests/test_vorcli.py", "grep vor README.md",
                    "ls", "pytest tests/test_vor_consent.py", "git log --oneline"):
            out = hook_guard_output({"tool_name": "Bash", "cwd": str(self.dir),
                                     "tool_input": {"command": cmd}})
            self.assertEqual(out, {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}, cmd)

    def test_bash_override_does_not_apply(self):
        (self.dir / ".mcp.json").write_text(json.dumps({"mcpServers": {"bifrost": {}}}))
        marker = self.dir / ".bifrost" / "hook-override"
        marker.parent.mkdir()
        marker.write_text("")
        spec = self._spec("Bash", command="vor forget")
        self.assertTrue(self._denied(spec))
        self.assertTrue(marker.exists())


class InitHookBashTests(unittest.TestCase):

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / ".claude" / "settings.json"

    def test_adds_a_bash_entry_running_the_same_command(self):
        init_hook(self.path)
        data = json.loads(self.path.read_text())
        blocks = [b for b in data["hooks"]["PreToolUse"]
                  if "Bash" in b["matcher"].split("|")
                  and any(h["command"] == MARKER for h in b["hooks"])]
        self.assertEqual(len(blocks), 1)

    def test_bash_entry_is_idempotent_and_keeps_existing_bash_hooks(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "graphify hook-guard"}]}]}}))
        init_hook(self.path)
        init_hook(self.path)
        pre = json.loads(self.path.read_text())["hooks"]["PreToolUse"]
        bash = [h["command"] for b in pre if "Bash" in b["matcher"].split("|")
                for h in b["hooks"]]
        self.assertIn("graphify hook-guard", bash)
        self.assertEqual(bash.count(MARKER), 1)
        self.assertEqual(sum(h["command"] == MARKER for b in pre for h in b["hooks"]), 3)
        self.assertTrue(any(b["matcher"] == "MultiEdit|NotebookEdit" for b in pre))


class AdaptedExtensionsSyncTests(unittest.TestCase):
    """
    hooks.ADAPTED_EXTENSIONS is duplicated rather than imported, because hooks.py is loaded on every Edit and Write in the session and mcp_bifrost.engine pulls the worker, the gates and the patcher in behind it. This test is what makes that duplication safe: add an adapter and forget the constant, and it fails here rather than silently letting the new language through ungated.
    """

    def test_matches_the_adapter_registry(self):
        import mcp_bifrost.engine
        from mcp_bifrost.hooks import ADAPTED_EXTENSIONS
        registered = set()
        for adapter in mcp_bifrost.engine.ADAPTERS.values():
            registered.update(adapter.extensions)
        self.assertEqual(registered, set(ADAPTED_EXTENSIONS))


class InitHookTests(unittest.TestCase):

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / ".claude" / "settings.json"

    def _block(self, data: dict) -> dict:
        for block in data["hooks"]["PreToolUse"]:
            if block["matcher"] == "Edit|Write":
                return block
        raise AssertionError("no Edit|Write matcher written")

    def test_creates_file_and_directory(self):
        init_hook(self.path)
        self.assertTrue(self.path.exists())
        data = json.loads(self.path.read_text())
        commands = [h["command"] for h in self._block(data)["hooks"]]
        self.assertIn(MARKER, commands)

    def test_idempotent(self):
        init_hook(self.path)
        init_hook(self.path)
        data = json.loads(self.path.read_text())
        commands = [h["command"] for h in self._block(data)["hooks"]]
        self.assertEqual(commands.count(MARKER), 1)

    def test_preserves_unrelated_settings(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({
            "theme": "dark",
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash|Grep",
                     "hooks": [{"type": "command", "command": "some-other-tool"}]},
                ]
            },
        }))

        init_hook(self.path)

        data = json.loads(self.path.read_text())
        self.assertEqual(data["theme"], "dark")
        bash_block = next(b for b in data["hooks"]["PreToolUse"]
                          if b["matcher"] == "Bash|Grep")
        self.assertEqual(bash_block["hooks"][0]["command"], "some-other-tool")
        self.assertIn(MARKER,
                      [h["command"] for h in self._block(data)["hooks"]])

    def test_preserves_other_hooks_on_the_same_matcher(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Edit|Write",
                     "hooks": [{"type": "command", "command": "graphify hook-guard"}]},
                ]
            },
        }))

        init_hook(self.path)

        data = json.loads(self.path.read_text())
        commands = [h["command"] for h in self._block(data)["hooks"]]
        self.assertIn("graphify hook-guard", commands)
        self.assertIn(MARKER, commands)


class MainDispatchTests(unittest.TestCase):
    """
    `hook-guard` and `init-hook` must short-circuit before `main` ever builds
    a `DeepSeekWorker` — otherwise a missing DEEPSEEK_API_KEY would break the
    one command meant to work with zero configuration.
    """

    def _run(self, *argv: str, stdin: str = "") -> str:
        old_argv = sys.argv
        old_stdout = sys.stdout
        old_stdin = sys.stdin
        sys.argv = ["mcp-bifrost", *argv]
        sys.stdout = captured = io.StringIO()
        sys.stdin = io.StringIO(stdin)  # not a tty: isatty() is False
        try:
            code = main()
        finally:
            sys.argv = old_argv
            sys.stdout = old_stdout
            sys.stdin = old_stdin
        self.assertEqual(code, 0)
        return captured.getvalue()

    def test_hook_guard_dispatch(self):
        out = json.loads(self._run("hook-guard"))
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"],
                         "PreToolUse")

    def test_hook_guard_dispatch_denies_over_real_stdin(self):
        """The stdin plumbing end to end: main() -> hook_guard() ->
        _read_payload() -> hook_guard_output(), not just the pure function."""
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"bifrost": {"command": "python3"}}}))
            for name in ("alpha.py", "beta.py", "gamma.py"):
                (tmp_path / name).write_text("# fixture\n")
            target = tmp_path / "delta.py"
            payload = json.dumps({
                "tool_name": "Write",
                "tool_input": {"file_path": str(target)},
            })

            out = json.loads(self._run("hook-guard", stdin=payload))

        self.assertEqual(out["hookSpecificOutput"].get("permissionDecision"),
                         "deny")

    def test_init_hook_dispatch(self):
        with TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            try:
                os.chdir(tmp)
                self._run("init-hook")
            finally:
                os.chdir(old_cwd)
            data = json.loads((Path(tmp) / ".claude" / "settings.json").read_text())
            self.assertTrue(data["hooks"]["PreToolUse"])


if __name__ == "__main__":
    unittest.main()
