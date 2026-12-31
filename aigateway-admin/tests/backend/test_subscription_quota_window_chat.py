"""议题 #182 订阅套餐额度窗口对话线测试。

测试方案：docs/test/182-subscription-quota-window.md。
本文件只放测试、测试数据与假上游/假网关传输（Mock），不改实现、设计、需求正文或 AC。
覆盖：
- AC-1：额度窗口中文标签、已用/剩余百分比、状态、重置时间、原因文案纯函数与页面同口径；
  query_provider_balance / list_provider_balances 派生字段、A2UI 两张表与富化列、刷新后快照与页面/最新/历史一致、
  系统提示、缓存/实验性标记与哨兵零泄露。
- AC-2：模板不支持/未知模板/目录不可用/上游无套餐/成功无额度池/失败/参数错误的原因展示与不伪造 0；
  快照写入规则、失败隔离、权限可见性与越权执行前拒绝、无上游请求。
- 既有能力守卫：页面余额服务与快照口径、四路由权限分类、list_provider_balances 原有字段/5 池上限/列顺序。

待统一口径说明：同批 #181/#191/#183/#184/#185 余额工具契约待设计负责人统一，
`list_provider_balances` 是否自动刷新/字段/声明及 `query_provider_balance` 字段名可能随统一口径调整；
本文件断言按 #182 设计编写，统一后若字段名变化同步调整（以设计为准），工具数量只用动态/相对断言，不写死 55/57。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import server.main as main
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.system import balance_history, provider_balance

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
        "preset_id": "kimi-coding",
        "name": "Kimi Coding Plan",
        "balance": {
            "status": "supported",
            "adapter": "kimi_coding_quota",
            "parser_version": 1,
            "experimental": True,
        },
    },
    {
        "preset_id": "zhipu-coding",
        "name": "智谱 Coding Plan",
        "balance": {
            "status": "supported",
            "adapter": "zhipu_coding_quota",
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
]

INTERNAL_ROLES = ("platform_admin", "ops", "cost_admin", "internal_readonly")
FORBIDDEN_ROLES = ("internal_member", "org_admin", "org_member", "machine")

SENTINEL_URL = "https://secret.upstream.example/balance?key=SENTINEL-182-URL"
SENTINEL_KEY = "sk-leak-me-182-SENTINEL"
SENTINEL_RAW = "SENTINEL-182-RAW-BODY"
SENTINEL_ITEM = "SENTINEL-182-ITEM-SECRET"
SENTINEL_POOL = "SENTINEL-182-POOL-SECRET"

def _now() -> datetime:
    """调用时现取 UTC 基准，避免全量套件运行一段时间后夹具快照跨过 5 分钟新鲜度阈值。"""
    return datetime.now(timezone.utc).replace(microsecond=0)


def _ts(minutes: int = 0, seconds: int = 0) -> str:
    """按调用时当前时间相对生成 UTC RFC3339 时间，不写死绝对未来/过去日期。"""
    return (_now() + timedelta(minutes=minutes, seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


UTC_RESET = _ts(minutes=300)
WEEK_RESET = _ts(minutes=600)
MONTH_RESET = _ts(minutes=1200)


def _registry(path: str, rows: list[tuple[str, str, int, str | None]]) -> None:
    conn = sqlite3.connect(path)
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
    admin_db: str,
    *,
    snapshot_id: str,
    provider_id: str,
    fetched_at: str,
    status: str = "ok",
    adapter: str | None = "kimi_coding_quota",
    error_code: str | None = None,
    payload: object | None = None,
    preset_id: str | None = "kimi-coding",
) -> None:
    if payload is None:
        payload = {"balance": {"items": []}, "quota": {"pools": []}}
    payload_json = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    conn = sqlite3.connect(admin_db)
    try:
        conn.execute(
            "INSERT INTO provider_balance_snapshots"
            "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at, cached, error_code, payload_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                snapshot_id, provider_id, preset_id, adapter, status, fetched_at,
                fetched_at, 0, error_code, payload_json,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _snapshot_rows(admin_db: str) -> list[dict]:
    conn = sqlite3.connect(admin_db)
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in conn.execute("SELECT * FROM provider_balance_snapshots ORDER BY fetched_at, id")
        ]
    finally:
        conn.close()


def _table_rows(db_path: str, table: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute('SELECT * FROM "' + table + '" ORDER BY 1').fetchall()
    finally:
        conn.close()


def _portal_pool(
    pool_id: str = "tokens_5h",
    window: str = "5h",
    *,
    unit: str = "%",
    used: object = 30,
    remaining: object = 70,
    limit: object = 100,
    reset_at: object = UTC_RESET,
    unlimited: bool = False,
    state: str = "ok",
    **extra,
) -> dict:
    pool = {
        "id": pool_id,
        "window": window,
        "unit": unit,
        "limit": limit,
        "used": used,
        "remaining": remaining,
        "reset_at": reset_at,
        "unlimited": unlimited,
        "state": state,
    }
    pool.update(extra)
    return pool


def _subscription_envelope(
    provider_id: str = "kimi-coding",
    *,
    fetched_at: str | None = None,
    cached: bool = False,
    pools: list[dict] | None = None,
    items: list[dict] | None = None,
    extra: dict | None = None,
) -> dict:
    if fetched_at is None:
        fetched_at = _ts(seconds=-10)
    if items is None:
        items = [
            {
                "type": "wallet",
                "currency": "CNY",
                "remaining": "12.34",
                "total": "20.00",
                "used": "7.66",
                "unlimited": False,
                "available": True,
                "secret": SENTINEL_ITEM,
            }
        ]
    if pools is None:
        pools = [
            _portal_pool(
                "tokens_5h", "5h", used=30, remaining=70, reset_at=UTC_RESET,
                secret=SENTINEL_POOL, upstream_error_body=SENTINEL_RAW,
            ),
            _portal_pool("tokens_week", "week", used=82, remaining=18, reset_at=WEEK_RESET),
            _portal_pool("tokens_month_total", "month_total", used=100, remaining=0, reset_at=MONTH_RESET),
            _portal_pool(
                "tokens_month_code", "month_code", unit="credits", used=40, remaining=60, limit=100,
                reset_at=MONTH_RESET,
            ),
            _portal_pool("tokens_month", "month", used=10, remaining=90, reset_at=None),
        ]
    envelope = {
        "provider_id": provider_id,
        "preset_id": "kimi-coding" if provider_id == "kimi-coding" else provider_id,
        "ok": True,
        "status": "ok",
        "adapter": "kimi_coding_quota",
        "parser_version": 1,
        "experimental": True,
        "fetched_at": fetched_at,
        "cached": cached,
        "balance": {"items": items},
        "quota": {"pools": pools},
        "reason": None,
        "error": None,
        "upstream_status": 200,
        "upstream_url": SENTINEL_URL,
        "api_key": SENTINEL_KEY,
        "raw_body": SENTINEL_RAW,
    }
    if extra:
        envelope.update(extra)
    return envelope


def _latest_row(
    provider_id: str,
    *,
    provider_name: str | None = None,
    preset_id: str | None = None,
    support: str = "experimental",
    unsupported_reason: str | None = None,
    status: str | None = "ok",
    fetched_at: str | None = None,
    error_code: str | None = None,
    pools: list[dict] | None = None,
    items: list[dict] | None = None,
    enabled: bool = True,
) -> dict:
    latest = None
    if status is not None:
        if fetched_at is None:
            fetched_at = _ts(seconds=-10)
        latest = {
            "status": status,
            "fetched_at": fetched_at,
            "error_code": error_code,
            "balance": {"items": items if items is not None else []},
            "quota": {"pools": pools if pools is not None else []},
        }
    return {
        "provider_id": provider_id,
        "provider_name": provider_name or provider_id,
        "preset_id": preset_id or ("kimi-coding" if provider_id == "kimi-coding" else "deepseek"),
        "enabled": enabled,
        "support": support,
        "unsupported_reason": unsupported_reason,
        "latest": latest,
        "last_success_at": fetched_at if status == "ok" else None,
    }


def _blocks_text(blocks: list[dict]) -> str:
    parts: list[str] = []
    for block in blocks:
        if block.get("component") == "Text":
            parts.append(str(block.get("text") or ""))
        elif block.get("component") == "Table":
            parts.append(str(block.get("title") or ""))
            parts.append(" ".join(str(col) for col in (block.get("columns") or [])))
            if block.get("empty"):
                parts.append(str(block.get("empty")))
            for row in block.get("rows") or []:
                parts.append(" ".join(str(cell) for cell in row))
        elif block.get("component") == "BarChart":
            parts.append(str(block.get("title") or ""))
            parts.append(json.dumps(block.get("series") or [], ensure_ascii=False))
    return "\n".join(parts)


def _tables(blocks: list[dict]) -> list[dict]:
    return [block for block in blocks if block.get("component") == "Table"]


def _find_table(blocks: list[dict], title_keyword: str) -> dict:
    for table in _tables(blocks):
        if title_keyword in str(table.get("title") or ""):
            return table
    raise AssertionError("没有找到标题含「%s」的表格：%r" % (title_keyword, [b.get("title") for b in blocks]))


def _quota_cells(blocks: list[dict]) -> list[str]:
    table = _find_table(blocks, "上游余额与额度") if any(
        b.get("component") == "Table" and "上游余额与额度" in str(b.get("title") or "") for b in blocks
    ) else _tables(blocks)[0]
    index = (table.get("columns") or []).index("套餐额度")
    return [str(row[index]) for row in table.get("rows") or [] if len(row) > index]


class SubscriptionQuotaWindowBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = str(root / "admin.db")
        self.registry = str(root / "reg.db")
        AuthStore(self.admin).initialize()
        _registry(
            self.registry,
            [
                ("kimi-coding", "Kimi Coding", 1, "kimi-coding"),
                ("zhipu-coding", "智谱 Coding", 1, "zhipu-coding"),
                ("deepseek", "DeepSeek 主号", 1, "deepseek"),
                ("openai", "OpenAI", 1, "openai"),
                ("nobalance", "无余额模板", 1, "nobalance"),
                ("ghost", "未知模板", 1, "ghost"),
                ("empty-ok", "空额度接入方", 1, "deepseek"),
            ],
        )
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", self.admin),
            mock.patch.object(main, "REGISTRY_DB", self.registry),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:9"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-token"),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _list_result_with_rows(self, rows: list[dict]) -> tuple[dict, list[dict], str]:
        payload = {"sampled_at": UTC_RESET, "providers": rows}
        # 统一口径以 #191 为准：list_provider_balances 会对缺失/过期支持类接入方自动 query_balances(refresh=false)。
        # 这里的构造数据均为新鲜快照；若实现仍触发刷新，也用桩挡住网络并保留首读结果。
        with mock.patch.object(provider_balance, "latest_balances", return_value=(200, payload)), \
                mock.patch.object(provider_balance, "query_balances", side_effect=RuntimeError("unexpected auto refresh")):
            result = chat_tools.dispatch("list_provider_balances", {})
        self.assertTrue(result.get("ok"), result)
        blocks, diag = chat_a2ui.blocks_for_tool("list_provider_balances", result, "p")
        self.assertEqual(diag, [])
        return result, blocks, _blocks_text(blocks)

    def _list_windows(self, pools: list[dict]) -> list[dict]:
        row = _latest_row("kimi-coding", pools=pools, items=[])
        result, _blocks, _text = self._list_result_with_rows([row])
        self.assertIsInstance(result["providers"][0].get("quota_windows"), list,
                              "list_provider_balances 行需按设计带 quota_windows")
        return result["providers"][0]["quota_windows"]

    def _query_tool(self, args: dict, *, gateway_side_effect=None, gateway_return=None,
                    presets: list[dict] | None = PRESETS, presets_error: Exception | None = None):
        gateway_patch = mock.patch.object(
            provider_balance, "_gateway_call",
            side_effect=gateway_side_effect if gateway_side_effect is not None else None,
            return_value=gateway_return,
        )
        if presets_error is not None:
            presets_patch = mock.patch.object(provider_balance, "load_gateway_presets", side_effect=presets_error)
        else:
            presets_patch = mock.patch.object(provider_balance, "load_gateway_presets", return_value=presets)
        with presets_patch, gateway_patch as gateway:
            result = chat_tools.dispatch("query_provider_balance", args)
        return result, gateway


class QuotaWindowFormattingTests(SubscriptionQuotaWindowBase):
    """AC-1：额度窗口标签、百分比、状态、重置文案与页面 src/lib/providerBalance.ts 同口径。"""

    def test_ac1_window_labels_match_page_rules(self) -> None:
        groups = [
            [("5h", "5h"), ("5_hour", "5h"), ("5_hours", "5h"), ("week", "周"), ("weekly", "周")],
            [("7d", "周"), ("day", "日"), ("daily", "日"), ("24h", "日"), ("month", "月")],
            [
                ("monthly", "月"),
                ("month_total", "月总额度"),
                ("monthly_total", "月总额度"),
                ("month_code", "月编程额度"),
                ("monthly_code", "月编程额度"),
            ],
            [("hourly", "小时"), ("1h", "小时"), ("", "额度"), ("custom_window", "custom_window"), ("WEEK", "周")],
        ]
        for group in groups:
            pools = [
                _portal_pool("p%d" % index, window, used=10, remaining=90)
                for index, (window, _expected) in enumerate(group)
            ]
            windows = self._list_windows(pools)
            self.assertEqual(len(windows), len(group))
            self.assertEqual(
                [item.get("window_label") for item in windows],
                [expected for _window, expected in group],
            )
            for pool, window in zip(pools, windows):
                for key, value in pool.items():
                    self.assertEqual(window.get(key), value, key)

    def test_ac1_percent_state_reset_match_page_rules(self) -> None:
        cases = [
            (_portal_pool("p1", "5h", used=30, remaining=70), 30, 70, "正常", "at"),
            (_portal_pool("p2", "5h", used=82, remaining=18), 82, 18, "偏高", "at"),
            (_portal_pool("p3", "5h", used=79.9, remaining=20.1), 79.9, 20.1, "正常", "at"),
            (_portal_pool("p4", "5h", used=80, remaining=20), 80, 20, "偏高", "at"),
            (_portal_pool("p5", "5h", used=100, remaining=0), 100, 0, "已用尽", "at"),
            (_portal_pool("p6", "5h", used=150, remaining=-50), 100, 0, "已用尽", "at"),
            (_portal_pool("p7", "5h", used=None, remaining=20), 80, 20, "偏高", "at"),
            (
                _portal_pool("p8", "5h", used=None, remaining=None, reset_at=None),
                None, None, "未知", "missing",
            ),
            (_portal_pool("p9", "5h", used=30, remaining=None), 30, 70, "正常", "at"),
            (
                _portal_pool("p10", "5h", used=None, remaining=None, unlimited=True, reset_at=None),
                None, None, "无限", "unlimited",
            ),
            (_portal_pool("p11", "5h", used=0, remaining=0), 0, 0, "已用尽", "at"),
            (
                _portal_pool("p12", "5h", used=None, remaining=None, state="exhausted", reset_at=None),
                None, None, "已用尽", "missing",
            ),
            (
                _portal_pool("p13", "5h", unit="credits", used=40, remaining=60, limit=100),
                40, 60, "正常", "at",
            ),
            (
                _portal_pool("p14", "5h", unit="tokens", used=2, remaining=8, limit=None),
                20, 80, "正常", "at",
            ),
            (
                _portal_pool("p15", "5h", unit="tokens", used=None, remaining=25, limit=100),
                75, 25, "正常", "at",
            ),
            (
                _portal_pool("p16", "5h", unit="credits", used=82.46, remaining=17.54, limit=100),
                82.5, 17.5, "偏高", "at",
            ),
            (
                _portal_pool("p17", "5h", unit="credits", used=40, remaining=20, limit=100),
                40, 20, "正常", "at",
            ),
        ]
        for start in range(0, len(cases), 5):
            batch = cases[start:start + 5]
            windows = self._list_windows([case[0] for case in batch])
            self.assertEqual(len(windows), len(batch))
            for (pool, used, remaining, state, reset_kind), window in zip(batch, windows):
                with self.subTest(pool=pool["id"]):
                    self.assertEqual(window.get("used_percent"), used)
                    self.assertEqual(window.get("remaining_percent"), remaining)
                    self.assertEqual(window.get("state_text"), state)
                    reset_text = str(window.get("reset_text") or "")
                    if reset_kind == "at":
                        self.assertIn(str(pool.get("reset_at")), reset_text)
                        self.assertNotIn("+08:00", reset_text)
                    elif reset_kind == "missing":
                        self.assertEqual(reset_text, "重置时间未知")
                    else:
                        self.assertEqual(reset_text, "不设重置")

        blocks = self._list_result_with_rows(
            [_latest_row("kimi-coding", pools=[case[0] for case in cases[:5]], items=[])]
        )[1]
        cell = _quota_cells(blocks)[0]
        for expected in ("已用 30%", "剩余 70%", "正常", "已用 82%", "剩余 18%", "偏高",
                         "已用 79.9%", "剩余 20.1%", "已用 80%", "已用 100%", "剩余 0%", "已用尽"):
            self.assertIn(expected, cell)

        missing_blocks = self._list_result_with_rows(
            [_latest_row("kimi-coding", pools=[cases[7][0]], items=[])]
        )[1]
        missing_cell = _quota_cells(missing_blocks)[0]
        self.assertIn("已用 —", missing_cell)
        self.assertIn("剩余 —", missing_cell)
        self.assertIn("重置时间未知", missing_cell)
        self.assertNotIn("0%", missing_cell)

    def test_ac1_reason_and_error_text_match_page(self) -> None:
        unsupported_fn = getattr(provider_balance, "unsupported_reason_text", None)
        error_fn = getattr(provider_balance, "error_text", None)
        self.assertTrue(callable(unsupported_fn), "provider_balance 需提供 unsupported_reason_text(code)")
        self.assertTrue(callable(error_fn), "provider_balance 需提供 error_text(code, upstream_status)")

        expected_reasons = {
            "unknown_preset": "接入方模板不存在",
            "no_adapter": "这个模板没有声明余额能力",
            "no_public_api": "上游没有公开余额接口",
            "requires_admin_key": "需要管理员密钥才能查询",
            "requires_cloud_credentials": "需要云账号凭证才能查询",
            "inference_key_not_accepted": "推理密钥不能查询余额",
            "custom_required": "自定义接入方需要自行实现余额查询",
            "no_active_plan": "当前没有有效套餐",
            "gateway_endpoint_missing": "网关版本较旧，还没有余额查询接口",
            "presets_unavailable": "暂时读不到网关模板目录",
            "unsupported": "模板声明不支持余额查询",
        }
        for code, text in expected_reasons.items():
            self.assertEqual(provider_balance.ERROR_TEXT.get(code), text, code)
            self.assertEqual(unsupported_fn(code), text, code)
        self.assertEqual(unsupported_fn("some_new_reason"), "不支持查询上游余额（some_new_reason）")
        self.assertEqual(unsupported_fn(None), "不支持查询上游余额")
        self.assertEqual(unsupported_fn("balance_timeout"), "上游余额接口超时")

        self.assertEqual(provider_balance.ERROR_TEXT.get("forbidden"), "没有权限查询上游余额")
        self.assertEqual(provider_balance.ERROR_TEXT.get("unauthorized"), "会话已失效，请重新登录")
        self.assertEqual(error_fn("balance_timeout"), "上游余额接口超时")
        self.assertEqual(error_fn("balance_http_error", 401), "上游余额接口返回错误（HTTP 401）")
        self.assertEqual(error_fn("balance_http_error"), "上游余额接口返回错误")
        self.assertEqual(error_fn("brand_new_code"), "余额查询失败（brand_new_code）")
        self.assertEqual(error_fn(None, 502), "余额查询失败（HTTP 502）")
        self.assertEqual(error_fn(None), "余额查询失败")
        for code, text in provider_balance.ERROR_TEXT.items():
            self.assertRegex(text, r"[\u4e00-\u9fa5]", code)


class SubscriptionQuotaChatTests(SubscriptionQuotaWindowBase):
    """AC-1：对话查询/刷新、派生字段、A2UI 两张表与页面一致。"""

    def test_ac1_query_tool_windows_refresh_snapshot_and_a2ui_two_tables(self) -> None:
        envelope_a = _subscription_envelope(fetched_at=_ts(seconds=-30))
        envelope_b = _subscription_envelope(fetched_at=_ts(seconds=-10))
        result, gateway = self._query_tool(
            {"provider_id": "kimi-coding"},
            gateway_side_effect=[(envelope_a, None)],
        )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("provider_id"), "kimi-coding")
        self.assertEqual(result.get("provider_name"), "Kimi Coding")
        self.assertEqual(result.get("support"), "experimental")
        self.assertTrue(result.get("experimental"))
        self.assertEqual(result.get("fetched_at"), envelope_a["fetched_at"])
        self.assertFalse(result.get("cached"))
        self.assertTrue(result.get("history_recorded"))
        self.assertFalse(gateway.call_args.kwargs.get("refresh", False))
        self.assertEqual(result["balance"]["items"][0]["remaining"], "12.34")
        self.assertIn("pools", result["quota"])
        windows = result.get("quota_windows")
        self.assertIsInstance(windows, list)
        self.assertEqual([item.get("window_label") for item in windows],
                         ["5h", "周", "月总额度", "月编程额度", "月"])
        self.assertEqual(windows[0].get("used_percent"), 30)
        self.assertEqual(windows[0].get("remaining_percent"), 70)
        self.assertEqual(windows[0].get("state_text"), "正常")
        self.assertIn(UTC_RESET, str(windows[0].get("reset_text")))
        self.assertEqual(windows[2].get("state_text"), "已用尽")
        self.assertEqual(windows[3].get("state_text"), "正常")
        self.assertEqual(windows[4].get("reset_text"), "重置时间未知")
        serialized = json.dumps(result, ensure_ascii=False)
        for forbidden in (SENTINEL_URL, SENTINEL_KEY, SENTINEL_RAW, SENTINEL_ITEM, SENTINEL_POOL,
                          "upstream_url", "api_key", "raw_body"):
            self.assertNotIn(forbidden, serialized)

        blocks, diag = chat_a2ui.blocks_for_tool("query_provider_balance", result, "p")
        self.assertEqual(diag, [])
        tables = _tables(blocks)
        self.assertEqual(len(tables), 2, [b.get("title") for b in blocks])
        balance_table = _find_table(blocks, "余额")
        quota_table = _find_table(blocks, "额度窗口")
        self.assertIn("币种", balance_table["columns"])
        self.assertIn("类型", balance_table["columns"])
        self.assertTrue(any("剩余" in col for col in balance_table["columns"]))
        balance_cells = " ".join(
            " ".join(str(cell) for cell in row) for row in balance_table["rows"]
        )
        for expected in ("CNY", "12.34", "20.00"):
            self.assertIn(expected, balance_cells)
        self.assertTrue("钱包余额" in balance_cells or "wallet" in balance_cells)
        for column_keyword in ("窗口", "状态", "已用", "剩余", "重置"):
            self.assertTrue(
                any(column_keyword in col for col in quota_table["columns"]),
                (column_keyword, quota_table["columns"]),
            )
        quota_cells = " ".join(
            " ".join(str(cell) for cell in row) for row in quota_table["rows"]
        )
        for expected in ("5h", "已用 30%", "剩余 70%", "正常", UTC_RESET,
                         "月总额度", "已用 100%", "剩余 0%", "已用尽",
                         "月编程额度", "已用 40%", "剩余 60%", "重置时间未知"):
            self.assertIn(expected, quota_cells)
        summary_text = "\n".join(str(b.get("text") or "") for b in blocks if b.get("component") == "Text")
        self.assertTrue("Kimi Coding" in summary_text or "kimi-coding" in summary_text, summary_text)
        self.assertIn("实验性", summary_text)
        self.assertIn(str(envelope_a["fetched_at"]), summary_text)
        self.assertIn("实时结果", summary_text)
        self.assertIn("快照", summary_text)
        block_blob = _blocks_text(blocks)
        for forbidden in (SENTINEL_URL, SENTINEL_KEY, SENTINEL_RAW, SENTINEL_ITEM, SENTINEL_POOL):
            self.assertNotIn(forbidden, block_blob)

        refreshed, refresh_gateway = self._query_tool(
            {"provider_id": "kimi-coding", "refresh": True},
            gateway_side_effect=[(envelope_b, None)],
        )
        self.assertTrue(refreshed.get("ok"), refreshed)
        self.assertTrue(refresh_gateway.call_args.kwargs.get("refresh"))
        self.assertEqual(refreshed.get("fetched_at"), envelope_b["fetched_at"])
        self.assertFalse(refreshed.get("cached"))
        self.assertTrue(refreshed.get("history_recorded"))

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "query_balances", side_effect=RuntimeError("fresh snapshots")):
            list_result = chat_tools.dispatch("list_provider_balances", {"provider_ids": "kimi-coding"})
            status, latest = provider_balance.latest_balances(
                ["kimi-coding"], registry_db=self.registry, admin_db=self.admin,
                gateway_base_url="http://127.0.0.1:9", admin_token="gw-token",
            )
            with mock.patch.object(
                balance_history, "_now_utc", return_value=_now() + timedelta(minutes=10)
            ):
                hist_status, hist = provider_balance.history(
                    "kimi-coding", registry_db=self.registry, admin_db=self.admin,
                )
        self.assertTrue(list_result.get("ok"), list_result)
        row = list_result["providers"][0]
        self.assertEqual(row.get("fetched_at"), refreshed.get("fetched_at"))
        self.assertEqual(row.get("quota_windows"), refreshed.get("quota_windows"))
        self.assertEqual(status, 200)
        self.assertEqual(latest["providers"][0]["latest"]["fetched_at"], refreshed.get("fetched_at"))
        self.assertEqual(latest["providers"][0]["latest"]["quota"], refreshed.get("quota"))
        self.assertEqual(hist_status, 200)
        self.assertTrue(any(snap.get("fetched_at") == refreshed.get("fetched_at") for snap in hist["snapshots"]))

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(envelope_b, None)):
            page_status, page_body = provider_balance.query_provider_balance(
                "kimi-coding", refresh=True, registry_db=self.registry, admin_db=self.admin,
                gateway_base_url="http://127.0.0.1:9", admin_token="gw-token",
            )
        self.assertEqual(page_status, 200)
        self.assertEqual(page_body.get("balance"), refreshed.get("balance"))
        self.assertEqual(page_body.get("quota"), refreshed.get("quota"))
        self.assertEqual(page_body.get("fetched_at"), refreshed.get("fetched_at"))

        before_cached = len(_snapshot_rows(self.admin))
        cached_envelope = _subscription_envelope(fetched_at=_ts(seconds=-10), cached=True)
        cached_result, _cached_gateway = self._query_tool(
            {"provider_id": "kimi-coding"},
            gateway_side_effect=[(cached_envelope, None)],
        )
        self.assertTrue(cached_result.get("ok"), cached_result)
        self.assertTrue(cached_result.get("cached"))
        self.assertFalse(cached_result.get("history_recorded"))
        self.assertEqual(len(_snapshot_rows(self.admin)), before_cached)
        cached_blocks, _diag = chat_a2ui.blocks_for_tool("query_provider_balance", cached_result, "p")
        self.assertIn("缓存结果", _blocks_text(cached_blocks))

        no_pools_envelope = _subscription_envelope(fetched_at=_ts(seconds=-30), pools=[])
        no_pools_result, _ = self._query_tool(
            {"provider_id": "kimi-coding"},
            gateway_side_effect=[(no_pools_envelope, None)],
        )
        self.assertTrue(no_pools_result.get("ok"), no_pools_result)
        self.assertEqual(no_pools_result.get("quota_windows"), [])
        no_pools_blocks, _diag = chat_a2ui.blocks_for_tool("query_provider_balance", no_pools_result, "p")
        no_pools_text = _blocks_text(no_pools_blocks)
        self.assertIn("无套餐额度", no_pools_text)
        self.assertNotIn("0%", no_pools_text)

    def test_ac1_list_tool_enriches_rows_and_keeps_table_column_order(self) -> None:
        kimi_pools = [
            _portal_pool("tokens_5h", "5h", used=30, remaining=70, reset_at=UTC_RESET),
            _portal_pool("tokens_week", "week", used=82, remaining=18, reset_at=WEEK_RESET),
            _portal_pool("tokens_month_total", "month_total", used=100, remaining=0, reset_at=MONTH_RESET),
            _portal_pool(
                "tokens_month_code", "month_code", unit="credits", used=40, remaining=60, limit=100,
                reset_at=MONTH_RESET,
            ),
            _portal_pool("tokens_month", "month", used=10, remaining=90, reset_at=None),
            _portal_pool("tokens_6h", "6h", used=5, remaining=95, reset_at=UTC_RESET),
        ]
        kimi_payload = {
            "balance": {
                "items": [
                    {
                        "type": "wallet",
                        "currency": "CNY",
                        "remaining": "12.34",
                        "total": "20.00",
                        "secret": SENTINEL_ITEM,
                    }
                ]
            },
            "quota": {"pools": kimi_pools},
            "extra_secret": SENTINEL_RAW,
        }
        kimi_fetched_at = _ts(seconds=-10)
        _insert_snapshot(
            self.admin, snapshot_id="s-kimi", provider_id="kimi-coding",
            fetched_at=kimi_fetched_at, payload=kimi_payload,
        )
        _insert_snapshot(
            self.admin, snapshot_id="s-deepseek-old", provider_id="deepseek",
            fetched_at=_ts(seconds=-20), preset_id="deepseek", adapter="deepseek_balance",
            payload={"balance": {"items": [{"type": "cash", "currency": "CNY", "remaining": "1.00"}]}},
        )
        _insert_snapshot(
            self.admin, snapshot_id="s-deepseek-err", provider_id="deepseek",
            fetched_at=_ts(seconds=-5), status="error", error_code="balance_timeout",
            preset_id="deepseek", adapter="deepseek_balance", payload={},
        )
        _insert_snapshot(
            self.admin, snapshot_id="s-zhipu", provider_id="zhipu-coding",
            fetched_at=_ts(seconds=-8), preset_id="zhipu-coding", adapter="zhipu_coding_quota",
            payload={
                "balance": {"items": []},
                "quota": {"pools": []},
            },
        )
        _insert_snapshot(
            self.admin, snapshot_id="s-empty", provider_id="empty-ok",
            fetched_at=_ts(seconds=-6), preset_id="deepseek", adapter="deepseek_balance",
            payload={
                "balance": {"items": [{"type": "cash", "currency": "CNY", "remaining": "5.00", "total": "5.00"}]},
                "quota": {"pools": []},
            },
        )
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "query_balances", side_effect=RuntimeError("fresh snapshots")), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            result = chat_tools.dispatch("list_provider_balances", {})
            blocks, diag = chat_a2ui.blocks_for_tool("list_provider_balances", result, "p")
        gateway.assert_not_called()
        self.assertTrue(result.get("ok"), result)
        # 与 #191 统一口径兼容：新鲜快照不触发自动刷新；若实现返回 refresh 摘要则应为 attempted=false。
        if isinstance(result.get("refresh"), dict):
            self.assertFalse(result["refresh"].get("attempted"))

        self.assertEqual(diag, [])
        rows = {item["provider_id"]: item for item in result["providers"]}
        self.assertEqual(
            set(rows),
            {"kimi-coding", "zhipu-coding", "deepseek", "openai", "nobalance", "ghost", "empty-ok"},
        )
        kimi = rows["kimi-coding"]
        self.assertEqual(kimi.get("support_label"), "实验性支持")
        self.assertIsNone(kimi.get("unsupported_reason_text"))
        self.assertIsNone(kimi.get("error_text"))
        self.assertEqual(kimi.get("latest_status"), "ok")
        self.assertEqual(kimi.get("fetched_at"), kimi_fetched_at)
        self.assertEqual(len(kimi.get("quota_pools") or []), 5, "list_provider_balances 保留 5 条额度池上限")
        windows = kimi.get("quota_windows")
        self.assertIsInstance(windows, list)
        self.assertEqual(len(windows), 5)
        self.assertEqual([item.get("window_label") for item in windows],
                         ["5h", "周", "月总额度", "月编程额度", "月"])
        serialized = json.dumps(result, ensure_ascii=False)
        for forbidden in (SENTINEL_ITEM, SENTINEL_RAW, SENTINEL_POOL):
            self.assertNotIn(forbidden, serialized)

        deepseek = rows["deepseek"]
        self.assertEqual(deepseek.get("support_label"), "支持")
        self.assertEqual(deepseek.get("latest_status"), "error")
        self.assertEqual(deepseek.get("error_code"), "balance_timeout")
        self.assertEqual(deepseek.get("error_text"), "上游余额接口超时")
        self.assertEqual(deepseek.get("quota_windows"), [])

        openai = rows["openai"]
        self.assertEqual(openai.get("support"), "unsupported")
        self.assertEqual(openai.get("support_label"), "不支持")
        self.assertEqual(openai.get("unsupported_reason"), "requires_admin_key")
        self.assertEqual(openai.get("unsupported_reason_text"), "需要管理员密钥才能查询")
        self.assertIsNone(openai.get("latest_status"))
        self.assertEqual(openai.get("quota_windows"), [])
        self.assertEqual(rows["ghost"].get("unsupported_reason_text"), "接入方模板不存在")
        self.assertEqual(rows["ghost"].get("support_label"), "不支持")
        self.assertEqual(rows["nobalance"].get("unsupported_reason_text"), "这个模板没有声明余额能力")
        self.assertEqual(rows["nobalance"].get("support_label"), "不支持")

        table = _find_table(blocks, "上游余额与额度")
        self.assertEqual(table["columns"], ["接入方", "支持", "快照状态", "余额", "套餐额度", "查询时间"])
        by_provider = {}
        for row in table["rows"]:
            by_provider[row[0]] = row
        kimi_row = by_provider["Kimi Coding"]
        self.assertIn("实验性支持", kimi_row[1])
        self.assertNotIn("未查询", kimi_row[2])
        self.assertIn("12.34", kimi_row[3])
        self.assertIn("20.00", kimi_row[3])
        self.assertIn("CNY", kimi_row[3])
        self.assertNotIn("%", kimi_row[3])
        quota_cell = kimi_row[4]
        for expected in (
            "5h", "已用 30%", "剩余 70%", UTC_RESET, "正常",
            "周", "已用 82%", "剩余 18%", "偏高",
            "月总额度", "已用 100%", "剩余 0%", "已用尽",
            "月编程额度", "已用 40%", "剩余 60%", "重置时间未知",
        ):
            self.assertIn(expected, quota_cell)
        self.assertNotIn("6h", quota_cell)
        self.assertNotIn("CNY", quota_cell)

        deepseek_row = by_provider["DeepSeek 主号"]
        self.assertIn("支持", deepseek_row[1])
        self.assertIn("上游余额接口超时", deepseek_row[2])
        for name in ("OpenAI", "无余额模板", "未知模板"):
            row = by_provider[name]
            self.assertIn("不支持", row[1])
            self.assertEqual(row[2], "未查询")
            self.assertNotIn("0%", row[4])
        self.assertIn("需要管理员密钥才能查询", by_provider["OpenAI"][1])
        self.assertIn("接入方模板不存在", by_provider["未知模板"][1])
        self.assertIn("这个模板没有声明余额能力", by_provider["无余额模板"][1])
        empty_row = by_provider["空额度接入方"]
        self.assertNotIn("0%", empty_row[4])
        self.assertNotIn("0 /", empty_row[4])

    def test_ac1_tool_declarations_and_system_prompt_guide_balance_tools(self) -> None:
        names = [item["function"]["name"] for item in chat_tools.tool_schemas()]
        self.assertEqual(len(names), len(set(names)), "只读工具声明不得重名")
        self.assertIn("query_provider_balance", names)
        self.assertIn("list_provider_balances", names)
        schemas = {item["function"]["name"]: item["function"] for item in chat_tools.tool_schemas()}
        query_schema = schemas["query_provider_balance"]
        self.assertIn("provider_id", query_schema["parameters"]["required"])
        properties = query_schema["parameters"]["properties"]
        self.assertEqual(properties["provider_id"]["type"], "string")
        self.assertEqual(properties.get("refresh", {}).get("type"), "boolean")
        self.assertIn("查询", query_schema["description"])
        self.assertIn("刷新", query_schema["description"])
        prompt = chat_routes.SYSTEM_PROMPT
        self.assertIn("query_provider_balance", prompt)
        self.assertIn("list_provider_balances", prompt)
        self.assertIn("刷新", prompt)


class SubscriptionQuotaBoundaryTests(SubscriptionQuotaWindowBase):
    """AC-2：不支持/无套餐/失败原因、不伪造 0、参数校验、快照与权限边界。"""

    def test_ac2_unsupported_no_plan_catalog_unavailable_show_reason_without_fake_zero(self) -> None:
        cases = [
            ("openai", "requires_admin_key", "需要管理员密钥才能查询"),
            ("nobalance", "no_adapter", "这个模板没有声明余额能力"),
            ("ghost", "unknown_preset", "接入方模板不存在"),
        ]
        for provider_id, reason, reason_text in cases:
            with self.subTest(provider=provider_id):
                result, gateway = self._query_tool(
                    {"provider_id": provider_id},
                    gateway_side_effect=[RuntimeError("should not call gateway")],
                )
                gateway.assert_not_called()
                self.assertTrue(result.get("ok"), result)
                self.assertEqual(result.get("status"), "unsupported")
                self.assertEqual(result.get("support"), "unsupported")
                self.assertEqual(result.get("unsupported_reason"), reason)
                self.assertEqual(result.get("reason_text"), reason_text)
                self.assertEqual(result.get("balance"), {"items": []})
                self.assertEqual(result.get("quota"), {"pools": []})
                self.assertEqual(result.get("quota_windows"), [])
                self.assertFalse(result.get("history_recorded"))
                self.assertEqual(_snapshot_rows(self.admin), [])
                blocks, diag = chat_a2ui.blocks_for_tool("query_provider_balance", result, "p")
                self.assertEqual(diag, [])
                self.assertEqual(_tables(blocks), [], "不支持场景只给文本提示，不渲染空表或进度条")
                self.assertTrue(all(b.get("component") == "Text" for b in blocks))
                text = _blocks_text(blocks)
                self.assertIn("不支持：", text)
                self.assertIn(reason_text, text)
                self.assertNotIn("0%", text)

        catalog_result, catalog_gateway = self._query_tool(
            {"provider_id": "kimi-coding"}, presets_error=RuntimeError("catalog down"),
        )
        catalog_gateway.assert_not_called()
        self.assertTrue(catalog_result.get("ok"), catalog_result)
        self.assertEqual(catalog_result.get("status"), "unsupported")
        self.assertEqual(catalog_result.get("support"), "unknown")
        self.assertEqual(catalog_result.get("unsupported_reason"), "presets_unavailable")
        self.assertEqual(catalog_result.get("reason_text"), "暂时读不到网关模板目录")
        self.assertEqual(catalog_result.get("quota_windows"), [])
        self.assertEqual(_snapshot_rows(self.admin), [])
        catalog_blocks, _diag = chat_a2ui.blocks_for_tool("query_provider_balance", catalog_result, "p")
        catalog_text = _blocks_text(catalog_blocks)
        self.assertIn("暂时读不到网关模板目录", catalog_text)
        self.assertNotIn("0%", catalog_text)

        no_plan_body = {
            "provider_id": "kimi-coding",
            "preset_id": "kimi-coding",
            "ok": True,
            "status": "unsupported",
            "adapter": "kimi_coding_quota",
            "parser_version": 1,
            "experimental": True,
            "fetched_at": None,
            "cached": False,
            "balance": {"items": []},
            "quota": {"pools": []},
            "reason": "no_active_plan",
            "error": None,
            "upstream_status": None,
        }
        no_plan_result, no_plan_gateway = self._query_tool(
            {"provider_id": "kimi-coding"},
            gateway_return=(no_plan_body, None),
        )
        self.assertEqual(no_plan_gateway.call_count, 1)
        self.assertTrue(no_plan_result.get("ok"), no_plan_result)
        self.assertEqual(no_plan_result.get("status"), "unsupported")
        self.assertEqual(no_plan_result.get("support"), "unsupported")
        self.assertEqual(no_plan_result.get("unsupported_reason"), "no_active_plan")
        self.assertEqual(no_plan_result.get("reason_text"), "当前没有有效套餐")
        self.assertEqual(no_plan_result.get("quota_windows"), [])
        self.assertEqual(no_plan_result.get("balance"), {"items": []})
        self.assertEqual(no_plan_result.get("quota"), {"pools": []})
        self.assertFalse(no_plan_result.get("history_recorded"))
        self.assertEqual(_snapshot_rows(self.admin), [])
        no_plan_blocks, _diag = chat_a2ui.blocks_for_tool("query_provider_balance", no_plan_result, "p")
        self.assertTrue(all(b.get("component") == "Text" for b in no_plan_blocks))
        no_plan_text = _blocks_text(no_plan_blocks)
        self.assertIn("当前没有有效套餐", no_plan_text)
        self.assertNotIn("0%", no_plan_text)
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(no_plan_body, None)):
            page_status, page_body = provider_balance.query_provider_balance(
                "kimi-coding", registry_db=self.registry, admin_db=self.admin,
                gateway_base_url="http://127.0.0.1:9", admin_token="gw-token",
            )
        self.assertEqual(page_status, 200)
        self.assertEqual(page_body.get("status"), "unsupported")
        self.assertEqual(page_body.get("reason"), "no_active_plan")

        with mock.patch.object(provider_balance, "load_gateway_presets", side_effect=RuntimeError("catalog down")), \
                mock.patch.object(provider_balance, "query_balances", side_effect=RuntimeError("catalog down")):
            list_catalog = chat_tools.dispatch("list_provider_balances", {"provider_ids": "kimi-coding"})
            list_blocks, _diag = chat_a2ui.blocks_for_tool("list_provider_balances", list_catalog, "p")
        row = list_catalog["providers"][0]
        self.assertEqual(row.get("support"), "unknown")
        self.assertEqual(row.get("support_label"), "能力未知")
        self.assertEqual(row.get("unsupported_reason_text"), "暂时读不到网关模板目录")
        support_cell = _find_table(list_blocks, "上游余额与额度")["rows"][0][1]
        self.assertTrue("能力未知" in support_cell or "不支持" in support_cell, support_cell)
        self.assertIn("暂时读不到网关模板目录", support_cell)

    def test_ac2_failure_readable_error_snapshot_and_isolation(self) -> None:
        registry_before = _table_rows(self.registry, "providers")
        error_body = {
            "provider_id": "kimi-coding",
            "preset_id": "kimi-coding",
            "ok": False,
            "status": "error",
            "error": "balance_http_error",
            "upstream_status": 401,
            "fetched_at": _ts(seconds=-10),
            "upstream_url": SENTINEL_URL,
            "api_key": SENTINEL_KEY,
            "raw_body": SENTINEL_RAW,
        }
        failure, gateway = self._query_tool(
            {"provider_id": "kimi-coding"},
            gateway_side_effect=[(error_body, None)],
        )
        self.assertEqual(gateway.call_count, 1)
        self.assertFalse(failure.get("ok"), failure)
        self.assertEqual(failure.get("code"), "balance_http_error")
        readable = str(failure.get("error_text") or failure.get("error") or "")
        self.assertIn("上游余额接口返回错误", readable)
        self.assertIn("HTTP 401", readable)
        self.assertEqual(failure.get("upstream_status"), 401)
        self.assertTrue(failure.get("history_recorded"))
        serialized = json.dumps(failure, ensure_ascii=False)
        for forbidden in (SENTINEL_URL, SENTINEL_KEY, SENTINEL_RAW):
            self.assertNotIn(forbidden, serialized)
        failure_blocks, _diag = chat_a2ui.blocks_for_tool("query_provider_balance", failure, "p")
        self.assertTrue(all(b.get("component") == "Text" for b in failure_blocks))
        failure_text = _blocks_text(failure_blocks)
        self.assertIn("上游余额接口返回错误", failure_text)
        self.assertIn("HTTP 401", failure_text)
        self.assertNotIn("0%", failure_text)
        self.assertNotIn(SENTINEL_KEY, failure_text)

        timeout_failure, _timeout_gateway = self._query_tool(
            {"provider_id": "zhipu-coding"},
            gateway_return=({"error": "balance_timeout"}, 504),
        )
        self.assertFalse(timeout_failure.get("ok"), timeout_failure)
        self.assertEqual(timeout_failure.get("code"), "balance_timeout")
        timeout_readable = str(timeout_failure.get("error_text") or timeout_failure.get("error") or "")
        self.assertIn("上游余额接口超时", timeout_readable)
        self.assertTrue(timeout_failure.get("history_recorded"))
        timeout_blocks, _diag = chat_a2ui.blocks_for_tool("query_provider_balance", timeout_failure, "p")
        self.assertIn("上游余额接口超时", _blocks_text(timeout_blocks))
        self.assertNotIn("0%", _blocks_text(timeout_blocks))

        rows = _snapshot_rows(self.admin)
        by_provider: dict[str, list[dict]] = {}
        for row in rows:
            by_provider.setdefault(row["provider_id"], []).append(row)
        self.assertEqual(len(by_provider.get("kimi-coding") or []), 1)
        self.assertEqual(by_provider["kimi-coding"][0]["status"], "error")
        self.assertEqual(by_provider["kimi-coding"][0]["error_code"], "balance_http_error")
        self.assertEqual(by_provider["kimi-coding"][0]["payload_json"], "{}")
        self.assertEqual(by_provider["zhipu-coding"][0]["error_code"], "balance_timeout")
        self.assertEqual(by_provider["zhipu-coding"][0]["payload_json"], "{}")

        ok_fetched_at = _ts(seconds=-10)
        ok_envelope = _subscription_envelope("deepseek", fetched_at=ok_fetched_at)
        ok_envelope.update({
            "preset_id": "deepseek", "adapter": "deepseek_balance", "experimental": False,
        })
        ok_envelope["quota"]["pools"] = [_portal_pool("wallet_5h", "5h", used=10, remaining=90)]
        ok_envelope["balance"]["items"] = [
            {"type": "wallet", "currency": "CNY", "remaining": "12.34", "total": "20.00", "unlimited": False}
        ]
        other, _ = self._query_tool({"provider_id": "deepseek"}, gateway_return=(ok_envelope, None))
        self.assertTrue(other.get("ok"), other)
        self.assertEqual(other.get("fetched_at"), ok_fetched_at)
        self.assertEqual(_table_rows(self.registry, "providers"), registry_before)

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "query_balances", side_effect=RuntimeError("fresh snapshots")):
            list_result = chat_tools.dispatch("list_provider_balances", {})
        listed = {item["provider_id"]: item for item in list_result["providers"]}
        self.assertEqual(listed["kimi-coding"].get("latest_status"), "error")
        self.assertEqual(listed["kimi-coding"].get("error_code"), "balance_http_error")
        self.assertEqual(listed["kimi-coding"].get("error_text"), "上游余额接口返回错误")
        self.assertEqual(listed["zhipu-coding"].get("error_text"), "上游余额接口超时")
        self.assertEqual(listed["deepseek"].get("latest_status"), "ok")
        self.assertEqual(listed["deepseek"].get("fetched_at"), ok_fetched_at)
        self.assertEqual(listed["deepseek"].get("quota_windows")[0].get("used_percent"), 10)

    def test_ac2_query_tool_argument_validation_no_gateway_no_snapshot(self) -> None:
        with mock.patch.object(provider_balance, "query_provider_balance") as service:
            for args, keyword in (
                ({}, "provider_id"),
                ({"provider_id": None}, "provider_id"),
                ({"provider_id": 123}, "provider_id"),
                ({"provider_id": "kimi-coding", "refresh": "yes"}, "refresh"),
                ({"provider_id": "kimi-coding", "refresh": 1}, "refresh"),
            ):
                with self.subTest(args=args):
                    result = chat_tools.dispatch("query_provider_balance", args)
                    self.assertFalse(result.get("ok"), result)
                    message = str(result.get("error") or "")
                    self.assertTrue(keyword in message or "布尔" in message or "编号" in message, message)
            service.assert_not_called()
        self.assertEqual(_snapshot_rows(self.admin), [])

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            bad_id = chat_tools.dispatch("query_provider_balance", {"provider_id": "Bad ID"})
            missing = chat_tools.dispatch("query_provider_balance", {"provider_id": "nope"})
        gateway.assert_not_called()
        self.assertFalse(bad_id.get("ok"), bad_id)
        self.assertTrue("接入方编号" in str(bad_id.get("error") or "")
                        or bad_id.get("code") == "invalid_provider_id", bad_id)
        self.assertFalse(missing.get("ok"), missing)
        self.assertTrue("没有这个接入方" in str(missing.get("error") or "")
                        or missing.get("code") == "provider_not_found", missing)
        self.assertEqual(_snapshot_rows(self.admin), [])

    def test_ac2_permissions_visibility_and_forbidden_roles_never_reach_service(self) -> None:
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("query_provider_balance"), "provider_balance.read")
        self.assertEqual(perm.tool_action("query_provider_balance"), "provider_balance.read")
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("list_provider_balances"), "provider_balance.read")
        self.assertEqual(perm.tool_action("list_provider_balances"), "provider_balance.read")

        read_tool_names = [item["function"]["name"] for item in chat_tools.tool_schemas()]
        self.assertEqual(len(read_tool_names), len(chat_tools.READ_TOOLS))
        self.assertIn("query_provider_balance", read_tool_names)
        self.assertIn("list_provider_balances", read_tool_names)
        for role in INTERNAL_ROLES:
            schema_names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            self.assertIn("query_provider_balance", schema_names, role)
            self.assertIn("list_provider_balances", schema_names, role)
            self.assertTrue(chat_routes._tool_allowed(role, "query_provider_balance", {"provider_id": "kimi-coding"}), role)
            self.assertTrue(chat_routes._tool_allowed(role, "list_provider_balances", {}), role)
        for role in FORBIDDEN_ROLES:
            schema_names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            self.assertNotIn("query_provider_balance", schema_names, role)
            self.assertNotIn("list_provider_balances", schema_names, role)
            self.assertFalse(chat_routes._tool_allowed(role, "query_provider_balance", {"provider_id": "kimi-coding"}), role)
            self.assertFalse(chat_routes._tool_allowed(role, "list_provider_balances", {}), role)
            self.assertFalse(perm.evaluate(role, "provider_balance.read").allowed, role)

        for role in FORBIDDEN_ROLES:
            with self.subTest(role=role), \
                    mock.patch.object(provider_balance, "query_provider_balance") as service, \
                    mock.patch.object(provider_balance, "latest_balances") as latest, \
                    mock.patch.object(provider_balance, "_gateway_call") as gateway:
                denied_query = chat_routes.run_tool(
                    "query_provider_balance", {"provider_id": "kimi-coding"}, role=role,
                )
                denied_list = chat_routes.run_tool("list_provider_balances", {}, role=role)
                self.assertFalse(denied_query.get("ok"), denied_query)
                self.assertIn("权限", str(denied_query.get("error") or ""))
                self.assertFalse(denied_list.get("ok"), denied_list)
                self.assertIn("权限", str(denied_list.get("error") or ""))
                service.assert_not_called()
                latest.assert_not_called()
                gateway.assert_not_called()
        self.assertEqual(_snapshot_rows(self.admin), [])

        for index, role in enumerate(INTERNAL_ROLES):
            with self.subTest(role=role):
                envelope = _subscription_envelope(fetched_at=_ts(seconds=-40 + index * 10))
                with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                        mock.patch.object(provider_balance, "_gateway_call", return_value=(envelope, None)):
                    result = chat_routes.run_tool(
                        "query_provider_balance", {"provider_id": "kimi-coding"}, role=role,
                    )
                self.assertTrue(result.get("ok"), result)
        self.assertEqual(len(_snapshot_rows(self.admin)), len(INTERNAL_ROLES))

        for method, path in (
            ("POST", "/api/providers/deepseek/balance"),
            ("POST", "/api/providers/balances/query"),
            ("GET", "/api/providers/deepseek/balance/history"),
            ("GET", "/api/providers/balances/latest"),
        ):
            self.assertEqual(perm.classify_route(method, path), ("action", "provider_balance.read"))
        for role in INTERNAL_ROLES:
            self.assertTrue(perm.evaluate(role, "provider_balance.read").allowed, role)


class ExistingBalanceContractGuardTests(SubscriptionQuotaWindowBase):
    """既有页面余额服务、快照口径、权限与 list_provider_balances 契约回归守卫。"""

    def test_guard_page_service_snapshot_policy_permissions_and_list_contract(self) -> None:
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            status, unsupported = provider_balance.query_provider_balance(
                "nobalance", registry_db=self.registry, admin_db=self.admin,
                gateway_base_url="http://127.0.0.1:9", admin_token="gw-token",
            )
        self.assertEqual(status, 200)
        self.assertEqual(unsupported.get("status"), "unsupported")
        self.assertEqual(unsupported.get("reason"), "no_adapter")
        gateway.assert_not_called()
        self.assertEqual(_snapshot_rows(self.admin), [])

        envelope = _subscription_envelope(fetched_at=_ts(seconds=-15))
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(envelope, None)):
            status, ok_body = provider_balance.query_provider_balance(
                "kimi-coding", registry_db=self.registry, admin_db=self.admin,
                gateway_base_url="http://127.0.0.1:9", admin_token="gw-token",
            )
        self.assertEqual(status, 200)
        self.assertTrue(ok_body.get("history_recorded"))
        blob = json.dumps(ok_body, ensure_ascii=False)
        for forbidden in (SENTINEL_URL, SENTINEL_KEY, SENTINEL_RAW, SENTINEL_ITEM, SENTINEL_POOL):
            self.assertNotIn(forbidden, blob)
        snapshots = _snapshot_rows(self.admin)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0]["status"], "ok")
        self.assertNotIn(SENTINEL_ITEM, snapshots[0]["payload_json"])
        self.assertNotIn(SENTINEL_POOL, snapshots[0]["payload_json"])

        cached_envelope = _subscription_envelope(fetched_at=_ts(seconds=-10), cached=True)
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(cached_envelope, None)):
            _status, cached_body = provider_balance.query_provider_balance(
                "kimi-coding", registry_db=self.registry, admin_db=self.admin,
                gateway_base_url="http://127.0.0.1:9", admin_token="gw-token",
            )
        self.assertFalse(cached_body.get("history_recorded"))
        self.assertEqual(len(_snapshot_rows(self.admin)), 1)

        error_envelope = {"status": "error", "error": "balance_timeout", "fetched_at": _ts(seconds=-5)}
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(error_envelope, None)):
            error_status, error_body = provider_balance.query_provider_balance(
                "kimi-coding", registry_db=self.registry, admin_db=self.admin,
                gateway_base_url="http://127.0.0.1:9", admin_token="gw-token",
            )
        self.assertEqual(error_status, 502)
        self.assertEqual(error_body.get("error"), "balance_timeout")
        self.assertTrue(error_body.get("history_recorded"))
        rows = _snapshot_rows(self.admin)
        self.assertEqual([row["status"] for row in rows], ["ok", "error"])
        self.assertEqual(rows[-1]["error_code"], "balance_timeout")
        self.assertEqual(rows[-1]["payload_json"], "{}")

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
            latest_status, latest = provider_balance.latest_balances(
                ["kimi-coding"], registry_db=self.registry, admin_db=self.admin,
                gateway_base_url="http://127.0.0.1:9", admin_token="gw-token",
            )
            with mock.patch.object(
                balance_history, "_now_utc", return_value=_now() + timedelta(minutes=10)
            ):
                hist_status, hist = provider_balance.history(
                    "kimi-coding", registry_db=self.registry, admin_db=self.admin,
                )
        self.assertEqual(latest_status, 200)
        self.assertEqual(latest["providers"][0]["latest"]["status"], "error")
        self.assertEqual(latest["providers"][0]["latest"]["error_code"], "balance_timeout")
        self.assertEqual(latest["providers"][0]["latest"]["balance"], {"items": []})
        self.assertEqual(latest["providers"][0]["latest"]["quota"], {"pools": []})
        self.assertEqual(hist_status, 200)
        self.assertEqual(len(hist["snapshots"]), 2)
        self.assertEqual(hist["snapshots"][0]["status"], "error")
        self.assertEqual(hist["snapshots"][1]["status"], "ok")

        pools = [_portal_pool("p%d" % index, "5h", used=index + 1, remaining=99 - index) for index in range(6)]
        mock_row = _latest_row(
            "kimi-coding",
            pools=pools,
            items=[{"type": "wallet", "currency": "CNY", "remaining": "12.34", "total": "20.00", "secret": SENTINEL_ITEM}],
        )
        result, blocks, text = self._list_result_with_rows([mock_row])
        if isinstance(result.get("refresh"), dict):
            self.assertFalse(result["refresh"].get("attempted"))
        item = result["providers"][0]
        self.assertEqual(len(item.get("quota_pools") or []), 5)
        self.assertEqual(len(item.get("balances") or []), 1)
        for key in (
            "provider_id", "provider_name", "enabled", "support", "unsupported_reason",
            "latest_status", "fetched_at", "error_code", "last_success_at", "balances", "quota_pools",
        ):
            self.assertIn(key, item)
        self.assertNotIn(SENTINEL_ITEM, json.dumps(result, ensure_ascii=False))
        self.assertIn("sampled_at", result)
        self.assertEqual(result.get("returned"), 1)
        table = _find_table(blocks, "上游余额与额度")
        self.assertEqual(table["columns"], ["接入方", "支持", "快照状态", "余额", "套餐额度", "查询时间"])
        self.assertIn("12.34", table["rows"][0][3])
        self.assertNotIn("%", table["rows"][0][3])
        self.assertNotIn(SENTINEL_ITEM, text)

        self.assertEqual(perm.READ_TOOL_ACTIONS["list_provider_balances"], "provider_balance.read")
        self.assertEqual(perm.tool_action("list_provider_balances"), "provider_balance.read")
        for method, path in (
            ("POST", "/api/providers/deepseek/balance"),
            ("POST", "/api/providers/balances/query"),
            ("GET", "/api/providers/deepseek/balance/history"),
            ("GET", "/api/providers/balances/latest"),
        ):
            self.assertEqual(perm.classify_route(method, path), ("action", "provider_balance.read"))
        for role in FORBIDDEN_ROLES:
            self.assertFalse(perm.evaluate(role, "provider_balance.read").allowed, role)


if __name__ == "__main__":
    unittest.main()
