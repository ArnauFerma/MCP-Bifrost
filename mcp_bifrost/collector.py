#!/usr/bin/env python3
"""
mcp-bifrost-collector — the central register that receives rows from a fleet of machines.

One host receives `patches`, `health`, `sessions`, `heimdall`, `interactions`
and `outcomes` rows pushed by `mcp-bifrost-sync` from every machine running
bifrost, so cost and efficacy can be read across a fleet instead of one
project at a time.

NOTHING in this repository names a particular host. The author runs it on
one machine on a Tailscale network; that is a deployment, expressed entirely
in configuration, and anyone may run their own.

The safety posture matters more here than anywhere else in the project
because this endpoint ingests source code and instructions: it REFUSES TO
START until at least one token is registered (`add-machine NAME`), and every
request must carry one. That refusal is deliberate and is the one failure
this program is loud about, because the mistake is invisible — a collector
open to a network looks exactly like one that is not until someone finds it.

It is append-only by design: it accepts rows and never serves them back over
HTTP. Reading is done with `mcp-bifrost-report` or sqlite3 against the file,
locally. An endpoint that could also read out would turn one leaked token
into full disclosure of every machine's code.

Idempotency: a patch, health, session or heimdall row carries the machine it
came from and its id on that machine, and the store has a UNIQUE constraint on
that; an interaction is keyed by its uid and an outcome event by its eid. A
client that retries after a timeout cannot duplicate. That is what makes sync
safe to re-run and safe to crash. Interactions and outcomes are insert-only: a
second row with an existing uid or eid changes nothing, so no machine can
overwrite another's training data. Whatever changes after an interaction was
recorded (its gate label, the patch it applied, a revert) arrives as an
`outcomes` event.

Transport security — read this before deploying
-----------------------------------------------
There is NO TLS in this process, deliberately (stdlib only, no certificates
to manage). Confidentiality and integrity on the wire come from the network
underneath: Tailscale (WireGuard). Therefore:
  * the container must bind ONLY the Tailscale address (`--host 100.x.y.z`,
    and publish the port on that address alone, never 0.0.0.0 on a host that
    has a public interface);
  * a bearer token over plain HTTP on any other network is readable by anyone
    on the path (clients accept `http://` only for loopback and Tailscale
    hosts, `https://` behind a TLS proxy otherwise).

Identity
--------
`mcp-bifrost-collector add-machine NAME` makes a random token
(secrets.token_urlsafe(32)), prints it once and stores only sha256(token) ->
NAME in `tokens.json` beside the store (0600). Every row of a request is
written with the machine of the token that authenticated it; a body `machine`
(or a row-level one) that disagrees is a 400. The file is re-read on every
request, so `revoke-machine` takes effect at once without a restart.

Files: the store and tokens file are created 0600, and a directory this
program creates is 0700 (an existing directory is left as it is; an existing
store with looser permissions is tightened).

Store layout: `--store` is a DIRECTORY holding `ops.db` (usage: patches,
health, sessions, heimdall, ingest_log, project_machines), `vor.db` (training:
interactions, outcomes; never a machine column) and `tokens.json`.

Roles: each token is a "machine" (may POST /ingest and /forget) or a "viewer"
(may GET /summary and /, the read-only usage page of mcp_bifrost/summary.py,
which reads ops.db and only COUNT(*) per project from vor.db). /healthz is
open and carries no data. Still no endpoint returns a row.

Deleting: `POST /forget {"project": ...}` lets a machine delete a project it
has itself sent rows for (`project_machines` in ops.db records that link). It
removes every row of the project from both databases and answers with the
counts. A machine can therefore erase only what it could have sent; it cannot
read anything, and cannot touch another project's rows.

Local administration (no HTTP route, by design — see central-register.md):
`add-machine`, `add-viewer`, `revoke-machine` (any role), `list-machines`,
`list-viewers`, `delete-project PROJECT` (any project; asks first), `backup
OUT_DIR`. Run `mcp-bifrost-collector --help` for the server flags.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# The store is a DIRECTORY holding two databases: ops.db (usage numbers, no
# code: patches, health, sessions, heimdall, ingest_log) and vor.db (the
# training data: interactions, outcomes). The summary page reads ops.db and
# only COUNT(*) from vor.db, so it can never show source code.
DEFAULT_STORE = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "mcp-bifrost" / "central"
DEFAULT_PORT = 8797
OPS_DB = "ops.db"
VOR_DB = "vor.db"

_OPS_SCHEMA = """
        -- The patches, health and sessions tables mirror mcp_bifrost/log.py's
        -- schemas column for column, because ingest_rows drops keys the
        -- destination lacks -- so a column missing here is not an error, it is
        -- silent data loss that still reports success. A test asserts these
        -- stay in step with the local schemas rather than trusting this comment.
        CREATE TABLE IF NOT EXISTS patches (
            machine TEXT NOT NULL,
            id TEXT,
            ts TEXT,
            session TEXT,
            grup TEXT,
            op TEXT,
            fitxer TEXT,
            simbol TEXT,
            start_byte INTEGER,
            end_byte INTEGER,
            estat TEXT,
            porta TEXT,
            blob_abans TEXT,
            head_sha TEXT,
            instruccio TEXT,
            rationale TEXT,
            src_b INTEGER,
            out_b INTEGER,
            in_b INTEGER,
            resp_b INTEGER,
            tin INTEGER,
            tout INTEGER,
            cache_hit INTEGER,
            override TEXT,
            ms INTEGER,
            prompt_ver TEXT,
            entity TEXT,
            project TEXT,
            sha_despres TEXT,
            reverted_at TEXT,
            reverted_by TEXT,
            vor_uid TEXT,
            updated_at TEXT,
            UNIQUE(machine, id)
        );
        CREATE TABLE IF NOT EXISTS health (
            machine TEXT NOT NULL,
            id TEXT,
            ts TEXT,
            session TEXT,
            entity TEXT,
            state TEXT,
            detail TEXT,
            ms INTEGER,
            project TEXT,
            UNIQUE(machine, session, id)
        );
        CREATE TABLE IF NOT EXISTS sessions (
            machine TEXT NOT NULL,
            id TEXT,
            ts TEXT,
            label TEXT,
            project TEXT,
            version TEXT,
            UNIQUE(machine, id)
        );
        -- heimdall mirrors log.py's heimdall table: counts and pattern names
        -- only, never the matched text. Usage statistics, so it lives here.
        CREATE TABLE IF NOT EXISTS heimdall (
            machine TEXT NOT NULL,
            id TEXT,
            ts TEXT,
            session TEXT,
            project TEXT,
            lang TEXT,
            op TEXT,
            findings_count INTEGER,
            pattern_names TEXT,
            action TEXT,
            UNIQUE(machine, id)
        );
        -- Audit of what each machine pushed: who, when, how many rows per
        -- table. The training tables carry no machine, so this is the only
        -- place a machine and a training push are ever linked, and it holds
        -- counts, not content.
        CREATE TABLE IF NOT EXISTS ingest_log (
            ts TEXT,
            machine TEXT,
            table_name TEXT,
            rows INTEGER
        );
        -- Which machine has sent rows of which project (from the `project` of
        -- the rows of any table). It is the only thing that lets a machine
        -- ask to delete a project (POST /forget): one that never sent it may
        -- not. Names, no content.
        CREATE TABLE IF NOT EXISTS project_machines (
            project TEXT,
            machine TEXT,
            UNIQUE(project, machine)
        );
        -- The consent trail: what a person agreed to (the exact text and its
        -- sha256), when, as which OS user, for which destination, sent by the
        -- client before any training row of the project. The collector refuses
        -- interactions of a project that has no row here. Deleted with the
        -- project (it has a project column).
        CREATE TABLE IF NOT EXISTS consents (
            machine TEXT,
            project TEXT NOT NULL,
            agreed_at TEXT NOT NULL,
            text_sha256 TEXT NOT NULL,
            text TEXT,
            store TEXT,
            central_url TEXT,
            os_user TEXT,
            received_at TEXT,
            UNIQUE(machine, project, agreed_at, text_sha256)
        );
