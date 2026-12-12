"""Shared helpers for tests that need Vör switched on."""

from pathlib import Path

from mcp_bifrost import vor


def grant(path: Path | None = None, *, store: str = "local",
          url: str | None = None, project: str = "test-project") -> dict:
    """Write a valid consent file (default: where the suite's sandbox looks)."""
    return vor.write_consent(Path(path or vor.CONSENT_PATH), project=project,
                             store=store, central_url=url,
                             explanation="test explanation")
