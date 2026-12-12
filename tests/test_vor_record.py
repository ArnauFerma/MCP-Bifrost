"""
Phase 3 of brainstorm/central-vor-plan.md: the Vör record in the shape of
the training-log spec (schema_version 1).

The spec's own checks are here: a planted key never reaches the store,
`response.content` is byte-equal to what the API returned, a revert sets
`outcome.reverted` on the same id, and a loader builds SFT and preference
pairs from the export. Every test was written before the code and run to see
it fail for the reason it names.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import mcp_bifrost.vor as vor  # noqa: E402
from mcp_bifrost import vorcli  # noqa: E402
from mcp_bifrost.engine import Engine  # noqa: E402
from mcp_bifrost.worker import DeepSeekWorker, WorkerResult  # noqa: E402
from tests.support import StubWorkerServer, requires_git  # noqa: E402

KEY = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jL5"

SOURCE = ("def compute(values):\n"
          "    total = 0\n"
          "    for value in values:\n"
          "        total += value\n"
          "    return total\n"
          "\n"
          "\n"
          "def other(values):\n"
          "    return len(values)\n")
SUM_BLOCK = "def compute(values):\n    return sum(values)"
OTHER_BLOCK = "def other(values):\n    return len(list(values))"

SPEC_TOP = {"schema_version", "id", "session_id", "parent_id", "timestamp_utc",
            "tool", "tool_args", "provider", "model", "request_params",
            "context", "messages", "response", "applied", "outcome"}
SPEC_RESPONSE = {"content", "finish_reason", "usage", "latency_ms",
                 "http_status", "error"}
SPEC_OUTCOME = {"build_exit", "tests_exit", "tests_summary", "reverted",
                "reverted_by", "final_patch", "human_label", "notes"}


def result(out, why="stub", ok=True, error=None, **extra):
    return WorkerResult(ok=ok, out=out, why=why, diff_stat="+0/-0",
                        error=error, ms=3, tokens_in=5, tokens_out=7,
                        cache_hit=0, request_bytes=0, response_bytes=0,
                        model="stub-model", **extra)


class ScriptWorker:
    """Answers from a list, repeating the last answer."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.payloads: list[dict] = []

    def run(self, payload):
        self.payloads.append(payload)
        i = min(len(self.payloads) - 1, len(self.answers) - 1)
        a = self.answers[i]
        return a if isinstance(a, WorkerResult) else result(a)


class RecordBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.repo = self.tmp / "project"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "T")
        self.path = self.repo / "subject.py"
        self.path.write_text(SOURCE, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "initial")
        self.db = self.tmp / "log.db"

        self._orig = (vor.CONSENT_PATH, vor.DB_PATH)
        vor.CONSENT_PATH = self.tmp / "vor-consent.json"
        vor.DB_PATH = self.tmp / "vor.db"
        vor.write_consent(vor.CONSENT_PATH, project="t", store="local",
                          central_url=None, explanation="t")
        self.addCleanup(self._restore)

    def _restore(self):
        vor.CONSENT_PATH, vor.DB_PATH = self._orig

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def engine(self, worker, **kw):
        kw.setdefault("entropy_scan", False)
        kw.setdefault("root", self.repo)
        e = Engine(worker=worker, db_path=self.db, **kw)
        self.addCleanup(e.close)
        return e

    def vor_conn(self):
        conn = sqlite3.connect(vor.DB_PATH)
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        return conn

    def rows(self, table="interactions"):
        return [dict(r) for r in self.vor_conn().execute(f"SELECT * FROM {table}")]

    def records(self):
        conn = self.vor_conn()
        return list(vorcli.build_records(conn))

    def dump(self) -> str:
        conn = sqlite3.connect(vor.DB_PATH)
        try:
            return "\n".join(conn.iterdump())
        finally:
            conn.close()


# ============================================================ the shape