"""

_VOR_SCHEMA = """
        -- interactions: fine-tuning pairs. Deliberately no machine column.
        -- A fine-tuning pair is (input, output); machine, operator and person
        -- contribute nothing to training, so they are not collected. (The
        -- token still authenticates the request; ops.db's ingest_log records
        -- that a machine pushed N rows, never which rows.)
        -- project is kept for exactly one reason, revocability: without a
        -- grouping key the only possible deletions are everything and nothing,
        -- so a later "take my repository out" would be unanswerable.
        -- It is a delete handle, not traceability.
        -- uid is the client's own random record id and the key. The table is
        -- INSERT-ONLY: a re-sent uid is ignored, never updated, so no machine
        -- can overwrite another's row. What changes after the fact (gate
        -- label, applied patch, revert) arrives as outcomes events. The
        -- client's integer row id is meaningless here and is not stored.
        CREATE TABLE IF NOT EXISTS interactions (
            uid TEXT NOT NULL UNIQUE,
            project TEXT,
            ts TEXT,
            lang TEXT,
            op TEXT,
            mode TEXT,
            system_prompt TEXT,
            payload TEXT,
            response TEXT,
            model TEXT,
            tokens_in INTEGER,
            tokens_out INTEGER,
            ms INTEGER,
            prompt_ver TEXT,
            gate_outcome TEXT,
            porta TEXT,
            schema_version INTEGER,
            session_id TEXT,
            parent_uid TEXT,
            tool TEXT,
            tool_args TEXT,
            entity TEXT,
            provider TEXT,
            request_params TEXT,
            finish_reason TEXT,
            http_status INTEGER,
            error TEXT,
            context TEXT,
            applied_patch TEXT,
            files_after TEXT,
            updated_at TEXT
        );
        -- outcomes mirror vor.py's outcomes plus `eid`, the event's identity
        -- across machines (the local integer id is not unique between them).
        -- Events are append-only: a re-sent eid is ignored. They carry the
        -- interaction's uid, so no machine is needed and none is stored.
        CREATE TABLE IF NOT EXISTS outcomes (
            eid TEXT NOT NULL UNIQUE,
            uid TEXT NOT NULL,
            ts TEXT,
            kind TEXT,
            data TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_outcomes_uid ON outcomes(uid);
"""

_SCHEMAS = {"ops": _OPS_SCHEMA, "vor": _VOR_SCHEMA}


def _create_schema(path: str | Path, which: str) -> sqlite3.Connection:
    """Connect, set WAL and create the declared tables of `which` ("ops" or
    "vor") if absent.

    This is the one place the schema is declared. `open_db` wraps it to add
    file modes and migration; it also runs it against ":memory:" to get the
    declared columns without a second copy of the schema to keep in step.
    """
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMAS[which])
    return conn


def _private_dir(directory: Path) -> None:
    """Create `directory` 0700 if it does not exist; never touch one that does."""
    if directory.exists():
        return
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)  # mkdir's mode is masked by the umask


def _write_private(path: Path, data: str) -> None:
    """Atomically write a 0600 file (never readable by others, even briefly)."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def open_db(path: str | Path, which: str) -> sqlite3.Connection:
    """Open one database of the store ("ops" or "vor"): 0600 file in a 0700
    directory (if created here), WAL, tables created if absent, and columns
    added to tables an older version created. For ops.db, `project_machines`
    is also filled from the rows the database already holds when it is empty.

    Migration matters because `ingest_rows` drops keys the destination lacks:
    without it a store made by an older version would keep reporting success
    while silently losing every new column.
    """
    path = Path(path)
    _private_dir(path.parent)
    if not path.exists():
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    if _mode(path) != 0o600:
        os.chmod(path, 0o600)
    conn = _create_schema(path, which)
    ref = _create_schema(":memory:", which)
    try:
        for (table,) in ref.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for _cid, name, ctype, _notnull, _dflt, _pk in ref.execute(f"PRAGMA table_info({table})"):
                if name not in have:
                    # ADD COLUMN cannot carry NOT NULL without a default, so the
                    # constraint is not applied to a migrated column.
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ctype}")
        if which == "ops":
            _backfill_links(conn)
        conn.commit()
    finally:
        ref.close()
    return conn


