#!/usr/bin/env python3
"""
mcp-bifrost-status — the operational log, read cold, from anywhere.

The `status` MCP tool (`mcp_bifrost/status.py`, `Engine.status`) answers
"what has this server actually done" for a *live* connection — it has a
session id, a start time, and an already-instantiated worker to describe.
This script answers the same question from outside any running server: no
session, no worker object, just the SQLite file every patch already writes
to. It exists so the answer is one shell command away — over SSH, or via
`!` from a chat — rather than needing an MCP client attached to say it.

Never constructs a `WorkerClient` (that would need an API key just to
print a status line) or a `PatchLog` against a possibly-wrong path
(`PatchLog.__init__` creates the file and its schema on open, so pointing
it at nothing would silently manufacture an empty log where none existed).
Read-only, always: a plain `sqlite3.connect` in read-only mode via
`PatchLog`, only once the path has been confirmed to already exist.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost.log import PatchLog  # noqa: E402
from mcp_bifrost.status import _worker_identity, format_alltime  # noqa: E402


def _default_db_name() -> str:
    return os.environ.get("BIFROST_DB", ".bifrost/history.db")


def _resolve_db_path(explicit: str | None) -> Path:
    """
    Precedence: an explicit argument (a directory or the `.db` file
    itself) → `$BIFROST_DB` → walking upward from the current directory
    looking for `.bifrost/history.db`. The upward walk is what lets `!
    mcp-bifrost-status` work from inside a subdirectory of the project
    without first `cd`-ing to its root; the explicit argument is what
    lets `ssh host mcp-bifrost-status /srv/some-project` work with no
    `cd` at all.
    """
    if explicit:
        p = Path(explicit).expanduser().resolve()
        return p / _default_db_name() if p.is_dir() else p

    env_db = os.environ.get("BIFROST_DB")
    if env_db:
        return Path(env_db).expanduser().resolve()

    rel = Path(".bifrost/history.db")
    here = Path.cwd()
    for directory in (here, *here.parents):
        candidate = directory / rel
        if candidate.is_file():
            return candidate
    return here / rel  # doesn't exist — caller reports this clearly


def _worker_line_from_env() -> str:
    """
    Resolves the same entity configuration `server.py` would use, never
    constructs a `WorkerClient`, so this needs no API key just to say
    which model/endpoint is configured.
    """
    from types import SimpleNamespace
    from mcp_bifrost.entities import resolve
    try:
        config = resolve()
    except ValueError as exc:
        return f"worker configuration could not be read: {exc}"
    return _worker_identity(SimpleNamespace(config=config))


import sqlite3

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="mcp-bifrost-status",
        description="Read-only report of an MCP-Bifrost operational log, "
                    "with no live server or MCP client required.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  mcp-bifrost-status                    # this project
  mcp-bifrost-status ~/code/other-app   # another project
  mcp-bifrost-status path/history.db    # a log file directly

Shows calls, tokens spent and saved, rejections by gate, budget, and worker
health per entity.""")
    ap.add_argument("path", nargs="?", default=None,
                    help="Project directory or .db file. Defaults to "
                         "$BIFROST_DB, or the nearest .bifrost/history.db "
                         "at or above the current directory.")
    args = ap.parse_args(argv)

    db_path = _resolve_db_path(args.path)
    if not db_path.is_file():
        print(f"no such log: {db_path}\n"
              f"(no .bifrost/history.db at or above {Path.cwd()} — pass a "
              f"project directory, or set $BIFROST_DB)", file=sys.stderr)
        return 1

    with PatchLog(db_path) as log:
        rows = log.all_patches()
        try:
            health = log.health_rows()
        except sqlite3.OperationalError:
            # Older logs predate the health table; still print the report.
            health = []

    print(format_alltime(rows, db_path=db_path,
                         worker_line=_worker_line_from_env(),
                         health=health))
    return 0


if __name__ == "__main__":
    sys.exit(main())
