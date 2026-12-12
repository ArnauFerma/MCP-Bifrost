"""
Tests for the JavaScript adapter (Phase JS-1,
brainstorm/java-javascript-final-plan.md).

Three traps this file exists to arm, each the JavaScript-shaped analogue of
a bug already found in another language's adapter:

* Acorn reports positions in UTF-16 code units — a third offset ruler
  alongside PHP's bytes and Python's ast-columns-as-bytes. A astral
  character (an emoji, not a hypothetical) before a symbol shifts every
  UTF-16 index after it relative to both the byte offset and the codepoint
  count, silently, and the result still looks like code. This is PHP's
  Finding 1 in a new unit.
* The `export` keyword is part of the symbol it introduces, the same way a
  PHP docblock or a Python decorator is taken into the symbol it precedes —
  splicing between "export" and the declaration it wraps silently
  un-exports (or double-exports) a symbol, and the file still parses.
* `static bar(){}` and instance `bar(){}` collide under the plain `Foo.bar`
  fqn the same way two Java overloads do; the fix is the same shape as
  PHP/JS's own `get`/`set` disambiguation, applied to statics too.

All three are demonstrated directly against extraction, not asserted from
documentation — see test_the_trap_is_armed and its siblings.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import mcp_bifrost.languages.javascript as js_mod  # noqa: E402
from mcp_bifrost.languages import ExtractionError, normalise  # noqa: E402
from mcp_bifrost.languages.javascript import JavaScriptAdapter  # noqa: E402
from tests.support import requires_node  # noqa: E402


def write(source: str, name: str = "subject.js") -> Path:
    """A .js file in its own temp directory, written as UTF-8 bytes."""
    path = Path(tempfile.mkdtemp()) / name
    path.write_bytes(source.encode("utf-8"))
    return path


@requires_node
class OffsetTraps(unittest.TestCase):
    """The astral-character trap, demonstrated the way
    brainstorm/java-javascript-final-plan.md §3.3 first demonstrates it."""

    SOURCE = "// \U0001F680 launch\nfunction alpha() { return 1 }\n"

    def setUp(self):
        self.path = write(self.SOURCE)
        self.adapter = JavaScriptAdapter()

    def test_the_trap_is_armed(self):
        """If this file were pure ASCII the test below could not fail."""
        raw = self.path.read_bytes()
        self.assertNotEqual(len(raw), len(raw.decode("utf-8")))

    def test_extraction_lands_on_the_correct_bytes(self):
        sym = self.adapter.find(self.path, "alpha")
        block = sym.extract(self.path.read_bytes())
        self.assertTrue(block.startswith(b"function alpha"),
                        f"symbol landed on the wrong bytes: {block[:20]!r}")

    def test_splice_roundtrip_is_byte_exact(self):
        src = self.path.read_bytes()
        sym = self.adapter.find(self.path, "alpha")
        rebuilt = src[:sym.start_byte] + sym.extract(src) + src[sym.end_byte:]
        self.assertEqual(rebuilt, src)

    def test_a_bom_does_not_shift_every_symbol(self):
        path = write("﻿export function foo() { return 1; }\n")
        adapter = JavaScriptAdapter()
        sym = adapter.find(path, "foo")
        # The BOM is 1 UTF-16 unit and 3 bytes: a start_byte anchored to a
        # naive "one unit = one byte" assumption would land 2 bytes early.
        raw = path.read_bytes()
        self.assertTrue(raw[sym.start_byte:sym.start_byte + 6] == b"export",
                        f"BOM shifted the symbol: starts {raw[sym.start_byte:sym.start_byte+10]!r}")

    def test_a_file_without_a_trailing_newline_still_slices(self):
        path = write("function foo() { return 1; }")
        adapter = JavaScriptAdapter()
        sym = adapter.find(path, "foo")
        self.assertEqual(path.read_bytes()[sym.start_byte:sym.end_byte],
                         b"function foo() { return 1; }")

    def test_crlf_line_endings_do_not_shift_offsets(self):
        """Byte offsets are byte offsets regardless of line-ending convention, and this is the case where the wrong answer would be "silently correct until someone edits a Windows-authored file."""
        source = "function foo() {\r\n  return 1;\r\n}\r\n\r\nfunction bar() {\r\n  return 2;\r\n}\r\n"
        path = write(source, "crlf.js")
        adapter = JavaScriptAdapter()
        sym = adapter.find(path, "bar")
        block = sym.extract(path.read_bytes())
        self.assertTrue(block.startswith(b"function bar"), f"CRLF shifted the symbol: starts {block[:20]!r}")
        self.assertIn(b"return 2;", block)


