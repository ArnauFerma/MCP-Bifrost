"""
mcp-bifrost-vor — read Vör's corpus out in the shape the training-log spec
asks for.

    mcp-bifrost-vor export --out FILE.jsonl [--project P] [--since ISO]
    mcp-bifrost-vor pairs  --sft FILE.jsonl --dpo FILE.jsonl [--project P] [--since ISO]

`export` writes one JSON record per interaction: the interaction row with the
outcome events merged in (a verify result, a revert, a human label), so a
patch reverted a week after it was recorded exports as reverted. Nothing here
writes to the database.

`pairs` builds the two training sets from those records:

* SFT: an answer the gates accepted, that was not reverted, and whose verify
  command (if there was one) exited 0. One chat example per record.
* Preference pairs: a rejected answer and the answer that replaced it, linked
  by `parent_id`. The prompt is the REJECTED attempt's messages, the original
  input. The chosen answer was produced with a little more context (a verify
  retry carries the failure text), which is the point of a retry, but it
  means a trainer sees the first prompt with the second answer.

    vor on | off | status [--project PATH]     (bare `vor` = status)
    mcp-bifrost-vor enable | disable | status  (the same, longer names)

`on` (`enable`) shows a short explanation of what is recorded and where it
goes, then asks `[y/N]`. It refuses without a terminal and has no flag that
bypasses that, so an agent cannot switch recording on. It writes
`<project>/.bifrost/vor-consent.json` (what was agreed, by whom, when, and a
hash of the exact text shown) and makes sure `.bifrost/` is gitignored. If
consent already matches the configuration it says so and asks nothing; if the
configured destination changed since, it shows the change and asks again.
`off` (`disable`) deletes that file, no questions. `status` shows state,
destination and row counts. Nothing needs a server restart: activation is
checked on every call.

    vor forget [--local] [--project PATH]

deletes the project's Vör data: on the central collector first (`POST
/forget`; if that fails nothing is deleted anywhere), then here (the consent
file and `.bifrost/vor.db`; `history.db`, the undo log, is not touched).
`--local` skips the server. Like `on`, it needs a terminal and has no bypass.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Iterator

from . import config, identity, sync, vor


def _loads(text):
    if text is None:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _events_by_uid(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    try:
        rows = conn.execute(
            "SELECT uid, ts, kind, data FROM outcomes ORDER BY id").fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, list[dict]] = {}
    for uid, ts, kind, data in rows:
        out.setdefault(uid, []).append(
            {"ts": ts, "kind": kind, "data": _loads(data) or {}})
    return out


def _outcome(row, events: list[dict]) -> dict:
    """Merge the events, oldest first, so the newest of each kind wins; a
    revert is sticky, nothing un-reverts a patch."""
    gate, porta = row["gate_outcome"], row["porta"]
    out = {"build_exit": None, "tests_exit": None, "tests_summary": None,
           "reverted": False, "reverted_by": None, "final_patch": None,
           "human_label": None, "notes": None}
    for ev in events:
        d = ev["data"]
        if ev["kind"] == "gate":
            gate, porta = d.get("gate_outcome"), d.get("porta")
        elif ev["kind"] == "verify":
            out["tests_exit"] = d.get("exit")
            out["tests_summary"] = d.get("summary")
        elif ev["kind"] == "reverted":
            out["reverted"] = True
            out["reverted_by"] = d.get("by")
        elif ev["kind"] == "human_label":
            out["human_label"] = d.get("label")
            if d.get("notes"):
                out["notes"] = d["notes"]
    # The gate verdict has no field of its own in the spec; it travels in
    # `notes` so a reader can tell "rejected by a gate" from "never judged".
    verdict = f"gate_outcome={gate}" + (f"; porta={porta}" if porta else "")
    out["notes"] = f"{verdict}; {out['notes']}" if out["notes"] else verdict
    return out


def _applied(row, events: list[dict]) -> dict:
    """What the call wrote. The columns are the local copy; an `applied`
    event (the only form a collector holds) wins, the newest of them."""
    out = {"patch": row["applied_patch"],
           "files_after": _loads(row["files_after"])}
    for ev in events:
        if ev["kind"] == "applied":
            out = {"patch": ev["data"].get("patch"),
                   "files_after": ev["data"].get("files_after")}
    return out


def gate_of(record: dict) -> str | None:
    """The gate verdict carried in a record's `notes` (see `_outcome`)."""
    notes = (record.get("outcome") or {}).get("notes") or ""
    for part in notes.split("; "):
        if part.startswith("gate_outcome="):
            value = part[len("gate_outcome="):]
            return None if value == "None" else value
    return None


