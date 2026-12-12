"""
The engine: one patch, end to end.

This is where the pieces meet — adapter, worker, gates, patcher, log. The
MCP server above it is a thin shell; all the sequencing lives here so it can
be tested without a protocol in the way.
"""

from __future__ import annotations

import difflib
import functools
import hashlib
import inspect
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

from . import gates, heimdall
from .budget import Budget, BudgetExceeded
from .languages import (LanguageAdapter, Symbol, apply_indent, find_in,
                        normalise, strip_indent)
from .languages.php import PhpAdapter
from .languages.python import PythonAdapter
from .languages.javascript import JavaScriptAdapter
from .languages.java import JavaAdapter
from .log import PatchLog
from .patcher import (Applied, PatchError, apply_block, create, head_sha,
                      insert_at, read_blob, repo_root, revert, run_verify,
                      run_verify_full)
from .worker import WorkerClient, WorkerResult, system_prompt_for
from . import docgen, status as status_module, vcs, vor

ADAPTERS: dict[str, LanguageAdapter] = {}


def adapter_for(path: Path) -> LanguageAdapter:
    ext = path.suffix.lower()
    for a in ADAPTERS.values():
        if ext in a.extensions:
            return a
    raise ValueError(
        f"no adapter for {ext!r}. Supported: "
        + ", ".join(sorted(e for a in ADAPTERS.values() for e in a.extensions))
    )


ADAPTERS["php"] = PhpAdapter()
ADAPTERS["python"] = PythonAdapter()
ADAPTERS["javascript"] = JavaScriptAdapter()
ADAPTERS["java"] = JavaAdapter()


@dataclass(frozen=True)
class Outcome:
    ok: bool
    message: str
    patch_id: str | None = None
    diff_stat: str | None = None
    gate: str | None = None
    # The worker's own stated reason for a successful write (WorkerResult.why,
    # truncated). It is the worker's self-report, not a gate's verdict — every
    # gate has already passed by the time this is attached, so it informs
    # rather than authorises anything. See brainstorm/delegation-surface-2.md
    # §2.4.
    why: str | None = None

    def render(self) -> str:
        """
        What the orchestrator sees.

        Kept to one line on success. On failure it carries the reason and,
        where possible, what to do about it — an opaque ERROR would force the
        orchestrator to re-read the file, which is the cost this whole
        project exists to avoid.
        """
        if self.ok:
            # Patch outcomes carry a diff stat and want to stay one short
            # line. Reports and publish results ARE the message, so returning
            # a bare "OK" would throw away the only thing they produced.
            base = f"OK {self.diff_stat}" if self.diff_stat else \
                (f"OK {self.message}".strip() if self.message else "OK")
            # Labelled explicitly as the worker's own claim, never as this
            # tool's verdict — it is self-reported and no gate checks it.
            return f"{base} — worker: {self.why}" if self.why else base
        return f"ERROR [{self.gate or 'engine'}] {self.message}"


# What `Engine._vor_clean` returns for a value holding a secret it cannot mask.
_VOR_SKIP = object()


