# Security and reliability review — 2026-11-12

Branch `Hoenir` at `627279b` (v0.1.13 plus the collector). Every Python module
in `mcp_bifrost/` was read in full. Findings marked **Reproduced** were
triggered with a stub worker in throwaway git repositories; findings marked
**Read** come from the code alone.

## Verdict

The write path itself is sound: files are replaced atomically, stale offsets
are refused, and nothing reaches disk without parsing. The weak parts are
around it:

- **Undo cannot be trusted yet.** Six bugs (A1–A6) mean a rollback can lose
  work, skip work, or report success for something it did not do.
- **Heimdall misses the most common way PHP and Python hold a password**, and
  the redaction feature almost never applies to real API keys (B1–B4).
- **The batch tool `fix_symbols` skips checks the single-symbol tool runs**
  (C1).
- **The collector is fine on loopback and not ready for a network** (D1–D4).

Fix group A before making other changes: it is what you will rely on if those
changes go wrong.

## Priority list

| ID | Finding | Evidence | Size |
|---|---|---|---|
| A1 | `revert_patch` silently discards every later change to the same file | Reproduced | M |
| A2 | `patch_group` leaves earlier operations applied when a later one raises | Reproduced | S |
| A3 | A write can land with no log row, so the tool cannot undo it | Reproduced | S |
| A4 | Reverts are never recorded; the log keeps saying `ok` | Reproduced | M |
| A5 | `revert_patch` rejects the patch id the tool prints | Reproduced | S |
| A6 | `BIFROST_MAX_CALLS=0` (unlimited) disables the three batch tools | Reproduced | S |
| B1 | Heimdall does not see secrets stored under a quoted key | Reproduced | M |
| B2 | Real vendor keys are blocked, not redacted; the way out sends them in clear | Reproduced | M |
| B3 | A secret matched by two patterns corrupts the redacted payload | Reproduced | S |
| B4 | Vör records overridden secrets; its banner says it never does | Reproduced | S |
| C1 | `fix_symbols` skips the callee gate, and Heimdall when redaction is off | Reproduced | M |
| C2 | No path confinement: any supported file on disk can be sent or created | Reproduced | M |
| C3 | The global hook blocks new files in projects that never registered Bifrost | Reproduced | S |
| D1 | Collector accepts Vör rows with HTTP 200 and stores none | Reproduced | S |
| D2 | Collector crashes or hangs on malformed requests | Reproduced | S |
| D3 | Collector `machine` is taken from the request body, not authenticated | Reproduced | M |
| D4 | Central store and local logs are world-readable (0644) | Reproduced | S |
| E1 | An entity skipped by the health probe is replaced without telling the orchestrator | Read | S |
| E2 | Health transitions seen inside a parallel batch are silently dropped | Reproduced | S |
| E3 | Vör corpus is 96% test fixtures, and rows carry no project | Reproduced | M |
| E4 | CI has not run since v0.1.8 (29 August) | Reproduced | S |
| F1–F9 | Smaller reliability bugs | mixed | S each |
| G1–G10 | Tech debt | Read | — |

## A. Rollback and log integrity

**A1. `revert_patch` discards later changes.** `patcher.revert`
(`patcher.py:180`) writes back the whole file as it was before that patch. It
does not check that the file still looks the way the patch left it. Two patches
to one file plus a hand edit, then reverting the first: all three changes
vanish and the tool answers `OK reverted`.
*Fix:* store the post-patch blob too, and refuse (or three-way merge) when the
file's current content differs from it.

**A2. `patch_group` is not atomic on an exception.** Only `KeyError` is caught
around each operation (`engine.py:1675`). An unsupported extension
(`adapter_for`, `engine.py:185`), a non-UTF-8 file or a worker crash raises
straight through, and the operations already applied stay on disk.
*Fix:* catch `Exception` there and route it to `_abort`.

**A3. Write first, log second, no compensation.** `log.record` runs after the
file is written (`engine.py:1567` and four sibling sites). If it raises, the
change is on disk with no row and no patch id. One trigger: the worker returns
`why` as a list, which SQLite cannot bind (`worker.py:484` never checks the
type). A locked database does the same.
*Fix:* validate `why`/`diff_stat` as strings in the worker; wrap the final
`record` so a failure reverts the write using the blob already in hand.

**A4. Reverts are not recorded.** `PatchLog` has no update path, so a reverted
row stays `estat='ok'`. Consequences:
- `revert_session` run twice restores old blobs twice, over newer work.
- `status`, `export_docs` and `publish_session`'s commit body count rolled-back
  changes as applied.
- A `fix_symbols` batch rolled back by `verify` keeps `gate_outcome='ok'` in
  Vör, which is the training label.

