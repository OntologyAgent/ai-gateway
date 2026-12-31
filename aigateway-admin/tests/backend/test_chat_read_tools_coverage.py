"""#122 已上线模块对话只读工具补齐与双线权限一致测试。

覆盖 AC-1 至 AC-3：
- 新增只读动作 onboarding.read 与入驻四个 GET 读写分离、页面/接口/对话双线一致；
- 8 个新增对话只读工具（入驻、SSO、模型目录、被拒请求）的声明、动作映射、角色裁剪、
  执行前越权拒绝、字段白名单、凭据零返回与只读不改配置；
- 既有 45 个只读工具的声明、动作映射与返回不变。
"""

from __future__ import annotations

import inspect
import json
import sqlite3
import time
import unittest
from unittest import mock

import server.main as main
from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.onboarding import mail_routes
from server.onboarding import templates as onboarding_templates
from server.onboarding.identities import IdentityProviderRegistry
from server.onboarding.store import OnboardingStore
from tests.backend.portal_fixture import PortalTestBase, expected_chat_tool_count

SMTP_CIPHERTEXT = "ciphertext-SMTP-SECRET-122"
TEMPLATE_BODY_SENTINEL = "TEMPLATE-BODY-SENTINEL-122"
SSO_CLIENT_ID = "sso-client-id-SECRET-122"
SSO_CLIENT_SECRET = "sso-client-secret-SECRET-122"
SSO_AUTHORIZE_URL = "https://idp-secret.example/authorize?client_id=" + SSO_CLIENT_ID
DELIVERY_FAILED_ERROR = "smtp_timeout_122"
DELIVERY_RETRY_ERROR = "smtp_retry_122"

NEW_TOOL_ACTIONS = {
    "onboarding_mail_settings": "onboarding.read",
    "list_onboarding_templates": "onboarding.read",
    "onboarding_policy": "onboarding.read",
    "list_onboarding_deliveries": "onboarding.read",
    "list_sso_providers": "onboarding.read",
    "list_sso_identities": "onboarding.read",
    "list_catalog_models": "catalog.read",
    "list_denied_requests": "audit.read",
}

OLD_TOOL_ACTIONS = {
    "gateway_status": "system.read",
    "runtime_config": "system.read",
    "schema_status": "system.read",
    "list_organizations": "identity.read",
    "list_users": "user.read",
    "list_teams": "team.read",
    "list_projects": "project.read",
    "list_agents": "identity.read",
    "list_dictionary": "identity.read",
    "list_prices": "config.read",
    "list_model_aliases": "config.read",
    "list_endpoint_price_bindings": "config.read",
    "list_price_rules": "config.read",
    "list_official_price_drafts": "config.read",
    "list_provider_fees": "config.read",
    "list_credit_packs": "config.read",
    "list_billing_plans": "config.read",
    "list_subscription_templates": "config.read",
    "list_subscriptions": "config.read",
    "list_subscription_costs": "usage.summary.read",
    "list_change_proposals": "config.read",
    "tracking_status": "config.read",
    "list_tracking_sources": "config.read",
    "list_tracking_runs": "config.read",
    "list_provider_balances": "provider_balance.read",
    "list_quotas": "usage.summary.read",
    "list_model_groups": "config.read",
    "list_alerts": "config.read",
    "list_providers": "config.read",
    "list_endpoints": "config.read",
    "routes_for_model": "config.read",
    "list_keys": "key.read",
    "usage_summary": "usage.summary.read",
    "usage_unpriced": "usage.summary.read",
    "usage_events": "usage.events.read",
    "list_changes": "audit.read",
    "probe_endpoint": "probe.run",
    "provider_model_diff": "probe.run",
    "list_circuits": "system.read",
    "list_backups": "system.read",
    "usage_timezone_status": "system.read",
    "usage_health": "system.read",
    "list_accounts": "account.read",
    "list_permission_matrix": "account.read",
    "list_auth_events": "audit.read",
}

ONBOARDING_READ_ROUTES = (
    ("GET", "/api/onboarding/mail"),
    ("GET", "/api/onboarding/mail/templates"),
    ("GET", "/api/onboarding/policy"),
    ("GET", "/api/onboarding/deliveries"),
)

ONBOARDING_WRITE_ROUTES = (
    ("PUT", "/api/onboarding/mail"),
    ("POST", "/api/onboarding/mail/test"),
    ("PUT", "/api/onboarding/mail/templates/account_invite"),
    ("POST", "/api/onboarding/mail/templates/account_invite/preview"),
    ("POST", "/api/onboarding/mail/templates/account_invite/reset"),
    ("POST", "/api/onboarding/mail/templates/account_invite/test"),
    ("PUT", "/api/onboarding/policy"),
    ("POST", "/api/onboarding/deliveries/mail_1/retry"),
    ("POST", "/api/onboarding/jobs/job_1/retry"),
)

INTERNAL_READ_ROLES = ("platform_admin", "ops", "cost_admin", "internal_readonly")


class _FakeSsoAdapter:
    """只暴露公开属性给注册表；client_id/secret/authorize_url 是不得外泄的哨兵。"""

    def __init__(self, provider_id: str, display_name: str, icon: str | None) -> None:
        self.provider_id = provider_id
        self.display_name = display_name
        self.icon = icon
        self.client_id = SSO_CLIENT_ID
        self.client_secret = SSO_CLIENT_SECRET
        self.authorize_url = SSO_AUTHORIZE_URL

    def authorization_url(self, *, state, redirect_uri, nonce=None, code_challenge=None):
        raise AssertionError("测试不发起 SSO 授权")

    async def exchange_callback(self, **kwargs):
        raise AssertionError("测试不交换 SSO 回调")


