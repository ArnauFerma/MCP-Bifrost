# Central Vör: one plan for the training log, the central store and the review fixes

Written 2026-11-12. Inputs: `security-reliability-review.md` (findings A1–G),
`central-register.md` (the six-step collector plan), the training-log spec from
another session (`bifrost_training_log_spec.md`), and the request for a
Docker-deployed central store with a usage summary and control from a session.

## What is being built

1. Every worker call leaves one self-contained record (input, output, outcome)
   that can be exported as fine-tuning data.
2. One global setting chooses where records go: **local** (inside the project)
   or **central** (one store for every project and machine).
3. A small Docker container holds the central store: one SQLite file with the
   code records, a second with usage numbers only, and a summary page.
4. The summary is readable from a Claude session through an MCP tool.

## Corrections to the inputs

- **The spec's "known gap" is half right.** Vör already stores the worker's raw
  response (`interactions.response`) and the gate label. Here it holds 279 real
  rows. It is empty elsewhere because it is off elsewhere (FixemBCN runs from
  `MCP-Bifrost-main`, which has no marker). What is really missing is listed
  under Phase 3.
- **JSONL versus one database.** Both: SQLite is the store (concurrent writers,
  dedupe, delete by project), JSONL in the spec's shape is the export. A loader
  reads JSONL either way.
- **"Local" today is not the project folder.** Vör writes beside the installed
  package, so all projects on one install already share a file. Local will
  mean `<project>/.bifrost/vor.db`.
- **Central never means "write to the network".** The write path stays local:
  records go to an outbox on disk and a sync step ships them. A server that is
  down must not slow or fail a patch, and must not lose records.
- **The second database already exists in the design.** The operational log
  (numbers, paths, gate outcomes, no code) is the usage database. The summary
  page reads only that one, so it can never show source code.
- **A central store concentrates risk.** It will hold source from every
  project, client code included. That is why the secrets fixes (B1–B4) come
  before sync, and why enabling stays a per-project decision.
- **`outcome.reverted` cannot be filled today.** Reverts are not recorded
  anywhere (A4). The undo fixes are a prerequisite, not a separate track.
- **Provider terms are unchecked.** Whether DeepSeek's terms allow training
  another model on its outputs has not been read. It does not block
  collecting; it must be settled before training.

## Phases

Each phase starts with tests that fail for the finding, per the project rule.

### Phase 0 — clean ground
- Tests stop writing into the real `vor.db` (E3): Vör's paths become
  injectable and the suite points them at a temp dir.
- Back up `vor.db`, then delete the 6,907 fixture rows (`model` empty or
  `stub`), keeping the 279 real ones.
- CI runs on `Hoenir` pushes (E4), so 3.11–3.13 are covered from here on.
- Commit the review and this plan.

### Phase 1 — outcomes that can be trusted (A1–A6)
- `revert_patch` refuses when the file changed since the patch, unless forced.
- `patch_group` rolls back on any exception.
- The log row is written before the file, and finalised after; worker `why`
  is validated as a string.
- Reverts are recorded (`estat = reverted`, who, when); a second revert is a
  no-op; status, `export_docs`, `publish_session` and Vör read that state.
- `revert_patch` accepts the 8-character id it prints.
- `max_calls = 0` means unlimited everywhere.

### Phase 2 — nothing secret leaves or gets stored (B1–B4, C1, C2)
- Heimdall catches quoted-key credentials (PHP array, `define`, JSON, JS).
- Vendor-shaped keys are redacted, not blocked; overlapping matches merge.
- Vör never stores an unredacted payload: with `allow_secrets` the call is
  recorded with the secret spans replaced, or not at all. Instructions are
  scanned too. The banner text is made true.
- `fix_symbols` runs the same gates and logging as `fix_symbol`.
- Paths are confined to the project root (read, write, `model_from`,
  `export_docs`).

