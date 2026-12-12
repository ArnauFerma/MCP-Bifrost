"""
Tests for the Java adapter (Phase JV-2,
brainstorm/java-javascript-final-plan.md).

Three traps this file exists to arm, each measured before this adapter was
written (brainstorm/jv1-probes.md) rather than assumed:

* `SourcePositions` reports positions in a `CharSequence`, and Java's `char`
  IS a UTF-16 code unit — the identical trap JavaScript's Acorn produces,
  arrived at independently. An astral character before a symbol shifts
  every position after it, silently, the same way it does in the other
  three languages' own offset stories.
* Two methods sharing a name in one class (`bar(int)` / `bar(String)`) are
  impossible in PHP or Python and ordinary in Java — the fqn must carry the
  declared parameter types, exactly as written in source, or the symbol is
  unaddressable by the tool's primary mode.
* `.parse()` never resolves imports or types — confirmed empirically
  (probe 5) with a file whose every import points at a package that does
  not exist, which is exactly the shape of a single file lifted out of a
  real, larger project.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost.languages import ExtractionError  # noqa: E402
from mcp_bifrost.languages.java import JavaAdapter  # noqa: E402
from tests.support import requires_java  # noqa: E402


def write(source: str, name: str = "Subject.java") -> Path:
    """A .java file in its own temp directory, written as UTF-8 bytes."""
    path = Path(tempfile.mkdtemp()) / name
    path.write_bytes(source.encode("utf-8"))
    return path


@requires_java
class OffsetTraps(unittest.TestCase):
    """The astral-character trap, the same demonstration
    brainstorm/java-javascript-final-plan.md §3.3 makes for JavaScript,
    reproduced for Java's own `char`-as-UTF-16-unit positions."""

    SOURCE = ("// \U0001F680 launch\npublic class Alpha {\n"
              "    public void run() { return; }\n}\n")

    def setUp(self):
        self.path = write(self.SOURCE, "Alpha.java")
        self.adapter = JavaAdapter()

    def test_the_trap_is_armed(self):
        """If this file were pure ASCII the test below could not fail."""
        raw = self.path.read_bytes()
        self.assertNotEqual(len(raw), len(raw.decode("utf-8")))

    def test_extraction_lands_on_the_correct_bytes(self):
        sym = self.adapter.find(self.path, "Alpha")
        block = sym.extract(self.path.read_bytes())
        self.assertTrue(block.startswith(b"public class Alpha"),
                        f"symbol landed on the wrong bytes: {block[:25]!r}")

    def test_the_nested_method_also_lands_correctly(self):
        sym = self.adapter.find(self.path, "Alpha.run")
        block = sym.extract(self.path.read_bytes())
        self.assertEqual(block, b"public void run() { return; }")

    def test_splice_roundtrip_is_byte_exact(self):
        src = self.path.read_bytes()
        sym = self.adapter.find(self.path, "Alpha")
        rebuilt = src[:sym.start_byte] + sym.extract(src) + src[sym.end_byte:]
        self.assertEqual(rebuilt, src)

    def test_a_file_without_a_trailing_newline_still_slices(self):
        path = write("public class Foo {\n    void bar() { return; }\n}",
                     "Foo.java")
        adapter = JavaAdapter()
        sym = adapter.find(path, "Foo.bar")
        self.assertEqual(sym.extract(path.read_bytes()), b"void bar() { return; }")