class SeededPortalTestBase(PortalTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.onboarding = OnboardingStore(str(self.admin))
        self.role_accounts = {
            "platform_admin": self.root_id,
            "ops": self.create_internal_account("rt-ops", "ops"),
            "cost_admin": self.create_internal_account("rt-cost", "cost_admin"),
            "internal_readonly": self.create_internal_account("rt-readonly", "internal_readonly"),
            "internal_member": self.create_internal_account("rt-member", "internal_member"),
            "machine": self.create_internal_account("rt-machine", "machine"),
        }
        self.other_id = self.create_internal_account("rt-target", "internal_readonly")

        self.onboarding.save_mail_settings(
            {
                "enabled": True,
                "host": "smtp.example.com",
                "port": 587,
                "security": "starttls",
                "username": "smtp-user",
                "password_ciphertext": SMTP_CIPHERTEXT,
                "from_address": "admin@example.com",
                "from_name": "AI Gateway",
                "reply_to": "support@example.com",
                "public_base_url": "https://admin.example.com",
                "site_name": "AI Gateway",
                "support_email": "support@example.com",
            },
            actor="seed",
        )
        html_body = "<p>" + TEMPLATE_BODY_SENTINEL + ' <a href="{{invitation_link}}">接受邀请</a></p>'
        text_body = TEMPLATE_BODY_SENTINEL + " {{invitation_link}}"
        onboarding_templates.save_template(
            self.onboarding,
            "account_invite",
            "邀请 {{site_name}}",
            html_body,
            text_body,
            actor="seed",
        )
        self.onboarding.save_onboarding_policy(
            {
                "self_registration_enabled": True,
                "allowed_email_domains": ["example.com", "gmail.com"],
                "default_account_kind": "internal",
                "default_role": "internal_member",
                "default_organization_id": "org-a",
                "default_org_role": "org_member",
                "default_team_id": "tm-a",
                "default_team_role": "user",
                "default_project_id": "p-a",
                "default_models": ["m-alpha"],
            },
            actor="seed",
        )
        self.pending_delivery = self.onboarding.enqueue_mail_delivery(
            "account_invite",
            "pending@example.com",
            template_key="account_invite",
            template_version=1,
            related_kind="invitation",
            related_id="inv-pending",
        )
        self.registration_delivery = self.onboarding.enqueue_mail_delivery(
            "registration_verify",
            "reg@example.com",
        )
        failed = self.onboarding.enqueue_mail_delivery(
            "test",
            "failed@example.com",
            related_kind="invitation",
            related_id="inv-failed",
        )
        self.onboarding.claim_mail_delivery(failed["id"])
        self.onboarding.mark_mail_delivery_failed(failed["id"], DELIVERY_FAILED_ERROR)
        retry = self.onboarding.enqueue_mail_delivery(
            "account_invite",
            "retry@example.com",
            related_kind="invitation",
            related_id="inv-retry",
        )
        self.onboarding.claim_mail_delivery(retry["id"])
        self.onboarding.schedule_mail_delivery_retry(retry["id"], DELIVERY_RETRY_ERROR, int(time.time()) + 3600)
        sent = self.onboarding.enqueue_mail_delivery("account_invite", "sent@example.com")
        self.onboarding.claim_mail_delivery(sent["id"])
        self.onboarding.mark_mail_delivery_sent(sent["id"])

        self.onboarding.create_account_identity(
            "dingtalk",
            "sub-root-122",
            self.root_id,
            email_at_provider="root@example.com",
            verified_at="2026-12-01T00:00:00Z",
            last_login_at="2026-12-02T00:00:00Z",
        )
        self.onboarding.create_account_identity(
            "dingtalk",
            "sub-ops-122",
            self.role_accounts["ops"],
            email_at_provider="ops@example.com",
            verified_at="2026-12-01T00:00:00Z",
        )
        self.onboarding.create_account_identity(
            "feishu",
            "sub-target-122",
            self.other_id,
            email_at_provider="target@example.com",
            verified_at="2026-12-03T00:00:00Z",
        )

        self.sso_registry = IdentityProviderRegistry()
        self.sso_registry.register(_FakeSsoAdapter("dingtalk", "钉钉", "dingtalk"))
        self.sso_registry.register(_FakeSsoAdapter("feishu", "飞书", None))
        registry_patch = mock.patch.object(main, "_SSO_REGISTRY", self.sso_registry)
        registry_patch.start()
        self.patches.append(registry_patch)

    # ── helpers ─────────────────────────────────────────────

    def _dispatch(self, name: str, args: dict | None = None, *, role: str = "platform_admin", account_id: str | None = None) -> dict:
        names = {item["name"] for item in chat_tools.READ_TOOLS}
        self.assertIn(name, names, "缺少对话只读工具：" + name)
        ctx = {"account_id": account_id or self.root_id, "role": role}
        params = inspect.signature(chat_tools.dispatch).parameters
        kwargs: dict = {"role": role}
        if "ctx" in params:
            kwargs["ctx"] = ctx
        elif "context" in params:
            kwargs["context"] = ctx
        elif "account_id" in params:
            kwargs["account_id"] = ctx["account_id"]
        return chat_tools.dispatch(name, args or {}, **kwargs)

    def _object_payload(self, result: dict, signature_keys: tuple[str, ...], name: str = "对象") -> dict:
        self.assertTrue(result.get("ok"), result)
        if all(key in result for key in signature_keys):
            return {key: value for key, value in result.items() if key != "ok"}
        queue = [value for value in result.values() if isinstance(value, dict)]
        while queue:
            value = queue.pop(0)
            if all(key in value for key in signature_keys):
                return value
            queue.extend(item for item in value.values() if isinstance(item, dict))
        self.fail("工具结果里找不到%s（需要字段 %r）：%r" % (name, signature_keys, result))

    def _list_payload(self, result: dict, key_hints: tuple[str, ...], item_keys: tuple[str, ...]) -> list:
        self.assertTrue(result.get("ok"), result)
        for key in key_hints:
            if isinstance(result.get(key), list):
                return result[key]
        for value in result.values():
            if isinstance(value, list) and value and isinstance(value[0], dict) and all(k in value[0] for k in item_keys):
                return value
        for key in key_hints:
            if key in result and isinstance(result[key], list):
                return result[key]
        self.fail("工具结果里找不到列表（可能键 %r，条目字段 %r）：%r" % (key_hints, item_keys, result))

    def _db_rows(self, path: str, table: str) -> list[tuple]:
        conn = sqlite3.connect(path)
        try:
            return conn.execute("SELECT * FROM %s ORDER BY rowid" % table).fetchall()
        finally:
            conn.close()

    def _use_role(self, role: str) -> str:
        account_id = self.role_accounts.get(role, self.root_id)
        self.use_account(account_id, "internal" if role != "org_admin" else "external")
        return account_id


class OnboardingReadActionAndRouteTests(SeededPortalTestBase):
    async def test_onboarding_read_action_matrix_and_permission_payload(self) -> None:
        self.assertIn("onboarding.read", perm.ACTIONS)
        self.assertEqual(len(perm.ACTIONS), 35)
        expected_rules = {
            "platform_admin": "允许",
            "ops": "允许",
            "cost_admin": "允许",
            "internal_readonly": "允许",
            "internal_member": "禁止",
            "org_admin": "禁止",
            "org_member": "禁止",
            "machine": "永不授予",
        }
        self.assertEqual(perm.MATRIX_ZH["onboarding.read"], expected_rules)
        for role in INTERNAL_READ_ROLES:
            decision = perm.evaluate(role, "onboarding.read")
            self.assertTrue(decision.allowed, role)
            self.assertEqual(decision.scope, "tenant", role)
            self.assertIn("onboarding.read", perm.allowed_actions(role), role)
        for role in ("internal_member", "org_admin", "org_member", "machine"):
            self.assertFalse(perm.evaluate(role, "onboarding.read").allowed, role)
            self.assertFalse(perm.evaluate(role, "onboarding.read", bound=True).allowed, role)
            self.assertNotIn("onboarding.read", perm.allowed_actions(role), role)
        payload = perm.matrix_payload()
        actions = {item["id"]: item for item in payload["actions"]}
        self.assertEqual(len(payload["actions"]), 35)
        self.assertIn("onboarding.read", actions)
        self.assertEqual(actions["onboarding.read"]["rules"], expected_rules)
        # 写动作边界不变
        for role in ("internal_member", "org_admin", "org_member", "machine"):
            self.assertFalse(perm.evaluate(role, "onboarding.write", bound=True).allowed, role)

        self._use_role("platform_admin")
        response = await self.client.get("/api/auth/permissions")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(len(body["roles"]), 8)
        self.assertEqual(len(body["actions"]), 35)
        by_id = {item["id"]: item for item in body["actions"]}
        self.assertEqual(by_id["onboarding.read"]["rules"], expected_rules)

    async def test_onboarding_read_routes_classification_and_http_matrix(self) -> None:
        for method, path in ONBOARDING_READ_ROUTES:
            self.assertEqual(perm.classify_route(method, path), ("action", "onboarding.read"), (method, path))
        for method, path in ONBOARDING_WRITE_ROUTES:
            self.assertEqual(perm.classify_route(method, path), ("action", "onboarding.write"), (method, path))

        for role in INTERNAL_READ_ROLES:
            self._use_role(role)
            for path in (
                "/api/onboarding/mail",
                "/api/onboarding/mail/templates",
                "/api/onboarding/policy",
                "/api/onboarding/deliveries",
            ):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200, (role, path, response.text))
                self.assertNotIn("password_ciphertext", response.text, (role, path))
                self.assertNotIn(SMTP_CIPHERTEXT, response.text, (role, path))
            mail = (await self.client.get("/api/onboarding/mail")).json()
            self.assertTrue(mail["enabled"])
            self.assertEqual(mail["host"], "smtp.example.com")
            self.assertTrue(mail["password_configured"])
            self.assertNotIn("password_ciphertext", mail)

        for role in ("internal_member", "machine"):
            self._use_role(role)
            response = await self.client.get("/api/onboarding/mail")
            self.assertEqual(response.status_code, 403, role)
            self.assertEqual(response.json()["action"], "onboarding.read", role)
            response = await self.client.get("/api/onboarding/policy")
            self.assertEqual(response.status_code, 403, role)
            self.assertEqual(response.json()["action"], "onboarding.read", role)

        self.use_account(self.ext_id, "external")
        for path in ("/api/onboarding/mail", "/api/onboarding/mail/templates", "/api/onboarding/policy", "/api/onboarding/deliveries"):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 403, path)
            self.assertEqual(response.json()["action"], "onboarding.read", path)

        # 写入口仍只归平台超管，且动作保持 onboarding.write
        for role in ("ops", "cost_admin", "internal_readonly", "internal_member", "machine"):
            self._use_role(role)
            put = await self.client.put("/api/onboarding/mail", json={"enabled": False})
            self.assertEqual(put.status_code, 403, role)
            self.assertEqual(put.json()["action"], "onboarding.write", role)
            policy_put = await self.client.put("/api/onboarding/policy", json={"self_registration_enabled": False})
            self.assertEqual(policy_put.status_code, 403, role)
            self.assertEqual(policy_put.json()["action"], "onboarding.write", role)
            retry = await self.client.post("/api/onboarding/jobs/job_1/retry")
            self.assertEqual(retry.status_code, 403, role)
            self.assertEqual(retry.json()["action"], "onboarding.write", role)
        self.use_account(self.ext_id, "external")
        put = await self.client.put("/api/onboarding/mail", json={"enabled": False})
        self.assertEqual(put.status_code, 403)
        self.assertEqual(put.json()["action"], "onboarding.write")


