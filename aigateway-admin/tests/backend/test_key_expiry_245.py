"""议题 #245：密钥到期自动失效（AC-1~AC-4 与两项展示层实现交付）后端测试。

测试方案：docs/test/245-密钥到期自动失效.md。本文件只放测试与测试夹具，不改实现。
- AC-1：页面路径（/api/change/plan → 二次验证 → /api/change/apply）签发带时区到期密钥，
  列表显示同一时刻；到期后经 key.set_expiry 改到将来恢复；全程不重载、审计可查。
- AC-2：对话 list_keys/A2UI 与 /api/keys 状态、到期逐项一致；对话 key_create/key_set_expiry
  表单预填、校验、二次验证与明文一次性；老库缺 expires_at 列时对话不显示「永不过期」（新行为，RED）。
- AC-3：非法/过去/无时区/不可解析到期在计划入口被拒且不落库；expiry_invalid 失败关闭与
  revoked 优先；网关未识别到期能力拦截 key.create/key.set_expiry；老库缺列列表不带到期、
  写入被拒并指名缺列。
- AC-4：无权限/跨范围、取消、缺/错二次验证零变化且不返回明文；正确验证成功且审计可查。

时间全部相对当前 UTC 计算，不写死绝对日期；身份库/管理库/登记库/用量库均为临时 SQLite。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!"
WRONG_PASSWORD = "StrongPassw0rd!-wrong"
# 夹具一次性明文哨兵：明显不是真实密钥，不进文档、不进证据。
PLAINTEXT_SENTINEL = "agw-245-sentinel-" + "s" * 64
HASH_SENTINEL_PREFIX = "H245-SENTINEL-"


def _utc(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def _plus8(delta: timedelta) -> str:
    tz = timezone(timedelta(hours=8))
    return (datetime.now(timezone.utc) + delta).astimezone(tz).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _instant(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def _normalize_utc_z(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


FUTURE_Z = _utc(timedelta(days=30))
SOON_Z = _utc(timedelta(days=1))
PAST_Z = _utc(-timedelta(days=1))
FUTURE_PLUS8 = _plus8(timedelta(days=30))
PAST_PLUS8 = _plus8(-timedelta(days=1))


def _identity_db(path: Path, *, with_expiry_column: bool = True) -> None:
    expires_col = "expires_at TEXT," if with_expiry_column else ""
    conn = sqlite3.connect(path)
    conn.executescript(
        f"""
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT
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
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT,
            {expires_col}
            key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT,
            blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
            is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
        );
        """
    )
    conn.executescript(
        """
        INSERT INTO organizations VALUES ('o-on','t1','internal',1,'研发部');
        INSERT INTO organizations VALUES ('o-other','t1','internal',1,'外部');
        INSERT INTO users VALUES ('u-on','t1','internal','alice','Alice','Alice',1,'active');
        INSERT INTO users VALUES ('u-other','t1','internal','carol','Carol','Carol',1,'active');
        INSERT INTO organization_memberships VALUES ('u-on','o-on','org_member',1);
        INSERT INTO organization_memberships VALUES ('u-other','o-other','org_member',1);
        INSERT INTO teams VALUES ('tm-on','t1','o-on','团队一','team-one','研发团队',1);
        INSERT INTO teams VALUES ('tm-other','t1','o-other','团队二','team-two','外部团队',1);
        INSERT INTO team_memberships VALUES ('tm-on','u-on','admin',1);
        INSERT INTO team_memberships VALUES ('tm-other','u-other','admin',1);
        INSERT INTO projects VALUES ('p-on','t1','tm-on','proj-one','项目一','研发项目',1);
        INSERT INTO agents VALUES ('a-on','t1','Agent 1',1,0);
        """
    )
    if with_expiry_column:
        rows = [
            # id, key_hash, enabled, expires_at, key_prefix, user_id, organization_id, team_id, project_id, blocked
            ("k-active", HASH_SENTINEL_PREFIX + "A", 1, FUTURE_Z, "agw-act", "u-on", "o-on", "tm-on", "p-on", 0),
            ("k-soon", HASH_SENTINEL_PREFIX + "S", 1, SOON_Z, "agw-soo", "u-on", "o-on", None, None, 0),
            ("k-null", HASH_SENTINEL_PREFIX + "N", 1, None, "agw-nul", "u-on", "o-on", None, None, 0),
            ("k-expired", HASH_SENTINEL_PREFIX + "E", 1, PAST_Z, "agw-exp", "u-on", "o-on", None, None, 0),
            ("k-expired-offset", HASH_SENTINEL_PREFIX + "O", 1, PAST_PLUS8, "agw-exo", "u-on", "o-on", None, None, 0),
            ("k-invalid", HASH_SENTINEL_PREFIX + "I", 1, "not-a-time", "agw-inv", "u-on", "o-on", None, None, 0),
            ("k-notz", HASH_SENTINEL_PREFIX + "Z", 1, PAST_Z[:19], "agw-ntz", "u-on", "o-on", None, None, 0),
            ("k-revoked-expired", HASH_SENTINEL_PREFIX + "R", 0, PAST_Z, "agw-rve", "u-on", "o-on", None, None, 0),
            ("k-other", HASH_SENTINEL_PREFIX + "X", 1, FUTURE_Z, "agw-oth", "u-other", "o-other", "tm-other", None, 0),
        ]
        for key_id, key_hash, enabled, expires_at, prefix, user_id, org_id, team_id, project_id, blocked in rows:
            conn.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, created_at, "
                "note, allowed_models, blocked, key_alias, user_id, organization_id, team_id, project_id, "
                "agent_id, is_service_account, metadata) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key_id, "t1", key_hash, enabled, expires_at, prefix, "2026-12-01T00:00:00Z",
                    "", None, blocked, "", user_id, org_id, team_id, project_id, None, 0, None,
                ),
            )
    else:
        conn.execute(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, created_at, note, "
            "allowed_models, blocked, key_alias, user_id, organization_id, team_id, project_id, agent_id, "
            "is_service_account, metadata) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "k-legacy", "t1", HASH_SENTINEL_PREFIX + "L", 1, "agw-leg", "2026-12-01T00:00:00Z",
                "", None, 0, "", "u-on", "o-on", None, None, None, 0, None,
            ),
        )
    conn.commit()
    conn.close()


def _registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);
        CREATE TABLE endpoints (
            id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
            upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER
        );
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);
        INSERT INTO endpoints VALUES ('e-alpha','deepseek','m-alpha','openai_chat','m-alpha','https://example.invalid','chat',10,1);
        INSERT INTO settings (key, value) VALUES ('usage.day_offset', '+00:00');
        """
    )
    conn.commit()
    conn.close()


