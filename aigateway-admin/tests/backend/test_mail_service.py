"""WP02 T007/T009/T010/T011/T012：系统邮件加密、模板渲染、异步投递、兼容接入、路由与本机 SMTP。"""

from __future__ import annotations

import importlib.util
import json
import os
import smtplib
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from fastapi import FastAPI

import server.main as admin_main
from server.auth import password_reset as password_reset_routes
from server.auth.store import AuthStore, LoginRateLimiter
from server.onboarding import crypto, mail, templates
from server.onboarding import mail_routes
from server.onboarding.crypto import (
    MIN_SECRET_KEY_LENGTH,
    MailSecretError,
    decrypt_secret,
    encrypt_secret,
    secret_key_available,
)
from server.onboarding.store import OnboardingStore
from server.system import alerts

SECRET_ENV = "ADMIN_MAIL_SECRET_KEY"
TEST_SECRET_KEY = "test-mail-secret-key-0123456789abcdef"  # test-only, never printed
TEST_SMTP_PASSWORD = "smtp-auth-password-9f3c2b7a"
TEST_TOKEN = "tok_test_secret_7d1e5b9a"
SAMPLE_PASSWORD = "StrongPassw0rd!"
PLACEHOLDER_KEY = "preview-token-not-real"


class FakeClock:
    def __init__(self, start=1_800_000_000.0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def now(self):
        return int(self.t)

    def advance(self, seconds: float):
        self.t += seconds


class OnboardingFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "admin.db")
        self.clock = FakeClock()
        auth = AuthStore(self.db_path, now_fn=self.clock)
        auth.initialize()
        self.store = OnboardingStore(self.db_path, now_fn=self.clock)
        self.env_patch = mock.patch.dict(os.environ, {SECRET_ENV: TEST_SECRET_KEY}, clear=False)
        self.env_patch.start()
        mail.clear_payloads()

    def tearDown(self):
        mail.stop_worker()
        mail.clear_payloads()
        self.env_patch.stop()
        self.tmp.cleanup()

    def save_settings(
        self,
        *,
        enabled: bool = True,
        host: str = "127.0.0.1",
        port: int = 2525,
        security: str = "none",
        username: str | None = None,
        password: str | None = None,
        from_address: str = "admin@example.com",
        from_name: str = "AI Gateway",
        reply_to: str | None = "support@example.com",
        public_base_url: str = "https://admin.example.com",
        site_name: str = "AI Gateway",
        support_email: str | None = "support@example.com",
    ) -> None:
        data: dict[str, object] = {
            "enabled": enabled,
            "host": host,
            "port": port,
            "security": security,
            "username": username,
            "from_address": from_address,
            "from_name": from_name,
            "reply_to": reply_to,
            "public_base_url": public_base_url,
            "site_name": site_name,
            "support_email": support_email,
        }
        if password:
            data["password_ciphertext"] = encrypt_secret(password)
        self.store.save_mail_settings(data, actor="test")

    def invitation_context(self, token: str = TEST_TOKEN) -> dict[str, str]:
        return {
            "site_name": "AI Gateway",
            "recipient_email": "recipient@example.com",
            "inviter_name": "管理员",
            "expires_at": "2026-12-31 12:00 UTC",
            "organization_name": "示例组织",
            "team_name": "",
            "role_name": "成员",
            "invitation_scope": "账号激活",
            "support_contact": "support@example.com",
            "support_email": "support@example.com",
            "token": token,
        }


@dataclass
class FakeMailSender:
    sent: list | None = None
    errors: list[str] | None = None
    event: threading.Event | None = None

    def __post_init__(self):
        if self.sent is None:
            self.sent = []
        if self.errors is None:
            self.errors = []
        if self.event is None:
            self.event = threading.Event()
        self.lock = threading.Lock()

    def send(self, message):
        with self.lock:
            if self.errors:
                code = self.errors.pop(0)
                raise mail.MailDeliveryError(code)
            self.sent.append(message)
        self.event.set()


class CryptoSecretTests(unittest.TestCase):
    def test_roundtrip_encrypt_decrypt_with_derived_key(self):
        env = {SECRET_ENV: TEST_SECRET_KEY}
        self.assertTrue(secret_key_available(env))
        first = encrypt_secret("s3cr3t-auth-code", env=env)
        second = encrypt_secret("s3cr3t-auth-code", env=env)
        self.assertNotEqual(first, second)
        self.assertEqual(decrypt_secret(first, env=env), "s3cr3t-auth-code")
        self.assertEqual(decrypt_secret(second, env=env), "s3cr3t-auth-code")
        self.assertNotIn("s3cr3t-auth-code", first)
        self.assertNotIn(TEST_SECRET_KEY, first)

    def test_env_whitespace_is_trimmed(self):
        env = {SECRET_ENV: "  " + TEST_SECRET_KEY + "\n"}
        self.assertTrue(secret_key_available(env))
        token = encrypt_secret("abc", env=env)
        self.assertEqual(decrypt_secret(token, env={SECRET_ENV: TEST_SECRET_KEY}), "abc")

    def test_missing_short_or_blank_key_fails_closed(self):
        self.assertGreaterEqual(MIN_SECRET_KEY_LENGTH, 32)
        with self.assertRaises(MailSecretError) as ctx:
            encrypt_secret("x", env={})
        self.assertEqual(ctx.exception.code, "mail_secret_key_unavailable")
        for bad in ("", "   ", TEST_SECRET_KEY[: MIN_SECRET_KEY_LENGTH - 1]):
            with self.subTest(bad_len=len(bad)):
                self.assertFalse(secret_key_available({SECRET_ENV: bad}))
                with self.assertRaises(MailSecretError) as ctx:
                    encrypt_secret("x", env={SECRET_ENV: bad})
                self.assertIn(ctx.exception.code, {"mail_secret_key_unavailable", "mail_secret_invalid"})

    def test_empty_plaintext_rejected(self):
        for bad in ("", None, 123):
            with self.subTest(bad=bad):
                with self.assertRaises(MailSecretError) as ctx:
                    encrypt_secret(bad, env={SECRET_ENV: TEST_SECRET_KEY})
                self.assertEqual(ctx.exception.code, "mail_secret_invalid")

    def test_tampered_ciphertext_and_rotated_key_fail_without_secret_in_message(self):
        env = {SECRET_ENV: TEST_SECRET_KEY}
        token = encrypt_secret(TEST_SMTP_PASSWORD, env=env)
        tampered = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
        with self.assertRaises(MailSecretError) as ctx:
            decrypt_secret(tampered, env=env)
        self.assertEqual(ctx.exception.code, "mail_secret_unreadable")
        self.assertNotIn(TEST_SECRET_KEY, str(ctx.exception))
        self.assertNotIn(TEST_SMTP_PASSWORD, str(ctx.exception))

        rotated = {SECRET_ENV: "another-mail-secret-key-0123456789abcdef"}
        with self.assertRaises(MailSecretError) as ctx:
            decrypt_secret(token, env=rotated)
        self.assertEqual(ctx.exception.code, "mail_secret_unreadable")
        self.assertNotIn("another-mail-secret-key", str(ctx.exception))

    def test_decrypt_rejects_malformed_values(self):
        env = {SECRET_ENV: TEST_SECRET_KEY}
        for bad in ("", None, 42, "not-a-fernet-token", "中文密文"):
            with self.subTest(bad=bad):
                with self.assertRaises(MailSecretError) as ctx:
                    decrypt_secret(bad, env=env)
                self.assertEqual(ctx.exception.code, "mail_secret_unreadable")