def build_records(conn: sqlite3.Connection, project: str | None = None,
                  since: str | None = None) -> Iterator[dict]:
    """One spec record per interaction row, oldest first."""
    conn.row_factory = sqlite3.Row
    events = _events_by_uid(conn)
    sql, args = "SELECT * FROM interactions", []
    where = []
    if project is not None:
        where.append("project = ?")
        args.append(project)
    if since is not None:
        where.append("ts >= ?")
        args.append(since)
    if where:
        sql += " WHERE " + " AND ".join(where)
    for row in conn.execute(sql + " ORDER BY id", args):
        ctx = _loads(row["context"]) or {}
        context = {"repo": row["project"], "commit": ctx.get("commit"),
                   "dirty": ctx.get("dirty"), "files": ctx.get("files") or []}
        yield {
            "schema_version": row["schema_version"] or 0,
            "id": row["uid"],
            "session_id": row["session_id"],
            "parent_id": row["parent_uid"],
            "timestamp_utc": row["ts"],
            "tool": row["tool"] or row["op"],
            "tool_args": _loads(row["tool_args"]),
            "provider": row["provider"],
            "model": row["model"],
            "request_params": _loads(row["request_params"]),
            "context": context,
            "messages": [
                {"role": "system", "content": row["system_prompt"]},
                {"role": "user", "content": row["payload"]},
            ],
            "response": {
                "content": row["response"],
                "finish_reason": row["finish_reason"],
                "usage": {"prompt_tokens": row["tokens_in"],
                          "completion_tokens": row["tokens_out"]},
                "latency_ms": row["ms"],
                "http_status": row["http_status"],
                "error": row["error"],
            },
            "applied": _applied(row, events.get(row["uid"], [])),
            "outcome": _outcome(row, events.get(row["uid"], [])),
        }


def _accepted(rec: dict) -> bool:
    o, r = rec["outcome"], rec["response"]
    return (gate_of(rec) == "ok" and not o["reverted"]
            and o["tests_exit"] in (None, 0)
            and o["human_label"] != "rejected"
            and r["content"] is not None and not r["error"])


def _answer(rec: dict) -> dict:
    return {"role": "assistant", "content": rec["response"]["content"]}


def build_pairs(records: list[dict]) -> tuple[list[dict], list[dict]]:
    """`(sft, dpo)` lists built from export records."""
    sft = [{"id": r["id"], "messages": r["messages"] + [_answer(r)]}
           for r in records if _accepted(r)]

    children: dict[str, list[dict]] = {}
    for r in records:
        if r["parent_id"]:
            children.setdefault(r["parent_id"], []).append(r)

    def accepted_descendant(rec: dict) -> dict | None:
        queue = list(children.get(rec["id"], []))
        seen = set()
        while queue:
            nxt = queue.pop(0)
            if nxt["id"] in seen:
                continue
            seen.add(nxt["id"])
            if _accepted(nxt):
                return nxt
            queue.extend(children.get(nxt["id"], []))
        return None

    dpo = []
    for r in records:
        # A rejected candidate is something the worker actually answered; a
        # refused connection or an HTTP error has no answer to prefer against.
        if (_accepted(r) or r["response"]["content"] is None
                or r["response"]["http_status"] not in (None, 200)):
            continue
        chosen = accepted_descendant(r)
        if chosen is None:
            continue
        dpo.append({"prompt": r["messages"], "chosen": [_answer(chosen)],
                    "rejected": [_answer(r)], "chosen_id": chosen["id"],
                    "rejected_id": r["id"]})
    return sft, dpo


