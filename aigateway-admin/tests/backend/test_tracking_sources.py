"""V1.2 WP5A：跟踪来源、模板同步与跟踪范围单测。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from server.pricing import service as pricing
from server.auth.store import AuthStore
from server.tracking import sources, store


def source(**overrides):
    item = {
        "source_id": "pricing",
        "kind": "price",
        "url": "https://api-docs.deepseek.com/quick_start/pricing/",
        "label": "DeepSeek 定价",
        "extract_hint": "提取模型输入输出单价",
        "enabled_by_default": True,
    }
    item.update(overrides)
    return item


class SourceParsingTests(unittest.TestCase):
    def test_template_sources_parse_and_old_template_compat(self):
        self.assertEqual(sources.parse_template_sources({}), [])
        self.assertEqual(sources.parse_template_sources({"preset_id": "deepseek", "default_models": []}), [])
        self.assertEqual(sources.validate_template_sources({"preset_id": "old"}), [])
        preset = {
            "preset_id": "deepseek",
            "data_sources": [
                source(),
                source(source_id="models", kind="model", url="https://api-docs.deepseek.com/models", label="模型", enabled_by_default=False),
                source(source_id="product", kind="product", url="https://api-docs.deepseek.com/news/", label="产品"),
                source(source_id="changelog", kind="changelog", url="https://api-docs.deepseek.com/updates/", label="更新日志", extract_hint=""),
            ],
        }
        parsed = sources.parse_template_sources(preset)
        # 同优先级（默认 0）按 source_id 升序排序。
        self.assertEqual([item["source_id"] for item in parsed], ["changelog", "models", "pricing", "product"])
        by_id = {item["source_id"]: item for item in parsed}
        self.assertEqual(by_id["models"]["enabled_by_default"], False)
        self.assertEqual(by_id["product"]["enabled_by_default"], True)
        self.assertEqual(by_id["changelog"]["extract_hint"], "")
        self.assertTrue(all(item["priority"] == 0 for item in parsed))
        # 未知字段忽略，不阻断解析
        parsed_unknown = sources.parse_template_sources({"data_sources": [source(extra_field="ignored")]})
        self.assertEqual(parsed_unknown[0]["source_id"], "pricing")
        self.assertEqual(parsed_unknown[0]["priority"], 0)

    def test_template_sources_priority_default_validation_and_sort(self):
        # 老模板缺 priority 按默认 0。
        parsed_default = sources.parse_template_sources({"data_sources": [source()]})
        self.assertEqual(parsed_default[0]["priority"], 0)
        # 显式优先级：大的在前，同值按 source_id 升序。
        preset = {
            "data_sources": [
                source(source_id="zeta", priority=10, url="https://example.com/z"),
                source(source_id="alpha", priority=50, url="https://example.com/a"),
                source(source_id="beta", priority=50, url="https://example.com/b"),
                source(source_id="gamma", priority=0, url="https://example.com/g"),
            ]
        }
        parsed = sources.parse_template_sources(preset)
        self.assertEqual([item["source_id"] for item in parsed], ["alpha", "beta", "zeta", "gamma"])
        self.assertEqual([item["priority"] for item in parsed], [50, 50, 10, 0])
        # 边界值合法。
        self.assertEqual(sources.validate_template_sources({"data_sources": [source(priority=0)]}), [])
        self.assertEqual(sources.validate_template_sources({"data_sources": [source(priority=10000)]}), [])
        # 越界或非整数拒绝。
        for bad in (-1, 10001, "10", 1.5, True, False):
            with self.subTest(bad=bad):
                errors = sources.validate_template_sources({"data_sources": [source(priority=bad)]})
                self.assertTrue(any("priority" in item for item in errors), errors)
        self.assertEqual(
            sources.validate_template_sources({"data_sources": [source(priority="high")]}),
            ["data_sources[0]：priority 必须是 0–10000 的整数"],
        )
        # sort_sources 缺省 priority 按 0。
        rows = [
            {"source_id": "b", "priority": 1},
            {"source_id": "a", "priority": 1},
            {"source_id": "c"},
        ]
        self.assertEqual([item["source_id"] for item in sources.sort_sources(rows)], ["a", "b", "c"])

    def test_template_sources_validation_errors(self):
        self.assertTrue(sources.validate_template_sources("not-dict"))
        self.assertTrue(sources.validate_template_sources({"data_sources": "nope"}))
        self.assertTrue(sources.validate_template_sources({"data_sources": [source()] * (sources.MAX_SOURCES_PER_PROVIDER + 1)}))
        cases = [
            source(source_id="Bad Id"),
            source(kind="bogus"),
            source(url="http://api-docs.deepseek.com/pricing/"),
            source(url="file:///etc/passwd"),
            source(url="https://user:pass@example.com/pricing"),
            source(url="https://10.0.0.8/pricing"),
            source(url="https://169.254.169.254/latest/meta-data"),
            source(label=""),
            source(label="x" * (sources.MAX_LABEL_CHARS + 1)),
            source(extract_hint="x" * (sources.MAX_HINT_CHARS + 1)),
            source(extract_hint="bad\x00hint"),
            source(enabled_by_default="yes"),
        ]
        for index, item in enumerate(cases):
            with self.subTest(index=index):
                errors = sources.validate_template_sources({"data_sources": [item]})
                self.assertNotEqual(errors, [], item)
        duplicate = sources.validate_template_sources({"data_sources": [source(), source()]})
        self.assertTrue(any("重复" in item for item in duplicate))
        # 测试环境允许回环 http
        loopback = {"data_sources": [source(url="http://127.0.0.1:8765/pricing")]}
        self.assertTrue(sources.validate_template_sources(loopback))
        self.assertEqual(sources.validate_template_sources(loopback, allow_loopback=True), [])

    def test_plan_source_sync_insert_update_preserve_and_disable(self):
        existing = [
            {"source_id": "pricing", "kind": "price", "url": "https://old.example/pricing", "label": "旧名称", "extract_hint": "", "enabled": True, "origin": "template", "template_overridden": False},
            {"source_id": "overridden", "kind": "price", "url": "https://user.example/price", "label": "用户覆盖", "extract_hint": "", "enabled": False, "origin": "template", "template_overridden": True},
            {"source_id": "custom", "kind": "price", "url": "https://custom.example/price", "label": "自定义", "extract_hint": "", "enabled": True, "origin": "custom", "template_overridden": True},
            {"source_id": "gone", "kind": "changelog", "url": "https://old.example/changelog", "label": "旧日志", "extract_hint": "", "enabled": True, "origin": "template", "template_overridden": False},
            {"source_id": "gone-disabled", "kind": "changelog", "url": "https://old.example/changelog2", "label": "已停用", "extract_hint": "", "enabled": False, "origin": "template", "template_overridden": False},
        ]
        template = [
            source(label="新名称"),  # 更新模板字段，保留启用状态
            source(source_id="overridden", label="模板改不动", url="https://template.example/price"),
            source(source_id="new-source", kind="model", url="https://api-docs.deepseek.com/models", label="新模型来源", enabled_by_default=False),
        ]
        actions = sources.plan_source_sync(existing, template)
        self.assertEqual([item["source_id"] for item in actions["insert"]], ["new-source"])
        self.assertEqual(actions["insert"][0]["enabled_by_default"], False)
        self.assertEqual([item["source_id"] for item in actions["update"]], ["pricing"])
        self.assertEqual(actions["update"][0]["label"], "新名称")
        self.assertEqual([item["source_id"] for item in actions["disable"]], ["gone"])
        # 用户覆盖与自定义来源不在任何动作里
        ids = [item["source_id"] for group in actions.values() for item in group]
        self.assertNotIn("overridden", ids)
        self.assertNotIn("custom", ids)
        self.assertNotIn("gone-disabled", ids)
        # 同步变更检测含 priority（仅当现有行带 priority 字段时比较）。
        base_row = {
            "source_id": "pricing",
            "kind": "price",
            "url": "https://api-docs.deepseek.com/quick_start/pricing/",
            "label": "DeepSeek 定价",
            "extract_hint": "提取模型输入输出单价",
            "enabled": True,
            "origin": "template",
            "template_overridden": False,
        }
        unchanged = sources.plan_source_sync([{**base_row, "priority": 20}], [source(priority=20)])
        self.assertEqual(unchanged["update"], [])
        moved = sources.plan_source_sync([{**base_row, "priority": 20}], [source(priority=40)])
        self.assertEqual([item["source_id"] for item in moved["update"]], ["pricing"])
        self.assertEqual(moved["update"][0]["priority"], 40)
        # 管理库旧表没有 priority 列时（行里不带该字段），模板带非零优先级不误报变更。
        legacy = sources.plan_source_sync([base_row], [source(priority=40)])
        self.assertEqual(legacy["update"], [])
        # 新插入的来源动作带上 priority（缺省 0）。
        inserted = sources.plan_source_sync([], [source(source_id="new-source", priority=30)])
        self.assertEqual(inserted["insert"][0]["priority"], 30)
        self.assertEqual(sources.plan_source_sync([], [source(source_id="new-source")])["insert"][0]["priority"], 0)

    def test_scope_rules_and_labels(self):
        provider = {"provider_id": "deepseek", "enabled": True}
        self.assertTrue(sources.provider_tracking_scope(provider, 1, None))
        self.assertTrue(sources.provider_tracking_scope(provider, 2, True))
        self.assertFalse(sources.provider_tracking_scope(provider, 1, False))
        self.assertFalse(sources.provider_tracking_scope(provider, 0, None))
        self.assertFalse(sources.provider_tracking_scope(provider, 0, True))
        self.assertFalse(sources.provider_tracking_scope({**provider, "enabled": False}, 2, None))
        self.assertFalse(sources.provider_tracking_scope({**provider, "enabled": False}, 2, True))
        rows = [
            {"provider_id": "deepseek", "enabled": True, "enabled_endpoints": 1},
            {"provider_id": "moonshot", "enabled": True, "enabled_endpoints": 2},
            {"provider_id": "zhipu", "enabled": True, "enabled_endpoints": 0},
            {"provider_id": "disabled", "enabled": False, "enabled_endpoints": 2},
        ]
        flags = {"moonshot": {"enabled": False}, "disabled": {"enabled": True}}
        selected = sources.select_active_providers(rows, flags)
        self.assertEqual([item["provider_id"] for item in selected], ["deepseek"])
        self.assertEqual(sources.scope_status_label(provider, 1, None), "default_on")
        self.assertEqual(sources.scope_status_label(provider, 1, True), "explicit_on")
        self.assertEqual(sources.scope_status_label(provider, 1, False), "explicit_off")
        self.assertEqual(sources.scope_status_label({**provider, "enabled": False}, 1, None), "provider_disabled")
        self.assertEqual(sources.scope_status_label(provider, 0, None), "no_enabled_endpoints")


class SourceStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.admin = Path(self.tmp.name) / "admin.db"
        AuthStore(self.admin).initialize()
        self.registry = Path(self.tmp.name) / "reg.db"
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, type TEXT);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL);"
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek');"
            "INSERT INTO providers VALUES ('zhipu','智谱','ZHIPU_API_KEY',1,'custom');"
            "INSERT INTO providers VALUES ('off','停用方','OFF_API_KEY',0,'deepseek');"
            "INSERT INTO endpoints VALUES ('e1','deepseek','m','openai_chat','m','https://x', 'chat', 10, 1);"
            "INSERT INTO endpoints VALUES ('e2','deepseek','m2','openai_chat','m2','https://x','chat', 20, 0);"
            "INSERT INTO endpoints VALUES ('e3','zhipu','g','openai_chat','g','https://y','chat', 10, 1);"
            "INSERT INTO endpoints VALUES ('e4','zhipu','g2','openai_chat','g2','https://y','chat', 20, 1);"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_sync_override_custom_and_registry_scope(self):
        now = "2026-12-17T00:00:00Z"
        actions = store.sync_template_sources(
            str(self.admin), "deepseek",
            [source(), source(source_id="changelog", kind="changelog", url="https://api-docs.deepseek.com/updates/", label="日志")],
            now_iso=now,
        )
        self.assertEqual(len(actions["insert"]), 2)
        rows = store.load_tracking_sources(str(self.admin), provider_id="deepseek")
        self.assertEqual([row["source_id"] for row in rows], ["changelog", "pricing"])
        self.assertTrue(all(row["origin"] == "template" and row["enabled"] for row in rows))
        # 模板更新字段但保留启用状态
        store.sync_template_sources(
            str(self.admin), "deepseek", [source(label="更新后名称")], now_iso="2026-12-17T00:10:00Z"
        )
        row = store.load_tracking_sources(str(self.admin), provider_id="deepseek", enabled_only=True)[0]
        self.assertEqual(row["source_id"], "pricing")
        self.assertEqual(row["label"], "更新后名称")
        # 模板删除未覆盖来源 -> 停用不删行
        changelog = next(item for item in store.load_tracking_sources(str(self.admin), provider_id="deepseek") if item["source_id"] == "changelog")
        self.assertFalse(changelog["enabled"])
        # 用户覆盖后模板同步不覆盖
        overridden = store.override_source(
            str(self.admin), "deepseek", "pricing", enabled=False, label="用户改的名",
            now_iso="2026-12-17T01:00:00Z",
        )
        self.assertTrue(overridden["template_overridden"])
        self.assertFalse(overridden["enabled"])
        self.assertEqual(overridden["label"], "用户改的名")
        store.sync_template_sources(
            str(self.admin), "deepseek",
            [source(label="模板再改", url="https://api-docs.deepseek.com/new")], now_iso="2026-12-17T02:00:00Z",
        )
        after_sync = next(item for item in store.load_tracking_sources(str(self.admin), provider_id="deepseek") if item["source_id"] == "pricing")
        self.assertEqual(after_sync["label"], "用户改的名")
        self.assertFalse(after_sync["enabled"])
        self.assertEqual(after_sync["url"], "https://api-docs.deepseek.com/quick_start/pricing/")
        # 自定义来源
        custom = store.create_custom_source(
            str(self.admin), "deepseek",
            source(source_id="custom-news", kind="product", url="https://api-docs.deepseek.com/news/", label="自定义"), 
            now_iso="2026-12-17T03:00:00Z",
        )
        self.assertEqual(custom["origin"], "custom")
        self.assertTrue(custom["template_overridden"])
        self.assertTrue(custom["enabled"])
        # 模板同步不碰自定义来源
        store.sync_template_sources(str(self.admin), "deepseek", [], now_iso="2026-12-17T04:00:00Z")
        custom_after = next(item for item in store.load_tracking_sources(str(self.admin), provider_id="deepseek") if item["source_id"] == "custom-news")
        self.assertTrue(custom_after["enabled"])
        with self.assertRaises(store.TrackingValidationError):
            store.create_custom_source(str(self.admin), "deepseek", source(source_id="custom-news"), now_iso=now)
        with self.assertRaises(store.TrackingNotFound):
            store.override_source(str(self.admin), "deepseek", "no-such", enabled=False, now_iso=now)
        # 默认禁用布尔拒绝
        with self.assertRaises(store.TrackingValidationError):
            store.create_custom_source(str(self.admin), "deepseek", source(source_id="bad-flag", enabled_by_default="yes"), now_iso=now)
        # 显式开关
        store.set_provider_tracking(str(self.admin), "deepseek", False, actor="admin", now_iso=now)
        flags = store.read_tracking_providers(str(self.admin))
        self.assertFalse(flags["deepseek"]["enabled"])
        store.set_provider_tracking(str(self.admin), "deepseek", True, actor="admin", now_iso=now)
        self.assertTrue(store.read_tracking_providers(str(self.admin))["deepseek"]["enabled"])
        # 登记库读取与范围
        registry_rows = store.read_registry_providers(str(self.registry))
        by_id = {row["provider_id"]: row for row in registry_rows}
        self.assertEqual(by_id["deepseek"]["enabled_endpoints"], 1)
        self.assertEqual(by_id["zhipu"]["enabled_endpoints"], 2)
        self.assertEqual(by_id["zhipu"]["type"], "custom")
        selected = sources.select_active_providers(registry_rows, {"deepseek": {"enabled": True}, "zhipu": {"enabled": False}})
        self.assertEqual([item["provider_id"] for item in selected], ["deepseek"])
        selected_all = sources.select_active_providers(registry_rows, {})
        self.assertEqual([item["provider_id"] for item in selected_all], ["deepseek", "zhipu"])

    def test_tracking_table_definition_matches_auth_required_tables(self):
        self.assertEqual(
            sorted(store.TRACKING_TABLES),
            [
                "tracking_events", "tracking_proposal_evidence", "tracking_proposal_revisions",
                "tracking_proposals", "tracking_providers", "tracking_run_items", "tracking_runs",
                "tracking_snapshots", "tracking_sources",
            ],
        )

    def test_missing_tracking_tables_fail_closed(self):
        broken = Path(self.tmp.name) / "broken.db"
        conn = sqlite3.connect(broken)
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.commit()
        conn.close()
        with self.assertRaises(store.TrackingNotReady):
            store.load_tracking_sources(str(broken))
        with self.assertRaises(store.TrackingNotReady):
            store.read_tracking_providers(str(broken))
        with self.assertRaises(store.TrackingNotReady):
            store.read_registry_providers(str(Path(self.tmp.name) / "no-such.db"))


if __name__ == "__main__":
    unittest.main()
