"""
Vör — the training-data recorder.

In Norse myth Vör is the goddess who hears and forgets nothing spoken —
apt for a module whose only job is to notice and record what already
crossed the worker boundary, and only when explicitly turned on.

Vör is off by default everywhere. It is on for a project for exactly one
reason: `<project>/.bifrost/vor-consent.json` exists and is valid. That file
is written by `vor on`, which refuses to run without a terminal, explains
what is recorded and where it goes, and asks a yes/no question; it records
what was agreed and when. Deleting the file (`vor off`) turns recording off at the very next call.
A consent that no longer matches the global configuration (it
agreed to local storage and the config now says central, or another URL) does
not activate either: the destination is part of what was consented to.

While active, every worker interaction is written to the project's own
SQLite database (`<project>/.bifrost/vor.db`) — the payload actually sent, the worker's raw
response, which model, tokens in/out, and wall time. Two things this is
for: building a training corpus to distil a smaller worker model for this
project's own four languages, and giving Heimdall's real hit rate
somewhere to be measured from live activity rather than only the fixed
samples in `tests/test_heimdall.py`.

**Why this is safe to ship in the codebase, always compiled in, gated only
by a file's presence:**

1. Every value `record_interaction` is handed here is a value some other
   part of the system already computed for its own purposes (the payload
   actually sent, the worker's actual response, the token/timing figures
   `WorkerResult` already carries). Vör invents nothing and reads nothing
   it was not already given.
2. **What is recorded is never a restored copy, and never an unredacted
   one.** Heimdall's redact-then-restore flow runs before the worker call;
   every call site in `engine.py` passes Vör the `payload` dict it just
   handed `self.worker.run(...)` — never the version with secrets put
   back. `Engine._vor_record` then masks the payload and the response a
   second time (this is what covers an `allow_secrets` send, which goes out
   in clear), and records nothing at all if a secret remains that cannot be
   masked. That removes what Heimdall's patterns recognise; a secret in a
   shape they do not know is recorded like any other text.
3. Heimdall's own activity (pattern names and counts) is not recorded here
   any more: it is usage, not training data, and lives in the operational
   log (`log.py`, table `heimdall`). The old `heimdall_activity` table is
   left in databases that have it and is no longer written.

Since schema_version 1 each row also carries the record the training-log spec
asks for (uid, session, parent, tool and its arguments, request parameters,
finish reason, HTTP status, error, context, applied patch). Outcomes after the
fact are rows in `outcomes`, appended and never edited; `vorcli.py` merges
them on export.
4. Nothing here changes behaviour when inactive. `is_active()` is one
   `Path.is_file()` call per site; every recording function returns
   immediately if it is False.

None of this is a substitute for telling the person you are working with.
`warning_banner()` exists because a database file nobody mentions is not
meaningfully different from one that does not exist as far as informed
consent goes — see its own docstring.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import socket
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import config as _config

_INSTALL_ROOT = Path(__file__).resolve().parent.parent
# BIFROST_VOR_DIR replaces the per-project locations of the consent file and
# the database. The test suite sets it so that server processes it starts as
# children, which never see an in-process patch, stay out of real projects.
# Consent still decides activation; only where its file lives moves.
_ENV_DIR = os.environ.get("BIFROST_VOR_DIR")
_DATA_DIR = Path(_ENV_DIR) if _ENV_DIR else _INSTALL_ROOT / "training-data"
# None means the per-project default (`<project>/.bifrost/...`).
DB_PATH: Path | None = _DATA_DIR / "vor.db" if _ENV_DIR else None
CONSENT_PATH: Path | None = _DATA_DIR / "vor-consent.json" if _ENV_DIR else None

CONSENT_VERSION = 1
_project_root_override: Path | None = None


def set_project_root(root: Path | str | None) -> None:
    """The server calls this once with the root it serves."""
    global _project_root_override
    _project_root_override = Path(root).resolve() if root else None


def project_root() -> Path:
    return _project_root_override or _config.project_root()


def consent_path(root: Path | None = None) -> Path:
    return CONSENT_PATH or (root or project_root()) / ".bifrost" / "vor-consent.json"


def db_path(root: Path | None = None) -> Path:
    return DB_PATH or (root or project_root()) / ".bifrost" / "vor.db"


def read_consent(root: Path | None = None) -> dict | None:
    """The consent record if the file exists and is well-formed, else None."""
    try:
        data = json.loads(consent_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    sha = data.get("explanation_sha256")
    ok = (isinstance(data.get("version"), int)
          and isinstance(data.get("agreed_at"), str) and data["agreed_at"]
          and isinstance(data.get("project"), str) and data["project"]
          and data.get("store") in _config.STORES
          and isinstance(sha, str) and len(sha) == 64
          and (data.get("central_url") is None
               or isinstance(data.get("central_url"), str)))
    return data if ok else None


def write_consent(path: Path, *, project: str, store: str,
                  central_url: str | None, explanation: str) -> dict:
    """Write the consent record (mode 0600) and return it."""
    record = {
        "version": CONSENT_VERSION,
        "agreed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "os_user": getpass.getuser(),
        "hostname": socket.gethostname(),
        "project": project,
        "store": store,
        "central_url": central_url,
        "explanation_sha256":
            hashlib.sha256(explanation.encode("utf-8")).hexdigest(),
        # The exact text the person was shown: the sha alone proves nothing
        # to whoever later asks what was agreed to.
        "explanation": explanation,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(record, indent=2) + "\n")
    os.chmod(path, 0o600)
    return record


def inactive_reason(root: Path | None = None) -> str | None:
    """Why Vör is not recording for this project, or None when it is."""
    cfg = _config.load()
    if cfg.error:
        return f"configuration error: {cfg.error}"
    consent = read_consent(root)
    if consent is None:
        return "no consent for this project (run `vor on`)"
    if destination_changed(consent, cfg):
        return (f"destination changed to {cfg.destination}: run `vor on`")
    return None


def consent_destination(consent: dict) -> str:
    """Where the consent said the rows go: the central URL, or "local"."""
    if consent["store"] == "central" and consent.get("central_url"):
        return consent["central_url"]
    return "local"


def destination_changed(consent: dict, cfg) -> bool:
    return consent["store"] != cfg.store or (
        cfg.store == "central" and consent.get("central_url") != cfg.url)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS interactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    lang TEXT,
    op TEXT,
    mode TEXT,
    system_prompt TEXT NOT NULL,
    payload TEXT NOT NULL,
    response TEXT,
    model TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER,
    ms INTEGER,
    prompt_ver TEXT,
    gate_outcome TEXT,
    porta TEXT
);

-- Outcomes are events, never edits: a verify result, a revert, a human label
-- is appended and the reader merges them. This is what lets a record's
-- outcome change after the fact (a revert days later) without rewriting a row
-- another store may already hold.
CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    data TEXT
);
CREATE INDEX IF NOT EXISTS idx_outcomes_uid ON outcomes(uid);

-- How far mcp-bifrost-sync has shipped each table (see sync.py).
CREATE TABLE IF NOT EXISTS sync_state (
    table_name TEXT PRIMARY KEY,
    high_water TEXT
);
"""

