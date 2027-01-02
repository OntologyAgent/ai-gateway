"""议题 #551：密钥读取面可选列兼容与字段缺省（测试方案配套失败测试）。

测试方案：docs/test/551-密钥读取面可选列兼容与字段缺省.md
设计：docs/design/551-密钥读取面可选列兼容与字段缺省.md

本文件只写测试、测试夹具与断言，不改产品实现。契约来源（设计定稿，产品总监确认 C-1~C-11）：
- 缺可选列 organizations.name：GET /api/keys、GET /api/keys/{key_id}、对话 list_keys 均 200；
  列表与详情响应省略 org_name 键（不是 null；org_id/org_kind/org_enabled 照常）；不出现
  no such column 等原始 SQL 文本、identity_model_not_ready 或迁移提示；其余字段/顺序不变；
  平台超管与绑定范围管理员一致；对话与 A2UI 只展示组织编号、输出结构不变。
- 缺 default_project_id / default_application_id / default_tool_id（逐列与三列全缺）：列表与详情
  200；三键保留且值均为 null；列表与详情同一把密钥字段集/值一致。
- 缺 users.name：200；subject_name 按 display_name -> login_name -> id 回退；有该列旧库仍按
  COALESCE(display_name, name, login_name, id)；不改必需清单、不提示迁移；列表与详情同口径。
- 缺 blocked / expires_at（单缺/全缺）：200；响应不带对应键；缺列按未封禁/未设到期，不产出
  对应 blocked / expired / expiry_invalid 状态；#250 状态与 active 计数口径不漂移。
- 缺必需表/列（如 agents、organizations.kind、virtual_keys.tenant_id）：/api/keys 与详情 503
  identity_model_not_ready + 统一 detail（缺：...，先运行 admin migrate --keys <path> 补齐）；
  对话 list_keys ok:false 同 detail；A2UI 错误卡片只取后端 detail；不部分返回、无裸 SQL。
- 错误分类边界：未配置/文件不存在保持 keys_store_not_configured；库损坏或合法库其它 SQL
  失败保持 keys_unreadable（不能被宽泛兜底降级为字段缺省）。
- 合法库各角色字段集合/顺序/值、筛选、#250 active 计数、权限矩阵、可见范围裁剪、脱敏、排序
  与改前一致；无权限被拒且无数据；响应无明文/哈希/凭据；其它读取面内嵌 keys[] 回归不改。

夹具全部为临时 SQLite（PortalTestBase 的 TemporaryDirectory 自清）与明显测试哨兵；时间一律
相对 datetime.now(timezone.utc) 生成（到期=now-3 天、创建=now-N 天），不写绝对日期；不启动
服务、不监听固定端口、不读 .local/、keys/。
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
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

HASH_SENTINEL = "SENTINEL-HASH-551-"
PREFIX_SENTINEL = "SENTINEL-PREFIX-551-"
PLAINTEXT_SENTINEL = "SENTINEL-PLAINTEXT-551-"
NOTE_SENTINEL = "SENTINEL-NOTE-551-"
ORG_A_NAME = "SENTINEL-551-ORG-A-NAME"
ORG_B_NAME = "SENTINEL-551-ORG-B-NAME"
TEAM_A_NAME = "SENTINEL-551-TEAM-A"
TEAM_B_NAME = "SENTINEL-551-TEAM-B"
AGENT_A_NAME = "SENTINEL-551-AGENT-A"
USER_FULL_DISPLAY = "SENTINEL-551-USER-FULL-DISPLAY"
USER_FULL_OLD_NAME = "SENTINEL-551-USER-FULL-OLD"
USER_NAME_ONLY_OLD = "SENTINEL-551-USER-NAME-ONLY-OLD"
USER_NAME_ONLY_LOGIN = "SENTINEL-551-USER-NAME-ONLY-LOGIN"
USER_LOGIN_ONLY_LOGIN = "SENTINEL-551-USER-LOGIN-ONLY-LOGIN"
USER_ID_ONLY_ID = "u-id-only"
USER_DISABLED_DISPLAY = "SENTINEL-551-USER-DISABLED-DISPLAY"
USER_B_DISPLAY = "SENTINEL-551-USER-B-DISPLAY"
USER_B_OLD_NAME = "SENTINEL-551-USER-B-OLD"
EXPIRE_INVALID = "not-a-time-551"
DEFAULT_APP_ACTIVE = "app-551"
DEFAULT_TOOL_ACTIVE = "tool-551"
DEFAULT_APP_DEFAULTS = "app-defaults-551"
DEFAULT_TOOL_DEFAULTS = "tool-defaults-551"

# 设计「必需表/列」（与 #250/#544 missing_identity_model 同一清单，顺序与 key_query._IDENTITY_TABLES 一致）。
REQUIRED_IDENTITY_TABLES: dict[str, tuple[str, ...]] = {
    "users": ("id", "tenant_id", "kind", "login_name", "display_name", "enabled", "status"),
    "organization_memberships": ("user_id", "organization_id", "user_role", "enabled"),
    "teams": ("id", "tenant_id", "organization_id", "name", "team_alias", "description", "enabled"),
    "team_memberships": ("team_id", "user_id", "role", "enabled"),
    "projects": ("id", "tenant_id", "team_id", "project_alias", "name", "description", "enabled"),
    "agents": ("id", "tenant_id", "name", "enabled", "kill_switch"),
    "organizations": ("id", "tenant_id", "kind", "enabled"),
}
REQUIRED_VIRTUAL_KEY_OWNERSHIP_COLUMNS = (
    "tenant_id", "user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account",
)

# 合法库字段顺序（来源：当前实现 query_keys / routes.key_detail 的 SELECT 与 attach_key_status/usage 追加顺序）。
LEGAL_LIST_ROW_ORDER = [
    "id", "enabled", "subject_id", "subject_kind", "subject_enabled", "org_id", "org_kind",
    "org_enabled", "org_name", "subject_name",
    "expires_at", "key_prefix", "created_at", "note", "allowed_models", "blocked", "key_alias",
    "user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account",
    "default_project_id", "default_application_id", "default_tool_id",
    "status", "last_used_at", "month_calls", "month_tokens_in", "month_tokens_out",
]
LEGAL_DETAIL_KEY_ORDER = [
    "id", "enabled", "default_project_id", "default_application_id", "default_tool_id",
    "subject_id", "subject_kind", "subject_enabled", "org_id", "org_kind", "org_enabled",
    "org_name", "subject_name",
    "expires_at", "key_prefix", "created_at", "note", "allowed_models", "blocked", "key_alias",
    "user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account",
    "status", "last_used_at", "month_calls", "month_tokens_in", "month_tokens_out",
]
CHAT_ITEM_ORDER = [
    "id", "key_prefix", "subject_id", "org_id", "user_id", "team_id", "project_id", "agent_id",
    "is_service_account", "default_project_id", "default_application_id", "default_tool_id",
    "key_type", "organization_id", "status", "status_text", "expires_at",
    "last_used_at", "month_calls", "month_tokens_in", "month_tokens_out",
]

# 合法库固定夹具顺序（来源：本文件 _seed_identity_world 的 15 把密钥与 created_at 相对时间；
# 排序规则同 query_keys：created_at 倒序，同一秒按 id 升序，缺 created_at 的按 id 排最后）。
LEGAL_KEY_ORDER = [
    "k-a-agent", "k-a-user-disabled",
    "k-a-blocked", "k-a-expired", "k-a-expiry-invalid", "k-a-revoked",
    "k-a-cross-project", "k-a-cross-team", "k-a-defaults", "k-a-team", "k-a-team-cross",
    "k-a-active",
    "k-b-active", "k-b-blocked",
    "k-a-legacy",
]
LEGAL_STATUS = {
    "k-a-active": "active",
    "k-a-team": "active",
    "k-a-revoked": "revoked",
    "k-a-blocked": "blocked",
    "k-a-expired": "expired",
    "k-a-expiry-invalid": "expiry_invalid",
    "k-a-user-disabled": "user_disabled",
    "k-a-agent": "active",
    "k-a-legacy": "active",
    "k-a-cross-team": "organization_team_mismatch",
    "k-a-team-cross": "organization_team_mismatch",
    "k-a-cross-project": "project_team_mismatch",
    "k-a-defaults": "active",
    "k-b-active": "active",
    "k-b-blocked": "blocked",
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
    user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL
);
CREATE TABLE teams (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
    team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
);
CREATE TABLE team_memberships (
    team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
    name TEXT, description TEXT, enabled INTEGER NOT NULL
);
CREATE TABLE agents (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL,
    kill_switch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
CREATE TABLE virtual_keys (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL, key_prefix TEXT,
    enabled INTEGER NOT NULL, blocked INTEGER NOT NULL DEFAULT 0, expires_at TEXT,
    created_at TEXT, note TEXT, allowed_models TEXT, key_alias TEXT,
    user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
    is_service_account INTEGER NOT NULL DEFAULT 0,
    default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, metadata TEXT
);
"""


def not_ready_detail(missing: list[str]) -> str:
    return "身份库还没有新身份模型表/列（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐"