def _backfill_links(conn: sqlite3.Connection) -> None:
    """Fill an empty project_machines from the (machine, project) pairs the
    usage tables already hold (a store older than the table). Idempotent: a
    filled table is left alone, and a row is never inserted twice."""
    if conn.execute("SELECT 1 FROM project_machines LIMIT 1").fetchone():
        return
    for table in ("patches", "health", "sessions", "heimdall"):
        conn.execute(
            "INSERT OR IGNORE INTO project_machines (project, machine) "
            f"SELECT DISTINCT project, machine FROM {table} "
            "WHERE project IS NOT NULL AND project != ''")


def _mode(path: Path) -> int:
    return os.stat(path).st_mode & 0o777


def open_ops(store: str | Path) -> sqlite3.Connection:
    """ops.db of a store directory: usage numbers, no code."""
    return open_db(Path(store) / OPS_DB, "ops")


def open_vor(store: str | Path) -> sqlite3.Connection:
    """vor.db of a store directory: the training data."""
    return open_db(Path(store) / VOR_DB, "vor")


# Which database each table lives in, how a re-sent row is treated, and the
# key that identifies it.
#   upsert: the client is authoritative, a later row replaces the earlier one
#           (a patch is reverted after it was synced). Only patches, which is
#           scoped to its machine.
#   ignore: append-only, a re-sent row changes nothing (everything else,
#           interactions and outcomes included).
TABLE_DB = {"patches": "ops", "health": "ops", "sessions": "ops", "heimdall": "ops",
            "consents": "ops", "interactions": "vor", "outcomes": "vor"}
_UPSERT_KEY = {"patches": ("machine", "id")}
# Training tables never carry the machine, whatever a client sends.
_NO_MACHINE = ("interactions", "outcomes")
# Keys of an incoming row that are understood but never stored: the client's
# local integer id means nothing in a table keyed by uid/eid.
_SILENT_KEYS = {"interactions": {"id", "machine"}, "outcomes": {"id", "machine"}}


# Patch columns that can hold code or free text. Never stored in ops.db.
NEVER_IN_OPS = {"patches": frozenset({"blob_abans", "instruccio", "rationale"})}


def _norm(v):
    return int(v) if isinstance(v, bool) else v


