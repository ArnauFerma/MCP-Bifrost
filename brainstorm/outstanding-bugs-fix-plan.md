# Six outstanding findings, and what fixing each actually costs

Six findings from a `/code-review` pass on branch `Hoenir`, all confirmed by
reading the code rather than the report. This is the plan for fixing them:
what the code says today, what to write instead, what to test, and in what
order.

Two of the six did not survive contact with the source unchanged. Finding 6
names the wrong file — the duplicated aggregation is in `registre.py`, not
`calibra.py`, and the difference matters because the two hold entirely
different data. Finding 4 is real but is not a local change: three existing
tests encode the behaviour it calls a bug, deliberately, and rewriting them
is most of the work. Both are argued out below rather than planned around.

Baseline before any of this: `python3 -m pytest tests/ -q` → **495 passed,
139 subtests passed, 102 s**. Every "did this break anything" check below
means re-running that and comparing against those numbers.

---

## 1. `PatchLog.__init__`'s column migration is a check-then-act

### Confirmed state

`mcp_bifrost/log.py`, lines 71–86, after the `CREATE TABLE IF NOT EXISTS`:

```python
        # CREATE TABLE IF NOT EXISTS leaves an existing database exactly as
        # it was, so a .bifrost/history.db from before this column existed
        # never gets it — and registre.py, which opens the file directly
        # rather than through this class, would then fail on `SELECT
        # prompt_ver`. Added unconditionally rather than guarded, because
        # ALTER TABLE ADD COLUMN on a column that already exists is the
        # actual error case this is written to avoid.
        existing = {row[1] for row in
                   self.conn.execute("PRAGMA table_info(patches)")}
        if "prompt_ver" not in existing:
            self.conn.execute("ALTER TABLE patches ADD COLUMN prompt_ver TEXT")
```

The finding holds. Two `mcp_bifrost.server` processes opening the same
pre-migration `.bifrost/history.db` can both read the `PRAGMA` before either
runs the `ALTER`; the loser gets `sqlite3.OperationalError: duplicate column
name: prompt_ver` out of `PatchLog.__init__`, which is called from
`Engine.__init__` (`engine.py:112`), which is called from `server.main()`
before `serve()` — so the failure mode is a server that never comes up, on a
race whose window is one `PRAGMA`.

Worth noting while we are here: the comment is **stale and now says the
opposite of the code**. "Added unconditionally rather than guarded" describes
an earlier version; the code below it is guarded. Whoever fixes this should
fix the comment, because a comment that contradicts its own code is how the
next person talks themselves into the wrong change.

Two things the finding does not need to worry about. `sqlite3.connect()`
defaults to `timeout=5.0`, which sets a 5-second busy timeout, so
`database is locked` on the `ALTER` is already mitigated. And
`CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS` are individually
atomic under SQLite's own write lock — the `ALTER` is the only unguarded
statement in the constructor.

### The fix

Three options were considered.

**(a) Catch the duplicate-column error.** SQLite has no
`ADD COLUMN IF NOT EXISTS`, so the only signal that the column already exists
is the error itself; catching precisely that turns the race's loser into the
no-op it should be.

**(b) `BEGIN IMMEDIATE` around the check and the act.** Correct, and more
expensive than it looks. Python's `sqlite3` in legacy transaction mode opens
an implicit transaction only before `INSERT`/`UPDATE`/`DELETE`/`REPLACE` —
not before a `PRAGMA` and not before DDL — so this needs an explicit `BEGIN
IMMEDIATE`, a matching `COMMIT`, and a `try/finally` rollback so an unrelated
failure does not leave the connection inside a transaction that every later
`record()` inherits. That is three new failure modes to serialise a one-time
operation whose loser has nothing to do.

**(c) A filesystem lock.** Rejected. It introduces a lockfile with no owner
and no cleanup story, in `.bifrost/` — the same directory that holds the
hook's one-shot override marker — so a `SIGKILL` mid-migration leaves a stale
lock that blocks every future server start. `grep -rn "flock\|fcntl\|lock"
mcp_bifrost/` finds nothing: this project has no lockfile convention, and a
single `ALTER TABLE` is the wrong place to invent one.

**Pick (a)**, keeping the `PRAGMA` as a fast path so the overwhelmingly
common case (a fresh database, where `CREATE TABLE` already included the
column) does not raise and catch an exception on every server start:

```python
        # CREATE TABLE IF NOT EXISTS leaves an existing database exactly as
        # it was, so a .bifrost/history.db from before this column existed
        # never gets it — and registre.py, which opens the file directly
        # rather than through this class, would then fail on `SELECT
        # prompt_ver`.
        #
        # The PRAGMA is a fast path, not a guard: SQLite has no ALTER TABLE
        # ADD COLUMN IF NOT EXISTS, so between reading it and acting on it a
        # second server process opening the same pre-migration file can do
        # the ALTER first. Losing that race is the correct outcome — the
        # column exists, which is all this block wanted — so only the
        # duplicate-column error is swallowed. Anything else (a locked file,
        # a corrupt schema) still has to come out of the constructor.
        existing = {row[1] for row in
                   self.conn.execute("PRAGMA table_info(patches)")}
        if "prompt_ver" not in existing:
            try:
                self.conn.execute(
                    "ALTER TABLE patches ADD COLUMN prompt_ver TEXT")
            except sqlite3.OperationalError as e:
                if "duplicate column name" not in str(e).lower():
                    raise
