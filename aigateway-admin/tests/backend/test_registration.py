"""WP04：入驻策略校验、自助注册、默认开通任务与公开注册接口测试。"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from server.auth.store import AuthError, AuthStore, LoginRateLimiter, utc_iso
from server.onboarding import mail, policy as policy_mod, provisioning, registration
from server.onboarding import registration_routes
from server.onboarding.store import OnboardingStore
from server.system import change_flow

SECRET_ENV = "ADMIN_MAIL_SECRET_KEY"
TEST_SECRET_KEY = "test-mail-secret-key-0123456789abcdef"  # test-only
TEST_PASSWORD = "StrongPassw0rd!2026"
TEST_EMAIL = "alice@example.com"
TEST_EMAIL_2 = "bob@example.com"
GENERIC = {"ok": True, "message": registration.GENERIC_MESSAGE}

KEYS_SCHEMA = """
CREATE TABLE organizations (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, enabled INTEGER NOT NULL, name TEXT
);
CREATE TABLE users (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, login_name TEXT,
    display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE TABLE organization_memberships (
    user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
    enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
);
CREATE TABLE teams (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
    team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
CREATE TABLE team_memberships (
    team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL,
    PRIMARY KEY (team_id, user_id)
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
    name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
"""


def _make_keys_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(KEYS_SCHEMA)
        conn.executescript(
            """
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'组织 A');
            INSERT INTO organizations VALUES ('org-b','t1','internal',1,'组织 B');
            INSERT INTO organizations VALUES ('org-off','t1','internal',0,'停用组织');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('u-new','t1','internal','new','New','New',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('u-1','t1','internal','one','One','One',1,'active');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
                VALUES ('u-other','t1','internal','other','Other','Other',1,'active');
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-a2','t1','org-a','团队 A2',NULL,NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1,NULL);
            INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
                VALUES ('tm-off','t1','org-a','停用团队',NULL,NULL,0,NULL);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1,NULL);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-b','t1','tm-b',NULL,'项目 B',NULL,1,NULL);
            INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
                VALUES ('p-off','t1','tm-a',NULL,'停用项目',NULL,0,NULL);
            """
        )
        conn.commit()
    finally:
        conn.close()


def _make_registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE endpoints (id TEXT PRIMARY KEY, model_name TEXT NOT NULL);
            INSERT INTO endpoints VALUES ('ep-1','m-one');
            INSERT INTO endpoints VALUES ('ep-2','m-two');
            """
        )
        conn.commit()
    finally:
        conn.close()


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def now(self) -> int:
        return int(self.t)

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeRunner:
    """测试用 admin apply：把规范化后的 ops 幂等写入临时身份库。"""

    def __init__(self, keys_db: str, *, fail: bool = False):
        self.keys_db = keys_db
        self.fail = fail
        self.calls: list[dict] = []

    async def __call__(self, doc: dict, plan_only: bool):
        self.calls.append(doc)
        if self.fail:
            raise RuntimeError("SQL secret=should-never-leak")
        conn = sqlite3.connect(self.keys_db)
        try:
            for op in doc["ops"]:
                name = op["op"]
                if name == "org.member.upsert":
                    conn.execute(
                        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
                        "VALUES (?,?,?,?) ON CONFLICT(user_id, organization_id) DO UPDATE SET "
                        "user_role=excluded.user_role, enabled=excluded.enabled",
                        (op["user_id"], op["organization_id"], op["user_role"], int(op["enabled"])),
                    )
                elif name == "team.member.upsert":
                    conn.execute(
                        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?) "
                        "ON CONFLICT(team_id, user_id) DO UPDATE SET role=excluded.role, enabled=excluded.enabled",
                        (op["team_id"], op["user_id"], op["role"], int(op["enabled"])),
                    )
                elif name == "team.upsert":
                    conn.execute("UPDATE teams SET models=? WHERE id=?", (json.dumps(op["models"]), op["id"]))
                elif name == "project.upsert":
                    conn.execute("UPDATE projects SET models=? WHERE id=?", (json.dumps(op["models"]), op["id"]))
            conn.commit()
        finally:
            conn.close()
        return 0, {
            "ok": True,
            "change_id": doc["change_id"],
            "replayed": len(self.calls) > 1,
            "changes": [{"op": op["op"]} for op in doc["ops"]],
            "reload_required": False,
        }, "", None


class StaticChangeFlow:
    def __init__(self, *, result=None, exc: Exception | None = None):
        self.result = result
        self.exc = exc
        self.calls = 0

    async def apply_onboarding_identity_ops(self, ops, **kwargs):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result


class BlockingChangeFlow:
    def __init__(self, started: asyncio.Event, release: asyncio.Event):
        self.started = started
        self.release = release
        self.calls: list[list[dict]] = []

    async def apply_onboarding_identity_ops(self, ops, **kwargs):
        self.calls.append(ops)
        self.started.set()
        await self.release.wait()
        return {
            "ok": True, "status": "applied", "error": None, "retryable": False,
            "change_id": "onb_test", "ops_count": len(ops),
        }


class OnboardingFixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin_db = str(root / "admin.db")
        self.keys_db = str(root / "keys.db")
        self.registry_db = str(root / "registry.db")
        self.clock = FakeClock()
        AuthStore(self.admin_db, now_fn=self.clock).initialize()
        self.store = OnboardingStore(self.admin_db, now_fn=self.clock)
        _make_keys_db(Path(self.keys_db))
        _make_registry_db(Path(self.registry_db))
        self.main = SimpleNamespace(
            ADMIN_DB=self.admin_db, KEYS_DB=self.keys_db, REGISTRY_DB=self.registry_db,
        )
        self.env_patch = mock.patch.dict(os.environ, {SECRET_ENV: TEST_SECRET_KEY}, clear=False)
        self.env_patch.start()
        mail.clear_payloads()
        self.cf_patch = mock.patch.object(change_flow, "_main", return_value=self.main)
        self.cf_patch.start()

    def tearDown(self):
        self.cf_patch.stop()
        self.env_patch.stop()
        mail.clear_payloads()
        self.tmp.cleanup()

    # ── 数据夹具 ──
    def configure_mail(self, *, enabled: bool = True) -> None:
        self.store.save_mail_settings(
            {
                "enabled": enabled,
                "host": "127.0.0.1",
                "port": 2525,
                "security": "none",
                "username": None,
                "from_address": "admin@example.com",
                "from_name": "AI Gateway",
                "reply_to": "support@example.com",
                "public_base_url": "https://admin.example.com",
                "site_name": "AI Gateway",
                "support_email": "support@example.com",
            },
            actor="test",
        )

    def valid_policy(self, **overrides) -> dict:
        data = {
            "self_registration_enabled": True,
            "allowed_email_domains": ["example.com"],
            "default_account_kind": "internal",
            "default_role": "internal_member",
            "default_organization_id": "org-a",
            "default_org_role": "org_member",
            "default_team_id": "tm-a",
            "default_team_role": "user",
            "default_project_id": "p-a",
            "default_models": ["m-one", "m-two"],
        }
        data.update(overrides)
        return data

    def save_policy(self, **overrides) -> dict:
        return self.store.save_onboarding_policy(self.valid_policy(**overrides), actor="test")

    def high_limiter(self) -> LoginRateLimiter:
        return LoginRateLimiter(window_seconds=900, limit=100, lock_seconds=900, clock=self.clock)

    def raw_rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.admin_db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def raw_row(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self.raw_rows(sql, params)
        return rows[0] if rows else None

    def raw_exec(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.admin_db)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def keys_rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.keys_db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def request_token(self, request_id: str) -> str:
        deliveries = self.raw_rows(
            "SELECT id FROM admin_mail_deliveries WHERE related_kind='registration_request' "
            "AND related_id=? ORDER BY rowid DESC",
            (request_id,),
        )
        for delivery in deliveries:
            payload = mail.get_pending_payload(delivery["id"])
            if payload is None:
                continue
            match = re.search(r"/register/verify#token=([^\s\"'<]+)", payload.text_body)
            if match:
                return urllib.parse.unquote(match.group(1))
        raise AssertionError("测试邮件中没有找到注册验证令牌")

    def pending_request(self, email: str | None = None) -> sqlite3.Row | None:
        if email is None:
            return self.raw_row(
                "SELECT * FROM admin_registration_requests WHERE consumed_at IS NULL "
                "AND revoked_at IS NULL ORDER BY rowid DESC"
            )
        return self.raw_row(
            "SELECT * FROM admin_registration_requests WHERE email=? AND consumed_at IS NULL "
            "AND revoked_at IS NULL ORDER BY rowid DESC",
            (email,),
        )

    def issue_token(self, email: str = TEST_EMAIL) -> tuple[str, sqlite3.Row]:
        self.save_policy()
        self.configure_mail()
        registration.submit_registration(
            self.store, self.main, email, "203.0.113.9", limiter=self.high_limiter(),
        )
        row = self.pending_request(email)
        assert row is not None, "应创建待验证注册请求"
        return self.request_token(row["id"]), row


# ── T019：策略校验、域名规范化 ──────────────────────────────────────


class PolicyValidationTests(OnboardingFixture, unittest.TestCase):
    def test_valid_policy_passes(self):
        self.assertEqual(
            policy_mod.validate_policy_for_enable(self.valid_policy(), main=self.main), {}
        )

    def test_missing_or_disabled_references_fail_closed(self):
        cases = [
            ({"default_organization_id": ""}, "default_organization_id"),
            ({"default_organization_id": "org-none"}, "default_organization_id"),
            ({"default_organization_id": "org-off"}, "default_organization_id"),
            ({"default_team_id": ""}, "default_team_id"),
            ({"default_team_id": "tm-none"}, "default_team_id"),
            ({"default_team_id": "tm-off"}, "default_team_id"),
            ({"default_team_id": "tm-b"}, "default_team_id"),
            ({"default_project_id": "p-none"}, "default_project_id"),
            ({"default_project_id": "p-off"}, "default_project_id"),
            ({"default_project_id": "p-b"}, "default_project_id"),
        ]
        for overrides, field in cases:
            with self.subTest(overrides=overrides):
                errors = policy_mod.validate_policy_for_enable(
                    self.valid_policy(**overrides), main=self.main
                )
                self.assertIn(field, errors)
                self.assertTrue(errors[field])

    def test_empty_project_string_is_optional(self):
        policy = self.valid_policy(default_project_id="")
        self.assertEqual(policy_mod.validate_policy_for_enable(policy, main=self.main), {})

    def test_role_and_kind_constraints(self):
        cases = [
            ({"default_account_kind": "external"}, "default_account_kind"),
            ({"default_role": "platform_admin"}, "default_role"),
            ({"default_role": "ops"}, "default_role"),
            ({"default_role": "cost_admin"}, "default_role"),
            ({"default_role": "org_admin"}, "default_role"),
            ({"default_org_role": "user"}, "default_org_role"),
            ({"default_team_role": "owner"}, "default_team_role"),
            ({"default_org_role": ""}, "default_org_role"),
        ]
        for overrides, field in cases:
            with self.subTest(overrides=overrides):
                errors = policy_mod.validate_policy_for_enable(
                    self.valid_policy(**overrides), main=self.main
                )
                self.assertIn(field, errors)

    def test_models_must_be_non_empty_and_known(self):
        empty_errors = policy_mod.validate_policy_for_enable(
            self.valid_policy(default_models=[]), main=self.main
        )
        self.assertIn("default_models", empty_errors)
        blank_errors = policy_mod.validate_policy_for_enable(
            self.valid_policy(default_models=[" ", ""]), main=self.main
        )
        self.assertIn("default_models", blank_errors)
        unknown_errors = policy_mod.validate_policy_for_enable(
            self.valid_policy(default_models=["m-one", "m-unknown"]), main=self.main
        )
        self.assertIn("default_models", unknown_errors)
        messy_ok = policy_mod.validate_policy_for_enable(
            self.valid_policy(default_models=[" m-one ", "m-one", "m-two"]), main=self.main
        )
        self.assertEqual(messy_ok, {})
        bad_type = policy_mod.validate_policy_for_enable(
            self.valid_policy(default_models="m-one"), main=self.main
        )
        self.assertIn("default_models", bad_type)

    def test_domains_must_be_exact_and_ascii(self):
        for domains in (["*.example.com"], ["中文.com"], ["example"], ["example..com"], "example.com"):
            with self.subTest(domains=domains):
                errors = policy_mod.validate_policy_for_enable(
                    self.valid_policy(allowed_email_domains=domains), main=self.main
                )
                self.assertIn("allowed_email_domains", errors)
        normalized_ok = policy_mod.validate_policy_for_enable(
            self.valid_policy(allowed_email_domains=[" Example.COM. ", "example.com"]),
            main=self.main,
        )
        self.assertEqual(normalized_ok, {})

    def test_identity_db_unreadable_or_incomplete_fails_closed(self):
        missing_keys = SimpleNamespace(
            ADMIN_DB=self.admin_db,
            KEYS_DB=str(Path(self.tmp.name) / "missing-keys.db"),
            REGISTRY_DB=self.registry_db,
        )
        errors = policy_mod.validate_policy_for_enable(self.valid_policy(), main=missing_keys)
        for field in ("default_organization_id", "default_team_id", "default_project_id"):
            self.assertIn(field, errors)

        empty_db = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty_db).close()
        empty_main = SimpleNamespace(
            ADMIN_DB=self.admin_db, KEYS_DB=str(empty_db), REGISTRY_DB=self.registry_db,
        )
        errors = policy_mod.validate_policy_for_enable(self.valid_policy(), main=empty_main)
        self.assertIn("default_organization_id", errors)
        self.assertIn("default_team_id", errors)

    def test_model_catalog_unreadable_fails_closed(self):
        missing_registry = SimpleNamespace(
            ADMIN_DB=self.admin_db,
            KEYS_DB=self.keys_db,
            REGISTRY_DB=str(Path(self.tmp.name) / "missing-registry.db"),
        )
        errors = policy_mod.validate_policy_for_enable(self.valid_policy(), main=missing_registry)
        self.assertIn("default_models", errors)

        empty_registry = Path(self.tmp.name) / "empty-registry.db"
        sqlite3.connect(empty_registry).close()
        empty_main = SimpleNamespace(
            ADMIN_DB=self.admin_db, KEYS_DB=self.keys_db, REGISTRY_DB=str(empty_registry),
        )
        errors = policy_mod.validate_policy_for_enable(self.valid_policy(), main=empty_main)
        self.assertIn("default_models", errors)

    def test_public_domain_warnings_do_not_block(self):
        policy = self.valid_policy(allowed_email_domains=["gmail.com", "example.com"])
        self.assertEqual(policy_mod.validate_policy_for_enable(policy, main=self.main), {})
        warnings = policy_mod.public_domain_warnings(policy)
        self.assertEqual(len(warnings), 1)
        self.assertIn("gmail.com", warnings[0])
        self.assertEqual(policy_mod.public_domain_warnings(["example.com"]), [])
        duplicated = policy_mod.public_domain_warnings(["GMAIL.COM.", "gmail.com"])
        self.assertEqual(len(duplicated), 1)

    def test_domain_and_email_helpers(self):
        self.assertEqual(policy_mod.normalize_domain(" Example.COM. "), "example.com")
        self.assertEqual(policy_mod.normalize_domain("sub.example.com"), "sub.example.com")
        for bad in ("*.example.com", "中文.com", "localhost", "a..b.com", "exa mple.com", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    policy_mod.normalize_domain(bad)
        self.assertEqual(policy_mod.email_domain(" Alice@Example.COM "), "example.com")
        self.assertTrue(policy_mod.domain_allowed("a@example.com", ["Example.COM."]))
        self.assertFalse(policy_mod.domain_allowed("a@sub.example.com", ["example.com"]))
        self.assertTrue(policy_mod.domain_allowed("a@sub.example.com", ["sub.example.com"]))
        self.assertFalse(policy_mod.domain_allowed("a@example.com", ["*.example.com"]))
        self.assertFalse(policy_mod.domain_allowed("a@notexample.com", ["example.com"]))


class PolicyExtractionTests(unittest.TestCase):
    def test_extract_policy_normalizes_fields(self):
        data, errors = policy_mod.extract_policy(
            {
                "self_registration_enabled": 1,
                "allowed_email_domains": [" Example.COM ", "example.com.", "corp.example.com"],
                "default_account_kind": "internal",
                "default_role": "internal_member",
                "default_organization_id": " org-a ",
                "default_org_role": "org_admin",
                "default_team_id": " tm-a ",
                "default_team_role": "admin",
                "default_project_id": "   ",
                "default_models": [" m-one ", "", "m-one", "m-two"],
                "unknown_field": "ignored",
            }
        )
        self.assertEqual(errors, {})
        self.assertEqual(
            data,
            {
                "self_registration_enabled": True,
                "allowed_email_domains": ["example.com", "corp.example.com"],
                "default_account_kind": "internal",
                "default_role": "internal_member",
                "default_organization_id": "org-a",
                "default_org_role": "org_admin",
                "default_team_id": "tm-a",
                "default_team_role": "admin",
                "default_project_id": None,
                "default_models": ["m-one", "m-two"],
            },
        )
        self.assertNotIn("unknown_field", data)

    def test_extract_policy_reports_field_errors_without_raising(self):
        cases = [
            ({"allowed_email_domains": ["*.example.com"]}, "allowed_email_domains"),
            ({"allowed_email_domains": ["中文.com"]}, "allowed_email_domains"),
            ({"allowed_email_domains": "example.com"}, "allowed_email_domains"),
            ({"allowed_email_domains": [1]}, "allowed_email_domains"),
            ({"default_models": "m-one"}, "default_models"),
            ({"default_models": ["m-one", 2]}, "default_models"),
            ({"default_role": "platform_admin"}, "default_role"),
            ({"default_org_role": "user"}, "default_org_role"),
            ({"default_team_role": "owner"}, "default_team_role"),
            ({"default_account_kind": "external"}, "default_account_kind"),
            ({"self_registration_enabled": "yes"}, "self_registration_enabled"),
            ({"default_organization_id": 5}, "default_organization_id"),
            ({"default_team_id": None}, "default_team_id"),
            ({"default_project_id": 7}, "default_project_id"),
        ]
        for body, field in cases:
            with self.subTest(body=body):
                data, errors = policy_mod.extract_policy(body)
                self.assertIn(field, errors)
                self.assertNotIn(field, data)

    def test_extract_policy_rejects_non_object_body(self):
        for body in (None, [], "text", 5):
            with self.subTest(body=body):
                data, errors = policy_mod.extract_policy(body)
                self.assertEqual(data, {})
                self.assertTrue(errors)


# ── T020：默认开通计划 ──────────────────────────────────────────────


class ProvisionPlanTests(OnboardingFixture, unittest.TestCase):
    def test_plan_contains_memberships_models_and_is_json_safe(self):
        plan = provisioning.build_provision_plan(
            self.valid_policy(default_models=[" m-one ", "m-one", "m-two"]), "u-new"
        )
        self.assertEqual(plan["schema_version"], 1)
        self.assertEqual(plan["account_id"], "u-new")
        self.assertEqual(plan["organization_id"], "org-a")
        self.assertEqual(plan["org_role"], "org_member")
        self.assertEqual(plan["team_id"], "tm-a")
        self.assertEqual(plan["team_role"], "user")
        self.assertEqual(plan["project_id"], "p-a")
        self.assertEqual(plan["models"], ["m-one", "m-two"])
        self.assertEqual(
            plan["ops"],
            [
                {
                    "op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-a",
                    "user_role": "org_member", "enabled": True,
                },
                {
                    "op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-new",
                    "role": "user", "enabled": True,
                },
                {"op": "team.upsert", "id": "tm-a", "models": ["m-one", "m-two"]},
                {"op": "project.upsert", "id": "p-a", "models": ["m-one", "m-two"]},
            ],
        )
        ops = plan["ops"]
        self.assertLess(
            next(i for i, op in enumerate(ops) if op["op"] == "org.member.upsert"),
            next(i for i, op in enumerate(ops) if op["op"] == "team.member.upsert"),
        )
        team_op = next(op for op in ops if op["op"] == "team.upsert")
        project_op = next(op for op in ops if op["op"] == "project.upsert")
        self.assertEqual(set(team_op), {"op", "id", "models"})
        self.assertEqual(set(project_op), {"op", "id", "models"})
        rendered = json.dumps(plan, ensure_ascii=False)
        for forbidden in ("password", "token", TEST_EMAIL, TEST_PASSWORD):
            self.assertNotIn(forbidden, rendered)
        self.assertEqual(
            plan,
            provisioning.build_provision_plan(
                self.valid_policy(default_models=[" m-one ", "m-one", "m-two"]), "u-new"
            ),
        )

    def test_plan_stable_order_and_optional_project(self):
        first = provisioning.build_provision_plan(
            self.valid_policy(default_project_id=None, default_models=["m-two", "m-one"]), "u-1"
        )
        second = provisioning.build_provision_plan(
            self.valid_policy(default_project_id=None, default_models=["m-two", "m-one"]), "u-1"
        )
        self.assertEqual(first, second)
        self.assertIsNone(first["project_id"])
        self.assertFalse(any(op["op"] == "project.upsert" for op in first["ops"]))
        self.assertEqual(first["models"], ["m-two", "m-one"])
        empty_project = provisioning.build_provision_plan(
            self.valid_policy(default_project_id=""), "u-1"
        )
        self.assertIsNone(empty_project["project_id"])
        self.assertFalse(any(op["op"] == "project.upsert" for op in empty_project["ops"]))

    def test_plan_rejects_missing_org_team_or_models(self):
        cases = [
            {"default_organization_id": ""},
            {"default_team_id": ""},
            {"default_models": []},
            {"default_models": ["  "]},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    provisioning.build_provision_plan(self.valid_policy(**overrides), "u-1")


# ── T023：开通任务执行器 ────────────────────────────────────────────


class ProvisioningJobTests(OnboardingFixture, unittest.IsolatedAsyncioTestCase):
    async def _create_job(self, source_id: str = "reg-1", account_id: str = "u-new") -> dict:
        plan = provisioning.build_provision_plan(self.valid_policy(), account_id)
        job, _ = self.store.get_or_create_onboarding_job("registration", source_id, plan)
        return job

    async def test_run_job_applies_plan_and_is_idempotent(self):
        job = await self._create_job()
        runner = FakeRunner(self.keys_db)
        result = await provisioning.run_job(self.store, change_flow, job["id"], runner=runner)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "applied")
        stored = self.store.get_onboarding_job(job["id"])
        self.assertEqual(stored["status"], "applied")
        self.assertEqual(stored["attempts"], 1)
        self.assertIsNotNone(stored["applied_at"])
        self.assertIsNone(stored["last_error"])
        self.assertEqual(len(runner.calls), 1)
        org_rows = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id='u-new' AND organization_id='org-a'"
        )
        self.assertEqual(len(org_rows), 1)
        self.assertEqual(org_rows[0]["user_role"], "org_member")
        self.assertEqual(org_rows[0]["enabled"], 1)
        team_rows = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id='u-new' AND team_id='tm-a'"
        )
        self.assertEqual(len(team_rows), 1)
        self.assertEqual(team_rows[0]["role"], "user")
        team_row = self.keys_rows("SELECT name, models FROM teams WHERE id='tm-a'")[0]
        self.assertEqual(team_row["name"], "团队 A")
        self.assertEqual(json.loads(team_row["models"]), ["m-one", "m-two"])
        project_row = self.keys_rows("SELECT name, models FROM projects WHERE id='p-a'")[0]
        self.assertEqual(project_row["name"], "项目 A")
        self.assertEqual(json.loads(project_row["models"]), ["m-one", "m-two"])

        again = await provisioning.run_job(self.store, change_flow, job["id"], runner=runner)
        self.assertTrue(again["ok"])
        self.assertEqual(again["status"], "applied")
        self.assertEqual(len(runner.calls), 1)
        applied_events = self.store.list_auth_events(event="onboarding_job_applied")
        self.assertEqual(len(applied_events), 1)
        self.assertNotIn("SQL", json.dumps(applied_events, ensure_ascii=False))

    async def test_concurrent_run_only_executes_once(self):
        job = await self._create_job()
        started = asyncio.Event()
        release = asyncio.Event()
        cf = BlockingChangeFlow(started, release)
        first = asyncio.create_task(provisioning.run_job(self.store, cf, job["id"]))
        await started.wait()
        second = await provisioning.run_job(self.store, cf, job["id"])
        self.assertIn(second["status"], ("running", "pending"))
        self.assertEqual(len(cf.calls), 1)
        release.set()
        result = await first
        self.assertEqual(result["status"], "applied")
        self.assertEqual(len(cf.calls), 1)

    async def test_failure_then_retry_recovers(self):
        job = await self._create_job()
        failing = StaticChangeFlow(
            result={
                "ok": False, "status": "failed", "error": "identity_apply_failed",
                "retryable": True, "change_id": "onb_x", "ops_count": 4,
            }
        )
        result = await provisioning.run_job(self.store, failing, job["id"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "provisioning_apply_failed")
        stored = self.store.get_onboarding_job(job["id"])
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["last_error"], "provisioning_apply_failed")
        self.assertEqual(stored["attempts"], 1)
        self.assertGreater(stored["available_at"], self.clock.now())
        failed_events = self.store.list_auth_events(event="onboarding_job_failed")
        self.assertEqual(len(failed_events), 1)

        runner = FakeRunner(self.keys_db)
        retried = await provisioning.retry_job(
            self.store, job["id"], AsyncSuccessChangeFlow(runner)
        )
        self.assertTrue(retried["ok"])
        self.assertEqual(retried["status"], "applied")
        self.assertEqual(len(runner.calls), 1)
        stored = self.store.get_onboarding_job(job["id"])
        self.assertEqual(stored["status"], "applied")
        self.assertEqual(stored["attempts"], 2)
        self.assertIsNone(stored["last_error"])
        self.assertEqual(len(self.store.list_auth_events(event="onboarding_job_retried")), 1)
        self.assertEqual(len(self.store.list_auth_events(event="onboarding_job_applied")), 1)
        retry_again = await provisioning.retry_job(self.store, job["id"], AsyncSuccessChangeFlow(runner))
        self.assertEqual(retry_again["status"], "applied")
        self.assertEqual(len(runner.calls), 1)

    async def test_error_mapping_is_stable_and_never_leaks_raw_output(self):
        cases = [
            ({"ok": False, "error": "unsupported_provision_op", "retryable": False},
             "provisioning_unsupported_op", False),
            ({"ok": False, "error": "identity_scope_invalid", "retryable": False},
             "provisioning_target_invalid", False),
            ({"ok": False, "error": "identity_apply_failed", "retryable": True},
             "provisioning_apply_failed", True),
            ({"ok": False, "status": "applied", "error": "identity_apply_failed", "retryable": True},
             "provisioning_apply_failed", True),
            ({"ok": False, "error": "SQL syntax secret=abc", "retryable": True},
             "provisioning_apply_failed", True),
        ]
        for index, (payload, expected, retryable) in enumerate(cases):
            with self.subTest(expected=expected, index=index):
                job = await self._create_job(source_id=f"err-{index}")
                cf = StaticChangeFlow(result=payload)
                result = await provisioning.run_job(self.store, cf, job["id"])
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error"], expected)
                stored = self.store.get_onboarding_job(job["id"])
                self.assertEqual(stored["last_error"], expected)
                if retryable:
                    self.assertGreaterEqual(stored["available_at"], self.clock.now() + 1)
                else:
                    self.assertEqual(stored["available_at"], self.clock.now())
        # job_id 是随机十六进制（_new_id("job_", 8)），可能偶然包含 abc；禁止词扫描排除 job_id，只查错误/状态字段。
        rendered = json.dumps({k: v for k, v in result.items() if k != "job_id"}, ensure_ascii=False)
        for forbidden in ("SQL", "secret", "abc"):
            self.assertNotIn(forbidden, rendered)

        job = await self._create_job(source_id="raise-1")
        cf = StaticChangeFlow(exc=RuntimeError("SQL EXPLODED secret"))
        result = await provisioning.run_job(self.store, cf, job["id"])
        self.assertEqual(result["error"], "provisioning_apply_failed")
        self.assertEqual(self.store.get_onboarding_job(job["id"])["last_error"], "provisioning_apply_failed")
        rendered = json.dumps(result, ensure_ascii=False)
        for forbidden in ("SQL", "EXPLODED", "secret"):
            self.assertNotIn(forbidden, rendered)

    async def test_corrupt_or_old_payload_fails_closed(self):
        job = await self._create_job(source_id="corrupt-1")
        self.raw_exec(
            "UPDATE admin_onboarding_jobs SET payload_json=? WHERE id=?", ("{broken", job["id"])
        )
        cf = StaticChangeFlow(result={"ok": True, "status": "applied"})
        result = await provisioning.run_job(self.store, cf, job["id"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "onboarding_job_payload_invalid")
        stored = self.raw_row(
            "SELECT status, last_error FROM admin_onboarding_jobs WHERE id=?", (job["id"],)
        )
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["last_error"], "onboarding_job_payload_invalid")
        self.assertEqual(cf.calls, 0)

        old_payload = {
            "account_id": "u-new",
            "ops": [{"op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-a"}],
        }
        old_job, _ = self.store.get_or_create_onboarding_job("registration", "old-1", old_payload)
        result = await provisioning.run_job(self.store, cf, old_job["id"])
        self.assertEqual(result["error"], "onboarding_job_payload_invalid")
        self.assertEqual(cf.calls, 0)

        mismatch = provisioning.build_provision_plan(self.valid_policy(), "u-new")
        mismatch["ops"] = [
            {"op": "org.member.upsert", "user_id": "u-other", "organization_id": "org-a"},
        ]
        bad_job, _ = self.store.get_or_create_onboarding_job("registration", "mismatch-1", mismatch)
        result = await provisioning.run_job(self.store, cf, bad_job["id"])
        self.assertEqual(result["error"], "onboarding_job_payload_invalid")
        self.assertEqual(cf.calls, 0)

    async def test_expired_lease_is_reclaimed(self):
        job = await self._create_job(source_id="lease-1")
        claimed = self.store.claim_onboarding_job(job["id"], lease_seconds=60)
        self.assertIsNotNone(claimed)
        self.clock.advance(61)
        runner = FakeRunner(self.keys_db)
        result = await provisioning.run_job(self.store, change_flow, job["id"], runner=runner)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(len(runner.calls), 1)
        stored = self.store.get_onboarding_job(job["id"])
        self.assertEqual(stored["attempts"], 2)

    async def test_missing_job_reports_not_found(self):
        result = await provisioning.run_job(self.store, change_flow, "job_missing")
        self.assertEqual(result["status"], "not_found")
        self.assertFalse(result["ok"])
        retried = await provisioning.retry_job(self.store, "job_missing")
        self.assertEqual(retried["status"], "not_found")


