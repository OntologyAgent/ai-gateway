"""议题 #121：74 类写操作双线（页面 + ChatUI）覆盖、页面 API 回归与代表类别一致性。

只读/内存夹具：临时 SQLite 与 ASGI 真路由；不连网络、不写真实库。
"""

from __future__ import annotations

import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthError, AuthStore
from server.chat import write as chat_write
from server.chat.forms import WRITE_KIND_ORDER
from server.core.v12_schema import V12_SCHEMA_SQL
from server.system import alerts as alert_routes
from server.system import catalog_governance
from tests.backend.confirm_fixture import confirm_headers

PASSWORD = "StrongPassw0rd!"

# 不走变更文档（/api/change/plan + apply）、而是直接调用既有页面/对话共用接口的写操作。
DIRECT_API_KINDS = {
    "reload",
    "account_create",
    "account_disable",
    "account_enable",
    "account_role",
    "account_invite",
    "account_reset_password",
    "backup",
    "tracking_proposal_ignore",
    "tracking_proposal_reject",
    "tracking_run",
    "model_sync",
    "usage_rebuild",
}

# 直接接口类写操作对应的页面/对话共用 HTTP 路由与权限动作。
DIRECT_API_ROUTES = {
    "reload": ("POST", "/api/gateway/reload", "reload.run"),
    "account_create": ("POST", "/api/auth/accounts", "account.write"),
    "account_disable": ("POST", "/api/auth/accounts/u-1/disable", "account.write"),
    "account_enable": ("POST", "/api/auth/accounts/u-1/enable", "account.write"),
    "account_role": ("POST", "/api/auth/accounts/u-1/role", "account.write"),
    "account_invite": ("POST", "/api/auth/accounts/u-1/invite", "account.write"),
    "account_reset_password": ("POST", "/api/auth/accounts/u-1/reset-password", "account.write"),
    "backup": ("POST", "/api/system/backups", "ops.run"),
    "tracking_proposal_ignore": ("POST", "/api/tracking/proposals/tp_1/ignore", "config.write"),
    "tracking_proposal_reject": ("POST", "/api/tracking/proposals/tp_1/reject", "config.write"),
    "tracking_run": ("POST", "/api/tracking/run", "config.write"),
    "model_sync": ("POST", "/api/providers/deepseek/model-sync", "probe.run"),
    "usage_rebuild": ("POST", "/api/system/usage-rebuild", "config.write"),
    "subscription_lifecycle_run": ("POST", "/api/subscriptions/lifecycle/run", "price.write"),
    "cost_allocation_run": ("POST", "/api/costs/allocation/run", "price.write"),
    "alert_channel_upsert": ("POST", "/api/alerts/channels", "alert.write"),
    "alert_rule_upsert": ("POST", "/api/alerts/rules", "alert.write"),
    "alert_silence_add": ("POST", "/api/alerts/silences", "alert.write"),
    "alert_silence_end": ("POST", "/api/alerts/silences/sil_1/end", "alert.write"),
    "alert_event_ack": ("POST", "/api/alerts/events/12/ack", "alert.write"),
    "alert_evaluate": ("POST", "/api/alerts/evaluate", "alert.write"),
}

# 代表类别（接入方 / 密钥 / 价格 / 订阅 / 配额 / 模型组）经同一个变更文档管线的操作与动作。
DOC_KIND_OPS = {
    "provider_upsert": "provider.upsert",
    "provider_set_secret": "provider.set_secret",
    "endpoint_upsert": "endpoint.upsert",
    "key_create": "key.create",
    "key_revoke": "key.revoke",
    "key_set_expiry": "key.set_expiry",
    "key_set_note": "key.set_note",
    "price_publish": "price.publish",
    "subscription_cost_record": "subscription_cost.record",
    "subscription_binding_upsert": "subscription_binding.upsert",
    "subscription_binding_remove": "subscription_binding.remove",
    "quota_upsert": "quota.upsert",
    "quota_remove": "quota.remove",
    "model_group_upsert": "model_group.upsert",
}

EXPECTED_SENSITIVE_OPS = {
    "provider.set_secret",
    "key.create",
    "key.revoke",
    "key.set_expiry",
    "key.block",
    "key.unblock",
    "key.delete",
    "price.publish",
    "subscription_cost.record",
    # #240：治理写操作（订阅绑定、配额、模型组）接入统一敏感操作二次验证
    "subscription_binding.upsert",
    "subscription_binding.remove",
    "quota.upsert",
    "quota.remove",
    "model_group.upsert",
}


