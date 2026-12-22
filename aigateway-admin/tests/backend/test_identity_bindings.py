"""WP10：外部身份绑定底座测试（协议、注册表、绑定仓储与防锁死、范围守卫）。

全部使用标准库 unittest 与内存 fake provider，不访问网络，不依赖真实身份提供商。
"""

from __future__ import annotations

import ast
import pathlib
import sqlite3
import tempfile
import threading
import unittest
from dataclasses import asdict
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from server.auth.store import AuthError, AuthStore, utc_iso
from server.onboarding import identities
from server.onboarding.identities import (
    IdentityBindingService,
    IdentityProviderAdapter,
    IdentityProviderRegistry,
    ProviderError,
    ProviderIdentity,
    ProviderPublicInfo,
    build_default_registry,
    can_auto_provision,
    eligible_email,
    normalize_provider_email,
)
from server.onboarding.store import OnboardingStore

PASSWORD = "StrongPassw0rd!"


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def now(self) -> int:
        return int(self.t)

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeProvider:
    """内存 fake provider：只实现协议，不引入 HTTP/SDK，不访问网络。"""

    def __init__(
        self,
        provider_id: str,
        *,
        display_name: str = "",
        icon: str | None = None,
        identity: ProviderIdentity | None = None,
        expected_code: str | None = "callback-code",
        fail_with: ProviderError | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.display_name = display_name or provider_id
        self.icon = icon
        self._identity = identity
        self._expected_code = expected_code
        self._fail_with = fail_with
        self._issued_states: dict[str, str | None] = {}
        self._consumed_states: set[str] = set()

    def authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        nonce: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        if not state or not redirect_uri:
            raise ValueError("state and redirect_uri are required")
        self._issued_states[state] = nonce
        params: dict[str, str] = {"state": state, "redirect_uri": redirect_uri}
        if nonce is not None:
            params["nonce"] = nonce
        if code_challenge is not None:
            params["code_challenge"] = code_challenge
        return f"https://fake.example/{self.provider_id}/authorize?{urlencode(params)}"

    async def exchange_callback(
        self,
        *,
        code: str,
        redirect_uri: str,
        expected_state: str,
        expected_nonce: str | None = None,
        code_verifier: str | None = None,
    ) -> ProviderIdentity:
        if self._fail_with is not None:
            raise self._fail_with
        if not isinstance(code, str) or not code:
            raise ProviderError("missing_callback_code")
        if not expected_state or expected_state not in self._issued_states:
            raise ProviderError("state_invalid")
        if expected_state in self._consumed_states:
            raise ProviderError("state_replayed")
        issued_nonce = self._issued_states[expected_state]
        if expected_nonce != issued_nonce:
            raise ProviderError("nonce_mismatch")
        if self._expected_code is not None and code != self._expected_code:
            raise ProviderError("code_invalid")
        if not redirect_uri:
            raise ProviderError("missing_redirect_uri")
        self._consumed_states.add(expected_state)
        if self._identity is not None:
            return self._identity
        return ProviderIdentity(
            provider=self.provider_id,
            subject=f"subject-{code}",
            email=None,
            email_verified=False,
        )


# ── T055：协议、结果模型、邮箱资格与注册表 ────────────────────


class ProviderIdentityTests(unittest.TestCase):
    def test_identity_normalizes_email_and_rejects_empty_provider_or_subject(self):
        identity = ProviderIdentity(
            provider="feishu",
            subject="sub-1",
            email="  User@Example.COM  ",
            email_verified=True,
            display_name="  Alice  ",
        )
        self.assertEqual(identity.provider, "feishu")
        self.assertEqual(identity.subject, "sub-1")
        self.assertEqual(identity.email, "user@example.com")
        self.assertEqual(identity.display_name, "Alice")
        with self.assertRaises(ValueError):
            ProviderIdentity(provider="", subject="sub-1", email=None, email_verified=False)
        with self.assertRaises(ValueError):
            ProviderIdentity(provider="feishu", subject="   ", email=None, email_verified=False)

    def test_eligible_email_requires_verified_valid_email_and_never_uses_subject(self):
        verified = ProviderIdentity(
            provider="feishu", subject="sub-1", email="User@Example.COM",
            email_verified=True,
        )
        self.assertEqual(eligible_email(verified), "user@example.com")
        self.assertTrue(can_auto_provision(verified))

        unverified = ProviderIdentity(
            provider="feishu", subject="sub-1", email="user@example.com",
            email_verified=False,
        )
        self.assertIsNone(eligible_email(unverified))
        self.assertFalse(can_auto_provision(unverified))

        missing = ProviderIdentity(
            provider="feishu", subject="user@example.com", email=None,
            email_verified=True,
        )
        self.assertIsNone(eligible_email(missing))
        self.assertFalse(can_auto_provision(missing))

        invalid = ProviderIdentity(
            provider="feishu", subject="sub-1", email="not-an-email",
            email_verified=True,
        )
        self.assertIsNone(invalid.email)
        self.assertIsNone(eligible_email(invalid))
        self.assertFalse(can_auto_provision(invalid))

    def test_normalize_provider_email_handles_empty_and_invalid(self):
        self.assertEqual(normalize_provider_email("  User@Example.COM "), "user@example.com")
        self.assertIsNone(normalize_provider_email(None))
        self.assertIsNone(normalize_provider_email(""))
        self.assertIsNone(normalize_provider_email("   "))
        self.assertIsNone(normalize_provider_email("bad@@example.com"))
        self.assertIsNone(normalize_provider_email(123))  # type: ignore[arg-type]

    def test_provider_error_is_stable_and_does_not_carry_raw_values(self):
        error = ProviderError("state_mismatch", retryable=True)
        self.assertEqual(error.code, "state_mismatch")
        self.assertTrue(error.retryable)
        self.assertEqual(str(error), "state_mismatch")
        self.assertNotIn("secret", repr(error))
        self.assertEqual(ProviderError("", retryable=False).code, "provider_error")
        self.assertEqual(ProviderError("bad\ncode").code, "provider_error")
        self.assertIsInstance(error, Exception)


class RegistryTests(unittest.TestCase):
    def test_register_get_public_providers_and_case_exact_isolation(self):
        registry = IdentityProviderRegistry()
        first = FakeProvider("feishu", display_name="飞书", icon="feishu.svg")
        second = FakeProvider("entra", display_name="Entra", icon=None)
        registry.register(first)
        registry.register(second)

        self.assertIs(registry.get("feishu"), first)
        self.assertIs(registry.get("entra"), second)
        self.assertIsNone(registry.get("dingtalk"))
        self.assertIsNone(registry.get("FEISHU"))
        self.assertIsNone(registry.get(""))

        public = registry.public_providers()
        self.assertEqual(
            public,
            [
                ProviderPublicInfo(provider_id="entra", display_name="Entra", icon=None),
                ProviderPublicInfo(provider_id="feishu", display_name="飞书", icon="feishu.svg"),
            ],
        )
        for item in public:
            self.assertEqual(set(asdict(item)), {"provider_id", "display_name", "icon"})

    def test_duplicate_and_invalid_provider_ids_are_rejected(self):
        registry = IdentityProviderRegistry()
        registry.register(FakeProvider("feishu"))
        with self.assertRaises(ProviderError) as ctx:
            registry.register(FakeProvider("feishu"))
        self.assertEqual(ctx.exception.code, "provider_already_registered")
        self.assertIs(registry.get("feishu"), registry.get("feishu"))
        for bad in ("", "   ", " padded ", "bad\nid"):
            with self.subTest(provider_id=bad):
                with self.assertRaises(ProviderError) as ctx:
                    registry.register(FakeProvider(bad))
                self.assertEqual(ctx.exception.code, "invalid_provider_id")
        self.assertEqual(len(registry.public_providers()), 1)

    def test_concurrent_register_allows_only_one_winner(self):
        registry = IdentityProviderRegistry()
        barrier = threading.Barrier(4)
        outcomes: list[str] = []

        def worker() -> None:
            barrier.wait()
            try:
                registry.register(FakeProvider("feishu"))
            except ProviderError as exc:
                outcomes.append(exc.code)
            else:
                outcomes.append("registered")

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count("registered"), 1, outcomes)
        self.assertEqual(outcomes.count("provider_already_registered"), 3, outcomes)

    def test_default_registry_is_empty_and_not_shared(self):
        first = build_default_registry()
        second = build_default_registry()
        self.assertIsNot(first, second)
        self.assertEqual(first.public_providers(), [])
        self.assertIsNone(first.get("dingtalk"))
        first.register(FakeProvider("feishu"))
        self.assertEqual(second.public_providers(), [])
        self.assertIsNone(second.get("feishu"))

    def test_fake_provider_satisfies_protocol(self):
        provider = FakeProvider("feishu")
        self.assertIsInstance(provider, IdentityProviderAdapter)


