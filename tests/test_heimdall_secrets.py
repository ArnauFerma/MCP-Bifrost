"""
Heimdall detection gaps B1/B2/B3 from brainstorm/security-reliability-review.md.

Every test here was written to fail on the pre-fix code (see the review) and
must be able to fail again if the behaviour regresses.

Run: python3 -m unittest tests.test_heimdall_secrets
"""

from __future__ import annotations

import random
import string
import sys
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp_bifrost import heimdall  # noqa: E402

ALNUM = string.ascii_letters + string.digits


def _rand(rng: random.Random, n: int, alphabet: str = ALNUM) -> str:
    return "".join(rng.choice(alphabet) for _ in range(n))


def _redact_str(code: str):
    out, vault, blocked = heimdall.redact(code.encode())
    return out.decode(), vault, blocked


# ------------------------------------------------------------------ B1

class QuotedKeyTest(unittest.TestCase):
    SECRET = "hunter2xyzQ9"

    def assertRedacted(self, line: str):
        out, vault, blocked = _redact_str(line)
        self.assertEqual(blocked, [], line)
        self.assertNotIn(self.SECRET, out, line)
        self.assertEqual(len(vault), 1, line)
        self.assertEqual(
            heimdall.restore(out.encode(), vault).decode(), line)

    def test_credentials_under_quoted_keys_and_constants(self):
        S = self.SECRET
        lines = [
            f"'password' => '{S}',",
            f'"db_pass" => "{S}",',
            f"define('DB_PASSWORD', '{S}');",
            f'define( "AUTH_KEY", "{S}" );',
            f'{{"password": "{S}"}}',
            f"{{'api_key': '{S}'}}",
            f"{{...base, password: \"{S}\"}}",
            f"const cfg = {{ ...defaults, token: '{S}' }};",
            f'$password = "{S}";',
            f"DB_PASSWORD = '{S}'",
            f"self.apiKey = '{S}'",
            f"password: str = '{S}'",
            f"'private_key' => '{S}',",
            f"'credential' => '{S}',",
            f"PWD = '{S}'",
            f"AWS_SECRET_ACCESS_KEY = '{S}'",
            f"'client_secret' => '{S}'",
        ]
        for line in lines:
            with self.subTest(line=line):
                self.assertRedacted(line)

    def test_case_insensitive_names(self):
        for name in ("PASSWORD", "Passwd", "ApiKey", "API_KEY", "Secret"):
            with self.subTest(name=name):
                self.assertRedacted(f"'{name}' => '{self.SECRET}'")

    def test_innocent_word_elsewhere_on_the_line_no_longer_hides_a_secret(self):
        S = self.SECRET
        for line in (
            f"$password = '{S}'; // see the example below",
            f"{{...base, password: '{S}'}}",
            f"$sample = 1; $password = '{S}';",
            f"'password' => '{S}', // fake? no, real",
        ):
            with self.subTest(line=line):
                self.assertRedacted(line)

    def test_innocent_value_still_passes(self):
        for line in (
            "'password' => 'changeme',",
            "define('DB_PASSWORD', 'your_password_here');",
            "password = 'example-password'",
            "'token' => 'xxxxxxxxxxxx'",
            "'password' => ''",
            "'password' => 'short'",
        ):
            with self.subTest(line=line):
                self.assertEqual(heimdall.scan(line.encode(), entropy=False), [])

    def test_ordinary_code_is_not_flagged(self):
        for line in (
            "password = request.POST['password']",
            "token = get_token()",
            "$password = $data['password'];",
            "password: str",
            "def login(password: str, token: Optional[str] = None):",
            "password = os.environ['DB_PASSWORD']",
            "token = os.getenv('API_TOKEN', '')",
            "self.token = token",
            "'password' => getenv('DB_PASSWORD'),",
            "define('DB_PASSWORD', getenv('DB_PASSWORD'));",
            "$token = \"$prefix-$suffix-and-more\";",
            "password_label = 'Enter your new password here'",
            "author = 'Somebody With A Long Name'",
            "passport = 'passport-number-field'",
            "'type' => 'password',",
            "$secret = \"${SECRET_FROM_ENV}\";",
            "env = {'DB_PASSWORD': os.environ['DB_PASSWORD']}",
            "monkeypatch.setenv('API_KEY', os.environ['API_KEY'])",
        ):
            with self.subTest(line=line):
                self.assertEqual(heimdall.scan(line.encode(), entropy=False), [])


# ------------------------------------------------------------------ B2

