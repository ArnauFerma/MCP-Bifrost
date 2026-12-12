"""
Tests for mcp_bifrost/collector.py — the HTTP ingest endpoint that
collects fine-tuning pairs from a fleet of workers.

The standing rule for every test in this module: it must be able to
fail, and it must never hang.  Every HTTP test binds an ephemeral
port, serves on a daemon thread, and shuts down cleanly in a cleanup.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import io
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost import collector  # noqa: E402


class _StoreTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)


class StoreTest(_StoreTestBase):
    def test_open_accepts_str_and_path(self):
        for path in (str(self.dir / "a"), self.dir / "b"):
            for opener in (collector.open_ops, collector.open_vor):
                conn = opener(path)
                self.addCleanup(conn.close)
                self.assertIsInstance(conn, sqlite3.Connection)

    def _tables(self, conn):
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

    def test_usage_tables_are_in_ops_and_training_tables_in_vor(self):
        ops = collector.open_ops(self.dir / "c")
        vor = collector.open_vor(self.dir / "c")
        self.addCleanup(ops.close)
        self.addCleanup(vor.close)
        self.assertEqual(
            self._tables(ops),
            {"patches", "health", "sessions", "heimdall", "ingest_log", "project_machines", "consents"},
        )
        self.assertEqual(self._tables(vor), {"interactions", "outcomes"})

    def test_interactions_has_project_not_machine(self):
        conn = collector.open_vor(self.dir / "d")
        self.addCleanup(conn.close)
        cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(interactions)")
        }
        self.assertIn("project", cols)
        self.assertNotIn("machine", cols)
        # The asymmetry is deliberate: identity contributes nothing to
        # a fine-tuning pair, while `project` is kept solely as a
        # delete handle.  A test allowing `machine` here would hide a
        # design regression.

    def test_ingest_rows_returns_counts_and_ignores_duplicates(self):
        conn = collector.open_ops(self.dir / "e")
        self.addCleanup(conn.close)
        rows = [
            {
                "id": "p1",
                "ts": "t",
                "op": "fix_symbol",
                "fitxer": "a.py",
                "estat": "ok",
            }
        ]
        s = collector.ingest_rows(conn, "patches", rows, "m1")
        accepted, ignored = s["accepted"], s["ignored"]
        self.assertEqual((accepted, ignored), (1, 0))
        s = collector.ingest_rows(conn, "patches", rows, "m1")
        accepted, ignored = s["accepted"], s["ignored"]
        self.assertEqual((accepted, ignored), (0, 1))
        # This is what makes sync safe to re-run and safe to crash
        # mid-push.

    def test_unknown_key_is_dropped_not_rejected(self):
        conn = collector.open_ops(self.dir / "f")
        self.addCleanup(conn.close)
        rows = [
            {
                "id": "p2",
                "ts": "t",
                "op": "fix_symbol",
                "fitxer": "a.py",
                "estat": "ok",
                "column_from_the_future": 1,
            }
        ]
        s = collector.ingest_rows(conn, "patches", rows, "m1")
        accepted, ignored = s["accepted"], s["ignored"]
        self.assertEqual((accepted, ignored), (1, 0))
        # A fleet runs mixed versions; a new column on one worker must
        # not break ingestion from older ones.

    def test_machine_argument_overrides_row_machine(self):
        conn = collector.open_ops(self.dir / "g")
        self.addCleanup(conn.close)
        rows = [
            {
                "id": "p3",
                "ts": "t",
                "op": "fix_symbol",
                "fitxer": "a.py",
                "estat": "ok",
                "machine": "IMPERSONATED",
            }
        ]
        s = collector.ingest_rows(conn, "patches", rows, "m1")
        accepted, ignored = s["accepted"], s["ignored"]
        self.assertEqual((accepted, ignored), (1, 0))
        row = conn.execute(
            "SELECT machine FROM patches WHERE id='p3'"
        ).fetchone()
        self.assertEqual(row[0], "m1")


class SchemaMirrorTest(unittest.TestCase):
    """Regression test for a real and serious bug: the collector's
    `patches`, `health` and `sessions` tables were written with entirely
    invented column names — `patch_id`, `created_at`, `cost`,
    `duration_ms`, `checked_at`, `latency_ms`, `turns` among them — that
    exist nowhere in the project. Because `ingest_rows` deliberately
    drops keys the destination lacks, every pushed row silently lost
    almost every field while the collector reported `accepted` and every
    HTTP test passed. Nothing caught it.

    The expectation is DERIVED at runtime from the real schemas, never
    from a hand-written list of column names, because such a list would
    drift out of step exactly as the collector did — a test that
    restates the bug cannot catch it.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _local_columns(self):
        from pathlib import Path
        from mcp_bifrost.log import PatchLog

        log = PatchLog(Path(self.tmp.name) / "local.db")
        try:
            conn = log.conn
            return {
                table: {
                    row[1]
                    for row in conn.execute(
                        f"PRAGMA table_info({table})"
                    )
                }
                for table in ("patches", "health", "sessions", "heimdall")
            }
        finally:
            log.close()

    def _central_columns(self):
        store = Path(self.tmp.name) / "central"
        out = {}
        for opener, tables in ((collector.open_ops, ("patches", "health", "sessions", "heimdall")),
                               (collector.open_vor, ("interactions", "outcomes"))):
            conn = opener(store)
            self.addCleanup(conn.close)
            for table in tables:
                out[table] = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        return out

    def test_collector_mirrors_every_local_column(self):
        local = self._local_columns()
        central = self._central_columns()
        for table in ("patches", "health", "sessions", "heimdall"):
            self.assertEqual(
                set(),
                local[table] - central[table],
                f"{table} missing columns in central store",
            )
            # A missing column is not a schema difference but silent
            # data loss that still reports success.

    def test_interactions_mirrors_vor(self):
        from pathlib import Path
        import mcp_bifrost.vor as vor

        original_db_path = vor.DB_PATH
        vor.DB_PATH = Path(self.tmp.name) / "vor.db"
        self.addCleanup(setattr, vor, "DB_PATH", original_db_path)

        conn = vor._connect()
        try:
            vor_cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(interactions)")
            }
        finally:
            conn.close()

        central = self._central_columns()
        for col in vor_cols - {"id"}:
            self.assertIn(col, central["interactions"])
        # `id` is excluded deliberately, because the collector replaces
        # the origin's row id with a content hash.

    def test_interactions_has_no_machine_column(self):
        central = self._central_columns()
        self.assertNotIn("machine", central["interactions"])
        for table in ("patches", "health", "sessions"):
            self.assertIn("machine", central[table])
        # The asymmetry is the deliberate decision — identity
        # contributes nothing to a fine-tuning pair — so a test
        # tolerating `machine` there would hide its reversal.



