"""
MCP-Bifrost — an expensive model decides what to change; a cheap one types it.

This module exists only to hold the version. It is deliberately empty of
imports: `identity.py` and `log.py` both read `__version__`, and anything
imported here would be pulled in by every one of them, including the
read-only paths that must never drag in the worker or the network.

`__version__` is the canonical declaration. Four other places state the same
number — `pyproject.toml`, two entries in `server.json`, and `server.py`'s
`serverInfo` — and `tests/test_core.py::VersionConsistencyTest` fails if any
of them disagree. That test is why this is one number rather than five that
drift.
"""

__version__ = "0.2.0"
