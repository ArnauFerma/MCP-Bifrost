"""The suite must never write into the installation's real Vör database."""

import os
import unittest
from pathlib import Path

from mcp_bifrost import vor

_INSTALL_DATA = Path(vor.__file__).resolve().parent.parent / "training-data"


class SuiteIsolationTest(unittest.TestCase):
    def test_vor_paths_point_away_from_the_real_corpus(self):
        self.assertNotEqual(vor.DB_PATH.resolve().parent, _INSTALL_DATA)
        self.assertNotEqual(vor.CONSENT_PATH.resolve().parent, _INSTALL_DATA)
        self.assertIsNotNone(vor.DB_PATH)
        self.assertIsNotNone(vor.CONSENT_PATH)

    def test_the_global_config_points_at_a_file_that_is_not_the_real_one(self):
        from mcp_bifrost import config
        self.assertNotEqual(config.config_path(), config.DEFAULT_PATH.expanduser())
        self.assertFalse(config.config_path().exists())

    def test_child_server_processes_inherit_the_redirect(self):
        # test_e2e starts `python -m mcp_bifrost.server` as a child, which
        # sees only the environment, never the in-process paths above.
        child_dir = os.environ.get("BIFROST_VOR_DIR")
        self.assertIsNotNone(child_dir)
        self.assertNotEqual(Path(child_dir).resolve(), _INSTALL_DATA)


if __name__ == "__main__":
    unittest.main()
