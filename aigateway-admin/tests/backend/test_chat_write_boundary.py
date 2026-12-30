"""议题 #127：对话写覆盖与敏感操作页面边界。

设计：docs/design/127-对话写覆盖与敏感操作页面边界.md。本文件只放测试与假上游传输（Mock），不含实现改动。
覆盖：
- AC-1 11 类写操作的对话写表单与页面接口共用同一动作映射、同一敏感操作二次验证与同一组写 kind；
- AC-2 系统提示词三类页面边界引导与 README 边界口径（实现前 RED）；
- AC-2 工具清单、写表单注册、run_tool 对入驻/组织邀请/团队邀请/SSO 写入的拒绝守卫与页面入口/权限不变。
"""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import routes as chat_routes
from server.chat import write as chat_write
from server.chat.forms import WRITE_KIND_ORDER

ADMIN_ROOT = Path(__file__).resolve().parents[2]

WRITE_KINDS_127 = (
    "alert_channel_upsert",
    "alert_rule_upsert",
    "alert_silence_add",
    "alert_silence_end",
    "alert_event_ack",
    "alert_evaluate",
    "tracking_run",
    "key_set_expiry",
    "subscription_lifecycle_run",
    "cost_allocation_run",
    "model_sync",
)

PAGE_ONLY_TOOLS = (
    "propose_onboarding_mail_upsert",
    "propose_onboarding_mail_template_upsert",
    "propose_onboarding_policy_upsert",
    "propose_org_invite",
    "propose_team_invite",
    "propose_sso_bind",
    "propose_sso_unbind",
    "propose_sso_provider_upsert",
    "onboarding_mail_upsert",
    "org_invite",
    "team_invite",
    "sso_bind",
)

PAGE_ONLY_KIND_TOKENS = ("onboarding", "sso", "org_invite", "team_invite", "invitation")


def _assert_prompt_boundary(testcase: unittest.TestCase, prompt: str) -> None:
    """系统提示词必须写明三类操作不进对话、不调用工具/不落库/不索要凭据并给出页面入口。"""
    testcase.assertIn("入驻", prompt, "提示词应提到入驻邮件/模板/策略")
    testcase.assertIn("邀请", prompt, "提示词应提到组织/团队邀请")
    testcase.assertTrue(any(word in prompt for word in ("SSO", "sso", "单点登录")), "提示词应提到 SSO 绑定/解绑")
    for marker in ("账号入驻", "/onboarding", "邀请成员", "安全设置", "/security"):
        testcase.assertIn(marker, prompt, "提示词应给出页面入口：" + marker)
    testcase.assertTrue(
        any(word in prompt for word in ("不要调用工具", "不调用工具", "不要使用工具", "不调用任何工具", "不得调用工具")),
        "提示词应要求遇到这类请求不调用工具",
    )
    testcase.assertTrue(
        any(word in prompt for word in ("不尝试落库", "不要尝试落库", "不要落库", "不落库", "不写库", "不要写库", "不得落库")),
        "提示词应要求不尝试落库",
    )
    testcase.assertTrue(
        any(word in prompt for word in ("不索要凭据", "不要索要凭据", "不索要", "不要索要", "不索取凭据")),
        "提示词应要求不索要凭据",
    )
    testcase.assertIn("propose_*", prompt, "既有配置类先出表单规则不应丢失")
    testcase.assertIn("不要输出或索要密钥", prompt, "既有密钥零暴露规则不应丢失")


class PageBoundaryPromptTests(unittest.TestCase):
    def test_prompt_guides_onboarding_invite_and_sso_to_pages(self) -> None:
        _assert_prompt_boundary(self, chat_routes.SYSTEM_PROMPT)

    def test_readme_documents_chat_page_boundary(self) -> None:
        readme = (ADMIN_ROOT / "README.md").read_text(encoding="utf-8")
        match = re.search(r"^## 对话通道.*?(?=^## |\Z)", readme, re.M | re.S)
        self.assertIsNotNone(match, "aigateway-admin/README.md 缺少「对话通道」一节")
        section = match.group(0)
        for marker in ("入驻", "邀请", "SSO", "账号入驻", "/onboarding", "邀请成员", "安全设置", "/security"):
            self.assertIn(marker, section, "README 对话通道一节应写明页面边界与入口：" + marker)


class ModelRequestBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_request_carries_boundary_prompt_and_no_page_only_tools(self) -> None:
        captured: dict = {}

        class FakeResponse:
            status_code = 200

            def json(self):
                return {"choices": [{"message": {"content": "好的。"}, "finish_reason": "stop"}]}

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, json=None, headers=None):
                captured["body"] = json
                return FakeResponse()

        with mock.patch.object(chat_routes.httpx, "AsyncClient", FakeClient), (
            mock.patch.object(chat_routes, "_api_key", return_value="test-key")
        ), mock.patch.dict(os.environ, {"CHAT_LLM_STREAM": "0"}, clear=False):
            events = [
                item
                async for item in chat_routes._ask_model(
                    [{"role": "user", "content": "帮我配置入驻邮件"}], allow_tools=True, role="platform_admin"
                )
            ]
        self.assertTrue(events)
        messages = captured["body"]["messages"]
        self.assertEqual(messages[0]["role"], "system")
        _assert_prompt_boundary(self, messages[0]["content"])
        tool_names = [item["function"]["name"] for item in captured["body"]["tools"]]
        for kind in WRITE_KINDS_127:
            self.assertIn("propose_" + kind, tool_names)
        for name in PAGE_ONLY_TOOLS:
            self.assertNotIn(name, tool_names)


class PageBoundaryGuardTests(unittest.TestCase):
    def test_chat_info_tools_exclude_page_only_writes_for_all_roles(self) -> None:
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            for name in PAGE_ONLY_TOOLS:
                self.assertNotIn(name, names, (role, name))
                self.assertFalse(chat_routes._tool_allowed(role, name, {}), (role, name))
        platform_names = [item["function"]["name"] for item in chat_routes._tool_schemas("platform_admin")]
        for kind in WRITE_KINDS_127:
            self.assertIn("propose_" + kind, platform_names)

    def test_run_tool_rejects_page_only_writes(self) -> None:
        for name in PAGE_ONLY_TOOLS:
            self.assertNotIn(name, chat_routes.TOOLS)
            result = chat_routes.run_tool(name, {}, role="platform_admin")
            self.assertFalse(result["ok"], name)
            self.assertIn("没有这个工具", result["error"], name)
            result_without_role = chat_routes.run_tool(name, {})
            self.assertFalse(result_without_role["ok"], name)
            self.assertIn("没有这个工具", result_without_role["error"], name)

    def test_write_registry_excludes_page_only_kinds_and_keeps_account_invite(self) -> None:
        for kind in WRITE_KIND_ORDER:
            for token in PAGE_ONLY_KIND_TOKENS:
                self.assertNotIn(token, kind, "对话写 kind 不应包含页面专属写操作：" + kind)
        self.assertIn("account_invite", WRITE_KIND_ORDER)
        self.assertIn("account_invite", chat_write.WRITE_KINDS)
        self.assertEqual(perm.WRITE_KIND_ACTIONS["account_invite"], "account.write")
        meta = chat_write.WRITE_KINDS["account_invite"]
        self.assertIn("重发邀请", meta["title"])
        self.assertEqual(meta["op"], "account.invite")

    def test_page_entries_routes_and_permissions_unchanged(self) -> None:
        cases = (
            ("PUT", "/api/onboarding/mail", "onboarding.write"),
            ("PUT", "/api/onboarding/mail/templates/welcome", "onboarding.write"),
            ("PUT", "/api/onboarding/policy", "onboarding.write"),
            ("POST", "/api/organizations/org-a/invitations", "org.invite"),
            ("POST", "/api/teams/tm-a/invitations", "team.invite"),
            ("DELETE", "/api/auth/accounts/acc-1/identities/feishu", "sso.write"),
        )
        for method, path, action in cases:
            self.assertEqual(perm.classify_route(method, path), ("action", action), (method, path))
        self.assertTrue(perm.evaluate("platform_admin", "onboarding.write").allowed)
        self.assertFalse(perm.evaluate("ops", "onboarding.write").allowed)
        self.assertTrue(perm.evaluate("org_admin", "org.invite", bound=True).allowed)
        self.assertFalse(perm.evaluate("org_admin", "org.invite", bound=False).allowed)
        self.assertTrue(perm.evaluate("internal_member", "team.invite", bound=True).allowed)
        self.assertFalse(perm.evaluate("internal_member", "team.invite", bound=False).allowed)
        self.assertTrue(perm.evaluate("platform_admin", "sso.write").allowed)
        self.assertFalse(perm.evaluate("org_admin", "sso.write", bound=True).allowed)