class KeyOptionalColumns551Base(PortalTestBase):
    """完整合法身份库夹具：2 组织、多状态/多归属/跨范围 15 把密钥与各角色账号。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.now = datetime.now(timezone.utc)
        self.past_at = (self.now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.future_at = (self.now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.created_ts = {
            "20h": (self.now - timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "2d": (self.now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "3d": (self.now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "4d": (self.now - timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "5d": (self.now - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            None: None,
        }
        self.key_facts: dict[str, dict] = {}
        self._seed_identity_world()
        self._create_accounts()

    # ── 夹具 ────────────────────────────────────────────────────────────────

    def _seed_identity_world(self) -> None:
        conn = sqlite3.connect(self.keys)
        try:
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
                "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, "
                "contact_name, contact_email, models) VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    ("org-a", "t1", "internal", 1, ORG_A_NAME, "CC-A-551", "联系人-551",
                     "contact-551@example.invalid", '["m-alpha"]'),
                    ("org-b", "t1", "external", 1, ORG_B_NAME, None, None, None, None),
                ],
            )
            conn.executemany(
                "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("u-full", "t1", "internal", "login-full-551", USER_FULL_DISPLAY, USER_FULL_OLD_NAME, 1, "active"),
                    ("u-name-only", "t1", "internal", USER_NAME_ONLY_LOGIN, None, USER_NAME_ONLY_OLD, 1, "active"),
                    ("u-login-only", "t1", "internal", USER_LOGIN_ONLY_LOGIN, None, None, 1, "active"),
                    (USER_ID_ONLY_ID, "t1", "internal", None, None, None, 1, "active"),
                    ("u-b", "t1", "internal", "bob-551", USER_B_DISPLAY, USER_B_OLD_NAME, 1, "active"),
                    ("u-disabled", "t1", "internal", "off-551", USER_DISABLED_DISPLAY, "旧名-off-551", 0, "disabled"),
                ],
            )
            conn.executemany(
                "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
                [
                    ("u-full", "org-a", "org_member", 1),
                    ("u-name-only", "org-a", "org_member", 1),
                    ("u-login-only", "org-a", "org_member", 1),
                    (USER_ID_ONLY_ID, "org-a", "org_member", 1),
                    ("u-b", "org-b", "org_member", 1),
                    ("u-disabled", "org-a", "org_member", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) "
                "VALUES (?,?,?,?,?,?,?)",
                [
                    ("tm-a", "t1", "org-a", TEAM_A_NAME, "team-a", "团队 A", 1),
                    ("tm-b", "t1", "org-b", TEAM_B_NAME, "team-b", "团队 B", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
                [
                    ("tm-a", "u-full", "user", 1),
                    ("tm-a", "u-name-only", "user", 1),
                    ("tm-a", "u-login-only", "user", 1),
                    ("tm-a", USER_ID_ONLY_ID, "user", 1),
                    ("tm-a", "u-disabled", "user", 1),
                    ("tm-b", "u-b", "user", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) "
                "VALUES (?,?,?,?,?,?,?)",
                [
                    ("p-a", "t1", "tm-a", "proj-a", "项目 A", "项目 A 描述", 1),
                    ("p-b", "t1", "tm-b", "proj-b", "项目 B", "项目 B 描述", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES (?,?,?,?,?)",
                [("ag-a", "t1", AGENT_A_NAME, 1, 0)],
            )
            conn.execute(
                "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) "
                "VALUES ('application','app-551','t1','应用 551',1), ('tool','tool-551','t1','工具 551',1)"
            )
            specs = [
                dict(id="k-a-active", created="4d", user_id="u-full", org="org-a", team="tm-a",
                     project="p-a", default_project_id="p-a", default_application_id=DEFAULT_APP_ACTIVE,
                     default_tool_id=DEFAULT_TOOL_ACTIVE, status="active"),
                dict(id="k-a-team", created="3d", user_id=None, org=None, team="tm-a", project="p-a",
                     status="active"),
                dict(id="k-a-revoked", created="2d", user_id="u-full", org="org-a", team="tm-a",
                     project="p-a", enabled=0, status="revoked"),
                dict(id="k-a-blocked", created="2d", user_id="u-name-only", org="org-a", team="tm-a",
                     project="p-a", blocked=1, status="blocked"),
                dict(id="k-a-expired", created="2d", user_id="u-login-only", org="org-a", team="tm-a",
                     project="p-a", expires_at=self.past_at, status="expired"),
                dict(id="k-a-expiry-invalid", created="2d", user_id=USER_ID_ONLY_ID, org="org-a", team="tm-a",
                     project="p-a", expires_at=EXPIRE_INVALID, status="expiry_invalid"),
                dict(id="k-a-user-disabled", created="20h", user_id="u-disabled", org="org-a", team="tm-a",
                     project="p-a", status="user_disabled"),
                dict(id="k-a-agent", created="20h", user_id=None, org="org-a", team="tm-a", project="p-a",
                     agent_id="ag-a", status="active"),
                dict(id="k-a-legacy", created=None, user_id="u-full", org="org-a", team="tm-a",
                     project="p-a", status="active"),
                dict(id="k-a-cross-team", created="3d", user_id="u-full", org="org-a", team="tm-b",
                     project=None, status="organization_team_mismatch"),
                dict(id="k-a-team-cross", created="3d", user_id=None, org="org-a", team="tm-b",
                     project=None, status="organization_team_mismatch"),
                dict(id="k-a-cross-project", created="3d", user_id="u-full", org="org-a", team="tm-a",
                     project="p-b", default_project_id="p-b", status="project_team_mismatch"),
                dict(id="k-a-defaults", created="3d", user_id="u-full", org="org-a", team=None,
                     project=None, default_project_id="p-a", default_application_id=DEFAULT_APP_DEFAULTS,
                     default_tool_id=DEFAULT_TOOL_DEFAULTS, status="active"),
                dict(id="k-b-active", created="5d", user_id="u-b", org="org-b", team="tm-b",
                     project="p-b", status="active"),
                dict(id="k-b-blocked", created="5d", user_id="u-b", org="org-b", team="tm-b",
                     project="p-b", blocked=1, status="blocked"),
            ]
            for spec in specs:
                created_at = self.created_ts[spec["created"]]
                enabled = spec.get("enabled", 1)
                blocked = spec.get("blocked", 0)
                expires_at = spec.get("expires_at")
                user_id = spec.get("user_id")
                organization_id = spec.get("org")
                team_id = spec.get("team")
                project_id = spec.get("project")
                agent_id = spec.get("agent_id")
                is_sa = spec.get("is_service_account", 0)
                default_project_id = spec.get("default_project_id")
                default_application_id = spec.get("default_application_id")
                default_tool_id = spec.get("default_tool_id")
                conn.execute(
                    "INSERT INTO virtual_keys (id, tenant_id, key_hash, key_prefix, enabled, blocked, "
                    "expires_at, created_at, note, allowed_models, key_alias, user_id, organization_id, "
                    "team_id, project_id, agent_id, is_service_account, default_project_id, "
                    "default_application_id, default_tool_id, metadata) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        spec["id"], "t1", HASH_SENTINEL + spec["id"], PREFIX_SENTINEL + spec["id"],
                        enabled, blocked, expires_at, created_at, NOTE_SENTINEL + spec["id"],
                        '["m-alpha"]', "alias-" + spec["id"], user_id, organization_id, team_id,
                        project_id, agent_id, is_sa, default_project_id, default_application_id,
                        default_tool_id, "{}",
                    ),
                )
                team_org = {"tm-a": "org-a", "tm-b": "org-b"}.get(team_id)
                effective_org = organization_id if organization_id is not None else team_org
                if is_sa:
                    key_type = "service_account"
                elif agent_id is not None:
                    key_type = "agent"
                elif team_id is not None and user_id is None:
                    key_type = "team"
                elif user_id is not None and team_id is not None:
                    key_type = "team_member"
                elif user_id is not None and team_id is None:
                    key_type = "personal"
                else:
                    key_type = "unknown"
                self.key_facts[spec["id"]] = {
                    "id": spec["id"],
                    "created_at": created_at,
                    "enabled": bool(enabled),
                    "blocked": bool(blocked),
                    "expires_at": expires_at,
                    "user_id": user_id,
                    "organization_id": organization_id,
                    "team_id": team_id,
                    "project_id": project_id,
                    "agent_id": agent_id,
                    "is_service_account": bool(is_sa),
                    "default_project_id": default_project_id,
                    "default_application_id": default_application_id,
                    "default_tool_id": default_tool_id,
                    "org_id": effective_org,
                    "key_type": key_type,
                    "status": spec["status"],
                }
            conn.commit()
        finally:
            conn.close()

    def _create_accounts(self) -> None:
        self.ops_id = self.create_internal_account("ops-551", "ops")
        self.cost_id = self.create_internal_account("cost-551", "cost_admin")
        self.readonly_id = self.create_internal_account("readonly-551", "internal_readonly")
        self.machine_id = self.create_internal_account("machine-551", "machine")
        self.org_admin_a = self._external(
            "orgadmina-551", org_id="org-a", org_role="org_admin", role="org_admin"
        )
        self.org_member_a = self._external(
            "orgmembera-551", org_id="org-a", org_role="org_member", team_id="tm-a", role="org_member"
        )
        self.internal_member_a = self.create_internal_account("internalmember-551", "internal_member")
        self._attach_identity("internalmember551", self.internal_member_a, org_id="org-a", org_role="org_member")
        self.org_admin_b = self._external(
            "orgadminb-551", org_id="org-b", org_role="org_admin", role="org_admin"
        )
        self.unbound_org_admin = self._external("unboundadmin-551", role="org_admin")
        self.no_role_ext = self._external("norole-551")
        self.accounts = {
            "platform_admin": (self.root_id, "internal"),
            "ops": (self.ops_id, "internal"),
            "cost_admin": (self.cost_id, "internal"),
            "internal_readonly": (self.readonly_id, "internal"),
            "machine": (self.machine_id, "internal"),
            "org_admin_a": (self.org_admin_a, "external"),
            "org_member_a": (self.org_member_a, "external"),
            "internal_member_a": (self.internal_member_a, "internal"),
            "org_admin_b": (self.org_admin_b, "external"),
            "unbound_org_admin": (self.unbound_org_admin, "external"),
            "no_role": (self.no_role_ext, "external"),
        }
        self.role_by_account = {
            "platform_admin": "platform_admin",
            "ops": "ops",
            "cost_admin": "cost_admin",
            "internal_readonly": "internal_readonly",
            "machine": "machine",
            "org_admin_a": "org_admin",
            "org_member_a": "org_member",
            "internal_member_a": "internal_member",
            "org_admin_b": "org_admin",
            "unbound_org_admin": "org_admin",
            "no_role": None,
        }

    def _external(self, login: str, *, org_id: str | None = None, org_role: str = "org_member",
                  team_id: str | None = None, enabled: int = 1, role: str | None = None) -> str:
        account, invite = self.store.create_account(login, "external", login, created_by=self.root_id)
        assert account is not None and invite is not None, login
        self.store.accept_invite(invite["token"], PASSWORD)
        if role is not None:
            self.perm.set_role(account["id"], role, updated_by="test")
        self._attach_identity(login, account["id"], org_id=org_id, org_role=org_role,
                              team_id=team_id, enabled=enabled)
        return account["id"]

    def _attach_identity(self, login: str, account_id: str, *, org_id: str | None = None,
                         org_role: str = "org_member", team_id: str | None = None,
                         enabled: int = 1) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO users (id, tenant_id, kind, login_name, display_name, name, "
                "enabled, status) VALUES (?, 't1', 'internal', ?, ?, ?, 1, 'active')",
                (account_id, login, login, login),
            )
            if org_id:
                conn.execute(
                    "INSERT OR REPLACE INTO organization_memberships "
                    "(user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
                    (account_id, org_id, org_role, enabled),
                )
            if team_id:
                conn.execute(
                    "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) "
                    "VALUES (?,?,?,?)",
                    (team_id, account_id, "user", 1),
                )
            conn.commit()
        finally:
            conn.close()

    # ── 请求与断言助手 ──────────────────────────────────────────────────────

    def _use(self, account: str) -> None:
        account_id, kind = self.accounts[account]
        self.use_account(account_id, kind)

    async def _page_keys(self, params: dict | None = None, label: str = "") -> tuple[list[dict], str]:
        resp = await self.client.get("/api/keys", params=params or {})
        self.assertEqual(resp.status_code, 200, f"{label}: {resp.text}")
        self._assert_no_secret_material(resp.text, label or str(params))
        return resp.json()["keys"], resp.text

    async def _page_keys_as(self, account: str, params: dict | None = None,
                            label: str = "") -> tuple[list[dict], str]:
        self._use(account)
        return await self._page_keys(params, label or account)

    async def _detail(self, key_id: str, label: str = "") -> tuple[dict, str]:
        resp = await self.client.get(f"/api/keys/{key_id}")
        self.assertEqual(resp.status_code, 200, f"{label}/{key_id}: {resp.text}")
        self._assert_no_secret_material(resp.text, f"{label}/{key_id}")
        return resp.json()["key"], resp.text

    def _run_tool(self, account: str, params: dict | None = None) -> dict:
        account_id, _kind = self.accounts[account]
        return chat_routes.run_tool(
            "list_keys", dict(params or {}), role=self.role_by_account[account], account_id=account_id
        )

    def _dispatch(self, account: str, params: dict | None = None) -> dict:
        account_id, _kind = self.accounts[account]
        role = self.role_by_account[account]
        return chat_tools.dispatch(
            "list_keys", dict(params or {}), role=role, ctx={"account_id": account_id, "role": role}
        )

    async def _org_counts(self, account: str = "platform_admin") -> dict[str, tuple[int, int]]:
        self._use(account)
        resp = await self.client.get("/api/organizations")
        self.assertEqual(resp.status_code, 200, f"{account}: {resp.text}")
        return {
            row["id"]: (row["key_count"], row["enabled_key_count"])
            for row in resp.json()["organizations"]
        }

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

    @staticmethod
    def _drop_table(table: str):
        def mutate(conn: sqlite3.Connection) -> None:
            conn.execute(f'DROP TABLE "{table}"')
        return mutate

    @staticmethod
    def _drop_column(table: str, column: str):
        def mutate(conn: sqlite3.Connection) -> None:
            conn.execute(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
        return mutate

    @staticmethod
    def _drop_columns(table: str, columns: list[str]):
        def mutate(conn: sqlite3.Connection) -> None:
            for column in columns:
                conn.execute(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
        return mutate

    def _assert_no_secret_material(self, text: str, label: str) -> None:
        self.assertNotIn(HASH_SENTINEL, text, f"{label}: 不得泄露哈希")
        self.assertNotIn(PLAINTEXT_SENTINEL, text, f"{label}: 不得泄露明文")
        self.assertIsNone(re.search(r'"key_hash"\s*:', text), f"{label}: 不得返回 key_hash 字段")

    def _assert_no_failure_markers(self, text: str, label: str) -> None:
        lowered = text.lower()
        for marker in (
            "identity_model_not_ready", "keys_unreadable", "keys_store_not_configured",
            "admin migrate", "no such column", "no such table", "sqlite", "traceback",
            "operationalerror", "databaseerror",
        ):
            self.assertNotIn(marker, lowered, f"{label}: 缺可选列不得出现失败/裸 SQL 标记：{marker}")
        self._assert_no_secret_material(text, label)

    def _assert_no_org_names(self, text: str, label: str) -> None:
        self.assertNotIn(ORG_A_NAME, text, f"{label}: 缺 organizations.name 不得泄露旧组织名")
        self.assertNotIn(ORG_B_NAME, text, f"{label}: 缺 organizations.name 不得泄露旧组织名")
        self.assertIsNone(re.search(r'"org_name"\s*:', text), f"{label}: 缺列响应不得出现 org_name 键")

    def _assert_no_raw_sql_or_path(self, response, label: str) -> None:
        text = response.text
        lowered = text.lower()
        for forbidden in ("no such table", "no such column", "sqlite", "traceback", "operationalerror",
                          "databaseerror"):
            self.assertNotIn(forbidden, lowered, f"{label}: 不得出现原始 SQL/底层错误文本：{text}")
        self.assertNotIn(str(self.tmp.name), text, f"{label}: 不得泄露临时路径")
        self._assert_no_secret_material(text, label)

    def _assert_identity_not_ready(self, response, missing: list[str], label: str) -> str:
        detail = not_ready_detail(missing)
        self.assertEqual(response.status_code, 503, f"{label}: {response.text}")
        body = response.json()
        self.assertEqual(body, {"error": "identity_model_not_ready", "detail": detail}, label)
        self.assertNotIn("keys", body, label)
        self._assert_no_raw_sql_or_path(response, label)
        self.assertIn("缺：" + "、".join(missing), detail, label)
        self.assertIn("admin migrate --keys <path> 补齐", detail, label)
        return detail

    def _assert_chat_not_ready(self, result: dict, missing: list[str], label: str) -> str:
        detail = not_ready_detail(missing)
        self.assertIs(result.get("ok"), False, label)
        self.assertEqual(result.get("error"), detail, label)
        self.assertNotIn("keys", result, label)
        serialized = json.dumps(result, ensure_ascii=False)
        lowered = serialized.lower()
        for forbidden in ("no such table", "no such column", "sqlite", "traceback"):
            self.assertNotIn(forbidden, lowered, f"{label}: 对话错误不得含裸 SQL")
        self._assert_no_secret_material(serialized, label)
        return detail

    def _expected_ids(self, **filters) -> list[str]:
        """按夹具事实推导合法库根视角筛选结果（相对本文件固定夹具，不是易漂移全局计数）。"""
        out: list[str] = []
        for key_id in LEGAL_KEY_ORDER:
            fact = self.key_facts[key_id]
            if filters.get("status") and fact["status"] != filters["status"]:
                continue
            if filters.get("type") and fact["key_type"] != filters["type"]:
                continue
            if filters.get("org") and fact["org_id"] != filters["org"]:
                continue
            if filters.get("user") and fact["user_id"] != filters["user"]:
                continue
            if filters.get("team") and fact["team_id"] != filters["team"]:
                continue
            if filters.get("project") and (fact["project_id"] or fact["default_project_id"]) != filters["project"]:
                continue
            if filters.get("agent") and fact["agent_id"] != filters["agent"]:
                continue
            if "service_account" in filters and filters["service_account"] is not None:
                want_sa = str(filters["service_account"]).strip().lower() in ("true", "1")
                if fact["is_service_account"] != want_sa:
                    continue
            out.append(key_id)
        return out

    def _visible_ids_for_org(self, org_id: str, project_scope: list[str] | None = None) -> list[str]:
        """组织/项目范围可见密钥（根顺序）；project_scope=None 表示整组织。"""
        out: list[str] = []
        for key_id in LEGAL_KEY_ORDER:
            fact = self.key_facts[key_id]
            if fact["org_id"] != org_id:
                continue
            if project_scope is not None:
                if (fact["project_id"] or fact["default_project_id"]) not in project_scope:
                    continue
            out.append(key_id)
        return out

    def _expected_status_map(self, overrides: dict[str, str] | None = None) -> dict[str, str]:
        statuses = {}
        for key_id in LEGAL_KEY_ORDER:
            status = (overrides or {}).get(key_id, LEGAL_STATUS[key_id])
            statuses[key_id] = status
        return statuses

    def _unknown_field_check(self, row: dict, label: str) -> None:
        self.assertFalse(
            {"key_hash", "hash", "secret", "plaintext", "password", "token"} & set(row),
            f"{label}: 响应行含敏感字段",
        )


class KeyOptionalColumns551Tests(KeyOptionalColumns551Base):
    # ── AC-1：缺可选列照常读取与字段缺省 ────────────────────────────────────

    async def test_ac1_missing_organizations_name_page_detail_chat_and_a2ui_omit_org_name(self) -> None:
        self._use("platform_admin")
        legal_keys, _ = await self._page_keys(label="legal")
        by_id = {row["id"]: row for row in legal_keys}
        legal_list_fields = list(legal_keys[0].keys())
        bound_legal_keys, _ = await self._page_keys_as("org_admin_a", label="legal/org_admin_a")
        legal_by_account = {
            "platform_admin": by_id,
            "org_admin_a": {row["id"]: row for row in bound_legal_keys},
        }
        legal_detail, _ = await self._detail("k-a-active", label="legal")
        legal_detail_fields = list(legal_detail.keys())
        self.assertEqual(by_id["k-a-active"]["org_name"], ORG_A_NAME)
        self.assertEqual(by_id["k-b-active"]["org_name"], ORG_B_NAME)
        self._use("platform_admin")

        target = self._copy_db("org-name-missing-551.db", self._drop_column("organizations", "name"))
        with mock.patch.object(main, "KEYS_DB", str(target)):
            for account, expected_ids in (
                ("platform_admin", LEGAL_KEY_ORDER),
                ("org_admin_a", self._visible_ids_for_org("org-a")),
            ):
                with self.subTest(account=account):
                    keys, text = await self._page_keys_as(account, label=f"missing-org-name/{account}")
                    self._assert_no_failure_markers(text, account)
                    self._assert_no_org_names(text, account)
                    self.assertEqual([row["id"] for row in keys], expected_ids, account)
                    for row in keys:
                        self.assertNotIn("org_name", row, f"{account}/{row['id']}: 缺列不带 org_name 键")
                        self.assertEqual(
                            list(row.keys()),
                            [field for field in legal_list_fields if field != "org_name"],
                            f"{account}/{row['id']}: 除省略 org_name 外字段顺序不变",
                        )
                        self._unknown_field_check(row, f"{account}/{row['id']}")
                        # 与同一账号合法库对照：除省略 org_name 外逐字段（含脱敏/字段顺序语义）一致
                        expected_row = dict(legal_by_account[account][row["id"]])
                        expected_row.pop("org_name")
                        self.assertEqual(row, expected_row,
                                         f"{account}/{row['id']}: 除省略 org_name 外与合法库一致")
                    key, detail_text = await self._detail("k-a-active", label=account)
                    self._assert_no_failure_markers(detail_text, account)
                    self._assert_no_org_names(detail_text, account)
                    self.assertNotIn("org_name", key)
                    self.assertEqual(
                        list(key.keys()),
                        [field for field in legal_detail_fields if field != "org_name"],
                        f"{account}: 详情除省略 org_name 外字段顺序不变",
                    )
                    self.assertEqual((key["org_id"], key["org_kind"], key["org_enabled"]), ("org-a", "internal", True))
                    self.assertEqual(key["status"], "active")
                    self.assertEqual(key["subject_name"], USER_FULL_DISPLAY)
                    team_key, _ = await self._detail("k-a-team", label=account)
                    self.assertEqual(team_key["org_id"], "org-a", "团队归属密钥 org_id 仍按团队组织返回")
                    self.assertNotIn("org_name", team_key)

            self._use("org_admin_b")
            b_keys, b_text = await self._page_keys(label="missing-org-name/org_admin_b")
            self._assert_no_failure_markers(b_text, "org_admin_b")
            self.assertEqual({row["id"] for row in b_keys}, {"k-b-active", "k-b-blocked"})
            for row in b_keys:
                self.assertNotIn("org_name", row)
                self.assertEqual(row["org_id"], "org-b")
            b_detail, b_detail_text = await self._detail("k-b-active", label="org_admin_b")
            self._assert_no_failure_markers(b_detail_text, "org_admin_b")
            self._assert_no_org_names(b_detail_text, "org_admin_b")
            self.assertNotIn("org_name", b_detail)
            self.assertEqual(b_detail["org_id"], "org-b")

            # 对话 list_keys：平台超管与内部只读角色真实工具路径 ok:true，输出结构不含 org_name
            for account, role in (("platform_admin", "platform_admin"), ("internal_readonly", "internal_readonly")):
                with self.subTest(chat_account=account):
                    result = self._run_tool(account, {})
                    self.assertIs(result.get("ok"), True, (account, result))
                    self.assertEqual(result.get("total"), len(LEGAL_KEY_ORDER), account)
                    for item in result["keys"]:
                        self.assertNotIn("org_name", item, f"{account}/{item['id']}")
                        self.assertEqual(list(item.keys()), CHAT_ITEM_ORDER, f"{account}/{item['id']}")
                        self.assertIn("org_id", item)
                        self.assertIn("organization_id", item)
                        self.assertEqual(item["status"], by_id[item["id"]]["status"], account)
                        self.assertEqual(item["org_id"], by_id[item["id"]]["org_id"], account)
                    serialized = json.dumps(result, ensure_ascii=False)
                    self._assert_no_org_names(serialized, f"chat/{account}")
                    blocks, _diag = chat_a2ui.blocks_for_tool("list_keys", result, "t551")
                    table = next((block for block in blocks if block.get("component") == "Table"), None)
                    self.assertIsNotNone(table, f"{account}: A2UI list_keys 需输出表格")
                    self.assertEqual(table["columns"], ["密钥", "归属类型与对象", "状态", "近况", "到期", "默认归属"])
                    self.assertFalse(
                        any("这项查不到" in json.dumps(block, ensure_ascii=False) for block in blocks),
                        f"{account}: 缺可选列不得出现错误卡片",
                    )
                    owners = " ".join(str(row[1]) for row in table["rows"])
                    self.assertIn("组织 org-a", owners)
                    self.assertIn("组织 org-b", owners)
                    table_text = json.dumps(table, ensure_ascii=False)
                    self.assertNotIn(ORG_A_NAME, table_text)
                    self.assertNotIn(ORG_B_NAME, table_text)

            # 绑定范围管理员经共享查询同口径；真实对话工具对 org_admin 的权限拒绝不变
            bound = self._dispatch("org_admin_a", {})
            self.assertIs(bound.get("ok"), True, bound)
            self.assertEqual([item["id"] for item in bound["keys"]], self._visible_ids_for_org("org-a"))
            for item in bound["keys"]:
                self.assertNotIn("org_name", item)
            denied = self._run_tool("org_admin_a", {})
            self.assertIs(denied.get("ok"), False, denied)
            self.assertEqual(denied.get("error"), "当前账号没有该工具权限")

    async def test_ac1_missing_default_attribution_columns_each_and_all_keep_null_keys(self) -> None:
        self._use("platform_admin")
        legal_keys, _ = await self._page_keys(label="legal")
        legal_by_id = {row["id"]: row for row in legal_keys}
        legal_fields = set(legal_keys[0].keys())
        legal_detail, _ = await self._detail("k-a-active", label="legal")
        legal_detail_fields = set(legal_detail.keys())
        self.assertEqual(legal_by_id["k-a-active"]["default_project_id"], "p-a")
        self.assertEqual(legal_by_id["k-a-active"]["default_application_id"], DEFAULT_APP_ACTIVE)
        self.assertEqual(legal_by_id["k-a-active"]["default_tool_id"], DEFAULT_TOOL_ACTIVE)
        self.assertEqual(legal_by_id["k-a-defaults"]["default_application_id"], DEFAULT_APP_DEFAULTS)
        self.assertIsNone(legal_by_id["k-a-team"]["default_project_id"])

        mutations = [
            ("default_project_id", ["default_project_id"]),
            ("default_application_id", ["default_application_id"]),
            ("default_tool_id", ["default_tool_id"]),
            ("all_three", ["default_project_id", "default_application_id", "default_tool_id"]),
        ]
        for name, dropped in mutations:
            with self.subTest(mutation=name):
                target = self._copy_db(
                    f"defaults-missing-551-{name}.db", self._drop_columns("virtual_keys", dropped)
                )
                with mock.patch.object(main, "KEYS_DB", str(target)):
                    self._use("platform_admin")
                    keys, text = await self._page_keys(label=f"missing-defaults/{name}")
                    self._assert_no_failure_markers(text, f"missing-defaults/{name}")
                    rows = {row["id"]: row for row in keys}
                    self.assertEqual([row["id"] for row in keys], LEGAL_KEY_ORDER, name)
                    for row in keys:
                        self.assertEqual(set(row.keys()), legal_fields, f"{name}/{row['id']}: 字段集不变")
                        for column in dropped:
                            self.assertIn(column, row, f"{name}/{row['id']}: 缺列保留 {column} 键")
                            self.assertIsNone(row[column], f"{name}/{row['id']}/{column}: 缺列值 null")
                        for column in ("default_project_id", "default_application_id", "default_tool_id"):
                            if column not in dropped:
                                self.assertEqual(row[column], legal_by_id[row["id"]][column],
                                                 f"{name}/{row['id']}/{column}: 未缺列的值不变")
                        self.assertEqual(row["status"], LEGAL_STATUS[row["id"]], f"{name}/{row['id']}")
                    for key_id in ("k-a-active", "k-a-defaults", "k-a-cross-project", "k-b-active"):
                        key, detail_text = await self._detail(key_id, label=f"missing-defaults/{name}")
                        self._assert_no_failure_markers(detail_text, f"missing-defaults/{name}")
                        self.assertEqual(set(key.keys()), legal_detail_fields, f"{name}/{key_id}: 详情字段集不变")
                        for column in dropped:
                            self.assertIn(column, key, f"{name}/{key_id}: 详情保留 {column} 键")
                            self.assertIsNone(key[column], f"{name}/{key_id}/{column}: 详情值 null")
                        self.assertEqual(key, rows[key_id], f"{name}/{key_id}: 列表与详情同字段集/值一致")
                    result = self._run_tool("platform_admin", {})
                    self.assertIs(result.get("ok"), True, (name, result))
                    self.assertEqual(result.get("total"), len(LEGAL_KEY_ORDER), name)
                    for item in result["keys"]:
                        for column in dropped:
                            self.assertIn(column, item, f"{name}/{item['id']}: 对话保留 {column} 键")
                            self.assertIsNone(item[column], f"{name}/{item['id']}/{column}: 对话值 null")
                    blocks, _diag = chat_a2ui.blocks_for_tool("list_keys", result, "t551")
                    table = next(block for block in blocks if block.get("component") == "Table")
                    active_row = next(row for row in table["rows"]
                                      if row[0] == PREFIX_SENTINEL + "k-a-active")
                    expected_text = "—" if len(dropped) == 3 else None
                    if expected_text is not None:
                        self.assertEqual(active_row[5], expected_text, f"{name}: 缺三列时默认归属显示 —")
                    else:
                        self.assertIn("项目", active_row[5], f"{name}: 未缺项目列时仍展示项目")
                        self.assertIn("应用", active_row[5], f"{name}: 未缺应用列时仍展示应用")
                        self.assertIn("工具", active_row[5], f"{name}: 未缺工具列时仍展示工具")

    async def test_ac1_missing_users_name_subject_name_fallback_chain(self) -> None:
        self._use("platform_admin")
        legal_keys, _ = await self._page_keys(label="legal")
        legal_by_id = {row["id"]: row for row in legal_keys}
        legal_fields = list(legal_keys[0].keys())
        expected_with_name = {
            "k-a-active": USER_FULL_DISPLAY,
            "k-a-team": TEAM_A_NAME,
            "k-a-revoked": USER_FULL_DISPLAY,
            "k-a-blocked": USER_NAME_ONLY_OLD,
            "k-a-expired": USER_LOGIN_ONLY_LOGIN,
            "k-a-expiry-invalid": USER_ID_ONLY_ID,
            "k-a-user-disabled": USER_DISABLED_DISPLAY,
            "k-a-agent": AGENT_A_NAME,
            "k-a-legacy": USER_FULL_DISPLAY,
            "k-a-cross-team": USER_FULL_DISPLAY,
            "k-a-team-cross": TEAM_B_NAME,
            "k-a-cross-project": USER_FULL_DISPLAY,
            "k-a-defaults": USER_FULL_DISPLAY,
            "k-b-active": USER_B_DISPLAY,
            "k-b-blocked": USER_B_DISPLAY,
        }
        for key_id, expected in expected_with_name.items():
            self.assertEqual(legal_by_id[key_id]["subject_name"], expected,
                             f"合法库（有 users.name）subject_name 沿用 COALESCE(display_name,name,login_name,id)：{key_id}")

        target = self._copy_db("users-name-missing-551.db", self._drop_column("users", "name"))
        with mock.patch.object(main, "KEYS_DB", str(target)):
            expected_without_name = dict(expected_with_name)
            expected_without_name["k-a-blocked"] = USER_NAME_ONLY_LOGIN  # display_name NULL -> login_name
            for account, expected_ids in (
                ("platform_admin", LEGAL_KEY_ORDER),
                ("org_admin_a", self._visible_ids_for_org("org-a")),
            ):
                with self.subTest(account=account):
                    expected_for_account = dict(expected_without_name)
                    if account == "org_admin_a":
                        # 团队主体跨组织：可见行脱敏清空团队 subject_id/subject_name（#143/#482 既有口径）
                        expected_for_account["k-a-team-cross"] = None
                    keys, text = await self._page_keys_as(account, label=f"missing-users-name/{account}")
                    self._assert_no_failure_markers(text, account)
                    self.assertNotIn("缺：users", text, f"{account}: 缺 users.name 不进迁移提示")
                    self.assertEqual([row["id"] for row in keys], expected_ids, account)
                    rows = {row["id"]: row for row in keys}
                    for row in keys:
                        self.assertEqual(list(row.keys()), legal_fields,
                                         f"{account}/{row['id']}: 缺 users.name 字段/顺序不变")
                        self.assertEqual(row["subject_name"], expected_for_account[row["id"]],
                                         f"{account}/{row['id']}: subject_name 回退链")
                        self.assertEqual(row["status"], LEGAL_STATUS[row["id"]],
                                         f"{account}/{row['id']}: 状态不变")
                        expected_org_name = (
                            ORG_A_NAME if self.key_facts[row["id"]]["org_id"] == "org-a" else ORG_B_NAME
                        )
                        self.assertEqual(row["org_name"], expected_org_name, f"{account}/{row['id']}")
                    for key_id in ("k-a-active", "k-a-blocked", "k-a-expired", "k-a-expiry-invalid",
                                   "k-a-team", "k-b-active", "k-b-blocked"):
                        if key_id not in rows:
                            continue
                        key, detail_text = await self._detail(key_id, label=f"missing-users-name/{account}")
                        self._assert_no_failure_markers(detail_text, f"missing-users-name/{account}")
                        self.assertEqual(key["subject_name"], expected_for_account[key_id],
                                         f"{account}/{key_id}: 详情 subject_name 同口径")
                        self.assertEqual(key, rows[key_id], f"{account}/{key_id}: 列表与详情一致")
            result = self._run_tool("platform_admin", {})
            self.assertIs(result.get("ok"), True, result)
            self.assertEqual(result.get("total"), len(LEGAL_KEY_ORDER))
            for item in result["keys"]:
                self.assertNotIn("subject_name", item, "对话 list_keys 输出结构不变（不含 subject_name）")
                self.assertEqual(item["status"], LEGAL_STATUS[item["id"]])
            serialized = json.dumps(result, ensure_ascii=False)
            self._assert_no_failure_markers(serialized, "missing-users-name/chat")

    async def test_ac1_missing_blocked_or_expires_at_no_key_and_no_related_statuses(self) -> None:
        self._use("platform_admin")
        legal_keys, _ = await self._page_keys(label="legal")
        legal_by_id = {row["id"]: row for row in legal_keys}
        legal_list_fields = list(legal_keys[0].keys())
        legal_detail, _ = await self._detail("k-a-blocked", label="legal")
        legal_detail_fields = list(legal_detail.keys())
        for key_id, status in LEGAL_STATUS.items():
            self.assertEqual(legal_by_id[key_id]["status"], status, f"合法库状态对照：{key_id}")
        self.assertIs(legal_by_id["k-a-blocked"]["blocked"], True)
        self.assertEqual(legal_by_id["k-a-expired"]["expires_at"], self.past_at)
        self.assertEqual(legal_by_id["k-a-expiry-invalid"]["expires_at"], EXPIRE_INVALID)
        legal_counts = await self._org_counts()
        self._assert_org_counts(legal_counts, self._expected_status_map(), "legal")

        cases = [
            ("blocked_only", ["blocked"],
             {"k-a-blocked": "active", "k-b-blocked": "active"},
             {"blocked"}),
            ("expires_at_only", ["expires_at"],
             {"k-a-expired": "active", "k-a-expiry-invalid": "active"},
             {"expired", "expiry_invalid"}),
            ("both", ["blocked", "expires_at"],
             {"k-a-blocked": "active", "k-b-blocked": "active",
              "k-a-expired": "active", "k-a-expiry-invalid": "active"},
             {"blocked", "expired", "expiry_invalid"}),
        ]
        for name, dropped, overrides, forbidden_statuses in cases:
            with self.subTest(mutation=name):
                target = self._copy_db(
                    f"status-columns-missing-551-{name}.db",
                    self._drop_columns("virtual_keys", dropped),
                )
                with mock.patch.object(main, "KEYS_DB", str(target)):
                    statuses = self._expected_status_map(overrides)
                    self._use("platform_admin")
                    keys, text = await self._page_keys(label=f"missing-status-cols/{name}")
                    self._assert_no_failure_markers(text, f"missing-status-cols/{name}")
                    self.assertEqual([row["id"] for row in keys], LEGAL_KEY_ORDER, name)
                    rows = {row["id"]: row for row in keys}
                    expected_list_fields = [field for field in legal_list_fields if field not in dropped]
                    expected_detail_fields = [field for field in legal_detail_fields if field not in dropped]
                    for row in keys:
                        self.assertEqual(list(row.keys()), expected_list_fields,
                                         f"{name}/{row['id']}: 缺列不带键且顺序不变")
                        for column in dropped:
                            self.assertNotIn(column, row, f"{name}/{row['id']}: 缺列不带 {column} 键")
                        self.assertEqual(row["status"], statuses[row["id"]], f"{name}/{row['id']}")
                        self.assertNotIn(row["status"], forbidden_statuses, f"{name}/{row['id']}")
                        for column in ("blocked", "expires_at"):
                            if column not in dropped:
                                self.assertEqual(row[column], legal_by_id[row["id"]][column],
                                                 f"{name}/{row['id']}/{column}")
                    for key_id in ("k-a-active", "k-a-blocked", "k-a-expired", "k-a-expiry-invalid",
                                   "k-a-team", "k-b-blocked"):
                        key, detail_text = await self._detail(key_id, label=f"missing-status-cols/{name}")
                        self._assert_no_failure_markers(detail_text, f"missing-status-cols/{name}")
                        self.assertEqual(list(key.keys()), expected_detail_fields,
                                         f"{name}/{key_id}: 详情缺列不带键且顺序不变")
                        for column in dropped:
                            self.assertNotIn(column, key, f"{name}/{key_id}: 详情不带 {column} 键")
                        self.assertEqual(key, rows[key_id], f"{name}/{key_id}: 列表与详情一致")
                    for status in forbidden_statuses:
                        filtered, _ = await self._page_keys({"status": status}, label=f"{name}/filter/{status}")
                        self.assertEqual(filtered, [], f"{name}: 缺列后页面按 {status} 筛不出行")
                    tool = self._run_tool("platform_admin", {})
                    self.assertIs(tool.get("ok"), True, (name, tool))
                    for item in tool["keys"]:
                        self.assertEqual(item["status"], statuses[item["id"]], f"{name}/{item['id']}")
                        self.assertNotIn(item["status"], forbidden_statuses, f"{name}/{item['id']}")
                        if "expires_at" in dropped:
                            self.assertNotIn("expires_at", item, f"{name}/{item['id']}: 对话不带 expires_at")
                    for status in forbidden_statuses:
                        tool_filtered = self._run_tool("platform_admin", {"status": status})
                        self.assertIs(tool_filtered.get("ok"), True, (name, status, tool_filtered))
                        self.assertEqual(tool_filtered.get("keys"), [], f"{name}: 对话按 {status} 筛空")
                        self.assertEqual(tool_filtered.get("total"), 0, f"{name}: 对话 total 0")
                    if "expires_at" in dropped:
                        blocks, _diag = chat_a2ui.blocks_for_tool("list_keys", tool, "t551")
                        table = next(block for block in blocks if block.get("component") == "Table")
                        for table_row in table["rows"]:
                            self.assertEqual(table_row[4], "库缺到期列", f"{name}: 缺到期列 A2UI 提示")
                    counts = await self._org_counts()
                    self._assert_org_counts(counts, statuses, name)

    def _assert_org_counts(self, counts: dict[str, tuple[int, int]], statuses: dict[str, str],
                           label: str) -> None:
        expected: dict[str, tuple[int, int]] = {}
        for org_id in ("org-a", "org-b"):
            ids = [key_id for key_id in LEGAL_KEY_ORDER if self.key_facts[key_id]["org_id"] == org_id]
            expected[org_id] = (len(ids), sum(1 for key_id in ids if statuses[key_id] == "active"))
        for org_id in ("org-a", "org-b"):
            self.assertEqual(counts.get(org_id), expected[org_id],
                             f"{label}/{org_id}: 组织目录 key_count/enabled_key_count 按 #250 active 口径")

    async def test_ac1_legal_db_control_fields_order_values_filters_counts_and_chat_parity(self) -> None:
        self._use("platform_admin")
        keys, text = await self._page_keys(label="legal")
        self.assertEqual([row["id"] for row in keys], LEGAL_KEY_ORDER, "合法库排序不变")
        rows = {row["id"]: row for row in keys}
        for row in keys:
            self.assertEqual(list(row.keys()), LEGAL_LIST_ROW_ORDER, f"合法库列表字段顺序：{row['id']}")
            self._unknown_field_check(row, row["id"])
            self.assertEqual(row["status"], LEGAL_STATUS[row["id"]], row["id"])
        # 值与脱敏/不可读字段对照
        active = rows["k-a-active"]
        self.assertEqual(active["subject_id"], "u-full")
        self.assertEqual(active["subject_kind"], "person")
        self.assertIs(active["subject_enabled"], True)
        self.assertEqual(active["org_id"], "org-a")
        self.assertEqual(active["org_kind"], "internal")
        self.assertIs(active["org_enabled"], True)
        self.assertEqual(active["org_name"], ORG_A_NAME)
        self.assertEqual(active["subject_name"], USER_FULL_DISPLAY)
        self.assertIsNone(active["expires_at"])
        self.assertEqual(active["key_prefix"], PREFIX_SENTINEL + "k-a-active")
        self.assertEqual(active["created_at"], self.created_ts["4d"])
        self.assertEqual(active["note"], NOTE_SENTINEL + "k-a-active")
        self.assertEqual(active["allowed_models"], ["m-alpha"])
        self.assertIs(active["blocked"], False)
        self.assertEqual(active["key_alias"], "alias-k-a-active")
        self.assertEqual(active["user_id"], "u-full")
        self.assertEqual(active["organization_id"], "org-a")
        self.assertEqual(active["team_id"], "tm-a")
        self.assertEqual(active["project_id"], "p-a")
        self.assertIsNone(active["agent_id"])
        self.assertIs(active["is_service_account"], False)
        self.assertEqual(active["default_project_id"], "p-a")
        self.assertEqual(active["default_application_id"], DEFAULT_APP_ACTIVE)
        self.assertEqual(active["default_tool_id"], DEFAULT_TOOL_ACTIVE)
        self.assertIsNone(active["last_used_at"])
        self.assertEqual((active["month_calls"], active["month_tokens_in"], active["month_tokens_out"]), (0, 0, 0))

        team = rows["k-a-team"]
        self.assertIsNone(team["user_id"])
        self.assertIsNone(team["organization_id"])
        self.assertEqual(team["org_id"], "org-a")
        self.assertEqual(team["org_name"], ORG_A_NAME)
        self.assertEqual(team["subject_id"], "tm-a")
        self.assertEqual(team["subject_kind"], "team")
        self.assertEqual(team["subject_name"], TEAM_A_NAME)
        self.assertEqual(rows["k-a-agent"]["subject_kind"], "agent")
        self.assertEqual(rows["k-a-agent"]["subject_name"], AGENT_A_NAME)
        self.assertEqual(rows["k-a-agent"]["agent_id"], "ag-a")
        self.assertEqual(rows["k-b-active"]["org_name"], ORG_B_NAME)
        self.assertIs(rows["k-b-active"]["org_enabled"], True)
        self.assertEqual(rows["k-b-blocked"]["status"], "blocked")
        self.assertIs(rows["k-b-blocked"]["blocked"], True)
        self.assertEqual(rows["k-a-cross-project"]["project_id"], "p-b")
        self.assertEqual(rows["k-a-cross-project"]["default_project_id"], "p-b")
        self.assertEqual(rows["k-a-cross-team"]["team_id"], "tm-b")
        self.assertIsNone(rows["k-a-legacy"]["created_at"])

        # 详情与列表同一把密钥字段集/值一致，字段顺序不变
        for key_id in LEGAL_KEY_ORDER:
            key, detail_text = await self._detail(key_id, label="legal")
            self.assertEqual(list(key.keys()), LEGAL_DETAIL_KEY_ORDER, f"合法库详情字段顺序：{key_id}")
            self.assertEqual(set(key.keys()), set(rows[key_id].keys()), f"详情与列表字段集一致：{key_id}")
            self.assertEqual(key, rows[key_id], f"详情与列表同值：{key_id}")
            self._assert_no_failure_markers(detail_text, key_id)

        # 组织目录计数（#250 active 口径）
        counts = await self._org_counts()
        self._assert_org_counts(counts, self._expected_status_map(), "legal")

        # 筛选与对话同源对照（夹具事实推导，不硬编码易漂移全局数）
        filter_cases = [
            {"status": "active"}, {"status": "blocked"}, {"status": "expired"},
            {"type": "personal"}, {"type": "team_member"}, {"type": "team"}, {"type": "agent"},
            {"org": "org-a"}, {"org": "org-b"}, {"team": "tm-a"}, {"project": "p-a"},
            {"agent": "ag-a"}, {"user": "u-full"}, {"service_account": "false"},
            {"service_account": "true"},
        ]
        for filters in filter_cases:
            expected = self._expected_ids(**filters)
            page_rows, _ = await self._page_keys(filters, label=f"filter/{filters}")
            self.assertEqual([row["id"] for row in page_rows], expected, f"页面筛选 {filters}")
            tool = self._run_tool("platform_admin", filters)
            self.assertIs(tool.get("ok"), True, (filters, tool))
            self.assertEqual([item["id"] for item in tool["keys"]], expected, f"对话筛选 {filters}")
            self.assertEqual(tool.get("total"), len(expected), f"对话 total {filters}")
        self.assertEqual(self._expected_ids(service_account=True), [])
        self.assertEqual(self._expected_ids(status="blocked"), ["k-a-blocked", "k-b-blocked"])

        # 对话输出结构/字段顺序与表格对照
        tool = self._run_tool("platform_admin", {})
        self.assertIs(tool.get("ok"), True, tool)
        self.assertEqual([item["id"] for item in tool["keys"]], LEGAL_KEY_ORDER)
        for item in tool["keys"]:
            self.assertEqual(list(item.keys()), CHAT_ITEM_ORDER, f"对话输出字段顺序：{item['id']}")
            self.assertNotIn("org_name", item)
            self.assertNotIn("subject_name", item)
            self.assertEqual(item["key_type"], self.key_facts[item["id"]]["key_type"], item["id"])
            self.assertEqual(item["expires_at"], self.key_facts[item["id"]]["expires_at"], item["id"])
            self.assertEqual(item["default_project_id"], self.key_facts[item["id"]]["default_project_id"])
        blocks, _diag = chat_a2ui.blocks_for_tool("list_keys", tool, "t551")
        table = next(block for block in blocks if block.get("component") == "Table")
        self.assertEqual(table["columns"], ["密钥", "归属类型与对象", "状态", "近况", "到期", "默认归属"])
        table_by_prefix = {row[0]: row for row in table["rows"]}
        active_prefix = PREFIX_SENTINEL + "k-a-active"
        self.assertIn(active_prefix, table_by_prefix)
        self.assertIn("组织 org-a", table_by_prefix[active_prefix][1])
        self.assertIn("项目 p-a", table_by_prefix[active_prefix][5])
        self.assertIn("应用 " + DEFAULT_APP_ACTIVE, table_by_prefix[active_prefix][5])
        self.assertIn("工具 " + DEFAULT_TOOL_ACTIVE, table_by_prefix[active_prefix][5])
        self.assertEqual(table_by_prefix[PREFIX_SENTINEL + "k-a-active"][4], "永不过期")
        self.assertEqual(table_by_prefix[PREFIX_SENTINEL + "k-a-expired"][4], self.past_at)

    async def test_ac1_combined_optional_columns_absent_reads_normally(self) -> None:
        def mutate(conn: sqlite3.Connection) -> None:
            conn.execute('ALTER TABLE organizations DROP COLUMN "name"')
            conn.execute('ALTER TABLE users DROP COLUMN "name"')
            for column in ("default_project_id", "default_application_id", "default_tool_id",
                           "blocked", "expires_at"):
                conn.execute(f'ALTER TABLE virtual_keys DROP COLUMN "{column}"')

        target = self._copy_db("combined-optional-missing-551.db", mutate)
        with mock.patch.object(main, "KEYS_DB", str(target)):
            self._use("platform_admin")
            keys, text = await self._page_keys(label="combined")
            self._assert_no_failure_markers(text, "combined")
            self._assert_no_org_names(text, "combined")
            self.assertEqual([row["id"] for row in keys], LEGAL_KEY_ORDER)
            rows = {row["id"]: row for row in keys}
            for row in keys:
                for column in ("org_name", "blocked", "expires_at"):
                    self.assertNotIn(column, row, f"combined/{row['id']}: 不带 {column} 键")
                for column in ("default_project_id", "default_application_id", "default_tool_id"):
                    self.assertIn(column, row, f"combined/{row['id']}: 保留 {column} 键")
                    self.assertIsNone(row[column], f"combined/{row['id']}: {column} 为 null")
            expected_statuses = self._expected_status_map({
                "k-a-blocked": "active", "k-b-blocked": "active",
                "k-a-expired": "active", "k-a-expiry-invalid": "active",
            })
            for row in keys:
                self.assertEqual(row["status"], expected_statuses[row["id"]], f"combined/{row['id']}")
            self.assertEqual(rows["k-a-blocked"]["subject_name"], USER_NAME_ONLY_LOGIN)
            self.assertEqual(rows["k-a-active"]["subject_name"], USER_FULL_DISPLAY)
            self.assertEqual(rows["k-a-expiry-invalid"]["subject_name"], USER_ID_ONLY_ID)
            for key_id in ("k-a-active", "k-a-blocked", "k-a-team", "k-a-defaults",
                           "k-a-cross-project", "k-b-active"):
                key, detail_text = await self._detail(key_id, label="combined")
                self._assert_no_failure_markers(detail_text, "combined")
                self.assertEqual(key, rows[key_id], f"combined/{key_id}: 详情与列表一致")
            result = self._run_tool("platform_admin", {})
            self.assertIs(result.get("ok"), True, result)
            self.assertEqual(result.get("total"), len(LEGAL_KEY_ORDER))
            for item in result["keys"]:
                self.assertNotIn("org_name", item)
                self.assertNotIn("expires_at", item)
                self.assertEqual(item["status"], expected_statuses[item["id"]], item["id"])
                for column in ("default_project_id", "default_application_id", "default_tool_id"):
                    self.assertIsNone(item[column], f"combined/chat/{item['id']}/{column}")
            for status in ("blocked", "expired", "expiry_invalid"):
                filtered, _ = await self._page_keys({"status": status}, label=f"combined/filter/{status}")
                self.assertEqual(filtered, [], status)
            counts = await self._org_counts()
            self._assert_org_counts(counts, expected_statuses, "combined")

    async def test_ac1_frontend_org_id_fallback_source_and_a2ui_unchanged(self) -> None:
        admin_root = Path(__file__).resolve().parents[2]
        keys_lib = (admin_root / "src" / "lib" / "keys.ts").read_text(encoding="utf-8")
        keys_page = (admin_root / "src" / "pages" / "Keys.tsx").read_text(encoding="utf-8")
        key_detail = (admin_root / "src" / "pages" / "KeyDetail.tsx").read_text(encoding="utf-8")
        # 类型：org_name 可选可空；default_* 三键非可选可空（缺列保留 null）
        self.assertRegex(keys_lib, r"org_name\?:\s*string \| null;",
                         "VirtualKey.org_name 类型保持可选可空")
        for field in ("default_project_id", "default_application_id", "default_tool_id"):
            self.assertRegex(keys_lib, rf"{field}:\s*string \| null;",
                             f"VirtualKey.{field} 类型保持非可选可空")
        # 列表：旧分支 org_name ?? org_id 回退；新分支只显示组织编号，不引用 org_name
        self.assertIn("k.org_name ?? k.org_id", keys_page,
                      "旧分支缺 org_name 键时回落到组织编号")
        new_branch = keys_page.split("k.user_id !== undefined", 1)[1].split(") : (", 1)[0]
        self.assertIn("k.organization_id || k.org_id", new_branch,
                      "新归属分支只显示组织编号")
        self.assertNotIn("org_name", new_branch,
                         "新归属分支不得用 org_name 兜底显示为其他值")
        # 详情：组织显示组织编号，默认归属空值显示「—」，不读取 org_name
        self.assertIn('key.organization_id || key.org_id || "—"', key_detail)
        self.assertNotIn("key.org_name", key_detail)
        for label, field in (("默认项目", "default_project_id"), ("默认应用", "default_application_id"),
                             ("默认工具", "default_tool_id")):
            self.assertIn(label, key_detail)
            self.assertRegex(key_detail, rf"key\.{field}\s*\|\|\s*\"—\"",
                             f"详情 {label} 空值显示「—」")
        # A2UI list_keys 归属列只展示组织编号（源码与运行时核对）
        a2ui_source = (Path(__file__).resolve().parents[2] / "server" / "chat" / "a2ui.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('item.get("organization_id") or item.get("org_id")', a2ui_source,
                      "A2UI list_keys 只展示组织编号")
        self.assertNotIn("org_name", a2ui_source, "A2UI list_keys 不展示组织名称")

    # ── AC-2：必需结构失败关闭、错误分类、合法库不回归 ──────────────────────

    async def test_ac2_missing_required_structure_fail_closed_page_detail_chat_and_a2ui(self) -> None:
        cases = [
            ("missing_agents_table", self._drop_table("agents"), ["agents"]),
            ("missing_teams_table", self._drop_table("teams"), ["teams"]),
            ("missing_organizations_kind", self._drop_column("organizations", "kind"), ["organizations"]),
            ("missing_virtual_keys_tenant_id", self._drop_column("virtual_keys", "tenant_id"),
             ["virtual_keys(新归属列)"]),
            ("missing_users_display_name", self._drop_column("users", "display_name"), ["users"]),
        ]
        for name, mutate, missing in cases:
            with self.subTest(case=name):
                target = self._copy_db(f"required-missing-551-{name}.db", mutate)
                with mock.patch.object(main, "KEYS_DB", str(target)):
                    detail = not_ready_detail(missing)
                    for account in ("platform_admin", "org_admin_a"):
                        self._use(account)
                        page = await self.client.get("/api/keys")
                        self._assert_identity_not_ready(page, missing, f"{name}/{account}/list")
                        self.assertNotIn("k-a-active", page.text, name)
                        key_resp = await self.client.get("/api/keys/k-a-active")
                        self._assert_identity_not_ready(key_resp, missing, f"{name}/{account}/detail")
                        self.assertNotIn("k-a-active", key_resp.text, name)
                    result = self._run_tool("platform_admin", {})
                    self._assert_chat_not_ready(result, missing, f"{name}/chat")
                    self.assertFalse(result.get("keys"), name)
                    blocks, _diag = chat_a2ui.blocks_for_tool("list_keys", result, "t551")
                    self.assertFalse(any(block.get("component") == "Table" for block in blocks),
                                     f"{name}: 旧库不得渲染密钥表格")
                    error_text = json.dumps(blocks, ensure_ascii=False)
                    self.assertIn("这项查不到", error_text)
                    self.assertIn(detail, error_text)

    async def test_ac2_error_classification_not_configured_unreadable_and_real_sql_failure(self) -> None:
        # 1) 未配置 / 文件不存在保持 keys_store_not_configured（先于就绪检查）
        self._use("platform_admin")
        ghost_db = Path(self.tmp.name) / "ghost-keys-551.db"
        for label, keys_db in (("empty", ""), ("missing_file", str(ghost_db))):
            with self.subTest(case=f"not_configured/{label}"):
                with mock.patch.object(main, "KEYS_DB", keys_db):
                    page = await self.client.get("/api/keys")
                    self.assertEqual(page.status_code, 503, page.text)
                    self.assertEqual(page.json(), {"error": "keys_store_not_configured"}, label)
                    key_resp = await self.client.get("/api/keys/k-a-active")
                    self.assertEqual(key_resp.status_code, 503, key_resp.text)
                    self.assertEqual(key_resp.json(), {"error": "keys_store_not_configured"}, label)
                    result = self._run_tool("platform_admin", {})
                    self.assertEqual(result, {"ok": False, "error": "管理面没有接身份库"}, label)

        # 2) 库损坏保持 keys_unreadable，不误报迁移提示、不降级为字段缺省
        corrupt = Path(self.tmp.name) / "corrupt-keys-551.db"
        corrupt.write_text("not a sqlite database-551", encoding="utf-8")
        with self.subTest(case="corrupt"):
            with mock.patch.object(main, "KEYS_DB", str(corrupt)):
                page = await self.client.get("/api/keys")
                self.assertEqual(page.status_code, 503, page.text)
                self.assertEqual(page.json().get("error"), "keys_unreadable", page.text)
                self.assertIn("detail", page.json())
                self.assertNotIn("keys", page.json())
                self.assertNotIn("admin migrate", page.text)
                self.assertNotIn(str(corrupt), page.text)
                self._assert_no_secret_material(page.text, "corrupt/list")
                key_resp = await self.client.get("/api/keys/k-a-active")
                self.assertEqual(key_resp.status_code, 503, key_resp.text)
                self.assertEqual(key_resp.json().get("error"), "keys_unreadable")
                self.assertNotIn("admin migrate", key_resp.text)
                self._assert_no_secret_material(key_resp.text, "corrupt/detail")
                result = self._run_tool("platform_admin", {})
                self.assertIs(result.get("ok"), False, result)
                self.assertTrue(str(result.get("error") or "").startswith("身份库读不了（"), result)
                self.assertNotIn("admin migrate", str(result.get("error") or ""))

        # 3) 真实 SQL 失败（非三个可选列探测范围）保持 keys_unreadable，不能被宽泛兜底吞成 200 缺省
        real_failures = [
            ("missing_enabled_column", self._drop_column("virtual_keys", "enabled")),
            ("optional_and_real_failure", self._drop_columns(
                "virtual_keys", ["enabled"]
            )),
        ]
        for name, mutate in real_failures:
            with self.subTest(case=f"real_sql_failure/{name}"):
                if name == "optional_and_real_failure":
                    base_mutate = mutate

                    def mutate(conn: sqlite3.Connection, base=base_mutate) -> None:
                        conn.execute('ALTER TABLE organizations DROP COLUMN "name"')
                        base(conn)
                target = self._copy_db(f"real-sql-failure-551-{name}.db", mutate)
                with mock.patch.object(main, "KEYS_DB", str(target)):
                    page = await self.client.get("/api/keys")
                    self.assertEqual(page.status_code, 503, f"{name}: {page.text}")
                    self.assertEqual(page.json().get("error"), "keys_unreadable", f"{name}: {page.text}")
                    self.assertNotIn("keys", page.json(), name)
                    self.assertNotIn("identity_model_not_ready", page.text, name)
                    self.assertNotIn("admin migrate", page.text, name)
                    self._assert_no_secret_material(page.text, f"real-sql-failure/{name}")
                    key_resp = await self.client.get("/api/keys/k-a-active")
                    self.assertEqual(key_resp.status_code, 503, f"{name}: {key_resp.text}")
                    self.assertEqual(key_resp.json().get("error"), "keys_unreadable", name)
                    self.assertNotIn("identity_model_not_ready", key_resp.text, name)
                    result = self._run_tool("platform_admin", {})
                    self.assertIs(result.get("ok"), False, f"{name}: {result}")
                    self.assertTrue(str(result.get("error") or "").startswith("身份库读不了（"),
                                    f"{name}: {result}")
                    self.assertNotIn("admin migrate", str(result.get("error") or ""), name)

    async def test_ac2_legal_db_internal_roles_fields_order_filters_counts_and_chat_parity(self) -> None:
        expected_statuses = self._expected_status_map()
        for account in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            with self.subTest(account=account):
                keys, text = await self._page_keys_as(account, label=f"legal/{account}")
                self._assert_no_failure_markers(text, account)
                self.assertEqual([row["id"] for row in keys], LEGAL_KEY_ORDER, f"{account}: 排序不变")
                self.assertEqual(keys[0]["id"], "k-a-agent", f"{account}: 最新创建在前")
                self.assertEqual(keys[-1]["id"], "k-a-legacy", f"{account}: 缺 created_at 排最后")
                rows = {row["id"]: row for row in keys}
                for row in keys:
                    self.assertEqual(list(row.keys()), LEGAL_LIST_ROW_ORDER, f"{account}/{row['id']}")
                    self.assertEqual(row["status"], expected_statuses[row["id"]], f"{account}/{row['id']}")
                    self._unknown_field_check(row, f"{account}/{row['id']}")
                active = rows["k-a-active"]
                self.assertEqual(active["org_name"], ORG_A_NAME)
                self.assertEqual(active["subject_name"], USER_FULL_DISPLAY)
                self.assertEqual(active["default_project_id"], "p-a")
                self.assertEqual(active["default_application_id"], DEFAULT_APP_ACTIVE)
                self.assertEqual(active["default_tool_id"], DEFAULT_TOOL_ACTIVE)
                key, _ = await self._detail("k-a-active", label=f"legal/{account}")
                self.assertEqual(list(key.keys()), LEGAL_DETAIL_KEY_ORDER, f"{account}: 详情字段顺序不变")
                self.assertEqual(key, active, f"{account}: 详情与列表同值")
                blocked_filtered, _ = await self._page_keys({"status": "blocked"}, label=f"{account}/blocked")
                self.assertEqual([row["id"] for row in blocked_filtered], ["k-a-blocked", "k-b-blocked"])
                active_filtered, _ = await self._page_keys({"status": "active"}, label=f"{account}/active")
                self.assertEqual([row["id"] for row in active_filtered], self._expected_ids(status="active"))
                counts = await self._org_counts(account)
                self._assert_org_counts(counts, expected_statuses, account)
                tool = self._run_tool(account, {})
                self.assertIs(tool.get("ok"), True, (account, tool))
                self.assertEqual([item["id"] for item in tool["keys"]], LEGAL_KEY_ORDER, account)
                self.assertEqual(tool.get("total"), len(LEGAL_KEY_ORDER), account)
                for item in tool["keys"]:
                    self.assertEqual(list(item.keys()), CHAT_ITEM_ORDER, f"{account}/chat/{item['id']}")
                    self.assertEqual(item["status"], expected_statuses[item["id"]], account)
                    self.assertNotIn("org_name", item)
                tool_filtered = self._run_tool(account, {"status": "blocked"})
                self.assertIs(tool_filtered.get("ok"), True, account)
                self.assertEqual([item["id"] for item in tool_filtered["keys"]], ["k-a-blocked", "k-b-blocked"])

    async def test_ac2_legal_db_bound_roles_visibility_masking_and_cross_scope_404(self) -> None:
        org_a_visible = self._visible_ids_for_org("org-a")
        org_member_a_visible = self._visible_ids_for_org("org-a", ["p-a"])
        org_b_visible = self._visible_ids_for_org("org-b")
        expected_statuses = self._expected_status_map()
        cases = [
            ("org_admin_a", org_a_visible,
             ["k-a-active", "k-a-cross-team", "k-a-team-cross", "k-a-cross-project", "k-a-agent"]),
            ("org_member_a", org_member_a_visible, ["k-a-active", "k-a-team", "k-a-defaults"]),
            ("internal_member_a", org_a_visible, ["k-a-active", "k-a-cross-team", "k-a-team-cross"]),
            ("org_admin_b", org_b_visible, ["k-b-active", "k-b-blocked"]),
        ]
        for account, expected_ids, detail_ids in cases:
            with self.subTest(account=account):
                keys, text = await self._page_keys_as(account, label=f"bound/{account}")
                self._assert_no_failure_markers(text, account)
                self.assertEqual([row["id"] for row in keys], expected_ids, f"{account}: 可见范围与排序")
                rows = {row["id"]: row for row in keys}
                for row in keys:
                    self.assertEqual(list(row.keys()), LEGAL_LIST_ROW_ORDER, f"{account}/{row['id']}")
                    self.assertEqual(row["status"], expected_statuses[row["id"]], f"{account}/{row['id']}")
                    self._unknown_field_check(row, f"{account}/{row['id']}")
                    # 脱敏：范围外密钥不出现在可见集合，可见行 org_name 属可见组织不清空
                    self.assertEqual(row["org_name"], ORG_A_NAME if row["org_id"] == "org-a" else ORG_B_NAME,
                                     f"{account}/{row['id']}: org_name 属可见组织保留")
                for key_id in detail_ids:
                    key, detail_text = await self._detail(key_id, label=f"bound/{account}")
                    self._assert_no_failure_markers(detail_text, f"bound/{account}")
                    self.assertEqual(list(key.keys()), LEGAL_DETAIL_KEY_ORDER, f"{account}/{key_id}")
                    self.assertEqual(key, rows[key_id], f"{account}/{key_id}: 详情同口径脱敏")
                # 跨范围与不存在密钥同样 404 key_not_found
                hidden = next(k for k in LEGAL_KEY_ORDER if k not in expected_ids)
                cross = await self.client.get(f"/api/keys/{hidden}")
                ghost = await self.client.get("/api/keys/k-ghost-551")
                self.assertEqual(cross.status_code, 404, f"{account}/{hidden}: {cross.text}")
                self.assertEqual(ghost.status_code, 404, f"{account}/ghost")
                self.assertEqual(cross.json(), {"error": "key_not_found"}, account)
                self.assertEqual(cross.text, ghost.text, f"{account}: 跨范围与不存在响应一致")
                self.assertNotIn(hidden, cross.text, account)
                # 对话共享查询同范围（真实对话工具对绑定角色仍拒绝，矩阵不变）
                dispatched = self._dispatch(account, {})
                self.assertIs(dispatched.get("ok"), True, (account, dispatched))
                self.assertEqual([item["id"] for item in dispatched["keys"]], expected_ids, account)
                self.assertEqual(dispatched.get("total"), len(expected_ids), account)
                for item in dispatched["keys"]:
                    self.assertNotIn("org_name", item)
                    self.assertEqual(item["status"], expected_statuses[item["id"]], account)
                if account != "internal_member_a":
                    denied = self._run_tool(account, {})
                    self.assertIs(denied.get("ok"), False, (account, denied))
                    self.assertEqual(denied.get("error"), "当前账号没有该工具权限", account)

        # org_admin_a 脱敏明细：范围外团队/项目/default_project/团队主体标识清空；user_id/agent_id 保留
        self._use("org_admin_a")
        a_keys, _ = await self._page_keys(label="org_admin_a/mask")
        a_by_id = {row["id"]: row for row in a_keys}
        cross_team = a_by_id["k-a-cross-team"]
        self.assertIsNone(cross_team["team_id"])
        self.assertIsNone(cross_team["project_id"])
        self.assertIsNone(cross_team["default_project_id"])
        self.assertEqual(cross_team["user_id"], "u-full")
        self.assertEqual(cross_team["subject_id"], "u-full")
        self.assertEqual(cross_team["subject_name"], USER_FULL_DISPLAY)
        self.assertEqual(cross_team["org_name"], ORG_A_NAME)
        self.assertEqual(cross_team["status"], "organization_team_mismatch")
        team_cross = a_by_id["k-a-team-cross"]
        self.assertIsNone(team_cross["team_id"])
        self.assertEqual(team_cross["subject_id"], "")
        self.assertIsNone(team_cross["subject_name"])
        self.assertEqual(team_cross["org_name"], ORG_A_NAME)
        cross_project = a_by_id["k-a-cross-project"]
        self.assertIsNone(cross_project["project_id"])
        self.assertIsNone(cross_project["default_project_id"])
        self.assertEqual(cross_project["team_id"], "tm-a")
        self.assertEqual(cross_project["user_id"], "u-full")
        self.assertEqual(cross_project["subject_id"], "u-full")
        self.assertEqual(cross_project["subject_name"], USER_FULL_DISPLAY)
        self.assertEqual(cross_project["org_name"], ORG_A_NAME)
        agent_key = a_by_id["k-a-agent"]
        self.assertEqual(agent_key["agent_id"], "ag-a")
        self.assertEqual(agent_key["subject_id"], "ag-a")
        self.assertEqual(agent_key["subject_name"], AGENT_A_NAME)
        self.assertEqual(a_by_id["k-a-team"]["team_id"], "tm-a")
        self.assertEqual(a_by_id["k-a-active"]["default_project_id"], "p-a")
        # org_member_a 团队/项目范围只保留可见项目 p-a 的密钥
        self._use("org_member_a")
        member_by_id = {row["id"]: row for row in (await self._page_keys(label="org_member_a"))[0]}
        self.assertEqual(set(member_by_id), set(org_member_a_visible))
        self.assertEqual(member_by_id["k-a-active"]["team_id"], "tm-a")
        self.assertEqual(member_by_id["k-a-active"]["project_id"], "p-a")
        self.assertEqual(member_by_id["k-a-defaults"]["default_project_id"], "p-a")
        self.assertNotIn("k-a-cross-project", member_by_id)
        self.assertNotIn("k-a-cross-team", member_by_id)
        self.assertNotIn("k-a-team-cross", member_by_id)

    async def test_ac2_permissions_401_403_no_data_and_no_secrets(self) -> None:
        # 401 未登录
        with mock.patch.object(main, "_session", return_value=None):
            for path in ("/api/keys", "/api/keys/k-a-active"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 401, f"{path}: {response.text}")
                self.assertEqual(response.json(), {"error": "unauthenticated"}, path)
        # 403 机器账号 / 无绑定组织管理员 / 无角色账号：被拒且无数据
        for account, expected_reason in (
            ("machine", "machine_token_disabled"),
            ("unbound_org_admin", "no_binding"),
            ("no_role", "no_role"),
        ):
            with self.subTest(account=account):
                self._use(account)
                for path in ("/api/keys", "/api/keys/k-a-active"):
                    response = await self.client.get(path)
                    self.assertEqual(response.status_code, 403, f"{account}/{path}: {response.text}")
                    body = response.json()
                    self.assertEqual(body.get("error"), "forbidden", (account, path))
                    self.assertEqual(body.get("action"), "key.read", (account, path))
                    self.assertEqual(body.get("reason"), expected_reason, (account, path))
                    self.assertNotIn("keys", body, (account, path))
                    self.assertNotIn("k-a-active", response.text, (account, path))
                    self.assertNotIn("k-b-active", response.text, (account, path))
                    self._assert_no_secret_material(response.text, f"{account}/{path}")
        # 非法取值输入仍 422 / 对话 ok:false；不存在密钥 404
        self._use("platform_admin")
        for query in ("type=robot", "status=robot", "service_account=maybe"):
            response = await self.client.get("/api/keys?" + query)
            self.assertEqual(response.status_code, 422, f"{query}: {response.text}")
            body = response.json()
            self.assertEqual(body.get("error"), "invalid_parameters", query)
            self.assertNotIn("keys", body, query)
        tool = self._run_tool("platform_admin", {"status": "robot"})
        self.assertIs(tool.get("ok"), False, tool)
        self.assertIn("status 只能是", str(tool.get("error") or ""), tool)
        self.assertNotIn("keys", tool, tool)
        ghost = await self.client.get("/api/keys/k-ghost-551")
        self.assertEqual(ghost.status_code, 404, ghost.text)
        self.assertEqual(ghost.json(), {"error": "key_not_found"})

    async def test_ac2_other_read_surfaces_embedded_keys_regression_unchanged(self) -> None:
        expected_statuses = self._expected_status_map()
        samples = [
            ("legal", None, True),
            ("missing_org_name", self._drop_column("organizations", "name"), False),
            ("missing_users_name", self._drop_column("users", "name"), True),
        ]
        for label, mutate, expect_org_names in samples:
            with self.subTest(sample=label):
                if mutate is None:
                    keys_db = self.keys
                else:
                    target = self._copy_db(f"other-surfaces-551-{label}.db", mutate)
                    keys_db = str(target)
                with mock.patch.object(main, "KEYS_DB", str(keys_db)):
                    self._use("platform_admin")
                    # 用户详情（内嵌 keys[]、组织 organization_name）
                    user_resp = await self.client.get("/api/users/u-full")
                    self.assertEqual(user_resp.status_code, 200, f"{label}/user: {user_resp.text}")
                    user_body = user_resp.json()
                    self.assertEqual(
                        {key["id"] for key in user_body["keys"]},
                        {key_id for key_id in LEGAL_KEY_ORDER if self.key_facts[key_id]["user_id"] == "u-full"},
                        f"{label}/user keys",
                    )
                    for key in user_body["keys"]:
                        self.assertEqual(key["status"], expected_statuses[key["id"]], f"{label}/user/{key['id']}")
                        self.assertNotIn("key_hash", key)
                    self._assert_no_secret_material(user_resp.text, f"{label}/user")
                    self.assertIn("organizations", user_body)
                    org_entry = next(org for org in user_body["organizations"] if org["organization_id"] == "org-a")
                    self.assertIn("organization_name", org_entry,
                                  f"{label}: 用户详情 organization_name 键口径不变")
                    self.assertEqual(org_entry["organization_name"], ORG_A_NAME if expect_org_names else None)

                    # 团队详情（内嵌 keys[]、organization_name 缺列 null）
                    team_resp = await self.client.get("/api/teams/tm-a")
                    self.assertEqual(team_resp.status_code, 200, f"{label}/team: {team_resp.text}")
                    team_body = team_resp.json()
                    team_key_ids = {key_id for key_id in LEGAL_KEY_ORDER if self.key_facts[key_id]["team_id"] == "tm-a"}
                    self.assertEqual({key["id"] for key in team_body["keys"]}, team_key_ids, f"{label}/team keys")
                    for key in team_body["keys"]:
                        self.assertEqual(key["status"], expected_statuses[key["id"]], f"{label}/team/{key['id']}")
                    self.assertIn("organization_name", team_body["team"])
                    self.assertEqual(team_body["team"]["organization_name"],
                                     ORG_A_NAME if expect_org_names else None)
                    self._assert_no_secret_material(team_resp.text, f"{label}/team")

                    # 项目详情（内嵌 keys[]）
                    project_resp = await self.client.get("/api/projects/p-a")
                    self.assertEqual(project_resp.status_code, 200, f"{label}/project: {project_resp.text}")
                    project_body = project_resp.json()
                    project_key_ids = {
                        key_id for key_id in LEGAL_KEY_ORDER if self.key_facts[key_id]["project_id"] == "p-a"
                    }
                    self.assertEqual({key["id"] for key in project_body["keys"]}, project_key_ids,
                                     f"{label}/project keys")
                    for key in project_body["keys"]:
                        self.assertEqual(key["status"], expected_statuses[key["id"]],
                                         f"{label}/project/{key['id']}")
                    self._assert_no_secret_material(project_resp.text, f"{label}/project")

                    # Agent 详情（内嵌 keys[]）
                    agent_resp = await self.client.get("/api/agents/ag-a")
                    self.assertEqual(agent_resp.status_code, 200, f"{label}/agent: {agent_resp.text}")
                    agent_body = agent_resp.json()
                    self.assertEqual([key["id"] for key in agent_body["keys"]], ["k-a-agent"])
                    self.assertEqual(agent_body["keys"][0]["status"], "active")
                    self._assert_no_secret_material(agent_resp.text, f"{label}/agent")

                    # 组织详情（内嵌 keys[]、缺 name 列不带 name 键）
                    org_resp = await self.client.get("/api/organizations/org-a")
                    self.assertEqual(org_resp.status_code, 200, f"{label}/org: {org_resp.text}")
                    org_body = org_resp.json()
                    if expect_org_names:
                        self.assertEqual(org_body["organization"]["name"], ORG_A_NAME)
                    else:
                        self.assertNotIn("name", org_body["organization"], "组织详情缺 name 列不带键")
                    org_key_ids = {key_id for key_id in LEGAL_KEY_ORDER
                                   if self.key_facts[key_id]["org_id"] == "org-a"}
                    self.assertEqual({key["id"] for key in org_body["keys"]}, org_key_ids, f"{label}/org keys")
                    for key in org_body["keys"]:
                        self.assertEqual(key["status"], expected_statuses[key["id"]], f"{label}/org/{key['id']}")
                    self.assertEqual(org_body["summary"]["key_count"], len(org_key_ids))
                    self.assertEqual(org_body["summary"]["enabled_key_count"],
                                     sum(1 for key_id in org_key_ids if expected_statuses[key_id] == "active"))
                    self._assert_no_secret_material(org_resp.text, f"{label}/org")

                    # 对话 team_detail / organization_detail 回归
                    team_chat = chat_routes.run_tool(
                        "team_detail", {"team_id": "tm-a"}, role="platform_admin", account_id=self.root_id
                    )
                    self.assertIs(team_chat.get("ok"), True, (label, team_chat))
                    self.assertEqual({key["id"] for key in team_chat["keys"]}, team_key_ids, f"{label}/chat team")
                    for key in team_chat["keys"]:
                        self.assertEqual(key.get("status_text"),
                                         {"active": "启用中", "blocked": "已封禁", "expired": "已过期",
                                          "expiry_invalid": "到期时间无效", "revoked": "已吊销",
                                          "user_disabled": "用户已停用",
                                          "organization_team_mismatch": "组织与团队不一致",
                                          "project_team_mismatch": "项目与团队不一致"}[expected_statuses[key["id"]]],
                                         f"{label}/chat-team/{key['id']}")
                    self.assertIn("organization_name", team_chat["team"])
                    self.assertEqual(team_chat["team"]["organization_name"],
                                     ORG_A_NAME if expect_org_names else None)
                    org_chat = chat_routes.run_tool(
                        "organization_detail", {"id": "org-a"}, role="platform_admin", account_id=self.root_id
                    )
                    self.assertIs(org_chat.get("ok"), True, (label, org_chat))
                    if expect_org_names:
                        self.assertEqual(org_chat["organization"]["name"], ORG_A_NAME)
                    else:
                        self.assertNotIn("name", org_chat["organization"], "对话组织详情缺 name 列不带键")
                    self.assertEqual(org_chat["summary"]["key_count"], len(org_key_ids))
                    for key in org_chat["keys"]:
                        self.assertEqual(key["status"], expected_statuses[key["id"]], f"{label}/chat-org/{key['id']}")


if __name__ == "__main__":
    unittest.main()