@requires_git
class RecordShapeTest(RecordBase):
    def test_a_call_is_recorded_with_identity_tool_context_and_patch(self):
        eng = self.engine(ScriptWorker(SUM_BLOCK))
        out = eng.fix_symbol(str(self.path), "compute", "use sum()",
                             ["ctx line"])
        self.assertTrue(out.ok, out.message)
        (row,) = self.rows()

        self.assertRegex(row["uid"], r"^[0-9a-f]{32}$")
        self.assertEqual(1, row["schema_version"])
        self.assertEqual(eng.log.session, row["session_id"])
        self.assertEqual(eng.log.project, row["project"])
        self.assertEqual("fix_symbol", row["tool"])
        args = json.loads(row["tool_args"])
        self.assertEqual("compute", args["symbol"])
        self.assertEqual("use sum()", args["instruction"])
        self.assertEqual(["ctx line"], args["context"])
        self.assertEqual("stub-model", row["model"])

        ctx = json.loads(row["context"])
        self.assertEqual(self.git("rev-parse", "HEAD"), ctx["commit"])
        self.assertIs(False, ctx["dirty"])
        (f,) = ctx["files"]
        self.assertEqual("subject.py", f["path"])
        sent = json.loads(row["payload"])["src"]
        self.assertEqual(hashlib.sha256(sent.encode()).hexdigest(), f["sha256"])

        patch = row["applied_patch"]
        self.assertIn("-    total = 0", patch)
        self.assertIn("+    return sum(values)", patch)
        self.assertNotIn(str(self.repo), patch)
        (after,) = json.loads(row["files_after"])
        self.assertEqual("subject.py", after["path"])
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),
                         after["sha256"])
        self.assertEqual("ok", row["gate_outcome"])

    def test_the_export_has_exactly_the_specs_fields(self):
        eng = self.engine(ScriptWorker(SUM_BLOCK))
        self.assertTrue(eng.fix_symbol(str(self.path), "compute", "x").ok)
        (rec,) = self.records()

        self.assertEqual(SPEC_TOP, set(rec))
        self.assertEqual(1, rec["schema_version"])
        self.assertEqual(SPEC_RESPONSE, set(rec["response"]))
        self.assertEqual(SPEC_OUTCOME, set(rec["outcome"]))
        self.assertEqual({"patch", "files_after"}, set(rec["applied"]))
        self.assertEqual({"repo", "commit", "dirty", "files"}, set(rec["context"]))
        self.assertEqual(["system", "user"], [m["role"] for m in rec["messages"]])
        self.assertRegex(rec["timestamp_utc"], r"^\d{4}-\d\d-\d\dT[\d:]+Z$")
        self.assertEqual(rec["id"], self.rows()[0]["uid"])
        self.assertIsNone(rec["parent_id"])
        self.assertIs(False, rec["outcome"]["reverted"])
        # the user message is the payload exactly as sent
        self.assertEqual(json.loads(rec["messages"][1]["content"])["sym"], "compute")

    def test_request_params_and_the_stub_workers_raw_answer(self):
        """`response.content` is the string the API returned, byte for byte --
        not the extracted code block, and not re-serialised."""
        raw = ('{"out":   "def compute(values):\\n    return sum(values)",'
               ' "why":"odd   spacing\\u00e0"}\n')
        with StubWorkerServer([{"__content__": raw}]) as stub:
            w = DeepSeekWorker(api_key="k", base_url=stub.base_url)
            eng = self.engine(w)
            out = eng.fix_symbol(str(self.path), "compute", "use sum()")
        self.assertTrue(out.ok, out.message)
        (rec,) = self.records()
        self.assertEqual(raw, rec["response"]["content"])
        self.assertEqual(200, rec["response"]["http_status"])
        self.assertEqual({"type": "json_object"},
                         rec["request_params"]["response_format"])
        self.assertEqual(0.0, rec["request_params"]["temperature"])
        self.assertEqual(4096, rec["request_params"]["max_tokens"])
        self.assertEqual(100, rec["response"]["usage"]["prompt_tokens"])
        self.assertIsInstance(rec["response"]["latency_ms"], int)


# ===================================================== nothing secret

