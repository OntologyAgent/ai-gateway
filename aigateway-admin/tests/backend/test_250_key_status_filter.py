"""议题 #250：按归属与状态筛选密钥列表并看清新身份模型状态（测试方案配套失败测试）。

测试方案：docs/test/250-密钥筛选与状态判定对齐.md；设计：docs/design/250-密钥筛选与状态判定对齐.md。
本文件只写测试、测试夹具与断言，不改实现。

契约来源（设计定稿，产品总监确认 C-1 至 C-8）：
- 状态全集 25 个：24 个网关失败原因 + active；枚举 active 置首，其余按判定顺序。
- 页面 /api/keys 新增可选 status（单选，空=不过滤）；页面与对话共用 normalize_status / query_keys / 错误文案。
- 五类归属（personal/team_member/team/service_account/agent）与空串归属引用按「已填」分类。
- 各读取面「启用中」计数统一为可见密钥中 status=="active" 的行数。
- 内嵌 keys[] 追加只读 status；对话 organization_detail/team_detail 追加 status_text；A2UI 用同一文案。
- 旧库缺必需表/列失败关闭 503 identity_model_not_ready；缺可选列 blocked/expires_at 照常读取且不产出对应状态。
- 只读路径不写库、不写审计、不返回哈希/明文。

夹具全部为临时 SQLite（TemporaryDirectory 自清）与明显测试哨兵；时间相对当前 UTC 生成，
不写死绝对日期；到期用相对 now 的过去/未来时间，到期不可识别用明显坏值 "not-a-time"。
会话账号由测试夹具在临时管理库创建；不读取 .local/ 或 keys/。
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import server.main as main
from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.core import key_status as key_status_mod
from server.usage import impact as usage_impact
from server.usage.key_query import key_type_of
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

HASH_SENTINEL = "SENTINEL-HASH-250-"
PREFIX_SENTINEL = "SENTINEL-PREFIX-250-"
NOTE_SENTINEL = "SENTINEL-NOTE-250-"
PLAINTEXT_SENTINEL = "SENTINEL-PLAINTEXT-250-"
CONTACT_NAME = "联系人-250"
CONTACT_EMAIL = "contact-250@example.invalid"

# 设计定稿「状态全集与判定顺序」25 个（来源：docs/design/250-密钥筛选与状态判定对齐.md 第二节表）。
# 若有定稿修订，同时更新此常量与测试方案的同名表。
DESIGN_STATUS_ORDER = (
    "revoked",
    "blocked",
    "expiry_invalid",
    "expired",
    "service_account_invalid",
    "key_owner_missing",
    "team_missing",
    "project_missing",
    "project_team_mismatch",
    "agent_missing",
    "organization_team_mismatch",
    "org_missing",
    "organization_kind_invalid",
    "tenant_mismatch",
    "user_missing",
    "user_disabled",
    "org_member_missing",
    "org_member_disabled",
    "team_member_missing",
    "team_member_disabled",
    "team_disabled",
    "project_disabled",
    "agent_disabled",
    "org_disabled",
    "active",
)
EXPECTED_KEY_STATUSES = ("active",) + DESIGN_STATUS_ORDER[:-1]
EXPECTED_STATUS_TEXT = {
    "active": "启用中",
    "revoked": "已吊销",
    "blocked": "已封禁",
    "expiry_invalid": "到期时间无效",
    "expired": "已过期",
    "service_account_invalid": "服务账号归属异常",
    "key_owner_missing": "缺少归属",
    "team_missing": "团队缺失",
    "project_missing": "项目缺失",
    "project_team_mismatch": "项目与团队不一致",
    "agent_missing": "Agent 缺失",
    "organization_team_mismatch": "组织与团队不一致",
    "org_missing": "组织缺失",
    "organization_kind_invalid": "组织类型不受支持",
    "tenant_mismatch": "租户不一致",
    "user_missing": "用户缺失",
    "user_disabled": "用户已停用",
    "org_member_missing": "非组织成员",
    "org_member_disabled": "组织成员关系已停用",
    "team_member_missing": "非团队成员",
    "team_member_disabled": "团队成员关系已停用",
    "team_disabled": "团队已停用",
    "project_disabled": "项目已停用",
    "agent_disabled": "Agent 已停用或已隔离",
    "org_disabled": "组织已停用",
}
# 与 gateway/src/identity/mod.rs ChainReason::as_str 对照的映射（active 无失败原因）。
GATEWAY_REASON_BY_STATUS = {
    "revoked": "key_disabled",
    "blocked": "key_blocked",
    "expiry_invalid": "key_expiry_invalid",
    "expired": "key_expired",
    "service_account_invalid": "service_account_invalid",
    "key_owner_missing": "key_owner_missing",
    "team_missing": "team_missing",
    "project_missing": "project_missing",
    "project_team_mismatch": "project_team_mismatch",
    "agent_missing": "agent_missing",
    "organization_team_mismatch": "organization_team_mismatch",
    "org_missing": "organization_missing",
    "organization_kind_invalid": "organization_kind_invalid",
    "tenant_mismatch": "tenant_mismatch",
    "user_missing": "user_missing",
    "user_disabled": "user_disabled",
    "org_member_missing": "org_member_missing",
    "org_member_disabled": "org_member_disabled",
    "team_member_missing": "team_member_missing",
    "team_member_disabled": "team_member_disabled",
    "team_disabled": "team_disabled",
    "project_disabled": "project_disabled",
    "agent_disabled": "agent_disabled",
    "org_disabled": "organization_disabled",
}

IDENTITY_DDL = """
CREATE TABLE organizations (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
    name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, models TEXT
);
CREATE TABLE users (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT,
    display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE TABLE organization_memberships (
    user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
    enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
);
CREATE TABLE teams (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
    team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
CREATE TABLE team_memberships (
    team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
    enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id)
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
    name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
CREATE TABLE agents (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT,
    enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE dictionary_entries (
    kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER
);
CREATE TABLE virtual_keys (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL, key_prefix TEXT,
    enabled INTEGER NOT NULL, blocked INTEGER NOT NULL DEFAULT 0, expires_at TEXT,
    created_at TEXT, note TEXT, allowed_models TEXT, key_alias TEXT,
    user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
    is_service_account INTEGER NOT NULL DEFAULT 0,
    default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, metadata TEXT
);
"""


class KeyStatusFilter250Base(PortalTestBase):
    """临时身份库：25 个状态各一把代表密钥 + 顺序/空串/跨范围夹具；页面与对话共用。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.now = datetime.now(timezone.utc)
        self.past_at = (self.now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.future_at = (self.now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.expected_status: dict[str, str] = {}
        self.key_facts: dict[str, dict] = {}
        self.team_org: dict[str, str | None] = {}
        self._seed_identity_world()
        self._create_accounts()

    # ── 夹具 ────────────────────────────────────────────────────────────────

    def _seed_identity_world(self) -> None:
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            DROP TABLE IF EXISTS virtual_keys;
            DROP TABLE IF EXISTS dictionary_entries;
            DROP TABLE IF EXISTS agents;
            DROP TABLE IF EXISTS team_memberships;
            DROP TABLE IF EXISTS projects;
            DROP TABLE IF EXISTS teams;
            DROP TABLE IF EXISTS organization_memberships;
            DROP TABLE IF EXISTS users;
            DROP TABLE IF EXISTS organizations;
            """
        )
        conn.executescript(IDENTITY_DDL)
        conn.executemany(
            "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, "
            "contact_email, models) VALUES (?,?,?,?,?,?,?,?,?)",
            [
                ("org-a", "t1", "internal", 1, "组织 A", None, None, None, None),
                ("org-b", "t1", "external", 1, "组织 B", None, None, None, None),
                ("org-off", "t1", "internal", 0, "停用组织", None, None, None, None),
                ("org-t2", "t2", "internal", 1, "租户二组织", None, None, None, None),
                ("org-badkind", "t2", "partner", 1, "类型不支持组织", None, CONTACT_NAME, CONTACT_EMAIL, None),
            ],
        )
        conn.executemany(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [
                ("u-ok", "t1", "internal", "u-ok", "用户 OK", "用户 OK", 1, "active"),
                ("u-off", "t1", "internal", "u-off", "停用用户", "停用用户", 0, "disabled"),
                ("u-status-off", "t1", "internal", "u-status-off", "状态停用", "状态停用", 1, "disabled"),
                ("u-mem-off", "t1", "internal", "u-mem-off", "成员关系停用", "成员关系停用", 1, "active"),
                ("u-nomem", "t1", "internal", "u-nomem", "无组织成员", "无组织成员", 1, "active"),
                ("u-t2", "t2", "internal", "u-t2", "租户二用户", "租户二用户", 1, "active"),
                ("u-teammem-off", "t1", "internal", "u-teammem-off", "团队成员停用", "团队成员停用", 1, "active"),
                ("u-noteam-mem", "t1", "internal", "u-noteam-mem", "非团队成员", "非团队成员", 1, "active"),
                ("u-b", "t1", "internal", "u-b", "组织 B 用户", "组织 B 用户", 1, "active"),
            ],
        )
        conn.executemany(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
            [
                ("u-ok", "org-a", "org_member", 1),
                ("u-off", "org-a", "org_member", 1),
                ("u-status-off", "org-a", "org_member", 1),
                ("u-mem-off", "org-a", "org_member", 0),
                ("u-teammem-off", "org-a", "org_member", 1),
                ("u-noteam-mem", "org-a", "org_member", 1),
                ("u-b", "org-b", "org_member", 1),
            ],
        )
        teams = [
            ("tm-a", "t1", "org-a", "团队 A", "team-a", None, 1),
            ("tm-off", "t1", "org-a", "停用团队", "team-off", None, 0),
            ("tm-other-org", "t1", "org-b", "团队 B", "team-b", None, 1),
            ("tm-indep", "t1", None, "独立团队", None, None, 1),
            ("tm-org-off", "t1", "org-off", "停用组织团队", None, None, 1),
            ("tm-off-org-off", "t1", "org-off", "停用组织停用团队", None, None, 0),
            ("tm-t2", "t2", "org-a", "租户二团队", None, None, 1),
        ]
        conn.executemany(
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models) "
            "VALUES (?,?,?,?,?,?,?,NULL)",
            teams,
        )
        self.team_org = {row[0]: row[2] for row in teams}
        conn.executemany(
            "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            [
                ("tm-a", "u-ok", "user", 1),
                ("tm-a", "u-off", "user", 1),
                ("tm-a", "u-status-off", "user", 1),
                ("tm-a", "u-teammem-off", "user", 0),
                ("tm-other-org", "u-b", "admin", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models) "
            "VALUES (?,?,?,?,?,?,?,NULL)",
            [
                ("p-a", "t1", "tm-a", "proj-a", "项目 A", None, 1),
                ("p-off", "t1", "tm-a", "proj-off", "停用项目", None, 0),
                ("p-other-team", "t1", "tm-other-org", "proj-b", "他团队项目", None, 1),
                ("p-b", "t1", "tm-other-org", "proj-b2", "组织 B 项目", None, 1),
                ("p-t2", "t2", "tm-a", "proj-t2", "租户二项目", None, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES (?,?,?,?,?)",
            [
                ("ag-a", "t1", "Agent A", 1, 0),
                ("ag-off", "t1", "Agent 停用", 0, 0),
                ("ag-iso", "t1", "Agent 隔离", 1, 1),
                ("ag-t2", "t2", "Agent 租户二", 1, 0),
            ],
        )
        conn.execute(
            "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('application','app-250','t1','应用 250',1)"
        )

        def spec(key_id: str, expected: str, **overrides) -> dict:
            row = {
                "id": key_id,
                "tenant_id": "t1",
                "enabled": 1,
                "blocked": 0,
                "expires_at": None,
                "user_id": "u-ok",
                "organization_id": "org-a",
                "team_id": "tm-a",
                "project_id": "p-a",
                "agent_id": None,
                "is_service_account": 0,
                "default_project_id": None,
                "expected": expected,
            }
            row.update(overrides)
            return row

        specs = [
            # 25 个设计状态代表密钥（覆盖全部 25 个取值）
            spec("k-active", "active"),
            spec("k-future-expiry", "active", expires_at=self.future_at),
            spec("k-revoked", "revoked", enabled=0, blocked=1, expires_at=self.past_at),
            spec("k-blocked", "blocked", blocked=1, expires_at=self.past_at),
            spec("k-expiry-invalid", "expiry_invalid", expires_at="not-a-time"),
            spec("k-expired", "expired", expires_at=self.past_at),
            spec("k-service-account-invalid", "service_account_invalid", is_service_account=1,
                 user_id=None, agent_id="ag-a"),
            spec("k-owner-missing", "key_owner_missing", user_id=None, team_id=None, project_id=None,
                 organization_id="org-a"),
            spec("k-team-missing", "team_missing", user_id=None, team_id="tm-ghost", project_id=None,
                 organization_id="org-a"),
            spec("k-project-missing", "project_missing", project_id="p-ghost"),
            spec("k-project-team-mismatch", "project_team_mismatch", project_id="p-other-team"),
            spec("k-agent-missing", "agent_missing", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-ghost", organization_id="org-a"),
            spec("k-org-team-mismatch", "organization_team_mismatch", organization_id="org-b",
                 project_id=None),
            spec("k-org-missing", "org_missing", user_id=None, team_id="tm-indep", project_id=None,
                 organization_id=None),
            spec("k-org-kind-invalid", "organization_kind_invalid", user_id="u-ok", team_id=None,
                 project_id=None, organization_id="org-badkind"),
            spec("k-tenant-mismatch", "tenant_mismatch", user_id="u-t2", team_id=None, project_id=None,
                 organization_id="org-a"),
            spec("k-tenant-org", "tenant_mismatch", user_id="u-ok", team_id=None, project_id=None,
                 organization_id="org-t2"),
            spec("k-tenant-team", "tenant_mismatch", user_id=None, team_id="tm-t2", project_id=None,
                 organization_id=None),
            spec("k-tenant-project", "tenant_mismatch", project_id="p-t2"),
            spec("k-tenant-agent", "tenant_mismatch", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-t2", organization_id="org-a"),
            spec("k-user-missing", "user_missing", user_id="u-ghost"),
            spec("k-user-disabled", "user_disabled", user_id="u-off"),
            spec("k-user-status-disabled", "user_disabled", user_id="u-status-off"),
            spec("k-org-member-missing", "org_member_missing", user_id="u-nomem", team_id=None,
                 project_id=None, organization_id="org-a"),
            spec("k-org-member-disabled", "org_member_disabled", user_id="u-mem-off", team_id=None,
                 project_id=None, organization_id="org-a"),
            spec("k-team-member-missing", "team_member_missing", user_id="u-noteam-mem", project_id=None),
            spec("k-team-member-disabled", "team_member_disabled", user_id="u-teammem-off", project_id=None),
            spec("k-team-disabled", "team_disabled", user_id=None, team_id="tm-off", project_id=None,
                 organization_id=None),
            spec("k-project-disabled", "project_disabled", project_id="p-off"),
            spec("k-agent-disabled", "agent_disabled", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-off", organization_id="org-a"),
            spec("k-agent-isolated", "agent_disabled", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-iso", organization_id="org-a"),
            spec("k-org-disabled", "org_disabled", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-a", organization_id="org-off"),
            # 判定顺序与边界
            spec("k-revoked-blocked-expired", "revoked", enabled=0, blocked=1, expires_at=self.past_at),
            spec("k-sa-with-user", "service_account_invalid", is_service_account=1, user_id="u-ok"),
            spec("k-sa-no-team", "service_account_invalid", is_service_account=1, user_id=None,
                 team_id=None, project_id=None, organization_id="org-a"),
            spec("k-team-missing-user-missing", "team_missing", user_id="u-ghost", team_id="tm-ghost",
                 project_id=None, organization_id="org-a"),
            spec("k-project-missing-agent-missing", "project_missing", user_id=None, team_id="tm-a",
                 project_id="p-ghost", agent_id="ag-ghost", organization_id="org-a"),
            spec("k-project-mismatch-agent-missing", "project_team_mismatch", user_id=None, team_id="tm-a",
                 project_id="p-other-team", agent_id="ag-ghost", organization_id="org-a"),
            spec("k-agent-missing-org-missing", "agent_missing", user_id=None, team_id="tm-indep",
                 project_id=None, agent_id="ag-ghost", organization_id=None),
            spec("k-org-mismatch-tenant", "organization_team_mismatch", user_id="u-t2", team_id="tm-a",
                 project_id="p-a", organization_id="org-b"),
            spec("k-org-missing-user-missing", "org_missing", user_id="u-ghost", team_id="tm-indep",
                 project_id=None, organization_id=None),
            spec("k-team-disabled-org-disabled", "team_disabled", user_id=None, team_id="tm-off-org-off",
                 project_id=None, organization_id=None),
            spec("k-team-member-before-team-disabled", "team_member_missing", user_id="u-noteam-mem",
                 team_id="tm-off", project_id=None, organization_id=None),
            # 空串归属引用按「已填」分类（与网关 optional_text 一致）
            spec("k-empty-user", "user_missing", user_id="", team_id=None, project_id=None,
                 organization_id="org-a"),
            spec("k-empty-team", "team_missing", user_id=None, team_id="", project_id=None,
                 organization_id="org-a"),
            spec("k-empty-agent", "agent_missing", user_id=None, team_id=None, project_id=None,
                 agent_id="", organization_id="org-a"),
            spec("k-empty-user-team", "user_missing", user_id="", team_id="tm-a", project_id=None,
                 organization_id="org-a"),
            # 五类归属矩阵与默认项目
            spec("k-personal", "active", user_id="u-ok", team_id=None, project_id=None,
                 organization_id="org-a"),
            spec("k-team-only", "active", user_id=None, team_id="tm-a", project_id="p-a",
                 organization_id=None),
            spec("k-sa-good", "active", is_service_account=1, user_id=None, team_id="tm-a",
                 project_id="p-a", organization_id=None),
            spec("k-agent-good", "active", user_id=None, team_id=None, project_id=None,
                 agent_id="ag-a", organization_id="org-a"),
            spec("k-default-project", "active", user_id="u-ok", team_id=None, project_id=None,
                 organization_id="org-a", default_project_id="p-a"),
            # 范围外条件与脱敏对照
            spec("k-cross-team", "organization_team_mismatch", user_id="u-ok", team_id="tm-other-org",
                 project_id=None, organization_id="org-a"),
            spec("k-cross-project", "project_team_mismatch", user_id="u-ok", team_id="tm-a",
                 project_id="p-b", organization_id="org-a"),
            spec("k-org-b-only", "active", user_id="u-b", team_id="tm-other-org", project_id="p-b",
                 organization_id="org-b"),
            spec("k-user-b-personal", "active", user_id="u-b", team_id=None, project_id=None,
                 organization_id="org-b"),
        ]
        for row in specs:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, key_prefix, enabled, blocked, expires_at, "
                "created_at, note, allowed_models, key_alias, user_id, organization_id, team_id, project_id, "
                "agent_id, is_service_account, default_project_id, default_application_id, default_tool_id, metadata) "
                "VALUES (?,?,?,?,?,?,?,NULL,?,'[]',NULL,?,?,?,?,?,?,?,NULL,NULL,NULL)",
                (
                    row["id"], row["tenant_id"], HASH_SENTINEL + row["id"], PREFIX_SENTINEL + row["id"],
                    row["enabled"], row["blocked"], row["expires_at"], NOTE_SENTINEL + row["id"],
                    row["user_id"], row["organization_id"], row["team_id"], row["project_id"],
                    row["agent_id"], row["is_service_account"], row["default_project_id"],
                ),
            )
            team_org = self.team_org.get(row["team_id"]) if row["team_id"] is not None else None
            effective_org = row["organization_id"] if row["organization_id"] is not None else team_org
            self.expected_status[row["id"]] = row["expected"]
            self.key_facts[row["id"]] = {
                "user_id": row["user_id"],
                "team_id": row["team_id"],
                "agent_id": row["agent_id"],
                "organization_id": row["organization_id"],
                "org_id": effective_org,
                "project_id": row["project_id"],
                "default_project_id": row["default_project_id"],
                "is_service_account": bool(row["is_service_account"]),
                "status": row["expected"],
            }
        conn.commit()
        conn.close()
        self._account_ids: dict[str, str] = {}

    def _external(self, login: str) -> str:
        account, invite = self.store.create_account(login, "external", login, created_by=self.root_id)
        self.assertIsNotNone(invite, login)
        self.store.accept_invite(invite["token"], PASSWORD)
        return account["id"]

    def _grant_org(self, account_id: str, org_id: str, role: str, team_id: str | None = None,
                   team_role: str = "user") -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?,?,?,1)",
            (account_id, org_id, role),
        )
        if team_id:
            conn.execute(
                "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,1)",
                (team_id, account_id, team_role),
            )
        conn.commit()
        conn.close()

    def _create_accounts(self) -> None:
        self.ops_id = self.create_internal_account("ops-250", "ops")
        self.cost_id = self.create_internal_account("cost-250", "cost_admin")
        self.readonly_id = self.create_internal_account("readonly-250", "internal_readonly")
        self.org_admin_a = self._external("org-admin-a-250")
        self._grant_org(self.org_admin_a, "org-a", "org_admin")
        self.org_member_a = self._external("org-member-a-250")
        self._grant_org(self.org_member_a, "org-a", "org_member", team_id="tm-a", team_role="user")
        self.org_admin_b = self._external("org-admin-b-250")
        self._grant_org(self.org_admin_b, "org-b", "org_admin")
        self.internal_member_id = self.create_internal_account("int-member-250", "internal_member")
        self._grant_org(self.internal_member_id, "org-a", "org_member")
        self.no_role_id = self._external("no-role-250")
        self._account_ids = {
            "platform_admin": self.root_id,
            "ops": self.ops_id,
            "cost_admin": self.cost_id,
            "internal_readonly": self.readonly_id,
            "org_admin_a": self.org_admin_a,
            "org_member_a": self.org_member_a,
            "org_admin_b": self.org_admin_b,
            "internal_member": self.internal_member_id,
            "no_role": self.no_role_id,
        }

    # ── 断言与请求助手 ──────────────────────────────────────────────────────

    def _as(self, key: str, kind: str = "internal") -> None:
        self.use_account(self._account_ids[key], kind)

    def _as_account(self, account_id: str, kind: str) -> None:
        self.use_account(account_id, kind)

    async def _page_keys(self, params: dict | None = None) -> list[dict]:
        resp = await self.client.get("/api/keys", params=params or {})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn(HASH_SENTINEL, resp.text)
        self.assertNotIn(PLAINTEXT_SENTINEL, resp.text)
        return resp.json()["keys"]

    def _chat_keys(self, params: dict | None, account_id: str | None = None,
                   role: str | None = None) -> dict:
        result = chat_tools.dispatch(
            "list_keys", dict(params or {}), role=role,
            ctx={"account_id": account_id or self.root_id, "role": role},
        )
        self.assertTrue(result.get("ok"), result)
        return result

    def _chat_tool(self, name: str, args: dict, account_id: str, role: str | None) -> dict:
        return chat_tools.dispatch(
            name, dict(args), role=role, ctx={"account_id": account_id, "role": role}
        )

    def _expected_ids(self, predicate=None) -> set[str]:
        return {
            key_id
            for key_id, facts in self.key_facts.items()
            if predicate is None or predicate(facts)
        }

    def _type_of_spec(self, key_id: str) -> str:
        facts = self.key_facts[key_id]
        if facts["is_service_account"]:
            return "service_account"
        if facts["agent_id"] is not None:
            return "agent"
        if facts["team_id"] is not None and facts["user_id"] is None:
            return "team"
        if facts["user_id"] is not None and facts["team_id"] is not None and facts["agent_id"] is None:
            return "team_member"
        if facts["user_id"] is not None and facts["team_id"] is None and facts["agent_id"] is None:
            return "personal"
        return "unknown"

    def _run_sql(self, statement: str, args: tuple = ()) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(statement, args)
        conn.commit()
        conn.close()

    def _snapshot(self) -> dict[str, dict[str, list[tuple]]]:
        result: dict[str, dict[str, list[tuple]]] = {}
        for label, path in (
            ("keys", self.keys), ("admin", self.admin), ("registry", self.registry), ("usage", self.usage)
        ):
            conn = sqlite3.connect(path)
            try:
                tables = [
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    ).fetchall()
                ]
                result[label] = {
                    table: conn.execute('SELECT * FROM "' + table + '" ORDER BY 1').fetchall()
                    for table in tables
                }
            finally:
                conn.close()
        return result

    def _copy_db(self, name: str, mutate) -> Path:
        target = Path(self.tmp.name) / name
        shutil.copy(self.keys, target)
        conn = sqlite3.connect(target)
        try:
            mutate(conn)
            conn.commit()
        finally:
            conn.close()
        return target

    def _assert_status_fields(self, row: dict, label: str) -> None:
        status = row.get("status")
        self.assertIn(status, EXPECTED_STATUS_TEXT, label)
        self.assertEqual(status, self.expected_status.get(row.get("id")), label)


class KeyFilterAndParity250Tests(KeyStatusFilter250Base):
    """AC-1：筛选参数、组合 AND、五类归属矩阵、页面与对话同口径、非法拒绝与范围。"""

    async def test_ac1_page_filters_by_every_parameter_and_combination(self) -> None:
        self._as("platform_admin")
        all_ids = self._expected_ids()

        type_cases = {
            key_type: {kid for kid in self.key_facts if self._type_of_spec(kid) == key_type}
            for key_type in ("personal", "team_member", "team", "service_account", "agent")
        }
        for key_type, expected in type_cases.items():
            with self.subTest(type=key_type):
                rows = await self._page_keys({"type": key_type})
                self.assertEqual({row["id"] for row in rows}, expected, key_type)
                self.assertTrue(expected, f"夹具缺少类型 {key_type} 的密钥")

        param_cases = {
            "user": ("u-ok", self._expected_ids(lambda f: f["user_id"] == "u-ok")),
            "team": ("tm-a", self._expected_ids(lambda f: f["team_id"] == "tm-a")),
            "org": ("org-a", self._expected_ids(lambda f: f["org_id"] == "org-a")),
            "project": ("p-a", self._expected_ids(
                lambda f: (f["project_id"] if f["project_id"] is not None else f["default_project_id"]) == "p-a"
            )),
            "agent": ("ag-a", self._expected_ids(lambda f: f["agent_id"] == "ag-a")),
            "service_account": ("true", self._expected_ids(lambda f: f["is_service_account"])),
        }
        for name, (value, expected) in param_cases.items():
            with self.subTest(param=name):
                rows = await self._page_keys({name: value})
                self.assertEqual({row["id"] for row in rows}, expected, name)
                self.assertTrue(expected, f"夹具缺少 {name}={value} 的匹配密钥")

        false_rows = await self._page_keys({"service_account": "false"})
        expected_false = self._expected_ids(lambda f: not f["is_service_account"])
        self.assertEqual({row["id"] for row in false_rows}, expected_false)
        self.assertFalse({r["id"] for r in false_rows} & type_cases["service_account"])
        self.assertEqual(
            {r["id"] for r in false_rows} | type_cases["service_account"], all_ids, "服务账号 true/false 互补"
        )

        # 五类归属矩阵：每个类型的交集/组合；空串归属引用按「已填」分类
        self.assertEqual(type_cases["personal"] & {k for k in type_cases["personal"] if k in {
            "k-personal", "k-empty-user", "k-default-project", "k-user-b-personal"
        }}, {"k-personal", "k-empty-user", "k-default-project", "k-user-b-personal"})
        self.assertIn("k-empty-team", type_cases["team"])
        self.assertIn("k-empty-agent", type_cases["agent"])
        self.assertIn("k-empty-user-team", type_cases["team_member"])
        self.assertIn("k-sa-good", type_cases["service_account"])
        self.assertIn("k-sa-with-user", type_cases["service_account"])
        self.assertIn("k-team-only", type_cases["team"])
        self.assertIn("k-agent-good", type_cases["agent"])

        combos = [
            {"type": "team_member", "org": "org-a", "team": "tm-a", "user": "u-ok", "project": "p-a"},
            {"type": "service_account", "service_account": "true", "team": "tm-a"},
            {"type": "agent", "agent": "ag-a", "org": "org-a"},
            {"type": "personal", "org": "org-a"},
            {"user": "u-ok", "team": "tm-a", "org": "org-a", "project": "p-a", "agent": "ag-a"},
            {"type": "team_member", "status": "blocked"},
            {"org": "org-a", "service_account": "false", "status": "active"},
        ]
        for params in combos:
            with self.subTest(params=params):
                expected = set(self.key_facts)
                if params.get("type"):
                    expected &= type_cases[params["type"]]
                if params.get("user") is not None:
                    expected &= self._expected_ids(lambda f, v=params["user"]: f["user_id"] == v)
                if params.get("team") is not None:
                    expected &= self._expected_ids(lambda f, v=params["team"]: f["team_id"] == v)
                if params.get("org") is not None:
                    expected &= self._expected_ids(lambda f, v=params["org"]: f["org_id"] == v)
                if params.get("project") is not None:
                    expected &= self._expected_ids(
                        lambda f, v=params["project"]: (
                            f["project_id"] if f["project_id"] is not None else f["default_project_id"]
                        ) == v
                    )
                if params.get("agent") is not None:
                    expected &= self._expected_ids(lambda f, v=params["agent"]: f["agent_id"] == v)
                if params.get("service_account") == "true":
                    expected &= self._expected_ids(lambda f: f["is_service_account"])
                if params.get("service_account") == "false":
                    expected &= self._expected_ids(lambda f: not f["is_service_account"])
                if params.get("status") is not None:
                    expected &= self._expected_ids(lambda f, v=params["status"]: f["status"] == v)
                rows = await self._page_keys(params)
                self.assertEqual({row["id"] for row in rows}, expected, params)

        # 空串参数视为未给：与不带参数返回同一全集
        cleared = await self._page_keys({
            "user": "", "team": "", "org": "", "project": "", "agent": "", "type": "",
            "service_account": "", "status": "",
        })
        self.assertEqual({row["id"] for row in cleared}, all_ids, "空串筛选参数不得收窄结果")
        self.assertEqual({row["id"] for row in cleared}, {row["id"] for row in await self._page_keys({})})

        # 未知编号返回空结果
        for params in (
            {"user": "no-such-user"}, {"team": "no-such-team"}, {"org": "no-such-org"},
            {"project": "no-such-project"}, {"agent": "no-such-agent"},
        ):
            with self.subTest(unknown=params):
                self.assertEqual(await self._page_keys(params), [])

    async def test_ac1_chat_list_keys_matches_page_and_returns_same_key_type(self) -> None:
        self._as("platform_admin")
        cases = [
            {},
            {"type": "personal"}, {"type": "team_member"}, {"type": "team"},
            {"type": "service_account"}, {"type": "agent"},
            {"service_account": "true"}, {"service_account": "false"},
            {"user": "u-ok"}, {"team": "tm-a"}, {"org": "org-a"},
            {"project": "p-a"}, {"agent": "ag-a"},
            {"type": "team_member", "team": "tm-a", "org": "org-a", "user": "u-ok", "project": "p-a"},
            {"type": "service_account", "team": "tm-a"},
            {"status": "active"}, {"status": "blocked"}, {"status": "user_disabled"},
            {"status": "tenant_mismatch"}, {"status": "organization_kind_invalid"},
            {"type": "team_member", "status": "blocked"},
            {"user": ""},
        ]
        for params in cases:
            with self.subTest(params=params):
                page = await self._page_keys(params)
                tool = self._chat_keys(params)
                page_ids = [row["id"] for row in page]
                tool_ids = [row["id"] for row in tool["keys"]]
                self.assertEqual(tool["total"], len(page_ids), params)
                if len(page_ids) <= 50:
                    self.assertEqual(tool_ids, page_ids, params)
                else:
                    self.assertEqual(tool_ids, page_ids[:50], params)
                for row in tool["keys"]:
                    self.assertEqual(row["key_type"], self._type_of_spec(row["id"]), row["id"])
                    self.assertEqual(row["status_text"], EXPECTED_STATUS_TEXT[row["status"]], row["id"])
                self.assertNotIn(PREFIX_SENTINEL + "x", json.dumps(tool))
                self.assertNotIn(HASH_SENTINEL, json.dumps(tool, ensure_ascii=False))
                self.assertNotIn(PLAINTEXT_SENTINEL, json.dumps(tool, ensure_ascii=False))

    async def test_ac1_invalid_filters_rejected_with_same_readable_detail_and_zero_rows(self) -> None:
        self._as("platform_admin")
        cases = [
            ({"type": "robot"}, "type"),
            ({"service_account": "maybe"}, "service_account"),
            ({"status": "bogus"}, "status"),
            ({"status": "subject_disabled"}, "status"),
            ({"status": "subject_missing"}, "status"),
            ({"status": "active,blocked"}, "status"),
            ({"status": "active blocked"}, "status"),
        ]
        for params, needle in cases:
            with self.subTest(params=params):
                page = await self.client.get("/api/keys", params=params)
                self.assertEqual(page.status_code, 422, page.text)
                body = page.json()
                self.assertEqual(body.get("error"), "invalid_parameters")
                detail = str(body.get("detail") or "")
                self.assertTrue(re.search(r"[\u4e00-\u9fff]", detail), "detail 必须是可读中文")
                self.assertIn(needle, detail)
                self.assertNotIn("keys", body, "非法筛选不得返回空列表冒充成功")
                tool = chat_routes.run_tool(
                    "list_keys", dict(params), role="platform_admin", account_id=self.root_id
                )
                self.assertFalse(tool.get("ok"), tool)
                self.assertEqual(tool.get("error"), detail, "页面与对话必须使用同一错误文案")
                self.assertFalse(tool.get("keys"), "对话非法筛选不得返回任何密钥行")
        # status 非法提示按设计全集列出，且不再出现已删除旧状态
        bad = await self.client.get("/api/keys", params={"status": "bogus"})
        self.assertEqual(bad.status_code, 422, bad.text)
        detail = str(bad.json().get("detail") or "")
        for status in DESIGN_STATUS_ORDER:
            self.assertIn(status, detail, f"非法 status 提示缺 {status}")
        for removed in ("subject_disabled", "subject_missing"):
            self.assertNotIn(removed, detail, f"非法 status 提示不得再列旧状态 {removed}")

    async def test_ac1_bound_scope_roles_only_see_visible_and_out_of_scope_filters_empty(self) -> None:
        # 平台超管对照：范围外条件有命中
        self._as("platform_admin")
        admin_org_b = {r["id"] for r in await self._page_keys({"org": "org-b"})}
        admin_team_b = {r["id"] for r in await self._page_keys({"team": "tm-other-org"})}
        admin_project_b = {r["id"] for r in await self._page_keys({"project": "p-b"})}
        admin_user_b = {r["id"] for r in await self._page_keys({"user": "u-b"})}
        self.assertIn("k-org-b-only", admin_org_b)
        self.assertIn("k-cross-team", admin_team_b)
        self.assertIn("k-cross-project", admin_project_b)
        self.assertIn("k-org-b-only", admin_user_b)
        admin_detail = await self.client.get("/api/keys/k-org-b-only")
        self.assertEqual(admin_detail.status_code, 200, admin_detail.text)

        # 绑定 org-a 管理员
        self._as_account(self.org_admin_a, "external")
        visible_org_a = self._expected_ids(lambda f: f["org_id"] == "org-a")
        rows = await self._page_keys({})
        self.assertEqual({r["id"] for r in rows}, visible_org_a, "绑定组织管理员只返回可见密钥")
        tool = self._chat_keys({}, account_id=self.org_admin_a, role="org_admin")
        self.assertEqual({r["id"] for r in tool["keys"]}, visible_org_a)
        self.assertEqual(tool["total"], len(visible_org_a))
        for params in (
            {"org": "org-b"}, {"team": "tm-other-org"}, {"project": "p-b"},
            {"user": "u-b"}, {"status": "active", "org": "org-b"},
        ):
            with self.subTest(scope_params=params):
                self.assertEqual(await self._page_keys(params), [], params)
                chat = self._chat_keys(params, account_id=self.org_admin_a, role="org_admin")
                self.assertEqual(chat["keys"], [], params)
                self.assertEqual(chat["total"], 0, params)
        # 范围外团队/项目条件不命中已脱敏行（k-cross-team / k-cross-project 可见但归属标识已清空）
        scoped_rows = {r["id"]: r for r in await self._page_keys({})}
        self.assertIn("k-cross-team", scoped_rows)
        self.assertIsNone(scoped_rows["k-cross-team"].get("team_id"))
        self.assertIn("k-cross-project", scoped_rows)
        self.assertIsNone(scoped_rows["k-cross-project"].get("project_id"))
        self.assertEqual(await self._page_keys({"team": "tm-other-org"}), [])
        self.assertEqual(await self._page_keys({"project": "p-b"}), [])
        # 越界详情与不存在同提示（404 同文案），不泄露存在性
        cross = await self.client.get("/api/keys/k-org-b-only")
        ghost = await self.client.get("/api/keys/no-such-key-250")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(ghost.status_code, 404, ghost.text)
        self.assertEqual(cross.json(), ghost.json())
        self.assertNotIn("k-org-b-only", cross.text)

        # 绑定 org-a 组织成员（加入团队 tm-a）：范围收窄到该团队启用项目（p-a、p-t2）
        self._as_account(self.org_member_a, "external")
        member_projects = {"p-a", "p-t2"}
        visible_member = self._expected_ids(
            lambda f: f["org_id"] == "org-a"
            and (f["project_id"] if f["project_id"] is not None else f["default_project_id"]) in member_projects
        )
        member_rows = await self._page_keys({})
        self.assertEqual({r["id"] for r in member_rows}, visible_member)
        self.assertTrue(visible_member, "org_member 夹具应有可见密钥")
        for params in ({"project": "p-b"}, {"team": "tm-other-org"}, {"org": "org-b"}):
            self.assertEqual(await self._page_keys(params), [], params)
        member_tool = self._chat_keys({}, account_id=self.org_member_a, role="org_member")
        self.assertEqual({r["id"] for r in member_tool["keys"]}, visible_member)
        # 其余 api 读取面也不得泄露范围外标识
        detail_resp = await self.client.get("/api/keys/k-cross-team")
        self.assertEqual(detail_resp.status_code, 404, detail_resp.text)


class KeyStatusFilter250Tests(KeyStatusFilter250Base):
    """AC-2：状态单选、25 状态全集与顺序、非法拒绝、页面与对话同集、统一启用中计数。"""

    async def test_ac2_status_enum_full_set_order_and_old_statuses_removed(self) -> None:
        self.assertEqual(tuple(key_status_mod.KEY_STATUSES), EXPECTED_KEY_STATUSES)
        declaration = next(item for item in chat_tools.READ_TOOLS if item["name"] == "list_keys")
        self.assertEqual(
            tuple(declaration["properties"]["status"]["enum"]), EXPECTED_KEY_STATUSES,
            "对话 list_keys status 枚举必须为最终全集且 active 置首",
        )
        self.assertEqual(chat_tools.STATUS_TEXT, EXPECTED_STATUS_TEXT)
        for removed in ("subject_disabled", "subject_missing"):
            self.assertNotIn(removed, key_status_mod.KEY_STATUSES)
            self.assertNotIn(removed, chat_tools.STATUS_TEXT)
            self.assertNotIn(removed, declaration["properties"]["status"]["enum"])
        # 设计定稿 25 状态全集：每个取值都可由夹具构造且仅由预期密钥命中
        self.assertEqual(set(self.expected_status.values()), set(DESIGN_STATUS_ORDER))
        self.assertEqual(len(set(self.expected_status.values())), 25)

    async def test_ac2_status_filter_single_select_page_and_chat_same_rows_for_all_25_states(self) -> None:
        self._as("platform_admin")
        all_rows = await self._page_keys({})
        produced = {row["status"] for row in all_rows}
        self.assertEqual(produced, set(DESIGN_STATUS_ORDER), "列表不得产出旧状态或全集外状态")
        self.assertNotIn("subject_disabled", produced)
        self.assertNotIn("subject_missing", produced)

        for status in DESIGN_STATUS_ORDER:
            with self.subTest(status=status):
                expected = self._expected_ids(lambda f, s=status: f["status"] == s)
                rows = await self._page_keys({"status": status})
                self.assertEqual({r["id"] for r in rows}, expected, status)
                self.assertTrue(expected, f"25 状态夹具缺少 {status}")
                for row in rows:
                    self._assert_status_fields(row, f"page {status}")
                    self.assertEqual(row["status"], status)
                tool = self._chat_keys({"status": status})
                self.assertEqual({r["id"] for r in tool["keys"]}, expected, status)
                self.assertEqual(tool["total"], len(expected), status)
                for row in tool["keys"]:
                    self.assertEqual(row["status"], status)
                    self.assertEqual(row["status_text"], EXPECTED_STATUS_TEXT[status])

        # 空值 = 不过滤
        all_commented_page = {r["id"] for r in await self._page_keys({})}
        self.assertEqual({r["id"] for r in await self._page_keys({"status": ""})}, all_commented_page)
        chat_all = self._chat_keys({})
        chat_empty_status = self._chat_keys({"status": ""})
        self.assertEqual(chat_empty_status["total"], chat_all["total"])
        self.assertEqual(
            [r["id"] for r in chat_empty_status["keys"]], [r["id"] for r in chat_all["keys"]]
        )
        # 判定顺序与多环同时不成立的主因
        precedence = {
            "k-revoked": "revoked",
            "k-revoked-blocked-expired": "revoked",
            "k-blocked": "blocked",
            "k-expiry-invalid": "expiry_invalid",
            "k-sa-with-user": "service_account_invalid",
            "k-sa-no-team": "service_account_invalid",
            "k-team-missing-user-missing": "team_missing",
            "k-project-missing-agent-missing": "project_missing",
            "k-project-mismatch-agent-missing": "project_team_mismatch",
            "k-agent-missing-org-missing": "agent_missing",
            "k-org-mismatch-tenant": "organization_team_mismatch",
            "k-org-missing-user-missing": "org_missing",
            "k-org-kind-invalid": "organization_kind_invalid",
            "k-tenant-mismatch": "tenant_mismatch",
            "k-user-missing": "user_missing",
            "k-user-disabled": "user_disabled",
            "k-org-member-missing": "org_member_missing",
            "k-org-member-disabled": "org_member_disabled",
            "k-team-member-missing": "team_member_missing",
            "k-team-member-disabled": "team_member_disabled",
            "k-team-member-before-team-disabled": "team_member_missing",
            "k-team-disabled": "team_disabled",
            "k-project-disabled": "project_disabled",
            "k-agent-disabled": "agent_disabled",
            "k-agent-isolated": "agent_disabled",
            "k-team-disabled-org-disabled": "team_disabled",
            "k-org-disabled": "org_disabled",
            "k-blocked": "blocked",
        }
        for key_id, expected in precedence.items():
            with self.subTest(precedence=key_id):
                page = await self._page_keys({"status": expected})
                self.assertIn(key_id, {r["id"] for r in page}, f"{key_id} 应按 {expected} 命中")
                detail = await self.client.get(f"/api/keys/{key_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["key"]["status"], expected, key_id)

        # 空串归属引用按已填分类：类型与状态两侧一致
        type_checks = {
            "k-empty-user": "personal",
            "k-empty-team": "team",
            "k-empty-agent": "agent",
            "k-empty-user-team": "team_member",
            "k-sa-good": "service_account",
            "k-agent-good": "agent",
            "k-team-only": "team",
            "k-personal": "personal",
            "k-active": "team_member",
        }
        page_by_id = {r["id"]: r for r in all_rows}
        tool_by_id = {r["id"]: r for r in self._chat_keys({})["keys"]}
        for key_id, expected_type in type_checks.items():
            with self.subTest(empty_ref=key_id):
                self.assertEqual(key_type_of(self._fact_row(key_id)), expected_type, key_id)
                self.assertEqual(self._type_of_spec(key_id), expected_type, key_id)
                self.assertEqual(page_by_id[key_id]["status"], self.expected_status[key_id])
                self.assertIn(key_id, tool_by_id, "空串归属引用密钥必须能在对话列表找到")
                self.assertEqual(tool_by_id[key_id]["key_type"], expected_type)

    def _fact_row(self, key_id: str) -> dict:
        facts = self.key_facts[key_id]
        return {
            "user_id": facts["user_id"],
            "team_id": facts["team_id"],
            "agent_id": facts["agent_id"],
            "is_service_account": facts["is_service_account"],
        }

    async def test_ac2_active_count_unified_across_org_user_agent_and_impact(self) -> None:
        self._as("platform_admin")
        org_a_active = self._expected_ids(
            lambda f: f["org_id"] == "org-a" and f["status"] == "active"
        )
        org_b_active = self._expected_ids(
            lambda f: f["org_id"] == "org-b" and f["status"] == "active"
        )
        self.assertEqual(
            org_a_active,
            {
                "k-active", "k-future-expiry", "k-personal", "k-team-only",
                "k-sa-good", "k-agent-good", "k-default-project",
            },
        )
        self.assertEqual(org_b_active, {"k-org-b-only", "k-user-b-personal"})
        for excluded in (
            "k-blocked", "k-expired", "k-expiry-invalid", "k-revoked", "k-user-disabled",
            "k-team-disabled", "k-project-disabled", "k-agent-disabled", "k-agent-isolated",
            "k-org-member-disabled", "k-team-member-disabled", "k-tenant-mismatch",
            "k-empty-user", "k-cross-team", "k-cross-project", "k-org-disabled",
        ):
            self.assertNotIn(excluded, org_a_active, f"{excluded} 不应计入启用中")

        # 组织目录与详情：页面、对话同一数值
        directory = (await self.client.get("/api/organizations")).json()["organizations"]
        page_orgs = {row["id"]: row for row in directory}
        self.assertEqual(page_orgs["org-a"]["enabled_key_count"], len(org_a_active))
        self.assertEqual(page_orgs["org-b"]["enabled_key_count"], len(org_b_active))
        self.assertEqual(page_orgs["org-off"]["enabled_key_count"], 0)
        self.assertEqual(page_orgs["org-t2"]["enabled_key_count"], 0)
        self.assertEqual(page_orgs["org-badkind"]["enabled_key_count"], 0)
        org_detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(org_detail.status_code, 200, org_detail.text)
        self.assertEqual(org_detail.json()["summary"]["enabled_key_count"], len(org_a_active))
        org_b_detail = await self.client.get("/api/organizations/org-b")
        self.assertEqual(org_b_detail.json()["summary"]["enabled_key_count"], len(org_b_active))

        listed_orgs = self._chat_tool("list_organizations", {}, self.root_id, "platform_admin")
        self.assertTrue(listed_orgs.get("ok"), listed_orgs)
        chat_orgs = {row["id"]: row for row in listed_orgs["organizations"]}
        for org_id in ("org-a", "org-b", "org-off"):
            self.assertEqual(chat_orgs[org_id]["keys_enabled"], page_orgs[org_id]["enabled_key_count"], org_id)
        chat_detail = self._chat_tool("organization_detail", {"id": "org-a"}, self.root_id, "platform_admin")
        self.assertTrue(chat_detail.get("ok"), chat_detail)
        self.assertEqual(chat_detail["summary"]["enabled_key_count"], len(org_a_active))

        # 组织停用：启用中为 0（总密钥数不变）
        self._run_sql("UPDATE organizations SET enabled = 0 WHERE id = 'org-a'")
        try:
            disabled_dir = {
                row["id"]: row
                for row in (await self.client.get("/api/organizations")).json()["organizations"]
            }
            self.assertEqual(disabled_dir["org-a"]["enabled_key_count"], 0)
            self.assertEqual(
                disabled_dir["org-a"]["key_count"], page_orgs["org-a"]["key_count"], "停用不改密钥合计"
            )
            disabled_detail = await self.client.get("/api/organizations/org-a")
            self.assertEqual(disabled_detail.json()["summary"]["enabled_key_count"], 0)
            disabled_chat = self._chat_tool("organization_detail", {"id": "org-a"}, self.root_id, "platform_admin")
            self.assertEqual(disabled_chat["summary"]["enabled_key_count"], 0)
            disabled_list = self._chat_tool("list_organizations", {}, self.root_id, "platform_admin")
            self.assertEqual(
                {row["id"]: row for row in disabled_list["organizations"]}["org-a"]["keys_enabled"], 0
            )
        finally:
            self._run_sql("UPDATE organizations SET enabled = 1 WHERE id = 'org-a'")

        # 用户列表/详情与 list_users：只数 visible 中 active
        user_ok_active = self._expected_ids(
            lambda f: f["user_id"] == "u-ok" and f["status"] == "active"
            and f["org_id"] in ("org-a", "org-b")
        )
        self.assertEqual(user_ok_active, {"k-active", "k-future-expiry", "k-personal", "k-default-project"})
        users_page = {row["id"]: row for row in (await self.client.get("/api/users")).json()["users"]}
        self.assertEqual(users_page["u-ok"]["enabled_key_count"], len(user_ok_active))
        self.assertEqual(users_page["u-ok"]["key_count"], sum(1 for f in self.key_facts.values() if f["user_id"] == "u-ok"))
        user_detail = await self.client.get("/api/users/u-ok")
        self.assertEqual(user_detail.status_code, 200, user_detail.text)
        self.assertEqual(user_detail.json()["user"]["enabled_key_count"], len(user_ok_active))
        listed_users = chat_tools.tool_list_users({})
        self.assertTrue(listed_users.get("ok"), listed_users)
        chat_users = {row["id"]: row for row in listed_users["users"]}
        self.assertEqual(chat_users["u-ok"]["enabled_key_count"], len(user_ok_active))
        for user_id in ("u-ok", "u-off", "u-nomem", "u-b"):
            self.assertEqual(chat_users[user_id]["enabled_key_count"], users_page[user_id]["enabled_key_count"], user_id)
            user_detail_resp = await self.client.get(f"/api/users/{user_id}")
            self.assertEqual(
                user_detail_resp.json()["user"]["enabled_key_count"],
                users_page[user_id]["enabled_key_count"],
                user_id,
            )

        # 绑定角色同一算法：先按可见密钥裁剪再数 active
        self._as_account(self.org_member_a, "external")
        member_visible_active = self._expected_ids(
            lambda f: f["org_id"] == "org-a" and f["status"] == "active"
            and (f["project_id"] if f["project_id"] is not None else f["default_project_id"]) in {"p-a", "p-t2"}
        )
        member_dir = {
            row["id"]: row
            for row in (await self.client.get("/api/organizations")).json()["organizations"]
        }
        self.assertEqual(member_dir["org-a"]["enabled_key_count"], len(member_visible_active))
        member_detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(member_detail.json()["summary"]["enabled_key_count"], len(member_visible_active))
        member_chat = self._chat_tool("organization_detail", {"id": "org-a"}, self.org_member_a, "org_member")
        self.assertTrue(member_chat.get("ok"), member_chat)
        self.assertEqual(member_chat["summary"]["enabled_key_count"], len(member_visible_active))
        member_keys = {row["id"]: row for row in member_detail.json()["keys"]}
        self.assertEqual(
            {key_id for key_id, row in member_keys.items() if row.get("status") == "active"},
            member_visible_active,
        )

        # Agent 列表与 list_agents：Agent 停用/隔离时 0；启用中只数 active
        self._as("platform_admin")
        agent_a_active = self._expected_ids(
            lambda f: f["agent_id"] == "ag-a" and f["status"] == "active"
        )
        self.assertEqual(agent_a_active, {"k-agent-good"})
        agents_page = {row["id"]: row for row in (await self.client.get("/api/agents")).json()["agents"]}
        self.assertEqual(agents_page["ag-a"]["enabled_key_count"], len(agent_a_active))
        self.assertEqual(agents_page["ag-off"]["enabled_key_count"], 0)
        self.assertEqual(agents_page["ag-iso"]["enabled_key_count"], 0)
        listed_agents = chat_tools.tool_list_agents({})
        self.assertTrue(listed_agents.get("ok"), listed_agents)
        chat_agents = {row["id"]: row for row in listed_agents["agents"]}
        for agent_id in ("ag-a", "ag-off", "ag-iso"):
            self.assertEqual(
                chat_agents[agent_id]["enabled_key_count"], agents_page[agent_id]["enabled_key_count"], agent_id
            )
        # Agent 隔离/停用期间计数为 0，恢复后回到 active 数
        for statement, restore, expected in (
            ("UPDATE agents SET kill_switch = 1 WHERE id = 'ag-a'",
             "UPDATE agents SET kill_switch = 0 WHERE id = 'ag-a'", 0),
            ("UPDATE agents SET enabled = 0 WHERE id = 'ag-a'",
             "UPDATE agents SET enabled = 1 WHERE id = 'ag-a'", 0),
        ):
            self._run_sql(statement)
            try:
                row = {r["id"]: r for r in (await self.client.get("/api/agents")).json()["agents"]}["ag-a"]
                self.assertEqual(row["enabled_key_count"], expected)
                self.assertEqual(
                    {r["id"]: r for r in chat_tools.tool_list_agents({})["agents"]}["ag-a"]["enabled_key_count"],
                    expected,
                )
            finally:
                self._run_sql(restore)
        restored = {r["id"]: r for r in (await self.client.get("/api/agents")).json()["agents"]}["ag-a"]
        self.assertEqual(restored["enabled_key_count"], len(agent_a_active))

        # 组织停用/删除影响面：_org_impact.enabled_keys 同口径
        for op in ("org.disable", "org.delete"):
            with self.subTest(impact_op=op):
                estimate = usage_impact._estimate_impact({"changes": [{"op": op, "id": "org-a"}]})
                self.assertTrue(estimate["available"], estimate)
                self.assertEqual(estimate["enabled_keys"], len(org_a_active), op)
                off_estimate = usage_impact._estimate_impact({"changes": [{"op": op, "id": "org-off"}]})
                self.assertEqual(off_estimate["enabled_keys"], 0, op)


class KeyStatusDetailAndRecovery250Tests(KeyStatusFilter250Base):
    """AC-3：逐状态列表/详情、内嵌 status/status_text、A2UI 文案、网关映射、徽标前端与恢复。"""

    async def test_ac3_every_status_list_detail_embedded_and_chat_parity(self) -> None:
        self._as("platform_admin")
        # 列表与详情逐项一致且与夹具预期一致
        for key_id, expected in self.expected_status.items():
            with self.subTest(key_id=key_id):
                detail = await self.client.get(f"/api/keys/{key_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                body = detail.json()["key"]
                self.assertEqual(body["status"], expected, key_id)
                self.assertNotIn(HASH_SENTINEL, detail.text)
                self.assertNotIn(PLAINTEXT_SENTINEL, detail.text)
        all_tool = self._chat_keys({})
        tool_rows = {row["id"]: row for row in all_tool["keys"]}
        for key_id in all_tool["keys"]:
            row = tool_rows[key_id["id"]]
            self.assertEqual(row["status"], self.expected_status[row["id"]], row["id"])
            self.assertEqual(row["status_text"], EXPECTED_STATUS_TEXT[row["status"]], row["id"])
        # 截断不影响前 50 条逐项一致
        page_ids = [r["id"] for r in await self._page_keys({})]
        self.assertEqual([r["id"] for r in all_tool["keys"]], page_ids[:50])
        self.assertEqual(all_tool["total"], len(page_ids))

        # 五个页面详情内嵌 keys[] 新增只读 status
        embedded_surfaces = [
            ("/api/organizations/org-a", "keys"),
            ("/api/teams/tm-a", "keys"),
            ("/api/projects/p-a", "keys"),
            ("/api/users/u-ok", "keys"),
            ("/api/agents/ag-a", "keys"),
        ]
        for path, field in embedded_surfaces:
            with self.subTest(surface=path):
                resp = await self.client.get(path)
                self.assertEqual(resp.status_code, 200, resp.text)
                keys = resp.json()[field]
                self.assertTrue(keys, f"{path} 应有内嵌密钥")
                for row in keys:
                    self.assertIn("status", row, f"{path} 内嵌 keys 缺 status")
                    self.assertEqual(row["status"], self.expected_status[row["id"]], (path, row["id"]))
                self.assertNotIn(HASH_SENTINEL, resp.text)

        # 对话 organization_detail / team_detail 内嵌 keys[] 带 status 与 status_text；A2UI 同文案
        org_chat = chat_routes.run_tool(
            "organization_detail", {"id": "org-a"}, role="platform_admin", account_id=self.root_id
        )
        self.assertTrue(org_chat.get("ok"), org_chat)
        self.assertTrue(org_chat["keys"])
        for row in org_chat["keys"]:
            self.assertEqual(row["status"], self.expected_status[row["id"]], row["id"])
            self.assertEqual(row["status_text"], EXPECTED_STATUS_TEXT[row["status"]], row["id"])
        team_chat = chat_routes.run_tool(
            "team_detail", {"team_id": "tm-a"}, role="platform_admin", account_id=self.root_id
        )
        self.assertTrue(team_chat.get("ok"), team_chat)
        self.assertTrue(team_chat["keys"])
        for row in team_chat["keys"]:
            self.assertEqual(row["status"], self.expected_status[row["id"]], row["id"])
            self.assertEqual(row["status_text"], EXPECTED_STATUS_TEXT[row["status"]], row["id"])

        # A2UI list_keys：状态列用 status_text，不用旧「启用/停用」
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_keys", all_tool, "t250")
        self.assertEqual(diagnostics, [], diagnostics)
        table = next(b for b in blocks if b.get("component") == "Table")
        status_idx = table["columns"].index("状态")
        prefix_to_id = {PREFIX_SENTINEL + kid: kid for kid in self.expected_status}
        status_cells = {}
        for row in table["rows"]:
            # #247：密钥列合并别名后为「前缀…（别名）」/「前缀…」，按省略号前的前缀匹配。
            key_id = prefix_to_id.get(str(row[0]).split("…", 1)[0])
            if key_id:
                status_cells[key_id] = str(row[status_idx])
        for key_id, text in status_cells.items():
            self.assertEqual(text, EXPECTED_STATUS_TEXT[self.expected_status[key_id]], key_id)
        self.assertIn(EXPECTED_STATUS_TEXT["blocked"], status_cells.values())
        self.assertIn(EXPECTED_STATUS_TEXT["revoked"], status_cells.values())

        # A2UI organization_detail：组织归属密钥表状态列用 status_text
        org_blocks, org_diags = chat_a2ui.blocks_for_tool("organization_detail", org_chat, "t250")
        self.assertEqual(org_diags, [], org_diags)
        org_table = next(
            b for b in org_blocks
            if b.get("component") == "Table" and b.get("title") == "组织归属密钥"
        )
        org_status_idx = org_table["columns"].index("状态")
        org_status_cells = {str(row[0]): str(row[org_status_idx]) for row in org_table["rows"]}
        for key_id in ("k-active", "k-blocked", "k-revoked", "k-expired", "k-user-disabled",
                       "k-team-member-disabled", "k-tenant-mismatch", "k-cross-team"):
            if key_id in org_status_cells:
                self.assertEqual(
                    org_status_cells[key_id], EXPECTED_STATUS_TEXT[self.expected_status[key_id]], key_id
                )
        self.assertEqual(org_status_cells["k-blocked"], "已封禁")
        self.assertEqual(org_status_cells["k-revoked"], "已吊销")
        self.assertEqual(org_status_cells["k-active"], "启用中")

        # A2UI team_detail：团队密钥表状态列用 status_text
        team_blocks, team_diags = chat_a2ui.blocks_for_tool("team_detail", team_chat, "t250")
        self.assertEqual(team_diags, [], team_diags)
        team_table = next(
            b for b in team_blocks
            if b.get("component") == "Table" and b.get("title") == "团队密钥"
        )
        team_status_idx = team_table["columns"].index("状态")
        team_status_cells = {str(row[0]): str(row[team_status_idx]) for row in team_table["rows"]}
        for key_id in ("k-active", "k-blocked", "k-revoked", "k-expired", "k-user-disabled"):
            if key_id in team_status_cells:
                self.assertEqual(
                    team_status_cells[key_id], EXPECTED_STATUS_TEXT[self.expected_status[key_id]], key_id
                )
        self.assertEqual(team_status_cells["k-user-disabled"], "用户已停用")

    async def test_ac3_status_mapping_matches_gateway_chain_reasons(self) -> None:
        # 对照网关 ChainReason::as_str（静态读取，不跑 cargo）：24 个失败状态与网关原因一一对应，
        # 第 25 个 active 无失败原因；管理面不得产出映射外取值。
        self.assertEqual(set(GATEWAY_REASON_BY_STATUS), set(DESIGN_STATUS_ORDER) - {"active"})
        self.assertEqual(len(GATEWAY_REASON_BY_STATUS), 24)
        repo_root = Path(__file__).resolve().parents[3]
        gateway_src = repo_root / "gateway" / "src" / "identity" / "mod.rs"
        self.assertTrue(gateway_src.exists(), "缺少网关身份链源码用于对照")
        source = gateway_src.read_text(encoding="utf-8")
        for status, reason in GATEWAY_REASON_BY_STATUS.items():
            self.assertIn(f'"{reason}"', source, f"{status} 对应网关原因 {reason} 未在 ChainReason 映射中找到")
        # 管理面夹具实际产出的状态集合与映射覆盖一致
        self.assertEqual(
            {GATEWAY_REASON_BY_STATUS[s] for s in set(self.expected_status.values()) if s != "active"},
            set(GATEWAY_REASON_BY_STATUS.values()),
        )

    async def test_ac3_blocked_expiry_precedence_and_recovery_returns_active(self) -> None:
        self._as("platform_admin")

        async def status_of(key_id: str) -> str:
            detail = await self.client.get(f"/api/keys/{key_id}")
            self.assertEqual(detail.status_code, 200, detail.text)
            page = {r["id"]: r for r in await self._page_keys({})}[key_id]
            chat = {r["id"]: r for r in self._chat_keys({})["keys"]}.get(key_id)
            self.assertEqual(detail.json()["key"]["status"], page["status"], key_id)
            if chat is not None:
                self.assertEqual(chat["status"], page["status"], key_id)
                self.assertEqual(chat["status_text"], EXPECTED_STATUS_TEXT[page["status"]], key_id)
            return detail.json()["key"]["status"]

        # 封禁期间到期仍 blocked；解封后按到期显示 expired；改未来到期恢复 active
        self.assertEqual(await status_of("k-blocked"), "blocked")
        self._run_sql("UPDATE virtual_keys SET blocked = 0 WHERE id = 'k-blocked'")
        try:
            self.assertEqual(await status_of("k-blocked"), "expired", "封禁期间到期，解封后应显示已过期")
            self._run_sql("UPDATE virtual_keys SET expires_at = ? WHERE id = 'k-blocked'", (self.future_at,))
            self.assertEqual(await status_of("k-blocked"), "active")
            self._run_sql("UPDATE virtual_keys SET blocked = 1 WHERE id = 'k-blocked'")
            self.assertEqual(await status_of("k-blocked"), "blocked", "未到期封禁仍显示已封禁")
        finally:
            self._run_sql(
                "UPDATE virtual_keys SET blocked = 1, expires_at = ? WHERE id = 'k-blocked'", (self.past_at,)
            )

        # 恢复被停用环节后回到 active
        recovery_steps = [
            ("k-user-disabled", "UPDATE users SET enabled = 1, status = 'active' WHERE id = 'u-off'"),
            ("k-user-status-disabled", "UPDATE users SET status = 'active' WHERE id = 'u-status-off'"),
            ("k-org-member-disabled",
             "UPDATE organization_memberships SET enabled = 1 WHERE user_id = 'u-mem-off' AND organization_id = 'org-a'"),
            ("k-team-member-disabled",
             "UPDATE team_memberships SET enabled = 1 WHERE team_id = 'tm-a' AND user_id = 'u-teammem-off'"),
            ("k-team-disabled", "UPDATE teams SET enabled = 1 WHERE id = 'tm-off'"),
            ("k-project-disabled", "UPDATE projects SET enabled = 1 WHERE id = 'p-off'"),
            ("k-agent-disabled", "UPDATE agents SET enabled = 1 WHERE id = 'ag-off'"),
            ("k-agent-isolated", "UPDATE agents SET kill_switch = 0 WHERE id = 'ag-iso'"),
            ("k-org-disabled", "UPDATE organizations SET enabled = 1 WHERE id = 'org-off'"),
        ]
        for key_id, restore_sql in recovery_steps:
            with self.subTest(recover=key_id):
                before = await status_of(key_id)
                self.assertNotEqual(before, "active", key_id)
                self._run_sql(restore_sql)
                try:
                    self.assertEqual(await status_of(key_id), "active", f"{key_id} 恢复后应回到启用中")
                finally:
                    conn = sqlite3.connect(self.keys)
                    try:
                        if key_id == "k-user-disabled":
                            conn.execute("UPDATE users SET enabled = 0, status = 'disabled' WHERE id = 'u-off'")
                        elif key_id == "k-user-status-disabled":
                            conn.execute("UPDATE users SET status = 'disabled' WHERE id = 'u-status-off'")
                        elif key_id == "k-org-member-disabled":
                            conn.execute(
                                "UPDATE organization_memberships SET enabled = 0 WHERE user_id = 'u-mem-off' AND organization_id = 'org-a'"
                            )
                        elif key_id == "k-team-member-disabled":
                            conn.execute(
                                "UPDATE team_memberships SET enabled = 0 WHERE team_id = 'tm-a' AND user_id = 'u-teammem-off'"
                            )
                        elif key_id == "k-team-disabled":
                            conn.execute("UPDATE teams SET enabled = 0 WHERE id = 'tm-off'")
                        elif key_id == "k-project-disabled":
                            conn.execute("UPDATE projects SET enabled = 0 WHERE id = 'p-off'")
                        elif key_id == "k-agent-disabled":
                            conn.execute("UPDATE agents SET enabled = 0 WHERE id = 'ag-off'")
                        elif key_id == "k-agent-isolated":
                            conn.execute("UPDATE agents SET kill_switch = 1 WHERE id = 'ag-iso'")
                        elif key_id == "k-org-disabled":
                            conn.execute("UPDATE organizations SET enabled = 0 WHERE id = 'org-off'")
                        conn.commit()
                    finally:
                        conn.close()


class KeyScopeAndBoundary250Tests(KeyStatusFilter250Base):
    """AC-4：范围裁剪、旧库失败关闭、缺可选列、无权限 403、只读与零泄露。"""

    async def test_ac4_embedded_status_derived_before_masking_and_scope_visibility(self) -> None:
        self._as_account(self.org_admin_a, "external")
        detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        rows = {row["id"]: row for row in detail.json()["keys"]}
        self.assertIn("k-cross-team", rows)
        self.assertIsNone(rows["k-cross-team"].get("team_id"), "范围外团队标识按 #143 脱敏")
        self.assertEqual(
            rows["k-cross-team"].get("status"), "organization_team_mismatch",
            "状态在脱敏前推导：脱敏不改变状态结论",
        )
        self.assertIn("k-cross-project", rows)
        self.assertIsNone(rows["k-cross-project"].get("project_id"))
        self.assertEqual(rows["k-cross-project"].get("status"), "project_team_mismatch")
        for key_id, row in rows.items():
            self.assertIn("status", row, key_id)
            self.assertEqual(row["status"], self.expected_status[key_id], key_id)
        self.assertNotIn("tm-other-org", detail.text)
        self.assertNotIn("p-b", detail.text)
        # 同一脱敏口径在页面密钥列表与团队详情/项目详情保持
        page_rows = {row["id"]: row for row in await self._page_keys({})}
        self.assertIsNone(page_rows["k-cross-team"].get("team_id"))
        self.assertIsNone(page_rows["k-cross-project"].get("project_id"))
        team_detail = await self.client.get("/api/teams/tm-a")
        self.assertEqual(team_detail.status_code, 200, team_detail.text)
        team_keys = {row["id"]: row for row in team_detail.json()["keys"]}
        self.assertIn("k-active", team_keys)
        self.assertEqual(team_keys["k-active"]["status"], "active")
        project_detail = await self.client.get("/api/projects/p-a")
        self.assertEqual(project_detail.status_code, 200, project_detail.text)
        project_keys = {row["id"]: row for row in project_detail.json()["keys"]}
        self.assertEqual(project_keys["k-active"]["status"], "active")

    async def test_ac4_no_read_permission_403_no_data_and_chat_entry_matrix_unchanged(self) -> None:
        # 无角色/无绑定账号：页面读取动作被拒且无数据
        self._as_account(self.no_role_id, "external")
        for path in ("/api/keys", "/api/keys/k-active", "/api/users", "/api/teams", "/api/projects"):
            with self.subTest(path=path):
                resp = await self.client.get(path)
                self.assertEqual(resp.status_code, 403, (path, resp.text))
                body = resp.json()
                self.assertEqual(body.get("error"), "forbidden", path)
                self.assertNotIn("keys", body)
                self.assertNotIn("users", body)
                self.assertNotIn("teams", body)
                self.assertNotIn("projects", body)
                self.assertNotIn("k-active", resp.text)
        # 无有效范围时对话工具本身失败关闭零行
        tool = chat_tools.tool_list_keys({}, {"account_id": self.no_role_id, "role": None})
        self.assertFalse(tool.get("ok"), tool)
        self.assertFalse(tool.get("keys"))
        self.assertFalse(perm.evaluate(None, "key.read").allowed)

        # 对话入口仍只既有 chat.use 四角色；绑定角色与无角色 403
        self._as("platform_admin")
        for role_key in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self._as(role_key, "internal")
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 200, (role_key, info.text))
            self.assertIn("list_keys", info.json()["tools"], role_key)
        for account_key, kind in (
            ("org_admin_a", "external"), ("org_member_a", "external"),
            ("internal_member", "internal"), ("no_role", "external"),
        ):
            self._as(account_key, kind)
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, (account_key, info.text))
            self.assertEqual(info.json().get("action"), "chat.use", account_key)
        # 权限矩阵不变
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(perm.evaluate(role, "key.read").allowed, role)
            self.assertTrue(perm.evaluate(role, "chat.use").allowed, role)
        for role in ("org_admin", "org_member", "internal_member"):
            self.assertTrue(perm.evaluate(role, "key.read", bound=True).allowed, role)
            self.assertFalse(perm.evaluate(role, "key.read", bound=False).allowed, role)
            self.assertFalse(perm.evaluate(role, "chat.use", bound=True).allowed, role)
        self.assertFalse(chat_routes._tool_allowed("org_admin", "list_keys", {}))

    async def test_ac4_old_identity_db_fail_closed_with_migrate_hint(self) -> None:
        def drop_table(conn, table):
            conn.execute(f"DROP TABLE {table}")

        def drop_column(conn, table, column):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")

        mutations = {
            "missing_agents_table": lambda conn: drop_table(conn, "agents"),
            "missing_organizations_kind": lambda conn: drop_column(conn, "organizations", "kind"),
            "missing_virtual_keys_tenant_id": lambda conn: drop_column(conn, "virtual_keys", "tenant_id"),
        }
        for name, mutate in mutations.items():
            target = self._copy_db(f"old-{name}-250.db", mutate)
            with self.subTest(mutation=name), mock.patch.object(main, "KEYS_DB", str(target)):
                self._as("platform_admin")
                page = await self.client.get("/api/keys")
                self.assertEqual(page.status_code, 503, (name, page.text))
                body = page.json()
                self.assertEqual(body.get("error"), "identity_model_not_ready", name)
                self.assertIn("admin migrate --keys", str(body.get("detail") or ""), name)
                self.assertNotIn("keys", body, "旧库不得显示为正常列表")
                detail = await self.client.get("/api/keys/k-active")
                self.assertEqual(detail.status_code, 503, (name, detail.text))
                self.assertEqual(detail.json().get("error"), "identity_model_not_ready", name)
                tool = chat_routes.run_tool(
                    "list_keys", {}, role="platform_admin", account_id=self.root_id
                )
                self.assertFalse(tool.get("ok"), (name, tool))
                self.assertIn("admin migrate --keys", str(tool.get("error") or ""), name)
                self.assertFalse(tool.get("keys"), name)
                # 组织详情同样失败关闭（旧库不显示为全部正常）
                org_detail = await self.client.get("/api/organizations/org-a")
                self.assertEqual(org_detail.status_code, 503, (name, org_detail.text))
                self.assertEqual(org_detail.json().get("error"), "identity_model_not_ready", name)
                chat_org = chat_routes.run_tool(
                    "organization_detail", {"id": "org-a"}, role="platform_admin", account_id=self.root_id
                )
                self.assertFalse(chat_org.get("ok"), (name, chat_org))
                self.assertIn("admin migrate --keys", str(chat_org.get("error") or ""), name)

    async def test_ac4_optional_columns_absent_reads_normally_without_related_statuses(self) -> None:
        def drop_optional(conn):
            conn.execute("ALTER TABLE virtual_keys DROP COLUMN blocked")
            conn.execute("ALTER TABLE virtual_keys DROP COLUMN expires_at")

        target = self._copy_db("old-optional-250.db", drop_optional)
        with mock.patch.object(main, "KEYS_DB", str(target)):
            self._as("platform_admin")
            rows = await self._page_keys({})
            by_id = {row["id"]: row for row in rows}
            for row in rows:
                self.assertNotIn("blocked", row, "缺列时响应不带 blocked 键")
                self.assertNotIn("expires_at", row, "缺列时响应不带 expires_at 键")
                self.assertNotIn(row["status"], ("blocked", "expired", "expiry_invalid"))
            # 只依赖可选列的密钥按未封禁/未到期处理，变为启用中
            for key_id in ("k-blocked", "k-expired", "k-expiry-invalid"):
                self.assertEqual(by_id[key_id]["status"], "active", key_id)
            self.assertEqual({r["id"] for r in await self._page_keys({"status": "blocked"})}, set())
            self.assertEqual({r["id"] for r in await self._page_keys({"status": "expired"})}, set())
            tool = self._chat_keys({"status": "blocked"})
            self.assertEqual(tool["keys"], [])
            self.assertEqual(tool["total"], 0)
            # 其他状态照常推导
            self.assertEqual(by_id["k-revoked"]["status"], "revoked")
            self.assertEqual(by_id["k-user-disabled"]["status"], "user_disabled")
            self.assertEqual(by_id["k-tenant-mismatch"]["status"], "tenant_mismatch")

    async def test_ac4_read_paths_do_not_write_audit_and_leak_no_secrets(self) -> None:
        self._as("platform_admin")
        before = self._snapshot()
        paths = [
            "/api/keys", "/api/keys?status=active", "/api/keys/k-active", "/api/keys/k-blocked",
            "/api/organizations", "/api/organizations/org-a", "/api/users", "/api/users/u-ok",
            "/api/teams", "/api/teams/tm-a", "/api/projects", "/api/projects/p-a",
            "/api/agents", "/api/agents/ag-a",
        ]
        for path in paths:
            with self.subTest(path=path):
                resp = await self.client.get(path)
                self.assertEqual(resp.status_code, 200, (path, resp.text))
                self.assertNotIn(HASH_SENTINEL, resp.text, path)
                self.assertNotIn(PLAINTEXT_SENTINEL, resp.text, path)
                self.assertIsNone(re.search(r'"key_hash"\s*:', resp.text), path)
        chat_loads = [
            ("list_keys", {}),
            ("list_organizations", {}),
            ("organization_detail", {"id": "org-a"}),
            ("team_detail", {"team_id": "tm-a"}),
            ("list_users", {}),
            ("list_agents", {}),
        ]
        for name, args in chat_loads:
            with self.subTest(tool=name):
                result = chat_routes.run_tool(
                    name, dict(args), role="platform_admin", account_id=self.root_id
                )
                self.assertTrue(result.get("ok"), (name, result))
                serialized = json.dumps(result, ensure_ascii=False)
                self.assertNotIn(HASH_SENTINEL, serialized, name)
                self.assertNotIn(PLAINTEXT_SENTINEL, serialized, name)
                self.assertNotIn("key_hash", serialized, name)
        after = self._snapshot()
        self.assertEqual(after, before, "只读路径不得写任何库或写审计")


if __name__ == "__main__":
    unittest.main()