class AsyncSuccessChangeFlow:
    """把 fake runner 包成 WP03 受控入口形状，供 retry_job 注入。"""

    def __init__(self, runner: FakeRunner):
        self.runner = runner
        self.calls = 0

    async def apply_onboarding_identity_ops(self, ops, **kwargs):
        self.calls += 1
        doc = {"change_id": kwargs.get("idempotency_key") or "onb_test", "ops": ops}
        code, report, _detail, _secret = await self.runner(doc, plan_only=False)
        return {
            "ok": code == 0 and isinstance(report, dict) and report.get("ok") is True,
            "status": "applied" if code == 0 else "failed",
            "error": None,
            "retryable": False,
            "change_id": report.get("change_id"),
            "ops_count": len(ops),
            "replayed": bool(report.get("replayed")),
        }


# ── T021：注册受理 ──────────────────────────────────────────────────


class RegistrationSubmitTests(OnboardingFixture, unittest.TestCase):
    def submit(self, email, *, source_ip="203.0.113.5", limiter=None, user_agent="test-agent"):
        return registration.submit_registration(
            self.store, self.main, email, source_ip,
            user_agent=user_agent, limiter=limiter or self.high_limiter(),
        )

    def test_eligible_domain_creates_request_and_enqueues_mail(self):
        self.save_policy()
        self.configure_mail()
        result = self.submit(" Alice@Example.COM ")
        self.assertEqual(result, GENERIC)
        requests = self.raw_rows("SELECT * FROM admin_registration_requests")
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request["email"], "alice@example.com")
        self.assertEqual(len(request["token_hash"]), 64)
        self.assertTrue(all(ch in "0123456789abcdef" for ch in request["token_hash"]))
        self.assertIsNone(request["consumed_at"])
        self.assertIsNone(request["revoked_at"])
        self.assertEqual(request["source_ip"], "203.0.113.5")
        self.assertEqual(request["expires_at"], self.clock.now() + 30 * 60)
        deliveries = self.raw_rows(
            "SELECT * FROM admin_mail_deliveries WHERE related_kind='registration_request' "
            "AND related_id=?",
            (request["id"],),
        )
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0]["mail_type"], "registration_verify")
        self.assertEqual(deliveries[0]["recipient_email"], "alice@example.com")
        self.assertEqual(deliveries[0]["status"], "pending")
        payload = mail.get_pending_payload(deliveries[0]["id"])
        self.assertIsNotNone(payload)
        self.assertIn("https://admin.example.com/register/verify#token=", payload.text_body)
        self.assertNotIn("token=", str(deliveries[0]["last_error"]))
        token = self.request_token(request["id"])
        self.assertEqual(hashlib.sha256(token.encode()).hexdigest(), request["token_hash"])
        self.assertNotIn(token.encode(), Path(self.admin_db).read_bytes())
        events = self.store.list_auth_events()
        self.assertTrue(any(event["event"] == "registration_requested" for event in events))
        for event in events:
            self.assertNotIn(token, json.dumps(event, ensure_ascii=False))

    def test_ineligible_submissions_return_identical_response_without_tokens(self):
        self.configure_mail()
        responses = []
        # 策略关闭
        self.save_policy(self_registration_enabled=False)
        responses.append(self.submit(TEST_EMAIL))
        # 白名单外与子域
        self.save_policy()
        responses.append(self.submit("alice@other.example"))
        responses.append(self.submit("alice@sub.example.com"))
        # 登录名已被占用
        self.store.create_account("bob@example.com", "internal", "Bob", created_by="bootstrap")
        responses.append(self.submit("bob@example.com"))
        # 权威邮箱已被占用
        account, _ = self.store.create_account("carol", "internal", "Carol", created_by="bootstrap")
        self.store.set_account_email(account["id"], "carol@example.com")
        responses.append(self.submit("carol@example.com"))
        for response in responses:
            self.assertEqual(response, GENERIC)
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_registration_requests")), 0)
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_mail_deliveries")), 0)
        self.assertEqual(mail.get_pending_payload("anything"), None)

    def test_new_submission_revokes_old_pending_request(self):
        self.save_policy()
        self.configure_mail()
        limiter = self.high_limiter()
        self.submit(TEST_EMAIL, limiter=limiter)
        first = self.pending_request(TEST_EMAIL)
        assert first is not None
        old_token = self.request_token(first["id"])
        self.submit(TEST_EMAIL, limiter=limiter)
        requests = self.raw_rows(
            "SELECT * FROM admin_registration_requests WHERE email=? ORDER BY rowid",
            (TEST_EMAIL,),
        )
        self.assertEqual(len(requests), 2)
        self.assertIsNotNone(requests[0]["revoked_at"])
        self.assertIsNone(requests[1]["revoked_at"])
        new_token = self.request_token(requests[1]["id"])
        self.assertNotEqual(old_token, new_token)
        self.assertEqual(
            registration.get_verification_info(self.store, old_token),
            {"valid": False, "reason": "invalid"},
        )
        self.assertTrue(registration.get_verification_info(self.store, new_token)["valid"])

    def test_rate_limit_by_email_and_ip(self):
        self.save_policy(self_registration_enabled=False)
        limiter = LoginRateLimiter(window_seconds=900, limit=2, lock_seconds=900, clock=self.clock)
        for _ in range(2):
            self.assertEqual(self.submit(TEST_EMAIL, limiter=limiter), GENERIC)
        with self.assertRaises(registration.RegistrationError) as ctx:
            self.submit(TEST_EMAIL, limiter=limiter)
        exc = ctx.exception
        self.assertEqual(exc.status, 429)
        self.assertEqual(exc.code, "too_many_attempts")
        self.assertIsNotNone(exc.retry_after)
        self.assertGreaterEqual(exc.retry_after, 1)
        self.assertNotIn("exist", exc.message.lower())
        self.assertNotIn(TEST_EMAIL, exc.message)

        ip_limiter = LoginRateLimiter(window_seconds=900, limit=3, lock_seconds=900, clock=self.clock)
        for index in range(3):
            self.assertEqual(
                self.submit(f"user{index}@example.com", source_ip="198.51.100.9", limiter=ip_limiter),
                GENERIC,
            )
        with self.assertRaises(registration.RegistrationError) as ip_ctx:
            self.submit("user9@example.com", source_ip="198.51.100.9", limiter=ip_limiter)
        self.assertEqual(ip_ctx.exception.code, "too_many_attempts")
        self.assertEqual(ip_ctx.exception.status, 429)

    def test_invalid_email_is_422_without_creating_request(self):
        self.save_policy()
        self.configure_mail()
        for bad in ("", "no-at", "a@b", "a b@example.com", "a@@example.com", 123, None):
            with self.subTest(bad=bad):
                with self.assertRaises(registration.RegistrationError) as ctx:
                    self.submit(bad)
                self.assertEqual(ctx.exception.code, "invalid_email")
                self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_registration_requests")), 0)

    def test_mail_enqueue_failure_keeps_request_and_returns_manual_link(self):
        self.save_policy()
        self.configure_mail()
        with mock.patch.object(
            mail, "enqueue_system_mail", side_effect=mail.MailServiceError("mail_not_configured")
        ):
            result = self.submit(TEST_EMAIL)
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], registration.GENERIC_MESSAGE)
        self.assertIn("联系外部组织管理员邀请加入", result["message"])
        link = result["verification_link"]
        self.assertTrue(link.startswith("/register/verify#token="))
        self.assertEqual(result["verification_expires_at"], int(self.clock.now()) + 1800)
        token = urllib.parse.unquote(link.split("#token=", 1)[1])
        requests = self.raw_rows("SELECT * FROM admin_registration_requests")
        self.assertEqual(len(requests), 1)
        self.assertIsNone(requests[0]["revoked_at"])
        self.assertIsNotNone(self.pending_request(TEST_EMAIL))
        self.assertTrue(registration.get_verification_info(self.store, token)["valid"])
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_mail_deliveries")), 0)
        failed = self.store.list_auth_events(event="registration_mail_enqueue_failed")
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["result"], "failed")
        self.assertEqual(failed[0]["detail"].get("reason"), "mail_not_configured")
        self.assertNotIn(token, json.dumps([dict(row) for row in failed], ensure_ascii=False, default=str))
        self.assertNotIn(link, json.dumps([dict(row) for row in failed], ensure_ascii=False, default=str))

    def test_ineligible_response_uses_neutral_invite_hint(self):
        self.save_policy()
        response = self.submit("outsider@other.example")
        self.assertEqual(response, GENERIC)
        self.assertIn("联系外部组织管理员邀请加入", response["message"])

    def test_audit_failure_does_not_break_unified_response(self):
        self.save_policy()
        self.configure_mail()
        with mock.patch.object(self.store, "record_auth_event", side_effect=RuntimeError("audit down")):
            result = self.submit(TEST_EMAIL)
        self.assertEqual(result, GENERIC)
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_registration_requests")), 1)

    def test_missing_source_ip_is_tolerated(self):
        self.save_policy()
        self.configure_mail()
        result = self.submit(TEST_EMAIL, source_ip=None)
        self.assertEqual(result, GENERIC)
        request = self.pending_request(TEST_EMAIL)
        assert request is not None
        self.assertIsNone(request["source_ip"])

    def test_concurrent_submissions_leave_one_valid_token(self):
        self.save_policy()
        self.configure_mail()
        limiter = self.high_limiter()
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait()
            return registration.submit_registration(
                self.store, self.main, TEST_EMAIL, "203.0.113.20", limiter=limiter,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: worker(), range(2)))
        self.assertEqual(results, [GENERIC, GENERIC])
        requests = self.raw_rows(
            "SELECT * FROM admin_registration_requests WHERE email=? ORDER BY rowid",
            (TEST_EMAIL,),
        )
        self.assertEqual(len(requests), 2)
        pending = [row for row in requests if row["revoked_at"] is None and row["consumed_at"] is None]
        self.assertEqual(len(pending), 1)
        valid_count = 0
        for row in requests:
            token = self.request_token(row["id"])
            info = registration.get_verification_info(self.store, token)
            if info["valid"]:
                valid_count += 1
        self.assertEqual(valid_count, 1)