# Columns added to `interactions` after the first 279 real rows existed (the
# training-log spec, schema_version 1). Added by ALTER, never by recreating the
# table, so an existing corpus survives; `uid` also gets a unique index once
# every row has one. The old `heimdall_activity` table is left alone in
# databases that have it: Heimdall's counts are usage statistics and live in
# the operational log now (log.py `heimdall`), so nothing writes it any more.
_NEW_COLUMNS = (
    ("uid", "TEXT"), ("schema_version", "INTEGER"), ("session_id", "TEXT"),
    ("parent_uid", "TEXT"), ("project", "TEXT"), ("tool", "TEXT"),
    ("tool_args", "TEXT"), ("entity", "TEXT"), ("provider", "TEXT"),
    ("request_params", "TEXT"), ("finish_reason", "TEXT"),
    ("http_status", "INTEGER"), ("error", "TEXT"), ("context", "TEXT"),
    ("applied_patch", "TEXT"), ("files_after", "TEXT"),
    # ISO UTC of the last change to the row (insert, gate label, applied
    # patch): what lets sync.py re-ship a row that changed after it was sent.
    ("updated_at", "TEXT"),
)

SCHEMA_VERSION = 1

def is_active() -> bool:
    """Valid consent for this project that matches the configuration."""
    return inactive_reason() is None


def warning_banner() -> str | None:
    """
    One short line `server.py` prepends to every worker-backed tool response
    while Vör is active, on every call and not once per process: the person
    deciding whether to go on should be able to see, in the response in front
    of them, that this call is being stored and where. The longer explanation
    (what is recorded, what masking does and does not cover) is what
    `vor on` shows before consent is recorded; repeating it
    here would only be skimmed past, which is why this line is short.
    """
    if not is_active():
        return None
    cfg = _config.load()
    where = cfg.url if cfg.central else "local"
    return (f"Vör recording: this call's code and answer are stored "
            f"({where}).\n")


