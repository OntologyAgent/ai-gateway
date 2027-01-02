"""议题 #101：绑定范围内签发并管理密钥（测试方案 docs/test/101-绑定范围内签发并管理密钥.md）。

只写测试与夹具，不改实现；密钥哈希/前缀/备注与明文均为明显哨兵（SENTINEL-* / APPLY_SECRET），
不写真实口令或令牌。临时库由 PortalTestBase 的 TemporaryDirectory 创建并在收尾清理；到期时间一律
在用例内相对当前 UTC 生成，不写死绝对日期。

覆盖（先失败）：
- AC-1：组织管理员在本组织团队/个人（用户 + 所属组织）/Agent/项目签发成功（预览 → 二次验证 → 应用 →
  一次性明文只在首次成功出现、落库启用中、审计无敏感）；对本组织密钥改备注/别名/可用模型/到期、
  封禁/解封（启用中）、吊销、删除、轮换成功并留审计；跨组织签发与写操作被拒可读原因、零变化、无明文；
  Q2 用户/项目目标固定文案、不泄露存在性、范围内停用交网关可读原因、平台超管路径不变；团队/显式组织
  沿用既有同文案、错误码/状态码/响应字段不变；组织角色无 ChatUI 入口（接口 403）。
- AC-2：组织来源团队管理员仅在本团队签发团队成员/服务账号密钥并管理本团队密钥各动作；向其他团队、
  个人/Agent 签发与非管理团队密钥写操作被拒零变化；停用成员关系、降级管理员、停用团队后立即失效、
  零变化且免重载（既有能力回归 + 变异验证）。
- AC-3：无绑定、只读、无写权限、非管理团队成员直接提交写接口被拒零变化不绕过绑定范围；平台超管全量
  对照；Q7 读取裁剪与可见行归属标识脱敏回归（列表/详情/嵌套与计数/跨范围 404 同提示/超管原始展示/
  配额、审计、认证事件、被拒请求、用量事件与详情时间线）；Q6 前端收紧见
  tests/frontend/scopedKeyIssuance101.test.mjs。
- AC-4：非法组合（不存在/已停用/归属不一致/跨组织项目/缺失成员关系）预览被拒、零落库、无明文、
  不写计划表、不签发 change_token、整单原子；Q3 旧身份库绑定角色写前 503 identity_model_not_ready
  与迁移提示（detail 同读接口与 user 写前拒绝）、不自动迁移、无明文；平台超管既有网关报告路径不变。
"""

from __future__ import annotations

import copy
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.backend.portal_fixture import PASSWORD, PortalTestBase

APPLY_SECRET = "agw-101-plaintext-sentinel-do-not-leak-" + "s" * 24
HASH_SENTINEL = "SENTINEL-HASH-101-"
PREFIX_SENTINEL = "SENTINEL-PREFIX-101-"
NOTE_SENTINEL = "SENTINEL-NOTE-101-"

FIXED_USER_TEAM_MSG = "用户不存在或不属于所选团队。"
FIXED_USER_ORG_MSG = "用户不存在或不属于所选组织。"
FIXED_PROJECT_TEAM_MSG = "项目不存在或不属于所选团队。"
OLD_DB_GATEWAY_MSG = "身份库缺少新身份模型表或新归属列，先运行 admin migrate --keys <path> 补齐"

KEY_VIEW_COLUMNS = (
    "id", "tenant_id", "enabled", "default_project_id", "default_application_id",
    "default_tool_id", "expires_at", "created_at", "note", "allowed_models", "blocked",
    "key_alias", "user_id", "organization_id", "team_id", "project_id", "agent_id",
    "is_service_account",
)


def _utc_offset(seconds: int = 0) -> str:
    """相对当前 UTC 的 RFC3339 秒级时间戳（不在模块加载期取时钟）。"""
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _future_iso(days: int = 30) -> str:
    return _utc_offset(days * 86400)