def _write_jsonl(path: str, items: list[dict]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for item in items:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")


def _records(args) -> list[dict]:
    db = Path(args.db) if getattr(args, "db", None) else vor.db_path()
    if not db.is_file():
        raise SystemExit(f"no Vör database at {db}")
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        # A database from before the record existed is brought up to date
        # first (additive columns and uids only), so every row exports.
        vor._migrate(conn)
        return list(build_records(conn, args.project, args.since))
    finally:
        conn.close()


def explanation(root: Path, cfg: config.Config,
                changed_from: str | None = None) -> str:
    """The short text a person reads before agreeing (at most 6 lines); its
    sha256 goes in the consent file, so the record says exactly what was
    shown. `changed_from` is the destination an earlier consent named."""
    lines = [
        "Vör will store this project's source code, your instructions and "
        "the model's answers (with model, tokens, timing and outcome).",
        "Secrets are masked by pattern before storing; unknown shapes are "
        "not guaranteed to be caught.",
    ]
    if changed_from is not None:
        lines.append(f"destination changed: {changed_from} → "
                     f"{cfg.destination}")
    if cfg.store == "central":
        lines.append(f"Where: {vor.db_path(root)}, and shipped to {cfg.url} "
                     "(`vor forget` deletes it from the collector too).")
    else:
        lines.append(f"Where: {vor.db_path(root)} (owner-only, kept out of "
                     "git).")
    lines.append("`vor off` stops recording at once; data already stored "
                 "stays until you delete it.")
    return "\n".join(lines)


def _gitignored(root: Path) -> bool:
    if (root / ".git").exists():
        r = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "-q", ".bifrost/vor.db"],
            capture_output=True)
        if r.returncode in (0, 1):
            return r.returncode == 0
    try:
        text = (root / ".gitignore").read_text(encoding="utf-8")
    except OSError:
        return False
    return any(line.strip() in (".bifrost", ".bifrost/", "/.bifrost",
                                "/.bifrost/", ".bifrost/*", "/.bifrost/*")
               for line in text.splitlines())


def ensure_gitignored(root: Path) -> str:
    """Make sure `.bifrost/` is ignored; return a line saying what happened."""
    if _gitignored(root):
        return ".bifrost/ is already ignored by git."
    path = root / ".gitignore"
    try:
        existing = path.read_text(encoding="utf-8")
    except OSError:
        existing = ""
    sep = "" if not existing or existing.endswith("\n") else "\n"
    path.write_text(existing + sep + ".bifrost/\n", encoding="utf-8")
    return f"Added .bifrost/ to {path} so the recorded data is not committed."


_YES = {"y", "yes", "s", "si", "sí"}


def enable(root: Path, *, input_fn=input, is_tty=None, out=print) -> int:
    """
    Ask for consent and, only if it is given in full, write the consent file.
    Refuses without a terminal and has no bypass: the point is that a person
    reads this, so an agent that can run commands cannot do it for them.
    """
    root = Path(root).resolve()
    is_tty = is_tty or (lambda: sys.stdin.isatty())
    cfg = config.load()
    if cfg.error:
        out(f"vor: cannot turn on: {cfg.error}")
        return 2
    consent = vor.read_consent(root)
    changed_from = None
    if consent is not None:
        if not vor.destination_changed(consent, cfg):
            out(f"Vör is already on for {root.name} → {cfg.destination}.")
            return 0
        changed_from = vor.consent_destination(consent)
    if not is_tty():
        out("vor: `vor on` needs an interactive terminal and will "
            "not run without one. Run it yourself, in a terminal, from the "
            "project directory.")
        return 3
    text = explanation(root, cfg, changed_from)
    out(text)
    if cfg.store == "central" and config.read_token(cfg.token_file) is None:
        out(f"Note: no token in {cfg.token_file} yet; rows stay in the "
            "local file until it exists.")
    typed = input_fn(f"Turn Vör on for {root.name} → {cfg.destination}? "
                     "[y/N] ")
    if typed.strip().lower() not in _YES:
        out("Nothing changed. Vör stays as it was.")
        return 1
    note = ensure_gitignored(root)
    path = vor.consent_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    record = vor.write_consent(
        path, project=identity.project_id(root), store=cfg.store,
        central_url=cfg.url if cfg.store == "central" else None,
        explanation=text)
    out(note)
    out(f"Vör is on for {root.name} → {cfg.destination} (consent in {path}); "
        "no restart needed.")
    return 0