def _connect() -> sqlite3.Connection:
    path = db_path()
    # The directory holds source code from this project: owner only.
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.name == ".bifrost":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    existed = path.exists()
    conn = sqlite3.connect(path)
    if not existed:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    # This database is install-relative, so every project served by one installation shares one file.
    # Several MCP server processes — one per project, the normal way this gets used — write to it concurrently.
    # Without a busy timeout SQLite fails a contended write immediately with "database is locked";
    # with one it waits and retries for up to five seconds, far longer than any of these writes needs.
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.executescript(_SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """
    Bring an older `interactions` table up to the current columns without
    losing a row. Rows written before the record existed get a uid (so the
    export can name them) and schema_version 0 (so a reader knows which
    fields were never captured for them). Idempotent and safe to race: a
    second process that loses an ALTER sees "duplicate column" and moves on,
    and the backfill only touches rows that still have no uid.
    """
    existing = {r[1] for r in conn.execute("PRAGMA table_info(interactions)")}
    for column, sql_type in _NEW_COLUMNS:
        if column not in existing:
            try:
                conn.execute(
                    f"ALTER TABLE interactions ADD COLUMN {column} {sql_type}")
            except sqlite3.OperationalError as e:
                if "duplicate column name" not in str(e).lower():
                    raise
    conn.execute("UPDATE interactions SET uid = lower(hex(randomblob(16))) "
                 "WHERE uid IS NULL")
    conn.execute("UPDATE interactions SET schema_version = 0 "
                 "WHERE schema_version IS NULL")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_interactions_uid "
                 "ON interactions(uid)")
    conn.execute("UPDATE interactions SET updated_at = ts "
                 "WHERE updated_at IS NULL")
    # `eid` names an outcome event across machines (its local id does not),
    # which is what lets a shipped event be recognised as the same one.
    if "eid" not in {r[1] for r in conn.execute("PRAGMA table_info(outcomes)")}:
        try:
            conn.execute("ALTER TABLE outcomes ADD COLUMN eid TEXT")
        except sqlite3.OperationalError as e:
            if "duplicate column name" not in str(e).lower():
                raise
    conn.execute("UPDATE outcomes SET eid = lower(hex(randomblob(16))) "
                 "WHERE eid IS NULL")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_outcomes_eid "
                 "ON outcomes(eid)")
    conn.commit()


_HOME_RE = re.compile(r"(?<![\w.~-])/(?:home|Users)/[^/\s\"'`:;,)\]}]+")


def scrub_paths(text: str, root: str | os.PathLike | None = None) -> str:
    """
    Local paths out of a string about to be stored: the project root becomes
    repo-relative (the root and its trailing slash vanish) and any other
    `/home/<user>` or `/Users/<user>` becomes `~`. The spec's redaction rule;
    what a path reveals is the username and the layout of one machine, which
    is no part of what a model should learn.
    """
    if root:
        r = str(root).rstrip("/")
        if r:
            text = text.replace(r + "/", "").replace(r, ".")
    return _HOME_RE.sub("~", text)


def _json(value) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False)


def record_interaction(
    *, lang: str | None, op: str, mode: str, system_prompt: str,
    payload: dict, response: str | None, model: str | None,
    tokens_in: int | None, tokens_out: int | None, ms: int | None,
    prompt_ver: str | None = None, gate_outcome: str | None = None,
    porta: str | None = None,
    uid: str | None = None, session_id: str | None = None,
    parent_uid: str | None = None, project: str | None = None,
    tool: str | None = None, tool_args: dict | None = None,
    entity: str | None = None, provider: str | None = None,
    request_params: dict | None = None, finish_reason: str | None = None,
    http_status: int | None = None, error: str | None = None,
    context: dict | None = None,
) -> int | None:
    """
    Record one worker call. `payload` must be the exact dict handed to
    `WorkerClient.run(...)` at the call site this is invoked from — after
    Heimdall's redaction, if any ran — never a copy with secrets restored
    (the engine also masks it again before calling this; see item 2 above).
    Every current call site already builds that dict before this point for
    its own purposes; this reuses it rather than building anything new.

    Returns the inserted row's id (or None if Vör is inactive or the write
    failed), for a later `update_outcome` call once the gate outcome is
    known — this function is called immediately after the worker answers,
    before any gate has run, so `gate_outcome`/`porta` are almost always
    None here in practice and filled in afterwards.

    Silently does nothing if Vör is inactive, and never lets a recording
    failure break a real write — a training-data database being briefly
    unwritable is not a reason to fail the caller's actual job.
    """
    if not is_active():
        return None
    try:
        with _connect() as conn:
            cur = conn.execute(
                "INSERT INTO interactions (ts, lang, op, mode, system_prompt,"
                " payload, response, model, tokens_in, tokens_out, ms,"
                " prompt_ver, gate_outcome, porta, uid, schema_version,"
                " session_id, parent_uid, project, tool, tool_args, entity,"
                " provider, request_params, finish_reason, http_status,"
                " error, context, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    lang, op, mode, system_prompt,
                    json.dumps(payload, ensure_ascii=False),
                    response, model, tokens_in, tokens_out, ms,
                    prompt_ver, gate_outcome, porta,
                    uid or uuid.uuid4().hex, SCHEMA_VERSION,
                    session_id, parent_uid, project, tool or op,
                    _json(tool_args), entity, provider, _json(request_params),
                    finish_reason, http_status, error, _json(context),
                    _stamp(),
                ),
            )
            return cur.lastrowid
    except (OSError, sqlite3.Error):
        # OSError covers the filesystem being unwritable; sqlite3.Error
        # covers lock contention and schema problems. A training-data
        # database that briefly cannot be written is never a reason to
        # fail the caller's actual job.
        return None