```

This is also the posture the rest of the constructor already takes: every
other schema statement relies on SQLite's own idempotence. This is that same
posture applied where SQLite happens not to supply the keyword.

### Test plan

There is no `tests/test_log.py` — `PatchLog` is currently exercised only
incidentally, through `test_docgen.py` and `test_statuscli.py`. Create it.

The race is not reproducible by threads-and-luck without flakiness, so make
it deterministic by shimming the connection: patch
`mcp_bifrost.log.sqlite3.connect` to return a thin wrapper whose `execute`
filters `prompt_ver` out of `PRAGMA table_info` results. That puts the real
`PatchLog` in exactly the loser's position — believing the column is absent
when it is present — and makes it run the real `ALTER` against the real
migrated table.

`tests/test_log.py::PromptVerMigrationTests`

- `test_a_pre_migration_database_gains_the_column` — hand-write a `patches`
  table without `prompt_ver` via raw `sqlite3`, open it with `PatchLog`,
  assert `PRAGMA table_info` now lists the column and that
  `record(prompt_ver="v1")` round-trips through `get()`.
  *Can fail:* delete the `ALTER` block entirely and this raises
  `OperationalError: table patches has no column named prompt_ver`.

- `test_a_lost_migration_race_is_not_an_error` — migrated database plus the
  PRAGMA shim above; assert `PatchLog(db)` constructs and that `record()`
  works afterwards.
  *Can fail:* this is the reproduction of the bug. Run it against the
  unfixed `log.py` first and watch it raise `duplicate column name:
  prompt_ver`; that is the confirmation.

- `test_an_unrelated_operational_error_is_not_swallowed` — shim the
  connection so the `ALTER` raises `sqlite3.OperationalError("database is
  locked")`; assert `PatchLog(db)` propagates it.
  *Can fail:* widen the `except` to a bare `pass` and this test fails. This
  is the one that stops the fix from degrading into "ignore all SQLite
  errors", which is the obvious wrong version of it.

### Risk

Low. Nothing outside `log.py` changes, the fast path is byte-identical to
today, and the swallowed case is one that currently crashes. The only way to
get this wrong is to over-broaden the `except`, which the third test exists
to catch.

---

## 2. `classify_symbols` never logs its own rejections

### Confirmed state

`mcp_bifrost/engine.py:359–373`, the inner closure:

```python
        def one(sym: Symbol):
            code = sym.extract(source).decode("utf-8", "replace")
            findings = heimdall.scan_payload(code, None,
                                             entropy=self.entropy_scan)
            if findings and not allow_secrets:
                return sym.fqn, None, heimdall.describe(findings), len(code)
            self._vor_record_heimdall(adapter.name, "classify_symbols", findings, "overridden" if findings else "clean")
            payload = {"lang": adapter.name, "sym": sym.fqn,
                      "intent": instruction, "ctx": [], "indent": "",
                      "src": code, "mode": "query"}
            result = self.worker.run(payload)
            self._vor_record(lang=adapter.name, op="classify_symbols", mode="query", payload=payload, result=result)
            if not result.ok or result.out is None:
                return sym.fqn, None, result.error or "worker failed", len(code)
            return sym.fqn, result, None, len(code)
```

and the caller at `375–408`, which calls `self.log.record(...)` once per
entry in `answers` and never once per entry in `errors`. Confirmed exactly
as reported.

**The finding understates its own scope in two ways.**

First, `_query` has the same hole. `engine.py:281–283`:

```python
        findings = heimdall.scan_payload(code, None, entropy=self.entropy_scan)
        if findings and not allow_secrets:
            return Outcome(False, heimdall.describe(findings), gate="heimdall")
```

The finding says `_query` "does log a worker failure via `estat="error",
porta="worker"`" — true, and it is the comparison that makes the bug
visible — but `_query`'s *Heimdall* branch returns with no `log.record` at
all, exactly like `classify_symbols`. So the undercount covers three tools,
not one: every Heimdall rejection from `describe_symbol`, `summarise_file`
and `classify_symbols`, plus every worker failure from `classify_symbols`.

Second, the Heimdall branch in `one()` also returns before
`_vor_record_heimdall`, so a blocked classify is invisible to Vör as well as
to the log. The write path records `"blocked"` there (`engine.py:969`);
this path records nothing.

There is a structural reason the naive fix is wrong, and it is worth writing
down because it is the first thing anyone will try. **`one()` cannot call
`self.log.record()`.** It runs inside a `ThreadPoolExecutor`, and
`PatchLog.__init__` calls `sqlite3.connect()` without `check_same_thread=
False`, so a write from a pool worker raises `ProgrammingError: SQLite
objects created in a thread can only be used in that same thread`. That is
why the existing code logs in the caller, and the fix has to keep doing so.

One adjacent defect in the same function, cheap to fix in the same change:
`self.budget.spend(...)` is called only in the success loop
(`engine.py:386`), so a worker call that failed after burning tokens escapes
the budget entirely. `_query` spends unconditionally (`engine.py:293`). The
rows and the budget should agree.

### The fix

Widen `one()`'s return tuple to carry the gate name, the findings (for the
log's `rationale`, which must be pattern names rather than `describe()`'s
prose), and the `WorkerResult` even on failure so the failed call's tokens
and timings still reach the log:

```python
        def one(sym: Symbol):
            code = sym.extract(source).decode("utf-8", "replace")
            src_len = len(code)
            findings = heimdall.scan_payload(code, None,
                                             entropy=self.entropy_scan)
            if findings and not allow_secrets:
                self._vor_record_heimdall(adapter.name, "classify_symbols",
                                          findings, "blocked")
                # Pattern names and line numbers only, never the matched
                # text — the same rule _run applies at engine.py:967.
                return (sym.fqn, None, heimdall.describe(findings), "heimdall",
                        "; ".join(str(f) for f in findings[:10]), src_len)
            self._vor_record_heimdall(adapter.name, "classify_symbols", findings, "overridden" if findings else "clean")
            payload = {"lang": adapter.name, "sym": sym.fqn,
                      "intent": instruction, "ctx": [], "indent": "",
                      "src": code, "mode": "query"}
            result = self.worker.run(payload)
            self._vor_record(lang=adapter.name, op="classify_symbols", mode="query", payload=payload, result=result)
            if not result.ok or result.out is None:
                err = result.error or "worker failed"
                return sym.fqn, result, err, "worker", err, src_len
            return sym.fqn, result, None, None, None, src_len
```

Caller: collect rejections alongside answers, then log both in the main
thread. The gate decides `estat`, matching the vocabulary the write path
already uses — `rebutjat` for a gate refusal, `error` for a worker failure:

```python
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
        # the log is a rejection status/registre.py cannot count, and
        # "rejections by gate" silently reporting zero for this tool is worse
        # than reporting nothing at all.
        for fqn, gate, rationale, result, src_len in rejected:
            if result is not None:
                self.budget.spend(result.tokens_in, result.tokens_out)
            self.log.record(
                op="classify_symbols", fitxer=str(path), simbol=fqn,
                instruccio=question,
                estat="rebutjat" if gate == "heimdall" else "error",
                porta=gate, rationale=rationale,
                src_b=src_len, out_b=0,
                in_b=len(instruction.encode("utf-8")), resp_b=0,
                tin=result.tokens_in if result else None,
                tout=result.tokens_out if result else None,
                cache_hit=result.cache_hit if result else None,
                ms=result.ms if result else None,
                prompt_ver=result.prompt_ver if result else None,
            )
```

And in `_query`, give the Heimdall branch the row it never wrote. It cannot
reuse `common`, which is built after the worker call and carries worker
fields that do not exist yet:

```python
        findings = heimdall.scan_payload(code, None, entropy=self.entropy_scan)
        if findings and not allow_secrets:
            self.log.record(
                op=op, fitxer=str(path), simbol=sym_label, instruccio=intent,
                src_b=len(code.encode("utf-8")), in_b=len(intent.encode("utf-8")),
                resp_b=0, estat="rebutjat", porta="heimdall",
                rationale="; ".join(str(f) for f in findings[:10]),
            )
            self._vor_record_heimdall(adapter.name, op, findings, "blocked")
            return Outcome(False, heimdall.describe(findings), gate="heimdall")
```

(If finding 4 lands first — and it should; see Ordering — this branch fires
only for unredactable findings, but it still has to log when it does.)

### Test plan

In `tests/test_delegation_surface.py`, beside the existing
`test_matches_and_prompt_ver_are_logged_per_symbol`:

`ClassifySymbolsTest`

- `test_a_worker_failure_is_logged_as_a_rejection_not_only_reported` — a
  `ScriptedWorker` answering for one symbol and a failure for another; assert
  `log.all_patches()` contains a row with `estat="error"`, `porta="worker"`
  and the failing symbol's `simbol`.
  *Can fail:* today there is no such row at all — run it before the fix.
- `test_a_heimdall_block_is_logged_with_the_gate_that_caused_it` — using
  `SECRET_METHOD_PHP` with `redact_secrets=False` (so the block is reached
  regardless of finding 4); assert a row with `estat="rebutjat"`,
  `porta="heimdall"`.
  *Can fail:* same — no row exists today.
- `test_the_logged_rejection_never_contains_the_secret_itself` — assert the
  logged `rationale` contains the pattern name `aws-access-key` and does not
  contain `AKIAABCDEFGHIJKLMNOP`.
  *Can fail:* log `heimdall.describe(findings)`… actually that is also safe;
  log the matched text instead and it fails. This test is what stops the
  fix from moving the secret into the log, which would be a worse bug than
  the one being fixed.
- `test_a_failed_call_still_spends_its_budget` — assert `engine.budget.calls`
  counts the failed symbol.
  *Can fail:* today it does not.
- `test_the_gate_report_counts_this_tools_rejections` — end to end: run a
  classify with one worker failure, then `engine.status()`, and assert the
  rendered "top rejections" line names `worker`.
  *Can fail:* today the line is absent, because the row is absent. This is
  the finding's actual consequence, tested at the surface where a human
  would notice it.

`DescribeSymbolTest` / `SummariseFileTest`

- `test_a_heimdall_block_is_logged` — the `_query` half.
  *Can fail:* no row today.

### Risk

Moderate, in one specific place: adding rows changes counts. Any test that
asserts on a total number of log rows, or on `status`' `jobs` line, after a
classify with rejections will shift. `grep -n "all_patches\|jobs " tests/`
before starting. The existing `test_a_secret_in_one_symbol_does_not_block_
the_others` is the likeliest to notice — and it is one of the three finding 4
rewrites anyway.

The `estat` vocabulary matters: `registre.py` derives `ok` as
`(estat = 'ok')`, so anything not literally `"ok"` counts as a rejection.
Both `"rebutjat"` and `"error"` behave correctly there.

---

## 3. `_deny_reason` leaves a relative path relative

### Confirmed state

`mcp_bifrost/hooks.py:211–215`:

```python
    target = Path(file_path)
    if not target.is_absolute():
        cwd = payload.get("cwd")
        if cwd:
            target = Path(cwd) / target
```

Confirmed. **Half the finding's description is not a bug, though.** It
worries about "a `cwd` that isn't actually the hook subprocess's own working
directory" — but that is the correct case: the payload's `cwd` is the
client's working directory, and a relative `file_path` in `tool_input` came
from that same client, so the payload's `cwd` is authoritative and the hook
process's own is irrelevant whenever `cwd` is present. The real hole is
narrower: **`cwd` absent or empty**, at which point `target` stays relative.

What that costs is worth spelling out, because it is worse than "checked
against the wrong directory". `Path("calc.php").parent` is `Path(".")`, and
`Path(".").parents` is empty — so `_bifrost_project_root` inspects exactly
`./.mcp.json` and nothing above it. Even when the hook happens to be running
inside the right project, any file below the root fails the scope check and
the deny silently never fires. `.exists()` has the same problem one level up.

`tests/test_hooks.py:193` covers the `cwd`-present case
(`test_resolves_a_relative_path_against_cwd`). Nothing covers its absence.

### The fix

```python
    target = Path(file_path)
    if not target.is_absolute():
        # The payload's own cwd is the client's working directory, which is
        # what a relative file_path is relative to — it wins over this
        # process's cwd whenever it is there. When it is not, this process's
        # cwd is a guess, but it is the same guess the editor makes, and it
        # is strictly better than leaving the path relative: an unresolved
        # path has an empty `parents`, so _bifrost_project_root looks for
        # .mcp.json in exactly one directory and the scope check fails for
        # every file that is not in the repository root. The gate then
        # declines to fire on precisely the edits it was built to block.
        target = Path(payload.get("cwd") or Path.cwd()) / target
    target = target.resolve()
```

The `.resolve()` is deliberate and does two jobs: it normalises `..`
segments before the `.mcp.json` walk, and it means a symlinked source file is
judged by the location it really lives in, which is the location whose
`.mcp.json` governs it. It also runs on absolute paths, which is a behaviour
change for them — `resolve()` on a non-existent path is not an error
(`strict=False` is the default), so the new-file branch is unaffected.

Optional tidy in the same edit: the `tool_name` check at line 217 sits
*after* the path resolution it does not need. Moving it above is free and
makes the function stop touching the filesystem for `Read`, which fires on
every read in the session.

### Test plan

In `tests/test_hooks.py::AdaptedFileDenyTests`, which already has the
fixture (`self.root` with `.mcp.json`, `self.root/"src"/"calc.php"`):

- `test_resolves_a_relative_path_with_no_cwd_in_the_payload` — `os.chdir` to
  `self.root / "src"` with an `addCleanup` restoring the old cwd; payload
  `{"tool_name": "Edit", "tool_input": {"file_path": "calc.php"}}`, no `cwd`
  key; assert `deny`.
  *Can fail:* run it before the fix. Today it returns `None` — `src/` has no
  `.mcp.json` and the walk never looks at the parent. This is the exact gap
  described above, and the test is its reproduction.
- `test_an_empty_cwd_is_treated_as_absent` — same, with `cwd=""`. Guards the
  falsy-check specifically, since `Path("") / "calc.php"` is `calc.php` and
  would silently reproduce the bug if someone wrote `payload.get("cwd", ...)`.
  *Can fail:* replace `or Path.cwd()` with `if cwd is not None` and it fails.
- `test_the_payloads_cwd_wins_over_the_hook_processs_own` — `chdir` to an
  unrelated temporary directory, pass `cwd=str(self.root / "src")`; assert
  `deny`.
  *Can fail:* "fix" the bug by always using `Path.cwd()` and this fails. It
  is the guard on the half of the finding that was not a bug.
- `test_a_relative_path_below_the_cwd_still_finds_the_project_root` —
  `chdir` to `self.root`, `file_path="src/calc.php"`; assert `deny`. Passes
  today by luck (`Path("src/calc.php").parents` happens to include `.`);
  keeping it pins the behaviour once `resolve()` is doing the work.

### Risk

Low but not zero. `.resolve()` on absolute paths is a real behaviour change:
in the (unlikely) setup where a project is reached through a symlink whose
target sits outside the directory carrying `.mcp.json`, the gate stops
firing. That is arguably correct — the `.mcp.json` that governs a file is the
one above where it actually lives — but it is a change, so run
`tests/test_hooks.py` in full, and if any macOS `/tmp` → `/private/tmp`
resolution starts biting the fixtures, resolve the fixture paths too rather
than dropping `resolve()`.

The `chdir` tests must restore the directory on failure as well as success —
use `addCleanup`, never a bare `os.chdir` at the end of the test, or one
failure cascades into the rest of the suite.

---

## 4. The read-only tools are stricter than the write path

### Confirmed state

`engine.py:281–283` (`_query`) and `engine.py:361–364` (`classify_symbols`)
both call `heimdall.scan_payload` and refuse on any finding. The write path,
`engine.py:946–957`, does something better:

```python
        vault = None
        if self.redact_secrets and not allow_secrets:
            red_src, red_ctx, vault, findings = heimdall.redact_payload(
                payload["src"], context, entropy=self.entropy_scan)
            if not findings:
                payload["src"], payload["ctx"] = red_src, red_ctx
            else:
                vault = None  # something unredactable remains; block instead
        else:
            findings = heimdall.scan_payload(payload["src"], context,
                                             entropy=self.entropy_scan)
```

Confirmed, and `self.redact_secrets` defaults to `True` (`engine.py:110`), so
the asymmetry is the default posture, not an edge case.

**This is the finding that needs the most design work, for a reason the
finding does not mention: three existing tests assert the current behaviour
on purpose, and fixing this makes all three fail.** `aws-access-key` is in
`heimdall.REDACTABLE` (`heimdall.py:132`), and the shared fixture
`SECRET_METHOD_PHP` (`tests/test_delegation_surface.py:187`) contains
`AKIAABCDEFGHIJKLMNOP` — a redactable secret. So:

- `DescribeSymbolTest::test_a_secret_in_the_symbol_blocks_the_send` uses
  `NeverCalledWorker`, which raises `AssertionError` the moment the call is
  allowed through. After the fix it *is* allowed through, redacted.
- `SummariseFileTest::test_a_secret_anywhere_in_the_file_blocks_the_send` —
  same.
- `ClassifySymbolsTest::test_a_secret_in_one_symbol_does_not_block_the_others`
  asserts `Config::withSecret` never reaches the worker and the outcome is
  not ok. After the fix it reaches the worker with a placeholder.

These are not incidental assertions; they are the current contract written
down. Changing them is the fix, and it has to be an explicit decision rather
than a test edit made to get green.

### The fix

Give the read paths the write path's posture, minus the return leg. A shared
helper on `Engine`, so the two read paths cannot drift from each other the
way they have drifted from `_run`:

```python
    def _screen_read(self, code: str, allow_secrets: bool
                    ) -> tuple[str, list, int]:
        """
        Heimdall for a read-only call: redact what can be redacted, block
        only what cannot.

        These two paths used to refuse on any finding at all, which made the
        lower-risk tools the stricter ones for identical input — a secret
        _run would have swapped for a placeholder and put back made
        describe_symbol refuse outright. Same posture as _run now, minus the
        return leg: _run restores the secrets into the block it writes back,
        and there is nothing to write back here, so the vault is deliberately
        discarded rather than kept. Restoring a placeholder into a prose
        answer would move the credential into the orchestrator's context —
        the one place this module exists to keep it out of — so the answer
        keeps the placeholder, which reads correctly and is inert.

        Returns the text to send, the findings that still block (empty when
        everything was redactable), and how many secrets were redacted.
        """
        if self.redact_secrets and not allow_secrets:
            red_src, _red_ctx, vault, blocked = heimdall.redact_payload(
                code, None, entropy=self.entropy_scan)
            if not blocked:
                return red_src, [], len(vault)
            return code, blocked, 0
        return code, heimdall.scan_payload(
            code, None, entropy=self.entropy_scan), 0
```

`_query` then becomes:

```python
        code, findings, redacted_n = self._screen_read(code, allow_secrets)
        if findings and not allow_secrets:
            ... the logged block from finding 2 ...
        self._vor_record_heimdall(adapter.name, op, findings,
                                  "overridden" if findings else "clean")
```

with `common["override"]` extended to record the redaction the way `_run`
does at `engine.py:975`:

```python
            override=(f"heimdall overridden ({len(findings)} findings)"
                      if findings else
                      (f"heimdall redacted {redacted_n} secret(s)"
                       if redacted_n else None)),
```

and `classify_symbols`' `one()` takes the identical two lines. Note `one()`
runs on a pool thread — `_screen_read` touches no database and no shared
mutable state, so that is safe; `heimdall.redact_payload` builds a fresh
`Vault` per call.

The context leg (`red_ctx`) is unused because both read paths send
`"ctx": []`. Pass `None` and ignore the return rather than pretending
otherwise.

### Test plan

The three tests above get **rewritten, not deleted** — each keeps its
subject and changes its expectation:

- `test_a_redactable_secret_is_sent_as_a_placeholder_not_refused` (replaces
  `test_a_secret_in_the_symbol_blocks_the_send`) — a recording worker;
  assert `outcome.ok`, and that the payload it received contains
  `__BIFROST_SECRET_0__` and does *not* contain `AKIAABCDEFGHIJKLMNOP`.
  *Can fail:* it fails today (the call is refused). The payload assertion
  fails if someone "fixes" this by simply dropping the Heimdall call.
- `test_an_unredactable_secret_still_blocks` — new fixture using a
  `private-key` PEM header, which is in `HIGH_CONFIDENCE` but deliberately
  **not** in `REDACTABLE` (`heimdall.py:124–131` explains why: the regex
  matches only the header, so redacting it would leave the body in the
  payload). `NeverCalledWorker`, assert `gate == "heimdall"`.
  *Can fail:* make `_screen_read` return `[]` unconditionally and it fails.
  This is the test that keeps the fix from becoming "stop checking".
- `test_the_answer_keeps_the_placeholder_and_never_the_secret` — worker
  returns prose containing `__BIFROST_SECRET_0__`; assert `outcome.message`
  still contains the placeholder and not the key.
  *Can fail:* add a `heimdall.restore()` call to the read path and it fails.
  It pins the "no return leg" decision, which is the part of this design a
  future reader is most likely to think was an omission.
- `test_a_redaction_is_recorded_in_the_log` — assert the row's `override`
  column says `redacted`.
  *Can fail:* omit the `override` change; the column stays `None`.
- `test_redact_secrets_false_restores_the_blocking_posture` —
  `Engine(redact_secrets=False)`, `NeverCalledWorker`, assert
  `gate == "heimdall"`.
  *Can fail:* ignore the flag in `_screen_read` and it fails. It also ties
  the new behaviour to the switch that already exists for it, so nobody has
  to add a second one.
- `test_a_redactable_secret_no_longer_removes_a_symbol_from_the_batch`
  (replaces `test_a_secret_in_one_symbol_does_not_block_the_others`) —
  assert both symbols reach the worker and the outcome is ok.
  *Can fail:* fails today.
- Keep a classify-level unredactable variant so the "one bad symbol does not
  sink the batch" property — the real point of the original test — is still
  covered: with a PEM-header symbol, assert the other symbol is still
  classified and the outcome carries `gate="classify"`.

### Risk

The highest of the six.

- Three deliberate assertions change meaning. Land this as its own commit
  with the rewrites in it, so the diff shows the contract change rather than
  burying it.
- Documentation may assert the old behaviour. `grep -rn "describe_symbol\|
  summarise_file\|classify_symbols" README.md docs/ CHANGELOG.md` and read
  every Heimdall sentence near them; CHANGELOG 0.1.9 describes these tools as
  keeping "the same one-shot `payload → Heimdall → worker` shape the write
  tools already use", which after this fix is more true than it was, but the
  prose should say redaction explicitly.
- A behavioural subtlety worth stating in the changelog: a redacted read
  answer can name a placeholder. That is the intended, safe outcome, and it
  will look like a bug to whoever sees it first.
- `entropy_scan` interacts: high-entropy findings are non-redactable by
  design (`heimdall.py:128–130`), so an entropy hit still blocks a read.
  Most tests set `entropy_scan=False` via `EngineTestBase.make_engine`;
  do not change that default while doing this.

---

## 5. `semantic_review` and `substance_gate` are unreachable from the server

### Confirmed state

`mcp_bifrost/server.py:646–668`. Line 660 is exactly:

```python
    engine = Engine(worker, DB_PATH)
```

`grep -rn "os.environ\|getenv" mcp_bifrost/server.py` returns one line —
`DB_PATH` at line 25. Confirmed: nothing else about the `Engine` is
configurable from outside the process.

The documentation gap is real and specific:

- `CHANGELOG.md:60` — "**Semantic review** (`Engine(semantic_review=True)`)"
- `docs/architecture.md:174` — "`Engine(semantic_review=True)` asks the
  actual question instead"
- `README.md:427` — "`Engine(semantic_review=True)` turns on a second,
  independent worker"
- `README.md:132`, `docs/manual.md:119`, `docs/comparison.md:71` — "Turn it
  on with `substance_gate=True` before bulk work."

Every one of these tells a reader to pass a constructor argument in a
process they do not construct. `grep -rn "semantic_review=True" tests/`
confirms `tests/test_delegation_surface.py` is the only caller in the repo.

### The fix

The server is launched by an MCP client from a `.mcp.json` entry — there is
no command line to hang a flag on, but every client's server config has an
`env` block. Environment variables, then, named like the ones already in use
(`BIFROST_DB`, `BIFROST_WORKER_MODEL`):

```python
def _flag(name: str, default: bool = False) -> bool:
    """
    An on/off switch read from the environment.

    The server is started by an MCP client from a .mcp.json entry, so there
    is no argv to put a flag on — `env` is the one field every client's
    server config already has. Unrecognised values warn rather than guess:
    both of these switches fail silently OFF, so `BIFROST_SEMANTIC_REVIEW=
    ture` would leave someone believing a gate is armed that is not, which
    is the worst failure this function can have.

    The warning goes to stderr. stdout is the JSON-RPC channel; a stray line
    there desynchronises the stream.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value not in ("0", "false", "no", "off", ""):
        print(f"mcp-bifrost: ignoring unrecognised value for {name}: "
              f"{raw!r} (expected true/false)", file=sys.stderr)
    return False
```

and at line 660:

```python
    engine = Engine(
        worker, DB_PATH,
        semantic_review=_flag("BIFROST_SEMANTIC_REVIEW"),
        substance_gate=_flag("BIFROST_SUBSTANCE_GATE"),
    )
```

**Deliberately not wired in the same change:** `redact_secrets`,
`entropy_scan`, `size_limit`, `budget`. The first two default to the safe
value and an env var that *weakens* a safety default is a different risk
decision from one that arms an extra gate — it should be argued on its own,
not ride along in a commit about reachability. `size_limit` and `budget` are
plausible follow-ups (`BIFROST_SIZE_LIMIT`, `BIFROST_MAX_CALLS`) and are out
of scope here.

The documentation lines above are part of the fix, not a follow-up. Each
should name the environment variable alongside the constructor argument —
the constructor argument is still correct for anyone embedding `Engine`, and
the env var is the only route for anyone running the installed server. Add a
CHANGELOG entry saying plainly that the feature shipped unreachable.

### Test plan

In `tests/test_server.py`, a new `ServerConfigTests`:

- `test_a_flag_is_off_when_the_variable_is_absent` /
  `test_a_flag_is_on_for_each_accepted_spelling` (subtests over `1`, `true`,
  `TRUE`, `yes`, `on`) / `test_a_flag_is_off_for_each_falsy_spelling` —
  direct tests of `_flag` with `patch.dict(os.environ, ...)`.
  *Can fail:* drop `.strip().lower()` and the `TRUE`/` true ` subtests fail.
- `test_an_unrecognised_value_is_off_and_warns` — capture stderr, assert the
  name appears in the warning and the result is `False`.
  *Can fail:* return `True` for anything non-empty and it fails.
- `test_the_warning_never_reaches_stdout` — capture both streams, assert
  stdout is empty. The suite already treats stdout discipline as
  load-bearing (`test_a_stray_answer_would_desynchronise_the_stream`); this
  is the same rule for a different writer.
  *Can fail:* change `file=sys.stderr` to a bare `print` and it fails.
- `test_the_env_vars_reach_the_engine_constructor` — `patch` on
  `mcp_bifrost.server.Engine` capturing kwargs, `patch` on
  `mcp_bifrost.server.DeepSeekWorker`, `patch.object(Server, "serve")` so
  nothing blocks on stdin, `patch.dict(os.environ, {"BIFROST_SEMANTIC_
  REVIEW": "1"})`; call `main()`; assert the captured kwargs carry
  `semantic_review=True` and `substance_gate=False`.
  *Can fail:* this is the finding's reproduction — against today's code the
  captured kwargs are empty. Run it first and watch it fail.

### Risk

Low. Default behaviour is unchanged (both flags absent → both `False` →
today's `Engine(worker, DB_PATH)`). The `main()` test must patch `serve` or
it blocks on stdin forever, and must patch `DeepSeekWorker` or it needs an
API key. Guard against environment leakage between tests by using
`patch.dict(os.environ, ..., clear=False)` with explicit removal of both
names in `setUp`, so a developer with `BIFROST_SEMANTIC_REVIEW` set in their
own shell does not get different results from CI.

---

## 6. The duplicated aggregation is in `registre.py`, not `calibra.py`

### Confirmed state — the finding names the wrong file

`calibratge/calibra.py`'s `main()` (line 391) does aggregate by hand, at
lines 454–478. But what it aggregates is not log rows:

```python
    for porta in ("json_ok", "offsets_ok", "syntax_ok", "sig_ok", "perimeter_ok",
                  "indent_ok", "identity_ok", "no_loss"):
        aplicables = [r for r in results if porta in r]
        if not aplicables:
            continue
        passen = sum(1 for r in aplicables if r[porta])
        print(f"  {porta:14s} {passen}/{len(aplicables)}")
```

Those are per-case calibration booleans out of `evaluate()`, over a JSON
results file `calibra.py` has just written. `grep -n "prompt_ver\|estat\|
porta" calibratge/calibra.py` finds `porta` only as this loop variable — the
word means "gate" in Catalan, and the review appears to have matched on it.
There is no `prompt_ver`, no `estat`, no log at all. `status._summarise`
cannot express any of this and should not try: a calibration run measures a
worker against synthetic tasks, and the operational log measures a server
against real ones. **Nothing in `calibra.py` should change.**

The duplication the finding describes is real, and it is in
`calibratge/registre.py`, lines 132–181: jobs / applied / rejected, per-op
counts, files touched, time totals, worker tokens, estimated saving, pass
rate by `prompt_ver`, rejections grouped by gate. Set beside
`status._summarise` (`status.py:81–103`) and `status._render_block`
(`106–123`) it is the same arithmetic printed with slightly different
padding. `registre.py` already imports `estimated_saving` from `status`
(line 34, with a comment saying the formula used to be duplicated and citing
CHANGELOG 0.1.10) — so this is the *rest* of that same consolidation, left
half-done.

The finding's parenthetical about a "selected subset of cases from one
calibration run" is about `calibra.py` and does not apply. `registre.py`
reads whole logs, exactly like `statuscli.py`. The signature question is
therefore easier than the finding suggests — and a different, harder one
takes its place, below.

### What actually blocks the reuse

Three things, all in `registre.py`'s row shape.

**Column names.** `read_sqlite` renames on the way out — `fitxer AS f`,
`(estat = 'ok') AS ok` (line 61–63) — and `FIELDS` (line 45) freezes that
vocabulary into the `.jsonl` export, which exists on disk in the wild.
`_summarise` reads `estat` and `fitxer`. Everything else `_render_block` and
`estimated_saving` touch — `op`, `porta`, `prompt_ver`, `tin`, `tout`, `ms`,
`src_b`, `out_b`, `in_b`, `resp_b` — is already named identically.

**A missing column.** `FIELDS` has no `session`, but `format_alltime`'s
header prints `len({r.get('session') for r in rows})` sessions. Feed it
registre's rows and it confidently reports "1 session(s)" for a ten-session
log.

**A number `_summarise` does not compute.** `registre.py:172–180` prints
rejections as a **gate × prompt-version cross-tab**. `_summarise` has
`by_gate` and `by_pv` as separate one-dimensional counters. This is the one
piece that is genuinely additional rather than duplicated.

### The fix

**Delete** from `registre.py`: lines 132–181 in full — the totals, the
`by_op` loop, every `print` from `jobs` through the rejections cross-tab, and
the `by_pv` group-by.

**Keep** in `registre.py`: `read_sqlite`, `read_jsonl`, `load`, `FIELDS`, the
`--export` writer (nothing to do with reporting), the `--detail` per-entry
table (per-row, not aggregate; `status` has no equivalent and should not
grow one), and the `log size` line, which needs the file `format_alltime`
only prints the path of.

**Add** to `registre.py` a boundary translation, and call the shared code:

```python
def _as_log_rows(entries: list[dict]) -> list[dict]:
    """
    registre's own vocabulary back into the log's.

    read_sqlite renames two columns on the way out (`fitxer AS f`,
    `(estat = 'ok') AS ok`) and the .jsonl export froze those names, so
    exports written by older runs still carry them. mcp_bifrost.status reads
    the log's real column names, which is correct — it is the log's module,
    and teaching it a second vocabulary would make the shared function the
    place two shapes have to be kept in sync, which is the drift the
    consolidation exists to end. So the renaming is undone here, where it was
    done.
    """
    return [{**e,
             "fitxer": e.get("f"),
             "estat": "ok" if e.get("ok") else "rebutjat"}
            for e in entries]
```

and in `main()`, replacing the deleted block:

```python
    print(format_alltime(_as_log_rows(entries), db_path=path,
                         worker_line=None, detail=True))
    print(f"  log size         {path.stat().st_size:,} bytes")
```

**Add** to `status.py`, in `_summarise`, the cross-tab — so the group-by
lives with the rest of the formula rather than staying hand-rolled in the
one file the finding is about:

```python
    by_gate_pv: Counter = Counter(
        (r.get("porta") or "(none)", r.get("prompt_ver") or "(unrecorded)")
        for r in rows if r.get("estat") != "ok")
```

and render it in `format_alltime` behind a parameter, so the live `status`
tool's output stays byte-identical:

```python
def format_alltime(rows: list[dict], *, db_path=None,
                   worker_line: str | None = None,
                   detail: bool = False) -> str:
```

```python
    if detail and s["by_gate_pv"]:
        lines.append("Rejections by gate x prompt version:")
        for (porta, pv), n in sorted(s["by_gate_pv"].items(),
                                     key=lambda x: -x[1]):
            lines.append(f"    {porta:16} {pv:18} {n}")
        lines.append("")
```

`detail=False` is what `Engine.status` and `statuscli.py` already pass by
omission, so neither changes. `registre.py` passes `True` — it is the offline
report where verbosity is the point.

**Also fix** the session-count header, which becomes a lie the moment
registre's rows reach it:

```python
    sessions = {r.get("session") for r in rows}
    header = ("All-time (this log):" if sessions == {None}
              else f"All-time (this log, {len(sessions)} session(s)):")
```

Adding `"session"` to `registre.FIELDS` and to `read_sqlite`'s `SELECT` is
worth doing in the same change — additive, so an old `.jsonl` still parses
with `session` absent and simply gets the shorter header.

### Test plan

`calibratge/registre.py` has **no tests at all** (`grep -rn "registre"
tests/` finds only two comments in `test_delegation_surface.py`). So step
zero is a characterisation test written *before* the refactor — and asserting
on the numbers, not the layout, since the layout is what changes:

`tests/test_registre.py`

- `test_the_totals_survive_the_move_to_the_shared_summary` — build a log
  through `PatchLog` with a known mix (three ok, two rejected across two
  gates, two prompt versions), capture `registre.main()`'s stdout, and
  assert on parsed values: five jobs, three applied, two rejected, both
  prompt versions present with their pass rates. Write it against the
  current code, watch it pass, then refactor and watch it still pass.
  *Can fail:* seed the log with four ok rows and the assertion is wrong —
  it reads real numbers out of real output.

Then the tests that only make sense after:

- `test_the_key_mapping_covers_every_column_the_shared_summary_reads` — the
  analogue of `AdaptedExtensionsSyncTests`, and the actual drift guard.
  Assert that `_as_log_rows` output keys are a superset of the columns
  `_summarise` and `estimated_saving` read (list them explicitly in the
  test; that list is the contract).
  *Can fail:* drop `"fitxer"` from the mapping and "files touched" silently
  becomes 0 — this is the failure it exists to catch, and it is exactly the
  class of silent disagreement the finding is about.
- `test_a_database_and_its_jsonl_export_produce_the_same_report` — export a
  log with `--export`, then report on both, assert identical output.
  `registre.py` claims the two sources are interchangeable in its own module
  docstring and nothing has ever checked it.
  *Can fail:* add a column to the `SELECT` and not to `FIELDS` and the two
  diverge.
- `test_rejections_are_grouped_by_gate_and_prompt_version` — on
  `format_alltime(rows, detail=True)`.
  *Can fail:* it fails today; `by_gate_pv` does not exist.
- `test_the_status_tools_output_is_unchanged_by_the_new_section` — assert
  `format_alltime(rows)` with `detail` omitted contains no cross-tab
  heading.
  *Can fail:* render it unconditionally and it fails. This is what protects
  the six existing `FormatReportTest` assertions from a report that quietly
  grew a section.
- `test_a_sessionless_export_does_not_claim_one_session` — rows with no
  `session` key; assert the header does not say "1 session(s)".
  *Can fail:* it fails today.

A test asserting "registre and status agree on the same rows" is
deliberately **not** on this list: after the refactor they are the same call,
so it could not fail, and an assertion that holds by construction is the one
thing `brainstorm/README.md` asks contributors not to write.

### Risk

`status.py` is shared by `Engine.status`, `statuscli.py` and now
`registre.py`, so run `tests/test_status.py` and `tests/test_statuscli.py`
in full. The default-argument discipline is what keeps the blast radius
small: if `detail` had no default, or defaulted to `True`, both existing
callers would change output and their tests would fail — that failure would
be correct, and would mean the parameter was designed wrong.

`registre.py`'s printed output changes wording (`saved (est.)` for
`estimated saving`, `time in worker` for `time`, `{op:16}` for `{op:14}`).
It is developer tooling with no downstream parser, so this is cheap, but say
so in the CHANGELOG rather than letting someone discover it in a diff of
their own notes.

---

## Ordering

**Independent, any order:** 1 (`log.py`), 3 (`hooks.py`), 5 (`server.py`),
6 (`registre.py` + `status.py`). No shared code, no shared tests.

**Coupled:** 2 and 4 rewrite the same six lines of
`classify_symbols.one()` and the same three lines of `_query`'s Heimdall
branch. Doing them separately means writing one diff and immediately
rewriting it. **Do them as a single change, applying 4's logic first and 2's
logging on top of the result** — 4 decides which findings still block, and 2
logs whatever remains. In the other order, 2's rejection-logging code is
written against a branch 4 then narrows.

Suggested sequence, cheapest and safest first:

1. **Finding 1** — smallest diff, only startup-crash fix, no dependencies.
2. **Finding 3** — self-contained in `hooks.py`, closes a silently-open gate.
3. **Finding 5** — self-contained in `server.py`, plus the doc corrections.
4. **Findings 4 + 2 together** — the contract change, in its own commit, with
   the three rewritten tests visible in the diff.
5. **Finding 6** — last, because 2 and 4 change which rows land in the log,
   and finding 6's characterisation test reads real numbers out of a real
   log. Landing it after means writing that test once.

One soft dependency worth naming: 6's cross-tab section becomes materially
more useful *after* 2, because 2 is what makes `classify_symbols`' own
rejections appear in it at all. That is the finding's stated consequence and
the two fixes meeting is where it becomes visible.

## Checking the whole thing

Full-suite run after every one of the five commits, compared against the
495 / 139 baseline. Exactly one commit should change that number in the
minus direction before its own test rewrites land — finding 4's — and only
by the three tests named above. Any other regression is a real one.
