"""V1.2 WP5B：跟踪提案编辑 / 忽略 / 驳回 / 确认生效 / 失败恢复与对话工具单测。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.chat import routes as chat
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.auth import permissions as perm
from server.auth.store import AuthStore
from server.tracking import store, workflow
from tests.backend.confirm_fixture import require_confirm_token

PRICE_URL = "https://api-docs.deepseek.com/pricing/"
MODELS_URL = "https://api-docs.deepseek.com/models/"
EFFECTIVE = "2026-12-31T16:00:00Z"


def price_finding(**overrides):
    item = {
        "change_type": "price",
        "change_level": "warning",
        "logical_key": "price|deepseek|deepseek-v4",
        "title": "DeepSeek 输入价格变化",
        "logical_key_hint": "deepseek-v4",
        "summary": "输入单价从 0.30 调整到 0.25 美元。",
        "proposed_fields": {"id": "deepseek-v4", "input_price_micros": 250000},
        "effective_from": EFFECTIVE,
        "effective_to": None,
        "confidence": 0.9,
        "requires_review": False,
        "target_op": "price.publish",
        "evidence": [{"excerpt": "deepseek-v4 $0.25", "url": PRICE_URL, "source_id": "pricing"}],
    }
    item.update(overrides)
    return item


def model_finding(**overrides):
    item = {
        "change_type": "model",
        "change_level": "info",
        "logical_key": "model|deepseek|deepseek-v5",
        "title": "DeepSeek 新模型 deepseek-v5",
        "logical_key_hint": "deepseek-v5",
        "summary": "官网新增 deepseek-v5。",
        "proposed_fields": {
            "model_name": "deepseek-v5",
            "native_format": "openai_chat",
            "upstream_model": "deepseek-v5",
            "base_url": "https://api.deepseek.com",
        },
        "effective_from": None,
        "effective_to": None,
        "confidence": 0.8,
        "requires_review": False,
        "target_op": "endpoint.upsert",
        "evidence": [{"excerpt": "deepseek-v5", "url": MODELS_URL, "source_id": "models"}],
    }
    item.update(overrides)
    return item


def price_op(**overrides):
    op = {
        "op": "price.publish",
        "id": "deepseek-v4",
        "provider_id": "deepseek",
        "model": "deepseek-v4",
        "native_format": "openai_chat",
        "currency": "USD",
        "input_price_micros": 250000,
        "output_price_micros": 500000,
        "cache_read_price_micros": 10000,
        "effective_from": EFFECTIVE,
    }
    op.update(overrides)
    return op


class TrackingProposalTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.admin = Path(self.tmp.name) / "admin.db"
        self.registry = Path(self.tmp.name) / "reg.db"
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, type TEXT);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, enabled INTEGER NOT NULL);"
            "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek');"
            "INSERT INTO endpoints VALUES ('e1','deepseek',1);"
        )
        conn.commit()
        conn.close()
        now = "2026-12-17T00:00:00Z"
        snapshot_id = store.save_snapshot(
            str(self.admin), provider_id="deepseek", source_id="pricing", url=PRICE_URL,
            fetched_at=now, content_hash="hash-1", raw_hash="raw-1", http_status=200,
            content_type="text/html", title="DeepSeek 定价", text_content="deepseek-v4 $0.30",
            raw_body=b"deepseek-v4 $0.30", now_iso=now,
        )
        self.price_pid = store.persist_finding(
            str(self.admin), provider_id="deepseek", finding=price_finding(),
            source={"source_id": "pricing", "url": PRICE_URL}, snapshot_id=snapshot_id,
            observed_at=now, now_iso=now, analysis_mode="llm",
            analysis_model="deepseek-flash", prompt_version="tracking-v1",
        )["proposal_id"]
        self.model_pid = store.persist_finding(
            str(self.admin), provider_id="deepseek", finding=model_finding(),
            source={"source_id": "models", "url": MODELS_URL}, snapshot_id=snapshot_id,
            observed_at=now, now_iso="2026-12-17T00:00:01Z", analysis_mode="llm",
            analysis_model="deepseek-flash", prompt_version="tracking-v1",
        )["proposal_id"]
        self.role = "platform_admin"
        self.ctx = {"account_id": "acc-1", "login_name": "root", "display_name": "Root", "kind": "internal"}
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_tracking_allow_loopback", return_value=False),
            mock.patch.object(main, "_estimate_impact", return_value={"available": True, "model_groups": [], "organizations": []}),
        ]
        for patcher in self.patches:
            patcher.start()
        main._plans.clear()

    async def asyncTearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        main._plans.clear()
        self.tmp.cleanup()

    async def request(self, method: str, path: str, body=None, headers=None):
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, json=body, headers=headers)

    async def confirm_headers(self, kind: str, target: str, params: dict | None = None) -> dict[str, str]:
        response = await self.request(
            "POST", "/api/confirm/preview",
            {"kind": kind, "target": target, "params": params or {}},
        )
        return {"X-Confirm-Token": require_confirm_token(response, kind, target)}

    async def plan_with_mock(self, ops, proposal_id, report=None, status=200):
        if report is None:
            report = {
                "ok": True, "errors": [], "reload_required": False,
                "changes": [
                    {"op": op.get("op"), "id": op.get("id") or op.get("key") or ""}
                    for op in ops if isinstance(op, dict)
                ],
            }
        impact = {
            "available": True, "reason": None, "model_groups": [], "organizations": [],
            "keys": 0, "calls": 0, "window_days": 30,
        }
        with mock.patch.object(main.pricing_service, "plan_price_change", return_value=(0, report, "")), \
             mock.patch.object(main, "_estimate_impact", return_value=impact):
            response = await self.request(
                "POST", "/api/change/plan", {"ops": ops, "reason": "确认跟踪提案", "proposal_id": proposal_id}
            )
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    async def test_edit_ignore_reject_permissions_and_validation(self):
        response = await self.request(
            "PATCH",
            "/api/tracking/proposals/" + self.price_pid,
            {
                "title": "修正后的标题",
                "summary": "修正后的摘要",
                "proposed_fields": {"id": "deepseek-v4", "input_price_micros": 250000},
                "requires_review": True,
                "effective_from": "2027-01-01T08:00:00+08:00",
                "effective_to": "2027-06-01T00:00:00Z",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["proposal"]["title"], "修正后的标题")
        self.assertEqual(data["proposal"]["effective_from"], "2027-01-01T00:00:00Z")
        self.assertTrue(data["proposal"]["payload"]["requires_review"])
        self.assertEqual(data["revisions"][0]["reason"], "manual_edit")
        self.assertEqual(data["events"][0]["event"], "edited")

        # 价格类提案需要 price.write：运维（无价格写）被拒
        self.role = "ops"
        response = await self.request("PATCH", "/api/tracking/proposals/" + self.price_pid, {"title": "运营改价"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["action"], "price.write")
        # 模型类提案需要 config.write：成本管理员（无配置写）被拒
        self.role = "cost_admin"
        response = await self.request("PATCH", "/api/tracking/proposals/" + self.model_pid, {"title": "成本改模型"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["action"], "config.write")
        # 运维可以改模型提案
        self.role = "ops"
        response = await self.request("PATCH", "/api/tracking/proposals/" + self.model_pid, {"title": "运维改模型"})
        self.assertEqual(response.status_code, 200, response.text)

        self.role = "platform_admin"
        for body in (
            {},
            {"foo": 1},
            {"title": ""},
            {"title": "x" * 201},
            {"summary": 123},
            {"requires_review": "yes"},
            {"proposed_fields": [1, 2]},
            {"effective_from": "2027-01-01 00:00:00"},
            {"effective_to": "2020-01-01T00:00:00Z"},
        ):
            response = await self.request("PATCH", "/api/tracking/proposals/" + self.price_pid, body)
            self.assertEqual(response.status_code, 422, (body, response.text))

        # 忽略与驳回必须带理由，按类型判权
        self.role = "cost_admin"
        response = await self.request(
            "POST", "/api/tracking/proposals/" + self.price_pid + "/ignore", {"reason": ""}
        )
        self.assertEqual(response.status_code, 422, response.text)
        ignore_body = {"reason": "不采纳该价格"}
        response = await self.request(
            "POST", "/api/tracking/proposals/" + self.price_pid + "/ignore", ignore_body,
            headers=await self.confirm_headers("tracking_proposal_ignore", self.price_pid, ignore_body),
        )
        self.assertEqual(response.status_code, 200, response.text)
        ignored = response.json()
        self.assertEqual(ignored["proposal"]["status"], "ignored")
        self.assertEqual(ignored["proposal"]["decided_by"], "acc-1")
        self.assertEqual(ignored["proposal"]["decision_reason"], "不采纳该价格")
        self.assertEqual(ignored["events"][0]["event"], "ignored")
        again_body = {"reason": "再次忽略"}
        response = await self.request(
            "POST", "/api/tracking/proposals/" + self.price_pid + "/ignore", again_body,
            headers=await self.confirm_headers("tracking_proposal_ignore", self.price_pid, again_body),
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"], "tracking_proposal_not_pending")
        response = await self.request("PATCH", "/api/tracking/proposals/" + self.price_pid, {"title": "已忽略"})
        self.assertEqual(response.status_code, 409, response.text)

        self.role = "ops"
        reject_body = {"reason": "误报"}
        response = await self.request(
            "POST", "/api/tracking/proposals/" + self.model_pid + "/reject", reject_body,
            headers=await self.confirm_headers("tracking_proposal_reject", self.model_pid, reject_body),
        )
        self.assertEqual(response.status_code, 200, response.text)
        rejected = response.json()
        self.assertEqual(rejected["proposal"]["status"], "rejected")
        self.assertEqual(rejected["events"][0]["event"], "rejected")
        repeat_body = {"reason": "重复"}
        response = await self.request(
            "POST", "/api/tracking/proposals/" + self.model_pid + "/reject", repeat_body,
            headers=await self.confirm_headers("tracking_proposal_reject", self.model_pid, repeat_body),
        )
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.request("POST", "/api/tracking/proposals/tp_missing/reject", {"reason": "不存在"})
        self.assertEqual(response.status_code, 404, response.text)

    async def test_plan_proposal_consistency_and_apply_success(self):
        # 缺少目标操作
        response = await self.request(
            "POST",
            "/api/change/plan",
            {"ops": [price_op(op="price_rule.publish")], "reason": "错配", "proposal_id": self.price_pid},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["error"], "tracking_proposal_mismatch")
        # 接入方不一致
        response = await self.request(
            "POST",
            "/api/change/plan",
            {"ops": [price_op(provider_id="openai")], "reason": "错配", "proposal_id": self.price_pid},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("接入方", response.json()["detail"])
        # 生效开始时间不一致
        response = await self.request(
            "POST",
            "/api/change/plan",
            {"ops": [price_op(effective_from="2027-02-01T00:00:00Z")], "reason": "错配", "proposal_id": self.price_pid},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("生效开始时间", response.json()["detail"])
        # 提案编号非法
        response = await self.request(
            "POST", "/api/change/plan", {"ops": [price_op()], "reason": "错配", "proposal_id": "bad id!"}
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["error"], "invalid_proposal_id")

        planned = await self.plan_with_mock([price_op()], self.price_pid)
        self.assertEqual(planned["proposal"]["id"], self.price_pid)
        token = planned["change_token"]
        self.assertTrue(token)
        self.assertEqual(main._plans[token]["doc"]["proposal_id"], self.price_pid)
        self.assertEqual(store.get_proposal(str(self.admin), self.price_pid)["proposal"]["status"], "pending")

        report = {"ok": True, "errors": [], "reload_required": False, "changes": []}
        with mock.patch.object(main, "_sensitive_ops", return_value=[]), mock.patch.object(
            main.pricing_service, "apply_price_change", return_value=(0, report, "")
        ):
            response = await self.request("POST", "/api/change/apply", {"change_token": token})
        self.assertEqual(response.status_code, 200, response.text)
        applied = response.json()
        self.assertEqual(applied["proposal"]["id"], self.price_pid)
        self.assertEqual(applied["proposal"]["status"], "applied")
        self.assertEqual(applied["proposal"]["applied_change_id"], applied["change_id"])
        detail = store.get_proposal(str(self.admin), self.price_pid)
        self.assertEqual(detail["proposal"]["status"], "applied")
        self.assertEqual(detail["events"][0]["event"], "applied")
        self.assertIn("applying", [item["event"] for item in detail["events"]])
        # 已生效提案不能再计划
        response = await self.request(
            "POST",
            "/api/change/plan",
            {"ops": [price_op()], "reason": "重复确认", "proposal_id": self.price_pid},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"], "tracking_proposal_not_pending")

    async def test_apply_failure_restores_pending(self):
        planned = await self.plan_with_mock([price_op()], self.price_pid)
        token = planned["change_token"]
        report = {"ok": False, "errors": ["生效期重叠"], "reload_required": False}
        with mock.patch.object(main, "_sensitive_ops", return_value=[]), mock.patch.object(
            main.pricing_service, "apply_price_change", return_value=(2, report, "被拒绝")
        ):
            response = await self.request("POST", "/api/change/apply", {"change_token": token})
        self.assertEqual(response.status_code, 422, response.text)
        body = response.json()
        self.assertEqual(body["proposal"]["status"], "pending")
        detail = store.get_proposal(str(self.admin), self.price_pid)
        self.assertEqual(detail["proposal"]["status"], "pending")
        self.assertEqual(detail["events"][0]["event"], "apply_failed")
        self.assertIn("生效期重叠", detail["events"][0]["detail_json"]["error"])

    async def test_apply_failure_merges_into_new_pending(self):
        planned = await self.plan_with_mock([price_op()], self.price_pid)
        token = planned["change_token"]
        report = {"ok": False, "errors": ["发布失败"], "reload_required": False}
        created = {}

        def fail_and_create(*args, **kwargs):
            saved = store.persist_finding(
                str(self.admin), provider_id="deepseek",
                finding=price_finding(title="更新后的价格变化", summary="再次抓取到变化"),
                source={"source_id": "pricing", "url": PRICE_URL}, snapshot_id=None,
                observed_at="2026-12-17T01:00:00Z", now_iso="2026-12-17T01:00:00Z",
                analysis_mode="llm", analysis_model="deepseek-flash", prompt_version="tracking-v1",
            )
            created.update(saved)
            return (2, report, "发布失败")

        with mock.patch.object(main, "_sensitive_ops", return_value=[]), mock.patch.object(
            main.pricing_service, "apply_price_change", side_effect=fail_and_create
        ):
            response = await self.request("POST", "/api/change/apply", {"change_token": token})
        self.assertEqual(response.status_code, 422, response.text)
        body = response.json()
        self.assertEqual(body["proposal"]["status"], "stale")
        new_id = created["proposal_id"]
        self.assertFalse(created["merged"])
        new_detail = store.get_proposal(str(self.admin), new_id)
        self.assertEqual(new_detail["proposal"]["status"], "pending")
        self.assertEqual(new_detail["proposal"]["merge_count"], 2)
        self.assertGreaterEqual(len(new_detail["evidence"]), 2)
        self.assertIn("merge_after_failed_apply", [item["reason"] for item in new_detail["revisions"]])
        old_detail = store.get_proposal(str(self.admin), self.price_pid)
        self.assertEqual(old_detail["proposal"]["status"], "stale")
        self.assertIn(new_id, old_detail["proposal"]["decision_reason"])

    async def test_apply_conflict_when_proposal_already_applying(self):
        planned = await self.plan_with_mock([price_op()], self.price_pid)
        token = planned["change_token"]
        store.begin_proposal_applying(str(self.admin), self.price_pid, actor_id="acc-1")
        with mock.patch.object(main, "_sensitive_ops", return_value=[]):
            response = await self.request("POST", "/api/change/apply", {"change_token": token})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"], "tracking_proposal_not_pending")
        self.assertEqual(store.get_proposal(str(self.admin), self.price_pid)["proposal"]["status"], "applying")

    async def test_workflow_validation_pure(self):
        proposal = store.get_proposal(str(self.admin), self.price_pid)["proposal"]
        model = store.get_proposal(str(self.admin), self.model_pid)["proposal"]
        self.assertIsNone(workflow.validate_plan_proposal(proposal, [price_op()]))
        self.assertEqual(workflow.validate_plan_proposal({**proposal, "status": "applying"}, [price_op()])[:2], (409, "tracking_proposal_not_pending"))
        other = {**proposal, "change_type": "other", "target_op": None}
        self.assertEqual(workflow.validate_plan_proposal(other, [price_op()])[:2], (422, "tracking_proposal_not_actionable"))
        no_effective = {**proposal, "effective_from": None}
        self.assertEqual(workflow.validate_plan_proposal(no_effective, [price_op()])[:2], (422, "tracking_proposal_mismatch"))
        self.assertEqual(workflow.validate_plan_proposal(proposal, [price_op(), {"op": "endpoint.upsert"}])[:2], (422, "tracking_proposal_mismatch"))
        model_ops = [{"op": "endpoint.upsert", "id": "ep1", "provider_id": "deepseek", "model_name": "deepseek-v5"}]
        self.assertIsNone(workflow.validate_plan_proposal(model, model_ops))
        self.assertEqual(workflow.validate_plan_proposal(model, [price_op()])[:2], (422, "tracking_proposal_mismatch"))
        self.assertEqual(workflow.proposal_action(proposal), "price.write")
        self.assertEqual(workflow.proposal_action(model), "config.write")

    async def test_chat_tools_and_dynamic_permissions(self):
        result = chat_tools.dispatch("list_change_proposals", {"status": "pending"}, "platform_admin")
        self.assertTrue(result["ok"], result)
        ids = {item["id"] for item in result["proposals"]}
        self.assertIn(self.price_pid, ids)
        self.assertIn(self.model_pid, ids)
        first = next(item for item in result["proposals"] if item["id"] == self.price_pid)
        self.assertEqual(first["evidence_urls"], [PRICE_URL])
        self.assertNotIn("payload_json", first)
        self.assertNotIn("excerpt", first)
        self.assertFalse(chat_tools.dispatch("list_change_proposals", {"status": "bogus"})["ok"])

        self.assertTrue(chat._tool_allowed("cost_admin", "propose_tracking_proposal_ignore", {"proposal_id": self.price_pid}))
        self.assertFalse(chat._tool_allowed("ops", "propose_tracking_proposal_ignore", {"proposal_id": self.price_pid}))
        self.assertTrue(chat._tool_allowed("ops", "propose_tracking_proposal_reject", {"proposal_id": self.model_pid}))
        self.assertFalse(chat._tool_allowed("cost_admin", "propose_tracking_proposal_reject", {"proposal_id": self.model_pid}))
        self.assertFalse(chat._tool_allowed("internal_readonly", "propose_tracking_proposal_ignore", {"proposal_id": self.price_pid}))
        for role in ("platform_admin", "ops", "cost_admin"):
            names = [item["function"]["name"] for item in chat._tool_schemas(role)]
            self.assertIn("list_change_proposals", names, role)
            self.assertIn("propose_tracking_proposal_ignore", names, role)
            self.assertIn("propose_tracking_proposal_reject", names, role)
        viewer_names = [item["function"]["name"] for item in chat._tool_schemas("internal_readonly")]
        self.assertIn("list_change_proposals", viewer_names)
        self.assertNotIn("propose_tracking_proposal_ignore", viewer_names)

        self.assertEqual(perm.tool_action("propose_tracking_proposal_ignore"), "config.write")
        self.assertEqual(perm.classify_route("PATCH", "/api/tracking/proposals/tp_1"), ("dynamic", None))
        self.assertEqual(perm.classify_route("POST", "/api/tracking/proposals/tp_1/ignore"), ("dynamic", None))
        self.assertEqual(perm.classify_route("POST", "/api/tracking/proposals/tp_1/reject"), ("dynamic", None))

        self.assertNotEqual(chat_write.validate_values("tracking_proposal_ignore", {"proposal_id": "bad id!", "reason": "x"}), [])
        self.assertNotEqual(chat_write.validate_values("tracking_proposal_reject", {"proposal_id": self.price_pid, "reason": "长" * 501}), [])
        self.assertEqual(chat_write.validate_values("tracking_proposal_ignore", {"proposal_id": self.price_pid, "reason": "不采纳"}), [])
        proposed = chat_write.propose("tracking_proposal_ignore", {"proposal_id": self.price_pid, "reason": "不采纳"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["form"]["action"], "plan_tracking_proposal_ignore")
        self.assertEqual(proposed["prefill"]["title"], "DeepSeek 输入价格变化")
        self.assertEqual(proposed["prefill"]["status"], "pending")
        rejected = chat_write.propose("tracking_proposal_reject", {"proposal_id": "tp_missing", "reason": "误报"})
        self.assertFalse(rejected["ok"])
        self.assertIn("找不到跟踪提案", rejected["error"])


if __name__ == "__main__":
    unittest.main()
