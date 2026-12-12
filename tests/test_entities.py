"""
Tests for the worker-entity roster (mcp_bifrost/entities.py).

Every test here must be able to fail — that is the standing rule.  It is
honoured concretely: no test asserts something the code could not get wrong.
Each assertion targets a real branch or default in the implementation, and
several tests deliberately set up conditions (missing fields, malformed TOML,
precedence overrides) that would raise or misbehave if the code were wrong.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import mcp_bifrost.entities as entities  # noqa: E402
import mcp_bifrost.worker as worker_mod  # noqa: E402


class _EntityTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

        # These tests assert on precedence, so a variable leaking in from the
        # developer's own shell would make them pass or fail for the wrong
        # reason.  Save and clear the relevant environment variables.
        self._saved_env = {}
        for var in ("BIFROST_WORKER_BASE_URL", "BIFROST_WORKER_MODEL",
                    "BIFROST_WORKER_API_KEY", "BIFROST_ENTITIES"):
            self._saved_env[var] = os.environ.get(var)
            os.environ.pop(var, None)

    def tearDown(self):
        # Restore exactly the previous values: delete the ones that were
        # originally absent, restore the ones that were present.
        for var, value in self._saved_env.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value

    def write(self, text: str, name: str = "entities.toml") -> Path:
        path = self.dir / name
        path.write_text(text)
        return path


class LoadTest(_EntityTest):
    def test_well_formed_file_yields_two_entities_with_defaults(self):
        path = self.write('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"
api_key_env = "ALPHA_KEY"

[entities.beta]
base_url = "https://beta.example.com"
model = "beta-model"
api_key_env = "BETA_KEY"
''')
        config = entities.load(path)
        self.assertEqual(2, len(config.entities))
        alpha = config.entities["alpha"]
        self.assertEqual("https://alpha.example.com", alpha.base_url)
        self.assertEqual("alpha-model", alpha.model)
        self.assertEqual("ALPHA_KEY", alpha.api_key_env)
        self.assertEqual(180, alpha.timeout)
        self.assertTrue(alpha.enabled)
        beta = config.entities["beta"]
        self.assertEqual("https://beta.example.com", beta.base_url)
        self.assertEqual("beta-model", beta.model)
        self.assertEqual("BETA_KEY", beta.api_key_env)
        self.assertEqual(180, beta.timeout)
        self.assertTrue(beta.enabled)

    def test_explicit_timeout_and_disabled_are_read_through(self):
        path = self.write('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"
timeout = 30
enabled = false
''')
        config = entities.load(path)
        alpha = config.entities["alpha"]
        self.assertEqual(30, alpha.timeout)
        self.assertFalse(alpha.enabled)

    def test_missing_base_url_raises_valueerror_naming_entity(self):
        path = self.write('''
[entities.alpha]
model = "alpha-model"
''')
        with self.assertRaises(ValueError) as ctx:
            entities.load(path)
        self.assertIn("alpha", str(ctx.exception))

    def test_missing_model_raises_valueerror_naming_entity(self):
        path = self.write('''
[entities.alpha]
base_url = "https://alpha.example.com"
''')
        with self.assertRaises(ValueError) as ctx:
            entities.load(path)
        self.assertIn("alpha", str(ctx.exception))

    def test_roles_entry_naming_undefined_entity_raises(self):
        path = self.write('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"

[roles]
transform = ["ghost"]
''')
        with self.assertRaises(ValueError) as ctx:
            entities.load(path)
        self.assertIn("ghost", str(ctx.exception))

    def test_role_not_in_entities_roles_raises(self):
        path = self.write('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"

[roles]
bogus = ["alpha"]
''')
        with self.assertRaises(ValueError):
            entities.load(path)

    def test_malformed_toml_raises_valueerror_not_tomldecodeerror(self):
        path = self.write("this is not [valid toml")
        with self.assertRaises(ValueError):
            entities.load(path)

    def test_api_key_returns_none_when_env_var_not_set(self):
        path = self.write('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"
''')
        config = entities.load(path)
        self.assertIsNone(config.entities["alpha"].api_key())

    def test_api_key_returns_env_var_value_when_set(self):
        os.environ["TEST_ENTITY_KEY"] = "secret-value"
        self.addCleanup(os.environ.pop, "TEST_ENTITY_KEY", None)
        path = self.write('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"
api_key_env = "TEST_ENTITY_KEY"
''')
        config = entities.load(path)
        self.assertEqual("secret-value", config.entities["alpha"].api_key())

    def test_api_key_falls_back_to_the_env_file_when_the_variable_is_unset(self):
        """
        `api_key()` used to read only the environment variable. But
        `DeepSeekWorker` also resolves a key from a `.bifrost.env` file walked
        up from the working directory, and the MCP server normally relies on
        that file — the manual tells people to put it there.

        The mismatch was live: the worker authenticated fine while `probe()`
        got None here, sent no Authorization header, received HTTP 401, was
        recorded as `error`, and `WorkerPool.run` then SKIPPED that entity —
        silently routing every call to the fallback model while the primary
        was healthy. This test can fail, and did, before the fallback existed.

        Hermetic: `$BIFROST_ENV_FILE` overrides the upward walk, so this never
        reads the real `.bifrost.env` in this checkout.
        """
        env_file = self.dir / "elsewhere.env"
        env_file.write_text("DEEPSEEK_API_KEY=sk-from-the-file\n")
        os.environ["BIFROST_ENV_FILE"] = str(env_file)
        self.addCleanup(os.environ.pop, "BIFROST_ENV_FILE", None)
        os.environ.pop("TEST_FALLBACK_KEY", None)

        path = self.write('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"
api_key_env = "TEST_FALLBACK_KEY"
''')
        config = entities.load(path)
        self.assertEqual("sk-from-the-file",
                         config.entities["alpha"].api_key())

    def test_an_entity_declaring_no_api_key_env_never_reads_the_file(self):
        """
        A local endpoint needs no credential, and handing it a DeepSeek key
        would be wrong. The fallback must fire only for an entity that
        actually declares `api_key_env`.
        """
        env_file = self.dir / "elsewhere.env"
        env_file.write_text("DEEPSEEK_API_KEY=sk-from-the-file\n")
        os.environ["BIFROST_ENV_FILE"] = str(env_file)
        self.addCleanup(os.environ.pop, "BIFROST_ENV_FILE", None)

        path = self.write('''
[entities.local]
base_url = "http://localhost:11434/v1"
model = "qwen2.5-coder:7b"
''')
        config = entities.load(path)
        self.assertIsNone(config.entities["local"].api_key())

    def test_singular_entity_table_is_rejected_not_silently_empty(self):
        # This exact typo was made while writing these tests; before load() was
        # hardened it parsed cleanly and produced a roster with zero entities,
        # which then fell through to the environment default without a word.
        # This test must be able to fail if load() goes back to ignoring unknown
        # top-level tables.
        path = self.write('''
    [entity.alpha]
    base_url = "https://alpha.example.com"
    model = "alpha-model"
    ''')
        with self.assertRaises(ValueError) as cm:
            entities.load(path)
        self.assertIn("entity", str(cm.exception))



class OrderForTest(_EntityTest):
    def _write_roster(self, text: str) -> Path:
        return self.write(text)

    def test_returns_declared_order_for_role(self):
        path = self._write_roster('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"

[entities.beta]
base_url = "https://beta.example.com"
model = "beta-model"

[roles]
transform = ["beta", "alpha"]
''')
        roster = entities.load(path)
        self.assertEqual(["beta", "alpha"], [e.name for e in roster.order_for("transform")])

    def test_falls_back_to_transform_role_when_requested_role_absent(self):
        path = self._write_roster('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"

[entities.beta]
base_url = "https://beta.example.com"
model = "beta-model"

[roles]
transform = ["beta", "alpha"]
''')
        roster = entities.load(path)
        self.assertEqual(["beta", "alpha"], [e.name for e in roster.order_for("fix_symbol")])

    def test_falls_back_to_declaration_order_when_no_roles_table(self):
        path = self._write_roster('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"

[entities.beta]
base_url = "https://beta.example.com"
model = "beta-model"
''')
        roster = entities.load(path)
        self.assertEqual(["alpha", "beta"], [e.name for e in roster.order_for("transform")])

    def test_skips_disabled_entity(self):
        path = self._write_roster('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"
enabled = false

[entities.beta]
base_url = "https://beta.example.com"
model = "beta-model"

[roles]
transform = ["alpha", "beta"]
''')
        roster = entities.load(path)
        self.assertEqual(["beta"], [e.name for e in roster.order_for("transform")])

    def test_skips_undefined_name_in_role_list_without_raising(self):
        # Not via load(): the file path rejects an unknown name outright, and this test covers the separate defensive branch in order_for.
        roster = entities.EntityConfig(
            entities={"alpha": entities.Entity(name="alpha", base_url="https://alpha.example.com", model="alpha-model")},
            roles={"transform": ["ghost", "alpha"]},
            source=None,
        )
        self.assertEqual(["alpha"], [e.name for e in roster.order_for("transform")])

    def test_returns_empty_list_when_every_candidate_disabled(self):
        path = self._write_roster('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"
enabled = false

[entities.beta]
base_url = "https://beta.example.com"
model = "beta-model"
enabled = false

[roles]
transform = ["alpha", "beta"]
''')
        roster = entities.load(path)
        self.assertEqual([], [e.name for e in roster.order_for("transform")])


class PrecedenceTest(_EntityTest):
    def test_env_override_active_false_with_none_set(self):
        self.assertFalse(entities.env_override_active())

    def test_env_override_active_true_with_model_set(self):
        os.environ["BIFROST_WORKER_MODEL"] = "some-model"
        self.assertTrue(entities.env_override_active())

    def test_env_override_active_true_with_base_url_set(self):
        os.environ["BIFROST_WORKER_BASE_URL"] = "https://example.com"
        self.assertTrue(entities.env_override_active())

    def test_env_override_active_false_when_set_to_empty_string(self):
        os.environ["BIFROST_WORKER_MODEL"] = ""
        self.assertFalse(entities.env_override_active())

    def test_resolve_with_override_returns_env_entity_even_with_valid_file(self):
        path = self.write('''
[entities.file_entity]
base_url = "https://file.example.com"
model = "file-model"
''')
        os.environ["BIFROST_WORKER_MODEL"] = "env-model"
        os.environ["BIFROST_WORKER_BASE_URL"] = "https://env.example.com"
        roster = entities.resolve(path=path)
        # The whole point of the precedence rule: the file's own entity name
        # must not appear when an override is active.
        self.assertNotIn("file_entity", roster.entities)
        self.assertIn("env", roster.entities)
        self.assertEqual("env-model", roster.entities["env"].model)
        self.assertEqual("https://env.example.com", roster.entities["env"].base_url)

    def test_resolve_with_no_override_returns_file_config(self):
        path = self.write('''
[entities.file_entity]
base_url = "https://file.example.com"
model = "file-model"
''')
        roster = entities.resolve(path=path)
        self.assertIn("file_entity", roster.entities)
        self.assertEqual("file-model", roster.entities["file_entity"].model)

    def test_resolve_nonexistent_path_falls_through_to_env(self):
        os.environ["BIFROST_WORKER_MODEL"] = "env-model"
        os.environ["BIFROST_WORKER_BASE_URL"] = "https://env.example.com"
        roster = entities.resolve(path=self.dir / "does-not-exist.toml")
        self.assertIn("env", roster.entities)

    def test_from_env_with_nothing_set_gives_defaults_and_none_api_key_env(self):
        import mcp_bifrost.worker as worker
        entity = entities.from_env().entities["env"]
        self.assertEqual(worker.API_URL_BASE, entity.base_url)
        self.assertEqual(worker.MODEL_DEFAULT, entity.model)
        # None is what makes DeepSeekWorker run its own credential chain
        # rather than being handed an empty key.
        self.assertIsNone(entity.api_key_env)

    def test_from_env_honours_base_url_and_model_overrides(self):
        os.environ["BIFROST_WORKER_BASE_URL"] = "https://override.example.com"
        os.environ["BIFROST_WORKER_MODEL"] = "override-model"
        entity = entities.from_env().entities["env"]
        self.assertEqual("https://override.example.com", entity.base_url)
        self.assertEqual("override-model", entity.model)


class DescribeTest(_EntityTest):
    def test_describe_names_entities_models_endpoints_and_enabled_state(self):
        path = self.write('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"

[entities.beta]
base_url = "https://beta.example.com"
model = "beta-model"
enabled = false
''')
        config = entities.load(path)
        text = config.describe()
        self.assertIn("alpha", text)
        self.assertIn("alpha-model", text)
        self.assertIn("https://alpha.example.com", text)
        self.assertIn("enabled", text)
        self.assertIn("beta", text)
        self.assertIn("beta-model", text)
        self.assertIn("https://beta.example.com", text)
        self.assertIn("disabled", text)

    def test_describe_reports_api_key_env_set_or_unset_without_value(self):
        sentinel = "SENTINEL_SECRET_VALUE_12345"
        os.environ["TEST_DESCRIBE_KEY"] = sentinel
        self.addCleanup(os.environ.pop, "TEST_DESCRIBE_KEY", None)
        path = self.write('''
[entities.alpha]
base_url = "https://alpha.example.com"
model = "alpha-model"
api_key_env = "TEST_DESCRIBE_KEY"
''')
        config = entities.load(path)
        text = config.describe()
        self.assertIn("TEST_DESCRIBE_KEY", text)
        # This test can fail — it would, if describe ever interpolated the
        # value.  The sentinel must never appear in the output.
        self.assertNotIn(sentinel, text)


class _FakeWorker:
    """A fake worker whose outcome list is what makes fallback tests able to fail."""

    def __init__(self, entity: str, outcomes: list[str]):
        self.entity = entity
        self.outcomes = outcomes
        self.calls = []

    def run(self, payload):
        self.calls.append(payload)
        outcome = self.outcomes[0]
        if len(self.outcomes) > 1:
            self.outcomes.pop(0)
        if outcome == "ok":
            return worker_mod.WorkerResult(
                ok=True,
                failure_kind=None,
                out="<block>",
                entity=self.entity,
                why=None,
                diff_stat=None,
                error=None,
                ms=0,
                tokens_in=0,
                tokens_out=0,
                cache_hit=None,
                request_bytes=0,
                response_bytes=0,
            )
        return worker_mod.WorkerResult(
            ok=False,
            failure_kind=outcome,
            out=None,
            entity=self.entity,
            why=None,
            diff_stat=None,
            error=None,
            ms=0,
            tokens_in=0,
            tokens_out=0,
            cache_hit=None,
            request_bytes=0,
            response_bytes=0,
        )


class _Recorder:
    """A strict stand-in for PatchLog.record_health.

    The parameters are keyword-only because that is how PatchLog.record_health
    actually declares them. The pool once called that method positionally,
    which raised TypeError inside a bare `except Exception: pass` and silently
    recorded nothing at all. A permissive double would have let that bug
    through, so this one is deliberately as strict as the real thing.
    """

    def __init__(self):
        self.rows = []

    def record_health(self, *, entity, state, detail=None, ms=None):
        self.rows.append((entity, state, detail, ms))



class PoolTest(_EntityTest):
    """Tests for entities.WorkerPool fallback and caching behaviour."""

    def _pool(self, names, roles, outcomes):
        config = entities.EntityConfig(
            entities={
                n: entities.Entity(name=n, base_url="http://x", model="m")
                for n in names
            },
            roles=roles,
            source=None,
        )
        self.built = []
        self.fakes = {}

        def factory(entity):
            self.built.append(entity.name)
            fake = _FakeWorker(entity.name, list(outcomes[entity.name]))
            self.fakes[entity.name] = fake
            return fake

        # Disable probing: these tests exercise dispatch and fallback logic,
        # not reachability, and a test that silently depends on a network is
        # not measuring what its name says. Probing is covered by its own tests.
        return entities.WorkerPool(config, factory=factory, probe_interval=0)

    def test_serves_from_first_entity_and_never_builds_second(self):
        pool = self._pool(
            ["alpha", "beta"],
            {"transform": ["alpha", "beta"]},
            {"alpha": ["ok"], "beta": ["ok"]},
        )
        result = pool.run({"mode": "transform"})
        self.assertTrue(result.ok)
        self.assertEqual(result.entity, "alpha")
        self.assertEqual(self.built, ["alpha"])

    def test_falls_over_to_next_entity_on_transport_failure(self):
        pool = self._pool(
            ["alpha", "beta"],
            {"transform": ["alpha", "beta"]},
            {"alpha": ["transport"], "beta": ["ok"]},
        )
        result = pool.run({"mode": "transform"})
        self.assertTrue(result.ok)
        self.assertEqual(result.entity, "beta")

    def test_does_not_fall_over_on_content_failure(self):
        pool = self._pool(
            ["alpha", "beta"],
            {"transform": ["alpha", "beta"]},
            {"alpha": ["content"], "beta": ["ok"]},
        )
        result = pool.run({"mode": "transform"})
        self.assertFalse(result.ok)
        self.assertEqual(result.entity, "alpha")
        self.assertEqual(self.built, ["alpha"])
        # failing over on a content failure would hide a bad model behind a larger bill, which is why the two failure kinds are distinguished at all.

    def test_returns_last_result_when_every_entity_fails(self):
        pool = self._pool(
            ["alpha", "beta"],
            {"transform": ["alpha", "beta"]},
            {"alpha": ["transport"], "beta": ["transport"]},
        )
        result = pool.run({"mode": "transform"})
        self.assertFalse(result.ok)
        self.assertEqual(result.entity, "beta")

    def test_raises_when_role_has_no_enabled_entities(self):
        pool = self._pool(
            ["alpha"],
            {"transform": []},
            {"alpha": ["ok"]},
        )
        with self.assertRaises(RuntimeError) as cm:
            pool.run({})
        self.assertIn("transform", str(cm.exception))

    def test_dispatches_by_mode(self):
        pool = self._pool(
            ["alpha", "beta"],
            {"transform": ["alpha"], "review": ["beta"]},
            {"alpha": ["ok"], "beta": ["ok"]},
        )
        result = pool.run({"mode": "review"})
        self.assertTrue(result.ok)
        self.assertEqual(result.entity, "beta")
        result = pool.run({})
        self.assertTrue(result.ok)
        self.assertEqual(result.entity, "alpha")

    def test_caches_workers_across_calls(self):
        pool = self._pool(
            ["alpha"],
            {"transform": ["alpha"]},
            {"alpha": ["ok"]},
        )
        pool.run({"mode": "transform"})
        pool.run({"mode": "transform"})
        self.assertEqual(self.built, ["alpha"])

    def test_records_demotion_and_notices_once(self):
        pool = self._pool(
            ["alpha", "beta"],
            {"transform": ["alpha", "beta"]},
            {"alpha": ["transport"], "beta": ["ok"]},
        )
        pool.run({"mode": "transform"})
        self.assertEqual(pool.demotions, [("transform", "alpha", "beta")])
        notice = pool.notice()
        self.assertIsNotNone(notice)
        self.assertIn("alpha", notice)
        self.assertIn("beta", notice)
        self.assertIsNone(pool.notice())


class HealthTest(_EntityTest):
    """Tests for entities.WorkerPool reachability probing."""

    def setUp(self):
        super().setUp()
        self.recorder = _Recorder()
        self.built = []
        self.probe_calls = []

    def _pool(self, names, roles, outcomes, states, interval=10, recorder=True):
        config = entities.EntityConfig(
            entities={
                n: entities.Entity(name=n, base_url="http://" + n, model="m")
                for n in names
            },
            roles=roles,
            source=None,
        )

        def factory(entity):
            self.built.append(entity.name)
            return _FakeWorker(entity.name, list(outcomes[entity.name]))

        pool = entities.WorkerPool(
            config,
            factory=factory,
            probe_interval=interval,
            recorder=self.recorder if recorder else None,
        )

        def probe(entity):
            self.probe_calls.append(entity.name)
            return (states[entity.name], None, 1)

        pool._probe = probe
        return pool

    def test_probes_on_the_first_call(self):
        pool = self._pool(
            ["alpha"],
            {"transform": ["alpha"]},
            {"alpha": ["ok"]},
            {"alpha": "up"},
        )
        result = pool.run({"mode": "transform"})
        self.assertTrue(result.ok)
        self.assertEqual(len(self.recorder.rows), 1)
        self.assertEqual(self.recorder.rows[0][0], "alpha")
        self.assertEqual(self.recorder.rows[0][1], "up")

    def test_does_not_reprobe_before_the_interval(self):
        pool = self._pool(
            ["alpha"],
            {"transform": ["alpha"]},
            {"alpha": ["ok"]},
            {"alpha": "up"},
            interval=10,
        )
        for _ in range(5):
            pool.run({"mode": "transform"})
        self.assertEqual(len(self.probe_calls), 1)
        # Asserting on the result alone would pass even if it probed on every
        # call, which is the exact thing this feature exists to avoid.

    def test_reprobes_after_the_interval(self):
        pool = self._pool(
            ["alpha"],
            {"transform": ["alpha"]},
            {"alpha": ["ok"]},
            {"alpha": "up"},
            interval=10,
        )
        for _ in range(11):
            pool.run({"mode": "transform"})
        self.assertEqual(len(self.probe_calls), 2)

    def test_records_only_transitions(self):
        pool = self._pool(
            ["alpha"],
            {"transform": ["alpha"]},
            {"alpha": ["ok"]},
            {"alpha": "up"},
            interval=1,
        )
        for _ in range(4):
            pool.run({"mode": "transform"})
        self.assertEqual(len(self.recorder.rows), 1)
        # A row per probe would make the table grow with traffic rather than
        # with events.

    def test_records_a_transition_when_state_changes(self):
        states = {"alpha": "up"}
        pool = self._pool(
            ["alpha"],
            {"transform": ["alpha"]},
            {"alpha": ["ok"]},
            states,
            interval=1,
        )
        pool.run({"mode": "transform"})
        states["alpha"] = "down"
        pool.run({"mode": "transform"})
        self.assertEqual(len(self.recorder.rows), 2)
        self.assertEqual(self.recorder.rows[0][1], "up")
        self.assertEqual(self.recorder.rows[1][1], "down")

    def test_skips_an_entity_probed_down(self):
        pool = self._pool(
            ["alpha", "beta"],
            {"transform": ["alpha", "beta"]},
            {"alpha": ["ok"], "beta": ["ok"]},
            {"alpha": "down", "beta": "up"},
        )
        result = pool.run({"mode": "transform"})
        self.assertTrue(result.ok)
        self.assertEqual(result.entity, "beta")
        self.assertEqual(self.built, ["beta"])
        # This is what stops a switched-off laptop costing a connect timeout
        # on every call, so the skip itself is the assertion, not just the
        # outcome.

    def test_attempts_everything_when_all_probes_say_down(self):
        pool = self._pool(
            ["alpha", "beta"],
            {"transform": ["alpha", "beta"]},
            {"alpha": ["ok"], "beta": ["ok"]},
            {"alpha": "down", "beta": "down"},
        )
        result = pool.run({"mode": "transform"})
        self.assertTrue(result.ok)
        self.assertEqual(result.entity, "alpha")
        # A probe is advisory — it checks a different endpoint than the one
        # that does the work — so it must never be able to take the whole
        # pool offline.

    def test_probe_interval_zero_disables_probing(self):
        pool = self._pool(
            ["alpha"],
            {"transform": ["alpha"]},
            {"alpha": ["ok"]},
            {"alpha": "down"},
            interval=0,
        )
        result = pool.run({"mode": "transform"})
        self.assertTrue(result.ok)
        self.assertEqual(self.probe_calls, [])
        self.assertEqual(self.recorder.rows, [])

    def test_a_probe_that_raises_marks_the_entity_down_without_propagating(self):
        pool = self._pool(
            ["alpha", "beta"],
            {"transform": ["alpha", "beta"]},
            {"alpha": ["ok"], "beta": ["ok"]},
            {"alpha": "up", "beta": "up"},
        )

        def boom(entity):
            raise OSError("probe failed")

        pool._probe = boom
        result = pool.run({"mode": "transform"})
        self.assertTrue(result.ok)
        self.assertEqual("down", pool._health["alpha"][0])

    def test_recorder_is_optional(self):
        pool = self._pool(
            ["alpha"],
            {"transform": ["alpha"]},
            {"alpha": ["ok"]},
            {"alpha": "up"},
            interval=1,
            recorder=False,
        )
        result = pool.run({"mode": "transform"})
        self.assertTrue(result.ok)
        self.assertEqual(self.recorder.rows, [])
        # a banner repeating on every response is exactly the failure this design avoids.




if __name__ == "__main__":
    unittest.main()
