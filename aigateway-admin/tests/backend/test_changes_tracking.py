"""M15.11：跟踪提案生命周期投影进 /api/changes 的接口测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth.store import AuthStore
from server.tracking import store as tracking_store


SECRET_URL = "https://docs.example.com/pricing?token=eviltoken987"
SECRET_SUMMARY = "新价格 token=summarysecret987 联系 owner@example.com"
SECRET_REASON = "暂不处理 password=reasonsecret987"
SECRET_ERROR = "写入失败 token=applysecret987 联系 ops@example.com"


class TrackingChangesApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        AuthStore(self.admin).initialize()
        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, "
            "source_ip TEXT, reason TEXT, result TEXT, ops_json TEXT, category TEXT, scope TEXT, "
            "detail TEXT, changes_json TEXT);"
        )
        conn.execute(
            "INSERT INTO admin_changes VALUES ('c-config-1','2026-12-18T10:00:00Z','root','127.0.0.1',"
            "'初始化接入方','applied','[{\"op\":\"provider.upsert\"}]','config','c1','配置变更','[]')"
        )
        conn.commit()
        conn.close()
        self.role = "platform_admin"
        self.ctx = {"account_id": "acc-1", "login_name": "root", "display_name": "Root", "kind": "internal"}
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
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

    def create_proposal(self, logical_key: str, *, change_type: str = "price",
                        target_op: str | None = "price.publish", title: str = "DeepSeek 价格变化",
                        summary: str = SECRET_SUMMARY, evidence: dict | None = None,
                        proposed_fields: dict | None = None) -> str:
        finding = {
            "change_type": change_type,
            "change_level": "warning",
            "logical_key": logical_key,
            "logical_key_hint": logical_key,
            "title": title,
            "summary": summary,
            "target_op": target_op,
            "proposed_fields": proposed_fields or {"marker": "usage_marker_777", "token": "payloadsecret987"},
            "effective_from": "2027-01-01T00:00:00+08:00",
            "effective_to": None,
            "confidence": 0.9,
            "requires_review": False,
            "evidence": [evidence or {"excerpt": "证据 token=excerptsecret987 owner@example.com", "url": SECRET_URL, "source_id": "pricing"}],
        }
        saved = tracking_store.persist_finding(
            str(self.admin), provider_id="deepseek", finding=finding,
            source={"source_id": "pricing", "url": SECRET_URL}, snapshot_id=None,
            observed_at="2026-12-20T01:00:00Z", now_iso="2026-12-20T01:00:00Z",
            analysis_mode="llm", analysis_model="deepseek-flash", prompt_version="tracking-v1",
        )
        return saved["proposal_id"]

    def seed_lifecycle(self) -> dict[str, str]:
        ids: dict[str, str] = {}
        # discovered + merged
        ids["price"] = self.create_proposal("lk-price", title="DeepSeek 输入价")
        tracking_store.persist_finding(
            str(self.admin), provider_id="deepseek",
            finding={
                "change_type": "price", "change_level": "warning", "logical_key": "lk-price", "logical_key_hint": "lk-price",
                "title": "DeepSeek 输入价", "summary": SECRET_SUMMARY, "target_op": "price.publish",
                "proposed_fields": {"marker": "usage_marker_777"}, "effective_from": "2027-01-01T00:00:00+08:00",
                "evidence": [{"excerpt": "合并证据 owner@example.com", "url": SECRET_URL, "source_id": "pricing"}],
            },
            source={"source_id": "pricing", "url": SECRET_URL}, snapshot_id=None,
            observed_at="2026-12-20T02:00:00Z", now_iso="2026-12-20T02:00:00Z",
            analysis_mode="llm", analysis_model="deepseek-flash", prompt_version="tracking-v1",
        )
        # ignored（价格类）
        ids["ignore"] = self.create_proposal("lk-ignore", title="忽略的调价")
        tracking_store.decide_proposal(
            str(self.admin), ids["ignore"], action="ignore", reason=SECRET_REASON,
            actor_id="acc-1", now_iso="2026-12-20T03:00:00Z",
        )
        # rejected（配置类，无 target_op）
        ids["reject"] = self.create_proposal(
            "lk-reject", change_type="other", target_op=None, title="规则回退提醒",
            summary="页面变化 token=summarysecret987",
        )
        tracking_store.decide_proposal(
            str(self.admin), ids["reject"], action="reject", reason="信息不足 token=reason2secret987",
            actor_id="acc-2", now_iso="2026-12-20T04:00:00Z",
        )
        # applied
        ids["applied"] = self.create_proposal("lk-applied", title="已生效调价")
        tracking_store.begin_proposal_applying(
            str(self.admin), ids["applied"], actor_id="acc-1", now_iso="2026-12-20T05:00:00Z",
        )
        tracking_store.finish_proposal_applying(
            str(self.admin), ids["applied"], success=True, change_id="chg-123",
            actor_id="acc-1", now_iso="2026-12-20T06:00:00Z",
        )
        # apply_failed
        ids["failed"] = self.create_proposal("lk-failed", change_type="model", target_op="endpoint.upsert", title="模型接入变更")
        tracking_store.begin_proposal_applying(
            str(self.admin), ids["failed"], actor_id="acc-1", now_iso="2026-12-20T07:00:00Z",
        )
        tracking_store.finish_proposal_applying(
            str(self.admin), ids["failed"], success=False, error=SECRET_ERROR,
            actor_id="acc-1", now_iso="2026-12-20T08:00:00Z",
        )
        return ids

    async def test_lifecycle_events_in_changes_and_filters(self) -> None:
        ids = self.seed_lifecycle()
        response = await self.client.get("/api/changes?limit=100")
        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["changes"]
        self.assertEqual(rows, sorted(rows, key=lambda r: str(r.get("ts") or ""), reverse=True))
        tracking_rows = [row for row in rows if row.get("source") == "tracking_changes"]
        self.assertGreaterEqual(len(tracking_rows), 7)
        events = {row.get("event") for row in tracking_rows}
        for expected in ("discovered", "merged", "ignored", "rejected", "applied", "apply_failed"):
            self.assertIn(expected, events)
        self.assertIn("admin_changes", {row.get("source") for row in rows})

        by_event = {}
        for row in tracking_rows:
            by_event.setdefault(row["event"], []).append(row)
            self.assertTrue(row["change_id"].startswith("tracking-"))
            self.assertEqual(row["ops"][0]["op"], "tracking." + row["event"])
            self.assertEqual(row["ops"][0]["id"], row["proposal_id"])
            self.assertIn("summary", row)
            self.assertIsNone(row["scope"])
        price_row = next(row for row in by_event["discovered"] if row["proposal_id"] == ids["price"])
        self.assertEqual(price_row["category"], "price")
        self.assertEqual(price_row["proposal_id"], ids["price"])
        self.assertEqual(price_row["result"], "pending")
        self.assertEqual(price_row["ops"][0]["op"], "tracking.discovered")
        self.assertEqual(price_row["source_url"], "https://docs.example.com/pricing?token=[已脱敏]")
        self.assertIn("证据：", price_row["detail"])
        merged_row = by_event["merged"][0]
        self.assertEqual(merged_row["proposal_id"], ids["price"])
        self.assertEqual(merged_row["category"], "price")
        ignored_row = by_event["ignored"][0]
        self.assertEqual(ignored_row["proposal_id"], ids["ignore"])
        self.assertEqual(ignored_row["result"], "rejected")
        self.assertEqual(ignored_row["actor"], "acc-1")
        self.assertIn("忽略提案", ignored_row["reason"])
        rejected_row = by_event["rejected"][0]
        self.assertEqual(rejected_row["category"], "config")  # target_op 为空 → config
        self.assertEqual(rejected_row["result"], "rejected")
        self.assertEqual(rejected_row["actor"], "acc-2")
        applied_row = by_event["applied"][0]
        self.assertEqual(applied_row["result"], "applied")
        self.assertEqual(applied_row["applied_change_id"], "chg-123")
        self.assertIn("chg-123", applied_row["reason"])
        failed_row = by_event["apply_failed"][0]
        self.assertEqual(failed_row["category"], "config")  # endpoint.upsert → config
        self.assertEqual(failed_row["result"], "failed")
        self.assertIn("生效失败", failed_row["reason"])

        # 按 category 过滤保持既有语义
        price_only = await self.client.get("/api/changes?category=price&limit=100")
        self.assertEqual(price_only.status_code, 200)
        price_rows = price_only.json()["changes"]
        self.assertTrue(all(row["category"] == "price" for row in price_rows))
        self.assertTrue(any(row["source"] == "tracking_changes" and row["proposal_id"] == ids["price"] for row in price_rows))
        config_only = await self.client.get("/api/changes?category=config&limit=100")
        config_rows = config_only.json()["changes"]
        self.assertTrue(all(row["category"] == "config" for row in config_rows))
        self.assertTrue(any(row["source"] == "tracking_changes" and row["event"] == "rejected" for row in config_rows))
        key_only = await self.client.get("/api/changes?category=key&limit=100")
        self.assertFalse(any(row["source"] == "tracking_changes" for row in key_only.json()["changes"]))

        # 响应中不出现原文敏感值、payload 字段、用量/价格明细
        blob = response.text
        for marker in (
            "summarysecret987", "reasonsecret987", "reason2secret987", "applysecret987",
            "eviltoken987", "excerptsecret987", "payloadsecret987", "usage_marker_777",
            "owner@example.com", "ops@example.com",
        ):
            self.assertNotIn(marker, blob)

        # 仅靠 limit 截断和 category 过滤后的总数仍与既有口径一致
        limited = await self.client.get("/api/changes?limit=2")
        self.assertEqual(limited.status_code, 200)
        self.assertEqual(len(limited.json()["changes"]), 2)

    async def test_audit_filter_crops_tracking_rows_for_partial_audit_roles(self) -> None:
        self.seed_lifecycle()
        self.role = "ops"
        response = await self.client.get("/api/changes?limit=100")
        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["changes"]
        self.assertTrue(all(row["category"] in ("config", "reload") for row in rows))


if __name__ == "__main__":
    unittest.main()