class ExistingReadToolRegressionTests(SeededPortalTestBase):
    async def test_existing_45_read_tool_mapping_and_declarations_unchanged(self) -> None:
        declared = {item["name"] for item in chat_tools.DECLARATIONS}
        self.assertEqual(len(OLD_TOOL_ACTIONS), 45)
        for name, action in OLD_TOOL_ACTIONS.items():
            self.assertIn(name, declared, "既有工具声明丢失：" + name)
            self.assertEqual(perm.READ_TOOL_ACTIONS.get(name), action, "既有工具动作映射被改：" + name)
            self.assertEqual(perm.tool_action(name), action, name)

    async def test_onboarding_write_routes_stay_platform_admin_only(self) -> None:
        for method, path in ONBOARDING_WRITE_ROUTES:
            self.assertEqual(perm.classify_route(method, path), ("action", "onboarding.write"), (method, path))
        self.assertTrue(perm.evaluate("platform_admin", "onboarding.write").allowed)
        for role in ("ops", "cost_admin", "internal_readonly", "internal_member", "org_admin", "org_member", "machine"):
            self.assertFalse(perm.evaluate(role, "onboarding.write", bound=True).allowed, role)
            self.assertFalse(perm.evaluate(role, "onboarding.write", bound=False).allowed, role)


