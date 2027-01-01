"""#280 设计补充（7e4a4a9c，审核 8292157181）：受限 org_admin 的 key_project_id 裁剪测试。

覆盖设计文档「可见行内跨范围归属标识/来源字段展示口径」节：
- 受限 `org_admin` 仅在能证明 `key_project_id` 属查看者可见项目时保留原值（项目存在、
  所属团队存在且启用、`teams.organization_id ∈ scope.org_ids`；整组织查看含停用项目），
  其余（跨组织、团队停用、团队无组织、项目行缺失、团队缺失、非法历史值、历史 NULL）
  清空为 `null`，不返回替代占位值，列形状/顺序不变；`key_type` 不裁剪；
- 失败关闭：KEYS_DB 未配置/不存在/不可读、缺 `projects`/`teams` 表或查询失败时，
  受限角色 `key_project_id` 全部 `null`，事件请求仍 200，行集合、`total`、分页与
  既有字段不变；非受限角色不受影响；
- 列表、`by-request`、对话只读工具 `usage_events` 与共享查询 `query_usage_events` 同口径；
- 非受限角色（platform_admin / ops / internal_readonly 及按 scope 口径的 cost_admin）
  原始返回；请求声明项目 `project_id`/`project_source=request` 与 `key_project_id` 并存；
  `key_project_id` 不可作筛选/排序/分面（无侧信道）；
- 固定列输出无敏感凭据字段；A2UI 消费裁剪结果时 `null` 不追加「密钥项目」后缀。

只改测试，不改实现/设计/需求。实现基线提交 6af09cad（父 7e4a4a9c）。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth.store import AuthStore
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.usage import routes as usage_routes
from tests.backend.test_280_usage_event_identity_attribution import (
    EXPECTED_COLUMNS,
    FORBIDDEN_FIELDS,
    KEY_TYPES,
    KEY_TYPE_TEXT,
    W_FROM,
    W_TO,
)

# 事件读取面固定列里对应的原始字段（user_id/team_id/agent_id 属库内列，不在固定列输出）。
RAW_FIELDS = (
    "request_id", "ts", "org_id", "org_kind", "subject_kind", "subject_id",
    "virtual_key_id", "project_id", "project_source", "application_id",
    "application_source", "tool_id", "tool_source", "model", "status_code",
    "tokens_in", "tokens_out", "key_type", "key_project_id",
)


def _row(
    request_id: str,
    ts: str,
    *,
    org_id: str = "o1",
    org_kind: str = "internal",
    subject_kind: str = "person",
    subject_id: str = "u1",
    virtual_key_id: str | None = None,
    project_id: str | None = "p-visible",
    project_source: str | None = "key",
    application_id: str | None = None,
    application_source: str | None = None,
    tool_id: str | None = None,
    tool_source: str | None = None,
    model: str = "m1",
    status_code: int = 200,
    tokens_in: int = 10,
    tokens_out: int = 5,
    user_id: str | None = "u1",
    team_id: str | None = None,
    agent_id: str | None = None,
    key_type: str | None = "personal",
    key_project_id: str | None = None,
) -> dict:
    return {
        "request_id": request_id,
        "ts": ts,
        "org_id": org_id,
        "org_kind": org_kind,
        "subject_kind": subject_kind,
        "subject_id": subject_id,
        "virtual_key_id": virtual_key_id,
        "project_id": project_id,
        "project_source": project_source,
        "application_id": application_id,
        "application_source": application_source,
        "tool_id": tool_id,
        "tool_source": tool_source,
        "model": model,
        "status_code": status_code,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "user_id": user_id,
        "team_id": team_id,
        "agent_id": agent_id,
        "key_type": key_type,
        "key_project_id": key_project_id,
    }


# 固定窗口、固定 18 行夹具；全部在绑定组织 o1 内，便于核对受限范围行集合不变。
ROWS = [
    _row("req-personal-visible", "2026-12-10T00:00:01Z",
         virtual_key_id="k-personal-visible", key_project_id="p-visible"),
    _row("req-team-member-visible", "2026-12-10T00:00:02Z",
         virtual_key_id="k-team-member-visible", project_id="p-visible-disabled",
         team_id="tm-o1", key_type="team_member", key_project_id="p-visible-disabled"),
    _row("req-team-visible", "2026-12-10T00:00:03Z",
         subject_kind="team", subject_id="tm-o1", virtual_key_id="k-team-visible",
         user_id=None, team_id="tm-o1", key_type="team", key_project_id="p-visible"),
    _row("req-service-account-visible", "2026-12-10T00:00:04Z",
         subject_kind="team", subject_id="tm-o1", virtual_key_id="k-service-account-visible",
         user_id=None, team_id="tm-o1", key_type="service_account", key_project_id="p-visible"),
    _row("req-agent-visible", "2026-12-10T00:00:05Z",
         subject_kind="agent", subject_id="a1", virtual_key_id="k-agent-visible",
         user_id=None, agent_id="a1", key_type="agent", key_project_id="p-visible"),
    _row("req-outside-org", "2026-12-10T00:00:06Z",
         subject_kind="team", subject_id="tm-o1", virtual_key_id="k-outside-org",
         user_id=None, team_id="tm-o1", key_type="team", key_project_id="p-other-org"),
    _row("req-team-disabled", "2026-12-10T00:00:07Z",
         virtual_key_id="k-team-disabled", key_project_id="p-team-disabled"),
    _row("req-team-no-org", "2026-12-10T00:00:08Z",
         virtual_key_id="k-team-no-org", key_project_id="p-team-no-org"),
    _row("req-missing-team", "2026-12-10T00:00:09Z",
         virtual_key_id="k-missing-team", key_project_id="p-missing-team"),
    _row("req-missing-project", "2026-12-10T00:00:10Z",
         virtual_key_id="k-missing-project", key_project_id="p-ghost"),
    _row("req-invalid-value", "2026-12-10T00:00:11Z",
         virtual_key_id="k-invalid-value", key_project_id=" p-visible "),
    _row("req-legacy-null", "2026-12-10T00:00:12Z",
         virtual_key_id="k-legacy-null", key_type=None, key_project_id=None),
    _row("req-request-override-visible", "2026-12-10T00:00:13Z",
         virtual_key_id="k-override-visible", project_id="p-requested", project_source="request",
         application_id="app-key", application_source="key", tool_id="tool-key", tool_source="key",
         key_project_id="p-visible"),
    _row("req-request-override-outside", "2026-12-10T00:00:14Z",
         virtual_key_id="k-override-outside", project_id="p-requested", project_source="request",
         key_project_id="p-other-org"),
    _row("req-request-no-keyproject", "2026-12-10T00:00:15Z",
         virtual_key_id="k-request-no-keyproject", project_id="p-requested", project_source="request",
         key_project_id=None),
    _row("req-visible-other-project", "2026-12-10T00:00:16Z",
         virtual_key_id="k-visible-2", project_id="p-visible-2", key_project_id="p-visible-2"),
    _row("req-same-subject-outside", "2026-12-10T00:00:17Z",
         virtual_key_id="k-personal-outside", key_project_id="p-other-org"),
    _row("req-same-subject-unbound", "2026-12-10T00:00:18Z",
         virtual_key_id="k-personal-unbound", key_project_id=None),
]
ROWS_BY_ID = {row["request_id"]: row for row in ROWS}
# ts 严格递增，查询按 ts DESC, request_id 排序。
EXPECTED_ORDER = [row["request_id"] for row in reversed(ROWS)]

EXPECTED_ORG_ADMIN_KEY_PROJECT = {
    "req-personal-visible": "p-visible",
    "req-team-member-visible": "p-visible-disabled",
    "req-team-visible": "p-visible",
    "req-service-account-visible": "p-visible",
    "req-agent-visible": "p-visible",
    "req-outside-org": None,
    "req-team-disabled": None,
    "req-team-no-org": None,
    "req-missing-team": None,
    "req-missing-project": None,
    "req-invalid-value": None,
    "req-legacy-null": None,
    "req-request-override-visible": "p-visible",
    "req-request-override-outside": None,
    "req-request-no-keyproject": None,
    "req-visible-other-project": "p-visible-2",
    "req-same-subject-outside": None,
    "req-same-subject-unbound": None,
}

_KEYS_BASE_SQL = """
CREATE TABLE organizations (
    id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT
);
CREATE TABLE organization_memberships (
    user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
    enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
);
INSERT INTO organizations VALUES ('o1', 't1', 'internal', 1, '组织一');
INSERT INTO organizations VALUES ('o2', 't1', 'external', 1, '组织二');
INSERT INTO organization_memberships VALUES ('acc-1', 'o1', 'org_admin', 1);
"""

_KEYS_FULL_SQL = """
CREATE TABLE teams (
    id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT, enabled INTEGER
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, name TEXT, enabled INTEGER
);
INSERT INTO teams VALUES ('tm-o1', 't1', 'o1', '本组织启用团队', 1);
INSERT INTO teams VALUES ('tm-o1-off', 't1', 'o1', '本组织停用团队', 0);
INSERT INTO teams VALUES ('tm-o2', 't1', 'o2', '外部组织启用团队', 1);
INSERT INTO teams VALUES ('tm-orphan', 't1', NULL, '无组织启用团队', 1);
INSERT INTO projects VALUES ('p-visible', 't1', 'tm-o1', '可见项目', 1);
INSERT INTO projects VALUES ('p-visible-disabled', 't1', 'tm-o1', '可见但停用项目', 0);
INSERT INTO projects VALUES ('p-visible-2', 't1', 'tm-o1', '第二个可见项目', 1);
INSERT INTO projects VALUES ('p-team-disabled', 't1', 'tm-o1-off', '团队停用项目', 1);
INSERT INTO projects VALUES ('p-team-no-org', 't1', 'tm-orphan', '团队无组织项目', 1);
INSERT INTO projects VALUES ('p-other-org', 't1', 'tm-o2', '跨组织项目', 1);
INSERT INTO projects VALUES ('p-missing-team', 't1', 'tm-ghost', '团队缺失项目', 1);
"""


def _create_keys_db(path: Path, *, mode: str = "full") -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(_KEYS_BASE_SQL)
        if mode == "full":
            conn.executescript(_KEYS_FULL_SQL)
        elif mode == "bad_project_schema":
            # 表存在但缺列，模拟身份库查询失败。
            conn.executescript(
                "CREATE TABLE teams (id TEXT PRIMARY KEY);"
                "CREATE TABLE projects (id TEXT PRIMARY KEY);"
            )
        elif mode == "no_project_tables":
            pass
        else:
            raise ValueError(mode)
        conn.commit()
    finally:
        conn.close()


_USAGE_DDL = """
CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE usage_daily (
    day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
    virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER,
    calls INTEGER, failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER,
    cached_tokens INTEGER, not_captured INTEGER, last_ts TEXT, user_id TEXT, team_id TEXT, agent_id TEXT
);
CREATE TABLE usage_events (
    request_id TEXT, ts TEXT, org_id TEXT, org_kind TEXT, subject_kind TEXT,
    subject_id TEXT, virtual_key_id TEXT, project_id TEXT, application_id TEXT,
    tool_id TEXT, model TEXT, endpoint_id TEXT, status_code INTEGER,
    tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
    usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER,
    tenant_id TEXT, mcp_tool_calls INTEGER, mcp_rounds INTEGER,
    upstream_attempts INTEGER, circuit_probe TEXT,
    project_source TEXT, application_source TEXT, tool_source TEXT,
    user_id TEXT, team_id TEXT, agent_id TEXT{key_ddl}
);
CREATE TABLE rejected_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, request_id TEXT, path TEXT,
    status_code INTEGER, reason TEXT, key_prefix TEXT, source_ip TEXT, client_id TEXT,
    detail TEXT
);
"""

_INSERT_COLUMNS = [
    "request_id", "ts", "org_id", "org_kind", "subject_kind", "subject_id",
    "virtual_key_id", "project_id", "project_source", "application_id",
    "application_source", "tool_id", "tool_source", "model", "status_code",
    "tokens_in", "tokens_out", "cached_tokens", "usage_state", "latency_ms",
    "ttft_ms", "tenant_id", "mcp_tool_calls", "mcp_rounds", "upstream_attempts",
    "circuit_probe", "user_id", "team_id", "agent_id",
]


def _create_usage_db(path: Path, *, with_key_columns: bool) -> None:
    key_ddl = ", key_type TEXT, key_project_id TEXT" if with_key_columns else ""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(_USAGE_DDL.format(key_ddl=key_ddl))
        columns = _INSERT_COLUMNS + (["key_type", "key_project_id"] if with_key_columns else [])
        for row in ROWS:
            values = [
                row["request_id"], row["ts"], row["org_id"], row["org_kind"],
                row["subject_kind"], row["subject_id"], row["virtual_key_id"],
                row["project_id"], row["project_source"], row["application_id"],
                row["application_source"], row["tool_id"], row["tool_source"],
                row["model"], row["status_code"], row["tokens_in"], row["tokens_out"],
                0, "captured", 900, 120, "t1", None, None, 1, None,
                row["user_id"], row["team_id"], row["agent_id"],
            ]
            if with_key_columns:
                values.extend([row["key_type"], row["key_project_id"]])
            conn.execute(
                f"INSERT INTO usage_events ({', '.join(columns)}) "
                f"VALUES ({','.join('?' * len(columns))})",
                values,
            )
        conn.commit()
    finally:
        conn.close()


class UsageEventKeyProjectClipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.usage_new = root / "usage-new.db"
        self.usage_legacy = root / "usage-legacy.db"
        self.keys_good = root / "keys-good.db"
        self.keys_no_tables = root / "keys-no-project-tables.db"
        self.keys_bad_schema = root / "keys-bad-project-schema.db"
        self.keys_corrupt = root / "keys-corrupt-unreadable.db"
        self.keys_missing = root / "keys-missing.db"
        AuthStore(self.admin).initialize()
        _create_usage_db(self.usage_new, with_key_columns=True)
        _create_usage_db(self.usage_legacy, with_key_columns=False)
        _create_keys_db(self.keys_good, mode="full")
        _create_keys_db(self.keys_no_tables, mode="no_project_tables")
        _create_keys_db(self.keys_bad_schema, mode="bad_project_schema")
        # 不可读身份库：存在但不是 SQLite 文件（sqlite3.DatabaseError）。
        self.keys_corrupt.write_bytes(b"not a sqlite database\x00\x01")
        self.ctx = {
            "account_id": "acc-1",
            "login_name": "org-admin",
            "display_name": "Org Admin",
            "kind": "external",
            "session_id": "sess-280-clip",
            "must_change_password": False,
        }
        self.role = "org_admin"
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "USAGE_DB", str(self.usage_new)),
            mock.patch.object(main, "KEYS_DB", str(self.keys_good)),
            mock.patch.object(main, "REGISTRY_DB", str(root / "registry-missing.db")),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(
                main.catalog_governance_module,
                "estimate_usage_cost",
                return_value=None,
            ),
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

    def _params(self, **extra) -> dict:
        params = {"from": W_FROM, "to": W_TO, "limit": 200, "offset": 0}
        params.update(extra)
        return params

    async def _list(self, **extra) -> dict:
        response = await self.client.get("/api/usage/events", params=self._params(**extra))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _assert_fixed_columns(self, rows: list[dict]) -> None:
        for row in rows:
            self.assertEqual(
                list(row.keys()),
                EXPECTED_COLUMNS,
                "固定列形状与顺序不变，裁剪只改值不删列",
            )

    def _assert_row_matches_except_key_project(self, row: dict, baseline_row: dict) -> None:
        self.assertEqual(list(row.keys()), list(baseline_row.keys()))
        for column in baseline_row:
            if column == "key_project_id":
                continue
            self.assertEqual(row[column], baseline_row[column], column)

    def _assert_no_key(self, obj, needle: str) -> None:
        if isinstance(obj, dict):
            for key, value in obj.items():
                self.assertNotIn(needle, str(key))
                self._assert_no_key(value, needle)
        elif isinstance(obj, list):
            for value in obj:
                self._assert_no_key(value, needle)

    async def test_org_admin_keeps_visible_key_projects_including_disabled_project(self):
        body = await self._list()
        self.assertEqual(body["total"], len(ROWS))
        self.assertEqual([row["request_id"] for row in body["rows"]], EXPECTED_ORDER)
        self._assert_fixed_columns(body["rows"])
        rows = {row["request_id"]: row for row in body["rows"]}

        visible_cases = {
            "req-personal-visible": "p-visible",
            "req-team-member-visible": "p-visible-disabled",
            "req-team-visible": "p-visible",
            "req-service-account-visible": "p-visible",
            "req-agent-visible": "p-visible",
            "req-visible-other-project": "p-visible-2",
        }
        for request_id, expected in visible_cases.items():
            row = rows[request_id]
            self.assertEqual(row["key_project_id"], expected, f"{request_id} 可见项目应保留原值")
            raw = ROWS_BY_ID[request_id]
            for field in RAW_FIELDS:
                self.assertEqual(row[field], raw[field], f"{request_id}.{field}")

        # 五类 key_type 原样不裁剪；团队与服务账号仍靠 key_type 区分。
        self.assertEqual(
            [rows[f"req-{name.replace('_', '-')}-visible"]["key_type"] for name in KEY_TYPES],
            list(KEY_TYPES),
        )
        self.assertNotEqual(rows["req-team-visible"]["key_type"], rows["req-service-account-visible"]["key_type"])
        # 本组织启用团队下的停用项目仍保留（与项目展示口径一致）。
        self.assertEqual(rows["req-team-member-visible"]["key_project_id"], "p-visible-disabled")
        # 历史 NULL 行不猜类别、不补占位值。
        self.assertIsNone(rows["req-legacy-null"]["key_type"])
        self.assertIsNone(rows["req-legacy-null"]["key_project_id"])

    async def test_org_admin_clips_out_of_scope_disabled_missing_cross_org_and_invalid_key_projects(self):
        body = await self._list()
        self._assert_fixed_columns(body["rows"])
        rows = {row["request_id"]: row for row in body["rows"]}

        clip_cases = {
            "req-outside-org": "跨组织项目",
            "req-team-disabled": "所属团队停用",
            "req-team-no-org": "团队无组织",
            "req-missing-team": "项目所属团队缺失",
            "req-missing-project": "项目行缺失",
            "req-invalid-value": "非法历史值（空白包裹/非项目编号）",
            "req-request-override-outside": "请求声明项目行上的跨组织密钥项目",
            "req-same-subject-outside": "同主体另一把密钥的跨组织项目",
        }
        for request_id, reason in clip_cases.items():
            row = rows[request_id]
            self.assertIn("key_project_id", row, "列仍保留在固定列中")
            self.assertIsNone(row["key_project_id"], f"{request_id}（{reason}）应清空为 null")
            # 不返回替代占位串（"", "—", "redacted", "hidden", "unknown"）。
            self.assertIsInstance(row["key_project_id"], type(None))
            raw = ROWS_BY_ID[request_id]
            self.assertIsNotNone(raw["key_project_id"], f"{request_id} 夹具应带非空原始值")
            for field in RAW_FIELDS:
                if field == "key_project_id":
                    continue
                self.assertEqual(row[field], raw[field], f"{request_id}.{field} 裁剪不应改动其他字段")

        self.assertEqual(
            {request_id: row["key_project_id"] for request_id, row in rows.items()},
            EXPECTED_ORG_ADMIN_KEY_PROJECT,
        )

    async def test_org_admin_same_subject_multiple_keys_keep_or_clip_without_confusing_identity(self):
        body = await self._list()
        rows = {row["request_id"]: row for row in body["rows"]}
        keys = ("req-personal-visible", "req-same-subject-outside", "req-same-subject-unbound")
        same = [rows[request_id] for request_id in keys]
        self.assertEqual({row["subject_kind"] for row in same}, {"person"})
        self.assertEqual({row["subject_id"] for row in same}, {"u1"})
        self.assertEqual({row["org_id"] for row in same}, {"o1"})
        self.assertEqual({row["org_kind"] for row in same}, {"internal"})
        self.assertEqual({row["key_type"] for row in same}, {"personal"})
        self.assertEqual(len({row["virtual_key_id"] for row in same}), len(keys))
        self.assertEqual([row["key_project_id"] for row in same], ["p-visible", None, None])

        # 对照不受限角色原始返回：同一主体范围外/无绑定密钥项目原样可见。
        self.role = "platform_admin"
        raw_body = await self._list()
        raw_rows = {row["request_id"]: row for row in raw_body["rows"]}
        self.assertEqual(
            [raw_rows[request_id]["key_project_id"] for request_id in keys],
            ["p-visible", "p-other-org", None],
        )
        self.assertEqual(
            [raw_rows[request_id]["key_type"] for request_id in keys],
            ["personal", "personal", "personal"],
        )

    async def test_org_admin_request_declared_project_coexists_with_key_project_visibility(self):
        body = await self._list()
        rows = {row["request_id"]: row for row in body["rows"]}

        override_visible = rows["req-request-override-visible"]
        self.assertEqual(
            (override_visible["project_id"], override_visible["project_source"], override_visible["key_project_id"]),
            ("p-requested", "request", "p-visible"),
        )
        self.assertEqual(
            (override_visible["application_id"], override_visible["application_source"]),
            ("app-key", "key"),
        )
        self.assertEqual(
            (override_visible["tool_id"], override_visible["tool_source"]),
            ("tool-key", "key"),
        )

        override_outside = rows["req-request-override-outside"]
        self.assertEqual(
            (override_outside["project_id"], override_outside["project_source"], override_outside["key_project_id"]),
            ("p-requested", "request", None),
            "请求声明项目与来源不变，仅不可见密钥项目清空",
        )
        no_key = rows["req-request-no-keyproject"]
        self.assertEqual(
            (no_key["project_id"], no_key["project_source"], no_key["key_project_id"]),
            ("p-requested", "request", None),
        )

    async def test_org_admin_by_request_matches_list_for_key_project_clipping(self):
        body = await self._list()
        list_rows = {row["request_id"]: row for row in body["rows"]}
        for request_id in EXPECTED_ORDER:
            response = await self.client.get(f"/api/usage/events/by-request/{request_id}")
            self.assertEqual(response.status_code, 200, response.text)
            payload = response.json()
            event = payload["event"]
            self.assertIsNotNone(event, request_id)
            self.assertEqual(list(event.keys()), EXPECTED_COLUMNS, request_id)
            self.assertEqual(event, list_rows[request_id], f"{request_id} 列表与 by-request 同口径")
            self.assertEqual(
                event["key_project_id"],
                EXPECTED_ORG_ADMIN_KEY_PROJECT[request_id],
                request_id,
            )
            self.assertIsNone(payload["rejected"], "受限角色 by-request 不返回被拒记录（既有行为）")

    async def test_org_admin_legacy_usage_db_without_key_columns_returns_null_and_keeps_rows(self):
        with mock.patch.object(main, "USAGE_DB", str(self.usage_legacy)):
            body = await self._list()
            by_request = await self.client.get("/api/usage/events/by-request/req-team-disabled")
        self.assertEqual(body["total"], len(ROWS))
        self.assertEqual([row["request_id"] for row in body["rows"]], EXPECTED_ORDER)
        self._assert_fixed_columns(body["rows"])
        rows = {row["request_id"]: row for row in body["rows"]}
        for request_id, raw in ROWS_BY_ID.items():
            row = rows[request_id]
            self.assertIsNone(row["key_type"], "老库缺 key_type 按 null，不猜类别")
            self.assertIsNone(row["key_project_id"], "老库缺 key_project_id 按 null")
            for field in RAW_FIELDS:
                if field in ("key_type", "key_project_id"):
                    continue
                self.assertEqual(row[field], raw[field], f"{request_id}.{field}")
        self.assertEqual(by_request.status_code, 200, by_request.text)
        event = by_request.json()["event"]
        self.assertEqual(list(event.keys()), EXPECTED_COLUMNS)
        self.assertIsNone(event["key_type"])
        self.assertIsNone(event["key_project_id"])
        self.assertEqual(event["project_id"], "p-visible")

    async def test_chat_usage_events_tool_restricted_scope_clips_same_as_list(self):
        body = await self._list()
        list_rows = {row["request_id"]: row for row in body["rows"]}
        result = chat_tools.tool_usage_events(
            {"from": W_FROM, "to": W_TO, "limit": 200}, ctx=self.ctx
        )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["total"], body["total"])
        tool_rows = {row["request_id"]: row for row in result["events"]}
        self.assertEqual(set(tool_rows), set(list_rows))
        for request_id, row in tool_rows.items():
            self.assertEqual(list(row.keys()), EXPECTED_COLUMNS, request_id)
            self.assertEqual(row["key_project_id"], list_rows[request_id]["key_project_id"], request_id)
            self.assertEqual(
                row["key_project_id"],
                EXPECTED_ORG_ADMIN_KEY_PROJECT[request_id],
                request_id,
            )
            self.assertEqual(row["key_type"], list_rows[request_id]["key_type"], request_id)

    async def test_shared_query_restricted_project_limited_scope_clips_key_project_outside_scope(self):
        scope = {
            "unrestricted": False,
            "org_id": "o1",
            "org_ids": ["o1"],
            "projects": ["p-requested", "p-visible-2"],
            "scope_kind": "project",
            "role": "org_admin",
        }
        result = usage_routes.query_usage_events(
            main, scope, start=W_FROM, end=W_TO, limit=200, offset=0
        )
        rows = {row["request_id"]: row for row in result["rows"]}
        expected_rows = {
            raw["request_id"] for raw in ROWS
            if raw["project_id"] in {"p-requested", "p-visible-2"}
        }
        self.assertEqual(set(rows), expected_rows)
        self.assertEqual(result["total"], len(expected_rows))
        self.assertIsNone(
            rows["req-request-override-visible"]["key_project_id"],
            "p-visible 虽属本组织启用团队，但不在项目级范围 scope.projects 内，应清空",
        )
        self.assertIsNone(rows["req-request-override-outside"]["key_project_id"])
        self.assertIsNone(rows["req-request-no-keyproject"]["key_project_id"])
        self.assertEqual(rows["req-visible-other-project"]["key_project_id"], "p-visible-2")
        self.assertEqual(rows["req-request-override-visible"]["project_id"], "p-requested")
        self.assertEqual(rows["req-request-override-visible"]["project_source"], "request")
        self.assertEqual(rows["req-request-override-visible"]["key_type"], "personal")

    async def test_non_restricted_roles_return_raw_key_project_values(self):
        raw_map = {row["request_id"]: row["key_project_id"] for row in ROWS}
        for role in ("platform_admin", "ops", "internal_readonly"):
            self.role = role
            with self.subTest(role=role):
                body = await self._list()
                self.assertEqual(body["total"], len(ROWS))
                rows = {row["request_id"]: row for row in body["rows"]}
                self.assertEqual(
                    {request_id: row["key_project_id"] for request_id, row in rows.items()},
                    raw_map,
                )
                self._assert_fixed_columns(body["rows"])

        # cost_admin 无 usage.events.read（既有权限矩阵不变，403）；其 scope 仍为不受限，
        # 共享查询按原始值返回（设计补充“仅按 scope 口径列出”）。
        self.role = "cost_admin"
        response = await self.client.get("/api/usage/events", params=self._params())
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json().get("action"), "usage.events.read")
        scope = main.bindings_module.scope_for_ctx(main, self.ctx)
        self.assertTrue(scope.get("unrestricted"), "cost_admin 按 scope 口径不受限")
        result = usage_routes.query_usage_events(
            main, scope, start=W_FROM, end=W_TO, limit=200, offset=0
        )
        self.assertEqual(
            {row["request_id"]: row["key_project_id"] for row in result["rows"]},
            raw_map,
        )

    async def test_failure_close_missing_or_unqueryable_project_tables_nulls_key_project_keeps_rows(self):
        baseline = await self._list()
        baseline_rows = {row["request_id"]: row for row in baseline["rows"]}
        baseline_page = await self._list(limit=5, offset=5)
        self.assertTrue(
            any(row["key_project_id"] for row in baseline_rows.values()),
            "正常身份库基线应有保留的密钥项目，确保失败关闭断言不是空集对照",
        )
        for keys_path in (self.keys_no_tables, self.keys_bad_schema):
            with self.subTest(keys_db=keys_path.name), \
                 mock.patch.object(main, "KEYS_DB", str(keys_path)):
                body = await self._list()
                self.assertEqual(body["total"], baseline["total"])
                self.assertEqual([row["request_id"] for row in body["rows"]], EXPECTED_ORDER)
                self._assert_fixed_columns(body["rows"])
                for row in body["rows"]:
                    self.assertIsNone(
                        row["key_project_id"],
                        "身份库缺 projects/teams 表或查询失败时受限角色失败关闭",
                    )
                    self._assert_row_matches_except_key_project(row, baseline_rows[row["request_id"]])

                page = await self._list(limit=5, offset=5)
                self.assertEqual(page["total"], baseline_page["total"])
                self.assertEqual(
                    [row["request_id"] for row in page["rows"]],
                    [row["request_id"] for row in baseline_page["rows"]],
                )
                self.assertTrue(all(row["key_project_id"] is None for row in page["rows"]))

    async def test_failure_close_keys_db_unset_missing_or_unreadable_nulls_key_project_keeps_rows(self):
        baseline = await self._list()
        baseline_rows = {row["request_id"]: row for row in baseline["rows"]}
        baseline_page = await self._list(limit=5, offset=5)
        # 已授权且范围已解析的受限 org_admin；只让身份库的项目可见性查询不可用。
        # 真实链路里 KEYS_DB 不可用会在既有 bound_ok 检查处 403/零行（既有行为不变），
        # 此处按设计补充第 5 条验证共享读取面的失败关闭：请求仍 200，行/计数/分页不变。
        resolved_scope = {
            "unrestricted": False,
            "org_id": "o1",
            "org_ids": ["o1"],
            "projects": None,
            "scope_kind": "org",
            "role": "org_admin",
        }
        broken_cases = {
            "unset": "",
            "missing": str(self.keys_missing),
            "unreadable": str(self.keys_corrupt),
        }
        for name, keys_db in broken_cases.items():
            with self.subTest(keys_db=name), \
                 mock.patch.object(main, "KEYS_DB", keys_db), \
                 mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=resolved_scope), \
                 mock.patch.object(main.bindings_module, "bound_ok", return_value=True):
                body = await self._list()
                self.assertEqual(body["total"], baseline["total"])
                self.assertEqual([row["request_id"] for row in body["rows"]], EXPECTED_ORDER)
                self._assert_fixed_columns(body["rows"])
                for row in body["rows"]:
                    self.assertIsNone(
                        row["key_project_id"],
                        f"{name}: KEYS_DB 不可用时受限角色 key_project_id 全部置 null",
                    )
                    self._assert_row_matches_except_key_project(row, baseline_rows[row["request_id"]])

                page = await self._list(limit=5, offset=5)
                self.assertEqual(page["total"], baseline_page["total"])
                self.assertEqual(
                    [row["request_id"] for row in page["rows"]],
                    [row["request_id"] for row in baseline_page["rows"]],
                )
                self.assertTrue(all(row["key_project_id"] is None for row in page["rows"]))

                by_request = await self.client.get(
                    "/api/usage/events/by-request/req-team-member-visible"
                )
                self.assertEqual(by_request.status_code, 200, by_request.text)
                event = by_request.json()["event"]
                self.assertIsNone(event["key_project_id"])
                self._assert_row_matches_except_key_project(
                    event, baseline_rows["req-team-member-visible"]
                )

    async def test_failure_close_does_not_affect_non_restricted_role(self):
        self.role = "platform_admin"
        raw_map = {row["request_id"]: row["key_project_id"] for row in ROWS}
        baseline = await self._list()
        self.assertEqual(
            {row["request_id"]: row["key_project_id"] for row in baseline["rows"]},
            raw_map,
        )
        for keys_db in ("", str(self.keys_missing), str(self.keys_corrupt)):
            with self.subTest(keys_db=keys_db), mock.patch.object(main, "KEYS_DB", keys_db):
                body = await self._list()
                self.assertEqual(body["total"], len(ROWS))
                self.assertEqual(
                    {row["request_id"]: row["key_project_id"] for row in body["rows"]},
                    raw_map,
                )
                self._assert_fixed_columns(body["rows"])

    async def test_key_project_id_is_not_a_filter_sort_or_facet_parameter(self):
        baseline = await self._list()
        baseline_rows = baseline["rows"]

        # 未知参数（把 key_project_id 当筛选/排序/分面）被忽略，结果与默认调用一致。
        extra_params = [
            ("from", W_FROM), ("to", W_TO), ("limit", 200), ("offset", 0),
            ("key_project_id", "p-other-org"), ("key_project_id", "p-visible"),
            ("sort", "key_project_id"), ("order", "asc"), ("facet", "key_project_id"),
            ("group_by", "key_project_id"),
        ]
        response = await self.client.get("/api/usage/events", params=extra_params)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["rows"], baseline_rows, "key_project_id 不得作筛选/排序参数")
        self.assertEqual(response.json()["total"], baseline["total"])
        self.assertEqual(
            [row["request_id"] for row in baseline_rows], EXPECTED_ORDER,
            "排序仍按 ts DESC, request_id",
        )

        # project 筛选按事件 project_id，不按 key_project_id。
        visible_filter = await self._list(project="p-visible")
        expected_visible = [
            raw["request_id"] for raw in reversed(ROWS) if raw["project_id"] == "p-visible"
        ]
        self.assertEqual(
            [row["request_id"] for row in visible_filter["rows"]], expected_visible
        )
        self.assertNotIn(
            "req-request-override-visible",
            [row["request_id"] for row in visible_filter["rows"]],
            "key_project_id=p-visible 的请求声明项目行不得被 project=p-visible 筛出",
        )
        requested_filter = await self._list(project="p-requested")
        self.assertEqual(
            [row["request_id"] for row in requested_filter["rows"]],
            ["req-request-no-keyproject", "req-request-override-outside", "req-request-override-visible"],
        )
        self.assertEqual(
            {row["request_id"]: row["key_project_id"] for row in requested_filter["rows"]},
            {
                "req-request-no-keyproject": None,
                "req-request-override-outside": None,
                "req-request-override-visible": "p-visible",
            },
        )

        # 分面接口不新增 key_project_id 维度，也不泄露被裁剪的跨范围项目编号。
        facets = await self.client.get("/api/usage/facets")
        self.assertEqual(facets.status_code, 200, facets.text)
        self._assert_no_key(facets.json(), "key_project")
        self.assertNotIn("p-other-org", facets.text)

    async def test_restricted_output_has_no_sensitive_fields_and_a2ui_hides_clipped_suffix(self):
        body = await self._list()
        rows = {row["request_id"]: row for row in body["rows"]}
        by_request = await self.client.get("/api/usage/events/by-request/req-team-disabled")
        self.assertEqual(by_request.status_code, 200, by_request.text)
        chat_result = chat_tools.tool_usage_events(
            {"from": W_FROM, "to": W_TO, "limit": 200}, ctx=self.ctx
        )
        self.assertTrue(chat_result.get("ok"), chat_result)
        serialized = (
            json.dumps(body, ensure_ascii=False)
            + by_request.text
            + json.dumps(chat_result, ensure_ascii=False)
        ).lower()
        for marker in ("password", "key_hash", "authorization", "bearer", "secret", "sk-"):
            self.assertNotIn(marker, serialized, f"事件输出不得含敏感凭据字段/值：{marker}")
        for row in rows.values():
            for name in FORBIDDEN_FIELDS:
                self.assertNotIn(name, row, f"固定列不得出现 {name}")

        # A2UI 消费同一裁剪结果：null 不追加「密钥项目」，可见项目原样追加。
        a2ui_result = {
            "ok": True,
            "events": body["rows"],
            "total": body["total"],
            "failed": body["failed"],
            "rejected": body["rejected"],
            "tokens_in": body["tokens_in"],
            "tokens_out": body["tokens_out"],
            "limit": 200,
            "offset": 0,
            "returned": len(body["rows"]),
        }
        blocks, diag = chat_a2ui.blocks_for_tool("usage_events", a2ui_result, "p")
        self.assertEqual(diag, [])
        table = next(block for block in blocks if block.get("component") == "Table")
        headers = table["columns"]
        request_index = headers.index("请求编号")
        attribution_index = headers.index("归属（来源）")
        table_rows = {row[request_index]: row for row in table["rows"]}

        clipped_override = table_rows["req-request-override-outside"]
        clipped_text = clipped_override[attribution_index]
        self.assertIn("项目 p-requested（请求）", clipped_text)
        self.assertNotIn("密钥项目", clipped_text, "key_project_id 被裁剪为 null 时不追加密钥项目后缀")
        self.assertNotIn("p-other-org", " | ".join(clipped_override))
        self.assertNotIn("密钥项目", table_rows["req-team-disabled"][attribution_index])
        visible_override = table_rows["req-request-override-visible"][attribution_index]
        self.assertIn("密钥项目 p-visible", visible_override)

        # key_type 中文标签原样显示；历史空值回退既有主体。
        self.assertIn(KEY_TYPE_TEXT["team"], " | ".join(table_rows["req-team-visible"]))
        self.assertIn(
            KEY_TYPE_TEXT["service_account"],
            " | ".join(table_rows["req-service-account-visible"]),
        )
        self.assertIn(KEY_TYPE_TEXT["agent"], " | ".join(table_rows["req-agent-visible"]))
        legacy_text = " | ".join(table_rows["req-legacy-null"])
        self.assertIn("person", legacy_text)
        self.assertIn("u1", legacy_text)
        flat_table = str(table)
        for name in FORBIDDEN_FIELDS:
            self.assertNotIn(name, flat_table, f"A2UI 表不得出现 {name}")


if __name__ == "__main__":
    unittest.main()
