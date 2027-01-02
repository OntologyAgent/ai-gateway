"""议题 #544：组织目录旧库失败关闭与迁移提示（测试方案配套失败测试）。

测试方案：docs/test/544-组织目录旧库失败关闭与迁移提示.md
设计：docs/design/544-组织目录旧库失败关闭与迁移提示.md

本文件只写测试、测试夹具与断言，不改产品实现。契约来源（设计定稿，产品总监确认 C-1~C-7）：
- 组织目录入口（页面 GET /api/organizations 与对话 list_organizations 共用 build_org_directory）
  在 keys_store_not_configured 判断之后、任何查询/范围裁剪/空结果返回之前做完整身份模型就绪检查：
  缺 7 张必需表或 virtual_keys 归属列（含 tenant_id）任一，统一返回 503 identity_model_not_ready
  与「身份库还没有新身份模型表/列（缺：<缺失项>），先运行 admin migrate --keys <path> 补齐」；
  对话 ok:false 同一 detail；不返回旧公式计数、不显示为空成功、不出现原始 SQL 文本；
  平台超管与绑定角色（含无可见组织的绑定角色）结果一致。
- 删除旧公式兜底、{} 空计数与受限角色单独文案；正常路径复用 #250 共享
  _visible_org_key_counts（可见密钥中 status == "active" 行数）。
- 缺可选列旧库照常读取；缺 models 对话详情保持 models_status；缺 blocked/expires_at 按
  #250 视为未封禁/未到期，不产出对应状态。
- 错误分类边界：未配置/文件不存在保持 keys_store_not_configured；库损坏等真实读失败保持
  keys_unreadable；用量库/登记库不可读仅局部降级（usage.status=unavailable / quota 状态），
  不整页失败；仅缺必需表/列归 identity_model_not_ready。
- 合法库字段集合与顺序、计数、范围裁剪、权限矩阵与 #143/#482 敏感字段脱敏不变。

夹具全部为临时 SQLite（PortalTestBase 的 TemporaryDirectory 自清）与明显测试哨兵；
时间相对 datetime.now(timezone.utc) 生成（到期用相对过去/未来，不写绝对日期）；
不启动服务、不监听固定端口、不读 .local/ 或 keys/。
"""

from __future__ import annotations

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
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

HASH_SENTINEL = "SENTINEL-HASH-544-"
PREFIX_SENTINEL = "SENTINEL-PREFIX-544-"
PLAINTEXT_SENTINEL = "SENTINEL-PLAINTEXT-544-"
NOTE_SENTINEL = "SENTINEL-NOTE-544-"
CONTACT_NAME = "联系人-544"
CONTACT_EMAIL = "contact-544@example.invalid"
B_CONTACT_NAME = "联系人-B-544"
B_CONTACT_EMAIL = "contact-b-544@example.invalid"

# 设计第一节「必需表/列」（与 #250 missing_identity_model 同一清单；顺序与 key_query._IDENTITY_TABLES 一致）。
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
ORG_OPTIONAL_COLUMNS = ("name", "cost_center", "contact_name", "contact_email", "models")
VIRTUAL_KEY_OPTIONAL_COLUMNS = (
    "blocked", "expires_at", "default_project_id", "default_application_id", "default_tool_id",
    "key_alias", "metadata",
)

# 页面组织目录行字段与顺序（设计第三节 #1）；对话目录项字段与顺序（设计第三节 #2）。
PAGE_ROW_KEYS = [
    "id", "kind", "name", "cost_center", "contact_name", "contact_email", "models",
    "enabled", "subject_count", "key_count", "enabled_key_count", "team_count", "project_count",
    "usage", "quota",
]
CHAT_ITEM_KEYS = [
    "id", "name", "kind", "enabled", "subjects", "subjects_enabled", "keys", "keys_enabled",
    "team_count", "project_count", "usage", "quota", "cost_center",
]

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

# 固定夹具计数（来源：本文件 _seed_identity_world 的固定种子，不随其他 PR 的全局注册表漂移）。
FULL_ORG_COUNTS: dict[str, dict[str, int]] = {
    # keys=可见组织归属密钥合计；enabled=其中 status=="active" 行数（#250 统一口径）
    "org-a": {"keys": 11, "enabled": 3, "teams": 2, "projects": 2},
    "org-b": {"keys": 2, "enabled": 1, "teams": 1, "projects": 1},
    "org-c": {"keys": 0, "enabled": 0, "teams": 0, "projects": 0},
    "org-off": {"keys": 1, "enabled": 0, "teams": 0, "projects": 0},
}
# 绑定 org-a 且加入 tm-a 的组织成员：团队项目范围仅启用项目 p-a，隐藏 p-a-off / p-b 上的 3 把密钥。
ORG_MEMBER_A_COUNTS = {"keys": 8, "enabled": 3, "teams": 2, "projects": 2}
ORG_B_ADMIN_COUNTS = {"keys": 2, "enabled": 1, "teams": 1, "projects": 1}
ORG_A_KEY_IDS = {
    "k-a-active", "k-a-team", "k-a-revoked", "k-a-blocked", "k-a-expired", "k-a-expiry-invalid",
    "k-a-user-disabled", "k-a-agent", "k-a-poff", "k-a-cross", "k-a-cross-agent",
}
ORG_MEMBER_A_VISIBLE_KEY_IDS = {
    "k-a-active", "k-a-team", "k-a-revoked", "k-a-blocked", "k-a-expired", "k-a-expiry-invalid",
    "k-a-user-disabled", "k-a-agent",
}


def not_ready_detail(missing: list[str]) -> str:
    return "身份库还没有新身份模型表/列（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐"


def missing_for_column_mutation(table: str, column: str) -> list[str]:
    """设计 §一：除 virtual_keys 归属列统一报「virtual_keys(新归属列)」外，其余按缺失表名报。"""
    if table == "virtual_keys":
        assert column in REQUIRED_VIRTUAL_KEY_OWNERSHIP_COLUMNS, column
        return ["virtual_keys(新归属列)"]
    assert column in REQUIRED_IDENTITY_TABLES[table], (table, column)
    return [table]