class MailEnqueueAndWorkerTests(OnboardingFixture):
    def test_enqueue_invite_renders_link_and_never_stores_token_or_body(self):
        self.save_settings()
        delivery = mail.enqueue_system_mail(
            self.store, "account_invite", " Recipient@Example.COM ",
            template_key="account_invite", context=self.invitation_context(),
            related_kind="invitation", related_id="inv-1",
        )
        self.assertEqual(delivery["status"], "pending")
        self.assertEqual(delivery["recipient_email"], "recipient@example.com")
        self.assertEqual(delivery["template_key"], "account_invite")
        self.assertEqual(delivery["template_version"], 1)
        self.assertEqual(delivery["related_kind"], "invitation")
        self.assertEqual(delivery["related_id"], "inv-1")
        payload = mail.get_pending_payload(delivery["id"])
        self.assertIsNotNone(payload)
        self.assertIn("https://admin.example.com/accept-invite#token=" + TEST_TOKEN, payload.html_body)
        self.assertIn("https://admin.example.com/accept-invite#token=" + TEST_TOKEN, payload.text_body)
        self.assertNotIn("evil", payload.html_body)
        db_bytes = Path(self.db_path).read_bytes()
        self.assertNotIn(TEST_TOKEN.encode(), db_bytes)
        self.assertNotIn(TEST_SMTP_PASSWORD.encode(), db_bytes)
        self.assertNotIn("https://admin.example.com/accept-invite".encode(), db_bytes)
        row = self.store.get_mail_delivery(delivery["id"])
        self.assertNotIn("html_body", row)
        self.assertNotIn("text_body", row)
        self.assertNotIn("context", row)

    def test_enqueue_requires_mail_service_enabled_and_secret_key(self):
        with self.assertRaises(mail.MailServiceError) as ctx:
            mail.enqueue_system_mail(
                self.store, "test", "a@example.com", context={"site_name": "AI Gateway"},
            )
        self.assertEqual(ctx.exception.code, "mail_not_configured")
        self.save_settings(enabled=False)
        with self.assertRaises(mail.MailServiceError) as ctx:
            mail.enqueue_system_mail(self.store, "test", "a@example.com", context={})
        self.assertEqual(ctx.exception.code, "mail_not_configured")

        self.save_settings(enabled=True)
        with mock.patch.dict(os.environ, {SECRET_ENV: ""}):
            with self.assertRaises(mail.MailServiceError) as ctx:
                mail.enqueue_system_mail(self.store, "test", "a@example.com", context={})
            self.assertEqual(ctx.exception.code, "mail_secret_key_unavailable")
            self.assertFalse(mail.system_mail_ready(self.store))

    def test_enqueue_invalid_recipient_fails_without_delivery(self):
        self.save_settings()
        for bad in ("", "not-an-email", "a@b"):
            with self.subTest(bad=bad):
                with self.assertRaises(mail.MailServiceError) as ctx:
                    mail.enqueue_system_mail(self.store, "test", bad, context={})
                self.assertEqual(ctx.exception.code, "invalid_recipient")
        self.assertEqual(self.store.list_mail_deliveries(mail_type="test"), [])

    def test_render_failure_marks_delivery_failed_and_does_not_send(self):
        self.save_settings()
        templates.init_default_templates(self.store, actor="system")
        context = self.invitation_context()
        context.pop("recipient_email")
        delivery = mail.enqueue_system_mail(
            self.store, "account_invite", "a@example.com",
            template_key="account_invite", context=context,
        )
        self.assertEqual(delivery["status"], "failed")
        self.assertEqual(delivery["last_error"], "mail_template_invalid")
        sender = FakeMailSender()
        self.assertIsNone(mail.run_delivery_once(self.store, sender=sender))
        self.assertEqual(sender.sent, [])

    def test_run_delivery_once_success_and_sender_fields(self):
        self.save_settings(username="smtp-user", password=TEST_SMTP_PASSWORD)
        delivery = mail.enqueue_system_mail(
            self.store, "account_invite", "a@example.com",
            template_key="account_invite", context=self.invitation_context(),
        )
        sender = FakeMailSender()
        result = mail.run_delivery_once(self.store, sender=sender)
        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["delivery_id"], delivery["id"])
        self.assertEqual(len(sender.sent), 1)
        message = sender.sent[0]
        self.assertEqual(message.recipient_email, "a@example.com")
        self.assertEqual(message.from_address, "admin@example.com")
        self.assertEqual(message.from_name, "AI Gateway")
        self.assertEqual(message.reply_to, "support@example.com")
        self.assertIn("[AI Gateway]", message.subject)
        self.assertIn("https://admin.example.com/accept-invite#token=" + TEST_TOKEN, message.html_body)
        sent = self.store.get_mail_delivery(delivery["id"])
        self.assertEqual(sent["status"], "sent")
        self.assertIsNotNone(sent["sent_at"])
        self.assertIsNone(sent["last_error"])
        self.assertEqual(sent["attempts"], 1)
        self.assertIsNone(mail.get_pending_payload(delivery["id"]))
        self.assertIsNone(mail.run_delivery_once(self.store, sender=sender))

    def test_failure_retries_with_backoff_then_succeeds(self):
        self.save_settings()
        delivery = mail.enqueue_system_mail(self.store, "test", "a@example.com", context={})
        failing = FakeMailSender(errors=["smtp_timeout"])
        result = mail.run_delivery_once(self.store, sender=failing)
        self.assertEqual(result["status"], "retry")
        self.assertEqual(result["error"], "smtp_timeout")
        row = self.store.get_mail_delivery(delivery["id"])
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["last_error"], "smtp_timeout")
        self.assertEqual(row["next_attempt_at"], self.clock.now() + mail.RETRY_BASE_SECONDS)
        # 未到下次时间不领取
        self.assertIsNone(mail.run_delivery_once(self.store, sender=failing))
        self.clock.advance(mail.RETRY_BASE_SECONDS)
        sender = FakeMailSender()
        result = mail.run_delivery_once(self.store, sender=sender)
        self.assertEqual(result["status"], "sent")
        row = self.store.get_mail_delivery(delivery["id"])
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(len(sender.sent), 1)

    def test_exponential_backoff_and_max_attempts_mark_failed(self):
        self.save_settings()
        delivery = mail.enqueue_system_mail(self.store, "test", "a@example.com", context={})
        sender = FakeMailSender(errors=["smtp_connect_failed"] * (mail.MAX_DELIVERY_ATTEMPTS + 2))
        delays = []
        for attempt in range(1, mail.MAX_DELIVERY_ATTEMPTS + 1):
            before = self.clock.now()
            result = mail.run_delivery_once(self.store, sender=sender)
            row = self.store.get_mail_delivery(delivery["id"])
            if attempt < mail.MAX_DELIVERY_ATTEMPTS:
                self.assertEqual(result["status"], "retry")
                self.assertEqual(row["status"], "pending")
                delay = row["next_attempt_at"] - before
                delays.append(delay)
                self.clock.advance(delay)
            else:
                self.assertEqual(result["status"], "failed")
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["attempts"], mail.MAX_DELIVERY_ATTEMPTS)
                self.assertEqual(row["last_error"], "smtp_connect_failed")
        self.assertTrue(all(b >= a for a, b in zip(delays, delays[1:])), delays)
        self.assertGreater(delays[-1], delays[0])
        self.assertIsNone(mail.run_delivery_once(self.store, sender=sender))

    def test_lease_prevents_double_send_and_expired_lease_is_reclaimed(self):
        self.save_settings()
        delivery = mail.enqueue_system_mail(self.store, "test", "a@example.com", context={})
        claimed = self.store.claim_mail_delivery(delivery["id"], lease_seconds=30)
        self.assertEqual(claimed["status"], "sending")
        sender = FakeMailSender()
        self.assertIsNone(mail.run_delivery_once(self.store, sender=sender))
        self.assertEqual(sender.sent, [])
        self.clock.advance(31)
        result = mail.run_delivery_once(self.store, sender=sender)
        self.assertEqual(result["status"], "sent")
        self.assertEqual(len(sender.sent), 1)

    def test_concurrent_workers_send_once(self):
        self.save_settings()
        delivery = mail.enqueue_system_mail(self.store, "test", "a@example.com", context={})
        barrier = threading.Barrier(2)
        sender = FakeMailSender()
        results = []
        errors = []

        def worker():
            try:
                barrier.wait(timeout=5)
                results.append(mail.run_delivery_once(self.store, sender=sender))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual(self.store.get_mail_delivery(delivery["id"])["status"], "sent")
        sent_results = [r for r in results if r is not None]
        self.assertEqual(len(sent_results), 1)

    def test_missing_payload_after_restart_fails_closed(self):
        self.save_settings()
        delivery = mail.enqueue_system_mail(self.store, "test", "a@example.com", context={})
        mail.clear_payloads()
        sender = FakeMailSender()
        result = mail.run_delivery_once(self.store, sender=sender)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "mail_content_unavailable")
        self.assertEqual(sender.sent, [])
        self.assertEqual(self.store.get_mail_delivery(delivery["id"])["last_error"], "mail_content_unavailable")

    def test_sender_from_settings_decrypts_and_fails_closed(self):
        self.save_settings(username="smtp-user", password=TEST_SMTP_PASSWORD)
        settings = self.store.get_mail_settings_internal()
        sender = mail.sender_from_settings(settings)
        self.assertEqual(sender.host, "127.0.0.1")
        self.assertEqual(sender.port, 2525)
        self.assertEqual(sender.username, "smtp-user")
        self.assertEqual(sender.password, TEST_SMTP_PASSWORD)
        self.assertEqual(sender.timeout, mail.SMTP_TIMEOUT_SECONDS)
        self.assertEqual(mail.SMTP_TIMEOUT_SECONDS, 10)

        with mock.patch.dict(os.environ, {SECRET_ENV: ""}):
            with self.assertRaises(MailSecretError) as ctx:
                mail.sender_from_settings(settings)
            self.assertEqual(ctx.exception.code, "mail_secret_key_unavailable")
        tampered = dict(settings, password_ciphertext="gAAAAA-corrupted")
        with self.assertRaises(MailSecretError) as ctx:
            mail.sender_from_settings(tampered)
        self.assertEqual(ctx.exception.code, "mail_secret_unreadable")

    def test_run_delivery_once_works_with_real_smtp_sender_against_closed_port(self):
        self.save_settings(port=self._closed_port())
        delivery = mail.enqueue_system_mail(self.store, "test", "a@example.com", context={})
        result = mail.run_delivery_once(self.store)
        self.assertEqual(result["status"], "retry")
        self.assertEqual(result["error"], "smtp_connect_failed")
        row = self.store.get_mail_delivery(delivery["id"])
        self.assertEqual(row["last_error"], "smtp_connect_failed")
        self.assertNotIn("Errno", str(row))

    @staticmethod
    def _closed_port() -> int:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        return port

    def test_worker_start_drains_queue_and_stop_is_idempotent(self):
        self.save_settings()
        sender = FakeMailSender()
        delivery = mail.enqueue_system_mail(self.store, "test", "a@example.com", context={})
        self.assertFalse(mail.worker_running())
        mail.start_worker(
            self.store,
            sender_factory=lambda store: sender,
            poll_interval=0.01,
        )
        self.assertTrue(mail.worker_running())
        thread_before = mail._WORKER_THREAD
        mail.start_worker(self.store, sender_factory=lambda store: sender, poll_interval=0.01)
        self.assertIs(mail._WORKER_THREAD, thread_before)
        self.assertTrue(sender.event.wait(timeout=3.0))
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self.store.get_mail_delivery(delivery["id"])["status"] == "sent":
                break
            time.sleep(0.01)
        self.assertEqual(self.store.get_mail_delivery(delivery["id"])["status"], "sent")
        mail.stop_worker(timeout=3.0)
        self.assertFalse(mail.worker_running())
        mail.stop_worker()
        self.assertFalse(mail.worker_running())


