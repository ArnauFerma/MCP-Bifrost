"""
mcp-bifrost-sync — ship this project's records to the central collector.

    mcp-bifrost-sync [--project PATH] [--once] [--dry-run]

Local first: every write lands in the project's own databases and nothing here
sits on the write path. This module reads them and POSTs what the collector
has not seen, when `[vor] store = "central"` in the global configuration.

What is shipped
    usage    patches, health, sessions, heimdall  from `.bifrost/history.db`,
             whenever the store is central (numbers, paths and outcomes; the
             collector keeps them apart from code).
    training interactions, outcomes               from `.bifrost/vor.db`, only
             while Vör's consent for the project is valid and matches the
             configuration. Revoke consent and these stop at once.

How it knows what is new (`sync_state(table_name, high_water)` in each source)
    append-only tables (health, sessions, heimdall, interactions, outcomes) by
    rowid; the mutable table (patches) by `updated_at`, tie-broken by rowid,
    so a patch reverted after it was sent is sent again. An interaction is
    sent once: what changes afterwards (gate label, applied patch) travels as
    an `outcomes` event. The mark moves only after the collector answered
    2xx, so a failure re-sends, never skips; the collector ignores a repeated
    row. No redirect is ever followed (the bearer token would go with it).

Wire format: `POST {url}/ingest`, `Authorization: Bearer <token>`, body
`{"<table>": [row, ...]}`, each row the local table's columns including the
local `id`; at most 500 rows per table per request and a body under 8 MiB. A
network failure is retried with backoff and then left for the next cycle; it
never raises into a tool call.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import config as _config
from . import vor

USAGE_TABLES = ("patches", "health", "sessions", "heimdall")
TRAINING_TABLES = ("interactions", "outcomes")
MUTABLE = {"patches"}
# What a usage row may carry to the central store: an explicit allow-list, so a
# column added later (one holding code or free text) is NOT shipped until
# someone adds it here on purpose. Deliberately absent: patches.blob_abans,
# instruccio and rationale (code and free text), and `machine` everywhere (the
# collector stamps it from the token).
USAGE_COLUMNS = {
    "patches": ("id", "ts", "session", "grup", "op", "fitxer", "simbol",
                "start_byte", "end_byte", "estat", "porta", "head_sha",
                "src_b", "out_b", "in_b", "resp_b", "tin", "tout",
                "cache_hit", "override", "ms", "prompt_ver", "entity",
                "project", "sha_despres", "reverted_at", "reverted_by",
                "vor_uid", "updated_at"),
    "health": ("id", "ts", "session", "entity", "state", "detail", "ms",
               "project"),
    "sessions": ("id", "ts", "label", "project", "version"),
    "heimdall": ("id", "ts", "session", "project", "lang", "op",
                 "findings_count", "pattern_names", "action"),
}
BATCH_ROWS = 500
MAX_BODY = 8 * 1024 * 1024
HTTP_TIMEOUT = 10.0
RETRY_DELAYS = (1.0, 3.0)
_LAST_OK = "_last_success"
_CONSENT_SENT = "_consent_sent"


# ------------------------------------------------------------------ state

class _DbState:
    """High-water marks kept in the source database itself."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        conn.execute("CREATE TABLE IF NOT EXISTS sync_state ("
                     "table_name TEXT PRIMARY KEY, high_water TEXT)")
        conn.commit()

    def get(self, name: str) -> str | None:
        row = self.conn.execute("SELECT high_water FROM sync_state "
                                "WHERE table_name = ?", (name,)).fetchone()
        return row[0] if row else None

    def set(self, name: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO sync_state (table_name, high_water) VALUES (?, ?) "
            "ON CONFLICT(table_name) DO UPDATE SET high_water = excluded.high_water",
            (name, value))
        self.conn.commit()


@dataclass
class Source:
    conn: sqlite3.Connection
    state: object
    tables: tuple[str, ...]
    default_project: str | None = None   # fills usage rows with no `project`


# ---------------------------------------------------------------- reading

