"""
The MCP server.

Deliberately thin. All sequencing lives in engine.py so it can be tested
without a protocol in the way; this file only maps tools onto it and writes
the tool descriptions the orchestrator will read.

Those descriptions matter more than they look. An orchestrator will reach
for a tool because it exists, so the descriptions say plainly when NOT to
use it — see the note on `fix_symbol`.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import __version__
from .budget import Budget
from .engine import Engine

from . import centralview, config as _config, heimdall, sync as _sync, vor as _vor
from .vor import warning_banner

# Tools that never call the worker: Vör's per-call banner is for the calls
# whose code and answer are stored, so these do not carry it.
_NO_WORKER_TOOLS = frozenset({
    "status", "revert_patch", "revert_session", "publish_session",
    "export_docs", "central_status",
})

# Where the operational log lives, relative to the project being patched.
DB_PATH = Path(os.environ.get("BIFROST_DB", ".bifrost/history.db"))

WHEN_NOT_TO_USE = (
    "Skip this only when the edit is too small for a symbol boundary to "
    "matter — a one-line typo, a single config value, a comment. Anything "
    "that changes what a function does should go through here even when "
    "you already read the code: unlike a manual edit, this re-resolves the "
    "symbol by name (immune to line drift from earlier edits landing in "
    "the same file), validates syntax before writing, and is rollback-able "
    "from a saved git blob. Having read the file first buys a manual edit "
    "none of that."
)

TOOLS = [
    {
        "name": "fix_symbols",
        "description": (
            "Apply ONE instruction across MANY symbols. This is the tool this "
            "server exists for. For a single target, use fix_symbol instead — "
            "the parallel worker calls here only pay off once there is more "
            "than one. The order-of-magnitude win is a transformation stated "
            "once and applied to symbols you never read: 'add a docblock to "
            "every method here', 'switch every call to the new API'. "
            "Worker calls run in parallel, writes run in series, and each "
            "symbol is re-resolved by name just before its write, so earlier "
            "patches moving later offsets is not a problem."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "targets": {
                    "type": "array",
                    "description": "Objects with 'file_path' and "
                                   "'symbol_name'. An optional per-target "
                                   "'instruction' overrides the shared one, "
                                   "and an optional per-target "
                                   "'allow_secrets' (boolean) sends that one "
                                   "target's flagged content in clear, as in "
                                   "fix_symbol — recorded in the log.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "file_path": {"type": "string"},
                            "symbol_name": {"type": "string"},
                            "instruction": {"type": "string"},
                            "context": {"type": "array",
                                        "items": {"type": "string"}},
                            "allow_secrets": {"type": "boolean"},
                        },
                    },
                },
                "instruction": {"type": "string",
                                "description": "Applied to every target that "
                                               "does not carry its own."},
                "max_parallel": {"type": "integer",
                                 "description": "Concurrent worker calls, "
                                                "default 6."},
                "verify": {
                    "type": "string",
                    "description": "Optional shell command run ONCE after "
                                   "every write in the batch has landed, "
                                   "cwd the repo root. Non-zero exit rolls "
                                   "back every write this call made, in "
                                   "reverse order, and returns the "
                                   "command's output instead of reporting "
                                   "success.",
                },
            },
            "required": ["targets"],
        },
    },
    {
        "name": "fix_symbol",
        "description": (
            "Rewrite one named function, method or class in place. The symbol "
            "is extracted with the language's own parser, sent to a worker "
            "model, validated, and spliced back atomically. Addressing by "
            "name is immune to line drift, so it is safe to issue many "
            "against the same file. " + WHEN_NOT_TO_USE
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string",
                              "description": "Path to the source file."},
                "symbol_name": {
                    "type": "string",
                    "description": "Function or method name. Qualify as "
                                   "'Class::method' when the bare name is "
                                   "ambiguous — ambiguity is rejected, never "
                                   "guessed.",
                },
                "instruction": {
                    "type": "string",
                    "description": "What to change, stated compactly. The "
                                   "worker sees only this symbol, so anything "
                                   "it needs to know that is not in the code "
                                   "must be said here or passed in context.",
                },
                "context": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Optional. Signatures or snippets the "
                                   "worker needs. Bare sibling signatures are "
                                   "usually useless; send what actually "
                                   "matters, such as the shape of a parameter.",
                },
                "allow_secrets": {
                    "type": "boolean",
                    "description": "Override Heimdall, the gate that refuses "
                                   "to send anything looking like a "
                                   "credential to the worker. Only after "
                                   "seeing what it flagged and judging it a "
                                   "false positive. The override is recorded.",
                },
                "verify": {
                    "type": "string",
                    "description": "Optional shell command run after the "
                                   "write lands, cwd the repo root — e.g. "
                                   "'pytest tests/test_foo.py -q' or "
                                   "'php -l path/to/file.php'. Non-zero exit "
                                   "reverts the write and returns the "
                                   "command's output instead of reporting "
                                   "success. The one thing a subagent gets "
                                   "for free by running the suite itself.",
                },
            },
            "required": ["file_path", "symbol_name", "instruction"],
        },
    },
    {
        "name": "fix_range",
        "description": (
            "Rewrite an explicit line range. The escape hatch for code that "
            "does not live inside a symbol — module-level configuration, a "
            "branch of a switch, markup embedded in the source. Prefer "
            "fix_symbol where one applies: line numbers move when earlier "
            "patches land, and a stale range is rejected rather than applied."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "start_line": {"type": "integer",
                               "description": "1-based, inclusive."},
                "end_line": {"type": "integer",
                             "description": "1-based, inclusive."},
                "instruction": {"type": "string"},
                "context": {"type": "array", "items": {"type": "string"}},
                "allow_secrets": {"type": "boolean"},
                "verify": {
                    "type": "string",
                    "description": "Optional shell command run after the "
                                   "write lands, cwd the repo root. "
                                   "Non-zero exit reverts the write and "
                                   "returns the command's output instead "
                                   "of reporting success.",
                },
            },
            "required": ["file_path", "start_line", "end_line", "instruction"],
        },
    },
    {
        "name": "describe_symbol",
        "description": (
            "Read-only: ask what one function, method or class does, without "
            "loading its body into your own context. The worker reads the "
            "symbol and answers in a few sentences; nothing is written, so "
            "none of the write gates apply — only Heimdall, since the code "
            "still leaves the machine to be read. Cheapest way to understand "
            "a symbol before deciding whether (or how) to change it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "symbol_name": {
                    "type": "string",
                    "description": "Function or method name. Qualify as "
                                   "'Class::method' when the bare name is "
                                   "ambiguous.",
                },
                "question": {
                    "type": "string",
                    "description": "What to ask about it. Omit for a "
                                   "general description — purpose, inputs, "
                                   "outputs, side effects.",
                },
                "allow_secrets": {"type": "boolean"},
            },
            "required": ["file_path", "symbol_name"],
        },
    },
    {
        "name": "summarise_file",
        "description": (
            "Read-only: ask what a whole file does, without loading it into "
            "your own context. Useful before deciding a file is even worth "
            "reading further, or as a first pass over an unfamiliar part of "
            "a codebase. Same shape as describe_symbol at file scope."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "question": {
                    "type": "string",
                    "description": "What to ask about it. Omit for a "
                                   "general summary — purpose, main symbols, "
                                   "how it fits the codebase.",
                },
                "allow_secrets": {"type": "boolean"},
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "summarise_files",
        "description": (
            "Read-only: summarise_file, fanned out across MANY files in "
            "parallel. Costs zero adapter calls per file in every language "
            "— summarise_file reads bytes and sends them, nothing is "
            "parsed — so this is the cheap way to get a first pass over an "
            "unfamiliar part of a codebase without a per-file round trip. "
            "For a single file, use summarise_file instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_paths": {"type": "array", "items": {"type": "string"}},
                "question": {
                    "type": "string",
                    "description": "Applied to every file. Omit for a "
                                   "general summary of each.",
                },
                "max_parallel": {"type": "integer",
                                 "description": "Concurrent worker calls, "
                                                "default 6."},
                "allow_secrets": {"type": "boolean"},
            },
            "required": ["file_paths"],
        },
    },
    {
        "name": "classify_symbols",
        "description": (
            "Read-only: filter or classify every symbol in a file by one "
            "yes/no question — 'which of these methods touch the database?' "
            "Symbols are enumerated for free (the language's own parser, no "
            "API cost); the worker judges each one in parallel and only a "
            "list of matching names comes back. Restrict to specific names "
            "with symbol_names, or omit it to classify every function and "
            "method in the file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "question": {
                    "type": "string",
                    "description": "A yes/no question, answered separately "
                                   "for each symbol — e.g. 'does this touch "
                                   "the database?'",
                },
                "symbol_names": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Restrict to these symbols. Omit to "
                                   "classify every function/method in the "
                                   "file — classes and interfaces are "
                                   "skipped by default since the question "
                                   "usually means their members.",
                },
                "max_parallel": {"type": "integer",
                                 "description": "Concurrent worker calls, "
                                                "default 6."},
                "allow_secrets": {"type": "boolean"},
            },
            "required": ["file_path", "question"],
        },
    },
    {
        "name": "insert_symbol",
        "description": (
            "Add a new function, method or class next to an existing one. "
            "Classes are addressable, so a class is a valid anchor and a "
            "valid thing to insert. "
            "Anchoring to a symbol rather than a line number is what makes "
            "this usable in a batch: the anchor does not move when everything "
            "above it changes. The anchor is also shown to the worker as a "
            "style reference, so the new code matches its neighbours."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "anchor": {"type": "string",
                           "description": "Existing symbol to position "
                                          "against. 'Class::method' when "
                                          "ambiguous."},
                "position": {"type": "string",
                             "enum": ["before", "after", "end_of_class",
                                      "end_of_file"],
                             "description": "Anchored to a class, "
                                            "'end_of_class' appends a member "
                                            "to that class — the direct way "
                                            "to add a method to it. Anchored "
                                            "to a member, it appends to the "
                                            "class the member belongs to."},
                "instruction": {"type": "string",
                                "description": "What the new symbol should "
                                               "be. Say 'output only the "
                                               "symbol' to avoid getting a "
                                               "whole class back."},
                "context": {"type": "array", "items": {"type": "string"}},
                "allow_secrets": {"type": "boolean"},
                "verify": {
                    "type": "string",
                    "description": "Optional shell command run after the "
                                   "insertion lands, cwd the repo root. "
                                   "Non-zero exit reverts it and returns "
                                   "the command's output instead of "
                                   "reporting success.",
                },
            },
            "required": ["file_path", "anchor", "position", "instruction"],
        },
    },
    {
        "name": "insert_case",
        "description": (
            "Add a branch to a `switch`. A case label is not a symbol, so no "
            "parser addresses it — but in a router-style file it is the "
            "extension point every new endpoint goes through. Anchored to a "
            "neighbouring case label, which stays stable across a batch the "
            "way line numbers do not. A label that already exists is "
            "rejected: PHP takes the first match and silently ignores the "
            "rest, so a duplicate is dead code that looks alive."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "after_case": {"type": "string",
                               "description": "Label of the case to insert "
                                              "after, without quotes."},
                "instruction": {"type": "string",
                                "description": "What the new branch does. Say "
                                               "'output only the case block'."},
                "context": {"type": "array", "items": {"type": "string"}},
                "allow_secrets": {"type": "boolean"},
                "verify": {
                    "type": "string",
                    "description": "Optional shell command run after the "
                                   "insertion lands, cwd the repo root. "
                                   "Non-zero exit reverts it and returns "
                                   "the command's output instead of "
                                   "reporting success.",
                },
            },
            "required": ["file_path", "after_case", "instruction"],
        },
    },
    {
        "name": "create_file",
        "description": (
            "Write a new source file. Never overwrites. "
            "Pass `model_from` to generate BY ANALOGY: the worker is handed "
            "an existing sibling as a structural exemplar and traces its "
            "shape, naming and error handling rather than inventing its own. "
            "Where a codebase already has many files of one kind, this is by "
            "far the most reliable way to add another — the worker does not "
            "need to know your conventions, it needs to copy them."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "instruction": {"type": "string"},
                "model_from": {"type": "string",
                               "description": "Path to an existing file to "
                                              "use as the structural "
                                              "exemplar. Strongly recommended."},
                "allow_secrets": {"type": "boolean"},
                "verify": {
                    "type": "string",
                    "description": "Optional shell command run after the "
                                   "file is written, cwd the repo root — "
                                   "e.g. 'pytest tests/test_foo.py -q'. "
                                   "Non-zero exit deletes the file and "
                                   "returns the command's output instead of "
                                   "reporting success — catches a "
                                   "syntactically fine file that is still "
                                   "wrong, which no gate before this can see.",
                },
            },
            "required": ["file_path", "instruction"],
        },
    },
    {
        "name": "patch_group",
        "description": (
            "Apply several operations as one transaction: all of them land, "
            "or none do. Use whenever a change spans more than one file — a "
            "new class plus the require_once that references it plus the "
            "method that returns it. Applying that halfway leaves the project "
            "worse than not starting. On failure everything already applied "
            "is rolled back in reverse order."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "operations": {
                    "type": "array",
                    "description": "Each entry is an object with 'op' set to "
                                   "fix_symbol | fix_range | insert_symbol | "
                                   "create_file, plus that tool's arguments. "
                                   "Order matters: they are applied in "
                                   "sequence.",
                    "items": {"type": "object"},
                },
            },
            "required": ["operations"],
        },
    },
    {
        "name": "export_docs",
        "description": (
            "Turn the patch log into readable documentation — a changelog, "
            "release notes, a summary of a batch. Every patch already "
            "recorded why it was made, at no cost to your context; this reads "
            "that back. Runs ONLY when asked: nothing generates it "
            "automatically."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "output_path": {"type": "string",
                                "description": "Write here. Omit to get the "
                                               "markdown back instead."},
                "since": {"type": "string",
                          "description": "ISO date, e.g. 2026-08-01."},
                "title": {"type": "string"},
                "group": {"type": "string", "enum": ["file", "session"],
                          "description": "By file reads as a changelog; by "
                                         "session reads as a work log."},
                "session_only": {"type": "boolean",
                                 "description": "Limit to this session's "
                                                "changes."},
            },
        },
    },
    {
        "name": "publish_session",
        "description": (
            "Put this session's changes on a branch as one reviewable commit, "
            "with a body listing every change and the reason recorded for it. "
            "Worth doing after any sizeable batch: a batch loose in the "
            "working tree is close to unreviewable, and where there is no "
            "test suite, review is the only safety net there is. "
            "Opening a pull request is opt-in and pushes to the remote — ask "
            "before setting it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "branch": {"type": "string"},
                "subject": {"type": "string",
                            "description": "The commit subject line. Yours to "
                                           "write — a machine summarising a "
                                           "batch produces 'Update 12 "
                                           "methods'."},
                "pull_request": {"type": "boolean",
                                 "description": "Push and open a PR. Off by "
                                                "default: this leaves the "
                                                "machine."},
                "base": {"type": "string"},
                "draft": {"type": "boolean", "description": "Default true."},
            },
            "required": ["branch", "subject"],
        },
    },
    {
        "name": "revert_patch",
        "description": "Undo one patch by id, restoring the file from the "
                       "blob saved in git's object store before it was applied. "
                       "Refused if the file has changed since the patch "
                       "(later patches or hand edits would be lost) unless "
                       "force is true. Accepts the 8-character id shown "
                       "after a write.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "patch_id": {"type": "string"},
                "force": {"type": "boolean",
                          "description": "Revert even though the file "
                                         "changed after the patch. "
                                         "Default false."},
            },
            "required": ["patch_id"],
        },
    },
    {
        "name": "revert_session",
        "description": (
            "Undo every patch applied in this session, newest first. Use when "
            "a batch has gone wrong partway: you rarely want to undo one "
            "patch out of twenty, you want to undo the batch."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "status",
        "description": (
            "Read-only: how many calls this server has made, tokens spent, "
            "estimated orchestrator-context tokens saved, gate rejections by "
            "type, budget remaining, and how long this connection has been "
            "up. Reads the operational log — nothing is sent to the worker, "
            "nothing new is recorded. Call this any time to see what the "
            "session (or the whole log) has actually cost and saved so far."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_only": {
                    "type": "boolean",
                    "description": "Report only this connection's own "
                                   "session, skipping the whole-log summary. "
                                   "Default false — shows both.",
                },
            },
        },
    },
    {
        "name": "central_status",
        "description": (
            "Read-only: the central collector's usage summary across every "
            "project and machine that ships to it (calls, pass and revert "
            "counts, tokens, which API served them, last seen). Usage numbers "
            "only, never code. Says so plainly when central is not configured "
            "or the collector cannot be reached."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class Server:
    """
    JSON-RPC 2.0 over stdio.

    Hand-rolled rather than SDK-based for now so the package keeps zero
    third-party dependencies; the protocol surface an MCP server needs is
    small. Swapping in the official MIT-licensed SDK is a contained change
    if keeping up with spec revisions by hand becomes the larger cost.
    """

    # Versions this server can speak, newest first. The list exists because
    # the correct answer to `initialize` is the client's version when we
    # support it, not ours unconditionally — a client that asked for one
    # thing and is told another has to decide whether to proceed, and the
    # stricter ones do not.
    PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
    PROTOCOL = PROTOCOLS[0]

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def handle(self, req: dict) -> dict | None:
        method = req.get("method")
        rid = req.get("id")

        # A request with no `id` is a notification, and JSON-RPC 2.0 forbids
        # replying to one. Answering `notifications/initialized` alone was
        # not enough: every other notification a client sends —
        # `notifications/cancelled`, `notifications/progress` — fell through
        # to the unknown-method branch and got an error object back with
        # `"id": null`. That is worse than noise. A client reading one
        # response per request takes the stray error as the answer to its
        # next call, and from there every tool result is attributed to the
        # wrong request for the rest of the session.
        if "id" not in req or rid is None:
            return None

        if method == "initialize":
            asked = (req.get("params") or {}).get("protocolVersion")
            agreed = asked if asked in self.PROTOCOLS else self.PROTOCOL
            return self._ok(rid, {
                "protocolVersion": agreed,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mcp-bifrost", "version": __version__},
            })

        if method == "tools/list":
            return self._ok(rid, {"tools": TOOLS})

        if method == "tools/call":
            params = req.get("params") or {}
            return self._ok(rid, self._call(params.get("name"),
                                            params.get("arguments") or {}))

        if method == "ping":
            return self._ok(rid, {})

        return self._err(rid, -32601, f"unknown method: {method}")

    def _call(self, name: str, args: dict) -> dict:
        try:
            if name == "fix_symbols":
                out = self.engine.fix_symbols(
                    args["targets"], args.get("instruction"),
                    int(args.get("max_parallel", 6)), args.get("verify"))
            elif name == "fix_symbol":
                out = self.engine.fix_symbol(
                    args["file_path"], args["symbol_name"],
                    args["instruction"], args.get("context"),
                    bool(args.get("allow_secrets", False)),
                    args.get("verify"))
            elif name == "fix_range":
                out = self.engine.fix_range(
                    args["file_path"], int(args["start_line"]),
                    int(args["end_line"]), args["instruction"],
                    args.get("context"),
                    bool(args.get("allow_secrets", False)),
                    args.get("verify"))
            elif name == "describe_symbol":
                out = self.engine.describe_symbol(
                    args["file_path"], args["symbol_name"],
                    args.get("question"),
                    bool(args.get("allow_secrets", False)))
            elif name == "summarise_file":
                out = self.engine.summarise_file(
                    args["file_path"], args.get("question"),
                    bool(args.get("allow_secrets", False)))
            elif name == "summarise_files":
                out = self.engine.summarise_files(
                    args["file_paths"], args.get("question"),
                    int(args.get("max_parallel", 6)),
                    bool(args.get("allow_secrets", False)))
            elif name == "classify_symbols":
                out = self.engine.classify_symbols(
                    args["file_path"], args["question"],
                    args.get("symbol_names"),
                    int(args.get("max_parallel", 6)),
                    bool(args.get("allow_secrets", False)))
            elif name == "insert_symbol":
                out = self.engine.insert_symbol(
                    args["file_path"], args["anchor"], args["position"],
                    args["instruction"], args.get("context"),
                    bool(args.get("allow_secrets", False)),
                    args.get("verify"))
            elif name == "insert_case":
                out = self.engine.insert_case(
                    args["file_path"], args["after_case"], args["instruction"],
                    args.get("context"),
                    bool(args.get("allow_secrets", False)),
                    args.get("verify"))
            elif name == "create_file":
                out = self.engine.create_file(
                    args["file_path"], args["instruction"],
                    args.get("model_from"),
                    bool(args.get("allow_secrets", False)),
                    args.get("verify"))
            elif name == "patch_group":
                out = self.engine.patch_group(args["operations"])
            elif name == "export_docs":
                out = self.engine.export_docs(
                    args.get("output_path"), args.get("since"),
                    args.get("title", "Changes"), args.get("group", "file"),
                    bool(args.get("session_only", False)))
            elif name == "publish_session":
                out = self.engine.publish_session(
                    args["branch"], args["subject"],
                    bool(args.get("pull_request", False)), args.get("base"),
                    bool(args.get("draft", True)))
            elif name == "revert_patch":
                out = self.engine.revert_patch(
                    args["patch_id"], force=bool(args.get("force", False)))
            elif name == "revert_session":
                out = self.engine.revert_session()
            elif name == "status":
                out = self.engine.status(bool(args.get("session_only", False)))
            elif name == "central_status":
                text, ok = centralview.central_status()
                return self._content(text, not ok)
            else:
                return self._content(f"ERROR unknown tool: {name}", True)
        except KeyError as e:
            return self._content(f"ERROR missing argument: {e}", True)
        except Exception as e:  # noqa: BLE001 - never take the server down
            return self._content(f"ERROR {type(e).__name__}: {e}", True)

        # the worker is a WorkerPool only when one was configured and a plain
        # worker or a test double otherwise, so the notice is fetched
        # defensively: describing what served a call is diagnostic, never
        # load-bearing. The engine itself is fetched the same way because the
        # test doubles that drive this method carry no worker at all.
        notice = getattr(getattr(self.engine, "worker", None), "notice", None)
        pool_notice = notice() or "" if callable(notice) else ""
        banner = "" if name in _NO_WORKER_TOOLS else (warning_banner() or "")
        text = banner + pool_notice + out.render()
        if out.ok and out.patch_id:
            text += f" [{out.patch_id[:8]}]"
        return self._content(text, not out.ok)

    @staticmethod
    def _content(text: str, is_error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": text}],
                "isError": is_error}

    @staticmethod
    def _ok(rid, result) -> dict:
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    @staticmethod
    def _err(rid, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": code, "message": message}}

    def serve(self, stdin=sys.stdin, stdout=sys.stdout) -> None:
        for raw in stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                req = json.loads(raw)
            except json.JSONDecodeError as e:
                self._write(stdout, self._err(None, -32700, f"parse error: {e}"))
                continue
            resp = self.handle(req)
            if resp is not None:
                self._write(stdout, resp)

    @staticmethod
    def _write(stdout, payload: dict) -> None:
        stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        stdout.flush()


def _flag(name: str, default: bool = False) -> bool:
    """Read an on/off switch from the environment.

    The server is started by an MCP client from a .mcp.json entry, so there is
    no argv to put a flag on -- `env` is the one field every client's server
    config already has. Unrecognised values warn rather than guess: both
    switches this backs fail silently OFF, so a typo like
    BIFROST_SEMANTIC_REVIEW=ture would leave someone believing a gate is armed
    that is not, which is the worst failure this function can have. The warning
    goes to stderr, not stdout, because stdout is the JSON-RPC channel and a
    stray line there desynchronises the stream.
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