def _vendor_shapes(rng):
    up = string.ascii_uppercase + string.digits
    return {
        "github ghp_": lambda: "ghp_" + _rand(rng, 36),
        "github_pat_": lambda: "github_pat_" + _rand(rng, 22) + "_" + _rand(rng, 59),
        "openai sk-": lambda: "sk-" + _rand(rng, 48),
        "openai sk-proj-": lambda: ("sk-proj-" + _rand(rng, 20) + "-"
                                    + _rand(rng, 20, ALNUM + "_-")
                                    + "T3BlbkFJ" + _rand(rng, 20)),
        "google AIza": lambda: "AIza" + _rand(rng, 35, ALNUM + "_-"),
        "stripe sk_live_": lambda: "sk_live_" + _rand(rng, 24),
        "stripe rk_live_": lambda: "rk_live_" + _rand(rng, 24),
        "aws AKIA": lambda: "AKIA" + _rand(rng, 16, up),
        "slack xoxb-": lambda: "xoxb-" + _rand(rng, 11, string.digits)
                               + "-" + _rand(rng, 24),
        # The four gitleaks found missing (2026-12-12).
        "twilio SK": lambda: "SK" + _rand(rng, 32, "0123456789abcdef"),
        "gitlab glpat-": lambda: "glpat-" + _rand(rng, 20, ALNUM + "_-"),
        "digitalocean dop_v1_": lambda: "dop_v1_" + _rand(rng, 64, "0123456789abcdef"),
        "shopify shpat_": lambda: "shpat_" + _rand(rng, 32, "0123456789abcdef"),
    }


class VendorKeysAreRedactedNotBlockedTest(unittest.TestCase):
    def test_random_vendor_keys_are_redacted_and_restored(self):
        rng = random.Random(1234)
        for name, gen in _vendor_shapes(rng).items():
            blocked_n = leaked_n = bad_restore = 0
            for _ in range(60):
                key = gen()
                code = f'$cfg = "{key}";\nrun($cfg);\n'
                out, vault, blocked = _redact_str(code)
                if blocked:
                    blocked_n += 1
                    continue
                if key in out:
                    leaked_n += 1
                if heimdall.restore(out.encode(), vault).decode() != code:
                    bad_restore += 1
            with self.subTest(shape=name):
                self.assertEqual((blocked_n, leaked_n, bad_restore), (0, 0, 0))

    def test_keys_ending_in_a_hyphen_are_still_matched(self):
        # A trailing \b cannot match after '-', which silently dropped ~1 in
        # 64 Google keys (and sk- keys) back onto the blocking entropy path.
        for key in ("AIza" + "a1" * 17 + "-", "sk-" + "a1" * 20 + "-"):
            _, vault, blocked = _redact_str(f'$k = "{key}";')
            self.assertEqual((len(vault), blocked), (1, []), key)

    def test_aws_secret_access_key_next_to_the_access_key(self):
        rng = random.Random(99)
        for i in range(50):
            ak = "AKIA" + _rand(rng, 16, string.ascii_uppercase + string.digits)
            sk = _rand(rng, 40, ALNUM + "/+")
            for code in (
                f"[default]\naws_access_key_id = {ak}\naws_secret_access_key = {sk}\n",
                f'$c = ["key" => "{ak}", "secret" => "{sk}"];\n',
                f"AWS_SECRET_ACCESS_KEY={sk}\n",
            ):
                out, vault, blocked = _redact_str(code)
                self.assertEqual(blocked, [], code)
                self.assertNotIn(sk, out, code)
                self.assertNotIn(ak, out, code)
                self.assertEqual(
                    heimdall.restore(out.encode(), vault).decode(), code)

    def test_pem_private_key_block_is_redacted_whole(self):
        rng = random.Random(5)
        body = "\n".join(_rand(rng, 64, ALNUM + "+/") for _ in range(6))
        for kind in ("RSA PRIVATE KEY", "PRIVATE KEY", "EC PRIVATE KEY",
                     "OPENSSH PRIVATE KEY"):
            pem = (f"-----BEGIN {kind}-----\n{body}\n-----END {kind}-----")
            code = f"$k = <<<EOT\n{pem}\nEOT;\nuse($k);\n"
            out, vault, blocked = _redact_str(code)
            with self.subTest(kind=kind):
                self.assertEqual(blocked, [])
                for line in body.split("\n"):
                    self.assertNotIn(line, out)
                self.assertNotIn("PRIVATE KEY", out)
                self.assertIn("use($k);", out)
                self.assertEqual(
                    heimdall.restore(out.encode(), vault).decode(), code)

    def test_truncated_pem_header_still_blocks(self):
        # No END marker: the extent of the secret is unknown, so substituting
        # would leave key material behind. Must stay a block.
        code = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n"
        _, vault, blocked = _redact_str(code)
        self.assertTrue(blocked)
        self.assertEqual(len(vault), 0)

    def test_unrecognised_high_entropy_blob_still_blocks(self):
        blob = "u8jzPde0IgxLd6GncfBAepfJBd0Kh8oOOL8dKLzdocJ2isAj"
        _, _, blocked = _redact_str(f'$blob = "{blob}";')
        self.assertEqual([f.pattern for f in blocked], ["high-entropy"])

    def test_entropy_blob_next_to_a_redacted_key_still_blocks(self):
        # Skipping entropy must be limited to tokens a redacted span covers.
        blob = "u8jzPde0IgxLd6GncfBAepfJBd0Kh8oOOL8dKLzdocJ2isAj"
        code = f'$a = "ghp_{"a" * 36}"; $b = "{blob}";'
        _, vault, blocked = _redact_str(code)
        self.assertEqual(len(vault), 1)
        self.assertEqual([f.pattern for f in blocked], ["high-entropy"])

    def test_placeholder_word_in_a_nearby_token_does_not_suppress_entropy(self):
        blob = "u8jzPde0IgxLd6GncfBAepfJBd0Kh8oOOL8dKLzdocJ2isAj"
        findings = heimdall.scan(
            f'$blob = "{blob}"; // an example'.encode(), entropy=True)
        self.assertIn("high-entropy", [f.pattern for f in findings])