@requires_git
class PlantedKeyTest(RecordBase):
    def test_a_planted_key_in_code_instruction_and_tool_args_never_lands(self):
        self.path.write_text(
            f'def connect():\n    token = "{KEY}"\n    return token\n\n\n'
            f'def plain():\n    return 1\n', encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "key")
        eng = self.engine(ScriptWorker(
            'def connect():\n    token = "__BIFROST_SECRET_0__"\n'
            '    return token'))
        out = eng.fix_symbol(str(self.path), "connect",
                             f"keep using {KEY} for now", [f"also {KEY}"],
                             verify=f"echo {KEY} > /dev/null")
        self.assertTrue(out.ok, out.message)
        # the recording happened, and not one byte of the key is anywhere
        self.assertEqual(1, len(self.rows()))
        self.assertNotIn(KEY, self.dump())
        self.assertIn("__BIFROST_SECRET_", self.rows()[0]["tool_args"])
        self.assertNotIn(KEY, json.dumps(self.records()))

    def test_a_key_in_the_written_patch_is_masked_too(self):
        """The patch is the file AFTER the secret was put back."""
        self.path.write_text(
            f'def connect():\n    token = "{KEY}"\n    return token\n',
            encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "key")
        eng = self.engine(ScriptWorker(
            'def connect():\n    token = "__BIFROST_SECRET_0__"\n'
            '    return token.strip()'))
        out = eng.fix_symbol(str(self.path), "connect", "strip it")
        self.assertTrue(out.ok, out.message)
        self.assertIn(KEY, self.path.read_text())          # really written
        (row,) = self.rows()
        self.assertIn("strip()", row["applied_patch"])
        self.assertNotIn(KEY, self.dump())


# ============================================================ outcomes

@requires_git
class OutcomeEventsTest(RecordBase):
    def test_a_revert_sets_reverted_on_the_same_id(self):
        eng = self.engine(ScriptWorker(SUM_BLOCK))
        out = eng.fix_symbol(str(self.path), "compute", "use sum()")
        (before,) = self.records()
        self.assertIs(False, before["outcome"]["reverted"])

        self.assertTrue(eng.revert_patch(out.patch_id).ok)
        (after,) = self.records()
        self.assertEqual(before["id"], after["id"])
        self.assertIs(True, after["outcome"]["reverted"])
        self.assertEqual("revert_patch", after["outcome"]["reverted_by"])
        # append-only: the row was not rewritten, an event was added
        kinds = [e["kind"] for e in self.rows("outcomes")]
        self.assertEqual(["gate", "applied", "reverted"], kinds)

    def test_revert_session_and_a_group_abort_record_the_revert_too(self):
        eng = self.engine(ScriptWorker(SUM_BLOCK))
        self.assertTrue(eng.fix_symbol(str(self.path), "compute", "x").ok)
        self.assertTrue(eng.revert_session().ok)
        (rec,) = self.records()
        self.assertEqual("revert_session", rec["outcome"]["reverted_by"])

    def test_a_patch_group_abort_labels_the_rolled_back_row(self):
        eng = self.engine(ScriptWorker(SUM_BLOCK))
        out = eng.patch_group([
            {"op": "fix_symbol", "file_path": str(self.path),
             "symbol_name": "compute", "instruction": "x"},
            {"op": "no_such_op"},
        ])
        self.assertFalse(out.ok)
        (rec,) = self.records()
        self.assertIs(True, rec["outcome"]["reverted"])
        self.assertEqual("abort", rec["outcome"]["reverted_by"])

    def test_update_outcome_keeps_the_columns_current_and_appends_events(self):
        uid_row = vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="s", payload={"src": "x"}, response="r",
            model="m", tokens_in=1, tokens_out=1, ms=1)
        vor.update_outcome(uid_row, gate_outcome="rebutjat", porta="verify")
        vor.update_outcome(uid_row, gate_outcome="ok", porta=None)
        (row,) = self.rows()
        self.assertEqual("ok", row["gate_outcome"])
        events = self.rows("outcomes")
        self.assertEqual(["gate", "gate"], [e["kind"] for e in events])
        self.assertEqual(row["uid"], events[0]["uid"])
        self.assertEqual("verify", json.loads(events[0]["data"])["porta"])

    def test_update_applied_also_appends_an_applied_event(self):
        rid = vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="s", payload={"src": "x"}, response="r",
            model="m", tokens_in=1, tokens_out=1, ms=1)
        vor.update_applied(rid, applied_patch="DIFF",
                           files_after=[{"path": "a.py", "sha256": "h"}])
        (row,) = self.rows()
        self.assertEqual("DIFF", row["applied_patch"])
        (ev,) = self.rows("outcomes")
        self.assertEqual(("applied", row["uid"]), (ev["kind"], ev["uid"]))
        self.assertEqual({"patch": "DIFF", "files_after": [{"path": "a.py", "sha256": "h"}]},
                         json.loads(ev["data"]))

    def test_an_export_from_events_alone_is_complete_and_the_newest_applied_wins(self):
        # What a collector holds: the interaction as first inserted (no applied
        # patch) plus the append-only events.
        rid = vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="s", payload={"src": "x"}, response="r",
            model="m", tokens_in=1, tokens_out=1, ms=1)
        uid = vor.uid_of(rid)
        vor.append_event(uid, "applied", {"patch": "OLD", "files_after": []})
        vor.append_event(uid, "applied", {"patch": "NEW", "files_after": [{"path": "b.py"}]})
        (rec,) = self.records()
        self.assertEqual({"patch": "NEW", "files_after": [{"path": "b.py"}]}, rec["applied"])

    def test_a_verify_failed_batch_is_not_an_sft_example(self):
        eng = self.engine(_BySym({"compute": SUM_BLOCK, "other": OTHER_BLOCK}))
        out = eng.fix_symbols(
            [{"file_path": str(self.path), "symbol_name": "compute"},
             {"file_path": str(self.path), "symbol_name": "other"}],
            instruction="tidy", verify="exit 1")
        self.assertFalse(out.ok)
        self.assertEqual(SOURCE, self.path.read_text())     # rolled back
        recs = self.records()
        self.assertEqual(2, len(recs))
        for r in recs:
            self.assertIs(True, r["outcome"]["reverted"])
            self.assertEqual(1, r["outcome"]["tests_exit"])
        sft, dpo = vorcli.build_pairs(recs)
        self.assertEqual([], sft)

    def test_the_same_batch_passing_verify_is_exported_as_sft(self):
        eng = self.engine(_BySym({"compute": SUM_BLOCK, "other": OTHER_BLOCK}))
        out = eng.fix_symbols(
            [{"file_path": str(self.path), "symbol_name": "compute"},
             {"file_path": str(self.path), "symbol_name": "other"}],
            instruction="tidy", verify="exit 0")
        self.assertTrue(out.ok, out.message)
        recs = self.records()
        self.assertEqual({0}, {r["outcome"]["tests_exit"] for r in recs})
        sft, _ = vorcli.build_pairs(recs)
        self.assertEqual(2, len(sft))
        self.assertEqual("assistant", sft[0]["messages"][-1]["role"])
        self.assertIn("sum(values)", json.dumps(sft))