def disable(root: Path, *, out=print) -> int:
    root = Path(root).resolve()
    path = vor.consent_path(root)
    if not path.exists():
        out(f"Vör was already off for {root.name}.")
        return 0
    path.unlink()
    db = vor.db_path(root)
    tail = (f" Stored data stays in {db}; delete it with: rm {db}"
            + (" (rows already shipped stay on the collector until deleted "
               "there)" if config.load().central else "")
            if db.exists() else "")
    out(f"Vör is off for {root.name}.{tail}")
    return 0


def _counts(db: Path) -> dict[str, int]:
    if not db.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return {}
    try:
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in ("interactions", "outcomes")}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def status_lines(root: Path) -> list[str]:
    """Vör's state for one project, as lines (also used by the status tool)."""
    root = Path(root).resolve()
    cfg = config.load()
    reason = vor.inactive_reason(root)
    lines = [f"Vör: {'active' if reason is None else 'inactive'}"
             + (f" ({reason})" if reason else "")]
    lines.append(f"  store: {cfg.store}; destination: {cfg.destination}")
    consent = vor.read_consent(root)
    if consent:
        lines.append(f"  consent: {consent['agreed_at']} by "
                     f"{consent.get('os_user')}@{consent.get('hostname')} "
                     f"for {consent['project']} ({consent['store']})")
    db = vor.db_path(root)
    counts = _counts(db)
    lines.append(f"  rows in {db}: "
                 + (", ".join(f"{k}={v}" for k, v in counts.items())
                    if counts else "none"))
    if cfg.central:
        unsynced = sync.unsynced_counts(root)
        lines.append("  unsynced: " + (", ".join(
            f"{k}={v}" for k, v in unsynced.items()) or "none"))
        lines.append(f"  last successful sync: "
                     f"{sync.last_success(root) or 'never'}")
    if reason is not None and not cfg.error:
        lines.append(OFF_HINT)
    return lines


_ALIASES = {"on": "enable", "off": "disable"}

OFF_HINT = "turn on: `vor on` (details: `vor -h`)"

HELP = """\
vor - records this project's code, instructions and model answers so a
smaller model can be trained on them. Off by default, per project.

  vor                show status
  vor on             start recording this project (asks y/N)
  vor off            stop recording this project
  vor forget         delete this project's Vör data (here and on the collector)
  vor central URL    send to a central collector, e.g. http://<tailscale-ip>:8797
  vor local          keep data on this machine only
  vor export FILE    write the training data as JSONL

Data: <project>/.bifrost/vor.db (kept out of git).
Settings: ~/.config/bifrost/config.toml (BIFROST_CONFIG overrides).
`vor <command> -h` shows the details."""

_COMMANDS = {"status", "enable", "disable", "on", "off", "export", "pairs",
             "central", "local", "forget"}


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise ValueError(f"cannot write a {type(value).__name__} value")


def _toml_dump(data: dict) -> str:
    """Write `data` (scalars, lists of scalars, nested tables) as TOML. Small
    on purpose: this file's format is ours."""
    out: list[str] = []

    def table(prefix: str, d: dict) -> None:
        scalars = {k: v for k, v in d.items() if not isinstance(v, dict)}
        if prefix and (scalars or not d):
            out.append(f"\n[{prefix}]")
        for k, v in scalars.items():
            key = k if k.replace("_", "").replace("-", "").isalnum() \
                else json.dumps(k)
            out.append(f"{key} = {_toml_value(v)}")
        for k, v in d.items():
            if isinstance(v, dict):
                table(f"{prefix}.{k}" if prefix else k, v)

    table("", data)
    return "\n".join(out).lstrip("\n") + "\n"


