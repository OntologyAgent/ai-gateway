"""WP0：管理库 v4→v5 迁移、登记库价格表迁入与哈希一致性测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from server import pricing_migration
from server.pricing import service as pricing
from server.auth.store import AuthStore


LEGACY_REGISTRY_SCHEMA = """
CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);
CREATE TABLE model_prices (
  id TEXT NOT NULL, version INTEGER NOT NULL,
  provider_id TEXT NOT NULL DEFAULT '', model TEXT NOT NULL, native_format TEXT NOT NULL DEFAULT '',
  currency TEXT NOT NULL DEFAULT 'USD',
  input_price_micros INTEGER NOT NULL, output_price_micros INTEGER NOT NULL,
  cache_read_price_micros INTEGER NOT NULL, cache_write_price_micros INTEGER,
  effective_from TEXT NOT NULL, effective_to TEXT, note TEXT,
  created_at TEXT NOT NULL, change_id TEXT,
  PRIMARY KEY (id, version)
);
INSERT INTO providers VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1);
INSERT INTO model_prices VALUES
  ('ds-flash', 1, 'deepseek', 'deepseek-flash', 'anthropic_messages', 'USD',
   300000, 1200000, 6000, NULL, '2026-12-01T00:00:00Z', '2027-01-01T00:00:00Z',
   '旧版本', '2026-12-01T00:00:00Z', 'chg-1'),
  ('ds-flash', 2, 'deepseek', 'deepseek-flash', 'anthropic_messages', 'USD',
   450000, 1500000, 9000, 12000, '2027-01-01T00:00:00Z', NULL,
   '新版本', '2026-12-15T00:00:00Z', 'chg-2'),
  ('glm-cny', 1, '', 'glm-5.3', '', 'CNY',
   8000000, 28000000, 2000000, NULL, '2026-12-01T00:00:00Z', NULL,
   '通用人民币', '2026-12-01T00:00:00Z', NULL);