def _limit(name: str, default: int) -> int:
    """Read a spending ceiling from the environment.

    **Zero means no limit** (see `budget.Budget.check`), which is the whole
    reason this exists: the ceiling is per-Engine and deliberately not
    persisted, so a long-lived server that trips it can only be freed by a
    restart. Being able to write `BIFROST_MAX_TOKENS=0` in the same `env`
    block of `.mcp.json` that already carries `BIFROST_DB` turns that from a
    code change into a configuration change.

    A negative value is clamped to 0 rather than rejected: "less than none"
    has no sensible reading, and refusing to start over it would be a worse
    outcome than doing the obvious thing.

    Unparseable values warn and fall back to the default rather than
    guessing, for the same reason `_flag` does — but note the failure
    direction is the opposite one. A typo'd gate switch silently disarms a
    check; a typo'd limit silently restores a ceiling someone meant to
    remove, which costs an interruption rather than a corrupted file. The
    warning goes to stderr because stdout is the JSON-RPC channel.
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        print(f"mcp-bifrost: ignoring unrecognised value for {name}: "
              f"{raw!r} (expected an integer; 0 means no limit)",
              file=sys.stderr)
        return default
    return max(0, value)


def _project_root() -> Path:
    """
    The tree this server may read and write: `BIFROST_ROOT` if set, else the
    git repository containing the working directory (the one rollback already
    requires), else the working directory itself. Every tool path is confined
    to it; see Engine._scoped.
    """
    return _config.project_root()


_HELP = """\
mcp-bifrost - an MCP server that hands mechanical code edits to a cheap model
and only writes the result after it passes its checks.

