"""议题 #482：组织管理员委托与绑定范围权限（管理面接口与范围守卫）。

对应 docs/test/482-组织管理员委托与绑定范围权限.md（AC-1 至 AC-4）。
只写测试与夹具，不改实现；密钥哈希/前缀/备注均为明显测试哨兵（SENTINEL-*），不写真实口令或令牌。
临时库全部由 PortalTestBase 的 TemporaryDirectory 创建并在收尾清理；时间全部在用例内相对当前 UTC 生成。

覆盖缺口与既有能力：
- AC-1（Q1）：多组织混合角色（A 组织 org_admin + B 组织 org_member）的写动作、组织邀请、
  本组织审计/用量事件按逐组织 admin_org_ids 收紧；撤销管理员角色、internal_member 最小权限、
  失效绑定失败关闭；读取仍保留绑定范围（organizations 仍含 A/B，用量汇总按全部绑定组织）。
- AC-1（Q2）：GET /api/users 与 /api/users/{id} 的 organizations/org_ids、teams/team_ids、keys
  与 key_count/enabled_key_count 按绑定范围二次裁剪，内部不受限四角色不变。
- AC-2（Q3）：team.upsert 与 key.* 跨组织目标与不存在编号同 403 out_of_scope 同文案、零变化。
- AC-2（Q4）：/api/forms/* 仍按动作判权不收紧；org_member 提交管理写仍被范围守卫拒绝零变化。
- AC-2：绑定组织管理员在本组织完成组织成员、团队生命周期、团队成员/项目/密钥操作并留审计；
  团队只能挂本组织、不能独立或跨组织。
- AC-3：组织管理员不能改组织本身/模型上限/组织预算（403 identity.write/quota.write 零变化）；
  平台超管与成本管理员对照可成功。
- AC-4：负向角色直接提交被拒零变化、无 ChatUI；组织管理员只读本组织成员维护审计、
  跨组织审计不可见、团队生命周期审计 scope 仍为空、审计与响应无敏感信息。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests.backend.portal_fixture import PASSWORD, PortalTestBase, utc_today

HASH_SENTINEL = "SENTINEL-HASH-482-"
PREFIX_SENTINEL = "SENTINEL-PREFIX-482-"
NOTE_SENTINEL = "SENTINEL-NOTE-482-"
TAIL = "482"

ORGS = ("org-a", "org-b", "org-off")
USERS = (
    "u-shared",
    "u-a-only",
    "u-b-only",
    "u-added482",
    "u-disabled-member",
)
TEAMS = ("tm-a", "tm-a2", "tm-off", "tm-b", "tm-b2", "tm-indep")
PROJECTS = ("p-a", "p-a2", "p-b", "p-b2")
KEYS = (
    "k-a1",
    "k-a2",
    "k-a-personal",
    "k-a-teamonly",
    "k-b1",
    "k-b2",
    "k-a-other",
    "k-b-other",
    "k-b-unmanaged",
)
ALL_KEYS_U_SHARED = (
    "k-a1",
    "k-a2",
    "k-a-personal",
    "k-a-teamonly",
    "k-b1",
    "k-b2",
)


class OrgAdminScope482Tests(PortalTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.now = datetime.now(timezone.utc)
        self.plans: dict = {}
        self.admin_calls: list[dict] = []
        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None, "endpoint_count": 1}
        )
        self.record_reload = mock.AsyncMock()

        async def fake_run_admin(doc: dict, plan_only: bool):
            self.admin_calls.append({"plan_only": plan_only, "doc": json.loads(json.dumps(doc))})
            changes = self._fake_changes(doc.get("ops") or [])
            if not plan_only:
                self._fake_apply(doc, changes)
            return 0, {
                "ok": True,
                "mode": "plan" if plan_only else "apply",
                "change_id": doc.get("change_id"),
                "replayed": False,
                "exit_code": 0,
                "changes": changes,
                "errors": [],
                "reload_required": False,
            }, "", None

        self.extra_patches = [
            mock.patch.object(self.main_module(), "_run_admin", new=fake_run_admin),
            mock.patch.object(self.main_module(), "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(self.main_module(), "_record_reload", new=self.record_reload),
            mock.patch.object(self.main_module(), "_plans", self.plans),
        ]
        for patcher in self.extra_patches:
            patcher.start()

        self._seed_world()

        # 账号：内部固定角色、外部绑定账号、失效绑定账号。
        self.ops_id = self.create_internal_account("ops482", "ops")
        self.cost_id = self.create_internal_account("cost482", "cost_admin")
        self.readonly_id = self.create_internal_account("readonly482", "internal_readonly")
        self.intmember_id = self.create_internal_account("intmember482", "internal_member")
        self.intmember_teama = self.create_internal_account("intteam482", "internal_member")

        self.mixed_id = self._external("mixed482")
        self.revoked_mixed_id = self._external("revoked482")
        self.admin_a = self._external("admina482")
        self.admin_b = self._external("adminb482")
        self.member_a = self._external("membera482")
        self.teamadmin_a = self._external("teama482")
        self.no_binding_id = self._external("nobind482")
        self.perm.set_role(self.no_binding_id, "org_admin", updated_by="test")

        self._membership(self.mixed_id, "org-a", "org_admin", 1)
        self._membership(self.mixed_id, "org-b", "org_member", 1)
        self._team_member("tm-b", self.mixed_id, "admin", 1)

        self._membership(self.revoked_mixed_id, "org-a", "org_admin", 1)
        self._membership(self.revoked_mixed_id, "org-b", "org_admin", 1)

        self._membership(self.admin_a, "org-a", "org_admin", 1)
        self._membership(self.admin_b, "org-b", "org_admin", 1)
        self._membership(self.member_a, "org-a", "org_member", 1)

        self._membership(self.teamadmin_a, "org-a", "org_member", 1)
        self._team_member("tm-a", self.teamadmin_a, "admin", 1)

        self._membership(self.intmember_id, "org-a", "org_admin", 1)
        self._membership(self.intmember_teama, "org-a", "org_member", 1)
        self._team_member("tm-a", self.intmember_teama, "admin", 1)
        self._team_member("tm-a2", self.intmember_teama, "user", 1)

    async def asyncTearDown(self) -> None:
        for patcher in reversed(self.extra_patches):
            patcher.stop()
        await super().asyncTearDown()

    # ── 夹具 ───────────────────────────────────────────────────────────────

    @staticmethod
    def main_module():
        from server import main

        return main

    def _external(self, login: str) -> str:
        account, invite = self.store.create_account(login, "external", login, created_by=self.root_id)
        self.assertIsNotNone(invite)
        self.store.accept_invite(invite["token"], PASSWORD)
        return account["id"]

    def _iso(self, offset_seconds: int = 0) -> str:
        return (self.now - timedelta(seconds=offset_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _seed_world(self) -> None:
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            DELETE FROM team_memberships;
            DELETE FROM virtual_keys;
            DELETE FROM projects;
            DELETE FROM teams;
            DELETE FROM organization_memberships;
            DELETE FROM users;
            DELETE FROM organizations;
            ALTER TABLE organizations ADD COLUMN cost_center TEXT;
            ALTER TABLE organizations ADD COLUMN contact_name TEXT;
            ALTER TABLE organizations ADD COLUMN contact_email TEXT;
            ALTER TABLE organizations ADD COLUMN models TEXT;
            INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models)
                VALUES ('org-a','t1','internal',1,'研发部','CC-482-A','联系人 A','a-482@example.invalid','["m-alpha"]');
            INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models)
                VALUES ('org-b','t1','external',1,'外部组织','CC-482-B',NULL,NULL,NULL);
            INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models)
                VALUES ('org-off','t1','internal',0,'已停用组织','',NULL,NULL,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
                VALUES ('tm-a','t1','org-a','团队 A','team-a',NULL,1);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
                VALUES ('tm-a2','t1','org-a','团队 A2','team-a2',NULL,1);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
                VALUES ('tm-off','t1','org-a','停用团队',NULL,NULL,0);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
                VALUES ('tm-b','t1','org-b','团队 B','team-b',NULL,1);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
                VALUES ('tm-b2','t1','org-b','团队 B2','team-b2',NULL,1);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
                VALUES ('tm-indep','t1',NULL,'独立团队',NULL,NULL,1);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled)
                VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled)
                VALUES ('p-a2','t1','tm-a2',NULL,'项目 A2',NULL,1);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled)
                VALUES ('p-b','t1','tm-b',NULL,'项目 B',NULL,1);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled)
                VALUES ('p-b2','t1','tm-b2',NULL,'项目 B2',NULL,1);
            """
        )
        for uid, login in (
            ("u-shared", "shared482"),
            ("u-a-only", "aonly482"),
            ("u-b-only", "bonly482"),
            ("u-added482", "added482"),
            ("u-disabled-member", "disabled482"),
            ("u-ghost-482", "ghost482"),
        ):
            conn.execute(
                "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
                "VALUES (?, 't1', 'internal', ?, ?, ?, 1, 'active')",
                (uid, login, uid, uid),
            )
        conn.executemany(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
            [
                ("u-shared", "org-a", "org_member", 1),
                ("u-shared", "org-b", "org_member", 1),
                ("u-a-only", "org-a", "org_member", 1),
                ("u-b-only", "org-b", "org_member", 1),
                ("u-disabled-member", "org-a", "org_member", 0),
                ("u-ghost-482", "org-a", "org_member", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            [
                ("tm-a", "u-shared", "user", 1),
                ("tm-b", "u-shared", "admin", 1),
                ("tm-b2", "u-shared", "user", 1),
            ],
        )
        keys = [
            ("k-a1", "u-shared", "org-a", "tm-a", "p-a", 1, 0),
            ("k-a2", "u-shared", "org-a", "tm-a", "p-a", 0, 0),
            ("k-a-personal", "u-shared", "org-a", None, None, 1, 0),
            ("k-a-teamonly", "u-shared", "org-a", "tm-a", None, 1, 0),
            ("k-b1", "u-shared", "org-b", "tm-b", "p-b", 1, 0),
            ("k-b2", "u-shared", "org-b", "tm-b", "p-b", 0, 0),
            ("k-a-other", "u-a-only", "org-a", "tm-a", "p-a", 1, 0),
            ("k-b-other", "u-b-only", "org-b", "tm-b", "p-b", 1, 0),
            ("k-b-unmanaged", "u-b-only", "org-b", "tm-b2", "p-b2", 1, 0),
        ]
        for kid, uid, org, team, project, enabled, sa in keys:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at, "
                "note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account) "
                "VALUES (?, 't1', ?, ?, ?, NULL, NULL, ?, NULL, ?, ?, ?, ?, NULL, ?)",
                (
                    kid,
                    HASH_SENTINEL + kid,
                    enabled,
                    PREFIX_SENTINEL + kid,
                    NOTE_SENTINEL + kid,
                    uid,
                    org,
                    team,
                    project,
                    sa,
                ),
            )
        conn.commit()
        conn.close()

        # 登记库：admin_changes 与配额表（PortalTestBase 已建 quota_policies）。
        conn = sqlite3.connect(self.registry)
        conn.execute("DROP TABLE IF EXISTS admin_changes")
        conn.execute(
            "CREATE TABLE admin_changes ("
            "change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, source_ip TEXT NOT NULL DEFAULT '', "
            "reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]', "
            "category TEXT NOT NULL DEFAULT 'config', scope TEXT, detail TEXT NOT NULL DEFAULT '', "
            "changes_json TEXT NOT NULL DEFAULT '[]')"
        )
        conn.execute("DELETE FROM quota_policies WHERE scope_kind='org'")
        conn.execute(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_requests, "
            "limit_mode, overage_action, reason, updated_by, updated_at) "
            "VALUES ('org','org-a','month',5000000,100,'soft','alert','组织预算','root','2026-12-01T00:00:00Z')"
        )
        conn.commit()
        conn.close()

        # 管理库：认证事件与消息表由 AuthStore.initialize 建好；这里补两条组织相关认证事件。
        conn = sqlite3.connect(self.admin)
        conn.execute("DELETE FROM admin_auth_events WHERE event='login_success' AND actor_id IN ('u-a-only','u-b-only')")
        for ts, actor in ((self._iso(6000), "u-a-only"), (self._iso(5000), "u-b-only")):
            conn.execute(
                "INSERT INTO admin_auth_events (ts, event, actor_id, target_account_id, method, result, detail) "
                "VALUES (?, 'login_success', ?, ?, 'password', 'success', NULL)",
                (ts, actor, actor),
            )
        conn.commit()
        conn.close()

        # 用量库：今日日汇总、用量事件与被拒请求。
        today = utc_today().isoformat()
        conn = sqlite3.connect(self.usage)
        conn.execute("DELETE FROM usage_daily")
        conn.execute("DELETE FROM rejected_requests")
        conn.execute("DROP TABLE IF EXISTS usage_events")
        conn.execute(
            "CREATE TABLE usage_events ("
            "request_id TEXT, ts TEXT, user_id TEXT, team_id TEXT, agent_id TEXT, org_id TEXT, org_kind TEXT, "
            "subject_kind TEXT, subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT, "
            "tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER, tokens_in INTEGER, "
            "tokens_out INTEGER, cached_tokens INTEGER, usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER, "
            "mcp_tool_calls INTEGER, mcp_rounds INTEGER, upstream_attempts INTEGER, circuit_probe INTEGER, "
            "project_source TEXT, application_source TEXT, tool_source TEXT)"
        )
        conn.execute(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (today, "org-a", "internal", "p-a", "", "k-a1", "m-alpha", "p-a", "e-alpha-chat", 200, 5, 0, 0, 50, 20, 0, 0, today + "T08:00:00Z"),
        )
        conn.execute(
            "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (today, "org-b", "external", "p-b", "", "k-b1", "m-beta", "p-b", "e-beta", 200, 7, 0, 0, 70, 30, 0, 0, today + "T09:00:00Z"),
        )
        for rid, offset, org, team, project, key in (
            ("req-482-a", 7000, "org-a", "tm-a", "p-a", "k-a1"),
            ("req-482-b", 6500, "org-b", "tm-b", "p-b", "k-b1"),
        ):
            conn.execute(
                "INSERT INTO usage_events (request_id, ts, user_id, team_id, org_id, virtual_key_id, project_id, "
                "model, status_code, tokens_in, tokens_out) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (rid, self._iso(offset), "u-shared", team, org, key, project, "m-alpha", 200, 5, 2),
            )
        conn.execute(
            "INSERT INTO rejected_requests (ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail, organization_id) "
            "VALUES (?, 'rej-482-a', '/v1/chat/completions', 401, 'unknown_key', 'agw-a', '127.0.0.1', 'c-a', '{}', 'org-a')",
            (self._iso(7000),),
        )
        conn.execute(
            "INSERT INTO rejected_requests (ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail, organization_id) "
            "VALUES (?, 'rej-482-b', '/v1/chat/completions', 429, 'quota_exceeded', 'agw-b', '127.0.0.1', 'c-b', '{}', 'org-b')",
            (self._iso(6500),),
        )
        conn.commit()
        conn.close()

    # ── 数据库读写助手 ────────────────────────────────────────────────────

    def _membership(self, user_id: str, org_id: str, role: str, enabled: int) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?,?,?,?)",
            (user_id, org_id, role, enabled),
        )
        conn.commit()
        conn.close()

    def _team_member(self, team_id: str, user_id: str, role: str, enabled: int) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            (team_id, user_id, role, enabled),
        )
        conn.commit()
        conn.close()

    def _rows(self, db, sql: str, params: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def _members(self, org_id: str) -> dict[str, tuple[str, bool]]:
        return {
            row["user_id"]: (row["user_role"], bool(row["enabled"]))
            for row in self._rows(self.keys, "SELECT user_id, user_role, enabled FROM organization_memberships WHERE organization_id=?", (org_id,))
        }

    def _team(self, team_id: str) -> dict | None:
        rows = self._rows(self.keys, "SELECT * FROM teams WHERE id=?", (team_id,))
        return rows[0] if rows else None

    def _team_member_row(self, team_id: str, user_id: str) -> tuple[str, bool] | None:
        rows = self._rows(
            self.keys,
            "SELECT role, enabled FROM team_memberships WHERE team_id=? AND user_id=?",
            (team_id, user_id),
        )
        return (rows[0]["role"], bool(rows[0]["enabled"])) if rows else None

    def _project(self, project_id: str) -> dict | None:
        rows = self._rows(self.keys, "SELECT * FROM projects WHERE id=?", (project_id,))
        return rows[0] if rows else None

    def _key(self, key_id: str) -> dict | None:
        rows = self._rows(self.keys, "SELECT * FROM virtual_keys WHERE id=?", (key_id,))
        return rows[0] if rows else None

    def _org(self, org_id: str) -> dict | None:
        rows = self._rows(self.keys, "SELECT * FROM organizations WHERE id=?", (org_id,))
        return rows[0] if rows else None

    def _quota(self, kind: str, scope_id: str) -> dict | None:
        rows = self._rows(
            self.registry,
            "SELECT * FROM quota_policies WHERE scope_kind=? AND scope_id=?",
            (kind, scope_id),
        )
        return rows[0] if rows else None

    def _audit_rows(self) -> list[dict]:
        return self._rows(self.registry, "SELECT * FROM admin_changes ORDER BY rowid")

    def _snapshot(self) -> dict:
        return {
            "members": self._rows(self.keys, "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships ORDER BY user_id, organization_id"),
            "teams": self._rows(self.keys, "SELECT id, organization_id, name, enabled FROM teams ORDER BY id"),
            "team_members": self._rows(self.keys, "SELECT team_id, user_id, role, enabled FROM team_memberships ORDER BY team_id, user_id"),
            "projects": self._rows(self.keys, "SELECT id, team_id, name, enabled FROM projects ORDER BY id"),
            "keys": self._rows(self.keys, "SELECT id, enabled, note FROM virtual_keys ORDER BY id"),
            "orgs": self._rows(self.keys, "SELECT id, kind, enabled, name, cost_center, models FROM organizations ORDER BY id"),
            "quotas": self._rows(self.registry, "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id"),
        }

    # ── 网关子进程桩（按 admin apply 契约在测试内落库与审计）──────────────────

    def _fake_changes(self, ops: list) -> list[dict]:
        changes = []
        for op in ops:
            name = str(op.get("op") or "")
            if name in ("org.member.upsert", "org.member.remove"):
                uid = str(op.get("user_id") or "")
                org = str(op.get("organization_id") or "")
                row = self._rows(
                    self.keys,
                    "SELECT user_role, enabled FROM organization_memberships WHERE user_id=? AND organization_id=?",
                    (uid, org),
                )
                before = (
                    {"user_id": uid, "organization_id": org, "user_role": row[0]["user_role"], "enabled": bool(row[0]["enabled"])}
                    if row else None
                )
                after = (
                    {
                        "user_id": uid,
                        "organization_id": org,
                        "user_role": str(op.get("user_role") or "org_member"),
                        "enabled": bool(op.get("enabled", True)),
                    }
                    if name.endswith("upsert") else None
                )
                changes.append({"op": name, "id": uid + "@" + org, "before": before, "after": after})
            elif name == "team.upsert":
                tid = str(op.get("id") or "")
                row = self._team(tid)
                before = {"organization_id": row["organization_id"], "enabled": bool(row["enabled"])} if row else None
                after = {"organization_id": op.get("organization_id"), "enabled": bool(op.get("enabled", True))}
                changes.append({"op": name, "id": tid, "before": before, "after": after})
            elif name in ("team.disable", "team.enable", "team.delete"):
                tid = str(op.get("id") or "")
                row = self._team(tid)
                before = {"enabled": bool(row["enabled"])} if row else None
                after = None if name == "team.delete" else {"enabled": name == "team.enable"}
                changes.append({"op": name, "id": tid, "before": before, "after": after})
            elif name in ("team.member.upsert", "team.member.remove"):
                tid = str(op.get("team_id") or "")
                uid = str(op.get("user_id") or "")
                row = self._team_member_row(tid, uid)
                before = {"team_id": tid, "user_id": uid, "role": row[0], "enabled": row[1]} if row else None
                after = (
                    {"team_id": tid, "user_id": uid, "role": str(op.get("role") or "user"), "enabled": bool(op.get("enabled", True))}
                    if name.endswith("upsert") else None
                )
                changes.append({"op": name, "id": uid + "@" + tid, "before": before, "after": after})
            elif name == "project.upsert":
                pid = str(op.get("id") or "")
                row = self._project(pid)
                before = {"team_id": row["team_id"], "enabled": bool(row["enabled"])} if row else None
                after = {"team_id": op.get("team_id"), "enabled": bool(op.get("enabled", True))}
                changes.append({"op": name, "id": pid, "before": before, "after": after})
            elif name in ("project.disable", "project.delete"):
                pid = str(op.get("id") or "")
                row = self._project(pid)
                before = {"enabled": bool(row["enabled"])} if row else None
                after = None if name == "project.delete" else {"enabled": False}
                changes.append({"op": name, "id": pid, "before": before, "after": after})
            elif name == "key.set_note":
                kid = str(op.get("id") or "")
                row = self._key(kid)
                changes.append({"op": name, "id": kid, "before": {"note": row["note"] if row else None}, "after": {"note": op.get("note")}})
            elif name.startswith("key."):
                changes.append({"op": name, "id": str(op.get("id") or ""), "before": None, "after": {"enabled": False}})
            elif name == "org.upsert":
                oid = str(op.get("id") or "")
                row = self._org(oid)
                before = {"enabled": bool(row["enabled"]), "name": row["name"], "models": row["models"]} if row else None
                after = {
                    "enabled": bool(op.get("enabled", True)),
                    "name": op.get("name", row["name"] if row else None),
                    "models": op.get("models", row["models"] if row else None),
                }
                changes.append({"op": name, "id": oid, "before": before, "after": after})
            elif name in ("org.disable", "org.delete"):
                oid = str(op.get("id") or "")
                row = self._org(oid)
                before = {"enabled": bool(row["enabled"]), "name": row["name"]} if row else None
                after = None if name == "org.delete" else {"enabled": False}
                changes.append({"op": name, "id": oid, "before": before, "after": after})
            elif name in ("quota.upsert", "quota.remove"):
                kind = str(op.get("scope_kind") or "")
                sid = str(op.get("scope_id") or "")
                before = self._quota(kind, sid)
                changes.append({"op": name, "id": kind + ":" + sid, "before": before, "after": op if name == "quota.upsert" else None})
            else:
                changes.append({"op": name, "id": str(op.get("id") or ""), "before": None, "after": {}})
        return changes

    def _audit_scope_for(self, ops: list) -> str:
        scopes: set[str] = set()
        for op in ops:
            name = str(op.get("op") or "")
            if name.startswith("org.member."):
                org = op.get("organization_id")
                if not org:
                    raw = str(op.get("id") or "")
                    org = raw.rsplit("@", 1)[1] if "@" in raw else ""
                if org:
                    scopes.add(str(org))
            elif name.startswith("team.member."):
                team_id = str(op.get("team_id") or "")
                row = self._team(team_id)
                if row and row.get("organization_id"):
                    scopes.add(str(row["organization_id"]))
            elif name in ("org.upsert", "org.disable", "org.delete"):
                if op.get("id"):
                    scopes.add(str(op["id"]))
        return ",".join(sorted(scopes))

    def _fake_apply(self, doc: dict, changes: list) -> None:
        ops = doc.get("ops") or []
        conn = sqlite3.connect(self.keys)
        try:
            for op in ops:
                name = str(op.get("op") or "")
                if name == "org.member.upsert":
                    conn.execute(
                        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
                        "VALUES (?,?,?,?) ON CONFLICT(user_id, organization_id) DO UPDATE SET "
                        "user_role=excluded.user_role, enabled=excluded.enabled",
                        (str(op.get("user_id") or ""), str(op.get("organization_id") or ""),
                         str(op.get("user_role") or "org_member"), 1 if op.get("enabled", True) else 0),
                    )
                elif name == "org.member.remove":
                    conn.execute(
                        "DELETE FROM organization_memberships WHERE user_id=? AND organization_id=?",
                        (str(op.get("user_id") or ""), str(op.get("organization_id") or "")),
                    )
                elif name == "team.upsert":
                    conn.execute(
                        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) "
                        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET organization_id=excluded.organization_id, "
                        "name=excluded.name, team_alias=excluded.team_alias, description=excluded.description, enabled=excluded.enabled",
                        (
                            str(op.get("id") or ""), str(op.get("tenant_id") or "t1"), op.get("organization_id"),
                            op.get("name"), op.get("team_alias"), op.get("description"),
                            1 if op.get("enabled", True) else 0,
                        ),
                    )
                elif name in ("team.disable", "team.enable"):
                    conn.execute(
                        "UPDATE teams SET enabled=? WHERE id=?",
                        (1 if name == "team.enable" else 0, str(op.get("id") or "")),
                    )
                elif name == "team.delete":
                    conn.execute("DELETE FROM teams WHERE id=?", (str(op.get("id") or ""),))
                elif name == "team.member.upsert":
                    conn.execute(
                        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?) "
                        "ON CONFLICT(team_id, user_id) DO UPDATE SET role=excluded.role, enabled=excluded.enabled",
                        (str(op.get("team_id") or ""), str(op.get("user_id") or ""),
                         str(op.get("role") or "user"), 1 if op.get("enabled", True) else 0),
                    )
                elif name == "team.member.remove":
                    conn.execute(
                        "DELETE FROM team_memberships WHERE team_id=? AND user_id=?",
                        (str(op.get("team_id") or ""), str(op.get("user_id") or "")),
                    )
                elif name == "project.upsert":
                    conn.execute(
                        "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) "
                        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET team_id=excluded.team_id, "
                        "project_alias=excluded.project_alias, name=excluded.name, description=excluded.description, enabled=excluded.enabled",
                        (
                            str(op.get("id") or ""), str(op.get("tenant_id") or "t1"), op.get("team_id"),
                            op.get("project_alias"), op.get("name"), op.get("description"),
                            1 if op.get("enabled", True) else 0,
                        ),
                    )
                elif name == "project.disable":
                    conn.execute("UPDATE projects SET enabled=0 WHERE id=?", (str(op.get("id") or ""),))
                elif name == "project.delete":
                    conn.execute("DELETE FROM projects WHERE id=?", (str(op.get("id") or ""),))
                elif name == "key.set_note":
                    conn.execute(
                        "UPDATE virtual_keys SET note=? WHERE id=?",
                        (op.get("note"), str(op.get("id") or "")),
                    )
                elif name in ("key.revoke", "key.block", "key.delete"):
                    conn.execute("UPDATE virtual_keys SET enabled=0 WHERE id=?", (str(op.get("id") or ""),))
                elif name == "org.upsert":
                    existing = self._org(str(op.get("id") or ""))
                    if existing is None:
                        conn.execute(
                            "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (
                                op.get("id"), str(op.get("tenant_id") or "t1"), op.get("kind") or "internal",
                                1 if op.get("enabled", True) else 0, op.get("name"), op.get("cost_center"),
                                op.get("contact_name"), op.get("contact_email"),
                                json.dumps(op.get("models"), ensure_ascii=False) if op.get("models") is not None else None,
                            ),
                        )
                    else:
                        models = (
                            json.dumps(op.get("models"), ensure_ascii=False)
                            if op.get("models") is not None else existing.get("models")
                        )
                        conn.execute(
                            "UPDATE organizations SET kind=?, enabled=?, name=?, cost_center=?, contact_name=?, "
                            "contact_email=?, models=? WHERE id=?",
                            (
                                op.get("kind") or existing.get("kind"),
                                1 if op.get("enabled", existing.get("enabled")) else 0,
                                op.get("name") if op.get("name") is not None else existing.get("name"),
                                op.get("cost_center") if op.get("cost_center") is not None else existing.get("cost_center"),
                                op.get("contact_name") if op.get("contact_name") is not None else existing.get("contact_name"),
                                op.get("contact_email") if op.get("contact_email") is not None else existing.get("contact_email"),
                                models,
                                str(op.get("id") or ""),
                            ),
                        )
                elif name == "org.disable":
                    conn.execute("UPDATE organizations SET enabled=0 WHERE id=?", (str(op.get("id") or ""),))
                elif name == "org.delete":
                    conn.execute("DELETE FROM organizations WHERE id=?", (str(op.get("id") or ""),))
            conn.commit()
        finally:
            conn.close()
        reg = sqlite3.connect(self.registry)
        try:
            for op in ops:
                name = str(op.get("op") or "")
                if name == "quota.upsert":
                    reg.execute(
                        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_requests, "
                        "limit_mode, overage_action, reason, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(scope_kind, scope_id) DO UPDATE SET period=excluded.period, "
                        "max_amount_micros=excluded.max_amount_micros, max_requests=excluded.max_requests, "
                        "limit_mode=excluded.limit_mode, overage_action=excluded.overage_action, reason=excluded.reason",
                        (
                            str(op.get("scope_kind") or ""), str(op.get("scope_id") or ""),
                            str(op.get("period") or "month"), op.get("max_amount_micros"), op.get("max_requests"),
                            str(op.get("limit_mode") or "soft"), str(op.get("overage_action") or "alert"),
                            str(op.get("reason") or ""), str(doc.get("actor") or "root"), self._iso(),
                        ),
                    )
                elif name == "quota.remove":
                    reg.execute(
                        "DELETE FROM quota_policies WHERE scope_kind=? AND scope_id=?",
                        (str(op.get("scope_kind") or ""), str(op.get("scope_id") or "")),
                    )
            diffs = []
            for change in changes:
                before = change.get("before") or {}
                after = change.get("after") or {}
                diff = {}
                for key in set(before) | set(after):
                    if before.get(key) != after.get(key):
                        diff[key] = [before.get(key), after.get(key)]
                diffs.append({"op": change["op"], "id": change["id"], "diff": diff})
            reg.execute(
                "INSERT OR REPLACE INTO admin_changes "
                "(change_id, ts, actor, source_ip, reason, result, ops_json, category, scope, detail, changes_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(doc.get("change_id") or ""),
                    self._iso(),
                    str(doc.get("actor") or "admin"),
                    str(doc.get("source_ip") or ""),
                    str(doc.get("reason") or ""),
                    "applied",
                    json.dumps(ops, ensure_ascii=False),
                    "permission",
                    self._audit_scope_for(ops),
                    "",
                    json.dumps(diffs, ensure_ascii=False),
                ),
            )
            reg.commit()
        finally:
            reg.close()

    # ── 请求助手 ───────────────────────────────────────────────────────────

    async def _plan(self, ops: list[dict], reason: str = "测试 482"):
        return await self.client.post("/api/change/plan", json={"ops": ops, "reason": reason})

    async def _apply_plan(self, ops: list[dict], reason: str = "测试 482"):
        plan = await self._plan(ops, reason)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        token = body["change_token"]
        self.assertTrue(token, body)
        headers = None
        if body.get("reauth", {}).get("required"):
            issued = await self.client.post("/api/auth/reauth", json={"change_token": token, "password": PASSWORD})
            self.assertEqual(issued.status_code, 200, issued.text)
            headers = {"X-Reauth-Token": issued.json()["reauth_token"]}
        applied = await self.client.post("/api/change/apply", json={"change_token": token}, headers=headers)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        return applied

    @staticmethod
    def _ops_names(values) -> set[str]:
        names: set[str] = set()
        for item in values or []:
            if isinstance(item, dict):
                names.add(str(item.get("op") or ""))
            else:
                names.add(str(item))
        return names

    def _assert_no_sensitive(self, text: str) -> None:
        for needle in (
            HASH_SENTINEL,
            PREFIX_SENTINEL,
            NOTE_SENTINEL,
            PASSWORD,
            "key_hash",
            "key_prefix",
            "password_hash",
            "token_hash",
        ):
            self.assertNotIn(needle, text, "响应不得泄露敏感信息：" + needle)

    # ── AC-1（Q1）：读取、审计、认证事件、被拒请求、用量事件与时间线 ─────────

    async def test_ac1_mixed_role_admin_reads_audit_auth_events_denied_usage_and_timeline_by_admin_org(self):
        conn = sqlite3.connect(self.registry)
        for cid, offset, scope, target in (
            ("c-482-life", 9000, "", "tm-a"),
            ("c-482-a", 8000, "org-a", "u-shared@org-a"),
            ("c-482-b", 6000, "org-b", "u-shared@org-b"),
            ("c-482-ab", 4000, "org-a,org-b", "u-shared@org-a"),
        ):
            conn.execute(
                "INSERT INTO admin_changes (change_id, ts, actor, reason, result, ops_json, category, scope, changes_json) "
                "VALUES (?,?,?,'测试变更','applied',?,?,?,?)",
                (
                    cid,
                    self._iso(offset),
                    "root",
                    json.dumps([{"op": "org.member.upsert" if scope else "team.disable", "id": target}]),
                    "permission",
                    scope,
                    json.dumps([{"op": "org.member.upsert" if scope else "team.disable", "id": target}]),
                ),
            )
        conn.commit()
        conn.close()

        # 混合角色：org-a 管理员 + org-b 组织成员。
        self.use_account(self.mixed_id, "external")
        orgs = await self.client.get("/api/organizations")
        self.assertEqual(orgs.status_code, 200, orgs.text)
        self.assertEqual({row["id"] for row in orgs.json()["organizations"]}, {"org-a", "org-b"}, "绑定读取保留全部绑定组织")

        changes = (await self.client.get("/api/changes")).json()["changes"]
        change_ids = {row["change_id"] for row in changes}
        self.assertIn("c-482-a", change_ids)
        self.assertIn("c-482-ab", change_ids)
        self.assertNotIn("c-482-b", change_ids, "非管理员绑定组织的审计不可见")
        self.assertNotIn("c-482-life", change_ids, "团队生命周期审计 scope 保持空串")

        events = (await self.client.get("/api/auth/events?limit=100")).json()["events"]
        actors = {(item.get("actor_id"), item.get("target_account_id")) for item in events}
        self.assertIn(("u-a-only", "u-a-only"), actors, "管理员组织成员认证事件可见")
        self.assertNotIn(("u-b-only", "u-b-only"), actors, "非管理员绑定组织成员认证事件不可见")

        denied = (await self.client.get("/api/denied-requests?limit=100")).json()["rejected"]
        denied_ids = {row["request_id"] for row in denied}
        self.assertIn("rej-482-a", denied_ids)
        self.assertNotIn("rej-482-b", denied_ids, "非管理员绑定组织被拒请求不可见")

        usage = (await self.client.get("/api/usage/events?hours=24&limit=100")).json()
        usage_ids = {row["request_id"] for row in usage["rows"]}
        self.assertIn("req-482-a", usage_ids)
        self.assertNotIn("req-482-b", usage_ids, "usage.events.read 按 admin_org_ids 裁剪")

        summary = await self.client.get("/api/usage/summary?window_days=1")
        self.assertEqual(summary.status_code, 200, summary.text)
        self.assertEqual(summary.json()["total"], 12, "usage.summary.read 仍按全部绑定组织统计（org-a 5 + org-b 7）")

        detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(detail.status_code, 200, detail.text)
        timeline = detail.json()["timeline"]
        timeline_changes = {item.get("change_id") for item in timeline if item.get("source") == "change"}
        self.assertIn("c-482-a", timeline_changes)
        self.assertIn("c-482-ab", timeline_changes)
        self.assertNotIn("c-482-b", timeline_changes, "详情时间线变更按 admin_org_ids 过滤")
        timeline_usage = {item.get("request_id") for item in timeline if item.get("source") == "usage"}
        self.assertIn("req-482-a", timeline_usage)
        self.assertNotIn("req-482-b", timeline_usage, "详情时间线用量按 admin_org_ids 过滤")
        self._assert_no_sensitive(detail.text)

        # 对照：org-a 管理员只看 org-a；org-b 管理员只看 org-b；内部只读看全部。
        self.use_account(self.admin_a, "external")
        rows_a = {row["change_id"] for row in (await self.client.get("/api/changes")).json()["changes"]}
        self.assertIn("c-482-a", rows_a)
        self.assertNotIn("c-482-b", rows_a)
        usage_a = {row["request_id"] for row in (await self.client.get("/api/usage/events?hours=24")).json()["rows"]}
        self.assertEqual(usage_a, {"req-482-a"})

        self.use_account(self.admin_b, "external")
        rows_b = {row["change_id"] for row in (await self.client.get("/api/changes")).json()["changes"]}
        self.assertIn("c-482-b", rows_b)
        self.assertNotIn("c-482-a", rows_b)
        actors_b = {
            (item.get("actor_id"), item.get("target_account_id"))
            for item in (await self.client.get("/api/auth/events?limit=100")).json()["events"]
        }
        self.assertIn(("u-b-only", "u-b-only"), actors_b)
        self.assertNotIn(("u-a-only", "u-a-only"), actors_b)

        self.use_account(self.readonly_id, "internal")
        rows_all = {row["change_id"] for row in (await self.client.get("/api/changes")).json()["changes"]}
        self.assertTrue({"c-482-a", "c-482-b", "c-482-ab"}.issubset(rows_all), "不受限内部角色仍看全量审计")

    async def test_ac1_mixed_role_admin_writes_org_members_team_lifecycle_invites_team_admin_fallback_and_zero_change(
        self,
    ):
        self.use_account(self.mixed_id, "external")
        before = self._snapshot()
        denied_ops = [
            ("org.member.upsert 非管理员组织", [{"op": "org.member.upsert", "user_id": "u-a-only", "organization_id": "org-b", "user_role": "org_member", "enabled": True}]),
            ("org.member.remove 非管理员组织", [{"op": "org.member.remove", "user_id": "u-shared", "organization_id": "org-b"}]),
            ("team.upsert 挂非管理员组织", [{"op": "team.upsert", "id": "tm-new-482b", "organization_id": "org-b", "name": "越界团队", "enabled": True}]),
            ("team.disable 非管理员组织团队", [{"op": "team.disable", "id": "tm-b2"}]),
            ("team.enable 非管理员组织团队", [{"op": "team.enable", "id": "tm-b2"}]),
            ("team.delete 非管理员组织团队", [{"op": "team.delete", "id": "tm-b2"}]),
            ("team.member 非管理团队", [{"op": "team.member.upsert", "team_id": "tm-b2", "user_id": "u-shared", "role": "user", "enabled": True}]),
            ("project 非管理团队", [{"op": "project.upsert", "id": "p-new-482b", "team_id": "tm-b2", "name": "越界项目", "enabled": True}]),
            ("key 非管理团队", [{"op": "key.set_note", "id": "k-b-unmanaged", "note": "越界修改"}]),
        ]
        for label, ops in denied_ops:
            with self.subTest(case=label):
                response = await self._plan(ops)
                self.assertEqual(response.status_code, 403, (label, response.text))
                self.assertEqual(response.json().get("error"), "forbidden", label)
                self.assertEqual(response.json().get("reason"), "out_of_scope", label)
        self.assertEqual(self._snapshot(), before, "越权写拒绝零变化")
        self.assertEqual(self.admin_calls, [], "范围拒绝不得进入网关")

        # 组织邀请：非管理员绑定组织拒绝，本组织允许。
        denied_invite = await self.client.post(
            "/api/organizations/org-b/invitations",
            json={"email": "invite-b482@example.com", "role": "org_member"},
        )
        self.assertEqual(denied_invite.status_code, 403, denied_invite.text)
        self.assertEqual(denied_invite.json().get("error"), "out_of_scope")
        allowed_invite = await self.client.post(
            "/api/organizations/org-a/invitations",
            json={"email": "invite-a482@example.com", "role": "org_member"},
        )
        self.assertEqual(allowed_invite.status_code, 200, allowed_invite.text)
        self.assertTrue(allowed_invite.json()["invite"]["token"])

        # 团队邀请：非管理团队（tm-b2）拒绝；本组织团队允许。
        denied_team_invite = await self.client.post(
            "/api/teams/tm-b2/invitations",
            json={"email": "invite-tb2-482@example.com", "role": "user"},
        )
        self.assertEqual(denied_team_invite.status_code, 403, denied_team_invite.text)
        allowed_team_invite = await self.client.post(
            "/api/teams/tm-a/invitations",
            json={"email": "invite-ta-482@example.com", "role": "user"},
        )
        self.assertEqual(allowed_team_invite.status_code, 200, allowed_team_invite.text)

        # 本组织管理员动作：添加成员、团队成员、项目、密钥、团队生命周期允许并留审计。
        await self._apply_plan(
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}],
            "混合账号维护 A 组织成员",
        )
        self.assertEqual(self._members("org-a")["u-added482"], ("org_member", True))
        await self._apply_plan(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-added482", "role": "user", "enabled": True}],
            "混合账号维护 A 团队成员",
        )
        self.assertEqual(self._team_member_row("tm-a", "u-added482"), ("user", True))
        await self._apply_plan(
            [{"op": "team.upsert", "id": "tm-new-482a", "organization_id": "org-a", "name": "新团队", "enabled": True}],
            "混合账号新建 A 组织团队",
        )
        self.assertEqual(self._team("tm-new-482a")["organization_id"], "org-a")
        await self._apply_plan(
            [{"op": "project.upsert", "id": "p-new-482a", "team_id": "tm-a", "name": "新项目", "enabled": True}],
            "混合账号新建 A 项目",
        )
        self.assertEqual(self._project("p-new-482a")["team_id"], "tm-a")
        await self._apply_plan(
            [{"op": "key.set_note", "id": "k-a1", "note": "本组织范围修改"}],
            "混合账号修改 A 密钥备注",
        )
        self.assertEqual(self._key("k-a1")["note"], "本组织范围修改")

        # 混合账号在 org-b 的 tm-b 是团队管理员：团队成员维护按团队管理员规则放行。
        await self._apply_plan(
            [{"op": "team.member.upsert", "team_id": "tm-b", "user_id": "u-b-only", "role": "user", "enabled": True}],
            "混合账号以 B 团队管理员维护团队成员",
        )
        self.assertEqual(self._team_member_row("tm-b", "u-b-only"), ("user", True))

        # 团队生命周期审计 scope 保持空串；成员维护审计 scope 为所属组织并可见。
        rows = {row["change_id"]: row for row in self._audit_rows()}
        scopes = [row["scope"] for row in rows.values()]
        self.assertIn("org-a", scopes, "组织成员与团队成员维护审计写所属组织")
        self.assertIn("", scopes, "团队生命周期审计 scope 保持空串")
        changes = (await self.client.get("/api/changes?limit=200")).json()["changes"]
        ops_seen = {name for row in changes for name in self._ops_names(row.get("ops"))}
        self.assertIn("org.member.upsert", ops_seen)
        self.assertIn("team.member.upsert", ops_seen)
        self.assertEqual(self.gateway_reload.await_count, 0, "身份库变更不重载")

    async def test_ac1_revoked_admin_internal_member_minimal_and_invalid_binding_fail_closed(self):
        # 1) 混合账号撤销 org-b 管理员（仍保留 org-a 管理员与 org-b 绑定读取）：
        self._membership(self.revoked_mixed_id, "org-b", "org_member", 1)
        self.use_account(self.revoked_mixed_id, "external")
        revoked_denied = await self._plan(
            [{"op": "team.disable", "id": "tm-b2"}]
        )
        self.assertEqual(revoked_denied.status_code, 403, revoked_denied.text)
        self.assertEqual(revoked_denied.json().get("reason"), "out_of_scope")
        orgs = await self.client.get("/api/organizations")
        self.assertEqual(orgs.status_code, 200, orgs.text)
        self.assertEqual({row["id"] for row in orgs.json()["organizations"]}, {"org-a", "org-b"})
        org_b_audit = await self._plan(
            [{"op": "org.member.upsert", "user_id": "u-b-only", "organization_id": "org-b", "user_role": "org_member", "enabled": True}]
        )
        self.assertEqual(org_b_audit.status_code, 403, org_b_audit.text)
        org_a_plan = await self._plan(
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}]
        )
        self.assertEqual(org_a_plan.status_code, 200, org_a_plan.text)
        self.assertIsNone(org_a_plan.json().get("error"))

        # 2) 单组织管理员被撤销为组织成员：保留读取，失去管理写、邀请与审计/事件读取。
        self._membership(self.admin_a, "org-a", "org_member", 1)
        self.use_account(self.admin_a, "external")
        orgs = await self.client.get("/api/organizations")
        self.assertEqual(orgs.status_code, 200, orgs.text)
        self.assertIn("org-a", {row["id"] for row in orgs.json()["organizations"]})
        detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        for ops in (
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}],
            [{"op": "team.upsert", "id": "tm-x482", "organization_id": "org-a", "enabled": True}],
            [{"op": "team.disable", "id": "tm-a"}],
        ):
            denied = await self._plan(ops)
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(denied.json().get("reason"), "out_of_scope")
        invite = await self.client.post(
            "/api/organizations/org-a/invitations",
            json={"email": "revoked-invite@example.com", "role": "org_member"},
        )
        self.assertEqual(invite.status_code, 403, invite.text)
        for path, action in (
            ("/api/changes", "audit.read"),
            ("/api/auth/events", "audit.read"),
            ("/api/denied-requests", "audit.read"),
            ("/api/usage/events?hours=24", "usage.events.read"),
        ):
            denied = await self.client.get(path)
            self.assertEqual(denied.status_code, 403, (path, denied.text))
            self.assertEqual(denied.json().get("action"), action, path)
        member_detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(member_detail.status_code, 200, member_detail.text)
        self.assertFalse(
            [e for e in member_detail.json()["timeline"] if e.get("source") in ("change", "auth", "usage")],
            "撤销管理员后时间线不返回审计/认证/用量来源",
        )

        # 3) internal_member（即使成员关系是 org_admin）保持最小权限：可读绑定范围，不可管理/审计。
        self.use_account(self.intmember_id, "internal")
        im_orgs = await self.client.get("/api/organizations")
        self.assertEqual(im_orgs.status_code, 200, im_orgs.text)
        self.assertEqual({row["id"] for row in im_orgs.json()["organizations"]}, {"org-a"})
        for ops in (
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}],
            [{"op": "team.disable", "id": "tm-a"}],
        ):
            denied = await self._plan(ops)
            self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual((await self.client.get("/api/changes")).status_code, 403)
        self.assertEqual((await self.client.get("/api/usage/events?hours=24")).status_code, 403)

        # internal_member 团队管理员：仅本管理团队可维护团队成员，不能改团队本身/组织成员。
        self.use_account(self.intmember_teama, "internal")
        allowed = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-a-only", "role": "user", "enabled": True}]
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        lifecycle = await self._plan([{"op": "team.disable", "id": "tm-a"}])
        self.assertEqual(lifecycle.status_code, 403, lifecycle.text)
        self.assertEqual(lifecycle.json().get("reason"), "out_of_scope")

        # 4) 失效绑定失败关闭：无任何成员关系、成员关系停用、所属组织停用都看不到组织数据且写被拒零变化。
        # 按 main 合入的 #480 口径：组织目录读取失败关闭为 200 空列表，详情仍与不存在同 404。
        self.use_account(self.no_binding_id, "external")
        before = self._snapshot()
        no_bind = await self.client.get("/api/organizations")
        self.assertEqual(no_bind.status_code, 200, no_bind.text)
        self.assertEqual(no_bind.json().get("organizations"), [])
        self.assertNotIn("org-a", no_bind.text)
        denied = await self._plan(
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}]
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertIn(denied.json().get("reason"), ("no_binding", "no_role"))
        self.assertEqual(self._snapshot(), before, "无绑定写拒绝零变化")

        # 成员关系停用（外部账号无存储角色，推不出范围）
        self._membership(self.member_a, "org-a", "org_member", 0)
        before_disabled = self._snapshot()
        self.use_account(self.member_a, "external")
        disabled = await self.client.get("/api/organizations")
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(disabled.json().get("organizations"), [])
        self.assertNotIn("org-a", disabled.text)
        denied_disabled = await self._plan(
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}]
        )
        self.assertEqual(denied_disabled.status_code, 403, denied_disabled.text)
        self.assertEqual(self._snapshot(), before_disabled, "成员关系停用写拒绝零变化")

        # 所属组织停用：原管理员也立即失去范围
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organizations SET enabled=0 WHERE id='org-a'")
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.keys)
        conn.execute("INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?, 'org-off', 'org_admin', 1)", (self.admin_b,))
        conn.commit()
        conn.close()
        # admin_a 仍有启用中的 org-b 普通成员绑定（有效角色/范围），但无组织管理员权限，不能管理 org-b 团队。
        self._membership(self.admin_a, "org-b", "org_member", 1)
        before_org_off = self._snapshot()
        self.use_account(self.admin_a, "external")
        org_off = await self.client.get("/api/organizations/org-off")
        self.assertEqual(org_off.status_code, 404, org_off.text)
        ghost_off = await self.client.get("/api/organizations/org-ghost-482")
        self.assertEqual(org_off.json(), ghost_off.json(), "停用组织与不存在组织同响应")
        denied_off = await self._plan([{"op": "team.disable", "id": "tm-b2"}])
        self.assertEqual(denied_off.status_code, 403, denied_off.text)
        self.assertEqual(self._snapshot(), before_org_off, "停用组织拒绝零变化")

    # ── AC-1（Q2）：用户列表/详情嵌套关系、密钥与计数二次裁剪 ───────────────

    async def test_ac1_user_list_and_detail_nested_relations_keys_and_counts_clipped_by_scope(self):
        # 组织管理员 org-a
        self.use_account(self.admin_a, "external")
        listing = await self.client.get("/api/users")
        self.assertEqual(listing.status_code, 200, listing.text)
        self._assert_no_sensitive(listing.text)
        by_id = {row["id"]: row for row in listing.json()["users"]}
        self.assertNotIn("u-b-only", by_id, "仅属于其他组织的用户不在列表")
        shared = by_id["u-shared"]
        self.assertEqual(shared["org_ids"], ["org-a"])
        self.assertEqual(shared["team_ids"], ["tm-a"])
        self.assertEqual(shared["key_count"], 4)
        self.assertEqual(shared["enabled_key_count"], 3)
        self.assertEqual(by_id["u-a-only"]["org_ids"], ["org-a"])
        self.assertEqual(by_id["u-a-only"]["key_count"], 1)
        # #250：k-a-other 缺团队成员关系（team_member_missing），不再计入启用中
        self.assertEqual(by_id["u-a-only"]["enabled_key_count"], 0)

        detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertEqual({item["organization_id"] for item in body["organizations"]}, {"org-a"})
        self.assertEqual(body["organizations"][0]["organization_name"], "研发部")
        self.assertEqual({item["team_id"] for item in body["teams"]}, {"tm-a"})
        self.assertEqual(body["teams"][0]["team_name"], "团队 A")
        self.assertEqual({item["id"] for item in body["keys"]}, {"k-a1", "k-a2", "k-a-personal", "k-a-teamonly"})
        self.assertEqual(body["user"]["org_ids"], ["org-a"])
        self.assertEqual(body["user"]["team_ids"], ["tm-a"])
        self.assertEqual(body["user"]["key_count"], 4)
        self.assertEqual(body["user"]["enabled_key_count"], 3)
        self.assertEqual(
            set(body["keys"][0]),
            {"id", "subject_id", "enabled", "organization_id", "team_id", "project_id", "agent_id",
             "is_service_account", "status"},
            "#250：内嵌 keys 只新增只读 status，其余字段形状不变",
        )
        self.assertNotIn("org-b", detail.text)
        self.assertNotIn("tm-b", detail.text)
        self.assertNotIn("k-b1", detail.text)
        self._assert_no_sensitive(detail.text)

        # 跨组织用户与不存在用户同为 404 同响应
        cross = await self.client.get("/api/users/u-b-only")
        ghost = await self.client.get("/api/users/u-no-such-482")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(ghost.status_code, 404, ghost.text)
        self.assertEqual(cross.json(), ghost.json())
        self.assertEqual(cross.json(), {"error": "user_not_found"})

        # org_member 团队管理员：项目范围 + 本团队密钥（key_row_visible 同口径）
        self.use_account(self.teamadmin_a, "external")
        ta_detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(ta_detail.status_code, 200, ta_detail.text)
        ta_body = ta_detail.json()
        self.assertEqual({item["organization_id"] for item in ta_body["organizations"]}, {"org-a"})
        self.assertEqual({item["team_id"] for item in ta_body["teams"]}, {"tm-a"})
        self.assertEqual(
            {item["id"] for item in ta_body["keys"]},
            {"k-a1", "k-a2", "k-a-teamonly"},
            "个人密钥无项目归属且非本团队密钥不可见；本管理团队密钥可见",
        )
        self.assertEqual(ta_body["user"]["key_count"], 3)
        self.assertEqual(ta_body["user"]["enabled_key_count"], 2)
        self.assertNotIn("k-a-personal", ta_detail.text)
        self.assertNotIn("k-b1", ta_detail.text)

        # internal_member 绑定角色同样裁剪
        self.use_account(self.intmember_teama, "internal")
        im_detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(im_detail.status_code, 200, im_detail.text)
        im_body = im_detail.json()
        self.assertEqual({item["organization_id"] for item in im_body["organizations"]}, {"org-a"})
        self.assertEqual({item["team_id"] for item in im_body["teams"]}, {"tm-a"})
        self.assertEqual({item["id"] for item in im_body["keys"]}, {"k-a1", "k-a2", "k-a-teamonly"})
        self.assertEqual(im_body["user"]["key_count"], 3)
        self.assertEqual(im_body["user"]["enabled_key_count"], 2)

        # org-b 管理员对照
        self.use_account(self.admin_b, "external")
        b_detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(b_detail.status_code, 200, b_detail.text)
        b_body = b_detail.json()
        self.assertEqual({item["organization_id"] for item in b_body["organizations"]}, {"org-b"})
        self.assertEqual({item["team_id"] for item in b_body["teams"]}, {"tm-b", "tm-b2"})
        self.assertEqual({item["id"] for item in b_body["keys"]}, {"k-b1", "k-b2"})
        self.assertEqual(b_body["user"]["key_count"], 2)
        self.assertEqual(b_body["user"]["enabled_key_count"], 1)
        self.assertNotIn("k-a1", b_detail.text)

        # 内部不受限四角色不变：全量嵌套与计数
        for account_id, kind in (
            (self.root_id, "internal"),
            (self.ops_id, "internal"),
            (self.cost_id, "internal"),
            (self.readonly_id, "internal"),
        ):
            with self.subTest(account=account_id):
                self.use_account(account_id, kind)
                full = await self.client.get("/api/users/u-shared")
                self.assertEqual(full.status_code, 200, full.text)
                payload = full.json()
                self.assertEqual({item["organization_id"] for item in payload["organizations"]}, {"org-a", "org-b"})
                self.assertEqual({item["team_id"] for item in payload["teams"]}, {"tm-a", "tm-b", "tm-b2"})
                self.assertEqual({item["id"] for item in payload["keys"]}, set(ALL_KEYS_U_SHARED))
                self.assertEqual(payload["user"]["key_count"], 6)
                self.assertEqual(payload["user"]["enabled_key_count"], 4)
                full_list = await self.client.get("/api/users")
                row = {r["id"]: r for r in full_list.json()["users"]}["u-shared"]
                self.assertEqual(row["key_count"], 6)
                self.assertEqual(row["enabled_key_count"], 4)

    # ── AC-2：绑定组织管理员的本组织成员/团队/项目/密钥操作与审计 ───────────

    async def test_ac2_bound_org_admin_member_team_project_key_operations_and_audit(self):
        self.use_account(self.admin_a, "external")
        # 组织成员维护：添加、改角色、设组织管理员、取消管理员、停用、移除。
        await self._apply_plan(
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}],
            "添加成员",
        )
        self.assertEqual(self._members("org-a")["u-added482"], ("org_member", True))
        await self._apply_plan(
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_admin", "enabled": True}],
            "设为组织管理员",
        )
        self.assertEqual(self._members("org-a")["u-added482"], ("org_admin", True))
        await self._apply_plan(
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}],
            "取消组织管理员角色",
        )
        self.assertEqual(self._members("org-a")["u-added482"], ("org_member", True))
        await self._apply_plan(
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": False}],
            "停用成员关系",
        )
        self.assertEqual(self._members("org-a")["u-added482"], ("org_member", False))
        await self._apply_plan(
            [{"op": "org.member.remove", "user_id": "u-added482", "organization_id": "org-a"}],
            "移除成员",
        )
        self.assertNotIn("u-added482", self._members("org-a"))

        # 团队生命周期：新建只能挂本组织，不能独立团队或挂其他组织；编辑/停用/启用/删除。
        denied_independent = await self._plan(
            [{"op": "team.upsert", "id": "tm-indep-new", "organization_id": None, "name": "独立", "enabled": True}]
        )
        self.assertEqual(denied_independent.status_code, 403, denied_independent.text)
        self.assertEqual(denied_independent.json().get("reason"), "out_of_scope")
        denied_other = await self._plan(
            [{"op": "team.upsert", "id": "tm-other-new", "organization_id": "org-b", "name": "挂 B", "enabled": True}]
        )
        self.assertEqual(denied_other.status_code, 403, denied_other.text)
        denied_move = await self._plan(
            [{"op": "team.upsert", "id": "tm-a", "organization_id": "org-b", "name": "改挂 B", "enabled": True}]
        )
        self.assertEqual(denied_move.status_code, 403, denied_move.text)

        await self._apply_plan(
            [{"op": "team.upsert", "id": "tm-482-new", "organization_id": "org-a", "name": "新团队", "enabled": True}],
            "新建本组织团队",
        )
        self.assertEqual(self._team("tm-482-new")["organization_id"], "org-a")
        await self._apply_plan(
            [{"op": "team.upsert", "id": "tm-482-new", "organization_id": "org-a", "name": "改名团队", "enabled": True}],
            "编辑团队",
        )
        self.assertEqual(self._team("tm-482-new")["name"], "改名团队")
        await self._apply_plan([{"op": "team.disable", "id": "tm-482-new"}], "停用团队")
        self.assertEqual(self._team("tm-482-new")["enabled"], 0)
        await self._apply_plan([{"op": "team.enable", "id": "tm-482-new"}], "启用团队")
        self.assertEqual(self._team("tm-482-new")["enabled"], 1)
        await self._apply_plan([{"op": "team.delete", "id": "tm-482-new"}], "删除团队")
        self.assertIsNone(self._team("tm-482-new"))

        # 团队成员、项目、密钥范围内操作。
        await self._apply_plan(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-shared", "role": "admin", "enabled": True}],
            "维护团队成员",
        )
        self.assertEqual(self._team_member_row("tm-a", "u-shared"), ("admin", True))
        await self._apply_plan(
            [{"op": "project.upsert", "id": "p-482-new", "team_id": "tm-a", "name": "新项目", "enabled": True}],
            "新建项目",
        )
        self.assertEqual(self._project("p-482-new")["team_id"], "tm-a")
        await self._apply_plan([{"op": "project.disable", "id": "p-482-new"}], "停用项目")
        self.assertEqual(self._project("p-482-new")["enabled"], 0)
        await self._apply_plan([{"op": "key.set_note", "id": "k-a1", "note": "组织管理员范围内修改"}], "修改密钥备注")
        self.assertEqual(self._key("k-a1")["note"], "组织管理员范围内修改")

        # 审计：组织成员维护与团队成员维护 scope 为 org-a，可从 /api/changes 查询；敏感信息不出现。
        changes = (await self.client.get("/api/changes?limit=200")).json()["changes"]
        self.assertTrue(changes)
        for row in changes:
            self.assertIn("org-a", row.get("scope") or [])
        ops_seen = {name for row in changes for name in self._ops_names(row.get("ops"))}
        self.assertIn("org.member.upsert", ops_seen)
        self.assertIn("org.member.remove", ops_seen)
        self.assertIn("team.member.upsert", ops_seen)
        self.assertNotIn("team.disable", ops_seen, "团队生命周期审计 scope 仍为空，不在本组织审计列表")
        self._assert_no_sensitive(json.dumps(changes, ensure_ascii=False))
        self.assertEqual(self.gateway_reload.await_count, 0, "身份库变更不重载")

    # ── AC-2（Q3）：跨组织与不存在对象同 403 同文案 ───────────────────────

    async def test_ac2_q3_cross_org_and_missing_team_key_rejections_same_403_body_zero_change(self):
        # org-a 管理员：team.upsert 目标团队在其他组织 vs 不存在编号（挂其他组织 / 独立团队）
        self.use_account(self.admin_a, "external")
        before = self._snapshot()
        team_responses = []
        for op in (
            {"op": "team.upsert", "id": "tm-b", "organization_id": "org-b", "name": "跨组织目标", "enabled": True},
            {"op": "team.upsert", "id": "tm-ghost-482", "organization_id": "org-b", "name": "不存在挂 B", "enabled": True},
            {"op": "team.upsert", "id": "tm-ghost-482", "organization_id": None, "name": "不存在独立", "enabled": True},
        ):
            response = await self._plan([op])
            self.assertEqual(response.status_code, 403, response.text)
            body = response.json()
            self.assertEqual(body.get("error"), "forbidden")
            self.assertEqual(body.get("reason"), "out_of_scope")
            team_responses.append(body)
        self.assertEqual(team_responses[0], team_responses[1], "team.upsert 跨组织与不存在编号文案一致")
        self.assertEqual(team_responses[1], team_responses[2], "team.upsert 不存在编号各类文案一致")

        # org-a 管理员：key.* 跨组织密钥 vs 不存在密钥编号
        key_ops = ("key.revoke", "key.delete", "key.block", "key.unblock", "key.set_expiry", "key.set_allowed_models", "key.set_note", "key.set_alias")
        for name in key_ops:
            with self.subTest(role="org_admin", op=name):
                cross = await self._plan([{"op": name, "id": "k-b1", "note": "x", "allowed_models": [], "expires_at": None}])
                ghost = await self._plan([{"op": name, "id": "k-ghost-482", "note": "x", "allowed_models": [], "expires_at": None}])
                self.assertEqual(cross.status_code, 403, cross.text)
                self.assertEqual(ghost.status_code, 403, ghost.text)
                self.assertEqual(cross.json(), ghost.json(), f"{name} 跨组织密钥与不存在密钥同 403 同文案")
                self.assertEqual(cross.json().get("error"), "forbidden")
                self.assertEqual(cross.json().get("reason"), "out_of_scope")

        # 绑定成员（非组织管理员）同样不泄露存在性：跨组织密钥 vs 不存在密钥
        self.use_account(self.member_a, "external")
        for name in ("key.revoke", "key.set_note"):
            with self.subTest(role="org_member", op=name):
                cross = await self._plan([{"op": name, "id": "k-b1", "note": "x"}])
                ghost = await self._plan([{"op": name, "id": "k-ghost-482", "note": "x"}])
                self.assertEqual(cross.status_code, 403, cross.text)
                self.assertEqual(ghost.status_code, 403, ghost.text)
                self.assertEqual(cross.json(), ghost.json(), f"{name} 组织成员跨组织密钥与不存在密钥同文案")

        # 团队生命周期跨组织与不存在原本同文案（回归守卫）
        self.use_account(self.admin_a, "external")
        cross_disable = await self._plan([{"op": "team.disable", "id": "tm-b"}])
        ghost_disable = await self._plan([{"op": "team.disable", "id": "tm-ghost-482"}])
        self.assertEqual(cross_disable.status_code, 403)
        self.assertEqual(ghost_disable.status_code, 403)
        self.assertEqual(cross_disable.json(), ghost_disable.json())
        self.assertEqual(self._snapshot(), before, "所有拒绝零变化")
        self.assertEqual(self.admin_calls, [], "范围拒绝不调用网关")

    # ── AC-2（Q4）：/api/forms/* 不收紧，提交仍由范围守卫拒绝零变化 ──────────

    async def test_ac2_q4_forms_spec_unchanged_and_org_member_write_submission_denied_zero_change(self):
        self.use_account(self.member_a, "external")
        for kind in ("team_upsert", "org_member_upsert", "org_member_remove", "team_member_upsert"):
            with self.subTest(kind=kind):
                spec = await self.client.get("/api/forms/" + kind)
                self.assertEqual(spec.status_code, 200, (kind, spec.text))
                self.assertEqual(spec.json().get("kind"), kind)
        for kind, action in (("org_upsert", "identity.write"), ("quota_upsert", "quota.write")):
            with self.subTest(kind=kind):
                spec = await self.client.get("/api/forms/" + kind)
                self.assertEqual(spec.status_code, 403, (kind, spec.text))
                self.assertEqual(spec.json().get("action"), action)

        # 组织成员直接提交管理写：仍被范围守卫拒绝，零变化、不调用网关。
        before = self._snapshot()
        for ops in (
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}],
            [{"op": "team.upsert", "id": "tm-482-x", "organization_id": "org-a", "enabled": True}],
            [{"op": "team.disable", "id": "tm-a"}],
            [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-b", "user_role": "org_member", "enabled": True}],
        ):
            denied = await self._plan(ops)
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(denied.json().get("reason"), "out_of_scope")
        self.assertEqual(self._snapshot(), before)

        # 组织管理员同样保持 /api/forms 行为不变
        self.use_account(self.admin_a, "external")
        for kind in ("team_upsert", "org_member_upsert", "team_disable", "project_upsert", "key_create"):
            spec = await self.client.get("/api/forms/" + kind)
            self.assertEqual(spec.status_code, 200, (kind, spec.text))

    # ── AC-4：负向角色、ChatUI 与审计边界 ─────────────────────────────────────

    async def test_ac4_negative_roles_direct_submissions_chat_denied_and_audit_boundary(self):
        before = self._snapshot()
        mixed_denied = {
            "member": (self.member_a, "external", 403, 403),
            "internal_member": (self.intmember_teama, "internal", 403, 403),
            "ops": (self.ops_id, "internal", 200, 200),
            "cost": (self.cost_id, "internal", 200, 403),
            "readonly": (self.readonly_id, "internal", 200, 200),
        }
        for label, (account_id, kind, changes_status, usage_status) in mixed_denied.items():
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                for ops in (
                    [{"op": "team.upsert", "id": "tm-482-x", "organization_id": "org-a", "enabled": True}],
                    [{"op": "team.disable", "id": "tm-a"}],
                    [{"op": "project.upsert", "id": "p-482-x", "team_id": "tm-a", "enabled": True}],
                    [{"op": "key.set_note", "id": "k-a1", "note": "越权"}],
                ):
                    denied = await self._plan(ops)
                    self.assertEqual(denied.status_code, 403, (label, ops, denied.text))
                denied_member = await self._plan(
                    [{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}]
                )
                self.assertEqual(denied_member.status_code, 403, (label, denied_member.text))
                self.assertEqual((await self.client.get("/api/changes")).status_code, changes_status, label)
                self.assertEqual(
                    (await self.client.get("/api/usage/events?hours=24")).status_code, usage_status, label
                )
        self.assertEqual(self._snapshot(), before, "负向角色与无权限提交零变化")
        self.assertEqual(self.admin_calls, [], "负向角色拒绝不调用网关")

        # ChatUI：组织角色禁止 chat.use（面板/接口按同一动作），平台超管/运维/成本管理员/内部只读可用。
        for account_id, kind, expected in (
            (self.mixed_id, "external", 403),
            (self.member_a, "external", 403),
            (self.intmember_teama, "internal", 403),
            (self.root_id, "internal", 200),
            (self.ops_id, "internal", 200),
            (self.cost_id, "internal", 200),
            (self.readonly_id, "internal", 200),
        ):
            self.use_account(account_id, kind)
            chat = await self.client.get("/api/chat/info")
            self.assertEqual(chat.status_code, expected, (account_id, chat.text))
            if expected == 403:
                self.assertEqual(chat.json().get("action"), "chat.use")

        # 组织管理员审计边界：只读本组织成员维护审计；跨组织与团队生命周期不可见；无敏感信息。
        conn = sqlite3.connect(self.registry)
        for cid, offset, scope, op_name, target in (
            ("c-482-audit-a", 8000, "org-a", "org.member.upsert", "u-shared@org-a"),
            ("c-482-audit-b", 7000, "org-b", "org.member.remove", "u-shared@org-b"),
            ("c-482-audit-team", 6000, "", "team.disable", "tm-a"),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO admin_changes (change_id, ts, actor, reason, result, ops_json, category, scope, changes_json) "
                "VALUES (?,?,?,'测试','applied',?,?,?,?)",
                (
                    cid,
                    self._iso(offset),
                    "root",
                    json.dumps([{"op": op_name, "id": target}]),
                    "permission",
                    scope,
                    json.dumps([{"op": op_name, "id": target}]),
                ),
            )
        conn.commit()
        conn.close()
        self.use_account(self.admin_a, "external")
        changes = (await self.client.get("/api/changes?limit=200")).json()["changes"]
        ids = {row["change_id"] for row in changes}
        self.assertIn("c-482-audit-a", ids)
        self.assertNotIn("c-482-audit-b", ids, "跨组织成员维护审计不可见")
        self.assertNotIn("c-482-audit-team", ids, "团队生命周期审计 scope 保持空串")
        self._assert_no_sensitive(json.dumps(changes, ensure_ascii=False))

        # 详情时间线只含本组织成员维护审计，不含跨组织记录
        detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(detail.status_code, 200, detail.text)
        change_ids = {item.get("change_id") for item in detail.json()["timeline"] if item.get("source") == "change"}
        self.assertIn("c-482-audit-a", change_ids)
        self.assertNotIn("c-482-audit-b", change_ids)
        self._assert_no_sensitive(detail.text)

    # ── AC-3：组织本身/模型上限/组织预算不可改与对照 ──────────────────────────

    async def test_ac3_org_admin_cannot_modify_org_models_or_budget_and_controls_work(self):
        self.use_account(self.admin_a, "external")
        before_org = self._org("org-a")
        before_quota = self._quota("org", "org-a")
        before_snapshot = self._snapshot()
        denied_plans = [
            [{"op": "org.upsert", "id": "org-a", "kind": "internal", "enabled": True, "name": "改名", "models": ["m-beta"]}],
            [{"op": "org.upsert", "id": "org-a", "kind": "internal", "enabled": True, "cost_center": "CC-NEW"}],
            [{"op": "org.disable", "id": "org-a"}],
            [{"op": "org.delete", "id": "org-a"}],
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_amount_micros": 1, "max_requests": 1}],
            [{"op": "quota.remove", "scope_kind": "org", "scope_id": "org-a"}],
        ]
        for ops in denied_plans:
            with self.subTest(ops=ops[0]["op"]):
                denied = await self._plan(ops)
                self.assertEqual(denied.status_code, 403, denied.text)
                body = denied.json()
                self.assertEqual(body.get("error"), "forbidden")
                expected_action = "identity.write" if ops[0]["op"].startswith("org.") else "quota.write"
                self.assertEqual(body.get("action"), expected_action)
        self.assertEqual(self.admin_calls, [], "组织管理员越权提交不得进入网关")
        self.assertEqual(self._org("org-a"), before_org, "组织信息/模型上限零变化")
        self.assertEqual(self._quota("org", "org-a"), before_quota, "组织预算零变化")
        self.assertEqual(self._snapshot(), before_snapshot)

        # 跨组织与不存在组织同 404
        cross_org = await self.client.get("/api/organizations/org-b")
        ghost_org = await self.client.get("/api/organizations/org-ghost-482")
        self.assertEqual(cross_org.status_code, 404, cross_org.text)
        self.assertEqual(cross_org.json(), ghost_org.json())
        listed = await self.client.get("/api/organizations")
        self.assertEqual({row["id"] for row in listed.json()["organizations"]}, {"org-a"})

        # 平台超管对照：可正常修改同一组织（组织本身 + 模型上限）。
        self.use_account(self.root_id, "internal")
        applied = await self._apply_plan(
            [{"op": "org.upsert", "id": "org-a", "kind": "internal", "enabled": True, "name": "研发部（平台改名）", "models": ["m-beta"]}],
            "平台超管编辑组织对照",
        )
        self.assertEqual(applied.json()["exit_code"], 0)
        after_org = self._org("org-a")
        self.assertEqual(after_org["name"], "研发部（平台改名）")
        self.assertEqual(json.loads(after_org["models"]), ["m-beta"])
        self.assertEqual(after_org["cost_center"], "CC-482-A", "未提交字段保持原值")

        # 平台超管对照：可配置与清空组织预算。
        await self._apply_plan(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_amount_micros": 9000000, "max_requests": 200, "reason": "平台超管调预算"}],
            "平台超管配置组织预算对照",
        )
        quota = self._quota("org", "org-a")
        self.assertEqual((quota["max_amount_micros"], quota["max_requests"]), (9000000, 200))
        await self._apply_plan([{"op": "quota.remove", "scope_kind": "org", "scope_id": "org-a"}], "平台超管清空预算对照")
        self.assertIsNone(self._quota("org", "org-a"))

        # 成本管理员对照：组织预算既有配额写权限可成功；组织本身/模型上限/团队/成员类仍被拒零变化。
        self.use_account(self.cost_id, "internal")
        await self._apply_plan(
            [{"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_amount_micros": 3000000, "max_requests": 100, "reason": "成本管理员调预算"}],
            "成本管理员配置组织预算对照",
        )
        cost_quota = self._quota("org", "org-a")
        self.assertEqual(cost_quota["max_amount_micros"], 3000000)
        cost_before = self._snapshot()
        for ops, expected_action in (
            ([{"op": "org.upsert", "id": "org-a", "kind": "internal", "enabled": True, "name": "成本改组织", "models": ["m-beta"]}], "identity.write"),
            ([{"op": "org.disable", "id": "org-a"}], "identity.write"),
            ([{"op": "org.delete", "id": "org-a"}], "identity.write"),
            ([{"op": "team.upsert", "id": "tm-cost-482", "organization_id": "org-a", "enabled": True}], "team.write"),
            ([{"op": "org.member.upsert", "user_id": "u-added482", "organization_id": "org-a", "user_role": "org_member", "enabled": True}], "team.write"),
            ([{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-added482", "role": "user", "enabled": True}], "team.write"),
        ):
            with self.subTest(cost_admin_op=ops[0]["op"]):
                denied = await self._plan(ops)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("action"), expected_action)
        self.assertEqual(self._snapshot(), cost_before, "成本管理员无权限写操作零变化")
        await self._apply_plan([{"op": "quota.remove", "scope_kind": "org", "scope_id": "org-a"}], "成本管理员清空组织预算对照")
        self.assertIsNone(self._quota("org", "org-a"))

    # ── AC-1：可见行内跨范围归属标识脱敏与计数不变（COO 2027-01-02 新规）─────

    async def test_ac1_visible_rows_hide_out_of_scope_attribution_identifiers_and_counts_unchanged(self):
        # 设计补充：受限角色可见行不展示可见范围外团队/项目/归属人标识，沿用 #143
        # key_row_visible / attribution_maps / mask_key_attribution 口径；密钥可见性与计数不变；
        # 平台超管保持原始展示；跨组织与不存在同 404 不泄露。
        def attribution_values(row: dict) -> dict:
            names = (
                "team_id", "team_name", "project_id", "project_name", "default_project_id",
                "subject_id", "subject_name", "organization_id", "organization_name", "user_id",
            )
            return {name: row.get(name) for name in names if name in row}

        # 最小夹具：既有账号与组织不变，补可见密钥行关联范围外团队/项目，以及 self 权限接口所用账号行。
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "ALTER TABLE virtual_keys ADD COLUMN default_project_id TEXT;"
            "ALTER TABLE virtual_keys ADD COLUMN default_application_id TEXT;"
            "ALTER TABLE virtual_keys ADD COLUMN default_tool_id TEXT;"
        )
        conn.execute(
            "INSERT OR IGNORE INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
            "VALUES (?, 't1', 'external', 'admina482self', 'admina482self', 'admina482self', 1, 'active')",
            (self.admin_a,),
        )
        for kid, uid, org, team, project, default_project in (
            ("k-482-cross-team", "u-shared", "org-a", "tm-b", "p-a", None),
            ("k-482-cross-proj", "u-shared", "org-a", "tm-a", "p-b", "p-b"),
            ("k-482-team-cross", None, "org-a", "tm-b", "p-a", None),
            ("k-482-b-cross", "u-shared", "org-b", "tm-b", "p-a", None),
        ):
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at, "
                "note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account, "
                "default_project_id) VALUES (?, 't1', ?, 1, ?, NULL, NULL, ?, NULL, ?, ?, ?, ?, NULL, 0, ?)",
                (
                    kid, HASH_SENTINEL + kid, PREFIX_SENTINEL + kid, NOTE_SENTINEL + kid,
                    uid, org, team, project, default_project,
                ),
            )
        conn.commit()
        conn.close()

        # 1) 单组织管理员 org-a：用户列表/详情、self、密钥列表/详情、组织/团队/项目详情内嵌 keys。
        self.use_account(self.admin_a, "external")
        listing = await self.client.get("/api/users")
        self.assertEqual(listing.status_code, 200, listing.text)
        self._assert_no_sensitive(listing.text)
        row_by_id = {row["id"]: row for row in listing.json()["users"]}
        shared_row = row_by_id["u-shared"]
        self.assertEqual(shared_row["org_ids"], ["org-a"], "用户列表组织标识只留可见绑定组织")
        self.assertEqual(shared_row["team_ids"], ["tm-a"], "用户列表团队标识只留可见组织团队")
        self.assertEqual(shared_row["key_count"], 6, "可见密钥计数含跨归属标识的可见密钥，脱敏不改计数")
        # #250：6 把中仅 k-a1/k-a-personal/k-a-teamonly 为 active（跨归属两把分别组织团队不一致/项目团队不一致）
        self.assertEqual(shared_row["enabled_key_count"], 3)
        for needle in ("org-b", "tm-b", "tm-b2", "p-b", "p-b2", "团队 B", "外部组织"):
            self.assertNotIn(needle, listing.text, "用户列表不出现可见范围外组织/团队标识：" + needle)

        self_resp = await self.client.get("/api/users/" + self.admin_a)
        self.assertEqual(self_resp.status_code, 200, self_resp.text)
        self_body = self_resp.json()
        self.assertEqual(self_body["user"]["org_ids"], ["org-a"], "self 权限接口的组织列表只含可见绑定组织")
        self.assertEqual({item["organization_id"] for item in self_body["organizations"]}, {"org-a"})
        self.assertEqual(self_body["teams"], [])
        for needle in ("org-b", "tm-b", "团队 B", "外部组织"):
            self.assertNotIn(needle, self_resp.text, "self 权限接口不泄露范围外组织/团队标识：" + needle)

        detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertEqual({item["organization_id"] for item in body["organizations"]}, {"org-a"})
        self.assertEqual({item["team_id"] for item in body["teams"]}, {"tm-a"})
        self.assertEqual(body["user"]["org_ids"], ["org-a"])
        self.assertEqual(body["user"]["team_ids"], ["tm-a"])
        keys = {row["id"]: row for row in body["keys"]}
        self.assertEqual(
            set(keys),
            {"k-a1", "k-a2", "k-a-personal", "k-a-teamonly", "k-482-cross-team", "k-482-cross-proj"},
            "用户详情可见密钥集合与脱敏前一致（可见性不变）",
        )
        self.assertEqual(body["user"]["key_count"], 6, "用户详情密钥计数不变")
        self.assertEqual(body["user"]["enabled_key_count"], 3)
        cross_team = keys["k-482-cross-team"]
        self.assertIsNone(cross_team.get("team_id"), "用户详情可见密钥不展示范围外团队标识")
        self.assertEqual(cross_team.get("project_id"), "p-a", "可见范围内项目标识保留")
        self.assertEqual(cross_team.get("subject_id"), "u-shared", "可见归属人标识保留")
        self.assertEqual(cross_team.get("organization_id"), "org-a")
        cross_proj = keys["k-482-cross-proj"]
        self.assertEqual(cross_proj.get("team_id"), "tm-a", "可见范围内团队标识保留")
        self.assertIsNone(cross_proj.get("project_id"), "用户详情可见密钥不展示范围外项目标识")
        self.assertEqual(
            set(cross_proj),
            {"id", "subject_id", "enabled", "organization_id", "team_id", "project_id", "agent_id",
             "is_service_account", "status"},
            "#250：内嵌 keys 只新增只读 status，其余字段形状不变",
        )
        for needle in ("org-b", "tm-b", "tm-b2", "p-b", "p-b2", "团队 B", "外部组织", "u-b-only"):
            self.assertNotIn(needle, detail.text, "用户详情不出现可见范围外归属标识：" + needle)
        self._assert_no_sensitive(detail.text)

        keys_resp = await self.client.get("/api/keys")
        self.assertEqual(keys_resp.status_code, 200, keys_resp.text)
        key_rows = {row["id"]: row for row in keys_resp.json()["keys"]}
        self.assertIn("k-482-cross-team", key_rows)
        self.assertIn("k-482-cross-proj", key_rows)
        self.assertIn("k-482-team-cross", key_rows, "团队主体可见密钥仍在列表中（可见性不变）")
        self.assertNotIn("k-482-b-cross", key_rows, "其他组织密钥不可见")
        key_team = key_rows["k-482-cross-team"]
        self.assertIsNone(key_team.get("team_id"), "密钥列表清空范围外团队标识")
        self.assertEqual(key_team.get("project_id"), "p-a")
        key_proj = key_rows["k-482-cross-proj"]
        self.assertEqual(key_proj.get("team_id"), "tm-a")
        self.assertIsNone(key_proj.get("project_id"), "密钥列表清空范围外项目标识")
        self.assertIsNone(key_proj.get("default_project_id"), "密钥列表清空范围外默认项目标识")
        team_key = key_rows["k-482-team-cross"]
        self.assertIsNone(team_key.get("team_id"), "团队主体密钥清空范围外 team_id")
        self.assertEqual(team_key.get("project_id"), "p-a")
        self.assertEqual(team_key.get("subject_id"), "", "团队主体密钥 subject_id 不残留范围外团队编号")
        self.assertIsNone(team_key.get("subject_name"), "团队主体密钥 subject_name 不展示范围外团队名")
        for row in key_rows.values():
            values = set(attribution_values(row).values())
            for hidden in ("tm-b", "tm-b2", "p-b", "p-b2", "团队 B"):
                self.assertNotIn(hidden, values, "密钥列表行不展示可见范围外归属标识：" + hidden)
        for needle in ("tm-b", "tm-b2", "p-b", "p-b2", "团队 B"):
            self.assertNotIn(needle, keys_resp.text, "密钥列表不出现可见范围外归属标识：" + needle)

        cross_team_detail = await self.client.get("/api/keys/k-482-cross-team")
        self.assertEqual(cross_team_detail.status_code, 200, cross_team_detail.text)
        ctd = cross_team_detail.json()["key"]
        self.assertIsNone(ctd.get("team_id"))
        self.assertEqual(ctd.get("project_id"), "p-a")
        cross_proj_detail = await self.client.get("/api/keys/k-482-cross-proj")
        self.assertEqual(cross_proj_detail.status_code, 200, cross_proj_detail.text)
        cpd = cross_proj_detail.json()["key"]
        self.assertEqual(cpd.get("team_id"), "tm-a")
        self.assertIsNone(cpd.get("project_id"))
        self.assertIsNone(cpd.get("default_project_id"))
        team_key_detail = await self.client.get("/api/keys/k-482-team-cross")
        self.assertEqual(team_key_detail.status_code, 200, team_key_detail.text)
        tkd = team_key_detail.json()["key"]
        self.assertIsNone(tkd.get("team_id"))
        self.assertEqual(tkd.get("project_id"), "p-a")
        self.assertEqual(tkd.get("subject_id"), "")
        self.assertIsNone(tkd.get("subject_name"))
        for needle in ("tm-b", "p-b", "团队 B"):
            self.assertNotIn(needle, cross_team_detail.text + cross_proj_detail.text + team_key_detail.text)

        # 跨组织密钥详情与不存在密钥同 404 同响应
        cross_key = await self.client.get("/api/keys/k-b1")
        ghost_key = await self.client.get("/api/keys/k-ghost-482")
        self.assertEqual(cross_key.status_code, 404, cross_key.text)
        self.assertEqual(ghost_key.status_code, 404, ghost_key.text)
        self.assertEqual(cross_key.json(), ghost_key.json())

        org_detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(org_detail.status_code, 200, org_detail.text)
        embedded = {row["id"]: row for row in org_detail.json()["keys"]}
        self.assertIn("k-482-cross-team", embedded)
        self.assertIsNone(embedded["k-482-cross-team"].get("team_id"))
        self.assertEqual(embedded["k-482-cross-team"].get("project_id"), "p-a")
        self.assertIn("k-482-cross-proj", embedded)
        self.assertEqual(embedded["k-482-cross-proj"].get("team_id"), "tm-a")
        self.assertIsNone(embedded["k-482-cross-proj"].get("project_id"))
        self.assertIn("k-482-team-cross", embedded)
        self.assertIsNone(embedded["k-482-team-cross"].get("team_id"))
        self.assertEqual(embedded["k-482-team-cross"].get("subject_id"), "")
        for needle in ("org-b", "tm-b", "p-b", "团队 B"):
            self.assertNotIn(needle, org_detail.text, "组织详情内嵌行不出现可见范围外归属标识：" + needle)

        team_detail = await self.client.get("/api/teams/tm-a")
        self.assertEqual(team_detail.status_code, 200, team_detail.text)
        team_keys = {row["id"]: row for row in team_detail.json()["keys"]}
        self.assertIn("k-482-cross-proj", team_keys, "团队详情内嵌可见密钥不因脱敏被移除（计数不变）")
        self.assertEqual(team_keys["k-482-cross-proj"].get("team_id"), "tm-a")
        self.assertIsNone(team_keys["k-482-cross-proj"].get("project_id"), "团队详情内嵌密钥清空范围外项目标识")
        for needle in ("tm-b", "p-b", "团队 B"):
            self.assertNotIn(needle, team_detail.text, "团队详情不出现可见范围外归属标识：" + needle)

        project_detail = await self.client.get("/api/projects/p-a")
        self.assertEqual(project_detail.status_code, 200, project_detail.text)
        project_keys = {row["id"]: row for row in project_detail.json()["keys"]}
        self.assertIn("k-482-cross-team", project_keys, "项目详情内嵌可见密钥不因脱敏被移除（计数不变）")
        self.assertIsNone(project_keys["k-482-cross-team"].get("team_id"), "项目详情内嵌密钥清空范围外团队标识")
        self.assertEqual(project_keys["k-482-cross-team"].get("project_id"), "p-a")
        self.assertIn("k-482-team-cross", project_keys)
        self.assertIsNone(project_keys["k-482-team-cross"].get("team_id"))
        self.assertEqual(project_keys["k-482-team-cross"].get("subject_id"), "")
        for needle in ("tm-b", "p-b", "团队 B"):
            self.assertNotIn(needle, project_detail.text, "项目详情不出现可见范围外归属标识：" + needle)

        # 团队/项目跨组织与不存在同 404 同响应
        for path, ghost_path in (
            ("/api/teams/tm-b", "/api/teams/tm-ghost-482"),
            ("/api/projects/p-b", "/api/projects/p-ghost-482"),
        ):
            with self.subTest(path=path):
                cross = await self.client.get(path)
                ghost = await self.client.get(ghost_path)
                self.assertEqual(cross.status_code, 404, cross.text)
                self.assertEqual(ghost.status_code, 404, ghost.text)
                self.assertEqual(cross.json(), ghost.json())

        # 2) org_member / 团队管理员：可见密钥仍保留，范围外标识同样脱敏；计数不变。
        self.use_account(self.member_a, "external")
        member_detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(member_detail.status_code, 200, member_detail.text)
        member_keys = {row["id"]: row for row in member_detail.json()["keys"]}
        self.assertEqual(
            set(member_keys),
            {"k-a1", "k-a2", "k-a-personal", "k-a-teamonly", "k-482-cross-team", "k-482-cross-proj"},
        )
        self.assertEqual(member_detail.json()["user"]["key_count"], 6)
        self.assertEqual(member_detail.json()["user"]["enabled_key_count"], 3)
        self.assertIsNone(member_keys["k-482-cross-team"].get("team_id"))
        self.assertIsNone(member_keys["k-482-cross-proj"].get("project_id"))
        for needle in ("org-b", "tm-b", "p-b", "团队 B", "外部组织"):
            self.assertNotIn(needle, member_detail.text, "组织成员用户详情不出现范围外标识：" + needle)

        self.use_account(self.teamadmin_a, "external")
        ta_listing = await self.client.get("/api/users")
        self.assertEqual(ta_listing.status_code, 200, ta_listing.text)
        ta_row = {row["id"]: row for row in ta_listing.json()["users"]}["u-shared"]
        self.assertEqual(ta_row["org_ids"], ["org-a"])
        self.assertEqual(ta_row["team_ids"], ["tm-a"])
        self.assertEqual(ta_row["key_count"], 5)
        self.assertEqual(ta_row["enabled_key_count"], 2, "#250：仅 k-a1/k-a-teamonly 为 active")
        ta_detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(ta_detail.status_code, 200, ta_detail.text)
        ta_body = ta_detail.json()
        ta_keys = {row["id"]: row for row in ta_body["keys"]}
        self.assertEqual(
            set(ta_keys),
            {"k-a1", "k-a2", "k-a-teamonly", "k-482-cross-team", "k-482-cross-proj"},
        )
        self.assertEqual(ta_body["user"]["key_count"], 5)
        self.assertEqual(ta_body["user"]["enabled_key_count"], 2)
        self.assertIsNone(ta_keys["k-482-cross-team"].get("team_id"))
        self.assertEqual(ta_keys["k-482-cross-team"].get("project_id"), "p-a")
        self.assertEqual(ta_keys["k-482-cross-proj"].get("team_id"), "tm-a")
        self.assertIsNone(ta_keys["k-482-cross-proj"].get("project_id"))
        for needle in ("org-b", "tm-b", "p-b", "团队 B", "外部组织"):
            self.assertNotIn(needle, ta_detail.text, "团队管理员用户详情不出现范围外标识：" + needle)
            self.assertNotIn(needle, ta_listing.text, "团队管理员用户列表不出现范围外标识：" + needle)

        # 3) 混合角色：绑定可见组织 A/B 内的团队/项目标识按可见范围保留（不误隐藏）。
        self.use_account(self.mixed_id, "external")
        mixed_detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(mixed_detail.status_code, 200, mixed_detail.text)
        mixed_keys = {row["id"]: row for row in mixed_detail.json()["keys"]}
        self.assertEqual(mixed_keys["k-482-cross-team"].get("team_id"), "tm-b", "绑定可见组织 B 的团队标识保留")
        self.assertEqual(mixed_keys["k-482-cross-proj"].get("project_id"), "p-b", "绑定可见组织 B 的项目标识保留")
        self.assertIn("k-482-b-cross", mixed_keys, "绑定可见组织 B 的密钥可见")
        self.assertEqual(mixed_keys["k-482-b-cross"].get("project_id"), "p-a", "绑定可见组织 A 的项目标识保留")
        self.assertEqual(mixed_detail.json()["user"]["key_count"], 9)
        # #250：9 把中 k-a1/k-a-personal/k-a-teamonly/k-b1 为 active，其余 revoked 或归属不一致
        self.assertEqual(mixed_detail.json()["user"]["enabled_key_count"], 4)

        # 4) org-b 管理员对称验证：跨组织项目标识清空，本组织团队标识保留。
        self.use_account(self.admin_b, "external")
        b_keys_resp = await self.client.get("/api/keys")
        self.assertEqual(b_keys_resp.status_code, 200, b_keys_resp.text)
        b_rows = {row["id"]: row for row in b_keys_resp.json()["keys"]}
        self.assertIn("k-482-b-cross", b_rows)
        self.assertEqual(b_rows["k-482-b-cross"].get("team_id"), "tm-b")
        self.assertIsNone(b_rows["k-482-b-cross"].get("project_id"), "org-b 管理员清空 org-a 项目标识")
        self.assertNotIn("k-482-cross-team", b_rows, "org-a 密钥对 org-b 管理员不可见")
        for needle in ("tm-a", "p-a", "团队 A", "研发部"):
            self.assertNotIn(needle, b_keys_resp.text, "org-b 管理员密钥列表不出现 org-a 标识：" + needle)
        b_detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(b_detail.status_code, 200, b_detail.text)
        b_body = b_detail.json()
        self.assertEqual(
            {row["id"] for row in b_body["keys"]},
            {"k-b1", "k-b2", "k-482-b-cross"},
            "org-b 管理员用户详情可见密钥计数含跨标识密钥且不丢行",
        )
        self.assertEqual(b_body["user"]["key_count"], 3)
        self.assertEqual(b_body["user"]["enabled_key_count"], 1, "#250：仅 k-b1 为 active")
        b_cross = {row["id"]: row for row in b_body["keys"]}["k-482-b-cross"]
        self.assertIsNone(b_cross.get("project_id"), "org-b 管理员用户详情清空 org-a 项目标识")
        for needle in ("tm-a", "p-a", "团队 A", "研发部"):
            self.assertNotIn(needle, b_detail.text, "org-b 管理员用户详情不出现 org-a 标识：" + needle)

        # 5) 平台超管：全部原始展示（标识、归属名与计数不被裁剪或脱敏）。
        self.use_account(self.root_id, "internal")
        root_keys_resp = await self.client.get("/api/keys")
        self.assertEqual(root_keys_resp.status_code, 200, root_keys_resp.text)
        root_rows = {row["id"]: row for row in root_keys_resp.json()["keys"]}
        root_team = root_rows["k-482-cross-team"]
        self.assertEqual(root_team.get("team_id"), "tm-b")
        self.assertEqual(root_team.get("project_id"), "p-a")
        root_proj = root_rows["k-482-cross-proj"]
        self.assertEqual(root_proj.get("team_id"), "tm-a")
        self.assertEqual(root_proj.get("project_id"), "p-b")
        self.assertEqual(root_proj.get("default_project_id"), "p-b")
        root_team_key = root_rows["k-482-team-cross"]
        self.assertEqual(root_team_key.get("team_id"), "tm-b")
        self.assertEqual(root_team_key.get("subject_id"), "tm-b")
        self.assertEqual(root_team_key.get("subject_name"), "团队 B")
        self.assertEqual(root_team_key.get("project_id"), "p-a")

        root_cross_detail = await self.client.get("/api/keys/k-482-cross-proj")
        self.assertEqual(root_cross_detail.status_code, 200, root_cross_detail.text)
        root_cpd = root_cross_detail.json()["key"]
        self.assertEqual(root_cpd.get("project_id"), "p-b")
        self.assertEqual(root_cpd.get("default_project_id"), "p-b")
        root_team_key_detail = await self.client.get("/api/keys/k-482-team-cross")
        self.assertEqual(root_team_key_detail.status_code, 200, root_team_key_detail.text)
        root_tkd = root_team_key_detail.json()["key"]
        self.assertEqual(root_tkd.get("team_id"), "tm-b")
        self.assertEqual(root_tkd.get("subject_id"), "tm-b")
        self.assertEqual(root_tkd.get("subject_name"), "团队 B")

        root_org = await self.client.get("/api/organizations/org-a")
        self.assertEqual(root_org.status_code, 200, root_org.text)
        root_embedded = {row["id"]: row for row in root_org.json()["keys"]}
        self.assertEqual(root_embedded["k-482-cross-team"].get("team_id"), "tm-b")
        self.assertEqual(root_embedded["k-482-cross-proj"].get("project_id"), "p-b")
        root_team_detail = await self.client.get("/api/teams/tm-a")
        self.assertEqual(root_team_detail.status_code, 200, root_team_detail.text)
        self.assertEqual(
            {row["id"]: row for row in root_team_detail.json()["keys"]}["k-482-cross-proj"].get("project_id"),
            "p-b",
        )
        root_project_detail = await self.client.get("/api/projects/p-a")
        self.assertEqual(root_project_detail.status_code, 200, root_project_detail.text)
        root_project_keys = {row["id"]: row for row in root_project_detail.json()["keys"]}
        self.assertEqual(root_project_keys["k-482-cross-team"].get("team_id"), "tm-b")
        self.assertEqual(root_project_keys["k-482-team-cross"].get("subject_id"), "tm-b")
        root_user_detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(root_user_detail.status_code, 200, root_user_detail.text)
        root_user = root_user_detail.json()
        root_user_keys = {row["id"]: row for row in root_user["keys"]}
        self.assertEqual(root_user_keys["k-482-cross-team"].get("team_id"), "tm-b")
        self.assertEqual(root_user_keys["k-482-cross-proj"].get("project_id"), "p-b")
        self.assertEqual(root_user_keys["k-482-b-cross"].get("project_id"), "p-a")
        self.assertEqual(root_user["user"]["key_count"], 9)
        self.assertEqual(root_user["user"]["enabled_key_count"], 4)

    async def test_ac1_audit_and_usage_rows_hide_out_of_scope_attribution_identifiers(self):
        # 设计补充：审计/认证/被拒/用量事件与详情时间线先按 admin_org_ids（用量另按既有 projects）过滤；
        # 可见行内范围外归属/来源标识不展示；可见行/计数不因脱敏被删除；平台超管保持原始展示。
        conn = sqlite3.connect(self.registry)
        for cid, offset, scope, target in (
            ("c-482-attr-a", 8200, "org-a", "u-shared@org-a"),
            ("c-482-attr-ab", 8100, "org-a,org-b", "u-shared@org-a"),
            ("c-482-attr-b", 8000, "org-b", "u-shared@org-b"),
            ("c-482-attr-empty", 7900, "", "tm-a"),
        ):
            op_name = "team.disable" if not scope else "org.member.upsert"
            ops = [{"op": op_name, "id": target}]
            conn.execute(
                "INSERT INTO admin_changes (change_id, ts, actor, reason, result, ops_json, category, scope, changes_json) "
                "VALUES (?,?,?,'测试归属口径','applied',?,?,?,?)",
                (
                    cid, self._iso(offset), "root", json.dumps(ops), "permission", scope,
                    json.dumps([{**ops[0], "diff": {}}]),
                ),
            )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, user_id, team_id, org_id, subject_kind, subject_id, "
            "virtual_key_id, project_id, model, status_code, tokens_in, tokens_out) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "req-482-attr", self._iso(7200), "u-shared", "tm-b", "org-a", "team", "tm-b",
                "k-b1", "p-b", "m-alpha", 200, 3, 1,
            ),
        )
        conn.commit()
        conn.close()

        # 1) org-a 管理员：变更 scope 裁剪、认证/被拒/用量事件过滤与行内标识脱敏、时间线同口径。
        self.use_account(self.admin_a, "external")
        changes_resp = await self.client.get("/api/changes?limit=200")
        self.assertEqual(changes_resp.status_code, 200, changes_resp.text)
        change_rows = {row["change_id"]: row for row in changes_resp.json()["changes"]}
        self.assertIn("c-482-attr-a", change_rows)
        self.assertIn("c-482-attr-ab", change_rows, "含本组织 scope 的记录仍返回，不丢行")
        self.assertNotIn("c-482-attr-b", change_rows, "其他组织记录不可见")
        self.assertNotIn("c-482-attr-empty", change_rows, "空 scope 记录不可见")
        for row in change_rows.values():
            self.assertTrue(
                set(row.get("scope") or []) <= {"org-a"},
                "变更行 scope 只展示 admin_org_ids 内组织标识：" + repr(row.get("scope")),
            )
        self.assertNotIn("org-b", changes_resp.text, "变更记录不出现可见范围外组织标识")

        events_resp = await self.client.get("/api/auth/events?limit=100")
        self.assertEqual(events_resp.status_code, 200, events_resp.text)
        actors = {(item.get("actor_id"), item.get("target_account_id")) for item in events_resp.json()["events"]}
        self.assertIn(("u-a-only", "u-a-only"), actors)
        self.assertNotIn(("u-b-only", "u-b-only"), actors, "其他组织成员认证事件不可见")
        for needle in ("u-b-only", "org-b", "tm-b"):
            self.assertNotIn(needle, events_resp.text, "认证事件不出现可见范围外标识：" + needle)

        denied_resp = await self.client.get("/api/denied-requests?limit=100")
        self.assertEqual(denied_resp.status_code, 200, denied_resp.text)
        denied_ids = {row["request_id"] for row in denied_resp.json()["rejected"]}
        self.assertIn("rej-482-a", denied_ids)
        self.assertNotIn("rej-482-b", denied_ids, "其他组织被拒请求不可见")
        self.assertNotIn("org-b", denied_resp.text, "被拒请求不出现可见范围外组织标识")

        usage_resp = await self.client.get("/api/usage/events?hours=24&limit=100")
        self.assertEqual(usage_resp.status_code, 200, usage_resp.text)
        usage_body = usage_resp.json()
        usage_rows = {row["request_id"]: row for row in usage_body["rows"]}
        self.assertIn("req-482-a", usage_rows)
        self.assertIn("req-482-attr", usage_rows, "可见用量事件行不因脱敏被删除")
        self.assertNotIn("req-482-b", usage_rows, "其他组织用量事件不可见")
        self.assertEqual(usage_body["total"], 2, "可见事件总数不变（含跨归属标识行）")
        attr_row = usage_rows["req-482-attr"]
        self.assertEqual(attr_row.get("org_id"), "org-a")
        self.assertIn(attr_row.get("subject_id"), (None, ""), "用量事件行不展示范围外团队主体标识")
        self.assertIn(attr_row.get("virtual_key_id"), (None, ""), "用量事件行不展示范围外密钥标识")
        self.assertIn(attr_row.get("project_id"), (None, ""), "用量事件行不展示范围外项目标识")
        for needle in ("tm-b", "k-b1", "p-b"):
            self.assertNotIn(needle, usage_resp.text, "用量事件不出现可见范围外归属/来源标识：" + needle)

        summary_resp = await self.client.get("/api/usage/events/summary?hours=24")
        self.assertEqual(summary_resp.status_code, 200, summary_resp.text)
        self.assertEqual(summary_resp.json()["total"], 2, "用量事件汇总计数不因脱敏变化")

        by_req = await self.client.get("/api/usage/events/by-request/req-482-attr")
        self.assertEqual(by_req.status_code, 200, by_req.text)
        by_req_body = by_req.json()
        self.assertIsNotNone(by_req_body["event"])
        self.assertIn(by_req_body["event"].get("subject_id"), (None, ""))
        self.assertIn(by_req_body["event"].get("virtual_key_id"), (None, ""))
        self.assertIn(by_req_body["event"].get("project_id"), (None, ""))
        self.assertIsNone(by_req_body["rejected"], "受限角色 by-request 不返回被拒记录")

        detail = await self.client.get("/api/users/u-shared")
        self.assertEqual(detail.status_code, 200, detail.text)
        timeline = detail.json()["timeline"]
        usage_timeline = {item.get("request_id"): item for item in timeline if item.get("source") == "usage"}
        self.assertIn("req-482-attr", usage_timeline, "时间线可见行不因脱敏被删除")
        self.assertIn(usage_timeline["req-482-attr"].get("virtual_key_id"), (None, ""), "时间线不展示范围外密钥标识")
        self.assertNotIn("k-b1", detail.text, "详情时间线不出现可见范围外密钥标识")
        self._assert_no_sensitive(detail.text)

        # 混合角色（A 组织管理员 + B 组织成员）：审计/用量按 admin_org_ids=[org-a] 同口径裁剪与脱敏。
        self.use_account(self.mixed_id, "external")
        mixed_changes = {
            row["change_id"]: row
            for row in (await self.client.get("/api/changes?limit=200")).json()["changes"]
        }
        self.assertIn("c-482-attr-ab", mixed_changes)
        self.assertTrue(set(mixed_changes["c-482-attr-ab"].get("scope") or []) <= {"org-a"})
        mixed_usage = (await self.client.get("/api/usage/events?hours=24&limit=100")).json()
        mixed_attr = {row["request_id"]: row for row in mixed_usage["rows"]}["req-482-attr"]
        self.assertIn(mixed_attr.get("subject_id"), (None, ""))
        self.assertIn(mixed_attr.get("virtual_key_id"), (None, ""))
        self.assertIn(mixed_attr.get("project_id"), (None, ""))

        # 2) org_member（含团队管理员）无 usage.events.read：直接 403，不返回事件明细。
        self.use_account(self.teamadmin_a, "external")
        ta_usage = await self.client.get("/api/usage/events?hours=24&limit=100")
        self.assertEqual(ta_usage.status_code, 403, ta_usage.text)
        self.assertEqual(ta_usage.json().get("action"), "usage.events.read")
        ta_by = await self.client.get("/api/usage/events/by-request/req-482-attr")
        self.assertEqual(ta_by.status_code, 403, ta_by.text)
        self.assertEqual(ta_by.json().get("action"), "usage.events.read")

        # 3) 平台超管：原始展示与全量计数不变。
        self.use_account(self.root_id, "internal")
        root_changes = {
            row["change_id"]: row
            for row in (await self.client.get("/api/changes?limit=200")).json()["changes"]
        }
        self.assertEqual(set(root_changes["c-482-attr-ab"].get("scope") or []), {"org-a", "org-b"}, "平台超管保持原始 scope")
        self.assertIn("c-482-attr-empty", root_changes, "平台超管可见空 scope 记录")
        root_events = (await self.client.get("/api/auth/events?limit=100")).json()["events"]
        root_actors = {(item.get("actor_id"), item.get("target_account_id")) for item in root_events}
        self.assertIn(("u-b-only", "u-b-only"), root_actors)
        root_denied = {row["request_id"] for row in (await self.client.get("/api/denied-requests?limit=100")).json()["rejected"]}
        self.assertIn("rej-482-b", root_denied)
        root_usage_resp = await self.client.get("/api/usage/events?hours=24&limit=100")
        root_usage = root_usage_resp.json()
        root_row = {row["request_id"]: row for row in root_usage["rows"]}["req-482-attr"]
        self.assertEqual(root_row.get("subject_id"), "tm-b", "平台超管保持原始团队主体标识")
        self.assertEqual(root_row.get("virtual_key_id"), "k-b1", "平台超管保持原始密钥标识")
        self.assertEqual(root_row.get("project_id"), "p-b", "平台超管保持原始项目标识")
        self.assertEqual(root_usage["total"], 3)
        root_by = await self.client.get("/api/usage/events/by-request/req-482-attr")
        self.assertEqual(root_by.status_code, 200, root_by.text)
        self.assertEqual(root_by.json()["event"].get("virtual_key_id"), "k-b1")
        root_detail = await self.client.get("/api/users/u-shared")
        root_timeline = {item.get("request_id"): item for item in root_detail.json()["timeline"] if item.get("source") == "usage"}
        self.assertEqual(root_timeline["req-482-attr"].get("virtual_key_id"), "k-b1", "平台超管时间线保持原始密钥标识")


if __name__ == "__main__":
    unittest.main()
