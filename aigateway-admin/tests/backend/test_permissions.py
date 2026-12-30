"""server/permissions.py 单元测试（标准库 unittest）。"""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server.auth.store import (
    AuthError,
    AuthStore,
    SchemaError,
)
from server.auth import permissions as perm
from server.chat import tools as chat_tools
from server.chat import write as chat_write


class MatrixTests(unittest.TestCase):
    def test_matrix_shape_and_action_coverage(self):
        """矩阵结构不变量：34 个动作 × 8 个角色，动作集合与 ORDER 一致、每格都是已登记规则。"""
        self.assertEqual(len(perm.ACTIONS), 34)
        self.assertEqual(len(perm.ROLES), 8)
        self.assertEqual(list(perm.ACTIONS), [row[0] for row in perm.ACTION_ROWS[:34]])
        self.assertEqual(list(perm.MATRIX_ZH), list(perm.ACTIONS))
        allowed_rules = {"允许", "禁止", "永不授予", "仅绑定范围", "本组织相关", "配置类", "价格与配额类", "按令牌授权"}
        for action in perm.ACTIONS:
            row = perm.MATRIX_ZH[action]
            self.assertEqual(set(row), set(perm.ROLES), action)
            for role in perm.ROLES:
                self.assertIn(row[role], allowed_rules, (action, role, row[role]))

    def test_evaluate_rules_all_cells(self):
        for action in perm.ACTIONS:
            for role in perm.ROLES:
                rule = perm.MATRIX_ZH[action][role]
                if rule == "允许":
                    d = perm.evaluate(role, action)
                    self.assertTrue(d.allowed, (role, action))
                    self.assertEqual(d.scope, "tenant")
                elif rule in ("禁止", "永不授予"):
                    d = perm.evaluate(role, action)
                    self.assertFalse(d.allowed, (role, action))
                elif rule in ("仅绑定范围", "本组织相关"):
                    d = perm.evaluate(role, action)
                    self.assertFalse(d.allowed, (role, action))
                    self.assertEqual(d.reason, "no_binding")
                    d2 = perm.evaluate(role, action, bound=True)
                    self.assertTrue(d2.allowed, (role, action))
                elif rule == "配置类":
                    d = perm.evaluate(role, action)
                    self.assertTrue(d.allowed, (role, action))
                    self.assertEqual(d.audit_filter, "config")
                elif rule == "价格与配额类":
                    d = perm.evaluate(role, action)
                    self.assertTrue(d.allowed, (role, action))
                    self.assertEqual(d.audit_filter, "price_quota")
                elif rule == "按令牌授权":
                    d = perm.evaluate(role, action)
                    self.assertFalse(d.allowed, (role, action))
                    self.assertEqual(d.reason, "machine_token_disabled")
                else:
                    self.fail(f"未覆盖的规则 {rule!r} ({role}/{action})")
        self.assertFalse(perm.evaluate(None, "system.read").allowed)
        self.assertFalse(perm.evaluate("no_such_role", "system.read").allowed)
        self.assertFalse(perm.evaluate("platform_admin", "no.such.action").allowed)
        self.assertFalse(perm.evaluate("platform_admin", "no.such.action", bound=True).allowed)

    def test_internal_role_allowed_actions(self):
        platform = set(perm.allowed_actions("platform_admin"))
        self.assertEqual(platform, set(perm.ACTIONS) - {"quota.request"})
        ops = set(perm.allowed_actions("ops"))
        self.assertIn("config.write", ops)
        self.assertIn("reload.run", ops)
        self.assertNotIn("key.write", ops)
        self.assertNotIn("identity.write", ops)
        self.assertNotIn("account.read", ops)
        cost = set(perm.allowed_actions("cost_admin"))
        self.assertIn("price.write", cost)
        self.assertIn("quota.write", cost)
        self.assertIn("provider_balance.read", cost)
        self.assertNotIn("usage.events.read", cost)
        self.assertNotIn("probe.run", cost)
        readonly = set(perm.allowed_actions("internal_readonly"))
        self.assertIn("key.read", readonly)
        self.assertIn("provider_balance.read", readonly)
        self.assertNotIn("config.write", readonly)
        self.assertNotIn("account.read", readonly)
        self.assertNotIn("probe.run", readonly)
        for action in ("key.write", "user.read", "team.read", "project.read", "identity.read"):
            self.assertTrue(perm.evaluate("org_admin", action, bound=True).allowed, action)
            self.assertTrue(perm.evaluate("org_member", action, bound=True).allowed, action)
            self.assertFalse(perm.evaluate("org_member", action, bound=False).allowed, action)
        # 新增最小权限角色：只有读取与 team.invite 的绑定范围权限，没有任何全租户动作
        self.assertIn("internal_member", perm.ROLES)
        self.assertEqual(perm.allowed_actions("internal_member"), [])
        member_bound = {
            action for action in perm.ACTIONS
            if perm.evaluate("internal_member", action, bound=True).allowed
        }
        self.assertEqual(member_bound, {
            "identity.read", "catalog.read", "key.read", "usage.summary.read",
            "user.read", "team.read", "project.read", "team.invite",
        })
        for action in perm.ACTIONS:
            if action not in member_bound:
                self.assertFalse(perm.evaluate("internal_member", action, bound=True).allowed, action)

    def test_reload_run_allowed_for_platform_admin_and_ops(self):
        """AC-7：只有平台超管与运维能重载；只读、成本与绑定角色不能。"""
        for role in ("platform_admin", "ops"):
            self.assertTrue(perm.evaluate(role, "reload.run").allowed, role)
        for role in ("cost_admin", "internal_readonly", "internal_member", "org_admin", "org_member"):
            self.assertFalse(perm.evaluate(role, "reload.run").allowed, role)

    def test_new_onboarding_action_rules(self):
        """入驻/邀请动作逐角色规则与 contracts/http.md 第 8 节一致。"""
        expected = {
            "onboarding.write": {"platform_admin"},
            "sso.write": {"platform_admin"},
            "org.invite": {"platform_admin", "org_admin"},
            "team.invite": {"platform_admin", "org_admin", "org_member", "internal_member"},
        }
        for action, bound_roles in expected.items():
            self.assertIn(action, perm.ACTIONS)
            for role in perm.ROLES:
                if role == "platform_admin":
                    self.assertTrue(perm.evaluate(role, action, bound=True).allowed, (role, action))
                    self.assertTrue(perm.evaluate(role, action, bound=False).allowed, (role, action))
                elif role in bound_roles:
                    self.assertFalse(perm.evaluate(role, action, bound=False).allowed, (role, action))
                    self.assertEqual(perm.evaluate(role, action, bound=False).reason, "no_binding")
                    self.assertTrue(perm.evaluate(role, action, bound=True).allowed, (role, action))
                else:
                    self.assertFalse(perm.evaluate(role, action, bound=True).allowed, (role, action))
                    self.assertFalse(perm.evaluate(role, action, bound=False).allowed, (role, action))
        for action in expected:
            self.assertEqual(perm.MATRIX_ZH[action]["machine"], "永不授予", action)


    def test_provider_balance_action_matrix(self):
        """新增只读动作：四内部角色允许，成员 / 组织角色禁止，机器账号按令牌授权。"""
        self.assertIn("provider_balance.read", perm.ACTIONS)
        expected_allowed = {"platform_admin", "ops", "cost_admin", "internal_readonly"}
        for role in expected_allowed:
            decision = perm.evaluate(role, "provider_balance.read")
            self.assertTrue(decision.allowed, role)
            self.assertEqual(perm.MATRIX_ZH["provider_balance.read"][role], "允许", role)
        for role in ("internal_member", "org_admin", "org_member"):
            self.assertFalse(perm.evaluate(role, "provider_balance.read", bound=True).allowed, role)
            self.assertEqual(perm.MATRIX_ZH["provider_balance.read"][role], "禁止", role)
        self.assertEqual(perm.MATRIX_ZH["provider_balance.read"]["machine"], "按令牌授权")
        # 不改 probe.run：成本管理员仍不能探测 / 同步模型 / 写配置
        self.assertFalse(perm.evaluate("cost_admin", "probe.run").allowed)
        self.assertEqual(perm.MATRIX_ZH["probe.run"]["cost_admin"], "禁止")