class RegistrationVerifyInfoTests(OnboardingFixture, unittest.TestCase):
    def test_verification_info_states(self):
        self.save_policy()
        self.configure_mail()
        registration.submit_registration(
            self.store, self.main, TEST_EMAIL, "203.0.113.5", limiter=self.high_limiter(),
        )
        request = self.pending_request(TEST_EMAIL)
        assert request is not None
        token = self.request_token(request["id"])
        info = registration.get_verification_info(self.store, token)
        self.assertEqual(
            info,
            {
                "valid": True,
                "reason": "ok",
                "email": TEST_EMAIL,
                "expires_at": request["expires_at"],
                "site_name": "AI Gateway",
            },
        )
        self.assertNotIn(token, json.dumps(info, ensure_ascii=False))
        for bad in ("wrong-token", "", None, 123):
            self.assertEqual(
                registration.get_verification_info(self.store, bad),
                {"valid": False, "reason": "invalid"},
            )
        self.clock.advance(30 * 60 + 1)
        self.assertEqual(
            registration.get_verification_info(self.store, token),
            {"valid": False, "reason": "expired"},
        )

    def test_verification_info_used_reason(self):
        _, request = self.issue_token()
        token = self.request_token(request["id"])
        consumed = self.store.consume_registration_request(request["token_hash"])
        self.assertIsNotNone(consumed)
        self.assertEqual(
            registration.get_verification_info(self.store, token),
            {"valid": False, "reason": "used"},
        )

    def test_verification_info_revoked_maps_to_invalid(self):
        self.save_policy()
        self.configure_mail()
        limiter = self.high_limiter()
        registration.submit_registration(self.store, self.main, TEST_EMAIL, "203.0.113.5", limiter=limiter)
        first = self.pending_request(TEST_EMAIL)
        assert first is not None
        old_token = self.request_token(first["id"])
        registration.submit_registration(self.store, self.main, TEST_EMAIL, "203.0.113.5", limiter=limiter)
        self.assertEqual(
            registration.get_verification_info(self.store, old_token),
            {"valid": False, "reason": "invalid"},
        )


