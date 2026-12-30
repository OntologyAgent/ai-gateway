"""新工作树测试环境初始化：配置自动生成、空数据初始化、重复初始化与口令零明文。"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter

REPO_ROOT = Path(__file__).resolve().parents[3]
ADMIN_SCRIPTS = REPO_ROOT / "aigateway-admin" / "scripts"
ENV_SCRIPT = ADMIN_SCRIPTS / "test-init-env.sh"
INIT_SCRIPT = ADMIN_SCRIPTS / "test-init-db.sh"
DOCS_ENV = REPO_ROOT / "docs" / "environments.md"
ORCA_YAML = REPO_ROOT / "orca.yaml"

SECRET_KEYS = (
    "GATEWAY_TOKEN",
    "GATEWAY_ADMIN_TOKEN",
    "AGW_KEK",
    "DEEPSEEK_API_KEY",
    "UAT_ADMIN_PASSWORD",
)


def parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


class TestEnvInitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.local = self.tmp / "local"
        self.data = self.local / "test" / "data"
        self.db = self.data / "db"
        # 用假 docker 证明初始化不会顺手起容器；一旦调用就留痕
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.docker_log = self.tmp / "docker.log"
        docker = self.bin / "docker"
        docker.write_text(
            '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$FAKE_DOCKER_LOG"\nexit 1\n',
            encoding="utf-8",
        )
        docker.chmod(0o755)
        self.env = dict(os.environ)
        self.env.update(
            {
                "AGW_LOCAL_DIR": str(self.local),
                "PYTHON": sys.executable,
                "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
                "FAKE_DOCKER_LOG": str(self.docker_log),
            }
        )

    def run_script(self, script: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            env=self.env,
            cwd=REPO_ROOT,
        )

    def init_env(self) -> subprocess.CompletedProcess[str]:
        return self.run_script(ENV_SCRIPT)

    def init_data(self) -> subprocess.CompletedProcess[str]:
        return self.run_script(INIT_SCRIPT)

    def assert_db_columns(self, path: Path, tables: dict[str, tuple[str, ...]]) -> None:
        self.assertTrue(path.is_file(), path)
        conn = sqlite3.connect(path)
        try:
            for table, columns in tables.items():
                conn.execute(f"SELECT {', '.join(columns)} FROM {table} LIMIT 0")
        finally:
            conn.close()

    def assert_gateway_schemas(self) -> None:
        self.assert_db_columns(
            self.db / "gw-reg.db",
            {
                "providers": ("id", "name", "credential_ref", "enabled"),
                "endpoints": (
                    "id",
                    "provider_id",
                    "model_name",
                    "native_format",
                    "upstream_model",
                    "base_url",
                    "model_kind",
                    "priority",
                    "enabled",
                    "model_version",
                    "context_window",
                    "max_output_tokens",
                ),
            },
        )
        self.assert_db_columns(
            self.db / "gw-keys.db",
            {
                "virtual_keys": (
                    "id",
                    "tenant_id",
                    "key_hash",
                    "enabled",
                    "user_id",
                    "organization_id",
                    "team_id",
                    "project_id",
                    "agent_id",
                    "is_service_account",
                    "default_project_id",
                    "default_application_id",
                    "default_tool_id",
                    "expires_at",
                    "key_prefix",
                    "created_at",
                    "note",
                    "allowed_models",
                    "blocked",
                    "key_alias",
                ),
                "organizations": ("id", "tenant_id", "kind", "enabled"),
                "users": ("id", "tenant_id", "enabled", "status"),
                "organization_memberships": ("user_id", "organization_id", "enabled"),
                "teams": ("id", "tenant_id", "organization_id", "enabled"),
                "team_memberships": ("team_id", "user_id", "enabled"),
                "projects": ("id", "tenant_id", "team_id", "enabled"),
                "agents": ("id", "tenant_id", "enabled", "kill_switch"),
            },
        )

    async def assert_admin_login(self, login: str, password: str) -> None:
        admin_db = str(self.db / "gw-admin.db")
        store = AuthStore(admin_db)
        perm = PermissionStore(admin_db)
        patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", perm),
            mock.patch.object(main, "ADMIN_DB", admin_db),
            mock.patch.object(main, "KEYS_DB", str(self.db / "gw-keys.db")),
            mock.patch.object(main, "REGISTRY_DB", str(self.db / "gw-reg.db")),
            mock.patch.object(main, "USAGE_DB", str(self.db / "gw-usage.db")),
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_LOGIN_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_plans", {}),
        ]
        for patcher in patches:
            patcher.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )
        try:
            health = await client.get("/api/health")
            self.assertEqual(health.status_code, 200, health.text)
            self.assertTrue(health.json()["admin_db_ready"], health.text)

            login_resp = await client.post(
                "/api/auth/login", json={"username": login, "password": password}
            )
            self.assertEqual(login_resp.status_code, 200, login_resp.text)
            body = login_resp.json()
            self.assertEqual(body["account"]["login_name"], login)
            self.assertEqual(body["account"]["role"], "platform_admin")
        finally:
            await client.aclose()

    # AC-1：新工作树初始化只自动生成配置（权限 600），不建数据、不起容器、不占端口
    async def test_ac1_worktree_setup_generates_private_config_without_starting_containers(self) -> None:
        result = self.init_env()

        self.assertEqual(result.returncode, 0, result.stderr)
        env_file = self.local / "test.env"
        self.assertTrue(env_file.is_file(), result.stdout + result.stderr)
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        values = parse_env(env_file)
        for key in SECRET_KEYS:
            self.assertTrue(values.get(key), f"缺少 {key}")
        self.assertGreaterEqual(len(values["UAT_ADMIN_PASSWORD"]), 12)
        self.assertEqual(len(values["GATEWAY_TOKEN"]), len(values["GATEWAY_ADMIN_TOKEN"]))
        for key in SECRET_KEYS:
            for other in SECRET_KEYS:
                if key < other:
                    self.assertNotEqual(values[key], values[other], f"{key} 与 {other} 相同")
        for key in SECRET_KEYS:
            self.assertNotIn(values[key], result.stdout + result.stderr)
        self.assertFalse(self.data.exists(), "工作树初始化不应提前建测试数据")
        self.assertFalse(self.docker_log.exists(), "工作树初始化不应调用 docker 启动容器")

        orca = ORCA_YAML.read_text(encoding="utf-8")
        self.assertIn("scripts/test-init-env.sh", orca)
        self.assertNotIn("compose.test.yaml up", orca)

    # AC-2：空数据初始化出网关可读的结构与验收账号，管理面健康、账号能登录
    async def test_ac2_empty_data_init_creates_schemas_and_acceptance_account_can_login(self) -> None:
        env_result = self.init_env()
        self.assertEqual(env_result.returncode, 0, env_result.stderr)
        env_before = (self.local / "test.env").read_bytes()

        result = self.init_data()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.local / "test.env").read_bytes(), env_before)
        self.assert_gateway_schemas()
        self.assertTrue((self.db / "gw-usage.db").is_file())
        values = parse_env(self.local / "test.env")
        login = values["UAT_ADMIN_LOGIN"]
        password = values["UAT_ADMIN_PASSWORD"]
        self.assertEqual(login, "uat-admin")
        self.assertNotIn(password, result.stdout + result.stderr)
        await self.assert_admin_login(login, password)

    def test_ac2_docs_describe_init_start_health_and_account_without_password(self) -> None:
        # 流程文档真源已迁至本机 ~/.orca/process-rules/environments.md；CI 上无此目录时只校验仓库指针文件。
        pointer = DOCS_ENV.read_text(encoding="utf-8")
        self.assertIn("/.orca/process-rules/", pointer)
        local_docs = Path.home() / ".orca" / "process-rules" / "environments.md"
        docs = local_docs.read_text(encoding="utf-8") if local_docs.is_file() else pointer
        if local_docs.is_file():
            for needed in (
                "test-init-env.sh",
                "test-init-db.sh",
                "docker compose -f compose.test.yaml up -d",
                "UAT_ADMIN_PASSWORD",
            ):
                self.assertIn(needed, docs)
            # 文档可能写死 slot1 地址，也可能按 2 套并行 slot 写占位端口；至少要有两处验活命令写法之一
            self.assertTrue(
                "http://127.0.0.1:18081/healthz" in docs
                or "http://127.0.0.1:<slot 网关端口>/healthz" in docs,
                "文档缺少网关验活地址说明",
            )
            self.assertTrue(
                "http://127.0.0.1:8790/api/health" in docs
                or "http://127.0.0.1:<slot 管理面端口>/api/health" in docs,
                "文档缺少管理面验活地址说明",
            )
        self.assertIsNone(
            re.search(r"UAT_ADMIN_PASSWORD\s*[=:]\s*\S+", docs),
            "文档只能写口令获取方式，不能写出口令本身",
        )

    # AC-3：已有配置、数据为空时能补齐验收账号并登录
    async def test_ac3_existing_config_with_empty_data_initializes_acceptance_account(self) -> None:
        env_result = self.init_env()
        self.assertEqual(env_result.returncode, 0, env_result.stderr)
        self.data.mkdir(parents=True, exist_ok=True)
        env_before = (self.local / "test.env").read_bytes()

        result = self.init_data()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.local / "test.env").read_bytes(), env_before)
        self.assert_gateway_schemas()
        values = parse_env(self.local / "test.env")
        await self.assert_admin_login(values["UAT_ADMIN_LOGIN"], values["UAT_ADMIN_PASSWORD"])

    async def test_ac3_legacy_config_without_account_vars_gets_account(self) -> None:
        self.local.mkdir(parents=True, exist_ok=True)
        env_file = self.local / "test.env"
        env_file.write_text(
            "GATEWAY_TOKEN=legacy-gateway-token-placeholder\n"
            "GATEWAY_ADMIN_TOKEN=legacy-admin-token-placeholder\n"
            "DEEPSEEK_API_KEY=legacy-upstream-key-placeholder\n"
            "AGW_KEK=legacy-kek-placeholder\n",
            encoding="utf-8",
        )
        env_file.chmod(0o600)

        result = self.init_data()

        self.assertEqual(result.returncode, 0, result.stderr)
        text = env_file.read_text(encoding="utf-8")
        self.assertIn("GATEWAY_TOKEN=legacy-gateway-token-placeholder", text)
        values = parse_env(env_file)
        self.assertTrue(values.get("UAT_ADMIN_LOGIN"))
        self.assertTrue(values.get("UAT_ADMIN_PASSWORD"))
        await self.assert_admin_login(values["UAT_ADMIN_LOGIN"], values["UAT_ADMIN_PASSWORD"])

    def seed_existing_data(self) -> dict[str, object]:
        reg = sqlite3.connect(self.db / "gw-reg.db")
        try:
            reg.execute("INSERT INTO settings(key, value) VALUES('uat.keep', 'keep-me')")
            reg.commit()
        finally:
            reg.close()
        keys = sqlite3.connect(self.db / "gw-keys.db")
        try:
            keys.execute(
                "INSERT INTO organizations (id, tenant_id, kind, enabled, name) "
                "VALUES('org-keep', 't1', 'internal', 1, '保留组织')"
            )
            keys.execute(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled) "
                "VALUES('key-keep', 't1', 'hash-keep', 1)"
            )
            keys.commit()
        finally:
            keys.close()
        usage = sqlite3.connect(self.db / "gw-usage.db")
        try:
            usage.execute("CREATE TABLE usage_marker (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            usage.execute("INSERT INTO usage_marker(key, value) VALUES('uat.keep', 'usage-me')")
            usage.commit()
        finally:
            usage.close()
        return self.snapshot_existing_data()

    def snapshot_existing_data(self) -> dict[str, object]:
        reg = sqlite3.connect(self.db / "gw-reg.db")
        try:
            reg_settings = reg.execute(
                "SELECT value FROM settings WHERE key='uat.keep'"
            ).fetchone()
            endpoints = reg.execute("SELECT count(*) FROM endpoints").fetchone()[0]
        finally:
            reg.close()
        keys = sqlite3.connect(self.db / "gw-keys.db")
        try:
            org = keys.execute(
                "SELECT name FROM organizations WHERE id='org-keep'"
            ).fetchone()
            key_rows = keys.execute(
                "SELECT id, tenant_id, key_hash, enabled FROM virtual_keys ORDER BY id"
            ).fetchall()
        finally:
            keys.close()
        usage = sqlite3.connect(self.db / "gw-usage.db")
        try:
            usage_marker = usage.execute(
                "SELECT value FROM usage_marker WHERE key='uat.keep'"
            ).fetchone()
        finally:
            usage.close()
        conn = sqlite3.connect(self.db / "gw-admin.db")
        try:
            account = conn.execute(
                "SELECT id, login_name, password_hash, status FROM admin_accounts "
                "WHERE login_name='uat-admin'"
            ).fetchone()
        finally:
            conn.close()
        role = PermissionStore(str(self.db / "gw-admin.db")).get_role(account[0]) if account else None
        return {
            "reg_settings": reg_settings,
            "endpoints": endpoints,
            "key_org": org,
            "key_rows": key_rows,
            "usage_marker": usage_marker,
            "account": account,
            "role": role,
        }

    # AC-4：重复初始化不改配置、不动账号、不丢数据
    async def test_ac4_repeated_init_preserves_config_account_and_data(self) -> None:
        self.assertEqual(self.init_env().returncode, 0)
        self.assertEqual(self.init_data().returncode, 0)
        env_before = (self.local / "test.env").read_bytes()
        values = parse_env(self.local / "test.env")
        before = self.seed_existing_data()

        result = self.init_data()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.local / "test.env").read_bytes(), env_before)
        self.assertEqual(self.snapshot_existing_data(), before)
        await self.assert_admin_login(values["UAT_ADMIN_LOGIN"], values["UAT_ADMIN_PASSWORD"])

    # AC-5：配置缺失时补齐配置，已有数据保持原样
    async def test_ac5_missing_config_is_restored_without_touching_existing_data(self) -> None:
        self.assertEqual(self.init_env().returncode, 0)
        self.assertEqual(self.init_data().returncode, 0)
        before = self.seed_existing_data()
        (self.local / "test.env").unlink()

        result = self.init_data()

        self.assertEqual(result.returncode, 0, result.stderr)
        env_file = self.local / "test.env"
        self.assertTrue(env_file.is_file())
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        values = parse_env(env_file)
        for key in SECRET_KEYS:
            self.assertTrue(values.get(key), f"补齐的配置缺少 {key}")
        self.assertEqual(self.snapshot_existing_data(), before)

    # AC-6：仓库与文档里没有测试口令明文；口令每次现生成
    def test_ac6_no_test_password_plaintext_in_repo_or_docs(self) -> None:
        first = self.init_env()
        self.assertEqual(first.returncode, 0, first.stderr)
        first_values = parse_env(self.local / "test.env")
        self.local.rename(self.tmp / "local-first")
        second = self.init_env()
        self.assertEqual(second.returncode, 0, second.stderr)
        second_values = parse_env(self.local / "test.env")

        for key in SECRET_KEYS:
            self.assertNotEqual(first_values[key], second_values[key], f"{key} 写死了")
            self.assertNotIn(first_values[key], first.stdout + first.stderr)
        password = first_values["UAT_ADMIN_PASSWORD"]
        self.assertGreaterEqual(len(password), 12)

        listed = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
            capture_output=True,
            check=True,
        ).stdout.split(b"\0")
        patterns = (
            r"(?i)UAT_ADMIN_PASSWORD\s*[=:]\s*['\"]?[A-Za-z0-9_-]{8,}",
            r"(?i)(?:验收账号|测试口令|uat-admin)[^\n]{0,40}(?:口令|密码|password)"
            r"[^\n]{0,10}[:：=]\s*[`'\" ]?[A-Za-z0-9][A-Za-z0-9_-]{7,}",
        )
        self_path = Path(__file__).resolve()
        for raw in listed:
            if not raw:
                continue
            path = REPO_ROOT / raw.decode("utf-8")
            if path.resolve() == self_path or not path.is_file():
                continue
            data = path.read_bytes()
            if b"\0" in data[:4096] or len(data) > 2_000_000:
                continue
            text = data.decode("utf-8", errors="ignore")
            self.assertNotIn(password, text, f"测试口令出现在 {path}")
            for pattern in patterns:
                self.assertIsNone(re.search(pattern, text), f"{path} 里像写了固定测试口令")


if __name__ == "__main__":
    unittest.main()