class SmtpSenderAndErrorMappingTests(unittest.TestCase):
    def _message(self):
        return mail.RenderedMail(
            delivery_id="mail_x",
            mail_type="test",
            recipient_email="to@example.com",
            from_address="from@example.com",
            from_name="AI Gateway",
            reply_to="reply@example.com",
            subject="测试主题",
            text_body="纯文本",
            html_body="<p>HTML</p>",
        )

    def test_error_classification(self):
        self.assertEqual(
            mail.classify_smtp_exception(smtplib.SMTPAuthenticationError(535, b"bad")),
            "smtp_auth_failed",
        )
        self.assertEqual(
            mail.classify_smtp_exception(smtplib.SMTPRecipientsRefused({"x": (550, b"no")})),
            "invalid_recipient",
        )
        self.assertEqual(mail.classify_smtp_exception(smtplib.SMTPConnectError(421, b"no")), "smtp_connect_failed")
        self.assertEqual(mail.classify_smtp_exception(OSError("refused")), "smtp_connect_failed")
        self.assertEqual(mail.classify_smtp_exception(TimeoutError("slow")), "smtp_timeout")
        self.assertEqual(mail.classify_smtp_exception(sock_timeout()), "smtp_timeout")
        self.assertEqual(mail.classify_smtp_exception(ssl.SSLError("handshake")), "smtp_tls_failed")
        self.assertEqual(mail.classify_smtp_exception(smtplib.SMTPNotSupportedError("no starttls")), "smtp_tls_failed")
        self.assertEqual(mail.classify_smtp_exception(RuntimeError("raw server text")), "smtp_send_failed")

    def test_build_message_sets_headers_and_alternatives(self):
        message = mail.build_email_message(self._message())
        self.assertEqual(message["Subject"], "测试主题")
        self.assertIn("from@example.com", message["From"])
        self.assertIn("AI Gateway", message["From"])
        self.assertEqual(message["Reply-To"], "reply@example.com")
        self.assertEqual(message["To"], "to@example.com")
        self.assertEqual(message.get_content_type(), "multipart/alternative")
        text_part = message.get_body(preferencelist=("plain",))
        html_part = message.get_body(preferencelist=("html",))
        self.assertEqual(text_part.get_content().strip(), "纯文本")
        self.assertEqual(html_part.get_content().strip(), "<p>HTML</p>")

    def test_subject_newline_rejected_before_sending(self):
        bad = mail.RenderedMail(
            delivery_id="mail_y", mail_type="test", recipient_email="to@example.com",
            from_address="from@example.com", from_name="AI Gateway", reply_to=None,
            subject="ok\r\nBcc: evil@example.com", text_body="x", html_body="<p>x</p>",
        )
        with self.assertRaises(mail.MailDeliveryError) as ctx:
            mail.build_email_message(bad)
        self.assertEqual(ctx.exception.code, "mail_template_invalid")

    def test_from_name_control_chars_rejected_before_sending(self):
        bad = mail.RenderedMail(
            delivery_id="mail_z", mail_type="test", recipient_email="to@example.com",
            from_address="from@example.com", from_name="AI Gateway\r\nBcc: evil@example.com",
            reply_to=None, subject="主题", text_body="x", html_body="<p>x</p>",
        )
        with self.assertRaises(mail.MailDeliveryError) as ctx:
            mail.build_email_message(bad)
        self.assertEqual(ctx.exception.code, "mail_template_invalid")

    def test_smtp_sender_maps_auth_and_timeout_errors(self):
        sender = mail.SmtpMailSender(
            host="127.0.0.1", port=2525, security="none", username="u", password="p",
            from_address="from@example.com", from_name="AI Gateway", reply_to=None, timeout=10,
        )
        fake = mock.MagicMock()
        fake.__enter__.return_value = fake
        fake.__exit__.return_value = False
        fake.login.side_effect = smtplib.SMTPAuthenticationError(535, b"bad credentials")
        with mock.patch.object(smtplib, "SMTP", return_value=fake):
            with self.assertRaises(mail.MailDeliveryError) as ctx:
                sender.send(self._message())
        self.assertEqual(ctx.exception.code, "smtp_auth_failed")

        fake2 = mock.MagicMock()
        fake2.__enter__.return_value = fake2
        fake2.__exit__.return_value = False
        fake2.send_message.side_effect = TimeoutError("timed out")
        with mock.patch.object(smtplib, "SMTP", return_value=fake2):
            with self.assertRaises(mail.MailDeliveryError) as ctx:
                sender.send(self._message())
        self.assertEqual(ctx.exception.code, "smtp_timeout")

    def test_starttls_and_ssl_modes_use_context(self):
        for security in ("ssl", "starttls"):
            sender = mail.SmtpMailSender(
                host="127.0.0.1", port=2525, security=security, username=None, password=None,
                from_address="from@example.com", from_name="", reply_to=None, timeout=10,
            )
            cls_name = "SMTP_SSL" if security == "ssl" else "SMTP"
            fake = mock.MagicMock()
            fake.__enter__.return_value = fake
            fake.__exit__.return_value = False
            with self.subTest(security=security), mock.patch.object(smtplib, cls_name, return_value=fake) as patched:
                sender.send(self._message())
                self.assertTrue(patched.called)
                if security == "starttls":
                    fake.starttls.assert_called_once()
                    _, kwargs = fake.starttls.call_args
                    self.assertIsInstance(kwargs.get("context"), ssl.SSLContext)


