"""议题 #181：查询单个接入方上游余额的对话线测试。

覆盖：
- 对话读工具 `query_provider_balance` 的声明、动作映射、角色裁剪与执行前拒绝；
- 与页面路由 `POST /api/providers/{id}/balance` 调用同一个服务函数、返回白名单一致；
- `refresh=false` / `refresh=true` 透传、快照与历史/最新摘要同步；
- 不支持、模板目录不可用、上游失败、超时、网关不可达与参数校验语义；
- A2UI 仅用既有 Text/Table 展示支持状态、不支持/失败原因、余额与额度、抓取时间与缓存标记；
- 失败与无权限不写配置、不产生用量事件、不触达网关；`list_provider_balances` 在快照新鲜时不额外出站
  （历史守卫；其自动刷新与 `refresh` 摘要按 #191 统一口径，本议题不改该工具，也不与 #183 只读历史工具混测）。

说明：与 #183（历史查询工具）、#184（批量查询工具）、#191（扩展现有快照工具）并行，
工具总数随合并顺序变化，本文件与同步更新的既有用例只断言声明/映射/角色清单的集合关系，不写死全局计数；
#182 在 `query_provider_balance` 结果上叠加的 `quota_windows` 与可读文案字段允许出现，不作为本议题断言全集。
"""

from __future__ import annotations

import json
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
    _text_of,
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
]

SENTINEL_SECRET = "sk-SENTINEL-181-secret-0123456789abcdef"
SENTINEL_UPSTREAM = "https://secret-181.upstream.example/v1"
SENTINEL_RAW = "RAW-UPSTREAM-BODY-SENTINEL-181"
SENTINEL_ITEM = "item-secret-sentinel-181"
SENTINEL_POOL = "pool-secret-sentinel-181"
SENTINEL_FIELDS = (SENTINEL_SECRET, SENTINEL_UPSTREAM, SENTINEL_RAW, SENTINEL_ITEM, SENTINEL_POOL)

SUCCESS_KEYS = {
    "ok", "provider_id", "provider_name", "enabled", "preset_id", "status", "support",
    "experimental", "fetched_at", "cached", "balance", "quota", "history_recorded",
}
UNSUPPORTED_REQUIRED_KEYS = {
    "ok", "status", "support", "unsupported_reason", "reason_text",
    "balance", "quota", "history_recorded",
}
FAILURE_REQUIRED_KEYS = {"ok", "error", "code", "history_recorded"}
# #182 在本工具结果上叠加的字段；允许出现，避免 #181 的白名单断言在 #182 合并后漂移。
DERIVED_182_KEYS = {"quota_windows", "support_label", "unsupported_reason_text", "error_text"}
SUCCESS_ALLOWED_KEYS = SUCCESS_KEYS | DERIVED_182_KEYS
UNSUPPORTED_ALLOWED_KEYS = SUCCESS_KEYS | {"unsupported_reason", "reason_text"} | DERIVED_182_KEYS
FAILURE_ALLOWED_KEYS = FAILURE_REQUIRED_KEYS | {"upstream_status"} | {"error_text"}


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_registry(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1, type TEXT);
        CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, model_kind TEXT, native_format TEXT, priority INTEGER, enabled INTEGER);
        INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES
            ('deepseek', 'DeepSeek 主号', 'DEEPSEEK_API_KEY', 1, 'deepseek'),
            ('exp', '实验接入方', 'EXP_API_KEY', 1, 'exp'),
            ('openai', 'OpenAI', 'OPENAI_API_KEY', 1, 'openai'),
            ('nobalance', '无余额模板', 'NOBALANCE_API_KEY', 1, 'nobalance'),
            ('disabled', '停用接入方', 'DEEPSEEK_API_KEY', 0, 'deepseek');
        INSERT INTO endpoints VALUES ('e-1', 'deepseek', 'm-alpha', 'chat', 'openai_chat', 10, 1);
        """
    )
    conn.commit()
    conn.close()


def _make_usage(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE usage_events (request_id TEXT PRIMARY KEY, ts TEXT, model TEXT, status_code INTEGER);
        CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO usage_events VALUES ('baseline-181', '2026-12-31T00:00:00Z', 'm-alpha', 200);
        INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
        """
    )
    conn.commit()
    conn.close()


