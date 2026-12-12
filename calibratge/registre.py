#!/usr/bin/env python3
"""
registre.py — measures the real efficacy of MCP-Bifrost.

Reads either source interchangeably:
  - `.bifrost/history.db`      operational log (SQLite, the source of truth)
  - `.bifrost/efficacy.jsonl`  derived export, lightweight

The log stores **measurements** (bytes, tokens, durations), never
conclusions. The saving estimate is derived here, so the formula can be
corrected later without invalidating anything already recorded.

Usage:
    python3 registre.py [.bifrost/history.db | .bifrost/efficacy.jsonl] [--detail]
    python3 registre.py .bifrost/history.db --export .bifrost/efficacy.jsonl

Dependencies: none outside this repository — stdlib plus mcp_bifrost itself,
imported below for `estimated_saving` so the formula lives in exactly one
place. It used to be duplicated here; see CHANGELOG 0.1.10.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost.status import BYTES_PER_TOKEN  # noqa: E402
from mcp_bifrost.status import estimated_saving as saving  # noqa: E402
from mcp_bifrost.status import format_alltime  # noqa: E402

DEFAULT_PATH = Path(".bifrost/history.db")

# Measurement columns. The only ones that reach the export: no free text,
# which is what would grow the file without helping the count.
#
# porta/prompt_ver are what makes the log's rejections answerable rather than
# anecdotal: "did tightening rule 7 reduce indentation failures?" is a group-
# by on exactly these two, and nothing else in FIELDS says which prompt
# produced which outcome. `session` is additive: older exports written before
# it was added simply parse with it absent, and format_alltime already
# degrades gracefully when no row carries one (see its sessionless header).
FIELDS = ("ts", "op", "f", "sym", "ok", "porta", "prompt_ver", "src_b",
         "out_b", "in_b", "resp_b", "tin", "tout", "ms", "session")


def read_sqlite(path: Path) -> list[dict]:
    """Operational log → measurement entries."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        # prompt_ver did not always exist (calibratge/registre.py reads the
        # database file directly, not through PatchLog's own migration), so
        # an older, un-migrated history.db must not turn into a hard error
        # just because one column of many is missing.
        cols = {r[1] for r in con.execute("PRAGMA table_info(patches)")}
        prompt_ver = "prompt_ver" if "prompt_ver" in cols else "NULL AS prompt_ver"
        rows = con.execute(f"""
            SELECT ts, op, fitxer AS f, simbol AS sym,
                   (estat = 'ok') AS ok, porta, {prompt_ver},
                   src_b, out_b, in_b, resp_b, tin, tout, ms, session
            FROM patches ORDER BY ts
        """).fetchall()
    finally:
        con.close()
    return [{k: r[k] for k in FIELDS} for r in rows]


def read_jsonl(path: Path) -> list[dict]:
    entries = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            print(f"  ⚠ line {n} unreadable, skipped", file=sys.stderr)
    return entries


def load(path: Path) -> list[dict]:
    if path.suffix in (".db", ".sqlite", ".sqlite3"):
        return read_sqlite(path)
    return read_jsonl(path)


def _as_log_rows(entries: list[dict]) -> list[dict]:
    """
    registre's own vocabulary back into the log's.

    read_sqlite renames two columns on the way out (`fitxer AS f`,
    `(estat = 'ok') AS ok`) and the .jsonl export froze those names, so
    exports written by older runs still carry them. mcp_bifrost.status
    reads the log's real column names, which is correct -- it is the log's
    module, and teaching it a second vocabulary would make the shared
    function the place two shapes have to be kept in sync, which is the
    drift the consolidation exists to end. So the renaming is undone here,
    where it was done.
    """
    return [{**e,
             "fitxer": e.get("f"),
             "estat": "ok" if e.get("ok") else "rebutjat"}
            for e in entries]


def main() -> int:
    argv = sys.argv[1:]
    if "--export" in argv:
        i = argv.index("--export")
        del argv[i:i + 2]
    args = [a for a in argv if not a.startswith("--")]
    detail = "--detail" in sys.argv

    path = Path(args[0]) if args else DEFAULT_PATH
    if not path.exists():
        print(f"no log at {path}", file=sys.stderr)
        return 1

    entries = load(path)

    # Derived export. Never written in parallel with the operational log: it
    # is generated from it, which makes divergence impossible.
    if "--export" in sys.argv:
        i = sys.argv.index("--export")
        dest = Path(sys.argv[i + 1])
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("w", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps({k: e.get(k) for k in FIELDS},
                                    ensure_ascii=False) + "\n")
        print(f"  exported {len(entries)} entries → {dest} "
              f"({dest.stat().st_size:,} bytes)")

    if not entries:
        print("log is empty")
        return 0

    if detail:
        print(f"{'when':17} {'op':12} {'where':52} {'ok':3} {'saving':>9}")
        print("-" * 98)
        for e in entries:
            sym = e.get("sym")
            where = f"{Path(e.get('f','?')).name}" + (f"::{sym}" if sym else "")
            print(f"{e.get('ts','')[:16]:17} {e.get('op','?'):12} {where[:52]:52} "
                  f"{'✓' if e.get('ok') else '✗':3} {saving(e):9,.0f}")
        print()

    print(format_alltime(_as_log_rows(entries), db_path=path, detail=True))
    print(f"  log size         {path.stat().st_size:,} bytes")

    return 0


if __name__ == "__main__":
    sys.exit(main())
