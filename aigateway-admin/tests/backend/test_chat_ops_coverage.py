"""M12.11 / M12.12 业务补充：余额、跟踪来源 / 运行、告警渠道 / 静默读工具，以及运维类写表单。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server.main as main
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.chat.forms import WRITE_KIND_ORDER
from server.core.v12_schema import V12_SCHEMA_SQL
from server.tracking import store as tracking_store
from tests.backend.portal_fixture import expected_chat_tool_count


class ChatOpsCoverageBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.admin)
        conn.executescript(V12_SCHEMA_SQL)
        conn.execute(
            "INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at) "
            "VALUES ('ops-hook','webhook','运维群',?,1,'root','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')",
            (json.dumps({"url_ref": "AGW_NOTIFY_WEBHOOK_URL"}),),
        )
        conn.execute(
            "INSERT INTO alert_rules (id, kind, name, enabled, config_json, channel_ids_json, recipients_json, subscriber_roles_json, updated_by, updated_at) "
            "VALUES ('quota-default','quota_threshold','配额阈值告警',1,?,?,?,?,'root','2026-12-01T00:00:00Z')",
            (json.dumps({"thresholds": [50, 80, 100]}), '["ops-hook"]', '["ops@example.com"]', '["ops"]'),
        )
        conn.execute(
            "INSERT INTO alert_silences (id, reason, starts_at, ends_at, kinds_json, created_by, created_at) "
            "VALUES ('sil_1','维护窗口','2026-12-01T00:00:00Z','2030-01-01T00:00:00Z',?,'root','2026-12-01T00:00:00Z')",
            (json.dumps(["quota_threshold"]),),
        )
        conn.execute(
            "INSERT INTO alert_events (ts, rule_id, kind, severity, title, detail_json, status) "
            "VALUES ('2026-12-02T00:00:00Z','quota-default','quota_threshold','warning','配额接近上限','{}','open')"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, type TEXT);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, enabled INTEGER NOT NULL);"
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek');"
            "INSERT INTO endpoints VALUES ('e1','deepseek','m-alpha',1);"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, enabled INTEGER, key_prefix TEXT, expires_at TEXT, key_alias TEXT);"
            "INSERT INTO virtual_keys VALUES ('k1',1,'agw-abc','2030-01-01T00:00:00Z','生产密钥');"
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE users (id TEXT PRIMARY KEY, kind TEXT, login_name TEXT, display_name TEXT, enabled INTEGER, status TEXT);"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.execute("CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO usage_meta VALUES ('day_offset_minutes','0')")
        conn.commit()
        conn.close()

        now = "2026-12-17T00:00:00Z"
        tracking_store.sync_template_sources(
            str(self.admin), "deepseek",
            [{"source_id": "pricing", "kind": "price", "url": "https://api-docs.deepseek.com/pricing/", "label": "DeepSeek 定价", "extract_hint": "", "enabled_by_default": True}],
            now_iso=now,
        )
        tracking_store.create_run(
            str(self.admin), "tr_1", trigger="manual", triggered_by="root",
            now_iso=now, provider_count=1, source_count=1,
        )
        tracking_store.add_run_item(
            str(self.admin), "tr_1", "deepseek", "pricing", status="failed",
            http_status=502, error="token=SECRET_TOKEN_123 owner@example.com",
        )
        tracking_store.finish_run(
            str(self.admin), "tr_1", status="failed", changed_count=0, failed_count=1,
            analysis_mode=None, error_summary="失败 token=SECRET_SUMMARY_456", now_iso=now,
        )
        tracking_store.update_source_failure(
            str(self.admin), "deepseek", "pricing", checked_at=now,
            error="timeout token=SECRET_SOURCE_789", http_status=502, now_iso=now,
        )

        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()


class ReadToolsCoverageTests(ChatOpsCoverageBase):
    def test_read_action_mapping_and_roles(self) -> None:
        for name, action in (
            ("list_provider_balances", "provider_balance.read"),
            ("list_provider_balance_history", "provider_balance.read"),
            ("list_tracking_sources", "config.read"),
            ("list_tracking_runs", "config.read"),
        ):
            self.assertEqual(perm.READ_TOOL_ACTIONS[name], action)
            self.assertEqual(perm.tool_action(name), action)
        readonly = [item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")]
        for name in ("list_provider_balances", "list_provider_balance_history", "list_tracking_sources", "list_tracking_runs"):
            self.assertIn(name, readonly)
        member = [item["function"]["name"] for item in chat_routes._tool_schemas("internal_member")]
        for name in ("list_provider_balances", "list_provider_balance_history", "list_tracking_sources", "list_tracking_runs"):
            self.assertNotIn(name, member)

    def test_new_read_tools_role_matrix_and_direct_run_tool_guard(self) -> None:
        names = (
            "list_provider_balances",
            "list_provider_balance_history",
            "list_tracking_sources",
            "list_tracking_runs",
            "list_alerts",
            "list_quotas",
            "list_model_groups",
        )
        for name in names:
            for role in perm.INTERNAL_ROLES:
                self.assertTrue(chat_routes._tool_allowed(role, name, {}), (role, name))
            self.assertFalse(chat_routes._tool_allowed("internal_member", name, {}), name)
            denied = chat_routes.run_tool(name, {}, role="internal_member")
            self.assertFalse(denied["ok"], name)
            self.assertIn("权限", denied["error"])
        self.assertEqual(perm.WRITE_KIND_EXTRA_ACTIONS["subscription_lifecycle_run"], ("config.write", "reload.run"))
        # 工具/表单全集按注册表动态推导，避免新增只读工具或写表单后硬编码计数漂移。
        declared_names = [item["name"] for item in chat_tools.DECLARATIONS]
        self.assertEqual(len(chat_tools.READ_TOOLS), len(chat_tools.DECLARATIONS))
        self.assertEqual({item["name"] for item in chat_tools.READ_TOOLS}, set(declared_names))
        self.assertEqual(len(chat_tools.READ_TOOLS), len(chat_tools.handlers()))
        self.assertEqual(len(declared_names), len(set(declared_names)))
        self.assertEqual(set(perm.READ_TOOL_ACTIONS), set(declared_names))
        self.assertEqual({item["name"] for item in chat_tools.DECLARATIONS}, set(perm.READ_TOOL_ACTIONS))
        self.assertEqual(len(WRITE_KIND_ORDER), len(set(WRITE_KIND_ORDER)))
        platform_names = {item["function"]["name"] for item in chat_routes._tool_schemas("platform_admin")}
        self.assertEqual(len(platform_names), len(set(platform_names)))
        self.assertEqual(
            len(platform_names),
            len(chat_tools.tool_schemas()) + len(chat_write.tool_schemas()) + 1,
        )
        self.assertEqual(len(platform_names), len(set(platform_names)))
        self.assertEqual(len(platform_names), expected_chat_tool_count("platform_admin"))
        readonly = {item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")}
        self.assertTrue(set(readonly).issubset(set(platform_names)))
        self.assertEqual(len(readonly), expected_chat_tool_count("internal_readonly"))
        expected_platform_reads = {
            name for name in declared_names
            if perm.evaluate("platform_admin", perm.READ_TOOL_ACTIONS.get(name, "")).allowed
        }
        self.assertTrue(expected_platform_reads.issubset(platform_names))
        self.assertGreater(len(platform_names), len(expected_platform_reads))
        expected_readonly = [
            item["function"]["name"]
            for item in chat_tools.tool_schemas()
            if perm.evaluate("internal_readonly", perm.READ_TOOL_ACTIONS.get(item["function"]["name"], "")).allowed
            and (item["function"]["name"] != "list_auth_events" or perm.audit_filter_for("internal_readonly") is None)
        ]
        self.assertEqual(sorted(readonly), sorted(expected_readonly))
        self.assertFalse(any(name.startswith("propose_") for name in readonly))

    def test_tracking_sources_and_runs_redact_errors(self) -> None:
        sources = chat_tools.dispatch("list_tracking_sources", {"provider_id": "deepseek"})
        self.assertTrue(sources["ok"], sources)
        self.assertEqual(len(sources["sources"]), 1)
        source = sources["sources"][0]
        self.assertEqual((source["provider_id"], source["source_id"], source["enabled"]), ("deepseek", "pricing", True))
        self.assertIn("[已脱敏", source["last_error"])
        self.assertNotIn("SECRET_SOURCE_789", json.dumps(sources, ensure_ascii=False))
        self.assertFalse(chat_tools.dispatch("list_tracking_sources", {"provider_id": "Bad ID"})["ok"])
        other = chat_tools.dispatch("list_tracking_sources", {"provider_id": "missing"})
        self.assertTrue(other["ok"], other)
        self.assertEqual(other["sources"], [])

        runs = chat_tools.dispatch("list_tracking_runs", {"limit": 5})
        self.assertTrue(runs["ok"], runs)
        self.assertEqual(runs["runs"][0]["run_id"], "tr_1")
        self.assertEqual(runs["runs"][0]["failed_count"], 1)
        blob = json.dumps(runs, ensure_ascii=False)
        self.assertNotIn("SECRET_TOKEN_123", blob)
        self.assertNotIn("SECRET_SUMMARY_456", blob)
        self.assertNotIn("owner@example.com", blob)
        self.assertFalse(chat_tools.dispatch("list_tracking_runs", {"limit": 0})["ok"])
        self.assertFalse(chat_tools.dispatch("list_tracking_runs", {"limit": 21})["ok"])
        self.assertFalse(chat_tools.dispatch("list_tracking_runs", {"limit": True})["ok"])
        self.assertFalse(chat_tools.dispatch("list_tracking_runs", {"limit": "abc"})["ok"])
        self.assertTrue(chat_tools.dispatch("list_tracking_runs", {"limit": ""})["ok"])
        self.assertTrue(chat_tools.dispatch("list_tracking_runs", {"limit": 1})["ok"])

        blocks, diag = chat_a2ui.blocks_for_tool("list_tracking_sources", sources, "p")
        self.assertEqual(diag, [])
        self.assertEqual(blocks[0]["title"], "跟踪来源")
        blocks, diag = chat_a2ui.blocks_for_tool("list_tracking_runs", runs, "p")
        self.assertEqual(diag, [])
        self.assertEqual(blocks[0]["title"], "跟踪运行")

    def test_provider_balances_tool_and_a2ui(self) -> None:
        payload = {
            "sampled_at": "2026-12-17T00:00:00Z",
            "providers": [
                {
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "enabled": True,
                    "support": "supported",
                    "unsupported_reason": None,
                    "latest": {
                        "status": "ok",
                        "fetched_at": "2026-12-17T00:00:00Z",
                        "error_code": None,
                        "balance": {"items": [{"type": "cash", "currency": "CNY", "remaining": "100.5", "total": "200", "unlimited": False}]},
                        "quota": {"pools": [{"id": "5h", "limit": 100, "remaining": 40, "unit": "credits"}]},
                    },
                    "last_success_at": "2026-12-17T00:00:00Z",
                }
            ],
        }
        with mock.patch("server.system.provider_balance.latest_balances", return_value=(200, payload)) as mocked:
            result = chat_tools.dispatch("list_provider_balances", {"provider_ids": "deepseek"})
        self.assertTrue(result["ok"], result)
        mocked.assert_called_once()
        item = result["providers"][0]
        self.assertEqual(item["provider_id"], "deepseek")
        self.assertEqual(item["balances"][0]["remaining"], "100.5")
        self.assertEqual(item["quota_pools"][0]["remaining"], 40)
        blocks, diag = chat_a2ui.blocks_for_tool("list_provider_balances", result, "p")
        self.assertEqual(diag, [])
        # #191：表格标题会附带刷新结果，前缀保持「上游余额与额度」，列不变
        # #187：余额表前增加概览摘要/需关注表、后增加本地口径提示；按标题定位余额表，不再假设 blocks[0] 是表格。
        balance_tables = [
            block for block in blocks
            if block.get("component") == "Table"
            and str(block.get("title") or "").startswith("上游余额与额度")
        ]
        self.assertEqual(len(balance_tables), 1, [block.get("title") for block in blocks if block.get("component") == "Table"])
        balance_table = balance_tables[0]
        self.assertTrue(balance_table["title"].startswith("上游余额与额度"), balance_table["title"])
        self.assertIn("100.5/200 CNY", balance_table["rows"][0][3])
        with mock.patch("server.system.provider_balance.latest_balances", return_value=(422, {"error": "invalid_provider_ids"})):
            bad = chat_tools.dispatch("list_provider_balances", {"provider_ids": ["Bad ID"]})
        self.assertFalse(bad["ok"])
        self.assertIn("不合法", bad["error"])
        with mock.patch("server.system.provider_balance.latest_balances", return_value=(503, {"error": "gateway_unreachable"})):
            down = chat_tools.dispatch("list_provider_balances", {})
        self.assertFalse(down["ok"])
        self.assertEqual(down["error"], "网关不可达")
        bad_shape = chat_tools.dispatch("list_provider_balances", {"provider_ids": {"x": 1}})
        self.assertFalse(bad_shape["ok"])
        self.assertIn("provider_ids 必须是", bad_shape["error"])

    def test_list_alerts_edge_cases(self) -> None:
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at) "
            "VALUES ('bad-cfg','webhook','配置损坏','{bad',0,'root','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO alert_silences (id, reason, starts_at, ends_at, kinds_json, created_by, created_at) "
            "VALUES ('sil-bad','类型损坏','2026-12-01T00:00:00Z','2030-01-01T00:00:00Z','{\"a\": 1}','root','2026-12-01T00:00:00Z')"
        )
        conn.commit()
        conn.close()
        result = chat_tools.dispatch("list_alerts", {"limit": "not-a-number"})
        self.assertTrue(result["ok"], result)
        channels = {item["id"]: item for item in result["channels"]}
        self.assertEqual(channels["bad-cfg"]["config"], {})
        silences = {item["id"]: item for item in result["silences"]}
        self.assertEqual(silences["sil-bad"]["kinds"], [])
        clamped = chat_tools.dispatch("list_alerts", {"limit": 0})
        self.assertTrue(clamped["ok"], clamped)
        self.assertEqual(len(clamped["events"]), 1)

        with mock.patch.object(main, "ADMIN_DB", str(Path(self.tmp.name) / "missing.db")):
            missing = chat_tools.dispatch("list_alerts", {})
        self.assertTrue(missing["ok"])
        self.assertEqual(missing["rules"], [])
        self.assertEqual(missing["events"], [])
        self.assertIn("管理库未配置", missing["note"])

        empty_db = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty_db).close()
        with mock.patch.object(main, "ADMIN_DB", str(empty_db)):
            unready = chat_tools.dispatch("list_alerts", {})
        self.assertTrue(unready["ok"])
        self.assertEqual((unready["rules"], unready["events"], unready["channels"], unready["silences"]), ([], [], [], []))
        self.assertIn("尚未就绪", unready["note"])

    def test_quotas_and_model_groups_tools_and_a2ui(self) -> None:
        policies = [
            {
                "scope_kind": "org",
                "scope_id": "org-a",
                "period": "month",
                "max_requests": 100,
                "max_tokens": None,
                "max_amount_micros": 5000000,
                "rpm": 10,
                "tpm": 20,
                "concurrency": 2,
                "limit_mode": "hard",
                "overage_action": "block",
                "used_percent": 42,
                "remaining": 58,
                "over_by": 0,
                "usage": {"requests": 42, "tokens": 84, "spent_micros": 1_000_000, "unpriced_tokens": 0},
            }
        ]
        with mock.patch("server.system.catalog_governance.read_quotas", return_value=policies) as mocked:
            result = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(result["ok"], result)
        mocked.assert_called_once()
        policy = result["policies"][0]
        self.assertEqual((policy["scope_kind"], policy["scope_id"], policy["max_requests"]), ("org", "org-a", 100))
        blocks, diag = chat_a2ui.blocks_for_tool("list_quotas", result, "p")
        self.assertEqual(diag, [])
        self.assertEqual(blocks[0]["title"], "配额策略")
        columns = blocks[0]["columns"]
        row = blocks[0]["rows"][0]
        self.assertEqual(len(row), len(columns), "配额表每行列数应与表头一致")
        record = dict(zip(columns, row))
        # 统一配额契约：金额按美元展示，追加「已用」「百分比」列（#145）
        self.assertEqual(record["范围"], "org")
        self.assertEqual(record["编号"], "org-a")
        self.assertEqual(record["周期"], "month")
        self.assertEqual(record["请求上限"], "100")
        self.assertEqual(record["令牌上限"], "继承")
        self.assertEqual(record["金额上限"], "$5")
        self.assertEqual(record["百分比"], "42%")
        self.assertEqual(record["模式"], "硬限 · block")
        self.assertIn("已用", columns)
        self.assertIn("42", record["已用"])
        self.assertIn("84", record["已用"])
        self.assertIn("$1", record["已用"])
        with mock.patch("server.system.catalog_governance.read_quotas", side_effect=RuntimeError("boom")):
            failed = chat_tools.dispatch("list_quotas", {})
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error"], "读取配额失败：RuntimeError")

        groups = [
            {
                "id": "mg-chat",
                "display_name": "聊天",
                "published": True,
                "visibility_mode": "all",
                "visible_orgs": [],
                "sort_strategy": "priority",
                "endpoint_count": 2,
            },
            {
                "id": "mg-private",
                "display_name": "私有",
                "published": False,
                "visibility_mode": "selected",
                "visible_orgs": ["org-a"],
                "sort_strategy": "weight",
                "endpoint_count": 0,
            },
        ]
        with mock.patch("server.system.catalog_governance.read_model_groups", return_value=groups):
            result = chat_tools.dispatch("list_model_groups", {})
        self.assertTrue(result["ok"], result)
        self.assertEqual([item["id"] for item in result["model_groups"]], ["mg-chat", "mg-private"])
        self.assertFalse(result["model_groups"][1]["published"])
        blocks, diag = chat_a2ui.blocks_for_tool("list_model_groups", result, "p")
        self.assertEqual(diag, [])
        self.assertEqual(blocks[0]["title"], "模型组")
        self.assertEqual(
            [row[:5] for row in blocks[0]["rows"]],
            [
                ["mg-chat", "聊天", "已发布", "全部", "priority"],
                ["mg-private", "私有", "未发布", "指定组织：org-a", "weight"],
            ],
        )
        with mock.patch("server.system.catalog_governance.read_model_groups", side_effect=RuntimeError("boom")):
            failed = chat_tools.dispatch("list_model_groups", {})
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error"], "读取模型组失败：RuntimeError")

        blocks, diag = chat_a2ui.blocks_for_tool("unknown_tool", {"ok": True}, "p")
        self.assertEqual(blocks, [])
        self.assertEqual(diag, ["没有为工具 unknown_tool 定义组件"])

    def test_list_alerts_includes_channels_and_silences(self) -> None:
        result = chat_tools.dispatch("list_alerts", {"limit": 5})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["channels"][0]["id"], "ops-hook")
        self.assertEqual(result["channels"][0]["config"], {"url_ref": "AGW_NOTIFY_WEBHOOK_URL"})
        self.assertEqual(result["silences"][0]["id"], "sil_1")
        self.assertEqual(result["silences"][0]["kinds"], ["quota_threshold"])
        blocks, diag = chat_a2ui.blocks_for_tool("list_alerts", result, "p")
        self.assertEqual(diag, [])
        self.assertEqual([item["title"] for item in blocks], ["告警规则", "最近告警事件", "通知渠道", "静默窗口"])
        self.assertEqual(chat_a2ui._selftest(), 0)


class NewWriteFormsTests(ChatOpsCoverageBase):
    def test_new_form_kinds_registered(self) -> None:
        kinds = (
            "tracking_run", "key_set_expiry", "alert_channel_upsert", "alert_rule_upsert", "alert_silence_add",
            "alert_silence_end", "alert_event_ack", "alert_evaluate",
            "subscription_lifecycle_run", "cost_allocation_run", "model_sync", "usage_rebuild",
        )
        for kind in kinds:
            self.assertIn(kind, WRITE_KIND_ORDER)
            self.assertIn(kind, chat_write.WRITE_KINDS)
            self.assertEqual(perm.WRITE_KIND_ACTIONS[kind], perm.tool_action("propose_" + kind))
        self.assertIn("routing_policy_update", WRITE_KIND_ORDER, "#78 路由策略写表单应纳入写表单全集")
        self.assertEqual(len(WRITE_KIND_ORDER), len(set(WRITE_KIND_ORDER)))
        self.assertEqual(list(chat_write.WRITE_KINDS), list(WRITE_KIND_ORDER))
        self.assertEqual(set(perm.WRITE_KIND_ACTIONS), set(WRITE_KIND_ORDER))
        self.assertEqual(chat_routes._selftest(), 0)
        self.assertEqual(chat_write._selftest(), 0)

    def test_tracking_run_form_and_validation(self) -> None:
        self.assertEqual(
            [field["name"] for field in chat_write.form_spec("tracking_run", {})["fields"]],
            ["provider_id", "source_id", "scope"],
        )
        self.assertEqual(chat_write.form_spec("tracking_run", {})["submitLabel"], "下一步：确认运行")
        full = chat_write.propose("tracking_run", {})
        self.assertTrue(full["ok"], full)
        self.assertEqual(full["op"], "tracking.run")
        self.assertIn("全量运行", full["prefill"]["scope"])
        provider = chat_write.propose("tracking_run", {"provider_id": "deepseek"})
        self.assertTrue(provider["ok"], provider)
        self.assertIn("仅运行接入方 deepseek", provider["prefill"]["scope"])
        source = chat_write.propose("tracking_run", {"provider_id": "deepseek", "source_id": "pricing"})
        self.assertTrue(source["ok"], source)
        self.assertIn("仅重试", source["prefill"]["scope"])
        self.assertFalse(chat_write.propose("tracking_run", {"source_id": "pricing"})["ok"])
        self.assertFalse(chat_write.propose("tracking_run", {"provider_id": "Bad ID"})["ok"])
        self.assertFalse(chat_write.propose("tracking_run", {"provider_id": "deepseek", "source_id": "Bad ID"})["ok"])

    def test_new_form_boundary_validation(self) -> None:
        # key_set_expiry：空值合法、过去/无时区/缺省字段拦截
        self.assertEqual(chat_write.validate_values("key_set_expiry", {"id": "k1", "expires_at": "2031-01-01T00:00:00+08:00"}), [])
        self.assertTrue(chat_write.validate_values("key_set_expiry", {"id": "k1", "expires_at": "2030-01-01T00:00:00"}))
        self.assertTrue(chat_write.validate_values("key_set_expiry", {"id": "k1", "expires_at": "2020-01-01T00:00:00Z"}))
        self.assertTrue(chat_write.validate_values("key_set_expiry", {"id": "k1", "expires_at": "not-a-date"}))

        # alert_channel_upsert：长度、空白主机、端口文本、TLS、缺 url_ref
        self.assertTrue(chat_write.validate_values("alert_channel_upsert", {
            "id": "Bad ID", "kind": "webhook", "name": "n", "url_ref": "HOOK_URL",
        }))
        self.assertTrue(chat_write.validate_values("alert_channel_upsert", {
            "id": "c1", "kind": "webhook", "name": "n" * 65, "url_ref": "HOOK_URL",
        }))
        self.assertTrue(chat_write.validate_values("alert_channel_upsert", {
            "id": "c1", "kind": "bogus", "name": "n", "url_ref": "HOOK_URL",
        }))
        self.assertTrue(chat_write.validate_values("alert_channel_upsert", {
            "id": "c1", "kind": "webhook", "name": "n", "url_ref": "",
        }))
        self.assertTrue(chat_write.validate_values("alert_channel_upsert", {
            "id": "c1", "kind": "email", "name": "n", "host": "", "port": "abc",
            "password_ref": "SMTP_PASS", "from": "bad", "to": "a@example.com", "tls": "plain",
        }))
        self.assertEqual(chat_write.validate_values("alert_channel_upsert", {
            "id": "c1", "kind": "email", "name": "n", "host": "smtp.example.com", "port": "65535",
            "password_ref": "SMTP_PASS", "from": "a@example.com", "to": "a@example.com,b@example.com", "tls": "none",
        }), [])

        # alert_rule_upsert：非对象 JSON、类型枚举、长度与收件人
        self.assertTrue(chat_write.validate_values("alert_rule_upsert", {"id": "r1", "kind": "bogus"}))
        self.assertTrue(chat_write.validate_values("alert_rule_upsert", {"id": "r1", "name": "n" * 65}))
        self.assertTrue(chat_write.validate_values("alert_rule_upsert", {"id": "r1", "config_json": "[]"}))
        self.assertTrue(chat_write.validate_values("alert_rule_upsert", {"id": "r1", "recipients": "bad"}))
        self.assertEqual(chat_write.validate_values("alert_rule_upsert", {
            "id": "r1", "kind": "quota_threshold", "name": "n", "config_json": '{"thresholds": [50]}',
            "recipients": "a@example.com, b@example.com", "subscriber_roles": "platform_admin,internal_readonly",
        }), [])

        # alert_silence_add：理由长度、小数小时与上下界
        self.assertTrue(chat_write.validate_values("alert_silence_add", {"reason": "r" * 501, "hours": "1"}))
        self.assertTrue(chat_write.validate_values("alert_silence_add", {"reason": "r", "hours": "abc"}))
        self.assertTrue(chat_write.validate_values("alert_silence_add", {"reason": "r", "hours": "8761"}))
        self.assertEqual(chat_write.validate_values("alert_silence_add", {"reason": "r", "hours": "8760"}), [])
        self.assertEqual(chat_write.validate_values("alert_silence_add", {"reason": "r", "hours": "2.5", "kinds": "quota_threshold,cost_anomaly"}), [])

        # alert_silence_end / alert_event_ack：编号合法性
        self.assertIn("非法", chat_write.propose("alert_silence_end", {"silence_id": "Bad ID"})["error"])
        self.assertEqual(chat_write.propose("alert_silence_end", {})["error"], "要给静默窗口编号")
        self.assertTrue(chat_write.validate_values("alert_silence_end", {"silence_id": "Bad ID"}))
        self.assertTrue(chat_write.validate_values("alert_event_ack", {"event_id": "01"}))
        self.assertTrue(chat_write.validate_values("alert_event_ack", {"event_id": "1234567890123"}))
        self.assertEqual(chat_write.validate_values("alert_event_ack", {"event_id": "123456789012"}), [])
        self.assertEqual(chat_write.propose("alert_event_ack", {"event_id": "abc"})["error"], "告警事件编号必须是正整数")

        # cost_allocation_run / model_sync：格式与接入方存在性
        self.assertTrue(chat_write.validate_values("cost_allocation_run", {"period": "2026-1"}))
        self.assertTrue(chat_write.validate_values("cost_allocation_run", {"period": "2026-00"}))
        self.assertEqual(chat_write.validate_values("cost_allocation_run", {"period": "2026-12"}), [])
        self.assertEqual(chat_write.propose("model_sync", {})["error"], "要给接入方编号")
        self.assertIn("非法", chat_write.propose("model_sync", {"provider_id": "Bad ID"})["error"])
        self.assertEqual(chat_write.validate_values("model_sync", {"provider_id": "Bad ID"})[0], "接入方编号 非法")

    def test_key_set_expiry_form(self) -> None:
        proposed = chat_write.propose("key_set_expiry", {"id": "k1"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(
            [field["name"] for field in proposed["form"]["fields"]],
            ["id", "key_prefix", "current_expires_at", "expires_at"],
        )
        self.assertEqual(proposed["form"]["fields"][3]["value"], "2030-01-01T00:00:00Z")
        self.assertEqual(chat_write.validate_values("key_set_expiry", {"id": "k1", "expires_at": ""}), [])
        self.assertEqual(chat_write.validate_values("key_set_expiry", {"id": "k1", "expires_at": "2031-01-01T00:00:00Z"}), [])
        self.assertTrue(chat_write.validate_values("key_set_expiry", {"id": "k1", "expires_at": "2020-01-01T00:00:00Z"}))
        self.assertTrue(chat_write.validate_values("key_set_expiry", {"id": "k1", "expires_at": "2030-01-01"}))
        self.assertIn("没有这把密钥", chat_write.propose("key_set_expiry", {"id": "missing"})["error"])

    def test_alert_forms_prefill_and_validation(self) -> None:
        channel = chat_write.propose("alert_channel_upsert", {"id": "ops-hook"})
        self.assertTrue(channel["ok"], channel)
        self.assertEqual(channel["prefill"]["url_ref"], "AGW_NOTIFY_WEBHOOK_URL")
        self.assertEqual(channel["prefill"]["kind"], "webhook")
        # 新建渠道时表单先打开（url_ref 等字段留空由人填写），不能因预填值为空挡住表单
        new_channel = chat_write.propose("alert_channel_upsert", {"id": "new-hook", "kind": "webhook", "name": "新渠道"})
        self.assertTrue(new_channel["ok"], new_channel)
        self.assertEqual(new_channel["prefill"]["url_ref"], "")
        empty_channel = chat_write.propose("alert_channel_upsert", {})
        self.assertTrue(empty_channel["ok"], empty_channel)
        self.assertEqual(chat_write.validate_values("alert_channel_upsert", {
            "id": "ops-hook", "kind": "webhook", "name": "运维群", "url_ref": "AGW_NOTIFY_WEBHOOK_URL",
        }), [])
        self.assertTrue(chat_write.validate_values("alert_channel_upsert", {
            "id": "ops-hook", "kind": "webhook", "name": "运维群", "url_ref": "https://secret.example/hook",
        }))
        self.assertTrue(chat_write.validate_values("alert_channel_upsert", {
            "id": "mail-1", "kind": "email", "name": "邮件", "host": "smtp.example.com",
            "port": "465", "password_ref": "SMTP_PASS", "from": "a@example.com", "to": "bad", "tls": "ssl",
        }))
        self.assertEqual(chat_write.validate_values("alert_channel_upsert", {
            "id": "mail-1", "kind": "email", "name": "邮件", "host": "smtp.example.com",
            "port": "465", "password_ref": "SMTP_PASS", "from": "a@example.com", "to": "b@example.com", "tls": "ssl",
        }), [])

        rule = chat_write.propose("alert_rule_upsert", {"id": "quota-default"})
        self.assertTrue(rule["ok"], rule)
        self.assertEqual(rule["prefill"]["channel_ids"], "ops-hook")
        self.assertEqual(rule["prefill"]["recipients"], "ops@example.com")
        self.assertIn("thresholds", rule["prefill"]["config_json"])
        self.assertEqual(chat_write.validate_values("alert_rule_upsert", {
            "id": "quota-default", "kind": "quota_threshold", "name": "配额阈值告警",
            "config_json": '{"thresholds": [50, 80]}', "recipients": "ops@example.com",
            "subscriber_roles": "ops",
        }), [])
        self.assertTrue(chat_write.validate_values("alert_rule_upsert", {"id": "quota-default", "config_json": "{bad"}))
        self.assertTrue(chat_write.validate_values("alert_rule_upsert", {"id": "quota-default", "subscriber_roles": "root"}))

        silence = chat_write.propose("alert_silence_add", {})
        self.assertTrue(silence["ok"], silence)
        self.assertEqual(silence["prefill"]["hours"], "1")
        self.assertEqual(chat_write.validate_values("alert_silence_add", {"reason": "维护", "hours": "2", "kinds": "quota_threshold"}), [])
        self.assertTrue(chat_write.validate_values("alert_silence_add", {"reason": "维护", "hours": "0"}))
        self.assertTrue(chat_write.validate_values("alert_silence_add", {"reason": "维护", "hours": "2", "kinds": "bogus"}))

        end = chat_write.propose("alert_silence_end", {"silence_id": "sil_1"})
        self.assertTrue(end["ok"], end)
        self.assertEqual(end["prefill"]["reason_text"], "维护窗口")
        self.assertIn("没有这个静默窗口", chat_write.propose("alert_silence_end", {"silence_id": "sil_missing"})["error"])

        ack = chat_write.propose("alert_event_ack", {"event_id": "1"})
        self.assertTrue(ack["ok"], ack)
        self.assertEqual(ack["prefill"]["status_text"], "未确认")
        self.assertTrue(chat_write.validate_values("alert_event_ack", {"event_id": "0"}))
        self.assertIn("没有这条告警事件", chat_write.propose("alert_event_ack", {"event_id": "999"})["error"])

        evaluate = chat_write.propose("alert_evaluate", {})
        self.assertTrue(evaluate["ok"], evaluate)
        self.assertEqual(evaluate["form"]["submitLabel"], "下一步：确认评估")

    def test_ops_forms_prefill_and_permissions(self) -> None:
        allocation = chat_write.propose("cost_allocation_run", {"period": "2026-12"})
        self.assertTrue(allocation["ok"], allocation)
        self.assertEqual(allocation["prefill"]["period"], "2026-12")
        self.assertTrue(chat_write.validate_values("cost_allocation_run", {"period": "2026-13"}))
        self.assertTrue(chat_write.propose("cost_allocation_run", {"period": "2026-13"})["ok"] is False)
        default_period = chat_write.propose("cost_allocation_run", {})
        self.assertTrue(default_period["ok"], default_period)
        self.assertRegex(default_period["prefill"]["period"], r"^\d{4}-\d{2}$")

        lifecycle = chat_write.propose("subscription_lifecycle_run", {})
        self.assertTrue(lifecycle["ok"], lifecycle)
        self.assertIn("二次验证", lifecycle["prefill"]["scope"])

        sync = chat_write.propose("model_sync", {"provider_id": "deepseek"})
        self.assertTrue(sync["ok"], sync)
        self.assertEqual(sync["prefill"]["provider_name"], "DeepSeek")
        self.assertIn("没有这个接入方", chat_write.propose("model_sync", {"provider_id": "missing"})["error"])

        # 权限：生命周期需 price.write + config.write + reload.run，仅平台超管
        for role in ("platform_admin",):
            names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            self.assertIn("propose_subscription_lifecycle_run", names)
        for role in ("ops", "cost_admin", "internal_readonly"):
            names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            self.assertNotIn("propose_subscription_lifecycle_run", names, role)
            denied = chat_routes.run_tool("propose_subscription_lifecycle_run", {}, role=role)
            self.assertFalse(denied["ok"], role)
            self.assertIn("权限", denied["error"])
        for role in ("platform_admin", "cost_admin"):
            self.assertTrue(chat_routes._tool_allowed(role, "propose_cost_allocation_run", {}), role)
        self.assertFalse(chat_routes._tool_allowed("ops", "propose_cost_allocation_run", {}))
        for role in ("platform_admin", "ops", "cost_admin"):
            self.assertTrue(chat_routes._tool_allowed(role, "propose_alert_rule_upsert", {}), role)
        self.assertFalse(chat_routes._tool_allowed("internal_readonly", "propose_alert_rule_upsert", {}))
        for role in ("platform_admin", "ops"):
            self.assertTrue(chat_routes._tool_allowed(role, "propose_model_sync", {}), role)
        self.assertFalse(chat_routes._tool_allowed("cost_admin", "propose_model_sync", {}))

        # 其余新表单的直接调用守卫：key_set_expiry 仅平台超管；tracking_run 平台超管 / 运维；
        # 告警评估三类内部角色均可；只读角色一律拒绝。
        expectations = {
            "propose_key_set_expiry": {"platform_admin"},
            "propose_tracking_run": {"platform_admin", "ops"},
            "propose_alert_evaluate": {"platform_admin", "ops", "cost_admin"},
        }
        for name, allowed_roles in expectations.items():
            for role in perm.INTERNAL_ROLES:
                expected = role in allowed_roles
                self.assertEqual(chat_routes._tool_allowed(role, name, {}), expected, (role, name))
                if not expected:
                    result = chat_routes.run_tool(name, {}, role=role)
                    self.assertFalse(result["ok"], (role, name))
                    self.assertIn("权限", result["error"])
        self.assertFalse(chat_routes._tool_allowed("internal_readonly", "propose_cost_allocation_run", {}))
        self.assertFalse(chat_routes._tool_allowed("internal_readonly", "propose_alert_evaluate", {}))
        self.assertFalse(chat_routes._tool_allowed("internal_readonly", "propose_tracking_run", {}))


if __name__ == "__main__":
    unittest.main()