def update_outcome(interaction_id: int | None, *, gate_outcome: str,
                   porta: str | None) -> None:
    """
    Label a previously-recorded interaction with what actually happened to
    it — "ok", or the name of whichever gate rejected it — once that is
    known. `record_interaction` fires right after the worker answers,
    before any gate has run, so this fills in the label a gate's decision
    produces afterwards, in a second pass rather than at insert time.

    A no-op for `interaction_id is None` (covers both "Vör was inactive
    when the row would have been inserted" and any caller passing through a
    `_vor_record` result unchanged), and, like `record_interaction`, never
    lets a recording failure break the caller's actual job.
    """
    if interaction_id is None or not is_active():
        return
    try:
        with _connect() as conn:
            conn.execute(
                "UPDATE interactions SET gate_outcome = ?, porta = ?, "
                "updated_at = ? WHERE id = ?",
                (gate_outcome, porta, _stamp(), interaction_id),
            )
            # The columns above are the current label; the event is the
            # history that a later reader merges (and that a collector, which
            # only ever appends, can ship).
            conn.execute(
                "INSERT INTO outcomes (uid, ts, kind, data, eid) "
                "SELECT uid, ?, 'gate', ?, ? FROM interactions WHERE id = ?",
                (_now(), json.dumps({"gate_outcome": gate_outcome,
                                     "porta": porta}), uuid.uuid4().hex,
                 interaction_id),
            )
    except (OSError, sqlite3.Error):
        # OSError covers the filesystem being unwritable; sqlite3.Error
        # covers lock contention and schema problems. A training-data
        # database that briefly cannot be written is never a reason to
        # fail the caller's actual job.
        pass


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _stamp() -> str:
    """Microsecond UTC stamp for `updated_at`: a change in the same second as
    a sync still sorts after the high-water mark that sync recorded."""
    return datetime.now(timezone.utc).isoformat()


def update_applied(interaction_id: int | None, *, applied_patch: str | None,
                   files_after: list[dict] | None) -> None:
    """
    Record what a call actually wrote: the unified diff and the hashes of the
    files as it left them. Written once, when the write has landed; a later
    revert does not change it (the revert is an event) because the record of
    what the worker's answer produced stays true.

    The columns are the local copy; the `applied` event is what travels (a
    collector never updates an interaction, it only appends events).
    """
    if interaction_id is None or not is_active():
        return
    try:
        with _connect() as conn:
            conn.execute(
                "UPDATE interactions SET applied_patch = ?, files_after = ?, "
                "updated_at = ? WHERE id = ?",
                (applied_patch, _json(files_after), _stamp(), interaction_id))
            conn.execute(
                "INSERT INTO outcomes (uid, ts, kind, data, eid) "
                "SELECT uid, ?, 'applied', ?, ? FROM interactions WHERE id = ?",
                (_now(), json.dumps({"patch": applied_patch,
                                     "files_after": files_after},
                                    ensure_ascii=False),
                 uuid.uuid4().hex, interaction_id))
    except (OSError, sqlite3.Error):
        pass


def append_event(uid: str | None, kind: str, data: dict) -> None:
    """
    Append an outcome event (`verify`, `reverted`, `human_label`) to an
    interaction, by uid.

    Unlike recording, this does not require the marker: a patch can be
    reverted after Vör was switched off, and leaving the row labelled "ok"
    because of that would put a rolled-back example into a training set. It
    only ever adds a fact about a row that already exists, so a database that
    is not there is simply left alone, never created.
    """
    if not uid or not db_path().is_file():
        return
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO outcomes (uid, ts, kind, data, eid)"
                " VALUES (?,?,?,?,?)",
                (uid, _now(), kind, json.dumps(data, ensure_ascii=False),
                 uuid.uuid4().hex))
    except (OSError, sqlite3.Error):
        pass


def uid_of(interaction_id: int | None) -> str | None:
    if interaction_id is None or not db_path().is_file():
        return None
    try:
        with _connect() as conn:
            row = conn.execute("SELECT uid FROM interactions WHERE id = ?",
                               (interaction_id,)).fetchone()
        return row[0] if row else None
    except (OSError, sqlite3.Error):
        return None
