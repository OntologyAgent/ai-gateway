"""议题 #183 对话线：余额历史与趋势只读工具（list_provider_balance_history）。

设计：docs/design/183-balance-history-chat-query.md。本文件只放测试、测试数据与假模型剧本（Mock），
不改实现、设计或需求。覆盖 AC-3：声明与权限、复用 provider_balance.history 与页面接口逐项一致、
三档 range / 默认值 / 边界 / 非法参数拒绝、失败映射与不伪造余额、A2UI 摘要 / 快照表 / 趋势表、
只读零副作用、SSE 全链路与越权执行前拒绝。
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
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.system import balance_history, provider_balance

TOOL = "list_provider_balance_history"
PROVIDER = "deepseek"
OTHER_PROVIDER = "openai"
FIXED_NOW = datetime(2026, 12, 23, 2, 30, 0, tzinfo=timezone.utc)
FIXED_NOW_ISO = "2026-12-23T02:30:00Z"
SECRET_SENTINEL = "SENTINEL-183-secret-do-not-return"
UPSTREAM_HOST_SENTINEL = "secret.upstream.example"
RAW_SENTINEL = "RAW-UPSTREAM-RESPONSE-183"

# 工具计数不写死具体数字（#183 设计 5f5c0fd4 / 同批统一口径）：按合并后的声明全集、
# 动作映射与角色裁剪动态核对；新增其它读工具或 #191 调整 list_provider_balances 时无需改本文件。
REQUIRED_SUCCESS_FIELDS = (
    "provider_id", "range", "from", "to", "sampled_at", "retention",
    "snapshots", "trend", "truncated",
)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ok_payload(
    *,
    remaining: str = "10.00",
    total: str = "20.00",
    used: int = 30,
    quota_remaining: int = 70,
    pool_id: str = "tokens_5h",
    window: str = "5h",
) -> dict:
    return {
        "balance": {
            "items": [
                {
                    "type": "wallet",
                    "currency": "CNY",
                    "remaining": remaining,
                    "total": total,
                    "secret": SECRET_SENTINEL,
                    "raw": RAW_SENTINEL,
                }
            ]
        },
        "quota": {
            "pools": [
                {
                    "id": pool_id,
                    "window": window,
                    "unit": "%",
                    "limit": 100,
                    "used": used,
                    "remaining": quota_remaining,
                    "debug": SECRET_SENTINEL,
                }
            ]
        },
        "secret": SECRET_SENTINEL,
        "upstream_host": UPSTREAM_HOST_SENTINEL,
        "raw": RAW_SENTINEL,
    }


def _sse_events(response: httpx.Response) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for frame in response.text.split("\n\n"):
        frame = frame.strip()
        if not frame:
            continue
        name = ""
        data: dict = {}
        for line in frame.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        if name:
            events.append((name, data))
    return events


class BalanceHistoryChatBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        chat_routes._conversations.clear()
        chat_routes._inflight.clear()
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1, type TEXT);"
            "INSERT INTO providers VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1, 'deepseek');"
            "INSERT INTO providers VALUES ('openai', 'OpenAI', 'OPENAI_API_KEY', 1, 'openai');"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE users (id TEXT PRIMARY KEY, kind TEXT, login_name TEXT, display_name TEXT, enabled INTEGER, status TEXT);"
            "CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER, key_prefix TEXT);"
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE usage_events (request_id TEXT, ts TEXT, org_id TEXT, model TEXT, status_code INTEGER);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');"
        )
        conn.commit()
        conn.close()

        self.ctx = {
            "account_id": "acc-1", "login_name": "root", "display_name": "Root",
            "kind": "internal", "session_id": "s1",
        }
        self.role = "platform_admin"
        self.now = FIXED_NOW
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:9"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(balance_history, "_now_utc", return_value=FIXED_NOW),
            mock.patch.object(provider_balance, "_now_iso", return_value=FIXED_NOW_ISO),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        chat_routes._conversations.clear()
        chat_routes._inflight.clear()
        self.tmp.cleanup()

    # ── 数据与辅助 ─────────────────────────────────────────────────────────

    def insert_snapshot(
        self,
        snapshot_id: str,
        fetched_at: datetime,
        *,
        provider_id: str = PROVIDER,
        status: str = "ok",
        error_code: str | None = None,
        payload: object | None = None,
        adapter: str | None = "deepseek_balance",
    ) -> None:
        if payload is None:
            payload = {"balance": {"items": []}, "quota": {"pools": []}}
        payload_json = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        stamp = _iso(fetched_at)
        conn = sqlite3.connect(self.admin)
        try:
            conn.execute(
                "INSERT INTO provider_balance_snapshots"
                "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at, cached, error_code, payload_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    snapshot_id, provider_id, "deepseek", adapter, status, stamp, stamp, 0, error_code, payload_json,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def seed_history(self, provider_id: str = PROVIDER) -> None:
        """7/30/90 天边界内外、成功与失败、另一接入方与敏感字段哨兵。"""
        # 90 天外（任何范围都不计入）
        self.insert_snapshot("s-90-out", self.now - timedelta(days=90, seconds=1), provider_id=provider_id,
                             payload=_ok_payload(remaining="15.00", used=5, quota_remaining=95))
        self.insert_snapshot("s-90-edge", self.now - timedelta(days=90), provider_id=provider_id,
                             payload=_ok_payload(remaining="14.00", used=10, quota_remaining=90))
        self.insert_snapshot("s-30-out", self.now - timedelta(days=30, seconds=1), provider_id=provider_id,
                             payload=_ok_payload(remaining="13.00", used=15, quota_remaining=85))
        self.insert_snapshot("s-30-edge", self.now - timedelta(days=30), provider_id=provider_id,
                             payload=_ok_payload(remaining="12.00", used=20, quota_remaining=80))
        self.insert_snapshot("s-7-out", self.now - timedelta(days=7, seconds=1), provider_id=provider_id,
                             payload=_ok_payload(remaining="11.00", used=25, quota_remaining=75))
        self.insert_snapshot("s-7-edge", self.now - timedelta(days=7), provider_id=provider_id,
                             payload=_ok_payload(remaining="10.00", used=30, quota_remaining=70))
        self.insert_snapshot("s-ok-1", self.now - timedelta(hours=3), provider_id=provider_id,
                             payload=_ok_payload(remaining="9.00", used=40, quota_remaining=60))
        self.insert_snapshot("s-ok-2", self.now - timedelta(hours=2), provider_id=provider_id,
                             payload=_ok_payload(remaining="8.00", used=50, quota_remaining=50))
        self.insert_snapshot("s-err", self.now - timedelta(hours=1), provider_id=provider_id,
                             status="error", error_code="balance_timeout", payload={})

    def seed_other_provider(self) -> None:
        self.insert_snapshot("other-ok", self.now - timedelta(minutes=30), provider_id=OTHER_PROVIDER,
                             payload=_ok_payload(remaining="99.99", total="100.00"))

    def tool(self, args: dict, *, role: str = "platform_admin") -> dict:
        return chat_tools.dispatch(TOOL, args, role=role)

    async def api_history(self, provider_id: str = PROVIDER, **params) -> httpx.Response:
        query = {key: value for key, value in params.items() if value is not None}
        return await self.client.get(f"/api/providers/{provider_id}/balance/history", params=query)

    def snapshot_rows(self) -> list[tuple]:
        conn = sqlite3.connect(self.admin)
        try:
            return conn.execute(
                "SELECT * FROM provider_balance_snapshots ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def db_state(self, db_path: Path, *, exclude: tuple[str, ...] = ()) -> dict:
        conn = sqlite3.connect(db_path)
        try:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            state = {}
            for table in sorted(tables):
                if table in exclude:
                    continue
                state[table] = conn.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall()
            return state
        finally:
            conn.close()

    def logged_tool_calls(self) -> list[dict]:
        conn = sqlite3.connect(self.admin)
        try:
            row = conn.execute(
                "SELECT tool_calls_json FROM chat_turn_logs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            return json.loads(row[0]) if row and row[0] else []
        finally:
            conn.close()

    # ── AC-3：声明、权限与清单同步 ─────────────────────────────────────────

    async def test_tool_declared_mapped_and_visible_only_to_balance_readers(self) -> None:
        declared = {item["name"]: item for item in chat_tools.DECLARATIONS}
        self.assertIn(TOOL, declared, "READ_TOOLS 缺少余额历史只读工具 " + TOOL)
        declaration = declared[TOOL]
        self.assertTrue(callable(declaration.get("handler")), TOOL + " 缺少 handler")
        self.assertEqual(perm.READ_TOOL_ACTIONS.get(TOOL), "provider_balance.read", "必须复用既有 provider_balance.read 动作")
        self.assertEqual(perm.tool_action(TOOL), "provider_balance.read")
        self.assertEqual(set(perm.READ_TOOL_ACTIONS), set(declared), "读工具动作映射与声明必须一一对应")

        properties = declaration.get("properties") or {}
        self.assertEqual(set(properties), {"provider_id", "range", "limit"}, "入参只能是 provider_id / range / limit")
        self.assertEqual(declaration.get("required"), ["provider_id"], "provider_id 必填")
        self.assertEqual(properties["provider_id"].get("type"), "string")
        self.assertEqual(properties["range"].get("type"), "string")
        self.assertEqual(set(properties["range"].get("enum") or []), {"7d", "30d", "90d"})
        self.assertEqual(properties["limit"].get("type"), "integer")

        # 清单同步：按合并后全集动态核对（不写死具体数字）。
        declared_names = [item["name"] for item in chat_tools.DECLARATIONS]
        self.assertEqual(len(chat_tools.READ_TOOLS), len(chat_tools.DECLARATIONS))
        self.assertEqual(len(chat_tools.READ_TOOLS), len(chat_tools.handlers()))
        self.assertEqual(len(declared_names), len(set(declared_names)), "读工具声明不得重名")
        self.assertEqual(set(perm.READ_TOOL_ACTIONS), set(declared_names), "每个读工具都要有动作映射且无多余映射")

        for role in perm.ROLES:
            self.assertEqual(
                chat_routes._tool_allowed(role, TOOL, {}),
                perm.evaluate(role, "provider_balance.read").allowed,
                (role, "工具裁剪应与 provider_balance.read 动作一致"),
            )
        for role in perm.INTERNAL_ROLES:
            names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            self.assertIn(TOOL, names, role)
            self.assertEqual(len(names), len(set(names)), role)
            self.assertTrue(chat_routes._tool_allowed(role, TOOL, {}), role)
            expected_read = {
                item["name"] for item in chat_tools.READ_TOOLS
                if perm.evaluate(role, perm.READ_TOOL_ACTIONS[item["name"]]).allowed
                and not (
                    item["name"] == "list_auth_events"
                    and perm.audit_filter_for(role) is not None
                )
            }
            self.assertTrue(expected_read.issubset(set(names)), role)
            self.role = role
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 200, (role, info.text))
            self.assertEqual(info.json()["tools"], names, role)

        # 既有最新快照工具仍声明并挂同一动作；其按 #191 的自动刷新与 refresh 摘要行为另由 #191 回归，
        # 本文件不把它与历史工具的只读断言混在一起。
        self.assertIn("list_provider_balances", declared, "既有 list_provider_balances 声明丢失")
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("list_provider_balances"), "provider_balance.read")

        # 无余额读取权限的角色：不可见、直接调用执行前被拒且不触达数据。
        for role in ("internal_member", "org_admin", "org_member", "machine"):
            self.assertFalse(chat_routes._tool_allowed(role, TOOL, {}), role)
            self.assertNotIn(TOOL, [item["function"]["name"] for item in chat_routes._tool_schemas(role)], role)
            with mock.patch.object(chat_tools, "dispatch", side_effect=AssertionError("越权时不应取数")) as mocked:
                denied = chat_routes.run_tool(TOOL, {"provider_id": PROVIDER}, role=role)
            self.assertFalse(denied.get("ok"), role)
            self.assertIn("权限", str(denied.get("error") or ""), role)
            mocked.assert_not_called()
        for role in ("internal_member", "machine", "org_member"):
            self.role = role
            info = await self.client.get("/api/chat/info")
            self.assertEqual(info.status_code, 403, role)
            self.assertEqual(info.json().get("action"), "chat.use", role)

    # ── AC-1/AC-3：与接口逐项一致、三档范围与边界 ─────────────────────────

    async def test_tool_matches_history_api_for_all_ranges_boundaries_and_defaults(self) -> None:
        self.seed_history()
        self.seed_other_provider()

        expected_ids = {
            "7d": ["s-err", "s-ok-2", "s-ok-1", "s-7-edge"],
            "30d": ["s-err", "s-ok-2", "s-ok-1", "s-7-edge", "s-7-out", "s-30-edge"],
            "90d": [
                "s-err", "s-ok-2", "s-ok-1", "s-7-edge", "s-7-out",
                "s-30-edge", "s-30-out", "s-90-edge",
            ],
        }
        cases = [("7d", "7d"), ("30d", "30d"), ("90d", "90d"), (None, None)]
        for requested, expected_range in cases:
            with self.subTest(range=requested):
                args = {"provider_id": PROVIDER}
                if requested is not None:
                    args["range"] = requested
                result = self.tool(args)
                self.assertTrue(result.get("ok"), result)
                api = await self.api_history(PROVIDER, range=requested)
                self.assertEqual(api.status_code, 200, api.text)
                api_body = api.json()
                status, direct_body = provider_balance.history(
                    PROVIDER, requested, None,
                    registry_db=main.REGISTRY_DB, admin_db=main.ADMIN_DB,
                )
                self.assertEqual(status, 200, direct_body)

                for field in REQUIRED_SUCCESS_FIELDS:
                    self.assertIn(field, result, "工具成功返回缺少字段 " + field)
                    self.assertEqual(result[field], api_body[field], (requested, field))
                    self.assertEqual(result[field], direct_body[field], (requested, field))

                selected = "30d" if expected_range is None else expected_range
                self.assertEqual(result["range"], selected)
                self.assertEqual([item["id"] for item in result["snapshots"]], expected_ids[selected])
                self.assertEqual(result["retention"], {"days": 90, "max_per_provider": 2000})
                self.assertEqual(result["sampled_at"], FIXED_NOW_ISO)
                self.assertEqual(result["from"], _iso(FIXED_NOW - timedelta(days=balance_history.RANGE_DAYS[selected])))
                self.assertEqual(result["to"], FIXED_NOW_ISO)
                self.assertFalse(result["truncated"])

                ids = {item["id"] for item in result["snapshots"]}
                self.assertNotIn("s-90-out", ids, "超出 90 天窗口的快照不得计入")
                self.assertNotIn("other-ok", ids, "只返回指定接入方的快照")
                if selected == "7d":
                    self.assertNotIn("s-7-out", ids, "7 天窗口外一秒钟的快照不得计入 7d")
                    self.assertNotIn("s-30-edge", ids)
                elif selected == "30d":
                    self.assertIn("s-7-out", ids)
                    self.assertIn("s-30-edge", ids, "恰在 30 天边界上的快照计入 30d")
                    self.assertNotIn("s-30-out", ids, "30 天窗口外一秒钟的快照不得计入 30d")
                else:
                    self.assertIn("s-30-out", ids)
                    self.assertIn("s-90-edge", ids, "恰在 90 天边界上的快照计入 90d")

                err = next(item for item in result["snapshots"] if item["id"] == "s-err")
                self.assertEqual(err["status"], "error")
                self.assertEqual(err["error_code"], "balance_timeout")
                self.assertEqual(err["balance"], {"items": []}, "失败快照不得伪造余额")
                self.assertEqual(err["quota"], {"pools": []}, "失败快照不得伪造额度")

                # 趋势只含成功快照，不含失败时间点；余额按 (currency, type) 升序。
                trend_text = json.dumps(result["trend"], ensure_ascii=False)
                self.assertNotIn(err["fetched_at"], trend_text, "失败快照不得进入趋势")
                balance = result["trend"]["balance_series"][0]
                self.assertEqual((balance["currency"], balance["type"]), ("CNY", "wallet"))
                self.assertEqual(
                    [point["fetched_at"] for point in balance["points"]],
                    [item["fetched_at"] for item in reversed(result["snapshots"]) if item["status"] == "ok"],
                )
                quota = result["trend"]["quota_series"][0]
                self.assertEqual(quota["pool_id"], "tokens_5h")
                self.assertEqual((quota["window"], quota["unit"]), ("5h", "%"))
                self.assertTrue(all(page["limit"] == 100 for page in quota["points"]))

                blob = json.dumps(result, ensure_ascii=False)
                for sentinel in (SECRET_SENTINEL, UPSTREAM_HOST_SENTINEL, RAW_SENTINEL):
                    self.assertNotIn(sentinel, blob, "工具结果不得返回密钥、上游地址或原文")

        # trend 排在 snapshots 前，避免模型侧 4000 字符截断先丢趋势。
        ordered = self.tool({"provider_id": PROVIDER})
        self.assertTrue(ordered.get("ok"), ordered)
        keys = list(ordered)
        self.assertLess(keys.index("trend"), keys.index("snapshots"))

    async def test_tool_limit_default_200_truncates_and_explicit_bounds(self) -> None:
        # 30 天内 205 条成功快照：验证默认 limit=200、显式 1/200/500 与 truncated，接口逐项一致。
        for index in range(205):
            self.insert_snapshot(
                f"bulk-{index:03d}", self.now - timedelta(minutes=index + 1),
                payload=_ok_payload(remaining=f"{200 - index}.00", used=index % 100, quota_remaining=100 - (index % 100)),
            )
        cases = [
            ({}, 200, True),
            ({"limit": 1}, 1, True),
            ({"limit": 200}, 200, True),
            ({"limit": 205}, 205, False),
            ({"limit": 500}, 205, False),
            ({"range": "7d", "limit": 3}, 3, True),
        ]
        for extra, expected_count, expected_truncated in cases:
            with self.subTest(extra=extra):
                result = self.tool({"provider_id": PROVIDER, **extra})
                self.assertTrue(result.get("ok"), result)
                self.assertEqual(len(result["snapshots"]), expected_count)
                self.assertEqual(result["truncated"], expected_truncated)
                # 倒序：最新在前。
                timestamps = [item["fetched_at"] for item in result["snapshots"]]
                self.assertEqual(timestamps, sorted(timestamps, reverse=True))
                api = await self.api_history(PROVIDER, **extra)
                self.assertEqual(api.status_code, 200, api.text)
                api_body = api.json()
                for field in REQUIRED_SUCCESS_FIELDS:
                    self.assertEqual(result[field], api_body[field], (extra, field))

    # ── AC-2/AC-3：参数校验、错误码映射与失败不伪造 ─────────────────────────

    async def test_tool_rejects_invalid_params_types_and_maps_errors(self) -> None:
        self.seed_history()

        invalid_ranges = ("1d", "7D", "", "all", 7, ["7d"], True, {"range": "7d"})
        for bad_range in invalid_ranges:
            with self.subTest(bad_range=bad_range):
                result = self.tool({"provider_id": PROVIDER, "range": bad_range})
                self.assertFalse(result.get("ok"), bad_range)
                self.assertEqual(
                    result.get("error"), provider_balance.ERROR_TEXT["invalid_history_query"],
                    "range 非法类型或越界必须按接口同口径拒绝，不做静默转换",
                )
                self.assertNotIn("snapshots", result)
                self.assertNotIn("trend", result)

        invalid_limits = (0, -1, 501, 1000, True, False, "10", "abc", 1.5, 200.0, [], {})
        for bad_limit in invalid_limits:
            with self.subTest(bad_limit=bad_limit):
                result = self.tool({"provider_id": PROVIDER, "limit": bad_limit})
                self.assertFalse(result.get("ok"), bad_limit)
                self.assertEqual(
                    result.get("error"), provider_balance.ERROR_TEXT["invalid_history_query"],
                    "limit 非法类型或越界必须按接口同口径拒绝，不做静默转换",
                )
                self.assertNotIn("snapshots", result)

        # 合法边界 1 与 500 可用；默认值 30d / 200 见上一条。
        for valid_limit in (1, 500):
            result = self.tool({"provider_id": PROVIDER, "limit": valid_limit})
            self.assertTrue(result.get("ok"), (valid_limit, result))

        for bad_provider in ("BAD ID", "UPPER", "a" * 65):
            with self.subTest(bad_provider=bad_provider):
                result = self.tool({"provider_id": bad_provider})
                self.assertFalse(result.get("ok"), bad_provider)
                self.assertEqual(result.get("error"), provider_balance.ERROR_TEXT["invalid_provider_id"])

        # 缺少或类型错误的 provider_id：拒绝并给出中文，不返回数据。
        for args in ({}, {"provider_id": None}, {"provider_id": ""}, {"provider_id": 123}, {"provider_id": ["deepseek"]}):
            with self.subTest(args=args):
                result = self.tool(args)
                self.assertFalse(result.get("ok"), args)
                error = str(result.get("error") or "")
                self.assertRegex(error, r"[\u4e00-\u9fff]", args)
                self.assertNotIn("snapshots", result)

        absent = self.tool({"provider_id": "absent"})
        self.assertFalse(absent.get("ok"), absent)
        self.assertEqual(absent.get("error"), provider_balance.ERROR_TEXT["provider_not_found"])

        # 快照表未就绪
        old_admin = Path(self.tmp.name) / "old-admin.db"
        conn = sqlite3.connect(old_admin)
        conn.execute("CREATE TABLE something_else (id TEXT)")
        conn.commit()
        conn.close()
        with mock.patch.object(main, "ADMIN_DB", str(old_admin)):
            not_ready = self.tool({"provider_id": PROVIDER})
        self.assertFalse(not_ready.get("ok"), not_ready)
        self.assertEqual(not_ready.get("error"), provider_balance.ERROR_TEXT["balance_history_not_ready"])

        # 登记库未配置
        with mock.patch.object(main, "REGISTRY_DB", ""):
            no_registry = self.tool({"provider_id": PROVIDER})
        self.assertFalse(no_registry.get("ok"), no_registry)
        self.assertEqual(no_registry.get("error"), provider_balance.ERROR_TEXT["registry_not_configured"])

        # 范围内无快照返回 ok 与空列表
        empty = self.tool({"provider_id": OTHER_PROVIDER, "range": "7d"})
        self.assertTrue(empty.get("ok"), empty)
        self.assertEqual(empty["snapshots"], [])
        self.assertEqual(empty["trend"], {"balance_series": [], "quota_series": []})
        self.assertFalse(empty["truncated"])

    # ── AC-3：只读、复用同一查询函数、不联网不写库 ──────────────────────────

    async def test_tool_reuses_history_and_is_read_only(self) -> None:
        self.seed_history()
        admin_before = self.db_state(self.admin)
        registry_before = self.db_state(self.registry)
        calls: list[tuple] = []
        original_history = provider_balance.history

        def spy_history(*args, **kwargs):
            calls.append((args, kwargs))
            return original_history(*args, **kwargs)

        with mock.patch.object(provider_balance, "history", side_effect=spy_history), \
                mock.patch.object(provider_balance, "_gateway_call", side_effect=AssertionError("历史查询不应调用上游")), \
                mock.patch.object(provider_balance, "load_gateway_presets", side_effect=AssertionError("历史查询不应读网关模板")), \
                mock.patch.object(balance_history, "record_snapshot", side_effect=AssertionError("历史查询不应写快照")), \
                mock.patch.object(chat_tools, "_gateway_json", side_effect=AssertionError("历史查询不应访问网关")):
            result = self.tool({"provider_id": PROVIDER, "range": "7d", "limit": 10})

        self.assertTrue(result.get("ok"), result)
        self.assertEqual(len(calls), 1, "必须复用 provider_balance.history 一次")
        args, kwargs = calls[0]
        provider_arg = args[0] if len(args) > 0 else kwargs.get("provider_id")
        range_arg = args[1] if len(args) > 1 else (kwargs.get("range") if "range" in kwargs else kwargs.get("range_key"))
        limit_arg = args[2] if len(args) > 2 else kwargs.get("limit")
        self.assertEqual(provider_arg, PROVIDER)
        self.assertEqual(range_arg, "7d")
        self.assertEqual(limit_arg, 10)
        self.assertEqual(kwargs.get("registry_db"), main.REGISTRY_DB)
        self.assertEqual(kwargs.get("admin_db"), main.ADMIN_DB)
        for forbidden in ("gateway_base_url", "admin_token"):
            self.assertNotIn(forbidden, kwargs, "不得传网关参数")

        self.assertEqual(self.db_state(self.admin), admin_before, "只读工具不得改管理库（含快照表）")
        self.assertEqual(self.db_state(self.registry), registry_before, "只读工具不得改登记库")

    # ── AC-2/AC-3：失败不伪造余额、A2UI 摘要/快照表/趋势表 ───────────────────

    async def test_a2ui_summary_snapshot_and_trend_tables(self) -> None:
        self.seed_history()
        result = self.tool({"provider_id": PROVIDER, "range": "7d"})
        self.assertTrue(result.get("ok"), result)
        blocks, diagnostics = chat_a2ui.blocks_for_tool(TOOL, result, "t0")
        self.assertEqual(diagnostics, [])
        self.assertTrue(blocks, "A2UI 必须输出摘要与表格")
        self.assertEqual(blocks[0]["component"], "Text", "首块应为文本摘要")
        summary = blocks[0]["text"]
        for token in (PROVIDER, "7d", result["from"], result["to"], "成功", "3", "失败", "1", "90", "2000"):
            self.assertIn(token, summary, "摘要缺少 " + token)

        components = [block["component"] for block in blocks]
        self.assertNotIn("BarChart", components, "不得用条形图做跨币种或跨单位换算")
        self.assertTrue(set(components).issubset({"Text", "Table"}), components)

        tables = [block for block in blocks if block["component"] == "Table"]
        self.assertGreaterEqual(len(tables), 2, "至少包含快照表与趋势表")

        def has_col(columns: list[str], *keywords: str) -> bool:
            return any(any(keyword in str(column) for keyword in keywords) for column in columns)

        snapshot_table = next(
            (table for table in tables if has_col(table.get("columns") or [], "时间") and has_col(table.get("columns") or [], "状态")),
            None,
        )
        self.assertIsNotNone(snapshot_table, "缺少快照表（时间/状态列）")
        snapshot_columns = snapshot_table.get("columns") or []
        for keywords in (("抓取时间", "时间"), ("状态",), ("余额",), ("套餐额度", "额度"), ("错误",)):
            self.assertTrue(has_col(snapshot_columns, *keywords), f"快照表缺列：{keywords}，实际 {snapshot_columns}")
        snapshot_rows = snapshot_table.get("rows") or []
        self.assertEqual(len(snapshot_rows), 4, "7d 内 3 条成功 + 1 条失败")
        err_ts = next(item["fetched_at"] for item in result["snapshots"] if item["id"] == "s-err")
        ok_ts = next(item["fetched_at"] for item in result["snapshots"] if item["id"] == "s-ok-2")
        err_row = next(row for row in snapshot_rows if any(err_ts in str(cell) for cell in row))
        ok_row = next(row for row in snapshot_rows if any(ok_ts in str(cell) for cell in row))
        err_text = " ".join(str(cell) for cell in err_row)
        ok_text = " ".join(str(cell) for cell in ok_row)
        self.assertTrue("失败" in err_text or "error" in err_text.lower(), err_row)
        self.assertTrue("balance_timeout" in err_text or "超时" in err_text, err_row)
        self.assertTrue("成功" in ok_text or "ok" in ok_text.lower(), ok_row)
        self.assertIn("8.00", ok_text)
        self.assertIn("CNY", ok_text)
        self.assertTrue("tokens_5h" in ok_text or "5h" in ok_text, ok_row)
        self.assertIn("50", ok_text, "额度行应显示 used / remaining / limit 数值")
        self.assertIn("100", ok_text)
        for forbidden in ("CNY", "USD", "tokens_5h", "0.00"):
            self.assertNotIn(forbidden, err_text, "失败快照不得显示伪造余额或额度：" + err_text)
        self.assertIn(err_ts, " ".join(str(cell) for cell in snapshot_rows[0]), "快照按新到旧，失败快照最新应排第一")

        trend_tables = [table for table in tables if table is not snapshot_table]
        self.assertTrue(trend_tables, "缺少趋势表")
        trend_columns = [col for table in trend_tables for col in (table.get("columns") or [])]
        for keywords in (("序列", "指标"), ("时间",), ("剩余",), ("总额", "合计"), ("已用", "使用"), ("上限", "限额", "limit", "Limit")):
            self.assertTrue(has_col(trend_columns, *keywords), f"趋势表缺列：{keywords}，实际 {trend_columns}")
        trend_rows = [row for table in trend_tables for row in (table.get("rows") or [])]
        trend_text = json.dumps(trend_rows, ensure_ascii=False)
        self.assertNotIn(err_ts, trend_text, "失败快照不得进入趋势表")
        self.assertIn("CNY", trend_text)
        for remaining in ("10.00", "9.00", "8.00", "20.00"):
            self.assertIn(remaining, trend_text, "余额趋势应包含成功快照点 " + remaining)
        self.assertTrue("tokens_5h" in trend_text or "5h" in trend_text, trend_text)
        self.assertIn("100", trend_text)
        self.assertLessEqual(len(trend_rows), chat_a2ui.MAX_TABLE_ROWS)
        self.assertLessEqual(len(snapshot_rows), chat_a2ui.MAX_TABLE_ROWS)

        # 截断提示：limit=2 时 truncated=True，摘要必须提示截断。
        truncated_result = self.tool({"provider_id": PROVIDER, "range": "7d", "limit": 2})
        self.assertTrue(truncated_result.get("truncated"))
        truncated_blocks, _ = chat_a2ui.blocks_for_tool(TOOL, truncated_result, "t1")
        self.assertIn("截断", truncated_blocks[0]["text"])

        # 直接构造带伪造余额的失败快照：A2UI 仍只显示状态与错误文本，不显示余额/额度。
        forged = {
            "id": "fake-err",
            "status": "error",
            "fetched_at": "2026-12-22T00:00:00Z",
            "adapter": "deepseek_balance",
            "error_code": "balance_timeout",
            "balance": {"items": [{"type": "wallet", "currency": "CNY", "remaining": "999.00", "total": "999.00"}]},
            "quota": {"pools": [{"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 0, "remaining": 100}]},
        }
        forged_result = {
            **result,
            "snapshots": [forged],
            "trend": {"balance_series": [], "quota_series": []},
            "truncated": False,
        }
        forged_blocks, forged_diag = chat_a2ui.blocks_for_tool(TOOL, forged_result, "t2")
        self.assertEqual(forged_diag, [])
        forged_tables = [block for block in forged_blocks if block["component"] == "Table"]
        forged_rows_text = json.dumps([row for table in forged_tables for row in (table.get("rows") or [])], ensure_ascii=False)
        for forbidden in ("999.00", "CNY", "tokens_5h", "USD"):
            self.assertNotIn(forbidden, forged_rows_text, "失败快照不得显示伪造余额：" + forged_rows_text)

        kept, clean_diag = chat_a2ui.sanitize_components(blocks)
        self.assertEqual(clean_diag, [])
        self.assertEqual(kept, blocks)

    async def test_a2ui_empty_range_shows_empty_tables_and_respects_row_limit(self) -> None:
        empty_result = self.tool({"provider_id": OTHER_PROVIDER, "range": "7d"})
        self.assertTrue(empty_result.get("ok"), empty_result)
        blocks, diagnostics = chat_a2ui.blocks_for_tool(TOOL, empty_result, "e0")
        self.assertEqual(diagnostics, [])
        summary = blocks[0]["text"]
        self.assertIn(OTHER_PROVIDER, summary)
        self.assertIn("7d", summary)
        for token in ("成功", "0", "失败", "0"):
            self.assertIn(token, summary)
        tables = [block for block in blocks if block["component"] == "Table"]
        self.assertTrue(tables, "空范围也要给空表提示")
        self.assertTrue(all((table.get("rows") or []) == [] for table in tables))
        kept, clean_diag = chat_a2ui.sanitize_components(blocks)
        self.assertEqual(clean_diag, [])
        for table in (block for block in kept if block["component"] == "Table"):
            self.assertTrue(table.get("empty") is True, "空表应带 empty 标记/空表提示")
        self.assertNotIn("BarChart", [block["component"] for block in kept])

        # 超过行数上限时由既有 sanitize_components 截到 MAX_TABLE_ROWS。
        many_snapshots = [
            {
                "id": f"m{index}", "status": "ok", "fetched_at": f"2026-12-22T00:{index // 60:02d}:{index % 60:02d}Z",
                "adapter": "deepseek_balance", "error_code": None,
                "balance": {"items": [{"type": "wallet", "currency": "CNY", "remaining": str(index), "total": "100"}]},
                "quota": {"pools": []},
            }
            for index in range(chat_a2ui.MAX_TABLE_ROWS + 10)
        ]
        many_points = [
            {"fetched_at": f"2026-12-22T01:{index // 60:02d}:{index % 60:02d}Z", "remaining": str(index), "total": "100"}
            for index in range(chat_a2ui.MAX_TABLE_ROWS + 10)
        ]
        large_result = {
            **empty_result,
            "provider_id": PROVIDER,
            "from": "2026-12-16T00:00:00Z",
            "to": "2026-12-23T00:00:00Z",
            "snapshots": many_snapshots,
            "trend": {
                "balance_series": [{"currency": "CNY", "type": "wallet", "points": many_points}],
                "quota_series": [],
            },
        }
        large_blocks, _ = chat_a2ui.blocks_for_tool(TOOL, large_result, "big")
        shown, _ = chat_a2ui.sanitize_components(large_blocks)
        for table in (block for block in shown if block["component"] == "Table"):
            self.assertLessEqual(len(table.get("rows") or []), chat_a2ui.MAX_TABLE_ROWS)
            self.assertTrue(table.get("rows"), "超过上限的表格应截到上限而非清空")

        self.assertEqual(chat_a2ui._selftest(), 0)

    # ── AC-3：SSE 全链路、日志脱敏、只读与越权复判 ─────────────────────────

    async def test_chat_sse_uses_tool_emits_a2ui_and_logs_redacted_without_side_effects(self) -> None:
        self.seed_history()
        admin_before = self.db_state(self.admin, exclude=("chat_turn_logs",))
        registry_before = self.db_state(self.registry)
        asks: list[dict] = []

        async def fake_ask(messages, allow_tools=True, role=None):
            asks.append({"messages": json.loads(json.dumps(messages)), "allow_tools": allow_tools, "role": role})
            if len(asks) == 1:
                yield "tool_calls", [
                    {
                        "id": "call-balance-history",
                        "name": TOOL,
                        "arguments": json.dumps({"provider_id": PROVIDER, "range": "7d", "limit": 50}),
                    }
                ]
            else:
                yield "text", "已完成余额历史查询。"
            yield "done", None

        with mock.patch.object(chat_routes, "_ask_model", new=fake_ask), \
                mock.patch.object(provider_balance, "_gateway_call", side_effect=AssertionError("对话历史查询不应调上游")), \
                mock.patch.object(balance_history, "record_snapshot", side_effect=AssertionError("对话历史查询不应写快照")):
            response = await self.client.post("/api/chat", json={"message": "查一下 deepseek 最近 7 天余额历史与趋势"})

        self.assertEqual(response.status_code, 200, response.text)
        events = _sse_events(response)
        self.assertEqual([name for name, _ in events].count("done"), 1)
        calls = [data for name, data in events if name == "tool.call"]
        self.assertEqual([item["name"] for item in calls], [TOOL])
        self.assertEqual(calls[0]["args"], {"provider_id": PROVIDER, "range": "7d", "limit": 50})
        results = [data for name, data in events if name == "tool.result"]
        self.assertEqual([(item["name"], item["ok"]) for item in results], [(TOOL, True)])
        a2ui_text = json.dumps([data for name, data in events if name == "a2ui"], ensure_ascii=False)
        self.assertIn('"component": "Text"', a2ui_text)
        self.assertIn('"component": "Table"', a2ui_text)
        self.assertNotIn('"component": "BarChart"', a2ui_text)
        self.assertIn("已完成余额历史查询", "".join(str(data.get("text") or "") for name, data in events if name == "text.delta"))

        # 第二轮模型收到的工具结果：trend 在 snapshots 前，且不超过 4000 字符截断前就含趋势。
        self.assertEqual(len(asks), 2)
        self.assertEqual(asks[0]["role"], "platform_admin")
        tool_messages = [msg for msg in asks[1]["messages"] if msg.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 1)
        tool_content = tool_messages[0]["content"]
        self.assertLessEqual(len(tool_content), 4000)
        self.assertLess(tool_content.index('"trend"'), tool_content.index('"snapshots"'))
        self.assertNotIn(SECRET_SENTINEL, tool_content)
        self.assertNotIn(UPSTREAM_HOST_SENTINEL, tool_content)

        # 对话日志记录完整工具结果，沿用递归脱敏，且不泄露哨兵。
        logged = self.logged_tool_calls()
        self.assertEqual([item["name"] for item in logged], [TOOL])
        self.assertTrue(logged[0]["ok"])
        logged_result = logged[0]["result"]
        self.assertTrue(logged_result.get("ok"))
        for field in REQUIRED_SUCCESS_FIELDS:
            self.assertIn(field, logged_result)
        for sentinel in (SECRET_SENTINEL, UPSTREAM_HOST_SENTINEL, RAW_SENTINEL):
            self.assertNotIn(sentinel, json.dumps(logged, ensure_ascii=False))
            self.assertNotIn(sentinel, response.text)

        # 只读：除新增一条对话日志外，管理库/登记库零变化。
        self.assertEqual(self.db_state(self.admin, exclude=("chat_turn_logs",)), admin_before)
        self.assertEqual(self.db_state(self.registry), registry_before)
        conn = sqlite3.connect(self.admin)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM chat_turn_logs").fetchone()[0], 1)
        finally:
            conn.close()

    async def test_sse_model_call_to_unauthorized_tool_is_denied_without_data(self) -> None:
        self.seed_history()
        self.assertEqual(perm.READ_TOOL_ACTIONS.get(TOOL), "provider_balance.read")
        self.role = "internal_readonly"
        self.ctx = {
            "account_id": "acc-view", "login_name": "viewer", "display_name": "Viewer",
            "kind": "internal", "session_id": "s-view",
        }

        asks = {"round": 0}

        async def fake_ask(messages, allow_tools=True, role=None):
            asks["round"] += 1
            if asks["round"] == 1:
                yield "tool_calls", [
                    {
                        "id": "call-denied",
                        "name": TOOL,
                        "arguments": json.dumps({"provider_id": PROVIDER, "range": "7d"}),
                    }
                ]
            else:
                yield "text", "当前账号没有该工具权限。"
            yield "done", None

        # 模拟工具动作被改到内部只读不具备的动作：清单裁剪与执行前复判都应拒绝。
        with mock.patch.dict(perm.READ_TOOL_ACTIONS, {TOOL: "config.write"}, clear=False), \
                mock.patch.object(chat_tools, "dispatch", side_effect=AssertionError("越权时不应取数")) as mocked, \
                mock.patch.object(chat_routes, "_ask_model", new=fake_ask):
            info = await self.client.get("/api/chat/info")
            response = await self.client.post("/api/chat", json={"message": "查 deepseek 余额历史"})

        self.assertEqual(info.status_code, 200, info.text)
        self.assertNotIn(TOOL, info.json()["tools"])
        self.assertEqual(response.status_code, 200, response.text)
        results = [data for name, data in _sse_events(response) if name == "tool.result"]
        self.assertEqual([(item["name"], item["ok"]) for item in results], [(TOOL, False)])
        self.assertIn("当前账号没有该工具权限", response.text)
        mocked.assert_not_called()
        logged = self.logged_tool_calls()
        self.assertEqual(len(logged), 1)
        self.assertFalse(logged[0]["ok"])
        self.assertIn("权限", str(logged[0]["result"].get("error") or ""))
        self.assertNotIn("s-ok-2", response.text)
        self.assertNotIn("s-err", response.text)


if __name__ == "__main__":
    unittest.main()
