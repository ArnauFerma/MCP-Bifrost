#!/usr/bin/env python3
"""
mcp-bifrost-worker — the command-line control surface for the worker roster.

This reads and edits the entity configuration file; it never talks to a
model and never starts a server. Like `mcp-bifrost-status`, it never
constructs a `WorkerClient` — that would demand an API key just to print
what is configured. It reports whether a key *variable* is set, never the
key's value.

The configuration file is the single source of truth. This command is one
way to edit it; a text editor is another; a future web panel would be a
third. All three edit the same file, which is what keeps the project's
standing rule — one place to flip a switch, no second place to remember —
intact. (See `vor.py`'s docstring, which states that rule for its own
marker file.)
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost import entities  # noqa: E402


def _default_config_path() -> Path:
    return Path(os.environ.get("BIFROST_ENTITIES", ".bifrost/entities.toml"))


def _resolve_config_path(explicit: str | None) -> Path:
    """
    Precedence: an explicit `--config` argument → `$BIFROST_ENTITIES` →
    walking upward from the current directory looking for
    `.bifrost/entities.toml`. The upward walk is what lets `! mcp-bifrost-worker`
    work from inside a subdirectory of the project without first `cd`-ing
    to its root; the explicit argument is what lets `ssh host mcp-bifrost-worker
    --config /srv/some-project/entities.toml` work with no `cd` at all.
    """
    if explicit:
        return Path(explicit).expanduser().resolve()

    env_path = os.environ.get("BIFROST_ENTITIES")
    if env_path:
        return Path(env_path).expanduser().resolve()

    rel = Path(".bifrost/entities.toml")
    here = Path.cwd()
    for directory in (here, *here.parents):
        candidate = directory / rel
        if candidate.is_file():
            return candidate
    return here / rel  # doesn't exist — caller reports this clearly


def _dump(config: entities.EntityConfig) -> str:
    """
    Serialise an `EntityConfig` back to TOML by hand. Only the small,
    closed set of value types this schema uses is supported: string,
    integer, boolean, and a list of strings. A hand-edited file's comments
    and formatting do not survive a write from this command, which is why
    `enable`/`disable`/`use` re-serialise from the parsed config rather
    than trying to patch text in place. `name` is deliberately not
    serialised because the table header already carries it.
    """
    lines: list[str] = []
    for name, ent in config.entities.items():
        lines.append(f"[entities.{name}]")
        lines.append(f"base_url = {_toml_str(ent.base_url)}")
        lines.append(f"model = {_toml_str(ent.model)}")
        if ent.api_key_env is not None:
            lines.append(f"api_key_env = {_toml_str(ent.api_key_env)}")
        if ent.timeout != 180:
            lines.append(f"timeout = {ent.timeout}")
        lines.append(f"enabled = {str(ent.enabled).lower()}")
        lines.append("")
    lines.append("[roles]")
    for role, names in config.roles.items():
        lines.append(f"{role} = [" + ", ".join(_toml_str(n) for n in names) + "]")
    return "\n".join(lines).rstrip() + "\n"


def _toml_str(s: str) -> str:
    return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _write_config(path: Path, config: entities.EntityConfig) -> None:
    """
    Write the config to `path`, then re-read it with `entities.load()` to
    confirm it still parses. If it does not, restore the previous contents
    and report the failure — never leave the user with a configuration
    file this command has broken.
    """
    previous = path.read_text(encoding="utf-8") if path.exists() else None
    path.write_text(_dump(config), encoding="utf-8")
    try:
        entities.load(path)
    except Exception as exc:
        if previous is not None:
            path.write_text(previous, encoding="utf-8")
        else:
            path.unlink(missing_ok=True)
        raise RuntimeError(f"refusing to leave a broken config; restored previous contents: {exc}") from exc


def _cmd_list(args: argparse.Namespace, config_path: Path) -> int:
    effective = entities.resolve(path=config_path)
    print("Effective configuration:")
    print(effective.describe())
    if config_path.is_file():
        if entities.env_override_active():
            env_vars = [v for v in entities.ENV_OVERRIDE_VARS if os.environ.get(v)]
            if len(env_vars) == 1:
                warning = f"warning: environment variable {env_vars[0]} is shadowing {config_path}; that file is being ignored entirely."
            else:
                warning = f"warning: environment variables {', '.join(env_vars)} are shadowing {config_path}; that file is being ignored entirely."
            print(warning, file=sys.stderr)
            print("Ignored (shadowed by the environment):")
            print(entities.load(config_path).describe())
    else:
        print(f"no configuration file found at {config_path}; using environment. "
              f"Run `mcp-bifrost-worker init` to create one.")
    return 0


def _cmd_enable_disable(args: argparse.Namespace, config_path: Path, enable: bool) -> int:
    if not config_path.is_file():
        print(f"no configuration file at {config_path}", file=sys.stderr)
        return 1
    config = entities.load(config_path)
    if args.name not in config.entities:
        names = ", ".join(sorted(config.entities))
        print(f"unknown entity '{args.name}'; known entities: {names}", file=sys.stderr)
        return 1
    # Entity is frozen on purpose, so a change produces a new value rather than editing one in place, which is what stops a half-applied edit from ever being written.
    config.entities[args.name] = dataclasses.replace(config.entities[args.name], enabled=enable)
    try:
        _write_config(config_path, config)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _cmd_use(args: argparse.Namespace, config_path: Path) -> int:
    if not config_path.is_file():
        print(f"no configuration file at {config_path}", file=sys.stderr)
        return 1
    config = entities.load(config_path)
    if args.role not in entities.ROLES:
        print(f"unknown role '{args.role}'; known roles: {', '.join(entities.ROLES)}", file=sys.stderr)
        return 1
    for name in args.names:
        if name not in config.entities:
            names = ", ".join(sorted(config.entities))
            print(f"unknown entity '{name}'; known entities: {names}", file=sys.stderr)
            return 1
    config.roles[args.role] = list(args.names)
    try:
        _write_config(config_path, config)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _cmd_add(args: argparse.Namespace, config_path: Path) -> int:
    entity = entities.Entity(
        name=args.name,
        base_url=args.base_url,
        model=args.model,
        api_key_env=args.api_key_env,
        enabled=not args.disabled,
        timeout=args.timeout if args.timeout is not None else 180,
    )
    if not config_path.exists():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config = entities.EntityConfig(entities={args.name: entity}, roles={role: [args.name] for role in entities.ROLES}, source=config_path)
        try:
            _write_config(config_path, config)
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"created configuration file {config_path} with entity {args.name}")
        return 0
    try:
        config = entities.load(config_path)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    if args.name in config.entities:
        print(f"entity {args.name} already exists; choose a different name or edit the file", file=sys.stderr)
        return 1
    config.entities[args.name] = entity
    try:
        _write_config(config_path, config)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"added entity {args.name}")
    if not any(args.name in config.roles.get(role, []) for role in entities.ROLES):
        print(f"hint: entity {args.name} is not used by any role; run 'mcp-bifrost-worker use <role> {args.name}' to wire it in")
    return 0


def _cmd_init(args: argparse.Namespace, config_path: Path) -> int:
    if config_path.exists():
        print(f"refusing to overwrite existing configuration file: {config_path}", file=sys.stderr)
        return 1
    starter = (
        "# API keys are referenced by variable name only and never written into this file.\n"
        "\n"
        "[entities.deepseek]\n"
        "base_url = \"https://api.deepseek.com\"\n"
        "model = \"deepseek-chat\"\n"
        "api_key_env = \"DEEPSEEK_API_KEY\"\n"
        "enabled = true\n"
        "\n"
        "# [entities.local]\n"
        "# base_url = \"http://localhost:11434/v1\"\n"
        "# model = \"qwen2.5-coder:7b\"\n"
        "# enabled = true\n"
        "# A local endpoint needs no api_key_env at all because no credential is required.\n"
        "\n"
        "# The list is an ordered preference: the first enabled entity serves the call and later ones are tried only if an earlier one fails at the transport level.\n"
        "# review in particular should not be pointed at a weaker model than transform, because a reviewer weaker than the writer it reviews is a rubber stamp.\n"
        "[roles]\n"
        "transform = [\"deepseek\"]\n"
        "query = [\"deepseek\"]\n"
        "review = [\"deepseek\"]\n"
    )
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(starter, encoding="utf-8")
    try:
        entities.load(config_path)
    except Exception as exc:
        config_path.unlink(missing_ok=True)
        print(f"starter config failed to parse: {exc}", file=sys.stderr)
        return 1
    print(f"wrote starter configuration to {config_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="mcp-bifrost-worker",
        description="Read and edit the MCP-Bifrost entity configuration file. "
                    "Never talks to a model and never starts a server.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  mcp-bifrost-worker init
  mcp-bifrost-worker add qwen-local --base-url http://localhost:11434/v1 \\
      --model qwen2.5-coder:7b
  mcp-bifrost-worker add deepseek --base-url https://api.deepseek.com \\
      --model deepseek-chat --api-key-env DEEPSEEK_API_KEY
  mcp-bifrost-worker use transform qwen-local deepseek   # first that answers serves
  mcp-bifrost-worker disable qwen-local
  mcp-bifrost-worker list                                # what is actually in effect

roles: transform, query, review (an unset role falls back to transform).
BIFROST_WORKER_BASE_URL / BIFROST_WORKER_MODEL in the environment override
this file entirely; `list` says so.""")
    ap.add_argument("--config", default=None,
                    help="Path to the entity configuration file. Defaults to "
                         "$BIFROST_ENTITIES, or the nearest .bifrost/entities.toml "
                         "at or above the current directory.")
    sub = ap.add_subparsers(dest="command")

    p_add = sub.add_parser("add", help="Add an entity to the configuration.")
    p_add.add_argument("name")
    p_add.add_argument("--base-url", dest="base_url", required=True,
                       help="the OpenAI-compatible endpoint, e.g. http://localhost:11434/v1")
    p_add.add_argument("--model", required=True,
                       help="the model identifier the endpoint expects")
    p_add.add_argument("--api-key-env",
                       help="the NAME of the environment variable holding the key — never the key itself; omit for a local endpoint that needs no credential")
    p_add.add_argument("--timeout", type=int, default=180)
    p_add.add_argument("--disabled", action="store_true",
                       help="adding the entity but leaving it turned off")

    sub.add_parser("list", help="Print the current configuration (default).")

    p_enable = sub.add_parser("enable", help="Enable an entity.")
    p_enable.add_argument("name")

    p_disable = sub.add_parser("disable", help="Disable an entity.")
    p_disable.add_argument("name")

    p_use = sub.add_parser("use", help="Set the ordered preference list for a role.")
    p_use.add_argument("role")
    p_use.add_argument("names", nargs="+")

    sub.add_parser("init", help="Write a starter configuration file if none exists.")

    args = ap.parse_args(argv)
    config_path = _resolve_config_path(args.config)

    # The exception's own message is the whole diagnosis, so print it as-is
    # rather than wrapping it in a vaguer one; a traceback here would bury
    # a clear error in noise.
    try:
        if args.command is None or args.command == "list":
            return _cmd_list(args, config_path)
        elif args.command == "add":
            return _cmd_add(args, config_path)
        elif args.command == "enable":
            return _cmd_enable_disable(args, config_path, True)
        elif args.command == "disable":
            return _cmd_enable_disable(args, config_path, False)
        elif args.command == "use":
            return _cmd_use(args, config_path)
        elif args.command == "init":
            return _cmd_init(args, config_path)
        else:
            ap.error(f"unknown command: {args.command}")
            return 2
    except ValueError as exc:
        print(f"mcp-bifrost-worker: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
