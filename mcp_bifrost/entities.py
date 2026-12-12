"""
entities.py — the worker-entity roster and the pool that dispatches to it.

Until now one `DeepSeekWorker` was built from three environment variables at
a single call site, so exactly one model served every call. This module adds
named entities, an ordered preference list per role, and fallback.

The valuable part is not failover but ROLE ASSIGNMENT. `worker.py` has three
modes (transform, query, review) with genuinely different requirements — in
particular the semantic-review gate must not run on the same weak model as
the worker it is reviewing, or it degenerates into a rubber stamp. That was
not expressible before.

**Precedence rule, stated loudly:** if `BIFROST_WORKER_BASE_URL` or
`BIFROST_WORKER_MODEL` is set, the environment wins wholesale and the
configuration file is ignored entirely. This keeps every existing setup
working untouched and gives CI and one-off experiments an escape hatch.
`mcp-bifrost-worker` reports when the environment is shadowing a file,
because a silent override is exactly the failure class this project refuses
to ship.

API keys are referenced by environment-variable NAME only and never by
value, because a configuration file pleasant to edit is a configuration
file that eventually gets committed.

**Fallback rule and its justification:** a pool falls over to the next
entity only on a transport failure (`WorkerResult.failure_kind ==
"transport"`), never on a content failure. A content failure is the model
being bad, not the endpoint being down; retrying that on a stronger model
would hide a quality problem behind a larger bill, and the gates plus the
existing bounded retry already handle a bad response.

Every fallback is recorded on the result and surfaced once per process,
never swallowed, because the gates catch only the loud failure class and
quietly serving a batch from a weaker model changes the rate of the silent
one.
"""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # import only for annotations — see _build_worker
    from .worker import WorkerResult

ROLES = ("transform", "query", "review")
PROJECT_CONFIG = Path(".bifrost/entities.toml")
USER_CONFIG = Path.home() / ".config" / "mcp-bifrost" / "entities.toml"
ENV_OVERRIDE_VARS = ("BIFROST_WORKER_BASE_URL", "BIFROST_WORKER_MODEL")

# How many pool dispatches may pass before an entity's reachability is re-checked.
# Without a probe, every call made while a local endpoint is switched off pays that
# endpoint's full connect timeout before falling back, and the only way to avoid it
# was to edit the configuration; probing on every call would instead pay a round trip
# every time. Checking once at the start and then every tenth dispatch costs roughly
# a tenth of one round trip per call and lets a machine that comes back online be
# picked up again without restarting the server.
PROBE_INTERVAL = 10

# The probe's own timeout, deliberately much shorter than a worker call's.
# The probe only asks whether anything is listening, so waiting a worker-length
# timeout on it would reintroduce exactly the delay the probe exists to avoid.
PROBE_TIMEOUT_S = 5


@dataclass(frozen=True)
class Entity:
    name: str
    base_url: str
    model: str
    api_key_env: str | None = None
    timeout: int = 180
    enabled: bool = True

    def api_key(self) -> str | None:
        """
        Return the API key from the environment variable named by
        `api_key_env`, or None if that variable is unset or `api_key_env`
        is None. The key is read at call time rather than at load time so
        rotating it does not require reloading the configuration.

        If `api_key_env` is set but the environment variable is empty,
        fall back to the project's documented credential chain by
        delegating to `_key_from_file` (imported inside this method).
        Delegating rather than reimplementing the chain here is deliberate:
        a second copy that drifts from the first is the same class of bug.
        This matters because `DeepSeekWorker.__init__` resolves a key as
        `BIFROST_WORKER_API_KEY`, then `DEEPSEEK_API_KEY`, then a
        `.bifrost.env` file walked up from the working directory. The MCP
        server normally relies on that file. Without this fallback, a
        DeepSeek entity whose key lives only in `.bifrost.env` authenticates
        fine for real work but gets no key here — so `probe()` sends no
        Authorization header, receives HTTP 401, is recorded as `error`,
        and `WorkerPool.run` then skips it, silently routing every call to
        the fallback model while the primary was healthy.
        """
        if self.api_key_env is None:
            return None
        key = os.environ.get(self.api_key_env)
        if key:
            return key
        from .worker import _key_from_file
        return _key_from_file()


