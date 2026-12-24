"""M9.3 /api/denied-requests 权限矩阵、组织范围与降级契约测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest import mock

import server.main as main
from tests.backend.portal_fixture import PortalTestBase


class DeniedRequestsTests(PortalTestBase):
    async def test_internal_roles_see_all_and_cost_admin_filters_before_limit(self):
        self.use_account(self.root_id, "internal")
        root = await self.client.get("/api/denied-requests")
        self.assertEqual(root.status_code, 200, root.text)
        self.assertEqual(
            [row["request_id"] for row in root.json()["rejected"]],
            ["r6", "r5", "r4", "r3", "r2", "r1"],
        )
        self.assertEqual(root.json()["rejected"][0]["organization_id"], "org-b")

        # ops 按 US-SEC-03 场景 4 保留看全部（不被「配置类」收窄）
        for role in ("ops", "internal_readonly"):
            account = self.create_internal_account("denied-" + role, role)
            self.use_account(account, "internal")
            response = await self.client.get("/api/denied-requests")
            self.assertEqual(response.status_code, 200, (role, response.text))
            self.assertEqual(len(response.json()["rejected"]), 6, role)

        cost = self.create_internal_account("denied-cost", "cost_admin")
        self.use_account(cost, "internal")
        cost_rows = await self.client.get("/api/denied-requests")
        self.assertEqual(cost_rows.status_code, 200, cost_rows.text)
        self.assertEqual(
            [row["request_id"] for row in cost_rows.json()["rejected"]],
            ["r5", "r3", "r2"],
        )
        # cost_admin 在 SQL 里先过滤 reason 再 LIMIT：最新行 r6 是 key_expired，limit=1 仍应拿到 r5
        limited = await self.client.get("/api/denied-requests?limit=1")
        self.assertEqual(limited.status_code, 200, limited.text)
        self.assertEqual([row["request_id"] for row in limited.json()["rejected"]], ["r5"])
        by_reason = await self.client.get("/api/denied-requests?reason=quota_exceeded")
        self.assertEqual([row["request_id"] for row in by_reason.json()["rejected"]], ["r3", "r2"])
        by_status = await self.client.get("/api/denied-requests?status_code=429")
        self.assertEqual([row["request_id"] for row in by_status.json()["rejected"]], ["r5", "r3", "r2"])

    async def test_org_admin_bound_scope_filters_by_organization_id(self):
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        scoped = await self.client.get("/api/denied-requests")
        self.assertEqual(scoped.status_code, 200, scoped.text)
        rows = scoped.json()["rejected"]
        # 只返回 organization_id=org-a 的两条；跨组织的 org-b 与空 organization_id 都不返回
        self.assertEqual([row["request_id"] for row in rows], ["r2", "r1"])
        self.assertTrue(all(row["organization_id"] == "org-a" for row in rows))
        self.assertEqual(
            [row["request_id"] for row in (await self.client.get("/api/denied-requests?reason=quota_exceeded")).json()["rejected"]],
            ["r2"],
        )
        self.assertEqual(
            [row["request_id"] for row in (await self.client.get("/api/denied-requests?status_code=401")).json()["rejected"]],
            ["r1"],
        )
        self.assertEqual(
            [row["request_id"] for row in (await self.client.get("/api/denied-requests?status_code=429&reason=quota_exceeded")).json()["rejected"]],
            ["r2"],
        )

        # 另一个组织只看到自己的记录
        self.use_account(self.ext2_id, "external")
        self.add_membership(self.ext2_id, "org-b", "org_admin")
        other = await self.client.get("/api/denied-requests")
        self.assertEqual(other.status_code, 200, other.text)
        self.assertEqual([row["request_id"] for row in other.json()["rejected"]], ["r6", "r3"])

        # 接口参数边界
        self.assertEqual((await self.client.get("/api/denied-requests?limit=501")).status_code, 422)
        self.assertEqual((await self.client.get("/api/denied-requests?limit=0")).status_code, 422)
        self.assertEqual((await self.client.get("/api/denied-requests?status_code=500")).status_code, 422)
        self.assertEqual((await self.client.get("/api/denied-requests?limit=500")).status_code, 200)

    async def test_role_matrix_denies_org_member_internal_member_unbound_and_no_role(self):
        # org_member 按矩阵 audit.read 禁止
        self.add_membership(self.ext_id, "org-a", "org_member")
        self.use_account(self.ext_id, "external")
        org_member = await self.client.get("/api/denied-requests")
        self.assertEqual(org_member.status_code, 403)
        self.assertEqual(org_member.json()["action"], "audit.read")

        # 外部无角色
        self.use_account(self.ext2_id, "external")
        no_role = await self.client.get("/api/denied-requests")
        self.assertEqual(no_role.status_code, 403)
        self.assertEqual(no_role.json()["action"], "audit.read")

        # 未绑定 internal_member 与绑定 internal_member 都不允许 audit.read
        internal_member = self.create_internal_account("denied-im", "internal_member")
        self.use_account(internal_member, "internal")
        unbound = await self.client.get("/api/denied-requests")
        self.assertEqual(unbound.status_code, 403)
        self.assertEqual(unbound.json()["action"], "audit.read")
        self.add_membership(internal_member, "org-a", "org_member")
        bound = await self.client.get("/api/denied-requests")
        self.assertEqual(bound.status_code, 403)
        self.assertEqual(bound.json()["action"], "audit.read")

        # 绑定 org_admin：有绑定放行；撤销绑定后 403
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        allowed = await self.client.get("/api/denied-requests")
        self.assertEqual(allowed.status_code, 200)
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organization_memberships SET enabled=0 WHERE user_id=?", (self.ext_id,))
        conn.commit(); conn.close()
        revoked = await self.client.get("/api/denied-requests")
        self.assertEqual(revoked.status_code, 403)
        self.assertEqual(revoked.json()["action"], "audit.read")
        self.assertIn(revoked.json()["reason"], ("no_binding", "no_role"))

    async def test_old_table_without_organization_column_fails_closed_for_bound_org(self):
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            ALTER TABLE rejected_requests RENAME TO rejected_requests_old;
            CREATE TABLE rejected_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, request_id TEXT, path TEXT,
                status_code INTEGER, reason TEXT, key_prefix TEXT, source_ip TEXT,
                client_id TEXT, detail TEXT
            );
            INSERT INTO rejected_requests (id, ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail)
                SELECT id, ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail FROM rejected_requests_old;
            """
        )
        conn.commit(); conn.close()

        # 内部不受限角色仍可看到全部行（organization_id 为 null）
        self.use_account(self.root_id, "internal")
        root = await self.client.get("/api/denied-requests")
        self.assertEqual(root.status_code, 200, root.text)
        self.assertEqual(len(root.json()["rejected"]), 6)
        self.assertTrue(all(row["organization_id"] is None for row in root.json()["rejected"]))

        # 绑定组织角色无法按 organization_id 过滤：返回空列表，绝不返回全部行
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        scoped = await self.client.get("/api/denied-requests")
        self.assertEqual(scoped.status_code, 200, scoped.text)
        self.assertEqual(scoped.json()["rejected"], [])

        self.add_membership(self.ext2_id, "org-b", "org_admin")
        self.use_account(self.ext2_id, "external")
        scoped_other = await self.client.get("/api/denied-requests")
        self.assertEqual(scoped_other.status_code, 200)
        self.assertEqual(scoped_other.json()["rejected"], [])

    async def test_missing_table_and_unreadable_and_unconfigured_degrade(self):
        conn = sqlite3.connect(self.usage)
        conn.execute("DROP TABLE rejected_requests")
        conn.commit(); conn.close()
        self.use_account(self.root_id, "internal")
        missing = await self.client.get("/api/denied-requests")
        self.assertEqual(missing.status_code, 503)
        self.assertEqual(missing.json()["error"], "denied_requests_not_ready")
        # 绑定组织角色也返回 503 而不是泄露
        self.add_membership(self.ext_id, "org-a", "org_admin")
        self.use_account(self.ext_id, "external")
        missing_scoped = await self.client.get("/api/denied-requests")
        self.assertEqual(missing_scoped.status_code, 503)
        self.assertEqual(missing_scoped.json()["error"], "denied_requests_not_ready")

        # 用量库文件内容不是 SQLite：读取失败 -> 503 denied_requests_unreadable
        self.use_account(self.root_id, "internal")
        Path(self.usage).write_text("not a sqlite database", encoding="utf-8")
        unreadable = await self.client.get("/api/denied-requests")
        self.assertEqual(unreadable.status_code, 503)
        self.assertEqual(unreadable.json()["error"], "denied_requests_unreadable")

        with mock.patch.object(main, "USAGE_DB", ""):
            unconfigured = await self.client.get("/api/denied-requests")
        self.assertEqual(unconfigured.status_code, 503)
        self.assertEqual(unconfigured.json()["error"], "usage_store_not_configured")
