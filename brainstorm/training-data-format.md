# Training data — format and storage options

**Status: exploration, nothing collected yet.** Written 2026-08-30. Answers
two questions raised in conversation: could a 3B model, distilled on this
project's own real (payload → DeepSeek response) pairs, be accurate enough
for the four languages this tool manages — and if so, what should the
data actually look like on disk. `training-data/` (gitignored — see
`.gitignore`) is where it will live once collection starts.

Nothing collects data yet. Today's operational log
(`mcp_bifrost/log.py`) deliberately stores lengths, not text
(`src_b=len(original)`, never the bytes themselves) — the same
secret-conscious posture Heimdall applies elsewhere. Turning that on for
training purposes is a real decision, not a flag flip, and is out of scope
for this document.

## Format: JSONL, chat-messages schema

**JSONL** (one self-contained JSON object per line) is the de facto
standard input format across essentially every fine-tuning path worth
considering: OpenAI's fine-tuning API, Together.ai, Unsloth, Axolotl,
LLaMA-Factory, and Hugging Face's `datasets`/`trl` both read it natively.
A single huge JSON array is the one shape to avoid — it cannot be streamed,
appended to, or partially read without parsing the whole file.

**Within JSONL, the messages schema — not prompt/completion, not
Alpaca-style instruction/input/output:**

```json
{"messages": [
  {"role": "system", "content": "<the exact system prompt used>"},
  {"role": "user", "content": "<the exact JSON payload sent, as the user turn>"},
  {"role": "assistant", "content": "<the exact JSON response text>"}
]}
```

This is not a new shape invented for this project — it is a direct
transcription of what `worker.py`'s `run()` already sends over the wire
(`SYSTEM_PROMPT`, then the payload as the user message's content, then the
model's own response). Every fine-tuning tool above accepts this schema
with no reshaping, which the older `{"prompt": ..., "completion": ...}` and
Alpaca-style `{"instruction": ..., "input": ..., "output": ...}` formats
both need translation to reach anyway, for no benefit — there is no
information the messages schema cannot represent that the older ones can.

**Metadata travels alongside, not inside, the `messages` array:**

```json
{
  "messages": [ ... ],
  "meta": {
    "lang": "python",
    "op": "fix_symbol",
    "prompt_ver": "33c02d9c",
    "gate_outcome": "ok",
    "porta": null,
    "timestamp": "2026-08-30T21:00:00Z",
    "source": "calibration"
  }
}
```

Every tool listed above ignores unrecognised top-level keys, so `meta`
costs nothing at training time and is what makes the data usable for
anything beyond a single undifferentiated dump: filtering to only
`gate_outcome == "ok"` examples for supervised fine-tuning, holding out one
`lang` to test cross-language transfer, or pairing an `"ok"` and a
`"rejected"` response to the same input for preference-style training
(DPO) later, without collecting anything twice.

## Storage options

Three shapes, in increasing order of how much querying they buy before you
pay an export step. None is wrong; they trade off differently.

### A — One flat JSONL file per language

```
training-data/php.jsonl
training-data/python.jsonl
training-data/java.jsonl
training-data/javascript.jsonl
```

Simplest possible thing. Append-only, `wc -l` tells you how much you have,
`shuf`/`split` work directly on it, and it is literally the file you hand a
fine-tuning job with zero conversion. Downside: pruning a bad batch (a
prompt version that turns out to have been buggy, say) means rewriting the
whole file, and there is no way to ask "how many `ok` examples do I have
for `insert_symbol`" without scanning it.

### B — JSONL partitioned by language and date

```
training-data/python/2026-08-30.jsonl
training-data/python/2026-08-31.jsonl
training-data/java/2026-08-30.jsonl
```

Same schema as A, split so that a bad day or a bad prompt version is one
file to delete, not a rewrite. Slightly more bookkeeping (more files,
concatenate before training), and still no querying beyond what `grep`
gives you.

### C — SQLite as the source of truth, JSONL as an export

```
training-data/training.db
```

One table (`payload`, `response`, `lang`, `op`, `prompt_ver`,
`gate_outcome`, `porta`, `created_at`), mirrors the pattern this project
already uses for the operational log (`PatchLog`, SQLite, durable) versus
`calibratge/`'s own JSONL-shaped result dumps (derived, disposable,
regenerated per run). Querying is plain SQL — "every `ok` PHP example from
prompt version X", deduplication, date ranges — and a five-line export
script turns a query result into the JSONL a training run actually
consumes. Costs one script nobody has to write until the first real
training run is imminent; buys the ability to curate the dataset instead
of only appending to it.

**Leaning, not a decision:** C, for the same reason the operational log is
SQLite and not a growing log file — the moment there is enough data to
train anything, there will also be a reason to ask a question of it that a
flat file cannot answer cheaply, and retrofitting that later means a
one-time migration instead of a five-line script written up front. But this
is exactly the kind of call worth making once real volume exists, not
before — nothing here blocks starting with A and moving to C later, since
the export step exists either way.

## What still has to be decided before any data actually accumulates

1. **What gets logged, and where.** Full request/response text is not
   logged today, for reasons that still apply — this is new surface, not a
   flag on the existing log.
2. **Heimdall's relationship to this data.** The existing redact-then-restore
   flow means a secret never reaches the worker, but the *restored* text is
   what gets written to disk in production. Whether training data should
   capture the pre-restore (placeholder) or post-restore (real) version — or
   simply exclude any example that ever triggered a Heimdall finding — is a
   decision this document does not make.
3. **Volume plan.** ~112 real jobs exist all-time as of 2026-08-30. Getting
   to a usable training set almost certainly means deliberately running
   calibration-style batches at scale across all four languages, not
   waiting for organic production use to accumulate enough.
