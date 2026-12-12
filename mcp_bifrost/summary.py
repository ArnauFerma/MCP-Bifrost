"""
Usage summary for the central collector: numbers only, never code.

`build_summary` reads ops.db (patches, heimdall) and, from vor.db, ONE query:
COUNT(*) per project of `interactions`. No other vor.db statement exists in
this module, so the summary cannot disclose a prompt, a payload or a worker
response; a test seeds vor.db with a sentinel and asserts it never appears.

What "calls", "ok", "reverted" and "rejected" mean, because the patches table
is the only source: a call is one patch row; ok is estat = 'ok'; reverted is
estat = 'reverted'; rejected is every other row (calls - ok - reverted).
`entity` is the configured worker entity that served the call. The model name
is only recorded in vor.db's interactions, which this module does not read,
so every entity's `model` is null.

`render_html` returns one self-contained page (inline CSS, no script, no
external request) and escapes every value, because project names, machine
names and entity names are chosen by clients.
"""

from __future__ import annotations

import html
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

UNKNOWN = "(unknown)"
DAYS = 30


def _ro(path: Path) -> sqlite3.Connection | None:
    """Read-only connection, or None if the database does not exist yet."""
    path = Path(path)
    if not path.exists():
        return None
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


_P = "COALESCE(NULLIF(project, ''), '(unknown)')"
_E = "COALESCE(NULLIF(entity, ''), '(unknown)')"