@requires_java
class WhatIsASymbol(unittest.TestCase):
    """brainstorm/java-javascript-final-plan.md §4.2's addressable forms,
    exercised against a fixture covering constructors, overloads, nested
    types, annotations, and Javadoc."""

    SOURCE = (
        "package com.example;\n\n"
        "/**\n"
        " * Foo demonstrates several symbol shapes.\n"
        " */\n"
        "public class Foo {\n"
        "    private int x;\n\n"
        "    public Foo(int x) {\n"
        "        this.x = x;\n"
        "    }\n\n"
        "    public Foo() {\n"
        "        this(0);\n"
        "    }\n\n"
        "    @Deprecated\n"
        "    public int getX() {\n"
        "        return x;\n"
        "    }\n\n"
        "    public void bar(int a) {}\n"
        "    public void bar(String a) {}\n\n"
        "    static {\n"
        "        System.out.println(\"init\");\n"
        "    }\n\n"
        "    interface Inner {\n"
        "        void doIt();\n"
        "    }\n\n"
        "    enum Color { RED, GREEN, BLUE }\n"
        "}\n"
    )

    def setUp(self):
        self.path = write(self.SOURCE, "Foo.java")
        self.adapter = JavaAdapter()

    def test_the_class_itself_is_addressable(self):
        sym = self.adapter.find(self.path, "Foo")
        self.assertEqual(sym.kind, "class")
        block = sym.extract(self.path.read_bytes())
        self.assertTrue(block.startswith(b"public class Foo"))

    def test_the_class_javadoc_is_found(self):
        sym = self.adapter.find(self.path, "Foo")
        self.assertIsNotNone(sym.doc_start_byte)
        doc = self.path.read_bytes()[sym.doc_start_byte:sym.start_byte]
        self.assertIn(b"Foo demonstrates", doc)

    def test_an_annotation_is_part_of_the_method_block(self):
        """Confirmed by Phase JV-1 probe 2: unlike a Javadoc comment,
        annotations and modifiers are already inside the tree's own start
        position, needing no manual back-walk."""
        sym = self.adapter.find(self.path, "Foo.getX")
        block = sym.extract(self.path.read_bytes())
        self.assertTrue(block.startswith(b"@Deprecated"),
                        f"annotation detached: {block[:20]!r}")

    def test_two_constructors_are_distinct_addressable_symbols(self):
        default_ctor = self.adapter.find(self.path, "Foo.Foo()")
        int_ctor = self.adapter.find(self.path, "Foo.Foo(int)")
        self.assertNotEqual(default_ctor.start_byte, int_ctor.start_byte)
        self.assertTrue(
            int_ctor.extract(self.path.read_bytes()).startswith(b"public Foo(int x)"))

    def test_overloaded_methods_are_distinct_addressable_symbols(self):
        """RF-8's exact shape, in the language that originally forced this
        design: a name overloaded within its class carries its declared
        parameter types in the fqn; a unique name would not."""
        int_bar = self.adapter.find(self.path, "Foo.bar(int)")
        string_bar = self.adapter.find(self.path, "Foo.bar(String)")
        self.assertNotEqual(int_bar.start_byte, string_bar.start_byte)
        self.assertEqual(
            int_bar.extract(self.path.read_bytes()), b"public void bar(int a) {}")

    def test_the_bare_overloaded_name_is_refused_with_both_alternatives(self):
        with self.assertRaises(ExtractionError) as ctx:
            self.adapter.find(self.path, "bar")
        message = str(ctx.exception)
        self.assertIn("Foo.bar(int)", message)
        self.assertIn("Foo.bar(String)", message)

    def test_a_unique_method_name_keeps_the_plain_form(self):
        sym = self.adapter.find(self.path, "Foo.getX")
        self.assertEqual(sym.fqn, "Foo.getX")

    def test_a_nested_interface_is_a_container(self):
        sym = self.adapter.find(self.path, "Foo.Inner")
        self.assertEqual(sym.kind, "interface")

    def test_a_nested_interface_method_is_addressable_and_abstract(self):
        sym = self.adapter.find(self.path, "Foo.Inner.doIt")
        self.assertEqual(sym.kind, "function")
        self.assertTrue(sym.abstract, "an interface method has no body")

    def test_a_nested_enum_is_a_container(self):
        sym = self.adapter.find(self.path, "Foo.Color")
        self.assertEqual(sym.kind, "enum")

    def test_a_static_initialiser_block_is_not_addressable(self):
        names = {s.fqn for s in self.adapter.symbols(self.path)}
        self.assertNotIn("Foo.static", names)
        # No symbol at all should be anchored inside the initialiser block —
        # the surest check is that nothing extracted contains its own body.
        for sym in self.adapter.symbols(self.path):
            if sym.kind != "function":
                continue
            block = sym.extract(self.path.read_bytes())
            self.assertNotIn(b'System.out.println("init")', block)

    def test_a_field_is_not_addressable(self):
        names = {s.fqn for s in self.adapter.symbols(self.path)}
        self.assertNotIn("Foo.x", names)


@requires_java
class GenericsAndTypeParameters(unittest.TestCase):
    def test_a_generic_method_extracts_with_its_type_parameter(self):
        path = write(
            "public class Box {\n"
            "    public <T> T identity(T value) {\n"
            "        return value;\n"
            "    }\n"
            "}\n", "Box.java")
        adapter = JavaAdapter()
        sym = adapter.find(path, "Box.identity")
        block = sym.extract(path.read_bytes())
        self.assertTrue(block.startswith(b"public <T> T identity"),
                        f"type parameter detached: {block[:30]!r}")


@requires_java
class UnresolvedImports(unittest.TestCase):
    def test_parse_tolerates_imports_that_do_not_resolve(self):
        """Probe 5's exact scenario: every import points at a package that
        does not exist, and extraction must still succeed — this is the
        ordinary shape of a single file lifted out of a real project."""
        path = write(
            "package com.example;\n\n"
            "import com.totally.fake.pkg.DoesNotExist;\n\n"
            "public class Uses {\n"
            "    public DoesNotExist transform(DoesNotExist input) {\n"
            "        return input;\n"
            "    }\n"
            "}\n", "Uses.java")
        adapter = JavaAdapter()
        sym = adapter.find(path, "Uses.transform")
        self.assertTrue(
            sym.extract(path.read_bytes()).startswith(b"public DoesNotExist transform"))


