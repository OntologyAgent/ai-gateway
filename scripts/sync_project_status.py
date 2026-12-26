#!/usr/bin/env python3
"""把 GitHub issue 的状态标签同步到 GitHub Projects 看板的「状态」单选字段。

issue 上的状态标签是唯一事实来源；看板字段只是投影。由 .github/workflows/project-status-sync.yml
在 issue 事件上调用，也可以手工跑（设置 GH_TOKEN / ISSUE_NODE_ID / ISSUE_LABELS）。

环境变量：
  GH_TOKEN              带 project 写权限的令牌（Actions 里来自 secret PROJECT_TOKEN）
  PROJECT_OWNER         项目所属账号或组织，如 OntologyAgent
  PROJECT_NUMBER        项目编号，如 1
  PROJECT_STATUS_FIELD  看板上的单选字段名，默认「Status」
  GITHUB_EVENT_PATH     Actions 事件 JSON 路径（自动读取 issue.node_id 与 issue.labels）
  ISSUE_NODE_ID         手工指定 issue node_id（覆盖事件）
  ISSUE_LABELS          手工指定标签 JSON 数组（覆盖事件）

只用标准库。没有状态标签时跳过；出现多个状态标签时报错，不猜。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

API_URL = "https://api.github.com/graphql"
TAG = "[project-sync]"
STATUSES = ("规划中", "已写故事", "已设计", "已写测试", "开发中", "待测试", "UAT 中", "待发布", "已发布")

PROJECT_QUERY = """
query($owner: String!, $number: Int!, $field: String!) {
  user(login: $owner) {
    projectV2(number: $number) {
      id
      field(name: $field) {
        ... on ProjectV2SingleSelectField {
          id
          options { id name }
        }
      }
    }
  }
}
"""

ISSUE_ITEMS_QUERY = """
query($issueId: ID!) {
  node(id: $issueId) {
    ... on Issue {
      projectItems(first: 50) {
        nodes { id project { id } }
      }
    }
  }
}
"""

ADD_ITEM_MUTATION = """
mutation($projectId: ID!, $contentId: ID!) {
  addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {
    item { id }
  }
}
"""

UPDATE_FIELD_MUTATION = """
mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
  updateProjectV2ItemFieldValue(input: {
    projectId: $projectId
    itemId: $itemId
    fieldId: $fieldId
    value: {singleSelectOptionId: $optionId}
  }) {
    projectV2Item { id }
  }
}
"""


class SyncError(Exception):
    """入参、issue 标签或 GitHub 返回不符合预期。"""


def pick_status_label(labels: list) -> str | None:
    """从 issue 标签里挑出唯一的状态标签；没有返回 None，多于一个报错。"""
    names = [label.get("name") if isinstance(label, dict) else str(label) for label in labels]
    found = [status for status in STATUSES if status in names]
    if len(found) > 1:
        raise SyncError(f"issue 上有多个状态标签：{'、'.join(found)}；同一时间只能留一个")
    return found[0] if found else None


def graphql(token: str, query: str, variables: dict) -> dict:
    body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    request = urllib.request.Request(
        API_URL,
        data=body,
        headers={
            "Authorization": f"bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "ai-gateway-project-sync",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise SyncError(f"GitHub GraphQL 请求失败：HTTP {exc.code} {detail}") from None
    except urllib.error.URLError as exc:
        raise SyncError(f"GitHub GraphQL 连不上：{exc.reason}") from None
    if payload.get("errors"):
        messages = "; ".join(str(err.get("message", "")) for err in payload["errors"])
        raise SyncError(f"GitHub GraphQL 返回错误：{messages}")
    return payload["data"]


def sync(issue_node_id: str, labels: list, owner: str, number: int, field_name: str, call) -> str:
    """把 issue 的状态标签写到看板字段。call(query, variables) 返回 data。"""
    status = pick_status_label(labels)
    if status is None:
        return "跳过：issue 没有状态标签"
    if not issue_node_id:
        raise SyncError("缺少 issue node_id")

    data = call(PROJECT_QUERY, {"owner": owner, "number": number, "field": field_name})
    project = (data.get("user") or {}).get("projectV2")
    if not project:
        raise SyncError(f"找不到项目：{owner} 的 #{number}")
    field = project.get("field") or {}
    option_ids = {option["name"]: option["id"] for option in field.get("options") or []}
    if not field.get("id") or status not in option_ids:
        raise SyncError(f"项目里找不到单选字段「{field_name}」的选项「{status}」")

    data = call(ISSUE_ITEMS_QUERY, {"issueId": issue_node_id})
    items = (((data.get("node") or {}).get("projectItems") or {}).get("nodes")) or []
    item_id = next(
        (item["id"] for item in items if (item.get("project") or {}).get("id") == project["id"]),
        None,
    )
    if item_id is None:
        data = call(ADD_ITEM_MUTATION, {"projectId": project["id"], "contentId": issue_node_id})
        item_id = data["addProjectV2ItemById"]["item"]["id"]

    call(
        UPDATE_FIELD_MUTATION,
        {
            "projectId": project["id"],
            "itemId": item_id,
            "fieldId": field["id"],
            "optionId": option_ids[status],
        },
    )
    return f"已同步：{field_name} = {status}"


def read_issue(env: dict) -> tuple[str, list]:
    issue = {}
    event_path = env.get("GITHUB_EVENT_PATH")
    if event_path and Path(event_path).is_file():
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        issue = event.get("issue") or {}
    node_id = env.get("ISSUE_NODE_ID") or issue.get("node_id") or ""
    labels = json.loads(env["ISSUE_LABELS"]) if env.get("ISSUE_LABELS") else (issue.get("labels") or [])
    return node_id, labels


def main() -> int:
    env = dict(os.environ)
    try:
        token = env.get("GH_TOKEN") or ""
        owner = env.get("PROJECT_OWNER") or ""
        number_raw = env.get("PROJECT_NUMBER") or ""
        field_name = env.get("PROJECT_STATUS_FIELD") or "Status"
        if not token or not owner or not number_raw:
            raise SyncError("缺少 GH_TOKEN / PROJECT_OWNER / PROJECT_NUMBER")
        try:
            number = int(number_raw)
        except ValueError:
            raise SyncError(f"PROJECT_NUMBER 不是整数：{number_raw!r}") from None
        issue_node_id, labels = read_issue(env)
        result = sync(
            issue_node_id,
            labels,
            owner,
            number,
            field_name,
            lambda query, variables: graphql(token, query, variables),
        )
    except SyncError as exc:
        print(f"{TAG} {exc}", file=sys.stderr)
        return 2
    print(f"{TAG} {result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
