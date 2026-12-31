"""#187 管理后台余额页面与对话摘要补齐：对话摘要、概览、A2UI 与 #191 刷新集成测试。

覆盖 AC-3：`list_provider_balances` 行内摘要、`overview`、`attentions`、A2UI 概览/需关注表/
本地口径提示、工具声明与系统提示、权限不变、零泄露，以及查询时按 #191 规则对缺失或超过
5 分钟的支持类接入方分块自动刷新（`refresh=false`）后重读并返回 `refresh` 摘要。
AC-1/AC-2 页面线由既有前后端测试与人工验收覆盖。
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from server import main
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.system import provider_balance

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
]

ATTENTION_PROVIDERS = [
    ("p-error", "失败接入方", "deepseek"),
    ("p-neg", "负数接入方", "deepseek"),
    ("p-zero", "零余额接入方", "deepseek"),
    ("p-zero2", "零余额二", "deepseek"),
    ("p-zero3", "零余额三", "deepseek"),
    ("p-quota2", "额度高接入方", "deepseek"),
    ("p-quota", "额度高双项", "deepseek"),
    ("p-limit", "额度上限接入方", "deepseek"),
    ("p-ok", "正常接入方", "deepseek"),
    ("gamma", "Gamma 套餐", "exp"),
]

BALANCE_TABLE_COLUMNS = ["接入方", "支持", "快照状态", "余额", "套餐额度", "查询时间"]
LOCAL_NOTE = "以上为上游接入方账户余额与套餐额度，不是网关本地配额、平台积分账本或估算花费"


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ok_envelope(
    provider_id: str,
    *,
    preset_id: str = "deepseek",
    adapter: str = "deepseek_balance",
    fetched_at: str | None = None,
    balance: dict | None = None,
    quota: dict | None = None,
    experimental: bool = False,
    **extra,
) -> dict:
    envelope = {
        "provider_id": provider_id,
        "preset_id": preset_id,
        "ok": True,
        "status": "ok",
        "adapter": adapter,
        "parser_version": 1,
        "experimental": experimental,
        "fetched_at": fetched_at or _iso_now(),
        "cached": False,
        "balance": balance if balance is not None else {
            "items": [{"type": "wallet", "currency": "CNY", "remaining": "12.34", "total": "20.00"}]
        },
        "quota": quota if quota is not None else {"pools": []},
        "reason": None,
        "error": None,
        "upstream_status": None,
    }
    envelope.update(extra)
    return envelope


def _rows_by_id(result: dict) -> dict:
    return {row["provider_id"]: row for row in result.get("providers", []) if isinstance(row, dict)}


def _texts(blocks: list[dict]) -> list[str]:
    return [str(block.get("text") or "") for block in blocks if block.get("component") == "Text"]


def _tables(blocks: list[dict]) -> list[dict]:
    return [block for block in blocks if block.get("component") == "Table"]


def _balance_table(blocks: list[dict]) -> dict:
    matches = [block for block in _tables(blocks) if block.get("title") == "上游余额与额度"]
    if len(matches) != 1:
        raise AssertionError("应有且仅有一张「上游余额与额度」表格，实际：%r" % ([block.get("title") for block in _tables(blocks)],))
    return matches[0]


def _attention_tables(blocks: list[dict]) -> list[dict]:
    return [block for block in _tables(blocks) if "关注" in str(block.get("title") or "")]


def _unexpected_gateway(*_args, **_kwargs):
    raise AssertionError("不应触发上游余额请求")


class BalanceSummaryChatTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.registry_db = str(self.dir / "registry.db")
        self.admin_db = str(self.dir / "admin.db")
        AuthStore(self.admin_db).initialize()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ── 夹具 ────────────────────────────────────────────────────────────────

    def _iso_seconds_ago(self, seconds: int) -> str:
        return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _iso_minutes_ago(self, minutes: int) -> str:
        return self._iso_seconds_ago(minutes * 60)

    def _registry(self, rows: list[tuple[str, str, int, str | None]]) -> None:
        conn = sqlite3.connect(self.registry_db)
        try:
            conn.execute("DROP TABLE IF EXISTS providers")
            conn.execute(
                "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
                " credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1, type TEXT)"
            )
            conn.executemany(
                "INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES (?,?,?,?,?)",
                [(provider_id, name, "REF", enabled, ptype) for provider_id, name, enabled, ptype in rows],
            )
            conn.commit()
        finally:
            conn.close()

    def _clear_snapshots(self) -> None:
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute("DELETE FROM provider_balance_snapshots")
            conn.commit()
        finally:
            conn.close()

    def _snapshot(
        self,
        provider_id: str,
        *,
        fetched_at: str,
        status: str = "ok",
        error_code: str | None = None,
        payload: dict | None = None,
        preset_id: str = "deepseek",
        adapter: str = "deepseek_balance",
    ) -> None:
        if payload is None:
            payload = {"balance": {"items": []}, "quota": {"pools": []}}
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute(
                "INSERT INTO provider_balance_snapshots"
                "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at, cached, error_code, payload_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    "pb_" + uuid.uuid4().hex, provider_id, preset_id, adapter, status, fetched_at,
                    fetched_at, 0, error_code, json.dumps(payload, ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    @contextlib.contextmanager
    def _patched(self, *, presets=PRESETS, presets_error=None, gateway=None):
        gateway_mock = gateway if isinstance(gateway, mock.Mock) else mock.Mock(
            side_effect=gateway if gateway is not None else _unexpected_gateway
        )
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(main, "ADMIN_DB", self.admin_db))
            stack.enter_context(mock.patch.object(main, "REGISTRY_DB", self.registry_db))
            stack.enter_context(mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:9"))
            stack.enter_context(mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-token"))
            if presets_error is not None:
                stack.enter_context(
                    mock.patch.object(provider_balance, "load_gateway_presets", side_effect=presets_error)
                )
            else:
                stack.enter_context(
                    mock.patch.object(provider_balance, "load_gateway_presets", return_value=presets)
                )
            stack.enter_context(mock.patch.object(provider_balance, "_gateway_call", gateway_mock))
            yield gateway_mock

    def _call_tool(self, args: dict | None = None, *, role: str = "platform_admin", **patch_kwargs):
        with self._patched(**patch_kwargs) as gateway:
            result = chat_routes.run_tool("list_provider_balances", args or {}, role=role)
        return result, gateway

    def _seed_attention_world(self, *, include_unsupported: bool = False) -> dict:
        rows = list(ATTENTION_PROVIDERS)
        if include_unsupported:
            rows.append(("omega", "Omega 不支持", "openai"))
        self._registry([(provider_id, name, 1, ptype) for provider_id, name, ptype in rows])
        fresh = self._iso_minutes_ago(1)
        old_ok = self._iso_minutes_ago(60 * 24 * 2)
        self._snapshot(
            "p-error", fetched_at=old_ok, status="ok",
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "10.00"}]}, "quota": {"pools": []}},
        )
        self._snapshot("p-error", fetched_at=fresh, status="error", error_code="balance_unreachable")
        self._snapshot(
            "p-neg", fetched_at=fresh,
            payload={"balance": {"items": [{"currency": "USD", "remaining": "-0.5"}]}, "quota": {"pools": []}},
        )
        for provider_id in ("p-zero", "p-zero2", "p-zero3"):
            self._snapshot(
                provider_id, fetched_at=fresh,
                payload={
                    "balance": {"items": [{"currency": "CNY", "remaining": "0", "total": "10"}]},
                    "quota": {"pools": []},
                },
            )
        self._snapshot(
            "p-quota2", fetched_at=fresh,
            payload={
                "balance": {"items": []},
                "quota": {"pools": [{"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 85, "remaining": 15}]},
            },
        )
        self._snapshot(
            "p-quota", fetched_at=fresh,
            payload={
                "balance": {"items": [{"currency": "CNY", "remaining": "10"}]},
                "quota": {"pools": [{"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 80, "remaining": 20}]},
            },
        )
        self._snapshot(
            "p-limit", fetched_at=fresh,
            payload={
                "balance": {"items": []},
                "quota": {"pools": [{"id": "tokens", "window": "5h", "unit": "tokens", "limit": 100, "used": 80, "remaining": 20}]},
            },
        )
        self._snapshot(
            "p-ok", fetched_at=fresh,
            payload={
                "balance": {"items": [{"currency": "CNY", "remaining": "99"}]},
                "quota": {"pools": [{"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 79.9, "remaining": 20.1}]},
            },
        )
        self._snapshot(
            "gamma", fetched_at=fresh,
            preset_id="exp", adapter="exp_quota",
            payload={
                "balance": {"items": []},
                "quota": {"pools": [{"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 90, "remaining": 10}]},
            },
        )
        return {"fresh": fresh, "old_ok": old_ok}

    # ── 测试 ────────────────────────────────────────────────────────────────

    def test_summary_fields_and_attentions_follow_page_rules(self) -> None:
        self._registry(
            [
                ("alpha", "Alpha 主号", 1, "deepseek"),
                ("beta", "Beta 零余额", 1, "deepseek"),
                ("gamma", "Gamma 套餐", 1, "exp"),
                ("delta", "Delta 失败", 1, "deepseek"),
                ("omega", "Omega 不支持", 1, "openai"),
                ("both", "Both 双关注", 1, "deepseek"),
                ("unlim", "Unlim 无限", 1, "deepseek"),
                ("unavail", "Unavail 不可用", 1, "deepseek"),
            ]
        )
        fresh = self._iso_minutes_ago(1)
        old_ok = self._iso_minutes_ago(60 * 24 * 2)
        self._snapshot(
            "alpha", fetched_at=fresh,
            payload={
                "balance": {
                    "items": [
                        {"type": "wallet", "currency": "USD", "remaining": "5.00", "total": "10.00", "available": True},
                        {"type": "wallet", "currency": "CNY", "remaining": "1234.5", "total": "2000", "available": True, "secret": "SENTINEL-ITEM"},
                    ],
                    "raw": "SENTINEL-RAW",
                },
                "quota": {"pools": []},
                "upstream_url": "https://SENTINEL-URL.example",
                "api_key": "sk-SENTINEL-KEY",
            },
        )
        self._snapshot(
            "beta", fetched_at=fresh,
            payload={"balance": {"items": [{"type": "wallet", "currency": "CNY", "remaining": "0", "total": "10"}]}, "quota": {"pools": []}},
        )
        self._snapshot(
            "gamma", fetched_at=fresh, preset_id="exp", adapter="exp_quota",
            payload={
                "balance": {"items": []},
                "quota": {
                    "pools": [
                        {"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 90, "remaining": 10},
                        {"id": "week", "window": "weekly", "unit": "%", "limit": 100, "used": 40, "remaining": 60},
                    ]
                },
            },
        )
        self._snapshot(
            "delta", fetched_at=old_ok, status="ok",
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "5.00"}]}, "quota": {"pools": []}},
        )
        self._snapshot("delta", fetched_at=fresh, status="error", error_code="balance_timeout", payload={})
        self._snapshot(
            "both", fetched_at=fresh,
            payload={
                "balance": {"items": [{"currency": "CNY", "remaining": "0"}]},
                "quota": {"pools": [{"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 90, "remaining": 10}]},
            },
        )
        self._snapshot(
            "unlim", fetched_at=fresh,
            payload={"balance": {"items": [{"currency": "CNY", "unlimited": True}]}, "quota": {"pools": []}},
        )
        self._snapshot(
            "unavail", fetched_at=fresh,
            payload={"balance": {"items": [{"currency": "CNY", "available": False, "remaining": "5.00"}]}, "quota": {"pools": []}},
        )

        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called, "新鲜快照与不支持模板不应触发上游")
        rows = _rows_by_id(result)
        self.assertEqual(
            set(rows),
            {"alpha", "beta", "gamma", "delta", "omega", "both", "unlim", "unavail"},
        )
        legacy_keys = {
            "provider_id", "provider_name", "enabled", "support", "unsupported_reason",
            "latest_status", "fetched_at", "error_code", "last_success_at", "balances", "quota_pools",
        }
        for provider_id, row in rows.items():
            self.assertTrue(legacy_keys.issubset(row), (provider_id, sorted(row)))
            self.assertIn("summary_kind", row, provider_id)
            self.assertIn("status_text", row, provider_id)
            self.assertIn("summary_text", row, provider_id)
            self.assertIn("summary_value_text", row, provider_id)
            self.assertIn("attentions", row, provider_id)

        alpha = rows["alpha"]
        self.assertEqual(alpha["summary_kind"], "ok")
        self.assertEqual(alpha["status_text"], "已查询")
        self.assertEqual(alpha["support_label"], "支持")
        self.assertEqual(alpha["summary_value_text"], "¥1,234.50 等 2 种")
        self.assertEqual(alpha["summary_text"], "上游余额：¥1,234.50 等 2 种")
        self.assertEqual(alpha["attentions"], [])
        self.assertEqual(alpha["fetched_at"], fresh)

        beta = rows["beta"]
        self.assertEqual(beta["summary_kind"], "ok")
        self.assertEqual(beta["summary_text"], "上游余额：¥0.00")
        self.assertEqual(len(beta["attentions"]), 1)
        self.assertEqual(beta["attentions"][0]["reason"], "zero_balance")
        self.assertEqual(beta["attentions"][0]["severity"], 1)
        self.assertEqual(beta["attentions"][0]["text"], "余额不足：¥0.00")
        self.assertEqual(beta["attentions"][0]["provider_id"], "beta")
        self.assertEqual(beta["attentions"][0]["provider_name"], "Beta 零余额")
        self.assertEqual(beta["attentions"][0]["fetched_at"], fresh)

        gamma = rows["gamma"]
        self.assertEqual(gamma["support_label"], "实验性支持")
        self.assertEqual(gamma["summary_kind"], "ok")
        self.assertEqual(gamma["summary_value_text"], "5h 已用 90% · 周 已用 40%")
        self.assertEqual(gamma["summary_text"], "套餐额度：5h 已用 90% · 周 已用 40%")
        self.assertEqual([item["reason"] for item in gamma["attentions"]], ["quota_high"])
        self.assertEqual(gamma["attentions"][0]["severity"], 2)
        self.assertEqual(gamma["attentions"][0]["text"], "5h 已用 90%")
        self.assertEqual(len(gamma["quota_pools"]), 2)

        delta = rows["delta"]
        self.assertEqual(delta["summary_kind"], "error")
        self.assertEqual(delta["status_text"], "查询失败")
        self.assertEqual(delta["summary_value_text"], "上游余额接口超时")
        self.assertEqual(delta["summary_text"], "最近查询失败：上游余额接口超时")
        self.assertEqual(delta.get("error_text"), "上游余额接口超时")
        self.assertEqual(delta["fetched_at"], fresh)
        self.assertEqual(delta["last_success_at"], old_ok)
        self.assertEqual([item["reason"] for item in delta["attentions"]], ["error"])
        self.assertEqual(delta["attentions"][0]["severity"], 0)
        self.assertEqual(delta["attentions"][0]["text"], "最近查询失败：上游余额接口超时")
        self.assertIn("上次成功", str(delta["attentions"][0].get("detail") or ""))

        omega = rows["omega"]
        self.assertEqual(omega["summary_kind"], "unsupported")
        self.assertEqual(omega["status_text"], "不支持")
        self.assertEqual(omega["support_label"], "不支持")
        self.assertEqual(omega["unsupported_reason"], "requires_admin_key")
        self.assertEqual(omega.get("unsupported_reason_text"), "需要管理员密钥才能查询")
        self.assertEqual(omega["summary_value_text"], "需要管理员密钥才能查询")
        self.assertEqual(omega["summary_text"], "不支持余额查询：需要管理员密钥才能查询")
        self.assertEqual(omega["attentions"], [])
        self.assertIsNone(omega["latest_status"])

        both = rows["both"]
        self.assertEqual([item["reason"] for item in both["attentions"]], ["zero_balance", "quota_high"])
        self.assertEqual([item["severity"] for item in both["attentions"]], [1, 2])
        self.assertEqual([item["text"] for item in both["attentions"]], ["余额不足：¥0.00", "5h 已用 90%"])

        self.assertEqual(rows["unlim"]["summary_value_text"], "无限")
        self.assertEqual(rows["unlim"]["summary_text"], "上游余额：无限")
        self.assertEqual(rows["unlim"]["attentions"], [])
        self.assertEqual(rows["unavail"]["summary_value_text"], "不可用")
        self.assertEqual(rows["unavail"]["summary_text"], "上游余额：不可用")

        serialized = json.dumps(result, ensure_ascii=False)
        for sentinel in ("SENTINEL-ITEM", "SENTINEL-RAW", "SENTINEL-URL.example", "sk-SENTINEL-KEY"):
            self.assertNotIn(sentinel, serialized)

    def test_overview_counts_attention_order_and_counts_text(self) -> None:
        self._seed_attention_world()
        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called)
        overview = result.get("overview")
        self.assertIsInstance(overview, dict, "顶层必须返回 overview")
        self.assertEqual(
            overview.get("counts"),
            {
                "total": 10,
                "queried": 10,
                "zero_balance": 4,
                "quota_high": 4,
                "failed": 1,
                "unsupported": 0,
                "never": 0,
            },
        )
        self.assertEqual(overview.get("counts_text"), "已查询 10 · 余额不足 4 · 额度 ≥80% 4 · 失败 1")
        self.assertFalse(overview.get("no_queries"))
        self.assertFalse(overview.get("no_attention"))
        self.assertFalse(overview.get("empty"))
        self.assertEqual(overview.get("attention_total"), 9)
        attention = overview.get("attention")
        self.assertEqual(
            [(item.get("provider_id"), item.get("reason")) for item in attention],
            [
                ("p-error", "error"),
                ("p-neg", "zero_balance"),
                ("p-zero", "zero_balance"),
                ("p-zero2", "zero_balance"),
                ("p-zero3", "zero_balance"),
                ("gamma", "quota_high"),
                ("p-limit", "quota_high"),
                ("p-quota", "quota_high"),
                ("p-quota2", "quota_high"),
            ],
        )
        self.assertEqual([item.get("severity") for item in attention], [0, 1, 1, 1, 1, 2, 2, 2, 2])
        self.assertEqual(attention[0].get("text"), "最近查询失败：上游余额接口连不上")
        self.assertEqual(attention[1].get("text"), "余额不足：-$0.50")
        self.assertEqual(attention[6].get("text"), "5h 已用 80%")
        self.assertEqual(attention[8].get("text"), "5h 已用 85%")
        rows = _rows_by_id(result)
        self.assertEqual(rows["p-ok"]["attentions"], [])
        self.assertEqual(rows["p-ok"]["summary_text"], "上游余额：¥99.00")

    def test_summary_edge_cases_do_not_fake_zero(self) -> None:
        self._registry(
            [
                ("empty-ok", "空数据接入方", 1, "deepseek"),
                ("missing", "缺字段接入方", 1, "deepseek"),
                ("err-unknown", "未知错误接入方", 1, "deepseek"),
                ("ghost", "未知模板接入方", 1, "ghost"),
            ]
        )
        fresh = self._iso_minutes_ago(1)
        self._snapshot("empty-ok", fetched_at=fresh)
        self._snapshot(
            "missing", fetched_at=fresh,
            payload={"balance": {"items": [{"type": "wallet", "currency": "CNY"}]}, "quota": {"pools": []}},
        )
        self._snapshot(
            "err-unknown", fetched_at=fresh, status="error", error_code="brand_new_error", payload={}
        )
        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called)
        rows = _rows_by_id(result)

        empty = rows["empty-ok"]
        self.assertEqual(empty["summary_kind"], "ok")
        self.assertEqual(empty["status_text"], "已查询")
        self.assertEqual(empty["summary_value_text"], "没有余额数据")
        self.assertEqual(empty["summary_text"], "上游余额：没有余额数据")
        self.assertEqual(empty["attentions"], [])

        missing = rows["missing"]
        self.assertEqual(missing["summary_value_text"], "—")
        self.assertEqual(missing["summary_text"], "上游余额：—")
        self.assertEqual(missing["attentions"], [])
        self.assertNotIn("0", missing["summary_text"])

        err = rows["err-unknown"]
        self.assertEqual(err["summary_kind"], "error")
        self.assertEqual(err["status_text"], "查询失败")
        self.assertEqual(err["summary_value_text"], "余额查询失败（brand_new_error）")
        self.assertEqual(err["summary_text"], "最近查询失败：余额查询失败（brand_new_error）")
        self.assertEqual(err.get("error_text"), "余额查询失败（brand_new_error）")
        self.assertEqual([item["reason"] for item in err["attentions"]], ["error"])
        self.assertIsNone(err["attentions"][0].get("detail"))

        ghost = rows["ghost"]
        self.assertEqual(ghost["summary_kind"], "unsupported")
        self.assertEqual(ghost["status_text"], "不支持")
        self.assertEqual(ghost["support_label"], "不支持")
        self.assertEqual(ghost["unsupported_reason"], "unknown_preset")
        self.assertEqual(ghost.get("unsupported_reason_text"), "接入方模板不存在")
        self.assertEqual(ghost["summary_text"], "不支持余额查询：接入方模板不存在")
        self.assertEqual(ghost["attentions"], [])

        overview = result.get("overview")
        self.assertEqual(
            overview.get("counts"),
            {
                "total": 4,
                "queried": 3,
                "zero_balance": 0,
                "quota_high": 0,
                "failed": 1,
                "unsupported": 1,
                "never": 0,
            },
        )
        self.assertEqual(overview.get("counts_text"), "已查询 3 · 余额不足 0 · 额度 ≥80% 0 · 失败 1")

    def test_unknown_support_and_presets_failure_never_queries_upstream(self) -> None:
        self._registry([("never", "未查询接入方", 1, "deepseek")])
        result, gateway = self._call_tool(presets_error=RuntimeError("presets down"))
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called, "模板目录不可用（support=unknown）不应触发上游")
        row = _rows_by_id(result)["never"]
        self.assertEqual(row["support"], "unknown")
        self.assertEqual(row["support_label"], "能力未知")
        self.assertEqual(row["summary_kind"], "never")
        self.assertEqual(row["status_text"], "未查询")
        self.assertEqual(row["summary_value_text"], "未查询")
        self.assertEqual(row["summary_text"], "上游余额：未查询")
        self.assertEqual(row["attentions"], [])
        overview = result.get("overview")
        self.assertEqual(
            overview.get("counts"),
            {
                "total": 1,
                "queried": 0,
                "zero_balance": 0,
                "quota_high": 0,
                "failed": 0,
                "unsupported": 0,
                "never": 1,
            },
        )
        self.assertTrue(overview.get("no_queries"))
        self.assertTrue(overview.get("no_attention"))
        self.assertFalse(overview.get("empty"))
        refresh = result.get("refresh")
        self.assertIsInstance(refresh, dict, "顶层必须返回 refresh 摘要")
        self.assertFalse(refresh.get("attempted"))
        self.assertEqual(refresh.get("stale_provider_ids"), [])

    def test_tool_declaration_prompt_and_result_note_describe_refresh_and_local_scope(self) -> None:
        self._registry([])
        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called)
        note = str(result.get("note") or "")
        self.assertIn("刷新", note)
        self.assertNotIn("不触发上游刷新", note)

        declarations = {item["name"]: item for item in chat_tools.DECLARATIONS}
        balance_summary = str(declarations["list_provider_balances"].get("summary") or "")
        self.assertIn("自动刷新", balance_summary)
        self.assertRegex(balance_summary, r"5\s*分钟")
        self.assertNotIn("不调用上游", balance_summary)
        self.assertNotIn("不写快照", balance_summary)

        quotas_summary = str(declarations["list_quotas"].get("summary") or "")
        self.assertIn("本地", quotas_summary)
        self.assertIn("配额", quotas_summary)
        usage_summary = str(declarations["usage_summary"].get("summary") or "")
        self.assertIn("本地", usage_summary)
        self.assertTrue("估算" in usage_summary or "花费" in usage_summary, usage_summary)
        packs_summary = str(declarations["list_credit_packs"].get("summary") or "")
        self.assertIn("积分账本", packs_summary)

        prompt = chat_routes.SYSTEM_PROMPT
        for token in (
            "list_provider_balances",
            "query_provider_balance",
            "query_provider_balances",
            "list_provider_balance_history",
            "list_quotas",
            "usage_summary",
            "本地",
            "积分包",
        ):
            self.assertIn(token, prompt, token)

    def test_a2ui_overview_attention_table_overflow_and_local_scope_note(self) -> None:
        seeded = self._seed_attention_world(include_unsupported=True)
        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called)
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_provider_balances", result, "p")
        self.assertEqual(diagnostics, [])
        counts_text = "已查询 10 · 余额不足 4 · 额度 ≥80% 4 · 失败 1"

        balance_table = _balance_table(blocks)
        balance_index = blocks.index(balance_table)
        overview_texts = [
            (index, text)
            for index, block in enumerate(blocks)
            if block.get("component") == "Text" for text in [str(block.get("text") or "")]
            if counts_text in text
        ]
        self.assertTrue(overview_texts, "需在余额表格前输出概览摘要文本块")
        self.assertLess(overview_texts[0][0], balance_index)
        self.assertNotIn("暂无需关注", overview_texts[0][1])

        attention_tables = _attention_tables(blocks)
        self.assertEqual(len(attention_tables), 1, [item.get("title") for item in _tables(blocks)])
        attention_table = attention_tables[0]
        self.assertEqual(attention_table.get("columns"), ["接入方", "原因", "说明", "最近时间"])
        self.assertEqual(len(attention_table.get("rows") or []), 5, "需关注表最多 5 行")
        attention_rows = attention_table["rows"]
        self.assertIn("失败接入方", " ".join(str(cell) for cell in attention_rows[0]))
        self.assertIn("最近查询失败", " ".join(str(cell) for cell in attention_rows[0]))
        self.assertIn("连不上", " ".join(str(cell) for cell in attention_rows[0]))
        self.assertIn(seeded["fresh"], " ".join(str(cell) for cell in attention_rows[0]))
        self.assertIn("负数接入方", " ".join(str(cell) for cell in attention_rows[1]))
        self.assertIn("余额不足：-$0.50", " ".join(str(cell) for cell in attention_rows[1]))
        self.assertIn("余额不足：¥0.00", " ".join(str(cell) for cell in attention_rows[2]))
        attention_json = json.dumps(attention_table, ensure_ascii=False)
        self.assertNotIn("zero_balance", attention_json)
        self.assertNotIn("quota_high", attention_json)

        texts = _texts(blocks)
        self.assertTrue(any("另有 4 项需关注" in text for text in texts), texts)

        self.assertEqual(balance_table.get("columns"), BALANCE_TABLE_COLUMNS)
        self.assertEqual(len(balance_table.get("rows") or []), 11)
        rows_by_name = {str(row[0]): row for row in balance_table["rows"]}
        gamma_row = rows_by_name.get("Gamma 套餐")
        self.assertIsNotNone(gamma_row, list(rows_by_name))
        self.assertIn("实验性支持", str(gamma_row[1]))
        omega_row = rows_by_name.get("Omega 不支持")
        self.assertIsNotNone(omega_row, list(rows_by_name))
        self.assertIn("不支持", str(omega_row[1]))
        self.assertNotIn("0.00", " ".join(str(cell) for cell in omega_row))
        error_row = rows_by_name.get("失败接入方")
        self.assertIsNotNone(error_row, list(rows_by_name))
        error_cells = " ".join(str(cell) for cell in error_row)
        self.assertNotIn("balance_unreachable", error_cells)
        for row in balance_table["rows"]:
            for cell in row:
                self.assertNotIn(str(cell), {"supported", "experimental", "unsupported"})

        note_blocks = [
            (index, block)
            for index, block in enumerate(blocks)
            if block.get("component") == "Text" and LOCAL_NOTE in str(block.get("text") or "")
        ]
        self.assertTrue(note_blocks, "表格后需注明上游/本地口径")
        self.assertGreater(note_blocks[0][0], balance_index)

    def test_a2ui_empty_no_queries_and_no_attention_states(self) -> None:
        # 1) 无接入方
        self._clear_snapshots()
        self._registry([])
        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called)
        overview = result["overview"]
        self.assertTrue(overview.get("empty"))
        self.assertTrue(overview.get("no_queries"))
        self.assertTrue(overview.get("no_attention"))
        self.assertEqual(
            overview.get("counts"),
            {"total": 0, "queried": 0, "zero_balance": 0, "quota_high": 0, "failed": 0, "unsupported": 0, "never": 0},
        )
        self.assertEqual(overview.get("counts_text"), "已查询 0 · 余额不足 0 · 额度 ≥80% 0 · 失败 0")
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_provider_balances", result, "p")
        self.assertEqual(diagnostics, [])
        self.assertTrue(any("还没有接入方" in text for text in _texts(blocks)), _texts(blocks))
        self.assertTrue(any(LOCAL_NOTE in text for text in _texts(blocks)), _texts(blocks))
        self.assertTrue(all(not (table.get("rows") or []) for table in _attention_tables(blocks)))

        # 2) 全部未查询（仅不支持类，不触发刷新）
        self._clear_snapshots()
        self._registry([("omega", "Omega 不支持", 1, "openai")])
        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called)
        overview = result["overview"]
        self.assertFalse(overview.get("empty"))
        self.assertTrue(overview.get("no_queries"))
        self.assertTrue(overview.get("no_attention"))
        self.assertEqual(
            overview.get("counts"),
            {"total": 1, "queried": 0, "zero_balance": 0, "quota_high": 0, "failed": 0, "unsupported": 1, "never": 0},
        )
        blocks, _ = chat_a2ui.blocks_for_tool("list_provider_balances", result, "p")
        self.assertTrue(any("还没有查询过上游余额" in text for text in _texts(blocks)), _texts(blocks))
        self.assertTrue(all(not (table.get("rows") or []) for table in _attention_tables(blocks)))

        # 3) 已查询但暂无需关注
        self._clear_snapshots()
        self._registry([("ok", "正常接入方", 1, "deepseek")])
        self._snapshot(
            "ok", fetched_at=self._iso_minutes_ago(1),
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "10.00"}]}, "quota": {"pools": []}},
        )
        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called)
        overview = result["overview"]
        self.assertFalse(overview.get("no_queries"))
        self.assertTrue(overview.get("no_attention"))
        self.assertEqual(overview.get("attention_total"), 0)
        self.assertEqual(overview.get("attention"), [])
        self.assertEqual(overview.get("counts_text"), "已查询 1 · 余额不足 0 · 额度 ≥80% 0 · 失败 0")
        blocks, _ = chat_a2ui.blocks_for_tool("list_provider_balances", result, "p")
        texts = _texts(blocks)
        self.assertTrue(any("已查询 1 · 余额不足 0 · 额度 ≥80% 0 · 失败 0" in text for text in texts), texts)
        self.assertTrue(any("暂无需关注" in text for text in texts), texts)
        self.assertTrue(all(not (table.get("rows") or []) for table in _attention_tables(blocks)))

    def test_a2ui_local_scope_notes_on_quota_usage_and_credit_pack_branches(self) -> None:
        cases = [
            ("list_quotas", {"ok": True, "policies": []}, ("本地配额", "上游")),
            (
                "usage_summary",
                {"ok": True, "buckets": [], "window_days": 1, "timezone_label": "UTC"},
                ("本地", "估算花费"),
            ),
            ("list_credit_packs", {"ok": True, "packs": [], "total": 0}, ("积分账本", "上游")),
        ]
        for name, result, expected in cases:
            blocks, diagnostics = chat_a2ui.blocks_for_tool(name, result, "p")
            self.assertEqual(diagnostics, [], name)
            joined = " ".join(_texts(blocks))
            self.assertTrue(joined, "%s 应输出本地口径提示文本块" % name)
            for token in expected:
                self.assertIn(token, joined, (name, joined))

    def test_refresh_summary_reports_no_attempt_when_nothing_stale(self) -> None:
        self._registry(
            [
                ("fresh1", "新鲜接入方", 1, "deepseek"),
                ("fresh-exp", "实验性新鲜接入方", 1, "exp"),
                ("error-fresh", "新鲜失败接入方", 1, "deepseek"),
                ("omega", "Omega 不支持", 1, "openai"),
            ]
        )
        self._snapshot(
            "fresh1", fetched_at=self._iso_minutes_ago(1),
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "10.00"}]}, "quota": {"pools": []}},
        )
        self._snapshot(
            "fresh-exp", fetched_at=self._iso_minutes_ago(4), preset_id="exp", adapter="exp_quota",
            payload={
                "balance": {"items": []},
                "quota": {"pools": [{"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 10, "remaining": 90}]},
            },
        )
        self._snapshot(
            "error-fresh", fetched_at=self._iso_minutes_ago(1), status="error", error_code="balance_timeout", payload={}
        )
        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called)
        refresh = result.get("refresh")
        self.assertEqual(
            refresh,
            {"attempted": False, "stale_provider_ids": [], "ok": True, "error": None},
        )

    def test_missing_and_stale_supporters_refresh_then_reread_into_summary(self) -> None:
        self._registry(
            [
                ("fresh", "新鲜接入方", 1, "deepseek"),
                ("stale", "过期接入方", 1, "deepseek"),
                ("missing", "缺失接入方", 1, "exp"),
                ("unsupported", "Unsupported", 1, "openai"),
            ]
        )
        fresh_ts = self._iso_minutes_ago(1)
        stale_old = self._iso_minutes_ago(10)
        stale_new = self._iso_seconds_ago(5)
        missing_new = self._iso_seconds_ago(2)
        self._snapshot(
            "fresh", fetched_at=fresh_ts,
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "10.00"}]}, "quota": {"pools": []}},
        )
        self._snapshot(
            "stale", fetched_at=stale_old,
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "0"}]}, "quota": {"pools": []}},
        )
        calls: list[tuple[str, bool]] = []

        def gateway(provider_id, **kwargs):
            calls.append((provider_id, kwargs.get("refresh")))
            if provider_id == "stale":
                return _ok_envelope(
                    "stale", fetched_at=stale_new,
                    balance={"items": [{"type": "wallet", "currency": "CNY", "remaining": "50.00", "total": "100.00"}]},
                ), None
            if provider_id == "missing":
                return _ok_envelope(
                    "missing", preset_id="exp", adapter="exp_quota", experimental=True, fetched_at=missing_new,
                    balance={"items": []},
                    quota={"pools": [{"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 95, "remaining": 5}]},
                ), None
            raise AssertionError("不应触发该接入方上游请求：" + str(provider_id))

        with self._patched(gateway=gateway) as gateway_mock:
            result = chat_routes.run_tool("list_provider_balances", {}, role="platform_admin")
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(gateway_mock.called)
        self.assertEqual(sorted(calls), [("missing", False), ("stale", False)])

        refresh = result.get("refresh")
        self.assertTrue(refresh.get("attempted"))
        self.assertEqual(sorted(refresh.get("stale_provider_ids") or []), ["missing", "stale"])
        self.assertTrue(refresh.get("ok"))
        self.assertIsNone(refresh.get("error"))

        rows = _rows_by_id(result)
        self.assertEqual(rows["fresh"]["fetched_at"], fresh_ts)
        self.assertEqual(rows["stale"]["fetched_at"], stale_new)
        self.assertEqual(rows["stale"]["summary_text"], "上游余额：¥50.00")
        self.assertEqual(rows["stale"]["attentions"], [])
        self.assertEqual(rows["missing"]["fetched_at"], missing_new)
        self.assertEqual(rows["missing"]["support_label"], "实验性支持")
        self.assertEqual(rows["missing"]["summary_text"], "套餐额度：5h 已用 95%")
        self.assertEqual([item["reason"] for item in rows["missing"]["attentions"]], ["quota_high"])
        self.assertEqual(rows["missing"]["attentions"][0]["text"], "5h 已用 95%")
        self.assertEqual(rows["unsupported"]["summary_kind"], "unsupported")

        overview = result["overview"]
        self.assertEqual(
            overview.get("counts"),
            {
                "total": 4,
                "queried": 3,
                "zero_balance": 0,
                "quota_high": 1,
                "failed": 0,
                "unsupported": 1,
                "never": 0,
            },
        )
        self.assertEqual(overview.get("counts_text"), "已查询 3 · 余额不足 0 · 额度 ≥80% 1 · 失败 0")

        conn = sqlite3.connect(self.admin_db)
        try:
            count = conn.execute("SELECT COUNT(*) FROM provider_balance_snapshots").fetchone()[0]
            latest = dict(
                conn.execute(
                    "SELECT provider_id, MAX(fetched_at) FROM provider_balance_snapshots"
                    " WHERE provider_id IN ('stale','missing') GROUP BY provider_id"
                ).fetchall()
            )
        finally:
            conn.close()
        self.assertEqual(count, 4, "初始 2 条 + 刷新写入 stale/missing 各 1 条")
        self.assertEqual(latest, {"stale": stale_new, "missing": missing_new})

        # 同一快照下再次调用：首读已新鲜，不再触发上游
        with self._patched() as second_gateway:
            again = chat_routes.run_tool("list_provider_balances", {}, role="platform_admin")
        self.assertTrue(again.get("ok"), again)
        self.assertFalse(second_gateway.called)
        self.assertFalse(again["refresh"].get("attempted"))
        self.assertEqual(again["refresh"].get("stale_provider_ids"), [])
        self.assertEqual(again["overview"].get("counts"), overview.get("counts"))

    def test_refresh_uses_refresh_false_and_chunks_by_100(self) -> None:
        self._registry([(f"p{index:03d}", f"接入方 {index}", 1, "deepseek") for index in range(101)])
        refresh_ts = self._iso_seconds_ago(5)
        gateway_calls: list[tuple[str, bool]] = []

        def gateway(provider_id, **kwargs):
            gateway_calls.append((provider_id, kwargs.get("refresh")))
            return _ok_envelope(
                provider_id, fetched_at=refresh_ts,
                balance={"items": [{"type": "wallet", "currency": "CNY", "remaining": "1.00"}]},
            ), None

        real_query = provider_balance.query_balances
        chunks: list[dict] = []

        def spy(provider_ids=None, refresh=False, **kwargs):
            chunks.append({"ids": list(provider_ids) if provider_ids is not None else None, "refresh": refresh})
            return real_query(provider_ids, refresh, **kwargs)

        with self._patched(gateway=gateway), mock.patch.object(
            provider_balance, "query_balances", side_effect=spy
        ):
            result = chat_routes.run_tool("list_provider_balances", {}, role="platform_admin")
        self.assertTrue(result.get("ok"), result)
        all_ids = [f"p{index:03d}" for index in range(101)]
        self.assertEqual(len(chunks), 2, "101 个缺失接入方应按 100 分块刷新")
        self.assertEqual([len(chunk["ids"]) for chunk in chunks], [100, 1])
        self.assertEqual([provider_id for chunk in chunks for provider_id in chunk["ids"]], all_ids)
        self.assertTrue(all(chunk["refresh"] is False for chunk in chunks), "自动刷新必须传 refresh=false")
        self.assertEqual(len(gateway_calls), 101)
        self.assertTrue(all(refresh is False for _, refresh in gateway_calls))
        self.assertEqual({provider_id for provider_id, _ in gateway_calls}, set(all_ids))
        refresh = result["refresh"]
        self.assertTrue(refresh.get("attempted"))
        self.assertTrue(refresh.get("ok"))
        self.assertEqual(len(refresh.get("stale_provider_ids") or []), 101)

    def test_refresh_failure_keeps_first_read_snapshot_and_reports_error(self) -> None:
        self._registry(
            [
                ("stale", "过期接入方", 1, "deepseek"),
                ("unsupported", "Unsupported", 1, "openai"),
            ]
        )
        stale_old = self._iso_minutes_ago(10)
        self._snapshot(
            "stale", fetched_at=stale_old,
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "12.34"}]}, "quota": {"pools": []}},
        )
        calls: list[tuple[list | None, bool]] = []

        def failing_query(provider_ids=None, refresh=False, **_kwargs):
            calls.append((list(provider_ids) if provider_ids is not None else None, refresh))
            return 503, {"ok": False, "error": "gateway_auth_failed"}

        with self._patched() as gateway, mock.patch.object(
            provider_balance, "query_balances", side_effect=failing_query
        ):
            result = chat_routes.run_tool("list_provider_balances", {}, role="platform_admin")
        self.assertTrue(result.get("ok"), "刷新失败不能丢弃首读快照")
        self.assertFalse(gateway.called)
        self.assertEqual(calls, [(["stale"], False)])
        row = _rows_by_id(result)["stale"]
        self.assertEqual(row["fetched_at"], stale_old)
        self.assertEqual(row["summary_text"], "上游余额：¥12.34")
        refresh = result["refresh"]
        self.assertTrue(refresh.get("attempted"))
        self.assertEqual(refresh.get("stale_provider_ids"), ["stale"])
        self.assertFalse(refresh.get("ok"))
        self.assertEqual(refresh.get("error"), provider_balance.ERROR_TEXT["gateway_auth_failed"])
        overview = result["overview"]
        self.assertEqual(
            overview.get("counts"),
            {"total": 2, "queried": 1, "zero_balance": 0, "quota_high": 0, "failed": 0, "unsupported": 1, "never": 0},
        )
        self.assertEqual(overview.get("counts_text"), "已查询 1 · 余额不足 0 · 额度 ≥80% 0 · 失败 0")

        # 分块异常同样保留首读并给出稳定错误文案
        def exploding_query(*_args, **_kwargs):
            raise RuntimeError("boom")

        with self._patched(), mock.patch.object(
            provider_balance, "query_balances", side_effect=exploding_query
        ):
            broken = chat_routes.run_tool("list_provider_balances", {}, role="platform_admin")
        self.assertTrue(broken.get("ok"), broken)
        self.assertEqual(_rows_by_id(broken)["stale"]["fetched_at"], stale_old)
        self.assertFalse(broken["refresh"].get("ok"))
        self.assertTrue(str(broken["refresh"].get("error") or "").strip())

    def test_provider_ids_subset_and_repeated_call_limit_refresh_scope(self) -> None:
        self._registry([("alpha", "Alpha", 1, "deepseek"), ("beta", "Beta", 1, "deepseek")])
        alpha_ts = self._iso_minutes_ago(1)
        beta_old = self._iso_minutes_ago(10)
        beta_new = self._iso_seconds_ago(5)
        self._snapshot(
            "alpha", fetched_at=alpha_ts,
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "10.00"}]}, "quota": {"pools": []}},
        )
        self._snapshot(
            "beta", fetched_at=beta_old,
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "20.00"}]}, "quota": {"pools": []}},
        )

        with self._patched() as gateway:
            only_alpha = chat_routes.run_tool("list_provider_balances", {"provider_ids": "alpha"}, role="platform_admin")
        self.assertTrue(only_alpha.get("ok"), only_alpha)
        self.assertFalse(gateway.called, "指定子集内均新鲜时不触发上游")
        self.assertEqual([row["provider_id"] for row in only_alpha["providers"]], ["alpha"])
        self.assertFalse(only_alpha["refresh"].get("attempted"))
        self.assertEqual(only_alpha["overview"].get("counts_text"), "已查询 1 · 余额不足 0 · 额度 ≥80% 0 · 失败 0")

        beta_calls: list[tuple[str, bool]] = []

        def beta_gateway(provider_id, **kwargs):
            beta_calls.append((provider_id, kwargs.get("refresh")))
            return _ok_envelope(
                "beta", fetched_at=beta_new,
                balance={"items": [{"currency": "CNY", "remaining": "30.00"}]},
            ), None

        with self._patched(gateway=beta_gateway):
            only_beta = chat_routes.run_tool("list_provider_balances", {"provider_ids": ["beta"]}, role="platform_admin")
        self.assertTrue(only_beta.get("ok"), only_beta)
        self.assertEqual(beta_calls, [("beta", False)])
        self.assertEqual([row["provider_id"] for row in only_beta["providers"]], ["beta"])
        self.assertEqual(only_beta["providers"][0]["summary_text"], "上游余额：¥30.00")
        self.assertTrue(only_beta["refresh"].get("attempted"))
        self.assertEqual(only_beta["refresh"].get("stale_provider_ids"), ["beta"])
        self.assertTrue(only_beta["refresh"].get("ok"))

        with self._patched() as gateway:
            both = chat_routes.run_tool("list_provider_balances", {"provider_ids": "alpha,beta"}, role="platform_admin")
        self.assertTrue(both.get("ok"), both)
        self.assertFalse(gateway.called, "刷新后重读已新鲜，不应再次触发上游")
        self.assertEqual([row["provider_id"] for row in both["providers"]], ["alpha", "beta"])
        self.assertEqual(both["overview"].get("counts_text"), "已查询 2 · 余额不足 0 · 额度 ≥80% 0 · 失败 0")
        self.assertFalse(both["refresh"].get("attempted"))

        with self._patched() as gateway:
            invalid = chat_routes.run_tool("list_provider_balances", {"provider_ids": [1, 2]}, role="platform_admin")
        self.assertFalse(invalid.get("ok"))
        self.assertIn("provider_ids", str(invalid.get("error") or ""))
        self.assertFalse(gateway.called)

    def test_fresh_snapshots_and_unsupported_templates_trigger_no_upstream(self) -> None:
        self._registry(
            [
                ("fresh1", "新鲜接入方", 1, "deepseek"),
                ("fresh-exp", "实验性新鲜接入方", 1, "exp"),
                ("error-fresh", "新鲜失败接入方", 1, "deepseek"),
                ("omega", "Omega 不支持", 1, "openai"),
                ("ghost", "未知模板接入方", 1, "ghost"),
            ]
        )
        self._snapshot(
            "fresh1", fetched_at=self._iso_minutes_ago(1),
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "10.00"}]}, "quota": {"pools": []}},
        )
        self._snapshot(
            "fresh-exp", fetched_at=self._iso_minutes_ago(4), preset_id="exp", adapter="exp_quota",
            payload={"balance": {"items": []}, "quota": {"pools": [{"id": "p", "window": "5h", "unit": "%", "limit": 100, "used": 10, "remaining": 90}]}},
        )
        self._snapshot(
            "error-fresh", fetched_at=self._iso_minutes_ago(1), status="error", error_code="balance_timeout", payload={}
        )
        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called, "新鲜快照、不支持模板与未知模板不得触发上游")
        self.assertEqual(
            {row["provider_id"] for row in result.get("providers", [])},
            {"fresh1", "fresh-exp", "error-fresh", "omega", "ghost"},
        )

    def test_permissions_and_role_visibility_unchanged_for_balance_tools(self) -> None:
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("list_provider_balances"), "provider_balance.read")
        balance_actions = [action for action in perm.ACTIONS if "balance" in action]
        self.assertEqual(balance_actions, ["provider_balance.read"], "不得新增或改名余额权限动作")
        for method, path in (
            ("POST", "/api/providers/deepseek/balance"),
            ("POST", "/api/providers/balances/query"),
            ("GET", "/api/providers/deepseek/balance/history"),
            ("GET", "/api/providers/balances/latest"),
        ):
            self.assertEqual(perm.classify_route(method, path), ("action", "provider_balance.read"), path)

        self._registry([("alpha", "Alpha", 1, "deepseek")])
        self._snapshot(
            "alpha", fetched_at=self._iso_minutes_ago(1),
            payload={"balance": {"items": [{"currency": "CNY", "remaining": "10.00"}]}, "quota": {"pools": []}},
        )
        with self._patched() as gateway:
            for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
                self.assertTrue(chat_routes._tool_allowed(role, "list_provider_balances", {}), role)
                names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
                self.assertIn("list_provider_balances", names, role)
                result = chat_routes.run_tool("list_provider_balances", {}, role=role)
                self.assertTrue(result.get("ok"), (role, result))
                self.assertEqual(result.get("returned"), 1, role)
            for role in ("internal_member", "org_admin", "org_member"):
                self.assertFalse(chat_routes._tool_allowed(role, "list_provider_balances", {}), role)
                names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
                self.assertNotIn("list_provider_balances", names, role)
                with mock.patch.object(
                    provider_balance, "latest_balances", side_effect=AssertionError("无权限不得读取快照")
                ):
                    denied = chat_routes.run_tool("list_provider_balances", {}, role=role)
                self.assertFalse(denied.get("ok"), role)
                self.assertIn("权限", str(denied.get("error") or ""), role)
            self.assertFalse(gateway.called)

    def test_balance_output_redacts_upstream_secrets(self) -> None:
        self._registry([("alpha", "Alpha", 1, "deepseek")])
        self._snapshot(
            "alpha", fetched_at=self._iso_minutes_ago(1),
            payload={
                "balance": {
                    "items": [
                        {"type": "wallet", "currency": "CNY", "remaining": "1.00", "secret": "SENTINEL-ITEM-SECRET"}
                    ],
                    "raw": "SENTINEL-RAW-SECRET",
                },
                "quota": {
                    "pools": [
                        {"id": "p", "window": "5h", "unit": "%", "limit": 100, "used": 10, "remaining": 90,
                         "upstream_error_body": "SENTINEL-POOL-SECRET"}
                    ]
                },
                "upstream_url": "https://SENTINEL-URL.example",
                "api_key": "sk-SENTINEL-KEY",
            },
        )
        result, gateway = self._call_tool()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(gateway.called)
        row = _rows_by_id(result)["alpha"]
        self.assertEqual(row["balances"][0]["remaining"], "1.00")
        self.assertNotIn("secret", json.dumps(row, ensure_ascii=False))
        blocks, _ = chat_a2ui.blocks_for_tool("list_provider_balances", result, "p")
        blob = json.dumps({"result": result, "blocks": blocks}, ensure_ascii=False)
        for sentinel in (
            "SENTINEL-ITEM-SECRET", "SENTINEL-RAW-SECRET", "SENTINEL-POOL-SECRET",
            "SENTINEL-URL.example", "sk-SENTINEL-KEY",
        ):
            self.assertNotIn(sentinel, blob)

    def test_a2ui_balance_table_columns_unchanged(self) -> None:
        result = {
            "ok": True,
            "providers": [
                {
                    "provider_id": "alpha",
                    "provider_name": "A",
                    "support": "supported",
                    "support_label": "支持",
                    "latest_status": "ok",
                    "balances": [{"currency": "CNY", "remaining": "1.00", "total": "2.00"}],
                    "quota_pools": [],
                    "fetched_at": self._iso_minutes_ago(1),
                }
            ],
        }
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_provider_balances", result, "p")
        self.assertEqual(diagnostics, [])
        table = _balance_table(blocks)
        self.assertEqual(table.get("title"), "上游余额与额度")
        self.assertEqual(table.get("columns"), BALANCE_TABLE_COLUMNS)
        self.assertEqual(len(table.get("rows") or []), 1)
        self.assertEqual(table["rows"][0][0], "A")


if __name__ == "__main__":
    unittest.main()
