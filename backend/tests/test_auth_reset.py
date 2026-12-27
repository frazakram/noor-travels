import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import db
from app.api import auth
from app.core.limiter import limiter
from app.main import app
from app.services import mailer

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


class AuthResetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "a.db"
        with sqlite3.connect(self.path) as conn:
            conn.executescript((MIGRATIONS / "008_users_sqlite.sql").read_text())
            conn.executescript((MIGRATIONS / "016_auth_hardening_sqlite.sql").read_text())
        self.patches = [
            mock.patch.object(db, "SQLITE_PATH", self.path),
            mock.patch.object(db, "use_sqlite", return_value=True),
            mock.patch.object(auth, "use_sqlite", return_value=True),
            mock.patch.object(auth.mailer, "send_password_reset", side_effect=self._capture),
        ]
        for p in self.patches:
            p.start()
        limiter.enabled = False
        self.sent: list[tuple[str, str, str]] = []
        self.client = TestClient(app)
        r = self.client.post("/api/auth/signup", json={"email": "Ali@Example.com", "password": "old-password", "lang": "ur"})
        self.assertEqual(r.status_code, 200, r.text)
        self.old_token = r.json()["token"]

    def _capture(self, email, token, lang="en"):
        self.sent.append((email, token, lang))
        return True

    def tearDown(self):
        limiter.enabled = True
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def sql(self, query, params=()):
        with sqlite3.connect(self.path) as conn:
            return conn.execute(query, params).fetchall()

    def forgot(self, email="ali@example.com"):
        return self.client.post("/api/auth/forgot-password", json={"email": email})

    def me(self, token):
        return self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})

    def test_reset_happy_path_signs_in_and_changes_password(self):
        self.assertEqual(self.forgot().status_code, 204)
        email, token, lang = self.sent[0]
        self.assertEqual((email, lang), ("ali@example.com", "ur"))
        r = self.client.post("/api/auth/reset-password", json={"token": token, "password": "brand-new-pass"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.me(r.json()["token"]).status_code, 200)
        self.assertEqual(self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "brand-new-pass"}).status_code, 200)
        self.assertEqual(self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "old-password"}).status_code, 401)

    def test_only_a_hash_of_the_token_is_stored(self):
        self.forgot()
        token = self.sent[0][1]
        stored = [row[0] for row in self.sql("SELECT token_hash FROM password_resets")]
        self.assertEqual(len(stored), 1)
        self.assertNotIn(token, stored)

    def test_reset_token_is_single_use(self):
        self.forgot()
        token = self.sent[0][1]
        body = {"token": token, "password": "brand-new-pass"}
        self.assertEqual(self.client.post("/api/auth/reset-password", json=body).status_code, 200)
        self.assertEqual(self.client.post("/api/auth/reset-password", json={**body, "password": "another-pass-1"}).status_code, 400)

    def test_expired_token_is_rejected(self):
        self.forgot()
        token = self.sent[0][1]
        with mock.patch.object(auth.time, "time", return_value=time.time() + auth.RESET_TTL_SECONDS + 5):
            r = self.client.post("/api/auth/reset-password", json={"token": token, "password": "brand-new-pass"})
        self.assertEqual(r.status_code, 400)

    def test_wrong_token_is_rejected(self):
        self.forgot()
        r = self.client.post("/api/auth/reset-password", json={"token": "x" * 40, "password": "brand-new-pass"})
        self.assertEqual(r.status_code, 400)

    def test_reset_revokes_older_sessions(self):
        self.assertEqual(self.me(self.old_token).status_code, 200)
        self.forgot()
        self.client.post("/api/auth/reset-password", json={"token": self.sent[0][1], "password": "brand-new-pass"})
        self.assertEqual(self.me(self.old_token).status_code, 401)

    def test_tokens_without_a_version_keep_working_until_a_bump(self):
        legacy = auth._b64(b'{"uid": 1, "exp": %d}' % (int(time.time()) + 1000))
        sig = auth._b64(auth.hmac.new(auth._secret(), legacy.encode(), auth.hashlib.sha256).digest())
        self.assertEqual(self.me(f"{legacy}.{sig}").status_code, 200)

    def test_forgot_password_does_not_reveal_whether_an_account_exists(self):
        known, unknown = self.forgot("ali@example.com"), self.forgot("nobody@example.com")
        self.assertEqual((known.status_code, unknown.status_code), (204, 204))
        self.assertEqual(known.content, unknown.content)
        self.assertEqual([s[0] for s in self.sent], ["ali@example.com"])

    def test_a_second_request_within_a_minute_sends_nothing_new(self):
        self.forgot()
        self.forgot()
        self.assertEqual(len(self.sent), 1)

    def test_new_request_replaces_the_previous_token(self):
        self.forgot()
        first = self.sent[0][1]
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE password_resets SET expires_at = expires_at - 120")
        self.forgot()
        self.assertEqual(len(self.sent), 2)
        r = self.client.post("/api/auth/reset-password", json={"token": first, "password": "brand-new-pass"})
        self.assertEqual(r.status_code, 400)

    def test_short_new_password_is_rejected(self):
        self.forgot()
        r = self.client.post("/api/auth/reset-password", json={"token": self.sent[0][1], "password": "short"})
        self.assertEqual(r.status_code, 422)

    def test_account_locks_after_repeated_failures_even_with_the_right_password(self):
        bad = {"email": "ali@example.com", "password": "wrong-password"}
        for _ in range(auth.LOGIN_MAX_FAILURES):
            self.assertEqual(self.client.post("/api/auth/login", json=bad).status_code, 401)
        r = self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "old-password"})
        self.assertEqual(r.status_code, 429)
        self.assertIn("Retry-After", r.headers)

    def test_an_attacker_cannot_lock_the_owner_out_from_another_address(self):
        bad = {"email": "ali@example.com", "password": "wrong-password"}
        attacker = {"x-real-ip": "203.0.113.50"}
        owner = {"x-real-ip": "198.51.100.7"}
        for _ in range(auth.LOGIN_MAX_FAILURES):
            self.assertEqual(self.client.post("/api/auth/login", json=bad, headers=attacker).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/login", json=bad, headers=attacker).status_code, 429)
        ok = self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "old-password"}, headers=owner)
        self.assertEqual(ok.status_code, 200, ok.text)

    def test_guessing_spread_over_many_addresses_still_locks_the_account(self):
        bad = {"email": "ali@example.com", "password": "wrong-password"}
        with mock.patch.object(auth, "LOGIN_MAX_FAILURES_ACCOUNT", 6):
            for i in range(6):  # each address stays far below its own limit
                headers = {"x-real-ip": f"203.0.113.{i + 1}"}
                self.assertEqual(self.client.post("/api/auth/login", json=bad, headers=headers).status_code, 401)
            fresh = {"x-real-ip": "198.51.100.99"}
            locked = self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "old-password"}, headers=fresh)
            self.assertEqual(locked.status_code, 429)
            # Resetting the password is the owner's way back in, and clears every counter.
            self.forgot()
            r = self.client.post("/api/auth/reset-password", json={"token": self.sent[0][1], "password": "brand-new-pass"})
            self.assertEqual(r.status_code, 200, r.text)
            again = self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "brand-new-pass"}, headers=fresh)
            self.assertEqual(again.status_code, 200, again.text)

    def test_no_address_is_stored_in_login_attempts(self):
        self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "wrong-password"}, headers={"x-real-ip": "203.0.113.77"})
        stored = " ".join(str(r[0]) for r in self.sql("SELECT email FROM login_attempts"))
        self.assertNotIn("203.0.113.77", stored)

    def test_login_still_works_before_migration_016_creates_login_attempts(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("DROP TABLE login_attempts")
        bad = self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "wrong-password"})
        self.assertEqual(bad.status_code, 401)  # a failed login is still a clean 401, not a 500
        ok = self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "old-password"})
        self.assertEqual(ok.status_code, 200, ok.text)

    def test_lock_looks_identical_for_unknown_emails(self):
        bad = {"email": "ghost@example.com", "password": "wrong-password"}
        for _ in range(auth.LOGIN_MAX_FAILURES):
            self.assertEqual(self.client.post("/api/auth/login", json=bad).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/login", json=bad).status_code, 429)

    def test_lock_expires_and_success_clears_the_count(self):
        bad = {"email": "ali@example.com", "password": "wrong-password"}
        for _ in range(auth.LOGIN_MAX_FAILURES - 1):
            self.client.post("/api/auth/login", json=bad)
        ok = self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "old-password"})
        self.assertEqual(ok.status_code, 200)
        # This client's counter is cleared; the account-wide one is not (see the test below).
        self.assertEqual(self.sql("SELECT COUNT(*) FROM login_attempts WHERE email LIKE '%' || char(10) || '%'")[0][0], 0)
        for _ in range(auth.LOGIN_MAX_FAILURES):
            self.client.post("/api/auth/login", json=bad)
        with mock.patch.object(auth.time, "time", return_value=time.time() + auth.LOGIN_LOCK_SECONDS + 5):
            ok = self.client.post("/api/auth/login", json={"email": "ali@example.com", "password": "old-password"})
        self.assertEqual(ok.status_code, 200)

    def test_preferences_work_without_lazy_table_creation(self):
        headers = {"Authorization": f"Bearer {self.old_token}"}
        self.assertEqual(self.client.put("/api/auth/preferences", json={"prefs": {"a": 1}}, headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/api/auth/preferences", headers=headers).json()["prefs"], {"a": 1})


class MailerTest(unittest.TestCase):
    def test_bodies_exist_in_all_three_languages_and_carry_the_link(self):
        for lang in ("en", "ur", "hi"):
            subject, text = mailer.reset_message("https://x.test/r?token=abc", lang)
            self.assertTrue(subject)
            self.assertIn("https://x.test/r?token=abc", text)
        self.assertNotEqual(mailer.reset_message("l", "en"), mailer.reset_message("l", "ur"))

    def test_no_api_key_sends_nothing_and_does_not_raise(self):
        with mock.patch.object(mailer, "get_settings") as settings, mock.patch.object(mailer.httpx, "post") as post:
            settings.return_value.resend_api_key = ""
            settings.return_value.smtp_user = ""
            settings.return_value.smtp_password = ""
            settings.return_value.frontend_url = "http://localhost:3000"
            self.assertFalse(mailer.send_password_reset("a@b.co", "tok", "en"))
            post.assert_not_called()

    def test_sends_through_resend_with_the_reset_link(self):
        with mock.patch.object(mailer, "get_settings") as settings, mock.patch.object(mailer.httpx, "post") as post:
            settings.return_value.resend_api_key = "re_key"
            settings.return_value.smtp_user = ""
            settings.return_value.smtp_password = ""
            settings.return_value.mail_from = "Noor <n@x.test>"
            settings.return_value.frontend_url = "https://site.test/"
            self.assertTrue(mailer.send_password_reset("a@b.co", "tok", "hi"))
            kwargs = post.call_args.kwargs
            self.assertEqual(kwargs["json"]["to"], ["a@b.co"])
            self.assertIn("https://site.test/account/reset?token=tok", kwargs["json"]["text"])

    def _smtp_settings(self, settings, port=465):
        values = settings.return_value
        values.smtp_host, values.smtp_port = "smtp.gmail.com", port
        values.smtp_user, values.smtp_password = "noor@gmail.test", "app-password"
        values.resend_api_key = "re_key"  # SMTP wins when both are configured
        values.mail_from = "Noor Safar <onboarding@resend.dev>"
        values.frontend_url = "https://site.test"

    def test_sends_through_smtp_as_the_smtp_account_with_utf8_body(self):
        with mock.patch.object(mailer, "get_settings") as settings, \
                mock.patch.object(mailer.smtplib, "SMTP_SSL") as ssl, mock.patch.object(mailer.httpx, "post") as post:
            self._smtp_settings(settings)
            self.assertTrue(mailer.send_password_reset("a@b.co", "tok", "ur"))
            post.assert_not_called()
            server = ssl.return_value.__enter__.return_value
            server.login.assert_called_once_with("noor@gmail.test", "app-password")
            message = server.send_message.call_args.args[0]
            self.assertEqual(message["To"], "a@b.co")
            self.assertIn("noor@gmail.test", message["From"])  # Gmail rewrites any other sender
            self.assertIn("https://site.test/account/reset?token=tok", message.get_content())
            self.assertIn("نور سفر", message["Subject"] + message.get_content())

    def test_smtp_on_port_587_upgrades_with_starttls(self):
        with mock.patch.object(mailer, "get_settings") as settings, mock.patch.object(mailer.smtplib, "SMTP") as plain:
            self._smtp_settings(settings, port=587)
            self.assertTrue(mailer.send_password_reset("a@b.co", "tok", "en"))
            plain.return_value.__enter__.return_value.starttls.assert_called_once()

    def test_smtp_failure_is_reported_as_false_not_raised(self):
        with mock.patch.object(mailer, "get_settings") as settings, mock.patch.object(mailer.smtplib, "SMTP_SSL") as ssl:
            self._smtp_settings(settings)
            ssl.return_value.__enter__.return_value.login.side_effect = mailer.smtplib.SMTPAuthenticationError(535, b"bad")
            self.assertFalse(mailer.send_password_reset("a@b.co", "tok", "en"))


class TokenVersionTest(unittest.TestCase):
    def test_token_carries_its_version(self):
        self.assertEqual(auth.verify_token_payload(auth.issue_token(5, 3)), (5, 3))

    def test_revoked_when_version_differs(self):
        token = auth.issue_token(5, 1)
        with mock.patch.object(auth, "_current_token_version", return_value=2):
            self.assertIsNone(auth.verify_token_current(token))
        with mock.patch.object(auth, "_current_token_version", return_value=1):
            self.assertEqual(auth.verify_token_current(token), 5)
        with mock.patch.object(auth, "_current_token_version", return_value=None):
            self.assertIsNone(auth.verify_token_current(token))


if __name__ == "__main__":
    unittest.main()
