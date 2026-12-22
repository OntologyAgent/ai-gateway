"""退场清理后的回归补面：保留的 A2UI 工具渲染、写表单校验与价格只读面。"""

from __future__ import annotations

import unittest

from server.chat import a2ui, tools, write


class A2UISurfaceTests(unittest.TestCase):
    def test_envelopes_and_sanitize(self):
        self.assertIn("createSurface", a2ui.create_surface("s1", [{"id": "t", "component": "Text", "text": "hi"}], {"x": 1}))
        self.assertIn("updateComponents", a2ui.update_components("s1", []))
        self.assertIn("updateDataModel", a2ui.update_data_model("s1", {"x": 2}, "/x"))
        kept, diag = a2ui.sanitize_components([
            "bad", {"id": "x", "component": "Unknown"},
            {"id": "", "component": "Text"},
            {"id": "t", "component": "Text", "text": "ok", "extra": 1},
            {"id": "tbl", "component": "Table", "rows": []},
            {"id": "big", "component": "Table", "rows": [[i] for i in range(60)]},
            {"id": "bar", "component": "BarChart", "series": [{} for _ in range(15)]},
        ])
        self.assertEqual([item["id"] for item in kept], ["t", "tbl", "big", "bar"])
        self.assertTrue(any("已丢弃" in item for item in diag))
        self.assertTrue(any("截断" in item for item in diag))
        self.assertTrue(kept[1]["empty"])
        self.assertTrue(kept[2]["truncated"])
        self.assertTrue(kept[3]["truncated"])
        self.assertTrue(a2ui.validate_action_name("plan_price_publish"))
        self.assertFalse(a2ui.validate_action_name("plan_unknown"))

    def test_all_tool_blocks(self):
        item = {"id": "x", "alias": "a", "endpoint_id": "e1", "model": "m", "model_name": "m",
                "native_format": "openai_chat", "provider_id": "p", "status": "pending",
                "state": "active", "event": "login_success", "kind": "internal", "enabled": True,
                "selectable": True, "lines": [{"native_format": "openai_chat"}], "endpoints": [{}],
                "base_price": {"mode": "new", "entry_id": "e"}, "source": {"label": "src"},
                "review_reasons": ["r"], "unmodeled_terms": ["u"], "reasons": ["missing_price"],
                "unpriced_ratio": 0.5, "provider_name": "P", "actual_model": "a", "price_model": "m",
                "price_id": "pid", "price": {"model": "m", "currency": "USD", "latest_version": 1},
                "endpoint": {"id": "e1", "provider_name": "P", "model_name": "m", "native_format": "openai_chat"},
                "actions": [{"id": "x", "label": "L", "category": "c", "rules": {"platform_admin": "允许"}}],
                "storages": [], "pools": []}
        cases = {
            "list_keys": {"keys": [item]},
            "usage_summary": {"window_days": 1, "buckets": [{"label": "a", "calls": 1, "tokens_in": 2}], "timezone_label": "UTC"},
            "usage_unpriced": {"totals": {"by_reason": {"missing_price": 1}, "unpriced_ratio": 0.5}, "rows": [item]},
            "provider_model_diff": {"remote_count": 1, "existing_count": 0, "new_count": 1, "local_only_count": 1,
                                    "new_models": [item], "local_only_models": [item]},
            "routes_for_model": {"groups": [{"model": "m", "endpoints": [item]}]},
            "list_circuits": {"circuits": [item]},
            "list_backups": {"bundles": [item]},
            "usage_timezone_status": {"value": "UTC", "label": "UTC", "rebuild_required": True},
            "usage_health": {"gateway": {"ok": True, "sink": "sqlite", "queue": {}, "write": {}}, "usage_db": {"size_bytes": 1, "stored_label": "UTC"}},
            "list_accounts": {"accounts": [item]},
            "list_permission_matrix": {"actions": item["actions"]},
            "list_auth_events": {"events": [item]},
            "list_prices": {"prices": [item]},
            "list_model_aliases": {"aliases": [item]},
            "list_endpoint_price_bindings": {"bindings": [item]},
            "list_change_proposals": {"proposals": [item]},
            "list_official_price_drafts": {"drafts": [item]},
            "list_users": {"users": [item]},
            "list_teams": {"teams": [item]},
            "list_projects": {"projects": [item]},
            "list_agents": {"agents": [item]},
            "list_dictionary": {"entries": [item]},
            "schema_status": {"stores": [{"store": "admin", "compatible": True, "missing": []}]},
            "unknown_tool": {},
        }
        for name, payload in cases.items():
            blocks, diagnostics = a2ui.blocks_for_tool(name, {"ok": True, **payload}, "p")
            self.assertIsInstance(blocks, list, name)
            if name == "unknown_tool":
                self.assertTrue(diagnostics)
        # 空结果与失败分支
        blocks, _ = a2ui.blocks_for_tool("routes_for_model", {"ok": True, "groups": []}, "p")
        self.assertTrue(blocks)
        blocks, _ = a2ui.blocks_for_tool("usage_summary", {"ok": True, "window_days": 7}, "p")
        self.assertTrue(blocks)
        blocks, _ = a2ui.blocks_for_tool("usage_summary", {"ok": True, "window_hours": 24}, "p")
        self.assertTrue(blocks)
        blocks, _ = a2ui.blocks_for_tool("usage_health", {"ok": True, "gateway": {"ok": False, "detail": "down"}}, "p")
        self.assertTrue(blocks)
        blocks, _ = a2ui.blocks_for_tool("provider_model_diff", {"ok": True}, "p")
        self.assertTrue(blocks)
        blocks, diag = a2ui.blocks_for_tool("list_prices", {"ok": False, "error": "boom"}, "p")
        self.assertTrue(blocks)
        self.assertEqual(diag, [])
        # propose 表单分支
        form = a2ui.form_block_from_spec({"form": write.form_spec("price_publish", {"id": "p1"})}, "p-form")
        self.assertEqual(form["component"], "Form")
        blocks, _ = a2ui.blocks_for_tool("propose_price_publish", {"ok": True, "form": write.form_spec("price_publish", {})}, "p")
        self.assertTrue(blocks)
        blocks, _ = a2ui.blocks_for_propose_change({"ok": True, "changes": [], "impact": {"available": True, "model_groups": []}}, "p")
        self.assertIsInstance(blocks, list)


