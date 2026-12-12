# MCP-Bifrost — what it is, what it does, how to run it

## What it is

An **MCP server**. Not a fork of anything, not a wrapper around an existing
tool — an original, standalone implementation of the Model Context Protocol
that a coding agent connects to as one more tool provider.

It sits between two models and does the part neither of them should:

```
you ──▶ Claude ──────────▶ MCP-Bifrost ──────────▶ DeepSeek
        decides what        parses, validates,      writes one
        and how, splits     applies, records        isolated block
        the work up
```

**Claude is the mastermind. DeepSeek is the minion.** Claude decides what
needs doing and how, and splits the work into isolated units. DeepSeek writes
the code for one unit at a time and decides nothing. Bifrost is the nerve
between them, and the only component allowed to touch your files.

That division is the whole idea. The expensive model's context is spent on
judgement; the cheap model does the typing; and a deterministic layer in the
middle refuses to write anything it cannot verify.

## What it is for

Not "fix this bug." For a single edit, an agent has to read the code anyway
to say what it wants, so routing it through a second model saves little.

Bifrost earns its place on **volume** — one instruction applied across many
symbols that the orchestrator never reads:

> "Add a docblock to every method in this class."
> "Switch every call to the old API."
> "Add error logging to every method in this directory."

| | Agent does it all | Via Bifrost |
|---|---|---|
| 202 methods × ~800 tok | **~161,000 tok** — exceeds a context window | ~15,000 tok |

That is a job that did not fit before, not a job that got slightly cheaper.

## What it can do

Fifteen tools:

| Tool | What it does |
|---|---|
| `fix_symbols` | one instruction across many symbols — **the main one**. Calls in parallel, writes in series |
| `fix_symbol` | rewrite one named function, method or class |
| `fix_range` | rewrite an explicit line range, for code outside any symbol |
| `describe_symbol` | read-only: what does one symbol do? No gate — nothing is written |
| `summarise_file` | read-only: what does a whole file do? Same shape, file scope |
| `classify_symbols` | read-only: filter/classify every symbol in a file by one question, in parallel |
| `status` | read-only: calls made, tokens spent/saved, rejections by gate, budget, uptime |
| `insert_symbol` | add a method or class next to an existing one |
| `insert_case` | add a branch to a `switch` router |
| `create_file` | write a new file, optionally **by analogy** with an existing one |
| `patch_group` | several operations as one transaction: all land, or none |
| `export_docs` | turn the log into a changelog. On demand only |
| `publish_session` | put the batch on a branch as one reviewable commit |
| `revert_patch` | undo one patch |
| `revert_session` | undo the whole batch, newest first |

### Languages

**PHP, Python, Java, and JavaScript.** PHP, Python and Java are each
analysed with their own official tooling — `token_get_all()`, `ast`, and the
JDK's own Compiler Tree API (`com.sun.source.*`, an exported, documented
package, reachable with no special flags) — rather than a common
third-party grammar. That is less uniform and more faithful, and fidelity
is what matters when the answer decides whether a file gets overwritten.
Java's `.parse()` never resolves imports or types, matching every other
language's syntax-only gate 1 boundary; a compile-once cache
(`~/.cache/mcp-bifrost/`, keyed by JDK version) avoids recompiling the
extractor on every call.

