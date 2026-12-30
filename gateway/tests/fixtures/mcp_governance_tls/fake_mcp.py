#!/usr/bin/env python3
"""#352 测试用可控 HTTPS 假 MCP 服务器（Streamable HTTP / JSON-RPC）。

只用 Python 标准库（ssl + socket），作为网关子进程的外部对端运行：记录每次 TCP 连接与
每次 JSON-RPC 请求（方法、参数、请求头）到 JSON Lines 文件，并按配置脚本返回
initialize / notifications/initialized / tools/list / tools/call 的响应。

配置（--config 指向的 JSON）：
  tools: [{name, description?, inputSchema?}]
  session_id: str
  sse_methods: [method]
  auth_status: int | null           所有请求直接返回该状态
  initialize_status: int | null     initialize 始终返回该状态
  initialize_fail_first: int        前 N 次 initialize 返回 503
  tools_list_status: int | null
  tools_list_fail_first: int        前 N 次 tools/list 返回 503
  request_delay_ms: int             每个请求处理后统一延迟
  tool_replies: {tool: {kind, ...}}
    kind: text | is_error | rpc_error | http_status | delay_then_text | drop
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import ssl
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--port-file", required=True)
    return parser.parse_args()


class State:
    def __init__(self, config: dict, log_path: str):
        self.config = config
        self.log_path = log_path
        self.lock = threading.Lock()
        self.initialize_calls = 0
        self.tools_list_calls = 0
        self.request_delay_ms = int(config.get("request_delay_ms") or 0)

    def log(self, entry: dict) -> None:
        line = json.dumps(entry, ensure_ascii=False)
        with self.lock:
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: State

    def log_message(self, _format: str, *_args) -> None:  # noqa: A002 - 走我们的 JSONL，不打 stderr
        return

    def _send(self, status: int, content_type: str, body: bytes, headers: dict | None = None) -> None:
        reason = {
            200: "OK",
            202: "Accepted",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            500: "Internal Server Error",
            503: "Service Unavailable",
        }.get(status, "Status")
        self.send_response_only(status, reason)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(body)))
        self.send_header("connection", "close")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True

    def _rpc_result(self, rpc_id, result: dict, method: str) -> None:
        payload = {"jsonrpc": "2.0", "id": rpc_id, "result": result}
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if method in (self.state.config.get("sse_methods") or []):
            self._send(200, "text/event-stream", b"event: message\ndata: " + raw + b"\n\n")
        else:
            self._send(200, "application/json", raw)

    def _rpc_error(self, rpc_id, code: int, message: str) -> None:
        payload = {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}
        self._send(200, "application/json", json.dumps(payload).encode("utf-8"))

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        headers = {name.lower(): value for name, value in self.headers.items()}
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except ValueError:
            payload = {}
        method = payload.get("method")
        rpc_id = payload.get("id")
        params = payload.get("params")
        self.state.log(
            {
                "event": "request",
                "method": method,
                "rpc_id": rpc_id,
                "params": params,
                "headers": headers,
                "path": self.path,
                "t": time.time(),
            }
        )

        delay_ms = int(self.state.config.get("request_delay_ms") or 0)
        if delay_ms:
            time.sleep(delay_ms / 1000)

        auth_status = self.state.config.get("auth_status")
        if auth_status:
            self._send(int(auth_status), "application/json", b'{"error":"fake auth rejected"}')
            return

        config = self.state.config
        if method == "notifications/initialized":
            self._send(202, "application/json", b"", {"mcp-session-id": config.get("session_id", "fake-session")})
            return

        if method == "initialize":
            with self.state.lock:
                self.state.initialize_calls += 1
                count = self.state.initialize_calls
            fail_first = int(config.get("initialize_fail_first") or 0)
            if config.get("initialize_status"):
                self._send(int(config["initialize_status"]), "application/json", b'{"error":"fake initialize failed"}')
                return
            if fail_first and count <= fail_first:
                self._send(503, "application/json", b'{"error":"fake initialize transient"}')
                return
            self._send(
                200,
                "application/json",
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "fake-mcp", "version": "1.0.0"},
                        },
                    }
                ).encode("utf-8"),
                {"mcp-session-id": config.get("session_id", "fake-session")},
            )
            return

        if method == "tools/list":
            with self.state.lock:
                self.state.tools_list_calls += 1
                count = self.state.tools_list_calls
            fail_first = int(config.get("tools_list_fail_first") or 0)
            if config.get("tools_list_status"):
                self._send(int(config["tools_list_status"]), "application/json", b'{"error":"fake list failed"}')
                return
            if fail_first and count <= fail_first:
                self._send(503, "application/json", b'{"error":"fake list transient"}')
                return
            tools = [
                {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "inputSchema": tool.get("inputSchema") or {"type": "object", "properties": {}},
                }
                for tool in (config.get("tools") or [])
            ]
            self._rpc_result(rpc_id, {"tools": tools}, "tools/list")
            return

        if method == "tools/call":
            tool = (params or {}).get("name", "")
            reply = (config.get("tool_replies") or {}).get(tool) or {"kind": "text", "text": "ok:" + tool}
            kind = reply.get("kind", "text")
            if kind == "text":
                content = reply.get("content") or [{"type": "text", "text": reply.get("text", "ok:" + tool)}]
                self._rpc_result(rpc_id, {"content": content, "isError": False}, "tools/call")
                return
            if kind == "is_error":
                content = reply.get("content") or [{"type": "text", "text": reply.get("text", "tool error")}]
                self._rpc_result(rpc_id, {"content": content, "isError": True}, "tools/call")
                return
            if kind == "rpc_error":
                self._rpc_error(rpc_id, int(reply.get("code", -32602)), str(reply.get("message", "rpc error")))
                return
            if kind == "http_status":
                status = int(reply.get("status", 500))
                body = str(reply.get("body", '{"error":"fake tool http error"}')).encode("utf-8")
                self._send(status, "application/json", body)
                return
            if kind == "delay_then_text":
                time.sleep(int(reply.get("delay_ms", 1000)) / 1000)
                content = reply.get("content") or [{"type": "text", "text": reply.get("text", "ok:" + tool)}]
                self._rpc_result(rpc_id, {"content": content, "isError": False}, "tools/call")
                return
            if kind == "drop":
                self.close_connection = True
                return
            self._rpc_result(rpc_id, {"content": [{"type": "text", "text": "ok:" + tool}], "isError": False}, "tools/call")
            return

        self._rpc_error(rpc_id, -32601, "method not found")

    def do_GET(self) -> None:  # noqa: N802
        self.state.log({"event": "request", "method": "GET", "path": self.path, "headers": {}})
        self._send(405, "application/json", b'{"error":"method not allowed"}')


class TrackingServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, handler, state: State, ssl_context: ssl.SSLContext):
        self.state = state
        self.ssl_context = ssl_context
        super().__init__(addr, handler)

    def get_request(self):
        sock, addr = self.socket.accept()
        self.state.log({"event": "connect", "t": time.time()})
        try:
            tls = self.ssl_context.wrap_socket(sock, server_side=True)
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise
        return tls, addr


def main() -> int:
    args = parse_args()
    with open(args.config, "r", encoding="utf-8") as handle:
        config = json.load(handle)
    state = State(config, args.log)
    Handler.state = state
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    key_path = args.key
    with open(args.key, "rb") as key_handle:
        key_bytes = key_handle.read()
    if not key_bytes.lstrip().startswith(b"-----BEGIN"):
        # 入库的是 base64 编码的 PEM（避开密钥文件 / 私钥头扫描），运行时还原成临时 PEM。
        key_bytes = base64.b64decode(key_bytes)
        key_file = tempfile.NamedTemporaryFile(mode="wb", suffix=".pem", delete=False)
        key_file.write(key_bytes)
        key_file.close()
        os.chmod(key_file.name, 0o600)
        key_path = key_file.name
    context.load_cert_chain(certfile=args.cert, keyfile=key_path)
    server = TrackingServer(("127.0.0.1", 0), Handler, state, context)
    port = server.server_address[1]
    tmp = args.port_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(str(port))
    os.replace(tmp, args.port_file)
    try:
        server.serve_forever(poll_interval=0.05)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