Set up, once per project:
  claude mcp add bifrost -- mcp-bifrost        register it with Claude Code
  echo "DEEPSEEK_API_KEY=sk-..." > .bifrost.env && chmod 600 .bifrost.env
                                               (or BIFROST_WORKER_BASE_URL for a local model)
  mcp-bifrost init-hook [--global]             remind Claude to use the tools

See what it did:  mcp-bifrost-status
Workers:          mcp-bifrost-worker -h
Training data:    vor -h   (optional, off by default)
"""


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] in ("-h", "--help", "help"):
        print(_HELP, end="")
        return 0
    if argv and argv[0] == "hook-guard":
        from .hooks import hook_guard
        return hook_guard()
    if argv and argv[0] == "init-hook":
        from .hooks import init_hook_main
        return init_hook_main(argv[1:])

    try:
        from .entities import resolve, WorkerPool, ROLES
        config = resolve()
        worker = WorkerPool(config)
    except (RuntimeError, ValueError) as e:
        print(f"mcp-bifrost: {e}", file=sys.stderr)
        return 2
    # stderr because stdout is the JSON-RPC channel (same reason as _flag above);
    # printed unconditionally because which model is about to write code is the
    # one fact a silent default should never hide.
    source = config.source if config.source is not None else "environment"
    # Python 3.11: avoid nested same-type quotes in f-strings (PEP 701 is 3.12+).
    orders = ", ".join(
        f"{role}={role_text}"
        for role in ROLES
        for role_text in [
            " → ".join(e.name for e in config.order_for(role)) or "none"
        ]
    )
    print(f"mcp-bifrost: configured from {source}; {orders}", file=sys.stderr)
    # Heimdall's optional second pass. `required` without the binary is a
    # refusal to start, not a warning: someone asked for a gate that would
    # silently not exist.
    try:
        gitleaks, gitleaks_off = heimdall.Gitleaks.resolve(
            os.environ.get("BIFROST_GITLEAKS"), _project_root())
    except (RuntimeError, ValueError) as e:
        print(f"mcp-bifrost: {e}", file=sys.stderr)
        return 2
    print("mcp-bifrost: secret scanning: "
          + heimdall.describe_passes(gitleaks, gitleaks_off), file=sys.stderr)
    engine = Engine(
        worker, DB_PATH,
        budget=Budget(max_calls=_limit("BIFROST_MAX_CALLS", 200),
                      max_tokens=_limit("BIFROST_MAX_TOKENS", 400_000)),
        semantic_review=_flag("BIFROST_SEMANTIC_REVIEW"),
        substance_gate=_flag("BIFROST_SUBSTANCE_GATE"),
        callee_gate=_flag("BIFROST_CALLEE_GATE"),
        root=_project_root(),
        gitleaks=gitleaks,
        gitleaks_off=gitleaks_off,
    )
    # The pool must exist to be handed to the Engine, and the log only exists
    # once the Engine has been built, so this is a deliberate second step rather
    # than a constructor argument. Leaving it unset is harmless — probing still
    # works, it simply goes unrecorded.
    worker.recorder = engine.log
    root = _project_root()
    _vor.set_project_root(root)
    cfg = _config.load()
    if cfg.error:
        print(f"mcp-bifrost: Vör is off: {cfg.error}", file=sys.stderr)
    # Shipping to the central store happens on a thread of its own, off the
    # write path: a collector that is down or slow costs the tools nothing.
    background = _sync.start_background(root, Path(engine.log.db_path).resolve())
    try:
        Server(engine).serve()
    finally:
        if background is not None:
            background.stop()
        engine.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
