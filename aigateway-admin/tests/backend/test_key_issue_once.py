"""议题 #244：签发一把密钥，明文只拿到一次。

测试方案：docs/test/244-签发密钥明文只拿一次.md。
本文件只放测试、测试数据与 Mock，不改实现；覆盖 AC-1 至 AC-3 在管理面的可验证落点：
- AC-1 页面签发链路（字段规格/校验 → 计划预览无明文且三项齐备 → 二次验证 → 应用只回一次顶层明文、
  不重载、列表/详情/审计不含明文与哈希、真实 `_run_admin` 摘出明文并脱敏报告）；
- AC-2 对话线签发（`propose_key_create` 表单字段与预填、同一校验/计划/二次验证/应用链路，
  明文只在 apply 顶层出现一次，对话日志/会话历史/工具结果/审计零残留）；
- AC-3 非法输入与失败关闭（字段校验指名拒绝、主体/组织/到期规则错误回传、预览后主体停用整单拒绝
  并保留 rejected 变更审计、无权限/跨范围拒绝、取消与缺/错二次验证不落库且不产生成功变更审计、
  错误二次验证保留 reauth_failed 认证审计）。

所有到期时间按当前时间相对生成，不硬编码绝对未来/过去日期；临时 SQLite 由 TemporaryDirectory 清理，
不读取 `.local/`、`keys/`，不打印明文。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import server.main as main
from server.auth.store import LoginRateLimiter
from server.chat import logs as chat_logs
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.system import change_flow
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

# 测试哨兵：源码里拆开拼接，避免被密钥扫描当成真实令牌；不是任何环境里的密钥。
SECRET_SENTINEL = "agw-t2-244-" + "ab12" * 16
PASSWORD_SENTINEL = "WrongPassw0rd!244"


def _utc_stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _offset_stamp(value: datetime, hours: int) -> str:
    shifted = value.astimezone(timezone(timedelta(hours=hours)))
    return shifted.strftime("%Y-%m-%dT%H:%M:%S") + shifted.strftime("%z")[:3] + ":" + shifted.strftime("%z")[3:]


def _key_report(doc: dict, *, ok: bool = True, errors: list[str] | None = None, mode: str = "plan") -> dict:
    return {
        "ok": ok,
        "mode": mode,
        "change_id": doc.get("change_id"),
        "replayed": False,
        "exit_code": 0 if ok else 2,
        "changes": [
            {
                "op": "key.create",
                "id": "vk-244",
                "before": None,
                "after": (
                    {
                        "id": "vk-244",
                        "key_prefix": "agw-t2-2440",
                        "user_id": "sub-a",
                        "team_id": "tm-a",
                        "project_id": "p-a",
                        "organization_id": "org-a",
                        "enabled": 1,
                    }
                    if ok
                    else None
                ),
            }
        ],
        "errors": list(errors or []),
        "reload_required": False,
    }


class KeyIssueOnceTests(PortalTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.future = self.now + timedelta(days=30)
        self.past = self.now - timedelta(hours=2)
        self.run_admin_calls: list[tuple[dict, bool]] = []
        self.plan_handler = None
        self.apply_handler = None
        self.reload_mock = mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})

        async def fake_run_admin(doc: dict, plan_only: bool):
            self.run_admin_calls.append((doc, plan_only))
            if plan_only:
                if self.plan_handler is not None:
                    return self.plan_handler(doc)
                return 0, _key_report(doc, mode="plan"), None, None
            if self.apply_handler is not None:
                return self.apply_handler(doc)
            return 0, _key_report(doc, mode="apply"), None, SECRET_SENTINEL

        self.extra_patches = [
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", new=self.reload_mock),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_gateway_sees_expiry", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.extra_patches:
            patcher.start()
            self.patches.append(patcher)
        # 变更审计表（登记库）按网关口径建好，用于核对 rejected / applied 口径。
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS admin_changes (
                change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, source_ip TEXT,
                reason TEXT, result TEXT NOT NULL, ops_json TEXT NOT NULL DEFAULT '[]',
                category TEXT NOT NULL DEFAULT 'config', scope TEXT,
                detail TEXT NOT NULL DEFAULT '', changes_json TEXT NOT NULL DEFAULT '[]'
            );
            """
        )
        conn.commit()
        conn.close()
        # 停用主体与停用组织（名字与状态按身份模型），以及停用用户的成员关系。
        conn = sqlite3.connect(self.keys)
        existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)")}
        for column, ddl in (
            ("default_project_id", "TEXT"),
            ("default_application_id", "TEXT"),
            ("default_tool_id", "TEXT"),
            ("blocked", "INTEGER NOT NULL DEFAULT 0"),
            ("key_alias", "TEXT"),
            ("metadata", "TEXT"),
        ):
            if column not in existing_columns:
                conn.execute(f"ALTER TABLE virtual_keys ADD COLUMN {column} {ddl}")
        conn.executescript(
            """
            INSERT OR IGNORE INTO organizations (id, tenant_id, kind, enabled, name)
                VALUES ('org-off', 't1', 'internal', 0, '停用组织');
            INSERT OR IGNORE INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('sub-off', 't1', 'internal', 'off', 'off', 'off', 0, 'disabled');
            INSERT OR IGNORE INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('sub-off', 'org-a', 'org_member', 1);
            INSERT OR IGNORE INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('sub-b', 'org-off', 'org_member', 1);
            INSERT OR IGNORE INTO team_memberships (team_id, user_id, role, enabled)
                VALUES ('tm-a', 'sub-a', 'admin', 1);
            INSERT OR IGNORE INTO team_memberships (team_id, user_id, role, enabled)
                VALUES ('tm-b', 'sub-b', 'user', 1);
            """
        )
        conn.commit()
        conn.close()

    # ── 工具 ──────────────────────────────────────────────────────────────

    async def _plan(self, ops: list, *, reason: str = "签发测试密钥", form: dict | None = None):
        payload: dict = {"ops": ops, "reason": reason}
        if form is not None:
            payload["form"] = form
        return await self.client.post("/api/change/plan", json=payload)

    async def _reauth(self, change_token: str, password: str):
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": change_token, "password": password}
        )

    async def _apply(self, change_token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof else None
        return await self.client.post(
            "/api/change/apply", json={"change_token": change_token}, headers=headers
        )

    async def _auth_events(self, event: str) -> list[dict]:
        response = await self.client.get("/api/auth/events", params={"event": event, "limit": 200})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["events"]

    def _insert_key(
        self,
        key_id: str,
        *,
        prefix: str = "agw-t2-2440",
        secret: str = SECRET_SENTINEL,
        expires_at: str | None = None,
        created_at: str | None = None,
        note: str = "AC1 签发",
        user_id: str = "sub-a",
        organization_id: str = "org-a",
        team_id: str = "tm-a",
        project_id: str = "p-a",
        enabled: int = 1,
    ) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute(
            """INSERT OR REPLACE INTO virtual_keys
               (id, tenant_id, key_hash, enabled, key_prefix, expires_at, created_at, note, allowed_models,
                user_id, organization_id, team_id, project_id, agent_id, is_service_account)
               VALUES (?, 't1', ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, NULL, 0)""",
            (
                key_id,
                hashlib.sha256(secret.encode("utf-8")).hexdigest(),
                enabled,
                prefix,
                expires_at,
                created_at or _utc_stamp(self.now),
                note,
                user_id,
                organization_id,
                team_id,
                project_id,
            ),
        )
        conn.commit()
        conn.close()

    def _admin_change_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT change_id, result, category, ops_json, changes_json, detail FROM admin_changes ORDER BY rowid"
                ).fetchall()
            ]
        finally:
            conn.close()

    def _insert_admin_change(self, change_id: str, *, result: str, ops: list, changes: list) -> None:
        conn = sqlite3.connect(self.registry)
        conn.execute(
            """INSERT OR REPLACE INTO admin_changes
               (change_id, ts, actor, source_ip, reason, result, ops_json, category, scope, detail, changes_json)
               VALUES (?, ?, ?, '127.0.0.1', '审计', ?, ?, 'key', NULL, '', ?)""",
            (
                change_id,
                _utc_stamp(self.now),
                self.root_id,
                result,
                json.dumps(ops, ensure_ascii=False),
                json.dumps(changes, ensure_ascii=False),
            ),
        )
        conn.commit()
        conn.close()

    @staticmethod
    def _event_detail(item: dict) -> dict:
        raw = item.get("detail")
        if isinstance(raw, dict):
            return raw
        try:
            parsed = json.loads(raw or "{}")
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _uses_keys_store(self, doc: dict) -> bool:
        return any(str(op.get("op", "")).startswith("key.") for op in doc.get("ops", []) if isinstance(op, dict))

    # ── AC-1：页面签发链路与一次性明文 ─────────────────────────────────────

    async def test_ac1_page_key_create_plan_apply_returns_once_and_no_plaintext_leak(self):
        expires_at = _offset_stamp(self.future, 8)
        op = {
            "op": "key.create",
            "user_id": "sub-a",
            "organization_id": "org-a",
            "project_id": "p-a",
            "note": "AC1 页面签发",
            "expires_at": expires_at,
        }
        form = {"kind": "key_create", "values": {k: v for k, v in op.items() if k != "op"}}

        # 1) 预览：计划通过、三项齐备、需要二次验证，且不出现明文
        plan = await self._plan([op], form=form)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertFalse(body["report"]["reload_required"])
        self.assertEqual(body["reauth"], {"required": True, "ops": ["key.create"], "ttl_seconds": main.REAUTH_TTL_SECONDS})
        confirm = body["confirm"]
        self.assertTrue(confirm["confirmable"], confirm)
        self.assertIn("key.create", confirm["what"])
        self.assertIn("vk-244", confirm["what"])
        # #143 契约增量：key.create 确认卡 model_groups 改为最终可用模型交集；各层不限时为「不限制」。
        self.assertIn("不限制", confirm["model_groups"])
        self.assertEqual(confirm["reload"], "不需要重载")
        self.assertTrue(body["change_token"])
        self.assertNotIn("secret", body)
        self.assertNotIn(SECRET_SENTINEL, plan.text)
        self.assertEqual(len(self.run_admin_calls), 1)
        self.assertTrue(self.run_admin_calls[0][1], "预览只调用 plan_only")
        self.assertEqual(self.run_admin_calls[0][0]["ops"][0]["op"], "key.create")
        self.assertEqual(self.reload_mock.await_count, 0)

        token = body["change_token"]
        # 2) 缺二次验证与错误密码：不进入落库、不返回明文、不产生成功变更审计
        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertNotIn(SECRET_SENTINEL, missing.text)
        wrong = await self._reauth(token, PASSWORD_SENTINEL)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self.assertNotIn(PASSWORD_SENTINEL, wrong.text)
        failed_events = await self._auth_events("reauth_failed")
        self.assertTrue(failed_events, "错误二次验证按平台口径保留 reauth_failed 认证审计")
        self.assertTrue(
            any(
                item.get("result") == "failed"
                and self._event_detail(item).get("scope") == main.REAUTH_SCOPE
                for item in failed_events
            ),
            failed_events,
        )
        self.assertNotIn(PASSWORD_SENTINEL, json.dumps(failed_events, ensure_ascii=False))
        self.assertEqual([call for call in self.run_admin_calls if not call[1]], [])
        self.assertEqual(await self._auth_events("write_confirmed"), [])

        # 3) 正确二次验证后应用：明文只在本次响应顶层出现一次，报告脱敏，不重载
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        self.assertNotIn(PASSWORD, issued.text)
        proof = issued.json()["reauth_token"]
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body["exit_code"], 0)
        self.assertEqual(applied_body["secret"], SECRET_SENTINEL)
        self.assertEqual(applied.text.count(SECRET_SENTINEL), 1, "明文在应用响应里恰好出现一次")
        self.assertNotIn("secret", applied_body["report"]["changes"][0])
        self.assertNotIn(SECRET_SENTINEL, json.dumps(applied_body["report"], ensure_ascii=False))
        self.assertFalse(applied_body["reload"]["called"])
        self.assertEqual(applied_body["reload"]["ok"], None)
        self.assertEqual(self.reload_mock.await_count, 0, "签发不需要重载网关")
        self.assertEqual(len([call for call in self.run_admin_calls if not call[1]]), 1)
        confirmed = await self._auth_events("write_confirmed")
        self.assertEqual(len(confirmed), 1, confirmed)
        detail = self._event_detail(confirmed[0])
        self.assertEqual(detail["kind"], "change_plan")
        self.assertEqual(detail["target"], applied_body["change_id"])
        self.assertIn("不需要重载", detail["reload"])
        self.assertNotIn(SECRET_SENTINEL, json.dumps(confirmed, ensure_ascii=False))

        # 4) 同一令牌重放：拒绝且不再调用落库、不再给明文
        replay = await self._apply(token, proof)
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertIn(replay.json()["error"], ("change_token_used", "change_token_invalid"))
        self.assertNotIn(SECRET_SENTINEL, replay.text)
        self.assertEqual(len([call for call in self.run_admin_calls if not call[1]]), 1)

    async def test_ac1_issued_key_list_detail_and_audit_show_fields_without_plaintext(self):
        expires_stored = _utc_stamp(self.future)
        self._insert_key(
            "vk-244-list",
            prefix="agw-t2-2440",
            expires_at=expires_stored,
            created_at=_utc_stamp(self.now),
            note="AC1 列表核对",
        )
        self._insert_admin_change(
            "c_244_audit",
            result="applied",
            ops=[{"op": "key.create", "user_id": "sub-a", "organization_id": "org-a"}],
            changes=[
                {
                    "op": "key.create",
                    "id": "vk-244-list",
                    "before": None,
                    "after": {
                        "id": "vk-244-list",
                        "key_prefix": "agw-t2-2440",
                        "user_id": "sub-a",
                        "organization_id": "org-a",
                        "created_at": _utc_stamp(self.now),
                    },
                }
            ],
        )

        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        rows = {row["id"]: row for row in listed.json()["keys"]}
        row = rows["vk-244-list"]
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["key_prefix"], "agw-t2-2440")
        self.assertEqual(row["user_id"], "sub-a")
        self.assertEqual(row["organization_id"], "org-a")
        self.assertEqual(row["team_id"], "tm-a")
        self.assertEqual(row["project_id"], "p-a")
        self.assertEqual(row["created_at"], _utc_stamp(self.now))
        self.assertEqual(row["expires_at"], expires_stored)
        self.assertNotIn("key_hash", row)
        self.assertNotIn(SECRET_SENTINEL, listed.text)
        self.assertNotIn(hashlib.sha256(SECRET_SENTINEL.encode()).hexdigest(), listed.text)

        detail = await self.client.get("/api/keys/vk-244-list")
        self.assertEqual(detail.status_code, 200, detail.text)
        key = detail.json()["key"]
        self.assertEqual(key["status"], "active")
        self.assertEqual(key["key_prefix"], "agw-t2-2440")
        self.assertEqual(key["note"], "AC1 列表核对")
        self.assertNotIn("key_hash", key)
        self.assertNotIn(SECRET_SENTINEL, detail.text)
        self.assertNotIn(hashlib.sha256(SECRET_SENTINEL.encode()).hexdigest(), detail.text)

        changes = await self.client.get("/api/changes", params={"category": "key"})
        self.assertEqual(changes.status_code, 200, changes.text)
        audit = next(item for item in changes.json()["changes"] if item["change_id"] == "c_244_audit")
        self.assertEqual(audit["ops"][0]["op"], "key.create")
        self.assertEqual(audit["changes"][0]["after"]["key_prefix"], "agw-t2-2440")
        self.assertEqual(audit["result"], "applied")
        self.assertNotIn(SECRET_SENTINEL, changes.text)
        self.assertNotIn("key_hash", changes.text)

    async def test_key_create_secret_extracted_once_and_report_redacted_in_real_run_admin(self):
        stdout = json.dumps(
            {
                "ok": True,
                "mode": "apply",
                "change_id": "c_244_real",
                "replayed": False,
                "exit_code": 0,
                "changes": [
                    {
                        "op": "key.create",
                        "id": "vk-real",
                        "before": None,
                        "after": {
                            "key_prefix": "agw-t2-real",
                            "plaintext": "plain-sentinel-244",
                            "key_hash": "h" * 64,
                            "token": "token-sentinel-244",
                            "authorization": "Bearer auth-sentinel-244",
                            "secret": "inner-sentinel-244",
                        },
                        "secret": SECRET_SENTINEL,
                    }
                ],
                "errors": [],
                "reload_required": False,
            }
        )
        doc = {
            "change_id": "c_244_real",
            "actor": "root",
            "reason": "真实执行层",
            "source_ip": "127.0.0.1",
            "ops": [{"op": "key.create", "user_id": "sub-a", "organization_id": "org-a"}],
        }
        proc = subprocess.CompletedProcess([], 0, stdout, "")
        with mock.patch.object(main, "GATEWAY_BIN", "/bin/gateway"), \
             mock.patch.object(main, "REGISTRY_DB", str(self.registry)), \
             mock.patch.object(main, "KEYS_DB", str(self.keys)), \
             mock.patch("server.system.change_flow.subprocess.run", return_value=proc) as run:
            code, report, detail, secret = await change_flow._run_admin(doc, plan_only=False)
        self.assertEqual(code, 0)
        self.assertFalse(detail)
        self.assertEqual(secret, SECRET_SENTINEL, "真实执行层把明文从改动里摘出，单独交回管理面")
        self.assertNotIn("secret", report["changes"][0])
        for key, sentinel in (
            ("plaintext", "plain-sentinel-244"),
            ("key_hash", "h" * 64),
            ("token", "token-sentinel-244"),
            ("authorization", "Bearer auth-sentinel-244"),
            ("secret", "inner-sentinel-244"),
        ):
            self.assertEqual(report["changes"][0]["after"][key], "[redacted]", key)
            self.assertNotIn(sentinel, json.dumps(report, ensure_ascii=False))
        self.assertNotIn(SECRET_SENTINEL, json.dumps(report, ensure_ascii=False))
        args = run.call_args.args[0]
        self.assertEqual(args[:3], ["/bin/gateway", "admin", "apply"])
        self.assertIn("--keys", args)
        self.assertNotIn("--plan", args)

        # 预览（plan_only）不摘明文，即使报告异常带了 secret 也只做脱敏
        plan_stdout = json.dumps(
            {
                "ok": True,
                "mode": "plan",
                "change_id": "c_244_real_plan",
                "replayed": False,
                "exit_code": 0,
                "changes": [{"op": "key.create", "id": "vk-real", "before": None, "after": {"secret": SECRET_SENTINEL}}],
                "errors": [],
                "reload_required": False,
            }
        )
        plan_proc = subprocess.CompletedProcess([], 0, plan_stdout, "")
        with mock.patch.object(main, "GATEWAY_BIN", "/bin/gateway"), \
             mock.patch.object(main, "REGISTRY_DB", str(self.registry)), \
             mock.patch.object(main, "KEYS_DB", str(self.keys)), \
             mock.patch("server.system.change_flow.subprocess.run", return_value=plan_proc) as run:
            code, report, detail, secret = await change_flow._run_admin(doc, plan_only=True)
        self.assertEqual(code, 0)
        self.assertIsNone(secret, "预览不生成、不摘出明文")
        self.assertEqual(report["changes"][0]["after"]["secret"], "[redacted]")
        self.assertNotIn(SECRET_SENTINEL, json.dumps(report, ensure_ascii=False))
        self.assertIn("--plan", run.call_args.args[0])

    # ── AC-2：对话线签发与零残留 ───────────────────────────────────────────

    async def test_ac2_chat_key_create_form_apply_once_and_no_trace_in_logs_or_tools(self):
        expires_at = _offset_stamp(self.future, 8)
        args = {
            "user_id": "sub-a",
            "organization_id": "org-a",
            "project_id": "p-a",
            "application_id": "app-a",
            "tool_id": "tool-a",
            "note": "AC2 对话签发",
            "expires_at": expires_at,
        }
        proposed = chat_routes.run_tool("propose_key_create", args, role="platform_admin")
        self.assertTrue(proposed.get("ok"), proposed)
        self.assertEqual(proposed.get("op"), "key.create")
        fields = {field["name"]: field for field in proposed["form"]["fields"]}
        for name in (
            "user_id",
            "team_id",
            "organization_id",
            "agent_id",
            "service_account",
            "project_id",
            "application_id",
            "tool_id",
            "note",
            "expires_at",
        ):
            self.assertIn(name, fields, "对话签发密钥表单应覆盖该字段")
        self.assertEqual(fields["user_id"]["value"], "sub-a")
        self.assertEqual(fields["organization_id"]["value"], "org-a")
        self.assertEqual(fields["project_id"]["value"], "p-a")
        self.assertEqual(fields["note"]["value"], "AC2 对话签发")
        self.assertEqual(fields["expires_at"]["value"], expires_at)
        self.assertNotIn(SECRET_SENTINEL, json.dumps(proposed, ensure_ascii=False))

        values = {name: str(field.get("value") or "") for name, field in fields.items()}
        validated = await self.client.post("/api/forms/validate", json={"kind": "key_create", "values": values})
        self.assertEqual(validated.status_code, 200, validated.text)

        # 对话表单产出的计划：同一确认卡三项 + 二次验证，明文只在应用响应顶层出现一次
        op = {k: v for k, v in args.items()}
        op["op"] = "key.create"
        plan = await self._plan([op], reason="对话表单：签发密钥 sub-a", form={"kind": "key_create", "values": values})
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["report"]["ok"], plan_body)
        self.assertTrue(plan_body["reauth"]["required"])
        self.assertTrue(plan_body["confirm"]["confirmable"], plan_body["confirm"])
        self.assertEqual(plan_body["confirm"]["reload"], "不需要重载")
        self.assertNotIn(SECRET_SENTINEL, plan.text)
        token = plan_body["change_token"]
        proof = (await self._reauth(token, PASSWORD)).json()["reauth_token"]
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["secret"], SECRET_SENTINEL)
        self.assertEqual(applied.text.count(SECRET_SENTINEL), 1)
        self.assertNotIn(SECRET_SENTINEL, json.dumps(applied.json()["report"], ensure_ascii=False))
        self.assertEqual(self.reload_mock.await_count, 0)

        # 签发后的密钥在页面列表、详情与对话读工具里一致，且无明文/哈希
        self._insert_key(
            "vk-244-chat",
            prefix="agw-t2-2440",
            expires_at=_utc_stamp(self.future),
            note="AC2 对话签发",
        )
        page_list = await self.client.get("/api/keys")
        self.assertEqual(page_list.status_code, 200, page_list.text)
        page_row = {row["id"]: row for row in page_list.json()["keys"]}["vk-244-chat"]
        self.assertEqual(page_row["status"], "active")
        self.assertEqual(page_row["key_prefix"], "agw-t2-2440")
        detail = await self.client.get("/api/keys/vk-244-chat")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["key"]["status"], "active")
        for text in (page_list.text, detail.text):
            self.assertNotIn(SECRET_SENTINEL, text)
            self.assertNotIn("key_hash", text)

        listed_tool = chat_tools.tool_list_keys({}, self.ctx)
        self.assertTrue(listed_tool.get("ok"), listed_tool)
        tool_row = next(row for row in listed_tool["keys"] if row["id"] == "vk-244-chat")
        self.assertEqual(tool_row["key_prefix"], "agw-t2-2440")
        self.assertEqual(tool_row["status"], "active")
        self.assertNotIn("key_hash", tool_row)
        self.assertNotIn(SECRET_SENTINEL, json.dumps(listed_tool, ensure_ascii=False))

        # 后续对话/会话历史/对话日志即使意外粘到明文，也按既有脱敏规则零留存
        chat_logs.record_turn(
            str(self.admin),
            conversation_id="conv_244",
            account_id=self.root_id,
            role="platform_admin",
            user_message="我把明文 " + SECRET_SENTINEL + " 粘进来了",
            answer="已签发 " + SECRET_SENTINEL,
            tool_calls=[
                {
                    "name": "key_create_result",
                    "args": {"note": SECRET_SENTINEL},
                    "ok": True,
                    "result": {"secret": SECRET_SENTINEL, "key_prefix": "agw-t2-2440"},
                }
            ],
            diagnostics=["plaintext=" + SECRET_SENTINEL],
            model="deepseek-flash",
            status="ok",
        )
        logs = await self.client.get("/api/chat/logs", params={"conversation_id": "conv_244"})
        self.assertEqual(logs.status_code, 200, logs.text)
        self.assertNotIn(SECRET_SENTINEL, logs.text)
        self.assertIn("[已脱敏]", logs.text)
        self.assertTrue(logs.json()["redacted"])
        conn = sqlite3.connect(self.admin)
        try:
            raw_rows = conn.execute("SELECT * FROM chat_turn_logs").fetchall()
        finally:
            conn.close()
        self.assertNotIn(SECRET_SENTINEL, json.dumps(raw_rows, ensure_ascii=False))

        # 审计与变更记录里同样没有明文
        self._insert_admin_change(
            "c_244_chat_audit",
            result="applied",
            ops=[{"op": "key.create", "user_id": "sub-a", "organization_id": "org-a"}],
            changes=[{"op": "key.create", "id": "vk-244-chat", "after": {"key_prefix": "agw-t2-2440"}}],
        )
        changes = await self.client.get("/api/changes", params={"category": "key"})
        self.assertEqual(changes.status_code, 200, changes.text)
        self.assertIn("c_244_chat_audit", changes.text)
        self.assertNotIn(SECRET_SENTINEL, changes.text)
        events = await self._auth_events("write_confirmed")
        self.assertNotIn(SECRET_SENTINEL, json.dumps(events, ensure_ascii=False))

    # ── AC-3：校验与失败关闭、权限/范围、取消与二次验证零变化 ───────────────

    async def test_ac3_invalid_key_inputs_rejected_with_named_reasons_and_valid_expiry_same_instant(self):
        # 1) 字段校验：非法编号、过去到期、无时区到期、超长备注逐字段指名拒绝
        bad_cases = [
            ({"user_id": "Bad ID", "organization_id": "org-a"}, "user_id", "编号 非法"),
            ({"user_id": "sub-a", "organization_id": "Bad Org"}, "organization_id", "编号 非法"),
            ({"user_id": "sub-a", "organization_id": "org-a", "expires_at": _utc_stamp(self.past)}, "expires_at", "必须晚于当前时刻"),
            (
                {"user_id": "sub-a", "organization_id": "org-a", "expires_at": self.future.strftime("%Y-%m-%dT%H:%M:%S")},
                "expires_at",
                "带时区的秒级 RFC 3339",
            ),
            ({"user_id": "sub-a", "organization_id": "org-a", "note": "长" * 257}, "note", "最长 256"),
        ]
        for values, field_name, needle in bad_cases:
            with self.subTest(field=field_name, values=values):
                response = await self.client.post(
                    "/api/forms/validate", json={"kind": "key_create", "values": values}
                )
                self.assertEqual(response.status_code, 422, response.text)
                errors = response.json()["errors"]
                matched = [item for item in errors if item["field"] == field_name]
                self.assertTrue(matched, errors)
                self.assertIn(needle, matched[0]["message"])
                self.assertEqual(self.run_admin_calls, [])
        past_plan = await self._plan(
            [{"op": "key.create", "user_id": "sub-a", "organization_id": "org-a", "expires_at": _utc_stamp(self.past)}],
            form={"kind": "key_create", "values": {"user_id": "sub-a", "organization_id": "org-a", "expires_at": _utc_stamp(self.past)}},
        )
        self.assertEqual(past_plan.status_code, 422, past_plan.text)
        self.assertEqual(past_plan.json()["error"], "form_validation_failed")
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(main._plans, {})

        # 2) 带时区的合法到期时间被接受，并随计划交给执行层
        expires_at = _offset_stamp(self.future, 8)
        valid_form = {"user_id": "sub-a", "organization_id": "org-a", "expires_at": expires_at}
        validated = await self.client.post(
            "/api/forms/validate", json={"kind": "key_create", "values": valid_form}
        )
        self.assertEqual(validated.status_code, 200, validated.text)
        valid_op = {"op": "key.create", **valid_form}
        plan = await self._plan([valid_op], form={"kind": "key_create", "values": valid_form})
        self.assertEqual(plan.status_code, 200, plan.text)
        self.assertTrue(plan.json()["report"]["ok"], plan.text)
        self.assertEqual(self.run_admin_calls[-1][0]["ops"][0]["expires_at"], expires_at)
        # 执行层归一为同一时刻写库后，列表返回的时间解析后仍是同一时刻
        stored = _utc_stamp(self.future)
        self._insert_key("vk-244-tz", expires_at=stored)
        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        row = {item["id"]: item for item in listed.json()["keys"]}["vk-244-tz"]
        requested = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        observed = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
        self.assertEqual(observed, requested, "列表显示的到期时间与签发时是同一时刻")

        # 3) 主体不存在/停用、组织停用、项目与团队不一致、Agent 不存在：预览指名拒绝，
        #    不签发 change_token、不返回明文、不调用落库
        main._plans.clear()
        gateway_cases = [
            (
                {"op": "key.create", "user_id": "sub-nope", "organization_id": "org-a"},
                "用户不存在：sub-nope",
            ),
            (
                {"op": "key.create", "user_id": "sub-off", "organization_id": "org-a"},
                "用户已停用，不能给它签发密钥：sub-off",
            ),
            (
                {"op": "key.create", "user_id": "sub-b", "organization_id": "org-off"},
                "组织已停用，不能签发密钥：org-off",
            ),
            (
                {"op": "key.create", "user_id": "sub-a", "team_id": "tm-a", "project_id": "p-b", "organization_id": "org-a"},
                "项目 p-b 属于团队 tm-b，与密钥团队 tm-a 不一致",
            ),
            (
                {"op": "key.create", "agent_id": "agent-nope", "organization_id": "org-a"},
                "Agent 不存在：agent-nope",
            ),
        ]
        for op, error_text in gateway_cases:
            with self.subTest(error=error_text):
                self.plan_handler = lambda doc, message=error_text: (
                    2,
                    _key_report(doc, ok=False, errors=[message], mode="plan"),
                    None,
                    None,
                )
                response = await self._plan([op], reason="非法签发")
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertFalse(body["report"]["ok"], body)
                self.assertIn(error_text, " ".join(body["report"]["errors"]))
                self.assertIsNone(body["change_token"], "预览被拒不得签发变更令牌")
                self.assertNotIn("secret", body)
                self.assertNotIn(SECRET_SENTINEL, response.text)
                self.assertEqual(main._plans, {})
                self.assertEqual([call for call in self.run_admin_calls if not call[1]], [])
                self.assertEqual(self.reload_mock.await_count, 0)
        self.plan_handler = None

    async def test_ac3_preview_then_subject_disabled_apply_rejected_with_rejected_audit_and_no_key(self):
        op = {"op": "key.create", "user_id": "sub-a", "organization_id": "org-a"}
        plan = await self._plan([op], reason="预览后停用")
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertTrue(token)
        proof = (await self._reauth(token, PASSWORD)).json()["reauth_token"]

        # 预览通过后把主体停用；应用阶段执行层重读重校，整单拒绝并保留 rejected 变更审计
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE users SET enabled=0, status='disabled' WHERE id='sub-a'")
        conn.commit()
        conn.close()

        def reject_after_disable(doc: dict):
            self._insert_admin_change(
                doc["change_id"],
                result="rejected",
                ops=doc["ops"],
                changes=[],
            )
            return (
                2,
                _key_report(doc, ok=False, errors=["用户已停用，不能给它签发密钥：sub-a"], mode="apply"),
                None,
                None,
            )

        self.apply_handler = reject_after_disable
        before_rows = len((await self.client.get("/api/keys")).json()["keys"])
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 422, applied.text)
        body = applied.json()
        self.assertEqual(body["exit_code"], 2)
        self.assertFalse(body["report"]["ok"])
        self.assertIn("用户已停用，不能给它签发密钥：sub-a", " ".join(body["report"]["errors"]))
        self.assertNotIn("secret", body)
        self.assertNotIn(SECRET_SENTINEL, applied.text)
        self.assertEqual(len([call for call in self.run_admin_calls if not call[1]]), 1)
        self.assertEqual(self.reload_mock.await_count, 0)

        after_rows = len((await self.client.get("/api/keys")).json()["keys"])
        self.assertEqual(after_rows, before_rows, "应用阶段被拒不得新增密钥")
        self.assertEqual(await self._auth_events("write_confirmed"), [], "被拒签发不算已应用变更")

        rows = [row for row in self._admin_change_rows() if row["change_id"] == body["change_id"]]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["result"], "rejected")
        self.assertEqual(rows[0]["category"], "key")
        self.assertIn("key.create", rows[0]["ops_json"])
        self.assertEqual(rows[0]["changes_json"], "[]")
        self.assertNotIn(SECRET_SENTINEL, json.dumps(rows, ensure_ascii=False))
        self.assertFalse(any(row["result"] == "applied" for row in rows))

        # 失败应用已核销本次二次验证凭证；重试须重新验证（也仍会被拒），不会偷偷落库
        reused = await self._apply(token, proof)
        self.assertEqual(reused.status_code, 403, reused.text)
        self.assertEqual(reused.json()["error"], "reauth_consumed")
        self.assertNotIn(SECRET_SENTINEL, reused.text)
        self.assertEqual(len([call for call in self.run_admin_calls if not call[1]]), 1)

    async def test_ac3_permission_and_scope_denials_leave_no_key_secret_or_applied_audit(self):
        op_in_scope = {"op": "key.create", "team_id": "tm-a", "service_account": True}
        op_out_scope = {"op": "key.create", "team_id": "tm-b", "service_account": True}
        op_out_org = {"op": "key.create", "user_id": "sub-a", "organization_id": "org-b"}

        # 1) 无密钥写权限的内部只读账号：表单校验、预览与应用入口全部拒绝，且不调用执行层
        reader_id = self.create_internal_account("reader244", "internal_readonly")
        self.use_account(reader_id, "internal")
        for path, payload in (
            ("/api/forms/validate", {"kind": "key_create", "values": {"user_id": "sub-a", "organization_id": "org-a"}}),
            ("/api/change/plan", {"ops": [op_in_scope], "reason": "越权签发"}),
            ("/api/change/plan", {"ops": [op_out_scope], "reason": "越权签发"}),
        ):
            denied = await self.client.post(path, json=payload)
            self.assertEqual(denied.status_code, 403, (path, denied.text))
            self.assertNotIn(SECRET_SENTINEL, denied.text)
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(main._plans, {})

        # 2) 绑定 org-a 的组织管理员：只能签发本组织团队，跨组织被拒且不调用执行层
        org_admin_acc, org_invite = self.store.create_account("orgadmin244", "external", "组织管理员", created_by=self.root_id)
        self.store.accept_invite(org_invite["token"], PASSWORD)
        self.add_membership(org_admin_acc["id"], "org-a", "org_admin")
        self.use_account(org_admin_acc["id"], "external")

        cross_team = await self._plan([op_out_scope], reason="跨组织签发")
        self.assertEqual(cross_team.status_code, 403, cross_team.text)
        self.assertNotIn(SECRET_SENTINEL, cross_team.text)
        cross_org = await self._plan([op_out_org], reason="跨组织签发")
        self.assertEqual(cross_org.status_code, 403, cross_org.text)
        self.assertNotIn(SECRET_SENTINEL, cross_org.text)
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(main._plans, {})

        # 本组织内允许进入预览（仍走二次验证门禁）
        allowed = await self._plan([op_in_scope], reason="本组织签发")
        self.assertEqual(allowed.status_code, 200, allowed.text)
        allowed_body = allowed.json()
        self.assertTrue(allowed_body["report"]["ok"], allowed_body)
        self.assertTrue(allowed_body["reauth"]["required"])
        self.assertTrue(allowed_body["change_token"])
        self.assertNotIn(SECRET_SENTINEL, allowed.text)

        # 3) 平台超管为 org-b 生成的计划，被 org-a 的组织管理员直接 apply：先权限拒绝，不落库、不回明文
        self.use_account(self.root_id, "internal")
        planned_for_b = await self._plan([op_out_scope], reason="平台超管为 org-b 签发")
        self.assertEqual(planned_for_b.status_code, 200, planned_for_b.text)
        token_b = planned_for_b.json()["change_token"]
        self.assertTrue(token_b)
        self.run_admin_calls.clear()
        self.use_account(org_admin_acc["id"], "external")
        denied_apply = await self._apply(token_b)
        self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
        self.assertNotEqual(denied_apply.json().get("error"), "reauth_required", "权限检查先于二次验证")
        self.assertNotIn(SECRET_SENTINEL, denied_apply.text)
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(await self._auth_events("write_confirmed"), [])
        self.assertEqual(await self._auth_events("reauth_failed"), [])
        self.assertIn(token_b, main._plans, "被权限拒绝的计划未被执行")

    async def test_ac3_cancel_missing_and_wrong_reauth_leave_no_key_and_audit_semantics(self):
        self.use_account(self.root_id, "internal")
        op = {"op": "key.create", "user_id": "sub-a", "organization_id": "org-a"}

        # 取消：只预览，不二次验证、不应用 → 零落库、零成功审计、零认证失败审计
        cancelled = await self._plan([op], reason="取消签发")
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        cancel_token = cancelled.json()["change_token"]
        self.assertTrue(cancel_token)
        self.assertEqual([call for call in self.run_admin_calls if not call[1]], [])
        self.assertEqual(await self._auth_events("write_confirmed"), [])
        self.assertEqual(await self._auth_events("reauth_failed"), [])
        self.assertEqual(self.reload_mock.await_count, 0)

        # 缺二次验证：403 reauth_required，不进入落库，不返回明文，不产生成功或认证失败审计
        missing = await self._apply(cancel_token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(missing.json()["ops"], ["key.create"])
        self.assertNotIn(SECRET_SENTINEL, missing.text)
        self.assertEqual([call for call in self.run_admin_calls if not call[1]], [])
        self.assertEqual(await self._auth_events("write_confirmed"), [])
        self.assertEqual(await self._auth_events("reauth_failed"), [])
        self.assertIn(cancel_token, main._plans, "缺二次验证不消耗计划，可重试")

        # 错二次验证：保留 reauth_failed 认证审计，不落库、不返回明文、不算已应用变更
        wrong = await self._reauth(cancel_token, PASSWORD_SENTINEL)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self.assertNotIn(PASSWORD_SENTINEL, wrong.text)
        failed_events = await self._auth_events("reauth_failed")
        self.assertEqual(len(failed_events), 1, failed_events)
        self.assertEqual(failed_events[0]["event"], "reauth_failed")
        self.assertEqual(failed_events[0]["result"], "failed")
        self.assertEqual(self._event_detail(failed_events[0]).get("scope"), main.REAUTH_SCOPE)
        self.assertNotIn(PASSWORD_SENTINEL, json.dumps(failed_events, ensure_ascii=False))
        self.assertEqual(await self._auth_events("write_confirmed"), [])
        self.assertEqual([call for call in self.run_admin_calls if not call[1]], [])
        self.assertEqual(self._admin_change_rows(), [])

        # 正确二次验证后成功：明文只在应用响应顶层出现一次，并写入成功确认审计
        proof = (await self._reauth(cancel_token, PASSWORD)).json()["reauth_token"]
        applied = await self._apply(cancel_token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["secret"], SECRET_SENTINEL)
        self.assertEqual(applied.text.count(SECRET_SENTINEL), 1)
        self.assertEqual(len([call for call in self.run_admin_calls if not call[1]]), 1)
        confirmed = await self._auth_events("write_confirmed")
        self.assertEqual(len(confirmed), 1, confirmed)
        self.assertEqual(self._event_detail(confirmed[0])["kind"], "change_plan")
        self.assertEqual(len(await self._auth_events("reauth_failed")), 1)


if __name__ == "__main__":
    unittest.main()