def sock_timeout():
    return socket.timeout("timed out")


def _load_fake_smtp_module():
    script = Path(__file__).resolve().parents[2] / "scripts" / "fake-smtp.py"
    spec = importlib.util.spec_from_file_location("fake_smtp_under_test", script)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


class FakeSmtpServerTests(OnboardingFixture):
    def test_fake_smtp_class_receives_message_and_does_not_log_secrets(self):
        module = _load_fake_smtp_module()
        mailbox = Path(self.tmp.name) / "mailbox.jsonl"
        captured_out = []
        server = module.FakeSmtpServer(("127.0.0.1", 0), mailbox_path=str(mailbox), log_fn=captured_out.append)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            self.save_settings(port=port, username=None, password=None)
            delivery = mail.enqueue_system_mail(
                self.store, "account_invite", "recipient@example.com",
                template_key="account_invite", context=self.invitation_context(),
            )
            result = mail.run_delivery_once(self.store)
            self.assertEqual(result["status"], "sent")
            row = self.store.get_mail_delivery(delivery["id"])
            self.assertEqual(row["status"], "sent")
            records = [json.loads(line) for line in mailbox.read_text(encoding="utf-8").splitlines() if line]
            self.assertEqual(len(records), 1)
            rec = records[0]
            self.assertEqual(rec["mail_from"], "admin@example.com")
            self.assertEqual(rec["rcpt_to"], ["recipient@example.com"])
            self.assertEqual(rec["subject"], "[AI Gateway] 邀请你加入管理面")
            self.assertIn("https://admin.example.com/accept-invite#token=" + TEST_TOKEN, rec["html"])
            self.assertIn("https://admin.example.com/accept-invite#token=" + TEST_TOKEN, rec["text"])
            self.assertNotIn(TEST_TOKEN, "".join(captured_out))
            self.assertNotIn(TEST_SMTP_PASSWORD, "".join(captured_out))
            self.assertNotIn(TEST_TOKEN, json.dumps(row, ensure_ascii=False))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_fake_smtp_cli_accepts_chunked_message_and_cleans_up(self):
        script = Path(__file__).resolve().parents[2] / "scripts" / "fake-smtp.py"
        port_file = Path(self.tmp.name) / "port.txt"
        mailbox = Path(self.tmp.name) / "mailbox-cli.jsonl"
        proc = subprocess.Popen(
            [
                sys.executable, str(script),
                "--port", "0",
                "--port-file", str(port_file),
                "--mailbox", str(mailbox),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            port = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                if port_file.exists():
                    raw = port_file.read_text(encoding="utf-8").strip()
                    if raw.isdigit():
                        port = int(raw)
                        break
                time.sleep(0.02)
            self.assertIsNotNone(port, "fake SMTP did not publish a port")
            self.save_settings(port=port, username=None, password=None)
            mail.enqueue_system_mail(
                self.store, "account_invite", "recipient@example.com",
                template_key="account_invite", context=self.invitation_context(),
            )
            result = mail.run_delivery_once(self.store)
            self.assertEqual(result["status"], "sent")
            deadline = time.monotonic() + 5.0
            records = []
            while time.monotonic() < deadline:
                if mailbox.exists():
                    lines = [l for l in mailbox.read_text(encoding="utf-8").splitlines() if l.strip()]
                    if lines:
                        records = [json.loads(line) for line in lines]
                        break
                time.sleep(0.02)
            self.assertEqual(len(records), 1)
            self.assertIn(TEST_TOKEN, records[0]["raw"])
            proc.terminate()
            stdout, stderr = proc.communicate(timeout=5)
            self.assertNotIn(TEST_TOKEN, stdout + stderr)
            self.assertNotIn(TEST_SMTP_PASSWORD, stdout + stderr)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_fake_smtp_handles_abrupt_client_disconnect(self):
        module = _load_fake_smtp_module()
        mailbox = Path(self.tmp.name) / "mailbox-abrupt.jsonl"
        server = module.FakeSmtpServer(("127.0.0.1", 0), mailbox_path=str(mailbox), log_fn=lambda _: None)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            for _ in range(2):
                with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
                    sock.sendall(b"EHLO test\r\n")
                    sock.recv(1024)
                    sock.sendall(b"MAIL FROM:<a@example.com>\r\n")
                    sock.close()
            # 服务仍可继续处理正常会话
            with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
                sock.sendall(b"EHLO test\r\nQUIT\r\n")
                received = b""
                while b"221" not in received:
                    chunk = sock.recv(1024)
                    if not chunk:
                        break
                    received += chunk
                self.assertIn(b"221", received)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class PasswordResetIntegrationTests(OnboardingFixture):
    def setUp(self):
        super().setUp()
        self.account, invite = self.store.create_account("ext.user", "external", "外部用户", created_by="bootstrap")
        self.store.accept_invite(invite["token"], SAMPLE_PASSWORD)
        self.store.set_account_email(self.account["id"], "ext-user@example.com", verified=True)
        self.app = FastAPI()
        self.app.include_router(password_reset_routes.router)
        self.patches = [
            mock.patch.object(admin_main, "_get_auth_store", return_value=self.store),
            mock.patch.object(admin_main, "ADMIN_DB", self.db_path),
            mock.patch.object(password_reset_routes, "_FORGOT_LIMITER", LoginRateLimiter(window_seconds=900, limit=50, lock_seconds=900)),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = None

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        super().tearDown()

    def _post(self, path: str, json_body: dict | None = None):
        import asyncio

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test") as client:
                return await client.post(path, json=json_body)

        return asyncio.run(run())

    def _legacy_channel(self):
        return {"id": "ch-mail", "kind": "email", "config": {"host": "smtp.legacy", "to": ["ops@example.com"]}}

    def test_forgot_password_uses_system_mail_when_enabled(self):
        self.save_settings()
        with mock.patch.object(alerts, "deliver_once", side_effect=AssertionError("legacy path should not run")):
            response = self._request_forgot()
        self.assertEqual(response.status_code, 200, response.text)
        deliveries = self.store.list_mail_deliveries(mail_type="password_reset")
        self.assertEqual(len(deliveries), 1)
        delivery = deliveries[0]
        self.assertEqual(delivery["recipient_email"], "ext-user@example.com")
        self.assertEqual(delivery["status"], "pending")
        sender = FakeMailSender()
        self.assertEqual(mail.run_delivery_once(self.store, sender=sender)["status"], "sent")
        message = sender.sent[0]
        self.assertIn("https://admin.example.com/reset-password#token=", message.text_body)
        self.assertIn("https://admin.example.com/reset-password#token=", message.html_body)
        token = message.text_body.split("reset-password#token=", 1)[1].split()[0]
        self.assertTrue(len(token) >= 20)
        db_bytes = Path(self.db_path).read_bytes()
        self.assertNotIn(token.encode(), db_bytes)
        self.assertNotIn("reset-password#token=".encode(), db_bytes)
        events = self.store.list_auth_events(limit=20, event="password_reset_requested")
        self.assertTrue(events)
        self.assertNotIn(token, json.dumps(events, ensure_ascii=False))

    def test_forgot_password_falls_back_to_legacy_channel_when_disabled(self):
        calls = []

        def fake_deliver(channel, event):
            calls.append((channel, event))
            return None

        with mock.patch.object(password_reset_routes, "_email_channel", return_value=self._legacy_channel()), \
                mock.patch.object(alerts, "deliver_once", side_effect=fake_deliver):
            response = self._request_forgot()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.store.list_mail_deliveries(), [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]["id"], "ch-mail")
        self.assertIn("/reset-password#token=", calls[0][1]["detail"]["link"])
        self.assertIn("expires_minutes", calls[0][1]["detail"])

    def test_forgot_password_fails_closed_to_legacy_when_key_unavailable(self):
        self.save_settings(username="smtp-user", password=TEST_SMTP_PASSWORD)
        calls = []

        def fake_deliver(channel, event):
            calls.append((channel, event))
            return None

        with mock.patch.dict(os.environ, {SECRET_ENV: ""}), \
                mock.patch.object(password_reset_routes, "_email_channel", return_value=self._legacy_channel()), \
                mock.patch.object(alerts, "deliver_once", side_effect=fake_deliver):
            response = self._request_forgot()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.store.list_mail_deliveries(), [])
        self.assertEqual(len(calls), 1)

    def test_admin_reset_link_system_mail_and_manual_fallback(self):
        self.save_settings()
        with mock.patch.object(admin_main, "_session", return_value={"account_id": "admin-1", "session_id": "sess-1", "login_name": "root"}):
            response = self._post(f"/api/auth/accounts/{self.account['id']}/reset-link")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["delivered"])
        self.assertTrue(body["link"].startswith("/reset-password#token="))
        deliveries = self.store.list_mail_deliveries(mail_type="password_reset")
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0]["recipient_email"], "ext-user@example.com")

        # 关闭系统邮件且无旧渠道 -> 人工链接，不报错
        self.store.save_mail_settings({"enabled": False}, actor="test")
        with mock.patch.object(admin_main, "_session", return_value={"account_id": "admin-1", "session_id": "sess-1", "login_name": "root"}), \
                mock.patch.object(password_reset_routes, "_email_channel", return_value=None):
            response = self._post(f"/api/auth/accounts/{self.account['id']}/reset-link")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["delivered"])
        self.assertTrue(response.json()["link"].startswith("/reset-password#token="))

    def _request_forgot(self):
        return self._post("/api/auth/forgot-password", {"login_name": "ext.user"})