def build_summary(ops_path: Path, vor_path: Path, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    projects: dict[str, dict] = {}

    def proj(name: str) -> dict:
        return projects.setdefault(name, {
            "project": name, "machines": [], "calls": 0, "ok": 0, "reverted": 0, "rejected": 0,
            "tokens_in": 0, "tokens_out": 0, "entities": [], "last_seen": None, "vor_rows": 0})

    machines: list[dict] = []
    entities: list[dict] = []
    heimdall = {"redacted": 0, "blocked": 0, "overridden": 0, "clean": 0}
    per_day: dict[str, tuple[int, int]] = {}
    cutoff = (now - timedelta(days=DAYS - 1)).date().isoformat()

    consent_since: dict[str, str] = {}
    ops = _ro(ops_path)
    if ops is not None:
        try:
            for name, calls, ok, rev, tin, tout, last in ops.execute(
                    f"SELECT {_P}, COUNT(*), COALESCE(SUM(estat='ok'),0), COALESCE(SUM(estat='reverted'),0), "
                    "COALESCE(SUM(tin),0), COALESCE(SUM(tout),0), MAX(ts) FROM patches GROUP BY 1"):
                p = proj(name)
                p.update(calls=calls, ok=ok, reverted=rev, rejected=calls - ok - rev,
                         tokens_in=tin, tokens_out=tout, last_seen=last)
            for name, machine in ops.execute(f"SELECT DISTINCT {_P}, machine FROM patches ORDER BY 1, 2"):
                proj(name)["machines"].append(machine)
            for name, entity, calls in ops.execute(
                    f"SELECT {_P}, {_E}, COUNT(*) FROM patches GROUP BY 1, 2 ORDER BY 3 DESC, 2"):
                proj(name)["entities"].append({"entity": entity, "model": None, "calls": calls})
            by_machine: dict[str, set] = {}
            for name, machine in ops.execute(f"SELECT DISTINCT {_P}, machine FROM patches"):
                by_machine.setdefault(machine, set()).add(name)
            for machine, calls, last in ops.execute(
                    "SELECT machine, COUNT(*), MAX(ts) FROM patches GROUP BY machine ORDER BY 2 DESC, 1"):
                machines.append({"machine": machine, "calls": calls,
                                 "projects": sorted(by_machine.get(machine, ())), "last_seen": last})
            by_entity: dict[str, set] = {}
            for name, entity in ops.execute(f"SELECT DISTINCT {_P}, {_E} FROM patches"):
                by_entity.setdefault(entity, set()).add(name)
            for entity, calls in ops.execute(f"SELECT {_E}, COUNT(*) FROM patches GROUP BY 1 ORDER BY 2 DESC, 1"):
                entities.append({"entity": entity, "model": None, "calls": calls,
                                 "projects": sorted(by_entity.get(entity, ()))})
            try:
                consent_since = dict(ops.execute(
                    f"SELECT {_P}, MIN(agreed_at) FROM consents GROUP BY 1"))
            except sqlite3.OperationalError:
                pass  # an ops.db from before the consent trail
            # (applied to the projects once all of them are known, below)
            for action, n in ops.execute("SELECT action, COUNT(*) FROM heimdall GROUP BY action"):
                if action in heimdall:
                    heimdall[action] = n
            for day, calls, ok in ops.execute(
                    "SELECT substr(ts, 1, 10) AS d, COUNT(*), COALESCE(SUM(estat='ok'),0) FROM patches "
                    "WHERE d >= ? GROUP BY d", (cutoff,)):
                per_day[day] = (calls, ok)
        finally:
            ops.close()

    vor = _ro(vor_path)
    if vor is not None:
        try:
            # The only statement that ever touches vor.db: a count, no content.
            for name, n in vor.execute(f"SELECT {_P}, COUNT(*) FROM interactions GROUP BY 1"):
                proj(name)["vor_rows"] = n
        finally:
            vor.close()

    for p in projects.values():
        p["consent_since"] = consent_since.get(p["project"])
    plist = sorted(projects.values(), key=lambda p: (-p["calls"], p["project"]))
    daily = []
    for i in range(DAYS - 1, -1, -1):
        day = (now - timedelta(days=i)).date().isoformat()
        calls, ok = per_day.get(day, (0, 0))
        daily.append({"day": day, "calls": calls, "ok": ok})
    seen = [p["last_seen"] for p in plist if p["last_seen"]]
    totals = {
        "calls": sum(p["calls"] for p in plist), "ok": sum(p["ok"] for p in plist),
        "reverted": sum(p["reverted"] for p in plist), "rejected": sum(p["rejected"] for p in plist),
        "tokens_in": sum(p["tokens_in"] for p in plist), "tokens_out": sum(p["tokens_out"] for p in plist),
        "projects": len(plist), "machines": len(machines),
        "vor_rows": sum(p["vor_rows"] for p in plist), "last_seen": max(seen) if seen else None,
    }
    return {"projects": plist, "machines": machines, "entities": entities, "heimdall": heimdall,
            "daily": daily, "totals": totals, "generated_at": now.isoformat()}


_CSS = """
:root{color-scheme:light dark;--bg:#fafaf7;--fg:#1c1c1a;--mute:#6b6b66;--line:#dcdcd4;--card:#fff;--bar:#3b6ea5;--ok:#2f7d4f}
@media (prefers-color-scheme:dark){:root{--bg:#161614;--fg:#ecebe6;--mute:#9a9a92;--line:#33332f;--card:#1e1e1b;--bar:#6aa0d8;--ok:#5cbf86}}
*{box-sizing:border-box}
body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}
main{max-width:1000px;margin:0 auto}
h1{font-size:1.3rem;margin:.2rem 0 1rem}h2{font-size:1rem;margin:1.6rem 0 .5rem}
.mute{color:var(--mute)}
.tot{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px}
.tot div{background:var(--card);border:1px solid var(--line);border-radius:6px;padding:8px 10px}
.tot b{display:block;font-size:1.25rem;font-variant-numeric:tabular-nums}
.wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;background:var(--card);border:1px solid var(--line)}
th,td{padding:6px 9px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}
th{font-weight:600;color:var(--mute);font-size:.85rem}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.days{display:flex;align-items:flex-end;gap:2px;height:80px;background:var(--card);border:1px solid var(--line);padding:6px}
.days i{flex:1;background:var(--bar);min-height:1px;border-radius:2px 2px 0 0}
.days i.z{background:var(--line)}
"""


def _n(v) -> str:
    return f"{int(v or 0):,}"


def _e(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _table(head: list[tuple[str, bool]], rows: list[list[str]]) -> str:
    """`rows` hold already-escaped cell HTML."""
    th = "".join(f'<th class="n">{_e(h)}</th>' if num else f"<th>{_e(h)}</th>" for h, num in head)
    body = "".join(
        "<tr>" + "".join(f'<td class="n">{c}</td>' if head[i][1] else f"<td>{c}</td>"
                         for i, c in enumerate(r)) + "</tr>" for r in rows)
    if not rows:
        body = f'<tr><td colspan="{len(head)}" class="mute">nothing yet</td></tr>'
    return f'<div class="wrap"><table><tr>{th}</tr>{body}</table></div>'


def render_html(s: dict) -> str:
    t = s["totals"]
    tiles = [("calls", t["calls"]), ("ok", t["ok"]), ("reverted", t["reverted"]), ("rejected", t["rejected"]),
             ("tokens in", t["tokens_in"]), ("tokens out", t["tokens_out"]),
             ("projects", t["projects"]), ("machines", t["machines"]), ("training rows", t["vor_rows"])]
    tot = "".join(f"<div><b>{_n(v)}</b><span class=\"mute\">{_e(k)}</span></div>" for k, v in tiles)

    proj = _table(
        [("project", False), ("machines", False), ("calls", True), ("ok", True), ("reverted", True),
         ("rejected", True), ("tokens in", True), ("tokens out", True), ("entities", False),
         ("last seen", False), ("training rows", True), ("consent", False)],
        [[_e(p["project"]), _e(", ".join(p["machines"])), _n(p["calls"]), _n(p["ok"]), _n(p["reverted"]),
          _n(p["rejected"]), _n(p["tokens_in"]), _n(p["tokens_out"]),
          _e(", ".join(f"{x['entity']} ({x['calls']})" for x in p["entities"])),
          _e(p["last_seen"]), _n(p["vor_rows"]),
          _e(f"consent since {p['consent_since']}" if p.get("consent_since")
             else "no consent recorded")] for p in s["projects"]])
    mach = _table(
        [("machine", False), ("calls", True), ("projects", False), ("last seen", False)],
        [[_e(m["machine"]), _n(m["calls"]), _e(", ".join(m["projects"])), _e(m["last_seen"])]
         for m in s["machines"]])
    ents = _table(
        [("entity / API", False), ("model", False), ("calls", True), ("projects", False)],
        [[_e(x["entity"]), _e(x["model"] or "-"), _n(x["calls"]), _e(", ".join(x["projects"]))]
         for x in s["entities"]])
    h = s["heimdall"]
    heim = _table([("redacted", True), ("blocked", True), ("overridden", True), ("clean", True)],
                  [[_n(h["redacted"]), _n(h["blocked"]), _n(h["overridden"]), _n(h["clean"])]])
    top = max([d["calls"] for d in s["daily"]] + [1])
    bars = "".join(
        f'<i class="{"z" if not d["calls"] else ""}" style="height:{max(1, round(100 * d["calls"] / top))}%" '
        f'title="{_e(d["day"])}: {d["calls"]} calls, {d["ok"]} ok"></i>' for d in s["daily"])
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Bifrost usage</title>"
        f"<style>{_CSS}</style></head><body><main>"
        f'<h1>Bifrost usage <span class="mute">generated {_e(s["generated_at"])}</span></h1>'
        f'<div class="tot">{tot}</div>'
        f"<h2>Projects</h2>{proj}<h2>Machines</h2>{mach}<h2>Entities and APIs</h2>{ents}"
        f"<h2>Heimdall</h2>{heim}<h2>Last {len(s['daily'])} days (calls per day)</h2>"
        f'<div class="days">{bars}</div>'
        '<p class="mute">Usage numbers only. This page never shows code, prompts or responses.</p>'
        "</main></body></html>")