class _BySym:
    def __init__(self, by_sym):
        self.by_sym = by_sym

    def run(self, payload):
        return result(self.by_sym[payload["sym"]])


# ============================================ failures and truncation

@requires_git
class FailedCallsTest(RecordBase):
    def test_an_http_error_is_recorded_with_status_and_body(self):
        with StubWorkerServer(["upstream exploded"], status=502) as stub:
            eng = self.engine(DeepSeekWorker(api_key="k", base_url=stub.base_url))
            out = eng.fix_symbol(str(self.path), "compute", "x")
        self.assertFalse(out.ok)
        (rec,) = self.records()
        self.assertEqual(502, rec["response"]["http_status"])
        self.assertIn("502", rec["response"]["error"])
        self.assertEqual("upstream exploded", rec["response"]["content"])
        self.assertEqual(SOURCE, self.path.read_text())
        self.assertEqual("error", self.rows()[0]["gate_outcome"])

    def test_a_timeout_or_refused_connection_is_recorded(self):
        w = DeepSeekWorker(api_key="k", base_url="http://127.0.0.1:1", timeout=2)
        eng = self.engine(w)
        self.assertFalse(eng.fix_symbol(str(self.path), "compute", "x").ok)
        (rec,) = self.records()
        self.assertIsNone(rec["response"]["http_status"])
        self.assertTrue(rec["response"]["error"])
        self.assertIsNone(rec["response"]["content"])

    def test_a_malformed_answer_keeps_the_raw_content(self):
        with StubWorkerServer([{"__content__": "not json at all"}]) as stub:
            eng = self.engine(DeepSeekWorker(api_key="k", base_url=stub.base_url))
            out = eng.fix_symbol(str(self.path), "compute", "x")
        self.assertFalse(out.ok)
        (rec,) = self.records()
        self.assertEqual("not json at all", rec["response"]["content"])
        self.assertEqual(200, rec["response"]["http_status"])
        self.assertIn("not parseable", rec["response"]["error"])

    def test_finish_reason_length_is_a_worker_failure_not_a_candidate(self):
        body = json.dumps({
            "choices": [{"finish_reason": "length", "message": {
                "content": json.dumps({"out": SUM_BLOCK, "why": "cut"})}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 4096}})
        with StubWorkerServer([body]) as stub:
            w = DeepSeekWorker(api_key="k", base_url=stub.base_url)
            res = w.run({"lang": "python", "sym": "compute", "intent": "x",
                         "ctx": [], "src": "def compute(): pass", "indent": ""})
            self.assertFalse(res.ok)
            self.assertIn("truncated", res.error)
            self.assertEqual("length", res.finish_reason)
            eng = self.engine(w)
            out = eng.fix_symbol(str(self.path), "compute", "x")
        self.assertFalse(out.ok)
        self.assertEqual(SOURCE, self.path.read_text())
        rec = self.records()[-1]
        self.assertEqual("length", rec["response"]["finish_reason"])
        self.assertIn("truncated", rec["response"]["error"])

    def test_null_usage_does_not_raise(self):
        body = json.dumps({"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"out": SUM_BLOCK})}}], "usage": None})
        with StubWorkerServer([body]) as stub:
            w = DeepSeekWorker(api_key="k", base_url=stub.base_url)
            res = w.run({"lang": "python", "sym": "compute", "intent": "x",
                         "ctx": [], "src": "def compute(): pass", "indent": ""})
        self.assertTrue(res.ok, res.error)
        self.assertIsNone(res.tokens_in)


# ============================================================ parent

@requires_git
class ParentChainTest(RecordBase):
    def test_a_verify_retry_points_at_the_attempt_it_retries(self):
        worker = ScriptWorker("def compute(values):\n    return 0", SUM_BLOCK)
        eng = self.engine(worker)
        out = eng.fix_symbol(str(self.path), "compute", "use sum()",
                             verify="grep -q 'sum(values)' subject.py")
        self.assertTrue(out.ok, out.message)
        first, second = self.records()
        self.assertIsNone(first["parent_id"])
        self.assertEqual(first["id"], second["parent_id"])
        self.assertEqual(1, first["outcome"]["tests_exit"])
        self.assertEqual(0, second["outcome"]["tests_exit"])

    def test_a_rerun_after_a_failure_in_the_same_session_is_a_child(self):
        eng = self.engine(ScriptWorker(
            result(None, ok=False, error="boom"), SUM_BLOCK))
        self.assertFalse(eng.fix_symbol(str(self.path), "compute", "x").ok)
        self.assertTrue(eng.fix_symbol(str(self.path), "compute", "x").ok)
        first, second = self.records()
        self.assertEqual(first["id"], second["parent_id"])

    def test_an_unrelated_symbol_after_a_failure_is_not_a_child(self):
        eng = self.engine(ScriptWorker(
            result(None, ok=False, error="boom"), OTHER_BLOCK))
        self.assertFalse(eng.fix_symbol(str(self.path), "compute", "x").ok)
        self.assertTrue(eng.fix_symbol(str(self.path), "other", "x").ok)
        first, second = self.records()
        self.assertIsNone(second["parent_id"])

    def test_preference_pairs_link_rejected_and_accepted_by_the_chain(self):
        worker = ScriptWorker("def compute(values):\n    return 0", SUM_BLOCK)
        eng = self.engine(worker)
        eng.fix_symbol(str(self.path), "compute", "use sum()",
                       verify="grep -q 'sum(values)' subject.py")
        recs = self.records()
        sft, dpo = vorcli.build_pairs(recs)
        self.assertEqual(1, len(sft))
        self.assertEqual(1, len(dpo))
        pair = dpo[0]
        self.assertIn("return 0", pair["rejected"][-1]["content"])
        self.assertIn("sum(values)", pair["chosen"][-1]["content"])
        self.assertEqual(recs[0]["messages"], pair["prompt"])


# ============================================================ paths

@requires_git
class LocalPathsTest(RecordBase):
    def test_home_and_repo_paths_are_rewritten_in_stored_strings(self):
        eng = self.engine(ScriptWorker(SUM_BLOCK))
        out = eng.fix_symbol(
            str(self.path), "compute",
            "see /home/alice/notes/todo.txt and " + str(self.repo / "x.py"),
            ["/home/bob/project/readme"])
        self.assertTrue(out.ok, out.message)
        dump = self.dump()
        self.assertNotIn("/home/alice", dump)
        self.assertNotIn("/home/bob", dump)
        self.assertNotIn(str(self.repo), dump)
        self.assertIn("~/notes/todo.txt", dump)
        self.assertIn("x.py", dump)

    def test_scrub_paths_leaves_other_text_alone(self):
        self.assertEqual("a ~/b and /homework/c",
                         vor.scrub_paths("a /home/u/b and /homework/c"))


# ======================================================= heimdall moved

@requires_git
class HeimdallMovedTest(RecordBase):
    def test_heimdall_activity_goes_to_the_operational_log_not_vor(self):
        self.path.write_text(
            f'def connect():\n    token = "{KEY}"\n    return token\n',
            encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "key")
        eng = self.engine(ScriptWorker(
            'def connect():\n    token = "__BIFROST_SECRET_0__"\n    return token'))
        eng.fix_symbol(str(self.path), "connect", "x")

        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM heimdall")]
        conn.close()
        self.assertTrue(rows)
        row = rows[0]
        self.assertEqual("fix_symbol", row["op"])
        self.assertEqual("redacted", row["action"])
        self.assertEqual(eng.log.session, row["session"])
        self.assertEqual(eng.log.project, row["project"])
        self.assertTrue(row["machine"])
        self.assertNotIn(KEY, repr(rows))
        # and Vör wrote none
        tables = {r[0] for r in self.vor_conn().execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "heimdall_activity" in tables:
            self.assertEqual(
                0, self.vor_conn().execute(
                    "SELECT COUNT(*) FROM heimdall_activity").fetchone()[0])
        self.assertFalse(hasattr(vor, "record_heimdall_activity"))


# ========================================================== patch log

@requires_git
class PatchLogVorUidTest(RecordBase):
    def test_the_patch_row_carries_the_vor_uid_of_its_interaction(self):
        eng = self.engine(ScriptWorker(SUM_BLOCK))
        out = eng.fix_symbol(str(self.path), "compute", "x")
        row = eng.log.get(out.patch_id)
        self.assertEqual(self.rows()[0]["uid"], row["vor_uid"])

    def test_an_old_history_db_gains_the_column(self):
        old = self.tmp / "old.db"
        conn = sqlite3.connect(old)
        conn.execute("CREATE TABLE patches (id TEXT PRIMARY KEY, ts TEXT, "
                     "session TEXT, fitxer TEXT, estat TEXT)")
        conn.commit()
        conn.close()
        from mcp_bifrost.log import PatchLog
        log = PatchLog(old)
        cols = {r[1] for r in log.conn.execute("PRAGMA table_info(patches)")}
        log.close()
        self.assertIn("vor_uid", cols)


# ============================================================ legacy

LEGACY_SCHEMA = """
CREATE TABLE interactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, lang TEXT,
    op TEXT, mode TEXT, system_prompt TEXT NOT NULL, payload TEXT NOT NULL,
    response TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER,
    ms INTEGER, prompt_ver TEXT, gate_outcome TEXT, porta TEXT);
"""


class LegacyMigrationTest(RecordBase):
    def test_an_old_row_gets_a_uid_and_version_zero_and_exports(self):
        conn = sqlite3.connect(vor.DB_PATH)
        conn.executescript(LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO interactions (ts, lang, op, mode, system_prompt, "
            "payload, response, model, tokens_in, tokens_out, ms, prompt_ver, "
            "gate_outcome, porta) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-11-01T10:00:00Z", "python", "fix_symbol", "transform",
             "SYS", json.dumps({"lang": "python", "src": "def f(): pass"}),
             "def f():\n    return 1", "deepseek-chat", 10, 20, 300, "abc",
             "ok", None))
        conn.commit()
        conn.close()

        vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="s", payload={"src": "x"}, response="r", model="m",
            tokens_in=1, tokens_out=1, ms=1)        # triggers the migration

        rows = self.rows()
        self.assertEqual(2, len(rows))
        old = rows[0]
        self.assertEqual("def f():\n    return 1", old["response"])   # survived
        self.assertRegex(old["uid"], r"^[0-9a-f]{32}$")
        self.assertEqual(0, old["schema_version"])
        self.assertEqual(1, rows[1]["schema_version"])
        self.assertNotEqual(old["uid"], rows[1]["uid"])

        recs = self.records()
        self.assertEqual(old["uid"], recs[0]["id"])
        self.assertEqual(0, recs[0]["schema_version"])
        self.assertEqual("fix_symbol", recs[0]["tool"])
        self.assertEqual("def f():\n    return 1", recs[0]["response"]["content"])
        self.assertEqual(SPEC_TOP, set(recs[0]))
        # gate ok, nothing known to the contrary: usable for SFT
        sft, _ = vorcli.build_pairs(recs[:1])
        self.assertEqual(1, len(sft))

    def test_migrating_twice_keeps_the_same_uids(self):
        conn = sqlite3.connect(vor.DB_PATH)
        conn.executescript(LEGACY_SCHEMA)
        conn.execute("INSERT INTO interactions (ts, system_prompt, payload) "
                     "VALUES ('t','s','{}')")
        conn.commit()
        conn.close()
        vor._connect().close()
        first = self.rows()[0]["uid"]
        vor._connect().close()
        self.assertEqual(first, self.rows()[0]["uid"])


# ============================================================ the CLI

class CliTest(RecordBase):
    def _make(self):
        a = vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform", system_prompt="S",
            payload={"src": "a"}, response="r1", model="m", tokens_in=1,
            tokens_out=1, ms=1, project="proj-a", uid="a" * 32)
        vor.update_outcome(a, gate_outcome="ok", porta=None)
        b = vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform", system_prompt="S",
            payload={"src": "b"}, response="r2", model="m", tokens_in=1,
            tokens_out=1, ms=1, project="proj-b", uid="b" * 32)
        vor.update_outcome(b, gate_outcome="ok", porta=None)

    def test_export_writes_one_json_line_per_interaction_and_filters(self):
        self._make()
        out = self.tmp / "o.jsonl"
        self.assertEqual(0, vorcli.main(["export", "--out", str(out)]))
        lines = out.read_text().splitlines()
        self.assertEqual(2, len(lines))
        self.assertEqual({"a" * 32, "b" * 32},
                         {json.loads(l)["id"] for l in lines})
        out2 = self.tmp / "p.jsonl"
        vorcli.main(["export", "--out", str(out2), "--project", "proj-b"])
        (only,) = out2.read_text().splitlines()
        self.assertEqual("b" * 32, json.loads(only)["id"])
        out3 = self.tmp / "s.jsonl"
        vorcli.main(["export", "--out", str(out3), "--since", "2999-01-01"])
        self.assertEqual("", out3.read_text())

    def test_pairs_writes_both_files(self):
        self._make()
        exp = self.tmp / "o.jsonl"
        sft, dpo = self.tmp / "sft.jsonl", self.tmp / "dpo.jsonl"
        vorcli.main(["export", "--out", str(exp)])
        self.assertEqual(0, vorcli.main(
            ["pairs", "--sft", str(sft), "--dpo", str(dpo)]))
        self.assertEqual(2, len(sft.read_text().splitlines()))
        self.assertEqual("", dpo.read_text())

    def test_there_is_a_console_script(self):
        text = (_REPO_ROOT / "pyproject.toml").read_text()
        self.assertRegex(text, r'mcp-bifrost-vor\s*=\s*"mcp_bifrost\.vorcli:main"')


if __name__ == "__main__":
    unittest.main()
