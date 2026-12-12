"""
Live operational metrics, read back from the same log every patch already
writes to.

This module answers one question — "what has this server actually done?" —
and answers it the same way for two callers: the `status` MCP tool (this
session, live) and `calibratge/registre.py` (any log file, offline). Both
import `estimated_saving` from here rather than keeping their own copy, so
the formula cannot drift between the two without someone noticing the import.

No worker call, no gate: this only reads rows already written by other
operations. Nothing here can fail a patch or leak a secret, because nothing
here sends anything anywhere.
"""

from __future__ import annotations

import time
from collections import Counter

# Bytes per token, approximated for code. An order-of-magnitude estimate,
# not a measurement — matches calibratge/registre.py's own note on this,
# because it is the same number for the same reason.
BYTES_PER_TOKEN = 3.5


def estimated_saving(row: dict) -> float:
    """
    Tokens the orchestrator avoided putting into its own context for one
    logged operation.

    Baseline: what it would have cost the orchestrator to make the edit
    itself — reading the block and writing it back out (`src_b` + `out_b`).
    Actual: what talking to bifrost cost it instead (`in_b` + `resp_b`).

    UPPER BOUND, not a measurement: if the orchestrator had already read the
    block to formulate the instruction, `src_b` was paid for regardless and
    the real saving is smaller. The log cannot know which happened.

    `.get(key) or 0` rather than `.get(key, 0)`: a column that EXISTS on the
    row but was never set for that operation comes back from sqlite as None,
    not absent, and `.get`'s default only covers the absent case. A
    read-only operation like `classify_symbols` leaves several of these
    columns at their SQL default until it started setting them — see
    CHANGELOG 0.1.9, "registre.py crashed on a row with no byte counts".
    """
    would_have_cost = ((row.get("src_b") or 0)
                       + (row.get("out_b") or 0)) / BYTES_PER_TOKEN
    did_cost = ((row.get("in_b") or 0) + (row.get("resp_b") or 0)) / BYTES_PER_TOKEN
    return would_have_cost - did_cost


def _duration(seconds: float) -> str:
    """Human-scale, without pulling in a dependency for it."""
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def _one_worker_line(model, base_url) -> str:
    """
    A one-line description of a single worker, matching the format
    _worker_identity uses for a plain worker object. It never receives
    or prints a credential: it takes only a model name and an endpoint.
    """
    where = "local endpoint" if base_url and "api.deepseek.com" not in base_url \
        else (base_url or "default endpoint")
    return f"{model or '?'} @ {where}"


def _worker_identity(worker) -> str:
    """
    A one-line description of what the calls actually went to, without
    printing anything secret. Fake workers used in tests carry neither
    attribute, so this degrades to "unknown" rather than raising —
    describing the worker is diagnostic, never load-bearing. A pool is
    described by its roster, EXCEPT a one-entity pool, which is described
    by that entity's model because there is then exactly one model to name.
    """
    config = getattr(worker, "config", None)
    order_for = getattr(config, "order_for", None)
    if callable(order_for):
        try:
            ents = getattr(config, "entities", {})
            if len(ents) == 1:
                entity = next(iter(ents.values()))
                return _one_worker_line(entity.model, entity.base_url)
            source = getattr(config, "source", None) or "environment"
            roles = getattr(config, "roles", [])
            roster = []
            for role in roles:
                names = order_for(role)
                roster.append(f"{role}={ ' → '.join(e.name for e in names) }")
            return f"pool from {source}: " + ", ".join(roster)
        except Exception:
            pass
    model = getattr(worker, "model", None)
    base_url = getattr(worker, "base_url", None)
    if not model and not base_url:
        return "unknown (no model/base_url on this worker object)"
    where = "local endpoint" if base_url and "api.deepseek.com" not in base_url \
        else (base_url or "default endpoint")
    return _one_worker_line(model, base_url)


