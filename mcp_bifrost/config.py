"""
Global configuration: `~/.config/bifrost/config.toml` (override: `BIFROST_CONFIG`).

    [vor]
    store = "local"            # "local" | "central"

    [central]
    url = "http://<tailscale-ip>:8797"   # http only for loopback/Tailscale; else https
    token_file = "~/.config/bifrost/central.token"
    viewer_token_file = "~/.config/bifrost/central-viewer.token"
    sync_interval = 60         # seconds

A missing file means the defaults (store local, nothing central). A file that
cannot be used is not an exception: `load()` returns the defaults with `error`
set, so the server still starts, Vör stays off, and `status` says why.

This module also holds `project_root()`, the one definition of "the project"
(BIFROST_ROOT, else the git toplevel, else the working directory) that the
server, Vör's consent file and the sync step all share.
"""

from __future__ import annotations

import ipaddress
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_PATH = Path("~/.config/bifrost/config.toml")
DEFAULT_TOKEN_FILE = "~/.config/bifrost/central.token"
DEFAULT_VIEWER_TOKEN_FILE = "~/.config/bifrost/central-viewer.token"
DEFAULT_SYNC_INTERVAL = 60
STORES = ("local", "central")


@dataclass(frozen=True)
class Config:
    path: Path
    store: str = "local"
    url: str | None = None
    token_file: Path = field(
        default_factory=lambda: Path(DEFAULT_TOKEN_FILE).expanduser())
    viewer_token_file: Path = field(
        default_factory=lambda: Path(DEFAULT_VIEWER_TOKEN_FILE).expanduser())
    sync_interval: int = DEFAULT_SYNC_INTERVAL
    error: str | None = None

    @property
    def central(self) -> bool:
        return self.store == "central" and self.error is None

    @property
    def destination(self) -> str:
        return self.url if self.central and self.url else "local"


def config_path() -> Path:
    env = os.environ.get("BIFROST_CONFIG", "").strip()
    return Path(env).expanduser() if env else DEFAULT_PATH.expanduser()


_TAILSCALE = ipaddress.ip_network("100.64.0.0/10")


def _plain_http_ok(host: str) -> bool:
    """Hosts where the network underneath already protects a bearer token:
    loopback and Tailscale (WireGuard)."""
    if host == "localhost" or host.endswith(".ts.net"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip in _TAILSCALE


def url_problem(url) -> str | None:
    """Why `url` cannot be a collector URL, or None. `http://` is accepted
    only for loopback, Tailscale (100.64.0.0/10, `*.ts.net`); the collector
    has no TLS of its own, so anything else must be `https://`."""
    parsed = urlparse(url) if isinstance(url, str) else None
    try:
        host = parsed.hostname if parsed else None
    except ValueError:
        host = None
    if parsed is None or parsed.scheme not in ("http", "https") or not host:
        return "must be an http(s) URL"
    if parsed.scheme == "http" and not _plain_http_ok(host):
        return ("must use https:// (plain http:// is accepted only for "
                "loopback and Tailscale hosts: 127.0.0.0/8, ::1, localhost, "
                "100.64.0.0/10, *.ts.net)")
    return None


def _bad(path: Path, message: str) -> Config:
    return Config(path=path, error=f"{path}: {message}")


def _parse(path: Path, text: str) -> Config:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return _bad(path, f"not valid TOML ({e})")
    vor_t = data.get("vor", {})
    cen_t = data.get("central", {})
    if not isinstance(vor_t, dict) or not isinstance(cen_t, dict):
        return _bad(path, "[vor] and [central] must be tables")

    store = vor_t.get("store", "local")
    if store not in STORES:
        return _bad(path, f"[vor] store must be \"local\" or \"central\", "
                          f"got {store!r}")
    url = cen_t.get("url")
    if url is not None:
        problem = url_problem(url)
        if problem:
            return _bad(path, f"[central] url {problem}, got {url!r}")
        url = url.rstrip("/")
    if store == "central" and not url:
        return _bad(path, "[vor] store = \"central\" needs [central] url")
    interval = cen_t.get("sync_interval", DEFAULT_SYNC_INTERVAL)
    if (not isinstance(interval, int) or isinstance(interval, bool)
            or interval < 1):
        return _bad(path, f"[central] sync_interval must be a positive "
                          f"integer (seconds), got {interval!r}")
    files = {}
    for key, default in (("token_file", DEFAULT_TOKEN_FILE),
                         ("viewer_token_file", DEFAULT_VIEWER_TOKEN_FILE)):
        value = cen_t.get(key, default)
        if not isinstance(value, str) or not value:
            return _bad(path, f"[central] {key} must be a path string")
        files[key] = Path(value).expanduser()
    return Config(path=path, store=store, url=url, sync_interval=interval,
                  token_file=files["token_file"],
                  viewer_token_file=files["viewer_token_file"])


_cache: dict = {}


def load() -> Config:
    """The current configuration; re-read when the file changes."""
    path = config_path()
    try:
        st = path.stat()
    except FileNotFoundError:
        return Config(path=path)
    except OSError as e:
        return _bad(path, f"cannot be read ({e})")
    key = (str(path), st.st_mtime_ns, st.st_size)
    if _cache.get("key") == key:
        return _cache["cfg"]
    try:
        cfg = _parse(path, path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as e:
        cfg = _bad(path, f"cannot be read ({e})")
    _cache["key"], _cache["cfg"] = key, cfg
    return cfg


def read_token(path: Path) -> str | None:
    """The token in `path`, or None when the file is missing or empty."""
    try:
        token = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token or None


def project_root() -> Path:
    """
    The tree this server serves: `BIFROST_ROOT` if set, else the git
    repository containing the working directory, else the working directory.
    """
    configured = os.environ.get("BIFROST_ROOT", "").strip()
    if configured:
        return Path(configured).resolve()
    from .patcher import repo_root
    cwd = Path.cwd().resolve()
    return (repo_root(cwd / "_") or cwd).resolve()
