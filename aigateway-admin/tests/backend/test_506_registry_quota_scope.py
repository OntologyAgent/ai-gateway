"""议题 #506：新建登记库配额作用域约束对齐（测试方案 docs/test/506-新建登记库配额作用域约束对齐.md）。

本文件只放测试、夹具与 Mock，不改实现。

- 结构/约束：直接读取仓库 `gateway/registry-schema.sql` 建新建库，与按
  `gateway/src/migrate/spec.rs` 迁移链升级到最新的登记库（v13）做同值集合写入对照：
  七类支持作用域（org / team / team_member / project / user / key / agent）接受，
  已退场 customer 与任意非法值被库层 CHECK 拒绝且可读、零变化。
- AC-1：全新建表脚本建登记库 + 全新身份库起管理面 ASGI（桩网关 `_run_admin`
  按网关契约写临时登记库并落审计），Agent 预算/限流配额经表单校验、计划、二次验证、
  应用成功落库；页面 /api/quotas 与对话 list_quotas 同源显示；审计可查无敏感；
  放宽/清空后查询与库同步变化。真实网关数据面 429 拦截与恢复由既有 Rust 守卫
  `gateway/tests/governance.rs`（CI 覆盖）加本议题新增的新建建表脚本用例覆盖。
- AC-2：新建安装与升级到最新（登记库 v13、身份库 v14）两类环境对七类作用域保存一致，
  对不支持作用域拒绝并给可读原因、零变化。
- AC-3：既有六类作用域在两类环境配置/修改/清空不回归，旧版本（v9/v10）升到最新
  不丢既有配额配置、customer 退场语义不变。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from server.chat import tools as chat_tools
from server.chat import write as chat_write

REPO_ROOT = Path(__file__).resolve().parents[3]
REGISTRY_SCHEMA = REPO_ROOT / "gateway" / "registry-schema.sql"
IDENTITY_SCHEMA = REPO_ROOT / "aigateway-admin" / "scripts" / "identity-schema.sql"
MIGRATE_SPEC = REPO_ROOT / "gateway" / "src" / "migrate" / "spec.rs"

SUPPORTED_SCOPES = ("org", "team", "team_member", "project", "user", "key", "agent")
LEGACY_SCOPES = ("org", "team", "team_member", "project", "user", "key")
UNSUPPORTED_SCOPES = ("customer", "bogus")

PASSWORD = "StrongPassw0rd!506"
KEY_SENTINEL = "sk-506-SENTINEL-DO-NOT-LEAK-0123456789abcdef"
SECRET_SENTINEL = "506-SECRET-SENTINEL-DO-NOT-LEAK"

# 七类作用域在测试身份库里的合法对象编号。
SCOPE_IDS = {
    "org": "o1",
    "team": "tm1",
    "team_member": "tm1:u1",
    "project": "p1",
    "user": "u1",
    "key": "k1",
    "agent": "a1",
}


# ─── 迁移链只读复现（从 gateway/src/migrate/spec.rs 解析，不编译 Rust）──────────


def _skip_ws_comments(text: str, index: int) -> int:
    length = len(text)
    while index < length:
        if text[index].isspace():
            index += 1
            continue
        if text.startswith("//", index):
            end = text.find("\n", index)
            index = length if end < 0 else end + 1
            continue
        if text.startswith("/*", index):
            end = text.find("*/", index + 2)
            index = length if end < 0 else end + 2
            continue
        break
    return index


def _read_rust_string(text: str, index: int) -> tuple[str, int]:
    index = _skip_ws_comments(text, index)
    if index >= len(text) or text[index] != '"':
        raise ValueError(f"spec.rs 需要字符串字面量，位置 {index}: {text[index:index + 40]!r}")
    index += 1
    out: list[str] = []
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\":
            index += 1
            escaped = text[index]
            out.append({"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}.get(escaped, escaped))
            index += 1
            continue
        if char == '"':
            return "".join(out), index + 1
        out.append(char)
        index += 1
    raise ValueError("spec.rs 字符串未闭合")


@lru_cache(maxsize=None)
def _migration_chain(name: str) -> tuple[tuple[int, str, tuple[tuple[str, object], ...]], ...]:
    """解析 spec.rs 里某条迁移链（REGISTRY / KEYS）：只读源码，返回版本、名称与步骤。"""
    spec = MIGRATE_SPEC.read_text(encoding="utf-8")
    marker = re.search(rf"pub\(crate\) const {name}: &\[Migration\] = &\[", spec)
    if marker is None:
        raise AssertionError(f"spec.rs 找不到迁移链 {name}")
    start = marker.end()
    tail = re.search(r"\n\];", spec[start:])
    if tail is None:
        raise AssertionError(f"spec.rs 迁移链 {name} 结尾缺失")
    body = spec[start:start + tail.start()]
    versions = [
        (match.start(), int(match.group(1)), match.group(2))
        for match in re.finditer(r'version:\s*(\d+),\s*\n\s*name:\s*"([^"]+)"', body)
    ]
    chain: list[tuple[int, str, tuple[tuple[str, object], ...]]] = []
    for position, (offset, version, version_name) in enumerate(versions):
        end = versions[position + 1][0] if position + 1 < len(versions) else len(body)
        segment = body[offset:end]
        steps: list[tuple[str, object]] = []
        cursor = 0
        while True:
            match = re.search(r"Step::(Sql|AddColumn|SqlIfColumn)\s*(\(|\{)", segment[cursor:])
            if match is None:
                break
            kind = match.group(1)
            index = cursor + match.end()
            if kind == "Sql":
                statement, index = _read_rust_string(segment, index)
                closing = re.match(r"\s*(?:,\s*)?\)", segment[index:])
                if closing is None:
                    raise ValueError(f"spec.rs Step::Sql 结尾异常：{segment[index:index + 40]!r}")
                index += closing.end()
                steps.append(("sql", statement))
            else:
                fields: dict[str, str] = {}
                while True:
                    index = _skip_ws_comments(segment, index)
                    if segment[index:].startswith("}"):
                        index += 1
                        break
                    field = re.match(r"(table|column|ddl|sql)\s*:\s*", segment[index:])
                    if field is None:
                        raise ValueError(f"spec.rs 步骤字段异常：{segment[index:index + 60]!r}")
                    key = field.group(1)
                    index += field.end()
                    value, index = _read_rust_string(segment, index)
                    fields[key] = value
                    index = _skip_ws_comments(segment, index)
                    if segment[index] == ",":
                        index += 1
                if kind == "AddColumn":
                    if set(fields) != {"table", "column", "ddl"}:
                        raise AssertionError(f"AddColumn 字段异常：{fields}")
                    steps.append(("add_column", fields))
                else:
                    if set(fields) != {"table", "column", "sql"}:
                        raise AssertionError(f"SqlIfColumn 字段异常：{fields}")
                    steps.append(("sql_if_column", fields))
            cursor = index
        chain.append((version, version_name, tuple(steps)))
    return tuple(chain)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}


def _apply_chain(path: Path, chain_name: str, stop_version: int | None = None) -> None:
    """按迁移链把登记库/身份库从当前版本补到 stop_version（缺省最新），语义对齐 Rust Step。"""
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        done = {row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()}
        for version, name, steps in _migration_chain(chain_name):
            if stop_version is not None and version > stop_version:
                break
            if version in done:
                continue
            for kind, payload in steps:
                if kind == "sql":
                    conn.execute(str(payload))
                elif kind == "add_column":
                    data = payload
                    assert isinstance(data, dict)
                    if data["column"] not in _table_columns(conn, data["table"]):
                        conn.execute(data["ddl"])
                else:
                    data = payload
                    assert isinstance(data, dict)
                    if data["column"] in _table_columns(conn, data["table"]):
                        conn.execute(data["sql"])
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, '')",
                (version, name),
            )
        conn.commit()
    finally:
        conn.close()


def _init_from_schema(path: Path, schema_path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(schema_path.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()


def _make_registry(path: Path, *, upgraded: bool) -> None:
    if upgraded:
        _apply_chain(path, "REGISTRY")
    else:
        _init_from_schema(path, REGISTRY_SCHEMA)


def _seed_identity(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
                VALUES ('o1', 't1', 'internal', 1, '组织一');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status)
                VALUES ('u1', 't1', 'internal', 'u1', '用户一', 1, 'active');
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
                VALUES ('u1', 'o1', 'org_member', 1);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
                VALUES ('tm1', 't1', 'o1', '团队一', 'tm1', NULL, 1);
            INSERT INTO team_memberships (team_id, user_id, role, enabled)
                VALUES ('tm1', 'u1', 'admin', 1);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled)
                VALUES ('p1', 't1', 'tm1', 'p1', '项目一', NULL, 1);
            INSERT INTO agents (id, tenant_id, name, enabled, kill_switch)
                VALUES ('a1', 't1', 'Agent 一', 1, 0);
            """
        )
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, allowed_models,"
            " user_id, organization_id, team_id, project_id, agent_id, is_service_account)"
            " VALUES ('k1', 't1', ?, 1, 'agw-506', '[]', 'u1', 'o1', 'tm1', 'p1', 'a1', 0)",
            (hashlib.sha256(KEY_SENTINEL.encode("utf-8")).hexdigest(),),
        )
        conn.commit()
    finally:
        conn.close()


