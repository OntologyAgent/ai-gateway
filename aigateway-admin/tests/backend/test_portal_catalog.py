"""门户模型目录（M10.5）权限矩阵、发布可见性、零成本字段泄露与 playground 边界回归。"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import server.main as main
from tests.backend.portal_fixture import (
    HASH_A,
    HASH_B,
    FakeGatewayClient,
    FakeGatewayResponse,
    PortalTestBase,
)


class CatalogRouteMatrixTests(PortalTestBase):
    async def test_catalog_route_classified_and_matrix(self):
        from server.auth import permissions as perm

        self.assertEqual(
            perm.classify_route("GET", "/api/catalog/models"), ("action", "catalog.read")
        )
        self.assertEqual(
            perm.classify_route("GET", "/api/catalog/models/m-alpha"), ("action", "catalog.read")
        )
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            decision = perm.evaluate(role, "catalog.read")
            self.assertTrue(decision.allowed, role)
            self.assertEqual(decision.scope, "tenant", role)
        for role in ("internal_member", "org_admin", "org_member"):
            self.assertFalse(perm.evaluate(role, "catalog.read", bound=False).allowed, role)
            self.assertEqual(perm.evaluate(role, "catalog.read", bound=False).reason, "no_binding")
            self.assertTrue(perm.evaluate(role, "catalog.read", bound=True).allowed, role)
            self.assertEqual(perm.evaluate(role, "catalog.read", bound=True).scope, "org")
        self.assertEqual(perm.MATRIX_ZH["catalog.read"]["machine"], "按令牌授权")
        self.assertFalse(perm.evaluate("machine", "catalog.read").allowed)

    async def test_catalog_http_role_matrix(self):
        # 平台超管 / 不受限内部角色：允许
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            if role == "platform_admin":
                self.use_account(self.root_id, "internal")
            else:
                account = self.create_internal_account("u-" + role, role)
                self.use_account(account, "internal")
            response = await self.client.get("/api/catalog/models")
            self.assertEqual(response.status_code, 200, (role, response.text))
            ids = {item["id"] for item in response.json()["models"]}
            self.assertEqual(ids, {"m-alpha", "m-gamma", "m-delta"}, role)

        # 外部无角色账号：403
        self.use_account(self.ext_id, "external")
        denied = await self.client.get("/api/catalog/models")
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()["action"], "catalog.read")

        # 绑定组织角色：org_admin / org_member / internal_member 均只看本组织可见
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        org_admin = await self.client.get("/api/catalog/models")
        self.assertEqual(org_admin.status_code, 200, org_admin.text)
        self.assertEqual({item["id"] for item in org_admin.json()["models"]}, {"m-alpha", "m-gamma"})

        conn = sqlite3.connect(self.keys)
        conn.execute(
            "UPDATE organization_memberships SET user_role='org_member' WHERE user_id=? AND organization_id='org-a'",
            (self.ext_id,),
        )
        conn.commit(); conn.close()
        org_member = await self.client.get("/api/catalog/models")
        self.assertEqual(org_member.status_code, 200, org_member.text)
        self.assertEqual({item["id"] for item in org_member.json()["models"]}, {"m-alpha", "m-gamma"})

        internal_member = self.create_internal_account("im", "internal_member")
        self.use_account(internal_member, "internal")
        unbound = await self.client.get("/api/catalog/models")
        self.assertEqual(unbound.status_code, 403)
        self.assertEqual(unbound.json()["action"], "catalog.read")
        self.assertEqual(unbound.json()["reason"], "no_binding")
        self.add_membership(internal_member, "org-a", "org_member")
        bound = await self.client.get("/api/catalog/models")
        self.assertEqual(bound.status_code, 200, bound.text)
        self.assertEqual({item["id"] for item in bound.json()["models"]}, {"m-alpha", "m-gamma"})

        # 机器账号按令牌授权：无令牌会话时 403
        machine_id = self.create_internal_account("machine", "machine")
        self.use_account(machine_id, "internal")
        machine = await self.client.get("/api/catalog/models")
        self.assertEqual(machine.status_code, 403)
        self.assertEqual(machine.json()["action"], "catalog.read")


class CatalogVisibilityTests(PortalTestBase):
    async def test_org_visibility_publish_matrix_and_no_cost_fields(self):
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        org_a = await self.client.get("/api/catalog/models")
        self.assertEqual(org_a.status_code, 200, org_a.text)
        body = org_a.json()
        self.assertIn("未定义对外公开价格口径", body["pricing_note"])
        self.assertIn("不暴露成本价", body["pricing_note"])
        by_id = {item["id"]: item for item in body["models"]}
        # visibility_mode=selected 且 visible_orgs 含 org-a；visibility_mode=all 的 m-gamma 可见
        self.assertEqual(set(by_id), {"m-alpha", "m-gamma"})
        # 未发布（m-beta）与仅 org-b 可见（m-delta）都不出现
        self.assertNotIn("m-beta", by_id)
        self.assertNotIn("m-delta", by_id)

        alpha = by_id["m-alpha"]
        self.assertEqual(alpha["display_name"], "Alpha")
        self.assertEqual(alpha["description"], "说明 alpha")
        self.assertEqual(alpha["default_context_window"], 64000)
        self.assertEqual(alpha["default_max_output_tokens"], 4096)
        self.assertEqual(alpha["status"], "online")
        self.assertTrue(alpha["metadata"]["online"])
        self.assertIsNone(alpha["public_price"])
        expected_keys = {
            "id", "display_name", "description", "default_context_window",
            "default_max_output_tokens", "status", "public_price", "metadata",
        }
        self.assertEqual(set(alpha.keys()), expected_keys)
        dumped = json.dumps(alpha, ensure_ascii=False).lower()
        for forbidden in (
            "cost", "成本", "markup", "加价", "price_table", "endpoint", "provider",
            "routing", "credential", "upstream", "visible_orgs", "sort_strategy", "route",
        ):
            self.assertNotIn(forbidden, dumped, forbidden)

        # 按模型查询：已发布且对 org-a 可见可读；未发布 m-beta 与仅 org-b 可见 m-delta 一律 404（不泄露存在性）
        detail_ok = await self.client.get("/api/catalog/models/m-alpha")
        self.assertEqual(detail_ok.status_code, 200, detail_ok.text)
        self.assertEqual(detail_ok.json()["model"], alpha)
        self.assertEqual(detail_ok.json()["pricing_note"], body["pricing_note"])
        for hidden_id in ("m-beta", "m-delta", "m-missing"):
            hidden = await self.client.get("/api/catalog/models/" + hidden_id)
            self.assertEqual(hidden.status_code, 404, (hidden_id, hidden.text))
            self.assertEqual(hidden.json()["error"], "catalog_model_not_found")

        # 另一组织只看到自己的 visible 模型，看不到 org-a 专属 m-alpha
        self.use_account(self.ext2_id, "external")
        self.add_membership(self.ext2_id, "org-b", "org_admin")
        org_b = await self.client.get("/api/catalog/models")
        self.assertEqual(org_b.status_code, 200, org_b.text)
        self.assertEqual({item["id"] for item in org_b.json()["models"]}, {"m-gamma", "m-delta"})

        # 不受限内部角色看全部已发布（仍不含未发布 m-beta）
        self.use_account(self.root_id, "internal")
        root = await self.client.get("/api/catalog/models")
        self.assertEqual(root.status_code, 200, root.text)
        self.assertEqual({item["id"] for item in root.json()["models"]}, {"m-alpha", "m-gamma", "m-delta"})

    async def test_offline_status_and_registry_failures(self):
        # m-gamma 另有一个停用服务商接入点，但仍有启用接入点 -> 上线；把启用接入点停掉后转下线
        conn = sqlite3.connect(self.registry)
        conn.execute("UPDATE endpoints SET enabled=0 WHERE id='e-gamma'")
        conn.commit(); conn.close()
        self.use_account(self.root_id, "internal")
        response = await self.client.get("/api/catalog/models")
        gamma = next(item for item in response.json()["models"] if item["id"] == "m-gamma")
        self.assertEqual(gamma["status"], "offline")
        self.assertFalse(gamma["metadata"]["online"])

        with mock.patch.object(main, "REGISTRY_DB", ""):
            missing = await self.client.get("/api/catalog/models")
        self.assertEqual(missing.status_code, 503)
        self.assertEqual(missing.json()["error"], "registry_not_configured")

        bad = Path(self.tmp.name) / "bad-registry.db"
        bad.write_text("not a sqlite database", encoding="utf-8")

        with mock.patch.object(main, "REGISTRY_DB", str(bad)):
            unreadable = await self.client.get("/api/catalog/models")
        self.assertEqual(unreadable.status_code, 503)
        self.assertEqual(unreadable.json()["error"], "registry_unreadable")


class PlaygroundBoundaryTests(PortalTestBase):
    async def test_playground_models_bound_scope_only_published_visible(self):
        self.use_account(self.root_id, "internal")
        unrestricted = await self.client.get("/api/playground/models")
        self.assertEqual(unrestricted.status_code, 200, unrestricted.text)
        # 不受限内部角色保留管理面原有口径：包含未发布模型
        self.assertEqual(
            {item["model_name"] for item in unrestricted.json()["models"]},
            {"m-alpha", "m-beta", "m-gamma", "m-delta"},
        )

        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        bound = await self.client.get("/api/playground/models")
        self.assertEqual(bound.status_code, 200, bound.text)
        models = {item["model_name"]: item for item in bound.json()["models"]}
        self.assertEqual(set(models), {"m-alpha", "m-gamma"})
        self.assertEqual(models["m-alpha"]["native_formats"], ["openai_chat", "anthropic_messages"])
        self.assertNotIn("provider_id", models["m-alpha"])
        self.assertNotIn("upstream_model", models["m-alpha"])
        # 未发布 m-beta、跨组织 m-delta 都不出现
        self.assertNotIn("m-beta", models)
        self.assertNotIn("m-delta", models)

        conn = sqlite3.connect(self.keys)
        conn.execute(
            "UPDATE organization_memberships SET user_role='org_member' WHERE user_id=? AND organization_id='org-a'",
            (self.ext_id,),
        )
        conn.commit(); conn.close()
        member = await self.client.get("/api/playground/models")
        self.assertEqual(member.status_code, 200, member.text)
        self.assertEqual({item["model_name"] for item in member.json()["models"]}, {"m-alpha", "m-gamma"})

        internal_member = self.create_internal_account("im-pg", "internal_member")
        self.add_membership(internal_member, "org-a", "org_member")
        self.use_account(internal_member, "internal")
        im = await self.client.get("/api/playground/models")
        self.assertEqual(im.status_code, 200, im.text)
        self.assertEqual({item["model_name"] for item in im.json()["models"]}, {"m-alpha", "m-gamma"})

    async def test_preflight_bound_role_requires_key_and_sanitizes_route(self):
        full_route = {
            "model": "m-alpha",
            "entry_format": "openai_chat",
            "selected_endpoint_id": "e-alpha-chat",
            "reason": "highest_priority",
            "visible": True,
            "failover_enabled": True,
            "ignore": True,
            "candidates": [
                {
                    "endpoint_id": "e-alpha-chat",
                    "provider": "p-a",
                    "native_format": "openai_chat",
                    "upstream_model": "m-alpha-upstream",
                    "priority": 10,
                    "circuit_state": "closed",
                    "selected": True,
                    "blocked_reason": None,
                }
            ],
        }
        self.fake_client = FakeGatewayClient(FakeGatewayResponse(200, full_route))
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")

        missing_key = await self.client.post(
            "/api/playground/preflight",
            json={"model": "m-alpha", "entry_format": "openai_chat"},
        )
        self.assertEqual(missing_key.status_code, 422)
        self.assertEqual(missing_key.json()["error"], "invalid_parameters")
        self.assertIn("key_hash", missing_key.json()["detail"])
        self.assertEqual(self.fake_client.calls, [])

        # 别的组织的密钥按未匹配处理：不返回其配额、不调用网关、不泄露存在性
        foreign_key = await self.client.post(
            "/api/playground/preflight",
            json={"model": "m-alpha", "entry_format": "openai_chat", "key_hash": HASH_B},
        )
        self.assertEqual(foreign_key.status_code, 200, foreign_key.text)
        foreign_body = foreign_key.json()
        self.assertEqual(foreign_body["key"], {"matched": False, "id": None})
        self.assertEqual(foreign_body["quotas"], [])
        self.assertIsNone(foreign_body["route"])
        self.assertEqual(self.fake_client.calls, [])

        unknown_key = await self.client.post(
            "/api/playground/preflight",
            json={"model": "m-alpha", "entry_format": "openai_chat", "key_hash": "0" * 64},
        )
        self.assertEqual(unknown_key.status_code, 200)
        self.assertEqual(unknown_key.json()["key"], {"matched": False, "id": None})
        self.assertEqual(unknown_key.json()["quotas"], [])
        self.assertEqual(self.fake_client.calls, [])

        own_key = await self.client.post(
            "/api/playground/preflight",
            json={"model": "m-alpha", "entry_format": "openai_chat", "key_hash": HASH_A},
        )
        self.assertEqual(own_key.status_code, 200, own_key.text)
        own_body = own_key.json()
        self.assertEqual(own_body["key"], {"matched": True, "id": "k-a"})
        route = own_body["route"]
        self.assertIsNotNone(route)
        self.assertEqual(set(route), {"model", "visible", "available"})
        self.assertEqual(route["model"], "m-alpha")
        self.assertTrue(route["visible"])
        self.assertTrue(route["available"])
        for leaked in ("selected_endpoint_id", "candidates", "reason", "provider", "upstream_model", "failover_enabled"):
            self.assertNotIn(leaked, route)
            self.assertNotIn(leaked, own_body)
        dumped = json.dumps(own_body, ensure_ascii=False)
        self.assertNotIn("e-alpha-chat", dumped)
        self.assertNotIn("m-alpha-upstream", dumped)
        self.assertNotIn("highest_priority", dumped)
        scopes = {(item["scope_kind"], item["scope_id"]) for item in own_body["quotas"]}
        self.assertEqual(
            scopes,
            {
                ("key", "k-a"),
                ("org", "org-a"),
                ("team", "tm-a"),
                ("project", "p-a"),
                ("team_member", "tm-a:sub-a"),
            },
        )
        self.assertEqual(self.fake_client.calls[-1][2]["org_id"], "org-a")
        self.assertEqual(self.fake_client.calls[-1][2]["model"], "m-alpha")

        # 网关判定模型不可见：只返回布尔，仍不带路由细节
        hidden_route = dict(full_route)
        hidden_route["selected_endpoint_id"] = None
        hidden_route["reason"] = "model_not_visible"
        hidden_route["visible"] = False
        self.fake_client = FakeGatewayClient(FakeGatewayResponse(200, hidden_route))
        hidden = await self.client.post(
            "/api/playground/preflight",
            json={"model": "m-beta", "entry_format": "openai_chat", "key_hash": HASH_A},
        )
        self.assertEqual(hidden.status_code, 200, hidden.text)
        self.assertEqual(set(hidden.json()["route"]), {"model", "visible", "available"})
        self.assertFalse(hidden.json()["route"]["visible"])
        self.assertFalse(hidden.json()["route"]["available"])

    async def test_preflight_unrestricted_keeps_full_route_without_key(self):
        self.fake_client = FakeGatewayClient(
            FakeGatewayResponse(
                200,
                {
                    "model": "m-alpha",
                    "entry_format": "openai_chat",
                    "selected_endpoint_id": "e-alpha-chat",
                    "reason": "highest_priority",
                    "visible": True,
                    "candidates": [{"endpoint_id": "e-alpha-chat", "selected": True}],
                },
            )
        )
        self.use_account(self.root_id, "internal")
        response = await self.client.post(
            "/api/playground/preflight",
            json={"model": "m-alpha", "entry_format": "openai_chat"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body["key"]["matched"])
        self.assertEqual(body["route"]["selected_endpoint_id"], "e-alpha-chat")
        self.assertIn("candidates", body["route"])
        self.assertEqual(body["quotas"], [])


class ModelGroupSortTests(PortalTestBase):
    async def test_model_groups_sort_order_asc_null_last_then_id_and_fields(self):
        conn = sqlite3.connect(self.registry)
        # 两个 null 用于验证同值按 id 升序；一个负权重验证排最前
        conn.execute(
            "INSERT INTO model_groups VALUES ('m-zz-null','ZZ',NULL,1,NULL,NULL,'alphabetical',NULL)"
        )
        conn.execute(
            "INSERT INTO model_groups VALUES ('m-aa-null','AA',NULL,1,NULL,NULL,'priority',NULL)"
        )
        conn.execute(
            "INSERT INTO model_groups VALUES ('m-neg','负权重',NULL,1,1000,100,'priority',-3)"
        )
        conn.commit(); conn.close()
        self.use_account(self.root_id, "internal")
        response = await self.client.get("/api/model-groups")
        self.assertEqual(response.status_code, 200, response.text)
        groups = response.json()["model_groups"]
        self.assertEqual(
            [item["id"] for item in groups],
            ["m-neg", "m-beta", "m-gamma", "m-alpha", "m-aa-null", "m-delta", "m-zz-null"],
        )
        by_id = {item["id"]: item for item in groups}
        alpha = by_id["m-alpha"]
        for field in ("sort_strategy", "default_context_window", "default_max_output_tokens", "sort_order"):
            self.assertIn(field, alpha)
        self.assertEqual(alpha["sort_strategy"], "priority")
        self.assertEqual(alpha["default_context_window"], 64000)
        self.assertEqual(alpha["default_max_output_tokens"], 4096)
        self.assertEqual(alpha["sort_order"], 5)
        self.assertEqual(by_id["m-zz-null"]["sort_strategy"], "alphabetical")
        self.assertIsNone(by_id["m-zz-null"]["sort_order"])
        self.assertEqual(by_id["m-neg"]["sort_order"], -3)
