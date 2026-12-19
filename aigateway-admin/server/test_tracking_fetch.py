"""V1.2 WP5A：地址安全、抓取限制、内容清洗与哈希、主机限速单测。"""

from __future__ import annotations

import unittest

import httpx

from server.tracking import common, fetcher


def public_resolver(host, port, **kwargs):
    return [(2, 1, 6, "", ("93.184.216.34", port or 443))]


class UrlSafetyTests(unittest.TestCase):
    def test_validate_url_accepts_https_and_loopback_in_test(self):
        self.assertEqual(fetcher.validate_url("https://api-docs.deepseek.com/pricing/"), "https://api-docs.deepseek.com/pricing/")
        self.assertEqual(fetcher.validate_url("https://8.8.8.8/pricing"), "https://8.8.8.8/pricing")
        self.assertEqual(
            fetcher.validate_url("http://127.0.0.1:8765/pricing", allow_loopback=True),
            "http://127.0.0.1:8765/pricing",
        )
        self.assertEqual(fetcher.validate_url("https://localhost:8765/pricing", allow_loopback=True), "https://localhost:8765/pricing")

    def test_validate_url_rejections(self):
        cases = [
            ("", "invalid_url"),
            ("  ", "invalid_url"),
            ("http://example.com/pricing", "invalid_url"),
            ("file:///etc/passwd", "invalid_url"),
            ("ftp://example.com/x", "invalid_url"),
            ("https://user:pass@example.com/pricing", "invalid_url"),
            ("https://user@example.com/pricing", "invalid_url"),
            ("https://localhost/pricing", "invalid_url"),
            ("https://127.0.0.1/pricing", "invalid_url"),
            ("https://10.0.0.8/pricing", "invalid_url"),
            ("https://192.168.1.20/pricing", "invalid_url"),
            ("https://169.254.169.254/latest", "invalid_url"),
            ("https://0.0.0.0/pricing", "invalid_url"),
            ("https://[::1]/pricing", "invalid_url"),
            ("https://[fe80::1]/pricing", "invalid_url"),
            ("https://example.com/pa th", "invalid_url"),
            ("https://example.com/pricing\nX: y", "invalid_url"),
            ("https://example.com/" + "a" * 2048, "invalid_url"),
            ("https://example.com:99999/x", "invalid_url"),
            ("not a url", "invalid_url"),
            (123, "invalid_url"),
        ]
        for url, code in cases:
            with self.subTest(url=url):
                with self.assertRaises(fetcher.FetchError) as ctx:
                    fetcher.validate_url(url)
                self.assertEqual(ctx.exception.code, code)
        with self.assertRaises(fetcher.FetchError):
            fetcher.validate_url("http://example.com/pricing", allow_loopback=True)

    def test_check_resolved_host_blocks_private_dns(self):
        with self.assertRaises(fetcher.FetchError) as ctx:
            fetcher.check_resolved_host("prices.example.test", 443, resolver=lambda h, p, **k: [(2, 1, 6, "", ("10.0.0.9", p))])
        self.assertEqual(ctx.exception.code, "invalid_url")
        with self.assertRaises(fetcher.FetchError):
            fetcher.check_resolved_host("prices.example.test", 443, resolver=lambda h, p, **k: [(2, 1, 6, "", ("169.254.169.254", p))])
        fetcher.check_resolved_host("prices.example.test", 443, resolver=public_resolver)
        with self.assertRaises(fetcher.FetchError) as ctx:
            fetcher.check_resolved_host("loop.example.test", 443, allow_loopback=False, resolver=lambda h, p, **k: [(2, 1, 6, "", ("127.0.0.1", p))])
        self.assertEqual(ctx.exception.code, "invalid_url")
        fetcher.check_resolved_host("loop.example.test", 443, allow_loopback=True, resolver=lambda h, p, **k: [(2, 1, 6, "", ("127.0.0.1", p))])
        def bad_resolver(host, port, **kwargs):
            raise OSError("dns down")
        with self.assertRaises(fetcher.FetchError) as ctx:
            fetcher.check_resolved_host("prices.example.test", 443, resolver=bad_resolver)
        self.assertEqual(ctx.exception.code, "dns_failed")


