"""V1.2 WP5A：智能体分析、白名单校验与规则回退单测。"""

from __future__ import annotations

import copy
import json
import logging
import os
import unittest
from unittest import mock

import httpx

from server.tracking import analyzer, common


SOURCE = {
    "source_id": "pricing",
    "kind": "price",
    "url": "https://api-docs.deepseek.com/pricing/",
    "label": "DeepSeek 定价",
    "extract_hint": "提取模型单价",
}


def finding(**overrides):
    item = {
        "change_type": "price",
        "change_level": "warning",
        "title": "DeepSeek 输入价格变化",
        "logical_key_hint": "deepseek-v4",
        "summary": "输入单价从 0.30 调整到 0.25 美元。",
        "proposed_fields": {
            "id": "deepseek-v4",
            "model": "deepseek-v4",
            "native_format": "openai_chat",
            "currency": "USD",
            "input_price_micros": 100000,
        },
        "effective_from": "2027-01-01T00:00:00+08:00",
        "effective_to": None,
        "evidence": [
            {
                "excerpt": "deepseek-v4 $0.30 -> $0.25",
                "url": "https://api-docs.deepseek.com/pricing/",
                "source_id": "pricing",
            }
        ],
        "confidence": 0.9,
        "requires_review": False,
    }
    item.update(overrides)
    return item


def envelope(*items):
    return json.dumps({"findings": list(items)}, ensure_ascii=False)


class PromptTests(unittest.TestCase):
    def test_prompt_marks_content_untrusted_and_sanitizes_config(self):
        config = {
            "models": ["deepseek-v4"],
            "nested": {
                "plan": "pro",
                "api_key": "sk-secret-value",
                "password": "pw-secret",
                "authorization": "Bearer tok-secret",
                "cookie": "session-secret",
                "credential_ref": "cred-secret",
            },
            "secret_token": "token-secret",
            "long_text": "x" * 800,
        }
        messages = analyzer.build_messages(
            "deepseek", SOURCE, {"fragments": [{"op": "replace", "old": "a", "new": "b"}], "truncated": False},
            config_summary=config,
            allowed_urls=[SOURCE["url"]],
        )
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("不可信", messages[0]["content"])
        self.assertIn("untrusted_source_content", messages[0]["content"])
        self.assertIn("不得输出密钥", messages[0]["content"])
        user = messages[1]["content"]
        self.assertIn("<untrusted_source_content>", user)
        self.assertIn("</untrusted_source_content>", user)
        self.assertIn("change_type", messages[0]["content"])
        self.assertIn('"fragments"', user)
        for forbidden in ("sk-secret-value", "pw-secret", "tok-secret", "session-secret", "cred-secret", "token-secret"):
            self.assertNotIn(forbidden, user)
        self.assertIn("deepseek-v4", user)
        self.assertIn("pro", user)
        sanitized = analyzer.sanitize_config_summary(config)
        self.assertNotIn("api_key", sanitized["nested"])
        self.assertNotIn("password", sanitized["nested"])
        self.assertNotIn("secret_token", sanitized)
        self.assertLessEqual(len(sanitized["long_text"]), 500)
        # 超长片段被截断
        huge = analyzer.build_messages(
            "deepseek", SOURCE, {"fragments": [{"op": "replace", "old": "x" * 50000, "new": "y" * 50000}]},
        )
        self.assertLess(len(huge[1]["content"]), 40_000)