### Phase 3 — the record (the spec, schema_version 1)
Added to what Vör stores today:
- `id` (uuid), `session_id`, `parent_id` (set on verify retries and on a
  re-run of the same symbol, which is what makes preference pairs).
- `tool`, `tool_args`; `provider`/entity, `request_params`; `finish_reason`,
  `http_status`, `error` (failed calls are recorded, not skipped).
- `context`: project id, commit, dirty flag, repo-relative path and sha256.
- `applied.patch` (unified diff written) and `files_after` hashes.
- `outcome`: verify exit code and summary, `reverted`, `reverted_by`,
  `human_label`. Stored as append-only event rows keyed by `id`, merged at
  export, so the collector stays append-only.
- Local paths rewritten to `~/…` before writing.
- `mcp-bifrost-vor export` writes JSONL; a loader builds SFT pairs and
  preference pairs.
- Tests: a planted fake key never reaches the store; `response.content` is
  byte-equal to what the client received; a revert sets `outcome.reverted`.
- The 279 existing rows are migrated with the fields they have.

Carried in from Phase 1 and 2 (found while fixing, not yet done):
- A `verify` rollback or revert still leaves Vör's `gate_outcome='ok'`: the
  outcome events above close it.
- `calibratge/registre.py` reads `history.db` directly and counts reverted
  patches as rejections.
- Heimdall: context placeholders collide past 100 secrets in one context
  item; a bare AWS secret with no name beside it still blocks; `password ==
  "..."` comparisons are not flagged.

### Phase 4 — configuration and consent
- `~/.config/bifrost/config.toml`:
  `[vor] store = "local" | "central"`, `[central] url`, `token_file`.
- `mcp-bifrost-vor enable | disable | status` per project. `enable` explains
  what is recorded and where it goes, and asks for typed confirmation. The
  marker records what was agreed and when.
- `status` shows Vör's state and destination.

### Phase 5 — collector hardening and sync (D1–D4, register steps 3–4)
- Collector stores `interactions` and outcome events; migrates existing
  stores (it has no ALTER path, so new columns are silently dropped today);
  a patch reverted after sync reaches the centre as an event; rejects malformed
  requests cleanly; socket timeouts; machine identity from the token, one
  token per machine, stored hashed; databases created 0600.
- `mcp-bifrost-sync`: outbox with a high-water mark, idempotent by `id`,
  ships usage rows always and code rows only for enabled projects.
- Ingest stays write-only: no endpoint returns code.

### Phase 6 — the container
- `Dockerfile` (python-slim, stdlib only, non-root) and `compose.yaml`: one
  volume with `vor.db` (code) and `ops.db` (usage), healthcheck, published
  only on the Tailscale address.
- Summary page and `/summary` JSON from `ops.db` only: calls per project,
  per machine, per entity/API, pass rate per operation, tokens, last seen.
- In-container commands: export, delete by project, backup.

### Phase 7 — from a session
- MCP tool `central_status`: the same summary, readable here.
- Changing which API a project uses stays local in this phase (see open
  decision 3).

### Phase 8 — roll-out
- Bring `MCP-Bifrost-main` (FixemBCN's install) up to this version.
- Fix stale `FixemBCN/…` URLs; version 0.2.0; changelog.
- Run the spec's three checks, including one real worker call.

## Decisions (2026-11-12)

1. **Enabling:** per project, one command with typed confirmation.
2. **Host:** aretha, the machine this repository lives on, reached over
   Tailscale.
3. **Control:** read-only summary first. Changing a project's API from the
   centre is not in this round.
4. **Fixture rows:** deleted. `vor.db` was backed up to
   `training-data/vor.db.bak-2026-11-12`, then reduced to the 279 rows from a
   real model. `heimdall_activity` (7,503 rows, counts and pattern names
   only) was then emptied too: it has no training value.
5. **Heimdall counts leave Vör** (Phase 3): they are usage statistics, so
   they move to the operational log and the summary page, and Vör stops
   writing them.