*Fix:* add a `reverted` state, set by `_undo` and `_abort`, and propagate it to
Vör.

**A5. Printed ids do not work.** The server prints `patch_id[:8]`
(`server.py:687`); `PatchLog.get` matches the full 32 characters
(`log.py:305`). *Fix:* accept a unique prefix, or print the full id.

**A6. Unlimited budget breaks batches.** `fix_symbols`, `classify_symbols` and
`summarise_files` test `calls + n > max_calls` (`engine.py:339`, `523`,
`1741`). With `max_calls=0` that is always true. `Budget.check` handles zero;
these three sites do not. *Fix:* move the test into a `Budget.can_afford(n)`.

## B. Secrets leaving the machine

**B1. Quoted keys are invisible.** The `credential-literal` pattern
(`heimdall.py:98`) needs the name to be followed directly by `=`, `=>` or `:`.
Not detected:

| Shape | Example |
|---|---|
| PHP array | `'password' => '…'` |
| PHP constant | `define('DB_PASSWORD', '…')` |
| Python dict / JSON | `"password": "…"` |
| JS object on a line with a spread | `{...base, password: "…"}` |
| Any line containing "sample", "example", "fake", `...` | suppressed by `_INNOCENT` (`heimdall.py:148`) |

These are the usual shapes in a PHP configuration file. *Fix:* allow an
optional closing quote after the name, add a `define(` pattern, and narrow
`_INNOCENT` so it inspects the value, not the whole line.

**B2. Redaction rarely applies to real keys.** The entropy check
(`heimdall.py:211`) fires on the same token as the vendor pattern, and
`high-entropy` is not redactable, so the send is blocked outright. Measured on
200 random keys per shape: GitHub 199 blocked, OpenAI 199, Google 198, Stripe
177, AWS 0. The only way forward is `allow_secrets=true`, which sends the key
in clear. *Fix:* skip the entropy finding where a redactable span already
covers the token.

**B3. Overlapping matches corrupt the payload.** `redact`
(`heimdall.py:307`) replaces spans right to left without handling overlap.
`password = "postgres://user:pass@host/db"` matches two patterns. On a write
it always fails with `heimdall-restore`. On a read (`describe_symbol`) the
worker receives code with bytes missing and answers about that.
*Fix:* merge overlapping spans before substituting.

**B4. Vör stores overridden secrets.** With `allow_secrets=true` the recorded
payload is the unredacted one. The banner (`vor.py:134`) says secrets are
never recorded. Instructions are not scanned at all, so a secret typed into
one is recorded too. *Fix:* do not record a call that carried an override, and
correct the banner.

## C. Scope and gate parity

**C1. `fix_symbols` is weaker than `fix_symbol`.** In `_prepare_batch` /
`_land` (`engine.py:1775`, `1832`):
- `BIFROST_CALLEE_GATE` has no effect: an invented callee passes.
- With `redact_secrets=False` there is no Heimdall scan at all
  (`engine.py:1804`); the single path blocks.
- A per-target `allow_secrets` is accepted but not in the tool schema and not
  recorded as an override.
- Targets rejected before the write (Heimdall, worker error) leave no log row
  and their tokens are not counted. (Read)

*Fix:* have both paths call one shared screen-and-gate function.

**C2. No path confinement.** Paths are resolved and used as given.
`summarise_file` on a `.py` outside the project sent its contents to the
worker. `create_file` wrote a file outside any git repository, creating parent
directories. `model_from` reads any file type (`engine.py:943`).
`export_docs` overwrites any path (`engine.py:1951`).
*Fix:* refuse paths outside the server's project root unless an explicit
allow-list says otherwise.

**C3. Hook reach.** The new-file trigger (`hooks.py:238`) never checks that
the project registers Bifrost; the root is only used to consume the override,
so outside a registered project there is no override either. The hook is
installed globally on this machine. *Fix:* require `_bifrost_project_root` for
this trigger as the first one does.

## D. Collector — before it listens beyond loopback

**D1.** `do_POST` ingests `patches`, `health` and `sessions`
(`collector.py:264`). An `interactions` key is ignored and the response is
still 200. Either ingest it or reject it with 400.

**D2.** Reproduced failures, all after authentication:
- non-ASCII `Authorization` header: `compare_digest` raises, connection dropped
  (`collector.py:238`); compare bytes instead.
- a nested JSON value in a row: SQLite bind error, connection dropped; answer 400.
- `Content-Length: -1`: reads until EOF and hangs (`collector.py:242`).
- a stalled upload holds a thread forever; set `_Handler.timeout`.

**D3.** The comment says `machine` is "forced to the authenticated value". It
is read from the body (`collector.py:258`), so any token holder can write as
any machine and take another machine's row ids. Acceptable for one person;
fix the comment now and add per-machine tokens before a second person joins.