def ingest_rows(conn: sqlite3.Connection, table: str, rows: list[dict], machine: str) -> dict:
    """Store rows in one table and return
    {"accepted", "ignored"[, "updated"][, "unknown_columns"]}.

    Only columns the table declares are stored. A key the table lacks is
    dropped and counted (distinct names), not rejected, so a fleet running
    mixed versions keeps syncing; a declared column the row lacks is NULL.
    """
    stats = {"accepted": 0, "ignored": 0}
    if not rows:
        return stats
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    # machine is forced to the authenticated value rather than trusting the body:
    # a client may not label itself as another machine.
    stored = [c for c in cols if not (c == "machine" and table in _NO_MACHINE)]
    known = set(cols) | {"machine"} | _SILENT_KEYS.get(table, set())
    unknown = {k for row in rows for k in row} - known
    # Defence in depth: ops.db holds numbers, never code or free text, even if
    # an old or misconfigured client sends them. Stored NULL, counted apart.
    dropped = {k for row in rows for k in row} & NEVER_IN_OPS.get(table, frozenset())
    key = _UPSERT_KEY.get(table)
    placeholders = ", ".join("?" * len(stored))
    names = ", ".join(stored)
    updated = 0
    for row in rows:
        values = []
        for c in stored:
            if c == "machine":
                values.append(machine)
            elif c == "received_at" and table == "consents":
                values.append(datetime.now(timezone.utc).isoformat())
            elif c in NEVER_IN_OPS.get(table, ()):
                values.append(None)
            elif c == "session" and (row.get(c) is None or row.get(c) == ""):
                # SQLite treats NULL as distinct in a UNIQUE constraint, so a missing session
                # would defeat UNIQUE(machine, session, id) and allow duplicates.
                values.append("")
            else:
                values.append(row.get(c))
        if key is None:
            cur = conn.execute(f"INSERT OR IGNORE INTO {table} ({names}) VALUES ({placeholders})", values)
            stats["accepted" if cur.rowcount == 1 else "ignored"] += 1
            continue
        where = " AND ".join(f"{k} = ?" for k in key)
        kv = [values[stored.index(k)] for k in key]
        old = conn.execute(f"SELECT {names} FROM {table} WHERE {where}", kv).fetchone()
        if old is None:
            conn.execute(f"INSERT OR IGNORE INTO {table} ({names}) VALUES ({placeholders})", values)
            stats["accepted"] += 1
            continue
        if [_norm(v) for v in old] == [_norm(v) for v in values]:
            stats["ignored"] += 1
            continue
        if "updated_at" in stored:
            i = stored.index("updated_at")
            if old[i] and values[i] and str(values[i]) < str(old[i]):
                stats["ignored"] += 1  # a stale resend must not undo a newer state
                continue
        sets = ", ".join(f"{c} = ?" for c in stored if c not in key)
        conn.execute(f"UPDATE {table} SET {sets} WHERE {where}",
                     [v for c, v in zip(stored, values) if c not in key] + kv)
        updated += 1
    conn.commit()
    if updated:
        stats["updated"] = updated
    if unknown:
        stats["unknown_columns"] = len(unknown)
    if dropped:
        stats["dropped_columns"] = len(dropped)
    return stats


DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_BODY_MIB = 16

# Tables /ingest accepts. Anything else is refused with 400 naming it: a 200
# that stored nothing (the old behaviour for `interactions`) is silent data loss.
# Add a table here only when its insert path exists.
KNOWN_TABLES = ("consents", "patches", "health", "sessions", "heimdall", "interactions", "outcomes")
# The identity column a training row must carry, because it is the
# dedupe key and a NULL would defeat the UNIQUE constraint.
_REQUIRED_KEY = {"interactions": "uid", "outcomes": "eid"}

_SCALARS = (str, int, float, bool, type(None))
_INT64 = 2 ** 63


def _validate_payload(payload: dict, machine: str) -> str | None:
    """Return a human message describing the first problem, or None.

    Everything is checked before anything is written, so a bad row cannot
    leave half a request committed, and no SQLite bind error can surface as a
    dropped connection.
    """
    for key in payload:
        if key != "machine" and key not in KNOWN_TABLES:
            return (f"unknown table {key!r}; this collector accepts "
                    f"{', '.join(KNOWN_TABLES)}")
    for table in KNOWN_TABLES:
        rows = payload.get(table)
        if rows is None:
            continue
        if not isinstance(rows, list):
            return f"{table} must be a list of rows"
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                return f"{table}[{i}] must be an object"
            for col, val in row.items():
                if not isinstance(val, _SCALARS):
                    return (f"{table}[{i}].{col} is a nested {type(val).__name__}; "
                            "row values must be strings, numbers, booleans or null")
                if isinstance(val, int) and not isinstance(val, bool) and not -_INT64 <= val < _INT64:
                    return f"{table}[{i}].{col} is an integer too large for the store"
            # Training rows never store a machine, so one a client sends is moot.
            if table not in _REQUIRED_KEY and "machine" in row and row["machine"] != machine:
                return f"{table}[{i}].machine does not match the authenticated machine"
            need = _REQUIRED_KEY.get(table)
            if need and not (isinstance(row.get(need), str) and row[need]):
                return f"{table}[{i}].{need} is required and must be a non-empty string"
            if table == "consents":
                for field in ("project", "agreed_at", "text_sha256"):
                    if not (isinstance(row.get(field), str) and row[field]):
                        return f"consents[{i}].{field} is required and must be a non-empty string"
                text = row.get("text")
                if text is not None and (not isinstance(text, str) or
                        hashlib.sha256(text.encode("utf-8")).hexdigest() != row["text_sha256"]):
                    return f"consents[{i}].text does not match its text_sha256"
    return None


def _missing_consent(store: Path, payload: dict) -> str | None:
    """A 409 message when the request carries training data the collector has
    no consent record for, else None. Checked before anything is written.

    An interaction needs a consent row for its project (in this request or
    already stored, from any machine); an outcome needs its interaction (in
    this request or already stored). Rows already on a server are untouched:
    this gates new ingests only.
    """
    interactions = payload.get("interactions") or []
    outcomes = payload.get("outcomes") or []
    projects = {r.get("project") or "" for r in interactions}
    projects -= {c["project"] for c in payload.get("consents") or []}
    if projects:
        ops = open_ops(store)
        try:
            projects = {p for p in projects if not ops.execute(
                "SELECT 1 FROM consents WHERE project = ?", (p,)).fetchone()}
        finally:
            ops.close()
    if projects:
        names = ", ".join(sorted(repr(p) if p else "(no project)" for p in projects))
        return (f"no consent record for project {names}; send its `consents` row "
                "first (run a current client: `mcp-bifrost-sync`)")
    uids = {o["uid"] for o in outcomes if isinstance(o.get("uid"), str)}
    uids -= {r.get("uid") for r in interactions}
    if uids:
        vor = open_vor(store)
        try:
            uids = {u for u in uids if not vor.execute(
                "SELECT 1 FROM interactions WHERE uid = ?", (u,)).fetchone()}
        finally:
            vor.close()
    if uids:
        return f"outcomes refer to interaction(s) unknown to this collector: {', '.join(sorted(uids)[:5])}"
    return None


