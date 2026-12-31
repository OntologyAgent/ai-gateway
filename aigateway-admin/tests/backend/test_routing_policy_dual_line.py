"""议题 #78 路由策略集中配置与双线读写：管理面后端测试（先失败、实现后转绿）。

覆盖：
- AC-1：页面路由策略保存不再被统计时区预校验误拦；`_plan_form_errors` / `_validate_setting_upsert`
  回归；`routing_policy_update` 写表单字段规格、预填、逐字段校验（validate 与 plan 同口径）、
  三条 `setting.upsert` 计划/确认/应用/重载与取消零变化；无 config.write 角色 403 且零变化。
- AC-2：`routing_policy` 读工具与 `GET /api/routing-policy` 同一视图、带默认值、按 config.read
  控制可见性与调用；待重载类别由既有 `gateway_status` 返回（历史守卫）。
- AC-3：对话读工具与写表单进入工具清单与权限动作（config.write），预填当前策略；与页面共用
  同一组校验、计划、应用与权限入口。
- 历史守卫：统计时区与 mcp.policy 校验、mcp.policy 跳过表单预校验、候选接入点存在性跨库校验、
  `/api/routing-policy` 响应形状、`gateway_status` 待重载类别。

本文件只放测试、测试数据与桩，不改实现；使用临时 SQLite 与 ASGI 真路由，不访问网络。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from unittest import mock

import httpx

from server.auth import permissions as perm
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.chat.forms import WRITE_KIND_ORDER
from server.chat.validation import validate_detailed
from server.system import catalog_governance
from server.system.change_routes import _plan_form_errors
from tests.backend.test_form_chat_parity import FormParityBase

REAL_VALIDATE_V12_OPS = catalog_governance.validate_v12_ops

ROUTING_FIELDS = (
    "failover_enabled",
    "allow_cross_provider",
    "candidate_order",
    "connect_timeout_ms",
    "headers_timeout_ms",
    "max_retries",
    "failure_threshold",
    "open_cooldown_ms",
    "half_open_successes",
    "half_open_permits",
)
NUMERIC_FIELDS = (
    "connect_timeout_ms",
    "headers_timeout_ms",
    "max_retries",
    "failure_threshold",
    "open_cooldown_ms",
    "half_open_successes",
    "half_open_permits",
)

ROUTING_SETTINGS = {
    "routing.policy": {"failover_enabled": False, "allow_cross_provider": False, "candidate_order": ["e2", "e1"]},
    "upstream.timing": {"connect_timeout_ms": 1234, "headers_timeout_ms": 2345, "max_retries": 3},
    "circuit.policy": {"failure_threshold": 7, "open_cooldown_ms": 888, "half_open_successes": 4, "half_open_permits": 2},
}

MAX_ENDPOINT_IDS = tuple("max%02d" % index for index in range(1, 18))


def routing_values(**overrides: object) -> dict:
    values: dict[str, object] = {
        "failover_enabled": "true",
        "allow_cross_provider": "true",
        "candidate_order": "e1,e2",
        "connect_timeout_ms": "5000",
        "headers_timeout_ms": "60000",
        "max_retries": "1",
        "failure_threshold": "5",
        "open_cooldown_ms": "30000",
        "half_open_successes": "2",
        "half_open_permits": "1",
    }
    values.update(overrides)
    return values


def routing_ops(values: dict) -> list[dict]:
    """从表单值生成与前端共用生成函数一致的三条 setting.upsert。"""
    order = [item.strip() for item in str(values.get("candidate_order") or "").split(",") if item.strip()]
    return [
        {
            "op": "setting.upsert",
            "key": "routing.policy",
            "value": json.dumps(
                {
                    "failover_enabled": str(values["failover_enabled"]).lower() == "true",
                    "allow_cross_provider": str(values["allow_cross_provider"]).lower() == "true",
                    "candidate_order": order,
                },
                ensure_ascii=False,
            ),
        },
        {
            "op": "setting.upsert",
            "key": "upstream.timing",
            "value": json.dumps(
                {
                    "connect_timeout_ms": int(values["connect_timeout_ms"]),
                    "headers_timeout_ms": int(values["headers_timeout_ms"]),
                    "max_retries": int(values["max_retries"]),
                },
                ensure_ascii=False,
            ),
        },
        {
            "op": "setting.upsert",
            "key": "circuit.policy",
            "value": json.dumps(
                {
                    "failure_threshold": int(values["failure_threshold"]),
                    "open_cooldown_ms": int(values["open_cooldown_ms"]),
                    "half_open_successes": int(values["half_open_successes"]),
                    "half_open_permits": int(values["half_open_permits"]),
                },
                ensure_ascii=False,
            ),
        },
    ]


# 非法样本：(字段, 覆盖值)；每条都应在确认/计划前被服务端拒绝并指出字段。
INVALID_SAMPLES = (
    ("failover_enabled", "maybe"),
    ("allow_cross_provider", "maybe"),
    ("candidate_order", "Bad"),
    ("candidate_order", "bad id"),
    ("candidate_order", "E1"),
    ("candidate_order", "a" * 65),
    ("candidate_order", "e1,e1"),
    ("candidate_order", "missing"),
    ("candidate_order", ",".join(MAX_ENDPOINT_IDS)),
    ("connect_timeout_ms", "abc"),
    ("connect_timeout_ms", "1.5"),
    ("connect_timeout_ms", "0"),
    ("connect_timeout_ms", "600001"),
    ("headers_timeout_ms", "abc"),
    ("headers_timeout_ms", "0"),
    ("headers_timeout_ms", "600001"),
    ("max_retries", "abc"),
    ("max_retries", "-1"),
    ("max_retries", "11"),
    ("failure_threshold", "abc"),
    ("failure_threshold", "0"),
    ("failure_threshold", "1001"),
    ("open_cooldown_ms", "abc"),
    ("open_cooldown_ms", "-1"),
    ("open_cooldown_ms", "3600001"),
    ("half_open_successes", "abc"),
    ("half_open_successes", "0"),
    ("half_open_successes", "1001"),
    ("half_open_permits", "abc"),
    ("half_open_permits", "0"),
    ("half_open_permits", "1001"),
)


class RoutingPolicyBase(FormParityBase):
    """在 #237 通用夹具上补齐路由设置、带完整列的接入点与真实跨库校验。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            DROP TABLE endpoints;
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT,
                native_format TEXT, priority INTEGER, enabled INTEGER
            );
            INSERT INTO endpoints VALUES ('e1','deepseek','m-alpha','anthropic_messages',10,1);
            INSERT INTO endpoints VALUES ('e2','deepseek','m-beta','openai_chat',5,1);
            DELETE FROM settings;
            """
        )
        for index, endpoint_id in enumerate(MAX_ENDPOINT_IDS, start=1):
            conn.execute(
                "INSERT INTO endpoints VALUES (?,?,?,?,?,?)",
                (endpoint_id, "deepseek", "m-gamma", "openai_chat", index, 1),
            )
        for key, value in ROUTING_SETTINGS.items():
            conn.execute("INSERT INTO settings(key, value) VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))
        conn.commit()
        conn.close()
        # 路由候选顺序存在性校验走真实跨库校验（validate_v12_ops），不用「恒过」桩。
        self.validate_v12_ops.side_effect = lambda ops, **kwargs: REAL_VALIDATE_V12_OPS(ops, **kwargs)

    def field_map(self, kind: str = "routing_policy_update") -> dict:
        return {field["name"]: field for field in chat_write.form_fields(kind)}

    def assert_form_error_shape(self, kind: str, errors: object) -> None:
        self.assertIsInstance(errors, list)
        assert isinstance(errors, list)
        self.assertTrue(errors, "错误列表不能为空")
        fields = self.field_map(kind)
        for item in errors:
            self.assertIsInstance(item, dict)
            for key in ("field", "label", "message"):
                self.assertIn(key, item, item)
                self.assertTrue(str(item[key]).strip(), (kind, key, item))
            if item["field"] in fields:
                self.assertEqual(item["label"], fields[item["field"]]["label"], (kind, item))

    def assert_invalid_response(self, response: httpx.Response, kind: str = "routing_policy_update") -> dict:
        self.assertEqual(response.status_code, 422, response.text)
        body = response.json()
        self.assertEqual(body.get("error"), "form_validation_failed", body)
        self.assertTrue(str(body.get("detail") or "").strip(), body)
        self.assert_form_error_shape(kind, body.get("errors"))
        return body

    def error_fields(self, body: dict) -> set[str]:
        return {str(item.get("field")) for item in body.get("errors") or []}


class RoutingPolicyValidationTests(RoutingPolicyBase):
    async def test_ac1_validate_and_plan_reject_invalid_values_per_field_with_zero_change(self):
        fields = self.field_map()
        for required in ROUTING_FIELDS:
            self.assertIn(required, fields, "routing_policy_update 表单缺少字段 %s" % required)
        before = self.db_snapshots()
        for field_name, bad_value in INVALID_SAMPLES:
            values = routing_values(**{field_name: bad_value})
            with self.subTest(field=field_name, value=bad_value, endpoint="validate"):
                response = await self.client.post(
                    "/api/forms/validate", json={"kind": "routing_policy_update", "values": values}
                )
                body = self.assert_invalid_response(response)
                self.assertIn(field_name, self.error_fields(body), body)
                self.assertTrue(
                    any(item["field"] == field_name and item["label"] == fields[field_name]["label"] for item in body["errors"]),
                    body,
                )
            with self.subTest(field=field_name, value=bad_value, endpoint="plan"):
                response = await self.client.post(
                    "/api/change/plan",
                    json={
                        "ops": routing_ops(routing_values()),
                        "form": {"kind": "routing_policy_update", "values": values},
                    },
                )
                plan_body = self.assert_invalid_response(response)
                self.assertIn(field_name, self.error_fields(plan_body), plan_body)
                validate_body = await self.client.post(
                    "/api/forms/validate", json={"kind": "routing_policy_update", "values": values}
                )
                self.assertEqual(
                    {(item["field"], item["label"], item["message"]) for item in plan_body["errors"]},
                    {(item["field"], item["label"], item["message"]) for item in validate_body.json()["errors"]},
                    "validate 与 plan(form) 必须给出相同字段错误",
                )
        # 缺省数值字段不得静默回退默认值，必须在确认前指出字段
        empty = await self.client.post(
            "/api/forms/validate", json={"kind": "routing_policy_update", "values": {}}
        )
        empty_body = self.assert_invalid_response(empty)
        self.assertTrue(set(NUMERIC_FIELDS) <= self.error_fields(empty_body), empty_body)
        self.assertEqual(self.db_snapshots(), before, "非法输入不得写库")
        self.assertEqual(self.plans, {}, "非法输入不得生成待确认计划")
        self.run_admin.assert_not_awaited()
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()

    async def test_ac1_validate_accepts_boundary_values_and_plan_apply_reloads_three_settings(self):
        fields = self.field_map()
        for name in ("failover_enabled", "allow_cross_provider"):
            self.assertIn(name, fields)
            enum = fields[name].get("enum") or [option["value"] for option in fields[name].get("options") or []]
            self.assertEqual(set(enum), {"true", "false"}, fields[name])
        valid_samples = [
            routing_values(),
            routing_values(candidate_order=""),
            routing_values(candidate_order=" e1 , e2 "),
            routing_values(candidate_order=",".join(MAX_ENDPOINT_IDS[:16])),
            routing_values(
                connect_timeout_ms="1", headers_timeout_ms="1", max_retries="0",
                failure_threshold="1", open_cooldown_ms="0", half_open_successes="1", half_open_permits="1",
            ),
            routing_values(
                connect_timeout_ms="600000", headers_timeout_ms="600000", max_retries="10",
                failure_threshold="1000", open_cooldown_ms="3600000",
                half_open_successes="1000", half_open_permits="1000",
            ),
            routing_values(failover_enabled="false", allow_cross_provider="false"),
        ]
        for values in valid_samples:
            with self.subTest(values=values):
                response = await self.client.post(
                    "/api/forms/validate", json={"kind": "routing_policy_update", "values": values}
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIs(response.json().get("ok"), True)
        self.assertEqual(self.plans, {}, "校验接口不生成计划")
        self.run_admin.assert_not_awaited()

        values = routing_values(
            failover_enabled="false", allow_cross_provider="false", candidate_order="e2,e1",
            connect_timeout_ms="1234", headers_timeout_ms="2345", max_retries="3",
            failure_threshold="7", open_cooldown_ms="888", half_open_successes="4", half_open_permits="2",
        )
        ops = routing_ops(values)
        before = self.db_snapshots()
        plan = await self.client.post(
            "/api/change/plan",
            json={"ops": ops, "form": {"kind": "routing_policy_update", "values": values}, "reason": "调整路由策略"},
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body.get("change_id"))
        self.assertTrue(body.get("change_token"))
        self.assertIs(body["report"].get("ok"), True)
        self.assertIs(body["reauth"]["required"], False, "路由策略不属敏感操作，不新增二次验证")
        self.assertEqual(len(self.run_admin.await_args_list), 1)
        plan_doc = self.run_admin.await_args_list[0].args[0]
        self.assertEqual(plan_doc["ops"], ops)
        self.assertEqual(plan_doc["reason"], "调整路由策略")
        self.assertIs(self.run_admin.await_args_list[0].kwargs.get("plan_only"), True)
        self.assertEqual([item["key"] for item in plan_doc["ops"]], ["routing.policy", "upstream.timing", "circuit.policy"])
        # 尚未确认（取消等价于不调用 apply）：库、重载与计划应用均零变化
        self.assertEqual(self.db_snapshots(), before)
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()

        applied = await self.client.post("/api/change/apply", json={"change_token": body["change_token"]})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json().get("exit_code"), 0)
        self.assertEqual(len(self.run_admin.await_args_list), 2)
        apply_doc = self.run_admin.await_args_list[1].args[0]
        self.assertEqual(apply_doc["ops"], ops)
        self.assertEqual(apply_doc["actor"], self.root_id)
        self.assertEqual(apply_doc["reason"], "调整路由策略")
        self.assertIs(self.run_admin.await_args_list[1].kwargs.get("plan_only"), False)
        self.gateway_reload.assert_awaited_once()
        self.record_reload.assert_awaited_once()
        self.assertEqual(self.plans, {}, "应用成功后待确认计划被消费")


class PlanFormErrorsRegressionTests(RoutingPolicyBase):
    async def test_ac1_plan_form_errors_skips_routing_settings_without_form_and_keeps_day_offset(self):
        ops = routing_ops(routing_values())
        self.assertEqual(
            _plan_form_errors({}, ops),
            [],
            "不带 form 的三条路由 setting.upsert 不应被统计时区预校验误拦",
        )
        # 统计时区缺省不得被放宽
        day_offset_errors = _plan_form_errors({}, [{"op": "setting.upsert", "key": "usage.day_offset", "value": "+99:00"}])
        self.assertTrue(day_offset_errors)
        self.assertEqual(day_offset_errors[0]["field"], "value")
        # mcp.policy 仍由 validate_v12_ops / 网关校验，不经过表单预校验
        self.assertEqual(
            _plan_form_errors({}, [{"op": "setting.upsert", "key": "mcp.policy", "value": "{bad"}]),
            [],
        )

        # 页面保存回归：带上三条 op（不带 form）可进入计划预览，不再返回 422 时区字段错误
        self.run_admin.reset_mock()
        response = await self.client.post("/api/change/plan", json={"ops": ops, "reason": "页面保存路由策略"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body.get("change_id"))
        self.assertTrue(body.get("change_token"))
        self.assertEqual(len(self.run_admin.await_args_list), 1)
        self.assertEqual(self.run_admin.await_args_list[0].args[0]["ops"], ops)
        self.plans.clear()
        self.run_admin.reset_mock()

        # 不带 form 的统计时区非法值仍被表单预校验拦截
        bad_day_offset = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "setting.upsert", "key": "usage.day_offset", "value": "+99:00"}]},
        )
        body = self.assert_invalid_response(bad_day_offset, "setting_upsert")
        self.assertIn("value", self.error_fields(body))
        self.run_admin.assert_not_awaited()

        # 不带 form 的路由非法值交给网关返回 change_document_rejected 原文（不是时区字段错误）
        self.run_admin.return_value = (2, None, "routing.policy 必须是合法 JSON 对象", None)
        try:
            rejected = await self.client.post(
                "/api/change/plan",
                json={"ops": [{"op": "setting.upsert", "key": "routing.policy", "value": "{bad"}]},
            )
        finally:
            self.run_admin.return_value = (
                0, {"ok": True, "changes": [{"op": "setting.upsert"}], "reload_required": True}, None, None,
            )
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(rejected.json().get("error"), "change_document_rejected", rejected.text)
        self.assertIn("routing.policy", rejected.json().get("detail") or "")
        self.assertNotIn("统计时区", rejected.text)

    def test_ac1_validate_setting_upsert_only_applies_day_offset_and_mcp_policy(self):
        # 直接校验：routing.policy / upstream.timing / circuit.policy 不再套用时区规则
        for key in ("routing.policy", "upstream.timing", "circuit.policy"):
            with self.subTest(key=key):
                errors = validate_detailed(
                    "setting_upsert",
                    {"key": key, "value": "not-timezone"},
                    chat_write.WRITE_KINDS,
                    present_fields={"key", "value"},
                )
                self.assertEqual(errors, [], "setting_upsert 只应对 usage.day_offset 套用统计时区规则")
        # 既有键继续校验
        self.assertTrue(validate_detailed("setting_upsert", {"key": "usage.day_offset", "value": "+99:00"}, chat_write.WRITE_KINDS))
        self.assertTrue(validate_detailed("setting_upsert", {"key": "mcp.policy", "value": "{bad"}, chat_write.WRITE_KINDS))
        self.assertEqual(validate_detailed("setting_upsert", {"key": "mcp.policy", "value": "{}"}, chat_write.WRITE_KINDS), [])

    def test_ac1_candidate_order_existence_shared_with_validate_v12_ops(self):
        values = routing_values(candidate_order="missing")
        rejected = validate_detailed("routing_policy_update", values, chat_write.WRITE_KINDS)
        self.assertTrue(rejected)
        self.assertIn("candidate_order", {item["field"] for item in rejected})
        v12_problem = REAL_VALIDATE_V12_OPS(
            [{"op": "setting.upsert", "key": "routing.policy", "value": json.dumps({"candidate_order": ["missing"]})}],
            registry_db=str(self.registry),
            keys_db=str(self.keys),
            admin_db=str(self.admin),
            usage_db=str(self.usage),
        )
        self.assertIsNotNone(v12_problem)
        self.assertIn("候选顺序", str(v12_problem))
        self.assertIsNone(
            REAL_VALIDATE_V12_OPS(
                [{"op": "setting.upsert", "key": "routing.policy", "value": json.dumps({"candidate_order": ["e1"]})}],
                registry_db=str(self.registry),
                keys_db=str(self.keys),
                admin_db=str(self.admin),
                usage_db=str(self.usage),
            )
        )
        self.assertEqual(validate_detailed("routing_policy_update", routing_values(candidate_order="e1,e2"), chat_write.WRITE_KINDS), [])


class RoutingPolicyChatAndPermissionTests(RoutingPolicyBase):
    async def test_ac3_read_tool_matches_route_defaults_and_permissions(self):
        from server.auth.permissions import READ_TOOL_ACTIONS
        from server.system.catalog_governance import DEFAULT_CIRCUIT, DEFAULT_ROUTING_POLICY, DEFAULT_TIMING

        self.assertEqual(READ_TOOL_ACTIONS.get("routing_policy"), "config.read")
        self.assertEqual(perm.tool_action("routing_policy"), "config.read")
        before = self.db_snapshots()
        route_resp = await self.client.get("/api/routing-policy")
        self.assertEqual(route_resp.status_code, 200, route_resp.text)
        route = route_resp.json()
        for key in ("available", "routing", "timing", "circuit", "endpoints", "raw"):
            self.assertIn(key, route, "GET /api/routing-policy 响应应保持既有字段 " + key)
        self.assertEqual(route["routing"], ROUTING_SETTINGS["routing.policy"])
        self.assertEqual(route["timing"], ROUTING_SETTINGS["upstream.timing"])
        self.assertEqual(route["circuit"], ROUTING_SETTINGS["circuit.policy"])
        self.assertEqual([item["id"] for item in route["endpoints"][:2]], ["e1", "e2"])

        result = chat_routes.run_tool("routing_policy", {}, role="platform_admin")
        self.assertTrue(result.get("ok"), result)
        for key in ("available", "routing", "timing", "circuit", "endpoints"):
            self.assertEqual(result[key], route[key], "对话读工具与页面接口应读取同一视图：" + key)
        defaults = result.get("defaults") or {}
        self.assertEqual(defaults.get("routing"), DEFAULT_ROUTING_POLICY, defaults)
        self.assertEqual(defaults.get("timing"), DEFAULT_TIMING, defaults)
        self.assertEqual(defaults.get("circuit"), DEFAULT_CIRCUIT, defaults)

        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            with self.subTest(role=role):
                self.assertTrue(chat_routes._tool_allowed(role, "routing_policy", {}), role)
                names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
                self.assertIn("routing_policy", names, role)
        for role in ("internal_member", "machine"):
            with self.subTest(role=role):
                self.assertFalse(chat_routes._tool_allowed(role, "routing_policy", {}), role)
                names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
                self.assertNotIn("routing_policy", names, role)
                denied = chat_routes.run_tool("routing_policy", {}, role=role)
                self.assertFalse(denied.get("ok"), denied)
                self.assertIn("权限", str(denied.get("error")), denied)

        # 无 config.read 角色读不到页面路由策略接口
        self.role = "internal_member"
        forbidden = await self.client.get("/api/routing-policy")
        self.assertEqual(forbidden.status_code, 403, forbidden.text)
        self.assertEqual(forbidden.json().get("action"), "config.read", forbidden.text)
        self.role = "internal_readonly"
        readable = await self.client.get("/api/routing-policy")
        self.assertEqual(readable.status_code, 200, readable.text)
        self.role = "platform_admin"
        self.assertEqual(self.db_snapshots(), before, "读工具与读取接口不得改库")

    async def test_ac3_write_form_registered_prefilled_and_permission_matrix(self):
        from server.auth.permissions import READ_TOOL_ACTIONS

        self.assertIn("routing_policy_update", WRITE_KIND_ORDER)
        self.assertEqual(len(WRITE_KIND_ORDER), len(set(WRITE_KIND_ORDER)))
        meta = chat_write.WRITE_KINDS["routing_policy_update"]
        self.assertEqual(meta["op"], "setting.upsert")
        self.assertEqual(perm.WRITE_KIND_ACTIONS["routing_policy_update"], "config.write")
        self.assertEqual(perm.tool_action("propose_routing_policy_update"), "config.write")
        self.assertEqual(READ_TOOL_ACTIONS.get("routing_policy"), "config.read")

        # 表单规格与预填
        spec_resp = await self.client.get("/api/forms/routing_policy_update")
        self.assertEqual(spec_resp.status_code, 200, spec_resp.text)
        spec = spec_resp.json()
        self.assertEqual(spec.get("kind"), "routing_policy_update")
        fields = {field["name"]: field for field in spec.get("fields") or []}
        for name in ROUTING_FIELDS:
            self.assertIn(name, fields, "表单规格缺少字段 " + name)
            self.assertTrue(fields[name].get("label"), (name, fields[name]))
        for name in ("failover_enabled", "allow_cross_provider"):
            enum = fields[name].get("enum") or [option["value"] for option in fields[name].get("options") or []]
            self.assertEqual(set(enum), {"true", "false"}, fields[name])

        proposed = chat_write.propose("routing_policy_update", {})
        self.assertTrue(proposed.get("ok"), proposed)
        self.assertEqual(proposed.get("kind"), "routing_policy_update")
        self.assertEqual(proposed.get("op"), "setting.upsert")
        prefill = proposed.get("prefill") or {}
        self.assertEqual(str(prefill.get("failover_enabled")).lower(), "false")
        self.assertEqual(str(prefill.get("allow_cross_provider")).lower(), "false")
        order_raw = prefill.get("candidate_order")
        if isinstance(order_raw, (list, tuple)):
            order = [str(item).strip() for item in order_raw if str(item).strip()]
        else:
            order = [item.strip() for item in str(order_raw or "").split(",") if item.strip()]
        self.assertEqual(order, ["e2", "e1"])
        for name, expected in (
            ("connect_timeout_ms", "1234"),
            ("headers_timeout_ms", "2345"),
            ("max_retries", "3"),
            ("failure_threshold", "7"),
            ("open_cooldown_ms", "888"),
            ("half_open_successes", "4"),
            ("half_open_permits", "2"),
        ):
            self.assertEqual(str(prefill.get(name)), expected, name)
        form_fields = {field["name"]: field for field in (proposed.get("form") or {}).get("fields") or []}
        for name in ROUTING_FIELDS:
            self.assertIn(name, form_fields, "预填表单缺少字段 " + name)
        self.assertEqual(form_fields["connect_timeout_ms"].get("value"), "1234")
        self.assertEqual(str(form_fields["failover_enabled"].get("value")).lower(), "false")

        # 工具可见性与直接调用：config.write 角色可见可用；其余不可见并被拒
        for role in ("platform_admin", "ops"):
            with self.subTest(role=role):
                names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
                self.assertIn("propose_routing_policy_update", names, role)
                self.assertTrue(chat_routes._tool_allowed(role, "propose_routing_policy_update", {}), role)
                result = chat_routes.run_tool("propose_routing_policy_update", {}, role=role)
                self.assertTrue(result.get("ok"), result)
        for role in ("cost_admin", "internal_readonly", "internal_member"):
            with self.subTest(role=role):
                names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
                self.assertNotIn("propose_routing_policy_update", names, role)
                self.assertFalse(chat_routes._tool_allowed(role, "propose_routing_policy_update", {}), role)
                denied = chat_routes.run_tool("propose_routing_policy_update", {}, role=role)
                self.assertFalse(denied.get("ok"), denied)
                self.assertIn("权限", str(denied.get("error")), denied)

    async def test_ac1_ac3_no_write_permission_rejected_with_zero_change(self):
        values = routing_values()
        ops = routing_ops(values)
        self.role = "platform_admin"
        plan = await self.client.post(
            "/api/change/plan",
            json={"ops": ops, "form": {"kind": "routing_policy_update", "values": values}, "reason": "准备令牌"},
        )
        self.assertEqual(plan.status_code, 200, plan.text)
        admin_token = plan.json()["change_token"]
        before_plans = dict(self.plans)
        self.run_admin.reset_mock()
        before = self.db_snapshots()
        for role in ("cost_admin", "internal_readonly", "internal_member"):
            self.role = role
            with self.subTest(role=role, step="spec"):
                spec = await self.client.get("/api/forms/routing_policy_update")
                self.assertEqual(spec.status_code, 403, spec.text)
                self.assertEqual(spec.json().get("action"), "config.write", spec.text)
            with self.subTest(role=role, step="validate"):
                response = await self.client.post(
                    "/api/forms/validate", json={"kind": "routing_policy_update", "values": values}
                )
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.json().get("action"), "config.write", response.text)
            with self.subTest(role=role, step="plan"):
                response = await self.client.post(
                    "/api/change/plan",
                    json={"ops": ops, "form": {"kind": "routing_policy_update", "values": values}},
                )
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.json().get("action"), "config.write", response.text)
            with self.subTest(role=role, step="apply"):
                response = await self.client.post("/api/change/apply", json={"change_token": admin_token})
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.json().get("action"), "config.write", response.text)
        self.role = "platform_admin"
        self.assertEqual(self.db_snapshots(), before, "无写权限角色不得产生任何变化")
        self.assertEqual(set(self.plans.keys()), set(before_plans.keys()), "无写权限角色不得新增或消耗待确认计划")
        self.assertIn(admin_token, self.plans, "原计划不应被无权限 apply 消耗")
        self.run_admin.assert_not_awaited()
        self.gateway_reload.assert_not_awaited()


class HistoricalGuardTests(RoutingPolicyBase):
    """历史守卫：在基线实现上即通过；实现时临时变异验证并还原。"""

    async def test_hist_usage_day_offset_and_mcp_validators_preserved(self):
        self.assertTrue(chat_write.validate_values("setting_upsert", {"key": "usage.day_offset", "value": "+99:00"}))
        self.assertEqual(chat_write.validate_values("setting_upsert", {"key": "usage.day_offset", "value": "+08:00"}), [])
        self.assertTrue(chat_write.validate_values("setting_upsert", {"key": "mcp.policy", "value": "{bad"}))
        self.assertEqual(chat_write.validate_values("setting_upsert", {"key": "mcp.policy", "value": "{}"}), [])
        # 不带 form 的统计时区非法值仍由表单预校验拦截
        response = await self.client.post(
            "/api/change/plan",
            json={"ops": [{"op": "setting.upsert", "key": "usage.day_offset", "value": "+99:00"}]},
        )
        body = self.assert_invalid_response(response, "setting_upsert")
        self.assertIn("value", self.error_fields(body))
        self.assertEqual(self.plans, {})

    async def test_hist_mcp_policy_skipped_by_plan_form_errors(self):
        self.assertEqual(
            _plan_form_errors({}, [{"op": "setting.upsert", "key": "mcp.policy", "value": "{bad"}]),
            [],
            "mcp.policy 仍交 validate_v12_ops 与网关校验，不经过表单预校验",
        )

    async def test_hist_validate_v12_ops_candidate_endpoint_existence(self):
        base = dict(
            registry_db=str(self.registry),
            keys_db=str(self.keys),
            admin_db=str(self.admin),
            usage_db=str(self.usage),
        )
        ok_op = {"op": "setting.upsert", "key": "routing.policy", "value": json.dumps({"candidate_order": ["e1"]})}
        missing_op = {"op": "setting.upsert", "key": "routing.policy", "value": json.dumps({"candidate_order": ["missing"]})}
        self.assertIsNone(REAL_VALIDATE_V12_OPS([ok_op], **base))
        problem = REAL_VALIDATE_V12_OPS([missing_op], **base)
        self.assertIsNotNone(problem)
        self.assertIn("候选顺序里的接入点不存在：missing", str(problem))

    async def test_hist_routing_policy_route_shape_unchanged(self):
        self.role = "platform_admin"
        response = await self.client.get("/api/routing-policy")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        for key in ("sampled_at", "available", "routing", "timing", "circuit", "raw", "endpoints"):
            self.assertIn(key, body, "路由策略接口缺少既有字段 " + key)
        self.assertTrue(body["available"])
        self.assertEqual(body["routing"], ROUTING_SETTINGS["routing.policy"])
        self.assertEqual(body["timing"], ROUTING_SETTINGS["upstream.timing"])
        self.assertEqual(body["circuit"], ROUTING_SETTINGS["circuit.policy"])
        endpoint = body["endpoints"][0]
        self.assertEqual(set(endpoint), {"id", "provider_id", "model_name", "native_format", "priority", "enabled"})
        self.role = "internal_readonly"
        self.assertEqual((await self.client.get("/api/routing-policy")).status_code, 200)
        self.role = "platform_admin"

    async def test_hist_gateway_status_keeps_routing_timing_circuit_categories(self):
        def fake_gateway_json(_method, path):
            if path == "/admin/version":
                return {
                    "version": "0.2.2", "build_commit": "abc123", "started_at": "2026-12-31T00:00:00Z", "uptime_seconds": 1,
                }, None
            if path == "/admin/snapshot":
                return {
                    "in_sync": False,
                    "changed_categories": ["routing", "timing", "circuit"],
                    "endpoint_count": 1,
                    "db_endpoint_count": 2,
                    "content_hash": "loaded-hash",
                    "db_content_hash": "db-hash",
                    "loaded_at": "2026-12-31T00:00:00Z",
                    "db_sampled_at": "2026-12-31T00:00:01Z",
                }, None
            raise AssertionError("unexpected gateway path " + path)

        with mock.patch.object(chat_tools, "_gateway_json", side_effect=fake_gateway_json):
            result = chat_tools.dispatch("gateway_status", {})
        self.assertTrue(result.get("ok"), result)
        self.assertIs(result["snapshot"]["needs_reload"], True)
        self.assertEqual(result["snapshot"]["changed_categories"], ["routing", "timing", "circuit"])

    def test_hist_existing_write_kinds_still_registered(self):
        for kind in ("setting_upsert", "mcp_policy_update", "mcp_credential_set", "mcp_credential_remove", "quota_upsert"):
            with self.subTest(kind=kind):
                self.assertIn(kind, WRITE_KIND_ORDER)
                self.assertIn(kind, chat_write.WRITE_KINDS)
                self.assertIn(kind, perm.WRITE_KIND_ACTIONS)
                self.assertEqual(chat_write.form_spec(kind, {})["action"], "plan_" + kind)


if __name__ == "__main__":
    unittest.main()
