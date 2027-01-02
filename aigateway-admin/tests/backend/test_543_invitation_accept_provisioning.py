"""议题 #543：组织管理员邀请接受开通失败修复（管理面后端测试）。

对应 docs/test/543-组织管理员邀请接受开通失败修复.md 的 AC-1 至 AC-4。
只写测试与夹具，不改实现、设计或需求；账号、邮箱、口令与令牌均为明显测试哨兵，
不使用任何真实凭据。所有临时库由 OnboardingApiTestBase 的 TemporaryDirectory 创建并收尾清理；
时间戳按相对当前时间生成，不写固定日历日期；断言只用本夹具内的集合与相对计数，
不硬编码易漂移的全局总数。

覆盖落点：
- AC-1：有实际组织管理范围的组织管理员为挂组织团队邀请非组织成员与新邮箱，接受成功且组织/团队
  成员关系写入、可立即登录；已是组织成员非团队成员不重复写组织成员关系；平台超管邀请新邮箱、
  组织邀请带初始团队、SSO 自动接受同类路径成功；一次性令牌仅在创建/重发响应出现，列表/审计/日志无令牌或口令。
- AC-2：受控失败（租户不一致夹具与 runner.fail 注入）下接受返回 503 与约定文案，邀请 failed、
  error 为白名单公开码、关系零写入、无重复账号/任务；invite/info 返回 retry 摘要；接受页同令牌、
  组织/团队管理员新重试路由与平台超管既有任务重试三条路径修复后均成功；再次失败保持 failed；
  已消费失败不受过期限制；已撤销/未消费过期拒绝；网关「第二个操作非法」与管理面按序累计校验零写入。
- AC-3：新增重试路由权限/范围矩阵（组织管理员、组织来源/内部成员来源团队管理员可重试；
  独立团队管理员 403 no_binding 不加入 #142 例外；无写权限 403；越权 403 out_of_scope；
  跨目标/不存在 404 invite_not_found 同响应；仅 failed/applying 可重试、accepted 幂等、未消费 409；
  响应字段集合固定且不含令牌；审计写 invitation_job_retried；平台超管既有任务重试仍仅平台超管）；
  停用账号接受侧消费前拒绝且不消耗邀请；停用组织/团队创建 403、接受 invite_invalid 零变化；
  无组织管理范围团队管理员（含独立团队）资格不变；权限矩阵与 chat.use 不变。
- AC-4：旧版身份数据（缺新身份模型表/不可读）下接受与 invite/info 失败关闭且不消费、不建账号、
  不建任务，SSO 自动接受同样失败关闭；旧账号激活邀请保持原流程；成功/失败重试成功/已撤销/已过期
  对照状态、成员与审计一致，无重复记录与敏感泄露。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.onboarding import invitations
from server.onboarding.identities import ProviderIdentity
from server.system import change_flow
from tests.backend.test_onboarding_api import (
    TEST_PASSWORD,
    OnboardingApiTestBase,
)

PROVISIONING_FAILED_MESSAGE = (
    "开通未完成，可点击「重试开通」再试；若仍失败，请联系组织管理员或平台管理员重试。"
)
UNIFIED_INVITE_INVALID = "邀请链接无效，或账号/目标组织与团队已停用。"
IDENTITY_NOT_READY_MESSAGE = "身份数据尚未升级，暂时无法接受邀请，请联系管理员先完成迁移。"
INVITE_EXPIRED_MESSAGE = "邀请链接已过期。"
RETRY_RESPONSE_FIELDS = {
    "invitation_id",
    "job_id",
    "provisioning",
    "ok",
    "error",
    "retryable",
    "invitation_status",
}


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class InvitationAcceptProvisioning543Tests(OnboardingApiTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self._clients: list[httpx.AsyncClient] = []
        self._keys_exec("INSERT INTO organizations VALUES ('org-off','t1','internal',0,'停用组织')")
        self._keys_exec(
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models) "
            "VALUES ('tm-off','t1','org-a','停用团队',NULL,NULL,0,NULL)"
        )
        self._keys_exec(
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models) "
            "VALUES ('tm-standalone','t1',NULL,'独立团队',NULL,NULL,1,NULL)"
        )
        self._keys_exec(
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models) "
            "VALUES ('tm-standalone2','t1',NULL,'独立团队二',NULL,NULL,1,NULL)"
        )
        self._seed_accounts()

    async def asyncTearDown(self) -> None:
        for client in getattr(self, "_clients", []):
            await client.aclose()
        await super().asyncTearDown()

    # ── 夹具 ───────────────────────────────────────────────────────────────

    def _keys_exec(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.keys_db)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _account(
        self, login: str, *, role: str | None = None, kind: str = "external",
        email: str | None = None,
    ) -> str:
        account, invite = self.store.create_account(
            login, kind, login, created_by=self.root_id, email=email, invite=True,
        )
        self.store.accept_invite(invite["token"], TEST_PASSWORD)
        if role is not None:
            self.perm.set_role(account["id"], role, updated_by="test")
        return account["id"]

    def _org_membership(
        self, user_id: str, org_id: str, role: str = "org_member", enabled: int = 1,
    ) -> None:
        self._keys_exec(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?,?,?,?) ON CONFLICT(user_id, organization_id) DO UPDATE SET "
            "user_role=excluded.user_role, enabled=excluded.enabled",
            (user_id, org_id, role, enabled),
        )

    def _team_membership(
        self, team_id: str, user_id: str, role: str = "user", enabled: int = 1,
    ) -> None:
        self._keys_exec(
            "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?) "
            "ON CONFLICT(team_id, user_id) DO UPDATE SET role=excluded.role, enabled=excluded.enabled",
            (team_id, user_id, role, enabled),
        )

    def _seed_accounts(self) -> None:
        self.org_admin_a = self._account(
            "orgadmin543", role="org_admin", email="orgadmin543@example.invalid",
        )
        self._org_membership(self.org_admin_a, "org-a", "org_admin")
        self.org_admin_b = self._account(
            "orgadminb543", role="org_admin", email="orgadminb543@example.invalid",
        )
        self._org_membership(self.org_admin_b, "org-b", "org_admin")
        self.team_admin_a = self._account(
            "teamadmin543", role="org_member", email="teamadmin543@example.invalid",
        )
        self._org_membership(self.team_admin_a, "org-a", "org_member")
        self._team_membership("tm-a", self.team_admin_a, "admin")
        self.internal_team_admin = self._account(
            "internalteam543", role="internal_member", kind="internal",
            email="internalteam543@example.invalid",
        )
        self._org_membership(self.internal_team_admin, "org-a", "org_member")
        self._team_membership("tm-a", self.internal_team_admin, "admin")
        self.standalone_admin = self._account(
            "standalone543", role="internal_member", kind="internal",
            email="standalone543@example.invalid",
        )
        self._team_membership("tm-standalone", self.standalone_admin, "admin")
        self.plain_member = self._account(
            "member543", role="org_member", email="member543@example.invalid",
        )
        self._org_membership(self.plain_member, "org-a", "org_member")
        self._team_membership("tm-a", self.plain_member, "user")
        # 非组织成员的已有启用账号
        self.non_org_member = self._account(
            "noorg543", role=None, email="noorg543@example.invalid",
        )
        # 已是组织成员但不是团队成员
        self.existing_org_member = self._account(
            "existingmember543", role="org_member", email="existingmember543@example.invalid",
        )
        self._org_membership(self.existing_org_member, "org-a", "org_member")
        # 已停用账号
        self.disabled_account = self._account(
            "disabled543", role=None, email="disabled543@example.invalid",
        )
        self.raw_exec(
            "UPDATE admin_accounts SET status='disabled' WHERE id=?", (self.disabled_account,),
        )

    async def _client_for(
        self, login: str, password: str = TEST_PASSWORD,
    ) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        )
        self._clients.append(client)
        response = await client.post(
            "/api/auth/login", json={"username": login, "password": password},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return client

    async def _anonymous(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        )
        self._clients.append(client)
        return client

    async def _create_team_invite(
        self, client: httpx.AsyncClient, team_id: str, email: str, role: str = "user",
    ) -> dict:
        response = await client.post(
            f"/api/teams/{team_id}/invitations", json={"email": email, "role": role},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def _create_org_invite(
        self, client: httpx.AsyncClient, org_id: str, email: str,
        role: str = "org_member", initial_team_ids=None,
    ) -> dict:
        payload: dict = {"email": email, "role": role}
        if initial_team_ids is not None:
            payload["initial_team_ids"] = initial_team_ids
        response = await client.post(
            f"/api/organizations/{org_id}/invitations", json=payload,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def _accept(
        self, client: httpx.AsyncClient, token: str, *, password: str | None = None,
        display_name: str | None = None,
    ) -> httpx.Response:
        payload: dict = {"token": token}
        if password is not None:
            payload["password"] = password
        if display_name is not None:
            payload["display_name"] = display_name
        return await client.post("/api/auth/invite/accept", json=payload)

    async def _invite_info(self, client: httpx.AsyncClient, token: str) -> httpx.Response:
        return await client.post("/api/auth/invite/info", json={"token": token})

    async def _failed_invite(
        self, creator: httpx.AsyncClient, *, target: str = "team", team_id: str = "tm-a",
        org_id: str = "org-a", email: str, password: str | None = TEST_PASSWORD,
        initial_team_ids=None,
    ) -> tuple[str, str, dict]:
        if target == "team":
            created = await self._create_team_invite(creator, team_id, email)
        else:
            created = await self._create_org_invite(
                creator, org_id, email, initial_team_ids=initial_team_ids,
            )
        inv_id = created["invitation"]["id"]
        token = created["invite"]["token"]
        self.runner.fail = True
        anon = await self._anonymous()
        response = await self._accept(
            anon, token, password=password, display_name="失败样本",
        )
        self.assertEqual(response.status_code, 503, response.text)
        self.runner.fail = False
        return inv_id, token, created

    def _invitation(self, inv_id: str) -> dict:
        record = self.store.get_invitation(inv_id)
        self.assertIsNotNone(record)
        return record

    def _list_item(self, items: list[dict], inv_id: str) -> dict:
        for item in items:
            if item.get("id") == inv_id:
                return item
        self.fail(f"邀请列表缺少 {inv_id}")

    def _org_rows(self, user_id: str, org_id: str = "org-a") -> list[sqlite3.Row]:
        return self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=? AND organization_id=?",
            (user_id, org_id),
        )

    def _team_rows(self, user_id: str, team_id: str = "tm-a") -> list[sqlite3.Row]:
        return self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=? AND team_id=?", (user_id, team_id),
        )

    def _count(self, sql: str, params: tuple = ()) -> int:
        return int(self.raw_rows(sql, params)[0]["n"])

    def _assert_no_secret_text(self, text: str, secrets: list[str], label: str) -> None:
        for secret in secrets:
            self.assertNotIn(secret, text, f"{label} 不得包含敏感值")
        for marker in ("token_hash", "password_hash"):
            self.assertNotIn(marker, text, f"{label} 不得包含 {marker}")

    # ── AC-1 ────────────────────────────────────────────────────────────────

    async def test_ac1_org_admin_invites_non_org_member_and_new_email_both_provision(self):
        admin = await self._client_for("orgadmin543")
        cases = [
            ("noorg543@example.invalid", self.non_org_member, False, "noorg543"),
            ("new543@example.invalid", None, True, "new543@example.invalid"),
        ]
        for email, account_id, created_expected, login_name in cases:
            with self.subTest(email=email):
                created = await self._create_team_invite(admin, "tm-a", email)
                self.assertIn("token", created["invite"])
                token = created["invite"]["token"]
                inv_id = created["invitation"]["id"]
                self.runner.calls.clear()
                anon = await self._anonymous()
                response = await self._accept(
                    anon, token, password=TEST_PASSWORD, display_name="开通成功",
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertTrue(body["accepted"])
                self.assertEqual(body["created_account"], created_expected)
                self.assertEqual(body["provisioning"], "applied")
                self.assertEqual(body["login_name"], login_name)
                self.assertNotIn(token, response.text)

                target_account = account_id or self.store.find_account_by_email(email)["id"]
                ops = [op["op"] for op in self.runner.calls[-1]["ops"]]
                self.assertEqual(ops, ["org.member.upsert", "team.member.upsert"])
                org_rows = self._org_rows(target_account)
                self.assertEqual(len(org_rows), 1)
                self.assertEqual(org_rows[0]["user_role"], "org_member")
                self.assertEqual(int(org_rows[0]["enabled"]), 1)
                team_rows = self._team_rows(target_account)
                self.assertEqual(len(team_rows), 1)
                self.assertEqual(team_rows[0]["role"], "user")
                self.assertEqual(int(team_rows[0]["enabled"]), 1)
                invitation = self._invitation(inv_id)
                self.assertEqual(invitation["status"], "accepted")
                self.assertIsNone(invitation["job_last_error"])

                # 新账号接受后签发会话，已有账号可用原密码登录；均立即可用。
                if created_expected:
                    self.assertIn("agw_session=", response.headers.get("set-cookie", ""))
                    session = await anon.get("/api/auth/session")
                    self.assertEqual(session.status_code, 200, session.text)
                    self.assertTrue(session.json()["authenticated"])
                else:
                    login = await self._client_for(login_name)
                    session = await login.get("/api/auth/session")
                    self.assertEqual(session.status_code, 200, session.text)
                    self.assertTrue(session.json()["authenticated"])

                listed = await admin.get("/api/teams/tm-a/invitations")
                self.assertEqual(listed.status_code, 200, listed.text)
                item = self._list_item(listed.json()["invitations"], inv_id)
                self.assertEqual(item["status"], "accepted")
                self.assertIsNone(item["error"])
                self.assertNotIn(token, listed.text)

    async def test_ac1_already_org_member_does_not_duplicate_org_membership(self):
        admin = await self._client_for("orgadmin543")
        before_rows = self._org_rows(self.existing_org_member)
        self.assertEqual(len(before_rows), 1)
        created = await self._create_team_invite(
            admin, "tm-a", "existingmember543@example.invalid",
        )
        token = created["invite"]["token"]
        self.runner.calls.clear()
        anon = await self._anonymous()
        response = await self._accept(anon, token)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["accepted"])
        self.assertFalse(body["created_account"])
        self.assertEqual(body["provisioning"], "applied")
        ops = [op["op"] for op in self.runner.calls[-1]["ops"]]
        self.assertEqual(ops, ["team.member.upsert"])
        after_rows = self._org_rows(self.existing_org_member)
        self.assertEqual(len(after_rows), 1, "已是组织成员不重复写组织成员关系")
        self.assertEqual(after_rows[0]["user_role"], "org_member")
        self.assertEqual(len(self._team_rows(self.existing_org_member)), 1)
        self.assertEqual(
            self._invitation(created["invitation"]["id"])["status"], "accepted",
        )

    async def test_ac1_platform_admin_org_invite_with_initial_teams_and_team_invite(self):
        root = await self._client_for("root")
        # 平台超管组织邀请带初始团队
        created = await self._create_org_invite(
            root, "org-a", "orginvite543@example.invalid",
            initial_team_ids=["tm-a", "tm-a2"],
        )
        token = created["invite"]["token"]
        self.runner.calls.clear()
        anon = await self._anonymous()
        response = await self._accept(
            anon, token, password=TEST_PASSWORD, display_name="组织邀请",
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["provisioning"], "applied")
        account = self.store.find_account_by_email("orginvite543@example.invalid")
        self.assertIsNotNone(account)
        self.assertEqual(
            [op["op"] for op in self.runner.calls[-1]["ops"]],
            ["org.member.upsert", "team.member.upsert", "team.member.upsert"],
        )
        self.assertEqual(len(self._org_rows(account["id"])), 1)
        self.assertEqual(len(self._team_rows(account["id"], "tm-a")), 1)
        self.assertEqual(len(self._team_rows(account["id"], "tm-a2")), 1)

        # 平台超管团队邀请新邮箱
        created2 = await self._create_team_invite(
            root, "tm-a", "rootteam543@example.invalid",
        )
        self.runner.calls.clear()
        anon2 = await self._anonymous()
        response2 = await self._accept(
            anon2, created2["invite"]["token"], password=TEST_PASSWORD, display_name="超管邀请",
        )
        self.assertEqual(response2.status_code, 200, response2.text)
        self.assertEqual(response2.json()["provisioning"], "applied")
        account2 = self.store.find_account_by_email("rootteam543@example.invalid")
        self.assertIsNotNone(account2)
        self.assertEqual(
            [op["op"] for op in self.runner.calls[-1]["ops"]],
            ["org.member.upsert", "team.member.upsert"],
        )
        self.assertEqual(len(self._org_rows(account2["id"])), 1)
        self.assertEqual(len(self._team_rows(account2["id"])), 1)

    async def test_ac1_sso_auto_accept_provisions_org_and_team(self):
        admin = await self._client_for("orgadmin543")
        created = await self._create_team_invite(admin, "tm-a", "sso543@example.invalid")
        token = created["invite"]["token"]
        inv_id = created["invitation"]["id"]
        self.runner.calls.clear()
        identity = ProviderIdentity(
            provider="dingtalk", subject="sub-543", email="sso543@example.invalid",
            email_verified=True, display_name="SSO 用户",
        )
        result = await invitations.accept_invitation_for_identity(
            self.store, main, identity, runner=self.runner,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["provisioning"], "applied")
        self.assertEqual(result["created_account"], True)
        account = self.store.find_account_by_email("sso543@example.invalid")
        self.assertIsNotNone(account)
        self.assertEqual(
            [op["op"] for op in self.runner.calls[-1]["ops"]],
            ["org.member.upsert", "team.member.upsert"],
        )
        self.assertEqual(len(self._org_rows(account["id"])), 1)
        self.assertEqual(len(self._team_rows(account["id"])), 1)
        self.assertEqual(self._invitation(inv_id)["status"], "accepted")
        self.assertNotIn(token, json.dumps(result, ensure_ascii=False))

    async def test_ac1_token_only_in_create_or_resend_response_and_audit_clean(self):
        admin = await self._client_for("orgadmin543")
        records: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(self.format(record))

        handler = Capture()
        logging.getLogger().addHandler(handler)
        try:
            created = await self._create_team_invite(admin, "tm-a", "clean543@example.invalid")
            token = created["invite"]["token"]
            inv_id = created["invitation"]["id"]
            listed = await admin.get("/api/teams/tm-a/invitations")
            self.assertEqual(listed.status_code, 200, listed.text)
            resent = await admin.post(f"/api/teams/tm-a/invitations/{inv_id}/resend")
            self.assertEqual(resent.status_code, 200, resent.text)
            new_token = resent.json()["invite"]["token"]
            self.assertNotEqual(new_token, token)
            listed2 = await admin.get("/api/teams/tm-a/invitations")
            anon = await self._anonymous()
            accepted = await self._accept(
                anon, new_token, password=TEST_PASSWORD, display_name="清洁样本",
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)
        finally:
            logging.getLogger().removeHandler(handler)

        secrets = [token, new_token, TEST_PASSWORD]
        self.assertIn(token, created["invite"]["link"])
        self.assertIn(new_token, resent.json()["invite"]["link"])
        for label, text in (
            ("列表", listed.text),
            ("新列表", listed2.text),
            ("接受响应", accepted.text),
        ):
            self._assert_no_secret_text(text, secrets, label)
        events_text = json.dumps([dict(row) for row in self.raw_rows(
            "SELECT * FROM admin_auth_events ORDER BY rowid"
        )], ensure_ascii=False, default=str)
        self._assert_no_secret_text(events_text, secrets, "审计")
        job_text = json.dumps([dict(row) for row in self.raw_rows(
            "SELECT * FROM admin_onboarding_jobs ORDER BY rowid"
        )], ensure_ascii=False, default=str)
        self._assert_no_secret_text(job_text, secrets, "开通任务")
        self._assert_no_secret_text("\n".join(records), secrets, "日志")
        events = {row["event"] for row in self.raw_rows("SELECT event FROM admin_auth_events")}
        self.assertIn("invitation_accepted", events)
        self.assertIn("onboarding_job_applied", events)

    # ── AC-2 ────────────────────────────────────────────────────────────────

    async def test_ac2_tenant_mismatch_failure_then_recover_via_token(self):
        admin = await self._client_for("orgadmin543")
        created = await self._create_team_invite(
            admin, "tm-a", "existingmember543@example.invalid",
        )
        token = created["invite"]["token"]
        inv_id = created["invitation"]["id"]
        # 夹具：已有启用账号在身份库的租户与目标组织不一致。
        self._keys_exec(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                self.existing_org_member, "t-other", "external", "existingmember543",
                "existingmember543", "existingmember543", 1, "active",
                _utc_now_iso(), _utc_now_iso(),
            ),
        )
        org_rows_before = [dict(row) for row in self._org_rows(self.existing_org_member)]
        self.assertEqual(len(org_rows_before), 1, "夹具预置启用中的 org-a 成员关系")
        accounts_before = self._count("SELECT COUNT(*) AS n FROM admin_accounts")
        jobs_before = self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs")
        self.runner.calls.clear()
        anon = await self._anonymous()
        response = await self._accept(anon, token)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(
            response.json(),
            {
                "error": "provisioning_failed",
                "accepted": True,
                "message": PROVISIONING_FAILED_MESSAGE,
            },
        )
        invitation = self._invitation(inv_id)
        self.assertEqual(invitation["status"], "failed")
        self.assertEqual(invitation["job_last_error"], "provisioning_target_invalid")
        listed = await admin.get("/api/teams/tm-a/invitations")
        item = self._list_item(listed.json()["invitations"], inv_id)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["error"], "provisioning_target_invalid")
        self.assertEqual(
            [dict(row) for row in self._org_rows(self.existing_org_member)],
            org_rows_before,
            "失败路径不新增、不改写夹具预置的 org-a 成员关系（零写入）",
        )
        self.assertEqual(self._team_rows(self.existing_org_member), [])
        self.assertEqual(self._count("SELECT COUNT(*) AS n FROM admin_accounts"), accounts_before)
        self.assertEqual(self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs"), jobs_before + 1)
        self.assertEqual(self.runner.calls, [], "管理面预校验拒绝时不得进入网关")

        info = await self._invite_info(anon, token)
        self.assertEqual(info.status_code, 200, info.text)
        data = info.json()
        self.assertTrue(data["valid"])
        self.assertEqual(data["reason"], "retry")
        self.assertIsNone(data["account_id"])
        self.assertFalse(data["requires_password"])
        self.assertEqual(data["target_type"], "team")
        self.assertEqual(data["team_id"], "tm-a")
        self.assertEqual(data["organization_id"], "org-a")
        for private in ("login_name", "display_name", "token", "token_hash"):
            self.assertNotIn(private, data)
        self.assertNotIn(token, info.text)

        # 修复租户后同令牌重试成功，不重复建号/任务/关系。
        self._keys_exec(
            "UPDATE users SET tenant_id='t1' WHERE id=?", (self.existing_org_member,),
        )
        recovered = await self._accept(anon, token)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        body = recovered.json()
        self.assertTrue(body["accepted"])
        self.assertFalse(body["created_account"])
        self.assertEqual(body["provisioning"], "applied")
        invitation = self._invitation(inv_id)
        self.assertEqual(invitation["status"], "accepted")
        self.assertIsNone(invitation["job_last_error"])
        self.assertEqual(len(self._org_rows(self.existing_org_member)), 1)
        self.assertEqual(len(self._team_rows(self.existing_org_member)), 1)
        self.assertEqual(self._count("SELECT COUNT(*) AS n FROM admin_accounts"), accounts_before)
        self.assertEqual(self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs"), jobs_before + 1)
        self.assertEqual(
            self._count("SELECT COUNT(*) AS n FROM admin_invitations WHERE id=?", (inv_id,)), 1,
        )

    async def test_ac2_runner_failure_503_retry_info_and_same_token_recovery(self):
        admin = await self._client_for("orgadmin543")
        created = await self._create_team_invite(admin, "tm-a", "retry543@example.invalid")
        token = created["invite"]["token"]
        inv_id = created["invitation"]["id"]
        self.runner.fail = True
        anon = await self._anonymous()
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                failed = await self._accept(
                    anon, token, password=TEST_PASSWORD, display_name="重试样本",
                )
                self.assertEqual(failed.status_code, 503, failed.text)
                self.assertEqual(
                    failed.json(),
                    {
                        "error": "provisioning_failed",
                        "accepted": True,
                        "message": PROVISIONING_FAILED_MESSAGE,
                    },
                )
                self.assertNotIn(token, failed.text)
                invitation = self._invitation(inv_id)
                self.assertEqual(invitation["status"], "failed")
                self.assertEqual(invitation["job_last_error"], "provisioning_apply_failed")
                listed = await admin.get("/api/teams/tm-a/invitations")
                item = self._list_item(listed.json()["invitations"], inv_id)
                self.assertEqual(item["status"], "failed")
                self.assertEqual(item["error"], "provisioning_apply_failed")
                self.assertIsNotNone(item["error"])
                self.assertEqual(
                    self._count("SELECT COUNT(*) AS n FROM admin_accounts WHERE email=?",
                                ("retry543@example.invalid",)),
                    1,
                )
                self.assertEqual(
                    self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs"), 1,
                )
                self.assertEqual(
                    self._count("SELECT COUNT(*) AS n FROM admin_invitations WHERE id=?", (inv_id,)),
                    1,
                )
                account = self.store.find_account_by_email("retry543@example.invalid")
                self.assertEqual(self._org_rows(account["id"]), [])
                self.assertEqual(self._team_rows(account["id"]), [])

        info = await self._invite_info(anon, token)
        self.assertEqual(info.status_code, 200, info.text)
        expected_info = {
            "valid": True,
            "reason": "retry",
            "target_type": "team",
            "email": "retry543@example.invalid",
            "account_id": None,
            "organization_id": "org-a",
            "organization_name": "组织 A",
            "team_id": "tm-a",
            "team_name": "团队 A",
            "role": "user",
            "role_label": "成员",
            "initial_teams": [],
            "requires_password": False,
            "expires_at": created["invite"]["expires_at"],
        }
        self.assertEqual(info.json(), expected_info)
        self.assertNotIn(token, info.text)
        self.assertNotIn("token_hash", info.text)

        # 已消费失败邀请不受过期时间限制可重试。
        self.raw_exec(
            "UPDATE admin_invitations SET expires_at=? WHERE id=?",
            (int(time.time()) - 10, inv_id),
        )
        self.runner.fail = False
        recovered = await self._accept(anon, token)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        body = recovered.json()
        self.assertEqual(
            body,
            {
                "accepted": True,
                "created_account": True,
                "login_name": "retry543@example.invalid",
                "provisioning": "applied",
            },
        )
        account = self.store.find_account_by_email("retry543@example.invalid")
        self.assertEqual(len(self._org_rows(account["id"])), 1)
        self.assertEqual(len(self._team_rows(account["id"])), 1)
        invitation = self._invitation(inv_id)
        self.assertEqual(invitation["status"], "accepted")
        self.assertIsNone(invitation["job_last_error"])
        self.assertEqual(
            self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs"), 1,
        )
        # 接受成功后 info 回到既有 used 语义；重放幂等。
        used = await self._invite_info(anon, token)
        self.assertEqual(used.json(), {"valid": False, "reason": "used"})
        replay = await self._accept(anon, token)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), body)

    async def test_ac2_admin_retry_routes_and_platform_job_retry_recover(self):
        admin = await self._client_for("orgadmin543")
        root = await self._client_for("root")

        # 1) 团队邀请失败 → 组织管理员走新团队重试路由（仍失败保持 failed，再成功）。
        inv_id, token, _ = await self._failed_invite(
            admin, target="team", team_id="tm-a", email="teamretry543@example.invalid",
        )
        self.runner.fail = True
        still = await admin.post(f"/api/teams/tm-a/invitations/{inv_id}/retry", json={})
        self.assertEqual(still.status_code, 200, still.text)
        body = still.json()
        self.assertEqual(set(body.keys()), RETRY_RESPONSE_FIELDS)
        self.assertEqual(body["invitation_id"], inv_id)
        self.assertEqual(body["provisioning"], "failed")
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "provisioning_apply_failed")
        self.assertTrue(body["retryable"])
        self.assertEqual(body["invitation_status"], "failed")
        self.assertNotIn(token, still.text)
        self.assertEqual(self._invitation(inv_id)["status"], "failed")
        listed = await admin.get("/api/teams/tm-a/invitations")
        self.assertEqual(
            self._list_item(listed.json()["invitations"], inv_id)["status"], "failed",
        )
        self.runner.fail = False
        calls_before = len(self.runner.calls)
        ok = await admin.post(f"/api/teams/tm-a/invitations/{inv_id}/retry", json={})
        self.assertEqual(ok.status_code, 200, ok.text)
        body = ok.json()
        self.assertEqual(set(body.keys()), RETRY_RESPONSE_FIELDS)
        self.assertEqual(body["invitation_id"], inv_id)
        self.assertEqual(body["provisioning"], "applied")
        self.assertTrue(body["ok"])
        self.assertIsNone(body["error"])
        self.assertFalse(body["retryable"])
        self.assertEqual(body["invitation_status"], "accepted")
        self.assertNotIn("token", body)
        self.assertNotIn("email", body)
        self.assertEqual(len(self.runner.calls), calls_before + 1)
        invitation = self._invitation(inv_id)
        self.assertEqual(invitation["status"], "accepted")
        self.assertIsNone(invitation["job_last_error"])
        account = self.store.find_account_by_email("teamretry543@example.invalid")
        self.assertEqual(len(self._org_rows(account["id"])), 1)
        self.assertEqual(len(self._team_rows(account["id"])), 1)
        # 已接受幂等：不再调用网关、不产生新记录。
        again = await admin.post(f"/api/teams/tm-a/invitations/{inv_id}/retry")
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json(), body)
        self.assertEqual(len(self.runner.calls), calls_before + 1)
        self.assertEqual(
            self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs"), 1,
        )
        self.assertEqual(
            self._count("SELECT COUNT(*) AS n FROM admin_invitations WHERE id=?", (inv_id,)), 1,
        )
        audits = [
            row for row in self.raw_rows(
                "SELECT * FROM admin_auth_events WHERE event='invitation_job_retried' ORDER BY rowid"
            )
            if json.loads(row["detail"] or "{}").get("invitation_id") == inv_id
        ]
        self.assertGreaterEqual(len(audits), 1)
        self.assertEqual(audits[-1]["actor_id"], self.org_admin_a)
        detail = json.loads(audits[-1]["detail"])
        self.assertEqual(detail["invitation_id"], inv_id)
        self.assertEqual(detail["provisioning"], "applied")

        # 2) 组织邀请带初始团队失败 → 组织管理员走新组织重试路由成功。
        org_inv_id, org_token, _ = await self._failed_invite(
            admin, target="organization", org_id="org-a",
            email="orgretry543@example.invalid", initial_team_ids=["tm-a"],
        )
        org_retry = await admin.post(
            f"/api/organizations/org-a/invitations/{org_inv_id}/retry", json={"ignored": True},
        )
        self.assertEqual(org_retry.status_code, 200, org_retry.text)
        self.assertEqual(set(org_retry.json().keys()), RETRY_RESPONSE_FIELDS)
        self.assertEqual(org_retry.json()["provisioning"], "applied")
        self.assertEqual(org_retry.json()["invitation_status"], "accepted")
        self.assertEqual(self._invitation(org_inv_id)["status"], "accepted")
        org_account = self.store.find_account_by_email("orgretry543@example.invalid")
        self.assertEqual(len(self._org_rows(org_account["id"])), 1)
        self.assertEqual(len(self._team_rows(org_account["id"])), 1)
        self.assertNotIn(org_token, org_retry.text)

        # 3) 平台超管既有任务重试接口仍可重试失败邀请任务。
        platform_inv_id, platform_token, _ = await self._failed_invite(
            admin, target="team", team_id="tm-a", email="platformretry543@example.invalid",
        )
        job = self.raw_rows(
            "SELECT id FROM admin_onboarding_jobs WHERE source_kind='invitation' AND source_id=?",
            (platform_inv_id,),
        )[0]
        platform_retry = await root.post(f"/api/onboarding/jobs/{job['id']}/retry")
        self.assertEqual(platform_retry.status_code, 200, platform_retry.text)
        body = platform_retry.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["provisioning"], "applied")
        self.assertEqual(body["invitation_status"], "accepted")
        self.assertEqual(self._invitation(platform_inv_id)["status"], "accepted")
        self.assertNotIn(platform_token, platform_retry.text)

    async def test_ac2_applying_running_task_returns_pending_without_replay(self):
        admin = await self._client_for("orgadmin543")
        inv_id, token, _ = await self._failed_invite(
            admin, target="team", team_id="tm-a", email="applying543@example.invalid",
        )
        self.raw_exec(
            "UPDATE admin_onboarding_jobs SET status='running', lease_until=? WHERE source_id=?",
            (int(time.time()) + 3600, inv_id),
        )
        calls_before = len(self.runner.calls)
        response = await admin.post(f"/api/teams/tm-a/invitations/{inv_id}/retry")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(set(body.keys()), RETRY_RESPONSE_FIELDS)
        self.assertEqual(body["provisioning"], "pending")
        self.assertFalse(body["ok"])
        self.assertTrue(body["retryable"])
        self.assertEqual(body["invitation_status"], "applying")
        self.assertEqual(len(self.runner.calls), calls_before)
        self.assertNotIn(token, response.text)

    async def test_ac2_retry_rejects_unconsumed_revoked_expired_zero_change(self):
        admin = await self._client_for("orgadmin543")
        # 未消费待接受
        pending = await self._create_team_invite(admin, "tm-a", "pending543@example.invalid")
        pending_id = pending["invitation"]["id"]
        # 已撤销
        revoked = await self._create_team_invite(admin, "tm-a", "revoked543@example.invalid")
        revoked_id = revoked["invitation"]["id"]
        revoke = await admin.post(f"/api/teams/tm-a/invitations/{revoked_id}/revoke")
        self.assertEqual(revoke.status_code, 200, revoke.text)
        # 未消费已过期
        expired = await self._create_team_invite(admin, "tm-a", "expired543@example.invalid")
        expired_id = expired["invitation"]["id"]
        self.raw_exec(
            "UPDATE admin_invitations SET expires_at=? WHERE id=?",
            (int(time.time()) - 10, expired_id),
        )
        org_pending = await self._create_org_invite(
            admin, "org-a", "orgpending543@example.invalid",
        )
        org_pending_id = org_pending["invitation"]["id"]

        calls_before = len(self.runner.calls)
        for path in (
            f"/api/teams/tm-a/invitations/{pending_id}/retry",
            f"/api/teams/tm-a/invitations/{revoked_id}/retry",
            f"/api/teams/tm-a/invitations/{expired_id}/retry",
            f"/api/organizations/org-a/invitations/{org_pending_id}/retry",
        ):
            with self.subTest(path=path):
                response = await admin.post(path)
                self.assertEqual(response.status_code, 409, response.text)
                body = response.json()
                self.assertEqual(body["error"], "invite_state_conflict")
                self.assertIn("message", body)
        self.assertEqual(len(self.runner.calls), calls_before)
        self.assertEqual(
            self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs"), 0,
        )
        self.assertEqual(
            self._count(
                "SELECT COUNT(*) AS n FROM admin_accounts WHERE email IN "
                "('pending543@example.invalid','revoked543@example.invalid','expired543@example.invalid','orgpending543@example.invalid')"
            ),
            0,
        )

        # 已撤销与未消费过期仍不可接受且零变化；文案保留 / 统一。
        anon = await self._anonymous()
        revoked_accept = await self._accept(anon, revoked["invite"]["token"], password=TEST_PASSWORD)
        self.assertEqual(revoked_accept.status_code, 400, revoked_accept.text)
        self.assertEqual(revoked_accept.json()["error"], "invite_invalid")
        self.assertEqual(revoked_accept.json()["message"], UNIFIED_INVITE_INVALID)
        expired_accept = await self._accept(anon, expired["invite"]["token"], password=TEST_PASSWORD)
        self.assertEqual(expired_accept.status_code, 400, expired_accept.text)
        self.assertEqual(expired_accept.json()["error"], "invite_expired")
        self.assertEqual(expired_accept.json()["message"], INVITE_EXPIRED_MESSAGE)
        self.assertIsNone(self._invitation(pending_id)["consumed_at"])
        self.assertIsNone(self._invitation(expired_id)["consumed_at"])

    async def test_ac2_second_op_invalid_zero_write_and_ordered_management_check(self):
        # 管理面按顺序累计：逆序（团队在前）拒绝，顺序（组织在前）通过。
        self._keys_exec(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status, created_at, updated_at) "
            "VALUES ('u-order543','t1','internal','u-order543','u-order543','u-order543',1,'active',?,?)",
            (_utc_now_iso(), _utc_now_iso()),
        )
        user_id = "u-order543"
        org_op = {
            "op": "org.member.upsert", "user_id": user_id, "organization_id": "org-a",
            "user_role": "org_member", "enabled": True,
        }
        team_op = {
            "op": "team.member.upsert", "team_id": "tm-a", "user_id": user_id,
            "role": "user", "enabled": True,
        }
        ordered = await change_flow.apply_onboarding_identity_ops(
            [org_op, team_op], source_kind="invitation", source_id="order-ok",
            idempotency_key="invitation:order-ok", runner=self.runner,
        )
        self.assertTrue(ordered["ok"], ordered)
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(len(self._org_rows(user_id)), 1)
        self.assertEqual(len(self._team_rows(user_id)), 1)

        # 新的用户验证逆序与「第二个操作非法」都零写入。
        self.runner.calls.clear()
        self._keys_exec(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status, created_at, updated_at) "
            "VALUES ('u-ghost543','t1','internal','u-ghost543','u-ghost543','u-ghost543',1,'active',?,?)",
            (_utc_now_iso(), _utc_now_iso()),
        )
        ghost_org = {
            "op": "org.member.upsert", "user_id": "u-ghost543", "organization_id": "org-a",
            "user_role": "org_member", "enabled": True,
        }
        ghost_team = {
            "op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-ghost543",
            "role": "user", "enabled": True,
        }
        reversed_result = await change_flow.apply_onboarding_identity_ops(
            [ghost_team, ghost_org], source_kind="invitation", source_id="order-rev",
            idempotency_key="invitation:order-rev", runner=self.runner,
        )
        self.assertFalse(reversed_result["ok"])
        self.assertEqual(reversed_result["error"], "identity_scope_invalid")
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self._org_rows("u-ghost543"), [])
        self.assertEqual(self._team_rows("u-ghost543"), [])

        # enabled=false 的组织操作不构成有效启用组织成员，后接团队仍拒。
        disabled_org = {**ghost_org, "enabled": False}
        disabled_result = await change_flow.apply_onboarding_identity_ops(
            [disabled_org, ghost_team], source_kind="invitation", source_id="order-disabled",
            idempotency_key="invitation:order-disabled", runner=self.runner,
        )
        self.assertFalse(disabled_result["ok"])
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self._org_rows("u-ghost543"), [])
        self.assertEqual(self._team_rows("u-ghost543"), [])

        # 同文档第二个操作非法（引用不存在/范围非法/字段非法）：整份零写入。
        bad_cases = [
            (
                "missing-target",
                [ghost_org, {**ghost_team, "team_id": "tm-missing"}],
                "identity_scope_invalid",
            ),
            (
                "bad-field",
                [ghost_org, {**ghost_team, "role": "bogus"}],
                "identity_scope_invalid",
            ),
            (
                "unsupported-field",
                [ghost_org, {**ghost_team, "extra_field": "x"}],
                "unsupported_provision_op",
            ),
        ]
        for label, ops, expected_error in bad_cases:
            with self.subTest(case=label):
                result = await change_flow.apply_onboarding_identity_ops(
                    ops, source_kind="invitation", source_id=f"second-{label}",
                    idempotency_key=f"invitation:second-{label}", runner=self.runner,
                )
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["error"], expected_error)
                self.assertEqual(self.runner.calls, [])
                self.assertEqual(self._org_rows("u-ghost543"), [])
                self.assertEqual(self._team_rows("u-ghost543"), [])

    # ── AC-3 ────────────────────────────────────────────────────────────────

    async def test_ac3_retry_route_permission_and_scope_matrix(self):
        org_admin = await self._client_for("orgadmin543")
        org_admin_b = await self._client_for("orgadminb543")
        team_admin = await self._client_for("teamadmin543")
        internal_team_admin = await self._client_for("internalteam543")
        standalone_admin = await self._client_for("standalone543")
        plain_member = await self._client_for("member543")
        root = await self._client_for("root")

        # 有实际组织管理范围的组织管理员：团队/组织重试均成功。
        team_inv_id, _, _ = await self._failed_invite(
            org_admin, target="team", team_id="tm-a", email="matrix-orgadmin-team543@example.invalid",
        )
        response = await org_admin.post(f"/api/teams/tm-a/invitations/{team_inv_id}/retry")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["provisioning"], "applied")
        org_inv_id, _, _ = await self._failed_invite(
            org_admin, target="organization", org_id="org-a",
            email="matrix-orgadmin-org543@example.invalid", initial_team_ids=[],
        )
        response = await org_admin.post(f"/api/organizations/org-a/invitations/{org_inv_id}/retry")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["provisioning"], "applied")

        # 组织来源团队管理员与内部成员来源团队管理员：本团队重试成功。
        for login, client, email in (
            ("org-source", team_admin, "matrix-teamanager543@example.invalid"),
            ("internal-source", internal_team_admin, "matrix-internal543@example.invalid"),
        ):
            with self.subTest(actor=login):
                inv_id, _, _ = await self._failed_invite(
                    org_admin, target="team", team_id="tm-a", email=email,
                )
                response = await client.post(f"/api/teams/tm-a/invitations/{inv_id}/retry")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["ok"])
                self.assertEqual(response.json()["provisioning"], "applied")
                self.assertEqual(self._invitation(inv_id)["status"], "accepted")

        # 平台超管可走新路由。
        root_inv_id, _, _ = await self._failed_invite(
            org_admin, target="team", team_id="tm-a", email="matrix-root543@example.invalid",
        )
        response = await root.post(f"/api/teams/tm-a/invitations/{root_inv_id}/retry")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["provisioning"], "applied")

        # 独立团队管理员：不加入 #142 中间件例外，403 no_binding 零变化。
        standalone_inv = await self._create_team_invite(
            root, "tm-standalone", "matrix-standalone543@example.invalid",
        )
        standalone_id = standalone_inv["invitation"]["id"]
        before = self._invitation(standalone_id)["status"]
        for path in (
            f"/api/teams/tm-standalone/invitations/{standalone_id}/retry",
            f"/api/teams/tm-a/invitations/{team_inv_id}/retry",
        ):
            with self.subTest(standalone_path=path):
                denied = await standalone_admin.post(path)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "forbidden")
                self.assertEqual(denied.json().get("action"), "team.invite")
                self.assertEqual(denied.json().get("reason"), "no_binding")
        self.assertEqual(self._invitation(standalone_id)["status"], before)

        # 无写权限普通成员：团队路由 handler 403 out_of_scope；组织路由中间件 403 forbidden。
        denied_team = await plain_member.post(
            f"/api/teams/tm-a/invitations/{root_inv_id}/retry",
        )
        self.assertEqual(denied_team.status_code, 403, denied_team.text)
        self.assertEqual(denied_team.json().get("error"), "out_of_scope")
        denied_org = await plain_member.post(
            f"/api/organizations/org-a/invitations/{org_inv_id}/retry",
        )
        self.assertEqual(denied_org.status_code, 403, denied_org.text)
        self.assertEqual(denied_org.json().get("error"), "forbidden")
        self.assertEqual(denied_org.json().get("action"), "org.invite")

        # 跨组织管理员：越权 403 out_of_scope 零变化。
        cross_inv_id, _, _ = await self._failed_invite(
            org_admin, target="team", team_id="tm-a", email="matrix-cross543@example.invalid",
        )
        for path in (
            f"/api/teams/tm-a/invitations/{cross_inv_id}/retry",
            f"/api/organizations/org-a/invitations/{org_inv_id}/retry",
        ):
            with self.subTest(cross_path=path):
                denied = await org_admin_b.post(path)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "out_of_scope")
        cross_org = await org_admin_b.post(
            f"/api/organizations/org-a/invitations/inv_missing_543/retry",
        )
        self.assertEqual(cross_org.status_code, 403, cross_org.text)
        self.assertEqual(cross_org.json().get("error"), "out_of_scope")

        # 目标不匹配/不存在：统一 404 invite_not_found 同响应，不泄露存在性。
        other_team_inv = await self._create_team_invite(
            org_admin, "tm-a2", "matrix-otherteam543@example.invalid",
        )
        other_team_id = other_team_inv["invitation"]["id"]
        org_inv_other = await self._create_org_invite(
            org_admin, "org-a", "matrix-otherorg543@example.invalid",
        )
        org_inv_other_id = org_inv_other["invitation"]["id"]
        not_found_bodies = []
        for path in (
            f"/api/teams/tm-a/invitations/inv_missing_543/retry",
            f"/api/teams/tm-a/invitations/{other_team_id}/retry",
            f"/api/teams/tm-a/invitations/{org_inv_other_id}/retry",
        ):
            with self.subTest(not_found_path=path):
                missing = await org_admin.post(path)
                self.assertEqual(missing.status_code, 404, missing.text)
                self.assertEqual(missing.json().get("error"), "invite_not_found")
                not_found_bodies.append(missing.json())
        self.assertTrue(all(item == not_found_bodies[0] for item in not_found_bodies))
        not_found_org = await org_admin.post(
            f"/api/organizations/org-a/invitations/{other_team_id}/retry",
        )
        self.assertEqual(not_found_org.status_code, 404, not_found_org.text)
        self.assertEqual(not_found_org.json().get("error"), "invite_not_found")
        self.assertEqual(not_found_org.json(), not_found_bodies[0])
        # 拒绝不改状态、不写重试审计、不产生任务。
        self.assertEqual(self._invitation(other_team_id)["status"], "pending")
        self.assertEqual(self._invitation(org_inv_other_id)["status"], "pending")
        self.assertEqual(
            self._count(
                "SELECT COUNT(*) AS n FROM admin_onboarding_jobs WHERE source_id IN (?,?)",
                (other_team_id, org_inv_other_id),
            ),
            0,
        )

        # 平台超管既有任务重试仍仅平台超管：组织管理员/团队管理员 403 forbidden。
        for client in (org_admin, team_admin):
            with self.subTest(platform_retry_denied=client is org_admin):
                job_row = self.raw_rows(
                    "SELECT id FROM admin_onboarding_jobs WHERE source_kind='invitation' AND source_id=?",
                    (cross_inv_id,),
                )[0]
                denied = await client.post(f"/api/onboarding/jobs/{job_row['id']}/retry")
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "forbidden")
                self.assertEqual(denied.json().get("action"), "onboarding.write")
        self.assertEqual(self._invitation(cross_inv_id)["status"], "failed")

    async def test_ac3_disabled_account_org_team_rejections_unified_copy_zero_change(self):
        admin = await self._client_for("orgadmin543")
        # 停用账号：创建允许（既有资格规则），接受侧消费前拒绝，不消耗邀请、不新建账号。
        created = await self._create_team_invite(
            admin, "tm-a", "disabled543@example.invalid",
        )
        token = created["invite"]["token"]
        inv_id = created["invitation"]["id"]
        anon = await self._anonymous()
        info = await self._invite_info(anon, token)
        self.assertEqual(info.status_code, 200, info.text)
        self.assertEqual(info.json(), {"valid": False, "reason": "invalid"})
        accounts_before = self._count("SELECT COUNT(*) AS n FROM admin_accounts")
        jobs_before = self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs")
        rejected = await self._accept(anon, token, password=TEST_PASSWORD, display_name="停用账号")
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(
            rejected.json(),
            {"error": "invite_invalid", "message": UNIFIED_INVITE_INVALID},
        )
        self.assertIsNone(self._invitation(inv_id)["consumed_at"])
        self.assertEqual(self._invitation(inv_id)["status"], "pending")
        self.assertEqual(self._count("SELECT COUNT(*) AS n FROM admin_accounts"), accounts_before)
        self.assertEqual(self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs"), jobs_before)
        self.assertEqual(self._org_rows(self.disabled_account), [])
        self.assertEqual(self._team_rows(self.disabled_account), [])
        self.assertEqual(
            self.raw_rows(
                "SELECT status FROM admin_accounts WHERE id=?", (self.disabled_account,),
            )[0]["status"],
            "disabled",
        )

        # 无效令牌与已撤销同文案。
        for token_value in (None, "", "bogus-token-543"):
            with self.subTest(invalid_token=token_value):
                payload = {} if token_value is None else {"token": token_value}
                response = await anon.post(
                    "/api/auth/invite/accept",
                    json={**payload, "password": TEST_PASSWORD},
                )
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(
                    response.json(),
                    {"error": "invite_invalid", "message": UNIFIED_INVITE_INVALID},
                )

        # 停用组织/团队：创建 403 out_of_scope；接受侧 invite_invalid 零变化。
        for kind, target_id in (("organization", "org-off"), ("team", "tm-off")):
            with self.subTest(disabled_target=kind):
                denied = await admin.post(
                    f"/api/{'organizations' if kind == 'organization' else 'teams'}/{target_id}/invitations",
                    json={"email": "disabled-target543@example.invalid", "role": "org_member" if kind == "organization" else "user"},
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "out_of_scope")
        # 先在启用状态创建，再停用后接受，验证接受侧零变化。
        org_inv = await self._create_org_invite(
            admin, "org-a", "offafter543@example.invalid",
        )
        team_inv = await self._create_team_invite(
            admin, "tm-a", "offafterteam543@example.invalid",
        )
        self._keys_exec("UPDATE organizations SET enabled=0 WHERE id='org-a'")
        self._keys_exec("UPDATE teams SET enabled=0 WHERE id='tm-a'")
        try:
            for payload in (org_inv, team_inv):
                with self.subTest(disabled_after_creation=payload["invitation"]["target_type"]):
                    response = await self._accept(
                        anon, payload["invite"]["token"], password=TEST_PASSWORD,
                    )
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertEqual(
                        response.json(),
                        {"error": "invite_invalid", "message": UNIFIED_INVITE_INVALID},
                    )
                    row = self._invitation(payload["invitation"]["id"])
                    self.assertIsNone(row["consumed_at"])
                    self.assertEqual(row["status"], "pending")
        finally:
            self._keys_exec("UPDATE organizations SET enabled=1 WHERE id='org-a'")
            self._keys_exec("UPDATE teams SET enabled=1 WHERE id='tm-a'")
        self.assertEqual(self._count("SELECT COUNT(*) AS n FROM admin_accounts"), accounts_before)
        self.assertEqual(self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs"), jobs_before)

    async def test_ac3_team_admin_without_org_scope_and_standalone_qualifications_unchanged(self):
        admin = await self._client_for("orgadmin543")
        team_admin = await self._client_for("teamadmin543")
        standalone = await self._client_for("standalone543")
        root = await self._client_for("root")

        # 无实际组织管理范围团队管理员（含独立团队）邀请新邮箱/停用账号/非组织成员按 #142 拒绝零变化。
        existing_org_member_invite = await self._create_team_invite(
            root, "tm-standalone", "existingmember543@example.invalid",
        )
        self.assertEqual(existing_org_member_invite["invitation"]["status"], "pending")
        before_invites = self._count("SELECT COUNT(*) AS n FROM admin_invitations")
        for client, team_id, email in (
            (team_admin, "tm-a", "new-teamadmin543@example.invalid"),
            (team_admin, "tm-a", "disabled543@example.invalid"),
            (team_admin, "tm-a", "noorg543@example.invalid"),
            (standalone, "tm-standalone", "new-standalone543@example.invalid"),
            (standalone, "tm-standalone", "disabled543@example.invalid"),
        ):
            with self.subTest(team_id=team_id, email=email):
                denied = await client.post(
                    f"/api/teams/{team_id}/invitations",
                    json={"email": email, "role": "user"},
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "out_of_scope")
        self.assertEqual(self._count("SELECT COUNT(*) AS n FROM admin_invitations"), before_invites)

        # 独立团队管理员可邀请已有启用账号，接受后只写团队关系、不写组织关系；接受后团队管理员可重试？独立团队无重试例外见矩阵用例。
        standalone_created = await standalone.post(
            "/api/teams/tm-standalone/invitations",
            json={"email": "noorg543@example.invalid", "role": "user"},
        )
        self.assertEqual(standalone_created.status_code, 200, standalone_created.text)
        token = standalone_created.json()["invite"]["token"]
        inv_id = standalone_created.json()["invitation"]["id"]
        anon = await self._anonymous()
        accepted = await self._accept(anon, token)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["provisioning"], "applied")
        self.assertEqual(self._org_rows(self.non_org_member), [])
        self.assertEqual(len(self._team_rows(self.non_org_member, "tm-standalone")), 1)
        self.assertEqual(self._invitation(inv_id)["status"], "accepted")

        # 停用组织/团队创建 403（组织管理员同样）。
        for path in (
            "/api/organizations/org-off/invitations",
            "/api/teams/tm-off/invitations",
        ):
            with self.subTest(path=path):
                denied = await admin.post(path, json={"email": "x543@example.invalid", "role": "org_member"})
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "out_of_scope")

    async def test_ac3_route_classification_permission_matrix_and_chat_unchanged(self):
        # 新重试路由仅挂在既有动作下，不新动作。
        self.assertEqual(
            perm.classify_route("POST", "/api/teams/tm-a/invitations/inv-1/retry"),
            ("action", "team.invite"),
        )
        self.assertEqual(
            perm.classify_route("POST", "/api/organizations/org-a/invitations/inv-1/retry"),
            ("action", "org.invite"),
        )
        # 动作集合与矩阵判定口径不变（按既有动作动态读取，不硬编码易漂移全集）。
        self.assertIn("team.invite", perm.ACTIONS)
        self.assertIn("org.invite", perm.ACTIONS)
        self.assertNotIn("invite.retry", perm.ACTIONS)
        expected_matrix = {
            ("org.invite", "platform_admin", False): True,
            ("org.invite", "org_admin", True): True,
            ("org.invite", "org_admin", False): False,
            ("org.invite", "org_member", True): False,
            ("org.invite", "internal_member", True): False,
            ("org.invite", "ops", False): False,
            ("team.invite", "platform_admin", False): True,
            ("team.invite", "org_admin", True): True,
            ("team.invite", "org_member", True): True,
            ("team.invite", "internal_member", True): True,
            ("team.invite", "org_member", False): False,
            ("team.invite", "internal_member", False): False,
            ("team.invite", "plain_unknown", True): False,
        }
        for (action, role, bound), allowed in expected_matrix.items():
            with self.subTest(action=action, role=role, bound=bound):
                decision = perm.evaluate(role, action, bound=bound)
                self.assertEqual(decision.allowed, allowed)

        # chat.use 仅内部固定四角色；组织/团队角色无对话入口；对话工具清单无邀请重试工具。
        for role in ("org_admin", "org_member", "internal_member"):
            self.assertFalse(perm.evaluate(role, "chat.use").allowed, role)
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(perm.evaluate(role, "chat.use").allowed, role)
        from server.chat import routes as chat_routes

        for role in ("platform_admin", "org_admin", "org_member", "internal_member"):
            tools = {
                item["function"]["name"] for item in chat_routes._tool_schemas(role)
            }
            # 既有对话邀请工具只有账号邀请 propose_account_invite；不新增邀请接受/重试工具。
            unexpected = sorted(
                name for name in tools
                if ("invite" in name or "retry" in name) and name != "propose_account_invite"
            )
            self.assertEqual(unexpected, [], f"{role} 不应出现邀请重试对话工具：{tools}")
        admin = await self._client_for("orgadmin543")
        chat = await admin.get("/api/chat/info")
        self.assertEqual(chat.status_code, 403, chat.text)
        self.assertEqual(chat.json().get("action"), "chat.use")

    # ── AC-4 ────────────────────────────────────────────────────────────────

    def _old_keys_db(self, path: Path, *, drop_table: str | None = None) -> None:
        src = sqlite3.connect(self.keys_db)
        dst = sqlite3.connect(path)
        try:
            src.backup(dst)
            if drop_table:
                dst.execute(f"DROP TABLE {drop_table}")
            dst.commit()
        finally:
            dst.close()
            src.close()

    async def test_ac4_old_identity_db_accept_info_and_sso_fail_closed(self):
        admin = await self._client_for("orgadmin543")
        created = await self._create_team_invite(admin, "tm-a", "olddb543@example.invalid")
        token = created["invite"]["token"]
        inv_id = created["invitation"]["id"]
        old_db = Path(self.tmp.name) / "old-keys-543.db"
        # 缺新身份模型表：identity_model_not_ready 前置失败关闭，不消费、不建号、不建任务。
        self._old_keys_db(old_db, drop_table="agents")
        accounts_before = self._count("SELECT COUNT(*) AS n FROM admin_accounts")
        jobs_before = self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs")
        anon = await self._anonymous()
        with mock.patch.object(main, "KEYS_DB", str(old_db)):
            info = await self._invite_info(anon, token)
            self.assertEqual(info.status_code, 200, info.text)
            self.assertEqual(
                info.json(),
                {
                    "valid": False,
                    "reason": "unavailable",
                    "message": IDENTITY_NOT_READY_MESSAGE,
                },
            )
            self.assertNotIn(token, info.text)
            rejected = await self._accept(
                anon, token, password=TEST_PASSWORD, display_name="旧库样本",
            )
            self.assertEqual(rejected.status_code, 503, rejected.text)
            body = rejected.json()
            self.assertEqual(body["error"], "identity_model_not_ready")
            self.assertEqual(body["message"], IDENTITY_NOT_READY_MESSAGE)
            detail = body.get("detail")
            self.assertIsInstance(detail, str)
            self.assertIn("身份库还没有新身份模型表/列", detail)
            self.assertIn("agents", detail)
            self.assertIn("admin migrate --keys", detail)
            self.assertIn("补齐", detail)
            self.assertNotIn(token, rejected.text)
            self.assertNotIn(TEST_PASSWORD, rejected.text)
            row = self._invitation(inv_id)
            self.assertIsNone(row["consumed_at"])
            self.assertEqual(row["status"], "pending")
            self.assertIsNone(self.store.find_account_by_email("olddb543@example.invalid"))
            self.assertEqual(
                self._count("SELECT COUNT(*) AS n FROM admin_accounts"), accounts_before,
            )
            self.assertEqual(
                self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs"), jobs_before,
            )

            # 单点登录自动接受同样失败关闭、不消费邀请。
            identity = ProviderIdentity(
                provider="dingtalk", subject="sub-old543",
                email="olddb543@example.invalid", email_verified=True, display_name="旧库 SSO",
            )
            with self.assertRaises(invitations.InvitationError) as raised:
                await invitations.accept_invitation_for_identity(
                    self.store, main, identity, runner=self.runner,
                )
            self.assertEqual(raised.exception.code, "identity_model_not_ready")
            self.assertEqual(raised.exception.status, 503)
            self.assertIsNone(self._invitation(inv_id)["consumed_at"])
            self.assertIsNone(self.store.find_account_by_email("olddb543@example.invalid"))
            self.assertEqual(
                self._count("SELECT COUNT(*) AS n FROM admin_onboarding_jobs"), jobs_before,
            )

        # 身份库不可读同样失败关闭。
        unreadable = Path(self.tmp.name) / "unreadable-keys-543.db"
        unreadable.write_bytes(b"not a sqlite database")
        with mock.patch.object(main, "KEYS_DB", str(unreadable)):
            info = await self._invite_info(anon, token)
            self.assertEqual(info.status_code, 200, info.text)
            self.assertEqual(
                info.json(),
                {
                    "valid": False,
                    "reason": "unavailable",
                    "message": IDENTITY_NOT_READY_MESSAGE,
                },
            )
            rejected = await self._accept(anon, token, password=TEST_PASSWORD)
            self.assertEqual(rejected.status_code, 503, rejected.text)
            self.assertEqual(rejected.json()["error"], "identity_model_not_ready")
            self.assertEqual(rejected.json()["message"], IDENTITY_NOT_READY_MESSAGE)
            self.assertIsNone(self._invitation(inv_id)["consumed_at"])
            self.assertIsNone(self.store.find_account_by_email("olddb543@example.invalid"))

        # 旧账号激活邀请（target_type=account）保持既有流程，不受旧库检查影响。
        account, legacy = self.store.create_account(
            "legacy543", "internal", "Legacy 543", created_by=self.root_id, invite=True,
        )
        legacy_token = legacy["token"]
        with mock.patch.object(main, "KEYS_DB", str(old_db)):
            legacy_info = await self._invite_info(anon, legacy_token)
            self.assertEqual(legacy_info.status_code, 200, legacy_info.text)
            self.assertTrue(legacy_info.json()["valid"])
            self.assertEqual(legacy_info.json()["target_type"], "account")
            accepted = await self._accept(anon, legacy_token, password=TEST_PASSWORD)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(
                accepted.json(),
                {"activated": True, "login_name": "legacy543"},
            )
        self.assertIsNotNone(self.store.authenticate_password("legacy543", TEST_PASSWORD))
        del account

    async def test_ac4_state_audit_consistency_and_no_duplicates_or_leaks(self):
        admin = await self._client_for("orgadmin543")
        anon = await self._anonymous()
        visible_responses: list[str] = []

        # 成功接受
        success = await self._create_team_invite(admin, "tm-a", "state-success543@example.invalid")
        success_token = success["invite"]["token"]
        success_id = success["invitation"]["id"]
        ok = await self._accept(
            anon, success_token, password=TEST_PASSWORD, display_name="成功一致",
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        visible_responses.append(ok.text)
        success_account = self.store.find_account_by_email("state-success543@example.invalid")
        self.assertEqual(len(self._org_rows(success_account["id"])), 1)
        self.assertEqual(len(self._team_rows(success_account["id"])), 1)

        # 失败后管理员重试成功
        failed_id, failed_token, _ = await self._failed_invite(
            admin, target="team", team_id="tm-a", email="state-retry543@example.invalid",
        )
        retried = await admin.post(f"/api/teams/tm-a/invitations/{failed_id}/retry")
        self.assertEqual(retried.status_code, 200, retried.text)
        visible_responses.append(retried.text)
        failed_account = self.store.find_account_by_email("state-retry543@example.invalid")
        self.assertEqual(len(self._org_rows(failed_account["id"])), 1)
        self.assertEqual(len(self._team_rows(failed_account["id"])), 1)

        # 已撤销 / 已过期
        revoked = await self._create_team_invite(admin, "tm-a", "state-revoked543@example.invalid")
        revoked_id = revoked["invitation"]["id"]
        revoked_resp = await admin.post(f"/api/teams/tm-a/invitations/{revoked_id}/revoke")
        self.assertEqual(revoked_resp.status_code, 200, revoked_resp.text)
        visible_responses.append(revoked_resp.text)
        revoked_accept = await self._accept(
            anon, revoked["invite"]["token"], password=TEST_PASSWORD,
        )
        self.assertEqual(revoked_accept.status_code, 400, revoked_accept.text)
        visible_responses.append(revoked_accept.text)
        expired = await self._create_team_invite(admin, "tm-a", "state-expired543@example.invalid")
        expired_id = expired["invitation"]["id"]
        self.raw_exec(
            "UPDATE admin_invitations SET expires_at=? WHERE id=?",
            (int(time.time()) - 10, expired_id),
        )
        expired_accept = await self._accept(
            anon, expired["invite"]["token"], password=TEST_PASSWORD,
        )
        self.assertEqual(expired_accept.status_code, 400, expired_accept.text)
        visible_responses.append(expired_accept.text)

        # 状态、成员清单与审计一致。
        self.assertEqual(self._invitation(success_id)["status"], "accepted")
        self.assertIsNone(self._invitation(success_id)["job_last_error"])
        self.assertEqual(self._invitation(failed_id)["status"], "accepted")
        self.assertIsNone(self._invitation(failed_id)["job_last_error"])
        self.assertEqual(self._invitation(revoked_id)["status"], "revoked")
        self.assertEqual(self._invitation(expired_id)["status"], "expired")
        self.assertIsNone(self.store.find_account_by_email("state-revoked543@example.invalid"))
        self.assertIsNone(self.store.find_account_by_email("state-expired543@example.invalid"))
        self.assertEqual(
            self._count(
                "SELECT COUNT(*) AS n FROM admin_accounts WHERE email IN "
                "('state-success543@example.invalid','state-retry543@example.invalid')"
            ),
            2,
        )
        self.assertEqual(
            self._count(
                "SELECT COUNT(*) AS n FROM admin_onboarding_jobs WHERE source_id IN (?,?)",
                (success_id, failed_id),
            ),
            2,
        )
        events = {row["event"] for row in self.raw_rows("SELECT event FROM admin_auth_events")}
        for expected_event in (
            "invitation_accepted",
            "invitation_job_retried",
            "onboarding_job_failed",
            "onboarding_job_applied",
        ):
            self.assertIn(expected_event, events)

        # 敏感扫描：响应、审计、任务载荷与库里记录不含令牌/口令/哈希。
        secrets = [
            success_token, failed_token,
            revoked["invite"]["token"], expired["invite"]["token"], TEST_PASSWORD,
        ]
        admin_rows = (
            [dict(row) for row in self.raw_rows("SELECT * FROM admin_auth_events ORDER BY rowid")]
            + [dict(row) for row in self.raw_rows("SELECT * FROM admin_onboarding_jobs ORDER BY rowid")]
            + [dict(row) for row in self.raw_rows("SELECT * FROM admin_invitations ORDER BY rowid")]
            + [dict(row) for row in self.raw_rows("SELECT * FROM admin_accounts ORDER BY rowid")]
        )
        admin_values = json.dumps(
            [list(row.values()) for row in admin_rows], ensure_ascii=False, default=str,
        )
        self._assert_no_secret_text(admin_values, secrets, "管理库记录")
        self._assert_no_secret_text("\n".join(visible_responses), secrets, "接口响应")


if __name__ == "__main__":
    unittest.main()
