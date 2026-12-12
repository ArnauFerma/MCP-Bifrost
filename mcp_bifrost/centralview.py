"""
The `central_status` tool's body: read the collector's `/summary` and say it
in a few lines. Read-only; the summary is usage numbers, never code. Every
failure (not configured, no viewer token, unreachable, bad answer) becomes a
plain message, never an exception.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from . import config as _config

TIMEOUT = 8.0


def fetch(timeout: float = TIMEOUT) -> tuple[dict | None, str | None]:
    """`(summary, None)` or `(None, why_not)`."""
    cfg = _config.load()
    if cfg.error:
        return None, f"configuration error: {cfg.error}"
    if not cfg.url:
        return None, ("central is not configured: set [central] url in "
                      f"{cfg.path}")
    token = _config.read_token(cfg.viewer_token_file)
    if token is None:
        return None, (f"no viewer token in {cfg.viewer_token_file} "
                      "(set [central] viewer_token_file)")
    req = urllib.request.Request(
        cfg.url.rstrip("/") + "/summary",
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return None, f"{cfg.url} answered HTTP {e.code}"
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        return None, f"{cfg.url} is unreachable ({getattr(e, 'reason', e)})"
    except ValueError:
        return None, f"{cfg.url} did not return JSON"
    if not isinstance(data, dict):
        return None, f"{cfg.url} returned an unexpected summary"
    return data, None


def _n(value) -> str:
    return f"{value:,}" if isinstance(value, (int, float)) else str(value or 0)


def format_summary(data: dict) -> str:
    lines = []
    totals = data.get("totals") or {}
    if totals:
        lines.append("totals: " + ", ".join(
            f"{k}={_n(v)}" for k, v in totals.items()))
    projects = data.get("projects") or []
    lines.append(f"projects ({len(projects)}):")
    for p in projects:
        ents = ", ".join(f"{e.get('entity')}/{e.get('model')}={_n(e.get('calls'))}"
                         for e in p.get("entities") or [])
        lines.append(
            f"  {p.get('project')}: {_n(p.get('calls'))} calls "
            f"({_n(p.get('ok'))} ok, {_n(p.get('reverted'))} reverted), "
            f"tokens {_n(p.get('tokens_in'))} in / {_n(p.get('tokens_out'))} out, "
            f"machines {_n(p.get('machines'))}, vor rows {_n(p.get('vor_rows'))}, "
            f"last seen {p.get('last_seen') or 'never'}"
            + (f" [{ents}]" if ents else ""))
    machines = data.get("machines") or []
    lines.append(f"machines ({len(machines)}):")
    for m in machines:
        lines.append(f"  {m.get('machine')}: {_n(m.get('calls'))} calls, "
                     f"last seen {m.get('last_seen') or 'never'}")
    entities = data.get("entities") or []
    lines.append(f"entities ({len(entities)}):")
    for e in entities:
        lines.append(f"  {e.get('entity')} / {e.get('model')}: "
                     f"{_n(e.get('calls'))} calls, "
                     f"{_n(e.get('projects'))} project(s)")
    return "\n".join(lines)


def central_status() -> tuple[str, bool]:
    """`(text, ok)`."""
    data, why = fetch()
    if data is None:
        return f"central_status: {why}", False
    return format_summary(data), True
