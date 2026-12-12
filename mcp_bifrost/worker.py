"""
DeepSeek worker module for MCP-Bifrost.

Generalizes the proven DeepSeek client from calibratge/calibra.py into a
reusable worker class. Dependencies: stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from typing import Protocol


# ---------------------------------------------------------------- constants

API_URL_BASE = "https://api.deepseek.com"
MODEL_DEFAULT = "deepseek-chat"

SYSTEM_PROMPT = """You are a code transformation worker. You receive a JSON payload and return a JSON object. You never explain, never apologize, never add prose.

INPUT KEYS:
  lang       language of the code
  sym        the symbol being modified
  intent     the modification to perform
  ctx        signatures of related code, for reference only
  src        the exact code block to transform
  indent     the indentation that will be re-applied to your output; informational, do not reproduce it

OUTPUT KEYS (JSON object, nothing else):
  out       the complete transformed code block, raw, no markdown fences
  why       one short technical sentence
  diff_stat "+N/-M"

HARD RULES:
1. `out` replaces `src` verbatim in the source file. It must be a drop-in replacement.
2. Preserve the original indentation of every line exactly as given in `src`.
3. Change ONLY what `intent` asks. Touch nothing else.
4. Never add, remove, or rename anything outside the scope of `intent`.
5. Never wrap `out` in markdown code fences.
6. Keep the language and wording of existing comments; do not translate them.
7. The code in `src` has been normalised to zero indentation. Return `out` at zero indentation too. Do not add leading whitespace to the outermost lines.
8. An EMPTY `src` means you are AUTHORING new code, not transforming it. `out` must then be the complete new code, written from `intent` and any exemplar in `ctx`. Never return an empty `out` — there is nothing to leave unchanged."""

# For describe_symbol / summarise_file: the worker reads, never writes. The
# transform prompt's hard rules ("out is a drop-in replacement", "preserve
# indentation") are actively wrong instructions for a question-answering
# call, so this is a separate prompt rather than a repurposed `intent`.
QUERY_SYSTEM_PROMPT = """You are a code-reading assistant, not a code editor. You receive a JSON payload describing one piece of code and a question about it. You answer in JSON, nothing else.

INPUT KEYS:
  lang     language of the code
  sym      the symbol or file being described
  intent   the question to answer
  ctx      optional extra context, for reference only
  src      the code to read

OUTPUT KEYS (JSON object, nothing else):
  out   your answer, in plain prose. As short as accurately answers `intent`.
  why   unused, leave empty

HARD RULES:
1. Answer only `intent`. Do not rewrite, restate, or reproduce `src` wholesale.
2. `out` is prose, not code — no markdown fences, no code blocks.
3. Be exact and concrete. Say so if you are not sure, rather than guessing."""

# For the semantic-review gate: a second, independent call that never saw the
# first call's reasoning, asked one narrow question. A regex (gates.py,
# check_substance) cannot tell a dropped `if` branch from a refactor; this
# asks a model instead, and only about removal — never style, naming, or
# whether the change was otherwise a good idea.
REVIEW_SYSTEM_PROMPT = """You are a code reviewer checking ONE thing: whether a rewritten block silently dropped logic that the instruction never asked to remove. You answer in JSON, nothing else.

INPUT KEYS:
  lang     language of the code
  sym      the symbol being checked
  intent   the instruction given to whoever produced `after`
  before   the code before the change
  after    the code after the change

OUTPUT KEYS (JSON object, nothing else):
  verdict  "pass" if nothing was lost beyond what `intent` asked for, "fail" otherwise
  why      one short sentence: what is missing if it fails, or why it passes