def _truncate(text: str, limit: int = 4000) -> str:
    """Cap verification output before it reaches the log or the caller."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [{len(text) - limit} more bytes truncated]"


# Gates whose rejection message names something a second attempt can act on
# — a line number, a count of symbols, a call name — so a retry hands it
# back as context instead of returning immediately. Not included, and never
# retried: "offsets" (our view of the file is stale, not the worker's
# output), "heimdall"/"heimdall-restore"/"budget" (a second generation
# cannot fix any of these), and "extraction" (our own bug, checked once
# before the retry loop even starts). See brainstorm/delegation-surface-2.md
# §2.2.
_RETRIABLE_GATES = {"syntax", "single_symbol", "substance", "symbol_set",
                    "case_set", "new_calls", "nonempty"}


def _inside_end_of(source: bytes, sym: Symbol) -> int:
    """
    The byte just after a container's last member, for a container that has
    none: immediately before its closing delimiter.

    PHP ends a class with `}`; Python ends it with a dedent and no character
    at all. Stepping back over trailing whitespace and one closing brace, if
    there is one, covers both without either adapter having to say so.
    """
    at = sym.end_byte
    while at > sym.start_byte and source[at - 1:at] in (b"}", b"\n", b" ", b"\t"):
        closing = source[at - 1:at] == b"}"
        at -= 1
        if closing:
            break
    return at


@dataclass
class _Screen:
    """What Heimdall decided about one outbound write-path payload."""
    src: str
    ctx: list
    intent: str            # the instruction as it is to be SENT
    vault: "heimdall.Vault | None"   # to restore the worker's output with
    findings: list         # blocking findings, or the overridden ones
    blocked: bool          # findings and no override: nothing may be sent
    override: str | None   # the log's trail for an override or a redaction


class Engine:
    def __init__(self, worker: WorkerClient, db_path: Path,
                 session: str | None = None,
                 size_limit: int = 150,
                 substance_gate: bool = False,
                 semantic_review: bool = False,
                 budget: Budget | None = None,
                 entropy_scan: bool = True,
                 redact_secrets: bool = True,
                 verify_retries: int = 2,
                 callee_gate: bool = False,
                 root: Path | None = None,
                 gitleaks: "heimdall.Gitleaks | None" = None,
                 gitleaks_off: str | None = None) -> None:
        self.worker = worker
        self.root = root
        self.log = PatchLog(db_path, session=session)
        self.size_limit = size_limit
        # When this Engine came up — the server holds exactly one for the
        # life of the stdio connection, so this is the process's own uptime,
        # which is what `status` reports it as.
        self._started = time.time()
        self.budget = budget or Budget()
        # The shapeless-secret check. Measured at 1 false positive in 1,291
        # real symbols; turn it off only for content where that rate is worse,
        # such as files carrying minified assets or long hashes.
        self.entropy_scan = entropy_scan
        # Redact rather than block where the secret is a self-contained token:
        # swap it for a placeholder, let the worker transform around it, put it
        # back before writing. Strictly better than refusing — provided every
        # placeholder comes back, which restore() enforces. Set False to go
        # back to blocking outright.
        self.redact_secrets = redact_secrets
        # Optional second pass over what is about to be sent (see
        # heimdall.Gitleaks). None here; the server builds it from
        # BIFROST_GITLEAKS, so library use and the test suite stay fast.
        self.gitleaks = gitleaks
        self.gitleaks_off = gitleaks_off  # why it is None, for `status`
        # Gate 3 is off by default: calibration never saw it fire, and a
        # coarse regex gate that rejects good patches is worse than one that
        # is not yet armed. Turn it on before bulk use. See gates.py.
        self.substance_gate = substance_gate
        # The semantic alternative to gate 3: a second, independent worker
        # call judging the same question check_substance can only guess at.
        # Off by default for the same reason and doubly so — it costs a
        # whole extra call per write. Both flags are independent; running
        # both is a stricter, more expensive posture, not a conflict.
        self.semantic_review = semantic_review
        # Bounded retry for `verify` (brainstorm/delegation-surface.md §5): when the
        # caller's own check fails, the command's own output is handed back to the
        # worker as extra context for up to this many more tries before the
        # rejection is returned. 0 disables retrying and keeps the original one-shot
        # behaviour.
        self.verify_retries = verify_retries
        # Gate 1, narrow (docs/architecture.md §5, brainstorm/
        # delegation-surface-2.md §3.2): does a call the block INTRODUCED
        # name something this file's own symbol map knows about. Off by
        # default like substance_gate — it fails closed on every inherited
        # method and every dynamic dispatch, and its false-positive rate on
        # real code has not been measured yet.
        self.callee_gate = callee_gate
        # Vör bookkeeping, all in memory and all empty while Vör is off: the
        # tool call in flight (set by `_tool_call`), the records whose gate
        # outcome is still to come (row id -> uid), and the last non-ok
        # attempt per (file, symbol, op), which is what a re-run is the child
        # of. A lock because the read-only batch tools call the worker from a
        # thread pool.
        self._vor_tool: tuple[str, dict | None] | None = None
        self._vor_pending: dict[int, dict] = {}
        self._vor_failed: dict[tuple, str] = {}
        self._vor_lock = threading.Lock()

    # ------------------------------------------------------------------

    def fix_symbol(self, file_path: str, symbol: str,
                   instruction: str, context: list[str] | None = None,
                   allow_secrets: bool = False,
                   verify: str | None = None) -> Outcome:
        path, refusal = self._scoped(file_path)
        if refusal:
            return refusal
        if not path.is_file():
            return Outcome(False, f"no such file: {path}", gate="input")

        adapter = adapter_for(path)
        try:
            syms = adapter.symbols(path)
            sym = find_in(syms, symbol, path)
        except Exception as e:  # noqa: BLE001
            return Outcome(False, str(e), gate="resolve")

        size = gates.check_size(sym.n_lines, self.size_limit)
        if not size:
            return Outcome(False, size.detail, gate=size.gate)

        return self._run(path, adapter, sym, instruction, context or [],
                         allow_secrets=allow_secrets, verify=verify, known_syms=syms)

    def fix_range(self, file_path: str, start_line: int, end_line: int,
                  instruction: str, context: list[str] | None = None,
                  allow_secrets: bool = False,
                  verify: str | None = None) -> Outcome:
        path, refusal = self._scoped(file_path)
        if refusal:
            return refusal
        if not path.is_file():
            return Outcome(False, f"no such file: {path}", gate="input")
        if start_line < 1 or end_line < start_line:
            return Outcome(False, f"bad range {start_line}-{end_line}",
                           gate="input")

        adapter = adapter_for(path)
        source = path.read_bytes()
        lines = source.split(b"\n")
        # Splitting on the newline leaves a phantom empty element after a
        # trailing one. It is not a line, and counting it told anyone who
        # overshot that the file had one more line than it has.
        n_lines = len(lines) - 1 if source.endswith(b"\n") else len(lines)
        if end_line > n_lines:
            return Outcome(False,
                           f"file has {n_lines} lines, asked for {end_line}",
                           gate="input")

        # Byte offset of the first byte of each line.
        starts, pos = [], 0
        for line in lines:
            starts.append(pos)
            pos += len(line) + 1

        # The range begins AFTER the first line's indentation, exactly as a
        # symbol does: `start_byte` for a method points at `public function`,
        # not at the whitespace before it. That is the invariant
        # `apply_indent` relies on — it pads every line but the first,
        # because the first one's padding is already in the file and putting
        # it back would double it. Starting at the beginning of the line
        # broke the round trip, so `normalise` gave up and the worker was
        # handed an indented block to reproduce by hand: the one thing
        # calibration showed it gets wrong.
        first = lines[start_line - 1]
        pad = b"" if not first.strip() else first[:len(first) - len(first.lstrip())]
        indent = pad.decode("utf-8", "replace")

        start = starts[start_line - 1] + len(pad)
        end = starts[end_line - 1] + len(lines[end_line - 1])

        size = gates.check_size(end_line - start_line + 1, self.size_limit)
        if not size:
            return Outcome(False, size.detail, gate=size.gate)

        pseudo = Symbol(
            name=f"L{start_line}-{end_line}", fqn=f"{path.name}:{start_line}-{end_line}",
            cls=None, start_byte=start, end_byte=end,
            start_line=start_line, end_line=end_line,
            n_lines=end_line - start_line + 1, indent=indent,
        )
        return self._run(path, adapter, pseudo, instruction, context or [],
                         op="fix_range", allow_secrets=allow_secrets,
                         verify=verify)

    # ---------------------------------------------------------- read-only
    #
    # The gate apparatus above exists to protect the file: check_offsets,
    # check_syntax, check_single_symbol, check_substance, check_symbol_set
    # all inspect something that is about to be written. A task that returns
    # information touches no file, so none of that applies — the worker
    # reads the code in cheap tokens and hands back a description; nothing
    # here can corrupt anything, because nothing here writes. Heimdall still
    # runs: the worker is still a third-party endpoint, and a question about
    # a file still sends that file's contents to it.

    def describe_symbol(self, file_path: str, symbol_name: str,
                        question: str | None = None,
                        allow_secrets: bool = False) -> Outcome:
        """
        What does one symbol do? Read in the worker's cheap tokens, answered
        in three lines the orchestrator never had to read the method for.
        """
        path, refusal = self._scoped(file_path)
        if refusal:
            return refusal
        if not path.is_file():
            return Outcome(False, f"no such file: {path}", gate="input")
        adapter = adapter_for(path)
        try:
            sym = adapter.find(path, symbol_name)
        except Exception as e:  # noqa: BLE001
            return Outcome(False, str(e), gate="resolve")

        code = sym.extract(path.read_bytes()).decode("utf-8", "replace")
        intent = question or (
            "Describe what this code does: its purpose, inputs, outputs, "
            "and any side effects or edge cases worth knowing before "
            "changing it. 3-6 sentences, prose only."
        )
        return self._query(path, adapter, sym.fqn, code, intent,
                           "describe_symbol", allow_secrets)

    def summarise_file(self, file_path: str, question: str | None = None,
                       allow_secrets: bool = False) -> Outcome:
        """
        What does a whole file do? The same trade as describe_symbol, at
        file scope: useful before deciding whether a file is even relevant,
        without spending the orchestrator's own context to find out.
        """
        path, refusal = self._scoped(file_path)
        if refusal:
            return refusal
        if not path.is_file():
            return Outcome(False, f"no such file: {path}", gate="input")
        adapter = adapter_for(path)
        code = path.read_bytes().decode("utf-8", "replace")
        intent = question or (
            "Summarise this file: its overall purpose, the main symbols it "
            "defines and what each does in one line, and how it fits into a "
            "larger codebase if that is inferable. Under 200 words, prose "
            "only."
        )
        return self._query(path, adapter, path.name, code, intent,
                           "summarise_file", allow_secrets)

    def summarise_files(self, file_paths: list[str], question: str | None = None,
                            max_parallel: int = 6,
                            allow_secrets: bool = False) -> Outcome:
            """
            summarise_file, fanned out across many files in parallel — the
            multi-file read-only tool it is safe to run unconditionally, unlike
            a symbol-level fan-out would be. summarise_file calls no adapter
            method at all (it reads bytes and sends them), so this costs zero
            subprocess spawns per file in every language, Java included, where
            an equivalent fan-out over describe_symbol/classify_symbols would
            not be free — see brainstorm/delegation-surface-2.md §2.3.

            Reuses classify_symbols' fan-out shape: worker calls run in
            parallel, there is nothing to write in series, and rejections are
            collected off the pool thread for the same reason (PatchLog's
            connection is single-threaded).
            """
            if not file_paths:
                return Outcome(False, "no files", gate="input")
            paths = []
            for p in file_paths:
                resolved, refusal = self._scoped(p)
                if refusal:
                    return refusal  # the whole call: nothing is read or sent
                paths.append(resolved)
            missing = [str(p) for p in paths if not p.is_file()]
            if missing:
                return Outcome(False, f"no such file(s): {', '.join(missing[:5])}",
                               gate="input")
            if not self.budget.can_afford(len(paths)):
                return Outcome(
                    False, f"summarising {len(paths)} files would exceed the "
                           f"call limit ({self.budget.summary()})", gate="budget")

            intent = question or (
                "Summarise this file: its overall purpose, the main symbols it "
                "defines and what each does in one line, and how it fits into a "
                "larger codebase if that is inferable. Under 200 words, prose "
                "only."
            )
            log_intent = self._log_intent(intent)

            def one(path: Path):
                try:
                    adapter = adapter_for(path)
                except ValueError as e:
                    return path, None, str(e), "input", str(e), 0
                code = path.read_bytes().decode("utf-8", "replace")
                src_len = len(code)
                code, findings, redacted_n, sent_intent = self._screen_read(
                    code, allow_secrets, intent)
                if findings and not allow_secrets:
                    self._vor_record_heimdall(adapter.name, "summarise_files",
                                              findings, "blocked")
                    return (path, None, heimdall.describe(findings), "heimdall",
                            "; ".join(str(f) for f in findings[:10]), src_len)
                self._vor_record_heimdall(
                    adapter.name, "summarise_files", findings,
                    "overridden" if findings else ("redacted" if redacted_n else "clean"))
                payload = {"lang": adapter.name, "sym": path.name,
                          "intent": sent_intent,
                          "ctx": [], "indent": "", "src": code, "mode": "query"}
                result = self.worker.run(payload)
                vor_id = self._vor_record(lang=adapter.name, op="summarise_files",
                                          mode="query", payload=payload, result=result,
                                          path=path)
                if not result.ok or result.out is None:
                    err = result.error or "worker failed"
                    self._vor_finish(vor_id, "error", "worker")
                    return path, result, err, "worker", err, src_len
                self._vor_finish(vor_id, "ok", None)
                return path, result, None, None, None, src_len

            answers: dict[Path, tuple] = {}
            errors: dict[Path, str] = {}
            rejected: list[tuple] = []
            with ThreadPoolExecutor(max_workers=max_parallel) as pool:
                for path, result, err, gate, rationale, src_len in pool.map(one, paths):
                    if err:
                        errors[path] = err
                        rejected.append((path, gate, rationale, result, src_len))
                    else:
                        answers[path] = (result, src_len)

            for path, gate, rationale, result, src_len in rejected:
                if result is not None:
                    self.budget.spend(result.tokens_in, result.tokens_out)
                self.log.record(
                    op="summarise_files", fitxer=str(path), instruccio=log_intent,
                    estat="rebutjat" if gate == "heimdall" else "error",
                    porta=gate, rationale=rationale,
                    src_b=src_len, out_b=0,
                    in_b=len(intent.encode("utf-8")), resp_b=0,
                    tin=result.tokens_in if result else None,
                    tout=result.tokens_out if result else None,
                    cache_hit=result.cache_hit if result else None,
                    ms=result.ms if result else None,
                    prompt_ver=result.prompt_ver if result else None,
                    entity=result.entity if result else None,
                )

            parts = []
            for path, (result, src_len) in answers.items():
                self.budget.spend(result.tokens_in, result.tokens_out)
                text = result.out.strip()
                self.log.record(
                    op="summarise_files", fitxer=str(path), instruccio=log_intent,
                    estat="ok", rationale=text, src_b=src_len,
                    out_b=len(text.encode("utf-8")),
                    in_b=len(intent.encode("utf-8")), resp_b=0,
                    tin=result.tokens_in, tout=result.tokens_out,
                    cache_hit=result.cache_hit, ms=result.ms,
                    prompt_ver=result.prompt_ver,
                    entity=result.entity,
                )
                parts.append(f"## {path.name}\n{text}")

            msg = "\n\n".join(parts) if parts else "no summaries produced"
            if errors:
                msg += (f"\n\n{len(errors)} file(s) could not be summarised — " +
                       "; ".join(f"{p.name}: {e}" for p, e in list(errors.items())[:3]))
            return Outcome(not errors, msg, gate=None if not errors else "summarise")


    def _screen_read(self, code: str, allow_secrets: bool,
                     intent: str | None = None
                     ) -> tuple[str, list, int, str | None]:
        """Heimdall for a read-only call: redact what can be redacted, block only what cannot. These two paths used to refuse on any finding at all, which made the lower-risk tools the stricter ones for identical input -- a secret _run would have swapped for a placeholder and put back made describe_symbol refuse outright. Same posture as _run now, minus the return leg: _run restores the secrets into the block it writes back, and there is nothing to write back here, so the vault is deliberately discarded rather than kept. Restoring a placeholder into a prose answer would move the credential into the orchestrator's context -- the one place this module exists to keep it out of -- so the answer keeps the placeholder, which reads correctly and is inert. The question the caller typed travels with the code and is screened by the same rules. Returns the text to send, the findings that still block (empty when everything was redactable), how many secrets were redacted, and the question to send."""
        if self.redact_secrets and not allow_secrets:
            red_src, _red_ctx, red_intent, vault, blocked = \
                heimdall.redact_payload_full(code, None, intent,
                                             entropy=self.entropy_scan,
                                             external=self.gitleaks)
            if not blocked:
                return red_src, [], len(vault), red_intent
            return code, blocked, 0, intent
        return (code, heimdall.scan_payload(
            code, None, entropy=self.entropy_scan, intent=intent,
            external=self.gitleaks), 0, intent)

    def _log_intent(self, text: str) -> str:
        """The instruction as it may be STORED (patch log): redactable secrets
        masked, and withheld outright if one remains that cannot be. What is
        sent to the worker is decided elsewhere; this is only about what is kept."""
        masked, unredactable = heimdall.mask(text, entropy=self.entropy_scan)
        if unredactable:
            return "[instruction withheld: it contains a secret that cannot be masked]"
        return masked

    def _screen_send(self, src: str, ctx: list[str], intent: str,
                     allow_secrets: bool) -> "_Screen":
        """
        The one Heimdall decision for a write-path send, shared by fix_symbol
        / fix_range (`_run`) and fix_symbols (`_prepare_batch`) so the two
        cannot drift apart again: redact what can be redacted (code, context
        and the typed instruction), block what cannot, or -- with
        `allow_secrets` -- scan, send in clear and say so in `override`.
        With `redact_secrets` off the scan still runs; only the substitution
        is skipped.
        """
        vault = None
        if self.redact_secrets and not allow_secrets:
            r_src, r_ctx, r_intent, v, findings = heimdall.redact_payload_full(
                src, ctx, intent, entropy=self.entropy_scan,
                external=self.gitleaks)
            if not findings:
                # Everything found was redactable: the worker gets
                # placeholders and the secrets never leave this process.
                src, ctx, intent, vault = r_src, r_ctx, r_intent, v
        else:
            findings = heimdall.scan_payload(src, ctx, entropy=self.entropy_scan,
                                             intent=intent,
                                             external=self.gitleaks)
        if findings and not allow_secrets:
            return _Screen(src, ctx, intent, None, findings, True, None)
        if findings:
            # Overridden. Worth a trail: someone decided this was safe.
            override = f"heimdall overridden ({len(findings)} findings)"
        elif vault:
            override = f"heimdall redacted {len(vault)} secret(s)"
        else:
            override = None
        return _Screen(src, ctx, intent, vault if vault else None, findings,
                       False, override)

    def _callee_check(self, adapter, original: bytes, new_block: bytes,
                      before_syms: list[str]) -> gates.GateResult:
        """Gate 1, narrow: a call the block INTRODUCED must name something this
        file's own symbol map knows (see gates.check_new_calls_exist). Shared
        by `_run` and the batch landing so neither can skip it."""
        known_names = {n.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
                       for n in before_syms}
        return gates.check_new_calls_exist(
            original, new_block, known_names, lang=adapter.name)

    def _scoped(self, file_path: "str | Path") -> "tuple[Path, Outcome | None]":
        """
        Resolve a path the caller supplied -- symlinks and `..` followed -- and
        refuse it unless it lies inside the project root this engine serves.
        Returns (resolved path, None) or (resolved path, a `scope` refusal).
        Every entry point calls this BEFORE reading, sending or creating
        anything, so an out-of-tree path costs nothing and discloses nothing.
        An engine built without a root (library use, tests) confines nothing.
        """
        path = Path(file_path).resolve()
        if self.root is None:
            return path, None
        root = Path(self.root).resolve()
        if path == root or root in path.parents:
            return path, None
        return path, Outcome(
            False,
            f"scope: {path} is outside the project root {root}. Nothing was "
            f"read, sent or written.", gate="scope")

    def _vor_heimdall_outcome(self, lang: str, op: str, screen: "_Screen") -> None:
        """Usage counters for what `_screen_send` did (never the secrets)."""
        if screen.findings:
            self._vor_record_heimdall(lang, op, screen.findings, "overridden")
        elif screen.vault:
            self.log.record_heimdall(lang=lang, op=op,
                                     findings_count=len(screen.vault),
                                     pattern_names=[], action="redacted")
        else:
            self._vor_record_heimdall(lang, op, [], "clean")

    def _query(self, path: Path, adapter, sym_label: str, code: str,
              intent: str, op: str, allow_secrets: bool) -> Outcome:
        """Shared body of describe_symbol/summarise_file: scan, ask, log."""
        code, findings, redacted_n, sent_intent = self._screen_read(
            code, allow_secrets, intent)
        intent = self._log_intent(intent)  # what is STORED; sent_intent is what is sent
        if findings and not allow_secrets:
            self.log.record(
                op=op, fitxer=str(path), simbol=sym_label, instruccio=intent,
                src_b=len(code.encode("utf-8")), in_b=len(intent.encode("utf-8")),
                resp_b=0, estat="rebutjat", porta="heimdall",
                rationale="; ".join(str(f) for f in findings[:10]),
            )
            self._vor_record_heimdall(adapter.name, op, findings, "blocked")
            return Outcome(False, heimdall.describe(findings), gate="heimdall")
        self._vor_record_heimdall(
            adapter.name, op, findings,
            "overridden" if findings else ("redacted" if redacted_n else "clean"))
        try:
            self.budget.check()
        except BudgetExceeded as e:
            return Outcome(False, str(e), gate="budget")

        payload = {"lang": adapter.name, "sym": sym_label, "intent": sent_intent,
                  "ctx": [], "indent": "", "src": code, "mode": "query"}
        result = self.worker.run(payload)
        self.budget.spend(result.tokens_in, result.tokens_out)
        vor_id = self._vor_record(lang=adapter.name, op=op, mode="query", payload=payload, result=result, path=path)

        common = dict(
            op=op, fitxer=str(path), simbol=sym_label, instruccio=intent,
            src_b=len(code.encode("utf-8")), in_b=len(intent.encode("utf-8")),
            resp_b=0, tin=result.tokens_in, tout=result.tokens_out,
            cache_hit=result.cache_hit, ms=result.ms,
            prompt_ver=result.prompt_ver,
            entity=result.entity,
            override=(f"heimdall overridden ({len(findings)} findings)"
                     if findings else
                     (f"heimdall redacted {redacted_n} secret(s)"
                      if redacted_n else None)),
        )
        if not result.ok or result.out is None:
            self.log.record(estat="error", porta="worker",
                            **{**common, "rationale": result.error})
            self._vor_finish(vor_id, "error", "worker")
            return Outcome(False, result.error or "worker failed", gate="worker")

        answer = result.out.strip()
        common["out_b"] = len(answer.encode("utf-8"))
        self.log.record(estat="ok", rationale=answer, **common)
        self._vor_finish(vor_id, "ok", None)
        return Outcome(True, answer)

    def classify_symbols(self, file_path: str, question: str,
                         symbol_names: list[str] | None = None,
                         max_parallel: int = 6,
                         allow_secrets: bool = False) -> Outcome:
        """
        Filter or classify across every symbol in a file by one question —
        "which of these methods touch the database?" `symbols()` enumerates
        the candidates for free (AST, no API cost); the worker judges each
        one in parallel, and the orchestrator receives a list of names
        having read none of the bodies. Reuses fix_symbols' fan-out: worker
        calls run in parallel, there is nothing to write in series.
        """
        path, refusal = self._scoped(file_path)
        if refusal:
            return refusal
        if not path.is_file():
            return Outcome(False, f"no such file: {path}", gate="input")
        adapter = adapter_for(path)
        try:
            all_syms = adapter.symbols(path)
        except Exception as e:  # noqa: BLE001
            return Outcome(False, str(e), gate="resolve")

        if symbol_names:
            wanted = set(symbol_names)
            syms = [s for s in all_syms
                   if s.name in wanted or s.fqn in wanted]
        else:
            # Leaf symbols only by default — "which of these 40 methods"
            # means the methods, not the class that contains them.
            syms = [s for s in all_syms if not s.is_container]
        if not syms:
            return Outcome(False, "no matching symbols to classify",
                           gate="input")
        if not self.budget.can_afford(len(syms)):
            return Outcome(
                False, f"classifying {len(syms)} symbols would exceed the "
                       f"call limit ({self.budget.summary()})", gate="budget")

        source = path.read_bytes()
        instruction = (
            f"Answer yes or no: does this code satisfy the following? "
            f"{question} Answer with exactly the word 'yes' or 'no' as the "
            f"first word of your answer, then a short reason."
        )

        def one(sym: Symbol):
            code = sym.extract(source).decode("utf-8", "replace")
            src_len = len(code)
            code, findings, redacted_n, sent_intent = self._screen_read(
                code, allow_secrets, instruction)
            if findings and not allow_secrets:
                self._vor_record_heimdall(adapter.name, "classify_symbols",
                                          findings, "blocked")
                # Pattern names and line numbers only, never the matched
                # text -- the same rule _run applies for the write path.
                return (sym.fqn, None, heimdall.describe(findings), "heimdall",
                        "; ".join(str(f) for f in findings[:10]), src_len)
            self._vor_record_heimdall(
                adapter.name, "classify_symbols", findings,
                "overridden" if findings else ("redacted" if redacted_n else "clean"))
            payload = {"lang": adapter.name, "sym": sym.fqn,
                      "intent": sent_intent, "ctx": [], "indent": "",
                      "src": code, "mode": "query"}
            result = self.worker.run(payload)
            vor_id = self._vor_record(lang=adapter.name, op="classify_symbols", mode="query", payload=payload, result=result, path=path)
            if not result.ok or result.out is None:
                err = result.error or "worker failed"
                self._vor_finish(vor_id, "error", "worker")
                return sym.fqn, result, err, "worker", err, src_len
            self._vor_finish(vor_id, "ok", None)
            return sym.fqn, result, None, None, None, src_len

        answers: dict[str, tuple[WorkerResult, int]] = {}
        errors: dict[str, str] = {}
        rejected: list[tuple] = []
        with ThreadPoolExecutor(max_workers=max_parallel) as pool:
            for fqn, result, err, gate, rationale, src_len in pool.map(one, syms):
                if err:
                    errors[fqn] = err
                    rejected.append((fqn, gate, rationale, result, src_len))
                else:
                    answers[fqn] = (result, src_len)

        # Logged here rather than inside one(): PatchLog's connection is
        # created on this thread and sqlite3 refuses cross-thread use, which
        # is also why budget.spend stays here. A rejection that never reaches
        # the log is a rejection status/registre.py cannot count.
        for fqn, gate, rationale, result, src_len in rejected:
            if result is not None:
                self.budget.spend(result.tokens_in, result.tokens_out)
            self.log.record(
                op="classify_symbols", fitxer=str(path), simbol=fqn,
                instruccio=self._log_intent(question),
                estat="rebutjat" if gate == "heimdall" else "error",
                porta=gate, rationale=rationale,
                src_b=src_len, out_b=0,
                in_b=len(instruction.encode("utf-8")), resp_b=0,
                tin=result.tokens_in if result else None,
                tout=result.tokens_out if result else None,
                cache_hit=result.cache_hit if result else None,
                ms=result.ms if result else None,
                prompt_ver=result.prompt_ver if result else None,
                entity=result.entity if result else None,
            )

        matches = []
        for fqn, (result, src_len) in answers.items():
            self.budget.spend(result.tokens_in, result.tokens_out)
            text = result.out.strip()
            self.log.record(
                op="classify_symbols", fitxer=str(path), simbol=fqn,
                instruccio=self._log_intent(question), estat="ok", rationale=text,
                src_b=src_len, out_b=len(text.encode("utf-8")),
                in_b=len(instruction.encode("utf-8")), resp_b=0,
                tin=result.tokens_in, tout=result.tokens_out,
                cache_hit=result.cache_hit, ms=result.ms,
                prompt_ver=result.prompt_ver,
                entity=result.entity,
            )
            if text.lower().startswith("yes"):
                matches.append(fqn)

        matches.sort()
        shown = ", ".join(matches[:20])
        msg = f"{len(matches)}/{len(syms)} match" + (f": {shown}" if shown else "")
        if len(matches) > 20:
            msg += f" (+{len(matches) - 20} more)"
        if errors:
            msg += (f". {len(errors)} could not be classified — " +
                   "; ".join(f"{k}: {v}" for k, v in list(errors.items())[:3]))
        return Outcome(not errors, msg, gate=None if not errors else "classify")

    def status(self, session_only: bool = False) -> Outcome:
        """
        What this server has actually done: calls, tokens spent, estimated
        orchestrator-context tokens saved, gate rejections, uptime. Reads
        the log this process already keeps — no worker call, no gate,
        nothing new written.

        `session_only` narrows the "all-time" block to this connection's own
        session instead of every session ever recorded in this log file —
        useful once the log has real history and the whole-file report gets
        long enough that it stops being the number you wanted.
        """
        rows = self.log.all_patches(
            session=self.log.session if session_only else None)
        # Health rows are NOT filtered by session_only: the point of the
        # section is "has this endpoint been reachable", which is a property
        # of the machine rather than of one connection, and narrowing it to
        # the current session would hide the outage that happened just before
        # this one started.
        try:
            health = self.log.health_rows()
        except sqlite3.OperationalError:
            # An older log is a normal thing to open and must still produce
            # its report rather than failing on a table it predates.
            health = []
        text = status_module.format_report(
            rows, session=self.log.session, started_at=self._started,
            budget=self.budget, worker=self.worker,
            session_only=session_only, db_path=self.log.db_path,
            health=health,
        )
        text += ("\n\nSecret scanning: "
                 + heimdall.describe_passes(self.gitleaks, self.gitleaks_off))
        text += "\n\n" + status_module.vor_section(
            Path(self.root) if self.root is not None else vor.project_root())
        return Outcome(True, text)

    # --------------------------------------------------------- generation

    def insert_symbol(self, file_path: str, anchor: str, position: str,
                      instruction: str, context: list[str] | None = None,
                      allow_secrets: bool = False,
                      verify: str | None = None) -> Outcome:
        """
        Add a new symbol next to an existing one.

        Anchoring to a symbol rather than a line number is what makes this
        usable in a batch: the anchor does not move when everything above it
        changes.
        """
        if position not in ("before", "after", "end_of_class", "end_of_file"):
            return Outcome(False, f"bad position {position!r}", gate="input")
        path, refusal = self._scoped(file_path)
        if refusal:
            return refusal
        if not path.is_file():
            return Outcome(False, f"no such file: {path}", gate="input")

        adapter = adapter_for(path)
        try:
            syms = adapter.symbols(path)
            anc = find_in(syms, anchor, path)
        except Exception as e:  # noqa: BLE001
            return Outcome(False, str(e), gate="resolve")

        source = path.read_bytes()
        before_syms = [s.fqn for s in syms]
        new_indent: str | None = None

        if position == "before":
            # Insert above the anchor's DOCBLOCK, not between the docblock and
            # the method it documents. Splicing in between detaches the two
            # and slips through every gate: the file still parses and the
            # symbol set is still correct, so only a human reading the diff
            # would notice the comment now describes the wrong function.
            head = anc.doc_start_byte if anc.doc_start_byte is not None \
                else anc.start_byte
            at = head - len(anc.indent)
        elif position == "after":
            at = anc.end_byte
        elif position == "end_of_class":
            # Two readings, and which one applies depends on what was
            # anchored. Against a member, "the end of the class" is the end
            # of that member's own container. Against the container itself —
            # the natural way to say "add a method to Foo", and only possible
            # since classes became addressable — it is the end of the anchor.
            container = anc.fqn if anc.is_container else anc.cls
            new_indent = None
            members = [s for s in adapter.symbols(path) if s.cls == container]
            if members:
                # Sit after the last member, which also supplies the
                # indentation its siblings use.
                last = max(members, key=lambda s: s.end_byte)
                at, anc = last.end_byte, last
                position = "after"
                new_indent = None
            elif anc.is_container:
                # An empty container: just inside its closing brace, or at
                # the end of the block for a language that has none. There is
                # no sibling to copy an indent from, so the unit is a guess,
                # and the only one available. The anchor itself is left
                # alone — gate 0 checks its bytes, and the worker is shown it
                # as a style reference.
                at = _inside_end_of(source, anc)
                new_indent = anc.indent + adapter.indent_unit
            else:
                at = anc.end_byte
                position = "after"
        else:
            at = len(source)

        # Only now: `end_of_class` re-anchors onto the container's last
        # member, and gate 0 checks the anchor's bytes. Reading them before
        # that compared one symbol's range against another's content and
        # reported the file as having changed underneath us.
        anchor_src = anc.extract(source)
        indent = new_indent if new_indent is not None else anc.indent

        payload = {
            "lang": adapter.name,
            "sym": f"new symbol {position} {anc.fqn}",
            "intent": instruction,
            "ctx": (context or []) + [
                "Neighbour for style reference, do not reproduce it:",
                strip_indent(anchor_src, anc.indent).decode("utf-8"),
            ],
            "indent": indent,
            "src": "",
        }
        return self._generate(path, adapter, payload, at, anc, anchor_src,
                              before_syms, instruction, context or [],
                              allow_secrets, position, indent, verify)

    def insert_case(self, file_path: str, after_case: str,
                    instruction: str, context: list[str] | None = None,
                    allow_secrets: bool = False,
                    verify: str | None = None) -> Outcome:
        """
        Add a branch to a `switch`.

        This exists because a router file's extension point is not a symbol.
        Anchoring to a neighbouring case label keeps it stable across a batch,
        the same way symbol anchoring does for methods.
        """
        path, refusal = self._scoped(file_path)
        if refusal:
            return refusal
        if not path.is_file():
            return Outcome(False, f"no such file: {path}", gate="input")
        adapter = adapter_for(path)
        if not hasattr(adapter, "find_case"):
            return Outcome(False, f"{adapter.name} has no switch addressing",
                           gate="input")
        try:
            anc = adapter.find_case(path, after_case)
        except Exception as e:  # noqa: BLE001
            return Outcome(False, str(e), gate="resolve")

        if anc.fallthrough:
            return Outcome(
                False,
                f"case {anc.label!r} falls through to the next branch — it has "
                f"no body of its own. Inserting after it would break the "
                f"chain, and the result would still parse. Anchor on the last "
                f"label of the group instead.",
                gate="resolve")

        source = path.read_bytes()
        anchor_src = anc.extract(source)
        before_cases = [c.label for c in adapter.cases(path)]

        payload = {
            "lang": adapter.name,
            "sym": f"new switch case after '{anc.label}'",
            "intent": instruction,
            "ctx": (context or []) + [
                "The neighbouring case, for shape. Do not reproduce it:",
                strip_indent(anchor_src, anc.indent).decode("utf-8"),
            ],
            "indent": anc.indent,
            "src": "",
        }
        return self._insert_case(path, adapter, payload, anc, anchor_src,
                                 before_cases, instruction, allow_secrets, verify)

    def _insert_case(self, path, adapter, payload, anc, anchor_src,
                     before_cases, instruction, allow_secrets,
                     verify: str | None = None) -> Outcome:
        base_ctx = list(payload["ctx"])
        attempt_context = base_ctx
        for attempt in range(self.verify_retries + 1):
            payload = {**payload, "ctx": attempt_context}
            findings = heimdall.scan_payload(
                "\n".join(attempt_context), None, entropy=self.entropy_scan,
                intent=instruction, external=self.gitleaks)
            if findings and not allow_secrets:
                return Outcome(False, heimdall.describe(findings), gate="heimdall")
            self._vor_record_heimdall(adapter.name, "insert_case", findings, "overridden" if findings else "clean")
            try:
                self.budget.check()
            except BudgetExceeded as e:
                return Outcome(False, str(e), gate="budget")

            result = self.worker.run(payload)
            self.budget.spend(result.tokens_in, result.tokens_out)
            vor_id = self._vor_record(lang=adapter.name, op="insert_case", mode="transform", payload=payload, result=result, path=path)

            common = dict(op="insert_case", fitxer=str(path), simbol=anc.label,
                          start_byte=anc.start_byte, end_byte=anc.end_byte,
                          instruccio=self._log_intent(instruction), src_b=0,
                          in_b=len(instruction.encode()), resp_b=10,
                          tin=result.tokens_in, tout=result.tokens_out,
                          cache_hit=result.cache_hit, ms=result.ms,
                          prompt_ver=result.prompt_ver,
                          entity=result.entity,
                          head_sha=head_sha(repo_root(path) or path.parent))
            if not result.ok or result.out is None:
                self.log.record(estat="error", porta="worker",
                                **{**common, "rationale": result.error})
                self._vor_finish(vor_id, "error", "worker")
                return Outcome(False, result.error or "worker failed", gate="worker")

            block = apply_indent(result.out.encode("utf-8"), anc.indent)
            block = b"\n\n" + anc.indent.encode() + block.lstrip()
            common["out_b"] = len(block)
            common["rationale"] = result.why

            def _reject(gate_result: gates.GateResult, *,
                       revert_blob: str | None = None) -> Outcome | None:
                nonlocal attempt_context
                if revert_blob is not None:
                    revert(path, revert_blob)
                self.log.record(estat="rebutjat", porta=gate_result.gate, **common)
                self._vor_finish(vor_id, "rebutjat", gate_result.gate)
                if gate_result.gate in _RETRIABLE_GATES and attempt < self.verify_retries:
                    attempt_context = attempt_context + [
                        f"Attempt {attempt + 1} rejected ({gate_result.gate}): "
                        f"{gate_result.detail}",
                    ]
                    return None
                return Outcome(False, gate_result.detail, gate=gate_result.gate)

            try:
                applied = insert_at(path, anc.end_byte, block, anchor_src,
                                    anc.start_byte, anc.end_byte, adapter)
            except PatchError as e:
                # By this point `common` already carries the worker's own
                # rationale, so passing another one as a keyword was a TypeError
                # raised from inside the error handler: every patcher refusal —
                # "not inside a git repository" first among them — reached the
                # caller as an internal crash instead of its own message.
                self.log.record(estat="error", porta="patcher",
                                **{**common, "rationale": str(e)})
                self._vor_finish(vor_id, "error", "patcher")
                return Outcome(False, str(e), gate="patcher")
            if isinstance(applied, gates.GateResult):
                if applied.gate == "offsets":
                    self.log.record(estat="rebutjat", porta=applied.gate, **common)
                    self._vor_finish(vor_id, "rebutjat", applied.gate)
                    return Outcome(False, applied.detail, gate=applied.gate)
                outcome = _reject(applied)
                if outcome is None:
                    continue
                return outcome

            after_cases = [c.label for c in adapter.cases(path)]
            cset = gates.check_case_set(before_cases, after_cases, expected_new=1)
            if not cset:
                outcome = _reject(cset, revert_blob=applied.blob_before)
                if outcome is None:
                    continue
                return outcome

            if verify:
                passed, output = self._verify(vor_id, repo_root(path) or path.parent,
                                              verify)
                if not passed:
                    revert(path, applied.blob_before)
                    self.log.record(estat="rebutjat", porta="verify",
                                    **{**common, "rationale": _truncate(output)})
                    self._vor_finish(vor_id, "rebutjat", "verify")
                    if attempt < self.verify_retries:
                        attempt_context = attempt_context + [
                            f"Attempt {attempt + 1} failed verification "
                            f"({verify}). Fix what it reports, do not repeat "
                            f"the same mistake:",
                            _truncate(output),
                        ]
                        continue
                    return Outcome(False, _truncate(output) or
                                   "verification command failed", gate="verify")

            pid, failed = self._record_write(
                path, applied.blob_before, estat="ok",
                blob_abans=applied.blob_before, **common)
            if failed:
                self._vor_finish(vor_id, "rebutjat", "log")
                return failed
            self._vor_finish(vor_id, "ok", None, path=path, patch_id=pid,
                             blob_before=applied.blob_before)
            return Outcome(True, "case inserted", patch_id=pid,
                           diff_stat=applied.diff_stat,
                           why=_truncate(result.why, 160) if result.why else None)

    def create_file(self, file_path: str, instruction: str,
                    model_from: str | None = None,
                    allow_secrets: bool = False,
                    verify: str | None = None) -> Outcome:
        """
        Write a new file, optionally by analogy with an existing one.

        `model_from` is the strong form. Handing the worker a sibling as a
        structural exemplar means it does not invent architecture, it traces
        it — which turns its ignorance of the project from a weakness into an
        irrelevance. It does not need to know the conventions; it needs to
        copy them.

        A `verify` failure does not end the attempt outright: the command's
        own output is handed back as extra context for up to
        `self.verify_retries` more tries (brainstorm/delegation-surface.md
        §5) before the failure is returned to the caller.
        """
        path, refusal = self._scoped(file_path)
        if refusal:
            return refusal
        model = None
        if model_from:
            model, refusal = self._scoped(model_from)
            if refusal:
                return refusal
        absent = gates.check_absent(path.exists(), str(path))
        if not absent:
            return Outcome(False, absent.detail, gate=absent.gate)

        adapter = adapter_for(path)
        ctx: list[str] = []
        if model is not None:
            if not model.is_file():
                return Outcome(False, f"no such exemplar: {model}", gate="input")
            ctx = [
                f"Structural exemplar ({model.name}). Follow its shape, "
                f"naming, error handling and conventions exactly. Do not "
                f"copy its subject matter:",
                model.read_bytes().decode("utf-8"),
            ]

        for attempt in range(self.verify_retries + 1):
            payload = {"lang": adapter.name, "sym": path.name,
                       "intent": instruction, "ctx": ctx, "indent": "", "src": ""}

            findings = heimdall.scan_payload(
                "\n".join(ctx), None, entropy=self.entropy_scan,
                intent=instruction, external=self.gitleaks)
            if findings and not allow_secrets:
                return Outcome(False, heimdall.describe(findings), gate="heimdall")
            self._vor_record_heimdall(adapter.name, "create_file", findings, "overridden" if findings else "clean")
            try:
                self.budget.check()
            except BudgetExceeded as e:
                return Outcome(False, str(e), gate="budget")

            result = self.worker.run(payload)
            self.budget.spend(result.tokens_in, result.tokens_out)
            vor_id = self._vor_record(lang=adapter.name, op="create_file", mode="transform", payload=payload, result=result, path=path)
            common = dict(op="create_file", fitxer=str(path),
                          instruccio=self._log_intent(instruction),
                          src_b=0, in_b=len(instruction.encode()), resp_b=10,
                          tin=result.tokens_in, tout=result.tokens_out,
                          cache_hit=result.cache_hit, ms=result.ms,
                          prompt_ver=result.prompt_ver, entity=result.entity)
            if not result.ok or result.out is None:
                self.log.record(estat="error", porta="worker",
                                **{**common, "rationale": result.error})
                self._vor_finish(vor_id, "error", "worker")
                return Outcome(False, result.error or "worker failed", gate="worker")

            content = result.out.encode("utf-8")
            if not content.endswith(b"\n"):
                content += b"\n"
            common["out_b"] = len(content)
            common["rationale"] = result.why

            def _reject(gate_result: gates.GateResult) -> Outcome | None:
                """Same shape as _run's helper: nothing to revert here — a
                rejection at this point means the file was never written."""
                nonlocal ctx
                self.log.record(estat="rebutjat", porta=gate_result.gate, **common)
                self._vor_finish(vor_id, "rebutjat", gate_result.gate)
                if gate_result.gate in _RETRIABLE_GATES and attempt < self.verify_retries:
                    ctx = ctx + [
                        f"Attempt {attempt + 1} rejected ({gate_result.gate}): "
                        f"{gate_result.detail}",
                    ]
                    return None
                return Outcome(False, gate_result.detail, gate=gate_result.gate)

            empty = gates.check_nonempty(adapter, content)
            if not empty:
                outcome = _reject(empty)
                if outcome is None:
                    continue
                return outcome

            outcome = create(path, content, adapter)
            if isinstance(outcome, gates.GateResult):
                rejected = _reject(outcome)
                if rejected is None:
                    continue
                return rejected

            if verify:
                # Rollback for a creation is deletion — the same rule _undo()
                # already follows for a reverted create_file patch.
                passed, output = self._verify(vor_id, repo_root(path) or path.parent,
                                              verify)
                if not passed:
                    path.unlink(missing_ok=True)
                    self.log.record(estat="rebutjat", porta="verify",
                                    **{**common, "rationale": _truncate(output)})
                    self._vor_finish(vor_id, "rebutjat", "verify")
                    if attempt < self.verify_retries:
                        ctx = ctx + [
                            f"Attempt {attempt + 1} failed verification "
                            f"({verify}). Fix what it reports, do not repeat "
                            f"the same mistake:",
                            _truncate(output),
                        ]
                        continue
                    return Outcome(False, _truncate(output) or
                                   "verification command failed", gate="verify")

            pid, failed = self._record_write(path, None, estat="ok",
                                             blob_abans="", **common)
            if failed:
                self._vor_finish(vor_id, "rebutjat", "log")
                return failed
            self._vor_finish(vor_id, "ok", None, path=path, patch_id=pid,
                             blob_before="")
            return Outcome(True, "created", patch_id=pid,
                           diff_stat=outcome.diff_stat,
                           why=_truncate(result.why, 160) if result.why else None)

    def _generate(self, path, adapter, payload, at, anc, anchor_src,
                  before_syms, instruction, context, allow_secrets,
                  position: str = "after",
                  indent: str | None = None,
                  verify: str | None = None) -> Outcome:
        indent = anc.indent if indent is None else indent
        base_ctx = list(payload["ctx"])
        attempt_context = base_ctx
        for attempt in range(self.verify_retries + 1):
            payload = {**payload, "ctx": attempt_context}
            findings = heimdall.scan_payload(
                "\n".join(attempt_context), None, entropy=self.entropy_scan,
                intent=instruction, external=self.gitleaks)
            if findings and not allow_secrets:
                return Outcome(False, heimdall.describe(findings), gate="heimdall")
            self._vor_record_heimdall(adapter.name, "insert_symbol", findings,
                                      "overridden" if findings else "clean")
            try:
                self.budget.check()
            except BudgetExceeded as e:
                return Outcome(False, str(e), gate="budget")

            result = self.worker.run(payload)
            self.budget.spend(result.tokens_in, result.tokens_out)
            vor_id = self._vor_record(lang=adapter.name, op="insert_symbol", mode="transform", payload=payload, result=result, path=path)

            common = dict(op="insert_symbol", fitxer=str(path), simbol=anc.fqn,
                          instruccio=self._log_intent(instruction), src_b=0,
                          in_b=len(instruction.encode()), resp_b=10,
                          tin=result.tokens_in, tout=result.tokens_out,
                          cache_hit=result.cache_hit, ms=result.ms,
                          prompt_ver=result.prompt_ver,
                          entity=result.entity,
                          head_sha=head_sha(repo_root(path) or path.parent))
            if not result.ok or result.out is None:
                self.log.record(estat="error", porta="worker",
                                **{**common, "rationale": result.error})
                self._vor_finish(vor_id, "error", "worker")
                return Outcome(False, result.error or "worker failed", gate="worker")

            block = apply_indent(result.out.encode("utf-8"), indent)

            # Sit the new symbol on its own lines, indented like its neighbour,
            # with the gap its language expects. One newline on each side was the
            # same for every language and every nesting level, so a new top-level
            # class arrived welded to the line above it.
            #
            # The gap is measured against what is already at the seam, not added
            # blindly: `end_of_file` sits just past a newline, `after` sits at the
            # end of a line's text, and a fixed count gives one of them a blank
            # line too many.
            current = path.read_bytes()
            at_line_start = at == 0 or current[at - 1:at] == b"\n"
            n = adapter.blank_lines(indent)

            # A bounded look back: whitespace runs before an insertion point are
            # a line break and an indent, never hundreds of bytes.
            head = current[max(0, at - 256):at].rstrip()
            if head.endswith(b"{") or head.endswith(b":"):
                # Nothing goes a blank line below an opening delimiter: filling an
                # empty class puts the first member against the top of the body,
                # which is what both PSR-12 and PEP 8 ask for.
                n = 0

            body = indent.encode() + block.lstrip()
            if position == "before":
                block = body + b"\n" * (n + 1)
            else:
                block = (b"\n" * (n if at_line_start else n + 1) + body
                         + (b"\n" if at_line_start else b""))
                # `class Foo {}` — the whole container on one line. Without this
                # the closing brace ends up welded to the last line of the body.
                # Only when it shares the line: a brace already on its own line
                # has its newline from `at_line_start` above, and adding another
                # opens a blank line at the foot of the body.
                if not at_line_start and current[at:at + 1] == b"}":
                    line_start = current.rfind(b"\n", 0, at) + 1
                    closing_indent = current[line_start:at]
                    if closing_indent.strip():
                        closing_indent = b""
                    block += b"\n" + closing_indent
            common["out_b"] = len(block)
            common["rationale"] = result.why

            def _reject(gate_result: gates.GateResult, *,
                       revert_blob: str | None = None) -> Outcome | None:
                nonlocal attempt_context
                if revert_blob is not None:
                    revert(path, revert_blob)
                self.log.record(estat="rebutjat", porta=gate_result.gate, **common)
                self._vor_finish(vor_id, "rebutjat", gate_result.gate)
                if gate_result.gate in _RETRIABLE_GATES and attempt < self.verify_retries:
                    attempt_context = attempt_context + [
                        f"Attempt {attempt + 1} rejected ({gate_result.gate}): "
                        f"{gate_result.detail}",
                    ]
                    return None
                return Outcome(False, gate_result.detail, gate=gate_result.gate)

            try:
                applied = insert_at(path, at, block, anchor_src,
                                    anc.start_byte, anc.end_byte, adapter)
            except PatchError as e:
                self.log.record(estat="error", porta="patcher",
                                **{**common, "rationale": str(e)})
                self._vor_finish(vor_id, "error", "patcher")
                return Outcome(False, str(e), gate="patcher")
            if isinstance(applied, gates.GateResult):
                if applied.gate == "offsets":
                    self.log.record(estat="rebutjat", porta=applied.gate, **common)
                    self._vor_finish(vor_id, "rebutjat", applied.gate)
                    return Outcome(False, applied.detail, gate=applied.gate)
                outcome = _reject(applied)
                if outcome is None:
                    continue
                return outcome

            # Only now can the symbol set be compared: the gate is about the file
            # after the write, and rolling back is cheap because the blob is saved.
            after_syms = [s.fqn for s in adapter.symbols(path)]
            sset = gates.check_symbol_set(before_syms, after_syms, expected_new=1)
            if not sset:
                outcome = _reject(sset, revert_blob=applied.blob_before)
                if outcome is None:
                    continue
                return outcome

            if verify:
                passed, output = self._verify(vor_id, repo_root(path) or path.parent,
                                              verify)
                if not passed:
                    revert(path, applied.blob_before)
                    self.log.record(estat="rebutjat", porta="verify",
                                    **{**common, "rationale": _truncate(output)})
                    self._vor_finish(vor_id, "rebutjat", "verify")
                    if attempt < self.verify_retries:
                        attempt_context = attempt_context + [
                            f"Attempt {attempt + 1} failed verification "
                            f"({verify}). Fix what it reports, do not repeat "
                            f"the same mistake:",
                            _truncate(output),
                        ]
                        continue
                    return Outcome(False, _truncate(output) or
                                   "verification command failed", gate="verify")

            pid, failed = self._record_write(
                path, applied.blob_before, estat="ok",
                blob_abans=applied.blob_before, **common)
            if failed:
                self._vor_finish(vor_id, "rebutjat", "log")
                return failed
            self._vor_finish(vor_id, "ok", None, path=path, patch_id=pid,
                             blob_before=applied.blob_before)
            return Outcome(True, "inserted", patch_id=pid,
                           diff_stat=applied.diff_stat,
                           why=_truncate(result.why, 160) if result.why else None)

    # ------------------------------------------------------------------

    def _review(self, path: Path, lang: str, sym_fqn: str, instruction: str,
               before: bytes, after: bytes) -> gates.GateResult:
        """
        Run gate 3's semantic-review call and turn it into a GateResult.

        A separate, independent worker call, deliberately: it never sees the
        conversation that produced `after`, only the two blocks and the
        instruction — a worker marking its own homework is not a gate.
        Budget is checked and spent here, exactly like the write call it
        follows. Both blocks are redacted before being sent, so a secret
        that was redacted-then-restored for the main write call is not
        leaked to this review call.
        """
        try:
            self.budget.check()
        except BudgetExceeded as e:
            return gates.GateResult(False, "budget", str(e))
        red_before, vault_before, blocked_before = heimdall.redact(before, entropy=self.entropy_scan)
        red_after, vault_after, blocked_after = heimdall.redact(
            after, entropy=self.entropy_scan, start_index=1000)
        # The instruction is sent to this call too, so it is screened too.
        red_intent, vault_intent, blocked_intent = heimdall.redact(
            instruction.encode("utf-8"), entropy=self.entropy_scan,
            start_index=2000)
        blocked = blocked_before + blocked_after + blocked_intent
        if not blocked and self.gitleaks is not None:
            # What this call sends is the three redacted texts: one pass.
            blocked = self.gitleaks.scan([
                (" [review: before]", red_before.decode("utf-8", "replace")),
                (" [review: after]", red_after.decode("utf-8", "replace")),
                (" [instruction]", red_intent.decode("utf-8", "replace"))])
        if blocked:
            return gates.GateResult(False, "heimdall", heimdall.describe(blocked))
        self._vor_record_heimdall(
            lang, "review", [],
            "redacted" if (vault_before or vault_after or vault_intent) else "clean")

        payload = {
            "lang": lang, "sym": sym_fqn,
            "intent": red_intent.decode("utf-8", "replace"),
            "before": red_before.decode("utf-8", "replace"),
            "after": red_after.decode("utf-8", "replace"),
            "mode": "review",
        }
        result = self.worker.run(payload)
        self.budget.spend(result.tokens_in, result.tokens_out)
        vor_id = self._vor_record(lang=lang, op="review", mode="review", payload=payload, result=result, path=path)
        verdict = gates.check_semantic_review(result.ok, result.out, result.why,
                                              result.error)
        self.log.record(
            op="review", fitxer=str(path), simbol=sym_fqn,
            instruccio=self._log_intent(instruction),
            tin=result.tokens_in, tout=result.tokens_out,
            cache_hit=result.cache_hit, ms=result.ms,
            prompt_ver=result.prompt_ver, entity=result.entity,
            estat="ok" if verdict.ok else "rebutjat",
            porta=None if verdict.ok else "semantic_review",
            rationale=result.why if verdict.ok else verdict.detail,
        )
        self._vor_finish(vor_id, "ok" if verdict.ok else "rebutjat",
                         None if verdict.ok else verdict.gate)
        return verdict

    def _vor_record(self, *, lang: str | None, op: str, mode: str,
                        payload: dict, result: WorkerResult,
                        path: Path | None = None) -> int | None:
        """
        Feeds Vör (vor.py) when it is active on this installation; a no-op
        otherwise (vor.is_active() is checked again inside record_interaction,
        this early check only avoids building the system-prompt lookup and
        the call for nothing when Vör is off, which is the common case).

        `payload` must be exactly the dict just handed to
        `self.worker.run(...)` — already through Heimdall's redaction where
        one applies, never a copy with secrets restored. Every call site
        already has that dict in scope for the `self.worker.run(payload)`
        call itself; this reuses it rather than building anything new.

        Returns the inserted row's id (or None when Vör is inactive), to
        hand to `_vor_finish` once this call's gate outcome is known — this
        function fires immediately after the worker answers, before any
        gate has run, so the label recorded here is filled in by a second
        pass rather than known at insert time.
        """
        if not vor.is_active():
            return None
        # Whatever was sent and whatever came back is checked again here,
        # whichever path produced it. On the normal path this is a no-op (the
        # payload is already placeholders); on the `allow_secrets` path the
        # payload went out in clear, and Vör must not keep it that way. A span
        # that cannot be replaced means the exchange is not recorded at all.
        root = self._vor_root(path)
        # The answer exactly as the API returned it when the worker kept it;
        # a worker that did not (a stub, an older one) only has the parsed block.
        raw = result.raw if result.raw is not None else result.out
        safe = self._vor_sanitise(payload, raw if result.ok else None, root)
        if safe is None:
            return None
        sent, response = safe
        sent.pop("mode", None)      # consumed by the worker, never on the wire
        tool, tool_args = self._vor_tool or (op, None)
        if tool_args is not None:
            tool_args = self._vor_clean(tool_args, root)
            if tool_args is _VOR_SKIP:
                return None
        if not result.ok:
            # Failed calls are recorded: the body that came back and the
            # error are the negatives. Neither is worth losing the record
            # over, so a secret that cannot be masked drops that field only.
            response = self._vor_lenient(raw, root)
        error = self._vor_lenient(result.error, root)

        key = (str(path) if path is not None else None,
               payload.get("sym"), op)
        uid = uuid.uuid4().hex
        with self._vor_lock:
            parent = self._vor_failed.get(key)
        row = vor.record_interaction(
            lang=lang, op=op, mode=mode,
            system_prompt=system_prompt_for(mode),
            payload=sent, response=response, model=result.model,
            tokens_in=result.tokens_in, tokens_out=result.tokens_out,
            ms=result.ms, prompt_ver=result.prompt_ver,
            uid=uid, session_id=self.log.session, parent_uid=parent,
            project=self.log.project, tool=tool, tool_args=tool_args,
            entity=result.entity, provider=result.provider,
            request_params=result.request_params,
            finish_reason=result.finish_reason, http_status=result.http_status,
            error=error, context=self._vor_context(path, payload, root),
        )
        if row is not None:
            with self._vor_lock:
                self._vor_pending[row] = {"uid": uid, "key": key, "root": root}
        return row

    def _vor_root(self, path: Path | None) -> Path | None:
        """The directory local paths are made relative to in what Vör stores."""
        if path is not None:
            found = repo_root(path)
            if found:
                return found
        return Path(self.root) if self.root is not None else None

    def _vor_rel(self, path: Path, root: Path | None) -> str:
        try:
            return str(path.resolve().relative_to(Path(root).resolve())) if root \
                else path.name
        except ValueError:
            return path.name

    def _vor_context(self, path: Path | None, payload: dict,
                     root: Path | None) -> dict:
        """Commit, dirty flag and the repo-relative file with the hash of the
        text that was sent -- hashed before masking, so it identifies what the
        worker actually received."""
        ctx: dict = {"commit": None, "dirty": None, "files": []}
        if root is not None:
            ctx["commit"] = head_sha(root)
            try:
                proc = subprocess.run(
                    ["git", "-C", str(root), "status", "--porcelain"],
                    capture_output=True, timeout=10)
                if proc.returncode == 0:
                    ctx["dirty"] = bool(proc.stdout.strip())
            except (OSError, subprocess.SubprocessError):
                pass
        sent = payload.get("src")
        if path is not None and isinstance(sent, str):
            ctx["files"].append({
                "path": self._vor_rel(path, root),
                "sha256": hashlib.sha256(sent.encode("utf-8")).hexdigest()})
        return ctx

    def _vor_text(self, text: str, root: Path | None) -> str | None:
        """`text` masked and with local paths rewritten, or None when a secret
        in it cannot be masked."""
        masked, unredactable = heimdall.mask(text, entropy=self.entropy_scan)
        return None if unredactable else vor.scrub_paths(masked, root)

    def _vor_lenient(self, text: str | None, root: Path | None) -> str | None:
        return None if text is None else self._vor_text(text, root)

    def _vor_clean(self, value, root: Path | None):
        """Mask and scrub every string anywhere inside a JSON-like value;
        `_VOR_SKIP` when one cannot be masked."""
        if isinstance(value, str):
            cleaned = self._vor_text(value, root)
            return _VOR_SKIP if cleaned is None else cleaned
        if isinstance(value, (list, tuple)):
            items = [self._vor_clean(v, root) for v in value]
            return _VOR_SKIP if any(i is _VOR_SKIP for i in items) else items
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                c = self._vor_clean(v, root)
                if c is _VOR_SKIP:
                    return _VOR_SKIP
                out[str(k)] = c
            return out
        return value

    def _vor_sanitise(self, payload: dict, response: str | None,
                      root: Path | None = None
                      ) -> tuple[dict, str | None] | None:
        """
        `(payload, response)` with every redactable secret replaced by a
        placeholder and local paths rewritten, or None when a secret remains
        that cannot be replaced (Heimdall can detect it but not substitute
        it) -- the caller then records nothing. Walks every string in the
        payload (src, intent, context, ...) so a field added to a payload
        later is covered without anyone remembering.
        """
        out = self._vor_clean(payload, root)
        if out is _VOR_SKIP:
            return None
        if response is not None:
            response = self._vor_text(response, root)
            if response is None:
                return None
        return out, response

    def _vor_finish(self, vor_id: int | None, gate_outcome: str,
                    porta: str | None, *, path: Path | None = None,
                    blob_before: str | None = None,
                    patch_id: str | None = None) -> None:
        """
        Label a Vör row (from `_vor_record`) with what actually happened to
        it once the gate outcome is known: "ok", or the name of whichever
        gate rejected it. `training-data/training-data-format.md` names
        filtering training examples by `gate_outcome` as the whole reason
        the column exists; a no-op when `vor_id` is None, which covers both
        "Vör was inactive" and any call site that has not been wired up yet.

        For a write that landed, `path`, `blob_before` and `patch_id` let the
        record also keep what was written (the diff and the file's hash) and
        tie the patch log row to the record, so a later revert can find it.
        """
        if vor_id is None:
            return
        vor.update_outcome(vor_id, gate_outcome=gate_outcome, porta=porta)
        with self._vor_lock:
            pending = self._vor_pending.get(vor_id)
            if pending is not None:
                # A re-run of this (file, symbol, op) after a non-ok outcome is
                # the child of that attempt; an ok outcome closes the chain.
                if gate_outcome == "ok":
                    self._vor_failed.pop(pending["key"], None)
                else:
                    self._vor_failed[pending["key"]] = pending["uid"]
        if pending is None or gate_outcome != "ok":
            return
        if patch_id:
            self.log.set_vor_uid(patch_id, pending["uid"])
        if path is not None and blob_before is not None:
            self._vor_applied(vor_id, pending, path, blob_before)

    def _vor_applied(self, vor_id: int, pending: dict, path: Path,
                     blob_before: str) -> None:
        """Record the unified diff a landed write made, and the file's hash."""
        root = pending["root"]
        try:
            after = path.read_bytes()
            before = (read_blob(repo_root(path) or path.parent, blob_before)
                      if blob_before else b"")
        except (OSError, PatchError):
            return
        rel = self._vor_rel(path, root)
        diff = "".join(difflib.unified_diff(
            before.decode("utf-8", "replace").splitlines(True),
            after.decode("utf-8", "replace").splitlines(True),
            fromfile=f"a/{rel}" if blob_before else "/dev/null",
            tofile=f"b/{rel}"))
        # The patch holds the file AFTER secrets were put back, so it is masked
        # like everything else; one that cannot be is left out, not stored.
        diff = self._vor_lenient(diff, root)
        vor.update_applied(vor_id, applied_patch=diff, files_after=[
            {"path": rel, "sha256": hashlib.sha256(after).hexdigest()}])

    def _vor_verify(self, vor_id: int | None, code: int, output: str) -> None:
        """Append the result of the caller's verify command to a record."""
        if vor_id is None:
            return
        with self._vor_lock:
            pending = self._vor_pending.get(vor_id)
        if pending is None:
            return
        last = next((ln for ln in reversed(output.strip().splitlines())
                     if ln.strip()), "") if output else ""
        summary = self._vor_lenient(last[:300], pending["root"])
        vor.append_event(pending["uid"], "verify",
                         {"exit": code, "summary": summary})

    def _verify(self, vor_id: int | None, cwd: Path,
                command: str) -> tuple[bool, str]:
        """`run_verify`, with the exit code kept for Vör."""
        code, output = run_verify_full(cwd, command)
        self._vor_verify(vor_id, code, output)
        return code == 0, output

    def _vor_revert(self, row: dict, by: str) -> None:
        """A patch was undone: say so on the record it came from."""
        vor.append_event(row.get("vor_uid"), "reverted", {"by": by})

    def _vor_record_heimdall(self, lang: str | None, op: str,
                                 findings: list, action: str) -> None:
        """
        Thin wrapper around the operational log's `heimdall` table for the
        common case: a real list of heimdall.Finding is in hand (a blocked or
        overridden send), so pattern names come straight from it. The
        redact path has no Finding list for what it successfully
        redacted — only a Vault and a count — and calls
        `self.log.record_heimdall` directly instead of through here.

        Heimdall's activity is usage, not training data, so it is recorded
        whether or not Vör is on (names and counts only, never matched text).
        """
        self.log.record_heimdall(
            lang=lang, op=op, findings_count=len(findings),
            pattern_names=sorted({f.pattern for f in findings}),
            action=action,
        )

    def _run(self, path: Path, adapter, sym: Symbol, instruction: str,
             context: list[str], op: str = "fix_symbol",
             allow_secrets: bool = False,
             verify: str | None = None,
             known_syms: list[Symbol] | None = None) -> Outcome:
        source = path.read_bytes()
        original = sym.extract(source)
        if op == "fix_symbol":
            extraction = gates.check_extraction(adapter, original)
            if not extraction:
                return Outcome(False, extraction.detail, gate=extraction.gate)

        # Normalise indentation away before the worker ever sees it, so it
        # cannot get it wrong. Calibration: 1 of 9 blocks came back at the
        # wrong indentation while being otherwise correct. Skipped when the
        # round trip would not be lossless — see normalise().
        normalised, effective_indent = normalise(original, sym.indent)
        # What the log may keep of the instruction (see _log_intent).
        log_instruction = self._log_intent(instruction)

        # Bounded retry (brainstorm/delegation-surface.md §5, widened by the
        # follow-up review): not only a `verify` failure hands its reason
        # back as context and tries again — so does any gate in
        # _RETRIABLE_GATES, because its message names something a second
        # attempt can act on. Gates that mean OUR view of the file is stale
        # (offsets), that the worker cannot fix by trying again (heimdall,
        # budget), or that are our own bug rather than the worker's
        # (extraction) still return immediately, with no retry. The file is
        # reverted to `original` before each retry, so `sym`'s byte offsets
        # stay valid across attempts.
        attempt_context = context
        for attempt in range(self.verify_retries + 1):
            payload = {
                "lang": adapter.name,
                "sym": sym.fqn,
                "intent": instruction,
                "ctx": attempt_context,
                "indent": effective_indent,
                "src": normalised.decode("utf-8"),
            }

            # Heimdall stands before the worker, not after it: a finding must
            # stop the send, and anything checked afterwards has already crossed.
            screen = self._screen_send(payload["src"], attempt_context,
                                       instruction, allow_secrets)
            payload["src"], payload["ctx"] = screen.src, screen.ctx
            payload["intent"] = screen.intent
            vault, findings, override = screen.vault, screen.findings, screen.override
            if screen.blocked:
                self.log.record(
                    op=op, fitxer=str(path), simbol=sym.fqn,
                    start_byte=sym.start_byte, end_byte=sym.end_byte,
                    instruccio=log_instruction, src_b=len(original),
                    estat="rebutjat", porta="heimdall",
                    # Pattern names and line numbers only. Recording the matched
                    # text would move the secret into the log instead of stopping
                    # it there.
                    rationale="; ".join(str(f) for f in findings[:10]),
                )
                self._vor_record_heimdall(adapter.name, op, findings, "blocked")
                return Outcome(False, heimdall.describe(findings), gate="heimdall")
            self._vor_heimdall_outcome(adapter.name, op, screen)

            try:
                self.budget.check()
            except BudgetExceeded as e:
                return Outcome(False, str(e), gate="budget")

            result = self.worker.run(payload)
            self.budget.spend(result.tokens_in, result.tokens_out)
            vor_id = self._vor_record(lang=adapter.name, op=op, mode="transform", payload=payload, result=result, path=path)

            # in_b / resp_b measure what the ORCHESTRATOR spent, not what we
            # spent talking to the worker. Wiring the worker's HTTP payload in
            # here made the efficacy log report a negative saving, because that
            # payload carries the whole source block — the very thing the
            # orchestrator did not have to carry. tin/tout already record the
            # worker's own cost.
            orchestrator_in = len(
                (str(path) + sym.fqn + instruction + "".join(attempt_context)).encode("utf-8")
            )

            common = dict(
                op=op, fitxer=str(path), simbol=sym.fqn,
                start_byte=sym.start_byte, end_byte=sym.end_byte,
                instruccio=log_instruction, src_b=len(original),
                in_b=orchestrator_in, resp_b=len(b"OK +00/-00"),
                tin=result.tokens_in, tout=result.tokens_out,
                cache_hit=result.cache_hit, ms=result.ms,
                prompt_ver=result.prompt_ver,
                                entity=result.entity,
                head_sha=head_sha(repo_root(path) or path.parent),
                override=override,
            )

            if not result.ok or result.out is None:
                self.log.record(estat="error", porta="worker",
                                **{**common, "rationale": result.error})
                self._vor_finish(vor_id, "error", "worker")
                return Outcome(False, result.error or "worker failed", gate="worker")

            produced = result.out.encode("utf-8")
            if vault:
                try:
                    produced = heimdall.restore(produced, vault)
                except heimdall.RestoreError as e:
                    self.log.record(estat="rebutjat", porta="heimdall-restore",
                                    **{**common, "rationale": str(e)})
                    self._vor_finish(vor_id, "rebutjat", "heimdall-restore")
                    return Outcome(False, str(e), gate="heimdall-restore")

            new_block = apply_indent(produced, effective_indent)
            common["out_b"] = len(new_block)
            common["rationale"] = result.why

            def _reject(gate_result: gates.GateResult, *,
                       revert_blob: str | None = None) -> Outcome | None:
                """Log (and, if a write already landed, revert) a rejection.
                Returns None when the gate is one a second attempt can act
                on and a retry remains — the caller should `continue` —
                or the Outcome to return otherwise."""
                nonlocal attempt_context
                if revert_blob is not None:
                    revert(path, revert_blob)
                self.log.record(estat="rebutjat", porta=gate_result.gate, **common)
                self._vor_finish(vor_id, "rebutjat", gate_result.gate)
                if gate_result.gate in _RETRIABLE_GATES and attempt < self.verify_retries:
                    attempt_context = attempt_context + [
                        f"Attempt {attempt + 1} rejected ({gate_result.gate}): "
                        f"{gate_result.detail}",
                    ]
                    return None
                return Outcome(False, gate_result.detail, gate=gate_result.gate)

            # Gate 2 before touching disk. Cheap, and it needs no file rebuild.
            # `before_syms` is captured here too, pre-write, for the symbol-set
            # check below — gate 2 only sees the replacement block in isolation
            # and cannot tell that it merges with whatever follows it once
            # spliced back in (a worker that drops a trailing `;` from a
            # `const`-bound function in JavaScript lets ASI fuse it with the next
            # statement; the block alone still parses as exactly one symbol).
            before_syms = None
            if op == "fix_symbol":
                single = gates.check_single_symbol(adapter, new_block)
                before_syms = [s.fqn for s in known_syms] if known_syms is not None \
                                else [s.fqn for s in adapter.symbols(path)]
            else:
                single = gates.PASS
            if not single:
                outcome = _reject(single)
                if outcome is None:
                    continue
                return outcome

            if self.callee_gate and op == "fix_symbol":
                # Gate 1, narrow (docs/architecture.md §5): a call the block
                # INTRODUCED must name something this file's own symbol map
                # knows about. Not a general callee-existence check — that
                # fails closed on every inherited method and every dynamic
                # dispatch — see gates.check_new_calls_exist.
                calls_gate = self._callee_check(adapter, original, new_block,
                                                before_syms)
                if not calls_gate:
                    outcome = _reject(calls_gate)
                    if outcome is None:
                        continue
                    return outcome

            if self.substance_gate:
                sub = gates.check_substance(original, new_block, lang=adapter.name)
                if not sub:
                    outcome = _reject(sub)
                    if outcome is None:
                        continue
                    return outcome

            if self.semantic_review:
                rev = self._review(path, adapter.name, sym.fqn, instruction,
                                   original, new_block)
                if not rev:
                    self.log.record(estat="rebutjat", porta=rev.gate,
                                    **{**common, "rationale": rev.detail})
                    self._vor_finish(vor_id, "rebutjat", rev.gate)
                    return Outcome(False, rev.detail, gate=rev.gate)

            try:
                applied = apply_block(path, sym.start_byte, sym.end_byte,
                                      original, new_block, adapter)
            except PatchError as e:
                self.log.record(estat="error", porta="patcher",
                                **{**common, "rationale": str(e)})
                self._vor_finish(vor_id, "error", "patcher")
                return Outcome(False, str(e), gate="patcher")

            if isinstance(applied, gates.GateResult):
                if applied.gate == "offsets":
                    # The file changed underneath us — a retry with the same
                    # stale sym would fail identically. Re-resolving is the
                    # caller's job, not this loop's.
                    self.log.record(estat="rebutjat", porta=applied.gate, **common)
                    self._vor_finish(vor_id, "rebutjat", applied.gate)
                    return Outcome(False, applied.detail, gate=applied.gate)
                outcome = _reject(applied)
                if outcome is None:
                    continue
                return outcome

            if op == "fix_symbol":
                # The gate that would have caught it: gate 2 saw the replacement
                # block in isolation and could not know it merges with whatever
                # follows once spliced back in. This re-parses the whole file's
                # symbol list after the write and requires it to match exactly —
                # no symbol lost, none gained — the same check `insert_symbol`
                # already runs, applied to replacement instead of insertion.
                after_syms = [s.fqn for s in adapter.symbols(path)]
                sset = gates.check_symbol_set(before_syms, after_syms, expected_new=0)
                if not sset:
                    outcome = _reject(sset, revert_blob=applied.blob_before)
                    if outcome is None:
                        continue
                    return outcome

            if verify:
                # The gap a subagent closes and create_file/fix_symbol did
                # not: a syntactically valid write that is still wrong. Run
                # the caller's own check and revert on failure, the same way
                # gate 1 (symbol/case-set) already does — a rejected write
                # should never be the one kind of failure that is left on
                # disk.
                passed, output = self._verify(vor_id, repo_root(path) or path.parent,
                                              verify)
                if not passed:
                    revert(path, applied.blob_before)
                    self.log.record(estat="rebutjat", porta="verify",
                                    **{**common, "rationale": _truncate(output)})
                    self._vor_finish(vor_id, "rebutjat", "verify")
                    if attempt < self.verify_retries:
                        attempt_context = attempt_context + [
                            f"Attempt {attempt + 1} failed verification "
                            f"({verify}). Fix what it reports, do not repeat "
                            f"the same mistake:",
                            _truncate(output),
                        ]
                        continue
                    return Outcome(False, _truncate(output) or
                                   "verification command failed", gate="verify")

            patch_id, failed = self._record_write(
                path, applied.blob_before, estat="ok",
                blob_abans=applied.blob_before, **common)
            if failed:
                self._vor_finish(vor_id, "rebutjat", "log")
                return failed
            self._vor_finish(vor_id, "ok", None, path=path,
                             patch_id=patch_id,
                             blob_before=applied.blob_before)
            return Outcome(True, "applied", patch_id=patch_id,
                           diff_stat=applied.diff_stat,
                           why=_truncate(result.why, 160) if result.why else None)

    # ------------------------------------------------------------------

    def revert_patch(self, patch_id: str, force: bool = False) -> Outcome:
        try:
            row = self.log.get(patch_id)
        except ValueError as e:
            return Outcome(False, str(e), gate="revert")
        if row is None:
            return Outcome(False, f"unknown patch {patch_id}", gate="revert")
        return self._undo(row, force=force, by="revert_patch")

    def _record_write(self, path: Path, restore_blob: str | None,
                      **fields) -> tuple[str | None, Outcome | None]:
        """
        Record a write that has already landed, or take it back.

        A write with no log row has no patch id and cannot be reverted, so a
        failing `log.record` (locked database, unbindable value) must not
        leave the change on disk. `restore_blob` is the pre-write blob, or
        empty/None for a creation, whose rollback is deletion. The row also
        carries the sha256 of the file as it stands now, which is what
        `_undo` later compares against.
        """
        try:
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            return self.log.record(sha_despres=sha, **fields), None
        except Exception as e:  # noqa: BLE001 - any failure must undo the write
            try:
                if restore_blob:
                    revert(path, restore_blob)
                else:
                    path.unlink(missing_ok=True)
                tail = "the write was undone"
            except Exception as e2:  # noqa: BLE001
                tail = f"the write could NOT be undone ({e2}); {path} is changed"
            return None, Outcome(
                False, f"could not record the patch ({type(e).__name__}: {e}); "
                       f"{tail}", gate="log")

    def _undo(self, row: dict, force: bool = False,
              by: str = "revert_patch") -> Outcome:
        """
        Undoing a creation is deletion, not restoration — there was no
        previous content to put back. The empty blob is what distinguishes
        the two, so it has to be checked before treating it as "nothing was
        applied".

        Restoring the pre-patch blob rewrites the whole file, so it also
        discards anything written after the patch. Unless `force`, the file
        must still hash to what the patch left; a row with no recorded hash
        (written before the column existed) cannot be checked and is
        refused the same way.
        """
        path = Path(row["fitxer"])
        if row.get("estat") == "reverted":
            return Outcome(True, f"patch {row['id'][:8]} is already reverted")
        is_create = row.get("op") == "create_file"
        if not is_create and not row.get("blob_abans"):
            return Outcome(False, f"patch {row['id']} has no saved blob "
                                  f"(it was never applied)", gate="revert")
        if not force:
            expected = row.get("sha_despres")
            if not expected:
                return Outcome(
                    False, f"patch {row['id'][:8]} has no recorded checksum "
                           f"(written by an older version), so it cannot be "
                           f"checked that {path} is unchanged since; pass "
                           f"force=true to revert anyway", gate="revert")
            try:
                current = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                current = None
            if current != expected:
                return Outcome(
                    False, f"{path} has changed since patch {row['id'][:8]} "
                           f"(later patches or hand edits); reverting would "
                           f"lose them. Pass force=true to revert anyway",
                    gate="revert")
        if is_create:
            path.unlink(missing_ok=True)
            self.log.mark_reverted(row["id"], by)
            self._vor_revert(row, by)
            return Outcome(True, f"deleted {path}")
        try:
            revert(path, row["blob_abans"])
        except PatchError as e:
            return Outcome(False, str(e), gate="revert")
        self.log.mark_reverted(row["id"], by)
        self._vor_revert(row, by)
        return Outcome(True, f"reverted {path}")

    def revert_session(self, session: str | None = None) -> Outcome:
        """
        Undo a whole batch, newest first.

        Reverse order is the point: when a batch of 20 fails at the 17th you
        do not want to undo one, you want to undo all of them — and several
        may have touched the same file, where restoring the oldest blob last
        is the only order that ends up correct.
        """
        rows = self.log.session_patches(session, estat="ok")
        done = 0
        for row in rows:
            out = self._undo(row, by="revert_session")
            if not out.ok:
                # Stop rather than skip: later (older) rows were written on
                # top of this one's file state, so reverting past a refusal
                # would restore blobs over work this refusal protects.
                return Outcome(
                    False, f"reverted {done} of {len(rows)}; stopped at "
                           f"patch {row['id'][:8]}: {out.message}",
                    gate="revert")
            done += 1
        return Outcome(True, f"reverted {done} patches")

    def close(self) -> None:
        self.log.close()

    # -------------------------------------------------------- transactions

    def patch_group(self, operations: list[dict]) -> Outcome:
        """
        Apply N operations, or none of them.

        Adding one feature to a real codebase touches three or four files at
        once, and doing it halfway leaves the project worse than before
        starting: a new class with no `require_once` referencing it is worse
        than no class.

        Applied sequentially rather than staged, because each operation's
        offsets depend on the ones before it in the same file. On failure the
        applied ones are undone in reverse — which is exactly the rollback
        machinery that already exists, so a transaction costs no new
        mechanism.
        """
        dispatch = {
            "fix_symbol": lambda o: self.fix_symbol(
                o["file_path"], o["symbol_name"], o["instruction"],
                o.get("context"), o.get("allow_secrets", False),
                o.get("verify")),
            "fix_range": lambda o: self.fix_range(
                o["file_path"], int(o["start_line"]), int(o["end_line"]),
                o["instruction"], o.get("context"),
                o.get("allow_secrets", False), o.get("verify")),
            "insert_case": lambda o: self.insert_case(
                o["file_path"], o["after_case"], o["instruction"],
                o.get("context"), o.get("allow_secrets", False),
                o.get("verify")),
            "insert_symbol": lambda o: self.insert_symbol(
                o["file_path"], o["anchor"], o.get("position", "after"),
                o["instruction"], o.get("context"),
                o.get("allow_secrets", False), o.get("verify")),
            "create_file": lambda o: self.create_file(
                o["file_path"], o["instruction"], o.get("model_from"),
                o.get("allow_secrets", False), o.get("verify")),
        }

        # Every path in the group is checked BEFORE the first operation runs,
        # so an out-of-tree one in the last position does not first cost the
        # earlier ones a write, a worker call and a rollback.
        for i, op in enumerate(operations, 1):
            for key in ("file_path", "model_from"):
                value = op.get(key)
                if isinstance(value, str) and value:
                    _, refusal = self._scoped(value)
                    if refusal:
                        return Outcome(
                            False, f"operation {i} ({op.get('op')}): "
                                   f"{refusal.message}", gate="scope")

        applied: list[str] = []
        for i, op in enumerate(operations, 1):
            kind = op.get("op")
            if kind not in dispatch:
                return self._abort(applied, f"operation {i}: unknown op "
                                            f"{kind!r}")
            try:
                out = dispatch[kind](op)
            except KeyError as e:
                return self._abort(applied, f"operation {i}: missing {e}")
            except Exception as e:  # noqa: BLE001 - atomicity covers every failure
                return self._abort(applied, f"operation {i} ({kind}) raised "
                                            f"{type(e).__name__}: {e}")
            if not out.ok:
                return self._abort(applied,
                                   f"operation {i} ({kind}) failed: "
                                   f"{out.message}")
            if out.patch_id:
                applied.append(out.patch_id)

        return Outcome(True, f"applied {len(applied)} operations",
                       diff_stat=f"{len(applied)} ops")

    def _abort(self, applied: list[str], why: str) -> Outcome:
        undone, stuck = 0, []
        for pid in reversed(applied):
            row = self.log.get(pid)
            if row is None:
                continue
            out = self._undo(row, by="abort")
            if out.ok:
                undone += 1
            else:
                stuck.append(out.message)
        tail = (f" Rolled back {undone}/{len(applied)}."
                if not stuck else
                f" ROLLBACK INCOMPLETE — {len(stuck)} file(s) left changed: "
                + "; ".join(stuck[:3]))
        return Outcome(False, why + tail, gate="group")

    # ---------------------------------------------------------------- batch

    def fix_symbols(self, targets: list[dict], instruction: str | None = None,
                    max_parallel: int = 6,
                    verify: str | None = None) -> Outcome:
        """
        One instruction across many symbols. The tool this project exists for.

        For a single edit the context saving is modest, because the
        orchestrator had to read the code anyway to say what it wanted. The
        order-of-magnitude win is here: a transformation stated once and
        applied to two hundred symbols the orchestrator never reads.

        **Calls run in parallel, writes run in series.** Serialising per file
        — the obvious design — never engages where it matters, because in a
        real codebase most of a batch lands in the same large file and would
        run entirely sequentially. Worker calls are independent; only disk
        application needs ordering.

        What makes the parallelism safe is symbol addressing. Between the
        call and the write, earlier patches move the offsets of later ones —
        but not their *content*. So each symbol is re-resolved by name just
        before its write, and gate 0 then compares content, not position. A
        mismatch there means something genuinely changed underneath, which is
        exactly when it should refuse.

        `verify`, if given, runs ONCE after every write in the batch has
        landed — not once per symbol, which would be absurd for forty
        targets. A failure rolls back every write this call made, reusing
        the same reverse-order rollback `patch_group` already has (`_abort`).
        Which symbol in the batch actually broke the check is not narrowed
        down here — that is a bisection with an unbounded worst case, better
        left to the caller re-running half the batch through this same tool
        if it wants to localise the failure.
        """
        if not targets:
            return Outcome(False, "no targets", gate="input")
        if not self.budget.can_afford(len(targets)):
            return Outcome(
                False, f"batch of {len(targets)} would exceed the call limit "
                       f"({self.budget.summary()})", gate="budget")

        prepared, failures = self._prepare_batch(targets, instruction,
                                                 max_parallel)
        applied, rejected = [], list(failures)

        for item in prepared:
            out = self._land(item)
            if out.ok:
                applied.append(out.patch_id)
            else:
                rejected.append(f"{item['label']}: {out.message}")

        if verify and applied:
            cwd = repo_root(prepared[0]["path"]) or prepared[0]["path"].parent
            code, output = run_verify_full(cwd, verify)
            passed = code == 0
            # One command judged every write in the batch, so each of their
            # records gets the result; a failure is then followed by the
            # revert events `_abort` appends, and no rolled-back row is left
            # looking accepted.
            last = next((ln for ln in reversed(output.splitlines())
                         if ln.strip()), "")
            summary = self._vor_lenient(
                last[:300], self._vor_root(prepared[0]["path"])) or None
            for pid in applied:
                row = self.log.get(pid)
                if row and row.get("vor_uid"):
                    vor.append_event(row["vor_uid"], "verify",
                                     {"exit": code, "summary": summary})
            if not passed:
                return self._abort(
                    applied,
                    f"verify failed after {len(applied)} write(s): "
                    f"{_truncate(output)}")

        ok = bool(applied) and not rejected
        msg = f"{len(applied)}/{len(targets)} applied"
        if rejected:
            msg += ". Rejected — " + "; ".join(r[:120] for r in rejected[:5])
            if len(rejected) > 5:
                msg += f" (+{len(rejected) - 5} more)"
        return Outcome(ok, msg, diff_stat=f"{len(applied)} ok",
                       gate=None if ok else "batch")

    def _prepare_batch(self, targets, instruction, max_parallel):
        """Resolve, redact and call the worker for every target, in parallel."""
        def one(t: dict):
            label = f"{Path(t['file_path']).name}::{t['symbol_name']}"
            path, refusal = self._scoped(t["file_path"])
            if refusal:
                return None, f"{label}: {refusal.message}", None, None
            try:
                adapter = adapter_for(path)
                sym = adapter.find(path, t["symbol_name"])
            except Exception as e:  # noqa: BLE001
                return None, f"{label}: {e}", None, None

            size = gates.check_size(sym.n_lines, self.size_limit)
            if not size:
                return None, f"{label}: {size.detail}", None, None

            intent = t.get("instruction") or instruction
            if not intent:
                return None, f"{label}: no instruction", None, None

            original = sym.extract(path.read_bytes())
            extraction = gates.check_extraction(adapter, original)
            if not extraction:
                return None, f"{label}: {extraction.detail}", None, None
            normalised, eff_indent = normalise(original, sym.indent)

            # The same Heimdall decision fix_symbol makes, by the same code:
            # scan even with redaction off, honour a per-target override,
            # screen the instruction. Rejections are returned as log rows to
            # be written on the calling thread (PatchLog's connection is
            # single-threaded), exactly as fix_symbol would have logged them.
            screen = self._screen_send(normalised.decode("utf-8"),
                                       t.get("context") or [], intent,
                                       bool(t.get("allow_secrets")))
            log_intent = self._log_intent(intent)
            row = dict(op="fix_symbol", fitxer=str(path), simbol=sym.fqn,
                       start_byte=sym.start_byte, end_byte=sym.end_byte,
                       instruccio=log_intent, src_b=len(original),
                       in_b=len(intent.encode("utf-8")))
            if screen.blocked:
                self._vor_record_heimdall(adapter.name, "fix_symbol",
                                          screen.findings, "blocked")
                return (None, f"{label}: {heimdall.describe(screen.findings)}",
                        {**row, "estat": "rebutjat", "porta": "heimdall",
                         # Pattern names and line numbers only, never text.
                         "rationale": "; ".join(
                             str(f) for f in screen.findings[:10])}, None)
            self._vor_heimdall_outcome(adapter.name, "fix_symbol", screen)
            payload = {"lang": adapter.name, "sym": sym.fqn,
                       "intent": screen.intent, "ctx": screen.ctx,
                       "indent": eff_indent, "src": screen.src}

            result = self.worker.run(payload)
            vor_id = self._vor_record(lang=adapter.name, op="fix_symbol", mode="transform", payload=payload, result=result, path=path)
            if not result.ok or result.out is None:
                self._vor_finish(vor_id, "error", "worker")
                err = result.error or "worker failed"
                return (None, f"{label}: {err}",
                        {**row, "estat": "error", "porta": "worker",
                         "rationale": result.error, "override": screen.override,
                         "tin": result.tokens_in, "tout": result.tokens_out,
                         "cache_hit": result.cache_hit, "ms": result.ms,
                         "prompt_ver": result.prompt_ver,
                         "entity": result.entity}, result)
            return {"label": label, "path": path, "adapter": adapter,
                    "sym": sym, "original": original, "intent": intent,
                    "log_intent": log_intent, "override": screen.override,
                    "result": result, "vault": screen.vault,
                    "indent": eff_indent, "vor_id": vor_id}, None, None, None

        prepared, failures = [], []
        with ThreadPoolExecutor(max_workers=max_parallel) as pool:
            for item, err, row, failed_result in pool.map(one, targets):
                if row is not None:
                    self.log.record(**row)
                if failed_result is not None:
                    self.budget.spend(failed_result.tokens_in,
                                      failed_result.tokens_out)
                (failures if err else prepared).append(err or item)
        for item in prepared:
            self.budget.spend(item["result"].tokens_in,
                              item["result"].tokens_out)
        return prepared, failures

    def _land(self, item) -> Outcome:
        """Write one prepared result, re-resolving its position first."""
        path, adapter, sym = item["path"], item["adapter"], item["sym"]
        result, original = item["result"], item["original"]
        vor_id = item.get("vor_id")

        # Re-resolve: earlier writes in this batch have moved the offsets,
        # though not the content.
        try:
            syms = adapter.symbols(path)
            sym = find_in(syms, sym.fqn, path)
        except Exception as e:  # noqa: BLE001
            return Outcome(False, str(e), gate="resolve")

        produced = result.out.encode("utf-8")
        if item["vault"]:
            try:
                produced = heimdall.restore(produced, item["vault"])
            except heimdall.RestoreError as e:
                self._vor_finish(vor_id, "rebutjat", "heimdall-restore")
                return Outcome(False, str(e), gate="heimdall-restore")

        new_block = apply_indent(produced, item["indent"])
        common = dict(op="fix_symbol", fitxer=str(path), simbol=sym.fqn,
                      start_byte=sym.start_byte, end_byte=sym.end_byte,
                      instruccio=item["log_intent"], src_b=len(original),
                      out_b=len(new_block), in_b=len(item["intent"].encode()),
                      resp_b=10, tin=result.tokens_in, tout=result.tokens_out,
                      cache_hit=result.cache_hit, ms=result.ms,
                      rationale=result.why, prompt_ver=result.prompt_ver,
                      entity=result.entity,
                      override=item["override"],
                      head_sha=head_sha(repo_root(path) or path.parent))

        # `syms` was already fetched above to resolve this symbol; reused
        # here as the pre-write snapshot rather than parsing the file a
        # second time on the same unchanged content (see the matching
        # comment in _run — this is the same fix, applied to the batch path).
        before_syms = [s.fqn for s in syms]
        single = gates.check_single_symbol(adapter, new_block)
        if not single:
            self.log.record(estat="rebutjat", porta=single.gate, **common)
            self._vor_finish(vor_id, "rebutjat", single.gate)
            return Outcome(False, single.detail, gate=single.gate)

        if self.callee_gate:
            # Same gate, same code, as fix_symbol (see _callee_check). No
            # retry here: a batch rejects, it does not re-ask.
            calls_gate = self._callee_check(adapter, original, new_block,
                                            before_syms)
            if not calls_gate:
                self.log.record(estat="rebutjat", porta=calls_gate.gate,
                                **{**common, "rationale": calls_gate.detail})
                self._vor_finish(vor_id, "rebutjat", calls_gate.gate)
                return Outcome(False, calls_gate.detail, gate=calls_gate.gate)

        if self.substance_gate:
            sub = gates.check_substance(original, new_block, lang=adapter.name)
            if not sub:
                self.log.record(estat="rebutjat", porta=sub.gate, **common)
                self._vor_finish(vor_id, "rebutjat", sub.gate)
                return Outcome(False, sub.detail, gate=sub.gate)

        if self.semantic_review:
            rev = self._review(path, adapter.name, sym.fqn, item["intent"],
                               original, new_block)
            if not rev:
                self.log.record(estat="rebutjat", porta=rev.gate,
                                **{**common, "rationale": rev.detail})
                self._vor_finish(vor_id, "rebutjat", rev.gate)
                return Outcome(False, rev.detail, gate=rev.gate)

        try:
            applied = apply_block(path, sym.start_byte, sym.end_byte,
                                  original, new_block, adapter)
        except PatchError as e:
            self.log.record(estat="error", porta="patcher",
                            **{**common, "rationale": str(e)})
            self._vor_finish(vor_id, "error", "patcher")
            return Outcome(False, str(e), gate="patcher")
        if isinstance(applied, gates.GateResult):
            self.log.record(estat="rebutjat", porta=applied.gate, **common)
            self._vor_finish(vor_id, "rebutjat", applied.gate)
            return Outcome(False, applied.detail, gate=applied.gate)
        # the gate that would have caught it: gate 2 saw the replacement block in isolation and could not know it merges with whatever follows once spliced back in. This re-parses the whole file's symbol list after the write and requires it to match exactly, the same check insert_symbol already runs, applied to replacement instead of insertion.
        after_syms = [s.fqn for s in adapter.symbols(path)]
        sset = gates.check_symbol_set(before_syms, after_syms, expected_new=0)
        if not sset:
            revert(path, applied.blob_before)
            self.log.record(estat="rebutjat", porta=sset.gate, **common)
            self._vor_finish(vor_id, "rebutjat", sset.gate)
            return Outcome(False, sset.detail, gate=sset.gate)

        pid, failed = self._record_write(
            path, applied.blob_before, estat="ok",
            blob_abans=applied.blob_before, **common)
        if failed:
            self._vor_finish(vor_id, "rebutjat", "log")
            return failed
        self._vor_finish(vor_id, "ok", None, path=path, patch_id=pid,
                         blob_before=applied.blob_before)
        return Outcome(True, "applied", patch_id=pid,
                       diff_stat=applied.diff_stat,
                       why=_truncate(result.why, 160) if result.why else None)

    # ------------------------------------------------------- documentation

    def export_docs(self, output_path: str | None = None,
                    since: str | None = None, title: str = "Changes",
                    group: str = "file", session_only: bool = False) -> Outcome:
        """
        Turn the log into readable documentation. Only when asked.

        Nothing generates this on a schedule or as a side effect of patching.
        The rationale for every change has been accumulating at zero context
        cost since the first patch; this is what reads it back.
        """
        dest = None
        if output_path:
            dest, refusal = self._scoped(output_path)
            if refusal:
                return refusal
        try:
            entries = docgen.read(
                self.log.db_path, since=since,
                session=self.log.session if session_only else None)
        except FileNotFoundError as e:
            return Outcome(False, str(e), gate="docs")

        if not entries:
            return Outcome(False, "no recorded changes to document",
                           gate="docs")

        root = Path.cwd()
        text = docgen.as_changelog(entries, title=title, root=root,
                                  group=group)
        if dest is not None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
            return Outcome(True, f"{docgen.summarise(entries)} → {dest}")
        return Outcome(True, text)

    # ---------------------------------------------------------------- vcs

    def session_files(self) -> list[str]:
        """Files this session actually changed, in first-touched order."""
        seen, out = set(), []
        for row in reversed(self.log.session_patches(estat="ok")):
            f = row["fitxer"]
            if f not in seen:
                seen.add(f)
                out.append(f)
        return out

    def publish_session(self, branch: str, subject: str,
                        pull_request: bool = False,
                        base: str | None = None,
                        draft: bool = True) -> Outcome:
        """
        Put this session's work on a branch, as one reviewable commit.

        With no test suite underneath, review is the only thing standing
        between a bad generation and production. A batch left loose in the
        working tree is not realistically reviewable; the same batch as a
        branch with a commit body listing each change and its stated reason
        is.

        `pull_request` is opt-in and off by default, because opening one
        publishes to a remote — that is a decision for the person asking, not
        a default.
        """
        files = self.session_files()
        if not files:
            return Outcome(False, "this session changed nothing", gate="vcs")

        repo = Path(files[0]).parent
        try:
            st = vcs.state(repo)
            entries = docgen.read(Path(self.log.db_path), 
                                  session=self.log.session)
            message = docgen.as_commit_message(entries, subject,
                                               root=st.root)
            vcs.create_branch(st.root, branch)
            sha = vcs.commit_files(st.root,
                                   [str(Path(f).relative_to(st.root))
                                    for f in files], message)
        except (vcs.VcsError, ValueError) as e:
            return Outcome(False, str(e), gate="vcs")

        result = f"committed {len(files)} file(s) to {branch} ({sha[:8]})"
        if not pull_request:
            return Outcome(True, result + ". Not pushed.")

        try:
            vcs.push(st.root, branch)
            url = vcs.open_pr(st.root, subject,
                              body=docgen.as_changelog(entries, title=subject,
                                                       root=st.root),
                              base=base, draft=draft)
        except vcs.VcsError as e:
            return Outcome(True, result + f". Pushed/PR failed: {e}")
        return Outcome(True, result + f". PR: {url}")


# Every entry point that can reach the worker, wrapped so Vör knows which tool
# call a worker call belongs to and the arguments it arrived with. Done here,
# once, rather than at each method: the engine is the one place both the MCP
# server and library callers pass through. Arguments are recorded as received
# (no defaults filled in). The innermost tool wins, so a `patch_group` records
# its operations as the `fix_symbol`/`create_file` calls they are.
_VOR_TOOLS = ("fix_symbol", "fix_range", "fix_symbols", "describe_symbol",
              "summarise_file", "summarise_files", "classify_symbols",
              "insert_symbol", "insert_case", "create_file", "patch_group")


def _tool_call(name: str, fn):
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        previous = self._vor_tool
        try:
            received = dict(sig.bind(self, *args, **kwargs).arguments)
            received.pop("self", None)
        except TypeError:
            received = None
        self._vor_tool = (name, received)
        try:
            return fn(self, *args, **kwargs)
        finally:
            self._vor_tool = previous
    return wrapper


for _name in _VOR_TOOLS:
    setattr(Engine, _name, _tool_call(_name, getattr(Engine, _name)))
