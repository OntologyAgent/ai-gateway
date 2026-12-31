"""议题 #193：Kimi Coding Plan / MiniMax M Plan 订阅型接入方与套餐额度对话线测试。

测试方案：docs/test/193-kimi-minimax-subscription-quota-chat.md。
本文件只放测试、测试数据与 Mock，不改实现。

- AC-1（页面/对话双线创建）：接入方与接入点写表单校验、`/api/forms/validate`、
  `/api/change/plan` / apply 的密钥掩码与零回显、非法输入与无权限零变化，
  kimi-coding / minimax-coding 模板键、协议面与模板默认地址贯穿同一份变更文档。
- AC-2（对话线额度查询/刷新与展示，复用 #181/#182/#191/#187）：
  `query_provider_balance` 的 Kimi 5h/周/月总额度/月编程额度与 MiniMax 5h/周窗口文案、
  百分比钳制与缺值「—」、状态顺序、重置时间、不支持/无套餐/解析失败/空额度池/无权限与
  哨兵零泄露；`list_provider_balances` 的 5 分钟自动刷新、`refresh` 摘要、#182 派生字段与
  #187 概览/行内摘要/attentions；刷新后 `fetched_at` 更新且 `cached=false`，页面最新摘要、
  历史与对话读到同一快照。

工具计数与角色可见清单一律从 `chat_tools.DECLARATIONS` 与权限矩阵动态推导/相对断言，
不写死全局总数，避免与并行议题 #181/#183/#184/#187/#191 合并后漂移。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth import permissions as perm
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.core.v13_schema import BALANCE_HISTORY_SCHEMA_STATEMENTS
from server.system import balance_history, provider_balance

REPO_ROOT = Path(__file__).resolve().parents[3]
PRESETS_PATH = REPO_ROOT / "gateway" / "provider-presets.json"

SECRET_SENTINEL = "SENTINEL-193-UPSTREAM-SECRET-9f8e7d"
RAW_SENTINEL = "RAW-UPSTREAM-193-payload"
URL_SENTINEL = "https://secret-193.upstream.example/balance"
PASSWORD = "StrongPassw0rd!"

BALANCE_COLUMNS = ["接入方", "支持", "快照状态", "余额", "套餐额度", "查询时间"]
SUPPORT_LABEL_EXPERIMENTAL = "实验性支持"


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# 相对当前时间锚点生成夹具时间：重置时间取未来偏移、抓取时间取过去偏移，
# 不写死绝对未来/过去日期（遵循 COO 2027-01-01 test-plan 新规）。
_ANCHOR = _now().replace(microsecond=0)


def _ts(minutes: int = 0, seconds: int = 0) -> str:
    return _iso(_ANCHOR + timedelta(minutes=minutes, seconds=seconds))


KIMI_WINDOW_FIXTURE = [
    {"id": "window-5h", "window": "5h", "unit": "%", "limit": 100, "used": 30, "remaining": 70, "reset_at": _ts(minutes=300), "unlimited": False, "state": "ok"},
    {"id": "window-week", "window": "week", "unit": "%", "limit": 100, "used": 80, "remaining": 20, "reset_at": _ts(minutes=600), "unlimited": False, "state": "ok"},
    {"id": "window-month-total", "window": "month_total", "unit": "%", "limit": 100, "used": 100, "remaining": 0, "reset_at": _ts(minutes=1200), "unlimited": False, "state": "ok"},
    {"id": "window-month-code", "window": "month_code", "unit": "%", "limit": 100, "used": None, "remaining": None, "reset_at": None, "unlimited": False, "state": ""},
]

MINIMAX_WINDOW_FIXTURE = [
    {"id": "mm-5h", "window": "5h", "unit": "%", "limit": 100, "used": 30, "remaining": 70, "reset_at": _ts(minutes=300), "unlimited": False, "state": "ok"},
    {"id": "mm-week", "window": "week", "unit": "%", "limit": 100, "used": 60, "remaining": 40, "reset_at": _ts(minutes=600), "unlimited": False, "state": "ok"},
]


class _LogCollector(logging.Handler):
    """收集所有 INFO 及以上日志文本；不依赖某条日志一定出现，只用来断言密钥不出现在日志里。"""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@contextmanager
def _capture_logs():
    collector = _LogCollector()
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(collector)
    if old_level > logging.INFO or old_level == logging.NOTSET:
        root.setLevel(logging.INFO)
    try:
        yield collector
    finally:
        root.removeHandler(collector)
        root.setLevel(old_level)


def _presets() -> list[dict]:
    return json.loads(PRESETS_PATH.read_text(encoding="utf-8"))["presets"]


def _template(preset_id: str) -> dict:
    for item in _presets():
        if item.get("preset_id") == preset_id:
            return item
    raise AssertionError("模板目录缺少 " + preset_id)


def _presets_with_plain() -> list[dict]:
    presets = _presets()
    presets.append({
        "preset_id": "plain-no-balance",
        "name": "无余额模板",
        "category": "official",
        "protocols": ["openai_chat"],
        "base_urls": {"openai_chat": "https://plain.example/v1"},
        "default_models": [{"client": "plain-model", "upstream": "plain-model"}],
    })
    return presets


def _pct(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text in ("", "—", "-"):
        return None
    text = text.rstrip("%").strip()
    try:
        return float(text)
    except ValueError:
        return None


def _blocks_json(blocks: list[dict]) -> str:
    return json.dumps(blocks, ensure_ascii=False)


def _table_text(table: dict) -> str:
    return json.dumps(table, ensure_ascii=False)


def _refresh_arg(call) -> bool:
    if call.kwargs.get("refresh") is not None:
        return bool(call.kwargs["refresh"])
    if len(call.args) > 1:
        return bool(call.args[1])
    return False


def _ok_envelope(
    pools: list[dict],
    *,
    balances: list[dict] | None = None,
    fetched_at: str = _ts(minutes=-1),
    cached: bool = False,
    experimental: bool = True,
    provider_id: str = "kimi-sub",
    preset_id: str = "kimi-coding",
    history_recorded: bool = True,
    extra: dict | None = None,
) -> dict:
    envelope = {
        "provider_id": provider_id,
        "provider_name": provider_id.upper(),
        "enabled": True,
        "preset_id": preset_id,
        "ok": True,
        "status": "ok",
        "adapter": "kimi_coding_quota" if preset_id == "kimi-coding" else "minimax_coding_quota",
        "parser_version": 1,
        "experimental": experimental,
        "fetched_at": fetched_at,
        "cached": cached,
        "balance": {"items": balances if balances is not None else [
            {"type": "wallet", "currency": "CNY", "remaining": "12.34", "total": "20.00", "used": "7.66", "unlimited": False}
        ]},
        "quota": {"pools": pools},
        "reason": None,
        "error": None,
        "upstream_status": None,
        "history_recorded": history_recorded,
    }
    if extra:
        envelope.update(extra)
    return envelope


def _unsupported_envelope(
    reason: str,
    *,
    provider_id: str = "kimi-sub",
    preset_id: str = "kimi-coding",
    experimental: bool = True,
) -> dict:
    return {
        "provider_id": provider_id,
        "provider_name": provider_id.upper(),
        "enabled": True,
        "preset_id": preset_id,
        "ok": True,
        "status": "unsupported",
        "adapter": None,
        "parser_version": None,
        "experimental": experimental,
        "fetched_at": None,
        "cached": False,
        "balance": {"items": []},
        "quota": {"pools": []},
        "reason": reason,
        "error": None,
        "upstream_status": None,
        "history_recorded": False,
        "secret": SECRET_SENTINEL,
        "upstream_url": URL_SENTINEL,
        "raw": RAW_SENTINEL,
    }


def _latest_row(
    provider_id: str,
    *,
    preset_id: str,
    support: str = "supported",
    unsupported_reason: str | None = None,
    fetched_at: str | None = None,
    status: str = "ok",
    error_code: str | None = None,
    balance: list[dict] | None = None,
    pools: list[dict] | None = None,
    last_success_at: str | None = None,
    enabled: bool = True,
) -> dict:
    latest = None
    if fetched_at is not None:
        latest = {
            "status": status,
            "fetched_at": fetched_at,
            "error_code": error_code,
            "balance": {"items": balance if balance is not None else []} if status == "ok" else {"items": []},
            "quota": {"pools": pools if pools is not None else []} if status == "ok" else {"pools": []},
        }
    return {
        "provider_id": provider_id,
        "provider_name": provider_id.upper(),
        "preset_id": preset_id,
        "enabled": enabled,
        "support": support,
        "unsupported_reason": unsupported_reason,
        "latest": latest,
        "last_success_at": last_success_at if last_success_at is not None else (
            fetched_at if status == "ok" else None
        ),
        "secret": SECRET_SENTINEL,
        "upstream_url": URL_SENTINEL,
        "raw": RAW_SENTINEL,
    }


def _latest_payload(rows: list[dict], sampled_at: str | None = None) -> dict:
    return {
        "sampled_at": sampled_at or _iso(_now()),
        "providers": rows,
        "secret": SECRET_SENTINEL,
        "raw": RAW_SENTINEL,
    }


def _query_ok(provider_ids) -> tuple[int, dict]:
    ids = list(provider_ids or [])
    return 200, {
        "ok": True,
        "queried_at": _iso(_now()),
        "summary": {"total": len(ids), "ok": len(ids), "unsupported": 0, "error": 0},
        "results": [],
    }


def _reason_list(items) -> list[str]:
    return [str(item.get("reason")) for item in (items or []) if isinstance(item, dict)]


class Ac1FormValidationTests(unittest.TestCase):
    """AC-1 对话写表单与页面共用字段规则；出表单不写库、密钥零回显。"""

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE providers (
                id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER,
                logo TEXT, logo_color TEXT, type TEXT, website TEXT, api_key_url TEXT,
                sort_order INTEGER, credential_hint TEXT, credential_fingerprint TEXT
            );
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER,
                enabled INTEGER, model_version TEXT, context_window INTEGER,
                max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT, effort_default TEXT
            );
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, ts TEXT, actor TEXT, source_ip TEXT, reason TEXT,
                result TEXT, ops_json TEXT, category TEXT, scope TEXT, detail TEXT, changes_json TEXT
            );
            INSERT INTO providers VALUES (
                'kimi-existing','Kimi 订阅','KIMI_EXISTING_API_KEY',1,'','','kimi-coding',
                '','',NULL,'sk-t…3456','fp-kimi'
            );
            INSERT INTO providers VALUES (
                'minimax-existing','MiniMax 订阅','MINIMAX_EXISTING_API_KEY',1,'','','minimax-coding',
                '','',NULL,'sk-m…3456','fp-minimax'
            );
            """
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);
            """
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.execute("CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.commit()
        conn.close()
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _snapshot(self) -> dict:
        out: dict = {}
        for table in ("providers", "endpoints", "settings", "admin_changes"):
            conn = sqlite3.connect(self.registry)
            try:
                out[table] = conn.execute("SELECT * FROM " + table + " ORDER BY 1").fetchall()
            finally:
                conn.close()
        return out

    def _provider_values(self, preset_id: str, provider_id: str) -> dict:
        template = _template(preset_id)
        return {
            "id": provider_id,
            "name": template["name"],
            "type": preset_id,
            "enabled": "true",
            "logo_color": template.get("brand_color") or "#000000",
            "website": template.get("website") or "",
            "api_key_url": template.get("api_key_url") or "",
            "sort_order": "",
        }

    def _endpoint_values(self, preset_id: str, provider_id: str, protocol: str) -> dict:
        template = _template(preset_id)
        model = template["default_models"][0]
        short = {"anthropic_messages": "anthropic", "openai_chat": "chat", "openai_responses": "responses"}[protocol]
        slug = model["client"].lower().replace(".", "-")
        values = {
            "id": f"{provider_id}-{slug}-{short}",
            "provider_id": provider_id,
            "model_name": model["client"],
            "native_format": protocol,
            "upstream_model": model["upstream"],
            "base_url": template["base_urls"][protocol],
            "model_kind": "chat",
            "priority": "100",
            "enabled": "true",
        }
        if model.get("context_window"):
            values["context_window"] = str(model["context_window"])
        if model.get("max_output_tokens"):
            values["max_output_tokens"] = str(model["max_output_tokens"])
        if model.get("input_modalities"):
            values["input_modalities"] = ",".join(model["input_modalities"])
        if model.get("effort_levels"):
            values["effort_levels"] = ",".join(model["effort_levels"])
        if model.get("effort_default"):
            values["effort_default"] = model["effort_default"]
        return values

    def test_ac1_chat_forms_accept_kimi_minimax_values_and_reject_illegal_input(self) -> None:
        before = self._snapshot()
        for preset_id in ("kimi-coding", "minimax-coding"):
            template = _template(preset_id)
            provider_id = f"{preset_id}-new"
            self.assertEqual(
                chat_write.validate_values("provider_upsert", self._provider_values(preset_id, provider_id)),
                [],
                preset_id,
            )
            self.assertEqual(
                chat_write.validate_values(
                    "provider_set_secret",
                    {"id": f"{preset_id}-existing", "secret": "sk-193-test-secret-123456"},
                ),
                [],
                preset_id,
            )
            for protocol in template["protocols"]:
                values = self._endpoint_values(preset_id, provider_id, protocol)
                self.assertEqual(chat_write.validate_values("endpoint_upsert", values), [], (preset_id, protocol))

        # 非法输入：模板类型非法、协议面不在白名单、基础地址不是 https/loopback、密钥含空白或过短
        provider_bad = self._provider_values("kimi-coding", "kimi-bad")
        provider_bad["type"] = "Kimi Coding"
        provider_errors = chat_write.validate_values("provider_upsert", provider_bad)
        self.assertTrue(any("接入方类型" in item for item in provider_errors), provider_errors)

        bad_protocol = self._endpoint_values("kimi-coding", "kimi-new", "openai_chat")
        bad_protocol["native_format"] = "grpc"
        self.assertTrue(any("协议面" in item for item in chat_write.validate_values("endpoint_upsert", bad_protocol)))

        bad_url = self._endpoint_values("minimax-coding", "minimax-new", "anthropic_messages")
        bad_url["base_url"] = "ftp://api.minimax.io/anthropic"
        self.assertTrue(any("基础地址" in item for item in chat_write.validate_values("endpoint_upsert", bad_url)))

        missing_model = self._endpoint_values("kimi-coding", "kimi-new", "openai_chat")
        missing_model["model_name"] = ""
        self.assertTrue(any("客户端模型名" in item for item in chat_write.validate_values("endpoint_upsert", missing_model)))

        self.assertTrue(any(
            "上游密钥" in item
            for item in chat_write.validate_values("provider_set_secret", {"id": "kimi-existing", "secret": "sk short"})
        ))
        self.assertTrue(any(
            "上游密钥" in item
            for item in chat_write.validate_values("provider_set_secret", {"id": "kimi-existing", "secret": "abc"})
        ))

        # 出表单：带 type 字段、密钥密码框零回显；密钥哨兵不出现在 propose 任何返回值里
        template = _template("kimi-coding")
        proposed_provider = chat_write.propose("provider_upsert", {"id": "kimi-new", "name": template["name"]})
        self.assertTrue(proposed_provider.get("ok"), proposed_provider)
        provider_fields = {field["name"]: field for field in proposed_provider["form"]["fields"]}
        self.assertIn("type", provider_fields)
        self.assertEqual(proposed_provider["form"]["action"], "plan_provider_upsert")
        self.assertEqual(proposed_provider["op"], "provider.upsert")

        secret_probe = "sk-193-probe-secret-value"
        proposed_secret = chat_write.propose("provider_set_secret", {"id": "kimi-existing", "secret": secret_probe})
        self.assertTrue(proposed_secret.get("ok"), proposed_secret)
        secret_fields = {field["name"]: field for field in proposed_secret["form"]["fields"]}
        self.assertEqual(secret_fields["secret"]["type"], "password")
        self.assertEqual(secret_fields["secret"].get("value"), "")
        self.assertNotIn(secret_probe, json.dumps(proposed_secret, ensure_ascii=False))

        endpoint_values = self._endpoint_values("minimax-coding", "minimax-new", "openai_chat")
        proposed_endpoint = chat_write.propose("endpoint_upsert", {"id": endpoint_values["id"]})
        self.assertTrue(proposed_endpoint.get("ok"), proposed_endpoint)
        endpoint_fields = {field["name"]: field for field in proposed_endpoint["form"]["fields"]}
        self.assertEqual(endpoint_fields["native_format"]["type"], "select")
        option_values = [option["value"] for option in endpoint_fields["native_format"]["options"]]
        self.assertIn("openai_chat", option_values)
        self.assertIn("anthropic_messages", option_values)
        self.assertTrue(endpoint_fields["base_url"]["required"])

        # 出表单不写库：登记库与管理库前后一致
        self.assertEqual(self._snapshot(), before)


class Ac1RouteTests(unittest.IsolatedAsyncioTestCase):
    """AC-1 共享 /api/forms/validate 与 /api/change/plan/apply 链路、权限与密钥掩码。"""

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.permissions = PermissionStore(self.admin)
        account, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = account["id"]
        self.permissions.set_role(self.root_id, "platform_admin", updated_by="test")

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE providers (
                id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER,
                credential_mode TEXT, credential_ciphertext TEXT,
                credential_hint TEXT, credential_fingerprint TEXT
            );
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER
            );
            INSERT INTO providers VALUES (
                'kimi-existing','Kimi 订阅','KIMI_EXISTING_API_KEY',1,'stored','cipher',
                'sk-t…3456','fp-kimi'
            );
            """
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
            CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER);
            """
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE usage_daily (
                day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
                status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                not_captured INTEGER, last_ts TEXT
            );
            """
        )
        conn.commit()
        conn.close()

        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-193",
        }
        self.role = "platform_admin"
        self.run_calls: list[tuple[dict, bool]] = []

        async def fake_run_admin(doc, plan_only):
            snapshot = json.loads(json.dumps(doc, ensure_ascii=False))
            self.run_calls.append((snapshot, plan_only))
            changes = []
            for op in doc.get("ops") or []:
                if not isinstance(op, dict):
                    continue
                if op.get("op") == "provider.set_secret":
                    changes.append({
                        "op": "provider.set_secret",
                        "id": op.get("id"),
                        "secret": None,
                        "before": None,
                        "after": {"credential_hint": "sk-1…3456", "credential_fingerprint": "fp-193"},
                    })
                else:
                    changes.append({"op": op.get("op"), "id": op.get("id"), "before": None, "after": {}})
            return 0, {"ok": True, "changes": changes, "reload_required": True}, None, None

        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.permissions),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", new=mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None})),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in self.patches:
            patcher.start()
        transport = httpx.ASGITransport(app=main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _provider_values(self, preset_id: str, provider_id: str) -> dict:
        template = _template(preset_id)
        return {
            "id": provider_id,
            "name": template["name"],
            "type": preset_id,
            "enabled": "true",
            "logo_color": template.get("brand_color") or "#000000",
        }

    def _endpoint_values(self, preset_id: str, provider_id: str, protocol: str) -> dict:
        template = _template(preset_id)
        model = template["default_models"][0]
        short = {"anthropic_messages": "anthropic", "openai_chat": "chat", "openai_responses": "responses"}[protocol]
        slug = model["client"].lower().replace(".", "-")
        return {
            "id": f"{provider_id}-{slug}-{short}",
            "provider_id": provider_id,
            "model_name": model["client"],
            "native_format": protocol,
            "upstream_model": model["upstream"],
            "base_url": template["base_urls"][protocol],
            "model_kind": "chat",
            "priority": "100",
            "enabled": "true",
        }

    def _change_ops(self, preset_id: str) -> tuple[str, list[dict]]:
        template = _template(preset_id)
        provider_id = f"{preset_id}-main"
        secret = f"sk-193-{preset_id}-secret-123456"
        ops = [
            {
                "op": "provider.upsert",
                "id": provider_id,
                "name": template["name"],
                "credential_ref": provider_id.upper().replace("-", "_") + "_API_KEY",
                "enabled": True,
                "type": preset_id,
            },
            {"op": "provider.set_secret", "id": provider_id, "secret": secret},
        ]
        for protocol in template["protocols"]:
            ops.append({"op": "endpoint.upsert", **self._endpoint_values(preset_id, provider_id, protocol)})
        return secret, ops

    async def test_ac1_forms_validate_route_accepts_template_values_rejects_illegal_and_denies_roles(self) -> None:
        self.role = "platform_admin"
        for preset_id in ("kimi-coding", "minimax-coding"):
            provider_id = f"{preset_id}-formcheck"
            for kind, values in (
                ("provider_upsert", self._provider_values(preset_id, provider_id)),
                ("provider_set_secret", {"id": "kimi-existing", "secret": "sk-193-route-secret-123456"}),
                *(
                    ("endpoint_upsert", self._endpoint_values(preset_id, provider_id, protocol))
                    for protocol in _template(preset_id)["protocols"]
                ),
            ):
                response = await self.client.post("/api/forms/validate", json={"kind": kind, "values": values})
                self.assertEqual(response.status_code, 200, (preset_id, kind, response.text))
                self.assertEqual(response.json(), {"ok": True})

        invalid = self._endpoint_values("kimi-coding", "kimi-formcheck", "openai_chat")
        invalid["base_url"] = "ftp://api.kimi.com/coding"
        rejected = await self.client.post("/api/forms/validate", json={"kind": "endpoint_upsert", "values": invalid})
        self.assertEqual(rejected.status_code, 422, rejected.text)
        body = rejected.json()
        self.assertEqual(body.get("error"), "form_validation_failed")
        self.assertTrue(any(item.get("field") == "base_url" for item in body.get("errors") or []))

        # 无 config.write 权限：校验接口被拒、变更计划被拒且不调用网关
        for role in ("cost_admin", "internal_readonly"):
            self.role = role
            denied = await self.client.post(
                "/api/forms/validate",
                json={"kind": "provider_upsert", "values": self._provider_values("kimi-coding", "kimi-denied")},
            )
            self.assertEqual(denied.status_code, 403, (role, denied.text))
            self.assertEqual(denied.json().get("action"), "config.write")
            _, ops = self._change_ops("kimi-coding")
            plan_denied = await self.client.post("/api/change/plan", json={"ops": ops})
            self.assertEqual(plan_denied.status_code, 403, (role, plan_denied.text))
        self.assertEqual(self.run_calls, [])

    async def test_ac1_plan_apply_masks_secret_cancel_and_no_permission_zero_change(self) -> None:
        self.role = "platform_admin"
        for preset_id in ("kimi-coding", "minimax-coding"):
            template = _template(preset_id)
            secret, ops = self._change_ops(preset_id)
            with _capture_logs() as captured:
                planned = await self.client.post(
                    "/api/change/plan",
                    json={"ops": ops, "reason": f"新建 {template['name']} 订阅型接入方"},
                )
            self.assertEqual(planned.status_code, 200, planned.text)
            plan_body = planned.json()
            self.assertTrue(plan_body["reauth"]["required"])
            self.assertEqual(plan_body["reauth"]["ops"], ["provider.set_secret"])
            self.assertNotIn(secret, planned.text)
            self.assertNotIn(secret, "\n".join(captured.messages))
            secret_change = next(
                change for change in plan_body["report"]["changes"]
                if change.get("op") == "provider.set_secret"
            )
            self.assertEqual(set(secret_change["after"]), {"credential_hint", "credential_fingerprint"})
            token = plan_body["change_token"]
            self.assertTrue(token)

            planned_doc, plan_only = self.run_calls[-1]
            self.assertTrue(plan_only)
            planned_ops = planned_doc["ops"]
            provider_op = next(op for op in planned_ops if op["op"] == "provider.upsert")
            self.assertEqual(provider_op["type"], preset_id)
            endpoint_ops = [op for op in planned_ops if op["op"] == "endpoint.upsert"]
            self.assertEqual([op["native_format"] for op in endpoint_ops], template["protocols"])
            for op in endpoint_ops:
                self.assertEqual(op["base_url"], template["base_urls"][op["native_format"]])

            # 取消 / 未复验：不应用、不落库
            apply_calls_before = len([call for call in self.run_calls if not call[1]])
            cancelled = await self.client.post("/api/change/apply", json={"change_token": token})
            self.assertEqual(cancelled.status_code, 403, cancelled.text)
            self.assertEqual(cancelled.json().get("error"), "reauth_required")
            bad_reauth = await self.client.post(
                "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": "not-valid"}
            )
            self.assertEqual(bad_reauth.status_code, 403, bad_reauth.text)
            self.assertEqual(bad_reauth.json().get("error"), "reauth_invalid")
            self.assertEqual(len([call for call in self.run_calls if not call[1]]), apply_calls_before)

            issued = self.store.issue_reauth_token(
                self.root_id,
                self.ctx["session_id"],
                main.REAUTH_SCOPE,
                main._change_context(token),
                main.REAUTH_TTL_SECONDS,
            )
            with _capture_logs() as captured_apply:
                applied = await self.client.post(
                    "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": issued["token"]}
                )
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertNotIn(secret, applied.text)
            self.assertNotIn(secret, "\n".join(captured_apply.messages))
            self.assertEqual(len([call for call in self.run_calls if not call[1]]), apply_calls_before + 1)
            applied_doc, applied_plan_only = [call for call in self.run_calls if not call[1]][-1]
            self.assertFalse(applied_plan_only)
            self.assertEqual(applied_doc["ops"], planned_ops)

        # 无权限：不能生成计划、不触达网关
        calls_before = len(self.run_calls)
        for role in ("cost_admin", "internal_readonly"):
            self.role = role
            _, ops = self._change_ops("kimi-coding")
            denied = await self.client.post("/api/change/plan", json={"ops": ops})
            self.assertEqual(denied.status_code, 403, (role, denied.text))
            self.assertEqual(denied.json().get("action"), "config.write")
        self.assertEqual(len(self.run_calls), calls_before)