JavaScript has no equivalent official AST-producing tool, only `node --check`
for syntax validation (which this project uses, unmodified — validation is
still the runtime's own answer, never a compromise). Extraction accepts one
exception: Acorn, vendored as a single pinned, hash-checked file rather than
an `npm`-resolved dependency, so `pyproject.toml`'s dependency list stays
empty. See `brainstorm/java-javascript-final-plan.md` §1 for the full
reasoning and `mcp_bifrost/languages/vendor/PROVENANCE.md` for exactly what
was vendored.

Adding a language means writing one adapter; the rest of the system does
not know what it is patching. All four languages are now calibrated
against a real worker (`brainstorm/calibration-results.md`,
`brainstorm/calibration-js.md`, `brainstorm/calibration-java.md`).

### What it will not do

- Write anything that fails a validation gate.
- Send a credential to the worker (see Heimdall, below).
- Overwrite a file through `create_file`.
- Patch a file outside a git repository — rollback depends on git's object
  store.
- Touch a symbol over ~150 lines, where the whole premise stops paying.
- Push, branch or open a pull request as a side effect. Those are separate,
  explicit tools.

## How it keeps your code safe

Nothing reaches disk until every gate passes:

| Gate | Checks | Default |
|---|---|---|
| **offsets** | the block on disk is byte-identical to what we sent the worker | on |
| **syntax** | the reconstructed file parses (`php -l`, `ast.parse`) | on |
| **one symbol** | the returned block defines exactly one thing | on |
| **substance** | no call, variable or control keyword silently vanished | **off** |

The substance gate ships disabled. It is a coarse regex check that never
fired during calibration, and a gate that rejects good patches is worse than
one waiting to be armed — but that means three gates protect you by default,
not four. Turn it on with `substance_gate=True` before bulk work (or, for the
installed server, `BIFROST_SUBSTANCE_GATE=1` in its `.mcp.json` `env` block).

A "perimeter check" comparing bytes outside the target range was specified,
built, and then **deleted**: the server constructs the file as
`original[:start] + block + original[end:]`, so the perimeter is preserved by
construction and the check could never fail. During calibration it reported
9/9 while three files were left syntactically broken.

**Rollback** uses git as the content-addressed database it already is:
`git hash-object -w` before each patch, `git cat-file blob` to restore. No
snapshot format, no extra disk, and it works with a dirty working tree.

**Heimdall** guards the bridge. Where a secret is a self-contained token it is
swapped for a placeholder, the worker transforms the code around it, and the
original goes back before the file is written — so the work proceeds and the
credential never leaves your machine. Every placeholder must return exactly
once or nothing is written. What cannot be safely redacted blocks instead.
Findings carry a pattern name and a line number, never the matched text.

**gitleaks**, if installed (8.19 or later), runs as a second pass over the
already-redacted text and adds its ~200 vendor rules; anything it finds
blocks the send. It costs about 0.7s per call. `BIFROST_GITLEAKS=auto`
(default) uses it when it is on PATH, `off` skips it, `required` refuses to
start without it. `status` says which passes are running.

---

## Installing

### Requirements

- Python 3.11+ — **standard library only**, no `pip install` needed
- `php` on `PATH` if you patch PHP (PHP 8.x; also used for validation)
- `git` — rollback depends on it
- A worker: a DeepSeek API key, **or** any OpenAI-compatible endpoint
  (Ollama, llama.cpp, LM Studio, vLLM) via `BIFROST_WORKER_BASE_URL` — no key
  needed for a local one. One local model has now been measured
  (`qwen2.5-coder:7b`, Q4_K_M): perfect on the identity and guard tasks,
  0/3 on adding a docblock, and over a minute per case. See the README's
  worker-compatibility table, and measure yours before trusting it.
- `gh` only if you want `publish_session` to open pull requests

### Get it

```bash
pipx install mcp-bifrost      # or: uv tool install mcp-bifrost
```

Or from source:

```bash
git clone https://github.com/ArnauFerma/MCP-Bifrost.git
cd MCP-Bifrost
python3 -m unittest discover tests    # 637 tests, ~2.5 min
```

Without `php` installed this ends in `OK (skipped=80)`: those tests shell out
to the real tokenizer and have nothing to check without it. Without `git`,
another 86 skip. Neither is a failure, and neither is a silent pass — the
skip count is the honest report of what your machine could verify.

### Connect it to Claude Code

Add it to `.mcp.json` in the project you want to patch:

```json
{
  "mcpServers": {
    "bifrost": {
      "command": "mcp-bifrost",
      "cwd": "/path/to/the/project/you/are/patching",
      "env": { "BIFROST_DB": ".bifrost/history.db" }
    }
  }
}
```

`cwd` is the repository being patched, not Bifrost's own directory. The log
lands in `.bifrost/` there — add it to that project's `.gitignore`.

**The API key does not go in this file.** Put it in `.bifrost.env` at your
project root and keep it out of version control:

```bash
echo "DEEPSEEK_API_KEY=sk-..." > .bifrost.env
chmod 600 .bifrost.env
echo ".bifrost.env" >> .gitignore
```

The server reads that file when the environment does not carry the key,
walking up from its working directory. Relying on an exported variable
instead works right up until whoever launches the client forgets to export
it — and a missing MCP server does not announce itself, it simply fails to
appear in the tool list.

Restart Claude Code and the fifteen tools appear.

### Choosing which model does the work

The three environment variables above configure exactly one worker, which
then serves every call. That is still supported and still the default. If you
want more than one — a local model for the bulk work and a hosted one behind
it, or a different model for each kind of call — write an entity
configuration file instead.

```bash
mcp-bifrost-worker init          # writes .bifrost/entities.toml
mcp-bifrost-worker list          # shows what the server would actually use
```

The file names each worker and assigns them to roles:

```toml
[entities.deepseek]
base_url    = "https://api.deepseek.com"
model       = "deepseek-chat"
api_key_env = "DEEPSEEK_API_KEY"     # the VARIABLE NAME, never the key

[entities.qwen-local]
base_url = "http://100.107.14.64:11434/v1"   # Ollama, no credential needed
model    = "qwen2.5-coder:7b"

# Ordered preference. The first enabled entity serves the call; later ones
# are tried only if an earlier one fails at the transport level.
[roles]
transform = ["qwen-local", "deepseek"]
query     = ["qwen-local"]
review    = ["deepseek"]
```

**Roles are the reason to bother with this**, more than failover.
`transform` writes code, `query` answers `describe_symbol` and
`summarise_file`, and `review` is the semantic-review gate. That gate's whole
job is to catch a worker silently dropping logic — so pointing it at the same
model that just wrote the code, or at a weaker one, turns it into a rubber
stamp. Until now there was no way to say otherwise.

Edit the file by hand, or through the command:

```bash
mcp-bifrost-worker add qwen-local \
    --base-url http://100.107.14.64:11434/v1 --model qwen2.5-coder:7b
mcp-bifrost-worker add deepseek \
    --base-url https://api.deepseek.com --model deepseek-chat \
    --api-key-env DEEPSEEK_API_KEY          # the NAME, never the key

mcp-bifrost-worker use transform qwen-local deepseek
mcp-bifrost-worker disable qwen-local      # take it out of service by hand
mcp-bifrost-worker enable  qwen-local
```

`add` creates the file if there is none, and refuses to redefine a name that
already exists. Adding an entity does **not** put it into any role — it says
so, and tells you the `use` command that would.

### When the local machine is switched off

You do not have to `disable` it. The pool checks whether an endpoint is
reachable before sending work to it: once at the start of a session, then
every ten calls.

That interval is the whole design. Without a check, every call made while
the laptop is off pays that endpoint's full connect timeout before falling
back to the hosted one — and the only way out was to edit the configuration
and restart. Checking on *every* call would instead spend a round trip each
time. Once at the start and every tenth call afterwards costs about a tenth
of one round trip per call, and a machine that comes back online is picked
up again on its own, with no restart.

The probe is a `GET {base_url}/models` with a 5-second timeout — much
shorter than a worker call, because it only asks whether anything is
listening. It never sends a completion and never spends worker tokens, and
it proves nothing about whether the model is any *good*: only that something
is there. Three outcomes are distinguished, because they have different
fixes:

| State | Meaning |
|---|---|
| `up` | the endpoint answered |
| `down` | nothing usable came back — connection refused, timeout, DNS |
| `error` | it answered with an HTTP error, e.g. a 401 from a bad key |

**A probe is advisory, never authoritative.** It checks a different endpoint
than the one that does the work, so if every candidate for a role looks
down, the pool tries them anyway rather than refusing — a gateway that
serves completions but not listings must not be able to take your worker
offline on the strength of a check that proves nothing about the real path.

State *changes* are recorded in the log's `health` table, and only changes: a
laptop that was off all afternoon produces one row, not one per ten calls.
`mcp-bifrost-status` renders them under **Worker health**, which is the only
place an endpoint that was never reachable shows up at all — it produced no
patches, so it is invisible in every other section.

Three rules worth knowing before you rely on it:

- **Keys are referenced by variable name, never by value.** `api_key_env`
  holds the name of an environment variable. A configuration file pleasant to
  edit is a configuration file that eventually gets committed.
- **The environment wins wholesale.** If `BIFROST_WORKER_BASE_URL` or
  `BIFROST_WORKER_MODEL` is set, the file is ignored *entirely* — which keeps
  every existing setup working and gives CI a one-line override.
  `mcp-bifrost-worker list` says so loudly when that is happening, and shows
  both what is in effect and what is being ignored, because a silent override
  is exactly the failure this project refuses to ship.
- **Fallback happens on transport failures only** — a refused connection, a
  timeout, an HTTP error. If a model returns a malformed or unusable answer,
  that result is returned as-is rather than quietly retried on something
  stronger. A bad answer is a quality problem you need to see, not a billing
  event to absorb.

Every fallback is recorded in the operational log's `entity` column and
announced once per session in the tool response, so a batch half-written by
your second-choice model never looks like a batch written by your first.
`mcp-bifrost-status` breaks the pass rate down by entity, which is what makes
"is the local model actually good enough?" a question you can answer from
data rather than impression.

### Checking the tools are actually being used

`status` (read-only, no gate) reports what this server has actually done in
the current connection and across the whole log: calls, tokens spent,
estimated tokens saved from the orchestrator's own context, gate rejections
by type, and budget remaining. Call it any time — including right after
installing, to confirm the server is wired up at all.

### Calibrate against your own code first

Before trusting it, measure whether the worker handles *your* codebase:

```bash
export BIFROST_TARGET=/path/to/your/project
export DEEPSEEK_API_KEY=sk-...
python3 calibratge/calibra.py --cases 9
```

It picks real methods out of your code, sends them through the same schema
the server uses, and reports what came back — byte-identical on the identity
task, syntactically valid, nothing lost. A tenth of a cent, and it answers
the only question that matters before you point this at anything.

### Or drive it directly

```python
from pathlib import Path
from mcp_bifrost.engine import Engine
from mcp_bifrost.worker import DeepSeekWorker

engine = Engine(DeepSeekWorker(), Path(".bifrost/history.db"))
print(engine.fix_symbol("src/Thing.php", "Thing::compute",
                        "Add a guard returning null on empty input").render())
```

### Before you point it at anything that matters

1. **Commit first.** Rollback is reliable, but a clean starting point is
   cheaper than trusting it.
2. **Start on low-risk files.** A directory of small, uniform classes is a
   good first target; the 4,000-line one is not.
3. **Read the first batch's diff.** Not the tenth.
4. **Have something that fails when the code breaks.** See below.

---

## Command reference

Every command answers `-h`. This table is the map; the `-h` is the detail.

| I want to… | Run |
|---|---|
| register the server with Claude Code | `claude mcp add bifrost -- mcp-bifrost` |
| give it a worker key | `echo "DEEPSEEK_API_KEY=sk-..." > .bifrost.env && chmod 600 .bifrost.env` |
| remind Claude to use the tools | `mcp-bifrost init-hook` (one project) or `mcp-bifrost init-hook --global` |
| see what it has done, spent and refused | `mcp-bifrost-status` (or `mcp-bifrost-status path/to/project`) |
| add gitleaks as a second secret scan | install gitleaks ≥ 8.19; nothing else (`BIFROST_GITLEAKS=required` to insist, `off` to skip) |
| start a worker configuration file | `mcp-bifrost-worker init` |
| see which workers the server would use | `mcp-bifrost-worker list` |
| add a worker | `mcp-bifrost-worker add NAME --base-url URL --model MODEL [--api-key-env VAR]` |
| choose who serves a role, in order | `mcp-bifrost-worker use transform NAME [NAME...]` (roles: `transform`, `query`, `review`) |
| take a worker out of service | `mcp-bifrost-worker disable NAME` / `enable NAME` |
| see whether Vör records this project | `vor` |
| start / stop recording training data | `vor on` / `vor off` |
| send training data to a central collector | `vor central http://<tailscale-ip>:8797` (asks for the machine token) |
| keep it on this machine again | `vor local` |
| write the training data out | `vor export data.jsonl` |
| delete this project's training data everywhere | `vor forget` (`--local`: only here) |
| check what a sync would send, without sending | `mcp-bifrost-sync --once --dry-run` |
| run the central collector | `deploy/collector/install.sh` (see the next section) |

Nothing here touches your code: only the MCP tools edit files, and only
through the gates above.

## Training data and the central register (optional)

Two things are off unless you turn them on, and they are separate.

**Vör** records, per project, the code a worker was given, your instruction,
the model's answer and whether it landed — so a smaller model can later be
trained on your own edits. It is off by default in every project.

```sh
vor                 # status: on or off here, where the data goes, consent
vor on              # asks y/N in a terminal, then records consent
vor export data.jsonl
vor off
vor forget          # deletes this project's Vör data (collector first, then here)
```

Data lives in `<project>/.bifrost/vor.db`, which is kept out of git.
`.bifrost/history.db` — the undo log — is a different file, and `vor forget`
never touches it.

**Consent** is deliberate, not unforgeable. `vor on` refuses to run without
a terminal; it writes `.bifrost/vor-consent.json` with the OS user, the time
and the exact text you agreed to (and its sha256). The agent hook stops
agents from writing that file or running `vor on` / `vor forget` themselves.
Someone with a shell on the machine can still write it by hand.

**The central register** is for several machines. One host runs a collector
(a hardened Docker container, reachable over Tailscale); every other machine
points at it, and a background thread in the MCP server ships rows every
`sync_interval` seconds (60 by default). No restart is needed after changing
the destination.

```sh
# on the collector host, once
deploy/collector/install.sh --configure-this-host

# for each other machine: create its token on the host…
docker exec bifrost-collector mcp-bifrost-collector add-machine laptop --store /data
# …and give it to the machine
printf '%s' '<that token>' | vor central http://<tailscale-ip>:8797
```

Then, in each project whose data should go to the centre, run `vor on`.
Note the asymmetry: **usage data** (patches, health, sessions, Heimdall
counts — numbers, paths and outcomes, no code) syncs from *every* project on
the machine as soon as a central destination is set, with no per-project
step. **Training rows** sync only from projects with consent, and the
collector refuses them from a project whose consent record it has not
received. The collector's page at `http://<tailscale-ip>:8797/` shows
usage and row counts only — never code, prompts or answers — and asks for a
viewer token (`add-viewer`). Backup, deletion, tokens and why there is no TLS:
[deploy/collector/README.md](../deploy/collector/README.md).

---

## The part you should not skip

Bifrost validates *form*: that a file parses, that a symbol still exists,
that nothing vanished from a block. **No gate here understands what your code
means.** A worker can return something that compiles perfectly and is
semantically wrong, and nothing in this repository will notice.

Automating bulk changes over a codebase with no test coverage multiplies your
risk surface exactly as fast as it multiplies your productivity. If you have
no way to find out that something broke, Bifrost will help you break things
faster.

Full coverage is not the ask. Something executable that loads your classes,
exercises the main paths and fails loudly is enough — and you can build it
*with* Bifrost, against low-risk code, as its first real job.

Two pieces did the job on the codebase this was built against, and the shape
generalises:

- **A structural pass** that needs no data: every file parses, every class
  loads, every route resolves to a handler that exists, no duplicate route
  labels, every `require` points at something. It catches exactly what an
  automated editor breaks, in seconds, with zero risk.
- **A runner over whatever tests you already have**, using their exit codes
  rather than their output. Snapshot your database before, restore it after,
  and **verify the restore by hash** — a restore that silently fails is
  worse than none, because nobody finds out until data is missing.

Building that exposed two tests that had never been able to fail: they
printed their failures and exited zero, so every runner would have counted
them green forever. Assume yours has some of those, and check.

---

## Responsibility

**You are responsible for what this does to your code.**

It is a tool that edits source files automatically using a language model.
It is licensed under Apache 2.0, which means, in the plain words of section
7: it is provided **"AS IS", without warranties or conditions of any kind**.
Nobody who wrote it is liable for what it changes, breaks, or costs you.

Concretely, and none of this is theoretical:

- The worker is a third-party API. Code you patch is sent to it. Heimdall
  reduces that exposure; it does not eliminate it, and it cannot know what
  *you* consider sensitive.
- API calls cost money. There are spending limits, and they are yours to set.
- The gates catch syntax and structure. They do not catch wrong.
- Rollback depends on git. Outside a repository there is none, which is why
  patching outside one is refused.

Read the diffs. Run your tests. Deploy on purpose.

---

## Contributing

**Contributions are welcome — all of them.** Bug reports, a language adapter,
a better secret pattern, a gate nobody thought of, a correction to the docs,
or an argument that something here is wrong.

That last one especially. This project has already deleted one validation
gate and rejected another for being tautological, refuted two of its own
design claims with measurement, and found four real bugs in its own code
through adversarial review. Being shown you are wrong early is the cheapest
thing that happens to a project like this.

One convention, and it is the one that matters:

> **Every test must be able to fail.**
>
> An assertion that holds by construction is worse than no assertion: it
> emits a positive signal without inspecting anything. If you write one,
> delete it. When a test covers something important, break the code on
> purpose and confirm the test notices.

Beyond that: standard library where possible, comments that explain *why*
rather than *what*, and no new dependency without a reason that survives
being questioned.

Apache 2.0 means contributions arrive under Apache 2.0 (§5). There is no CLA
and nothing to sign.

---

## Where to read further

| Document | What it is |
|---|---|
| [architecture.md](architecture.md) | what gets built and why |
| [critical-review.md](critical-review.md) | a fresh-eyes pass hunting for reasons this fails — twelve findings, two later refuted by measurement |
| [calibration.md](calibration.md) | what the worker actually did when asked, and the bug it exposed |
| [licensing.md](licensing.md) | what we consume, what we grant |
| [deploy/collector/README.md](../deploy/collector/README.md) | installing and running the central collector: tokens, backup, deletion |

[`brainstorm/`](../brainstorm/) holds the working record: the original spec,
the design journal across five revisions, the adversarial review, and the
calibration results. This directory is the reference and wins where the two
differ — the journal is kept for how the conclusions were reached, including
the two findings that measurement later refuted.
