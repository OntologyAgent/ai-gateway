"""议题 #247：在列表里看清每把密钥（页面列表/详情、对话 list_keys 与 A2UI 同一口径）。

测试方案：docs/test/247-在列表里看清每把密钥.md；
设计：docs/design/247-在列表里看清每把密钥.md（故事修订复审 PASS 8309320754 / 状态 8309322890；
设计审核复审 PASS 8309488745 / 状态 8309496932；产品总监确认 C-1 至 C-12 8309135450, 清单 8309111386）。

本文件只写测试、夹具与断言，不改产品实现。契约来源（设计定稿）：

- AC-1 展示与字段：页面 GET /api/keys 与 GET /api/keys/{key_id} 字段名、顺序、形状沿用现状
  （列表与详情单行字段同集合同顺序），usage.available 时行内追加 last_used_at / month_calls /
  month_tokens_in / month_tokens_out，否则不带；五类归属（personal/team_member/team/service_account/agent）、
  启用中/已封禁/已吊销/已过期与 #250 文案；有/无别名备注、有/无到期、有/无前缀（旧密钥无前缀只显示 id）；
  响应无 key_hash、明文、导出（/api/keys?format=csv 仍为同一 JSON）；对话 list_keys 行内向后兼容追加
  created_at / key_alias / note（库有列才带，缺列不带，与 expires_at 同口径），既有字段相对顺序、白名单、
  50 条上限、total、截断提示、工具名、筛选入参不变，不新增 org_name、不返回 allowed_models；A2UI 表格新列
  顺序：密钥（前缀…（别名）/无别名 前缀…/无前缀 id）、归属类型与对象、状态、近况、创建时间、到期、默认归属、
  备注（末列，空值「—」，接口值不截断）；创建时间/到期显示接口原值，缺列分别「库缺创建时间列」/「库缺到期列」；
  详情旧库缺 default_* 可选列返回 200 且三键 null（与 #551 C-4 同口径）；缺 organizations.name 省略 org_name
  键（#551 C-3）、缺 users.name 时 subject_name 按 display_name → login_name → id 回退（#551 C-5）。
- AC-2 用量口径与降级：本月用量按登记库 usage.day_offset 统计时区自然月聚合，调用次数含全部状态码（失败与被拒
  计入 calls，令牌按实际）；近 N 天最近一次调用时间取近 N 天（N = usage.window_days，默认 30）窗口内
  MAX(last_ts)，含失败/被拒，窗口外不纳入；用量库未接 / 未建表 / 时区待重建 / 不可读 → usage.available=false
  + reason，列表与详情 200、对话不带近况字段、A2UI 写「算不出来」，不伪装 0；可见密钥 > 500 把跳过近况查询，
  reason=too_many_keys_for_usage_lookup，列表完整返回、对话 50 条/total/截断提示；密钥库未配置/不可读仍 503、
  对话 ok:false 可读原因。
- AC-3 角色、范围、旧库与回归：平台超管/内部只读与绑定组织管理员/组织成员/内部成员字段顺序与列集合一致；
  绑定角色只见可见行、范围外团队/项目/默认项目/团队主体 subject_id/subject_name 清空、user_id/agent_id 保留、
  可见组织 org_name 保留；跨范围详情与不存在同 404 key_not_found；无权限 403 无数据；旧库缺必需表/列 503
  identity_model_not_ready + admin migrate --keys 提示（对话 ok:false 同提示）；缺可选列 expires_at/blocked/
  key_prefix/created_at/note/key_alias/default_* 照常读取、不带对应键、缺省状态不产出；#250 状态筛选与文案、
  #270 已封禁/已吊销文案、权限矩阵与接口路径不变；只读不写库不写审计。

常量口径：
- USAGE_LOOKUP_MAX = 500：设计第五节定稿上限（server/core/key_status.py::_KEY_USAGE_LOOKUP_MAX），设计修订时同步。
- CHAT_LIMIT = 50：设计第一/三/五节定稿与既有 list_keys 上限，设计修订时同步。
- KEY_STATUSES 全量来自实现常量 server.core.key_status.KEY_STATUSES，不在此另抄全集数量，避免漂移。

夹具全部为临时 SQLite（PortalTestBase 的 TemporaryDirectory 自清）与明显测试哨兵；时间一律相对
datetime.now(timezone.utc) 生成（到期用 now-3 天/now+30 天，初始创建时间用 now 减小时，不写死绝对日期）；
统计时区样本按 reporting offset +08:00 相对当前日期构造，覆盖跨自然月/跨日/窗口边界；不启动服务、
不监听固定端口、不读 .local/ 或 keys/。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import server.main as main
from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.core import key_status as key_status_mod
from tests.backend.portal_fixture import PASSWORD, PortalTestBase

HASH_SENTINEL = "SENTINEL-HASH-247-"
PREFIX_ROOT = "agw-247-"
PLAINTEXT_SENTINEL = "SENTINEL-PLAINTEXT-247-" + "p" * 32
LONG_NOTE = "备注很长-247-" + "长" * 300
REPORTING_OFFSET_MINUTES = 480
REPORTING_LABEL = "UTC+08:00"
REPORTING_TZ = timezone(timedelta(minutes=REPORTING_OFFSET_MINUTES))

# 设计第三节定稿的 A2UI list_keys 新列与顺序（来源：docs/design/247-在列表里看清每把密钥.md）。
A2UI_COLUMNS = ["密钥", "归属类型与对象", "状态", "近况", "创建时间", "到期", "默认归属", "备注"]
A2UI_COL = {name: index for index, name in enumerate(A2UI_COLUMNS)}

# 页面 /api/keys 与 /api/keys/{key_id} 单行字段顺序（沿用基线：id..subject_name + 可选列包含 default_* + status）。
PAGE_KEY_FIELDS = [
    "id", "enabled", "subject_id", "subject_kind", "subject_enabled",
    "org_id", "org_kind", "org_enabled", "org_name", "subject_name",
    "expires_at", "key_prefix", "created_at", "note", "allowed_models", "blocked",
    "key_alias", "user_id", "organization_id", "team_id", "project_id", "agent_id",
    "is_service_account", "default_project_id", "default_application_id", "default_tool_id",
    "status",
]
USAGE_FIELDS = ["last_used_at", "month_calls", "month_tokens_in", "month_tokens_out"]
# 对话 list_keys 既有字段相对顺序（设计第一节表）；本次三个新字段追加在其后。
CHAT_BASE_FIELDS = [
    "id", "key_prefix", "subject_id", "org_id", "user_id", "team_id", "project_id",
    "agent_id", "is_service_account", "default_project_id", "default_application_id",
    "default_tool_id", "key_type", "organization_id", "status", "status_text",
]
CHAT_NEW_FIELDS = ["created_at", "key_alias", "note"]

# 设计第五节定稿：可见密钥超过 500 把跳过近况查询（与 server/core/key_status.py::_KEY_USAGE_LOOKUP_MAX 一致）；
# 设计第一/三/五节：list_keys 最多 50 条。设计修订时同步这两个数字。
USAGE_LOOKUP_MAX = 500
CHAT_LIMIT = 50

# 含失败/被拒与自然月样本的密钥（与核心字段夹具分开列，便于计算期望）。
USAGE_KEY_IDS = [
    "k-u-mixed", "k-u-failonly", "k-u-none", "k-u-window-out",
    "k-u-lastmonth", "k-u-boundary", "k-u-win-start",
]

IDENTITY_DDL = """
CREATE TABLE organizations (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
    name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, models TEXT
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
CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);
CREATE TABLE virtual_keys (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL, key_prefix TEXT,
    enabled INTEGER NOT NULL, blocked INTEGER NOT NULL DEFAULT 0, expires_at TEXT,
    created_at TEXT, note TEXT, allowed_models TEXT, key_alias TEXT,
    user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
    is_service_account INTEGER NOT NULL DEFAULT 0,
    default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, metadata TEXT
);
"""
USAGE_DDL = """
CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE usage_daily (
    day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
    virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
    status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
    tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
    not_captured INTEGER, last_ts TEXT,
    PRIMARY KEY(day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
);
"""


def _utc_stamp(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cell_key_prefix(cell: str) -> str:
    """A2UI 密钥列「前缀…（别名）」还原前缀（无前缀时原值是 id；无省略号时原样返回）。"""
    return str(cell).split("…", 1)[0].split("（", 1)[0]


def _expected_key_cell(row: dict) -> str:
    """设计第三节：密钥列 前缀…（别名）/ 无别名 前缀… / 无前缀 id。"""
    prefix = row.get("key_prefix")
    if not prefix:
        return row["id"]
    alias = row.get("key_alias")
    return "%s…（%s）" % (prefix, alias) if alias else "%s…" % prefix


class KeyListVisibility247Base(PortalTestBase):
    """临时身份库（五种归属 + 状态 + 跨范围 + 旧库回退）、固定 +08:00 统计时区与用量样本。"""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        window_patch = mock.patch.object(main, "IMPACT_WINDOW_DAYS", 30)
        window_patch.start()
        self.patches.append(window_patch)
        self.window_days = 30
        self.now = datetime.now(timezone.utc)
        self.past_at = _utc_stamp(-timedelta(days=3))
        self.future_at = _utc_stamp(timedelta(days=30))
        self._seed_identity_world()
        self._seed_usage_world()
        self._create_accounts()

    # ── 夹具 ────────────────────────────────────────────────────────────────

    def _created(self, hours_ago: int) -> str:
        return _utc_stamp(-timedelta(hours=hours_ago))

    def _insert_key(self, conn: sqlite3.Connection, key_id: str, **overrides) -> None:
        values = {
            "id": key_id,
            "tenant_id": "t1",
            "key_hash": HASH_SENTINEL + key_id,
            "key_prefix": PREFIX_ROOT + key_id,
            "enabled": 1,
            "blocked": 0,
            "expires_at": None,
            "created_at": None,
            "note": None,
            "allowed_models": "[]",
            "key_alias": None,
            "user_id": None,
            "organization_id": None,
            "team_id": None,
            "project_id": None,
            "agent_id": None,
            "is_service_account": 0,
            "default_project_id": None,
            "default_application_id": None,
            "default_tool_id": None,
            "metadata": None,
        }
        values.update(overrides)
        columns = ",".join(values)
        placeholders = ",".join("?" for _ in values)
        conn.execute(
            "INSERT INTO virtual_keys (%s) VALUES (%s)" % (columns, placeholders),
            tuple(values.values()),
        )

    def _seed_identity_world(self) -> None:
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            DROP TABLE IF EXISTS virtual_keys;
            DROP TABLE IF EXISTS dictionary_entries;
            DROP TABLE IF EXISTS agents;
            DROP TABLE IF EXISTS team_memberships;
            DROP TABLE IF EXISTS projects;
            DROP TABLE IF EXISTS teams;
            DROP TABLE IF EXISTS organization_memberships;
            DROP TABLE IF EXISTS users;
            DROP TABLE IF EXISTS organizations;
            """
        )
        conn.executescript(IDENTITY_DDL)
        conn.executemany(
            "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, "
            "contact_email, models) VALUES (?,?,?,?,?,?,?,?,?)",
            [
                ("org-a", "t1", "internal", 1, "组织 A247", None, None, None, None),
                ("org-b", "t1", "external", 1, "组织 B247", None, None, None, None),
            ],
        )
        conn.executemany(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [
                ("u-a", "t1", "internal", "alice", "Alice 247", "Alice 247", 1, "active"),
                ("u-b", "t1", "internal", "bob", "Bob 247", "Bob 247", 1, "active"),
                ("u-shared", "t1", "internal", "shared", "Shared 247", "Shared 247", 1, "active"),
                # #551 C-5 回退样本：display_name 为空 → login_name；display_name/login_name 都空 → id
                ("u-fb", "t1", "internal", "fb-login", None, "fb-name", 1, "active"),
                ("u-fb2", "t1", "internal", None, None, "fb2-name", 1, "active"),
            ],
        )
        conn.executemany(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
            [
                ("u-a", "org-a", "org_member", 1),
                ("u-b", "org-b", "org_member", 1),
                ("u-shared", "org-a", "org_member", 1),
                ("u-fb", "org-a", "org_member", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                ("tm-a", "t1", "org-a", "团队 A247", None, None, 1),
                ("tm-b", "t1", "org-b", "团队 B247", None, None, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?)",
            [
                ("tm-a", "u-a", "user", 1),
                ("tm-b", "u-b", "user", 1),
                ("tm-a", "u-shared", "user", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                ("p-a", "t1", "tm-a", None, "项目 A247", None, 1),
                ("p-b", "t1", "tm-b", None, "项目 B247", None, 1),
            ],
        )
        conn.execute("INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES ('ag-a','t1','Agent A247',1,0)")
        conn.execute(
            "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('application','app-247','t1','应用 247',1)"
        )
        conn.execute(
            "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('tool','tool-247','t1','工具 247',1)"
        )

        rows = [
            # id, 字段覆盖
            ("k-personal", dict(
                user_id="u-a", organization_id="org-a", key_prefix="agw-247-per",
                created_at=self._created(10), key_alias="个人别名", note="个人备注",
                allowed_models='["m-alpha"]',
            )),
            ("k-member", dict(
                user_id="u-a", organization_id="org-a", team_id="tm-a", project_id="p-a",
                key_prefix="agw-247-mem", created_at=self._created(9),
            )),
            ("k-team", dict(
                organization_id="org-a", team_id="tm-a", key_prefix="agw-247-team",
                key_alias="团队别名", note="团队备注", expires_at=self.future_at,
            )),
            ("k-sa", dict(
                organization_id="org-a", team_id="tm-a", project_id="p-a", is_service_account=1,
                key_prefix="agw-247-sa", created_at=self._created(8), note="服务账号备注",
                default_project_id="p-a", default_application_id="app-247", default_tool_id="tool-247",
            )),
            ("k-agent", dict(
                organization_id="org-a", agent_id="ag-a", key_prefix="agw-247-age",
                created_at=self._created(7), key_alias="Agent 别名", note="Agent 备注",
            )),
            ("k-noprefix", dict(
                user_id="u-a", organization_id="org-a", key_prefix=None,
            )),
            ("k-blocked", dict(
                user_id="u-a", organization_id="org-a", blocked=1, expires_at=self.future_at,
                key_prefix="agw-247-blk", created_at=self._created(6), note="封禁备注",
            )),
            ("k-revoked", dict(
                user_id="u-a", organization_id="org-a", enabled=0,
                key_prefix="agw-247-rev", created_at=self._created(5),
            )),
            ("k-expired", dict(
                user_id="u-a", organization_id="org-a", expires_at=self.past_at,
                key_prefix="agw-247-exp", created_at=self._created(4),
            )),
            ("k-longnote", dict(
                user_id="u-a", organization_id="org-a", key_prefix="agw-247-long",
                created_at=self._created(3), note=LONG_NOTE,
            )),
            ("k-org-b", dict(
                user_id="u-b", organization_id="org-b", team_id="tm-b", project_id="p-b",
                key_prefix="agw-247-orgb", created_at=self._created(2),
            )),
            # 跨范围归属标识脱敏样本（#143/#482）：org-a 可见行挂 org-b 团队 / 项目
            ("k-cross-team", dict(
                user_id="u-shared", organization_id="org-a", team_id="tm-b", project_id="p-a",
                default_project_id="p-b", key_prefix="agw-247-cross-team",
                key_alias="跨团队别名", note="跨团队备注", created_at=self._created(2),
            )),
            ("k-cross-project", dict(
                user_id="u-shared", organization_id="org-a", team_id="tm-a", project_id="p-b",
                default_project_id="p-b", key_prefix="agw-247-cross-proj", created_at=self._created(1),
            )),
            ("k-cross-subj", dict(
                organization_id="org-a", team_id="tm-b", project_id="p-a",
                key_prefix="agw-247-cross-subj", created_at=self._created(1),
            )),
            # #551 C-5 回退样本
            ("k-fallback-login", dict(
                user_id="u-fb", organization_id="org-a", key_prefix="agw-247-fb-login",
                created_at=self._created(1),
            )),
            ("k-fallback-id", dict(
                user_id="u-fb2", organization_id="org-a", key_prefix="agw-247-fb-id",
                created_at=self._created(1),
            )),
        ]
        for key_id, overrides in rows:
            self._insert_key(conn, key_id, **overrides)
        for key_id in USAGE_KEY_IDS:
            self._insert_key(
                conn, key_id,
                user_id="u-a", organization_id="org-a",
                key_prefix=PREFIX_ROOT + key_id.replace("k-u-", "u-"),
                created_at=self._created(1),
            )
        conn.commit()
        conn.close()

    def _seed_usage_world(self) -> None:
        # 统计时区 +08:00（登记库配置与用量库元数据一致）
        conn = sqlite3.connect(self.registry)
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('usage.day_offset', '+08:00')")
        conn.commit()
        conn.close()

        offset = REPORTING_OFFSET_MINUTES
        self.reporting_today = (self.now + timedelta(minutes=offset)).date()
        self.month_start = self.reporting_today.replace(day=1)
        self.window_start = self.reporting_today - timedelta(days=max(1, self.window_days) - 1)
        self.last_month_day = self.month_start - timedelta(days=1)
        self.outside_day = self.reporting_today - timedelta(days=45)

        def local_ts(day: date, hour: int, minute: int = 0) -> str:
            moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=REPORTING_TZ)
            return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        rows: list[dict] = []

        def add(day: date, key_id: str, hour: int, minute: int, status: int, calls: int, tin: int, tout: int) -> None:
            rows.append({
                "day": day.isoformat(),
                "virtual_key_id": key_id,
                "status_code": status,
                "calls": calls,
                "tokens_in": tin,
                "tokens_out": tout,
                "last_ts": local_ts(day, hour, minute),
            })

        # k-u-mixed：今日成功 + 今日失败（500）+ 窗口起点被拒（429）+ 上月成功 + 窗口外旧调用
        add(self.reporting_today, "k-u-mixed", 10, 0, 200, 2, 10, 4)
        add(self.reporting_today, "k-u-mixed", 11, 0, 500, 1, 0, 0)
        add(self.window_start, "k-u-mixed", 8, 0, 429, 1, 0, 0)
        add(self.last_month_day, "k-u-mixed", 12, 0, 200, 50, 100, 50)
        add(self.outside_day, "k-u-mixed", 9, 0, 200, 20, 30, 10)
        # k-u-failonly：今日仅有被拒（429）与失败（503）调用，含实际令牌
        add(self.reporting_today, "k-u-failonly", 9, 0, 429, 1, 0, 0)
        add(self.reporting_today, "k-u-failonly", 12, 0, 503, 2, 3, 1)
        # k-u-none：无任何调用
        # k-u-window-out：只有窗口外（45 天前，必属上月且窗口外）
        add(self.outside_day, "k-u-window-out", 9, 0, 200, 4, 8, 2)
        # k-u-lastmonth：只有上月最后一天（不计本月，窗口内与否按日期谓词）
        add(self.last_month_day, "k-u-lastmonth", 23, 0, 200, 50, 100, 50)
        # k-u-boundary：统计时区本月 1 日 00:30（UTC 仍是上月最后一天 16:30Z）
        add(self.month_start, "k-u-boundary", 0, 30, 200, 1, 5, 2)
        # k-u-win-start：窗口起点失败调用 + 窗口前一天成功调用（仅窗口起点纳入最近一次）
        add(self.window_start, "k-u-win-start", 7, 0, 500, 3, 2, 1)
        add(self.window_start - timedelta(days=1), "k-u-win-start", 23, 59, 200, 9, 90, 9)

        self.usage_rows_by_key: dict[str, list[dict]] = {}
        for row in rows:
            self.usage_rows_by_key.setdefault(row["virtual_key_id"], []).append(row)

        self.usage = Path(self.tmp.name) / "usage.db"
        if self.usage.exists():
            self.usage.unlink()
        conn = sqlite3.connect(self.usage)
        conn.executescript(USAGE_DDL)
        conn.execute("INSERT INTO usage_meta VALUES ('day_offset_minutes', ?)", (str(offset),))
        for row in rows:
            conn.execute(
                "INSERT INTO usage_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row["day"], "org-a", "internal", "", "", row["virtual_key_id"], "m-alpha",
                    "p-a", "e-a", row["status_code"], row["calls"],
                    row["calls"] if row["status_code"] >= 400 else 0,
                    row["calls"] if row["status_code"] == 429 else 0,
                    row["tokens_in"], row["tokens_out"], 0, 0, row["last_ts"],
                ),
            )
        conn.commit()
        conn.close()

    def _create_accounts(self) -> None:
        self.readonly_id = self.create_internal_account("readonly247", "internal_readonly")
        self.internal_member_id = self.create_internal_account("intmember247", "internal_member")
        self.add_membership(self.internal_member_id, "org-a", "org_member")
        self.org_admin_a = self._external_account("orgadmin247")
        self.add_membership(self.org_admin_a, "org-a", "org_admin")
        self.org_member_a = self._external_account("orgmember247")
        self.add_membership(self.org_member_a, "org-a", "org_member")
        self.no_perm_id = self._external_account("noperm247")

    def _external_account(self, login: str) -> str:
        account, invite = self.store.create_account(login, "external", login, created_by=self.root_id)
        self.assertIsNotNone(invite)
        self.store.accept_invite(invite["token"], PASSWORD)
        return account["id"]

    # ── 期望值与通用读取助手 ──────────────────────────────────────────────────

    def _expected_usage(self, key_id: str, window_days: int | None = None) -> dict:
        wd = window_days or self.window_days
        window_start = self.reporting_today - timedelta(days=max(1, wd) - 1)
        rows = self.usage_rows_by_key.get(key_id, [])
        month_rows = [
            row for row in rows
            if self.month_start <= date.fromisoformat(row["day"]) <= self.reporting_today
        ]
        window_rows = [
            row for row in rows
            if window_start <= date.fromisoformat(row["day"]) <= self.reporting_today
        ]
        return {
            "month_calls": sum(row["calls"] for row in month_rows),
            "month_tokens_in": sum(row["tokens_in"] for row in month_rows),
            "month_tokens_out": sum(row["tokens_out"] for row in month_rows),
            "last_used_at": max((row["last_ts"] for row in window_rows), default=None),
        }

    def _expected_recent_cell(self, item: dict, usage_available: bool, window_days: int | None = None) -> str:
        if not usage_available:
            return "算不出来"
        expected = self._expected_usage(item["id"], window_days)
        calls = expected["month_calls"]
        tokens = expected["month_tokens_in"] + expected["month_tokens_out"]
        last = expected["last_used_at"]
        if calls or tokens or last:
            text = "本月 %d 次 · %d 令牌" % (calls, tokens)
            return text + (" · 最近 " + last if last else "")
        return "本月无调用"

    def _copy_keys_db(self, name: str, statements: tuple[str, ...]) -> Path:
        target = Path(self.tmp.name) / name
        shutil.copyfile(self.keys, target)
        conn = sqlite3.connect(target)
        try:
            for statement in statements:
                conn.execute(statement)
            conn.commit()
        finally:
            conn.close()
        return target

    def _assert_no_key_material(self, text: str, label: str) -> None:
        self.assertNotIn(HASH_SENTINEL, text, "%s 不得包含密钥哈希哨兵" % label)
        self.assertNotIn(PLAINTEXT_SENTINEL, text, "%s 不得包含明文哨兵" % label)
        self.assertNotIn('"key_hash"', text, "%s 不得包含 key_hash 字段" % label)

    def _a2ui_table(self, tool_result: dict) -> tuple[dict, list[dict], list[str]]:
        blocks, diagnostics = chat_a2ui.blocks_for_tool("list_keys", tool_result, "t247")
        table = next(block for block in blocks if block.get("component") == "Table")
        hints = [block.get("text", "") for block in blocks if block.get("component") == "Text"]
        return table, hints, diagnostics

    def _chat_keys(self, args: dict | None = None) -> dict:
        return chat_tools.tool_list_keys(dict(args or {}), self.ctx)

    def _key_api_paths(self) -> set[str]:
        """已登记路由表里的 /api/keys* 路径（FastAPI 用 openapi paths 看全量，含 included router）。"""
        return {
            path for path in main.app.openapi().get("paths", {})
            if str(path).startswith("/api/keys")
        }

    def _snapshot(self) -> dict[str, str]:
        return {
            name: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            for name, path in (
                ("keys", self.keys), ("admin", self.admin), ("registry", self.registry),
            )
        }

    # ── AC-1：展示与字段 ────────────────────────────────────────────────────

    async def test_ac1_page_fields_order_shapes_and_list_detail_parity(self) -> None:
        response = await self.client.get("/api/keys")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(list(body.keys()), ["sampled_at", "keys", "usage"])
        usage = body["usage"]
        self.assertTrue(usage["available"], usage)
        self.assertEqual(usage["window_days"], self.window_days)
        self.assertEqual(usage["month"], self.reporting_today.strftime("%Y-%m"))
        self.assertEqual(usage["timezone_offset_minutes"], REPORTING_OFFSET_MINUTES)
        self.assertEqual(usage["timezone_label"], REPORTING_LABEL)
        self._assert_no_key_material(response.text, "密钥列表")

        expected_row_fields = PAGE_KEY_FIELDS + USAGE_FIELDS
        page_rows = {row["id"]: row for row in body["keys"]}
        self.assertEqual(
            set(page_rows),
            {
                "k-personal", "k-member", "k-team", "k-sa", "k-agent", "k-noprefix",
                "k-blocked", "k-revoked", "k-expired", "k-longnote", "k-org-b",
                "k-cross-team", "k-cross-project", "k-cross-subj",
                "k-fallback-login", "k-fallback-id", *USAGE_KEY_IDS,
            },
        )
        for key_id, row in page_rows.items():
            with self.subTest(key_id=key_id):
                self.assertEqual(list(row.keys()), expected_row_fields, "页面列表字段顺序须与设计沿用口径一致")
                self.assertNotIn("key_hash", row)
                self.assertNotIn("org_name_extra", row)

        personal = page_rows["k-personal"]
        self.assertEqual(personal["status"], "active")
        self.assertEqual(personal["key_prefix"], "agw-247-per")
        self.assertEqual(personal["key_alias"], "个人别名")
        self.assertEqual(personal["note"], "个人备注")
        self.assertIsNone(personal["expires_at"])
        self.assertEqual(personal["allowed_models"], ["m-alpha"])
        self.assertEqual(personal["subject_kind"], "person")
        self.assertEqual(personal["subject_name"], "Alice 247")
        self.assertEqual(personal["org_name"], "组织 A247")

        self.assertEqual(page_rows["k-member"]["subject_kind"], "person")
        self.assertEqual(page_rows["k-team"]["subject_kind"], "team")
        self.assertEqual(page_rows["k-team"]["subject_name"], "团队 A247")
        self.assertEqual(page_rows["k-team"]["expires_at"], self.future_at)
        self.assertEqual(page_rows["k-sa"]["subject_kind"], "team")
        self.assertTrue(page_rows["k-sa"]["is_service_account"])
        self.assertEqual(page_rows["k-sa"]["default_project_id"], "p-a")
        self.assertEqual(page_rows["k-sa"]["default_application_id"], "app-247")
        self.assertEqual(page_rows["k-sa"]["default_tool_id"], "tool-247")
        self.assertEqual(page_rows["k-agent"]["subject_kind"], "agent")
        self.assertEqual(page_rows["k-agent"]["subject_name"], "Agent A247")
        self.assertIsNone(page_rows["k-noprefix"]["key_prefix"])
        self.assertIsNone(page_rows["k-noprefix"]["created_at"])
        self.assertEqual(page_rows["k-blocked"]["status"], "blocked")
        self.assertEqual(page_rows["k-revoked"]["status"], "revoked")
        self.assertEqual(page_rows["k-expired"]["status"], "expired")
        self.assertEqual(page_rows["k-longnote"]["note"], LONG_NOTE, "页面接口值不截断")
        self.assertEqual(page_rows["k-org-b"]["org_id"], "org-b")
        self.assertEqual(page_rows["k-org-b"]["org_name"], "组织 B247")

        for key_id, list_row in page_rows.items():
            with self.subTest(detail=key_id):
                detail = await self.client.get("/api/keys/%s" % key_id)
                self.assertEqual(detail.status_code, 200, detail.text)
                detail_body = detail.json()
                self.assertEqual(list(detail_body.keys()), ["sampled_at", "key", "usage", "timeline"])
                key = detail_body["key"]
                self.assertEqual(
                    list(key.keys()), expected_row_fields,
                    "详情单行字段名与顺序须与列表一致（可选列同一读取口径）",
                )
                self.assertEqual(key, list_row, "列表与详情同字段同值")
                self._assert_no_key_material(detail.text, "密钥详情 %s" % key_id)

        # 无导出：/api/keys?format=csv 仍是同一 JSON；路由表没有新增导出路径
        formatted = await self.client.get("/api/keys", params={"format": "csv"})
        self.assertEqual(formatted.status_code, 200, formatted.text)
        self.assertEqual(formatted.headers.get("content-type", "").split(";")[0], "application/json")
        self.assertEqual(
            [row["id"] for row in formatted.json()["keys"]],
            [row["id"] for row in body["keys"]],
        )
        self.assertEqual(self._key_api_paths(), {"/api/keys", "/api/keys/{key_id}"}, "接口路径不变、不新增导出路径")

    async def test_ac1_chat_list_keys_new_fields_whitelist_parity_and_cap(self) -> None:
        page_rows = {row["id"]: row for row in (await self.client.get("/api/keys")).json()["keys"]}
        tool = self._chat_keys()
        self.assertTrue(tool.get("ok"), tool)
        self.assertEqual(list(tool.keys()), ["ok", "keys", "total", "usage"])
        self.assertEqual(tool["total"], len(page_rows))
        chat_rows = {item["id"]: item for item in tool["keys"]}
        self.assertEqual(set(chat_rows), set(page_rows))
        serialized = json.dumps(tool, ensure_ascii=False)
        self._assert_no_key_material(serialized, "对话 list_keys")
        self.assertNotIn("allowed_models", serialized, "对话白名单不返回可用模型")

        expected_usage_fields = set(USAGE_FIELDS)
        for key_id, item in chat_rows.items():
            with self.subTest(key_id=key_id):
                keys = list(item.keys())
                self.assertEqual(keys[:len(CHAT_BASE_FIELDS)], CHAT_BASE_FIELDS, "既有字段相对顺序不变")
                self.assertEqual(
                    set(keys),
                    set(CHAT_BASE_FIELDS) | set(CHAT_NEW_FIELDS) | {"expires_at"} | expected_usage_fields,
                    "行内追加 created_at/key_alias/note 且只带白名单字段",
                )
                for field in CHAT_NEW_FIELDS:
                    self.assertGreater(
                        keys.index(field), keys.index("status_text"),
                        "新字段向后兼容追加在既有字段之后",
                    )
                    self.assertEqual(item[field], page_rows[key_id].get(field), (key_id, field))
                self.assertEqual(item["expires_at"], page_rows[key_id].get("expires_at"))
                for field in USAGE_FIELDS:
                    self.assertEqual(item[field], page_rows[key_id].get(field), (key_id, field))
                self.assertNotIn("org_name", item, "对话不新增 org_name")
                self.assertNotIn("key_hash", item)

        self.assertEqual(chat_rows["k-personal"]["key_type"], "personal")
        self.assertEqual(chat_rows["k-member"]["key_type"], "team_member")
        self.assertEqual(chat_rows["k-team"]["key_type"], "team")
        self.assertEqual(chat_rows["k-sa"]["key_type"], "service_account")
        self.assertEqual(chat_rows["k-agent"]["key_type"], "agent")
        self.assertEqual(chat_rows["k-blocked"]["status_text"], "已封禁")
        self.assertEqual(chat_rows["k-revoked"]["status_text"], "已吊销")
        self.assertEqual(chat_rows["k-expired"]["status_text"], "已过期")
        self.assertEqual(chat_rows["k-personal"]["status_text"], "启用中")
        # 列存在但值为 NULL：键仍要带，值为 null；长备注不截断
        self.assertIn("created_at", chat_rows["k-noprefix"])
        self.assertIn("key_alias", chat_rows["k-noprefix"])
        self.assertIn("note", chat_rows["k-noprefix"])
        self.assertIsNone(chat_rows["k-noprefix"]["created_at"])
        self.assertIsNone(chat_rows["k-noprefix"]["key_alias"])
        self.assertIsNone(chat_rows["k-noprefix"]["note"])
        self.assertEqual(chat_rows["k-longnote"]["note"], LONG_NOTE)

        # 50 条上限 / 过滤后 total / 截断提示保留
        base_personal = await self.client.get("/api/keys", params={"type": "personal", "user": "u-a"})
        self.assertEqual(base_personal.status_code, 200, base_personal.text)
        extra_needed = CHAT_LIMIT + 5 - len(base_personal.json()["keys"])
        if extra_needed > 0:
            conn = sqlite3.connect(self.keys)
            for index in range(extra_needed):
                self._insert_key(
                    conn, "k-bulk-247-%03d" % index,
                    user_id="u-a", organization_id="org-a",
                    created_at=self._created(1),
                )
            conn.commit()
            conn.close()
        page = await self.client.get("/api/keys", params={"type": "personal", "user": "u-a"})
        self.assertEqual(page.status_code, 200, page.text)
        page_rows_bulk = page.json()["keys"]
        self.assertGreater(len(page_rows_bulk), CHAT_LIMIT)
        tool = self._chat_keys({"type": "personal", "user": "u-a"})
        self.assertTrue(tool.get("ok"), tool)
        self.assertEqual(len(tool["keys"]), CHAT_LIMIT, "最多返回 50 条上限不变")
        self.assertEqual(tool["total"], len(page_rows_bulk), "total 是筛选后总数")
        self.assertEqual([row["id"] for row in tool["keys"]], [row["id"] for row in page_rows_bulk[:CHAT_LIMIT]])
        table, hints, diagnostics = self._a2ui_table(tool)
        self.assertEqual(diagnostics, [])
        self.assertEqual(len(table["rows"]), CHAT_LIMIT)
        self.assertTrue(any("50" in text and "页面" in text and "完整列表" in text for text in hints), hints)

    async def test_ac1_chat_summary_system_prompt_and_tool_contract_unchanged(self) -> None:
        declaration = next(item for item in chat_tools.READ_TOOLS if item["name"] == "list_keys")
        summary = declaration["summary"]
        for word in ("创建时间", "别名", "备注"):
            self.assertIn(word, summary, "list_keys 工具摘要需补 %s" % word)
        for word in ("归属类型", "用户", "团队", "项目", "Agent", "默认归属", "回退"):
            self.assertIn(word, summary, word)
        for word in ("50", "页面", "完整列表"):
            self.assertIn(word, summary, "既有上限与回页面核对提示不回归")
        self.assertNotIn("主体", summary)

        prompt = chat_routes.SYSTEM_PROMPT
        self.assertIn("list_keys", prompt)
        for word in ("别名", "备注", "创建时间"):
            self.assertIn(word, prompt, "SYSTEM_PROMPT 需说明回答可按返回的 %s 说明" % word)
        self.assertRegex(
            prompt,
            r"list_keys[\s\S]{0,260}?(别名|备注|创建时间)",
            "新说明需与 list_keys 的查询/回答指引相邻",
        )
        # 既有说明保留（#144/#248 共享断言）
        for phrase in ("归属类型", "归属对象", "状态", "近况", "密钥归属不可原地修改，要换归属需轮换重签"):
            self.assertIn(phrase, prompt)

        self.assertEqual(declaration["required"], [])
        self.assertEqual(
            set(declaration["properties"]),
            {"status", "type", "service_account", "user", "team", "org", "project", "agent"},
            "list_keys 筛选入参不变",
        )
        self.assertEqual(set(declaration["properties"]["status"]["enum"]), set(key_status_mod.KEY_STATUSES))
        self.assertIn("list_keys", chat_tools.handlers())
        self.assertEqual(perm.tool_action("list_keys"), "key.read")
        self.assertFalse(
            {"key_detail", "get_key", "describe_key", "key_info", "list_key_detail"} & set(chat_tools.handlers()),
            "不新增对话密钥详情工具",
        )
        self.assertFalse(
            {"key_detail", "get_key", "describe_key", "key_info", "list_key_detail"}
            & {item["name"] for item in chat_tools.READ_TOOLS},
            "READ_TOOLS 不新增密钥详情工具",
        )

    async def test_ac1_a2ui_list_keys_columns_cells_defaults_and_hint(self) -> None:
        tool = self._chat_keys()
        self.assertTrue(tool.get("ok"), tool)
        table, hints, diagnostics = self._a2ui_table(tool)
        self.assertEqual(diagnostics, [])
        self.assertEqual(table["columns"], A2UI_COLUMNS, "A2UI list_keys 新列与顺序按设计定稿")
        self.assertEqual(table["title"], "虚拟密钥")
        self.assertEqual(len(table["rows"]), len(tool["keys"]))
        self.assertTrue(any("50" in text and "页面" in text and "完整列表" in text for text in hints), hints)

        chat_by_id = {item["id"]: item for item in tool["keys"]}
        by_prefix = {_cell_key_prefix(row[A2UI_COL["密钥"]]): row for row in table["rows"]}
        for key_id, item in chat_by_id.items():
            expected_prefix = (item.get("key_prefix") or "").split("…", 1)[0]
            lookup = expected_prefix or key_id
            if expected_prefix:
                row = by_prefix[expected_prefix]
            else:
                row = next(r for r in table["rows"] if r[A2UI_COL["密钥"]] == key_id)
            with self.subTest(key_id=key_id, prefix=lookup):
                self.assertEqual(row[A2UI_COL["密钥"]], _expected_key_cell(item), "密钥列 前缀…（别名）/前缀…/id")
                self.assertEqual(
                    row[A2UI_COL["状态"]], item.get("status_text") or "—",
                    "状态列用 status_text",
                )
                self.assertEqual(
                    row[A2UI_COL["近况"]], self._expected_recent_cell(item, True),
                    "近况列 本月 N 次 · M 令牌 · 最近 … / 本月无调用",
                )
                if "created_at" not in item:
                    expected_created = "库缺创建时间列"
                else:
                    expected_created = item.get("created_at") or "—"
                self.assertEqual(row[A2UI_COL["创建时间"]], expected_created, "创建时间列显示接口原值/空值—/缺列文案")
                if "expires_at" not in item:
                    expected_expiry = "库缺到期列"
                elif item.get("expires_at") is None:
                    expected_expiry = "永不过期"
                else:
                    expected_expiry = item["expires_at"]
                self.assertEqual(row[A2UI_COL["到期"]], expected_expiry, "到期列显示接口原值/永不过期/缺列文案")
                self.assertEqual(row[A2UI_COL["备注"]], item.get("note") or "—", "备注列空值—、接口值不截断")
                self.assertEqual(len(row), len(A2UI_COLUMNS), "行宽与列集合一致")

        def row_for(key_id: str) -> list[str]:
            item = chat_by_id[key_id]
            prefix = item.get("key_prefix")
            if prefix:
                return by_prefix[prefix]
            return next(r for r in table["rows"] if r[A2UI_COL["密钥"]] == key_id)

        self.assertEqual(row_for("k-personal")[A2UI_COL["密钥"]], "agw-247-per…（个人别名）")
        self.assertEqual(row_for("k-member")[A2UI_COL["密钥"]], "agw-247-mem…", "无别名只显示 前缀…")
        self.assertEqual(row_for("k-noprefix")[A2UI_COL["密钥"]], "k-noprefix", "无前缀回退 id")
        self.assertEqual(row_for("k-team")[A2UI_COL["密钥"]], "agw-247-team…（团队别名）")
        self.assertEqual(row_for("k-agent")[A2UI_COL["密钥"]], "agw-247-age…（Agent 别名）")
        self.assertIn("服务账号（无持有人）", row_for("k-sa")[A2UI_COL["归属类型与对象"]])
        self.assertIn("个人", row_for("k-personal")[A2UI_COL["归属类型与对象"]])
        self.assertIn("u-a", row_for("k-personal")[A2UI_COL["归属类型与对象"]])
        self.assertEqual(row_for("k-blocked")[A2UI_COL["状态"]], "已封禁")
        self.assertEqual(row_for("k-revoked")[A2UI_COL["状态"]], "已吊销")
        self.assertEqual(row_for("k-expired")[A2UI_COL["状态"]], "已过期")
        self.assertEqual(row_for("k-personal")[A2UI_COL["近况"]], "本月无调用")
        self.assertEqual(row_for("k-team")[A2UI_COL["创建时间"]], "—")
        self.assertEqual(row_for("k-personal")[A2UI_COL["创建时间"]], chat_by_id["k-personal"]["created_at"])
        self.assertEqual(row_for("k-team")[A2UI_COL["到期"]], self.future_at)
        self.assertEqual(row_for("k-personal")[A2UI_COL["到期"]], "永不过期")
        self.assertEqual(row_for("k-expired")[A2UI_COL["到期"]], self.past_at)
        self.assertEqual(row_for("k-sa")[A2UI_COL["默认归属"]], "项目 p-a · 应用 app-247 · 工具 tool-247")
        self.assertEqual(row_for("k-personal")[A2UI_COL["默认归属"]], "—")
        self.assertEqual(row_for("k-personal")[A2UI_COL["备注"]], "个人备注")
        self.assertEqual(row_for("k-member")[A2UI_COL["备注"]], "—")
        self.assertEqual(row_for("k-longnote")[A2UI_COL["备注"]], LONG_NOTE, "备注接口值不截断，前端展示再截断")
        self.assertGreater(len(row_for("k-longnote")[A2UI_COL["备注"]]), 300)

        # 失败（含被拒）调用样本的近况文案：本月 N 次 · M 令牌 · 最近 …
        expected_mixed = self._expected_usage("k-u-mixed")
        self.assertEqual(
            row_for("k-u-mixed")[A2UI_COL["近况"]],
            "本月 %d 次 · %d 令牌 · 最近 %s" % (
                expected_mixed["month_calls"],
                expected_mixed["month_tokens_in"] + expected_mixed["month_tokens_out"],
                expected_mixed["last_used_at"],
            ),
        )
        self.assertEqual(
            row_for("k-u-failonly")[A2UI_COL["近况"]],
            "本月 3 次 · 4 令牌 · 最近 %s" % self._expected_usage("k-u-failonly")["last_used_at"],
            "仅失败/被拒调用也计入本月调用次数与最近一次调用时间",
        )
        self.assertEqual(row_for("k-u-none")[A2UI_COL["近况"]], "本月无调用")

    async def test_ac1_a2ui_missing_columns_and_usage_unavailable_text(self) -> None:
        legacy = self._copy_keys_db(
            "247-a2ui-missing-cols.db",
            (
                "ALTER TABLE virtual_keys DROP COLUMN created_at",
                "ALTER TABLE virtual_keys DROP COLUMN expires_at",
                "ALTER TABLE virtual_keys DROP COLUMN note",
                "ALTER TABLE virtual_keys DROP COLUMN key_alias",
            ),
        )
        with mock.patch.object(main, "KEYS_DB", str(legacy)):
            tool = self._chat_keys({})
            self.assertTrue(tool.get("ok"), tool)
            table, _hints, diagnostics = self._a2ui_table(tool)
            self.assertEqual(diagnostics, [])
            self.assertEqual(table["columns"], A2UI_COLUMNS)
            for item in tool["keys"]:
                self.assertNotIn("created_at", item)
                self.assertNotIn("expires_at", item)
                self.assertNotIn("note", item)
                self.assertNotIn("key_alias", item)
            rows = table["rows"]
            self.assertTrue(all(row[A2UI_COL["创建时间"]] == "库缺创建时间列" for row in rows))
            self.assertTrue(all(row[A2UI_COL["到期"]] == "库缺到期列" for row in rows))
            self.assertTrue(all(row[A2UI_COL["备注"]] == "—" for row in rows))
            personal = next(row for row in rows if row[A2UI_COL["密钥"]] == "agw-247-per…")
            self.assertEqual(personal[A2UI_COL["密钥"]], "agw-247-per…", "缺别名列只显示 前缀…")

        with mock.patch.object(main, "USAGE_DB", str(Path(self.tmp.name) / "missing-247-usage.db")):
            tool = self._chat_keys({})
            self.assertTrue(tool.get("ok"), tool)
            self.assertFalse(tool["usage"]["available"])
            table, _hints, diagnostics = self._a2ui_table(tool)
            self.assertEqual(diagnostics, [])
            self.assertEqual(table["columns"], A2UI_COLUMNS)
            self.assertTrue(all(row[A2UI_COL["近况"]] == "算不出来" for row in table["rows"]))
            for item in tool["keys"]:
                for field in USAGE_FIELDS:
                    self.assertNotIn(field, item, "用量不可读时不返回近况字段，不伪装 0")

    # ── AC-2：用量口径与降级 ────────────────────────────────────────────────

    async def test_ac2_usage_caliber_cross_timezone_month_window_and_failures(self) -> None:
        page = await self.client.get("/api/keys")
        self.assertEqual(page.status_code, 200, page.text)
        page_body = page.json()
        usage = page_body["usage"]
        self.assertTrue(usage["available"], usage)
        self.assertEqual(usage["window_days"], self.window_days)
        self.assertEqual(usage["month"], self.reporting_today.strftime("%Y-%m"))
        self.assertEqual(usage["timezone_offset_minutes"], REPORTING_OFFSET_MINUTES)
        self.assertEqual(usage["timezone_label"], REPORTING_LABEL)
        page_rows = {row["id"]: row for row in page_body["keys"]}
        tool = self._chat_keys({})
        self.assertTrue(tool.get("ok"), tool)
        chat_rows = {item["id"]: item for item in tool["keys"]}
        table, _hints, diagnostics = self._a2ui_table(tool)
        self.assertEqual(diagnostics, [])

        for key_id in USAGE_KEY_IDS:
            with self.subTest(key_id=key_id):
                expected = self._expected_usage(key_id)
                row = page_rows[key_id]
                self.assertEqual(row["month_calls"], expected["month_calls"])
                self.assertEqual(row["month_tokens_in"], expected["month_tokens_in"])
                self.assertEqual(row["month_tokens_out"], expected["month_tokens_out"])
                self.assertEqual(row["last_used_at"], expected["last_used_at"])
                detail = await self.client.get("/api/keys/%s" % key_id)
                self.assertEqual(detail.status_code, 200, detail.text)
                detail_key = detail.json()["key"]
                for field in USAGE_FIELDS:
                    self.assertEqual(detail_key[field], row[field], (key_id, field))
                chat_row = chat_rows[key_id]
                for field in USAGE_FIELDS:
                    self.assertEqual(chat_row[field], row[field], (key_id, field))
                recent_row = next(
                    r for r in table["rows"] if _cell_key_prefix(r[A2UI_COL["密钥"]]) == (row.get("key_prefix") or row["id"])
                )
                self.assertEqual(
                    recent_row[A2UI_COL["近况"]],
                    self._expected_recent_cell(chat_row, True),
                    (key_id, "A2UI 近况与接口同口径"),
                )

        mixed = page_rows["k-u-mixed"]
        self.assertEqual(mixed["month_tokens_in"], 10, "本月令牌按实际（含失败调用 0 令牌）")
        self.assertEqual(mixed["month_tokens_out"], 4)
        self.assertGreaterEqual(mixed["month_calls"], 3, "本月含今日成功与失败、窗口起点被拒；上月与 45 天前不计")
        self.assertLessEqual(mixed["month_calls"], 4, "仅窗口起点在上月前才多 1 次")
        self.assertEqual(mixed["last_used_at"], self._expected_usage("k-u-mixed")["last_used_at"])
        self.assertEqual(
            mixed["last_used_at"],
            max(row["last_ts"] for row in self.usage_rows_by_key["k-u-mixed"] if row["day"] == self.reporting_today.isoformat()),
            "窗口内最近一次取 MAX(last_ts)，今日失败调用晚于成功调用",
        )

        failonly = page_rows["k-u-failonly"]
        self.assertEqual(failonly["month_calls"], 3, "仅失败/被拒调用也计入本月 calls")
        self.assertEqual(failonly["month_tokens_in"], 3, "失败调用令牌按实际")
        self.assertEqual(failonly["month_tokens_out"], 1)
        self.assertEqual(
            failonly["last_used_at"],
            max(row["last_ts"] for row in self.usage_rows_by_key["k-u-failonly"]),
            "失败/被拒调用也计入最近一次调用时间",
        )

        none = page_rows["k-u-none"]
        self.assertEqual((none["month_calls"], none["month_tokens_in"], none["month_tokens_out"]), (0, 0, 0))
        self.assertIsNone(none["last_used_at"])

        outside = page_rows["k-u-window-out"]
        self.assertEqual((outside["month_calls"], outside["month_tokens_in"], outside["month_tokens_out"]), (0, 0, 0))
        self.assertIsNone(outside["last_used_at"], "45 天前调用既不在本月也不在近 N 天窗口")

        lastmonth = page_rows["k-u-lastmonth"]
        self.assertEqual((lastmonth["month_calls"], lastmonth["month_tokens_in"], lastmonth["month_tokens_out"]), (0, 0, 0))
        self.assertEqual(lastmonth["last_used_at"], self._expected_usage("k-u-lastmonth")["last_used_at"])

        boundary = page_rows["k-u-boundary"]
        self.assertEqual((boundary["month_calls"], boundary["month_tokens_in"], boundary["month_tokens_out"]), (1, 5, 2),
                         "统计时区本月 1 日 00:30（UTC 上月 16:30Z）计入本月")
        self.assertEqual(boundary["last_used_at"], self._expected_usage("k-u-boundary")["last_used_at"])

        win_start = page_rows["k-u-win-start"]
        self.assertEqual(
            win_start["last_used_at"],
            next(row["last_ts"] for row in self.usage_rows_by_key["k-u-win-start"] if row["day"] == self.window_start.isoformat()),
            "窗口起点纳入、窗口前一天不纳入，且失败调用计入",
        )
        win_expected = self._expected_usage("k-u-win-start")
        self.assertEqual(win_start["month_calls"], win_expected["month_calls"])

        # N 取 usage.window_days（读 IMPACT_WINDOW_DAYS），不写死 30
        with mock.patch.object(main, "IMPACT_WINDOW_DAYS", 7):
            narrow = await self.client.get("/api/keys")
            self.assertEqual(narrow.status_code, 200, narrow.text)
            narrow_body = narrow.json()
            self.assertEqual(narrow_body["usage"]["window_days"], 7)
            narrow_rows = {row["id"]: row for row in narrow_body["keys"]}
            for key_id in USAGE_KEY_IDS:
                with self.subTest(window7=key_id):
                    expected = self._expected_usage(key_id, window_days=7)
                    self.assertEqual(narrow_rows[key_id]["last_used_at"], expected["last_used_at"])
                    self.assertEqual(narrow_rows[key_id]["month_calls"], expected["month_calls"])
            self.assertEqual(
                narrow_rows["k-u-win-start"]["last_used_at"], None,
                "30 天窗口起点落在 7 天窗口之外",
            )
            self.assertEqual(
                narrow_rows["k-u-failonly"]["last_used_at"],
                self._expected_usage("k-u-failonly", window_days=7)["last_used_at"],
                "7 天窗口内今日失败调用仍是最近一次",
            )

    async def test_ac2_usage_unavailable_variants_degrade_without_faking_zero(self) -> None:
        baseline_page = await self.client.get("/api/keys")
        self.assertEqual(baseline_page.status_code, 200, baseline_page.text)
        baseline_ids = [row["id"] for row in baseline_page.json()["keys"]]

        missing_table = Path(self.tmp.name) / "usage-no-table-247.db"
        conn = sqlite3.connect(missing_table)
        conn.executescript("CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);")
        conn.execute("INSERT INTO usage_meta VALUES ('day_offset_minutes', '480')")
        conn.commit()
        conn.close()

        rebuild_needed = Path(self.tmp.name) / "usage-rebuild-247.db"
        shutil.copyfile(self.usage, rebuild_needed)
        conn = sqlite3.connect(rebuild_needed)
        conn.execute("UPDATE usage_meta SET value = '0' WHERE key = 'day_offset_minutes'")
        conn.commit()
        conn.close()

        unreadable = Path(self.tmp.name) / "usage-unreadable-247.db"
        unreadable.write_bytes(b"this is not a sqlite database (247)")

        variants = [
            ("usage_not_configured", Path(self.tmp.name) / "no-such-usage-247.db", "usage_db_not_configured"),
            ("usage_missing_table", missing_table, "usage_summary_not_ready"),
            ("usage_rebuild_required", rebuild_needed, "usage_summary_rebuild_required"),
            ("usage_unreadable", unreadable, "usage_db_unreadable"),
        ]
        for label, usage_path, reason in variants:
            with self.subTest(variant=label), mock.patch.object(main, "USAGE_DB", str(usage_path)):
                page = await self.client.get("/api/keys")
                self.assertEqual(page.status_code, 200, (label, page.text))
                body = page.json()
                usage = body["usage"]
                self.assertFalse(usage["available"], (label, usage))
                self.assertEqual(usage.get("reason"), reason, (label, usage))
                rows = body["keys"]
                self.assertEqual([row["id"] for row in rows], baseline_ids, "用量不可读不影响密钥列表完整返回")
                for row in rows:
                    for field in USAGE_FIELDS:
                        self.assertNotIn(field, row, (label, row["id"], "不伪装 0 也不带近况字段"))

                detail = await self.client.get("/api/keys/k-personal")
                self.assertEqual(detail.status_code, 200, (label, detail.text))
                detail_body = detail.json()
                self.assertFalse(detail_body["usage"]["available"], (label, detail_body["usage"]))
                self.assertEqual(detail_body["usage"].get("reason"), reason, label)
                detail_key = detail_body["key"]
                for field in USAGE_FIELDS:
                    self.assertNotIn(field, detail_key, (label, "detail"))
                self.assertEqual(detail_key["status"], "active", (label, "状态与主数据照常"))

                tool = self._chat_keys({})
                self.assertTrue(tool.get("ok"), (label, tool))
                self.assertFalse(tool["usage"]["available"], (label, tool["usage"]))
                self.assertEqual(tool["usage"].get("reason"), reason, label)
                for item in tool["keys"]:
                    for field in USAGE_FIELDS:
                        self.assertNotIn(field, item, (label, item["id"]))
                table, hints, diagnostics = self._a2ui_table(tool)
                self.assertEqual(diagnostics, [], label)
                self.assertIn("近况", table["columns"], label)
                recent_col = table["columns"].index("近况")
                self.assertTrue(all(row[recent_col] == "算不出来" for row in table["rows"]), label)
                self.assertTrue(any("50" in text and "页面" in text for text in hints), label)

    async def test_ac2_too_many_keys_skip_usage_lookup_boundary_and_chat_cap(self) -> None:
        page = await self.client.get("/api/keys")
        self.assertEqual(page.status_code, 200, page.text)
        base_ids = [row["id"] for row in page.json()["keys"]]
        self.assertLess(len(base_ids), USAGE_LOOKUP_MAX)

        def insert_bulk(start: int, count: int) -> None:
            conn = sqlite3.connect(self.keys)
            for index in range(start, start + count):
                self._insert_key(
                    conn, "k-bulk-247-%04d" % index,
                    user_id="u-a", organization_id="org-a",
                    created_at=self._created(1),
                )
            conn.commit()
            conn.close()

        # 恰好 500 把：近况查询照常可用
        insert_bulk(0, USAGE_LOOKUP_MAX - len(base_ids))
        at_limit = await self.client.get("/api/keys")
        self.assertEqual(at_limit.status_code, 200, at_limit.text)
        at_body = at_limit.json()
        self.assertEqual(len(at_body["keys"]), USAGE_LOOKUP_MAX, "页面列表不分页，完整返回全部可见行")
        self.assertTrue(at_body["usage"]["available"], "恰好 500 把仍可查询近况")
        self.assertIn("month_calls", at_body["keys"][0], "可用时行内带近况字段")
        tool_at_limit = self._chat_keys({})
        self.assertTrue(tool_at_limit.get("ok"), tool_at_limit)
        self.assertEqual(len(tool_at_limit["keys"]), CHAT_LIMIT)
        self.assertEqual(tool_at_limit["total"], USAGE_LOOKUP_MAX)
        table_limit, hints_limit, _diag_limit = self._a2ui_table(tool_at_limit)
        self.assertEqual(len(table_limit["rows"]), CHAT_LIMIT)
        self.assertTrue(all(row[A2UI_COL["近况"]] != "算不出来" for row in table_limit["rows"]), "500 把时近况可算")
        self.assertTrue(any("50" in text and "页面" in text and "完整列表" in text for text in hints_limit))

        # 501 把：跳过近况查询，reason=too_many_keys_for_usage_lookup，列表完整、对话 50 条
        insert_bulk(USAGE_LOOKUP_MAX - len(base_ids), 1)
        over = await self.client.get("/api/keys")
        self.assertEqual(over.status_code, 200, over.text)
        over_body = over.json()
        self.assertEqual(len(over_body["keys"]), USAGE_LOOKUP_MAX + 1, "页面列表不分页，完整返回 501 行")
        self.assertFalse(over_body["usage"]["available"], over_body["usage"])
        self.assertEqual(over_body["usage"].get("reason"), "too_many_keys_for_usage_lookup")
        for row in over_body["keys"]:
            for field in USAGE_FIELDS:
                self.assertNotIn(field, row, "超上限跳过近况查询，不返回行内近况字段")
        self._assert_no_key_material(over.text, "超过 500 把密钥列表")

        detail = await self.client.get("/api/keys/k-personal")
        self.assertEqual(detail.status_code, 200, detail.text)
        detail_body = detail.json()
        self.assertTrue(detail_body["usage"]["available"], "详情只查单把密钥，不受列表 500 把上限影响")
        for field in USAGE_FIELDS:
            self.assertIn(field, detail_body["key"], "单把详情近况照常返回")
        expected_personal = self._expected_usage("k-personal")
        for field in USAGE_FIELDS:
            self.assertEqual(detail_body["key"][field], expected_personal[field])

        tool = self._chat_keys({})
        self.assertTrue(tool.get("ok"), tool)
        self.assertEqual(len(tool["keys"]), CHAT_LIMIT, "对话仍最多 50 条")
        self.assertEqual(tool["total"], USAGE_LOOKUP_MAX + 1, "total 为筛选后总数")
        self.assertEqual(tool["usage"].get("reason"), "too_many_keys_for_usage_lookup")
        for item in tool["keys"]:
            for field in USAGE_FIELDS:
                self.assertNotIn(field, item)
        table, hints, diagnostics = self._a2ui_table(tool)
        self.assertEqual(diagnostics, [])
        self.assertEqual(len(table["rows"]), CHAT_LIMIT)
        self.assertTrue(all(row[A2UI_COL["近况"]] == "算不出来" for row in table["rows"]))
        self.assertTrue(any("50" in text and "页面" in text and "完整列表" in text for text in hints))

    async def test_ac2_keys_store_not_configured_and_unreadable_fail_closed(self) -> None:
        missing_store = Path(self.tmp.name) / "no-such-keys-247.db"
        with self.subTest("keys_store_not_configured"), mock.patch.object(main, "KEYS_DB", str(missing_store)):
            page = await self.client.get("/api/keys")
            self.assertEqual(page.status_code, 503, page.text)
            self.assertEqual(page.json(), {"error": "keys_store_not_configured"})
            detail = await self.client.get("/api/keys/k-personal")
            self.assertEqual(detail.status_code, 503, detail.text)
            self.assertEqual(detail.json(), {"error": "keys_store_not_configured"})
            tool = chat_routes.run_tool("list_keys", {}, role="platform_admin", account_id=self.root_id)
            self.assertFalse(tool.get("ok"), tool)
            self.assertIn("没有接身份库", str(tool.get("error") or ""), "对话 ok:false 给可读原因")
            self.assertFalse(tool.get("keys"))

        corrupt = Path(self.tmp.name) / "keys-corrupt-247.db"
        corrupt.write_bytes(b"this is not a sqlite database (keys 247)")
        with self.subTest("keys_unreadable"), mock.patch.object(main, "KEYS_DB", str(corrupt)):
            page = await self.client.get("/api/keys")
            self.assertEqual(page.status_code, 503, page.text)
            self.assertEqual(page.json().get("error"), "keys_unreadable")
            self.assertNotIn("keys", page.json())
            detail = await self.client.get("/api/keys/k-personal")
            self.assertEqual(detail.status_code, 503, detail.text)
            self.assertEqual(detail.json().get("error"), "keys_unreadable")
            tool = chat_routes.run_tool("list_keys", {}, role="platform_admin", account_id=self.root_id)
            self.assertFalse(tool.get("ok"), tool)
            self.assertIn("身份库读不了", str(tool.get("error") or ""), "对话 ok:false 给可读原因")
            self.assertFalse(tool.get("keys"))

    # ── AC-3：角色、范围、旧库与回归 ────────────────────────────────────────

    def _expected_masked_cross_rows(self) -> dict[str, dict]:
        return {
            "k-cross-team": {
                "team_id": None, "project_id": "p-a", "default_project_id": None,
                "subject_id": "u-shared", "subject_name": "Shared 247", "user_id": "u-shared",
                "org_id": "org-a", "org_name": "组织 A247",
            },
            "k-cross-project": {
                "team_id": "tm-a", "project_id": None, "default_project_id": None,
                "subject_id": "u-shared", "subject_name": "Shared 247", "user_id": "u-shared",
                "org_id": "org-a", "org_name": "组织 A247",
            },
            "k-cross-subj": {
                "team_id": None, "project_id": "p-a", "default_project_id": None,
                "subject_id": "", "subject_name": None, "user_id": None,
                "org_id": "org-a", "org_name": "组织 A247",
            },
        }

    async def test_ac3_roles_fields_scope_masking_and_cross_scope_404(self) -> None:
        self.use_account(self.root_id, "internal")
        root_page = await self.client.get("/api/keys")
        self.assertEqual(root_page.status_code, 200, root_page.text)
        root_rows = {row["id"]: row for row in root_page.json()["keys"]}
        all_ids = set(root_rows)
        self.assertIn("k-org-b", all_ids)
        bound_expected_ids = all_ids - {"k-org-b"}
        expected_fields = PAGE_KEY_FIELDS + USAGE_FIELDS
        a2ui_columns = A2UI_COLUMNS

        # 平台超管：原始展示（跨范围标识不清空）
        for key_id, raw in (
            ("k-cross-team", ("tm-b", "p-a", "p-b")),
            ("k-cross-project", ("tm-a", "p-b", "p-b")),
            ("k-cross-subj", ("tm-b", "p-a", None)),
        ):
            row = root_rows[key_id]
            self.assertEqual(
                (row["team_id"], row["project_id"], row["default_project_id"]), raw,
                ("平台超管保持原始展示", key_id),
            )
        self.assertEqual(root_rows["k-cross-subj"]["subject_id"], "tm-b")
        self.assertEqual(root_rows["k-cross-subj"]["subject_name"], "团队 B247")
        self.assertEqual(root_rows["k-org-b"]["org_name"], "组织 B247")

        roles = [
            ("platform_admin", self.root_id, "internal", None),
            ("internal_readonly", self.readonly_id, "internal", None),
            ("org_admin", self.org_admin_a, "external", bound_expected_ids),
            ("org_member", self.org_member_a, "external", bound_expected_ids),
            ("internal_member", self.internal_member_id, "external", bound_expected_ids),
        ]
        for role_name, account_id, kind, expected_ids in roles:
            with self.subTest(role=role_name):
                self.use_account(account_id, kind)
                response = await self.client.get("/api/keys")
                self.assertEqual(response.status_code, 200, (role_name, response.text))
                rows = {row["id"]: row for row in response.json()["keys"]}
                self.assertEqual(set(rows), all_ids if expected_ids is None else expected_ids)
                for key_id, row in rows.items():
                    self.assertEqual(list(row.keys()), expected_fields, (role_name, key_id))
                self._assert_no_key_material(response.text, "角色 %s 密钥列表" % role_name)
                if expected_ids is not None:
                    text = response.text
                    for marker in ("k-org-b", "agw-247-orgb", "org-b", "tm-b", "p-b", "团队 B247", "组织 B247"):
                        self.assertNotIn(marker, text, (role_name, "不得出现范围外标识", marker))
                    for key_id, expected in self._expected_masked_cross_rows().items():
                        row = rows[key_id]
                        for field, value in expected.items():
                            self.assertEqual(row.get(field), value, (role_name, key_id, field))
                        self.assertEqual(row["org_kind"], "internal")
                        self.assertIs(row["org_enabled"], True)
                        # 可见行字段顺序与其他归属一致（跨归属一致）
                        self.assertEqual(list(row.keys()), expected_fields)
                    for key_id, row in rows.items():
                        if row["org_id"] != "org-a":
                            self.fail((role_name, key_id, "可见行只属可见组织"))
                else:
                    # 内部角色对话与 A2UI 同口径、同列集合
                    tool = self._chat_keys({})
                    self.assertTrue(tool.get("ok"), (role_name, tool))
                    self.assertEqual({item["id"] for item in tool["keys"]}, all_ids)
                    table, _hints, diagnostics = self._a2ui_table(tool)
                    self.assertEqual(diagnostics, [])
                    self.assertEqual(table["columns"], a2ui_columns, role_name)
                    first_chat = tool["keys"][0]
                    self.assertEqual(list(first_chat.keys())[:len(CHAT_BASE_FIELDS)], CHAT_BASE_FIELDS, role_name)

                if expected_ids is not None:
                    # 跨范围详情与不存在同 404 同响应，不泄露存在性；范围内详情正常
                    cross = await self.client.get("/api/keys/k-org-b")
                    ghost = await self.client.get("/api/keys/k-ghost-247")
                    self.assertEqual(cross.status_code, 404, (role_name, cross.text))
                    self.assertEqual(ghost.status_code, 404, (role_name, ghost.text))
                    self.assertEqual(cross.json(), {"error": "key_not_found"})
                    self.assertEqual(cross.json(), ghost.json())
                    self.assertNotIn("agw-247-orgb", cross.text)
                    own = await self.client.get("/api/keys/k-personal")
                    self.assertEqual(own.status_code, 200, (role_name, own.text))
                    self.assertEqual(own.json()["key"], rows["k-personal"], "详情与列表同值")

        # 无权限账号：403 且零数据
        self.use_account(self.no_perm_id, "external")
        denied = await self.client.get("/api/keys")
        self.assertEqual(denied.status_code, 403, denied.text)
        denied_detail = await self.client.get("/api/keys/k-personal")
        self.assertEqual(denied_detail.status_code, 403, denied_detail.text)
        for response in (denied, denied_detail):
            for marker in ("k-personal", "agw-247-per", "Alice 247", "k-org-b"):
                self.assertNotIn(marker, response.text, "无权限被拒不得返回数据")
        tool_denied = chat_routes.run_tool("list_keys", {}, role=None, account_id=self.no_perm_id)
        self.assertFalse(tool_denied.get("ok"), tool_denied)
        self.assertFalse(tool_denied.get("keys"))
        info = await self.client.get("/api/chat/info")
        self.assertEqual(info.status_code, 403, info.text)

        # 权限矩阵与接口路径不变（对话入口仅内部固定四角色；绑定角色无 chat 入口）
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.assertTrue(perm.evaluate(role, "key.read").allowed, role)
            self.assertTrue(perm.evaluate(role, "chat.use").allowed, role)
            self.assertTrue(chat_routes._tool_allowed(role, "list_keys", {}), role)
        for role in ("org_admin", "org_member", "internal_member"):
            self.assertTrue(perm.evaluate(role, "key.read", bound=True).allowed, role)
            self.assertFalse(perm.evaluate(role, "key.read", bound=False).allowed, role)
            self.assertFalse(perm.evaluate(role, "chat.use", bound=True).allowed, role)
            self.assertFalse(chat_routes._tool_allowed(role, "list_keys", {}), role)
        self.assertFalse(perm.evaluate("machine", "key.read").allowed)
        self.assertEqual(perm.tool_action("list_keys"), "key.read")
        self.assertEqual(
            self._key_api_paths(), {"/api/keys", "/api/keys/{key_id}"}, "接口路径不变、不新增密钥详情对话工具"
        )
        self.use_account(self.root_id, "internal")

    async def test_ac3_old_db_required_missing_fail_closed_page_chat(self) -> None:
        mutations = {
            "missing_agents_table": ("DROP TABLE agents",),
            "missing_organizations_kind": ("ALTER TABLE organizations DROP COLUMN kind",),
            "missing_virtual_keys_tenant_id": ("ALTER TABLE virtual_keys DROP COLUMN tenant_id",),
        }
        self.use_account(self.root_id, "internal")
        for name, statements in mutations.items():
            with self.subTest(mutation=name):
                target = self._copy_keys_db("247-required-%s.db" % name, statements)
                with mock.patch.object(main, "KEYS_DB", str(target)):
                    page = await self.client.get("/api/keys")
                    self.assertEqual(page.status_code, 503, (name, page.text))
                    body = page.json()
                    self.assertEqual(body.get("error"), "identity_model_not_ready", (name, body))
                    self.assertIn("admin migrate --keys", str(body.get("detail") or ""), name)
                    self.assertNotIn("keys", body, "旧库不得显示为正常列表")
                    detail = await self.client.get("/api/keys/k-personal")
                    self.assertEqual(detail.status_code, 503, (name, detail.text))
                    self.assertEqual(detail.json().get("error"), "identity_model_not_ready", name)
                    self.assertIn("admin migrate --keys", str(detail.json().get("detail") or ""), name)
                    tool = chat_routes.run_tool("list_keys", {}, role="platform_admin", account_id=self.root_id)
                    self.assertFalse(tool.get("ok"), (name, tool))
                    self.assertIn("admin migrate --keys", str(tool.get("error") or ""), name)
                    self.assertFalse(tool.get("keys"), name)

    async def test_ac3_old_db_optional_columns_read_normally_and_default_attribution(self) -> None:
        self.use_account(self.root_id, "internal")
        optional_columns = (
            "expires_at", "blocked", "key_prefix", "created_at", "note", "key_alias",
            "default_project_id", "default_application_id", "default_tool_id",
        )
        default_columns = ("default_project_id", "default_application_id", "default_tool_id")
        for column in optional_columns:
            with self.subTest(column=column):
                target = self._copy_keys_db(
                    "247-optional-%s.db" % column,
                    ("ALTER TABLE virtual_keys DROP COLUMN %s" % column,),
                )
                with mock.patch.object(main, "KEYS_DB", str(target)):
                    page = await self.client.get("/api/keys")
                    self.assertEqual(page.status_code, 200, (column, page.text))
                    rows = {row["id"]: row for row in page.json()["keys"]}
                    detail = await self.client.get("/api/keys/k-sa")
                    self.assertEqual(detail.status_code, 200, (column, detail.text))
                    key = detail.json()["key"]
                    tool = self._chat_keys({})
                    self.assertTrue(tool.get("ok"), (column, tool))
                    chat_rows = {item["id"]: item for item in tool["keys"]}

                    if column in default_columns:
                        for source, row in (("list", rows["k-sa"]), ("detail", key), ("chat", chat_rows["k-sa"])):
                            for field in default_columns:
                                self.assertIn(field, row, (column, source, "缺列兼容仍返回默认归属三键"))
                            self.assertIsNone(row[column], (column, source, "缺列键值为 null"))
                        for field in default_columns:
                            if field != column:
                                self.assertEqual(rows["k-sa"][field], {"default_project_id": "p-a",
                                                               "default_application_id": "app-247",
                                                               "default_tool_id": "tool-247"}[field],
                                                 (column, field, "其它默认归属列照常读取"))
                        table, _hints, diagnostics = self._a2ui_table(tool)
                        self.assertEqual(diagnostics, [])
                        self.assertEqual(table["columns"], A2UI_COLUMNS)
                        sa_row = next(r for r in table["rows"] if str(r[A2UI_COL["密钥"]]).startswith("agw-247-sa"))
                        self.assertIn("—", sa_row[A2UI_COL["默认归属"]], (column, "缺列显示—"))
                        continue

                    self.assertNotIn(column, rows["k-sa"], (column, "列表缺列不带键"))
                    self.assertNotIn(column, key, (column, "详情缺列不带键"))
                    if column in ("created_at", "key_alias", "note", "expires_at"):
                        self.assertNotIn(column, chat_rows["k-sa"], (column, "对话缺列不带键"))
                    if column == "key_prefix":
                        self.assertIsNone(chat_rows["k-sa"]["key_prefix"])
                        self.assertNotIn("key_prefix", rows["k-sa"])
                        self.assertNotIn("key_prefix", key)
                    if column == "blocked":
                        self.assertEqual(rows["k-blocked"]["status"], "active", "缺 blocked 列按未封禁推导")
                        self.assertFalse(any(row["status"] == "blocked" for row in rows.values()))
                        self.assertEqual(rows["k-sa"]["status"], "active")
                    elif column == "expires_at":
                        self.assertEqual(rows["k-expired"]["status"], "active", "缺 expires_at 列不产出过期状态")
                        self.assertFalse(any(row["status"] in ("expired", "expiry_invalid") for row in rows.values()))
                        self.assertEqual(rows["k-sa"]["status"], "active")
                    elif column in ("created_at", "note", "key_alias"):
                        self.assertEqual(rows["k-sa"]["status"], "active", "缺展示可选列不影响状态")
                        table, _hints, diagnostics = self._a2ui_table(tool)
                        self.assertEqual(diagnostics, [])
                        self.assertEqual(table["columns"], A2UI_COLUMNS)
                        sa_row = next(r for r in table["rows"] if str(r[A2UI_COL["密钥"]]).startswith("agw-247-sa"))
                        if column == "created_at":
                            self.assertEqual(sa_row[A2UI_COL["创建时间"]], "库缺创建时间列")
                        elif column == "note":
                            self.assertEqual(sa_row[A2UI_COL["备注"]], "—")
                        elif column == "key_alias":
                            self.assertEqual(sa_row[A2UI_COL["密钥"]], "agw-247-sa…", "缺别名列只显示前缀与省略号")
                    elif column == "key_prefix":
                        table, _hints, diagnostics = self._a2ui_table(tool)
                        self.assertEqual(diagnostics, [])
                        sa_row = next(r for r in table["rows"] if r[A2UI_COL["密钥"]] == "k-sa")
                        self.assertEqual(sa_row[A2UI_COL["密钥"]], "k-sa", "缺前缀列回退 id")

    async def test_ac3_old_db_missing_org_name_and_users_name_fallback(self) -> None:
        self.use_account(self.root_id, "internal")

        with self.subTest("missing organizations.name"):
            target = self._copy_keys_db(
                "247-optional-org-name.db",
                ("ALTER TABLE organizations DROP COLUMN name",),
            )
            with mock.patch.object(main, "KEYS_DB", str(target)):
                page = await self.client.get("/api/keys")
                self.assertEqual(page.status_code, 200, page.text)
                rows = {row["id"]: row for row in page.json()["keys"]}
                for key_id, row in rows.items():
                    self.assertNotIn("org_name", row, (key_id, "缺 organizations.name 省略 org_name 键"))
                    self.assertIn("org_id", row)
                    self.assertIn("org_kind", row)
                    self.assertIn("org_enabled", row)
                self.assertEqual(rows["k-personal"]["org_id"], "org-a")
                self.assertEqual(rows["k-personal"]["org_kind"], "internal")
                self.assertIs(rows["k-personal"]["org_enabled"], True)
                detail = await self.client.get("/api/keys/k-personal")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertNotIn("org_name", detail.json()["key"])
                self.assertEqual(detail.json()["key"]["org_id"], "org-a")
                tool = self._chat_keys({})
                self.assertTrue(tool.get("ok"), tool)
                for item in tool["keys"]:
                    self.assertNotIn("org_name", item)
                table, _hints, diagnostics = self._a2ui_table(tool)
                self.assertEqual(diagnostics, [])
                personal = next(r for r in table["rows"] if str(r[A2UI_COL["密钥"]]).startswith("agw-247-per"))
                self.assertIn("org-a", personal[A2UI_COL["归属类型与对象"]])

        with self.subTest("missing users.name"):
            target = self._copy_keys_db(
                "247-optional-users-name.db",
                ("ALTER TABLE users DROP COLUMN name",),
            )
            with mock.patch.object(main, "KEYS_DB", str(target)):
                page = await self.client.get("/api/keys")
                self.assertEqual(page.status_code, 200, page.text)
                rows = {row["id"]: row for row in page.json()["keys"]}
                self.assertEqual(rows["k-personal"]["subject_name"], "Alice 247", "display_name 优先")
                self.assertEqual(rows["k-fallback-login"]["subject_name"], "fb-login", "display_name 空回退 login_name")
                self.assertEqual(rows["k-fallback-id"]["subject_name"], "u-fb2", "均空回退 id")
                self.assertEqual(rows["k-org-b"]["subject_name"], "Bob 247")
                detail = await self.client.get("/api/keys/k-fallback-login")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["key"]["subject_name"], "fb-login")
                detail2 = await self.client.get("/api/keys/k-fallback-id")
                self.assertEqual(detail2.status_code, 200, detail2.text)
                self.assertEqual(detail2.json()["key"]["subject_name"], "u-fb2")

    async def test_ac3_status_250_270_regression_read_only_and_no_writes(self) -> None:
        self.use_account(self.root_id, "internal")
        status_cases = [
            ("active", "启用中", {"k-personal", "k-member", "k-team", "k-sa", "k-agent"}),
            ("blocked", "已封禁", {"k-blocked"}),
            ("revoked", "已吊销", {"k-revoked"}),
            ("expired", "已过期", {"k-expired"}),
        ]
        for status, text, must_include in status_cases:
            with self.subTest(status=status):
                page = await self.client.get("/api/keys", params={"status": status})
                self.assertEqual(page.status_code, 200, page.text)
                page_rows = {row["id"]: row for row in page.json()["keys"]}
                self.assertTrue(must_include.issubset(page_rows), (status, sorted(page_rows)))
                for key_id in must_include:
                    self.assertEqual(page_rows[key_id]["status"], status)
                tool = self._chat_keys({"status": status})
                self.assertTrue(tool.get("ok"), tool)
                self.assertEqual({item["id"] for item in tool["keys"]}, set(page_rows), "页面与对话同筛选集")
                for key_id in must_include:
                    item = next(row for row in tool["keys"] if row["id"] == key_id)
                    self.assertEqual(item["status"], status)
                    self.assertEqual(item["status_text"], text)
                    detail = await self.client.get("/api/keys/%s" % key_id)
                    self.assertEqual(detail.status_code, 200, detail.text)
                    self.assertEqual(detail.json()["key"]["status"], status, "列表与详情同状态")
        # 25 状态全集由实现常量提供（动态对照，不另抄绝对数量）
        declaration = next(item for item in chat_tools.READ_TOOLS if item["name"] == "list_keys")
        self.assertEqual(set(declaration["properties"]["status"]["enum"]), set(key_status_mod.KEY_STATUSES))
        self.assertTrue({"active", "blocked", "revoked", "expired", "user_disabled", "tenant_mismatch"}
                        .issubset(set(key_status_mod.KEY_STATUSES)))

        # 只读路径不写库、不写审计
        snapshot_before = self._snapshot()
        for path in ("/api/keys", "/api/keys/k-personal", "/api/keys/k-blocked"):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200, (path, response.text))
            self._assert_no_key_material(response.text, path)
        self.assertTrue(self._chat_keys({}).get("ok"))
        self.use_account(self.org_admin_a, "external")
        bound = await self.client.get("/api/keys")
        self.assertEqual(bound.status_code, 200, bound.text)
        self.assertTrue((await self.client.get("/api/keys/k-personal")).status_code == 200)
        self.use_account(self.root_id, "internal")
        self.assertEqual(self._snapshot(), snapshot_before, "只读路径不得写身份库、管理库或登记库/审计")


if __name__ == "__main__":
    unittest.main()