def _ok_envelope(
    provider_id: str = "deepseek",
    *,
    preset_id: str | None = "deepseek",
    fetched_at: str = "2026-12-31T02:30:00Z",
    cached: bool = False,
    experimental: bool = False,
    remaining: str = "12.34",
    total: str = "20.00",
    adapter: str = "deepseek_balance",
) -> dict:
    return {
        "provider_id": provider_id,
        "preset_id": preset_id,
        "ok": True,
        "status": "ok",
        "adapter": adapter,
        "parser_version": 1,
        "experimental": experimental,
        "fetched_at": fetched_at,
        "cached": cached,
        "balance": {
            "items": [
                {
                    "type": "wallet",
                    "currency": "CNY",
                    "remaining": remaining,
                    "total": total,
                    "used": "7.66",
                    "unlimited": False,
                    "available": True,
                    "secret": SENTINEL_ITEM,
                    "components": [{"name": "cash", "amount": remaining, "secret": SENTINEL_ITEM}],
                }
            ]
        },
        "quota": {
            "pools": [
                {
                    "id": "tokens_5h",
                    "window": "5h",
                    "unit": "%",
                    "limit": 100,
                    "used": 30,
                    "remaining": 70,
                    "reset_at": "2026-12-31T07:30:00Z",
                    "unlimited": False,
                    "state": "active",
                    "upstream_host": SENTINEL_POOL,
                }
            ]
        },
        "reason": None,
        "error": None,
        "upstream_status": None,
        "upstream_url": SENTINEL_UPSTREAM,
        "api_key": SENTINEL_SECRET,
        "raw_response": SENTINEL_RAW,
    }


class ChatProviderBalanceQueryBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin_db = str(root / "admin.db")
        self.registry_db = str(root / "registry.db")
        self.usage_db = str(root / "usage.db")
        self.keys_db = str(root / "keys.db")
        AuthStore(self.admin_db).initialize()
        _make_registry(Path(self.registry_db))
        _make_usage(Path(self.usage_db))
        sqlite3.connect(self.keys_db).close()
        self.role = "platform_admin"
        self.ctx = {
            "account_id": "acc-181",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "s1",
        }
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", self.admin_db),
            mock.patch.object(main, "REGISTRY_DB", self.registry_db),
            mock.patch.object(main, "USAGE_DB", self.usage_db),
            mock.patch.object(main, "KEYS_DB", self.keys_db),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:9"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-token"),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _tool(self, args: dict | None = None, *, role: str = "platform_admin") -> dict:
        result = chat_tools.dispatch("query_provider_balance", args or {}, role=role)
        self.assertIsInstance(result, dict)
        self.assertNotIn("没有这个工具", str(result.get("error") or ""), result)
        return result

    def _snapshots(self) -> list[dict]:
        conn = sqlite3.connect(self.admin_db)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM provider_balance_snapshots ORDER BY fetched_at, id"
                )
            ]
        finally:
            conn.close()

    def _provider_rows(self) -> list[tuple]:
        conn = sqlite3.connect(self.registry_db)
        try:
            return conn.execute(
                "SELECT id, name, credential_ref, enabled, type FROM providers ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def _endpoint_rows(self) -> list[tuple]:
        conn = sqlite3.connect(self.registry_db)
        try:
            return conn.execute("SELECT * FROM endpoints ORDER BY id").fetchall()
        finally:
            conn.close()

    def _usage_count(self) -> int:
        conn = sqlite3.connect(self.usage_db)
        try:
            return conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]
        finally:
            conn.close()


