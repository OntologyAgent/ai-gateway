"""WP02：钉钉/飞书/Entra/通用 OIDC 适配器契约测试（无网络）。"""

from __future__ import annotations

import base64
import json
import unittest
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from server.onboarding.identities import ProviderError
from server.onboarding.sso_providers import (
    DingTalkAdapter,
    EntraOidcAdapter,
    FeishuAdapter,
    GenericOidcAdapter,
    build_registry_from_env,
    parse_oidc_configs,
)


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def int_b64url(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return b64url(value.to_bytes(length, "big"))


class SignedIdTokenMixin:
    @classmethod
    def make_keys(cls):
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = cls.private_key.public_key().public_numbers()
        cls.jwks = {"keys": [{
            "kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256",
            "n": int_b64url(numbers.n), "e": int_b64url(numbers.e),
        }]}

    def id_token(self, *, iss, aud, sub, nonce, email, verified=True):
        head = {"alg": "RS256", "kid": "k1", "typ": "JWT"}
        payload = {
            "iss": iss, "aud": aud, "sub": sub, "nonce": nonce,
            "exp": 2_000_000_000, "iat": 1_900_000_000,
            "email": email, "email_verified": verified, "name": "Alice",
        }
        signing_input = f"{b64url(json.dumps(head).encode())}.{b64url(json.dumps(payload).encode())}".encode()
        sig = self.private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input.decode()}.{b64url(sig)}"


class DingTalkAdapterTests(unittest.TestCase):
    def test_authorization_url_and_exchange(self):
        seen = {}
        def handler(request: httpx.Request) -> httpx.Response:
            seen[request.url.path] = request
            if request.url.path.endswith("userAccessToken"):
                return httpx.Response(200, json={"accessToken": "tok-secret"})
            if request.url.path.endswith("/contact/users/me"):
                self.assertEqual(request.headers.get("x-acs-dingtalk-access-token"), "tok-secret")
                return httpx.Response(200, json={
                    "unionId": "union-1", "openId": "open-1", "nick": "张三",
                    "email": "Alice@Example.com",
                })
            return httpx.Response(404)

        adapter = DingTalkAdapter(
            client_id="dt-client", client_secret="dt-secret",
            transport=httpx.MockTransport(handler),
        )
        url = adapter.authorization_url(state="state-1", redirect_uri="https://admin.example/cb")
        parsed = urlsplit(url)
        params = parse_qs(parsed.query)
        self.assertEqual(parsed.netloc, "login.dingtalk.com")
        self.assertEqual(params["client_id"], ["dt-client"])
        self.assertEqual(params["state"], ["state-1"])
        identity = __import__("asyncio").run(adapter.exchange_callback(
            code="code-1", redirect_uri="https://admin.example/cb", expected_state="state-1",
        ))
        self.assertEqual(identity.provider, "dingtalk")
        self.assertEqual(identity.subject, "union-1")
        self.assertEqual(identity.email, "alice@example.com")
        self.assertTrue(identity.email_verified)
        self.assertNotIn("tok-secret", repr(identity))

    def test_provider_error_does_not_include_token_or_body(self):
        def handler(request):
            return httpx.Response(401, json={"accessToken": "secret-token", "error": "bad code"})
        adapter = DingTalkAdapter(client_id="client-id", client_secret="super-secret", transport=httpx.MockTransport(handler))
        with self.assertRaises(ProviderError) as ctx:
            __import__("asyncio").run(adapter.exchange_callback(
                code="code-secret", redirect_uri="https://x/cb", expected_state="state",
            ))
        text = str(ctx.exception) + repr(ctx.exception)
        for secret in ("secret-token", "code-secret", "bad code", "super-secret"):
            self.assertNotIn(secret, text)


