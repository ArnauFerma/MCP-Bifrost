"""Operational log writer for MCP-Bifrost patches."""

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from contextlib import contextmanager

from . import __version__, identity


class PatchLog:
    """SQLite-backed logger for patch operations."""

    def __init__(
        self,
        db_path: Path,
        session: str | None = None,
        machine: str | None = None,
        project: str | None = None,
        version: str | None = None,
    ):
        """Initialize log with database path and session ID.

        Creates parent directories and schema if necessary.
        Sets WAL journal mode and NORMAL synchronous mode for performance.

        Args:
            db_path: Path to SQLite database file.
            session: Session identifier. Generated as uuid4 hex if None.
        """
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row

        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS patches (
              id           TEXT PRIMARY KEY,
              ts           TEXT NOT NULL,
              session      TEXT,
              grup         TEXT,
              op           TEXT NOT NULL,
              fitxer       TEXT NOT NULL,
              simbol       TEXT,
              start_byte   INTEGER,
              end_byte     INTEGER,
              estat        TEXT NOT NULL,
              porta        TEXT,
              blob_abans   TEXT,
              head_sha     TEXT,
              instruccio   TEXT,
              rationale    TEXT,
              -- Efficacy measurements. Bytes only: the saving is derived
              -- at read time, and is a counterfactual — "what a worker
              -- would have saved" — not a record of what was saved. They
              -- differ whenever the orchestrator composed the block
              -- itself. See docs/architecture.md, §11.
              src_b        INTEGER,
              out_b        INTEGER,
              in_b         INTEGER,
              resp_b       INTEGER,
              tin          INTEGER,
              tout         INTEGER,
              cache_hit    INTEGER,
              override     TEXT,
              ms           INTEGER,
              -- Fingerprint of the exact system prompt the worker call used
              -- (worker.prompt_version()). What makes "did tightening rule 7
              -- reduce indentation failures?" answerable from the log rather
              -- than from memory: calibratge/registre.py groups rejections
              -- by (porta, prompt_ver).
              prompt_ver   TEXT,
              -- which configured entity actually served this call (see
              -- mcp_bifrost/entities.py); null for rows written before more
              -- than one entity could exist, and for a worker object carrying
              -- no entity name.
              --
              -- Note that it is load-bearing for every other efficacy number
              -- in this table — with a single worker the column is redundant,
              -- but as soon as a role can fall back, a rejection rate grouped
              -- only by (porta, prompt_ver) silently mixes two different
              -- models and stops meaning anything. Added before the pool that
              -- makes fallback possible, so no run ever produces rows that
              -- cannot be attributed.
              entity       TEXT,
            machine      TEXT,
            project      TEXT
            -- which installation and which project produced the row. Null for
            -- every row written before these existed. They are added before any
            -- central collection exists rather than after, for the same reason
            -- the entity column was added before the pool that needed it -- a
            -- row written without an origin can never be re-attributed
            -- afterwards, so the columns have to precede the feature, not
            -- follow it. Note that machine is a generated stable id rather than
            -- a hostname (see mcp_bifrost/identity.py), because a hostname is
            -- neither unique across people nor stable across a rename.
            )
        """)
        # CREATE TABLE IF NOT EXISTS leaves an existing database exactly as
        # it was, so a .bifrost/history.db from before these columns existed
        # never gets them — and registre.py, which opens the file directly
        # rather than through this class, would then fail on SELECT of a
        # missing column.
        #
        # The PRAGMA is a fast path, not a guard: SQLite has no ALTER TABLE
        # ADD COLUMN IF NOT EXISTS, so between reading it and acting on it a
        # second server process opening the same pre-migration file can do
        # the ALTER first. Losing that race is the correct outcome -- the
        # column exists, which is all this block wanted -- so only the
        # duplicate-column error is swallowed. Anything else (a locked file,
        # a corrupt schema) still has to come out of the constructor.
        for table, columns in (
                ("patches", (("prompt_ver", "TEXT"), ("entity", "TEXT"),
                             ("machine", "TEXT"), ("project", "TEXT"),
                             # sha256 of the file as this patch left it; what
                             # lets a revert notice later work it would discard.
                             ("sha_despres", "TEXT"),
                             ("reverted_at", "TEXT"),
                             ("reverted_by", "TEXT"),
                             # uid of the Vör interaction whose answer this
                             # patch wrote, so a revert can append an outcome
                             # event to that record. Null when Vör was off.
                             ("vor_uid", "TEXT"),
                             # ISO UTC of the last change to the row; what
                             # lets mcp-bifrost-sync re-ship a patch that
                             # was reverted after it had been sent.
                             ("updated_at", "TEXT"))),
                ("health", (("machine", "TEXT"), ("project", "TEXT")))):
            existing = {row[1] for row in
                       self.conn.execute(f"PRAGMA table_info({table})")}
            if not existing:
                # Table may not exist yet; CREATE TABLE IF NOT EXISTS below will handle it.
                continue
            for column, sql_type in columns:
                if column not in existing:
                    try:
                        self.conn.execute(
                            f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
                    except sqlite3.OperationalError as e:
                        if "duplicate column name" not in str(e).lower():
                            raise
        # patches records patches, so an endpoint that was never reachable leaves no row
        # there at all — the pool simply falls over to the next entity and the attempt
        # vanishes. This table is where a reachability probe's outcome goes, so "how
        # often was the local box down?" is answerable from the log rather than from
        # whoever happened to be watching stderr. Note the three states: `up`, `down`
        # for no usable response at all (connection refused, timeout), and `error` for
        # an endpoint that answered with an HTTP error, which is a different problem
        # with a different fix.
        self.conn.execute("""CREATE TABLE IF NOT EXISTS health (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            ts      TEXT NOT NULL,         -- ISO-8601 UTC
            session TEXT,
            entity  TEXT NOT NULL,         -- which configured entity was probed
            state   TEXT NOT NULL,         -- up | down | error
            detail  TEXT,                  -- HTTP status or exception summary; null when up
            ms      INTEGER,               -- how long the probe took
            machine TEXT,                  -- same origin identity as patches.machine
            project TEXT                   -- same origin identity as patches.project
        )""")
        # patches.session has always been an opaque uuid with nothing to join against.
        # This table gives it a row, so a pooled store can answer which machine, which
        # project and which version produced a batch without repeating that on every
        # patch row.
        #
        # Why there is no ended column, which is the obvious thing to expect: an MCP
        # server frequently does not get a clean shutdown, so a column only written on
        # a tidy exit would be null exactly when something went wrong — the case you
        # most want to see. The end of a session is derived at read time from the
        # newest patch row carrying that session id, following the rule the
        # architecture document already states for the saving figure: store
        # measurements, not conclusions.
        #
        # version is recorded per session rather than assumed, because a fleet will
        # not upgrade all at once and "which machines are still on old code" is a
        # question the central register should answer.
        self.conn.execute("""CREATE TABLE IF NOT EXISTS sessions (
            id      TEXT PRIMARY KEY,  -- session uuid
            ts      TEXT NOT NULL,     -- creation timestamp
            machine TEXT,              -- host that ran the batch
            label   TEXT,              -- human readable tag
            project TEXT,              -- project name
            version TEXT               -- code version
        )""")
        # What Heimdall did with a send: how many findings, which pattern NAMES
        # (never matched text), and the action taken. Usage statistics, so they
        # belong here with the other numbers and not in Vör, which holds code.
        self.conn.execute("""CREATE TABLE IF NOT EXISTS heimdall (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            ts             TEXT NOT NULL,
            session        TEXT,
            machine        TEXT,
            project        TEXT,
            lang           TEXT,
            op             TEXT,
            findings_count INTEGER NOT NULL,
            pattern_names  TEXT NOT NULL,   -- JSON list of pattern names
            action         TEXT NOT NULL    -- blocked | redacted | overridden | clean
        )""")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_fitxer  ON patches(fitxer)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_ts      ON patches(ts)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_session ON patches(session)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_estat   ON patches(estat)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_health_entity ON health(entity)")
        # Rows from before updated_at existed take the last time they are known
        # to have changed.
        self.conn.execute("UPDATE patches SET updated_at = COALESCE(reverted_at, ts) "
                          "WHERE updated_at IS NULL")
        # How far mcp-bifrost-sync has shipped each table (see sync.py).
        self.conn.execute("CREATE TABLE IF NOT EXISTS sync_state ("
                          "table_name TEXT PRIMARY KEY, high_water TEXT)")
        self.conn.commit()

        self.session = session if session is not None else uuid.uuid4().hex
        self.machine = machine if machine is not None else identity.machine_id()
        self.project = project if project is not None else identity.project_id()
        # Identity is resolved once here rather than per record call, because it is
        # fixed for the life of a log object and resolving it per call would run
        # git remote get-url on every patch.
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO sessions "
                "(id, ts, machine, label, project, version) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (self.session, datetime.now(timezone.utc).isoformat(), self.machine,
                 identity.machine_label(), self.project,
                 version if version is not None else __version__),
            )
            self.conn.commit()
        except sqlite3.Error:
            # Recording who we are is descriptive, so a database that cannot take
            # the session row must still be usable for the patches that are the
            # actual job. The schema work above is deliberately not wrapped, because
            # a database whose schema cannot be created is not usable at all and
            # must fail loudly. INSERT OR IGNORE is used because re-opening a log
            # with an already-known session id happens in the tests and whenever a
            # second process opens the same file, and must be a no-op rather than an
            # error.
            pass

    def record(self, **fields) -> str:
        """Insert a patch record.

        Generates id (uuid4 hex) and ts (ISO-8601 UTC) if not supplied.
        Fills session from instance.

        Args:
            **fields: Column values. Unknown columns raise ValueError.

        Returns:
            Inserted row id.

        Raises:
            ValueError: If unknown column names are supplied.
        """
        valid_columns = {
            'id', 'ts', 'session', 'grup', 'op', 'fitxer', 'simbol',
            'start_byte', 'end_byte', 'estat', 'porta', 'blob_abans',
            'head_sha', 'instruccio', 'rationale', 'src_b', 'out_b',
            'in_b', 'resp_b', 'tin', 'tout', 'cache_hit', 'override', 'ms',
            'prompt_ver',
                        'entity',
                        'machine', 'project',
            'sha_despres', 'reverted_at', 'reverted_by', 'vor_uid',
            'updated_at',
        }
        unknown = set(fields.keys()) - valid_columns
        if unknown:
            raise ValueError(f"Unknown column(s): {', '.join(sorted(unknown))}")

        # Set defaults
        patch_id = fields.get('id') or uuid.uuid4().hex
        ts = fields.get('ts') or datetime.now(timezone.utc).isoformat()
        fields['id'] = patch_id
        fields['ts'] = ts
        fields.setdefault('updated_at', datetime.now(timezone.utc).isoformat())
        if 'session' not in fields:
            fields['session'] = self.session
        # Default machine and project from instance; every existing call site
        # passes neither, so requiring them would mean touching a dozen call
        # sites to say something constant for the whole log object.
        if 'machine' not in fields:
            fields['machine'] = self.machine
        if 'project' not in fields:
            fields['project'] = self.project

        # Build parameterized insert
        cols = list(fields.keys())
        placeholders = ', '.join(['?' for _ in cols])
        col_names = ', '.join(cols)

        query = f"INSERT INTO patches ({col_names}) VALUES ({placeholders})"
        values = [fields[col] for col in cols]

        self.conn.execute(query, values)
        self.conn.commit()

        return patch_id

    def record_health(self, *, entity: str, state: str, detail: str | None = None, ms: int | None = None) -> None:
        """Record a health probe result.

        Inserts a row into the health table with an ISO-8601 UTC timestamp
        and the current session. The state must be one of "up", "down", or
        "error": "up" means the endpoint answered, "down" means nothing
        usable came back (connection refused, timeout), and "error" means
        it answered with an HTTP error status. This is deliberately a
        separate table from patches: a probe is not a patch, and mixing
        them would corrupt every per-patch aggregate in status.py.
        A health row carries the same origin identity as a patch row, so a
        pooled store can tell one machine's outage from another's.

        Args:
            entity: The probed entity identifier.
            state: One of "up", "down", or "error".
            detail: Optional human-readable detail.
            ms: Optional response time in milliseconds.

        Raises:
            ValueError: If state is not one of "up", "down", or "error".
        """
        if state not in ("up", "down", "error"):
            raise ValueError(f"Invalid state: {state!r}. Must be 'up', 'down', or 'error'.")

        ts = datetime.now(timezone.utc).isoformat()
        try:
            self.conn.execute(
                "INSERT INTO health (ts, session, machine, project, entity, state, detail, ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ts, self.session, self.machine, self.project, entity, state, detail, ms),
            )
            self.conn.commit()
        except sqlite3.Error:
            # A probe is diagnostic; a log that briefly cannot be written
            # is not a reason to fail the patch the caller actually asked for.
            pass


    def record_heimdall(self, *, lang: str | None, op: str, findings_count: int,
                        pattern_names: list[str], action: str) -> None:
        """Record what Heimdall did with one send (names and a count only).

        Called from the engine's worker threads as well as its main one, and a
        sqlite3 connection belongs to the thread that made it, so this writes
        through a short connection of its own. Never raises: a counter that
        cannot be written is no reason to fail the patch.
        """
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=5)
            try:
                conn.execute(
                    "INSERT INTO heimdall (ts, session, machine, project, lang,"
                    " op, findings_count, pattern_names, action)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (datetime.now(timezone.utc).isoformat(), self.session,
                     self.machine, self.project, lang, op, findings_count,
                     json.dumps(sorted(pattern_names)), action))
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    def set_vor_uid(self, patch_id: str, uid: str | None) -> None:
        """Tie a patch row to the Vör interaction that produced it."""
        if not uid:
            return
        try:
            self.conn.execute(
                "UPDATE patches SET vor_uid = ?, updated_at = ? WHERE id = ?",
                (uid, datetime.now(timezone.utc).isoformat(), patch_id))
            self.conn.commit()
        except sqlite3.Error:
            pass

    def get(self, patch_id: str) -> dict | None:
        """Retrieve a patch by id.

        An exact id always wins. Failing that, a prefix of at least 8
        characters (what the server prints) matches when it is unique.

        Args:
            patch_id: The patch id, or a unique prefix of it.

        Returns:
            Dict of patch fields, or None if not found.

        Raises:
            ValueError: If the prefix matches more than one patch.
        """
        row = self.conn.execute(
            "SELECT * FROM patches WHERE id = ?",
            (patch_id,)
        ).fetchone()
        if row is None and len(patch_id) >= 8:
            rows = self.conn.execute(
                "SELECT * FROM patches WHERE substr(id, 1, ?) = ? LIMIT 2",
                (len(patch_id), patch_id)).fetchall()
            if len(rows) > 1:
                raise ValueError(
                    f"patch id prefix {patch_id!r} is ambiguous; "
                    f"give more characters")
            row = rows[0] if rows else None
        return dict(row) if row else None

    def mark_reverted(self, patch_id: str, by: str) -> None:
        """Record that a patch was undone: estat becomes 'reverted'."""
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE patches SET estat = 'reverted', reverted_at = ?, "
            "reverted_by = ?, updated_at = ? WHERE id = ?",
            (now, by, now, patch_id))
        self.conn.commit()

    def by_file(self, path: str) -> list[dict]:
        """Retrieve all patches for a file, ordered by timestamp.

        Args:
            path: File path.

        Returns:
            List of patch dicts.
        """
        rows = self.conn.execute(
            "SELECT * FROM patches WHERE fitxer = ? ORDER BY ts",
            (path,)
        ).fetchall()
        return [dict(row) for row in rows]

    def all_patches(self, session: str | None = None) -> list[dict]:
        """Every recorded row, any status, ordered by timestamp ascending.

        Unlike session_patches (which filters to estat='ok' because only a
        successful patch is revertible), this is for reporting: a status
        report that silently dropped every rejection would be reporting the
        wrong number of jobs.

        Args:
            session: Restrict to one session. None reads the whole log —
                every session that ever wrote to this database file.

        Returns:
            List of patch dicts ordered by ts ASC.
        """
        if session is None:
            rows = self.conn.execute(
                "SELECT * FROM patches ORDER BY ts").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM patches WHERE session = ? ORDER BY ts",
                (session,)).fetchall()
        return [dict(row) for row in rows]

    def health_rows(self, entity: str | None = None) -> list[dict]:
        """Every recorded health row, ordered by timestamp ascending.

        This is the read side of record_health, used by status.py to
        report how often each endpoint was reachable. An empty list is
        the normal state for a log written before health probing existed
        or by a single-entity setup that never probes.

        Args:
            entity: Restrict to one entity. None reads the whole log —
                every entity that ever wrote to this database file.

        Returns:
            List of health dicts ordered by ts ASC.
        """
        if entity is None:
            rows = self.conn.execute(
                "SELECT * FROM health ORDER BY ts").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM health WHERE entity = ? ORDER BY ts",
                (entity,)).fetchall()
        return [dict(row) for row in rows]

    def session_patches(self, session: str | None = None, estat: str = "ok") -> list[dict]:
        """Retrieve patches for a session, ordered by timestamp descending.

        Descending order is used for rollback (most recent first).

        Args:
            session: Session id. Defaults to instance session.
            estat: Filter by status. Defaults to "ok".

        Returns:
            List of patch dicts ordered by ts DESC.
        """
        s = session if session is not None else self.session
        rows = self.conn.execute(
            "SELECT * FROM patches WHERE session = ? AND estat = ? ORDER BY ts DESC",
            (s, estat)
        ).fetchall()
        return [dict(row) for row in rows]

    def close(self):
        """Close the database connection."""
        self.conn.close()

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.close()