class RefusalTest(_StoreTestBase):
    def test_no_registered_token_returns_2_and_says_how_to_register_one(self):
        # On loopback too: there is no token-less mode any more.
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = collector.main(["--port", "0", "--store", str(self.dir / "c")])
        self.assertEqual(rc, 2)
        text = err.getvalue()
        self.assertIn("add-machine", text)
        self.assertNotIn("--token-env", text)
        # This is the one failure the program is loud about, because
        # an open collector looks identical to a closed one until
        # someone finds it.
        # Be honest: this asserts the message, not the bind.

    def test_the_shared_token_flag_is_gone(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            collector.main(["--token-env", "X", "--store", str(self.dir / "c")])


class _HttpTestBase(_StoreTestBase):
    def setUp(self):
        super().setUp()
        self._saved_store_path = collector._Handler.store_path
        self._saved_max_body = collector._Handler.max_body
        self._saved_tokens_path = collector._Handler.tokens_path
        self._saved_timeout = collector._Handler.timeout
        self.addCleanup(self._restore_handler_attrs)

    def _restore_handler_attrs(self):
        collector._Handler.store_path = self._saved_store_path
        collector._Handler.max_body = self._saved_max_body
        collector._Handler.tokens_path = self._saved_tokens_path
        collector._Handler.timeout = self._saved_timeout

    def _start_server(self, token, store_path, max_body=None,
                      tokens_path=None, timeout=None):
        """Serve `store_path`. A `token` given here is registered as a machine
        token of the machine "m-A"; otherwise `tokens_path` must name a file."""
        if token is not None:
            tokens_path = Path(store_path) / "tokens.json"
            tokens_path.parent.mkdir(parents=True, exist_ok=True)
            tokens_path.write_text(json.dumps({hashlib.sha256(token.encode()).hexdigest():
                                               {"name": "m-A", "role": "machine"}}))
        collector._Handler.store_path = str(store_path)
        collector._Handler.tokens_path = tokens_path
        if max_body is not None:
            collector._Handler.max_body = max_body
        if timeout is not None:
            collector._Handler.timeout = timeout
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), collector._Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _shutdown():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_shutdown)
        return port

    def _post(self, port, path, body, token=None):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            # error responses are JSON ({"error": ...}); None if a body is not JSON
            raw = e.read()
            try:
                return e.code, json.loads(raw.decode("utf-8"))
            except ValueError:
                return e.code, None

    def _get(self, port, path):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")