_MACHINE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


ROLES = ("machine", "viewer")


def default_tokens_path(store: Path) -> Path:
    """tokens.json lives inside the store directory, so one volume holds everything."""
    return Path(store) / "tokens.json"


def load_tokens(path: Path | str) -> dict[str, tuple[str, str]]:
    """sha256(token) hex -> (name, role). Raises ValueError on a malformed file.

    An entry is {"name": ..., "role": "machine"|"viewer"}.
    """
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict):
        raise ValueError("tokens file must be a JSON object of sha256 -> entry")
    out: dict[str, tuple[str, str]] = {}
    for k, v in data.items():
        if (isinstance(v, dict) and isinstance(v.get("name"), str)
                and v.get("role", "machine") in ROLES):
            out[k] = (v["name"], v.get("role", "machine"))
        else:
            raise ValueError("tokens file must be a JSON object of sha256 -> entry")
    return out


def _dump_tokens(mapping: dict[str, tuple[str, str]]) -> str:
    return json.dumps({h: {"name": n, "role": r} for h, (n, r) in mapping.items()},
                      indent=2, sort_keys=True) + "\n"


# ------------------------------------------------------------ deleting a project

def _store_dbs(store: Path) -> list[Path]:
    return [p for p in (store / OPS_DB, store / VOR_DB) if p.exists()]