# ── T022：验证接受 ──────────────────────────────────────────────────


class RegistrationAcceptTests(OnboardingFixture, unittest.IsolatedAsyncioTestCase):
    async def _accept(self, token, password=TEST_PASSWORD, display_name="Alice", runner=None):
        return await registration.accept_registration(
            self.store, self.main, token, password, display_name,
            source_ip="203.0.113.9", user_agent="test-agent", runner=runner,
        )

    async def test_accept_creates_active_internal_account_role_job_and_provisions(self):
        token, request = self.issue_token()
        runner = FakeRunner(self.keys_db)
        result = await self._accept(token, runner=runner)
        self.assertEqual(
            result,
            {"activated": True, "login_name": TEST_EMAIL, "provisioning": "applied"},
        )
        account = self.store.find_account_by_email(TEST_EMAIL)
        self.assertIsNotNone(account)
        assert account is not None
        self.assertEqual(account["kind"], "internal")
        self.assertEqual(account["status"], "active")
        self.assertEqual(account["login_name"], TEST_EMAIL)
        self.assertEqual(account["display_name"], "Alice")
        self.assertIsNotNone(account["email_verified_at"])
        self.assertFalse(account["must_change_password"])
        self.assertEqual(self.store.authenticate_password(TEST_EMAIL, TEST_PASSWORD)["id"], account["id"])
        roles = self.raw_rows("SELECT role FROM admin_account_roles WHERE account_id=?", (account["id"],))
        self.assertEqual([row["role"] for row in roles], ["internal_member"])
        consumed = self.raw_row("SELECT * FROM admin_registration_requests WHERE id=?", (request["id"],))
        self.assertIsNotNone(consumed["consumed_at"])
        job = self.store.get_onboarding_job_by_source("registration", request["id"])
        self.assertIsNotNone(job)
        assert job is not None
        self.assertEqual(job["status"], "applied")
        self.assertEqual(job["attempts"], 1)
        self.assertIsNone(job["last_error"])
        self.assertEqual(job["idempotency_key"], f"registration:{request['id']}")
        expected_plan = provisioning.build_provision_plan(self.valid_policy(), account["id"])
        self.assertEqual(job["payload"], expected_plan)
        self.assertEqual(len(runner.calls), 1)
        org_rows = self.keys_rows(
            "SELECT * FROM organization_memberships WHERE user_id=?", (account["id"],)
        )
        self.assertEqual(len(org_rows), 1)
        self.assertEqual(org_rows[0]["organization_id"], "org-a")
        self.assertEqual(org_rows[0]["user_role"], "org_member")
        team_rows = self.keys_rows(
            "SELECT * FROM team_memberships WHERE user_id=?", (account["id"],)
        )
        self.assertEqual(len(team_rows), 1)
        self.assertEqual(team_rows[0]["team_id"], "tm-a")
        self.assertEqual(team_rows[0]["role"], "user")
        raw_db = Path(self.admin_db).read_bytes()
        self.assertNotIn(TEST_PASSWORD.encode(), raw_db)
        self.assertNotIn(token.encode(), raw_db)
        events = self.store.list_auth_events()
        completed = [e for e in events if e["event"] == "registration_completed"]
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["detail"].get("provisioning"), "applied")
        for event in events:
            rendered = json.dumps(event, ensure_ascii=False)
            self.assertNotIn(TEST_PASSWORD, rendered)
            self.assertNotIn(token, rendered)

    async def test_display_name_defaults_and_validation(self):
        for email, display, expected in (
            ("one@example.com", "", "one"),
            ("two@example.com", "   ", "two"),
        ):
            self.save_policy()
            self.configure_mail()
            registration.submit_registration(
                self.store, self.main, email, "203.0.113.9", limiter=self.high_limiter(),
            )
            row = self.pending_request(email)
            assert row is not None
            token = self.request_token(row["id"])
            result = await self._accept(token, display_name=display, runner=FakeRunner(self.keys_db))
            self.assertEqual(result["provisioning"], "applied")
            account = self.store.find_account_by_email(email)
            assert account is not None
            self.assertEqual(account["display_name"], expected)

        token, request = self.issue_token(TEST_EMAIL)
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(token, display_name="x" * 65)
        self.assertEqual(ctx.exception.code, "invalid_display_name")
        self.assertEqual(ctx.exception.status, 400)
        self.assertIsNone(
            self.raw_row("SELECT consumed_at FROM admin_registration_requests WHERE id=?", (request["id"],))["consumed_at"]
        )
        self.assertIsNone(self.store.find_account_by_email(TEST_EMAIL))

        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(token, display_name="bad\x00name")
        self.assertEqual(ctx.exception.code, "invalid_display_name")

    async def test_password_policy_error_does_not_consume_token(self):
        token, request = self.issue_token()
        for bad in ("", "short", "x" * 129):
            with self.subTest(length=len(bad)):
                with self.assertRaises(registration.RegistrationError) as ctx:
                    await self._accept(token, password=bad)
                self.assertEqual(ctx.exception.code, "password_policy")
                self.assertEqual(ctx.exception.status, 400)
        row = self.raw_row("SELECT * FROM admin_registration_requests WHERE id=?", (request["id"],))
        self.assertIsNone(row["consumed_at"])
        self.assertIsNone(self.store.find_account_by_email(TEST_EMAIL))

    async def test_invalid_expired_revoked_reused_tokens(self):
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept("not-a-real-token")
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("registration_invalid", 400))

        expired_token, expired_req = self.issue_token("expired@example.com")
        self.clock.advance(30 * 60 + 1)
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(expired_token, runner=FakeRunner(self.keys_db))
        self.assertEqual(ctx.exception.code, "registration_expired")
        self.assertIsNone(
            self.raw_row("SELECT consumed_at FROM admin_registration_requests WHERE id=?", (expired_req["id"],))["consumed_at"]
        )

        old_token, _ = self.issue_token("revoked@example.com")
        self.save_policy()
        self.configure_mail()
        registration.submit_registration(
            self.store, self.main, "revoked@example.com", "203.0.113.9", limiter=self.high_limiter(),
        )
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(old_token, runner=FakeRunner(self.keys_db))
        self.assertEqual(ctx.exception.code, "registration_invalid")

        token, request = self.issue_token()
        runner = FakeRunner(self.keys_db)
        first = await self._accept(token, runner=runner)
        self.assertEqual(first["provisioning"], "applied")
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(token, runner=runner)
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("registration_used", 400))
        self.assertEqual(
            len(self.raw_rows("SELECT * FROM admin_accounts WHERE email=?", (TEST_EMAIL,))), 1
        )
        self.assertEqual(len(runner.calls), 1)

    async def test_policy_invalidated_after_issue_blocks_without_consuming(self):
        token, request = self.issue_token()
        self.store.save_onboarding_policy({"self_registration_enabled": False}, actor="test")
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(token, runner=FakeRunner(self.keys_db))
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("onboarding_policy_invalid", 409))
        row = self.raw_row("SELECT consumed_at FROM admin_registration_requests WHERE id=?", (request["id"],))
        self.assertIsNone(row["consumed_at"])
        self.assertIsNone(self.store.find_account_by_email(TEST_EMAIL))

        self.save_policy()
        result = await self._accept(token, runner=FakeRunner(self.keys_db))
        self.assertEqual(result["provisioning"], "applied")

        broken_token, broken_req = self.issue_token("broken@example.com")
        self.save_policy(default_team_id="tm-off")
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(broken_token, runner=FakeRunner(self.keys_db))
        self.assertEqual(ctx.exception.code, "onboarding_policy_invalid")
        self.assertIsNone(ctx.exception.fields)
        self.assertIsNone(
            self.raw_row("SELECT consumed_at FROM admin_registration_requests WHERE id=?", (broken_req["id"],))["consumed_at"]
        )

        domain_token, domain_req = self.issue_token("domain@example.com")
        self.save_policy(allowed_email_domains=["other.example"])
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(domain_token, runner=FakeRunner(self.keys_db))
        self.assertEqual(ctx.exception.code, "onboarding_policy_invalid")
        self.assertIsNone(
            self.raw_row("SELECT consumed_at FROM admin_registration_requests WHERE id=?", (domain_req["id"],))["consumed_at"]
        )

    async def test_email_conflict_fails_closed_without_consuming(self):
        token, request = self.issue_token(TEST_EMAIL)
        other, _ = self.store.create_account("other", "internal", "Other", created_by="bootstrap")
        self.store.set_account_email(other["id"], TEST_EMAIL)
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(token, runner=FakeRunner(self.keys_db))
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("email_conflict", 409))
        row = self.raw_row("SELECT consumed_at FROM admin_registration_requests WHERE id=?", (request["id"],))
        self.assertIsNone(row["consumed_at"])
        self.assertEqual(
            len(self.raw_rows("SELECT * FROM admin_accounts WHERE email=? COLLATE NOCASE", (TEST_EMAIL,))), 1
        )
        self.assertIsNone(self.store.get_onboarding_job_by_source("registration", request["id"]))

        login_token, login_req = self.issue_token(TEST_EMAIL_2)
        self.store.create_account(TEST_EMAIL_2, "internal", "Occupied", created_by="bootstrap")
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(login_token, runner=FakeRunner(self.keys_db))
        self.assertEqual(ctx.exception.code, "email_conflict")
        self.assertIsNone(
            self.raw_row("SELECT consumed_at FROM admin_registration_requests WHERE id=?", (login_req["id"],))["consumed_at"]
        )

    async def test_job_creation_failure_rolls_back_account_role_and_consumption(self):
        token, request = self.issue_token()
        self.raw_exec(
            "CREATE TRIGGER fail_job_insert BEFORE INSERT ON admin_onboarding_jobs "
            "BEGIN SELECT RAISE(ABORT, 'job boom'); END"
        )
        runner = FakeRunner(self.keys_db)
        with self.assertRaises(registration.RegistrationError) as ctx:
            await self._accept(token, runner=runner)
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("registration_unavailable", 503))
        self.assertNotIn("job boom", ctx.exception.message)
        self.assertIsNone(self.store.find_account_by_email(TEST_EMAIL))
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_account_roles")), 0)
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_accounts")), 0)
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_onboarding_jobs")), 0)
        row = self.raw_row("SELECT consumed_at FROM admin_registration_requests WHERE id=?", (request["id"],))
        self.assertIsNone(row["consumed_at"])
        self.assertEqual(len(runner.calls), 0)

    async def test_provisioning_failure_keeps_account_job_and_retry_recovers(self):
        token, request = self.issue_token()
        failing = FakeRunner(self.keys_db, fail=True)
        result = await self._accept(token, runner=failing)
        self.assertEqual(result["activated"], True)
        self.assertEqual(result["login_name"], TEST_EMAIL)
        self.assertEqual(result["provisioning"], "failed")
        account = self.store.find_account_by_email(TEST_EMAIL)
        assert account is not None
        job = self.store.get_onboarding_job_by_source("registration", request["id"])
        assert job is not None
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["last_error"], "provisioning_apply_failed")
        self.assertEqual(job["attempts"], 1)
        self.assertEqual(self.keys_rows("SELECT * FROM organization_memberships"), [])
        self.assertEqual(self.keys_rows("SELECT * FROM team_memberships"), [])

        good = FakeRunner(self.keys_db)
        retried = await provisioning.retry_job(self.store, job["id"], change_flow, runner=good)
        self.assertEqual(retried["status"], "applied")
        self.assertEqual(len(good.calls), 1)
        stored = self.store.get_onboarding_job(job["id"])
        self.assertEqual(stored["status"], "applied")
        self.assertEqual(stored["attempts"], 2)
        self.assertEqual(len(self.keys_rows("SELECT * FROM organization_memberships")), 1)
        self.assertEqual(len(self.keys_rows("SELECT * FROM team_memberships")), 1)
        self.assertEqual(
            len(self.raw_rows("SELECT * FROM admin_accounts WHERE email=?", (TEST_EMAIL,))), 1
        )
        self.assertEqual(len(self.store.list_auth_events(event="onboarding_job_applied")), 1)

        again = await provisioning.retry_job(self.store, job["id"], change_flow, runner=good)
        self.assertEqual(again["status"], "applied")
        self.assertEqual(len(good.calls), 1)
        self.assertEqual(len(self.keys_rows("SELECT * FROM organization_memberships")), 1)

    async def test_concurrent_accept_allows_single_consumption(self):
        token, _ = self.issue_token()
        runner = FakeRunner(self.keys_db)

        async def attempt():
            try:
                return await self._accept(token, runner=runner)
            except registration.RegistrationError as exc:
                return exc

        first, second = await asyncio.gather(attempt(), attempt())
        outcomes = [first, second]
        successes = [item for item in outcomes if isinstance(item, dict)]
        failures = [item for item in outcomes if isinstance(item, registration.RegistrationError)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].code, "registration_used")
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_accounts")), 1)
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_account_roles")), 1)
        self.assertEqual(len(self.raw_rows("SELECT * FROM admin_onboarding_jobs")), 1)
        self.assertEqual(len(self.keys_rows("SELECT * FROM organization_memberships")), 1)
        self.assertEqual(len(runner.calls), 1)