class AlertsIntegrationTests(OnboardingFixture):
    def _email_channel(self, to):
        return {
            "id": "ch-email",
            "kind": "email",
            "name": "email",
            "config": {
                "host": "smtp.legacy",
                "port": 465,
                "from": "legacy@example.com",
                "to": list(to),
                "password_ref": "LEGACY_SMTP_PASSWORD",
            },
        }

    def test_deliver_once_prefers_system_mail_when_enabled_and_dedupes(self):
        self.save_settings()
        event = {
            "title": "配额阈值告警",
            "detail": {
                "login_name": "u@example.com",
                "recipients": ["B@example.com", "b@example.com", "c@example.com"],
            },
        }
        channel = self._email_channel(["a@example.com", "A@EXAMPLE.COM", "b@example.com"])
        with mock.patch.object(alerts, "_send_email", side_effect=AssertionError("legacy smtp should not run")):
            error = alerts.deliver_once(channel, event, admin_db=self.db_path)
        self.assertIsNone(error)
        deliveries = self.store.list_mail_deliveries(mail_type="alert")
        self.assertEqual(
            sorted(d["recipient_email"] for d in deliveries),
            ["a@example.com", "b@example.com", "c@example.com"],
        )
        sender = FakeMailSender()
        for _ in range(3):
            self.assertEqual(mail.run_delivery_once(self.store, sender=sender)["status"], "sent")
        self.assertEqual(len(sender.sent), 3)
        for message in sender.sent:
            self.assertIn("配额阈值告警", message.text_body)
            self.assertEqual(message.from_address, "admin@example.com")
        db_bytes = Path(self.db_path).read_bytes()
        self.assertNotIn(TEST_SMTP_PASSWORD.encode(), db_bytes)

    def test_deliver_once_uses_legacy_channel_when_system_mail_disabled(self):
        calls = []
        with mock.patch.object(alerts, "_send_email", side_effect=lambda config, recipients, event: calls.append((config, list(recipients), event))):
            error = alerts.deliver_once(self._email_channel(["a@example.com"]), {"title": "t", "detail": {"recipients": ["b@example.com"]}}, admin_db=self.db_path)
        self.assertIsNone(error)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], ["b@example.com"])
        self.assertEqual(self.store.list_mail_deliveries(), [])

    def test_deliver_once_fails_closed_to_legacy_when_key_unavailable(self):
        self.save_settings(username="smtp-user", password=TEST_SMTP_PASSWORD)
        calls = []
        with mock.patch.dict(os.environ, {SECRET_ENV: ""}), \
                mock.patch.object(alerts, "_send_email", side_effect=lambda *a, **k: calls.append(a)):
            error = alerts.deliver_once(self._email_channel(["a@example.com"]), {"title": "t", "detail": {}}, admin_db=self.db_path)
        self.assertIsNone(error)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.list_mail_deliveries(), [])

    def test_notify_security_event_routes_email_channel_to_system_mail(self):
        self.save_settings()
        conn = self.store._connect()
        try:
            alerts._ensure_default_rules(conn)
            conn.execute(
                "INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at) "
                "VALUES ('email-ch','email','email',?,1,'t','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')",
                (json.dumps({"host": "smtp.legacy", "from": "legacy@example.com", "to": ["ops@example.com"], "password_ref": "LEGACY_PASS"}),),
            )
            conn.execute(
                "UPDATE alert_rules SET enabled=1, channel_ids_json=? WHERE id='security-default'",
                (json.dumps(["email-ch"]),),
            )
        finally:
            conn.close()
        import asyncio

        with mock.patch.object(alerts, "_send_email", side_effect=AssertionError("legacy smtp should not run")):
            asyncio.run(
                alerts.notify_security_event(
                    self.db_path, "你的密码已修改", {"login_name": "u@example.com"}, account_login="u@example.com",
                )
            )
        deliveries = self.store.list_mail_deliveries(mail_type="alert")
        self.assertEqual(
            sorted(d["recipient_email"] for d in deliveries),
            ["ops@example.com", "u@example.com"],
        )