class IngestTest(_HttpTestBase):
    def setUp(self):
        super().setUp()
        self.port = self._start_server(
            "t0ken", self.dir / "ingest.db"
        )

    def _payload(self):
        return {
            "machine": "m-A",
            "patches": [
                {
                    "id": "p1",
                    "ts": "t1",
                    "op": "fix_symbol",
                    "fitxer": "a.py",
                    "estat": "ok",
                }
            ],
            "health": [
                {"id": "h1", "ts": "t1", "entity": "e1", "state": "ok"}
            ],
            "sessions": [
                {"id": "s1", "ts": "t1", "project": "proj"}
            ],
        }

    def test_post_ingest_accepts_and_counts(self):
        status, body = self._post(self.port, "/ingest", self._payload(), "t0ken")
        self.assertEqual(status, 200)
        self.assertEqual(
            body,
            {"patches": {"accepted": 1, "ignored": 0},
             "health": {"accepted": 1, "ignored": 0},
             "sessions": {"accepted": 1, "ignored": 0}},
        )

    def test_second_post_ignores_everything(self):
        self._post(self.port, "/ingest", self._payload(), "t0ken")
        status, body = self._post(self.port, "/ingest", self._payload(), "t0ken")
        self.assertEqual(status, 200)
        # Idempotency is what makes sync safe to re-run and safe to crash mid-push.
        self.assertEqual(
            body,
            {
                "patches": {"accepted": 0, "ignored": 1},
                "health": {"accepted": 0, "ignored": 1},
                "sessions": {"accepted": 0, "ignored": 1},
            },
        )

    def test_wrong_token_returns_401(self):
        status, _ = self._post(self.port, "/ingest", self._payload(), "wrong")
        self.assertEqual(status, 401)

    def test_no_authorization_header_returns_401(self):
        status, _ = self._post(self.port, "/ingest", self._payload())
        self.assertEqual(status, 401)

    def test_unknown_path_returns_404(self):
        status, _ = self._post(self.port, "/other", self._payload(), "t0ken")
        self.assertEqual(status, 404)

    def test_get_ingest_does_not_return_200(self):
        status, _ = self._get(self.port, "/ingest")
        self.assertNotEqual(status, 200)


class MaxBodyTest(_HttpTestBase):
    def setUp(self):
        super().setUp()
        self.port = self._start_server(
            "t0ken", self.dir / "maxbody.db", max_body=512
        )

    def test_large_body_returns_413(self):
        big_payload = {
            "machine": "m",
            "patches": [
                {
                    "id": f"p{i}",
                    "ts": "t",
                    "op": "fix_symbol",
                    "fitxer": "a.py",
                    "estat": "ok",
                }
                for i in range(100)
            ],
            "health": [],
            "sessions": [],
        }
        status, _ = self._post(self.port, "/ingest", big_payload, "t0ken")
        self.assertEqual(status, 413)


if __name__ == "__main__":
    unittest.main()
