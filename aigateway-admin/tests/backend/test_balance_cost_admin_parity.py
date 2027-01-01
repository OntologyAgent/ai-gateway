"""议题 #185：成本管理员查看上游余额与历史（页面线与对话线一致、无权限拒绝验收）。

测试方案：docs/test/185-成本管理员查看上游余额与历史.md。
本文件只放测试、测试数据与假网关/假模型（Mock），不改实现、设计、需求或 AC。
覆盖 AC-1 至 AC-3：
- AC-1：成本管理员页面余额单查/批量/历史/最新结果与平台超管一致，可显式查询但不获得配置/密钥/探测写权限，
  对话复用工具结果与页面一致且无敏感信息泄露；
- AC-2：无权限角色在页面与对话均被拒，且不触达网关、不写快照，保留既有允许功能；
- AC-3：成本管理员在对话线复用 #181/#183/#184/#191（及 #182/#187 叠加字段）完成单查/刷新、历史、
  批量与最新快照自动刷新，结果与页面一致；工具契约与权限按合并后全集核对，不写死全局数量。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import server.main as main
from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.system import provider_balance
from tests.backend.test_chat_error_closing import (
    ChatErrorClosingBase,
    _reply,
    _sse_events,
    _text_of,
)

SENTINEL_UPSTREAM_URL = "https://sentinel-185-upstream.invalid/secret"
SENTINEL_API_KEY = "SENTINEL-185-API-KEY-DO-NOT-LEAK"
SENTINEL_RAW_BODY = "SENTINEL-185-RAW-ERROR-BODY"
SENTINEL_ITEM_SECRET = "SENTINEL-185-ITEM-SECRET"
SENTINEL_QUOTA_SECRET = "SENTINEL-185-QUOTA-RAW"
SECRETS = (
    SENTINEL_UPSTREAM_URL,
    SENTINEL_API_KEY,
    SENTINEL_RAW_BODY,
    SENTINEL_ITEM_SECRET,
    SENTINEL_QUOTA_SECRET,
)

BALANCE_TOOLS = (
    "list_provider_balances",
    "query_provider_balance",
    "list_provider_balance_history",
    "query_provider_balances",
)
ALLOWED_ROLES = ("platform_admin", "ops", "cost_admin", "internal_readonly")
DENIED_ROLES = ("internal_member", "org_admin", "org_member", "machine")
BALANCE_ROUTES = (
    ("POST", "/api/providers/deepseek/balance", {}),
    ("POST", "/api/providers/balances/query", {}),
    ("GET", "/api/providers/deepseek/balance/history", None),
    ("GET", "/api/providers/balances/latest", None),
)
VOLATILE_KEYS = ("sampled_at", "queried_at", "from", "to")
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


def _now() -> datetime:
    return datetime.now(timezone.utc)


# 跨请求响应逐字段比较用固定时间锚点：同一进程内每次构造的 reset_at 一致，避免跨秒差 1 秒偶发失败。
_RESET_ANCHOR = _now()


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _without_keys(payload, keys=VOLATILE_KEYS):
    if isinstance(payload, dict):
        return {key: _without_keys(value, keys) for key, value in payload.items() if key not in keys}
    if isinstance(payload, list):
        return [_without_keys(value, keys) for value in payload]
    return payload


def _attention_provider(item: dict) -> str | None:
    if not isinstance(item, dict):
        return None
    return item.get("provider_id") or item.get("providerId")


def _quota_pool(
    pool_id: str = "tokens_5h",
    *,
    window: str = "5h",
    used: int = 85,
    remaining: int = 15,
    limit: int = 100,
    unit: str = "%",
    reset_at: str | None = None,
    state: str = "active",
) -> dict:
    return {
        "id": pool_id,
        "window": window,
        "unit": unit,
        "limit": limit,
        "used": used,
        "remaining": remaining,
        "reset_at": reset_at or _iso(_RESET_ANCHOR + timedelta(hours=5, minutes=30)),
        "unlimited": False,
        "state": state,
    }


class BalanceCostAdminBase(ChatErrorClosingBase):
    """临时管理库 / 登记库 + 假网关模板目录与余额调用记录；复用完整体检的 SSE 测试夹具。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.token_patch = mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-token")
        self.token_patch.start()
        self.provider_types: dict[str, str] = {}
        self._set_providers([
            ("deepseek", "DeepSeek 主号", 1, "deepseek"),
            ("exp", "套餐接入方", 1, "exp"),
            ("fresh", "新鲜接入方", 1, "deepseek"),
            ("openai", "OpenAI", 1, "openai"),
            ("nobalance", "无余额模板", 1, "nobalance"),
        ])
        # 成功信封/快照时间取相对现在过去的秒，避免与失败分支写错误快照的当前秒撞 (provider_id, fetched_at) 唯一索引。
        self.fetched_at = _iso(_now() - timedelta(seconds=45))
        self.gateway_calls: list[dict] = []
        self.presets_calls: list[dict] = []
        self.call_lock = threading.Lock()
        self.gateway_behavior: dict[str, object] = {}
        self.presets_patch = mock.patch.object(
            provider_balance,
            "load_gateway_presets",
            side_effect=self._fake_presets,
        )
        self.gateway_patch = mock.patch.object(
            provider_balance,
            "_gateway_call",
            side_effect=self._fake_gateway_call,
        )
        self.presets_patch.start()
        self.gateway_patch.start()

    async def asyncTearDown(self) -> None:
        self.gateway_patch.stop()
        self.presets_patch.stop()
        self.token_patch.stop()
        await super().asyncTearDown()

    # ─── 夹具与记录 ──────────────────────────────────────────────────────

    def _set_providers(self, rows: list[tuple[str, str, int, str | None]]) -> None:
        self.provider_types.clear()
        conn = sqlite3.connect(str(self.registry))
        conn.execute("DROP TABLE IF EXISTS providers")
        conn.execute(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
            " credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1, type TEXT)"
        )
        for provider_id, name, enabled, ptype in rows:
            conn.execute(
                "INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES (?,?,?,?,?)",
                (provider_id, name, "SECRET_REF", enabled, ptype),
            )
            self.provider_types[provider_id] = ptype or ""
        conn.commit()
        conn.close()

    def _seed_snapshot(
        self,
        provider_id: str,
        fetched_at: str,
        *,
        snapshot_id: str | None = None,
        status: str = "ok",
        preset_id: str | None = None,
        adapter: str | None = "deepseek_balance",
        error_code: str | None = None,
        remaining: str = "12.34",
        total: str = "20.00",
        currency: str = "CNY",
        quota_pools: list[dict] | None = None,
    ) -> None:
        payload = {
            "balance": {
                "items": [
                    {
                        "type": "wallet",
                        "currency": currency,
                        "remaining": remaining,
                        "total": total,
                        "unlimited": False,
                        "available": True,
                    }
                ]
            },
            "quota": {"pools": quota_pools or []},
        } if status == "ok" else {}
        conn = sqlite3.connect(str(self.admin))
        conn.execute(
            "INSERT OR REPLACE INTO provider_balance_snapshots"
            "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at,"
            " cached, error_code, payload_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                snapshot_id or ("pb-" + provider_id + "-" + fetched_at),
                provider_id,
                preset_id if preset_id is not None else self.provider_types.get(provider_id),
                adapter,
                status,
                fetched_at,
                fetched_at,
                0,
                error_code,
                json.dumps(payload, ensure_ascii=False),
            ),
        )
        conn.commit()
        conn.close()

    def _snapshot_rows(self, provider_id: str | None = None) -> list[dict]:
        conn = sqlite3.connect(str(self.admin))
        conn.row_factory = sqlite3.Row
        try:
            if provider_id is None:
                rows = conn.execute(
                    "SELECT * FROM provider_balance_snapshots ORDER BY fetched_at, id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM provider_balance_snapshots WHERE provider_id = ? ORDER BY fetched_at, id",
                    (provider_id,),
                ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def _reset_calls(self) -> None:
        with self.call_lock:
            self.gateway_calls.clear()
            self.presets_calls.clear()

    def _fake_presets(self, **kwargs) -> list[dict]:
        with self.call_lock:
            self.presets_calls.append(dict(kwargs))
        return PRESETS

    def _ok_envelope(
        self,
        provider_id: str,
        *,
        preset_id: str | None = None,
        experimental: bool | None = None,
        fetched_at: str | None = None,
        cached: bool = False,
        remaining: str | None = "12.34",
        total: str = "20.00",
        currency: str = "CNY",
        quota_pools: list[dict] | None = None,
    ) -> dict:
        preset = preset_id if preset_id is not None else self.provider_types.get(provider_id, "deepseek")
        items = []
        if remaining is not None:
            items.append({
                "type": "wallet",
                "currency": currency,
                "remaining": remaining,
                "total": total,
                "unlimited": False,
                "available": True,
                "secret": SENTINEL_ITEM_SECRET,
            })
        return {
            "provider_id": provider_id,
            "preset_id": preset,
            "ok": True,
            "status": "ok",
            "adapter": "exp_quota" if preset == "exp" else "deepseek_balance",
            "parser_version": 1,
            "experimental": preset == "exp" if experimental is None else experimental,
            "fetched_at": fetched_at or self.fetched_at,
            "cached": cached,
            "balance": {"items": items},
            "quota": {
                "pools": [
                    {**pool, "upstream_error_body": SENTINEL_QUOTA_SECRET}
                    for pool in (quota_pools or [])
                ]
            },
            "reason": None,
            "error": None,
            "upstream_status": None,
            "upstream_url": SENTINEL_UPSTREAM_URL,
            "api_key": SENTINEL_API_KEY,
            "raw_body": SENTINEL_RAW_BODY,
        }

    def _fake_gateway_call(self, provider_id: str, **kwargs):
        with self.call_lock:
            self.gateway_calls.append({
                "provider_id": provider_id,
                "refresh": kwargs.get("refresh"),
                "timeout": kwargs.get("timeout"),
            })
        behavior = self.gateway_behavior.get(provider_id)
        if behavior is None:
            return self._ok_envelope(provider_id), None
        if callable(behavior):
            result = behavior(provider_id, kwargs)
        else:
            result = behavior
        if isinstance(result, tuple):
            return result
        return result, None

    # ─── 调用辅助 ────────────────────────────────────────────────────────

    async def _page(self, method: str, path: str, body=None, *, role: str = "cost_admin"):
        old = self.role
        self.role = role
        try:
            return await self.client.request(method, path, json=body)
        finally:
            self.role = old

    def _run_tool(self, name: str, args: dict | None = None, *, role: str = "cost_admin") -> dict:
        return chat_routes.run_tool(name, args or {}, role=role)

    def _assert_no_secrets(self, payload, label: str) -> None:
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        for secret in SECRETS:
            self.assertNotIn(secret, text, label + " 泄露哨兵值：" + secret)

    def _assert_a2ui_clean(self, name: str, result: dict) -> list[dict]:
        blocks, diagnostics = chat_a2ui.blocks_for_tool(name, result, "p")
        self.assertTrue(blocks, name + " 应输出 A2UI 块")
        self.assertEqual(diagnostics, [], name)
        for block in blocks:
            self.assertIn(block.get("component"), chat_a2ui.COMPONENTS, (name, block))
        self._assert_no_secrets(blocks, name + " A2UI")
        return blocks

    def _expected_read_tools(self, role: str) -> list[str]:
        full_audit = perm.audit_filter_for(role) is None
        names: list[str] = []
        for item in chat_tools.tool_schemas():
            name = item["function"]["name"]
            if not perm.evaluate(role, perm.READ_TOOL_ACTIONS.get(name, "")).allowed:
                continue
            if name == "list_auth_events" and not full_audit:
                continue
            names.append(name)
        return names

    def _seed_a_fresh_deepseek(self) -> str:
        fresh_ts = _iso(_now() - timedelta(seconds=60))
        self._seed_snapshot("deepseek", fresh_ts, remaining="12.34", total="20.00")
        return fresh_ts


class BalanceHistoricalGuardTests(BalanceCostAdminBase):
    """当前 main 应通过的守卫：成本管理员页面线、无权限拒绝、既有权限矩阵与新鲜快照零上游。"""

    # ─── AC-1 页面线（历史守卫） ──────────────────────────────────────────

    async def test_ac1_cost_admin_page_balance_routes_match_platform_admin_and_keep_writes_denied(self):
        self._set_providers([
            ("deepseek", "DeepSeek 主号", 1, "deepseek"),
            ("exp", "套餐接入方", 1, "exp"),
            ("openai", "OpenAI", 1, "openai"),
        ])
        shared_pool = _quota_pool()
        self.gateway_behavior = {
            "deepseek": lambda provider_id, kwargs: (
                self._ok_envelope("deepseek", fetched_at=self.fetched_at, remaining="12.34", total="20.00"),
                None,
            ),
            "exp": lambda provider_id, kwargs: (
                self._ok_envelope(
                    "exp", preset_id="exp", experimental=True, fetched_at=self.fetched_at,
                    quota_pools=[shared_pool],
                ),
                None,
            ),
        }
        captured: dict[str, dict] = {}
        for role in ("cost_admin", "platform_admin"):
            single = await self._page("POST", "/api/providers/deepseek/balance", {"refresh": True}, role=role)
            batch = await self._page(
                "POST", "/api/providers/balances/query",
                {"provider_ids": ["deepseek", "exp", "openai"]}, role=role,
            )
            history = await self._page("GET", "/api/providers/deepseek/balance/history?range=7d", role=role)
            latest = await self._page("GET", "/api/providers/balances/latest", role=role)
            for response in (single, batch, history, latest):
                self.assertEqual(response.status_code, 200, (role, response.text))
                self.assertEqual(response.headers.get("cache-control"), "no-store", role)
            captured[role] = {
                "single": _without_keys(single.json()),
                "batch": _without_keys(batch.json()),
                "history": _without_keys(history.json()),
                "latest": _without_keys(latest.json()),
            }
            self._assert_no_secrets(captured[role], role + " 页面响应")

        self.assertEqual(captured["cost_admin"], captured["platform_admin"])
        self.assertEqual(captured["cost_admin"]["single"]["provider_name"], "DeepSeek 主号")
        self.assertEqual(captured["cost_admin"]["single"]["status"], "ok")
        self.assertTrue(captured["cost_admin"]["single"]["history_recorded"])
        self.assertEqual(captured["cost_admin"]["batch"]["summary"], {
            "total": 3, "ok": 2, "unsupported": 1, "error": 0,
        })
        self.assertTrue(captured["cost_admin"]["history"]["snapshots"])
        # 成本管理员显式查询写入的快照立即可被最新摘要与历史读到
        latest_rows = {row["provider_id"]: row for row in captured["cost_admin"]["latest"]["providers"]}
        self.assertEqual(latest_rows["deepseek"]["latest"]["status"], "ok")
        self.assertEqual(latest_rows["deepseek"]["latest"]["fetched_at"], self.fetched_at)
        self.assertEqual(len(captured["cost_admin"]["history"]["snapshots"]), 1)
        self.assertTrue(self._snapshot_rows("deepseek"))
        snapshot_text = json.dumps(self._snapshot_rows(), ensure_ascii=False)
        self._assert_no_secrets(snapshot_text, "快照表")

        for action in ("config.write", "key.write", "probe.run", "reload.run", "identity.write"):
            self.assertFalse(perm.evaluate("cost_admin", action).allowed, action)
        for method, path in (
            ("POST", "/api/endpoints/e1/probe"),
            ("POST", "/api/providers/deepseek/model-sync"),
            ("POST", "/api/system/usage-rebuild"),
            ("POST", "/api/gateway/reload"),
            ("POST", "/api/tracking/run"),
        ):
            denied = await self._page(method, path, {}, role="cost_admin")
            self.assertEqual(denied.status_code, 403, (path, denied.text))
            self.assertEqual(denied.json().get("error"), "forbidden", path)

    # ─── AC-2 无权限拒绝（历史守卫） ──────────────────────────────────────

    async def test_ac2_forbidden_roles_rejected_on_page_and_chat_without_upstream_or_snapshot(self):
        self._set_providers([("deepseek", "DeepSeek 主号", 1, "deepseek")])
        self._reset_calls()
        for role in DENIED_ROLES:
            with self.subTest(role=role), mock.patch("server.auth.bindings.bound_ok", return_value=False):
                self.role = role
                for method, path, body in BALANCE_ROUTES:
                    response = await self.client.request(method, path, json=body)
                    self.assertEqual(response.status_code, 403, (role, path, response.text))
                    self.assertEqual(response.json().get("error"), "forbidden", (role, path))
                    self.assertEqual(response.json().get("action"), "provider_balance.read", (role, path))
                info = await self.client.get("/api/chat/info")
                self.assertEqual(info.status_code, 403, (role, info.text))
                chat, fake = await self._post("查一下接入方余额")
                self.assertEqual(chat.status_code, 403, (role, chat.text))
                self.assertEqual(fake.requests, [], role)
                denied = self._run_tool("list_provider_balances", {"provider_ids": "deepseek"}, role=role)
                self.assertFalse(denied.get("ok"), (role, denied))
                self.assertEqual(denied.get("error"), "当前账号没有该工具权限", role)
                role_names = [
                    item["function"]["name"] for item in chat_routes._tool_schemas(role)
                ]
                self.assertNotIn("list_provider_balances", role_names)
        # 无角色会话同样在页面与对话入口被拒
        with mock.patch("server.auth.bindings.bound_ok", return_value=False):
            self.role = None
            for method, path, body in BALANCE_ROUTES:
                response = await self.client.request(method, path, json=body)
                self.assertEqual(response.status_code, 403, (path, response.text))
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, info.text)
            chat, fake = await self._post("查一下接入方余额")
            self.assertEqual(chat.status_code, 403, chat.text)
            self.assertEqual(fake.requests, [])
        self.assertEqual(self.gateway_calls, [])
        self.assertEqual(self.presets_calls, [])
        self.assertEqual(self._snapshot_rows(), [])

        # 内部成员保留原有绑定范围只读能力；仍不能访问余额
        with mock.patch("server.auth.bindings.bound_ok", return_value=True):
            self.role = "internal_member"
            orgs = await self.client.get("/api/organizations")
            self.assertEqual(orgs.status_code, 200, orgs.text)
            for method, path, body in BALANCE_ROUTES:
                response = await self.client.request(method, path, json=body)
                self.assertEqual(response.status_code, 403, (path, response.text))
                self.assertEqual(response.json().get("action"), "provider_balance.read")
        self.assertEqual(self.gateway_calls, [])
        self.assertEqual(self._snapshot_rows(), [])

    # ─── AC-2 / AC-3 权限矩阵与工具裁剪（历史守卫） ──────────────────────

    async def test_ac2_provider_balance_matrix_and_chat_gating_unchanged(self):
        rule = perm.MATRIX_ZH["provider_balance.read"]
        for role in ALLOWED_ROLES:
            self.assertEqual(rule[role], "允许", role)
            self.assertTrue(perm.evaluate(role, "provider_balance.read").allowed, role)
            self.assertTrue(perm.evaluate(role, "chat.use").allowed, role)
        for role in ("internal_member", "org_admin", "org_member"):
            self.assertEqual(rule[role], "禁止", role)
            self.assertFalse(perm.evaluate(role, "provider_balance.read").allowed, role)
            self.assertFalse(perm.evaluate(role, "provider_balance.read", bound=True).allowed, role)
            self.assertFalse(perm.evaluate(role, "chat.use").allowed, role)
        self.assertEqual(rule["machine"], "按令牌授权")
        self.assertFalse(perm.evaluate("machine", "provider_balance.read").allowed)
        self.assertFalse(perm.evaluate("machine", "chat.use").allowed)
        self.assertEqual(perm.READ_TOOL_ACTIONS["list_provider_balances"], "provider_balance.read")
        self.assertEqual(perm.tool_action("list_provider_balances"), "provider_balance.read")

        self._set_providers([("deepseek", "DeepSeek 主号", 1, "deepseek")])
        self._seed_a_fresh_deepseek()
        self._reset_calls()
        for role in ALLOWED_ROLES:
            self.role = role
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 200, (role, info.text))
            names = list(info.json()["tools"])
            self.assertIn("list_provider_balances", names, role)
            expected_reads = set(self._expected_read_tools(role))
            self.assertTrue(expected_reads.issubset(set(names)), (role, expected_reads - set(names)))
            declared_reads = {item["function"]["name"] for item in chat_tools.tool_schemas()}
            self.assertFalse((declared_reads - expected_reads) & set(names), role)
        for role in DENIED_ROLES:
            self.role = role
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, (role, info.text))
            role_names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            self.assertNotIn("list_provider_balances", role_names)

        # 有对话身份但无该动作：工具清单不出现，直接调用在执行前被拒且不触达服务与网关
        with mock.patch.dict(perm.MATRIX_ZH["provider_balance.read"], {"cost_admin": "禁止"}):
            self.role = "cost_admin"
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 200, info.text)
            self.assertNotIn("list_provider_balances", info.json()["tools"])
            denied = self._run_tool("list_provider_balances", {"provider_ids": "deepseek"}, role="cost_admin")
            self.assertFalse(denied.get("ok"))
            self.assertEqual(denied.get("error"), "当前账号没有该工具权限")
        self.assertEqual(self.gateway_calls, [])
        self.assertEqual(self._snapshot_rows("deepseek")[0]["status"], "ok")

    # ─── AC-3 新鲜快照零上游（历史守卫） ──────────────────────────────────

    async def test_ac3_list_provider_balances_fresh_and_unsupported_do_not_call_upstream(self):
        self._set_providers([
            ("deepseek", "DeepSeek 主号", 1, "deepseek"),
            ("openai", "OpenAI", 1, "openai"),
        ])
        fresh_ts = self._seed_a_fresh_deepseek()
        self._reset_calls()
        result = self._run_tool("list_provider_balances", {"provider_ids": "deepseek,openai"})
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(self.gateway_calls, [], "新鲜快照与不支持模板不应触发上游刷新")
        rows = {row["provider_id"]: row for row in result.get("providers", [])}
        self.assertEqual(set(rows), {"deepseek", "openai"})
        self.assertEqual(rows["deepseek"]["latest_status"], "ok")
        self.assertEqual(rows["deepseek"]["fetched_at"], fresh_ts)
        self.assertEqual(rows["openai"]["support"], "unsupported")
        self.assertEqual(len(self._snapshot_rows("deepseek")), 1)
        self.assertEqual(self._snapshot_rows("openai"), [])
        self._assert_no_secrets(result, "list_provider_balances")