def _summarise(rows: list[dict]) -> dict:
    """One block's worth of aggregate numbers — reused for 'this session'
    and 'whole log' so the two sections cannot silently use different math."""
    # A reverted patch was applied and then undone: neither an applied change
    # nor a rejection, so it is kept out of every count below and reported
    # on its own.
    reverted = sum(1 for r in rows if r.get("estat") == "reverted")
    rows = [r for r in rows if r.get("estat") != "reverted"]
    total = len(rows)
    ok_rows = [r for r in rows if r.get("estat") == "ok"]
    ok = len(ok_rows)
    by_op = Counter(r.get("op") or "?" for r in rows)
    by_gate = Counter(r.get("porta") or "(none)"
                      for r in rows if r.get("estat") != "ok")
    files = {r.get("fitxer") for r in ok_rows if r.get("fitxer")}
    tin = sum(r.get("tin") or 0 for r in rows)
    tout = sum(r.get("tout") or 0 for r in rows)
    ms_values = [r["ms"] for r in rows if r.get("ms")]
    saving = sum(estimated_saving(r) for r in ok_rows)
    by_pv: dict[str, list[int]] = {}
    for r in rows:
        pv = r.get("prompt_ver") or "(unrecorded)"
        bucket = by_pv.setdefault(pv, [0, 0])
        bucket[0] += 1
        bucket[1] += 1 if r.get("estat") == "ok" else 0
    by_gate_pv: Counter = Counter(
        (r.get("porta") or "(none)", r.get("prompt_ver") or "(unrecorded)")
        for r in rows if r.get("estat") != "ok")
    by_entity: dict[str, list[int]] = {}
    for r in rows:
        ent = r.get("entity") or "(unrecorded)"
        bucket = by_entity.setdefault(ent, [0, 0])
        bucket[0] += 1
        bucket[1] += 1 if r.get("estat") == "ok" else 0
    by_gate_entity: Counter = Counter(
        (r.get("porta") or "(none)", r.get("entity") or "(unrecorded)")
        for r in rows if r.get("estat") != "ok")
    return dict(total=total, ok=ok, reverted=reverted, by_op=by_op, by_gate=by_gate,
               files=files, tin=tin, tout=tout, ms_values=ms_values,
               saving=saving, by_pv=by_pv, by_gate_pv=by_gate_pv,
               by_entity=by_entity, by_gate_entity=by_gate_entity)


def _render_block(title: str, s: dict) -> list[str]:
    lines = [title,
             f"  jobs             {s['total']}  "
             f"({s['ok']} applied, {s['total'] - s['ok']} rejected)"]
    for op, n in sorted(s["by_op"].items(), key=lambda x: -x[1]):
        lines.append(f"    {op:16} {n}")
    if s["reverted"]:
        lines.append(f"  reverted         {s['reverted']} (not counted above)")
    lines.append(f"  files touched    {len(s['files'])}")
    if s["ms_values"]:
        lines.append(f"  time in worker   {sum(s['ms_values']) / 1000:,.1f}s "
                     f"total, {sum(s['ms_values']) // len(s['ms_values']):,} ms mean")
    lines.append(f"  worker tokens    in {s['tin']:,} / out {s['tout']:,}")
    lines.append(f"  saved (est.)     ~{s['saving']:,.0f} tokens of "
                 f"orchestrator context (upper bound)")
    if s["by_gate"]:
        top = sorted(s["by_gate"].items(), key=lambda x: -x[1])[:5]
        lines.append("  top rejections   "
                     + ", ".join(f"{g} ({n})" for g, n in top))
    return lines


