"""议题 #99：限制密钥可用模型（管理面校验、预览/应用复核、展示回显与权限）。

测试方案：docs/test/99-限制密钥可用模型.md。本文件只放测试与夹具，不改实现。
覆盖 AC-1（设置/清空与两线一致、审计输入不含敏感信息）、AC-2 的管理面与数据面契约落点、
AC-3（名单形状与数量/重复/通配规则、预览存在性跳过通配、应用前复核整单拒绝、
老库缺列与回显）、AC-4（权限映射与说明文案、绑定范围与无权限拒绝零变化）。

时间与数据说明：临时 SQLite 由 TemporaryDirectory 清理；密钥库只放明显哨兵或已登记的测试数据，
不读取 `.local/`、`keys/`，不打印任何密钥/令牌值；不依赖具体日期或固定端口。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import server.main as main
from server.auth import permissions as perm
from server.auth.store import LoginRateLimiter
from server.chat import routes as chat_routes
from server.chat import write as chat_write
from server.chat.prefills import v12_prefills as v12
from server.system import catalog_governance
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

SENTINEL_TEXT = "agw-sentinel-99-" + "s" * 8
CHANGE_DOC_SHAPE = ("error", "detail", "exit_code")


def _plan_report(doc: dict) -> dict:
    changes = []
    for op in doc.get("ops", []):
        name = str(op.get("op") or "")
        if name == "key.create":
            key_id = str(op.get("id") or "vk_99_new")
            after = {
                "id": key_id,
                "key_prefix": "agw-sentinel-99",
                "user_id": op.get("user_id"),
                "organization_id": op.get("organization_id"),
                "enabled": True,
            }
            if "allowed_models" in op:
                after["allowed_models"] = op.get("allowed_models")
            changes.append({"op": name, "id": key_id, "before": None, "after": after})
        elif name == "key.set_allowed_models":
            key_id = str(op.get("id") or "")
            changes.append(
                {
                    "op": name,
                    "id": key_id,
                    "before": {"id": key_id, "allowed_models": []},
                    "after": {"id": key_id, "allowed_models": op.get("allowed_models") or []},
                }
            )
        else:
            changes.append({"op": name, "id": str(op.get("id") or "x"), "before": None, "after": {}})
    return {
        "ok": True,
        "mode": "plan",
        "change_id": doc.get("change_id"),
        "replayed": False,
        "exit_code": 0,
        "changes": changes,
        "errors": [],
        "reload_required": False,
    }


def _apply_report(doc: dict) -> dict:
    report = _plan_report(doc)
    report["mode"] = "apply"
    report["replayed"] = False
    return report


class KeyAllowedModelsTests(PortalTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.run_admin_calls: list[tuple[dict, bool]] = []
        self.apply_secret: str | None = None
        self.reload_mock = mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})

        async def fake_run_admin(doc: dict, plan_only: bool):
            self.run_admin_calls.append((doc, plan_only))
            if plan_only:
                return 0, _plan_report(doc), None, None
            return 0, _apply_report(doc), None, self.apply_secret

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
        conn.commit()
        conn.close()

    # ── 夹具辅助 ──────────────────────────────────────────────────────────

    async def _plan(self, ops: list, *, form: dict | None = None, reason: str = "设置可用模型"):
        payload: dict = {"ops": ops, "reason": reason}
        if form is not None:
            payload["form"] = form
        return await self.client.post("/api/change/plan", json=payload)

    async def _apply(self, token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof else None
        return await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers=headers
        )

    async def _apply_with_reauth(self, token: str):
        issued = await self.client.post(
            "/api/auth/reauth", json={"change_token": token, "password": PASSWORD}
        )
        self.assertEqual(issued.status_code, 200, issued.text)
        return await self._apply(token, issued.json()["reauth_token"])

    def _org_admin(self, login: str, org_id: str) -> str:
        account, invite = self.store.create_account(login, "external", login, created_by=self.root_id)
        self.assertIsNotNone(account)
        self.store.accept_invite(invite["token"], PASSWORD)
        self.add_membership(account["id"], org_id, "org_admin", 1)
        return account["id"]

    def _allowed_models_col(self, key_id: str):
        conn = sqlite3.connect(self.keys)
        try:
            row = conn.execute(
                "SELECT allowed_models FROM virtual_keys WHERE id=?", (key_id,)
            ).fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def _set_allowed_models_col(self, key_id: str, raw: str | None) -> None:
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE virtual_keys SET allowed_models=? WHERE id=?", (raw, key_id))
        conn.commit()
        conn.close()

    def _registry_exec(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.registry)
        conn.execute(sql, params)
        conn.commit()
        conn.close()

    def _admin_change_count(self) -> int:
        conn = sqlite3.connect(self.registry)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM admin_changes").fetchone()[0])
        finally:
            conn.close()

    def _add_endpoints(self, prefixes: list[str]) -> None:
        conn = sqlite3.connect(self.registry)
        for index, model in enumerate(prefixes):
            conn.execute(
                "INSERT INTO endpoints (id, provider_id, model_name, native_format, model_kind, priority, enabled)"
                " VALUES (?, 'p-a', ?, 'openai_chat', 'chat', 10, 1)",
                (f"e-99-{index}", model),
            )
        conn.commit()
        conn.close()

    # ── AC-3：名单规则（页面与对话共用） ─────────────────────────────────────

    def test_ac3_allowed_models_shape_rules_for_chat_and_page(self):
        validate = chat_write.validate_values

        # 解复合经的输入：英文/中文逗号、逐项去空白、丢空项，* 表示不限制并原样保留
        for text in ("m-alpha, m-beta", " m-alpha ，m-beta ", "*, m-alpha", "*", "  ", "", " , ， ", "m-alpha，m-beta,m-gamma"):
            errors = validate("key_set_allowed_models", {"id": "k-a", "allowed_models": text})
            self.assertEqual(errors, [], f"应接受的名单：{text!r} -> {errors}")

        # 最多 16 项：16 通过、17 拒绝（含 * 占一项的情形）
        sixteen = ", ".join([f"m-{i:02d}" for i in range(15)] + ["*"])
        self.assertEqual(validate("key_set_allowed_models", {"id": "k-a", "allowed_models": sixteen}), [])
        seventeen = ", ".join([f"m-{i:02d}" for i in range(16)] + ["*"])
        errors = validate("key_set_allowed_models", {"id": "k-a", "allowed_models": seventeen})
        self.assertTrue(errors and any("16" in message for message in errors), errors)

        # 重复项一律拒绝（含 * 混写与 * 重复），不做静默去重
        for text, bad in (
            ("m-alpha, m-alpha", "m-alpha"),
            ("*, m-alpha, m-alpha", "m-alpha"),
            ("*, *", "*"),
            ("m-alpha，m-alpha", "m-alpha"),
        ):
            errors = validate("key_set_allowed_models", {"id": "k-a", "allowed_models": text})
            self.assertTrue(
                errors and any("重复" in message and bad in message for message in errors),
                f"{text!r} -> {errors}",
            )

        # 非法字符 / 空白 / 超长逐项指名原因
        for text, bad in (
            ("m-alpha, bad!name", "bad!name"),
            ("*, bad name", "bad name"),
            ("m-alpha, 坏模型", "坏模型"),
            ("a" * 65, "a" * 65),
        ):
            errors = validate("key_set_allowed_models", {"id": "k-a", "allowed_models": text})
            self.assertTrue(errors and any(bad in message for message in errors), f"{text!r} -> {errors}")
            self.assertTrue(
                any(("非法" in message or "不认识" in message) for message in errors),
                f"{text!r} -> {errors}",
            )

        # 空数组 / 不带字段 均按清空处理
        self.assertEqual(validate("key_set_allowed_models", {"id": "k-a", "allowed_models": []}), [])
        self.assertEqual(validate("key_set_allowed_models", {"id": "k-a"}), [])

        # key.create 的 allowed_models 在预览用同一规则校验，但不加入对话表单规格
        create_base = {"user_id": "sub-a", "organization_id": "org-a"}
        for text in ("*", "*, m-alpha", "   ", ""):
            self.assertEqual(
                validate("key_create", {**create_base, "allowed_models": text}), [], text
            )
        for text, needle in (
            ("m-alpha, m-alpha", "重复"),
            ("*, m-alpha, m-alpha", "重复"),
            ("m-alpha, bad!name", "bad!name"),
            (seventeen, "16"),
        ):
            errors = validate("key_create", {**create_base, "allowed_models": text})
            self.assertTrue(errors and any(needle in message for message in errors), f"{text!r} -> {errors}")
        spec_fields = {field["name"] for field in chat_write.form_fields("key_create")}
        self.assertNotIn("allowed_models", spec_fields, "对话 key_create 表单规格不新增模型限制字段")

    def test_ac3_registry_existence_checks_skip_wildcard_and_keep_other_model_fields(self):
        common = {
            "registry_db": str(self.registry),
            "keys_db": str(self.keys),
            "admin_db": str(self.admin),
            "usage_db": str(self.usage),
        }
        # 密钥允许名单：* 跳过存在性检查，其余项逐项核对登记库
        for models in (["*"], ["*", "m-alpha"], ["m-alpha", "m-beta"], []):
            self.assertIsNone(
                catalog_governance.validate_v12_ops(
                    [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": models}],
                    **common,
                ),
                models,
            )
            self.assertIsNone(
                catalog_governance.validate_v12_ops(
                    [{"op": "key.create", "user_id": "sub-a", "organization_id": "org-a", "allowed_models": models}],
                    **common,
                ),
                models,
            )
        problem = catalog_governance.validate_v12_ops(
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["*", "m-missing"]}],
            **common,
        )
        self.assertTrue(problem and "m-missing" in problem and "可用模型不存在" in problem, problem)
        self.assertIn(
            "登记库不可读",
            catalog_governance.validate_v12_ops(
                [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["m-alpha"]}],
                **{**common, "registry_db": None},
            )
            or "",
            "非 * 项存在性核对依赖登记库，不可读时失败关闭",
        )
        # 其余模型字段（组织/团队/项目）保持拒绝 *
        for op in (
            {"op": "team.upsert", "id": "tm-a", "tenant_id": "t1", "organization_id": "org-a", "models": ["*"]},
            {"op": "project.upsert", "id": "p-a", "tenant_id": "t1", "team_id": "tm-a", "models": ["*"]},
            {"op": "org.upsert", "id": "org-a", "tenant_id": "t1", "kind": "internal", "models": ["*"]},
        ):
            problem = catalog_governance.validate_v12_ops([op], **common)
            self.assertTrue(problem and "可用模型不存在：*" in problem, (op["op"], problem))

    async def test_ac3_preview_rejects_bad_names_duplicates_and_limit_for_key_create_and_set(self):
        # 重复项：key.set_allowed_models 预览拒绝并指名原因，不调网关
        plan = await self._plan(
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["m-alpha", "m-alpha"]}]
        )
        self.assertEqual(plan.status_code, 422, plan.text)
        detail = plan.json().get("detail", "")
        self.assertIn("重复", detail)
        self.assertIn("m-alpha", detail)
        self.assertFalse(plan.json().get("change_token"))
        self.assertEqual(self.run_admin_calls, [])

        # 非法字符在预览阶段指名，而不是落到「可用模型不存在」
        plan = await self._plan(
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["bad!name"]}]
        )
        self.assertEqual(plan.status_code, 422, plan.text)
        detail = plan.json().get("detail", "")
        self.assertIn("bad!name", detail)
        self.assertTrue("非法" in detail or "不认识" in detail, detail)

        # * 与非 * 项混写：合法项放行，不存在的非 * 项指名（不是把 * 报成不存在）
        plan = await self._plan(
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["*", "m-missing"]}]
        )
        self.assertEqual(plan.status_code, 422, plan.text)
        detail = plan.json().get("detail", "")
        self.assertIn("m-missing", detail)
        self.assertNotIn("可用模型不存在：*", detail)

        # * 与 * 混写合法：预览通过并签发计划令牌
        plan = await self._plan(
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["*", "m-alpha"]}]
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        self.assertTrue(plan.json()["report"]["ok"])
        self.assertTrue(plan.json().get("change_token"))

        # key.create 的重复项在预览阶段被拒（含 * 混写重复）
        for models in (["m-alpha", "m-alpha"], ["*", "m-alpha", "m-alpha"]):
            plan = await self._plan(
                [
                    {
                        "op": "key.create",
                        "user_id": "sub-a",
                        "organization_id": "org-a",
                        "allowed_models": models,
                    }
                ],
                form={
                    "kind": "key_create",
                    "values": {
                        "user_id": "sub-a",
                        "organization_id": "org-a",
                        "allowed_models": ", ".join(models),
                    },
                },
            )
            self.assertEqual(plan.status_code, 422, plan.text)
            detail = plan.json().get("detail", "")
            self.assertIn("重复", detail, detail)
            self.assertIn("m-alpha", detail, detail)

        # 16 项通过、17 项拒绝并提示上限
        self._add_endpoints([f"m-{i:02d}" for i in range(17)])
        sixteen = [f"m-{i:02d}" for i in range(16)]
        seventeen = [f"m-{i:02d}" for i in range(17)]
        form = lambda models: {
            "kind": "key_create",
            "values": {"user_id": "sub-a", "organization_id": "org-a", "allowed_models": ", ".join(models)},
        }
        op = lambda models: [
            {
                "op": "key.create",
                "user_id": "sub-a",
                "organization_id": "org-a",
                "allowed_models": models,
            }
        ]
        plan = await self._plan(op(sixteen), form=form(sixteen))
        self.assertEqual(plan.status_code, 200, plan.text)
        plan = await self._plan(op(seventeen), form=form(seventeen))
        self.assertEqual(plan.status_code, 422, plan.text)
        self.assertIn("16", plan.json().get("detail", ""))
        # 16 项含 * 也通过
        with_wildcard = ["*"] + sixteen[:15]
        plan = await self._plan(op(with_wildcard), form=form(with_wildcard))
        self.assertEqual(plan.status_code, 200, plan.text)

        # 仅空白输入与空数组按清空处理，预览通过
        plan = await self._plan(
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": []}],
            form={"kind": "key_set_allowed_models", "values": {"id": "k-a", "allowed_models": "  ，,  "}},
        )
        self.assertEqual(plan.status_code, 200, plan.text)

    # ── AC-3：应用前复核与整单拒绝 ──────────────────────────────────────────

    async def test_ac3_apply_rechecks_registry_before_write_and_keeps_plan_token(self):
        self._set_allowed_models_col("k-a", '["m-delta"]')
        before_col = self._allowed_models_col("k-a")
        before_audit = self._admin_change_count()

        # 预览通过（m-beta 存在）
        plan = await self._plan(
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["m-beta"]}]
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        self.assertEqual([call[1] for call in self.run_admin_calls], [True])

        # 预览后模型组从登记库消失：应用整单拒绝（既有 change_document_rejected 形状）
        self._registry_exec("UPDATE endpoints SET model_name='m-beta-gone' WHERE model_name='m-beta'")
        applied = await self._apply(token)
        self.assertEqual(applied.status_code, 422, applied.text)
        body = applied.json()
        self.assertEqual(body.get("error"), "change_document_rejected")
        self.assertEqual(body.get("exit_code"), 2)
        self.assertIn("m-beta", body.get("detail", ""))
        self.assertIn("可用模型不存在", body.get("detail", ""))
        self.assertNotIn("secret", body)
        self.assertNotIn(SENTINEL_TEXT, applied.text)
        # 零落库、零审计、未调用网关应用、不消耗计划令牌
        self.assertEqual(self._allowed_models_col("k-a"), before_col)
        self.assertEqual(self._admin_change_count(), before_audit)
        self.assertEqual([call[1] for call in self.run_admin_calls], [True])
        self.assertIn(token, main._plans)
        self.assertFalse(main._plans[token]["used"])

        # 登记库不可读同样失败关闭
        with mock.patch.object(main, "REGISTRY_DB", str(Path(self.tmp.name) / "missing-reg.db")):
            unreadable = await self._apply(token)
        self.assertEqual(unreadable.status_code, 422, unreadable.text)
        self.assertEqual(unreadable.json().get("error"), "change_document_rejected")
        self.assertIn("登记库不可读", unreadable.json().get("detail", ""))
        self.assertEqual(self._allowed_models_col("k-a"), before_col)
        self.assertIn(token, main._plans)

        # 模型组恢复后同一计划令牌仍可应用成功
        self._registry_exec("UPDATE endpoints SET model_name='m-beta' WHERE model_name='m-beta-gone'")
        applied = await self._apply(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json().get("exit_code"), 0)
        self.assertEqual([call[1] for call in self.run_admin_calls], [True, False])
        self.assertEqual(self.run_admin_calls[-1][0]["ops"][0]["allowed_models"], ["m-beta"])
        self.assertEqual(self.reload_mock.await_count, 0)

        # key.create 同样在应用前复核，失败不给明文、零落库、不消耗令牌
        before_audit = self._admin_change_count()
        create_plan = await self._plan(
            [
                {
                    "op": "key.create",
                    "user_id": "sub-a",
                    "organization_id": "org-a",
                    "allowed_models": ["m-gamma"],
                }
            ]
        )
        self.assertEqual(create_plan.status_code, 200, create_plan.text)
        create_token = create_plan.json()["change_token"]
        self._registry_exec("UPDATE endpoints SET model_name='m-gamma-gone' WHERE model_name='m-gamma'")
        # 二次验证通过后才进入应用复核
        issued = await self.client.post(
            "/api/auth/reauth", json={"change_token": create_token, "password": PASSWORD}
        )
        self.assertEqual(issued.status_code, 200, issued.text)
        applied = await self._apply(create_token, issued.json()["reauth_token"])
        self.assertEqual(applied.status_code, 422, applied.text)
        self.assertEqual(applied.json().get("error"), "change_document_rejected")
        self.assertIn("m-gamma", applied.json().get("detail", ""))
        self.assertNotIn("secret", applied.json())
        self.assertEqual(self._admin_change_count(), before_audit)
        self.assertEqual([call[1] for call in self.run_admin_calls], [True, False, True])
        self.assertIn(create_token, main._plans)

    # ── AC-1 / AC-3：设置、清空、回显与原值落库契约 ──────────────────────────

    async def test_ac1_set_and_clear_allowed_models_shared_operations_and_audit_doc(self):
        # 新签：页面表单携带 *，预览与应用走同一 key.create 文档
        plan = await self._plan(
            [
                {
                    "op": "key.create",
                    "user_id": "sub-a",
                    "organization_id": "org-a",
                    "allowed_models": ["*", "m-alpha"],
                }
            ],
            form={
                "kind": "key_create",
                "values": {
                    "user_id": "sub-a",
                    "organization_id": "org-a",
                    "allowed_models": "*，m-alpha",
                },
            },
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["report"]["ok"], plan_body)
        self.assertFalse(plan_body["report"]["reload_required"])
        self.assertEqual(plan_body["confirm"]["reload"], "不需要重载")
        self.assertNotIn("secret", plan_body)
        created = await self._apply_with_reauth(plan_body["change_token"])
        self.assertEqual(created.status_code, 200, created.text)
        doc, plan_only = self.run_admin_calls[-1]
        self.assertFalse(plan_only)
        self.assertEqual(doc["ops"][0]["allowed_models"], ["*", "m-alpha"])
        self.assertEqual(doc["actor"], self.root_id)
        self.assertNotIn(SENTINEL_TEXT, json.dumps(doc, ensure_ascii=False))
        self.assertEqual(self.reload_mock.await_count, 0)

        # 修改：key.set_allowed_models 仍归非敏感操作，无需二次验证
        plan = await self._plan(
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["m-alpha", "m-beta"]}]
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertEqual(body["reauth"], {"required": False, "ops": [], "ttl_seconds": main.REAUTH_TTL_SECONDS})
        self.assertNotIn("secret", body)
        applied = await self._apply(body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        doc, plan_only = self.run_admin_calls[-1]
        self.assertFalse(plan_only)
        self.assertEqual(doc["ops"], [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["m-alpha", "m-beta"]}])
        self.assertEqual(doc["actor"], self.root_id)
        self.assertNotIn("secret", applied.json())
        self.assertNotIn(SENTINEL_TEXT, applied.text)
        self.assertEqual(self.reload_mock.await_count, 0)

        # 清空：空数组按清空提交，两线共用的操作结构不变
        plan = await self._plan(
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": []}],
            form={"kind": "key_set_allowed_models", "values": {"id": "k-a", "allowed_models": " ,  "}},
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        applied = await self._apply(plan.json()["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        doc, _ = self.run_admin_calls[-1]
        self.assertEqual(doc["ops"][0]["allowed_models"], [])
        self.assertEqual(self.reload_mock.await_count, 0)

    async def test_ac1_list_detail_and_chat_prefill_echo_wildcard_and_legacy_fail_closed(self):
        self._set_allowed_models_col("k-a", '["*"]')
        self._set_allowed_models_col("k-b", '["m-alpha", "m-beta"]')
        self._set_allowed_models_col("k-null", None)

        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        rows = {row["id"]: row for row in listed.json()["keys"]}
        self.assertEqual(rows["k-a"]["allowed_models"], ["*"], "含 * 的名单按原值回显，不折叠成空")
        self.assertEqual(rows["k-b"]["allowed_models"], ["m-alpha", "m-beta"])
        self.assertIn(rows["k-null"].get("allowed_models"), (None, []))
        self.assertNotIn(SENTINEL_TEXT, listed.text)

        detail = await self.client.get("/api/keys/k-a")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["key"]["allowed_models"], ["*"])
        detail_b = await self.client.get("/api/keys/k-b")
        self.assertEqual(detail_b.json()["key"]["allowed_models"], ["m-alpha", "m-beta"])

        # 对话预填按存储值原样回显：* 显示 *、空显示空（便于修改或清空）
        values, err = v12.prefill_key_set_allowed_models({"id": "k-a"})
        self.assertIsNone(err)
        self.assertEqual(values, {"id": "k-a", "allowed_models": "*"})
        values, err = v12.prefill_key_set_allowed_models({"id": "k-null"})
        self.assertIsNone(err)
        self.assertEqual(values, {"id": "k-null", "allowed_models": ""})
        proposed = chat_write.propose("key_set_allowed_models", {"id": "k-a"})
        self.assertTrue(proposed["ok"], proposed)
        field = next(item for item in proposed["form"]["fields"] if item["name"] == "allowed_models")
        self.assertEqual(field["value"], "*")

        # 老库缺列：对话预填失败关闭并提示补列/迁移
        legacy = Path(self.tmp.name) / "legacy-no-allowed.db"
        conn = sqlite3.connect(legacy)
        conn.executescript(
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, key_prefix TEXT, enabled INTEGER);"
            "INSERT INTO virtual_keys VALUES ('k-legacy','agw-sentinel-99',1);"
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "KEYS_DB", str(legacy)):
            values, err = v12.prefill_key_set_allowed_models({"id": "k-legacy"})
        self.assertIsNone(values)
        self.assertIn("admin migrate --keys", err or "")
        self.assertIn("补齐", err or "")

    # ── AC-4：权限边界、绑定范围与权限说明 ──────────────────────────────────

    async def test_ac4_bound_roles_set_clear_and_scope_or_permission_denied_zero_change(self):
        self._set_allowed_models_col("k-a", '["m-delta"]')
        self._set_allowed_models_col("k-b", '["m-delta"]')
        org_admin_a = self._org_admin("org-admin-a", "org-a")
        org_admin_b = self._org_admin("org-admin-b", "org-b")
        readonly = self.create_internal_account("readonly-99", "internal_readonly")

        # 平台超管：设置与清空本范围/任意范围成功
        for ops in (
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["m-alpha"]}],
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": []}],
        ):
            plan = await self._plan(ops)
            self.assertEqual(plan.status_code, 200, plan.text)
            applied = await self._apply(plan.json()["change_token"])
            self.assertEqual(applied.status_code, 200, applied.text)

        # 绑定 org-a 的组织管理员：本范围密钥可设置与清空
        self.use_account(org_admin_a, "external")
        for ops in (
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["m-alpha", "m-beta"]}],
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": []}],
        ):
            plan = await self._plan(ops)
            self.assertEqual(plan.status_code, 200, plan.text)
            applied = await self._apply(plan.json()["change_token"])
            self.assertEqual(applied.status_code, 200, applied.text)

        # 组织管理员跨范围（本组织账号操作 org-b 密钥，org-b 账号操作 org-a 密钥）：拒绝且零变化
        calls_before = len(self.run_admin_calls)
        for account, key_id, kind in (
            (org_admin_a, "k-b", "external"),
            (org_admin_b, "k-a", "external"),
        ):
            self.use_account(account, kind)
            plan = await self._plan(
                [{"op": "key.set_allowed_models", "id": key_id, "allowed_models": ["m-alpha"]}]
            )
            self.assertEqual(plan.status_code, 403, (key_id, plan.text))
            self.assertIsNone(plan.json().get("change_token"))
        self.assertEqual(len(self.run_admin_calls), calls_before, "跨范围拒绝不得调用网关")
        self.assertEqual(self._allowed_models_col("k-a"), '["m-delta"]')
        self.assertEqual(self._allowed_models_col("k-b"), '["m-delta"]')

        # 跨范围账号拿着平台超管签发的计划令牌应用：403 拒绝零变化，令牌未被消耗
        self.use_account(self.root_id, "internal")
        plan = await self._plan(
            [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": ["m-gamma"]}]
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        token = plan.json()["change_token"]
        calls_before = len(self.run_admin_calls)
        self.use_account(org_admin_b, "external")
        denied = await self._apply(token)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(len(self.run_admin_calls), calls_before, "越权应用不得调用网关")
        self.assertIn(token, main._plans)
        self.assertEqual(self._allowed_models_col("k-a"), '["m-delta"]')
        self.use_account(self.root_id, "internal")
        applied = await self._apply(token)
        self.assertEqual(applied.status_code, 200, applied.text)

        # 无 key.write 账号：计划直接被拒，零变化；清空同样被拒
        self._set_allowed_models_col("k-a", '["m-delta"]')
        calls_before = len(self.run_admin_calls)
        self.use_account(readonly, "internal")
        for models in (["m-alpha"], []):
            plan = await self._plan(
                [{"op": "key.set_allowed_models", "id": "k-a", "allowed_models": models}]
            )
            self.assertEqual(plan.status_code, 403, plan.text)
            self.assertIsNone(plan.json().get("change_token"))
        self.assertEqual(len(self.run_admin_calls), calls_before)
        self.assertEqual(self._allowed_models_col("k-a"), '["m-delta"]')

    async def test_ac4_permission_matrix_and_chat_query_describe_key_write_vs_model_catalog(self):
        # 权限映射、作用域与二次验证口径不变
        self.assertEqual(perm.action_for_op("key.set_allowed_models"), "key.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_set_allowed_models"], "key.write")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["key_create"], "key.write")
        self.assertEqual(perm.actions_for_ops([{"op": "key.set_allowed_models"}]), ["key.write"])
        self.assertTrue(perm.evaluate("platform_admin", "key.write").allowed)
        self.assertFalse(perm.evaluate("ops", "key.write").allowed)
        self.assertFalse(perm.evaluate("cost_admin", "key.write").allowed)
        self.assertFalse(perm.evaluate("internal_readonly", "key.write").allowed)
        self.assertFalse(perm.evaluate("org_admin", "key.write").allowed)
        self.assertTrue(perm.evaluate("org_admin", "key.write", bound=True).allowed)
        self.assertTrue(perm.evaluate("org_member", "key.write", bound=True).allowed)
        self.assertTrue(perm.evaluate("platform_admin", "model_catalog.write").allowed)
        self.assertFalse(perm.evaluate("org_admin", "model_catalog.write", bound=True).allowed)
        self.assertEqual(main._sensitive_ops([{"op": "key.set_allowed_models", "id": "k-a"}]), [])
        self.assertEqual(main._sensitive_ops([{"op": "key.create"}]), ["key.create"])

        # 权限对照接口与对话权限查询同源，说明文案补齐：key.write 含限制可用模型、model_catalog.write 不含
        response = await self.client.get("/api/auth/permissions")
        self.assertEqual(response.status_code, 200, response.text)
        page_actions = {item["id"]: item["label"] for item in response.json()["actions"]}
        tool = chat_routes.run_tool("list_permission_matrix", {}, role="platform_admin")
        self.assertTrue(tool.get("ok"), tool)
        chat_actions = {item["id"]: item["label"] for item in tool["actions"]}

        for actions in (page_actions, chat_actions):
            self.assertIn("限制密钥可用模型", actions["key.write"])
            self.assertIn("不含限制密钥可用模型", actions["model_catalog.write"])
            self.assertNotIn("限制密钥可用模型", actions["key.revoke"])
            self.assertEqual(actions["key.write"], perm.ACTION_META["key.write"]["label"])
            self.assertEqual(
                actions["model_catalog.write"], perm.ACTION_META["model_catalog.write"]["label"]
            )
        self.assertEqual(page_actions, chat_actions, "权限对照页与对话查询说明一致")


if __name__ == "__main__":
    unittest.main()