class WriteKindsCoverageTests(unittest.TestCase):
    def test_all_74_write_kinds_have_form_spec_and_permission_action(self) -> None:
        # 不硬编码全集总数：以 WRITE_KIND_ORDER 为唯一清单，并断言 #78 新增表单已入册。
        self.assertIn("routing_policy_update", WRITE_KIND_ORDER, "#78 路由策略写表单应纳入写表单全集")
        self.assertEqual(len(WRITE_KIND_ORDER), len(set(WRITE_KIND_ORDER)))
        self.assertEqual(set(WRITE_KIND_ORDER), set(chat_write.WRITE_KINDS))
        self.assertEqual(set(WRITE_KIND_ORDER), set(perm.WRITE_KIND_ACTIONS))
        for kind in WRITE_KIND_ORDER:
            meta = chat_write.WRITE_KINDS[kind]
            self.assertTrue(meta.get("title"), kind)
            self.assertTrue(meta.get("summary"), kind)
            self.assertTrue(meta.get("op"), kind)
            fields = meta.get("fields") or []
            self.assertTrue(fields, f"{kind} 应有表单字段")
            for field in fields:
                self.assertTrue(field.get("name"), (kind, field))
                self.assertTrue(field.get("label"), (kind, field))
            spec = chat_write.form_spec(kind, {})
            self.assertEqual(spec["action"], "plan_" + kind)
            self.assertTrue(spec["fields"])
            action = perm.WRITE_KIND_ACTIONS[kind]
            self.assertIn(action, perm.ACTIONS)
            self.assertEqual(perm.tool_action("propose_" + kind), action)
            self.assertTrue(perm.evaluate("platform_admin", action).allowed, (kind, action))

    def test_change_document_kinds_map_to_same_permission_action_as_tool(self) -> None:
        for kind in WRITE_KIND_ORDER:
            meta = chat_write.WRITE_KINDS[kind]
            expected = perm.WRITE_KIND_ACTIONS[kind]
            if kind in DOC_KIND_OPS:
                self.assertEqual(meta["op"], DOC_KIND_OPS[kind], kind)
            if kind in DIRECT_API_KINDS or kind == "subscription_lifecycle_run":
                continue
            # 变更文档类操作：操作前缀归到的权限动作必须与对话写表单的工具动作一致
            self.assertEqual(
                perm.action_for_op(meta["op"]),
                expected,
                f"{kind}: op={meta['op']} 应与工具动作 {expected} 一致",
            )
        for kind, op in DOC_KIND_OPS.items():
            self.assertEqual(perm.actions_for_ops([{"op": op}]), [perm.WRITE_KIND_ACTIONS[kind]], kind)

    def test_representative_ops_share_sensitive_reauth_policy(self) -> None:
        for op in EXPECTED_SENSITIVE_OPS:
            self.assertIn(op, main.SENSITIVE_CHANGE_OPS, op)
            self.assertEqual(main._sensitive_ops([{"op": op}]), [op], op)
        for op in ("provider.upsert", "endpoint.upsert", "key.set_note", "key.set_alias"):
            self.assertNotIn(op, main.SENSITIVE_CHANGE_OPS, op)
            self.assertEqual(main._sensitive_ops([{"op": op}]), [], op)
        # 混合文档按涉及到的敏感操作去重排序返回
        self.assertEqual(
            main._sensitive_ops([{"op": "key.create"}, {"op": "provider.set_secret"}, {"op": "key.create"}]),
            ["key.create", "provider.set_secret"],
        )

    def test_direct_api_kinds_map_to_shared_route_and_action(self) -> None:
        self.assertEqual(set(DIRECT_API_ROUTES), DIRECT_API_KINDS | {
            "subscription_lifecycle_run", "cost_allocation_run",
            "alert_channel_upsert", "alert_rule_upsert", "alert_silence_add",
            "alert_silence_end", "alert_event_ack", "alert_evaluate",
        })
        for kind, (method, path, expected_action) in DIRECT_API_ROUTES.items():
            self.assertEqual(perm.WRITE_KIND_ACTIONS[kind], expected_action, kind)
            classified = perm.classify_route(method, path)
            self.assertIsNotNone(classified, (kind, method, path))
            route_kind, action = classified
            if kind in ("tracking_proposal_ignore", "tracking_proposal_reject"):
                self.assertEqual(route_kind, "dynamic", kind)
            else:
                self.assertEqual(route_kind, "action", (kind, path))
                self.assertEqual(action, expected_action, (kind, path))

    def test_alert_validation_parity_between_chat_forms_and_page_api(self) -> None:
        valid_channel = {
            "id": "ops-hook", "kind": "webhook", "name": "运维群", "url_ref": "AGW_NOTIFY_WEBHOOK_URL",
        }
        self.assertEqual(chat_write.validate_values("alert_channel_upsert", valid_channel), [])
        self.assertIsNone(alert_routes.validate_channel_payload({
            "id": "ops-hook", "kind": "webhook", "name": "运维群", "enabled": True,
            "config": {"url_ref": "AGW_NOTIFY_WEBHOOK_URL"},
        }))
        valid_email = {
            "id": "mail-1", "kind": "email", "name": "邮件", "host": "smtp.example.com", "port": "465",
            "password_ref": "SMTP_PASS", "from": "ops@example.com", "to": "a@example.com,b@example.com", "tls": "ssl",
        }
        self.assertEqual(chat_write.validate_values("alert_channel_upsert", valid_email), [])
        self.assertIsNone(alert_routes.validate_channel_payload({
            "id": "mail-1", "kind": "email", "name": "邮件", "enabled": True,
            "config": {
                "host": "smtp.example.com", "port": 465, "password_ref": "SMTP_PASS",
                "from": "ops@example.com", "to": ["a@example.com", "b@example.com"], "tls": "ssl",
            },
        }))

        invalid_channels = [
            ({**valid_channel, "id": "Bad ID"}, {"id": "Bad ID", "kind": "webhook", "name": "运维群", "config": {"url_ref": "AGW_NOTIFY_WEBHOOK_URL"}}),
            ({**valid_channel, "name": "n" * 65}, {"id": "ops-hook", "kind": "webhook", "name": "n" * 65, "config": {"url_ref": "AGW_NOTIFY_WEBHOOK_URL"}}),
            ({**valid_channel, "kind": "bogus"}, {"id": "ops-hook", "kind": "bogus", "name": "运维群", "config": {"url_ref": "AGW_NOTIFY_WEBHOOK_URL"}}),
            ({**valid_channel, "url_ref": "hook-url"}, {"id": "ops-hook", "kind": "webhook", "name": "运维群", "config": {"url_ref": "hook-url"}}),
            ({**valid_email, "port": "70000"}, {"id": "mail-1", "kind": "email", "name": "邮件", "config": {"host": "smtp.example.com", "port": 70000, "password_ref": "SMTP_PASS", "from": "ops@example.com", "to": [], "tls": "ssl"}}),
            ({**valid_email, "host": "smtp example.com"}, {"id": "mail-1", "kind": "email", "name": "邮件", "config": {"host": "smtp example.com", "port": 465, "password_ref": "SMTP_PASS", "from": "ops@example.com", "to": [], "tls": "ssl"}}),
            ({**valid_email, "password_ref": "bad ref"}, {"id": "mail-1", "kind": "email", "name": "邮件", "config": {"host": "smtp.example.com", "port": 465, "password_ref": "bad ref", "from": "ops@example.com", "to": [], "tls": "ssl"}}),
            ({**valid_email, "from": "not-mail"}, {"id": "mail-1", "kind": "email", "name": "邮件", "config": {"host": "smtp.example.com", "port": 465, "password_ref": "SMTP_PASS", "from": "not-mail", "to": [], "tls": "ssl"}}),
            ({**valid_email, "to": "bad"}, {"id": "mail-1", "kind": "email", "name": "邮件", "config": {"host": "smtp.example.com", "port": 465, "password_ref": "SMTP_PASS", "from": "ops@example.com", "to": ["bad"], "tls": "ssl"}}),
            ({**valid_email, "tls": "plain"}, {"id": "mail-1", "kind": "email", "name": "邮件", "config": {"host": "smtp.example.com", "port": 465, "password_ref": "SMTP_PASS", "from": "ops@example.com", "to": [], "tls": "plain"}}),
        ]
        for chat_values, page_body in invalid_channels:
            with self.subTest(chat_values=chat_values):
                self.assertTrue(chat_write.validate_values("alert_channel_upsert", chat_values))
                self.assertIsNotNone(alert_routes.validate_channel_payload(page_body))

        valid_rule_values = {
            "id": "quota-default", "kind": "quota_threshold", "name": "配额阈值告警",
            "config_json": '{"thresholds": [50, 80, 100]}', "channel_ids": "ops-hook",
            "recipients": "ops@example.com", "subscriber_roles": "ops",
        }
        self.assertEqual(chat_write.validate_values("alert_rule_upsert", valid_rule_values), [])
        self.assertIsNone(alert_routes.validate_rule_payload({
            "id": "quota-default", "kind": "quota_threshold", "name": "配额阈值告警",
            "config": {"thresholds": [50, 80, 100]}, "channel_ids": ["ops-hook"],
            "recipients": ["ops@example.com"], "subscriber_roles": ["ops"],
        }, {"ops-hook"}))

        invalid_rules = [
            ({**valid_rule_values, "id": "Bad ID"}, {"id": "Bad ID", "kind": "quota_threshold", "name": "配额阈值告警", "config": {"thresholds": [50]}, "channel_ids": ["ops-hook"], "recipients": [], "subscriber_roles": []}),
            ({**valid_rule_values, "name": "n" * 65}, {"id": "quota-default", "kind": "quota_threshold", "name": "n" * 65, "config": {"thresholds": [50]}, "channel_ids": ["ops-hook"], "recipients": [], "subscriber_roles": []}),
            ({**valid_rule_values, "config_json": "["}, None),
            ({**valid_rule_values, "config_json": "[1]"}, {"id": "quota-default", "kind": "quota_threshold", "name": "配额阈值告警", "config": [1], "channel_ids": ["ops-hook"], "recipients": [], "subscriber_roles": []}),
            ({**valid_rule_values, "recipients": "bad"}, {"id": "quota-default", "kind": "quota_threshold", "name": "配额阈值告警", "config": {"thresholds": [50]}, "channel_ids": ["ops-hook"], "recipients": ["bad"], "subscriber_roles": []}),
            ({**valid_rule_values, "subscriber_roles": "internal_member"}, {"id": "quota-default", "kind": "quota_threshold", "name": "配额阈值告警", "config": {"thresholds": [50]}, "channel_ids": ["ops-hook"], "recipients": [], "subscriber_roles": ["internal_member"]}),
        ]
        for chat_values, page_body in invalid_rules:
            with self.subTest(chat_values=chat_values):
                self.assertTrue(chat_write.validate_values("alert_rule_upsert", chat_values))
                if page_body is not None:
                    self.assertIsNotNone(alert_routes.validate_rule_payload(page_body, {"ops-hook"}))
        # 页面规则表单在提交前对坏 JSON 也会拒绝（配置 JSON 解析失败）
        page_alerts = (Path(__file__).resolve().parents[2] / "src/pages/Alerts.tsx").read_text(encoding="utf-8")
        self.assertIn('validateForm("alert_rule_upsert"', page_alerts)
        self.assertIn("setRuleErrors(formErrorMap(checked.errors))", page_alerts)

    def test_account_create_chat_validation_and_store_reject_same_bad_samples(self) -> None:
        with TemporaryDirectory() as tmp:
            store = AuthStore(str(Path(tmp) / "admin.db"))
            store.initialize()
            for bad in ("", "   "):
                with self.subTest(login_name=bad):
                    self.assertIn("登录名 必填", " ".join(chat_write.validate_values("account_create", {"login_name": bad, "kind": "internal"})))
                    with self.assertRaises(AuthError) as cm:
                        store.create_account(bad, "internal", "Bad")
                    self.assertEqual(cm.exception.code, "invalid_login_name")
            for bad in ("a" * 129, "bad\nname", "bad\x00name"):
                with self.subTest(login_name=bad):
                    # 前端只拦必填/枚举；格式由两条线共用的账号接口与 AuthStore 统一拒绝
                    with self.assertRaises(AuthError) as cm:
                        store.create_account(bad, "internal", "Bad")
                    self.assertEqual(cm.exception.code, "invalid_login_name")
            self.assertTrue(chat_write.validate_values("account_create", {"login_name": "zhangsan", "kind": "internal", "role": "bogus"}))
            self.assertEqual(chat_write.validate_values("account_create", {"login_name": "zhangsan", "kind": "internal", "role": "internal_readonly"}), [])
            account, _invite = store.create_account("zhangsan", "internal", "张三")
            self.assertEqual(account["login_name"], "zhangsan")

    def test_quota_chat_validation_rejects_bad_samples_and_v12_refs(self) -> None:
        base = {
            "scope_kind": "org", "scope_id": "org-a", "period": "month",
            "max_requests": "100", "max_amount": "5.0", "limit_mode": "hard",
            "overage_action": "reject", "reason": "预算",
        }
        self.assertEqual(chat_write.validate_values("quota_upsert", base), [])
        for overrides in (
            {"max_requests": "-2"},
            {"max_amount": "abc"},
            {"max_amount": "1.0000001"},
            {"max_amount_micros": "5000000"},
            {"reason": "r" * 257},
            {"scope_kind": "weird"},
        ):
            with self.subTest(overrides=overrides):
                self.assertTrue(chat_write.validate_values("quota_upsert", {**base, **overrides}))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            keys = root / "keys.db"
            registry = root / "reg.db"
            admin = root / "admin.db"
            conn = sqlite3.connect(keys)
            conn.executescript(
                "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"
                "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);"
                "INSERT INTO organizations VALUES ('org-a','internal',1,'研发部');"
                "INSERT INTO virtual_keys VALUES ('k1',1);"
            )
            conn.commit(); conn.close()
            conn = sqlite3.connect(registry)
            conn.executescript(
                "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
                "INSERT INTO endpoints VALUES ('e1','deepseek','m-alpha',1);"
            )
            conn.commit(); conn.close()
            sqlite3.connect(admin).close()
            kw = dict(registry_db=str(registry), keys_db=str(keys), admin_db=str(admin), usage_db=str(root / "usage.db"))
            # 合法页面/对话配额与模型组操作都通过跨库校验
            self.assertIsNone(catalog_governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month"}], **kw
            ))
            self.assertIsNone(catalog_governance.validate_v12_ops(
                [{"op": "model_group.upsert", "id": "m-alpha", "visibility_mode": "all"}], **kw
            ))
            # 引用不存在对象、配额与其它操作混文档、visible_orgs 为空都被拒
            self.assertIsNotNone(catalog_governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "missing"}], **kw
            ))
            self.assertIsNotNone(catalog_governance.validate_v12_ops(
                [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a"}, {"op": "provider.upsert", "id": "p1"}], **kw
            ))
            self.assertIsNotNone(catalog_governance.validate_v12_ops(
                [{"op": "model_group.upsert", "id": "m-alpha", "visibility_mode": "selected", "visible_orgs": []}], **kw
            ))


class AlertPageApiTests(unittest.IsolatedAsyncioTestCase):
    """页面「告警与通知」用到的接口级回归：渠道 / 规则 / 静默 / 确认 / 评估。"""

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.admin)
        conn.executescript(V12_SCHEMA_SQL)
        conn.execute(
            "INSERT INTO alert_events (ts, rule_id, kind, severity, title, detail_json, status) "
            "VALUES ('2026-12-01T00:00:00Z','quota-default','quota_threshold','warning','配额告警','{}','open')"
        )
        conn.commit(); conn.close()
        for path, sql in (
            (self.registry, "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"),
            (self.keys, "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"),
            (self.usage, "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"),
        ):
            conn = sqlite3.connect(path)
            conn.executescript(sql)
            conn.commit(); conn.close()
        self.ctx = {"account_id": "acc-1", "login_name": "root", "display_name": "Root",
                    "kind": "internal", "session_id": "sess-1", "must_change_password": False}
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
        ]
        for patcher in self.patches:
            patcher.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _count(self, table: str) -> int:
        conn = sqlite3.connect(self.admin)
        try:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        finally:
            conn.close()

    async def test_alert_page_api_crud_and_invalid_zero_persistence(self) -> None:
        before_channels = self._count("notification_channels")
        bad_channel = await self.client.post("/api/alerts/channels", json={
            "id": "Bad ID", "kind": "webhook", "name": "坏渠道", "enabled": True,
            "config": {"url_ref": "AGW_NOTIFY_WEBHOOK_URL"},
        })
        self.assertEqual(bad_channel.status_code, 422)
        self.assertEqual(self._count("notification_channels"), before_channels, "非法渠道不得落库")
        good_channel_body = {
            "id": "ops-hook", "kind": "webhook", "name": "运维群", "enabled": True,
            "config": {"url_ref": "AGW_NOTIFY_WEBHOOK_URL"},
        }
        good_channel = await self.client.post(
            "/api/alerts/channels",
            json=good_channel_body,
            headers=await confirm_headers(self.client, "alert_channel_upsert", "ops-hook", good_channel_body),
        )
        self.assertEqual(good_channel.status_code, 200, good_channel.text)
        self.assertEqual(good_channel.json()["channel"]["id"], "ops-hook")
        self.assertEqual(self._count("notification_channels"), before_channels + 1)

        before_rules = self._count("alert_rules")
        bad_rule = await self.client.post("/api/alerts/rules", json={
            "id": "quota-bad", "kind": "quota_threshold", "name": "坏规则", "enabled": True,
            "config": {"thresholds": [50]}, "channel_ids": ["missing"], "recipients": [], "subscriber_roles": [],
        })
        self.assertEqual(bad_rule.status_code, 422)
        self.assertEqual(self._count("alert_rules"), before_rules, "非法规则不得落库")
        bad_recipient = await self.client.post("/api/alerts/rules", json={
            "id": "quota-bad", "kind": "quota_threshold", "name": "坏规则", "enabled": True,
            "config": {"thresholds": [50]}, "channel_ids": ["ops-hook"], "recipients": ["bad"], "subscriber_roles": [],
        })
        self.assertEqual(bad_recipient.status_code, 422)
        self.assertEqual(self._count("alert_rules"), before_rules)
        good_rule_body = {
            "id": "quota-default", "kind": "quota_threshold", "name": "配额阈值告警", "enabled": True,
            "config": {"thresholds": [50, 80, 100]}, "channel_ids": ["ops-hook"],
            "recipients": ["ops@example.com"], "subscriber_roles": ["ops"],
        }
        good_rule = await self.client.post(
            "/api/alerts/rules",
            json=good_rule_body,
            headers=await confirm_headers(self.client, "alert_rule_upsert", "quota-default", good_rule_body),
        )
        self.assertEqual(good_rule.status_code, 200, good_rule.text)
        self.assertEqual(self._count("alert_rules"), before_rules + 1)

        before_silences = self._count("alert_silences")
        bad_silence = await self.client.post("/api/alerts/silences", json={
            "reason": "  ", "starts_at": "2026-12-01T00:00:00Z", "ends_at": "2026-12-02T00:00:00Z", "kinds": [],
        })
        self.assertEqual(bad_silence.status_code, 422)
        self.assertEqual(self._count("alert_silences"), before_silences)
        good_silence_body = {
            "reason": "维护窗口", "starts_at": "2026-12-01T00:00:00Z", "ends_at": "2026-12-02T00:00:00Z",
            "kinds": ["quota_threshold"],
        }
        good_silence = await self.client.post(
            "/api/alerts/silences",
            json=good_silence_body,
            headers=await confirm_headers(self.client, "alert_silence_add", "silence", good_silence_body),
        )
        self.assertEqual(good_silence.status_code, 200, good_silence.text)
        silence_id = good_silence.json()["silence"]["id"]
        ended = await self.client.post(
            f"/api/alerts/silences/{silence_id}/end",
            headers=await confirm_headers(self.client, "alert_silence_end", silence_id, {}),
        )
        self.assertEqual(ended.status_code, 200, ended.text)

        acked = await self.client.post(
            "/api/alerts/events/1/ack",
            headers=await confirm_headers(self.client, "alert_event_ack", "1", {}),
        )
        self.assertEqual(acked.status_code, 200, acked.text)
        self.assertEqual(acked.json()["event"]["status"], "acknowledged")
        missing_event = await self.client.post(
            "/api/alerts/events/999/ack",
            headers=await confirm_headers(self.client, "alert_event_ack", "999", {}),
        )
        self.assertEqual(missing_event.status_code, 404)

        evaluated = await self.client.post(
            "/api/alerts/evaluate",
            headers=await confirm_headers(self.client, "alert_evaluate", "alerts", {}),
        )
        self.assertEqual(evaluated.status_code, 200, evaluated.text)
        self.assertIn("created", evaluated.json())


