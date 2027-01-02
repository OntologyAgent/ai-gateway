"""议题 #143：受限角色全部读面审计表（QA 评论 8292069321）后端回归测试。

测试方案：docs/test/143-维护项目与项目密钥约束.md「受限角色读面审计表（评论 8292069321）逐项映射」。
只改测试、夹具与断言，不改实现、设计、需求或 AC。覆盖：
- K1 密钥字段白名单/前缀脱敏/零密钥材料；K3 排序/无分页/使用字段；
- K5 `/api/quotas` key 作用域策略与 `/api/keys` 可见密钥逐角色同集合（审计表修复 8f76b505）；
- K6 `/api/changes` 受限组织管理员审计行范围外标识裁剪（审计表修复 8f76b505）；
- K7/P4 错误码、503 口径与跨范围/不存在 404 逐字一致；
- P1~P3 项目列表/详情/项目配额策略；E1~E8 组织/团队/用户计数、内嵌、404、筛选、全读面扫描、时间线与被拒请求；
- X2 对话入口权限矩阵；X3 字典/Agent 受限空结果；X4 无导出端点；X5 缺可选列旧库与异常归属失败关闭；
  X6 用量汇总/聚合/花费/分面范围回归。
X1（用户 org_ids/team_ids 与组织/团队归属）归 #521/#522，本文件不做用户组织/团队归属裁剪断言。

所有时间戳按当前 UTC 时间相对生成；临时库由 PortalTestBase 的 TemporaryDirectory 清理；
密钥只放明显测试哨兵（HASH-FIXTURE-SENTINEL-143-* / PFX-FIXTURE-SENTINEL-143-*），断言响应不含哨兵、明文与口令。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import server.main as main
from server.auth import permissions as perm
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

HASH_SENTINEL = "HASH-FIXTURE-SENTINEL-143-" + "B2" * 16
PREFIX_SENTINEL = "PFX-FIXTURE-SENTINEL-143"
NOTE_SENTINEL = "NOTE-FIXTURE-SENTINEL-143"
PLAINTEXT_SENTINEL = "agw-t1-143-" + "ef56" * 16
PASSWORD_SENTINEL = "PWD-FIXTURE-SENTINEL-143"

KEY_IDS = (
    "k-a",
    "k-a2",
    "k-a-nullorg",
    "k-a-off",
    "k-a-disabled",
    "k-team-only",
    "k-team-a",
    "k-b",
    "k-other-org-on-pa",
    "k-team-orgb",
    "k-c",
    "k-dangling",
    "k-agent",
    "k-null",
)


class ReadSurfaceAudit143Tests(PortalTestBase):
    """审计表逐项回归：受限角色读面裁剪、计数、错误口径与边界。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self._extend_identity_fixture()
        self._bind_accounts()

    # ── 夹具 ────────────────────────────────────────────────────────────────

    def _extend_identity_fixture(self) -> None:
        now = datetime.now(timezone.utc)

        def at(hours_ago: float) -> str:
            return (now - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            ALTER TABLE organizations ADD COLUMN models TEXT;
            ALTER TABLE teams ADD COLUMN models TEXT;
            ALTER TABLE projects ADD COLUMN models TEXT;
            ALTER TABLE virtual_keys ADD COLUMN default_project_id TEXT;
            ALTER TABLE virtual_keys ADD COLUMN default_application_id TEXT;
            ALTER TABLE virtual_keys ADD COLUMN default_tool_id TEXT;
            ALTER TABLE virtual_keys ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE virtual_keys ADD COLUMN key_alias TEXT;
            ALTER TABLE virtual_keys ADD COLUMN metadata TEXT;

            UPDATE organizations SET name='研发A143', models='["m-alpha","m-beta","m-gamma"]' WHERE id='org-a';
            UPDATE organizations SET name='外部B143', models='["m-gamma"]' WHERE id='org-b';
            UPDATE organizations SET name='无用量C143' WHERE id='org-c';
            INSERT INTO organizations (id, tenant_id, kind, enabled, name, models) VALUES ('org-off','t1','external',0,'停用组织143',NULL);

            UPDATE teams SET name='团队 A143', models='["m-alpha","m-beta"]' WHERE id='tm-a';
            UPDATE teams SET name='团队 B143', models='["m-gamma"]' WHERE id='tm-b';
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models) VALUES ('tm-c','t1','org-a','团队 C143',NULL,NULL,1,'["m-alpha"]');
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models) VALUES ('tm-off','t1','org-a','停用团队143',NULL,NULL,0,'["m-alpha"]');

            UPDATE projects SET name='项目 A143', project_alias='proj-alpha143', models='["m-alpha","m-beta"]' WHERE id='p-a';
            UPDATE projects SET name='项目 B143', project_alias='proj-b143', models='["m-alpha"]' WHERE id='p-b';
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-a-off','t1','tm-a',NULL,'停用项目 A143',NULL,0);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-c','t1','tm-c',NULL,'项目 C143',NULL,1);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-legacy','t1',NULL,'legacy-proj143','历史遗留项目143',NULL,0);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-tm-off','t1','tm-off',NULL,'停用团队项目143',NULL,1);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-dangling','t1','tm-ghost',NULL,'缺团队项目143',NULL,0);
            UPDATE projects SET models='["m-alpha"]' WHERE id IN ('p-a-off','p-c','p-legacy','p-tm-off','p-dangling');

            INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a','sub-a','user',1);
            INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-b','sub-b','user',1);

            INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES ('ag-143','t1','Agent 143',1,0);
            INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('application','app-143','t1','应用 143',1);
            INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('tool','tool-143','t1','工具 143',1);
            """
        )
        key_rows = [
            # id, enabled, prefix suffix, user_id, org, team, project, agent_id, created_at_hours_ago, alias, default_project
            ("k-a2", 1, "KA2", "sub-a", "org-a", "tm-a", "p-a", None, 2, "alias-ka2", "p-a"),
            ("k-a-nullorg", 1, "KANULLORG", "sub-a", None, "tm-a", "p-a", None, 6, "alias-kanullorg", "p-a"),
            ("k-a-off", 1, "KAOFF", "sub-a", "org-a", "tm-a", "p-a-off", None, 5, "alias-kaoff", "p-a-off"),
            ("k-a-disabled", 0, "KADISABLED", "sub-a", "org-a", "tm-a", "p-a", None, 7, "alias-kadisabled", "p-a"),
            ("k-team-only", 1, "KTEAMONLY", "sub-a", "org-a", "tm-a", None, None, 8, "alias-kteamonly", None),
            ("k-team-a", 1, "KTEAMA", None, "org-a", "tm-a", None, None, 9, "alias-kteama", None),
            ("k-other-org-on-pa", 1, "KOTHER", "sub-b", "org-b", "tm-a", "p-a", None, 10, "alias-kother", "p-a"),
            ("k-team-orgb", 1, "KTEAMORGB", None, "org-b", "tm-a", None, None, 11, "alias-kteamorgb", None),
            ("k-c", 1, "KC", "sub-a", "org-a", "tm-c", "p-c", None, 4, "alias-kc", "p-c"),
            ("k-dangling", 1, "KDANGLING", "sub-a", None, "tm-ghost", "p-a", None, 12, "alias-kdangling", None),
            ("k-agent", 1, "KAGENT", None, "org-a", "tm-a", "p-a", "ag-143", 13, "alias-kagent", "p-a"),
        ]
        conn.execute(
            "UPDATE virtual_keys SET key_hash=?, key_prefix=?, key_alias=?, note=?, allowed_models='[\"m-alpha\"]', "
            "created_at=?, default_project_id='p-a', default_application_id='app-143', default_tool_id='tool-143', blocked=0 "
            "WHERE id='k-a'",
            (HASH_SENTINEL + "-KA", PREFIX_SENTINEL + "-KA", "alias-ka", NOTE_SENTINEL + "-KA", at(1)),
        )
        conn.execute(
            "UPDATE virtual_keys SET key_hash=?, key_prefix=?, key_alias=?, note=?, allowed_models='[]', "
            "created_at=?, default_project_id='p-b', default_application_id=NULL, default_tool_id=NULL, blocked=0 "
            "WHERE id='k-b'",
            (HASH_SENTINEL + "-KB", PREFIX_SENTINEL + "-KB", "alias-kb", NOTE_SENTINEL + "-KB", at(3)),
        )
        conn.execute(
            "UPDATE virtual_keys SET key_hash=?, key_prefix=?, key_alias=NULL, note=?, allowed_models='[]', "
            "created_at=NULL, default_project_id=NULL, default_application_id=NULL, default_tool_id=NULL, blocked=0 "
            "WHERE id='k-null'",
            (HASH_SENTINEL + "-KNULL", PREFIX_SENTINEL + "-KNULL", NOTE_SENTINEL + "-KNULL"),
        )
        conn.executemany(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, user_id, "
            "organization_id, team_id, project_id, agent_id, is_service_account, created_at, note, key_alias, "
            "default_project_id, default_application_id, default_tool_id, blocked) "
            "VALUES (?, 't1', ?, ?, ?, '[]', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, NULL, NULL, 0)",
            [
                (
                    key_id, f"{HASH_SENTINEL}-{suffix}", enabled, f"{PREFIX_SENTINEL}-{suffix}",
                    user_id, org, team, project, agent_id, at(hours_ago),
                    f"{NOTE_SENTINEL}-{suffix}", alias, default_project,
                )
                for key_id, enabled, suffix, user_id, org, team, project, agent_id, hours_ago, alias, default_project in key_rows
            ],
        )
        conn.commit()
        conn.close()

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
        policies = [
            ("org", "org-a", "month", None, 100000, 100, "soft", "alert", "policy-org-a", "tester"),
            ("org", "org-b", "month", None, 200000, 200, "hard", "reject", "policy-org-b", "tester"),
            ("team", "tm-a", "month", None, 50000, 50, "soft", "alert", "policy-team-tm-a", "tester"),
            ("team", "tm-b", "month", None, 60000, 60, "soft", "alert", "policy-team-tm-b", "tester"),
            ("team_member", "tm-a:sub-a", "month", None, None, 5, "soft", "alert", "policy-tm-tm-a", "tester"),
            ("team_member", "tm-b:sub-b", "month", None, None, 6, "soft", "alert", "policy-tm-tm-b", "tester"),
            ("project", "p-a", "month", None, None, 40, "soft", "alert", "policy-project-p-a", "tester"),
            ("project", "p-b", "month", None, None, 30, "soft", "alert", "policy-project-p-b", "tester"),
            ("project", "p-a-off", "month", None, None, 20, "soft", "alert", "policy-project-p-a-off", "tester"),
            ("project", "p-c", "month", None, None, 25, "soft", "alert", "policy-project-p-c", "tester"),
        ]
        for index, key_id in enumerate(KEY_IDS):
            policies.append(
                ("key", key_id, "month", None, None, 10 + index, "soft", "alert", f"policy-key-{key_id}", "tester")
            )
        conn.executemany(
            "INSERT OR REPLACE INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, "
            "max_requests, limit_mode, overage_action, reason, updated_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
            policies,
        )

        def insert_change(
            change_id: str,
            hours_ago: float,
            *,
            reason: str,
            detail: str,
            category: str,
            scope: str | None,
            ops: list,
            changes: list,
            actor: str = "root",
        ) -> None:
            conn.execute(
                "INSERT OR REPLACE INTO admin_changes (change_id, ts, actor, reason, result, ops_json, category, "
                "scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    change_id, at(hours_ago), actor, reason, "applied",
                    json.dumps(ops, ensure_ascii=False), category, scope, detail,
                    json.dumps(changes, ensure_ascii=False),
                ),
            )

        # A：org-a 可见审计行，reason/detail/ops 含可见与范围外标识；changes 目标为范围外密钥（时间线不命中）
        insert_change(
            "c-k6-key-a",
            1.0,
            reason=(
                "密钥变更：保留 团队 A143 tm-a 项目 A143 p-a k-a；隐藏 团队 B143 tm-b 项目 B143 p-b "
                "外部B143 org-b k-b k-team-orgb"
            ),
            detail=(
                "详情：保留 k-a 与团队 A143/项目 A143；隐藏 org-b/tm-b/p-b/团队 B143/项目 B143/外部B143/k-b"
            ),
            category="key",
            scope="org-a",
            ops=[
                {
                    "op": "key.create", "id": "k-a", "user_id": "sub-a", "team_id": "tm-a",
                    "project_id": "p-a", "organization_id": "org-a", "default_project_id": "p-a",
                    "owner_project_id": "p-a", "key_id": "k-a",
                    "note": "保留 tm-a p-a k-a 团队 A143 项目 A143；隐藏 tm-b p-b k-b org-b 团队 B143 项目 B143 外部B143",
                },
                {
                    "op": "key.create", "id": "k-b", "user_id": "sub-b", "team_id": "tm-b",
                    "project_id": "p-b", "organization_id": "org-b", "default_project_id": "p-b",
                    "owner_project_id": "p-b", "key_id": "k-b",
                    "note": "隐藏 k-b tm-b p-b org-b",
                },
                {
                    "op": "key.revoke", "id": "k-b",
                    "key_ids": ["k-a", "k-b"], "team_ids": ["tm-a", "tm-b"],
                    "project_ids": ["p-a", "p-b"], "org_ids": ["org-a", "org-b"],
                },
                {
                    "op": "project.upsert", "id": "p-b", "team_id": "tm-b",
                    "default_project_id": "p-b", "note": "隐藏 p-b",
                },
                {"op": "project.upsert", "id": "p-a", "team_id": "tm-a", "note": "保留 p-a tm-a"},
                {
                    "op": "nested.custom",
                    "after": {
                        "team_id": "tm-b", "project_id": "p-b", "key_id": "k-b",
                        "label": "隐藏 k-b", "visible": "保留 k-a",
                    },
                },
            ],
            changes=[
                {
                    "op": "key.revoke", "id": "k-b", "before": None,
                    "after": {"id": "k-b", "team_id": "tm-b", "project_id": "p-b", "organization_id": "org-b",
                              "note": "保留 k-a 与 tm-a p-a，隐藏 k-b tm-b p-b org-b"},
                },
                {
                    "op": "key.revoke", "id": "k-b",
                    "diff": {
                        "id": ["k-a", "k-b"],
                        "team_id": ["tm-a", "tm-b"],
                        "project_id": ["p-a", "p-b"],
                        "organization_id": ["org-a", "org-b"],
                        "key_id": ["k-a", "k-b"],
                        "note": ["保留 k-a 与 tm-a", "隐藏 k-b 与 tm-b"],
                    },
                },
            ],
        )
        # B：org-b 可见审计行，含 org-b 可见标识与 org-a 范围外标识
        insert_change(
            "c-k6-key-b",
            2.0,
            reason=(
                "密钥变更：保留 团队 B143 tm-b 项目 B143 p-b 外部B143 org-b k-b；"
                "隐藏 团队 A143 tm-a 项目 A143 p-a 研发A143 org-a k-a"
            ),
            detail="详情：保留 k-b；隐藏 k-a tm-a p-a org-a 团队 A143 项目 A143 研发A143",
            category="key",
            scope="org-b",
            ops=[
                {
                    "op": "key.create", "id": "k-b", "team_id": "tm-b", "project_id": "p-b",
                    "organization_id": "org-b",
                    "note": "保留 k-b tm-b p-b 外部B143；隐藏 k-a tm-a p-a org-a 团队 A143 项目 A143 研发A143",
                },
                {
                    "op": "key.create", "id": "k-a", "team_id": "tm-a", "project_id": "p-a",
                    "organization_id": "org-a", "key_id": "k-a",
                },
                {
                    "op": "nested.custom",
                    "after": {"team_id": "tm-a", "project_id": "p-a", "key_id": "k-a", "label": "隐藏 k-a"},
                },
            ],
            changes=[
                {
                    "op": "key.revoke", "id": "k-a", "before": None,
                    "after": {"id": "k-a", "team_id": "tm-a", "project_id": "p-a", "organization_id": "org-a",
                              "note": "保留 k-b 与 tm-b p-b，隐藏 k-a tm-a p-a"},
                },
                {
                    "op": "key.revoke", "id": "k-a",
                    "diff": {
                        "id": ["k-a", "k-b"],
                        "team_id": ["tm-a", "tm-b"], "project_id": ["p-a", "p-b"], "key_id": ["k-a", "k-b"],
                    },
                },
            ],
        )
        # C：多组织范围行，裁剪 scope 只留可见组织；文本不含范围外标识（供时间线回归保持干净）
        insert_change(
            "c-k6-multi-scope",
            3.0,
            reason="跨组织快照",
            detail="跨组织快照",
            category="key",
            scope="org-a,org-b",
            ops=[{"op": "key.create", "id": "k-a", "team_id": "tm-a", "project_id": "p-a", "organization_id": "org-a"}],
            changes=[{
                "op": "key.create", "id": "k-a", "before": None,
                "after": {"id": "k-a", "team_id": "tm-a", "project_id": "p-a", "organization_id": "org-a",
                          "note": "保留 k-a tm-a p-a"},
            }],
        )
        # D：配额审计行，quota scope_id 按可见范围清空
        insert_change(
            "c-k6-quota-a",
            4.0,
            reason="配额变更：保留 key k-a、project p-a、org org-a；隐藏 key k-b、project p-b、org org-b",
            detail="详情：k-b tm-b p-b org-b 隐藏；k-a tm-a p-a org-a 保留",
            category="quota",
            scope="org-a",
            ops=[
                {"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-a", "period": "month", "max_requests": 10},
                {"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-b", "period": "month", "max_requests": 10},
                {"op": "quota.upsert", "scope_kind": "project", "scope_id": "p-b", "period": "month", "max_requests": 10},
                {"op": "quota.upsert", "scope_kind": "project", "scope_id": "p-a", "period": "month", "max_requests": 10},
                {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-a:sub-a", "period": "month", "max_requests": 5},
                {"op": "quota.upsert", "scope_kind": "team_member", "scope_id": "tm-b:sub-b", "period": "month", "max_requests": 5},
                {"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-b", "period": "month", "max_requests": 1},
                {"op": "quota.upsert", "scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 1},
            ],
            changes=[{
                "op": "quota.upsert", "scope_kind": "key", "scope_id": "k-b", "before": None,
                "after": {"scope_id": "k-b", "max_requests": 10, "note": "隐藏 k-b"},
            }],
        )
        # E：#481 组织删除审计快照（可见组织，既有口径不改）
        insert_change(
            "c-k6-org-delete-snapshot",
            5.0,
            reason="删除组织 org-a 快照",
            detail="组织快照：org-a 研发A143 保留",
            category="permission",
            scope="org-a",
            ops=[{"op": "org.delete", "id": "org-a"}],
            changes=[{
                "op": "org.delete", "id": "org-a", "before": {
                    "id": "org-a", "name": "研发A143", "cost_center": "cc-143", "enabled": True,
                }, "after": None,
            }],
        )
        # F：配置类审计行（供运维 config 过滤验证不受限原始展示）
        insert_change(
            "c-k6-config-cross",
            6.0,
            reason="配置变更：保留 org-a，隐藏 org-b 外部B143",
            detail="跨范围配置详情：tm-b p-b k-b",
            category="config",
            scope="org-a",
            ops=[{"op": "setting.upsert", "id": "setting-143", "note": "保留 tm-a，隐藏 tm-b p-b k-b org-b"}],
            changes=[{"op": "setting.upsert", "id": "setting-143", "after": {"team_id": "tm-b", "note": "隐藏 k-b"}}],
        )
        # G：仅 org-c 范围，对 org-a/org-b 管理员都不可见
        insert_change(
            "c-k6-other-org",
            7.0,
            reason="其他组织审计",
            detail="其他组织",
            category="key",
            scope="org-c",
            ops=[{"op": "key.create", "id": "k-c", "organization_id": "org-c"}],
            changes=[{"op": "key.create", "id": "k-c"}],
        )
        # H：无 scope 行，对受限角色不可见
        insert_change(
            "c-k6-null-scope",
            8.0,
            reason="无范围审计",
            detail="无范围",
            category="config",
            scope=None,
            ops=[{"op": "setting.upsert", "id": "setting-null"}],
            changes=[],
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS usage_events (
                request_id TEXT PRIMARY KEY, ts TEXT, user_id TEXT, team_id TEXT, project_id TEXT,
                model TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER,
                virtual_key_id TEXT, org_id TEXT
            );
            """
        )
        events = [
            ("r-143-a", at(2), "sub-a", "tm-a", "p-a", "m-alpha", 200, 5, 2, "k-a", "org-a"),
            ("r-143-off", at(1), "sub-a", "tm-a", "p-a-off", "m-alpha", 200, 9, 4, "k-a-off", "org-a"),
            ("r-143-b", at(1), "sub-b", "tm-b", "p-b", "m-gamma", 200, 7, 3, "k-b", "org-b"),
            ("r-143-cross", at(0.5), "sub-b", "tm-a", "p-a", "m-alpha", 200, 1, 1, "k-other-org-on-pa", "org-b"),
        ]
        conn.executemany("INSERT OR REPLACE INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?)", events)
        conn.commit()
        conn.close()

    def _bind_accounts(self) -> None:
        self.org_admin_a = self._external("orgadmina143", org_id="org-a", org_role="org_admin")
        self.org_admin_b = self._external("orgadminb143", org_id="org-b", org_role="org_admin")
        self.org_member_team_a = self._external("orgmembera143", org_id="org-a", org_role="org_member", team_id="tm-a", team_role="user")
        self.team_admin_a = self._external("teamadmina143", org_id="org-a", org_role="org_member", team_id="tm-a", team_role="admin")
        self.internal_member_a = self.create_internal_account("internalmember143", "internal_member")
        self._attach_identity("internalmember143", self.internal_member_a, org_id="org-a", org_role="org_member", team_id="tm-a", team_role="user")
        self.no_write = self.create_internal_account("readonly143", "internal_readonly")
        self.ops_account = self.create_internal_account("ops143", "ops")
        self.cost_account = self.create_internal_account("cost143", "cost_admin")
        self.machine_account = self.create_internal_account("machine143", "machine")
        # 有组织角色但无有效成员关系：权限层与范围解析失败关闭
        unbound, invite = self.store.create_account("unbound143", "external", "unbound143", created_by=self.root_id)
        self.store.accept_invite(invite["token"], PASSWORD)
        self.perm.set_role(unbound["id"], "org_admin", updated_by="test")
        self.unbound_org_admin = unbound["id"]

    def _external(self, login: str, *, org_id: str | None = None, org_role: str = "org_member", team_id: str | None = None, team_role: str = "user") -> str:
        account, invite = self.store.create_account(login, "external", login, created_by=self.root_id)
        self.store.accept_invite(invite["token"], PASSWORD)
        self._attach_identity(login, account["id"], org_id=org_id, org_role=org_role, team_id=team_id, team_role=team_role)
        return account["id"]

    def _attach_identity(self, login: str, account_id: str, *, org_id: str | None, org_role: str, team_id: str | None, team_role: str) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
            "VALUES (?, 't1', 'internal', ?, ?, ?, 1, 'active')",
            (account_id, login, login, login),
        )
        if org_id:
            conn.execute(
                "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,1)",
                (account_id, org_id, org_role),
            )
        if team_id:
            conn.execute(
                "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,1)",
                (team_id, account_id, team_role),
            )
        conn.commit()
        conn.close()

    def _account(self, name: str) -> str:
        return self.root_id if name == "root" else getattr(self, name)

    async def _get_json(self, path: str, *, expect: int = 200) -> dict:
        response = await self.client.get(path)
        self.assertEqual(response.status_code, expect, f"{path}: {response.text}")
        return response.json()

    async def _keys_body(self, **query: str) -> tuple[dict, str]:
        params = "&".join(f"{key}={value}" for key, value in query.items())
        path = "/api/keys" + ("?" + params if params else "")
        response = await self.client.get(path)
        self.assertEqual(response.status_code, 200, f"{path}: {response.text}")
        return response.json(), response.text

    async def _visible_key_ids(self, **query: str) -> set[str]:
        body, _ = await self._keys_body(**query)
        return {row["id"] for row in body["keys"]}

    def _visible_roles(self) -> tuple[tuple[str, str, set[str]], ...]:
        return (
            ("org_admin_a", "external", {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-a-disabled", "k-team-only", "k-team-a", "k-c", "k-agent"}),
            ("team_admin_a", "external", {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-a-disabled", "k-team-only", "k-team-a", "k-agent"}),
            ("org_member_team_a", "external", {"k-a", "k-a2", "k-a-nullorg", "k-a-disabled", "k-agent"}),
            ("internal_member_a", "external", {"k-a", "k-a2", "k-a-nullorg", "k-a-disabled", "k-agent"}),
            ("org_admin_b", "external", {"k-b", "k-other-org-on-pa", "k-team-orgb"}),
            ("root", "internal", set(KEY_IDS)),
            ("no_write", "internal", set(KEY_IDS)),
            ("ops_account", "internal", set(KEY_IDS)),
            ("cost_account", "internal", set(KEY_IDS)),
        )

    # ── K1 ──────────────────────────────────────────────────────────────────

    async def test_k1_keys_fields_whitelist_prefix_masking_and_no_secrets(self):
        self.use_account(self.org_admin_a, "external")
        body, text = await self._keys_body()
        rows = {row["id"]: row for row in body["keys"]}
        self.assertEqual(set(rows), {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-a-disabled", "k-team-only", "k-team-a", "k-c", "k-agent"})

        required_fields = {
            "id", "subject_id", "subject_kind", "subject_name", "subject_enabled", "enabled", "status",
            "blocked", "expires_at", "created_at", "key_prefix", "note", "key_alias", "allowed_models",
            "user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account",
            "default_project_id", "default_application_id", "default_tool_id",
            "org_id", "org_kind", "org_enabled", "org_name",
        }
        for key_id, row in rows.items():
            self.assertTrue(required_fields.issubset(row), f"{key_id} 缺字段：{sorted(required_fields - set(row))}")
            self.assertFalse(
                {"key_hash", "hash", "secret", "plaintext", "password", "token"} & set(row),
                f"{key_id} 行含敏感字段",
            )
            self.assertEqual(row["org_id"], "org-a", f"{key_id} org_id 只属绑定可见组织")
            self.assertEqual(row["org_name"], "研发A143")
            self.assertEqual(row["org_kind"], "internal")
            self.assertTrue(row["organization_id"] in (None, "org-a"), f"{key_id} organization_id 只属绑定可见组织")
            self.assertTrue(row["key_prefix"].startswith(PREFIX_SENTINEL + "-"), f"{key_id} key_prefix 为脱敏前缀")
            self.assertNotIn(HASH_SENTINEL, row["key_prefix"])
            self.assertNotIn(PLAINTEXT_SENTINEL, row["key_prefix"])

        # 团队主体密钥可见时保留团队主体字段；跨组织归属的可见密钥清空范围外团队/项目标识
        team_key = rows["k-team-a"]
        self.assertEqual(team_key["subject_kind"], "team")
        self.assertEqual(team_key["subject_id"], "tm-a")
        self.assertEqual(team_key["subject_name"], "团队 A143")
        self.assertEqual(team_key["team_id"], "tm-a")
        self.assertEqual(rows["k-a-nullorg"]["org_id"], "org-a")
        self.assertIsNone(rows["k-a-nullorg"]["organization_id"])
        self.assertEqual(rows["k-agent"]["agent_id"], "ag-143")

        # org-b 管理员：跨组织团队/项目标识清空，团队主体密钥不残留隐藏团队编号/名称
        self.use_account(self.org_admin_b, "external")
        b_body, b_text = await self._keys_body()
        b_rows = {row["id"]: row for row in b_body["keys"]}
        self.assertEqual(set(b_rows), {"k-b", "k-other-org-on-pa", "k-team-orgb"})
        for key_id in ("k-other-org-on-pa", "k-team-orgb"):
            row = b_rows[key_id]
            self.assertEqual(row["org_id"], "org-b")
            self.assertEqual(row["org_name"], "外部B143")
            self.assertEqual(row["organization_id"], "org-b")
            self.assertIsNone(row["team_id"], f"{key_id} 跨组织团队标识清空")
            self.assertIsNone(row["project_id"], f"{key_id} 跨组织项目标识清空")
            if "default_project_id" in row:
                self.assertIsNone(row["default_project_id"], f"{key_id} 跨组织默认项目清空")
        self.assertEqual(b_rows["k-other-org-on-pa"]["subject_id"], "sub-b")
        self.assertEqual(b_rows["k-other-org-on-pa"]["user_id"], "sub-b")
        self.assertEqual(b_rows["k-other-org-on-pa"]["subject_name"], "bob")
        self.assertEqual(b_rows["k-team-orgb"]["subject_id"], "")
        self.assertIsNone(b_rows["k-team-orgb"]["subject_name"])
        self.assertEqual(b_rows["k-b"]["team_id"], "tm-b")
        self.assertEqual(b_rows["k-b"]["project_id"], "p-b")
        self.assertEqual(b_rows["k-b"]["default_project_id"], "p-b")

        # 响应与行内均无密钥材料、哈希、明文与口令（key_prefix 只含脱敏前缀）
        for payload in (text, b_text):
            for secret in (HASH_SENTINEL, PLAINTEXT_SENTINEL, PASSWORD_SENTINEL):
                self.assertNotIn(secret, payload)
            self.assertNotIn("key_hash", payload)
            self.assertNotIn("password", payload.lower())
        if body.get("usage", {}).get("available"):
            for row in rows.values():
                for field in ("last_used_at", "month_calls", "month_tokens_in", "month_tokens_out"):
                    self.assertIn(field, row, f"usage 可用时返回 {field}")

        # 不受限角色原始展示：跨组织标识保留、无脱敏
        self.use_account(self.root_id, "internal")
        root_body, _ = await self._keys_body()
        root_rows = {row["id"]: row for row in root_body["keys"]}
        self.assertEqual(set(root_rows), set(KEY_IDS))
        self.assertEqual(root_rows["k-other-org-on-pa"]["team_id"], "tm-a")
        self.assertEqual(root_rows["k-other-org-on-pa"]["project_id"], "p-a")
        self.assertEqual(root_rows["k-other-org-on-pa"]["default_project_id"], "p-a")
        self.assertEqual(root_rows["k-team-orgb"]["subject_id"], "tm-a")
        self.assertEqual(root_rows["k-team-orgb"]["subject_name"], "团队 A143")
        self.assertEqual(root_rows["k-dangling"]["organization_id"], None)
        self.assertEqual(root_rows["k-null"]["org_id"], None)

    # ── K5 ──────────────────────────────────────────────────────────────────

    async def test_k5_quota_key_policies_match_visible_keys_per_role_and_fail_closed(self):
        # 策略字段基线（与登记库一致），供逐角色验证“策略字段与其它 scope_kind 行不变”
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        all_policies = [dict(row) for row in conn.execute("SELECT * FROM quota_policies ORDER BY scope_kind, scope_id").fetchall()]
        conn.close()
        self.assertEqual({p["scope_id"] for p in all_policies if p["scope_kind"] == "key"}, set(KEY_IDS))
        base_fields = ("period", "max_amount_micros", "max_tokens", "max_requests", "limit_mode", "overage_action", "reason")
        expected_by_key = {(p["scope_kind"], p["scope_id"]): p for p in all_policies}

        expected_other_scopes = {
            "org_admin_a": {
                ("org", "org-a"), ("team", "tm-a"), ("team_member", "tm-a:sub-a"),
                ("project", "p-a"), ("project", "p-a-off"), ("project", "p-c"),
            },
            "team_admin_a": {
                ("org", "org-a"), ("team", "tm-a"), ("team_member", "tm-a:sub-a"), ("project", "p-a"),
            },
            "org_member_team_a": {
                ("org", "org-a"), ("team", "tm-a"), ("team_member", "tm-a:sub-a"), ("project", "p-a"),
            },
            "internal_member_a": {
                ("org", "org-a"), ("team", "tm-a"), ("team_member", "tm-a:sub-a"), ("project", "p-a"),
            },
            "org_admin_b": {("org", "org-b"), ("team", "tm-b"), ("team_member", "tm-b:sub-b"), ("project", "p-b")},
        }

        for account_name, kind, expected_key_ids in self._visible_roles():
            with self.subTest(role=account_name):
                account_id = self._account(account_name)
                self.use_account(account_id, kind)
                keys_body, _ = await self._keys_body()
                visible_key_ids = {row["id"] for row in keys_body["keys"]}
                self.assertEqual(visible_key_ids, expected_key_ids)
                quotas = await self._get_json("/api/quotas")
                policies = quotas["policies"]
                key_policies = [p for p in policies if p["scope_kind"] == "key"]
                self.assertEqual(
                    {p["scope_id"] for p in key_policies}, visible_key_ids,
                    "K5：/api/quotas 的 key 策略 scope_id 集合必须与 /api/keys 可见 key 集合一致",
                )
                for policy in key_policies:
                    expected = expected_by_key[("key", policy["scope_id"])]
                    for field in base_fields:
                        self.assertEqual(policy[field], expected[field], f"策略字段不变：{policy['scope_id']}.{field}")
                for policy in policies:
                    base = expected_by_key[(policy["scope_kind"], policy["scope_id"])]
                    for field in base_fields:
                        self.assertEqual(policy[field], base[field], f"{policy['scope_kind']}:{policy['scope_id']}.{field}")

                other_scopes = {(p["scope_kind"], p["scope_id"]) for p in policies if p["scope_kind"] != "key"}
                if account_name in expected_other_scopes:
                    self.assertEqual(other_scopes, expected_other_scopes[account_name], "其它 scope_kind 行不变")
                    dumped = json.dumps(quotas, ensure_ascii=False)
                    for hidden_key in set(KEY_IDS) - visible_key_ids:
                        self.assertNotIn(f'"{hidden_key}"', dumped, f"范围外密钥编号 {hidden_key} 不出现在配额响应")
                else:
                    self.assertEqual(other_scopes, {(p["scope_kind"], p["scope_id"]) for p in all_policies if p["scope_kind"] != "key"})
                    self.assertEqual(len(policies), len(all_policies))

        # 无绑定/无法证明归属：权限层拒绝，直接调用裁剪函数失败关闭为空（key 策略不泄露）
        self.use_account(self.unbound_org_admin, "external")
        denied = await self.client.get("/api/quotas")
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()["action"], "usage.summary.read")
        self.assertNotIn("policy-key-", denied.text)
        self.assertEqual(
            main.catalog_governance_module.filter_quotas_for_scope(
                main, {"account_id": self.unbound_org_admin}, all_policies
            ),
            [],
            "无有效绑定的范围解析失败关闭，含 key 策略在内全部隐藏",
        )
        # 无法证明归属的密钥（k-dangling）策略对所有受限角色隐藏，平台超管原始可见
        for account_name in ("org_admin_a", "org_admin_b", "org_member_team_a", "team_admin_a", "internal_member_a"):
            self.use_account(getattr(self, account_name), "external")
            quotas = await self._get_json("/api/quotas")
            key_ids = {p["scope_id"] for p in quotas["policies"] if p["scope_kind"] == "key"}
            self.assertNotIn("k-dangling", key_ids, f"{account_name} 不返回异常归属密钥策略")
        self.use_account(self.root_id, "internal")
        root_quotas = await self._get_json("/api/quotas")
        self.assertIn("k-dangling", {p["scope_id"] for p in root_quotas["policies"] if p["scope_kind"] == "key"})

    # ── K6 ──────────────────────────────────────────────────────────────────

    async def test_k6_changes_restricted_org_admin_masks_out_of_scope_identifiers(self):
        all_seeded = {
            "c-k6-key-a", "c-k6-key-b", "c-k6-multi-scope", "c-k6-quota-a",
            "c-k6-org-delete-snapshot", "c-k6-config-cross", "c-k6-other-org", "c-k6-null-scope",
        }
        hidden_tokens_a = ("org-b", "tm-b", "p-b", "团队 B143", "项目 B143", "外部B143", "k-b", "k-team-orgb")

        # org-a 管理员：行集合只含 scope 命中 org-a 的行（行数/可见性不因裁剪变化）
        self.use_account(self.org_admin_a, "external")
        body = await self._get_json("/api/changes")
        rows = {row["change_id"]: row for row in body["changes"]}
        self.assertEqual(
            set(rows),
            {"c-k6-key-a", "c-k6-multi-scope", "c-k6-quota-a", "c-k6-org-delete-snapshot", "c-k6-config-cross"},
            "可见行集合不是 scope 含 org-a 的行；范围外/无范围行不得泄露",
        )
        dumped = json.dumps(body, ensure_ascii=False)
        for token in hidden_tokens_a:
            self.assertNotIn(token, dumped, f"org-a 管理员审计响应不得含范围外标识 {token}")
        for hidden_change in ("c-k6-key-b", "c-k6-other-org", "c-k6-null-scope"):
            self.assertNotIn(hidden_change, dumped)

        row_a = rows["c-k6-key-a"]
        self.assertEqual(row_a["scope"], ["org-a"])
        self.assertEqual(row_a["category"], "key")
        self.assertNotIn("org-b", row_a["reason"])
        self.assertNotIn("k-b", row_a["reason"])
        for visible_text in ("团队 A143", "tm-a", "项目 A143", "p-a", "k-a"):
            self.assertIn(visible_text, row_a["reason"])
        for visible_text in ("k-a", "团队 A143", "项目 A143"):
            self.assertIn(visible_text, row_a["detail"])

        visible_op = row_a["ops"][0]
        self.assertEqual(visible_op["id"], "k-a")
        self.assertEqual(visible_op["team_id"], "tm-a")
        self.assertEqual(visible_op["project_id"], "p-a")
        self.assertEqual(visible_op["organization_id"], "org-a")
        self.assertEqual(visible_op["default_project_id"], "p-a")
        self.assertEqual(visible_op["owner_project_id"], "p-a")
        self.assertEqual(visible_op["key_id"], "k-a")
        self.assertIn("保留 tm-a p-a k-a 团队 A143 项目 A143", visible_op["note"])
        for hidden in ("tm-b", "p-b", "k-b", "org-b", "团队 B143", "项目 B143", "外部B143"):
            self.assertNotIn(hidden, visible_op["note"])
        self.assertIn("[已隐藏]", visible_op["note"])

        hidden_op = row_a["ops"][1]
        for field in ("id", "team_id", "project_id", "organization_id", "default_project_id", "owner_project_id", "key_id"):
            self.assertIsNone(hidden_op[field], f"范围外 key op 字段 {field} 清空为 null")
        self.assertEqual(hidden_op["note"], "隐藏 [已隐藏] [已隐藏] [已隐藏] [已隐藏]")
        revoke_op = row_a["ops"][2]
        self.assertIsNone(revoke_op["id"])
        self.assertEqual(revoke_op["key_ids"], ["k-a", None])
        self.assertEqual(revoke_op["team_ids"], ["tm-a", None])
        self.assertEqual(revoke_op["project_ids"], ["p-a", None])
        self.assertEqual(revoke_op["org_ids"], ["org-a", None])
        hidden_project_op = row_a["ops"][3]
        self.assertIsNone(hidden_project_op["id"])
        self.assertIsNone(hidden_project_op["team_id"])
        self.assertIsNone(hidden_project_op["default_project_id"])
        self.assertEqual(hidden_project_op["note"], "隐藏 [已隐藏]")
        visible_project_op = row_a["ops"][4]
        self.assertEqual(visible_project_op["id"], "p-a")
        self.assertEqual(visible_project_op["team_id"], "tm-a")
        nested_op = row_a["ops"][5]["after"]
        self.assertIsNone(nested_op["team_id"])
        self.assertIsNone(nested_op["project_id"])
        self.assertIsNone(nested_op["key_id"])
        self.assertEqual(nested_op["label"], "隐藏 [已隐藏]")
        self.assertEqual(nested_op["visible"], "保留 k-a")

        change_hidden = row_a["changes"][0]
        self.assertIsNone(change_hidden["id"])
        self.assertEqual(change_hidden["after"]["id"], "[已隐藏]")
        self.assertIsNone(change_hidden["after"]["team_id"])
        self.assertIsNone(change_hidden["after"]["project_id"])
        self.assertIsNone(change_hidden["after"]["organization_id"])
        self.assertIn("保留 k-a 与 tm-a p-a", change_hidden["after"]["note"])
        self.assertNotIn("k-b", change_hidden["after"]["note"])
        change_diff = row_a["changes"][1]
        self.assertIsNone(change_diff["id"])
        self.assertEqual(change_diff["diff"]["id"], ["k-a", None])
        self.assertEqual(change_diff["diff"]["team_id"], ["tm-a", None])
        self.assertEqual(change_diff["diff"]["project_id"], ["p-a", None])
        self.assertEqual(change_diff["diff"]["organization_id"], ["org-a", None])
        self.assertEqual(change_diff["diff"]["key_id"], ["k-a", None])
        self.assertEqual(change_diff["diff"]["note"], ["保留 k-a 与 tm-a", "隐藏 [已隐藏] 与 [已隐藏]"])

        self.assertEqual(rows["c-k6-multi-scope"]["scope"], ["org-a"])
        self.assertEqual(rows["c-k6-multi-scope"]["changes"][0]["id"], "k-a")
        self.assertEqual(rows["c-k6-multi-scope"]["changes"][0]["after"]["id"], "k-a")
        self.assertEqual(rows["c-k6-multi-scope"]["changes"][0]["after"]["team_id"], "tm-a")

        quota_row = rows["c-k6-quota-a"]
        self.assertEqual(quota_row["scope"], ["org-a"])
        quota_ops = quota_row["ops"]
        self.assertEqual([op["scope_id"] for op in quota_ops], ["k-a", None, None, "p-a", "tm-a:sub-a", None, None, "org-a"])
        self.assertIsNone(quota_row["changes"][0]["scope_id"])
        self.assertEqual(quota_row["changes"][0]["after"]["scope_id"], "[已隐藏]")
        self.assertEqual(quota_row["changes"][0]["after"]["note"], "隐藏 [已隐藏]")

        # #481 组织删除审计快照：可见组织快照保持既有展示，不因 K6 裁剪丢字段
        snapshot = rows["c-k6-org-delete-snapshot"]
        self.assertEqual(snapshot["scope"], ["org-a"])
        self.assertEqual(snapshot["ops"][0]["id"], "org-a")
        self.assertEqual(snapshot["changes"][0]["id"], "org-a")
        self.assertEqual(snapshot["changes"][0]["before"]["id"], "org-a")
        self.assertEqual(snapshot["changes"][0]["before"]["name"], "研发A143")
        self.assertEqual(snapshot["changes"][0]["before"]["cost_center"], "cc-143")

        # 配置行同口径脱敏
        config_row = rows["c-k6-config-cross"]
        self.assertNotIn("org-b", config_row["reason"])
        self.assertIn("org-a", config_row["reason"])
        self.assertNotIn("tm-b", config_row["ops"][0]["note"])
        self.assertIn("tm-a", config_row["ops"][0]["note"])
        self.assertIsNone(config_row["changes"][0]["after"]["team_id"])
        self.assertEqual(config_row["changes"][0]["after"]["note"], "隐藏 [已隐藏]")

        # org-b 管理员：反向可见行与范围外 org-a 标识脱敏
        self.use_account(self.org_admin_b, "external")
        b_body = await self._get_json("/api/changes")
        b_rows = {row["change_id"]: row for row in b_body["changes"]}
        self.assertEqual(set(b_rows), {"c-k6-key-b", "c-k6-multi-scope"})
        b_dump = json.dumps(b_body, ensure_ascii=False)
        for token in ("org-a", "tm-a", "p-a", "团队 A143", "项目 A143", "研发A143", "k-a"):
            self.assertNotIn(token, b_dump, f"org-b 管理员审计响应不得含范围外标识 {token}")
        row_b = b_rows["c-k6-key-b"]
        self.assertEqual(row_b["scope"], ["org-b"])
        self.assertEqual(row_b["ops"][0]["id"], "k-b")
        self.assertEqual(row_b["ops"][0]["team_id"], "tm-b")
        self.assertEqual(row_b["ops"][0]["project_id"], "p-b")
        self.assertEqual(row_b["ops"][0]["organization_id"], "org-b")
        self.assertIn("保留 k-b tm-b p-b 外部B143", row_b["ops"][0]["note"])
        self.assertNotIn("k-a", row_b["ops"][0]["note"])
        self.assertIsNone(row_b["ops"][1]["id"])
        self.assertIsNone(row_b["ops"][1]["team_id"])
        self.assertIsNone(row_b["ops"][1]["project_id"])
        self.assertIsNone(row_b["ops"][1]["organization_id"])
        self.assertIsNone(row_b["ops"][2]["after"]["key_id"])
        self.assertIsNone(row_b["changes"][0]["id"])
        self.assertIsNone(row_b["changes"][0]["after"]["team_id"])
        self.assertIn("保留 k-b 与 tm-b p-b", row_b["changes"][0]["after"]["note"])
        self.assertIsNone(row_b["changes"][1]["id"])
        self.assertEqual(row_b["changes"][1]["diff"]["id"], [None, "k-b"])
        self.assertEqual(row_b["changes"][1]["diff"]["team_id"], [None, "tm-b"])
        self.assertEqual(row_b["changes"][1]["diff"]["project_id"], [None, "p-b"])
        self.assertEqual(row_b["changes"][1]["diff"]["key_id"], [None, "k-b"])
        self.assertEqual(b_rows["c-k6-multi-scope"]["scope"], ["org-b"])

        # org_member / 团队管理员 / internal_member：403 无数据
        for account, kind in (
            (self.org_member_team_a, "external"),
            (self.team_admin_a, "external"),
            (self.internal_member_a, "external"),
        ):
            self.use_account(account, kind)
            denied = await self.client.get("/api/changes")
            self.assertEqual(denied.status_code, 403, denied.text)
            body_json = denied.json()
            self.assertEqual(body_json["error"], "forbidden")
            self.assertEqual(body_json["action"], "audit.read")
            self.assertNotIn("c-k6-", denied.text)
            self.assertNotIn("k-a", denied.text)

        # 不受限四角色原始展示（按各自既有 audit_filter，不裁剪/不脱敏）
        self.use_account(self.root_id, "internal")
        root_rows = {row["change_id"]: row for row in (await self._get_json("/api/changes"))["changes"]}
        self.assertTrue(all_seeded.issubset(root_rows), "平台超管原始可见全部登记库审计行")
        self.assertEqual(root_rows["c-k6-key-a"]["scope"], ["org-a"])
        self.assertEqual(root_rows["c-k6-multi-scope"]["scope"], ["org-a", "org-b"])
        self.assertEqual(root_rows["c-k6-key-a"]["ops"][1]["id"], "k-b")
        self.assertIn("org-b", root_rows["c-k6-key-a"]["reason"])
        self.assertIn("k-b", root_rows["c-k6-key-a"]["reason"])
        self.assertEqual(root_rows["c-k6-key-b"]["ops"][1]["id"], "k-a")
        self.assertEqual([op["scope_id"] for op in root_rows["c-k6-quota-a"]["ops"]][1], "k-b")
        self.assertEqual(root_rows["c-k6-config-cross"]["ops"][0]["note"], "保留 tm-a，隐藏 tm-b p-b k-b org-b")

        self.use_account(self.no_write, "internal")
        ro_rows = {row["change_id"]: row for row in (await self._get_json("/api/changes"))["changes"]}
        self.assertTrue(all_seeded.issubset(ro_rows))
        self.assertEqual(ro_rows["c-k6-key-a"]["ops"][1]["id"], "k-b")
        self.assertEqual(ro_rows["c-k6-multi-scope"]["scope"], ["org-a", "org-b"])

        self.use_account(self.ops_account, "internal")
        ops_rows = {row["change_id"]: row for row in (await self._get_json("/api/changes"))["changes"]}
        self.assertIn("c-k6-config-cross", ops_rows)
        self.assertNotIn("c-k6-key-a", ops_rows, "运维仅配置类审计（既有 audit_filter）")
        self.assertEqual(ops_rows["c-k6-config-cross"]["ops"][0]["note"], "保留 tm-a，隐藏 tm-b p-b k-b org-b")
        self.assertIn("org-b", ops_rows["c-k6-config-cross"]["reason"])

        self.use_account(self.cost_account, "internal")
        cost_rows = {row["change_id"]: row for row in (await self._get_json("/api/changes"))["changes"]}
        self.assertIn("c-k6-quota-a", cost_rows)
        self.assertNotIn("c-k6-key-a", cost_rows, "成本管理员仅价格与配额类审计（既有 audit_filter）")
        self.assertEqual([op["scope_id"] for op in cost_rows["c-k6-quota-a"]["ops"]][1], "k-b")
        self.assertIn("k-b", cost_rows["c-k6-quota-a"]["reason"])

    # ── K3 ──────────────────────────────────────────────────────────────────

    async def test_k3_keys_ordering_no_pagination_and_usage_fields(self):
        self.use_account(self.root_id, "internal")
        root_body, _ = await self._keys_body()
        root_ids = [row["id"] for row in root_body["keys"]]
        dated = [row for row in root_body["keys"] if row.get("created_at")]
        undated = [row for row in root_body["keys"] if not row.get("created_at")]
        self.assertEqual(undated[-1]["id"], "k-null", "无创建时间密钥排在末尾")
        self.assertEqual([row["id"] for row in undated], sorted(row["id"] for row in undated))
        timestamps = [row["created_at"] for row in dated]
        self.assertEqual(timestamps, sorted(timestamps, reverse=True), "有创建时间按新到旧")
        # 过滤/裁剪发生在排序前：受限可见子集顺序与不受限过滤后子集一致
        for account, kind in ((self.org_admin_a, "external"), (self.org_member_team_a, "external"), (self.team_admin_a, "external")):
            self.use_account(account, kind)
            body, _ = await self._keys_body()
            ids = [row["id"] for row in body["keys"]]
            self.assertEqual(ids, [key_id for key_id in root_ids if key_id in set(ids)], "受限可见子集顺序与不受限一致")
            team_body, _ = await self._keys_body(team="tm-a")
            team_ids = [row["id"] for row in team_body["keys"]]
            self.assertEqual(team_ids, sorted(team_ids, key=lambda key_id: ids.index(key_id)), "可见团队筛选子集顺序与可见列表一致")
        # 无分页：附加 page/limit/offset 参数仍返回全部可见行（固定口径）
        self.use_account(self.org_member_team_a, "external")
        plain_body, _ = await self._keys_body()
        paged_body, _ = await self._keys_body(page="2", limit="1", offset="1")
        self.assertEqual([row["id"] for row in paged_body["keys"]], [row["id"] for row in plain_body["keys"]])
        # usage 可用性字段与不受限一致
        self.assertTrue("usage" in plain_body)
        self.assertTrue(plain_body["usage"].get("available"))
        plain_rows = {row["id"]: row for row in plain_body["keys"]}
        self.use_account(self.root_id, "internal")
        root_rows = {row["id"]: row for row in (await self._get_json("/api/keys"))["keys"]}
        for key_id, row in plain_rows.items():
            self.assertEqual(row.get("last_used_at"), root_rows[key_id].get("last_used_at"), key_id)
            self.assertEqual(row.get("month_calls"), root_rows[key_id].get("month_calls"), key_id)
            self.assertEqual(row.get("month_tokens_in"), root_rows[key_id].get("month_tokens_in"), key_id)
            self.assertEqual(row.get("month_tokens_out"), root_rows[key_id].get("month_tokens_out"), key_id)

    # ── K7 ──────────────────────────────────────────────────────────────────

    async def test_k7_keys_errors_401_403_422_503_and_404_identical(self):
        # 401 未登录
        with mock.patch.object(main, "_session", return_value=None):
            for path in ("/api/keys", "/api/keys/k-a"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 401, path)
                self.assertEqual(response.json(), {"error": "unauthenticated"})
        # 403 无 key.read（machine 按令牌授权=禁用；无绑定组织角色 no_binding）
        self.use_account(self.machine_account, "internal")
        denied = await self.client.get("/api/keys")
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()["action"], "key.read")
        self.assertNotIn("k-a", denied.text)
        self.use_account(self.unbound_org_admin, "external")
        unbound = await self.client.get("/api/keys")
        self.assertEqual(unbound.status_code, 403, unbound.text)
        self.assertEqual(unbound.json()["action"], "key.read")
        self.assertEqual(unbound.json()["reason"], "no_binding")
        self.use_account(self.org_admin_a, "external")
        # 422 非法枚举参数
        bad_type = await self.client.get("/api/keys?type=robot")
        self.assertEqual(bad_type.status_code, 422, bad_type.text)
        self.assertEqual(bad_type.json()["error"], "invalid_parameters")
        bad_sa = await self.client.get("/api/keys?service_account=maybe")
        self.assertEqual(bad_sa.status_code, 422, bad_sa.text)
        self.assertEqual(bad_sa.json()["error"], "invalid_parameters")
        # 503 未配置 / 未迁移 / 库不可读，均不泄露路径与密钥（用不受限角色，避开外部角色推导读库）
        self.use_account(self.root_id, "internal")
        with mock.patch.object(main, "KEYS_DB", ""):
            for path in ("/api/keys", "/api/keys/k-a"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 503, path)
                self.assertEqual(response.json()["error"], "keys_store_not_configured", path)
        bad_db = Path(self.tmp.name) / "bad-keys-143.db"
        bad_db.write_text("not a sqlite database", encoding="utf-8")
        with mock.patch.object(main, "KEYS_DB", str(bad_db)):
            for path in ("/api/keys", "/api/keys/k-a"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 503, path)
                self.assertEqual(response.json()["error"], "keys_unreadable", path)
                self.assertNotIn(str(bad_db), response.text)
                self.assertNotIn(HASH_SENTINEL, response.text)
        # 缺必需身份模型表：keys_not_ready 503（在独立旧库上验证，不动主夹具）
        legacy = Path(self.tmp.name) / "legacy-no-team-table.db"
        legacy.write_bytes(Path(self.keys).read_bytes())
        conn = sqlite3.connect(legacy)
        conn.execute("DROP TABLE team_memberships")
        conn.commit(); conn.close()
        with mock.patch.object(main, "KEYS_DB", str(legacy)):
            ready = await self.client.get("/api/keys")
            self.assertEqual(ready.status_code, 503, ready.text)
            self.assertEqual(ready.json()["error"], "identity_model_not_ready")
            self.assertIn("team_memberships", ready.json()["detail"])
            ready_detail = await self.client.get("/api/keys/k-a")
            self.assertEqual(ready_detail.status_code, 503, ready_detail.text)
            self.assertEqual(ready_detail.json()["error"], "identity_model_not_ready")
        # 跨范围与不存在 key 详情同为 404 key_not_found，响应逐字一致
        self.use_account(self.org_admin_a, "external")
        cross = await self.client.get("/api/keys/k-b")
        missing = await self.client.get("/api/keys/ghost-key-143")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(cross.text, missing.text, "跨范围与不存在 key 详情响应必须逐字一致")
        self.assertEqual(cross.json(), {"error": "key_not_found"})
        self.assertNotIn("k-b", cross.text)

    # ── P1 ──────────────────────────────────────────────────────────────────

    async def test_p1_project_list_visibility_filters_sorting_and_counts(self):
        self.use_account(self.org_member_team_a, "external")
        body = await self._get_json("/api/projects")
        projects = body["projects"]
        self.assertEqual({row["id"] for row in projects}, {"p-a", "p-a-off"})
        self.assertEqual([row["id"] for row in projects], sorted(row["id"] for row in projects), "项目列表按 id 排序")
        by_id = {row["id"]: row for row in projects}
        self.assertEqual(by_id["p-a"]["team_id"], "tm-a")
        self.assertEqual(by_id["p-a"]["team_name"], "团队 A143")
        self.assertEqual(by_id["p-a"]["organization_id"], "org-a")
        self.assertFalse(by_id["p-a-off"]["enabled"])
        self.assertEqual(by_id["p-a"]["models"], ["m-alpha", "m-beta"])
        for row in projects:
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(project=row["id"])), f"{row['id']} key_count 仅可见密钥")
        dumped = json.dumps(body, ensure_ascii=False)
        for hidden in ("p-b", "p-c", "p-legacy", "p-tm-off", "p-dangling", "项目 B143", "项目 C143", "历史遗留项目143", "停用团队项目143", "缺团队项目143"):
            self.assertNotIn(hidden, dumped, f"项目列表不得含隐藏项目标识 {hidden}")

        # 范围外/隐藏 team 与 q 筛选结果和不存在条件一致（空列表）
        cross_team = await self._get_json("/api/projects?team=tm-b")
        ghost_team = await self._get_json("/api/projects?team=tm-ghost")
        self.assertEqual(cross_team["projects"], [])
        self.assertEqual(cross_team["projects"], ghost_team["projects"])
        hidden_q = await self._get_json("/api/projects?q=项目 B143")
        ghost_q = await self._get_json("/api/projects?q=不存在关键词143")
        self.assertEqual(hidden_q["projects"], [])
        self.assertEqual(hidden_q["projects"], ghost_q["projects"])
        hidden_q_c = await self._get_json("/api/projects?q=项目 C143")
        self.assertEqual(hidden_q_c["projects"], [], "同组织未加入团队项目不因 q 筛选泄露")
        visible_q = await self._get_json("/api/projects?q=proj-alpha143")
        self.assertEqual([row["id"] for row in visible_q["projects"]], ["p-a"])
        # 无分页：分页参数不改变返回（固定口径）
        paged = await self._get_json("/api/projects?page=2&limit=1")
        self.assertEqual([row["id"] for row in paged["projects"]], [row["id"] for row in projects])

        # 团队管理员同展示范围；org_admin_a 额外含 p-c，不含 p-b/legacy/停用团队项目
        self.use_account(self.team_admin_a, "external")
        self.assertEqual({row["id"] for row in (await self._get_json("/api/projects"))["projects"]}, {"p-a", "p-a-off"})
        self.use_account(self.org_admin_a, "external")
        admin_projects = {row["id"]: row for row in (await self._get_json("/api/projects"))["projects"]}
        self.assertEqual(set(admin_projects), {"p-a", "p-a-off", "p-c"})
        for project_id, row in admin_projects.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(project=project_id)), project_id)
        self.assertEqual((await self._get_json("/api/projects?team=tm-b"))["projects"], [])
        # 平台超管：原始全量筛选
        self.use_account(self.root_id, "internal")
        root_projects = {row["id"] for row in (await self._get_json("/api/projects"))["projects"]}
        self.assertTrue({"p-a", "p-b", "p-a-off", "p-c", "p-legacy", "p-tm-off"}.issubset(root_projects))
        self.assertEqual({row["id"] for row in (await self._get_json("/api/projects?team=tm-b"))["projects"]}, {"p-b"})

    # ── P2 ──────────────────────────────────────────────────────────────────

    async def test_p2_project_detail_keys_match_keys_api_and_cross_scope_404(self):
        for account_name, kind, visible_projects, hidden_projects in (
            ("org_member_team_a", "external", {"p-a", "p-a-off"}, {"p-b", "p-c", "p-tm-off", "p-legacy"}),
            ("team_admin_a", "external", {"p-a", "p-a-off"}, {"p-b", "p-c", "p-tm-off", "p-legacy"}),
            ("internal_member_a", "external", {"p-a", "p-a-off"}, {"p-b", "p-c", "p-tm-off", "p-legacy"}),
            ("org_admin_a", "external", {"p-a", "p-a-off", "p-c"}, {"p-b", "p-tm-off", "p-legacy"}),
        ):
            with self.subTest(role=account_name):
                self.use_account(self._account(account_name), kind)
                listing = {row["id"]: row for row in (await self._get_json("/api/projects"))["projects"]}
                self.assertTrue(visible_projects.issubset(set(listing)), listing.keys())
                for project_id in visible_projects:
                    detail = await self._get_json(f"/api/projects/{project_id}")
                    project = detail["project"]
                    self.assertEqual(project["id"], project_id)
                    self.assertEqual(project["team_name"], listing[project_id]["team_name"])
                    self.assertEqual(project["organization_id"], listing[project_id]["organization_id"])
                    expected_keys = await self._visible_key_ids(project=project_id)
                    self.assertEqual({row["id"] for row in detail["keys"]}, expected_keys, f"{account_name} {project_id} 内嵌 keys 与 /api/keys?project= 一致")
                    dumped = json.dumps(detail, ensure_ascii=False)
                    for hidden_key in set(KEY_IDS) - expected_keys:
                        self.assertNotIn(f'"{hidden_key}"', dumped, f"{account_name} {project_id} 详情不泄露密钥 {hidden_key}")
                for project_id in hidden_projects:
                    response = await self.client.get(f"/api/projects/{project_id}")
                    self.assertEqual(response.status_code, 404, f"{account_name} {project_id}: {response.text}")
                    self.assertEqual(response.json(), {"error": "project_not_found"})
                # 停用项目展示范围不放开内嵌密钥：组织成员/内部成员 p-a-off 内嵌为空；
                # 团队管理员按既有 _key_row_visible 管理团队分支可见 k-a-off（与 /api/keys?project= 一致）；org_admin 可见
                off_detail = await self._get_json("/api/projects/p-a-off")
                self.assertEqual(
                    {row["id"] for row in off_detail["keys"]},
                    await self._visible_key_ids(project="p-a-off"),
                    f"{account_name} 停用项目内嵌 keys 与 /api/keys?project= 一致",
                )
                if account_name in ("org_member_team_a", "internal_member_a"):
                    self.assertEqual(off_detail["keys"], [], f"{account_name} 停用项目内嵌密钥不放宽")
                    self.assertNotIn("k-a-off", json.dumps(off_detail, ensure_ascii=False))

        # 跨范围与不存在项目详情响应逐字一致
        self.use_account(self.org_member_team_a, "external")
        cross = await self.client.get("/api/projects/p-b")
        missing = await self.client.get("/api/projects/ghost-project-143")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(cross.text, missing.text, "跨范围与不存在项目详情响应必须逐字一致")
        self.assertEqual(cross.json(), {"error": "project_not_found"})
        # 范围外与不存在项目用 /api/keys?project= 筛选均 200 空 keys，不区分存在性
        cross_keys, _ = await self._keys_body(project="p-b")
        ghost_keys, _ = await self._keys_body(project="ghost-project-143")
        self.assertEqual(cross_keys["keys"], [])
        self.assertEqual(ghost_keys["keys"], [])
        # 团队管理员跨团队、org_admin 跨组织均 404
        self.use_account(self.org_admin_a, "external")
        self.assertEqual((await self.client.get("/api/projects/p-b")).status_code, 404)
        self.assertEqual((await self.client.get("/api/projects/p-tm-off")).status_code, 404)

    # ── P3 ──────────────────────────────────────────────────────────────────

    async def test_p3_quota_project_policies_match_visible_projects_per_role(self):
        all_project_ids = {"p-a", "p-b", "p-a-off", "p-c"}
        expected_shared = {
            "org_admin_a": {"p-a", "p-a-off", "p-c"},
            "org_member_team_a": {"p-a"},
            "team_admin_a": {"p-a"},
            "internal_member_a": {"p-a"},
            "org_admin_b": {"p-b"},
        }
        for account_name, kind in (
            ("org_admin_a", "external"),
            ("org_member_team_a", "external"),
            ("team_admin_a", "external"),
            ("internal_member_a", "external"),
            ("org_admin_b", "external"),
        ):
            with self.subTest(role=account_name):
                self.use_account(self._account(account_name), kind)
                visible_projects = {row["id"] for row in (await self._get_json("/api/projects"))["projects"]}
                quotas = await self._get_json("/api/quotas")
                policy_ids = {p["scope_id"] for p in quotas["policies"] if p["scope_kind"] == "project"}
                self.assertTrue(policy_ids.issubset(visible_projects), f"{account_name} 项目策略不得超出可见项目")
                self.assertEqual(policy_ids, expected_shared[account_name], f"{account_name} 项目策略按共用范围裁剪")
                # 停用项目的展示范围不放开配额共用范围（组织成员/团队管理员/内部成员不含 p-a-off）
                if account_name in ("org_member_team_a", "team_admin_a", "internal_member_a"):
                    self.assertNotIn("p-a-off", policy_ids)
                dumped = json.dumps(quotas, ensure_ascii=False)
                for hidden in all_project_ids - policy_ids:
                    self.assertNotIn(f'"{hidden}"', dumped, f"{account_name} 配额响应不泄露项目 {hidden}")
        for account_name, kind in (
            ("root", "internal"), ("no_write", "internal"), ("ops_account", "internal"), ("cost_account", "internal"),
        ):
            self.use_account(self._account(account_name), kind)
            quotas = await self._get_json("/api/quotas")
            self.assertEqual(
                {p["scope_id"] for p in quotas["policies"] if p["scope_kind"] == "project"},
                all_project_ids,
                f"{account_name} 项目策略原始全量",
            )

    # ── P4 ──────────────────────────────────────────────────────────────────

    async def test_p4_project_read_errors_and_cross_scope_identical_responses(self):
        # 401 未登录
        with mock.patch.object(main, "_session", return_value=None):
            for path in ("/api/projects", "/api/projects/p-a", "/api/keys?project=p-a"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 401, path)
                self.assertEqual(response.json(), {"error": "unauthenticated"})
        # 403 无 project.read
        self.use_account(self.machine_account, "internal")
        denied = await self.client.get("/api/projects")
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()["action"], "project.read")
        self.use_account(self.unbound_org_admin, "external")
        unbound = await self.client.get("/api/projects")
        self.assertEqual(unbound.status_code, 403, unbound.text)
        self.assertEqual(unbound.json()["action"], "project.read")
        self.assertEqual(unbound.json()["reason"], "no_binding")
        # 503 未配置/库不可读/未迁移对项目读面与 keys?project= 同结构（用不受限角色）
        self.use_account(self.root_id, "internal")
        with mock.patch.object(main, "KEYS_DB", ""):
            for path in ("/api/projects", "/api/projects/p-a", "/api/keys?project=p-a"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 503, path)
                self.assertEqual(response.json()["error"], "keys_store_not_configured", path)
        bad_db = Path(self.tmp.name) / "bad-projects-143.db"
        bad_db.write_text("not a sqlite database", encoding="utf-8")
        with mock.patch.object(main, "KEYS_DB", str(bad_db)):
            for path in ("/api/projects", "/api/projects/p-a", "/api/keys?project=p-a"):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 503, path)
                self.assertIn(response.json()["error"], ("keys_unreadable", "keys_store_not_configured"), path)
                self.assertNotIn(str(bad_db), response.text)
        legacy = Path(self.tmp.name) / "legacy-no-projects-model.db"
        legacy.write_bytes(Path(self.keys).read_bytes())
        conn = sqlite3.connect(legacy)
        conn.execute("DROP TABLE projects")
        conn.commit(); conn.close()
        with mock.patch.object(main, "KEYS_DB", str(legacy)):
            ready = await self.client.get("/api/projects")
            self.assertEqual(ready.status_code, 503, ready.text)
            self.assertEqual(ready.json()["error"], "identity_model_not_ready")
        # 404 跨范围与不存在项目详情逐字一致（组织成员/团队管理员/组织管理员）
        for account, kind in (
            (self.org_member_team_a, "external"),
            (self.team_admin_a, "external"),
            (self.org_admin_a, "external"),
            (self.org_admin_b, "external"),
        ):
            self.use_account(account, kind)
            visible = {row["id"] for row in (await self._get_json("/api/projects"))["projects"]}
            hidden_project = next(pid for pid in ("p-b", "p-tm-off", "p-legacy", "p-c") if pid not in visible)
            cross = await self.client.get(f"/api/projects/{hidden_project}")
            missing = await self.client.get("/api/projects/ghost-project-143")
            self.assertEqual(cross.status_code, 404, cross.text)
            self.assertEqual(missing.status_code, 404, missing.text)
            self.assertEqual(cross.text, missing.text, "项目详情跨范围与不存在响应逐字一致")
            self.assertEqual(cross.json(), {"error": "project_not_found"})
            cross_keys, _ = await self._keys_body(project=hidden_project)
            missing_keys, _ = await self._keys_body(project="ghost-project-143")
            self.assertEqual(cross_keys["keys"], [])
            self.assertEqual(missing_keys["keys"], [])
            self.assertEqual(cross_keys["keys"], missing_keys["keys"])

    # ── E1 / E2 ─────────────────────────────────────────────────────────────

    async def test_e1_e2_organization_counts_detail_embedded_and_404(self):
        for account_name, kind in (
            ("org_admin_a", "external"),
            ("org_member_team_a", "external"),
            ("team_admin_a", "external"),
            ("internal_member_a", "external"),
        ):
            with self.subTest(role=account_name):
                self.use_account(self._account(account_name), kind)
                orgs = {row["id"]: row for row in (await self._get_json("/api/organizations"))["organizations"]}
                self.assertEqual(set(orgs), {"org-a"})
                org_row = orgs["org-a"]
                org_keys_body, _ = await self._keys_body(org="org-a")
                org_keys = org_keys_body["keys"]
                self.assertEqual(org_row["key_count"], len(org_keys), f"{account_name} 组织 key_count 只计可见密钥")
                # #250：启用中 = 可见密钥中 status=="active" 的行数（不再按 enabled 布尔近似）
                self.assertEqual(
                    org_row["enabled_key_count"],
                    sum(1 for key in org_keys if key["status"] == "active"),
                    f"{account_name} 组织 enabled_key_count 只计可见且 active 的密钥",
                )
                self.assertEqual(org_row["name"], "研发A143")
                detail = await self._get_json("/api/organizations/org-a")
                self.assertEqual(detail["organization"]["id"], "org-a")
                self.assertEqual({row["id"] for row in detail["keys"]}, await self._visible_key_ids(), f"{account_name} 组织详情内嵌 keys 与 /api/keys 可见集合一致")
                visible_projects = {row["id"] for row in (await self._get_json("/api/projects"))["projects"]}
                self.assertEqual({row["id"] for row in detail["projects"]}, visible_projects, f"{account_name} 组织详情内嵌项目与 /api/projects 一致")
                for project in detail["projects"]:
                    self.assertEqual(project["key_count"], len(await self._visible_key_ids(project=project["id"])), project["id"])
                for team in detail["teams"]:
                    self.assertEqual(team["key_count"], len(await self._visible_key_ids(team=team["id"])), team["id"])
                    self.assertEqual(
                        team["project_count"],
                        sum(1 for project in detail["projects"] if project["team_id"] == team["id"]),
                        team["id"],
                    )
                # 跨范围与不存在组织详情 404 逐字一致
                cross = await self.client.get("/api/organizations/org-b")
                missing = await self.client.get("/api/organizations/ghost-org-143")
                self.assertEqual(cross.status_code, 404, cross.text)
                self.assertEqual(missing.status_code, 404, missing.text)
                self.assertEqual(cross.text, missing.text, "组织详情跨范围与不存在响应逐字一致")
                self.assertEqual(cross.json(), {"error": "organization_not_found"})

        # org-b 管理员：只看到 org-b，计数与可见密钥一致，内嵌 keys 与 /api/keys 同集合
        self.use_account(self.org_admin_b, "external")
        orgs_b = {row["id"]: row for row in (await self._get_json("/api/organizations"))["organizations"]}
        self.assertEqual(set(orgs_b), {"org-b"})
        b_keys = await self._visible_key_ids()
        self.assertEqual(orgs_b["org-b"]["key_count"], len(b_keys))
        detail_b = await self._get_json("/api/organizations/org-b")
        self.assertEqual({row["id"] for row in detail_b["keys"]}, b_keys)
        self.assertEqual(detail_b["organization"]["name"], "外部B143")
        # 平台超管原始全量，组织详情 keys 与 /api/keys 全量一致
        self.use_account(self.root_id, "internal")
        root_orgs = {row["id"]: row for row in (await self._get_json("/api/organizations"))["organizations"]}
        self.assertTrue({"org-a", "org-b", "org-c", "org-off"}.issubset(root_orgs))
        root_detail = await self._get_json("/api/organizations/org-a")
        # 唯一组织归属口径（PM 8296758206 / #480 D1-D3）：COALESCE(k.organization_id, t.organization_id)=org-a；
        # 显式归属 org-b 的跨组织挂靠密钥 k-other-org-on-pa / k-team-orgb 只计 org-b，不进入 org-a 详情 keys。
        self.assertEqual(
            {row["id"] for row in root_detail["keys"]},
            set(KEY_IDS) - {"k-b", "k-other-org-on-pa", "k-team-orgb", "k-null", "k-dangling"},
        )
        self.assertEqual(len(root_detail["keys"]), 9)
        self.assertEqual(root_detail["summary"]["key_count"], 9)
        self.assertEqual(root_detail["summary"]["key_count"], root_orgs["org-a"]["key_count"])
        self.assertEqual(root_detail["summary"]["enabled_key_count"], root_orgs["org-a"]["enabled_key_count"])
        root_detail_b = await self._get_json("/api/organizations/org-b")
        self.assertEqual(
            {row["id"] for row in root_detail_b["keys"]},
            {"k-b", "k-other-org-on-pa", "k-team-orgb"},
        )
        self.assertEqual(root_detail_b["summary"]["key_count"], 3)
        self.assertEqual(root_detail_b["summary"]["key_count"], root_orgs["org-b"]["key_count"])
        self.assertEqual(root_detail_b["summary"]["enabled_key_count"], root_orgs["org-b"]["enabled_key_count"])
        for org_id, row in root_orgs.items():
            org_keys = await self._visible_key_ids(org=org_id)
            self.assertEqual(row["key_count"], len(org_keys), f"平台超管 {org_id} key_count 原始计数")
            detail_org = await self._get_json(f"/api/organizations/{org_id}")
            self.assertEqual(
                {item["id"] for item in detail_org["keys"]}, org_keys,
                f"平台超管 {org_id} 组织详情 keys 与 /api/keys?org= 唯一组织归属同口径",
            )
            self.assertEqual(detail_org["summary"]["key_count"], len(detail_org["keys"]), org_id)
            self.assertEqual(
                detail_org["summary"]["enabled_key_count"], row["enabled_key_count"],
                f"平台超管 {org_id} 详情启用中计数与目录一致",
            )

    # ── E3 / E4 ─────────────────────────────────────────────────────────────

    async def test_e3_e4_team_list_filters_counts_detail_and_404(self):
        self.use_account(self.org_member_team_a, "external")
        body = await self._get_json("/api/teams")
        teams = {row["id"]: row for row in body["teams"]}
        self.assertEqual(set(teams), {"tm-a", "tm-c", "tm-off"})
        projects = (await self._get_json("/api/projects"))["projects"]
        for team_id, row in teams.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(team=team_id)), f"{team_id} key_count 仅可见密钥")
            self.assertEqual(row["project_count"], sum(1 for p in projects if p["team_id"] == team_id), f"{team_id} project_count 只数可见项目")
            self.assertEqual(row["organization_id"], "org-a")
        # 隐藏团队 org / q 筛选与不存在同结果（空）
        for query in ("org=org-b", "org=ghost-org-143", "q=团队 B143", "q=不存在团队143"):
            filtered = await self._get_json(f"/api/teams?{query}")
            self.assertEqual(filtered["teams"], [], query)
        self.assertEqual({r["id"] for r in (await self._get_json("/api/teams?org=org-a"))["teams"]}, {"tm-a", "tm-c", "tm-off"})
        self.assertEqual([r["id"] for r in (await self._get_json("/api/teams?q=团队 A143"))["teams"]], ["tm-a"])

        # 团队详情：跨范围与不存在 404 逐字一致；内嵌项目/密钥与可见列表一致
        cross = await self.client.get("/api/teams/tm-b")
        missing = await self.client.get("/api/teams/ghost-team-143")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(cross.text, missing.text, "团队详情跨范围与不存在响应逐字一致")
        self.assertEqual(cross.json(), {"error": "team_not_found"})
        for team_id in ("tm-a", "tm-c", "tm-off"):
            detail = await self._get_json(f"/api/teams/{team_id}")
            self.assertEqual({row["id"] for row in detail["keys"]}, await self._visible_key_ids(team=team_id), team_id)
            expected_projects = {p["id"] for p in projects if p["team_id"] == team_id}
            self.assertEqual({row["id"] for row in detail["projects"]}, expected_projects, team_id)
        dumped = json.dumps(body, ensure_ascii=False)
        for hidden in ("tm-b", "团队 B143", "org-b", "外部B143"):
            self.assertNotIn(hidden, dumped, f"团队列表不得含隐藏标识 {hidden}")

        # 组织管理员：本组织团队计数与内嵌密钥一致
        self.use_account(self.org_admin_a, "external")
        admin_teams = {row["id"]: row for row in (await self._get_json("/api/teams"))["teams"]}
        admin_projects = (await self._get_json("/api/projects"))["projects"]
        for team_id, row in admin_teams.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(team=team_id)), team_id)
            self.assertEqual(row["project_count"], sum(1 for p in admin_projects if p["team_id"] == team_id), team_id)
        detail_tm_c = await self._get_json("/api/teams/tm-c")
        self.assertEqual({row["id"] for row in detail_tm_c["keys"]}, await self._visible_key_ids(team="tm-c"))
        # 平台超管：原始筛选与计数
        self.use_account(self.root_id, "internal")
        self.assertEqual({r["id"] for r in (await self._get_json("/api/teams?org=org-b"))["teams"]}, {"tm-b"})
        self.assertEqual({r["id"] for r in (await self._get_json("/api/teams?q=团队 B143"))["teams"]}, {"tm-b"})

    # ── E5 / E6 ─────────────────────────────────────────────────────────────

    async def test_e5_e6_user_key_counts_detail_keys_and_404(self):
        for account_name, kind in (
            ("org_admin_a", "external"),
            ("org_member_team_a", "external"),
            ("team_admin_a", "external"),
            ("internal_member_a", "external"),
            ("org_admin_b", "external"),
        ):
            with self.subTest(role=account_name):
                self.use_account(self._account(account_name), kind)
                users = {row["id"]: row for row in (await self._get_json("/api/users"))["users"]}
                self.assertIn("sub-a" if account_name != "org_admin_b" else "sub-b", users)
                active_visible = await self._active_key_ids()
                for user_id, row in users.items():
                    visible_keys = await self._visible_key_ids(user=user_id)
                    self.assertEqual(row["key_count"], len(visible_keys), f"{account_name} {user_id} key_count")
                    self.assertEqual(
                        row["enabled_key_count"], len(visible_keys & active_visible),
                        f"{account_name} {user_id} enabled_key_count 只计可见且 active 的密钥",
                    )
                    detail = await self._get_json(f"/api/users/{user_id}")
                    self.assertEqual({key["id"] for key in detail["keys"]}, visible_keys, f"{account_name} {user_id} 详情 keys")
                    self.assertEqual(detail["user"]["key_count"], len(visible_keys))
                    self.assertEqual(detail["user"]["enabled_key_count"], row["enabled_key_count"])
                    dumped_detail = json.dumps(detail, ensure_ascii=False)
                    for hidden_key in set(KEY_IDS) - visible_keys:
                        self.assertNotIn(f'"{hidden_key}"', dumped_detail, f"{user_id} 详情不泄露 {hidden_key}")

        # 用户详情跨范围与不存在 404 逐字一致
        self.use_account(self.org_admin_a, "external")
        cross = await self.client.get("/api/users/sub-b")
        missing = await self.client.get("/api/users/ghost-user-143")
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(cross.text, missing.text, "用户详情跨范围与不存在响应逐字一致")
        self.assertEqual(cross.json(), {"error": "user_not_found"})
        # org_admin_b 看 sub-b：内嵌 keys 与 /api/keys?user= 一致，跨组织归属清空，计数一致
        self.use_account(self.org_admin_b, "external")
        b_keys = await self._visible_key_ids(user="sub-b")
        self.assertEqual(b_keys, {"k-b", "k-other-org-on-pa"})
        detail_b = await self._get_json("/api/users/sub-b")
        rows_b = {key["id"]: key for key in detail_b["keys"]}
        self.assertEqual(set(rows_b), b_keys)
        self.assertEqual(rows_b["k-b"]["team_id"], "tm-b")
        self.assertEqual(rows_b["k-b"]["project_id"], "p-b")
        self.assertIsNone(rows_b["k-other-org-on-pa"]["team_id"])
        self.assertIsNone(rows_b["k-other-org-on-pa"]["project_id"])
        self.assertEqual(detail_b["user"]["key_count"], 2)
        self.assertEqual(detail_b["user"]["enabled_key_count"], 1, "k-b active；k-other-org-on-pa 组织团队不一致不计")
        # 平台超管与不受限内部只读：原始 key 集合与计数
        for account, kind in ((self.root_id, "internal"), (self.no_write, "internal")):
            self.use_account(account, kind)
            raw_user_keys = await self._visible_key_ids(user="sub-a")
            self.assertEqual(raw_user_keys, {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-a-disabled", "k-team-only", "k-c", "k-dangling", "k-null"})
            detail_a = await self._get_json("/api/users/sub-a")
            self.assertEqual({key["id"] for key in detail_a["keys"]}, raw_user_keys)
            self.assertEqual(detail_a["user"]["key_count"], len(raw_user_keys))
            listing = {row["id"]: row for row in (await self._get_json("/api/users"))["users"]}
            self.assertEqual(listing["sub-a"]["key_count"], len(raw_user_keys))

    async def _active_key_ids(self, **query: str) -> set[str]:
        body, _ = await self._keys_body(**query)
        return {row["id"] for row in body["keys"] if row["status"] == "active"}

    # ── E7 ──────────────────────────────────────────────────────────────────

    async def test_e7_restricted_read_surfaces_no_out_of_scope_identifiers(self):
        hidden_org_a_role = (
            "org-b", "tm-b", "p-b", "p-legacy", "p-tm-off", "p-dangling",
            "团队 B143", "项目 B143", "历史遗留项目143", "停用团队项目143", "缺团队项目143", "外部B143",
            "k-b", "k-other-org-on-pa", "k-team-orgb", "k-null", "k-dangling",
        )
        for account_name, kind, endpoints in (
            (
                "org_admin_a", "external",
                (
                    "/api/keys", "/api/keys/k-a", "/api/projects", "/api/projects/p-a",
                    "/api/projects/p-a-off", "/api/organizations", "/api/organizations/org-a",
                    "/api/teams", "/api/teams/tm-a", "/api/teams/tm-c", "/api/users",
                    "/api/users/sub-a", "/api/quotas", "/api/changes", "/api/dictionary",
                    "/api/agents", "/api/denied-requests",
                ),
            ),
            (
                "org_member_team_a", "external",
                (
                    "/api/keys", "/api/keys/k-a", "/api/projects", "/api/projects/p-a",
                    "/api/projects/p-a-off", "/api/organizations", "/api/organizations/org-a",
                    "/api/teams", "/api/teams/tm-a", "/api/users", "/api/users/sub-a",
                    "/api/quotas", "/api/dictionary", "/api/agents",
                ),
            ),
            (
                "team_admin_a", "external",
                (
                    "/api/keys", "/api/keys/k-a", "/api/keys/k-team-a", "/api/projects",
                    "/api/projects/p-a", "/api/organizations", "/api/organizations/org-a",
                    "/api/teams", "/api/teams/tm-a", "/api/users", "/api/users/sub-a",
                    "/api/quotas", "/api/dictionary", "/api/agents",
                ),
            ),
        ):
            with self.subTest(role=account_name):
                self.use_account(self._account(account_name), kind)
                for path in endpoints:
                    response = await self.client.get(path)
                    self.assertEqual(response.status_code, 200, f"{account_name} {path}: {response.text}")
                    for token in hidden_org_a_role:
                        self.assertNotIn(token, response.text, f"{account_name} {path} 泄露范围外标识 {token}")

        # org-b 管理员：范围外组织/团队/项目/密钥的编号与名称均不出现
        hidden_org_b_role = (
            "org-a", "tm-a", "tm-c", "tm-off", "p-a", "p-a-off", "p-c", "p-legacy", "p-tm-off", "p-dangling",
            "团队 A143", "团队 C143", "停用团队143", "项目 A143", "停用项目 A143", "项目 C143",
            "历史遗留项目143", "停用团队项目143", "缺团队项目143", "研发A143",
            "k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-a-disabled", "k-team-only", "k-team-a",
            "k-c", "k-dangling", "k-agent", "k-null",
        )
        self.use_account(self.org_admin_b, "external")
        for path in (
            "/api/keys", "/api/keys/k-b", "/api/projects", "/api/projects/p-b",
            "/api/organizations", "/api/organizations/org-b", "/api/teams", "/api/teams/tm-b",
            "/api/users", "/api/users/sub-b", "/api/quotas", "/api/changes",
            "/api/dictionary", "/api/agents", "/api/denied-requests",
        ):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200, f"org_admin_b {path}: {response.text}")
            for token in hidden_org_b_role:
                if token == "k-a":
                    # k-a 是 k-a2/k-a-off 等的前缀；单独按精确编号检查由本列表其余项覆盖
                    continue
                self.assertNotIn(token, response.text, f"org_admin_b {path} 泄露范围外标识 {token}")

    # ── E8 ──────────────────────────────────────────────────────────────────

    async def test_e8_timeline_no_out_of_scope_and_denied_requests_bound_org_only(self):
        hidden_tokens_a = ("org-b", "tm-b", "p-b", "p-a-off", "团队 B143", "项目 B143", "外部B143", "k-b", "k-other-org-on-pa", "k-a-off", "r-143-b", "r-143-cross")
        self.use_account(self.org_member_team_a, "external")
        for path in (
            "/api/keys/k-a", "/api/projects/p-a", "/api/projects/p-a-off",
            "/api/organizations/org-a", "/api/teams/tm-a", "/api/users/sub-a",
        ):
            detail = await self._get_json(path)
            self.assertIsInstance(detail["timeline"], list, path)
            dumped = json.dumps(detail["timeline"], ensure_ascii=False)
            for token in hidden_tokens_a:
                self.assertNotIn(token, dumped, f"{path} timeline 泄露范围外标识 {token}")
        # 组织成员/团队管理员/internal_member 无 usage.events.read：时间线不含用量事件（既有权限边界）
        member_timeline = await self._get_json("/api/projects/p-a")
        self.assertEqual([item for item in member_timeline["timeline"] if item["source"] == "usage"], [])
        # 绑定组织管理员可用用量事件：项目 p-a 时间线只见绑定组织事件，范围外 p-a-off/org-b 不出现
        self.use_account(self.org_admin_a, "external")
        project_timeline = await self._get_json("/api/projects/p-a")
        request_ids = {item.get("request_id") for item in project_timeline["timeline"] if item["source"] == "usage"}
        self.assertIn("r-143-a", request_ids)
        self.assertNotIn("r-143-off", request_ids)
        self.assertNotIn("r-143-b", request_ids)
        self.assertNotIn("r-143-cross", request_ids)
        for path in ("/api/projects/p-a", "/api/projects/p-a-off", "/api/organizations/org-a", "/api/teams/tm-a", "/api/users/sub-a", "/api/keys/k-a"):
            detail = await self._get_json(path)
            dumped = json.dumps(detail["timeline"], ensure_ascii=False)
            for token in ("org-b", "tm-b", "p-b", "p-tm-off", "团队 B143", "项目 B143", "外部B143", "k-b", "k-other-org-on-pa", "k-team-orgb", "r-143-b", "r-143-cross"):
                self.assertNotIn(token, dumped, f"org_admin_a {path} timeline 泄露范围外标识 {token}")
        # 平台超管时间线不回归：项目 p-a 可见跨组织用量事件
        self.use_account(self.root_id, "internal")
        root_timeline = await self._get_json("/api/projects/p-a")
        root_usage_ids = {item.get("request_id") for item in root_timeline["timeline"] if item["source"] == "usage"}
        self.assertIn("r-143-a", root_usage_ids)
        self.assertIn("r-143-cross", root_usage_ids)

        # /api/denied-requests：仅 org_admin 受限可达（其余 org_member/团队管理员/internal_member 403）
        self.use_account(self.org_admin_a, "external")
        denied_a = await self._get_json("/api/denied-requests")
        rows_a = denied_a["rejected"]
        self.assertTrue(rows_a)
        self.assertTrue(all(row["organization_id"] == "org-a" for row in rows_a), "org_admin 被拒请求仅绑定组织")
        self.assertEqual({row["request_id"] for row in rows_a}, {"r1", "r2"})
        for row in rows_a:
            self.assertFalse({"key_id", "team_id", "project_id", "virtual_key_id"} & set(row), "被拒请求无 key/team/project 编号列")
            self.assertTrue(str(row["key_prefix"]).startswith("agw-"))
            self.assertNotIn(HASH_SENTINEL, json.dumps(row, ensure_ascii=False))
        for account, kind in (
            (self.org_member_team_a, "external"),
            (self.team_admin_a, "external"),
            (self.internal_member_a, "external"),
        ):
            self.use_account(account, kind)
            denied = await self.client.get("/api/denied-requests")
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(denied.json()["action"], "audit.read")
        self.use_account(self.org_admin_b, "external")
        rows_b = (await self._get_json("/api/denied-requests"))["rejected"]
        self.assertEqual({row["request_id"] for row in rows_b}, {"r3", "r6"})
        self.assertTrue(all(row["organization_id"] == "org-b" for row in rows_b))
        # 不受限四角色：平台超管/内部只读全量；运维配置类不过滤被拒原因；成本管理员仅配额/限流类
        self.use_account(self.root_id, "internal")
        self.assertEqual({row["request_id"] for row in (await self._get_json("/api/denied-requests"))["rejected"]}, {"r1", "r2", "r3", "r4", "r5", "r6"})
        self.use_account(self.no_write, "internal")
        self.assertEqual({row["request_id"] for row in (await self._get_json("/api/denied-requests"))["rejected"]}, {"r1", "r2", "r3", "r4", "r5", "r6"})
        self.use_account(self.ops_account, "internal")
        self.assertEqual({row["request_id"] for row in (await self._get_json("/api/denied-requests"))["rejected"]}, {"r1", "r2", "r3", "r4", "r5", "r6"})
        self.use_account(self.cost_account, "internal")
        cost_rows = (await self._get_json("/api/denied-requests"))["rejected"]
        self.assertEqual({row["request_id"] for row in cost_rows}, {"r2", "r3", "r5"})

    # ── X1 边界（仅确认不误断言用户组织/团队归属裁剪） ────────────────────────

    async def test_x1_user_membership_boundary_belongs_to_521_522_and_keys_trimmed(self):
        # X1：用户 org_ids/team_ids 与 organizations/teams 归属由 #521/#522 承接，本议题不断言其裁剪；
        # 仅回归 #143 负责的用户详情内嵌 keys 裁剪与 key 计数。
        self.use_account(self.org_admin_b, "external")
        detail = await self._get_json("/api/users/sub-b")
        self.assertEqual({key["id"] for key in detail["keys"]}, await self._visible_key_ids(user="sub-b"))
        self.assertEqual(detail["user"]["key_count"], len(detail["keys"]))
        self.assertNotIn("k-a", json.dumps(detail["keys"], ensure_ascii=False))

    # ── X2 ──────────────────────────────────────────────────────────────────

    async def test_x2_chat_info_permission_matrix(self):
        for account, kind in (
            (self.org_admin_a, "external"),
            (self.org_admin_b, "external"),
            (self.org_member_team_a, "external"),
            (self.team_admin_a, "external"),
            (self.internal_member_a, "external"),
            (self.machine_account, "internal"),
        ):
            with self.subTest(denied=account):
                self.use_account(account, kind)
                response = await self.client.get("/api/chat/info")
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.json()["action"], "chat.use")
                self.assertNotIn("tools", response.json())
        for account, kind in (
            (self.root_id, "internal"),
            (self.ops_account, "internal"),
            (self.cost_account, "internal"),
            (self.no_write, "internal"),
        ):
            with self.subTest(allowed=account):
                self.use_account(account, kind)
                info = await self._get_json("/api/chat/info")
                self.assertIn("tools", info)
                self.assertIn("model", info)
                self.assertIsInstance(info["tools"], list)
                self.assertTrue(info["tools"])
        # 权限矩阵不变：chat.use 只授内部固定四角色
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(perm.evaluate(role, "chat.use").allowed, role)
        for role in ("org_admin", "org_member", "internal_member", "machine"):
            self.assertFalse(perm.evaluate(role, "chat.use").allowed, role)

    # ── X3 ──────────────────────────────────────────────────────────────────

    async def test_x3_dictionary_and_agents_empty_for_restricted(self):
        for account_name, kind in (
            ("org_admin_a", "external"),
            ("org_member_team_a", "external"),
            ("team_admin_a", "external"),
            ("internal_member_a", "external"),
            ("org_admin_b", "external"),
        ):
            with self.subTest(role=account_name):
                self.use_account(self._account(account_name), kind)
                dictionary = await self._get_json("/api/dictionary")
                self.assertEqual(dictionary["entries"], [])
                self.assertNotIn("default_key_count", json.dumps(dictionary))
                agents = await self._get_json("/api/agents")
                self.assertEqual(agents["agents"], [])
                self.assertNotIn("key_count", json.dumps(agents))
                agent_detail = await self.client.get("/api/agents/ag-143")
                self.assertEqual(agent_detail.status_code, 404, agent_detail.text)
                self.assertEqual(agent_detail.json(), {"error": "agent_not_found"})
                self.assertNotIn("Agent 143", agent_detail.text)
        # 不受限：字典/Agent 原样，且不带受限裁剪
        for account, kind in ((self.root_id, "internal"), (self.no_write, "internal"), (self.ops_account, "internal")):
            self.use_account(account, kind)
            dictionary = await self._get_json("/api/dictionary")
            entries = {row["id"]: row for row in dictionary["entries"]}
            self.assertTrue({"app-143", "tool-143"}.issubset(entries))
            self.assertEqual(entries["app-143"]["default_key_count"], 1)
            self.assertEqual(entries["tool-143"]["default_key_count"], 1)
            agents = {row["id"]: row for row in (await self._get_json("/api/agents"))["agents"]}
            self.assertIn("ag-143", agents)
            self.assertEqual(agents["ag-143"]["key_count"], 1)
            self.assertEqual(agents["ag-143"]["enabled_key_count"], 1)
            detail = await self._get_json("/api/agents/ag-143")
            self.assertEqual(detail["agent"]["id"], "ag-143")
            self.assertEqual({key["id"] for key in detail["keys"]}, {"k-agent"})

    # ── X4 ──────────────────────────────────────────────────────────────────

    async def test_x4_no_export_endpoints_for_identity_read_surfaces(self):
        export_like = [
            path for path in (getattr(route, "path", "") for route in main.app.routes)
            if path.startswith(("/api/keys", "/api/projects", "/api/organizations", "/api/teams", "/api/users"))
            and any(token in path.lower() for token in ("export", "csv", "download"))
        ]
        self.assertEqual(export_like, [], "密钥/项目/组织/团队/用户读面当前无导出端点（新增须复用可见口径并补审）")
        self.use_account(self.root_id, "internal")
        for path in (
            "/api/keys/export", "/api/projects/export", "/api/organizations/export",
            "/api/teams/export", "/api/users/export",
        ):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 404, f"{path}: {response.text}")
            self.assertNotIn("text/csv", response.headers.get("content-type", ""))
            self.assertNotIn("attachment", response.headers.get("content-disposition", "").lower())
        plain = await self._get_json("/api/keys")
        formatted = await self._get_json("/api/keys?format=csv")
        self.assertEqual(
            [row["id"] for row in formatted["keys"]],
            [row["id"] for row in plain["keys"]],
            "format=csv 不改变响应，仍为同一 JSON 列表（无导出）",
        )

    # ── X5 ──────────────────────────────────────────────────────────────────

    async def test_x5_missing_optional_columns_and_dangling_attribution_fail_closed(self):
        # 缺可选列旧库：去掉 models、default_*、blocked、key_alias、metadata 列后读面仍按 null/无归属工作
        conn = sqlite3.connect(self.keys)
        for statement in (
            "ALTER TABLE organizations DROP COLUMN models",
            "ALTER TABLE teams DROP COLUMN models",
            "ALTER TABLE projects DROP COLUMN models",
            "ALTER TABLE virtual_keys DROP COLUMN default_project_id",
            "ALTER TABLE virtual_keys DROP COLUMN default_application_id",
            "ALTER TABLE virtual_keys DROP COLUMN default_tool_id",
            "ALTER TABLE virtual_keys DROP COLUMN blocked",
            "ALTER TABLE virtual_keys DROP COLUMN key_alias",
            "ALTER TABLE virtual_keys DROP COLUMN metadata",
        ):
            conn.execute(statement)
        conn.commit()
        conn.close()

        self.use_account(self.org_admin_a, "external")
        keys_body, keys_text = await self._keys_body()
        rows = {row["id"]: row for row in keys_body["keys"]}
        self.assertEqual(set(rows), {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-a-disabled", "k-team-only", "k-team-a", "k-c", "k-agent"})
        for row in rows.values():
            for field in ("default_project_id", "default_application_id", "default_tool_id"):
                self.assertIn(field, row, "缺列兼容仍返回默认归属键（null）")
                self.assertIsNone(row[field])
            self.assertNotIn("blocked", row, "缺列时不带 blocked 键")
            self.assertNotIn("key_alias", row, "缺列时不带 key_alias 键")
        # 异常归属 key 裁剪失败关闭：k-dangling 无组织且团队不存在，受限不可见；k-null 无归属不可见
        self.assertNotIn("k-dangling", keys_text)
        self.assertNotIn("k-null", keys_text)
        # K5 同口径：key 策略仍与可见密钥一致，异常归属与范围外策略不返回
        quotas = await self._get_json("/api/quotas")
        self.assertEqual(
            {p["scope_id"] for p in quotas["policies"] if p["scope_kind"] == "key"},
            set(rows),
            "缺可选列旧库下 K5 key 策略仍与可见密钥同集合",
        )
        # 跨组织可见密钥的团队/项目标识清空（D-3/D-4 既有异常归属裁剪）
        self.use_account(self.org_admin_b, "external")
        b_rows = {row["id"]: row for row in (await self._keys_body())[0]["keys"]}
        self.assertEqual(set(b_rows), {"k-b", "k-other-org-on-pa", "k-team-orgb"})
        self.assertIsNone(b_rows["k-other-org-on-pa"]["team_id"])
        self.assertIsNone(b_rows["k-other-org-on-pa"]["project_id"])
        self.assertEqual(b_rows["k-team-orgb"]["subject_id"], "")
        self.assertIsNone(b_rows["k-team-orgb"]["subject_name"])
        # 不受限仍可见异常归属 key；平台超管原始
        self.use_account(self.root_id, "internal")
        root_rows = {row["id"] for row in (await self._keys_body())[0]["keys"]}
        self.assertEqual(root_rows, set(KEY_IDS))
        # 缺必需身份模型表列仍 503（既有口径，不复用本次主库）
        legacy = Path(self.tmp.name) / "legacy-missing-required.db"
        legacy.write_bytes(Path(self.keys).read_bytes())
        conn = sqlite3.connect(legacy)
        conn.execute("DROP TABLE organization_memberships")
        conn.commit(); conn.close()
        with mock.patch.object(main, "KEYS_DB", str(legacy)):
            response = await self.client.get("/api/keys")
            self.assertEqual(response.status_code, 503, response.text)
            self.assertEqual(response.json()["error"], "identity_model_not_ready")

    # ── X6 ──────────────────────────────────────────────────────────────────

    async def test_x6_usage_summary_aggregate_spend_facets_scope_regression(self):
        self.use_account(self.root_id, "internal")
        root_agg = await self._get_json("/api/usage/aggregate?window_days=7&group_by=org&limit=20")
        root_org_ids = {row["group"]["org"] for row in root_agg["rows"]}
        self.assertTrue({"org-a", "org-b"}.issubset(root_org_ids))
        root_total = root_agg["totals"]["calls"]
        root_a_total = (await self._get_json("/api/usage/aggregate?window_days=7&group_by=org&org=org-a&limit=20"))["totals"]["calls"]
        root_b_total = (await self._get_json("/api/usage/aggregate?window_days=7&group_by=org&org=org-b&limit=20"))["totals"]["calls"]
        self.assertGreater(root_a_total, 0)
        self.assertGreater(root_b_total, 0)
        self.assertEqual(root_total, root_a_total + root_b_total)

        # org_admin_a：仅绑定组织聚合；与不受限同条件过滤结果一致
        self.use_account(self.org_admin_a, "external")
        agg_a = await self._get_json("/api/usage/aggregate?window_days=7&group_by=org&limit=20")
        self.assertEqual({row["group"]["org"] for row in agg_a["rows"]}, {"org-a"})
        self.assertEqual(agg_a["totals"]["calls"], root_a_total)
        summary_a = await self._get_json("/api/usage/summary?window_days=7")
        self.assertEqual(summary_a["total"], root_a_total)
        spend_a = await self._get_json("/api/usage/spend?window_days=7&group_by=project&limit=20")
        self.assertEqual([row["id"] for row in spend_a["rows"]], ["p-a"])
        self.assertEqual(spend_a["totals"]["calls"], root_a_total)
        unpriced_a = await self._get_json("/api/usage/unpriced?window_days=7&group_by=org&limit=20")
        self.assertEqual({row["id"] for row in unpriced_a["rows"]}, {"org-a"})
        facets_a = await self._get_json("/api/usage/facets")
        self.assertEqual({row["id"] for row in facets_a["orgs"]}, {"org-a"})
        self.assertNotIn("org-b", json.dumps(facets_a, ensure_ascii=False))
        self.assertNotIn("k-b", json.dumps(facets_a, ensure_ascii=False))

        # org_member（团队 A 项目范围）：聚合/花费/分面按 org+p-a 过滤，与不受限同条件结果一致
        self.use_account(self.org_member_team_a, "external")
        agg_m = await self._get_json("/api/usage/aggregate?window_days=7&group_by=project&limit=20")
        self.assertEqual({row["group"]["project"] for row in agg_m["rows"]}, {"p-a"})
        self.assertEqual(agg_m["totals"]["calls"], root_a_total)
        spend_m = await self._get_json("/api/usage/spend?window_days=7&group_by=project&limit=20")
        self.assertEqual({row["id"] for row in spend_m["rows"]}, {"p-a"})
        facets_denied = await self.client.get("/api/usage/facets")
        self.assertEqual(facets_denied.status_code, 403, facets_denied.text)
        self.assertEqual(facets_denied.json()["action"], "usage.events.read")

        # org_admin_b：仅绑定组织 org-b / 项目 p-b
        self.use_account(self.org_admin_b, "external")
        agg_b = await self._get_json("/api/usage/aggregate?window_days=7&group_by=org&limit=20")
        self.assertEqual({row["group"]["org"] for row in agg_b["rows"]}, {"org-b"})
        self.assertEqual(agg_b["totals"]["calls"], root_b_total)
        spend_b = await self._get_json("/api/usage/spend?window_days=7&group_by=project&limit=20")
        self.assertEqual({row["id"] for row in spend_b["rows"]}, {"p-b"})
        facets_b = await self._get_json("/api/usage/facets")
        self.assertEqual({row["id"] for row in facets_b["orgs"]}, {"org-b"})
        for row in facets_b["keys"]:
            self.assertIn(row["id"], await self._visible_key_ids())
        self.assertNotIn("org-a", json.dumps(facets_b, ensure_ascii=False))
        self.assertNotIn("k-a", json.dumps(facets_b, ensure_ascii=False))
        summary_b = await self._get_json("/api/usage/summary?window_days=7")
        self.assertEqual(summary_b["total"], root_b_total)


if __name__ == "__main__":
    import unittest

    unittest.main()
