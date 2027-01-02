"""议题 #92 在组织上标注成本中心：管理面读接口、对话预填/表单、预览拒绝与权限口径单测。

覆盖：
- AC-1：组织列表/详情/表单成本中心设置、修改、留空清空（省略字段）；预览差异与变更记录用
  cost_center 改前改后；只改成本中心不误清空名称/类型/租户/联系人/模型上限；仅空白/显式空串由网关
  预览按既有文案拒绝、零变化；超长与控制字符由表单校验按字段拒绝（含直接提交计划）；取消零变化。
- AC-2：对话 list_organizations 有值返回、未设置为空；propose_org_upsert 回填现值、未填空串；
  对话拼装口径（空串省略、仅空白原样带入）与页面/详情/同一变更记录一致；取消零变化。
- AC-3：旧库（身份表齐全、缺 organizations.cost_center 列）列表/详情/对话查询不带该键，
  对话预填（已有与新建组织）不返回该键且字段清单不变；只提交其他字段保存成功入审计，
  带成本中心值在预览被拒并提示缺列/迁移、零落库；正常库停用再启用保留成本中心、展示名、
  联系人与模型上限。
- AC-4：平台超管可写；成本管理员/运维/内部只读可读可见组织成本中心；绑定范围角色只看绑定组织、
  跨组织 404、无对话入口；无写权限无写表单/写工具、直接提交计划与应用 403 且零变化；
  设置成本中心前后组织/项目/模型/密钥维度分摊与用量汇总不变；审计可查且无敏感信息。

夹具全部用临时 SQLite（TemporaryDirectory 在 tearDown 清理）与明显测试哨兵；
不读 .local/ 或 keys/，不写任何口令/令牌；断言不写死易漂移的全局计数或绝对日期。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.chat.prefills import config_prefills as cp

# 明显测试哨兵：联系人不是凭据；测试不写任何口令、令牌或密钥值。
CONTACT_NAME = "张三（测试联系人）"
CONTACT_EMAIL = "owner-92@example.com"
OTHER_CONTACT_NAME = "李四（测试联系人）"
OTHER_CONTACT_EMAIL = "lisi-92@example.com"
OLD_NAME = "老组织（测试）"
NEW_NAME = "新组织（测试）"

COST_CENTER_COLUMN_REJECTION = (
    "身份库的 organizations 表没有 cost_center 列，存不了成本中心（organizations.cost_center）。"
    "给 organizations 表补上这一列（或运行 admin migrate --keys <path>）再来；不填成本中心则照常"
)
WHITESPACE_COST_CENTER_ERROR = "成本中心不能是空白（不想要成本中心就不带这一项）"

SENSITIVE_KEYS = ("password", "key_hash", "secret", "authorization", "reauth_token")

NO_IDENTITY_WRITE_ROLES = ("ops", "cost_admin", "internal_readonly", "org_admin", "org_member", "internal_member")
BOUND_ROLES = ("org_admin", "org_member", "internal_member")
READ_COST_CENTER_ROLES = ("ops", "cost_admin", "internal_readonly")


def _identity_ddl(*, with_cost_center: bool = True) -> str:
    """身份库 v7 全量身份表；with_cost_center=False 只缺 organizations.cost_center 一列。"""
    cost_center = ", cost_center TEXT" if with_cost_center else ""
    return (
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, "
        f"enabled INTEGER NOT NULL, name TEXT{cost_center}, contact_name TEXT, contact_email TEXT, models TEXT);"
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal', "
        "login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active');"
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, "
        "user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, "
        "PRIMARY KEY (user_id, organization_id));"
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, "
        "name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1);"
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', "
        "enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id));"
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, "
        "name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1);"
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, "
        "kill_switch INTEGER NOT NULL DEFAULT 0);"
        "CREATE TABLE dictionary_entries (kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, "
        "name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id));"
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, "
        "enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, "
        "is_service_account INTEGER NOT NULL DEFAULT 0, default_project_id TEXT, default_application_id TEXT, "
        "default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, "
        "blocked INTEGER NOT NULL DEFAULT 0, metadata TEXT);"
    )


REGISTRY_DDL = (
    "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, enabled INTEGER, type TEXT);"
    "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT, "
    "priority INTEGER, enabled INTEGER);"
    "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, "
    "source_ip TEXT NOT NULL DEFAULT '', reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]', "
    "category TEXT NOT NULL DEFAULT 'config', scope TEXT, detail TEXT NOT NULL DEFAULT '', "
    "changes_json TEXT NOT NULL DEFAULT '[]');"
)

USAGE_DDL = (
    "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
    "CREATE TABLE usage_daily (day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL, "
    "project_id TEXT NOT NULL, application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL, "
    "model TEXT NOT NULL, provider TEXT NOT NULL, endpoint_id TEXT NOT NULL, status_code INTEGER NOT NULL, "
    "calls INTEGER NOT NULL, failed INTEGER NOT NULL, rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, "
    "tokens_out INTEGER NOT NULL, cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL, "
    "PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code));"
    "CREATE TABLE usage_events (request_id TEXT, ts TEXT, provider TEXT, model TEXT, endpoint_id TEXT, "
    "org_id TEXT, project_id TEXT, application_id TEXT, tool_id TEXT, virtual_key_id TEXT, subject_id TEXT, "
    "status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER, usage_state TEXT);"
    "CREATE TABLE rejected_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, request_id TEXT, path TEXT, "
    "status_code INTEGER, reason TEXT, key_prefix TEXT, source_ip TEXT, client_id TEXT, detail TEXT, organization_id TEXT);"
)


class OrgCostCenter92Base(unittest.IsolatedAsyncioTestCase):
    """共享夹具：临时库 + ASGI 真路由 + 忠实模拟网关 org.upsert / org.disable 的 _run_admin 桩。"""

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addAsyncCleanup(self._cleanup_tmp)
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(str(self.admin)).initialize()
        for path, ddl in (
            (self.registry, REGISTRY_DDL),
            (self.usage, USAGE_DDL),
        ):
            conn = sqlite3.connect(path)
            conn.executescript(ddl)
            conn.commit()
            conn.close()
        self.ctx = {
            "account_id": "acc-92",
            "login_name": "root92",
            "display_name": "Root 92",
            "kind": "internal",
            "session_id": "sess-92",
        }
        self.role = "platform_admin"
        self.admin_calls: list[dict] = []
        self.gateway_reload = mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})
        self.record_reload = mock.AsyncMock()
        self.impact = {"available": True, "model_groups": [], "organizations": []}
        self.patches: list = []
        self.client: httpx.AsyncClient | None = None
        try:
            self.patches = [
                mock.patch.object(main, "ADMIN_DB", str(self.admin)),
                mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
                mock.patch.object(main, "KEYS_DB", str(self.keys)),
                mock.patch.object(main, "USAGE_DB", str(self.usage)),
                mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
                mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
                mock.patch.object(main, "_run_admin", side_effect=self._fake_run_admin),
                mock.patch.object(main, "_estimate_impact", side_effect=lambda report: self.impact),
                mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
                mock.patch.object(main, "_record_reload", new=self.record_reload),
                mock.patch.object(main, "_plans", {}),
            ]
            for patcher in self.patches:
                patcher.start()
            self.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            )
        except Exception:
            self._stop_patches()
            if self.client is not None:
                await self.client.aclose()
            raise

    async def asyncTearDown(self) -> None:
        if self.client is not None:
            await self.client.aclose()
        self._stop_patches()

    async def _cleanup_tmp(self) -> None:
        try:
            self.tmp.cleanup()
        except OSError:
            pass

    def _stop_patches(self) -> None:
        for patcher in reversed(getattr(self, "patches", [])):
            patcher.stop()
        self.patches = []

    # ── 数据库夹具 ─────────────────────────────────────────────────────────

    def _setup_keys(self, *, with_cost_center: bool = True, rows: list[dict] | None = None) -> None:
        if self.keys.exists():
            self.keys.unlink()
        conn = sqlite3.connect(self.keys)
        conn.executescript(_identity_ddl(with_cost_center=with_cost_center))
        for row in rows or []:
            columns = ["id", "tenant_id", "kind", "enabled", "name"]
            values = [row["id"], row.get("tenant_id", "t1"), row.get("kind", "internal"),
                      1 if row.get("enabled", True) else 0, row.get("name")]
            for column in ("cost_center", "contact_name", "contact_email", "models"):
                if column == "cost_center" and not with_cost_center:
                    continue
                columns.append(column)
                values.append(row.get(column))
            conn.execute(
                f"INSERT INTO organizations ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                values,
            )
        conn.commit()
        conn.close()

    def _org_columns(self) -> set[str]:
        conn = sqlite3.connect(self.keys)
        try:
            return {row[1] for row in conn.execute("PRAGMA table_info(organizations)").fetchall()}
        finally:
            conn.close()

    def _org_row(self, org_id: str) -> dict | None:
        conn = sqlite3.connect(self.keys)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM organizations WHERE id = ?", (org_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def _audit_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute("SELECT * FROM admin_changes ORDER BY ts, rowid").fetchall()]
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def _add_membership(self, account_id: str, org_id: str, role: str = "org_admin") -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?,?,?,1)",
            (account_id, org_id, role),
        )
        conn.commit()
        conn.close()

    # ── 模拟网关（org.upsert / org.disable 与审计；校验文案与网关 validate.rs 一致）───

    @staticmethod
    def _gateway_org(row: dict | None, columns: set[str]) -> dict | None:
        if not row:
            return None
        view = {
            "id": row["id"],
            "tenant_id": row.get("tenant_id", "t1"),
            "kind": row["kind"],
            "enabled": bool(row["enabled"]),
        }
        for column in ("name", "cost_center", "contact_name", "contact_email"):
            if column in columns and row.get(column) is not None:
                view[column] = row[column]
        if "models" in columns and row.get("models") is not None:
            try:
                view["models"] = json.loads(row["models"])
            except (TypeError, ValueError):
                view["models"] = row["models"]
        return view

    @staticmethod
    def _key_changes(changes: list[dict]) -> list[dict]:
        out = []
        for change in changes:
            before, after = change.get("before"), change.get("after")
            diff: dict[str, list] = {}
            if before is None and isinstance(after, dict):
                for name, value in after.items():
                    if value is not None:
                        diff[name] = [None, value]
            elif isinstance(before, dict) and after is None:
                if "enabled" in before:
                    diff["enabled"] = [before["enabled"], False]
            elif isinstance(before, dict) and isinstance(after, dict):
                for name in sorted(set(before) | set(after)):
                    old, new = before.get(name), after.get(name)
                    if old != new:
                        diff[name] = [old, new]
            out.append({"op": change.get("op"), "id": change.get("id"), "diff": diff})
        return out

    def _apply_to_keys(self, op: dict, columns: set[str]) -> None:
        conn = sqlite3.connect(self.keys)
        try:
            existing = conn.execute(
                "SELECT * FROM organizations WHERE id = ?", (op.get("id"),)
            ).fetchone()
            if op["op"] == "org.disable":
                conn.execute("UPDATE organizations SET enabled = 0 WHERE id = ?", (op.get("id"),))
                conn.commit()
                return
            if existing is None:
                cols = ["id", "tenant_id", "kind", "enabled"]
                vals = [op.get("id"), op.get("tenant_id", "t1"), op.get("kind"),
                        1 if op.get("enabled", True) else 0]
                for column in ("name", "cost_center", "contact_name", "contact_email"):
                    if column in columns:
                        cols.append(column)
                        vals.append(op.get(column))
                if "models" in columns:
                    cols.append("models")
                    models = op.get("models")
                    vals.append(json.dumps(models, ensure_ascii=False) if models is not None else None)
                conn.execute(
                    f"INSERT INTO organizations ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                    vals,
                )
            else:
                updates = ["enabled = ?", "kind = ?"]
                vals: list = [1 if op.get("enabled", True) else 0, op.get("kind")]
                for column in ("name", "cost_center", "contact_name", "contact_email"):
                    if column in columns:
                        updates.append(f"{column} = ?")
                        vals.append(op.get(column))
                if "models" in columns and "models" in op:
                    updates.append("models = ?")
                    models = op.get("models")
                    vals.append(json.dumps(models, ensure_ascii=False) if models is not None else None)
                vals.append(op.get("id"))
                conn.execute(f"UPDATE organizations SET {', '.join(updates)} WHERE id = ?", vals)
            conn.commit()
        finally:
            conn.close()

    def _insert_audit(self, doc: dict, changes: list[dict]) -> None:
        conn = sqlite3.connect(self.registry)
        try:
            conn.execute(
                "INSERT INTO admin_changes (change_id, ts, actor, source_ip, reason, result, ops_json, "
                "category, scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    doc["change_id"],
                    datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    doc.get("actor") or "admin",
                    doc.get("source_ip") or "127.0.0.1",
                    doc.get("reason") or "",
                    "applied",
                    json.dumps(doc.get("ops") or [], ensure_ascii=False),
                    "permission",
                    "",
                    "",
                    json.dumps(self._key_changes(changes), ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    async def _fake_run_admin(self, doc: dict, plan_only: bool):
        snapshot = json.loads(json.dumps(doc, ensure_ascii=False))
        self.admin_calls.append({"doc": snapshot, "plan_only": plan_only})
        columns = self._org_columns()
        errors: list[str] = []
        changes: list[dict] = []
        for op in snapshot.get("ops") or []:
            if not isinstance(op, dict) or op.get("op") not in ("org.upsert", "org.disable"):
                continue
            op_id = str(op.get("id") or "")
            existing = self._org_row(op_id)
            before = self._gateway_org(existing, columns) if existing else None
            if op["op"] == "org.disable":
                if existing is None:
                    errors.append(f"组织不存在：{op_id}")
                changes.append({"op": "org.disable", "id": op_id, "secret": None, "before": before, "after": None})
                continue
            if existing is not None:
                if existing["kind"] != op.get("kind"):
                    errors.append(
                        f"组织类型建好后不可修改（{op_id} 现在是 {existing['kind']}，不能改成 {op.get('kind')}）"
                    )
                if existing.get("tenant_id") != op.get("tenant_id", existing.get("tenant_id")):
                    errors.append(
                        f"组织所属租户建好后不可修改（{op_id} 现在是 {existing.get('tenant_id')}，"
                        f"不能改成 {op.get('tenant_id')}）"
                    )
            if "cost_center" in op:
                value = op.get("cost_center")
                if isinstance(value, str):
                    trimmed = value.strip()
                    if trimmed == "":
                        errors.append(WHITESPACE_COST_CENTER_ERROR)
                    elif len(trimmed) > 64:
                        errors.append(f"成本中心最长 64 字：{len(trimmed)}")
                    elif any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                        errors.append("成本中心里不能有控制字符")
                if "cost_center" not in columns:
                    errors.append(COST_CENTER_COLUMN_REJECTION)
            after: dict = {
                "id": op_id,
                "tenant_id": op.get("tenant_id", "t1"),
                "kind": op.get("kind"),
                "enabled": bool(op.get("enabled", True)),
            }
            for column in ("name", "cost_center", "contact_name", "contact_email"):
                if column in columns and op.get(column) is not None:
                    after[column] = op.get(column)
            if "models" in columns:
                if "models" in op:
                    if op.get("models") is not None:
                        after["models"] = op.get("models")
                elif existing and existing.get("models") is not None:
                    try:
                        after["models"] = json.loads(existing["models"])
                    except (TypeError, ValueError):
                        after["models"] = existing["models"]
            changes.append({"op": "org.upsert", "id": op_id, "secret": None, "before": before, "after": after})
        if errors:
            report = {
                "ok": False,
                "mode": "plan" if plan_only else "apply",
                "replayed": False,
                "exit_code": 2,
                "changes": changes,
                "errors": errors,
                "reload_required": False,
            }
            return (2, report, None, None)
        report = {
            "ok": True,
            "mode": "plan" if plan_only else "apply",
            "replayed": False,
            "exit_code": 0,
            "changes": changes,
            "errors": [],
            "reload_required": False,
        }
        if plan_only:
            return (0, report, None, None)
        for op in snapshot.get("ops") or []:
            if isinstance(op, dict) and op.get("op") in ("org.upsert", "org.disable"):
                self._apply_to_keys(op, columns)
        self._insert_audit(snapshot, changes)
        return (0, report, None, None)

    # ── 小型断言辅助 ───────────────────────────────────────────────────────

    def _assert_no_sensitive_keys(self, payload: object, where: str) -> None:
        text = json.dumps(payload, ensure_ascii=False)
        for key in SENSITIVE_KEYS:
            self.assertNotIn(key, text, f"{where} 不得出现敏感字段 {key}")

    def _org_snapshot_without(self, row: dict | None, *excluded: str) -> dict | None:
        if row is None:
            return None
        return {k: v for k, v in row.items() if k not in excluded}

    def _form_values(self, **overrides) -> dict:
        values = {
            "id": "org-fin",
            "kind": "internal",
            "enabled": "true",
            "name": "财务部（测试）",
            "cost_center": "CC-1001",
        }
        values.update(overrides)
        return values

    def _page_op_from_values(self, values: dict) -> dict:
        """按页面表单口径构造 org.upsert：空串省略 cost_center，非空原样（仅空白不清空）。"""
        op: dict = {
            "op": "org.upsert",
            "id": values["id"],
            "kind": values.get("kind") or "internal",
            "enabled": values.get("enabled") == "true",
        }
        name = (values.get("name") or "").strip()
        if name:
            op["name"] = name
        cost_center = values.get("cost_center")
        if cost_center:
            op["cost_center"] = cost_center
        contact_name = (values.get("contact_name") or "").strip()
        contact_email = (values.get("contact_email") or "").strip()
        if contact_name:
            op["contact_name"] = contact_name
        if contact_email:
            op["contact_email"] = contact_email
        if "models" in values:
            op["models"] = values["models"]
        return op

    def _chat_op(self, values: dict, defaults: dict | None = None) -> dict:
        """按对话拼装口径构造 org.upsert：空串省略 cost_center/name，仅空白原样；带回联系人默认值，不传 models。"""
        defaults = defaults or {}
        op: dict = {
            "op": "org.upsert",
            "id": values["id"],
            "kind": values.get("kind") or "internal",
            "enabled": True if values.get("enabled", "true") == "" else values.get("enabled") == "true",
        }
        name = values.get("name") or ""
        if name.strip():
            op["name"] = name.strip()
        cost_center = values.get("cost_center")
        if cost_center:
            op["cost_center"] = cost_center if cost_center.strip() == "" else cost_center.strip()
        for key in ("contact_name", "contact_email"):
            value = defaults.get(key)
            if value is not None and value != "" and key not in op:
                op[key] = value
        return op

    async def _plan_and_apply(self, op: dict, *, form: dict | None = None, reason: str = "维护成本中心") -> dict:
        payload: dict = {"ops": [op], "reason": reason}
        if form is not None:
            payload["form"] = form
        planned = await self.client.post("/api/change/plan", json=payload)
        self.assertEqual(planned.status_code, 200, planned.text)
        body = planned.json()
        self.assertTrue(body["report"]["ok"], body)
        token = body.get("change_token")
        self.assertTrue(token, f"预览通过应签发确认令牌：{body}")
        applied = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0, applied.text)
        self.assertFalse(applied.json()["reload"]["called"], "身份库写操作不触发网关重载")
        return body


class OrgCostCenter92Tests(OrgCostCenter92Base):
    # ── AC-1 页面设置、修改、清空与校验 ────────────────────────────────────

    async def test_ac1_page_cost_center_set_modify_clear_preview_diff_audit_and_other_fields_unchanged(self):
        self._setup_keys(
            rows=[
                {
                    "id": "org-fin", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": "财务部（测试）", "cost_center": "CC-1001",
                    "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL,
                    "models": json.dumps(["m-alpha", "m-beta"]),
                },
            ],
        )
        initial_fin = self._org_row("org-fin")
        self.assertEqual(initial_fin["cost_center"], "CC-1001")

        # 新建设置成本中心：预览差异含成本中心改前（无）改后；取消预览零变化
        new_values = self._form_values(
            id="org-new", name="新财务部（测试）", cost_center="CC-2002",
            contact_name=CONTACT_NAME, contact_email=CONTACT_EMAIL,
        )
        new_op = self._page_op_from_values(new_values)
        planned = await self.client.post(
            "/api/change/plan",
            json={"ops": [new_op], "form": {"kind": "org_upsert", "values": new_values}, "reason": "新建组织"},
        )
        self.assertEqual(planned.status_code, 200, planned.text)
        plan_body = planned.json()
        self.assertTrue(plan_body["report"]["ok"], plan_body)
        self.assertFalse(plan_body["report"]["reload_required"])
        self.assertIsNone(plan_body["report"]["changes"][0]["before"])
        self.assertEqual(plan_body["report"]["changes"][0]["after"]["cost_center"], "CC-2002")
        token = plan_body.get("change_token")
        self.assertTrue(token)
        main._plans.pop(token, None)
        cancelled = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(cancelled.status_code, 422, "取消预览后令牌不得再应用")
        self.assertEqual(len(self.admin_calls), 1, "取消预览不得调用网关应用")
        self.assertIsNone(self._org_row("org-new"), "取消预览零落库")
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)

        # 正式预览并应用新建：列表与详情显示新值
        created_body = await self._plan_and_apply(
            new_op, form={"kind": "org_upsert", "values": new_values}, reason="新建组织"
        )
        self.assertEqual(created_body["report"]["changes"][0]["after"]["cost_center"], "CC-2002")
        self.assertEqual(self._org_row("org-new")["cost_center"], "CC-2002")
        listed = await self.client.get("/api/organizations")
        self.assertEqual(listed.status_code, 200, listed.text)
        rows = {row["id"]: row for row in listed.json()["organizations"]}
        self.assertEqual(rows["org-new"]["cost_center"], "CC-2002")
        detail_new = await self.client.get("/api/organizations/org-new")
        self.assertEqual(detail_new.status_code, 200, detail_new.text)
        self.assertEqual(detail_new.json()["organization"]["cost_center"], "CC-2002")

        # 修改 org-fin 成本中心：预览差异显示改前改后；只改成本中心不误清空其他字段
        modify_values = self._form_values(
            cost_center="CC-9002", contact_name=CONTACT_NAME, contact_email=CONTACT_EMAIL,
        )
        modify_op = self._page_op_from_values(modify_values)
        planned_modify = await self.client.post(
            "/api/change/plan",
            json={"ops": [modify_op], "form": {"kind": "org_upsert", "values": modify_values}, "reason": "修改成本中心"},
        )
        self.assertEqual(planned_modify.status_code, 200, planned_modify.text)
        modify_body = planned_modify.json()
        change = modify_body["report"]["changes"][0]
        self.assertEqual(change["before"]["cost_center"], "CC-1001")
        self.assertEqual(change["after"]["cost_center"], "CC-9002")
        self.assertTrue(modify_body.get("change_token"))
        main._plans.pop(modify_body["change_token"], None)
        applied_modify = await self.client.post(
            "/api/change/apply", json={"change_token": modify_body["change_token"]}
        )
        self.assertEqual(applied_modify.status_code, 422)
        self.assertEqual(self._org_row("org-fin"), initial_fin, "取消修改预览零变化")
        await self._plan_and_apply(
            modify_op, form={"kind": "org_upsert", "values": modify_values}, reason="修改成本中心"
        )
        after_modify = self._org_row("org-fin")
        self.assertEqual(after_modify["cost_center"], "CC-9002")
        self.assertEqual(
            self._org_snapshot_without(after_modify, "cost_center"),
            self._org_snapshot_without(initial_fin, "cost_center"),
            "只改成本中心不得改动名称、类型、租户、联系人与模型上限",
        )
        listed_after_modify = {
            row["id"]: row for row in (await self.client.get("/api/organizations")).json()["organizations"]
        }
        self.assertEqual(listed_after_modify["org-fin"]["cost_center"], "CC-9002")
        detail_modify = await self.client.get("/api/organizations/org-fin")
        self.assertEqual(detail_modify.json()["organization"]["cost_center"], "CC-9002")

        # 留空清空：字段省略（不是空串）；展示字段按页面带回；应用后空且其他字段不变
        clear_values = self._form_values(
            cost_center="", contact_name=CONTACT_NAME, contact_email=CONTACT_EMAIL,
        )
        clear_op = self._page_op_from_values(clear_values)
        self.assertNotIn("cost_center", clear_op, "留空清空应省略 cost_center 字段")
        clear_body = await self._plan_and_apply(
            clear_op, form={"kind": "org_upsert", "values": clear_values}, reason="清空成本中心"
        )
        clear_change = clear_body["report"]["changes"][0]
        self.assertEqual(clear_change["before"]["cost_center"], "CC-9002")
        self.assertIsNone(clear_change["after"].get("cost_center"))
        after_clear = self._org_row("org-fin")
        self.assertIsNone(after_clear["cost_center"])
        self.assertEqual(
            self._org_snapshot_without(after_clear, "cost_center"),
            self._org_snapshot_without(after_modify, "cost_center"),
            "清空成本中心不得误清空名称、类型、租户、联系人与模型上限",
        )
        listed_after_clear = {
            row["id"]: row for row in (await self.client.get("/api/organizations")).json()["organizations"]
        }
        self.assertIsNone(listed_after_clear["org-fin"]["cost_center"])
        detail_clear = await self.client.get("/api/organizations/org-fin")
        self.assertIsNone(detail_clear.json()["organization"]["cost_center"])

        # 变更记录/审计：同一变更记录可查，含成本中心改前改后，无敏感字段
        audit = await self.client.get("/api/changes?category=permission&limit=200")
        self.assertEqual(audit.status_code, 200, audit.text)
        audit_body = audit.json()
        self._assert_no_sensitive_keys(audit_body, "审计响应")
        org_fin_rows = [
            row for row in audit_body["changes"]
            if any(op.get("op") == "org.upsert" and op.get("id") == "org-fin" for op in row.get("ops", []))
        ]
        diffs = [row["changes"][0]["diff"].get("cost_center") for row in org_fin_rows if row.get("changes")]
        self.assertIn(["CC-1001", "CC-9002"], diffs)
        self.assertIn(["CC-9002", None], diffs)
        self.assertEqual(self.gateway_reload.await_count, 0)
        self.assertEqual(self.record_reload.await_count, 0)

    async def test_ac1_page_whitespace_and_explicit_empty_cost_center_rejected_by_gateway_preview_zero_change(self):
        self._setup_keys(
            rows=[
                {
                    "id": "org-fin", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": "财务部（测试）", "cost_center": "CC-1001",
                    "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL,
                    "models": json.dumps(["m-alpha"]),
                },
            ],
        )
        before = self._org_row("org-fin")
        audit_before = self._audit_rows()

        # 表单校验层：仅空白通过（trim 后为空，不拦截），真正的拒绝在网关预览
        validate_blank = await self.client.post(
            "/api/forms/validate",
            json={"kind": "org_upsert", "values": self._form_values(cost_center="   ")},
        )
        self.assertEqual(validate_blank.status_code, 200, validate_blank.text)
        self.assertTrue(validate_blank.json()["ok"])

        # 页面线：仅空白原值带入 org.upsert（不 trim 成空串、不省略），网关预览按既有文案拒绝
        blank_values = self._form_values(cost_center="   ", contact_name=CONTACT_NAME, contact_email=CONTACT_EMAIL)
        blank_op = self._page_op_from_values(blank_values)
        self.assertEqual(blank_op.get("cost_center"), "   ", "仅空白不得被 trim 成空串或省略")
        rejected = await self.client.post(
            "/api/change/plan",
            json={"ops": [blank_op], "form": {"kind": "org_upsert", "values": blank_values}, "reason": "仅空白成本中心"},
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        body = rejected.json()
        self.assertFalse(body["report"]["ok"])
        self.assertEqual(body["report"]["exit_code"], 2)
        self.assertIn(WHITESPACE_COST_CENTER_ERROR, "；".join(body["report"]["errors"]))
        self.assertIsNone(body.get("change_token"), "预览被拒不得签发确认令牌")
        self.assertEqual(main._plans, {})
        self.assertEqual(len(self.admin_calls), 1)
        self.assertTrue(self.admin_calls[0]["plan_only"])
        self.assertEqual(self.admin_calls[0]["doc"]["ops"][0]["cost_center"], "   ")
        self.assertEqual(self._org_row("org-fin"), before, "仅空白预览被拒零变化")
        self.assertEqual(self._audit_rows(), audit_before)

        # 直接调用变更计划显式提交空串仍由网关拒绝（界面留空才省略字段）
        explicit_empty = self._page_op_from_values(
            self._form_values(cost_center="", contact_name=CONTACT_NAME, contact_email=CONTACT_EMAIL)
        )
        explicit_empty["cost_center"] = ""
        empty_rejected = await self.client.post(
            "/api/change/plan",
            json={"ops": [explicit_empty], "reason": "显式空串"},
        )
        self.assertEqual(empty_rejected.status_code, 200, empty_rejected.text)
        empty_body = empty_rejected.json()
        self.assertFalse(empty_body["report"]["ok"])
        self.assertEqual(empty_body["report"]["exit_code"], 2)
        self.assertIn(WHITESPACE_COST_CENTER_ERROR, "；".join(empty_body["report"]["errors"]))
        self.assertIsNone(empty_body.get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(len(self.admin_calls), 2)
        self.assertTrue(self.admin_calls[-1]["plan_only"])
        self.assertEqual(self.admin_calls[-1]["doc"]["ops"][0]["cost_center"], "")
        self.assertEqual(self._org_row("org-fin"), before, "显式空串预览被拒零变化")

        bogus = await self.client.post("/api/change/apply", json={"change_token": "not-a-token-92"})
        self.assertEqual(bogus.status_code, 422)
        self.assertEqual(len(self.admin_calls), 2, "被拒场景不得进入网关应用")

    async def test_ac1_page_cost_center_overlong_and_control_chars_rejected_by_form_validation(self):
        self._setup_keys(
            rows=[
                {
                    "id": "org-fin", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": "财务部（测试）", "cost_center": "CC-1001",
                    "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL, "models": None,
                },
            ],
        )
        before = self._org_row("org-fin")
        cases = [
            ("C" * 65, "最长 64 个字"),
            ("CC-1\u0007X", "不能包含控制字符"),
        ]
        for value, expected_message in cases:
            with self.subTest(value=value):
                values = self._form_values(cost_center=value, contact_name=CONTACT_NAME, contact_email=CONTACT_EMAIL)
                for path, payload in (
                    ("/api/forms/validate", {"kind": "org_upsert", "values": values}),
                    ("/api/change/plan", {
                        "ops": [self._page_op_from_values(values)],
                        "form": {"kind": "org_upsert", "values": values},
                        "reason": "非法成本中心",
                    }),
                ):
                    response = await self.client.post(path, json=payload)
                    self.assertEqual(response.status_code, 422, f"{path}: {response.text}")
                    body = response.json()
                    self.assertEqual(body.get("error"), "form_validation_failed")
                    errors = {item.get("field"): item.get("message") for item in body.get("errors", [])}
                    self.assertIn("cost_center", errors, body)
                    self.assertIn(expected_message, errors["cost_center"])
                # 直接提交 op（未声明 form）同样被表单校验按字段拒绝
                direct = await self.client.post(
                    "/api/change/plan",
                    json={"ops": [{**self._page_op_from_values(values)}]},
                )
                self.assertEqual(direct.status_code, 422, direct.text)
                self.assertEqual(direct.json().get("error"), "form_validation_failed")
                self.assertIn("cost_center", {item.get("field") for item in direct.json().get("errors", [])})

        # 边界：合法 64 字通过表单校验，进入预览（只校验形状，不落库）
        boundary = "C" * 64
        ok_validate = await self.client.post(
            "/api/forms/validate",
            json={"kind": "org_upsert", "values": self._form_values(cost_center=boundary)},
        )
        self.assertEqual(ok_validate.status_code, 200, ok_validate.text)
        self.assertTrue(ok_validate.json()["ok"])
        self.assertEqual(self.admin_calls, [], "非法输入不得进入网关预览")
        self.assertEqual(main._plans, {})
        self.assertEqual(self._org_row("org-fin"), before, "非法输入零变化")

    # ── AC-2 对话线查看与设置成本中心 ──────────────────────────────────────

    async def test_ac2_chat_list_and_propose_cost_center_same_semantics_as_page(self):
        self._setup_keys(
            rows=[
                {
                    "id": "org-a", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": "研发部（测试）", "cost_center": "CC-1001",
                    "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL,
                    "models": json.dumps(["m-alpha"]),
                },
                {
                    "id": "org-b", "tenant_id": "t1", "kind": "external", "enabled": True,
                    "name": "合作方（测试）", "cost_center": None,
                    "contact_name": None, "contact_email": None, "models": None,
                },
            ],
        )
        before = {"org-a": self._org_row("org-a"), "org-b": self._org_row("org-b")}
        page = await self.client.get("/api/organizations")
        self.assertEqual(page.status_code, 200, page.text)
        page_rows = {row["id"]: row for row in page.json()["organizations"]}
        self.assertEqual(page_rows["org-a"]["cost_center"], "CC-1001")
        self.assertIn("cost_center", page_rows["org-b"])
        self.assertFalse(page_rows["org-b"]["cost_center"])

        listed = chat_tools.dispatch("list_organizations", {}, role="platform_admin", ctx=self.ctx)
        self.assertTrue(listed.get("ok"), listed)
        chat_rows = {row["id"]: row for row in listed["organizations"]}
        self.assertEqual(chat_rows["org-a"]["cost_center"], "CC-1001")
        self.assertFalse(chat_rows["org-b"]["cost_center"])
        for key in ("id", "kind", "enabled", "name", "cost_center"):
            self.assertEqual(chat_rows["org-a"].get(key), page_rows["org-a"].get(key), key)
        self.assertNotIn("contact_name", chat_rows["org-a"])

        proposed_a = chat_write.propose("org_upsert", {"id": "org-a"})
        self.assertTrue(proposed_a.get("ok"), proposed_a)
        self.assertEqual(proposed_a["prefill"]["cost_center"], "CC-1001")
        self.assertEqual(proposed_a["prefill"]["name"], "研发部（测试）")
        # #140 起对话组织表单开放模型上限字段并在隐藏默认值带出 models_supported（按列探测）
        self.assertEqual(proposed_a["prefill"].get("models"), "m-alpha", "#140 对话组织表单预填模型上限")
        self.assertEqual(
            proposed_a["defaults"],
            {"contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL, "models_supported": "1"},
        )
        fields = [field["name"] for field in proposed_a["form"]["fields"]]
        self.assertIn("cost_center", fields, "对话组织表单保留可选成本中心字段")
        self.assertIn("models", fields, "对话组织表单应有可用模型上限字段")
        for forbidden in ("contact_name", "contact_email"):
            self.assertNotIn(forbidden, fields)

        proposed_b = chat_write.propose("org_upsert", {"id": "org-b"})
        self.assertTrue(proposed_b.get("ok"), proposed_b)
        self.assertEqual(proposed_b["prefill"]["cost_center"], "", "有列未填回填空串")
        self.assertEqual(proposed_b["defaults"], {"models_supported": "1"})

        proposed_new = chat_write.propose("org_upsert", {"id": "org-new"})
        self.assertTrue(proposed_new.get("ok"), proposed_new)
        self.assertEqual(proposed_new["prefill"]["cost_center"], "", "有列的新建组织保持现状返回空串")
        self.assertEqual(proposed_new["defaults"], {"models_supported": "1"})
        self.assertEqual([field["name"] for field in proposed_new["form"]["fields"]], fields)
        for key in ("org-a", "org-b"):
            self.assertEqual(self._org_row(key), before[key], "查询与预填不得改库")

    async def test_ac2_chat_cost_center_set_modify_clear_consistent_with_page_detail_and_audit(self):
        self._setup_keys(
            rows=[
                {
                    "id": "org-a", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": "研发部（测试）", "cost_center": "CC-1001",
                    "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL,
                    "models": json.dumps(["m-alpha"]),
                },
                {
                    "id": "org-b", "tenant_id": "t1", "kind": "external", "enabled": True,
                    "name": "合作方（测试）", "cost_center": None,
                    "contact_name": OTHER_CONTACT_NAME, "contact_email": OTHER_CONTACT_EMAIL, "models": None,
                },
            ],
        )

        # 对话设置：对未设置组织填写成本中心；联系人按默认值带回，不传模型上限
        proposed_b = chat_write.propose("org_upsert", {"id": "org-b"})
        self.assertTrue(proposed_b.get("ok"), proposed_b)
        values_b = {
            "id": "org-b", "kind": "external", "enabled": "true",
            "name": proposed_b["prefill"]["name"], "cost_center": "CC-3003",
        }
        op_b = self._chat_op(values_b, proposed_b["defaults"])
        self.assertEqual(op_b.get("cost_center"), "CC-3003")
        self.assertEqual(op_b.get("contact_name"), OTHER_CONTACT_NAME)
        self.assertEqual(op_b.get("contact_email"), OTHER_CONTACT_EMAIL)
        self.assertNotIn("models", op_b)
        await self._plan_and_apply(op_b, form={"kind": "org_upsert", "values": values_b}, reason="对话设置成本中心")
        self.assertEqual(self._org_row("org-b")["cost_center"], "CC-3003")
        self.assertEqual(self._org_row("org-b")["contact_name"], OTHER_CONTACT_NAME)

        page_rows = {row["id"]: row for row in (await self.client.get("/api/organizations")).json()["organizations"]}
        self.assertEqual(page_rows["org-b"]["cost_center"], "CC-3003")
        detail_b = await self.client.get("/api/organizations/org-b")
        self.assertEqual(detail_b.json()["organization"]["cost_center"], "CC-3003")
        chat_rows = {row["id"]: row for row in chat_tools.dispatch("list_organizations", {}, role="platform_admin", ctx=self.ctx)["organizations"]}
        self.assertEqual(chat_rows["org-b"]["cost_center"], "CC-3003")

        # 对话修改：先取消预览零变化，再正式预览应用；窗口与页面/详情一致
        proposed_a = chat_write.propose("org_upsert", {"id": "org-a"})
        self.assertTrue(proposed_a.get("ok"), proposed_a)
        modify_values = {
            "id": "org-a", "kind": "internal", "enabled": "true",
            "name": proposed_a["prefill"]["name"], "cost_center": "CC-9009",
        }
        modify_op = self._chat_op(modify_values, proposed_a["defaults"])
        before_modify = self._org_row("org-a")
        preview = await self.client.post(
            "/api/change/plan",
            json={"ops": [modify_op], "form": {"kind": "org_upsert", "values": modify_values}, "reason": "对话修改"},
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertTrue(preview.json()["report"]["ok"], preview.text)
        token = preview.json()["change_token"]
        main._plans.pop(token, None)
        cancelled = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(cancelled.status_code, 422)
        self.assertEqual(self._org_row("org-a"), before_modify, "对话取消预览零变化")
        main._plans.pop(token, None)
        await self._plan_and_apply(modify_op, form={"kind": "org_upsert", "values": modify_values}, reason="对话修改")
        after_modify = self._org_row("org-a")
        self.assertEqual(after_modify["cost_center"], "CC-9009")
        self.assertEqual(after_modify["contact_name"], CONTACT_NAME, "对话修改不得误清联系人")
        self.assertEqual(after_modify["contact_email"], CONTACT_EMAIL)
        self.assertEqual(after_modify["models"], before_modify["models"], "对话不传 models，模型上限保持原值")
        self.assertEqual(after_modify["name"], before_modify["name"])
        self.assertEqual(after_modify["kind"], before_modify["kind"])
        self.assertEqual(after_modify["tenant_id"], before_modify["tenant_id"])
        page_after_modify = {
            row["id"]: row for row in (await self.client.get("/api/organizations")).json()["organizations"]
        }
        self.assertEqual(page_after_modify["org-a"]["cost_center"], "CC-9009")
        detail_a = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail_a.json()["organization"]["cost_center"], "CC-9009")
        chat_after_modify = {
            row["id"]: row for row in chat_tools.dispatch("list_organizations", {}, role="platform_admin", ctx=self.ctx)["organizations"]
        }
        self.assertEqual(chat_after_modify["org-a"]["cost_center"], "CC-9009")

        # 对话清空：留空省略 cost_center 字段，联系人原样带回，models 不传仍保留
        proposed_clear = chat_write.propose("org_upsert", {"id": "org-a"})
        clear_values = {
            "id": "org-a", "kind": "internal", "enabled": "true",
            "name": proposed_clear["prefill"]["name"], "cost_center": "",
        }
        clear_op = self._chat_op(clear_values, proposed_clear["defaults"])
        self.assertNotIn("cost_center", clear_op, "对话留空清空应省略 cost_center 字段")
        await self._plan_and_apply(clear_op, form={"kind": "org_upsert", "values": clear_values}, reason="对话清空")
        after_clear = self._org_row("org-a")
        self.assertIsNone(after_clear["cost_center"])
        self.assertEqual(after_clear["contact_name"], CONTACT_NAME)
        self.assertEqual(after_clear["contact_email"], CONTACT_EMAIL)
        self.assertEqual(after_clear["models"], before_modify["models"])
        page_after_clear = {
            row["id"]: row for row in (await self.client.get("/api/organizations")).json()["organizations"]
        }
        self.assertIsNone(page_after_clear["org-a"]["cost_center"])
        detail_clear = await self.client.get("/api/organizations/org-a")
        self.assertIsNone(detail_clear.json()["organization"]["cost_center"])
        chat_after_clear = {
            row["id"]: row for row in chat_tools.dispatch("list_organizations", {}, role="platform_admin", ctx=self.ctx)["organizations"]
        }
        self.assertFalse(chat_after_clear["org-a"]["cost_center"])

        # 同一变更记录：改前改后含成本中心，无敏感字段
        audit = await self.client.get("/api/changes?category=permission&limit=200")
        self.assertEqual(audit.status_code, 200, audit.text)
        audit_body = audit.json()
        self._assert_no_sensitive_keys(audit_body, "对话审计响应")
        org_a_rows = [
            row for row in audit_body["changes"]
            if any(op.get("op") == "org.upsert" and op.get("id") == "org-a" for op in row.get("ops", []))
        ]
        diffs = [row["changes"][0]["diff"].get("cost_center") for row in org_a_rows if row.get("changes")]
        self.assertIn(["CC-1001", "CC-9009"], diffs)
        self.assertIn(["CC-9009", None], diffs)
        self.assertEqual(self.gateway_reload.await_count, 0)

    async def test_ac2_chat_invalid_cost_center_and_whitespace_preview_rejected_zero_change(self):
        self._setup_keys(
            rows=[
                {
                    "id": "org-a", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": "研发部（测试）", "cost_center": "CC-1001",
                    "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL, "models": None,
                },
            ],
        )
        before = self._org_row("org-a")
        proposed = chat_write.propose("org_upsert", {"id": "org-a"})
        self.assertTrue(proposed.get("ok"), proposed)
        base_values = {
            "id": "org-a", "kind": "internal", "enabled": "true",
            "name": proposed["prefill"]["name"], "cost_center": "CC-1001",
        }
        for bad, expected_message in (("C" * 65, "最长 64 个字"), ("CC-1\u0007X", "不能包含控制字符")):
            with self.subTest(value=bad):
                values = {**base_values, "cost_center": bad}
                response = await self.client.post("/api/forms/validate", json={"kind": "org_upsert", "values": values})
                self.assertEqual(response.status_code, 422, response.text)
                errors = {item.get("field"): item.get("message") for item in response.json().get("errors", [])}
                self.assertIn(expected_message, errors.get("cost_center", ""))
        # 对话表单校验对仅空白放行；拼装原样带入，网关预览按既有文案拒绝
        blank_values = {**base_values, "cost_center": "   "}
        validate_blank = await self.client.post("/api/forms/validate", json={"kind": "org_upsert", "values": blank_values})
        self.assertEqual(validate_blank.status_code, 200, validate_blank.text)
        self.assertTrue(validate_blank.json()["ok"])
        blank_op = self._chat_op(blank_values, proposed["defaults"])
        self.assertEqual(blank_op.get("cost_center"), "   ")
        rejected = await self.client.post(
            "/api/change/plan",
            json={"ops": [blank_op], "form": {"kind": "org_upsert", "values": blank_values}, "reason": "空白成本中心"},
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        body = rejected.json()
        self.assertFalse(body["report"]["ok"])
        self.assertIn(WHITESPACE_COST_CENTER_ERROR, "；".join(body["report"]["errors"]))
        self.assertIsNone(body.get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(self._org_row("org-a"), before)
        self.assertEqual([call["plan_only"] for call in self.admin_calls], [True])

    # ── AC-3 旧库缺列降级与启停保留 ────────────────────────────────────────

    async def test_ac3_old_db_missing_cost_center_column_reads_hide_key(self):
        self._setup_keys(
            with_cost_center=False,
            rows=[
                {
                    "id": "org-old", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": OLD_NAME, "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL,
                    "models": json.dumps(["m-alpha"]),
                },
            ],
        )
        page = await self.client.get("/api/organizations")
        self.assertEqual(page.status_code, 200, page.text)
        page_row = {row["id"]: row for row in page.json()["organizations"]}["org-old"]
        self.assertNotIn("cost_center", page_row, "旧库缺列时列表接口不得带 cost_center 键")
        self.assertEqual(page_row["name"], OLD_NAME)
        self.assertEqual(page_row["contact_name"], CONTACT_NAME)
        self.assertEqual(page_row["models"], ["m-alpha"])

        detail = await self.client.get("/api/organizations/org-old")
        self.assertEqual(detail.status_code, 200, detail.text)
        organization = detail.json()["organization"]
        self.assertNotIn("cost_center", organization, "旧库缺列时详情不得带 cost_center 键")
        self.assertEqual(organization["name"], OLD_NAME)
        self.assertEqual(organization["contact_name"], CONTACT_NAME)

        listed = chat_tools.dispatch("list_organizations", {}, role="platform_admin", ctx=self.ctx)
        self.assertTrue(listed.get("ok"), listed)
        chat_row = {row["id"]: row for row in listed["organizations"]}["org-old"]
        self.assertNotIn("cost_center", chat_row, "旧库缺列时对话查询不得带 cost_center 键")

    async def test_ac3_old_db_chat_prefill_omits_cost_center_key_existing_and_new(self):
        self._setup_keys(
            with_cost_center=False,
            rows=[
                {
                    "id": "org-old", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": OLD_NAME, "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL,
                    "models": json.dumps(["m-alpha"]),
                },
            ],
        )
        # 已有组织预填：缺列不返回 cost_center 键
        values, err = cp.prefill_org_upsert({"id": "org-old"})
        self.assertIsNone(err)
        self.assertNotIn("cost_center", values, "旧库缺列时已有组织预填不得补 cost_center 空串")
        self.assertEqual(values.get("name"), OLD_NAME)
        proposed_old = chat_write.propose("org_upsert", {"id": "org-old"})
        self.assertTrue(proposed_old.get("ok"), proposed_old)
        self.assertNotIn("cost_center", proposed_old["prefill"], "propose 旧库已有组织不返回 cost_center 键")
        fields = [field["name"] for field in proposed_old["form"]["fields"]]
        self.assertIn("cost_center", fields, "对话表单字段清单不变（核心字段 + #140 模型上限）")
        self.assertIn("models", fields, "#140 起缺 cost_center 列的库仍有 models 列，表单含模型上限字段")
        for forbidden in ("contact_name", "contact_email"):
            self.assertNotIn(forbidden, fields)
        self.assertEqual(proposed_old["prefill"].get("models"), "m-alpha")
        self.assertEqual(
            proposed_old["defaults"],
            {"contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL, "models_supported": "1"},
        )

        # 新建组织预填：同样先探测列，不再伪造空串
        new_values, new_err = cp.prefill_org_upsert({"id": "org-new"})
        self.assertIsNone(new_err)
        self.assertNotIn("cost_center", new_values, "旧库缺列时新建组织预填不得伪造 cost_center 空串")
        proposed_new = chat_write.propose("org_upsert", {"id": "org-new"})
        self.assertTrue(proposed_new.get("ok"), proposed_new)
        self.assertNotIn("cost_center", proposed_new["prefill"])
        self.assertEqual([field["name"] for field in proposed_new["form"]["fields"]], fields)
        self.assertEqual(proposed_new["defaults"], {"models_supported": "1"})

    async def test_ac3_old_db_plain_save_succeeds_with_audit_and_cost_center_value_rejected_with_migration_hint(self):
        self._setup_keys(
            with_cost_center=False,
            rows=[
                {
                    "id": "org-old", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": OLD_NAME, "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL,
                    "models": json.dumps(["m-alpha"]),
                },
            ],
        )
        before = self._org_row("org-old")
        audit_before = self._audit_rows()

        # 只提交其他组织字段（不带成本中心）：照常成功并入审计
        plain_values = self._form_values(
            id="org-old", name="老组织·改名（测试）", contact_name=CONTACT_NAME, contact_email=CONTACT_EMAIL,
        )
        plain_values.pop("cost_center", None)
        plain_op = self._page_op_from_values(plain_values)
        self.assertNotIn("cost_center", plain_op)
        await self._plan_and_apply(plain_op, form={"kind": "org_upsert", "values": plain_values}, reason="旧库改名")
        after_plain = self._org_row("org-old")
        self.assertEqual(after_plain["name"], "老组织·改名（测试）")
        self.assertEqual(after_plain["contact_name"], CONTACT_NAME)
        self.assertEqual(after_plain["models"], before["models"])
        self.assertNotIn("cost_center", after_plain)
        self.assertEqual(len(self._audit_rows()), len(audit_before) + 1)

        # 带成本中心值：网关预览拒绝并提示缺列/迁移，零落库、无令牌
        audit_after_plain = self._audit_rows()
        cc_values = self._form_values(
            id="org-old", name="老组织·改名（测试）", cost_center="CC-2",
            contact_name=CONTACT_NAME, contact_email=CONTACT_EMAIL,
        )
        cc_op = self._page_op_from_values(cc_values)
        self.assertEqual(cc_op.get("cost_center"), "CC-2")
        rejected = await self.client.post(
            "/api/change/plan",
            json={"ops": [cc_op], "form": {"kind": "org_upsert", "values": cc_values}, "reason": "旧库成本中心"},
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        body = rejected.json()
        self.assertFalse(body["report"]["ok"])
        self.assertEqual(body["report"]["exit_code"], 2)
        errors = "；".join(body["report"]["errors"])
        self.assertIn("organizations.cost_center", errors)
        self.assertIn("admin migrate --keys", errors)
        self.assertIn("成本中心", errors)
        self.assertIsNone(body.get("change_token"), "旧库缺列被拒不得签发令牌")
        self.assertEqual(main._plans, {})
        self.assertTrue(self.admin_calls[-1]["plan_only"])
        self.assertEqual(self.admin_calls[-1]["doc"]["ops"][0]["cost_center"], "CC-2")
        self.assertEqual(self._org_row("org-old"), after_plain, "旧库缺列预览被拒零变化")
        self.assertEqual(self._audit_rows(), audit_after_plain, "旧库缺列预览被拒不写审计")
        bogus = await self.client.post("/api/change/apply", json={"change_token": "not-a-token-92"})
        self.assertEqual(bogus.status_code, 422)

    async def test_ac3_normal_db_disable_then_enable_preserves_cost_center_name_contact_models(self):
        self._setup_keys(
            rows=[
                {
                    "id": "org-keep", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": "保留字段（测试）", "cost_center": "CC-KEEP",
                    "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL,
                    "models": json.dumps(["m-alpha", "m-beta"]),
                },
            ],
        )
        before = self._org_row("org-keep")
        disable_body = await self._plan_and_apply(
            {"op": "org.disable", "id": "org-keep"}, reason="停用组织"
        )
        self.assertEqual(disable_body["report"]["changes"][0]["op"], "org.disable")
        after_disable = self._org_row("org-keep")
        self.assertEqual(after_disable["enabled"], 0)
        self.assertEqual(
            self._org_snapshot_without(after_disable, "enabled"),
            self._org_snapshot_without(before, "enabled"),
            "停用不得清空成本中心、展示名、联系人或模型上限",
        )
        # 启用：页面启用 op 带回类型、展示名、成本中心与联系人，不传 models（网关保留）
        enable_op = {
            "op": "org.upsert", "id": "org-keep", "kind": "internal", "enabled": True,
            "name": after_disable["name"], "cost_center": after_disable["cost_center"],
            "contact_name": after_disable["contact_name"], "contact_email": after_disable["contact_email"],
        }
        self.assertNotIn("models", enable_op)
        enable_body = await self._plan_and_apply(
            enable_op,
            form={"kind": "org_upsert", "values": {
                "id": "org-keep", "kind": "internal", "enabled": "true",
                "name": after_disable["name"], "cost_center": after_disable["cost_center"],
                "contact_name": after_disable["contact_name"], "contact_email": after_disable["contact_email"],
            }},
            reason="启用组织",
        )
        self.assertEqual(enable_body["report"]["changes"][0]["after"]["cost_center"], "CC-KEEP")
        after_enable = self._org_row("org-keep")
        self.assertEqual(after_enable, before, "停用再启用后成本中心、展示名、联系人与模型上限保持原值")

    # ── AC-4 权限、范围与费用口径 ──────────────────────────────────────────

    async def test_ac4_roles_read_cost_center_and_no_write_form_or_direct_submit_zero_change(self):
        self._setup_keys(
            rows=[
                {
                    "id": "org-a", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": "研发部（测试）", "cost_center": "CC-A",
                    "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL, "models": None,
                },
                {
                    "id": "org-b", "tenant_id": "t1", "kind": "external", "enabled": True,
                    "name": "合作方（测试）", "cost_center": None,
                    "contact_name": None, "contact_email": None, "models": None,
                },
            ],
        )
        before = {"org-a": self._org_row("org-a"), "org-b": self._org_row("org-b")}
        # 平台超管：可读可写；先签一份合法的计划令牌，用于验证无写角色应用被拒且不消费令牌
        form_spec = await self.client.get("/api/forms/org_upsert")
        self.assertEqual(form_spec.status_code, 200, form_spec.text)
        self.assertIn("cost_center", [field["name"] for field in form_spec.json()["fields"]])
        self.assertIn("propose_org_upsert", [t for t in (await self.client.get("/api/chat/info")).json()["tools"]])
        seeded = await self.client.post(
            "/api/change/plan",
            json={"ops": [self._page_op_from_values(self._form_values(id="org-a", cost_center="CC-SEED"))],
                  "reason": "种子计划"},
        )
        self.assertEqual(seeded.status_code, 200, seeded.text)
        token = seeded.json().get("change_token")
        self.assertTrue(token)
        self.assertEqual(len(self.admin_calls), 1)

        for role in READ_COST_CENTER_ROLES:
            with self.subTest(role=role):
                self.role = role
                page = await self.client.get("/api/organizations")
                self.assertEqual(page.status_code, 200, page.text)
                rows = {row["id"]: row for row in page.json()["organizations"]}
                self.assertEqual(rows["org-a"]["cost_center"], "CC-A")
                self.assertIn("cost_center", rows["org-b"])
                detail = await self.client.get("/api/organizations/org-a")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["organization"]["cost_center"], "CC-A")
                chat_info = await self.client.get("/api/chat/info")
                self.assertEqual(chat_info.status_code, 200, chat_info.text)
                tools = chat_info.json()["tools"]
                self.assertIn("list_organizations", tools, "只读角色可查询组织列表")
                self.assertNotIn("propose_org_upsert", tools, "无写权限对话无组织写表单/工具")
                self.assertNotIn("propose_org_disable", tools)
                # 无写权限：看不到写表单规格、表单校验被拒、直接计划/应用 403 且零变化
                spec = await self.client.get("/api/forms/org_upsert")
                self.assertEqual(spec.status_code, 403, spec.text)
                self.assertEqual(spec.json().get("action"), "identity.write")
                validate = await self.client.post(
                    "/api/forms/validate",
                    json={"kind": "org_upsert", "values": self._form_values(cost_center="CC-BLOCK")},
                )
                self.assertEqual(validate.status_code, 403, validate.text)
                self.assertEqual(validate.json().get("action"), "identity.write")
                denied = await self.client.post(
                    "/api/change/plan",
                    json={"ops": [self._page_op_from_values(self._form_values(cost_center="CC-BLOCK"))]},
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("action"), "identity.write")
                denied_apply = await self.client.post("/api/change/apply", json={"change_token": token})
                self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
                self.assertEqual(denied_apply.json().get("action"), "identity.write")
                self.assertEqual(len(self.admin_calls), 1, "无权限请求不得进入网关")
                self.assertIn(token, main._plans, "被拒的应用不得消费令牌")
                self.assertFalse(main._plans[token]["used"])
                self.assertEqual(self._org_row("org-a"), before["org-a"], "无权限请求零变化")
                self.assertEqual(self._org_row("org-b"), before["org-b"])
                self.assertEqual(perm.tool_action("propose_org_upsert"), "identity.write")
                self.assertFalse(perm.evaluate(role, "identity.write").allowed)

        # 有权限账号用同一令牌仍可应用，证明被拒请求未改动任何状态
        self.role = "platform_admin"
        final = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(final.status_code, 200, final.text)
        self.assertEqual(len(self.admin_calls), 2)
        self.assertEqual(self._org_row("org-a")["cost_center"], "CC-SEED")
        self._assert_no_sensitive_keys(self._audit_rows(), "权限用例审计")

    async def test_ac4_bound_org_roles_see_only_bound_org_and_have_no_chat_entry(self):
        self._setup_keys(
            rows=[
                {
                    "id": "org-a", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": "绑定组织（测试）", "cost_center": "CC-BOUND-A",
                    "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL, "models": None,
                },
                {
                    "id": "org-b", "tenant_id": "t1", "kind": "external", "enabled": True,
                    "name": "其他组织（测试）", "cost_center": "CC-BOUND-B",
                    "contact_name": OTHER_CONTACT_NAME, "contact_email": OTHER_CONTACT_EMAIL, "models": None,
                },
            ],
        )
        self._add_membership("acc-92", "org-a", "org_admin")
        before = {"org-a": self._org_row("org-a"), "org-b": self._org_row("org-b")}
        seeded = await self.client.post(
            "/api/change/plan",
            json={"ops": [self._page_op_from_values(self._form_values(id="org-a", cost_center="CC-BOUND-NEW"))],
                  "reason": "种子计划"},
        )
        self.assertEqual(seeded.status_code, 200, seeded.text)
        token = seeded.json()["change_token"]
        self.assertTrue(token)
        for role in BOUND_ROLES:
            with self.subTest(role=role):
                self.role = role
                page = await self.client.get("/api/organizations")
                self.assertEqual(page.status_code, 200, page.text)
                rows = page.json()["organizations"]
                self.assertEqual([row["id"] for row in rows], ["org-a"], "列表只返回绑定组织")
                self.assertEqual(rows[0]["cost_center"], "CC-BOUND-A")
                detail_a = await self.client.get("/api/organizations/org-a")
                self.assertEqual(detail_a.status_code, 200, detail_a.text)
                self.assertEqual(detail_a.json()["organization"]["cost_center"], "CC-BOUND-A")
                detail_b = await self.client.get("/api/organizations/org-b")
                self.assertEqual(detail_b.status_code, 404, "跨组织详情不可见")
                self.assertEqual(detail_b.json().get("error"), "organization_not_found")
                chat_info = await self.client.get("/api/chat/info")
                self.assertEqual(chat_info.status_code, 403, chat_info.text)
                self.assertEqual(chat_info.json().get("action"), "chat.use")
                self.assertFalse(perm.evaluate(role, "chat.use").allowed)
                spec = await self.client.get("/api/forms/org_upsert")
                self.assertEqual(spec.status_code, 403, spec.text)
                denied = await self.client.post(
                    "/api/change/plan",
                    json={"ops": [self._page_op_from_values(self._form_values(cost_center="CC-BOUND-BLOCK"))]},
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json().get("action"), "identity.write")
                denied_apply = await self.client.post("/api/change/apply", json={"change_token": token})
                self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
                self.assertEqual(denied_apply.json().get("action"), "identity.write")
                self.assertEqual(self._org_row("org-a"), before["org-a"], "绑定角色越权零变化")
                self.assertEqual(self._org_row("org-b"), before["org-b"])
        self.assertEqual(len(self.admin_calls), 1, "绑定角色请求不得进入网关")

    async def test_ac4_cost_center_does_not_change_allocation_or_usage_summary(self):
        self._setup_keys(
            rows=[
                {
                    "id": "org-a", "tenant_id": "t1", "kind": "internal", "enabled": True,
                    "name": "研发部（测试）", "cost_center": "CC-BEFORE",
                    "contact_name": CONTACT_NAME, "contact_email": CONTACT_EMAIL, "models": None,
                },
            ],
        )
        period, event_ts, _period_start_iso = self._seed_fee_tables()
        today = datetime.now(timezone.utc).date().isoformat()
        conn = sqlite3.connect(self.usage)
        conn.execute(
            "INSERT INTO usage_daily (day, org_id, org_kind, project_id, application_id, virtual_key_id, "
            "model, provider, endpoint_id, status_code, calls, failed, rejected, tokens_in, tokens_out, "
            "cached_tokens, not_captured, last_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (today, "org-a", "internal", "p-92", "", "k-92", "m-alpha", "p-a", "e-92", 200,
             3, 0, 0, 1000, 500, 0, 0, today + "T00:00:00Z"),
        )
        conn.commit()
        conn.close()

        async def snapshot():
            summary_resp = await self.client.get("/api/usage/summary?window_days=1")
            self.assertEqual(summary_resp.status_code, 200, summary_resp.text)
            summary = summary_resp.json()
            summary.pop("sampled_at", None)
            allocations = {}
            for group_by in ("org", "project", "model", "key"):
                resp = await self.client.get(f"/api/costs/allocation?period={period}&group_by={group_by}")
                self.assertEqual(resp.status_code, 200, resp.text)
                payload = resp.json()
                payload.pop("sampled_at", None)
                self.assertGreaterEqual(len(payload.get("lines") or []), 1, f"{group_by} 分摊夹具应有分组行")
                allocations[group_by] = payload
            return {"summary": summary, "allocations": allocations}

        before = await snapshot()
        # 设置成本中心（经预览与应用，只改成本中心）
        values = self._form_values(
            id="org-a", name="研发部（测试）", cost_center="CC-AFTER",
            contact_name=CONTACT_NAME, contact_email=CONTACT_EMAIL,
        )
        await self._plan_and_apply(self._page_op_from_values(values), form={"kind": "org_upsert", "values": values})
        self.assertEqual(self._org_row("org-a")["cost_center"], "CC-AFTER")
        self.assertEqual(self._org_row("org-a")["name"], "研发部（测试）")
        self.assertTrue(event_ts.startswith(period), f"{event_ts} 应在账期 {period} 内")
        after = await snapshot()
        self.assertEqual(after, before, "成本中心不参与计价、配额、用量汇总与四维分摊")

        # 分摊维度只认 org / project / model / key，不接受 cost_center
        bad = await self.client.get(f"/api/costs/allocation?period={period}&group_by=cost_center")
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertEqual(bad.json().get("error"), "invalid_group_by")

    def _seed_fee_tables(self) -> tuple[str, str, str]:
        now = datetime.now(timezone.utc)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        prev_month_end = month_start - timedelta(seconds=1)
        period = prev_month_end.strftime("%Y-%m")
        period_start = prev_month_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        period_start_iso = period_start.strftime("%Y-%m-%dT%H:%M:%SZ")
        ts = period_start + timedelta(days=10)
        ts_iso = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
        event_ts = (ts + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = sqlite3.connect(self.admin)
        try:
            conn.execute(
                "INSERT INTO billing_plans (id, version, provider_id, product_line, name, tier, currency, "
                "effective_from, effective_to, price_json, quotas_json, credit_charge_json, rate_limits_json, "
                "overage_json, eligibility_json, note, created_at, change_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "plan-92", 1, "p-a", "line-92", "套餐哨兵-92", "lite", "USD",
                    period_start_iso, None,
                    json.dumps({"cycle": "month", "price_micros": 1000000}),
                    json.dumps({"pools": [{"id": "monthly", "credits": 1000, "window": "month",
                                           "reset": "billing_cycle", "shared": True}]}),
                    json.dumps({"mode": "coefficient", "coefficient": "1"}),
                    json.dumps({"allowed_models": ["m-alpha"]}),
                    json.dumps({"mode": "wait", "wait_for": "month"}),
                    json.dumps({"key_isolation": "shared"}),
                    "套餐哨兵-92", ts_iso, "chg-92",
                ),
            )
            conn.execute(
                "INSERT INTO billing_plan_holdings (id, provider_id, plan_id, plan_version, provider_account_ref, "
                "starts_at, ends_at, paid_amount_micros, currency, auto_renew, status, note, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("hold-92", "p-a", "plan-92", 1, "acct-92", period_start_iso, None, 1000000,
                 "USD", 0, "active", "测试订阅-92", ts_iso, ts_iso),
            )
            conn.execute(
                "INSERT INTO subscription_bindings (holding_id, scope_kind, scope_value, created_at) VALUES (?,?,?,?)",
                ("hold-92", "provider_id", "p-a", ts_iso),
            )
            conn.execute(
                "INSERT INTO billing_periods (period, day_offset_minutes, status, locked_at, locked_by, note, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (period, 0, "open", None, None, "账期-92", ts_iso, ts_iso),
            )
            conn.commit()
        finally:
            conn.close()
        conn = sqlite3.connect(self.usage)
        try:
            conn.execute(
                "INSERT INTO usage_events (request_id, ts, provider, model, endpoint_id, org_id, project_id, "
                "application_id, tool_id, virtual_key_id, subject_id, status_code, tokens_in, tokens_out, "
                "cached_tokens, usage_state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("req-92", event_ts, "p-a", "m-alpha", "e-92", "org-a", "p-92", "", "",
                 "k-92", "sub-92", 200, 1000, 500, 0, "captured"),
            )
            conn.commit()
        finally:
            conn.close()
        return period, event_ts, period_start_iso


if __name__ == "__main__":
    unittest.main()
