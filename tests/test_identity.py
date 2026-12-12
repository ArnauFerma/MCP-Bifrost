"""
Tests for mcp_bifrost/identity.py.

Every test must be able to fail. These tests never read the developer's real
machine-id file or the real repository: `MACHINE_ID_PATH` is monkeypatched
into a temp directory and every project test builds its own throwaway git
repository.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import mcp_bifrost.identity as identity  # noqa: E402


class _IdentityTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

        self._orig_machine_id_path = identity.MACHINE_ID_PATH
        identity.MACHINE_ID_PATH = self.dir / "machine-id"

        self._orig_bifrost_machine = os.environ.get("BIFROST_MACHINE")
        self._orig_bifrost_project = os.environ.get("BIFROST_PROJECT")
        os.environ.pop("BIFROST_MACHINE", None)
        os.environ.pop("BIFROST_PROJECT", None)

        identity.machine_id.cache_clear()
        identity.machine_label.cache_clear()

    def tearDown(self):
        identity.MACHINE_ID_PATH = self._orig_machine_id_path
        if self._orig_bifrost_machine is None:
            os.environ.pop("BIFROST_MACHINE", None)
        else:
            os.environ["BIFROST_MACHINE"] = self._orig_bifrost_machine
        if self._orig_bifrost_project is None:
            os.environ.pop("BIFROST_PROJECT", None)
        else:
            os.environ["BIFROST_PROJECT"] = self._orig_bifrost_project
        identity.machine_id.cache_clear()
        identity.machine_label.cache_clear()

    def repo(self, url=None):
        repo_dir = self.dir / "repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
        if url is not None:
            subprocess.run(["git", "remote", "add", "origin", url],
                           cwd=repo_dir, check=True)
        return repo_dir


class MachineIdTest(_IdentityTest):
    def test_id_generated_when_no_file_exists_and_written(self):
        mid = identity.machine_id()
        self.assertTrue(mid)
        self.assertTrue(identity.MACHINE_ID_PATH.exists())
        self.assertEqual(mid, identity.MACHINE_ID_PATH.read_text().strip())

    def test_same_id_after_cache_clear_proves_persistence(self):
        first = identity.machine_id()
        identity.machine_id.cache_clear()
        second = identity.machine_id()
        self.assertEqual(first, second)

    def test_bifrost_machine_takes_precedence(self):
        os.environ["BIFROST_MACHINE"] = "custom-machine"
        identity.machine_id.cache_clear()
        self.assertEqual("custom-machine", identity.machine_id())

    def test_unwritable_location_does_not_raise(self):
        # Point MACHINE_ID_PATH at a path under a file, so the parent
        # directory cannot be created.
        blocker = self.dir / "blocker"
        blocker.write_text("x")
        identity.MACHINE_ID_PATH = blocker / "machine-id"
        identity.machine_id.cache_clear()
        mid = identity.machine_id()
        self.assertTrue(mid)
        # Identity is descriptive and must never fail the caller — the cost
        # is a new id next time, which is worse than stable but far better
        # than an exception.


class MachineLabelTest(_IdentityTest):
    def test_returns_non_empty_string(self):
        self.assertTrue(identity.machine_label())

    def test_not_required_to_equal_machine_id(self):
        # They are deliberately different things.
        self.assertNotEqual(identity.machine_label(), identity.machine_id())


class ProjectIdTest(_IdentityTest):
    def test_bifrost_project_takes_precedence(self):
        os.environ["BIFROST_PROJECT"] = "custom-project"
        self.assertEqual("custom-project", identity.project_id(self.dir))

    def test_non_git_directory_falls_back_to_basename(self):
        d = self.dir / "not-a-repo"
        d.mkdir()
        self.assertEqual("not-a-repo", identity.project_id(d))

    def test_git_repo_without_origin_falls_back_to_basename(self):
        repo_dir = self.repo()
        self.assertEqual(repo_dir.name, identity.project_id(repo_dir))

    def test_git_repo_with_origin_returns_normalised_url(self):
        repo_dir = self.repo(url="git@github.com:o/r.git")
        self.assertEqual("github.com/o/r", identity.project_id(repo_dir))


class NormaliseRemoteTest(_IdentityTest):
    def test_all_remote_forms_normalise_to_same_id(self):
        # This is the test that would have caught the real bug, where the
        # scheme was not stripped so HTTPS and SSH clones of one repository
        # produced two different ids — splitting one project into several in
        # a pooled store, which is the failure this module exists to prevent.
        for url in [
            "git@github.com:o/r.git",
            "https://github.com/o/r.git",
            "https://github.com/o/r/",
            "ssh://git@github.com/o/r.git",
            "https://someone@github.com/o/r",
            "git://github.com/o/r.git",
        ]:
            self.assertEqual("github.com/o/r", identity._normalise_remote(url))

    def test_local_paths_and_empty(self):
        self.assertEqual("/srv/git/repo", identity._normalise_remote("/srv/git/repo.git"))
        self.assertEqual("/srv/git/repo", identity._normalise_remote("/srv/git/repo/"))
        self.assertEqual("", identity._normalise_remote(""))
        self.assertEqual("", identity._normalise_remote(None))


class DescribeTest(_IdentityTest):
    def test_returns_dict_with_exact_keys_all_non_empty(self):
        info = identity.describe()
        self.assertEqual({"machine", "label", "project"}, set(info.keys()))
        for value in info.values():
            self.assertTrue(value)
