"""M15.12 对话覆盖跟踪：tracking_status 读工具、tracking_run 写表单、权限裁剪与预填透传。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server.main as main
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.chat.forms import WRITE_KIND_ORDER
from server.auth import permissions as perm
from server.tracking import store as tracking_store

PRICE_URL = "https://api-docs.deepseek.com/pricing/"
MODELS_URL = "https://api-docs.deepseek.com/models/"


def price_finding(**overrides):
    item = {
        "change_type": "price",
        "change_level": "warning",
        "logical_key": "price|deepseek|secret-model",
        "title": "DeepSeek 输入价格变化",
        "logical_key_hint": "secret-model",
        "summary": "输入单价调整 token=summary-secret-1",
        "proposed_fields": {"marker": "SECRET_PROPOSED_FIELDS_98765"},
        "effective_from": "2027-01-01T00:00:00+08:00",
        "effective_to": None,
        "confidence": 0.9,
        "requires_review": False,
        "target_op": "price.publish",
        "evidence": [{"excerpt": "证据片段", "url": PRICE_URL, "source_id": "pricing"}],
    }
    item.update(overrides)
    return item


class ChatTrackingTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, type TEXT);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, enabled INTEGER NOT NULL);"
            "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER NOT NULL DEFAULT 1,"
            " default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT NOT NULL DEFAULT 'priority', sort_order INTEGER);"
            "CREATE TABLE model_group_visibility (model_group_id TEXT NOT NULL, org_id TEXT NOT NULL, PRIMARY KEY (model_group_id, org_id));"
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek');"
            "INSERT INTO endpoints VALUES ('e1','deepseek','secret-model',1);"
            "INSERT INTO model_groups VALUES ('m-alpha','Alpha 展示','原始简介',0,128000,8192,'alphabetical',7);"
            "INSERT INTO model_group_visibility VALUES ('m-alpha','org-a');"
        )
        conn.commit()
        conn.close()

        now = "2026-12-17T00:00:00Z"
        tracking_store.sync_template_sources(
            str(self.admin), "deepseek",
            [
                {"source_id": "pricing", "kind": "price", "url": PRICE_URL, "label": "DeepSeek 定价", "extract_hint": "", "enabled_by_default": True},
                {"source_id": "models", "kind": "model", "url": MODELS_URL, "label": "DeepSeek 模型", "extract_hint": "", "enabled_by_default": False},
            ],
            now_iso=now,
        )
        snapshot_id = tracking_store.save_snapshot(
            str(self.admin), provider_id="deepseek", source_id="pricing", url=PRICE_URL,
            fetched_at=now, content_hash="hash-1", raw_hash="raw-1", http_status=200,
            content_type="text/html", title="DeepSeek 定价",
            text_content="SECRET_SNAPSHOT_BODY_98765 整页原文",
            raw_body=b"SECRET_SNAPSHOT_BODY_98765", now_iso=now,
        )
        self.proposal_id = tracking_store.persist_finding(
            str(self.admin), provider_id="deepseek", finding=price_finding(),
            source={"source_id": "pricing", "url": PRICE_URL}, snapshot_id=snapshot_id,
            observed_at=now, now_iso=now, analysis_mode="llm",
            analysis_model="deepseek-flash", prompt_version="tracking-v1",
        )["proposal_id"]
        tracking_store.persist_finding(
            str(self.admin), provider_id="deepseek",
            finding=price_finding(
                logical_key="price|deepseek|second-model", change_type="other",
                target_op=None, title="第二条提醒", effective_from=None,
                proposed_fields={"marker": "SECRET_SECOND"},
            ),
            source={"source_id": "models", "url": MODELS_URL}, snapshot_id=snapshot_id,
            observed_at="2026-12-17T00:00:02Z", now_iso="2026-12-17T00:00:02Z",
            analysis_mode="rule", analysis_model=None, prompt_version=None,
        )
        tracking_store.create_run(
            str(self.admin), "tr_failed", trigger="scheduled", triggered_by="system",
            now_iso=now, provider_count=1, source_count=1,
        )
        tracking_store.add_run_item(
            str(self.admin), "tr_failed", "deepseek", "pricing", status="failed",
            http_status=502, error="timeout: token=SECRET_RUN_TOKEN_98765 owner@example.com",
        )
        tracking_store.finish_run(
            str(self.admin), "tr_failed", status="completed", changed_count=0,
            failed_count=1, analysis_mode=None, error_summary="失败摘要 token=secret-err-1", now_iso=now,
        )
        tracking_store.update_source_failure(
            str(self.admin), "deepseek", "pricing", checked_at=now,
            error="http_error: source-secret-98765 owner@example.com", http_status=502, now_iso=now,
        )
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()


class TrackingStatusToolTests(ChatTrackingTestBase):
    def test_tracking_status_summary_and_no_raw_content(self) -> None:
        result = chat_tools.dispatch("tracking_status", {"latest": 1}, "platform_admin")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["pending"]["total"], 2)
        self.assertEqual(result["pending"]["by_type"].get("price"), 1)
        self.assertEqual(len(result["latest_proposals"]), 1)
        item = result["latest_proposals"][0]
        self.assertIn(item["id"], {self.proposal_id, item["id"]})
        self.assertEqual(item["source_id"] in ("pricing", "models"), True)
        self.assertIsNotNone(item["effective_from"] if item["id"] == self.proposal_id else "ok")
        self.assertEqual(result["last_run"]["run_id"], "tr_failed")
        self.assertEqual(result["last_run"]["failed_count"], 1)
        self.assertTrue(any(row["source_id"] == "pricing" for row in result["enabled_sources"]))
        self.assertFalse(any(row["source_id"] == "models" for row in result["enabled_sources"]))
        failed = next(row for row in result["failed_sources"] if row["source_id"] == "pricing")
        self.assertIn("[已脱敏", failed["last_error"])
        self.assertEqual(len(result["recent_failures"]), 1)
        self.assertEqual(result["recent_failures"][0]["provider_id"], "deepseek")
        self.assertIn("[已脱敏", result["recent_failures"][0]["error"])

        blob = json.dumps(result, ensure_ascii=False)
        for marker in (
            "SECRET_SNAPSHOT_BODY_98765", "SECRET_PROPOSED_FIELDS_98765", "SECRET_SECOND",
            "SECRET_RUN_TOKEN_98765", "source-secret-98765", "secret-err-1", "summary-secret-1",
            "owner@example.com", "payload_json", "proposed_fields",
        ):
            self.assertNotIn(marker, blob)

        all_items = chat_tools.dispatch("tracking_status", {"latest": 5}, "platform_admin")
        self.assertEqual(len(all_items["latest_proposals"]), 2)
        price_item = next(row for row in all_items["latest_proposals"] if row["id"] == self.proposal_id)
        self.assertEqual(price_item["effective_from"], "2027-01-01T00:00:00+08:00")
        self.assertEqual(price_item["source_url"], PRICE_URL)

    def test_tracking_status_argument_validation_and_missing_tables(self) -> None:
        for bad in (0, 21, "abc", True):
            result = chat_tools.dispatch("tracking_status", {"latest": bad}, "platform_admin")
            self.assertFalse(result["ok"], bad)
            self.assertIn("latest", result["error"])
            self.assertIn("整数", result["error"])
        # 无跟踪表：中文错误而不是崩
        empty = Path(self.tmp.name) / "empty.db"
        conn = sqlite3.connect(empty)
        conn.execute("CREATE TABLE dummy (id INTEGER)")
        conn.commit()
        conn.close()
        with mock.patch.object(main, "ADMIN_DB", str(empty)):
            missing = chat_tools.dispatch("tracking_status", {}, "platform_admin")
        self.assertFalse(missing["ok"])
        self.assertIn("跟踪", missing["error"])

    def test_tracking_status_permission_roles_and_a2ui(self) -> None:
        self.assertEqual(perm.tool_action("tracking_status"), "config.read")
        reader_names = [item["function"]["name"] for item in chat_routes._tool_schemas("internal_readonly")]
        self.assertIn("tracking_status", reader_names)
        member_names = [item["function"]["name"] for item in chat_routes._tool_schemas("internal_member")]
        self.assertNotIn("tracking_status", member_names)
        allowed = chat_routes.run_tool("tracking_status", {"latest": 1}, "internal_readonly")
        self.assertTrue(allowed["ok"], allowed)
        denied = chat_routes.run_tool("tracking_status", {}, "internal_member")
        self.assertFalse(denied["ok"])
        self.assertIn("权限", denied["error"])

        blocks, diagnostics = chat_a2ui.blocks_for_tool(
            "tracking_status",
            {"ok": True, "pending": {"total": 1, "by_type": {"price": 1}}, "latest_proposals": [], "last_run": None, "failed_sources": []},
            "track",
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(blocks[0]["component"], "Text")
        self.assertIn("待处理提案 1 条", blocks[0]["text"])
        self.assertEqual(chat_a2ui._selftest(), 0)


class TrackingRunFormTests(ChatTrackingTestBase):
    def test_tracking_run_form_propose_and_validation(self) -> None:
        self.assertIn("tracking_run", WRITE_KIND_ORDER)
        self.assertIn("tracking_run", chat_write.WRITE_KINDS)
        self.assertEqual(chat_write.WRITE_KINDS["tracking_run"]["op"], "tracking.run")
        fields = chat_write.form_spec("tracking_run", chat_write.propose("tracking_run", {})["prefill"])
        self.assertEqual([field["name"] for field in fields["fields"]], ["provider_id", "source_id", "scope"])
        self.assertEqual(fields["submitLabel"], "下一步：确认运行")

        empty = chat_write.propose("tracking_run", {})
        self.assertTrue(empty["ok"], empty)
        self.assertEqual(empty["form"]["action"], "plan_tracking_run")
        self.assertIn("全量运行", empty["prefill"]["scope"])
        self.assertEqual(empty["defaults"], {})

        provider = chat_write.propose("tracking_run", {"provider_id": " deepseek "})
        self.assertTrue(provider["ok"], provider)
        self.assertEqual(provider["prefill"]["provider_id"], "deepseek")
        self.assertIn("仅运行接入方 deepseek", provider["prefill"]["scope"])
        retry = chat_write.propose("tracking_run", {"provider_id": "deepseek", "source_id": "pricing"})
        self.assertTrue(retry["ok"], retry)
        self.assertIn("仅重试接入方 deepseek 的数据源 pricing", retry["prefill"]["scope"])
        self.assertIn("provider_id", retry["prefill"])
        self.assertIn("source_id", chat_write.WRITE_KINDS["tracking_run"]["properties"])

        bad = chat_write.propose("tracking_run", {"provider_id": "Bad ID"})
        self.assertFalse(bad["ok"])
        self.assertIn("接入方编号 非法", bad["error"])
        orphan = chat_write.propose("tracking_run", {"source_id": "pricing"})
        self.assertFalse(orphan["ok"])
        self.assertIn("同时填接入方编号", orphan["error"])
        bad_source = chat_write.propose("tracking_run", {"provider_id": "deepseek", "source_id": "Bad Source"})
        self.assertFalse(bad_source["ok"])
        self.assertIn("数据源编号 非法", bad_source["error"])

        self.assertEqual(chat_write.validate_values("tracking_run", {}), [])
        self.assertEqual(chat_write.validate_values("tracking_run", {"provider_id": "deepseek", "source_id": "pricing"}), [])
        self.assertNotEqual(chat_write.validate_values("tracking_run", {"provider_id": "deep" + "X"}), [])
        self.assertNotEqual(chat_write.validate_values("tracking_run", {"source_id": "pricing"}), [])
        # 服务端表单校验已接入 propose（非法预填值直接报错）
        bad_prefill = chat_write.propose("tracking_run", {"provider_id": "bad.value"})
        self.assertFalse(bad_prefill["ok"])
        self.assertIn("errors", bad_prefill)

    def test_tracking_run_permission_and_tool_schema(self) -> None:
        self.assertEqual(perm.tool_action("propose_tracking_run"), "config.write")
        ops_names = [item["function"]["name"] for item in chat_routes._tool_schemas("ops")]
        self.assertIn("propose_tracking_run", ops_names)
        admin_names = [item["function"]["name"] for item in chat_routes._tool_schemas("platform_admin")]
        self.assertIn("propose_tracking_run", admin_names)
        for role in ("cost_admin", "internal_readonly", "internal_member"):
            names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            self.assertNotIn("propose_tracking_run", names, role)
        allowed = chat_routes.run_tool("propose_tracking_run", {"provider_id": "deepseek"}, "ops")
        self.assertTrue(allowed["ok"], allowed)
        self.assertEqual(allowed["form"]["action"], "plan_tracking_run")
        denied = chat_routes.run_tool("propose_tracking_run", {"provider_id": "deepseek"}, "internal_readonly")
        self.assertFalse(denied["ok"])

    def test_selftests_include_chat_and_a2ui(self) -> None:
        self.assertEqual(chat_routes._selftest(), 0)
        self.assertEqual(chat_write._selftest(), 0)
        self.assertEqual(chat_a2ui._selftest(), 0)
        self.assertEqual(chat_write.WRITE_KINDS["tracking_run"]["submit_label"], "下一步：确认运行")


class ProposalIdAndModelGroupPrefillTests(ChatTrackingTestBase):
    def test_price_and_rule_proposals_pass_through_explicit_proposal_id(self) -> None:
        base_price_args = {
            "id": "price-chat-x", "provider_id": "deepseek", "model": "secret-model",
            "native_format": "openai_chat", "currency": "USD", "input_price_micros": "1000000",
            "output_price_micros": "2000000", "cache_read_price_micros": "100000",
            "effective_from": "2027-01-01T00:00:00Z", "proposal_id": "tp_abc",
        }
        with mock.patch("server.chat.prefills.pricing_prefills._price_latest", return_value=(None, None)):
            price = chat_write.propose("price_publish", base_price_args)
        self.assertTrue(price["ok"], price)
        self.assertEqual(price["prefill"]["proposal_id"], "tp_abc")
        self.assertEqual(price["defaults"]["proposal_id"], "tp_abc")
        self.assertNotIn("proposal_id", [field["name"] for field in price["form"]["fields"]])
        self.assertIn("proposal_id", chat_write.WRITE_KINDS["price_publish"]["properties"])

        rule_args = {
            "id": "rule-chat-x", "provider_id": "deepseek", "model": "secret-model",
            "native_format": "openai_chat", "currency": "USD", "pricing_model_type": "rule_set",
            "rule_json": '{"include_base_price": true}', "effective_from": "2027-01-01T00:00:00Z",
            "proposal_id": "tp_rule",
        }
        with mock.patch("server.chat.prefills.pricing_prefills._rule_latest", return_value=(None, None)):
            rule = chat_write.propose("price_rule_publish", rule_args)
        self.assertTrue(rule["ok"], rule)
        self.assertEqual(rule["prefill"]["proposal_id"], "tp_rule")
        self.assertEqual(rule["defaults"]["proposal_id"], "tp_rule")
        self.assertIn("proposal_id", chat_write.WRITE_KINDS["price_rule_publish"]["properties"])

    def test_draft_branch_respects_explicit_proposal_id(self) -> None:
        draft_price = {
            "source": {"kind": "tracking_proposal", "proposal_id": "tp_draft"},
            "base_price": {
                "fields": {
                    "id": "price-draft-x", "provider_id": "deepseek", "model": "secret-model",
                    "native_format": "openai_chat", "currency": "USD", "input_price_micros": 1000000,
                    "output_price_micros": 2000000, "cache_read_price_micros": 100000,
                    "effective_from": "2027-01-01T00:00:00Z",
                }
            },
        }
        with mock.patch("server.chat.prefills.pricing_prefills._draft_prefill", return_value=(draft_price, None)):
            inferred = chat_write.propose("price_publish", {"draft_id": "d1"})
            explicit = chat_write.propose("price_publish", {"draft_id": "d1", "proposal_id": "tp_explicit"})
        self.assertTrue(inferred["ok"], inferred)
        self.assertEqual(inferred["prefill"]["proposal_id"], "tp_draft")
        self.assertTrue(explicit["ok"], explicit)
        self.assertEqual(explicit["prefill"]["proposal_id"], "tp_explicit")

        draft_rule = {
            "source": {"kind": "tracking_proposal", "proposal_id": "tp_draft_rule"},
            "rule": {
                "fields": {
                    "id": "rule-draft-x", "provider_id": "deepseek", "model": "secret-model",
                    "native_format": "openai_chat", "currency": "USD",
                    "effective_from": "2027-01-01T00:00:00Z",
                    "pricing_model_type": "rule_set", "rule_json": {"include_base_price": True},
                    "base_price_id": "price-draft-x",
                }
            },
        }
        with mock.patch("server.chat.prefills.pricing_prefills._draft_prefill", return_value=(draft_rule, None)):
            inferred_rule = chat_write.propose("price_rule_publish", {"draft_id": "r1"})
            explicit_rule = chat_write.propose("price_rule_publish", {"draft_id": "r1", "proposal_id": "tp_rule_explicit"})
        self.assertTrue(inferred_rule["ok"], inferred_rule)
        self.assertEqual(inferred_rule["prefill"]["proposal_id"], "tp_draft_rule")
        self.assertTrue(explicit_rule["ok"], explicit_rule)
        self.assertEqual(explicit_rule["prefill"]["proposal_id"], "tp_rule_explicit")

    def test_model_group_upsert_preserves_existing_fields(self) -> None:
        proposed = chat_write.propose("model_group_upsert", {"id": "m-alpha", "display_name": "Alpha 新名"})
        self.assertTrue(proposed["ok"], proposed)
        prefill = proposed["prefill"]
        self.assertEqual(prefill["display_name"], "Alpha 新名")
        self.assertEqual(prefill["description"], "原始简介")
        self.assertEqual(prefill["published"], "0")
        self.assertEqual(prefill["sort_strategy"], "alphabetical")
        self.assertEqual(prefill["sort_order"], "7")
        self.assertEqual(prefill["default_context_window"], "128000")
        self.assertEqual(prefill["default_max_output_tokens"], "8192")
        self.assertEqual(prefill["visibility_mode"], "selected")
        self.assertEqual(prefill["visible_orgs"], "org-a")
        names = [field["name"] for field in proposed["form"]["fields"]]
        for field in ("sort_order", "default_context_window", "default_max_output_tokens"):
            self.assertIn(field, names)
            self.assertIn(field, chat_write.WRITE_KINDS["model_group_upsert"]["properties"])
        self.assertEqual(chat_write.validate_values("model_group_upsert", prefill), [])
        self.assertNotEqual(
            chat_write.validate_values("model_group_upsert", {**prefill, "sort_order": "abc"}), []
        )
        self.assertNotEqual(
            chat_write.validate_values("model_group_upsert", {**prefill, "default_context_window": "-1"}), []
        )
        # 新建模型组不给三个可选字段时留空而不是报错
        fresh = chat_write.propose("model_group_upsert", {"id": "m-new"})
        self.assertTrue(fresh["ok"], fresh)
        self.assertEqual(fresh["prefill"]["sort_order"], "")
        self.assertEqual(fresh["prefill"]["default_context_window"], "")


if __name__ == "__main__":
    unittest.main()
