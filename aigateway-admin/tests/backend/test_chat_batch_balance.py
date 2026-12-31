"""#184 对话批量查询接入方余额：测试方案与失败测试（实现缺失时为 RED）。

覆盖：
- AC-1 页面批量接口：子集查询、逐项与汇总、失败/不支持项时间（queried_at）、
  不支持类零上游、无权限 403 且零上游、与对话工具结果一致；
- AC-2 对话线：query_provider_balances 契约（入参校验/去重保序/refresh/字段/
  文案/错误/权限/A2UI/脱敏）、list_provider_balances 按 #191 自动刷新、
  SYSTEM_PROMPT 统一句、工具有限声明不写死计数、对话全链路与无权限拒绝。

只写测试与夹具，不改实现。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.system import provider_balance
from tests.backend.test_chat_error_closing import (
    ChatErrorClosingBase,
    _reply,
    _sse_events,
    _tool_calls,
)

PRESETS = [
    {
        "preset_id": "deepseek",
        "name": "DeepSeek",
        "balance": {
            "status": "supported",
            "adapter": "deepseek_balance",
            "parser_version": 1,
            "experimental": False,
        },
    },
    {
        "preset_id": "exp",
        "name": "Experimental",
        "balance": {
            "status": "supported",
            "adapter": "exp_quota",
            "parser_version": 1,
            "experimental": True,
        },
    },
    {
        "preset_id": "openai",
        "name": "OpenAI",
        "balance": {"status": "unsupported", "reason": "requires_admin_key"},
    },
    {"preset_id": "nobalance", "name": "No Balance"},
    {
        "preset_id": "weird",
        "name": "Weird",
        "balance": {"status": "unsupported", "reason": "mystery_reason"},
    },
]

CONTRACT_PROVIDERS = [
    ("a-ok", "接入方 A", 1, "deepseek"),
    ("b-openai", "接入方 B", 1, "openai"),
    ("c-exp", "接入方 C", 1, "exp"),
    ("d-nobalance", "接入方 D", 1, "nobalance"),
    ("e-ok", "接入方 E", 1, "deepseek"),
    ("f-weird", "接入方 F", 1, "weird"),
    ("g-ghost", "接入方 G", 1, "ghost"),
]

REFRESH_PROVIDERS = [
    ("badtime", "坏时间", 1, "deepseek"),
    ("disabled-stale", "停用过期", 0, "deepseek"),
    ("exp-stale", "实验过期", 1, "exp"),
    ("fresh", "新鲜", 1, "deepseek"),
    ("ghost", "未知模板", 1, "ghost"),
    ("missing", "无快照", 1, "deepseek"),
    ("openai", "不支持", 1, "openai"),
    ("stale", "过期", 1, "deepseek"),
]

LEAK_SENTINEL = "sk-SENTINEL-184-never-leak"
UPSTREAM_SENTINEL = "https://upstream-secret-184.example"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _registry(path: str | Path, rows: list[tuple[str, str, int, str | None]]) -> None:
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE IF EXISTS providers")
    conn.execute(
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
        " credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1, type TEXT)"
    )
    for provider_id, name, enabled, ptype in rows:
        conn.execute(
            "INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES (?,?,?,?,?)",
            (provider_id, name, "REF", enabled, ptype),
        )
    conn.commit()
    conn.close()


def _insert_snapshot(
    db_path: str,
    *,
    snapshot_id: str,
    provider_id: str,
    fetched_at: str,
    status: str = "ok",
    preset_id: str | None = "deepseek",
    error_code: str | None = None,
) -> None:
    payload = {"balance": {"items": []}, "quota": {"pools": []}}
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO provider_balance_snapshots"
            "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at, cached, error_code, payload_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                snapshot_id,
                provider_id,
                preset_id,
                "deepseek_balance",
                status,
                fetched_at,
                fetched_at,
                0,
                error_code,
                json.dumps(payload, ensure_ascii=False),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _snapshot_rows(db_path: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT provider_id, status, fetched_at FROM provider_balance_snapshots"
                " ORDER BY fetched_at, id"
            )
        ]
    finally:
        conn.close()


def _ok_envelope(
    provider_id: str,
    *,
    preset_id: str = "deepseek",
    fetched_at: str | None = None,
    experimental: bool = False,
    **extra,
) -> dict:
    envelope = {
        "provider_id": provider_id,
        "preset_id": preset_id,
        "ok": True,
        "status": "ok",
        "adapter": "deepseek_balance",
        "parser_version": 1,
        "experimental": experimental,
        "fetched_at": fetched_at or _iso(_now()),
        "cached": False,
        "balance": {
            "items": [
                {
                    "type": "wallet",
                    "currency": "CNY",
                    "remaining": "12.34",
                    "total": "20.00",
                    "unlimited": False,
                    "available": True,
                }
            ]
        },
        "quota": {"pools": []},
        "reason": None,
        "error": None,
        "upstream_status": None,
        "api_key": LEAK_SENTINEL,
        "upstream_url": UPSTREAM_SENTINEL,
    }
    envelope.update(extra)
    return envelope


class BalanceToolBase(unittest.TestCase):
    provider_rows = CONTRACT_PROVIDERS

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin_db = str(root / "admin.db")
        self.registry_path = root / "registry.db"
        AuthStore(self.admin_db).initialize()
        _registry(self.registry_path, self.provider_rows)
        self.types = {row[0]: row[3] for row in self.provider_rows}
        self.presets_patcher = mock.patch.object(
            provider_balance, "load_gateway_presets", return_value=PRESETS
        )
        self.gateway_patcher = mock.patch.object(
            provider_balance, "_gateway_call", side_effect=self._default_gateway
        )
        self.presets_mock = self.presets_patcher.start()
        self.gateway_mock = self.gateway_patcher.start()
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", self.admin_db),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry_path)),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:9"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-token"),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.gateway_patcher.stop()
        self.presets_patcher.stop()
        self.tmp.cleanup()

    def _default_gateway(self, provider_id: str, **kwargs):
        ptype = self.types.get(provider_id, "deepseek")
        return (
            _ok_envelope(
                provider_id,
                preset_id=ptype,
                experimental=(ptype == "exp"),
            ),
            None,
        )

    def _set_gateway(self, side_effect):
        self.gateway_patcher.stop()
        self.gateway_patcher = mock.patch.object(
            provider_balance, "_gateway_call", side_effect=side_effect
        )
        self.gateway_mock = self.gateway_patcher.start()

    def _write_registry(self, rows) -> None:
        _registry(self.registry_path, rows)
        self.types = {row[0]: row[3] for row in rows}


class QueryProviderBalancesContractTests(BalanceToolBase):
    # ─── AC-2：query_provider_balances 契约 ─────────────────────────────────

    def test_ac2_query_provider_balances_contract_fields_and_fallbacks(self):
        def gateway(provider_id: str, **kwargs):
            if provider_id == "e-ok":
                return {"error": "balance_timeout"}, 502
            ptype = self.types.get(provider_id, "deepseek")
            return _ok_envelope(provider_id, preset_id=ptype), None

        self._set_gateway(gateway)
        result = chat_tools.dispatch(
            "query_provider_balances",
            {
                "provider_ids": [
                    "a-ok",
                    "b-openai",
                    "c-exp",
                    "d-nobalance",
                    "e-ok",
                    "f-weird",
                    "g-ghost",
                    "missing-provider",
                    "a-ok",
                ]
            },
        )
        self.assertTrue(result.get("ok"), result)
        self.assertIs(result.get("refresh"), False)
        self.assertIn("queried_at", result)
        self.assertEqual(
            result["summary"], {"total": 8, "ok": 2, "unsupported": 4, "error": 2}
        )
        items = result["results"]
        self.assertEqual(
            [item["provider_id"] for item in items],
            ["a-ok", "b-openai", "c-exp", "d-nobalance", "e-ok", "f-weird", "g-ghost", "missing-provider"],
        )
        by_id = {item["provider_id"]: item for item in items}
        # 成功/不支持项含 preset_id；失败项与不存在项不含 preset_id
        self.assertEqual(by_id["a-ok"]["preset_id"], "deepseek")
        self.assertEqual(by_id["b-openai"]["preset_id"], "openai")
        self.assertEqual(by_id["c-exp"]["preset_id"], "exp")
        self.assertNotIn("preset_id", by_id["e-ok"])
        self.assertNotIn("preset_id", by_id["missing-provider"])
        for field in (
            "provider_id", "provider_name", "enabled", "preset_id", "ok", "status",
            "adapter", "parser_version", "experimental", "fetched_at", "cached",
            "balance", "quota", "reason", "upstream_status", "history_recorded",
        ):
            self.assertIn(field, by_id["a-ok"], field)
        self.assertIn("reason_text", by_id["b-openai"])
        self.assertTrue(by_id["b-openai"]["reason_text"])
        self.assertEqual(
            by_id["b-openai"]["reason_text"], provider_balance.ERROR_TEXT["requires_admin_key"]
        )
        self.assertEqual(
            by_id["f-weird"]["reason_text"], "不支持查询上游余额（mystery_reason）"
        )
        self.assertEqual(
            by_id["g-ghost"]["reason_text"], provider_balance.ERROR_TEXT["unknown_preset"]
        )
        # 失败项：无 preset_id，含 error_text；未收录错误码走页面一致兜底
        self.assertEqual(by_id["e-ok"]["status"], "error")
        self.assertEqual(by_id["e-ok"]["error"], "balance_timeout")
        self.assertEqual(
            by_id["e-ok"]["error_text"], provider_balance.ERROR_TEXT["balance_timeout"]
        )
        # provider_not_found 文案
        self.assertEqual(by_id["missing-provider"]["error"], "provider_not_found")
        self.assertEqual(
            by_id["missing-provider"]["error_text"],
            provider_balance.ERROR_TEXT["provider_not_found"],
        )
        self.assertEqual(by_id["missing-provider"]["error_text"], "没有这个接入方")
        # 不支持/不存在/失败均不调上游；只为支持类真实调用
        called = {call.args[0] for call in self.gateway_mock.call_args_list}
        self.assertEqual(called, {"a-ok", "c-exp", "e-ok"})
        for call in self.gateway_mock.call_args_list:
            self.assertIs(call.kwargs.get("refresh"), False)
        # 脱敏：原始信封里的密钥/上游地址不出现在工具结果
        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(LEAK_SENTINEL, blob)
        self.assertNotIn(UPSTREAM_SENTINEL, blob)
        # 真实上游成功/失败各写快照；不支持与不存在不写
        rows = _snapshot_rows(self.admin_db)
        self.assertEqual(
            sorted((row["provider_id"], row["status"]) for row in rows),
            [("a-ok", "ok"), ("c-exp", "ok"), ("e-ok", "error")],
        )

    def test_ac2_query_provider_balances_unknown_error_code_fallback(self):
        def gateway(provider_id: str, **kwargs):
            return {"error": "mystery_failure"}, 502

        self._set_gateway(gateway)
        result = chat_tools.dispatch("query_provider_balances", {"provider_ids": ["a-ok"]})
        self.assertTrue(result.get("ok"), result)
        item = result["results"][0]
        self.assertEqual(item["error"], "mystery_failure")
        self.assertEqual(item["error_text"], "余额查询失败（mystery_failure）")
        self.assertNotIn("preset_id", item)

    def test_ac2_query_provider_balances_refresh_and_gateway_status_field(self):
        def gateway(provider_id: str, **kwargs):
            if provider_id == "e-ok":
                return {"error": "gateway_http_error", "gateway_status": 502}, 502
            return _ok_envelope(provider_id, preset_id=self.types.get(provider_id, "deepseek")), None

        self._set_gateway(gateway)
        result = chat_tools.dispatch(
            "query_provider_balances", {"provider_ids": ["a-ok", "e-ok"], "refresh": True}
        )
        self.assertTrue(result.get("ok"), result)
        self.assertIs(result.get("refresh"), True)
        self.assertEqual(
            self.gateway_mock.call_args_list[0].kwargs.get("refresh"), True
        )
        by_id = {item["provider_id"]: item for item in result["results"]}
        self.assertEqual(by_id["e-ok"]["gateway_status"], 502)
        self.assertEqual(
            by_id["e-ok"]["error_text"], provider_balance.ERROR_TEXT["gateway_http_error"]
        )

    def test_ac2_query_provider_balances_omitted_and_string_ids_normalized(self):
        calls = []

        def fake(provider_ids=None, refresh=False, **kwargs):
            calls.append((provider_ids, refresh, kwargs))
            return 200, {
                "ok": True,
                "queried_at": "2026-12-31T00:00:00Z",
                "summary": {"total": 0, "ok": 0, "unsupported": 0, "error": 0},
                "results": [],
            }

        with mock.patch.object(provider_balance, "query_balances", side_effect=fake):
            for args, expected_ids, expected_refresh in (
                ({}, None, False),
                ({"provider_ids": ""}, None, False),
                ({"provider_ids": "e-ok,a-ok,e-ok"}, ["e-ok", "a-ok"], False),
                ({"provider_ids": ["e-ok", "a-ok", "e-ok"]}, ["e-ok", "a-ok"], False),
                ({"provider_ids": ["a-ok"], "refresh": True}, ["a-ok"], True),
            ):
                calls.clear()
                result = chat_tools.dispatch("query_provider_balances", args)
                self.assertTrue(result.get("ok"), (args, result))
                self.assertEqual(len(calls), 1, args)
                sent_ids, sent_refresh, kwargs = calls[0]
                if expected_ids is None:
                    self.assertIsNone(sent_ids, args)
                else:
                    self.assertEqual(sent_ids, expected_ids, args)
                self.assertIs(sent_refresh, expected_refresh, args)
                self.assertEqual(kwargs.get("registry_db"), str(self.registry_path), args)
                self.assertEqual(kwargs.get("admin_db"), self.admin_db, args)
                self.assertEqual(kwargs.get("gateway_base_url"), "http://127.0.0.1:9", args)
                self.assertEqual(kwargs.get("admin_token"), "gw-token", args)

    def test_ac2_query_provider_balances_validation_and_errors(self):
        with mock.patch.object(
            provider_balance, "query_balances", side_effect=AssertionError("不应调用查询函数")
        ) as query_mock:
            for args in (
                {"provider_ids": {"x": 1}},
                {"provider_ids": 42},
                {"refresh": "yes"},
                {"refresh": 1},
                {"refresh": 0},
            ):
                result = chat_tools.dispatch("query_provider_balances", args)
                self.assertFalse(result.get("ok"), args)
                self.assertTrue(result.get("error"), args)
                if "refresh" in args:
                    self.assertRegex(result["error"], r"refresh|布尔")
                else:
                    self.assertRegex(result["error"], r"provider_ids|接入方编号")
            query_mock.assert_not_called()

        # 空数组/非法编号/超限 -> invalid_provider_ids 中文文案
        for bad_ids in ([], ["BAD ID"], ["a"] * 101, "BAD ID"):
            result = chat_tools.dispatch("query_provider_balances", {"provider_ids": bad_ids})
            self.assertFalse(result.get("ok"), bad_ids)
            self.assertEqual(
                result["error"], provider_balance.ERROR_TEXT["invalid_provider_ids"], bad_ids
            )
            self.assertNotIn(
                result["error"], ("invalid_provider_ids",), bad_ids
            )

        # 登记库不可读
        broken = Path(self.tmp.name) / "broken.db"
        broken.write_text("not a sqlite database", encoding="utf-8")
        with mock.patch.object(main, "REGISTRY_DB", str(broken)), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            result = chat_tools.dispatch("query_provider_balances", {"provider_ids": ["a-ok"]})
        self.assertFalse(result.get("ok"))
        self.assertEqual(result["error"], provider_balance.ERROR_TEXT["registry_unreadable"])
        gateway.assert_not_called()

        # 未配置网关令牌
        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            result = chat_tools.dispatch("query_provider_balances", {"provider_ids": ["a-ok"]})
        self.assertFalse(result.get("ok"))
        self.assertEqual(
            result["error"], provider_balance.ERROR_TEXT["admin_token_not_configured"]
        )
        gateway.assert_not_called()

    def test_ac2_query_provider_balances_summary_precedes_results_for_truncation(self):
        many_results = [
            {
                "provider_id": "p%03d" % index,
                "provider_name": "P%03d" % index,
                "enabled": True,
                "ok": True,
                "status": "ok",
                "error": "balance_timeout",
            }
            for index in range(120)
        ]
        payload = {
            "ok": True,
            "queried_at": "2026-12-31T00:00:00Z",
            "summary": {"total": 120, "ok": 0, "unsupported": 0, "error": 120},
            "results": many_results,
        }
        with mock.patch.object(provider_balance, "query_balances", return_value=(200, payload)):
            result = chat_tools.dispatch("query_provider_balances", {})
        self.assertTrue(result.get("ok"), result)
        keys = list(result.keys())
        self.assertLess(keys.index("queried_at"), keys.index("results"))
        self.assertLess(keys.index("summary"), keys.index("results"))
        first_chunk = json.dumps(result, ensure_ascii=False)[:4000]
        self.assertIn('"summary"', first_chunk)
        self.assertIn('"queried_at"', first_chunk)
        self.assertIn('"refresh"', first_chunk)

    def test_ac2_query_provider_balances_declaration_and_permissions(self):
        self.assertIn("query_provider_balances", perm.READ_TOOL_ACTIONS)
        self.assertEqual(perm.READ_TOOL_ACTIONS["query_provider_balances"], "provider_balance.read")
        self.assertEqual(perm.tool_action("query_provider_balances"), "provider_balance.read")
        declarations = {item["name"]: item for item in chat_tools.DECLARATIONS}
        self.assertIn("query_provider_balances", declarations)
        decl = declarations["query_provider_balances"]
        self.assertIn("provider_ids", decl.get("properties", {}))
        self.assertIn("refresh", decl.get("properties", {}))
        self.assertEqual(decl["properties"]["refresh"].get("type"), "boolean")
        self.assertFalse(decl.get("required"))
        self.assertIn("批量", decl["summary"])

        for role in perm.INTERNAL_ROLES:
            names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            self.assertIn("query_provider_balances", names, role)
            self.assertTrue(
                chat_routes._tool_allowed(role, "query_provider_balances", {}), role
            )
        for role in ("internal_member", "org_admin", "org_member", "machine"):
            names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            self.assertNotIn("query_provider_balances", names, role)
            self.assertFalse(
                chat_routes._tool_allowed(role, "query_provider_balances", {}), role
            )
            with mock.patch.object(
                provider_balance, "query_balances", side_effect=AssertionError("越权不应查询")
            ) as query_mock:
                denied = chat_routes.run_tool(
                    "query_provider_balances", {}, role=role
                )
            self.assertFalse(denied.get("ok"), role)
            self.assertIn("权限", str(denied.get("error")), role)
            query_mock.assert_not_called()

    def test_ac2_query_provider_balances_a2ui_summary_table_and_truncation(self):
        result = {
            "ok": True,
            "queried_at": "2026-12-31T12:00:00Z",
            "refresh": False,
            "summary": {"total": 5, "ok": 1, "unsupported": 2, "error": 2},
            "results": [
                {
                    "provider_id": "a-ok",
                    "provider_name": "DeepSeek 主号",
                    "enabled": True,
                    "preset_id": "deepseek",
                    "ok": True,
                    "status": "ok",
                    "experimental": True,
                    "fetched_at": "2026-12-30T12:00:00Z",
                    "cached": False,
                    "balance": {
                        "items": [
                            {
                                "type": "wallet",
                                "currency": "CNY",
                                "remaining": "12.34",
                                "total": "20.00",
                                "unlimited": False,
                            }
                        ]
                    },
                    "quota": {"pools": []},
                    "reason": None,
                    "reason_text": None,
                    "error": None,
                    "error_text": None,
                },
                {
                    "provider_id": "b-openai",
                    "provider_name": "OpenAI",
                    "enabled": True,
                    "preset_id": "openai",
                    "ok": True,
                    "status": "unsupported",
                    "reason": "requires_admin_key",
                    "reason_text": "需要管理员密钥才能查询",
                    "fetched_at": None,
                },
                {
                    "provider_id": "f-weird",
                    "provider_name": "Weird",
                    "enabled": True,
                    "preset_id": "weird",
                    "ok": True,
                    "status": "unsupported",
                    "reason": "mystery_reason",
                    "reason_text": "不支持查询上游余额（mystery_reason）",
                    "fetched_at": None,
                },
                {
                    "provider_id": "e-ok",
                    "provider_name": "接入方 E",
                    "enabled": True,
                    "ok": False,
                    "status": "error",
                    "error": "balance_timeout",
                    "error_text": "上游余额接口超时",
                    "fetched_at": None,
                },
                {
                    "provider_id": "missing-provider",
                    "name": "不存在",
                    "ok": False,
                    "status": "error",
                    "error": "provider_not_found",
                    "error_text": "没有这个接入方",
                },
            ],
        }
        blocks, notes = chat_a2ui.blocks_for_tool("query_provider_balances", result, "t1")
        kept, diagnostics = chat_a2ui.sanitize_components(blocks)
        self.assertEqual(diagnostics, [])
        texts = [block for block in kept if block["component"] == "Text"]
        self.assertTrue(
            any(block.get("text") == "共 5 项 · 成功 1 · 不支持 2 · 失败 2" for block in texts),
            texts,
        )
        tables = [block for block in kept if block["component"] == "Table"]
        self.assertEqual(len(tables), 1)
        table = tables[0]
        self.assertEqual(len(table["columns"]), 4)
        self.assertEqual(table["columns"][0], "接入方")
        self.assertEqual(table["columns"][1], "状态")
        self.assertTrue(
            "结果" in table["columns"][2] or "原因" in table["columns"][2],
            table["columns"],
        )
        self.assertEqual(table["columns"][3], "最近查询时间")
        self.assertEqual(len(table["rows"]), 5)
        def row_with(*needles):
            for row in table["rows"]:
                joined = " ".join(str(cell) for cell in row)
                if any(needle in joined for needle in needles):
                    return row
            self.fail("找不到表格行：" + repr(needles))

        ok_row = row_with("DeepSeek", "a-ok")
        self.assertIn("12.34", ok_row[2])
        self.assertIn("实验性支持", ok_row[2])
        self.assertIn("2026-12-30", ok_row[3])
        unsupported_row = row_with("OpenAI", "b-openai")
        self.assertIn("需要管理员密钥才能查询", unsupported_row[2])
        self.assertIn("没有调用上游", unsupported_row[2])
        self.assertIn("2026-12-31", unsupported_row[3])
        weird_row = row_with("Weird", "f-weird")
        self.assertIn("不支持查询上游余额（mystery_reason）", weird_row[2])
        error_row = row_with("接入方 E", "e-ok")
        self.assertIn("上游余额接口超时", error_row[2])
        self.assertIn("2026-12-31", error_row[3])
        missing_row = row_with("不存在", "missing-provider")
        self.assertIn("没有这个接入方", missing_row[2])

        many = dict(result)
        many["results"] = [
            {
                "provider_id": "p%03d" % index,
                "provider_name": "P%03d" % index,
                "enabled": True,
                "preset_id": "deepseek",
                "ok": True,
                "status": "ok",
                "experimental": False,
                "fetched_at": "2026-12-31T00:00:00Z",
                "balance": {"items": []},
                "quota": {"pools": []},
            }
            for index in range(55)
        ]
        many["summary"] = {"total": 55, "ok": 55, "unsupported": 0, "error": 0}
        blocks, notes = chat_a2ui.blocks_for_tool("query_provider_balances", many, "t2")
        kept, diagnostics = chat_a2ui.sanitize_components(blocks)
        table = next(block for block in kept if block["component"] == "Table")
        self.assertLessEqual(len(table["rows"]), 50)
        self.assertTrue(
            table.get("truncated") is True
            or any("50" in item for item in diagnostics)
            or any("50" in item for item in notes),
            (table.get("truncated"), diagnostics, notes),
        )


class ListProviderBalancesAutoRefreshTests(BalanceToolBase):
    provider_rows = REFRESH_PROVIDERS

    def setUp(self) -> None:
        super().setUp()
        now = _now()
        _insert_snapshot(
            self.admin_db,
            snapshot_id="s-fresh",
            provider_id="fresh",
            fetched_at=_iso(now - timedelta(seconds=60)),
        )
        stale_at = _iso(now - timedelta(seconds=400))
        _insert_snapshot(
            self.admin_db,
            snapshot_id="s-stale",
            provider_id="stale",
            fetched_at=stale_at,
        )
        _insert_snapshot(
            self.admin_db,
            snapshot_id="s-exp",
            provider_id="exp-stale",
            fetched_at=stale_at,
            preset_id="exp",
        )
        _insert_snapshot(
            self.admin_db,
            snapshot_id="s-badtime",
            provider_id="badtime",
            fetched_at="not-a-time",
        )
        _insert_snapshot(
            self.admin_db,
            snapshot_id="s-disabled",
            provider_id="disabled-stale",
            fetched_at=stale_at,
        )

    def test_ac2_list_provider_balances_auto_refreshes_missing_and_stale_supported(self):
        started = _now()
        result = chat_tools.dispatch("list_provider_balances", {})
        self.assertTrue(result.get("ok"), result)
        self.assertIn("providers", result)
        self.assertEqual(len(result["providers"]), 8)
        refresh = result.get("refresh")
        self.assertIsInstance(refresh, dict, result)
        self.assertEqual(
            set(refresh.keys()),
            {"attempted", "stale_provider_ids", "ok", "error"},
        )
        self.assertIs(refresh["attempted"], True)
        self.assertEqual(
            set(refresh["stale_provider_ids"]),
            {"badtime", "disabled-stale", "exp-stale", "missing", "stale"},
        )
        self.assertIs(refresh["ok"], True)
        self.assertFalse(refresh["error"])
        called = {call.args[0] for call in self.gateway_mock.call_args_list}
        self.assertEqual(
            called, {"badtime", "disabled-stale", "exp-stale", "missing", "stale"}
        )
        for call in self.gateway_mock.call_args_list:
            self.assertIs(call.kwargs.get("refresh"), False)
        # 不支持类与未知模板零上游请求
        self.assertNotIn("openai", called)
        self.assertNotIn("ghost", called)
        self.assertNotIn("fresh", called)
        # 不支持/未知仍保留在结果中且无刷新快照
        by_id = {row["provider_id"]: row for row in result["providers"]}
        self.assertEqual(by_id["openai"]["support"], "unsupported")
        self.assertEqual(by_id["ghost"]["support"], "unsupported")
        # 重读后缺失/过期项看到刷新后的新快照
        rows = _snapshot_rows(self.admin_db)
        refreshed = [row for row in rows if row["fetched_at"] >= _iso(started - timedelta(seconds=2))]
        self.assertEqual(
            {row["provider_id"] for row in refreshed},
            {"badtime", "disabled-stale", "exp-stale", "missing", "stale"},
        )
        for provider_id in ("stale", "missing", "badtime", "exp-stale", "disabled-stale"):
            self.assertEqual(by_id[provider_id]["latest_status"], "ok")
            self.assertIn("fetched_at", by_id[provider_id])
            self.assertIsNotNone(by_id[provider_id]["fetched_at"])

    def test_ac2_list_provider_balances_fresh_unsupported_and_unknown_no_upstream(self):
        self._write_registry(
            [
                ("fresh", "新鲜", 1, "deepseek"),
                ("openai", "不支持", 1, "openai"),
                ("ghost", "未知模板", 1, "ghost"),
            ]
        )
        result = chat_tools.dispatch("list_provider_balances", {})
        self.assertTrue(result.get("ok"), result)
        self.assertIn("refresh", result, result)
        self.gateway_mock.assert_not_called()
        refresh = result["refresh"]
        self.assertIs(refresh["attempted"], False)
        self.assertEqual(refresh["stale_provider_ids"], [])
        self.assertIs(refresh["ok"], True)
        self.assertFalse(refresh["error"])
        self.assertEqual(
            {row["provider_id"]: row["support"] for row in result["providers"]},
            {"fresh": "supported", "openai": "unsupported", "ghost": "unsupported"},
        )

    def test_ac2_list_provider_balances_provider_ids_scope(self):
        result = chat_tools.dispatch(
            "list_provider_balances", {"provider_ids": ["fresh", "stale"]}
        )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(
            [row["provider_id"] for row in result["providers"]], ["fresh", "stale"]
        )
        self.assertIn("refresh", result, result)
        self.assertEqual(result["refresh"]["stale_provider_ids"], ["stale"])
        self.assertEqual(
            [call.args[0] for call in self.gateway_mock.call_args_list], ["stale"]
        )

    def test_ac2_list_provider_balances_presets_unavailable_no_refresh(self):
        self.presets_patcher.stop()
        self.presets_patcher = mock.patch.object(
            provider_balance, "load_gateway_presets", side_effect=RuntimeError("down")
        )
        self.presets_patcher.start()
        try:
            result = chat_tools.dispatch("list_provider_balances", {})
        finally:
            self.presets_patcher.stop()
            self.presets_patcher = mock.patch.object(
                provider_balance, "load_gateway_presets", return_value=PRESETS
            )
            self.presets_patcher.start()
        self.assertTrue(result.get("ok"), result)
        self.assertIn("refresh", result, result)
        self.gateway_mock.assert_not_called()
        self.assertIs(result["refresh"]["attempted"], False)
        self.assertEqual(result["refresh"]["stale_provider_ids"], [])
        self.assertTrue(all(row["support"] == "unknown" for row in result["providers"]))

    def test_ac2_list_provider_balances_no_force_refresh_and_declaration(self):
        declarations = {item["name"]: item for item in chat_tools.DECLARATIONS}
        decl = declarations["list_provider_balances"]
        self.assertNotIn("refresh", decl.get("properties", {}))
        summary = decl["summary"]
        self.assertIn("刷新", summary)
        self.assertTrue(
            any(word in summary for word in ("5 分钟", "过期", "缺失")),
            summary,
        )
        self.assertNotIn("不调用上游", summary)
        self.assertNotIn("不写快照", summary)
        # 即便调用方传 refresh=true 也不触发强制刷新（工具不提供该参数）
        result = chat_tools.dispatch(
            "list_provider_balances", {"provider_ids": ["fresh"], "refresh": True}
        )
        self.assertTrue(result.get("ok"), result)
        self.assertIn("refresh", result, result)
        self.gateway_mock.assert_not_called()
        self.assertIs(result["refresh"]["attempted"], False)
        if "note" in result:
            self.assertIn("刷新", result["note"])
            self.assertNotIn("不触发上游刷新", result["note"])

    def test_ac2_list_provider_balances_chunks_stale_ids_by_100(self):
        rows = [(f"p{index:03d}", f"P{index:03d}", 1, "deepseek") for index in range(101)]
        self._write_registry(rows)
        calls = []

        def fake_query(provider_ids=None, refresh=False, **kwargs):
            ids = list(provider_ids) if isinstance(provider_ids, (list, tuple)) else []
            calls.append((ids, refresh))
            return 200, {
                "ok": True,
                "queried_at": _iso(_now()),
                "summary": {"total": len(ids), "ok": len(ids), "unsupported": 0, "error": 0},
                "results": [],
            }

        with mock.patch.object(provider_balance, "query_balances", side_effect=fake_query):
            result = chat_tools.dispatch("list_provider_balances", {})
        self.assertTrue(result.get("ok"), result)
        self.assertEqual([len(item[0]) for item in calls], [100, 1])
        for _ids, refresh in calls:
            self.assertIs(refresh, False)
        flattened = [provider_id for ids, _refresh in calls for provider_id in ids]
        self.assertEqual(flattened, [f"p{index:03d}" for index in range(101)])
        self.assertEqual(result["refresh"]["stale_provider_ids"], flattened)
        self.assertIs(result["refresh"]["ok"], True)

    def test_ac2_list_provider_balances_refresh_failure_keeps_first_read(self):
        stale_before = next(
            row for row in _snapshot_rows(self.admin_db) if row["provider_id"] == "stale"
        )["fetched_at"]
        with mock.patch.object(
            provider_balance,
            "latest_balances",
            wraps=provider_balance.latest_balances,
        ) as latest_mock, mock.patch.object(
            provider_balance,
            "query_balances",
            return_value=(503, {"ok": False, "error": "gateway_unreachable"}),
        ):
            result = chat_tools.dispatch("list_provider_balances", {})
        self.assertTrue(result.get("ok"), result)
        self.assertIn("refresh", result, result)
        refresh = result["refresh"]
        self.assertIs(refresh["attempted"], True)
        self.assertIs(refresh["ok"], False)
        self.assertEqual(
            refresh["error"], provider_balance.ERROR_TEXT["gateway_unreachable"]
        )
        self.assertEqual(latest_mock.call_count, 1)
        by_id = {row["provider_id"]: row for row in result["providers"]}
        self.assertEqual(by_id["stale"]["fetched_at"], stale_before)
        self.assertEqual(
            next(
                row for row in _snapshot_rows(self.admin_db) if row["provider_id"] == "stale"
            )["fetched_at"],
            stale_before,
        )


class SystemPromptAndToolCountTests(unittest.TestCase):
    def test_ac2_system_prompt_unified_balance_tool_division(self):
        prompt = chat_routes.SYSTEM_PROMPT
        self.assertIn("list_provider_balances", prompt)
        self.assertIn("query_provider_balances", prompt)
        self.assertIn("list_provider_balance_history", prompt)
        self.assertRegex(prompt, r"query_provider_balance(?!s)")
        for phrase in ("查询最新快照", "按规则刷新", "单个查询", "批量查询", "历史趋势"):
            self.assertIn(phrase, prompt)
        self.assertIn("余额", prompt)
        self.assertIn("套餐额度", prompt)

    def test_ac2_tool_inventory_relative_assertions(self):
        names = [item["name"] for item in chat_tools.DECLARATIONS]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(chat_tools.READ_TOOLS), len(chat_tools.DECLARATIONS))
        new_tools = {"query_provider_balances"}
        self.assertTrue(new_tools <= set(names), names)
        for role in perm.INTERNAL_ROLES:
            schemas = chat_routes._tool_schemas(role)
            schema_names = {item["function"]["name"] for item in schemas}
            for name in new_tools:
                self.assertIn(name, schema_names, role)
            expected_read = {
                item["function"]["name"]
                for item in chat_tools.tool_schemas()
                if perm.evaluate(
                    role, perm.READ_TOOL_ACTIONS.get(item["function"]["name"], "")
                ).allowed
                and (
                    item["function"]["name"] != "list_auth_events"
                    or perm.audit_filter_for(role) is None
                )
            }
            self.assertTrue(expected_read <= schema_names, (role, expected_read - schema_names))
        readonly = {item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")}
        self.assertIn("query_provider_balances", readonly)
        self.assertFalse(any(name.startswith("propose_") for name in readonly))


class PageAndChatIntegrationTests(ChatErrorClosingBase):
    """AC-1 页面接口与 AC-2 对话全链路（SSE）+ 无权限双线拒绝与零副作用。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "INSERT OR IGNORE INTO providers VALUES ('a-ok','接入方 A','REF',1,'deepseek');"
            "INSERT OR IGNORE INTO providers VALUES ('b-openai','接入方 B','REF',1,'openai');"
            "INSERT OR IGNORE INTO providers VALUES ('c-exp','接入方 C','REF',1,'exp');"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS usage_events (request_id TEXT, ts TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER);"
            "INSERT OR IGNORE INTO usage_events VALUES ('usage-184-baseline','2026-12-31T00:00:00Z',200,1,1);"
        )
        conn.commit()
        conn.close()
        self.types = {"a-ok": "deepseek", "b-openai": "openai", "c-exp": "exp", "deepseek": "deepseek"}
        self.presets_patcher = mock.patch.object(
            provider_balance, "load_gateway_presets", return_value=PRESETS
        )
        self.gateway_calls = []

        def gateway(provider_id: str, **kwargs):
            self.gateway_calls.append((provider_id, kwargs))
            if provider_id == "e-ok":
                return {"error": "balance_timeout"}, 502
            return (
                _ok_envelope(
                    provider_id,
                    preset_id=self.types.get(provider_id, "deepseek"),
                    fetched_at="2026-12-31T00:00:00Z",
                    experimental=(self.types.get(provider_id) == "exp"),
                ),
                None,
            )

        self.gateway_patcher = mock.patch.object(
            provider_balance, "_gateway_call", side_effect=gateway
        )
        self.presets_patcher.start()
        self.gateway_mock = self.gateway_patcher.start()
        self.token_patcher = mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-token")
        self.token_patcher.start()

    async def asyncTearDown(self) -> None:
        self.token_patcher.stop()
        self.gateway_patcher.stop()
        self.presets_patcher.stop()
        await super().asyncTearDown()

    def _db_rows(self, path, table):
        conn = sqlite3.connect(path)
        try:
            return conn.execute("SELECT * FROM %s ORDER BY rowid" % table).fetchall()
        finally:
            conn.close()

    def _latest_log_tool_calls(self):
        conn = sqlite3.connect(self.admin)
        try:
            row = conn.execute(
                "SELECT tool_calls_json FROM chat_turn_logs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            return json.loads(row[0]) if row and row[0] else []
        finally:
            conn.close()

    async def test_ac1_page_and_chat_batch_results_match_on_shared_selection(self):
        selection = ["a-ok", "b-openai", "c-exp"]
        self.role = "internal_readonly"
        page = await self.client.post(
            "/api/providers/balances/query",
            json={"provider_ids": selection, "refresh": False},
        )
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(page.headers.get("cache-control"), "no-store")
        page_body = page.json()
        self.assertTrue(page_body["ok"])
        self.assertIn("queried_at", page_body)
        self.assertEqual(
            page_body["summary"], {"total": 3, "ok": 2, "unsupported": 1, "error": 0}
        )
        self.assertEqual(
            [item["provider_id"] for item in page_body["results"]], selection
        )
        self.assertEqual(
            [call.args[0] for call in self.gateway_mock.call_args_list], ["a-ok", "c-exp"]
        )
        for call in self.gateway_mock.call_args_list:
            self.assertIs(call.kwargs.get("refresh"), False)

        # 对话工具在同一选择、同一假上游下逐项与页面一致
        self.gateway_mock.reset_mock()
        tool = chat_tools.dispatch(
            "query_provider_balances",
            {"provider_ids": selection, "refresh": False},
        )
        self.assertTrue(tool.get("ok"), tool)
        self.assertEqual(tool["summary"], page_body["summary"])
        tool_by_id = {item["provider_id"]: item for item in tool["results"]}
        for page_item in page_body["results"]:
            tool_item = tool_by_id[page_item["provider_id"]]
            for key, value in page_item.items():
                self.assertEqual(tool_item.get(key), value, (page_item["provider_id"], key))
        self.assertEqual(page_body["results"][1]["status"], "unsupported")
        self.assertEqual(page_body["results"][1]["preset_id"], "openai")
        self.assertEqual(
            tool_by_id["b-openai"]["reason_text"], "需要管理员密钥才能查询"
        )
        blob = json.dumps(tool, ensure_ascii=False)
        self.assertNotIn(LEAK_SENTINEL, blob)
        self.assertNotIn(UPSTREAM_SENTINEL, blob)

    async def test_ac2_chat_sse_batch_tool_summary_a2ui_and_no_side_effects(self):
        registry_before = self._db_rows(self.registry, "providers")
        endpoints_before = self._db_rows(self.registry, "endpoints")
        usage_before = self._db_rows(self.usage, "usage_events")
        snapshot_before = self._db_rows(self.admin, "provider_balance_snapshots")

        def responder(index, body, request):
            if index == 0:
                return _reply(
                    body,
                    tool_calls=_tool_calls(
                        "query_provider_balances",
                        {"provider_ids": ["b-openai", "a-ok", "c-exp"], "refresh": True},
                    ),
                )
            return _reply(body, content="查询完成。")

        self.role = "internal_readonly"
        response, fake = await self._post("查一下全部接入方余额", responder=responder)
        self.assertEqual(response.status_code, 200, response.text)
        events = _sse_events(response)
        tool_results = [data for name, data in events if name == "tool.result"]
        self.assertEqual(
            tool_results, [{"name": "query_provider_balances", "ok": True}]
        )
        a2ui_blob = json.dumps(
            [data for name, data in events if name == "a2ui"], ensure_ascii=False
        )
        self.assertIn("共 3 项 · 成功 2 · 不支持 1 · 失败 0", a2ui_blob)
        # 发给模型的工具清单含新工具
        first_tools = [
            item.get("function", {}).get("name")
            for item in fake.requests[0].get("tools", [])
            if isinstance(item, dict)
        ]
        self.assertIn("query_provider_balances", first_tools)
        # 只对支持类发上游，refresh 透传
        self.assertEqual(
            [call.args[0] for call in self.gateway_mock.call_args_list], ["a-ok", "c-exp"]
        )
        for call in self.gateway_mock.call_args_list:
            self.assertIs(call.kwargs.get("refresh"), True)
        # 日志记录工具名、入参与结果，且零密钥/上游地址泄露
        tool_calls = self._latest_log_tool_calls()
        self.assertEqual(tool_calls[0]["name"], "query_provider_balances")
        self.assertEqual(tool_calls[0]["args"]["provider_ids"], ["b-openai", "a-ok", "c-exp"])
        self.assertTrue(tool_calls[0]["ok"])
        self.assertEqual(tool_calls[0]["result"]["summary"]["total"], 3)
        log_blob = json.dumps(tool_calls, ensure_ascii=False)
        for blob in (response.text, log_blob, a2ui_blob):
            self.assertNotIn(LEAK_SENTINEL, blob)
            self.assertNotIn(UPSTREAM_SENTINEL, blob)
        # 只写余额快照；不改接入方/线路/用量事件
        self.assertEqual(self._db_rows(self.registry, "providers"), registry_before)
        self.assertEqual(self._db_rows(self.registry, "endpoints"), endpoints_before)
        self.assertEqual(self._db_rows(self.usage, "usage_events"), usage_before)
        snapshot_after = self._db_rows(self.admin, "provider_balance_snapshots")
        self.assertGreater(len(snapshot_after), len(snapshot_before))
        self.assertTrue(
            all(row[1] in ("a-ok", "c-exp") for row in snapshot_after[len(snapshot_before):])
        )

    async def test_ac2_unauthorized_member_denied_both_lines_zero_upstream(self):
        self.role = "internal_member"
        chat = await self.client.post("/api/chat", json={"message": "查余额"})
        self.assertEqual(chat.status_code, 403, chat.text)
        self.assertEqual(chat.json()["action"], "chat.use")
        page = await self.client.post(
            "/api/providers/balances/query",
            json={"provider_ids": ["a-ok", "b-openai"]},
        )
        self.assertEqual(page.status_code, 403, page.text)
        self.assertEqual(page.json()["action"], "provider_balance.read")
        self.gateway_mock.assert_not_called()
        conn = sqlite3.connect(self.admin)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM provider_balance_snapshots").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 0)

    async def test_ac2_page_batch_subset_and_permission_roles(self):
        for role in perm.INTERNAL_ROLES:
            self.role = role
            response = await self.client.post(
                "/api/providers/balances/query",
                json={"provider_ids": ["c-exp", "b-openai"], "refresh": False},
            )
            self.assertEqual(response.status_code, 200, (role, response.text))
            body = response.json()
            self.assertEqual(
                [item["provider_id"] for item in body["results"]], ["c-exp", "b-openai"]
            )
            self.assertEqual(
                body["summary"], {"total": 2, "ok": 1, "unsupported": 1, "error": 0}
            )
            self.assertIn("queried_at", body)
        self.assertEqual(
            {call.args[0] for call in self.gateway_mock.call_args_list}, {"c-exp"}
        )
