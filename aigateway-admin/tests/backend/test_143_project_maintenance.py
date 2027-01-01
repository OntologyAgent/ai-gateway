"""议题 #143：维护项目与项目密钥约束（管理面后端测试）。

测试方案：docs/test/143-维护项目与项目密钥约束.md；设计：docs/design/143-维护项目与项目密钥约束.md。
只改测试、夹具与 Mock，不改实现。覆盖 AC-1 ~ AC-4 在管理面的可验证落点：

- AC-1：项目目录团队/关键词筛选、模型限制与所属组织列口径（列表字段）、项目详情 models 统一数组、
  趋势/花费/配额数据来源、历史无团队项目提示与对话 list_projects 同范围同字段、A2UI 团队列；
- AC-2：项目维护表单/预览校验（团队必填、模型保留清空、不存在模型拒绝）、停用项目独立展示范围、
  停用团队不可见、用量/配额/密钥/计费不随展示放宽、受限角色密钥计数只计可见密钥、
  团队/组织详情内嵌项目/密钥二次裁剪、审计/二次验证取消与错误零变化；
- AC-3：key.create 四层最终可用模型交集与空交集提示（确认卡投影）、签发入口权限与固定归属、
  未知模型/配额层级预览拒绝、项目模型上限校验的管理面拒绝透传、二次验证取消与错误零变化；
- AC-4：平台超管、绑定组织管理员、团队管理员、组织成员/内部成员、无写权限账号的读取范围、
  写范围校验零变化与内嵌裁剪边界。

所有时间戳按当前 UTC 时间相对生成；临时库与目录由 PortalTestBase 的 TemporaryDirectory 清理；
密钥只放明显测试哨兵（HASH-FIXTURE-SENTINEL-143-* / PREFIX-FIXTURE-SENTINEL-143-*），
断言响应与页面数据不含哨兵与密钥明文。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest import mock

import server.main as main
from server.auth import permissions as perm
from server.chat import a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.system import write_confirm
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

HASH_SENTINEL = "HASH-FIXTURE-SENTINEL-143-" + "A1" * 16
PREFIX_SENTINEL = "agw-FIXTURE-SENTINEL-143"
PLAINTEXT_SENTINEL = "agw-t1-143-" + "cd34" * 16


def _utc(offset_hours: int = 0) -> str:
    value = datetime.now(timezone.utc) + timedelta(hours=offset_hours)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


class ProjectMaintenance143Tests(PortalTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        main._plans.clear()
        self.addCleanup(main._plans.clear)
        self._extend_identity_fixture()
        self._bind_accounts()
        self.run_admin_calls: list[tuple[dict, bool]] = []

        async def fake_run_admin(doc: dict, plan_only: bool):
            self.run_admin_calls.append((doc, plan_only))
            ops = doc.get("ops") or []
            changes = []
            for op in ops:
                name = str(op.get("op") or "")
                if name == "key.create":
                    after = {
                        "id": str(op.get("id") or "k-143-new"),
                        "enabled": True,
                        "user_id": op.get("user_id"),
                        "team_id": op.get("team_id"),
                        "organization_id": op.get("organization_id"),
                        "owner_project_id": op.get("project_id"),
                        "default_project_id": op.get("project_id"),
                        "allowed_models": op.get("allowed_models"),
                    }
                    changes.append({
                        "op": name,
                        "id": after["id"],
                        "before": None,
                        "after": {key: value for key, value in after.items() if value is not None},
                    })
                elif name == "project.upsert":
                    changes.append({
                        "op": name,
                        "id": op.get("id"),
                        "before": None,
                        "after": {"id": op.get("id"), "team_id": op.get("team_id"), "enabled": op.get("enabled", True)},
                    })
                elif name in ("project.disable", "project.delete"):
                    changes.append({"op": name, "id": op.get("id"), "before": {"id": op.get("id")}, "after": None})
                else:
                    changes.append({"op": name, "id": op.get("id")})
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
            if not plan_only and any(op.get("op") == "key.create" for op in ops):
                secret = PLAINTEXT_SENTINEL
            return 0, report, None, secret

        patcher = mock.patch.object(main, "_run_admin", side_effect=fake_run_admin)
        patcher.start()
        self.patches.append(patcher)

    # ── 夹具扩展 ────────────────────────────────────────────────────────────

    def _extend_identity_fixture(self) -> None:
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

            UPDATE organizations SET models='["m-alpha","m-beta","m-gamma"]' WHERE id='org-a';
            UPDATE organizations SET models='["m-gamma"]' WHERE id='org-b';
            UPDATE teams SET models='["m-alpha","m-beta"]' WHERE id='tm-a';
            UPDATE teams SET models='["m-gamma"]' WHERE id='tm-b';
            UPDATE projects SET models='["m-alpha","m-beta"]' WHERE id='p-a';
            UPDATE projects SET models='["m-alpha"]' WHERE id='p-b';
            UPDATE projects SET project_alias='proj-alpha' WHERE id='p-a';
            UPDATE projects SET project_alias='proj-b' WHERE id='p-b';

            INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-off','t1','external',0,'停用组织');
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm-c','t1','org-a','团队 C',NULL,NULL,1);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm-off','t1','org-a','停用团队',NULL,NULL,0);
            UPDATE teams SET models='["m-alpha"]' WHERE id='tm-c';
            UPDATE teams SET models='["m-alpha"]' WHERE id='tm-off';

            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-a-off','t1','tm-a',NULL,'停用项目 A',NULL,0);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-c','t1','tm-c',NULL,'项目 C',NULL,1);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-legacy','t1',NULL,'legacy-proj','历史遗留项目',NULL,0);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-tm-off','t1','tm-off',NULL,'停用团队项目',NULL,1);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-dangling','t1','tm-ghost',NULL,'缺团队项目',NULL,0);
            UPDATE projects SET models='["m-alpha"]' WHERE id='p-a-off';
            UPDATE projects SET models='["m-alpha","m-gamma"]' WHERE id='p-c';
            UPDATE projects SET models=NULL WHERE id='p-legacy';

            INSERT INTO team_memberships VALUES ('tm-a','sub-a','user',1);

            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, user_id, organization_id, team_id, project_id)
                VALUES ('k-a2','t1','{HASH_SENTINEL}-A2',1,'{PREFIX_SENTINEL}-a2','["m-alpha"]','sub-a','org-a','tm-a','p-a');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, user_id, organization_id, team_id, project_id)
                VALUES ('k-a-nullorg','t1','{HASH_SENTINEL}-NULLORG',1,'{PREFIX_SENTINEL}-nullorg','[]','sub-a',NULL,'tm-a','p-a');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, user_id, organization_id, team_id, project_id)
                VALUES ('k-a-off','t1','{HASH_SENTINEL}-OFF',1,'{PREFIX_SENTINEL}-off','["m-alpha"]','sub-a','org-a','tm-a','p-a-off');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, user_id, organization_id, team_id, project_id)
                VALUES ('k-team-only','t1','{HASH_SENTINEL}-TEAM',1,'{PREFIX_SENTINEL}-team','[]','sub-a','org-a','tm-a',NULL);
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, user_id, organization_id, team_id, project_id)
                VALUES ('k-other-org-on-pa','t1','{HASH_SENTINEL}-OTHERORG',1,'{PREFIX_SENTINEL}-otherorg','[]','sub-b','org-b','tm-a','p-a');
            INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models, user_id, organization_id, team_id, project_id)
                VALUES ('k-c','t1','{HASH_SENTINEL}-C',1,'{PREFIX_SENTINEL}-c','[]','sub-a','org-a','tm-c','p-c');
            """
        )
        conn.execute("UPDATE virtual_keys SET key_hash=?, key_prefix=? WHERE id='k-a'", (HASH_SENTINEL + "-A", PREFIX_SENTINEL + "-a"))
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
            INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, limit_mode, overage_action)
                VALUES ('project','p-a-off','month',NULL,NULL,20,'soft','alert');
            """
        )
        conn.execute(
            "INSERT OR REPLACE INTO admin_changes (change_id, ts, actor, reason, result, ops_json, category, scope, changes_json) "
            "VALUES ('c-p-143', ?, 'root', '建项目', 'applied', ?, 'permission', 'org-a', ?)",
            (_utc(-3), json.dumps([{"op": "project.upsert", "id": "p-a"}]), json.dumps([{"op": "project.upsert", "id": "p-a"}])),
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
            INSERT INTO usage_events VALUES ('r-143-a','2026-12-31T00:00:00Z','sub-a','tm-a','p-a','m-alpha',200,5,2,'k-a','org-a');
            INSERT INTO usage_events VALUES ('r-143-off','2026-12-31T01:00:00Z','sub-a','tm-a','p-a-off','m-alpha',200,9,4,'k-a-off','org-a');
            """
        )
        # 固化相对当前时间的时间戳，避免绝对日期假定
        conn.execute("UPDATE usage_events SET ts=? WHERE request_id='r-143-a'", (_utc(-2),))
        conn.execute("UPDATE usage_events SET ts=? WHERE request_id='r-143-off'", (_utc(-1),))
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

    async def _keys_json(self, **query: str) -> tuple[dict, str]:
        params = "&".join(f"{key}={value}" for key, value in query.items())
        path = "/api/keys" + ("?" + params if params else "")
        response = await self.client.get(path)
        self.assertEqual(response.status_code, 200, f"{path}: {response.text}")
        return response.json(), response.text

    async def _visible_key_ids(self, **query: str) -> set[str]:
        body, _ = await self._keys_json(**query)
        return {row["id"] for row in body["keys"]}

    async def _get_json(self, path: str, *, expect: int = 200) -> dict:
        response = await self.client.get(path)
        self.assertEqual(response.status_code, expect, f"{path}: {response.text}")
        return response.json()

    async def _users_by_id(self, **query: str) -> dict:
        params = "&".join(f"{key}={value}" for key, value in query.items())
        path = "/api/users" + ("?" + params if params else "")
        return {row["id"]: row for row in (await self._get_json(path))["users"]}

    # ── AC-1 ────────────────────────────────────────────────────────────────

    async def test_ac1_project_directory_filters_models_detail_and_spend_quota(self):
        self.use_account(self.root_id, "internal")
        listing = await self._get_json("/api/projects")
        projects = {row["id"]: row for row in listing["projects"]}
        self.assertTrue({"p-a", "p-b", "p-a-off", "p-c", "p-legacy", "p-tm-off"}.issubset(projects))
        p_a = projects["p-a"]
        self.assertEqual(p_a["team_name"], "团队 A")
        self.assertEqual(p_a["organization_id"], "org-a")
        self.assertEqual(p_a["models"], ["m-alpha", "m-beta"])
        self.assertIsInstance(p_a["models"], list)
        self.assertTrue(p_a["enabled"])
        self.assertEqual(p_a["key_count"], 4, "平台超管看到全部 4 把挂在 p-a 的密钥")
        self.assertEqual(p_a["project_alias"], "proj-alpha")
        legacy = projects["p-legacy"]
        self.assertIsNone(legacy["team_id"])
        self.assertIsNone(legacy["team_name"])
        self.assertIsNone(legacy["organization_id"])
        self.assertEqual(legacy["models"], None)
        self.assertFalse(legacy["enabled"])

        by_team = await self._get_json("/api/projects?team=tm-a")
        self.assertEqual({row["id"] for row in by_team["projects"]}, {"p-a", "p-a-off"})
        by_q = await self._get_json("/api/projects?q=LEGACY")
        self.assertEqual([row["id"] for row in by_q["projects"]], ["p-legacy"])
        by_alias = await self._get_json("/api/projects?q=PROJ-ALPHA")
        self.assertEqual([row["id"] for row in by_alias["projects"]], ["p-a"])
        combined = await self._get_json("/api/projects?team=tm-a&q=alpha")
        self.assertEqual({row["id"] for row in combined["projects"]}, {"p-a"})
        empty = await self._get_json("/api/projects?team=tm-a&q=legacy")
        self.assertEqual(empty["projects"], [])
        cleared = await self._get_json("/api/projects")
        self.assertEqual({row["id"] for row in cleared["projects"]}, set(projects))

        detail_response = await self.client.get("/api/projects/p-a")
        self.assertEqual(detail_response.status_code, 200, detail_response.text)
        detail = detail_response.json()
        project = detail["project"]
        self.assertIsInstance(project["models"], list, "项目详情 models 必须归一为数组（与列表一致）")
        self.assertEqual(project["models"], ["m-alpha", "m-beta"])
        self.assertEqual(project["team_name"], "团队 A")
        self.assertEqual(project["organization_id"], "org-a")
        self.assertEqual({k["id"] for k in detail["keys"]}, {"k-a", "k-a2", "k-a-nullorg", "k-other-org-on-pa"})
        self.assertIsInstance(detail["timeline"], list)
        self.assertIn("c-p-143", {item.get("change_id") for item in detail["timeline"] if item["source"] == "change"})
        self.assertIn("usage", {item["source"] for item in detail["timeline"]})
        for sensitive in (HASH_SENTINEL, PREFIX_SENTINEL, PLAINTEXT_SENTINEL, "key_hash"):
            self.assertNotIn(sensitive, detail_response.text)
        for key in detail["keys"]:
            self.assertNotIn("key_hash", key)

        legacy_detail = await self._get_json("/api/projects/p-legacy")
        self.assertIsNone(legacy_detail["project"]["models"])
        self.assertIsNone(legacy_detail["project"]["team_id"])
        self.assertEqual((await self.client.get("/api/projects/ghost-143")).status_code, 404)

        # 配额与用量数据来源：配置项目有策略、未配置项目无策略；花费汇总支持按实体过滤。
        quotas = await self._get_json("/api/quotas")
        scopes = {(p["scope_kind"], p["scope_id"]) for p in quotas["policies"]}
        self.assertIn(("project", "p-a"), scopes)
        self.assertNotIn(("project", "p-c"), scopes)
        usage = await self._get_json("/api/usage/aggregate?window_days=7&group_by=day&project=p-a")
        self.assertGreater(usage["totals"]["calls"], 0)
        spend = await self._get_json("/api/usage/spend?window_days=7&group_by=project&project=p-a&limit=10")
        self.assertIn("spent_micros", spend["totals"])
        self.assertEqual([row["id"] for row in spend["rows"]], ["p-a"], "花费汇总须按实体过滤，只返回该项目")
        self.assertEqual(spend["totals"]["calls"], spend["rows"][0]["calls"])
        unfiltered_spend = await self._get_json("/api/usage/spend?window_days=7&group_by=project&limit=10")
        self.assertGreater(unfiltered_spend["totals"]["calls"], spend["totals"]["calls"])

    async def test_ac1_chat_list_projects_scope_fields_and_a2ui_team_name(self):
        self.use_account(self.root_id, "internal")
        page = await self._get_json("/api/projects")
        page_rows = page["projects"]
        tool_result = chat_tools.tool_list_projects({})
        self.assertTrue(tool_result["ok"], tool_result)
        self.assertEqual(
            [row["id"] for row in tool_result["projects"]],
            [row["id"] for row in page_rows],
            "对话 list_projects 与页面可见范围、顺序一致",
        )
        tool_by_id = {row["id"]: row for row in tool_result["projects"]}
        page_by_id = {row["id"]: row for row in page_rows}
        for project_id, row in page_by_id.items():
            self.assertEqual(tool_by_id[project_id]["team_name"], row["team_name"])
            self.assertEqual(tool_by_id[project_id]["organization_id"], row["organization_id"])
            if row["models"] is not None:
                self.assertEqual(tool_by_id[project_id]["models"], row["models"])
            else:
                self.assertIn(tool_by_id[project_id]["models"], ([], None))
            self.assertEqual(tool_by_id[project_id]["key_count"], row["key_count"])
            self.assertEqual(tool_by_id[project_id]["enabled"], row["enabled"])
        self.assertEqual(
            [row["id"] for row in chat_tools.tool_list_projects({"team": "tm-a"})["projects"]],
            [row["id"] for row in (await self._get_json("/api/projects?team=tm-a"))["projects"]],
        )
        self.assertEqual(
            [row["id"] for row in chat_tools.tool_list_projects({"q": "legacy"})["projects"]],
            [row["id"] for row in (await self._get_json("/api/projects?q=legacy"))["projects"]],
        )
        self.assertNotIn(HASH_SENTINEL, json.dumps(tool_result, ensure_ascii=False))
        self.assertNotIn(PREFIX_SENTINEL, json.dumps(tool_result, ensure_ascii=False))

        # chat.use 只授予内部不受限四角色；绑定角色通过页面走同一范围，不新增对话裁剪。
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(perm.evaluate(role, "chat.use").allowed, role)
        for role in ("org_admin", "org_member", "internal_member", "machine"):
            self.assertFalse(perm.evaluate(role, "chat.use").allowed, role)

        blocks, warnings = a2ui.blocks_for_tool("list_projects", tool_result, "t143")
        self.assertEqual(warnings, [])
        table = next(block for block in blocks if block.get("id") == "t143-projects")
        team_index = table["columns"].index("团队")
        rows = {row[0]: row for row in table["rows"]}
        self.assertEqual(rows["p-a"][team_index], "团队 A", "A2UI 项目表格团队列显示 team_name")
        self.assertEqual(rows["p-legacy"][team_index], "未归属团队", "无团队项目显示未归属团队")
        self.assertEqual(rows["p-dangling"][team_index], "tm-ghost", "缺 team_name 时回退团队编号")

    # ── AC-2 ────────────────────────────────────────────────────────────────

    async def test_ac2_legacy_project_blocked_until_team_supplemented(self):
        self.use_account(self.root_id, "internal")
        # 缺团队/表单空团队：预览被拒，不落库、不签令牌
        self.assertIn("所属团队 必填", chat_write.validate_values("project_upsert", {"id": "p-legacy"}))
        response = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [{"op": "project.upsert", "id": "p-legacy", "enabled": True}],
                "reason": "历史项目补团队前启用",
                "form": {"kind": "project_upsert", "values": {"id": "p-legacy", "enabled": True}},
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["error"], "form_validation_failed")
        self.assertIn("所属团队", response.json()["detail"])
        self.assertEqual(main._plans, {})
        self.assertEqual(self.run_admin_calls, [])
        row = (await self._get_json("/api/projects/p-legacy"))["project"]
        self.assertFalse(row["enabled"])
        self.assertIsNone(row["team_id"])

        # 绑定角色默认看不到没有组织归属的历史项目
        self.use_account(self.org_member_team_a, "external")
        self.assertNotIn("p-legacy", {r["id"] for r in (await self._get_json("/api/projects"))["projects"]})
        self.assertEqual((await self.client.get("/api/projects/p-legacy")).status_code, 404)

        # 平台超管补选团队（模拟编辑落库）后进入组织/团队展示范围，可重新启用
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE projects SET team_id='tm-a' WHERE id='p-legacy'")
        conn.commit()
        conn.close()
        visible = {r["id"] for r in (await self._get_json("/api/projects"))["projects"]}
        self.assertIn("p-legacy", visible, "启用团队下的停用项目对团队成员可见")
        detail = await self._get_json("/api/projects/p-legacy")
        self.assertEqual(detail["project"]["team_name"], "团队 A")
        self.assertFalse(detail["project"]["enabled"])

        # 组织成员只读：不能重新启用（拒绝且零变化）
        denied = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.upsert", "id": "p-legacy", "team_id": "tm-a", "enabled": True}], "reason": "组织成员启用"},
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()["action"], "project.write")
        self.assertEqual(main._plans, {})
        self.assertFalse((await self._get_json("/api/projects/p-legacy"))["project"]["enabled"])

        # 团队管理员与组织管理员可发起重新启用（仅预览，仍零落库）
        for account in (self.team_admin_a, self.org_admin_a):
            self.use_account(account, "external")
            allowed = await self.client.post(
                "/api/change/plan",
                json={"ops": [{"op": "project.upsert", "id": "p-legacy", "team_id": "tm-a", "enabled": True}], "reason": "重新启用项目"},
            )
            self.assertEqual(allowed.status_code, 200, allowed.text)
            self.assertTrue(allowed.json()["report"]["ok"])
            self.assertTrue(allowed.json()["change_token"])
            self.assertFalse((await self._get_json("/api/projects/p-legacy"))["project"]["enabled"])

    async def test_ac2_disabled_project_display_scope_and_usage_key_quota_boundaries(self):
        # 团队成员（org_member 角色）看到本启用团队的启用与停用项目
        self.use_account(self.org_member_team_a, "external")
        listing = await self._get_json("/api/projects")
        ids = {row["id"] for row in listing["projects"]}
        self.assertEqual(ids, {"p-a", "p-a-off"})
        detail_response = await self.client.get("/api/projects/p-a-off")
        self.assertEqual(detail_response.status_code, 200, detail_response.text)
        detail = detail_response.json()
        self.assertEqual(detail["project"]["models"], ["m-alpha"])
        self.assertEqual(detail["project"]["team_name"], "团队 A")
        self.assertFalse(detail["project"]["enabled"])
        self.assertEqual(detail["keys"], [], "停用项目下不可见密钥不随展示范围放开")
        self.assertNotIn("k-a-off", detail_response.text)
        self.assertNotIn(HASH_SENTINEL, detail_response.text)
        # 停用团队下的项目仍不可见；同组织其他团队（未加入）项目不可见
        self.assertEqual((await self.client.get("/api/projects/p-tm-off")).status_code, 404)
        self.assertEqual((await self.client.get("/api/projects/p-c")).status_code, 404)
        self.assertEqual((await self.client.get("/api/projects/p-b")).status_code, 404)

        # 用量、配额、密钥仍按原 _team_scoped_projects（只收启用项目），不随展示放宽
        scoped = main.bindings_module.scope_for_ctx(main, self.ctx)
        self.assertEqual(scoped["projects"], ["p-a"], "共用项目范围函数不改为含停用项目")
        self.assertEqual(scoped["projects"], main.bindings_module._team_scoped_projects(main, self.org_member_team_a, ["org-a"]))
        usage = await self._get_json("/api/usage/aggregate?window_days=7&group_by=day&project=p-a-off")
        self.assertEqual(usage["totals"]["calls"], 0)
        quotas = await self._get_json("/api/quotas")
        scopes = {(p["scope_kind"], p["scope_id"]) for p in quotas["policies"]}
        self.assertIn(("project", "p-a"), scopes)
        self.assertNotIn(("project", "p-a-off"), scopes)
        self.assertNotIn("k-a-off", await self._visible_key_ids(team="tm-a"))
        self.assertEqual(await self._visible_key_ids(project="p-a-off"), set())
        self.assertEqual((await self.client.get("/api/keys/k-a-off")).status_code, 404)

        # 团队管理员：可看本团队启用与停用项目及本团队密钥（按既有 _key_row_visible）
        self.use_account(self.team_admin_a, "external")
        self.assertEqual({r["id"] for r in (await self._get_json("/api/projects"))["projects"]}, {"p-a", "p-a-off"})
        self.assertEqual((await self.client.get("/api/projects/p-a-off")).status_code, 200)
        team_keys = await self._visible_key_ids(team="tm-a")
        self.assertIn("k-a-off", team_keys)
        self.assertIn("k-team-only", team_keys)
        self.assertNotIn("k-other-org-on-pa", team_keys)

        # 组织管理员：本组织项目含停用项目（可管理/重新启用），跨组织不可见
        self.use_account(self.org_admin_a, "external")
        org_ids = {r["id"] for r in (await self._get_json("/api/projects"))["projects"]}
        self.assertTrue({"p-a", "p-a-off", "p-c"}.issubset(org_ids))
        self.assertNotIn("p-b", org_ids)
        self.assertNotIn("p-legacy", org_ids)
        self.assertEqual((await self.client.get("/api/projects/p-a-off")).status_code, 200)
        self.assertEqual((await self.client.get("/api/projects/p-b")).status_code, 404)
        self.assertEqual((await self.client.get("/api/teams/tm-b")).status_code, 404)

    async def test_ac2_team_detail_embedded_projects_and_keys_trimmed(self):
        # 团队成员：内嵌项目按展示范围，内嵌密钥与密钥列表同范围（含 COALESCE 团队组织）
        self.use_account(self.org_member_team_a, "external")
        detail = await self._get_json("/api/teams/tm-a")
        self.assertEqual({p["id"] for p in detail["projects"]}, {"p-a", "p-a-off"})
        visible = await self._visible_key_ids(team="tm-a")
        self.assertEqual({k["id"] for k in detail["keys"]}, visible)
        self.assertEqual(visible, {"k-a", "k-a2", "k-a-nullorg"})
        for hidden in ("k-a-off", "k-team-only", "k-other-org-on-pa"):
            self.assertNotIn(hidden, json.dumps(detail, ensure_ascii=False), "不可见密钥编号不返回、不泄露存在性")

        # 同组织未加入的团队成员：团队详情可看，但内嵌项目与密钥二次裁剪为空
        other_team = await self._get_json("/api/teams/tm-c")
        self.assertEqual(other_team["projects"], [])
        self.assertEqual(other_team["keys"], [])
        self.assertNotIn("p-c", json.dumps(other_team, ensure_ascii=False))
        self.assertNotIn("k-c", json.dumps(other_team, ensure_ascii=False))

        # 内部成员角色同受限范围口径
        self.use_account(self.internal_member_a, "external")
        internal_detail = await self._get_json("/api/teams/tm-a")
        self.assertEqual({k["id"] for k in internal_detail["keys"]}, await self._visible_key_ids(team="tm-a"))

        # 组织管理员/团队管理员/平台超管：内嵌密钥与各自密钥列表完全一致
        for account, kind in (
            (self.org_admin_a, "external"),
            (self.team_admin_a, "external"),
            (self.root_id, "internal"),
        ):
            self.use_account(account, kind)
            team_detail = await self._get_json("/api/teams/tm-a")
            self.assertEqual({k["id"] for k in team_detail["keys"]}, await self._visible_key_ids(team="tm-a"))
            self.assertEqual({p["id"] for p in team_detail["projects"]}, {"p-a", "p-a-off"})

        # 平台超管可见全部；组织隔离对跨组织角色仍 404
        self.use_account(self.org_admin_b, "external")
        self.assertEqual((await self.client.get("/api/teams/tm-a")).status_code, 404)
        self.use_account(self.org_member_team_a, "external")
        self.assertEqual((await self.client.get("/api/teams/tm-b")).status_code, 404)

    async def test_ac2_org_detail_embedded_display_scope_and_project_key_count_visible(self):
        # 组织详情内嵌项目按展示范围（含启用团队下停用项目），内嵌密钥沿用原范围不放宽
        self.use_account(self.org_member_team_a, "external")
        detail = await self._get_json("/api/organizations/org-a")
        project_ids = {p["id"] for p in detail["projects"]}
        self.assertIn("p-a", project_ids)
        self.assertIn("p-a-off", project_ids, "组织详情内嵌项目包含启用团队下的停用项目")
        self.assertNotIn("p-c", project_ids, "未加入团队的其余项目不出现在组织详情内嵌项目")
        self.assertNotIn("p-legacy", project_ids)
        key_ids = {k["id"] for k in detail["keys"]}
        self.assertIn("k-a", key_ids)
        self.assertNotIn("k-a-off", key_ids, "停用项目下不可见密钥不随展示范围放开")
        self.assertEqual((await self.client.get("/api/organizations/org-b")).status_code, 404)

        # D-1 回归：组织详情内嵌 projects 的 key_count 按当前角色可见密钥重算（与项目列表同口径），
        # 内嵌 teams 的 key_count/project_count 亦按可见密钥与展示范围重算，不泄露停用项目/隐藏密钥计数。
        embedded = {row["id"]: row for row in detail["projects"]}
        for project_id, row in embedded.items():
            visible_keys = await self._visible_key_ids(project=project_id)
            self.assertEqual(row["key_count"], len(visible_keys), f"组织详情内嵌项目 {project_id} key_count 只计可见密钥")
        self.assertEqual(embedded["p-a"]["key_count"], 3)
        self.assertEqual(embedded["p-a-off"]["key_count"], 0, "停用项目下不可见密钥不得计入组织详情内嵌 key_count")
        embedded_teams = {row["id"]: row for row in detail["teams"]}
        for team_id, row in embedded_teams.items():
            visible_team_keys = await self._visible_key_ids(team=team_id)
            self.assertEqual(row["key_count"], len(visible_team_keys), f"组织详情内嵌团队 {team_id} key_count 只计可见密钥")
            expected_projects = sum(1 for p_row in detail["projects"] if p_row["team_id"] == team_id)
            self.assertEqual(row["project_count"], expected_projects, f"组织详情内嵌团队 {team_id} project_count 按展示范围")
        self.assertEqual(embedded_teams["tm-a"]["key_count"], 3)
        self.assertEqual(embedded_teams["tm-a"]["project_count"], 2)
        self.assertEqual(embedded_teams["tm-c"]["key_count"], 0)
        self.assertEqual(embedded_teams["tm-c"]["project_count"], 0)
        self.assertEqual(embedded_teams["tm-off"]["key_count"], 0)
        self.assertEqual(embedded_teams["tm-off"]["project_count"], 0)

        # 受限角色项目目录密钥计数只计可见密钥：与密钥列表逐项目对齐
        listing = await self._get_json("/api/projects")
        by_id = {row["id"]: row for row in listing["projects"]}
        for project_id, row in by_id.items():
            visible_keys = await self._visible_key_ids(project=project_id)
            self.assertEqual(row["key_count"], len(visible_keys), f"{project_id} 密钥计数只计可见密钥")
        self.assertEqual(by_id["p-a"]["key_count"], 3)
        self.assertEqual(by_id["p-a-off"]["key_count"], 0)

        # 组织管理员同样按可见密钥计数（跨组织归属的密钥不计入）
        self.use_account(self.org_admin_a, "external")
        admin_listing = {row["id"]: row for row in (await self._get_json("/api/projects"))["projects"]}
        for project_id in ("p-a", "p-a-off", "p-c"):
            visible_keys = await self._visible_key_ids(project=project_id)
            self.assertEqual(admin_listing[project_id]["key_count"], len(visible_keys), project_id)
        self.assertEqual(admin_listing["p-a"]["key_count"], 3)
        admin_org = await self._get_json("/api/organizations/org-a")
        self.assertIn("k-a-off", {k["id"] for k in admin_org["keys"]}, "组织管理员组织详情内嵌密钥沿用原范围")
        admin_embedded = {row["id"]: row for row in admin_org["projects"]}
        for project_id, row in admin_embedded.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(project=project_id)), project_id)
        self.assertEqual(admin_embedded["p-a"]["key_count"], 3)
        self.assertEqual(admin_embedded["p-a-off"]["key_count"], 1)
        self.assertEqual(admin_embedded["p-c"]["key_count"], 1)
        admin_teams = {row["id"]: row for row in admin_org["teams"]}
        for team_id, row in admin_teams.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(team=team_id)), team_id)
            self.assertEqual(row["project_count"], sum(1 for p_row in admin_org["projects"] if p_row["team_id"] == team_id), team_id)
        self.assertEqual(admin_teams["tm-a"]["key_count"], 5)
        self.assertEqual(admin_teams["tm-c"]["key_count"], 1)

        # 平台超管全量且计数等于原始引用数
        self.use_account(self.root_id, "internal")
        root_listing = {row["id"]: row for row in (await self._get_json("/api/projects"))["projects"]}
        for project_id, row in root_listing.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(project=project_id)))
        self.assertEqual(root_listing["p-a"]["key_count"], 4)
        root_org = await self._get_json("/api/organizations/org-a")
        root_embedded = {row["id"]: row for row in root_org["projects"]}
        for project_id, row in root_embedded.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(project=project_id)), project_id)
        self.assertEqual(root_embedded["p-a"]["key_count"], 4)
        root_teams = {row["id"]: row for row in root_org["teams"]}
        for team_id, row in root_teams.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(team=team_id)), team_id)
            self.assertEqual(row["project_count"], sum(1 for p_row in root_org["projects"] if p_row["team_id"] == team_id), team_id)
        self.assertEqual(root_teams["tm-a"]["key_count"], 6)

    async def test_ac4_teams_orgs_list_counts_and_org_detail_embedded_keys_match_visible(self):
        # D-2 回归：/api/teams 列表、/api/organizations 列表受限角色计数按可见密钥/展示范围重算；
        # 组织详情内嵌 keys 与当前角色可见密钥口径一致，不泄露隐藏密钥的存在性、编号与计数。
        async def teams_by_id() -> dict:
            return {row["id"]: row for row in (await self._get_json("/api/teams"))["teams"]}

        async def orgs_by_id() -> dict:
            return {row["id"]: row for row in (await self._get_json("/api/organizations"))["organizations"]}

        async def projects_by_team() -> dict:
            counts: dict[str, int] = {}
            for row in (await self._get_json("/api/projects"))["projects"]:
                team_id = row.get("team_id")
                if team_id:
                    counts[team_id] = counts.get(team_id, 0) + 1
            return counts

        # 外部组织成员（org-a org_member + tm-a user）：列表计数只计可见密钥与展示范围项目
        self.use_account(self.org_member_team_a, "external")
        teams = await teams_by_id()
        projects_per_team = await projects_by_team()
        for team_id, row in teams.items():
            visible_team_keys = await self._visible_key_ids(team=team_id)
            self.assertEqual(row["key_count"], len(visible_team_keys), f"受限成员 teams 列表 {team_id} key_count 只计可见密钥")
            self.assertEqual(row["project_count"], projects_per_team.get(team_id, 0), f"受限成员 teams 列表 {team_id} project_count 按展示范围")
        self.assertEqual(teams["tm-a"]["key_count"], 3)
        self.assertEqual(teams["tm-a"]["project_count"], 2)
        self.assertEqual(teams["tm-c"]["key_count"], 0)
        self.assertEqual(teams["tm-c"]["project_count"], 0)
        self.assertEqual(teams["tm-off"]["key_count"], 0)
        self.assertEqual(teams["tm-off"]["project_count"], 0)
        orgs = await orgs_by_id()
        self.assertEqual(orgs["org-a"]["key_count"], 3)
        self.assertEqual(orgs["org-a"]["enabled_key_count"], 3)
        detail = await self._get_json("/api/organizations/org-a")
        embedded_key_ids = {row["id"] for row in detail["keys"]}
        self.assertEqual(embedded_key_ids, await self._visible_key_ids(), "组织成员组织详情内嵌 keys 与可见密钥列表一致")
        self.assertEqual(embedded_key_ids, {"k-a", "k-a2", "k-a-nullorg"})
        for hidden in ("k-team-only", "k-other-org-on-pa", "k-a-off"):
            self.assertNotIn(hidden, embedded_key_ids, "组织成员内嵌 keys 不泄露不可见密钥编号")

        # 团队管理员（tm-a admin）：组织与团队列表计数按可见口径
        self.use_account(self.team_admin_a, "external")
        teams = await teams_by_id()
        projects_per_team = await projects_by_team()
        for team_id, row in teams.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(team=team_id)), team_id)
            self.assertEqual(row["project_count"], projects_per_team.get(team_id, 0), team_id)
        self.assertEqual(teams["tm-a"]["key_count"], 5)
        self.assertEqual(teams["tm-a"]["project_count"], 2)
        orgs = await orgs_by_id()
        self.assertEqual(orgs["org-a"]["key_count"], 5)
        self.assertEqual(orgs["org-a"]["enabled_key_count"], 5)
        detail = await self._get_json("/api/organizations/org-a")
        self.assertEqual({row["id"] for row in detail["keys"]}, await self._visible_key_ids())
        self.assertNotIn("k-other-org-on-pa", {row["id"] for row in detail["keys"]})

        # 绑定组织管理员（org-a）：跨组织密钥编号不进入计数与内嵌 keys
        self.use_account(self.org_admin_a, "external")
        teams = await teams_by_id()
        projects_per_team = await projects_by_team()
        for team_id, row in teams.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(team=team_id)), team_id)
            self.assertEqual(row["project_count"], projects_per_team.get(team_id, 0), team_id)
        self.assertEqual(teams["tm-a"]["key_count"], 5)
        self.assertEqual(teams["tm-a"]["project_count"], 2)
        self.assertEqual(teams["tm-c"]["key_count"], 1)
        self.assertEqual(teams["tm-c"]["project_count"], 1)
        orgs = await orgs_by_id()
        self.assertEqual(orgs["org-a"]["key_count"], 6)
        self.assertEqual(orgs["org-a"]["enabled_key_count"], 6)
        admin_detail = await self._get_json("/api/organizations/org-a")
        admin_keys = {row["id"] for row in admin_detail["keys"]}
        self.assertEqual(admin_keys, await self._visible_key_ids())
        self.assertEqual(len(admin_keys), 6)
        self.assertNotIn("k-other-org-on-pa", admin_keys, "跨组织编号密钥不进入组织管理员内嵌 keys")

        # 绑定组织管理员（org-b）：只看到本组织计数
        self.use_account(self.org_admin_b, "external")
        orgs = await orgs_by_id()
        self.assertEqual(set(orgs), {"org-b"})
        self.assertEqual(orgs["org-b"]["key_count"], 2)
        self.assertEqual(orgs["org-b"]["enabled_key_count"], 2)

        # 平台超管：全量原始口径不回归
        self.use_account(self.root_id, "internal")
        teams = await teams_by_id()
        projects_per_team = await projects_by_team()
        for team_id, row in teams.items():
            self.assertEqual(row["key_count"], len(await self._visible_key_ids(team=team_id)), team_id)
            self.assertEqual(row["project_count"], projects_per_team.get(team_id, 0), team_id)
        self.assertEqual(teams["tm-a"]["key_count"], 6)
        self.assertEqual(teams["tm-a"]["project_count"], 2)
        self.assertEqual(teams["tm-c"]["key_count"], 1)
        self.assertEqual(teams["tm-c"]["project_count"], 1)
        self.assertEqual(teams["tm-off"]["key_count"], 0)
        self.assertEqual(teams["tm-off"]["project_count"], 1)
        orgs = await orgs_by_id()
        self.assertEqual(orgs["org-a"]["key_count"], 6)
        self.assertEqual(orgs["org-a"]["enabled_key_count"], 6)
        self.assertEqual(orgs["org-b"]["key_count"], 2)
        self.assertEqual(orgs["org-b"]["enabled_key_count"], 2)
        root_detail = await self._get_json("/api/organizations/org-a")
        root_keys = {row["id"] for row in root_detail["keys"]}
        self.assertEqual(root_keys, {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only", "k-c", "k-other-org-on-pa"})
        self.assertEqual(len(root_keys), 7)

    async def test_ac4_masked_attribution_identifiers_for_cross_scope_keys(self):
        # D-3 回归：受限角色读取密钥行（/api/keys、/api/keys/{id}、组织/用户/团队/项目详情内嵌 keys）
        # 不展示可见范围外的团队/项目可识别标识；密钥可见性与计数不变；平台超管保持原始展示。
        def attribution_values(row: dict) -> dict:
            keys = (
                "team_id", "team_name", "project_id", "project_name", "default_project_id",
                "subject_id", "subject_name",
            )
            return {key: row.get(key) for key in keys if key in row}

        # 团队主体密钥挂在可见范围外团队（org-b 管理员可见该密钥但 tm-a 属 org-a，应清空团队标识）
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, project_id) "
            "VALUES ('k-team-orgb','t1','{HASH_SENTINEL}-TEAMORGB',1,'{PREFIX_SENTINEL}-teamorgb',NULL,'org-b','tm-a',NULL)"
        )
        conn.commit()
        conn.close()

        # org-b 管理员：k-other-org-on-pa 可见性/计数不变，但跨组织 tm-a/p-a 标识清空
        self.use_account(self.org_admin_b, "external")
        keys_body = await self._get_json("/api/keys")
        rows = {row["id"]: row for row in keys_body["keys"]}
        self.assertIn("k-other-org-on-pa", rows, "归属 org-b 的密钥对 org-b 管理员仍可见（可见性不变）")
        self.assertIn("k-b", rows)
        self.assertIn("k-team-orgb", rows)
        cross = rows["k-other-org-on-pa"]
        self.assertIsNone(cross.get("team_id"), "跨组织团队标识 tm-a 必须清空")
        self.assertIsNone(cross.get("project_id"), "跨组织项目标识 p-a 必须清空")
        if "default_project_id" in cross:
            self.assertIsNone(cross["default_project_id"], "跨组织默认项目标识必须清空")
        cross_attr = attribution_values(cross)
        self.assertNotIn("tm-a", cross_attr.values(), "密钥行不展示可见范围外团队标识")
        self.assertNotIn("p-a", cross_attr.values(), "密钥行不展示可见范围外项目标识")
        self.assertEqual(rows["k-b"].get("team_id"), "tm-b", "本组织可见团队标识保留")
        self.assertEqual(rows["k-b"].get("project_id"), "p-b", "本组织可见项目标识保留")
        team_key = rows["k-team-orgb"]
        self.assertIsNone(team_key.get("team_id"), "团队主体密钥的跨组织 team_id 清空")
        self.assertEqual(team_key.get("subject_id"), "", "团队主体密钥 subject_id 不残留隐藏团队编号")
        self.assertIsNone(team_key.get("subject_name"), "团队主体密钥 subject_name 不展示隐藏团队名")
        self.assertNotIn("tm-a", attribution_values(team_key).values())
        self.assertNotIn("团队 A", attribution_values(team_key).values())

        # key 详情同口径脱敏
        cross_detail = await self._get_json("/api/keys/k-other-org-on-pa")
        self.assertIsNone(cross_detail.get("team_id"))
        self.assertIsNone(cross_detail.get("project_id"))
        if "default_project_id" in cross_detail:
            self.assertIsNone(cross_detail["default_project_id"])
        self.assertNotIn("tm-a", attribution_values(cross_detail).values())
        self.assertNotIn("p-a", attribution_values(cross_detail).values())
        team_key_detail = await self._get_json("/api/keys/k-team-orgb")
        self.assertIsNone(team_key_detail.get("team_id"))
        self.assertIn(team_key_detail.get("subject_id"), ("", None), "团队主体密钥详情不残留隐藏团队编号")
        self.assertIsNone(team_key_detail.get("subject_name"))

        # 组织详情内嵌 keys 同口径：org-b 仍 2 把原始可见密钥 + 新增团队主体密钥不破坏计数
        org_detail = await self._get_json("/api/organizations/org-b")
        embedded = {row["id"]: row for row in org_detail["keys"]}
        self.assertIn("k-other-org-on-pa", embedded)
        self.assertIsNone(embedded["k-other-org-on-pa"].get("team_id"))
        self.assertIsNone(embedded["k-other-org-on-pa"].get("project_id"))
        self.assertNotIn("tm-a", attribution_values(embedded["k-other-org-on-pa"]).values())
        self.assertNotIn("p-a", attribution_values(embedded["k-other-org-on-pa"]).values())
        self.assertEqual(embedded["k-b"].get("team_id"), "tm-b")
        self.assertEqual(embedded["k-b"].get("project_id"), "p-b")

        # 用户详情内嵌 keys 同口径（sub-b 名下 k-other-org-on-pa 仍随用户可见，但跨组织标识清空）
        user_detail = await self._get_json("/api/users/sub-b")
        user_keys = {row["id"]: row for row in user_detail.get("keys", [])}
        self.assertIn("k-other-org-on-pa", user_keys)
        self.assertIsNone(user_keys["k-other-org-on-pa"].get("team_id"))
        self.assertIsNone(user_keys["k-other-org-on-pa"].get("project_id"))
        self.assertNotIn("tm-a", attribution_values(user_keys["k-other-org-on-pa"]).values())
        self.assertNotIn("p-a", attribution_values(user_keys["k-other-org-on-pa"]).values())

        # org-a 管理员：本组织标识保留、不含跨组织编号密钥
        self.use_account(self.org_admin_a, "external")
        a_rows = {row["id"]: row for row in (await self._get_json("/api/keys"))["keys"]}
        self.assertNotIn("k-other-org-on-pa", a_rows)
        self.assertEqual(len(a_rows), 6, "org-a 管理员可见密钥计数不变")
        self.assertEqual(a_rows["k-a"].get("team_id"), "tm-a")
        self.assertEqual(a_rows["k-a"].get("project_id"), "p-a")
        self.assertEqual(a_rows["k-c"].get("team_id"), "tm-c")
        self.assertEqual(a_rows["k-c"].get("project_id"), "p-c")
        for row in a_rows.values():
            values = set(attribution_values(row).values())
            self.assertNotIn("tm-b", values)
            self.assertNotIn("p-b", values)

        # 组织成员/团队管理员：可见范围内团队与项目标识保留
        self.use_account(self.org_member_team_a, "external")
        m_rows = {row["id"]: row for row in (await self._get_json("/api/keys"))["keys"]}
        self.assertEqual(set(m_rows), {"k-a", "k-a2", "k-a-nullorg"})
        for row in m_rows.values():
            self.assertEqual(row.get("team_id"), "tm-a")
            self.assertEqual(row.get("project_id"), "p-a")
        self.use_account(self.team_admin_a, "external")
        t_rows = {row["id"]: row for row in (await self._get_json("/api/keys"))["keys"]}
        self.assertEqual(set(t_rows), {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only"})
        self.assertEqual(t_rows["k-a-off"].get("team_id"), "tm-a")
        self.assertEqual(t_rows["k-a-off"].get("project_id"), "p-a-off")
        self.assertEqual(t_rows["k-team-only"].get("team_id"), "tm-a")
        self.assertIsNone(t_rows["k-team-only"].get("project_id"))

        # 平台超管：原始展示不变
        self.use_account(self.root_id, "internal")
        root_rows = {row["id"]: row for row in (await self._get_json("/api/keys"))["keys"]}
        root_cross = root_rows["k-other-org-on-pa"]
        self.assertEqual(root_cross.get("team_id"), "tm-a", "平台超管保持原始团队标识")
        self.assertEqual(root_cross.get("project_id"), "p-a", "平台超管保持原始项目标识")
        root_team_key = root_rows["k-team-orgb"]
        self.assertEqual(root_team_key.get("team_id"), "tm-a")
        self.assertEqual(root_team_key.get("subject_id"), "tm-a")
        root_org = await self._get_json("/api/organizations/org-a")
        root_embedded = {row["id"]: row for row in root_org["keys"]}
        self.assertEqual(root_embedded["k-other-org-on-pa"].get("team_id"), "tm-a")
        self.assertEqual(root_embedded["k-other-org-on-pa"].get("project_id"), "p-a")

    async def test_ac4_restricted_role_key_filters_match_visible_attribution_only(self):
        # D-4a 回归（PM 确认 8291277717 / 不通过记录 8291284881）：
        # 受限角色 /api/keys 的 team/project/type 筛选按脱敏后的可见归属匹配，
        # 范围外团队/项目编号不得命中已脱敏行；平台超管与不受限内部只读保持原始筛选与展示；
        # 各角色可见性与计数不变。
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, project_id) "
            "VALUES ('k-team-orgb','t1','{HASH_SENTINEL}-TEAMORGB',1,'{PREFIX_SENTINEL}-teamorgb',NULL,'org-b','tm-a',NULL)"
        )
        conn.commit()
        conn.close()

        # org-b 管理员：k-other-org-on-pa / k-team-orgb 的 tm-a、p-a 属 org-a 不可见，脱敏后归属为空
        self.use_account(self.org_admin_b, "external")
        body, _ = await self._keys_json()
        visible = {row["id"]: row for row in body["keys"]}
        self.assertEqual(set(visible), {"k-b", "k-other-org-on-pa", "k-team-orgb"}, "可见性与计数不变")
        for masked in ("k-other-org-on-pa", "k-team-orgb"):
            self.assertIsNone(visible[masked].get("team_id"), f"{masked} 跨组织团队标识已脱敏")
            self.assertIsNone(visible[masked].get("project_id"), f"{masked} 跨组织项目标识已脱敏")
        self.assertNotIn("tm-a", json.dumps(visible, ensure_ascii=False), "可见行不展示范围外团队编号")

        cross_team, cross_team_text = await self._keys_json(team="tm-a")
        self.assertEqual(cross_team["keys"], [], "范围外 team=tm-a 不命中已脱敏行（D-4a 侧信道）")
        self.assertNotIn("k-other-org-on-pa", cross_team_text)
        self.assertNotIn("k-team-orgb", cross_team_text)
        cross_project, cross_project_text = await self._keys_json(project="p-a")
        self.assertEqual(cross_project["keys"], [], "范围外 project=p-a 不命中已脱敏行（D-4a 侧信道）")
        self.assertNotIn("k-other-org-on-pa", cross_project_text)
        self.assertNotIn("k-team-orgb", cross_project_text)

        own_team, _ = await self._keys_json(team="tm-b")
        self.assertEqual([row["id"] for row in own_team["keys"]], ["k-b"], "可见范围内 team=tm-b 正常命中")
        self.assertEqual(own_team["keys"][0].get("team_id"), "tm-b")
        own_project, _ = await self._keys_json(project="p-b")
        self.assertEqual([row["id"] for row in own_project["keys"]], ["k-b"], "可见范围内 project=p-b 正常命中")
        self.assertEqual(own_project["keys"][0].get("project_id"), "p-b")

        # type 分类按可见归属：k-other-org-on-pa 脱敏后无团队按 personal，
        # 不因原始 tm-a 归入 team_member；k-team-orgb 脱敏后 team_id 为空不归入 team。
        type_member, _ = await self._keys_json(type="team_member")
        self.assertEqual({row["id"] for row in type_member["keys"]}, {"k-b"})
        type_personal, _ = await self._keys_json(type="personal")
        self.assertEqual({row["id"] for row in type_personal["keys"]}, {"k-other-org-on-pa"})
        type_team, _ = await self._keys_json(type="team")
        self.assertEqual(type_team["keys"], [])
        org_a_filter, _ = await self._keys_json(org="org-a")
        self.assertEqual(org_a_filter["keys"], [])

        # org-a 管理员：可见 6 把不变，筛选按本组织可见归属
        self.use_account(self.org_admin_a, "external")
        self.assertEqual(
            await self._visible_key_ids(),
            {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only", "k-c"},
        )
        self.assertEqual(
            await self._visible_key_ids(team="tm-a"),
            {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only"},
        )
        self.assertEqual(await self._visible_key_ids(team="tm-c"), {"k-c"})
        self.assertEqual(await self._visible_key_ids(team="tm-b"), set())
        self.assertEqual(await self._visible_key_ids(project="p-a"), {"k-a", "k-a2", "k-a-nullorg"})
        self.assertEqual(await self._visible_key_ids(project="p-c"), {"k-c"})
        self.assertEqual(await self._visible_key_ids(project="p-b"), set())

        # 组织成员 / 内部成员：3 把不变；范围外 team/project 条件返回空
        for account, kind in (
            (self.org_member_team_a, "external"),
            (self.internal_member_a, "external"),
        ):
            self.use_account(account, kind)
            self.assertEqual(await self._visible_key_ids(), {"k-a", "k-a2", "k-a-nullorg"})
            self.assertEqual(await self._visible_key_ids(team="tm-a"), {"k-a", "k-a2", "k-a-nullorg"})
            self.assertEqual(await self._visible_key_ids(project="p-a"), {"k-a", "k-a2", "k-a-nullorg"})
            self.assertEqual(await self._visible_key_ids(team="tm-b"), set())
            self.assertEqual(await self._visible_key_ids(project="p-b"), set())
            self.assertEqual(await self._visible_key_ids(team="tm-c"), set())
            self.assertEqual(await self._visible_key_ids(project="p-a-off"), set())
            self.assertEqual(
                await self._visible_key_ids(type="team_member"),
                {"k-a", "k-a2", "k-a-nullorg"},
            )
            self.assertEqual(await self._visible_key_ids(type="personal"), set())

        # 团队管理员：5 把（含停用项目与无项目密钥）不变；筛选按本团队可见归属
        self.use_account(self.team_admin_a, "external")
        self.assertEqual(
            await self._visible_key_ids(team="tm-a"),
            {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only"},
        )
        self.assertEqual(await self._visible_key_ids(team="tm-b"), set())
        self.assertEqual(await self._visible_key_ids(project="p-a"), {"k-a", "k-a2", "k-a-nullorg"})
        self.assertEqual(await self._visible_key_ids(project="p-a-off"), {"k-a-off"})
        self.assertEqual(await self._visible_key_ids(project="p-b"), set())
        self.assertEqual(
            await self._visible_key_ids(type="team_member"),
            {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only"},
        )

        # 平台超管与不受限内部只读：原始筛选结果与行内归属不回归
        all_ids = {
            "k-a", "k-b", "k-null", "k-a2", "k-a-nullorg", "k-a-off",
            "k-team-only", "k-other-org-on-pa", "k-c", "k-team-orgb",
        }
        for account, kind in ((self.root_id, "internal"), (self.no_write, "internal")):
            self.use_account(account, kind)
            body, _ = await self._keys_json()
            rows = {row["id"]: row for row in body["keys"]}
            self.assertEqual(set(rows), all_ids, "平台超管/不受限内部只读保持全量原始密钥")
            self.assertEqual(
                await self._visible_key_ids(team="tm-a"),
                {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only", "k-other-org-on-pa", "k-team-orgb"},
            )
            self.assertEqual(
                await self._visible_key_ids(project="p-a"),
                {"k-a", "k-a2", "k-a-nullorg", "k-other-org-on-pa"},
            )
            self.assertEqual(await self._visible_key_ids(team="tm-b"), {"k-b"})
            self.assertEqual(await self._visible_key_ids(project="p-c"), {"k-c"})
            self.assertEqual(await self._visible_key_ids(type="team"), {"k-team-orgb"})
            self.assertEqual(await self._visible_key_ids(type="personal"), {"k-null"})
            self.assertEqual(
                await self._visible_key_ids(type="team_member"),
                {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only", "k-other-org-on-pa", "k-b", "k-c"},
            )
            self.assertEqual(rows["k-other-org-on-pa"].get("team_id"), "tm-a")
            self.assertEqual(rows["k-other-org-on-pa"].get("project_id"), "p-a")
            self.assertEqual(rows["k-team-orgb"].get("team_id"), "tm-a")
            self.assertEqual(rows["k-team-orgb"].get("subject_id"), "tm-a")

    async def test_ac4_restricted_user_detail_embedded_keys_match_visible_scope(self):
        # D-4b 回归（PM 确认 8291277717 / 不通过记录 8291284881）：
        # 受限角色用户详情内嵌 keys 与其 /api/keys 可见集合同口径（页面/接口同源规则以接口断言体现）；
        # 用户详情与 /api/users 列表 key_count/enabled_key_count 与可见集合一致；
        # 平台超管与不受限内部只读保持原始集合与计数。
        scoped_cases = (
            (
                self.org_member_team_a, "external",
                {"k-a", "k-a2", "k-a-nullorg"},
                ("k-a-off", "k-c", "k-team-only", "k-null"),
            ),
            (
                self.internal_member_a, "external",
                {"k-a", "k-a2", "k-a-nullorg"},
                ("k-a-off", "k-c", "k-team-only", "k-null"),
            ),
            (
                self.team_admin_a, "external",
                {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only"},
                ("k-c", "k-null"),
            ),
            (
                self.org_admin_a, "external",
                {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only", "k-c"},
                ("k-null", "k-b", "k-other-org-on-pa"),
            ),
        )
        for account, kind, expected, hidden in scoped_cases:
            self.use_account(account, kind)
            visible_ids = await self._visible_key_ids(user="sub-a")
            self.assertEqual(visible_ids, expected, "用户详情内嵌 keys 必须与 /api/keys 可见集合一致")
            detail = await self._get_json("/api/users/sub-a")
            detail_ids = {row["id"] for row in detail["keys"]}
            self.assertEqual(detail_ids, visible_ids, "用户详情内嵌 keys 与 /api/keys 同口径")
            self.assertEqual(detail_ids, expected)
            detail_text = json.dumps(detail, ensure_ascii=False)
            for key_id in hidden:
                self.assertNotIn(key_id, detail_text, f"用户详情不得出现范围外密钥编号 {key_id}")
            self.assertEqual(detail["user"]["key_count"], len(expected))
            self.assertEqual(detail["user"]["enabled_key_count"], len(expected))
            self.assertEqual(detail["user"]["org_ids"], ["org-a"])
            self.assertEqual(detail["user"]["team_ids"], ["tm-a"])
            self.assertEqual([m["organization_id"] for m in detail["organizations"]], ["org-a"])
            self.assertEqual([m["team_id"] for m in detail["teams"]], ["tm-a"])
            listing = await self._users_by_id()
            self.assertEqual(listing["sub-a"]["key_count"], detail["user"]["key_count"])
            self.assertEqual(listing["sub-a"]["enabled_key_count"], detail["user"]["enabled_key_count"])
            for user_id, row in listing.items():
                user_detail = await self._get_json(f"/api/users/{user_id}")
                self.assertEqual(row["key_count"], user_detail["user"]["key_count"], f"列表与详情 key_count 一致：{user_id}")
                self.assertEqual(
                    row["enabled_key_count"],
                    user_detail["user"]["enabled_key_count"],
                    f"列表与详情 enabled_key_count 一致：{user_id}",
                )
                self.assertEqual(
                    {key["id"] for key in user_detail["keys"]},
                    await self._visible_key_ids(user=user_id),
                    f"用户详情内嵌 keys 与 /api/keys 可见范围一致：{user_id}",
                )

        # org-b 管理员看 sub-b：可见 2 把与 /api/keys 一致，跨组织归属脱敏，计数 2/2
        self.use_account(self.org_admin_b, "external")
        self.assertEqual(await self._visible_key_ids(user="sub-b"), {"k-b", "k-other-org-on-pa"})
        detail_b = await self._get_json("/api/users/sub-b")
        rows_b = {row["id"]: row for row in detail_b["keys"]}
        self.assertEqual(set(rows_b), {"k-b", "k-other-org-on-pa"})
        self.assertEqual(rows_b["k-b"].get("team_id"), "tm-b")
        self.assertEqual(rows_b["k-b"].get("project_id"), "p-b")
        self.assertIsNone(rows_b["k-other-org-on-pa"].get("team_id"))
        self.assertIsNone(rows_b["k-other-org-on-pa"].get("project_id"))
        self.assertEqual(detail_b["user"]["key_count"], 2)
        self.assertEqual(detail_b["user"]["enabled_key_count"], 2)
        self.assertEqual(detail_b["user"]["org_ids"], ["org-b"])
        self.assertEqual(detail_b["user"]["team_ids"], [])
        listing_b = await self._users_by_id()
        self.assertEqual(listing_b["sub-b"]["key_count"], 2)
        self.assertEqual(listing_b["sub-b"]["enabled_key_count"], 2)
        self.assertEqual(listing_b["sub-b"]["org_ids"], ["org-b"])
        for user_id, row in listing_b.items():
            user_detail = await self._get_json(f"/api/users/{user_id}")
            self.assertEqual(row["key_count"], user_detail["user"]["key_count"], f"列表与详情 key_count 一致：{user_id}")
            self.assertEqual(
                row["enabled_key_count"],
                user_detail["user"]["enabled_key_count"],
                f"列表与详情 enabled_key_count 一致：{user_id}",
            )
            self.assertEqual(
                {key["id"] for key in user_detail["keys"]},
                await self._visible_key_ids(user=user_id),
                f"用户详情内嵌 keys 与 /api/keys 可见范围一致：{user_id}",
            )

        # 平台超管与不受限内部只读：原始集合与计数不回归（sub-a 含无组织密钥 k-null）
        raw_sub_a = {"k-a", "k-a2", "k-a-nullorg", "k-a-off", "k-team-only", "k-c", "k-null"}
        for account, kind in ((self.root_id, "internal"), (self.no_write, "internal")):
            self.use_account(account, kind)
            self.assertEqual(
                await self._visible_key_ids(user="sub-a"),
                raw_sub_a,
                "平台超管/不受限内部只读保留原始密钥集合（含 k-null）",
            )
            detail = await self._get_json("/api/users/sub-a")
            self.assertEqual({row["id"] for row in detail["keys"]}, raw_sub_a)
            self.assertEqual(detail["user"]["key_count"], len(raw_sub_a))
            self.assertEqual(detail["user"]["enabled_key_count"], len(raw_sub_a))
            self.assertEqual(detail["user"]["org_ids"], ["org-a"])
            self.assertEqual(detail["user"]["team_ids"], ["tm-a"])
            listing = await self._users_by_id()
            self.assertEqual(listing["sub-a"]["key_count"], len(raw_sub_a))
            self.assertEqual(listing["sub-a"]["enabled_key_count"], len(raw_sub_a))
            detail_b = await self._get_json("/api/users/sub-b")
            raw_rows_b = {row["id"]: row for row in detail_b["keys"]}
            self.assertEqual(set(raw_rows_b), {"k-b", "k-other-org-on-pa"})
            self.assertEqual(raw_rows_b["k-other-org-on-pa"].get("team_id"), "tm-a")
            self.assertEqual(raw_rows_b["k-other-org-on-pa"].get("project_id"), "p-a")

    async def test_ac4_restricted_user_detail_org_team_memberships_trimmed_to_visible(self):
        # 观察项 2 回归（PM 确认 8291277717 / 不通过记录 8291284881）：
        # 受限角色用户详情 organizations/teams 与 /api/users 的 org_ids/team_ids 按可见组织/团队裁剪；
        # /api/users 与 /api/teams 的 org/team 筛选只匹配可见成员关系，隐藏组织/团队编号筛选返回空；
        # 平台超管与不受限内部只读保持原始归属。
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('sub-a','org-b','org_member',1);
            INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-b','sub-a','user',1);
            INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-b','sub-b','user',1);
            INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a','sub-b','user',1);
            """
        )
        conn.commit()
        conn.close()

        def org_team_ids(detail: dict) -> tuple[list[str], list[str]]:
            return (
                [m["organization_id"] for m in detail["organizations"]],
                [m["team_id"] for m in detail["teams"]],
            )

        # org-b 管理员看 sub-b：只见 org-b / tm-b，跨组织 tm-a（团队 A）与 org-a 不出现
        self.use_account(self.org_admin_b, "external")
        detail_b = await self._get_json("/api/users/sub-b")
        self.assertEqual(org_team_ids(detail_b), (["org-b"], ["tm-b"]))
        self.assertEqual(detail_b["user"]["org_ids"], ["org-b"])
        self.assertEqual(detail_b["user"]["team_ids"], ["tm-b"])
        detail_b_text = json.dumps(detail_b, ensure_ascii=False)
        for hidden_text in ("tm-a", "团队 A", "org-a", "p-a"):
            self.assertNotIn(hidden_text, detail_b_text, f"用户详情不展示跨范围归属标识 {hidden_text}")
        listing_b = await self._users_by_id()
        self.assertEqual(listing_b["sub-b"]["org_ids"], ["org-b"])
        self.assertEqual(listing_b["sub-b"]["team_ids"], ["tm-b"])
        self.assertEqual(listing_b["sub-a"]["org_ids"], ["org-b"], "多组织用户按可见组织裁剪 org_ids")
        self.assertEqual(listing_b["sub-a"]["team_ids"], ["tm-b"], "跨组织团队成员关系不进入 team_ids")
        for row in listing_b.values():
            self.assertNotIn("org-a", row["org_ids"])
            self.assertNotIn("tm-a", row["team_ids"])
        self.assertEqual(await self._users_by_id(org="org-a"), {}, "隐藏组织筛选返回空")
        self.assertEqual(await self._users_by_id(team="tm-a"), {}, "隐藏团队筛选返回空")
        self.assertIn("sub-b", await self._users_by_id(org="org-b"))
        self.assertIn("sub-b", await self._users_by_id(team="tm-b"))
        self.assertEqual({r["id"] for r in (await self._get_json("/api/teams?org=org-a"))["teams"]}, set())
        self.assertEqual({r["id"] for r in (await self._get_json("/api/teams?org=org-b"))["teams"]}, {"tm-b"})

        # org-a 组织成员看 sub-a：只见 org-a / tm-a；隐藏 org-b 成员关系与 tm-b 不出现
        self.use_account(self.org_member_team_a, "external")
        detail_a = await self._get_json("/api/users/sub-a")
        self.assertEqual(org_team_ids(detail_a), (["org-a"], ["tm-a"]))
        self.assertEqual(detail_a["user"]["org_ids"], ["org-a"])
        self.assertEqual(detail_a["user"]["team_ids"], ["tm-a"])
        self.assertEqual({row["id"] for row in detail_a["keys"]}, {"k-a", "k-a2", "k-a-nullorg"})
        detail_a_text = json.dumps(detail_a, ensure_ascii=False)
        for hidden_text in ("org-b", "tm-b", "团队 B"):
            self.assertNotIn(hidden_text, detail_a_text, f"用户详情不展示跨范围归属标识 {hidden_text}")
        listing_a = await self._users_by_id()
        self.assertEqual(listing_a["sub-a"]["org_ids"], ["org-a"])
        self.assertEqual(listing_a["sub-a"]["team_ids"], ["tm-a"])
        for row in listing_a.values():
            self.assertNotIn("org-b", row["org_ids"])
            self.assertNotIn("tm-b", row["team_ids"])
        self.assertEqual(await self._users_by_id(org="org-b"), {}, "隐藏组织筛选返回空")
        self.assertEqual(await self._users_by_id(team="tm-b"), {}, "隐藏团队筛选返回空")
        self.assertIn("sub-a", await self._users_by_id(org="org-a"))
        self.assertIn("sub-a", await self._users_by_id(team="tm-a"))
        self.assertEqual({r["id"] for r in (await self._get_json("/api/teams?org=org-b"))["teams"]}, set())
        self.assertNotIn("tm-b", {r["id"] for r in (await self._get_json("/api/teams?org=org-a"))["teams"]})
        self.assertEqual((await self.client.get("/api/users/sub-b")).status_code, 404, "跨组织用户仍 404")

        # 平台超管与不受限内部只读：原始组织/团队归属与筛选不回归
        for account, kind in ((self.root_id, "internal"), (self.no_write, "internal")):
            self.use_account(account, kind)
            detail_a_raw = await self._get_json("/api/users/sub-a")
            self.assertEqual(org_team_ids(detail_a_raw), (["org-a", "org-b"], ["tm-a", "tm-b"]))
            self.assertEqual(detail_a_raw["user"]["org_ids"], ["org-a", "org-b"])
            self.assertEqual(detail_a_raw["user"]["team_ids"], ["tm-a", "tm-b"])
            detail_b_raw = await self._get_json("/api/users/sub-b")
            self.assertEqual(org_team_ids(detail_b_raw), (["org-b"], ["tm-a", "tm-b"]))
            self.assertEqual(detail_b_raw["user"]["org_ids"], ["org-b"])
            self.assertEqual(detail_b_raw["user"]["team_ids"], ["tm-a", "tm-b"])
            self.assertEqual({m["team_id"] for m in detail_b_raw["teams"]}, {"tm-a", "tm-b"})
            self.assertIn("sub-a", await self._users_by_id(org="org-b"))
            self.assertIn("sub-b", await self._users_by_id(team="tm-a"))
            self.assertIn("tm-a", {r["id"] for r in (await self._get_json("/api/teams?org=org-a"))["teams"]})
            self.assertIn("tm-b", {r["id"] for r in (await self._get_json("/api/teams?org=org-b"))["teams"]})

    async def test_ac2_project_maintenance_models_status_and_reauth_zero_change(self):
        self.use_account(self.root_id, "internal")
        # 模型保留/清空预填与不存在模型预览拒绝
        proposed = chat_write.propose("project_upsert", {"id": "p-a"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["prefill"]["team_id"], "tm-a")
        self.assertEqual(proposed["prefill"]["models"], "m-alpha, m-beta")
        bad_model = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.upsert", "id": "p-a", "team_id": "tm-a", "models": ["m-missing"]}], "reason": "不存在的模型"},
        )
        self.assertEqual(bad_model.status_code, 422, bad_model.text)
        self.assertEqual(bad_model.json()["error"], "change_document_rejected")
        self.assertIn("可用模型不存在：m-missing", bad_model.json()["detail"])
        self.assertEqual(main._plans, {})
        self.assertEqual(self.run_admin_calls, [])
        # 清空模型名单（models: []）通过校验并转交网关
        clear_plan = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.upsert", "id": "p-a", "team_id": "tm-a", "models": []}], "reason": "清空模型上限"},
        )
        self.assertEqual(clear_plan.status_code, 200, clear_plan.text)
        self.assertTrue(clear_plan.json()["change_token"])

        # 项目停用即时失败关闭/恢复在管理面状态推导上无需重载、且停用不删密钥
        self.use_account(self.root_id, "internal")
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE projects SET enabled=0 WHERE id='p-a'")
        conn.commit(); conn.close()
        listed = {row["id"]: row for row in (await self._get_json("/api/keys"))["keys"]}
        self.assertEqual(listed["k-a"]["status"], "project_disabled")
        self.assertTrue(listed["k-a"]["enabled"], "停用项目不删除/不改写密钥启用标志")
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE projects SET enabled=1 WHERE id='p-a'")
        conn.commit(); conn.close()
        listed = {row["id"]: row for row in (await self._get_json("/api/keys"))["keys"]}
        self.assertEqual(listed["k-a"]["status"], "active")

        # 删除属敏感操作：取消、缺二次验证、错二次验证均零变化
        before = self._project_delete_probe("p-dangling")
        plan = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.delete", "id": "p-dangling"}], "reason": "删除无引用项目"},
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["project.delete"])
        token = body["change_token"]
        self.assertTrue(token)
        missing = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertIn(token, main._plans)
        wrong = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"x-reauth-token": "WRONG-REAUTH-TOKEN-143"},
        )
        self.assertIn(wrong.status_code, (401, 403), wrong.text)
        self.assertNotIn(PLAINTEXT_SENTINEL, wrong.text)
        self.assertIn(token, main._plans, "错误二次验证不消耗计划、不落库")
        self.assertEqual([call for call in self.run_admin_calls if not call[1]], [])
        self.assertEqual(self._project_delete_probe("p-dangling"), before)

    def _project_delete_probe(self, project_id: str) -> tuple:
        conn = sqlite3.connect(self.keys)
        try:
            row = conn.execute(
                "SELECT id, tenant_id, team_id, project_alias, name, description, enabled, models FROM projects WHERE id=?",
                (project_id,),
            ).fetchone()
        finally:
            conn.close()
        return row

    # ── AC-3 ────────────────────────────────────────────────────────────────

    async def test_ac3_write_confirm_key_create_final_models_intersection(self):
        self.use_account(self.root_id, "internal")
        impact = {
            "available": True,
            "model_groups": [],
            "organizations": [],
            "key_ops": [{"op": "key.create", "id": "k-new", "subject_id": "tm-a"}],
        }

        def confirm_for(allowed, *, project="p-a", team="tm-a", org="org-a"):
            after = {
                "id": "k-new",
                "enabled": True,
                "allowed_models": allowed,
                "owner_project_id": project,
                "default_project_id": project,
                "team_id": team,
                "organization_id": org,
            }
            report = {
                "ok": True,
                "reload_required": False,
                "changes": [{"op": "key.create", "id": "k-new", "before": None, "after": {k: v for k, v in after.items() if v is not None}}],
            }
            return write_confirm.build_plan_confirm(report, impact)

        # 四层交集：密钥 ≤ 项目 ≤ 团队 ≤ 组织，最终取交集
        narrowed = confirm_for(["m-alpha", "m-beta", "m-gamma"])
        self.assertIn("m-alpha", narrowed["model_groups"])
        self.assertIn("m-beta", narrowed["model_groups"])
        self.assertNotIn("m-gamma", narrowed["model_groups"])
        self.assertTrue(narrowed["confirmable"])
        self.assertEqual(narrowed["missing"], [])

        # 星号/空名单按 #99 视为不限：该层不参与交集
        star = confirm_for(["m-alpha", "*"])
        self.assertIn("m-alpha", star["model_groups"])
        self.assertIn("m-beta", star["model_groups"])
        self.assertNotIn("m-gamma", star["model_groups"])
        self.assertNotIn("不限制", star["model_groups"])
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE projects SET models='[\"m-beta\"]' WHERE id='p-a'")
        conn.execute("UPDATE teams SET models=NULL WHERE id='tm-a'")
        conn.execute("UPDATE organizations SET models=NULL WHERE id='org-a'")
        conn.commit(); conn.close()
        star_only = confirm_for(["*"])
        self.assertEqual(star_only["model_groups"].strip(), "m-beta", "含 * 的密钥层视为不限，由项目层决定")
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organizations SET models='[\"m-alpha\",\"m-beta\",\"m-gamma\"]' WHERE id='org-a'")
        conn.execute("UPDATE teams SET models='[\"m-alpha\",\"m-beta\"]' WHERE id='tm-a'")
        conn.execute("UPDATE projects SET models='[\"m-alpha\",\"m-beta\"]' WHERE id='p-a'")
        conn.commit(); conn.close()

        # 四层都不限 => 不限制
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organizations SET models=NULL WHERE id='org-a'")
        conn.execute("UPDATE teams SET models=NULL WHERE id='tm-a'")
        conn.execute("UPDATE projects SET models=NULL WHERE id='p-a'")
        conn.commit(); conn.close()
        unrestricted = confirm_for(None)
        self.assertIn("不限制", unrestricted["model_groups"])
        self.assertNotIn("没有交集", unrestricted["model_groups"])

        # 交集为空 => 明确提示
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE projects SET models='[\"m-gamma\"]' WHERE id='p-a'")
        conn.commit(); conn.close()
        empty = confirm_for(["m-alpha"])
        self.assertIn("各层上限没有交集，没有任何可用模型", empty["model_groups"])
        self.assertTrue(empty["confirmable"])

        # 其他身份库操作维持原文案（历史守卫）
        project_confirm = write_confirm.build_plan_confirm(
            {"ok": True, "reload_required": False, "changes": [{"op": "project.upsert", "id": "p-a", "before": None, "after": {}}]},
            {"available": True, "model_groups": [], "organizations": []},
        )
        self.assertIn("不涉及（这份变更动的是身份库", project_confirm["model_groups"])

        # HTTP 计划响应中的 confirm 投影是页面与对话确认卡的唯一来源
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organizations SET models='[\"m-alpha\",\"m-beta\",\"m-gamma\"]' WHERE id='org-a'")
        conn.execute("UPDATE teams SET models='[\"m-alpha\",\"m-beta\"]' WHERE id='tm-a'")
        conn.execute("UPDATE projects SET models='[\"m-alpha\",\"m-beta\"]' WHERE id='p-a'")
        conn.commit(); conn.close()
        plan = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [{
                    "op": "key.create",
                    "user_id": "sub-a",
                    "team_id": "tm-a",
                    "project_id": "p-a",
                    "allowed_models": ["m-alpha", "m-beta", "m-gamma"],
                }],
                "reason": "项目详情签发",
            },
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"])
        self.assertTrue(body["change_token"])
        confirm_groups = body["confirm"]["model_groups"]
        self.assertIn("m-alpha", confirm_groups)
        self.assertIn("m-beta", confirm_groups)
        self.assertNotIn("m-gamma", confirm_groups)
        self.assertNotIn("不涉及", confirm_groups)
        self.assertNotIn(PLAINTEXT_SENTINEL, plan.text)

        # O-1 回归：API 直接 key.create 不带 organization_id 时，确认卡四层交集按团队所属组织推导组织层
        # （与网关 effective_org 同口径），显式 organization_id 仍优先。
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organizations SET models='[\"m-alpha\"]' WHERE id='org-a'")
        conn.execute("UPDATE organizations SET models='[\"m-beta\"]' WHERE id='org-b'")
        conn.execute("UPDATE teams SET models='[\"m-alpha\",\"m-beta\"]' WHERE id='tm-a'")
        conn.execute("UPDATE projects SET models='[\"m-alpha\",\"m-beta\"]' WHERE id='p-a'")
        conn.commit(); conn.close()
        derived = confirm_for(["m-alpha", "m-beta"], org=None)
        self.assertEqual(derived["model_groups"].strip(), "m-alpha", "未带 organization_id 时按团队所属组织（org-a）推导组织层交集")
        self.assertNotIn("m-beta", derived["model_groups"])
        explicit = confirm_for(["m-alpha", "m-beta"], org="org-b")
        self.assertEqual(explicit["model_groups"].strip(), "m-beta", "显式 organization_id 优先于团队推导组织")
        self.assertNotIn("m-alpha", explicit["model_groups"])
        direct_plan = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [{
                    "op": "key.create",
                    "user_id": "sub-a",
                    "team_id": "tm-a",
                    "project_id": "p-a",
                    "allowed_models": ["m-alpha", "m-beta"],
                }],
                "reason": "API 直连签发不带组织",
            },
        )
        self.assertEqual(direct_plan.status_code, 200, direct_plan.text)
        direct_body = direct_plan.json()
        self.assertTrue(direct_body["report"]["ok"], direct_body)
        self.assertNotIn("organization_id", direct_body["report"]["changes"][0]["after"])
        self.assertEqual(direct_body["confirm"]["model_groups"].strip(), "m-alpha", "计划报告未带 organization_id 时确认卡按团队推导组织层")
        self.assertNotIn("m-beta", direct_body["confirm"]["model_groups"])
        self.assertNotIn(PLAINTEXT_SENTINEL, direct_plan.text)

    async def test_ac3_key_create_validation_quota_hierarchy_and_reauth_zero_change(self):
        self.use_account(self.root_id, "internal")
        # 不存在的模型由预览拒绝（错误结构与原文案不变）
        unknown = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [{"op": "key.create", "user_id": "sub-a", "team_id": "tm-a", "project_id": "p-a", "allowed_models": ["m-ghost"]}],
                "reason": "未知模型",
            },
        )
        self.assertEqual(unknown.status_code, 422, unknown.text)
        self.assertEqual(unknown.json()["error"], "change_document_rejected")
        self.assertIn("可用模型不存在：m-ghost", unknown.json()["detail"])
        self.assertEqual(main._plans, {})

        # 配额层级预检：项目不得超团队、密钥不得超项目（沿用既有 _check_quota_hierarchy）
        project_over = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "quota.upsert", "scope_kind": "project", "scope_id": "p-a", "period": "month", "max_requests": 60}], "reason": "项目超团队上限"},
        )
        self.assertEqual(project_over.status_code, 422, project_over.text)
        self.assertIn("超过了上级", project_over.json()["detail"])
        key_over = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "quota.upsert", "scope_kind": "key", "scope_id": "k-a", "period": "month", "max_requests": 999}], "reason": "密钥超项目上限"},
        )
        self.assertEqual(key_over.status_code, 422, key_over.text)
        self.assertIn("超过了上级", key_over.json()["detail"])
        self.assertEqual(main._plans, {})

        # 团队/组织上限不拦 key.create 写入：只校验模型存在性，交集留给数据面与展示
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE teams SET models='[\"m-alpha\"]' WHERE id='tm-a'")
        conn.execute("UPDATE projects SET models='[\"m-alpha\",\"m-beta\"]' WHERE id='p-a'")
        conn.commit(); conn.close()
        allowed = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [{"op": "key.create", "user_id": "sub-a", "team_id": "tm-a", "project_id": "p-a", "allowed_models": ["m-beta"]}],
                "reason": "团队上限更窄不拦写入",
            },
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertTrue(allowed.json()["report"]["ok"])
        self.assertTrue(allowed.json()["change_token"])

        # key.create 属敏感操作：取消、缺二次验证、错误二次验证均零落库、无明文
        main._plans.clear()
        before_keys = self._key_count()
        plan = await self.client.post(
            "/api/change/plan",
            json={
                "ops": [{"op": "key.create", "user_id": "sub-a", "team_id": "tm-a", "project_id": "p-a", "allowed_models": ["m-alpha"]}],
                "reason": "取消签发",
            },
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(plan.json()["reauth"]["required"])
        self.assertEqual(plan.json()["reauth"]["ops"], ["key.create"])
        missing = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        wrong = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"x-reauth-token": "WRONG-REAUTH-TOKEN-143"},
        )
        self.assertIn(wrong.status_code, (401, 403), wrong.text)
        self.assertNotIn(PLAINTEXT_SENTINEL, wrong.text)
        self.assertIn(token, main._plans)
        self.assertEqual(self._key_count(), before_keys)
        self.assertEqual([call for call in self.run_admin_calls if not call[1]], [])
        self.assertEqual(
            [field["name"] for field in chat_write.form_fields("key_create") if "allowed_models" in field["name"]],
            [],
        )

    def _key_count(self) -> int:
        conn = sqlite3.connect(self.keys)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM virtual_keys").fetchone()[0])
        finally:
            conn.close()

    # ── AC-4 ────────────────────────────────────────────────────────────────

    async def test_ac4_role_visibility_write_scope_and_no_write_zero_change(self):
        # 平台超管：全量读取、全量维护范围
        self.use_account(self.root_id, "internal")
        root_projects = {r["id"] for r in (await self._get_json("/api/projects"))["projects"]}
        self.assertTrue({"p-a", "p-b", "p-a-off", "p-c", "p-legacy", "p-tm-off"}.issubset(root_projects))

        # 绑定组织管理员：限绑定组织
        self.use_account(self.org_admin_a, "external")
        org_projects = {r["id"] for r in (await self._get_json("/api/projects"))["projects"]}
        self.assertTrue({"p-a", "p-a-off", "p-c"}.issubset(org_projects))
        self.assertNotIn("p-b", org_projects)
        self.assertEqual((await self.client.get("/api/projects/p-b")).status_code, 404)
        cross_org = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.upsert", "id": "p-new", "team_id": "tm-b", "name": "跨组织项目"}], "reason": "跨组织"},
        )
        self.assertEqual(cross_org.status_code, 403, cross_org.text)
        self.assertIn("只能挂在所属组织下的团队", cross_org.json()["message"])

        # 团队管理员：只管理本管理团队项目
        self.use_account(self.team_admin_a, "external")
        team_projects = {r["id"] for r in (await self._get_json("/api/projects"))["projects"]}
        self.assertEqual(team_projects, {"p-a", "p-a-off"})
        own_team = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.upsert", "id": "p-new", "team_id": "tm-a", "name": "本团队项目"}], "reason": "本团队新建"},
        )
        self.assertEqual(own_team.status_code, 200, own_team.text)
        # 成功计划会按既有链路写入 main._plans；清掉后再验证跨范围拒绝不签发新令牌。
        main._plans.clear()
        cross_team = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.upsert", "id": "p-new", "team_id": "tm-c", "name": "跨团队项目"}], "reason": "跨团队"},
        )
        self.assertEqual(cross_team.status_code, 403, cross_team.text)
        self.assertIn("只有启用中的团队管理员可以维护该团队成员与项目", cross_team.json()["message"])
        other_team_disable = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.disable", "id": "p-c"}], "reason": "跨团队停用"},
        )
        self.assertEqual(other_team_disable.status_code, 403, other_team_disable.text)
        self.assertEqual(main._plans, {}, "跨范围被拒不签发计划令牌")

        # 组织成员（只读）：可看展示范围，写操作直接拒绝零变化
        self.use_account(self.org_member_team_a, "external")
        before = self._project_delete_probe("p-a")
        member_write = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.upsert", "id": "p-a", "team_id": "tm-a", "name": "组织成员改名"}], "reason": "只读成员写"},
        )
        self.assertEqual(member_write.status_code, 403, member_write.text)
        self.assertIn("只有启用中的团队管理员", member_write.json()["message"])
        member_delete = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.delete", "id": "p-a"}], "reason": "只读成员删"},
        )
        self.assertEqual(member_delete.status_code, 403, member_delete.text)
        self.assertEqual(self._project_delete_probe("p-a"), before)

        # 无项目写权限账号：可读、写操作被拒且零变化（含直接提交 key.create）
        self.use_account(self.no_write, "internal")
        self.assertTrue((await self._get_json("/api/projects"))["projects"])
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE projects SET name='稳定名称' WHERE id='p-a'")
        conn.commit(); conn.close()
        for ops, action in (
            ([{"op": "project.upsert", "id": "p-a", "team_id": "tm-a", "name": "越权改名"}], "project.write"),
            ([{"op": "project.disable", "id": "p-a"}], "project.write"),
            ([{"op": "project.delete", "id": "p-dangling"}], "project.write"),
            ([{"op": "key.create", "user_id": "sub-a", "team_id": "tm-a", "project_id": "p-a"}], "key.write"),
        ):
            response = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "无写权限"})
            self.assertEqual(response.status_code, 403, f"{action}: {response.text}")
            self.assertEqual(response.json()["action"], action)
        self.assertEqual(self._project_delete_probe("p-a")[4], "稳定名称")
        self.assertIsNotNone(self._project_delete_probe("p-dangling"))
        self.assertEqual(main._plans, {})

        # 历史无团队项目对受限角色失败关闭：看不到、写被拒
        self.use_account(self.org_admin_a, "external")
        self.assertEqual((await self.client.get("/api/projects/p-legacy")).status_code, 404)
        legacy_write = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.upsert", "id": "p-legacy", "team_id": "tm-a", "enabled": True}], "reason": "组织管理员补团队"},
        )
        self.assertEqual(legacy_write.status_code, 403, legacy_write.text)
        self.assertEqual(main._plans, {})
        # 只有不受限内部角色（平台超管）能补选团队；补后进入对应组织绑定范围
        self.use_account(self.root_id, "internal")
        root_supplement = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "project.upsert", "id": "p-legacy", "team_id": "tm-a", "enabled": True}], "reason": "平台超管补团队"},
        )
        self.assertEqual(root_supplement.status_code, 200, root_supplement.text)
        main._plans.clear()


if __name__ == "__main__":
    import unittest

    unittest.main()