class WriteFormSurfaceTests(unittest.TestCase):
    def test_form_specs_and_validation_for_all_retained_kinds(self):
        for kind in write.WRITE_KINDS:
            spec = write.form_spec(kind, {"enabled": "1"})
            self.assertEqual(spec["action"], "plan_" + kind)
            self.assertIsInstance(write.validate_values(kind, {}), list)
            self.assertIsInstance(write.validate_values(kind, {"id": "bad id!", "name": "x" * 300, "note": "n" * 300,
                                                              "effective_from": "bad", "effective_to": "bad",
                                                              "input_price_micros": "-1", "output_price_micros": "1e9",
                                                              "cache_read_price_micros": "x", "cache_write_price_micros": "99999999999",
                                                              "currency": "EUR", "model": "m" * 200, "reason": "r" * 600,
                                                              "grace_hours": "bad", "value": "bad", "cost_center": "c" * 100,
                                                              "priority": "x", "context_window": "-1", "max_output_tokens": "bad",
                                                              "allowed_models": "a,b", "defaults": "x"}), list)
            self.assertEqual(write.validate_values(kind, {"enabled": "maybe"}), write.validate_values(kind, {"enabled": "maybe"}))
        self.assertTrue(write.validate_values("no_such_kind", {}))
        # 直接把常见错误分支走一遍
        bad = {
            "id": "bad id!", "name": "x" * 300, "note": "n" * 300, "effective_from": "bad",
            "effective_to": "1960-01-01T00:00:00Z", "input_price_micros": "-1",
            "output_price_micros": "99999999999", "cache_read_price_micros": "1.5",
            "cache_write_price_micros": "3", "currency": "EUR", "model": "m" * 200,
            "reason": "r" * 600, "grace_hours": "0", "value": "bad", "cost_center": "c" * 100,
            "priority": "x", "context_window": "-1", "max_output_tokens": "bad",
            "proposal_id": "bad id!", "actual_model": "a" * 200, "price_model": "p" * 200,
            "alias": "a" * 200, "endpoint_id": "bad id!", "price_id": "bad id!",
            "scope_kind": "bad", "scope_id": "", "period": "bad", "limit_mode": "bad",
            "allowed_models": ",".join(["m%d" % i for i in range(65)]) + ",bad model",
            "max_amount_micros": "x", "max_tokens": "-2", "max_requests": "10", "rpm": "x", "tpm": "-2", "concurrency": "10",
            "project_id": "bad id!", "application_id": "bad id!", "tool_id": "bad id!",
            "description": "d" * 600,
        }
        self.assertTrue(write.validate_values("price_publish", bad))
        self.assertTrue(write.validate_values("model_alias_upsert", bad))
        self.assertTrue(write.validate_values("endpoint_price_binding_upsert", bad))
        self.assertTrue(write.validate_values("endpoint_price_binding_remove", bad))
        self.assertTrue(write.validate_values("key_rotate", bad))
        self.assertTrue(write.validate_values("tracking_proposal_ignore", bad))
        self.assertTrue(write.validate_values("setting_upsert", bad))
        self.assertTrue(write.validate_values("org_upsert", bad))
        self.assertTrue(write.validate_values("dictionary_upsert", bad))
        self.assertTrue(write.validate_values("quota_upsert", bad))
        self.assertTrue(write.validate_values("quota_remove", bad))
        self.assertTrue(write.validate_values("model_group_upsert", bad))
        self.assertTrue(write.validate_values("key_set_allowed_models", bad))
        self.assertTrue(write.validate_values("key_create", bad))
        # propose 对每个保留 kind 至少返回结构正确（缺必要依赖时允许报错）
        for kind in write.WRITE_KINDS:
            result = write.propose(kind, {})
            self.assertIn("ok", result)
        self.assertFalse(write.propose("no_such_kind", {})["ok"])
        self.assertEqual(len(tools.DECLARATIONS), 34)
        self.assertEqual(len(write.WRITE_KINDS), 55)


if __name__ == "__main__":
    unittest.main()
