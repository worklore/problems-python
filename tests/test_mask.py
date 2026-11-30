"""Masking: the Node SDK's redact cases, ported, plus the broader patterns
and email addresses."""
import time
import unittest

from problems_report import redact, scrub

# Key-shaped fixtures are assembled at runtime so secret scanners don't flag them.
SK_ANT = "-".join(["sk-ant", "abcd-efgh-ijkl-mnop-qrst"])
AWS_KEY = "".join(["AKIA", "IOSFODNN7EXAMPLE"])
SLACK = "-".join(["xoxb", "1234567890-abc"])
STRIPE = "_".join(["sk", "live", "51HxAbCdEfGhIjKlMnOp"])
WEBHOOK = "_".join(["whsec", "MfKQ9r8GKYqrTwjUPD8ILPZIo2La"])
GOOGLE = "".join(["AIza", "SyA1234567890abcdefghijklmnopqrstuv"])
PASSWORD = "hunter2" + "pass"


def pem(line):
    return f"-----{line} {'PRIVATE KEY'}-----"


class TestSdkRedactCases(unittest.TestCase):
    def test_bearer(self):
        out = redact("Authorization: Bearer abc123.def456")
        self.assertNotIn("abc123", out)
        self.assertIn("[REDACTED]", out)

    def test_sk_and_sk_ant(self):
        out = redact(f"key sk-abcdefghijklmnop123 and {SK_ANT}")
        self.assertNotIn("sk-abcdefghijklmnop123", out)
        self.assertNotIn(SK_ANT, out)

    def test_jwt_github_aws_slack(self):
        out = redact(f"eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig ghp_abcdefghijklmnopqrst12345 {AWS_KEY} xox b {SLACK}")
        for s in ("eyJhbGciOiJIUzI1NiJ9", "ghp_", AWS_KEY, SLACK):
            self.assertNotIn(s, out)

    def test_keeps_the_label(self):
        out = redact('api_key: "supersecretvalue123"')
        self.assertIn("api_key", out)
        self.assertNotIn("supersecretvalue123", out)

    def test_exact_outputs(self):
        cases = [
            (f"connect mysql://admin:{PASSWORD}@db.internal:3306/app failed",
             "connect mysql://admin:[REDACTED]@db.internal:3306/app failed"),
            (f"card declined: {STRIPE}", "card declined: [REDACTED]"),
            (f"webhook {WEBHOOK}", "webhook [REDACTED]"),
            (f"key {GOOGLE} rejected", "key [REDACTED] rejected"),
            (f"{pem('BEGIN RSA')}\nMIIEowIBAAKCAQEAuvW\nab+/=\n{pem('END RSA')}\nafter", "[REDACTED]\nafter"),
            (f"{pem('BEGIN')}\nMIIEvQIBADANBgkq", "[REDACTED]"),
            ('DATABASE_PASSWORD="s3cretvalue!x"', 'DATABASE_PASSWORD="[REDACTED]"'),
            ("client_secret=abcdefgh12345678&grant_type=x", "client_secret=[REDACTED]&grant_type=x"),
            ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCY", "AWS_SECRET_ACCESS_KEY=[REDACTED]"),
            ('{"password":"hunter2hunter2","user":"bob"}', '{"password":"[REDACTED]","user":"bob"}'),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(redact(text), expected)

    def test_clean_text_untouched(self):
        for text in ("HTTP 500 on POST /v1/widgets: quota exceeded",
                     "See https://example.com:8080/path@foo and user@example.com",
                     "password reset failed for user"):
            self.assertEqual(redact(text), text)

    def test_stays_linear_on_inputs_built_to_backtrack(self):
        for text in ("-eyJ" * 8192, "eyJa." * 6553, "mysql://" + "a" * 32760, "secret_" * 4681,
                     "password_" + "a" * 32760, pem("BEGIN") * 1213, "a" * 32000 + "@" + "b" * 32000,
                     "bearer " * 4681, "x." * 16000 + "@"):
            t0 = time.perf_counter()
            scrub(text)
            self.assertLess(time.perf_counter() - t0, 0.5, text[:20])


class TestBroaderPatterns(unittest.TestCase):
    def test_extra_keys(self):
        for secret in ("ASIA" + "ABCDEFGHIJKLMNOP",
                       "sk-proj_" + "a1b2c3d4" * 5,
                       "pk_live_" + "A1b2C3d4" * 3,
                       "123456789:AA" + "abcdefghij" * 3 + "abc",
                       "BEARER " + "x" * 30):
            with self.subTest(secret=secret[:10]):
                self.assertNotIn(secret[-12:], scrub(f"failed with {secret} today"))

    def test_auth_token_keeps_its_label(self):
        self.assertEqual(scrub("auth_token=abcdefgh12345678"), "auth_token=[REDACTED]")


class TestScrub(unittest.TestCase):
    def test_masks_secrets_and_emails(self):
        msg = scrub("failed for jane@example.com with sk-" + "x" * 40)
        self.assertNotIn("jane@example.com", msg)
        self.assertNotIn("x" * 40, msg)

    def test_takes_anything(self):
        self.assertEqual(scrub(None), "")
        self.assertEqual(scrub(404), "404")


if __name__ == "__main__":
    unittest.main()