class ChatReadToolDeclarationAndGuardTests(SeededPortalTestBase):
    async def test_new_read_tools_declared_mapped_and_role_filtered(self) -> None:
        declared = {item["name"] for item in chat_tools.DECLARATIONS}
        # 工具全集按注册表动态校验，不硬编码数量，避免新增只读工具后漂移。
        self.assertEqual(declared, {item["name"] for item in chat_tools.READ_TOOLS})
        self.assertEqual(declared, set(perm.READ_TOOL_ACTIONS))
        self.assertEqual(len(chat_tools.READ_TOOLS), len(chat_tools.DECLARATIONS))
        self.assertEqual(len(chat_tools.DECLARATIONS), len(perm.READ_TOOL_ACTIONS))
        self.assertEqual(len(chat_tools.DECLARATIONS), len(declared))
        self.assertEqual(set(perm.READ_TOOL_ACTIONS), declared)
        self.assertEqual(len(chat_tools.DECLARATIONS), len({item["name"] for item in chat_tools.DECLARATIONS}))
        self.assertEqual(len(declared), len(chat_tools.DECLARATIONS), "读工具名不得重复")
        for name, action in NEW_TOOL_ACTIONS.items():
            self.assertIn(name, declared, "缺少工具声明：" + name)
            self.assertEqual(perm.READ_TOOL_ACTIONS.get(name), action, name)
            self.assertEqual(perm.tool_action(name), action, name)
        # 既有 45 个只读工具的动作映射与声明不变
        self.assertEqual(len(OLD_TOOL_ACTIONS), 45)
        for name, action in OLD_TOOL_ACTIONS.items():
            self.assertIn(name, declared, "既有工具声明丢失：" + name)
            self.assertEqual(perm.READ_TOOL_ACTIONS.get(name), action, "既有工具动作映射被改：" + name)

        for role in INTERNAL_READ_ROLES:
            names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            for name in NEW_TOOL_ACTIONS:
                self.assertIn(name, names, (role, name))
                self.assertTrue(chat_routes._tool_allowed(role, name, {}), (role, name))
        readonly_names = {item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")}
        self.assertEqual(len(readonly_names), expected_chat_tool_count("internal_readonly"))
        self.assertEqual(
            len(chat_routes._tool_schemas("platform_admin")),
            expected_chat_tool_count("platform_admin"),
        )
        expected_readonly = {
            name for name in declared
            if perm.evaluate("internal_readonly", perm.READ_TOOL_ACTIONS.get(name, "")).allowed
        }
        self.assertEqual(readonly_names, expected_readonly)
        platform_names = {item["function"]["name"] for item in chat_routes._tool_schemas("platform_admin")}
        self.assertTrue(readonly_names.issubset(platform_names))
        expected_platform_reads = {
            name for name in declared
            if perm.evaluate("platform_admin", perm.READ_TOOL_ACTIONS.get(name, "")).allowed
        }
        self.assertTrue(expected_platform_reads.issubset(platform_names))
        self.assertGreater(len(platform_names), len(expected_platform_reads))
        self.assertFalse(any(name.startswith("propose_") for name in readonly_names))
        expected_readonly = {
            item["function"]["name"]
            for item in chat_tools.tool_schemas()
            if perm.evaluate("internal_readonly", perm.READ_TOOL_ACTIONS.get(item["function"]["name"], "")).allowed
            and (item["function"]["name"] != "list_auth_events" or perm.audit_filter_for("internal_readonly") is None)
        }
        self.assertEqual(readonly_names, expected_readonly)
        self.assertEqual(len(chat_routes._tool_schemas("platform_admin")), len(chat_routes.TOOLS))

        member_names = {item["function"]["name"] for item in chat_routes._tool_schemas("internal_member")}
        for name in NEW_TOOL_ACTIONS:
            self.assertNotIn(name, member_names, name)
            self.assertFalse(chat_routes._tool_allowed("internal_member", name, {}), name)
            denied = chat_routes.run_tool(name, {}, role="internal_member")
            self.assertFalse(denied.get("ok"), name)
            self.assertIn("权限", str(denied.get("error")), name)

    async def test_list_sso_identities_account_id_extra_action_rejected_before_read(self) -> None:
        for role in ("ops", "cost_admin", "internal_readonly"):
            self.assertTrue(chat_routes._tool_allowed(role, "list_sso_identities", {}), role)
            self.assertFalse(
                chat_routes._tool_allowed(role, "list_sso_identities", {"account_id": self.other_id}),
                role,
            )
            with mock.patch.object(chat_tools, "dispatch", side_effect=AssertionError("越权时不应取数")) as mocked:
                denied = chat_routes.run_tool(
                    "list_sso_identities", {"account_id": self.other_id}, role=role,
                )
            self.assertFalse(denied.get("ok"), role)
            self.assertIn("权限", str(denied.get("error")), role)
            mocked.assert_not_called()
        # 平台超管具备 account.read，可以查指定账号绑定
        self.assertTrue(
            chat_routes._tool_allowed("platform_admin", "list_sso_identities", {"account_id": self.other_id})
        )
        allowed = self._dispatch("list_sso_identities", {"account_id": self.other_id}, role="platform_admin")
        items = self._list_payload(allowed, ("identities",), ("provider", "external_subject"))
        self.assertEqual([item["external_subject"] for item in items], ["sub-target-122"])

    async def test_chat_info_visibility_and_external_or_member_blocked(self) -> None:
        for role in INTERNAL_READ_ROLES:
            self._use_role(role)
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 200, (role, info.text))
            tools = set(info.json()["tools"])
            for name in NEW_TOOL_ACTIONS:
                self.assertIn(name, tools, (role, name))
            self.assertEqual(len(tools), expected_chat_tool_count(role), role)
            self.assertEqual(
                tools,
                {item["function"]["name"] for item in chat_routes._tool_schemas(role)},
                role,
            )
            self.assertEqual(len(tools), len(set(tools)), role)
            if role == "platform_admin":
                self.assertEqual(len(tools), len(chat_routes.TOOLS), role)
            if role == "internal_readonly":
                self.assertFalse(any(name.startswith("propose_") for name in tools), role)
        for role in ("internal_member", "machine"):
            self._use_role(role)
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, role)
            self.assertEqual(info.json()["action"], "chat.use", role)
            chat = await self.client.post("/api/chat", json={"message": "你好"})
            self.assertEqual(chat.status_code, 403, role)
            self.assertEqual(chat.json()["action"], "chat.use", role)
        self.use_account(self.ext_id, "external")
        info = await self.client.get("/api/chat/info")
        self.assertEqual(info.status_code, 403)
        self.assertEqual(info.json()["action"], "chat.use")
        chat = await self.client.post("/api/chat", json={"message": "你好"})
        self.assertEqual(chat.status_code, 403)
        self.assertEqual(chat.json()["action"], "chat.use")