# ── T024：公开注册接口 ──────────────────────────────────────────────


class RouteMain:
    def __init__(self, fixture: OnboardingFixture):
        self.ADMIN_DB = fixture.admin_db
        self.KEYS_DB = fixture.keys_db
        self.REGISTRY_DB = fixture.registry_db
        self._store = fixture.store

    def _get_auth_store(self):
        return self._store

    async def _json_body(self, request):
        try:
            body = await request.json()
        except Exception:
            return {}
        return body if isinstance(body, dict) else {}

    def _client_ip(self, request):
        return request.client.host if request.client else "unknown"

    def _admin_db_unavailable(self):
        return JSONResponse(
            {"error": "admin_db_unavailable", "message": "管理库不可用。"}, status_code=503
        )


class RegistrationRouteTests(OnboardingFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.route_main = RouteMain(self)
        self.main_patch = mock.patch.object(registration_routes, "_main", return_value=self.route_main)
        self.main_patch.start()
        self.app = FastAPI()
        self.app.include_router(registration_routes.router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://testserver"
        )
        self.runner = FakeRunner(self.keys_db)
        self.run_patch = mock.patch.object(change_flow, "_run_admin", new=self.runner)
        self.run_patch.start()

    async def asyncTearDown(self):
        await self.client.aclose()
        self.run_patch.stop()
        self.main_patch.stop()

    async def test_register_info_exposes_only_public_fields(self):
        response = await self.client.get("/api/auth/register/info")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"enabled", "site_name"})
        self.assertFalse(body["enabled"])
        self.configure_mail()
        self.save_policy(allowed_email_domains=["corp-secret.example"])
        response = await self.client.get("/api/auth/register/info")
        body = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["enabled"])
        self.assertEqual(body["site_name"], "AI Gateway")
        self.assertEqual(body["support_email"], "support@example.com")
        self.assertNotIn("allowed_email_domains", body)
        self.assertNotIn("corp-secret.example", json.dumps(body))

    async def test_register_info_store_unavailable(self):
        broken = SimpleNamespace(
            ADMIN_DB=None, _get_auth_store=lambda: None,
            _admin_db_unavailable=lambda: JSONResponse({"error": "admin_db_unavailable"}, status_code=503),
        )
        with mock.patch.object(registration_routes, "_main", return_value=broken):
            response = await self.client.get("/api/auth/register/info")
        self.assertEqual(response.status_code, 503)

    async def test_register_unified_responses_and_error_codes(self):
        self.save_policy()
        self.configure_mail()
        first = await self.client.post("/api/auth/register", json={"email": TEST_EMAIL})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), GENERIC)
        outside = await self.client.post("/api/auth/register", json={"email": "x@other.example"})
        self.assertEqual(outside.status_code, 200)
        self.assertEqual(outside.json(), first.json())
        taken, _ = self.store.create_account("taken", "internal", "Taken", created_by="bootstrap")
        self.store.set_account_email(taken["id"], "taken@example.com")
        existing = await self.client.post("/api/auth/register", json={"email": "taken@example.com"})
        self.assertEqual(existing.json(), first.json())
        self.assertEqual(
            len(self.raw_rows(
                "SELECT * FROM admin_registration_requests WHERE email='taken@example.com'"
            )),
            0,
        )
        invalid = await self.client.post("/api/auth/register", json={"email": "bad"})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["error"], "invalid_email")
        non_object = await self.client.post("/api/auth/register", json=["not", "object"])
        self.assertEqual(non_object.status_code, 422)
        self.assertEqual(non_object.json()["error"], "invalid_email")
        for response in (first, outside, existing, invalid, non_object):
            headers = {k.lower(): v for k, v in response.headers.items()}
            self.assertNotIn("authorization", headers)
            self.assertNotIn("set-cookie", headers)

    async def test_register_rate_limit_response(self):
        self.save_policy(self_registration_enabled=False)
        limiter = LoginRateLimiter(window_seconds=900, limit=2, lock_seconds=900, clock=self.clock)
        with mock.patch.object(registration, "_REGISTRATION_LIMITER", limiter):
            for _ in range(2):
                response = await self.client.post("/api/auth/register", json={"email": TEST_EMAIL})
                self.assertEqual(response.status_code, 200)
            blocked = await self.client.post("/api/auth/register", json={"email": TEST_EMAIL})
        self.assertEqual(blocked.status_code, 429)
        body = blocked.json()
        self.assertEqual(body["error"], "too_many_attempts")
        self.assertIsInstance(body["retry_after"], int)
        self.assertGreaterEqual(body["retry_after"], 1)
        self.assertEqual(blocked.headers.get("retry-after"), str(body["retry_after"]))
        rendered = json.dumps(body, ensure_ascii=False)
        self.assertNotIn(TEST_EMAIL, rendered)
        self.assertNotIn("exist", rendered.lower())

    async def test_mail_enqueue_failure_returns_manual_link_and_verifies(self):
        self.save_policy()
        self.configure_mail()
        with mock.patch.object(
            mail, "enqueue_system_mail", side_effect=mail.MailServiceError("mail_not_configured")
        ):
            response = await self.client.post("/api/auth/register", json={"email": TEST_EMAIL})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["message"], registration.GENERIC_MESSAGE)
        self.assertIn("联系外部组织管理员邀请加入", body["message"])
        link = body["verification_link"]
        self.assertTrue(link.startswith("/register/verify#token="))
        self.assertIsInstance(body["verification_expires_at"], int)
        self.assertNotIn("set-cookie", {k.lower() for k in response.headers})
        self.assertNotIn("token_hash", response.text)
        token = urllib.parse.unquote(link.split("#token=", 1)[1])
        info = await self.client.post("/api/auth/register/verify/info", json={"token": token})
        self.assertEqual(info.status_code, 200)
        self.assertTrue(info.json()["valid"])
        accepted = await self.client.post(
            "/api/auth/register/verify/accept",
            json={"token": token, "password": TEST_PASSWORD, "display_name": "Alice"},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(
            accepted.json(),
            {"activated": True, "login_name": TEST_EMAIL, "provisioning": "applied"},
        )
        events_text = json.dumps(
            self.store.list_auth_events(limit=200), ensure_ascii=False, default=str
        )
        self.assertNotIn(token, events_text)
        self.assertNotIn(link, events_text)
        self.assertNotIn(TEST_PASSWORD, events_text)

    async def test_verify_info_and_accept_end_to_end(self):
        self.save_policy()
        self.configure_mail()
        register = await self.client.post("/api/auth/register", json={"email": TEST_EMAIL})
        self.assertEqual(register.status_code, 200)
        request = self.pending_request(TEST_EMAIL)
        assert request is not None
        token = self.request_token(request["id"])

        info = await self.client.post("/api/auth/register/verify/info", json={"token": token})
        self.assertEqual(info.status_code, 200)
        data = info.json()
        self.assertTrue(data["valid"])
        self.assertEqual(data["reason"], "ok")
        self.assertEqual(data["email"], TEST_EMAIL)
        self.assertEqual(data["site_name"], "AI Gateway")
        self.assertEqual(data["expires_at"], request["expires_at"])
        self.assertNotIn(token, info.text)
        invalid = await self.client.post(
            "/api/auth/register/verify/info", json={"token": "wrong"}
        )
        self.assertEqual(invalid.json(), {"valid": False, "reason": "invalid"})
        non_object = await self.client.post("/api/auth/register/verify/info", json=[])
        self.assertEqual(non_object.json(), {"valid": False, "reason": "invalid"})

        accepted = await self.client.post(
            "/api/auth/register/verify/accept",
            json={"token": token, "password": TEST_PASSWORD, "display_name": "Alice"},
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(
            accepted.json(),
            {"activated": True, "login_name": TEST_EMAIL, "provisioning": "applied"},
        )
        self.assertNotIn(token, accepted.text)
        self.assertNotIn(TEST_PASSWORD, accepted.text)
        self.assertNotIn("set-cookie", {k.lower() for k in accepted.headers})
        account = self.store.authenticate_password(TEST_EMAIL, TEST_PASSWORD)
        self.assertIsNotNone(account)
        assert account is not None
        self.assertEqual(account["kind"], "internal")
        roles = self.raw_rows("SELECT role FROM admin_account_roles WHERE account_id=?", (account["id"],))
        self.assertEqual([row["role"] for row in roles], ["internal_member"])
        job = self.store.get_onboarding_job_by_source("registration", request["id"])
        assert job is not None
        self.assertEqual(job["status"], "applied")
        reused = await self.client.post(
            "/api/auth/register/verify/accept",
            json={"token": token, "password": TEST_PASSWORD, "display_name": "Alice"},
        )
        self.assertEqual(reused.status_code, 400)
        self.assertEqual(reused.json()["error"], "registration_used")

    async def test_accept_policy_invalid_and_provisioning_failure_statuses(self):
        token, request = self.issue_token()
        self.save_policy(default_team_id="tm-off")
        blocked = await self.client.post(
            "/api/auth/register/verify/accept",
            json={"token": token, "password": TEST_PASSWORD, "display_name": "Alice"},
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(set(blocked.json()), {"error", "message"})
        self.assertEqual(blocked.json()["error"], "onboarding_policy_invalid")
        self.assertNotIn("fields", blocked.json())
        self.assertNotIn("tm-off", json.dumps(blocked.json(), ensure_ascii=False))
        rejected = self.store.list_auth_events(event="registration_rejected")
        self.assertEqual(len(rejected), 1)
        self.assertEqual(
            rejected[0]["detail"].get("fields"), ["default_project_id", "default_team_id"]
        )
        self.assertIsNone(
            self.raw_row("SELECT consumed_at FROM admin_registration_requests WHERE id=?", (request["id"],))["consumed_at"]
        )

        self.save_policy()
        self.runner.fail = True
        pending = await self.client.post(
            "/api/auth/register/verify/accept",
            json={"token": token, "password": TEST_PASSWORD, "display_name": "Alice"},
        )
        self.runner.fail = False
        self.assertEqual(pending.status_code, 202)
        body = pending.json()
        self.assertEqual(body["activated"], True)
        self.assertEqual(body["provisioning"], "failed")
        rendered = json.dumps(body, ensure_ascii=False)
        for forbidden in ("SQL", "secret", "RuntimeError"):
            self.assertNotIn(forbidden, rendered)
        job = self.store.get_onboarding_job_by_source("registration", request["id"])
        assert job is not None
        self.assertEqual(job["status"], "failed")
        retried = await provisioning.retry_job(self.store, job["id"], change_flow)
        self.assertEqual(retried["status"], "applied")

    async def test_accept_invalid_token_and_non_object_body(self):
        self.save_policy()
        self.configure_mail()
        missing = await self.client.post(
            "/api/auth/register/verify/accept",
            json={"token": "", "password": TEST_PASSWORD, "display_name": "Alice"},
        )
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(missing.json()["error"], "registration_invalid")
        non_object = await self.client.post("/api/auth/register/verify/accept", json=[])
        self.assertEqual(non_object.status_code, 400)
        self.assertEqual(non_object.json()["error"], "registration_invalid")
        weak = await self.client.post(
            "/api/auth/register/verify/accept",
            json={"token": "whatever", "password": "short", "display_name": "Alice"},
        )
        self.assertEqual(weak.status_code, 400)


if __name__ == "__main__":
    unittest.main()