def _has_table(conn, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name = ?", (table,)).fetchone() is not None


def _columns(conn, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _stamp_expr(conn, table: str) -> str:
    cols = _columns(conn, table)
    if table == "patches":
        parts = [c for c in ("updated_at", "reverted_at", "ts") if c in cols]
    else:
        parts = [c for c in ("updated_at", "ts") if c in cols]
    return "COALESCE(" + ", ".join(parts) + ", '')"


def _where(conn, table: str, mark: str | None) -> tuple[str, str, tuple]:
    """(order expression, where clause, params) for rows past `mark`."""
    if table in MUTABLE:
        stamp = _stamp_expr(conn, table)
        if mark is None:
            return f"{stamp}, rowid", "1", ()
        s, _, rid = mark.rpartition("\t")
        return (f"{stamp}, rowid",
                f"({stamp} > ? OR ({stamp} = ? AND rowid > ?))",
                (s, s, int(rid)))
    if mark is None:
        return "rowid", "1", ()
    # A mark kept in the old "stamp\trowid" form (interactions used to be
    # mutable) is read as its rowid part.
    return "rowid", "rowid > ?", (int(mark.rpartition("\t")[2]),)


def _fetch(src: Source, table: str, limit: int) -> list[tuple[str, dict]]:
    """Up to `limit` rows past the table's mark as `(new_mark, row)`."""
    conn = src.conn
    if not _has_table(conn, table):
        return []
    order, where, params = _where(conn, table, src.state.get(table))
    stamp = _stamp_expr(conn, table) if table in MUTABLE else "''"
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT rowid AS _rid, {stamp} AS _stamp, * FROM {table} "
            f"WHERE {where} ORDER BY {order} LIMIT ?", (*params, limit)
        ).fetchall()
    finally:
        conn.row_factory = None
    out = []
    for r in rows:
        row = dict(r)
        rid, stamp_value = row.pop("_rid"), row.pop("_stamp")
        mark = f"{stamp_value}\t{rid}" if table in MUTABLE else str(rid)
        out.append((mark, _complete(table, row, stamp_value, src)))
    return out


def _complete(table: str, row: dict, stamp_value: str, src: Source) -> dict:
    """Fill what a database from before the sync columns existed lacks."""
    if table in MUTABLE and row.get("updated_at") is None:
        row["updated_at"] = stamp_value
    if (src.default_project and table in USAGE_COLUMNS
            and not row.get("project")):
        row["project"] = src.default_project
    allowed = USAGE_COLUMNS.get(table)
    if allowed is not None:
        row = {k: row[k] for k in allowed if k in row}
    row.pop("machine", None)
    return row


def _pending(src: Source, table: str) -> int:
    conn = src.conn
    if not _has_table(conn, table):
        return 0
    _order, where, params = _where(conn, table, src.state.get(table))
    return conn.execute(f"SELECT count(*) FROM {table} WHERE {where}",
                        params).fetchone()[0]


# --------------------------------------------------------------- sending

class Retryable(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: following one would send the bearer token (and
    the rows) wherever the answer points."""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def _post(url: str, token: str, body: bytes, timeout: float,
          path: str = "/ingest") -> bytes:
    """POST one body to `path`. Returns the answer on 2xx; raises Retryable or
    ValueError. A 3xx is a ValueError (never retried, never followed)."""
    req = urllib.request.Request(
        url.rstrip("/") + path, data=body, method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            answer = resp.read()
            if 200 <= resp.status < 300:
                return answer
            raise ValueError(f"HTTP {resp.status}")
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            raise ValueError(f"HTTP {e.code}: redirects are not followed"
                             ) from None
        if e.code >= 500 or e.code in (408, 429):
            raise Retryable(f"HTTP {e.code}") from None
        detail = ""
        try:
            detail = e.read(300).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        raise ValueError(f"HTTP {e.code} {detail}".strip()) from None
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise Retryable(str(getattr(e, "reason", e))) from None
    except Exception as e:  # noqa: BLE001 - http.client errors and the like
        raise Retryable(f"{type(e).__name__}: {e}") from None


def _body(table: str, rows: list[dict]) -> bytes:
    return json.dumps({table: rows}, ensure_ascii=False).encode("utf-8")


def _fit(table: str, batch: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """The longest prefix of `batch` whose body stays under MAX_BODY."""
    while batch and len(_body(table, [r for _m, r in batch])) >= MAX_BODY:
        batch = batch[: len(batch) // 2]
    return batch


@dataclass
class Result:
    shipped: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)
    skipped: str | None = None
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors and self.skipped is None


def _ship_table(src: Source, table: str, url: str, token: str, result: Result,
                *, dry_run: bool, sleep, timeout: float, delays) -> None:
    while True:
        batch = _fetch(src, table, BATCH_ROWS)
        if not batch:
            return
        fitted = _fit(table, batch)
        if not fitted:
            # One row alone is over the body limit; the collector would refuse
            # it every time, so say so and move past it rather than stall.
            result.errors.append(f"{table}: a single row exceeds the "
                                 f"{MAX_BODY}-byte body limit; skipped")
            src.state.set(table, batch[0][0])
            continue
        if dry_run:
            result.shipped[table] = result.shipped.get(table, 0) + _pending(src, table)
            return
        body = _body(table, [r for _m, r in fitted])
        if not _send(table, body, url, token, result, sleep, timeout, delays):
            return
        src.state.set(table, fitted[-1][0])
        result.shipped[table] = result.shipped.get(table, 0) + len(fitted)


def _send(table: str, body: bytes, url: str, token: str, result: Result,
          sleep, timeout: float, delays) -> bool:
    """POST one body with the retry policy; False (error recorded) on failure.
    A 4xx such as 409 is a ValueError: reported, never retried."""
    attempt = 0
    while True:
        try:
            _post(url, token, body, timeout)
            return True
        except Retryable as e:
            if attempt >= len(delays):
                result.errors.append(f"{table}: {e}")
                return False
            sleep(delays[attempt])
            attempt += 1
        except ValueError as e:
            result.errors.append(f"{table}: {e}")
            return False


def _ship_consent(root: Path, src: Source, url: str, token: str,
                  result: Result, *, sleep, timeout: float, delays) -> bool:
    """Ship the project's consent record before its training rows, once per
    distinct (text sha, agreed_at). True when the training rows may follow."""
    consent = vor.read_consent(root)
    if consent is None:
        return False
    mark = f"{consent['explanation_sha256']}|{consent['agreed_at']}"
    if src.state.get(_CONSENT_SENT) == mark:
        return True
    row = {"project": consent["project"], "agreed_at": consent["agreed_at"],
           "text_sha256": consent["explanation_sha256"],
           "text": consent.get("explanation"), "store": consent["store"],
           "central_url": consent.get("central_url"),
           "os_user": consent.get("os_user")}
    if not _send("consents", _body("consents", [row]), url, token, result,
                 sleep, timeout, delays):
        return False
    src.state.set(_CONSENT_SENT, mark)
    result.shipped["consents"] = result.shipped.get("consents", 0) + 1
    return True


def sources_for(root: Path, history_db: Path | None = None) -> list[Source]:
    """Open the sources this project may ship right now (caller closes)."""
    out: list[Source] = []
    hist = Path(history_db) if history_db else root / ".bifrost" / "history.db"
    if hist.is_file():
        conn = sqlite3.connect(hist, timeout=5)
        # history.db is per project: a row written before the `project`
        # column existed belongs to this one.
        from . import identity
        out.append(Source(conn, _DbState(conn), USAGE_TABLES,
                          default_project=identity.project_id(root)))
    if vor.inactive_reason(root) is None:
        vdb = vor.db_path(root)
        if vdb.is_file():
            conn = sqlite3.connect(vdb, timeout=5)
            vor._migrate(conn)
            out.append(Source(conn, _DbState(conn), TRAINING_TABLES))
    return out


def run_once(root: Path, *, history_db: Path | None = None,
             dry_run: bool = False, sleep=time.sleep,
             timeout: float = HTTP_TIMEOUT, delays=RETRY_DELAYS,
             sources: list[Source] | None = None,
             cfg: _config.Config | None = None) -> Result:
    """One sync pass. Never raises."""
    result = Result(dry_run=dry_run)
    cfg = cfg or _config.load()
    own = sources is None
    try:
        if cfg.error:
            result.skipped = f"configuration error: {cfg.error}"
            return result
        if not cfg.central:
            result.skipped = "store is local; nothing to ship"
            return result
        token = _config.read_token(cfg.token_file)
        if token is None and not dry_run:
            result.skipped = f"no token in {cfg.token_file}"
            return result
        if sources is None:
            sources = sources_for(root, history_db)
        for src in sources:
            if (src.tables == TRAINING_TABLES and not dry_run
                    and not _ship_consent(root, src, cfg.url, token or "",
                                          result, sleep=sleep, timeout=timeout,
                                          delays=delays)):
                continue  # no consent record at the collector, no rows
            for table in src.tables:
                _ship_table(src, table, cfg.url, token or "", result,
                            dry_run=dry_run, sleep=sleep, timeout=timeout,
                            delays=delays)
        if not dry_run and result.ok and sources and sources[0].tables == USAGE_TABLES:
            sources[0].state.set(
                _LAST_OK, datetime.now(timezone.utc).isoformat())
    except (sqlite3.Error, OSError) as e:
        result.errors.append(f"{type(e).__name__}: {e}")
    finally:
        if own and sources:
            for src in sources:
                try:
                    src.conn.close()
                except sqlite3.Error:
                    pass
    return result


# ------------------------------------------------------------- reporting

def unsynced_counts(root: Path, history_db: Path | None = None) -> dict:
    """Rows not yet shipped, per table (training tables counted whether or not
    consent currently lets them ship; `status` says which is which)."""
    counts: dict[str, int] = {}
    hist = Path(history_db) if history_db else root / ".bifrost" / "history.db"
    for path, tables in ((hist, USAGE_TABLES), (vor.db_path(root), TRAINING_TABLES)):
        if not path.is_file():
            continue
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            continue
        try:
            has_state = _has_table(conn, "sync_state")
            marks = ({r[0]: r[1] for r in conn.execute(
                "SELECT table_name, high_water FROM sync_state")}
                if has_state else {})
            src = Source(conn, type("S", (), {"get": lambda s, n: marks.get(n)})(),
                         tables)
            for table in tables:
                counts[table] = _pending(src, table)
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    return counts


def last_success(root: Path, history_db: Path | None = None) -> str | None:
    hist = Path(history_db) if history_db else root / ".bifrost" / "history.db"
    if not hist.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{hist}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT high_water FROM sync_state "
                               "WHERE table_name = ?", (_LAST_OK,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return row[0] if row else None


# ------------------------------------------------------- background thread

class Background:
    """A daemon thread that syncs every `interval` seconds, plus a bounded
    final flush. Nothing in it can raise into the caller.

    The configuration is re-read on every tick (`config.load` is cached by
    file mtime), and a pass ships only while the store is central. So the
    thread is started whatever the config says at start, and switching the
    config to central later starts shipping within one interval, with no
    restart. `interval=None` follows the configuration's `sync_interval`."""

    def __init__(self, root: Path, history_db: Path | None,
                 interval: int | None, **kw):
        self.root, self.history_db, self.interval, self.kw = (
            root, history_db, interval, kw)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="bifrost-sync")

    def start(self) -> "Background":
        self._thread.start()
        return self

    def _wait(self) -> float:
        if self.interval is not None:
            return self.interval
        try:
            return _config.load().sync_interval
        except Exception:  # noqa: BLE001
            return _config.DEFAULT_SYNC_INTERVAL

    def _has_new(self) -> bool:
        try:
            if not _config.load().central:
                return False
        except Exception:  # noqa: BLE001
            return False
        try:
            counts = unsynced_counts(self.root, self.history_db)
        except Exception:  # noqa: BLE001
            return False
        if vor.inactive_reason(self.root) is not None:
            counts = {k: v for k, v in counts.items() if k in USAGE_TABLES}
        return any(counts.values())

    def _once(self, **extra) -> None:
        try:
            if self._has_new():
                run_once(self.root, history_db=self.history_db,
                         **{**self.kw, **extra})
        except Exception:  # noqa: BLE001
            pass

    def _loop(self) -> None:
        self._once()
        while not self._stop.wait(self._wait()):
            self._once()

    def stop(self, flush_seconds: float = 5.0) -> None:
        """Stop the loop and make one last attempt, waiting at most
        `flush_seconds` for it."""
        self._stop.set()
        flusher = threading.Thread(
            target=self._once, kwargs={"delays": (), "timeout": flush_seconds},
            daemon=True, name="bifrost-sync-flush")
        flusher.start()
        flusher.join(flush_seconds)


def start_background(root: Path, history_db: Path | None = None
                     ) -> Background:
    """Always starts the thread; it ships only while the configuration says
    central, re-checked each tick."""
    return Background(root, history_db, None).start()


# -------------------------------------------------------------------- CLI

def _report(result: Result) -> int:
    verb = "would ship" if result.dry_run else "shipped"
    if result.skipped:
        print(f"mcp-bifrost-sync: {result.skipped}", file=sys.stderr)
    for table, n in result.shipped.items():
        print(f"{verb} {n} {table} row(s)")
    for e in result.errors:
        print(f"mcp-bifrost-sync: {e}", file=sys.stderr)
    if not result.shipped and result.ok:
        print("nothing new to ship")
    return 0 if result.ok else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="mcp-bifrost-sync",
        description="Ship this project's records to the central collector.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  mcp-bifrost-sync --once --dry-run     # what would be sent; sends nothing
  mcp-bifrost-sync --once               # one pass now

You rarely need this: the MCP server already syncs in the background every
sync_interval seconds once `vor central URL` has set a destination. Usage
data is shipped for every project; training rows only after `vor on`.""")
    p.add_argument("--project", help="project directory (default: the "
                   "current project)")
    p.add_argument("--once", action="store_true",
                   help="sync once and exit (default: keep syncing)")
    p.add_argument("--dry-run", action="store_true",
                   help="say what would be shipped; send nothing")
    args = p.parse_args(argv)
    root = (Path(args.project).expanduser().resolve() if args.project
            else _config.project_root())
    while True:
        rc = _report(run_once(root, dry_run=args.dry_run))
        if args.once or args.dry_run:
            return rc
        try:
            time.sleep(_config.load().sync_interval)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
