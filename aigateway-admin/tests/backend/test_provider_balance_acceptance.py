"""#189 模板能力声明与降级兼容验收测试（已实现补验收）。

覆盖 AC-1/AC-2 的模板声明判定、未声明模板夹具、旧网关 / 旧管理库 / 旧登记库降级、
模板与适配器异常隔离，以及不支持类模板不发起任何余额查询请求。
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server.auth.store import AuthStore
from server.system import gateway_presets, provider_balance
from server.system.provider_balance import latest_balances, query_balances, query_provider_balance
from tests.backend.test_provider_balance import _ok_envelope, _registry, _snapshot_rows


DECLARATION_PRESETS = [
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
    {"preset_id": "nobalance", "name": "未声明能力"},
    {"preset_id": "null-balance", "name": "null 声明", "balance": None},
    {"preset_id": "empty-balance", "name": "空对象声明", "balance": {}},
    {"preset_id": "unknown-status", "name": "未知状态", "balance": {"status": "future_mode"}},
    {"preset_id": "no-reason", "name": "缺原因", "balance": {"status": "unsupported"}},
    {"preset_id": "bad-balance", "name": "非对象声明", "balance": "supported"},
]


def _handler_for(provider_ids: set[str], requests: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        provider_id = request.url.path.rstrip("/").split("/")[-2]
        if provider_id in provider_ids:
            return httpx.Response(
                200,
                json=_ok_envelope(
                    provider_id,
                    preset_id="exp" if provider_id == "exp" else "deepseek",
                    adapter="exp_quota" if provider_id == "exp" else "deepseek_balance",
                    experimental=provider_id == "exp",
                ),
            )
        return httpx.Response(500, json={"error": "unexpected_request"})

    return handler


class TemplateDeclarationAcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.registry_db = str(self.dir / "registry.db")
        self.admin_db = str(self.dir / "admin.db")
        _registry(
            self.registry_db,
            [
                ("deepseek", "DeepSeek 主号", 1, "deepseek"),
                ("exp", "实验模板", 1, "exp"),
                ("openai", "OpenAI", 1, "openai"),
                ("nobalance", "未声明模板", 1, "nobalance"),
                ("null-balance", "空声明", 1, "null-balance"),
                ("empty-balance", "空对象声明", 1, "empty-balance"),
                ("unknown-status", "未知状态", 1, "unknown-status"),
                ("no-reason", "缺原因", 1, "no-reason"),
                ("bad-balance", "非对象声明", 1, "bad-balance"),
                ("ghost", "未知模板", 1, "ghost"),
                ("empty-type", "空模板", 1, None),
            ],
        )
        AuthStore(self.admin_db).initialize()
        self.params = {
            "registry_db": self.registry_db,
            "admin_db": self.admin_db,
            "gateway_base_url": "http://127.0.0.1:9",
            "admin_token": "gw-token",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ac1_template_declaration_drives_support_experimental_and_no_outbound(self) -> None:
        requests: list[httpx.Request] = []
        client = httpx.Client(transport=httpx.MockTransport(_handler_for({"deepseek", "exp"}, requests)))
        unsupported = [
            ("openai", "requires_admin_key"),
            ("nobalance", "no_adapter"),
            ("null-balance", "no_adapter"),
            ("empty-balance", "no_adapter"),
            ("unknown-status", "no_adapter"),
            ("no-reason", "no_adapter"),
            ("bad-balance", "no_adapter"),
            ("ghost", "unknown_preset"),
            ("empty-type", "unknown_preset"),
        ]
        try:
            with mock.patch.object(provider_balance, "load_gateway_presets", return_value=DECLARATION_PRESETS):
                for provider_id, reason in unsupported:
                    status, body = query_provider_balance(provider_id, client=client, **self.params)
                    self.assertEqual(status, 200, provider_id)
                    self.assertTrue(body["ok"], provider_id)
                    self.assertEqual(body["status"], "unsupported", provider_id)
                    self.assertEqual(body["reason"], reason, provider_id)
                    self.assertIsNone(body["adapter"], provider_id)
                    self.assertIsNone(body["parser_version"], provider_id)
                    self.assertFalse(body["experimental"], provider_id)
                    self.assertIsNone(body["fetched_at"], provider_id)
                    self.assertEqual(body["balance"], {"items": []}, provider_id)
                    self.assertEqual(body["quota"], {"pools": []}, provider_id)
                    self.assertFalse(body["history_recorded"], provider_id)
                self.assertEqual(requests, [], "不支持的模板不得发起任何余额查询请求")
                self.assertEqual(_snapshot_rows(self.admin_db), [])

                for provider_id, adapter, experimental in (
                    ("deepseek", "deepseek_balance", False),
                    ("exp", "exp_quota", True),
                ):
                    status, body = query_provider_balance(provider_id, client=client, **self.params)
                    self.assertEqual(status, 200, provider_id)
                    self.assertEqual(body["status"], "ok", provider_id)
                    self.assertEqual(body["adapter"], adapter, provider_id)
                    self.assertEqual(body["experimental"], experimental, provider_id)
                    self.assertEqual(body["balance"]["items"][0]["remaining"], "12.34", provider_id)
                    self.assertTrue(body["history_recorded"], provider_id)
                self.assertEqual(
                    [(request.method, request.url.path) for request in requests],
                    [
                        ("POST", "/admin/providers/deepseek/balance"),
                        ("POST", "/admin/providers/exp/balance"),
                    ],
                )
                for request in requests:
                    self.assertEqual(request.headers["authorization"], "Bearer gw-token")
                    self.assertEqual(request.headers["content-type"], "application/json")

                status, body = latest_balances(None, **self.params)
                self.assertEqual(status, 200)
                self.assertEqual(len(requests), 2, "latest 摘要只读，不发起余额查询请求")
                by_id = {item["provider_id"]: item for item in body["providers"]}
                self.assertEqual((by_id["deepseek"]["support"], by_id["deepseek"]["unsupported_reason"]), ("supported", None))
                self.assertEqual((by_id["exp"]["support"], by_id["exp"]["unsupported_reason"]), ("experimental", None))
                for provider_id, reason in unsupported:
                    self.assertEqual(by_id[provider_id]["support"], "unsupported", provider_id)
                    self.assertEqual(by_id[provider_id]["unsupported_reason"], reason, provider_id)
        finally:
            client.close()

    def test_ac2_old_gateway_missing_presets_and_balance_route_degrades(self) -> None:
        seen: list[str] = []

        def not_found(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(404, text="Not Found")

        loader_client = httpx.Client(transport=httpx.MockTransport(not_found))
        try:
            with self.assertRaises(RuntimeError) as ctx:
                gateway_presets.load_gateway_presets(
                    base_url="http://127.0.0.1:9", token="gw-token", http_client=loader_client
                )
        finally:
            loader_client.close()
        self.assertEqual(str(ctx.exception), "gateway_presets_http_404")
        self.assertNotIn("gw-token", str(ctx.exception))
        self.assertEqual(seen, ["http://127.0.0.1:9/admin/presets"])

        requests: list[httpx.Request] = []
        client = httpx.Client(transport=httpx.MockTransport(_handler_for(set(), requests)))
        try:
            with mock.patch.object(
                provider_balance, "load_gateway_presets", side_effect=RuntimeError("gateway_presets_http_404")
            ):
                status, body = query_provider_balance("deepseek", client=client, **self.params)
                self.assertEqual((status, body["status"], body["reason"]), (200, "unsupported", "presets_unavailable"))
                self.assertFalse(body["experimental"])
                self.assertEqual(body["balance"], {"items": []})
                self.assertEqual(body["quota"], {"pools": []})
                self.assertFalse(body["history_recorded"])

                status, body = query_balances(["deepseek", "openai"], False, client=client, **self.params)
                self.assertEqual(status, 200)
                self.assertEqual(body["summary"], {"total": 2, "ok": 0, "unsupported": 2, "error": 0})
                self.assertTrue(all(item["reason"] == "presets_unavailable" for item in body["results"]))

                status, body = latest_balances(None, **self.params)
                self.assertEqual(status, 200)
                self.assertTrue(all(item["support"] == "unknown" for item in body["providers"]))
                self.assertTrue(all(item["unsupported_reason"] is None for item in body["providers"]))
            self.assertEqual(requests, [], "旧网关读不到模板目录时不得出站查余额")
            self.assertEqual(_snapshot_rows(self.admin_db), [])

            for response in (
                httpx.Response(404, text="Not Found"),
                httpx.Response(404, json={"error": "gateway_endpoint_missing"}),
            ):
                local_requests: list[httpx.Request] = []
                old_client = httpx.Client(
                    transport=httpx.MockTransport(
                        lambda request, response=response, local_requests=local_requests: (
                            local_requests.append(request),
                            response,
                        )[1]
                    )
                )
                try:
                    with mock.patch.object(
                        provider_balance, "load_gateway_presets", return_value=DECLARATION_PRESETS
                    ):
                        status, body = query_provider_balance("deepseek", client=old_client, **self.params)
                        self.assertEqual((status, body["status"], body["reason"]), (200, "unsupported", "gateway_endpoint_missing"))
                        self.assertFalse(body["experimental"])
                        self.assertEqual(body["balance"], {"items": []})
                        self.assertFalse(body["history_recorded"])
                        status, exp = query_provider_balance("exp", client=old_client, **self.params)
                        self.assertEqual((status, exp["status"], exp["reason"]), (200, "unsupported", "gateway_endpoint_missing"))
                        self.assertTrue(exp["experimental"], "旧网关降级仍保留模板的实验性标记")
                finally:
                    old_client.close()
                self.assertEqual(
                    [(request.method, request.url.path) for request in local_requests],
                    [
                        ("POST", "/admin/providers/deepseek/balance"),
                        ("POST", "/admin/providers/exp/balance"),
                    ],
                )
            self.assertEqual(_snapshot_rows(self.admin_db), [])

            structured: list[httpx.Request] = []
            structured_client = httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: (
                        structured.append(request),
                        httpx.Response(404, json={"error": "provider_not_found"}),
                    )[1]
                )
            )
            try:
                with mock.patch.object(provider_balance, "load_gateway_presets", return_value=DECLARATION_PRESETS):
                    status, body = query_provider_balance("deepseek", client=structured_client, **self.params)
            finally:
                structured_client.close()
            self.assertEqual((status, body["error"]), (404, "provider_not_found"))
            self.assertFalse(body["history_recorded"])
            self.assertEqual(_snapshot_rows(self.admin_db), [])
        finally:
            client.close()

    def test_ac2_old_admin_db_missing_snapshot_table_and_columns_degrades(self) -> None:
        old_admin = self.dir / "old-admin.db"
        conn = sqlite3.connect(old_admin)
        conn.execute("CREATE TABLE something_else (id TEXT)")
        conn.commit()
        conn.close()

        status, body = provider_balance.history(
            "deepseek", "7d", 10, registry_db=self.registry_db, admin_db=str(old_admin)
        )
        self.assertEqual((status, body["error"]), (503, "balance_history_not_ready"))

        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=DECLARATION_PRESETS):
            status, body = latest_balances(None, **{**self.params, "admin_db": str(old_admin)})
        self.assertEqual(status, 200)
        self.assertTrue(all(item["latest"] is None and item["last_success_at"] is None for item in body["providers"]))
        by_id = {item["provider_id"]: item for item in body["providers"]}
        self.assertEqual(by_id["deepseek"]["support"], "supported")
        self.assertEqual(by_id["openai"]["unsupported_reason"], "requires_admin_key")

        requests: list[httpx.Request] = []
        client = httpx.Client(transport=httpx.MockTransport(_handler_for({"deepseek"}, requests)))
        try:
            with mock.patch.object(provider_balance, "load_gateway_presets", return_value=DECLARATION_PRESETS), \
                    self.assertLogs("aigateway.admin", level="WARNING") as logs:
                status, body = query_provider_balance(
                    "deepseek", client=client, **{**self.params, "admin_db": str(old_admin)}
                )
        finally:
            client.close()
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(body["history_recorded"], "旧管理库写快照失败不得打断查询响应")
        self.assertIn("provider_balance_snapshot_write_failed", "\n".join(logs.output))

        partial_admin = self.dir / "partial-admin.db"
        conn = sqlite3.connect(partial_admin)
        conn.execute("CREATE TABLE provider_balance_snapshots (id TEXT PRIMARY KEY)")
        conn.commit()
        conn.close()
        status, body = provider_balance.history(
            "deepseek", "7d", 10, registry_db=self.registry_db, admin_db=str(partial_admin)
        )
        self.assertEqual((status, body["error"]), (503, "balance_history_not_ready"))
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=DECLARATION_PRESETS):
            status, body = latest_balances(None, **{**self.params, "admin_db": str(partial_admin)})
        self.assertEqual(status, 200)
        self.assertTrue(all(item["latest"] is None for item in body["providers"]))

    def test_ac2_old_registry_without_type_column_degrades(self) -> None:
        legacy_registry = str(self.dir / "legacy-registry.db")
        _registry(Path(legacy_registry), [("deepseek", "DeepSeek 旧库", 1, None)], with_type=False)
        requests: list[httpx.Request] = []
        client = httpx.Client(transport=httpx.MockTransport(_handler_for({"deepseek"}, requests)))
        try:
            with mock.patch.object(provider_balance, "load_gateway_presets", return_value=DECLARATION_PRESETS):
                status, body = query_provider_balance(
                    "deepseek", client=client, **{**self.params, "registry_db": legacy_registry}
                )
                self.assertEqual(status, 200)
                self.assertEqual(body["status"], "unsupported")
                self.assertEqual(body["reason"], "unknown_preset")
                self.assertIsNone(body["preset_id"])
                self.assertEqual(body["provider_name"], "DeepSeek 旧库")
                self.assertEqual(body["balance"], {"items": []})
                self.assertFalse(body["history_recorded"])

                status, hist = provider_balance.history(
                    "deepseek", "7d", 10, registry_db=legacy_registry, admin_db=self.admin_db
                )
                self.assertEqual(status, 200)
                self.assertEqual(hist["snapshots"], [])

                status, latest = latest_balances(None, **{**self.params, "registry_db": legacy_registry})
                self.assertEqual(status, 200)
                self.assertEqual(latest["providers"][0]["support"], "unsupported")
                self.assertEqual(latest["providers"][0]["unsupported_reason"], "unknown_preset")
        finally:
            client.close()
        self.assertEqual(requests, [], "旧登记库缺 type 列不得猜测模板或出站查余额")
        self.assertEqual(_snapshot_rows(self.admin_db), [])

        bare_registry = self.dir / "bare-registry.db"
        conn = sqlite3.connect(bare_registry)
        conn.execute("CREATE TABLE providers (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO providers (id) VALUES ('bare')")
        conn.commit()
        conn.close()
        with mock.patch.object(provider_balance, "load_gateway_presets", return_value=DECLARATION_PRESETS):
            status, body = query_provider_balance(
                "bare", client=client, **{**self.params, "registry_db": str(bare_registry)}
            )
        self.assertEqual(status, 200)
        self.assertEqual((body["status"], body["reason"]), ("unsupported", "unknown_preset"))
        self.assertEqual((body["provider_name"], body["enabled"]), ("", True))

    def test_ac2_template_and_adapter_failures_isolated_per_item(self) -> None:
        _registry(
            self.registry_db,
            [
                ("a-ok", "A", 1, "deepseek"),
                ("c-exp", "C", 1, "exp"),
                ("d-nobalance", "D", 1, "nobalance"),
                ("e-ok", "E", 1, "deepseek"),
            ],
        )
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            provider_id = request.url.path.rstrip("/").split("/")[-2]
            if provider_id in ("a-ok", "e-ok"):
                return httpx.Response(200, json=_ok_envelope(provider_id))
            if provider_id == "c-exp":
                return httpx.Response(502, json={"error": "balance_parse_failed"})
            return httpx.Response(500, json={"error": "unexpected_request"})

        polluted = DECLARATION_PRESETS + [None, "junk", {"name": "缺编号"}, {"preset_id": ""}]
        client = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            with mock.patch.object(provider_balance, "load_gateway_presets", return_value=polluted):
                status, body = query_balances(None, False, client=client, **self.params)
                self.assertEqual(status, 200)
                self.assertEqual(body["summary"], {"total": 4, "ok": 2, "unsupported": 1, "error": 1})
                by_id = {item["provider_id"]: item for item in body["results"]}
                self.assertEqual(by_id["a-ok"]["status"], "ok")
                self.assertEqual(by_id["e-ok"]["status"], "ok")
                self.assertEqual(by_id["d-nobalance"]["status"], "unsupported")
                self.assertEqual(by_id["d-nobalance"]["reason"], "no_adapter")
                self.assertFalse(by_id["d-nobalance"]["history_recorded"])
                failed = by_id["c-exp"]
                self.assertEqual((failed["status"], failed["error"]), ("error", "balance_parse_failed"))
                self.assertNotIn("balance", failed, "适配器失败不得返回数值 0 余额")
                self.assertNotIn("remaining", failed)
                self.assertTrue(failed["history_recorded"])

                self.assertEqual(
                    sorted(request.url.path for request in requests),
                    [
                        "/admin/providers/a-ok/balance",
                        "/admin/providers/c-exp/balance",
                        "/admin/providers/e-ok/balance",
                    ],
                )
                rows = _snapshot_rows(self.admin_db)
                self.assertEqual(
                    sorted((row["provider_id"], row["status"], row["error_code"]) for row in rows),
                    [
                        ("a-ok", "ok", None),
                        ("c-exp", "error", "balance_parse_failed"),
                        ("e-ok", "ok", None),
                    ],
                )

                status, body = query_provider_balance("c-exp", client=client, **self.params)
                self.assertEqual(status, 502)
                self.assertFalse(body["ok"])
                self.assertEqual(body["error"], "balance_parse_failed")
                self.assertNotIn("balance", body)
                self.assertNotIn("remaining", body)
                self.assertTrue(body["history_recorded"])

                requests.clear()
                with mock.patch.object(
                    provider_balance, "load_gateway_presets", return_value={"presets": []}
                ):
                    status, body = query_provider_balance("a-ok", client=client, **self.params)
                self.assertEqual((status, body["status"], body["reason"]), (200, "unsupported", "presets_unavailable"))
                self.assertEqual(requests, [], "模板目录形状异常时不得出站查余额")
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
