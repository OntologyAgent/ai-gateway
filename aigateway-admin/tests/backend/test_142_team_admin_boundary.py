"""议题 #142：团队管理员边界与独立团队口径（管理面后端测试）。

对应 docs/test/142-团队管理员边界与独立团队口径.md（AC-1 至 AC-4）。
只写测试与夹具，不改实现、设计或需求；密钥哈希/前缀/备注/明文均为明显测试哨兵（SENTINEL-*），
不写任何真实口令、令牌或密钥。临时库全部由 PortalTestBase 的 TemporaryDirectory 创建并收尾清理；
时间戳按当前 UTC 相对生成，不写固定日历日期；断言用本夹具内的集合与相对关系，不硬编码易漂移的全局计数。

覆盖落点：
- AC-1：组织来源团队管理员（org_member + 启用中团队 admin）在本团队添加/改角色/停用/移除成员与
  四个团队邀请路由成功并留审计；internal_member 来源团队管理员仅成员维护与邀请，其他写被拒零变化；
  跨团队/不存在/停用团队与无资格邮箱统一拒绝零变化不泄露存在性；邀请一次性令牌与审计无敏感。
- AC-2：组织来源团队管理员本团队项目新建/编辑/停用/启用/删除与团队密钥/项目密钥按既有动作权限
  签发与管理（密钥细节引用 #101 唯一口径，这里只验跨领域综合边界）；C3：非组织管理员
  project.disable/delete 对同组织其他团队既有项目与不存在项目统一 403 out_of_scope 同句文案，
  project.upsert 旧文案不变；跨团队/跨组织密钥拒绝同文案零变化；internal_member 来源团队管理员
  无项目/密钥写入口且直接提交 403 零变化；chat.use 矩阵不变；审计无敏感。
- AC-3：分角色（平台超管/内部只读/组织管理员/团队管理员/普通成员/无绑定/无角色）读取团队、
  项目、密钥列表与详情（含内嵌成员/项目/密钥/计数与用户嵌套）按既有 can_see_org /
  display_project_ids / can_see_project_display / key_row_visible 裁剪，范围外归属标识按
  mask_key_attribution 与 #482/#483 脱敏；不可见与不存在同 404 或既有 403 no_binding；
  普通成员与无写权限账号会话权限无写动作、直接提交 403 零变化；平台超管全量对照；响应无敏感。
- AC-4：组织来源团队管理员在成员关系停用/降级、团队停用、组织停用后下一次请求立即失效
  （每请求读库、无需重载）；独立团队管理员（org_admin/org_member/internal_member 之一、无组织
  成员关系、目标独立团队启用中 admin）经 HTTP 中间件对四个团队邀请路由按既有邀请规则成功，
  其余成员/项目/密钥写与团队/项目/密钥读取维持 403 no_binding 零变化/不可见；非四个邀请路由
  形状不被宽匹配放行；非管理员/无角色/无组织成员关系账号失败关闭无数据；跨目标统一拒绝
  不泄露存在性；审计无敏感。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import server.main as main
from server.auth import permissions as perm
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

HASH_SENTINEL = "SENTINEL-HASH-142-"
PREFIX_SENTINEL = "SENTINEL-PREFIX-142-"
NOTE_SENTINEL = "SENTINEL-NOTE-142-"
PLAINTEXT_SENTINEL = "SENTINEL-PLAIN-142-"

UNIFIED_PROJECT_DENY = "只能操作所属组织下的项目。"
OLD_TEAM_ADMIN_PROJECT_DENY = "只有启用中的团队管理员可以维护该团队成员与项目。"
KEY_DENY = "只能操作所属组织或本团队的密钥。"
KEY_CREATE_DENY = "只能管理自己担任管理员的团队密钥。"
INVITE_OUT_OF_SCOPE = "无权访问该目标。"

ORGS = ("org-a", "org-b", "org-off")
INPUT_TEAMS = ("tm-a", "tm-a2", "tm-off", "tm-b", "tm-standalone", "tm-standalone2", "tm-standalone-off")
ORG_A_TEAMS = {"tm-a", "tm-a2", "tm-off"}
ALL_TEAMS = set(INPUT_TEAMS)
INPUT_PROJECTS = (
    "p-a", "p-a-off", "p-a2", "p-b", "p-standalone", "p-standalone2", "p-off",
)
ALL_PROJECTS = set(INPUT_PROJECTS)
ORG_A_VISIBLE_PROJECTS = {"p-a", "p-a-off"}

ALL_KEYS = {
    "k-a-team", "k-a-proj", "k-a-offproj", "k-a2-mask", "k-mask",
    "k-a2", "k-b", "k-standalone", "k-noorg",
}
# k-noorg 的 organization_id 为空但挂在 tm-a（org-a）：既有 key_row_visible 以 COALESCE(k.organization_id, t.organization_id)
# 判定归属组织，对绑定 org-a 的角色与其它 tm-a 密钥同口径可见（#143 AC-4）。
TEAM_ADMIN_VISIBLE_KEYS = {"k-a-team", "k-a-proj", "k-a-offproj", "k-a2-mask", "k-mask", "k-noorg"}
ORG_MEMBER_VISIBLE_KEYS = {"k-a-proj", "k-mask", "k-noorg"}
ORG_ADMIN_VISIBLE_KEYS = {
    "k-a-team", "k-a-proj", "k-a-offproj", "k-a2-mask", "k-mask", "k-a2", "k-noorg",
}

KEY_FIELDS = {
    "id", "enabled", "subject_id", "subject_kind", "subject_name", "org_id", "org_kind",
    "org_enabled", "org_name", "user_id", "organization_id", "team_id", "project_id",
    "default_project_id", "agent_id", "is_service_account", "allowed_models", "blocked",
    "status", "expires_at", "created_at", "key_alias", "note", "last_used_at",
}


class TeamAdminBoundary142Tests(PortalTestBase):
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
            ops = doc.get("ops") or []
            changes = self._fake_changes(ops)
            if not plan_only:
                self._fake_apply(doc, ops)
            report = {
                "ok": True,
                "mode": "plan" if plan_only else "apply",
                "change_id": doc.get("change_id"),
                "replayed": False,
                "exit_code": 0,
                "changes": changes,
                "errors": [],
                "reload_required": False,
            }
            secret = None
            if not plan_only and any(isinstance(op, dict) and op.get("op") == "key.create" for op in ops):
                secret = PLAINTEXT_SENTINEL
            return 0, report, "", secret

        self.extra_patches = [
            mock.patch.object(main, "_run_admin", new=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", self.plans),
            mock.patch.object(main, "_gateway_sees_expiry", new=mock.AsyncMock(return_value=True)),
        ]
        for patcher in self.extra_patches:
            patcher.start()

        self._seed_world()
        self._bind_accounts()

        # 登记库补 admin_changes；用量库补 usage_events（时间线用）。
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS admin_changes (
                change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, source_ip TEXT NOT NULL DEFAULT '',
                reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]',
                category TEXT NOT NULL DEFAULT 'config', scope TEXT, detail TEXT NOT NULL DEFAULT '',
                changes_json TEXT NOT NULL DEFAULT '[]'
            );
            """
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS usage_events (
                request_id TEXT PRIMARY KEY, ts TEXT, user_id TEXT, team_id TEXT, agent_id TEXT,
                org_id TEXT, org_kind TEXT, subject_kind TEXT, subject_id TEXT, virtual_key_id TEXT,
                project_id TEXT, application_id TEXT, tool_id TEXT, model TEXT, endpoint_id TEXT,
                status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER, mcp_tool_calls INTEGER,
                mcp_rounds INTEGER, upstream_attempts INTEGER, circuit_probe INTEGER,
                project_source TEXT, application_source TEXT, tool_source TEXT
            );
            """
        )
        conn.commit()
        conn.close()

    async def asyncTearDown(self) -> None:
        for patcher in reversed(self.extra_patches):
            patcher.stop()
        await super().asyncTearDown()

    # ── 夹具 ───────────────────────────────────────────────────────────────

    @staticmethod
    def _iso(offset_seconds: int = 0) -> str:
        value = datetime.now(timezone.utc) - timedelta(seconds=offset_seconds)
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _account(
        self, login: str, *, role: str | None = None, email: str | None = None,
        kind: str = "external", status: str = "active", password: bool = False,
    ) -> str:
        """测试账号：只有需要二次验证的账号才走口令哈希，其余直接写启用账号行以缩短用例耗时。"""
        if password:
            account, invite_info = self.store.create_account(
                login, kind, login, created_by=self.root_id, email=email, invite=True,
            )
            self.store.accept_invite(invite_info["token"], PASSWORD)
            account_id = account["id"]
        else:
            account_id = "u-" + hashlib.sha1(login.encode("utf-8")).hexdigest()[:10]
            conn = sqlite3.connect(self.admin)
            try:
                conn.execute(
                    "INSERT INTO admin_accounts (id, kind, login_name, display_name, status, "
                    "must_change_password, created_by, created_at, email) VALUES (?,?,?,?,?,?,?,?,?)",
                    (account_id, kind, login, login, status, 0, self.root_id, self._iso(), email),
                )
                conn.commit()
            finally:
                conn.close()
        if role is not None:
            self.perm.set_role(account_id, role, updated_by="test")
        return account_id

    def _membership(self, user_id: str, org_id: str, role: str, enabled: int = 1) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?,?,?,?)",
            (user_id, org_id, role, enabled),
        )
        conn.commit()
        conn.close()

    def _team_member(self, team_id: str, user_id: str, role: str, enabled: int = 1) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            (team_id, user_id, role, enabled),
        )
        conn.commit()
        conn.close()

    def _seed_world(self) -> None:
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            f"""
            ALTER TABLE organizations ADD COLUMN models TEXT;
            ALTER TABLE teams ADD COLUMN models TEXT;
            ALTER TABLE projects ADD COLUMN models TEXT;
            ALTER TABLE virtual_keys ADD COLUMN default_project_id TEXT;
            ALTER TABLE virtual_keys ADD COLUMN default_application_id TEXT;
            ALTER TABLE virtual_keys ADD COLUMN default_tool_id TEXT;
            ALTER TABLE virtual_keys ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE virtual_keys ADD COLUMN key_alias TEXT;
            ALTER TABLE virtual_keys ADD COLUMN metadata TEXT;

            DELETE FROM team_memberships;
            DELETE FROM virtual_keys;
            DELETE FROM projects;
            DELETE FROM teams;
            DELETE FROM organization_memberships;
            DELETE FROM users;
            DELETE FROM organizations;

            INSERT INTO organizations (id, tenant_id, kind, enabled, name, models)
                VALUES ('org-a','t1','internal',1,'研发A142','["m-alpha","m-beta","m-gamma"]');
            INSERT INTO organizations (id, tenant_id, kind, enabled, name, models)
                VALUES ('org-b','t1','external',1,'外部B142','["m-gamma"]');
            INSERT INTO organizations (id, tenant_id, kind, enabled, name, models)
                VALUES ('org-off','t1','external',0,'停用组织142',NULL);

            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-a','t1','org-a','团队 A142','team-a142',NULL,1,'["m-alpha","m-beta"]');
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-a2','t1','org-a','团队 A2 142','team-a2-142',NULL,1,'["m-alpha"]');
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-off','t1','org-a','停用团队 142',NULL,NULL,0,'["m-alpha"]');
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-b','t1','org-b','团队 B142','team-b142',NULL,1,'["m-gamma"]');
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-standalone','t1',NULL,'独立团队 142','solo-142',NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-standalone2','t1',NULL,'独立团队 2 142',NULL,NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-standalone-off','t1',NULL,'停用独立团队 142',NULL,NULL,0,NULL);

            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-a','t1','tm-a','proj-a142','项目 A142',NULL,1,'["m-alpha","m-beta"]');
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-a-off','t1','tm-a',NULL,'停用项目 A142',NULL,0,'["m-alpha"]');
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-a2','t1','tm-a2',NULL,'项目 A2 142',NULL,1,'["m-alpha"]');
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-b','t1','tm-b',NULL,'项目 B142',NULL,1,'["m-gamma"]');
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-standalone','t1','tm-standalone',NULL,'独立项目 142',NULL,1,NULL);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-standalone2','t1','tm-standalone2',NULL,'独立项目 2 142',NULL,1,NULL);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-off','t1','tm-off',NULL,'停用团队项目 142',NULL,1,NULL);
            """
        )
        for uid, login, enabled, status in (
            ("u-a1", "alice142", 1, "active"),
            ("u-a2", "bob142", 1, "active"),
            ("u-a3", "carol142", 1, "active"),
            ("u-a-off", "dave142", 1, "active"),
            ("u-b1", "erin142", 1, "active"),
            ("u-standalone", "frank142", 1, "active"),
            ("u-noorg", "grace142", 1, "active"),
        ):
            conn.execute(
                "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
                "VALUES (?, 't1', 'internal', ?, ?, ?, ?, ?)",
                (uid, login, uid, uid, enabled, status),
            )
        conn.executemany(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
            [
                ("u-a1", "org-a", "org_member", 1),
                ("u-a2", "org-a", "org_member", 1),
                ("u-a3", "org-a", "org_member", 1),
                ("u-a-off", "org-a", "org_member", 0),
                ("u-b1", "org-b", "org_member", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            [
                ("tm-a", "u-a1", "user", 1),
                ("tm-a", "u-a2", "user", 1),
                ("tm-b", "u-b1", "user", 1),
                ("tm-standalone", "u-standalone", "user", 1),
            ],
        )
        keys = [
            # id, user, org, team, project, default_project, enabled, is_service_account, alias, hours_ago
            ("k-a-team", None, "org-a", "tm-a", None, None, 1, 1, "alias-a-team", 1),
            ("k-a-proj", "u-a1", "org-a", "tm-a", "p-a", "p-a", 1, 0, "alias-a-proj", 2),
            ("k-a-offproj", "u-a1", "org-a", "tm-a", "p-a-off", None, 1, 0, "alias-a-offproj", 3),
            ("k-a2-mask", "u-a1", "org-a", "tm-a", "p-a2", "p-a2", 1, 0, "alias-a2-mask", 4),
            ("k-mask", "u-a1", "org-a", "tm-b", "p-a", "p-a2", 1, 0, "alias-mask", 5),
            ("k-a2", "u-a2", "org-a", "tm-a2", "p-a2", "p-a2", 1, 0, "alias-a2", 6),
            ("k-b", "u-b1", "org-b", "tm-b", "p-b", "p-b", 1, 0, "alias-b", 7),
            ("k-standalone", "u-standalone", None, "tm-standalone", "p-standalone", "p-standalone", 1, 0, "alias-standalone", 8),
            ("k-noorg", "u-a1", None, "tm-a", "p-a", "p-a", 1, 0, "alias-noorg", 9),
        ]
        for kid, user_id, org, team, project, default_project, enabled, sa, alias, hours_ago in keys:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at, "
                "note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account, "
                "default_project_id, default_application_id, default_tool_id, blocked, key_alias, metadata) "
                "VALUES (?, 't1', ?, ?, ?, NULL, ?, ?, '[]', ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, 0, ?, NULL)",
                (
                    kid, f"{HASH_SENTINEL}{kid}", enabled, f"{PREFIX_SENTINEL}{kid}",
                    self._iso(hours_ago * 3600), f"{NOTE_SENTINEL}{kid}", user_id, org, team, project,
                    sa, default_project, alias,
                ),
            )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.registry)
        conn.execute("DELETE FROM quota_policies WHERE scope_kind = 'team' AND scope_id IN ('tm-a','tm-b')")
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.execute("DELETE FROM usage_daily")
        conn.commit()
        conn.close()

    def _bind_accounts(self) -> None:
        self.readonly_id = self._account("readonly142", role="internal_readonly", kind="internal")
        self.internal_team_admin = self._account("intteam142", role="internal_member", kind="internal")

        self.org_admin_a = self._account("orgadmin142")
        self._membership(self.org_admin_a, "org-a", "org_admin")
        self.org_member_a = self._account("orgmember142")
        self._membership(self.org_member_a, "org-a", "org_member")
        self._team_member("tm-a", self.org_member_a, "user")
        # 需要敏感操作二次验证（/api/auth/reauth）的团队管理员用真实口令哈希。
        self.team_admin_a = self._account("teamadmin142", password=True)
        self._membership(self.team_admin_a, "org-a", "org_member")
        self._team_member("tm-a", self.team_admin_a, "admin")
        self._membership(self.internal_team_admin, "org-a", "org_member")
        self._team_member("tm-a", self.internal_team_admin, "admin")
        self.team_admin_b = self._account("teamadminb142")
        self._membership(self.team_admin_b, "org-b", "org_member")
        self._team_member("tm-b", self.team_admin_b, "admin")

        self.unbound_member = self._account("unbound142", role="org_member")
        self.no_role = self._account("norole142")

        # 独立团队管理员：具备绑定范围角色之一、无组织成员关系、目标独立团队启用中 admin。
        self.sa_org_admin = self._account("saorgadmin142", role="org_admin")
        self._team_member("tm-standalone", self.sa_org_admin, "admin")
        self.sa_org_member = self._account("saorgmember142", role="org_member")
        self._team_member("tm-standalone", self.sa_org_member, "admin")
        self._team_member("tm-standalone-off", self.sa_org_member, "admin")
        self.sa_internal = self._account("sainternal142", role="internal_member", kind="internal")
        self._team_member("tm-standalone", self.sa_internal, "admin")
        self.sa_plain_user = self._account("saplain142", role="org_member")
        self._team_member("tm-standalone", self.sa_plain_user, "user")
        self.sa_other_admin = self._account("saother142", role="org_member")
        self._team_member("tm-standalone2", self.sa_other_admin, "admin")

        # 邀请目标账号：已有启用账号（组织成员/无组织成员关系）、组织成员已停用、账号已停用。
        self.invitee_org = self._account("inviteeorg142", email="invitee-org142@example.invalid")
        self._membership(self.invitee_org, "org-a", "org_member")
        self.invitee_no_org = self._account("inviteenoorg142", email="invitee-noorg142@example.invalid")
        self.invitee_org_off = self._account("inviteeoff142", email="invitee-org-off142@example.invalid")
        self._membership(self.invitee_org_off, "org-a", "org_member", enabled=0)
        self.invitee_disabled = self._account(
            "inviteedis142", email="invitee-dis142@example.invalid", status="disabled"
        )

    # ── 数据库与请求助手 ────────────────────────────────────────────────────

    def _rows(self, db, sql: str, params: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def _exec(self, db, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(db)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _team(self, team_id: str) -> dict | None:
        rows = self._rows(self.keys, "SELECT * FROM teams WHERE id=?", (team_id,))
        return rows[0] if rows else None

    def _project(self, project_id: str) -> dict | None:
        rows = self._rows(self.keys, "SELECT * FROM projects WHERE id=?", (project_id,))
        return rows[0] if rows else None

    def _key(self, key_id: str) -> dict | None:
        rows = self._rows(self.keys, "SELECT * FROM virtual_keys WHERE id=?", (key_id,))
        return rows[0] if rows else None

    def _team_member_row(self, team_id: str, user_id: str) -> tuple[str, bool] | None:
        rows = self._rows(
            self.keys,
            "SELECT role, enabled FROM team_memberships WHERE team_id=? AND user_id=?",
            (team_id, user_id),
        )
        return (rows[0]["role"], bool(rows[0]["enabled"])) if rows else None

    def _audit_rows(self) -> list[dict]:
        return self._rows(self.registry, "SELECT * FROM admin_changes ORDER BY rowid")

    def _auth_events(self, event: str | None = None) -> list[dict]:
        if event:
            rows = self._rows(
                self.admin, "SELECT * FROM admin_auth_events WHERE event=? ORDER BY id", (event,)
            )
        else:
            rows = self._rows(self.admin, "SELECT * FROM admin_auth_events ORDER BY id")
        for row in rows:
            if isinstance(row.get("detail"), str) and row["detail"]:
                try:
                    row["detail"] = json.loads(row["detail"])
                except ValueError:
                    pass
        return rows

    def _invitation_rows(self) -> list[dict]:
        return self._rows(self.admin, "SELECT * FROM admin_invitations ORDER BY rowid")

    def _snapshot(self) -> dict:
        return {
            "org_members": self._rows(
                self.keys,
                "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships ORDER BY user_id, organization_id",
            ),
            "teams": self._rows(self.keys, "SELECT id, organization_id, name, enabled FROM teams ORDER BY id"),
            "team_members": self._rows(
                self.keys,
                "SELECT team_id, user_id, role, enabled FROM team_memberships ORDER BY team_id, user_id",
            ),
            "projects": self._rows(self.keys, "SELECT id, team_id, name, enabled FROM projects ORDER BY id"),
            "keys": self._rows(
                self.keys,
                "SELECT id, enabled, note, blocked, key_alias, expires_at, team_id, project_id FROM virtual_keys ORDER BY id",
            ),
            "invitations": self._rows(
                self.admin,
                "SELECT id, target_type, team_id, email, role, revoked_at, consumed_at FROM admin_invitations ORDER BY id",
            ),
            "changes": self._rows(
                self.registry,
                "SELECT change_id, actor, ops_json, scope FROM admin_changes ORDER BY change_id",
            ),
        }

    @staticmethod
    def _key_id_for(op: dict) -> str:
        digest = hashlib.sha1(json.dumps(op, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        return "k-142-" + digest[:8]

    def _fake_changes(self, ops: list) -> list[dict]:
        changes: list[dict] = []
        for op in ops:
            if not isinstance(op, dict):
                continue
            name = str(op.get("op") or "")
            if name in ("team.member.upsert", "team.member.remove"):
                tid = str(op.get("team_id") or "")
                uid = str(op.get("user_id") or "")
                row = self._team_member_row(tid, uid)
                before = (
                    {"team_id": tid, "user_id": uid, "role": row[0], "enabled": row[1]}
                    if row else None
                )
                after = (
                    {
                        "team_id": tid,
                        "user_id": uid,
                        "role": str(op.get("role") or "user"),
                        "enabled": bool(op.get("enabled", True)),
                    }
                    if name.endswith("upsert") else None
                )
                changes.append({"op": name, "id": uid + "@" + tid, "before": before, "after": after})
            elif name == "project.upsert":
                pid = str(op.get("id") or "")
                row = self._project(pid)
                before = (
                    {"team_id": row["team_id"], "name": row["name"], "enabled": bool(row["enabled"])}
                    if row else None
                )
                after = {
                    "team_id": op.get("team_id"),
                    "name": op.get("name", row["name"] if row else None),
                    "enabled": bool(op.get("enabled", row["enabled"] if row else True)),
                }
                changes.append({"op": name, "id": pid, "before": before, "after": after})
            elif name in ("project.disable", "project.delete"):
                pid = str(op.get("id") or "")
                row = self._project(pid)
                before = {"enabled": bool(row["enabled"])} if row else None
                after = None if name == "project.delete" else {"enabled": False}
                changes.append({"op": name, "id": pid, "before": before, "after": after})
            elif name == "key.create":
                kid = self._key_id_for(op)
                team_id = str(op.get("team_id") or "")
                team = self._team(team_id)
                org_id = op.get("organization_id") or (team["organization_id"] if team else None)
                after = {
                    "id": kid,
                    "enabled": True,
                    "user_id": op.get("user_id"),
                    "team_id": team_id or None,
                    "organization_id": org_id,
                    "owner_project_id": op.get("project_id"),
                    "default_project_id": op.get("default_project_id") or op.get("project_id"),
                    "allowed_models": op.get("allowed_models"),
                    "is_service_account": bool(op.get("service_account")),
                }
                changes.append({
                    "op": name,
                    "id": kid,
                    "before": None,
                    "after": {key: value for key, value in after.items() if value is not None},
                })
            elif name in ("key.set_note", "key.set_alias", "key.set_allowed_models", "key.set_expiry"):
                kid = str(op.get("id") or "")
                row = self._key(kid)
                field = {
                    "key.set_note": "note",
                    "key.set_alias": "key_alias",
                    "key.set_allowed_models": "allowed_models",
                    "key.set_expiry": "expires_at",
                }[name]
                changes.append({
                    "op": name,
                    "id": kid,
                    "before": {field: row[field] if row else None},
                    "after": {field: op.get(field)},
                })
            elif name in ("key.block", "key.unblock", "key.revoke", "key.delete"):
                kid = str(op.get("id") or "")
                row = self._key(kid)
                before = {"enabled": bool(row["enabled"]), "blocked": bool(row["blocked"])} if row else None
                if name == "key.block":
                    after = {"enabled": bool(row["enabled"]) if row else True, "blocked": True}
                elif name == "key.unblock":
                    after = {"enabled": bool(row["enabled"]) if row else True, "blocked": False}
                elif name == "key.revoke":
                    after = {"enabled": False, "blocked": bool(row["blocked"]) if row else False}
                else:
                    after = None
                changes.append({"op": name, "id": kid, "before": before, "after": after})
            else:
                changes.append({"op": name, "id": str(op.get("id") or ""), "before": None, "after": {}})
        return changes

    def _audit_scope_for(self, ops: list) -> str:
        scopes: set[str] = set()
        for op in ops:
            if not isinstance(op, dict):
                continue
            name = str(op.get("op") or "")
            if name.startswith("team.member."):
                team = self._team(str(op.get("team_id") or ""))
                if team and team.get("organization_id"):
                    scopes.add(str(team["organization_id"]))
            elif name.startswith("project."):
                pid = str(op.get("id") or "")
                row = self._project(pid)
                if row is None:
                    team = self._team(str(op.get("team_id") or ""))
                    team_org = team["organization_id"] if team else None
                else:
                    team = self._team(str(row["team_id"] or ""))
                    team_org = team["organization_id"] if team else None
                if team_org:
                    scopes.add(str(team_org))
            elif name.startswith("key."):
                kid = str(op.get("id") or "")
                row = self._key(kid) if kid else None
                if row is not None:
                    org = row.get("organization_id")
                    if not org and row.get("team_id"):
                        team = self._team(str(row["team_id"]))
                        org = team["organization_id"] if team else None
                    if org:
                        scopes.add(str(org))
                else:
                    team = self._team(str(op.get("team_id") or ""))
                    if team and team.get("organization_id"):
                        scopes.add(str(team["organization_id"]))
        return ",".join(sorted(scopes))

    def _fake_apply(self, doc: dict, ops: list) -> None:
        audit_scope = self._audit_scope_for(ops)
        conn = sqlite3.connect(self.keys)
        try:
            for op in ops:
                if not isinstance(op, dict):
                    continue
                name = str(op.get("op") or "")
                if name == "team.member.upsert":
                    conn.execute(
                        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?) "
                        "ON CONFLICT(team_id, user_id) DO UPDATE SET role=excluded.role, enabled=excluded.enabled",
                        (
                            str(op.get("team_id") or ""), str(op.get("user_id") or ""),
                            str(op.get("role") or "user"), 1 if op.get("enabled", True) else 0,
                        ),
                    )
                elif name == "team.member.remove":
                    conn.execute(
                        "DELETE FROM team_memberships WHERE team_id=? AND user_id=?",
                        (str(op.get("team_id") or ""), str(op.get("user_id") or "")),
                    )
                elif name == "project.upsert":
                    pid = str(op.get("id") or "")
                    existing = self._project(pid)
                    if existing is None:
                        conn.execute(
                            "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (
                                pid, str(op.get("tenant_id") or "t1"), op.get("team_id"),
                                op.get("project_alias"), op.get("name"), op.get("description"),
                                1 if op.get("enabled", True) else 0,
                                json.dumps(op.get("models"), ensure_ascii=False) if op.get("models") is not None else None,
                            ),
                        )
                    else:
                        conn.execute(
                            "UPDATE projects SET team_id=?, name=?, description=?, enabled=? WHERE id=?",
                            (
                                op.get("team_id") or existing["team_id"],
                                op.get("name") if op.get("name") is not None else existing["name"],
                                op.get("description") if op.get("description") is not None else existing["description"],
                                1 if op.get("enabled", existing["enabled"]) else 0,
                                pid,
                            ),
                        )
                elif name == "project.disable":
                    conn.execute("UPDATE projects SET enabled=0 WHERE id=?", (str(op.get("id") or ""),))
                elif name == "project.delete":
                    conn.execute("DELETE FROM projects WHERE id=?", (str(op.get("id") or ""),))
                elif name == "key.create":
                    kid = self._key_id_for(op)
                    team_id = str(op.get("team_id") or "") or None
                    team = self._team(team_id) if team_id else None
                    org_id = op.get("organization_id") or (team["organization_id"] if team else None)
                    allowed = op.get("allowed_models")
                    conn.execute(
                        "INSERT OR REPLACE INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, "
                        "created_at, note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, "
                        "is_service_account, default_project_id, default_application_id, default_tool_id, blocked, "
                        "key_alias, metadata) VALUES (?, 't1', ?, 1, ?, NULL, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, 0, ?, NULL)",
                        (
                            kid, f"{HASH_SENTINEL}{kid}", f"{PREFIX_SENTINEL}{kid}", self._iso(),
                            op.get("note"), json.dumps(allowed, ensure_ascii=False) if allowed is not None else None,
                            op.get("user_id"), org_id, team_id, op.get("project_id"),
                            1 if op.get("service_account") else 0,
                            op.get("default_project_id") or op.get("project_id"),
                            op.get("key_alias"),
                        ),
                    )
                elif name == "key.set_note":
                    conn.execute("UPDATE virtual_keys SET note=? WHERE id=?", (op.get("note"), str(op.get("id") or "")))
                elif name == "key.set_alias":
                    conn.execute("UPDATE virtual_keys SET key_alias=? WHERE id=?", (op.get("key_alias"), str(op.get("id") or "")))
                elif name == "key.set_allowed_models":
                    allowed = op.get("allowed_models")
                    conn.execute(
                        "UPDATE virtual_keys SET allowed_models=? WHERE id=?",
                        (json.dumps(allowed, ensure_ascii=False) if allowed is not None else None, str(op.get("id") or "")),
                    )
                elif name == "key.set_expiry":
                    conn.execute("UPDATE virtual_keys SET expires_at=? WHERE id=?", (op.get("expires_at"), str(op.get("id") or "")))
                elif name == "key.block":
                    conn.execute("UPDATE virtual_keys SET blocked=1 WHERE id=?", (str(op.get("id") or ""),))
                elif name == "key.unblock":
                    conn.execute("UPDATE virtual_keys SET blocked=0 WHERE id=?", (str(op.get("id") or ""),))
                elif name == "key.revoke":
                    conn.execute("UPDATE virtual_keys SET enabled=0 WHERE id=?", (str(op.get("id") or ""),))
                elif name == "key.delete":
                    conn.execute("DELETE FROM virtual_keys WHERE id=?", (str(op.get("id") or ""),))
            conn.commit()
        finally:
            conn.close()
        reg = sqlite3.connect(self.registry)
        try:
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
                    audit_scope,
                    "",
                    json.dumps(self._fake_changes(ops), ensure_ascii=False),
                ),
            )
            reg.commit()
        finally:
            reg.close()

    async def _plan(self, ops: list[dict], reason: str = "测试 142"):
        return await self.client.post("/api/change/plan", json={"ops": ops, "reason": reason})

    async def _apply_plan(self, ops: list[dict], reason: str = "测试 142"):
        plan = await self._plan(ops, reason)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        token = body["change_token"]
        self.assertTrue(token, body)
        headers = None
        if body.get("reauth", {}).get("required"):
            issued = await self.client.post(
                "/api/auth/reauth", json={"change_token": token, "password": PASSWORD}
            )
            self.assertEqual(issued.status_code, 200, issued.text)
            headers = {"X-Reauth-Token": issued.json()["reauth_token"]}
        applied = await self.client.post("/api/change/apply", json={"change_token": token}, headers=headers)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        return plan, applied

    def _assert_no_secrets(self, text: str) -> None:
        for needle in (
            HASH_SENTINEL,
            PLAINTEXT_SENTINEL,
            PASSWORD,
            "key_hash",
            "password_hash",
            "token_hash",
        ):
            self.assertNotIn(needle, text, "响应不得泄露敏感信息：" + needle)

    def _assert_no_secrets_in_rows(self, rows: list[dict]) -> None:
        text = json.dumps(rows, ensure_ascii=False, default=str)
        for needle in (HASH_SENTINEL, PLAINTEXT_SENTINEL, PASSWORD, "token_hash"):
            self.assertNotIn(needle, text, "审计不得包含敏感信息：" + needle)

    # ── AC-1 ────────────────────────────────────────────────────────────────

    async def test_ac1_org_team_admin_maintains_own_members_and_invites_with_audit(self):
        self.use_account(self.team_admin_a, "external")
        before_calls = len(self.admin_calls)

        # 添加成员 → 改角色 → 停用 → 移除（最后管理员保护与密钥级联沿用 #141 回归）。
        await self._apply_plan(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-a3", "role": "user", "enabled": True}],
            "团队管理员添加成员",
        )
        self.assertEqual(self._team_member_row("tm-a", "u-a3"), ("user", True))
        await self._apply_plan(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-a3", "role": "admin", "enabled": True}],
            "团队管理员改角色",
        )
        self.assertEqual(self._team_member_row("tm-a", "u-a3"), ("admin", True))
        await self._apply_plan(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-a3", "role": "admin", "enabled": False}],
            "团队管理员停用成员",
        )
        self.assertEqual(self._team_member_row("tm-a", "u-a3"), ("admin", False))
        await self._apply_plan(
            [{"op": "team.member.remove", "team_id": "tm-a", "user_id": "u-a3"}],
            "团队管理员移除成员",
        )
        self.assertIsNone(self._team_member_row("tm-a", "u-a3"))

        audits = self._audit_rows()
        new_audits = [row for row in audits if row["actor"] == self.team_admin_a]
        self.assertEqual(len(new_audits), 4, "四次团队成员维护应各留一条审计")
        self.assertEqual({row["scope"] for row in new_audits}, {"org-a"})
        ops_seen = {json.loads(row["ops_json"])[0]["op"] for row in new_audits}
        self.assertEqual(ops_seen, {"team.member.upsert", "team.member.remove"})
        self._assert_no_secrets_in_rows(new_audits)
        for call in self.admin_calls[before_calls:]:
            self.assertEqual(call["doc"].get("actor"), self.team_admin_a)
        self.assertEqual(self.gateway_reload.await_count, 0, "团队成员维护不需要重载")

        # 四个团队邀请路由成功：创建、列表、重发、撤销。
        created = await self.client.post(
            "/api/teams/tm-a/invitations", json={"email": "invitee-org142@example.invalid", "role": "user"}
        )
        self.assertEqual(created.status_code, 200, created.text)
        body = created.json()
        inv = body["invitation"]
        self.assertEqual(inv["target_type"], "team")
        self.assertEqual(inv["team_id"], "tm-a")
        self.assertEqual(inv["organization_id"], "org-a")
        self.assertEqual(inv["email"], "invitee-org142@example.invalid")
        self.assertEqual(inv["role"], "user")
        self.assertEqual(inv["status"], "pending")
        self.assertEqual(set(body["invite"].keys()), {"token", "link", "expires_at"})
        self.assertTrue(body["invite"]["token"])
        self.assertIsInstance(body["invite"]["expires_at"], int)
        self.assertGreater(body["invite"]["expires_at"], int(time.time()))
        self.assertIn(body["invite"]["token"], body["invite"]["link"])
        inv_id = inv["id"]
        token = body["invite"]["token"]
        self._assert_no_secrets(created.text)

        listed = await self.client.get("/api/teams/tm-a/invitations")
        self.assertEqual(listed.status_code, 200, listed.text)
        items = listed.json()["invitations"]
        self.assertEqual([item["id"] for item in items], [inv_id])
        self.assertNotIn(token, listed.text)
        self.assertNotIn("token_hash", listed.text)
        self._assert_no_secrets(listed.text)

        resent = await self.client.post(f"/api/teams/tm-a/invitations/{inv_id}/resend")
        self.assertEqual(resent.status_code, 200, resent.text)
        resent_body = resent.json()
        self.assertNotEqual(resent_body["invitation"]["id"], inv_id)
        self.assertNotEqual(resent_body["invite"]["token"], token)
        self.assertEqual(set(resent_body["invite"].keys()), {"token", "link", "expires_at"})
        new_id = resent_body["invitation"]["id"]
        revoked = await self.client.post(f"/api/teams/tm-a/invitations/{new_id}/revoke")
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(revoked.json()["invitation"]["status"], "revoked")
        self.assertNotIn("invite", revoked.json())
        self.assertNotIn(resent_body["invite"]["token"], revoked.text)

        # 邀请审计：detail 仅 role/delivery_status/previous_invitation_id，无令牌；列表/响应不含令牌。
        created_events = [e for e in self._auth_events("invitation_created") if e["actor_id"] == self.team_admin_a]
        resent_events = [e for e in self._auth_events("invitation_resent") if e["actor_id"] == self.team_admin_a]
        revoked_events = [e for e in self._auth_events("invitation_revoked") if e["actor_id"] == self.team_admin_a]
        self.assertTrue(created_events and resent_events and revoked_events)
        allowed_create_keys = {
            "role", "delivery_status", "previous_invitation_id",
            "invitation_id", "target_type", "organization_id", "team_id",
        }
        for event in created_events + resent_events:
            self.assertTrue(set(event["detail"].keys()) <= allowed_create_keys, event["detail"])
            self.assertIn("role", event["detail"])
            self.assertIn("delivery_status", event["detail"])
        self.assertIn("previous_invitation_id", resent_events[-1]["detail"])
        self.assertEqual(resent_events[-1]["detail"]["previous_invitation_id"], inv_id)
        allowed_revoke_keys = {"invitation_id", "target_type", "organization_id", "team_id"}
        for event in revoked_events:
            self.assertTrue(set(event["detail"].keys()) <= allowed_revoke_keys, event["detail"])
        self._assert_no_secrets_in_rows(self._auth_events())
        for row in self._invitation_rows():
            row_text = json.dumps(row, ensure_ascii=False, default=str)
            self.assertNotIn(token, row_text)
            self.assertNotIn(resent_body["invite"]["token"], row_text)

        # 团队管理员无 audit.read：审计/认证事件接口不返回。
        for path, action in (("/api/changes", "audit.read"), ("/api/auth/events", "audit.read")):
            denied = await self.client.get(path)
            self.assertEqual(denied.status_code, 403, (path, denied.text))
            self.assertEqual(denied.json().get("action"), action)

    async def test_ac1_internal_member_source_team_admin_only_members_and_invites(self):
        self.use_account(self.internal_team_admin, "internal")

        await self._apply_plan(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-a3", "role": "user", "enabled": True}],
            "内部成员来源团队管理员维护成员",
        )
        self.assertEqual(self._team_member_row("tm-a", "u-a3"), ("user", True))
        invited = await self.client.post(
            "/api/teams/tm-a/invitations", json={"email": "invitee-org142@example.invalid", "role": "user"}
        )
        self.assertEqual(invited.status_code, 200, invited.text)
        self.assertTrue(invited.json()["invite"]["token"])

        # 其他写被拒零变化（项目、密钥、团队生命周期、组织成员）。
        before = self._snapshot()
        calls_before = len(self.admin_calls)
        denied_ops = [
            ("project.upsert", {"op": "project.upsert", "id": "p-x-142", "team_id": "tm-a", "name": "越权项目", "enabled": True}, "project.write"),
            ("project.disable", {"op": "project.disable", "id": "p-a"}, "project.write"),
            ("project.delete", {"op": "project.delete", "id": "p-a"}, "project.write"),
            ("key.create", {"op": "key.create", "team_id": "tm-a", "service_account": True}, "key.write"),
            ("key.set_note", {"op": "key.set_note", "id": "k-a-proj", "note": "越权备注"}, "key.write"),
            ("key.revoke", {"op": "key.revoke", "id": "k-a-proj"}, "key.write"),
            ("team.upsert", {"op": "team.upsert", "id": "tm-a", "organization_id": "org-a", "enabled": True}, "team.write"),
            ("team.disable", {"op": "team.disable", "id": "tm-a"}, "team.write"),
            ("org.member.upsert", {"op": "org.member.upsert", "user_id": "u-a3", "organization_id": "org-a", "user_role": "org_member", "enabled": True}, "team.write"),
        ]
        for label, op, action in denied_ops:
            with self.subTest(op=label):
                denied = await self._plan([op])
                self.assertEqual(denied.status_code, 403, (label, denied.text))
                self.assertEqual(denied.json().get("action"), action, label)
                self.assertEqual(denied.json().get("error"), "forbidden", label)
        self.assertEqual(self._snapshot(), before, "内部成员来源团队管理员越权写零变化")
        self.assertEqual(len(self.admin_calls), calls_before, "拒绝不得进入网关")
        self.assertEqual(self.plans, {}, "拒绝不签发计划令牌")

        # 跨组织团队邀请仍被拒。
        cross = await self.client.post(
            "/api/teams/tm-b/invitations", json={"email": "invitee-org142@example.invalid", "role": "user"}
        )
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(cross.json().get("error"), "out_of_scope")
        cross_plan = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-b", "user_id": "u-b1", "role": "user", "enabled": True}]
        )
        self.assertEqual(cross_plan.status_code, 403, cross_plan.text)

    async def test_ac1_team_admin_cross_team_member_and_invite_same_rejection_no_leak(self):
        self.use_account(self.team_admin_a, "external")
        before = self._snapshot()
        calls_before = len(self.admin_calls)

        member_responses = []
        for team_id in ("tm-b", "tm-ghost-142"):
            response = await self._plan(
                [{"op": "team.member.upsert", "team_id": team_id, "user_id": "u-a3", "role": "user", "enabled": True}]
            )
            self.assertEqual(response.status_code, 403, (team_id, response.text))
            self.assertEqual(response.json().get("error"), "forbidden")
            self.assertEqual(response.json().get("action"), "team.write")
            self.assertEqual(response.json().get("reason"), "out_of_scope")
            member_responses.append(response.json())
        self.assertEqual(member_responses[0], member_responses[1], "跨组织与不存在团队同响应")
        disabled_team = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-off", "user_id": "u-a3", "role": "user", "enabled": True}]
        )
        self.assertEqual(disabled_team.status_code, 403, disabled_team.text)
        self.assertEqual(disabled_team.json().get("reason"), "out_of_scope")
        self.assertEqual(disabled_team.json().get("action"), "team.write")
        self.assertEqual(self._snapshot(), before, "跨团队成员操作零变化")
        self.assertEqual(len(self.admin_calls), calls_before)

        # 成员在所属组织关系停用：拒绝且零变化。
        disabled_target = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-a-off", "role": "user", "enabled": True}]
        )
        self.assertEqual(disabled_target.status_code, 403, disabled_target.text)
        self.assertEqual(disabled_target.json().get("reason"), "out_of_scope")
        self.assertEqual(self._snapshot(), before)

        invite_responses = []
        for team_id in ("tm-b", "tm-ghost-142", "tm-off"):
            response = await self.client.post(
                f"/api/teams/{team_id}/invitations",
                json={"email": "invitee-org142@example.invalid", "role": "user"},
            )
            self.assertEqual(response.status_code, 403, (team_id, response.text))
            self.assertEqual(response.json().get("error"), "out_of_scope")
            invite_responses.append(response.json())
        self.assertEqual(invite_responses[0], invite_responses[1], "跨组织与不存在团队邀请同文案")
        self.assertEqual(invite_responses[0], invite_responses[2], "停用团队邀请同文案")

        # 无资格邮箱（新邮箱、非组织成员、组织成员停用、账号停用）统一 out_of_scope 且不建邀请。
        inv_count_before = len(self._invitation_rows())
        bad_invites = []
        for email in (
            "brand-new-142@example.invalid",
            "invitee-noorg142@example.invalid",
            "invitee-org-off142@example.invalid",
            "invitee-dis142@example.invalid",
        ):
            response = await self.client.post(
                "/api/teams/tm-a/invitations", json={"email": email, "role": "user"}
            )
            self.assertEqual(response.status_code, 403, (email, response.text))
            self.assertEqual(response.json().get("error"), "out_of_scope")
            self.assertEqual(response.json().get("message"), INVITE_OUT_OF_SCOPE)
            bad_invites.append(response.json())
        self.assertTrue(all(item == bad_invites[0] for item in bad_invites))
        self.assertEqual(len(self._invitation_rows()), inv_count_before, "被拒邀请不落库")

    # ── AC-2 ────────────────────────────────────────────────────────────────

    async def test_ac2_org_team_admin_manages_own_projects_and_keys_comprehensive(self):
        self.use_account(self.team_admin_a, "external")

        # 项目：新建 → 编辑 → 停用 → 启用 → 删除。
        await self._apply_plan(
            [{"op": "project.upsert", "id": "p-new-142", "team_id": "tm-a", "name": "新项目 142", "description": "创建", "enabled": True}],
            "团队管理员新建项目",
        )
        self.assertEqual(self._project("p-new-142")["team_id"], "tm-a")
        await self._apply_plan(
            [{"op": "project.upsert", "id": "p-new-142", "team_id": "tm-a", "name": "改名项目 142", "enabled": True}],
            "团队管理员编辑项目",
        )
        self.assertEqual(self._project("p-new-142")["name"], "改名项目 142")
        await self._apply_plan([{"op": "project.disable", "id": "p-new-142"}], "团队管理员停用项目")
        self.assertFalse(bool(self._project("p-new-142")["enabled"]))
        await self._apply_plan(
            [{"op": "project.upsert", "id": "p-new-142", "team_id": "tm-a", "name": "改名项目 142", "enabled": True}],
            "团队管理员启用项目",
        )
        self.assertTrue(bool(self._project("p-new-142")["enabled"]))
        plan_delete, applied_delete = await self._apply_plan(
            [{"op": "project.delete", "id": "p-new-142"}], "团队管理员删除项目"
        )
        self.assertTrue(plan_delete.json()["reauth"]["required"])
        self.assertIn("project.delete", plan_delete.json()["reauth"]["ops"])
        self.assertIsNone(self._project("p-new-142"))

        # 密钥签发（团队成员密钥与团队服务账号密钥）：一次性明文只在签发成功响应出现一次。
        member_create_op = {
            "op": "key.create",
            "user_id": "u-a1",
            "team_id": "tm-a",
            "project_id": "p-a",
            "allowed_models": ["m-alpha"],
            "note": "团队管理员签团队成员密钥",
        }
        plan_member, applied_member = await self._apply_plan([member_create_op], "签发团队成员密钥")
        member_key_id = self._key_id_for(member_create_op)
        self.assertNotIn(PLAINTEXT_SENTINEL, plan_member.text)
        self.assertEqual(applied_member.json().get("secret"), PLAINTEXT_SENTINEL)
        self.assertEqual(applied_member.text.count(PLAINTEXT_SENTINEL), 1)
        created_row = self._key(member_key_id)
        self.assertIsNotNone(created_row)
        self.assertEqual(created_row["team_id"], "tm-a")
        self.assertEqual(created_row["project_id"], "p-a")
        self.assertEqual(created_row["organization_id"], "org-a")

        sa_create_op = {"op": "key.create", "team_id": "tm-a", "service_account": True, "note": "团队管理员签服务账号密钥", "key_alias": "sa-142"}
        _, applied_sa = await self._apply_plan([sa_create_op], "签发团队服务账号密钥")
        self.assertEqual(applied_sa.json().get("secret"), PLAINTEXT_SENTINEL)
        sa_key_id = self._key_id_for(sa_create_op)
        self.assertTrue(bool(self._key(sa_key_id)["is_service_account"]))

        # 密钥动作：备注、别名、可用模型、到期、封禁/解封、吊销、删除（按既有动作权限）。
        future = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        await self._apply_plan([{"op": "key.set_note", "id": "k-a-proj", "note": "新备注142"}], "改备注")
        self.assertEqual(self._key("k-a-proj")["note"], "新备注142")
        await self._apply_plan([{"op": "key.set_alias", "id": "k-a-team", "key_alias": "alias-new-142"}], "改别名")
        self.assertEqual(self._key("k-a-team")["key_alias"], "alias-new-142")
        await self._apply_plan(
            [{"op": "key.set_allowed_models", "id": "k-a-proj", "allowed_models": ["m-alpha"]}], "改可用模型"
        )
        self.assertEqual(json.loads(self._key("k-a-proj")["allowed_models"]), ["m-alpha"])
        await self._apply_plan([{"op": "key.set_expiry", "id": "k-a-proj", "expires_at": future}], "改到期")
        self.assertEqual(self._key("k-a-proj")["expires_at"], future)
        await self._apply_plan([{"op": "key.block", "id": "k-a-proj"}], "封禁")
        self.assertTrue(bool(self._key("k-a-proj")["blocked"]))
        await self._apply_plan([{"op": "key.unblock", "id": "k-a-proj"}], "解封")
        self.assertFalse(bool(self._key("k-a-proj")["blocked"]))
        await self._apply_plan([{"op": "key.revoke", "id": "k-a-team"}], "吊销")
        self.assertFalse(bool(self._key("k-a-team")["enabled"]))
        await self._apply_plan([{"op": "key.delete", "id": "k-a-proj"}], "删除密钥")
        self.assertIsNone(self._key("k-a-proj"))

        # 列表与审计无敏感：一次性明文不进列表/审计；密钥哈希不返回。
        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        listed_ids = {row["id"] for row in listed.json()["keys"]}
        self.assertIn(member_key_id, listed_ids)
        self.assertIn(sa_key_id, listed_ids)
        self._assert_no_secrets(listed.text)
        self.assertNotIn("key_hash", listed.text)
        audits = self._audit_rows()
        self._assert_no_secrets_in_rows(audits)
        scopes = {row["scope"] for row in audits if row["actor"] == self.team_admin_a}
        self.assertEqual(scopes, {"org-a"}, "团队管理员本项目/密钥变更审计 scope 为所属组织")

        # 团队管理员无 audit.read。
        denied = await self.client.get("/api/changes")
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json().get("action"), "audit.read")

    async def test_ac2_project_cross_team_and_missing_unified_message_c3(self):
        self.use_account(self.team_admin_a, "external")
        before = self._snapshot()
        calls_before = len(self.admin_calls)

        # C3：同组织其他团队既有项目与不存在项目统一同一句文案、同 403 out_of_scope。
        disable_existing = await self._plan([{"op": "project.disable", "id": "p-a2"}])
        disable_missing = await self._plan([{"op": "project.disable", "id": "p-ghost-142"}])
        for response in (disable_existing, disable_missing):
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(response.json().get("error"), "forbidden")
            self.assertEqual(response.json().get("action"), "project.write")
            self.assertEqual(response.json().get("reason"), "out_of_scope")
            self.assertEqual(response.json().get("message"), UNIFIED_PROJECT_DENY)
        self.assertEqual(disable_existing.json(), disable_missing.json())

        delete_existing = await self._plan([{"op": "project.delete", "id": "p-a2"}])
        delete_missing = await self._plan([{"op": "project.delete", "id": "p-ghost-142"}])
        for response in (delete_existing, delete_missing):
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(response.json().get("message"), UNIFIED_PROJECT_DENY)
            self.assertEqual(response.json().get("reason"), "out_of_scope")
        self.assertEqual(delete_existing.json(), delete_missing.json())
        self.assertEqual(self._snapshot(), before, "跨团队项目停用/删除被拒零变化")
        self.assertEqual(len(self.admin_calls), calls_before)
        self.assertEqual(self.plans, {})

        # project.upsert 现有文案与断言保持不变（不随 C3 改动）。
        upsert_cross_team = await self._plan(
            [{"op": "project.upsert", "id": "p-x-142", "team_id": "tm-a2", "name": "跨团队项目", "enabled": True}]
        )
        self.assertEqual(upsert_cross_team.status_code, 403, upsert_cross_team.text)
        self.assertIn(OLD_TEAM_ADMIN_PROJECT_DENY, upsert_cross_team.json()["message"])
        self.assertNotEqual(upsert_cross_team.json()["message"], UNIFIED_PROJECT_DENY)

        # 普通成员（非团队管理员）disable/delete 同文案。
        self.use_account(self.org_member_a, "external")
        member_disable = await self._plan([{"op": "project.disable", "id": "p-a"}])
        member_missing = await self._plan([{"op": "project.disable", "id": "p-ghost-142"}])
        for response in (member_disable, member_missing):
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(response.json().get("message"), UNIFIED_PROJECT_DENY)
            self.assertEqual(response.json().get("reason"), "out_of_scope")
        self.assertEqual(member_disable.json(), member_missing.json())
        member_delete = await self._plan([{"op": "project.delete", "id": "p-a"}])
        member_delete_missing = await self._plan([{"op": "project.delete", "id": "p-ghost-142"}])
        self.assertEqual(member_delete.json().get("message"), UNIFIED_PROJECT_DENY)
        self.assertEqual(member_delete.json(), member_delete_missing.json())

        # 组织管理员跨组织/不存在保持同文案。
        self.use_account(self.org_admin_a, "external")
        admin_disable = await self._plan([{"op": "project.disable", "id": "p-b"}])
        admin_missing = await self._plan([{"op": "project.disable", "id": "p-ghost-142"}])
        for response in (admin_disable, admin_missing):
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(response.json().get("message"), UNIFIED_PROJECT_DENY)
            self.assertEqual(response.json().get("reason"), "out_of_scope")
        self.assertEqual(admin_disable.json(), admin_missing.json())
        self.assertEqual(self._snapshot(), before, "所有被拒项目操作零变化")

    async def test_ac2_cross_team_and_cross_org_keys_rejected_same_message_zero_change(self):
        self.use_account(self.team_admin_a, "external")
        before = self._snapshot()
        calls_before = len(self.admin_calls)

        responses = []
        for key_id in ("k-a2", "k-b", "k-ghost-142"):
            response = await self._plan([{"op": "key.set_note", "id": key_id, "note": "越权"}])
            self.assertEqual(response.status_code, 403, (key_id, response.text))
            self.assertEqual(response.json().get("error"), "forbidden")
            self.assertEqual(response.json().get("action"), "key.write")
            self.assertEqual(response.json().get("reason"), "out_of_scope")
            self.assertEqual(response.json().get("message"), KEY_DENY)
            responses.append(response.json())
        self.assertEqual(responses[0], responses[1], "同组织其他团队与跨组织密钥同文案")
        self.assertEqual(responses[0], responses[2], "跨团队与不存在密钥同文案")
        for op_name in ("key.revoke", "key.delete", "key.block", "key.set_expiry"):
            with self.subTest(op=op_name):
                op: dict = {"op": op_name, "id": "k-a2"}
                if op_name == "key.set_expiry":
                    op["expires_at"] = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
                denied = await self._plan([op])
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("message"), KEY_DENY)

        create_responses = []
        for team_id in ("tm-a2", "tm-b", "tm-ghost-142"):
            response = await self._plan([{"op": "key.create", "team_id": team_id, "service_account": True}])
            self.assertEqual(response.status_code, 403, (team_id, response.text))
            self.assertEqual(response.json().get("error"), "forbidden")
            self.assertEqual(response.json().get("action"), "key.write")
            self.assertEqual(response.json().get("reason"), "out_of_scope")
            self.assertEqual(response.json().get("message"), KEY_CREATE_DENY)
            create_responses.append(response.json())
        self.assertTrue(all(item == create_responses[0] for item in create_responses))

        personal = await self._plan([{"op": "key.create", "user_id": "u-a1"}])
        self.assertEqual(personal.status_code, 403, personal.text)
        self.assertEqual(personal.json().get("message"), "团队管理员只能签发归属本团队的密钥。")

        self.assertEqual(self._snapshot(), before, "跨团队/跨组织密钥被拒零变化")
        self.assertEqual(len(self.admin_calls), calls_before, "拒绝不得进入网关")
        self.assertEqual(self.plans, {})

    async def test_ac2_internal_member_no_project_key_entry_and_chat_matrix_unchanged(self):
        self.use_account(self.internal_team_admin, "internal")
        before = self._snapshot()
        calls_before = len(self.admin_calls)
        for op in (
            {"op": "project.upsert", "id": "p-x-142", "team_id": "tm-a", "name": "越权项目", "enabled": True},
            {"op": "project.disable", "id": "p-a"},
            {"op": "project.delete", "id": "p-a"},
            {"op": "key.create", "team_id": "tm-a", "service_account": True},
            {"op": "key.set_note", "id": "k-a-proj", "note": "越权备注"},
            {"op": "key.revoke", "id": "k-a-proj"},
        ):
            with self.subTest(op=op["op"]):
                denied = await self._plan([op])
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "forbidden")
                self.assertEqual(denied.json().get("action"), "project.write" if op["op"].startswith("project.") else "key.write")
        self.assertEqual(self._snapshot(), before, "内部成员来源团队管理员项目/密钥写被拒零变化")
        self.assertEqual(len(self.admin_calls), calls_before)

        # 会话权限无项目/密钥写动作、无对话与审计；保留绑定读与团队邀请。
        session = await self.client.get("/api/auth/session")
        self.assertEqual(session.status_code, 200, session.text)
        actions = set(session.json()["permissions"]["actions"])
        self.assertIn("team.read", actions)
        self.assertIn("project.read", actions)
        self.assertIn("key.read", actions)
        self.assertIn("team.invite", actions)
        for action in ("project.write", "key.write", "team.write", "chat.use", "audit.read"):
            self.assertNotIn(action, actions, action)

        # 团队管理员与组织角色无对话入口；权限矩阵不变。
        for account, kind in (
            (self.team_admin_a, "external"),
            (self.org_member_a, "external"),
            (self.org_admin_a, "external"),
            (self.internal_team_admin, "internal"),
            (self.unbound_member, "external"),
        ):
            with self.subTest(account=account):
                self.use_account(account, kind)
                chat = await self.client.get("/api/chat/info")
                self.assertEqual(chat.status_code, 403, chat.text)
                self.assertEqual(chat.json().get("action"), "chat.use")
        self.use_account(self.root_id, "internal")
        root_chat = await self.client.get("/api/chat/info")
        self.assertEqual(root_chat.status_code, 200, root_chat.text)

        for role in ("org_admin", "org_member", "internal_member"):
            self.assertFalse(perm.evaluate(role, "team.invite", bound=False).allowed, role)
            self.assertTrue(perm.evaluate(role, "team.invite", bound=True).allowed, role)
            self.assertNotIn("chat.use", perm.allowed_actions(role), role)
        self.assertFalse(perm.evaluate("internal_member", "project.write", bound=True).allowed)
        self.assertFalse(perm.evaluate("internal_member", "key.write", bound=True).allowed)
        self.assertFalse(perm.evaluate("internal_member", "chat.use").allowed)

    # ── AC-3 ────────────────────────────────────────────────────────────────

    async def _get_json(self, path: str, *, status: int = 200) -> dict:
        response = await self.client.get(path)
        self.assertEqual(response.status_code, status, f"{path}: {response.text}")
        return response.json()

    async def _list_key_ids(self, path: str = "/api/keys") -> set[str]:
        body = await self._get_json(path)
        return {row["id"] for row in body["keys"]}

    def _assert_masked_key(self, row: dict, *, team_id, project_id, default_project_id=None, subject_id=None):
        self.assertEqual(row.get("team_id"), team_id, row)
        self.assertEqual(row.get("project_id"), project_id, row)
        if default_project_id is not None or "default_project_id" in row:
            self.assertEqual(row.get("default_project_id"), default_project_id, row)
        if subject_id is not None:
            self.assertEqual(row.get("subject_id"), subject_id, row)

    async def test_ac3_bound_roles_read_trimmed_masked_and_missing_same_as_forbidden(self):
        cases = [
            {
                "name": "org_admin_a",
                "account": self.org_admin_a,
                "kind": "external",
                "projects": {"p-a", "p-a-off", "p-a2"},
                "detail_projects_tm_a": {"p-a", "p-a-off"},
                "detail_projects_tm_a2": {"p-a2"},
                "detail_keys_tm_a2": {"k-a2"},
                "keys": ORG_ADMIN_VISIBLE_KEYS,
                "hidden_team": "tm-b",
                "hidden_project": "p-b",
                "hidden_key": "k-b",
                "mask": {
                    "k-a2-mask": ("tm-a", "p-a2", "p-a2", "u-a1"),
                    "k-mask": (None, "p-a", "p-a2", "u-a1"),
                },
                "user_keys": {"k-a-proj", "k-a-offproj", "k-a2-mask", "k-mask", "k-noorg"},
                "detail_keys_tm_a": {"k-a-team", "k-a-proj", "k-a-offproj", "k-a2-mask", "k-noorg"},
            },
            {
                "name": "team_admin_a",
                "account": self.team_admin_a,
                "kind": "external",
                "projects": {"p-a", "p-a-off"},
                "detail_projects_tm_a": {"p-a", "p-a-off"},
                "detail_projects_tm_a2": set(),
                "detail_keys_tm_a2": set(),
                "keys": TEAM_ADMIN_VISIBLE_KEYS,
                "hidden_team": "tm-b",
                "hidden_project": "p-a2",
                "hidden_key": "k-a2",
                "mask": {
                    "k-a2-mask": ("tm-a", None, None, "u-a1"),
                    "k-mask": (None, "p-a", None, "u-a1"),
                },
                "user_keys": {"k-a-proj", "k-a-offproj", "k-a2-mask", "k-mask", "k-noorg"},
                "detail_keys_tm_a": {"k-a-team", "k-a-proj", "k-a-offproj", "k-a2-mask", "k-noorg"},
            },
            {
                "name": "org_member_a",
                "account": self.org_member_a,
                "kind": "external",
                "projects": {"p-a", "p-a-off"},
                "detail_projects_tm_a": {"p-a", "p-a-off"},
                "detail_projects_tm_a2": set(),
                "detail_keys_tm_a2": set(),
                "keys": ORG_MEMBER_VISIBLE_KEYS,
                "hidden_team": "tm-b",
                "hidden_project": "p-a2",
                "hidden_key": "k-a2",
                "mask": {
                    "k-mask": (None, "p-a", None, "u-a1"),
                },
                "user_keys": {"k-a-proj", "k-mask", "k-noorg"},
                "detail_keys_tm_a": {"k-a-proj", "k-noorg"},
            },
        ]
        for case in cases:
            with self.subTest(role=case["name"]):
                self.use_account(case["account"], case["kind"])
                # 团队列表与详情：范围按 can_see_org；计数与可见内嵌一致。
                teams_body = await self._get_json("/api/teams")
                self._assert_no_secrets(json.dumps(teams_body, ensure_ascii=False))
                team_ids = {row["id"] for row in teams_body["teams"]}
                self.assertEqual(team_ids, ORG_A_TEAMS, case["name"])
                listed = {row["id"]: row for row in teams_body["teams"]}
                for team_id in team_ids:
                    detail = await self._get_json(f"/api/teams/{team_id}")
                    self._assert_no_secrets(json.dumps(detail, ensure_ascii=False))
                    self.assertEqual(detail["team"]["id"], team_id)
                    self.assertEqual(listed[team_id]["member_count"], len(detail["members"]), team_id)
                    self.assertEqual(listed[team_id]["project_count"], len(detail["projects"]), team_id)
                    self.assertEqual(listed[team_id]["key_count"], len(detail["keys"]), team_id)

                tm_a = await self._get_json("/api/teams/tm-a")
                self.assertEqual({p["id"] for p in tm_a["projects"]}, case["detail_projects_tm_a"], case["name"])
                self.assertEqual({k["id"] for k in tm_a["keys"]}, case["detail_keys_tm_a"], case["name"])
                tm_a2 = await self._get_json("/api/teams/tm-a2")
                self.assertEqual({p["id"] for p in tm_a2["projects"]}, case["detail_projects_tm_a2"], case["name"])
                self.assertEqual({k["id"] for k in tm_a2["keys"]}, case["detail_keys_tm_a2"], case["name"])

                # 团队不可见与不存在同 404 同响应。
                cross_team = await self.client.get(f"/api/teams/{case['hidden_team']}")
                ghost_team = await self.client.get("/api/teams/tm-ghost-142")
                for resp in (cross_team, ghost_team):
                    self.assertEqual(resp.status_code, 404, resp.text)
                    self.assertEqual(resp.json().get("error"), "team_not_found")
                self.assertEqual(cross_team.json(), ghost_team.json())

                # 项目列表与详情：按 display_project_ids / can_see_project_display 裁剪。
                projects_body = await self._get_json("/api/projects")
                self._assert_no_secrets(json.dumps(projects_body, ensure_ascii=False))
                project_rows = {row["id"]: row for row in projects_body["projects"]}
                self.assertEqual(set(project_rows), case["projects"], case["name"])
                for project_id, row in project_rows.items():
                    detail = await self._get_json(f"/api/projects/{project_id}")
                    self.assertEqual(row["key_count"], len(detail["keys"]), (case["name"], project_id))
                    if project_id == "p-a":
                        self.assertEqual(
                            {k["id"] for k in detail["keys"]},
                            {"k-a-proj", "k-mask", "k-noorg"},
                            case["name"],
                        )
                cross_project = await self.client.get(f"/api/projects/{case['hidden_project']}")
                ghost_project = await self.client.get("/api/projects/p-ghost-142")
                for resp in (cross_project, ghost_project):
                    self.assertEqual(resp.status_code, 404, resp.text)
                    self.assertEqual(resp.json().get("error"), "project_not_found")
                self.assertEqual(cross_project.json(), ghost_project.json())

                # 密钥列表：key_row_visible 裁剪 + mask_key_attribution 清空范围外归属标识。
                keys_body = await self._get_json("/api/keys")
                keys_text = json.dumps(keys_body, ensure_ascii=False)
                self._assert_no_secrets(keys_text)
                self.assertNotIn("key_hash", keys_text)
                key_rows = {row["id"]: row for row in keys_body["keys"]}
                self.assertEqual(set(key_rows), case["keys"], case["name"])
                for row in key_rows.values():
                    self.assertTrue(KEY_FIELDS.issubset(set(row.keys())), sorted(row.keys()))
                for key_id, expected in case["mask"].items():
                    team_id, project_id, default_project_id, subject_id = expected
                    self._assert_masked_key(
                        key_rows[key_id],
                        team_id=team_id,
                        project_id=project_id,
                        default_project_id=default_project_id,
                        subject_id=subject_id,
                    )
                if "k-mask" in key_rows and case["name"] == "team_admin_a":
                    self.assertEqual(key_rows["k-mask"]["subject_kind"], "person")
                # 不可见密钥整行不返回，详情与不存在同 404 同响应。
                invisible_ids = ALL_KEYS - case["keys"]
                for key_id in invisible_ids:
                    self.assertNotIn(f'"{key_id}"', keys_text)
                cross_key = await self.client.get(f"/api/keys/{case['hidden_key']}")
                ghost_key = await self.client.get("/api/keys/k-ghost-142")
                for resp in (cross_key, ghost_key):
                    self.assertEqual(resp.status_code, 404, resp.text)
                    self.assertEqual(resp.json().get("error"), "key_not_found")
                self.assertEqual(cross_key.json(), ghost_key.json())

                # 用户列表/详情嵌套按同一范围裁剪：组织/团队/密钥/计数。
                users_body = await self._get_json("/api/users")
                users_text = json.dumps(users_body, ensure_ascii=False)
                self._assert_no_secrets(users_text)
                user_ids = {row["id"] for row in users_body["users"]}
                self.assertIn("u-a1", user_ids)
                self.assertNotIn("u-b1", user_ids)
                user_detail = await self._get_json("/api/users/u-a1")
                self._assert_no_secrets(json.dumps(user_detail, ensure_ascii=False))
                self.assertEqual({o["organization_id"] for o in user_detail["organizations"]}, {"org-a"})
                self.assertIn("tm-a", {t["team_id"] for t in user_detail["teams"]})
                self.assertNotIn("tm-b", {t["team_id"] for t in user_detail["teams"]})
                self.assertEqual({k["id"] for k in user_detail["keys"]}, case["user_keys"], case["name"])
                self.assertEqual(user_detail["user"]["key_count"], len(case["user_keys"]))
                # #250：enabled_key_count 统一为可见密钥中 status=="active" 的行数（不再按 enabled 列计数）。
                self.assertEqual(
                    user_detail["user"]["enabled_key_count"],
                    sum(1 for k in user_detail["keys"] if k["status"] == "active"),
                )
                cross_user = await self.client.get("/api/users/u-b1")
                ghost_user = await self.client.get("/api/users/u-ghost-142")
                for resp in (cross_user, ghost_user):
                    self.assertEqual(resp.status_code, 404, resp.text)
                    self.assertEqual(resp.json().get("error"), "user_not_found")
                self.assertEqual(cross_user.json(), ghost_user.json())

    async def test_ac3_readonly_and_platform_admin_full_view_and_unbound_no_binding(self):
        for account, kind in ((self.root_id, "internal"), (self.readonly_id, "internal")):
            with self.subTest(account=account):
                self.use_account(account, kind)
                teams_body = await self._get_json("/api/teams")
                self.assertEqual({row["id"] for row in teams_body["teams"]}, ALL_TEAMS)
                projects_body = await self._get_json("/api/projects")
                self.assertEqual({row["id"] for row in projects_body["projects"]}, ALL_PROJECTS)
                keys_body = await self._get_json("/api/keys")
                key_rows = {row["id"]: row for row in keys_body["keys"]}
                self.assertEqual(set(key_rows), ALL_KEYS)
                # 不受限角色原始展示：不脱敏范围外归属标识。
                self.assertEqual(key_rows["k-mask"]["team_id"], "tm-b")
                self.assertEqual(key_rows["k-mask"]["project_id"], "p-a")
                self.assertEqual(key_rows["k-mask"]["default_project_id"], "p-a2")
                self.assertEqual(key_rows["k-a2-mask"]["project_id"], "p-a2")
                self.assertIsNone(key_rows["k-noorg"]["organization_id"])
                self.assertIsNone(key_rows["k-standalone"]["organization_id"])
                self._assert_no_secrets(json.dumps(keys_body, ensure_ascii=False))
                # 详情全量。
                tm_b = await self._get_json("/api/teams/tm-b")
                self.assertEqual({k["id"] for k in tm_b["keys"]}, {"k-b", "k-mask"})
                p_a = await self._get_json("/api/projects/p-a")
                self.assertEqual({k["id"] for k in p_a["keys"]}, {"k-a-proj", "k-mask", "k-noorg"})
                user_b = await self._get_json("/api/users/u-b1")
                self.assertEqual({k["id"] for k in user_b["keys"]}, {"k-b"})
                self._assert_no_secrets(json.dumps(user_b, ensure_ascii=False))

        # 只读账号会话有读与对话、无写动作与团队邀请；直接提交 403 零变化（见 AC-3 写面用例）。
        self.use_account(self.readonly_id, "internal")
        session = await self._get_json("/api/auth/session")
        actions = set(session["permissions"]["actions"])
        self.assertIn("team.read", actions)
        self.assertIn("project.read", actions)
        self.assertIn("key.read", actions)
        self.assertIn("chat.use", actions)
        for action in ("team.write", "project.write", "key.write", "team.invite"):
            self.assertNotIn(action, actions, action)

        # 无绑定账号与无角色账号：读列表与详情均既有 403 no_binding / no_role，零数据。
        for account, kind, reason in (
            (self.unbound_member, "external", "no_binding"),
            (self.no_role, "external", "no_role"),
        ):
            with self.subTest(account=account):
                self.use_account(account, kind)
                for path, action in (
                    ("/api/teams", "team.read"),
                    ("/api/teams/tm-a", "team.read"),
                    ("/api/projects", "project.read"),
                    ("/api/projects/p-a", "project.read"),
                    ("/api/keys", "key.read"),
                    ("/api/keys/k-a-proj", "key.read"),
                ):
                    denied = await self.client.get(path)
                    self.assertEqual(denied.status_code, 403, (path, denied.text))
                    self.assertEqual(denied.json().get("error"), "forbidden")
                    self.assertEqual(denied.json().get("action"), action)
                    self.assertEqual(denied.json().get("reason"), reason)
                    for token in ("tm-a", "p-a", "k-a-proj", "k-a"):
                        self.assertNotIn(token, denied.text.replace('"action"', ""))
                session = await self._get_json("/api/auth/session")
                self.assertEqual(session["permissions"]["actions"], [])

    async def test_ac3_member_and_no_write_accounts_no_write_entry_and_direct_submit_denied(self):
        # 普通成员（组织成员非团队管理员）：会话有绑定读与邀请，无写动作；直接提交 403 零变化。
        self.use_account(self.org_member_a, "external")
        session = await self._get_json("/api/auth/session")
        actions = set(session["permissions"]["actions"])
        for action in ("team.read", "project.read", "key.read", "team.invite"):
            self.assertIn(action, actions)
        # 普通成员按矩阵「仅绑定范围」可拿动作名，但无管理组织/团队范围，页面写入口按写范围隐藏
        # （前端 deriveWriteScope 与 canManage* 由 #141/#482 既有纯函数用例守卫）；对话与审计无权限。
        for action in ("chat.use", "audit.read"):
            self.assertNotIn(action, actions, action)
        before = self._snapshot()
        calls_before = len(self.admin_calls)
        for op, action, message in (
            ({"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-a3", "role": "user", "enabled": True}, "team.write", OLD_TEAM_ADMIN_PROJECT_DENY),
            ({"op": "team.member.remove", "team_id": "tm-a", "user_id": "u-a2"}, "team.write", OLD_TEAM_ADMIN_PROJECT_DENY),
            ({"op": "project.upsert", "id": "p-x-142", "team_id": "tm-a", "name": "越权项目", "enabled": True}, "project.write", OLD_TEAM_ADMIN_PROJECT_DENY),
            ({"op": "key.create", "team_id": "tm-a", "service_account": True}, "key.write", KEY_CREATE_DENY),
            ({"op": "key.set_note", "id": "k-a-proj", "note": "越权"}, "key.write", KEY_DENY),
        ):
            with self.subTest(op=op["op"]):
                denied = await self._plan([op])
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "forbidden")
                self.assertEqual(denied.json().get("action"), action)
                self.assertEqual(denied.json().get("reason"), "out_of_scope")
                self.assertEqual(denied.json().get("message"), message)
        invite_denied = await self.client.post(
            "/api/teams/tm-a/invitations", json={"email": "invitee-org142@example.invalid", "role": "user"}
        )
        self.assertEqual(invite_denied.status_code, 403, invite_denied.text)
        self.assertEqual(invite_denied.json().get("error"), "out_of_scope")
        self.assertEqual(self._snapshot(), before, "普通成员直接提交写入被拒零变化")
        self.assertEqual(len(self.admin_calls), calls_before)
        self.assertEqual(self.plans, {})

        # 无写权限账号（内部只读）：会话无写动作；直接提交按动作 403 零变化。
        self.use_account(self.readonly_id, "internal")
        before = self._snapshot()
        calls_before = len(self.admin_calls)
        for op, action in (
            ({"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-a3", "role": "user", "enabled": True}, "team.write"),
            ({"op": "project.upsert", "id": "p-x-142", "team_id": "tm-a", "name": "越权项目", "enabled": True}, "project.write"),
            ({"op": "key.create", "team_id": "tm-a", "service_account": True}, "key.write"),
        ):
            with self.subTest(account="readonly", op=op["op"]):
                denied = await self._plan([op])
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("error"), "forbidden")
                self.assertEqual(denied.json().get("action"), action)
                self.assertEqual(denied.json().get("reason"), "forbidden")
        invite_denied = await self.client.post(
            "/api/teams/tm-a/invitations", json={"email": "invitee-org142@example.invalid", "role": "user"}
        )
        self.assertEqual(invite_denied.status_code, 403, invite_denied.text)
        self.assertEqual(invite_denied.json().get("action"), "team.invite")
        self.assertEqual(self._snapshot(), before, "无写权限账号直接提交写入被拒零变化")
        self.assertEqual(len(self.admin_calls), calls_before)
        self.assertEqual(self.plans, {})

        # 团队管理员会话有写动作但无对话/审计；对照组保持矩阵不变。
        self.use_account(self.team_admin_a, "external")
        session = await self._get_json("/api/auth/session")
        actions = set(session["permissions"]["actions"])
        for action in ("team.write", "project.write", "key.write", "team.read", "project.read", "key.read", "team.invite"):
            self.assertIn(action, actions, action)
        for action in ("chat.use", "audit.read"):
            self.assertNotIn(action, actions, action)
        self.use_account(self.org_admin_a, "external")
        admin_session = await self._get_json("/api/auth/session")
        admin_actions = set(admin_session["permissions"]["actions"])
        self.assertIn("audit.read", admin_actions)
        self.assertNotIn("chat.use", admin_actions)

    # ── AC-4 ────────────────────────────────────────────────────────────────

    async def test_ac4_org_team_admin_immediate_invalidation_after_membership_team_org_change(self):
        scenarios = [
            (
                "member_disabled",
                "UPDATE team_memberships SET enabled=0 WHERE team_id='tm-a' AND user_id=?",
                (self.team_admin_a,),
                "UPDATE team_memberships SET enabled=1 WHERE team_id='tm-a' AND user_id=?",
                "out_of_scope",
                {"error": "out_of_scope", "message": INVITE_OUT_OF_SCOPE},
            ),
            (
                "demoted_to_user",
                "UPDATE team_memberships SET role='user' WHERE team_id='tm-a' AND user_id=?",
                (self.team_admin_a,),
                "UPDATE team_memberships SET role='admin' WHERE team_id='tm-a' AND user_id=?",
                "out_of_scope",
                {"error": "out_of_scope", "message": INVITE_OUT_OF_SCOPE},
            ),
            (
                "team_disabled",
                "UPDATE teams SET enabled=0 WHERE id='tm-a'",
                (),
                "UPDATE teams SET enabled=1 WHERE id='tm-a'",
                "out_of_scope",
                {"error": "out_of_scope", "message": INVITE_OUT_OF_SCOPE},
            ),
            (
                "org_disabled",
                "UPDATE organizations SET enabled=0 WHERE id='org-a'",
                (),
                "UPDATE organizations SET enabled=1 WHERE id='org-a'",
                "no_role",
                {"error": "forbidden", "action": "team.invite", "reason": "no_role"},
            ),
        ]
        self.use_account(self.team_admin_a, "external")
        for name, mutate_sql, mutate_args, restore_sql, plan_reason, invite_expect in scenarios:
            with self.subTest(scenario=name):
                self._exec(self.keys, mutate_sql, mutate_args)
                try:
                    before = self._snapshot()
                    calls_before = len(self.admin_calls)
                    self.plans.clear()
                    denied = await self._plan(
                        [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-a3", "role": "user", "enabled": True}]
                    )
                    self.assertEqual(denied.status_code, 403, (name, denied.text))
                    self.assertEqual(denied.json().get("error"), "forbidden", name)
                    self.assertEqual(denied.json().get("action"), "team.write", name)
                    self.assertEqual(denied.json().get("reason"), plan_reason, name)
                    invite = await self.client.post(
                        "/api/teams/tm-a/invitations",
                        json={"email": "invitee-org142@example.invalid", "role": "user"},
                    )
                    self.assertEqual(invite.status_code, 403, (name, invite.text))
                    for field, expected in invite_expect.items():
                        self.assertEqual(invite.json().get(field), expected, (name, field))
                    self.assertEqual(self._snapshot(), before, (name, "失效后立即被拒零变化"))
                    self.assertEqual(len(self.admin_calls), calls_before, name)
                    self.assertEqual(self.plans, {}, name)
                finally:
                    self._exec(self.keys, restore_sql, mutate_args)
        self.assertEqual(self.gateway_reload.await_count, 0, "即时失效与状态变更不触发重载")

        # 恢复后对照：同一管理员可再次操作。
        restored = await self._plan(
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-a3", "role": "user", "enabled": True}]
        )
        self.assertEqual(restored.status_code, 200, restored.text)

    async def test_ac4_standalone_admins_use_four_invite_routes_via_middleware_other_surfaces_fail_closed(self):
        role_accounts = [
            ("org_admin", self.sa_org_admin, "external"),
            ("org_member", self.sa_org_member, "external"),
            ("internal_member", self.sa_internal, "internal"),
        ]
        for role, account, kind in role_accounts:
            with self.subTest(role=role):
                self.use_account(account, kind)

                # 会话权限：绑定角色在无组织成员关系时所有动作失败关闭 → 页面无入口、无矩阵外动作。
                session = await self._get_json("/api/auth/session")
                self.assertEqual(session["permissions"]["actions"], [], role)

                # 四个团队邀请路由经完整 HTTP 中间件成功。
                listed_before = await self.client.get("/api/teams/tm-standalone/invitations")
                self.assertEqual(listed_before.status_code, 200, (role, listed_before.text))
                self.assertIsInstance(listed_before.json()["invitations"], list)
                self.assertNotIn("token_hash", listed_before.text)

                created = await self.client.post(
                    "/api/teams/tm-standalone/invitations",
                    json={"email": "invitee-noorg142@example.invalid", "role": "user"},
                )
                self.assertEqual(created.status_code, 200, (role, created.text))
                body = created.json()
                invitation = body["invitation"]
                self.assertEqual(invitation["target_type"], "team")
                self.assertEqual(invitation["team_id"], "tm-standalone")
                self.assertIsNone(invitation["organization_id"])
                self.assertEqual(invitation["email"], "invitee-noorg142@example.invalid")
                self.assertEqual(invitation["status"], "pending")
                self.assertEqual(set(body["invite"].keys()), {"token", "link", "expires_at"})
                self.assertTrue(body["invite"]["token"])
                self.assertIn(body["invite"]["token"], body["invite"]["link"])
                inv_id = invitation["id"]
                token = body["invite"]["token"]
                self._assert_no_secrets(created.text)

                # 既有邀请规则：独立团队管理员只能邀请已有启用账号（不要求组织成员关系），不能新增账号。
                for bad_email in ("brand-new-142@example.invalid", "invitee-dis142@example.invalid"):
                    with self.subTest(role=role, bad_email=bad_email):
                        bad = await self.client.post(
                            "/api/teams/tm-standalone/invitations",
                            json={"email": bad_email, "role": "user"},
                        )
                        self.assertEqual(bad.status_code, 403, (role, bad_email, bad.text))
                        self.assertEqual(bad.json().get("error"), "out_of_scope")
                        self.assertEqual(bad.json().get("message"), INVITE_OUT_OF_SCOPE)
                existing_org_member = await self.client.post(
                    "/api/teams/tm-standalone/invitations",
                    json={"email": "invitee-org142@example.invalid", "role": "user"},
                )
                self.assertEqual(existing_org_member.status_code, 200, (role, existing_org_member.text))

                listed = await self.client.get("/api/teams/tm-standalone/invitations")
                self.assertEqual(listed.status_code, 200, (role, listed.text))
                self.assertIn(inv_id, {item["id"] for item in listed.json()["invitations"]})
                self.assertNotIn(token, listed.text)
                self._assert_no_secrets(listed.text)

                resent = await self.client.post(f"/api/teams/tm-standalone/invitations/{inv_id}/resend")
                self.assertEqual(resent.status_code, 200, (role, resent.text))
                resent_body = resent.json()
                new_id = resent_body["invitation"]["id"]
                self.assertNotEqual(new_id, inv_id)
                self.assertNotEqual(resent_body["invite"]["token"], token)
                self.assertEqual(set(resent_body["invite"].keys()), {"token", "link", "expires_at"})
                self._assert_no_secrets(resent.text)

                revoked = await self.client.post(f"/api/teams/tm-standalone/invitations/{new_id}/revoke")
                self.assertEqual(revoked.status_code, 200, (role, revoked.text))
                self.assertEqual(revoked.json()["invitation"]["status"], "revoked")
                self.assertNotIn("invite", revoked.json())
                self.assertNotIn(resent_body["invite"]["token"], revoked.text)

                # 邀请审计 detail 与一次性令牌：现有审计结构不变、无令牌/哈希/口令。
                events = [
                    e for e in self._auth_events()
                    if e["actor_id"] == account and e["event"].startswith("invitation_")
                ]
                self.assertTrue(
                    any(e["event"] == "invitation_created" for e in events), events
                )
                self.assertTrue(
                    any(e["event"] == "invitation_resent" for e in events), events
                )
                self.assertTrue(
                    any(e["event"] == "invitation_revoked" for e in events), events
                )
                for event in events:
                    self.assertTrue(
                        set(event["detail"].keys())
                        <= {
                            "role", "delivery_status", "previous_invitation_id",
                            "invitation_id", "target_type", "organization_id", "team_id",
                        },
                        event,
                    )
                    self.assertNotIn(token, json.dumps(event, ensure_ascii=False))
                    self.assertNotIn(resent_body["invite"]["token"], json.dumps(event, ensure_ascii=False))
                self.assertIn(
                    inv_id,
                    {e["detail"].get("previous_invitation_id") for e in events if e["event"] == "invitation_resent"},
                )
                self._assert_no_secrets_in_rows(events)
                for row in self._invitation_rows():
                    row_text = json.dumps(row, ensure_ascii=False, default=str)
                    self.assertNotIn(token, row_text)
                    self.assertNotIn(resent_body["invite"]["token"], row_text)

                # 中间件精确放行：其余读取维持 403 no_binding，不改为 200 空列表或 404。
                for path, action in (
                    ("/api/teams", "team.read"),
                    ("/api/teams/tm-standalone", "team.read"),
                    ("/api/projects", "project.read"),
                    ("/api/projects/p-standalone", "project.read"),
                    ("/api/keys", "key.read"),
                    ("/api/keys/k-standalone", "key.read"),
                ):
                    denied = await self.client.get(path)
                    self.assertEqual(denied.status_code, 403, (role, path, denied.text))
                    self.assertEqual(denied.json().get("error"), "forbidden", (role, path))
                    self.assertEqual(denied.json().get("action"), action, (role, path))
                    self.assertEqual(denied.json().get("reason"), "no_binding", (role, path))
                    for token_id in ("tm-standalone", "p-standalone", "k-standalone"):
                        self.assertNotIn(token_id, denied.text)

                # 其余成员/项目/密钥写与团队/组织动作维持失败关闭零变化。
                before = self._snapshot()
                calls_before = len(self.admin_calls)
                self.plans.clear()
                reason = "no_binding" if role in ("org_admin", "org_member") else "forbidden"
                write_ops = [
                    ("team.member.upsert", {"op": "team.member.upsert", "team_id": "tm-standalone", "user_id": "u-standalone", "role": "user", "enabled": True}, "team.write"),
                    ("team.member.remove", {"op": "team.member.remove", "team_id": "tm-standalone", "user_id": "u-standalone"}, "team.write"),
                    ("team.upsert", {"op": "team.upsert", "id": "tm-standalone", "organization_id": None, "name": "独立团队 142", "enabled": True}, "team.write"),
                    ("team.disable", {"op": "team.disable", "id": "tm-standalone"}, "team.write"),
                    ("team.delete", {"op": "team.delete", "id": "tm-standalone"}, "team.write"),
                    ("project.upsert", {"op": "project.upsert", "id": "p-x-142", "team_id": "tm-standalone", "name": "独立新项目", "enabled": True}, "project.write"),
                    ("project.disable", {"op": "project.disable", "id": "p-standalone"}, "project.write"),
                    ("project.delete", {"op": "project.delete", "id": "p-standalone"}, "project.write"),
                    ("key.create", {"op": "key.create", "team_id": "tm-standalone", "service_account": True}, "key.write"),
                    ("key.set_note", {"op": "key.set_note", "id": "k-standalone", "note": "独立团队越权"}, "key.write"),
                    ("key.revoke", {"op": "key.revoke", "id": "k-standalone"}, "key.write"),
                ]
                for label, op, action in write_ops:
                    with self.subTest(role=role, op=label):
                        denied = await self._plan([op])
                        self.assertEqual(denied.status_code, 403, (role, label, denied.text))
                        self.assertEqual(denied.json().get("error"), "forbidden", (role, label))
                        self.assertEqual(denied.json().get("action"), action, (role, label))
                        self.assertEqual(denied.json().get("reason"), reason, (role, label))
                org_invite = await self.client.post(
                    "/api/organizations/org-a/invitations",
                    json={"email": "invitee-org142@example.invalid", "role": "org_member"},
                )
                self.assertEqual(org_invite.status_code, 403, (role, org_invite.text))
                self.assertEqual(org_invite.json().get("action"), "org.invite")
                self.assertIn(org_invite.json().get("reason"), ("no_binding", "forbidden"))
                chat = await self.client.get("/api/chat/info")
                self.assertEqual(chat.status_code, 403, (role, chat.text))
                self.assertEqual(chat.json().get("action"), "chat.use")
                self.assertEqual(self._snapshot(), before, (role, "独立团队管理员非邀请面失败关闭零变化"))
                self.assertEqual(len(self.admin_calls), calls_before, role)
                self.assertEqual(self.plans, {}, role)

    async def test_ac4_standalone_invite_rules_exact_routes_and_non_admins_rejected(self):
        self.use_account(self.sa_org_admin, "external")

        # 既有邀请规则：仅已有启用账号（独立团队不要求组织成员关系），不能新增账号。
        for email in ("invitee-noorg142@example.invalid", "invitee-org142@example.invalid"):
            with self.subTest(email=email):
                allowed = await self.client.post(
                    "/api/teams/tm-standalone/invitations", json={"email": email, "role": "user"}
                )
                self.assertEqual(allowed.status_code, 200, (email, allowed.text))
                self.assertEqual(allowed.json()["invitation"]["email"], email)
        for email in ("brand-new-142@example.invalid", "invitee-dis142@example.invalid"):
            with self.subTest(email=email):
                denied = await self.client.post(
                    "/api/teams/tm-standalone/invitations", json={"email": email, "role": "user"}
                )
                self.assertEqual(denied.status_code, 403, (email, denied.text))
                self.assertEqual(denied.json().get("error"), "out_of_scope")
                self.assertEqual(denied.json().get("message"), INVITE_OUT_OF_SCOPE)

        created = await self.client.post(
            "/api/teams/tm-standalone/invitations",
            json={"email": "invitee-noorg142@example.invalid", "role": "user"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        inv_id = created.json()["invitation"]["id"]

        # 跨团队、不存在、停用独立团队统一拒绝且同响应；不泄露存在性、不落库。
        inv_count_before = len(self._invitation_rows())
        for method, path, payload in (
            ("GET", "/api/teams/tm-standalone2/invitations", None),
            ("GET", "/api/teams/tm-ghost-142/invitations", None),
            ("GET", "/api/teams/tm-standalone-off/invitations", None),
            ("POST", "/api/teams/tm-standalone2/invitations", {"email": "invitee-org142@example.invalid", "role": "user"}),
            ("POST", "/api/teams/tm-ghost-142/invitations", {"email": "invitee-org142@example.invalid", "role": "user"}),
            ("POST", "/api/teams/tm-standalone-off/invitations", {"email": "invitee-org142@example.invalid", "role": "user"}),
        ):
            with self.subTest(method=method, path=path):
                kwargs = {"json": payload} if payload is not None else {}
                response = await self.client.request(method, path, **kwargs)
                self.assertEqual(response.status_code, 403, (method, path, response.text))
                data = response.json()
                self.assertTrue(
                    data.get("error") in ("no_binding", "out_of_scope")
                    or data.get("reason") in ("no_binding", "out_of_scope"),
                    response.text,
                )
                self.assertNotIn('"invite"', response.text)
                self.assertNotIn(inv_id, response.text)
        self.assertEqual(len(self._invitation_rows()), inv_count_before, "跨目标被拒邀请不落库")
        # 停用独立团队上即使是该团队 admin 的独立团队管理员也被拒（统一响应）。
        self.use_account(self.sa_org_member, "external")
        disabled_admin = await self.client.post(
            "/api/teams/tm-standalone-off/invitations",
            json={"email": "invitee-noorg142@example.invalid", "role": "user"},
        )
        self.assertEqual(disabled_admin.status_code, 403, disabled_admin.text)
        self.assertEqual(disabled_admin.json().get("error"), "forbidden")
        self.assertEqual(disabled_admin.json().get("reason"), "no_binding")

        # 非四个邀请路由形状不被宽匹配放行（子路径 / 其他 action / 方法不符）。
        self.use_account(self.sa_org_admin, "external")
        for method, path, allowed_statuses in (
            ("GET", f"/api/teams/tm-standalone/invitations/{inv_id}/resend", {404, 405}),
            ("POST", f"/api/teams/tm-standalone/invitations/{inv_id}/delete", {403}),
            ("POST", f"/api/teams/tm-standalone/invitations/{inv_id}/resend/extra", {403, 404}),
            ("GET", f"/api/teams/tm-standalone/invitations/{inv_id}", {403, 404, 405}),
            ("POST", f"/api/teams/tm-standalone/invitations/{inv_id}/revoke/extra", {403, 404}),
        ):
            with self.subTest(method=method, path=path):
                response = await self.client.request(method, path)
                self.assertIn(response.status_code, allowed_statuses, (method, path, response.text))
                self.assertNotIn(inv_id, response.text)
                self.assertNotIn('"invite"', response.text)

        # 非管理员、无角色、无绑定账号与组织非管理员拒绝零变化。
        inv_rows_before = len(self._invitation_rows())
        for account, kind, path, body, expected_error in (
            (self.sa_plain_user, "external", "/api/teams/tm-standalone/invitations", {"email": "invitee-noorg142@example.invalid", "role": "user"}, "forbidden"),
            (self.unbound_member, "external", "/api/teams/tm-standalone/invitations", {"email": "invitee-noorg142@example.invalid", "role": "user"}, "forbidden"),
            (self.no_role, "external", "/api/teams/tm-standalone/invitations", {"email": "invitee-noorg142@example.invalid", "role": "user"}, "forbidden"),
            (self.org_member_a, "external", "/api/teams/tm-a/invitations", {"email": "invitee-org142@example.invalid", "role": "user"}, "out_of_scope"),
        ):
            with self.subTest(account=account, path=path):
                self.use_account(account, kind)
                denied = await self.client.post(path, json=body)
                self.assertEqual(denied.status_code, 403, (account, path, denied.text))
                self.assertEqual(denied.json().get("error"), expected_error)
        self.assertEqual(len(self._invitation_rows()), inv_rows_before, "非管理员被拒邀请不落库")

        # 无组织成员关系账号失败关闭无数据。
        for account, kind, expected_reason in (
            (self.unbound_member, "external", "no_binding"),
            (self.no_role, "external", "no_role"),
        ):
            with self.subTest(fail_closed=account):
                self.use_account(account, kind)
                for path in ("/api/teams", "/api/teams/tm-standalone", "/api/projects", "/api/keys"):
                    denied = await self.client.get(path)
                    self.assertEqual(denied.status_code, 403, (path, denied.text))
                    self.assertEqual(denied.json().get("reason"), expected_reason)
                    for token_id in ("tm-standalone", "p-standalone", "k-standalone"):
                        self.assertNotIn(token_id, denied.text)
