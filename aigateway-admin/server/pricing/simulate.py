"""试算接口服务（V1.2 WP0）：POST /api/pricing/simulate 的只读求值管线。

- 只读管理库 ADMIN_DB v5；不写库、不写审计、不调用网关二进制。
- 版本选择（基础价与规则）与时段判断统一使用事件时间(ts)；ts 缺省取当前 UTC 时刻。
- 缺失价格或缺少覆盖组件返回 status=unpriced（total_micros=None，不按 0 处理）。
- 非法请求 / 非法规则 / 坏表达式一律 422 失败关闭；管理库不可用 503。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from server.pricing import billing_plans as billing_plans
from server.pricing import credit_packs as credit_packs
from server.pricing import service as pricing
from server.pricing import engine as engine
from server.pricing import fees as fees

_MAX_METERS = 64
_MAX_USAGE_VALUE = engine.MAX_USAGE_VALUE
_METER_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_REQUEST_KEYS = {
    "provider_id", "model", "native_format", "ts", "usage", "context",
    "rule", "rule_id", "rule_version", "base_price_id", "currency",
    "fee_id", "fee_version", "fee_basis_micros",
    "credits_needed", "wallet_id",
    "plan_holding_id", "plan_window_used",
}
RULE_COLUMNS = (
    "id", "version", "provider_id", "model", "native_format", "currency",
    "effective_from", "effective_to", "base_price_id", "pricing_model_type",
    "rule_json", "note", "created_at", "change_id",
)


class SimulateError(Exception):
    def __init__(self, code: str, status: int, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.status = status
        self.detail = detail


def _bad_request(detail: str) -> SimulateError:
    return SimulateError("invalid_simulate_request", 422, detail)


def _config_error(detail: str) -> SimulateError:
    return SimulateError("pricing_config_invalid", 422, detail)


def _unix_from_iso(value: Any) -> int | None:
    normalized = pricing.normalize_price_time(value)
    if normalized is None:
        return None
    # normalize_price_time 返回 YYYY-MM-DDTHH:MM:SSZ
    from datetime import datetime, timezone

    try:
        return int(datetime.strptime(normalized, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


def _connect_readonly(admin_db: str | None) -> sqlite3.Connection:
    if not admin_db or not Path(admin_db).exists():
        raise SimulateError("pricing_not_ready", 503, "管理库没有配置或文件不存在，无法试算。")
    try:
        conn = sqlite3.connect(f"file:{admin_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error as exc:
        raise SimulateError("pricing_store_unavailable", 503, "管理库打不开：" + type(exc).__name__) from exc
    return conn


def _require_pricing_tables(
    conn: sqlite3.Connection,
    registry_db: str | None,
    *,
    need_fees: bool = False,
    need_packs: bool = False,
    need_ledger: bool = False,
    need_plans: bool = False,
    need_holdings: bool = False,
) -> None:
    price_cols = pricing._table_columns(conn, "model_prices")
    if not set(pricing.PRICE_COLUMNS).issubset(price_cols):
        raise SimulateError("pricing_not_ready", 503, "管理库还没有价格表（model_prices），请确认管理库已升级到 v5。")
    rule_cols = pricing._table_columns(conn, "price_rules")
    if not set(RULE_COLUMNS).issubset(rule_cols):
        raise SimulateError("pricing_not_ready", 503, "管理库还没有计价规则表（price_rules），请确认管理库已升级到 v5。")
    if need_fees:
        fee_cols = pricing._table_columns(conn, "provider_fees")
        if not set(pricing.FEE_COLUMNS).issubset(fee_cols):
            raise SimulateError("pricing_not_ready", 503, "管理库还没有平台费表（provider_fees），请确认管理库已升级到 v5。")
    if need_packs:
        pack_cols = pricing._table_columns(conn, "provider_credit_packs")
        if not set(pricing.PACK_COLUMNS).issubset(pack_cols):
            raise SimulateError("pricing_not_ready", 503, "管理库还没有积分包表（provider_credit_packs），请确认管理库已升级到 v5。")
    if need_ledger:
        ledger_cols = pricing._table_columns(conn, "provider_credit_ledger")
        if not set(pricing.LEDGER_COLUMNS).issubset(ledger_cols):
            raise SimulateError("pricing_not_ready", 503, "管理库还没有积分账本表（provider_credit_ledger），请确认管理库已升级到 v5。")
    if need_plans:
        plan_cols = pricing._table_columns(conn, "billing_plans")
        if not set(pricing.PLAN_COLUMNS).issubset(plan_cols):
            raise SimulateError("pricing_not_ready", 503, "管理库还没有订阅套餐表（billing_plans），请确认管理库已升级到 v5。")
    if need_holdings:
        holding_cols = pricing._table_columns(conn, "billing_plan_holdings")
        if not set(pricing.HOLDING_COLUMNS).issubset(holding_cols):
            raise SimulateError("pricing_not_ready", 503, "管理库还没有套餐持有表（billing_plan_holdings），请确认管理库已升级到 v5。")
    count = int(conn.execute("SELECT COUNT(*) FROM model_prices").fetchone()[0])
    if count == 0 and pricing._registry_unmigrated_prices(registry_db):
        raise SimulateError(
            "prices_not_ready", 503,
            "价格表尚未迁入管理库：登记库仍有价格数据。请先运行 "
            f"{pricing.MIGRATE_HINT}，再运行 admin migrate --registry <登记库路径>。",
        )


def _validate_scope_fields(body: dict[str, Any]) -> tuple[str, str, str]:
    provider_id = body.get("provider_id", "")
    if provider_id is None:
        provider_id = ""
    if not isinstance(provider_id, str):
        raise _bad_request("provider_id 必须是字符串")
    provider_id = provider_id.strip()
    if provider_id and not pricing._valid_id(provider_id):
        raise _bad_request("provider_id 不合法（只允许小写字母、数字、- _，1 到 64 字节）")
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        raise _bad_request("model 不能为空")
    model = model.strip()
    if len(model) > 128 or any(ord(ch) < 32 for ch in model):
        raise _bad_request("model 最长 128 个字符且不能包含控制字符")
    native_format = body.get("native_format", "")
    if native_format is None:
        native_format = ""
    if not isinstance(native_format, str):
        raise _bad_request("native_format 必须是字符串")
    native_format = native_format.strip()
    if native_format and native_format not in pricing.ALLOWED_FORMATS:
        raise _bad_request(
            "native_format 非法：只能是 " + " / ".join(pricing.ALLOWED_FORMATS) + " 或留空"
        )
    return provider_id, model, native_format


def _normalize_usage(raw: Any, native_format: str) -> dict[str, int]:
    if not isinstance(raw, dict) or not raw:
        raise _bad_request("usage 必须是非空对象，至少提供一个计量器")
    if len(raw) > _MAX_METERS:
        raise _bad_request(f"usage 最多 {_MAX_METERS} 个计量器")
    usage: dict[str, int] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not _METER_RE.match(key):
            raise _bad_request(f"计量器名不合法：{key!r}")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise _bad_request(f"计量值必须是非负整数：usage.{key}")
        if value > _MAX_USAGE_VALUE:
            raise _bad_request(f"计量值超出上限：usage.{key}")
        usage[key] = value
    # 协议面 token 语义归一：OpenAI 输入包含缓存读取，需要先扣除；Anthropic 输入不含缓存读取。
    if native_format in ("openai_chat", "openai_responses"):
        cache_read = usage.get("cache_read_tokens", 0)
        if cache_read > 0:
            raw_input = usage.get("input_tokens", 0)
            if raw_input < cache_read:
                raise _bad_request("usage.input_tokens 不能小于 usage.cache_read_tokens（OpenAI 输入包含缓存读取）")
            usage["input_tokens"] = raw_input - cache_read
    return usage


def _normalize_ts(body: dict[str, Any], now: float | None) -> str:
    raw = body.get("ts")
    if raw is None or raw == "":
        return pricing.utc_now_iso(now)
    normalized = pricing.normalize_price_time(raw)
    if normalized is None:
        raise _bad_request(
            f"ts 不合法：{raw}（只接受带时区的秒级 RFC 3339，如 2026-12-01T00:00:00+08:00）"
        )
    return normalized


def _active_at(effective_from: Any, effective_to: Any, ts_unix: int) -> bool:
    start = _unix_from_iso(effective_from)
    if start is None or start > ts_unix:
        return False
    if effective_to is None or effective_to == "":
        return True
    end = _unix_from_iso(effective_to)
    if end is None:
        return False
    return ts_unix < end


def _load_model_price(conn: sqlite3.Connection, row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _select_base_price(
    conn: sqlite3.Connection,
    *,
    provider_id: str,
    model: str,
    native_format: str,
    ts_unix: int,
    base_price_id: str,
) -> dict[str, Any] | None:
    if base_price_id:
        rows = conn.execute(
            "SELECT id, version, provider_id, model, native_format, currency, input_price_micros,"
            " output_price_micros, cache_read_price_micros, cache_write_price_micros,"
            " effective_from, effective_to, note, created_at, change_id"
            " FROM model_prices WHERE id = ? ORDER BY version DESC",
            (base_price_id,),
        ).fetchall()
        for row in rows:
            if _active_at(row["effective_from"], row["effective_to"], ts_unix):
                return _load_model_price(conn, row)
        return None
    rows = conn.execute(
        "SELECT id, version, provider_id, model, native_format, currency, input_price_micros,"
        " output_price_micros, cache_read_price_micros, cache_write_price_micros,"
        " effective_from, effective_to, note, created_at, change_id"
        " FROM model_prices WHERE model = ? AND provider_id IN (?, '') AND native_format IN (?, '')",
        (model, provider_id, native_format),
    ).fetchall()
    candidates: list[tuple[int, int, int, str, dict[str, Any]]] = []
    for row in rows:
        if not _active_at(row["effective_from"], row["effective_to"], ts_unix):
            continue
        row_dict = dict(row)
        score = 0
        if row_dict["provider_id"] == provider_id and provider_id:
            score += 2
        if row_dict["native_format"] == native_format and native_format:
            score += 1
        start = _unix_from_iso(row_dict["effective_from"]) or 0
        candidates.append((score, start, int(row_dict["version"]), str(row_dict["id"]), row_dict))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return candidates[-1][4]


def _load_rule(
    conn: sqlite3.Connection,
    *,
    rule_id: str,
    rule_version: int | None,
    ts_unix: int,
) -> dict[str, Any] | None:
    rows = conn.execute(
        "SELECT id, version, provider_id, model, native_format, currency, effective_from,"
        " effective_to, base_price_id, pricing_model_type, rule_json, note, created_at, change_id"
        " FROM price_rules WHERE id = ? ORDER BY version DESC",
        (rule_id,),
    ).fetchall()
    if rule_version is not None:
        for row in rows:
            if int(row["version"]) == rule_version:
                return dict(row)
        return None
    for row in rows:
        if _active_at(row["effective_from"], row["effective_to"], ts_unix):
            return dict(row)
    return None


def _load_fee(
    conn: sqlite3.Connection,
    *,
    fee_id: str,
    fee_version: int | None,
    ts_unix: int,
) -> dict[str, Any] | None:
    rows = conn.execute(
        "SELECT id, version, provider_id, name, fee_type, basis, currency, effective_from,"
        " effective_to, condition_json, effect_json, charge_to, stack_group, note, created_at, change_id"
        " FROM provider_fees WHERE id = ? ORDER BY version DESC",
        (fee_id,),
    ).fetchall()
    if fee_version is not None:
        for row in rows:
            if int(row["version"]) == fee_version:
                return dict(row)
        return None
    for row in rows:
        if _active_at(row["effective_from"], row["effective_to"], ts_unix):
            return dict(row)
    return None


def _validate_context(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _bad_request("context 必须是对象")
    if len(raw) > 64:
        raise _bad_request("context 最多 64 个字段")
    try:
        engine._validate_context_value(raw, "context")
    except engine.PricingInputError as exc:
        raise _bad_request(str(exc)) from exc
    return dict(raw)


def _parse_rule_json(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise _config_error("price_rules.rule_json 不是合法 JSON") from exc
    return raw


def simulate(
    admin_db: str | None,
    registry_db: str | None,
    body: Any,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise _bad_request("请求体必须是 JSON 对象")
    unknown = sorted(set(body.keys()) - _REQUEST_KEYS)
    if unknown:
        raise _bad_request("包含不认识的字段：" + "、".join(str(key) for key in unknown))
    provider_id, model, native_format = _validate_scope_fields(body)
    event_time = _normalize_ts(body, now)
    ts_unix = _unix_from_iso(event_time)
    if ts_unix is None:
        raise _bad_request("ts 无法解析")
    usage = _normalize_usage(body.get("usage"), native_format)
    user_context = _validate_context(body.get("context"))
    request_currency = body.get("currency")
    if request_currency is not None:
        if not isinstance(request_currency, str) or request_currency not in pricing.PRICE_CURRENCIES:
            raise _bad_request("currency 只能是 USD / CNY")
    inline_rule = body.get("rule")
    rule_id = body.get("rule_id")
    rule_version = body.get("rule_version")
    if inline_rule is not None and rule_id:
        raise _bad_request("rule 与 rule_id 不能同时提供")
    if rule_version is not None and not rule_id:
        raise _bad_request("rule_version 必须与 rule_id 一起提供")
    if rule_version is not None:
        if isinstance(rule_version, bool) or not isinstance(rule_version, int) or rule_version < 1:
            raise _bad_request("rule_version 必须是正整数")
    if rule_id is not None:
        if not isinstance(rule_id, str) or not pricing._valid_id(rule_id.strip()):
            raise _bad_request("rule_id 不合法")
        rule_id = rule_id.strip()
    base_price_id = body.get("base_price_id", "")
    if base_price_id is None:
        base_price_id = ""
    if not isinstance(base_price_id, str):
        raise _bad_request("base_price_id 必须是字符串")
    base_price_id = base_price_id.strip()
    if base_price_id and not pricing._valid_id(base_price_id):
        raise _bad_request("base_price_id 不合法")
    fee_id = body.get("fee_id")
    fee_version = body.get("fee_version")
    fee_basis = body.get("fee_basis_micros")
    if fee_id is not None:
        if not isinstance(fee_id, str) or not pricing._valid_id(fee_id.strip()):
            raise _bad_request("fee_id 不合法")
        fee_id = fee_id.strip()
    if fee_version is not None:
        if not fee_id:
            raise _bad_request("fee_version 必须与 fee_id 一起提供")
        if isinstance(fee_version, bool) or not isinstance(fee_version, int) or fee_version < 1:
            raise _bad_request("fee_version 必须是正整数")
    if fee_basis is not None:
        if not fee_id:
            raise _bad_request("fee_basis_micros 必须与 fee_id 一起提供")
        if isinstance(fee_basis, bool) or not isinstance(fee_basis, int) or fee_basis < 0 or fee_basis > engine.MAX_AMOUNT_MICROS:
            raise _bad_request("fee_basis_micros 必须是非负整数（1e-6 原币，上限 1000000000000）")
    credits_needed = body.get("credits_needed")
    wallet_id = body.get("wallet_id")
    if wallet_id is not None:
        if not isinstance(wallet_id, str):
            raise _bad_request("wallet_id 必须是字符串")
        wallet_id = wallet_id.strip()
        if len(wallet_id) > 64 or any(ord(ch) < 32 for ch in wallet_id):
            raise _bad_request("wallet_id 最长 64 个字符且不能有控制字符")
        if credits_needed is None:
            raise _bad_request("wallet_id 必须与 credits_needed 一起提供")
    if credits_needed is not None:
        if (
            isinstance(credits_needed, bool)
            or not isinstance(credits_needed, int)
            or credits_needed < 0
            or credits_needed > engine.MAX_USAGE_VALUE
        ):
            raise _bad_request("credits_needed 必须是非负整数（上限 1000000000000000）")
        if not provider_id:
            raise _bad_request("credits_needed 需要提供 provider_id")
    plan_holding_id = body.get("plan_holding_id")
    plan_window_used = body.get("plan_window_used")
    if plan_holding_id is not None:
        if not isinstance(plan_holding_id, str) or not pricing._valid_id(plan_holding_id.strip()):
            raise _bad_request("plan_holding_id 不合法")
        plan_holding_id = plan_holding_id.strip()
        if not provider_id:
            raise _bad_request("plan_holding_id 需要提供 provider_id")
    elif plan_window_used is not None:
        raise _bad_request("plan_window_used 必须与 plan_holding_id 一起提供")
    if plan_window_used is not None:
        if not isinstance(plan_window_used, dict) or len(plan_window_used) > 16:
            raise _bad_request("plan_window_used 必须是最多 16 个池的对象")
        for key, value in plan_window_used.items():
            if not isinstance(key, str) or not key or len(key) > 64:
                raise _bad_request("plan_window_used 的池编号不合法")
            if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > engine.MAX_USAGE_VALUE:
                raise _bad_request("plan_window_used 的数值必须是非负整数")

    conn = _connect_readonly(admin_db)
    try:
        _require_pricing_tables(
            conn, registry_db,
            need_fees=bool(fee_id),
            need_packs=credits_needed is not None,
            need_ledger=credits_needed is not None,
            need_plans=bool(plan_holding_id),
            need_holdings=bool(plan_holding_id),
        )
        plan_holding_row: dict[str, Any] | None = None
        plan_raw: dict[str, Any] | None = None
        if plan_holding_id:
            try:
                plan_holding_row = pricing._load_holding(conn, plan_holding_id)
            except sqlite3.Error as exc:
                raise SimulateError("pricing_store_unavailable", 503, "管理库读取失败：" + type(exc).__name__) from exc
            if plan_holding_row is None:
                raise SimulateError("plan_holding_not_found", 422, f"找不到套餐持有实例：{plan_holding_id}")
            if str(plan_holding_row["provider_id"]) != provider_id:
                raise SimulateError("plan_scope_mismatch", 422, "套餐持有实例与请求的服务商不一致")
            try:
                plan_raw = pricing._load_plan_version(
                    conn, str(plan_holding_row["plan_id"]), int(plan_holding_row["plan_version"])
                )
            except sqlite3.Error as exc:
                raise SimulateError("pricing_store_unavailable", 503, "管理库读取失败：" + type(exc).__name__) from exc
            if plan_raw is None:
                raise SimulateError(
                    "billing_plan_not_found", 422,
                    f"持有实例引用的套餐版本不存在：{plan_holding_row['plan_id']} v{plan_holding_row['plan_version']}",
                )
        ledger_entries: list[dict[str, Any]] | None = None
        pack_applications: dict[tuple[str, int], dict[str, Any]] = {}
        if credits_needed is not None:
            try:
                ledger_entries = pricing._load_ledger_entries(conn)
            except pricing.PricingNotReady as exc:
                raise SimulateError("pricing_not_ready", 503, str(exc)) from exc
            try:
                pack_rows = conn.execute(
                    "SELECT id, version, application_json FROM provider_credit_packs"
                ).fetchall()
            except sqlite3.Error as exc:
                raise SimulateError("pricing_store_unavailable", 503, "管理库读取失败：" + type(exc).__name__) from exc
            for pack_row in pack_rows:
                raw_app = pack_row["application_json"]
                try:
                    parsed_app = json.loads(raw_app) if isinstance(raw_app, str) else raw_app
                except ValueError as exc:
                    raise _config_error("provider_credit_packs.application_json 不是合法 JSON") from exc
                if isinstance(parsed_app, dict):
                    pack_applications[(str(pack_row["id"]), int(pack_row["version"]))] = parsed_app
        fee_row: dict[str, Any] | None = None
        if fee_id:
            fee_row = _load_fee(conn, fee_id=fee_id, fee_version=fee_version, ts_unix=ts_unix)
            if fee_row is None:
                suffix = f" v{fee_version}" if fee_version else ""
                raise SimulateError("pricing_fee_not_found", 422, f"找不到平台费：{fee_id}{suffix}")
            if fee_row["provider_id"] not in ("", provider_id):
                raise SimulateError("pricing_fee_scope_mismatch", 422, "平台费适用范围与请求的服务商不一致")
        stored_rule: dict[str, Any] | None = None
        if rule_id:
            stored_rule = _load_rule(conn, rule_id=rule_id, rule_version=rule_version, ts_unix=ts_unix)
            if stored_rule is None:
                raise SimulateError("pricing_rule_not_found", 422, f"找不到规则：{rule_id}" + (f" v{rule_version}" if rule_version else ""))
            if stored_rule["model"] != model:
                raise SimulateError("pricing_rule_scope_mismatch", 422, "规则适用范围与请求的模型不一致")
            if stored_rule["provider_id"] not in ("", provider_id):
                raise SimulateError("pricing_rule_scope_mismatch", 422, "规则适用范围与请求的服务商不一致")
            if stored_rule["native_format"] not in ("", native_format):
                raise SimulateError("pricing_rule_scope_mismatch", 422, "规则适用范围与请求的协议面不一致")
        effective_base_price_id = base_price_id or (str(stored_rule.get("base_price_id") or "") if stored_rule else "")
        base_row = _select_base_price(
            conn, provider_id=provider_id, model=model, native_format=native_format,
            ts_unix=ts_unix, base_price_id=effective_base_price_id,
        )
    except sqlite3.Error as exc:
        raise SimulateError("pricing_store_unavailable", 503, "管理库读取失败：" + type(exc).__name__) from exc
    finally:
        conn.close()

    plan_parsed: dict[str, Any] | None = None
    if plan_raw is not None and plan_holding_row is not None:
        plan_parsed = {}
        for key in pricing.PLAN_JSON_FIELDS:
            raw_value = plan_raw.get(key)
            try:
                parsed_value = json.loads(raw_value) if isinstance(raw_value, str) else raw_value
            except ValueError as exc:
                raise _config_error(f"billing_plans.{key} 不是合法 JSON") from exc
            if not isinstance(parsed_value, dict):
                raise _config_error(f"billing_plans.{key} 必须是 JSON 对象")
            plan_parsed[key] = parsed_value
        plan_config_errors = (
            billing_plans.validate_price(plan_parsed["price_json"])
            + billing_plans.validate_quotas(plan_parsed["quotas_json"])
            + billing_plans.validate_credit_charge(plan_parsed["credit_charge_json"])
            + billing_plans.validate_rate_limits(plan_parsed["rate_limits_json"])
            + billing_plans.validate_overage(plan_parsed["overage_json"])
            + billing_plans.validate_eligibility(plan_parsed["eligibility_json"])
        )
        if plan_config_errors:
            raise _config_error("套餐配置不合法：" + "；".join(plan_config_errors))
        holding_state = billing_plans.holding_effective_state(plan_holding_row, event_time)
        if holding_state != "active":
            raise SimulateError(
                "plan_holding_not_active", 422,
                f"套餐持有实例在事件时间不处于生效状态：{holding_state}",
            )
        if (
            plan_parsed["eligibility_json"].get("key_isolation") == "isolated"
            and str(user_context.get("key_type") or "") in ("standard", "standard_key", "api_key")
        ):
            raise SimulateError(
                "plan_key_isolation", 422,
                "该套餐密钥与标准接口密钥隔离：标准密钥不使用套餐额度",
            )
    base_currency = base_row.get("currency") if base_row else None
    rule_currency: str | None = None
    rule_summary: dict[str, Any] | None = None
    if inline_rule is not None:
        if not isinstance(inline_rule, dict) or set(inline_rule.keys()) != {"pricing_model_type", "rule_json"}:
            raise _bad_request("rule 必须是 {pricing_model_type, rule_json} 对象")
        pricing_model_type = inline_rule.get("pricing_model_type")
        rule_json = inline_rule.get("rule_json")
        if not isinstance(pricing_model_type, str):
            raise _bad_request("rule.pricing_model_type 必须是字符串")
        rule_source = "inline"
        rule_summary = {
            "source": "inline", "id": None, "version": None,
            "pricing_model_type": pricing_model_type,
        }
        needs_base = False
    elif stored_rule is not None:
        pricing_model_type = stored_rule["pricing_model_type"]
        rule_json = _parse_rule_json(stored_rule["rule_json"])
        rule_currency = stored_rule.get("currency") or None
        rule_source = "stored"
        rule_summary = {
            "source": "stored", "id": stored_rule["id"], "version": stored_rule["version"],
            "pricing_model_type": pricing_model_type,
        }
        needs_base = False
    else:
        pricing_model_type = "rule_set"
        rule_json = {"include_base_price": True}
        rule_source = "none"
        needs_base = True

    try:
        engine.validate_rule_document(pricing_model_type, rule_json)
    except engine.PricingConfigError as exc:
        raise _config_error(str(exc)) from exc
    if rule_source != "none":
        needs_base = engine.rule_includes_base_price(pricing_model_type, rule_json)

    if rule_currency and base_currency and rule_currency != base_currency:
        raise SimulateError("pricing_currency_mismatch", 422, "规则币种与基础价格币种不一致")
    if request_currency:
        for label, value in (("规则", rule_currency), ("基础价格", base_currency)):
            if value and value != request_currency:
                raise SimulateError("pricing_currency_mismatch", 422, f"请求币种与{label}币种不一致")
    currency = rule_currency or base_currency or request_currency or "USD"
    if fee_row is not None:
        compare_currency = request_currency or base_currency or rule_currency
        if compare_currency and fee_row["currency"] != compare_currency:
            raise SimulateError("pricing_currency_mismatch", 422, "平台费币种与请求或计价币种不一致")
    if plan_raw is not None:
        compare_currency = request_currency or base_currency or rule_currency
        if compare_currency and plan_raw["currency"] != compare_currency:
            raise SimulateError("pricing_currency_mismatch", 422, "套餐持有币种与请求或计价币种不一致")

    context_effective = dict(user_context)
    context_effective.update({
        "provider_id": provider_id,
        "model": model,
        "native_format": native_format,
        "event_time": event_time,
    })
    try:
        result = engine.evaluate_rule_document(
            pricing_model_type,
            rule_json,
            meters=usage,
            context=context_effective,
            event_time=event_time,
            base_price=base_row,
            currency=currency,
        )
    except engine.PricingInputError as exc:
        raise _bad_request(str(exc)) from exc
    except engine.PricingConfigError as exc:
        raise _config_error(str(exc)) from exc

    if needs_base and base_row is None and result["status"] == "unpriced" and base_price_id:
        reason = f"指定的基础价没有在事件时间生效的版本：{base_price_id}"
        result["unpriced_reasons"] = [reason] + [item for item in result["unpriced_reasons"] if item != "缺少匹配的基础价格条目"]

    if fee_row is not None:
        try:
            condition = json.loads(fee_row["condition_json"] or "{}")
            effect = json.loads(fee_row["effect_json"] or "{}")
        except ValueError as exc:
            raise _config_error("provider_fees 的 condition_json / effect_json 不是合法 JSON") from exc
        if not isinstance(condition, dict) or not isinstance(effect, dict):
            raise _config_error("provider_fees 的 condition_json / effect_json 必须是 JSON 对象")
        config_errors = fees.validate_condition(condition) + fees.validate_effect(effect)
        if config_errors:
            raise _config_error("平台费配置不合法：" + "；".join(config_errors))
        fee_common = {
            "id": fee_row["id"], "version": fee_row["version"], "name": fee_row["name"],
            "fee_type": fee_row["fee_type"], "basis": fee_row["basis"], "currency": fee_row["currency"],
            "charge_to": fee_row["charge_to"], "stack_group": fee_row.get("stack_group"),
        }
        basis_choice = fee_row["basis"]
        basis_value = fee_basis
        if basis_value is None:
            if basis_choice in ("list_cost", "monthly_subtotal"):
                if result["status"] == "priced" and result.get("total_micros") is not None:
                    basis_value = int(result["total_micros"])
                else:
                    fee_period = str(effect.get("period") or "one_time")
                    result["fee"] = {
                        **fee_common,
                        "status": "unpriced",
                        "matched": False,
                        "condition_met": None,
                        "condition_results": [],
                        "basis_micros": None,
                        "waiver_applied_micros": 0,
                        "effective_basis_micros": None,
                        "fee_micros": None,
                        "percentage": effect.get("percentage"),
                        "fixed_micros": effect.get("fixed_micros") or 0,
                        "minimum_micros": effect.get("minimum_micros") or 0,
                        "maximum_micros": effect.get("maximum_micros"),
                        "period": fee_period,
                        "period_key": fees.fee_period_key(event_time, fee_period),
                        "explanation": [{"step": "basis", "status": "unpriced", "reason": "计费结果未计价，不能作为费用基数"}],
                    }
                    basis_value = None
            else:
                raise _bad_request(f"基数为 {basis_choice} 的平台费需要在请求里提供 fee_basis_micros")
        if basis_value is not None:
            outcome = fees.evaluate_provider_fee(
                {"condition_json": condition, "effect_json": effect, "charge_to": fee_row["charge_to"]},
                basis_micros=basis_value,
                context=user_context,
                event_time=event_time,
            )
            result["fee"] = {
                **fee_common,
                "status": "priced",
                "matched": outcome["matched"],
                "condition_met": outcome["condition_met"],
                "condition_results": outcome["condition_results"],
                "basis_micros": outcome["basis_micros"],
                "waiver_applied_micros": outcome["waiver_applied_micros"],
                "effective_basis_micros": outcome["effective_basis_micros"],
                "fee_micros": outcome["fee_micros"],
                "percentage": outcome["percentage"],
                "fixed_micros": outcome["fixed_micros"],
                "minimum_micros": outcome["minimum_micros"],
                "maximum_micros": outcome["maximum_micros"],
                "period": outcome["period"],
                "period_key": outcome["period_key"],
                "explanation": outcome["trace"],
            }
    if credits_needed is not None and plan_holding_id is None:
        credit_context = dict(user_context)
        credit_context.setdefault("provider_id", provider_id)
        credit_context.setdefault("model", model)
        try:
            plan_result = credit_packs.plan_credit_deduction(
                ledger_entries or [],
                provider_id=provider_id,
                wallet_id=wallet_id or "",
                credits_needed=credits_needed,
                context=credit_context,
                at=event_time,
            )
        except ValueError as exc:
            raise _bad_request(str(exc)) from exc
        exempt = False
        for allocation in plan_result["allocated"]:
            if allocation.get("source_kind") != "pack":
                continue
            key = (str(allocation.get("source_id") or ""), int(allocation.get("source_version") or 0))
            app_cfg = pack_applications.get(key)
            if app_cfg and app_cfg.get("exempt_overage") is True:
                exempt = True
        shortfall = int(plan_result["shortfall"])
        exempted = shortfall if exempt and shortfall > 0 else 0
        uncovered = shortfall - exempted
        trace = list(plan_result["trace"])
        if shortfall > 0:
            trace.append({
                "step": "exempt" if exempted else "uncovered",
                "credits": shortfall,
                "exempted": exempted,
                "uncovered": uncovered,
            })
        result["credits"] = {
            "needed": credits_needed,
            "provider_id": provider_id,
            "wallet_id": wallet_id or "",
            "allocated": plan_result["allocated"],
            "covered": plan_result["covered"],
            "shortfall": shortfall,
            "exempted": exempted,
            "uncovered": uncovered,
            "balances_before": plan_result["balances_before"],
            "balances_after": plan_result["balances_after"],
            "trace": trace,
        }
    if plan_raw is not None and plan_parsed is not None and plan_holding_row is not None:
        plan_credits = credits_needed if credits_needed is not None else 0
        quota_outcome = billing_plans.evaluate_plan_quota(
            plan_parsed,
            model=model,
            credits_needed=plan_credits,
            window_used=plan_window_used or {},
            event_time=event_time,
        )
        list_amount = int(result["total_micros"]) if result.get("status") == "priced" and result.get("total_micros") is not None else None
        overage_outcome = billing_plans.overage_charge(
            plan_parsed["overage_json"],
            shortfall=quota_outcome["shortfall"],
            credits_needed=plan_credits,
            list_amount_micros=list_amount,
            priced=result.get("status") == "priced",
        )
        result["plan"] = {
            "holding_id": plan_holding_row["id"],
            "plan_id": plan_holding_row["plan_id"],
            "plan_version": plan_holding_row["plan_version"],
            "plan_name": plan_raw["name"],
            "tier": plan_raw["tier"],
            "product_line": plan_raw["product_line"],
            "currency": plan_raw["currency"],
            "key_isolation": plan_parsed["eligibility_json"].get("key_isolation") or "shared",
            "credits_needed": plan_credits,
            "credits_consumed": quota_outcome["credits_consumed"],
            "shortfall": quota_outcome["shortfall"],
            "quota_exhausted": quota_outcome["quota_exhausted"],
            "applicable_pools": quota_outcome["applicable_pools"],
            "deductions": quota_outcome["deductions"],
            "overage": overage_outcome,
            "trace": quota_outcome["trace"] + overage_outcome["explanation"],
        }
    base_summary = None
    if base_row:
        base_summary = {
            key: base_row.get(key)
            for key in ("id", "version", "provider_id", "model", "native_format", "currency", "effective_from", "effective_to")
        }
    result["ok"] = True
    result["base_price"] = base_summary
    result["rule"] = rule_summary
    result["rule_source"] = rule_source
    result["meters"] = usage
    return result
