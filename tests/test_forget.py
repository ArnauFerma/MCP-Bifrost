"""
Deleting a project's data: the collector's `delete_project`, the admin
`delete-project` confirmation, `POST /forget`, and the client's `vor forget`.

Same standing rule as the other collector tests: every test must be able to
fail, and every HTTP test talks to a real server on an ephemeral loopback port.
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

from mcp_bifrost import collector, identity, sync, vor, vorcli
from tests import test_collector_central as _cc
from tests import test_sync as _ts
from tests import test_vor_consent as tvc
from tests.test_collector_hardening import _cli, _row_count


def _outcome(eid, uid, kind="verify"):
    return {"eid": eid, "uid": uid, "ts": _cc.NOW, "kind": kind, "data": "{}"}


class _Seeded(_cc._CentralBase):
    def seed(self, token=None):
        self.ingest({
            "patches": [_cc._patch("a1", "projA"), _cc._patch("b1", "projB")],
            "sessions": [{"id": "s1", "project": "projA"}],
            "consents": [_cc._consent("projA"), _cc._consent("projB")],
            "interactions": [_cc._interaction("ia", "projA"), _cc._interaction("ib", "projB")],
            "outcomes": [_outcome("e1", "ia"), _outcome("e2", "ia", "gate"), _outcome("e3", "ib")],
        }, token or self.alpha)

    def forget(self, project, token=None, body=None):
        return self._post(self.port, "/forget", body if body is not None else {"project": project},
                          token or self.alpha)


class DeleteProjectTest(_Seeded):
    def test_it_deletes_the_projects_outcomes_too_and_returns_counts(self):
        self.seed()
        counts = collector.delete_project(self.store, "projA")
        self.assertEqual(1, counts["patches"])
        self.assertEqual(1, counts["sessions"])
        self.assertEqual(1, counts["interactions"])
        self.assertEqual(2, counts["outcomes"])
        self.assertEqual([("e3",)], self.rows("outcomes", "eid"))
        self.assertEqual([("ib",)], self.rows("interactions", "uid"))

    def test_the_consent_record_of_a_forgotten_project_goes_with_it(self):
        self.seed()
        counts = collector.delete_project(self.store, "projA")
        self.assertEqual(1, counts["consents"])
        self.assertEqual([("projB",)], self.rows("consents", "project"))

    def test_an_admin_delete_leaves_no_outcomes_behind(self):
        self.seed()
        rc, _, _ = _cli("delete-project", "projA", "--yes", "--store", self.store)
        self.assertEqual(0, rc)
        self.assertEqual(1, _row_count(self.store, "outcomes"))


class AdminConfirmTest(_Seeded):
    def _tty(self, answer):
        fake = io.StringIO("")
        fake.isatty = lambda: True
        return mock.patch.object(sys, "stdin", fake), mock.patch("builtins.input", return_value=answer)

    def test_without_a_terminal_and_without_yes_it_prints_counts_and_refuses(self):
        self.seed()
        rc, out, err = _cli("delete-project", "projA", "--store", self.store)
        self.assertEqual(2, rc)
        self.assertRegex(out, r"patches\D+1\b")
        self.assertRegex(out, r"outcomes\D+2\b")
        self.assertIn("--yes", err)
        self.assertEqual(2, _row_count(self.store, "patches"))

    def test_on_a_terminal_it_asks_and_only_y_deletes(self):
        self.seed()
        s, i = self._tty("n")
        with s, i as ask:
            rc, out, _ = _cli("delete-project", "projA", "--store", self.store)
        self.assertNotEqual(0, rc)
        self.assertIn("[y/N]", ask.call_args[0][0])
        self.assertEqual(2, _row_count(self.store, "patches"))
        s, i = self._tty("y")
        with s, i:
            rc, out, _ = _cli("delete-project", "projA", "--store", self.store)
        self.assertEqual(0, rc)
        self.assertEqual(1, _row_count(self.store, "patches"))


class ForgetRouteTest(_Seeded):
    def test_a_machine_forgets_a_project_it_sent_and_gets_the_counts(self):
        self.seed()
        status, body = self.forget("projA")
        self.assertEqual(200, status, body)
        self.assertEqual(1, body["patches"])
        self.assertEqual(2, body["outcomes"])
        self.assertEqual(1, body["interactions"])
        self.assertEqual([("ib",)], self.rows("interactions", "uid"))
        self.assertEqual([("b1",)], self.rows("patches", "id"))
        self.assertIn(("alpha", "forget"), self.rows("ingest_log", "machine, table_name"))

    def test_a_machine_that_never_sent_the_project_gets_403_and_nothing_changes(self):
        self.seed()
        status, body = self.forget("projA", self.beta)
        self.assertEqual(403, status)
        self.assertEqual(2, _row_count(self.store, "patches"))
        self.assertEqual(3, _row_count(self.store, "outcomes"))

    def test_a_viewer_token_gets_403(self):
        self.seed()
        self.assertEqual(403, self.forget("projA", self.viewer)[0])
        self.assertEqual(2, _row_count(self.store, "patches"))

    def test_a_bad_token_is_401_and_a_bad_body_is_400(self):
        self.seed()
        self.assertEqual(401, self.forget("projA", "nope")[0])
        self.assertEqual(400, self.forget(None, body={"nope": 1})[0])
        self.assertEqual(400, self.forget(None, body={"project": ""})[0])
        self.assertEqual(400, self.forget(None, body={"project": 3})[0])

    def test_the_body_limit_is_the_one_of_ingest(self):
        self.seed()
        collector._Handler.max_body = 5
        self.assertEqual(413, self.forget("projA")[0])
        self.assertEqual(2, _row_count(self.store, "patches"))

    def test_a_link_comes_from_any_table_a_training_only_push_included(self):
        self.ingest({"interactions": [_cc._interaction("ix", "projC")]})
        status, body = self.forget("projC")
        self.assertEqual(200, status, body)
        self.assertEqual(1, body["interactions"])

    def test_the_link_is_backfilled_from_rows_an_older_store_already_holds(self):
        old = self.dir / "old"
        old.mkdir()
        conn = sqlite3.connect(old / "ops.db")
        conn.executescript("""
            CREATE TABLE patches (machine TEXT NOT NULL, id TEXT, project TEXT, UNIQUE(machine, id));
            CREATE TABLE health (machine TEXT NOT NULL, id TEXT, session TEXT, project TEXT);
            INSERT INTO patches VALUES ('alpha', 'p1', 'projOld');
            INSERT INTO health VALUES ('beta', 'h1', 's', 'projOld');
        """)
        conn.commit()
        conn.close()
        ops = collector.open_ops(old)
        collector.open_ops(old).close()  # idempotent: a second open adds nothing
        links = ops.execute("SELECT project, machine FROM project_machines ORDER BY machine").fetchall()
        ops.close()
        self.assertEqual([("projOld", "alpha"), ("projOld", "beta")], links)

    def test_forgetting_removes_the_link_so_a_second_forget_is_403(self):
        self.seed()
        self.assertEqual(200, self.forget("projA")[0])
        self.assertEqual(403, self.forget("projA")[0])

    def test_get_forget_is_not_a_route(self):
        self.assertEqual(405, self.get("/forget", self.bearer(self.alpha))[0])


class ForgetClientBase(tvc.Base):
    def setUp(self):
        super().setUp()
        self.fake = _ts.FakeCollector()
        self.addCleanup(self.fake.close)
        self.token = self.tmp / "central.token"
        self.token.write_text("s3cret\n")

    def go_central(self):
        self.cfg_path.write_text(
            f'[vor]\nstore = "central"\n[central]\nurl = "{self.fake.url}"\n'
            f'token_file = "{self.token}"\n')

    def record(self):
        self.enable("y")
        for _ in range(2):
            rid = vor.record_interaction(
                lang="python", op="fix_symbol", mode="transform", system_prompt="s",
                payload={"src": "x"}, response="r", model="m", tokens_in=1,
                tokens_out=1, ms=1, project=identity.project_id(self.project))
        vor.update_outcome(rid, gate_outcome="ok", porta=None)

    def forget(self, typed="y", tty=True, local=False):
        lines, prompts = [], []

        def ask(prompt):
            prompts.append(prompt)
            return typed
        rc = vorcli.forget(self.project, local_only=local, input_fn=ask,
                           is_tty=lambda: tty, out=lambda s="": lines.append(s))
        return rc, "\n".join(lines), prompts

    @property
    def db(self):
        return vor.db_path(self.project)

    def forget_requests(self):
        return [q for q in self.fake.requests if q["path"] == "/forget"]


class ForgetClientTest(ForgetClientBase):
    def test_it_is_in_the_help_and_the_command_list(self):
        self.assertIn("vor forget", vorcli.HELP)
        self.assertIn("forget", vorcli._COMMANDS)

    def test_it_refuses_without_a_terminal_and_deletes_nothing(self):
        self.record()
        rc, out, _ = self.forget(tty=False)
        self.assertEqual(3, rc)
        self.assertIn("interactive terminal", out)
        self.assertTrue(self.db.is_file())
        self.assertTrue(self.consent_file.is_file())

    def test_the_real_entry_point_refuses_when_stdin_is_not_a_terminal(self):
        self.record()
        with redirect_stdout(io.StringIO()):
            rc = vorcli.main(["forget", "--project", str(self.project)])
        self.assertEqual(3, rc)
        self.assertTrue(self.db.is_file())

    def test_any_answer_but_yes_deletes_nothing(self):
        self.record()
        for typed in ("", "n", "no", "my-project"):
            rc, _, _ = self.forget(typed)
            self.assertEqual(1, rc, typed)
        self.assertTrue(self.db.is_file())
        self.assertTrue(self.consent_file.is_file())

    def test_a_local_store_says_what_goes_deletes_local_files_and_keeps_history_db(self):
        self.record()
        history = self.project / ".bifrost" / "history.db"
        history.write_bytes(b"undo log")
        Path = type(self.db)
        for suffix in ("-wal", "-shm"):
            Path(str(self.db) + suffix).write_bytes(b"x")
        rc, out, prompts = self.forget()
        self.assertEqual(0, rc, out)
        self.assertIn(f"ALL Vör entries of project {identity.project_id(self.project)}", out)
        self.assertIn("2 interactions, 1 outcomes", out)
        self.assertIn(str(self.db), out)
        self.assertIn("This cannot be undone", out)
        self.assertIn("history.db", out)
        self.assertNotIn("central server", out)
        self.assertEqual(["Delete? [y/N] "], prompts)
        self.assertFalse(self.db.exists())
        self.assertFalse(Path(str(self.db) + "-wal").exists())
        self.assertFalse(Path(str(self.db) + "-shm").exists())
        self.assertFalse(self.consent_file.exists())
        self.assertFalse(vor.is_active())
        self.assertEqual(b"undo log", history.read_bytes())
        self.assertEqual([], self.fake.requests)

    def test_a_central_store_asks_the_server_first_then_deletes_local(self):
        self.go_central()
        self.record()
        rc, out, _ = self.forget()
        self.assertEqual(0, rc, out)
        (req,) = self.forget_requests()
        self.assertEqual("Bearer s3cret", req["auth"])
        self.assertEqual({"project": identity.project_id(self.project)}, req["body"])
        self.assertIn(f"on the central server {self.fake.url}: every row of this project", out)
        self.assertFalse(self.db.exists())
        self.assertFalse(self.consent_file.exists())

    def test_if_the_server_fails_nothing_is_deleted_locally(self):
        self.go_central()
        self.record()
        self.fake.statuses = [500]
        rc, out, _ = self.forget()
        self.assertEqual(1, rc)
        self.assertIn("vor forget --local", out)
        self.assertIn("nothing was deleted", out.lower())
        self.assertTrue(self.db.is_file())
        self.assertTrue(self.consent_file.is_file())

    def test_a_server_403_is_a_failure_too_and_keeps_the_local_data(self):
        self.go_central()
        self.record()
        self.fake.statuses = [403]
        rc, out, _ = self.forget()
        self.assertEqual(1, rc)
        self.assertIn("403", out)
        self.assertTrue(self.db.is_file())

    def test_a_missing_token_is_a_failure_that_deletes_nothing(self):
        self.go_central()
        self.token.unlink()
        self.record()
        rc, out, _ = self.forget()
        self.assertEqual(1, rc)
        self.assertEqual([], self.fake.requests)
        self.assertTrue(self.db.is_file())

    def test_a_redirect_from_the_server_is_not_followed(self):
        target = _ts.FakeCollector()
        self.addCleanup(target.close)
        self.go_central()
        self.record()
        self.fake.statuses = [302]
        self.fake.location = target.url + "/forget"
        rc, out, _ = self.forget()
        self.assertEqual(1, rc)
        self.assertEqual([], target.requests)
        self.assertTrue(self.db.is_file())

    def test_local_only_never_contacts_the_server_and_says_what_stays(self):
        self.go_central()
        self.record()
        rc, out, _ = self.forget(local=True)
        self.assertEqual(0, rc, out)
        self.assertEqual([], self.fake.requests)
        self.assertIn(f"the central server {self.fake.url} is not touched", out)
        self.assertIn("rows already on the server stay there", out.lower())
        self.assertFalse(self.db.exists())
        self.assertFalse(self.consent_file.exists())


if __name__ == "__main__":
    unittest.main()
