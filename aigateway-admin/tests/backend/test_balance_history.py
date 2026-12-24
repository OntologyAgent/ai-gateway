"""WP03：管理库 v13 余额快照存储、保留清理与历史趋势聚合测试（标准库 unittest）。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from server.auth import store as auth_store_module
from server.auth.store import AuthStore, SCHEMA_VERSION, SchemaError
from server.core import v13_schema
from server.system import balance_history
from server.system.balance_history import (
    BalanceHistoryNotReady,
    BalanceHistoryValidationError,
    build_trend,
    query_history,
    record_snapshot,
)

SNAPSHOT_COLUMNS = [
    "id", "provider_id", "preset_id", "adapter", "status", "fetched_at",
    "recorded_at", "cached", "error_code", "payload_json",
]


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ok_response(fetched_at: str = "2026-12-23T02:30:00Z", *, cached: bool = False) -> dict:
    return {
        "provider_id": "p1",
        "preset_id": "deepseek",
        "ok": True,
        "status": "ok",
        "adapter": "deepseek_balance",
        "parser_version": 1,
        "experimental": False,
        "fetched_at": fetched_at,
        "cached": cached,
        "balance": {
            "items": [
                {
                    "type": "wallet",
                    "currency": "CNY",
                    "remaining": "10.00",
                    "total": "20.00",
                    "used": "10.00",
                    "granted": "0.00",
                    "topped_up": "20.00",
                    "unlimited": False,
                    "available": True,
                    "components": [{"name": "cash", "amount": "10.00", "secret": "x"}],
                    "secret": "must-not-be-stored",
                    "extra": "must-not-be-stored",
                }
            ]
        },
        "quota": {
            "pools": [
                {
                    "id": "tokens_5h",
                    "window": "5h",
                    "unit": "%",
                    "limit": 100,
                    "used": 30,
                    "remaining": 70,
                    "reset_at": "2026-12-23T07:30:00Z",
                    "unlimited": False,
                    "state": "active",
                    "debug": "must-not-be-stored",
                }
            ]
        },
        "reason": None,
        "error": None,
        "upstream_status": 200,
        "upstream_host": "secret.upstream.example",
    }


class BalanceHistoryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db_path = str(self.dir / "admin.db")
        self.store = AuthStore(self.db_path)
        self.store.initialize()
        self.now = _utc(2026, 12, 23, 2, 30, 0)
        self._now_patch = mock.patch.object(balance_history, "_now_utc", return_value=self.now)
        self._now_patch.start()

    def tearDown(self) -> None:
        self._now_patch.stop()
        self.tmp.cleanup()

    def conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def insert_snapshot(
        self,
        conn: sqlite3.Connection,
        *,
        snapshot_id: str,
        provider_id: str,
        fetched_at: str,
        status: str = "ok",
        adapter: str | None = "deepseek_balance",
        error_code: str | None = None,
        payload: object | None = None,
        preset_id: str | None = "deepseek",
        recorded_at: str | None = None,
        cached: int = 0,
    ) -> None:
        if payload is None:
            payload = {
                "balance": {"items": []},
                "quota": {"pools": []},
            }
        payload_json = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        conn.execute(
            "INSERT INTO provider_balance_snapshots"
            "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at, cached, error_code, payload_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                snapshot_id, provider_id, preset_id, adapter, status, fetched_at,
                recorded_at or fetched_at, cached, error_code, payload_json,
            ),
        )


class V13SchemaTests(BalanceHistoryTestCase):
    def test_fresh_admin_db_is_v13_with_snapshot_table(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 15)
        conn = self.conn()
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(provider_balance_snapshots)")]
            self.assertEqual(columns, SNAPSHOT_COLUMNS)
            indexes = {
                row["name"]: row
                for row in conn.execute("PRAGMA index_list(provider_balance_snapshots)")
            }
            self.assertIn("idx_provider_balance_snapshots_fetch", indexes)
            self.assertEqual(indexes["idx_provider_balance_snapshots_fetch"]["unique"], 1)
            self.assertIn("idx_provider_balance_snapshots_time", indexes)
            self.assertIn("provider_balance_snapshots", v13_schema.BALANCE_HISTORY_SCHEMA_SQL)
            self.assertEqual(len(v13_schema.BALANCE_HISTORY_SCHEMA_STATEMENTS), 3)
        finally:
            conn.close()

    def test_v12_database_migrates_to_v13_idempotently(self) -> None:
        conn = self.conn()
        try:
            account_cols_before = [row["name"] for row in conn.execute("PRAGMA table_info(admin_accounts)")]
            conn.execute(
                "INSERT INTO admin_auth_events(ts, event, result) VALUES('2026-01-01T00:00:00Z','login','success')"
            )
            conn.execute("DROP TABLE provider_balance_snapshots")
            conn.execute("PRAGMA user_version=12")
            conn.commit()
        finally:
            conn.close()

        AuthStore(self.db_path).initialize()
        AuthStore(self.db_path).initialize()

        conn = self.conn()
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(provider_balance_snapshots)")]
            self.assertEqual(columns, SNAPSHOT_COLUMNS)
            account_cols_after = [row["name"] for row in conn.execute("PRAGMA table_info(admin_accounts)")]
            self.assertEqual(account_cols_after, account_cols_before)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM admin_auth_events").fetchone()[0], 1)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("admin_sso_transactions", tables)
        finally:
            conn.close()

    def test_migrate_to_v13_function_is_idempotent(self) -> None:
        conn = self.conn()
        try:
            conn.execute("DROP TABLE provider_balance_snapshots")
            conn.execute("PRAGMA user_version=12")
            conn.commit()
            auth_store_module._migrate_to_v13(conn)
            auth_store_module._migrate_to_v13(conn)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 13)
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_balance_snapshots'"
            ).fetchone())
        finally:
            conn.close()

    def test_missing_snapshot_table_is_detected(self) -> None:
        conn = self.conn()
        try:
            conn.execute("DROP TABLE provider_balance_snapshots")
            conn.execute("PRAGMA user_version=13")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(SchemaError):
            AuthStore(self.db_path).initialize()


class RecordSnapshotTests(BalanceHistoryTestCase):
    def rows(self) -> list[sqlite3.Row]:
        conn = self.conn()
        try:
            return conn.execute(
                "SELECT * FROM provider_balance_snapshots ORDER BY fetched_at DESC, id DESC"
            ).fetchall()
        finally:
            conn.close()

    def test_ok_response_stores_whitelisted_payload(self) -> None:
        ok = record_snapshot(
            self.db_path, "p1", "deepseek", "deepseek_balance", _ok_response()
        )
        self.assertTrue(ok)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["id"].startswith("pb_"))
        self.assertEqual(row["provider_id"], "p1")
        self.assertEqual(row["preset_id"], "deepseek")
        self.assertEqual(row["adapter"], "deepseek_balance")
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["fetched_at"], "2026-12-23T02:30:00Z")
        self.assertEqual(row["recorded_at"], "2026-12-23T02:30:00Z")
        self.assertEqual(row["cached"], 0)
        self.assertIsNone(row["error_code"])
        payload = json.loads(row["payload_json"])
        self.assertEqual(
            payload,
            {
                "balance": {
                    "items": [
                        {
                            "type": "wallet",
                            "currency": "CNY",
                            "remaining": "10.00",
                            "total": "20.00",
                            "used": "10.00",
                            "granted": "0.00",
                            "topped_up": "20.00",
                            "unlimited": False,
                            "available": True,
                            "components": [{"name": "cash", "amount": "10.00"}],
                        }
                    ]
                },
                "quota": {
                    "pools": [
                        {
                            "id": "tokens_5h",
                            "window": "5h",
                            "unit": "%",
                            "limit": 100,
                            "used": 30,
                            "remaining": 70,
                            "reset_at": "2026-12-23T07:30:00Z",
                            "unlimited": False,
                            "state": "active",
                        }
                    ]
                },
            },
        )
        raw = row["payload_json"]
        for forbidden in ("secret", "extra", "debug", "upstream_host", "upstream.example"):
            self.assertNotIn(forbidden, raw)

    def test_fetched_at_is_normalized_to_utc(self) -> None:
        response = _ok_response("2026-12-23T10:30:00+08:00")
        self.assertTrue(record_snapshot(self.db_path, "p1", "deepseek", "deepseek_balance", response))
        row = self.rows()[0]
        self.assertEqual(row["fetched_at"], "2026-12-23T02:30:00Z")

    def test_error_response_stores_empty_payload_and_error_code(self) -> None:
        response = {
            "provider_id": "p1",
            "status": "error",
            "cached": False,
            "fetched_at": "2026-12-23T02:30:00Z",
            "adapter": "deepseek_balance",
            "error_code": "balance_timeout",
            "balance": {"items": [{"currency": "CNY", "remaining": "1.00"}]},
            "error": {"raw": "upstream response must not be stored"},
        }
        self.assertTrue(
            record_snapshot(self.db_path, "p1", "deepseek", "deepseek_balance", response)
        )
        row = self.rows()[0]
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["error_code"], "balance_timeout")
        self.assertEqual(json.loads(row["payload_json"]), {})
        self.assertNotIn("upstream", row["payload_json"])

    def test_error_code_falls_back_to_error_field(self) -> None:
        response = {
            "status": "error",
            "cached": False,
            "fetched_at": "2026-12-23T02:30:00Z",
            "error": "balance_http_error",
        }
        self.assertTrue(record_snapshot(self.db_path, "p1", "deepseek", None, response))
        self.assertEqual(self.rows()[0]["error_code"], "balance_http_error")

    def test_unsupported_or_missing_status_is_not_recorded(self) -> None:
        for status in ("unsupported", "", None, "unknown"):
            with self.subTest(status=status):
                response = _ok_response()
                response["status"] = status
                self.assertFalse(
                    record_snapshot(self.db_path, "p1", "deepseek", "deepseek_balance", response)
                )
        self.assertEqual(self.rows(), [])

    def test_cached_response_is_not_recorded(self) -> None:
        for cached in (True, 1, "true"):
            with self.subTest(cached=cached):
                response = _ok_response(cached=cached)  # type: ignore[arg-type]
                self.assertFalse(
                    record_snapshot(self.db_path, "p1", "deepseek", "deepseek_balance", response)
                )
        self.assertEqual(self.rows(), [])

    def test_duplicate_provider_and_fetched_at_is_idempotent(self) -> None:
        response = _ok_response()
        self.assertTrue(record_snapshot(self.db_path, "p1", "deepseek", "deepseek_balance", response))
        changed = _ok_response()
        changed["balance"]["items"][0]["remaining"] = "999.00"
        self.assertTrue(record_snapshot(self.db_path, "p1", "deepseek", "deepseek_balance", changed))
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["payload_json"])["balance"]["items"][0]["remaining"], "10.00")
        # 同 fetched_at 的另一接入方独立成行
        self.assertTrue(record_snapshot(self.db_path, "p2", "deepseek", "deepseek_balance", response))
        self.assertEqual(len(self.rows()), 2)

    def test_invalid_response_or_fetched_at_is_not_recorded(self) -> None:
        self.assertFalse(record_snapshot(self.db_path, "p1", "deepseek", "x", {"status": "ok", "cached": False}))
        self.assertFalse(record_snapshot(self.db_path, "p1", "deepseek", "x", "not-a-dict"))  # type: ignore[arg-type]
        self.assertFalse(record_snapshot("", "p1", "deepseek", "x", _ok_response()))
        self.assertEqual(self.rows(), [])

    def test_missing_table_returns_false_without_raising(self) -> None:
        conn = self.conn()
        try:
            conn.execute("DROP TABLE provider_balance_snapshots")
            conn.commit()
        finally:
            conn.close()
        self.assertFalse(
            record_snapshot(self.db_path, "p1", "deepseek", "deepseek_balance", _ok_response())
        )
        self.assertFalse(
            record_snapshot(str(self.dir / "missing.db"), "p1", "deepseek", "deepseek_balance", _ok_response())
        )

    def test_write_failure_returns_false(self) -> None:
        uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            with self.assertLogs("aigateway.admin", level="WARNING") as logs:
                self.assertFalse(
                    record_snapshot(conn, "p1", "deepseek", "deepseek_balance", _ok_response())
                )
            self.assertTrue(any("provider_balance_snapshot_write_failed" in line for line in logs.output))
        finally:
            conn.close()
        self.assertEqual(self.rows(), [])

    def test_connection_object_is_accepted(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertTrue(
                record_snapshot(conn, "p1", "deepseek", "deepseek_balance", _ok_response())
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM provider_balance_snapshots").fetchone()[0], 1
            )
        finally:
            conn.close()


class RetentionTests(BalanceHistoryTestCase):
    def test_retention_deletes_older_than_90_days_and_keeps_boundary(self) -> None:
        conn = self.conn()
        try:
            self.insert_snapshot(conn, snapshot_id="old-91", provider_id="p1",
                                 fetched_at=_iso(self.now - timedelta(days=90, seconds=1)))
            self.insert_snapshot(conn, snapshot_id="old-other", provider_id="p2",
                                 fetched_at=_iso(self.now - timedelta(days=100)))
            self.insert_snapshot(conn, snapshot_id="edge-90", provider_id="p1",
                                 fetched_at=_iso(self.now - timedelta(days=90)))
            self.insert_snapshot(conn, snapshot_id="recent", provider_id="p1",
                                 fetched_at=_iso(self.now - timedelta(days=1)))
            conn.commit()
        finally:
            conn.close()

        self.assertTrue(
            record_snapshot(self.db_path, "p1", "deepseek", "deepseek_balance", _ok_response(_iso(self.now)))
        )

        conn = self.conn()
        try:
            ids = {row["id"] for row in conn.execute("SELECT id FROM provider_balance_snapshots")}
            fetched = {row["fetched_at"] for row in conn.execute("SELECT fetched_at FROM provider_balance_snapshots")}
            self.assertNotIn("old-91", ids)
            self.assertNotIn("old-other", ids)
            self.assertIn("edge-90", ids)
            self.assertIn("recent", ids)
            self.assertIn(_iso(self.now - timedelta(days=90)), fetched)
        finally:
            conn.close()

    def test_retention_keeps_newest_2000_per_provider(self) -> None:
        base = self.now - timedelta(seconds=3000)
        rows = []
        for i in range(2000):
            fetched = _iso(base + timedelta(seconds=i))
            rows.append(("seed-%04d" % i, "p1", "deepseek", "deepseek_balance", "ok", fetched, fetched, 0, None, "{}"))
        rows.append(("other-1", "p2", "deepseek", "deepseek_balance", "ok", _iso(base), _iso(base), 0, None, "{}"))
        rows.append(("other-2", "p2", "deepseek", "deepseek_balance", "ok", _iso(base + timedelta(seconds=1)),
                     _iso(base + timedelta(seconds=1)), 0, None, "{}"))
        conn = self.conn()
        try:
            conn.executemany(
                "INSERT INTO provider_balance_snapshots"
                "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at, cached, error_code, payload_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        self.assertTrue(
            record_snapshot(self.db_path, "p1", "deepseek", "deepseek_balance", _ok_response(_iso(self.now)))
        )

        conn = self.conn()
        try:
            p1_count = conn.execute(
                "SELECT COUNT(*) FROM provider_balance_snapshots WHERE provider_id='p1'"
            ).fetchone()[0]
            p2_count = conn.execute(
                "SELECT COUNT(*) FROM provider_balance_snapshots WHERE provider_id='p2'"
            ).fetchone()[0]
            self.assertEqual(p1_count, 2000)
            self.assertEqual(p2_count, 2)
            oldest_p1 = conn.execute(
                "SELECT MIN(fetched_at) FROM provider_balance_snapshots WHERE provider_id='p1'"
            ).fetchone()[0]
            self.assertEqual(oldest_p1, _iso(base + timedelta(seconds=1)))
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM provider_balance_snapshots WHERE id='seed-0000'"
            ).fetchone())
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM provider_balance_snapshots WHERE provider_id='p1' AND fetched_at=?",
                (_iso(self.now),),
            ).fetchone())
        finally:
            conn.close()

    def test_exactly_2000_rows_are_not_trimmed(self) -> None:
        base = self.now - timedelta(seconds=3000)
        rows = [
            ("seed-%04d" % i, "p1", "deepseek", "deepseek_balance", "ok",
             _iso(base + timedelta(seconds=i)), _iso(base + timedelta(seconds=i)), 0, None, "{}")
            for i in range(1999)
        ]
        conn = self.conn()
        try:
            conn.executemany(
                "INSERT INTO provider_balance_snapshots"
                "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at, cached, error_code, payload_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        self.assertTrue(
            record_snapshot(self.db_path, "p1", "deepseek", "deepseek_balance", _ok_response(_iso(self.now)))
        )
        conn = self.conn()
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM provider_balance_snapshots WHERE provider_id='p1'").fetchone()[0],
                2000,
            )
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM provider_balance_snapshots WHERE id='seed-0000'"
            ).fetchone())
        finally:
            conn.close()

    def test_cleanup_failure_is_swallowed_after_write(self) -> None:
        with mock.patch.object(
            balance_history, "_cleanup_snapshots", side_effect=sqlite3.OperationalError("cleanup boom")
        ):
            with self.assertLogs("aigateway.admin", level="WARNING") as logs:
                self.assertTrue(
                    record_snapshot(
                        self.db_path, "p1", "deepseek", "deepseek_balance", _ok_response(_iso(self.now))
                    )
                )
        self.assertTrue(any("provider_balance_snapshot_cleanup_failed" in line for line in logs.output))
        conn = self.conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM provider_balance_snapshots").fetchone()[0], 1)
        finally:
            conn.close()


class QueryHistoryTests(BalanceHistoryTestCase):
    def seed(self, conn: sqlite3.Connection, snapshot_id: str, fetched_at: datetime, **kwargs) -> None:
        self.insert_snapshot(
            conn, snapshot_id=snapshot_id, provider_id=kwargs.pop("provider_id", "p1"),
            fetched_at=_iso(fetched_at), **kwargs,
        )

    def test_range_filters_7d_30d_90d(self) -> None:
        times = {
            "1d": self.now - timedelta(days=1),
            "7d": self.now - timedelta(days=7),
            "8d": self.now - timedelta(days=8),
            "30d": self.now - timedelta(days=30),
            "31d": self.now - timedelta(days=31),
            "90d": self.now - timedelta(days=90),
            "91d": self.now - timedelta(days=91),
        }
        conn = self.conn()
        try:
            for name, ts in times.items():
                self.seed(conn, name, ts)
            self.seed(conn, "other-provider", self.now - timedelta(days=1), provider_id="p2")
            conn.commit()
        finally:
            conn.close()

        expected = {
            "7d": {"1d", "7d"},
            "30d": {"1d", "7d", "8d", "30d"},
            "90d": {"1d", "7d", "8d", "30d", "31d", "90d"},
        }
        for range_key, want in expected.items():
            with self.subTest(range_key=range_key):
                result = query_history(self.db_path, "p1", range_key, 200)
                got = {item["fetched_at"] for item in result["snapshots"]}
                self.assertEqual(got, {_iso(times[name]) for name in want})
                self.assertEqual(result["to"], _iso(self.now))
                self.assertEqual(
                    result["from"], _iso(self.now - timedelta(days=balance_history.RANGE_DAYS[range_key]))
                )
                self.assertFalse(result["truncated"])

        defaulted = query_history(self.db_path, "p1")
        self.assertEqual(
            {item["fetched_at"] for item in defaulted["snapshots"]},
            {_iso(times[name]) for name in expected["30d"]},
        )

    def test_order_desc_limit_and_truncated(self) -> None:
        conn = self.conn()
        try:
            for i in range(1, 6):
                self.seed(conn, f"s{i}", self.now - timedelta(days=i))
            conn.commit()
        finally:
            conn.close()

        result = query_history(self.db_path, "p1", "7d", 3)
        self.assertEqual(
            [item["fetched_at"] for item in result["snapshots"]],
            [_iso(self.now - timedelta(days=i)) for i in range(1, 4)],
        )
        self.assertTrue(result["truncated"])

        full = query_history(self.db_path, "p1", "7d", 5)
        self.assertEqual(len(full["snapshots"]), 5)
        self.assertFalse(full["truncated"])

        one = query_history(self.db_path, "p1", "7d", 1)
        self.assertEqual(len(one["snapshots"]), 1)
        self.assertTrue(one["truncated"])

    def test_empty_history_returns_empty_snapshots_and_trend(self) -> None:
        result = query_history(self.db_path, "p1", "7d", 200)
        self.assertEqual(result["snapshots"], [])
        self.assertEqual(result["trend"], {"balance_series": [], "quota_series": []})
        self.assertFalse(result["truncated"])
        self.assertEqual(result["to"], _iso(self.now))
        self.assertEqual(result["from"], _iso(self.now - timedelta(days=7)))

    def test_query_accepts_connection_object(self) -> None:
        conn = self.conn()
        try:
            self.seed(conn, "s1", self.now - timedelta(days=1))
            conn.commit()
            raw_conn = sqlite3.connect(self.db_path)  # 无 Row 工厂也应可用
            try:
                result = query_history(raw_conn, "p1", "7d", 10)
            finally:
                raw_conn.close()
            self.assertEqual([item["id"] for item in result["snapshots"]], ["s1"])
        finally:
            conn.close()

    def test_invalid_range_and_limit_raise_validation_error(self) -> None:
        for bad_range in ("1d", "7D", "", "all", 7, ["7d"]):
            with self.subTest(range_key=bad_range):
                with self.assertRaises(BalanceHistoryValidationError):
                    query_history(self.db_path, "p1", bad_range, 10)  # type: ignore[arg-type]
                self.assertIsInstance(
                    BalanceHistoryValidationError("x"), ValueError
                )
        for bad_limit in (0, -1, 501, 1000, "10", True, 1.5, 200.0):
            with self.subTest(limit=bad_limit):
                with self.assertRaises(BalanceHistoryValidationError):
                    query_history(self.db_path, "p1", "7d", bad_limit)  # type: ignore[arg-type]
        # 合法边界
        query_history(self.db_path, "p1", "90d", 1)
        query_history(self.db_path, "p1", "7d", 500)

    def test_missing_table_raises_not_ready(self) -> None:
        conn = self.conn()
        try:
            conn.execute("DROP TABLE provider_balance_snapshots")
            conn.execute("PRAGMA user_version=12")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(BalanceHistoryNotReady):
            query_history(self.db_path, "p1", "30d", 200)
        with self.assertRaises(BalanceHistoryNotReady):
            query_history(str(self.dir / "missing.db"), "p1", "30d", 200)

    def test_snapshot_shape_for_ok_and_error(self) -> None:
        payload = {
            "balance": {"items": [{"type": "wallet", "currency": "CNY", "remaining": "1.00", "total": "2.00"}]},
            "quota": {"pools": [{"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100,
                                 "used": 20, "remaining": 80}]},
            "secret": "drop-me",
        }
        conn = self.conn()
        try:
            self.seed(conn, "ok1", self.now - timedelta(hours=2), payload=payload)
            self.seed(conn, "err1", self.now - timedelta(hours=1), status="error",
                      error_code="balance_timeout", payload={})
            conn.commit()
        finally:
            conn.close()
        result = query_history(self.db_path, "p1", "7d", 200)
        self.assertEqual([item["id"] for item in result["snapshots"]], ["err1", "ok1"])
        err, ok = result["snapshots"]
        self.assertEqual(err["status"], "error")
        self.assertEqual(err["error_code"], "balance_timeout")
        self.assertEqual(err["balance"], {"items": []})
        self.assertEqual(err["quota"], {"pools": []})
        self.assertEqual(ok["status"], "ok")
        self.assertIsNone(ok["error_code"])
        self.assertEqual(ok["adapter"], "deepseek_balance")
        self.assertEqual(ok["balance"]["items"][0]["remaining"], "1.00")
        self.assertEqual(ok["quota"]["pools"][0]["id"], "tokens_5h")

    def test_malformed_payload_json_is_skipped_and_logged(self) -> None:
        conn = self.conn()
        try:
            self.seed(conn, "bad-json", self.now - timedelta(hours=3), payload="{not-json")
            self.seed(conn, "bad-shape", self.now - timedelta(hours=2), payload="[]")
            self.seed(conn, "good", self.now - timedelta(hours=1), payload={
                "balance": {"items": [{"type": "wallet", "currency": "CNY", "remaining": "3.00", "total": "5.00"}]},
                "quota": {"pools": []},
            })
            conn.commit()
        finally:
            conn.close()
        with self.assertLogs("aigateway.admin", level="WARNING") as logs:
            result = query_history(self.db_path, "p1", "7d", 200)
        self.assertEqual([item["id"] for item in result["snapshots"]], ["good"])
        self.assertEqual(len(result["trend"]["balance_series"]), 1)
        self.assertTrue(any("balance_history_payload_invalid" in line for line in logs.output))

    def test_trend_balance_grouped_by_currency_and_type_ascending(self) -> None:
        times = [self.now - timedelta(hours=3), self.now - timedelta(hours=2), self.now - timedelta(hours=1)]
        payloads = [
            {"balance": {"items": [
                {"type": "wallet", "currency": "CNY", "remaining": "10.00", "total": "20.00"},
                {"type": "credits", "currency": "USD", "remaining": "5.00", "total": "5.00"},
                {"type": "credits", "currency": "CNY", "remaining": "1.00", "total": "3.00"},
            ]}, "quota": {"pools": []}},
            {"balance": {"items": [
                {"type": "wallet", "currency": "CNY", "remaining": "8.00", "total": "20.00"},
                {"type": "credits", "currency": "USD", "remaining": "4.00", "total": "5.00"},
            ]}, "quota": {"pools": []}},
            {"balance": {"items": [
                {"type": "wallet", "currency": "CNY", "remaining": "6.00", "total": "20.00"},
            ]}, "quota": {"pools": []}},
        ]
        conn = self.conn()
        try:
            for i, (ts, payload) in enumerate(zip(times, payloads)):
                self.seed(conn, f"s{i}", ts, payload=payload)
            conn.commit()
        finally:
            conn.close()
        result = query_history(self.db_path, "p1", "7d", 200)
        series = result["trend"]["balance_series"]
        self.assertEqual(
            [(item["currency"], item["type"]) for item in series],
            [("CNY", "credits"), ("CNY", "wallet"), ("USD", "credits")],
        )
        cny_wallet = series[1]
        self.assertEqual(
            cny_wallet["points"],
            [
                {"fetched_at": _iso(times[0]), "remaining": "10.00", "total": "20.00"},
                {"fetched_at": _iso(times[1]), "remaining": "8.00", "total": "20.00"},
                {"fetched_at": _iso(times[2]), "remaining": "6.00", "total": "20.00"},
            ],
        )

    def test_trend_quota_grouped_by_pool_id_ascending(self) -> None:
        t1 = self.now - timedelta(hours=2)
        t2 = self.now - timedelta(hours=1)
        payloads = [
            {"balance": {"items": []}, "quota": {"pools": [
                {"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 30, "remaining": 70},
            ]}},
            {"balance": {"items": []}, "quota": {"pools": [
                {"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100, "used": 50, "remaining": 50},
                {"id": "tokens_week", "window": "week", "unit": "%", "limit": 100, "used": 10, "remaining": 90},
            ]}},
        ]
        conn = self.conn()
        try:
            self.seed(conn, "s1", t1, payload=payloads[0])
            self.seed(conn, "s2", t2, payload=payloads[1])
            conn.commit()
        finally:
            conn.close()
        result = query_history(self.db_path, "p1", "7d", 200)
        series = result["trend"]["quota_series"]
        self.assertEqual([item["pool_id"] for item in series], ["tokens_5h", "tokens_week"])
        five = series[0]
        self.assertEqual((five["window"], five["unit"]), ("5h", "%"))
        self.assertEqual(
            five["points"],
            [
                {"fetched_at": _iso(t1), "used": 30, "remaining": 70, "limit": 100},
                {"fetched_at": _iso(t2), "used": 50, "remaining": 50, "limit": 100},
            ],
        )
        week = series[1]
        self.assertEqual((week["window"], week["unit"]), ("week", "%"))
        self.assertEqual(
            week["points"],
            [{"fetched_at": _iso(t2), "used": 10, "remaining": 90, "limit": 100}],
        )

    def test_error_snapshots_are_excluded_from_trend(self) -> None:
        t_ok = self.now - timedelta(hours=2)
        t_err = self.now - timedelta(hours=1)
        conn = self.conn()
        try:
            self.seed(conn, "ok", t_ok, payload={
                "balance": {"items": [{"type": "wallet", "currency": "CNY", "remaining": "2.00", "total": "4.00"}]},
                "quota": {"pools": [{"id": "tokens_5h", "window": "5h", "unit": "%",
                                     "limit": 100, "used": 10, "remaining": 90}]},
            })
            self.seed(conn, "err", t_err, status="error", error_code="balance_timeout", payload={})
            conn.commit()
        finally:
            conn.close()
        result = query_history(self.db_path, "p1", "7d", 200)
        self.assertEqual(len(result["snapshots"]), 2)
        self.assertEqual(
            [point["fetched_at"] for point in result["trend"]["balance_series"][0]["points"]],
            [_iso(t_ok)],
        )
        self.assertEqual(
            [point["fetched_at"] for point in result["trend"]["quota_series"][0]["points"]],
            [_iso(t_ok)],
        )

    def test_only_error_snapshots_give_empty_trend(self) -> None:
        conn = self.conn()
        try:
            self.seed(conn, "err", self.now - timedelta(hours=1), status="error",
                      error_code="balance_timeout", payload={})
            conn.commit()
        finally:
            conn.close()
        result = query_history(self.db_path, "p1", "7d", 200)
        self.assertEqual(len(result["snapshots"]), 1)
        self.assertEqual(result["trend"], {"balance_series": [], "quota_series": []})


class BuildTrendUnitTests(unittest.TestCase):
    def test_build_trend_empty_and_failed(self) -> None:
        self.assertEqual(build_trend([]), {"balance_series": [], "quota_series": []})
        failed = [{
            "id": "err", "status": "error", "fetched_at": "2026-12-23T01:00:00Z",
            "balance": {"items": [{"type": "wallet", "currency": "CNY", "remaining": "1", "total": "2"}]},
            "quota": {"pools": [{"id": "p", "window": "5h", "unit": "%", "used": 1, "remaining": 99, "limit": 100}]},
        }]
        self.assertEqual(build_trend(failed), {"balance_series": [], "quota_series": []})

    def test_build_trend_ignores_malformed_items(self) -> None:
        snapshots = [{
            "id": "s1", "status": "ok", "fetched_at": "2026-12-23T01:00:00Z",
            "balance": {"items": [
                {"type": "wallet", "currency": "CNY", "remaining": "1", "total": "2"},
                {"type": "wallet"},
                "bad",
            ]},
            "quota": {"pools": [
                {"id": "p1", "window": "5h", "unit": "%", "used": 1, "remaining": 99, "limit": 100},
                {"window": "week"},
                "bad",
            ]},
        }]
        trend = build_trend(snapshots)
        self.assertEqual(len(trend["balance_series"]), 1)
        self.assertEqual(len(trend["quota_series"]), 1)


if __name__ == "__main__":
    unittest.main()
