"""
Heimdall — the gate on the bridge.

Nothing crosses to the worker without being looked at. The worker is a
third-party API on someone else's infrastructure, and the code we hand it is
production source; once a secret has left this machine it cannot be recalled.

Two rules shape everything here:

1. **The default is not to leak.** A finding blocks the send. Overriding is
   possible, explicit, and recorded — never implicit.
2. **Heimdall never repeats what it saw.** Findings carry a pattern name and
   a line number, never the matched text. A gate that logs the secret it
   caught has moved the secret, not stopped it.

Being wrong in the cautious direction costs one rejection the orchestrator
can override. Being wrong in the other direction costs a credential.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Finding:
    pattern: str
    line: int
    hint: str
    # Byte span of the matched text within the scanned content. Needed to
    # redact, and therefore the one field that carries information derived
    # from the secret. It is an offset pair, not the text — but treat the
    # whole Finding as local-only regardless: never log it wholesale, use
    # __str__ or describe(), which are span-free by construction.
    span: tuple[int, int] | None = None

    def __str__(self) -> str:
        return f"line {self.line}: {self.pattern} ({self.hint})"


_CREDENTIAL_LITERAL = re.compile(
    rb"""(?ix)
    (?P<def> \bdefine \s* \( \s* ['"`] )?
    (?(def) [\w\-]*? )
    # Start of a name: after a non-alphanumeric (so `_PASSWORD` counts) or at
    # a lower->UPPER camelCase hump (`dbPassword`). Case-sensitive on purpose.
    (?-i: (?<![A-Za-z0-9]) | (?<=[a-z0-9])(?=[A-Z]) )
    (?: pass(?:word|wd)? | pwd | secret | token | api[_-]?key | auth
        | credentials? | private[_-]?key )
    (?: [_-]? (?:access[_-]?)? (?:key|token|secret) )?
    (?![A-Za-z0-9_])
    ['"`]? \s*
    (?(def) , | (?: => | (?: : \s* [A-Za-z_][\w.\[\]| ]{0,40}? \s* )? = (?![=>]) | : ) )
    \s*
    (?P<q>['"`]) (?!\s*[\$\{<%])
    (?P<val> (?: (?!(?P=q)) [^\n\\] | \\. ){8,} )
    (?P=q)
    """)

# Each entry: (name, regex, hint). Ordered roughly by confidence — the
# specific vendor formats first, the shapeless ones last.
#
# Deliberately not exhaustive. A pattern list is a floor, not a ceiling: it
# catches the shapes that are cheap to recognise, and the entropy check below
# covers what has no shape at all.
PATTERNS: list[tuple[str, re.Pattern[bytes], str]] = [
    ("private-key",
     re.compile(rb"-----BEGIN[ A-Z]*PRIVATE KEY-----"),
     "PEM private key"),

    ("aws-access-key",
     re.compile(rb"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
     "AWS access key id"),

    ("google-api-key",
     re.compile(rb"\bAIza[0-9A-Za-z_\-]{35}(?![0-9A-Za-z_\-])"),
     "Google API key"),

    ("gcp-service-account",
     re.compile(rb'"type"\s*:\s*"service_account"'),
     "Google service-account credentials"),

    ("slack-token",
     re.compile(rb"\bxox[baprs]-[0-9A-Za-z-]{10,}"),
     "Slack token"),

    ("github-token",
     re.compile(rb"\b(?:gh[pousr]_[0-9A-Za-z]{36,}|github_pat_[0-9A-Za-z_]{22,})\b"),
     "GitHub token"),

    ("stripe-key",
     re.compile(rb"\b[sr]k_(?:live|test)_[0-9A-Za-z]{16,}\b"),
     "Stripe secret key"),

    # The next four closed gaps that gitleaks found and this list did not
    # (2026-12-12, one probe each). Vendor prefixes, so high confidence.
    ("twilio-api-key",
     re.compile(rb"\bSK[0-9a-fA-F]{32}\b"),
     "Twilio API key"),

    ("gitlab-token",
     re.compile(rb"\bgl(?:pat|dt|ptt|rt)-[0-9A-Za-z_\-]{20,}(?![0-9A-Za-z_\-])"),
     "GitLab token"),

    ("digitalocean-token",
     re.compile(rb"\bdo[opr]_v1_[0-9a-f]{64}\b"),
     "DigitalOcean token"),

    ("shopify-token",
     re.compile(rb"\bshp(?:at|ca|pa|ss)_[0-9a-fA-F]{32}\b"),
     "Shopify access token"),

    # Also covers sk-proj-, sk-svcacct-, sk-ant-… (hyphens and underscores
    # appear inside modern keys).
    ("openai-style-key",
     re.compile(rb"\bsk-[0-9A-Za-z_\-]{32,}(?![0-9A-Za-z_\-])"),
     "API key in sk- form"),

    # The 40-char AWS secret has no shape of its own; it is recognised by the
    # name beside it, quoted or not (`AWS_SECRET_ACCESS_KEY=…` in an .env).
    ("aws-secret-key",
     re.compile(rb"(?i)\baws[\w.\-]*secret[\w.\-]*['\"`]?\s*(?:=>|=|:)\s*"
                rb"['\"`]?(?P<val>[0-9A-Za-z/+=]{40})(?![0-9A-Za-z/+=])"),
     "AWS secret access key"),

    ("jwt",
     re.compile(rb"\beyJ[0-9A-Za-z_\-]{10,}\.eyJ[0-9A-Za-z_\-]{10,}\."),
     "JSON Web Token"),

    ("bearer-token",
     re.compile(rb"[Bb]earer\s+[0-9A-Za-z._\-]{20,}"),
     "bearer token in an Authorization header"),

    ("connection-string",
     re.compile(rb"\b(?:mysql|postgres(?:ql)?|mongodb(?:\+srv)?|redis|amqp)"
                rb"://[^\s:/@]+:[^\s:/@]+@"),
     "connection string carrying a password"),

    # Assignment of a credential-shaped name to a non-trivial literal.
    # `$password = $data['password']` is fine; `$password = 'hunter2xyz'` is
    # not. Requires 8+ chars to skip placeholders like '' and 'x'.
    #
    # The name may be quoted (`'password' =>`, `"db_pass":`), prefixed
    # (`DB_PASSWORD`, `dbPassword`) or suffixed (`api_key`, `secret_key`,
    # `aws_secret_access_key`), and `define('NAME', 'value')` is covered by the
    # conditional separator. A name followed by anything else (`password_label`,
    # `token_type`, `passport`) is not a credential name. The span replaced is
    # the `val` group only, so the surrounding code survives.
    ("credential-literal", _CREDENTIAL_LITERAL, "credential assigned to a string literal"),
]

# Patterns specific enough that a match is worth reporting even on a line that
# also says "example". The others are heuristics, and heuristics are what the
# placeholder suppression below exists to quieten.
#
# This split matters. Suppressing a whole LINE on the word "example" is
# fail-open: `$prod = "AKIA...."; // see example below` would sail through.
# A gate whose noise reduction can hide a real key is not a gate.
HIGH_CONFIDENCE = frozenset({
    "private-key", "aws-access-key", "google-api-key", "gcp-service-account",
    "slack-token", "github-token", "stripe-key", "openai-style-key", "jwt",
    "bearer-token", "connection-string", "aws-secret-key",
    "private-key-block", "twilio-api-key", "gitlab-token",
    "digitalocean-token", "shopify-token",
})

# Patterns whose match is a self-contained token that can be swapped for a
# placeholder without changing what the surrounding code means.
#
# Excluded on purpose:
#   private-key         the regex matches only the PEM header (a block with no
#                       END marker): the extent of the secret is unknown, so
#                       redacting the header would leave key material behind.
#                       A complete BEGIN…END block is `private-key-block`,
#                       which IS redactable whole.
#   gcp-service-account it matches a type marker, not the credential.
#   high-entropy        the run may BE the logic — a base64 constant the code
#                       depends on. Substituting it changes the program.
REDACTABLE = frozenset({
    "aws-access-key", "aws-secret-key", "google-api-key", "slack-token",
    "github-token", "stripe-key", "openai-style-key", "jwt", "bearer-token",
    "connection-string", "credential-literal", "private-key-block",
    "twilio-api-key", "gitlab-token", "digitalocean-token", "shopify-token",
})

# For patterns where only part of the match is the secret. `credential-literal`
# matches `$password = "…"` but only the quoted value may be replaced; swapping
# the whole match would delete the assignment.
SPAN_GROUP: dict[str, int] = {
    "credential-literal": _CREDENTIAL_LITERAL.groupindex["val"],
    "aws-secret-key": dict(
        (n, r) for n, r, _ in PATTERNS)["aws-secret-key"].groupindex["val"],
}

# A complete PEM private-key block. Spans lines, so it cannot live in PATTERNS
# (which are matched per line); scan() runs it over the whole content.
_PEM_BLOCK = re.compile(
    rb"-----BEGIN[ A-Z]*PRIVATE KEY-----.*?-----END[ A-Z]*PRIVATE KEY-----",
    re.DOTALL)

PLACEHOLDER = "__BIFROST_SECRET_{}__"
_PLACEHOLDER_RX = re.compile(rb"__BIFROST_SECRET_(\d+)__")

# Values that look like a credential but are the codebase talking about one
# rather than holding one. Applied to the MATCHED VALUE only — never to the
# line it sits on: a "sample" comment next to a real password must not hide it.
# Only ever silences the heuristic patterns.
_INNOCENT = re.compile(
    rb"""(?ix)
    example | sample | placeholder | dummy | changeme
    | your[_\-\s]? (?:\w+ [_\-\s])* (?:key|token|secret|password|pass)
    | my[_\-\s]? (?:\w+ [_\-\s])* (?:key|token|secret)
    | test[_-]?(?:key|token|secret) | fake | notarealkey
    | __bifrost_secret_\d+__
    | xxx+ | \.\.\.
    """
)

_B64ISH = re.compile(rb"[A-Za-z0-9+/_\-]{32,}={0,2}")


def _entropy(data: bytes) -> float:
    """Shannon entropy in bits per byte."""
    if not data:
        return 0.0
    counts: dict[int, int] = {}
    for b in data:
        counts[b] = counts.get(b, 0) + 1
    n = len(data)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _high_entropy_spans(line: bytes, threshold: float = 4.4
                        ) -> list[tuple[int, int]]:
    """
    Spans (within `line`) of long, dense, random-looking runs with no shape
    we recognise.

    Threshold is set high enough that base64-encoded English, minified code
    and long hex hashes of public data mostly stay below it. It will still
    miss short secrets; that is what the pattern list is for.

    A run that itself reads as a placeholder ("example", "xxx…") is skipped —
    judged on the run, not on the line around it.
    """
    spans = []
    for m in _B64ISH.finditer(line):
        token = m.group(0)
        if len(token) < 32:
            continue
        if _entropy(token) >= threshold and not _INNOCENT.search(token):
            spans.append(m.span())
    return spans


def _high_entropy_strings(line: bytes, threshold: float = 4.4) -> bool:
    return bool(_high_entropy_spans(line, threshold))


def scan(content: bytes, entropy: bool = True) -> list[Finding]:
    """
    Look for secrets. Returns findings, never the matched text.

    `entropy` disables the shapeless check, which is the one that produces
    false positives on minified assets and long hashes.

    The entropy check never fires on a run that a redactable finding already
    covers: such a secret is going to be substituted, and also blocking it
    would make redaction unreachable for every real vendor key.
    """
    findings: list[Finding] = []

    # Complete PEM blocks first: they span lines, and their base64 body must
    # not be re-reported line by line as entropy.
    pem_spans: list[tuple[int, int]] = []
    for m in _PEM_BLOCK.finditer(content):
        pem_spans.append(m.span())
        findings.append(Finding(
            "private-key-block", content.count(b"\n", 0, m.start()) + 1,
            "PEM private key block", span=m.span()))

    def in_pem(pos: int) -> bool:
        return any(s <= pos < e for s, e in pem_spans)

    offset = 0
    for lineno, line in enumerate(content.split(b"\n"), 1):
        covered: list[tuple[int, int]] = []
        for name, rx, hint in PATTERNS:
            for m in rx.finditer(line):
                g = SPAN_GROUP.get(name, 0)
                start, end = m.span(g)
                if name == "private-key" and in_pem(offset + start):
                    continue  # the header of a block already reported whole
                if name not in HIGH_CONFIDENCE and _INNOCENT.search(m.group(g)):
                    continue  # the value itself reads as a placeholder
                findings.append(
                    Finding(name, lineno, hint,
                            span=(offset + start, offset + end))
                )
                if name in REDACTABLE:
                    covered.append((offset + start, offset + end))
        if entropy:
            for s, e in _high_entropy_spans(line):
                a, b = offset + s, offset + e
                if any(a < ce and cs < b for cs, ce in covered + pem_spans):
                    continue
                findings.append(
                    Finding("high-entropy", lineno,
                            "long random-looking string with no recognised "
                            "shape"))
        offset += len(line) + 1  # +1 for the newline split consumed
    return findings


# ------------------------------------------------------- second pass: gitleaks

class Gitleaks:
    """
    gitleaks as a second, optional pass over what is about to leave.

    Heimdall's list is a floor kept by hand; gitleaks ships ~200 vendor
    rules kept by someone else. Measured against each other on 2026-12-12
    the two were complementary, not redundant: gitleaks caught Twilio,
    GitLab, DigitalOcean and Shopify tokens Heimdall missed (since added
    above), and Heimdall caught connection strings and `sk-proj-` keys
    gitleaks missed. So this runs AFTER Heimdall's redaction, over the exact
    text that would be sent, and never replaces it.

    It only ever blocks. Its findings carry no span this module could trust
    to substitute, and a substitution guessed from a rule name is how a
    placeholder ends up where a credential belongs.

    Same rule as the rest of the module: nothing it saw is kept. It runs
    with `--redact`, and only `RuleID` and `StartLine` are read from its
    report. The text goes in on stdin, so nothing touches the disk.

    Fail closed: if the binary is configured but crashes, times out or
    answers in a shape this does not understand, the result is a finding
    (`gitleaks-error`), not a pass. It costs ~0.7s per call, almost all of
    it start-up, which is why a payload is scanned in one invocation.
    """

    MODES = ("auto", "off", "required")

    def __init__(self, binary: str, config: Path | None = None,
                 timeout: float = 30.0) -> None:
        self.binary = binary
        self.config = config
        self.timeout = timeout
        self._version: str | None = None

    def __repr__(self) -> str:
        return f"<Gitleaks {self.binary}>"

    @classmethod
    def from_mode(cls, mode: str | None, root: Path | None = None
                  ) -> "Gitleaks | None":
        return cls.resolve(mode, root)[0]

    @classmethod
    def resolve(cls, mode: str | None, root: Path | None = None
                ) -> "tuple[Gitleaks | None, str | None]":
        """
        Build the pass for `BIFROST_GITLEAKS` = auto (default: use it if a
        usable gitleaks is on PATH), off, or required (raise if there is
        none). Returns the pass, or None and the reason it is off. A
        project's own `.gitleaks.toml` at `root` is honoured, allowlists
        included.

        "Usable" is checked, not assumed: gitleaks before the `stdin` command
        (Ubuntu's packaged 8.16, for one) exits 1 with an empty report on
        every call, which the fail-closed rule below would read as a failure
        -- under `auto`, that would turn an old package on PATH into a server
        that refuses every send.
        """
        mode = (mode or "auto").strip().lower()
        if mode not in cls.MODES:
            raise ValueError(f"BIFROST_GITLEAKS={mode!r}: expected one of "
                             f"{', '.join(cls.MODES)}")
        if mode == "off":
            return None, "BIFROST_GITLEAKS=off"
        binary = shutil.which("gitleaks")
        why = None
        if binary is None:
            why = "no `gitleaks` on PATH"
        elif not cls._has_stdin(binary):
            why = (f"{binary} is too old: it has no `stdin` command "
                   f"(needs gitleaks 8.19 or later)")
        if why is not None:
            if mode == "required":
                raise RuntimeError(
                    f"BIFROST_GITLEAKS=required but {why}; install a current "
                    f"gitleaks or set BIFROST_GITLEAKS=auto")
            return None, why
        config = None
        if root is not None and (Path(root) / ".gitleaks.toml").is_file():
            config = Path(root) / ".gitleaks.toml"
        return cls(binary, config), None

    @staticmethod
    def _has_stdin(binary: str) -> bool:
        try:
            r = subprocess.run([binary, "stdin", "--help"],
                               capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return False
        return r.returncode == 0

    def version(self) -> str:
        if self._version is None:
            try:
                r = subprocess.run([self.binary, "version"],
                                   capture_output=True, text=True, timeout=10)
                self._version = r.stdout.strip() or "unknown"
            except (OSError, subprocess.SubprocessError):
                self._version = "unknown"
        return self._version

    def scan(self, parts: list[tuple[str, str]]) -> list[Finding]:
        """
        `parts` is [(label, text)], e.g. ("", src), (" [context 0]", ctx).
        One invocation for all of them; line numbers are mapped back to the
        part each finding came from.
        """
        parts = [(label, text) for label, text in parts if text]
        if not parts:
            return []
        starts: list[int] = []   # first line (1-based) of each part
        line = 1
        chunks = []
        for _label, text in parts:
            starts.append(line)
            chunk = text if text.endswith("\n") else text + "\n"
            chunks.append(chunk)
            line += chunk.count("\n")
        cmd = [self.binary, "stdin", "--no-banner", "--redact",
               "--report-format", "json", "--report-path", "-",
               "--log-level", "error", "--exit-code", "1"]
        if self.config is not None:
            cmd += ["--config", str(self.config)]
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GITLEAKS_")}
        try:
            r = subprocess.run(cmd, input="".join(chunks).encode("utf-8"),
                               capture_output=True, timeout=self.timeout,
                               env=env)
        except subprocess.TimeoutExpired:
            return [_gitleaks_error(f"timed out after {self.timeout:g}s")]
        except OSError as e:
            return [_gitleaks_error(f"could not run: {e.strerror or e}")]
        if r.returncode not in (0, 1):
            return [_gitleaks_error(f"exit status {r.returncode}")]
        try:
            report = json.loads(r.stdout or b"[]")
            hits = [(str(f["RuleID"]), int(f["StartLine"])) for f in report]
        except (ValueError, TypeError, KeyError):
            return [_gitleaks_error("unreadable report")]
        if r.returncode == 1 and not hits:
            return [_gitleaks_error("reported leaks but listed none")]
        findings = []
        for rule, at in hits:
            i = max(k for k, st in enumerate(starts) if st <= max(at, 1))
            label = parts[i][0]
            findings.append(Finding(f"gitleaks:{rule}", at - starts[i] + 1,
                                    f"gitleaks rule {rule}{label}"))
        return findings


def describe_passes(external: "Gitleaks | None",
                    why_off: str | None = None) -> str:
    """One line for the startup banner and `status`: which passes run."""
    if external is None:
        return f"Heimdall only (gitleaks pass off: {why_off or 'not configured'})"
    cfg = f", config {external.config}" if external.config else ""
    return f"Heimdall + gitleaks {external.version()} ({external.binary}{cfg})"


def _gitleaks_error(why: str) -> Finding:
    # No line: the failure is the whole payload's. Blocks like any finding.
    return Finding("gitleaks-error", 0,
                   f"the gitleaks pass failed ({why}); failing closed")


def _external(external: "Gitleaks | None", src: str,
              context: list[str] | None, intent: str | None
              ) -> list[Finding]:
    if external is None:
        return []
    parts = [("", src)]
    parts += [(f" [context {i}]", c) for i, c in enumerate(context or [])]
    if intent:
        parts.append((" [instruction]", intent))
    return external.scan(parts)


def scan_payload(src: str, context: list[str] | None = None,
                 entropy: bool = True,
                 intent: str | None = None,
                 external: Gitleaks | None = None) -> list[Finding]:
    """Everything that would leave the machine, in one pass.

    `intent` is the instruction the caller typed: it goes to the worker as
    surely as the code does, so it is scanned by the same rules. `external`
    adds the gitleaks pass over the same text.
    """
    findings = scan(src.encode("utf-8"), entropy=entropy)
    for i, c in enumerate(context or []):
        findings.extend(
            Finding(f.pattern, f.line, f"{f.hint} [context {i}]")
            for f in scan(c.encode("utf-8"), entropy=entropy)
        )
    if intent:
        findings.extend(
            Finding(f.pattern, f.line, f"{f.hint} [instruction]")
            for f in scan(intent.encode("utf-8"), entropy=entropy)
        )
    findings.extend(_external(external, src, context, intent))
    return findings


def describe(findings: list[Finding], limit: int = 5) -> str:
    """
    A rejection message the orchestrator can act on without seeing a secret.
    """
    shown = "; ".join(str(f) for f in findings[:limit])
    more = f" (+{len(findings) - limit} more)" if len(findings) > limit else ""
    return (
        f"Heimdall blocked the send: {shown}{more}. "
        f"Nothing was transmitted. If this is a false positive, retry with "
        f"allow_secrets=true — that decision is recorded."
    )


# ------------------------------------------------------------------ redaction

class Vault:
    """
    Placeholder → original secret, held in memory for one round trip.

    Never printed, never logged, never serialised. `__repr__` is overridden
    because a Vault landing in a traceback or a debug print would undo the
    entire point of the gate.
    """

    __slots__ = ("_map", "_from_context", "_optional")

    def __init__(self) -> None:
        self._map: dict[bytes, bytes] = {}
        self._from_context: set[bytes] = set()
        # Placeholders for secrets the caller typed into the instruction. The
        # worker is under no obligation to repeat them (unlike a secret in the
        # block being rewritten, which must come back), but if it does, the
        # caller asked for that value, so it is put back like any other.
        self._optional: set[bytes] = set()

    def add(self, placeholder: bytes, secret: bytes,
            from_context: bool = False, optional: bool = False) -> None:
        self._map[placeholder] = secret
        if from_context:
            self._from_context.add(placeholder)
        if optional:
            self._optional.add(placeholder)

    def __len__(self) -> int:
        return len(self._map)

    def __bool__(self) -> bool:
        return bool(self._map)

    def placeholders(self) -> list[bytes]:
        """Only the ones that MUST be in the output — the src-derived ones."""
        return [p for p in self._map
                if p not in self._from_context and p not in self._optional]

    def optional_placeholders(self) -> list[bytes]:
        return list(self._optional)

    def context_placeholders(self) -> list[bytes]:
        return list(self._from_context)

    def __repr__(self) -> str:
        return f"<Vault {len(self._map)} secrets, contents withheld>"

    __str__ = __repr__


def redact(content: bytes, entropy: bool = True, vault: Vault | None = None,
           from_context: bool = False, start_index: int = 0,
           optional: bool = False
           ) -> tuple[bytes, Vault, list[Finding]]:
    """
    Replace every redactable secret with a placeholder.

    Returns the redacted content, the vault needed to put the secrets back,
    and the findings that could NOT be redacted — those still have to block,
    because for them substitution would either leave part of the secret
    behind or change what the code means.
    """
    findings = scan(content, entropy=entropy)
    redactable = [f for f in findings
                  if f.pattern in REDACTABLE and f.span is not None]
    blocked = [f for f in findings if f not in redactable]

    vault = vault if vault is not None else Vault()

    # Several patterns can match the same bytes (`password = "postgres://u:p@h"`
    # is a credential-literal AND a connection-string). Substituting each span
    # separately would splice into text an earlier substitution already
    # removed, so overlapping spans are merged first: one secret, one
    # placeholder, covering the union.
    merged: list[list[int]] = []
    for start, end in sorted(f.span for f in redactable):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    pieces: list[bytes] = []
    pos = 0
    for i, (start, end) in enumerate(merged):
        token = PLACEHOLDER.format(start_index + i).encode("ascii")
        vault.add(token, content[start:end], from_context=from_context,
                  optional=optional)
        pieces.append(content[pos:start])
        pieces.append(token)
        pos = end
    pieces.append(content[pos:])
    return b"".join(pieces), vault, blocked


def redact_payload(src: str, context: list[str] | None = None,
                   entropy: bool = True
                   ) -> tuple[str, list[str], Vault, list[Finding]]:
    """
    Redact everything that would leave the machine.

    Context is redacted into the SAME vault but marked as context-derived,
    which is what lets restore() tell the two apart. That distinction is the
    point: a placeholder from `src` belongs back in the file, while one from
    an exemplar appearing in the worker's output means it copied a credential
    out of a neighbouring file into a new one. Restoring that would be
    obediently propagating a secret.
    """
    red_src, red_ctx, _intent, vault, blocked = redact_payload_full(
        src, context, None, entropy=entropy)
    return red_src, red_ctx, vault, blocked


# Placeholder numbering: src from 0, context from 1000 (100 apiece), and the
# instruction from here. Disjoint, so one vault can hold all three.
_INTENT_INDEX = 900


def redact_payload_full(src: str, context: list[str] | None,
                        intent: str | None, entropy: bool = True,
                        external: Gitleaks | None = None
                        ) -> tuple[str, list[str], str | None, Vault,
                                   list[Finding]]:
    """
    `redact_payload` plus the instruction the caller typed, which goes to the
    worker as surely as the code does.

    The instruction's secrets share the vault but are marked optional: the
    worker need not repeat them, and if it does they are restored — it was
    the caller who put that value in the request.

    `external` (gitleaks) runs last, over the REDACTED text — what would
    actually be sent — and anything it finds is added to the blocking list.
    It is skipped when Heimdall already blocks: the send is refused either
    way, and the pass costs ~0.7s.
    """
    vault = Vault()
    red_src, vault, blocked = redact(src.encode("utf-8"), entropy=entropy,
                                     vault=vault)
    red_ctx: list[str] = []
    for i, c in enumerate(context or []):
        rc, vault, b = redact(c.encode("utf-8"), entropy=entropy, vault=vault,
                              from_context=True, start_index=1000 + i * 100)
        red_ctx.append(rc.decode("utf-8"))
        blocked.extend(
            Finding(f.pattern, f.line, f"{f.hint} [context {i}]", f.span)
            for f in b
        )
    red_intent = intent
    if intent:
        ri, vault, b = redact(intent.encode("utf-8"), entropy=entropy,
                              vault=vault, start_index=_INTENT_INDEX,
                              optional=True)
        red_intent = ri.decode("utf-8")
        blocked.extend(
            Finding(f.pattern, f.line, f"{f.hint} [instruction]", f.span)
            for f in b
        )
    out_src = red_src.decode("utf-8")
    if not blocked:
        blocked.extend(_external(external, out_src, red_ctx, red_intent))
    return out_src, red_ctx, red_intent, vault, blocked


def mask(text: str, entropy: bool = True) -> tuple[str, bool]:
    """
    `text` with every redactable secret replaced by a placeholder, for the
    places that STORE what was typed (the patch log) rather than send it.
    The second value is True when something that cannot be redacted remains:
    the caller must then not store the text at all.
    """
    masked, _vault, blocked = redact(text.encode("utf-8"), entropy=entropy)
    return masked.decode("utf-8"), bool(blocked)


class RestoreError(RuntimeError):
    pass


def restore(content: bytes, vault: Vault) -> bytes:
    """
    Put the secrets back. Raises rather than returning partial output.

    Every placeholder must come back exactly once. A missing one means the
    worker dropped, reformatted or rewrote it, and writing that to disk would
    put `__BIFROST_SECRET_0__` into production source — destroying a live
    credential silently, since the code still compiles and nothing fails
    until something stops connecting. That is strictly worse than refusing.

    Duplicates are refused too: a worker that copied the line has changed the
    program in a way nobody asked for, and quietly writing the same secret
    twice is not a decision this function gets to make.
    """
    smuggled = [t.decode() for t in vault.context_placeholders()
                if t in content]
    if smuggled:
        raise RestoreError(
            f"the worker copied {len(smuggled)} redacted secret(s) out of the "
            f"reference material into its output ({', '.join(smuggled[:3])}). "
            f"Nothing was written — that is a credential being propagated, "
            f"not a patch."
        )

    missing, duplicated = [], []
    for token in vault.placeholders():
        n = content.count(token)
        if n == 0:
            missing.append(token.decode())
        elif n > 1:
            duplicated.append(f"{token.decode()}×{n}")

    if missing or duplicated:
        parts = []
        if missing:
            parts.append(f"{len(missing)} placeholder(s) did not come back: "
                         + ", ".join(missing[:4]))
        if duplicated:
            parts.append("duplicated: " + ", ".join(duplicated[:4]))
        raise RestoreError(
            "; ".join(parts)
            + ". Nothing was written — restoring a partial result would put a "
              "placeholder where a live credential belongs."
        )

    out = content
    for token in vault.placeholders() + vault.optional_placeholders():
        out = out.replace(token, vault._map[token])

    # Belt and braces: no placeholder of ours may survive into the file.
    leftover = _PLACEHOLDER_RX.search(out)
    if leftover:
        raise RestoreError(
            f"a placeholder survived restoration ({leftover.group(0).decode()}); "
            f"refusing to write."
        )
    return out