class _CaptureLogger:
    """收集日志调用参数，用于断言明文不落日志。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def _record(self, message, *args, **_kwargs) -> None:
        try:
            self.lines.append(str(message) % args if args else str(message))
        except Exception:  # noqa: BLE001
            self.lines.append(str(message) + " " + repr(args))

    def info(self, message, *args, **kwargs) -> None:
        self._record(message, *args, **kwargs)

    def warning(self, message, *args, **kwargs) -> None:
        self._record(message, *args, **kwargs)

    def exception(self, message, *args, **kwargs) -> None:
        self._record(message, *args, **kwargs)


class ScopedKeyIssuance101Tests(PortalTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.plans: dict = {}
        self.admin_calls: list[dict] = []
        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None, "endpoint_count": 1}
        )
        self.record_reload = mock.AsyncMock()
        self.plan_errors: list[str] = []
        self.apply_errors: list[str] = []
        self.create_counter = 0

        self.extra_patches = [
            mock.patch.object(self.main_module(), "_run_admin", side_effect=self._fake_run_admin),
            mock.patch.object(self.main_module(), "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(self.main_module(), "_record_reload", new=self.record_reload),
            mock.patch.object(self.main_module(), "_plans", self.plans),
            mock.patch.object(self.main_module(), "_gateway_sees_expiry", new=mock.AsyncMock(return_value=True)),
        ]
        for patcher in self.extra_patches:
            patcher.start()

        self._seed_world()
        self._seed_accounts()
        self.keys_partial = self._old_identity_db()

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

    def _keys_exec(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _membership(self, user_id: str, org_id: str, role: str, enabled: int = 1) -> None:
        self._keys_exec(
            "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?,?,?,?)",
            (user_id, org_id, role, enabled),
        )

    def _team_member(self, team_id: str, user_id: str, role: str, enabled: int = 1) -> None:
        self._keys_exec(
            "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            (team_id, user_id, role, enabled),
        )

    @staticmethod
    def _insert_key_row(conn: sqlite3.Connection, **fields) -> None:
        values = {
            "id": None,
            "tenant_id": "t1",
            "key_hash": None,
            "enabled": 1,
            "default_project_id": None,
            "default_application_id": None,
            "default_tool_id": None,
            "expires_at": None,
            "key_prefix": None,
            "created_at": None,
            "note": None,
            "allowed_models": None,
            "blocked": 0,
            "key_alias": None,
            "user_id": None,
            "organization_id": None,
            "team_id": None,
            "project_id": None,
            "agent_id": None,
            "is_service_account": 0,
            "metadata": None,
        }
        values.update(fields)
        key_id = str(values["id"])
        if values["key_hash"] is None:
            values["key_hash"] = HASH_SENTINEL + key_id
        if values["key_prefix"] is None:
            values["key_prefix"] = PREFIX_SENTINEL + key_id
        if values["note"] is None:
            values["note"] = NOTE_SENTINEL + key_id
        columns = ",".join(values)
        placeholders = ",".join("?" for _ in values)
        conn.execute(f"INSERT INTO virtual_keys ({columns}) VALUES ({placeholders})", tuple(values.values()))

    def _seed_world(self) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            conn.executescript(
                """
                DROP TABLE IF EXISTS virtual_keys;
                DROP TABLE IF EXISTS dictionary_entries;
                DROP TABLE IF EXISTS agents;
                DROP TABLE IF EXISTS projects;
                DROP TABLE IF EXISTS team_memberships;
                DROP TABLE IF EXISTS teams;
                DROP TABLE IF EXISTS organization_memberships;
                DROP TABLE IF EXISTS users;
                DROP TABLE IF EXISTS organizations;
                CREATE TABLE organizations (
                    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
                    name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, models TEXT
                );
                CREATE TABLE users (
                    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT,
                    display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL
                );
                CREATE TABLE organization_memberships (
                    user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL,
                    PRIMARY KEY (user_id, organization_id)
                );
                CREATE TABLE teams (
                    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
                    team_alias TEXT, description TEXT, models TEXT, enabled INTEGER NOT NULL
                );
                CREATE TABLE team_memberships (
                    team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL,
                    PRIMARY KEY (team_id, user_id)
                );
                CREATE TABLE projects (
                    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
                    name TEXT, description TEXT, models TEXT, enabled INTEGER NOT NULL
                );
                CREATE TABLE agents (
                    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL,
                    kill_switch INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE dictionary_entries (
                    kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT,
                    enabled INTEGER NOT NULL, PRIMARY KEY (kind, id)
                );
                CREATE TABLE virtual_keys (
                    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
                    enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT,
                    default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT,
                    allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
                    user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
                    is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
                );
                """
            )
            conn.executemany(
                "INSERT INTO organizations VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    ("org-a", "t1", "internal", 1, "研发部", "CC-101-A", "联系人 A", "a-101@example.invalid", '["m-alpha"]'),
                    ("org-b", "t1", "external", 1, "外部组织", "CC-101-B", None, None, None),
                    ("org-off", "t1", "internal", 0, "已停用组织", "", None, None, None),
                ],
            )
            conn.executemany(
                "INSERT INTO users VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("u-a", "t1", "internal", "alice101", "Alice", "Alice", 1, "active"),
                    ("u-a2", "t1", "internal", "erin101", "Erin", "Erin", 1, "active"),
                    ("u-a-notm", "t1", "internal", "notteam101", "NotTeam", "NotTeam", 1, "active"),
                    ("u-a-od", "t1", "internal", "orgdisabled101", "OrgDisabled", "OrgDisabled", 1, "active"),
                    ("u-a-tmoff", "t1", "internal", "teamdisabled101", "TeamDisabled", "TeamDisabled", 1, "active"),
                    ("u-off", "t1", "internal", "off101", "OffUser", "OffUser", 0, "disabled"),
                    ("u-b", "t1", "internal", "bob101", "Bob", "Bob", 1, "active"),
                    ("u-mixed", "t1", "internal", "mixed101", "Mixed", "Mixed", 1, "active"),
                    ("u-offorg", "t1", "internal", "offorg101", "OffOrg", "OffOrg", 1, "active"),
                ],
            )
            conn.executemany(
                "INSERT INTO organization_memberships VALUES (?,?,?,?)",
                [
                    ("u-a", "org-a", "org_member", 1),
                    ("u-a2", "org-a", "org_member", 1),
                    ("u-a-notm", "org-a", "org_member", 1),
                    ("u-a-od", "org-a", "org_member", 0),
                    ("u-a-tmoff", "org-a", "org_member", 1),
                    ("u-off", "org-a", "org_member", 1),
                    ("u-b", "org-b", "org_member", 1),
                    ("u-mixed", "org-a", "org_member", 1),
                    ("u-mixed", "org-b", "org_member", 1),
                    ("u-offorg", "org-off", "org_member", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO teams VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("tm-a", "t1", "org-a", "团队 A", "team-a", "研发团队", None, 1),
                    ("tm-a2", "t1", "org-a", "团队 A2", "team-a2", None, None, 1),
                    ("tm-a-off", "t1", "org-a", "停用团队", "team-a-off", None, None, 0),
                    ("tm-b", "t1", "org-b", "团队 B", "team-b", None, None, 1),
                ],
            )
            conn.executemany(
                "INSERT INTO team_memberships VALUES (?,?,?,?)",
                [
                    ("tm-a", "u-a", "user", 1),
                    ("tm-a", "u-a-tmoff", "user", 0),
                    ("tm-a2", "u-a2", "user", 1),
                    ("tm-b", "u-b", "user", 1),
                    ("tm-b", "u-mixed", "user", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO projects VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("p-a", "t1", "tm-a", "proj-a", "项目 A", None, None, 1),
                    ("p-a-off", "t1", "tm-a", "proj-a-off", "停用项目", None, None, 0),
                    ("p-a2", "t1", "tm-a2", "proj-a2", "项目 A2", None, None, 1),
                    ("p-b", "t1", "tm-b", "proj-b", "项目 B", None, None, 1),
                ],
            )
            conn.executemany(
                "INSERT INTO agents VALUES (?,?,?,?,?)",
                [
                    ("a-a", "t1", "Agent A", 1, 0),
                    ("a-off", "t1", "停用 Agent", 0, 0),
                    ("a-kill", "t1", "隔离 Agent", 1, 1),
                ],
            )
            conn.executemany(
                "INSERT INTO dictionary_entries VALUES (?,?,?,?,?)",
                [
                    ("application", "app-a", "t1", "应用 A", 1),
                    ("tool", "tool-a", "t1", "工具 A", 1),
                ],
            )
            keys = [
                # id, user_id, org_id, team_id, project_id, agent_id, is_sa, enabled, blocked, default_project
                ("k-a-member", "u-a", "org-a", "tm-a", "p-a", None, 0, 1, 0, None),
                ("k-a-personal", "u-a", "org-a", None, None, None, 0, 1, 0, None),
                ("k-a-agent", None, "org-a", None, None, "a-a", 0, 1, 0, None),
                ("k-a-manage1", "u-a", "org-a", "tm-a", None, None, 0, 1, 0, None),
                ("k-a-manage2", "u-a", "org-a", None, None, None, 0, 1, 0, None),
                ("k-a-manage3", "u-a", "org-a", None, None, None, 0, 1, 0, None),
                ("k-a-manage4", "u-a", "org-a", None, None, None, 0, 1, 0, None),
                ("k-a-manage5", "u-a", "org-a", "tm-a", "p-a", None, 0, 1, 0, None),
                ("k-ta-1", "u-a", "org-a", "tm-a", None, None, 0, 1, 0, None),
                ("k-ta-2", None, "org-a", "tm-a", None, None, 1, 1, 0, None),
                ("k-ta-3", "u-a", "org-a", "tm-a", None, None, 0, 1, 0, None),
                ("k-ta-4", None, "org-a", "tm-a", None, None, 1, 1, 0, None),
                ("k-ta-5", "u-a", "org-a", "tm-a", "p-a", None, 0, 1, 0, None),
                ("k-b-member", "u-b", "org-b", "tm-b", "p-b", None, 0, 1, 0, None),
                ("k-b-personal", "u-b", "org-b", None, None, None, 0, 1, 0, None),
                ("k-a2-member", "u-a2", "org-a", "tm-a2", "p-a2", None, 0, 1, 0, None),
                # 读取裁剪：可见行但团队/项目标识指向范围外
                ("k-a-cross-team", "u-a", "org-a", "tm-b", "p-a", None, 0, 1, 0, None),
                ("k-a-cross-proj", "u-a", "org-a", "tm-a", "p-b", None, 0, 1, 0, "p-b"),
                ("k-a-team-cross", None, "org-a", "tm-b", "p-a", None, 0, 1, 0, None),
            ]
            for index, (kid, uid, org, team, project, agent, sa, enabled, blocked, default_project) in enumerate(keys):
                self._insert_key_row(
                    conn,
                    id=kid,
                    user_id=uid,
                    organization_id=org,
                    team_id=team,
                    project_id=project,
                    agent_id=agent,
                    is_service_account=sa,
                    enabled=enabled,
                    blocked=blocked,
                    default_project_id=default_project,
                    created_at=_utc_offset(-(86400 + index * 60)),
                    allowed_models="[]",
                )
            conn.commit()
        finally:
            conn.close()

        # 登记库：admin_changes、配额与时间线夹具。
        conn = sqlite3.connect(self.registry)
        try:
            conn.execute("DROP TABLE IF EXISTS admin_changes")
            conn.execute(
                "CREATE TABLE admin_changes ("
                "change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, source_ip TEXT NOT NULL DEFAULT '', "
                "reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]', "
                "category TEXT NOT NULL DEFAULT 'config', scope TEXT, detail TEXT NOT NULL DEFAULT '', "
                "changes_json TEXT NOT NULL DEFAULT '[]')"
            )
            conn.execute("DELETE FROM quota_policies")
            for kind, scope_id in (
                ("org", "org-a"), ("org", "org-b"), ("team", "tm-a"), ("team", "tm-b"),
                ("team", "tm-a2"), ("project", "p-a"), ("project", "p-b"), ("project", "p-a2"),
                ("key", "k-a-member"), ("key", "k-b-member"),
            ):
                conn.execute(
                    "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_requests, "
                    "limit_mode, overage_action, reason, updated_by, updated_at) "
                    "VALUES (?,'%s','month',NULL,10,'soft','alert','测试配额','root','2027-01-01T00:00:00Z')" % scope_id,
                    (kind,),
                )
            for cid, offset, scope, category, changes in (
                ("c-101-a", 9000, "org-a", "key", [{"op": "key.set_note", "id": "k-a-member"}]),
                ("c-101-b", 8000, "org-b", "key", [{"op": "key.set_note", "id": "k-b-member"}]),
                ("c-101-ab", 7000, "org-a,org-b", "key", [{"op": "key.set_note", "id": "k-a-member"}]),
                ("c-101-team", 6000, "", "permission", [{"op": "team.disable", "id": "tm-a"}]),
                ("c-101-key-cross", 5500, "org-b", "key", [{"op": "key.set_note", "id": "k-a-member"}]),
                ("c-101-user-a", 5000, "org-a", "permission", [{"op": "org.member.upsert", "id": "u-a@org-a"}]),
                ("c-101-user-b", 4000, "org-b", "permission", [{"op": "org.member.upsert", "id": "u-b@org-b"}]),
            ):
                conn.execute(
                    "INSERT INTO admin_changes (change_id, ts, actor, reason, result, ops_json, category, scope, detail, changes_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        cid,
                        _utc_offset(-offset),
                        "root",
                        "测试 101",
                        "applied",
                        json.dumps(changes, ensure_ascii=False),
                        category,
                        scope,
                        "",
                        json.dumps(changes, ensure_ascii=False),
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        # 管理库：认证事件。
        conn = sqlite3.connect(self.admin)
        try:
            conn.execute("DELETE FROM admin_auth_events")
            for offset, actor in ((3000, "u-a"), (2500, "u-b")):
                conn.execute(
                    "INSERT INTO admin_auth_events (ts, event, actor_id, target_account_id, method, result, detail) "
                    "VALUES (?, 'login_success', ?, ?, 'password', 'success', NULL)",
                    (_utc_offset(-offset), actor, actor),
                )
            conn.commit()
        finally:
            conn.close()

        # 用量库：当日日汇总、用量事件与被拒请求。
        today = _utc_offset(0)[:10]
        conn = sqlite3.connect(self.usage)
        try:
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
                (today, "org-a", "internal", "p-a", "", "k-a-member", "m-alpha", "p-a", "e-alpha-chat",
                 200, 5, 0, 0, 50, 20, 0, 0, today + "T08:00:00Z"),
            )
            conn.execute(
                "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (today, "org-b", "external", "p-b", "", "k-b-member", "m-gamma", "p-b", "e-gamma",
                 200, 7, 0, 0, 70, 30, 0, 0, today + "T09:00:00Z"),
            )
            for rid, offset, org, team, project, key in (
                ("req-101-a", 7000, "org-a", "tm-a", "p-a", "k-a-member"),
                ("req-101-b", 6500, "org-b", "tm-b", "p-b", "k-b-member"),
            ):
                conn.execute(
                    "INSERT INTO usage_events (request_id, ts, user_id, team_id, org_id, virtual_key_id, project_id, "
                    "model, status_code, tokens_in, tokens_out) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, _utc_offset(-offset), "u-a" if org == "org-a" else "u-b", team, org, key, project,
                     "m-alpha", 200, 5, 2),
                )
            conn.execute(
                "INSERT INTO rejected_requests (ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail, organization_id) "
                "VALUES (?, 'rej-101-a', '/v1/chat/completions', 401, 'unknown_key', 'agw-a', '127.0.0.1', 'c-a', '{}', 'org-a')",
                (_utc_offset(-7000),),
            )
            conn.execute(
                "INSERT INTO rejected_requests (ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail, organization_id) "
                "VALUES (?, 'rej-101-b', '/v1/chat/completions', 429, 'quota_exceeded', 'agw-b', '127.0.0.1', 'c-b', '{}', 'org-b')",
                (_utc_offset(-6500),),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_accounts(self) -> None:
        self.ops_id = self.create_internal_account("ops101", "ops")
        self.cost_id = self.create_internal_account("cost101", "cost_admin")
        self.readonly_id = self.create_internal_account("readonly101", "internal_readonly")
        self.intmember_id = self.create_internal_account("intmember101", "internal_member")
        self._membership(self.intmember_id, "org-a", "org_member")

        self.admin_a = self._external("admina101")
        self.admin_b = self._external("adminb101")
        self.teamlead = self._external("teamlead101")
        self.member_a = self._external("membera101")
        self.no_binding_admin = self._external("nobindadmin101")
        self.mixed_admin = self._external("mixedadmin101")
        self.perm.set_role(self.no_binding_admin, "org_admin", updated_by="test")

        self._membership(self.admin_a, "org-a", "org_admin")
        self._membership(self.admin_b, "org-b", "org_admin")
        self._membership(self.teamlead, "org-a", "org_member")
        self._team_member("tm-a", self.teamlead, "admin")
        self._membership(self.member_a, "org-a", "org_member")
        self._membership(self.mixed_admin, "org-a", "org_admin")
        self._membership(self.mixed_admin, "org-b", "org_member")
        self._team_member("tm-b", self.mixed_admin, "admin")

    def _old_identity_db(self):
        """绑定可推导（组织/成员关系表在）但缺新身份模型表与归属列的老库。"""
        path = Path(self.tmp.name) / "keys-partial-old.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE organization_memberships (
                user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER,
                PRIMARY KEY (user_id, organization_id)
            );
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER);
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发部');
            INSERT INTO virtual_keys VALUES ('k-old','t1','SENTINEL-HASH-101-old',1);
            """
        )
        conn.execute(
            "INSERT INTO organization_memberships VALUES (?, 'org-a', 'org_admin', 1)",
            (self.admin_a,),
        )
        conn.commit()
        conn.close()
        return path

    # ── 网关变更桩（按网关 admin apply 契约只动临时库，不加哈希/前缀/明文进审计）──────

    @staticmethod
    def _key_view(conn: sqlite3.Connection, key_id: str) -> dict | None:
        row = conn.execute(
            "SELECT " + ",".join(KEY_VIEW_COLUMNS) + " FROM virtual_keys WHERE id = ?", (key_id,)
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        for field in ("enabled", "blocked", "is_service_account"):
            data[field] = bool(data[field])
        return data

    def _old_db_gateway_error(self, conn: sqlite3.Connection) -> str | None:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"users", "organization_memberships", "teams", "team_memberships", "projects", "agents"}
        if not required.issubset(tables):
            return OLD_DB_GATEWAY_MSG
        cols = {row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)")}
        needed = {"user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account"}
        if not needed.issubset(cols):
            return OLD_DB_GATEWAY_MSG
        return None

    def _validate_create(self, conn: sqlite3.Connection, op: dict) -> list[str]:
        errors: list[str] = []
        is_sa = bool(op.get("service_account"))
        user_id = str(op.get("user_id") or "")
        team_id = str(op.get("team_id") or "")
        agent_id = str(op.get("agent_id") or "")
        organization_id = str(op.get("organization_id") or "")
        project_id = str(op.get("project_id") or "")
        if is_sa and (user_id or not team_id):
            errors.append("服务账号密钥必须指定 team_id，且 user_id 必须为空")
        if is_sa and agent_id:
            errors.append("服务账号密钥不能同时指定 agent_id")
        if not (user_id or team_id or agent_id):
            errors.append("新模型密钥至少要有 user_id / team_id / agent_id 之一（组织不是所有者）")
        if user_id:
            user = conn.execute("SELECT enabled, status FROM users WHERE id = ?", (user_id,)).fetchone()
            if user is None:
                errors.append(f"用户不存在：{user_id}")
            elif not bool(user["enabled"]) or user["status"] == "disabled":
                errors.append(f"用户已停用，不能给它签发密钥：{user_id}")
        team_org = None
        if team_id:
            team = conn.execute(
                "SELECT organization_id, enabled, tenant_id FROM teams WHERE id = ?", (team_id,)
            ).fetchone()
            if team is None:
                errors.append(f"团队不存在：{team_id}")
            else:
                team_org = team["organization_id"]
                if not bool(team["enabled"]):
                    errors.append(f"团队已停用，不能签发密钥：{team_id}")
        if project_id:
            if not team_id:
                errors.append("密钥指定了项目时必须有 team_id（项目必须与密钥同团队）")
            else:
                project = conn.execute(
                    "SELECT team_id, enabled FROM projects WHERE id = ?", (project_id,)
                ).fetchone()
                if project is None:
                    errors.append(f"项目不存在：{project_id}")
                else:
                    if not bool(project["enabled"]):
                        errors.append(f"项目已停用，不能签发密钥：{project_id}")
                    if project["team_id"] != team_id:
                        errors.append(
                            f"项目 {project_id} 属于团队 {project['team_id']}，与密钥团队 {team_id} 不一致"
                        )
        if agent_id:
            agent = conn.execute(
                "SELECT enabled, kill_switch FROM agents WHERE id = ?", (agent_id,)
            ).fetchone()
            if agent is None:
                errors.append(f"Agent 不存在：{agent_id}")
            elif not bool(agent["enabled"]) or bool(agent["kill_switch"]):
                errors.append(f"Agent 已停用或被隔离，不能签发密钥：{agent_id}")
        if organization_id and team_org and organization_id != team_org:
            errors.append(f"密钥显式组织 {organization_id} 与团队所属组织 {team_org} 冲突")
        effective_org = organization_id or team_org
        if effective_org:
            org = conn.execute("SELECT enabled FROM organizations WHERE id = ?", (effective_org,)).fetchone()
            if org is None:
                errors.append(f"组织不存在：{effective_org}")
            elif not bool(org["enabled"]):
                errors.append(f"组织已停用，不能签发密钥：{effective_org}")
        else:
            errors.append("密钥缺少有效组织：organization_id 为空且团队没有所属组织")
        if user_id and effective_org:
            member = conn.execute(
                "SELECT enabled FROM organization_memberships WHERE user_id = ? AND organization_id = ?",
                (user_id, effective_org),
            ).fetchone()
            if member is None:
                errors.append(f"用户 {user_id} 还不是组织 {effective_org} 的成员，不能签发密钥")
            elif not bool(member["enabled"]):
                errors.append(f"用户 {user_id} 在组织 {effective_org} 的成员关系已停用，不能签发密钥")
        if user_id and team_id:
            member = conn.execute(
                "SELECT enabled FROM team_memberships WHERE team_id = ? AND user_id = ?",
                (team_id, user_id),
            ).fetchone()
            if member is None:
                errors.append(f"用户 {user_id} 还不是团队 {team_id} 的成员，不能签发密钥")
            elif not bool(member["enabled"]):
                errors.append(f"用户 {user_id} 在团队 {team_id} 的成员关系已停用，不能签发密钥")
        return errors

    def _plan_op(self, conn: sqlite3.Connection, op: dict) -> tuple[dict | None, list[str]]:
        name = str(op.get("op") or "")
        if name == "key.create":
            self.create_counter += 1
            key_id = str(op.get("id") or f"vk-101-{self.create_counter:02d}")
            errors = self._validate_create(conn, op)
            if errors:
                return None, errors
            after = {
                "id": key_id,
                "tenant_id": "t1",
                "enabled": True,
                "blocked": False,
                "user_id": op.get("user_id") or None,
                "organization_id": op.get("organization_id") or None,
                "team_id": op.get("team_id") or None,
                "project_id": op.get("project_id") or None,
                "default_project_id": op.get("project_id") or None,
                "agent_id": op.get("agent_id") or None,
                "is_service_account": bool(op.get("service_account")),
                "note": op.get("note") or None,
                "key_alias": op.get("key_alias") or None,
                "allowed_models": json.dumps(op.get("allowed_models") or [], ensure_ascii=False),
                "expires_at": op.get("expires_at") or None,
            }
            return {"op": "key.create", "id": key_id, "before": None, "after": after}, []
        key_id = str(op.get("id") or "")
        before = self._key_view(conn, key_id)
        if before is None:
            return None, [f"密钥不存在：{key_id}"]
        after = dict(before)
        if name == "key.set_note":
            after["note"] = op.get("note")
        elif name == "key.set_alias":
            after["key_alias"] = op.get("key_alias")
        elif name == "key.set_allowed_models":
            models = op.get("allowed_models")
            if not isinstance(models, list):
                return None, ["allowed_models 必须是模型组名单"]
            after["allowed_models"] = json.dumps(models, ensure_ascii=False)
        elif name == "key.set_expiry":
            after["expires_at"] = op.get("expires_at")
        elif name == "key.revoke":
            after["enabled"] = False
        elif name == "key.block":
            after["blocked"] = True
        elif name == "key.unblock":
            after["blocked"] = False
        elif name == "key.delete":
            after = None
        else:
            return None, [f"未知操作：{name}"]
        return {"op": name, "id": key_id, "before": before, "after": after}, []

    def _apply_op(self, conn: sqlite3.Connection, op: dict, change: dict) -> None:
        name = str(op.get("op") or "")
        key_id = str(change["id"])
        if name == "key.create":
            after = change["after"]
            self._insert_key_row(
                conn,
                id=key_id,
                user_id=after["user_id"],
                organization_id=after["organization_id"],
                team_id=after["team_id"],
                project_id=after["project_id"],
                default_project_id=after["default_project_id"],
                agent_id=after["agent_id"],
                is_service_account=1 if after["is_service_account"] else 0,
                note=after["note"],
                key_alias=after["key_alias"],
                allowed_models=after["allowed_models"],
                expires_at=after["expires_at"],
                created_at=_utc_offset(0),
            )
            return
        after = change["after"]
        if name == "key.set_note":
            conn.execute("UPDATE virtual_keys SET note = ? WHERE id = ?", (after["note"], key_id))
        elif name == "key.set_alias":
            conn.execute("UPDATE virtual_keys SET key_alias = ? WHERE id = ?", (after["key_alias"], key_id))
        elif name == "key.set_allowed_models":
            conn.execute(
                "UPDATE virtual_keys SET allowed_models = ? WHERE id = ?", (after["allowed_models"], key_id)
            )
        elif name == "key.set_expiry":
            conn.execute("UPDATE virtual_keys SET expires_at = ? WHERE id = ?", (after["expires_at"], key_id))
        elif name == "key.revoke":
            conn.execute("UPDATE virtual_keys SET enabled = 0 WHERE id = ?", (key_id,))
        elif name == "key.block":
            conn.execute("UPDATE virtual_keys SET blocked = 1 WHERE id = ?", (key_id,))
        elif name == "key.unblock":
            conn.execute("UPDATE virtual_keys SET blocked = 0 WHERE id = ?", (key_id,))
        elif name == "key.delete":
            conn.execute("DELETE FROM virtual_keys WHERE id = ?", (key_id,))

    async def _fake_run_admin(self, doc: dict, plan_only: bool):
        self.admin_calls.append({"plan": bool(plan_only), "doc": copy.deepcopy(doc)})
        ops = doc.get("ops") or []
        change_id = str(doc.get("change_id") or "")
        mode = "plan" if plan_only else "apply"

        def report(ok: bool, changes: list[dict], errors: list[str]):
            return {
                "ok": ok,
                "mode": mode,
                "change_id": change_id,
                "replayed": False,
                "exit_code": 0 if ok else 2,
                "changes": changes,
                "errors": errors,
                "reload_required": False,
            }

        conn = sqlite3.connect(self.main_module().KEYS_DB or self.keys)
        conn.row_factory = sqlite3.Row
        try:
            old_error = self._old_db_gateway_error(conn)
            if old_error is not None:
                return 2, report(False, [], [old_error]), "rejected", None
            if plan_only and self.plan_errors:
                return 2, report(False, [], list(self.plan_errors)), "rejected", None
            if not plan_only and self.apply_errors:
                return 2, report(False, [], list(self.apply_errors)), "rejected", None
            changes: list[dict] = []
            errors: list[str] = []
            for op in ops:
                if not isinstance(op, dict):
                    errors.append("操作形状不合法")
                    continue
                change, op_errors = self._plan_op(conn, op)
                errors.extend(op_errors)
                if change is not None:
                    changes.append(change)
            if errors:
                return 2, report(False, [], errors), "rejected", None
            if plan_only:
                return 0, report(True, changes, []), None, None
            secret = None
            for op, change in zip([op for op in ops if isinstance(op, dict)], changes):
                self._apply_op(conn, op, change)
                if str(op.get("op") or "") == "key.create" and secret is None:
                    secret = APPLY_SECRET
            audit = sqlite3.connect(self.registry)
            try:
                audit.execute(
                    "INSERT INTO admin_changes (change_id, ts, actor, source_ip, reason, ops_json, result, "
                    "category, scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        change_id,
                        _utc_offset(0),
                        str(doc.get("actor") or ""),
                        str(doc.get("source_ip") or ""),
                        str(doc.get("reason") or ""),
                        json.dumps(ops, ensure_ascii=False),
                        "applied",
                        "key",
                        "",
                        "",
                        json.dumps(changes, ensure_ascii=False),
                    ),
                )
                audit.commit()
            finally:
                audit.close()
            conn.commit()
            return 0, report(True, changes, []), None, secret
        finally:
            conn.close()

    # ── 请求与断言助手 ─────────────────────────────────────────────────────

    async def _plan(self, ops: list[dict], reason: str = "测试 101"):
        return await self.client.post("/api/change/plan", json={"ops": ops, "reason": reason})

    async def _reauth(self, token: str, password: str = PASSWORD):
        return await self.client.post("/api/auth/reauth", json={"change_token": token, "password": password})

    async def _apply(self, token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof else None
        return await self.client.post("/api/change/apply", json={"change_token": token}, headers=headers)

    async def _plan_and_apply(self, ops: list[dict], *, expect_reauth: bool | None = None, reason: str = "测试 101"):
        plan = await self._plan(ops, reason)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        if expect_reauth is not None:
            self.assertEqual(body["reauth"]["required"], expect_reauth, body)
        token = body["change_token"]
        self.assertTrue(token, body)
        proof = None
        if body["reauth"]["required"]:
            issued = await self._reauth(token)
            self.assertEqual(issued.status_code, 200, issued.text)
            proof = issued.json()["reauth_token"]
        applied = await self._apply(token, proof)
        return plan, applied

    def _key_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT id, enabled, blocked, expires_at, note, key_alias, allowed_models, "
                    "user_id, organization_id, team_id, project_id, agent_id, is_service_account, "
                    "key_hash, default_project_id FROM virtual_keys ORDER BY id"
                ).fetchall()
            ]
        finally:
            conn.close()

    def _key_row(self, key_id: str) -> dict | None:
        return next((row for row in self._key_rows() if row["id"] == key_id), None)

    def _audit_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT change_id, ts, actor, reason, ops_json, result, category, scope, changes_json "
                    "FROM admin_changes ORDER BY rowid"
                ).fetchall()
            ]
        finally:
            conn.close()

    def _state_tables(self) -> dict:
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        try:
            out = {}
            for table, order in (
                ("organizations", "id"),
                ("users", "id"),
                ("organization_memberships", "user_id, organization_id"),
                ("teams", "id"),
                ("team_memberships", "team_id, user_id"),
                ("projects", "id"),
                ("agents", "id"),
            ):
                out[table] = [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY {order}")]
            return out
        finally:
            conn.close()

    def _write_state(self) -> dict:
        return {
            "keys": self._key_rows(),
            "audit": self._audit_rows(),
            "tables": self._state_tables(),
        }

    def _snapshot(self) -> dict:
        return {
            **self._write_state(),
            "admin_calls": len(self.admin_calls),
            "plans": sorted(self.plans.keys()),
        }

    def _assert_fixed_forbidden(self, response, expected_message: str, label: str = ""):
        self.assertEqual(response.status_code, 403, f"{label}: {response.text}")
        body = response.json()
        self.assertEqual(body.get("error"), "forbidden", label)
        self.assertEqual(body.get("reason"), "out_of_scope", label)
        self.assertEqual(body.get("action"), "key.write", label)
        self.assertEqual(body.get("message"), expected_message, label)
        return body

    def _assert_no_sensitive(self, text: str, label: str = "响应") -> None:
        for needle in (
            APPLY_SECRET, HASH_SENTINEL, PASSWORD, "key_hash", "password_hash", "token_hash",
        ):
            self.assertNotIn(needle, text, f"{label}不得泄露敏感信息：{needle}")

    def _assert_no_audit_sensitive(self, text: str, label: str = "审计") -> None:
        for needle in (
            APPLY_SECRET, HASH_SENTINEL, PREFIX_SENTINEL, PASSWORD,
            "key_hash", "key_prefix", "password_hash", "token_hash",
        ):
            self.assertNotIn(needle, text, f"{label}不得泄露敏感信息：{needle}")

    def _as(self, account_id: str, kind: str = "external") -> None:
        self.use_account(account_id, kind)

    # ── AC-1：组织管理员签发成功与一次性明文 ────────────────────────────────

    async def test_ac1_org_admin_issues_team_personal_agent_project_keys_success_secret_once_and_audit(self):
        self._as(self.admin_a)
        cases = [
            ("personal", {"op": "key.create", "user_id": "u-a", "organization_id": "org-a"}, {
                "user_id": "u-a", "organization_id": "org-a", "team_id": None, "project_id": None, "agent_id": None,
            }),
            ("team_member", {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a"}, {
                "user_id": "u-a", "organization_id": "org-a", "team_id": "tm-a", "project_id": None, "agent_id": None,
            }),
            ("project", {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a", "project_id": "p-a"}, {
                "user_id": "u-a", "organization_id": "org-a", "team_id": "tm-a", "project_id": "p-a", "agent_id": None,
            }),
            ("service_account", {"op": "key.create", "team_id": "tm-a", "service_account": True}, {
                "user_id": None, "organization_id": None, "team_id": "tm-a", "project_id": None, "agent_id": None,
            }),
            ("agent", {"op": "key.create", "agent_id": "a-a", "organization_id": "org-a"}, {
                "user_id": None, "organization_id": "org-a", "team_id": None, "project_id": None, "agent_id": "a-a",
            }),
        ]
        for label, op, expected in cases:
            self.plans.clear()
            keys_before = self._key_rows()
            audit_before = self._audit_rows()
            calls_before = len(self.admin_calls)
            plan = await self._plan([op], reason="组织管理员签发：" + label)
            self.assertEqual(plan.status_code, 200, f"{label}: {plan.text}")
            body = plan.json()
            self.assertTrue(body["report"]["ok"], f"{label}: {body}")
            self.assertTrue(body["reauth"]["required"], f"{label}: key.create 敏感需二次验证")
            self.assertEqual(body["reauth"]["ops"], ["key.create"], label)
            self.assertEqual(body["confirm"]["reload"], "不需要重载", label)
            token = body["change_token"]
            self.assertTrue(token, label)
            self.assertNotIn(APPLY_SECRET, plan.text, f"{label}: 预览不返回明文")
            self.assertNotIn("secret", body, label)
            self.assertEqual(self._key_rows(), keys_before, f"{label}: 预览不落库")
            self.assertEqual(self._audit_rows(), audit_before, f"{label}: 预览不写审计")
            self.assertEqual(len(self.admin_calls), calls_before + 1, label)
            self.assertTrue(self.admin_calls[-1]["plan"], label)

            # 缺二次验证拒绝且零变化
            missing = await self._apply(token)
            self.assertEqual(missing.status_code, 403, f"{label}: {missing.text}")
            self.assertEqual(missing.json()["error"], "reauth_required", label)
            self.assertNotIn("secret", missing.json(), label)
            self.assertEqual(self._key_rows(), keys_before, label)
            self.assertEqual(self._audit_rows(), audit_before, label)

            issued = await self._reauth(token)
            self.assertEqual(issued.status_code, 200, f"{label}: {issued.text}")
            proof = issued.json()["reauth_token"]
            capture = _CaptureLogger()
            with mock.patch.object(self.main_module(), "logger", capture):
                applied = await self._apply(token, proof)
            self.assertEqual(applied.status_code, 200, f"{label}: {applied.text}")
            applied_body = applied.json()
            self.assertEqual(applied_body.get("secret"), APPLY_SECRET, f"{label}: 首次成功顶层返回一次性明文")
            self.assertNotIn(APPLY_SECRET, json.dumps(applied_body.get("report"), ensure_ascii=False), label)
            self.assertNotIn(APPLY_SECRET, applied.text.replace(APPLY_SECRET, "", 1), f"{label}: 报告不重复明文")
            self.assertEqual(applied_body["report"]["changes"][0]["op"], "key.create", label)
            self.assertNotIn(APPLY_SECRET, "\n".join(capture.lines), f"{label}: 明文不写日志")
            self._assert_no_sensitive(json.dumps(applied_body.get("report"), ensure_ascii=False), label)

            keys_after = self._key_rows()
            self.assertEqual(len(keys_after), len(keys_before) + 1, label)
            new_row = next(row for row in keys_after if row["id"] not in {item["id"] for item in keys_before})
            for field, value in expected.items():
                self.assertEqual(new_row[field], value, f"{label}.{field}")
            self.assertTrue(new_row["enabled"], f"{label}: 落库启用中，可立即用于认证")
            self.assertTrue(new_row["key_hash"], f"{label}: 库中只存哈希")
            self.assertNotEqual(new_row["key_hash"], APPLY_SECRET, f"{label}: 明文不落库")
            self.assertNotIn(APPLY_SECRET, json.dumps(new_row), label)

            audit_after = self._audit_rows()
            self.assertEqual(len(audit_after), len(audit_before) + 1, label)
            audit = audit_after[-1]
            self.assertEqual(audit["actor"], self.admin_a, label)
            self.assertEqual(audit["result"], "applied", label)
            self.assertIn("key.create", audit["ops_json"], label)
            self._assert_no_audit_sensitive(json.dumps(audit, ensure_ascii=False), f"{label}审计")

            # 重放同一令牌拒绝且不再发明文
            replay = await self._apply(token, proof)
            self.assertEqual(replay.status_code, 422, f"{label}: {replay.text}")
            self.assertNotIn("secret", replay.json(), label)
            self.assertEqual(self._key_rows(), keys_after, label)
            self.assertEqual(self._audit_rows(), audit_after, label)

        self.assertEqual(self.gateway_reload.await_count, 0, "密钥签发不需要重载")
        self.assertEqual(self.record_reload.await_count, 0)

    # ── AC-1：组织管理员对本组织密钥各动作成功并留审计 ──────────────────────

    async def test_ac1_org_admin_manages_own_org_keys_each_action_and_audit(self):
        self._as(self.admin_a)
        audit_before = self._audit_rows()

        # 非敏感：改备注 / 别名 / 可用模型，不需二次验证
        for key_id, op, field, expected in (
            ("k-a-manage1", {"op": "key.set_note", "id": "k-a-manage1", "note": "组织管理员改备注"}, "note", "组织管理员改备注"),
            ("k-a-manage1", {"op": "key.set_alias", "id": "k-a-manage1", "key_alias": "别名-101"}, "key_alias", "别名-101"),
            ("k-a-manage1", {"op": "key.set_allowed_models", "id": "k-a-manage1", "allowed_models": ["m-alpha"]},
             "allowed_models", '["m-alpha"]'),
        ):
            plan, applied = await self._plan_and_apply([op], expect_reauth=False)
            self.assertEqual(plan.json()["confirm"]["reload"], "不需要重载")
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertEqual(self._key_row(key_id)[field], expected, op["op"])

        # 敏感：改到期（相对当前时间）、封禁/解封（仅启用中）、吊销、删除、轮换
        expires = _future_iso(30)
        for op, key_id, field, expected, actions in (
            ({"op": "key.set_expiry", "id": "k-a-manage1", "expires_at": expires}, "k-a-manage1", "expires_at", expires, ["key.set_expiry"]),
            ({"op": "key.block", "id": "k-a-manage2"}, "k-a-manage2", "blocked", 1, ["key.block"]),
            ({"op": "key.unblock", "id": "k-a-manage2"}, "k-a-manage2", "blocked", 0, ["key.unblock"]),
            ({"op": "key.revoke", "id": "k-a-manage3"}, "k-a-manage3", "enabled", 0, ["key.revoke"]),
        ):
            plan = await self._plan([op], reason="组织管理员动作：" + op["op"])
            self.assertEqual(plan.status_code, 200, plan.text)
            body = plan.json()
            self.assertTrue(body["report"]["ok"], body)
            self.assertTrue(body["reauth"]["required"], op["op"])
            self.assertEqual(body["reauth"]["ops"], actions, op["op"])
            token = body["change_token"]
            issued = await self._reauth(token)
            self.assertEqual(issued.status_code, 200, issued.text)
            applied = await self._apply(token, issued.json()["reauth_token"])
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertEqual(self._key_row(key_id)[field], expected, op["op"])

        plan, applied = await self._plan_and_apply(
            [{"op": "key.delete", "id": "k-a-manage4"}], expect_reauth=True
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertIsNone(self._key_row("k-a-manage4"), "删除后行不存在")

        # 轮换：继承旧密钥归属 + 旧密钥设宽限到期，明文只在首次成功出现一次
        grace = _future_iso(3)
        rotate_ops = [
            {
                "op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
                "project_id": "p-a", "note": "轮换自 k-a-manage5",
            },
            {"op": "key.set_expiry", "id": "k-a-manage5", "expires_at": grace},
        ]
        keys_before = self._key_rows()
        plan, applied = await self._plan_and_apply(rotate_ops, expect_reauth=True)
        plan_body = plan.json()
        self.assertEqual(plan_body["reauth"]["ops"], ["key.create", "key.set_expiry"], "轮换组合均敏感")
        self.assertEqual(plan_body["confirm"]["reload"], "不需要重载")
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body.get("secret"), APPLY_SECRET, "轮换首次成功返回一次性明文")
        self.assertNotIn(APPLY_SECRET, json.dumps(applied_body.get("report"), ensure_ascii=False))
        keys_after = self._key_rows()
        self.assertEqual(len(keys_after), len(keys_before) + 1)
        new_key = next(row for row in keys_after if row["id"] not in {item["id"] for item in keys_before})
        self.assertEqual(
            (new_key["user_id"], new_key["team_id"], new_key["organization_id"], new_key["project_id"]),
            ("u-a", "tm-a", "org-a", "p-a"),
            "轮换继承归属",
        )
        self.assertEqual(self._key_row("k-a-manage5")["expires_at"], grace, "旧密钥宽限到期")

        audit_after = self._audit_rows()
        ops_seen = {a["ops_json"] for a in audit_after[len(audit_before):]}
        for name in (
            "key.set_note", "key.set_alias", "key.set_allowed_models", "key.set_expiry",
            "key.block", "key.unblock", "key.revoke", "key.delete",
        ):
            self.assertTrue(any(name in item for item in ops_seen), "缺少审计动作：" + name)
        self.assertTrue(any("key.create" in item and "key.set_expiry" in item for item in ops_seen), "轮换审计含两条")
        for row in audit_after[len(audit_before):]:
            self._assert_no_audit_sensitive(json.dumps(row, ensure_ascii=False), "管理动作审计")
            self.assertEqual(row["actor"], self.admin_a)
        self.assertEqual(self.gateway_reload.await_count, 0, "密钥动作均不需要重载")

    # ── AC-1：跨组织签发与写操作拒绝零变化 ──────────────────────────────────

    async def test_ac1_org_admin_cross_org_issue_and_manage_rejected_readable_zero_change_no_secret(self):
        self._as(self.admin_a)
        before = self._snapshot()

        denied_issue = [
            {"op": "key.create", "team_id": "tm-b", "service_account": True},
            {"op": "key.create", "user_id": "u-b", "organization_id": "org-b"},
            {"op": "key.create", "user_id": "u-b", "organization_id": "org-a"},
            {"op": "key.create", "agent_id": "a-a", "organization_id": "org-b"},
            {"op": "key.create", "user_id": "u-a"},
            {"op": "key.create", "agent_id": "a-a"},
        ]
        for op in denied_issue:
            response = await self._plan([op])
            self.assertEqual(response.status_code, 403, f"{op}: {response.text}")
            body = response.json()
            self.assertEqual(body.get("error"), "forbidden", op)
            self.assertEqual(body.get("reason"), "out_of_scope", op)
            self.assertTrue(str(body.get("message") or "").strip(), op)
            self.assertIsNone(body.get("change_token"), op)
            self.assertNotIn(APPLY_SECRET, response.text, op)
            self.assertNotIn(APPLY_SECRET, response.text.replace(APPLY_SECRET, ""), op)

        denied_manage = [
            {"op": "key.set_note", "id": "k-b-member", "note": "越权"},
            {"op": "key.set_alias", "id": "k-b-member", "key_alias": "越权"},
            {"op": "key.set_allowed_models", "id": "k-b-member", "allowed_models": ["m-alpha"]},
            {"op": "key.set_expiry", "id": "k-b-member", "expires_at": None},
            {"op": "key.revoke", "id": "k-b-member"},
            {"op": "key.block", "id": "k-b-member"},
            {"op": "key.unblock", "id": "k-b-member"},
            {"op": "key.delete", "id": "k-b-personal"},
            [
                {"op": "key.create", "user_id": "u-b", "team_id": "tm-b", "organization_id": "org-b",
                 "project_id": "p-b", "note": "轮换跨组织"},
                {"op": "key.set_expiry", "id": "k-b-member", "expires_at": _future_iso(1)},
            ],
        ]
        for op in denied_manage:
            ops = op if isinstance(op, list) else [op]
            response = await self._plan(ops)
            self.assertEqual(response.status_code, 403, f"{ops}: {response.text}")
            body = response.json()
            self.assertEqual(body.get("error"), "forbidden", ops)
            self.assertEqual(body.get("reason"), "out_of_scope", ops)
            self.assertTrue(str(body.get("message") or "").strip(), ops)
            self.assertIsNone(body.get("change_token"), ops)
            for needle in ("k-b-member", "k-b-personal", "tm-b", "u-b", "p-b"):
                if needle in json.dumps(ops[0], ensure_ascii=False):
                    self.assertNotIn(needle, str(body.get("message") or ""), "拒绝文案不回显目标编号")

        self.assertEqual(self._snapshot(), before, "跨组织拒绝零变化")
        self.assertEqual(len(self.admin_calls), 0, "跨范围拒绝不调用网关")
        self.assertEqual(self.gateway_reload.await_count, 0)

    # ── AC-1 Q2：用户目标固定文案、不泄露存在性、网关可读原因保留 ────────────

    async def test_ac1_q2_user_target_fixed_copy_no_id_leak_and_gateway_reasons_preserved(self):
        self._as(self.admin_a)
        before = self._write_state()
        before_calls = len(self.admin_calls)

        # (1) 指定团队：不存在 / 跨组织 / 未加入所选团队（同组织另一团队、组织内未入队成员组合）
        team_denied = []
        for op, label in (
            ({"op": "key.create", "user_id": "u-ghost-101", "team_id": "tm-a", "organization_id": "org-a"}, "不存在"),
            ({"op": "key.create", "user_id": "u-b", "team_id": "tm-a", "organization_id": "org-a"}, "跨组织"),
            ({"op": "key.create", "user_id": "u-a-notm", "team_id": "tm-a", "organization_id": "org-a"}, "不在所选团队(无队)"),
            ({"op": "key.create", "user_id": "u-a", "team_id": "tm-a2", "organization_id": "org-a"}, "不在所选团队(他队)"),
        ):
            response = await self._plan([op])
            body = self._assert_fixed_forbidden(response, FIXED_USER_TEAM_MSG, label)
            team_denied.append(body)
            for needle in ("u-ghost-101", "u-b", "u-a-notm", "u-a", "tm-a", "tm-a2", "org-a"):
                if needle in ("u-ghost-101", "u-b", "u-a-notm", "u-a"):
                    self.assertNotIn(needle, response.text, f"{label}: 不回显目标编号")
        for index in range(1, len(team_denied)):
            self.assertEqual(team_denied[index], team_denied[0], "指定团队各类拒绝响应体与目标不存在一致")

        # (2) 未指定团队：不存在 / 跨组织
        org_denied = []
        for op, label in (
            ({"op": "key.create", "user_id": "u-ghost-101", "organization_id": "org-a"}, "不存在"),
            ({"op": "key.create", "user_id": "u-b", "organization_id": "org-a"}, "跨组织"),
        ):
            response = await self._plan([op])
            body = self._assert_fixed_forbidden(response, FIXED_USER_ORG_MSG, label)
            org_denied.append(body)
            self.assertNotIn("u-ghost-101", response.text, label)
            self.assertNotIn("u-b", response.text, label)
        self.assertEqual(org_denied[0], org_denied[1], "未指定团队各类拒绝响应体与目标不存在一致")

        self.assertEqual(self._write_state(), before, "目标范围拒绝零变化")
        self.assertEqual(len(self.admin_calls), before_calls, "管理面前置拒绝不调用网关")

        # (3) 记录存在但停用成员关系 → 交网关给「成员关系已停用」
        gateway_cases = [
            (
                "org_membership_disabled",
                {"op": "key.create", "user_id": "u-a-od", "organization_id": "org-a"},
                "成员关系已停用",
            ),
            (
                "team_membership_disabled",
                {"op": "key.create", "user_id": "u-a-tmoff", "team_id": "tm-a", "organization_id": "org-a"},
                "成员关系已停用",
            ),
            (
                "user_disabled",
                {"op": "key.create", "user_id": "u-off", "organization_id": "org-a"},
                "用户已停用",
            ),
            (
                "team_disabled",
                {"op": "key.create", "team_id": "tm-a-off", "service_account": True},
                "团队已停用",
            ),
        ]
        for label, op, expected in gateway_cases:
            self.plans.clear()
            calls_before = len(self.admin_calls)
            response = await self._plan([op], reason="网关可读原因：" + label)
            self.assertEqual(response.status_code, 200, f"{label}: {response.text}")
            body = response.json()
            self.assertFalse(body["report"]["ok"], label)
            self.assertEqual(body["exit_code"], 2, label)
            errors = "；".join(body["report"].get("errors") or [])
            self.assertIn(expected, errors, f"{label}: {body}")
            self.assertIsNone(body.get("change_token"), label)
            self.assertEqual(len(self.plans), 0, label)
            self.assertNotIn("secret", body, label)
            self.assertEqual(len(self.admin_calls), calls_before + 1, label)
            self.assertTrue(self.admin_calls[-1]["plan"], label)
            self.assertEqual(sum(1 for call in self.admin_calls if not call["plan"]), 0, label)

        # (4) 显式组织冲突（混合角色：org-a 管理员 + tm-b 团队管理员）→ 交网关给既有可读原因
        self._as(self.mixed_admin)
        self.plans.clear()
        calls_before = len(self.admin_calls)
        conflict = await self._plan([
            {"op": "key.create", "user_id": "u-mixed", "team_id": "tm-b", "organization_id": "org-a"}
        ])
        self.assertEqual(conflict.status_code, 200, conflict.text)
        conflict_body = conflict.json()
        self.assertFalse(conflict_body["report"]["ok"], conflict_body)
        conflict_errors = "；".join(conflict_body["report"].get("errors") or [])
        self.assertIn("冲突", conflict_errors, "显式组织冲突保留网关可读原因")
        self.assertIn("org-a", conflict_errors)
        self.assertIn("org-b", conflict_errors)
        self.assertIsNone(conflict_body.get("change_token"))
        self.assertEqual(len(self.admin_calls), calls_before + 1, "显式组织冲突交网关校验")
        self.assertEqual(self._write_state(), before, "网关拒绝零变化")

        # (5) 组织停用与平台超管路径不变：仍由网关校验，管理面不拦截
        self._as(self.root_id, "internal")
        for op, expected, label in (
            ({"op": "key.create", "user_id": "u-offorg", "organization_id": "org-off"}, "组织已停用", "org_disabled"),
            ({"op": "key.create", "user_id": "u-ghost-101", "organization_id": "org-a"}, "用户不存在", "user_missing"),
            ({"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a", "project_id": "p-b"},
             "不一致", "project_other_team"),
        ):
            self.plans.clear()
            calls_before = len(self.admin_calls)
            response = await self._plan([op], reason="平台超管网关路径：" + label)
            self.assertEqual(response.status_code, 200, f"{label}: {response.text}")
            body = response.json()
            self.assertFalse(body["report"]["ok"], label)
            errors = "；".join(body["report"].get("errors") or [])
            self.assertIn(expected, errors, f"{label}: {body}")
            self.assertIsNone(body.get("change_token"), label)
            self.assertEqual(len(self.admin_calls), calls_before + 1, f"{label}: 平台超管仍交网关")
            self.assertNotIn("identity_model_not_ready", response.text, label)

    # ── AC-1 Q2：项目目标固定文案与网关可读原因 ─────────────────────────────

    async def test_ac1_q2_project_target_fixed_copy_and_gateway_reasons_preserved(self):
        self._as(self.admin_a)
        before = self._write_state()
        project_denied = []
        for op, label in (
            ({"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
              "project_id": "p-ghost-101"}, "不存在"),
            ({"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
              "project_id": "p-a2"}, "同组织他团队"),
            ({"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
              "project_id": "p-b"}, "跨组织项目"),
        ):
            response = await self._plan([op])
            body = self._assert_fixed_forbidden(response, FIXED_PROJECT_TEAM_MSG, label)
            project_denied.append(body)
            for needle in ("p-ghost-101", "p-a2", "p-b"):
                self.assertNotIn(needle, response.text, f"{label}: 不回显项目编号")
        for index in range(1, len(project_denied)):
            self.assertEqual(project_denied[index], project_denied[0], "项目目标各类拒绝响应体与目标不存在一致")
        self.assertEqual(self._write_state(), before, "项目目标拒绝零变化")
        self.assertEqual(len(self.admin_calls), 0, "项目目标管理面前置拒绝不调用网关")

        # 同团队停用项目 → 交网关给「项目已停用」
        self.plans.clear()
        calls_before = len(self.admin_calls)
        disabled = await self._plan([
            {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
             "project_id": "p-a-off"}
        ])
        self.assertEqual(disabled.status_code, 200, disabled.text)
        disabled_body = disabled.json()
        self.assertFalse(disabled_body["report"]["ok"], disabled_body)
        self.assertIn("项目已停用", "；".join(disabled_body["report"].get("errors") or []))
        self.assertIsNone(disabled_body.get("change_token"))
        self.assertEqual(self._write_state(), before, "停用项目拒绝零变化")
        self.assertEqual(len(self.admin_calls), calls_before + 1)

        # 未给团队填项目 → 网关既有「密钥指定了项目时必须有 team_id」，不查项目存在性
        self.plans.clear()
        calls_before = len(self.admin_calls)
        no_team = await self._plan([
            {"op": "key.create", "user_id": "u-a", "organization_id": "org-a", "project_id": "p-ghost-101"}
        ])
        self.assertEqual(no_team.status_code, 200, no_team.text)
        no_team_body = no_team.json()
        self.assertFalse(no_team_body["report"]["ok"], no_team_body)
        no_team_errors = "；".join(no_team_body["report"].get("errors") or [])
        self.assertIn("密钥指定了项目时必须有 team_id", no_team_errors)
        self.assertNotIn("项目不存在", no_team_errors, "未给团队时不查项目存在性")
        self.assertIsNone(no_team_body.get("change_token"))
        self.assertEqual(len(self.admin_calls), calls_before + 1)
        self.assertEqual(self._write_state(), before)

        # 团队管理员同样前置拒绝：本团队 + 他团队项目/不存在项目与 org 管理员同固定文案
        self._as(self.teamlead)
        team_bodies = []
        for project_id in ("p-a2", "p-ghost-101", "p-b"):
            response = await self._plan([
                {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
                 "project_id": project_id}
            ])
            body = self._assert_fixed_forbidden(response, FIXED_PROJECT_TEAM_MSG, "团队管理员项目目标 " + project_id)
            team_bodies.append(body)
            self.assertNotIn(project_id, response.text)
        self.assertEqual(team_bodies[0], team_bodies[1])
        self.assertEqual(team_bodies[1], team_bodies[2])
        self.assertEqual(self._write_state(), before, "团队管理员项目目标拒绝零变化")

    # ── AC-1 Q2：团队/显式组织沿用既有同文案与响应形状 ────────────────────────

    async def test_ac1_q2_team_and_explicit_org_existing_copy_unchanged(self):
        self._as(self.admin_a)
        before = self._snapshot()

        team_pairs = [
            {"op": "key.create", "team_id": "tm-b", "service_account": True},
            {"op": "key.create", "team_id": "tm-ghost-101", "service_account": True},
        ]
        team_responses = [await self._plan([op]) for op in team_pairs]
        for response in team_responses:
            self.assertEqual(response.status_code, 403, response.text)
            body = response.json()
            self.assertEqual(set(body), {"error", "action", "reason", "message"}, "拒绝响应字段不变")
            self.assertEqual(body["error"], "forbidden")
            self.assertEqual(body["reason"], "out_of_scope")
            self.assertEqual(body["action"], "key.write")
            self.assertNotIn("tm-b", body["message"])
            self.assertNotIn("tm-ghost-101", body["message"])
        self.assertEqual(team_responses[0].json(), team_responses[1].json(), "团队跨范围与不存在同文案")

        org_pairs = [
            {"op": "key.create", "user_id": "u-a", "organization_id": "org-b"},
            {"op": "key.create", "user_id": "u-a", "organization_id": "org-ghost-101"},
        ]
        org_responses = [await self._plan([op]) for op in org_pairs]
        for response in org_responses:
            self.assertEqual(response.status_code, 403, response.text)
            body = response.json()
            self.assertEqual(body["error"], "forbidden")
            self.assertEqual(body["reason"], "out_of_scope")
            self.assertIn("不能签发到其他组织的密钥", body["message"])
        self.assertEqual(org_responses[0].json(), org_responses[1].json(), "显式组织跨范围与不存在同文案")

        # 团队管理员：非管理团队与不存在同文案；显式组织跨组织沿用既有文案
        self._as(self.teamlead)
        denied_pairs = [
            {"op": "key.create", "team_id": "tm-a2", "service_account": True},
            {"op": "key.create", "team_id": "tm-ghost-101", "service_account": True},
        ]
        responses = [await self._plan([op]) for op in denied_pairs]
        for response in responses:
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(response.json()["reason"], "out_of_scope")
        self.assertEqual(responses[0].json(), responses[1].json(), "团队管理员非管理团队与不存在同文案")
        team_explicit = await self._plan([
            {"op": "key.create", "team_id": "tm-a", "organization_id": "org-b", "service_account": True}
        ])
        self.assertEqual(team_explicit.status_code, 403, team_explicit.text)
        self.assertEqual(team_explicit.json()["reason"], "out_of_scope")
        self.assertIn("不能签发到其他组织的密钥", team_explicit.json()["message"])
        self.assertEqual(self._snapshot(), before)

    # ── AC-1/AC-2：组织角色无对话入口 ────────────────────────────────────────

    async def test_ac1_ac2_chat_ui_org_roles_no_entry_and_api_denied(self):
        from server.chat import routes as chat_routes

        for account_id, kind in (
            (self.admin_a, "external"),
            (self.member_a, "external"),
            (self.teamlead, "external"),
            (self.intmember_id, "internal"),
            (self.no_binding_admin, "external"),
        ):
            self._as(account_id, kind)
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, (account_id, info.text))
            self.assertEqual(info.json().get("action"), "chat.use", account_id)
            denied = chat_routes.run_tool("list_keys", {}, role=self.main_module()._role_of(account_id))
            self.assertFalse(denied.get("ok"), (account_id, denied))
        self._as(self.root_id, "internal")
        root_info = await self.client.get("/api/chat/info")
        self.assertEqual(root_info.status_code, 200, root_info.text)
        self.assertTrue(chat_routes._tool_allowed("platform_admin", "list_keys", {}))

    # ── AC-2：组织来源团队管理员本团队签发与管理成功 ─────────────────────────

    async def test_ac2_team_admin_issues_and_manages_own_team_keys_success_audit(self):
        self._as(self.teamlead)
        audit_before = self._audit_rows()

        cases = [
            ("team_member", {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a", "project_id": "p-a"},
             {"user_id": "u-a", "team_id": "tm-a", "project_id": "p-a"}),
            ("service_account", {"op": "key.create", "team_id": "tm-a", "service_account": True},
             {"user_id": None, "team_id": "tm-a", "project_id": None}),
        ]
        for label, op, expected in cases:
            self.plans.clear()
            keys_before = self._key_rows()
            plan, applied = await self._plan_and_apply([op], expect_reauth=True, reason="团队管理员签发：" + label)
            self.assertEqual(plan.json()["confirm"]["reload"], "不需要重载")
            self.assertEqual(applied.status_code, 200, applied.text)
            applied_body = applied.json()
            self.assertEqual(applied_body.get("secret"), APPLY_SECRET, label)
            keys_after = self._key_rows()
            self.assertEqual(len(keys_after), len(keys_before) + 1, label)
            new_row = next(row for row in keys_after if row["id"] not in {item["id"] for item in keys_before})
            for field, value in expected.items():
                self.assertEqual(new_row[field], value, f"{label}.{field}")
            self.assertTrue(new_row["enabled"], label)

        # 本团队密钥改备注/别名/可用模型/到期、封禁/解封、吊销、删除、轮换
        expires = _future_iso(20)
        for op, key_id, field, expected, sensitive in (
            ({"op": "key.set_note", "id": "k-ta-1", "note": "团队管理员改备注"}, "k-ta-1", "note", "团队管理员改备注", False),
            ({"op": "key.set_alias", "id": "k-ta-1", "key_alias": "团队别名-101"}, "k-ta-1", "key_alias", "团队别名-101", False),
            ({"op": "key.set_allowed_models", "id": "k-ta-1", "allowed_models": ["m-alpha"]}, "k-ta-1", "allowed_models", '["m-alpha"]', False),
            ({"op": "key.set_expiry", "id": "k-ta-1", "expires_at": expires}, "k-ta-1", "expires_at", expires, True),
            ({"op": "key.block", "id": "k-ta-2"}, "k-ta-2", "blocked", 1, True),
            ({"op": "key.unblock", "id": "k-ta-2"}, "k-ta-2", "blocked", 0, True),
            ({"op": "key.revoke", "id": "k-ta-3"}, "k-ta-3", "enabled", 0, True),
        ):
            plan, applied = await self._plan_and_apply([op], expect_reauth=sensitive, reason="团队管理员动作")
            self.assertEqual(plan.json()["confirm"]["reload"], "不需要重载")
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertEqual(self._key_row(key_id)[field], expected, op["op"])

        _, deleted = await self._plan_and_apply([{"op": "key.delete", "id": "k-ta-4"}], expect_reauth=True)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertIsNone(self._key_row("k-ta-4"))

        grace = _future_iso(2)
        keys_before = self._key_rows()
        plan, rotated = await self._plan_and_apply(
            [
                {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
                 "project_id": "p-a", "note": "团队管理员轮换"},
                {"op": "key.set_expiry", "id": "k-ta-5", "expires_at": grace},
            ],
            expect_reauth=True,
        )
        self.assertEqual(plan.json()["reauth"]["ops"], ["key.create", "key.set_expiry"])
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertEqual(rotated.json().get("secret"), APPLY_SECRET)
        keys_after = self._key_rows()
        self.assertEqual(len(keys_after), len(keys_before) + 1)
        new_key = next(row for row in keys_after if row["id"] not in {item["id"] for item in keys_before})
        self.assertEqual((new_key["team_id"], new_key["project_id"]), ("tm-a", "p-a"))
        self.assertEqual(self._key_row("k-ta-5")["expires_at"], grace)

        audit_after = self._audit_rows()
        self.assertGreater(len(audit_after), len(audit_before))
        for row in audit_after[len(audit_before):]:
            self.assertEqual(row["actor"], self.teamlead)
            self._assert_no_audit_sensitive(json.dumps(row, ensure_ascii=False), "团队管理员审计")
        self.assertEqual(self.gateway_reload.await_count, 0)

    # ── AC-2：团队管理员越界拒绝、不泄露存在性 ───────────────────────────────

    async def test_ac2_team_admin_cross_team_personal_agent_and_non_managed_key_rejected_zero_change(self):
        self._as(self.teamlead)
        before = self._snapshot()

        team_responses = []
        for team_id in ("tm-a2", "tm-b", "tm-ghost-101"):
            response = await self._plan([{"op": "key.create", "team_id": team_id, "service_account": True}])
            self.assertEqual(response.status_code, 403, (team_id, response.text))
            body = response.json()
            self.assertEqual(body.get("error"), "forbidden")
            self.assertEqual(body.get("reason"), "out_of_scope")
            self.assertTrue(str(body.get("message") or "").strip())
            self.assertNotIn(team_id, body["message"])
            team_responses.append(body)
        self.assertEqual(team_responses[0], team_responses[1], "非管理团队与不存在/跨团队同文案")
        self.assertEqual(team_responses[1], team_responses[2])

        for op in (
            {"op": "key.create", "user_id": "u-a", "organization_id": "org-a"},
            {"op": "key.create", "agent_id": "a-a", "organization_id": "org-a"},
        ):
            response = await self._plan([op])
            self.assertEqual(response.status_code, 403, (op, response.text))
            body = response.json()
            self.assertEqual(body.get("error"), "forbidden")
            self.assertEqual(body.get("reason"), "out_of_scope")
            self.assertIn("团队管理员只能签发归属本团队的密钥", body.get("message") or "")

        non_managed = [
            {"op": "key.set_note", "id": "k-a2-member", "note": "越权"},
            {"op": "key.set_alias", "id": "k-a2-member", "key_alias": "越权"},
            {"op": "key.set_allowed_models", "id": "k-a2-member", "allowed_models": []},
            {"op": "key.set_expiry", "id": "k-a2-member", "expires_at": None},
            {"op": "key.revoke", "id": "k-a2-member"},
            {"op": "key.block", "id": "k-a2-member"},
            {"op": "key.unblock", "id": "k-a2-member"},
            {"op": "key.delete", "id": "k-b-personal"},
            [
                {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
                 "note": "轮换继承他团队密钥"},
                {"op": "key.set_expiry", "id": "k-a2-member", "expires_at": _future_iso(1)},
            ],
        ]
        bodies = []
        for op in non_managed:
            ops = op if isinstance(op, list) else [op]
            response = await self._plan(ops)
            self.assertEqual(response.status_code, 403, (ops, response.text))
            body = response.json()
            self.assertEqual(body.get("error"), "forbidden", ops)
            self.assertEqual(body.get("reason"), "out_of_scope", ops)
            bodies.append(body)

        cross = await self._plan([{"op": "key.set_note", "id": "k-a2-member", "note": "跨团队"}])
        ghost = await self._plan([{"op": "key.set_note", "id": "k-ghost-101", "note": "不存在"}])
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(ghost.status_code, 403, ghost.text)
        self.assertEqual(cross.json(), ghost.json(), "非管理团队密钥与不存在密钥同 403 同文案")
        self.assertEqual(self._snapshot(), before, "越界拒绝零变化")
        self.assertEqual(len(self.admin_calls), 0, "越界拒绝不调用网关")

    # ── AC-2：停用成员关系 / 降级管理员 / 停用团队后立即失效且免重载 ──────────

    async def test_ac2_team_admin_immediate_revocation_membership_demotion_team_disable_without_reload(self):
        self._as(self.teamlead)
        op = {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a"}
        ok = await self._plan([op])
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertTrue(ok.json()["report"]["ok"])
        self.plans.clear()

        async def assert_denied_immediately(label: str):
            guard = {
                "keys": self._key_rows(),
                "audit": self._audit_rows(),
                "calls": len(self.admin_calls),
                "plans": sorted(self.plans.keys()),
            }
            response = await self._plan([op])
            self.assertEqual(response.status_code, 403, (label, response.text))
            self.assertEqual(response.json().get("error"), "forbidden", label)
            self.assertIsNone(response.json().get("change_token"), label)
            self.assertEqual(self._key_rows(), guard["keys"], f"{label}: 立即失效零变化")
            self.assertEqual(self._audit_rows(), guard["audit"], f"{label}: 不写审计")
            self.assertEqual(len(self.admin_calls), guard["calls"], f"{label}: 不调用网关")
            self.assertEqual(sorted(self.plans.keys()), guard["plans"], f"{label}: 不写计划表")
            self.assertEqual(self.gateway_reload.await_count, 0, f"{label}: 密钥写免重载")
            self.assertEqual(self.record_reload.await_count, 0)

        # 每次变异后不重载，下一次请求立刻被拒；恢复后重新可签发。
        mutations = [
            ("停用团队成员关系",
             lambda: self._keys_exec("UPDATE team_memberships SET enabled=0 WHERE team_id='tm-a' AND user_id=?", (self.teamlead,)),
             lambda: self._keys_exec("UPDATE team_memberships SET enabled=1 WHERE team_id='tm-a' AND user_id=?", (self.teamlead,))),
            ("降级团队管理员",
             lambda: self._keys_exec("UPDATE team_memberships SET role='user' WHERE team_id='tm-a' AND user_id=?", (self.teamlead,)),
             lambda: self._keys_exec("UPDATE team_memberships SET role='admin' WHERE team_id='tm-a' AND user_id=?", (self.teamlead,))),
            ("停用团队",
             lambda: self._keys_exec("UPDATE teams SET enabled=0 WHERE id='tm-a'"),
             lambda: self._keys_exec("UPDATE teams SET enabled=1 WHERE id='tm-a'")),
            ("停用组织成员关系",
             lambda: self._keys_exec("UPDATE organization_memberships SET enabled=0 WHERE user_id=? AND organization_id='org-a'", (self.teamlead,)),
             lambda: self._keys_exec("UPDATE organization_memberships SET enabled=1 WHERE user_id=? AND organization_id='org-a'", (self.teamlead,))),
        ]
        for label, break_it, fix_it in mutations:
            break_it()
            await assert_denied_immediately(label)
            fix_it()
            restored = await self._plan([op])
            self.assertEqual(restored.status_code, 200, f"{label} 恢复后: {restored.text}")
            self.assertTrue(restored.json()["report"]["ok"], label)
            self.plans.clear()

    # ── AC-3：负向角色直写拒绝零变化与平台超管对照 ───────────────────────────

    async def test_ac3_negative_roles_direct_writes_rejected_zero_change_and_platform_admin_control(self):
        before = self._snapshot()
        ops = [
            {"op": "key.create", "team_id": "tm-a", "service_account": True},
            {"op": "key.create", "user_id": "u-a", "organization_id": "org-a"},
            {"op": "key.set_note", "id": "k-a-member", "note": "越权"},
            {"op": "key.revoke", "id": "k-a-member"},
        ]
        negatives = [
            ("no_binding_org_admin", self.no_binding_admin, "external", "no_binding"),
            ("ops", self.ops_id, "internal", "forbidden"),
            ("cost_admin", self.cost_id, "internal", "forbidden"),
            ("internal_readonly", self.readonly_id, "internal", "forbidden"),
            ("internal_member", self.intmember_id, "internal", "forbidden"),
            ("org_member_not_team_admin", self.member_a, "external", "out_of_scope"),
        ]
        for label, account_id, kind, expected_reason in negatives:
            self._as(account_id, kind)
            for op in ops:
                response = await self._plan([op])
                self.assertEqual(response.status_code, 403, (label, op, response.text))
                body = response.json()
                self.assertEqual(body.get("error"), "forbidden", (label, op))
                if expected_reason in ("no_binding", "out_of_scope"):
                    self.assertEqual(body.get("reason"), expected_reason, (label, op, body))
                self.assertIsNone(body.get("change_token"), (label, op))
                self.assertNotIn(APPLY_SECRET, response.text, (label, op))
            list_resp = await self.client.get("/api/keys")
            if label == "no_binding_org_admin":
                self.assertEqual(list_resp.status_code, 403, (label, list_resp.text))
                self.assertEqual(list_resp.json().get("reason"), "no_binding", "无绑定读取失败关闭")
            else:
                self.assertEqual(list_resp.status_code, 200, (label, list_resp.text))
            if label == "org_member_not_team_admin":
                visible_ids = {row["id"] for row in list_resp.json()["keys"]}
                self.assertIn("k-a-member", visible_ids, "绑定组织成员可见本组织密钥")
                self.assertNotIn("k-b-member", visible_ids, "绑定组织成员不见其他组织密钥")
        self.assertEqual(self._snapshot(), before, "负向角色拒绝零变化")
        self.assertEqual(len(self.admin_calls), 0, "负向角色不调用网关")
        self.assertEqual(self.gateway_reload.await_count, 0)

        # 平台超管全量对照：看全量密钥并可写不同组织密钥
        self._as(self.root_id, "internal")
        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        ids = {row["id"] for row in listed.json()["keys"]}
        self.assertTrue({"k-a-member", "k-b-member", "k-a-team-cross", "k-a-cross-team"}.issubset(ids))
        _, applied = await self._plan_and_apply([{"op": "key.set_note", "id": "k-b-member", "note": "平台超管改"}], expect_reauth=False)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(self._key_row("k-b-member")["note"], "平台超管改")

    # ── AC-3 Q7：密钥列表/详情读取裁剪与脱敏回归 ──────────────────────────────

    async def test_ac3_read_clipping_keys_masking_404_same_and_platform_admin_raw(self):
        self._as(self.admin_a)
        resp = await self.client.get("/api/keys")
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_sensitive(resp.text, "密钥列表")
        rows = {row["id"]: row for row in resp.json()["keys"]}
        self.assertNotIn("k-b-member", rows, "跨组织密钥不可见")
        self.assertNotIn("k-b-personal", rows, "跨组织个人密钥不可见")
        for visible in ("k-a-member", "k-a-cross-team", "k-a-cross-proj", "k-a-team-cross"):
            self.assertIn(visible, rows, "本组织可见密钥行仍在：" + visible)
        self.assertEqual(rows["k-a-cross-team"]["team_id"], None, "可见行清空范围外团队标识")
        self.assertEqual(rows["k-a-cross-team"]["project_id"], "p-a", "范围内项目标识保留")
        self.assertEqual(rows["k-a-cross-team"]["user_id"], "u-a", "user_id 保留")
        self.assertEqual(rows["k-a-cross-team"]["org_id"], "org-a")
        self.assertEqual(rows["k-a-cross-proj"]["team_id"], "tm-a", "范围内团队标识保留")
        self.assertIsNone(rows["k-a-cross-proj"]["project_id"], "可见行清空范围外项目标识")
        self.assertIsNone(rows["k-a-cross-proj"].get("default_project_id"), "可见行清空范围外默认项目标识")
        self.assertEqual(rows["k-a-team-cross"]["team_id"], None)
        self.assertEqual(rows["k-a-team-cross"]["subject_id"], "", "团队主体 subject_id 不残留范围外团队编号")
        self.assertIsNone(rows["k-a-team-cross"].get("subject_name"), "团队主体 subject_name 清空")
        self.assertIsNone(rows["k-a-team-cross"]["user_id"])
        for needle in ("tm-b", "p-b", "团队 B"):
            self.assertNotIn(needle, resp.text, "密钥列表不出现范围外团队/项目标识：" + needle)

        for key_id, expected_team, expected_project in (
            ("k-a-cross-team", None, "p-a"),
            ("k-a-cross-proj", "tm-a", None),
            ("k-a-team-cross", None, "p-a"),
        ):
            detail = await self.client.get("/api/keys/" + key_id)
            self.assertEqual(detail.status_code, 200, detail.text)
            key = detail.json()["key"]
            self.assertEqual(key.get("team_id"), expected_team, key_id)
            self.assertEqual(key.get("project_id"), expected_project, key_id)
            if key_id == "k-a-team-cross":
                self.assertEqual(key.get("subject_id"), "")
                self.assertIsNone(key.get("subject_name"))
            else:
                self.assertEqual(key.get("user_id"), "u-a", key_id + " 保留 user_id")
            self._assert_no_sensitive(detail.text, "密钥详情 " + key_id)
            for needle in ("tm-b", "p-b", "团队 B"):
                self.assertNotIn(needle, detail.text, f"{key_id} 不泄露范围外标识 {needle}")

        # 跨范围详情与不存在同 404 同提示
        cross = await self.client.get("/api/keys/k-b-member")
        ghost = await self.client.get("/api/keys/k-ghost-101")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(ghost.status_code, 404, ghost.text)
        self.assertEqual(cross.json(), ghost.json(), "跨范围密钥详情与不存在同 404 同提示")
        self.assertEqual(cross.json().get("error"), "key_not_found")

        # 平台超管原始展示
        self._as(self.root_id, "internal")
        root_resp = await self.client.get("/api/keys")
        self.assertEqual(root_resp.status_code, 200, root_resp.text)
        root_rows = {row["id"]: row for row in root_resp.json()["keys"]}
        self.assertEqual(root_rows["k-a-cross-team"]["team_id"], "tm-b")
        self.assertEqual(root_rows["k-a-cross-proj"]["project_id"], "p-b")
        self.assertEqual(root_rows["k-a-cross-proj"]["default_project_id"], "p-b")
        self.assertEqual(root_rows["k-a-team-cross"]["team_id"], "tm-b")
        self.assertEqual(root_rows["k-a-team-cross"]["subject_id"], "tm-b")
        self.assertEqual(root_rows["k-a-team-cross"]["subject_name"], "团队 B")
        self.assertIn("k-b-member", root_rows)
        root_detail = await self.client.get("/api/keys/k-a-team-cross")
        self.assertEqual(root_detail.status_code, 200, root_detail.text)
        self.assertEqual(root_detail.json()["key"]["team_id"], "tm-b")

    # ── AC-3 Q7：嵌套实体、计数、其它读取面与时间线裁剪回归 ─────────────────

    async def test_ac3_read_clipping_nested_entities_and_counts_and_other_read_surfaces(self):
        self._as(self.admin_a)

        # 用户列表/详情：组织、团队只留可见范围，密钥与计数按可见密钥重算并脱敏
        user_detail = await self.client.get("/api/users/u-a")
        self.assertEqual(user_detail.status_code, 200, user_detail.text)
        body = user_detail.json()
        self.assertEqual(body["user"]["org_ids"], ["org-a"], "用户详情组织只留可见绑定组织")
        self.assertEqual(body["user"]["team_ids"], ["tm-a"], "用户详情团队只留可见组织团队")
        keys = {row["id"]: row for row in body["keys"]}
        self.assertIn("k-a-cross-team", keys, "可见密钥集合不变")
        self.assertIn("k-a-cross-proj", keys)
        self.assertNotIn("k-b-personal", keys)
        self.assertIsNone(keys["k-a-cross-team"].get("team_id"), "用户详情内嵌密钥清空范围外团队")
        self.assertEqual(keys["k-a-cross-team"].get("subject_id"), "u-a", "持有人标识保留")
        self.assertIsNone(keys["k-a-cross-proj"].get("project_id"), "用户详情内嵌密钥清空范围外项目")
        self.assertEqual(body["user"]["key_count"], len(keys), "用户密钥计数按可见密钥重算")
        # #250（7ee80528）起用户/组织/Agent/影响面的 enabled_key_count 统一按可见密钥 status == "active" 行数口径；
        # 保留可见集合与范围裁剪断言，计数仍只统计本用户可见密钥集合内 active 行。
        self.assertEqual(
            body["user"]["enabled_key_count"],
            sum(1 for row in keys.values() if row.get("status") == "active"),
            "启用密钥计数按可见密钥 status==active 行数同口径（#250）",
        )
        for needle in ("org-b", "tm-b", "p-b", "团队 B", "外部组织"):
            self.assertNotIn(needle, user_detail.text, "用户详情不泄露范围外标识：" + needle)
        self._assert_no_sensitive(user_detail.text, "用户详情")

        user_list = await self.client.get("/api/users")
        self.assertEqual(user_list.status_code, 200, user_list.text)
        listed = {row["id"]: row for row in user_list.json()["users"]}
        self.assertEqual(listed["u-a"]["org_ids"], ["org-a"])
        self.assertEqual(listed["u-a"]["team_ids"], ["tm-a"])
        self.assertEqual(listed["u-a"]["key_count"], body["user"]["key_count"])
        for needle in ("org-b", "tm-b", "p-b", "团队 B", "外部组织"):
            self.assertNotIn(needle, user_list.text, "用户列表不泄露范围外标识：" + needle)

        # 组织/团队/项目详情内嵌密钥与计数按可见范围
        org_detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(org_detail.status_code, 200, org_detail.text)
        org_body = org_detail.json()
        org_keys = {row["id"]: row for row in org_body["keys"]}
        self.assertIn("k-a-cross-team", org_keys)
        self.assertIsNone(org_keys["k-a-cross-team"].get("team_id"))
        self.assertEqual(org_keys["k-a-cross-team"].get("subject_id"), "u-a")
        self.assertIsNone(org_keys["k-a-cross-proj"].get("project_id"))
        self.assertEqual(org_body["summary"]["key_count"], len(org_keys), "组织密钥计数按可见密钥")
        self.assertNotIn("org-b", org_detail.text.replace("org-a", ""), "组织详情不出现其他组织标识")
        self._assert_no_sensitive(org_detail.text, "组织详情")

        team_detail = await self.client.get("/api/teams/tm-a")
        self.assertEqual(team_detail.status_code, 200, team_detail.text)
        team_keys = {row["id"]: row for row in team_detail.json()["keys"]}
        self.assertIn("k-a-member", team_keys)
        self.assertNotIn("k-b-member", team_keys)
        for row in team_keys.values():
            self.assertNotIn(row.get("team_id"), ("tm-b",), "团队详情内嵌密钥不展示范围外团队")
        self._assert_no_sensitive(team_detail.text, "团队详情")

        project_detail = await self.client.get("/api/projects/p-a")
        self.assertEqual(project_detail.status_code, 200, project_detail.text)
        project_keys = {row["id"]: row for row in project_detail.json()["keys"]}
        self.assertIn("k-a-member", project_keys)
        self.assertNotIn("k-b-member", project_keys)
        self._assert_no_sensitive(project_detail.text, "项目详情")

        # 跨范围详情与不存在同 404 同响应
        for path, code in (
            ("/api/users/u-b", "user_not_found"),
            ("/api/organizations/org-b", "organization_not_found"),
            ("/api/teams/tm-b", "team_not_found"),
            ("/api/projects/p-b", "project_not_found"),
        ):
            cross = await self.client.get(path)
            ghost = await self.client.get(path.rsplit("/", 1)[0] + "/ghost-101")
            self.assertEqual(cross.status_code, 404, (path, cross.text))
            self.assertEqual(ghost.status_code, 404, (path, ghost.text))
            self.assertEqual(cross.json(), ghost.json(), f"{path} 跨范围与不存在同 404 同提示")
            self.assertEqual(cross.json().get("error"), code, path)

        # /api/quotas：key 作用域与可见密钥同集合，其他作用域按绑定范围裁剪
        quotas = await self.client.get("/api/quotas")
        self.assertEqual(quotas.status_code, 200, quotas.text)
        scopes = {(p["scope_kind"], p["scope_id"]) for p in quotas.json()["policies"]}
        self.assertIn(("key", "k-a-member"), scopes)
        self.assertNotIn(("key", "k-b-member"), scopes, "不可见密钥配额不返回")
        self.assertIn(("org", "org-a"), scopes)
        self.assertNotIn(("org", "org-b"), scopes, "范围外组织配额不返回")
        self.assertNotIn(("team", "tm-b"), scopes, "范围外团队配额不返回")
        self.assertNotIn(("project", "p-b"), scopes, "范围外项目配额不返回")

        # /api/changes：按 admin_org_ids 裁剪（org-a 与 org-a,org-b 可见；org-b 与团队生命周期不可见）
        changes = await self.client.get("/api/changes?limit=200")
        self.assertEqual(changes.status_code, 200, changes.text)
        change_ids = {row["change_id"] for row in changes.json()["changes"]}
        self.assertIn("c-101-a", change_ids)
        self.assertIn("c-101-ab", change_ids)
        self.assertNotIn("c-101-b", change_ids, "其他组织审计不可见")
        self.assertNotIn("c-101-team", change_ids, "团队生命周期审计 scope 空串不在本组织审计列表")
        self._assert_no_sensitive(changes.text, "变更记录")

        # /api/auth/events：仅管理员组织成员相关事件
        events = await self.client.get("/api/auth/events?limit=100")
        self.assertEqual(events.status_code, 200, events.text)
        actors = {item.get("actor_id") for item in events.json()["events"]}
        self.assertIn("u-a", actors)
        self.assertNotIn("u-b", actors, "非管理员绑定组织成员认证事件不可见")

        # /api/denied-requests 与 /api/usage/events：按组织范围裁剪
        denied = await self.client.get("/api/denied-requests?limit=100")
        self.assertEqual(denied.status_code, 200, denied.text)
        denied_ids = {row["request_id"] for row in denied.json()["rejected"]}
        self.assertIn("rej-101-a", denied_ids)
        self.assertNotIn("rej-101-b", denied_ids, "范围外被拒请求不可见")
        usage = await self.client.get("/api/usage/events?hours=24&limit=100")
        self.assertEqual(usage.status_code, 200, usage.text)
        usage_ids = {row["request_id"] for row in usage.json()["rows"]}
        self.assertIn("req-101-a", usage_ids)
        self.assertNotIn("req-101-b", usage_ids, "范围外用量事件不可见")

        # 详情时间线：变更与用量按管理组织过滤
        timeline = body.get("timeline") or []
        timeline_changes = {item.get("change_id") for item in timeline if item.get("source") == "change"}
        self.assertIn("c-101-user-a", timeline_changes)
        self.assertNotIn("c-101-user-b", timeline_changes, "用户详情时间线不含范围外变更")
        timeline_usage = {item.get("request_id") for item in timeline if item.get("source") == "usage"}
        self.assertIn("req-101-a", timeline_usage)
        self.assertNotIn("req-101-b", timeline_usage, "用户详情时间线不含范围外用量")

        key_detail = await self.client.get("/api/keys/k-a-member")
        self.assertEqual(key_detail.status_code, 200, key_detail.text)
        key_changes = {
            item.get("change_id")
            for item in key_detail.json()["timeline"]
            if item.get("source") == "change"
        }
        self.assertIn("c-101-a", key_changes)
        self.assertNotIn("c-101-b", key_changes, "密钥详情时间线不含范围外组织变更")
        self.assertNotIn("c-101-key-cross", key_changes, "密钥详情时间线按 scope 过滤范围外变更")

        # 平台超管全量对照
        self._as(self.root_id, "internal")
        root_changes = {row["change_id"] for row in (await self.client.get("/api/changes?limit=200")).json()["changes"]}
        self.assertTrue({"c-101-a", "c-101-b", "c-101-ab"}.issubset(root_changes))
        root_usage = (await self.client.get("/api/usage/events?hours=24&limit=100")).json()["rows"]
        self.assertEqual({row["request_id"] for row in root_usage}, {"req-101-a", "req-101-b"})
        root_events = (await self.client.get("/api/auth/events?limit=100")).json()["events"]
        self.assertTrue({"u-a", "u-b"}.issubset({item.get("actor_id") for item in root_events}))
        root_denied = (await self.client.get("/api/denied-requests?limit=100")).json()["rejected"]
        self.assertEqual({row["request_id"] for row in root_denied}, {"rej-101-a", "rej-101-b"})
        root_detail = await self.client.get("/api/users/u-a")
        root_changes_tl = {
            item.get("change_id") for item in root_detail.json()["timeline"] if item.get("source") == "change"
        }
        self.assertIn("c-101-user-a", root_changes_tl)
        self.assertNotIn("c-101-user-b", root_changes_tl, "平台超管时间线按实体 id 匹配")
        root_key_detail = await self.client.get("/api/keys/k-a-member")
        root_key_tl = {
            item.get("change_id") for item in root_key_detail.json()["timeline"] if item.get("source") == "change"
        }
        self.assertIn("c-101-a", root_key_tl)
        self.assertIn("c-101-key-cross", root_key_tl, "平台超管时间线不按组织范围裁剪")

    # ── AC-4：非法组合预览拒绝、零落库、整单原子 ─────────────────────────────

    async def test_ac4_illegal_combinations_preview_rejected_zero_persistence_no_plan_no_secret_and_atomic(self):
        before = self._write_state()
        self._as(self.admin_a)

        # 管理面前置拒绝（不存在/归属不一致/缺失成员关系/跨组织项目）：不签发 change_token、不写计划表
        management_rejects = [
            {"op": "key.create", "team_id": "tm-ghost-101", "service_account": True},
            {"op": "key.create", "team_id": "tm-b", "service_account": True},
            {"op": "key.create", "user_id": "u-ghost-101", "organization_id": "org-a"},
            {"op": "key.create", "user_id": "u-b", "organization_id": "org-a"},
            {"op": "key.create", "user_id": "u-a-notm", "team_id": "tm-a", "organization_id": "org-a"},
            {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
             "project_id": "p-ghost-101"},
            {"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
             "project_id": "p-b"},
            {"op": "key.create", "agent_id": "a-a", "organization_id": "org-b"},
        ]
        for op in management_rejects:
            self.plans.clear()
            response = await self._plan([op])
            self.assertEqual(response.status_code, 403, (op, response.text))
            self.assertIsNone(response.json().get("change_token"), op)
            self.assertEqual(len(self.plans), 0, op)
            self.assertNotIn(APPLY_SECRET, response.text, op)

        # 范围内已停用/非法组合交网关拒绝：可读原因、无 token、不写计划表、零落库、无明文
        gateway_rejects = [
            ({"op": "key.create", "user_id": "u-off", "organization_id": "org-a"}, "用户已停用"),
            ({"op": "key.create", "user_id": "u-a-od", "organization_id": "org-a"}, "成员关系已停用"),
            ({"op": "key.create", "user_id": "u-a", "team_id": "tm-a", "organization_id": "org-a",
              "project_id": "p-a-off"}, "项目已停用"),
            ({"op": "key.create", "team_id": "tm-a-off", "service_account": True}, "团队已停用"),
            ({"op": "key.create", "agent_id": "a-off", "organization_id": "org-a"}, "Agent 已停用或被隔离"),
            ({"op": "key.create", "agent_id": "a-kill", "organization_id": "org-a"}, "Agent 已停用或被隔离"),
            ({"op": "key.create", "agent_id": "a-ghost-101", "organization_id": "org-a"}, "Agent 不存在"),
            ({"op": "key.create", "service_account": True, "user_id": "u-a", "team_id": "tm-a",
              "organization_id": "org-a"}, "服务账号密钥必须指定 team_id，且 user_id 必须为空"),
        ]
        for op, expected in gateway_rejects:
            self.plans.clear()
            calls_before = len(self.admin_calls)
            response = await self._plan([op], reason="非法组合：" + expected)
            self.assertEqual(response.status_code, 200, (op, response.text))
            body = response.json()
            self.assertFalse(body["report"]["ok"], (op, body))
            self.assertIn(expected, "；".join(body["report"].get("errors") or []), (op, body))
            self.assertIsNone(body.get("change_token"), op)
            self.assertEqual(len(self.plans), 0, op)
            self.assertNotIn("secret", body, op)
            self.assertNotIn(APPLY_SECRET, response.text, op)
            self.assertEqual(len(self.admin_calls), calls_before + 1, op)
            self.assertTrue(self.admin_calls[-1]["plan"], op)
            self.assertEqual(self._write_state(), before, f"非法组合零变化：{expected}")

        # 整单原子：一条合法 + 一条非法 → 预览整单拒绝不写计划表；预览后停用 → 应用整单拒绝零落库
        self.plans.clear()
        mixed = [
            {"op": "key.create", "team_id": "tm-a", "service_account": True},
            {"op": "key.create", "user_id": "u-a", "organization_id": "org-a"},
        ]
        plan = await self._plan(mixed, reason="整单原子")
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        token = body["change_token"]
        self.assertTrue(token)
        keys_before = self._key_rows()
        audit_before = self._audit_rows()
        issued = await self._reauth(token)
        self.assertEqual(issued.status_code, 200, issued.text)
        # 预览后目标用户被停用：应用时整单拒绝，合法那条也不落库
        self._keys_exec("UPDATE users SET enabled=0, status='disabled' WHERE id='u-a'")
        applied = await self._apply(token, issued.json()["reauth_token"])
        self.assertEqual(applied.status_code, 422, applied.text)
        applied_body = applied.json()
        self.assertFalse(applied_body["report"]["ok"], applied_body)
        self.assertIn("用户已停用", "；".join(applied_body["report"].get("errors") or []))
        self.assertNotIn("secret", applied_body)
        self.assertEqual(self._key_rows(), keys_before, "整单原子：合法操作也不部分生效")
        self.assertEqual(self._audit_rows(), audit_before, "整单拒绝不写成功审计")
        self.assertEqual(len(self.plans), 1, "失败应用不消耗计划令牌")
        self.assertTrue(self.admin_calls[-1]["plan"] is False)

        # 预览阶段的混合非法组合同样整单拒绝
        self._keys_exec("UPDATE users SET enabled=1, status='active' WHERE id='u-a'")
        self.plans.clear()
        mixed_invalid = [
            {"op": "key.create", "team_id": "tm-a", "service_account": True},
            {"op": "key.create", "user_id": "u-off", "organization_id": "org-a"},
        ]
        rejected = await self._plan(mixed_invalid, reason="混合非法预览")
        self.assertEqual(rejected.status_code, 200, rejected.text)
        rejected_body = rejected.json()
        self.assertFalse(rejected_body["report"]["ok"])
        self.assertIsNone(rejected_body.get("change_token"))
        self.assertEqual(len(self.plans), 0, "预览非法不写计划表")
        self.assertEqual(self._key_rows(), keys_before, "预览非法零落库")
        self.assertEqual(self._audit_rows(), audit_before)
        self.assertNotIn(APPLY_SECRET, rejected.text)

    # ── AC-4 Q3：旧身份库绑定角色 503 与平台超管网关路径 ─────────────────────

    async def test_ac4_q3_old_identity_db_binding_role_503_migration_and_platform_admin_gateway_path(self):
        partial = self.keys_partial
        # 记录老库结构与字节指纹，验证不自动迁移
        def schema_and_bytes():
            conn = sqlite3.connect(partial)
            try:
                tables = sorted(
                    row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                )
                cols = sorted(row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)"))
            finally:
                conn.close()
            return tables, cols, partial.read_bytes()

        before_schema = schema_and_bytes()

        with mock.patch.object(self.main_module(), "KEYS_DB", str(partial)):
            self._as(self.admin_a)
            # 读接口既有 503 detail（同口径对照）
            listing = await self.client.get("/api/keys")
            self.assertEqual(listing.status_code, 503, listing.text)
            self.assertEqual(listing.json().get("error"), "identity_model_not_ready")
            read_detail = listing.json().get("detail") or ""
            self.assertIn("身份库还没有新身份模型表/列", read_detail)
            self.assertIn("migrate --keys", read_detail)

            # 绑定角色密钥写：管理面写前失败关闭 503，detail 与读接口一致
            write_ops = [
                {"op": "key.create", "user_id": "u-a", "organization_id": "org-a"},
                {"op": "key.create", "team_id": "tm-a", "service_account": True},
                {"op": "key.set_note", "id": "k-a-member", "note": "旧库写"},
                {"op": "key.revoke", "id": "k-a-member"},
                {"op": "key.delete", "id": "k-a-member"},
            ]
            for op in write_ops:
                self.plans.clear()
                calls_before = len(self.admin_calls)
                response = await self._plan([op], reason="旧库密钥写")
                self.assertEqual(response.status_code, 503, (op, response.text))
                body = response.json()
                self.assertEqual(body.get("error"), "identity_model_not_ready", op)
                self.assertEqual(body.get("detail"), read_detail, "detail 与读接口同口径")
                self.assertIn("先运行 admin migrate --keys <path> 补齐", body.get("detail") or "")
                self.assertIsNone(body.get("change_token"), op)
                self.assertNotIn("secret", body, op)
                self.assertNotIn(APPLY_SECRET, response.text, op)
                self.assertEqual(len(self.plans), 0, op)
                self.assertEqual(len(self.admin_calls), calls_before, f"{op}: 旧库写前拒绝不调网关")
            self.assertEqual(schema_and_bytes(), before_schema, "旧库不自动迁移、零变化")

            # 同口径对照：user 写前拒绝 detail 与密钥写 detail 一致（用具备 user.write 的平台超管）
            self._as(self.root_id, "internal")
            user_write_plan = await self.client.post(
                "/api/change/plan",
                json={
                    "ops": [{
                        "op": "user.upsert", "id": "u-new", "kind": "internal", "login_name": "new101",
                        "display_name": "New 101", "status": "active", "enabled": True,
                    }],
                    "reason": "旧库用户写",
                },
            )
            self.assertEqual(user_write_plan.status_code, 503, user_write_plan.text)
            self.assertEqual(user_write_plan.json().get("error"), "identity_model_not_ready")
            self.assertEqual(user_write_plan.json().get("detail"), read_detail, "detail 与 user 写前拒绝一致")

            # 平台超管路径不变：仍进入网关并返回既有网关报告错误，不由管理面 503 拦截
            self._as(self.root_id, "internal")
            self.plans.clear()
            calls_before = len(self.admin_calls)
            root_plan = await self._plan(
                [{"op": "key.create", "user_id": "u-a", "organization_id": "org-a"}], reason="旧库平台超管"
            )
            self.assertEqual(root_plan.status_code, 200, root_plan.text)
            root_body = root_plan.json()
            self.assertFalse(root_body["report"]["ok"], root_body)
            self.assertNotIn("identity_model_not_ready", json.dumps(root_body, ensure_ascii=False))
            self.assertIn("admin migrate --keys", "；".join(root_body["report"].get("errors") or []))
            self.assertIsNone(root_body.get("change_token"))
            self.assertEqual(len(self.plans), 0)
            self.assertEqual(len(self.admin_calls), calls_before + 1, "平台超管仍由网关校验")
            self.assertTrue(self.admin_calls[-1]["plan"])
            self.assertNotIn("secret", root_body)
            self.assertNotIn(APPLY_SECRET, root_plan.text)
            self.assertEqual(schema_and_bytes(), before_schema, "旧库不自动迁移")


if __name__ == "__main__":
    unittest.main()