def _project_clauses(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """(table, WHERE clause taking the project) for every table of this
    database that holds rows of a project, in deletion order. `outcomes` has no
    project column: its rows belong to the project of their interaction, so
    they go first, while that link still exists."""
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    out = []
    if "outcomes" in names and "interactions" in names:
        out.append(("outcomes", "uid IN (SELECT uid FROM interactions WHERE project = ?)"))
    for table in names:
        if any(c[1] == "project" for c in conn.execute(f"PRAGMA table_info({table})")):
            out.append((table, "project = ?"))
    return out


def _project_rows(store: str | Path, project: str, delete: bool) -> dict[str, int]:
    counts: dict[str, int] = {}
    for db in _store_dbs(Path(store)):
        conn = sqlite3.connect(db, timeout=10)
        try:
            conn.execute("PRAGMA secure_delete = ON")  # freed pages are zeroed, not left readable
            with conn:  # one transaction per database
                for table, where in _project_clauses(conn):
                    if delete:
                        n = conn.execute(f"DELETE FROM {table} WHERE {where}", (project,)).rowcount
                    else:
                        n = conn.execute(f"SELECT count(*) FROM {table} WHERE {where}", (project,)).fetchone()[0]
                    counts[table] = n
        finally:
            conn.close()
    return counts


def project_counts(store: str | Path, project: str) -> dict[str, int]:
    """What `delete_project` would delete, per table, deleting nothing."""
    return _project_rows(store, project, delete=False)


def delete_project(store: str | Path, project: str) -> dict[str, int]:
    """Delete every row of `project` from both databases of the store (the
    outcome events of its interactions included) and return the counts per
    table. The one deletion path, used by the admin command and POST /forget."""
    return _project_rows(store, project, delete=True)


class _Handler(http.server.BaseHTTPRequestHandler):
    store_path: Path = DEFAULT_STORE
    max_body: int = 32 * 1024 * 1024
    tokens_path: Path | None = None   # default: tokens.json beside the store
    # A stalled client must not hold a handler thread forever. StreamRequestHandler
    # applies this to the socket, so a slow upload raises TimeoutError.
    timeout: float | None = DEFAULT_TIMEOUT

    def send_error(self, code, message=None, explain=None):
        """Every error, including the ones http.server raises itself, is JSON."""
        body = json.dumps({"error": message or self.responses.get(code, ("error",))[0]}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if code == 401 and self.command == "GET":
            # Makes a browser prompt for the viewer token (as the password).
            self.send_header("WWW-Authenticate", 'Basic realm="bifrost"')
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            self.wfile.write(body)

    def _authenticate(self, allow_basic: bool = False) -> tuple[bool, str | None, str]:
        """Return (ok, name, role): the machine or viewer the token belongs to.

        `Authorization: Bearer <token>` always; with `allow_basic` also HTTP
        Basic, whose password is the token (any username), so a browser can
        be prompted for it. Bytes are compared, never str: compare_digest
        raises on non-ASCII str, and a header is attacker-controlled.
        """
        raw = self.headers.get("Authorization", "")
        auth = raw.encode("utf-8", "replace")
        # Raises on a missing or corrupt file: fail closed.
        mapping = load_tokens(self.tokens_path or default_tokens_path(self.store_path))
        presented = None
        if auth.startswith(b"Bearer "):
            presented = auth[len(b"Bearer "):]
        elif allow_basic and raw[:6].lower() == "basic ":
            try:
                decoded = base64.b64decode(raw[6:].strip(), validate=True)
                presented = decoded.partition(b":")[2]
            except ValueError:
                presented = None
        if presented is None:
            return False, None, ""
        digest = hashlib.sha256(presented).hexdigest().encode()
        found = None
        for stored, entry in mapping.items():  # no early exit: constant work per request
            if hmac.compare_digest(digest, stored.encode("utf-8", "replace")):
                found = entry
        return (found is not None), (found[0] if found else None), (found[1] if found else "")

    def _read_json(self) -> dict | None:
        """The request body as a JSON object, or None after answering the
        problem (missing/invalid Content-Length, too large, slow, not JSON)."""
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self.send_error(411, "Content-Length required")
            return None
        try:
            length = int(raw_length)
        except ValueError:
            self.send_error(400, "Content-Length is not an integer")
            return None
        if length < 0:
            self.send_error(400, "Content-Length is negative")
            return None
        if length > self.max_body:
            self.send_error(413, f"body larger than the {self.max_body}-byte limit")
            return None
        try:
            body = self.rfile.read(length)
        except (TimeoutError, OSError):
            self.send_error(408, "timed out reading the request body")
            return None
        if len(body) < length:
            self.send_error(400, "body shorter than Content-Length")
            return None
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            self.send_error(400, "body is not valid UTF-8 JSON")
            return None
        if not isinstance(payload, dict):
            self.send_error(400, "body must be a JSON object")
            return None
        return payload

    def _reply_json(self, obj) -> None:
        response = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def do_POST(self):
        route = {"/ingest": self._ingest, "/forget": self._forget}.get(self.path)
        if route is None:
            self.send_error(404, "no such path")
            return
        try:
            ok, machine, role = self._authenticate()
        except (OSError, ValueError) as e:
            self.log_message("tokens file unreadable: %s", e)
            self.send_error(500, "tokens file unreadable; refusing all requests")
            return
        if not ok:
            self.send_error(401, "missing or invalid token")
            return
        if role != "machine":
            self.send_error(403, "this token cannot write (viewer tokens are read-only)")
            return
        payload = self._read_json()
        if payload is not None:
            route(machine, payload)

    def _ingest(self, machine: str, payload: dict) -> None:
        # Identity comes from the token. A body that names another machine is
        # a client bug or an impersonation attempt; either way, refuse.
        body_machine = payload.get("machine")
        if body_machine is not None and body_machine != machine:
            self.send_error(400, "body machine does not match the token's machine")
            return
        problem = _validate_payload(payload, machine)
        if problem:
            self.send_error(400, problem)
            return
        summary = {}
        try:
            refusal = _missing_consent(Path(self.store_path), payload)
            if refusal:
                self.send_error(409, refusal)
                return
            # Each database is opened only if the request has rows for it, so a
            # usage-only push never touches vor.db.
            conns: dict[str, sqlite3.Connection] = {}
            try:
                for table in KNOWN_TABLES:
                    rows = payload.get(table)
                    if rows is None:
                        continue
                    which = TABLE_DB[table]
                    if which not in conns:
                        conns[which] = open_db(Path(self.store_path) / (OPS_DB if which == "ops" else VOR_DB), which)
                    summary[table] = ingest_rows(conns[which], table, rows, machine)
                if summary:
                    if "ops" not in conns:
                        conns["ops"] = open_ops(self.store_path)
                    now = datetime.now(timezone.utc).isoformat()
                    conns["ops"].executemany(
                        "INSERT INTO ingest_log (ts, machine, table_name, rows) VALUES (?, ?, ?, ?)",
                        [(now, machine, t, len(payload[t])) for t in summary if payload[t]])
                    conns["ops"].executemany(
                        "INSERT OR IGNORE INTO project_machines (project, machine) VALUES (?, ?)",
                        {(row["project"], machine) for t in summary for row in payload[t]
                         if isinstance(row.get("project"), str) and row["project"]})
                    conns["ops"].commit()
            finally:
                for c in conns.values():
                    c.close()
        except sqlite3.Error as e:
            self.log_message("store error: %s", e)
            self.send_error(500, "store error")
            return
        self._reply_json(summary)
        self.log_message("%s %s", machine, summary)

    def _forget(self, machine: str, payload: dict) -> None:
        """Delete a project this machine has itself sent rows for."""
        project = payload.get("project")
        if not isinstance(project, str) or not project:
            self.send_error(400, "project is required and must be a non-empty string")
            return
        try:
            ops = open_ops(self.store_path)
            try:
                linked = ops.execute("SELECT 1 FROM project_machines WHERE project = ? AND machine = ?",
                                     (project, machine)).fetchone()
                if not linked:
                    self.log_message("%s forget %r refused: never sent it", machine, project)
                    self.send_error(403, "this machine has not sent rows of that project")
                    return
                counts = delete_project(self.store_path, project)
                ops.execute("INSERT INTO ingest_log (ts, machine, table_name, rows) VALUES (?, ?, 'forget', ?)",
                            (datetime.now(timezone.utc).isoformat(), machine, sum(counts.values())))
                ops.commit()
            finally:
                ops.close()
        except sqlite3.Error as e:
            self.log_message("store error: %s", e)
            self.send_error(500, "store error")
            return
        self._reply_json(counts)
        self.log_message("%s forget %r %s", machine, project, counts)

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if ctype.startswith("text/html"):
            # The page is self-contained; forbid everything else outright.
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        """Usage summary for viewers; never any row of any table.

        /healthz is open and carries no data. / and /summary need a viewer
        token (Basic password or Bearer). Machine tokens cannot read them,
        so a leaked machine token still cannot see even the usage numbers.
        """
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self._send(200, b'{"ok":true}', "application/json")
            return
        if path not in ("/", "/summary"):
            if path in ("/ingest", "/forget"):
                self.send_error(405, "POST only")
            else:
                self.send_error(404, "no such path")
            return
        try:
            ok, _name, role = self._authenticate(allow_basic=True)
        except (OSError, ValueError) as e:
            self.log_message("tokens file unreadable: %s", e)
            self.send_error(500, "tokens file unreadable; refusing all requests")
            return
        if not ok:
            self.send_error(401, "missing or invalid token")
            return
        if role != "viewer":
            self.send_error(403, "this token cannot read the summary (viewer tokens only)")
            return
        from . import summary as _summary
        try:
            data = _summary.build_summary(Path(self.store_path) / OPS_DB, Path(self.store_path) / VOR_DB)
        except sqlite3.Error as e:
            self.log_message("store error: %s", e)
            self.send_error(500, "store error")
            return
        if path == "/summary":
            self._send(200, json.dumps(data).encode(), "application/json")
        else:
            self._send(200, _summary.render_html(data).encode("utf-8"), "text/html; charset=utf-8")

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except TimeoutError:
            self.close_connection = True

    def log_message(self, format, *args):
        # Ordinary requests do not spam stderr, but keep a one-line log of the machine and counts.
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), format % args))