class Ac2QueryProviderBalanceToolTests(unittest.TestCase):
    """AC-2：query_provider_balance 契约、窗口映射、原因文案与无权限。"""

    def _dispatch_query(self, args: dict, envelope: dict, status_code: int = 200):
        with mock.patch.object(
            provider_balance,
            "query_provider_balance",
            return_value=(status_code, envelope),
        ) as service:
            result = chat_tools.dispatch("query_provider_balance", args)
        return result, service

    def test_ac2_query_tool_declared_permission_mapping_role_visibility_and_guard(self) -> None:
        declarations = {item["name"]: item for item in chat_tools.DECLARATIONS}
        self.assertIn("query_provider_balance", declarations, "对话读工具应声明 query_provider_balance")
        names = [item["name"] for item in chat_tools.DECLARATIONS]
        self.assertEqual(len(names), len(set(names)), "工具声明不应重名")
        declaration = declarations["query_provider_balance"]
        self.assertEqual(perm.READ_TOOL_ACTIONS.get("query_provider_balance"), "provider_balance.read")
        self.assertEqual(chat_routes._tool_actions_for("query_provider_balance", {}), ["provider_balance.read"])
        props = declaration.get("properties") or {}
        self.assertIn("provider_id", props)
        self.assertIn("refresh", props)
        self.assertEqual(props["refresh"].get("type"), "boolean")
        self.assertIn("provider_id", declaration.get("required") or [])

        # 角色可见性按权限矩阵动态推导，不写死工具总数或角色可见数量
        action = "provider_balance.read"
        roles = list(perm.MATRIX_ZH[action].keys())
        allowed_roles = [
            role for role in roles
            if perm.evaluate(role, action).allowed and perm.evaluate(role, "chat.use").allowed
        ]
        self.assertIn("platform_admin", allowed_roles)
        self.assertIn("internal_readonly", allowed_roles)
        denied_roles = [role for role in roles if role not in allowed_roles]
        self.assertTrue(denied_roles)
        for role in roles:
            names_for_role = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            if role in allowed_roles:
                self.assertIn("query_provider_balance", names_for_role, role)
                self.assertIn("list_provider_balances", names_for_role, role)
            else:
                self.assertNotIn("query_provider_balance", names_for_role, role)
                self.assertNotIn("list_provider_balances", names_for_role, role)

        # 无权限直接调用在触达服务前被拒（不读快照、不请求上游）
        with mock.patch.object(provider_balance, "query_provider_balance") as service:
            for role in denied_roles:
                denied = chat_routes.run_tool("query_provider_balance", {"provider_id": "kimi-sub"}, role=role)
                self.assertFalse(denied.get("ok"), (role, denied))
                self.assertIn("权限", denied.get("error", ""), (role, denied))
            service.assert_not_called()

    def test_ac2_query_tool_kimi_windows_percent_state_reset_and_clamping(self) -> None:
        pools = KIMI_WINDOW_FIXTURE + [
            {"id": "unlimited-pool", "window": "week", "unit": "%", "limit": 100, "used": 100, "remaining": 0, "reset_at": _ts(minutes=600), "unlimited": True, "state": "ok"},
            {"id": "state-exhausted", "window": "day", "unit": "%", "limit": 100, "used": 10, "remaining": 90, "reset_at": _ts(minutes=60), "unlimited": False, "state": "exhausted"},
            {"id": "clamp-upper", "window": "day", "unit": "%", "limit": 100, "used": 130, "remaining": -30, "reset_at": _ts(minutes=60), "unlimited": False, "state": "ok"},
            {"id": "clamp-lower", "window": "day", "unit": "%", "limit": 100, "used": -5, "remaining": 150, "reset_at": _ts(minutes=60), "unlimited": False, "state": "ok"},
            {"id": "count-ratio", "window": "day", "unit": "tokens", "limit": 3, "used": 1, "remaining": 2, "reset_at": _ts(minutes=60), "unlimited": False, "state": "ok"},
        ]
        envelope = _ok_envelope(
            pools,
            extra={"secret": SECRET_SENTINEL, "upstream_url": URL_SENTINEL, "raw": RAW_SENTINEL},
        )
        result, service = self._dispatch_query({"provider_id": "kimi-sub"}, envelope)
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(_refresh_arg(service.call_args), "默认查询不应强制刷新")
        self.assertEqual(service.call_args.kwargs.get("provider_id", service.call_args.args[0] if service.call_args.args else None), "kimi-sub")
        self.assertIs(result.get("experimental"), True)
        self.assertEqual(result.get("support_label"), SUPPORT_LABEL_EXPERIMENTAL)
        self.assertTrue(result.get("history_recorded"))

        windows = result.get("quota_windows")
        self.assertIsInstance(windows, list, result)
        by_id = {str(item.get("id")): item for item in windows if isinstance(item, dict)}
        expected_labels = {
            "window-5h": "5h",
            "window-week": "周",
            "window-month-total": "月总额度",
            "window-month-code": "月编程额度",
            "unlimited-pool": "周",
            "count-ratio": "日",
        }
        for pool_id, label in expected_labels.items():
            self.assertIn(pool_id, by_id, (pool_id, list(by_id)))
            self.assertEqual(by_id[pool_id].get("window_label"), label, pool_id)

        five_hour = by_id["window-5h"]
        self.assertAlmostEqual(_pct(five_hour.get("used_percent")), 30.0, places=1)
        self.assertAlmostEqual(_pct(five_hour.get("remaining_percent")), 70.0, places=1)
        self.assertEqual(five_hour.get("state_text"), "正常")
        self.assertIn(_ts(minutes=300), str(five_hour.get("reset_text") or ""))

        week = by_id["window-week"]
        self.assertAlmostEqual(_pct(week.get("used_percent")), 80.0, places=1)
        self.assertEqual(week.get("state_text"), "偏高")
        self.assertIn(_ts(minutes=600), str(week.get("reset_text") or ""))

        month_total = by_id["window-month-total"]
        self.assertAlmostEqual(_pct(month_total.get("used_percent")), 100.0, places=1)
        self.assertAlmostEqual(_pct(month_total.get("remaining_percent")), 0.0, places=1)
        self.assertEqual(month_total.get("state_text"), "已用尽")

        month_code = by_id["window-month-code"]
        for key in ("used_percent", "remaining_percent"):
            self.assertIsNone(_pct(month_code.get(key)), (key, month_code.get(key)))
            self.assertIn(str(month_code.get(key) or "").strip(), ("", "—"))
        self.assertEqual(month_code.get("state_text"), "未知")
        self.assertEqual(month_code.get("reset_text"), "重置时间未知")

        # 状态优先级：无限 > 已用尽（剩余 0 / used 100 / state=exhausted）> 偏高（>=80）> 未知 > 正常
        self.assertEqual(by_id["unlimited-pool"].get("state_text"), "无限")
        self.assertIn("不设重置", str(by_id["unlimited-pool"].get("reset_text") or ""))
        self.assertEqual(by_id["state-exhausted"].get("state_text"), "已用尽")
        self.assertEqual(by_id["clamp-upper"].get("state_text"), "已用尽")
        self.assertAlmostEqual(_pct(by_id["clamp-upper"].get("used_percent")), 100.0, places=1)
        self.assertAlmostEqual(_pct(by_id["clamp-upper"].get("remaining_percent")), 0.0, places=1)
        self.assertEqual(by_id["clamp-lower"].get("state_text"), "正常")
        self.assertAlmostEqual(_pct(by_id["clamp-lower"].get("used_percent")), 0.0, places=1)
        self.assertAlmostEqual(_pct(by_id["clamp-lower"].get("remaining_percent")), 100.0, places=1)
        self.assertAlmostEqual(_pct(by_id["count-ratio"].get("used_percent")), 33.3, places=1)
        self.assertAlmostEqual(_pct(by_id["count-ratio"].get("remaining_percent")), 66.7, places=1)

        # 原始白名单字段保留，余额与额度分列
        self.assertEqual(five_hour.get("window"), "5h")
        self.assertEqual(five_hour.get("limit"), 100)
        self.assertIn("items", result.get("balance") or {})
        self.assertIn("pools", result.get("quota") or {})
        self.assertEqual((result.get("balance") or {}).get("items", [{}])[0].get("currency"), "CNY")

        # A2UI：余额项与套餐额度窗口两张表分开，窗口文案/百分比/状态/重置时间与「—」不补 0
        blocks, diagnostics = chat_a2ui.blocks_for_tool("query_provider_balance", result, "t")
        self.assertEqual(diagnostics, [])
        tables = [block for block in blocks if block.get("component") == "Table"]
        quota_table = next(
            (table for table in tables if "窗口" in (table.get("columns") or [])),
            None,
        )
        self.assertIsNotNone(quota_table, blocks)
        self.assertTrue(any("套餐额度" in str(quota_table.get("title") or "") for _ in [0]))
        quota_json = _table_text(quota_table)
        for phrase in ("月总额度", "月编程额度", "已用尽", "偏高", "未知", "重置时间未知", _ts(minutes=1200), "33.3%"):
            self.assertIn(phrase, quota_json)
        month_code_row = next((row for row in quota_table.get("rows") or [] if "月编程额度" in " ".join(map(str, row))), None)
        self.assertIsNotNone(month_code_row, quota_table.get("rows"))
        month_code_cells = " ".join(str(cell) for cell in month_code_row)
        self.assertIn("—", month_code_cells)
        self.assertNotIn("0%", month_code_cells)
        balance_table = next((table for table in tables if "币种" in (table.get("columns") or [])), None)
        self.assertIsNotNone(balance_table, blocks)
        self.assertNotIn("月编程额度", _table_text(balance_table))
        self.assertIn("CNY", _table_text(balance_table))

        # 哨兵零泄露：响应与界面不含密钥、上游地址或原始响应
        for sentinel in (SECRET_SENTINEL, URL_SENTINEL, RAW_SENTINEL):
            self.assertNotIn(sentinel, json.dumps(result, ensure_ascii=False))
            self.assertNotIn(sentinel, _blocks_json(blocks))

    def test_ac2_query_tool_minimax_windows_experimental_and_refresh_flag(self) -> None:
        template = _template("minimax-coding")
        balance = template["balance"]
        self.assertEqual(balance.get("status"), "supported")
        self.assertEqual(balance.get("adapter"), "minimax_coding_quota")
        self.assertIs(balance.get("experimental"), True)
        kimi_balance = _template("kimi-coding")["balance"]
        self.assertEqual(kimi_balance.get("status"), "supported")
        self.assertEqual(kimi_balance.get("adapter"), "kimi_coding_quota")
        self.assertIs(kimi_balance.get("experimental"), True)

        envelope = _ok_envelope(
            MINIMAX_WINDOW_FIXTURE,
            provider_id="minimax-sub",
            preset_id="minimax-coding",
        )
        result, service = self._dispatch_query({"provider_id": "minimax-sub", "refresh": True}, envelope)
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(_refresh_arg(service.call_args), "refresh=true 应透传给服务强制刷新")
        self.assertEqual(result.get("support_label"), SUPPORT_LABEL_EXPERIMENTAL)
        self.assertIs(result.get("experimental"), True)

        by_id = {str(item.get("id")): item for item in result.get("quota_windows") or [] if isinstance(item, dict)}
        self.assertEqual(
            {key: by_id[key].get("window_label") for key in ("mm-5h", "mm-week")},
            {"mm-5h": "5h", "mm-week": "周"},
        )
        self.assertEqual(by_id["mm-5h"].get("state_text"), "正常")
        self.assertEqual(by_id["mm-week"].get("state_text"), "正常")
        self.assertAlmostEqual(_pct(by_id["mm-week"].get("used_percent")), 60.0, places=1)
        self.assertAlmostEqual(_pct(by_id["mm-week"].get("remaining_percent")), 40.0, places=1)
        self.assertEqual(by_id["mm-week"].get("window"), "week")
        self.assertEqual(by_id["mm-week"].get("limit"), 100)

        blocks, diagnostics = chat_a2ui.blocks_for_tool("query_provider_balance", result, "m")
        self.assertEqual(diagnostics, [])
        joined = _blocks_json(blocks)
        for phrase in ("5h", "周", "60%", "40%", _ts(minutes=600), "实验性"):
            self.assertIn(phrase, joined)

    def test_ac2_query_tool_unsupported_reasons_no_fake_zero(self) -> None:
        cases = [
            ("no_active_plan", "当前没有有效套餐"),
            ("no_adapter", "这个模板没有声明余额能力"),
            ("unknown_preset", "接入方模板不存在"),
            ("presets_unavailable", "暂时读不到网关模板目录"),
        ]
        for reason, expected_text in cases:
            with self.subTest(reason=reason):
                envelope = _unsupported_envelope(reason)
                result, _service = self._dispatch_query({"provider_id": "kimi-sub"}, envelope)
                self.assertTrue(result.get("ok"), (reason, result))
                self.assertEqual(result.get("status"), "unsupported", reason)
                self.assertEqual(result.get("unsupported_reason"), reason)
                self.assertEqual(result.get("reason_text"), expected_text)
                self.assertEqual(result.get("unsupported_reason_text"), expected_text)
                self.assertFalse(result.get("history_recorded"), reason)
                self.assertFalse((result.get("balance") or {}).get("items"), reason)
                self.assertFalse((result.get("quota") or {}).get("pools"), reason)
                self.assertFalse(result.get("quota_windows"), reason)

                blocks, diagnostics = chat_a2ui.blocks_for_tool("query_provider_balance", result, "u")
                self.assertEqual(diagnostics, [])
                joined = _blocks_json(blocks)
                self.assertIn(expected_text, joined, reason)
                for fake_zero in ("0%", "0.0%"):
                    self.assertNotIn(fake_zero, joined, reason)
                for sentinel in (SECRET_SENTINEL, URL_SENTINEL, RAW_SENTINEL):
                    self.assertNotIn(sentinel, json.dumps(result, ensure_ascii=False))
                    self.assertNotIn(sentinel, joined)

    def test_ac2_query_tool_parse_failed_and_empty_quota_pool(self) -> None:
        failure = {
            "ok": False,
            "provider_id": "kimi-sub",
            "provider_name": "KIMI-SUB",
            "enabled": True,
            "error": "balance_parse_failed",
            "status": 502,
            "history_recorded": True,
        }
        result, _service = self._dispatch_query({"provider_id": "kimi-sub"}, failure, 502)
        self.assertIs(result.get("ok"), False)
        self.assertEqual(result.get("code"), "balance_parse_failed")
        self.assertEqual(result.get("upstream_status"), 502)
        self.assertIs(result.get("history_recorded"), True)
        display = str(result.get("error_text") or result.get("error") or "")
        self.assertIn("上游余额响应解析失败", display)
        blocks, diagnostics = chat_a2ui.blocks_for_tool("query_provider_balance", result, "f")
        self.assertEqual(diagnostics, [])
        joined = _blocks_json(blocks)
        self.assertIn("上游余额响应解析失败", joined)
        self.assertNotIn("0%", joined)

        empty = _ok_envelope([], balances=[])
        result_empty, _service = self._dispatch_query({"provider_id": "kimi-sub"}, empty)
        self.assertTrue(result_empty.get("ok"), result_empty)
        self.assertEqual(result_empty.get("quota_windows"), [])
        blocks_empty, diagnostics_empty = chat_a2ui.blocks_for_tool("query_provider_balance", result_empty, "e")
        self.assertEqual(diagnostics_empty, [])
        joined_empty = _blocks_json(blocks_empty)
        self.assertIn("无套餐额度", joined_empty)
        self.assertNotIn("0%", joined_empty)


