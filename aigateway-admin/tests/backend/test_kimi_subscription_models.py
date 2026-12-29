"""议题 #351：Kimi 订阅可用模型随当前模板更新、前后端拦截与评级历史稳定。

覆盖 docs/design/351-kimi-subscription-models.md 的 AC-1 至 AC-4：
- 读接口按当前 Kimi 模板条目派生 allowed_models，并同步 model 过滤与回退快照；
- 绑定校验对 provider_id / endpoint_id 按模板侧可用集拦截并失败关闭；
- 既有订阅绑定模板新增模型不新建、不改写订阅与套餐版本；
- 评级覆盖按套餐快照与事件时模板历史并集，模板淘汰不改历史评级与历史分摊。
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server.auth.store import AuthStore
from server.pricing import service as pricing
from server.subscriptions import service as subscription_service
from server.subscriptions import templates as subscription_templates

KIMI_PRESET = "kimi-coding"
KIMI_PRODUCT_LINE = "kimi_code"
KIMI_PLAN_PRO = "kimi-code-pro"
ZHIPU_PRESET = "zhipu-coding"

HISTORY_PATH_ATTRS = (
    "DEFAULT_TEMPLATE_HISTORY_PATH",
    "DEFAULT_HISTORY_PATH",
    "TEMPLATE_HISTORY_PATH",
    "HISTORY_PATH",
    "_TEMPLATE_HISTORY_PATH",
    "_HISTORY_PATH",
)


def _base_template_document() -> dict:
    return json.loads(subscription_templates.DEFAULT_TEMPLATE_PATH.read_text(encoding="utf-8"))


def _kimi_entries(document: dict) -> list[dict]:
    return [entry for entry in document["entries"] if entry.get("preset_id") == KIMI_PRESET]


def _catalog_document(kimi_models: dict[str, list[str]] | None = None,
                      zhipu_models: list[str] | None = None) -> dict:
    document = _base_template_document()
    for entry in document["entries"]:
        if entry.get("preset_id") == KIMI_PRESET and kimi_models and entry["plan_id"] in kimi_models:
            entry["models"] = list(kimi_models[entry["plan_id"]])
        if entry.get("preset_id") == ZHIPU_PRESET and zhipu_models is not None:
            entry["models"] = list(zhipu_models)
    return document


def _history_entries(template_document: dict, effective_from: str, *,
                     plan_ids: list[str] | None = None,
                     template_version: str = "2026-12-23.2") -> list[dict]:
    entries = []
    for entry in _kimi_entries(template_document):
        if plan_ids is not None and entry["plan_id"] not in plan_ids:
            continue
        entries.append({
            "plan_id": entry["plan_id"],
            "template_version": template_version,
            "effective_from": effective_from,
            "models": list(entry["models"]),
        })
    return entries


def _history_attr_name() -> str:
    for name in HISTORY_PATH_ATTRS:
        if hasattr(subscription_templates, name):
            return name
    return HISTORY_PATH_ATTRS[0]


def _make_registry(path: str, providers: list[tuple], endpoints: list[tuple]) -> None:
    target = Path(path)
    if target.exists():
        target.unlink()
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INT, type TEXT);"
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,"
        " upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INT, enabled INT);"
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);"
    )
    for provider in providers:
        conn.execute("INSERT INTO providers VALUES (?,?,?,?,?)", provider)
    for endpoint in endpoints:
        conn.execute("INSERT INTO endpoints VALUES (?,?,?,?,?,?,?,?,?)", endpoint)
    conn.commit()
    conn.close()


def _default_providers() -> list[tuple]:
    return [
        ("kimi-coding", "Kimi Code", "KIMI_API_KEY", 1, "kimi-coding"),
        ("zhipu-coding", "智谱 Coding Plan", "ZHIPU_API_KEY", 1, "zhipu-coding"),
    ]


def _endpoint(endpoint_id: str, provider_id: str, model_name: str | None, enabled: int = 1) -> tuple:
    return (
        endpoint_id, provider_id, model_name, "openai_chat", model_name,
        "https://api.example.test/v1", "chat", 100, enabled,
    )


def _make_usage(path: str, rows: list[tuple]) -> None:
    target = Path(path)
    if target.exists():
        target.unlink()
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE usage_events (request_id TEXT PRIMARY KEY, ts TEXT, tenant_id TEXT, virtual_key_id TEXT,"
        " subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, project_source TEXT,"
        " application_id TEXT, application_source TEXT, tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT,"
        " endpoint_id TEXT, status_code INT, tokens_in INT, tokens_out INT, cached_tokens INT, usage_state TEXT,"
        " latency_ms INT, ttft_ms INT);"
    )
    conn.executemany("INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def _event(request_id: str, ts: str, model: str, endpoint_id: str, tokens_in: int, tokens_out: int, *,
           provider: str = KIMI_PRESET, org: str = "org1", project: str = "proj1", key: str = "vk1") -> tuple:
    return (
        request_id, ts, "t1", key, "person", "u1", org, "internal", project, "key", "", "", "", "",
        provider, model, endpoint_id, 200, tokens_in, tokens_out, 0, "captured", 100, None,
    )


class KimiSubscriptionTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.admin = str(self.dir / "admin.db")
        self.registry = str(self.dir / "reg.db")
        self.usage = str(self.dir / "usage.db")
        self._seq = 0
        AuthStore(self.admin).initialize()
        _make_registry(
            self.registry,
            _default_providers(),
            [
                _endpoint("kimi-ep-c", KIMI_PRESET, "kimi-k3.3-new"),
                _endpoint("kimi-ep-a", KIMI_PRESET, "kimi-k3.1-pro"),
                _endpoint("zhipu-ep", ZHIPU_PRESET, "glm-5.4"),
            ],
        )
        self.base_catalog = _base_template_document()
        self.kimi_tpl = next(entry for entry in self.base_catalog["entries"] if entry["plan_id"] == KIMI_PLAN_PRO)
        self.zhipu_tpl = next(entry for entry in self.base_catalog["entries"] if entry["preset_id"] == ZHIPU_PRESET)

    def tearDown(self):
        self.tmp.cleanup()

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    @contextlib.contextmanager
    def _template_env(self, *, catalog_doc: dict | None = None,
                      history_entries: list[dict] | None = None,
                      history_raw: str | None = None,
                      history_file: str | Path | None = None):
        catalog_path = self.dir / f"templates-{self._next_id('cat')}.json"
        if catalog_doc is not None:
            catalog_path.write_text(json.dumps(catalog_doc, ensure_ascii=False), encoding="utf-8")
        history_path = self.dir / f"history-{self._next_id('hist')}.json"
        if history_file is not None:
            history_path = Path(history_file)
        elif history_raw is not None:
            history_path.write_text(history_raw, encoding="utf-8")
        elif history_entries is not None:
            history_path.write_text(
                json.dumps({"entries": history_entries}, ensure_ascii=False), encoding="utf-8"
            )
        with mock.patch.object(subscription_templates, "DEFAULT_TEMPLATE_PATH", catalog_path), \
                mock.patch.object(subscription_templates, _history_attr_name(), history_path, create=True):
            yield catalog_path, history_path

    def _apply_ops(self, ops: list[dict], change_id: str | None = None) -> dict:
        change_id = change_id or self._next_id("c")
        doc = {"change_id": change_id, "actor": "admin", "source_ip": "127.0.0.1", "reason": "test", "ops": ops}
        if ops and str(ops[0].get("op") or "").startswith(("subscription_binding.", "subscription_cost.")):
            code, report, detail = subscription_service.plan_change(ops, change_id, self.admin, self.registry)
            self.assertEqual(code, 0, (report, detail))
            code, report, detail = subscription_service.apply_change(doc, self.admin, self.registry, self.usage)
            self.assertEqual(code, 0, (report, detail))
            return report
        code, report, detail = pricing.plan_price_change(ops, change_id, self.admin, self.registry)
        self.assertEqual(code, 0, (report, detail))
        code, report, detail = pricing.apply_price_change(doc, self.admin, self.registry)
        self.assertEqual(code, 0, (report, detail))
        return report

    def _publish_plan(self, *, plan_id: str = KIMI_PLAN_PRO, allowed_models: list[str] | None = None,
                      credit_charge: dict | None = None, preset_id: str = KIMI_PRESET) -> None:
        if preset_id == ZHIPU_PRESET:
            tpl = self.zhipu_tpl
        else:
            tpl = next(entry for entry in self.base_catalog["entries"] if entry["plan_id"] == plan_id)
        rate_limits = dict(tpl["rate_limits_json"])
        if allowed_models is not None:
            rate_limits["allowed_models"] = list(allowed_models)
        charge = dict(credit_charge) if credit_charge is not None else dict(tpl["credit_charge_json"])
        op = {
            "op": "billing_plan.publish", "id": tpl["plan_id"], "provider_id": preset_id,
            "product_line": tpl["product_line"], "name": tpl["name"], "tier": tpl["tier"],
            "currency": tpl["currency"], "effective_from": "2026-11-01T00:00:00Z",
            "price_json": tpl["price_json"], "quotas_json": tpl["quotas_json"],
            "credit_charge_json": charge, "rate_limits_json": rate_limits,
            "overage_json": tpl["overage_json"], "eligibility_json": tpl["eligibility_json"], "note": tpl["note"],
        }
        self._apply_ops([op])

    def _create_holding(self, *, holding_id: str = "sub-kimi-existing", plan_id: str = KIMI_PLAN_PRO,
                        plan_version: int = 1, provider_id: str = KIMI_PRESET,
                        starts_at: str = "2026-11-01T00:00:00Z", ends_at: str | None = None,
                        paid_amount_micros: int = 199000000, currency: str = "CNY") -> None:
        op = {
            "op": "billing_plan_holding.upsert", "id": holding_id, "provider_id": provider_id,
            "plan_id": plan_id, "plan_version": plan_version, "provider_account_ref": "acct-1",
            "starts_at": starts_at, "ends_at": ends_at, "paid_amount_micros": paid_amount_micros,
            "auto_renew": True, "status": "active", "note": "",
        }
        self._apply_ops([op])

    def _bind(self, holding_id: str, scope_kind: str, scope_value: str) -> dict:
        op = {
            "op": "subscription_binding.upsert", "holding_id": holding_id,
            "scope_kind": scope_kind, "scope_value": scope_value,
        }
        return self._apply_ops([op])

    def _snapshot_admin_rows(self) -> dict[str, list[dict]]:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                "billing_plans": "SELECT * FROM billing_plans ORDER BY id, version",
                "billing_plan_holdings": "SELECT * FROM billing_plan_holdings ORDER BY id",
                "subscription_bindings": "SELECT * FROM subscription_bindings ORDER BY holding_id, scope_kind, scope_value",
            }
            return {name: [dict(row) for row in conn.execute(sql).fetchall()] for name, sql in tables.items()}
        finally:
            conn.close()


class KimiSubscriptionModelReadTests(KimiSubscriptionTestBase):
    def test_kimi_subscription_allowed_models_follow_current_template_and_model_filter(self):
        """AC-1：Kimi 订阅返回当前模板条目 models，model 过滤同步生效且 plan_version 不变。"""
        template_models = ["kimi-k3.1-pro", "k3.2-flash", "kimi-k3.3-new"]
        catalog = _catalog_document({KIMI_PLAN_PRO: template_models})
        self._publish_plan(allowed_models=["kimi-k3.1-pro", "k3-old-b"])
        self._create_holding()
        with self._template_env(catalog_doc=catalog):
            rows = subscription_service.list_subscriptions(
                self.admin, self.registry, preset_id=KIMI_PRESET
            )
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["id"], "sub-kimi-existing")
            self.assertEqual(row["plan_id"], KIMI_PLAN_PRO)
            self.assertEqual(row["plan_version"], 1)
            self.assertEqual(row["allowed_models"], template_models)
            self.assertIn("kimi-k3.3-new", row["allowed_models"])
            self.assertNotIn("k3-old-b", row["allowed_models"])

            by_new = subscription_service.list_subscriptions(
                self.admin, self.registry, preset_id=KIMI_PRESET, model="kimi-k3.3-new"
            )
            self.assertEqual([item["id"] for item in by_new], ["sub-kimi-existing"])
            by_old = subscription_service.list_subscriptions(
                self.admin, self.registry, preset_id=KIMI_PRESET, model="k3-old-b"
            )
            self.assertEqual(by_old, [])
            detail = subscription_service.get_subscription(
                self.admin, self.registry, "sub-kimi-existing"
            )
            self.assertIsNotNone(detail)
            self.assertEqual(detail["allowed_models"], template_models)
            self.assertEqual(detail["plan_version"], 1)

    def test_kimi_subscription_falls_back_to_plan_snapshot_when_template_unavailable(self):
        """AC-1：模板目录不可读或匹配不到 Kimi 条目时回退套餐版本快照，不报读取失败。"""
        self._publish_plan(allowed_models=["kimi-k3.1-pro", "k3-old-b"])
        self._create_holding()
        # 模板目录缺失
        missing_catalog = self.dir / "missing-templates.json"
        with mock.patch.object(subscription_templates, "DEFAULT_TEMPLATE_PATH", missing_catalog):
            rows = subscription_service.list_subscriptions(self.admin, self.registry, preset_id=KIMI_PRESET)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["allowed_models"], ["kimi-k3.1-pro", "k3-old-b"])
        # 合法模板目录但没有 Kimi 条目
        no_kimi = _base_template_document()
        no_kimi["entries"] = [entry for entry in no_kimi["entries"] if entry.get("preset_id") != KIMI_PRESET]
        with self._template_env(catalog_doc=no_kimi):
            rows = subscription_service.list_subscriptions(self.admin, self.registry, preset_id=KIMI_PRESET)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["allowed_models"], ["kimi-k3.1-pro", "k3-old-b"])

    def test_non_kimi_subscription_keeps_plan_snapshot_allowed_models(self):
        """AC-4：非 Kimi 订阅仍按套餐版本快照展示 allowed_models。"""
        catalog = _catalog_document(zhipu_models=["glm-new-in-template"])
        self._publish_plan(plan_id=self.zhipu_tpl["plan_id"], allowed_models=["glm-5.4"], preset_id=ZHIPU_PRESET)
        self._create_holding(holding_id="sub-zhipu", plan_id=self.zhipu_tpl["plan_id"],
                             provider_id=ZHIPU_PRESET, paid_amount_micros=self.zhipu_tpl["price_json"]["price_micros"],
                             currency=self.zhipu_tpl["currency"])
        with self._template_env(catalog_doc=catalog):
            rows = subscription_service.list_subscriptions(self.admin, self.registry, preset_id=ZHIPU_PRESET)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["allowed_models"], ["glm-5.4"])
            self.assertNotIn("glm-new-in-template", rows[0]["allowed_models"])


class KimiSubscriptionBindingTests(KimiSubscriptionTestBase):
    def test_kimi_binding_accepts_template_new_model_and_validates_scope_kinds(self):
        """AC-2/AC-3：模板新增模型可通过 provider_id / endpoint_id 绑定，含停用线路按范围内模型放行。"""
        catalog = _catalog_document({KIMI_PLAN_PRO: ["kimi-k3.1-pro", "kimi-k3.3-new"]})
        _make_registry(
            self.registry,
            _default_providers(),
            [
                _endpoint("kimi-ep-new", KIMI_PRESET, "kimi-k3.3-new", enabled=1),
                _endpoint("kimi-ep-new-off", KIMI_PRESET, "kimi-k3.3-new", enabled=0),
            ],
        )
        self._publish_plan(allowed_models=["kimi-k3.1-pro"])
        self._create_holding()
        with self._template_env(catalog_doc=catalog):
            report = self._bind("sub-kimi-existing", "provider_id", KIMI_PRESET)
            self.assertTrue(report["ok"], report)
            self._bind("sub-kimi-existing", "endpoint_id", "kimi-ep-new")
            rows = subscription_service.list_subscriptions(self.admin, self.registry, preset_id=KIMI_PRESET)
            self.assertIn("kimi-k3.3-new", rows[0]["allowed_models"])
            self.assertEqual(rows[0]["plan_version"], 1)

    def test_kimi_binding_rejects_out_of_range_and_fail_closed_cases(self):
        """AC-2：越界模型、provider/endpoint 缺失、无线路、缺 model_name 均失败关闭拒绝。"""
        catalog = _catalog_document({KIMI_PLAN_PRO: ["kimi-k3.1-pro", "kimi-k3.3-new"]})
        self._publish_plan(allowed_models=["kimi-k3.1-pro"])
        self._create_holding()

        with self._template_env(catalog_doc=catalog):
            # 未知模型 / 淘汰模型
            _make_registry(self.registry, _default_providers(), [
                _endpoint("kimi-ep-new", KIMI_PRESET, "kimi-k3.3-new"),
                _endpoint("kimi-ep-old", KIMI_PRESET, "k3-old-b", enabled=0),
                _endpoint("kimi-ep-nomodel", "kimi-nomodel", None),
                _endpoint("zhipu-ep", ZHIPU_PRESET, "glm-5.4"),
            ])
            code, report, _ = subscription_service.plan_change(
                [{"op": "subscription_binding.upsert", "holding_id": "sub-kimi-existing",
                  "scope_kind": "provider_id", "scope_value": KIMI_PRESET}],
                self._next_id("plan-old"), self.admin, self.registry,
            )
            self.assertEqual(code, 2, report)
            self.assertFalse(report["ok"])
            self.assertTrue(any("k3-old-b" in err for err in report["errors"]), report)
            code, report, _ = subscription_service.plan_change(
                [{"op": "subscription_binding.upsert", "holding_id": "sub-kimi-existing",
                  "scope_kind": "endpoint_id", "scope_value": "kimi-ep-old"}],
                self._next_id("plan-old-ep"), self.admin, self.registry,
            )
            self.assertEqual(code, 2, report)
            self.assertTrue(any("k3-old-b" in err for err in report["errors"]), report)
            code, report, _ = subscription_service.apply_change(
                {"change_id": self._next_id("apply-old"), "actor": "admin", "source_ip": "127.0.0.1",
                 "reason": "test", "ops": [{"op": "subscription_binding.upsert",
                   "holding_id": "sub-kimi-existing", "scope_kind": "provider_id", "scope_value": KIMI_PRESET}]},
                self.admin, self.registry, self.usage,
            )
            self.assertEqual(code, 2, report)
            self.assertTrue(any("k3-old-b" in err for err in report["errors"]), report)

            # 没有线路的 provider
            code, report, _ = subscription_service.plan_change(
                [{"op": "subscription_binding.upsert", "holding_id": "sub-kimi-existing",
                  "scope_kind": "provider_id", "scope_value": "kimi-nomodel"}],
                self._next_id("plan-noline"), self.admin, self.registry,
            )
            self.assertEqual(code, 2, report)
            # model_name 缺失
            _make_registry(self.registry, _default_providers(), [
                _endpoint("kimi-ep-blank", "kimi-blank", ""),
            ])
            code, report, _ = subscription_service.plan_change(
                [{"op": "subscription_binding.upsert", "holding_id": "sub-kimi-existing",
                  "scope_kind": "provider_id", "scope_value": "kimi-blank"}],
                self._next_id("plan-blank"), self.admin, self.registry,
            )
            self.assertEqual(code, 2, report)
            # provider / endpoint 不存在
            code, report, _ = subscription_service.plan_change(
                [{"op": "subscription_binding.upsert", "holding_id": "sub-kimi-existing",
                  "scope_kind": "provider_id", "scope_value": "kimi-missing"}],
                self._next_id("plan-missing"), self.admin, self.registry,
            )
            self.assertEqual(code, 2, report)
            code, report, _ = subscription_service.plan_change(
                [{"op": "subscription_binding.upsert", "holding_id": "sub-kimi-existing",
                  "scope_kind": "endpoint_id", "scope_value": "kimi-ep-missing"}],
                self._next_id("plan-ep-missing"), self.admin, self.registry,
            )
            self.assertEqual(code, 2, report)

        # 登记库不可读也失败关闭
        garbage = self.dir / "broken-registry.db"
        garbage.write_bytes(b"not-a-sqlite-database-SENTINEL")
        with self._template_env(catalog_doc=catalog):
            code, report, _ = subscription_service.plan_change(
                [{"op": "subscription_binding.upsert", "holding_id": "sub-kimi-existing",
                  "scope_kind": "provider_id", "scope_value": KIMI_PRESET}],
                self._next_id("plan-broken"), self.admin, str(garbage),
            )
            self.assertEqual(code, 2, report)
            self.assertFalse(report["ok"])

    def test_kimi_binding_empty_set_fails_closed_and_wildcard_allows(self):
        """AC-2：空可用集且无 * 拒绝绑定；回退快照显式含 * 才表示不限。"""
        self._publish_plan(allowed_models=[])
        self._create_holding()
        _make_registry(self.registry, _default_providers(), [_endpoint("kimi-ep-new", KIMI_PRESET, "kimi-k3.3-new")])
        missing_catalog = self.dir / "missing-templates.json"
        missing_history = self.dir / "missing-history.json"
        with mock.patch.object(subscription_templates, "DEFAULT_TEMPLATE_PATH", missing_catalog), \
                mock.patch.object(subscription_templates, _history_attr_name(), missing_history, create=True):
            code, report, _ = subscription_service.plan_change(
                [{"op": "subscription_binding.upsert", "holding_id": "sub-kimi-existing",
                  "scope_kind": "provider_id", "scope_value": KIMI_PRESET}],
                self._next_id("plan-empty"), self.admin, self.registry,
            )
            self.assertEqual(code, 2, report)

        holding_id = "sub-kimi-wildcard"
        plan_id = "kimi-code-pro"
        # 再发布一个含 * 的版本并让订阅引用它
        tpl = self.kimi_tpl
        op = {
            "op": "billing_plan.publish", "id": plan_id, "provider_id": KIMI_PRESET,
            "product_line": tpl["product_line"], "name": tpl["name"], "tier": tpl["tier"],
            "currency": tpl["currency"], "effective_from": "2026-11-02T00:00:00Z",
            "price_json": tpl["price_json"], "quotas_json": tpl["quotas_json"],
            "credit_charge_json": tpl["credit_charge_json"],
            "rate_limits_json": {**tpl["rate_limits_json"], "allowed_models": ["*"]},
            "overage_json": tpl["overage_json"], "eligibility_json": tpl["eligibility_json"], "note": tpl["note"],
        }
        self._apply_ops([op])
        self._create_holding(holding_id=holding_id, plan_version=2)
        with mock.patch.object(subscription_templates, "DEFAULT_TEMPLATE_PATH", missing_catalog), \
                mock.patch.object(subscription_templates, _history_attr_name(), missing_history, create=True):
            self._bind(holding_id, "provider_id", KIMI_PRESET)

    def test_non_kimi_binding_keeps_existing_behavior(self):
        """AC-4：非 Kimi 订阅绑定不做模板模型校验。"""
        catalog = _catalog_document(kimi_models={KIMI_PLAN_PRO: ["kimi-k3.1-pro"]})
        self._publish_plan(plan_id=self.zhipu_tpl["plan_id"], allowed_models=["glm-5.4"], preset_id=ZHIPU_PRESET)
        self._create_holding(holding_id="sub-zhipu", plan_id=self.zhipu_tpl["plan_id"],
                             provider_id=ZHIPU_PRESET, paid_amount_micros=self.zhipu_tpl["price_json"]["price_micros"],
                             currency=self.zhipu_tpl["currency"])
        _make_registry(self.registry, _default_providers(), [
            _endpoint("zhipu-other", ZHIPU_PRESET, "glm-not-in-snapshot"),
        ])
        with self._template_env(catalog_doc=catalog):
            report = self._bind("sub-zhipu", "provider_id", ZHIPU_PRESET)
            self.assertTrue(report["ok"], report)

    def test_existing_subscription_binding_new_model_keeps_subscription_and_plan_rows(self):
        """AC-3：既有订阅选模板新增模型绑定成功，只新增绑定，不改套餐版本与订阅行。"""
        catalog = _catalog_document({KIMI_PLAN_PRO: ["kimi-k3.1-pro", "kimi-k3.3-new"]})
        self._publish_plan(allowed_models=["kimi-k3.1-pro"])
        self._create_holding()
        _make_registry(self.registry, _default_providers(), [
            _endpoint("kimi-new-model-chat", "kimi-new", "kimi-k3.3-new"),
        ])
        before = self._snapshot_admin_rows()
        with self._template_env(catalog_doc=catalog):
            report = self._bind("sub-kimi-existing", "provider_id", "kimi-new")
            self.assertTrue(report["ok"], report)
            self.assertEqual([item["op"] for item in report["changes"]], ["subscription_binding.upsert"])
            subs = subscription_service.list_subscriptions(self.admin, self.registry, preset_id=KIMI_PRESET)
            self.assertEqual(len(subs), 1)
            self.assertEqual(subs[0]["plan_version"], 1)
            self.assertIn("kimi-k3.3-new", subs[0]["allowed_models"])
        after = self._snapshot_admin_rows()
        self.assertEqual(after["billing_plans"], before["billing_plans"], "不得发布或改写套餐版本")
        self.assertEqual(after["billing_plan_holdings"], before["billing_plan_holdings"], "不得新建或改写订阅")
        self.assertEqual(len(after["subscription_bindings"]), len(before["subscription_bindings"]) + 1)
        added = [
            row for row in after["subscription_bindings"]
            if (row["holding_id"], row["scope_kind"], row["scope_value"])
            == ("sub-kimi-existing", "provider_id", "kimi-new")
        ]
        self.assertEqual(len(added), 1)


class KimiRatingAndHistoryTests(KimiSubscriptionTestBase):
    def _seed_kimi(self, *, allowed_models: list[str], credit_charge: dict | None = None,
                   catalog_doc: dict):
        """建既有订阅与 provider_id 绑定。

        设计（7f81d1c5）要求 Kimi 的 provider_id 绑定校验读取登记库内该 provider
        全部线路（含停用）的 model_name，全部须在模板侧可用集内。默认登记库的
        kimi-coding 线路含 kimi-k3.1-pro 与 kimi-k3.3-new，因此建绑定时必须在
        含新增模型的模板环境下进行，不能压在默认官方模板（不含 kimi-k3.3-new）上。
        """
        self._publish_plan(allowed_models=allowed_models, credit_charge=credit_charge)
        self._create_holding()
        with self._template_env(catalog_doc=catalog_doc):
            self._bind("sub-kimi-existing", "provider_id", KIMI_PRESET)

    def test_new_template_model_is_rated_and_included_in_allocation(self):
        """AC-4：模板新增模型在模板版本生效后按原套餐系数评级并进入分摊，订阅与套餐版本不变。"""
        template_models = ["kimi-k3.1-pro", "kimi-k3.3-new"]
        catalog = _catalog_document({KIMI_PLAN_PRO: template_models})
        history = _history_entries(catalog, "2026-12-20T00:00:00Z", template_version="2026-12-29.1")
        self._seed_kimi(allowed_models=["kimi-k3.1-pro"], credit_charge={"mode": "coefficient", "coefficient": "2"},
                        catalog_doc=catalog)
        _make_usage(self.usage, [
            _event("r-c", "2026-12-25T00:00:00Z", "kimi-k3.3-new", "kimi-ep-c", 1000, 200),
            _event("r-a", "2026-12-25T01:00:00Z", "kimi-k3.1-pro", "kimi-ep-a", 300, 100),
        ])
        before = self._snapshot_admin_rows()
        with self._template_env(catalog_doc=catalog, history_entries=history):
            alloc = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-12", "model")
            lines = {line["model"]: line for line in alloc["lines"]}
            self.assertIn("kimi-k3.3-new", lines, "模板新增模型应出现在分摊结果")
            new_line = lines["kimi-k3.3-new"]
            self.assertEqual(new_line["tokens_total"], 1200)
            self.assertEqual(new_line["weight_value"], 2400, "按原套餐版本系数 2 评级")
            self.assertGreater(new_line["amount_micros"], 0)
            self.assertNotIn("model_not_covered", [item["reason"] for item in alloc["summary"].get("unrated", [])])
            self.assertEqual(alloc["summary"]["currency_totals"][0]["tokens_total"], 1600)
            self.assertEqual(alloc["summary"]["currency_totals"][0]["allocated_micros"], 199000000)

            draft = subscription_service.run_allocation_draft(
                self.admin, self.usage, self.registry, "2026-12", "admin"
            )
            self.assertTrue(any(line["model"] == "kimi-k3.3-new" for line in draft["lines"]))
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            daily = [dict(row) for row in conn.execute(
                "SELECT model, rating_status, unrated_reason, weight_value FROM subscription_usage_daily"
                " WHERE period_day LIKE '2026-12-%' AND model = 'kimi-k3.3-new'"
            ).fetchall()]
            self.assertEqual(len(daily), 1)
            self.assertEqual(daily[0]["rating_status"], "rated")
            self.assertIsNone(daily[0]["unrated_reason"])
            self.assertEqual(daily[0]["weight_value"], 2400)
            lines = [dict(row) for row in conn.execute(
                "SELECT model, amount_micros, weight_value FROM cost_allocation_lines"
                " WHERE period = '2026-12' AND model = 'kimi-k3.3-new'"
            ).fetchall()]
            self.assertTrue(lines)
            self.assertGreater(lines[0]["amount_micros"], 0)
        finally:
            conn.close()
        after = self._snapshot_admin_rows()
        self.assertEqual(after["billing_plans"], before["billing_plans"])
        self.assertEqual(after["billing_plan_holdings"], before["billing_plan_holdings"])
        self.assertEqual(after["subscription_bindings"], before["subscription_bindings"])

    def test_template_removal_keeps_history_rating_and_allocation_unchanged(self):
        """AC-4：模板淘汰模型后旧事件评级与历史分摊不变，淘汰后新事件按快照并集判定。"""
        template_v1 = _catalog_document({KIMI_PLAN_PRO: ["kimi-k3.1-pro", "k3-old-b"]})
        history_v1 = _history_entries(template_v1, "2026-12-20T00:00:00Z", template_version="2026-12-23.2")
        # 建绑定时默认登记库 kimi-coding 的线路模型（kimi-k3.1-pro、kimi-k3.3-new）都在模板侧可用集内；
        # 之后模板演变为 template_v1 / template_v2，既有绑定不被改写。
        seed_catalog = _catalog_document({KIMI_PLAN_PRO: ["kimi-k3.1-pro", "kimi-k3.3-new"]})
        self._seed_kimi(allowed_models=["kimi-k3.1-pro"], credit_charge={"mode": "coefficient", "coefficient": "1"},
                        catalog_doc=seed_catalog)
        _make_usage(self.usage, [
            _event("r-pre", "2026-11-25T00:00:00Z", "k3-old-b", "kimi-ep-old", 100, 20),
            _event("r-b", "2026-12-22T00:00:00Z", "k3-old-b", "kimi-ep-old", 1000, 200),
            _event("r-a", "2026-12-22T01:00:00Z", "kimi-k3.1-pro", "kimi-ep-a", 400, 0),
        ])
        with self._template_env(catalog_doc=template_v1, history_entries=history_v1):
            dec_before = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-12", "model")
            nov_before = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-11", "model")
            b_lines = [line for line in dec_before["all_lines"] if line["model"] == "k3-old-b"]
            self.assertEqual(len(b_lines), 1, "事件时模板版本应覆盖旧模型")
            b_line = b_lines[0]
            self.assertEqual(b_line["weight_value"], 1200, "事件时模板版本覆盖旧模型")
            self.assertEqual(
                [item["reason"] for item in nov_before["summary"]["unrated"]], ["model_not_covered"],
                "早于首条历史 effective_from 只按套餐快照，未被快照覆盖则未评级",
            )
            subscription_service.run_allocation_draft(self.admin, self.usage, self.registry, "2026-12", "admin")
            subscription_service.run_allocation_draft(self.admin, self.usage, self.registry, "2026-11", "admin")
            stored_before = self._stored_rows("2026-12", "2026-11")

        template_v2 = _catalog_document({KIMI_PLAN_PRO: ["kimi-k3.3-new"]})
        history_v2 = history_v1 + _history_entries(
            template_v2, "2026-12-28T00:00:00Z", plan_ids=[KIMI_PLAN_PRO], template_version="2026-12-29.1",
        )
        _make_usage(self.usage, [
            _event("r-pre", "2026-11-25T00:00:00Z", "k3-old-b", "kimi-ep-old", 100, 20),
            _event("r-b", "2026-12-22T00:00:00Z", "k3-old-b", "kimi-ep-old", 1000, 200),
            _event("r-a", "2026-12-22T01:00:00Z", "kimi-k3.1-pro", "kimi-ep-a", 400, 0),
            # 淘汰后新事件：B 不在快照也不在新模板版本；A 只靠快照并集；C 靠新模板版本
            _event("r-b-after", "2027-01-02T00:00:00Z", "k3-old-b", "kimi-ep-old", 50, 10),
            _event("r-a-after", "2027-01-02T01:00:00Z", "kimi-k3.1-pro", "kimi-ep-a", 60, 0),
            _event("r-c-after", "2027-01-02T02:00:00Z", "kimi-k3.3-new", "kimi-ep-c", 70, 0),
        ])
        with self._template_env(catalog_doc=template_v2, history_entries=history_v2):
            dec_after = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-12", "model")
            nov_after = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-11", "model")
            self.assertEqual(
                [(l["model"], l["weight_value"], l["amount_micros"], l["tokens_total"]) for l in dec_after["all_lines"]],
                [(l["model"], l["weight_value"], l["amount_micros"], l["tokens_total"]) for l in dec_before["all_lines"]],
                "模板淘汰后 2026-12 历史评级与分摊行不变",
            )
            self.assertEqual(dec_after["summary"]["unrated"], dec_before["summary"]["unrated"])
            self.assertEqual(
                [(l["model"], l["weight_value"], l["amount_micros"], l["tokens_total"]) for l in nov_after["all_lines"]],
                [(l["model"], l["weight_value"], l["amount_micros"], l["tokens_total"]) for l in nov_before["all_lines"]],
                "上线前历史事件不变",
            )
            self.assertEqual(nov_after["summary"]["unrated"], nov_before["summary"]["unrated"])

            jan = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2027-01", "model")
            jan_lines = {line["model"]: line for line in jan["all_lines"]}
            self.assertIn("kimi-k3.1-pro", jan_lines, "快照覆盖模型即使模板淘汰仍可评级")
            self.assertIn("kimi-k3.3-new", jan_lines, "淘汰后新事件的新模板新增模型可评级")
            self.assertNotIn("k3-old-b", jan_lines, "淘汰后新事件若快照也未覆盖则未评级")
            self.assertIn("model_not_covered", [item["reason"] for item in jan["summary"]["unrated"]])

            subscription_service.run_allocation_draft(self.admin, self.usage, self.registry, "2026-12", "admin")
            subscription_service.run_allocation_draft(self.admin, self.usage, self.registry, "2026-11", "admin")
            stored_after = self._stored_rows("2026-12", "2026-11")
            self.assertEqual(stored_after, stored_before, "重跑草稿历史行同值")

    def test_current_template_mismatch_uses_recorded_history_for_rating(self):
        """AC-4：当前模板与历史最新条目不一致时仍按历史已记录版本判定。"""
        history_catalog = _catalog_document({KIMI_PLAN_PRO: ["kimi-k3.1-pro", "k3-old-b"]})
        history = _history_entries(history_catalog, "2026-12-20T00:00:00Z", template_version="2026-12-23.2")
        current_catalog = _catalog_document({KIMI_PLAN_PRO: ["kimi-k3.1-pro", "kimi-k3.3-new"]})
        self._seed_kimi(allowed_models=["kimi-k3.1-pro"], catalog_doc=current_catalog)
        _make_usage(self.usage, [
            _event("r-b", "2026-12-22T00:00:00Z", "k3-old-b", "kimi-ep-old", 500, 100),
            _event("r-c", "2026-12-22T01:00:00Z", "kimi-k3.3-new", "kimi-ep-c", 500, 100),
        ])
        with self._template_env(catalog_doc=current_catalog, history_entries=history):
            alloc = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-12", "model")
            rated_models = {line["model"] for line in alloc["all_lines"]}
            self.assertIn("k3-old-b", rated_models, "按历史条目已记录模型覆盖，不随当前模板变化")
            self.assertNotIn("kimi-k3.3-new", rated_models, "当前模板新增但历史未记录的模型不改写历史判定")

    def test_history_missing_or_corrupt_falls_back_to_plan_snapshot(self):
        """AC-4：历史文件缺失、损坏或时间乱序时回退仅套餐版本快照，不报读取失败。"""
        catalog = _catalog_document({KIMI_PLAN_PRO: ["kimi-k3.1-pro", "kimi-k3.3-new"]})
        self._seed_kimi(allowed_models=["kimi-k3.1-pro"], catalog_doc=catalog)
        _make_usage(self.usage, [
            _event("r-c", "2026-12-25T00:00:00Z", "kimi-k3.3-new", "kimi-ep-c", 500, 100),
            _event("r-a", "2026-12-25T01:00:00Z", "kimi-k3.1-pro", "kimi-ep-a", 100, 50),
        ])
        missing = self.dir / "missing-history.json"
        out_of_order = [
            {"plan_id": KIMI_PLAN_PRO, "template_version": "v2", "effective_from": "2026-12-26T00:00:00Z",
             "models": ["kimi-k3.1-pro", "kimi-k3.3-new"]},
            {"plan_id": KIMI_PLAN_PRO, "template_version": "v1", "effective_from": "2026-12-20T00:00:00Z",
             "models": ["kimi-k3.1-pro", "kimi-k3.3-new"]},
        ]
        cases = [
            ("missing", None, None),
            ("bad-json", "{not-json", None),
            ("bad-shape", json.dumps({"entries": "not-a-list"}), None),
            ("out-of-order", None, out_of_order),
        ]
        for name, raw, entries in cases:
            with self.subTest(case=name):
                with self._template_env(
                    catalog_doc=catalog,
                    history_raw=raw,
                    history_entries=entries,
                    history_file=missing if name == "missing" else None,
                ):
                    alloc = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-12", "model")
                    lines = {line["model"]: line for line in alloc["all_lines"]}
                    self.assertIn("kimi-k3.1-pro", lines)
                    self.assertNotIn("kimi-k3.3-new", lines)
                    self.assertIn("model_not_covered", [item["reason"] for item in alloc["summary"]["unrated"]])

    def test_non_kimi_rating_stays_plan_snapshot_only(self):
        """AC-4：非 Kimi 订阅评级仍只用套餐版本快照，不读模板或历史。"""
        catalog = _catalog_document(zhipu_models=["glm-new-in-template"])
        self._publish_plan(plan_id=self.zhipu_tpl["plan_id"], allowed_models=["glm-5.4"], preset_id=ZHIPU_PRESET)
        self._create_holding(
            holding_id="sub-zhipu", plan_id=self.zhipu_tpl["plan_id"], provider_id=ZHIPU_PRESET,
            paid_amount_micros=self.zhipu_tpl["price_json"]["price_micros"], currency=self.zhipu_tpl["currency"],
        )
        self._bind("sub-zhipu", "provider_id", ZHIPU_PRESET)
        _make_usage(self.usage, [
            _event("r-z-new", "2026-12-25T00:00:00Z", "glm-new-in-template", "zhipu-ep", 100, 20,
                   provider=ZHIPU_PRESET),
            _event("r-z-old", "2026-12-25T01:00:00Z", "glm-5.4", "zhipu-ep", 200, 0, provider=ZHIPU_PRESET),
        ])
        history = _history_entries(catalog, "2026-12-20T00:00:00Z")
        with self._template_env(catalog_doc=catalog, history_entries=history):
            alloc = subscription_service.read_allocation(self.admin, self.usage, self.registry, "2026-12", "model")
            lines = {line["model"]: line for line in alloc["all_lines"]}
            self.assertIn("glm-5.4", lines)
            self.assertNotIn("glm-new-in-template", lines)
            self.assertIn("model_not_covered", [item["reason"] for item in alloc["summary"]["unrated"]])

    def _stored_rows(self, *periods: str) -> dict:
        conn = sqlite3.connect(self.admin)
        conn.row_factory = sqlite3.Row
        try:
            placeholders = ",".join("?" for _ in periods)
            daily = [
                dict(row) for row in conn.execute(
                    "SELECT period_day, holding_id, plan_id, plan_version, provider_id, org_id, project_id,"
                    " application_id, tool_id, virtual_key_id, model, event_count, tokens_in, tokens_out,"
                    " cached_tokens, credits_consumed, weight_value, weight_basis, rating_status,"
                    " unrated_reason, trace_json FROM subscription_usage_daily"
                    f" WHERE substr(period_day, 1, 7) IN ({placeholders}) ORDER BY period_day, holding_id, model",
                    periods,
                ).fetchall()
            ]
            lines = [
                dict(row) for row in conn.execute(
                    "SELECT period, bill_id, holding_id, provider_id, currency, org_id, project_id,"
                    " application_id, tool_id, virtual_key_id, model, weight_value, weight_basis,"
                    " credits_consumed, tokens_in, tokens_out, tokens_total, event_count, amount_micros,"
                    " reference_unit_price_micros, unallocated, unallocated_reason, trace_json"
                    " FROM cost_allocation_lines"
                    f" WHERE period IN ({placeholders}) ORDER BY period, id",
                    periods,
                ).fetchall()
            ]
            runs = [
                dict(row) for row in conn.execute(
                    "SELECT period, status, rule_version, summary_json FROM cost_allocation_runs"
                    f" WHERE period IN ({placeholders}) ORDER BY period, id",
                    periods,
                ).fetchall()
            ]
            return {"daily": daily, "lines": lines, "runs": runs}
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