def write_settings(updates: dict[str, dict],
                   defaults: dict[str, dict] | None = None
                   ) -> tuple[Path, Path | None]:
    """Merge `updates` ({table: {key: value}}) into the config file, keeping
    every other key, backing the old file up as config.toml.bak. Returns
    (path, backup or None). Raises ValueError when the file cannot be
    rewritten safely."""
    import tomllib
    path = config.config_path()
    data: dict = {}
    backup = None
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as e:
            raise ValueError(f"{path} is not valid TOML ({e}); fix or move "
                             "it, nothing was changed")
    for name, keys in updates.items():
        section = data.setdefault(name, {})
        if not isinstance(section, dict):
            raise ValueError(f"{path}: [{name}] is not a table")
        section.update(keys)
    for name, keys in (defaults or {}).items():
        section = data.setdefault(name, {})
        if isinstance(section, dict):
            for k, v in keys.items():
                section.setdefault(k, v)
    text = _toml_dump(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    if path.is_file():
        backup = path.with_name(path.name + ".bak")
        backup.write_bytes(path.read_bytes())
        os.chmod(backup, 0o600)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return path, backup


def _healthz(url: str) -> bool:
    try:
        with sync.OPENER.open(url.rstrip("/") + "/healthz", timeout=3) as r:
            return 200 <= r.status < 300
    except Exception:  # noqa: BLE001 - any failure (a redirect too) means "did not answer"
        return False


def central(url: str, token_file: str | None, *, out=print) -> int:
    problem = config.url_problem(url)
    if problem:
        out(f"vor: {url!r} {problem}, e.g. http://<tailscale-ip>:8797")
        return 2
    url = url.rstrip("/")
    if token_file:
        try:
            token = Path(token_file).expanduser().read_text(
                encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as e:
            out(f"vor: cannot read {token_file}: {e}")
            return 2
    elif not sys.stdin.isatty():
        token = sys.stdin.read().strip()
    else:
        import getpass
        token = getpass.getpass("Machine token (hidden): ").strip()
    if not token:
        out("vor: empty token; nothing was changed. Pipe it on stdin, use "
            "--token-file, or type it when asked.")
        return 2
    here = config.config_path().parent
    base = ("~/.config/bifrost" if here == Path("~/.config/bifrost")
            .expanduser() else str(here))
    try:
        path, backup = write_settings(
            {"vor": {"store": "central"}, "central": {"url": url}},
            {"central": {"token_file": f"{base}/central.token",
                         "viewer_token_file":
                         f"{base}/central-viewer.token"}})
    except ValueError as e:
        out(f"vor: {e}")
        return 2
    cfg = config.load()
    tok = cfg.token_file
    tok.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(tok.parent, 0o700)
    except OSError:
        pass
    fd = os.open(tok, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    os.chmod(tok, 0o600)
    out(f"Wrote {path}" + (f" (old one kept as {backup.name})" if backup
                           else "") + f" and {tok}.")
    out(f"{url} answered." if _healthz(url) else
        f"warning: {url}/healthz did not answer; rows stay local until it "
        "does.")
    out("Next: `vor on` in each project that should send data (no restart "
        "needed).")
    return 0


def forget(root: Path, *, local_only: bool = False, input_fn=input,
           is_tty=None, out=print) -> int:
    """
    Delete this project's Vör data: the collector's rows first (when the store
    is central and `local_only` is off), then the consent file and vor.db
    here. If the collector refuses or cannot be reached nothing is deleted
    anywhere. `history.db`, the undo log, is never touched.
    Like `enable`, it needs a terminal and has no bypass: an agent that can run
    commands must not be able to delete.
    """
    root = Path(root).resolve()
    is_tty = is_tty or (lambda: sys.stdin.isatty())
    if not is_tty():
        out("vor: `vor forget` needs an interactive terminal and will not "
            "run without one. Run it yourself, in a terminal, from the "
            "project directory.")
        return 3
    cfg = config.load()
    if cfg.error and not local_only:
        out(f"vor: cannot forget: {cfg.error}\n"
            "(`vor forget --local` deletes only this machine's data.)")
        return 2
    project, db = identity.project_id(root), vor.db_path(root)
    counts = _counts(db)
    on_server = cfg.central and not local_only
    out(f"This deletes ALL Vör entries of project {project}:\n"
        f"  - on this machine: {counts.get('interactions', 0)} interactions, "
        f"{counts.get('outcomes', 0)} outcomes in {db}")
    if on_server:
        out(f"  - on the central server {cfg.url}: every row of this project "
            "(training data and usage statistics)")
    elif cfg.central:
        out(f"  - the central server {cfg.url} is not touched")
    out("Vör will be turned off for this project. This cannot be undone.\n"
        ".bifrost/history.db (the undo log) is not touched.")
    if input_fn("Delete? [y/N] ").strip().lower() not in _YES:
        out("Nothing deleted.")
        return 1
    if on_server:
        token = config.read_token(cfg.token_file)
        try:
            if token is None:
                raise ValueError(f"no token in {cfg.token_file}")
            answer = sync._post(cfg.url, token,
                                json.dumps({"project": project}).encode(),
                                sync.HTTP_TIMEOUT, "/forget")
        except (sync.Retryable, ValueError) as e:
            out(f"vor: the central server did not delete ({e}). Nothing was "
                "deleted, here or there. To delete only this machine's "
                "data: vor forget --local")
            return 1
        deleted = _loads(answer.decode("utf-8", "replace")) or {}
        out(f"Deleted on {cfg.url}: "
            + (", ".join(f"{k} {v}" for k, v in deleted.items()) or "nothing"))
    vor.consent_path(root).unlink(missing_ok=True)
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    out(f"Deleted {db}. Vör is off for {root.name}.")
    if cfg.central and local_only:
        out("Rows already on the server stay there; `vor forget` without "
            "--local deletes them too.")
    return 0


def local(*, out=print) -> int:
    try:
        path, _ = write_settings({"vor": {"store": "local"}})
    except ValueError as e:
        out(f"vor: {e}")
        return 2
    out(f"Data stays on this machine (store = local in {path}).")
    out("Tokens were left alone. `vor on` in each project to record.")
    return 0


def vor_main(argv: list[str] | None = None) -> int:
    """The `vor` console script. `vor -h` is the whole manual in one screen."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help", "help"):
        print(HELP)
        return 0
    if not argv or argv[0].startswith("-"):
        argv = ["status", *argv]
    elif argv[0] not in _COMMANDS:
        print(f"vor: unknown command {argv[0]!r}\n\n{HELP}", file=sys.stderr)
        return 2
    if argv[0] == "export" and len(argv) > 1 and not argv[1].startswith("-"):
        argv = ["export", "--out", argv[1], *argv[2:]]
    return main(argv)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mcp-bifrost-vor",
        description="Turn Vör, the training-data recorder, on or off "
                    "(on | off | status) and read its corpus out.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("enable", "disable", "status", "on", "off"):
        p = sub.add_parser(name)
        p.add_argument("--project", help="project directory (default: the "
                       "current project)")
    p = sub.add_parser("central", help="send to a central collector")
    p.add_argument("url", help="collector URL, e.g. http://<tailscale-ip>:8797")
    p.add_argument("--token-file", help="read the machine token from this "
                   "file (default: stdin if piped, else asked, hidden)")
    sub.add_parser("local", help="keep data on this machine only")
    p = sub.add_parser("forget", help="delete this project's Vör data")
    p.add_argument("--local", action="store_true",
                   help="delete only on this machine, not on the collector")
    p.add_argument("--project", help="project directory (default: the "
                   "current project)")
    for name in ("export", "pairs"):
        p = sub.add_parser(name)
        p.add_argument("--project")
        p.add_argument("--since", help="ISO timestamp or date; only newer rows")
        p.add_argument("--db", help="path to a vor.db (default: this install's)")
        if name == "export":
            p.add_argument("--out", required=True, help="JSONL file to write")
        else:
            p.add_argument("--sft", required=True, help="SFT pairs JSONL")
            p.add_argument("--dpo", required=True, help="preference pairs JSONL")
    args = parser.parse_args(argv)

    args.cmd = _ALIASES.get(args.cmd, args.cmd)
    if args.cmd == "central":
        return central(args.url, args.token_file)
    if args.cmd == "local":
        return local()
    if args.cmd in ("enable", "disable", "status", "forget"):
        root = (Path(args.project).expanduser().resolve() if args.project
                else config.project_root())
        if args.cmd == "forget":
            return forget(root, local_only=args.local)
        if args.cmd == "enable":
            return enable(root)
        if args.cmd == "disable":
            return disable(root)
        print("\n".join(status_lines(root)))
        return 0

    records = _records(args)
    if args.cmd == "export":
        _write_jsonl(args.out, records)
        print(f"{len(records)} record(s) -> {args.out}", file=sys.stderr)
        return 0
    sft, dpo = build_pairs(records)
    _write_jsonl(args.sft, sft)
    _write_jsonl(args.dpo, dpo)
    print(f"{len(sft)} SFT example(s) -> {args.sft}; "
          f"{len(dpo)} preference pair(s) -> {args.dpo}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
