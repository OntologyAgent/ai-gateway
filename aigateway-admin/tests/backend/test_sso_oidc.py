"""WP02：OIDC ID Token/JWKS 验签测试（无网络）。"""

from __future__ import annotations

import base64
import json
import unittest

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from server.onboarding.identities import ProviderError
from server.onboarding.oidc import verify_id_token


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def int_b64url(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return b64url(value.to_bytes(length, "big"))


class OidcTokenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = cls.private_key.public_key().public_numbers()
        cls.jwks = {
            "keys": [
                {
                    "kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256",
                    "n": int_b64url(numbers.n), "e": int_b64url(numbers.e),
                }
            ]
        }

    def make_token(self, claims=None, header=None, key=None):
        head = {"alg": "RS256", "kid": "k1", "typ": "JWT"}
        if header:
            head.update(header)
        payload = {
            "iss": "https://id.example.com", "aud": "client-1", "sub": "user-1",
            "exp": 2_000_000_000, "iat": 1_900_000_000, "nonce": "nonce-1",
            "email": "Alice@Example.com", "email_verified": True,
        }
        if claims:
            payload.update(claims)
        signing_input = f"{b64url(json.dumps(head).encode())}.{b64url(json.dumps(payload).encode())}".encode()
        signature = (key or self.private_key).sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input.decode()}.{b64url(signature)}"

    def verify(self, token, **kwargs):
        options = dict(
            issuer="https://id.example.com", audience="client-1",
            expected_nonce="nonce-1", now=1_950_000_000,
        )
        options.update(kwargs)
        return verify_id_token(token, self.jwks, **options)

    def test_valid_rs256_token_returns_claims(self):
        claims = self.verify(self.make_token())
        self.assertEqual(claims["sub"], "user-1")
        self.assertEqual(claims["email"], "Alice@Example.com")

    def test_alg_none_rejected(self):
        token = self.make_token(header={"alg": "none"})
        with self.assertRaises(ProviderError) as ctx:
            self.verify(token)
        self.assertEqual(ctx.exception.code, "oidc_algorithm_invalid")

    def test_tampered_signature_rejected(self):
        token = self.make_token()
        head, payload, sig = token.split(".")
        tampered = sig[:-2] + ("AA" if sig[-2:] != "AA" else "BB")
        with self.assertRaises(ProviderError) as ctx:
            self.verify(f"{head}.{payload}.{tampered}")
        self.assertEqual(ctx.exception.code, "oidc_signature_invalid")

    def test_wrong_key_signature_rejected(self):
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with self.assertRaises(ProviderError) as ctx:
            self.verify(self.make_token(key=other))
        self.assertEqual(ctx.exception.code, "oidc_signature_invalid")

    def test_missing_kid_rejected(self):
        token = self.make_token(header={"kid": "missing"})
        with self.assertRaises(ProviderError) as ctx:
            self.verify(token)
        self.assertEqual(ctx.exception.code, "oidc_jwks_key_not_found")

    def test_issuer_audience_exp_nonce_mismatch_rejected(self):
        cases = [
            (dict(claims={"iss": "https://evil.example"}), "oidc_issuer_mismatch"),
            (dict(claims={"aud": "other"}), "oidc_audience_mismatch"),
            (dict(claims={"exp": 1_940_000_000}), "oidc_token_expired"),
            (dict(claims={"nonce": "wrong"}), "oidc_nonce_invalid"),
        ]
        for kwargs, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(ProviderError) as ctx:
                    self.verify(self.make_token(**kwargs))
                self.assertEqual(ctx.exception.code, code)

    def test_invalid_jwks_and_token_structure_fail_closed(self):
        with self.assertRaises(ProviderError) as ctx:
            verify_id_token("not-a-jwt", self.jwks, issuer="x", audience="y")
        self.assertEqual(ctx.exception.code, "oidc_token_invalid")
        with self.assertRaises(ProviderError) as ctx:
            verify_id_token(self.make_token(), {"keys": []}, issuer="https://id.example.com", audience="client-1", now=1_950_000_000)
        self.assertEqual(ctx.exception.code, "oidc_jwks_invalid")


if __name__ == "__main__":
    unittest.main()