@requires_java
class Validation(unittest.TestCase):
    def setUp(self):
        self.adapter = JavaAdapter()

    def test_a_syntactically_valid_file_passes(self):
        ok, msg = self.adapter.validate(
            b"public class Foo {\n    void bar() { return; }\n}\n")
        self.assertTrue(ok, msg)

    def test_a_syntax_error_is_actually_rejected(self):
        """The direction that matters: a validator that always returns
        True passes every other test in this file."""
        ok, msg = self.adapter.validate(
            b"public class Foo {\n    void bar( { broken\n")
        self.assertFalse(ok)
        self.assertIn("error", msg)

    def test_the_temp_files_own_name_never_has_to_match_the_public_class(self):
        """Confirmed empirically before this method was written: `.parse()`
        does not enforce "a public type's name must match its file's
        name" — that is a later compilation-phase check. A real `javac`
        compile of this same content would fail; parse-only validation
        must not."""
        ok, msg = self.adapter.validate(
            b"public class ThisNameMatchesNoPossibleFilename {\n"
            b"    void bar() { return; }\n}\n")
        self.assertTrue(ok, msg)

    def test_syntax_only_a_call_to_nothing_still_parses(self):
        ok, msg = self.adapter.validate(
            b"public class Foo {\n"
            b"    void bar() { thisMethodDoesNotExistAnywhere(); }\n}\n")
        self.assertTrue(ok, msg)

    def test_an_unresolvable_import_still_validates(self):
        ok, msg = self.adapter.validate(
            b"import com.totally.fake.pkg.Nothing;\n"
            b"public class Foo {\n    Nothing bar() { return null; }\n}\n")
        self.assertTrue(ok, msg)


@requires_java
class CountSymbols(unittest.TestCase):
    def setUp(self):
        self.adapter = JavaAdapter()

    def test_one_method_is_one(self):
        self.assertEqual(self.adapter.count_symbols(
            b"public void bar(int a) { return; }"), 1)

    def test_a_class_with_methods_is_one(self):
        self.assertEqual(self.adapter.count_symbols(
            b"public class Foo { void bar() {} void baz() {} }"), 1)

    def test_two_siblings_are_two(self):
        self.assertEqual(self.adapter.count_symbols(
            b"class Foo {} class Bar {}"), 2)

    def test_a_bare_method_counts_through_the_probe_class(self):
        self.assertEqual(self.adapter.count_symbols(
            b"public void bar() { return; }"), 1)

    def test_a_bare_constructor_like_method_counts_through_the_probe_class(self):
        self.assertEqual(self.adapter.count_symbols(
            b"void doStuff(int a, String b) { return; }"), 1)

    def test_an_unparsable_block_raises(self):
        with self.assertRaises(ExtractionError):
            self.adapter.count_symbols(b"void bar( { broken")


@requires_java
class SelfCheck(unittest.TestCase):
    """Extract.java's own extraction self-check, the same discipline
    extract.php's exit-4 and extract.js's own self-check both apply: a
    self-check nobody has watched fail is decoration."""

    def test_the_self_check_aborts_on_a_bad_offset(self):
        import mcp_bifrost.languages.java as java_mod
        real = (Path(java_mod.__file__).parent / "Extract.java").read_text(encoding="utf-8")
        substring = "return lineByteStart + prefix.getBytes(StandardCharsets.UTF_8).length;"
        self.assertIn(substring, real)
        mutant = real.replace(
            substring,
            "return lineByteStart + 1 + prefix.getBytes(StandardCharsets.UTF_8).length;")

        tempdir = Path(tempfile.mkdtemp())
        (tempdir / "Extract.java").write_text(mutant, encoding="utf-8")

        import subprocess
        compile_proc = subprocess.run(
            ["javac", "-d", str(tempdir), str(tempdir / "Extract.java")],
            capture_output=True, text=True)
        self.assertEqual(compile_proc.returncode, 0, compile_proc.stderr)

        fixture = write(
            "// \U0001F680 launch\npublic class Alpha {\n"
            "    public void run() { return; }\n}\n", "Alpha.java")

        run_proc = subprocess.run(
            ["java", "-cp", str(tempdir), "Extract", "symbols", str(fixture)],
            capture_output=True, text=True)
        self.assertEqual(run_proc.returncode, 4)
        self.assertIn("disagree", run_proc.stderr)


class TestPackaging(unittest.TestCase):
    """Extract.java is not documentation, it IS the Java extractor, and a
    wheel built without it installs cleanly and fails at runtime on every
    Java operation, the worst shape a packaging bug can take."""

    def test_extractor_ships_beside_the_module(self):
        import mcp_bifrost.languages.java as java_mod
        extractor = Path(java_mod.__file__).parent / "Extract.java"
        self.assertTrue(extractor.exists(), f"{extractor} is missing")
        self.assertIn("mcp_bifrost", extractor.parts)
        self.assertEqual(extractor.suffix, ".java")

    def test_extractor_is_resolved_relative_to_the_package(self):
        import mcp_bifrost.languages.java as java_mod
        extractor = Path(java_mod.__file__).parent / "Extract.java"
        self.assertTrue(
            str(extractor).startswith(str(Path(java_mod.__file__).parent)),
            "the extractor path is not anchored to the package directory")

    def test_pyproject_declares_the_java_file(self):
        root = Path(__file__).resolve().parent.parent
        pyproject = root / "pyproject.toml"
        if not pyproject.exists():
            self.skipTest("running outside the source tree")
        text = pyproject.read_text(encoding="utf-8")
        self.assertIn("package-data", text)
        self.assertIn('"*.java"', text)