@dataclass
class EntityConfig:
    entities: dict[str, Entity]
    roles: dict[str, list[str]]
    source: Path | None

    def order_for(self, role: str) -> list[Entity]:
        """
        The enabled entities to try for a role, in preference order.
        Look up `roles[role]`; if that role is absent, fall back to
        `roles["transform"]`; if that is absent too, fall back to every
        entity in declaration order. Skip names not present in `entities`
        and skip disabled entities. An unknown or disabled name is skipped
        rather than raising, because a role list that mentions an entity
        someone has turned off should degrade to the rest of the list, not
        take the server down.
        """
        names = self.roles.get(role) or self.roles.get("transform")
        if names is None:
            names = list(self.entities.keys())
        result = []
        for name in names:
            ent = self.entities.get(name)
            if ent is not None and ent.enabled:
                result.append(ent)
        return result

    def describe(self) -> str:
        """
        A short multi-line human summary: where the configuration came
        from, each entity with its model and endpoint and whether it is
        enabled, and each role's resolved order. Never print a key or a
        key's value, only the variable name and whether that variable is
        currently set.
        """
        lines = []
        if self.source is None:
            lines.append("Configuration source: environment (no file)")
        else:
            lines.append(f"Configuration source: {self.source}")
        for name, ent in self.entities.items():
            state = "enabled" if ent.enabled else "disabled"
            key_state = "set" if ent.api_key_env and os.environ.get(ent.api_key_env) else "unset"
            lines.append(
                f"  {name}: model={ent.model}, base_url={ent.base_url}, "
                f"{state}, api_key_env={ent.api_key_env or '(none)'} ({key_state})"
            )
        for role in ROLES:
            order = self.order_for(role)
            names = [e.name for e in order]
            lines.append(f"  role {role}: {', '.join(names) if names else '(none)'}")
        return "\n".join(lines)


def config_path(start: Path | None = None) -> Path | None:
    """
    Resolution order: `$BIFROST_ENTITIES` if set (used verbatim, even if
    missing, so a typo is reported rather than silently falling through);
    else the nearest `.bifrost/entities.toml` walking upward from `start`
    or the current directory to the filesystem root; else `USER_CONFIG` if
    it exists; else None. Project-local beats user-global.
    """
    env_path = os.environ.get("BIFROST_ENTITIES")
    if env_path:
        return Path(env_path)
    start = start or Path.cwd()
    for parent in [start, *start.parents]:
        candidate = parent / PROJECT_CONFIG
        if candidate.is_file():
            return candidate
    if USER_CONFIG.is_file():
        return USER_CONFIG
    return None


