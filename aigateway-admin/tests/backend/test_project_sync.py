"""scripts/sync_project_status.py：把 issue 状态标签同步到 GitHub Projects 看板的「状态」字段。"""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

SYNC_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "sync_project_status.py"

_spec = importlib.util.spec_from_file_location("sync_project_status", SYNC_SCRIPT)
assert _spec is not None and _spec.loader is not None
sync_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync_mod)


def make_call(*, existing_item: bool = False, include_field: bool = True):
    calls = []

    def call(query: str, variables: dict) -> dict:
        calls.append((query, variables))
        if query == sync_mod.PROJECT_QUERY:
            project: dict = {"id": "PROJECT_1"}
            if include_field:
                project["field"] = {
                    "id": "FIELD_1",
                    "options": [{"id": f"OPT_{name}", "name": name} for name in sync_mod.STATUSES],
                }
            return {"user": {"projectV2": project}}
        if query == sync_mod.ISSUE_ITEMS_QUERY:
            items = [{"id": "ITEM_1", "project": {"id": "PROJECT_1"}}] if existing_item else []
            return {"node": {"projectItems": {"nodes": items}}}
        if query == sync_mod.ADD_ITEM_MUTATION:
            return {"addProjectV2ItemById": {"item": {"id": "ITEM_NEW"}}}
        if query == sync_mod.UPDATE_FIELD_MUTATION:
            return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": variables["itemId"]}}}
        raise AssertionError(f"unexpected query: {query}")

    return call, calls


class PickStatusLabelTests(unittest.TestCase):
    def test_picks_the_only_status_label(self) -> None:
        labels = [{"name": "需求"}, {"name": "已写测试"}, {"name": "P2"}]
        self.assertEqual(sync_mod.pick_status_label(labels), "已写测试")

    def test_returns_none_without_status_label(self) -> None:
        self.assertIsNone(sync_mod.pick_status_label([{"name": "需求"}, {"name": "P2"}]))

    def test_rejects_multiple_status_labels(self) -> None:
        with self.assertRaises(sync_mod.SyncError):
            sync_mod.pick_status_label([{"name": "开发中"}, {"name": "待测试"}])


class SyncTests(unittest.TestCase):
    def test_adds_item_and_sets_status_field(self) -> None:
        call, calls = make_call(existing_item=False)

        result = sync_mod.sync("ISSUE_NODE_1", [{"name": "需求"}, {"name": "已写测试"}], "OntologyAgent", 1, "状态", call)

        self.assertIn("已写测试", result)
        self.assertEqual([query for query, _ in calls], [
            sync_mod.PROJECT_QUERY,
            sync_mod.ISSUE_ITEMS_QUERY,
            sync_mod.ADD_ITEM_MUTATION,
            sync_mod.UPDATE_FIELD_MUTATION,
        ])
        self.assertEqual(calls[-1][1], {
            "projectId": "PROJECT_1",
            "itemId": "ITEM_NEW",
            "fieldId": "FIELD_1",
            "optionId": "OPT_已写测试",
        })

    def test_reuses_existing_project_item(self) -> None:
        call, calls = make_call(existing_item=True)

        sync_mod.sync("ISSUE_NODE_1", ["待发布"], "OntologyAgent", 1, "状态", call)

        self.assertNotIn(sync_mod.ADD_ITEM_MUTATION, [query for query, _ in calls])
        self.assertEqual(calls[-1][1]["itemId"], "ITEM_1")
        self.assertEqual(calls[-1][1]["optionId"], "OPT_待发布")

    def test_skips_issue_without_status_label(self) -> None:
        call, calls = make_call()

        result = sync_mod.sync("ISSUE_NODE_1", [{"name": "需求"}], "OntologyAgent", 1, "状态", call)

        self.assertIn("跳过", result)
        self.assertEqual(calls, [])

    def test_rejects_missing_field(self) -> None:
        call, _ = make_call(include_field=False)

        with self.assertRaises(sync_mod.SyncError):
            sync_mod.sync("ISSUE_NODE_1", ["开发中"], "OntologyAgent", 1, "状态", call)


class ReadIssueTests(unittest.TestCase):
    def test_reads_issue_from_event_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            event = Path(tmp) / "event.json"
            event.write_text(json.dumps({"issue": {"node_id": "I_1", "labels": [{"name": "开发中"}]}}), encoding="utf-8")

            node_id, labels = sync_mod.read_issue({"GITHUB_EVENT_PATH": str(event)})

        self.assertEqual(node_id, "I_1")
        self.assertEqual(labels, [{"name": "开发中"}])

    def test_env_overrides_event(self) -> None:
        node_id, labels = sync_mod.read_issue({
            "ISSUE_NODE_ID": "I_2",
            "ISSUE_LABELS": json.dumps([{"name": "已发布"}]),
        })

        self.assertEqual(node_id, "I_2")
        self.assertEqual(labels, [{"name": "已发布"}])


if __name__ == "__main__":
    unittest.main()