def format_alltime(rows: list[dict], *, db_path=None, worker_line: str | None = None, detail: bool = False, health: list[dict] | None = None) -> str:
    """
    The all-time portion of the status report, callable on its own — no
    live session, no started_at, no worker object required. `worker_line`
    is a pre-built one-line description (see `_worker_identity`, which a
    caller with a real WorkerClient object can call directly, and a cold
    caller with no such object can build from env vars however it likes)
    rather than a worker instance, so this never needs to construct one
    just to print what it is.
    """
    s = _summarise(rows)
    sessions = {r.get("session") for r in rows}
    header = ("All-time (this log):" if sessions == {None}
             else f"All-time (this log, {len(sessions)} session(s)):")
    lines = _render_block(header, s)
    lines.append("")

    by_entity = s["by_entity"]
    if len(by_entity) > 1 or "(unrecorded)" not in by_entity:
        lines.append("By entity:")
        for entity, (n, n_ok) in sorted(by_entity.items(), key=lambda x: -x[1][0]):
            lines.append(f"    {entity:18} {n_ok}/{n} passed ({n_ok / n:.0%})")
        lines.append("")

    if health:
        # Worker health is separate from "By entity" because that block counts
        # patches an endpoint produced, and an endpoint that was never reachable
        # produced none, so it is invisible there. This section is the only place
        # a machine that was switched off all afternoon shows up at all.
        by_entity_health: dict[str, list[dict]] = {}
        for row in health:
            by_entity_health.setdefault(row["entity"], []).append(row)
        lines.append("Worker health:")
        for entity, rows_entity in sorted(by_entity_health.items()):
            current = rows_entity[-1]
            state = current["state"]
            n_trans = len(rows_entity)
            line = f"    {entity:18} {state} ({n_trans} transition{'s' if n_trans != 1 else ''})"
            if state != "up":
                line += f" — {current['detail']}"
            lines.append(line)
            if n_trans > 1:
                lines.append("        Transitions (most recent first):")
                for row in reversed(rows_entity[-5:]):
                    lines.append(f"            {row['ts']} -> {row['state']}")
        lines.append("")

    by_pv = s["by_pv"]
    if len(by_pv) > 1 or "(unrecorded)" not in by_pv:
        lines.append("By prompt version:")
        for pv, (n, n_ok) in sorted(by_pv.items(), key=lambda x: -x[1][0]):
            lines.append(f"    {pv:18} {n_ok}/{n} passed ({n_ok / n:.0%})")
        lines.append("")

    if detail and s["by_gate_pv"]:
        lines.append("Rejections by gate x prompt version:")
        for (porta, pv), n in sorted(s["by_gate_pv"].items(),
                                     key=lambda x: -x[1]):
            lines.append(f"    {porta:16} {pv:18} {n}")
        lines.append("")

    if detail and s["by_gate_entity"]:
        lines.append("Rejections by gate x entity:")
        for (porta, entity), n in sorted(s["by_gate_entity"].items(),
                                         key=lambda x: -x[1]):
            lines.append(f"    {porta:16} {entity:18} {n}")
        lines.append("")

    if worker_line is not None:
        lines.append(f"Worker: {worker_line}")
    if db_path is not None:
        lines.append(f"Log: {db_path}")

    return "\n".join(lines).rstrip()


def vor_section(root) -> str:
    """Vör's state for the project at `root`: active or not and why, the
    store and its destination, row counts, what has not been shipped yet and
    when the last shipment succeeded. Reads only; never raises."""
    try:
        from .vorcli import status_lines
        return "\n".join(status_lines(root))
    except Exception as e:  # noqa: BLE001 - a status line must not fail status
        return f"Vör: state unknown ({type(e).__name__}: {e})"


def format_report(rows: list[dict], *, session: str, started_at: float,
                  budget=None, worker=None, session_only: bool = False,
                  db_path=None, health: list[dict] | None = None) -> str:
    """
    The `status` tool's whole output: one text block, meant to be read by
    whoever asked for it — verbose is correct here, unlike every other tool
    in this server, because reporting IS the job rather than a side effect
    of one.

    Health rows come from `PatchLog.health_rows()` and describe endpoint
    reachability rather than patches, so they are passed through rather than
    derived from `rows`.
    """
    uptime = _duration(time.time() - started_at)
    session_rows = [r for r in rows if r.get("session") == session]
    lines = [f"Bifrost status — session {session[:8]}, up {uptime}", ""]

    lines += _render_block("This session:", _summarise(session_rows))
    lines.append("")

    if budget is not None:
        lines.append(f"  budget           {budget.summary()}")
        lines.append("")

    if not session_only:
        worker_line = _worker_identity(worker) if worker is not None else None
        lines.append(format_alltime(rows, db_path=db_path, worker_line=worker_line, health=health))
        return "\n".join(lines).rstrip()

    if worker is not None:
        lines.append(f"Worker: {_worker_identity(worker)}")
    if db_path is not None:
        lines.append(f"Log: {db_path}")

    return "\n".join(lines).rstrip()