class QueryProviderBalanceToolTests(ChatProviderBalanceQueryBase):
    def test_tool_declared_mapped_visible_and_inventory_consistent(self) -> None:
        names = {item["name"] for item in chat_tools.READ_TOOLS}
        declared = {item["name"] for item in chat_tools.DECLARATIONS}
        self.assertIn("query_provider_balance", names)
        self.assertEqual(names, declared)
        self.assertEqual(len(chat_tools.READ_TOOLS), len(chat_tools.DECLARATIONS))
        self.assertEqual(len(declared), len(names), "工具名不得重复")
        self.assertEqual(set(perm.READ_TOOL_ACTIONS), declared)
        self.assertEqual(perm.READ_TOOL_ACTIONS["query_provider_balance"], "provider_balance.read")
        self.assertEqual(perm.tool_action("query_provider_balance"), "provider_balance.read")

        declaration = next(
            item for item in chat_tools.DECLARATIONS if item["name"] == "query_provider_balance"
        )
        self.assertIn("provider_id", declaration.get("required") or [])
        self.assertEqual(declaration["properties"]["provider_id"]["type"], "string")
        self.assertEqual(declaration["properties"]["refresh"]["type"], "boolean")
        self.assertTrue(callable(declaration.get("handler")))

        for role in perm.INTERNAL_ROLES:
            schema_names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            allowed = perm.evaluate(role, "provider_balance.read").allowed
            self.assertEqual("query_provider_balance" in schema_names, allowed, role)
            self.assertEqual(
                "query_provider_balance" in schema_names,
                "list_provider_balances" in schema_names,
                role,
            )
            self.assertEqual(
                chat_routes._tool_allowed(role, "query_provider_balance", {"provider_id": "deepseek"}),
                allowed,
                role,
            )

        for role in ("internal_member", "org_admin", "org_member", "machine"):
            schema_names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            self.assertNotIn("query_provider_balance", schema_names, role)
            self.assertFalse(
                chat_routes._tool_allowed(role, "query_provider_balance", {"provider_id": "deepseek"}),
                role,
            )

    async def test_query_success_matches_page_route_whitelist_and_redaction(self) -> None:
        envelope = _ok_envelope("deepseek", fetched_at="2026-12-31T02:30:00Z", remaining="12.34")
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(envelope, None)) as gateway, \
                mock.patch.object(
                    provider_balance,
                    "query_provider_balance",
                    wraps=provider_balance.query_provider_balance,
                ) as service:
            result = self._tool({"provider_id": "deepseek"})

        self.assertTrue(result.get("ok"), result)
        self.assertTrue(SUCCESS_KEYS <= set(result), "成功返回缺少白名单字段：" + repr(result))
        self.assertTrue(set(result) <= SUCCESS_ALLOWED_KEYS, "成功返回出现白名单外字段：" + repr(result))
        self.assertEqual(result["provider_id"], "deepseek")
        self.assertEqual(result["provider_name"], "DeepSeek 主号")
        self.assertTrue(result["enabled"])
        self.assertEqual(result["preset_id"], "deepseek")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["support"], "supported")
        self.assertFalse(result["experimental"])
        self.assertEqual(result["fetched_at"], "2026-12-31T02:30:00Z")
        self.assertFalse(result["cached"])
        self.assertEqual(result["balance"]["items"][0]["remaining"], "12.34")
        self.assertEqual(result["balance"]["items"][0]["total"], "20.00")
        self.assertEqual(result["quota"]["pools"][0]["id"], "tokens_5h")
        self.assertTrue(result["history_recorded"])
        serialized = json.dumps(result, ensure_ascii=False)
        for forbidden in SENTINEL_FIELDS + ("sk-", "adapter", "parser_version"):
            self.assertNotIn(forbidden, serialized)

        # 工具直接调用页面路由同一个服务函数，且带同一组配置
        self.assertTrue(service.called, "工具必须调用 provider_balance.query_provider_balance")
        kwargs = service.call_args.kwargs
        self.assertEqual(kwargs.get("refresh"), False)
        self.assertEqual(kwargs.get("registry_db"), main.REGISTRY_DB)
        self.assertEqual(kwargs.get("admin_db"), main.ADMIN_DB)
        self.assertEqual(kwargs.get("gateway_base_url"), main.GATEWAY_BASE_URL)
        self.assertEqual(kwargs.get("admin_token"), main.GATEWAY_ADMIN_TOKEN)
        gateway.assert_called_once()

        page_envelope = _ok_envelope(
            "deepseek", fetched_at="2026-12-31T02:31:00Z", remaining="12.34"
        )
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(page_envelope, None)):
            response = await self.client.post(
                "/api/providers/deepseek/balance", json={"refresh": False}
            )
        self.assertEqual(response.status_code, 200, response.text)
        page = response.json()
        self.assertEqual(page["fetched_at"], "2026-12-31T02:31:00Z")
        for key in (
            "provider_id", "provider_name", "enabled", "preset_id", "status",
            "experimental", "cached", "balance", "quota", "history_recorded",
        ):
            self.assertEqual(result[key], page[key], "对话与页面同字段不一致：" + key)
        expected_support = "experimental" if page["experimental"] else "supported"
        self.assertEqual(result["support"], expected_support)
        self.assertEqual(len(self._snapshots()), 2, "对话与页面各写一条同表快照")

    async def test_experimental_support_and_cached_hit_not_recorded(self) -> None:
        now = datetime.now(timezone.utc)
        exp_envelope = _ok_envelope(
            "exp",
            preset_id="exp",
            fetched_at=_iso(now - timedelta(minutes=2)),
            experimental=True,
            remaining="5.00",
            total="10.00",
            adapter="exp_quota",
        )
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(exp_envelope, None)):
            experimental = self._tool({"provider_id": "exp"})
        self.assertTrue(experimental.get("ok"), experimental)
        self.assertEqual(experimental["support"], "experimental")
        self.assertTrue(experimental["experimental"])
        self.assertTrue(experimental["history_recorded"])
        self.assertEqual(len(self._snapshots()), 1)

        cached_envelope = _ok_envelope(
            "deepseek",
            fetched_at=_iso(now - timedelta(seconds=30)),
            cached=True,
            remaining="9.99",
        )
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(cached_envelope, None)):
            cached = self._tool({"provider_id": "deepseek"})
        self.assertTrue(cached.get("ok"), cached)
        self.assertTrue(cached["cached"])
        self.assertFalse(cached["history_recorded"], "缓存命中不得写快照")
        self.assertEqual(len(self._snapshots()), 1)

    async def test_refresh_passthrough_and_snapshot_history_sync(self) -> None:
        now = datetime.now(timezone.utc)
        t1 = _iso(now - timedelta(minutes=2))
        t2 = _iso(now - timedelta(seconds=30))
        env1 = _ok_envelope("deepseek", fetched_at=t1, remaining="12.34", total="20.00")
        env2 = _ok_envelope("deepseek", fetched_at=t2, remaining="7.77", total="20.00")
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(
                    provider_balance,
                    "_gateway_call",
                    side_effect=[(env1, None), (env2, None)],
                ) as gateway:
            first = self._tool({"provider_id": "deepseek"})
            second = self._tool({"provider_id": "deepseek", "refresh": True})
        self.assertTrue(first.get("ok"), first)
        self.assertTrue(second.get("ok"), second)
        self.assertEqual([call.kwargs.get("refresh") for call in gateway.call_args_list], [False, True])
        self.assertEqual(first["fetched_at"], t1)
        self.assertEqual(second["fetched_at"], t2)
        self.assertFalse(first["cached"])
        self.assertFalse(second["cached"])
        self.assertEqual(second["balance"]["items"][0]["remaining"], "7.77")
        self.assertTrue(first["history_recorded"] and second["history_recorded"])

        rows = self._snapshots()
        self.assertEqual([row["fetched_at"] for row in rows], [t1, t2])

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
            listed = chat_tools.dispatch("list_provider_balances", {"provider_ids": "deepseek"})
        self.assertTrue(listed.get("ok"), listed)
        item = listed["providers"][0]
        self.assertEqual(item["latest_status"], "ok")
        self.assertEqual(item["fetched_at"], t2)
        self.assertEqual(item["balances"][0]["remaining"], "7.77")

        history_response = await self.client.get(
            "/api/providers/deepseek/balance/history?range=7d&limit=10"
        )
        self.assertEqual(history_response.status_code, 200, history_response.text)
        history = history_response.json()
        self.assertEqual([snap["fetched_at"] for snap in history["snapshots"]], [t2, t1])
        self.assertEqual(history["snapshots"][0]["status"], "ok")
        self.assertEqual(history["snapshots"][0]["balance"]["items"][0]["remaining"], "7.77")

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
            latest_response = await self.client.get("/api/providers/balances/latest")
        self.assertEqual(latest_response.status_code, 200, latest_response.text)
        latest = next(
            entry
            for entry in latest_response.json()["providers"]
            if entry["provider_id"] == "deepseek"
        )
        self.assertEqual(latest["latest"]["fetched_at"], t2)
        self.assertEqual(latest["latest"]["balance"]["items"][0]["remaining"], "7.77")

    async def test_unsupported_and_presets_unavailable_semantics(self) -> None:
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            unsupported = self._tool({"provider_id": "openai"})
        self.assertTrue(unsupported.get("ok"), unsupported)
        self.assertTrue(UNSUPPORTED_REQUIRED_KEYS <= set(unsupported), unsupported)
        self.assertTrue(set(unsupported) <= UNSUPPORTED_ALLOWED_KEYS, unsupported)
        self.assertEqual(unsupported["status"], "unsupported")
        self.assertEqual(unsupported["support"], "unsupported")
        self.assertEqual(unsupported["unsupported_reason"], "requires_admin_key")
        self.assertEqual(unsupported["reason_text"], provider_balance.ERROR_TEXT["requires_admin_key"])
        self.assertEqual(unsupported["balance"], {"items": []})
        self.assertEqual(unsupported["quota"], {"pools": []})
        self.assertFalse(unsupported["history_recorded"])
        gateway.assert_not_called()
        self.assertEqual(self._snapshots(), [])

        with mock.patch.object(provider_balance, "load_gateway_presets", side_effect=RuntimeError("down")), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            degraded = self._tool({"provider_id": "deepseek"})
        self.assertTrue(degraded.get("ok"), degraded)
        self.assertTrue(UNSUPPORTED_REQUIRED_KEYS <= set(degraded), degraded)
        self.assertTrue(set(degraded) <= UNSUPPORTED_ALLOWED_KEYS, degraded)
        self.assertEqual(degraded["status"], "unsupported")
        self.assertEqual(degraded["support"], "unknown")
        self.assertEqual(degraded["unsupported_reason"], "presets_unavailable")
        self.assertEqual(degraded["reason_text"], provider_balance.ERROR_TEXT["presets_unavailable"])
        self.assertFalse(degraded["history_recorded"])
        gateway.assert_not_called()
        self.assertEqual(self._snapshots(), [])

    async def test_failure_mapping_redaction_and_snapshot_recording(self) -> None:
        cases = [
            ("balance_http_error", {"error": "balance_http_error", "status": 401}, 502, 401, True),
            ("balance_timeout", {"error": "balance_timeout"}, 504, None, True),
            ("credential_unavailable", {"error": "credential_unavailable"}, 409, None, True),
            ("gateway_unreachable", {"error": "gateway_unreachable"}, 502, None, False),
            ("admin_token_not_configured", {"error": "admin_token_not_configured"}, 503, None, False),
        ]
        recorded_count = 0
        stamp_no = 0

        def next_stamp() -> str:
            nonlocal stamp_no
            stamp_no += 1
            return "2026-12-31T01:00:%02dZ" % stamp_no

        for code, gateway_body, gateway_status, upstream_status, recorded in cases:
            with self.subTest(code=code):
                payload = dict(gateway_body)
                payload.update(
                    {"upstream_url": SENTINEL_UPSTREAM, "raw_response": SENTINEL_RAW, "api_key": SENTINEL_SECRET}
                )
                with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                        mock.patch.object(provider_balance, "_now_iso", side_effect=next_stamp), \
                        mock.patch.object(
                            provider_balance, "_gateway_call", return_value=(payload, gateway_status)
                        ):
                    result = self._tool({"provider_id": "deepseek"})
                self.assertFalse(result.get("ok"), result)
                self.assertTrue(FAILURE_REQUIRED_KEYS <= set(result), result)
                self.assertTrue(set(result) <= FAILURE_ALLOWED_KEYS, result)
                self.assertEqual(result.get("code"), code, result)
                self.assertIn(provider_balance.ERROR_TEXT[code], str(result.get("error") or ""), result)
                self.assertEqual(result.get("upstream_status"), upstream_status, result)
                if upstream_status is not None:
                    self.assertIn("upstream_status", result)
                self.assertIsNone(result.get("status"), "失败结果不得把上游状态写进 status")
                self.assertEqual(result.get("history_recorded"), recorded, result)
                if code == "balance_http_error":
                    self.assertIn("401", str(result.get("error")))
                blob = json.dumps(result, ensure_ascii=False)
                for forbidden in SENTINEL_FIELDS + ("upstream_url", "raw_response"):
                    self.assertNotIn(forbidden, blob)
                if recorded:
                    recorded_count += 1
                self.assertEqual(len(self._snapshots()), recorded_count, code)

        rows = self._snapshots()
        self.assertEqual([row["status"] for row in rows], ["error", "error", "error"])
        self.assertEqual(
            [row["error_code"] for row in rows],
            ["balance_http_error", "balance_timeout", "credential_unavailable"],
        )

    async def test_argument_validation_and_bad_provider_id(self) -> None:
        with mock.patch.object(provider_balance, "query_provider_balance") as service, \
                mock.patch.object(provider_balance, "load_gateway_presets") as presets, \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            for bad_args in (
                {},
                {"provider_id": None},
                {"provider_id": 123},
                {"provider_id": ["deepseek"]},
                {"provider_id": "deepseek", "refresh": "yes"},
                {"provider_id": "deepseek", "refresh": 1},
                {"provider_id": "deepseek", "refresh": None},
            ):
                with self.subTest(args=bad_args):
                    result = self._tool(bad_args)
                    self.assertFalse(result.get("ok"), (bad_args, result))
                    self.assertRegex(str(result.get("error") or ""), r"[\u4e00-\u9fff]", bad_args)
            service.assert_not_called()
            presets.assert_not_called()
            gateway.assert_not_called()
        self.assertEqual(self._snapshots(), [])

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            for bad_id in ("Bad ID", "", "a" * 65, "UPPER"):
                with self.subTest(provider_id=bad_id):
                    result = self._tool({"provider_id": bad_id})
                    self.assertFalse(result.get("ok"), (bad_id, result))
                    self.assertTrue(FAILURE_REQUIRED_KEYS <= set(result), (bad_id, result))
                    self.assertTrue(set(result) <= FAILURE_ALLOWED_KEYS, (bad_id, result))
                    self.assertEqual(result.get("code"), "invalid_provider_id", (bad_id, result))
                    self.assertEqual(result.get("error"), provider_balance.ERROR_TEXT["invalid_provider_id"])
                    self.assertEqual(result.get("upstream_status"), None, (bad_id, result))
                    self.assertFalse(result.get("history_recorded"), result)
            missing = self._tool({"provider_id": "absent"})
            self.assertFalse(missing.get("ok"), missing)
            self.assertTrue(FAILURE_REQUIRED_KEYS <= set(missing), missing)
            self.assertTrue(set(missing) <= FAILURE_ALLOWED_KEYS, missing)
            self.assertEqual(missing.get("code"), "provider_not_found", missing)
            self.assertEqual(missing.get("error"), provider_balance.ERROR_TEXT["provider_not_found"])
            self.assertEqual(missing.get("upstream_status"), None, missing)
            self.assertFalse(missing.get("history_recorded"), missing)
            gateway.assert_not_called()
        self.assertEqual(self._snapshots(), [])

    async def test_list_provider_balances_fresh_snapshot_no_extra_outbound(self) -> None:
        fetched_at = _iso(datetime.now(timezone.utc) - timedelta(seconds=30))
        conn = sqlite3.connect(self.admin_db)
        conn.execute(
            "INSERT INTO provider_balance_snapshots"
            "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at, cached, error_code, payload_json)"
            " VALUES ('pb-guard-181', 'deepseek', 'deepseek', 'deepseek_balance', 'ok', ?, ?, 0, NULL, ?)",
            (
                fetched_at,
                fetched_at,
                json.dumps(
                    {
                        "balance": {"items": [{"type": "wallet", "currency": "CNY", "remaining": "12.34", "total": "20.00"}]},
                        "quota": {"pools": []},
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway, \
                mock.patch.object(provider_balance, "query_provider_balance") as query, \
                mock.patch.object(provider_balance, "query_balances") as batch_query:
            result = chat_tools.dispatch("list_provider_balances", {"provider_ids": "deepseek"})
        self.assertTrue(result.get("ok"), result)
        item = result["providers"][0]
        self.assertEqual(item["latest_status"], "ok")
        self.assertEqual(item["fetched_at"], fetched_at)
        self.assertEqual(item["balances"][0]["remaining"], "12.34")
        gateway.assert_not_called()
        query.assert_not_called()
        batch_query.assert_not_called()
        self.assertEqual(len(self._snapshots()), 1)

    async def test_failure_and_success_leave_config_usage_untouched(self) -> None:
        providers_before = self._provider_rows()
        endpoints_before = self._endpoint_rows()
        usage_before = self._usage_count()
        failure = {"error": "balance_timeout"}
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_now_iso", return_value="2026-12-31T01:00:00Z"), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(failure, 504)):
            failed = self._tool({"provider_id": "deepseek"})
        self.assertFalse(failed.get("ok"), failed)
        self.assertEqual(self._provider_rows(), providers_before)
        self.assertEqual(self._endpoint_rows(), endpoints_before)
        self.assertEqual(self._usage_count(), usage_before)
        rows = self._snapshots()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["status"], rows[0]["error_code"]), ("error", "balance_timeout"))
        self.assertEqual(rows[0]["payload_json"], "{}")

        success = _ok_envelope("deepseek", fetched_at="2026-12-31T02:00:00Z")
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(success, None)):
            ok = self._tool({"provider_id": "deepseek", "refresh": True})
        self.assertTrue(ok.get("ok"), ok)
        self.assertEqual(self._provider_rows(), providers_before)
        self.assertEqual(self._endpoint_rows(), endpoints_before)
        self.assertEqual(self._usage_count(), usage_before)
        rows = self._snapshots()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["status"], "ok")

    async def test_page_route_snapshot_and_history_sync_guard(self) -> None:
        now = datetime.now(timezone.utc)
        t1 = _iso(now - timedelta(minutes=2))
        t2 = _iso(now - timedelta(seconds=30))
        env1 = _ok_envelope("deepseek", fetched_at=t1, remaining="12.34", total="20.00")
        env2 = _ok_envelope("deepseek", fetched_at=t2, remaining="7.77", total="20.00")
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(
                    provider_balance,
                    "_gateway_call",
                    side_effect=[(env1, None), (env2, None)],
                ) as gateway:
            first = await self.client.post("/api/providers/deepseek/balance", json={})
            second = await self.client.post(
                "/api/providers/deepseek/balance", json={"refresh": True}
            )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertTrue(first.json()["history_recorded"])
        self.assertTrue(second.json()["history_recorded"])
        self.assertEqual([call.kwargs.get("refresh") for call in gateway.call_args_list], [False, True])
        rows = self._snapshots()
        self.assertEqual([row["fetched_at"] for row in rows], [t1, t2])

        history_response = await self.client.get(
            "/api/providers/deepseek/balance/history?range=7d&limit=10"
        )
        self.assertEqual(history_response.status_code, 200, history_response.text)
        history = history_response.json()
        self.assertEqual([snap["fetched_at"] for snap in history["snapshots"]], [t2, t1])
        self.assertEqual(history["snapshots"][0]["balance"]["items"][0]["remaining"], "7.77")

        cached_env = _ok_envelope("deepseek", fetched_at=_iso(now), cached=True, remaining="1.00")
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(cached_env, None)):
            cached = await self.client.post("/api/providers/deepseek/balance", json={})
        self.assertEqual(cached.status_code, 200, cached.text)
        self.assertFalse(cached.json()["history_recorded"])
        self.assertEqual(len(self._snapshots()), 2, "页面缓存命中同样不写快照")

    async def test_no_permission_rejected_before_service_gateway_and_snapshot(self) -> None:
        with mock.patch.object(provider_balance, "query_provider_balance") as service, \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            for role in ("internal_member", "org_admin", "org_member", "machine"):
                with self.subTest(role=role):
                    names = {
                        item["function"]["name"]
                        for item in chat_routes._tool_schemas(role)
                    }
                    self.assertNotIn("query_provider_balance", names, role)
                    self.assertFalse(
                        chat_routes._tool_allowed(
                            role, "query_provider_balance", {"provider_id": "deepseek"}
                        ),
                        role,
                    )
                    denied = chat_routes.run_tool(
                        "query_provider_balance", {"provider_id": "deepseek"}, role=role
                    )
                    self.assertFalse(denied.get("ok"), (role, denied))
                    self.assertIn("权限", str(denied.get("error") or ""), (role, denied))
            service.assert_not_called()
            gateway.assert_not_called()
        self.assertEqual(self._snapshots(), [])

        envelope = _ok_envelope("deepseek", fetched_at=_iso(datetime.now(timezone.utc)))
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(envelope, None)) as gateway:
            for role in perm.INTERNAL_ROLES:
                result = chat_routes.run_tool(
                    "query_provider_balance", {"provider_id": "deepseek"}, role=role
                )
                self.assertTrue(result.get("ok"), (role, result))
        self.assertEqual(gateway.call_count, len(perm.INTERNAL_ROLES))

    def test_a2ui_blocks_support_status_balance_quota_and_redaction(self) -> None:
        success = {
            "ok": True,
            "provider_id": "deepseek",
            "provider_name": "DeepSeek 主号",
            "enabled": True,
            "preset_id": "deepseek",
            "status": "ok",
            "support": "supported",
            "experimental": False,
            "fetched_at": "2026-12-31T02:30:00Z",
            "cached": False,
            "balance": {
                "items": [
                    {
                        "type": "wallet",
                        "currency": "CNY",
                        "remaining": "100.5",
                        "total": "200",
                        "used": "99.5",
                        "unlimited": False,
                    },
                    {"type": "grant", "currency": "USD", "unlimited": True},
                ]
            },
            "quota": {
                "pools": [
                    {
                        "id": "5h",
                        "window": "5h",
                        "unit": "credits",
                        "limit": 100,
                        "used": 60,
                        "remaining": 40,
                        "reset_at": "2026-12-31T07:30:00Z",
                    }
                ]
            },
            "history_recorded": True,
        }
        blocks, diagnostics = chat_a2ui.blocks_for_tool("query_provider_balance", success, "t0")
        self.assertEqual(diagnostics, [])
        self.assertTrue(blocks)
        self.assertTrue({item["component"] for item in blocks} <= {"Text", "Table"})
        blob = json.dumps(blocks, ensure_ascii=False)
        for needle in (
            "DeepSeek 主号",
            "deepseek",
            "支持",
            "100.5/200 CNY",
            "不限",
            "5h 40/100",
            "2026-12-31T07:30:00Z",
            "2026-12-31T02:30:00Z",
        ):
            self.assertIn(needle, blob)
        for forbidden in SENTINEL_FIELDS:
            self.assertNotIn(forbidden, blob)

        experimental = dict(
            success,
            support="experimental",
            experimental=True,
            cached=True,
            fetched_at="2026-12-31T03:00:00Z",
        )
        blocks, diagnostics = chat_a2ui.blocks_for_tool("query_provider_balance", experimental, "t1")
        self.assertEqual(diagnostics, [])
        self.assertTrue({item["component"] for item in blocks} <= {"Text", "Table"})
        blob = json.dumps(blocks, ensure_ascii=False)
        for needle in ("实验性", "缓存", "2026-12-31T03:00:00Z"):
            self.assertIn(needle, blob)

        unsupported = {
            "ok": True,
            "provider_id": "openai",
            "provider_name": "OpenAI",
            "enabled": True,
            "preset_id": "openai",
            "status": "unsupported",
            "support": "unsupported",
            "unsupported_reason": "requires_admin_key",
            "reason_text": provider_balance.ERROR_TEXT["requires_admin_key"],
            "experimental": False,
            "fetched_at": None,
            "cached": False,
            "balance": {"items": []},
            "quota": {"pools": []},
            "history_recorded": False,
        }
        blocks, diagnostics = chat_a2ui.blocks_for_tool("query_provider_balance", unsupported, "t2")
        self.assertEqual(diagnostics, [])
        self.assertTrue({item["component"] for item in blocks} <= {"Text", "Table"})
        blob = json.dumps(blocks, ensure_ascii=False)
        for needle in ("不支持", provider_balance.ERROR_TEXT["requires_admin_key"]):
            self.assertIn(needle, blob)

        unknown = dict(
            unsupported,
            support="unknown",
            unsupported_reason="presets_unavailable",
            reason_text=provider_balance.ERROR_TEXT["presets_unavailable"],
        )
        blocks, diagnostics = chat_a2ui.blocks_for_tool("query_provider_balance", unknown, "t3")
        self.assertEqual(diagnostics, [])
        self.assertTrue({item["component"] for item in blocks} <= {"Text", "Table"})
        blob = json.dumps(blocks, ensure_ascii=False)
        for needle in ("未知", provider_balance.ERROR_TEXT["presets_unavailable"]):
            self.assertIn(needle, blob)

        failure = {
            "ok": False,
            "error": "上游余额接口返回错误（HTTP 401）",
            "code": "balance_http_error",
            "upstream_status": 401,
            "history_recorded": True,
        }
        blocks, diagnostics = chat_a2ui.blocks_for_tool("query_provider_balance", failure, "t4")
        self.assertEqual(diagnostics, [])
        self.assertTrue(blocks)
        self.assertEqual(blocks[0]["component"], "Text")
        self.assertEqual(blocks[0].get("tone"), "warn")
        self.assertIn("上游余额接口返回错误（HTTP 401）", blocks[0].get("text", ""))