def _make_keys(path: Path, *, upgraded: bool) -> None:
    if upgraded:
        _apply_chain(path, "KEYS")
    else:
        _init_from_schema(path, IDENTITY_SCHEMA)
    _seed_identity(path)


def _scope_acceptance(path: Path) -> tuple[set[str], dict[str, str]]:
    """对登记库直接做同值集合写入：返回接受的作用域集合与被拒作用域的可读原因。"""
    accepted: set[str] = set()
    rejected: dict[str, str] = {}
    conn = sqlite3.connect(path)
    try:
        for scope in SUPPORTED_SCOPES + UNSUPPORTED_SCOPES:
            before = conn.execute("SELECT COUNT(*) FROM quota_policies").fetchone()[0]
            try:
                conn.execute(
                    "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests,"
                    " limit_mode, overage_action, reason) VALUES (?, ?, 'month', 5, 'hard', 'reject', 'probe')",
                    (scope, f"probe-{scope}"),
                )
                conn.commit()
                accepted.add(scope)
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                rejected[scope] = str(exc)
                after = conn.execute("SELECT COUNT(*) FROM quota_policies").fetchone()[0]
                if after != before:
                    raise AssertionError(f"拒绝 {scope} 后行数变化：{before} -> {after}")
            if scope in accepted:
                conn.execute("DELETE FROM quota_policies WHERE scope_kind = ?", (scope,))
                conn.commit()
    finally:
        conn.close()
    return accepted, rejected