class FeishuAdapterTests(unittest.TestCase):
    def test_authorization_url_and_exchange(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/oauth/v3/token"):
                self.assertIn(b"client_id=cli_1", request.content)
                return httpx.Response(200, json={"data": {"access_token": "feishu-tok"}})
            if request.url.path.endswith("/user_info"):
                self.assertEqual(request.headers.get("authorization"), "Bearer feishu-tok")
                return httpx.Response(200, json={"data": {
                    "union_id": "on-1", "open_id": "ou-1", "name": "李四",
                    "enterprise_email": "LiSi@Example.com", "is_tenant": True,
                }})
            return httpx.Response(404)
        adapter = FeishuAdapter(app_id="cli_1", app_secret="sec", transport=httpx.MockTransport(handler))
        url = adapter.authorization_url(state="st", redirect_uri="https://admin.example/cb")
        self.assertIn("app_id=cli_1", url)
        identity = __import__("asyncio").run(adapter.exchange_callback(
            code="code", redirect_uri="https://admin.example/cb", expected_state="st",
        ))
        self.assertEqual(identity.subject, "on-1")
        self.assertEqual(identity.email, "lisi@example.com")
        self.assertEqual(identity.display_name, "李四")

    def test_external_tenant_email_not_marked_verified(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if "token" in request.url.path:
                return httpx.Response(200, json={"access_token": "tok"})
            return httpx.Response(200, json={"data": {
                "open_id": "ou-x", "email": "x@external.com", "is_tenant": False,
            }})
        adapter = FeishuAdapter(app_id="cli", app_secret="sec", transport=httpx.MockTransport(handler))
        identity = __import__("asyncio").run(adapter.exchange_callback(
            code="c", redirect_uri="https://x/cb", expected_state="s",
        ))
        self.assertIsNone(identity.email)
        self.assertFalse(identity.email_verified)


class OidcAdapterTests(SignedIdTokenMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.make_keys()

    def test_entra_exchange_verifies_id_token(self):
        issuer = "https://login.microsoftonline.com/tenant-1/v2.0"
        nonce = "nonce-1"
        token = self.id_token(iss=issuer, aud="entra-client", sub="entra-sub", nonce=nonce, email="a@corp.com")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/token"):
                body = request.content.decode()
                self.assertIn("code_verifier=verifier-1", body)
                return httpx.Response(200, json={"id_token": token, "access_token": "ignored"})
            if request.url.path.endswith("/keys"):
                return httpx.Response(200, json=self.jwks)
            return httpx.Response(404)
        adapter = EntraOidcAdapter(
            tenant_id="tenant-1", client_id="entra-client", client_secret="secret",
            transport=httpx.MockTransport(handler),
        )
        url = adapter.authorization_url(
            state="st", redirect_uri="https://admin.example/cb", nonce=nonce, code_challenge="challenge",
        )
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["code_challenge"], ["challenge"])
        self.assertEqual(params["nonce"], [nonce])
        identity = __import__("asyncio").run(adapter.exchange_callback(
            code="code", redirect_uri="https://admin.example/cb",
            expected_state="st", expected_nonce=nonce, code_verifier="verifier-1",
        ))
        self.assertEqual(identity.provider, "entra")
        self.assertEqual(identity.subject, "entra-sub")
        self.assertTrue(identity.email_verified)

    def test_generic_oidc_uses_configured_claims(self):
        issuer = "https://id.example.com"
        nonce = "n1"
        token = self.id_token(iss=issuer, aud="client", sub="s1", nonce=nonce, email="u@corp.com")

        def handler(request):
            if request.url.path.endswith("/token"):
                return httpx.Response(200, json={"id_token": token})
            return httpx.Response(200, json=self.jwks)
        adapter = GenericOidcAdapter(
            provider_id="corp-oidc", display_name="Corp OIDC", issuer=issuer,
            authorization_endpoint="https://id.example.com/authorize",
            token_endpoint="https://id.example.com/token",
            jwks_uri="https://id.example.com/jwks",
            client_id="client", client_secret="secret",
            transport=httpx.MockTransport(handler),
        )
        identity = __import__("asyncio").run(adapter.exchange_callback(
            code="c", redirect_uri="https://x/cb", expected_state="st",
            expected_nonce=nonce, code_verifier="v",
        ))
        self.assertEqual(identity.provider, "corp-oidc")
        self.assertEqual(identity.subject, "s1")
        self.assertEqual(identity.email, "u@corp.com")

    def test_invalid_nonce_fails_closed(self):
        issuer = "https://id.example.com"
        token = self.id_token(iss=issuer, aud="client", sub="s1", nonce="other", email="u@corp.com")
        def handler(request):
            if request.url.path.endswith("/token"):
                return httpx.Response(200, json={"id_token": token})
            return httpx.Response(200, json=self.jwks)
        adapter = GenericOidcAdapter(
            provider_id="corp-oidc", display_name="Corp OIDC", issuer=issuer,
            authorization_endpoint="https://id.example.com/authorize",
            token_endpoint="https://id.example.com/token",
            jwks_uri="https://id.example.com/jwks",
            client_id="client", client_secret="secret",
            transport=httpx.MockTransport(handler),
        )
        with self.assertRaises(ProviderError) as ctx:
            __import__("asyncio").run(adapter.exchange_callback(
                code="c", redirect_uri="https://x/cb", expected_state="st",
                expected_nonce="expected", code_verifier="v",
            ))
        self.assertEqual(ctx.exception.code, "oidc_nonce_invalid")


class RegistryConfigTests(unittest.TestCase):
    def test_build_registry_only_includes_complete_providers(self):
        env = {
            "SSO_DINGTALK_CLIENT_ID": "dt-id",
            "SSO_DINGTALK_CLIENT_SECRET": "dt-secret",
            "SSO_FEISHU_APP_ID": "incomplete",
            "SSO_OIDC_PROVIDERS": json.dumps([{
                "provider_id": "corp-oidc", "display_name": "Corp OIDC",
                "issuer": "https://id.example.com",
                "authorization_endpoint": "https://id.example.com/authorize",
                "token_endpoint": "https://id.example.com/token",
                "jwks_uri": "https://id.example.com/jwks",
                "client_id": "cid", "client_secret": "csecret",
            }]),
        }
        registry = build_registry_from_env(env)
        ids = [item.provider_id for item in registry.public_providers()]
        self.assertEqual(ids, ["corp-oidc", "dingtalk"])
        self.assertIsNotNone(registry.get("dingtalk"))
        self.assertIsNone(registry.get("feishu"))
        self.assertNotIn("dt-secret", repr(registry.public_providers()))

    def test_parse_oidc_configs_rejects_invalid_without_echoing_secret(self):
        raw = json.dumps([{
            "provider_id": "bad id", "display_name": "Bad",
            "issuer": "https://x", "authorization_endpoint": "https://x/a",
            "token_endpoint": "https://x/t", "jwks_uri": "https://x/j",
            "client_id": "id", "client_secret": "super-secret",
        }])
        configs, errors = parse_oidc_configs(raw)
        self.assertEqual(configs, [])
        self.assertTrue(errors)
        self.assertNotIn("super-secret", " ".join(errors))
        configs, errors = parse_oidc_configs("[")
        self.assertEqual(configs, [])
        self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
