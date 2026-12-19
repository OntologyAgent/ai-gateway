"""抓取层（M15.3 / WP5A）：地址安全校验、超时/大小/重定向控制、内容清洗与哈希。

安全边界：
- 只允许 https；测试环境显式开启 allow_loopback 时才允许 http 回环地址。
- 禁止文件协议、内嵌凭据与回环/私有/链路本地/保留地址（测试回环除外）。
- 每一跳重定向都重新做地址校验；不携带 Cookie 或上游密钥。
"""

from __future__ import annotations

import codecs
import ipaddress
import json
import re
import socket
import threading
import time
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Callable
from urllib.parse import urljoin, urlparse

import httpx

from server.tracking import common

MAX_URL_CHARS = 2048
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 3
DEFAULT_MIN_HOST_INTERVAL = 1.0
BROWSER_UA = "Mozilla/5.0 (compatible; AiGatewayTracking/1.0)"

_ALLOWED_SCHEMES = ("https",)
_LOOPBACK_SCHEMES = ("https", "http")
_TEXT_LIKE_TYPES = (
    "text/plain", "text/html", "application/xhtml+xml",
    "application/json", "application/ld+json", "application/problem+json",
    "application/xml", "text/xml", "application/rss+xml", "application/atom+xml",
)
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", re.IGNORECASE)

_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_BLOCK_TAGS = frozenset({
    "p", "div", "section", "article", "header", "footer", "main", "aside", "nav",
    "li", "ul", "ol", "table", "thead", "tbody", "tfoot", "tr",
    "h1", "h2", "h3", "h4", "h5", "h6", "br", "pre", "blockquote", "dl", "dt", "dd",
    "figure", "figcaption", "hr",
})


class FetchError(Exception):
    """抓取或内容解析失败。code 供运行明细与告警使用。"""

    def __init__(self, code: str, detail: str, *, status: int | None = None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status = status


def _host_is_loopback_name(host: str) -> bool:
    lowered = host.lower().rstrip(".")
    return lowered == "localhost" or lowered.endswith(".localhost")


def _check_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, allow_loopback: bool) -> str | None:
    if ip.is_loopback:
        return None if allow_loopback else "回环地址仅在测试环境允许"
    if ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        return "禁止抓取回环、私有、链路本地或保留地址"
    return None


def validate_url(url: str, *, allow_loopback: bool = False) -> str:
    """静态校验网址；通过时返回去掉首尾空白的网址。"""
    if not isinstance(url, str):
        raise FetchError("invalid_url", "网址必须是字符串")
    trimmed = url.strip()
    if not trimmed:
        raise FetchError("invalid_url", "网址不能为空")
    if len(trimmed) > MAX_URL_CHARS:
        raise FetchError("invalid_url", f"网址最长 {MAX_URL_CHARS} 字")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in trimmed):
        raise FetchError("invalid_url", "网址不能包含空白或控制字符")
    try:
        parsed = urlparse(trimmed)
    except ValueError as exc:
        raise FetchError("invalid_url", f"网址无法解析：{type(exc).__name__}") from exc
    scheme = parsed.scheme.lower()
    if allow_loopback:
        if scheme not in _LOOPBACK_SCHEMES:
            raise FetchError("invalid_url", "只允许 https 网址（测试回环可用 http）")
    elif scheme not in _ALLOWED_SCHEMES:
        raise FetchError("invalid_url", "只允许 https 网址")
    if parsed.username is not None or parsed.password is not None:
        raise FetchError("invalid_url", "网址不能内嵌用户名或密码")
    host = parsed.hostname
    if not host:
        raise FetchError("invalid_url", "网址缺少主机名")
    try:
        parsed.port
    except ValueError as exc:
        raise FetchError("invalid_url", "网址端口不合法") from exc
    loopback_name = _host_is_loopback_name(host)
    if loopback_name:
        if not allow_loopback:
            raise FetchError("invalid_url", "禁止抓取回环地址")
        return trimmed
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        problem = _check_ip(ip, allow_loopback)
        if problem:
            raise FetchError("invalid_url", problem)
        if scheme == "http" and not ip.is_loopback:
            raise FetchError("invalid_url", "非回环地址只允许 https")
    elif scheme == "http":
        raise FetchError("invalid_url", "非回环地址只允许 https")
    return trimmed