class OrgDirectoryFailClosed544Tests(PortalTestBase):
    """完整身份库夹具：4 个组织、多状态密钥、绑定/失效绑定/无绑定角色。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.now = datetime.now(timezone.utc)
        self.past_at = (self.now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.future_at = (self.now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.created_at = (self.now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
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
                    ("org-a", "t1", "internal", 1, "组织 A", "CC-A", CONTACT_NAME, CONTACT_EMAIL, '["m-alpha"]'),
                    ("org-b", "t1", "external", 1, "组织 B", "CC-B", B_CONTACT_NAME, B_CONTACT_EMAIL, None),
                    ("org-c", "t1", "external", 1, "空组织", None, None, None, "[]"),
                    ("org-off", "t1", "internal", 0, "停用组织", None, None, None, None),
                ],
            )
            conn.executemany(
                "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("sub-a", "t1", "internal", "alice", "用户 A", "用户 A", 1, "active"),
                    ("sub-a2", "t1", "internal", "carol", "用户 C", "用户 C", 1, "active"),
                    ("sub-a-off", "t1", "internal", "dave", "停用用户 D", "停用用户 D", 0, "disabled"),
                    ("sub-b", "t1", "internal", "bob", "用户 B", "用户 B", 1, "active"),
                    ("sub-off", "t1", "internal", "erin", "用户 E", "用户 E", 1, "active"),
                ],
            )
            conn.executemany(
                "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
                [
                    ("sub-a", "org-a", "org_member", 1),
                    ("sub-a2", "org-a", "org_member", 1),
                    ("sub-a-off", "org-a", "org_member", 0),
                    ("sub-b", "org-b", "org_member", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) "
                "VALUES (?,?,?,?,?,?,?)",
                [
                    ("tm-a", "t1", "org-a", "团队 A", "team-a", "团队 A 描述", 1),
                    ("tm-a-off", "t1", "org-a", "团队 A 停用", "team-a-off", None, 0),
                    ("tm-b", "t1", "org-b", "团队 B", "team-b", "团队 B 描述", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
                [
                    ("tm-a", "sub-a", "admin", 1),
                    ("tm-b", "sub-b", "user", 1),
                    ("tm-b", "sub-a", "user", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) "
                "VALUES (?,?,?,?,?,?,?)",
                [
                    ("p-a", "t1", "tm-a", "proj-a", "项目 A", "项目 A 描述", 1),
                    ("p-a-off", "t1", "tm-a", "proj-a-off", "项目 A 停用", None, 0),
                    ("p-b", "t1", "tm-b", "proj-b", "项目 B", "项目 B 描述", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES (?,?,?,?,?)",
                [
                    ("ag-a", "t1", "Agent A", 1, 0),
                    ("ag-off", "t1", "Agent Off", 0, 0),
                    ("ag-kill", "t1", "Agent Kill", 1, 1),
                ],
            )
            key_specs = [
                # id, enabled, blocked, expires_at, user_id, org_id, team_id, project_id, agent_id, is_sa
                ("k-a-active", 1, 0, None, "sub-a", "org-a", "tm-a", "p-a", None, 0),
                ("k-a-team", 1, 0, None, None, None, "tm-a", "p-a", None, 0),
                ("k-a-revoked", 0, 0, None, "sub-a", "org-a", "tm-a", "p-a", None, 0),
                ("k-a-blocked", 1, 1, None, "sub-a", "org-a", "tm-a", "p-a", None, 0),
                ("k-a-expired", 1, 0, self.past_at, "sub-a", "org-a", "tm-a", "p-a", None, 0),
                ("k-a-expiry-invalid", 1, 0, "not-a-time-544", "sub-a", "org-a", "tm-a", "p-a", None, 0),
                ("k-a-user-disabled", 1, 0, None, "sub-a-off", "org-a", "tm-a", "p-a", None, 0),
                ("k-a-agent", 1, 0, None, None, "org-a", "tm-a", "p-a", "ag-a", 0),
                ("k-a-poff", 1, 0, None, "sub-a", "org-a", "tm-a", "p-a-off", None, 0),
                ("k-a-cross", 1, 0, None, "sub-a", "org-a", "tm-b", "p-b", None, 0),
                ("k-a-cross-agent", 1, 0, None, None, "org-a", "tm-b", "p-b", "ag-a", 0),
                ("k-b-active", 1, 0, None, "sub-b", "org-b", "tm-b", "p-b", None, 0),
                ("k-b-off", 0, 0, None, "sub-b", "org-b", "tm-b", "p-b", None, 0),
                ("k-off-enabled", 1, 0, None, "sub-off", "org-off", None, None, None, 0),
            ]
            for (
                key_id, enabled, blocked, expires_at, user_id, org_id, team_id, project_id, agent_id, is_sa,
            ) in key_specs:
                conn.execute(
                    "INSERT INTO virtual_keys (id, tenant_id, key_hash, key_prefix, enabled, blocked, "
                    "expires_at, created_at, note, allowed_models, key_alias, user_id, organization_id, "
                    "team_id, project_id, agent_id, is_service_account, default_project_id, "
                    "default_application_id, default_tool_id, metadata) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        key_id, "t1", HASH_SENTINEL + key_id, PREFIX_SENTINEL + key_id, enabled,
                        blocked, expires_at, self.created_at, NOTE_SENTINEL + key_id, '["m-alpha"]',
                        "alias-" + key_id, user_id, org_id, team_id, project_id, agent_id, is_sa,
                        "p-a" if key_id == "k-a-active" else None, "app-544" if project_id else None,
                        "tool-544" if project_id else None, "{}",
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    def _create_accounts(self) -> None:
        self.ops_id = self.create_internal_account("ops-544", "ops")
        self.cost_id = self.create_internal_account("cost-544", "cost_admin")
        self.readonly_id = self.create_internal_account("readonly-544", "internal_readonly")
        self.machine_id = self.create_internal_account("machine-544", "machine")
        # 有平台角色但无有效绑定的绑定角色（role 由存储角色保留，scope 失败关闭）
        self.org_admin_a = self._external("orgadmina-544", org_id="org-a", org_role="org_admin", role="org_admin")
        self.org_member_a = self._external(
            "orgmembera-544", org_id="org-a", org_role="org_member", team_id="tm-a", role="org_member"
        )
        self.internal_member_a = self.create_internal_account("internalmember-544", "internal_member")
        self._attach_identity(
            "internalmember544", self.internal_member_a, org_id="org-a", org_role="org_member"
        )
        self.org_admin_b = self._external("orgadminb-544", org_id="org-b", org_role="org_admin", role="org_admin")
        self.org_off_admin = self._external("orgadminoff-544", org_id="org-off", org_role="org_admin")
        self.unbound_ext = self._external("unbound-544")
        self.invalid_bind = self._external(
            "invalidbind-544", org_id="org-a", org_role="org_admin", enabled=0, role="org_admin"
        )
        self.org_admin_nobind = self._external("orgadminnobind-544", role="org_admin")
        self.internal_member_nobind = self.create_internal_account("internalmembernobind-544", "internal_member")

    def _external(self, login: str, *, org_id: str | None = None, org_role: str = "org_member",
                  team_id: str | None = None, enabled: int = 1, role: str | None = None) -> str:
        account, invite = self.store.create_account(login, "external", login, created_by=self.root_id)
        assert account is not None and invite is not None, login
        self.store.accept_invite(invite["token"], PASSWORD)
        if role is not None:
            self.perm.set_role(account["id"], role, updated_by="test")
        self._attach_identity(login, account["id"], org_id=org_id, org_role=org_role,
                              team_id=team_id, enabled=enabled, kind="external")
        return account["id"]

    def _attach_identity(self, login: str, account_id: str, *, org_id: str | None = None,
                         org_role: str = "org_member", team_id: str | None = None,
                         enabled: int = 1, kind: str = "internal") -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO users (id, tenant_id, kind, login_name, display_name, name, "
                "enabled, status) VALUES (?, 't1', ?, ?, ?, ?, 1, 'active')",
                (account_id, kind, login, login, login),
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

    # ── 通用助手 ────────────────────────────────────────────────────────────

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

    def _chat_run(self, name: str, args: dict, role: str, account_id: str) -> dict:
        return chat_routes.run_tool(name, args, role=role, account_id=account_id)

    def _chat_dispatch(self, name: str, args: dict, account_id: str, role: str | None = None) -> dict:
        return chat_tools.dispatch(name, args, role=role, ctx={"account_id": account_id, "role": role})

    def _member_counts(self, org_id: str) -> tuple[int, int]:
        conn = sqlite3.connect(self.keys)
        try:
            row = conn.execute(
                "SELECT COUNT(DISTINCT user_id), COUNT(DISTINCT CASE WHEN enabled = 1 THEN user_id END) "
                "FROM organization_memberships WHERE organization_id = ?",
                (org_id,),
            ).fetchone()
            return int(row[0] or 0), int(row[1] or 0)
        finally:
            conn.close()

    def _assert_identity_not_ready_response(
        self, response, expected_detail: str, label: str, forbidden_paths: tuple[str, ...] = ()
    ) -> None:
        self.assertEqual(response.status_code, 503, f"{label}: {response.text}")
        body = response.json()
        self.assertEqual(
            body, {"error": "identity_model_not_ready", "detail": expected_detail}, label
        )
        self.assertNotIn("organizations", body, label)
        text = response.text
        for forbidden in ("no such table", "no such column", "sqlite", "Traceback", "OperationalError"):
            self.assertNotIn(forbidden, text.lower(), f"{label}: 不得出现原始 SQL/底层错误文本：{text}")
        for path in forbidden_paths:
            self.assertNotIn(path, text, f"{label}: 不得泄露文件路径")
        for sentinel in (HASH_SENTINEL, PLAINTEXT_SENTINEL, PREFIX_SENTINEL):
            self.assertNotIn(sentinel, text, f"{label}: 不得泄露密钥材料")
        self.assertIn("缺：", expected_detail)
        self.assertIn("admin migrate --keys <path> 补齐", expected_detail)

    def _assert_chat_not_ready(self, result: dict, expected_detail: str, label: str) -> None:
        self.assertIsInstance(result, dict, label)
        self.assertIs(result.get("ok"), False, label)
        self.assertEqual(result.get("error"), expected_detail, label)
        self.assertNotIn("organizations", result, label)
        self.assertNotIn("keys", result, label)
        text = str(result)
        for forbidden in ("no such table", "no such column", "sqlite", "Traceback"):
            self.assertNotIn(forbidden, text.lower(), f"{label}: 对话不得出现原始 SQL 文本：{text}")

    def _assert_a2ui_error_card(self, tool_result: dict, expected_detail: str, label: str) -> None:
        blocks, diags = chat_a2ui.blocks_for_tool("list_organizations", tool_result, "t544")
        self.assertEqual(diags, [], label)
        self.assertEqual(len(blocks), 1, label)
        block = blocks[0]
        self.assertEqual(block.get("component"), "Text", label)
        self.assertEqual(block.get("tone"), "warn", label)
        self.assertEqual(block.get("text"), "这项查不到：" + expected_detail, label)
        text = str(block.get("text") or "")
        for forbidden in ("no such table", "no such column", "sqlite", "Traceback"):
            self.assertNotIn(forbidden, text.lower(), label)

    def _assert_no_secret_material(self, text: str, *, allow_contact: bool = False, label: str = "") -> None:
        for sentinel in (HASH_SENTINEL, PREFIX_SENTINEL, PLAINTEXT_SENTINEL, NOTE_SENTINEL):
            self.assertNotIn(sentinel, text, f"{label}: 响应包含密钥材料哨兵 {sentinel}")
        for field in ("key_hash", "password", "secret", "key_plaintext"):
            self.assertNotIn(f'"{field}"', text, f"{label}: 响应包含敏感字段名 {field}")
        if not allow_contact:
            for contact in (CONTACT_NAME, CONTACT_EMAIL, B_CONTACT_NAME, B_CONTACT_EMAIL):
                self.assertNotIn(contact, text, f"{label}: 响应包含联系人 {contact}")

    async def _assert_old_db_fail_closed(
        self,
        target: Path,
        expected_missing: list[str],
        *,
        label: str,
        full_surfaces: bool,
    ) -> None:
        expected_detail = not_ready_detail(expected_missing)
        forbidden_paths = (str(target), str(self.keys))
        with mock.patch.object(main, "KEYS_DB", str(target)):
            # 页面：平台超管与绑定角色（含无可见组织账号）同结果
            roles = [
                ("platform_admin", self.root_id, "internal"),
                ("ops", self.ops_id, "internal"),
                ("org_admin_a", self.org_admin_a, "external"),
                ("org_admin_nobind", self.org_admin_nobind, "external"),
                ("internal_member_nobind", self.internal_member_nobind, "internal"),
                ("invalid_bind", self.invalid_bind, "external"),
                ("org_off_admin", self.org_off_admin, "external"),
            ]
            if not full_surfaces:
                roles = roles[:2]
            for role, account_id, kind in roles:
                self.use_account(account_id, kind)
                page = await self.client.get("/api/organizations")
                self._assert_identity_not_ready_response(
                    page, expected_detail, f"{label}/{role}/页面目录", forbidden_paths
                )
            # 对话 list_organizations：平台超管真实入口与 A2UI 错误卡片
            self.use_account(self.root_id, "internal")
            chat_result = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
            self._assert_chat_not_ready(chat_result, expected_detail, f"{label}/对话list_organizations")
            self._assert_a2ui_error_card(chat_result, expected_detail, f"{label}/A2UI错误卡片")
            if full_surfaces:
                for role, account_id in (
                    ("ops", self.ops_id),
                    ("cost_admin", self.cost_id),
                    ("internal_readonly", self.readonly_id),
                ):
                    result = self._chat_run("list_organizations", {}, role, account_id)
                    self._assert_chat_not_ready(result, expected_detail, f"{label}/对话{role}")
                for account_id, role in (
                    (self.org_admin_a, "org_admin"),
                    (self.org_admin_nobind, "org_admin"),
                    (self.internal_member_nobind, "internal_member"),
                    (self.invalid_bind, "org_admin"),
                    (self.org_off_admin, None),
                ):
                    result = self._chat_dispatch("list_organizations", {}, account_id, role)
                    self._assert_chat_not_ready(result, expected_detail, f"{label}/绑定角色-direct-{account_id}")
            # 同一旧库样本：组织详情、密钥列表/详情与对话对应工具一致失败关闭（回归）
            self.use_account(self.root_id, "internal")
            detail = await self.client.get("/api/organizations/org-a")
            self._assert_identity_not_ready_response(
                detail, expected_detail, f"{label}/组织详情", forbidden_paths
            )
            keys_list = await self.client.get("/api/keys")
            self._assert_identity_not_ready_response(
                keys_list, expected_detail, f"{label}/密钥列表", forbidden_paths
            )
            if full_surfaces:
                key_detail = await self.client.get("/api/keys/k-a-active")
                self._assert_identity_not_ready_response(
                    key_detail, expected_detail, f"{label}/密钥详情", forbidden_paths
                )
                chat_detail = self._chat_run(
                    "organization_detail", {"id": "org-a"}, "platform_admin", self.root_id
                )
                self._assert_chat_not_ready(
                    chat_detail, expected_detail, f"{label}/对话organization_detail"
                )
                chat_keys = self._chat_run("list_keys", {}, "platform_admin", self.root_id)
                self._assert_chat_not_ready(chat_keys, expected_detail, f"{label}/对话list_keys")

    # ── AC-1：缺必需表/列失败关闭 ────────────────────────────────────────────

    async def test_ac1_missing_required_tables_fail_closed_page_chat_roles_and_regression_surfaces(self) -> None:
        for table in REQUIRED_IDENTITY_TABLES:
            with self.subTest(table=table):
                target = self._copy_db(
                    f"old-missing-table-{table}-544.db", self._drop_table(table)
                )
                await self._assert_old_db_fail_closed(
                    target, [table], label=f"缺表{table}", full_surfaces=True
                )
        with self.subTest(table="virtual_keys"):
            target = self._copy_db(
                "old-missing-table-virtual_keys-544.db", self._drop_table("virtual_keys")
            )
            await self._assert_old_db_fail_closed(
                target,
                ["virtual_keys(新归属列)"],
                label="缺表virtual_keys",
                full_surfaces=True,
            )

    COLUMN_MUTATIONS: tuple[tuple[str, str], ...] = (
        # organizations
        ("organizations", "tenant_id"),
        ("organizations", "kind"),
        ("organizations", "enabled"),
        # virtual_keys 归属列（每个都要进完整 missing_identity_model 检查）
        ("virtual_keys", "tenant_id"),
        ("virtual_keys", "user_id"),
        ("virtual_keys", "organization_id"),
        ("virtual_keys", "team_id"),
        ("virtual_keys", "project_id"),
        ("virtual_keys", "agent_id"),
        ("virtual_keys", "is_service_account"),
        # users
        ("users", "tenant_id"),
        ("users", "kind"),
        ("users", "login_name"),
        ("users", "display_name"),
        ("users", "enabled"),
        ("users", "status"),
        # organization_memberships
        ("organization_memberships", "user_id"),
        ("organization_memberships", "organization_id"),
        ("organization_memberships", "user_role"),
        ("organization_memberships", "enabled"),
        # teams
        ("teams", "tenant_id"),
        ("teams", "organization_id"),
        ("teams", "name"),
        ("teams", "team_alias"),
        ("teams", "description"),
        ("teams", "enabled"),
        # team_memberships
        ("team_memberships", "team_id"),
        ("team_memberships", "user_id"),
        ("team_memberships", "role"),
        ("team_memberships", "enabled"),
        # projects
        ("projects", "tenant_id"),
        ("projects", "team_id"),
        ("projects", "project_alias"),
        ("projects", "name"),
        ("projects", "description"),
        ("projects", "enabled"),
        # agents
        ("agents", "tenant_id"),
        ("agents", "name"),
        ("agents", "enabled"),
        ("agents", "kill_switch"),
    )
    # 代表列做完整读取面回归（页面全部角色 + 对话全部角色 + 详情/密钥/对话工具/A2UI）
    FULL_SURFACE_COLUMNS = {
        ("organizations", "kind"),
        ("virtual_keys", "tenant_id"),
        ("agents", "tenant_id"),
        ("teams", "organization_id"),
    }

    async def test_ac1_missing_required_columns_fail_closed_page_chat_and_regression_surfaces(self) -> None:
        for table, column in self.COLUMN_MUTATIONS:
            with self.subTest(table=table, column=column):
                target = self._copy_db(
                    f"old-missing-col-{table}-{column}-544.db",
                    self._drop_column(table, column),
                )
                await self._assert_old_db_fail_closed(
                    target,
                    missing_for_column_mutation(table, column),
                    label=f"缺列{table}.{column}",
                    full_surfaces=(table, column) in self.FULL_SURFACE_COLUMNS,
                )

    async def test_ac1_bound_roles_including_no_visible_org_share_fail_closed_result(self) -> None:
        cases = (
            ("missing_agents", self._drop_table("agents"), ["agents"]),
            (
                "missing_vk_tenant",
                self._drop_column("virtual_keys", "tenant_id"),
                ["virtual_keys(新归属列)"],
            ),
            (
                "missing_org_kind",
                self._drop_column("organizations", "kind"),
                ["organizations"],
            ),
        )
        page_accounts = (
            ("platform_admin", self.root_id, "internal"),
            ("ops", self.ops_id, "internal"),
            ("org_admin_a", self.org_admin_a, "external"),
            ("org_admin_nobind", self.org_admin_nobind, "external"),
            ("internal_member_nobind", self.internal_member_nobind, "internal"),
            ("invalid_bind", self.invalid_bind, "external"),
            ("org_off_admin", self.org_off_admin, "external"),
        )
        chat_internal = (
            ("platform_admin", self.root_id),
            ("ops", self.ops_id),
            ("cost_admin", self.cost_id),
            ("internal_readonly", self.readonly_id),
        )
        chat_bound = (
            (self.org_admin_a, "org_admin"),
            (self.org_admin_nobind, "org_admin"),
            (self.internal_member_nobind, "internal_member"),
            (self.invalid_bind, "org_admin"),
            (self.org_off_admin, None),
        )
        for name, mutate, missing in cases:
            with self.subTest(case=name):
                target = self._copy_db(f"old-{name}-544.db", mutate)
                expected_detail = not_ready_detail(missing)
                forbidden_paths = (str(target), str(self.keys))
                with mock.patch.object(main, "KEYS_DB", str(target)):
                    for role, account_id, kind in page_accounts:
                        self.use_account(account_id, kind)
                        page = await self.client.get("/api/organizations")
                        self._assert_identity_not_ready_response(
                            page, expected_detail, f"{name}/{role}/页面", forbidden_paths
                        )
                    for role, account_id in chat_internal:
                        result = self._chat_run("list_organizations", {}, role, account_id)
                        self._assert_chat_not_ready(result, expected_detail, f"{name}/对话/{role}")
                        self._assert_a2ui_error_card(result, expected_detail, f"{name}/A2UI/{role}")
                    for account_id, role in chat_bound:
                        result = self._chat_dispatch("list_organizations", {}, account_id, role)
                        self._assert_chat_not_ready(
                            result, expected_detail, f"{name}/对话直接调用/{account_id}"
                        )

    async def test_ac1_old_db_fail_closed_precedes_usage_and_registry_degradation(self) -> None:
        target = self._copy_db(
            "old-agents-with-bad-usage-544.db", self._drop_table("agents")
        )
        bad_usage = Path(self.tmp.name) / "usage-corrupt-precedence-544.db"
        bad_usage.write_text("not a sqlite database", encoding="utf-8")
        bad_registry = Path(self.tmp.name) / "registry-corrupt-precedence-544.db"
        bad_registry.write_text("not a sqlite database", encoding="utf-8")
        expected_detail = not_ready_detail(["agents"])
        with mock.patch.object(main, "KEYS_DB", str(target)), \
                mock.patch.object(main, "USAGE_DB", str(bad_usage)), \
                mock.patch.object(main, "REGISTRY_DB", str(bad_registry)):
            self.use_account(self.root_id, "internal")
            page = await self.client.get("/api/organizations")
            self._assert_identity_not_ready_response(
                page, expected_detail, "旧库优先/页面", (str(target),)
            )
            chat_result = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
            self._assert_chat_not_ready(chat_result, expected_detail, "旧库优先/对话")

    async def test_ac1_not_configured_and_unreadable_error_classification_unchanged(self) -> None:
        missing_path = Path(self.tmp.name) / "does-not-exist-544.db"
        for label, value in (("empty", ""), ("nonexistent", str(missing_path))):
            with self.subTest(case=label), mock.patch.object(main, "KEYS_DB", value):
                self.use_account(self.root_id, "internal")
                page = await self.client.get("/api/organizations")
                self.assertEqual(page.status_code, 503, page.text)
                self.assertEqual(page.json(), {"error": "keys_store_not_configured"}, label)
                self.assertNotIn("identity_model_not_ready", page.text)
                chat_result = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
                self.assertIs(chat_result.get("ok"), False, chat_result)
                self.assertEqual(chat_result.get("error"), "管理面没有接身份库", chat_result)
                detail = await self.client.get("/api/organizations/org-a")
                self.assertEqual(detail.status_code, 503, detail.text)
                self.assertEqual(detail.json(), {"error": "keys_store_not_configured"}, label)

        corrupt = Path(self.tmp.name) / "keys-corrupt-544.db"
        corrupt.write_text("not a sqlite database", encoding="utf-8")
        with self.subTest(case="corrupt"), mock.patch.object(main, "KEYS_DB", str(corrupt)):
            self.use_account(self.root_id, "internal")
            page = await self.client.get("/api/organizations")
            self.assertEqual(page.status_code, 503, page.text)
            body = page.json()
            self.assertEqual(body.get("error"), "keys_unreadable", body)
            self.assertNotIn("identity_model_not_ready", page.text)
            self.assertNotIn(str(corrupt), page.text)
            self.assertNotIn("admin migrate --keys", page.text)
            self.assertNotIn(HASH_SENTINEL, page.text)
            self.assertNotIn(PLAINTEXT_SENTINEL, page.text)
            detail = await self.client.get("/api/organizations/org-a")
            self.assertEqual(detail.status_code, 503, detail.text)
            self.assertEqual(detail.json().get("error"), "keys_unreadable")
            keys = await self.client.get("/api/keys")
            self.assertEqual(keys.status_code, 503, keys.text)
            self.assertEqual(keys.json().get("error"), "keys_unreadable")
            chat_result = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
            self.assertIs(chat_result.get("ok"), False, chat_result)
            self.assertIn("身份库读不了", str(chat_result.get("error") or ""), chat_result)
            self.assertNotIn(str(corrupt), str(chat_result), "对话错误不得包含文件路径")

    async def test_ac1_usage_or_registry_unreadable_degrades_locally_not_page_failure(self) -> None:
        bad_usage = Path(self.tmp.name) / "usage-corrupt-local-544.db"
        bad_usage.write_text("not a sqlite database", encoding="utf-8")
        with self.subTest(case="usage_unreadable"), \
                mock.patch.object(main, "USAGE_DB", str(bad_usage)):
            self.use_account(self.root_id, "internal")
            page = await self.client.get("/api/organizations")
            self.assertEqual(page.status_code, 200, page.text)
            rows = {row["id"]: row for row in page.json()["organizations"]}
            self.assertEqual(set(rows), {"org-a", "org-b", "org-c", "org-off"})
            self.assertEqual(rows["org-a"]["usage"]["status"], "unavailable", rows["org-a"]["usage"])
            self.assertIsNone(rows["org-a"]["usage"].get("calls_30d"))
            self.assertEqual(rows["org-a"]["quota"]["status"], "unavailable", rows["org-a"]["quota"])
            self.assertEqual(rows["org-b"]["quota"]["status"], "unavailable", rows["org-b"]["quota"])
            self.assertEqual(rows["org-c"]["quota"]["status"], "not_configured", rows["org-c"]["quota"])
            self.assertEqual(rows["org-off"]["quota"]["status"], "not_configured", rows["org-off"]["quota"])
            chat_result = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
            self.assertTrue(chat_result.get("ok"), chat_result)
            chat_rows = {item["id"]: item for item in chat_result["organizations"]}
            self.assertEqual(chat_rows["org-a"]["usage"]["status"], "unavailable")
            self.assertEqual(chat_rows["org-a"]["quota"]["status"], "unavailable")
            self.assertEqual(chat_rows["org-c"]["quota"]["status"], "not_configured")
            detail = await self.client.get("/api/organizations/org-a")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()["usage"]["status"], "unavailable")
            self.assertIsNone(detail.json()["usage"].get("calls_30d"))
            self._assert_no_secret_material(page.text, allow_contact=True, label="用量不可读目录")

        bad_registry = Path(self.tmp.name) / "registry-corrupt-local-544.db"
        bad_registry.write_text("not a sqlite database", encoding="utf-8")
        with self.subTest(case="registry_unreadable"), \
                mock.patch.object(main, "REGISTRY_DB", str(bad_registry)):
            self.use_account(self.root_id, "internal")
            page = await self.client.get("/api/organizations")
            self.assertEqual(page.status_code, 200, page.text)
            rows = {row["id"]: row for row in page.json()["organizations"]}
            self.assertEqual(set(rows), {"org-a", "org-b", "org-c", "org-off"})
            for org_id in ("org-a", "org-b", "org-c", "org-off"):
                self.assertEqual(
                    rows[org_id]["quota"]["status"], "unavailable", (org_id, rows[org_id]["quota"])
                )
            self.assertEqual(rows["org-a"]["usage"]["status"], "ok", rows["org-a"]["usage"])
            self.assertEqual(
                rows["org-a"]["usage"]["calls_30d"], 106,
                "来源：PortalTestBase 固定用量种子近 30 天 org-a 调用合计；登记库不可读不阻断用量",
            )
            chat_result = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
            self.assertTrue(chat_result.get("ok"), chat_result)
            chat_rows = {item["id"]: item for item in chat_result["organizations"]}
            self.assertEqual(chat_rows["org-a"]["quota"]["status"], "unavailable")
            self.assertEqual(chat_rows["org-a"]["usage"]["status"], "ok")

    async def test_ac1_optional_columns_missing_read_normally_page_chat_detail_and_counts(self) -> None:
        mutations: list[tuple[str, str]] = (
            [("organizations", column) for column in ORG_OPTIONAL_COLUMNS]
            + [("virtual_keys", column) for column in VIRTUAL_KEY_OPTIONAL_COLUMNS]
        )
        for table, column in mutations:
            with self.subTest(table=table, column=column):
                target = self._copy_db(
                    f"optional-missing-{table}-{column}-544.db",
                    self._drop_column(table, column),
                )
                with mock.patch.object(main, "KEYS_DB", str(target)):
                    self.use_account(self.root_id, "internal")
                    page = await self.client.get("/api/organizations")
                    self.assertEqual(page.status_code, 200, (table, column, page.text))
                    rows = {row["id"]: row for row in page.json()["organizations"]}
                    self.assertEqual(set(rows), {"org-a", "org-b", "org-c", "org-off"}, (table, column))
                    if table == "organizations":
                        expected_page_keys = [key for key in PAGE_ROW_KEYS if key != column]
                    else:
                        expected_page_keys = list(PAGE_ROW_KEYS)
                    for org_id, row in rows.items():
                        self.assertEqual(list(row.keys()), expected_page_keys, (table, column, org_id))
                    if table == "organizations" and column not in ("models",):
                        for org_id, row in rows.items():
                            self.assertNotIn(column, row, (table, column, org_id))
                    if table == "organizations" and column in ("name", "cost_center", "contact_name",
                                                               "contact_email"):
                        self.assertNotIn(column, rows["org-a"], (table, column))
                    # 缺 blocked 视为未封禁、缺 expires_at 视为未设到期；计数继续按 #250 status=="active"
                    org_a_enabled = dict(FULL_ORG_COUNTS["org-a"])
                    if (table, column) == ("virtual_keys", "blocked"):
                        org_a_enabled["enabled"] = 4  # k-a-blocked 变为 active
                    elif (table, column) == ("virtual_keys", "expires_at"):
                        org_a_enabled["enabled"] = 5  # k-a-expired / k-a-expiry-invalid 变为 active
                    for org_id, expected in (
                        ("org-a", org_a_enabled), ("org-b", FULL_ORG_COUNTS["org-b"]),
                        ("org-c", FULL_ORG_COUNTS["org-c"]), ("org-off", FULL_ORG_COUNTS["org-off"]),
                    ):
                        row = rows[org_id]
                        self.assertEqual(
                            (row["key_count"], row["enabled_key_count"], row["team_count"], row["project_count"]),
                            (expected["keys"], expected["enabled"], expected["teams"], expected["projects"]),
                            (table, column, org_id),
                        )
                        self.assertEqual(row["subject_count"], self._member_counts(org_id)[0], (table, column, org_id))
                    self._assert_no_secret_material(page.text, allow_contact=True, label=f"可选列缺失/{table}.{column}")

                    # 对话目录：同样 200，字段/计数与页面一致
                    chat_result = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
                    self.assertTrue(chat_result.get("ok"), (table, column, chat_result))
                    items = {item["id"]: item for item in chat_result["organizations"]}
                    self.assertEqual(set(items), {"org-a", "org-b", "org-c", "org-off"}, (table, column))
                    expected_chat_keys = [
                        key for key in CHAT_ITEM_KEYS
                        if not (key == "cost_center" and (table, column) == ("organizations", "cost_center"))
                    ]
                    for org_id, item in items.items():
                        self.assertEqual(list(item.keys()), expected_chat_keys, (table, column, org_id))
                        page_row = rows[org_id]
                        self.assertEqual(item["keys"], page_row["key_count"], (table, column, org_id))
                        self.assertEqual(item["keys_enabled"], page_row["enabled_key_count"], (table, column, org_id))
                        self.assertEqual(item["subjects"], page_row["subject_count"], (table, column, org_id))
                        self.assertEqual(item["usage"], page_row["usage"], (table, column, org_id))
                        self.assertNotIn("contact_name", item, (table, column))
                        self.assertNotIn("contact_email", item, (table, column))
                        self.assertNotIn("models", item, (table, column))
                    if (table, column) == ("organizations", "name"):
                        for item in items.values():
                            self.assertIn("name", item)
                            self.assertIsNone(item["name"], "缺 organizations.name 时对话目录 name 仍为 null")
                    if (table, column) == ("organizations", "cost_center"):
                        for item in items.values():
                            self.assertNotIn("cost_center", item)
                    self._assert_no_secret_material(
                        str(chat_result), label=f"可选列缺失对话/{table}.{column}"
                    )

                    # 组织详情：200 且缺列不带对应键；缺 models 对话详情带 models_status
                    detail = await self.client.get("/api/organizations/org-a")
                    self.assertEqual(detail.status_code, 200, (table, column, detail.text))
                    organization = detail.json()["organization"]
                    if table == "organizations":
                        self.assertNotIn(column, organization, (table, column))
                    if table == "organizations" and column == "models":
                        chat_detail = self._chat_run(
                            "organization_detail", {"id": "org-a"}, "platform_admin", self.root_id
                        )
                        self.assertTrue(chat_detail.get("ok"), chat_detail)
                        chat_org = chat_detail["organization"]
                        self.assertNotIn("models", chat_org)
                        models_status = str(chat_org.get("models_status") or "")
                        self.assertIn("models", models_status)
                        self.assertIn("迁移", models_status)

                    # virtual_keys 缺可选列：/api/keys 与详情状态一致，不产出 blocked/expired/expiry_invalid
                    if table == "virtual_keys":
                        keys_resp = await self.client.get("/api/keys")
                        self.assertEqual(keys_resp.status_code, 200, (table, column, keys_resp.text))
                        key_rows = {row["id"]: row for row in keys_resp.json()["keys"]}
                        expected_status = {
                            ("blocked", "k-a-blocked"): "active",
                            ("blocked", "k-a-expired"): "expired",
                            ("blocked", "k-a-expiry-invalid"): "expiry_invalid",
                            ("expires_at", "k-a-blocked"): "blocked",
                            ("expires_at", "k-a-expired"): "active",
                            ("expires_at", "k-a-expiry-invalid"): "active",
                        }
                        for key_id, status in (
                            ("k-a-blocked", "blocked"),
                            ("k-a-expired", "expired"),
                            ("k-a-expiry-invalid", "expiry_invalid"),
                        ):
                            row = key_rows[key_id]
                            if column in ("blocked", "expires_at"):
                                self.assertNotIn(column, row, (table, column, key_id))
                            self.assertEqual(
                                row["status"],
                                expected_status.get((column, key_id), status),
                                (table, column, key_id),
                            )
                        if column == "blocked":
                            for row in key_rows.values():
                                self.assertNotEqual(row["status"], "blocked", (table, column, row["id"]))
                        if column == "expires_at":
                            for row in key_rows.values():
                                self.assertNotIn(
                                    row["status"], ("expired", "expiry_invalid"), (table, column, row["id"])
                                )
                        if column == "key_alias":
                            for row in key_rows.values():
                                self.assertNotIn("key_alias", row, (table, column, row["id"]))
                        if column == "metadata":
                            for row in key_rows.values():
                                self.assertNotIn("metadata", row, (table, column, row["id"]))
                        if column in ("default_project_id", "default_application_id", "default_tool_id"):
                            for row in key_rows.values():
                                self.assertIn(column, row, "#143 既有缺列兼容：默认归属键保留 null")
                                self.assertIsNone(row[column], (table, column, row["id"]))
                        detail_keys = {row["id"]: row for row in detail.json()["keys"]}
                        self.assertEqual(
                            detail_keys["k-a-blocked"]["status"],
                            key_rows["k-a-blocked"]["status"],
                            (table, column),
                        )
                        self.assertEqual(
                            detail_keys["k-a-expired"]["status"],
                            key_rows["k-a-expired"]["status"],
                            (table, column),
                        )
                        self.assertNotIn("key_alias", detail_keys["k-a-active"], (table, column))
                        self.assertNotIn("metadata", detail_keys["k-a-active"], (table, column))

    async def test_ac1_dialog_a2ui_error_card_uses_backend_detail(self) -> None:
        cases = (
            ("missing_agents", self._drop_table("agents"), ["agents"]),
            (
                "missing_vk_tenant",
                self._drop_column("virtual_keys", "tenant_id"),
                ["virtual_keys(新归属列)"],
            ),
            (
                "missing_org_kind",
                self._drop_column("organizations", "kind"),
                ["organizations"],
            ),
        )
        for name, mutate, missing in cases:
            with self.subTest(case=name):
                target = self._copy_db(f"old-a2ui-{name}-544.db", mutate)
                expected_detail = not_ready_detail(missing)
                with mock.patch.object(main, "KEYS_DB", str(target)):
                    result = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
                    self._assert_chat_not_ready(result, expected_detail, f"{name}/工具返回")
                    self._assert_a2ui_error_card(result, expected_detail, f"{name}/A2UI错误卡片")
                    # A2UI 错误卡片文本只来自后端结果，不渲染组织表格
                    blocks, _ = chat_a2ui.blocks_for_tool("list_organizations", result, "t544")
                    self.assertFalse(
                        any(block.get("component") == "Table" for block in blocks),
                        "旧库失败关闭不得渲染组织目录表格",
                    )

    # ── AC-2：合法库字段/计数/范围/权限/脱敏不变 ──────────────────────────────

    async def test_ac2_legal_db_internal_roles_fields_counts_usage_quota_page_chat_parity(self) -> None:
        roles = (
            ("platform_admin", self.root_id, "platform_admin"),
            ("ops", self.ops_id, "ops"),
            ("cost_admin", self.cost_id, "cost_admin"),
            ("internal_readonly", self.readonly_id, "internal_readonly"),
        )
        # 用量对照基准：/api/usage/aggregate?window_days=30&group_by=org（平台超管）
        self.use_account(self.root_id, "internal")
        agg = await self.client.get("/api/usage/aggregate?window_days=30&group_by=org&limit=200")
        self.assertEqual(agg.status_code, 200, agg.text)
        calls_by_org = {row["group"]["org"]: row["calls"] for row in agg.json()["rows"]}
        for label, account_id, role in roles:
            with self.subTest(role=label):
                self.use_account(account_id, "internal")
                page = await self.client.get("/api/organizations")
                self.assertEqual(page.status_code, 200, (label, page.text))
                self._assert_no_secret_material(page.text, allow_contact=True, label=f"{label}目录")
                for key_id in ("k-a-active", "k-b-active"):
                    self.assertNotIn(key_id, page.text, f"{label}: 目录不得出现密钥行")
                rows = {row["id"]: row for row in page.json()["organizations"]}
                self.assertEqual(set(rows), {"org-a", "org-b", "org-c", "org-off"}, label)
                for org_id, row in rows.items():
                    self.assertEqual(list(row.keys()), PAGE_ROW_KEYS, (label, org_id))
                    expected = FULL_ORG_COUNTS[org_id]
                    self.assertEqual(
                        (
                            row["key_count"], row["enabled_key_count"],
                            row["team_count"], row["project_count"],
                        ),
                        (expected["keys"], expected["enabled"], expected["teams"], expected["projects"]),
                        (label, org_id),
                    )
                    self.assertEqual(
                        row["subject_count"], self._member_counts(org_id)[0], (label, org_id)
                    )
                    self.assertEqual(row["usage"]["status"], "ok", (label, org_id))
                    self.assertEqual(
                        row["usage"]["calls_30d"], calls_by_org.get(org_id, 0), (label, org_id)
                    )
                    if org_id in ("org-a", "org-b"):
                        self.assertEqual(row["quota"]["status"], "ok", (label, org_id))
                        self.assertIsInstance(row["quota"].get("policy"), dict, (label, org_id))
                    else:
                        self.assertEqual(row["quota"]["status"], "not_configured", (label, org_id))
                        self.assertIsNone(row["quota"].get("policy"), (label, org_id))

                chat_result = self._chat_run("list_organizations", {}, role, account_id)
                self.assertTrue(chat_result.get("ok"), (label, chat_result))
                self.assertEqual(chat_result.get("total"), 4, label)
                self._assert_no_secret_material(
                    str(chat_result), label=f"{label}对话目录"
                )
                items = {item["id"]: item for item in chat_result["organizations"]}
                self.assertEqual(set(items), {"org-a", "org-b", "org-c", "org-off"}, label)
                for org_id, item in items.items():
                    self.assertEqual(list(item.keys()), CHAT_ITEM_KEYS, (label, org_id))
                    page_row = rows[org_id]
                    self.assertEqual(item["subjects"], page_row["subject_count"], (label, org_id))
                    self.assertEqual(
                        item["subjects_enabled"], self._member_counts(org_id)[1], (label, org_id)
                    )
                    self.assertEqual(item["keys"], page_row["key_count"], (label, org_id))
                    self.assertEqual(item["keys_enabled"], page_row["enabled_key_count"], (label, org_id))
                    self.assertEqual(item["team_count"], page_row["team_count"], (label, org_id))
                    self.assertEqual(item["project_count"], page_row["project_count"], (label, org_id))
                    self.assertEqual(item["usage"], page_row["usage"], (label, org_id))
                    self.assertEqual(item["quota"]["status"], page_row["quota"]["status"], (label, org_id))
                    if page_row["quota"]["status"] == "ok":
                        for field in ("period", "max_requests", "max_tokens", "max_amount_micros"):
                            self.assertEqual(
                                item["quota"]["policy"].get(field),
                                page_row["quota"]["policy"].get(field),
                                (label, org_id, field),
                            )
                    self.assertEqual(item["cost_center"], page_row["cost_center"], (label, org_id))

    async def test_ac2_bound_roles_and_unbound_empty_directory_scope_no_cross_org(self) -> None:
        # 绑定 org-a 管理员：只见 org-a，桶内计数为全部可见 org-a 密钥
        self.use_account(self.org_admin_a, "external")
        page = await self.client.get("/api/organizations")
        self.assertEqual(page.status_code, 200, page.text)
        self._assert_no_secret_material(page.text, allow_contact=True, label="org_admin_a目录")
        for hidden in ("org-b", "org-c", "org-off", "组织 B", "空组织"):
            self.assertNotIn(hidden, page.text, f"org_admin_a 不得出现 {hidden}")
        rows = {row["id"]: row for row in page.json()["organizations"]}
        self.assertEqual(set(rows), {"org-a"})
        row = rows["org-a"]
        self.assertEqual(list(row.keys()), PAGE_ROW_KEYS)
        self.assertEqual(
            (row["key_count"], row["enabled_key_count"], row["team_count"], row["project_count"]),
            (11, 3, 2, 2),
        )
        self.assertEqual(row["subject_count"], self._member_counts("org-a")[0])
        self.assertEqual(row["usage"]["status"], "ok")
        self.assertEqual(row["quota"]["status"], "ok")

        chat_direct = self._chat_dispatch("list_organizations", {}, self.org_admin_a, "org_admin")
        self.assertTrue(chat_direct.get("ok"), chat_direct)
        chat_items = {item["id"]: item for item in chat_direct["organizations"]}
        self.assertEqual(set(chat_items), {"org-a"})
        self.assertEqual(chat_items["org-a"]["keys"], 11)
        self.assertEqual(chat_items["org-a"]["keys_enabled"], 3)
        denied = self._chat_run("list_organizations", {}, "org_admin", self.org_admin_a)
        self.assertFalse(denied.get("ok"), "绑定角色无 chat.use 入口，真实对话调用被拒")
        info = await self.client.get("/api/chat/info")
        self.assertEqual(info.status_code, 403, info.text)
        self.assertEqual(info.json().get("action"), "chat.use")

        detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["summary"]["key_count"], 11)
        self.assertEqual(detail.json()["summary"]["enabled_key_count"], 3)
        cross = await self.client.get("/api/organizations/org-b")
        ghost = await self.client.get("/api/organizations/org-ghost-544")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(ghost.status_code, 404, ghost.text)
        self.assertEqual(cross.text, ghost.text, "跨组织与不存在组织同响应")
        self.assertEqual(cross.json(), {"error": "organization_not_found"})

        # 绑定 org-a 且加入 tm-a 的组织成员：团队项目范围只算 p-a 上的可见密钥
        self.use_account(self.org_member_a, "external")
        page_m = await self.client.get("/api/organizations")
        self.assertEqual(page_m.status_code, 200, page_m.text)
        mrows = {row["id"]: row for row in page_m.json()["organizations"]}
        self.assertEqual(set(mrows), {"org-a"})
        mrow = mrows["org-a"]
        self.assertEqual(list(mrow.keys()), PAGE_ROW_KEYS)
        self.assertEqual(
            (mrow["key_count"], mrow["enabled_key_count"], mrow["team_count"], mrow["project_count"]),
            (
                ORG_MEMBER_A_COUNTS["keys"], ORG_MEMBER_A_COUNTS["enabled"],
                ORG_MEMBER_A_COUNTS["teams"], ORG_MEMBER_A_COUNTS["projects"],
            ),
        )
        detail_m = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail_m.status_code, 200, detail_m.text)
        body_m = detail_m.json()
        self.assertEqual(body_m["summary"]["key_count"], ORG_MEMBER_A_COUNTS["keys"])
        self.assertEqual(body_m["summary"]["enabled_key_count"], ORG_MEMBER_A_COUNTS["enabled"])
        self.assertEqual({key["id"] for key in body_m["keys"]}, ORG_MEMBER_A_VISIBLE_KEY_IDS)
        self.assertNotIn("k-a-poff", detail_m.text)
        self.assertNotIn("k-a-cross", detail_m.text)
        self.assertNotIn("k-a-cross-agent", detail_m.text)
        self.assertNotIn("org-b", detail_m.text)
        self.assertNotIn("tm-b", detail_m.text)
        self.assertNotIn("p-b", detail_m.text)
        self._assert_no_secret_material(detail_m.text, allow_contact=True, label="org_member_a详情")
        chat_m = self._chat_dispatch("list_organizations", {}, self.org_member_a, "org_member")
        self.assertTrue(chat_m.get("ok"), chat_m)
        self.assertEqual(chat_m["organizations"][0]["keys"], ORG_MEMBER_A_COUNTS["keys"])
        self.assertEqual(chat_m["organizations"][0]["keys_enabled"], ORG_MEMBER_A_COUNTS["enabled"])

        # 内部成员绑定 org-a：无团队限制，看全部 org-a
        self.use_account(self.internal_member_a, "internal")
        page_im = await self.client.get("/api/organizations")
        self.assertEqual(page_im.status_code, 200, page_im.text)
        imrows = {row["id"]: row for row in page_im.json()["organizations"]}
        self.assertEqual(set(imrows), {"org-a"})
        self.assertEqual(
            (imrows["org-a"]["key_count"], imrows["org-a"]["enabled_key_count"]), (11, 3)
        )

        # 绑定 org-b 管理员：只见 org-b
        self.use_account(self.org_admin_b, "external")
        page_b = await self.client.get("/api/organizations")
        self.assertEqual(page_b.status_code, 200, page_b.text)
        brows = {row["id"]: row for row in page_b.json()["organizations"]}
        self.assertEqual(set(brows), {"org-b"})
        self.assertEqual(
            (brows["org-b"]["key_count"], brows["org-b"]["enabled_key_count"]),
            (ORG_B_ADMIN_COUNTS["keys"], ORG_B_ADMIN_COUNTS["enabled"]),
        )
        detail_b = await self.client.get("/api/organizations/org-b")
        self.assertEqual(detail_b.status_code, 200, detail_b.text)
        self.assertEqual((await self.client.get("/api/organizations/org-a")).status_code, 404)

        # 无绑定 / 绑定失效 / 所属组织停用 / 绑定角色无可见组织：合法库正常空目录，详情同未找到
        for label, account_id, kind, role in (
            ("unbound", self.unbound_ext, "external", None),
            ("invalid_bind", self.invalid_bind, "external", "org_admin"),
            ("org_off_admin", self.org_off_admin, "external", None),
            ("org_admin_nobind", self.org_admin_nobind, "external", "org_admin"),
            ("internal_member_nobind", self.internal_member_nobind, "internal", "internal_member"),
        ):
            with self.subTest(role=label):
                self.use_account(account_id, kind)
                empty_page = await self.client.get("/api/organizations")
                self.assertEqual(empty_page.status_code, 200, (label, empty_page.text))
                self.assertEqual(empty_page.json()["organizations"], [], label)
                self.assertNotIn("org-a", empty_page.text, label)
                self._assert_no_secret_material(
                    empty_page.text, allow_contact=True, label=f"{label}空目录"
                )
                direct = self._chat_dispatch("list_organizations", {}, account_id, role)
                self.assertTrue(direct.get("ok"), (label, direct))
                self.assertEqual(direct.get("organizations"), [], label)
                self.assertEqual(direct.get("total"), 0, label)
                not_found = await self.client.get("/api/organizations/org-a")
                ghost = await self.client.get("/api/organizations/org-ghost-544")
                self.assertEqual(not_found.status_code, 404, (label, not_found.text))
                self.assertEqual(ghost.status_code, 404, label)
                self.assertEqual(not_found.text, ghost.text, label)
                self.assertEqual(not_found.json(), {"error": "organization_not_found"}, label)

    async def test_ac2_permissions_401_403_and_no_secret_or_key_rows(self) -> None:
        # 401 未登录
        with mock.patch.object(main, "_session", return_value=None):
            for path in ("/api/organizations", "/api/organizations/org-a"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 401, (path, response.text))
                self.assertEqual(response.json(), {"error": "unauthenticated"}, path)
                self.assertNotIn("org-a", response.text)
        # 403 无 identity.read 读取权限（机器账号按令牌授权且未授权）
        self.use_account(self.machine_id, "internal")
        denied = await self.client.get("/api/organizations")
        self.assertEqual(denied.status_code, 403, denied.text)
        denied_body = denied.json()
        self.assertEqual(denied_body.get("error"), "forbidden", denied_body)
        self.assertEqual(denied_body.get("action"), "identity.read", denied_body)
        self.assertNotIn("organizations", denied_body)
        self.assertNotIn("org-a", denied.text)
        denied_detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(denied_detail.status_code, 403, denied_detail.text)
        self.assertNotIn("org-a", denied_detail.text)
        # 权限矩阵与对话入口不变
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("list_organizations"), "identity.read")
        self.assertEqual(perm.tool_action("list_organizations"), "identity.read")
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(perm.evaluate(role, "identity.read").allowed, role)
            self.assertTrue(perm.evaluate(role, "chat.use").allowed, role)
        for role in ("org_admin", "org_member", "internal_member"):
            self.assertTrue(perm.evaluate(role, "identity.read", bound=True).allowed, role)
            self.assertFalse(perm.evaluate(role, "identity.read", bound=False).allowed, role)
            self.assertFalse(perm.evaluate(role, "chat.use", bound=True).allowed, role)
        self.assertFalse(perm.evaluate("machine", "identity.read").allowed)

    async def test_ac2_visible_rows_cross_scope_attribution_masking_preserved(self) -> None:
        # 绑定 org-a 管理员：k-a-cross / k-a-cross-agent 可见但范围外团队/项目标识清空，
        # user_id / agent_id 保留，计数不变（#143/#482）。
        self.use_account(self.org_admin_a, "external")
        directory = await self.client.get("/api/organizations")
        self.assertEqual(directory.status_code, 200, directory.text)
        directory_row = {row["id"]: row for row in directory.json()["organizations"]}["org-a"]
        self.assertEqual((directory_row["key_count"], directory_row["enabled_key_count"]), (11, 3))

        detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertEqual(body["summary"]["key_count"], 11)
        self.assertEqual(body["summary"]["enabled_key_count"], 3)
        self.assertEqual(body["summary"]["key_count"], len(body["keys"]))
        self.assertEqual({row["id"] for row in body["keys"]}, ORG_A_KEY_IDS)
        keys = {row["id"]: row for row in body["keys"]}
        self.assertIsNone(keys["k-a-cross"]["team_id"], "范围外团队标识清空")
        self.assertIsNone(keys["k-a-cross"]["project_id"], "范围外项目标识清空")
        self.assertEqual(keys["k-a-cross"]["user_id"], "sub-a", "user_id 保留")
        self.assertIsNone(keys["k-a-cross"]["agent_id"])
        self.assertIsNone(keys["k-a-cross-agent"]["team_id"])
        self.assertIsNone(keys["k-a-cross-agent"]["project_id"])
        self.assertEqual(keys["k-a-cross-agent"]["agent_id"], "ag-a", "agent_id 保留")
        self.assertIsNone(keys["k-a-cross-agent"]["user_id"])
        self.assertEqual(keys["k-a-active"]["team_id"], "tm-a", "范围内团队标识保留")
        self.assertEqual(keys["k-a-active"]["project_id"], "p-a", "范围内项目标识保留")
        for hidden in ("tm-b", "p-b", "org-b", "sub-b"):
            self.assertNotIn(hidden, detail.text, f"org_admin_a 详情不得出现跨范围标识 {hidden}")
        self._assert_no_secret_material(detail.text, allow_contact=True, label="org_admin_a详情脱敏")

        # 页面密钥列表与密钥详情同源脱敏，计数不变
        keys_list = await self.client.get("/api/keys")
        self.assertEqual(keys_list.status_code, 200, keys_list.text)
        list_rows = {row["id"]: row for row in keys_list.json()["keys"]}
        self.assertEqual(set(list_rows), ORG_A_KEY_IDS)
        self.assertIsNone(list_rows["k-a-cross"]["team_id"])
        self.assertIsNone(list_rows["k-a-cross"]["project_id"])
        self.assertEqual(list_rows["k-a-cross"]["user_id"], "sub-a")
        self.assertIsNone(list_rows["k-a-cross-agent"]["team_id"])
        self.assertEqual(list_rows["k-a-cross-agent"]["agent_id"], "ag-a")
        self.assertNotIn("tm-b", keys_list.text)
        self.assertNotIn("p-b", keys_list.text)
        key_detail = await self.client.get("/api/keys/k-a-cross")
        self.assertEqual(key_detail.status_code, 200, key_detail.text)
        kd = key_detail.json()["key"]
        self.assertIsNone(kd.get("team_id"))
        self.assertIsNone(kd.get("project_id"))
        self.assertEqual(kd.get("user_id"), "sub-a")
        self.assertNotIn("tm-b", key_detail.text)
        self.assertNotIn("p-b", key_detail.text)

        # 平台超管保持原始展示（不改受限规则）
        self.use_account(self.root_id, "internal")
        root_detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(root_detail.status_code, 200, root_detail.text)
        root_keys = {row["id"]: row for row in root_detail.json()["keys"]}
        self.assertEqual(root_keys["k-a-cross"]["team_id"], "tm-b")
        self.assertEqual(root_keys["k-a-cross"]["project_id"], "p-b")
        self.assertEqual(root_keys["k-a-cross"]["user_id"], "sub-a")
        self.assertEqual(root_keys["k-a-cross-agent"]["team_id"], "tm-b")
        self.assertEqual(root_keys["k-a-cross-agent"]["project_id"], "p-b")
        self.assertEqual(root_keys["k-a-cross-agent"]["agent_id"], "ag-a")
        self.assertEqual({row["id"] for row in root_detail.json()["keys"]}, ORG_A_KEY_IDS)


if __name__ == "__main__":
    unittest.main()
