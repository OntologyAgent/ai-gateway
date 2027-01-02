"""议题 #249：重复提交与中断后的签发不重签、不再给明文（管理面 AC-1、AC-2、AC-4）。

只验证管理面 `/api/change/plan`、`/api/change/apply` 的响应形状、同令牌并发两条路径与
重复提交/权限/二次验证拒绝；网关真实落库、重放、补完、冲突与多进程并发由 Rust 测试覆盖
（`gateway/src/admin_apply/tests/key_write_tests.rs`、`gateway/tests/key_lifecycle.rs`）。

测试明文与哨兵都是明显的假值，不出现在断言消息和日志里。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

import server.main as main
from server.auth import bindings as auth_bindings
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore

PASSWORD = "StrongPassw0rd!249"
# 明显测试哨兵：不是真实密钥格式，只用于「出现次数 / 零泄露」断言。
PLAINTEXT_SENTINEL = "agw-test-sentinel-249-" + "s" * 40
PLAINTEXT_SENTINEL_2 = "agw-test-sentinel-249-" + "t" * 40
REPLAY_NOTE = (
    "这份变更之前已经应用过，不重复签发。"
    "明文只在第一次应用时给过，这次不再返回。没保存的话，到密钥列表里找到这把密钥、吊销后重新签发。"
)
COMPLETE_NOTE = (
    "上次的数据其实已经写入，这次只把变更记录补成「已应用」，不重复签发。"
    "明文只在第一次应用时给过，这次不再返回。没保存的话，到密钥列表里找到这把密钥、吊销后重新签发。"
)
OPS = [{"op": "key.create", "id": "k-new", "user_id": "sub-1", "organization_id": "org-a"}]


def _key_change(key_id: str, *, with_secret: bool = False) -> dict:
    change = {
        "op": "key.create",
        "id": key_id,
        "before": None,
        "after": {
            "id": key_id,
            "tenant_id": "t1",
            "enabled": True,
            "user_id": "sub-1",
            "organization_id": "org-a",
            "key_prefix": "agw-test",
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    if with_secret:
        change["secret"] = PLAINTEXT_SENTINEL
    return change


def _sendable(report: dict) -> dict:
    """模拟真实 `_run_admin`：把改动里的 secret 摘掉，由四元组最后一个值单独交回。"""
    copy = json.loads(json.dumps(report, ensure_ascii=False))
    for change in copy.get("changes", []):
        if isinstance(change, dict):
            change.pop("secret", None)
    return copy


class KeyDuplicateNoReissueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"

        store = AuthStore(str(self.admin))
        store.initialize()
        perm = PermissionStore(self.admin)
        acc, inv = store.create_account("root", "internal", "Root", created_by="bootstrap")
        store.accept_invite(inv["token"], PASSWORD)
        self.root_id = acc["id"]
        perm.set_role(self.root_id, "platform_admin", updated_by="test")
        self.store = store

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER);"
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, enabled INTEGER);"
            "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT,"
            " source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT, scope TEXT, detail TEXT,"
            " changes_json TEXT);"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            # #101 Q3：绑定角色密钥写前要求完整新身份模型表/列；夹具补齐 users/memberships/teams/projects/agents 必需列，
            # 保持本用例只验证跨绑定范围拒绝与二次验证零变化。
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT);"
            "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT, display_name TEXT,"
            " enabled INTEGER, status TEXT);"
            "CREATE TABLE organization_memberships (user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER,"
            " PRIMARY KEY (user_id, organization_id));"
            "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT, team_alias TEXT,"
            " description TEXT, enabled INTEGER);"
            "CREATE TABLE team_memberships (team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER,"
            " PRIMARY KEY (team_id, user_id));"
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, project_alias TEXT, name TEXT,"
            " description TEXT, enabled INTEGER);"
            "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled INTEGER,"
            " kill_switch INTEGER DEFAULT 0);"
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER,"
            " expires_at TEXT, key_prefix TEXT, created_at TEXT, user_id TEXT, organization_id TEXT, team_id TEXT,"
            " project_id TEXT, agent_id TEXT, is_service_account INTEGER DEFAULT 0);"
            "CREATE TABLE dictionary_entries (kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
            "INSERT INTO organizations VALUES ('org-a','t1','internal',1,'研发');"
            "INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部');"
            "INSERT INTO users VALUES ('sub-1','t1','internal','sub-1','sub-1',1,'active');"
            "INSERT INTO organization_memberships VALUES ('sub-1','org-a','org_member',1);"
            "INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm-a','t1','org-a',1);"
            "INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm-b','t1','org-b',1);"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');"
            "CREATE TABLE usage_daily (day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,"
            " virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT, status_code INTEGER, calls INTEGER,"
            " failed INTEGER, rejected INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,"
            " not_captured INTEGER, last_ts TEXT);"
        )
        conn.commit()
        conn.close()

        self.ctx = {
            "account_id": self.root_id,
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "sess-249",
        }
        self.plans: dict = {}
        self.calls: list[tuple[dict, bool]] = []
        self.apply_script: list[tuple[int, dict | None, str | None, str | None]] = []
        self.on_apply = None
        self.role = "platform_admin"

        async def fake_run_admin(doc: dict, plan_only: bool):
            self.calls.append((json.loads(json.dumps(doc, ensure_ascii=False)), plan_only))
            if plan_only:
                return 0, {
                    "ok": True,
                    "mode": "plan",
                    "change_id": doc["change_id"],
                    "replayed": False,
                    "exit_code": 0,
                    "changes": [_key_change("k-new")],
                    "errors": [],
                    "reload_required": False,
                }, None, None
            if self.on_apply is not None:
                return await self.on_apply(doc)
            if self.apply_script:
                return self.apply_script.pop(0)
            return 0, _sendable({
                "ok": True,
                "mode": "apply",
                "change_id": doc["change_id"],
                "replayed": False,
                "exit_code": 0,
                "changes": [_key_change("k-new", with_secret=True)],
                "errors": [],
                "reload_required": False,
            }), None, PLAINTEXT_SENTINEL

        async def fake_gateway_reload():
            return {"called": True, "ok": True, "detail": None}

        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "IMPACT_WINDOW_DAYS", 30),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
            mock.patch.object(main, "_run_admin", side_effect=fake_run_admin),
            mock.patch.object(main, "_gateway_reload", side_effect=fake_gateway_reload),
            mock.patch.object(main, "_record_reload", new=mock.AsyncMock()),
            mock.patch.object(main, "_plans", self.plans),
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

    def _reauth_for(self, token: str) -> str:
        issued = self.store.issue_reauth_token(
            self.root_id,
            self.ctx["session_id"],
            main.REAUTH_SCOPE,
            main._change_context(token),
            main.REAUTH_TTL_SECONDS,
        )
        return issued["token"]

    async def _plan(self, ops: list[dict] | None = None) -> dict:
        response = await self.client.post(
            "/api/change/plan", json={"ops": ops or OPS, "reason": "议题 249：签发密钥"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["change_token"], "预览应签发一次性确认令牌")
        self.assertTrue(body["reauth"]["required"], "签发密钥属于敏感操作")
        return body

    def _non_plan_calls(self) -> list[dict]:
        return [doc for doc, plan_only in self.calls if not plan_only]

    # ── AC-1：已完成变更重放的管理面响应形状 ─────────────────────────────────

    async def test_ac1_replay_report_returns_success_hint_and_no_secret(self) -> None:
        planned = await self._plan()
        token = planned["change_token"]
        replay_report = {
            "ok": True,
            "mode": "replay",
            "change_id": "",
            "replayed": True,
            "exit_code": 0,
            "changes": [],
            "errors": [],
            "reload_required": False,
            "notes": [REPLAY_NOTE],
        }

        async def replay_apply(doc: dict):
            replay_report["change_id"] = doc["change_id"]
            return 0, replay_report, None, None

        self.on_apply = replay_apply
        response = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": self._reauth_for(token)},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIs(body["report"]["replayed"], True)
        self.assertEqual(body["report"]["mode"], "replay")
        self.assertEqual(body["report"]["exit_code"], 0)
        self.assertTrue(body["report"]["ok"])
        self.assertIn("明文只在第一次应用时给过", "；".join(body["report"].get("notes") or []), "重放提示随响应透传")
        self.assertNotIn("secret", body, "重放响应不得带顶层 secret")
        self.assertEqual(body["report"]["changes"], [], "重放没有改动明细")
        self.assertNotIn(PLAINTEXT_SENTINEL, response.text)
        self.assertFalse(response.text.count("secret"), "响应里不出现 secret 字段")
        docs = self._non_plan_calls()
        self.assertEqual(len(docs), 1, "重放只调用一次网关 apply")
        self.assertEqual(docs[0]["change_id"], planned["change_id"], "同一份变更原样送到网关")

    # ── AC-2：中断补完与未生成密钥首次签发的管理面响应形状 ───────────────────

    async def test_ac2_completion_report_has_no_secret_and_first_issue_hands_out_plaintext_once(self) -> None:
        # 已生成密钥的中断重试：网关返回补完报告（mode=apply、replayed=false、无 secret、带补完提示）。
        planned = await self._plan()
        token = planned["change_token"]
        complete_report = {
            "ok": True,
            "mode": "apply",
            "change_id": planned["change_id"],
            "replayed": False,
            "exit_code": 0,
            "changes": [],
            "errors": [],
            "reload_required": False,
            "notes": [COMPLETE_NOTE],
        }
        self.apply_script.append((0, complete_report, None, None))
        completed = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": self._reauth_for(token)},
        )
        self.assertEqual(completed.status_code, 200, completed.text)
        body = completed.json()
        self.assertIs(body["report"]["replayed"], False)
        self.assertEqual(body["report"]["mode"], "apply")
        self.assertIn("补成「已应用」", "；".join(body["report"].get("notes") or []))
        self.assertNotIn("secret", body, "补完不返回明文")
        self.assertEqual(body["report"]["changes"], [])
        self.assertNotIn(PLAINTEXT_SENTINEL, completed.text)

        # 未生成密钥的中断重试：网关按首次签发写入一次，管理面顶层交一次明文。
        planned2 = await self._plan()
        token2 = planned2["change_token"]
        self.apply_script.append((
            0,
            _sendable({
                "ok": True,
                "mode": "apply",
                "change_id": planned2["change_id"],
                "replayed": False,
                "exit_code": 0,
                "changes": [_key_change("k-new", with_secret=True)],
                "errors": [],
                "reload_required": False,
            }),
            None,
            PLAINTEXT_SENTINEL,
        ))
        first = await self.client.post(
            "/api/change/apply",
            json={"change_token": token2},
            headers={"X-Reauth-Token": self._reauth_for(token2)},
        )
        self.assertEqual(first.status_code, 200, first.text)
        first_body = first.json()
        self.assertEqual(first_body["secret"], PLAINTEXT_SENTINEL)
        self.assertEqual(first.text.count(PLAINTEXT_SENTINEL), 1, "明文在整份响应里只出现一次")
        self.assertNotIn("secret", first_body["report"]["changes"][0], "报告明细里不保留明文")
        self.assertIs(first_body["report"]["replayed"], False)
        self.assertEqual(len(self._non_plan_calls()), 2)

    # ── AC-4：同一次确认完成后再次提交 ───────────────────────────────────────

    async def test_ac4_resubmitting_completed_confirmation_is_change_token_used_and_never_applies_again(self) -> None:
        planned = await self._plan()
        token = planned["change_token"]
        proof = self._reauth_for(token)
        first = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": proof},
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["secret"], PLAINTEXT_SENTINEL)
        self.assertEqual(len(self._non_plan_calls()), 1)

        again = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": proof},
        )
        self.assertEqual(again.status_code, 422, again.text)
        self.assertEqual(again.json()["error"], "change_token_used", "完成后再次提交按已处理拒绝并指明已应用")
        self.assertNotIn(PLAINTEXT_SENTINEL, again.text)
        self.assertEqual(len(self._non_plan_calls()), 1, "再次提交不得第二次调用网关 apply")
        self.assertEqual(again.text.count("secret"), 0)

    # ── AC-4：同一令牌并发两条路径合计只给一次明文 ───────────────────────────

    async def test_ac4_concurrent_same_token_hands_out_plaintext_exactly_once(self) -> None:
        planned = await self._plan()
        token = planned["change_token"]
        proof_a = self._reauth_for(token)
        proof_b = self._reauth_for(token)
        arrived = asyncio.Event()
        lock = asyncio.Lock()
        apply_count = 0

        async def racing_apply(doc: dict):
            nonlocal apply_count
            async with lock:
                apply_count += 1
                order = apply_count
                if apply_count == 2:
                    arrived.set()
            if order == 1:
                await asyncio.wait_for(arrived.wait(), timeout=5)
                return 0, _sendable({
                    "ok": True,
                    "mode": "apply",
                    "change_id": doc["change_id"],
                    "replayed": False,
                    "exit_code": 0,
                    "changes": [_key_change("k-new", with_secret=True)],
                    "errors": [],
                    "reload_required": False,
                }), None, PLAINTEXT_SENTINEL
            return 0, {
                "ok": True,
                "mode": "replay",
                "change_id": doc["change_id"],
                "replayed": True,
                "exit_code": 0,
                "changes": [],
                "errors": [],
                "reload_required": False,
                "notes": [REPLAY_NOTE],
            }, None, None

        self.on_apply = racing_apply
        first, second = await asyncio.gather(
            self.client.post(
                "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": proof_a}
            ),
            self.client.post(
                "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": proof_b}
            ),
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        bodies = [first.json(), second.json()]
        with_secret = [b for b in bodies if "secret" in b]
        replayed = [b for b in bodies if b.get("report", {}).get("replayed") is True]
        self.assertEqual(len(with_secret), 1, "两条并发路径只有一条带顶层明文")
        self.assertEqual(len(replayed), 1, "后到者按幂等重放返回成功且可识别，不记成失败")
        self.assertEqual(sum(text.count(PLAINTEXT_SENTINEL) for text in (first.text, second.text)), 1, "合计明文一次")
        self.assertEqual(with_secret[0]["secret"], PLAINTEXT_SENTINEL)
        self.assertNotIn("secret", replayed[0])
        self.assertEqual(replayed[0]["report"]["mode"], "replay")
        self.assertIn("明文只在第一次应用时给过", "；".join(replayed[0]["report"].get("notes") or []))
        self.assertEqual(apply_count, 2, "两条路径携同一份变更到网关，由网关保证只签发一把")
        docs = self._non_plan_calls()
        self.assertEqual(docs[0]["change_id"], docs[1]["change_id"])
        self.assertEqual(docs[0]["ops"], docs[1]["ops"])

    # ── AC-4：无权限、跨范围、缺错二次验证拒绝且零变化 ───────────────────────

    async def test_ac4_permission_scope_and_reauth_rejections_leave_zero_change(self) -> None:
        planned = await self._plan()
        token = planned["change_token"]
        self.assertEqual(len(self._non_plan_calls()), 0)

        # 缺少二次验证、错误二次验证、来自另一份计划的二次验证凭证：全部 403，且不调用网关 apply。
        missing = await self.client.post("/api/change/apply", json={"change_token": token})
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        wrong = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": "bogus-proof-249"}
        )
        self.assertEqual(wrong.status_code, 403, wrong.text)
        self.assertEqual(wrong.json()["error"], "reauth_invalid")
        other_plan = await self._plan()
        cross_proof = self._reauth_for(other_plan["change_token"])
        cross = await self.client.post(
            "/api/change/apply", json={"change_token": token}, headers={"X-Reauth-Token": cross_proof}
        )
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(cross.json()["error"], "reauth_scope_mismatch")
        self.assertEqual(len(self._non_plan_calls()), 0, "二次验证不通过不得落库")
        self.assertIn(token, self.plans, "被拒绝的计划仍是未使用状态")

        proof = self._reauth_for(token)
        # 无 key.write 权限：预览与直接应用都 403，零变化。
        self.role = "internal_readonly"
        denied_plan = await self.client.post(
            "/api/change/plan", json={"ops": OPS, "reason": "越权签发"}
        )
        self.assertEqual(denied_plan.status_code, 403, denied_plan.text)
        denied_apply = await self.client.post(
            "/api/change/apply",
            json={"change_token": token},
            headers={"X-Reauth-Token": proof},
        )
        self.assertEqual(denied_apply.status_code, 403, denied_apply.text)
        self.assertEqual(len(self._non_plan_calls()), 0)
        self.assertNotIn(PLAINTEXT_SENTINEL, denied_apply.text)

        # 跨绑定范围：组织管理员绑定 org-a，签发到 org-b 在预览被拒，也不产生网关调用。
        self.role = "org_admin"
        with mock.patch.object(auth_bindings, "bound_ok", return_value=True), \
             mock.patch.object(
                 auth_bindings,
                 "scope_for_ctx",
                 return_value={"org_ids": ["org-a"], "unrestricted": False, "invalid": False},
             ):
            out_of_scope = await self.client.post(
                "/api/change/plan",
                json={
                    "ops": [{"op": "key.create", "id": "k-new", "user_id": "sub-1", "organization_id": "org-b"}],
                    "reason": "跨范围签发",
                },
            )
            self.assertEqual(out_of_scope.status_code, 403, out_of_scope.text)
            self.assertEqual(out_of_scope.json().get("reason"), "out_of_scope")
        self.assertEqual(len(self._non_plan_calls()), 0)
        self.assertFalse(any(op.get("organization_id") == "org-b" for doc in self._non_plan_calls() for op in doc["ops"]))


if __name__ == "__main__":
    unittest.main()
