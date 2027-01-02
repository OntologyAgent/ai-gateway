"""#480 组织目录与详情全貌：测试方案配套失败测试（先失败；只写测试与夹具，不改实现）。

测试方案：docs/test/480-组织目录与详情全貌.md
覆盖 AC-1 至 AC-4 与已知风险：
- AC-1 目录六项（成员/密钥启用中与合计/团队/项目/近 30 天调用量/配额余量）、页面与对话同值同空态、
  配额未配置与算不出来区分、/api/quotas 增量字段与旧契约保留；
- AC-2 详情概览与清单一致、团队行/项目行计数、模型上限三态、近 7 天趋势与 aggregate 一致、
  组织时间线按角色审计分类裁剪且无认证事件；
- AC-3 对话 list_organizations 与 organization_detail 与页面逐项一致、统一未找到、不含联系人/时间线/
  明文哈希口令令牌、/api/chat/info 动态工具清单、A2UI 表格/概览/趋势由后端结果生成；
- AC-4 四角色与绑定范围裁剪、无绑定/失效绑定目录空与详情未找到、跨组织与不存在同响应、
  密钥计数与内嵌清单沿用 #143 key_row_visible 与可见计数不泄露隐藏条目；
- 已知风险：共享时间线回归用户/团队/项目/密钥/Agent 详情、旧库 503 identity_model_not_ready、
  旧库缺 organizations.models 列、目录多组织聚合无逐组织 N+1 查询。

夹具全部为临时 SQLite（TemporaryDirectory 自清）与明显测试哨兵；不读取 .local/ 或 keys/；
时间相对当前 UTC 生成，不写死绝对日期；断言不硬编码易漂移的全局计数。
"""

from __future__ import annotations

import hashlib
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
from server.system import catalog_governance as governance
from tests.backend.portal_fixture import PASSWORD, PortalTestBase, expected_chat_tool_count

CONTACT_NAME = "组织联系人480"
CONTACT_EMAIL = "contact-480@example.invalid"
PASSWORD_SENTINEL = "PASSWORD-SENTINEL-480"
TIMELINE_AUTH_DETAIL_SENTINEL = "AUTH-DETAIL-SENTINEL-480"
# F-1 契约用例：固定非整分钟时刻与对应用量日（用于精确推导未舍入的预计耗尽时间）
F1_FIXED_NOW = datetime(2026, 12, 15, 10, 7, 31, 250000, tzinfo=timezone.utc)
F1_ROUTE_NOW = datetime(2026, 12, 15, 10, 7, 31, tzinfo=timezone.utc)
F1_USAGE_DAY = "2026-12-15"
F1_EXPECTED_EXHAUST_AT = "2026-12-15T20:15:02Z"
USAGE_DAILY_REQUIRED_COLUMNS = ("day", "org_id", "model", "calls", "tokens_in", "tokens_out", "cached_tokens")

IDENTITY_DDL_TEMPLATE = """
CREATE TABLE organizations (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
    name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT{models}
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
    team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
);
CREATE TABLE team_memberships (
    team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
    enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id)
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
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL, enabled INTEGER NOT NULL,
    key_prefix TEXT, expires_at TEXT, created_at TEXT, note TEXT, allowed_models TEXT,
    blocked INTEGER NOT NULL DEFAULT 0,
    user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
    is_service_account INTEGER NOT NULL DEFAULT 0,
    default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, metadata TEXT
);
"""


def _hash(label: str) -> str:
    return hashlib.sha256(f"sk-480-{label}".encode("utf-8")).hexdigest()


