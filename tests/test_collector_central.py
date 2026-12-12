"""
Tests for the central collector's two-database store, the full ingest
contract (upsert / insert-or-ignore / no machine on training rows), the
viewer role and the read-only usage summary.

Same standing rule as the other collector tests: every test must be able to
fail, and every HTTP test talks to a real server on an ephemeral loopback
port.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import sys
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost import collector  # noqa: E402
from tests import test_collector as _tc  # noqa: E402
from tests.test_collector_hardening import _cli, _db_of, _row_count  # noqa: E402

SENTINEL = "SENTINEL-source-code-that-must-never-leave-vor-db"
NOW = datetime.now(timezone.utc).isoformat()


def _patch(pid, project="projA", estat="ok", ts=NOW, entity="deepseek", **kw):
    return {"id": pid, "ts": ts, "op": "fix_symbol", "fitxer": "a.py", "estat": estat,
            "project": project, "entity": entity, "tin": 10, "tout": 5, **kw}


def _interaction(uid, project="projA", **kw):
    return {"id": 7, "uid": uid, "project": project, "ts": NOW, "system_prompt": "sys",
            "payload": SENTINEL + " payload", "response": SENTINEL + " response",
            "model": "m", "gate_outcome": "ok", **kw}


def _consent(project="projA", text="You agree to everything.", agreed_at="2026-05-01T10:00:00Z", **kw):
    return {"project": project, "agreed_at": agreed_at,
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "text": text,
            "store": "central", "central_url": "http://c:1", "os_user": "arnau", **kw}


class _CentralBase(_tc._HttpTestBase):
    def setUp(self):
        super().setUp()
        self.store = self.dir / "store"
        self.alpha = self._token("add-machine", "alpha")
        self.beta = self._token("add-machine", "beta")
        self.viewer = self._token("add-viewer", "arnau")
        self.port = self._start_server(None, self.store, tokens_path=self.store / "tokens.json")

    def _token(self, cmd, name):
        rc, out, _ = _cli(cmd, name, "--store", self.store)
        self.assertEqual(rc, 0)
        return out.strip()

    # The collector refuses training rows of a project with no consent record.
    # Most tests are about something else, so by default the projects of their
    # interactions get a consent in a request of its own first; ConsentTest
    # turns this off.
    auto_consent = True

    def ingest(self, body, token=None):
        token = token or self.alpha
        if self.auto_consent and body.get("interactions") and not body.get("consents"):
            projects = {r.get("project") or "" for r in body["interactions"]}
            self._post(self.port, "/ingest",
                       {"consents": [_consent(p) for p in sorted(projects) if p]}, token)
        return self._post(self.port, "/ingest", body, token)

    def get(self, path, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers), r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode("utf-8")

    def bearer(self, token):
        return {"Authorization": f"Bearer {token}"}

    def basic(self, password, user="anyone"):
        return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}

    def rows(self, table, cols="*"):
        conn = sqlite3.connect(_db_of(self.store, table))
        try:
            return conn.execute(f"SELECT {cols} FROM {table}").fetchall()
        finally:
            conn.close()

    def summary(self):
        status, _, body = self.get("/summary", self.bearer(self.viewer))
        self.assertEqual(status, 200)
        return json.loads(body)


class RoutingTest(_CentralBase):
    def test_usage_rows_go_to_ops_db_and_training_rows_to_vor_db(self):
        status, body = self.ingest({
            "patches": [_patch("p1")], "heimdall": [{"id": 1, "ts": NOW, "action": "redacted", "project": "projA"}],
            "interactions": [_interaction("u1")],
            "outcomes": [{"id": 1, "eid": "e1", "uid": "u1", "ts": NOW, "kind": "verify", "data": "{}"}]})
        self.assertEqual(status, 200, body)
        ops = sqlite3.connect(self.store / "ops.db")
        vor = sqlite3.connect(self.store / "vor.db")
        ops_tables = {r[0] for r in ops.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        vor_tables = {r[0] for r in vor.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual((ops_tables & {"interactions", "outcomes"}), set())
        self.assertEqual((vor_tables & {"patches", "heimdall", "health", "sessions", "ingest_log"}), set())
        self.assertEqual(ops.execute("SELECT count(*) FROM patches").fetchone()[0], 1)
        self.assertEqual(ops.execute("SELECT count(*) FROM heimdall").fetchone()[0], 1)
        self.assertEqual(vor.execute("SELECT count(*) FROM interactions").fetchone()[0], 1)
        self.assertEqual(vor.execute("SELECT count(*) FROM outcomes").fetchone()[0], 1)
        ops.close()
        vor.close()

    def test_a_usage_only_push_does_not_create_vor_db(self):
        self.ingest({"patches": [_patch("p1")]})
        self.assertFalse((self.store / "vor.db").exists())

    def test_training_tables_have_no_machine_column_and_no_machine_value(self):
        self.ingest({"interactions": [_interaction("u1", machine="alpha")],
                     "outcomes": [{"eid": "e1", "uid": "u1", "machine": "alpha"}]})
        vor = sqlite3.connect(self.store / "vor.db")
        for table in ("interactions", "outcomes"):
            cols = [r[1] for r in vor.execute(f"PRAGMA table_info({table})")]
            self.assertNotIn("machine", cols, table)
            dump = json.dumps(vor.execute(f"SELECT * FROM {table}").fetchall())
            self.assertNotIn("alpha", dump, table)
        vor.close()

    def test_the_machine_is_audited_in_ops_db_with_counts_only(self):
        self.ingest({"interactions": [_interaction("u1"), _interaction("u2")], "patches": [_patch("p1")]})
        got = {(m, t, n) for m, t, n in self.rows("ingest_log", "machine, table_name, rows")}
        self.assertEqual(got, {("alpha", "interactions", 2), ("alpha", "patches", 1),
                               ("alpha", "consents", 1)})  # the consent sent first by ingest()

    def test_training_row_without_its_key_is_400(self):
        status, body = self.ingest({"interactions": [{"project": "p"}]})
        self.assertEqual(status, 400)
        self.assertIn("uid", body["error"])
        status, body = self.ingest({"outcomes": [{"uid": "u"}]})
        self.assertEqual(status, 400)
        self.assertIn("eid", body["error"])


class MutabilityTest(_CentralBase):
    def test_a_patch_resent_with_a_new_state_is_updated_not_duplicated(self):
        self.assertEqual(self.ingest({"patches": [_patch("p1", updated_at="2026-01-01")]})[1]["patches"],
                         {"accepted": 1, "ignored": 0})
        status, body = self.ingest({"patches": [_patch(
            "p1", estat="reverted", reverted_at="2026-01-02", reverted_by="me", vor_uid="u1",
            updated_at="2026-01-02")]})
        self.assertEqual(body["patches"], {"accepted": 0, "ignored": 0, "updated": 1})
        self.assertEqual(self.rows("patches", "estat, reverted_at, reverted_by, vor_uid"),
                         [("reverted", "2026-01-02", "me", "u1")])

    def test_an_identical_patch_is_ignored_and_a_stale_one_cannot_undo_a_newer_state(self):
        self.ingest({"patches": [_patch("p1", estat="reverted", updated_at="2026-01-02")]})
        self.assertEqual(self.ingest({"patches": [_patch("p1", estat="reverted", updated_at="2026-01-02")]})[1]
                         ["patches"], {"accepted": 0, "ignored": 1})
        status, body = self.ingest({"patches": [_patch("p1", estat="ok", updated_at="2026-01-01")]})
        self.assertEqual(body["patches"], {"accepted": 0, "ignored": 1})
        self.assertEqual(self.rows("patches", "estat"), [("reverted",)])

    def test_the_same_patch_id_from_two_machines_is_two_rows(self):
        self.ingest({"patches": [_patch("p1")]}, self.alpha)
        self.ingest({"patches": [_patch("p1")]}, self.beta)
        self.assertEqual(sorted(self.rows("patches", "machine")), [("alpha",), ("beta",)])

    def test_health_heimdall_and_sessions_are_insert_or_ignore(self):
        body = {"health": [{"id": 1, "entity": "e", "state": "ok"}],
                "heimdall": [{"id": 1, "action": "blocked"}], "sessions": [{"id": "s"}]}
        self.ingest(body)
        body["health"][0]["state"] = "down"
        body["heimdall"][0]["action"] = "clean"
        status, resp = self.ingest(body)
        for t in ("health", "heimdall", "sessions"):
            self.assertEqual(resp[t], {"accepted": 0, "ignored": 1}, t)
        self.assertEqual(self.rows("health", "state"), [("ok",)])
        self.assertEqual(self.rows("heimdall", "action"), [("blocked",)])

    def test_an_interaction_is_insert_only_a_resent_uid_never_overwrites(self):
        self.ingest({"interactions": [_interaction("u1", gate_outcome="ok", payload="original",
                                                   updated_at="2026-01-01")]}, self.alpha)
        status, resp = self.ingest({"interactions": [_interaction(
            "u1", gate_outcome="reverted", payload="OVERWRITTEN", updated_at="2026-01-02")]}, self.beta)
        self.assertEqual(status, 200)
        self.assertEqual(resp["interactions"], {"accepted": 0, "ignored": 1})
        self.assertEqual(self.rows("interactions", "uid, gate_outcome, payload"),
                         [("u1", "ok", "original")])

    def test_interaction_uid_is_the_key_whatever_the_local_integer_id(self):
        self.ingest({"interactions": [_interaction("u1", id=1)]})
        self.ingest({"interactions": [_interaction("u2", id=1)]})
        self.assertEqual(len(self.rows("interactions")), 2)

    def test_outcomes_are_idempotent_by_eid(self):
        ev = {"id": 1, "eid": "e1", "uid": "u1", "ts": NOW, "kind": "verify", "data": "{}"}
        self.ingest({"interactions": [_interaction("u1")], "outcomes": [ev]})
        status, resp = self.ingest({"outcomes": [dict(ev, id=99, data="changed")]})
        self.assertEqual(resp["outcomes"], {"accepted": 0, "ignored": 1})
        self.ingest({"outcomes": [dict(ev, eid="e2", kind="revert")]})
        self.assertEqual(self.rows("outcomes", "eid, data"), [("e1", "{}"), ("e2", "{}")])


class VersionSkewTest(_CentralBase):
    def test_unknown_columns_are_ignored_and_counted_not_rejected(self):
        status, resp = self.ingest({
            "patches": [_patch("p1", from_the_future=1, another_new="x"), _patch("p2", from_the_future=2)],
            "interactions": [_interaction("u1", shiny=1)]})
        self.assertEqual(status, 200, resp)
        self.assertEqual(resp["patches"], {"accepted": 2, "ignored": 0, "unknown_columns": 2})
        self.assertEqual(resp["interactions"], {"accepted": 1, "ignored": 0, "unknown_columns": 1})
        cols = [r[1] for r in sqlite3.connect(self.store / "ops.db").execute("PRAGMA table_info(patches)")]
        self.assertNotIn("from_the_future", cols)

    def test_the_local_integer_id_of_a_training_row_is_not_an_unknown_column(self):
        status, resp = self.ingest({"interactions": [_interaction("u1")]})
        self.assertEqual(resp["interactions"], {"accepted": 1, "ignored": 0})

    def test_code_and_free_text_columns_of_patches_are_dropped_and_counted(self):
        planted = ("PLANTED_CODE_def_secret(): return 42", "PLANTED_INSTRUCTION_do_x", "PLANTED_WHY_because")
        status, resp = self.ingest({"patches": [_patch(
            "p1", blob_abans=planted[0], instruccio=planted[1], rationale=planted[2], from_the_future=1)]})
        self.assertEqual(status, 200, resp)
        self.assertEqual(resp["patches"], {"accepted": 1, "ignored": 0, "unknown_columns": 1,
                                           "dropped_columns": 3})
        self.assertEqual(self.rows("patches", "blob_abans, instruccio, rationale, estat"),
                         [(None, None, None, "ok")])
        raw = b"".join(p.read_bytes() for p in self.store.glob("ops.db*"))
        for text in planted:
            self.assertNotIn(text.encode(), raw)

    def test_declared_columns_missing_from_a_row_are_null(self):
        self.ingest({"patches": [{"id": "p1"}], "interactions": [{"uid": "u1", "project": "projA"}]})
        self.assertEqual(self.rows("patches", "ts, estat, project, tin"), [(None, None, None, None)])
        self.assertEqual(self.rows("interactions", "uid, payload, project"), [("u1", None, "projA")])


class RoleTest(_CentralBase):
    def test_a_viewer_token_cannot_ingest(self):
        status, body = self.ingest({"patches": [_patch("p1")]}, self.viewer)
        self.assertEqual(status, 403)
        self.assertEqual(_row_count(self.store, "patches"), 0)

    def test_a_machine_token_cannot_read_the_summary(self):
        for path in ("/summary", "/"):
            status, _, body = self.get(path, self.bearer(self.alpha))
            self.assertEqual(status, 403, path)
            self.assertNotIn("projects", body)

    def test_a_viewer_token_reads_the_summary_by_bearer_and_by_basic(self):
        self.assertEqual(self.get("/summary", self.bearer(self.viewer))[0], 200)
        self.assertEqual(self.get("/summary", self.basic(self.viewer))[0], 200)
        self.assertEqual(self.get("/", self.basic(self.viewer, user=""))[0], 200)

    def test_missing_or_wrong_credentials_get_401_and_a_basic_challenge(self):
        for headers in ({}, self.basic("wrong"), self.bearer("wrong")):
            status, h, _ = self.get("/", headers)
            self.assertEqual(status, 401)
            self.assertEqual(h.get("WWW-Authenticate"), 'Basic realm="bifrost"')
        self.assertEqual(self.get("/summary", {"Authorization": "Basic !!notbase64"})[0], 401)

    def test_healthz_needs_no_auth_and_carries_no_data(self):
        status, _, body = self.get("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})

    def test_a_tokens_dict_entry_without_a_role_is_a_machine(self):
        import hashlib
        token = "roleless-token-value"
        path = self.store / "tokens.json"
        data = json.loads(path.read_text())
        data[hashlib.sha256(token.encode()).hexdigest()] = {"name": "oldbox"}
        path.write_text(json.dumps(data))
        self.assertEqual(self.ingest({"patches": [_patch("p1")]}, token)[0], 200)
        self.assertEqual(self.get("/summary", self.bearer(token))[0], 403)

    def test_add_viewer_prints_once_and_stores_only_a_hash(self):
        rc, out, err = _cli("add-viewer", "second", "--store", self.store)
        self.assertEqual(rc, 0)
        token = out.strip()
        self.assertNotIn(token, (self.store / "tokens.json").read_text())
        self.assertIn("second", _cli("list-viewers", "--store", self.store)[1])
        self.assertNotIn("second", _cli("list-machines", "--store", self.store)[1])
        self.assertEqual(_cli("revoke-viewer", "second", "--store", self.store)[0], 0)
        self.assertEqual(self.get("/summary", self.bearer(token))[0], 401)

    def test_a_nonexistent_route_is_404_even_with_a_viewer_token(self):
        self.assertEqual(self.get("/rows", self.bearer(self.viewer))[0], 404)


class SummaryTest(_CentralBase):
    def seed(self):
        self.ingest({"patches": [
            _patch("1", "projA", "ok", entity="deepseek"), _patch("2", "projA", "rejected", entity="deepseek"),
            _patch("3", "projA", "reverted", entity="local")],
            "heimdall": [{"id": 1, "action": "redacted", "project": "projA"},
                         {"id": 2, "action": "blocked", "project": "projA"},
                         {"id": 3, "action": "blocked", "project": "projA"},
                         {"id": 4, "action": "clean", "project": "projA"}],
            "interactions": [_interaction("u1", "projA"), _interaction("u2", "projA")]}, self.alpha)
        self.ingest({"patches": [_patch("1", "projB", "ok", entity="deepseek", ts="2020-01-01T00:00:00+00:00")],
                     "interactions": [_interaction("u3", "projB")]}, self.beta)

    def test_numbers_on_a_seeded_store(self):
        self.seed()
        s = self.summary()
        by = {p["project"]: p for p in s["projects"]}
        a = by["projA"]
        self.assertEqual((a["calls"], a["ok"], a["reverted"], a["rejected"]), (3, 1, 1, 1))
        self.assertEqual((a["tokens_in"], a["tokens_out"], a["vor_rows"]), (30, 15, 2))
        self.assertEqual(a["machines"], ["alpha"])
        self.assertEqual(sorted((e["entity"], e["calls"]) for e in a["entities"]),
                         [("deepseek", 2), ("local", 1)])
        self.assertEqual(by["projB"]["vor_rows"], 1)
        self.assertEqual(by["projB"]["last_seen"], "2020-01-01T00:00:00+00:00")
        self.assertEqual(s["projects"][0]["project"], "projA")  # busiest first
        self.assertEqual({m["machine"]: m["calls"] for m in s["machines"]}, {"alpha": 3, "beta": 1})
        self.assertEqual({e["entity"]: (e["calls"], e["projects"]) for e in s["entities"]},
                         {"deepseek": (3, ["projA", "projB"]), "local": (1, ["projA"])})
        self.assertEqual(s["heimdall"], {"redacted": 1, "blocked": 2, "overridden": 0, "clean": 1})
        self.assertEqual(s["totals"]["calls"], 4)
        self.assertEqual(s["totals"]["vor_rows"], 3)
        self.assertEqual((s["totals"]["projects"], s["totals"]["machines"]), (2, 2))
        self.assertEqual(len(s["daily"]), 30)
        today = s["daily"][-1]
        self.assertEqual((today["day"], today["calls"], today["ok"]), (NOW[:10], 3, 1))
        self.assertEqual(sum(d["calls"] for d in s["daily"]), 3)  # the 2020 row is outside the window
        self.assertIn("generated_at", s)

    def test_an_empty_store_gives_a_valid_empty_summary(self):
        s = self.summary()
        self.assertEqual(s["projects"], [])
        self.assertEqual(s["totals"]["calls"], 0)
        self.assertEqual(len(s["daily"]), 30)

    def test_summary_json_never_contains_training_content(self):
        self.seed()
        status, _, body = self.get("/summary", self.bearer(self.viewer))
        self.assertNotIn(SENTINEL, body)

    def test_the_page_never_contains_training_content(self):
        self.seed()
        status, h, page = self.get("/", self.basic(self.viewer))
        self.assertEqual(status, 200)
        self.assertNotIn(SENTINEL, page)
        self.assertIn("projA", page)
        self.assertIn("text/html", h["Content-Type"])

    def test_the_page_escapes_client_supplied_names(self):
        evil = '<script>alert("x")</script>'
        self.ingest({"patches": [_patch("1", project=evil, entity='"><img src=x onerror=1>')]})
        status, h, page = self.get("/", self.basic(self.viewer))
        self.assertEqual(status, 200)
        self.assertNotIn("<script>", page)
        self.assertNotIn("<img", page)
        self.assertIn("&lt;script&gt;", page)

    def test_the_page_is_self_contained(self):
        self.seed()
        _, h, page = self.get("/", self.basic(self.viewer))
        self.assertNotRegex(page, r'(?i)(src|href)\s*=\s*["\']?(https?:)?//')
        self.assertNotIn("<script", page.lower())
        self.assertIn("prefers-color-scheme:dark", page)
        self.assertIn("default-src 'none'", h["Content-Security-Policy"])


class ConsentTest(_CentralBase):
    auto_consent = False

    def test_interactions_of_a_project_with_no_consent_are_refused_and_nothing_is_written(self):
        status, body = self.ingest({"patches": [_patch("1", "projA")],
                                    "interactions": [_interaction("u1", "projA")]})
        self.assertEqual(409, status)
        self.assertIn("projA", json.dumps(body))
        self.assertEqual(0, _row_count(self.store, "interactions"))
        self.assertEqual(0, _row_count(self.store, "patches"))  # the whole request is refused

    def test_a_consent_in_the_same_request_lets_the_rows_in(self):
        status, _ = self.ingest({"consents": [_consent("projA")],
                                 "interactions": [_interaction("u1", "projA")]})
        self.assertEqual(200, status)
        self.assertEqual(1, len(self.rows("interactions")))
        row = self.rows("consents", "machine, project, agreed_at, text_sha256, text, store, central_url, os_user")[0]
        self.assertEqual(("alpha", "projA", "2026-05-01T10:00:00Z"), row[:3])
        self.assertEqual("You agree to everything.", row[4])
        self.assertEqual(("central", "http://c:1", "arnau"), row[5:])

    def test_a_consent_from_any_machine_covers_the_project_and_is_idempotent(self):
        self.assertEqual(200, self.ingest({"consents": [_consent("projA")]})[0])
        self.assertEqual(200, self.ingest({"consents": [_consent("projA")]})[0])
        self.assertEqual(1, len(self.rows("consents")))
        status, _ = self.ingest({"interactions": [_interaction("u1", "projA")]}, self.beta)
        self.assertEqual(200, status)
        self.assertEqual(409, self.ingest({"interactions": [_interaction("u2", "projB")]}, self.beta)[0])

    def test_a_consent_links_the_machine_to_the_project(self):
        self.ingest({"consents": [_consent("projA")]})
        self.assertEqual([("projA", "alpha")], self.rows("project_machines"))

    def test_a_text_that_does_not_match_its_sha_is_400(self):
        bad = _consent("projA", text_sha256="0" * 64)
        status, _ = self.ingest({"consents": [bad]})
        self.assertEqual(400, status)
        self.assertEqual(0, _row_count(self.store, "consents"))

    def test_the_text_may_be_absent_but_the_identity_fields_may_not(self):
        ok = _consent("projA")
        ok.pop("text")
        self.assertEqual(200, self.ingest({"consents": [ok]})[0])
        for field in ("project", "agreed_at", "text_sha256"):
            bad = _consent("projB")
            bad[field] = ""
            self.assertEqual(400, self.ingest({"consents": [bad]})[0], field)

    def test_an_outcome_for_an_unknown_uid_is_409_a_known_one_is_accepted(self):
        out = {"eid": "e1", "uid": "ghost", "ts": NOW, "kind": "gate", "data": "{}"}
        status, body = self.ingest({"outcomes": [out]})
        self.assertEqual(409, status)
        self.assertEqual([], self.rows("outcomes"))
        self.ingest({"consents": [_consent("projA")], "interactions": [_interaction("u1", "projA")]})
        self.assertEqual(200, self.ingest({"outcomes": [{**out, "uid": "u1"}]})[0])
        same = {"consents": [_consent("projB")], "interactions": [_interaction("u2", "projB")],
                "outcomes": [{**out, "eid": "e2", "uid": "u2"}]}
        self.assertEqual(200, self.ingest(same)[0])

    def test_the_summary_says_whether_a_project_has_a_recorded_consent(self):
        self.ingest({"consents": [_consent("projA", agreed_at="2026-06-01T00:00:00Z")]})
        self.ingest({"consents": [_consent("projA", agreed_at="2026-05-01T00:00:00Z", text="other")]})
        self.ingest({"patches": [_patch("1", "projA"), _patch("2", "projB")]})
        by = {p["project"]: p for p in self.summary()["projects"]}
        self.assertEqual("2026-05-01T00:00:00Z", by["projA"]["consent_since"])
        self.assertIsNone(by["projB"]["consent_since"])
        status, _, page = self.get("/", self.bearer(self.viewer))
        self.assertIn("consent since 2026-05-01T00:00:00Z", page)
        self.assertIn("no consent recorded", page)

    def test_the_page_escapes_a_hostile_consent_date(self):
        self.ingest({"consents": [_consent("projA", agreed_at="<script>x</script>")],
                     "patches": [_patch("1", "projA")]})
        _, _, page = self.get("/", self.bearer(self.viewer))
        self.assertNotIn("<script>x", page)
        self.assertIn("&lt;script&gt;", page)


class RemovedModesTest(_tc._StoreTestBase):
    def test_a_single_file_store_is_refused_and_migrate_store_is_gone(self):
        old = self.dir / "central.db"
        old.write_bytes(b"")
        rc, _, err = _cli("--port", "0", "--store", old)
        self.assertEqual(rc, 2)
        self.assertIn("directory", err)
        with self.assertRaises(SystemExit):
            _cli("migrate-store", old, "--store", self.dir / "new")

    def test_a_bare_string_tokens_entry_is_no_longer_understood(self):
        path = self.dir / "tokens.json"
        path.write_text(json.dumps({"ab" * 32: "oldbox"}))
        with self.assertRaises(ValueError):
            collector.load_tokens(path)


if __name__ == "__main__":
    unittest.main()