class BalanceCostAdminParityTests(BalanceCostAdminBase):
    """AC-1 / AC-3：两线一致、历史、自动刷新与叠加派生字段（实现前应失败）。"""

    async def test_ac1_cost_admin_chat_balance_tools_match_page_and_platform_admin_without_secret_leak(self):
        self._set_providers([
            ("deepseek", "DeepSeek 主号", 1, "deepseek"),
            ("exp", "套餐接入方", 1, "exp"),
            ("openai", "OpenAI", 1, "openai"),
            ("nobalance", "无余额模板", 1, "nobalance"),
        ])
        shared_pool = _quota_pool()
        self.gateway_behavior = {
            "deepseek": lambda provider_id, kwargs: (
                self._ok_envelope("deepseek", fetched_at=self.fetched_at), None,
            ),
            "exp": lambda provider_id, kwargs: (
                self._ok_envelope(
                    "exp", preset_id="exp", experimental=True, fetched_at=self.fetched_at,
                    quota_pools=[shared_pool],
                ),
                None,
            ),
        }
        page_single = await self._page("POST", "/api/providers/deepseek/balance", {"refresh": True})
        page_batch = await self._page(
            "POST", "/api/providers/balances/query",
            {"provider_ids": ["deepseek", "exp", "openai", "nobalance"], "refresh": True},
        )
        page_history = await self._page("GET", "/api/providers/deepseek/balance/history?range=7d")
        page_latest = await self._page("GET", "/api/providers/balances/latest")
        for response in (page_single, page_batch, page_history, page_latest):
            self.assertEqual(response.status_code, 200, response.text)
            self._assert_no_secrets(response.json(), "页面响应")

        cost_results = {
            "single": self._run_tool("query_provider_balance", {"provider_id": "deepseek", "refresh": True}),
            "batch": self._run_tool("query_provider_balances", {
                "provider_ids": ["deepseek", "exp", "openai", "nobalance"], "refresh": True,
            }),
            "history": self._run_tool("list_provider_balance_history", {
                "provider_id": "deepseek", "range": "7d",
            }),
            "list": self._run_tool("list_provider_balances", {
                "provider_ids": "deepseek,exp,openai,nobalance",
            }),
        }
        platform_results = {
            "single": self._run_tool(
                "query_provider_balance", {"provider_id": "deepseek", "refresh": True}, role="platform_admin",
            ),
            "batch": self._run_tool(
                "query_provider_balances",
                {"provider_ids": ["deepseek", "exp", "openai", "nobalance"], "refresh": True},
                role="platform_admin",
            ),
            "history": self._run_tool(
                "list_provider_balance_history", {"provider_id": "deepseek", "range": "7d"},
                role="platform_admin",
            ),
            "list": self._run_tool(
                "list_provider_balances", {"provider_ids": "deepseek,exp,openai,nobalance"},
                role="platform_admin",
            ),
        }
        for key in cost_results:
            self.assertTrue(cost_results[key].get("ok"), (key, cost_results[key]))
            self.assertEqual(_without_keys(cost_results[key]), _without_keys(platform_results[key]), key)
            self._assert_no_secrets(cost_results[key], "对话工具 " + key)

        # 单查：对话与页面同字段、同快照
        single = cost_results["single"]
        page_single_body = page_single.json()
        for field in (
            "provider_id", "provider_name", "enabled", "preset_id", "status",
            "experimental", "fetched_at", "cached", "balance", "quota", "history_recorded",
        ):
            self.assertEqual(single.get(field), page_single_body.get(field), field)
        self.assertEqual(single.get("support"), "supported")
        self.assertIn("quota_windows", single)
        self.assertEqual(single.get("quota_windows"), [])

        # 批量：汇总与逐项同页面，另带 preset_id、reason_text / error_text
        batch = cost_results["batch"]
        page_batch_body = page_batch.json()
        self.assertEqual(batch.get("summary"), page_batch_body.get("summary"))
        page_items = {item["provider_id"]: item for item in page_batch_body["results"]}
        tool_items = {item["provider_id"]: item for item in batch.get("results", [])}
        self.assertEqual(list(tool_items), list(page_items))
        shared_fields = (
            "provider_name", "enabled", "status", "ok", "experimental", "fetched_at",
            "cached", "balance", "quota", "reason", "error", "upstream_status", "history_recorded",
        )
        for provider_id, page_item in page_items.items():
            tool_item = tool_items[provider_id]
            self.assertEqual(tool_item.get("preset_id"), self.provider_types[provider_id], provider_id)
            for field in shared_fields:
                self.assertEqual(tool_item.get(field), page_item.get(field), (provider_id, field))
        self.assertEqual(tool_items["openai"].get("reason"), "requires_admin_key")
        self.assertEqual(tool_items["openai"].get("reason_text"), "需要管理员密钥才能查询")
        self.assertEqual(tool_items["nobalance"].get("reason"), "no_adapter")
        self.assertEqual(tool_items["nobalance"].get("reason_text"), "这个模板没有声明余额能力")

        # 历史：快照序列与趋势同页面
        history = cost_results["history"]
        page_history_body = page_history.json()
        for field in ("range", "retention", "snapshots", "trend", "truncated"):
            self.assertEqual(history.get(field), page_history_body.get(field), field)
        self.assertEqual(history.get("provider_id"), "deepseek")

        # 最新快照：与页面最新摘要逐项对照，自动刷新摘要存在且新鲜快照未触发上游
        listed = cost_results["list"]
        refresh = listed.get("refresh")
        self.assertIsInstance(refresh, dict, listed)
        self.assertFalse(refresh.get("attempted"), refresh)
        self.assertEqual(refresh.get("stale_provider_ids"), [], refresh)
        self.assertTrue(refresh.get("ok"), refresh)
        page_latest_rows = {row["provider_id"]: row for row in page_latest.json()["providers"]}
        tool_rows = {row["provider_id"]: row for row in listed.get("providers", [])}
        self.assertEqual(set(tool_rows), set(page_latest_rows))
        for provider_id, page_row in page_latest_rows.items():
            tool_row = tool_rows[provider_id]
            self.assertEqual(tool_row.get("support"), page_row.get("support"), provider_id)
            self.assertEqual(tool_row.get("unsupported_reason"), page_row.get("unsupported_reason"), provider_id)
            latest = page_row.get("latest")
            if latest is None:
                self.assertIsNone(tool_row.get("latest_status"), provider_id)
            else:
                self.assertEqual(tool_row.get("latest_status"), latest.get("status"), provider_id)
                self.assertEqual(tool_row.get("fetched_at"), latest.get("fetched_at"), provider_id)
                self.assertEqual(tool_row.get("balances"), latest.get("balance", {}).get("items", []), provider_id)
                self.assertEqual(tool_row.get("quota_pools"), latest.get("quota", {}).get("pools", []), provider_id)

        # A2UI 四类分支与零泄露
        for name, result in (
            ("query_provider_balance", cost_results["single"]),
            ("query_provider_balances", cost_results["batch"]),
            ("list_provider_balance_history", cost_results["history"]),
            ("list_provider_balances", cost_results["list"]),
        ):
            self._assert_a2ui_clean(name, result)
        self._assert_no_secrets(json.dumps(self._snapshot_rows(), ensure_ascii=False), "快照表")

        for tool in ("propose_provider_upsert", "propose_key_create", "probe_endpoint", "propose_reload"):
            denied = self._run_tool(tool, {}, role="cost_admin")
            self.assertFalse(denied.get("ok"), (tool, denied))
            self.assertIn("没有该工具权限", str(denied.get("error")), tool)

    async def test_ac3_list_provider_balances_auto_refreshes_stale_supported_only_with_summary_and_derived_fields(self):
        self._set_providers([
            ("deepseek", "DeepSeek 主号", 1, "deepseek"),
            ("exp", "套餐接入方", 1, "exp"),
            ("fresh", "新鲜接入方", 1, "deepseek"),
            ("openai", "OpenAI", 1, "openai"),
            ("nobalance", "无余额模板", 1, "nobalance"),
        ])
        stale_ts = _iso(_now() - timedelta(seconds=600))
        fresh_ts = _iso(_now() - timedelta(seconds=60))
        self._seed_snapshot("deepseek", stale_ts, remaining="12.34", total="20.00")
        self._seed_snapshot(
            "exp", stale_ts, preset_id="exp", adapter="exp_quota", remaining="0.00", total="0.00",
            quota_pools=[{
                **_quota_pool(used=30, remaining=70),
                "upstream_error_body": SENTINEL_QUOTA_SECRET,
            }],
        )
        self._seed_snapshot("fresh", fresh_ts, remaining="77.00", total="100.00")
        exp_pool = _quota_pool(used=85, remaining=15)
        self.gateway_behavior = {
            "deepseek": lambda provider_id, kwargs: (
                self._ok_envelope("deepseek", fetched_at=self.fetched_at, remaining="0.00", total="20.00"),
                None,
            ),
            "exp": lambda provider_id, kwargs: (
                self._ok_envelope(
                    "exp", preset_id="exp", experimental=True, fetched_at=self.fetched_at,
                    remaining=None, quota_pools=[exp_pool],
                ),
                None,
            ),
        }
        self._reset_calls()
        result = self._run_tool("list_provider_balances", {
            "provider_ids": "deepseek,exp,fresh,openai,nobalance",
        })
        self.assertTrue(result.get("ok"), result)
        self._assert_no_secrets(result, "list_provider_balances")

        called = sorted(call["provider_id"] for call in self.gateway_calls)
        self.assertEqual(called, ["deepseek", "exp"], "只刷新缺失或超过 5 分钟的支持类接入方")
        self.assertTrue(all(call["refresh"] is False for call in self.gateway_calls), self.gateway_calls)
        self.assertEqual(len(self._snapshot_rows("deepseek")), 2)
        self.assertEqual(len(self._snapshot_rows("exp")), 2)
        self.assertEqual(len(self._snapshot_rows("fresh")), 1)
        self.assertEqual(self._snapshot_rows("openai"), [])
        self.assertEqual(self._snapshot_rows("nobalance"), [])

        refresh = result.get("refresh")
        self.assertIsInstance(refresh, dict, result)
        self.assertTrue(refresh.get("attempted"), refresh)
        self.assertEqual(set(refresh.get("stale_provider_ids") or []), {"deepseek", "exp"}, refresh)
        self.assertTrue(refresh.get("ok"), refresh)

        rows = {row["provider_id"]: row for row in result.get("providers", [])}
        self.assertEqual(set(rows), {"deepseek", "exp", "fresh", "openai", "nobalance"})

        deepseek = rows["deepseek"]
        self.assertEqual(deepseek.get("support"), "supported")
        self.assertEqual(deepseek.get("support_label"), "支持")
        self.assertEqual(deepseek.get("latest_status"), "ok")
        self.assertEqual(deepseek.get("fetched_at"), self.fetched_at)
        self.assertEqual(deepseek.get("summary_kind"), "ok")
        self.assertEqual(deepseek.get("status_text"), "已查询")
        self.assertTrue(str(deepseek.get("summary_text") or "").startswith("上游余额："), deepseek)
        self.assertIn("zero_balance", [item.get("reason") for item in deepseek.get("attentions", [])])

        exp = rows["exp"]
        self.assertEqual(exp.get("support"), "experimental")
        self.assertEqual(exp.get("support_label"), "实验性支持")
        self.assertEqual(exp.get("latest_status"), "ok")
        self.assertEqual(exp.get("fetched_at"), self.fetched_at)
        self.assertEqual(exp.get("summary_kind"), "ok")
        self.assertEqual(exp.get("status_text"), "已查询")
        self.assertTrue(str(exp.get("summary_text") or "").startswith("套餐额度："), exp)
        self.assertIn("quota_high", [item.get("reason") for item in exp.get("attentions", [])])
        windows = exp.get("quota_windows")
        self.assertIsInstance(windows, list, exp)
        self.assertEqual(len(windows), 1, windows)
        window = windows[0]
        self.assertEqual(window.get("id"), "tokens_5h")
        self.assertEqual(window.get("window_label"), "5h")
        self.assertAlmostEqual(float(window.get("used_percent")), 85.0)
        self.assertAlmostEqual(float(window.get("remaining_percent")), 15.0)
        self.assertEqual(window.get("state_text"), "偏高")
        self.assertIn(str(exp_pool["reset_at"]), str(window.get("reset_text") or ""))
        self.assertEqual(exp.get("quota_pools")[0].get("used"), 85)

        fresh = rows["fresh"]
        self.assertEqual(fresh.get("latest_status"), "ok")
        self.assertEqual(fresh.get("fetched_at"), fresh_ts)
        self.assertEqual(fresh.get("summary_kind"), "ok")
        self.assertIn("77", str(fresh.get("summary_text") or ""))

        openai = rows["openai"]
        self.assertEqual(openai.get("support"), "unsupported")
        self.assertEqual(openai.get("support_label"), "不支持")
        self.assertEqual(openai.get("summary_kind"), "unsupported")
        self.assertEqual(openai.get("status_text"), "不支持")
        self.assertEqual(openai.get("unsupported_reason_text"), "需要管理员密钥才能查询")
        self.assertTrue(str(openai.get("summary_text") or "").startswith("不支持余额查询："))
        self.assertEqual(openai.get("attentions"), [])

        nobalance = rows["nobalance"]
        self.assertEqual(nobalance.get("summary_kind"), "unsupported")
        self.assertEqual(nobalance.get("unsupported_reason_text"), "这个模板没有声明余额能力")

        overview = result.get("overview")
        self.assertIsInstance(overview, dict, result)
        counts = overview.get("counts") or {}
        self.assertEqual(counts.get("total"), 5, counts)
        self.assertEqual(counts.get("queried"), 3, counts)
        self.assertEqual(counts.get("zero_balance"), 1, counts)
        self.assertEqual(counts.get("quota_high"), 1, counts)
        self.assertEqual(counts.get("failed"), 0, counts)
        self.assertEqual(counts.get("unsupported"), 2, counts)
        self.assertEqual(counts.get("never"), 0, counts)
        self.assertEqual(overview.get("counts_text"), "已查询 3 · 余额不足 1 · 额度 ≥80% 1 · 失败 0")
        attention = overview.get("attention") or []
        self.assertEqual([item.get("reason") for item in attention], ["zero_balance", "quota_high"])
        self.assertEqual([_attention_provider(item) for item in attention], ["deepseek", "exp"])
        self.assertEqual(overview.get("attention_total"), 2)
        self.assertFalse(overview.get("no_attention"))
        self.assertFalse(overview.get("no_queries"))
        self.assertFalse(overview.get("empty"))

        blocks = self._assert_a2ui_clean("list_provider_balances", result)
        blocks_text = json.dumps(blocks, ensure_ascii=False)
        self.assertIn(overview.get("counts_text"), blocks_text)
        self.assertIn("实验性支持", blocks_text)

        # 与页面最新摘要对照
        latest = await self._page("GET", "/api/providers/balances/latest")
        self.assertEqual(latest.status_code, 200, latest.text)
        page_rows = {row["provider_id"]: row for row in latest.json()["providers"]}
        self.assertEqual(page_rows["deepseek"]["latest"]["fetched_at"], self.fetched_at)
        self.assertEqual(page_rows["deepseek"]["latest"]["status"], "ok")
        self.assertEqual(page_rows["exp"]["latest"]["quota"]["pools"][0]["used"], 85)
        self.assertEqual(page_rows["openai"]["support"], "unsupported")

        # 再次调用：首读已新鲜，不再触发上游
        self._reset_calls()
        again = self._run_tool("list_provider_balances", {
            "provider_ids": "deepseek,exp,fresh,openai,nobalance",
        })
        self.assertTrue(again.get("ok"), again)
        self.assertEqual(self.gateway_calls, [], "刷新后重读的新快照应视为新鲜，不再调用上游")
        again_refresh = again.get("refresh") or {}
        self.assertFalse(again_refresh.get("attempted"), again_refresh)
        self.assertEqual(again_refresh.get("stale_provider_ids"), [], again_refresh)
        again_rows = {row["provider_id"]: row for row in again.get("providers", [])}
        self.assertEqual(again_rows["deepseek"].get("fetched_at"), self.fetched_at)

    async def test_ac3_list_provider_balances_upstream_error_records_failure_without_fake_zero(self):
        self._set_providers([("deepseek", "DeepSeek 主号", 1, "deepseek")])
        old_ts = _iso(_now() - timedelta(seconds=600))
        self._seed_snapshot("deepseek", old_ts, remaining="12.34", total="20.00")
        self.gateway_behavior = {
            "deepseek": lambda provider_id, kwargs: ({"error": "balance_timeout"}, 504),
        }
        self._reset_calls()
        result = self._run_tool("list_provider_balances", {"provider_ids": "deepseek"})
        self.assertTrue(result.get("ok"), result)
        refresh = result.get("refresh") or {}
        self.assertTrue(refresh.get("attempted"), refresh)
        self.assertEqual(refresh.get("stale_provider_ids"), ["deepseek"], refresh)
        rows = {row["provider_id"]: row for row in result.get("providers", [])}
        row = rows["deepseek"]
        self.assertEqual(row.get("latest_status"), "error")
        self.assertNotEqual(row.get("fetched_at"), old_ts)
        self.assertEqual(row.get("error_code"), "balance_timeout")
        self.assertEqual(row.get("error_text"), "上游余额接口超时")
        self.assertEqual(row.get("last_success_at"), old_ts)
        self.assertEqual(row.get("balances"), [], "失败时不得伪造 0 或沿用旧余额")
        self.assertEqual(row.get("quota_pools"), [])
        self.assertEqual(row.get("summary_kind"), "error")
        self.assertEqual(row.get("status_text"), "查询失败")
        self.assertTrue(str(row.get("summary_text") or "").startswith("最近查询失败："), row)
        self.assertIn("上游余额接口超时", str(row.get("summary_text") or ""))
        self.assertEqual([item.get("reason") for item in row.get("attentions", [])], ["error"])
        overview = result.get("overview") or {}
        self.assertEqual((overview.get("counts") or {}).get("failed"), 1, overview)
        self.assertEqual((overview.get("counts") or {}).get("queried"), 1, overview)
        self.assertEqual([item.get("reason") for item in overview.get("attention", [])], ["error"])
        rows_db = self._snapshot_rows("deepseek")
        self.assertEqual([item["status"] for item in rows_db], ["ok", "error"])
        self.assertEqual([item["fetched_at"] for item in rows_db][0], old_ts)
        self._assert_no_secrets(result, "list_provider_balances")
        self.assertNotIn("0.00", json.dumps(result, ensure_ascii=False))
        blocks = self._assert_a2ui_clean("list_provider_balances", result)
        blocks_text = json.dumps(blocks, ensure_ascii=False)
        self.assertIn("最近查询失败", blocks_text)

    async def test_ac3_list_provider_balances_refresh_failure_keeps_first_read_snapshot(self):
        self._set_providers([("deepseek", "DeepSeek 主号", 1, "deepseek")])
        old_ts = _iso(_now() - timedelta(seconds=600))
        self._seed_snapshot("deepseek", old_ts, remaining="12.34", total="20.00")
        self._reset_calls()
        with mock.patch.object(
            provider_balance, "query_balances", return_value=(503, {"ok": False, "error": "gateway_unreachable"})
        ):
            result = self._run_tool("list_provider_balances", {"provider_ids": "deepseek"})
        self.assertTrue(result.get("ok"), result)
        refresh = result.get("refresh") or {}
        self.assertTrue(refresh.get("attempted"), refresh)
        self.assertEqual(refresh.get("stale_provider_ids"), ["deepseek"], refresh)
        self.assertFalse(refresh.get("ok"), refresh)
        self.assertEqual(refresh.get("error"), provider_balance.ERROR_TEXT["gateway_unreachable"], refresh)
        row = {item["provider_id"]: item for item in result["providers"]}["deepseek"]
        self.assertEqual(row.get("latest_status"), "ok")
        self.assertEqual(row.get("fetched_at"), old_ts)
        self.assertEqual(row.get("balances")[0].get("remaining"), "12.34")
        self.assertEqual(len(self._snapshot_rows("deepseek")), 1)
        self.assertEqual(self.gateway_calls, [])

    async def test_ac3_query_provider_balance_matches_page_and_handles_unsupported_failure_refresh(self):
        self._set_providers([
            ("deepseek", "DeepSeek 主号", 1, "deepseek"),
            ("exp", "套餐接入方", 1, "exp"),
            ("openai", "OpenAI", 1, "openai"),
        ])
        exp_pool = _quota_pool()
        self.gateway_behavior = {
            "deepseek": lambda provider_id, kwargs: (
                self._ok_envelope("deepseek", fetched_at=self.fetched_at), None,
            ),
            "exp": lambda provider_id, kwargs: (
                self._ok_envelope(
                    "exp", preset_id="exp", experimental=True, fetched_at=self.fetched_at,
                    quota_pools=[exp_pool],
                ),
                None,
            ),
        }
        self._reset_calls()
        result = self._run_tool("query_provider_balance", {"provider_id": "deepseek", "refresh": True})
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(self.gateway_calls[-1]["refresh"])
        page = await self._page("POST", "/api/providers/deepseek/balance", {"refresh": True})
        self.assertEqual(page.status_code, 200, page.text)
        page_body = page.json()
        for field in (
            "provider_id", "provider_name", "enabled", "preset_id", "status",
            "experimental", "fetched_at", "cached", "balance", "quota", "history_recorded",
        ):
            self.assertEqual(result.get(field), page_body.get(field), field)
        self.assertEqual(result.get("support"), "supported")
        self.assertIn("quota_windows", result)
        self.assertEqual(result.get("quota_windows"), [])
        self._assert_no_secrets(result, "query_provider_balance")
        self._assert_no_secrets(page_body, "单查页面")
        self._assert_a2ui_clean("query_provider_balance", result)
        self.assertEqual(len(self._snapshot_rows("deepseek")), 1)
        history = await self._page("GET", "/api/providers/deepseek/balance/history?range=7d")
        self.assertEqual(history.json()["snapshots"][0]["fetched_at"], self.fetched_at)

        # 实验性套餐额度：返回派生窗口与可读文案，refresh 默认查询透传为 false
        self._reset_calls()
        exp = self._run_tool("query_provider_balance", {"provider_id": "exp"})
        self.assertTrue(exp.get("ok"), exp)
        self.assertFalse(self.gateway_calls[-1]["refresh"])
        self.assertEqual(exp.get("support"), "experimental")
        self.assertTrue(exp.get("experimental"))
        windows = exp.get("quota_windows")
        self.assertIsInstance(windows, list, exp)
        self.assertEqual(len(windows), 1, windows)
        window = windows[0]
        self.assertEqual(window.get("window_label"), "5h")
        self.assertAlmostEqual(float(window.get("used_percent")), 85.0)
        self.assertAlmostEqual(float(window.get("remaining_percent")), 15.0)
        self.assertEqual(window.get("state_text"), "偏高")
        self.assertIn(str(exp_pool["reset_at"]), str(window.get("reset_text") or ""))
        exp_blocks = self._assert_a2ui_clean("query_provider_balance", exp)
        exp_text = json.dumps(exp_blocks, ensure_ascii=False)
        self.assertIn("5h", exp_text)
        self.assertIn("偏高", exp_text)

        # 不支持：统一不支持原因字段名与中文文案，零上游、不写快照
        self._reset_calls()
        unsupported = self._run_tool("query_provider_balance", {"provider_id": "openai"})
        self.assertTrue(unsupported.get("ok"), unsupported)
        self.assertEqual(unsupported.get("status"), "unsupported")
        self.assertEqual(unsupported.get("support"), "unsupported")
        self.assertEqual(unsupported.get("unsupported_reason"), "requires_admin_key")
        self.assertEqual(unsupported.get("reason_text"), "需要管理员密钥才能查询")
        self.assertNotIn("reason", unsupported)
        self.assertFalse((unsupported.get("balance") or {}).get("items"))
        self.assertFalse((unsupported.get("quota") or {}).get("pools"))
        self.assertFalse(unsupported.get("history_recorded"))
        self.assertEqual(self.gateway_calls, [])
        self.assertEqual(self._snapshot_rows("openai"), [])
        unsupported_blocks = self._assert_a2ui_clean("query_provider_balance", unsupported)
        self.assertIn("需要管理员密钥才能查询", json.dumps(unsupported_blocks, ensure_ascii=False))

        # 上游失败：稳定码 + 可读原因（带上游状态）、记录错误快照、零泄露
        self.gateway_behavior["deepseek"] = lambda provider_id, kwargs: (
            {
                "error": "balance_http_error",
                "status": 401,
                "upstream_error_body": SENTINEL_RAW_BODY,
                "upstream_url": SENTINEL_UPSTREAM_URL,
            },
            502,
        )
        self._reset_calls()
        failed = self._run_tool("query_provider_balance", {"provider_id": "deepseek", "refresh": True})
        self.assertFalse(failed.get("ok"), failed)
        self.assertIn("balance_http_error", json.dumps(failed, ensure_ascii=False))
        readable = str(failed.get("error_text") or failed.get("error") or "")
        self.assertIn("上游余额接口返回错误", readable)
        self.assertIn("401", readable)
        self.assertEqual(failed.get("upstream_status"), 401)
        self.assertTrue(failed.get("history_recorded"))
        self._assert_no_secrets(failed, "query_provider_balance 失败")
        self._assert_a2ui_clean("query_provider_balance", failed)
        self.assertEqual(sorted(row["status"] for row in self._snapshot_rows("deepseek")), ["error", "ok"])

        # 非法入参：在调用服务与网关前拒绝
        self._reset_calls()
        before = len(self._snapshot_rows())
        for bad_args in ({}, {"provider_id": "deepseek", "refresh": "yes"}, {"provider_id": 123}):
            bad = self._run_tool("query_provider_balance", bad_args)
            self.assertFalse(bad.get("ok"), (bad_args, bad))
            self.assertTrue(bad.get("error"), (bad_args, bad))
        self.assertEqual(self.gateway_calls, [])
        self.assertEqual(len(self._snapshot_rows()), before)

    async def test_ac3_list_provider_balance_history_matches_page_for_7_30_90_days(self):
        self._set_providers([("deepseek", "DeepSeek 主号", 1, "deepseek")])
        now = _now()
        self._seed_snapshot(
            "deepseek", _iso(now - timedelta(hours=1, minutes=10)), snapshot_id="snap-1h",
            remaining="10.00", total="50.00", quota_pools=[_quota_pool(used=30, remaining=70)],
        )
        self._seed_snapshot(
            "deepseek", _iso(now - timedelta(hours=2)), snapshot_id="snap-2h-err",
            status="error", error_code="balance_timeout",
        )
        self._seed_snapshot("deepseek", _iso(now - timedelta(days=3)), snapshot_id="snap-3d", remaining="20.00", total="50.00")
        self._seed_snapshot(
            "deepseek", _iso(now - timedelta(days=20)), snapshot_id="snap-20d",
            remaining="30.00", total="50.00", quota_pools=[_quota_pool(used=50, remaining=50)],
        )
        self._seed_snapshot("deepseek", _iso(now - timedelta(days=60)), snapshot_id="snap-60d", remaining="40.00", total="50.00")
        self._seed_snapshot("deepseek", _iso(now - timedelta(days=100)), snapshot_id="snap-100d", remaining="50.00", total="50.00")
        rows_before = len(self._snapshot_rows("deepseek"))
        self._reset_calls()

        expected_counts = {"7d": 3, "30d": 4, "90d": 5}
        expected_ok_points = {"7d": 2, "30d": 3, "90d": 4}
        # 夹具中仅 snap-1h 与 snap-20d 带 quota_pools（snap-60d 未带），90 天窗口最多 2 个额度点。
        expected_quota_points = {"7d": 1, "30d": 2, "90d": 2}
        for range_key, count in expected_counts.items():
            with self.subTest(range=range_key):
                tool = self._run_tool("list_provider_balance_history", {
                    "provider_id": "deepseek", "range": range_key,
                })
                page = await self._page(
                    "GET", "/api/providers/deepseek/balance/history?range=" + range_key
                )
                self.assertEqual(page.status_code, 200, page.text)
                page_body = page.json()
                self.assertTrue(tool.get("ok"), tool)
                self.assertEqual(tool.get("range"), range_key)
                self.assertEqual(tool.get("provider_id"), "deepseek")
                for field in ("retention", "snapshots", "trend", "truncated"):
                    self.assertEqual(tool.get(field), page_body.get(field), (range_key, field))
                self.assertEqual(len(tool["snapshots"]), count, range_key)
                statuses = [item["status"] for item in tool["snapshots"]]
                self.assertIn("error", statuses, range_key)
                balance_series = tool["trend"].get("balance_series", [])
                self.assertEqual(len(balance_series), 1, range_key)
                self.assertEqual(len(balance_series[0]["points"]), expected_ok_points[range_key], range_key)
                self.assertEqual(
                    len((tool["trend"].get("quota_series") or [{}])[0].get("points", [])),
                    expected_quota_points[range_key], range_key,
                )
                self._assert_no_secrets(tool, "历史工具 " + range_key)
                self._assert_a2ui_clean("list_provider_balance_history", tool)

        # 默认范围 30d、默认 limit 200；limit 截断同页面
        default_tool = self._run_tool("list_provider_balance_history", {"provider_id": "deepseek"})
        self.assertEqual(default_tool.get("range"), "30d")
        self.assertEqual(len(default_tool.get("snapshots", [])), 4)
        self.assertFalse(default_tool.get("truncated"))
        limited_tool = self._run_tool("list_provider_balance_history", {
            "provider_id": "deepseek", "range": "30d", "limit": 2,
        })
        limited_page = await self._page("GET", "/api/providers/deepseek/balance/history?range=30d&limit=2")
        for field in ("snapshots", "trend", "truncated"):
            self.assertEqual(limited_tool.get(field), limited_page.json().get(field), field)
        self.assertTrue(limited_tool.get("truncated"))

        # 非法参数与不存在接入方：中文原因同 ERROR_TEXT，不触达网关
        for args, code in (
            ({"provider_id": "deepseek", "range": "1d"}, "invalid_history_query"),
            ({"provider_id": "deepseek", "limit": 0}, "invalid_history_query"),
            ({"provider_id": "deepseek", "limit": 501}, "invalid_history_query"),
            ({"provider_id": "absent"}, "provider_not_found"),
            ({"provider_id": "BAD ID"}, "invalid_provider_id"),
        ):
            bad = self._run_tool("list_provider_balance_history", args)
            self.assertFalse(bad.get("ok"), (args, bad))
            self.assertEqual(bad.get("error"), provider_balance.ERROR_TEXT[code], (args, bad))

        self.assertEqual(self.gateway_calls, [], "历史查询只读快照，不触发网关")
        self.assertEqual(len(self._snapshot_rows("deepseek")), rows_before)

    async def test_ac3_query_provider_balances_matches_page_summary_reason_and_error_text(self):
        self._set_providers([
            ("deepseek", "DeepSeek 主号", 1, "deepseek"),
            ("exp", "套餐接入方", 1, "exp"),
            ("openai", "OpenAI", 1, "openai"),
            ("fail", "失败接入方", 1, "deepseek"),
        ])
        shared_pool = _quota_pool()
        self.gateway_behavior = {
            "deepseek": lambda provider_id, kwargs: (
                self._ok_envelope("deepseek", fetched_at=self.fetched_at), None,
            ),
            "exp": lambda provider_id, kwargs: (
                self._ok_envelope(
                    "exp", preset_id="exp", experimental=True, fetched_at=self.fetched_at,
                    quota_pools=[shared_pool],
                ),
                None,
            ),
            "fail": lambda provider_id, kwargs: (
                {"error": "balance_http_error", "status": 503, "upstream_error_body": SENTINEL_RAW_BODY},
                502,
            ),
        }
        requested = ["deepseek", "exp", "openai", "fail"]
        page = await self._page("POST", "/api/providers/balances/query", {
            "provider_ids": requested, "refresh": True,
        })
        self.assertEqual(page.status_code, 200, page.text)
        page_body = page.json()
        self._assert_no_secrets(page_body, "批量页面")

        self._reset_calls()
        result = self._run_tool("query_provider_balances", {
            "provider_ids": requested, "refresh": True,
        })
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(result.get("refresh"))
        self.assertEqual(result.get("summary"), page_body.get("summary"))
        self.assertEqual(result.get("summary"), {
            "total": 4, "ok": 2, "unsupported": 1, "error": 1,
        })
        self.assertIsInstance(result.get("queried_at"), str)
        called = sorted(call["provider_id"] for call in self.gateway_calls)
        self.assertEqual(called, ["deepseek", "exp", "fail"])
        self.assertTrue(all(call["refresh"] is True for call in self.gateway_calls), self.gateway_calls)

        page_items = {item["provider_id"]: item for item in page_body["results"]}
        tool_items = {item["provider_id"]: item for item in result.get("results", [])}
        self.assertEqual([item["provider_id"] for item in result.get("results", [])], requested)
        self.assertEqual(set(tool_items), set(page_items))
        shared_fields = (
            "provider_name", "enabled", "status", "ok", "experimental", "fetched_at",
            "cached", "balance", "quota", "reason", "error", "upstream_status", "history_recorded",
        )
        for provider_id, page_item in page_items.items():
            tool_item = tool_items[provider_id]
            if provider_id == "fail" or tool_item.get("status") == "error" or tool_item.get("ok") is False:
                # #184 已审契约：失败项不含 preset_id（与 test_chat_batch_balance 既有断言一致）。
                self.assertNotIn("preset_id", tool_item, provider_id)
            else:
                self.assertEqual(tool_item.get("preset_id"), self.provider_types[provider_id], provider_id)
            for field in shared_fields:
                self.assertEqual(tool_item.get(field), page_item.get(field), (provider_id, field))
        self.assertEqual(tool_items["openai"].get("reason"), "requires_admin_key")
        self.assertEqual(tool_items["openai"].get("reason_text"), "需要管理员密钥才能查询")
        fail_text = tool_items["fail"].get("error_text")
        self.assertIsInstance(fail_text, str, tool_items["fail"])
        self.assertIn("上游余额接口返回错误", fail_text)
        self.assertIn("503", fail_text)
        self.assertEqual(tool_items["fail"].get("upstream_status"), 503)
        self.assertTrue(tool_items["fail"].get("history_recorded"))
        self.assertFalse(tool_items["openai"].get("history_recorded"))
        self._assert_no_secrets(result, "query_provider_balances")
        blocks = self._assert_a2ui_clean("query_provider_balances", result)
        self.assertIn("共 4 项 · 成功 2 · 不支持 1 · 失败 1", json.dumps(blocks, ensure_ascii=False))
        rows_db = self._snapshot_rows()
        self.assertEqual({row["provider_id"] for row in rows_db}, {"deepseek", "exp", "fail"})
        for row in rows_db:
            if row["provider_id"] == "fail":
                self.assertEqual(row["status"], "error")
        self._assert_no_secrets(json.dumps(rows_db, ensure_ascii=False), "批量快照表")

        # 省略 provider_ids 查登记库全部接入方；不支持项零上游
        self._reset_calls()
        all_result = self._run_tool("query_provider_balances", {})
        self.assertTrue(all_result.get("ok"), all_result)
        self.assertFalse(all_result.get("refresh"))
        self.assertEqual((all_result.get("summary") or {}).get("total"), len(self.provider_types))
        self.assertNotIn("openai", [call["provider_id"] for call in self.gateway_calls])

        # 非法批量入参：调用查询前拒绝，不触达网关、不写快照
        self._reset_calls()
        before = len(self._snapshot_rows())
        for bad_ids in ([], ["BAD"]):
            bad = self._run_tool("query_provider_balances", {"provider_ids": bad_ids})
            self.assertFalse(bad.get("ok"), (bad_ids, bad))
            self.assertIn(provider_balance.ERROR_TEXT["invalid_provider_ids"], str(bad.get("error")), bad)
        self.assertEqual(self.gateway_calls, [])
        self.assertEqual(len(self._snapshot_rows()), before)

    async def test_ac3_merged_balance_tools_mapping_role_catalog_and_denied_direct_calls(self):
        for tool in BALANCE_TOOLS:
            with self.subTest(tool=tool):
                self.assertEqual(perm.READ_TOOL_ACTIONS.get(tool), "provider_balance.read")
                self.assertEqual(perm.tool_action(tool), "provider_balance.read")

        self._set_providers([("deepseek", "DeepSeek 主号", 1, "deepseek"), ("openai", "OpenAI", 1, "openai")])
        self._seed_a_fresh_deepseek()
        self._reset_calls()
        for role in ALLOWED_ROLES:
            with self.subTest(role=role):
                self.role = role
                info = await self.client.get("/api/chat/info")
                self.assertEqual(info.status_code, 200, (role, info.text))
                names = list(info.json()["tools"])
                for tool in BALANCE_TOOLS:
                    self.assertIn(tool, names, (role, tool))
                expected_reads = set(self._expected_read_tools(role))
                self.assertTrue(expected_reads.issubset(set(names)), (role, expected_reads - set(names)))
                declared_reads = {item["function"]["name"] for item in chat_tools.tool_schemas()}
                listed_reads = set(names) & declared_reads
                self.assertEqual(listed_reads, expected_reads, role)
                self.assertFalse((declared_reads - expected_reads) & set(names), role)
                if role == "cost_admin":
                    for forbidden in (
                        "propose_provider_upsert", "propose_key_create", "probe_endpoint",
                        "provider_model_diff", "propose_reload", "propose_usage_rebuild",
                    ):
                        self.assertNotIn(forbidden, names, forbidden)
                    platform_reads = set(self._expected_read_tools("platform_admin"))
                    self.assertLessEqual(listed_reads, platform_reads)
                    self.assertTrue(platform_reads - listed_reads, "成本管理员可读工具应少于平台超管")

        args_by_tool = {
            "list_provider_balances": {"provider_ids": "deepseek"},
            "query_provider_balance": {"provider_id": "deepseek"},
            "list_provider_balance_history": {"provider_id": "deepseek"},
            "query_provider_balances": {"provider_ids": ["deepseek"]},
        }
        for role in DENIED_ROLES:
            with self.subTest(role=role):
                role_names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
                for tool in BALANCE_TOOLS:
                    self.assertNotIn(tool, role_names, (role, tool))
                    denied = self._run_tool(tool, args_by_tool[tool], role=role)
                    self.assertFalse(denied.get("ok"), (role, tool, denied))
                    self.assertEqual(denied.get("error"), "当前账号没有该工具权限", (role, tool))
        self.assertEqual(self.gateway_calls, [])
        self.assertEqual(self.presets_calls, [])
        self.assertEqual(len(self._snapshot_rows("deepseek")), 1)

        with mock.patch.dict(perm.MATRIX_ZH["provider_balance.read"], {"cost_admin": "禁止"}):
            self.role = "cost_admin"
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 200, info.text)
            names = list(info.json()["tools"])
            for tool in BALANCE_TOOLS:
                self.assertNotIn(tool, names, tool)
                denied = self._run_tool(tool, args_by_tool[tool], role="cost_admin")
                self.assertEqual(denied.get("error"), "当前账号没有该工具权限", tool)
        self.assertEqual(self.gateway_calls, [])
        self.assertEqual(self.presets_calls, [])

    async def test_ac3_cost_admin_chat_sse_exposes_balance_tools_without_write_escalation(self):
        self._set_providers([("deepseek", "DeepSeek 主号", 1, "deepseek"), ("openai", "OpenAI", 1, "openai")])
        fresh_ts = self._seed_a_fresh_deepseek()
        self.gateway_behavior = {
            "deepseek": lambda provider_id, kwargs: (
                self._ok_envelope("deepseek", fetched_at=self.fetched_at), None,
            ),
        }
        self._reset_calls()
        self.role = "cost_admin"
        self.ctx = {
            "account_id": "acc-cost",
            "login_name": "cost",
            "display_name": "Cost",
            "kind": "internal",
            "session_id": "s-cost",
        }
        tool_calls = [
            {
                "id": "call_list",
                "name": "list_provider_balances",
                "arguments": json.dumps({"provider_ids": "deepseek,openai"}, ensure_ascii=False),
            },
            {
                "id": "call_single",
                "name": "query_provider_balance",
                "arguments": json.dumps({"provider_id": "deepseek"}, ensure_ascii=False),
            },
            {
                "id": "call_history",
                "name": "list_provider_balance_history",
                "arguments": json.dumps({"provider_id": "deepseek", "range": "7d"}, ensure_ascii=False),
            },
            {
                "id": "call_batch",
                "name": "query_provider_balances",
                "arguments": json.dumps({"provider_ids": ["deepseek", "openai"]}, ensure_ascii=False),
            },
        ]

        def responder(index, body, request):
            if index == 0:
                return _reply(body, tool_calls=tool_calls)
            return _reply(body, content="余额查询完成。")

        response, fake = await self._post("查一下接入方余额并看历史", responder=responder)
        self.assertEqual(response.status_code, 200, response.text)
        events = _sse_events(response)
        self.assertEqual([name for name, _ in events].count("done"), 1)
        self.assertIn("余额查询完成", _text_of(events))
        self.assertGreaterEqual(len(fake.requests), 2, "四个工具应在一轮内执行并回传模型")
        sent_tools = [item["function"]["name"] for item in fake.requests[0]["tools"]]
        for tool in BALANCE_TOOLS:
            self.assertIn(tool, sent_tools)
        for forbidden in (
            "propose_provider_upsert", "propose_key_create", "probe_endpoint",
            "propose_reload", "propose_usage_rebuild",
        ):
            self.assertNotIn(forbidden, sent_tools)
        call_names = [data.get("name") for name, data in events if name == "tool.call"]
        self.assertEqual(call_names, [item["name"] for item in tool_calls])
        results = [data for name, data in events if name == "tool.result"]
        self.assertEqual(len(results), 4, results)
        self.assertTrue(all(item.get("ok") for item in results), results)
        second = json.dumps(fake.requests[-1]["messages"], ensure_ascii=False)
        self.assertIn("deepseek", second)
        self.assertIn("需要管理员密钥才能查询", second)
        self._assert_no_secrets(second, "模型第二轮输入")
        self._assert_no_secrets(response.text, "SSE 响应")
        log = self._latest_log()
        self.assertEqual(log.get("status"), "ok")
        tool_log_names = []
        conn = sqlite3.connect(str(self.admin))
        try:
            row = conn.execute(
                "SELECT role, tool_calls_json FROM chat_turn_logs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(row[0], "cost_admin")
            tool_log_names = [item["name"] for item in json.loads(row[1] or "[]")]
        finally:
            conn.close()
        self.assertEqual(tool_log_names, [item["name"] for item in tool_calls])
        self._assert_no_secrets(self._all_logs_text(), "对话日志")
        rows = {row["provider_id"]: row for row in self._snapshot_rows()}
        self.assertEqual(rows["deepseek"]["fetched_at"], self.fetched_at)
        self.assertNotIn("openai", rows)
        self.assertNotEqual(rows["deepseek"]["fetched_at"], fresh_ts)


if __name__ == "__main__":
    unittest.main()