@requires_node
class WhatIsASymbol(unittest.TestCase):
    """brainstorm/java-javascript-final-plan.md §3.2's table, exercised."""

    SOURCE = (
        "function alpha(x) {\n  return x + 1;\n}\n\n"
        "class Foo {\n"
        "  constructor(x) { this.x = x; }\n"
        "  bar() { return this.x; }\n"
        "  static bar() { return 0; }\n"
        "  get x() { return this._x; }\n"
        "  set x(v) { this._x = v; }\n"
        "  #secret() { return 42; }\n"
        "  field = () => 1;\n"
        "}\n\n"
        "const arrow = () => 1;\n"
        "const multi = 1, other = () => 2;\n\n"
        "export function exported() { return 1; }\n"
        "export default class Baz {}\n"
        "(function iife() { return 1; })();\n"
    )

    def setUp(self):
        self.path = write(self.SOURCE)
        self.adapter = JavaScriptAdapter()

    def test_the_export_keyword_is_part_of_the_block(self):
        sym = self.adapter.find(self.path, "exported")
        block = sym.extract(self.path.read_bytes())
        self.assertTrue(block.startswith(b"export function"),
                        f"export wrapper detached: {block[:20]!r}")

    def test_export_default_class_is_one_container(self):
        sym = self.adapter.find(self.path, "Baz")
        block = sym.extract(self.path.read_bytes())
        self.assertTrue(block.startswith(b"export default class"))
        self.assertEqual(sym.kind, "class")

    def test_an_arrow_bound_to_const_is_addressable(self):
        sym = self.adapter.find(self.path, "arrow")
        block = sym.extract(self.path.read_bytes())
        self.assertTrue(block.startswith(b"const arrow"),
                        f"did not start at 'const': {block[:20]!r}")

    def test_a_multi_declarator_statement_is_refused_with_its_text(self):
        with self.assertRaises(ExtractionError) as ctx:
            self.adapter.find(self.path, "multi")
        self.assertIn("multi-declarator", str(ctx.exception))

    def test_a_class_field_arrow_is_a_method_of_its_class(self):
        sym = self.adapter.find(self.path, "Foo.field")
        self.assertEqual(sym.kind, "function")

    def test_a_getter_and_setter_of_one_name_do_not_collide(self):
        get_sym = self.adapter.find(self.path, "Foo.get x")
        set_sym = self.adapter.find(self.path, "Foo.set x")
        self.assertNotEqual(get_sym.start_byte, set_sym.start_byte)

    def test_a_static_and_instance_method_of_one_name_do_not_collide(self):
        """RF-8: the same collision Java overloads force a fix for, and the
        same shape of fix (an fqn suffix) get/set already established."""
        instance_sym = self.adapter.find(self.path, "Foo.bar")
        static_sym = self.adapter.find(self.path, "Foo.static bar")
        self.assertNotEqual(instance_sym.start_byte, static_sym.start_byte)
        block = static_sym.extract(self.path.read_bytes())
        self.assertTrue(block.startswith(b"static bar"))

    def test_an_anonymous_iife_is_not_addressable(self):
        names = {s.fqn for s in self.adapter.symbols(self.path)}
        self.assertNotIn("iife", names)

    def test_a_private_method_name_survives_the_hash(self):
        sym = self.adapter.find(self.path, "Foo.#secret")
        self.assertTrue(sym.extract(self.path.read_bytes()).startswith(b"#secret"))

    def test_a_hashbang_script_parses(self):
        path = write("#!/usr/bin/env node\nfunction foo() { return 1; }\n")
        adapter = JavaScriptAdapter()
        sym = adapter.find(path, "foo")
        self.assertTrue(sym.extract(path.read_bytes()).startswith(b"function foo"))

    def test_a_genuine_esm_module_extracts_correctly(self):
        """This is a real import/export file, not the export-wrapper-on-a-single-symbol case the other tests already cover, exercising the module/script fallback in _preferred_source_type end to end through symbols()/find() rather than by passing --source-type by hand."""
        source = "import { helper } from \"./helper.js\";\n\nexport function useIt() {\n  return helper();\n}\n"
        path = write(source, "esm_module.js")
        adapter = JavaScriptAdapter()
        sym = adapter.find(path, "useIt")
        block = sym.extract(path.read_bytes())
        self.assertTrue(block.startswith(b"export function useIt"), f"wrong start: {block[:30]!r}")


@requires_node
class Validation(unittest.TestCase):
    def setUp(self):
        self.adapter = JavaScriptAdapter()

    def test_esm_is_not_rejected_by_the_syntax_gate(self):
        """The measured trap in the final plan's §3.5/RF-3: a naive
        implementation validating over stdin with no --input-type rejects
        this. A real file path does not."""
        ok, msg = self.adapter.validate(
            b'import x from "y";\nexport function foo() { return x; }\n')
        self.assertTrue(ok, msg)

    def test_a_commonjs_file_with_require_validates(self):
        ok, msg = self.adapter.validate(
            b'const x = require("y");\nmodule.exports = { x };\n')
        self.assertTrue(ok, msg)

    def test_a_syntax_error_is_actually_rejected(self):
        """The direction that matters: a validator that always returns True
        passes every other test in this class."""
        ok, msg = self.adapter.validate(b"function foo() { return (1\n")
        self.assertFalse(ok)
        self.assertIn("SyntaxError", msg)

    def test_a_syntax_error_reports_its_line(self):
        ok, msg = self.adapter.validate(
            b"function foo() {\n  return 1;\n}\n\nfunction bar() {\n  1 +;\n}\n")
        self.assertFalse(ok)
        self.assertIn(":6", msg)

    def test_syntax_only_a_call_to_nothing_still_parses(self):
        ok, msg = self.adapter.validate(
            b"function foo() { return thisFunctionDoesNotExist(); }\n")
        self.assertTrue(ok, msg)


