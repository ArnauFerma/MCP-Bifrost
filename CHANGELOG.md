# Changelog

Kept by hand, in the same spirit as the rest of the documentation: what
changed, and why it was wrong before.

Versions follow [semantic versioning](https://semver.org/). Dates are the day
the version was tagged.

## 0.2.0 — 2026-12-12

The first release published since 0.1.8 (and to PyPI since 0.1.5): it
carries 0.1.10 to 0.1.13 below, which were developed but never released,
plus everything in this section. The minor bump marks the scale — Java and
JavaScript, named worker entities, Vör and the central collector, and the
gitleaks pass. From this version a GitHub release publishes to PyPI and the
MCP registry (`.github/workflows/publish.yml`).

### Changed — the project lives at ArnauFerma/MCP-Bifrost

The `FixemBCN` GitHub account no longer exists; the repository moved to
`ArnauFerma/MCP-Bifrost` and the old URLs only redirect. Every link,
`pyproject.toml`'s URLs and `server.json` now point at the new home, and
**the MCP registry name changes to `io.github.ArnauFerma/mcp-bifrost`**: the
registry authenticates a namespace by the GitHub account that owns it, so
`io.github.FixemBCN/…` can no longer be published to. That old entry stays
at 0.1.5. The PyPI package name, `mcp-bifrost`, is unchanged.

### Added — gitleaks as Heimdall's optional second pass

Heimdall's pattern list is kept by hand. Run side by side with gitleaks
8.30.1 on secrets with valid shapes, the two turned out complementary:
gitleaks caught Twilio, GitLab, DigitalOcean, Shopify, Postman and Slack app
tokens that Heimdall would have sent; Heimdall caught connection strings
with a password and `sk-proj-` keys that gitleaks let through.

- **Four new Heimdall patterns**, redactable and high-confidence:
  `twilio-api-key`, `gitlab-token` (`glpat-`, `gldt-`, `glptt-`, `glrt-`),
  `digitalocean-token` (`dop_v1_`, `doo_v1_`, `dor_v1_`), `shopify-token`.
  No added cost.
- **gitleaks pass** (`heimdall.Gitleaks`): when a usable gitleaks is on
  PATH, it scans the already-redacted text right before every worker call
  (write, read, generation and review paths) and blocks on any finding,
  reported as `gitleaks:<rule>` under the `heimdall` gate. It runs with
  `--redact`, reads only rule and line, takes its input on stdin, and fails
  closed (`gitleaks-error`) on a crash, timeout or unreadable report. It is
  skipped when Heimdall already blocks. It costs ~0.7s per call.
- **`BIFROST_GITLEAKS`** = `auto` (default), `off` or `required` (refuse to
  start without one). A project `.gitleaks.toml` is honoured. The startup
  line and `status` report which passes run and, if gitleaks is off, why.
- **An old gitleaks is detected, not trusted.** Ubuntu's packaged 8.16 has no
  `stdin` command (added in 8.19) and exits 1 with an empty report on every
  call. Fail-closed would have read that as a failure and refused every
  send, so `auto` now probes `gitleaks stdin --help` first and leaves the
  pass off, with the reason, when it fails.
- The test suite sets `BIFROST_GITLEAKS=off` for the servers it starts.
  `tests/test_gitleaks.py` builds the pass explicitly, mostly against a fake
  binary that can crash and time out on demand, and once against the real
  binary. Each test was seen to fail against deliberately broken code (20
  mutations). CI's full job installs gitleaks 8.30.1, pinned by sha256.

### Added — consent hardening for Vör

- **Agent hook.** `hook-guard` now denies `Edit`/`Write`/`MultiEdit`/`NotebookEdit`
  of any `vor-consent.json` and `Bash` commands that mention it or run
  `vor on|enable|forget` (also `mcp-bifrost-vor ...`); the one-shot override does
  not apply. Other `Bash` calls get the neutral answer, no reminder. `init-hook`
  also wires `Bash` and `MultiEdit|NotebookEdit` matchers. A guard against agents,
  not a boundary against someone with shell access.
- **Consent trail.** The consent file now keeps the exact text shown. Sync ships
  the record (`consents` table: project, agreed_at, text_sha256, text, store,
  central_url, os_user) before the training rows, once per distinct
  (sha, agreed_at). The collector stores it in ops.db (`consents`, per machine,
  checked `sha256(text) == text_sha256`), refuses (409) interactions of a project
  without a consent record and outcomes of an unknown interaction, deletes it with
  `delete_project`, and the summary page shows "consent since ..." per project.
  Rows already on a server are untouched.

### Changed — the collector's training tables are insert-only

- **`interactions` can no longer be overwritten.** A row is inserted by its
  random `uid` and a re-sent uid changes nothing (as `outcomes` already
  behaved), so a second machine cannot rewrite another's data. What changed
  after a record was made travels as an event: `vor.update_applied` now also
  appends an `applied` event, `vor export` lets it supply `applied.patch` /
  `applied.files_after`, and sync ships interactions once, by rowid (an old
  `stamp\trowid` mark is read as its rowid).

### Added — `vor forget`, and deleting a project properly

- **`vor forget [--local]`** deletes a project's Vör data: the collector's rows
  first (`POST /forget`, machine token), then the consent file and
  `.bifrost/vor.db` here. It needs a terminal (no bypass, like `vor on`); if
  the collector fails nothing is deleted. `history.db` is not touched.
- **`POST /forget`** only for a project the calling machine has itself sent
  rows for (`project_machines` in `ops.db`, filled on every ingest and
  backfilled from existing rows).
- **Bug fixed:** `delete-project` left a project's `outcomes` rows behind
  (verify summaries). One function, `delete_project`, now serves the admin
  command and the route; the command prints the counts and asks `[y/N]`
  (`--yes` when there is no terminal).

### Changed — safer URLs, no redirects

- `http://` is accepted only for loopback, Tailscale (100.64.0.0/10,
  `*.ts.net`); anything else needs `https://`. Sync, `vor forget` and the
  health check never follow a redirect.

### Removed — migration and development paths

- The collector's shared-token (`--token-env`) and no-token modes, bare-string
  token entries, `migrate-store`, `insert_rows`; it refuses to start with no
  registered token. `mcp-bifrost-sync --legacy-db/--project-name`, the
  content-derived uid/eid fallbacks, and the old `active.vor` marker notice.
- `deploy/collector/compose.yaml` and `.env.example`: `install.sh` is the only
  install path. One port everywhere, 8797; the base image is pinned by digest;
  no personal address is left in the tracked files.

---

## 0.1.13 — 2026-09-06

### Added — named worker entities, ordered per role

Until now a single worker, built from three environment variables at one
call site in `server.py`, served every call. This release adds
`mcp_bifrost/entities.py`: named entities in a TOML file, an ordered
preference list per role, and fallback between them.

- **`.bifrost/entities.toml`** declares `[entities.<name>]` tables
  (`base_url`, `model`, and optionally `api_key_env`, `timeout`, `enabled`)
  and a `[roles]` table mapping each of `transform`, `query` and `review` to
  an ordered list of entity names.
- **`WorkerPool`** implements the same `run(payload) -> WorkerResult`
  protocol as the existing worker, so it drops into the single construction
  site and `engine.py`'s ten-odd call sites were untouched by the change.
- **`mcp-bifrost-worker`** (`init | list | use | enable | disable`) reads and
  edits that file. Like `mcp-bifrost-status` it never constructs a worker, so
  it needs no API key to print what is configured.

**Role assignment, not failover, is the reason this exists.** `worker.py` has
had three modes since 0.1.9 — `transform`, `query` and `review` — with
genuinely different requirements, and no way to point them at different
models. The `review` mode backs the semantic-review gate, whose entire job is
to catch a worker silently dropping logic; running it on the same model that
wrote the code, or on a weaker one, makes it a rubber stamp. That was not
expressible before and now is.

### Added — scheduled reachability probing, so a switched-off machine costs one check rather than a timeout per call

Fallback alone was not enough. With a local endpoint first in a role's order,
every call made while that machine was off paid its full connect timeout
before falling back, and the only remedy was to edit the configuration and
restart the server.

The pool now probes reachability **once at the start of a session, then every
ten dispatches** (`PROBE_INTERVAL`), and skips entities it has seen fail.
That interval is the tradeoff, stated plainly: probing every call would spend
a round trip each time; probing never is where this started. Once plus every
tenth costs roughly a tenth of a round trip per call, and a machine that
comes back online is picked up again with no restart.

The probe is a `GET {base_url}/models` with a 5-second timeout
(`PROBE_TIMEOUT_S`), deliberately far shorter than a worker call because it
only asks whether anything is listening. It never sends a completion and
never spends worker tokens. Three states are distinguished — `up`, `down`
(nothing usable came back) and `error` (answered with an HTTP status) —
because a refused connection and a 401 have different fixes.

**The probe is advisory, never authoritative.** It checks a different
endpoint than the one that does the work, so when every candidate for a role
looks down the pool tries them anyway and lets the real call produce the real
error. A gateway serving completions but not listings must not be able to
take the whole pool offline on the strength of a check that proves nothing
about the real path.

Only probing that is actually needed happens: an entity that is not a
candidate for the role being dispatched is never probed at all, and
`probe_interval=0` disables the mechanism entirely, which is what the tests
use so none of them touches a network.

### Added — a `health` table, because `patches` structurally cannot hold this

An endpoint that was never reachable produced no patches, so the previous
release's `entity` column could not see it: the pool fell over and the
attempt left no trace anywhere but stderr. `health` records `entity`,
`state`, `detail` and `ms` per transition, `mcp-bifrost-status` renders it
under **Worker health**, and it is the only place a machine that was off all
afternoon appears at all.

Two deliberate choices. A separate table, because a probe is not a patch and
mixing them would corrupt every per-patch aggregate in `status.py`. And only
state *changes* are written — a row per probe would make the table grow with
traffic rather than with events, burying the one thing it exists to show.

### Added — `mcp-bifrost-worker add`

Adding an entity previously meant hand-editing the TOML. `add NAME
--base-url URL --model M [--api-key-env VAR] [--timeout N] [--disabled]`
creates the file when there is none (with all three roles pointing at the new
entity, since a configuration whose only entity is unused would be useless),
and otherwise adds to the existing one **without touching `roles`** — adding
an endpoint must never silently start routing work to it. It refuses to
redefine an existing name, and when the new entity ends up in no role it says
so and prints the `use` command that would wire it in.

### Added — `entity` column on the operational log, ahead of the feature that needs it

`patches` records tokens, timing, gate outcome and a prompt fingerprint, but
not which model produced the row. With one worker that was redundant. With a
pool it is load-bearing: a rejection rate grouped only by `(porta,
prompt_ver)` silently averages two models together, and a run that produced
such rows cannot be re-attributed afterwards.

The column was therefore added and wired through `WorkerResult` *before* the
pool that makes fallback possible, so no run ever produces rows that cannot
be attributed. `mcp-bifrost-status` grew a "By entity" section and a
gate × entity detail table, both suppressed when the log contains only
unattributed rows, so existing logs print exactly as before.

### Why fallback is deliberately narrow

`WorkerResult` gained a `failure_kind` of `"transport"` or `"content"`, and
the pool falls over **only** on `"transport"` — a refused connection, a
timeout, an HTTP error. A `"content"` failure is returned to the caller
unchanged.

The distinction is the point. A content failure is the model being bad, not
the endpoint being down; silently retrying it on a stronger model would hide
a quality problem behind a larger bill, and the gates plus the bounded retry
added in 0.1.11 already handle a bad response. Falling over on both would
have been one line shorter and would have made the local-worker measurement
this project still owes itself impossible to read.

Every fallback is recorded in the log's `entity` column, warned once to
stderr, and surfaced once per process in the tool response — the same
once-per-process shape `vor.warning_banner` uses, and for the reason its
docstring gives.

### Precedence, stated loudly

If `BIFROST_WORKER_BASE_URL` or `BIFROST_WORKER_MODEL` is set, the
environment wins **wholesale** and the file is ignored entirely. That keeps
every existing installation working untouched and gives CI a one-line
override. `mcp-bifrost-worker list` reports when it is happening and prints
both the effective configuration and the ignored one, because a silent
override is the failure class this project refuses to ship.

API keys are referenced by environment-variable *name* only, never by value:
a configuration file pleasant to edit is a configuration file that eventually
gets committed.

### Measured — the first local worker, which is why the fallback rule matters

`qwen2.5-coder:7b` (Q4_K_M) over Ollama on a LAN machine, run against this
repository's own Python with `calibratge/calibra.py`. Eight of nine cases
completed before a wall-clock limit, and they split by task class:
**identity 3/3 byte-identical, guard 3/3 applied, docblock 0/3.** All three
docblock failures were caught by gates — one lost lines, one produced
unparseable code, one did both — so nothing reached disk, but a third of the
task classes failed outright. Valid JSON and unfenced output on 8/8, because
Ollama compiles `response_format: {"type":"json_object"}` into a grammar
constraint. Latency: 6.9–8.6 s warm on a two-line function, 36 s cold, over
a minute per case on real 6–56 line methods, against DeepSeek's 2.6 s mean.

This is the first entry in the README's worker-compatibility table other
than DeepSeek, and it is the concrete argument for the fallback rule above:
a local worker that fails a whole task class is exactly the thing you need
the log to attribute, and exactly the thing a failover on content failures
would have hidden.

### Fixed — two defects found by writing the tests, not by reading the code

- `load()` accepted a file whose entities were declared under a mistyped
  top-level table (`[entity.x]` rather than `[entities.x]`), producing a
  roster with zero entities that then fell through to the environment default
  without a word — precisely the silent substitution this module exists to
  prevent. Unknown top-level tables and a file declaring no entities are now
  both hard errors. `tests/test_entities.py` records the typo that caused it.
- The pool notice added to `server.py` initially interpolated a bound method
  instead of calling it, and passed the suite only because every worker
  double in the tests lacks a `notice` attribute, so the branch was never
  taken. Both the engine and the worker lookups are now defensive.

---

## 0.1.12 — 2026-09-03

### Added — the Tier 1/2 items from an independent second-round delegation
review (`brainstorm/delegation-surface-2.md`)

An Opus review of what else could be delegated to the worker through
bifrost, done independently of the author, found the remaining surface was
narrow: not a new kind of task, but existing gate/retry/fan-out machinery
wired to only some of the paths that could use it. Every Tier 1 and Tier 2
item it named was implemented in this release:

- **`verify` on `fix_range`, `insert_symbol` and `insert_case`**, which
  previously had no way to be gated on a caller-supplied check at all —
  `fix_range` most of all, since it already skips extraction, gate 2 and
  the post-write symbol-set check, leaving `verify` as the only gate that
  restores parity with `fix_symbol`. Forwarded through `patch_group`'s
  dispatch table too.
- **Retry widened past `verify`** to every gate whose message names
  something a second attempt can act on: `syntax`, `single_symbol`,
  `symbol_set`, `case_set`, `substance`, the new `new_calls` gate below,
  and (`create_file` only) `nonempty`. Still never retried: `heimdall`,
  `heimdall-restore`, `budget`, `offsets` (the file changed underneath us —
  re-resolve, don't regenerate), and `extraction` (our own bug, not the
  worker's). Shared `_reject()` closure and a module-level
  `_RETRIABLE_GATES` set in `_run`, `_generate` and `_insert_case`.
- **`summarise_files`**, a multi-file fan-out for the one read-only tool
  that costs zero adapter calls per file in every language —
  `describe_symbol`/`classify_symbols` were deliberately left single-target
  for now, since their fan-out needs the symbol enumeration to run inside
  the worker-call pool or Java's cost is dominated by a serial scan
  (measured, not assumed, in `brainstorm/calibration-java.md`).
- **The worker's own `why`, surfaced on a successful write** —
  `Outcome.why`, shown as `OK +3/-1 — worker: <claim>`, explicitly labelled
  as the worker's self-report rather than this tool's verdict, since no
  gate checks it.
- **One `verify` per batch on `fix_symbols`**, not per target, with
  whole-batch rollback reusing `patch_group`'s existing `_abort` — which
  symbol broke the check is left to the caller to localise by re-running
  half the batch, rather than building a bisection with an unbounded worst
  case into the gate.
- **`gates.check_new_calls_exist`**, the gate 1 narrowing
  `docs/architecture.md` §5 named and never built: does a call the block
  *introduced* (not one it merely kept) name something the file's own
  symbol map already knows about. Wired as `Engine(callee_gate=False)` /
  `BIFROST_CALLEE_GATE`, off by default like `substance_gate` — its
  false-positive rate on real code (inherited methods, dynamic dispatch)
  has not been measured yet.
- **Fixed: Vör's `gate_outcome`/`porta` columns were never written.** The
  one call site recording a worker interaction fired before any gate had
  run, so every row in the training corpus was unlabelled and the label
  `training-data-format.md` says filtering depends on was computed a few
  lines later and dropped. `vor.record_interaction` now returns the row
  id; a new `vor.update_outcome` labels it once the gate's decision is
  known, wired at all eight call sites in `engine.py`.

Tests: `tests/test_tier_upgrades.py` (new), `tests/test_vor.py`,
`tests/test_server.py`.

---

## 0.1.11 — 2026-09-03

### Added — bounded retry on a `verify` failure

`brainstorm/delegation-surface.md` §5 named this the natural next step
once `verify` existed (v0.1.7): a failed check has one piece of
information the worker did not have on its first try — what the check
actually complained about — so instead of returning the failure straight
away, `fix_symbol`/`fix_range`'s shared `_run` and `create_file` now hand
the command's own output back as extra context and try again, up to
`Engine(verify_retries=2)` more times (the constructor default; `0`
restores the exact original one-shot behaviour). Every other gate
(heimdall, single-symbol, substance, semantic review, symbol-set) still
returns immediately with no retry — only a `verify` failure retries,
because it is the only one that hands back a reason a second attempt could
act on. The file is reverted between attempts exactly as it already was on
a single failure, so a retried `fix_symbol` re-applies against the
original bytes rather than compounding onto a bad write.
`tests/test_verify.py`.

This closes the gap the document's own framing named: "the natural next
step, if it is wanted, is a bounded retry... a loop with a counter and a
gate at the end of each pass." The other item that document left open —
measuring how often generated tests survive `verify` at all — is unrelated
and still pending real worker use (see `CLAUDE.md`).

---

## 0.1.10 — 2026-08-29

### Added — `status`, a read-only tool for "is this thing actually working"

Installed live for the first time this session (`.mcp.json` pointed at this
checkout, a real `DEEPSEEK_API_KEY` wired in), the natural next question was
"how would I know it's doing anything?" — every other tool answers one
patch at a time; nothing reported the aggregate.

`status` reads the same operational log every other tool already writes to
— no worker call, no gate, nothing new recorded — and reports: calls made,
tokens spent, estimated orchestrator-context tokens saved (the same upper-
bound formula `calibratge/registre.py` uses, now shared from
`mcp_bifrost/status.py` so the two cannot drift), rejections grouped by
gate, pass rate by `prompt_ver`, remaining `Budget`, which worker/endpoint
is configured, and how long this connection has been up. `session_only`
narrows it to the current connection; the default also shows the whole log.

Consolidating the saving formula into a shipped module (rather than leaving
it duplicated in `calibratge/registre.py`, which is dev-only tooling not
part of the installed package) turned up the same class of bug 0.1.9 fixed
in `classify_symbols`: nothing had exercised `estimated_saving` against a
row with a present-but-NULL byte column until this report tried to sum one.
Fixed in the shared function directly, with a test that reproduces it
(`tests/test_status.py`), so `classify_symbols`' equivalent fix in log.py
0.1.9 stops being the only thing standing between a NULL column and a crash.

### Fixed — six findings from a `/code-review` pass, planned in
`brainstorm/outstanding-bugs-fix-plan.md` and applied in that order

- **`PatchLog`'s schema migration was a check-then-act.** Two server
  processes opening the same pre-`prompt_ver` `.bifrost/history.db` could
  both see the column missing and both run `ALTER TABLE ... ADD COLUMN`; the
  loser crashed the whole server on `duplicate column name`. Now the
  duplicate-column error is caught and treated as the race's correct
  outcome — the column exists, which is all the migration wanted — while
  any other `OperationalError` still propagates. `tests/test_log.py`.
- **`hooks.py`'s deny gate silently failed to fire for a relative path with
  no `cwd` in the payload.** An unresolved relative path has an empty
  `.parents`, so the `.mcp.json` walk only ever checked one directory and
  the scope check failed for every file not sitting at the repository root
  — exactly the edits the gate exists to block. Falls back to this
  process's own `cwd` when the payload has none, then resolves the path
  before the walk. `tests/test_hooks.py`.
- **`semantic_review` and `substance_gate` were unreachable from the
  installed server.** Both were documented as `Engine(...)` constructor
  arguments, but `server.py`'s `main()` hardcoded `Engine(worker, DB_PATH)`
  with no way to pass either from a `.mcp.json` `env` block. Added
  `BIFROST_SEMANTIC_REVIEW` and `BIFROST_SUBSTANCE_GATE` (`server.py`'s
  `_flag()`); both default off, so behaviour is unchanged unless set.
  `tests/test_server.py`. README, the manual, the comparison doc and this
  changelog's own 0.1.9 entry now name the env var alongside the
  constructor argument.
- **The read-only tools (`describe_symbol`, `summarise_file`,
  `classify_symbols`) were stricter than the write path for identical
  input.** They refused outright on any Heimdall finding, where `fix_symbol`
  and friends redact a redactable secret to a placeholder and send the rest.
  A secret the write path would have handled safely made the lower-risk
  read tools the ones that blocked. Both read paths now share `Engine.
  _screen_read`, `_run`'s posture minus the return leg — a placeholder is
  never restored into a prose answer, because that would put the credential
  into the orchestrator's context, the one place Heimdall exists to keep it
  out of. An unredactable finding (a PEM private key header, say) still
  blocks. This changes the contract for a redactable secret: three existing
  tests that asserted the old blocking behaviour were rewritten, not
  deleted, to assert the new one. `tests/test_delegation_surface.py`.
- **`classify_symbols` never logged its own rejections.** A Heimdall block
  or a worker failure inside one symbol's classification surfaced only in
  the tool's own return message, never as a row in the operational log —
  so `status`'s "top rejections" line, and `registre.py`'s gate breakdown,
  silently undercounted this tool's failures, and a failed call's tokens
  escaped the budget entirely. Fixed alongside the read-path redaction
  change above, since both touch the same `one()` closure: rejections are
  now collected off the worker-pool thread (SQLite forbids a cross-thread
  connection) and logged with the gate that caused them, and a failed call
  now spends its budget. `tests/test_delegation_surface.py`.
- **`registre.py` duplicated aggregation `status.py` already centralises.**
  The finding that reported this named the wrong file — `calibra.py`
  aggregates per-case calibration booleans, not log rows, and stays
  untouched — but `registre.py`'s jobs/gate/prompt-version reporting really
  was the same arithmetic as `status._summarise`/`format_alltime`, printed
  with different padding. `registre.py` now translates its own column
  vocabulary back to the log's (`_as_log_rows`) and calls `format_alltime`
  directly; its output wording changes slightly (`saved (est.)` for
  `estimated saving`, `time in worker` for `time`) with no downstream
  parser affected. `format_alltime` gained a `detail` flag, off by default,
  so `status` and `statuscli.py`'s output is unchanged, and a new gate ×
  prompt-version cross-tab (`status._summarise`'s `by_gate_pv`) that
  `registre.py` renders and the live tools do not. Also fixed: the
  "All-time" header claimed "1 session(s)" for rows with no `session`
  column at all, which is every row `registre.py` reads. `tests/
  test_registre.py`.

### Added — the delegation surface, widened per brainstorm/delegation-surface.md

Everything the worker did until now was writing a block someone else had
already decided to write. This release moves four more tasks onto it,
without changing the trust model: every new call keeps the same one-shot
`payload → Heimdall → worker` shape the write tools already use, so Heimdall
covers it by construction.

**`describe_symbol` / `summarise_file`** — read-only. The gate apparatus in
`gates.py` exists to protect the file; a call that writes nothing needs none
of it, only Heimdall, because the code still leaves the machine to be read.
The worker reads a symbol or a file in its own cheap tokens and answers in a
few sentences the orchestrator never had to load the body for.

**`classify_symbols`** — filter or classify every symbol in a file by one
yes/no question ("which of these methods touch the database?"). Symbols are
enumerated for free (the language's own parser, no API cost); the worker
judges each in parallel, reusing `fix_symbols`' fan-out, and only a list of
matching names comes back.

**Semantic review** (`Engine(semantic_review=True)`, or `BIFROST_SEMANTIC_REVIEW=1`
for the installed server, which has no constructor to pass an argument to) —
the worker-judged alternative to `check_substance` (gate 3), which has stayed
off by default since 0.1.0 because a regex cannot tell a dropped `if` branch
from a refactor. This asks a model instead, in a second call that never sees
the first one's reasoning — a worker marking its own homework is not a gate.
Fails closed: a broken review call rejects the write rather than passing it
through, the opposite posture from `check_substance`'s fail-open default,
because absence of a verdict is not evidence either way and "nothing reaches
disk until a gate that can fail says so" means silence does not count as one.

Both `semantic_review` and `substance_gate` shipped reachable only from
`Engine`'s constructor, with no way to turn either on for the installed
server started from a `.mcp.json` entry — an env var (`BIFROST_SEMANTIC_REVIEW`,
`BIFROST_SUBSTANCE_GATE`) closes that gap; see `mcp_bifrost/server.py`'s
`_flag()`.

**`prompt_ver`** — every worker call now fingerprints the exact system
prompt it used (`worker.prompt_version()`, a hash, not a hand-maintained
number that goes stale the first time someone forgets to bump it) and logs
it alongside `porta`. `calibratge/registre.py` groups rejections by gate ×
prompt version and reports pass rate by prompt version, which is what turns
"did tightening rule 7 reduce the indentation failures?" into a query
instead of a guess. Existing databases migrate the new column on next open;
`registre.py` itself degrades gracefully against one that has not been
reopened yet.

Test generation gated by `verify` (`create_file(model_from=..., verify=...)`)
needed no new code — it shipped in 0.1.7 — only real use to measure whether
the worker's tests survive the gate often enough to repay the round trip.
That measurement could not be run in this environment (no worker credentials
configured) and is left for the first session that has them.

### Fixed — `registre.py` crashed on a row with no byte counts

`saving()` computed `e.get("src_b", 0) + e.get("out_b", 0)`, which only
supplies the default when the key is *absent*. A column that exists but was
never set on a given row comes back from sqlite as `None`, not absent, and
`classify_symbols`'s first log entries were exactly that — read-only, so
nothing populated `src_b`/`out_b` — which crashed the whole report on
`None + None` the first time one reached it. Both sides fixed: the missing
columns are now recorded, and `saving()` no longer assumes `.get`'s default
covers a `NULL` value.

Deliberately not delegated, and why: choosing which symbols need a change
(no gate catches a silent omission), writing the instruction (that is the
orchestrator's understanding of the ask), `docgen` prose (would contradict
"never invents anything"), and multi-turn autonomous editing (breaks the
one-call-one-patch trust model Heimdall relies on). See
`brainstorm/delegation-surface.md` §4 for the full reasoning.

## 0.1.8 — 2026-08-29

### Changed — the hook gates the case the reminder kept losing: editing an adapted file

0.1.7 denied one shape, a `Write` creating a new file among established
siblings. Everything else — every `Edit` — still got `additionalContext`
and nothing more. A second field session showed what that costs. Working in
a project with this server configured, the orchestrator was asked directly
whether it was using the tools, admitted it was not, loaded the schemas,
made exactly one `fix_symbols` call, and then hand-edited a new switch
case, two new functions beside existing ones and two full method rewrites
in `.php` files — with the reminder firing on every one of those calls.

The lesson is not that the reminder was badly worded. It had already been
read, agreed with, and acted on once in that same session. Advisory text
does not survive the next decision, so the gate stops depending on it.

`hook_guard` now denies a second trigger: any `Edit` or `Write` to an
**existing** file whose extension this server adapts (`ADAPTED_EXTENSIONS`,
currently `.php` and `.py`), when the file sits inside a project whose
`.mcp.json` registers a server named `bifrost`. The
`permissionDecisionReason` maps each edit shape to the tool that does it —
`insert_case`, `insert_symbol`, `fix_symbol`, `fix_symbols`, `fix_range`,
`patch_group` — rather than saying "use bifrost", and reminds the reader
the gate applies to every later edit in the session, not just this one.

Two things keep this from being a nuisance:

- **Scope is read off disk.** `_bifrost_project_root` walks up from the
  target for a `.mcp.json` that actually declares this server. A `.php` or
  `.py` file in a project that never configured mcp-bifrost is never
  blocked, so the hook is safe to install globally (`init-hook --global`).
  Detection is by configuration rather than a live connection because a
  `PreToolUse` hook is a short-lived process with no view of the client's
  MCP session.
- **There is an exit.** `touch <project>/.bifrost/hook-override` lets the
  next manual edit through and is consumed on use, so it buys one edit and
  not a silent session-wide opt-out. A gate with no exit is one that gets
  removed wholesale the first time it is wrong.

`ADAPTED_EXTENSIONS` is duplicated in `hooks.py` rather than imported from
`engine.ADAPTERS`, because this module loads on every `Edit` and `Write` in
the session and `engine` pulls the worker, the gates and the patcher in
behind it. `AdaptedExtensionsSyncTests` asserts the two stay equal, so
adding an adapter and forgetting the constant fails a test instead of
quietly leaving the new language ungated.

### Fixed — the new-file gate denied extensions `create_file` cannot produce

0.1.7's sibling gate keyed on "three or more files share this extension"
without asking whether the extension was one this server adapts. Writing a
new `.md` file into a directory of other `.md` files was therefore denied
outright and told to use `create_file`, which has no Markdown adapter and
would have rejected it — a block with no way through it. Found while
testing the 0.1.8 gate against a real project, where it blocked an ordinary
planning document. The gate now requires `ADAPTED_EXTENSIONS` as well.

---

## 0.1.7 — 2026-08-27

### Changed — RF-13: the hook gates the one mechanical case, and stops arguing against itself

Field evidence from a full build session on another project (Argos,
2026-08-27): 54 files created, 2 via Bifrost (3.7%), zero
`fix_symbol`/`fix_symbols`/`patch_group`/`insert_symbol`, with 0.1.6's hook
installed and firing 50+ times without blocking anything. Same failure the
hook was shipped to fix — see docs/critical-review.md, RF-13, for the full
finding.

`hook-guard` now reads the `PreToolUse` payload from stdin and denies one
narrow, mechanical case outright instead of only nudging: a `Write` to a
file that does not exist yet, in a directory where three or more siblings
already share its extension. The denial names the suggested
`create_file(model_from=<nearest sibling>)` in `permissionDecisionReason`.
Everything else stays advisory — the trigger only fires where the hook
payload alone proves the case, with no judgment call involved.

`fix_symbol` and `fix_symbols`' descriptions previously told the model to
hand-edit in exactly the case that matters most: "you already read the
code, so edit it yourself." Since the orchestrator's workflow is always
read-then-edit, that exclusion swallowed nearly every real case. Reworded to
argue from what a manual edit gives up (offset re-resolution, a syntax
check before writing, a rollback blob) rather than from context already
spent.

### Added — optional post-write `verify` on `create_file` and `fix_symbol`

Every gate before this one checks that a write is syntactically sound, not
that it is correct. In the same Argos session, a `create_file`-generated
test invented function signatures that did not exist and asserted the
opposite of the specified contract — caught only because the orchestrator
happened to run the suite afterwards. `verify` closes that gap on purpose:
pass a shell command, run with the repo root as its working directory, and
a nonzero exit reverts the write (deletes the file for `create_file`,
restores the pre-patch blob for `fix_symbol`) and returns the command's
output instead of reporting success.

---

## 0.1.6 — 2026-08-25

### Added — `mcp-bifrost init-hook`, so the deferred-tool nudge ships with the package

A client that defers a tool's schema shows it to the model as a bare name
until something asks for it, and repeating the same mechanical edit several
times in a row does not, by itself, prompt that ask. That is exactly what
happened over a full session of real use: `insert_case` sat unused while the
same switch-case pattern got hand-edited over and over, and two of those
hand-edits collided on the same file — the exact failure `insert_case`'s
label-anchoring exists to prevent. The tool was only found because someone
asked what it did.

The fix so far lived only in one person's global Claude Code config: a
`PreToolUse` hook on `Edit`/`Write` that reminds the client to check for a
fitting Bifrost tool before hand-editing. `mcp-bifrost init-hook` (project-
level by default, `--global` for the user-level file) now writes that hook
into `.claude/settings.json` directly — additively, so any hooks already
there are left alone, and idempotently, so running it twice is a no-op.
`mcp-bifrost hook-guard` is what the hook itself invokes. README's Quick
start now points at it right next to the `.mcp.json` snippet.

---

## 0.1.5 — 2026-08-24

### Fixed — the package did not import on Python 3.11

`patcher.py` built two strings as `f"+{block.count(b'\n') + 1}/-0"`. A
backslash inside an f-string expression is a `SyntaxError` before Python
3.12, which PEP 701 changed, and this package declares 3.11 as its minimum
and lists it in its classifiers. So `mcp_bifrost` did not fail a test on
3.11 — it did not load at all, for anyone, on the oldest version it claims
to support.

Nothing running locally could have found it: the author's interpreter is
3.14, where the line is ordinary. The CI matrix added in 0.1.2 found it on
its first run, which is the entire argument for a badge that reports a
workflow rather than a number typed by hand.

`ast.parse(..., feature_version=(3, 11))` does not detect it either — the
3.12 tokenizer reads f-strings its own way whatever version is asked of it —
so the guard checks the construct instead, walking each module's tree and
reading every interpolated expression back out of the source. It names both
lines that caused this one.

**0.1.4 was tagged but never published.** It carries the same defect; use
this one.

---

## 0.1.4 — 2026-08-24

### Changed — a class is a symbol

The PHP symbol map listed methods and nothing else. A class had no address,
so `insert_symbol` could not add one: the `symbol_set` gate saw a class
arrive with its methods, counted names rather than declarations, refused,
and rolled the write back — which made the refusal look like a gate catching
something real. The tool description had promised classes the whole time,
and the Python adapter had emitted `ClassDef` from the start, so the two
languages disagreed about what could be addressed.

`extract.php` now emits `class`, `interface`, `trait` and `enum` as symbols
in their own right, each spanning its whole declaration from the first
modifier to the closing brace, with its methods still addressable underneath
as `Class::method`. `Symbol` carries a `kind` to say which it is.

What that makes possible:

- `insert_symbol` can add a class, as documented.
- `fix_symbol` can rewrite one, because gate 2 now counts what a block
  declares at its own level rather than every name it contributes. A class
  with eight methods is nine names and one symbol.
- `end_of_class` anchored to a class appends a member to *that* class — the
  direct way to say "add a method to Foo". It lands after the last member,
  at the indentation its siblings use; an empty class is filled against the
  top of its body, including the one-line `class Marker {}` shape, where the
  insertion has to break the line itself.

### Fixed — `fix_range` produced code at column zero

The escape hatch, and the one tool whose offsets are computed by hand from
line numbers rather than handed over by a parser. It had no test.

A range began at the start of its first line, and so included that line's
indentation; a symbol's `start_byte` does not — it points at
`public function`, not at the whitespace before it. `apply_indent` pads every
line *but* the first for exactly that reason, so the strip-and-restore round
trip did not hold, `normalise` gave up as designed, and the block went to the
worker with its real indentation and an empty `indent` field. The worker,
following the system prompt, returned it at column zero, and that is where it
was spliced.

In Python gate 1 caught it every time — `expected an indented block` — which
means `fix_range` simply did not work on indented code. In PHP, where
indentation carries no meaning to the parser, it passed the gates and
flattened the range. The range now starts after the first line's indentation,
as a symbol does.

Overshooting the end of the file also reported one line more than the file
has: splitting on the newline leaves a phantom element after a trailing one,
and it was being counted.

### Fixed — three defects the container change exposed

- **The container stack never popped.** The condition was `depth > $depth`,
  which is never true for a class declared at the top level, so the stack
  only ever grew and the newest class shadowed the rest. It looked right for
  classes in sequence and was wrong for everything after the last one: a
  top-level function following a class was reported as a method of it, and a
  method of an anonymous class was adopted by whichever named class preceded
  it. Containers are now tracked by extent, which is exact.

- **PHP 8 attributes were not attached to anything.** `#[Route('/users')]`
  above a method is the routing table, not decoration, and an insertion
  `before` that method went between the two — passing every gate, because
  the file still parses and the symbol set is unchanged, and silently giving
  the attribute to a different method. Attributes now join the docblock in
  the declaration's preamble: outside the symbol's own bytes, so the worker
  never sees them and cannot lose them, and insertions go above them.

- **A class with no methods counted as no symbols**, so `create_file`
  refused a file whose class held only constants as "defining no symbols".

### Added

- `tests/test_containers.py` — the symbol map for every container kind,
  extents proved by slicing each one out and running `php -l` on it, the two
  attribution regressions, gate 2's counting, inserting a class, and
  `end_of_class` against a container in both languages.
- `tests/test_range_revert.py` — `fix_range` and `revert_patch`, the last two
  tools nothing exercised. Including the case the tool exists for: code that
  lives outside any symbol, where a parser offers no address at all.

285 tests, coverage 82%.

---

## 0.1.3 — 2026-08-24

### Fixed — three defects found by driving the server instead of reading it

Line coverage before this release was 57%, and the gap was not spread
evenly: `server.py` (the only thing a client ever talks to), `worker.py`,
`languages/python.py` and `vcs.py` had no test that executed them at all.
The engine-level tests inject a fake worker, which skips both ends of the
stack. Driving the real server over stdio, with a stub OpenAI-compatible
endpoint in place of the model, turned up three bugs in the first twenty
minutes.

- **Notifications were answered.** Only `notifications/initialized` was
  recognised as a notification; every other one — `cancelled`, `progress`,
  `roots/list_changed` — fell through to the unknown-method branch and got
  an error object back with `"id": null`. JSON-RPC 2.0 forbids replying to
  a notification, and the consequence is worse than noise: a client reading
  one response per request takes the stray error as the answer to its next
  call, and from there every tool result is attributed to the wrong
  request. Any request without an `id` is now silently accepted.

- **Every patcher refusal surfaced as an internal `TypeError`.** From the
  point the worker answers, `common` carries a `rationale`; four error
  handlers passed a second one as a keyword, so `log.record()` raised
  `TypeError: got multiple values for keyword argument 'rationale'` from
  inside the handler. The message that was being swallowed is the one a new
  user is most likely to hit — *"not inside a git repository. Rollback
  depends on git's object store, so patching outside one is refused."* All
  nine `record()` calls of that shape now merge instead of colliding.

- **`insert_symbol` could not insert a class.** The `symbol_set` gate
  required exactly one new name in the symbol map, and a class arrives with
  its methods: nine names for one insertion. The write was rolled back
  afterwards, so the refusal looked like a gate catching something real. It
  now counts roots rather than names, which still catches both things the
  gate exists for — a block that closes its enclosing class early re-parents
  the symbols below it and registers as a loss, and two siblings where one
  was asked for are two roots.

- **Every Python insertion violated PEP 8.** New symbols were spliced in
  with a single newline on each side, the same for every language and every
  nesting level, so a new top-level class arrived welded to the line above
  it. Each adapter now states its own gap — two blank lines between
  top-level definitions and one between methods for Python, one at every
  level for PHP — and the gap is measured against what is already at the
  seam, since `end_of_file` sits just past a newline while `after` sits at
  the end of a line's text. Adding a fixed count to both gave one of them a
  blank line too many.

- **`state().dirty` truncated the first filename it reported.** `_git()`
  stripped whitespace from every result, which is right for the one-line
  answers it mostly returns and wrong for `git status --porcelain`, whose
  first column is the status code and legitimately begins with a space for
  an unstaged modification. Stripping ate that space, and the fixed-width
  slice that follows then removed the first character of the path: `a.txt`
  came back as `.txt`. Only the first line was affected, which is the shape
  of bug that survives casual testing.

- **`open_pr` shelled out to `which` to find out whether `gh` exists.**
  On a machine without `which` — minimal containers have none — that failed
  with the same errno 2 it was trying to report. `shutil.which` needs no
  subprocess at all.

- **`strip_fences` removed one fence and not the other.** A fence tagged
  with anything but php/python/py kept its opening line and lost its
  closing one, which is a worse block than the one that arrived.

- **A trailing slash on the worker endpoint produced `//chat/completions`.**
  `http://localhost:11434/v1/` is how the documentation for most local
  servers writes it, urllib sends the doubled path verbatim, and a good many
  gateways answer 404. The base URL is normalised now.

- **`HTTPError` was read but never closed**, leaking a socket once per
  failed worker call.

- **Python adapter, two address bugs.** A decorator written `@ deco` (legal
  Python) left the `@` outside the symbol, handing the worker a block that
  began with a stray space. And a method of a nested class was addressed as
  `Inner.method`, the same address a top-level `Inner` would produce in the
  same file; it is now `Outer.Inner.method`.

### Added

- `tests/test_e2e.py` — a real server subprocess over stdio, a stub
  OpenAI-compatible worker endpoint served from the test process, and a real
  git repository. Includes the first test of `fix_symbols`, the parallel
  batch path: three symbols in one file, each replacement a different length
  from the original, so every write moves the offsets of the ones after it.
  That is the most dangerous code in the project and it had none.
- `tests/test_server.py` — the protocol layer: version negotiation, the
  notification regression, and a check that every tool in `TOOLS` is
  dispatchable and marshals its arguments in the declared order.
- `tests/test_python_adapter.py` — byte offsets under a multibyte prefix,
  decorators, qualified names, what is addressable and what is deliberately
  not.
- `tests/support.py` grows `StubWorkerServer`, which records the payloads it
  is sent, making the worker contract testable in both directions.
- `tests/test_vcs.py` — the layer that decides what goes into a commit, and
  the first code in the project that leaves the machine. Real repositories
  throughout, including a real bare remote for `push`, because a mocked push
  proves only that the mock ran.
- `tests/test_docgen.py` — the log's filters and the three documents it
  produces. The whole argument for recording a rationale per patch rests on
  it coming back out intact.
- `tests/test_worker.py` — fence stripping, key discovery, endpoint
  configuration and every HTTP failure path, against a real socket rather
  than a mocked `urlopen`: the failures worth catching here are HTTP
  failures, and a mock cannot have them.

Coverage: 57% → 74% measured in-process, and higher in truth — the
end-to-end tests run the server in a child process, where the collector does
not follow. `server.py` 0% → 80%, `languages/python.py` 20% → 93%,
`vcs.py` 28% → 84%, `docgen.py` 20% → 81%, `worker.py` 28% → 99%.
241 tests. What remains under-covered is `engine.py` at 57%: `fix_range`
and the revert paths have no test of their own.

---

## 0.1.2 — 2026-08-24

### Fixed — a clean clone reported 53 failures on any machine without PHP

**The defect.** The suite shelled out to two binaries that are not Python
dependencies and therefore cannot be declared in `pyproject.toml`: `php`,
which *is* the PHP parser (`extract.php` runs on `token_get_all()`, PHP's own
tokenizer), and `git`, which the VCS tools drive for real. Neither had a
guard. On the author's machine both were installed and all 128 tests passed,
which is exactly why this survived to release.

Anyone cloning the repository without the PHP CLI — that is, most people who
work in Python or JavaScript — got:

```
Ran 128 tests in 0.612s
FAILED (failures=15, errors=38)
```

53 failures, a wall of `FileNotFoundError: [Errno 2] ... 'php'`, next to a
README badge that read **128 passing**. The reasonable conclusion from that
screen is that the project is broken or the badge is dishonest. Neither was
true, and neither was discoverable without reading the tracebacks.

The worst single case was `tests/test_heimdall.py`, which failed with
`AssertionError: 'resolve' != 'heimdall'` and no mention of PHP anywhere. The
fixture is a `config.php`; extraction died before the secret gate was ever
reached. It read as a broken security gate. It was a missing binary.

**The fix.**

- `tests/support.py` provides `requires_php` and `requires_git`, two
  `skipUnless` guards. 53 tests carry the first, 37 the second (27 carry
  both). Without PHP the suite now ends in `OK (skipped=53)` — the honest
  statement that the PHP half was not proven on this machine, rather than a
  false claim in either direction.
- A missing binary now says so. `PhpBinaryMissing` and `GitBinaryMissing`
  replace the bare errno at the five `php` call sites and the `git` funnel,
  with the install command in the message. Previously the engine surfaced
  `[Errno 2] No such file or directory: 'php'` as a `resolve` gate failure,
  which named the wrong culprit.
- CI (`.github/workflows/tests.yml`) runs two jobs: Python 3.11/3.12/3.13
  **with** `php`, asserting that nothing is skipped, and Python 3.13 **with
  php removed from PATH**, asserting that the skips are present. The second
  job is what stops this regressing: a guard that quietly stopped firing
  would make the PHP half look tested on a machine with no PHP.
- The README badge now reports that workflow instead of a number typed by
  hand. A badge that cannot go red is decoration.

### Added

- `VersionConsistencyTest`: the version is declared in four places by hand
  (`pyproject.toml`, `server.json` twice, `serverInfo`) and the registry only
  complains days later. Two tests now assert that the four agree and that
  `CHANGELOG.md` leads with the declared version.

**Not changed.** No test was weakened or deleted, and no behaviour of the
server changed beyond the error messages. With both binaries present the
result is what it was, plus the two version checks below: 130 passing.

**Credit.** Reported by a reader who did the one thing the author could not:
cloned it onto a machine that was not the author's.

---

## 0.1.1 — 2026-08-23

- Registry ownership marker (`mcp-name`) in the README, required for PyPI
  verification.
- `server.json` on the current schema, description within the registry's
  100-character limit.
- Absolute links in the README so the PyPI project page renders correctly.

## 0.1.0 — 2026-08-23

First release. AST-driven targeted patching over MCP: symbol extraction
through each language's own parser (`token_get_all()` for PHP, `ast` for
Python), a chain of gates between the worker model and the disk, atomic
application, an operational log outside the orchestrator's context, and the
Heimdall secret gate in front of every outbound call. PHP and Python targets.
Packaged for PyPI and listed in the official MCP registry.