# ------------------------------------------------------------------ B3

class OverlapTest(unittest.TestCase):
    def test_connection_string_inside_a_credential_literal_round_trips(self):
        code = 'password = "postgres://user:pass@host/db"\n'
        out, vault, blocked = _redact_str(code)
        self.assertEqual(blocked, [])
        self.assertNotIn("postgres://", out)
        self.assertNotIn("pass@host", out)
        # Read path: what the worker receives is whole, not mangled.
        self.assertTrue(out.startswith('password = "__BIFROST_SECRET_'))
        self.assertTrue(out.endswith('__"\n'))
        self.assertEqual(
            heimdall.restore(out.encode(), vault).decode(), code)

    def test_two_patterns_on_one_token_yield_one_placeholder(self):
        key = "ghp_" + "b" * 36
        code = f"token = '{key}'\n"  # github-token and credential-literal
        out, vault, _ = _redact_str(code)
        self.assertEqual(len(vault), 1)
        self.assertEqual(out.count("__BIFROST_SECRET_"), 1)
        self.assertEqual(heimdall.restore(out.encode(), vault).decode(), code)

    def test_touching_secrets_round_trip(self):
        a, b = "ghp_" + "a" * 36, "sk_live_" + "b" * 24
        code = f"x = '{a}:{b}'\n"
        out, vault, blocked = _redact_str(code)
        self.assertEqual(blocked, [])
        self.assertNotIn(a, out)
        self.assertNotIn(b, out)
        self.assertEqual(heimdall.restore(out.encode(), vault).decode(), code)

    def test_random_code_with_planted_overlapping_secrets_round_trips(self):
        rng = random.Random(20260512)
        filler = ["", "def f(x):", "    return x + 1", "$a = 1;", "// note",
                  "class Foo {", "}", "import os", "y = [1, 2, 3]"]

        def plant():
            gh = "ghp_" + _rand(rng, 36)
            sk = "sk-" + _rand(rng, 40)
            conn = (f"postgres://u{_rand(rng, 4)}:{_rand(rng, 10)}"
                    f"@h{_rand(rng, 3)}/db")
            pw = _rand(rng, 12)
            ak = "AKIA" + _rand(rng, 16, string.ascii_uppercase + string.digits)
            shapes = [
                (f'password = "{conn}"', [conn]),
                (f"token = '{gh}'", [gh]),
                (f"'api_key' => '{sk}', 'x' => '{gh}'", [sk, gh]),
                (f'define("DB_PASSWORD", "{conn}");', [conn]),
                (f'{{...b, secret: "{sk}"}}', [sk]),
                (f'auth = "Bearer {sk}"', [sk]),
                (f'$u = "{gh}{ak}";', [gh, ak]),
                (f'"password": "{pw}", "k": "{ak}"', [pw, ak]),
            ]
            return rng.choice(shapes)

        for _ in range(150):
            lines, planted = [], []
            for _ in range(rng.randint(3, 12)):
                if rng.random() < 0.4:
                    line, secrets = plant()
                    lines.append(line)
                    planted += secrets
                else:
                    lines.append(rng.choice(filler))
            code = "\n".join(lines) + "\n"
            out, vault, blocked = _redact_str(code)
            with self.subTest(code=code):
                self.assertEqual(blocked, [])
                for s in planted:
                    self.assertNotIn(s, out)
                self.assertEqual(
                    heimdall.restore(out.encode(), vault).decode(), code)


if __name__ == "__main__":
    unittest.main()