class OnboardingToolsDataConsistencyTests(SeededPortalTestBase):
    async def test_onboarding_mail_settings_matches_page_and_hides_credentials(self) -> None:
        self._use_role("platform_admin")
        page = await self.client.get("/api/onboarding/mail")
        self.assertEqual(page.status_code, 200, page.text)
        expected = page.json()
        self.assertNotIn("password_ciphertext", expected)
        self.assertTrue(expected["password_configured"])
        result = self._dispatch("onboarding_mail_settings", {})
        payload = self._object_payload(
            result, ("host", "port", "enabled", "password_configured"), "邮件配置",
        )
        self.assertEqual(payload, expected)
        self.assertNotIn("password", {key for key in payload if key != "password_configured"})
        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(SMTP_CIPHERTEXT, blob)
        self.assertNotIn("password_ciphertext", blob)
        # 非平台超管内部角色也能通过对话看到同一份配置
        for role in ("ops", "cost_admin", "internal_readonly"):
            account_id = self._use_role(role)
            other = self._dispatch("onboarding_mail_settings", {}, role=role, account_id=account_id)
            other_payload = self._object_payload(
                other, ("host", "port", "enabled", "password_configured"), "邮件配置",
            )
            self.assertEqual(other_payload, expected, role)

    async def test_onboarding_templates_list_compact_and_single_body_on_demand(self) -> None:
        self._use_role("platform_admin")
        page = await self.client.get("/api/onboarding/mail/templates")
        self.assertEqual(page.status_code, 200, page.text)
        page_rows = {row["template_key"]: row for row in page.json()["templates"]}
        self.assertIn("account_invite", page_rows)
        self.assertIn(TEMPLATE_BODY_SENTINEL, page_rows["account_invite"]["html_body"])

        listed = self._dispatch("list_onboarding_templates", {})
        self.assertTrue(listed.get("ok"), listed)
        items = self._list_payload(listed, ("templates",), ("template_key", "subject", "version"))
        by_key = {item["template_key"]: item for item in items}
        self.assertEqual(set(by_key), set(page_rows))
        self.assertNotIn(TEMPLATE_BODY_SENTINEL, json.dumps(listed, ensure_ascii=False))
        for key, item in by_key.items():
            self.assertNotIn("html_body", item)
            self.assertNotIn("text_body", item)
            row = page_rows[key]
            self.assertEqual(item["subject"], row["subject"], key)
            self.assertEqual(item["version"], row["version"], key)
            self.assertEqual(item["updated_by"], row["updated_by"], key)
            self.assertEqual(item["updated_at"], row["updated_at"], key)
            self.assertTrue(
                any(
                    isinstance(value, int) and value in (len(row["html_body"]), len(row["text_body"]))
                    for value in item.values()
                ),
                "模板摘要应含正文字数：" + key,
            )

        detail = self._dispatch("list_onboarding_templates", {"template_key": "account_invite"})
        expected_detail = mail_routes._template_payload(page_rows["account_invite"])
        detail_payload = self._object_payload(
            detail, ("template_key", "html_body", "text_body", "version"), "模板详情",
        )
        self.assertEqual(detail_payload, expected_detail)
        self.assertIn(TEMPLATE_BODY_SENTINEL, detail_payload["html_body"])
        invalid = self._dispatch("list_onboarding_templates", {"template_key": "bogus"})
        self.assertFalse(invalid.get("ok"), invalid)

    async def test_onboarding_policy_matches_page_and_validation(self) -> None:
        self._use_role("platform_admin")
        page = await self.client.get("/api/onboarding/policy")
        self.assertEqual(page.status_code, 200, page.text)
        expected = page.json()
        self.assertTrue(expected["self_registration_enabled"])
        self.assertEqual(expected["allowed_email_domains"], ["example.com", "gmail.com"])
        self.assertTrue(any("gmail.com" in item for item in expected["public_domain_warnings"]))
        result = self._dispatch("onboarding_policy", {})
        payload = self._object_payload(
            result,
            ("self_registration_enabled", "allowed_email_domains", "validation", "public_domain_warnings"),
            "入驻策略",
        )
        self.assertEqual(payload, expected)
        for role in ("ops", "cost_admin", "internal_readonly"):
            account_id = self._use_role(role)
            page_role = await self.client.get("/api/onboarding/policy")
            self.assertEqual(page_role.status_code, 200, role)
            tool_role = self._dispatch("onboarding_policy", {}, role=role, account_id=account_id)
            payload_role = self._object_payload(
                tool_role,
                ("self_registration_enabled", "allowed_email_domains", "validation", "public_domain_warnings"),
                "入驻策略",
            )
            self.assertEqual(payload_role, page_role.json(), role)

    async def test_onboarding_deliveries_filters_failed_pending_and_matches_page(self) -> None:
        self._use_role("platform_admin")
        page = await self.client.get("/api/onboarding/deliveries")
        self.assertEqual(page.status_code, 200, page.text)
        page_items = page.json()["deliveries"]
        self.assertEqual(len(page_items), 5)
        self.assertEqual(set(page_items[0]), set(mail_routes._DELIVERY_PUBLIC_FIELDS))

        all_result = self._dispatch("list_onboarding_deliveries", {})
        self.assertTrue(all_result.get("ok"), all_result)
        all_items = self._list_payload(all_result, ("deliveries",), ("id", "mail_type", "status"))
        self.assertEqual(
            {item["id"] for item in all_items},
            {item["id"] for item in page_items},
        )
        for item in all_items:
            self.assertEqual(set(item), set(mail_routes._DELIVERY_PUBLIC_FIELDS))
            self.assertNotIn("payload", item)
            self.assertNotIn("lease_until", item)

        failed_result = self._dispatch("list_onboarding_deliveries", {"status": "failed"})
        failed_items = self._list_payload(failed_result, ("deliveries",), ("id", "mail_type", "status"))
        self.assertEqual(len(failed_items), 1)
        self.assertEqual(failed_items[0]["status"], "failed")
        self.assertEqual(failed_items[0]["last_error"], DELIVERY_FAILED_ERROR)
        self.assertEqual(failed_items[0]["attempts"], 1)
        page_failed = await self.client.get("/api/onboarding/deliveries?status=failed")
        self.assertEqual(failed_items, page_failed.json()["deliveries"])

        pending_result = self._dispatch("list_onboarding_deliveries", {"status": "pending"})
        pending_items = self._list_payload(pending_result, ("deliveries",), ("id", "mail_type", "status"))
        by_status = {item["id"]: item for item in pending_items}
        self.assertEqual(len(pending_items), 3)
        self.assertIn(self.pending_delivery["id"], by_status)
        retry_items = [item for item in pending_items if item["last_error"] == DELIVERY_RETRY_ERROR]
        self.assertEqual(len(retry_items), 1)
        self.assertIsInstance(retry_items[0]["next_attempt_at"], int)

        typed = self._dispatch(
            "list_onboarding_deliveries", {"mail_type": "registration_verify", "status": "pending", "limit": 1},
        )
        typed_items = self._list_payload(typed, ("deliveries",), ("id", "mail_type", "status"))
        self.assertEqual([item["id"] for item in typed_items], [self.registration_delivery["id"]])
        related = self._dispatch(
            "list_onboarding_deliveries", {"related_kind": "invitation", "related_id": "inv-pending"},
        )
        related_items = self._list_payload(related, ("deliveries",), ("id", "mail_type", "status"))
        self.assertEqual([item["id"] for item in related_items], [self.pending_delivery["id"]])
        invalid = self._dispatch("list_onboarding_deliveries", {"status": "bogus"})
        self.assertFalse(invalid.get("ok"), invalid)

    async def test_sso_providers_and_identities_whitelist_and_scope(self) -> None:
        self._use_role("platform_admin")
        page_providers = await self.client.get("/api/auth/sso/providers")
        self.assertEqual(page_providers.status_code, 200, page_providers.text)
        expected_providers = page_providers.json()["providers"]
        self.assertEqual({item["provider_id"] for item in expected_providers}, {"dingtalk", "feishu"})

        providers = self._dispatch("list_sso_providers", {})
        provider_items = self._list_payload(providers, ("providers",), ("provider_id", "display_name"))
        self.assertEqual(provider_items, expected_providers)
        for item in provider_items:
            self.assertEqual(set(item), {"provider_id", "display_name", "icon"})
        blob = json.dumps(providers, ensure_ascii=False)
        for secret in (SSO_CLIENT_ID, SSO_CLIENT_SECRET, SSO_AUTHORIZE_URL):
            self.assertNotIn(secret, blob)

        page_own = await self.client.get("/api/auth/sso/identities")
        self.assertEqual(page_own.status_code, 200, page_own.text)
        own = self._dispatch("list_sso_identities", {})
        own_items = self._list_payload(own, ("identities",), ("provider", "external_subject"))
        self.assertEqual(own_items, page_own.json()["identities"])
        self.assertEqual([item["external_subject"] for item in own_items], ["sub-root-122"])
        expected_fields = {"provider", "external_subject", "email_at_provider", "verified_at", "last_login_at", "created_at"}
        for item in own_items:
            self.assertEqual(set(item), expected_fields)
        self.assertNotIn("sub-ops-122", json.dumps(own, ensure_ascii=False))

        # 默认查当前账号：ops 只看到自己的绑定，看不到 root 或其他账号
        ops_id = self._use_role("ops")
        ops_own = self._dispatch("list_sso_identities", {}, role="ops", account_id=ops_id)
        ops_items = self._list_payload(ops_own, ("identities",), ("provider", "external_subject"))
        self.assertEqual([item["external_subject"] for item in ops_items], ["sub-ops-122"])

        # 指定 account_id 仅平台超管（account.read）可查，且与用户详情页接口一致
        self._use_role("platform_admin")
        page_other = await self.client.get("/api/auth/accounts/" + self.other_id + "/identities")
        self.assertEqual(page_other.status_code, 200, page_other.text)
        other = self._dispatch("list_sso_identities", {"account_id": self.other_id}, role="platform_admin")
        other_items = self._list_payload(other, ("identities",), ("provider", "external_subject"))
        self.assertEqual(other_items, page_other.json()["identities"])
        self.assertEqual([item["external_subject"] for item in other_items], ["sub-target-122"])

    async def test_all_new_tools_read_only_and_a2ui_tables(self) -> None:
        self._use_role("platform_admin")
        before = {
            table: self._db_rows(str(self.admin), table)
            for table in (
                "admin_mail_settings",
                "admin_mail_templates",
                "admin_mail_template_versions",
                "admin_mail_deliveries",
                "admin_onboarding_policy",
                "admin_account_identities",
                "admin_auth_events",
            )
        }
        registry_before = {
            table: self._db_rows(str(self.registry), table)
            for table in ("model_groups", "model_group_visibility")
        }
        usage_before = {
            table: self._db_rows(str(self.usage), table)
            for table in ("rejected_requests",)
        }
        calls = (
            ("onboarding_mail_settings", {}),
            ("list_onboarding_templates", {}),
            ("onboarding_policy", {}),
            ("list_onboarding_deliveries", {}),
            ("list_sso_providers", {}),
            ("list_sso_identities", {}),
            ("list_catalog_models", {}),
            ("list_denied_requests", {}),
        )
        results = {}
        for name, args in calls:
            result = self._dispatch(name, args)
            self.assertTrue(result.get("ok"), (name, result))
            results[name] = result
            blocks, diagnostics = chat_a2ui.blocks_for_tool(name, result, "p")
            self.assertEqual(diagnostics, [], name)
            tables = [block for block in blocks if block.get("component") == "Table"]
            self.assertTrue(tables, "新增工具缺少表格展示分支：" + name)
            for block in tables:
                self.assertLessEqual(len(block.get("rows") or []), chat_a2ui.MAX_TABLE_ROWS, name)
        blob = json.dumps(results, ensure_ascii=False)
        for secret in (SMTP_CIPHERTEXT, SSO_CLIENT_ID, SSO_CLIENT_SECRET, SSO_AUTHORIZE_URL):
            self.assertNotIn(secret, blob)
        self.assertNotIn("password_ciphertext", blob)
        self.assertNotIn("client_secret", blob)
        for table, rows in before.items():
            self.assertEqual(self._db_rows(str(self.admin), table), rows, "只读工具改动了 " + table)
        for table, rows in registry_before.items():
            self.assertEqual(self._db_rows(str(self.registry), table), rows, "只读工具改动了 " + table)
        for table, rows in usage_before.items():
            self.assertEqual(self._db_rows(str(self.usage), table), rows, "只读工具改动了 " + table)