def _serve(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="mcp-bifrost-collector",
        description="Central register that receives patches, health, sessions and training rows from a fleet.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""administration (`mcp-bifrost-collector COMMAND -h` for each):
  add-machine NAME      token a machine sends with (printed once)
  add-viewer NAME       token for reading the summary page
  list-machines, list-viewers, revoke-machine NAME, revoke-viewer NAME
  delete-project NAME   remove a project's rows (asks first)
  backup DIR            consistent copy of the store

The usual install is deploy/collector/install.sh (Docker, Tailscale); inside
the container prefix these with `docker exec bifrost-collector` and add
`--store /data`. See deploy/collector/README.md.""")
    ap.add_argument("--store", default=str(DEFAULT_STORE),
                    help="Store DIRECTORY (holds ops.db, vor.db and tokens.json).")
    ap.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1).")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port to bind (default {DEFAULT_PORT}).")
    ap.add_argument("--max-body", type=float, default=DEFAULT_MAX_BODY_MIB,
                    help=f"Maximum request body size in MiB (default {DEFAULT_MAX_BODY_MIB}).")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                    help=f"Socket timeout in seconds per connection (default {DEFAULT_TIMEOUT:g}).")
    ap.add_argument("--tokens", default=None,
                    help="Tokens file (default: tokens.json beside the store).")
    args = ap.parse_args(argv)

    store_path = Path(args.store).expanduser().resolve()
    if store_path.is_file():
        return _fail(f"{store_path} is a file; --store is a directory holding ops.db and vor.db")
    tokens_path = Path(args.tokens).expanduser().resolve() if args.tokens else default_tokens_path(store_path)
    machines = 0
    if tokens_path.exists():
        try:
            machines = len(load_tokens(tokens_path))
        except (OSError, ValueError) as e:
            print(f"mcp-bifrost-collector: cannot read {tokens_path}: {e}", file=sys.stderr)
            return 2
    if machines == 0:
        print(
            "mcp-bifrost-collector: refusing to start without a registered token.\n"
            "This endpoint ingests source code and instructions; every request needs a token, "
            "and the machine it belongs to is taken from it.\n"
            f"Register one first: mcp-bifrost-collector add-machine NAME --store {store_path}",
            file=sys.stderr,
        )
        return 2

    host = args.host
    _Handler.store_path = store_path
    _Handler.tokens_path = tokens_path
    _Handler.max_body = int(args.max_body * 1024 * 1024)
    _Handler.timeout = args.timeout

    server = http.server.ThreadingHTTPServer((host, args.port), _Handler)
    print(f"mcp-bifrost-collector: listening on {host}:{args.port}, store {store_path}, "
          f"auth: per-machine tokens ({machines} registered, file re-read on every request)",
          file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _fail(msg: str) -> int:
    print(f"mcp-bifrost-collector: {msg}", file=sys.stderr)
    return 2


def _tokens_for(args) -> Path:
    store = Path(args.store).expanduser().resolve()
    return Path(args.tokens).expanduser().resolve() if getattr(args, "tokens", None) else default_tokens_path(store)


def _add_token(args, role: str) -> int:
    name = args.name
    if not _MACHINE_NAME.fullmatch(name):
        return _fail(f"{role} name must be 1-64 characters of letters, digits, '.', '_' or '-'")
    tokens_path = _tokens_for(args)
    try:
        mapping = load_tokens(tokens_path) if tokens_path.exists() else {}
    except (OSError, ValueError) as e:
        return _fail(f"cannot read {tokens_path}: {e}")
    if name in {n for n, _r in mapping.values()}:
        return _fail(f"{name!r} already has a token; revoke-machine {name} first to replace it")
    token = secrets.token_urlsafe(32)
    mapping[hashlib.sha256(token.encode()).hexdigest()] = (name, role)
    _private_dir(tokens_path.parent)
    _write_private(tokens_path, _dump_tokens(mapping))
    print(token)
    print(f"mcp-bifrost-collector: {role} token for {name!r} printed once above; only its hash is stored "
          f"in {tokens_path}", file=sys.stderr)
    return 0


def _cmd_add_machine(args) -> int:
    return _add_token(args, "machine")


def _cmd_add_viewer(args) -> int:
    return _add_token(args, "viewer")


def _cmd_revoke_machine(args) -> int:
    """Removes the named token whatever its role (also serves revoke-viewer)."""
    tokens_path = _tokens_for(args)
    try:
        mapping = load_tokens(tokens_path) if tokens_path.exists() else {}
    except (OSError, ValueError) as e:
        return _fail(f"cannot read {tokens_path}: {e}")
    keep = {h: nr for h, nr in mapping.items() if nr[0] != args.name}
    if len(keep) == len(mapping):
        return _fail(f"no machine or viewer named {args.name!r}")
    _write_private(tokens_path, _dump_tokens(keep))
    print(f"revoked {args.name}")
    return 0


def _list_role(args, role: str) -> int:
    tokens_path = _tokens_for(args)
    try:
        mapping = load_tokens(tokens_path) if tokens_path.exists() else {}
    except (OSError, ValueError) as e:
        return _fail(f"cannot read {tokens_path}: {e}")
    for name in sorted(n for n, r in mapping.values() if r == role):
        print(name)
    return 0


def _cmd_list_machines(args) -> int:
    return _list_role(args, "machine")


def _cmd_list_viewers(args) -> int:
    return _list_role(args, "viewer")


def _cmd_delete_project(args) -> int:
    """Any project, locally: the admin's way, with no machine link needed. The
    deletion itself is `delete_project`, the same as POST /forget. Says what
    will go first and asks (on a terminal) or requires --yes (otherwise)."""
    store = Path(args.store).expanduser().resolve()
    if not (store.is_dir() and _store_dbs(store)):
        return _fail(f"no store at {store}")
    print(f"Project {args.project!r} in {store} holds:")
    for table, n in project_counts(store, args.project).items():
        print(f"  {table}: {n} rows")
    if not args.yes:
        if not sys.stdin.isatty():
            return _fail("refusing to delete without confirmation: stdin is not a terminal; pass --yes")
        if input("Delete all of it? This cannot be undone. [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing deleted.")
            return 1
    for table, n in delete_project(store, args.project).items():
        print(f"{table}: {n} rows deleted")
    return 0


def _cmd_backup(args) -> int:
    """Copy ops.db, vor.db (sqlite3 backup API, consistent while the server
    runs) and tokens.json (hashes only) into a new directory OUT."""
    store = Path(args.store).expanduser().resolve()
    out = Path(args.out).expanduser().resolve()
    dbs = _store_dbs(store) if store.is_dir() else []
    if not dbs:
        return _fail(f"no store at {store}")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        return _fail(f"{out} already exists and is not empty; refusing to overwrite a backup")
    _private_dir(out)
    for db in dbs:
        target = out / db.name
        os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        src = sqlite3.connect(db)
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.chmod(target, 0o600)
    tokens = default_tokens_path(store)
    if tokens.exists():
        _write_private(out / tokens.name, tokens.read_text())
    print(f"backup written to {out}")
    return 0


_COMMANDS = {
    "add-machine": _cmd_add_machine,
    "add-viewer": _cmd_add_viewer,
    "revoke-machine": _cmd_revoke_machine,
    "revoke-viewer": _cmd_revoke_machine,
    "list-machines": _cmd_list_machines,
    "list-viewers": _cmd_list_viewers,
    "delete-project": _cmd_delete_project,
    "backup": _cmd_backup,
}


def _admin_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="mcp-bifrost-collector",
        description="Local administration of the collector store. These are not HTTP routes. "
                    "Run with no command (or `serve`) to start the server.")
    sub = ap.add_subparsers(dest="command", required=True)
    for cmd, arg, help_ in (
            ("add-machine", "name", "Create a token for a machine (may ingest); prints it once, stores only its hash."),
            ("add-viewer", "name", "Create a viewer token (may read the summary, cannot ingest); prints it once."),
            ("revoke-machine", "name", "Remove a machine's or viewer's token."),
            ("revoke-viewer", "name", "Same as revoke-machine."),
            ("list-machines", None, "List registered machine names."),
            ("list-viewers", None, "List registered viewer names."),
            ("delete-project", "project", "Delete a project's rows from both databases (shows the counts, asks first)."),
            ("backup", "out", "Write a consistent copy of the store into the new directory OUT.")):
        p = sub.add_parser(cmd, help=help_)
        if arg:
            p.add_argument(arg)
        p.add_argument("--store", default=str(DEFAULT_STORE), help="Store directory.")
        if cmd.endswith(("machine", "viewer")) or cmd in ("list-machines", "list-viewers"):
            p.add_argument("--tokens", default=None,
                           help="Tokens file (default: tokens.json beside the store).")
        if cmd == "delete-project":
            p.add_argument("--yes", action="store_true",
                           help="Do not ask (required when stdin is not a terminal).")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "serve":
        argv = argv[1:]
    elif argv and argv[0] in _COMMANDS:
        args = _admin_parser().parse_args(argv)
        return _COMMANDS[args.command](args)
    return _serve(argv)


if __name__ == "__main__":
    sys.exit(main())
