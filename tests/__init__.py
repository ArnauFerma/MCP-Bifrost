"""
Keep the suite out of real projects, the real corpus and the real config.

Vör is on for a project when `<project>/.bifrost/vor-consent.json` exists, and
its database lives in that project's `.bifrost/`. The suite runs from this very
repository, so every engine test that reaches a stub worker would otherwise
look at (and, with consent present, write into) this project's own files. By
2026-11-12 the old install-wide `vor.db` held 7,186 rows of which 279 came
from a real model, written by exactly this kind of leak. `BIFROST_VOR_DIR`
moves the consent file and the database to a throwaway directory before any
test module runs, and `BIFROST_CONFIG` points the global configuration at a
file that does not exist (the defaults: store local), whatever the machine's
real `~/.config/bifrost/config.toml` says. Both are inherited by every server
the suite starts as a child process. Tests that exercise Vör itself write
their own consent into that directory.
"""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

_SANDBOX = Path(tempfile.mkdtemp(prefix="bifrost-tests-vor-"))
atexit.register(shutil.rmtree, _SANDBOX, ignore_errors=True)
# Inherited by every server the suite starts as a child process.
os.environ["BIFROST_VOR_DIR"] = str(_SANDBOX)
os.environ["BIFROST_CONFIG"] = str(_SANDBOX / "config.toml")
# Heimdall's gitleaks pass costs ~0.7s a call; every server the suite starts
# would pay it on every send wherever gitleaks happens to be installed. The
# pass has its own tests (test_gitleaks), which build it explicitly.
os.environ["BIFROST_GITLEAKS"] = "off"

from mcp_bifrost import vor  # noqa: E402  (must follow the environment change)

assert vor.DB_PATH == _SANDBOX / "vor.db"
assert vor.CONSENT_PATH == _SANDBOX / "vor-consent.json"
