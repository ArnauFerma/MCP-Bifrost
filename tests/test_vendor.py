"""
The vendored Acorn parser is a data file inside a Python package, exactly
like extract.php (see TestPackaging in test_core.py). A wheel built without
it installs cleanly and then fails at runtime on every JavaScript operation
— the worst shape a packaging bug can take. These assertions fail if the
package-data declaration or the pinned hash is ever dropped or drifts.

See mcp_bifrost/languages/vendor/PROVENANCE.md for exactly what was
vendored, from where, and how to update it.
"""

from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import mcp_bifrost.languages.javascript as js_mod  # noqa: E402
from tests.support import requires_node  # noqa: E402

# Recorded in mcp_bifrost/languages/vendor/PROVENANCE.md alongside the npm
# registry's own published shasum for the source tarball. Update both
# together, per that file's own "Updating this file" section.
ACORN_VERSION = "8.16.0"
ACORN_SHA256 = "2261c5f0e4abe860e889dfc67081683a4ba4d27deb7f4cbc8ad06a1b7fdd510c"


class VendoredAcornTest(unittest.TestCase):
    def _vendor_path(self) -> Path:
        return Path(js_mod.__file__).parent / "vendor" / "acorn.js"

    def test_the_vendored_acorn_matches_its_recorded_hash(self):
        path = self._vendor_path()
        self.assertTrue(path.exists(), f"{path} is missing")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(
            digest, ACORN_SHA256,
            "mcp_bifrost/languages/vendor/acorn.js has changed without "
            "PROVENANCE.md and this test being updated together — if this "
            "is a deliberate version bump, update ACORN_SHA256 here and "
            "the recorded hash in PROVENANCE.md in the same change."
        )

    def test_the_vendored_acorn_is_present_in_the_installed_package(self):
        """Not relative to the working directory: an installed package is
        never run from its own source tree — same reasoning as
        TestPackaging.test_extractor_is_resolved_relative_to_the_package in
        test_core.py."""
        path = self._vendor_path()
        self.assertIn("mcp_bifrost", path.parts)
        self.assertTrue(
            str(path).startswith(str(Path(js_mod.__file__).parent)),
            "the vendored acorn.js path is not anchored to the package directory")

    def test_the_license_text_ships_alongside_it(self):
        license_path = self._vendor_path().parent / "ACORN-LICENSE"
        self.assertTrue(license_path.exists(), f"{license_path} is missing")
        self.assertIn("MIT License", license_path.read_text(encoding="utf-8"))

    def test_pyproject_declares_the_vendor_directory(self):
        pyproject = _REPO_ROOT / "pyproject.toml"
        if not pyproject.exists():
            self.skipTest("running outside the source tree")
        text = pyproject.read_text(encoding="utf-8")
        self.assertIn("package-data", text)
        self.assertIn('"vendor/*"', text)

    @requires_node
    def test_the_vendored_file_actually_loads_and_reports_its_version(self):
        """A hash match proves the bytes are the ones recorded; this proves
        those bytes are actually a working Acorn build, not merely a file
        that happens to hash the same as one once was."""
        from mcp_bifrost.languages.javascript import _run
        proc = _run(
            ["node", "-e",
             f"console.log(require({str(self._vendor_path())!r}).version)"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), ACORN_VERSION)