**D4.** `central.db`, `history.db` and `vor.db` are created 0644. `vor.db`
holds source code. Create them 0600 in a 0700 directory. There is also no TLS:
state in the docs that the collector must sit behind Tailscale or a tunnel.

## E. Worker pool, corpus and CI

**E1.** An entity the probe marks `down` or `error` is dropped from the
candidate list (`entities.py:493`) without a demotion record, so the
orchestrator is never told a different model served the call. A gateway with
no `/models` route is skipped permanently this way.

**E2.** `record_health` called from a pool thread fails SQLite's thread check
and the error is swallowed (`entities.py:452`). Hand transitions back to the
main thread, as the patch rows already are.

**E3.** `training-data/vor.db` holds 7,186 rows; 279 came from a real model.
The engine tests do not isolate Vör, so every test run in a checkout where it
is active adds rows (this review's own run added 186). The table also has no
`project` column (`vor.py:68`), which `central-register.md` names as the delete
handle. *Fix:* disable Vör in the test base class, add the column now, and
filter or rebuild the corpus before training on it.

**E4.** The workflow runs on pushes to `main` and on pull requests. The last
run is 29 August at v0.1.8. The 14 commits since, including the JavaScript and
Java adapters, entities and the collector, have only run here (Python 3.14,
PHP 8.5, Node 22, JDK 25), not on the declared 3.11–3.13 matrix. Run it on
`Hoenir` too.

## F. Smaller reliability bugs

| ID | Finding | Where | Evidence |
|---|---|---|---|
| F1 | Re-indenting pads lines inside a new multi-line string, changing its value | `languages/__init__.py:195` | Reproduced |
| F2 | A JSON-RPC line that is an array ends the server loop | `server.py:558` | Reproduced |
| F3 | `"usage": null` from an endpoint raises instead of returning a failure | `worker.py:411` | Reproduced |
| F4 | `status` labels every non-DeepSeek URL "local endpoint" | `status.py:65` | Reproduced |
| F5 | `enabled = "false"` (quoted) keeps an entity enabled; `timeout` unchecked | `entities.py:236` | Reproduced |
| F6 | With no `review` role, the reviewer is the same model as the writer | `entities.py:128` | Reproduced |
| F7 | The read-only status CLI migrates the database and adds a session row per run | `statuscli.py:102` | Reproduced |
| F8 | Java extractor cache is keyed by JDK only; a changed `Extract.java` keeps the old class | `languages/java.py:80` | Read |
| F9 | `publish_session` leaves you on the new branch if the commit then fails | `vcs.py:84` | Read |

## G. Tech debt

- **G1.** Persistent-process decision for JavaScript and Java latency (already
  in `CLAUDE.md`).
- **G2.** JavaScript and Java never normalise indentation
  (`languages/javascript.py:146`), although the prompt tells the worker they do.
- **G3.** `max_tokens` is 4096 with no `finish_reason` check; the log shows
  `create_file` hitting exactly 4096. A truncated answer is reported as
  "response not parseable".
- **G4.** No timeout on `php`, `node`, `java` or `git` subprocesses; a hung
  binary blocks the server.
- **G5.** Syntax is checked with the local interpreter (PHP 8.5, Python 3.14),
  not the version the target project runs.
- **G6.** Vör opens a new connection and re-runs its schema on every write.
  Its data directory sits beside the package, so a reinstall may remove it.
- **G7.** `max_parallel` is unbounded; `summarise_file` has no size cap; the
  token ceiling is not checked during a fan-out.
- **G8.** The project id is the `origin` URL. Today's move to `ArnauFerma/…`
  changes it for every new row.
- **G9.** `pyproject.toml`, `README.md` and `server.json` still point at
  `FixemBCN/…`; `.mcp.json` is committed with an absolute home path.
- **G10.** `engine.py:642` catches `sqlite3.OperationalError` without
  importing `sqlite3`; `collector.py` is not a console script and has no
  report or delete-by-project command.

## What held up

- Atomic replace (temp file, fsync, rename) and the offsets gate.
- All SQL is parameterised; column names are checked against a fixed list.
- `git`, `php`, `node` and `java` are called with argument lists. The only
  shell is `verify`, which is a caller-supplied command by design.
- No code path prints or logs an API key; Heimdall findings carry no matched text.
- The collector refuses a non-loopback bind without a token, checks the token
  before reading the body, and caps body size.
- The extractors parse; none executes the code it reads.
- 695 tests pass on this machine.

## Not covered

- `extract.php`, `extract.js` and `Extract.java` were scanned for code
  execution only, not reviewed for offset correctness.
- `calibratge/` was not reviewed.
- The test suite was not audited for tests that cannot fail.
- No call was made to a real worker.