class ValidateFindingsTests(unittest.TestCase):
    def test_valid_findings_logical_keys_and_unknown_field_drop(self):
        raw = json.dumps(
            {
                "findings": [
                    {**finding(extra="drop"), "evidence": [{"excerpt": "ex", "url": SOURCE["url"], "source_id": "pricing", "unknown": 1}]},
                    finding(
                        change_type="model", title="DeepSeek 新模型", logical_key_hint=None,
                        proposed_fields={"model": "deepseek-v5"},
                        evidence=[{"excerpt": "new model"}],
                    ),
                    finding(
                        change_type="billing_plan", title="Kimi 套餐变化",
                        proposed_fields={"id": "kimi-code-plus"},
                        logical_key_hint=None,
                        evidence=[{"excerpt": "plan", "url": SOURCE["url"], "source_id": "pricing"}],
                    ),
                    finding(
                        change_type="price", title="无编号价格", logical_key_hint=None,
                        proposed_fields={"model": "m", "native_format": "openai_chat", "currency": "CNY"},
                        effective_from=None,
                        evidence=[{"excerpt": "price"}],
                    ),
                    finding(change_type="other", title="说明文字更新", logical_key_hint=None, proposed_fields={}),
                ]
            },
            ensure_ascii=False,
        )
        findings = analyzer.validate_findings(raw, provider_id="deepseek", source=SOURCE)
        self.assertEqual(len(findings), 5)
        first = findings[0]
        self.assertEqual(first["target_op"], "price.publish")
        self.assertEqual(first["logical_key"], "price|deepseek|deepseek-v4")
        self.assertEqual(first["effective_from"], "2026-12-31T16:00:00Z")
        self.assertNotIn("extra", first)
        self.assertEqual(set(first["evidence"][0].keys()), {"excerpt", "url", "source_id"})
        self.assertEqual(findings[1]["target_op"], "endpoint.upsert")
        self.assertEqual(findings[1]["logical_key"], "model|deepseek|deepseek-v5")
        self.assertEqual(findings[1]["evidence"][0]["url"], SOURCE["url"])
        self.assertEqual(findings[1]["evidence"][0]["source_id"], "pricing")
        self.assertEqual(findings[2]["target_op"], "billing_plan.publish")
        self.assertEqual(findings[2]["logical_key"], "billing_plan|deepseek|kimi-code-plus")
        self.assertEqual(findings[3]["logical_key"], "price|deepseek|m|openai_chat|CNY")
        self.assertIsNone(findings[4]["target_op"])
        self.assertTrue(findings[4]["logical_key"].startswith("other|deepseek|"))
        self.assertEqual(len(findings[4]["logical_key"].split("|")[-1]), 16)
        # 同输入逻辑键稳定
        again = analyzer.validate_findings(raw, provider_id="deepseek", source=SOURCE)
        self.assertEqual([item["logical_key"] for item in again], [item["logical_key"] for item in findings])
        # 超过 20 条截断
        many = [finding(title=f"t{i}") for i in range(25)]
        capped = analyzer.validate_findings(json.dumps({"findings": many}), provider_id="deepseek", source=SOURCE)
        self.assertEqual(len(capped), analyzer.MAX_FINDINGS)

    def test_finding_rejections(self):
        base = finding()
        def wrap(**changes):
            item = copy.deepcopy(base)
            item.update(changes)
            return json.dumps({"findings": [item]}, ensure_ascii=False)

        cases = [
            ("{bad", "合法 JSON"),
            ("[]", "JSON 对象"),
            (json.dumps({}), "findings 数组"),
            (json.dumps({"findings": "x"}), "findings 数组"),
            (json.dumps({"findings": [1]}), "JSON 对象"),
            (wrap(change_type="bogus"), "change_type"),
            (wrap(change_level="major"), "change_level"),
            (wrap(title=""), "title"),
            (wrap(title="x" * 201), "title"),
            (wrap(title="bad\x01title"), "title"),
            (wrap(summary="x" * 1001), "summary"),
            (wrap(logical_key_hint="x" * 257), "logical_key_hint"),
            (wrap(logical_key_hint=123), "logical_key_hint"),
            (wrap(proposed_fields=["x"]), "proposed_fields"),
            (wrap(proposed_fields={"big": "x" * 20000}), "proposed_fields"),
            (wrap(effective_from="bad-time"), "effective_from"),
            (wrap(effective_to="2026-01-01T00:00:00Z"), "effective_to"),
            (wrap(effective_to="bad-time"), "effective_to"),
            (wrap(evidence=[]), "evidence"),
            (wrap(evidence=[base["evidence"][0]] * 6), "evidence"),
            (wrap(evidence=["x"]), "是 JSON 对象"),
            (wrap(evidence=[{"excerpt": "", "url": SOURCE["url"], "source_id": "pricing"}]), "excerpt"),
            (wrap(evidence=[{"excerpt": "x" * 501, "url": SOURCE["url"], "source_id": "pricing"}]), "excerpt"),
            (wrap(evidence=[{"excerpt": "ok", "url": "https://evil.example/p", "source_id": "pricing"}]), "不属于给定来源"),
            (wrap(evidence=[{"excerpt": "ok", "url": SOURCE["url"], "source_id": "other"}]), "source_id"),
            (wrap(evidence=[{"excerpt": "ok", "url": 123, "source_id": "pricing"}]), "url 必须是字符串"),
            (wrap(confidence=True), "confidence"),
            (wrap(confidence=-0.1), "confidence"),
            (wrap(confidence=1.01), "confidence"),
            (wrap(confidence="0.9"), "confidence"),
            (wrap(requires_review="yes"), "requires_review"),
        ]
        for index, (raw, fragment) in enumerate(cases):
            with self.subTest(index=index, fragment=fragment):
                with self.assertRaises(analyzer.ValidationError) as ctx:
                    analyzer.validate_findings(raw, provider_id="deepseek", source=SOURCE)
                self.assertIn(fragment, str(ctx.exception))
        missing_review = copy.deepcopy(base)
        missing_review.pop("requires_review")
        with self.assertRaises(analyzer.ValidationError):
            analyzer.validate_findings(json.dumps({"findings": [missing_review]}), provider_id="deepseek", source=SOURCE)

    def test_logical_key_composition(self):
        self.assertEqual(
            analyzer.build_logical_key({"change_type": "price", "logical_key_hint": "p1", "title": "t"}, "deepseek"),
            "price|deepseek|p1",
        )
        self.assertEqual(
            analyzer.build_logical_key({"change_type": "rule", "logical_key_hint": "r1", "title": "t"}, "deepseek"),
            "rule|deepseek|r1",
        )
        self.assertEqual(
            analyzer.build_logical_key(
                {"change_type": "price", "logical_key_hint": None, "title": "t", "proposed_fields": {"model": "m"}},
                "deepseek",
            ),
            "price|deepseek|m|-|-",
        )
        hash_key = analyzer.build_logical_key(
            {"change_type": "price", "logical_key_hint": None, "title": "t", "proposed_fields": {}}, "deepseek"
        )
        self.assertTrue(hash_key.startswith("price|deepseek|title:"))
        for change_type in ("credit_pack", "provider_fee"):
            key = analyzer.build_logical_key(
                {"change_type": change_type, "logical_key_hint": None, "title": "t", "proposed_fields": {"id": "obj-1"}},
                "zhipu",
            )
            self.assertEqual(key, f"{change_type}|zhipu|obj-1")
        self.assertEqual(
            analyzer.build_logical_key({"change_type": "model", "logical_key_hint": None, "title": "t", "proposed_fields": {"model": "m2"}}, "zhipu"),
            "model|zhipu|m2",
        )
        self.assertNotEqual(
            analyzer.build_logical_key({"change_type": "other", "title": "a", "logical_key_hint": None}, "zhipu"),
            analyzer.build_logical_key({"change_type": "other", "title": "b", "logical_key_hint": None}, "zhipu"),
        )


