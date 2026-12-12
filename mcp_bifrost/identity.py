"""
Identity — who and where a row came from.

Neither `patches` nor Vör's `interactions` currently says which machine or
which project produced a row. That is tolerable while every database is
local and read where it was written. It stops being tolerable the moment
rows from several machines are pooled, and it cannot be fixed afterwards —
a row written without an origin can never be re-attributed. This is
therefore added BEFORE any collection exists, the same argument that put
the `entity` column in ahead of the pool that needed it.

Identity is deliberately three separate things: a stable MACHINE id, a
human LABEL for it, and a PROJECT id. They answer different questions —
"which installation wrote this?", "which box is that, in human terms?",
and "which project was being worked on?" — and conflating them would make
any one of the three answers useless for the other two questions.

The machine id is generated and stored rather than derived from the
hostname: a hostname is neither unique across people nor stable across a
rename, and this ships to others. The generated id is what survives; the
hostname is kept alongside purely so a human can tell which box a row
came from.

The project id prefers the git remote URL: it is the only thing that
makes the SAME project checked out on two machines read as one project
rather than two. A directory name does not.

Every value can be overridden by environment variable, because someone
pooling data may not want private repository names in a central store,
and because a shipped package must not force a naming scheme on anyone.

Nothing here ever fails the caller: identity is descriptive, and a
machine that cannot write its id file or a directory that is not a git
checkout must still be able to record work.
"""

from __future__ import annotations

import functools
import os
import socket
import subprocess
import uuid
from pathlib import Path

MACHINE_ID_PATH = Path.home() / ".config" / "mcp-bifrost" / "machine-id"
MACHINE_ENV = "BIFROST_MACHINE"
PROJECT_ENV = "BIFROST_PROJECT"


@functools.lru_cache(maxsize=1)
def machine_id() -> str:
    """
    Return a stable id for this installation.

    Order of preference:
    1. `$BIFROST_MACHINE` if set — used verbatim, so a fleet can impose
       its own naming scheme without touching this file.
    2. The contents of `MACHINE_ID_PATH` if it exists and is non-empty —
       the id written by a previous run, which is what makes the id
       stable across processes.
    3. A freshly generated `uuid.uuid4().hex[:12]`, which we then try to
       persist to `MACHINE_ID_PATH` so the next process sees the same id.

    If the file cannot be written (read-only home directory, unwritable
    path, etc.) we still return the generated value — the caller gets a
    usable id for this process. The consequence is a new id next time,
    which is worse than a stable one but far better than an exception:
    identity is descriptive, and a machine that cannot write its id file
    must still be able to record work.

    Cached for the process: the id must not change mid-run, and the file
    read is only worth doing once.
    """
    env = os.environ.get(MACHINE_ENV)
    if env:
        return env
    try:
        if MACHINE_ID_PATH.is_file():
            stored = MACHINE_ID_PATH.read_text().strip()
            if stored:
                return stored
    except OSError:
        # Unreadable file is treated the same as absent: fall through to
        # generating a fresh id rather than failing the caller.
        pass
    generated = uuid.uuid4().hex[:12]
    try:
        MACHINE_ID_PATH.parent.mkdir(parents=True, exist_ok=True)
        MACHINE_ID_PATH.write_text(generated)
    except OSError:
        # Unwritable home directory: still return the generated id for
        # this process; next run will generate another one.
        pass
    return generated


@functools.lru_cache(maxsize=1)
def machine_label() -> str:
    """
    Return a human-facing label for this machine — the hostname.

    Purely for telling which box a row came from; never used as an
    identity. Falls back to "unknown" if the hostname cannot be
    determined, because a machine that cannot name itself must still be
    able to record work.
    """
    try:
        return socket.gethostname()
    except OSError:
        return "unknown"