def _usage_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE usage_daily (
            day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL,
            project_id TEXT NOT NULL, application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL,
            model TEXT NOT NULL, provider TEXT NOT NULL, endpoint_id TEXT NOT NULL,
            status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
            rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
            cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
            PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id,
                         model, provider, endpoint_id, status_code)
        );
        INSERT INTO usage_meta (key, value) VALUES ('day_offset_minutes', '0');
        """
    )
    conn.commit()
    conn.close()


def _has_expiry_column(path: Path) -> bool:
    conn = sqlite3.connect(path)
    try:
        return any(row[1] == "expires_at" for row in conn.execute("PRAGMA table_info(virtual_keys)"))
    finally:
        conn.close()


def _public_key_row(conn: sqlite3.Connection, key_id: str) -> dict | None:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT id, enabled, expires_at, key_prefix, blocked, user_id, organization_id, team_id, "
        "project_id, agent_id, is_service_account FROM virtual_keys WHERE id = ?",
        (key_id,),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    out.pop("id", None)
    out["enabled"] = bool(out["enabled"])
    out["blocked"] = bool(out["blocked"])
    out["is_service_account"] = bool(out["is_service_account"])
    return out


class KeyExpiryBackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.keys_legacy = root / "keys-legacy.db"
        self.usage = root / "usage.db"
        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        root_acc, inv = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(inv["token"], PASSWORD)
        self.root_id = root_acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")
        ops_acc, ops_inv = self.store.create_account("ops", "internal", "Ops", created_by=self.root_id)
        self.store.accept_invite(ops_inv["token"], PASSWORD)
        self.ops_id = ops_acc["id"]
        self.perm.set_role(self.ops_id, "ops", updated_by="test")
        ext_acc, ext_inv = self.store.create_account("ext", "external", "Ext", created_by=self.root_id)
        self.store.accept_invite(ext_inv["token"], PASSWORD)
        self.ext_id = ext_acc["id"]
        self.perm.set_role(self.ext_id, "org_admin", updated_by="test")

        _identity_db(self.keys, with_expiry_column=True)
        _identity_db(self.keys_legacy, with_expiry_column=False)
        for path in (self.keys, self.keys_legacy):
            conn = sqlite3.connect(path)
            conn.execute(
                "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) "
                "VALUES (?, 'o-on', 'org_admin', 1)",
                (self.ext_id,),
            )
            conn.commit()
            conn.close()
        _registry_db(self.registry)
        _usage_db(self.usage)

        self.ctx = self._ctx(self.root_id, "root")
        self.run_admin_calls: list[dict] = []
        self.reload_calls: list[str] = []
        self.gateway_sees_expiry = True

        async def fake_gateway_reload():
            self.reload_calls.append("reload")
            return {"called": True, "ok": True, "detail": None, "endpoint_count": 1}

        async def fake_gateway_sees_expiry():
            return self.gateway_sees_expiry

        async def fake_run_admin(doc, plan_only):
            self.run_admin_calls.append({"doc": doc, "plan_only": plan_only})
            ops = [op for op in doc.get("ops", []) if isinstance(op, dict)]
            keys_path = Path(main.KEYS_DB)
            if not _has_expiry_column(keys_path):
                for op in ops:
                    if (op.get("op") == "key.create" and op.get("expires_at")) or op.get("op") == "key.set_expiry":
                        report = {
                            "ok": False,
                            "errors": ["缺少列：virtual_keys.expires_at（无法写入到期时间）"],
                            "reload_required": False,
                        }
                        return (2, report, "exit 2", None)
            changes: list[dict] = []
            secret = None
            conn = sqlite3.connect(keys_path)
            conn.row_factory = sqlite3.Row
            try:
                for op in ops:
                    name = op.get("op")
                    if name == "key.create":
                        key_id = str(op.get("id") or ("k-new-" + doc["change_id"]))
                        expires = _normalize_utc_z(op["expires_at"]) if op.get("expires_at") else None
                        after = {
                            "id": key_id,
                            "enabled": True,
                            "expires_at": expires,
                            "key_prefix": "agw-new",
                            "user_id": op.get("user_id"),
                            "team_id": op.get("team_id"),
                            "organization_id": op.get("organization_id"),
                            "agent_id": op.get("agent_id"),
                        }
                        changes.append({"op": "key.create", "id": key_id, "after": after})
                        if not plan_only:
                            key_hash = hashlib.sha256(PLAINTEXT_SENTINEL.encode()).hexdigest()
                            conn.execute(
                                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, "
                                "created_at, note, allowed_models, blocked, key_alias, user_id, organization_id, "
                                "team_id, project_id, agent_id, is_service_account, metadata) "
                                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (
                                    key_id, "t1", key_hash, 1, expires, "agw-new",
                                    _utc(timedelta(0)), op.get("note") or "", None, 0,
                                    op.get("key_alias") or "", op.get("user_id"), op.get("organization_id"),
                                    op.get("team_id"), op.get("project_id"), op.get("agent_id"), 0, None,
                                ),
                            )
                            secret = PLAINTEXT_SENTINEL
                    elif name == "key.set_expiry":
                        key_id = str(op.get("id") or "")
                        before = _public_key_row(conn, key_id)
                        if before is None:
                            return (
                                2,
                                {"ok": False, "errors": ["密钥不存在：" + key_id], "reload_required": False},
                                "exit 2",
                                None,
                            )
                        new_expires = _normalize_utc_z(op["expires_at"]) if op.get("expires_at") else None
                        after = {**before, "expires_at": new_expires}
                        changes.append(
                            {"op": "key.set_expiry", "id": key_id, "before": before, "after": after}
                        )
                        if not plan_only:
                            conn.execute(
                                "UPDATE virtual_keys SET expires_at = ? WHERE id = ?",
                                (new_expires, key_id),
                            )
                    else:
                        return (2, {"ok": False, "errors": ["未支持的测试操作：" + str(name)]}, "exit 2", None)
                if not plan_only:
                    conn.commit()
            finally:
                conn.close()
            report = {"ok": True, "changes": changes, "reload_required": False}
            return (0, report, "exit 0", secret)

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
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.perm.get_role(account_id)),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_gateway_sees_expiry", side_effect=fake_gateway_sees_expiry),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", {}),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter(60, 10, 300)),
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

    # ── 助手 ──────────────────────────────────────────────────────────────

    def _ctx(self, account_id: str, login_name: str) -> dict:
        return {
            "account_id": account_id,
            "login_name": login_name,
            "display_name": login_name,
            "kind": "internal",
            "session_id": "sess-245",
        }

    def _rows(self, path: Path | None = None) -> list[dict]:
        target = path or Path(main.KEYS_DB)
        conn = sqlite3.connect(target)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT * FROM virtual_keys ORDER BY id").fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def _db_snapshot(self, path: Path | None = None) -> list[tuple]:
        target = path or Path(main.KEYS_DB)
        conn = sqlite3.connect(target)
        try:
            has_expiry = _has_expiry_column(target)
            if has_expiry:
                rows = conn.execute(
                    "SELECT id, enabled, expires_at, blocked FROM virtual_keys ORDER BY id"
                ).fetchall()
            else:
                rows = conn.execute("SELECT id, enabled, blocked FROM virtual_keys ORDER BY id").fetchall()
            return [tuple(row) for row in rows]
        finally:
            conn.close()

    def _set_expiry(self, key_id: str, value: str | None, path: Path | None = None) -> None:
        target = path or Path(main.KEYS_DB)
        conn = sqlite3.connect(target)
        conn.execute("UPDATE virtual_keys SET expires_at = ? WHERE id = ?", (value, key_id))
        conn.commit()
        conn.close()

    def _write_confirm_events(self) -> list[dict]:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT method, detail FROM admin_auth_events WHERE event = 'write_confirmed' ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        out = []
        for row in rows:
            detail = json.loads(row["detail"] or "{}")
            out.append({"method": row["method"], **detail})
        return out

    async def _plan(self, ops: list[dict], reason: str = "245 测试"):
        return await self.client.post("/api/change/plan", json={"ops": ops, "reason": reason})

    async def _reauth(self, change_token: str, password: str):
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": change_token, "password": password}
        )

    async def _apply(self, change_token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof is not None else None
        return await self.client.post(
            "/api/change/apply", json={"change_token": change_token}, headers=headers
        )

    # ── AC-1：页面路径签发带到期、到点失效、改到将来恢复、不重载 ───────────

    async def test_ac1_issue_with_expiry_shows_same_instant_and_expired_key_recovers_without_reload(self):
        issue_op = {
            "op": "key.create",
            "user_id": "u-on",
            "organization_id": "o-on",
            "expires_at": FUTURE_PLUS8,
        }
        plan = await self._plan([issue_op], reason="AC-1 带时区到期签发")
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertTrue(body["reauth"]["required"], "key.create 必须二次验证")
        self.assertEqual(body["reauth"]["ops"], ["key.create"])
        self.assertEqual(body["report"]["reload_required"], False, "签发带到期不需要重载")
        token = body["change_token"]
        self.assertTrue(token, "三项齐备应签发 change_token")
        before = self._db_snapshot()
        self.assertEqual(len(self.run_admin_calls), 1)
        self.assertTrue(self.run_admin_calls[0]["plan_only"])
        self.assertEqual(self._db_snapshot(), before, "预览不写库")

        # 取消/不应用：零变化
        self.assertEqual(self._db_snapshot(), before, "取消零变化")

        # 缺二次验证：403 且零变化、不返回明文
        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(self._db_snapshot(), before)
        self.assertNotIn(PLAINTEXT_SENTINEL, missing.text)

        # 错二次验证：401 且零变化
        wrong = await self._reauth(token, WRONG_PASSWORD)
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self.assertEqual(self._db_snapshot(), before)
        self.assertNotIn(PLAINTEXT_SENTINEL, wrong.text)

        # 正确二次验证后应用：落库、不重载、明文只出现一次、审计可查
        issued = await self._reauth(token, PASSWORD)
        self.assertEqual(issued.status_code, 200, issued.text)
        proof = issued.json()["reauth_token"]
        self.assertNotIn(PASSWORD, issued.text)
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body["exit_code"], 0)
        self.assertFalse(applied_body["reload"]["called"], "密钥变更不需要重载")
        self.assertEqual(self.reload_calls, [])
        self.assertEqual(applied_body["secret"], PLAINTEXT_SENTINEL, "明文只在首次成功应用响应出现")
        self.assertNotIn(PASSWORD, applied.text)
        self.assertNotIn(proof, applied.text)
        change_id = applied_body["change_id"]
        new_id = applied_body["report"]["changes"][0]["id"]
        replay = await self._apply(token, proof)
        self.assertEqual(replay.status_code, 422)
        self.assertNotIn(PLAINTEXT_SENTINEL, replay.text, "重放不返回明文")
        self.assertEqual(len(self.run_admin_calls), 2, "只应用一次")

        # 列表与详情：到期时刻与填写为同一时刻（+08:00 归一为 UTC Z），且不含明文/哈希
        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        row = {item["id"]: item for item in listed.json()["keys"]}[new_id]
        self.assertEqual(row["status"], "active")
        self.assertEqual(_instant(row["expires_at"]), _instant(FUTURE_PLUS8), "列表到期时刻与填写同一时刻")
        self.assertNotIn(PLAINTEXT_SENTINEL, listed.text)
        self.assertNotIn("key_hash", row)
        detail = await self.client.get(f"/api/keys/{new_id}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(_instant(detail.json()["key"]["expires_at"]), _instant(FUTURE_PLUS8))
        self.assertNotIn(PLAINTEXT_SENTINEL, detail.text)

        # 审计可查：管理面统一确认审计与 /api/changes 投影
        events = self._write_confirm_events()
        self.assertTrue(
            any(item.get("execution_ref") == change_id for item in events),
            "应用成功应写统一确认审计：%s" % (events,),
        )
        changes = await self.client.get("/api/changes?limit=50")
        self.assertEqual(changes.status_code, 200, changes.text)
        self.assertTrue(
            any(
                item.get("execution_ref") == change_id and item.get("source") == "admin_auth_events"
                for item in changes.json()["changes"]
            ),
            "变更记录应可查本次确认",
        )

        # 时间流逝：库里到期时刻改到过去（相对当前），列表/详情立刻显示已过期
        self._set_expiry(new_id, PAST_Z)
        expired_row = {item["id"]: item for item in (await self.client.get("/api/keys")).json()["keys"]}[new_id]
        self.assertEqual(expired_row["status"], "expired")
        expired_detail = await self.client.get(f"/api/keys/{new_id}")
        self.assertEqual(expired_detail.json()["key"]["status"], "expired")

        # 改到将来：计划 → 二次验证 → 应用，下一次读取立即恢复启用中，不需要重载
        set_op = {"op": "key.set_expiry", "id": new_id, "expires_at": FUTURE_PLUS8}
        plan2 = await self._plan([set_op], reason="AC-1 过期密钥改到将来")
        self.assertEqual(plan2.status_code, 200, plan2.text)
        body2 = plan2.json()
        self.assertTrue(body2["reauth"]["required"], "key.set_expiry 必须二次验证")
        self.assertEqual(body2["reauth"]["ops"], ["key.set_expiry"])
        self.assertFalse(body2["report"]["reload_required"])
        self.assertEqual(
            body2["report"]["changes"][0]["after"]["expires_at"], FUTURE_Z, "预览显示归一后的改后时刻"
        )
        token2 = body2["change_token"]
        issued2 = await self._reauth(token2, PASSWORD)
        self.assertEqual(issued2.status_code, 200, issued2.text)
        applied2 = await self._apply(token2, issued2.json()["reauth_token"])
        self.assertEqual(applied2.status_code, 200, applied2.text)
        self.assertEqual(applied2.json()["exit_code"], 0)
        self.assertFalse(applied2.json()["reload"]["called"])
        self.assertEqual(self.reload_calls, [])
        self.assertNotIn("secret", applied2.json(), "改到期不返回明文")
        recovered_row = {item["id"]: item for item in (await self.client.get("/api/keys")).json()["keys"]}[new_id]
        self.assertEqual(recovered_row["status"], "active", "改到将来后立即恢复启用中")
        self.assertEqual(_instant(recovered_row["expires_at"]), _instant(FUTURE_PLUS8))

    # ── AC-2：对话查询/签发/调整到期与页面一致、敏感二次验证、明文一次性 ──

    async def test_ac2_chat_list_keys_and_a2ui_match_page_statuses_for_expiry_states(self):
        page = await self.client.get("/api/keys")
        self.assertEqual(page.status_code, 200, page.text)
        page_rows = {row["id"]: row for row in page.json()["keys"]}
        tool = chat_tools.tool_list_keys({}, self.ctx)
        self.assertTrue(tool["ok"], tool)
        tool_rows = {row["id"]: row for row in tool["keys"]}
        self.assertEqual(set(tool_rows), set(page_rows), "对话与页面返回同一批密钥")
        expected = {
            "k-active": ("active", "启用中"),
            "k-soon": ("active", "启用中"),
            "k-null": ("active", "启用中"),
            "k-expired": ("expired", "已过期"),
            "k-expired-offset": ("expired", "已过期"),
            "k-invalid": ("expiry_invalid", "到期时间无效"),
            "k-notz": ("expiry_invalid", "到期时间无效"),
            "k-revoked-expired": ("revoked", "已吊销"),
            "k-other": ("active", "启用中"),
        }
        for key_id, (status, text) in expected.items():
            with self.subTest(key_id=key_id):
                self.assertEqual(page_rows[key_id]["status"], status)
                self.assertEqual(tool_rows[key_id]["status"], status)
                detail = await self.client.get(f"/api/keys/{key_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["key"]["status"], status)
                if text is not None:
                    self.assertEqual(tool_rows[key_id]["status_text"], text)
                self.assertEqual(tool_rows[key_id].get("expires_at"), page_rows[key_id].get("expires_at"))

        serialized = json.dumps(tool, ensure_ascii=False)
        self.assertNotIn(HASH_SENTINEL_PREFIX, serialized)
        blocks, diag = chat_a2ui.blocks_for_tool("list_keys", tool, "p")
        self.assertEqual(diag, [])
        block_text = json.dumps(blocks, ensure_ascii=False)
        self.assertNotIn(HASH_SENTINEL_PREFIX, block_text)
        table = next(block for block in blocks if block.get("component") == "Table")
        columns = table["columns"]
        status_col = columns.index("状态")
        expiry_col = columns.index("到期")
        # #247：密钥列合并别名后为「前缀…（别名）」/「前缀…」，按省略号前的前缀定位行。
        rows_by_prefix = {str(row[0]).split("…", 1)[0]: row for row in table["rows"]}
        self.assertEqual(rows_by_prefix["agw-nul"][status_col], "启用中")
        self.assertEqual(rows_by_prefix["agw-nul"][expiry_col], "永不过期")
        self.assertEqual(rows_by_prefix["agw-exp"][status_col], "已过期")
        self.assertEqual(rows_by_prefix["agw-exo"][status_col], "已过期")
        self.assertEqual(rows_by_prefix["agw-inv"][status_col], "到期时间无效")
        self.assertEqual(rows_by_prefix["agw-ntz"][status_col], "到期时间无效")
        self.assertEqual(rows_by_prefix["agw-rve"][status_col], "已吊销")
        self.assertEqual(rows_by_prefix["agw-soo"][expiry_col], SOON_Z)

    async def test_ac2_chat_key_create_and_set_expiry_forms_chain_and_plaintext_once(self):
        created = chat_write.propose(
            "key_create",
            {"user_id": "u-on", "organization_id": "o-on", "expires_at": FUTURE_PLUS8},
        )
        self.assertTrue(created["ok"], created)
        expires_field = next(field for field in created["form"]["fields"] if field["name"] == "expires_at")
        self.assertEqual(expires_field["value"], FUTURE_PLUS8)
        self.assertEqual(created["prefill"]["expires_at"], FUTURE_PLUS8)

        active_prefill = chat_write.propose("key_set_expiry", {"id": "k-active"})
        self.assertTrue(active_prefill["ok"], active_prefill)
        self.assertEqual(active_prefill["prefill"]["current_expires_at"], FUTURE_Z)
        self.assertEqual(active_prefill["prefill"]["expires_at"], FUTURE_Z)

        expired_prefill = chat_write.propose("key_set_expiry", {"id": "k-expired"})
        self.assertTrue(expired_prefill["ok"], expired_prefill)
        self.assertEqual(expired_prefill["prefill"]["current_expires_at"], PAST_Z)
        self.assertEqual(
            expired_prefill["prefill"]["expires_at"], PAST_Z, "已过期密钥回显库内原到期，不自动置空（#210 AC-3）"
        )

        # 对话表单校验：过去/无时区/不可解析被拒，合法带时区通过
        naive_future = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
        for value in (PAST_Z, naive_future, "not-a-time"):
            with self.subTest(invalid_create_expiry=value):
                self.assertTrue(
                    chat_write.validate_values(
                        "key_create", {"user_id": "u-on", "organization_id": "o-on", "expires_at": value}
                    )
                )
            with self.subTest(invalid_set_expiry=value):
                self.assertTrue(
                    chat_write.validate_values("key_set_expiry", {"id": "k-active", "expires_at": value})
                )
        self.assertEqual(
            chat_write.validate_values(
                "key_create", {"user_id": "u-on", "organization_id": "o-on", "expires_at": FUTURE_PLUS8}
            ),
            [],
        )
        self.assertEqual(
            chat_write.validate_values("key_set_expiry", {"id": "k-active", "expires_at": ""}), []
        )

        # 对话签发（与页面共用同一计划/二次验证/落库链路）
        create_op = {
            "op": "key.create",
            "user_id": "u-on",
            "organization_id": "o-on",
            "expires_at": FUTURE_PLUS8,
        }
        plan = await self._plan([create_op], reason="AC-2 对话签发带到期")
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["reauth"]["required"])
        self.assertEqual(plan_body["reauth"]["ops"], ["key.create"])
        token = plan_body["change_token"]
        proof = (await self._reauth(token, PASSWORD)).json()["reauth_token"]
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        new_id = applied.json()["report"]["changes"][0]["id"]
        self.assertEqual(applied.json()["secret"], PLAINTEXT_SENTINEL)
        row = {item["id"]: item for item in (await self.client.get("/api/keys")).json()["keys"]}[new_id]
        self.assertEqual(row["status"], "active")
        self.assertEqual(_instant(row["expires_at"]), _instant(FUTURE_PLUS8))
        replay = await self._apply(token, proof)
        self.assertEqual(replay.status_code, 422)
        self.assertNotIn(PLAINTEXT_SENTINEL, replay.text)

        # 对话调整到期：过期密钥改到将来 → 立即恢复启用中、不重载、不返回明文
        set_op = {"op": "key.set_expiry", "id": "k-expired", "expires_at": FUTURE_PLUS8}
        plan2 = await self._plan([set_op], reason="AC-2 对话调整到期")
        self.assertEqual(plan2.status_code, 200, plan2.text)
        self.assertTrue(plan2.json()["reauth"]["required"])
        self.assertEqual(plan2.json()["reauth"]["ops"], ["key.set_expiry"])
        token2 = plan2.json()["change_token"]
        proof2 = (await self._reauth(token2, PASSWORD)).json()["reauth_token"]
        applied2 = await self._apply(token2, proof2)
        self.assertEqual(applied2.status_code, 200, applied2.text)
        self.assertFalse(applied2.json()["reload"]["called"])
        self.assertNotIn("secret", applied2.json())
        self.assertEqual(self.reload_calls, [])
        recovered = {item["id"]: item for item in (await self.client.get("/api/keys")).json()["keys"]}["k-expired"]
        self.assertEqual(recovered["status"], "active")
        self.assertEqual(_instant(recovered["expires_at"]), _instant(FUTURE_PLUS8))

    async def test_ac2_chat_list_keys_legacy_missing_expiry_column_does_not_show_never_expires(self):
        # 对照：列存在且到期为 NULL，对话结果与 A2UI 都显示「永不过期」
        tool_full = chat_tools.tool_list_keys({}, self.ctx)
        self.assertTrue(tool_full["ok"], tool_full)
        null_item = next(item for item in tool_full["keys"] if item["id"] == "k-null")
        blocks_full, diag_full = chat_a2ui.blocks_for_tool("list_keys", tool_full, "p")
        self.assertEqual(diag_full, [])
        table_full = next(block for block in blocks_full if block.get("component") == "Table")
        full_expiry_col = table_full["columns"].index("到期")
        self.assertEqual(
            {str(row[0]).split("…", 1)[0]: row for row in table_full["rows"]}["agw-nul"][full_expiry_col],
            "永不过期",
        )

        # 老库缺 expires_at 列：页面列表/详情不返回到期键、状态不误判过期（页面口径）
        with mock.patch.object(main, "KEYS_DB", str(self.keys_legacy)):
            page = await self.client.get("/api/keys")
            self.assertEqual(page.status_code, 200, page.text)
            legacy_page = {row["id"]: row for row in page.json()["keys"]}["k-legacy"]
            self.assertNotIn("expires_at", legacy_page, "页面列表缺列时不返回到期键")
            self.assertEqual(legacy_page["status"], "active", "老库缺列不得误判过期")
            detail = await self.client.get("/api/keys/k-legacy")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertNotIn("expires_at", detail.json()["key"])
            self.assertEqual(detail.json()["key"]["status"], "active")

            tool_legacy = chat_tools.tool_list_keys({}, self.ctx)
            self.assertTrue(tool_legacy["ok"], tool_legacy)
            legacy_item = next(item for item in tool_legacy["keys"] if item["id"] == "k-legacy")
            self.assertEqual(legacy_item["status"], "active", "老库缺列不误判过期")
            self.assertEqual(legacy_item["status_text"], "启用中")
            self.assertNotIn("key_hash", legacy_item)
            self.assertNotIn(HASH_SENTINEL_PREFIX, json.dumps(tool_legacy, ensure_ascii=False))

            def _expiry_shape(item: dict) -> dict:
                return {
                    key: value
                    for key, value in item.items()
                    if key not in ("id", "key_prefix", "subject_id", "org_id")
                }

            self.assertNotEqual(
                _expiry_shape(legacy_item),
                _expiry_shape(null_item),
                "缺列必须与「列存在且到期为 NULL」在对话只读结果里可区分（不返回到期键或返回明确标记）",
            )

            blocks_legacy, diag_legacy = chat_a2ui.blocks_for_tool("list_keys", tool_legacy, "p")
            self.assertEqual(diag_legacy, [])
            self.assertNotIn(
                "永不过期",
                json.dumps(blocks_legacy, ensure_ascii=False),
                "老库缺列对话不得显示「永不过期」",
            )
            table_legacy = next(block for block in blocks_legacy if block.get("component") == "Table")
            columns = table_legacy["columns"]
            legacy_row = next(
                row for row in table_legacy["rows"] if str(row[0]).split("…", 1)[0] == "agw-leg"
            )
            self.assertEqual(legacy_row[columns.index("状态")], "启用中", "状态列仍与页面一致")
            if "到期" in columns:
                self.assertEqual(
                    legacy_row[columns.index("到期")],
                    "库缺到期列",
                    "缺列时到期列要明确标注库缺到期列",
                )
            else:
                self.assertEqual(len(legacy_row), len(columns), "不渲染到期列时行宽与列一致")

    # ── AC-3：非法到期、状态优先级、网关未识别能力与老库缺列 ───────────────

    async def test_ac3_invalid_past_naive_unparseable_expiry_rejected_at_plan_without_write(self):
        now = datetime.now(timezone.utc)
        naive_future = (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
        bad_values = [
            ("past", PAST_Z),
            ("just_past", (now - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")),
            ("naive", naive_future),
            ("garbage", "not-a-time"),
            ("date_only", (now + timedelta(days=30)).strftime("%Y-%m-%d")),
            ("fractional", (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S") + ".123Z"),
            ("impossible", f"{now.year}-13-40T00:00:00Z"),
        ]
        before = self._db_snapshot()
        for label, value in bad_values:
            create_op = {"op": "key.create", "user_id": "u-on", "organization_id": "o-on", "expires_at": value}
            set_ops = [
                {"op": "key.set_expiry", "id": "k-active", "expires_at": value},
                {"op": "key.set_expiry", "id": "k-expired", "expires_at": value},
            ]
            for op in [create_op, *set_ops]:
                with self.subTest(op=op["op"], key=op.get("id"), label=label):
                    plan = await self._plan([op])
                    self.assertEqual(plan.status_code, 422, plan.text)
                    body = plan.json()
                    self.assertEqual(body.get("error"), "form_validation_failed", body)
                    self.assertTrue(
                        any(item.get("field") == "expires_at" for item in body.get("errors", [])),
                        body,
                    )
                    self.assertIsNone(body.get("change_token"))
                    self.assertEqual(main._plans, {}, "被拒计划不得写入计划表")
                    kind = "key_create" if op["op"] == "key.create" else "key_set_expiry"
                    values = (
                        {"user_id": "u-on", "organization_id": "o-on", "expires_at": value}
                        if kind == "key_create"
                        else {"id": op["id"], "expires_at": value}
                    )
                    self.assertTrue(chat_write.validate_values(kind, values), "对话表单同口径拒绝 " + label)
        self.assertEqual(self.run_admin_calls, [], "非法到期不得进入网关计划")
        self.assertEqual(self._db_snapshot(), before, "非法到期不得落库")
        for token in ("", "forged-change-token"):
            denied = await self._apply(token)
            self.assertEqual(denied.status_code, 422, denied.text)
            self.assertEqual(denied.json()["error"], "change_token_invalid")
        self.assertEqual(self._db_snapshot(), before)

    async def test_ac3_expiry_status_fail_closed_and_revoked_priority_in_keys_api(self):
        listed = await self.client.get("/api/keys")
        self.assertEqual(listed.status_code, 200, listed.text)
        rows = {row["id"]: row for row in listed.json()["keys"]}
        expectations = {
            "k-active": "active",
            "k-soon": "active",
            "k-null": "active",
            "k-expired": "expired",
            "k-expired-offset": "expired",
            "k-invalid": "expiry_invalid",
            "k-notz": "expiry_invalid",
            "k-revoked-expired": "revoked",
        }
        for key_id, expected in expectations.items():
            with self.subTest(key_id=key_id):
                self.assertEqual(rows[key_id]["status"], expected)
                detail = await self.client.get(f"/api/keys/{key_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["key"]["status"], expected)
        self.assertEqual(rows["k-expired-offset"]["expires_at"], PAST_PLUS8, "偏移写法原样返回，不判到期异常")
        self.assertEqual(rows["k-invalid"]["expires_at"], "not-a-time")
        self.assertNotEqual(rows["k-revoked-expired"]["status"], "expired", "吊销优先于到期")

    async def test_ac3_gateway_without_expiry_capability_rejects_key_create_and_set_expiry_plans(self):
        self.gateway_sees_expiry = False
        before = self._db_snapshot()
        cases = [
            {"op": "key.create", "user_id": "u-on", "organization_id": "o-on", "expires_at": FUTURE_PLUS8},
            {"op": "key.set_expiry", "id": "k-active", "expires_at": FUTURE_PLUS8},
        ]
        for op in cases:
            with self.subTest(op=op["op"]):
                plan = await self._plan([op])
                self.assertEqual(plan.status_code, 422, plan.text)
                body = plan.json()
                self.assertEqual(body["error"], "expiry_column_not_seen_by_gateway", body)
                detail = str(body.get("detail") or "")
                self.assertIn("expires_at", detail, "提示要指名缺的列")
                self.assertIn("不会生效", detail, "提示要说明到期时间不会生效")
                self.assertIn("重启网关", detail, "提示要给出补齐重启路径")
                self.assertIsNone(body.get("change_token"))
                self.assertNotIn("secret", body)
        self.assertEqual(main._plans, {})
        self.assertEqual(self.run_admin_calls, [], "未识别到期能力时不得调用网关计划")
        self.assertEqual(self._db_snapshot(), before)

        # 阳性对照：不带到期的 key.create 照常可预览
        plain = await self._plan([{"op": "key.create", "user_id": "u-on", "organization_id": "o-on"}])
        self.assertEqual(plain.status_code, 200, plain.text)
        self.assertTrue(plain.json()["report"]["ok"], plain.text)
        self.assertTrue(plain.json()["change_token"])

    async def test_ac3_gateway_expiry_probe_fails_closed(self):
        from server.system import change_flow

        class _Resp:
            def __init__(self, status_code=200, payload=None, invalid_json=False):
                self.status_code = status_code
                self._payload = payload
                self._invalid_json = invalid_json

            def json(self):
                if self._invalid_json:
                    raise ValueError("bad json")
                return self._payload

        class _Client:
            def __init__(self, result):
                self.result = result

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, headers=None):
                if isinstance(self.result, Exception):
                    raise self.result
                return self.result

        async def probe(result, token: str = "gw-admin-test-token") -> bool:
            with mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", token), mock.patch.object(
                main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"
            ), mock.patch.object(main, "_gateway_client", return_value=_Client(result)):
                return await change_flow._gateway_sees_expiry()

        self.assertTrue(await probe(_Resp(200, {"keys": {"gateway_sees": {"expires_at": True}}})))
        bad_results = [
            _Resp(200, {"keys": {"gateway_sees": {"expires_at": False}}}),
            _Resp(200, {"keys": {"gateway_sees": {}}}),
            _Resp(200, {"keys": {}}),
            _Resp(200, {"keys": {"gateway_sees": {"expires_at": "true"}}}),
            _Resp(200, None, invalid_json=True),
            _Resp(500, {"keys": {"gateway_sees": {"expires_at": True}}}),
            httpx.ConnectError("gateway down"),
        ]
        for result in bad_results:
            self.assertFalse(await probe(result), result)
        self.assertFalse(await probe(_Resp(200, {"keys": {"gateway_sees": {"expires_at": True}}}), token=""))

    async def test_ac3_legacy_keys_db_without_expiry_column_lists_no_expiry_and_rejects_expiry_writes(self):
        with mock.patch.object(main, "KEYS_DB", str(self.keys_legacy)):
            listed = await self.client.get("/api/keys")
            self.assertEqual(listed.status_code, 200, listed.text)
            legacy = {row["id"]: row for row in listed.json()["keys"]}["k-legacy"]
            self.assertNotIn("expires_at", legacy)
            self.assertEqual(legacy["status"], "active", "老库缺列不误判过期")
            detail = await self.client.get("/api/keys/k-legacy")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertNotIn("expires_at", detail.json()["key"])
            self.assertEqual(detail.json()["key"]["status"], "active")

            before = self._db_snapshot(self.keys_legacy)
            for op in (
                {"op": "key.create", "user_id": "u-on", "organization_id": "o-on", "expires_at": FUTURE_PLUS8},
                {"op": "key.set_expiry", "id": "k-legacy", "expires_at": FUTURE_PLUS8},
            ):
                with self.subTest(op=op["op"]):
                    plan = await self._plan([op])
                    self.assertEqual(plan.status_code, 200, plan.text)
                    body = plan.json()
                    self.assertEqual(body.get("exit_code"), 2, body)
                    self.assertFalse(body["report"]["ok"], body)
                    errors = "；".join(str(item) for item in body["report"].get("errors", []))
                    self.assertIn("virtual_keys.expires_at", errors, "被拒要指名缺的列")
                    self.assertIsNone(body.get("change_token"))
                    self.assertEqual(main._plans, {})
            self.assertEqual(self._db_snapshot(self.keys_legacy), before, "老库缺列带到期写入不得落库")

    # ── AC-4：权限、跨范围与零变化 ────────────────────────────────────────

    async def test_ac4_permission_and_scope_rejected_zero_change_no_plaintext(self):
        before = self._db_snapshot()
        # 无密钥写权限的内部角色（运维）：计划入口直接 403
        self.ctx = self._ctx(self.ops_id, "ops")
        for op in (
            {"op": "key.create", "user_id": "u-on", "organization_id": "o-on", "expires_at": FUTURE_PLUS8},
            {"op": "key.set_expiry", "id": "k-active", "expires_at": FUTURE_PLUS8},
        ):
            with self.subTest(role="ops", op=op["op"]):
                plan = await self._plan([op])
                self.assertEqual(plan.status_code, 403, plan.text)
                self.assertEqual(plan.json()["error"], "forbidden")
                self.assertIsNone(plan.json().get("change_token"))
                self.assertNotIn(PLAINTEXT_SENTINEL, plan.text)
        self.assertEqual(main._plans, {})
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(self._db_snapshot(), before)

        # 绑定 o-on 的组织管理员：跨范围签发/调整到期被拒且零变化
        self.ctx = self._ctx(self.ext_id, "ext")
        for op in (
            {"op": "key.create", "team_id": "tm-other", "expires_at": FUTURE_PLUS8},
            {"op": "key.create", "user_id": "u-other", "organization_id": "o-other", "expires_at": FUTURE_PLUS8},
            {"op": "key.set_expiry", "id": "k-other", "expires_at": FUTURE_PLUS8},
        ):
            with self.subTest(role="org_admin", op=op):
                plan = await self._plan([op])
                self.assertEqual(plan.status_code, 403, plan.text)
                self.assertEqual(plan.json()["error"], "forbidden")
                self.assertIsNone(plan.json().get("change_token"))
        self.assertEqual(main._plans, {})
        self.assertEqual(self.run_admin_calls, [])
        self.assertEqual(self._db_snapshot(), before)

        # 本组织范围可预览；取消（只预览不应用）零变化
        allowed = await self._plan([{"op": "key.set_expiry", "id": "k-active", "expires_at": FUTURE_Z}])
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertTrue(allowed.json()["change_token"])
        self.assertNotIn(PLAINTEXT_SENTINEL, allowed.text)
        self.assertEqual(self._db_snapshot(), before, "取消/只预览零变化")

        # 跨账号直接应用：平台管理员出计划，运维直接调 apply 被权限拒绝且零变化、无明文
        self.ctx = self._ctx(self.root_id, "root")
        root_plan = await self._plan([{"op": "key.set_expiry", "id": "k-active", "expires_at": FUTURE_Z}])
        self.assertEqual(root_plan.status_code, 200, root_plan.text)
        token = root_plan.json()["change_token"]
        self.ctx = self._ctx(self.ops_id, "ops")
        self.run_admin_calls.clear()
        denied_apply = await self._apply(token)
        self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
        self.assertEqual(denied_apply.json()["error"], "forbidden")
        self.assertNotIn(PLAINTEXT_SENTINEL, denied_apply.text)
        self.assertEqual(self._db_snapshot(), before)
        self.assertEqual(self.run_admin_calls, [])


if __name__ == "__main__":
    unittest.main()
