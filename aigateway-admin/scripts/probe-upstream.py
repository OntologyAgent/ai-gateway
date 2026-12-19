"""本机假上游：对任何请求都回一个固定的状态码，并把每个请求记成一行 JSON。

用法：python3 probe-upstream.py <端口> <状态码> <日志文件>
回归脚本 scripts/check-endpoint-probe.mjs 用它：按日志里的 path / x_api_key / authorization / body
核对「网关的连通性测试发出去的就是真实流量的那一套」。

说明：原来放在 /tmp/probe-upstream.py，随临时目录丢了；这一份是照脚本里的用法重写的，不是原件。
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT, STATUS, LOG_FILE = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]


class Handler(BaseHTTPRequestHandler):
    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        with open(LOG_FILE, "a", encoding="utf-8") as log:
            log.write(json.dumps({
                "method": self.command,
                "path": self.path,
                "x_api_key": self.headers.get("x-api-key"),
                "authorization": self.headers.get("Authorization"),
                "body": body,
            }, ensure_ascii=False) + "\n")
        payload = b'{"type":"error","error":{"type":"invalid_request_error","message":"fake upstream"}}'
        self.send_response(STATUS)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

    def log_message(self, *args):  # 不往标准错误打访问日志
        pass


HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