class FetchUrlTests(unittest.TestCase):
    def test_fetch_follows_redirect_without_credentials(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), dict(request.headers)))
            if str(request.url).endswith("/page"):
                return httpx.Response(302, headers={"location": "/new"})
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content="<html><body>价格页</body></html>".encode())

        client = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            result = fetcher.fetch_url(
                "https://prices.example.test/page", client=client, resolver=public_resolver,
            )
        finally:
            client.close()
        self.assertEqual(result["url"], "https://prices.example.test/new")
        self.assertEqual(result["status"], 200)
        self.assertIn("text/html", result["content_type"])
        self.assertEqual(result["raw_hash"], common.sha256_hex(result["raw_bytes"]))
        self.assertEqual(len(seen), 2)
        for _, headers in seen:
            lowered = {key.lower(): value for key, value in headers.items()}
            self.assertIn("user-agent", lowered)
            self.assertNotIn("authorization", lowered)
            self.assertNotIn("cookie", lowered)

    def test_fetch_limits_and_errors(self):
        def make_client(handler):
            return httpx.Client(transport=httpx.MockTransport(handler))

        # 重定向过多
        client = make_client(lambda request: httpx.Response(302, headers={"location": "/loop"}))
        try:
            with self.assertRaises(fetcher.FetchError) as ctx:
                fetcher.fetch_url("https://prices.example.test/start", client=client, resolver=public_resolver, max_redirects=2)
            self.assertEqual(ctx.exception.code, "too_many_redirects")
        finally:
            client.close()
        # 重定向到危险地址
        client = make_client(lambda request: httpx.Response(302, headers={"location": "http://10.0.0.1/internal"}))
        try:
            with self.assertRaises(fetcher.FetchError) as ctx:
                fetcher.fetch_url("https://prices.example.test/start", client=client, resolver=public_resolver)
            self.assertEqual(ctx.exception.code, "invalid_url")
        finally:
            client.close()
        # 响应超限
        client = make_client(lambda request: httpx.Response(200, content=b"x" * 100))
        try:
            with self.assertRaises(fetcher.FetchError) as ctx:
                fetcher.fetch_url("https://prices.example.test/big", client=client, resolver=public_resolver, max_bytes=64)
            self.assertEqual(ctx.exception.code, "response_too_large")
        finally:
            client.close()
        # HTTP 错误
        client = make_client(lambda request: httpx.Response(404, content=b"not found"))
        try:
            with self.assertRaises(fetcher.FetchError) as ctx:
                fetcher.fetch_url("https://prices.example.test/missing", client=client, resolver=public_resolver)
            self.assertEqual(ctx.exception.code, "http_error")
            self.assertEqual(ctx.exception.status, 404)
        finally:
            client.close()
        # 空响应
        client = make_client(lambda request: httpx.Response(200, content=b""))
        try:
            with self.assertRaises(fetcher.FetchError) as ctx:
                fetcher.fetch_url("https://prices.example.test/empty", client=client, resolver=public_resolver)
            self.assertEqual(ctx.exception.code, "empty_response")
        finally:
            client.close()
        # 超时
        def timeout_handler(request):
            raise httpx.ReadTimeout("slow", request=request)

        client = make_client(timeout_handler)
        try:
            with self.assertRaises(fetcher.FetchError) as ctx:
                fetcher.fetch_url("https://prices.example.test/slow", client=client, resolver=public_resolver)
            self.assertEqual(ctx.exception.code, "timeout")
        finally:
            client.close()
        # 网络错误
        def network_handler(request):
            raise httpx.ConnectError("down", request=request)

        client = make_client(network_handler)
        try:
            with self.assertRaises(fetcher.FetchError) as ctx:
                fetcher.fetch_url("https://prices.example.test/down", client=client, resolver=public_resolver)
            self.assertEqual(ctx.exception.code, "network_error")
        finally:
            client.close()