PRAGMA user_version=6;
"""


def _make_registry(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_REGISTRY_SCHEMA)
    conn.commit()
    conn.close()


def _make_v4_admin(path: Path) -> None:
    store = AuthStore(path)
    store.initialize()
    conn = sqlite3.connect(path)
    for table in (
        "billing_meters", "model_prices", "price_rules", "billing_plans",
        "provider_credit_packs", "provider_fees", "billing_plan_holdings",
        "provider_credit_ledger", "pricing_changes", "usage_ratings", "rating_lines",
        "tracking_providers", "tracking_sources", "tracking_snapshots", "tracking_runs",
        "tracking_run_items", "tracking_proposals", "tracking_proposal_evidence",
        "tracking_proposal_revisions", "tracking_events",
    ):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.execute("PRAGMA user_version=4")
    conn.commit()
    conn.close()


class AdminDbV5MigrationTests(unittest.TestCase):
    def test_v4_to_v5_creates_all_pricing_and_tracking_tables_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admin.db"
            _make_v4_admin(path)
            conn = sqlite3.connect(path)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 4)
            conn.close()

            AuthStore(path).initialize()
            conn = sqlite3.connect(path)
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            conn.close()
            self.assertEqual(version, 11)
            for table in (
                "billing_meters", "model_prices", "price_rules", "billing_plans",
                "provider_credit_packs", "provider_fees", "billing_plan_holdings",
                "provider_credit_ledger", "pricing_changes", "usage_ratings", "rating_lines",
                "tracking_providers", "tracking_sources", "tracking_snapshots", "tracking_runs",
                "tracking_run_items", "tracking_proposals", "tracking_proposal_evidence",
                "tracking_proposal_revisions", "tracking_events",
            ):
                self.assertIn(table, tables)

            # 重复初始化是空操作
            AuthStore(path).initialize()
            conn = sqlite3.connect(path)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 11)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM model_prices").fetchone()[0], 0
            )
            conn.close()

    def test_v4_to_v5_keeps_existing_accounts_sessions_roles_and_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admin.db"
            _make_v4_admin(path)
            conn = sqlite3.connect(path)
            conn.execute(
                "INSERT INTO admin_accounts (id, kind, login_name, display_name, password_hash, status,"
                " must_change_password, created_by, created_at)"
                " VALUES ('acct-old','internal','old-admin','旧管理员','$argon2id$hash','active',0,"
                " 'bootstrap','2026-01-01T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO admin_account_roles VALUES"
                " ('acct-old','platform_admin','bootstrap','2026-01-01T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO admin_sessions (id, account_id, token_hash, created_at, expires_at, last_seen_at)"
                " VALUES ('sess-old','acct-old','hash-session',1,2,1)"
            )
            conn.execute(
                "INSERT INTO admin_auth_events (ts, event, actor_id, target_account_id, login_name, result)"
                " VALUES ('2026-01-01T00:00:00Z','login','acct-old','acct-old','old-admin','success')"
            )
            conn.execute(
                "INSERT INTO chat_turn_logs (ts, conversation_id, account_id, user_message, answer)"
                " VALUES ('2026-01-01T00:00:00Z','conv-old','acct-old','旧消息','旧回答')"
            )
            conn.commit()
            conn.close()

            AuthStore(path).initialize()

            conn = sqlite3.connect(path)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 11)
            self.assertEqual(
                conn.execute("SELECT display_name FROM admin_accounts WHERE id='acct-old'").fetchone()[0],
                "旧管理员",
            )
            self.assertEqual(
                conn.execute("SELECT role FROM admin_account_roles WHERE account_id='acct-old'").fetchone()[0],
                "platform_admin",
            )
            self.assertEqual(
                conn.execute("SELECT token_hash FROM admin_sessions WHERE id='sess-old'").fetchone()[0],
                "hash-session",
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM admin_auth_events WHERE actor_id='acct-old'").fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT answer FROM chat_turn_logs WHERE conversation_id='conv-old'").fetchone()[0],
                "旧回答",
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM model_prices").fetchone()[0], 0)
            conn.close()

    def test_fresh_admin_db_starts_at_v5(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admin.db"
            AuthStore(path).initialize()
            conn = sqlite3.connect(path)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 11)
            cols = [row[1] for row in conn.execute("PRAGMA table_info(model_prices)")]
            conn.close()
            self.assertEqual(cols, list(pricing.PRICE_COLUMNS))


class PriceMigrationTests(unittest.TestCase):
    def test_plan_does_not_write_and_apply_moves_with_hash_idempotence(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "reg.db"
            admin = Path(tmp) / "admin.db"
            _make_registry(registry)

            plan = pricing_migration.migrate_prices(str(registry), str(admin), plan_only=True)
            self.assertTrue(plan["ok"])
            self.assertEqual(plan["mode"], "plan")
            self.assertEqual(plan["source_count"], 3)
            self.assertEqual(plan["would_insert"], 3)
            self.assertFalse(admin.exists(), "预览不能创建或写管理库")

            applied = pricing_migration.migrate_prices(str(registry), str(admin))
            self.assertTrue(applied["ok"])
            self.assertEqual(applied["inserted"], 3)
            self.assertEqual(applied["source_count"], applied["target_count_after"])
            self.assertEqual(applied["source_hash"], applied["target_hash_after"])
            self.assertFalse(applied["idempotent"])

            conn = sqlite3.connect(admin)
            rows = conn.execute(
                "SELECT id, version, provider_id, currency, input_price_micros, effective_to, note, change_id "
                "FROM model_prices ORDER BY id, version"
            ).fetchall()
            conn.close()
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0][0:2], ("ds-flash", 1))
            self.assertEqual(rows[1][0:2], ("ds-flash", 2))
            self.assertIsNone(rows[1][5])
            self.assertEqual(rows[2][0:2], ("glm-cny", 1))
            self.assertEqual(rows[2][3], "CNY")

            # 重复迁移幂等：不重复插入，哈希仍一致
            again = pricing_migration.migrate_prices(str(registry), str(admin))
            self.assertTrue(again["ok"])
            self.assertTrue(again["idempotent"])
            self.assertEqual(again["inserted"], 0)
            self.assertEqual(again["target_hash_after"], applied["target_hash_after"])
            conn = sqlite3.connect(admin)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM model_prices").fetchone()[0], 3)
            conn.close()

            # 登记库已升 v7 移除价格表后再跑：视为已迁移，不报错、不丢管理库数据
            conn = sqlite3.connect(registry)
            conn.execute("DROP TABLE model_prices")
            conn.execute("PRAGMA user_version=7")
            conn.commit()
            conn.close()
            after_removal = pricing_migration.migrate_prices(str(registry), str(admin))
            self.assertTrue(after_removal["ok"])
            self.assertTrue(after_removal["idempotent"])
            self.assertEqual(after_removal["target_count_after"], 3)

    def test_mismatch_refuses_to_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "reg.db"
            admin = Path(tmp) / "admin.db"
            _make_registry(registry)
            pricing_migration.migrate_prices(str(registry), str(admin))
            conn = sqlite3.connect(admin)
            conn.execute("UPDATE model_prices SET input_price_micros = 999 WHERE id='ds-flash' AND version=2")
            conn.commit()
            conn.close()
            with self.assertRaises(pricing_migration.PricingMigrationError):
                pricing_migration.migrate_prices(str(registry), str(admin))

    def test_registry_untracked_guard_and_list_prices(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "reg.db"
            admin = Path(tmp) / "admin.db"
            _make_registry(registry)
            AuthStore(admin).initialize()
            with self.assertRaises(pricing.PricingNotReady):
                pricing.list_prices(str(admin), str(registry))
            pricing_migration.migrate_prices(str(registry), str(admin))
            rows = pricing.list_prices(str(admin), str(registry))
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0]["provider_name"], "DeepSeek")
            self.assertIsNone(rows[2]["provider_name"])
            filtered = pricing.list_prices(str(admin), str(registry), id_filter="glm-cny")
            self.assertEqual(len(filtered), 1)


class ManagementPricePublishTests(unittest.TestCase):
    def _setup(self) -> tuple[tempfile.TemporaryDirectory, Path, Path]:
        tmp = tempfile.TemporaryDirectory()
        registry = Path(tmp.name) / "reg.db"
        admin = Path(tmp.name) / "admin.db"
        registry.touch()
        conn = sqlite3.connect(registry)
        conn.execute(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)"
        )
        conn.execute("INSERT INTO providers VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1)")
        conn.commit()
        conn.close()
        AuthStore(admin).initialize()
        return tmp, registry, admin

    def _op(self, **overrides):
        op = {
            "op": "price.publish", "id": "ds-flash", "provider_id": "deepseek",
            "model": "deepseek-flash", "native_format": "anthropic_messages", "currency": "USD",
            "input_price_micros": 300000, "output_price_micros": 1200000,
            "cache_read_price_micros": 6000, "effective_from": "2026-12-01T00:00:00+08:00",
        }
        op.update(overrides)
        return op

    def test_plan_apply_versioning_audit_and_validation(self):
        tmp, registry, admin = self._setup()
        try:
            code, report, detail = pricing.plan_price_change(
                [self._op()], "c_price_1", str(admin), str(registry)
            )
            self.assertEqual(code, 0, detail)
            assert report is not None
            self.assertTrue(report["ok"])
            self.assertFalse(report["reload_required"])
            after = report["changes"][0]["after"]
            self.assertEqual(after["version"], 1)
            self.assertEqual(after["effective_from"], "2026-11-30T16:00:00Z")
            self.assertIsNone(after.get("closed_previous_version"))

            doc = {"change_id": "c_price_1", "actor": "admin", "source_ip": "127.0.0.1", "reason": "测试", "ops": [self._op()]}
            code, report, detail = pricing.apply_price_change(doc, str(admin), str(registry))
            self.assertEqual(code, 0, detail)
            assert report is not None
            self.assertTrue(report["ok"])
            rows = pricing.list_prices(str(admin), str(registry))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["version"], 1)
            # 审计写 pricing_changes
            changes = pricing.pricing_changes(str(admin), limit=10)
            self.assertEqual(len(changes), 1)
            self.assertEqual(changes[0]["category"], "price")
            self.assertEqual(changes[0]["result"], "applied")
            self.assertEqual(changes[0]["source"], "pricing_changes")
            self.assertEqual(changes[0]["ops"][0]["op"], "price.publish")

            # v2 自动关闭 v1
            op2 = self._op(input_price_micros=400000, effective_from="2027-01-01T00:00:00+08:00")
            doc2 = {"change_id": "c_price_2", "actor": "admin", "source_ip": "127.0.0.1", "reason": "调价", "ops": [op2]}
            code, report, detail = pricing.apply_price_change(doc2, str(admin), str(registry))
            self.assertEqual(code, 0, detail)
            assert report is not None
            self.assertEqual(report["changes"][0]["after"]["version"], 2)
            self.assertEqual(report["changes"][0]["after"]["closed_previous_version"], 1)
            rows = pricing.list_prices(str(admin), str(registry))
            v1 = next(r for r in rows if r["version"] == 1)
            self.assertEqual(v1["effective_to"], "2026-12-31T16:00:00Z")

            # 重叠 / 倒挂 / 范围变更拒绝
            for bad, fragment in [
                (self._op(effective_from="2026-12-01T00:00:00Z"), "不能早于或等于最近版本"),
                (self._op(currency="CNY", effective_from="2028-01-01T00:00:00Z"), "建好后不可修改"),
                (self._op(id="bad-id", input_price_micros=-1), "不能为负数"),
                (self._op(id="bad-currency", currency="EUR"), "币种不支持"),
            ]:
                code, report, _ = pricing.plan_price_change([bad], "c_bad", str(admin), str(registry))
                self.assertEqual(code, 2)
                assert report is not None
                self.assertFalse(report["ok"])
                self.assertTrue(any(fragment in e for e in report["errors"]), report["errors"])

            # 未知价格操作按文档拒绝
            code, report, detail = pricing.plan_price_change(
                [{"op": "price.delete", "id": "ds-flash"}], "c_del", str(admin), str(registry)
            )
            self.assertEqual(code, 2)
            self.assertIsNone(report)
            self.assertIn("未知操作", detail or "")
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