def _quota_row(path: Path, scope_kind: str, scope_id: str) -> dict | None:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
            (scope_kind, scope_id),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def _all_quota_rows(path: Path) -> list[dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM quota_policies ORDER BY scope_kind, scope_id")]
    finally:
        conn.close()


# ─── 结构/约束测试：新建库 vs 升级库 ─────────────────────────────────────────


class RegistryQuotaScopeConstraintTests(unittest.TestCase):
    def test_fresh_registry_accepts_seven_scopes_and_rejects_unsupported_zero_change(self):
        """AC-2：新建建表脚本的 CHECK 接受七类支持作用域，拒绝 customer/非法值且零变化。"""
        with tempfile.TemporaryDirectory(prefix="agw506-fresh-") as tmp:
            registry = Path(tmp) / "reg.db"
            _make_registry(registry, upgraded=False)
            accepted, rejected = _scope_acceptance(registry)

            self.assertEqual(
                accepted,
                set(SUPPORTED_SCOPES),
                f"新建库 quota_policies.scope_kind 应接受七类作用域；被拒原因：{rejected}",
            )
            for scope in UNSUPPORTED_SCOPES:
                self.assertIn(scope, rejected, f"{scope} 应被库层 CHECK 拒绝")
                self.assertIn("CHECK constraint failed", rejected[scope], f"{scope}: {rejected[scope]}")
                self.assertIn("scope_kind", rejected[scope], f"{scope}: {rejected[scope]}")

    def test_upgraded_latest_scope_matrix_matches_fresh(self):
        """AC-2：升级到最新（登记库 v13、身份库 v14）后的作用域矩阵与新建安装一致。"""
        with tempfile.TemporaryDirectory(prefix="agw506-upgrade-") as tmp:
            root = Path(tmp)
            fresh = root / "fresh.db"
            upgraded = root / "upgraded.db"
            upgraded_keys = root / "keys-upgraded.db"
            _make_registry(fresh, upgraded=False)
            _make_registry(upgraded, upgraded=True)
            _apply_chain(upgraded_keys, "KEYS")

            conn = sqlite3.connect(upgraded)
            try:
                versions = [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
            finally:
                conn.close()
            self.assertEqual(max(versions), 13, "登记库迁移链应到 v13")
            conn = sqlite3.connect(upgraded_keys)
            try:
                key_versions = [
                    row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")
                ]
            finally:
                conn.close()
            self.assertEqual(max(key_versions), 14, "身份库迁移链应到 v14")

            fresh_accepted, fresh_rejected = _scope_acceptance(fresh)
            upgraded_accepted, upgraded_rejected = _scope_acceptance(upgraded)

            self.assertEqual(fresh_accepted, set(SUPPORTED_SCOPES), f"新建库被拒：{fresh_rejected}")
            self.assertEqual(upgraded_accepted, set(SUPPORTED_SCOPES), f"升级库被拒：{upgraded_rejected}")
            self.assertEqual(fresh_accepted, upgraded_accepted, "新建安装与升级后的支持作用域集合应一致")
            self.assertEqual(set(fresh_rejected), set(UNSUPPORTED_SCOPES))
            self.assertEqual(set(upgraded_rejected), set(UNSUPPORTED_SCOPES))
            for scope in UNSUPPORTED_SCOPES:
                self.assertIn("CHECK constraint failed", upgraded_rejected[scope])

    def test_legacy_six_scopes_config_modify_clear_on_fresh_and_upgraded(self):
        """AC-3：既有六类作用域在新建库与升级库均可配置、修改、清空。"""
        with tempfile.TemporaryDirectory(prefix="agw506-legacy-") as tmp:
            root = Path(tmp)
            for label, upgraded in (("fresh", False), ("upgraded", True)):
                registry = root / f"{label}.db"
                _make_registry(registry, upgraded=upgraded)
                conn = sqlite3.connect(registry)
                try:
                    for scope in LEGACY_SCOPES:
                        scope_id = f"legacy-{scope}"
                        conn.execute(
                            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests,"
                            " limit_mode, overage_action, reason) VALUES (?, ?, 'month', 100, 'hard', 'reject', ?)",
                            (scope, scope_id, f"{label}-{scope}"),
                        )
                        conn.commit()
                        self.assertEqual(
                            _quota_row(registry, scope, scope_id)["max_requests"], 100, f"{label}/{scope}"
                        )
                        conn.execute(
                            "UPDATE quota_policies SET max_requests = 50, reason = ? WHERE scope_kind = ? AND scope_id = ?",
                            (f"{label}-{scope}-mod", scope, scope_id),
                        )
                        conn.commit()
                        row = _quota_row(registry, scope, scope_id)
                        self.assertEqual((row["max_requests"], row["reason"]), (50, f"{label}-{scope}-mod"))
                        conn.execute(
                            "DELETE FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
                            (scope, scope_id),
                        )
                        conn.commit()
                        self.assertIsNone(_quota_row(registry, scope, scope_id), f"{label}/{scope} 应已清空")
                finally:
                    conn.close()

    def test_upgrade_from_old_versions_preserves_quota_policies_and_agent_becomes_writable(self):
        """AC-3：登记库 v9/v10 升到最新 v13 不丢既有配额配置；customer 退场语义不变；升级后 agent 可写。"""
        with tempfile.TemporaryDirectory(prefix="agw506-path-") as tmp:
            root = Path(tmp)
            # v9（六类约束）升到 v13：六类既有配置原样保留，升级后 agent 可写。
            from_v9 = root / "from-v9.db"
            _apply_chain(from_v9, "REGISTRY", stop_version=9)
            conn = sqlite3.connect(from_v9)
            seeded = []
            try:
                for index, scope in enumerate(LEGACY_SCOPES):
                    row = (
                        scope,
                        f"keep-{scope}",
                        "month" if index % 2 == 0 else "day",
                        None if index % 2 == 0 else 900,
                        1000 + index,
                        50 + index,
                        15 + index,
                        20 + index,
                        2 + index,
                        "hard" if index % 2 == 0 else "soft",
                        "reject" if index % 2 == 0 else "alert",
                        f"升级前-{scope}",
                        "seed-admin",
                        "506-seed-updated-at",
                    )
                    conn.execute(
                        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros,"
                        " max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action,"
                        " reason, updated_by, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        row,
                    )
                    seeded.append(row)
                conn.commit()
            finally:
                conn.close()

            _apply_chain(from_v9, "REGISTRY")
            conn = sqlite3.connect(from_v9)
            conn.row_factory = sqlite3.Row
            try:
                versions = [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
                rows = [
                    tuple(row)
                    for row in conn.execute(
                        "SELECT scope_kind, scope_id, period, max_amount_micros, max_tokens,"
                        " max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason,"
                        " updated_by, updated_at FROM quota_policies ORDER BY scope_kind, scope_id"
                    )
                ]
                conn.execute(
                    "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests,"
                    " limit_mode, overage_action, reason) VALUES ('agent', 'a1', 'total', 3, 'hard', 'reject', '升级后')"
                )
                conn.commit()
                self.assertEqual(_quota_row(from_v9, "agent", "a1")["max_requests"], 3)
            finally:
                conn.close()
            self.assertEqual(max(versions), 13)
            self.assertEqual(sorted(rows), sorted(seeded), "升级后既有 quota_policies 配置不得丢失或改写")

            # v10（含已退场 customer）升到 v13：既有六类保留、customer 行按 v11 语义清除。
            from_v10 = root / "from-v10.db"
            _apply_chain(from_v10, "REGISTRY", stop_version=10)
            conn = sqlite3.connect(from_v10)
            try:
                for scope in LEGACY_SCOPES + ("customer",):
                    conn.execute(
                        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests,"
                        " limit_mode, overage_action, reason) VALUES (?, ?, 'month', 9, 'hard', 'reject', 'v10')",
                        (scope, f"v10-{scope}"),
                    )
                conn.commit()
            finally:
                conn.close()

            _apply_chain(from_v10, "REGISTRY")
            remaining = {(row["scope_kind"], row["scope_id"]) for row in _all_quota_rows(from_v10)}
            self.assertEqual(remaining, {(scope, f"v10-{scope}") for scope in LEGACY_SCOPES})
            conn = sqlite3.connect(from_v10)
            try:
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO quota_policies (scope_kind, scope_id, period)"
                        " VALUES ('customer', 'late-customer', 'month')"
                    )
            finally:
                conn.close()


# ─── 管理面 ASGI 环境（全新/升级；桩网关按网关契约写临时登记库与审计）──────────


class _FakeQuotaAdmin:
    """桩网关：按网关 admin apply 契约校验/写登记库 quota_policies 并写 admin_changes。"""

    def __init__(self, registry: Path) -> None:
        self.registry = registry
        self.calls: list[tuple[dict, bool]] = []

    @staticmethod
    def _existing(conn: sqlite3.Connection, scope_kind: str, scope_id: str) -> dict | None:
        row = conn.execute(
            "SELECT * FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
            (scope_kind, scope_id),
        ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _normalized(op: dict) -> dict:
        return {
            "scope_kind": str(op.get("scope_kind") or ""),
            "scope_id": str(op.get("scope_id") or ""),
            "period": str(op.get("period") or "month"),
            "max_amount_micros": op.get("max_amount_micros"),
            "max_tokens": op.get("max_tokens"),
            "max_requests": op.get("max_requests"),
            "rpm": op.get("rpm"),
            "tpm": op.get("tpm"),
            "concurrency": op.get("concurrency"),
            "limit_mode": str(op.get("limit_mode") or "soft"),
            "overage_action": str(op.get("overage_action") or "alert"),
            "reason": str(op.get("reason") or ""),
        }

    @staticmethod
    def _ensure_audit(conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS admin_changes ("
            "change_id TEXT PRIMARY KEY, payload_sha256 TEXT NOT NULL DEFAULT '', ts TEXT NOT NULL,"
            " actor TEXT, source_ip TEXT NOT NULL DEFAULT '', reason TEXT, ops_json TEXT NOT NULL,"
            " result TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'config', scope TEXT,"
            " detail TEXT NOT NULL DEFAULT '', changes_json TEXT NOT NULL DEFAULT '[]')"
        )

    async def run(self, doc: dict, plan_only: bool):
        snapshot = json.loads(json.dumps(doc, ensure_ascii=False))
        self.calls.append((snapshot, plan_only))
        ops = snapshot.get("ops") or []
        changes: list[dict] = []
        errors: list[str] = []
        conn = sqlite3.connect(self.registry)
        conn.row_factory = sqlite3.Row
        try:
            for op in ops:
                name = str(op.get("op") or "")
                kind = str(op.get("scope_kind") or "")
                scope_id = str(op.get("scope_id") or "")
                if name not in ("quota.upsert", "quota.remove"):
                    errors.append(f"未知操作：{name}")
                    changes.append({"op": name, "id": None, "before": None, "after": None})
                    continue
                before = self._existing(conn, kind, scope_id)
                if name == "quota.upsert":
                    after = self._normalized(op)
                    changes.append({"op": name, "id": f"{kind}/{scope_id}", "before": before, "after": after})
                else:
                    if before is None:
                        errors.append(f"配额策略不存在：{kind}/{scope_id}")
                    changes.append({"op": name, "id": f"{kind}/{scope_id}", "before": before, "after": None})

            report = {
                "ok": not errors,
                "mode": "plan" if plan_only else "apply",
                "change_id": snapshot.get("change_id"),
                "changes": changes,
                "errors": errors,
                "reload_required": True,
            }
            if plan_only:
                return (0 if not errors else 2), report, None, None
            if errors:
                return 2, report, None, None

            for op in ops:
                name = str(op.get("op") or "")
                normalized = self._normalized(op)
                if name == "quota.upsert":
                    conn.execute(
                        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros,"
                        " max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action,"
                        " reason, updated_by, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT(scope_kind, scope_id) DO UPDATE SET period = excluded.period,"
                        " max_amount_micros = excluded.max_amount_micros, max_tokens = excluded.max_tokens,"
                        " max_requests = excluded.max_requests, rpm = excluded.rpm, tpm = excluded.tpm,"
                        " concurrency = excluded.concurrency, limit_mode = excluded.limit_mode,"
                        " overage_action = excluded.overage_action, reason = excluded.reason,"
                        " updated_by = excluded.updated_by, updated_at = excluded.updated_at",
                        (
                            normalized["scope_kind"],
                            normalized["scope_id"],
                            normalized["period"],
                            normalized["max_amount_micros"],
                            normalized["max_tokens"],
                            normalized["max_requests"],
                            normalized["rpm"],
                            normalized["tpm"],
                            normalized["concurrency"],
                            normalized["limit_mode"],
                            normalized["overage_action"],
                            normalized["reason"],
                            str(snapshot.get("actor") or ""),
                            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        ),
                    )
                else:
                    conn.execute(
                        "DELETE FROM quota_policies WHERE scope_kind = ? AND scope_id = ?",
                        (normalized["scope_kind"], normalized["scope_id"]),
                    )
            self._ensure_audit(conn)
            conn.execute(
                "INSERT OR REPLACE INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip,"
                " reason, ops_json, result, category, scope, detail, changes_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(snapshot.get("change_id") or ""),
                    hashlib.sha256(
                        json.dumps(ops, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    ).hexdigest(),
                    datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    str(snapshot.get("actor") or ""),
                    str(snapshot.get("source_ip") or ""),
                    str(snapshot.get("reason") or ""),
                    json.dumps(ops, ensure_ascii=False),
                    "applied",
                    "quota",
                    None,
                    "",
                    json.dumps(changes, ensure_ascii=False),
                ),
            )
            conn.commit()
            return 0, report, None, None
        except sqlite3.Error as exc:
            conn.rollback()
            failed = {
                "ok": False,
                "mode": "apply",
                "change_id": snapshot.get("change_id"),
                "changes": changes,
                "errors": [f"落库失败：{exc}"],
                "write_blocked": True,
                "reload_required": False,
            }
            return 4, failed, f"apply_failed: {exc}", None
        finally:
            conn.close()


class _AppEnv:
    """一套临时三库 + 管理面 ASGI 应用；fresh 用建表脚本，upgraded 用迁移链到最新。"""

    def __init__(self, root: Path, *, upgraded: bool) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.upgraded = upgraded
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        _make_registry(self.registry, upgraded=upgraded)
        _make_keys(self.keys, upgraded=upgraded)
        sqlite3.connect(self.usage).close()

        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        account, invite = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = account["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-506",
        }
        self.fake_admin = _FakeQuotaAdmin(self.registry)
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.perm.get_role(self.root_id)),
            mock.patch.object(main, "_run_admin", side_effect=self.fake_admin.run),
            mock.patch.object(
                main,
                "_gateway_reload",
                new=mock.AsyncMock(return_value={"called": True, "ok": True, "detail": None, "endpoint_count": 1}),
            ),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter(60, 100, 300)),
        ]
        self.client: httpx.AsyncClient | None = None

    def start(self) -> None:
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def close(self) -> None:
        if self.client is not None:
            await self.client.aclose()
            self.client = None
        for patcher in reversed(self.patches):
            patcher.stop()

    async def plan(self, op: dict, reason: str = "506 配额测试"):
        return await self.client.post("/api/change/plan", json={"ops": [op], "reason": reason})

    async def reauth(self, token: str, password: str = PASSWORD):
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": token, "password": password}
        )

    async def apply(self, token: str, proof: str):
        return await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": proof},
        )

    async def save_quota(self, op: dict, reason: str = "506 配额测试"):
        """走完整计划 → 二次验证 → 应用链路，返回 (plan_response, apply_response, change_id)。"""
        planned = await self.plan(op, reason)
        if planned.status_code != 200:
            return planned, None, None
        body = planned.json()
        token = body.get("change_token")
        proof = await self.reauth(token)
        if proof.status_code != 200:
            return planned, proof, body.get("change_id")
        applied = await self.apply(token, proof.json()["reauth_token"])
        return planned, applied, body.get("change_id")