class AnalyzeChangeTests(unittest.TestCase):
    fragments = {"fragments": [{"op": "replace", "old": "price $0.30", "new": "price $0.25"}], "truncated": False}

    def env_without_keys(self):
        return mock.patch.dict(os.environ, {"CHAT_LLM_API_KEY": "", "DEEPSEEK_API_KEY": ""}, clear=False)

    def test_rule_fallback_when_model_not_configured(self):
        with self.env_without_keys():
            result = analyzer.analyze_change("deepseek", SOURCE, "old", "new", fragments=self.fragments)
        self.assertEqual(result["analysis_mode"], "rule")
        self.assertIsNone(result["analysis_model"])
        self.assertEqual(result["attempts"], 0)
        self.assertEqual(result["fallback_reason"], "model_not_configured")
        self.assertEqual(result["prompt_version"], analyzer.PROMPT_VERSION)
        self.assertEqual(len(result["findings"]), 1)
        item = result["findings"][0]
        self.assertEqual(item["change_type"], "other")
        self.assertEqual(item["change_level"], "warning")
        self.assertIsNone(item["target_op"])
        self.assertEqual(item["proposed_fields"], {})
        self.assertTrue(item["requires_review"])
        self.assertEqual(item["confidence"], 0.0)
        self.assertIn("规则回退", item["summary"])
        self.assertEqual(item["evidence"][0]["url"], SOURCE["url"])
        self.assertEqual(item["evidence"][0]["source_id"], "pricing")
        self.assertIn("旧：price $0.30", item["evidence"][0]["excerpt"])
        self.assertTrue(item["logical_key"].startswith("other|deepseek|"))

    def test_invalid_output_retries_once_then_fallback(self):
        calls = []

        def bad_call(messages):
            calls.append(messages)
            return "not-json"

        with self.env_without_keys():
            result = analyzer.analyze_change(
                "deepseek", SOURCE, "old", "new", fragments=self.fragments, call_model=bad_call, model_name="m-test"
            )
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["analysis_mode"], "rule")
        self.assertEqual(result["attempts"], 2)
        self.assertIn("不是合法 JSON", result["fallback_reason"])
        self.assertEqual(result["analysis_model"], "m-test")
        self.assertEqual(len(result["findings"]), 1)
        # 第一次输出不合法、第二次合法：走 LLM
        calls2 = []
        outputs = ["bad", envelope(finding())]

        def retry_call(messages):
            calls2.append(messages)
            return outputs.pop(0)

        with self.env_without_keys():
            ok = analyzer.analyze_change(
                "deepseek", SOURCE, "old", "new", fragments=self.fragments, call_model=retry_call, model_name="m-test"
            )
        self.assertEqual(len(calls2), 2)
        self.assertEqual(ok["analysis_mode"], "llm")
        self.assertEqual(ok["attempts"], 2)
        self.assertIsNone(ok["fallback_reason"])
        self.assertEqual(ok["findings"][0]["change_type"], "price")
        self.assertEqual(ok["findings"][0]["confidence"], 0.9)
        self.assertEqual(ok["analysis_model"], "m-test")

    def test_model_exception_and_validation_failure_paths(self):
        def raising_call(messages):
            raise RuntimeError("boom")

        with self.env_without_keys():
            result = analyzer.analyze_change("deepseek", SOURCE, "old", "new", fragments=self.fragments, call_model=raising_call)
        self.assertEqual(result["analysis_mode"], "rule")
        self.assertEqual(result["attempts"], 1)
        self.assertIn("model_call_failed:RuntimeError", result["fallback_reason"])

        def unavailable(messages):
            raise analyzer.ModelUnavailable("模型不可达")

        with self.env_without_keys():
            result2 = analyzer.analyze_change("deepseek", SOURCE, "old", "new", fragments=self.fragments, call_model=unavailable)
        self.assertEqual(result2["analysis_mode"], "rule")
        self.assertIn("模型不可达", result2["fallback_reason"])

        # 校验失败（白名单）重试两次后回退，且不把模型原文写进错误/摘要
        calls = []
        def invalid_finding(messages):
            calls.append(1)
            return envelope(finding(evidence=[{"excerpt": "ok", "url": "https://evil.example/x", "source_id": "pricing"}]))

        with self.env_without_keys():
            result3 = analyzer.analyze_change("deepseek", SOURCE, "old", "new", fragments=self.fragments, call_model=invalid_finding)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result3["analysis_mode"], "rule")
        self.assertIn("不属于给定来源", result3["fallback_reason"])

    def test_effective_missing_fragment_and_llm_model_name(self):
        # 模型未给生效期时保留 None 并保持有效
        raw = envelope(finding(effective_from=None, requires_review=True))
        with self.env_without_keys():
            result = analyzer.analyze_change(
                "deepseek", SOURCE, "old", "new", fragments=self.fragments,
                call_model=lambda messages: raw, model_name="custom-model",
            )
        self.assertEqual(result["analysis_mode"], "llm")
        self.assertIsNone(result["findings"][0]["effective_from"])
        self.assertTrue(result["findings"][0]["requires_review"])
        self.assertEqual(result["analysis_model"], "custom-model")
        # 规则回退不猜测字段，即使片段里像 JSON 字段
        tricky = {"fragments": [{"op": "replace", "old": '{"input_price_micros": 1}', "new": '{"input_price_micros": 2}'}], "truncated": False}
        with self.env_without_keys():
            fallback = analyzer.analyze_change("deepseek", SOURCE, "", "", fragments=tricky)
        self.assertEqual(fallback["findings"][0]["proposed_fields"], {})
        self.assertIsNone(fallback["findings"][0]["target_op"])
        self.assertEqual(fallback["findings"][0]["change_type"], "other")