class Ac2QuerySnapshotIntegrationTests(unittest.TestCase):
    """AC-2：刷新后 fetched_at 更新且 cached=false，页面最新摘要、历史与对话读到同一快照。"""

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, enabled INTEGER, type TEXT);
            INSERT INTO providers VALUES ('kimi-sub','Kimi 订阅',1,'kimi-coding');
            INSERT INTO providers VALUES ('minimax-sub','MiniMax 订阅',1,'minimax-coding');
            """
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.admin)
        for statement in BALANCE_HISTORY_SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.commit()
        conn.close()
        self.gateway_calls: list[bool] = []
        self.gateway_bodies: list[tuple[dict, int | None]] = []

        def fake_gateway(provider_id, **kwargs):
            self.gateway_calls.append(bool(kwargs.get("refresh", False)))
            return self.gateway_bodies.pop(0)

        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://gateway.test"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "tok-193"),
            mock.patch.object(provider_balance, "load_gateway_presets", side_effect=lambda **kwargs: _presets_with_plain()),
            mock.patch.object(provider_balance, "_gateway_call", side_effect=fake_gateway),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _snapshot_rows(self) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute("SELECT * FROM provider_balance_snapshots ORDER BY fetched_at").fetchall()
        finally:
            conn.close()

    def _body(self, pools: list[dict], *, fetched_at: str, cached: bool) -> dict:
        return {
            "ok": True,
            "status": "ok",
            "adapter": "kimi_coding_quota",
            "parser_version": 1,
            "experimental": True,
            "fetched_at": fetched_at,
            "cached": cached,
            "balance": {
                "items": [
                    {"type": "wallet", "currency": "CNY", "remaining": "12.34", "total": "20.00", "used": "7.66", "unlimited": False}
                ]
            },
            "quota": {"pools": pools},
            "secret": SECRET_SENTINEL,
            "upstream_url": URL_SENTINEL,
            "raw": RAW_SENTINEL,
        }

    def test_ac2_refresh_updates_fetched_at_cached_false_and_same_snapshot_everywhere(self) -> None:
        t1 = _ts(minutes=-6)
        t2 = _ts(minutes=-1)
        first_pools = [
            {"id": "window-5h", "window": "5h", "unit": "%", "limit": 100, "used": 30, "remaining": 70, "reset_at": _ts(minutes=300), "unlimited": False, "state": "ok"},
            {"id": "window-week", "window": "week", "unit": "%", "limit": 100, "used": 30, "remaining": 70, "reset_at": _ts(minutes=600), "unlimited": False, "state": "ok"},
        ]
        refreshed_pools = [
            {"id": "window-5h", "window": "5h", "unit": "%", "limit": 100, "used": 45, "remaining": 55, "reset_at": _ts(minutes=300), "unlimited": False, "state": "ok"},
            {"id": "window-week", "window": "week", "unit": "%", "limit": 100, "used": 55, "remaining": 45, "reset_at": _ts(minutes=600), "unlimited": False, "state": "ok"},
        ]
        self.gateway_bodies = [
            (self._body(first_pools, fetched_at=t1, cached=True), None),
            (self._body(refreshed_pools, fetched_at=t2, cached=False), None),
        ]

        cached_result = chat_tools.dispatch("query_provider_balance", {"provider_id": "kimi-sub"})
        self.assertTrue(cached_result.get("ok"), cached_result)
        self.assertIs(cached_result.get("cached"), True)
        self.assertEqual(cached_result.get("fetched_at"), t1)
        self.assertIs(cached_result.get("history_recorded"), False)
        self.assertEqual(self.gateway_calls, [False])
        self.assertEqual(self._snapshot_rows(), [], "缓存命中不写快照")

        refreshed = chat_tools.dispatch("query_provider_balance", {"provider_id": "kimi-sub", "refresh": True})
        self.assertTrue(refreshed.get("ok"), refreshed)
        self.assertEqual(refreshed.get("fetched_at"), t2)
        self.assertIs(refreshed.get("cached"), False)
        self.assertIs(refreshed.get("history_recorded"), True)
        self.assertEqual(self.gateway_calls, [False, True])
        refreshed_by_id = {item.get("id"): item for item in refreshed.get("quota_windows") or []}
        self.assertAlmostEqual(_pct(refreshed_by_id["window-5h"].get("used_percent")), 45.0, places=1)

        rows = self._snapshot_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["fetched_at"], t2)
        self.assertEqual(rows[0]["cached"], 0)
        payload_json = rows[0]["payload_json"]
        self.assertIn('"used":45', payload_json.replace(" ", ""))
        for sentinel in (SECRET_SENTINEL, URL_SENTINEL, RAW_SENTINEL):
            self.assertNotIn(sentinel, payload_json)

        # 页面最新摘要（latest_balances 同一函数）与历史（query_history）读到同一条快照
        status, latest = provider_balance.latest_balances(
            "kimi-sub",
            registry_db=str(self.registry),
            admin_db=str(self.admin),
            gateway_base_url="http://gateway.test",
            admin_token="tok-193",
        )
        self.assertEqual(status, 200, latest)
        row = latest["providers"][0]
        self.assertEqual(row["latest"]["fetched_at"], t2)
        pool = next(item for item in row["latest"]["quota"]["pools"] if item["id"] == "window-5h")
        self.assertEqual(pool["used"], 45)

        history = balance_history.query_history(self.admin, "kimi-sub", "7d", 10)
        self.assertTrue(history.get("snapshots"), history)
        self.assertEqual(history["snapshots"][0]["fetched_at"], t2)
        history_pool = next(
            item for item in history["snapshots"][0]["quota"]["pools"] if item["id"] == "window-5h"
        )
        self.assertEqual(history_pool["used"], 45)
        self.assertEqual(history["snapshots"][0]["fetched_at"], refreshed.get("fetched_at"))

        # A2UI 也不泄露哨兵
        blocks, _diagnostics = chat_a2ui.blocks_for_tool("query_provider_balance", refreshed, "s")
        for sentinel in (SECRET_SENTINEL, URL_SENTINEL, RAW_SENTINEL):
            self.assertNotIn(sentinel, json.dumps(refreshed, ensure_ascii=False))
            self.assertNotIn(sentinel, _blocks_json(blocks))


class Ac2ListProviderBalancesTests(unittest.TestCase):
    """AC-2：list_provider_balances 自动刷新、refresh 摘要与 #182/#187 叠加字段。"""

    def _fixture(self) -> tuple[list[dict], list[dict], dict]:
        now = _now().replace(microsecond=0)
        stale_at = _iso(now - timedelta(minutes=6))
        fresh_at = _iso(now - timedelta(minutes=1))
        refreshed_at = _iso(now)
        earlier_ok = _iso(now - timedelta(minutes=30))
        kimi_pools = KIMI_WINDOW_FIXTURE
        minimax_pools = MINIMAX_WINDOW_FIXTURE
        kimi_balance = [{"type": "wallet", "currency": "CNY", "remaining": "0.00", "total": "20.00", "used": "20.00", "unlimited": False}]
        minimax_balance = [{"type": "wallet", "currency": "CNY", "remaining": "12.00", "total": "20.00", "used": "8.00", "unlimited": False}]
        first_rows = [
            _latest_row("error-sub", preset_id="deepseek", support="supported", fetched_at=fresh_at, status="error", error_code="balance_timeout", last_success_at=earlier_ok),
            _latest_row("kimi-sub", preset_id="kimi-coding", support="experimental", fetched_at=stale_at, balance=kimi_balance, pools=kimi_pools),
            _latest_row("minimax-sub", preset_id="minimax-coding", support="experimental", fetched_at=fresh_at, balance=minimax_balance, pools=minimax_pools),
            _latest_row("never-sub", preset_id="deepseek", support="supported", fetched_at=None),
            _latest_row("unsupported-sub", preset_id="plain-no-balance", support="unsupported", unsupported_reason="no_adapter", fetched_at=None),
        ]
        refreshed_rows = [
            _latest_row("error-sub", preset_id="deepseek", support="supported", fetched_at=fresh_at, status="error", error_code="balance_timeout", last_success_at=earlier_ok),
            _latest_row("kimi-sub", preset_id="kimi-coding", support="experimental", fetched_at=refreshed_at, balance=kimi_balance, pools=kimi_pools),
            _latest_row("minimax-sub", preset_id="minimax-coding", support="experimental", fetched_at=fresh_at, balance=minimax_balance, pools=minimax_pools),
            _latest_row("never-sub", preset_id="deepseek", support="supported", fetched_at=refreshed_at, balance=[{"type": "wallet", "currency": "CNY", "remaining": "5.00", "total": "20.00", "used": "15.00", "unlimited": False}]),
            _latest_row("unsupported-sub", preset_id="plain-no-balance", support="unsupported", unsupported_reason="no_adapter", fetched_at=None),
        ]
        return first_rows, refreshed_rows, {"stale_at": stale_at, "refreshed_kimi_at": refreshed_at, "fresh_at": fresh_at}

    def test_ac2_list_tool_kimi_minimax_auto_refresh_summary_and_enriched_fields(self) -> None:
        first_rows, refreshed_rows, stamps = self._fixture()
        now = _now()
        first = _latest_payload(first_rows, sampled_at=_iso(now))
        second = _latest_payload(refreshed_rows, sampled_at=_iso(now + timedelta(seconds=1)))
        calls: list[tuple[list[str], bool]] = []

        def fake_query(provider_ids=None, refresh=False, **kwargs):
            ids = provider_ids if provider_ids is not None else kwargs.get("provider_ids")
            calls.append((list(ids or []), bool(refresh)))
            return _query_ok(ids)

        with mock.patch.object(provider_balance, "latest_balances", side_effect=[(200, first), (200, second)]) as latest, \
                mock.patch.object(provider_balance, "query_balances", side_effect=fake_query):
            result = chat_tools.dispatch("list_provider_balances", {})

        self.assertTrue(result.get("ok"), result)
        self.assertEqual(latest.call_count, 2)
        self.assertEqual(calls, [(["kimi-sub", "never-sub"], False)], "仅缺失或超过 5 分钟的支持类刷新一次，且 refresh=false")
        refresh = result.get("refresh")
        self.assertIsInstance(refresh, dict, result)
        self.assertIs(refresh.get("attempted"), True)
        self.assertEqual(refresh.get("stale_provider_ids"), ["kimi-sub", "never-sub"])
        self.assertIs(refresh.get("ok"), True)
        self.assertFalse(refresh.get("error"))

        rows = {row["provider_id"]: row for row in result.get("providers") or []}
        self.assertEqual(set(rows), {"error-sub", "kimi-sub", "minimax-sub", "never-sub", "unsupported-sub"})
        kimi = rows["kimi-sub"]
        self.assertEqual(kimi.get("fetched_at"), stamps["refreshed_kimi_at"])
        self.assertEqual(kimi.get("support_label"), SUPPORT_LABEL_EXPERIMENTAL)
        self.assertEqual(kimi.get("summary_kind"), "ok")
        self.assertEqual(kimi.get("status_text"), "已查询")
        self.assertIn("上游余额：", str(kimi.get("summary_text") or ""))
        self.assertEqual(set(_reason_list(kimi.get("attentions"))), {"zero_balance", "quota_high"})
        kimi_windows = {str(item.get("id")): item for item in kimi.get("quota_windows") or []}
        self.assertEqual(
            {key: kimi_windows[key].get("window_label") for key in ("window-5h", "window-week", "window-month-total", "window-month-code")},
            {"window-5h": "5h", "window-week": "周", "window-month-total": "月总额度", "window-month-code": "月编程额度"},
        )
        self.assertEqual(kimi_windows["window-week"].get("state_text"), "偏高")
        self.assertEqual(kimi_windows["window-month-code"].get("reset_text"), "重置时间未知")

        minimax = rows["minimax-sub"]
        self.assertEqual(minimax.get("fetched_at"), stamps["fresh_at"])
        self.assertEqual(minimax.get("support_label"), SUPPORT_LABEL_EXPERIMENTAL)
        self.assertEqual(minimax.get("summary_kind"), "ok")
        self.assertEqual(_reason_list(minimax.get("attentions")), [])
        minimax_windows = {str(item.get("id")): item for item in minimax.get("quota_windows") or []}
        self.assertEqual(
            {key: minimax_windows[key].get("window_label") for key in ("mm-5h", "mm-week")},
            {"mm-5h": "5h", "mm-week": "周"},
        )

        unsupported = rows["unsupported-sub"]
        self.assertEqual(unsupported.get("support_label"), "不支持")
        self.assertEqual(unsupported.get("summary_kind"), "unsupported")
        self.assertEqual(unsupported.get("status_text"), "不支持")
        self.assertEqual(unsupported.get("unsupported_reason_text"), "这个模板没有声明余额能力")
        self.assertIn("不支持余额查询：这个模板没有声明余额能力", str(unsupported.get("summary_text") or ""))

        error_row = rows["error-sub"]
        self.assertEqual(error_row.get("summary_kind"), "error")
        self.assertEqual(error_row.get("status_text"), "查询失败")
        self.assertEqual(error_row.get("error_text"), "上游余额接口超时")
        self.assertIn("最近查询失败：上游余额接口超时", str(error_row.get("summary_text") or ""))
        self.assertEqual(_reason_list(error_row.get("attentions")), ["error"])

        never_row = rows["never-sub"]
        self.assertEqual(never_row.get("summary_kind"), "ok")
        self.assertEqual(never_row.get("status_text"), "已查询")
        self.assertEqual(never_row.get("fetched_at"), stamps["refreshed_kimi_at"])

        overview = result.get("overview")
        self.assertIsInstance(overview, dict, result)
        counts = overview.get("counts") or {}
        self.assertEqual(
            {key: counts.get(key) for key in ("total", "queried", "zero_balance", "quota_high", "failed", "unsupported", "never")},
            {"total": 5, "queried": 4, "zero_balance": 1, "quota_high": 1, "failed": 1, "unsupported": 1, "never": 0},
        )
        self.assertEqual(
            overview.get("counts_text"),
            "已查询 4 · 余额不足 1 · 额度 ≥80% 1 · 失败 1",
        )
        attention = overview.get("attention") or []
        self.assertEqual(_reason_list(attention), ["error", "zero_balance", "quota_high"])
        self.assertEqual(overview.get("attention_total"), 3)
        self.assertIs(overview.get("no_attention"), False)
        self.assertIs(overview.get("no_queries"), False)

        # A2UI：列不变，标题附刷新结果，概览/需关注与富化列、原因文案、本地口径说明
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_provider_balances", result, "l")
        self.assertEqual(diagnostics, [])
        tables = [block for block in blocks if block.get("component") == "Table"]
        main_table = next((table for table in tables if list(table.get("columns") or []) == BALANCE_COLUMNS), None)
        self.assertIsNotNone(main_table, [table.get("columns") for table in tables])
        self.assertIn("刷新", str(main_table.get("title") or ""))
        self.assertIn("需关注", _blocks_json(blocks))
        joined = _blocks_json(blocks)
        self.assertIn("已查询 4", joined)
        self.assertIn("不是网关本地配额", joined)

        table_rows = main_table.get("rows") or []
        kimi_row = next(row for row in table_rows if "KIMI-SUB" in str(row[0]))
        self.assertIn("实验性支持", kimi_row[1])
        self.assertIn("已查询", kimi_row[2])
        quota_cell = str(kimi_row[4])
        for phrase in ("5h", "周", "月总额度", "月编程额度", "80%", "偏高", "—", "未知", "重置时间未知", _ts(minutes=1200)):
            self.assertIn(phrase, quota_cell)
        self.assertNotIn("0%", quota_cell.split("月编程额度")[-1] if "月编程额度" in quota_cell else "")
        unsupported_row = next(row for row in table_rows if "UNSUPPORTED-SUB" in str(row[0]))
        self.assertIn("这个模板没有声明余额能力", " ".join(map(str, unsupported_row)))
        error_table_row = next(row for row in table_rows if "ERROR-SUB" in str(row[0]))
        self.assertIn("上游余额接口超时", " ".join(map(str, error_table_row)))

        for sentinel in (SECRET_SENTINEL, URL_SENTINEL, RAW_SENTINEL):
            self.assertNotIn(sentinel, json.dumps(result, ensure_ascii=False))
            self.assertNotIn(sentinel, joined)

    def test_ac2_list_tool_fresh_and_unsupported_do_not_request_upstream(self) -> None:
        now = _now()
        fresh_at = _iso(now - timedelta(minutes=1))
        rows = [
            _latest_row("kimi-sub", preset_id="kimi-coding", support="experimental", fetched_at=fresh_at, pools=KIMI_WINDOW_FIXTURE),
            _latest_row("minimax-sub", preset_id="minimax-coding", support="experimental", fetched_at=fresh_at, pools=MINIMAX_WINDOW_FIXTURE),
            _latest_row("unsupported-sub", preset_id="plain-no-balance", support="unsupported", unsupported_reason="no_adapter", fetched_at=None),
            _latest_row("unknown-sub", preset_id="ghost", support="unknown", fetched_at=None),
        ]
        payload = _latest_payload(rows)
        with mock.patch.object(provider_balance, "latest_balances", return_value=(200, payload)) as latest, \
                mock.patch.object(provider_balance, "query_balances", side_effect=AssertionError("不应调用上游")) as query:
            result = chat_tools.dispatch("list_provider_balances", {})
        self.assertTrue(result.get("ok"), result)
        latest.assert_called_once()
        query.assert_not_called()
        refresh = result.get("refresh") or {}
        self.assertIs(refresh.get("attempted"), False)
        self.assertEqual(refresh.get("stale_provider_ids"), [])
        rows = {row["provider_id"]: row for row in result.get("providers") or []}
        self.assertEqual(rows["kimi-sub"].get("support_label"), SUPPORT_LABEL_EXPERIMENTAL)
        self.assertEqual(rows["unsupported-sub"].get("unsupported_reason_text"), "这个模板没有声明余额能力")
        self.assertEqual(rows["unknown-sub"].get("support_label"), "能力未知")
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_provider_balances", result, "f")
        self.assertEqual(diagnostics, [])
        joined = _blocks_json(blocks)
        self.assertIn("月总额度", joined)
        self.assertIn("这个模板没有声明余额能力", joined)

    def test_ac2_list_tool_refresh_failure_keeps_first_snapshot_and_reports_error(self) -> None:
        now = _now()
        stale_at = _iso(now - timedelta(minutes=6))
        rows = [
            _latest_row("kimi-sub", preset_id="kimi-coding", support="experimental", fetched_at=stale_at, pools=KIMI_WINDOW_FIXTURE),
        ]
        payload = _latest_payload(rows)
        with mock.patch.object(provider_balance, "latest_balances", return_value=(200, payload)) as latest, \
                mock.patch.object(
                    provider_balance,
                    "query_balances",
                    return_value=(502, {"ok": False, "error": "balance_timeout"}),
                ) as query:
            result = chat_tools.dispatch("list_provider_balances", {})
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(latest.call_count, 1, "刷新失败不重读不覆盖")
        self.assertEqual(query.call_count, 1)
        refresh = result.get("refresh") or {}
        self.assertIs(refresh.get("attempted"), True)
        self.assertEqual(refresh.get("stale_provider_ids"), ["kimi-sub"])
        self.assertIs(refresh.get("ok"), False)
        self.assertIn("上游余额接口超时", str(refresh.get("error") or ""))
        row = result["providers"][0]
        self.assertEqual(row.get("fetched_at"), stale_at)
        self.assertTrue(row.get("quota_windows"), "刷新失败保留首读快照")
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_provider_balances", result, "r")
        self.assertEqual(diagnostics, [])
        joined = _blocks_json(blocks)
        self.assertIn("刷新", joined)
        self.assertTrue("失败" in joined or "超时" in joined)
        self.assertIn("月总额度", joined)
        # #187 已合入契约：summary_text/counts_text 含 30%/80%/100% 等合法子串「0%」，不能对整份结果笼统断言不含「0%」；
        # 仍严格校验缺失额度窗口不补 0：月编程额度窗口 used/remaining 为 None，文案与摘要该窗口段为「—」且不含 0%。
        windows = {str(item.get("id")): item for item in row.get("quota_windows") or [] if isinstance(item, dict)}
        month_code = windows.get("window-month-code")
        self.assertIsInstance(month_code, dict, "刷新失败仍保留含月编程额度的首读快照窗口")
        for key in ("used_percent", "remaining_percent"):
            self.assertIsNone(_pct(month_code.get(key)), (key, month_code.get(key), "缺失额度窗口不得补 0"))
        self.assertEqual(month_code.get("state_text"), "未知")
        self.assertEqual(month_code.get("reset_text"), "重置时间未知")
        summary_text = str(row.get("summary_text") or "")
        self.assertIn("月编程额度", summary_text)
        missing_window_text = summary_text.split("月编程额度", 1)[1]
        self.assertIn("—", missing_window_text, "缺失额度窗口显示占位符而非 0")
        self.assertNotIn("0%", missing_window_text)
        self.assertNotIn("0.0%", missing_window_text)

    def test_ac2_list_tool_no_permission_rejected_before_snapshot_read(self) -> None:
        action = perm.READ_TOOL_ACTIONS.get("list_provider_balances")
        self.assertEqual(action, "provider_balance.read")
        roles = list(perm.MATRIX_ZH[action].keys())
        allowed_roles = [
            role for role in roles
            if perm.evaluate(role, action).allowed and perm.evaluate(role, "chat.use").allowed
        ]
        denied_roles = [role for role in roles if role not in allowed_roles]
        self.assertTrue(denied_roles)
        for role in roles:
            names = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            if role in allowed_roles:
                self.assertIn("list_provider_balances", names, role)
            else:
                self.assertNotIn("list_provider_balances", names, role)
        with mock.patch.object(provider_balance, "latest_balances") as latest:
            for role in denied_roles:
                denied = chat_routes.run_tool("list_provider_balances", {}, role=role)
                self.assertFalse(denied.get("ok"), (role, denied))
                self.assertIn("权限", denied.get("error", ""), (role, denied))
            latest.assert_not_called()


if __name__ == "__main__":
    unittest.main()