class CatalogAndDeniedToolTests(SeededPortalTestBase):
    async def test_catalog_models_tool_matches_page_and_hides_cost_fields(self) -> None:
        for role in INTERNAL_READ_ROLES:
            account_id = self._use_role(role)
            page = await self.client.get("/api/catalog/models")
            self.assertEqual(page.status_code, 200, (role, page.text))
            expected_models = page.json()["models"]
            self.assertEqual({item["id"] for item in expected_models}, {"m-alpha", "m-gamma", "m-delta"})
            result = self._dispatch("list_catalog_models", {}, role=role, account_id=account_id)
            models = self._list_payload(result, ("models",), ("id", "display_name", "status"))
            self.assertEqual(models, expected_models, role)
            for item in models:
                self.assertIsNone(item["public_price"])
                self.assertEqual(
                    set(item),
                    {
                        "id", "display_name", "description", "default_context_window",
                        "default_max_output_tokens", "status", "public_price", "metadata",
                    },
                )
                self.assertNotIn("m-beta", item["id"])
                for forbidden in ("cost", "route", "provider", "credential", "secret"):
                    self.assertFalse(
                        any(forbidden in key.lower() for key in item),
                        (forbidden, item),
                    )

        self._use_role("platform_admin")
        filtered = self._dispatch("list_catalog_models", {"model_id": "m-alpha"})
        filtered_items = self._list_payload(filtered, ("models",), ("id", "display_name", "status"))
        self.assertEqual([item["id"] for item in filtered_items], ["m-alpha"])
        unpublished = self._dispatch("list_catalog_models", {"model_id": "m-beta"})
        if unpublished.get("ok"):
            self.assertEqual(self._list_payload(unpublished, ("models",), ("id",)), [])
        else:
            self.assertIn("error", unpublished)

    async def test_denied_requests_tool_matches_page_and_role_filters(self) -> None:
        expected_fields = {"id", "ts", "request_id", "path", "status_code", "reason", "key_prefix", "source_ip", "client_id", "detail", "organization_id"}
        for role in ("platform_admin", "ops", "internal_readonly"):
            account_id = self._use_role(role)
            page = await self.client.get("/api/denied-requests")
            self.assertEqual(page.status_code, 200, (role, page.text))
            expected_rows = page.json()["rejected"]
            self.assertEqual(len(expected_rows), 6, role)
            result = self._dispatch("list_denied_requests", {}, role=role, account_id=account_id)
            rows = self._list_payload(result, ("rejected", "requests", "denied_requests"), ("request_id",))
            self.assertEqual(rows, expected_rows, role)
            for item in rows:
                self.assertEqual(set(item), expected_fields)

        cost_id = self._use_role("cost_admin")
        page_cost = await self.client.get("/api/denied-requests")
        self.assertEqual(page_cost.status_code, 200, page_cost.text)
        cost_rows = self._dispatch("list_denied_requests", {}, role="cost_admin", account_id=cost_id)
        rows = self._list_payload(cost_rows, ("rejected", "requests", "denied_requests"), ("request_id",))
        self.assertEqual(rows, page_cost.json()["rejected"])
        self.assertEqual([item["request_id"] for item in rows], ["r5", "r3", "r2"])
        self.assertTrue(all(item["reason"] in ("quota_exceeded", "rate_limited") for item in rows))

        limited = self._dispatch("list_denied_requests", {"limit": 1}, role="cost_admin", account_id=cost_id)
        limited_rows = self._list_payload(limited, ("rejected", "requests", "denied_requests"), ("request_id",))
        self.assertEqual([item["request_id"] for item in limited_rows], ["r5"])
        page_limited = await self.client.get("/api/denied-requests?limit=1")
        self.assertEqual([item["request_id"] for item in limited_rows], [item["request_id"] for item in page_limited.json()["rejected"]])

        by_status = self._dispatch(
            "list_denied_requests", {"status_code": 429, "reason": "quota_exceeded", "limit": 50},
            role="cost_admin", account_id=cost_id,
        )
        status_rows = self._list_payload(by_status, ("rejected", "requests", "denied_requests"), ("request_id",))
        self.assertEqual([item["request_id"] for item in status_rows], ["r3", "r2"])
        self.assertTrue(all(item["status_code"] == 429 and item["reason"] == "quota_exceeded" for item in status_rows))


if __name__ == "__main__":
    unittest.main()
