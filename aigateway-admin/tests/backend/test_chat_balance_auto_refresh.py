"""议题 #191 对话线：余额快照按 5 分钟规则自动刷新并重读。

测试方案：docs/test/191-balance-snapshot-auto-refresh.md。
本文件只放测试、测试数据与 Mock，不改实现；覆盖对话工具 `list_provider_balances`
的 5 分钟新鲜度规则、100 分块 `refresh=false` 刷新与重读、`refresh` 摘要、失败保留
与不伪造 0、无权限不读不请求、声明与文档如实改动、A2UI 标题与失败原因展示，以及与
页面线（`UT-PANEL-09`/`UT-PANEL-10`）同一组构造数据的规则对照。

工具计数断言一律从 `chat_routes._tool_schemas` 或权限矩阵动态推导，不写死全局总数，
避免与并行议题 #181/#183/#184 新增工具发生计数冲突。
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from server.auth import permissions as perm
from server.chat import a2ui as chat_a2ui
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.system import provider_balance

READ_TOOL = "list_provider_balances"
SECRET_SENTINEL = "SENTINEL-191-upstream-secret"
RAW_SENTINEL = "RAW-UPSTREAM-191"
UPSTREAM_URL_SENTINEL = "https://secret.upstream.example/balance"
ERROR_TEXT = provider_balance.ERROR_TEXT
BALANCE_COLUMNS = ["接入方", "支持", "快照状态", "余额", "套餐额度", "查询时间"]


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _latest_entry(
    provider_id: str,
    *,
    support: str = "supported",
    fetched_at: str | None,
    status: str = "ok",
    error_code: str | None = None,
    enabled: bool = True,
    remaining: str = "12.34",
    last_success_at: str | None = None,
) -> dict:
    latest = None
    if fetched_at is not None:
        balance = {"items": []}
        quota = {"pools": []}
        if status == "ok":
            balance = {
                "items": [
                    {
                        "type": "wallet",
                        "currency": "CNY",
                        "remaining": remaining,
                        "total": "20.00",
                        "used": "7.66",
                        "unlimited": False,
                        "secret": SECRET_SENTINEL,
                    }
                ]
            }
            quota = {
                "pools": [
                    {
                        "id": "tokens_5h",
                        "window": "5h",
                        "unit": "%",
                        "limit": 100,
                        "used": 30,
                        "remaining": 70,
                        "reset_at": "2026-12-31T07:00:00Z",
                        "unlimited": False,
                        "state": "ok",
                        "raw": RAW_SENTINEL,
                    }
                ]
            }
        latest = {
            "status": status,
            "fetched_at": fetched_at,
            "error_code": error_code,
            "balance": balance,
            "quota": quota,
        }
    return {
        "provider_id": provider_id,
        "provider_name": provider_id.upper(),
        "preset_id": "deepseek",
        "enabled": enabled,
        "support": support,
        "unsupported_reason": "no_adapter" if support == "unsupported" else None,
        "latest": latest,
        "last_success_at": last_success_at if last_success_at is not None else (
            fetched_at if status == "ok" else None
        ),
        "upstream_url": UPSTREAM_URL_SENTINEL,
        "raw": RAW_SENTINEL,
    }


def _payload(entries: list[dict], sampled_at: str | None = None) -> dict:
    return {
        "sampled_at": sampled_at or _iso(_now()),
        "providers": entries,
        "secret": SECRET_SENTINEL,
    }


def _query_ok(provider_ids: list[str]) -> tuple[int, dict]:
    return 200, {
        "ok": True,
        "queried_at": _iso(_now()),
        "summary": {"total": len(provider_ids), "ok": len(provider_ids), "unsupported": 0, "error": 0},
        "results": [],
    }


def _query_ids(call) -> list[str]:
    if call.args:
        ids = call.args[0]
    else:
        ids = call.kwargs.get("provider_ids")
    return list(ids or [])


def _query_refresh(call) -> bool:
    if len(call.args) > 1:
        return bool(call.args[1])
    return bool(call.kwargs.get("refresh", False))


def _latest_scope(call) -> list[str] | None:
    value = call.args[0] if call.args else call.kwargs.get("provider_ids")
    if value is None:
        return None
    if isinstance(value, str):
        return [part.strip() for part in value.split(",")]
    return list(value)


class BalanceAutoRefreshToolTests(unittest.TestCase):
    def _ensure_ok(self, result: dict) -> None:
        self.assertIsInstance(result, dict)
        self.assertTrue(result.get("ok"), result)

    def test_ac3_stale_selection_matches_page_five_minute_rule_fixture(self) -> None:
        """与页面线 UT-PANEL-09 同一组构造数据：仅 supported/experimental 缺失或 >=5 分钟过期。"""
        now = _now()
        at = lambda minutes: _iso(now - timedelta(minutes=minutes))
        first = _payload(
            [
                _latest_entry("fresh", fetched_at=at(4)),
                _latest_entry("old", fetched_at=at(5)),
                _latest_entry("never", fetched_at=None),
                _latest_entry("bad-time", fetched_at="not-a-time"),
                _latest_entry("error-old", support="experimental", fetched_at=at(6), status="error", error_code="balance_timeout"),
                _latest_entry("error-fresh", fetched_at=at(1), status="error", error_code="balance_timeout"),
                _latest_entry("unsupported", support="unsupported", fetched_at=None),
                _latest_entry("unknown", support="unknown", fetched_at=None),
                _latest_entry("almost", fetched_at=_iso(now - timedelta(seconds=200))),
            ],
            sampled_at=at(0),
        )
        second = _payload(
            [
                _latest_entry("fresh", fetched_at=at(4)),
                _latest_entry("old", fetched_at=at(0), remaining="99.00"),
                _latest_entry("never", fetched_at=at(0), remaining="99.00"),
                _latest_entry("bad-time", fetched_at=at(0), remaining="99.00"),
                _latest_entry("error-old", support="experimental", fetched_at=at(0), remaining="99.00"),
                _latest_entry("error-fresh", fetched_at=at(1), status="error", error_code="balance_timeout"),
                _latest_entry("unsupported", support="unsupported", fetched_at=None),
                _latest_entry("unknown", support="unknown", fetched_at=None),
                _latest_entry("almost", fetched_at=_iso(now - timedelta(seconds=200))),
            ],
            sampled_at=_iso(now + timedelta(seconds=60)),
        )
        expected_stale = ["old", "never", "bad-time", "error-old"]
        with mock.patch.object(provider_balance, "latest_balances", side_effect=[(200, first), (200, second)]) as latest, \
                mock.patch.object(provider_balance, "query_balances", side_effect=lambda ids, refresh=False, **kw: _query_ok(ids)) as query:
            result = chat_tools.dispatch(READ_TOOL, {})
        self._ensure_ok(result)
        self.assertEqual(query.call_count, 1)
        self.assertEqual(_query_ids(query.call_args), expected_stale)
        self.assertFalse(_query_refresh(query.call_args))
        self.assertEqual(latest.call_count, 2)
        self.assertEqual(result["refresh"]["stale_provider_ids"], expected_stale)
        self.assertIs(result["refresh"]["ok"], True)
        self.assertEqual(result["sampled_at"], second["sampled_at"])

    def test_ac3_refreshes_only_stale_supported_providers_and_rereads(self) -> None:
        now = _now()
        at = lambda minutes: _iso(now - timedelta(minutes=minutes))
        first = _payload(
            [
                _latest_entry("fresh", fetched_at=at(4), remaining="10.00"),
                _latest_entry("old", fetched_at=at(6), remaining="11.00"),
                _latest_entry("never", fetched_at=None),
                _latest_entry("bad-time", support="experimental", fetched_at="not-a-time"),
                _latest_entry("error-old", support="experimental", fetched_at=at(6), status="error", error_code="balance_timeout"),
                _latest_entry("error-fresh", fetched_at=at(1), status="error", error_code="balance_timeout"),
                _latest_entry("unsupported", support="unsupported", fetched_at=None),
                _latest_entry("unknown", support="unknown", fetched_at=None),
                _latest_entry("disabled-stale", fetched_at=at(10), enabled=False, remaining="8.00"),
            ],
            sampled_at=at(0),
        )
        second = _payload(
            [
                _latest_entry("fresh", fetched_at=at(4), remaining="10.00"),
                _latest_entry("old", fetched_at=at(0), remaining="99.00"),
                _latest_entry("never", fetched_at=at(0), remaining="99.00"),
                _latest_entry("bad-time", support="experimental", fetched_at=at(0), remaining="99.00"),
                _latest_entry("error-old", support="experimental", fetched_at=at(0), remaining="99.00"),
                _latest_entry("error-fresh", fetched_at=at(1), status="error", error_code="balance_timeout"),
                _latest_entry("unsupported", support="unsupported", fetched_at=None),
                _latest_entry("unknown", support="unknown", fetched_at=None),
                _latest_entry("disabled-stale", fetched_at=at(0), enabled=False, remaining="88.00"),
            ],
            sampled_at=_iso(now + timedelta(seconds=60)),
        )
        expected_stale = ["old", "never", "bad-time", "error-old", "disabled-stale"]
        calls = {"latest": 0}

        def latest(provider_ids=None, **kwargs):
            calls["latest"] += 1
            return 200, first if calls["latest"] == 1 else second

        def query(ids, refresh=False, **kwargs):
            return _query_ok(ids)

        with mock.patch.object(provider_balance, "latest_balances", side_effect=latest), \
                mock.patch.object(provider_balance, "query_balances", side_effect=query) as query_mock:
            result = chat_tools.dispatch(READ_TOOL, {})
            self._ensure_ok(result)
            self.assertEqual(calls["latest"], 2)
            self.assertEqual(query_mock.call_count, 1)
            self.assertEqual(_query_ids(query_mock.call_args), expected_stale)
            self.assertFalse(_query_refresh(query_mock.call_args))
            refresh = result["refresh"]
            self.assertIs(refresh["attempted"], True)
            self.assertEqual(refresh["stale_provider_ids"], expected_stale)
            self.assertIs(refresh["ok"], True)
            self.assertIn(refresh.get("error"), (None, ""))
            self.assertEqual(result["sampled_at"], second["sampled_at"])
            rows = {item["provider_id"]: item for item in result["providers"]}
            self.assertEqual(rows["old"]["fetched_at"], at(0))
            self.assertEqual(rows["old"]["balances"][0]["remaining"], "99.00")
            self.assertEqual(rows["fresh"]["fetched_at"], at(4))
            self.assertEqual(rows["fresh"]["balances"][0]["remaining"], "10.00")
            self.assertEqual(rows["disabled-stale"]["fetched_at"], at(0))
            self.assertEqual(len(result["providers"]), len(first["providers"]))
            # 同一轮再次调用：首读已是新快照，不再触发上游刷新
            again = chat_tools.dispatch(READ_TOOL, {})
            self._ensure_ok(again)
            self.assertEqual(calls["latest"], 3)
            self.assertEqual(query_mock.call_count, 1)
            self.assertIs(again["refresh"]["attempted"], False)
            self.assertEqual(again["refresh"]["stale_provider_ids"], [])
            self.assertIs(again["refresh"]["ok"], True)

    def test_ac3_fresh_unsupported_and_unknown_never_call_upstream(self) -> None:
        now = _now()
        at = lambda minutes: _iso(now - timedelta(minutes=minutes))
        payload = _payload(
            [
                _latest_entry("fresh", fetched_at=at(1)),
                _latest_entry("fresh-exp", support="experimental", fetched_at=at(4)),
                _latest_entry("fresh-error", fetched_at=at(2), status="error", error_code="balance_timeout"),
                _latest_entry("unsupported", support="unsupported", fetched_at=None),
                _latest_entry("unknown", support="unknown", fetched_at=None),
            ]
        )
        with mock.patch.object(provider_balance, "latest_balances", return_value=(200, payload)) as latest, \
                mock.patch.object(provider_balance, "query_balances") as query:
            result = chat_tools.dispatch(READ_TOOL, {})
        self._ensure_ok(result)
        self.assertEqual(latest.call_count, 1)
        query.assert_not_called()
        self.assertIs(result["refresh"]["attempted"], False)
        self.assertEqual(result["refresh"]["stale_provider_ids"], [])
        self.assertIs(result["refresh"]["ok"], True)
        self.assertIn(result["refresh"].get("error"), (None, ""))
        self.assertEqual(result["returned"], len(payload["providers"]))

    def test_ac3_refresh_chunks_stale_ids_by_100_in_order(self) -> None:
        now = _now()
        old_at = _iso(now - timedelta(minutes=10))
        fresh_at = _iso(now)
        ids = ["p%03d" % index for index in range(205)]
        first = _payload([_latest_entry(pid, fetched_at=old_at) for pid in ids], sampled_at=old_at)
        second = _payload([_latest_entry(pid, fetched_at=fresh_at, remaining="42.00") for pid in ids])
        latest_calls = {"n": 0}

        def latest(provider_ids=None, **kwargs):
            latest_calls["n"] += 1
            return 200, first if latest_calls["n"] == 1 else second

        with mock.patch.object(provider_balance, "latest_balances", side_effect=latest), \
                mock.patch.object(provider_balance, "query_balances", side_effect=lambda chunk, refresh=False, **kw: _query_ok(chunk)) as query:
            result = chat_tools.dispatch(READ_TOOL, {})
        self._ensure_ok(result)
        self.assertEqual(latest_calls["n"], 2)
        self.assertEqual(query.call_count, 3)
        chunks = [_query_ids(call) for call in query.call_args_list]
        self.assertEqual([len(chunk) for chunk in chunks], [100, 100, 5])
        self.assertEqual([pid for chunk in chunks for pid in chunk], ids)
        self.assertTrue(all(not _query_refresh(call) for call in query.call_args_list))
        self.assertEqual(result["refresh"]["stale_provider_ids"], ids)
        self.assertEqual(result["returned"], 205)
        self.assertTrue(all(row["fetched_at"] == fresh_at for row in result["providers"]))

    def test_ac3_refresh_failure_keeps_first_snapshot_and_reports_error(self) -> None:
        now = _now()
        old_at = _iso(now - timedelta(minutes=10))
        first = _payload(
            [
                _latest_entry("old", fetched_at=old_at, remaining="12.34"),
                _latest_entry("fresh", fetched_at=_iso(now - timedelta(minutes=1)), remaining="10.00"),
            ],
            sampled_at=old_at,
        )
        failure_body = {"ok": False, "error": "admin_token_not_configured", "raw": RAW_SENTINEL, "secret": SECRET_SENTINEL}
        with mock.patch.object(provider_balance, "latest_balances", return_value=(200, first)) as latest, \
                mock.patch.object(provider_balance, "query_balances", return_value=(503, failure_body)) as query:
            result = chat_tools.dispatch(READ_TOOL, {})
        self._ensure_ok(result)
        self.assertEqual(latest.call_count, 1)
        self.assertEqual(query.call_count, 1)
        refresh = result["refresh"]
        self.assertIs(refresh["attempted"], True)
        self.assertEqual(refresh["stale_provider_ids"], ["old"])
        self.assertIs(refresh["ok"], False)
        self.assertEqual(refresh["error"], ERROR_TEXT["admin_token_not_configured"])
        self.assertEqual(result["sampled_at"], old_at)
        rows = {item["provider_id"]: item for item in result["providers"]}
        self.assertEqual(rows["old"]["fetched_at"], old_at)
        self.assertEqual(rows["old"]["balances"][0]["remaining"], "12.34")
        self.assertEqual(rows["fresh"]["fetched_at"], _iso(now - timedelta(minutes=1)))
        serialized = json.dumps(result, ensure_ascii=False)
        for secret in (SECRET_SENTINEL, RAW_SENTINEL, UPSTREAM_URL_SENTINEL):
            self.assertNotIn(secret, serialized)

    def test_ac3_multi_chunk_failure_does_not_reread_or_overwrite(self) -> None:
        now = _now()
        old_at = _iso(now - timedelta(minutes=10))
        ids = ["p%03d" % index for index in range(150)]
        first = _payload([_latest_entry(pid, fetched_at=old_at, remaining="12.34") for pid in ids], sampled_at=old_at)
        responses = [
            (200, _query_ok(ids[:100])[1]),
            (502, {"ok": False, "error": "balance_http_error"}),
            (200, _query_ok(ids[100:])[1]),
        ]
        with mock.patch.object(provider_balance, "latest_balances", return_value=(200, first)) as latest, \
                mock.patch.object(provider_balance, "query_balances", side_effect=responses) as query:
            result = chat_tools.dispatch(READ_TOOL, {})
        self._ensure_ok(result)
        self.assertEqual(latest.call_count, 1)
        self.assertGreaterEqual(query.call_count, 2)
        self.assertIs(result["refresh"]["ok"], False)
        self.assertEqual(result["refresh"]["error"], ERROR_TEXT["balance_http_error"])
        self.assertEqual(result["sampled_at"], old_at)
        self.assertEqual(result["returned"], 150)
        self.assertTrue(all(row["fetched_at"] == old_at for row in result["providers"]))
        self.assertTrue(all(row["balances"][0]["remaining"] == "12.34" for row in result["providers"]))

    def test_ac3_refresh_exception_and_reread_failure_preserve_first_snapshot(self) -> None:
        now = _now()
        old_at = _iso(now - timedelta(minutes=10))
        first = _payload([_latest_entry("old", fetched_at=old_at, remaining="12.34")], sampled_at=old_at)

        with mock.patch.object(provider_balance, "latest_balances", return_value=(200, first)) as latest, \
                mock.patch.object(provider_balance, "query_balances", side_effect=RuntimeError(RAW_SENTINEL)):
            exc_result = chat_tools.dispatch(READ_TOOL, {})
        self._ensure_ok(exc_result)
        self.assertEqual(latest.call_count, 1)
        self.assertIs(exc_result["refresh"]["ok"], False)
        self.assertTrue(str(exc_result["refresh"].get("error") or "").strip())
        self.assertNotIn(RAW_SENTINEL, json.dumps(exc_result, ensure_ascii=False))
        self.assertEqual(exc_result["providers"][0]["balances"][0]["remaining"], "12.34")
        self.assertEqual(exc_result["providers"][0]["fetched_at"], old_at)

        with mock.patch.object(provider_balance, "latest_balances", side_effect=[(200, first), (503, {"ok": False, "error": "gateway_unreachable"})]) as latest2, \
                mock.patch.object(provider_balance, "query_balances", return_value=_query_ok(["old"])):
            reread_result = chat_tools.dispatch(READ_TOOL, {})
        self._ensure_ok(reread_result)
        self.assertEqual(latest2.call_count, 2)
        self.assertIs(reread_result["refresh"]["attempted"], True)
        self.assertIs(reread_result["refresh"]["ok"], False)
        self.assertEqual(reread_result["refresh"]["error"], ERROR_TEXT["gateway_unreachable"])
        self.assertEqual(reread_result["providers"][0]["fetched_at"], old_at)
        self.assertEqual(reread_result["providers"][0]["balances"][0]["remaining"], "12.34")

    def test_ac3_partial_upstream_error_after_refresh_shows_error_and_no_fake_zero(self) -> None:
        """批量接口 200 但单项上游失败：重读后显示失败快照与上次成功时间，不伪造 0。"""
        now = _now()
        old_at = _iso(now - timedelta(minutes=10))
        new_at = _iso(now)
        first = _payload(
            [
                _latest_entry("old", fetched_at=old_at, remaining="12.34", last_success_at=old_at),
                _latest_entry("fresh", fetched_at=_iso(now - timedelta(minutes=1)), remaining="10.00"),
            ],
            sampled_at=old_at,
        )
        second = _payload(
            [
                _latest_entry(
                    "old",
                    fetched_at=new_at,
                    status="error",
                    error_code="balance_timeout",
                    last_success_at=old_at,
                ),
                _latest_entry("fresh", fetched_at=_iso(now - timedelta(minutes=1)), remaining="10.00"),
            ],
            sampled_at=new_at,
        )
        with mock.patch.object(provider_balance, "latest_balances", side_effect=[(200, first), (200, second)]) as latest, \
                mock.patch.object(provider_balance, "query_balances", return_value=_query_ok(["old"])) as query:
            result = chat_tools.dispatch(READ_TOOL, {})
        self._ensure_ok(result)
        self.assertEqual(latest.call_count, 2)
        self.assertEqual(query.call_count, 1)
        self.assertIs(result["refresh"]["attempted"], True)
        self.assertIs(result["refresh"]["ok"], True)
        rows = {item["provider_id"]: item for item in result["providers"]}
        old = rows["old"]
        self.assertEqual(old["latest_status"], "error")
        self.assertEqual(old["error_code"], "balance_timeout")
        self.assertEqual(old["fetched_at"], new_at)
        self.assertEqual(old["last_success_at"], old_at)
        self.assertEqual(old["balances"], [])
        self.assertEqual(old["quota_pools"], [])
        self.assertEqual(result["sampled_at"], new_at)

    def test_ac3_specified_scope_ignores_unknown_and_whitelists_rows(self) -> None:
        now = _now()
        old_at = _iso(now - timedelta(minutes=10))
        first = _payload([_latest_entry("deepseek", fetched_at=old_at, remaining="12.34")], sampled_at=old_at)
        second = _payload([_latest_entry("deepseek", fetched_at=_iso(now), remaining="56.78")], sampled_at=_iso(now))
        with mock.patch.object(provider_balance, "latest_balances", side_effect=[(200, first), (200, second)]) as latest, \
                mock.patch.object(provider_balance, "query_balances", side_effect=lambda ids, refresh=False, **kw: _query_ok(ids)) as query:
            result = chat_tools.dispatch(READ_TOOL, {"provider_ids": ["deepseek", "ghost"]})
        self._ensure_ok(result)
        self.assertEqual(latest.call_count, 2)
        self.assertEqual([_latest_scope(call) for call in latest.call_args_list], [["deepseek", "ghost"], ["deepseek", "ghost"]])
        self.assertEqual(_query_ids(query.call_args), ["deepseek"])
        self.assertFalse(_query_refresh(query.call_args))
        self.assertEqual(len(result["providers"]), 1)
        row = result["providers"][0]
        self.assertEqual(
            set(row.keys()),
            {
                "provider_id", "provider_name", "enabled", "support", "unsupported_reason",
                "latest_status", "fetched_at", "error_code", "last_success_at",
                "balances", "quota_pools",
                # #182：list_provider_balances 行在现有字段上补充四个展示字段（与 #182 测试 DERIVED_182_KEYS 一致）
                "support_label", "unsupported_reason_text", "error_text", "quota_windows",
                # #187：每行叠加行内摘要与关注项字段（保持精确集合断言）
                "summary_kind", "status_text", "summary_text", "summary_value_text", "attentions",
            },
        )
        self.assertEqual(row["balances"][0]["remaining"], "56.78")
        self.assertEqual(
            set(row["balances"][0].keys()),
            {"type", "currency", "remaining", "total", "used", "unlimited"},
        )
        self.assertEqual(
            set(row["quota_pools"][0].keys()),
            {"id", "window", "unit", "limit", "used", "remaining", "reset_at", "unlimited", "state"},
        )
        serialized = json.dumps(result, ensure_ascii=False)
        for secret in (SECRET_SENTINEL, RAW_SENTINEL, UPSTREAM_URL_SENTINEL):
            self.assertNotIn(secret, serialized)

    def test_ac3_first_read_failure_and_invalid_args_do_not_refresh(self) -> None:
        with mock.patch.object(provider_balance, "latest_balances", return_value=(503, {"error": "gateway_unreachable"})) as latest, \
                mock.patch.object(provider_balance, "query_balances") as query:
            down = chat_tools.dispatch(READ_TOOL, {})
        self.assertFalse(down["ok"])
        self.assertEqual(down["error"], ERROR_TEXT["gateway_unreachable"])
        self.assertEqual(latest.call_count, 1)
        query.assert_not_called()

        with mock.patch.object(provider_balance, "latest_balances", return_value=(422, {"error": "invalid_provider_ids"})) as latest, \
                mock.patch.object(provider_balance, "query_balances") as query:
            invalid = chat_tools.dispatch(READ_TOOL, {"provider_ids": ["Bad ID"]})
        self.assertFalse(invalid["ok"])
        self.assertIn("不合法", invalid["error"])
        latest.assert_called_once()
        query.assert_not_called()

        with mock.patch.object(provider_balance, "latest_balances") as latest, \
                mock.patch.object(provider_balance, "query_balances") as query:
            bad_shape = chat_tools.dispatch(READ_TOOL, {"provider_ids": {"x": 1}})
        self.assertFalse(bad_shape["ok"])
        self.assertIn("provider_ids 必须是", bad_shape["error"])
        latest.assert_not_called()
        query.assert_not_called()

        with mock.patch.object(provider_balance, "latest_balances", side_effect=RuntimeError(RAW_SENTINEL)) as latest, \
                mock.patch.object(provider_balance, "query_balances") as query:
            crashed = chat_tools.dispatch(READ_TOOL, {})
        self.assertFalse(crashed["ok"])
        self.assertIn("上游余额读不了", crashed["error"])
        self.assertNotIn(RAW_SENTINEL, json.dumps(crashed, ensure_ascii=False))
        latest.assert_called_once()
        query.assert_not_called()

    def test_ac3_tool_declaration_note_and_readme_describe_auto_refresh(self) -> None:
        declarations = {item["name"]: item for item in chat_tools.DECLARATIONS}
        self.assertIn(READ_TOOL, declarations)
        declaration = declarations[READ_TOOL]
        self.assertEqual(set((declaration.get("properties") or {}).keys()), {"provider_ids"})
        summary = declaration["summary"]
        self.assertIn("刷新", summary)
        self.assertTrue("5 分钟" in summary or "过期" in summary)
        self.assertNotIn("不调用上游余额接口", summary)
        self.assertNotIn("不写快照", summary)
        self.assertNotIn("只读，不调用", summary)

        schemas = [item["function"] for item in chat_tools.tool_schemas() if item["function"]["name"] == READ_TOOL]
        self.assertEqual(len(schemas), 1)
        self.assertEqual(set((schemas[0]["parameters"].get("properties") or {}).keys()), {"provider_ids"})
        self.assertIn("刷新", schemas[0]["description"])

        now = _now()
        payload = _payload([_latest_entry("fresh", fetched_at=_iso(now))])
        with mock.patch.object(provider_balance, "latest_balances", return_value=(200, payload)), \
                mock.patch.object(provider_balance, "query_balances") as query:
            result = chat_tools.dispatch(READ_TOOL, {})
        self._ensure_ok(result)
        query.assert_not_called()
        note = str(result.get("note") or "")
        self.assertIn("刷新", note)
        self.assertTrue("5 分钟" in note or "过期" in note)
        self.assertNotIn("只读最新快照", note)
        self.assertNotIn("不触发上游刷新", note)
        self.assertNotIn("手动查询", note)

        readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
        contexts = []
        start = 0
        while True:
            index = readme.find(READ_TOOL, start)
            if index < 0:
                break
            contexts.append(readme[max(0, index - 80): index + 160])
            start = index + len(READ_TOOL)
        self.assertTrue(contexts, "README 缺少 list_provider_balances 说明")
        for context in contexts:
            self.assertNotIn("只读不刷新", context)
            self.assertNotIn("不触发上游刷新", context)
        self.assertTrue(any("刷新" in context for context in contexts), "README 说明需要如实写明会按规则刷新快照")

    def test_ac2_a2ui_refresh_title_columns_failure_reason_and_query_time(self) -> None:
        now = _now()
        old_at = _iso(now - timedelta(minutes=10))
        new_at = _iso(now)
        first = _payload(
            [
                _latest_entry("old", fetched_at=old_at, remaining="12.34"),
                _latest_entry("never", fetched_at=None),
            ],
            sampled_at=old_at,
        )
        second = _payload(
            [
                _latest_entry("old", fetched_at=new_at, remaining="56.78"),
                _latest_entry("never", fetched_at=new_at, remaining="56.78"),
            ],
            sampled_at=new_at,
        )
        with mock.patch.object(provider_balance, "latest_balances", side_effect=[(200, first), (200, second)]), \
                mock.patch.object(provider_balance, "query_balances", return_value=_query_ok(["old", "never"])):
            refreshed = chat_tools.dispatch(READ_TOOL, {})
        self._ensure_ok(refreshed)
        blocks, diag = chat_a2ui.blocks_for_tool(READ_TOOL, refreshed, "p")
        self.assertEqual(diag, [])
        # #187：余额表前增加概览摘要/需关注表、后增加本地口径提示；按标题定位余额表，不再假设只有 1 个块。
        balance_tables = [
            block for block in blocks
            if block.get("component") == "Table"
            and str(block.get("title") or "").startswith("上游余额与额度")
        ]
        self.assertEqual(len(balance_tables), 1, [block.get("title") for block in blocks if block.get("component") == "Table"])
        table = balance_tables[0]
        self.assertEqual(table["component"], "Table")
        self.assertEqual(table["columns"], BALANCE_COLUMNS)
        self.assertTrue(table["title"].startswith("上游余额与额度"))
        self.assertIn("刷新", table["title"])
        self.assertIn("2", table["title"])
        self.assertEqual(len(table["rows"]), 2)
        self.assertEqual([row[-1] for row in table["rows"]], [new_at, new_at])
        self.assertIn("56.78/20.00 CNY", table["rows"][0][3])
        serialized = json.dumps(table, ensure_ascii=False)
        for secret in (SECRET_SENTINEL, RAW_SENTINEL, UPSTREAM_URL_SENTINEL):
            self.assertNotIn(secret, serialized)

        # 自动刷新失败：标题带失败提示，保留首读数据行
        # #187：手工样例行补齐行内摘要字段（support_label/error_text/summary_text/attentions/quota_windows）与顶层 overview，
        # 与真实 list_provider_balances 工具结果结构一致，避免旧字段行与新 A2UI 摘要/关注表契约不一致。
        def overview_for(row: dict, attention: list[dict], failed: int) -> dict:
            return {
                "counts": {
                    "total": 1, "queried": 1, "zero_balance": 0, "quota_high": 0,
                    "failed": failed, "unsupported": 0, "never": 0,
                },
                "counts_text": f"已查询 1 · 余额不足 0 · 额度 ≥80% 0 · 失败 {failed}",
                "no_queries": False,
                "no_attention": not attention,
                "empty": False,
                "attention_total": len(attention),
                "attention": attention,
            }

        failure_result = dict(refreshed)
        failure_row = {
            "provider_id": "old",
            "provider_name": "OLD",
            "enabled": True,
            "support": "supported",
            "support_label": "支持",
            "unsupported_reason": None,
            "unsupported_reason_text": None,
            "latest_status": "ok",
            "fetched_at": old_at,
            "error_code": None,
            "error_text": None,
            "last_success_at": old_at,
            "balances": [{"type": "wallet", "currency": "CNY", "remaining": "12.34", "total": "20.00", "used": "7.66", "unlimited": False}],
            "quota_pools": [],
            "quota_windows": [],
            "summary_text": "上游余额：¥12.34",
            "attentions": [],
        }
        failure_result["providers"] = [failure_row]
        failure_result["overview"] = overview_for(failure_row, [], 0)
        failure_result["refresh"] = {
            "attempted": True,
            "stale_provider_ids": ["old"],
            "ok": False,
            "error": ERROR_TEXT["admin_token_not_configured"],
        }
        blocks, diag = chat_a2ui.blocks_for_tool(READ_TOOL, failure_result, "p")
        self.assertEqual(diag, [])
        failure_tables = [
            block for block in blocks
            if block.get("component") == "Table"
            and str(block.get("title") or "").startswith("上游余额与额度")
        ]
        self.assertEqual(len(failure_tables), 1)
        failure_table = failure_tables[0]
        self.assertIn("刷新", failure_table["title"])
        self.assertIn("失败", failure_table["title"])
        self.assertEqual(failure_table["columns"], BALANCE_COLUMNS)
        self.assertEqual(len(failure_table["rows"]), 1)
        self.assertEqual(failure_table["rows"][0][-1], old_at)
        self.assertIn("12.34/20.00 CNY", failure_table["rows"][0][3])

        # 失败快照行：显示错误原因文案、查询时间取最新值、不显示伪造 0
        failed_result = dict(refreshed)
        error_attention = [{
            "reason": "error",
            "severity": 0,
            "text": "最近查询失败：上游余额接口超时",
            "provider_id": "old",
            "provider_name": "OLD",
            "fetched_at": new_at,
            "detail": f"上次成功：{old_at}",
        }]
        failed_row = {
            "provider_id": "old",
            "provider_name": "OLD",
            "enabled": True,
            "support": "supported",
            "support_label": "支持",
            "unsupported_reason": None,
            "unsupported_reason_text": None,
            "latest_status": "error",
            "fetched_at": new_at,
            "error_code": "balance_timeout",
            "error_text": ERROR_TEXT["balance_timeout"],
            "last_success_at": old_at,
            "balances": [],
            "quota_pools": [],
            "quota_windows": [],
            "summary_text": "查询失败：上游余额接口超时",
            "attentions": error_attention,
        }
        failed_result["providers"] = [failed_row]
        failed_result["overview"] = overview_for(failed_row, error_attention, 1)
        failed_result["refresh"] = {
            "attempted": True,
            "stale_provider_ids": ["old"],
            "ok": True,
            "error": None,
        }
        blocks, diag = chat_a2ui.blocks_for_tool(READ_TOOL, failed_result, "p")
        self.assertEqual(diag, [])
        failed_tables = [
            block for block in blocks
            if block.get("component") == "Table"
            and str(block.get("title") or "").startswith("上游余额与额度")
        ]
        self.assertEqual(len(failed_tables), 1)
        failed_table = failed_tables[0]
        self.assertEqual(failed_table["columns"], BALANCE_COLUMNS)
        row = failed_table["rows"][0]
        self.assertIn(ERROR_TEXT["balance_timeout"], row[2])
        self.assertEqual(row[5], new_at)
        self.assertEqual(row[3], "—")
        self.assertEqual(row[4], "—")
        self.assertNotIn("0", row[3])

        # 未触发刷新：仍保持原表格列与标题前缀
        fresh_payload = _payload([_latest_entry("fresh", fetched_at=new_at)])
        with mock.patch.object(provider_balance, "latest_balances", return_value=(200, fresh_payload)), \
                mock.patch.object(provider_balance, "query_balances") as query:
            no_refresh = chat_tools.dispatch(READ_TOOL, {})
        query.assert_not_called()
        blocks, diag = chat_a2ui.blocks_for_tool(READ_TOOL, no_refresh, "p")
        self.assertEqual(diag, [])
        fresh_tables = [
            block for block in blocks
            if block.get("component") == "Table"
            and str(block.get("title") or "").startswith("上游余额与额度")
        ]
        self.assertEqual(len(fresh_tables), 1)
        self.assertEqual(fresh_tables[0]["columns"], BALANCE_COLUMNS)

    def test_ac2_no_permission_does_not_read_snapshot_or_request_upstream(self) -> None:
        self.assertEqual(perm.READ_TOOL_ACTIONS.get(READ_TOOL), "provider_balance.read")
        matrix = perm.MATRIX_ZH["provider_balance.read"]
        for role in matrix:
            names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
            expected = perm.evaluate(role, "provider_balance.read").allowed
            self.assertEqual(READ_TOOL in names, expected, role)
        for role in perm.INTERNAL_ROLES:
            if perm.evaluate(role, "provider_balance.read").allowed:
                names = [item["function"]["name"] for item in chat_routes._tool_schemas(role)]
                self.assertIn(READ_TOOL, names, role)
        denied_roles = [role for role in matrix if not perm.evaluate(role, "provider_balance.read").allowed]
        self.assertTrue(denied_roles)
        for role in denied_roles:
            with mock.patch.object(provider_balance, "latest_balances") as latest, \
                    mock.patch.object(provider_balance, "query_balances") as query:
                denied = chat_routes.run_tool(READ_TOOL, {"provider_ids": "deepseek"}, role=role)
            self.assertFalse(denied["ok"], role)
            self.assertIn("权限", denied["error"], role)
            latest.assert_not_called()
            query.assert_not_called()


if __name__ == "__main__":
    unittest.main()