class DualLineWriteCoverageTests(unittest.TestCase):
    PAGE_ROUTES = {
        "alert_channel_upsert": ("alert.write", (("POST", "/api/alerts/channels"),)),
        "alert_rule_upsert": ("alert.write", (("POST", "/api/alerts/rules"),)),
        "alert_silence_add": ("alert.write", (("POST", "/api/alerts/silences"),)),
        "alert_silence_end": ("alert.write", (("POST", "/api/alerts/silences/sil_1/end"),)),
        "alert_event_ack": ("alert.write", (("POST", "/api/alerts/events/1/ack"),)),
        "alert_evaluate": ("alert.write", (("POST", "/api/alerts/evaluate"),)),
        "tracking_run": (
            "config.write",
            (
                ("POST", "/api/tracking/run"),
                ("POST", "/api/tracking/providers/deepseek/sources/pricing/retry"),
            ),
        ),
        "key_set_expiry": ("key.write", ()),
        "subscription_lifecycle_run": ("price.write", (("POST", "/api/subscriptions/lifecycle/run"),)),
        "cost_allocation_run": ("price.write", (("POST", "/api/costs/allocation/run"),)),
        "model_sync": ("probe.run", (("POST", "/api/providers/deepseek/model-sync"),)),
    }

    def test_eleven_kinds_share_page_action_and_routes(self) -> None:
        for kind, (action, routes) in self.PAGE_ROUTES.items():
            self.assertIn(kind, WRITE_KIND_ORDER, kind)
            self.assertIn(kind, chat_write.WRITE_KINDS, kind)
            self.assertEqual(perm.WRITE_KIND_ACTIONS[kind], action, kind)
            self.assertEqual(perm.tool_action("propose_" + kind), action, kind)
            for method, path in routes:
                self.assertEqual(perm.classify_route(method, path), ("action", action), (kind, method, path))
        self.assertEqual(perm.WRITE_KIND_EXTRA_ACTIONS.get("subscription_lifecycle_run"), ("config.write", "reload.run"))
        self.assertEqual(perm.action_for_op("key.set_expiry"), "key.write")
        self.assertIn("key.set_expiry", main.SENSITIVE_CHANGE_OPS)

    def test_chat_tool_visibility_matches_page_action_roles(self) -> None:
        expected = {
            "propose_alert_channel_upsert": {"platform_admin", "ops", "cost_admin"},
            "propose_alert_rule_upsert": {"platform_admin", "ops", "cost_admin"},
            "propose_alert_silence_add": {"platform_admin", "ops", "cost_admin"},
            "propose_alert_silence_end": {"platform_admin", "ops", "cost_admin"},
            "propose_alert_event_ack": {"platform_admin", "ops", "cost_admin"},
            "propose_alert_evaluate": {"platform_admin", "ops", "cost_admin"},
            "propose_tracking_run": {"platform_admin", "ops"},
            "propose_key_set_expiry": {"platform_admin"},
            "propose_subscription_lifecycle_run": {"platform_admin"},
            "propose_cost_allocation_run": {"platform_admin", "cost_admin"},
            "propose_model_sync": {"platform_admin", "ops"},
        }
        for tool, allowed_roles in expected.items():
            for role in perm.INTERNAL_ROLES:
                allowed = role in allowed_roles
                self.assertEqual(chat_routes._tool_allowed(role, tool, {}), allowed, (tool, role))
                result = chat_routes.run_tool(tool, {}, role=role)
                if allowed:
                    self.assertNotIn("权限", result.get("error", ""), (tool, role))
                else:
                    self.assertFalse(result["ok"], (tool, role))
                    self.assertIn("权限", result["error"], (tool, role))

    def test_sensitive_operations_require_reauth_on_both_lines(self) -> None:
        self.assertEqual(
            main._sensitive_ops([{"op": "key.set_expiry", "id": "k1", "expires_at": None}]),
            ["key.set_expiry"],
        )


class LifecycleReauthGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.admin = Path(self.tmp.name) / "admin.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.ctx = {"account_id": "acc-1", "login_name": "root", "kind": "internal", "session_id": "s1"}
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
            mock.patch.object(main, "_get_auth_store", side_effect=lambda: self.store),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    async def test_lifecycle_route_requires_reauth_token(self) -> None:
        response = await self.client.post("/api/subscriptions/lifecycle/run")
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json().get("error"), "reauth_required")


if __name__ == "__main__":
    unittest.main()
