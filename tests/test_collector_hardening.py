"""
Hardening tests for mcp_bifrost/collector.py: malformed requests, machine
identity from the token, file modes, schema migration, unknown tables and
the local admin commands.

Same rule as test_collector.py: every test must be able to fail, and none
may hang -- raw sockets all carry a timeout.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import socket
import sqlite3
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost import collector  # noqa: E402
from tests import test_collector as _tc  # noqa: E402  (module, so its tests are not re-collected here)


def _cli(*argv) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = collector.main([str(a) for a in argv])
    return rc, out.getvalue(), err.getvalue()


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _db_of(store, table) -> Path:
    """The database file inside a store directory that holds `table`."""
    which = collector.TABLE_DB.get(table, "ops")  # ingest_log is in ops
    return Path(store) / (collector.OPS_DB if which == "ops" else collector.VOR_DB)


def _row_count(store, table, where="1=1", args=()):
    db = _db_of(store, table)
    if not db.exists():
        return 0  # a rejected request never even opened the store
    conn = sqlite3.connect(db)
    try:
        return conn.execute(f"SELECT count(*) FROM {table} WHERE {where}", args).fetchone()[0]
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def _good_payload(machine="m-A"):
    p = {"patches": [{"id": "p1", "ts": "t", "op": "fix_symbol", "fitxer": "a.py", "estat": "ok"}]}
    if machine is not None:
        p["machine"] = machine
    return p


class _RawBase(_tc._HttpTestBase):
    def _raw(self, port, data: bytes, timeout=3.0, wait_close=True):
        """Send raw bytes, return (status, headers-text, parsed-json-or-None)."""
        s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        try:
            s.sendall(data)
            buf = b""
            try:
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    if b"\r\n\r\n" in buf:
                        head, _, body = buf.partition(b"\r\n\r\n")
                        m = re.search(rb"(?i)content-length:\s*(\d+)", head)
                        if m and len(body) >= int(m.group(1)):
                            break
            except socket.timeout:
                self.fail("server did not answer in time (hung?)")
            except ConnectionError:
                pass
        finally:
            s.close()
        if not buf:
            self.fail("connection dropped with no response")
        head, _, body = buf.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        return status, head.decode("latin-1"), parsed

    def _post_raw(self, port, headers: list[bytes], body: bytes = b"", **kw):
        req = b"POST /ingest HTTP/1.0\r\n" + b"".join(h + b"\r\n" for h in headers) + b"\r\n" + body
        return self._raw(port, req, **kw)

    def _assert_still_serving(self, port, token="t0ken"):
        status, body = self._post(port, "/ingest", {"machine": "m-A", "sessions": []}, token)
        self.assertEqual(status, 200)


class MalformedRequestTest(_RawBase):
    def setUp(self):
        super().setUp()
        self.db = self.dir / "m.db"
        self.port = self._start_server("t0ken", self.db, max_body=4096)

    def _auth(self):
        return b"Authorization: Bearer t0ken"

    def test_non_ascii_authorization_is_401_not_a_dropped_connection(self):
        status, _, body = self._post_raw(
            self.port, [b"Authorization: Bearer caf\xc3\xa9\xff", b"Content-Length: 0"])
        self.assertEqual(status, 401)
        self.assertIn("error", body)
        self._assert_still_serving(self.port)

    def test_authorization_without_bearer_is_401(self):
        status, _, body = self._post_raw(self.port, [b"Authorization: t0ken", b"Content-Length: 0"])
        self.assertEqual(status, 401)
        self.assertIn("error", body)

    def test_nested_row_value_is_400_naming_the_field(self):
        for bad in ({"x": 1}, [1, 2]):
            payload = {"machine": "m-A", "patches": [{"id": "p1", "op": bad}]}
            status, body = self._post(self.port, "/ingest", payload, "t0ken")
            self.assertEqual(status, 400, bad)
            self.assertIn("op", body["error"])
            self.assertIn("patches", body["error"])
        self.assertEqual(_row_count(self.db, "patches"), 0)
        self._assert_still_serving(self.port)

    def test_one_bad_row_rejects_the_whole_request_without_partial_write(self):
        payload = {"machine": "m-A",
                   "sessions": [{"id": "s1"}],
                   "patches": [{"id": "p1", "op": "ok"}, {"id": "p2", "op": {"nested": 1}}]}
        status, _ = self._post(self.port, "/ingest", payload, "t0ken")
        self.assertEqual(status, 400)
        self.assertEqual(_row_count(self.db, "sessions"), 0)
        self.assertEqual(_row_count(self.db, "patches"), 0)

    def test_integer_too_large_for_sqlite_is_400(self):
        status, body = self._post(
            self.port, "/ingest", {"machine": "m-A", "patches": [{"id": "p", "ms": 2 ** 70}]}, "t0ken")
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_negative_content_length_is_400_without_hanging(self):
        status, _, body = self._post_raw(self.port, [self._auth(), b"Content-Length: -1"])
        self.assertEqual(status, 400)
        self.assertIn("Content-Length", body["error"])
        self._assert_still_serving(self.port)

    def test_non_numeric_content_length_is_400(self):
        status, _, body = self._post_raw(self.port, [self._auth(), b"Content-Length: abc"])
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_missing_content_length_is_411(self):
        status, _, body = self._post_raw(self.port, [self._auth()], b'{"machine": "m-A"}')
        self.assertEqual(status, 411)
        self.assertIn("error", body)

    def test_oversized_declared_length_is_413_without_reading_the_body(self):
        # No body is ever sent: a server that tried to read it would hang
        # until the socket timeout and fail this test.
        status, _, body = self._post_raw(self.port, [self._auth(), b"Content-Length: 1000000000"])
        self.assertEqual(status, 413)
        self.assertIn("error", body)
        self._assert_still_serving(self.port)

    def test_invalid_utf8_and_invalid_json_are_400(self):
        for raw in (b"\xff\xfe\x00", b"{not json", b"[1,2]", b"[" * 3000):
            status, _, body = self._post_raw(
                self.port, [self._auth(), f"Content-Length: {len(raw)}".encode()], raw)
            self.assertEqual(status, 400, raw[:10])
            self.assertIn("error", body)
        self._assert_still_serving(self.port)

    def test_error_responses_are_json(self):
        status, head, body = self._post_raw(self.port, [b"Authorization: Bearer nope", b"Content-Length: 0"])
        self.assertEqual(status, 401)
        self.assertIn("application/json", head.lower())
        self.assertIsInstance(body["error"], str)
        status, head, body = self._raw(self.port, b"GET /ingest HTTP/1.0\r\n\r\n")
        self.assertEqual(status, 405)
        self.assertIsInstance(body["error"], str)
        status, head, body = self._post_raw(self.port, [self._auth(), b"Content-Length: 0"])
        self.assertEqual(status, 400)  # empty body is not JSON
        self.assertIsInstance(body["error"], str)

    def test_unknown_table_is_400_naming_it_and_stores_nothing(self):
        payload = {"machine": "m-A", "bogus_table": [{"id": "i1", "project": "p"}],
                   "sessions": [{"id": "s1"}]}
        status, body = self._post(self.port, "/ingest", payload, "t0ken")
        self.assertEqual(status, 400)
        self.assertIn("bogus_table", body["error"])
        self.assertEqual(_row_count(self.db, "sessions"), 0)

    def test_arbitrary_unknown_key_is_400(self):
        status, body = self._post(self.port, "/ingest", {"machine": "m-A", "wat": []}, "t0ken")
        self.assertEqual(status, 400)
        self.assertIn("wat", body["error"])


class TimeoutTest(_RawBase):
    def test_stalled_upload_is_dropped_and_the_server_keeps_serving(self):
        port = self._start_server("t0ken", self.dir / "t.db", timeout=0.5)
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            s.sendall(b"POST /ingest HTTP/1.0\r\nAuthorization: Bearer t0ken\r\n"
                      b"Content-Length: 100\r\n\r\n0123456789")
            t0 = time.monotonic()
            try:
                data = s.recv(65536)  # server must close (b"") or answer 408 on its own
            except socket.timeout:
                self.fail("a stalled client held the handler: no timeout on the socket")
            self.assertLess(time.monotonic() - t0, 4)
            if data:
                self.assertIn(b" 408 ", data.split(b"\r\n", 1)[0])
        finally:
            s.close()
        self._assert_still_serving(port)

    def test_default_timeout_is_set(self):
        self.assertIsNotNone(collector._Handler.timeout)
        self.assertGreater(collector._Handler.timeout, 0)


class MachineIdentityTest(_RawBase):
    def setUp(self):
        super().setUp()
        self.db = self.dir / "central.db"
        self.tokens = self.db / "tokens.json"
        rc, out, _ = _cli("add-machine", "alpha", "--store", self.db)
        self.assertEqual(rc, 0)
        self.alpha = out.strip()
        rc, out, _ = _cli("add-machine", "beta", "--store", self.db)
        self.beta = out.strip()
        self.port = self._start_server(None, self.db, tokens_path=self.tokens)

    def test_add_machine_prints_token_once_and_stores_only_its_hash(self):
        self.assertGreaterEqual(len(self.alpha), 40)
        raw = self.tokens.read_text()
        self.assertNotIn(self.alpha, raw)
        mapping = json.loads(raw)
        self.assertEqual(mapping[hashlib.sha256(self.alpha.encode()).hexdigest()],
                         {"name": "alpha", "role": "machine"})
        self.assertEqual(sorted(v["name"] for v in mapping.values()), ["alpha", "beta"])
        self.assertEqual(_mode(self.tokens), 0o600)
        self.assertNotEqual(self.alpha, self.beta)

    def test_machine_comes_from_the_token_when_body_has_none(self):
        status, _ = self._post(self.port, "/ingest", _good_payload(machine=None), self.alpha)
        self.assertEqual(status, 200)
        conn = sqlite3.connect(self.db / "ops.db")
        self.assertEqual(conn.execute("SELECT machine FROM patches").fetchall(), [("alpha",)])
        conn.close()

    def test_two_tokens_write_as_two_machines_with_the_same_row_id(self):
        self._post(self.port, "/ingest", _good_payload(machine=None), self.alpha)
        status, body = self._post(self.port, "/ingest", _good_payload(machine=None), self.beta)
        self.assertEqual(body["patches"], {"accepted": 1, "ignored": 0})
        self.assertEqual(_row_count(self.db, "patches", "machine='beta'"), 1)

    def test_body_machine_matching_the_token_is_accepted(self):
        status, _ = self._post(self.port, "/ingest", _good_payload("alpha"), self.alpha)
        self.assertEqual(status, 200)

    def test_body_machine_disagreeing_with_the_token_is_400(self):
        status, body = self._post(self.port, "/ingest", _good_payload("beta"), self.alpha)
        self.assertEqual(status, 400)
        self.assertIn("machine", body["error"])
        self.assertEqual(_row_count(self.db, "patches"), 0)

    def test_row_level_machine_disagreeing_is_400(self):
        p = _good_payload(machine=None)
        p["patches"][0]["machine"] = "beta"
        status, _ = self._post(self.port, "/ingest", p, self.alpha)
        self.assertEqual(status, 400)
        self.assertEqual(_row_count(self.db, "patches"), 0)

    def test_unknown_token_and_missing_token_are_401(self):
        self.assertEqual(self._post(self.port, "/ingest", _good_payload("alpha"), "nope")[0], 401)
        self.assertEqual(self._post(self.port, "/ingest", _good_payload("alpha"))[0], 401)

    def test_hash_of_a_token_is_not_a_token(self):
        h = hashlib.sha256(self.alpha.encode()).hexdigest()
        self.assertEqual(self._post(self.port, "/ingest", _good_payload("alpha"), h)[0], 401)

    def test_revoked_machine_is_refused_while_the_server_runs(self):
        self.assertEqual(self._post(self.port, "/ingest", _good_payload(None), self.alpha)[0], 200)
        rc, _, _ = _cli("revoke-machine", "alpha", "--store", self.db)
        self.assertEqual(rc, 0)
        self.assertEqual(self._post(self.port, "/ingest", _good_payload(None), self.alpha)[0], 401)
        self.assertEqual(self._post(self.port, "/ingest", _good_payload(None), self.beta)[0], 200)

    def test_revoke_unknown_machine_fails(self):
        rc, _, err = _cli("revoke-machine", "ghost", "--store", self.db)
        self.assertEqual(rc, 2)
        self.assertIn("ghost", err)

    def test_duplicate_add_machine_fails_and_keeps_the_old_token(self):
        rc, out, err = _cli("add-machine", "alpha", "--store", self.db)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertEqual(self._post(self.port, "/ingest", _good_payload(None), self.alpha)[0], 200)

    def test_list_machines_shows_names_never_tokens(self):
        rc, out, _ = _cli("list-machines", "--store", self.db)
        self.assertEqual(rc, 0)
        self.assertIn("alpha", out)
        self.assertIn("beta", out)
        self.assertNotIn(self.alpha, out)
        self.assertNotIn(hashlib.sha256(self.alpha.encode()).hexdigest(), out)

    def test_unreadable_tokens_file_fails_closed(self):
        self.tokens.write_text("{not json")
        status, body = self._post(self.port, "/ingest", _good_payload("alpha"), self.alpha)
        self.assertEqual(status, 500)
        self.assertIn("error", body)

    def test_bad_machine_name_is_rejected(self):
        rc, _, err = _cli("add-machine", "bad name/../x", "--store", self.db)
        self.assertEqual(rc, 2)


class StartupRefusalTest(_tc._StoreTestBase):
    def _serve(self, *extra):
        with mock.patch.object(collector.http.server, "ThreadingHTTPServer",
                               side_effect=RuntimeError("reached bind")):
            return _cli("--host", "0.0.0.0", "--port", "0",
                        "--store", self.dir / "c.db", *extra)

    def test_non_loopback_with_no_token_and_no_tokens_file_refuses(self):
        rc, _, err = self._serve()
        self.assertEqual(rc, 2)
        self.assertIn("add-machine", err)

    def test_non_loopback_with_empty_tokens_file_refuses(self):
        (self.dir / "c.db").mkdir()
        (self.dir / "c.db" / "tokens.json").write_text("{}")
        rc, _, _ = self._serve()
        self.assertEqual(rc, 2)

    def test_non_loopback_with_a_registered_machine_gets_as_far_as_binding(self):
        _cli("add-machine", "alpha", "--store", self.dir / "c.db")
        with self.assertRaises(RuntimeError):
            self._serve()


class FileModeTest(_tc._StoreTestBase):
    def setUp(self):
        super().setUp()
        old = os.umask(0)  # prove modes are set explicitly, not inherited
        self.addCleanup(os.umask, old)

    def test_store_is_0600_and_a_created_directory_is_0700(self):
        store = self.dir / "newdir" / "central"
        ops = collector.open_ops(store)
        collector.ingest_rows(ops, "sessions", [{"id": "s"}], "m")
        ops.close()
        vor = collector.open_vor(store)
        collector.ingest_rows(vor, "interactions", [{"uid": "u"}], "m")
        vor.close()
        self.assertEqual(_mode(store), 0o700)
        for name in ("ops.db", "vor.db"):
            self.assertEqual(_mode(store / name), 0o600, name)
            for side in ("-wal", "-shm"):
                p = Path(str(store / name) + side)
                if p.exists():
                    self.assertEqual(_mode(p), 0o600, name + side)

    def test_existing_directory_is_left_alone_and_a_loose_store_is_tightened(self):
        os.chmod(self.dir, 0o755)
        db = self.dir / "ops.db"
        db.touch()
        os.chmod(db, 0o644)
        collector.open_ops(self.dir).close()
        self.assertEqual(_mode(self.dir), 0o755)
        self.assertEqual(_mode(db), 0o600)

    def test_backup_is_0600_for_every_file(self):
        store = self.dir / "central"
        collector.open_ops(store).close()
        collector.open_vor(store).close()
        out = self.dir / "bk"
        self.assertEqual(_cli("backup", out, "--store", store)[0], 0)
        self.assertEqual(_mode(out), 0o700)
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["ops.db", "vor.db"])
        for p in out.iterdir():
            self.assertEqual(_mode(p), 0o600, p.name)


class MigrationTest(_tc._StoreTestBase):
    TABLES = ("patches", "health", "sessions", "heimdall")

    def _declared(self, name="fresh"):
        conn = collector.open_ops(self.dir / name)
        try:
            return {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")] for t in self.TABLES}
        finally:
            conn.close()

    def _make_old_store(self, path):
        """An ops.db an older version created: fewer columns, no heimdall table."""
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE patches (machine TEXT NOT NULL, id TEXT, ts TEXT, op TEXT,
                                  UNIQUE(machine, id));
            CREATE TABLE health (machine TEXT NOT NULL, id TEXT, session TEXT,
                                 UNIQUE(machine, session, id));
            CREATE TABLE sessions (machine TEXT NOT NULL, id TEXT, UNIQUE(machine, id));
            INSERT INTO patches (machine, id, ts, op) VALUES ('old', 'p0', 't0', 'fix');
        """)
        conn.commit()
        conn.close()

    def test_open_ops_adds_every_missing_column_and_keeps_old_rows(self):
        declared = self._declared()
        old = self.dir / "olddir" / "ops.db"
        self._make_old_store(old)
        collector.open_ops(old.parent).close()
        conn = sqlite3.connect(old)
        for table, cols in declared.items():
            have = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            self.assertEqual(sorted(have), sorted(cols), table)
        self.assertEqual(conn.execute("SELECT machine, id, ts, op FROM patches").fetchall(),
                         [("old", "p0", "t0", "fix")])
        conn.close()

    def test_a_migrated_store_accepts_a_new_column_instead_of_dropping_it(self):
        old = self.dir / "olddir" / "ops.db"
        self._make_old_store(old)
        conn = collector.open_ops(old.parent)
        stats = collector.ingest_rows(
            conn, "patches", [{"id": "p1", "prompt_ver": "v9", "entity": "deepseek"}], "m")
        conn.close()
        self.assertEqual(stats["accepted"], 1)
        conn = sqlite3.connect(old)
        self.assertEqual(conn.execute("SELECT prompt_ver, entity FROM patches WHERE id='p1'").fetchone(),
                         ("v9", "deepseek"))
        conn.close()

    def test_migration_is_idempotent(self):
        old = self.dir / "olddir" / "ops.db"
        self._make_old_store(old)
        collector.open_ops(old.parent).close()
        collector.open_ops(old.parent).close()  # second open must not try to ALTER again


