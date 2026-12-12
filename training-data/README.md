# training-data/

Gitignored (`.gitignore`) except this file — everything else here will be
real request/response pairs with real code in them, never committed.

See `brainstorm/training-data-format.md` for the format decision (JSONL,
chat-messages schema) and the three storage-layout options (flat
per-language files, date-partitioned files, or a SQLite source of truth
exported to JSONL on demand). Nothing is collected yet; that document also
lists what has to be decided first (what gets logged, how it interacts
with Heimdall's redaction, and a volume plan).
