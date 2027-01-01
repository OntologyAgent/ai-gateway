"""WP04：管理面上游余额 / 额度接口（单查、批量、历史、最新摘要）与权限测试。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import httpx

from server import main
from server.auth.store import AuthStore
from server.system import balance_history, provider_balance
from server.system.provider_balance import (
    history,
    latest_balances,
    query_balances,
    query_provider_balance,
)

PRESETS = [
    {
        "preset_id": "deepseek",
        "name": "DeepSeek",
        "balance": {
            "status": "supported",
            "adapter": "deepseek_balance",
            "parser_version": 1,
            "experimental": False,
        },
    },
    {
        "preset_id": "exp",
        "name": "Experimental",
        "balance": {
            "status": "supported",
            "adapter": "exp_quota",
            "parser_version": 1,
            "experimental": True,
        },
    },
    {
        "preset_id": "openai",
        "name": "OpenAI",
        "balance": {"status": "unsupported", "reason": "requires_admin_key"},
    },
    {"preset_id": "nobalance", "name": "No Balance"},
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _registry(path: Path, rows: list[tuple[str, str, int, str | None]], *, with_type: bool = True) -> None:
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE IF EXISTS providers")
    if with_type:
        conn.execute(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
            " credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1, type TEXT)"
        )
    else:
        conn.execute(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
            " credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1)"
        )
    for provider_id, name, enabled, ptype in rows:
        if with_type:
            conn.execute(
                "INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES (?,?,?,?,?)",
                (provider_id, name, "REF", enabled, ptype),
            )
        else:
            conn.execute(
                "INSERT INTO providers (id, name, credential_ref, enabled) VALUES (?,?,?,?)",
                (provider_id, name, "REF", enabled),
            )
    conn.commit()
    conn.close()


def _admin_db(path: Path) -> None:
    AuthStore(str(path)).initialize()


def _insert_snapshot(
    db_path: str,
    *,
    snapshot_id: str,
    provider_id: str,
    fetched_at: str,
    status: str = "ok",
    adapter: str | None = "deepseek_balance",
    error_code: str | None = None,
    payload: object | None = None,
    preset_id: str | None = "deepseek",
) -> None:
    if payload is None:
        payload = {"balance": {"items": []}, "quota": {"pools": []}}
    payload_json = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO provider_balance_snapshots"
            "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at, cached, error_code, payload_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                snapshot_id, provider_id, preset_id, adapter, status, fetched_at,
                fetched_at, 0, error_code, payload_json,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _snapshot_rows(db_path: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM provider_balance_snapshots ORDER BY fetched_at, id")]
    finally:
        conn.close()


def _ok_envelope(
    provider_id: str = "deepseek",
    *,
    preset_id: str | None = "deepseek",
    fetched_at: str | None = None,
    cached: bool = False,
    **extra,
) -> dict:
    fetched_at = fetched_at or _iso(_now())
    envelope = {
        "provider_id": provider_id,
        "preset_id": preset_id,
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
                    "remaining": "12.34",
                    "total": "20.00",
                    "unlimited": False,
                    "available": True,
                }
            ]
        },
        "quota": {"pools": []},
        "reason": None,
        "error": None,
        "upstream_status": None,
    }
    envelope.update(extra)
    return envelope


class ProviderBalanceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.registry_db = str(self.dir / "registry.db")
        self.admin_db = str(self.dir / "admin.db")
        _registry(
            self.registry_db,
            [
                ("deepseek", "DeepSeek 主号", 1, "deepseek"),
                ("exp", "实验模板接入方", 1, "exp"),
                ("openai", "OpenAI", 1, "openai"),
                ("nobalance", "无余额模板", 1, "nobalance"),
                ("ghost", "未知模板", 1, "ghost"),
                ("empty-type", "空模板", 1, None),
                ("disabled", "停用接入方", 0, "deepseek"),
            ],
        )
        _admin_db(Path(self.admin_db))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _single(self, provider_id: str = "deepseek", *, refresh: bool = False, **kwargs):
        params = dict(
            registry_db=self.registry_db,
            admin_db=self.admin_db,
            gateway_base_url="http://127.0.0.1:9",
            admin_token="gw-token",
        )
        params.update(kwargs)
        return query_provider_balance(provider_id, refresh=refresh, **params)


class SingleQueryTests(ProviderBalanceTestCase):
    def test_invalid_id_and_registry_errors(self):
        with mock.patch.object(provider_balance, "_gateway_call") as gateway:
            for bad in ("BAD ID", "", "a" * 65, "UPPER"):
                status, body = self._single(bad)
                self.assertEqual(status, 422, bad)
                self.assertEqual(body["error"], "invalid_provider_id")
            status, body = query_provider_balance("deepseek", registry_db=None, admin_db=self.admin_db)
            self.assertEqual((status, body["error"]), (503, "registry_not_configured"))
            broken = self.dir / "broken.db"
            broken.write_text("not a sqlite database", encoding="utf-8")
            status, body = query_provider_balance("deepseek", registry_db=str(broken), admin_db=self.admin_db)
            self.assertEqual((status, body["error"]), (503, "registry_unreadable"))
            status, body = self._single("absent")
            self.assertEqual((status, body["error"]), (404, "provider_not_found"))
            gateway.assert_not_called()

    def test_capability_branches_do_not_call_gateway(self):
        cases = [
            ("ghost", "unknown_preset"),
            ("empty-type", "unknown_preset"),
            ("nobalance", "no_adapter"),
            ("openai", "requires_admin_key"),
        ]
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            for provider_id, reason in cases:
                status, body = self._single(provider_id)
                self.assertEqual(status, 200, provider_id)
                self.assertTrue(body["ok"])
                self.assertEqual(body["status"], "unsupported")
                self.assertEqual(body["reason"], reason)
                self.assertFalse(body["history_recorded"])
                self.assertEqual(body["balance"], {"items": []})
                self.assertEqual(body["quota"], {"pools": []})
                self.assertIsNone(body["fetched_at"])
                self.assertIn("provider_name", body)
                self.assertIn("enabled", body)
            gateway.assert_not_called()
        self.assertEqual(_snapshot_rows(self.admin_db), [])

    def test_presets_unavailable_degrades(self):
        with mock.patch.object(provider_balance, "load_gateway_presets", side_effect=RuntimeError("down")), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            status, body = self._single("deepseek")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "unsupported")
        self.assertEqual(body["reason"], "presets_unavailable")
        gateway.assert_not_called()

    def test_old_gateway_404_and_gateway_errors(self):
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
            for old_body in ({"error": "gateway_endpoint_missing"}, {}):
                with mock.patch.object(
                    provider_balance, "_gateway_call", return_value=(old_body, 404)
                ):
                    status, body = self._single()
                self.assertEqual(status, 200)
                self.assertEqual(body["status"], "unsupported")
                self.assertEqual(body["reason"], "gateway_endpoint_missing")
                self.assertFalse(body["history_recorded"])
            self.assertEqual(_snapshot_rows(self.admin_db), [])

            with mock.patch.object(
                provider_balance, "_gateway_call", return_value=({"error": "provider_not_found"}, 404)
            ):
                status, body = self._single()
            self.assertEqual(status, 404)
            self.assertEqual(body["error"], "provider_not_found")
            self.assertFalse(body["history_recorded"])
            self.assertEqual(_snapshot_rows(self.admin_db), [])

            cases = [
                ({"error": "credential_unavailable"}, 409, 409, None),
                ({"error": "balance_http_error", "status": 401}, 502, 502, 401),
                ({"error": "balance_timeout"}, 504, 504, None),
            ]
            for index, (gateway_body, gateway_status, expected_status, upstream_status) in enumerate(cases):
                with mock.patch.object(
                    provider_balance, "_gateway_call", return_value=(gateway_body, gateway_status)
                ), mock.patch.object(
                    provider_balance, "_now_iso", return_value=f"2026-12-23T02:4{index}:00Z"
                ):
                    status, body = self._single()
                self.assertEqual(status, expected_status, gateway_body)
                self.assertEqual(body["error"], gateway_body["error"])
                self.assertFalse(body["ok"])
                if upstream_status is not None:
                    self.assertEqual(body["status"], upstream_status)
                self.assertTrue(body["history_recorded"])
            rows = _snapshot_rows(self.admin_db)
            self.assertEqual([row["status"] for row in rows], ["error", "error", "error"])
            self.assertEqual([row["error_code"] for row in rows],
                             ["credential_unavailable", "balance_http_error", "balance_timeout"])

    def test_missing_admin_token_503(self):
        with mock.patch.object(provider_balance, "load_gateway_presets") as presets, \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            status, body = self._single(admin_token="")
        self.assertEqual(status, 503)
        self.assertEqual(body["error"], "admin_token_not_configured")
        self.assertFalse(body["history_recorded"])
        presets.assert_not_called()
        gateway.assert_not_called()
        self.assertEqual(_snapshot_rows(self.admin_db), [])

    def test_success_envelope_snapshot_and_redaction(self):
        envelope = _ok_envelope(
            "deepseek",
            fetched_at="2026-12-23T02:30:00Z",
            upstream_url="https://secret.upstream.example/v1",
            api_key="sk-leak-me",
            balance={
                "items": [
                    {
                        "type": "wallet",
                        "currency": "CNY",
                        "remaining": "12.34",
                        "total": "20.00",
                        "secret": "sk-item-secret",
                        "components": [{"name": "cash", "amount": "12.34", "secret": "x"}],
                    }
                ]
            },
            quota={
                "pools": [
                    {
                        "id": "tokens_5h",
                        "window": "5h",
                        "unit": "%",
                        "limit": 100,
                        "used": 30,
                        "remaining": 70,
                        "upstream_error_body": "raw body",
                    }
                ]
            },
        )
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(envelope, None)):
            status, body = self._single()
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["provider_id"], "deepseek")
        self.assertEqual(body["provider_name"], "DeepSeek 主号")
        self.assertTrue(body["enabled"])
        self.assertTrue(body["history_recorded"])
        self.assertEqual(body["balance"]["items"][0]["remaining"], "12.34")
        self.assertEqual(body["balance"]["items"][0]["components"], [{"name": "cash", "amount": "12.34"}])
        self.assertEqual(body["quota"]["pools"][0]["id"], "tokens_5h")
        serialized = json.dumps(body, ensure_ascii=False)
        for forbidden in ("secret.upstream.example", "sk-leak-me", "sk-item-secret", "upstream_url", "raw body"):
            self.assertNotIn(forbidden, serialized)
        rows = _snapshot_rows(self.admin_db)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["cached"], 0)
        self.assertEqual(row["preset_id"], "deepseek")
        self.assertEqual(row["adapter"], "deepseek_balance")
        self.assertEqual(row["fetched_at"], "2026-12-23T02:30:00Z")
        self.assertNotIn("sk-item-secret", row["payload_json"])
        self.assertNotIn("secret.upstream.example", row["payload_json"])

    def test_cached_response_not_recorded(self):
        envelope = _ok_envelope("deepseek", cached=True)
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(envelope, None)):
            status, body = self._single()
        self.assertEqual(status, 200)
        self.assertTrue(body["cached"])
        self.assertFalse(body["history_recorded"])
        self.assertEqual(_snapshot_rows(self.admin_db), [])

    def test_gateway_transport_refresh_and_invalid_json(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            payload = json.loads(request.content.decode("utf-8"))
            self.assertEqual(payload, {"refresh": True})
            return httpx.Response(200, json=_ok_envelope("deepseek"))

        client = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
                status, body = self._single(refresh=True, client=client)
        finally:
            client.close()
        self.assertEqual(status, 200)
        self.assertTrue(body["history_recorded"])
        self.assertEqual(seen[0].headers["authorization"], "Bearer gw-token")
        self.assertTrue(str(seen[0].url).endswith("/admin/providers/deepseek/balance"))
        self.assertEqual(seen[0].method, "POST")

        def refusing(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        failing = httpx.Client(transport=httpx.MockTransport(refusing))
        try:
            with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
                status, body = self._single(client=failing)
        finally:
            failing.close()
        self.assertEqual((status, body["error"]), (502, "gateway_unreachable"))
        self.assertFalse(body["history_recorded"])

        bad_json = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text="oops")))
        try:
            with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
                status, body = self._single(client=bad_json)
        finally:
            bad_json.close()
        self.assertEqual((status, body["error"]), (502, "gateway_invalid_json"))
        self.assertFalse(body["history_recorded"])

        unauthorized = httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(401, json={"error": "unauthorized"})
        ))
        try:
            with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
                status, body = self._single(client=unauthorized)
        finally:
            unauthorized.close()
        self.assertEqual((status, body["error"]), (503, "gateway_auth_failed"))
        self.assertFalse(body["history_recorded"])

        gateway_500 = httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(500, json={"detail": "boom"})
        ))
        try:
            with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
                status, body = self._single(client=gateway_500)
        finally:
            gateway_500.close()
        self.assertEqual((status, body["error"]), (500, "gateway_http_error"))
        self.assertFalse(body["history_recorded"])

        plain_404 = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404, text="Not Found")))
        try:
            with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
                status, body = self._single(client=plain_404)
        finally:
            plain_404.close()
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "unsupported")
        self.assertEqual(body["reason"], "gateway_endpoint_missing")
        self.assertFalse(body["history_recorded"])
        rows = _snapshot_rows(self.admin_db)
        self.assertEqual([row["status"] for row in rows], ["ok"])

    def test_write_failure_does_not_break_response(self):
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(_ok_envelope(), None)), \
                mock.patch.object(balance_history, "record_snapshot", side_effect=RuntimeError("disk")):
            status, body = self._single()
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(body["history_recorded"])

    def test_error_envelope_on_200_and_direct_gateway_call(self):
        body, status = provider_balance._gateway_call(
            "deepseek", gateway_base_url="http://127.0.0.1:9", admin_token=""
        )
        self.assertEqual((status, body["error"]), (503, "admin_token_not_configured"))

        envelope = _ok_envelope("deepseek")
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers["authorization"], "Bearer token")
            return httpx.Response(200, json=envelope)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            body, status = provider_balance._gateway_call(
                "deepseek", gateway_base_url="http://127.0.0.1:9", admin_token="token", client=client
            )
        finally:
            client.close()
        self.assertIsNone(status)
        self.assertEqual(body["status"], "ok")

        error_body = {
            "status": "error",
            "error": "balance_http_error",
            "upstream_status": 401,
            "fetched_at": "2026-12-23T02:31:00Z",
        }
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(error_body, None)):
            status, body = self._single()
        self.assertEqual(status, 502)
        self.assertEqual(body["error"], "balance_http_error")
        self.assertEqual(body["status"], 401)
        rows = _snapshot_rows(self.admin_db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "error")
        self.assertEqual(rows[0]["error_code"], "balance_http_error")


class BatchQueryTests(ProviderBalanceTestCase):
    def setUp(self) -> None:
        super().setUp()
        _registry(
            self.registry_db,
            [
                ("a-ok", "A", 1, "deepseek"),
                ("b-openai", "B", 1, "openai"),
                ("c-exp", "C", 1, "exp"),
                ("d-nobalance", "D", 1, "nobalance"),
                ("e-ok", "E", 1, "deepseek"),
            ],
        )
        _admin_db(Path(self.admin_db))

    def _batch(self, provider_ids=None, refresh=False, **kwargs):
        params = dict(
            registry_db=self.registry_db,
            admin_db=self.admin_db,
            gateway_base_url="http://127.0.0.1:9",
            admin_token="gw-token",
        )
        params.update(kwargs)
        return query_balances(provider_ids, refresh, **params)

    def _ok_for(self, provider_id: str, **kwargs) -> tuple[dict, None]:
        return _ok_envelope(provider_id, preset_id="deepseek" if provider_id != "c-exp" else "exp"), None

    def test_all_specified_dedupe_and_missing(self):
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", side_effect=self._ok_for) as gateway:
            status, body = self._batch()
            self.assertEqual(status, 200)
            self.assertTrue(body["ok"])
            self.assertIn("queried_at", body)
            ids = [item["provider_id"] for item in body["results"]]
            self.assertEqual(ids, ["a-ok", "b-openai", "c-exp", "d-nobalance", "e-ok"])
            self.assertEqual(body["summary"], {"total": 5, "ok": 3, "unsupported": 2, "error": 0})
            self.assertEqual({call.args[0] for call in gateway.call_args_list}, {"a-ok", "c-exp", "e-ok"})
            by_id = {item["provider_id"]: item for item in body["results"]}
            self.assertEqual(by_id["b-openai"]["reason"], "requires_admin_key")
            self.assertEqual(by_id["d-nobalance"]["reason"], "no_adapter")
            self.assertTrue(by_id["a-ok"]["history_recorded"])
            self.assertFalse(by_id["b-openai"]["history_recorded"])
            rows = _snapshot_rows(self.admin_db)
            self.assertEqual(sorted(row["provider_id"] for row in rows), ["a-ok", "c-exp", "e-ok"])

            gateway.reset_mock()
            status, body = self._batch(["e-ok", "missing", "a-ok", "e-ok"])
        self.assertEqual(status, 200)
        self.assertEqual([item["provider_id"] for item in body["results"]], ["e-ok", "missing", "a-ok"])
        self.assertEqual(body["summary"], {"total": 3, "ok": 2, "unsupported": 0, "error": 1})
        missing = body["results"][1]
        self.assertEqual(missing["status"], "error")
        self.assertEqual(missing["error"], "provider_not_found")
        self.assertEqual([call.args[0] for call in gateway.call_args_list], ["e-ok", "a-ok"])

    def test_validation(self):
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS):
            for bad in ([], "deepseek", {"a": 1}, ["BAD ID"], [1], "x" * 101, ["a"] * 101):
                status, body = self._batch(bad)
                self.assertEqual(status, 422, bad)
                self.assertEqual(body["error"], "invalid_provider_ids")
            status, body = self._batch(None, registry_db=None)
            self.assertEqual((status, body["error"]), (503, "registry_not_configured"))

            rows = [(f"p{i:03d}", f"P{i}", 1, "deepseek") for i in range(101)]
            _registry(self.registry_db, rows)
            with mock.patch.object(provider_balance, "_gateway_call") as gateway:
                status, body = self._batch(None)
            self.assertEqual((status, body["error"]), (422, "invalid_provider_ids"))
            gateway.assert_not_called()

    def test_missing_admin_token_503_for_batch(self):
        with mock.patch.object(provider_balance, "load_gateway_presets") as presets, \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            status, body = self._batch(["a-ok"], admin_token="")
        self.assertEqual((status, body["error"]), (503, "admin_token_not_configured"))
        self.assertEqual(_snapshot_rows(self.admin_db), [])
        presets.assert_not_called()
        gateway.assert_not_called()

    def test_unsupported_only_zero_gateway_and_presets_failure(self):
        _registry(self.registry_db, [("b", "B", 1, "openai"), ("d", "D", 1, "nobalance")])
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            status, body = self._batch()
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"], {"total": 2, "ok": 0, "unsupported": 2, "error": 0})
        gateway.assert_not_called()

        with mock.patch.object(provider_balance, "load_gateway_presets", side_effect=RuntimeError("down")), \
                mock.patch.object(provider_balance, "_gateway_call") as gateway:
            status, body = self._batch()
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"]["unsupported"], 2)
        self.assertTrue(all(item["reason"] == "presets_unavailable" for item in body["results"]))
        gateway.assert_not_called()

    def test_partial_failure_and_snapshots(self):
        def gateway_side_effect(provider_id: str, **kwargs):
            if provider_id == "a-ok":
                return _ok_envelope("a-ok"), None
            if provider_id == "c-exp":
                return {"error": "balance_http_error", "status": 500}, 502
            return _ok_envelope(provider_id, preset_id="deepseek"), None

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", side_effect=gateway_side_effect):
            status, body = self._batch(["a-ok", "c-exp", "b-openai"])
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"], {"total": 3, "ok": 1, "unsupported": 1, "error": 1})
        by_id = {item["provider_id"]: item for item in body["results"]}
        self.assertEqual(by_id["c-exp"]["status"], "error")
        self.assertEqual(by_id["c-exp"]["error"], "balance_http_error")
        self.assertEqual(by_id["c-exp"]["upstream_status"], 500)
        self.assertTrue(by_id["c-exp"]["history_recorded"])
        rows = _snapshot_rows(self.admin_db)
        statuses = sorted((row["provider_id"], row["status"], row["error_code"]) for row in rows)
        self.assertEqual(statuses, [
            ("a-ok", "ok", None),
            ("c-exp", "error", "balance_http_error"),
        ])

    def test_concurrency_bound(self):
        rows = [(f"p{i}", f"P{i}", 1, "deepseek") for i in range(9)]
        _registry(self.registry_db, rows)
        lock = threading.Lock()
        active = 0
        max_active = 0

        def slow_gateway(provider_id: str, **kwargs):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.06)
            with lock:
                active -= 1
            return _ok_envelope(provider_id), None

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", side_effect=slow_gateway):
            status, body = self._batch(admin_db=None)
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"], {"total": 9, "ok": 9, "unsupported": 0, "error": 0})
        self.assertLessEqual(max_active, 4)
        self.assertGreaterEqual(max_active, 2)

    def test_refresh_passthrough_and_write_failure(self):
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", return_value=(_ok_envelope("a-ok"), None)) as gateway, \
                mock.patch.object(balance_history, "record_snapshot", side_effect=RuntimeError("disk")):
            status, body = self._batch(["a-ok"], refresh=True)
        self.assertEqual(status, 200)
        self.assertTrue(body["results"][0]["ok"])
        self.assertFalse(body["results"][0]["history_recorded"])
        self.assertEqual(gateway.call_args.kwargs["refresh"], True)

    def test_item_exception_isolated(self):
        def boom(provider_id: str, **kwargs):
            if provider_id == "a-ok":
                raise RuntimeError("boom")
            return _ok_envelope(provider_id), None

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", side_effect=boom):
            status, body = self._batch(["a-ok", "e-ok"], admin_db=None)
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"], {"total": 2, "ok": 1, "unsupported": 0, "error": 1})
        self.assertEqual(body["results"][0]["error"], "gateway_unreachable")

    def test_item_timeout(self):
        finished = threading.Event()

        def slow(provider_id: str, **kwargs):
            try:
                time.sleep(0.25)
                return _ok_envelope(provider_id), None
            finally:
                finished.set()

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=PRESETS), \
                mock.patch.object(provider_balance, "_gateway_call", side_effect=slow):
            started = time.monotonic()
            status, body = self._batch(["a-ok"], timeout=0.05)
            elapsed = time.monotonic() - started
            self.assertEqual(status, 200)
            self.assertLess(elapsed, 0.2)
            self.assertEqual(body["summary"], {"total": 1, "ok": 0, "unsupported": 0, "error": 1})
            self.assertEqual(body["results"][0]["status"], "error")
            self.assertEqual(body["results"][0]["error"], "gateway_unreachable")
            # 超时后线程池 shutdown(wait=False) 不会等待已运行的慢 worker；在离开 mock 作用域前
            # 等它收尾，避免遗留线程在后续用例的全局 mock（如 record_snapshot）期间调用被记录的调用。
            self.assertTrue(finished.wait(2), "超时用例的慢 worker 未在 2s 内结束")


class HistoryTests(ProviderBalanceTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.history_provider = "deepseek"

    def _seed(self):
        now = _now()
        payload = {
            "balance": {"items": [
                {"type": "wallet", "currency": "CNY", "remaining": "10.00", "total": "20.00"},
            ]},
            "quota": {"pools": [
                {"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100,
                 "used": 30, "remaining": 70},
            ]},
        }
        _insert_snapshot(self.admin_db, snapshot_id="pb-old", provider_id="deepseek",
                         fetched_at=_iso(now - timedelta(days=40)),
                         payload={"balance": {"items": []}, "quota": {"pools": []}})
        _insert_snapshot(self.admin_db, snapshot_id="pb-2d", provider_id="deepseek",
                         fetched_at=_iso(now - timedelta(days=2)), payload=payload)
        _insert_snapshot(self.admin_db, snapshot_id="pb-1d", provider_id="deepseek",
                         fetched_at=_iso(now - timedelta(days=1)), payload={
                             "balance": {"items": [
                                 {"type": "wallet", "currency": "CNY", "remaining": "8.00", "total": "20.00"},
                             ]},
                             "quota": {"pools": []},
                         })
        _insert_snapshot(self.admin_db, snapshot_id="pb-err", provider_id="deepseek",
                         fetched_at=_iso(now - timedelta(hours=1)), status="error",
                         error_code="balance_timeout", payload={})

    def _history(self, provider_id="deepseek", range_key=None, limit=None):
        return history(
            provider_id, range_key, limit,
            registry_db=self.registry_db, admin_db=self.admin_db,
        )

    def test_ranges_limits_and_trend(self):
        self._seed()
        status, body = self._history(range_key="7d", limit=10)
        self.assertEqual(status, 200)
        self.assertEqual(body["provider_id"], "deepseek")
        self.assertEqual(body["range"], "7d")
        self.assertEqual(body["retention"], {"days": 90, "max_per_provider": 2000})
        self.assertFalse(body["truncated"])
        self.assertIn("sampled_at", body)
        self.assertEqual([item["id"] for item in body["snapshots"]], ["pb-err", "pb-1d", "pb-2d"])
        self.assertEqual(len(body["trend"]["balance_series"]), 1)
        series = body["trend"]["balance_series"][0]
        self.assertEqual((series["currency"], series["type"]), ("CNY", "wallet"))
        self.assertEqual([point["remaining"] for point in series["points"]], ["10.00", "8.00"])
        self.assertEqual(len(body["trend"]["quota_series"]), 1)
        self.assertEqual(body["trend"]["quota_series"][0]["pool_id"], "tokens_5h")

        status, body = self._history(range_key="30d", limit=2)
        self.assertEqual(status, 200)
        self.assertEqual(body["range"], "30d")
        self.assertEqual([item["id"] for item in body["snapshots"]], ["pb-err", "pb-1d"])
        self.assertTrue(body["truncated"])
        self.assertEqual([point["remaining"] for point in body["trend"]["balance_series"][0]["points"]], ["8.00"])

        status, body = self._history(range_key="90d", limit=500)
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in body["snapshots"]], ["pb-err", "pb-1d", "pb-2d", "pb-old"])

        status, body = self._history()
        self.assertEqual(status, 200)
        self.assertEqual(body["range"], "30d")
        self.assertEqual(body["snapshots"][0]["id"], "pb-err")

    def test_empty_history(self):
        status, body = self._history()
        self.assertEqual(status, 200)
        self.assertEqual(body["snapshots"], [])
        self.assertEqual(body["trend"], {"balance_series": [], "quota_series": []})
        self.assertFalse(body["truncated"])

    def test_validation_and_errors(self):
        for bad_range in ("1d", "", "7", "NoneType"):
            status, body = self._history(range_key=bad_range)
            self.assertEqual((status, body["error"]), (422, "invalid_history_query"), bad_range)
        for bad_limit in (0, 501, -1, True, "10"):
            status, body = self._history(limit=bad_limit)
            self.assertEqual((status, body["error"]), (422, "invalid_history_query"), bad_limit)
        status, body = self._history("BAD ID")
        self.assertEqual((status, body["error"]), (422, "invalid_provider_id"))
        status, body = self._history("absent")
        self.assertEqual((status, body["error"]), (404, "provider_not_found"))
        status, body = history("deepseek", "7d", 10, registry_db=None, admin_db=self.admin_db)
        self.assertEqual((status, body["error"]), (503, "registry_not_configured"))

        empty_db = self.dir / "old-admin.db"
        conn = sqlite3.connect(empty_db)
        conn.execute("CREATE TABLE something_else (id TEXT)")
        conn.commit()
        conn.close()
        status, body = history("deepseek", "7d", 10, registry_db=self.registry_db, admin_db=str(empty_db))
        self.assertEqual((status, body["error"]), (503, "balance_history_not_ready"))
        status, body = history("deepseek", "7d", 10, registry_db=self.registry_db, admin_db=None)
        self.assertEqual((status, body["error"]), (503, "balance_history_not_ready"))


class LatestTests(ProviderBalanceTestCase):
    def setUp(self) -> None:
        super().setUp()
        _registry(
            self.registry_db,
            [
                ("deepseek", "DeepSeek 主号", 1, "deepseek"),
                ("openai", "OpenAI", 1, "openai"),
                ("exp", "实验接入方", 1, "exp"),
                ("disabled", "停用接入方", 0, "deepseek"),
                ("nobalance", "无余额", 1, "nobalance"),
            ],
        )
        _admin_db(Path(self.admin_db))

    def _latest(self, provider_ids=None, *, presets=PRESETS, admin_db=None, **kwargs):
        params = dict(
            registry_db=self.registry_db,
            admin_db=self.admin_db if admin_db is None else admin_db,
            gateway_base_url="http://127.0.0.1:9",
            admin_token="gw-token",
        )
        params.update(kwargs)
        if isinstance(presets, Exception):
            patch = mock.patch.object(provider_balance, "load_gateway_presets", side_effect=presets)
        else:
            patch = mock.patch.object(provider_balance, "load_gateway_presets", return_value=presets)
        with patch:
            return latest_balances(provider_ids, **params)

    def test_empty_registry_and_no_snapshots(self):
        status, body = self._latest()
        self.assertEqual(status, 200)
        self.assertEqual([item["provider_id"] for item in body["providers"]],
                         ["deepseek", "disabled", "exp", "nobalance", "openai"])
        for item in body["providers"]:
            self.assertIsNone(item["latest"])
            self.assertIsNone(item["last_success_at"])
        by_id = {item["provider_id"]: item for item in body["providers"]}
        self.assertEqual(by_id["deepseek"]["support"], "supported")
        self.assertEqual(by_id["exp"]["support"], "experimental")
        self.assertEqual(by_id["openai"]["support"], "unsupported")
        self.assertEqual(by_id["openai"]["unsupported_reason"], "requires_admin_key")
        self.assertEqual(by_id["nobalance"]["unsupported_reason"], "no_adapter")
        self.assertFalse(by_id["disabled"]["enabled"])

        _registry(self.registry_db, [])
        status, body = self._latest()
        self.assertEqual(status, 200)
        self.assertEqual(body["providers"], [])

    def test_latest_ok_error_last_success_and_whitelist(self):
        now = _now()
        t1 = _iso(now - timedelta(hours=3))
        t2 = _iso(now - timedelta(hours=2))
        t3 = _iso(now - timedelta(hours=1))
        payload = {
            "balance": {"items": [
                {"type": "wallet", "currency": "CNY", "remaining": "8.00", "total": "20.00",
                 "secret": "sk-payload-secret"},
            ]},
            "quota": {"pools": [
                {"id": "tokens_5h", "window": "5h", "unit": "%", "limit": 100,
                 "used": 30, "remaining": 70, "upstream_host": "evil.example"},
            ]},
            "upstream_url": "https://secret.upstream.example",
        }
        _insert_snapshot(self.admin_db, snapshot_id="pb-ds-1", provider_id="deepseek", fetched_at=t1, payload=payload)
        _insert_snapshot(self.admin_db, snapshot_id="pb-ds-2", provider_id="deepseek", fetched_at=t2, payload=payload)
        _insert_snapshot(self.admin_db, snapshot_id="pb-ds-3", provider_id="deepseek", fetched_at=t3,
                         status="error", error_code="balance_timeout", payload={})
        _insert_snapshot(self.admin_db, snapshot_id="pb-exp-1", provider_id="exp", fetched_at=t1,
                         adapter="exp_quota", preset_id="exp", payload=payload)
        _insert_snapshot(self.admin_db, snapshot_id="pb-dis-1", provider_id="disabled", fetched_at=t1, payload=payload)

        with mock.patch.object(provider_balance, "_gateway_call") as gateway, \
                mock.patch.object(balance_history, "record_snapshot") as record:
            status, body = self._latest()
        self.assertEqual(status, 200)
        gateway.assert_not_called()
        record.assert_not_called()
        by_id = {item["provider_id"]: item for item in body["providers"]}

        ds = by_id["deepseek"]
        self.assertEqual(ds["support"], "supported")
        self.assertEqual(ds["latest"], {
            "status": "error",
            "fetched_at": t3,
            "error_code": "balance_timeout",
            "balance": {"items": []},
            "quota": {"pools": []},
        })
        self.assertEqual(ds["last_success_at"], t2)

        exp = by_id["exp"]
        self.assertEqual(exp["support"], "experimental")
        self.assertEqual(exp["latest"]["status"], "ok")
        self.assertEqual(exp["latest"]["balance"]["items"][0]["remaining"], "8.00")
        self.assertNotIn("components", exp["latest"]["balance"]["items"][0])
        self.assertEqual(exp["latest"]["quota"]["pools"][0]["id"], "tokens_5h")
        self.assertEqual(exp["last_success_at"], t1)

        self.assertFalse(by_id["disabled"]["enabled"])
        self.assertEqual(by_id["disabled"]["latest"]["status"], "ok")
        self.assertIsNone(by_id["openai"]["latest"])
        serialized = json.dumps(body, ensure_ascii=False)
        for forbidden in ("payload_json", "sk-payload-secret", "evil.example", "secret.upstream.example"):
            self.assertNotIn(forbidden, serialized)

    def test_latest_tie_break_and_corrupt_payload(self):
        fetched_at = _iso(_now())
        conn = sqlite3.connect(self.admin_db)
        conn.execute("DROP INDEX IF EXISTS idx_provider_balance_snapshots_fetch")
        conn.commit()
        conn.close()
        _insert_snapshot(self.admin_db, snapshot_id="pb-a", provider_id="deepseek", fetched_at=fetched_at,
                         status="error", error_code="balance_timeout", payload={})
        _insert_snapshot(self.admin_db, snapshot_id="pb-z", provider_id="deepseek", fetched_at=fetched_at,
                         payload={"balance": {"items": [{"type": "wallet", "currency": "CNY", "remaining": "9.99"}]}})
        status, body = self._latest("deepseek")
        self.assertEqual(status, 200)
        latest = body["providers"][0]["latest"]
        self.assertEqual(latest["status"], "ok")
        self.assertEqual(latest["balance"]["items"][0]["remaining"], "9.99")

        _insert_snapshot(self.admin_db, snapshot_id="pb-zz", provider_id="deepseek",
                         fetched_at=_iso(_now() + timedelta(seconds=5)), payload="{not-json")
        status, body = self._latest("deepseek")
        self.assertEqual(status, 200)
        latest = body["providers"][0]["latest"]
        self.assertEqual(latest["status"], "ok")
        self.assertEqual(latest["balance"], {"items": []})
        self.assertEqual(latest["quota"], {"pools": []})

    def test_presets_unavailable_and_old_db(self):
        status, body = self._latest(presets=RuntimeError("gateway down"))
        self.assertEqual(status, 200)
        self.assertTrue(all(item["support"] == "unknown" for item in body["providers"]))
        self.assertTrue(all(item["unsupported_reason"] is None for item in body["providers"]))

        old_db = self.dir / "old.db"
        conn = sqlite3.connect(old_db)
        conn.execute("CREATE TABLE other (id TEXT)")
        conn.commit()
        conn.close()
        status, body = self._latest(admin_db=str(old_db))
        self.assertEqual(status, 200)
        self.assertTrue(all(item["latest"] is None and item["last_success_at"] is None for item in body["providers"]))
        status, body = self._latest(admin_db="")
        self.assertEqual(status, 200)
        self.assertTrue(all(item["latest"] is None for item in body["providers"]))

    def test_provider_ids_validation_and_sort(self):
        status, body = self._latest("openai,deepseek,deepseek")
        self.assertEqual(status, 200)
        self.assertEqual([item["provider_id"] for item in body["providers"]], ["openai", "deepseek"])

        status, body = self._latest(["exp", "deepseek"])
        self.assertEqual(status, 200)
        self.assertEqual([item["provider_id"] for item in body["providers"]], ["exp", "deepseek"])

        status, body = self._latest()
        self.assertEqual(status, 200)
        self.assertEqual([item["provider_id"] for item in body["providers"]], sorted(
            item["provider_id"] for item in body["providers"]
        ))

        for bad in ("", "deepseek,", ",deepseek", "deepseek,,openai", "BAD ID", ",".join(["a"] * 101), 42, {"a": 1}):
            status, body = self._latest(bad)
            self.assertEqual(status, 422, bad)
            self.assertEqual(body["error"], "invalid_provider_ids")

        status, body = latest_balances("deepseek", registry_db=None, admin_db=self.admin_db)
        self.assertEqual((status, body["error"]), (503, "registry_not_configured"))


class RoutePermissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.registry_db = str(self.dir / "registry.db")
        self.admin_db = str(self.dir / "admin.db")
        _registry(
            self.registry_db,
            [
                ("deepseek", "DeepSeek 主号", 1, "deepseek"),
                ("openai", "OpenAI", 1, "openai"),
            ],
        )
        _admin_db(Path(self.admin_db))
        self.ctx = {"account_id": "acc-1", "login_name": "cost", "kind": "internal", "session_id": "s1"}
        self.role = "cost_admin"
        self.gateway_patcher = mock.patch.object(
            provider_balance, "_gateway_call",
            side_effect=lambda provider_id, **kwargs: (_ok_envelope(provider_id), None),
        )
        self.presets_patcher = mock.patch.object(
            provider_balance, "load_gateway_presets", return_value=PRESETS
        )
        self.gateway_mock = self.gateway_patcher.start()
        self.presets_mock = self.presets_patcher.start()
        self.patches = [
            mock.patch.object(main, "REGISTRY_DB", self.registry_db),
            mock.patch.object(main, "ADMIN_DB", self.admin_db),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:9"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", "gw-token"),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: self.role),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.presets_patcher.stop()
        self.gateway_patcher.stop()
        self.tmp.cleanup()

    async def _call(self, method: str, path: str, json_body=None, *, role=None):
        if role is not None:
            old = self.role
            self.role = role
            try:
                return await self.client.request(method, path, json=json_body)
            finally:
                self.role = old
        return await self.client.request(method, path, json=json_body)

    async def test_unauthenticated_401(self):
        with mock.patch.object(main, "_session", return_value=None):
            for method, path, body in (
                ("POST", "/api/providers/deepseek/balance", {}),
                ("POST", "/api/providers/balances/query", {}),
                ("GET", "/api/providers/deepseek/balance/history", None),
                ("GET", "/api/providers/balances/latest", None),
            ):
                response = await self.client.request(method, path, json=body)
                self.assertEqual(response.status_code, 401, path)
                self.assertEqual(response.headers.get("cache-control"), "no-store")

    async def test_allowed_roles_access_four_routes_with_no_store(self):
        for role in ("platform_admin", "ops", "cost_admin", "internal_readonly"):
            self.role = role
            single = await self.client.post("/api/providers/deepseek/balance", json={"refresh": False})
            self.assertEqual(single.status_code, 200, (role, single.text))
            self.assertEqual(single.headers.get("cache-control"), "no-store")
            self.assertEqual(single.json()["provider_name"], "DeepSeek 主号")
            self.assertTrue(single.json()["history_recorded"])

            batch = await self.client.post("/api/providers/balances/query", json={"provider_ids": ["deepseek", "openai"]})
            self.assertEqual(batch.status_code, 200, (role, batch.text))
            self.assertEqual(batch.headers.get("cache-control"), "no-store")
            self.assertEqual(batch.json()["summary"]["total"], 2)

            hist = await self.client.get("/api/providers/deepseek/balance/history?range=7d&limit=10")
            self.assertEqual(hist.status_code, 200, (role, hist.text))
            self.assertEqual(hist.headers.get("cache-control"), "no-store")

            latest = await self.client.get("/api/providers/balances/latest")
            self.assertEqual(latest.status_code, 200, (role, latest.text))
            self.assertEqual(latest.headers.get("cache-control"), "no-store")
            self.assertEqual(latest.json()["providers"][0]["provider_id"], "deepseek")

    async def test_forbidden_roles_403_action_name(self):
        with mock.patch("server.auth.bindings.bound_ok", return_value=False):
            for role in ("internal_member", "org_admin", "org_member", None):
                self.role = role
                for method, path, body in (
                    ("POST", "/api/providers/deepseek/balance", {}),
                    ("POST", "/api/providers/balances/query", {}),
                    ("GET", "/api/providers/deepseek/balance/history", None),
                    ("GET", "/api/providers/balances/latest", None),
                ):
                    response = await self.client.request(method, path, json=body)
                    self.assertEqual(response.status_code, 403, (role, path))
                    self.assertEqual(response.json()["action"], "provider_balance.read")
                    self.assertEqual(response.json()["error"], "forbidden")

    async def test_route_validation_and_errors(self):
        response = await self.client.post("/api/providers/BAD%20ID/balance", json={})
        self.assertEqual((response.status_code, response.json()["error"]), (422, "invalid_provider_id"))
        self.assertEqual(response.headers.get("cache-control"), "no-store")

        raw = await self.client.post(
            "/api/providers/deepseek/balance", content=b"{", headers={"Content-Type": "application/json"}
        )
        self.assertEqual((raw.status_code, raw.json()["error"]), (422, "invalid_request"))
        bad_refresh = await self.client.post("/api/providers/deepseek/balance", json={"refresh": "yes"})
        self.assertEqual((bad_refresh.status_code, bad_refresh.json()["error"]), (422, "invalid_request"))

        for bad_ids in ([], ["BAD"], ["a"] * 101):
            response = await self.client.post("/api/providers/balances/query", json={"provider_ids": bad_ids})
            self.assertEqual((response.status_code, response.json()["error"]), (422, "invalid_provider_ids"))
        explicit_null = await self.client.post(
            "/api/providers/balances/query", json={"provider_ids": None}
        )
        self.assertEqual((explicit_null.status_code, explicit_null.json()["error"]), (422, "invalid_provider_ids"))
        bad_query_body = await self.client.post(
            "/api/providers/balances/query", content=b"[]", headers={"Content-Type": "application/json"}
        )
        self.assertEqual((bad_query_body.status_code, bad_query_body.json()["error"]), (422, "invalid_request"))

        response = await self.client.get("/api/providers/deepseek/balance/history?range=1d")
        self.assertEqual((response.status_code, response.json()["error"]), (422, "invalid_history_query"))
        response = await self.client.get("/api/providers/deepseek/balance/history?limit=999")
        self.assertEqual((response.status_code, response.json()["error"]), (422, "invalid_history_query"))
        response = await self.client.get("/api/providers/deepseek/balance/history?limit=abc")
        self.assertEqual((response.status_code, response.json()["error"]), (422, "invalid_history_query"))
        response = await self.client.get("/api/providers/absent/balance/history")
        self.assertEqual((response.status_code, response.json()["error"]), (404, "provider_not_found"))

        response = await self.client.get("/api/providers/balances/latest?provider_ids=BAD")
        self.assertEqual((response.status_code, response.json()["error"]), (422, "invalid_provider_ids"))

    async def test_route_degradations(self):
        old_gateway = mock.patch.object(
            provider_balance, "_gateway_call", return_value=({"error": "gateway_endpoint_missing"}, 404)
        )
        with old_gateway:
            response = await self.client.post("/api/providers/deepseek/balance", json={"refresh": True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "unsupported")
        self.assertEqual(response.json()["reason"], "gateway_endpoint_missing")

        structured_404 = mock.patch.object(
            provider_balance, "_gateway_call", return_value=({"error": "provider_not_found"}, 404)
        )
        with structured_404:
            response = await self.client.post("/api/providers/deepseek/balance", json={})
        self.assertEqual((response.status_code, response.json()["error"]), (404, "provider_not_found"))

        empty_admin = self.dir / "no-snapshots.db"
        conn = sqlite3.connect(empty_admin)
        conn.execute("CREATE TABLE other (id TEXT)")
        conn.commit()
        conn.close()
        with mock.patch.object(main, "ADMIN_DB", str(empty_admin)):
            response = await self.client.get("/api/providers/deepseek/balance/history")
            self.assertEqual((response.status_code, response.json()["error"]), (503, "balance_history_not_ready"))
            response = await self.client.get("/api/providers/balances/latest")
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(response.json()["providers"][0]["latest"])

        with mock.patch.object(provider_balance, "load_gateway_presets", side_effect=RuntimeError("down")):
            response = await self.client.get("/api/providers/balances/latest")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(item["support"] == "unknown" for item in response.json()["providers"]))


if __name__ == "__main__":
    unittest.main()