def load(path: Path | None = None) -> EntityConfig:
    """
    Parse the TOML file. Shape is a table `[entities.<name>]` per entity
    carrying `base_url`, `model`, and optionally `api_key_env`, `timeout`,
    `enabled`; plus an optional `[roles]` table mapping a role name to an
    ordered list of entity names. Raise `ValueError` with a message naming
    the file and the specific problem for: an entity missing `base_url` or
    `model`, a role naming an entity that is not defined, and a role that
    is not one of `ROLES`. Also raise `ValueError` for an unknown top-level
    table (only `entities` and `roles` are valid) and for a file that
    declares no `[entities.<name>]` table. These are hard errors rather
    than warnings — a mistyped entity name in a role list silently changes
    which model writes the code, and a mistyped table name produces an
    empty roster that silently falls through to the environment, which is
    precisely the kind of invisible substitution this module exists to
    prevent.
    """
    path = path or config_path()
    if path is None:
        raise ValueError("No configuration file found")
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise ValueError(f"Cannot read {path}: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"Invalid TOML in {path}: {e}") from e

    for key in data:
        if key not in ("entities", "roles"):
            raise ValueError(f"{path}: unknown top-level table '{key}'; only 'entities' and 'roles' are valid")

    raw_entities = data.get("entities", {})
    if not raw_entities:
        raise ValueError(f"{path}: declares no '[entities.<name>]' table")

    entities = {}
    for name, raw in raw_entities.items():
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: entity '{name}' must be a table")
        base_url = raw.get("base_url")
        model = raw.get("model")
        if not base_url or not model:
            raise ValueError(f"{path}: entity '{name}' missing 'base_url' or 'model'")
        entities[name] = Entity(
            name=name,
            base_url=base_url,
            model=model,
            api_key_env=raw.get("api_key_env"),
            timeout=raw.get("timeout", 180),
            enabled=raw.get("enabled", True),
        )

    roles = {}
    raw_roles = data.get("roles", {})
    for role, names in raw_roles.items():
        if role not in ROLES:
            raise ValueError(f"{path}: role '{role}' is not one of {ROLES}")
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError(f"{path}: role '{role}' must be a list of entity names")
        for name in names:
            if name not in entities:
                raise ValueError(f"{path}: role '{role}' names undefined entity '{name}'")
        roles[role] = names

    return EntityConfig(entities=entities, roles=roles, source=path)


def from_env() -> EntityConfig:
    """
    Build a single synthetic entity named `"env"` from
    `BIFROST_WORKER_BASE_URL`, `BIFROST_WORKER_MODEL` and the existing
    key-variable chain, used for every role. `source` is None. This is
    exactly today's behaviour, expressed as a one-entity roster.

    `api_key_env` is deliberately None so that `_build_worker` passes
    `api_key=None` to `DeepSeekWorker`, which then runs its own existing
    resolution chain (`BIFROST_WORKER_API_KEY`, then `DEEPSEEK_API_KEY`,
    then a `.bifrost.env` file walked up from the working directory, then
    the empty string for a non-default endpoint). This module must not
    reimplement that chain — a second copy of credential resolution that
    drifts from the first is a silent substitution of exactly the kind
    this module exists to prevent, and delegating keeps one implementation.
    """
    from .worker import API_URL_BASE, MODEL_DEFAULT

    base_url = os.environ.get("BIFROST_WORKER_BASE_URL") or API_URL_BASE
    model = os.environ.get("BIFROST_WORKER_MODEL") or MODEL_DEFAULT
    api_key_env = None
    ent = Entity(name="env", base_url=base_url, model=model, api_key_env=api_key_env)
    return EntityConfig(
        entities={"env": ent},
        roles={role: ["env"] for role in ROLES},
        source=None,
    )


def env_override_active() -> bool:
    """
    True when any of `ENV_OVERRIDE_VARS` is set to a non-empty value.
    """
    return any(os.environ.get(var) for var in ENV_OVERRIDE_VARS)


def resolve(start: Path | None = None, path: Path | None = None) -> EntityConfig:
    """
    The single entry point: if `env_override_active()` return `from_env()`;
    else if `path` is not None and it exists as a file, `load(path)`;
    else if `config_path(start)` finds a file, `load()` it; else
    `from_env()`.

    `path` names an explicit configuration file. It is checked for existence
    rather than passed straight to `load()` so that a caller naming a file
    which does not exist yet (e.g. the CLI's own default before `init` has
    run) falls through to the environment, which is what the server would
    really use, rather than raising.
    """
    if env_override_active():
        return from_env()
    if path is not None and path.is_file():
        return load(path)
    path = config_path(start)
    if path is not None:
        return load(path)
    return from_env()


def probe(entity: Entity, timeout: int = PROBE_TIMEOUT_S) -> tuple[str, str | None, int]:
    """
    Probe whether anything is answering at this endpoint.

    Returns (state, detail, ms):
    - ("up", None, ms) when the endpoint returns an HTTP success.
    - ("error", f"HTTP {code}", ms) when it answers with an HTTP error status.
    - ("down", <short repr of the exception>, ms) for anything else.

    This deliberately does NOT send a completion, never spends worker tokens,
    and never proves the model can do the job. It answers reachability only,
    which is the thing that changes when a laptop is closed.
    """
    import time
    import urllib.error
    import urllib.request

    url = f"{entity.base_url}/models"
    headers = {}
    key = entity.api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"

    start = time.time()
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ms = int((time.time() - start) * 1000)
            return ("up", None, ms)
    except urllib.error.HTTPError as e:
        ms = int((time.time() - start) * 1000)
        return ("error", f"HTTP {e.code}", ms)
    except Exception as e:
        ms = int((time.time() - start) * 1000)
        detail = repr(e)[:200]
        return ("down", detail, ms)



def _build_worker(entity: Entity):
    """
    Build a `DeepSeekWorker` from an `Entity`. Imported lazily so that merely
    reading or validating an entity configuration never has to import
    `worker.py`, and in particular never triggers `DeepSeekWorker`'s
    credential resolution just to print what is configured — the same
    discipline `statuscli.py` follows, which deliberately never constructs a
    worker because that would demand an API key just to print a status line.
    Note that `api_key=entity.api_key()` is None whenever the entity declares
    no `api_key_env`, which is precisely what makes `DeepSeekWorker` fall
    through to its own resolution chain rather than being handed an empty
    credential.
    """
    from .worker import DeepSeekWorker
    return DeepSeekWorker(
        api_key=entity.api_key(),
        model=entity.model,
        base_url=entity.base_url,
        timeout=entity.timeout,
        entity=entity.name,
    )


class WorkerPool:
    """
    A pool of workers that dispatches to the configured entities for a
    role, with fallback on transport failure. Implements the `WorkerClient`
    protocol from `worker.py` (it only needs a `run(self, payload: dict) ->
    WorkerResult` method), which is what makes it a drop-in replacement at
    the single construction site in `server.py`; `engine.py` therefore
    needs no change to its ten-odd `self.worker.run(payload)` call sites.
    """

    def __init__(self, config: EntityConfig, factory=None, probe_interval: int = PROBE_INTERVAL, recorder=None):
        """
        `factory` builds a worker from an `Entity` and defaults to a
        module-level `_build_worker`. Injecting the factory is what lets
        tests drive the pool without a network. Cache built workers by
        entity name.

        `probe_interval` is how many dispatches may pass before an
        entity's reachability is re-checked; passing 0 disables probing
        entirely, which is what the tests that must not touch a network
        use. `recorder` is an object with a `record_health(entity=,
        state=, detail=, ms=)` method, normally the Engine's `PatchLog`;
        it is optional because a pool can be built before any log exists
        (`server.py` does exactly that), and because describing health is
        diagnostic and must never be required for the pool to work.
        """
        self.config = config
        self._factory = factory or _build_worker
        self._workers = {}
        self.demotions = []
        self._noticed = False
        self._warned_triples = set()
        self.probe_interval = probe_interval
        self.recorder = recorder
        self._calls = 0
        self._health = {}
        self._probe = probe

    def _worker_for(self, entity: Entity):
        if entity.name not in self._workers:
            self._workers[entity.name] = self._factory(entity)
        return self._workers[entity.name]

    def _refresh_health(self, candidates):
        """Probe stale candidates and record state transitions.

        Only entities that are stale candidates are probed; an entity not in the
        running for this role is never probed at all. An entry is stale when it
        has never been probed or when probe_interval dispatches have passed since
        the last probe. Only state transitions are recorded rather than every
        probe, so the health table answers "when did this endpoint go down and
        when did it come back" without noise or unbounded growth. Neither a probe
        failure nor a recording failure may propagate, because a pool that cannot
        probe must still be able to dispatch.
        """
        if self.probe_interval == 0:
            return
        for entity in candidates:
            entry = self._health.get(entity.name)
            if entry is None or self._calls - entry[1] >= self.probe_interval:
                try:
                    state, detail, ms = self._probe(entity)
                except Exception as exc:
                    state, detail, ms = "down", repr(exc), 0
                previous = entry[0] if entry else None
                self._health[entity.name] = (state, self._calls)
                if state != previous:
                    # Only transitions are recorded: the health table answers
                    # "when did this endpoint go down and when did it come back",
                    # and a row per probe would bury that in noise while making
                    # the table grow with traffic rather than with events.
                    if previous is None:
                        print(f"mcp-bifrost: {entity.name} is {state} at {entity.base_url}", file=sys.stderr)
                    else:
                        print(f"mcp-bifrost: {entity.name} changed from {previous} to {state} at {entity.base_url}", file=sys.stderr)
                    if self.recorder is not None:
                        try:
                            self.recorder.record_health(entity=entity.name, state=state, detail=detail, ms=ms)
                        except Exception:
                            pass

    def _health_state(self, entity) -> str | None:
        """Return the last recorded reachability state for an entity.

        Returns "up", "down", or "error", or None when the entity has never
        been probed. None is meaningful rather than an error: it occurs when
        probing is disabled entirely (probe_interval of 0), and callers must
        treat that as "assume live" so a pool with probing off behaves exactly
        as it did before probing existed.
        """
        entry = self._health.get(entity.name)
        if entry is None:
            return None
        return entry[0]

    def run(self, payload: dict) -> WorkerResult:
        """
        Take the role from `payload.get("mode", "transform")`, get
        `config.order_for(role)`, and try each entity in turn. Return the
        first result whose `ok` is True. On a result with `failure_kind ==
        "transport"`, record the demotion and continue to the next entity.
        On any other failure return that result immediately. If the list is
        empty raise `RuntimeError` naming the role. If every entity failed,
        return the LAST result, so the caller sees a real error rather than
        an invented one.

        Before dispatching, a stale entity's reachability is re-probed via
        `_refresh_health`. Entities probed down are skipped rather than
        waited on, but skipping is abandoned when it would leave nothing to
        try, so the pool still attempts the real call when everything looks
        down.
        """
        role = payload.get("mode", "transform")
        entities = self.config.order_for(role)
        if not entities:
            raise RuntimeError(f"No enabled entities for role '{role}'")
        self._calls += 1
        self._refresh_health(entities)
        live = [e for e in entities if self._health_state(e) not in ("down", "error")]
        if not live:
            # A probe is advisory, not authoritative. It checks a different
            # endpoint (/models) than the one that does the work, so a
            # gateway serving completions but not listings would otherwise
            # take the whole pool offline on the strength of a check that
            # proves nothing about the real path. When everything looks
            # down, attempt anyway and let the real call produce the real
            # error.
            live = entities
        for i, entity in enumerate(live):
            worker = self._worker_for(entity)
            result = worker.run(payload)
            if result.ok:
                return result
            if result.failure_kind == "transport" and i + 1 < len(live):
                next_entity = live[i + 1]
                self._record_demotion(role, entity.name, next_entity.name)
                continue
            # The i + 1 < len(live) condition above is what makes the
            # last entity's transport failure fall through to this return,
            # so "if every entity failed, return the last result" is
            # satisfied without a separate variable.
            return result

    def _record_demotion(self, role: str, from_entity: str, to_entity: str):
        triple = (role, from_entity, to_entity)
        self.demotions.append(triple)
        if triple not in self._warned_triples:
            self._warned_triples.add(triple)
            print(
                f"mcp-bifrost: role '{role}' fell back from '{from_entity}' "
                f"to '{to_entity}' after a transport failure",
                file=sys.stderr,
            )

    def notice(self) -> str | None:
        """
        A once-per-process banner, in the same spirit and shape as the
        exemplar's `warning_banner`, naming which role fell back from which
        entity to which, so the orchestrator hears that part of a batch was
        served by a different model than it thinks. Returns None when
        nothing has been demoted or when it has already been returned once.
        Repeating it on every response is exactly the shape `hooks.py`'s
        own reminder found gets habituated past after the first few
        repetitions (see that module's docstring).
        """
        if not self.demotions or self._noticed:
            return None
        self._noticed = True
        lines = ["⚠ mcp-bifrost: some calls fell back to a different model:"]
        for role, from_entity, to_entity in self.demotions:
            lines.append(f"  role '{role}': '{from_entity}' → '{to_entity}'")
        return "\n".join(lines) + "\n\n"