def check_resolved_host(
    host: str,
    port: int | None,
    *,
    allow_loopback: bool = False,
    resolver: Callable | None = None,
) -> None:
    """解析主机并检查全部解析结果，防止 DNS 指向内网（SSRF）。"""
    if _host_is_loopback_name(host):
        if not allow_loopback:
            raise FetchError("invalid_url", "禁止抓取回环地址")
        return
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        problem = _check_ip(literal, allow_loopback)
        if problem:
            raise FetchError("invalid_url", problem)
        return
    lookup = resolver or socket.getaddrinfo
    try:
        infos = lookup(host, port or 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchError("dns_failed", f"域名解析失败：{type(exc).__name__}") from exc
    addresses: list[str] = []
    for info in infos or ():
        try:
            sockaddr = info[4]
            address = sockaddr[0]
        except (IndexError, TypeError):
            continue
        if isinstance(address, str):
            addresses.append(address)
    if not addresses:
        raise FetchError("dns_failed", "域名没有可用解析结果")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as exc:
            raise FetchError("dns_failed", "域名解析结果不是合法地址") from exc
        problem = _check_ip(ip, allow_loopback)
        if problem:
            raise FetchError("invalid_url", problem)


def _trust_env_for(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return not (_host_is_loopback_name(host) or host in ("127.0.0.1", "::1"))


def _decode_body(raw: bytes, content_type: str) -> str:
    match = _CHARSET_RE.search(content_type or "")
    encoding = match.group(1) if match else "utf-8"
    try:
        codecs.lookup(encoding)
    except LookupError:
        encoding = "utf-8"
    try:
        text = raw.decode(encoding, errors="replace")
    except Exception as exc:  # noqa: BLE001
        raise FetchError("parse_error", "响应内容解码失败") from exc
    return text.lstrip("\ufeff")


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self._skip_stack: list[str] = []
        self._in_title = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        name = tag.lower()
        if name in _SKIP_TAGS:
            self._skip_stack.append(name)
            return
        if self._skip_stack:
            return
        if name == "title":
            self._in_title += 1
        if name in _BLOCK_TAGS:
            self.parts.append("\n")
        if name in ("td", "th"):
            self.parts.append(" | ")

    def handle_startendtag(self, tag: str, attrs) -> None:
        name = tag.lower()
        if self._skip_stack:
            return
        if name in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if self._skip_stack:
            if name in self._skip_stack:
                while self._skip_stack:
                    if self._skip_stack.pop() == name:
                        break
            return
        if name == "title" and self._in_title > 0:
            self._in_title -= 1
        if name in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_stack or not data:
            return
        if self._in_title:
            self.title_parts.append(data)
        self.parts.append(data)

    def handle_comment(self, data: str) -> None:
        return

    def text(self) -> str:
        return common.normalize_text("".join(self.parts))

    def title(self) -> str:
        return common.normalize_text("".join(self.title_parts))


def _parse_html(text: str) -> tuple[str, str]:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(text)
        parser.close()
    except Exception as exc:  # noqa: BLE001
        raise FetchError("parse_error", "HTML 解析失败") from exc
    return parser.title(), parser.text()


def _parse_xml(raw: bytes) -> tuple[str, str]:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise FetchError("parse_error", "XML 解析失败") from exc
    except Exception as exc:  # noqa: BLE001
        raise FetchError("parse_error", "XML 解析失败") from exc
    chunks: list[str] = []
    for elem in root.iter():
        if elem.text and elem.text.strip():
            chunks.append(elem.text.strip())
        for key, value in elem.attrib.items():
            if value and str(value).strip():
                chunks.append(f"{key}={value}")
        if elem.tail and elem.tail.strip():
            chunks.append(elem.tail.strip())
    text = common.normalize_text("\n".join(chunks))
    title = ""
    for elem in root.iter():
        tag = str(elem.tag).split("}")[-1].lower()
        if tag == "title" and elem.text and elem.text.strip():
            title = common.normalize_text(elem.text)
            break
    return title, text


def extract_text(raw_bytes: bytes, content_type: str, url: str = "") -> dict:
    """按内容类型解析并清洗文本，返回 {title, text, kind}。"""
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        raise FetchError("empty_response", "响应体为空")
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    lowered_url = (url or "").lower().split("?", 1)[0]
    text = _decode_body(bytes(raw_bytes), content_type)
    kind = ""
    title = ""
    if ctype in ("text/html", "application/xhtml+xml") or lowered_url.endswith((".html", ".htm")):
        kind = "html"
        title, body = _parse_html(text)
    elif ctype in ("application/json", "application/ld+json", "application/problem+json") or lowered_url.endswith(".json"):
        kind = "json"
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise FetchError("parse_error", "JSON 解析失败") from exc
        canonical = json.dumps(parsed, ensure_ascii=False, sort_keys=True, indent=2)
        body = common.normalize_text(canonical)
    elif (
        ctype in ("application/xml", "text/xml", "application/rss+xml", "application/atom+xml")
        or lowered_url.endswith((".xml", ".rss", ".atom"))
    ):
        kind = "xml"
        title, body = _parse_xml(bytes(raw_bytes))
    elif ctype.startswith("text/") or ctype == "":
        stripped = text.lstrip()
        lowered = stripped[:512].lower()
        if lowered.startswith(("<!doctype html", "<html")):
            kind = "html"
            title, body = _parse_html(text)
        elif lowered.startswith(("{", "[")) and not lowered.startswith("{{"):
            kind = "json"
            try:
                parsed = json.loads(text)
            except ValueError:
                kind = "text"
                body = common.normalize_text(text)
            else:
                body = common.normalize_text(json.dumps(parsed, ensure_ascii=False, sort_keys=True, indent=2))
        elif lowered.startswith("<?xml"):
            kind = "xml"
            title, body = _parse_xml(bytes(raw_bytes))
        else:
            kind = "text"
            body = common.normalize_text(text)
    else:
        raise FetchError("unsupported_content", f"不支持的内容类型：{ctype or '未知'}")
    if not body:
        raise FetchError("empty_content", "清洗后没有可用文本")
    return {"title": title, "text": body, "kind": kind}


def fetch_url(
    url: str,
    *,
    allow_loopback: bool = False,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    client: httpx.Client | None = None,
    resolver: Callable | None = None,
    user_agent: str = BROWSER_UA,
) -> dict:
    """抓取网址并返回原始字节与响应信息；不自动携带 Cookie 或鉴权头。"""
    current = validate_url(url, allow_loopback=allow_loopback)
    owned = client is None
    if client is None:
        client = httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            trust_env=_trust_env_for(current),
        )
    try:
        for hop in range(max_redirects + 1):
            current = validate_url(current, allow_loopback=allow_loopback)
            parsed = urlparse(current)
            check_resolved_host(
                parsed.hostname or "",
                parsed.port,
                allow_loopback=allow_loopback,
                resolver=resolver,
            )
            headers = {
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/json,application/xml,text/xml,application/rss+xml,application/atom+xml,text/plain;q=0.8,*/*;q=0.5",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }
            try:
                with client.stream("GET", current, headers=headers) as response:
                    status = response.status_code
                    if status in _REDIRECT_STATUSES:
                        location = response.headers.get("location")
                        if not location:
                            raise FetchError("invalid_redirect", "重定向缺少 Location", status=status)
                        if hop >= max_redirects:
                            raise FetchError("too_many_redirects", f"重定向超过 {max_redirects} 次", status=status)
                        current = validate_url(urljoin(current, location), allow_loopback=allow_loopback)
                        continue
                    if status < 200 or status >= 300:
                        raise FetchError("http_error", f"上游返回 {status}", status=status)
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        if len(body) + len(chunk) > max_bytes:
                            raise FetchError("response_too_large", f"响应超过 {max_bytes} 字节上限", status=status)
                        body.extend(chunk)
                    if not body:
                        raise FetchError("empty_response", "响应体为空", status=status)
                    raw = bytes(body)
                    return {
                        "url": current,
                        "status": status,
                        "content_type": response.headers.get("content-type", ""),
                        "raw_bytes": raw,
                        "raw_hash": common.sha256_hex(raw),
                    }
            except FetchError:
                raise
            except httpx.TimeoutException as exc:
                raise FetchError("timeout", "抓取超时", status=None) from exc
            except httpx.HTTPError as exc:
                raise FetchError("network_error", "上游请求失败：" + type(exc).__name__) from exc
        raise FetchError("too_many_redirects", f"重定向超过 {max_redirects} 次")
    finally:
        if owned and client is not None:
            client.close()


class HostRateLimiter:
    """同一主机串行抓取且相邻请求至少间隔 min_interval 秒。"""

    def __init__(
        self,
        min_interval: float = DEFAULT_MIN_HOST_INTERVAL,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.min_interval = float(min_interval)
        self._clock = clock
        self._sleep = sleep
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str) -> None:
        key = (host or "").lower()
        with self._lock:
            now = self._clock()
            last = self._last.get(key)
            if last is not None and now < last + self.min_interval:
                self._sleep(last + self.min_interval - now)
                now = self._clock()
            self._last[key] = now