class MappingTests(unittest.TestCase):
    def test_ops_action_mapping(self):
        cases = [
            ("provider.upsert", "config.write"),
            ("provider.set_secret", "config.write"),
            ("endpoint.disable", "config.write"),
            ("org.upsert", "identity.write"),
            ("user.upsert", "user.write"),
            ("user.disable", "user.write"),
            ("user.merge", "user.write"),
            ("org.member.upsert", "team.write"),
            ("org.member.remove", "team.write"),
            ("team.upsert", "team.write"),
            ("team.member.remove", "team.write"),
            ("project.disable", "project.write"),
            ("key.create", "key.write"),
            ("key.set_expiry", "key.write"),
            ("key.set_allowed_models", "key.write"),
            ("price.update", "price.write"),
            ("quota.set", "quota.write"),
            ("alert.rule", "alert.write"),
            ("no.such.op", None),
        ]
        for op, expected in cases:
            self.assertEqual(perm.action_for_op(op), expected, op)
        self.assertEqual(perm.actions_for_ops([{"op": "endpoint.upsert"}, {"op": "key.create"}]), ["config.write", "key.write"])
        self.assertEqual(perm.actions_for_ops([{"op": "org.upsert"}, {"op": "org.member.upsert"}]), ["identity.write", "team.write"])
        self.assertIsNone(perm.actions_for_ops([{"op": "endpoint.upsert"}, {"op": "bogus.op"}]))
        self.assertIsNone(perm.actions_for_ops(["not-a-dict"]))

    def test_tool_action_mapping_matches_declarations(self):
        read_names = {item["name"] for item in chat_tools.DECLARATIONS}
        self.assertEqual(set(perm.READ_TOOL_ACTIONS), read_names)
        kind_names = set(chat_write.WRITE_KINDS)
        self.assertEqual(set(perm.WRITE_KIND_ACTIONS), kind_names)
        for name, action in list(perm.READ_TOOL_ACTIONS.items()) + list(perm.WRITE_KIND_ACTIONS.items()):
            self.assertIn(action, perm.ACTIONS, name)
            if name in kind_names:
                self.assertEqual(perm.tool_action("propose_" + name), action)
            else:
                self.assertEqual(perm.tool_action(name), action)
        self.assertIsNone(perm.tool_action("no_such_tool"))
        self.assertEqual(perm.WRITE_KIND_EXTRA_ACTIONS, {"subscription_lifecycle_run": ("config.write", "reload.run")})
        for kind, actions in perm.WRITE_KIND_EXTRA_ACTIONS.items():
            self.assertIn(kind, perm.WRITE_KIND_ACTIONS)
            for action in actions:
                self.assertIn(action, perm.ACTIONS)
                self.assertNotEqual(perm.WRITE_KIND_ACTIONS[kind], action)
        # M12.12-B：账号与备份写表单走真实执行前守卫，非平台超管直接调用也被拒
        from server.chat import routes as chat

        m12b_forms = (
            "propose_account_create", "propose_account_disable", "propose_account_enable",
            "propose_account_role", "propose_account_invite", "propose_account_reset_password",
            "propose_backup", "propose_dictionary_upsert", "propose_dictionary_disable",
        )
        for name in m12b_forms:
            self.assertTrue(chat._tool_allowed("platform_admin", name, {}), name)
            for role in ("ops", "cost_admin", "internal_readonly"):
                self.assertFalse(chat._tool_allowed(role, name, {}), (role, name))
                result = chat.run_tool(name, {}, role=role)
                self.assertFalse(result.get("ok"), (role, name))
                self.assertIn("没有该工具权限", result.get("error", ""))
        # M5.4 价格表：读工具四内部角色可用，写表单仅平台超管与成本管理员可用
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(chat._tool_allowed(role, "list_prices", {}), role)
        for role in ("platform_admin", "cost_admin"):
            self.assertTrue(chat._tool_allowed(role, "propose_price_publish", {}), role)
        for role in ("ops", "internal_readonly"):
            self.assertFalse(chat._tool_allowed(role, "propose_price_publish", {}), role)
            result = chat.run_tool("propose_price_publish", {}, role=role)
            self.assertFalse(result.get("ok"), role)
            self.assertIn("没有该工具权限", result.get("error", ""))


    def test_new_read_and_write_tool_role_guards(self):
        from server.chat import routes as chat

        for name in (
            "list_provider_balances",
            "list_tracking_sources",
            "list_tracking_runs",
            "list_alerts",
            "list_quotas",
            "list_model_groups",
        ):
            for role in perm.INTERNAL_ROLES:
                self.assertTrue(chat._tool_allowed(role, name, {}), (role, name))
            self.assertFalse(chat._tool_allowed("internal_member", name, {}), name)
            denied = chat.run_tool(name, {}, role="internal_member")
            self.assertFalse(denied.get("ok"), name)
            self.assertIn("没有该工具权限", denied.get("error", ""), name)

        write_expectations = {
            "propose_key_set_expiry": {"platform_admin"},
            "propose_tracking_run": {"platform_admin", "ops"},
            "propose_alert_channel_upsert": {"platform_admin", "ops", "cost_admin"},
            "propose_alert_rule_upsert": {"platform_admin", "ops", "cost_admin"},
            "propose_alert_silence_add": {"platform_admin", "ops", "cost_admin"},
            "propose_alert_silence_end": {"platform_admin", "ops", "cost_admin"},
            "propose_alert_event_ack": {"platform_admin", "ops", "cost_admin"},
            "propose_alert_evaluate": {"platform_admin", "ops", "cost_admin"},
            "propose_subscription_lifecycle_run": {"platform_admin"},
            "propose_cost_allocation_run": {"platform_admin", "cost_admin"},
            "propose_model_sync": {"platform_admin", "ops"},
            "propose_usage_rebuild": {"platform_admin", "ops"},
        }
        for name, allowed_roles in write_expectations.items():
            for role in perm.INTERNAL_ROLES:
                allowed = chat._tool_allowed(role, name, {})
                self.assertEqual(allowed, role in allowed_roles, (role, name))
                if role not in allowed_roles:
                    denied = chat.run_tool(name, {}, role=role)
                    self.assertFalse(denied.get("ok"), (role, name))
                    self.assertIn("没有该工具权限", denied.get("error", ""), (role, name))

        # 生命周期写表单同时需要 price.write + config.write + reload.run
        for role in ("ops", "cost_admin", "internal_readonly"):
            self.assertFalse(chat._tool_allowed(role, "propose_subscription_lifecycle_run", {}), role)
        self.assertEqual(perm.WRITE_KIND_ACTIONS["subscription_lifecycle_run"], "price.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["tracking_run"], "config.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["model_sync"], "probe.run")