class MailRoutesTests(OnboardingFixture):
    def setUp(self):
        super().setUp()
        self.app = FastAPI()
        self.app.include_router(mail_routes.router)
        account, invite = self.store.create_account("admin", "internal", "Admin", created_by="bootstrap")
        self.store.accept_invite(invite["token"], SAMPLE_PASSWORD)
        session = self.store.create_session(account["id"])
        self.ctx = {
            "account_id": account["id"],
            "session_id": session["id"],
            "login_name": "admin",
        }
        self.patches = [
            mock.patch.object(admin_main, "_get_auth_store", return_value=self.store),
            mock.patch.object(admin_main, "_session", return_value=self.ctx),
            mock.patch.object(admin_main, "ADMIN_DB", self.db_path),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = None

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        super().tearDown()

    def _reauth(self, action: str, target: str | None = "") -> dict:
        issued = self.store.issue_reauth_token(
            self.ctx["account_id"], self.ctx["session_id"], "onboarding", f"{action}:{target or ''}",
        )
        return {"x-reauth-token": issued["token"]}

    def _call_sync(self, method: str, path: str, **kwargs):
        import asyncio

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(run())

    def test_get_and_put_mail_settings_redacted(self):
        self.save_settings(username="smtp-user", password=TEST_SMTP_PASSWORD)
        response = self._call_sync("GET", "/api/onboarding/mail")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["password_configured"])
        self.assertTrue(body["secret_key_available"])
        for forbidden in ("password", "password_ciphertext", "password_plaintext"):
            self.assertNotIn(forbidden, body)
        self.assertNotIn(TEST_SMTP_PASSWORD, response.text)

        # 无 reauth
        denied = self._call_sync("PUT", "/api/onboarding/mail", json={"site_name": "New"})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["error"], "reauth_required")

        # 错误 target -> scope mismatch
        wrong = self._call_sync(
            "PUT", "/api/onboarding/mail", json={"site_name": "New"},
            headers=self._reauth("mail.settings", target="other"),
        )
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(wrong.json()["error"], "reauth_scope_mismatch")

        headers = self._reauth("mail.settings", target="1")
        updated = self._call_sync(
            "PUT", "/api/onboarding/mail",
            json={"site_name": "New Site", "password": "new-smtp-password-123"},
            headers=headers,
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        new_body = updated.json()
        self.assertEqual(new_body["site_name"], "New Site")
        self.assertTrue(new_body["password_configured"])
        self.assertNotIn("password", new_body)
        self.assertNotIn("new-smtp-password-123", updated.text)
        internal = self.store.get_mail_settings_internal()
        self.assertTrue(internal["password_ciphertext"])
        self.assertNotEqual(internal["password_ciphertext"], "new-smtp-password-123")
        self.assertEqual(decrypt_secret(internal["password_ciphertext"]), "new-smtp-password-123")
        db_bytes = Path(self.db_path).read_bytes()
        self.assertNotIn(b"new-smtp-password-123", db_bytes)

        # 重复使用同一 reauth token
        reused = self._call_sync(
            "PUT", "/api/onboarding/mail", json={"site_name": "Again"}, headers=headers,
        )
        self.assertEqual(reused.status_code, 403)
        self.assertEqual(reused.json()["error"], "reauth_consumed")

        # 空密码保留密文
        kept = self._call_sync(
            "PUT", "/api/onboarding/mail", json={"password": ""},
            headers=self._reauth("mail.settings", target="1"),
        )
        self.assertEqual(kept.status_code, 200, kept.text)
        self.assertEqual(
            self.store.get_mail_settings_internal()["password_ciphertext"], internal["password_ciphertext"],
        )
        cleared = self._call_sync(
            "PUT", "/api/onboarding/mail", json={"enabled": False, "clear_password": True},
            headers=self._reauth("mail.settings", target="1"),
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertFalse(cleared.json()["password_configured"])

    def test_put_mail_settings_validation_and_secret_key_failure(self):
        headers = lambda: self._reauth("mail.settings", target="1")  # noqa: E731
        cases = [
            ({"port": 70000}, "port"),
            ({"port": 0}, "port"),
            ({"security": "plain"}, "security"),
            ({"public_base_url": "ftp://admin.example.com"}, "public_base_url"),
            ({"public_base_url": "https://admin.example.com?x=1"}, "public_base_url"),
            ({"public_base_url": "https://admin.example.com/#frag"}, "public_base_url"),
            ({"from_address": "not-an-email"}, "from_address"),
            ({"from_name": "AI Gateway\r\nBcc: evil@example.com"}, "from_name"),
            ({"reply_to": "bad"}, "reply_to"),
            ({"support_email": "bad"}, "support_email"),
            ({"enabled": True, "host": "", "port": 2525, "from_address": "a@example.com", "public_base_url": "https://admin.example.com"}, "host"),
        ]
        for payload, field in cases:
            with self.subTest(payload=payload):
                response = self._call_sync("PUT", "/api/onboarding/mail", json=payload, headers=headers())
                self.assertEqual(response.status_code, 422, response.text)
                body = response.json()
                self.assertEqual(body["error"], "invalid_mail_settings")
                self.assertIn(field, body.get("fields", {}))
        self.assertEqual(self.store.get_mail_settings()["enabled"], False)

        with mock.patch.dict(os.environ, {SECRET_ENV: ""}):
            response = self._call_sync(
                "PUT", "/api/onboarding/mail",
                json={"enabled": True, "host": "127.0.0.1", "port": 2525, "from_address": "a@example.com", "public_base_url": "https://admin.example.com"},
                headers=headers(),
            )
            self.assertIn(response.status_code, (409, 422), response.text)
            self.assertEqual(response.json()["error"], "mail_secret_key_unavailable")
            self.assertFalse(self.store.get_mail_settings()["enabled"])

            self.save_settings()
            test_resp = self._call_sync(
                "POST", "/api/onboarding/mail/test", json={"to": "a@example.com"},
                headers=self._reauth("mail.test", target="1"),
            )
            self.assertEqual(test_resp.status_code, 409)
            self.assertEqual(test_resp.json()["error"], "mail_secret_key_unavailable")

    def test_mail_test_enqueues_delivery(self):
        self.save_settings()
        response = self._call_sync(
            "POST", "/api/onboarding/mail/test", json={"to": "target@example.com"},
            headers=self._reauth("mail.test", target="1"),
        )
        self.assertEqual(response.status_code, 202, response.text)
        body = response.json()
        self.assertEqual(body["delivery"]["status"], "pending")
        delivery = self.store.get_mail_delivery(body["delivery"]["id"])
        self.assertEqual(delivery["mail_type"], "test")
        self.assertEqual(delivery["recipient_email"], "target@example.com")
        bad = self._call_sync(
            "POST", "/api/onboarding/mail/test", json={"to": "bad"},
            headers=self._reauth("mail.test", target="1"),
        )
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(bad.json()["error"], "invalid_recipient")

    def test_templates_list_save_preview_reset_and_test(self):
        self.save_settings()
        listing = self._call_sync("GET", "/api/onboarding/mail/templates")
        self.assertEqual(listing.status_code, 200, listing.text)
        data = listing.json()
        self.assertEqual({t["template_key"] for t in data["templates"]}, set(templates.TEMPLATE_KEYS))
        self.assertIn("allowed_variables", data)
        self.assertEqual(data["limits"]["subject"], 200)
        self.assertIn("default", data["templates"][0])
        self.assertNotIn("password", listing.text)

        # 需要 reauth；target 为模板 key
        denied = self._call_sync("PUT", "/api/onboarding/mail/templates/account_invite", json={})
        self.assertEqual(denied.status_code, 403)
        invalid = self._call_sync(
            "PUT", "/api/onboarding/mail/templates/account_invite",
            json={"subject": "s", "html_body": "<script>x</script>{{invitation_link}}", "text_body": templates.default_templates()["account_invite"]["text_body"]},
            headers=self._reauth("mail.template", target="account_invite"),
        )
        self.assertEqual(invalid.status_code, 422, invalid.text)
        invalid_body = invalid.json()
        self.assertEqual(invalid_body["error"], "invalid_mail_template")
        self.assertEqual(invalid_body["field"], "html_body")
        self.assertTrue(invalid_body.get("message"))
        self.assertEqual(self.store.get_mail_template("account_invite")["version"], 1)

        default = templates.default_templates()["account_invite"]
        saved = self._call_sync(
            "PUT", "/api/onboarding/mail/templates/account_invite",
            json={"subject": "[{{site_name}}] 新主题", "html_body": default["html_body"], "text_body": default["text_body"]},
            headers=self._reauth("mail.template", target="account_invite"),
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["version"], 2)

        unknown = self._call_sync(
            "PUT", "/api/onboarding/mail/templates/nope",
            json={"subject": "s", "html_body": default["html_body"], "text_body": default["text_body"]},
            headers=self._reauth("mail.template", target="nope"),
        )
        self.assertEqual(unknown.status_code, 404)

        # 预览不落库、不发送
        preview = self._call_sync(
            "POST", "/api/onboarding/mail/templates/account_invite/preview",
            json={
                "subject": "[{{site_name}}] 预览",
                "html_body": default["html_body"],
                "text_body": default["text_body"],
                "sample": {
                    "site_name": "<b>Site</b>",
                    "invitation_link": "https://evil.example/steal",
                    "token": PLACEHOLDER_KEY,
                    "recipient_email": "a@example.com\r\nBcc: x@y.com",
                },
            },
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        pbody = preview.json()
        self.assertNotIn("evil.example", pbody["html"])
        self.assertIn("https://admin.example.com/accept-invite#token=" + PLACEHOLDER_KEY, pbody["html"])
        self.assertIn("&lt;b&gt;Site&lt;/b&gt;", pbody["html"])
        self.assertNotIn("\r", pbody["text"])
        self.assertEqual(self.store.get_mail_template("account_invite")["version"], 2)
        self.assertEqual(self.store.list_mail_deliveries(), [])

        # 恢复默认生成新版本
        reset = self._call_sync(
            "POST", "/api/onboarding/mail/templates/account_invite/reset",
            headers=self._reauth("mail.template", target="account_invite"),
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertEqual(reset.json()["version"], 3)
        self.assertEqual(reset.json()["subject"], default["subject"])
        versions = [v["version"] for v in self.store.get_mail_template_versions("account_invite")]
        self.assertEqual(versions, [3, 2, 1])

        # 测试发送使用当前版本
        test_send = self._call_sync(
            "POST", "/api/onboarding/mail/templates/account_invite/test",
            json={"to": "user@example.com"},
            headers=self._reauth("mail.template", target="account_invite"),
        )
        self.assertEqual(test_send.status_code, 202, test_send.text)
        delivery = self.store.get_mail_delivery(test_send.json()["delivery"]["id"])
        self.assertEqual(delivery["mail_type"], "test")
        self.assertEqual(delivery["template_key"], "account_invite")
        self.assertEqual(delivery["template_version"], 3)

    def test_deliveries_list_and_retry(self):
        self.save_settings()
        failed = self.store.enqueue_mail_delivery("test", "fail@example.com", related_kind="invitation", related_id="inv-9")
        self.store.claim_mail_delivery(failed["id"])
        self.store.mark_mail_delivery_failed(failed["id"], "smtp_auth_failed")
        pending = self.store.enqueue_mail_delivery("test", "pending@example.com")
        sent = self.store.enqueue_mail_delivery("test", "sent@example.com")
        claimed = self.store.claim_mail_delivery(sent["id"])
        self.store.mark_mail_delivery_sent(claimed["id"])

        listing = self._call_sync("GET", "/api/onboarding/deliveries?status=failed&related_kind=invitation&related_id=inv-9&limit=10&offset=0")
        self.assertEqual(listing.status_code, 200, listing.text)
        body = listing.json()
        self.assertEqual([d["id"] for d in body["deliveries"]], [failed["id"]])
        row = body["deliveries"][0]
        for forbidden in ("recipient_email_secret", "html_body", "text_body", "context", "token"):
            self.assertNotIn(forbidden, row)
        self.assertNotIn(TEST_TOKEN, listing.text)

        missing_reauth = self._call_sync("POST", f"/api/onboarding/deliveries/{failed['id']}/retry")
        self.assertEqual(missing_reauth.status_code, 403)
        not_failed = self._call_sync(
            "POST", f"/api/onboarding/deliveries/{pending['id']}/retry",
            headers=self._reauth("mail.delivery", target=pending["id"]),
        )
        self.assertEqual(not_failed.status_code, 409)
        missing = self._call_sync(
            "POST", "/api/onboarding/deliveries/nope/retry",
            headers=self._reauth("mail.delivery", target="nope"),
        )
        self.assertEqual(missing.status_code, 404)
        retried = self._call_sync(
            "POST", f"/api/onboarding/deliveries/{failed['id']}/retry",
            headers=self._reauth("mail.delivery", target=failed["id"]),
        )
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["delivery"]["status"], "pending")
        self.assertEqual(self.store.get_mail_delivery(failed["id"])["status"], "pending")


if __name__ == "__main__":
    unittest.main()