class ExtractTextTests(unittest.TestCase):
    def test_extract_html_strips_scripts_styles_comments_and_keeps_table_order(self):
        html = """<html><head><title> DeepSeek 价格 </title><style>.x{color:red}</style></head>
        <body><!-- 注释不应出现 --><h1>模型价格</h1><script>alert('坏脚本')</script>
        <table><tr><th>Model</th><th>Price</th></tr><tr><td>deepseek-flash</td><td>$0.30</td></tr>
        <tr><td>deepseek-v4-pro</td><td>$1.20</td></tr></table><p>备注   文本</p></body></html>"""
        result = fetcher.extract_text(html.encode(), "text/html; charset=utf-8", "https://example.com/pricing")
        self.assertEqual(result["kind"], "html")
        self.assertEqual(result["title"], "DeepSeek 价格")
        text = result["text"]
        self.assertIn("模型价格", text)
        self.assertIn("Model | Price", text)
        self.assertIn("deepseek-flash | $0.30", text)
        self.assertIn("deepseek-v4-pro | $1.20", text)
        self.assertIn("备注 文本", text)
        self.assertNotIn("坏脚本", text)
        self.assertNotIn("color:red", text)
        self.assertNotIn("注释不应出现", text)
        self.assertLess(text.index("deepseek-flash"), text.index("deepseek-v4-pro"))

    def test_extract_json_xml_plain_and_content_sniffing(self):
        json_result = fetcher.extract_text(b'{"b": 2, "a": 1}', "application/json", "https://example.com/data.json")
        self.assertEqual(json_result["kind"], "json")
        self.assertEqual(json_result["text"], '{\n"a": 1,\n"b": 2\n}')
        self.assertEqual(fetcher.extract_text(b'{"a":1}', "", "https://example.com/data.json")["kind"], "json")
        self.assertEqual(fetcher.extract_text(b'<!DOCTYPE html><html><body>Hi</body></html>', "", "https://example.com/page")["kind"], "html")
        xml = b"<?xml version='1.0'?><rss><channel><title>Feed</title><item><title>Item A</title><description>Price 1</description></item></channel></rss>"
        xml_result = fetcher.extract_text(xml, "application/rss+xml", "https://example.com/feed")
        self.assertEqual(xml_result["kind"], "xml")
        self.assertEqual(xml_result["title"], "Feed")
        self.assertIn("Item A", xml_result["text"])
        self.assertIn("Price 1", xml_result["text"])
        plain = fetcher.extract_text(b"  line one   two \n\n line   three \n", "text/plain", "https://example.com/readme.txt")
        self.assertEqual(plain["kind"], "text")
        self.assertEqual(plain["text"], "line one two\nline three")

    def test_extract_failures(self):
        cases = [
            (b"", "text/html", "", "empty_response"),
            (b"{\"a\": }", "application/json", "", "parse_error"),
            (b"<rss><broken>", "application/xml", "", "parse_error"),
            (b"\x89PNG", "image/png", "", "unsupported_content"),
            (b"<html><body><script>only()</script></body></html>", "text/html", "", "empty_content"),
        ]
        for raw, ctype, url, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(fetcher.FetchError) as ctx:
                    fetcher.extract_text(raw, ctype, url)
                self.assertEqual(ctx.exception.code, code)


class HostRateLimiterTests(unittest.TestCase):
    def test_host_rate_limiter_spacing(self):
        now = [0.0]
        sleeps = []

        def fake_clock():
            return now[0]

        def fake_sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        limiter = fetcher.HostRateLimiter(min_interval=1.0, clock=fake_clock, sleep=fake_sleep)
        limiter.wait("a.example")
        self.assertEqual(sleeps, [])
        now[0] += 0.4
        limiter.wait("a.example")
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.6)
        limiter.wait("b.example")
        self.assertEqual(len(sleeps), 1)
        limiter.wait("a.example")
        self.assertEqual(len(sleeps), 2)
        self.assertAlmostEqual(sleeps[1], 1.0)


class CommonTests(unittest.TestCase):
    def test_normalize_truncate_hash(self):
        self.assertEqual(common.normalize_text("  a   b \n\n c\td\n"), "a b\nc d")
        self.assertEqual(common.truncate_text("abcdef", 4), ("abc…", True))
        self.assertEqual(common.truncate_text("abc", 4), ("abc", False))
        self.assertEqual(common.truncate_text("abc", 1), ("a", True))
        self.assertEqual(len(common.sha256_hex("x")), 64)


if __name__ == "__main__":
    unittest.main()