# ── T057：fake provider 契约与故障隔离 ────────────────────────


class FakeProviderContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_authorization_url_contains_state_nonce_redirect_and_pkce(self):
        provider = FakeProvider("feishu")
        url = provider.authorization_url(
            state="state-1",
            redirect_uri="https://admin.example/api/sso/feishu/callback",
            nonce="nonce-1",
            code_challenge="challenge-1",
        )
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(query["state"], ["state-1"])
        self.assertEqual(query["nonce"], ["nonce-1"])
        self.assertEqual(query["redirect_uri"], ["https://admin.example/api/sso/feishu/callback"])
        self.assertEqual(query["code_challenge"], ["challenge-1"])

    async def test_exchange_callback_returns_identity_and_rejects_replay(self):
        identity = ProviderIdentity(
            provider="feishu", subject="sub-1", email="user@example.com", email_verified=True,
        )
        provider = FakeProvider("feishu", identity=identity, expected_code="secret-code")
        provider.authorization_url(
            state="state-1",
            redirect_uri="https://admin.example/callback",
            nonce="nonce-1",
        )
        result = await provider.exchange_callback(
            code="secret-code",
            redirect_uri="https://admin.example/callback",
            expected_state="state-1",
            expected_nonce="nonce-1",
            code_verifier="verifier-1",
        )
        self.assertEqual(result, identity)

        with self.assertRaises(ProviderError) as ctx:
            await provider.exchange_callback(
                code="secret-code",
                redirect_uri="https://admin.example/callback",
                expected_state="state-1",
                expected_nonce="nonce-1",
            )
        self.assertEqual(ctx.exception.code, "state_replayed")
        self.assertNotIn("secret-code", str(ctx.exception))
        self.assertNotIn("state-1", repr(ctx.exception))

    async def test_exchange_callback_rejects_mismatch_without_leaking_values(self):
        provider = FakeProvider("entra", expected_code="expected-code")
        provider.authorization_url(
            state="issued-state",
            redirect_uri="https://admin.example/callback",
            nonce="issued-nonce",
        )
        cases = [
            (dict(code="", expected_state="issued-state", expected_nonce="issued-nonce"), "missing_callback_code"),
            (dict(code="secret-code", expected_state="wrong-state", expected_nonce="issued-nonce"), "state_invalid"),
            (dict(code="secret-code", expected_state="issued-state", expected_nonce="wrong-nonce"), "nonce_mismatch"),
            (dict(code="secret-code", expected_state="issued-state", expected_nonce="issued-nonce"), "code_invalid"),
        ]
        for kwargs, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                with self.assertRaises(ProviderError) as ctx:
                    await provider.exchange_callback(
                        redirect_uri="https://admin.example/callback", **kwargs,
                    )
                error = ctx.exception
                self.assertEqual(error.code, expected_code)
                self.assertFalse(error.retryable)
                for sensitive in ("secret-code", "wrong-state", "wrong-nonce", "issued-state"):
                    self.assertNotIn(sensitive, str(error))
                    self.assertNotIn(sensitive, repr(error))

    async def test_provider_failure_is_isolated_from_other_providers(self):
        registry = IdentityProviderRegistry()
        failing = FakeProvider(
            "broken", fail_with=ProviderError("upstream_unreachable", retryable=True),
        )
        healthy = FakeProvider("healthy", identity=ProviderIdentity(
            provider="healthy", subject="sub-h", email=None, email_verified=False,
        ))
        registry.register(failing)
        registry.register(healthy)
        failing.authorization_url(state="s-bad", redirect_uri="https://admin.example/callback")
        with self.assertRaises(ProviderError) as ctx:
            await registry.get("broken").exchange_callback(
                code="code", redirect_uri="https://admin.example/callback", expected_state="s-bad",
            )
        self.assertEqual(ctx.exception.code, "upstream_unreachable")
        self.assertTrue(ctx.exception.retryable)
        self.assertIs(registry.get("healthy"), healthy)
        self.assertIs(registry.get("broken"), failing)

        healthy.authorization_url(state="s-good", redirect_uri="https://admin.example/callback")
        result = await registry.get("healthy").exchange_callback(
            code="callback-code", redirect_uri="https://admin.example/callback", expected_state="s-good",
        )
        self.assertEqual(result.subject, "sub-h")
        self.assertEqual({item.provider_id for item in registry.public_providers()}, {"broken", "healthy"})

    async def test_unverified_email_identity_is_not_auto_provision_eligible(self):
        provider = FakeProvider(
            "feishu",
            identity=ProviderIdentity(
                provider="feishu", subject="user@example.com", email="user@example.com",
                email_verified=False,
            ),
        )
        provider.authorization_url(state="state-u", redirect_uri="https://admin.example/callback")
        identity = await provider.exchange_callback(
            code="callback-code", redirect_uri="https://admin.example/callback",
            expected_state="state-u",
        )
        self.assertIsNone(eligible_email(identity))
        self.assertFalse(can_auto_provision(identity))