class DefaultModelCallTests(unittest.TestCase):
    def test_missing_key_and_successful_call_redacts_key_in_logs(self):
        with mock.patch.dict(os.environ, {"CHAT_LLM_API_KEY": "", "DEEPSEEK_API_KEY": ""}, clear=False):
            with self.assertRaises(analyzer.ModelUnavailable):
                analyzer.default_model_call([{"role": "user", "content": "hi"}])
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                {
                    "url": str(request.url),
                    "auth": request.headers.get("authorization"),
                    "body": json.loads(request.content.decode()),
                }
            )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": envelope(finding())}}], "usage": {"total_tokens": 42}},
                headers={"content-type": "application/json"},
            )

        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(self.format(record))

        capture = Capture()
        logger = logging.getLogger("agw.tracking")
        old_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(capture)
        client = httpx.Client(transport=httpx.MockTransport(handler))
        secret = "sk-secret-model-key-123"
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "CHAT_LLM_API_KEY": secret,
                    "DEEPSEEK_API_KEY": "",
                    "CHAT_LLM_BASE_URL": "https://llm.example.test/v1",
                    "CHAT_LLM_MODEL": "m-test",
                },
                clear=False,
            ):
                content = analyzer.default_model_call([{"role": "user", "content": "hello"}], http_client=client)
        finally:
            client.close()
            logger.removeHandler(capture)
            logger.setLevel(old_level)
        self.assertEqual(json.loads(content), {"findings": [finding()]})
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["url"], "https://llm.example.test/v1/chat/completions")
        self.assertEqual(seen[0]["auth"], "Bearer " + secret)
        self.assertEqual(seen[0]["body"]["model"], "m-test")
        self.assertEqual(seen[0]["body"]["messages"], [{"role": "user", "content": "hello"}])
        self.assertFalse(seen[0]["body"]["stream"])
        self.assertTrue(any("tracking model call" in line for line in records))
        self.assertFalse(any(secret in line for line in records), records)

    def test_error_responses_and_deepseek_key_fallback(self):
        def make_client(status, body=None):
            def handler(request):
                return httpx.Response(status, json=body if body is not None else {})
            return httpx.Client(transport=httpx.MockTransport(handler))

        with mock.patch.dict(
            os.environ,
            {"CHAT_LLM_API_KEY": "", "DEEPSEEK_API_KEY": "sk-fallback-key", "CHAT_LLM_BASE_URL": "https://llm.example.test", "CHAT_LLM_MODEL": "m"},
            clear=False,
        ):
            client = make_client(200, {"choices": [{"message": {"content": "{}"}}]})
            try:
                self.assertEqual(analyzer.default_model_call([], http_client=client), "{}")
            finally:
                client.close()
            for status, body in ((401, {"error": "unauthorized"}), (200, {"choices": []}), (200, "not-json")):
                client = make_client(status, body) if not isinstance(body, str) else httpx.Client(
                    transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body.encode()))
                )
                try:
                    with self.assertRaises(analyzer.ModelUnavailable):
                        analyzer.default_model_call([], http_client=client, timeout=1)
                finally:
                    client.close()


if __name__ == "__main__":
    unittest.main()