def project_id(start: Path | None = None) -> str:
    """
    Return the project a row belongs to.

    Order of preference:
    1. `$BIFROST_PROJECT` if set — lets someone pooling data impose
       their own naming, and lets a non-git directory still have a
       project identity.
    2. The git remote URL of the repository containing `start` (default:
       the current directory), normalised — see below.
    3. The resolved directory's basename — a directory that is not a git
       checkout still gets a usable, if weaker, project id.

    The remote URL is preferred because it is the only thing that makes
    the SAME project checked out on two machines read as one project
    rather than two; a directory name does not. Normalisation exists for
    exactly that reason: stripping a trailing `.git` and any trailing
    slash, and rewriting an `scp`-style `git@host:owner/repo` into
    `host/owner/repo`, so the same repository read over SSH and over
    HTTPS produces the same id.

    Deliberately NOT cached: a single process can legitimately be asked
    about more than one directory (e.g. a server that patches several
    projects), and the answer depends on the argument.
    """
    env = os.environ.get(PROJECT_ENV)
    if env:
        return env
    directory = Path(start or Path.cwd()).resolve()
    remote = _git_remote(directory)
    if remote:
        return _normalise_remote(remote)
    return directory.name


def describe() -> dict:
    """
    Return a small dict with keys `machine`, `label`, `project`, for a
    caller that wants all three at once (a session row). Takes no
    arguments and uses the current directory for the project, which is
    correct for the server since its working directory IS the project
    being patched.
    """
    return {
        "machine": machine_id(),
        "label": machine_label(),
        "project": project_id(),
    }


def _git_remote(directory: Path) -> str | None:
    """
    Return the origin remote URL of the git repository containing
    `directory`, or None if there isn't one. Runs `git -C <dir> remote
    get-url origin` with a short timeout; any non-zero exit, missing git
    binary, or timeout is treated as "no remote" — a directory that is
    not a git checkout must still be able to record work.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        # OSError covers git not being installed; SubprocessError covers
        # timeout and other invocation failures.
        return None
    if result.returncode != 0:
        return None
    remote = result.stdout.strip()
    return remote or None


def _normalise_remote(remote: str) -> str:
    """
    Normalise a git remote URL so that the same repository read over SSH
    and over HTTPS produces the same id. Steps, in order:
    1. Strip a leading URL scheme (`https://`, `http://`, `ssh://`, `git://`).
    2. If the remainder is scp-style (`user@host:path`), rewrite to `host/path`.
    3. Otherwise drop any remaining `user@` prefix.
    4. Strip a trailing `/`.
    5. Strip a trailing `.git`.
    6. Strip a trailing `/` again.

    These steps exist because the same project on two machines is frequently
    cloned over different transports; an id that differs by transport would
    split one project into several in a pooled store — which is the failure
    this whole module exists to prevent.
    """
    if not remote:
        return ""
    # 1. Strip a leading URL scheme.
    for scheme in ("https://", "http://", "ssh://", "git://"):
        if remote.startswith(scheme):
            remote = remote[len(scheme):]
            break
    # 2. scp-style: user@host:path -> host/path
    if "@" in remote and ":" in remote:
        at = remote.find("@")
        colon = remote.find(":")
        if at != -1 and colon != -1 and at < colon:
            # Ensure the colon is not part of a port (e.g. host:22/path).
            # A port would have digits immediately after the colon and a slash later.
            after_colon = remote[colon+1:]
            if not (after_colon and after_colon[0].isdigit() and "/" in after_colon):
                remote = remote[at+1:colon] + "/" + remote[colon+1:]
    # 3. Drop any remaining user@ prefix.
    if "@" in remote:
        at = remote.find("@")
        # Only drop if the @ is before any slash (i.e. it's a user@host prefix).
        slash = remote.find("/")
        if slash == -1 or at < slash:
            remote = remote[at+1:]
    # 4. Strip a trailing slash.
    if remote.endswith("/"):
        remote = remote[:-1]
    # 5. Strip a trailing .git.
    if remote.endswith(".git"):
        remote = remote[:-4]
    # 6. Strip a trailing slash again.
    if remote.endswith("/"):
        remote = remote[:-1]
    return remote
