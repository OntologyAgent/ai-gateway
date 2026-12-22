#!/usr/bin/env python3
"""本机测试用最小 SMTP 接收端（纯标准库，无 TLS 登录）。

用于后端与浏览器回归测试：监听 127.0.0.1 随机/指定端口，处理
EHLO/HELO、MAIL FROM、RCPT TO、DATA、RSET、NOOP、QUIT，把收到的邮件
追加写入 JSONL 邮箱文件。日志只输出连接摘要与监听地址，绝不打印
邮件正文、令牌或密码。

命令行：
    python scripts/fake-smtp.py --port 0 --port-file /tmp/port --mailbox /tmp/mail.jsonl

测试内复用：
    from 模块 import FakeSmtpServer
    server = FakeSmtpServer(("127.0.0.1", 0), mailbox_path="/tmp/mail.jsonl")
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socketserver
import sys
import threading
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Any, Callable


def _extract_address(value: str) -> str | None:
    text = value.strip()
    if text.startswith("<") and ">" in text:
        text = text[1 : text.index(">")]
    text = text.strip()
    return text or None


def _header_value(message: Any, name: str) -> str:
    try:
        value = message.get(name)
    except Exception:  # noqa: BLE001
        return ""
    return str(value) if value is not None else ""


def _part_content(message: Any, subtype: str) -> str:
    try:
        part = message.get_body(preferencelist=(subtype,))
        if part is None:
            return ""
        return part.get_content()
    except Exception:  # noqa: BLE001
        return ""


def _parse_message(raw: bytes) -> dict[str, str]:
    if not raw:
        return {"subject": "", "from": "", "to": "", "reply_to": "", "text": "", "html": ""}
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception:  # noqa: BLE001
        return {"subject": "", "from": "", "to": "", "reply_to": "", "text": "", "html": ""}
    return {
        "subject": _header_value(message, "Subject"),
        "from": _header_value(message, "From"),
        "to": _header_value(message, "To"),
        "reply_to": _header_value(message, "Reply-To"),
        "text": _part_content(message, "plain") or "",
        "html": _part_content(message, "html") or "",
    }


class _FakeSmtpHandler(socketserver.StreamRequestHandler):
    timeout = 60

    def _send(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode("utf-8"))
        self.wfile.flush()

    def _read_data(self) -> bytes:
        lines: list[bytes] = []
        while True:
            raw = self.rfile.readline()
            if not raw:
                break
            stripped = raw.rstrip(b"\r\n")
            if stripped == b".":
                break
            if stripped.startswith(b".."):
                raw = raw[1:]
            lines.append(raw)
        return b"".join(lines)

    def handle(self) -> None:  # noqa: C901 - SMTP 状态简单直接
        server: FakeSmtpServer = self.server  # type: ignore[assignment]
        mail_from: str | None = None
        recipients: list[str] = []
        try:
            self._send("220 fake-smtp ready")
            while True:
                raw_line = self.rfile.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    continue
                upper = line.upper()
                if upper.startswith("EHLO"):
                    self.wfile.write(b"250-fake-smtp\r\n250-SIZE 10485760\r\n250 8BITMIME\r\n")
                    self.wfile.flush()
                elif upper.startswith("HELO"):
                    self._send("250 fake-smtp")
                elif upper.startswith("MAIL FROM:"):
                    mail_from = _extract_address(line[len("MAIL FROM:") :])
                    recipients = []
                    self._send("250 OK")
                elif upper.startswith("RCPT TO:"):
                    address = _extract_address(line[len("RCPT TO:") :])
                    if address and "@" in address:
                        recipients.append(address)
                        self._send("250 OK")
                    else:
                        self._send("550 Invalid recipient")
                elif upper == "DATA":
                    self._send("354 End data with <CR><LF>.<CR><LF>")
                    data = self._read_data()
                    server.record_message(mail_from, list(recipients), data)
                    self._send("250 OK queued")
                    mail_from = None
                    recipients = []
                elif upper == "RSET":
                    mail_from = None
                    recipients = []
                    self._send("250 OK")
                elif upper == "NOOP":
                    self._send("250 OK")
                elif upper == "QUIT":
                    self._send("221 Bye")
                    break
                else:
                    self._send("500 Command not recognized")
        except (ConnectionError, OSError, TimeoutError):
            # 客户端提前断开：静默关闭，不影响后续会话。
            return


class FakeSmtpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        mailbox_path: str | os.PathLike[str] | None = None,
        log_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.mailbox_path = str(mailbox_path) if mailbox_path else None
        self.log_fn = log_fn
        self._lock = threading.Lock()
        self._counter = 0
        super().__init__(server_address, _FakeSmtpHandler)

    def record_message(self, mail_from: str | None, recipients: list[str], raw: bytes) -> dict[str, Any]:
        parsed = _parse_message(raw)
        with self._lock:
            self._counter += 1
            record = {
                "id": self._counter,
                "mail_from": mail_from or "",
                "rcpt_to": recipients,
                "subject": parsed["subject"],
                "from": parsed["from"],
                "to": parsed["to"],
                "reply_to": parsed["reply_to"],
                "text": parsed["text"],
                "html": parsed["html"],
                "raw": raw.decode("utf-8", "replace"),
            }
            if self.mailbox_path:
                path = Path(self.mailbox_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                    handle.flush()
        if self.log_fn is not None:
            # 只记录摘要，不打印正文/令牌/密码。
            self.log_fn(
                f"message {record['id']} received from {record['mail_from'] or '-'} "
                f"to {len(recipients)} recipient(s)"
            )
        return record


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本机测试用 SMTP 接收端（不打印邮件正文）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--port-file", default=None, help="监听端口写入文件，便于测试进程读取")
    parser.add_argument("--mailbox", default=None, help="收到的邮件追加写入的 JSONL 文件")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        server = FakeSmtpServer(
            (args.host, args.port),
            mailbox_path=args.mailbox,
            log_fn=lambda line: print(line, flush=True),
        )
    except OSError as exc:
        print(f"fake-smtp bind failed: {exc.strerror or type(exc).__name__}", file=sys.stderr)
        return 2

    port = server.server_address[1]
    if args.port_file:
        port_path = Path(args.port_file)
        port_path.parent.mkdir(parents=True, exist_ok=True)
        port_path.write_text(f"{port}\n", encoding="utf-8")
    print(f"listening on {args.host}:{port}", flush=True)

    def _stop(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    for signame in ("SIGTERM", "SIGINT"):
        try:
            signal.signal(getattr(signal, signame), _stop)
        except (AttributeError, ValueError, OSError):
            pass

    try:
        server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