# ── T056：绑定仓储封装、唯一约束与防锁死 ──────────────────────


class IdentityBindingTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "admin.db")
        self.clock = FakeClock()
        self.auth_store = AuthStore(self.db_path, now_fn=self.clock)
        self.auth_store.initialize()
        self.store = OnboardingStore(self.db_path, now_fn=self.clock)
        self.service = IdentityBindingService(self.store)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def raw_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def create_account(self, login: str, *, with_password: bool = True, active: bool = True) -> str:
        account, invite = self.auth_store.create_account(login, "internal", login.title(), created_by="bootstrap")
        account_id = account["id"]
        if with_password:
            self.auth_store.accept_invite(invite["token"], PASSWORD)
        elif active:
            conn = self.raw_conn()
            try:
                conn.execute(
                    "UPDATE admin_accounts SET status='active', password_hash=NULL WHERE id=?",
                    (account_id,),
                )
                conn.commit()
            finally:
                conn.close()
        return account_id

    def set_status(self, account_id: str, status: str) -> None:
        conn = self.raw_conn()
        try:
            conn.execute("UPDATE admin_accounts SET status=? WHERE id=?", (status, account_id))
            conn.commit()
        finally:
            conn.close()


class IdentityBindingServiceTests(IdentityBindingTestCase):
    def test_bind_get_list_and_unbind(self):
        account_id = self.create_account("alice")
        binding = self.service.bind(
            "feishu", "sub-1", account_id,
            email_at_provider="User@Example.COM",
            verified_at="2026-01-01T00:00:00Z",
        )
        self.assertEqual(binding["provider"], "feishu")
        self.assertEqual(binding["external_subject"], "sub-1")
        self.assertEqual(binding["account_id"], account_id)
        self.assertEqual(binding["email_at_provider"], "user@example.com")
        self.assertEqual(binding["verified_at"], "2026-01-01T00:00:00Z")
        self.assertNotIn("token", binding)

        self.assertEqual(self.service.get("feishu", "sub-1"), binding)
        self.assertIsNone(self.service.get("feishu", "missing"))
        self.assertEqual(self.service.list_for_account(account_id), [binding])

        self.service.bind("entra", "sub-2", account_id)
        listed = self.service.list_for_account(account_id)
        self.assertEqual([item["provider"] for item in listed], ["entra", "feishu"])

        self.assertTrue(self.service.unbind("feishu", "sub-1"))
        self.assertIsNone(self.service.get("feishu", "sub-1"))
        self.assertEqual(len(self.service.list_for_account(account_id)), 1)
        with self.assertRaises(AuthError) as ctx:
            self.service.unbind("feishu", "sub-1")
        self.assertEqual(ctx.exception.code, "identity_not_found")
        self.assertEqual(ctx.exception.status, 404)

    def test_bind_identity_from_provider_identity(self):
        account_id = self.create_account("bob")
        verified = ProviderIdentity(
            provider="feishu", subject="sub-v", email=" User@Example.COM ",
            email_verified=True,
        )
        binding = self.service.bind_identity(verified, account_id)
        self.assertEqual(binding["provider"], "feishu")
        self.assertEqual(binding["external_subject"], "sub-v")
        self.assertEqual(binding["email_at_provider"], "user@example.com")
        self.assertEqual(binding["verified_at"], utc_iso(self.clock.now()))

        other_account = self.create_account("carol")
        unverified = ProviderIdentity(
            provider="feishu", subject="sub-u", email="other@example.com",
            email_verified=False,
        )
        unverified_binding = self.service.bind_identity(unverified, other_account)
        self.assertEqual(unverified_binding["email_at_provider"], "other@example.com")
        self.assertIsNone(unverified_binding["verified_at"])

    def test_bind_conflicts_validate_and_map_to_stable_errors(self):
        first = self.create_account("dave")
        second = self.create_account("erin")
        self.service.bind("feishu", "sub-1", first)

        with self.assertRaises(AuthError) as ctx:
            self.service.bind("feishu", "sub-1", second)
        self.assertEqual(ctx.exception.code, "identity_already_bound")
        self.assertEqual(ctx.exception.status, 409)

        with self.assertRaises(AuthError) as ctx:
            self.service.bind("feishu", "sub-2", first)
        self.assertEqual(ctx.exception.code, "identity_account_conflict")
        self.assertEqual(ctx.exception.status, 409)

        with self.assertRaises(AuthError) as ctx:
            self.service.bind("feishu", "sub-3", "missing-account")
        self.assertEqual(ctx.exception.code, "account_not_found")
        self.assertEqual(ctx.exception.status, 404)

        for provider, subject in (("", "sub-4"), ("   ", "sub-4"), ("feishu", ""), ("feishu", " ")):
            with self.subTest(provider=provider, subject=subject):
                with self.assertRaises(AuthError) as ctx:
                    self.service.bind(provider, subject, first)
                self.assertEqual(ctx.exception.code, "invalid_identity")

    def test_provider_and_subject_matching_is_case_sensitive_exact(self):
        account_id = self.create_account("frank")
        self.service.bind("feishu", "Sub-1", account_id)
        self.assertIsNone(self.service.get("FEISHU", "Sub-1"))
        self.assertIsNone(self.service.get("feishu", "sub-1"))
        self.service.bind("Feishu", "sub-2", account_id)
        self.assertEqual(
            [item["provider"] for item in self.service.list_for_account(account_id)],
            ["Feishu", "feishu"],
        )

    def test_concurrent_bind_same_identity_has_single_winner(self):
        first = self.create_account("grace")
        second = self.create_account("heidi")
        barrier = threading.Barrier(2)
        outcomes: list[str] = []

        def worker(account_id: str) -> None:
            barrier.wait()
            try:
                IdentityBindingService(self.store).bind("feishu", "same-subject", account_id)
            except AuthError as exc:
                outcomes.append(exc.code)
            else:
                outcomes.append("bound")

        threads = [
            threading.Thread(target=worker, args=(first,)),
            threading.Thread(target=worker, args=(second,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count("bound"), 1, outcomes)
        self.assertEqual(outcomes.count("identity_already_bound"), 1, outcomes)
        winner = self.service.get("feishu", "same-subject")
        self.assertIsNotNone(winner)
        self.assertIn(winner["account_id"], (first, second))

    def test_unbind_allowed_when_password_remains(self):
        account_id = self.create_account("ivan")
        self.service.bind("feishu", "sub-1", account_id)
        methods = self.service.remaining_login_methods(account_id)
        self.assertTrue(methods["password_usable"])
        self.assertEqual(methods["external_identities_usable"], 1)
        self.assertEqual(methods["total"], 2)

        remaining = self.service.remaining_login_methods(account_id, exclude=("feishu", "sub-1"))
        self.assertTrue(remaining["password_usable"])
        self.assertEqual(remaining["external_identities_usable"], 0)
        self.assertEqual(remaining["total"], 1)

        self.assertTrue(self.service.can_unbind("feishu", "sub-1"))
        self.assertTrue(self.service.unbind("feishu", "sub-1"))
        self.assertEqual(self.service.list_for_account(account_id), [])
        after = self.service.remaining_login_methods(account_id)
        self.assertEqual(after["total"], 1)
        self.assertTrue(after["password_usable"])

    def test_unbind_refuses_last_login_method_without_password(self):
        account_id = self.create_account("judy", with_password=False, active=True)
        self.service.bind("feishu", "sub-1", account_id)
        methods = self.service.remaining_login_methods(account_id)
        self.assertFalse(methods["password_usable"])
        self.assertEqual(methods["external_identities_usable"], 1)
        self.assertEqual(methods["total"], 1)
        self.assertFalse(self.service.can_unbind("feishu", "sub-1"))

        with self.assertRaises(AuthError) as ctx:
            self.service.unbind("feishu", "sub-1")
        self.assertEqual(ctx.exception.code, "last_login_method")
        self.assertEqual(ctx.exception.status, 409)
        self.assertIsNotNone(self.service.get("feishu", "sub-1"))
        self.assertEqual(len(self.service.list_for_account(account_id)), 1)

        self.service.bind("entra", "sub-2", account_id)
        self.assertTrue(self.service.can_unbind("feishu", "sub-1"))
        self.assertTrue(self.service.unbind("feishu", "sub-1"))
        self.assertFalse(self.service.can_unbind("entra", "sub-2"))
        with self.assertRaises(AuthError) as ctx:
            self.service.unbind("entra", "sub-2")
        self.assertEqual(ctx.exception.code, "last_login_method")
        self.assertIsNotNone(self.service.get("entra", "sub-2"))

    def test_disabled_account_cannot_count_password_or_identity_as_login_method(self):
        account_id = self.create_account("kate")
        self.service.bind("feishu", "sub-1", account_id)
        self.service.bind("entra", "sub-2", account_id)
        self.set_status(account_id, "disabled")

        methods = self.service.remaining_login_methods(account_id)
        self.assertEqual(methods["account_status"], "disabled")
        self.assertFalse(methods["password_usable"])
        self.assertEqual(methods["external_identities_usable"], 0)
        self.assertEqual(methods["total"], 0)
        self.assertFalse(self.service.can_unbind("feishu", "sub-1"))
        with self.assertRaises(AuthError) as ctx:
            self.service.unbind("feishu", "sub-1")
        self.assertEqual(ctx.exception.code, "last_login_method")
        self.assertEqual(len(self.service.list_for_account(account_id)), 2)

    def test_invited_account_without_password_cannot_unbind_last_identity(self):
        account_id = self.create_account("liam", with_password=False, active=False)
        self.service.bind("feishu", "sub-1", account_id)
        methods = self.service.remaining_login_methods(account_id)
        self.assertEqual(methods["account_status"], "invited")
        self.assertEqual(methods["total"], 0)
        with self.assertRaises(AuthError) as ctx:
            self.service.unbind("feishu", "sub-1")
        self.assertEqual(ctx.exception.code, "last_login_method")

    def test_concurrent_unbind_keeps_at_least_one_login_method(self):
        account_id = self.create_account("mallory", with_password=False, active=True)
        self.service.bind("feishu", "sub-1", account_id)
        self.service.bind("entra", "sub-2", account_id)
        barrier = threading.Barrier(2)
        outcomes: list[str] = []

        def worker(provider: str, subject: str) -> None:
            barrier.wait()
            try:
                IdentityBindingService(self.store).unbind(provider, subject)
            except AuthError as exc:
                outcomes.append(exc.code)
            else:
                outcomes.append("unbound")

        threads = [
            threading.Thread(target=worker, args=("feishu", "sub-1")),
            threading.Thread(target=worker, args=("entra", "sub-2")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count("unbound"), 1, outcomes)
        self.assertEqual(outcomes.count("last_login_method"), 1, outcomes)
        self.assertEqual(len(self.service.list_for_account(account_id)), 1)

    def test_missing_account_and_missing_identity_errors(self):
        with self.assertRaises(AuthError) as ctx:
            self.service.remaining_login_methods("missing-account")
        self.assertEqual(ctx.exception.code, "account_not_found")
        with self.assertRaises(AuthError) as ctx:
            self.service.can_unbind("feishu", "missing")
        self.assertEqual(ctx.exception.code, "identity_not_found")
        self.assertEqual(self.service.list_for_account("missing-account"), [])


# ── T058：V1.5 范围守卫 ────────────────────────────────────────


class ScopeGuardTests(unittest.TestCase):
    def test_identities_module_does_not_import_real_providers_or_http_clients(self):
        source = pathlib.Path(identities.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                imported.append(module)
                imported.extend(f"{module}.{alias.name}" for alias in node.names)
        forbidden = (
            "dingtalk", "feishu", "entra", "oidc", "saml",
            "httpx", "requests", "aiohttp", "urllib3", "socket",
        )
        for name in imported:
            with self.subTest(imported=name):
                lowered = name.lower()
                for token in forbidden:
                    self.assertNotIn(token, lowered)

    def test_docstring_documents_v16_follow_ups_without_claiming_sso_from_v15(self):
        doc = identities.__doc__ or ""
        for phrase in ("V1.6", "state", "审计"):
            self.assertIn(phrase, doc)

    def test_main_app_exposes_v16_sso_routes_without_secret_paths(self):
        """V1.5 已完成底座；V1.6 有意挂载 SSO 路由，但路径不得暴露 secret/token。"""
        import server.main as main

        paths = sorted(main.app.openapi().get("paths", {}))
        expected = {
            "/api/auth/sso/providers",
            "/api/auth/sso/{provider}/start",
            "/api/auth/sso/{provider}/callback",
            "/api/auth/sso/identities",
            "/api/auth/sso/bind/{provider}/start",
            "/api/auth/sso/identities/{provider}",
            "/api/auth/accounts/{account_id}/identities",
            "/api/auth/accounts/{account_id}/identities/{provider}",
        }
        self.assertTrue(expected.issubset(set(paths)), sorted(expected - set(paths)))
        for path in paths:
            lowered = path.lower()
            with self.subTest(path=path):
                self.assertNotIn("secret", lowered)
                self.assertNotIn("token", lowered)
                self.assertNotIn("authorization_code", lowered)


if __name__ == "__main__":
    unittest.main()