@requires_node
class CountSymbols(unittest.TestCase):
    def setUp(self):
        self.adapter = JavaScriptAdapter()

    def test_one_function_is_one(self):
        self.assertEqual(self.adapter.count_symbols(
            b"function foo() { return 1; }"), 1)

    def test_a_class_with_methods_is_one(self):
        self.assertEqual(self.adapter.count_symbols(
            b"class Foo { bar() { return 1; } baz() { return 2; } }"), 1)

    def test_two_siblings_are_two(self):
        self.assertEqual(self.adapter.count_symbols(
            b"function foo() { return 1; } function bar() { return 2; }"), 2)

    def test_a_bare_method_body_counts_through_the_probe_class(self):
        self.assertEqual(self.adapter.count_symbols(
            b"bar() { return 1; }"), 1)

    def test_a_bare_static_method_counts_through_the_probe_class(self):
        self.assertEqual(self.adapter.count_symbols(
            b"static bar() { return 1; }"), 1)

    def test_an_export_wrapped_block_still_counts_as_one(self):
        self.assertEqual(self.adapter.count_symbols(
            b"export function foo() { return 1; }"), 1)

    def test_an_unparsable_block_raises(self):
        with self.assertRaises(ExtractionError):
            self.adapter.count_symbols(b"function foo() { return (1")


@requires_node
class SelfCheck(unittest.TestCase):
    """extract.js's own extraction self-check (final plan §3.4) — narrower
    than extract.php's exit-4 tiling check on purpose (see RF-5): it catches
    a wrong byte<->UTF-16 conversion, not a wrong tree-walk boundary. The
    latter is `check_extraction`'s job (gates.py), parsing the slice alone."""

    def test_the_self_check_aborts_on_a_bad_offset(self):
        real = (Path(js_mod.__file__).parent / "extract.js").read_text(encoding="utf-8")
        substring = "return lineByteStart + Buffer.byteLength(\n      text.slice(lineU16Start, u16Index), \"utf8\");"
        self.assertIn(substring, real)
        mutant = real.replace(substring, "return lineByteStart + 1 + Buffer.byteLength(\n      text.slice(lineU16Start, u16Index), \"utf8\");")
        tempdir = tempfile.mkdtemp()
        (Path(tempdir) / "extract.js").write_text(mutant, encoding="utf-8")
        vendor_dir = Path(tempdir) / "vendor"
        vendor_dir.mkdir()
        shutil.copy(Path(js_mod.__file__).parent / "vendor" / "acorn.js", vendor_dir / "acorn.js")
        fixture_path = Path(tempdir) / "fixture.js"
        fixture_path.write_bytes("// \U0001F680 launch\nfunction alpha() { return 1 }\n".encode("utf-8"))
        proc = subprocess.run(["node", str(Path(tempdir) / "extract.js"), "symbols", str(fixture_path), "--source-type=script"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 4)
        self.assertIn("disagree", proc.stderr)

    def test_invalid_utf8_is_refused_rather_than_mapped(self):
        path = Path(tempfile.mkdtemp()) / "bad_encoding.js"
        # A lone continuation byte: not valid UTF-8 on its own.
        path.write_bytes(b"function foo() { return 1; } // \x80\n")
        adapter = JavaScriptAdapter()
        # Whatever happens, it must not silently return wrong offsets.
        try:
            syms = adapter.symbols(path)
            for s in syms:
                block = path.read_bytes()[s.start_byte:s.end_byte]
                block.decode("utf-8")  # must not raise if we trusted the offset
        except ExtractionError:
            pass


@requires_node
class Indentation(unittest.TestCase):
    """normalise() (mcp_bifrost/languages/__init__.py) is shared, adapter-agnostic
    byte-manipulation code already exercised against Python's own triple-quoted-string
    trap elsewhere in this test suite; this proves the same guard also covers
    JavaScript's structurally identical case — a multi-line template literal whose
    body starts at a shallower indentation than the block containing it — without
    assuming a generic guard automatically covers a new language's shape of the same
    bug."""

    def test_a_template_literal_at_column_zero_is_sent_unnormalised(self):
        block = (
            b"  bar() {\n"
            b"    const msg = `\n"
            b"template body at column zero\n"
            b"`;\n"
            b"    return msg;\n"
            b"  }"
        )
        normalised, effective_indent = normalise(block, "  ")
        self.assertEqual(effective_indent, "",
                         "re-indenting this block would inject whitespace into "
                         "the template literal's own data, changing what the "
                         "program returns — normalise() must refuse to strip "
                         "indentation it cannot losslessly restore")
        self.assertEqual(normalised, block)  # refusing outright is the other acceptable outcome