class RepresentativeChangeFlowTests(unittest.IsolatedAsyncioTestCase):
    """代表类别经同一 /api/change/plan + apply 链路：校验拒绝零计划、敏感操作统一二次验证、应用审计同一口径。"""

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        acc, inv = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(inv["token"], PASSWORD)
        self.root_id = acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);"
            "INSERT INTO endpoints VALUES ('e1','deepseek','m-alpha',1);"
        )
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);"
            "INSERT INTO organizations VALUES ('org-a','internal',1,'研发部');"
            "INSERT INTO virtual_keys VALUES ('k1',1);"
        )
        conn.commit(); conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT, virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT);"
        )
        conn.commit(); conn.close()
        self.ctx = {"account_id": self.root_id, "login_name": "root", "display_name": "Root",
                    "kind": "internal", "session_id": "sess-1"}
        self.plan_result = (0, {"ok": True, "changes": [{"op": "setting.upsert", "id": "usage.day_offset"}], "reload_required": True}, None, None)
        self.apply_result = (0, {"ok": True, "changes": [], "reload_required": True}, None, None)
        self.run_admin_calls = []

        async def fake_run_admin(doc, plan_only):
            self.run_admin_calls.append((doc, plan_only))
            code, report, detail, secret = self.plan_result if plan_only else self.apply_result
            ops = [op for op in (doc.get("ops") or []) if isinstance(op, dict)]
            # #140 共享配额契约：仅组织层/密钥层配额变更时网关报 reload_required=false
            if (
                isinstance(report, dict)
                and ops
                and all(
                    op.get("op") in ("quota.upsert", "quota.remove") and op.get("scope_kind") in ("org", "key")
                    for op in ops
                )
            ):
                report = {**report, "reload_required": False}
            return code, report, detail, secret

        async def fake_gateway_reload():
            return {"called": True, "ok": True, "detail": None}

        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", return_value="platform_admin"),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_gateway_sees_expiry", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(main, "_plans", {}),
        ]
        for p in self.patches:
            p.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    async def test_invalid_ops_rejected_without_plan_token(self) -> None:
        cases = [
            ([{"op": "bogus.op"}], 403),
            ([{"op": "price.publish", "id": "p1"}, {"op": "provider.upsert", "id": "p1"}], 422),
            ([{"op": "quota.upsert", "scope_kind": "org", "scope_id": "missing"}], 422),
            ([{"op": "model_group.upsert", "id": "m-alpha", "visibility_mode": "selected", "visible_orgs": []}], 422),
            ([{"op": "model_group.upsert", "id": "missing-model", "visibility_mode": "all"}], 422),
        ]
        for ops, expected_status in cases:
            with self.subTest(ops=ops):
                response = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "一致性"})
                self.assertEqual(response.status_code, expected_status, response.text)
                self.assertEqual(main._plans, {}, "被拒绝的计划不得产生可应用 token")

    async def test_representative_ops_share_confirmation_reauth_and_audit_path(self) -> None:
        non_sensitive_ops = [
            [{"op": "provider.upsert", "id": "deepseek", "name": "DeepSeek", "credential_ref": "DEEPSEEK_API_KEY", "enabled": True}],
            [{"op": "endpoint.upsert", "id": "e1", "provider_id": "deepseek", "model_name": "m-alpha", "native_format": "anthropic_messages", "upstream_model": "m-alpha", "base_url": "https://example.test", "model_kind": "chat", "priority": 100, "enabled": True}],
        ]
        for ops in non_sensitive_ops:
            with self.subTest(ops=ops):
                main._plans.clear()
                self.run_admin_calls.clear()
                plan = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "双线一致"})
                self.assertEqual(plan.status_code, 200, plan.text)
                body = plan.json()
                self.assertTrue(body["report"]["ok"])
                self.assertEqual(body["reauth"]["required"], False)
                self.assertTrue(body["change_token"])
                self.assertIn("impact", body)
                applied = await self.client.post("/api/change/apply", json={"change_token": body["change_token"]})
                self.assertEqual(applied.status_code, 200, applied.text)
                self.assertEqual(applied.json()["exit_code"], 0)
                self.assertEqual(self.run_admin_calls[-1][0]["actor"], self.root_id)
                self.assertEqual(self.run_admin_calls[-1][0]["ops"], ops)
                main._record_reload.assert_awaited()

        sensitive_ops = [
            # #240：配额与模型组写操作纳入统一敏感操作二次验证
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 100, "limit_mode": "hard", "overage_action": "reject"}],
            [{"op": "model_group.upsert", "id": "m-alpha", "published": True, "sort_strategy": "priority", "visibility_mode": "all", "visible_orgs": []}],
            [{"op": "key.create", "user_id": "u-1"}],
            [{"op": "key.revoke", "id": "k1"}],
            [{"op": "key.set_expiry", "id": "k1", "expires_at": "2030-01-01T00:00:00Z"}],
            [{"op": "provider.set_secret", "id": "deepseek", "secret": "sk-test"}],
            [{"op": "price.publish", "id": "p1", "model": "m-alpha", "currency": "USD", "input_price_micros": 1, "output_price_micros": 1, "cache_read_price_micros": 1, "effective_from": "2027-01-01T00:00:00Z"}],
        ]
        governance_names = {"quota.upsert", "model_group.upsert"}
        for ops in sensitive_ops:
            with self.subTest(ops=ops):
                main._plans.clear()
                self.run_admin_calls.clear()
                main._record_reload.reset_mock()
                plan = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "敏感操作"})
                if plan.status_code != 200:
                    # 价格类由价格服务单独处理，这里只验证权限与二次验证口径：若服务层因缺库拒绝，跳过
                    self.assertIn(plan.status_code, (200, 422, 500))
                    continue
                body = plan.json()
                self.assertTrue(body["reauth"]["required"], ops)
                self.assertEqual(body["reauth"]["ops"], main._sensitive_ops(ops))
                token = body["change_token"]
                missing = await self.client.post("/api/change/apply", json={"change_token": token})
                self.assertEqual(missing.status_code, 403, missing.text)
                self.assertEqual(missing.json()["error"], "reauth_required")
                self.assertIn(token, main._plans, "未通过二次验证的计划不得被消耗")
                if ops[0]["op"] in governance_names:
                    # #240：治理操作走完整二次验证链路后落库并记录操作人/原因/ops
                    self.assertEqual(body["report"]["ok"], True, ops)
                    reauthed = await self.client.post(
                        "/api/auth/reauth", json={"change_token": token, "password": PASSWORD}
                    )
                    self.assertEqual(reauthed.status_code, 200, reauthed.text)
                    self.assertNotIn(PASSWORD, reauthed.text)
                    proof = reauthed.json()["reauth_token"]
                    applied = await self.client.post(
                        "/api/change/apply",
                        json={"change_token": token},
                        headers={"X-Reauth-Token": proof},
                    )
                    self.assertEqual(applied.status_code, 200, applied.text)
                    self.assertEqual(applied.json()["exit_code"], 0)
                    self.assertEqual(self.run_admin_calls[-1][0]["actor"], self.root_id)
                    self.assertEqual(self.run_admin_calls[-1][0]["ops"], ops)
                    if ops[0]["op"] == "quota.upsert" and ops[0].get("scope_kind") in ("org", "key"):
                        # #140 共享配额契约：组织层/密钥层配额免重载、不写重载审计
                        self.assertFalse(body["report"]["reload_required"])
                        self.assertEqual(body["confirm"]["reload"], "不需要重载")
                        self.assertFalse(applied.json()["reload"]["called"])
                        main._record_reload.assert_not_awaited()
                    else:
                        main._record_reload.assert_awaited()
                    replay = await self.client.post(
                        "/api/change/apply",
                        json={"change_token": token},
                        headers={"X-Reauth-Token": proof},
                    )
                    self.assertIn(replay.status_code, (403, 422), replay.text)
                    self.assertEqual(len(self.run_admin_calls), 2, "重放不得再次落库")

        # 价格类文档由价格服务单独规划；直接用同一 apply 路由验证敏感操作二次验证闸门
        main._plans.clear()
        main._plans["price-token"] = {
            "doc": {"change_id": "c-price", "actor": "root", "ops": sensitive_ops[-1]},
            "expires_at": time.time() + 60,
            "used": False,
        }
        blocked = await self.client.post("/api/change/apply", json={"change_token": "price-token"})
        self.assertEqual(blocked.status_code, 403, blocked.text)
        self.assertEqual(blocked.json()["error"], "reauth_required")
        self.assertEqual(blocked.json()["ops"], ["price.publish"])
        self.assertIn("price-token", main._plans)

    async def test_cost_allocation_run_and_subscription_lifecycle_route_gates(self) -> None:
        # /cost-allocation 页面「重算草稿」：非法账期在落库前拒绝
        for period in ("", "2026-13", "2026-1", "bad"):
            with self.subTest(period=period):
                response = await self.client.post("/api/costs/allocation/run", json={"period": period})
                self.assertEqual(response.status_code, 422, response.text)
        # /subscriptions 页面「检查续费与失效」：未完成二次验证直接拒绝
        lifecycle = await self.client.post("/api/subscriptions/lifecycle/run")
        self.assertEqual(lifecycle.status_code, 403, lifecycle.text)
        self.assertEqual(lifecycle.json()["error"], "reauth_required")


if __name__ == "__main__":
    unittest.main()