HARD RULES:
1. Judge only removed or lost logic — a dropped branch, a removed call, a simplified try/catch. Not style, naming, formatting, or additions.
2. If `intent` explicitly asks to remove something, that removal is expected and is not a failure.
3. When genuinely unsure, answer "pass" — this check exists to catch clear, unrequested loss, not to second-guess every diff."""

# Selects the system prompt and the JSON key the answer travels in. Keyed by
# payload["mode"]; absent or unrecognised falls back to "transform", so every
# existing caller that never set `mode` is unaffected.
_MODES: dict[str, tuple[str, str]] = {
    "transform": (SYSTEM_PROMPT, "out"),
    "query": (QUERY_SYSTEM_PROMPT, "out"),
    "review": (REVIEW_SYSTEM_PROMPT, "verdict"),
}


def system_prompt_for(mode: str) -> str:
    """
    The exact system prompt text a given `mode` sends — the same lookup
    `run()` does internally, exposed for callers (Vör, mcp_bifrost/vor.py)
    that need to record what was actually sent without duplicating
    `_MODES`' own mapping. Unrecognised modes fall back to "transform",
    matching `run()`'s own fallback exactly.
    """
    return _MODES.get(mode, _MODES["transform"])[0]


def prompt_version(system_prompt: str) -> str:
    """
    A short, stable fingerprint of the exact prompt text a call used.

    Derived rather than hand-maintained: a version number only someone
    remembers to bump goes stale the first time it is forgotten, and this
    project's whole point is not depending on that kind of discipline. Any
    edit to a prompt constant changes its hash, so the log always reflects
    what was actually sent — which is what makes "did tightening rule 7
    help?" answerable from `calibratge/registre.py` instead of from memory.
    """
    return hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()[:8]


# ---------------------------------------------------------------- helpers

def strip_fences(text: str) -> str:
    """Strip markdown fences if the worker added them despite instructions."""
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()
        # The closing fence goes only if the opening one did. Removing one
        # and not the other left an unrecognised tag — ```ruby, say — with
        # its opening fence still in the code and its closing fence gone,
        # which is a worse block than the one that arrived.
        if lines[0].lstrip("`").strip() in ("", "php", "python", "py", "js", "jsx", "javascript", "mjs", "java"):
            lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
        return "\n".join(lines)
    return text


# ---------------------------------------------------------------- result type

@dataclass
class WorkerResult:
    """Result of a worker run."""
    ok: bool                  # whether the run succeeded
    out: str | None           # transformed code block, fences already stripped
    why: str | None           # why explanation from response
    diff_stat: str | None     # diff statistics from response
    error: str | None         # error message if something went wrong
    ms: int                   # elapsed time in milliseconds
    tokens_in: int | None     # prompt tokens consumed
    tokens_out: int | None    # completion tokens produced
    cache_hit: int | None     # cache hit tokens
    request_bytes: int        # length of JSON payload sent, utf-8 bytes
    response_bytes: int       # length of JSON response received, utf-8 bytes
    # Fingerprint of the system prompt this call actually used. Optional and
    # last so every existing `WorkerResult(...)` construction — in worker.py
    # itself and across the test suite — keeps working unchanged; only
    # `run()` sets it for real, from `prompt_version()`.
    prompt_ver: str | None = None
    # The worker model identifier this call actually used (e.g.
    # "deepseek-chat"), for Vör (mcp_bifrost/vor.py) to attribute training
    # data to the model that produced it.
    model: str | None = None
    # Name of the configured entity (see mcp_bifrost/entities.py) that served
    # this call. Distinct from `model`: two entities may run the same model
    # identifier at different endpoints, so the entity name is what the
    # operational log records and what makes a fallback attributable after the
    # fact. Left None by a plain worker that was not built from an entity
    # configuration.
    entity: str | None = None
    # When `ok` is False, which kind of failure this was: "transport" for
    # anything where the endpoint did not return a usable HTTP response
    # (connection refused, timeout, an HTTP error status), or "content" for a
    # response that arrived intact but whose body was not the JSON object this
    # call asked for. None when `ok` is True. The distinction matters rather
    # than a single boolean: a pool only fails over on "transport", because a
    # "content" failure is the model being bad rather than the endpoint being
    # down, and silently retrying that on a stronger model would hide a quality
    # problem behind a larger bill.
    failure_kind: str | None = None
    # What Vör records, for the training-log spec. `raw` is the answer text
    # exactly as the API returned it (the `content` string, before parsing and
    # before fences are stripped) or, for a failed call, whatever body came
    # back. All None on a worker that does not set them; Vör then falls back
    # to `out`.
    raw: str | None = None
    finish_reason: str | None = None
    http_status: int | None = None
    request_params: dict | None = None
    provider: str | None = None


# ---------------------------------------------------------------- protocol

class WorkerClient(Protocol):
    """Protocol for worker implementations."""
    def run(self, payload: dict) -> WorkerResult:
        """Execute a transformation task."""
        ...


# ---------------------------------------------------------------- worker

def _key_from_file() -> str | None:
    """
    Fall back to a key file when the environment does not carry the key.

    Without this, the server depends on whoever launched the client having
    exported the variable first — which works until the day they forget, and
    then the tool silently is not there. A missing MCP server does not
    announce itself; it just fails to appear in the list.

    Looked for, in order: $BIFROST_ENV_FILE, then `.bifrost.env` walking up
    from the working directory to the filesystem root. Accepts `KEY=value`
    or `export KEY=value`, quoted or not. Comments and blank lines ignored.
    """
    import pathlib

    candidates: list[pathlib.Path] = []
    explicit = os.environ.get("BIFROST_ENV_FILE")
    if explicit:
        candidates.append(pathlib.Path(explicit))
    here = pathlib.Path.cwd().resolve()
    candidates += [p / ".bifrost.env" for p in [here, *here.parents]]

    for path in candidates:
        try:
            if not path.is_file():
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:]
                key, _, value = line.partition("=")
                if key.strip() != "DEEPSEEK_API_KEY":
                    continue
                return value.strip().strip("'\"") or None
        except OSError:
            continue
    return None


class DeepSeekWorker:
    """DeepSeek-based code transformation worker."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        timeout: int = 180,
        base_url: str | None = None,
                entity: str | None = None,
    ):
        """Initialize the worker.

        Args:
            api_key: Worker API key. Falls back to BIFROST_WORKER_API_KEY,
                     then DEEPSEEK_API_KEY, then a `.bifrost.env` file.
            model: Model identifier. Falls back to BIFROST_WORKER_MODEL,
                   then "deepseek-chat".
            timeout: Request timeout in seconds (default: 180).
            base_url: OpenAI-compatible endpoint. Falls back to
                      BIFROST_WORKER_BASE_URL, then DeepSeek's.

        The endpoint is deliberately configurable. Nothing in the protocol is
        DeepSeek-specific — it is an OpenAI-compatible chat completion with a
        JSON response format — so Ollama, llama.cpp, LM Studio or vLLM serve
        equally well. A local endpoint is the only configuration in which the
        code being patched never leaves the machine.

        Local endpoints usually need no credential. When the base URL is not
        the default and no key is found, an empty one is sent rather than
        refusing to start: demanding a key that the server will ignore would
        block the exact setup this indirection exists to allow.

        Raises:
            RuntimeError: If a remote endpoint is configured with no key.
        """
        # A trailing slash is how half the local-endpoint documentation
        # writes it (`http://localhost:11434/v1/`), and concatenating gives
        # `//chat/completions`, which urllib sends verbatim and a good many
        # gateways answer with a 404.
        base_url = (base_url or os.environ.get("BIFROST_WORKER_BASE_URL")
                    or API_URL_BASE).rstrip("/")
        model = model or os.environ.get(
            "BIFROST_WORKER_MODEL") or MODEL_DEFAULT
        if api_key is None:
            api_key = (os.environ.get("BIFROST_WORKER_API_KEY")
                       or os.environ.get("DEEPSEEK_API_KEY")
                       or _key_from_file())
        if not api_key:
            if base_url != API_URL_BASE:
                api_key = ""      # local endpoint, credential not required
            else:
                raise RuntimeError(
                    "No worker API key found. Either export "
                    "DEEPSEEK_API_KEY (or BIFROST_WORKER_API_KEY), or put it "
                    "in a `.bifrost.env` file at your project root as "
                    "DEEPSEEK_API_KEY=sk-... (chmod 600, and keep it out of "
                    "version control). For a local worker set "
                    "BIFROST_WORKER_BASE_URL instead — no key is then needed."
                )
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.base_url = base_url
        self.entity = entity

    def run(self, payload: dict) -> WorkerResult:
        """Execute a worker call.

        Args:
            payload: Dictionary with keys: lang, sym, intent, ctx, src, and
                     optionally indent. An optional `mode` key selects the
                     system prompt and the JSON key the answer travels in —
                     "transform" (default, unchanged), "query" for a
                     read-only describe/summarise call, or "review" for the
                     semantic-review gate. `mode` is consumed here and never
                     sent on the wire; the prompts above already say what
                     each mode's real keys mean.

        Returns:
            WorkerResult with the outcome, timing, and token usage.
        """
        # `_call` has many exits; what Vör needs about the exchange (raw
        # answer, status, finish reason, request parameters) is collected in
        # `meta` on the way and attached once, here, so no exit can forget it.
        meta: dict = {}
        res = self._call(payload, meta)
        return replace(res, **meta)

    def _call(self, payload: dict, meta: dict) -> WorkerResult:
        t0 = time.time()

        mode = payload.get("mode", "transform")
        system_prompt, output_key = _MODES.get(mode, _MODES["transform"])
        this_prompt_ver = prompt_version(system_prompt)
        wire_payload = {k: v for k, v in payload.items() if k != "mode"}

        # Prepare request body
        body_dict = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user",
                 "content": json.dumps(wire_payload, ensure_ascii=False)},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.0,
            "max_tokens": 4096,
        }
        body = json.dumps(body_dict).encode("utf-8")
        request_bytes = len(body)
        meta["request_params"] = {
            "temperature": body_dict["temperature"],
            "max_tokens": body_dict["max_tokens"],
            "response_format": body_dict["response_format"],
        }
        meta["provider"] = ("deepseek" if self.base_url == API_URL_BASE
                            else urllib.parse.urlsplit(self.base_url).netloc)

        # Make request
        url = f"{self.base_url}/chat/completions"
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                meta["http_status"] = resp.status
                response_data = resp.read()
                response_bytes = len(response_data)
                meta["raw"] = response_data.decode("utf-8", "replace")
                data = json.loads(response_data.decode("utf-8"))
        except urllib.error.HTTPError as e:
            # HTTPError is itself a response object: reading it without
            # closing it leaks the socket, once per failed call.
            meta["http_status"] = e.code
            with e:
                full_body = e.read().decode("utf-8", "replace")
                meta["raw"] = full_body
                error_body = full_body[:400]
            ms = int((time.time() - t0) * 1000)
            return WorkerResult(
                ok=False,
                out=None,
                why=None,
                diff_stat=None,
                error=f"HTTP {e.code}: {error_body}",
                ms=ms,
                tokens_in=None,
                tokens_out=None,
                cache_hit=None,
                request_bytes=request_bytes,
                response_bytes=0,
                prompt_ver=this_prompt_ver,
                model=self.model,
                entity=self.entity,
                failure_kind="transport",
            )
        except Exception as e:  # noqa: BLE001
            ms = int((time.time() - t0) * 1000)
            return WorkerResult(
                ok=False,
                out=None,
                why=None,
                diff_stat=None,
                error=repr(e),
                ms=ms,
                tokens_in=None,
                tokens_out=None,
                cache_hit=None,
                request_bytes=request_bytes,
                response_bytes=0,
                prompt_ver=this_prompt_ver,
                model=self.model,
                entity=self.entity,
                failure_kind="transport",
            )

        ms = int((time.time() - t0) * 1000)

        # Extract usage info
        # `"usage": null` is a body some compatible servers send; `.get`
        # with a default only covers the key being absent.
        usage = (data.get("usage") if isinstance(data, dict) else None) or {}
        if not isinstance(usage, dict):
            usage = {}
        tokens_in = usage.get("prompt_tokens")
        tokens_out = usage.get("completion_tokens")
        cache_hit = usage.get("prompt_cache_hit_tokens")

        # Parse response content
        finish_reason = None
        try:
            choice = data["choices"][0]
            finish_reason = choice.get("finish_reason")
            meta["finish_reason"] = finish_reason
            content = choice["message"]["content"]
            # The exact answer string, before anything parses or strips it.
            meta["raw"] = content if isinstance(content, str) else meta.get("raw")
            if finish_reason == "length":
                # Cut off at max_tokens: what arrived is a prefix of an
                # answer, and a prefix that happens to parse is not one.
                return WorkerResult(
                    ok=False, out=None, why=None, diff_stat=None,
                    error="worker output truncated (finish_reason=length): "
                          "the answer hit max_tokens",
                    ms=ms, tokens_in=tokens_in, tokens_out=tokens_out,
                    cache_hit=cache_hit, request_bytes=request_bytes,
                    response_bytes=response_bytes,
                    prompt_ver=this_prompt_ver, model=self.model,
                    entity=self.entity, failure_kind="content",
                )
            response_json = json.loads(content)
        except Exception as e:  # noqa: BLE001
            return WorkerResult(
                ok=False,
                out=None,
                why=None,
                diff_stat=None,
                error=f"response not parseable: {e!r}",
                ms=ms,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cache_hit=cache_hit,
                request_bytes=request_bytes,
                response_bytes=response_bytes,
                prompt_ver=this_prompt_ver,
                model=self.model,
                entity=self.entity,
                failure_kind="content",
            )

        # Validate response structure
        if not isinstance(response_json, dict) or output_key not in response_json:
            return WorkerResult(
                ok=False,
                out=None,
                why=None,
                diff_stat=None,
                error=f"response missing {output_key!r} key or not a dict",
                ms=ms,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cache_hit=cache_hit,
                request_bytes=request_bytes,
                response_bytes=response_bytes,
                prompt_ver=this_prompt_ver,
                model=self.model,
                entity=self.entity,
                failure_kind="content",
            )

        # Extract output
        out_raw = response_json[output_key]
        if not isinstance(out_raw, str):
            return WorkerResult(
                ok=False,
                out=None,
                why=None,
                diff_stat=None,
                error=f"`{output_key}` is not a string but {type(out_raw).__name__}",
                ms=ms,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cache_hit=cache_hit,
                request_bytes=request_bytes,
                response_bytes=response_bytes,
                prompt_ver=this_prompt_ver,
                model=self.model,
                entity=self.entity,
                failure_kind="content",
            )

        # `strip_fences` targets code fences; a query/review answer is prose
        # and is never expected to carry one, but stripping is harmless if a
        # model adds one anyway.
        out = strip_fences(out_raw)
        why = response_json.get("why")
        diff_stat = response_json.get("diff_stat")

        # These land in the patch log, where a non-string cannot be bound; a
        # write whose log row fails is a write nobody can trace or undo.
        for field_name, value in (("why", why), ("diff_stat", diff_stat)):
            if value is not None and not isinstance(value, str):
                return WorkerResult(
                    ok=False,
                    out=None,
                    why=None,
                    diff_stat=None,
                    error=f"`{field_name}` is not a string but "
                          f"{type(value).__name__}",
                    ms=ms,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cache_hit=cache_hit,
                    request_bytes=request_bytes,
                    response_bytes=response_bytes,
                    prompt_ver=this_prompt_ver,
                    model=self.model,
                    entity=self.entity,
                    failure_kind="content",
                )

        return WorkerResult(
            ok=True,
            out=out,
            why=why,
            diff_stat=diff_stat,
            error=None,
            ms=ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cache_hit=cache_hit,
            request_bytes=request_bytes,
            response_bytes=response_bytes,
            prompt_ver=this_prompt_ver,
            model=self.model,
            entity=self.entity,
        )
