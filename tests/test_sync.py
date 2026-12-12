"""
Change tracking, mcp-bifrost-sync, the background thread and central_status,
against a fake collector in a thread.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import sqlite3
import threading
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mcp_bifrost import centralview, config, log as logmod, sync, vor
from mcp_bifrost.server import Server
from tests import test_vor_consent as tvc

NO_SLEEP = {"sleep": lambda s: None}


class FakeCollector:
    """Answers POST /ingest from a queue of status codes (default 200) and
    GET /summary with `summary`. Records every request."""

    def __init__(self):
        self.requests: list[dict] = []
        self.statuses: list[int] = []
        self.location: str | None = None     # sent with a 3xx answer
        self.summary = {"projects": [], "machines": [], "entities": [],
                        "totals": {}}
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, body=b"{}"):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if 300 <= code < 400 and outer.location:
                    self.send_header("Location", outer.location)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n))
                code = outer.statuses.pop(0) if outer.statuses else 200
                outer.requests.append({
                    "path": self.path, "auth": self.headers.get("Authorization"),
                    "body": body, "size": n, "status": code})
                self._reply(code)

            def do_GET(self):
                outer.requests.append({"path": self.path,
                                       "auth": self.headers.get("Authorization")})
                if self.path == "/summary":
                    self._reply(200, json.dumps(outer.summary).encode())
                else:
                    self._reply(404)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def rows(self, table):
        """Rows the collector stored: those in requests it answered 2xx."""
        return [r for q in self.requests
                if q["path"] == "/ingest" and q["status"] < 300
                for r in q["body"].get(table, [])]

    def tables_seen(self):
        return {t for q in self.requests if q["path"] == "/ingest"
                for t in q["body"]}


class SyncBase(tvc.Base):
    def setUp(self):
        super().setUp()
        self.fake = FakeCollector()
        self.addCleanup(self.fake.close)
        self.token = self.tmp / "central.token"
        self.token.write_text("s3cret\n")
        self.viewer = self.tmp / "viewer.token"
        self.viewer.write_text("viewer-secret\n")
        self.use_central(self.fake.url)
        self.hist = self.project / ".bifrost" / "history.db"
        self.log = logmod.PatchLog(self.hist, session="sess1", machine="m1",
                                   project="proj")
        self.addCleanup(self.log.close)

    def use_central(self, url):
        self.cfg_path.write_text(
            f'[vor]\nstore = "central"\n[central]\nurl = "{url}"\n'
            f'token_file = "{self.token}"\n'
            f'viewer_token_file = "{self.viewer}"\nsync_interval = 1\n')

    def patch(self, **kw):
        fields = dict(op="fix_symbol", fitxer="a.py", estat="ok")
        fields.update(kw)
        return self.log.record(**fields)

    def interaction(self, response="r"):
        return vor.record_interaction(
            lang="python", op="fix_symbol", mode="transform",
            system_prompt="s", payload={"src": "x"}, response=response,
            model="m", tokens_in=1, tokens_out=1, ms=1, project="proj")

    def run_sync(self, **kw):
        return sync.run_once(self.project, **{**NO_SLEEP, **kw})


class ChangeTrackingTest(SyncBase):
    def test_a_patch_gets_updated_at_on_insert(self):
        pid = self.patch()
        row = self.log.get(pid)
        self.assertRegex(row["updated_at"], r"^\d{4}-\d\d-\d\dT")

    def test_updated_at_bumps_on_revert(self):
        pid = self.patch()
        before = self.log.get(pid)["updated_at"]
        time.sleep(0.01)
        self.log.mark_reverted(pid, "me")
        after = self.log.get(pid)["updated_at"]
        self.assertGreater(after, before)

    def test_updated_at_bumps_when_the_vor_uid_is_attached(self):
        pid = self.patch()
        before = self.log.get(pid)["updated_at"]
        time.sleep(0.01)
        self.log.set_vor_uid(pid, "abc")
        self.assertGreater(self.log.get(pid)["updated_at"], before)

    def test_an_old_history_db_is_migrated_and_backfilled(self):
        old = self.tmp / "old.db"
        first = logmod.PatchLog(old)
        first.record(id="p1", ts="2026-01-01T00:00:00", op="x", fitxer="f",
                     estat="ok")
        first.mark_reverted("p1", "me")
        first.close()
        # make it a database from before the column existed
        conn = sqlite3.connect(old)
        conn.execute("UPDATE patches SET reverted_at = '2026-02-02T00:00:00'")
        conn.execute("ALTER TABLE patches DROP COLUMN updated_at")
        conn.commit()
        conn.close()
        lg = logmod.PatchLog(old)
        self.addCleanup(lg.close)
        self.assertEqual("2026-02-02T00:00:00", lg.get("p1")["updated_at"])

    def test_interactions_updated_at_bumps_on_gate_label_and_applied(self):
        self.enable("y")
        rid = self.interaction()
        conn = sqlite3.connect(vor.db_path())
        t0 = conn.execute("SELECT updated_at FROM interactions").fetchone()[0]
        time.sleep(0.01)
        vor.update_outcome(rid, gate_outcome="ok", porta=None)
        t1 = conn.execute("SELECT updated_at FROM interactions").fetchone()[0]
        time.sleep(0.01)
        vor.update_applied(rid, applied_patch="d", files_after=[])
        t2 = conn.execute("SELECT updated_at FROM interactions").fetchone()[0]
        conn.close()
        self.assertTrue(t0 < t1 < t2, (t0, t1, t2))

    def test_outcomes_carry_a_unique_eid_and_old_rows_are_backfilled(self):
        self.enable("y")
        rid = self.interaction()
        vor.update_outcome(rid, gate_outcome="ok", porta=None)
        vor.append_event(vor.uid_of(rid), "verify", {"exit": 0})
        conn = sqlite3.connect(vor.db_path())
        eids = [r[0] for r in conn.execute("SELECT eid FROM outcomes")]
        self.assertEqual(2, len(set(eids)))
        self.assertTrue(all(len(e) == 32 for e in eids))
        # an outcomes table from before eid existed
        conn.execute("DROP INDEX idx_outcomes_eid")
        conn.execute("UPDATE outcomes SET eid = NULL")
        conn.commit()
        vor._migrate(conn)
        eids = [r[0] for r in conn.execute("SELECT eid FROM outcomes")]
        conn.close()
        self.assertEqual(2, len(set(eids)))
        self.assertNotIn(None, eids)


class ShipTest(SyncBase):
    def test_rows_are_shipped_once_with_a_bearer_token(self):
        self.patch()
        self.log.record_health(entity="e", state="up")
        r1 = self.run_sync()
        self.assertTrue(r1.ok, r1.errors)
        self.assertEqual(1, len(self.fake.rows("patches")))
        self.assertEqual(1, len(self.fake.rows("health")))
        self.assertEqual(1, len(self.fake.rows("sessions")))
        self.assertTrue(all(q["auth"] == "Bearer s3cret"
                            for q in self.fake.requests))
        self.assertTrue(all(q["path"] == "/ingest" for q in self.fake.requests))
        n = len(self.fake.requests)
        r2 = self.run_sync()
        self.assertEqual({}, r2.shipped)
        self.assertEqual(n, len(self.fake.requests), "nothing new, no request")

    def test_new_rows_after_a_sync_are_shipped_alone(self):
        self.patch(fitxer="one.py")
        self.run_sync()
        self.patch(fitxer="two.py")
        self.run_sync()
        self.assertEqual(["one.py", "two.py"],
                         [r["fitxer"] for r in self.fake.rows("patches")])

    def test_rows_carry_the_local_columns_including_id(self):
        pid = self.patch()
        self.run_sync()
        row = self.fake.rows("patches")[0]
        self.assertEqual(pid, row["id"])
        self.assertEqual("proj", row["project"])
        self.assertIn("updated_at", row)

    def test_usage_rows_from_before_the_project_column_ship_under_this_project(self):
        # history.db is per project, so an old row with no project belongs to
        # the project whose history it is, not to "(unknown)" at the centre.
        from mcp_bifrost import identity
        self.patch()
        self.log.conn.execute("UPDATE patches SET project = NULL")
        self.log.conn.commit()
        self.run_sync()
        self.assertEqual(identity.project_id(self.project),
                         self.fake.rows("patches")[0]["project"])

    def test_no_code_or_free_text_leaves_in_a_patches_row(self):
        self.patch(blob_abans="PLANTED_BLOB_abans", instruccio="PLANTED_instr",
                   rationale="PLANTED_why")
        self.run_sync()
        row = self.fake.rows("patches")[0]
        for key in ("blob_abans", "instruccio", "rationale"):
            self.assertNotIn(key, row)
        wire = json.dumps(self.fake.requests)
        self.assertNotIn("PLANTED", wire)

    def test_only_allow_listed_columns_are_shipped(self):
        self.patch()
        self.log.conn.execute("ALTER TABLE patches ADD COLUMN future_code TEXT")
        self.log.conn.execute("UPDATE patches SET future_code = 'PLANTED_new'")
        self.log.conn.commit()
        self.run_sync()
        self.assertNotIn("future_code", self.fake.rows("patches")[0])
        self.assertNotIn("PLANTED_new", json.dumps(self.fake.requests))

    def test_no_request_body_carries_a_machine_key(self):
        self.enable("y")
        self.interaction()
        self.patch()
        self.log.record_health(entity="e", state="up")
        self.log.record_heimdall(lang="python", op="x", findings_count=0,
                                 pattern_names=[], action="clean")
        self.run_sync()
        self.assertEqual({"patches", "health", "sessions", "heimdall",
                          "interactions", "outcomes", "consents"} - {"outcomes"},
                         self.fake.tables_seen() - {"outcomes"})
        for q in self.fake.requests:
            self.assertNotIn("machine", q["body"])
            for rows in q["body"].values():
                for r in rows:
                    self.assertNotIn("machine", r)

    def test_the_mark_does_not_advance_on_failure(self):
        self.patch()
        self.fake.statuses = [500] * 20
        r = self.run_sync()
        self.assertFalse(r.ok)
        self.assertEqual(3, len([q for q in self.fake.requests
                                 if "patches" in q["body"]]),
                         "first try plus two retries")
        self.fake.statuses = []
        self.assertEqual(1, sync.unsynced_counts(self.project)["patches"])
        r2 = self.run_sync()
        self.assertTrue(r2.ok, r2.errors)
        self.assertEqual(0, sync.unsynced_counts(self.project)["patches"])
        self.assertEqual(1, len(self.fake.rows("patches")),
                         "the failed attempts did not store it; the retry did")

    def test_a_500_is_retried_with_backoff_then_succeeds(self):
        self.patch()
        self.fake.statuses = [500, 503]
        slept = []
        r = self.run_sync(sleep=slept.append)
        self.assertTrue(r.ok, r.errors)
        self.assertEqual(1, r.shipped["patches"])
        self.assertEqual([1.0, 3.0], slept)
        self.assertEqual(0, sync.unsynced_counts(self.project)["patches"])

    def test_a_4xx_is_not_retried_and_does_not_advance(self):
        self.patch()
        self.fake.statuses = [400, 200, 200]
        slept = []
        r = self.run_sync(sleep=slept.append)
        self.assertFalse(r.ok)
        self.assertEqual([], slept)
        self.assertEqual(1, sync.unsynced_counts(self.project)["patches"])

    def test_an_unreachable_collector_never_raises(self):
        self.patch()
        self.use_central("http://127.0.0.1:9")
        r = self.run_sync(timeout=1)
        self.assertFalse(r.ok)
        self.assertEqual(1, sync.unsynced_counts(self.project)["patches"])

    def test_a_reverted_patch_is_shipped_again(self):
        pid = self.patch()
        self.run_sync()
        time.sleep(0.01)
        self.log.mark_reverted(pid, "me")
        self.run_sync()
        shipped = [r for r in self.fake.rows("patches") if r["id"] == pid]
        self.assertEqual(["ok", "reverted"], [r["estat"] for r in shipped])
        self.assertGreater(shipped[1]["updated_at"], shipped[0]["updated_at"])
        self.assertEqual(0, sync.unsynced_counts(self.project)["patches"])

    def test_batches_are_at_most_500_rows(self):
        for _ in range(1200):
            self.log.record_health(entity="e", state="up")
        self.run_sync()
        sizes = [len(q["body"]["health"]) for q in self.fake.requests
                 if "health" in q["body"]]
        self.assertEqual([500, 500, 200], sizes)
        self.assertEqual(1200, len({r["id"] for r in self.fake.rows("health")}))

    def test_a_batch_that_would_exceed_the_body_limit_is_split(self):
        big = "x" * (3 * 1024 * 1024)
        for i in range(4):
            self.patch(fitxer=f"f{i}", instruccio=big)
        self.run_sync()
        self.assertTrue(all(q["size"] < sync.MAX_BODY for q in self.fake.requests))
        self.assertEqual(4, len(self.fake.rows("patches")))

    def test_dry_run_sends_nothing_and_moves_nothing(self):
        self.patch()
        r = self.run_sync(dry_run=True)
        self.assertEqual([], self.fake.requests)
        self.assertGreaterEqual(r.shipped["patches"], 1)
        self.assertEqual(1, sync.unsynced_counts(self.project)["patches"])

    def test_a_local_store_ships_nothing(self):
        self.cfg_path.write_text('[vor]\nstore = "local"\n')
        self.patch()
        r = self.run_sync()
        self.assertIsNotNone(r.skipped)
        self.assertEqual([], self.fake.requests)

    def test_a_missing_token_ships_nothing(self):
        self.patch()
        self.token.unlink()
        r = self.run_sync()
        self.assertIn("no token", r.skipped)
        self.assertEqual([], self.fake.requests)

    def test_the_last_success_is_recorded_for_status(self):
        self.assertIsNone(sync.last_success(self.project))
        self.patch()
        self.run_sync()
        self.assertIsNotNone(sync.last_success(self.project))


class TrainingConsentTest(SyncBase):
    def test_no_interactions_are_shipped_without_consent(self):
        self.enable("y")
        self.interaction()
        vorcli = tvc.vorcli
        vorcli.disable(self.project, out=lambda s="": None)
        self.patch()
        self.run_sync()
        self.assertEqual({"patches", "sessions"}, self.fake.tables_seen())
        self.assertEqual([], self.fake.rows("interactions"))
        self.assertEqual([], self.fake.rows("outcomes"))

    def test_interactions_ship_with_consent_and_carry_no_machine(self):
        self.enable("y")
        rid = self.interaction()
        vor.update_outcome(rid, gate_outcome="ok", porta=None)
        self.run_sync()
        rows = self.fake.rows("interactions")
        self.assertEqual(1, len(rows))
        self.assertNotIn("machine", rows[0])
        self.assertEqual(rid, rows[0]["id"])
        self.assertEqual("ok", rows[0]["gate_outcome"])
        self.assertEqual("proj", rows[0]["project"])
        outs = self.fake.rows("outcomes")
        self.assertEqual(1, len(outs))
        self.assertTrue(outs[0]["eid"])
        self.assertNotIn("machine", outs[0])

    def test_a_late_gate_label_ships_as_an_event_and_never_re_sends_the_interaction(self):
        self.enable("y")
        rid = self.interaction()
        self.run_sync()
        time.sleep(0.01)
        vor.update_outcome(rid, gate_outcome="ok", porta=None)
        vor.update_applied(rid, applied_patch="D", files_after=[])
        self.run_sync()
        self.assertEqual([None], [r["gate_outcome"] for r in self.fake.rows("interactions")])
        self.assertEqual(["gate", "applied"], [r["kind"] for r in self.fake.rows("outcomes")])

    def test_an_old_stamp_and_rowid_mark_on_interactions_is_read_as_its_rowid(self):
        self.enable("y")
        self.interaction("one")
        self.interaction("two")
        conn = sqlite3.connect(vor.db_path())
        conn.execute("INSERT INTO sync_state (table_name, high_water) VALUES "
                     "('interactions', '2026-01-01T00:00:00Z\t1')")
        conn.commit()
        conn.close()
        self.run_sync()
        self.assertEqual(["two"], [r["response"] for r in self.fake.rows("interactions")])

    def test_consent_for_a_different_destination_ships_no_training_rows(self):
        self.enable("y")
        self.interaction()
        self.use_central(self.fake.url + "/other")  # same server, new URL
        self.run_sync()
        self.assertEqual([], self.fake.rows("interactions"))


class ConsentTrailTest(SyncBase):
    def setUp(self):
        super().setUp()
        self.run_sync()              # flush the usage rows (the session row)
        self.fake.requests.clear()   # so only training traffic is counted

    def _order(self):
        return [t for q in self.fake.requests if q["path"] == "/ingest"
                for t in q["body"]]

    def test_the_consent_record_ships_before_the_training_rows_and_only_once(self):
        self.enable("y")
        self.interaction()
        self.run_sync()
        self.interaction("again")
        self.run_sync()
        self.assertEqual(["consents", "interactions", "interactions"], self._order())
        rows = self.fake.rows("consents")
        self.assertEqual(1, len(rows))
        rec = rows[0]
        on_disk = vor.read_consent(self.project)
        self.assertEqual(on_disk["project"], rec["project"])
        self.assertEqual(on_disk["agreed_at"], rec["agreed_at"])
        self.assertEqual(on_disk["os_user"], rec["os_user"])
        self.assertEqual("central", rec["store"])
        self.assertEqual(self.fake.url, rec["central_url"])
        self.assertEqual(hashlib.sha256(rec["text"].encode()).hexdigest(),
                         rec["text_sha256"])
        self.assertIn("Vör", rec["text"])

    def test_a_new_consent_record_ships_again(self):
        self.enable("y")
        self.interaction()
        self.run_sync()
        conn = sqlite3.connect(vor.db_path())
        conn.execute("UPDATE sync_state SET high_water = 'old|old' "
                     "WHERE table_name = '_consent_sent'")
        conn.commit()
        conn.close()
        self.run_sync()
        self.assertEqual(2, len(self.fake.rows("consents")))

    def test_a_refused_consent_is_reported_and_no_training_row_follows(self):
        self.enable("y")
        self.interaction()
        self.fake.statuses = [409]
        r = self.run_sync()
        self.assertFalse(r.ok)
        self.assertTrue(any("409" in e for e in r.errors), r.errors)
        self.assertEqual(["consents"], self._order())  # no retry, no rows

    def test_a_409_on_training_rows_is_not_retried(self):
        self.enable("y")
        self.interaction()
        self.fake.statuses = [200, 409]
        r = self.run_sync()
        self.assertTrue(any("409" in e for e in r.errors), r.errors)
        self.assertEqual(["consents", "interactions"], self._order())

    def test_nothing_is_shipped_for_consent_while_there_is_no_consent(self):
        self.patch()
        self.run_sync()
        self.assertNotIn("consents", self.fake.tables_seen())


class RedirectTest(SyncBase):
    def test_a_redirect_is_not_followed_and_is_a_non_retryable_error(self):
        # A followed redirect would carry the bearer token to wherever the
        # answer points.
        target = FakeCollector()
        self.addCleanup(target.close)
        self.fake.statuses = [302]
        self.fake.location = target.url + "/ingest"
        self.patch()
        result = self.run_sync()
        self.assertEqual([], target.requests)
        self.assertTrue(any("302" in e for e in result.errors), result.errors)


class BackgroundTest(SyncBase):
    def test_the_thread_ships_new_rows(self):
        self.patch()
        bg = sync.Background(self.project, self.hist, 1).start()
        self.addCleanup(bg.stop, 1)
        deadline = time.time() + 5
        while not self.fake.rows("patches") and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(1, len(self.fake.rows("patches")))

    def test_stop_flushes_once_more(self):
        bg = sync.Background(self.project, self.hist, 3600)
        # never started: only the final flush runs
        self.patch(fitxer="late.py")
        bg.stop(5)
        self.assertEqual(["late.py"], [r["fitxer"] for r in self.fake.rows("patches")])

    def local_with_interval(self):
        self.cfg_path.write_text(
            f'[vor]\nstore = "local"\n[central]\nurl = "{self.fake.url}"\n'
            f'token_file = "{self.token}"\nsync_interval = 1\n')

    def test_start_background_always_starts_even_for_a_local_store(self):
        self.cfg_path.write_text('[vor]\nstore = "local"\n')
        bg = sync.start_background(self.project, self.hist)
        self.assertIsNotNone(bg)
        self.addCleanup(bg.stop, 0.5)
        self.assertTrue(bg._thread.is_alive())

    def test_a_thread_started_while_local_ships_once_config_turns_central(self):
        self.local_with_interval()
        self.patch(fitxer="before.py")
        bg = sync.start_background(self.project, self.hist)
        self.addCleanup(bg.stop, 0.5)
        time.sleep(1.4)  # more than one tick: it must have shipped nothing
        self.assertEqual([], self.fake.requests)
        self.use_central(self.fake.url)  # no restart, only the config file
        os.utime(self.cfg_path, ns=(time.time_ns() + 5_000_000_000,) * 2)
        deadline = time.time() + 5
        while not self.fake.rows("patches") and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(["before.py"],
                         [r["fitxer"] for r in self.fake.rows("patches")])

    def test_a_thread_that_follows_the_config_stops_shipping_when_it_goes_local(self):
        bg = sync.start_background(self.project, self.hist)
        self.addCleanup(bg.stop, 0.5)
        time.sleep(0.3)  # the first tick, with nothing to ship, is over
        self.local_with_interval()
        os.utime(self.cfg_path, ns=(time.time_ns() + 5_000_000_000,) * 2)
        self.patch()
        time.sleep(1.5)
        self.assertEqual([], self.fake.rows("patches"))

    def test_an_unresponsive_collector_never_blocks_tool_calls_or_exit(self):
        # Accepts connections, never answers: the worst kind of "down".
        blackhole = socket.socket()
        blackhole.bind(("127.0.0.1", 0))
        blackhole.listen(5)
        self.addCleanup(blackhole.close)
        self.use_central(f"http://127.0.0.1:{blackhole.getsockname()[1]}")
        self.patch()
        bg = sync.Background(self.project, self.hist, 1,
                             timeout=30).start()  # would wait 30 s
        time.sleep(0.3)  # the thread is now stuck inside the request
        t0 = time.time()
        text = Server(tvc._Engine())._call("revert_session", {})
        resp = Server(tvc._Engine()).handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertLess(time.time() - t0, 1.0)
        self.assertIn("tools", resp["result"])
        self.assertTrue(bg._thread.is_alive())
        t1 = time.time()
        bg.stop(0.5)  # bounded: does not wait for the stuck request
        self.assertLess(time.time() - t1, 2.0)

    def test_logging_a_patch_never_touches_the_network(self):
        # The write path is the local database only.
        blackhole = socket.socket()
        blackhole.bind(("127.0.0.1", 0))
        blackhole.listen(5)
        self.addCleanup(blackhole.close)
        self.use_central(f"http://127.0.0.1:{blackhole.getsockname()[1]}")
        t0 = time.time()
        for _ in range(20):
            self.patch()
        self.assertLess(time.time() - t0, 1.0)


class CentralStatusTest(SyncBase):
    SUMMARY = {
        "projects": [{"project": "proj", "machines": 2, "calls": 12, "ok": 10,
                      "reverted": 1, "tokens_in": 1000, "tokens_out": 200,
                      "entities": [{"entity": "deepseek", "model": "chat",
                                    "calls": 12}],
                      "last_seen": "2026-11-12T10:00:00Z", "vor_rows": 7}],
        "machines": [{"machine": "m1", "calls": 12,
                      "last_seen": "2026-11-12T10:00:00Z"}],
        "entities": [{"entity": "deepseek", "model": "chat", "calls": 12,
                      "projects": 1}],
        "totals": {"calls": 12},
    }

    def call(self):
        return Server(tvc._Engine())._call("central_status", {})

    def test_it_reads_the_summary_with_the_viewer_token(self):
        self.fake.summary = self.SUMMARY
        resp = self.call()
        text = resp["content"][0]["text"]
        self.assertFalse(resp["isError"])
        self.assertIn("proj: 12 calls (10 ok, 1 reverted)", text)
        self.assertIn("tokens 1,000 in / 200 out", text)
        self.assertIn("deepseek/chat=12", text)
        self.assertIn("m1: 12 calls", text)
        get = [q for q in self.fake.requests if q["path"] == "/summary"][0]
        self.assertEqual("Bearer viewer-secret", get["auth"])

    def test_it_is_not_a_worker_call_so_no_vor_banner(self):
        self.enable("y")
        self.fake.summary = self.SUMMARY
        self.assertNotIn("Vör recording", self.call()["content"][0]["text"])

    def test_not_configured_says_so(self):
        self.cfg_path.write_text('[vor]\nstore = "local"\n')
        resp = self.call()
        self.assertTrue(resp["isError"])
        self.assertIn("not configured", resp["content"][0]["text"])

    def test_no_viewer_token_says_so(self):
        self.viewer.unlink()
        resp = self.call()
        self.assertTrue(resp["isError"])
        self.assertIn("no viewer token", resp["content"][0]["text"])

    def test_an_unreachable_collector_is_a_message_not_an_exception(self):
        self.use_central("http://127.0.0.1:9")
        resp = self.call()
        self.assertTrue(resp["isError"])
        self.assertIn("unreachable", resp["content"][0]["text"])

    def test_the_tool_is_listed(self):
        names = [t["name"] for t in Server(tvc._Engine()).handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]]
        self.assertIn("central_status", names)


if __name__ == "__main__":
    unittest.main()