def _quota_op(scope_kind: str, scope_id: str, **overrides) -> dict:
    op = {
        "op": "quota.upsert",
        "scope_kind": scope_kind,
        "scope_id": scope_id,
        "period": "month",
        "max_requests": 7,
        "limit_mode": "hard",
        "overage_action": "reject",
        "reason": "506-配额",
    }
    op.update(overrides)
    return op


def _quota_values(scope_kind: str, scope_id: str, **overrides) -> dict:
    values = {
        "scope_kind": scope_kind,
        "scope_id": scope_id,
        "period": "month",
        "max_requests": "7",
        "max_tokens": "",
        "max_amount_micros": "",
        "rpm": "",
        "tpm": "",
        "concurrency": "",
        "limit_mode": "hard",
        "overage_action": "reject",
        "reason": "506-配额",
    }
    values.update(overrides)
    return values


def _has_internal_leak(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in ("traceback", "internal server error", "sqlite3.operationalerror"))


class FreshRegistryAgentQuotaFlowTests(unittest.IsolatedAsyncioTestCase):
    """AC-1：全新建表脚本建库的管理面双线保存 Agent 配额、查询与审计。"""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agw506-ac1-")
        self.env = _AppEnv(Path(self.tmp.name), upgraded=False)
        self.env.start()

    async def asyncTearDown(self) -> None:
        await self.env.close()
        self.tmp.cleanup()

    async def test_ac1_fresh_registry_saves_agent_quota_via_page_and_chat_show_and_audit(self):
        env = self.env
        values = _quota_values("agent", "a1", max_requests="2", reason="Agent 预算与限流")

        # 页面表单与对话表单同口径校验通过，不写库。
        validated = await env.client.post(
            "/api/forms/validate", json={"kind": "quota_upsert", "values": values}
        )
        self.assertEqual(validated.status_code, 200, validated.text)
        self.assertTrue(validated.json().get("ok"), validated.text)
        self.assertEqual(chat_write.validate_values("quota_upsert", values), [])
        proposed = chat_write.propose("quota_upsert", values)
        self.assertTrue(proposed.get("ok"), proposed)
        self.assertEqual(proposed.get("op"), "quota.upsert")
        scope_field = next(field for field in proposed["form"]["fields"] if field["name"] == "scope_kind")
        self.assertIn("agent", [option["value"] for option in scope_field["options"]])
        self.assertEqual(_quota_row(env.registry, "agent", "a1"), None, "出表单阶段不得落库")

        # 页面线：计划（需要二次验证、不落库）→ 二次验证 → 应用。
        op = _quota_op("agent", "a1", max_requests=2, reason="Agent 预算与限流")
        planned = await env.plan(op, reason="Agent 预算与限流")
        self.assertEqual(planned.status_code, 200, planned.text)
        plan_body = planned.json()
        self.assertTrue(plan_body["report"]["ok"], plan_body)
        self.assertTrue(plan_body["reauth"]["required"], plan_body)
        self.assertEqual(plan_body["reauth"]["ops"], ["quota.upsert"])
        self.assertTrue(plan_body["change_token"], plan_body)
        self.assertNotIn(PASSWORD, planned.text)
        self.assertNotIn(KEY_SENTINEL, planned.text)
        self.assertIsNone(_quota_row(env.registry, "agent", "a1"), "计划阶段不得写库")

        proof = await env.reauth(plan_body["change_token"])
        self.assertEqual(proof.status_code, 200, proof.text)
        self.assertNotIn(PASSWORD, proof.text)
        applied = await env.apply(plan_body["change_token"], proof.json()["reauth_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        apply_body = applied.json()
        self.assertEqual(apply_body["exit_code"], 0, apply_body)
        self.assertTrue(apply_body["reload"]["ok"], apply_body)
        self.assertFalse(_has_internal_leak(applied.text), applied.text)
        self.assertNotIn(PASSWORD, applied.text)
        self.assertNotIn(KEY_SENTINEL, applied.text)

        row = _quota_row(env.registry, "agent", "a1")
        self.assertIsNotNone(row, "Agent 配额应成功落库")
        self.assertEqual(
            (row["period"], row["max_requests"], row["limit_mode"], row["overage_action"], row["reason"]),
            ("month", 2, "hard", "reject", "Agent 预算与限流"),
        )

        # 页面 /api/quotas 与对话 list_quotas 同源显示该配置。
        page = await env.client.get("/api/quotas")
        self.assertEqual(page.status_code, 200, page.text)
        page_policies = page.json()["policies"]
        page_agent = next(
            (p for p in page_policies if p["scope_kind"] == "agent" and p["scope_id"] == "a1"), None
        )
        self.assertIsNotNone(page_agent, page_policies)
        self.assertEqual(page_agent["max_requests"], 2)
        chat_quotas = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(chat_quotas.get("ok"), chat_quotas)
        chat_agent = next(
            (p for p in chat_quotas["policies"] if p["scope_kind"] == "agent" and p["scope_id"] == "a1"),
            None,
        )
        self.assertIsNotNone(chat_agent, chat_quotas)
        for field in ("period", "max_requests", "max_tokens", "max_amount_micros", "limit_mode", "overage_action"):
            self.assertEqual(chat_agent[field], page_agent[field], f"页面与对话配额字段不一致：{field}")

        # 审计可查：登记库 admin_changes（quota 分类）与管理库统一确认审计都有记录，且无敏感信息。
        changes = await env.client.get("/api/changes?category=quota")
        self.assertEqual(changes.status_code, 200, changes.text)
        audit_rows = changes.json()["changes"]
        matched = [item for item in audit_rows if item.get("change_id") == apply_body["change_id"]]
        self.assertTrue(matched, audit_rows)
        self.assertEqual(matched[0]["category"], "quota")
        self.assertEqual(matched[0]["result"], "applied")
        self.assertTrue(
            any(
                isinstance(op, dict)
                and op.get("op") == "quota.upsert"
                and op.get("scope_kind") == "agent"
                and op.get("scope_id") == "a1"
                for op in matched[0]["ops"]
            ),
            matched[0]["ops"],
        )
        all_changes = await env.client.get("/api/changes")
        self.assertEqual(all_changes.status_code, 200, all_changes.text)
        self.assertTrue(
            any(
                item.get("execution_ref") == apply_body["change_id"]
                and item.get("kind") == "change_plan"
                for item in all_changes.json()["changes"]
            ),
            "统一确认审计应可查且关联同一 change_id",
        )
        for text in (changes.text, all_changes.text):
            self.assertNotIn(PASSWORD, text)
            self.assertNotIn(KEY_SENTINEL, text)
            self.assertFalse(_has_internal_leak(text))
        conn = sqlite3.connect(env.registry)
        try:
            audit_dump = json.dumps(
                conn.execute("SELECT * FROM admin_changes").fetchall(), ensure_ascii=False
            )
        finally:
            conn.close()
        self.assertIn(apply_body["change_id"], audit_dump)
        self.assertNotIn(PASSWORD, audit_dump)
        self.assertNotIn(KEY_SENTINEL, audit_dump)

        # 对话线：放宽上限经共享链路应用后，页面与对话都显示新值。
        relaxed_op = _quota_op("agent", "a1", max_requests=100, reason="放宽 Agent 配额")
        planned_relax, applied_relax, _ = await env.save_quota(relaxed_op, reason="放宽 Agent 配额")
        self.assertEqual(planned_relax.status_code, 200, planned_relax.text)
        self.assertEqual(applied_relax.status_code, 200, applied_relax.text)
        self.assertEqual((await env.client.get("/api/quotas")).status_code, 200)
        relaxed_chat = chat_tools.dispatch("list_quotas", {})
        relaxed_agent = next(
            p for p in relaxed_chat["policies"] if p["scope_kind"] == "agent" and p["scope_id"] == "a1"
        )
        self.assertEqual(relaxed_agent["max_requests"], 100)

        # 清空配额后库、页面与对话查询同步消失。
        removed_plan, removed_apply, _ = await env.save_quota(
            {"op": "quota.remove", "scope_kind": "agent", "scope_id": "a1"}, reason="清空 Agent 配额"
        )
        self.assertEqual(removed_plan.status_code, 200, removed_plan.text)
        self.assertEqual(removed_apply.status_code, 200, removed_apply.text)
        self.assertEqual(removed_apply.json()["exit_code"], 0)
        self.assertIsNone(_quota_row(env.registry, "agent", "a1"))
        page_after = await env.client.get("/api/quotas")
        self.assertEqual(page_after.status_code, 200, page_after.text)
        self.assertFalse(
            any(
                p["scope_kind"] == "agent" and p["scope_id"] == "a1"
                for p in page_after.json()["policies"]
            ),
            page_after.text,
        )
        chat_after = chat_tools.dispatch("list_quotas", {})
        self.assertTrue(chat_after.get("ok"), chat_after)
        self.assertFalse(
            any(
                p["scope_kind"] == "agent" and p["scope_id"] == "a1"
                for p in chat_after["policies"]
            ),
            chat_after,
        )


class FreshAndUpgradedQuotaParityTests(unittest.IsolatedAsyncioTestCase):
    """AC-2 / AC-3：新建安装与升级到最新的环境七类一致、不支持作用域拒绝零变化、既有六类不回归。"""

    async def _run_env(self, root: Path, label: str, check) -> object:
        env = _AppEnv(root / label, upgraded=(label == "upgraded"))
        env.start()
        try:
            return await check(env)
        finally:
            await env.close()

    async def test_ac2_fresh_and_upgraded_save_seven_scopes_with_same_results(self):
        results: dict[str, dict] = {}
        with tempfile.TemporaryDirectory(prefix="agw506-parity-") as tmp:
            root = Path(tmp)

            async def check(env: _AppEnv) -> dict:
                for scope in SUPPORTED_SCOPES:
                    scope_id = SCOPE_IDS[scope]
                    reason = f"506-{scope}"
                    op = _quota_op(scope, scope_id, max_requests=11, reason=reason)
                    planned, applied, _ = await env.save_quota(op, reason=reason)
                    self.assertEqual(planned.status_code, 200, f"{scope}: {planned.text}")
                    self.assertEqual(applied.status_code, 200, f"{scope}: {applied.text}")
                    self.assertEqual(applied.json()["exit_code"], 0, f"{scope}: {applied.text}")
                    self.assertFalse(_has_internal_leak(applied.text), f"{scope}: {applied.text}")
                    row = _quota_row(env.registry, scope, scope_id)
                    self.assertIsNotNone(row, f"{scope} 应落库")
                    self.assertEqual((row["max_requests"], row["reason"]), (11, reason))

                page = await env.client.get("/api/quotas")
                self.assertEqual(page.status_code, 200, page.text)
                visible = sorted(
                    (
                        p["scope_kind"], p["scope_id"], p["period"], p["max_requests"],
                        p["limit_mode"], p["overage_action"],
                    )
                    for p in page.json()["policies"]
                )
                chat = chat_tools.dispatch("list_quotas", {})
                self.assertTrue(chat.get("ok"), chat)
                chat_visible = sorted(
                    (
                        p["scope_kind"], p["scope_id"], p["period"], p["max_requests"],
                        p["limit_mode"], p["overage_action"],
                    )
                    for p in chat["policies"]
                )
                self.assertEqual(chat_visible, visible, "页面与对话查询应同源")
                rows = [
                    {k: v for k, v in row.items() if k not in ("updated_by", "updated_at")}
                    for row in _all_quota_rows(env.registry)
                ]
                return {"visible": visible, "rows": rows}

            for label in ("fresh", "upgraded"):
                results[label] = await self._run_env(root, label, check)

            expected = sorted(
                (scope, SCOPE_IDS[scope], "month", 11, "hard", "reject") for scope in SUPPORTED_SCOPES
            )
            self.assertEqual(results["fresh"]["visible"], expected, "新建环境七类作用域查询结果不符")
            self.assertEqual(results["upgraded"]["visible"], expected, "升级环境七类作用域查询结果不符")
            self.assertEqual(
                results["fresh"]["rows"], results["upgraded"]["rows"], "新建与升级环境七类配置结果应一致"
            )

    async def test_ac2_fresh_and_upgraded_reject_unsupported_scopes_zero_change_readable_reason(self):
        outcomes: dict[str, dict] = {}
        with tempfile.TemporaryDirectory(prefix="agw506-reject-") as tmp:
            root = Path(tmp)

            async def check(env: _AppEnv) -> dict:
                planned, applied, _ = await env.save_quota(_quota_op("org", "o1", reason="基线"))
                self.assertEqual(applied.status_code, 200, applied.text)
                before = _all_quota_rows(env.registry)
                outcome: dict = {}
                for scope in UNSUPPORTED_SCOPES:
                    values = _quota_values(scope, SCOPE_IDS["agent"])
                    validated = await env.client.post(
                        "/api/forms/validate", json={"kind": "quota_upsert", "values": values}
                    )
                    self.assertEqual(validated.status_code, 422, f"{scope}: {validated.text}")
                    self.assertIn("范围类型", validated.text)
                    self.assertFalse(_has_internal_leak(validated.text), validated.text)

                    rejected = await env.plan(_quota_op(scope, SCOPE_IDS["agent"]), reason=f"拒绝-{scope}")
                    self.assertEqual(rejected.status_code, 422, f"{scope}: {rejected.text}")
                    body = rejected.json()
                    detail = str(body.get("detail") or "")
                    errors_text = json.dumps(body.get("errors") or [], ensure_ascii=False)
                    self.assertTrue(
                        "范围类型" in detail or "非法" in detail or "范围类型" in errors_text,
                        f"{scope}: {body}",
                    )
                    self.assertFalse(_has_internal_leak(rejected.text), rejected.text)
                    self.assertNotIn(PASSWORD, rejected.text)
                    self.assertNotIn(KEY_SENTINEL, rejected.text)
                    self.assertEqual(_all_quota_rows(env.registry), before, f"{scope} 拒绝后零变化")
                    outcome[scope] = {"status": rejected.status_code, "body": body}
                return outcome

            for label in ("fresh", "upgraded"):
                outcomes[label] = await self._run_env(root, label, check)

            for scope in UNSUPPORTED_SCOPES:
                self.assertEqual(
                    outcomes["fresh"][scope], outcomes["upgraded"][scope],
                    f"{scope} 两类环境拒绝结果应一致",
                )

    async def test_ac3_legacy_six_scopes_configure_modify_clear_on_fresh_and_upgraded(self):
        with tempfile.TemporaryDirectory(prefix="agw506-ac3-") as tmp:
            root = Path(tmp)

            async def check(env: _AppEnv) -> None:
                for scope in LEGACY_SCOPES:
                    scope_id = SCOPE_IDS[scope]
                    created = _quota_op(scope, scope_id, max_requests=20, reason=f"506-{scope}-建")
                    planned, applied, _ = await env.save_quota(created, reason=f"506-{scope}-建")
                    self.assertEqual(planned.status_code, 200, f"{scope}: {planned.text}")
                    self.assertEqual(applied.status_code, 200, f"{scope}: {applied.text}")
                    self.assertEqual(_quota_row(env.registry, scope, scope_id)["max_requests"], 20)

                    modified = _quota_op(scope, scope_id, max_requests=15, reason=f"506-{scope}-改")
                    planned, applied, _ = await env.save_quota(modified, reason=f"506-{scope}-改")
                    self.assertEqual(planned.status_code, 200, f"{scope}: {planned.text}")
                    self.assertEqual(applied.status_code, 200, f"{scope}: {applied.text}")
                    row = _quota_row(env.registry, scope, scope_id)
                    self.assertEqual((row["max_requests"], row["reason"]), (15, f"506-{scope}-改"))

                    removed = {"op": "quota.remove", "scope_kind": scope, "scope_id": scope_id}
                    planned, applied, _ = await env.save_quota(removed, reason=f"506-{scope}-清")
                    self.assertEqual(planned.status_code, 200, f"{scope}: {planned.text}")
                    self.assertEqual(applied.status_code, 200, f"{scope}: {applied.text}")
                    self.assertIsNone(_quota_row(env.registry, scope, scope_id), f"{scope} 应已清空")
                    for response in (planned, applied):
                        self.assertFalse(_has_internal_leak(response.text), response.text)
                        self.assertNotIn(PASSWORD, response.text)
                        self.assertNotIn(KEY_SENTINEL, response.text)

            for label in ("fresh", "upgraded"):
                await self._run_env(root, label, check)


if __name__ == "__main__":
    unittest.main()