class RouteCoverageTests(unittest.TestCase):
    def test_all_api_routes_classified(self):
        from fastapi.routing import APIRoute
        from server.main import app

        # 新版 FastAPI 的 include_router 用 _IncludedRouter 延迟包装子路由；展开后再查权限分类，
        # 否则已抽到 APIRouter 的路由会被跳过（覆盖漏洞）。
        def flatten(routes):
            out = []
            for route in routes:
                if type(route).__name__ == "_IncludedRouter":
                    original = getattr(route, "original_router", None)
                    out.extend(flatten(getattr(original, "routes", [])))
                    continue
                out.append(route)
            return out

        missing = []
        seen = 0
        for route in flatten(app.routes):
            if not isinstance(route, APIRoute) or not str(route.path).startswith("/api/"):
                continue
            for method in sorted(route.methods or []):
                if method in ("HEAD", "OPTIONS"):
                    continue
                seen += 1
                requirement = perm.classify_route(method, route.path)
                if requirement is None:
                    missing.append((method, route.path))
                    continue
                kind, action = requirement
                if kind == "action":
                    self.assertIn(action, perm.ACTIONS, (method, route.path))
        self.assertGreater(seen, 20)
        self.assertEqual(missing, [], "未登记权限分类的路由：" + repr(missing))

    def test_specific_route_requirements(self):
        self.assertEqual(perm.classify_route("POST", "/api/auth/login"), ("public", None))
        self.assertEqual(perm.classify_route("GET", "/api/auth/session"), ("self", None))
        self.assertEqual(perm.classify_route("POST", "/api/change/plan"), ("dynamic", None))
        self.assertEqual(perm.classify_route("GET", "/api/keys"), ("action", "key.read"))
        self.assertEqual(perm.classify_route("GET", "/api/playground/models"), ("action", "key.read"))
        self.assertEqual(perm.classify_route("POST", "/api/playground/preflight"), ("action", "key.read"))
        self.assertEqual(perm.classify_route("GET", "/api/usage/events/by-request/req-1"), ("action", "usage.events.read"))
        self.assertEqual(perm.classify_route("GET", "/api/dictionary"), ("action", "identity.read"))
        self.assertEqual(perm.classify_route("GET", "/api/users"), ("action", "user.read"))
        self.assertEqual(perm.classify_route("GET", "/api/users/u1"), ("action", "user.read"))
        self.assertEqual(perm.classify_route("GET", "/api/teams"), ("action", "team.read"))
        self.assertEqual(perm.classify_route("GET", "/api/teams/tm1"), ("action", "team.read"))
        self.assertEqual(perm.classify_route("GET", "/api/projects"), ("action", "project.read"))
        self.assertEqual(perm.classify_route("GET", "/api/projects/p1"), ("action", "project.read"))
        self.assertEqual(perm.classify_route("GET", "/api/prices"), ("action", "config.read"))
        self.assertEqual(perm.classify_route("POST", "/api/prices"), None)
        self.assertEqual(perm.classify_route("POST", "/api/endpoint/x/probe"), None)
        self.assertEqual(perm.classify_route("POST", "/api/endpoints/x/probe"), ("action", "probe.run"))
        self.assertEqual(perm.classify_route("POST", "/api/providers/deepseek/model-sync"), ("action", "probe.run"))
        self.assertEqual(perm.classify_route("POST", "/api/providers/deepseek/model-sync-extra"), None)
        self.assertEqual(perm.classify_route("POST", "/api/providers/deepseek/balance"), ("action", "provider_balance.read"))
        self.assertEqual(perm.classify_route("POST", "/api/providers/balances/query"), ("action", "provider_balance.read"))
        self.assertEqual(perm.classify_route("GET", "/api/providers/deepseek/balance/history"), ("action", "provider_balance.read"))
        self.assertEqual(perm.classify_route("GET", "/api/providers/balances/latest"), ("action", "provider_balance.read"))
        self.assertIsNone(perm.classify_route("DELETE", "/api/providers/deepseek/balance"))
        self.assertIsNone(perm.classify_route("POST", "/api/providers/deepseek/balance/history"))
        self.assertEqual(perm.classify_route("POST", "/api/auth/reauth"), ("self", None))
        self.assertEqual(perm.classify_route("GET", "/api/chat/info"), ("action", "chat.use"))
        self.assertEqual(perm.classify_route("GET", "/api/chat/logs"), ("action", "chat.use"))
        self.assertEqual(perm.tool_action("propose_provider_set_secret"), "config.write")
        self.assertEqual(perm.tool_action("list_prices"), "config.read")
        self.assertEqual(perm.tool_action("propose_price_publish"), "price.write")
        self.assertEqual(perm.classify_route("GET", "/api/unknown"), None)
        # 新增公开注册路由
        for method, path in (
            ("GET", "/api/auth/register/info"),
            ("POST", "/api/auth/register"),
            ("POST", "/api/auth/register/verify/info"),
            ("POST", "/api/auth/register/verify/accept"),
        ):
            self.assertEqual(perm.classify_route(method, path), ("public", None), path)
        # 既有邀请公开路由保持不变
        self.assertEqual(perm.classify_route("POST", "/api/auth/invite/info"), ("public", None))
        self.assertEqual(perm.classify_route("POST", "/api/auth/invite/accept"), ("public", None))
        # 入驻配置与邀请/账号邮箱路由
        self.assertEqual(perm.classify_route("GET", "/api/onboarding/mail"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("PUT", "/api/onboarding/mail"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("POST", "/api/onboarding/mail/test"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("GET", "/api/onboarding/mail/templates"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("PUT", "/api/onboarding/mail/templates/account_invite"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("POST", "/api/onboarding/mail/templates/account_invite/preview"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("POST", "/api/onboarding/mail/templates/account_invite/reset"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("POST", "/api/onboarding/mail/templates/account_invite/test"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("GET", "/api/onboarding/policy"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("PUT", "/api/onboarding/policy"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("GET", "/api/onboarding/deliveries"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("POST", "/api/onboarding/deliveries/d1/retry"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("POST", "/api/onboarding/jobs/j1/retry"), ("action", "onboarding.write"))
        self.assertEqual(perm.classify_route("GET", "/api/organizations/org-1/invitations"), ("action", "org.invite"))
        self.assertEqual(perm.classify_route("POST", "/api/organizations/org-1/invitations"), ("action", "org.invite"))
        self.assertEqual(perm.classify_route("POST", "/api/organizations/org-1/invitations/inv-1/resend"), ("action", "org.invite"))
        self.assertEqual(perm.classify_route("POST", "/api/organizations/org-1/invitations/inv-1/revoke"), ("action", "org.invite"))
        self.assertEqual(perm.classify_route("GET", "/api/teams/tm-1/invitations"), ("action", "team.invite"))
        self.assertEqual(perm.classify_route("POST", "/api/teams/tm-1/invitations"), ("action", "team.invite"))
        self.assertEqual(perm.classify_route("POST", "/api/teams/tm-1/invitations/inv-1/resend"), ("action", "team.invite"))
        self.assertEqual(perm.classify_route("POST", "/api/teams/tm-1/invitations/inv-1/revoke"), ("action", "team.invite"))
        self.assertEqual(perm.classify_route("PUT", "/api/auth/accounts/a1/email"), ("action", "account.write"))
        self.assertEqual(perm.classify_route("GET", "/api/auth/accounts/a1/invitations"), ("action", "account.read"))
        self.assertEqual(perm.classify_route("POST", "/api/auth/accounts/a1/invitations/i1/revoke"), ("action", "account.write"))
        self.assertEqual(perm.classify_route("POST", "/api/auth/accounts/a1/invite"), ("action", "account.write"))
        self.assertEqual(perm.classify_route("GET", "/api/organizations"), ("action", "identity.read"))
        # 未登记或过宽模式不匹配
        self.assertEqual(perm.classify_route("GET", "/api/onboarding/unknown"), None)
        self.assertEqual(perm.classify_route("DELETE", "/api/onboarding/mail"), None)
        self.assertEqual(perm.classify_route("GET", "/api/onboarding/mail/templates/account_invite"), None)
        self.assertEqual(perm.classify_route("POST", "/api/onboarding/mail/"), None)
        self.assertEqual(perm.classify_route("GET", "/api/organizations/org-1/invitations/inv-1"), None)


class ProviderBalanceRoutePermissionTests(unittest.IsolatedAsyncioTestCase):
    """四条上游余额路由按 provider_balance.read 校验；成本管理员仍无 probe.run。"""

    async def asyncSetUp(self):
        from server import main

        self.main = main
        self.ctx = {"account_id": "acc-1", "login_name": "cost", "kind": "internal", "session_id": "s1"}
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()

    def _as(self, role):
        return (
            mock.patch.object(self.main, "_session", return_value=self.ctx),
            mock.patch.object(self.main, "_role_of", return_value=role),
        )

    async def test_allowed_roles_pass_action_gate(self):
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            session_patch, role_patch = self._as(role)
            with session_patch, role_patch, mock.patch.object(self.main, "REGISTRY_DB", ""):
                response = await self.client.get("/api/providers/balances/latest")
            self.assertNotEqual(response.status_code, 403, role)

    async def test_forbidden_roles_403_with_action_name(self):
        routes = [
            ("POST", "/api/providers/deepseek/balance"),
            ("POST", "/api/providers/balances/query"),
            ("GET", "/api/providers/deepseek/balance/history"),
            ("GET", "/api/providers/balances/latest"),
        ]
        with mock.patch("server.auth.bindings.bound_ok", return_value=False):
            for role in ("internal_member", "org_admin", "org_member"):
                session_patch, role_patch = self._as(role)
                with session_patch, role_patch:
                    for method, path in routes:
                        response = await self.client.request(
                            method, path, json={} if method == "POST" else None
                        )
                        self.assertEqual(response.status_code, 403, (role, path))
                        self.assertEqual(response.json()["action"], "provider_balance.read")
                        self.assertEqual(response.json()["error"], "forbidden")

    async def test_cost_admin_still_denied_probe_run(self):
        session_patch, role_patch = self._as("cost_admin")
        with session_patch, role_patch:
            probe = await self.client.post("/api/endpoints/e1/probe")
            sync = await self.client.post("/api/providers/deepseek/model-sync")
        for response in (probe, sync):
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()["action"], "probe.run")


class SchemaMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "admin.db")

    def tearDown(self):
        self.tmp.cleanup()

    def _make_v2_accounts(self):
        store = AuthStore(self.db)
        store.initialize()
        boot, inv = store.create_account("root", "internal", "Root", created_by="bootstrap")
        store.accept_invite(inv["token"], "root long password 1")
        alice, inv = store.create_account("alice", "internal", "Alice", created_by=boot["id"])
        store.accept_invite(inv["token"], "alice long password 1")
        ext, inv = store.create_account("ext", "external", "External", created_by=boot["id"])
        store.accept_invite(inv["token"], "external long password 1")
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TABLE admin_account_roles")
        conn.execute("PRAGMA user_version=1")
        conn.commit()
        conn.close()
        return boot["id"], alice["id"], ext["id"]

    def test_migrate_v1_to_v2_backfills_roles_idempotent(self):
        boot, alice, ext = self._make_v2_accounts()
        AuthStore(self.db).initialize()
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
        roles = dict(conn.execute("SELECT account_id, role FROM admin_account_roles").fetchall())
        conn.close()
        self.assertEqual(roles.get(boot), "platform_admin")
        self.assertEqual(roles.get(alice), "internal_readonly")
        self.assertNotIn(ext, roles)
        # 重复初始化幂等
        AuthStore(self.db).initialize()
        store = perm.PermissionStore(self.db)
        self.assertEqual(store.get_role(boot), "platform_admin")
        self.assertEqual(store.get_role(alice), "internal_readonly")
        self.assertIsNone(store.get_role(ext))

    def test_v2_missing_role_table_fails_closed(self):
        self._make_v2_accounts()
        AuthStore(self.db).initialize()
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TABLE admin_account_roles")
        conn.commit()
        conn.close()
        with self.assertRaises(SchemaError):
            AuthStore(self.db).initialize()

    def test_permission_store_fail_closed(self):
        missing = str(Path(self.tmp.name) / "no-such.db")
        store = perm.PermissionStore(missing)
        with self.assertRaises(perm.PermissionStoreError):
            store.get_role("u-x")
        payload = store.permissions_for("u-x")
        self.assertEqual(payload["actions"], [])
        self.assertIsNone(payload["role"])

    def test_set_role_and_change_role_audit_revoke(self):
        boot, alice, ext = self._make_v2_accounts()
        AuthStore(self.db).initialize()
        store = perm.PermissionStore(self.db)
        store.set_role(alice, "ops", updated_by=boot)
        self.assertEqual(store.get_role(alice), "ops")
        before, revoked = store.change_role(
            alice, "internal_readonly", actor_id=boot, login_name="alice",
            source_ip="127.0.0.1", user_agent="ua",
        )
        self.assertEqual(before, "ops")
        self.assertEqual(store.get_role(alice), "internal_readonly")
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        event = conn.execute("SELECT * FROM admin_auth_events WHERE event='role_changed' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(event)
        self.assertIn('"before": "ops"', event["detail"])
        self.assertIn('"after": "internal_readonly"', event["detail"])
        conn.close()

    def test_bootstrap_cli_grants_platform_admin(self):
        import io
        import sys
        from server import bootstrap_admin
        old_stdout, old_stdin = sys.stdout, sys.stdin
        try:
            sys.stdout = io.StringIO()
            sys.stdin = io.StringIO("first long password 1\n")
            code = bootstrap_admin.main(["--db", self.db, "--login-name", "first", "--password-stdin"])
        finally:
            sys.stdout, sys.stdin = old_stdout, old_stdin
        self.assertEqual(code, 0)
        store = perm.PermissionStore(self.db)
        conn = sqlite3.connect(self.db)
        account_id = conn.execute("SELECT id FROM admin_accounts WHERE login_name='first'").fetchone()[0]
        conn.close()
        self.assertEqual(store.get_role(account_id), "platform_admin")


class AccountPrefillTests(unittest.TestCase):
    """M12.12-B：账号写表单预填读库现状与前置校验（真实 AuthStore / PermissionStore）。"""

    def setUp(self):
        from unittest import mock

        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "admin.db")
        self.auth = AuthStore(self.db)
        self.auth.initialize()
        self.perms = perm.PermissionStore(self.db)
        active, inv = self.auth.create_account("a-active", "internal", "Active", created_by="bootstrap")
        self.auth.accept_invite(inv["token"], "test account password 1")
        self.perms.set_role(active["id"], "ops", updated_by="bootstrap")
        self.invited, _ = self.auth.create_account("a-invited", "internal", "Invited", created_by="bootstrap")
        disabled, inv = self.auth.create_account("a-disabled", "internal", "Disabled", created_by="bootstrap")
        self.auth.accept_invite(inv["token"], "test account password 2")
        self.auth.set_account_status(disabled["id"], False)
        ext, inv = self.auth.create_account("a-ext", "external", "Ext", created_by="bootstrap")
        self.auth.accept_invite(inv["token"], "test account password 3")
        self.ids = {
            "active": active["id"],
            "invited": self.invited["id"],
            "disabled": disabled["id"],
            "ext": ext["id"],
        }

        class _FakeAdmin:
            def _get_auth_store(self_inner):
                return self.auth

            def _get_permission_store(self_inner):
                return self.perms

        self.patch = mock.patch.object(chat_write, "_admin", lambda: _FakeAdmin())
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_missing_account_rejected_for_all_forms(self):
        for fn in (
            chat_write.prefill_account_disable,
            chat_write.prefill_account_enable,
            chat_write.prefill_account_role,
            chat_write.prefill_account_invite,
            chat_write.prefill_account_reset_password,
        ):
            form, err = fn({"id": "u-nope"})
            self.assertIsNone(form, fn.__name__)
            self.assertIn("没有这个账号", err or "", fn.__name__)

    def test_status_and_kind_preconditions(self):
        form, err = chat_write.prefill_account_disable({"id": self.ids["disabled"]})
        self.assertIsNone(form)
        self.assertIn("已经停用", err or "")
        form, err = chat_write.prefill_account_enable({"id": self.ids["active"]})
        self.assertIsNone(form)
        self.assertIn("已经启用", err or "")
        form, err = chat_write.prefill_account_invite({"id": self.ids["active"]})
        self.assertIsNone(form)
        self.assertIn("已激活", err or "")
        form, err = chat_write.prefill_account_reset_password({"id": self.ids["invited"]})
        self.assertIsNone(form)
        self.assertIn("只有已激活账号", err or "")
        form, err = chat_write.prefill_account_role({"id": self.ids["ext"], "role": "ops"})
        self.assertIsNone(form)
        self.assertIn("只有内部账号", err or "")
        form, err = chat_write.prefill_account_role({"id": self.ids["active"], "role": "bogus"})
        self.assertIsNone(form)
        self.assertIn("角色无效", err or "")

    def test_valid_prefill_and_value_validation(self):
        form, err = chat_write.prefill_account_disable({"id": self.ids["active"]})
        self.assertIsNone(err)
        self.assertEqual(form["status_text"], "已激活")
        self.assertEqual(form["kind_text"], "内部账号")
        form, err = chat_write.prefill_account_enable({"id": self.ids["disabled"]})
        self.assertIsNone(err)
        self.assertEqual(form["status_text"], "已停用")
        form, err = chat_write.prefill_account_invite({"id": self.ids["invited"]})
        self.assertIsNone(err)
        self.assertEqual(form["status_text"], "待激活")
        form, err = chat_write.prefill_account_role({"id": self.ids["active"]})
        self.assertIsNone(err)
        self.assertEqual(form["role"], "ops")
        form, err = chat_write.prefill_account_reset_password({"id": self.ids["active"]})
        self.assertIsNone(err)
        self.assertIn("管理员密码", form["hint"])
        self.assertNotEqual(chat_write.validate_values("account_create", {"login_name": "", "kind": "internal"}), [])
        self.assertNotEqual(chat_write.validate_values("account_role", {"id": "u-1", "role": "bogus"}), [])
        self.assertEqual(chat_write.validate_values("account_create", {"login_name": "new-user", "kind": "internal", "role": "ops"}), [])


if __name__ == "__main__":
    unittest.main()
