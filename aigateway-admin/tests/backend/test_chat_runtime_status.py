"""议题 #234：ChatUI 用对话查清运行现状（AC-1~AC-3）的只读工具、页面一致与权限测试。

覆盖：
- AC-1：网关状态（正常/待重载/库探测失败/不可达）、运行配置、库结构、已加载选路、
  熔断、备份、统计时区与用量通道健康；对话工具结果与对应页面接口逐项一致且只读。
- AC-2：最近变更（含角色审计裁剪）、密钥状态/到期/零泄露、待重载与未加载端点；
  两处小缺口（changed_categories 透传、密钥条数上限提示）在实现前失败（RED）。
- AC-3：四个内部角色对话工具可见性与权限矩阵/页面一致；外部与机器账号被拒；
  直接越权调用被拒，既有只读工具清单保持不变。
"""

from __future__ import annotations

import hashlib
import json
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
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.system import usage_rebuild

INTERNAL_ROLES = ("platform_admin", "ops", "cost_admin", "internal_readonly")
EXTERNAL_AND_MACHINE_ROLES = ("internal_member", "org_admin", "org_member", "machine")
RUNTIME_TOOLS = (
    "gateway_status",
    "runtime_config",
    "schema_status",
    "routes_for_model",
    "list_endpoints",
    "list_circuits",
    "list_backups",
    "usage_timezone_status",
    "usage_health",
    "list_changes",
    "list_keys",
)
FAR_FUTURE = (datetime.now(timezone.utc) + timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
SOON = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
PAST = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
HASH_SENTINEL_PREFIX = "HASH-SENTINEL-"


def _identity_keys_schema(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT
        );
        CREATE TABLE users (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT,
            display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL
        );
        CREATE TABLE organization_memberships (
            user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL,
            PRIMARY KEY (user_id, organization_id)
        );
        CREATE TABLE teams (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
            team_alias TEXT, description TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE team_memberships (
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL,
            PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
            name TEXT, description TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL,
            kill_switch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT,
            expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT,
            blocked INTEGER NOT NULL DEFAULT 0,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
            is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
        );
        """
    )
    conn.executescript(
        """
        INSERT INTO organizations VALUES ('o1','t1','internal',1,'研发部');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
            VALUES ('u1','t1','internal','alice','Alice',1,'active');
        INSERT INTO organization_memberships VALUES ('u1','o1','org_member',1);
        INSERT INTO teams VALUES ('tm1','t1','o1','团队一','team-one','研发团队',1);
        INSERT INTO team_memberships VALUES ('tm1','u1','user',1);
        INSERT INTO projects VALUES ('p1','t1','tm1','proj-one','项目一','研发项目',1);
        INSERT INTO agents VALUES ('a1','t1','Agent 1',1,0);
        """
    )
    conn.commit()
    conn.close()


class ChatRuntimeStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "registry.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.backup_dir = root / "backups"
        self.backup_dir.mkdir()
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        AuthStore(self.admin).initialize()
        self._seed_registry()
        self._seed_keys()
        self._seed_usage()
        self._seed_backups()
        self.role = "platform_admin"
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "s1",
            "must_change_password": False,
        }
        self.gateway_calls: list[tuple[str, str]] = []
        self.page_gateway_calls: list[tuple[str, str]] = []
        self.gateway_responses = self._default_gateway_responses()
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "BACKUP_DIRS", [self.backup_dir]),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-admin-token"),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        auth_context._AUTH_STORE = None
        auth_context._AUTH_STORE_CHECKED = False
        auth_context._AUTH_STORE_ERROR = False
        auth_context._PERMISSION_STORE = None
        self.tmp.cleanup()

    # ─── 夹具 ────────────────────────────────────────────────────────────

    def _seed_registry(self) -> None:
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE providers (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL,
                enabled INTEGER NOT NULL, type TEXT
            );
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER,
                model_version TEXT, context_window INTEGER, max_output_tokens INTEGER,
                input_modalities TEXT, effort_levels TEXT, effort_default TEXT
            );
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, ts TEXT, actor TEXT, source_ip TEXT, reason TEXT,
                result TEXT, ops_json TEXT, category TEXT, scope TEXT, detail TEXT, changes_json TEXT
            );
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            """
        )
        conn.execute(
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek')"
        )
        conn.executemany(
            "INSERT INTO endpoints VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("e1", "deepseek", "m-alpha", "openai_chat", "alpha-up", "https://up.example/v1",
                 "chat", 20, 1, None, 128000, 8192, None, None, None),
                ("e2", "deepseek", "m-alpha", "anthropic_messages", "alpha-up2", "https://up.example/anthropic",
                 "chat", 10, 1, None, 128000, 8192, None, None, None),
                ("e3", "deepseek", "m-beta", "openai_chat", "beta-up", "https://up.example/v1",
                 "chat", 5, 1, None, 128000, 8192, None, None, None),
            ],
        )
        conn.executemany(
            "INSERT INTO admin_changes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("c-config", "2026-12-18T09:00:00Z", "root", "127.0.0.1", "初始化接入方", "applied",
                 '[{"op":"provider.upsert","id":"deepseek"}]', "config", "deepseek", "配置变更", "[]"),
                ("c-reload", "2026-12-18T10:00:00Z", "root", "127.0.0.1", "手动重载", "applied",
                 "[]", "reload", None, "加载 3 个接入点", "[]"),
                ("c-price", "2026-12-18T11:00:00Z", "root", "127.0.0.1", "价格发布", "applied",
                 '[{"op":"price.publish","id":"p1"}]', "price", "deepseek", "价格变更", "[]"),
                ("c-quota", "2026-12-18T12:00:00Z", "root", "127.0.0.1", "配额修改", "applied",
                 '[{"op":"quota.upsert","id":"q1"}]', "quota", "o1", "配额变更", "[]"),
                ("c-key", "2026-12-18T13:00:00Z", "root", "127.0.0.1", "吊销密钥", "applied",
                 '[{"op":"key.revoke","id":"k1"}]', "key", "o1", "密钥变更", "[]"),
                ("c-permission", "2026-12-18T14:00:00Z", "root", "127.0.0.1", "角色调整", "applied",
                 '[{"op":"account.role","id":"a1"}]', "permission", "acc-1", "权限变更", "[]"),
            ],
        )
        conn.execute("INSERT INTO settings VALUES ('usage.day_offset','+08:00')")
        conn.commit()
        conn.close()

    def _seed_keys(self) -> None:
        _identity_keys_schema(self.keys)
        conn = sqlite3.connect(self.keys)
        rows = [
            ("k-active", "HASH-SENTINEL-ACTIVE-111", 1, FAR_FUTURE, "agw-act", "u1", "o1", "tm1", None),
            ("k-soon", "HASH-SENTINEL-SOON-222", 1, SOON, "agw-soo", "u1", "o1", "tm1", None),
            ("k-expired", "HASH-SENTINEL-EXP-333", 1, PAST, "agw-exp", "u1", "o1", None, None),
            ("k-revoked", "HASH-SENTINEL-REV-444", 0, None, "agw-rev", "u1", "o1", None, None),
        ]
        for key_id, key_hash, enabled, expires_at, prefix, user_id, org_id, team_id, agent_id in rows:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, "
                "created_at, user_id, organization_id, team_id, agent_id, is_service_account) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (key_id, "t1", key_hash, enabled, expires_at, prefix, "2026-12-01T00:00:00Z",
                 user_id, org_id, team_id, agent_id, 0),
            )
        conn.execute(
            "UPDATE virtual_keys SET default_project_id = 'p1', default_application_id = 'app1', "
            "default_tool_id = 'tool1' WHERE id = 'k-active'"
        )
        conn.commit()
        conn.close()

    def _seed_usage(self) -> None:
        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE usage_daily (
                day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER,
                calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER,
                cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT,
                PRIMARY KEY(day, org_id, org_kind, project_id, application_id, virtual_key_id, model,
                            provider, endpoint_id, status_code)
            );
            CREATE TABLE usage_events (
                request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, subject_kind TEXT, subject_id TEXT,
                virtual_key_id TEXT, project_id TEXT, application_id TEXT, tool_id TEXT, model TEXT,
                endpoint_id TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER,
                cached_tokens INTEGER, usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER
            );
            INSERT INTO usage_meta VALUES ('day_offset_minutes','0');
            INSERT INTO usage_meta VALUES ('rebuilt_at','2026-12-29T00:00:00Z');
            """
        )
        conn.commit()
        conn.close()

    def _seed_backups(self) -> None:
        bundle = self.backup_dir / "b-20261230-000000"
        bundle.mkdir()
        payload = b"12345"
        (bundle / "registry.sqlite").write_bytes(payload)
        manifest = {
            "format_version": 1,
            "created_at": "2026-12-30T00:00:00Z",
            "stores": [
                {
                    "name": "registry",
                    "file": "registry.sqlite",
                    "bytes": len(payload),
                    "sha256": "a" * 64,
                }
            ],
        }
        (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def _default_gateway_responses(self) -> dict:
        return {
            "/admin/version": {
                "version": "1.2.1",
                "build_commit": "abc123def456",
                "started_at": "2026-12-29T00:00:00Z",
                "uptime_seconds": 3600,
            },
            "/admin/snapshot": {
                "registry_loaded": True,
                "endpoint_count": 2,
                "content_hash": "loaded-hash-1",
                "loaded_at": "2026-12-29T00:00:00Z",
                "db_sampled_at": "2026-12-30T00:00:00Z",
                "db_endpoint_count": 3,
                "db_content_hash": "db-hash-2",
                "in_sync": False,
                "changed_categories": ["endpoints", "routing"],
                "db_error": None,
                "db_error_text": None,
            },
            "/admin/config": {
                "items": [
                    {"name": "DEEPSEEK_API_KEY", "configured": True, "required": True, "secret": True},
                    {"name": "GATEWAY_ADMIN_TOKEN", "configured": False, "required": True, "secret": True},
                    {"name": "USAGE_DAY_OFFSET", "configured": True, "required": False, "secret": False},
                ]
            },
            "/admin/schema": {
                "registry": {"compatible": True, "missing": [], "last_migration_at": "2026-12-01T00:00:00Z"},
                "keys": {"compatible": False, "missing": ["blocked"], "last_migration_at": None},
                "usage": {"compatible": True, "missing": [], "last_migration_at": "2026-12-02T00:00:00Z"},
            },
            "/admin/routes": {
                "loaded_at": "2026-12-29T00:00:00Z",
                "content_hash": "loaded-hash-1",
                "groups": [
                    {
                        "model": "m-alpha",
                        "endpoints": [
                            {"id": "e2", "provider_id": "deepseek", "upstream_model": "alpha-up2",
                             "priority": 10, "native_format": "anthropic_messages"},
                            {"id": "e1", "provider_id": "deepseek", "upstream_model": "alpha-up",
                             "priority": 20, "native_format": "openai_chat"},
                        ],
                    }
                ],
            },
            "/admin/circuits": {
                "circuits": [
                    {"key": "m-alpha|deepseek|e1", "state": "closed", "model_name": "m-alpha",
                     "consecutive_failures": 0, "opened_at": None, "open_until": None,
                     "cooldown_remaining_ms": 0, "last_failure_at": None, "loaded": True},
                    {"key": "m-alpha|deepseek|e2", "state": "open", "model_name": "m-alpha",
                     "consecutive_failures": 5, "opened_at": "2026-12-30T00:00:00Z",
                     "open_until": "2026-12-30T00:01:00Z", "cooldown_remaining_ms": 30000,
                     "last_failure_at": "2026-12-30T00:00:00Z", "loaded": False},
                ],
                "config": {
                    "failure_threshold": 5,
                    "open_cooldown_ms": 60000,
                    "half_open_max_probes": 2,
                    "secret_extra": "SENTINEL-CIRCUIT-CONFIG",
                },
            },
            "/admin/usage-health": {
                "sink": "sqlite",
                "queue": {
                    "capacity": 1024,
                    "queued": 2,
                    "dropped": 3,
                    "dropped_closed": 0,
                    "missing_model": 1,
                    "attribution_discards": 4,
                },
                "write": {"count": 9, "failed": 1, "last_ms": 2, "max_ms": 7},
            },
        }

    def _set_snapshot(self, **overrides) -> None:
        self.gateway_responses["/admin/snapshot"] = {
            **self.gateway_responses["/admin/snapshot"],
            **overrides,
        }

    @contextmanager
    def tool_gateway(self):
        def fake_gateway_json(method: str, path: str):
            self.gateway_calls.append((method, path))
            if path in self.gateway_responses:
                return json.loads(json.dumps(self.gateway_responses[path])), None
            return None, "网关返回 404"

        with mock.patch.object(chat_tools, "_gateway_json", side_effect=fake_gateway_json):
            yield

    @contextmanager
    def page_gateway(self):
        def handler(request: httpx.Request) -> httpx.Response:
            self.page_gateway_calls.append((request.method, request.url.path))
            body = self.gateway_responses.get(request.url.path)
            if body is None:
                return httpx.Response(404, json={"error": "not_found"})
            return httpx.Response(200, json=body)

        with mock.patch.object(
            main,
            "_gateway_client",
            side_effect=lambda timeout=5.0: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ):
            yield

    def _db_fingerprints(self) -> dict:
        return {
            name: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            for name, path in (
                ("admin", self.admin),
                ("registry", self.registry),
                ("keys", self.keys),
                ("usage", self.usage),
            )
        }

    @staticmethod
    def _page_ops(ops) -> list:
        out = []
        for item in ops or []:
            out.append(item.get("op") if isinstance(item, dict) else item)
        return out[:10]

    # ─── AC-1：网关运行状态、快照、配置健康 ─────────────────────────────

    async def test_ac1_gateway_status_and_pages_reflect_normal_and_pending_states(self) -> None:
        with self.tool_gateway(), self.page_gateway():
            version_body = self.gateway_responses["/admin/version"]
            snapshot_body = self.gateway_responses["/admin/snapshot"]

            status = chat_tools.tool_gateway_status({})
            self.assertTrue(status["ok"], status)
            self.assertEqual(status["version"], version_body["version"])
            self.assertEqual(status["build_commit"], version_body["build_commit"])
            self.assertEqual(status["started_at"], version_body["started_at"])
            self.assertEqual(status["uptime_seconds"], version_body["uptime_seconds"])
            snapshot = status["snapshot"]
            self.assertTrue(snapshot["available"])
            self.assertFalse(snapshot["in_sync"])
            self.assertTrue(snapshot["needs_reload"])
            self.assertEqual(snapshot["loaded"]["endpoints"], 2)
            self.assertEqual(snapshot["loaded"]["content_hash"], "loaded-hash-1")
            self.assertEqual(snapshot["loaded"]["loaded_at"], snapshot_body["loaded_at"])
            self.assertEqual(snapshot["database"]["endpoints"], 3)
            self.assertEqual(snapshot["database"]["content_hash"], "db-hash-2")
            self.assertEqual(snapshot["database"]["sampled_at"], snapshot_body["db_sampled_at"])
            self.assertIsNone(snapshot["database_error"])

            page_version = await self.client.get("/api/gateway/version")
            self.assertEqual(page_version.status_code, 200, page_version.text)
            for key in ("version", "build_commit", "started_at", "uptime_seconds"):
                self.assertEqual(page_version.json()[key], version_body[key])
            page_status = await self.client.get("/api/gateway/status")
            self.assertEqual(page_status.status_code, 200, page_status.text)
            page_body = page_status.json()
            self.assertEqual(page_body["in_sync"], snapshot["in_sync"])
            self.assertEqual(page_body["endpoint_count"], snapshot["loaded"]["endpoints"])
            self.assertEqual(page_body["content_hash"], snapshot["loaded"]["content_hash"])
            self.assertEqual(page_body["loaded_at"], snapshot["loaded"]["loaded_at"])
            self.assertEqual(page_body["db_endpoint_count"], snapshot["database"]["endpoints"])
            self.assertEqual(page_body["db_content_hash"], snapshot["database"]["content_hash"])
            self.assertEqual(page_body["db_error"], snapshot["database_error"])

        # 已同步：不再显示待重载
        self._set_snapshot(in_sync=True, content_hash="same-hash", db_content_hash="same-hash",
                           db_endpoint_count=2, changed_categories=[])
        with self.tool_gateway(), self.page_gateway():
            synced = chat_tools.tool_gateway_status({})
            self.assertTrue(synced["ok"], synced)
            self.assertTrue(synced["snapshot"]["in_sync"])
            self.assertFalse(synced["snapshot"]["needs_reload"])
            page_synced = await self.client.get("/api/gateway/status")
            self.assertEqual(page_synced.status_code, 200, page_synced.text)
            self.assertTrue(page_synced.json()["in_sync"])

        # 库探测失败：如实上报 db_error，不伪装成同步
        self._set_snapshot(
            in_sync=False,
            db_endpoint_count=None,
            db_content_hash=None,
            db_error="registry_read_failed",
            db_error_text="登记库读不了",
            changed_categories=[],
        )
        with self.tool_gateway(), self.page_gateway():
            failed = chat_tools.tool_gateway_status({})
            self.assertTrue(failed["ok"], failed)
            self.assertTrue(failed["snapshot"]["needs_reload"])
            self.assertEqual(failed["snapshot"]["database_error"], "registry_read_failed")
            self.assertIsNone(failed["snapshot"]["database"]["endpoints"])
            page_failed = await self.client.get("/api/gateway/status")
            self.assertEqual(page_failed.status_code, 200, page_failed.text)
            self.assertEqual(page_failed.json()["db_error"], "registry_read_failed")
            self.assertFalse(page_failed.json()["in_sync"])

    async def test_ac1_snapshot_changed_categories_exposed_for_pending_reason(self) -> None:
        with self.tool_gateway():
            pending = chat_tools.tool_gateway_status({})
            self.assertTrue(pending["ok"], pending)
            self.assertFalse(pending["snapshot"]["in_sync"])
            self.assertTrue(pending["snapshot"]["needs_reload"])
            self.assertEqual(
                pending["snapshot"].get("changed_categories"),
                ["endpoints", "routing"],
                "待重载时对话工具结果应透传网关 changed_categories 作为分类原因",
            )

        self._set_snapshot(in_sync=True, content_hash="same-hash", db_content_hash="same-hash",
                           changed_categories=[])
        with self.tool_gateway():
            synced = chat_tools.tool_gateway_status({})
            self.assertEqual(synced["snapshot"].get("changed_categories"), [])

        self._set_snapshot(
            in_sync=False,
            db_endpoint_count=None,
            db_content_hash=None,
            db_error="registry_read_failed",
            changed_categories=[],
        )
        with self.tool_gateway():
            db_failed = chat_tools.tool_gateway_status({})
            self.assertEqual(db_failed["snapshot"].get("changed_categories"), [])
            self.assertEqual(db_failed["snapshot"]["database_error"], "registry_read_failed")

    async def test_ac1_runtime_config_schema_routes_circuits_backups_and_health_match_pages(self) -> None:
        with self.tool_gateway(), self.page_gateway():
            # 运行配置：缺必填项可见；只报名字与已配置/未配置
            runtime = chat_tools.tool_runtime_config({})
            self.assertTrue(runtime["ok"], runtime)
            self.assertEqual(runtime["missing_required"], ["GATEWAY_ADMIN_TOKEN"])
            self.assertEqual(
                {item["name"] for item in runtime["items"]},
                {"DEEPSEEK_API_KEY", "GATEWAY_ADMIN_TOKEN", "USAGE_DAY_OFFSET"},
            )
            for item in runtime["items"]:
                self.assertEqual(set(item), {"name", "configured", "required", "secret"})
            page_config = await self.client.get("/api/gateway/config")
            self.assertEqual(page_config.status_code, 200, page_config.text)
            self.assertEqual(runtime["items"], page_config.json()["items"])
            # 网关多带字段也不回显任何值
            self.gateway_responses["/admin/config"] = {
                "items": [{
                    "name": "DEEPSEEK_API_KEY", "configured": True, "required": True, "secret": True,
                    "value": "SENTINEL-CONFIG-VALUE", "raw": "SENTINEL-CONFIG-RAW",
                }]
            }
            redacted = chat_tools.tool_runtime_config({})
            self.assertNotIn("SENTINEL-CONFIG-VALUE", json.dumps(redacted, ensure_ascii=False))
            self.assertNotIn("SENTINEL-CONFIG-RAW", json.dumps(redacted, ensure_ascii=False))
            self.gateway_responses = self._default_gateway_responses()

            # 库结构：与页面接口一致；不齐的库标出缺列
            schema = chat_tools.tool_schema_status({})
            self.assertTrue(schema["ok"], schema)
            page_schema = await self.client.get("/api/gateway/schema")
            self.assertEqual(page_schema.status_code, 200, page_schema.text)
            page_schema_body = page_schema.json()
            by_store = {row["store"]: row for row in schema["stores"]}
            self.assertTrue(by_store["登记库"]["compatible"])
            self.assertFalse(by_store["密钥库"]["compatible"])
            self.assertEqual(by_store["密钥库"]["missing"], ["blocked"])
            self.assertEqual(by_store["登记库"]["missing"], page_schema_body["registry"]["missing"])
            self.assertEqual(by_store["密钥库"]["missing"], page_schema_body["keys"]["missing"])
            self.assertEqual(by_store["用量库"]["last_migration_at"], page_schema_body["usage"]["last_migration_at"])
            schema_blocks, diag = chat_a2ui.blocks_for_tool("schema_status", schema, "p")
            self.assertEqual(diag, [])
            self.assertEqual(schema_blocks[0]["rows"][1][:2], ["密钥库", "不齐"])
            self.assertIn("blocked", schema_blocks[0]["rows"][1][3])

            # 已加载选路：与页面一致；未加载模型明确报错
            routes = chat_tools.tool_routes_for_model({})
            self.assertTrue(routes["ok"], routes)
            page_routes = await self.client.get("/api/gateway/routes")
            self.assertEqual(page_routes.status_code, 200, page_routes.text)
            page_groups = page_routes.json()["groups"]
            self.assertEqual([g["model"] for g in routes["groups"]], [g["model"] for g in page_groups])
            self.assertEqual(
                [item["id"] for item in routes["groups"][0]["endpoints"]],
                [item["id"] for item in page_groups[0]["endpoints"]],
            )
            self.assertEqual([item["id"] for item in routes["groups"][0]["endpoints"]], ["e2", "e1"])
            route_blocks, diag = chat_a2ui.blocks_for_tool("routes_for_model", routes, "p")
            self.assertEqual(diag, [])
            self.assertEqual(route_blocks[0]["title"], "m-alpha 的尝试顺序")
            self.assertEqual([row[1] for row in route_blocks[0]["rows"]], ["e2", "e1"])
            missing_model = chat_tools.tool_routes_for_model({"model": "no-such-model"})
            self.assertFalse(missing_model["ok"])
            self.assertIn("还没加载", missing_model["error"])

            # 熔断：只读快照与页面一致；裁剪配置字段，不泄露额外配置
            circuits = chat_tools.tool_list_circuits({})
            self.assertTrue(circuits["ok"], circuits)
            page_circuits = await self.client.get("/api/gateway/circuits")
            self.assertEqual(page_circuits.status_code, 200, page_circuits.text)
            self.assertEqual(
                [(c["key"], c["state"], c["consecutive_failures"], c["loaded"]) for c in circuits["circuits"]],
                [(c["key"], c["state"], c["consecutive_failures"], c["loaded"])
                 for c in page_circuits.json()["circuits"]],
            )
            self.assertEqual(
                set(circuits["config"]),
                {"failure_threshold", "open_cooldown_ms", "half_open_max_probes"},
            )
            self.assertNotIn("SENTINEL-CIRCUIT-CONFIG", json.dumps(circuits, ensure_ascii=False))
            circuit_blocks, diag = chat_a2ui.blocks_for_tool("list_circuits", circuits, "p")
            self.assertEqual(diag, [])
            self.assertEqual([row[1] for row in circuit_blocks[0]["rows"]], ["正常", "熔断"])

            # 备份：与页面一致
            backups = chat_tools.tool_list_backups({})
            self.assertTrue(backups["ok"], backups)
            page_backups = await self.client.get("/api/system/backups")
            self.assertEqual(page_backups.status_code, 200, page_backups.text)
            page_bundle = page_backups.json()["bundles"][0]
            tool_bundle = backups["bundles"][0]
            self.assertEqual(tool_bundle["name"], page_bundle["name"])
            self.assertEqual(tool_bundle["created_at"], page_bundle["created_at"])
            self.assertEqual(tool_bundle["total_bytes"], page_bundle["total_bytes"])
            self.assertEqual(tool_bundle["valid"], page_bundle["valid"])
            self.assertEqual(tool_bundle["locations"], len(page_bundle["locations"]))
            self.assertEqual(backups["dirs"][0]["path"], page_backups.json()["dirs"][0]["path"])
            self.assertTrue(backups["dirs"][0]["exists"])
            backup_blocks, diag = chat_a2ui.blocks_for_tool("list_backups", backups, "p")
            self.assertEqual(diag, [])
            self.assertEqual(backup_blocks[0]["rows"][0][3], "通过")

            # 统计时区：与页面一致；待重算可见
            tz = chat_tools.tool_usage_timezone_status({})
            self.assertTrue(tz["ok"], tz)
            page_tz = await self.client.get("/api/system/usage-timezone")
            self.assertEqual(page_tz.status_code, 200, page_tz.text)
            page_tz_body = page_tz.json()
            # #124 起对话工具结果多一个 note 提示字段，页面接口不返回；其余字段逐项与页面一致
            self.assertNotIn("note", page_tz_body)
            self.assertEqual({k: v for k, v in tz.items() if k not in ("ok", "note")}, page_tz_body)
            self.assertEqual(tz["offset_minutes"], 480)
            self.assertEqual(tz["stored_offset_minutes"], 0)
            self.assertTrue(tz["rebuild_required"])
            # 待重建时 note 提示去重试重建（#124 语义）
            self.assertEqual(tz["note"], usage_rebuild.RETRY_HINT)
            tz_blocks, diag = chat_a2ui.blocks_for_tool("usage_timezone_status", tz, "p")
            self.assertEqual(diag, [])
            self.assertEqual(tz_blocks[0]["rows"][0][3], "是")

            # 用量通道健康：与页面一致；丢弃/缺失计数可见
            health = chat_tools.tool_usage_health({})
            self.assertTrue(health["ok"], health)
            page_health = await self.client.get("/api/system/usage-health")
            self.assertEqual(page_health.status_code, 200, page_health.text)
            self.assertEqual(health["gateway"], page_health.json()["gateway"])
            self.assertEqual(health["usage_db"], page_health.json()["usage_db"])
            health_blocks, diag = chat_a2ui.blocks_for_tool("usage_health", health, "p")
            self.assertEqual(diag, [])
            health_text = json.dumps(health_blocks, ensure_ascii=False)
            self.assertIn("丢弃 3", health_text)
            self.assertIn("容量 1024", health_text)

    async def test_ac1_read_tools_are_read_only_and_report_unreachable_states(self) -> None:
        before = self._db_fingerprints()
        with self.tool_gateway(), self.page_gateway():
            results = [
                chat_tools.tool_gateway_status({}),
                chat_tools.tool_runtime_config({}),
                chat_tools.tool_schema_status({}),
                chat_tools.tool_routes_for_model({}),
                chat_tools.tool_list_circuits({}),
                chat_tools.tool_list_backups({}),
                chat_tools.tool_usage_timezone_status({}),
                chat_tools.tool_usage_health({}),
            ]
            self.assertTrue(all(item.get("ok") for item in results), results)
            page_paths = (
                "/api/gateway/version",
                "/api/gateway/status",
                "/api/gateway/config",
                "/api/gateway/schema",
                "/api/gateway/routes",
                "/api/gateway/circuits",
                "/api/system/usage-health",
                "/api/system/usage-timezone",
                "/api/system/backups",
            )
            for path in page_paths:
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200, (path, response.text))
        self.assertTrue(self.gateway_calls)
        self.assertTrue(all(method == "GET" for method, _ in self.gateway_calls), self.gateway_calls)
        self.assertNotIn("/admin/reload", {path for _, path in self.gateway_calls})
        self.assertTrue(all(method == "GET" for method, _ in self.page_gateway_calls), self.page_gateway_calls)
        self.assertEqual(self._db_fingerprints(), before, "只读查询不应修改任何数据库文件")

        # 网关不可达：工具与页面都不伪装成正常
        with mock.patch.object(chat_tools, "_gateway_json", return_value=(None, "网关不可达")):
            down_status = chat_tools.tool_gateway_status({})
            self.assertFalse(down_status["ok"])
            self.assertEqual(down_status["error"], "网关不可达")
            down_routes = chat_tools.tool_routes_for_model({})
            self.assertFalse(down_routes["ok"])
            down_circuits = chat_tools.tool_list_circuits({})
            self.assertFalse(down_circuits["ok"])
            down_health = chat_tools.tool_usage_health({})
            self.assertTrue(down_health["ok"], down_health)
            self.assertFalse(down_health["gateway"]["ok"])
            self.assertEqual(down_health["gateway"]["kind"], "unreachable")

        def boom(timeout=5.0):
            raise httpx.ConnectError("connect failed")

        with mock.patch.object(main, "_gateway_client", side_effect=boom):
            page_down = await self.client.get("/api/gateway/status")
            self.assertEqual(page_down.status_code, 502, page_down.text)
            self.assertEqual(page_down.json()["error"], "gateway_unreachable")
            page_health_down = await self.client.get("/api/system/usage-health")
            self.assertEqual(page_health_down.status_code, 200, page_health_down.text)
            self.assertFalse(page_health_down.json()["gateway"]["ok"])
            self.assertEqual(page_health_down.json()["gateway"]["kind"], "unreachable")

        # 未配置网关管理令牌：工具与页面同样明确报错
        with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""):
            no_token_status = chat_tools.tool_gateway_status({})
            self.assertFalse(no_token_status["ok"])
            self.assertIn("令牌", no_token_status["error"])
            no_token_page = await self.client.get("/api/gateway/status")
            self.assertEqual(no_token_page.status_code, 503, no_token_page.text)
            self.assertEqual(no_token_page.json()["error"], "admin_token_not_configured")

    # ─── AC-2：最近变更、密钥到期、待重载与未加载端点 ──────────────────

    async def test_ac2_changes_and_keys_match_pages_with_role_trimming(self) -> None:
        expected_categories = {
            "platform_admin": {"config", "reload", "key", "price", "quota", "permission"},
            "internal_readonly": {"config", "reload", "key", "price", "quota", "permission"},
            "ops": {"config", "reload"},
            "cost_admin": {"price", "quota"},
        }
        for role in INTERNAL_ROLES:
            self.role = role
            tool_changes = chat_tools.dispatch("list_changes", {"limit": 50}, role=role)
            self.assertTrue(tool_changes["ok"], (role, tool_changes))
            page_changes = await self.client.get("/api/changes?limit=50")
            self.assertEqual(page_changes.status_code, 200, (role, page_changes.text))
            page_rows = page_changes.json()["changes"]
            self.assertEqual(
                [row["change_id"] for row in tool_changes["changes"]],
                [row["change_id"] for row in page_rows],
                role,
            )
            self.assertEqual(
                {row["category"] for row in tool_changes["changes"]},
                expected_categories[role],
                role,
            )
            for tool_row, page_row in zip(tool_changes["changes"], page_rows):
                self.assertEqual(tool_row["category"], page_row["category"], role)
                self.assertEqual(tool_row["result"], page_row["result"], role)
                self.assertEqual(tool_row["actor"], page_row["actor"], role)
                self.assertEqual(tool_row["detail"], page_row["detail"], role)
                self.assertEqual(tool_row["at"], page_row["ts"], role)
                self.assertEqual(tool_row["ops"], self._page_ops(page_row.get("ops")), role)

            tool_keys = chat_routes.run_tool(
                "list_keys", {}, role=role, account_id=self.ctx["account_id"]
            )
            self.assertTrue(tool_keys["ok"], (role, tool_keys))
            page_keys = await self.client.get("/api/keys")
            self.assertEqual(page_keys.status_code, 200, (role, page_keys.text))
            page_keys_body = page_keys.json()
            tool_by_id = {row["id"]: row for row in tool_keys["keys"]}
            page_by_id = {row["id"]: row for row in page_keys_body["keys"]}
            self.assertEqual(set(tool_by_id), set(page_by_id), role)
            self.assertEqual(set(tool_by_id), {"k-active", "k-soon", "k-expired", "k-revoked"})
            for key_id, tool_row in tool_by_id.items():
                page_row = page_by_id[key_id]
                self.assertEqual(tool_row["status"], page_row["status"], (role, key_id))
                self.assertEqual(tool_row["key_prefix"], page_row["key_prefix"], (role, key_id))
                self.assertEqual(tool_row["expires_at"], page_row["expires_at"], (role, key_id))
                for field in ("default_project_id", "default_application_id", "default_tool_id"):
                    self.assertIn(field, tool_row, (role, key_id, field))
                    self.assertEqual(tool_row[field], page_row.get(field), (role, key_id, field))
                self.assertNotIn("key_hash", tool_row, (role, key_id))
                self.assertNotIn("hash", json.dumps(tool_row, ensure_ascii=False).lower(), (role, key_id))
            self.assertEqual(tool_by_id["k-active"]["status"], "active")
            self.assertEqual(tool_by_id["k-active"]["status_text"], "启用中")
            self.assertEqual(tool_by_id["k-active"]["default_project_id"], "p1")
            self.assertEqual(tool_by_id["k-active"]["default_application_id"], "app1")
            self.assertEqual(tool_by_id["k-active"]["default_tool_id"], "tool1")
            self.assertIsNone(tool_by_id["k-soon"]["default_project_id"])
            self.assertEqual(tool_by_id["k-soon"]["status"], "active")
            self.assertEqual(tool_by_id["k-soon"]["expires_at"], SOON)
            self.assertEqual(tool_by_id["k-expired"]["status"], "expired")
            self.assertEqual(tool_by_id["k-expired"]["status_text"], "已过期")
            self.assertEqual(tool_by_id["k-revoked"]["status"], "revoked")
            self.assertEqual(tool_by_id["k-revoked"]["status_text"], "已吊销")

            serialized = json.dumps(tool_keys, ensure_ascii=False)
            self.assertNotIn(HASH_SENTINEL_PREFIX, serialized)
            self.assertNotIn(HASH_SENTINEL_PREFIX, page_keys.text)
            blocks, diag = chat_a2ui.blocks_for_tool("list_keys", tool_keys, "p")
            self.assertEqual(diag, [])
            block_text = json.dumps(blocks, ensure_ascii=False)
            self.assertNotIn(HASH_SENTINEL_PREFIX, block_text)
            headers = blocks[0]["columns"]
            # main #144 表头定位 + #98「默认归属」+ #247（C-1/C-12）新列「创建时间、备注」：
            # 默认归属仍在归属/到期之后，备注为末列。
            self.assertIn("默认归属", headers, "对话密钥表应补「默认归属」列")
            self.assertEqual(headers[-2], "默认归属", "「默认归属」列排在既有归属列之后、备注列之前")
            self.assertEqual(headers[-1], "备注", "「备注」列为末列")
            for marker in ("密钥", "状态", "到期", "创建时间"):
                self.assertIn(marker, headers)
            if "归属类型与对象" in headers:
                self.assertLess(headers.index("归属类型与对象"), headers.index("默认归属"))
            self.assertLess(headers.index("创建时间"), headers.index("到期"), "创建时间在到期之前")
            status_col = headers.index("状态")
            expiry_col = headers.index("到期")
            default_index = headers.index("默认归属")
            # #247：密钥列合并别名后为「前缀…（别名）」/「前缀…」，按省略号前的前缀定位行。
            rows_by_key = {str(row[0]).split("…", 1)[0]: row for row in blocks[0]["rows"]}
            self.assertEqual(rows_by_key["agw-exp"][status_col], "已过期")
            self.assertEqual(rows_by_key["agw-soo"][expiry_col], SOON)
            self.assertEqual(rows_by_key["agw-rev"][status_col], "已吊销")
            self.assertEqual(rows_by_key["agw-act"][default_index], "项目 p1 · 应用 app1 · 工具 tool1")
            self.assertEqual(rows_by_key["agw-soo"][default_index], "—", "无默认归属显示「—」")

    async def test_ac2_list_keys_truncation_hint_present_in_tool_summary_and_result(self) -> None:
        conn = sqlite3.connect(self.keys)
        for index in range(60):
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, "
                "created_at, user_id, organization_id, team_id, is_service_account) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"k-bulk-{index:03d}", "t1", f"HASH-SENTINEL-BULK-{index:03d}", 1, None,
                    f"agw-bulk-{index:03d}", "2026-12-02T00:00:00Z", "u1", "o1", "tm1", 0,
                ),
            )
        conn.commit()
        conn.close()

        result = chat_tools.tool_list_keys({}, self.ctx)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["keys"]), 50, "不扩大条数上限")
        self.assertEqual(result["total"], 64)

        summary = next(item["summary"] for item in chat_tools.READ_TOOLS if item["name"] == "list_keys")
        with self.subTest("工具说明上限提示"):
            self.assertIn("50", summary, "list_keys 工具说明应写明条数上限 50")
            self.assertIn("页面", summary, "list_keys 工具说明应提示回页面核对")
            self.assertIn("完整列表", summary, "list_keys 工具说明应提示核对完整列表")
            self.assertIn("默认归属", summary, "list_keys 工具说明应说明返回默认归属")
            self.assertIn("回退", summary, "list_keys 工具说明应说明请求未声明时回退默认归属")

        blocks, diag = chat_a2ui.blocks_for_tool("list_keys", result, "p")
        self.assertEqual(diag, [])
        with self.subTest("对话结果上限提示"):
            hints = [block.get("text", "") for block in blocks if block.get("component") == "Text"]
            self.assertTrue(hints, "list_keys 对话结果应带条数上限提示文本块")
            self.assertTrue(
                any("50" in text and "页面" in text and "完整列表" in text for text in hints),
                hints,
            )
        tables = [block for block in blocks if block.get("component") == "Table"]
        self.assertEqual(len(tables), 1)
        self.assertEqual(len(tables[0]["rows"]), 50)

    async def test_ac2_pending_endpoints_and_loaded_routes_match_page(self) -> None:
        with self.tool_gateway(), self.page_gateway():
            page_status = await self.client.get("/api/gateway/status")
            page_routes = await self.client.get("/api/gateway/routes")
            page_endpoints = await self.client.get("/api/endpoints")
            self.assertEqual(page_status.status_code, 200, page_status.text)
            self.assertEqual(page_routes.status_code, 200, page_routes.text)
            self.assertEqual(page_endpoints.status_code, 200, page_endpoints.text)
            self.assertEqual(page_status.json()["endpoint_count"], 2)
            self.assertEqual(page_status.json()["db_endpoint_count"], 3)
            self.assertFalse(page_status.json()["in_sync"])

            tool_status = chat_tools.tool_gateway_status({})
            tool_routes = chat_tools.tool_routes_for_model({"model": "m-alpha"})
            tool_endpoints = chat_tools.tool_list_endpoints({})
            self.assertTrue(tool_status["ok"], tool_status)
            self.assertTrue(tool_routes["ok"], tool_routes)
            self.assertTrue(tool_endpoints["ok"], tool_endpoints)
            self.assertEqual(tool_status["snapshot"]["loaded"]["endpoints"], 2)
            self.assertEqual(tool_status["snapshot"]["database"]["endpoints"], 3)
            self.assertTrue(tool_status["snapshot"]["needs_reload"])

            loaded_from_page = [
                item["id"] for group in page_routes.json()["groups"] for item in group["endpoints"]
            ]
            loaded_from_tool = [
                item["id"] for group in tool_routes["groups"] for item in group["endpoints"]
            ]
            self.assertEqual(loaded_from_page, ["e2", "e1"])
            self.assertEqual(loaded_from_tool, loaded_from_page)

            registered_from_page = [row["id"] for row in page_endpoints.json()["endpoints"]]
            registered_from_tool = [row["id"] for row in tool_endpoints["endpoints"]]
            self.assertEqual(set(registered_from_page), {"e1", "e2", "e3"})
            self.assertEqual(set(registered_from_tool), set(registered_from_page))
            self.assertEqual(set(registered_from_page) - set(loaded_from_page), {"e3"})
            self.assertEqual(set(registered_from_tool) - set(loaded_from_tool), {"e3"})

            page_by_id = {row["id"]: row for row in page_endpoints.json()["endpoints"]}
            tool_by_id = {row["id"]: row for row in tool_endpoints["endpoints"]}
            for endpoint_id in ("e1", "e2", "e3"):
                self.assertEqual(tool_by_id[endpoint_id]["priority"], page_by_id[endpoint_id]["priority"])
                self.assertEqual(tool_by_id[endpoint_id]["native_format"], page_by_id[endpoint_id]["native_format"])
                self.assertEqual(tool_by_id[endpoint_id]["enabled"], page_by_id[endpoint_id]["enabled"])

            blocks, diag = chat_a2ui.blocks_for_tool("routes_for_model", tool_routes, "p")
            self.assertEqual(diag, [])
            self.assertEqual([row[1] for row in blocks[0]["rows"]], ["e2", "e1"])
            self.assertEqual(blocks[0]["rows"][0][2], "10")
            self.assertEqual(blocks[0]["rows"][1][2], "20")

    # ─── AC-3：双线查询权限与既有只读范围一致 ───────────────────────────

    async def test_ac3_tool_visibility_matches_permission_matrix_for_internal_roles(self) -> None:
        page_checks = (
            ("/api/gateway/status", "system.read"),
            ("/api/gateway/version", "system.read"),
            ("/api/gateway/config", "system.read"),
            ("/api/gateway/schema", "system.read"),
            ("/api/gateway/circuits", "system.read"),
            ("/api/gateway/routes", "config.read"),
            ("/api/endpoints", "config.read"),
            ("/api/keys", "key.read"),
            ("/api/changes", "audit.read"),
            ("/api/system/backups", "system.read"),
            ("/api/system/usage-health", "system.read"),
            ("/api/system/usage-timezone", "system.read"),
        )
        with self.page_gateway():
            for role in INTERNAL_ROLES:
                self.role = role
                info = await self.client.get("/api/chat/info")
                self.assertEqual(info.status_code, 200, (role, info.text))
                tools = set(info.json()["tools"])
                for name, action in perm.READ_TOOL_ACTIONS.items():
                    expected = perm.evaluate(role, action).allowed
                    if name == "list_auth_events" and perm.audit_filter_for(role) is not None:
                        expected = False
                    self.assertEqual(name in tools, expected, (role, name, action))
                for name in RUNTIME_TOOLS:
                    self.assertIn(name, tools, (role, name))
                    self.assertTrue(chat_routes._tool_allowed(role, name, {}), (role, name))
                if role == "internal_readonly":
                    self.assertFalse(any(name.startswith("propose_") for name in tools))
                for path, action in page_checks:
                    self.assertEqual(perm.classify_route("GET", path), ("action", action), path)
                    self.assertTrue(perm.evaluate(role, action).allowed, (role, path, action))
                    response = await self.client.get(path)
                    self.assertEqual(response.status_code, 200, (role, path, response.text))

                # 成本管理员：页面无权限的用量事件，对话同样不可见且执行前被拒
                if role == "cost_admin":
                    self.assertNotIn("usage_events", tools)
                    denied_tool = chat_routes.run_tool("usage_events", {}, role=role)
                    self.assertFalse(denied_tool["ok"])
                    self.assertIn("权限", denied_tool["error"])
                    page_denied = await self.client.get("/api/usage/events")
                    self.assertEqual(page_denied.status_code, 403, page_denied.text)
                    self.assertEqual(page_denied.json()["action"], "usage.events.read")

    async def test_ac3_external_and_machine_accounts_cannot_enter_chat(self) -> None:
        chat_routes_to_check = (
            ("GET", "/api/chat/info"),
            ("POST", "/api/chat"),
            ("GET", "/api/chat/conversation/conv-x"),
            ("GET", "/api/chat/logs"),
            ("GET", "/api/chat/logs/conversations"),
            ("GET", "/api/chat/logs/export"),
        )
        for role in EXTERNAL_AND_MACHINE_ROLES:
            self.role = role
            with self.subTest(role=role):
                for method, path in chat_routes_to_check:
                    kwargs = {"json": {"message": "网关现在什么状态"}} if method == "POST" else {}
                    response = await self.client.request(method, path, **kwargs)
                    self.assertEqual(response.status_code, 403, (role, path, response.text))
                    body = response.json()
                    self.assertEqual(body["error"], "forbidden", (role, path))
                    self.assertEqual(body["action"], "chat.use", (role, path))
                for name in RUNTIME_TOOLS:
                    denied = chat_routes.run_tool(name, {}, role=role)
                    self.assertFalse(denied["ok"], (role, name))
                    self.assertIn("权限", denied["error"], (role, name))
                page_status = await self.client.get("/api/gateway/status")
                self.assertEqual(page_status.status_code, 403, (role, page_status.text))
                self.assertEqual(page_status.json()["action"], "system.read")
                page_changes = await self.client.get("/api/changes")
                self.assertEqual(page_changes.status_code, 403, (role, page_changes.text))
                self.assertEqual(page_changes.json()["action"], "audit.read")

        with mock.patch.object(main, "_session", return_value=None):
            anonymous = await self.client.get("/api/chat/info")
            self.assertEqual(anonymous.status_code, 401, anonymous.text)

    async def test_ac3_denied_tool_calls_rejected_and_read_tool_inventory_unchanged(self) -> None:
        denied_cases = (
            ("gateway_status", "internal_member"),
            ("list_changes", "internal_member"),
            ("list_keys", "org_admin"),
            ("usage_events", "cost_admin"),
        )
        for name, role in denied_cases:
            result = chat_routes.run_tool(name, {}, role=role)
            self.assertFalse(result["ok"], (name, role))
            self.assertIn("权限", result["error"], (name, role))

        readonly_names = {item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")}
        self.assertFalse(any(name.startswith("propose_") for name in readonly_names))
        self.assertTrue(set(RUNTIME_TOOLS).issubset(readonly_names))
        self.assertFalse(chat_routes._tool_allowed("internal_readonly", "propose_key_create", {}))
        self.assertTrue(chat_routes._tool_allowed("platform_admin", "propose_key_create", {}))

        read_names = {item["name"] for item in chat_tools.DECLARATIONS}
        self.assertEqual(read_names, set(perm.READ_TOOL_ACTIONS))
        for name in RUNTIME_TOOLS:
            self.assertIn(name, read_names)
        # 既有只读工具清单保持不变，且每个运行现状工具在平台管理员下可分发
        with self.tool_gateway():
            for name in RUNTIME_TOOLS:
                result = chat_tools.dispatch(name, {}, role="platform_admin")
                self.assertIsInstance(result, dict, name)
                self.assertNotIn("没有这个工具", str(result.get("error") or ""), name)


if __name__ == "__main__":
    unittest.main()