class OrgOverview480Base(PortalTestBase):
    """临时身份库/登记库/用量库 + 多组织、多状态密钥、审计与事件数据。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.now = datetime.now(timezone.utc)
        self.today = self.now.date()
        self.expired_at = (self.now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.created_at = (self.now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.hashes: dict[str, str] = {}
        # F-1 实现已撤销整点舍入：预计耗尽时间随机读取时刻变化（剩余/已用倍数放大）。
        # 冻结治理模块时钟，让同一用例内多次读取按同一 now 计算，断言稳定可复现。
        self._governance_clock = self._freeze_governance_clock(self.now)
        self._governance_clock.start()
        self._rebuild_identity_db()
        self._ensure_registry_changes()
        self._ensure_usage_events()

    async def asyncTearDown(self) -> None:
        self._governance_clock.stop()
        await super().asyncTearDown()

    def _freeze_governance_clock(self, fixed: datetime):
        """把配额预计耗尽估算使用的治理模块时钟冻结到固定时刻。"""
        real_datetime = governance.datetime

        class _FrozenDatetime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    return fixed.replace(tzinfo=None)
                return fixed.astimezone(tz)

        return mock.patch.object(governance, "datetime", _FrozenDatetime)

    # ── 夹具：身份库 ────────────────────────────────────────────────────────

    def _rebuild_identity_db(self, *, with_models: bool = True) -> None:
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            DROP TABLE IF EXISTS virtual_keys;
            DROP TABLE IF EXISTS team_memberships;
            DROP TABLE IF EXISTS projects;
            DROP TABLE IF EXISTS teams;
            DROP TABLE IF EXISTS organization_memberships;
            DROP TABLE IF EXISTS users;
            DROP TABLE IF EXISTS agents;
            DROP TABLE IF EXISTS organizations;
            DROP TABLE IF EXISTS dictionary_entries;
            """
        )
        conn.executescript(IDENTITY_DDL_TEMPLATE.format(models=", models TEXT" if with_models else ""))
        if with_models:
            conn.executemany(
                "INSERT INTO organizations VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    ("org-a", "t1", "internal", 1, "研发", "CC-A", CONTACT_NAME, CONTACT_EMAIL,
                     json.dumps(["m-alpha"])),
                    ("org-b", "t1", "external", 1, "外部", "CC-B", "外部联系人", "b-480@example.invalid", None),
                    ("org-c", "t1", "external", 1, "无用量组织", None, None, None, None),
                ],
            )
        else:
            conn.executemany(
                "INSERT INTO organizations VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("org-a", "t1", "internal", 1, "研发", "CC-A", CONTACT_NAME, CONTACT_EMAIL),
                    ("org-b", "t1", "external", 1, "外部", "CC-B", "外部联系人", "b-480@example.invalid"),
                    ("org-c", "t1", "external", 1, "无用量组织", None, None, None),
                ],
            )
        conn.executemany(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [
                ("sub-a", "t1", "internal", "alice", "alice", "alice", 1, "active"),
                ("sub-a-disabled", "t1", "internal", "dave", "dave", "dave", 1, "active"),
                ("sub-a-off", "t1", "internal", "off", "off", "off", 0, "disabled"),
                ("sub-b", "t1", "internal", "bob", "bob", "bob", 1, "active"),
            ],
        )
        conn.executemany(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
            [
                ("sub-a", "org-a", "org_member", 1),
                ("sub-a-disabled", "org-a", "org_member", 0),
                ("sub-b", "org-b", "org_member", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                ("tm-a", "t1", "org-a", "团队 A", None, None, 1),
                ("tm-a-off", "t1", "org-a", "团队 A 停用", None, None, 0),
                ("tm-b", "t1", "org-b", "团队 B", None, None, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            [
                ("tm-a", "sub-a", "admin", 1),
                ("tm-a", "sub-a-disabled", "user", 0),
                ("tm-b", "sub-b", "user", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                ("p-a", "t1", "tm-a", "proj-a", "项目 A", None, 1),
                ("p-a-off", "t1", "tm-a", "proj-a-off", "项目 A 停用", None, 0),
                ("p-b", "t1", "tm-b", "proj-b", "项目 B", None, 1),
            ],
        )
        conn.execute("INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES ('ag-480','t1','Agent 480',1,0)")
        key_specs = [
            # id, enabled, expires_at, blocked, user_id, org_id, team_id, project_id
            ("k-a", 1, None, 0, "sub-a", "org-a", "tm-a", "p-a"),
            ("k-a-off", 0, None, 0, "sub-a", "org-a", "tm-a", "p-a"),
            ("k-a-expired", 1, self.expired_at, 0, "sub-a", "org-a", "tm-a", "p-a"),
            ("k-a-blocked", 1, None, 1, "sub-a", "org-a", "tm-a", "p-a"),
            ("k-a-suboff", 1, None, 0, "sub-a-off", "org-a", "tm-a", "p-a"),
            ("k-a-team", 1, None, 0, None, None, "tm-a", "p-a"),
            ("k-a-poff", 1, None, 0, "sub-a", "org-a", "tm-a", "p-a-off"),
            ("k-b", 1, None, 0, "sub-b", "org-b", "tm-b", "p-b"),
            ("k-b-off", 0, None, 0, "sub-b", "org-b", "tm-b", "p-b"),
            ("k-null", 1, None, 0, "sub-a", None, None, None),
        ]
        for key_id, enabled, expires_at, blocked, user_id, org_id, team_id, project_id in key_specs:
            digest = _hash(key_id)
            self.hashes[key_id] = digest
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, "
                "created_at, blocked, user_id, organization_id, team_id, project_id, agent_id, is_service_account) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,0)",
                (key_id, "t1", digest, enabled, "agw-480-" + key_id, expires_at, self.created_at,
                 blocked, user_id, org_id, team_id, project_id),
            )
        conn.commit()
        conn.close()

    def _ensure_registry_changes(self) -> None:
        conn = sqlite3.connect(self.registry)
        conn.execute("DROP TABLE IF EXISTS admin_changes")
        conn.execute(
            "CREATE TABLE admin_changes ("
            "change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, source_ip TEXT NOT NULL DEFAULT '', "
            "reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]', "
            "category TEXT NOT NULL DEFAULT 'config', scope TEXT, detail TEXT NOT NULL DEFAULT '', "
            "changes_json TEXT NOT NULL DEFAULT '[]')"
        )
        conn.commit()
        conn.close()

    def _ensure_usage_events(self) -> None:
        conn = sqlite3.connect(self.usage)
        conn.execute("DROP TABLE IF EXISTS usage_events")
        conn.execute(
            "CREATE TABLE usage_events ("
            "request_id TEXT, ts TEXT, user_id TEXT, org_id TEXT, team_id TEXT, project_id TEXT, "
            "agent_id TEXT, virtual_key_id TEXT, model TEXT, status_code INTEGER, "
            "tokens_in INTEGER, tokens_out INTEGER)"
        )
        conn.commit()
        conn.close()

    def _write_old_models_db(self, path: Path) -> None:
        """完整身份表但缺 organizations.models 列（旧库未迁移模型上限）。"""
        conn = sqlite3.connect(path)
        conn.executescript(IDENTITY_DDL_TEMPLATE.format(models=""))
        conn.executemany(
            "INSERT INTO organizations VALUES (?,?,?,?,?,?,?,?)",
            [("org-m", "t1", "internal", 1, "旧库组织", None, CONTACT_NAME, CONTACT_EMAIL)],
        )
        conn.executemany(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [("u-m", "t1", "internal", "m", "m", "m", 1, "active")],
        )
        conn.execute("INSERT INTO organization_memberships VALUES ('u-m','org-m','org_admin',1)")
        conn.execute("INSERT INTO teams VALUES ('tm-m','t1','org-m','团队 M',NULL,NULL,1)")
        conn.execute("INSERT INTO team_memberships VALUES ('tm-m','u-m','admin',1)")
        conn.execute("INSERT INTO projects VALUES ('p-m','t1','tm-m','proj-m','项目 M',NULL,1)")
        digest = _hash("k-m")
        self.hashes["k-m"] = digest
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at, "
            "blocked, user_id, organization_id, team_id, project_id) "
            "VALUES ('k-m','t1',?,1,'agw-480-k-m',NULL,?,0,'u-m','org-m','tm-m','p-m')",
            (digest, self.created_at),
        )
        conn.commit()
        conn.close()

    # ── 夹具助手 ────────────────────────────────────────────────────────────

    def _usage_db_missing_column(self, column: str) -> Path:
        """临时用量库副本：缺一个 usage_daily 必需列（org_id 在主键内，重建表省略该列）。"""
        if column not in USAGE_DAILY_REQUIRED_COLUMNS:
            raise ValueError(column)
        target = Path(self.tmp.name) / f"usage-missing-{column}-480.db"
        shutil.copy(self.usage, target)
        conn = sqlite3.connect(target)
        try:
            if column == "org_id":
                conn.executescript(
                    """
                    ALTER TABLE usage_daily RENAME TO usage_daily_full;
                    CREATE TABLE usage_daily (
                        day TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                        virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
                        status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
                        tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                        not_captured INTEGER, last_ts TEXT
                    );
                    INSERT INTO usage_daily SELECT day, org_kind, project_id, application_id,
                        virtual_key_id, model, provider, endpoint_id, status_code, calls, failed,
                        rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts
                    FROM usage_daily_full;
                    DROP TABLE usage_daily_full;
                    """
                )
            else:
                conn.execute(f"ALTER TABLE usage_daily DROP COLUMN {column}")
            conn.commit()
        finally:
            conn.close()
        return target

    def _usage_db_corrupt(self) -> Path:
        target = Path(self.tmp.name) / "usage-corrupt-480.db"
        target.write_text("not a sqlite database", encoding="utf-8")
        return target

    def _write_f1_fixed_usage_db(self) -> Path:
        """F-1 固定时刻用量库：org-a 当天 calls=5（对 day 周期 max_requests=10 推导未舍入耗尽时刻）。"""
        target = Path(self.tmp.name) / "usage-f1-fixed-480.db"
        conn = sqlite3.connect(target)
        try:
            conn.executescript(
                """
                CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE usage_daily (
                    day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                    virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
                    status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
                    tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                    not_captured INTEGER, last_ts TEXT,
                    PRIMARY KEY(day, org_id, org_kind, project_id, application_id,
                                virtual_key_id, model, provider, endpoint_id, status_code)
                );
                INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
                """
            )
            conn.execute(
                "INSERT INTO usage_daily VALUES (?, 'org-a', 'internal', 'p-a', '', 'k-a', 'm-alpha', "
                "'p-a', 'e-alpha-chat', 200, 5, 0, 0, 50, 20, 0, 0, ?)",
                (F1_USAGE_DAY, F1_USAGE_DAY + "T08:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()
        return target

    def _registry_copy_with_org_a_day_policy(self) -> Path:
        target = Path(self.tmp.name) / "registry-f1-fixed-480.db"
        shutil.copy(self.registry, target)
        conn = sqlite3.connect(target)
        try:
            conn.execute(
                "UPDATE quota_policies SET period='day', max_amount_micros=NULL, max_tokens=NULL, "
                "max_requests=10 WHERE scope_kind='org' AND scope_id='org-a'"
            )
            conn.commit()
        finally:
            conn.close()
        return target

    def _new_external_account(self, login: str) -> str:
        account, invite = self.store.create_account(login, "external", login, created_by=self.root_id)
        self.store.accept_invite(invite["token"], PASSWORD)
        return account["id"]

    def _add_team_member(self, team_id: str, user_id: str, role: str = "user", enabled: int = 1) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            (team_id, user_id, role, enabled),
        )
        conn.commit()
        conn.close()

    def _insert_key(
        self,
        key_id: str,
        *,
        user_id: str | None = None,
        organization_id: str | None = None,
        team_id: str | None = None,
        project_id: str | None = None,
        default_project_id: str | None = None,
        agent_id: str | None = None,
        enabled: int = 1,
    ) -> None:
        digest = _hash(key_id)
        self.hashes[key_id] = digest
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at, "
            "blocked, user_id, organization_id, team_id, project_id, agent_id, is_service_account, "
            "default_project_id) VALUES (?,?,?,?,?,NULL,?,0,?,?,?,?,?,0,?)",
            (key_id, "t1", digest, enabled, "agw-480-" + key_id, self.created_at,
             user_id, organization_id, team_id, project_id, agent_id, default_project_id),
        )
        conn.commit()
        conn.close()

    def _bind(self, account_id: str, org_id: str = "org-a", role: str = "org_admin") -> str:
        self.add_membership(account_id, org_id, role)
        return account_id

    def _chat_run(self, name: str, args: dict, role: str, account_id: str) -> dict:
        return chat_routes.run_tool(name, args, role=role, account_id=account_id)

    def _chat_dispatch_ctx(self, name: str, args: dict, role: str | None, account_id: str) -> dict:
        return chat_tools.dispatch(name, args, role=role, ctx={"account_id": account_id, "role": role})

    def _ts(self, seconds_ago: int) -> str:
        return (self.now - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _insert_change(
        self, change_id: str, category: str, targets: list[str], scope: str | None, seconds_ago: int
    ) -> None:
        items = [{"op": "provider.upsert", "id": target} for target in targets]
        conn = sqlite3.connect(self.registry)
        conn.execute(
            "INSERT INTO admin_changes (change_id, ts, actor, source_ip, reason, result, ops_json, "
            "category, scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (change_id, self._ts(seconds_ago), "root", "127.0.0.1", "测试变更", "applied",
             json.dumps([{"op": "provider.upsert"}], ensure_ascii=False), category, scope, "",
             json.dumps(items, ensure_ascii=False)),
        )
        conn.commit()
        conn.close()

    def _insert_auth_event(
        self, event: str, actor_id: str, target_account_id: str, seconds_ago: int,
        detail: str | None = None,
    ) -> None:
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO admin_auth_events (ts, event, actor_id, target_account_id, login_name, source_ip, "
            "user_agent, method, result, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (self._ts(seconds_ago), event, actor_id, target_account_id, "sub-a", "127.0.0.1",
             "test-agent", "password", "success", detail),
        )
        conn.commit()
        conn.close()

    def _insert_usage_event(self, request_id: str, seconds_ago: int, **columns) -> None:
        payload = {
            "request_id": request_id,
            "ts": self._ts(seconds_ago),
            "user_id": None,
            "org_id": None,
            "team_id": None,
            "project_id": None,
            "agent_id": None,
            "virtual_key_id": None,
            "model": "m-alpha",
            "status_code": 200,
            "tokens_in": 10,
            "tokens_out": 5,
        }
        payload.update(columns)
        conn = sqlite3.connect(self.usage)
        conn.execute(
            "INSERT INTO usage_events (request_id, ts, user_id, org_id, team_id, project_id, agent_id, "
            "virtual_key_id, model, status_code, tokens_in, tokens_out) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            tuple(payload[name] for name in (
                "request_id", "ts", "user_id", "org_id", "team_id", "project_id", "agent_id",
                "virtual_key_id", "model", "status_code", "tokens_in", "tokens_out",
            )),
        )
        conn.commit()
        conn.close()

    # ── 断言助手 ────────────────────────────────────────────────────────────

    def _assert_no_secret_material(
        self, text: str, *, allow_contact: bool = False, label: str = ""
    ) -> None:
        for key_id, digest in self.hashes.items():
            self.assertNotIn(digest, text, f"{label} 响应包含密钥哈希哨兵（{key_id}）")
        # key_prefix 是 #144/#246 既有脱敏展示前缀契约（/api/keys/{id} 与列表同值），不属敏感材料；
        # 真敏感字段名仍禁止。
        for forbidden in ("key_hash", "password", "reauth_token", "secret", "key_plaintext"):
            self.assertIsNone(
                re.search(r'"' + re.escape(forbidden) + r'"\s*:', text),
                f"{label} 响应包含敏感字段名 {forbidden}",
            )
        self.assertNotIn(PASSWORD_SENTINEL, text, f"{label} 响应包含口令哨兵")
        self.assertNotIn(TIMELINE_AUTH_DETAIL_SENTINEL, text, f"{label} 响应包含认证明细哨兵")
        if not allow_contact:
            self.assertNotIn(CONTACT_EMAIL, text, f"{label} 响应包含联系人邮箱")
            self.assertNotIn(CONTACT_NAME, text, f"{label} 响应包含联系人姓名")

    @staticmethod
    def _parse_ts(value: str) -> datetime:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

    # 同源配额读取间只允许秒级差异；实现已撤销整点舍入，时钟在用例内冻结（F-1），
    # 这里保留数秒容差同时仍能拦住整点舍入（30 分钟级偏差）。
    EXPECTED_EXHAUST_TOLERANCE_SECONDS = 5

    def _assert_quota_policy_matches(self, policy: dict | None, expected: dict, label: str = "") -> None:
        self.assertIsInstance(policy, dict, "配额状态 ok 时必须带 policy" if not label else label)
        if not isinstance(policy, dict):
            return
        for field in (
            "period", "max_amount_micros", "max_tokens", "max_requests", "rpm", "tpm", "concurrency",
            "limit_mode", "overage_action", "reason", "usage", "used_percent", "remaining", "over_by",
            "expected_exhaust_dimension",
        ):
            self.assertIn(field, policy, (label, field))
            self.assertEqual(policy.get(field), expected.get(field), (label, field))
        self.assertIn("expected_exhaust_at", policy, label)
        if expected.get("expected_exhaust_at") is None:
            self.assertIsNone(policy.get("expected_exhaust_at"), label)
        else:
            self.assertIsNotNone(policy.get("expected_exhaust_at"), label)
            delta = abs(
                (self._parse_ts(policy["expected_exhaust_at"]) - self._parse_ts(expected["expected_exhaust_at"]))
                .total_seconds()
            )
            self.assertLessEqual(
                delta, self.EXPECTED_EXHAUST_TOLERANCE_SECONDS,
                f"{label} 预计耗尽时间在同源计算间只允许秒级差异（实际 {delta}s）",
            )

    def _assert_quota_matches(self, actual: dict, expected: dict, label: str = "") -> None:
        """整对象比对 quota{status,reason,reason_text,policy}：除 expected_exhaust_at 外逐字段精确等值。"""
        self.assertIsInstance(actual, dict, label)
        for field in ("status", "reason", "reason_text"):
            self.assertEqual(actual.get(field), expected.get(field), (label, "quota." + field))
        actual_policy = actual.get("policy")
        expected_policy = expected.get("policy")
        if expected.get("status") == "ok":
            self._assert_quota_policy_matches(actual_policy, expected_policy or {}, label)
        elif expected_policy is None:
            self.assertIsNone(actual_policy, label)
        else:
            self.assertIsInstance(actual_policy, dict, label)
            if not isinstance(actual_policy, dict):
                return
            for field, value in expected_policy.items():
                self.assertEqual(actual_policy.get(field), value, (label, "quota.policy." + field))

    def _assert_quota_policy_unavailable(
        self,
        policy: dict | None,
        expected_limits: dict | None = None,
        *,
        reason: str = "usage_summary_not_ready",
        reason_tokens: tuple[str, ...] = ("admin migrate --usage",),
        label: str = "",
    ) -> None:
        """F-2 失败关闭：上限保留、用量相关字段全 null、不伪造 0，并带可读原因。"""
        if not isinstance(policy, dict):
            self.fail(f"{label} 配额不可算时必须保留策略上限对象：{policy!r}")
        if expected_limits is not None:
            for field in ("max_amount_micros", "max_tokens", "max_requests"):
                self.assertEqual(policy.get(field), expected_limits.get(field), (label, field))
        else:
            for field in ("max_amount_micros", "max_tokens", "max_requests"):
                self.assertIn(field, policy, (label, field))
        self.assertEqual(policy.get("usage_status"), "unavailable", label)
        self.assertEqual(policy.get("usage_reason"), reason, label)
        reason_text = str(policy.get("usage_reason_text") or "")
        for token in reason_tokens:
            self.assertIn(token, reason_text, label)
        for field in ("usage", "remaining", "over_by", "used_percent",
                      "expected_exhaust_at", "expected_exhaust_dimension"):
            self.assertIsNone(policy.get(field), (label, field))

    def _assert_usage_fields_null(self, policy: dict) -> None:
        for field in ("usage", "remaining", "over_by"):
            value = policy.get(field)
            if value is None:
                continue
            self.assertIsInstance(value, dict, field)
            self.assertTrue(all(item is None for item in value.values()), (field, value))
        for field in ("used_percent", "expected_exhaust_at", "expected_exhaust_dimension"):
            self.assertIsNone(policy.get(field), field)

    def _org_membership_count(self, org_id: str) -> int:
        conn = sqlite3.connect(self.keys)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ?", (org_id,)
            ).fetchone()
            return int(row[0] or 0)
        finally:
            conn.close()

    def _team_member_count(self, team_id: str) -> int:
        conn = sqlite3.connect(self.keys)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM team_memberships WHERE team_id = ?", (team_id,)
            ).fetchone()
            return int(row[0] or 0)
        finally:
            conn.close()

    @staticmethod
    def _sources(timeline: list[dict]) -> list[str]:
        return [str(item.get("source")) for item in timeline]

    @staticmethod
    def _table_rows_by_org(table: dict, org_ids: tuple[str, ...]) -> dict[str, str]:
        out: dict[str, str] = {}
        for row in table.get("rows") or []:
            cells = [str(cell) for cell in row]
            text = " | ".join(cells)
            for org_id in org_ids:
                if any(org_id in cell for cell in cells):
                    out[org_id] = text
        return out

    def _timeline_days(self) -> list[str]:
        return [(self.today - timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]


class OrgDirectoryAndDetailTests(OrgOverview480Base):
    # ── AC-1：目录六项、口径对照与对话同值 ────────────────────────────────────

    async def test_ac1_directory_fields_counts_usage_quota_and_chat_parity(self) -> None:
        self.use_account(self.root_id, "internal")
        resp = await self.client.get("/api/organizations")
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_secret_material(resp.text, allow_contact=True, label="页面组织目录")
        rows = {row["id"]: row for row in resp.json()["organizations"]}
        self.assertEqual(set(rows), {"org-a", "org-b", "org-c"})

        a, b, c = rows["org-a"], rows["org-b"], rows["org-c"]
        self.assertEqual(
            (a["subject_count"], a["key_count"], a["enabled_key_count"], a["team_count"], a["project_count"]),
            (2, 7, 2, 2, 2),
            "成员数含停用成员关系；密钥合计含停用/到期/封禁/团队继承；#250 启用中只数 status==active（k-a、k-a-team）",
        )
        self.assertEqual(
            (a["subject_count"], a["key_count"], a["enabled_key_count"], a["team_count"], a["project_count"]),
            (2, 7, 2, 2, 2),
            "成员数含停用成员关系；密钥合计含停用/到期/封禁/团队继承；#250 启用中只数 status==active（k-a、k-a-team）",
        )
        self.assertEqual(
            (b["subject_count"], b["key_count"], b["enabled_key_count"], b["team_count"], b["project_count"]),
            (1, 2, 1, 1, 1),
        )
        self.assertEqual(
            (c["subject_count"], c["key_count"], c["enabled_key_count"], c["team_count"], c["project_count"]),
            (0, 0, 0, 0, 0),
        )
        self.assertEqual(a["usage"]["status"], "ok")
        self.assertEqual(a["usage"]["calls_30d"], 106)
        self.assertEqual(b["usage"]["status"], "ok")
        self.assertEqual(b["usage"]["calls_30d"], 10)
        self.assertEqual(c["usage"]["status"], "ok")
        self.assertEqual(c["usage"]["calls_30d"], 0, "无调用是有效 0")
        self.assertEqual(c["quota"]["status"], "not_configured", "策略可读且无该组织策略时为未配置")
        self.assertIsNone(c["quota"].get("policy"))

        # 与 /api/quotas 策略行同字段同值
        quotas_resp = await self.client.get("/api/quotas")
        self.assertEqual(quotas_resp.status_code, 200, quotas_resp.text)
        qrows = {(p["scope_kind"], p["scope_id"]): p for p in quotas_resp.json()["policies"]}
        self.assertEqual(a["quota"]["status"], "ok")
        self._assert_quota_policy_matches(a["quota"]["policy"], qrows[("org", "org-a")])
        self.assertEqual(b["quota"]["status"], "ok")
        self._assert_quota_policy_matches(b["quota"]["policy"], qrows[("org", "org-b")])

        # 与 /api/usage/aggregate?window_days=30 对照
        agg = await self.client.get("/api/usage/aggregate?window_days=30&group_by=org&limit=200")
        self.assertEqual(agg.status_code, 200, agg.text)
        calls = {row["group"]["org"]: row["calls"] for row in agg.json()["rows"]}
        self.assertEqual(a["usage"]["calls_30d"], calls.get("org-a", 0))
        self.assertEqual(b["usage"]["calls_30d"], calls.get("org-b", 0))
        self.assertEqual(c["usage"]["calls_30d"], calls.get("org-c", 0))

        # 与详情概要、配额口径对照
        detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        da = detail.json()
        self.assertEqual(da["summary"]["subject_count"], a["subject_count"])
        self.assertEqual(da["summary"]["key_count"], a["key_count"])
        self.assertEqual(da["summary"]["enabled_key_count"], a["enabled_key_count"])
        self.assertEqual(da["summary"]["team_count"], a["team_count"])
        self.assertEqual(da["summary"]["project_count"], a["project_count"])
        self.assertEqual(da["usage"]["calls_30d"], a["usage"]["calls_30d"])
        self.assertEqual(da["quota"]["status"], "ok")
        self._assert_quota_policy_matches(da["quota"]["policy"], qrows[("org", "org-a")])

        # 对话 list_organizations 与页面同值同空态
        chat = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
        self.assertTrue(chat.get("ok"), chat)
        self.assertEqual(chat.get("total"), 3)
        crow = {row["id"]: row for row in chat["organizations"]}
        self.assertEqual(set(crow), {"org-a", "org-b", "org-c"})
        for org_id in ("org-a", "org-b", "org-c"):
            page_row, chat_row = rows[org_id], crow[org_id]
            self.assertEqual(chat_row["subjects"], page_row["subject_count"], org_id)
            self.assertEqual(chat_row["keys"], page_row["key_count"], org_id)
            self.assertEqual(chat_row["keys_enabled"], page_row["enabled_key_count"], org_id)
            self.assertEqual(chat_row["team_count"], page_row["team_count"], org_id)
            self.assertEqual(chat_row["project_count"], page_row["project_count"], org_id)
            self.assertEqual(chat_row["usage"], page_row["usage"], org_id)
            self._assert_quota_matches(chat_row["quota"], page_row["quota"], org_id)
        self.assertEqual(crow["org-a"]["keys_enabled"], 2, "对话 keys_enabled 对齐页面启用中公式（#250 只数 active：k-a、k-a-team）")
        self.assertEqual(crow["org-c"]["quota"]["status"], "not_configured")
        for item in crow.values():
            self.assertNotIn("contact_name", item)
            self.assertNotIn("contact_email", item)
        self._assert_no_secret_material(json.dumps(chat, ensure_ascii=False), label="对话组织列表")

    async def test_ac1_enabled_key_formula_counts_blocked_and_disabled_subject_not_expired_not_org_disabled(self) -> None:
        self.use_account(self.root_id, "internal")
        rows = {r["id"]: r for r in (await self.client.get("/api/organizations")).json()["organizations"]}
        a = rows["org-a"]
        self.assertEqual(a["key_count"], 7)
        self.assertEqual(
            a["enabled_key_count"], 2,
            "#250：启用中=可见密钥中 status==active（k-a、k-a-team）；"
            "k-a-blocked（封禁）、k-a-suboff（主体停用）、k-a-off（吊销）、k-a-expired（到期）、"
            "k-a-poff（项目停用）均不计入",
        )
        # 组织停用：合计不变，启用中为 0
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organizations SET enabled = 0 WHERE id = 'org-a'")
        conn.commit()
        conn.close()
        rows2 = {r["id"]: r for r in (await self.client.get("/api/organizations")).json()["organizations"]}
        a2 = rows2["org-a"]
        self.assertFalse(a2["enabled"])
        self.assertEqual(a2["key_count"], 7)
        self.assertEqual(a2["enabled_key_count"], 0, "组织停用后启用中为 0")
        detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertFalse(detail.json()["organization"]["enabled"])
        self.assertEqual(detail.json()["summary"]["key_count"], 7)
        self.assertEqual(detail.json()["summary"]["enabled_key_count"], 0)
        chat = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
        ca = {r["id"]: r for r in chat["organizations"]}["org-a"]
        self.assertFalse(ca["enabled"])
        self.assertEqual(ca["keys"], 7)
        self.assertEqual(ca["keys_enabled"], 0)

    # ── AC-1：配额未配置 / 算不出来区分 ──────────────────────────────────────

    async def test_ac1_quota_registry_unavailable_shows_reason_not_not_configured(self) -> None:
        self.use_account(self.root_id, "internal")
        conn = sqlite3.connect(self.registry)
        conn.execute("DROP TABLE quota_policies")
        conn.commit()
        conn.close()

        page = await self.client.get("/api/organizations")
        self.assertEqual(page.status_code, 200, page.text)
        rows = {r["id"]: r for r in page.json()["organizations"]}
        for org_id in ("org-a", "org-b", "org-c"):
            quota = rows[org_id]["quota"]
            self.assertEqual(quota["status"], "unavailable", org_id)
            self.assertIsNone(quota.get("policy"), org_id)
            self.assertTrue(quota.get("reason"), org_id)
            self.assertTrue(quota.get("reason_text"), org_id)
        self.assertIn("admin migrate --registry", rows["org-a"]["quota"]["reason_text"])
        self.assertNotEqual(rows["org-a"]["quota"]["status"], "not_configured")
        # 用量字段独立可用
        self.assertEqual(rows["org-a"]["usage"]["status"], "ok")
        self.assertEqual(rows["org-a"]["usage"]["calls_30d"], 106)

        quotas = await self.client.get("/api/quotas")
        self.assertEqual(quotas.status_code, 200, quotas.text)
        qbody = quotas.json()
        self.assertEqual(qbody["read_status"], "unavailable")
        self.assertTrue(qbody.get("read_reason"))
        self.assertTrue(qbody.get("read_reason_text"))
        self.assertIn("admin migrate --registry", qbody["read_reason_text"])
        self.assertIsInstance(qbody["policies"], list)
        self.assertEqual(qbody["policies"], [])

        detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["quota"]["status"], "unavailable")
        self.assertEqual(detail.json()["quota"]["reason_text"], rows["org-a"]["quota"]["reason_text"])
        self.assertTrue(detail.json().get("members"))

        chat = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
        self.assertTrue(chat.get("ok"), chat)
        crow = {r["id"]: r for r in chat["organizations"]}
        for org_id in ("org-a", "org-b", "org-c"):
            self.assertEqual(crow[org_id]["quota"], rows[org_id]["quota"], org_id)
        self._assert_no_secret_material(json.dumps(chat, ensure_ascii=False), label="对话组织列表")

        # 登记库未接同样不可算，不伪造未配置
        with mock.patch.object(main, "REGISTRY_DB", ""):
            page2 = await self.client.get("/api/organizations")
            self.assertEqual(page2.status_code, 200, page2.text)
            quota2 = {r["id"]: r for r in page2.json()["organizations"]}["org-a"]["quota"]
            self.assertEqual(quota2["status"], "unavailable")
            self.assertTrue(quota2.get("reason"))
            self.assertTrue(quota2.get("reason_text"))
            self.assertNotEqual(quota2["status"], "not_configured")
            q2 = await self.client.get("/api/quotas")
            self.assertEqual(q2.status_code, 200, q2.text)
            self.assertEqual(q2.json()["read_status"], "unavailable")
            self.assertIsInstance(q2.json()["policies"], list)

    async def test_ac1_usage_unavailable_shows_reason_not_zero_and_quota_status(self) -> None:
        self.use_account(self.root_id, "internal")

        # 1) 用量库未接：用量不可读不返回 0；有策略的配额为用量不可算，无策略仍为未配置
        with mock.patch.object(main, "USAGE_DB", ""):
            page = await self.client.get("/api/organizations")
            self.assertEqual(page.status_code, 200, page.text)
            rows = {r["id"]: r for r in page.json()["organizations"]}
            for org_id in ("org-a", "org-b", "org-c"):
                usage = rows[org_id]["usage"]
                self.assertEqual(usage.get("status"), "unavailable", org_id)
                self.assertIsNone(usage.get("calls_30d"), org_id)
                self.assertTrue(usage.get("reason"), org_id)
                self.assertTrue(usage.get("reason_text"), org_id)
            for org_id, expected_max_requests in (("org-a", 100), ("org-b", 200)):
                quota = rows[org_id]["quota"]
                self.assertEqual(quota["status"], "unavailable", org_id)
                policy = quota.get("policy")
                self.assertIsInstance(policy, dict, org_id)
                self.assertEqual(policy.get("max_requests"), expected_max_requests)
                self._assert_usage_fields_null(policy)
                self.assertTrue(quota.get("reason"), org_id)
                self.assertTrue(quota.get("reason_text"), org_id)
            self.assertEqual(rows["org-c"]["quota"]["status"], "not_configured")
            self.assertIsNone(rows["org-c"]["quota"].get("policy"))

            qbody = (await self.client.get("/api/quotas")).json()
            self.assertEqual(qbody["read_status"], "ok")
            self.assertTrue(qbody["policies"])
            for policy in qbody["policies"]:
                self.assertEqual(policy.get("usage_status"), "unavailable", policy.get("scope_id"))
                self.assertTrue(policy.get("usage_reason"))
                self.assertTrue(policy.get("usage_reason_text"))
            org_a_policy = next(
                p for p in qbody["policies"] if p["scope_kind"] == "org" and p["scope_id"] == "org-a"
            )
            self.assertIn(org_a_policy["usage_reason_text"], rows["org-a"]["quota"]["reason_text"])

            detail = await self.client.get("/api/organizations/org-a")
            self.assertEqual(detail.status_code, 200, detail.text)
            detail_body = detail.json()
            self.assertEqual(detail_body["usage"].get("status"), "unavailable")
            self.assertIsNone(detail_body["usage"].get("calls_30d"))
            self.assertIn(detail_body["usage"].get("trend_7d"), (None, []))
            self.assertTrue(detail_body.get("members"))
            self.assertTrue(detail_body.get("teams"))

            chat = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
            self.assertTrue(chat.get("ok"), chat)
            crow = {r["id"]: r for r in chat["organizations"]}
            self.assertEqual(crow["org-a"]["usage"], rows["org-a"]["usage"])
            self.assertEqual(crow["org-a"]["quota"], rows["org-a"]["quota"])
            self._assert_no_secret_material(json.dumps(chat, ensure_ascii=False), label="对话组织列表")

        # 2) 缺日汇总表：用量不可读并提示 admin migrate --usage
        missing_usage = Path(self.tmp.name) / "usage-missing-480.db"
        conn = sqlite3.connect(missing_usage)
        conn.execute("CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO usage_meta VALUES ('day_offset_minutes', '0')")
        conn.commit()
        conn.close()
        with mock.patch.object(main, "USAGE_DB", str(missing_usage)):
            page = await self.client.get("/api/organizations")
            self.assertEqual(page.status_code, 200, page.text)
            usage = {r["id"]: r for r in page.json()["organizations"]}["org-a"]["usage"]
            self.assertEqual(usage.get("status"), "unavailable")
            self.assertIsNone(usage.get("calls_30d"))
            self.assertIn("admin migrate --usage", usage.get("reason_text") or "")
            qbody = (await self.client.get("/api/quotas")).json()
            self.assertEqual(qbody["read_status"], "ok")
            self.assertTrue(qbody["policies"])
            for policy in qbody["policies"]:
                self.assertEqual(policy.get("usage_status"), "unavailable")
                self.assertIn("admin migrate --usage", policy.get("usage_reason_text") or "")

        # 3) 统计时区待重建：用量不可读，提示时区/重建
        conn = sqlite3.connect(self.registry)
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('usage.day_offset', '+08:00')")
        conn.commit()
        conn.close()
        page = await self.client.get("/api/organizations")
        self.assertEqual(page.status_code, 200, page.text)
        usage = {r["id"]: r for r in page.json()["organizations"]}["org-a"]["usage"]
        self.assertEqual(usage.get("status"), "unavailable")
        self.assertIsNone(usage.get("calls_30d"))
        text = str(usage.get("reason_text") or "")
        self.assertTrue("时区" in text or "重建" in text, text)
        qbody = (await self.client.get("/api/quotas")).json()
        for policy in qbody["policies"]:
            self.assertEqual(policy.get("usage_status"), "unavailable")
            reason_text = str(policy.get("usage_reason_text") or "")
            self.assertTrue("时区" in reason_text or "重建" in reason_text, reason_text)

    async def test_ac1_quotas_endpoint_status_fields_and_old_contract_retained(self) -> None:
        self.use_account(self.root_id, "internal")
        resp = await self.client.get("/api/quotas")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertIn("note", body, "既有顶层 note 字段保留")
        # 历史契约守卫：策略行既有字段与数值保持（先断言，便于变异验证）
        expected_rows = governance.read_quotas(str(self.registry), str(self.admin), str(self.usage))
        expected = {(p["scope_kind"], p["scope_id"]): p for p in expected_rows}
        actual = {(p["scope_kind"], p["scope_id"]): p for p in body["policies"]}
        self.assertEqual(set(actual), set(expected))
        for scope_key, row in actual.items():
            exp = expected[scope_key]
            for field, value in exp.items():
                if field == "expected_exhaust_at":
                    if value is None:
                        self.assertIsNone(row.get(field), (scope_key, field))
                    else:
                        self.assertIsNotNone(row.get(field), (scope_key, field))
                        delta = abs(
                            (self._parse_ts(row[field]) - self._parse_ts(value)).total_seconds()
                        )
                        self.assertLessEqual(
                            delta, self.EXPECTED_EXHAUST_TOLERANCE_SECONDS, (scope_key, field)
                        )
                else:
                    self.assertEqual(row.get(field), value, (scope_key, field))
        # 新增状态字段
        self.assertEqual(body["read_status"], "ok")
        self.assertIn("read_reason", body)
        self.assertIn("read_reason_text", body)
        self.assertIsNone(body.get("read_reason"))
        self.assertIsNone(body.get("read_reason_text"))
        for scope_key, row in actual.items():
            self.assertEqual(row.get("usage_status"), "ok", scope_key)
            self.assertIsNone(row.get("usage_reason"))
            self.assertIsNone(row.get("usage_reason_text"))

        # 绑定范围角色仍按 scope 裁剪且状态字段齐全
        admin_a = self._new_external_account("quotas-admin-480")
        self._bind(admin_a, "org-a", "org_admin")
        self.use_account(admin_a, "external")
        scoped = await self.client.get("/api/quotas")
        self.assertEqual(scoped.status_code, 200, scoped.text)
        sb = scoped.json()
        self.assertEqual(sb["read_status"], "ok")
        self.assertEqual(
            {(p["scope_kind"], p["scope_id"]) for p in sb["policies"]},
            {("org", "org-a"), ("team", "tm-a"), ("project", "p-a"), ("key", "k-a"), ("team_member", "tm-a:sub-a")},
        )
        for policy in sb["policies"]:
            self.assertEqual(policy.get("usage_status"), "ok")
        self._assert_no_secret_material(scoped.text, allow_contact=True, label="/api/quotas")

    # ── F-1：预计耗尽时间不得整点舍入（契约） ────────────────────────────────

    async def test_f1_expected_exhaustion_returns_unrounded_exact_time(self) -> None:
        """F-1 契约：expected_exhaustion 返回按 now+用量精确推导的未舍入时刻，各读取面原样返回。"""
        # 1) 直接契约：亚秒 now 截断到秒，结果仍非整点、非整分钟（UTC 日周期 10:07:31.25）
        at, dimension = governance.expected_exhaustion(
            {"max_requests": 10}, {"requests": 5}, now=F1_FIXED_NOW, period="day", offset_minutes=0
        )
        self.assertEqual((at, dimension), (F1_EXPECTED_EXHAUST_AT, "requests"))
        at_text = str(at or "")
        self.assertFalse(at_text.endswith(":00:00Z"), "预计耗尽时间不得被舍入到整点")
        self.assertNotEqual(at_text[14:16], "00", "预计耗尽时间的分钟不得被整点对齐")
        # 2) 统计时区偏移 +08:00 下的非整分钟时刻（本地 10:13:47 = UTC 02:13:47）
        offset_at, offset_dim = governance.expected_exhaustion(
            {"max_requests": 10}, {"requests": 5},
            now=datetime(2026, 12, 15, 2, 13, 47, tzinfo=timezone.utc),
            offset_minutes=480, period="day",
        )
        self.assertEqual((offset_at, offset_dim), ("2026-12-15T12:27:34Z", "requests"))
        offset_text = str(offset_at or "")
        self.assertNotEqual(offset_text[14:16], "00")
        self.assertNotEqual(offset_text[17:19], "00")

        # 3) 固定时钟与固定用量库：/api/quotas、页面目录/详情、对话、A2UI 原样返回未舍入时刻
        self.use_account(self.root_id, "internal")
        usage_db = self._write_f1_fixed_usage_db()
        registry_db = self._registry_copy_with_org_a_day_policy()
        with mock.patch.object(main, "USAGE_DB", str(usage_db)), \
                mock.patch.object(main, "REGISTRY_DB", str(registry_db)), \
                self._freeze_governance_clock(F1_ROUTE_NOW):
            quotas = (await self.client.get("/api/quotas")).json()
            qrow = next(
                p for p in quotas["policies"] if p["scope_kind"] == "org" and p["scope_id"] == "org-a"
            )
            self.assertEqual(
                (qrow.get("expected_exhaust_at"), qrow.get("expected_exhaust_dimension")),
                (F1_EXPECTED_EXHAUST_AT, "requests"),
            )
            self.assertEqual(qrow["remaining"]["requests"], 5)

            page_resp = await self.client.get("/api/organizations")
            self.assertEqual(page_resp.status_code, 200, page_resp.text)
            page_row = {r["id"]: r for r in page_resp.json()["organizations"]}["org-a"]
            self.assertEqual(page_row["quota"]["status"], "ok", page_row["quota"])
            self.assertEqual(
                page_row["quota"]["policy"].get("expected_exhaust_at"), F1_EXPECTED_EXHAUST_AT,
                "组织目录不得对预计耗尽时间做整点舍入",
            )

            detail_resp = await self.client.get("/api/organizations/org-a")
            self.assertEqual(detail_resp.status_code, 200, detail_resp.text)
            detail_quota = detail_resp.json()["quota"]
            self.assertEqual(
                detail_quota["policy"].get("expected_exhaust_at"), F1_EXPECTED_EXHAUST_AT
            )
            self._assert_quota_policy_matches(detail_quota["policy"], page_row["quota"]["policy"], "详情与目录")

            listed = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
            self.assertTrue(listed.get("ok"), listed)
            chat_row = {r["id"]: r for r in listed["organizations"]}["org-a"]
            self.assertEqual(
                chat_row["quota"]["policy"].get("expected_exhaust_at"), F1_EXPECTED_EXHAUST_AT
            )
            self._assert_quota_matches(chat_row["quota"], page_row["quota"], "对话目录与页面")
            chat_detail = self._chat_run("organization_detail", {"id": "org-a"}, "platform_admin", self.root_id)
            self.assertTrue(chat_detail.get("ok"), chat_detail)
            self.assertEqual(
                chat_detail["quota"]["policy"].get("expected_exhaust_at"), F1_EXPECTED_EXHAUST_AT
            )
            self._assert_quota_policy_matches(
                chat_detail["quota"]["policy"], detail_quota["policy"], "对话详情与页面"
            )
            blocks, diags = chat_a2ui.blocks_for_tool("list_organizations", listed, "t480f1")
            self.assertEqual(diags, [], diags)
            table = next(b for b in blocks if b.get("component") == "Table")
            a_row = next(cells for cells in table["rows"] if str(cells[0]) == "org-a")
            self.assertEqual(a_row[9], "请求剩 5", "A2UI 目录配额余量来自同一未舍入策略行")

    # ── F-2：缺必需列/批量查询失败失败关闭（不伪造 0/未配置） ─────────────────

    F2_ORG_LIMITS = {
        "org-a": {"max_amount_micros": None, "max_tokens": 100000, "max_requests": 100},
        "org-b": {"max_amount_micros": None, "max_tokens": None, "max_requests": 200},
    }

    async def test_f2_missing_usage_daily_columns_fail_closed_across_surfaces(self) -> None:
        """F-2 回归：usage_daily 缺必需列（tokens_in/calls/org_id）时四类读取面与 /api/quotas 失败关闭。"""
        self.use_account(self.root_id, "internal")
        for column in ("tokens_in", "calls", "org_id"):
            with self.subTest(column=column):
                usage_db = self._usage_db_missing_column(column)
                with mock.patch.object(main, "USAGE_DB", str(usage_db)):
                    page = await self.client.get("/api/organizations")
                    self.assertEqual(page.status_code, 200, page.text)
                    rows = {r["id"]: r for r in page.json()["organizations"]}
                    for org_id, limits in self.F2_ORG_LIMITS.items():
                        quota = rows[org_id]["quota"]
                        self.assertEqual(quota["status"], "unavailable", (column, org_id))
                        self.assertEqual(quota.get("reason"), "usage_summary_not_ready", (column, org_id))
                        reason_text = str(quota.get("reason_text") or "")
                        self.assertIn("admin migrate --usage", reason_text, (column, org_id))
                        self.assertIn(column, reason_text, (column, org_id))
                        self._assert_quota_policy_unavailable(
                            quota.get("policy"), limits,
                            reason_tokens=("admin migrate --usage", column),
                            label=f"{column}/{org_id}/目录",
                        )
                    self.assertEqual(rows["org-c"]["quota"]["status"], "not_configured")
                    self.assertIsNone(rows["org-c"]["quota"].get("policy"))
                    if column in ("calls", "org_id"):
                        for org_id in ("org-a", "org-b", "org-c"):
                            usage = rows[org_id]["usage"]
                            self.assertEqual(usage.get("status"), "unavailable", (column, org_id))
                            self.assertIsNone(usage.get("calls_30d"), (column, org_id))
                            self.assertIn("用量库读不了", str(usage.get("reason_text") or ""), (column, org_id))
                    else:
                        self.assertEqual(rows["org-a"]["usage"]["status"], "ok")
                        self.assertEqual(rows["org-a"]["usage"]["calls_30d"], 106)

                    detail = await self.client.get("/api/organizations/org-a")
                    self.assertEqual(detail.status_code, 200, detail.text)
                    detail_body = detail.json()
                    detail_quota = detail_body["quota"]
                    self.assertEqual(detail_quota["status"], "unavailable", column)
                    self.assertEqual(detail_quota["reason"], "usage_summary_not_ready", column)
                    self.assertEqual(detail_quota["reason_text"], rows["org-a"]["quota"]["reason_text"])
                    self._assert_quota_policy_unavailable(
                        detail_quota.get("policy"), self.F2_ORG_LIMITS["org-a"],
                        reason_tokens=("admin migrate --usage", column), label=f"{column}/详情",
                    )
                    if column in ("calls", "org_id"):
                        self.assertEqual(detail_body["usage"].get("status"), "unavailable", column)
                        self.assertIsNone(detail_body["usage"].get("calls_30d"), column)
                        self.assertIn(detail_body["usage"].get("trend_7d"), (None, []), column)
                        self.assertIn("用量库读不了", str(detail_body["usage"].get("reason_text") or ""))
                    else:
                        self.assertEqual(detail_body["usage"]["status"], "ok")
                        self.assertEqual(detail_body["usage"]["calls_30d"], 106)

                    listed = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
                    self.assertTrue(listed.get("ok"), listed)
                    crow = {r["id"]: r for r in listed["organizations"]}
                    for org_id in ("org-a", "org-b", "org-c"):
                        self._assert_quota_matches(
                            crow[org_id]["quota"], rows[org_id]["quota"], f"{column}/{org_id}/对话"
                        )
                    self.assertEqual(crow["org-a"]["usage"]["status"], rows["org-a"]["usage"]["status"])
                    chat_detail = self._chat_run("organization_detail", {"id": "org-a"}, "platform_admin", self.root_id)
                    self.assertTrue(chat_detail.get("ok"), chat_detail)
                    self._assert_quota_matches(chat_detail["quota"], detail_quota, f"{column}/对话详情")
                    self.assertEqual(chat_detail["usage"]["status"], detail_body["usage"]["status"])

                    # A2UI：目录与详情显示「暂时无法计算：原因」，不误报未配置、不显示假 0
                    list_blocks, list_diags = chat_a2ui.blocks_for_tool("list_organizations", listed, "t480f2")
                    self.assertEqual(list_diags, [], list_diags)
                    table = next(b for b in list_blocks if b.get("component") == "Table")
                    cell_rows = {str(cells[0]): [str(x) for x in cells] for cells in table["rows"]}
                    self.assertEqual(
                        cell_rows["org-a"][9], "暂时无法计算：" + rows["org-a"]["quota"]["reason_text"]
                    )
                    self.assertNotIn("未配置预算", cell_rows["org-a"])
                    self.assertNotIn("未配置预算", cell_rows["org-b"])
                    self.assertEqual(cell_rows["org-c"][9], "未配置预算")
                    if column in ("calls", "org_id"):
                        self.assertEqual(
                            cell_rows["org-a"][8], "暂时无法计算：" + rows["org-a"]["usage"]["reason_text"]
                        )
                        self.assertNotEqual(cell_rows["org-a"][8], "0")
                    else:
                        self.assertEqual(cell_rows["org-a"][8], "106")
                    detail_blocks, detail_diags = chat_a2ui.blocks_for_tool(
                        "organization_detail", chat_detail, "t480f2"
                    )
                    self.assertEqual(detail_diags, [], detail_diags)
                    overview = next(b for b in detail_blocks if b.get("title") == "组织概览")
                    overview_values = {str(cells[0]): str(cells[1]) for cells in overview["rows"]}
                    self.assertEqual(
                        overview_values["配额余量"], "暂时无法计算：" + detail_quota["reason_text"]
                    )
                    self.assertNotIn("未配置预算", " ".join(overview_values.values()))
                    if column in ("calls", "org_id"):
                        self.assertEqual(
                            overview_values["近 30 天调用"],
                            "暂时无法计算：" + detail_body["usage"]["reason_text"],
                        )
                    else:
                        self.assertEqual(overview_values["近 30 天调用"], "106")

                    quotas = await self.client.get("/api/quotas")
                    self.assertEqual(quotas.status_code, 200, quotas.text)
                    qbody = quotas.json()
                    self.assertEqual(qbody["read_status"], "ok")
                    self.assertTrue(qbody["policies"])
                    qrows = {(p["scope_kind"], p["scope_id"]): p for p in qbody["policies"]}
                    for policy in qbody["policies"]:
                        self._assert_quota_policy_unavailable(
                            policy, reason_tokens=("admin migrate --usage", column),
                            label=f"{column}/{policy.get('scope_kind')}:{policy.get('scope_id')}/quotas",
                        )
                    for org_id, limits in self.F2_ORG_LIMITS.items():
                        qp = qrows[("org", org_id)]
                        self.assertIn("admin migrate --usage", str(qp.get("usage_reason_text") or ""))
                        self.assertIn(column, str(qp.get("usage_reason_text") or ""))
                        for field, value in limits.items():
                            self.assertEqual(qp.get(field), value, (column, org_id, field))

    async def test_f2_batch_usage_read_failure_and_corrupt_db_fail_closed(self) -> None:
        """F-2 回归：_org_usages_batch 不再吞 sqlite3.Error；批量读取失败/库损坏失败关闭不伪造 0。"""
        # 1) 直接调用：未接/缺列/损坏用量库都必须上抛 sqlite3.Error（不再静默返回 {}）
        policy = [{"scope_id": "org-a", "period": "month"}]
        with self.assertRaises(sqlite3.Error):
            governance._org_usages_batch(
                None, str(self.admin), str(self.registry), policy, offset_minutes=0
            )
        with self.assertRaises(sqlite3.Error):
            governance._org_usages_batch(
                str(self._usage_db_missing_column("tokens_in")), str(self.admin), str(self.registry),
                policy, offset_minutes=0,
            )
        with self.assertRaises(sqlite3.Error):
            governance._org_usages_batch(
                str(self._usage_db_corrupt()), str(self.admin), str(self.registry),
                policy, offset_minutes=0,
            )

        self.use_account(self.root_id, "internal")

        async def assert_org_surfaces_fail_closed(
            *, reason: str, reason_tokens: tuple[str, ...], label: str
        ) -> None:
            page = await self.client.get("/api/organizations")
            self.assertEqual(page.status_code, 200, page.text)
            rows = {r["id"]: r for r in page.json()["organizations"]}
            for org_id, limits in self.F2_ORG_LIMITS.items():
                quota = rows[org_id]["quota"]
                self.assertEqual(quota["status"], "unavailable", (label, org_id))
                self.assertEqual(quota.get("reason"), reason, (label, org_id))
                reason_text = str(quota.get("reason_text") or "")
                for token in reason_tokens:
                    self.assertIn(token, reason_text, (label, org_id))
                self._assert_quota_policy_unavailable(
                    quota.get("policy"), limits, reason=reason, reason_tokens=reason_tokens,
                    label=f"{label}/{org_id}/目录",
                )
            self.assertEqual(rows["org-c"]["quota"]["status"], "not_configured", label)
            self.assertIsNone(rows["org-c"]["quota"].get("policy"), label)

            detail_resp = await self.client.get("/api/organizations/org-a")
            self.assertEqual(detail_resp.status_code, 200, detail_resp.text)
            detail_body = detail_resp.json()
            detail_quota = detail_body["quota"]
            self.assertEqual(detail_quota["status"], "unavailable", label)
            self.assertEqual(detail_quota["reason"], reason, label)
            self.assertEqual(detail_quota["reason_text"], rows["org-a"]["quota"]["reason_text"], label)
            self._assert_quota_policy_unavailable(
                detail_quota.get("policy"), self.F2_ORG_LIMITS["org-a"],
                reason=reason, reason_tokens=reason_tokens, label=f"{label}/详情",
            )

            listed = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
            self.assertTrue(listed.get("ok"), (label, listed))
            crow = {r["id"]: r for r in listed["organizations"]}
            for org_id in ("org-a", "org-b", "org-c"):
                self._assert_quota_matches(
                    crow[org_id]["quota"], rows[org_id]["quota"], f"{label}/{org_id}/对话"
                )
            chat_detail = self._chat_run("organization_detail", {"id": "org-a"}, "platform_admin", self.root_id)
            self.assertTrue(chat_detail.get("ok"), (label, chat_detail))
            self._assert_quota_matches(chat_detail["quota"], detail_quota, f"{label}/对话详情")

            list_blocks, list_diags = chat_a2ui.blocks_for_tool("list_organizations", listed, "t480f2b")
            self.assertEqual(list_diags, [], (label, list_diags))
            table = next(b for b in list_blocks if b.get("component") == "Table")
            cell_rows = {str(cells[0]): [str(x) for x in cells] for cells in table["rows"]}
            for org_id in ("org-a", "org-b"):
                self.assertEqual(
                    cell_rows[org_id][9],
                    "暂时无法计算：" + rows[org_id]["quota"]["reason_text"],
                    (label, org_id),
                )
                self.assertNotIn("未配置预算", cell_rows[org_id], (label, org_id))
                self.assertNotEqual(cell_rows[org_id][9].strip(), "0", (label, org_id))
            self.assertEqual(cell_rows["org-c"][9], "未配置预算", label)
            detail_blocks, detail_diags = chat_a2ui.blocks_for_tool(
                "organization_detail", chat_detail, "t480f2b"
            )
            self.assertEqual(detail_diags, [], (label, detail_diags))
            overview = next(b for b in detail_blocks if b.get("title") == "组织概览")
            overview_values = {str(cells[0]): str(cells[1]) for cells in overview["rows"]}
            self.assertEqual(
                overview_values["配额余量"], "暂时无法计算：" + detail_quota["reason_text"], label
            )
            self.assertNotIn("未配置预算", " ".join(overview_values.values()), label)

        # 2) 批量查询抛错（查询失败模拟）：组织四类读取面失败关闭，不归零
        with mock.patch.object(
            governance, "_org_usages_batch",
            side_effect=sqlite3.OperationalError("database disk image is malformed"),
        ):
            await assert_org_surfaces_fail_closed(
                reason="usage_db_unreadable",
                reason_tokens=("用量库读不了", "database disk image is malformed"),
                label="批量查询失败",
            )
            detail = (await self.client.get("/api/organizations/org-a")).json()
            self.assertEqual(detail["usage"]["status"], "ok", "批量配额失败不应影响独立可读的目录用量")
            self.assertEqual(detail["usage"]["calls_30d"], 106)

        # 3) 用量库损坏：目录/详情/对话/A2UI 与 /api/quotas 全部失败关闭，不返回 0/未配置
        with mock.patch.object(main, "USAGE_DB", str(self._usage_db_corrupt())):
            await assert_org_surfaces_fail_closed(
                reason="usage_db_unreadable",
                reason_tokens=("用量库读不了",),
                label="用量库损坏",
            )
            page = await self.client.get("/api/organizations")
            rows = {r["id"]: r for r in page.json()["organizations"]}
            for org_id in ("org-a", "org-b", "org-c"):
                usage = rows[org_id]["usage"]
                self.assertEqual(usage.get("status"), "unavailable", org_id)
                self.assertIsNone(usage.get("calls_30d"), org_id)
                self.assertIn("用量库读不了", str(usage.get("reason_text") or ""), org_id)
            detail_body = (await self.client.get("/api/organizations/org-a")).json()
            self.assertEqual(detail_body["usage"].get("status"), "unavailable")
            self.assertIsNone(detail_body["usage"].get("calls_30d"))
            self.assertIn(detail_body["usage"].get("trend_7d"), (None, []))
            listed = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
            crow = {r["id"]: r for r in listed["organizations"]}
            for org_id in ("org-a", "org-b", "org-c"):
                self._assert_quota_matches(crow[org_id]["quota"], rows[org_id]["quota"], f"损坏/{org_id}/对话")
            table = next(
                b for b in chat_a2ui.blocks_for_tool("list_organizations", listed, "t480f2c")[0]
                if b.get("component") == "Table"
            )
            cell_rows = {str(cells[0]): [str(x) for x in cells] for cells in table["rows"]}
            self.assertNotIn("未配置预算", cell_rows["org-a"])
            self.assertEqual(cell_rows["org-c"][9], "未配置预算")
            self.assertEqual(
                cell_rows["org-a"][8], "暂时无法计算：" + rows["org-a"]["usage"]["reason_text"]
            )

            quotas = await self.client.get("/api/quotas")
            self.assertEqual(quotas.status_code, 200, quotas.text)
            qbody = quotas.json()
            self.assertEqual(qbody["read_status"], "ok")
            self.assertTrue(qbody["policies"])
            qrows = {(p["scope_kind"], p["scope_id"]): p for p in qbody["policies"]}
            for policy_row in qbody["policies"]:
                self._assert_quota_policy_unavailable(
                    policy_row, reason="usage_db_unreadable",
                    reason_tokens=("用量库读不了",),
                    label=f"损坏/{policy_row.get('scope_kind')}:{policy_row.get('scope_id')}/quotas",
                )
            for org_id, limits in self.F2_ORG_LIMITS.items():
                qp = qrows[("org", org_id)]
                self.assertIn("用量库读不了", str(qp.get("usage_reason_text") or ""))
                for field, value in limits.items():
                    self.assertEqual(qp.get(field), value, (org_id, field))

    # ── AC-2：详情全貌 ──────────────────────────────────────────────────────

    async def test_ac2_detail_summary_lists_team_project_counts_and_trend_matches_aggregate(self) -> None:
        self.use_account(self.root_id, "internal")
        resp = await self.client.get("/api/organizations/org-a")
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_secret_material(resp.text, allow_contact=True, label="组织详情")
        body = resp.json()
        summary = body["summary"]
        self.assertEqual(
            summary,
            {"subject_count": 2, "key_count": 7, "enabled_key_count": 2, "team_count": 2, "project_count": 2},
        )
        self.assertEqual(summary["subject_count"], len(body["members"]))
        self.assertEqual(summary["team_count"], len(body["teams"]))
        self.assertEqual(summary["project_count"], len(body["projects"]))
        self.assertEqual(summary["key_count"], len(body["keys"]))

        members = {m["user_id"]: m for m in body["members"]}
        self.assertEqual(set(members), {"sub-a", "sub-a-disabled"})
        self.assertFalse(members["sub-a-disabled"]["enabled"], "成员清单含停用成员关系")

        teams = {t["id"]: t for t in body["teams"]}
        self.assertEqual(set(teams), {"tm-a", "tm-a-off"})
        self.assertEqual(
            (teams["tm-a"]["member_count"], teams["tm-a"]["project_count"], teams["tm-a"]["key_count"]),
            (2, 2, 7),
            "团队行成员/项目/密钥计数含停用关系且与清单一致",
        )
        self.assertEqual(
            (teams["tm-a-off"]["member_count"], teams["tm-a-off"]["project_count"], teams["tm-a-off"]["key_count"]),
            (0, 0, 0),
        )
        projects = {p["id"]: p for p in body["projects"]}
        self.assertEqual(set(projects), {"p-a", "p-a-off"})
        self.assertEqual(projects["p-a"]["key_count"], 6)
        self.assertEqual(projects["p-a-off"]["key_count"], 1)
        self.assertEqual(teams["tm-a"]["key_count"], sum(1 for k in body["keys"] if k.get("team_id") == "tm-a"))
        self.assertEqual(projects["p-a"]["key_count"], sum(1 for k in body["keys"] if k.get("project_id") == "p-a"))
        self.assertEqual(projects["p-a-off"]["key_count"], sum(1 for k in body["keys"] if k.get("project_id") == "p-a-off"))

        # 模型上限：已设置返回名单；有列未设置返回 null
        self.assertEqual(body["organization"].get("models"), ["m-alpha"])
        detail_b = await self.client.get("/api/organizations/org-b")
        self.assertEqual(detail_b.status_code, 200, detail_b.text)
        self.assertIn("models", detail_b.json()["organization"])
        self.assertIsNone(detail_b.json()["organization"]["models"])

        # 近 7 天趋势逐日与 /api/usage/aggregate?window_days=7&group_by=day 一致、缺日 0
        days = self._timeline_days()
        trend = body["usage"]["trend_7d"]
        self.assertEqual([point["day"] for point in trend], days)
        agg = await self.client.get("/api/usage/aggregate?window_days=7&group_by=day&org=org-a&limit=50")
        self.assertEqual(agg.status_code, 200, agg.text)
        agg_calls = {row["group"]["day"]: row["calls"] for row in agg.json()["rows"]}
        expected_calls = [agg_calls.get(day, 0) for day in days]
        self.assertEqual([point["calls"] for point in trend], expected_calls)
        self.assertEqual(sum(expected_calls), 6)
        self.assertIn(0, expected_calls, "无调用日期必须补 0")

        # 无调用组织：有效 0，逐日 7 天全 0
        detail_c = (await self.client.get("/api/organizations/org-c")).json()
        self.assertEqual(detail_c["usage"]["status"], "ok")
        self.assertEqual(detail_c["usage"]["calls_30d"], 0)
        self.assertEqual([point["day"] for point in detail_c["usage"]["trend_7d"]], days)
        self.assertEqual([point["calls"] for point in detail_c["usage"]["trend_7d"]], [0] * 7)

        # 配额：与 /api/quotas 同源；未配置组织为 not_configured
        quotas = (await self.client.get("/api/quotas")).json()
        qrows = {(p["scope_kind"], p["scope_id"]): p for p in quotas["policies"]}
        self.assertEqual(body["quota"]["status"], "ok")
        self._assert_quota_policy_matches(body["quota"]["policy"], qrows[("org", "org-a")])
        self.assertEqual(detail_b.json()["quota"]["status"], "ok")
        self._assert_quota_policy_matches(detail_b.json()["quota"]["policy"], qrows[("org", "org-b")])
        self.assertEqual(detail_c["quota"]["status"], "not_configured")
        self.assertIsNone(detail_c["quota"].get("policy"))

    async def test_ac2_models_cap_old_db_missing_column_and_old_identity_503(self) -> None:
        self.use_account(self.root_id, "internal")
        # 1) 旧身份模型（缺组织成员/团队等表）：目录与详情统一 503 identity_model_not_ready + 迁移提示
        old_identity = Path(self.tmp.name) / "keys-old-identity-480.db"
        conn = sqlite3.connect(old_identity)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER);
            CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, org_id TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, subject_id TEXT, key_hash TEXT, enabled INTEGER);
            INSERT INTO organizations VALUES ('org-o','t1','internal',1);
            """
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "KEYS_DB", str(old_identity)):
            for path in ("/api/organizations/org-o", "/api/organizations"):
                resp = await self.client.get(path)
                self.assertEqual(resp.status_code, 503, (path, resp.text))
                body = resp.json()
                self.assertEqual(body.get("error"), "identity_model_not_ready", path)
                detail = str(body.get("detail") or "")
                self.assertIn("admin migrate --keys", detail, path)
                self.assertTrue(detail)

        # 2) 完整身份表但缺 organizations.models 列：读取成功不带 models 键，对话详情带 models_status 说明
        old_models = Path(self.tmp.name) / "keys-old-models-480.db"
        self._write_old_models_db(old_models)
        with mock.patch.object(main, "KEYS_DB", str(old_models)):
            page = await self.client.get("/api/organizations")
            self.assertEqual(page.status_code, 200, page.text)
            row = {r["id"]: r for r in page.json()["organizations"]}["org-m"]
            self.assertNotIn("models", row)
            for field in ("team_count", "project_count", "usage", "quota"):
                self.assertIn(field, row)
            self.assertEqual(row["team_count"], 1)
            self.assertEqual(row["project_count"], 1)
            detail = await self.client.get("/api/organizations/org-m")
            self.assertEqual(detail.status_code, 200, detail.text)
            body = detail.json()
            self.assertNotIn("models", body["organization"])
            self.assertEqual(body["summary"]["key_count"], 1)
            self.assertIn("usage", body)
            self.assertIn("quota", body)

            chat = self._chat_run("organization_detail", {"id": "org-m"}, "platform_admin", self.root_id)
            self.assertTrue(chat.get("ok"), chat)
            self.assertNotIn("models", chat["organization"])
            models_status = str(chat["organization"].get("models_status") or "")
            self.assertTrue(models_status, "旧库缺 models 列时组织详情需带 models_status 说明")
            self.assertTrue(any(token in models_status for token in ("未迁移", "models", "迁移")), models_status)
            self._assert_no_secret_material(json.dumps(chat, ensure_ascii=False), label="对话组织详情")

    async def test_ac2_org_timeline_role_audit_categories_and_no_auth_events(self) -> None:
        self._seed_timeline_world()
        all_org_a = {
            "c-org-a-config", "c-org-a-reload", "c-org-a-price", "c-org-a-quota",
            "c-org-a-permission", "c-org-a-key",
        }
        ops_id = self.create_internal_account("ops480", "ops")
        cost_id = self.create_internal_account("cost480", "cost_admin")
        readonly_id = self.create_internal_account("readonly480", "internal_readonly")
        admin_a = self._bind(self._new_external_account("org-admin-480"), "org-a", "org_admin")
        member_a = self._bind(self._new_external_account("org-member-480"), "org-a", "org_member")
        self._add_team_member("tm-a", member_a, "user", 1)
        internal_member_id = self.create_internal_account("int-member-480", "internal_member")
        self._bind(internal_member_id, "org-a", "org_member")

        # 平台超管：全部类别 + 用量，无认证事件
        self.use_account(self.root_id, "internal")
        resp = await self.client.get("/api/organizations/org-a")
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_secret_material(resp.text, allow_contact=True, label="组织时间线")
        timeline = resp.json()["timeline"]
        self.assertNotIn("auth", self._sources(timeline), "组织时间线不含认证事件")
        self.assertEqual({e["change_id"] for e in timeline if e["source"] == "change"}, all_org_a)
        self.assertIn("usage", self._sources(timeline))

        expectations = [
            (ops_id, "ops", "internal", {"config", "reload"}, True),
            (cost_id, "cost_admin", "internal", {"price", "quota"}, False),
            (readonly_id, "internal_readonly", "internal",
             {"config", "reload", "price", "quota", "permission", "key"}, True),
            (admin_a, None, "external",
             {"config", "reload", "price", "quota", "permission", "key"}, True),
            (member_a, None, "external", set(), False),
            (internal_member_id, "internal_member", "internal", set(), False),
        ]
        for account_id, role, kind, expected_cats, expect_usage in expectations:
            self.use_account(account_id, kind)
            resp = await self.client.get("/api/organizations/org-a")
            self.assertEqual(resp.status_code, 200, (role, resp.text))
            self._assert_no_secret_material(resp.text, allow_contact=True, label="组织时间线")
            body = resp.json()
            timeline = body["timeline"]
            sources = self._sources(timeline)
            self.assertNotIn("auth", sources, f"{role or 'bound'} 组织时间线不得含认证事件")
            changes = [e for e in timeline if e["source"] == "change"]
            cats = {e["category"] for e in changes}
            self.assertEqual(cats, expected_cats, (role, cats))
            self.assertEqual(("usage" in sources), expect_usage, (role, sources))
            if expect_usage:
                self.assertTrue(
                    any(e.get("request_id") == "req-480-org-a" for e in timeline if e["source"] == "usage"),
                    role,
                )
                self.assertFalse(
                    any(e.get("request_id") == "req-480-org-b" for e in timeline if e["source"] == "usage"),
                    "org_admin 不得看到跨组织用量事件",
                )
            if expected_cats == {"config", "reload"}:
                ids = {e["change_id"] for e in changes}
                self.assertIn("c-org-a-config", ids)
                self.assertIn("c-org-a-reload", ids)
                self.assertNotIn("c-org-a-price", ids)
                self.assertNotIn("c-org-a-permission", ids)
            if expected_cats == {"price", "quota"}:
                ids = {e["change_id"] for e in changes}
                self.assertIn("c-org-a-price", ids)
                self.assertIn("c-org-a-quota", ids)
                self.assertNotIn("c-org-a-config", ids)
            if expected_cats == {"config", "reload", "price", "quota", "permission", "key"}:
                ids = {e["change_id"] for e in changes}
                self.assertEqual(ids, all_org_a, role)
                self.assertFalse(any(cid.startswith("c-org-b-") for cid in ids), "绑定组织管理员不得看到其他组织事件")

        # 绑定组织管理员跨组织与不存在同响应
        self.use_account(admin_a, "external")
        cross = await self.client.get("/api/organizations/org-b")
        ghost = await self.client.get("/api/organizations/ghost-480")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(cross.status_code, ghost.status_code)
        self.assertEqual(cross.json(), ghost.json())
        self.assertEqual(cross.json().get("error"), "organization_not_found")

        # 与 /api/changes、/api/auth/events 一致
        for account_id, role, kind, allowed_cats in (
            (ops_id, "ops", "internal", {"config", "reload"}),
            (cost_id, "cost_admin", "internal", {"price", "quota"}),
        ):
            self.use_account(account_id, kind)
            changes_resp = await self.client.get("/api/changes?limit=200")
            self.assertEqual(changes_resp.status_code, 200, (role, changes_resp.text))
            change_cats = {row.get("category") for row in changes_resp.json()["changes"]}
            self.assertTrue(change_cats <= allowed_cats, (role, change_cats))
            events = await self.client.get("/api/auth/events")
            self.assertEqual(events.status_code, 403, (role, events.text))
            self.assertEqual(events.json().get("reason"), "partial_audit")
        for account_id, kind in ((self.root_id, "internal"), (readonly_id, "internal"), (admin_a, "external")):
            self.use_account(account_id, kind)
            events = await self.client.get("/api/auth/events")
            self.assertEqual(events.status_code, 200, (account_id, events.text))
        for account_id, kind in ((member_a, "external"), (internal_member_id, "internal")):
            self.use_account(account_id, kind)
            events = await self.client.get("/api/auth/events")
            self.assertEqual(events.status_code, 403)
            self.assertEqual(events.json().get("action"), "audit.read")

    # ── AC-3：对话目录与详情 ────────────────────────────────────────────────

    async def test_ac3_chat_list_organizations_scope_parity_and_no_contacts(self) -> None:
        admin_a = self._bind(self._new_external_account("chat-admin-480"), "org-a", "org_admin")
        member_a = self._bind(self._new_external_account("chat-member-480"), "org-a", "org_member")
        self._add_team_member("tm-a", member_a, "user", 1)
        internal_member_id = self.create_internal_account("chat-int-member-480", "internal_member")
        self._bind(internal_member_id, "org-a", "org_member")
        unbound = self._new_external_account("chat-unbound-480")
        disabled_bind = self._new_external_account("chat-disabled-bind-480")
        self.add_membership(disabled_bind, "org-a", "org_admin", enabled=0)

        cases = [
            # #250：启用中只数 status==active（k-a、k-a-team），不再按 enabled 布尔近似
            ("org_admin", admin_a, "external", 7, 2, 2, 2),
            ("org_member", member_a, "external", 6, 2, 2, 2),
            ("internal_member", internal_member_id, "internal", 7, 2, 2, 2),
        ]
        for role, account_id, kind, expected_keys, expected_enabled, expected_teams, expected_projects in cases:
            self.use_account(account_id, kind)
            page = await self.client.get("/api/organizations")
            self.assertEqual(page.status_code, 200, (role, page.text))
            page_rows = {r["id"]: r for r in page.json()["organizations"]}
            self.assertEqual(set(page_rows), {"org-a"}, role)
            listed = self._chat_dispatch_ctx("list_organizations", {}, role, account_id)
            self.assertTrue(listed.get("ok"), (role, listed))
            self.assertEqual(listed.get("total"), 1, role)
            items = {r["id"]: r for r in listed["organizations"]}
            self.assertEqual(set(items), {"org-a"}, role)
            item = items["org-a"]
            page_row = page_rows["org-a"]
            self.assertEqual(item["keys"], page_row["key_count"], role)
            self.assertEqual(item["keys_enabled"], page_row["enabled_key_count"], role)
            self.assertEqual(item["subjects"], page_row["subject_count"], role)
            self.assertEqual(item["team_count"], page_row["team_count"], role)
            self.assertEqual(item["project_count"], page_row["project_count"], role)
            self.assertEqual(item["usage"], page_row["usage"], role)
            self._assert_quota_matches(item["quota"], page_row["quota"], role)
            self.assertEqual(
                (item["keys"], item["keys_enabled"], item["team_count"], item["project_count"]),
                (expected_keys, expected_enabled, expected_teams, expected_projects),
                role,
            )
            for key in ("contact_name", "contact_email"):
                self.assertNotIn(key, item, role)
            self._assert_no_secret_material(json.dumps(listed, ensure_ascii=False), label="对话组织列表 " + role)
            # 对话权限门：绑定角色无 chat.use 入口且工具调用被拒
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, (role, info.text))
            self.assertEqual(info.json().get("action"), "chat.use")
            denied = self._chat_run("list_organizations", {}, role, account_id)
            self.assertFalse(denied.get("ok"), (role, denied))
            self.assertIn("权限", str(denied.get("error") or ""), role)
            denied_detail = self._chat_run("organization_detail", {"id": "org-a"}, role, account_id)
            self.assertFalse(denied_detail.get("ok"), (role, denied_detail))
            self.assertIn("权限", str(denied_detail.get("error") or ""), role)

        # 无绑定 / 绑定失效：目录为空
        for account_id, kind, role in ((unbound, "external", None), (disabled_bind, "external", None)):
            self.use_account(account_id, kind)
            page = await self.client.get("/api/organizations")
            self.assertEqual(page.status_code, 200, page.text)
            self.assertEqual(page.json()["organizations"], [])
            listed = self._chat_dispatch_ctx("list_organizations", {}, role, account_id)
            self.assertTrue(listed.get("ok"), listed)
            self.assertEqual(listed.get("organizations"), [])
            self.assertEqual(listed.get("total"), 0)

        # 平台超管：页面与对话同值且不含联系人
        self.use_account(self.root_id, "internal")
        page_rows = {r["id"]: r for r in (await self.client.get("/api/organizations")).json()["organizations"]}
        listed = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
        self.assertTrue(listed.get("ok"), listed)
        for item in listed["organizations"]:
            page_row = page_rows[item["id"]]
            self.assertEqual(item["keys"], page_row["key_count"])
            self.assertEqual(item["keys_enabled"], page_row["enabled_key_count"])
            self.assertEqual(item["usage"], page_row["usage"])
            self._assert_quota_matches(item["quota"], page_row["quota"], item["id"])
        self._assert_no_secret_material(json.dumps(listed, ensure_ascii=False), label="对话组织列表 platform_admin")

    async def test_ac3_chat_organization_detail_matches_page_no_contacts_timeline_secrets(self) -> None:
        self.use_account(self.root_id, "internal")
        page_resp = await self.client.get("/api/organizations/org-a")
        self.assertEqual(page_resp.status_code, 200, page_resp.text)
        page = page_resp.json()
        # 页面详情带联系人（页面是完整入口），对话不返回联系人
        self.assertEqual(page["organization"].get("contact_email"), CONTACT_EMAIL)

        chat = self._chat_run("organization_detail", {"id": "org-a"}, "platform_admin", self.root_id)
        self.assertTrue(chat.get("ok"), chat)
        text = json.dumps(chat, ensure_ascii=False)
        self._assert_no_secret_material(text, label="对话组织详情")
        for key in ("contact_name", "contact_email", "timeline"):
            self.assertNotIn(key, text, key)
        self.assertNotIn("timeline", chat)
        self.assertEqual(chat["summary"], page["summary"])
        self.assertEqual(chat["usage"], page["usage"])
        self.assertEqual(chat["quota"]["status"], page["quota"]["status"])
        if page["quota"]["status"] == "ok":
            self._assert_quota_policy_matches(chat["quota"]["policy"], page["quota"]["policy"])
        org = chat["organization"]
        self.assertEqual(org["id"], "org-a")
        self.assertEqual(org.get("models"), ["m-alpha"])
        self.assertEqual({m["user_id"]: (m["user_role"], m["enabled"]) for m in chat["members"]},
                         {m["user_id"]: (m["user_role"], m["enabled"]) for m in page["members"]})
        self.assertEqual(
            {t["id"]: (t["member_count"], t["project_count"], t["key_count"], t["enabled"]) for t in chat["teams"]},
            {t["id"]: (t["member_count"], t["project_count"], t["key_count"], t["enabled"]) for t in page["teams"]},
        )
        self.assertEqual(
            {p["id"]: (p["key_count"], p["team_id"], p["enabled"]) for p in chat["projects"]},
            {p["id"]: (p["key_count"], p["team_id"], p["enabled"]) for p in page["projects"]},
        )
        self.assertEqual({k["id"] for k in chat["keys"]}, {k["id"] for k in page["keys"]})
        for key in chat["keys"]:
            self.assertFalse(set(key) & {"key_hash", "key_prefix", "note", "password"})

        # 未设置模型上限与无用量组织：与页面同空态
        chat_b = self._chat_run("organization_detail", {"id": "org-b"}, "platform_admin", self.root_id)
        self.assertTrue(chat_b.get("ok"), chat_b)
        self.assertIsNone(chat_b["organization"].get("models"))
        detail_b = (await self.client.get("/api/organizations/org-b")).json()
        self.assertEqual(chat_b["usage"], detail_b["usage"])
        chat_c = self._chat_run("organization_detail", {"id": "org-c"}, "platform_admin", self.root_id)
        self.assertTrue(chat_c.get("ok"), chat_c)
        detail_c = (await self.client.get("/api/organizations/org-c")).json()
        self.assertEqual(chat_c["summary"], detail_c["summary"])
        self.assertEqual(chat_c["quota"]["status"], "not_configured")
        self.assertEqual(chat_c["usage"]["calls_30d"], 0)
        self.assertEqual(chat_c["usage"]["trend_7d"], detail_c["usage"]["trend_7d"])

        # 缺少 id 参数：可读拒绝
        missing = self._chat_run("organization_detail", {}, "platform_admin", self.root_id)
        self.assertFalse(missing.get("ok"), missing)
        self.assertTrue(missing.get("error"))

        # 不存在 / 跨组织 / 无绑定：统一 ok:false 同一句可读提示
        ghost = self._chat_run("organization_detail", {"id": "ghost-480"}, "platform_admin", self.root_id)
        self.assertFalse(ghost.get("ok"), ghost)
        err = str(ghost.get("error") or "")
        self.assertIn("未找到", err)
        self.assertIn("无权", err)
        admin_a = self._bind(self._new_external_account("detail-admin-480"), "org-a", "org_admin")
        member_a = self._bind(self._new_external_account("detail-member-480"), "org-a", "org_member")
        self._add_team_member("tm-a", member_a, "user", 1)
        for role, account_id in (("org_admin", admin_a), ("org_member", member_a)):
            own = self._chat_dispatch_ctx("organization_detail", {"id": "org-a"}, role, account_id)
            self.assertTrue(own.get("ok"), (role, own))
            cross = self._chat_dispatch_ctx("organization_detail", {"id": "org-b"}, role, account_id)
            self.assertFalse(cross.get("ok"), (role, cross))
            self.assertEqual(cross, ghost, f"{role} 跨组织与不存在必须同一响应")
        member_own = self._chat_dispatch_ctx("organization_detail", {"id": "org-a"}, "org_member", member_a)
        self.assertEqual(
            member_own["summary"],
            {"subject_count": self._org_membership_count("org-a"), "key_count": 6,
             "enabled_key_count": 2, "team_count": 2, "project_count": 2},
        )
        self.assertEqual({k["id"] for k in member_own["keys"]},
                         {"k-a", "k-a-off", "k-a-expired", "k-a-blocked", "k-a-suboff", "k-a-team"})
        self._assert_no_secret_material(json.dumps(member_own, ensure_ascii=False), label="对话组织详情 org_member")
        unbound = self._new_external_account("detail-unbound-480")
        unbound2 = self._new_external_account("detail-nobind-480")
        for account_id in (unbound, unbound2):
            self.use_account(account_id, "external")
            listed = self._chat_dispatch_ctx("list_organizations", {}, None, account_id)
            self.assertEqual(listed.get("organizations"), [])
            not_found = self._chat_dispatch_ctx("organization_detail", {"id": "org-a"}, None, account_id)
            self.assertFalse(not_found.get("ok"))
            self.assertEqual(not_found, ghost)
        disabled_bind = self._new_external_account("detail-disabled-bind-480")
        self.add_membership(disabled_bind, "org-a", "org_admin", enabled=0)
        not_found = self._chat_dispatch_ctx("organization_detail", {"id": "org-a"}, "org_admin", disabled_bind)
        self.assertFalse(not_found.get("ok"))
        self.assertEqual(not_found, ghost)

    async def test_ac3_chat_info_tools_dynamic_and_a2ui_org_blocks_from_backend_result(self) -> None:
        declared = {item["name"]: item for item in chat_tools.DECLARATIONS}
        self.assertIn("organization_detail", declared, "只读工具声明需包含 organization_detail")
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("organization_detail"), "identity.read")
        self.assertEqual(perm.tool_action("organization_detail"), "identity.read")
        self.assertIn("id", declared["organization_detail"].get("properties") or {})
        self.assertIn("id", declared["organization_detail"].get("required") or [])
        self.assertIn("organization_detail", chat_tools.CONTEXT_AWARE_TOOLS)
        self.assertIn("list_organizations", chat_tools.CONTEXT_AWARE_TOOLS)

        ops_id = self.create_internal_account("info-ops-480", "ops")
        cost_id = self.create_internal_account("info-cost-480", "cost_admin")
        readonly_id = self.create_internal_account("info-readonly-480", "internal_readonly")
        for account_id, role in (
            (self.root_id, "platform_admin"),
            (ops_id, "ops"),
            (cost_id, "cost_admin"),
            (readonly_id, "internal_readonly"),
        ):
            self.use_account(account_id, "internal")
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 200, (role, info.text))
            tools = info.json()["tools"]
            self.assertIn("organization_detail", tools, role)
            self.assertIn("list_organizations", tools, role)
            expected_names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            self.assertEqual(set(tools), expected_names, role)
            self.assertEqual(len(tools), expected_chat_tool_count(role), role)
            self.assertEqual(len(tools), len(set(tools)), role)
            if role == "internal_readonly":
                self.assertFalse(any(name.startswith("propose_") for name in tools))

        # 绑定角色 / 内部成员无 chat.use 入口
        admin_a = self._bind(self._new_external_account("info-admin-480"), "org-a", "org_admin")
        member_a = self._bind(self._new_external_account("info-member-480"), "org-a", "org_member")
        internal_member_id = self.create_internal_account("info-int-member-480", "internal_member")
        for account_id, kind in ((admin_a, "external"), (member_a, "external"), (internal_member_id, "internal")):
            self.use_account(account_id, kind)
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, (account_id, info.text))
            self.assertEqual(info.json().get("action"), "chat.use")

        # A2UI：目录表格由后端结果生成，未配置与算不出来区分
        self.use_account(self.root_id, "internal")
        listed = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
        self.assertTrue(listed.get("ok"), listed)
        blocks, diags = chat_a2ui.blocks_for_tool("list_organizations", listed, "t480")
        self.assertEqual(diags, [], diags)
        tables = [b for b in blocks if b.get("component") == "Table"]
        self.assertTrue(tables, "组织目录需要有表格组件")
        table = tables[0]
        columns = " ".join(str(c) for c in table.get("columns") or [])
        for label in ("成员", "密钥", "团队", "项目", "调用", "配额"):
            self.assertIn(label, columns, f"A2UI 组织表格缺列：{label}")
        row_text = self._table_rows_by_org(table, ("org-a", "org-b", "org-c"))
        self.assertEqual(set(row_text), {"org-a", "org-b", "org-c"})
        a_row = next(r for r in listed["organizations"] if r["id"] == "org-a")
        self.assertIn(str(a_row["usage"]["calls_30d"]), row_text["org-a"])
        remaining_requests = a_row["quota"]["policy"]["remaining"]["requests"]
        self.assertIn(str(remaining_requests), row_text["org-a"])
        self.assertIn("未配置预算", row_text["org-c"])
        self.assertNotIn("暂时无法计算", row_text["org-c"])
        self._assert_no_secret_material(json.dumps(blocks, ensure_ascii=False), label="A2UI 组织目录")

        # 用量/配额不可读时 A2UI 显示原因且不误报未配置
        with mock.patch.object(main, "USAGE_DB", ""):
            listed_unavail = self._chat_run("list_organizations", {}, "platform_admin", self.root_id)
            blocks_u, diags_u = chat_a2ui.blocks_for_tool("list_organizations", listed_unavail, "t480")
            self.assertEqual(diags_u, [], diags_u)
            table_u = next(b for b in blocks_u if b.get("component") == "Table")
            rows_u = self._table_rows_by_org(table_u, ("org-a", "org-b", "org-c"))
            a_unavail = next(r for r in listed_unavail["organizations"] if r["id"] == "org-a")
            self.assertIn("暂时无法计算", rows_u["org-a"])
            self.assertNotIn("未配置预算", rows_u["org-a"])
            self.assertIn(str(a_unavail["quota"]["reason_text"]), rows_u["org-a"])
            self.assertNotIn(str(a_unavail["usage"].get("calls_30d")), rows_u["org-a"])

        # A2UI：详情概览/表格/趋势由后端结果生成
        detail = self._chat_run("organization_detail", {"id": "org-a"}, "platform_admin", self.root_id)
        self.assertTrue(detail.get("ok"), detail)
        blocks_d, diags_d = chat_a2ui.blocks_for_tool("organization_detail", detail, "t480")
        self.assertEqual(diags_d, [], diags_d)
        components = [b.get("component") for b in blocks_d]
        self.assertIn("Table", components, "组织详情 A2UI 需要表格（成员/团队/项目/密钥）")
        serialized = json.dumps(blocks_d, ensure_ascii=False)
        for expected in ("m-alpha", "tm-a", "p-a", "sub-a", "k-a"):
            self.assertIn(expected, serialized)
        trend = detail["usage"]["trend_7d"]
        trend_total = sum(point["calls"] for point in trend)
        self.assertIn(trend_total, (0, 6))
        chart = next((b for b in blocks_d if b.get("component") == "BarChart"), None)
        if chart is not None:
            series = chart.get("series") or []
            self.assertEqual(len(series), 7, "A2UI 趋势需覆盖连续 7 天")
            self.assertEqual(sum(int(item.get("value") or 0) for item in series), trend_total)
            for point in trend:
                self.assertIn(point["day"], serialized)
        else:
            self.assertTrue(all(point["day"] in serialized for point in trend), "A2UI 趋势需按日展示 7 天")
        self._assert_no_secret_material(serialized, label="A2UI 组织详情")

        detail_b = self._chat_run("organization_detail", {"id": "org-b"}, "platform_admin", self.root_id)
        blocks_b, _ = chat_a2ui.blocks_for_tool("organization_detail", detail_b, "t480")
        self.assertIn("未设置（不限）", json.dumps(blocks_b, ensure_ascii=False))
        ghost = self._chat_run("organization_detail", {"id": "ghost-480"}, "platform_admin", self.root_id)
        blocks_g, _ = chat_a2ui.blocks_for_tool("organization_detail", ghost, "t480")
        self.assertTrue(blocks_g)
        self.assertIn("这项查不到", str(blocks_g[0].get("text") or ""))

    # ── AC-4：范围裁剪与密钥可见性 ──────────────────────────────────────────

    async def test_ac4_directory_and_detail_scope_by_role_and_no_binding_empty(self) -> None:
        ops_id = self.create_internal_account("scope-ops-480", "ops")
        cost_id = self.create_internal_account("scope-cost-480", "cost_admin")
        readonly_id = self.create_internal_account("scope-readonly-480", "internal_readonly")

        # 内部固定角色：看全部组织，数值与平台超管一致
        self.use_account(self.root_id, "internal")
        baseline_resp = await self.client.get("/api/organizations")
        self.assertEqual(baseline_resp.status_code, 200, baseline_resp.text)
        baseline = {r["id"]: r for r in baseline_resp.json()["organizations"]}
        self.assertEqual(set(baseline), {"org-a", "org-b", "org-c"})
        for account_id, role in ((ops_id, "ops"), (cost_id, "cost_admin"), (readonly_id, "internal_readonly")):
            self.use_account(account_id, "internal")
            resp = await self.client.get("/api/organizations")
            self.assertEqual(resp.status_code, 200, (role, resp.text))
            rows = {r["id"]: r for r in resp.json()["organizations"]}
            self.assertEqual(set(rows), {"org-a", "org-b", "org-c"}, role)
            # 历史守卫：既有目录字段值不变（新字段在 AC-1 覆盖）
            for org_id in ("org-a", "org-b", "org-c"):
                for field in ("subject_count", "key_count", "enabled_key_count"):
                    self.assertEqual(rows[org_id].get(field), baseline[org_id].get(field), (role, org_id, field))

        # 绑定 org-a 管理员：只看 org-a；跨组织与不存在同响应（既有范围裁剪守卫）
        admin_a = self._bind(self._new_external_account("scope-admin-a-480"), "org-a", "org_admin")
        self.use_account(admin_a, "external")
        rows = {r["id"]: r for r in (await self.client.get("/api/organizations")).json()["organizations"]}
        self.assertEqual(set(rows), {"org-a"})
        self.assertEqual(rows["org-a"]["subject_count"], self._org_membership_count("org-a"))
        for field in ("key_count", "enabled_key_count"):
            self.assertEqual(rows["org-a"][field], baseline["org-a"][field], field)
        cross = await self.client.get("/api/organizations/org-b")
        ghost = await self.client.get("/api/organizations/ghost-480")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(ghost.status_code, 404)
        self.assertEqual(cross.json(), ghost.json())
        self.assertEqual(cross.json().get("error"), "organization_not_found")
        self.assertNotIn("org-b", cross.text)
        self._assert_no_secret_material(cross.text, allow_contact=True, label="404 响应")
        detail_a = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail_a.status_code, 200, detail_a.text)
        self._assert_no_secret_material(detail_a.text, allow_contact=True, label="org_admin 详情")
        self.assertEqual(detail_a.json()["summary"]["key_count"], 7)

        # 绑定 org-a 组织成员（加入团队 tm-a）：密钥计数与内嵌清单沿用可见范围，隐藏密钥不泄露
        member_a = self._bind(self._new_external_account("scope-member-a-480"), "org-a", "org_member")
        self._add_team_member("tm-a", member_a, "user", 1)
        self.use_account(member_a, "external")
        dir_resp = await self.client.get("/api/organizations")
        self.assertEqual(dir_resp.status_code, 200, dir_resp.text)
        self._assert_no_secret_material(dir_resp.text, allow_contact=True, label="org_member 目录")
        mrows = {r["id"]: r for r in dir_resp.json()["organizations"]}
        self.assertEqual(set(mrows), {"org-a"})
        self.assertEqual(mrows["org-a"]["subject_count"], self._org_membership_count("org-a"))
        self.assertEqual(mrows["org-a"]["key_count"], 6, "k-a-poff 在项目范围外，不泄露其存在与计数")
        self.assertEqual(mrows["org-a"]["enabled_key_count"], 2)
        self.assertEqual(mrows["org-a"]["team_count"], 2)
        self.assertEqual(mrows["org-a"]["project_count"], 2)
        self.assertEqual(mrows["org-a"]["usage"], baseline["org-a"]["usage"])
        self.assertEqual(mrows["org-a"]["quota"]["status"], "ok")

        detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        self._assert_no_secret_material(detail.text, allow_contact=True, label="org_member 详情")
        self.assertNotIn("k-a-poff", detail.text, "不可见密钥不得出现在内嵌清单或计数中")
        body = detail.json()
        self.assertEqual(
            body["summary"],
            {"subject_count": self._org_membership_count("org-a"), "key_count": 6,
             "enabled_key_count": 2, "team_count": 2, "project_count": 2},
        )
        self.assertEqual(body["summary"]["key_count"], len(body["keys"]))
        self.assertEqual(body["summary"]["team_count"], len(body["teams"]))
        self.assertEqual(body["summary"]["project_count"], len(body["projects"]))
        self.assertEqual({k["id"] for k in body["keys"]},
                         {"k-a", "k-a-off", "k-a-expired", "k-a-blocked", "k-a-suboff", "k-a-team"})
        teams = {t["id"]: t for t in body["teams"]}
        self.assertEqual(
            (teams["tm-a"]["member_count"], teams["tm-a"]["project_count"], teams["tm-a"]["key_count"]),
            (self._team_member_count("tm-a"), 2, 6),
            "团队行密钥数与可见清单同源，不泄露隐藏密钥",
        )
        self.assertEqual(teams["tm-a-off"]["key_count"], 0)
        projects = {p["id"]: p for p in body["projects"]}
        self.assertEqual(set(projects), {"p-a", "p-a-off"})
        self.assertEqual(projects["p-a"]["key_count"], 6)
        self.assertEqual(projects["p-a-off"]["key_count"], 0, "项目行密钥数按可见清单统计，隐藏密钥不计")
        cross = await self.client.get("/api/organizations/org-b")
        ghost = await self.client.get("/api/organizations/ghost-480")
        self.assertEqual(cross.status_code, 404)
        self.assertEqual(cross.json(), ghost.json())

        # 内部成员绑定 org-a：仍按绑定范围读取，无审计与用量事件（时间线在另一用例覆盖）
        internal_member_id = self.create_internal_account("scope-int-member-480", "internal_member")
        self._bind(internal_member_id, "org-a", "org_member")
        self.use_account(internal_member_id, "internal")
        irows = {r["id"]: r for r in (await self.client.get("/api/organizations")).json()["organizations"]}
        self.assertEqual(set(irows), {"org-a"})
        self.assertEqual(irows["org-a"]["key_count"], 7)
        self.assertEqual(irows["org-a"]["enabled_key_count"], 2)

        # 绑定 org-b 管理员：只看 org-b
        admin_b = self._bind(self._new_external_account("scope-admin-b-480"), "org-b", "org_admin")
        self.use_account(admin_b, "external")
        brows = {r["id"]: r for r in (await self.client.get("/api/organizations")).json()["organizations"]}
        self.assertEqual(set(brows), {"org-b"})
        self.assertEqual((brows["org-b"]["key_count"], brows["org-b"]["enabled_key_count"]), (2, 1))
        detail_b = await self.client.get("/api/organizations/org-b")
        self.assertEqual(detail_b.status_code, 200, detail_b.text)
        self.assertEqual((await self.client.get("/api/organizations/org-a")).status_code, 404)

        # 无绑定 / 绑定失效 / 所属组织停用：看不到任何组织，详情未找到
        unbound = self._new_external_account("scope-unbound-480")
        disabled_bind = self._new_external_account("scope-disabled-bind-480")
        self.add_membership(disabled_bind, "org-a", "org_admin", enabled=0)
        org_off_account = self._new_external_account("scope-org-off-480")
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR IGNORE INTO organizations (id, tenant_id, kind, enabled, name, cost_center, "
            "contact_name, contact_email, models) VALUES ('org-off','t1','external',0,'停用组织',NULL,NULL,NULL,NULL)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?,?,?,1)",
            (org_off_account, "org-off", "org_admin"),
        )
        conn.commit()
        conn.close()
        for account_id in (unbound, disabled_bind, org_off_account):
            self.use_account(account_id, "external")
            resp = await self.client.get("/api/organizations")
            self.assertEqual(resp.status_code, 200, (account_id, resp.text))
            self.assertEqual(resp.json()["organizations"], [], account_id)
            not_found = await self.client.get("/api/organizations/org-a")
            ghost = await self.client.get("/api/organizations/ghost-480")
            self.assertEqual(not_found.status_code, 404, account_id)
            self.assertEqual(not_found.json(), ghost.json(), account_id)
            self._assert_no_secret_material(not_found.text, allow_contact=True, label=account_id)

    async def test_ac4_shared_timeline_regression_entity_details_by_role(self) -> None:
        self._seed_timeline_world()
        ops_id = self.create_internal_account("tl-ops-480", "ops")
        cost_id = self.create_internal_account("tl-cost-480", "cost_admin")
        readonly_id = self.create_internal_account("tl-readonly-480", "internal_readonly")
        admin_a = self._bind(self._new_external_account("tl-admin-a-480"), "org-a", "org_admin")
        member_a = self._bind(self._new_external_account("tl-member-a-480"), "org-a", "org_member")
        self._add_team_member("tm-a", member_a, "user", 1)
        internal_member_id = self.create_internal_account("tl-int-member-480", "internal_member")
        self._bind(internal_member_id, "org-a", "org_member")

        # 用户详情：所有实体详情共用同一口径
        self.use_account(self.root_id, "internal")
        user_body = (await self.client.get("/api/users/sub-a")).json()
        self._assert_no_secret_material(json.dumps(user_body, ensure_ascii=False), label="用户详情")
        self.assertEqual(
            {e["category"] for e in user_body["timeline"] if e["source"] == "change"},
            {"config", "reload", "price", "quota", "permission", "key"},
        )
        self.assertIn("auth", self._sources(user_body["timeline"]))
        self.assertIn("usage", self._sources(user_body["timeline"]))

        for account_id, role, kind, expected_cats, expect_auth, expect_usage in (
            (ops_id, "ops", "internal", {"config", "reload"}, False, True),
            (cost_id, "cost_admin", "internal", {"price", "quota"}, False, False),
            (readonly_id, "internal_readonly", "internal",
             {"config", "reload", "price", "quota", "permission", "key"}, True, True),
            (admin_a, "org_admin", "external",
             {"config", "reload", "price", "quota", "permission", "key"}, True, True),
            (member_a, "org_member", "external", set(), False, False),
            (internal_member_id, "internal_member", "internal", set(), False, False),
        ):
            self.use_account(account_id, kind)
            resp = await self.client.get("/api/users/sub-a")
            self.assertEqual(resp.status_code, 200, (role, resp.text))
            self._assert_no_secret_material(resp.text, allow_contact=True, label=f"用户详情 {role}")
            timeline = resp.json()["timeline"]
            sources = self._sources(timeline)
            changes = [e for e in timeline if e["source"] == "change"]
            self.assertEqual({e["category"] for e in changes}, expected_cats, role)
            self.assertEqual("auth" in sources, expect_auth, (role, sources))
            self.assertEqual("usage" in sources, expect_usage, (role, sources))
            if role == "org_admin":
                self.assertNotIn("c-u-a-org-b-perm", {e["change_id"] for e in changes},
                                 "绑定组织管理员不得看到跨组织事件")
            if role == "org_member":
                self.assertEqual(timeline, [])

        # 团队 / 项目 / 密钥 / Agent 详情：同一裁剪口径；这些详情本身无认证事件
        entity_paths = {
            "team": "/api/teams/tm-a",
            "project": "/api/projects/p-a",
            "key": "/api/keys/k-a",
            "agent": "/api/agents/ag-480",
        }
        inserted_cats = {
            "team": {"config", "price", "permission"},
            "project": {"config", "quota", "permission"},
            "key": {"config", "price", "permission"},
            "agent": {"config", "price", "quota"},
        }
        role_cat_filter = {
            "platform_admin": None,
            "internal_readonly": None,
            "org_admin": None,
            "ops": {"config", "reload"},
            "cost_admin": {"price", "quota"},
            "org_member": set(),
            "internal_member": set(),
        }
        for account_id, role, kind, expect_usage in (
            (self.root_id, "platform_admin", "internal", True),
            (ops_id, "ops", "internal", True),
            (cost_id, "cost_admin", "internal", False),
            (readonly_id, "internal_readonly", "internal", True),
            (admin_a, "org_admin", "external", True),
            (member_a, "org_member", "external", False),
            (internal_member_id, "internal_member", "internal", False),
        ):
            self.use_account(account_id, kind)
            for entity, path in entity_paths.items():
                if entity == "agent" and role in ("org_admin", "org_member", "internal_member"):
                    resp = await self.client.get(path)
                    self.assertEqual(resp.status_code, 404, (role, entity, resp.text))
                    continue
                resp = await self.client.get(path)
                self.assertEqual(resp.status_code, 200, (role, entity, resp.text))
                self._assert_no_secret_material(resp.text, allow_contact=True, label=f"{entity} {role}")
                timeline = resp.json()["timeline"]
                sources = self._sources(timeline)
                self.assertNotIn("auth", sources, (role, entity))
                cats = {e["category"] for e in timeline if e["source"] == "change"}
                cat_filter = role_cat_filter[role]
                expected_cats = inserted_cats[entity] if cat_filter is None else inserted_cats[entity] & cat_filter
                self.assertEqual(cats, expected_cats, (role, entity, cats))
                self.assertEqual("usage" in sources, expect_usage, (role, entity, sources))
                if role == "org_admin":
                    self.assertFalse(any(str(e.get("change_id") or "").startswith("c-org-b-") for e in timeline))

    async def test_ac4_visible_rows_mask_cross_scope_attribution_identifiers(self) -> None:
        """COO 2027-01-02 新规 + #143 D-3 口径：受限角色可见行内跨范围归属标识清空、计数不变、平台超管原始展示。

        覆盖页面目录/详情内嵌 keys、对话目录/详情、A2UI 块、/api/keys 同源口径与组织时间线范围；
        跨范围团队/项目标识不出现，但密钥可见性与计数不因脱敏变化。
        """
        # 跨归属数据：归属本组织但挂可见范围外的团队/项目；平台超管保持原始展示
        self._insert_key(
            "k-b-cross", user_id="sub-b", organization_id="org-b", team_id="tm-a",
            project_id="p-a", default_project_id="p-a",
        )
        self._insert_key(
            "k-b-team-cross", user_id=None, organization_id="org-b", team_id="tm-a",
        )
        self._insert_key(
            "k-a-cross-team", user_id="sub-a", organization_id="org-a", team_id="tm-b",
            project_id="p-a",
        )
        self._seed_timeline_world()
        admin_b = self._bind(self._new_external_account("attr-admin-b-480"), "org-b", "org_admin")
        admin_a = self._bind(self._new_external_account("attr-admin-a-480"), "org-a", "org_admin")
        member_a = self._bind(self._new_external_account("attr-member-a-480"), "org-a", "org_member")
        self._add_team_member("tm-a", member_a, "user", 1)

        def attribution_values(row: dict) -> dict:
            keys = (
                "team_id", "team_name", "project_id", "project_name", "default_project_id",
                "subject_id", "subject_name",
            )
            return {key: row.get(key) for key in keys if key in row}

        hidden_for_b = ("tm-a", "p-a", "团队 A", "项目 A", "sub-a", "k-a-poff")
        hidden_keys_for_b = {"tm-a", "p-a", "团队 A", "项目 A", "tm-a / p-a"}

        # ── 绑定 org-b 管理员：跨范围团队/项目标识清空，可见性与计数不变 ──────────
        self.use_account(admin_b, "external")
        detail_resp = await self.client.get("/api/organizations/org-b")
        self.assertEqual(detail_resp.status_code, 200, detail_resp.text)
        self._assert_no_secret_material(detail_resp.text, allow_contact=True, label="org-b 管理员详情")
        detail_b = detail_resp.json()
        keys_b = {key["id"]: key for key in detail_b["keys"]}
        self.assertEqual(set(keys_b), {"k-b", "k-b-off", "k-b-cross", "k-b-team-cross"})
        self.assertEqual(
            detail_b["summary"],
            {
                "subject_count": self._org_membership_count("org-b"),
                "key_count": 4,
                "enabled_key_count": 1,
                "team_count": 1,
                "project_count": 1,
            },
            "跨范围标识清空不改变可见密钥与计数",
        )
        self.assertEqual(detail_b["summary"]["key_count"], len(detail_b["keys"]))
        cross_b = keys_b["k-b-cross"]
        self.assertIsNone(cross_b.get("team_id"), "跨组织团队标识 tm-a 必须清空")
        self.assertIsNone(cross_b.get("project_id"), "跨组织项目标识 p-a 必须清空")
        if "default_project_id" in cross_b:
            self.assertIsNone(cross_b["default_project_id"], "跨组织默认项目标识必须清空")
        self.assertEqual(cross_b.get("subject_id"), "sub-b", "本组织归属人标识保留")
        for value in attribution_values(cross_b).values():
            self.assertNotIn(value, hidden_keys_for_b, "可见行不展示范围外团队/项目标识或名称")
        team_cross_b = keys_b["k-b-team-cross"]
        self.assertIsNone(team_cross_b.get("team_id"), "团队主体密钥的跨组织 team_id 清空")
        self.assertIn(team_cross_b.get("subject_id"), ("", None), "团队主体密钥 subject_id 不残留隐藏团队编号")
        self.assertIsNone(team_cross_b.get("subject_name"), "团队主体密钥 subject_name 不展示隐藏团队名")
        for value in attribution_values(team_cross_b).values():
            self.assertNotIn(value, hidden_keys_for_b, "团队主体密钥不展示范围外团队标识或名称")
        self.assertEqual(keys_b["k-b"].get("team_id"), "tm-b", "本组织可见团队标识保留")
        self.assertEqual(keys_b["k-b"].get("project_id"), "p-b", "本组织可见项目标识保留")
        for hidden in hidden_for_b:
            self.assertNotIn(hidden, detail_resp.text, f"org-b 管理员详情不得出现跨范围标识 {hidden}")

        # 组织时间线：只含本组织可见事件，不出现跨组织 target/scope/request/key 标识
        timeline_b = detail_b["timeline"]
        change_ids_b = {e["change_id"] for e in timeline_b if e.get("source") == "change"}
        self.assertTrue(change_ids_b, "org-b 管理员应看到本组织变更事件")
        self.assertTrue(all(cid.startswith("c-org-b-") for cid in change_ids_b), change_ids_b)
        self.assertNotIn("auth", self._sources(timeline_b), "组织时间线不含认证事件")
        usage_events_b = [e for e in timeline_b if e.get("source") == "usage"]
        self.assertTrue(usage_events_b, "org-b 管理员应看到本组织用量事件")
        self.assertFalse(
            any(e.get("request_id") == "req-480-org-a" for e in usage_events_b),
            "组织时间线不得出现跨组织用量事件",
        )
        for event in usage_events_b:
            self.assertIn(event.get("virtual_key_id"), (None, "k-b"), "用量事件不携带跨范围密钥标识")

        # 页面目录：不新增跨范围归属字段，计数与详情一致
        dir_resp = await self.client.get("/api/organizations")
        self.assertEqual(dir_resp.status_code, 200, dir_resp.text)
        self._assert_no_secret_material(dir_resp.text, allow_contact=True, label="org-b 管理员目录")
        dir_rows = {row["id"]: row for row in dir_resp.json()["organizations"]}
        self.assertEqual(set(dir_rows), {"org-b"})
        dir_row = dir_rows["org-b"]
        for forbidden in (
            "team_id", "team_name", "project_id", "project_name", "default_project_id",
            "subject_id", "owner", "owner_id", "user_id",
        ):
            self.assertNotIn(forbidden, dir_row, f"组织目录行不得含归属标识字段 {forbidden}")
        self.assertEqual(
            (dir_row["key_count"], dir_row["enabled_key_count"], dir_row["team_count"], dir_row["project_count"]),
            (4, 1, 1, 1),
        )
        for hidden in hidden_for_b:
            self.assertNotIn(hidden, dir_resp.text, f"组织目录不得出现跨范围标识 {hidden}")

        # /api/keys 与组织详情内嵌 keys 同源脱敏
        api_keys_resp = await self.client.get("/api/keys")
        self.assertEqual(api_keys_resp.status_code, 200, api_keys_resp.text)
        api_keys_b = {row["id"]: row for row in api_keys_resp.json()["keys"]}
        self.assertEqual(set(api_keys_b), {"k-b", "k-b-off", "k-b-cross", "k-b-team-cross"})
        def shared_attribution(left: dict, right: dict) -> dict:
            left_values = attribution_values(left)
            right_values = attribution_values(right)
            return {key: left_values[key] for key in left_values.keys() & right_values.keys()}

        self.assertEqual(
            shared_attribution(api_keys_b["k-b-cross"], cross_b),
            shared_attribution(cross_b, api_keys_b["k-b-cross"]),
        )
        self.assertEqual(
            shared_attribution(api_keys_b["k-b-team-cross"], team_cross_b),
            shared_attribution(team_cross_b, api_keys_b["k-b-team-cross"]),
        )
        self.assertIsNone(api_keys_b["k-b-cross"].get("team_id"), "/api/keys 同口径清空跨组织团队标识")
        self.assertIsNone(api_keys_b["k-b-cross"].get("project_id"), "/api/keys 同口径清空跨组织项目标识")
        self.assertIn(api_keys_b["k-b-team-cross"].get("subject_id"), ("", None))
        self.assertIsNone(api_keys_b["k-b-team-cross"].get("subject_name"))

        # 对话 list_organizations：只返回可见组织，不含归属标识字段，计数与页面一致
        listed = self._chat_dispatch_ctx("list_organizations", {}, "org_admin", admin_b)
        self.assertTrue(listed.get("ok"), listed)
        self.assertEqual(listed.get("total"), 1)
        items = {row["id"]: row for row in listed["organizations"]}
        self.assertEqual(set(items), {"org-b"})
        item = items["org-b"]
        for forbidden in (
            "team_id", "team_name", "project_id", "project_name", "default_project_id",
            "subject_id", "owner", "owner_id", "user_id", "contact_name", "contact_email",
        ):
            self.assertNotIn(forbidden, item, f"对话组织目录行不得含归属/联系人字段 {forbidden}")
        self.assertEqual(
            (item["keys"], item["keys_enabled"], item["team_count"], item["project_count"]),
            (4, 1, 1, 1),
        )
        listed_text = json.dumps(listed, ensure_ascii=False)
        for hidden in hidden_for_b:
            self.assertNotIn(hidden, listed_text, f"对话组织目录不得出现跨范围标识 {hidden}")

        # 对话 organization_detail：与页面同一脱敏结果；A2UI 组件直接消费脱敏后的值
        chat_b = self._chat_dispatch_ctx("organization_detail", {"id": "org-b"}, "org_admin", admin_b)
        self.assertTrue(chat_b.get("ok"), chat_b)
        self.assertEqual(chat_b["summary"], detail_b["summary"])
        chat_keys_b = {key["id"]: key for key in chat_b["keys"]}
        self.assertEqual(set(chat_keys_b), set(keys_b))
        for key_id in keys_b:
            self.assertEqual(
                attribution_values(chat_keys_b[key_id]),
                attribution_values(keys_b[key_id]),
                f"页面与对话对密钥 {key_id} 的归属标识脱敏必须一致",
            )
        chat_text_b = json.dumps(chat_b, ensure_ascii=False)
        for hidden in hidden_for_b:
            self.assertNotIn(hidden, chat_text_b, f"对话组织详情不得出现跨范围标识 {hidden}")
        for forbidden in ("contact_name", "contact_email", "timeline"):
            self.assertNotIn(forbidden, chat_text_b, f"对话组织详情不得返回 {forbidden}")
        blocks_b, diags_b = chat_a2ui.blocks_for_tool("organization_detail", chat_b, "t480")
        self.assertEqual(diags_b, [], diags_b)
        blocks_text_b = json.dumps(blocks_b, ensure_ascii=False)
        for hidden in hidden_for_b:
            self.assertNotIn(hidden, blocks_text_b, f"A2UI 组织详情不得渲染跨范围标识 {hidden}")
        keys_table_b = next(
            block for block in blocks_b
            if block.get("component") == "Table" and block.get("title") == "组织归属密钥"
        )
        table_rows_b = {str(row[0]): row for row in keys_table_b["rows"]}
        self.assertEqual(table_rows_b["k-b-cross"][2], "— / —", "A2UI 直接消费清空后的团队/项目值")
        self.assertEqual(table_rows_b["k-b-team-cross"][2], "— / —", "A2UI 团队主体密钥不展示隐藏团队")
        self.assertEqual(table_rows_b["k-b"][2], "tm-b / p-b", "A2UI 保留可见范围内团队/项目标识")

        # ── org-a 管理员与组织成员：同组织但跨范围团队标识清空，本范围标识保留 ──
        self.use_account(admin_a, "external")
        detail_a_resp = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail_a_resp.status_code, 200, detail_a_resp.text)
        detail_a = detail_a_resp.json()
        keys_a = {key["id"]: key for key in detail_a["keys"]}
        self.assertEqual(len(keys_a), 8, "跨范围标识清空不改变 org-a 管理员可见密钥计数")
        self.assertEqual(
            (detail_a["summary"]["key_count"], detail_a["summary"]["enabled_key_count"]), (8, 2)
        )
        cross_a = keys_a["k-a-cross-team"]
        self.assertIsNone(cross_a.get("team_id"), "org-a 管理员不得看到跨组织团队 tm-b")
        self.assertEqual(cross_a.get("project_id"), "p-a", "本组织可见项目标识保留")
        self.assertEqual(cross_a.get("subject_id"), "sub-a")
        self.assertIsNone(cross_a.get("team_name"), "跨组织团队名不得展示")
        self.assertEqual(keys_a["k-a"].get("team_id"), "tm-a")
        self.assertEqual(keys_a["k-a"].get("project_id"), "p-a")
        for hidden in ("tm-b", "团队 B", "项目 B"):
            self.assertNotIn(hidden, detail_a_resp.text, f"org-a 管理员详情不得出现跨范围标识 {hidden}")

        self.use_account(member_a, "external")
        detail_m_resp = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail_m_resp.status_code, 200, detail_m_resp.text)
        self._assert_no_secret_material(detail_m_resp.text, allow_contact=True, label="org_member 详情")
        detail_m = detail_m_resp.json()
        keys_m = {key["id"]: key for key in detail_m["keys"]}
        self.assertEqual(
            set(keys_m),
            {"k-a", "k-a-off", "k-a-expired", "k-a-blocked", "k-a-suboff", "k-a-team", "k-a-cross-team"},
        )
        self.assertNotIn("k-a-poff", keys_m, "项目范围外密钥仍不可见且不计入计数")
        self.assertEqual(
            (detail_m["summary"]["key_count"], detail_m["summary"]["enabled_key_count"]), (7, 2)
        )
        self.assertEqual(detail_m["summary"]["key_count"], len(detail_m["keys"]))
        cross_m = keys_m["k-a-cross-team"]
        self.assertIsNone(cross_m.get("team_id"), "组织成员可见行不得暴露范围外团队 tm-b")
        self.assertEqual(cross_m.get("project_id"), "p-a", "可见范围内项目标识保留")
        self.assertEqual(cross_m.get("subject_id"), "sub-a")
        for hidden in ("tm-b", "团队 B", "项目 B", "k-a-poff"):
            self.assertNotIn(hidden, detail_m_resp.text, f"组织成员详情不得出现范围外标识 {hidden}")
        for key_id, key in keys_m.items():
            if key_id == "k-a-cross-team":
                continue
            self.assertEqual(key.get("team_id"), "tm-a", f"{key_id} 可见范围内团队标识保留")
        teams_m = {team["id"]: team for team in detail_m["teams"]}
        self.assertEqual(teams_m["tm-a"]["key_count"], 6, "团队行计数与未脱敏前可见范围一致")
        projects_m = {project["id"]: project for project in detail_m["projects"]}
        self.assertEqual(set(projects_m), {"p-a", "p-a-off"})
        self.assertEqual(projects_m["p-a"]["key_count"], 7)
        self.assertEqual(projects_m["p-a-off"]["key_count"], 0)
        member_dir = await self.client.get("/api/organizations")
        member_row = {row["id"]: row for row in member_dir.json()["organizations"]}["org-a"]
        self.assertEqual(
            (member_row["key_count"], member_row["enabled_key_count"], member_row["team_count"],
             member_row["project_count"]),
            (7, 2, 2, 2),
            "目录计数与详情可见清单一致，隐藏归属不清零也不增加计数",
        )
        chat_m = self._chat_dispatch_ctx("organization_detail", {"id": "org-a"}, "org_member", member_a)
        self.assertTrue(chat_m.get("ok"), chat_m)
        chat_keys_m = {key["id"]: key for key in chat_m["keys"]}
        self.assertEqual(
            attribution_values(chat_keys_m["k-a-cross-team"]), attribution_values(cross_m),
            "组织成员页面与对话脱敏一致",
        )
        self.assertNotIn("tm-b", json.dumps(chat_m, ensure_ascii=False))

        # ── 不受限内部角色（平台超管/运维/成本管理员/内部只读）：关系统一原始展示 ──
        self.use_account(self.root_id, "internal")
        root_dir = {row["id"]: row for row in (await self.client.get("/api/organizations")).json()["organizations"]}
        self.assertEqual((root_dir["org-b"]["key_count"], root_dir["org-b"]["enabled_key_count"]), (4, 1))
        self.assertEqual((root_dir["org-a"]["key_count"], root_dir["org-a"]["enabled_key_count"]), (8, 2))
        root_b = (await self.client.get("/api/organizations/org-b")).json()
        root_b_keys = {key["id"]: key for key in root_b["keys"]}
        self.assertEqual(root_b_keys["k-b-cross"].get("team_id"), "tm-a", "平台超管保持原始团队标识")
        self.assertEqual(root_b_keys["k-b-cross"].get("project_id"), "p-a", "平台超管保持原始项目标识")
        if "default_project_id" in root_b_keys["k-b-cross"]:
            self.assertEqual(root_b_keys["k-b-cross"]["default_project_id"], "p-a")
        self.assertEqual(root_b_keys["k-b-team-cross"].get("team_id"), "tm-a")
        self.assertEqual(root_b_keys["k-b-team-cross"].get("subject_id"), "tm-a")
        root_a = (await self.client.get("/api/organizations/org-a")).json()
        root_a_keys = {key["id"]: key for key in root_a["keys"]}
        self.assertEqual(root_a_keys["k-a-cross-team"].get("team_id"), "tm-b", "平台超管保持原始跨组织团队标识")
        root_api_keys = {row["id"]: row for row in (await self.client.get("/api/keys")).json()["keys"]}
        self.assertEqual(root_api_keys["k-b-cross"].get("team_id"), "tm-a")
        self.assertEqual(root_api_keys["k-b-cross"].get("project_id"), "p-a")
        self.assertEqual(root_api_keys["k-b-team-cross"].get("subject_id"), "tm-a")
        root_chat_b = self._chat_run("organization_detail", {"id": "org-b"}, "platform_admin", self.root_id)
        self.assertTrue(root_chat_b.get("ok"), root_chat_b)
        root_chat_keys = {key["id"]: key for key in root_chat_b["keys"]}
        self.assertEqual(root_chat_keys["k-b-cross"].get("team_id"), "tm-a")
        self.assertEqual(root_chat_keys["k-b-cross"].get("project_id"), "p-a")
        self.assertEqual(root_chat_keys["k-b-team-cross"].get("subject_id"), "tm-a")
        root_blocks, root_diags = chat_a2ui.blocks_for_tool("organization_detail", root_chat_b, "t480")
        self.assertEqual(root_diags, [], root_diags)
        self.assertIn("tm-a / p-a", json.dumps(root_blocks, ensure_ascii=False), "平台超管 A2UI 保持原始展示")
        for role, login in (
            ("ops", "attr-ops-480"),
            ("cost_admin", "attr-cost-480"),
            ("internal_readonly", "attr-readonly-480"),
        ):
            account_id = self.create_internal_account(login, role)
            self.use_account(account_id, "internal")
            rows = (await self.client.get("/api/organizations/org-b")).json()["keys"]
            row = next(key for key in rows if key["id"] == "k-b-cross")
            self.assertEqual(row.get("team_id"), "tm-a", f"{role} 不受限角色保持原始展示")
            detail_chat = self._chat_dispatch_ctx("organization_detail", {"id": "org-b"}, role, account_id)
            self.assertTrue(detail_chat.get("ok"), (role, detail_chat))
            chat_row = next(key for key in detail_chat["keys"] if key["id"] == "k-b-cross")
            self.assertEqual(chat_row.get("team_id"), "tm-a", f"{role} 对话保持原始展示")

    async def test_d1_d2_d3_unique_org_attribution_counts_and_lists_across_surfaces(self) -> None:
        """D1/D2/D3 回归（PM 评论 8296758206 / 实现 95ab6a55）：每把密钥只按唯一组织归属计数。

        有显式 organization_id 以显式为准，否则按所属团队 organization_id（COALESCE）；
        目录、详情、对话 list_organizations/organization_detail、A2UI 与页面 keys 列表及
        key_count/enabled_key_count/summary 同口径一致；跨组织挂靠密钥对归属组织可见、
        对团队所属组织不可见；受限角色脱敏/范围不变；团队行/项目行 key_count 仍按 #143
        _visible_key_counts 原口径（与唯一组织归属的差异只记录，待 PM 裁定）。
        """
        self._insert_key(
            "k-b-cross", user_id="sub-b", organization_id="org-b", team_id="tm-a",
            project_id="p-a", default_project_id="p-a",
        )
        self._insert_key(
            "k-b-team-cross", user_id=None, organization_id="org-b", team_id="tm-a",
        )
        self._insert_key(
            "k-a-cross-team", user_id="sub-a", organization_id="org-a", team_id="tm-b",
            project_id="p-a",
        )
        org_a_expected = {
            "k-a", "k-a-off", "k-a-expired", "k-a-blocked", "k-a-suboff", "k-a-team",
            "k-a-poff", "k-a-cross-team",
        }
        org_b_expected = {"k-b", "k-b-off", "k-b-cross", "k-b-team-cross"}

        async def page_directory() -> dict[str, dict]:
            resp = await self.client.get("/api/organizations")
            self.assertEqual(resp.status_code, 200, resp.text)
            return {row["id"]: row for row in resp.json()["organizations"]}

        async def page_detail(org_id: str) -> dict:
            resp = await self.client.get(f"/api/organizations/{org_id}")
            self.assertEqual(resp.status_code, 200, resp.text)
            return resp.json()

        async def assert_role_surfaces(
            *, label: str, org_id: str, expected_keys: set[str], expected_enabled: int,
            unexpected_org_id: str | None, chat_role: str, chat_account: str,
            hidden_text: tuple[str, ...] = (),
        ) -> dict:
            directory = await page_directory()
            self.assertIn(org_id, directory, label)
            row = directory[org_id]
            detail = await page_detail(org_id)
            key_ids = [key["id"] for key in detail["keys"]]
            keys = set(key_ids)
            self.assertEqual(keys, expected_keys, f"{label} {org_id} 组织归属 keys 按唯一组织口径")
            self.assertEqual(len(key_ids), len(keys), f"{label} {org_id} keys 无重复")
            self.assertEqual(row["key_count"], len(expected_keys), f"{label} 目录 key_count")
            self.assertEqual(detail["summary"]["key_count"], len(expected_keys), f"{label} 详情 summary.key_count")
            self.assertEqual(detail["summary"]["key_count"], len(detail["keys"]), f"{label} summary 与 keys 清单一致")
            self.assertEqual(row["enabled_key_count"], expected_enabled, f"{label} 目录 enabled_key_count")
            self.assertEqual(
                detail["summary"]["enabled_key_count"], expected_enabled, f"{label} 详情 summary.enabled_key_count"
            )
            if unexpected_org_id is not None:
                self.assertNotIn(unexpected_org_id, directory, f"{label} 目录不含跨组织")
                cross = await self.client.get(f"/api/organizations/{unexpected_org_id}")
                ghost = await self.client.get("/api/organizations/ghost-480")
                self.assertEqual(cross.status_code, 404, f"{label} 跨组织与不存在同 404")
                self.assertEqual(cross.json(), ghost.json(), label)
            detail_text = json.dumps(detail, ensure_ascii=False)
            for token in hidden_text:
                self.assertNotIn(token, detail_text, f"{label} 详情不得出现 {token}")
            # 对话与 A2UI 基于同一构建层：目录/详情逐项与页面一致
            listed = self._chat_dispatch_ctx("list_organizations", {}, chat_role, chat_account)
            self.assertTrue(listed.get("ok"), (label, listed))
            items = {item["id"]: item for item in listed["organizations"]}
            item = items[org_id]
            self.assertEqual(item["keys"], row["key_count"], f"{label} 对话目录 keys 合计")
            self.assertEqual(item["keys_enabled"], row["enabled_key_count"], f"{label} 对话目录 keys_enabled")
            chat_detail = self._chat_dispatch_ctx("organization_detail", {"id": org_id}, chat_role, chat_account)
            self.assertTrue(chat_detail.get("ok"), (label, chat_detail))
            self.assertEqual(chat_detail["summary"], detail["summary"], f"{label} 页面与对话 summary 一致")
            self.assertEqual([key["id"] for key in chat_detail["keys"]], key_ids, f"{label} 页面与对话 keys 列表一致")
            list_blocks, list_diags = chat_a2ui.blocks_for_tool("list_organizations", listed, "t480d123")
            self.assertEqual(list_diags, [], label)
            list_table = next(block for block in list_blocks if block.get("title") == "组织目录")
            list_rows = {str(cells[0]): cells for cells in list_table["rows"]}
            self.assertEqual(
                list_rows[org_id][5], f"{row['enabled_key_count']} / {row['key_count']}",
                f"{label} A2UI 目录密钥列与页面一致",
            )
            detail_blocks, detail_diags = chat_a2ui.blocks_for_tool("organization_detail", chat_detail, "t480d123")
            self.assertEqual(detail_diags, [], label)
            overview = next(block for block in detail_blocks if block.get("title") == "组织概览")
            overview_values = {str(cells[0]): str(cells[1]) for cells in overview["rows"]}
            self.assertEqual(
                overview_values["组织归属密钥"],
                f"{detail['summary']['enabled_key_count']} / {detail['summary']['key_count']}（启用中 / 合计）",
                f"{label} A2UI 详情概览密钥计数与页面一致",
            )
            keys_table = next(block for block in detail_blocks if block.get("title") == "组织归属密钥")
            self.assertEqual(
                [str(cells[0]) for cells in keys_table["rows"]], key_ids,
                f"{label} A2UI 详情密钥表与页面 keys 列表一致",
            )
            return detail

        # 不受限四角色：目录 = 详情 = 对话/A2UI = 页面，唯一组织归属
        ops_id = self.create_internal_account("d123-ops-480", "ops")
        cost_id = self.create_internal_account("d123-cost-480", "cost_admin")
        readonly_id = self.create_internal_account("d123-readonly-480", "internal_readonly")
        for account_id, role in (
            (self.root_id, "platform_admin"),
            (ops_id, "ops"),
            (cost_id, "cost_admin"),
            (readonly_id, "internal_readonly"),
        ):
            self.use_account(account_id, "internal")
            with self.subTest(role=role):
                await assert_role_surfaces(
                    label=f"unrestricted:{role}", org_id="org-a", expected_keys=org_a_expected,
                    expected_enabled=2, unexpected_org_id=None, chat_role=role, chat_account=account_id,
                )
                await assert_role_surfaces(
                    label=f"unrestricted:{role}", org_id="org-b", expected_keys=org_b_expected,
                    expected_enabled=1, unexpected_org_id=None, chat_role=role, chat_account=account_id,
                )

        # 归属组织 org-a 管理员：可见显式归属 org-a 的 k-a-cross-team；不可见显式归属 org-b 的 k-b-cross/k-b-team-cross
        admin_a = self._bind(self._new_external_account("d123-admin-a-480"), "org-a", "org_admin")
        self.use_account(admin_a, "external")
        with self.subTest(role="org_admin_a"):
            detail_a = await assert_role_surfaces(
                label="org_admin_a", org_id="org-a", expected_keys=org_a_expected,
                expected_enabled=2, unexpected_org_id="org-b",
                chat_role="org_admin", chat_account=admin_a,
                hidden_text=("tm-b", "p-b", "k-b-cross", "k-b-team-cross", "k-b-off", '"k-b"', "团队 B", "项目 B", "org-b"),
            )
            keys_a = {key["id"]: key for key in detail_a["keys"]}
            self.assertIn("k-a-cross-team", keys_a, "归属组织 org-a 管理员可见显式归属 org-a 的跨团队密钥")
            self.assertIsNone(keys_a["k-a-cross-team"].get("team_id"), "跨组织团队 tm-b 标识清空")
            self.assertEqual(keys_a["k-a-cross-team"].get("project_id"), "p-a", "本组织可见项目标识保留")
            self.assertEqual(keys_a["k-a-cross-team"].get("subject_id"), "sub-a")
            for hidden_key in ("k-b-cross", "k-b-team-cross"):
                self.assertNotIn(hidden_key, keys_a, "团队所属组织 org-a 管理员不可见显式归属 org-b 的跨组织挂靠密钥")

        # 归属组织 org-b 管理员：可见 k-b-cross/k-b-team-cross；不可见显式归属 org-a 的 k-a-cross-team
        admin_b = self._bind(self._new_external_account("d123-admin-b-480"), "org-b", "org_admin")
        self.use_account(admin_b, "external")
        with self.subTest(role="org_admin_b"):
            detail_b = await assert_role_surfaces(
                label="org_admin_b", org_id="org-b", expected_keys=org_b_expected,
                expected_enabled=1, unexpected_org_id="org-a",
                chat_role="org_admin", chat_account=admin_b,
                hidden_text=("tm-a", "p-a", "k-a-cross-team", "k-a-poff", "k-a-off", "团队 A", "项目 A", "org-a"),
            )
            keys_b = {key["id"]: key for key in detail_b["keys"]}
            self.assertIn("k-b-cross", keys_b, "归属组织 org-b 管理员可见显式归属 org-b 的跨组织挂靠密钥")
            self.assertIn("k-b-team-cross", keys_b)
            self.assertNotIn("k-a-cross-team", keys_b, "团队所属组织 org-b 管理员不可见显式归属 org-a 的跨团队密钥")
            self.assertIsNone(keys_b["k-b-cross"].get("team_id"), "跨组织团队 tm-a 标识清空")
            self.assertIsNone(keys_b["k-b-cross"].get("project_id"), "跨组织项目 p-a 标识清空")
            self.assertEqual(keys_b["k-b-cross"].get("subject_id"), "sub-b")
            self.assertIsNone(keys_b["k-b-team-cross"].get("team_id"))
            self.assertIn(keys_b["k-b-team-cross"].get("subject_id"), ("", None))
            self.assertEqual(keys_b["k-b"].get("team_id"), "tm-b")
            self.assertEqual(keys_b["k-b"].get("project_id"), "p-b")

        # 组织成员（org-a + tm-a 普通成员）：项目范围外的 k-a-poff 仍不可见，跨组织挂靠密钥不可见
        member_a = self._bind(self._new_external_account("d123-member-a-480"), "org-a", "org_member")
        self._add_team_member("tm-a", member_a, "user", 1)
        self.use_account(member_a, "external")
        member_expected = {"k-a", "k-a-off", "k-a-expired", "k-a-blocked", "k-a-suboff", "k-a-team", "k-a-cross-team"}
        with self.subTest(role="org_member_a"):
            detail_m = await assert_role_surfaces(
                label="org_member_a", org_id="org-a", expected_keys=member_expected,
                expected_enabled=2, unexpected_org_id="org-b",
                chat_role="org_member", chat_account=member_a,
                hidden_text=("k-a-poff", "tm-b", "p-b", "k-b-cross", "k-b-team-cross", '"k-b"', "团队 B", "项目 B", "org-b"),
            )
            keys_m = {key["id"]: key for key in detail_m["keys"]}
            self.assertIsNone(keys_m["k-a-cross-team"].get("team_id"))
            self.assertEqual(keys_m["k-a-cross-team"].get("project_id"), "p-a")
            self.assertEqual(keys_m["k-a-cross-team"].get("subject_id"), "sub-a")

        # 团队管理员（tm-a admin）：本团队密钥与项目可见（含 k-a-poff），跨组织挂靠密钥不可见
        team_admin_a = self._bind(self._new_external_account("d123-team-admin-480"), "org-a", "org_member")
        self._add_team_member("tm-a", team_admin_a, "admin", 1)
        self.use_account(team_admin_a, "external")
        with self.subTest(role="team_admin_a"):
            detail_t = await assert_role_surfaces(
                label="team_admin_a", org_id="org-a", expected_keys=org_a_expected,
                expected_enabled=2, unexpected_org_id="org-b",
                chat_role="org_member", chat_account=team_admin_a,
                hidden_text=("tm-b", "p-b", "k-b-cross", "k-b-team-cross", "k-b-off", '"k-b"', "团队 B", "项目 B", "org-b"),
            )
            self.assertIsNone({key["id"]: key for key in detail_t["keys"]}["k-a-cross-team"].get("team_id"))

        # 内部成员（绑定 org-a）：按绑定组织范围读取，仍不含跨组织挂靠密钥
        internal_member_id = self.create_internal_account("d123-internal-member-480", "internal_member")
        self._bind(internal_member_id, "org-a", "org_member")
        self.use_account(internal_member_id, "internal")
        with self.subTest(role="internal_member"):
            await assert_role_surfaces(
                label="internal_member", org_id="org-a", expected_keys=org_a_expected,
                expected_enabled=2, unexpected_org_id="org-b",
                chat_role="internal_member", chat_account=internal_member_id,
                hidden_text=("tm-b", "p-b", "k-b-cross", "k-b-team-cross", '"k-b"', "团队 B", "项目 B", "org-b"),
            )

        # 无绑定：目录为空、详情与不存在同 404
        unbound = self._new_external_account("d123-unbound-480")
        self.use_account(unbound, "external")
        resp = await self.client.get("/api/organizations")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["organizations"], [])
        not_found = await self.client.get("/api/organizations/org-a")
        ghost = await self.client.get("/api/organizations/ghost-480")
        self.assertEqual(not_found.status_code, 404, not_found.text)
        self.assertEqual(not_found.json(), ghost.json())

        # 团队行/项目行 key_count 仍按 #143 _visible_key_counts 原口径（按 k.team_id / k.project_id 分组），
        # 本轮不改；与唯一组织归属不一致处仅记录，待 PM 裁定：
        # - 平台超管 org-a 详情：团队行 tm-a=9（含显式归属 org-b 但挂 tm-a 的 k-b-cross/k-b-team-cross）、
        #   项目行 p-a=8（含挂 p-a 的 k-b-cross），而组织归属 summary.key_count=8；
        # - 平台超管 org-b 详情：组织归属 summary.key_count=4，团队行 tm-b=3（含显式归属 org-a 但挂 tm-b
        #   的 k-a-cross-team）、项目行 p-b=2；受限 org-b 管理员只按可见密钥分组，tm-b=2、p-b=2。
        self.use_account(self.root_id, "internal")
        root_a_detail = await page_detail("org-a")
        root_a_teams = {team["id"]: team for team in root_a_detail["teams"]}
        root_a_projects = {project["id"]: project for project in root_a_detail["projects"]}
        self.assertEqual(root_a_teams["tm-a"]["key_count"], 9)
        self.assertEqual(root_a_teams["tm-a-off"]["key_count"], 0)
        self.assertEqual(root_a_projects["p-a"]["key_count"], 8)
        self.assertEqual(root_a_projects["p-a-off"]["key_count"], 1)
        root_b_detail = await page_detail("org-b")
        self.assertEqual({team["id"]: team["key_count"] for team in root_b_detail["teams"]}["tm-b"], 3)
        self.assertEqual({project["id"]: project["key_count"] for project in root_b_detail["projects"]}["p-b"], 2)

        self.use_account(admin_a, "external")
        admin_a_detail = await page_detail("org-a")
        adm_a_teams = {team["id"]: team for team in admin_a_detail["teams"]}
        adm_a_projects = {project["id"]: project for project in admin_a_detail["projects"]}
        self.assertEqual(adm_a_teams["tm-a"]["key_count"], 7)
        self.assertEqual(adm_a_projects["p-a"]["key_count"], 7)
        self.assertEqual(adm_a_projects["p-a-off"]["key_count"], 1)

        self.use_account(member_a, "external")
        member_detail = await page_detail("org-a")
        m_teams = {team["id"]: team for team in member_detail["teams"]}
        m_projects = {project["id"]: project for project in member_detail["projects"]}
        self.assertEqual(m_teams["tm-a"]["key_count"], 6)
        self.assertEqual(m_projects["p-a"]["key_count"], 7)
        self.assertEqual(m_projects["p-a-off"]["key_count"], 0)

        self.use_account(admin_b, "external")
        admin_b_detail = await page_detail("org-b")
        self.assertEqual({team["id"]: team["key_count"] for team in admin_b_detail["teams"]}["tm-b"], 2)
        self.assertEqual({project["id"]: project["key_count"] for project in admin_b_detail["projects"]}["p-b"], 2)

    # ── 已知风险：目录多组织批量聚合（无逐组织 N+1）────────────────────────

    async def test_ac1_directory_aggregation_batches_multi_org_queries(self) -> None:
        self.use_account(self.root_id, "internal")
        base_statements, base_traced = self._traced_connect()
        with mock.patch.object(sqlite3, "connect", side_effect=base_traced):
            base_resp = await self.client.get("/api/organizations")
        self.assertEqual(base_resp.status_code, 200, base_resp.text)
        self.assertEqual(len(base_resp.json()["organizations"]), 3)
        base_count = len(base_statements)

        extra = 20
        conn = sqlite3.connect(self.keys)
        for index in range(extra):
            suffix = f"{index:02d}"
            org_id = f"org-x{suffix}"
            conn.execute(
                "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, "
                "contact_name, contact_email, models) VALUES (?,?,?,?,?,?,?,?,?)",
                (org_id, "t1", "internal", 1, f"批量组织{suffix}", None, None, None, None),
            )
            conn.execute(
                "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (f"sub-x{suffix}", "t1", "internal", f"u{suffix}", f"u{suffix}", f"u{suffix}", 1, "active"),
            )
            conn.execute("INSERT INTO organization_memberships VALUES (?,?,?,?)",
                         (f"sub-x{suffix}", org_id, "org_member", 1))
            conn.execute("INSERT INTO teams VALUES (?,?,?,?,?,?,?)",
                         (f"tm-x{suffix}", "t1", org_id, f"团队{suffix}", None, None, 1))
            conn.execute("INSERT INTO projects VALUES (?,?,?,?,?,?,?)",
                         (f"p-x{suffix}", "t1", f"tm-x{suffix}", None, f"项目{suffix}", None, 1))
            # 团队成员关系齐全，密钥状态为 active，保持启用中计数断言为 1
            conn.execute("INSERT INTO team_memberships VALUES (?,?,?,?)",
                         (f"tm-x{suffix}", f"sub-x{suffix}", "user", 1))
            digest = _hash(f"k-x{suffix}")
            self.hashes[f"k-x{suffix}"] = digest
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, created_at, "
                "user_id, organization_id, team_id, project_id) VALUES (?,?,?,1,?,?,?,?,?,?)",
                (f"k-x{suffix}", "t1", digest, "agw-480-" + f"k-x{suffix}", self.created_at,
                 f"sub-x{suffix}", org_id, f"tm-x{suffix}", f"p-x{suffix}"),
            )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.registry)
        for index in range(extra):
            suffix = f"{index:02d}"
            conn.execute(
                "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, "
                "max_requests, limit_mode, overage_action) VALUES ('org', ?, 'month', NULL, NULL, 5, 'soft', 'alert')",
                (f"org-x{suffix}",),
            )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        today = self.today.isoformat()
        for index in range(extra):
            suffix = f"{index:02d}"
            conn.execute(
                "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (today, f"org-x{suffix}", "internal", f"p-x{suffix}", "", f"k-x{suffix}", "m-alpha",
                 "p-a", "e-alpha-chat", 200, 2, 0, 0, 20, 10, 0, 0, f"{today}T10:00:00Z"),
            )
        conn.commit()
        conn.close()

        many_statements, many_traced = self._traced_connect()
        with mock.patch.object(sqlite3, "connect", side_effect=many_traced):
            many_resp = await self.client.get("/api/organizations")
        self.assertEqual(many_resp.status_code, 200, many_resp.text)
        rows = {r["id"]: r for r in many_resp.json()["organizations"]}
        self.assertEqual(len(rows), 3 + extra)
        delta = len(many_statements) - base_count
        self.assertLessEqual(
            delta, 5,
            f"组织目录出现逐组织查询（SQL 语句数从 {base_count} 增至 {len(many_statements)}，"
            f"新增 {extra} 个组织）",
        )
        sample = rows["org-x00"]
        self.assertEqual(
            (sample["subject_count"], sample["key_count"], sample["enabled_key_count"],
             sample["team_count"], sample["project_count"], sample["usage"]["calls_30d"]),
            (1, 1, 1, 1, 1, 2),
        )
        self.assertEqual(sample["quota"]["status"], "ok")
        self.assertIsNotNone(sample["quota"]["policy"]["remaining"]["requests"])
        self.assertEqual(
            sample["quota"]["policy"]["remaining"]["requests"],
            5 - sample["quota"]["policy"]["usage"]["requests"],
        )

    def _traced_connect(self):
        statements: list[str] = []
        original = sqlite3.connect

        def traced(*args, **kwargs):
            conn = original(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        return statements, traced

    # ── 时间线夹具 ──────────────────────────────────────────────────────────

    def _seed_timeline_world(self) -> None:
        categories = ["config", "reload", "price", "quota", "permission", "key"]
        # 组织 org-a 六类事件，org-b 对照事件
        for index, category in enumerate(categories):
            self._insert_change(f"c-org-a-{category}", category, ["org-a"], "org-a", 20 + index)
        for index, (category, short) in enumerate((("config", "config"), ("permission", "perm"), ("price", "price"))):
            self._insert_change(f"c-org-b-{short}", category, ["org-b"], "org-b", 40 + index)
        # 用户 sub-a：org-a 六类 + 跨组织一条
        for index, category in enumerate(categories):
            self._insert_change(f"c-u-a-{category}", category, ["sub-a"], "org-a", 60 + index)
        self._insert_change("c-u-a-org-b-perm", "permission", ["sub-a"], "org-b", 70)
        # 团队 / 项目 / 密钥 / Agent 事件
        for prefix, target, cats in (
            ("tm-a", "tm-a", ["config", "price", "permission"]),
            ("p-a", "p-a", ["config", "quota", "permission"]),
            ("k-a", "k-a", ["config", "price", "permission"]),
            ("ag-480", "ag-480", ["config", "price", "quota"]),
        ):
            for index, category in enumerate(cats):
                self._insert_change(f"c-{prefix}-{category}", category, [target], "org-a", 80 + index)
        self._insert_auth_event(
            "login_success", "sub-a", "sub-a", 5, detail=TIMELINE_AUTH_DETAIL_SENTINEL
        )
        self._insert_usage_event("req-480-org-a", 6, user_id="sub-a", org_id="org-a", team_id="tm-a",
                                 project_id="p-a", virtual_key_id="k-a", agent_id="ag-480")
        self._insert_usage_event("req-480-org-b", 7, user_id="sub-b", org_id="org-b", team_id="tm-b",
                                 project_id="p-b", virtual_key_id="k-b")


if __name__ == "__main__":
    unittest.main()