class AdminCommandTest(_tc._StoreTestBase):
    def setUp(self):
        super().setUp()
        self.db = self.dir / "central"
        conn = collector.open_ops(self.db)
        collector.ingest_rows(conn, "patches", [
            {"id": "a1", "project": "projA"}, {"id": "a2", "project": "projA"},
            {"id": "b1", "project": "projB"}], "m")
        collector.ingest_rows(conn, "sessions", [
            {"id": "s1", "project": "projA"}, {"id": "s2", "project": "projB"}], "m")
        collector.ingest_rows(conn, "health", [{"id": "h1", "project": "projA"}], "m")
        collector.ingest_rows(conn, "heimdall", [{"id": "d1", "project": "projA"}], "m")
        conn.close()
        conn = collector.open_vor(self.db)
        collector.ingest_rows(conn, "interactions", [
            {"uid": "i1", "project": "projA"}, {"uid": "i2", "project": "projB"}], "m")
        conn.close()

    def test_delete_project_removes_only_that_project_everywhere_and_prints_counts(self):
        rc, out, _ = _cli("delete-project", "projA", "--yes", "--store", self.db)
        self.assertEqual(rc, 0)
        for table, n in (("patches", 2), ("sessions", 1), ("health", 1), ("heimdall", 1), ("interactions", 1)):
            self.assertRegex(out, rf"{table}\D+{n}\b")
            self.assertEqual(_row_count(self.db, table, "project='projA'"), 0, table)
        self.assertEqual(_row_count(self.db, "patches"), 1)
        self.assertEqual(_row_count(self.db, "sessions"), 1)
        self.assertEqual(_row_count(self.db, "interactions"), 1)

    def test_delete_project_with_no_rows_reports_zero_and_succeeds(self):
        rc, out, _ = _cli("delete-project", "nothing", "--yes", "--store", self.db)
        self.assertEqual(rc, 0)
        self.assertEqual(_row_count(self.db, "patches"), 3)

    def test_delete_project_does_not_create_a_missing_store(self):
        rc, _, err = _cli("delete-project", "x", "--store", self.dir / "absent.db")
        self.assertEqual(rc, 2)
        self.assertFalse((self.dir / "absent.db").exists())

    def test_backup_copies_every_row(self):
        out = self.dir / "sub-bk"
        rc, _, _ = _cli("backup", out, "--store", self.db)
        self.assertEqual(rc, 0)
        self.assertEqual(_row_count(out, "patches"), 3)
        self.assertEqual(_row_count(out, "interactions"), 2)

    def test_backup_refuses_to_overwrite(self):
        out = self.dir / "bk"
        out.mkdir()
        (out / "ops.db").write_text("precious")
        rc, _, err = _cli("backup", out, "--store", self.db)
        self.assertEqual(rc, 2)
        self.assertEqual((out / "ops.db").read_text(), "precious")


class PackagingTest(unittest.TestCase):
    def test_console_script_is_declared(self):
        text = (_REPO_ROOT / "pyproject.toml").read_text()
        self.assertRegex(text, r'(?m)^mcp-bifrost-collector\s*=\s*"mcp_bifrost\.collector:main"')


if __name__ == "__main__":
    unittest.main()
