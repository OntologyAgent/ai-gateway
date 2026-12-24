#!/usr/bin/env python3
"""本机测试用最小 OIDC 授权码提供商（无外网）。

仅用于浏览器/端到端回归：/authorize 生成一次性授权码并重定向回回调地址，
/token 用进程内 RSA 私钥签发 RS256 ID Token，/jwks 返回公钥。
每次授权从 --profile-file 读取当前测试身份（subject、email_mode、email、display_name），
日志只记录请求路径与状态码，绝不打印授权码、ID Token 或邮箱。

命令行：
    python scripts/fake-oidc.py --port 0 --port-file /tmp/port --profile-file /tmp/profile.json
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def int_b64url(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return b64url(value.to_bytes(length, "big"))


class OidcState:
    def __init__(self, issuer: str, profile_file: str) -> None:
        self.issuer = issuer
        self.profile_file = profile_file
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = self.private_key.public_key().public_numbers()
        self.jwks = {"keys": [{
            "kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256",
            "n": int_b64url(numbers.n), "e": int_b64url(numbers.e),
        }]}
        self.codes: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()

    def read_profile(self) -> dict[str, Any]:
        try:
            raw = json.loads(Path(self.profile_file).read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        return {
            "subject": str(raw.get("subject") or "mock-subject"),
            "email_mode": str(raw.get("email_mode") or "missing"),
            "email": raw.get("email") if isinstance(raw.get("email"), str) else None,
            "display_name": str(raw.get("display_name") or "Mock User"),
        }

    def issue_code(self, params: dict[str, list[str]]) -> tuple[str, str]:
        import secrets
        code = secrets.token_urlsafe(24)
        profile = self.read_profile()
        record = {
            "nonce": (params.get("nonce") or [None])[0],
            "redirect_uri": (params.get("redirect_uri") or [""])[0],
            "client_id": (params.get("client_id") or [""])[0],
            "state": (params.get("state") or [""])[0],
            "profile": profile,
        }
        with self.lock:
            self.codes[code] = record
        return code, record["redirect_uri"]

    def exchange(self, form: dict[str, list[str]]) -> dict[str, Any] | None:
        code = (form.get("code") or [""])[0]
        with self.lock:
            record = self.codes.pop(code, None)
        if not record:
            return None
        profile = record["profile"]
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": record["client_id"] or (form.get("client_id") or [""])[0],
            "sub": profile["subject"],
            "iat": now,
            "exp": now + 300,
            "name": profile["display_name"],
        }
        if record.get("nonce"):
            claims["nonce"] = record["nonce"]
        mode = profile["email_mode"]
        if mode in ("unverified", "verified") and profile.get("email"):
            claims["email"] = profile["email"]
            claims["email_verified"] = mode == "verified"
        head = {"alg": "RS256", "kid": "k1", "typ": "JWT"}
        signing_input = (
            b64url(json.dumps(head, separators=(",", ":")).encode("utf-8"))
            + "."
            + b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
        ).encode("ascii")
        signature = self.private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        id_token = signing_input.decode("ascii") + "." + b64url(signature)
        return {"id_token": id_token, "token_type": "Bearer", "expires_in": 300}


def make_handler(state: OidcState):
    class Handler(BaseHTTPRequestHandler):
        server_version = "fake-oidc"

        def log_message(self, fmt: str, *args: Any) -> None:
            # 只记录请求行与状态码，不记录查询串、表单或令牌。
            return

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            if parsed.path == "/health":
                self._send_json(200, {"ok": True})
                return
            if parsed.path == "/jwks":
                self._send_json(200, state.jwks)
                return
            if parsed.path == "/authorize":
                params = parse_qs(parsed.query, keep_blank_values=True)
                code, redirect_uri = state.issue_code(params)
                if not redirect_uri:
                    self._send_json(400, {"error": "invalid_request"})
                    return
                target = urlsplit(redirect_uri)
                query = parse_qs(target.query, keep_blank_values=True)
                query["code"] = [code]
                if params.get("state"):
                    query["state"] = params["state"]
                pairs = [(key, value) for key, values in query.items() for value in values]
                location = urlunsplit((target.scheme, target.netloc, target.path, urlencode(pairs), target.fragment))
                self.send_response(302)
                self.send_header("Location", location)
                self.end_headers()
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            if parsed.path != "/token":
                self._send_json(404, {"error": "not_found"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
            form = parse_qs(raw, keep_blank_values=True)
            payload = state.exchange(form)
            if payload is None:
                self._send_json(400, {"error": "invalid_grant"})
                return
            self._send_json(200, payload)

    return Handler


class FakeOidcServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--port-file", default="")
    parser.add_argument("--profile-file", required=True)
    args = parser.parse_args()

    server = FakeOidcServer((args.host, args.port), make_handler(None))  # handler bound below
    port = server.server_address[1]
    issuer = f"http://{args.host}:{port}"
    state = OidcState(issuer, args.profile_file)
    server.RequestHandlerClass = make_handler(state)
    if args.port_file:
        Path(args.port_file).write_text(str(port), encoding="utf-8")
    print(json.dumps({"fake_oidc": "ready", "port": port}), flush=True)

    def stop(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