class QueryProviderBalanceChatFlowTests(ChatErrorClosingBase):
    def _snapshots(self) -> list[dict]:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM provider_balance_snapshots ORDER BY fetched_at, id"
                )
            ]
        finally:
            conn.close()

    def _latest_log_tool_calls(self) -> list[dict]:
        conn = sqlite3.connect(self.admin)
        try:
            row = conn.execute(
                "SELECT tool_calls_json FROM chat_turn_logs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            return json.loads(row[0]) if row and row[0] else []
        finally:
            conn.close()

    async def test_chat_sse_query_provider_balance_emits_a2ui_and_redacted_log(self) -> None:
        self.role = "platform_admin"
        fetched_at = _iso(datetime.now(timezone.utc) - timedelta(seconds=30))
        envelope = _ok_envelope("deepseek", fetched_at=fetched_at, remaining="12.34", total="20.00")

        def responder(index, body, request):
            if index == 0:
                return _reply(
                    body,
                    tool_calls=_tool_calls("query_provider_balance", {"provider_id": "deepseek"}),
                )
            return _reply(body, content="已查询 DeepSeek 余额。")

        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-token"), \
                mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(envelope, None)) as gateway:
            response, _fake = await self._post("查一下 deepseek 余额", responder=responder)

        self.assertEqual(response.status_code, 200, response.text)
        events = _sse_events(response)
        names = [name for name, _data in events]
        self.assertIn("tool.call", names)
        call_event = next(data for name, data in events if name == "tool.call")
        self.assertEqual(call_event.get("name"), "query_provider_balance")
        self.assertEqual(call_event.get("args", {}).get("provider_id"), "deepseek")
        results = [data for name, data in events if name == "tool.result"]
        self.assertTrue(results and results[0].get("ok"), results)
        self.assertIn("已查询 DeepSeek 余额。", _text_of(events))
        self.assertIn("done", names)

        a2ui_blob = json.dumps([data for name, data in events if name == "a2ui"], ensure_ascii=False)
        self.assertIn("DeepSeek", a2ui_blob)
        self.assertIn("12.34/20.00 CNY", a2ui_blob)
        for forbidden in SENTINEL_FIELDS:
            self.assertNotIn(forbidden, response.text)
            self.assertNotIn(forbidden, a2ui_blob)

        gateway.assert_called_once()
        self.assertFalse(gateway.call_args.kwargs.get("refresh", False))
        self.assertEqual(len(self._snapshots()), 1)

        tool_calls = self._latest_log_tool_calls()
        self.assertTrue(
            any(
                item.get("name") == "query_provider_balance" and item.get("ok") is True
                for item in tool_calls
            ),
            tool_calls,
        )
        log_blob = json.dumps(tool_calls, ensure_ascii=False)
        for forbidden in (SENTINEL_SECRET, SENTINEL_UPSTREAM, SENTINEL_ITEM, SENTINEL_POOL, SENTINEL_RAW):
            self.assertNotIn(forbidden, log_blob)


if __name__ == "__main__":
    unittest.main()
