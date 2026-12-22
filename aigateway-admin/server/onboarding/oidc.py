"""最小 OIDC ID Token/JWKS 校验：只使用现有 cryptography，不引入 JWT 依赖。

仅支持非对称 RS256/RS384/RS512；拒绝 alg=none、HS*、缺 kid 或非法 JWKS。
校验顺序：结构 -> 签名 -> iss -> aud -> exp/nbf -> nonce -> sub。
错误统一映射为 ProviderError 稳定码，绝不包含 token、签名或原始 claims。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from server.onboarding.identities import ProviderError

_ALLOWED_ALGORITHMS = {
    "RS256": hashes.SHA256,
    "RS384": hashes.SHA384,
    "RS512": hashes.SHA512,
}
_DEFAULT_ALGORITHMS = tuple(_ALLOWED_ALGORITHMS)


def _b64url_decode(value: Any) -> bytes:
    if not isinstance(value, str) or not value:
        raise ProviderError("oidc_token_invalid")
    if any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_=" for ch in value):
        raise ProviderError("oidc_token_invalid")
    padded = value + "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
        raise ProviderError("oidc_token_invalid") from exc


def _decode_json_segment(segment: Any) -> dict[str, Any]:
    raw = _b64url_decode(segment)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProviderError("oidc_token_invalid") from exc
    if not isinstance(value, dict):
        raise ProviderError("oidc_token_invalid")
    return value


def _jwk_to_public_key(jwk: Mapping[str, Any]) -> rsa.RSAPublicKey:
    if jwk.get("kty") != "RSA":
        raise ProviderError("oidc_jwks_invalid")
    n_value = jwk.get("n")
    e_value = jwk.get("e")
    if not isinstance(n_value, str) or not isinstance(e_value, str):
        raise ProviderError("oidc_jwks_invalid")
    try:
        n = int.from_bytes(_b64url_decode(n_value), "big")
        e = int.from_bytes(_b64url_decode(e_value), "big")
        if n <= 0 or e <= 0:
            raise ValueError("invalid rsa numbers")
        return rsa.RSAPublicNumbers(e, n).public_key()
    except (ValueError, ProviderError) as exc:
        raise ProviderError("oidc_jwks_invalid") from exc


def _select_jwk(jwks: Any, kid: Any, alg: str) -> Mapping[str, Any]:
    if not isinstance(jwks, Mapping):
        raise ProviderError("oidc_jwks_invalid")
    keys = jwks.get("keys")
    if not isinstance(keys, list) or not keys:
        raise ProviderError("oidc_jwks_invalid")
    if not isinstance(kid, str) or not kid:
        raise ProviderError("oidc_token_invalid")
    candidates = []
    for item in keys:
        if not isinstance(item, Mapping) or item.get("kid") != kid:
            continue
        key_alg = item.get("alg")
        if key_alg is not None and key_alg != alg:
            continue
        if item.get("use") not in (None, "sig"):
            continue
        candidates.append(item)
    if len(candidates) != 1:
        raise ProviderError("oidc_jwks_key_not_found")
    return candidates[0]


def verify_id_token(
    token: Any,
    jwks: Any,
    *,
    issuer: str,
    audience: str,
    expected_nonce: str | None = None,
    now: int | None = None,
    algorithms: tuple[str, ...] = _DEFAULT_ALGORITHMS,
) -> dict[str, Any]:
    """校验 OIDC ID Token 并返回 claims；所有失败抛稳定 ProviderError。"""
    if not isinstance(token, str) or token.count(".") != 2:
        raise ProviderError("oidc_token_invalid")
    header_segment, payload_segment, signature_segment = token.split(".")
    header = _decode_json_segment(header_segment)
    claims = _decode_json_segment(payload_segment)
    alg = header.get("alg")
    allowed = tuple(a for a in algorithms if a in _ALLOWED_ALGORITHMS)
    if not isinstance(alg, str) or alg not in allowed:
        raise ProviderError("oidc_algorithm_invalid")
    jwk = _select_jwk(jwks, header.get("kid"), alg)
    public_key = _jwk_to_public_key(jwk)
    signature = _b64url_decode(signature_segment)
    signing_input = f"{header_segment}.{payload_segment}".encode("ascii")
    try:
        public_key.verify(
            signature, signing_input, padding.PKCS1v15(), _ALLOWED_ALGORITHMS[alg](),
        )
    except (InvalidSignature, ValueError) as exc:
        raise ProviderError("oidc_signature_invalid") from exc

    if not isinstance(issuer, str) or not issuer:
        raise ProviderError("oidc_issuer_invalid")
    if not isinstance(claims.get("iss"), str) or claims["iss"] != issuer:
        raise ProviderError("oidc_issuer_mismatch")
    aud = claims.get("aud")
    if isinstance(aud, str):
        audiences = [aud]
    elif isinstance(aud, list) and all(isinstance(item, str) for item in aud):
        audiences = aud
    else:
        audiences = []
    if not isinstance(audience, str) or not audience or audience not in audiences:
        raise ProviderError("oidc_audience_mismatch")

    current = int(now if now is not None else __import__("time").time())
    exp = claims.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or int(exp) <= current:
        raise ProviderError("oidc_token_expired")
    nbf = claims.get("nbf")
    if nbf is not None and (isinstance(nbf, bool) or not isinstance(nbf, (int, float)) or int(nbf) > current + 60):
        raise ProviderError("oidc_token_not_yet_valid")
    if expected_nonce is not None:
        if not isinstance(expected_nonce, str) or not expected_nonce:
            raise ProviderError("oidc_nonce_invalid")
        if claims.get("nonce") != expected_nonce:
            raise ProviderError("oidc_nonce_invalid")
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        raise ProviderError("oidc_subject_invalid")
    return claims


def subject_digest(value: str) -> str:
    """审计用主体摘要：不暴露完整 subject，同时保持稳定可关联。"""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]
