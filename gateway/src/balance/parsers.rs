//! 8 个编译期适配器的白名单解析（设计 §6.3）。
//!
//! 只取白名单字段、不保留原始 JSON；金额用十进制字符串、百分比 clamp 到 0–100、
//! 重置时间毫秒转 RFC3339 UTC（<=0 或缺省为 null）。

use std::cmp::Ordering;

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

/// 统一解析结果：货币余额项与订阅套餐额度池彼此独立。
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct NormalizedBalance {
    pub items: Vec<BalanceItem>,
    pub pools: Vec<QuotaPool>,
}

/// 一条货币余额项。金额统一用十进制字符串（展示用途，不参与结算）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BalanceItem {
    #[serde(rename = "type")]
    pub kind: String,
    pub currency: String,
    pub remaining: Option<String>,
    pub total: Option<String>,
    pub used: Option<String>,
    pub granted: Option<String>,
    pub topped_up: Option<String>,
    pub unlimited: bool,
    pub available: bool,
    pub components: Vec<BalanceComponent>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BalanceComponent {
    pub name: String,
    pub amount: String,
}

/// 一个订阅套餐额度窗口（当前均为百分比）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct QuotaPool {
    pub id: String,
    pub window: String,
    pub unit: String,
    pub limit: u32,
    pub used: f64,
    pub remaining: f64,
    pub reset_at: Option<String>,
    pub unlimited: bool,
    pub state: String,
}

/// 适配器解析结果：正常归一化结果，或套餐接口确认「当前无有效套餐」。
#[derive(Debug, Clone, PartialEq)]
pub enum ParseOutput {
    Balance(NormalizedBalance),
    NoActivePlan,
}

/// 解析失败（统一映射为 `balance_parse_failed`，不携带上游字段内容）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ParseError;

impl std::fmt::Display for ParseError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("balance_parse_failed")
    }
}

impl std::error::Error for ParseError {}

/// 按模板声明的 adapter 分派解析器。未知 adapter 也按解析失败处理。
pub fn parse_balance(
    adapter: &str,
    payload: &Value,
    currency_hint: Option<&str>,
) -> Result<ParseOutput, ParseError> {
    match adapter {
        "deepseek_balance" => deepseek_balance(payload).map(balance_output),
        "openrouter_credits" => openrouter_credits(payload).map(balance_output),
        "moonshot_balance" => moonshot_balance(payload, currency_hint).map(balance_output),
        "siliconflow_balance" => siliconflow_balance(payload, currency_hint).map(balance_output),
        "zhipu_balance" => zhipu_balance(payload, currency_hint).map(balance_output),
        "zhipu_coding_quota" => zhipu_coding_quota(payload),
        "minimax_coding_quota" => minimax_coding_quota(payload),
        "kimi_coding_quota" => kimi_coding_quota(payload),
        _ => Err(ParseError),
    }
}

fn balance_output(balance: NormalizedBalance) -> ParseOutput {
    ParseOutput::Balance(balance)
}

fn required_decimal(object: &Map<String, Value>, key: &str) -> Result<String, ParseError> {
    let value = object.get(key).ok_or(ParseError)?;
    decimal_str(value).ok_or(ParseError)
}

fn decimal_str(value: &Value) -> Option<String> {
    let raw = match value {
        Value::String(text) => text.trim().to_string(),
        Value::Number(number) => number.to_string(),
        _ => return None,
    };
    let parsed = Decimal::parse(&raw)?;
    if parsed.negative {
        return None;
    }
    Some(parsed.to_string())
}

fn number_f64(value: &Value) -> Option<f64> {
    let parsed = match value {
        Value::Number(number) => number.as_f64()?,
        Value::String(text) => text.trim().parse::<f64>().ok()?,
        _ => return None,
    };
    parsed.is_finite().then_some(parsed)
}

fn integer_i64(value: &Value) -> Option<i64> {
    match value {
        Value::Number(number) => number.as_i64().or_else(|| {
            number
                .as_f64()
                .filter(|v| v.is_finite() && v.fract() == 0.0)
                .map(|v| v as i64)
        }),
        Value::String(text) => text.trim().parse::<i64>().ok(),
        _ => None,
    }
}

fn resolve_currency(
    raw: Option<&str>,
    hint: Option<&str>,
    default: Option<&str>,
) -> Option<String> {
    let selected = [raw, hint, default]
        .into_iter()
        .flatten()
        .map(str::trim)
        .find(|value| !value.is_empty())?;
    let upper = selected.to_ascii_uppercase();
    if upper.len() == 3 && upper.chars().all(|c| c.is_ascii_uppercase()) {
        Some(upper)
    } else {
        None
    }
}

fn reset_millis(value: &Value) -> Option<i64> {
    match value {
        Value::Number(number) => number
            .as_i64()
            .or_else(|| number.as_f64().filter(|v| v.is_finite()).map(|v| v as i64)),
        Value::String(text) => text.trim().parse::<i64>().ok(),
        _ => None,
    }
}

/// 合理的 Unix 毫秒时间戳下限（2001-09-09）。秒级时间戳或更小的值按非毫秒处理，避免生成 1970 假时间。
const MIN_PLAUSIBLE_EPOCH_MILLIS: i64 = 1_000_000_000_000;

fn millis_to_rfc3339(millis: i64) -> Option<String> {
    if millis < MIN_PLAUSIBLE_EPOCH_MILLIS {
        return None;
    }
    let secs = u64::try_from(millis / 1000).ok()?;
    Some(crate::time::rfc3339_from_unix(secs))
}

// ─── 1. DeepSeek ─────────────────────────────────────────────────────────────

fn deepseek_balance(payload: &Value) -> Result<NormalizedBalance, ParseError> {
    let object = payload.as_object().ok_or(ParseError)?;
    let available = match object.get("is_available") {
        None => true,
        Some(Value::Bool(value)) => *value,
        Some(_) => return Err(ParseError),
    };
    let infos = object
        .get("balance_infos")
        .and_then(Value::as_array)
        .ok_or(ParseError)?;
    let mut items = Vec::with_capacity(infos.len());
    for info in infos {
        let info = info.as_object().ok_or(ParseError)?;
        let currency = resolve_currency(info.get("currency").and_then(Value::as_str), None, None)
            .ok_or(ParseError)?;
        let total = required_decimal(info, "total_balance")?;
        let granted = required_decimal(info, "granted_balance")?;
        let topped_up = required_decimal(info, "topped_up_balance")?;
        items.push(BalanceItem {
            kind: "wallet".to_string(),
            currency,
            remaining: Some(total.clone()),
            total: Some(total),
            used: None,
            granted: Some(granted),
            topped_up: Some(topped_up),
            unlimited: false,
            available,
            components: Vec::new(),
        });
    }
    Ok(NormalizedBalance {
        items,
        pools: Vec::new(),
    })
}

// ─── 2. OpenRouter ───────────────────────────────────────────────────────────

fn openrouter_credits(payload: &Value) -> Result<NormalizedBalance, ParseError> {
    let root = payload.as_object().ok_or(ParseError)?;
    let data = match root.get("data") {
        Some(Value::Object(map)) => map,
        Some(_) => return Err(ParseError),
        None => root,
    };
    let total_raw = required_decimal(data, "total_credits")?;
    let usage_raw = required_decimal(data, "total_usage")?;
    let total = Decimal::parse(&total_raw).ok_or(ParseError)?;
    let usage = Decimal::parse(&usage_raw).ok_or(ParseError)?;
    let remaining = total.sub(&usage).to_string();
    let item = BalanceItem {
        kind: "credits".to_string(),
        currency: "USD".to_string(),
        remaining: Some(remaining),
        total: Some(total_raw),
        used: Some(usage_raw),
        granted: None,
        topped_up: None,
        unlimited: false,
        available: true,
        components: Vec::new(),
    };
    Ok(NormalizedBalance {
        items: vec![item],
        pools: Vec::new(),
    })
}

// ─── 3. Moonshot ─────────────────────────────────────────────────────────────

fn moonshot_balance(
    payload: &Value,
    currency_hint: Option<&str>,
) -> Result<NormalizedBalance, ParseError> {
    let object = payload.as_object().ok_or(ParseError)?;
    let code = object.get("code").and_then(integer_i64).ok_or(ParseError)?;
    if code != 0 {
        return Err(ParseError);
    }
    let status = object
        .get("status")
        .and_then(Value::as_bool)
        .ok_or(ParseError)?;
    if !status {
        return Err(ParseError);
    }
    let data = object
        .get("data")
        .and_then(Value::as_object)
        .ok_or(ParseError)?;
    let available = required_decimal(data, "available_balance")?;
    let voucher = required_decimal(data, "voucher_balance")?;
    let cash = required_decimal(data, "cash_balance")?;
    let currency = resolve_currency(None, currency_hint, Some("CNY")).ok_or(ParseError)?;
    let item = BalanceItem {
        kind: "wallet".to_string(),
        currency,
        remaining: Some(available.clone()),
        total: Some(available),
        used: None,
        granted: None,
        topped_up: None,
        unlimited: false,
        available: true,
        components: vec![
            BalanceComponent {
                name: "voucher".to_string(),
                amount: voucher,
            },
            BalanceComponent {
                name: "cash".to_string(),
                amount: cash,
            },
        ],
    };
    Ok(NormalizedBalance {
        items: vec![item],
        pools: Vec::new(),
    })
}

// ─── 4. SiliconFlow ──────────────────────────────────────────────────────────

fn siliconflow_balance(
    payload: &Value,
    currency_hint: Option<&str>,
) -> Result<NormalizedBalance, ParseError> {
    let object = payload.as_object().ok_or(ParseError)?;
    let code = object.get("code").and_then(integer_i64).ok_or(ParseError)?;
    if code != 20000 {
        return Err(ParseError);
    }
    if let Some(status) = object.get("status") {
        if status.as_bool() != Some(true) {
            return Err(ParseError);
        }
    }
    let data = object
        .get("data")
        .and_then(Value::as_object)
        .ok_or(ParseError)?;
    let total = required_decimal(data, "totalBalance")?;
    let charge = required_decimal(data, "chargeBalance")?;
    let currency = resolve_currency(None, currency_hint, Some("CNY")).ok_or(ParseError)?;
    let item = BalanceItem {
        kind: "wallet".to_string(),
        currency,
        remaining: Some(total.clone()),
        total: Some(total),
        used: None,
        granted: None,
        topped_up: Some(charge),
        unlimited: false,
        available: true,
        components: Vec::new(),
    };
    Ok(NormalizedBalance {
        items: vec![item],
        pools: Vec::new(),
    })
}

// ─── 5. Zhipu 余额 ───────────────────────────────────────────────────────────

fn zhipu_balance(
    payload: &Value,
    currency_hint: Option<&str>,
) -> Result<NormalizedBalance, ParseError> {
    let object = payload.as_object().ok_or(ParseError)?;
    if let Some(success) = object.get("success") {
        let success = success.as_bool().ok_or(ParseError)?;
        if !success {
            return Err(ParseError);
        }
    }
    let data = object
        .get("data")
        .and_then(Value::as_object)
        .ok_or(ParseError)?;
    let amount = match data
        .get("availableBalance")
        .filter(|value| !value.is_null())
    {
        Some(value) => decimal_str(value).ok_or(ParseError)?,
        None => data
            .get("balance")
            .and_then(decimal_str)
            .ok_or(ParseError)?,
    };
    let currency = resolve_currency(
        data.get("currency").and_then(Value::as_str),
        currency_hint,
        Some("CNY"),
    )
    .ok_or(ParseError)?;
    let item = BalanceItem {
        kind: "wallet".to_string(),
        currency,
        remaining: Some(amount.clone()),
        total: Some(amount),
        used: None,
        granted: None,
        topped_up: None,
        unlimited: false,
        available: true,
        components: Vec::new(),
    };
    Ok(NormalizedBalance {
        items: vec![item],
        pools: Vec::new(),
    })
}

// ─── 6. Zhipu Coding Plan 额度 ───────────────────────────────────────────────

struct LimitEntry {
    used: f64,
    reset_millis: Option<i64>,
}

fn zhipu_coding_quota(payload: &Value) -> Result<ParseOutput, ParseError> {
    let object = payload.as_object().ok_or(ParseError)?;
    let success = match object.get("success") {
        Some(Value::Bool(value)) => *value,
        Some(_) => return Err(ParseError),
        None => true,
    };
    if !success {
        let message = object.get("msg").and_then(Value::as_str).unwrap_or("");
        if zhipu_no_active_plan(message) {
            return Ok(ParseOutput::NoActivePlan);
        }
        return Err(ParseError);
    }
    let limits = object
        .get("data")
        .and_then(Value::as_object)
        .and_then(|data| data.get("limits"))
        .and_then(Value::as_array)
        .ok_or(ParseError)?;
    let mut slots: [Option<LimitEntry>; 2] = [None, None];
    let mut pending = Vec::new();
    for limit in limits {
        let Some(limit) = limit.as_object() else {
            continue;
        };
        let kind = limit.get("type").and_then(Value::as_str).unwrap_or("");
        if !kind.eq_ignore_ascii_case("TOKENS_LIMIT") && !kind.eq_ignore_ascii_case("CREDIT_LIMIT")
        {
            continue;
        }
        let percentage = limit
            .get("percentage")
            .and_then(number_f64)
            .ok_or(ParseError)?
            .clamp(0.0, 100.0);
        let reset_millis = limit
            .get("nextResetTime")
            .and_then(reset_millis)
            .filter(|millis| *millis > 0);
        let entry = LimitEntry {
            used: percentage,
            reset_millis,
        };
        match limit.get("unit").and_then(integer_i64) {
            Some(3) => {
                if slots[0].is_none() {
                    slots[0] = Some(entry);
                }
            }
            Some(6) => {
                if slots[1].is_none() {
                    slots[1] = Some(entry);
                }
            }
            _ => pending.push(entry),
        }
    }
    let (no_reset, mut with_reset): (Vec<_>, Vec<_>) = pending
        .into_iter()
        .partition(|entry| entry.reset_millis.is_none());
    with_reset.sort_by_key(|entry| entry.reset_millis.unwrap_or(i64::MAX));
    for entry in no_reset.into_iter().chain(with_reset) {
        if let Some(free) = slots.iter_mut().find(|slot| slot.is_none()) {
            *free = Some(entry);
        }
    }
    let mut pools = Vec::new();
    for (index, slot) in slots.into_iter().enumerate() {
        let Some(entry) = slot else {
            continue;
        };
        let (id, window) = if index == 0 {
            ("tokens_5h", "5h")
        } else {
            ("tokens_week", "week")
        };
        let remaining = (100.0 - entry.used).clamp(0.0, 100.0);
        pools.push(QuotaPool {
            id: id.to_string(),
            window: window.to_string(),
            unit: "%".to_string(),
            limit: 100,
            used: entry.used,
            remaining,
            reset_at: entry.reset_millis.and_then(millis_to_rfc3339),
            unlimited: false,
            state: state_for(remaining).to_string(),
        });
    }
    Ok(ParseOutput::Balance(NormalizedBalance {
        items: Vec::new(),
        pools,
    }))
}

fn zhipu_no_active_plan(message: &str) -> bool {
    let lower = message.to_lowercase();
    let compact: String = lower.chars().filter(|c| c.is_alphanumeric()).collect();
    let markers = [
        "不存在",
        "没有",
        "未开通",
        "notexist",
        "notfound",
        "nothave",
        "notsubscribed",
        "nocodingplan",
    ];
    compact.contains("codingplan") && markers.iter().any(|marker| compact.contains(marker))
}

// ─── 7. MiniMax Coding Plan 额度 ─────────────────────────────────────────────

fn minimax_coding_quota(payload: &Value) -> Result<ParseOutput, ParseError> {
    let object = payload.as_object().ok_or(ParseError)?;
    let base = object
        .get("base_resp")
        .and_then(Value::as_object)
        .ok_or(ParseError)?;
    let status_code = base
        .get("status_code")
        .and_then(integer_i64)
        .ok_or(ParseError)?;
    if status_code != 0 {
        return Err(ParseError);
    }
    let remains = object
        .get("model_remains")
        .and_then(Value::as_array)
        .ok_or(ParseError)?;
    let general = remains
        .iter()
        .filter_map(Value::as_object)
        .find(|item| item.get("model_name").and_then(Value::as_str) == Some("general"));
    let Some(general) = general else {
        return Ok(ParseOutput::Balance(NormalizedBalance::default()));
    };
    let interval_remaining = general
        .get("current_interval_remaining_percent")
        .and_then(number_f64)
        .ok_or(ParseError)?;
    let mut pools = vec![percent_pool(
        "interval_5h",
        "5h",
        interval_remaining,
        general.get("end_time").and_then(reset_millis),
    )];
    let weekly_status = general.get("current_weekly_status").and_then(integer_i64);
    if matches!(weekly_status, Some(1) | Some(2)) {
        let weekly_remaining = general
            .get("current_weekly_remaining_percent")
            .and_then(number_f64)
            .ok_or(ParseError)?;
        pools.push(percent_pool(
            "weekly",
            "week",
            weekly_remaining,
            general.get("weekly_end_time").and_then(reset_millis),
        ));
    }
    Ok(ParseOutput::Balance(NormalizedBalance {
        items: Vec::new(),
        pools,
    }))
}

// ─── 8. Kimi Coding Plan 额度 ────────────────────────────────────────────────

/// Kimi Code `/coding/v1/usages`：兼容旧计数字段（limits[].detail / usage）与
/// 新套餐比例字段（usages.limit_5h / limit_7d / limit_month_total / limit_month_code）。
fn kimi_coding_quota(payload: &Value) -> Result<ParseOutput, ParseError> {
    let object = payload.as_object().ok_or(ParseError)?;
    let has_limits = object.get("limits").and_then(Value::as_array).is_some();
    let has_usage = object.get("usage").and_then(Value::as_object).is_some();
    let has_usages = object.get("usages").and_then(Value::as_object).is_some();
    if !has_limits && !has_usage && !has_usages {
        return Err(ParseError);
    }
    let mut pools = Vec::new();
    if let Some(limits) = object.get("limits").and_then(Value::as_array) {
        for item in limits {
            let Some(detail) = item.get("detail").and_then(Value::as_object) else {
                continue;
            };
            if let Some(pool) = kimi_legacy_pool(detail, "tokens_5h", "5h") {
                pools.push(pool);
                break;
            }
        }
    }
    if !pools.iter().any(|pool| pool.id == "tokens_week") {
        if let Some(usage) = object.get("usage").and_then(Value::as_object) {
            if let Some(pool) = kimi_legacy_pool(usage, "tokens_week", "week") {
                pools.push(pool);
            }
        }
    }
    if let Some(usages) = object.get("usages").and_then(Value::as_object) {
        for (field, id, window) in [
            ("limit_5h", "tokens_5h", "5h"),
            ("limit_7d", "tokens_week", "week"),
            ("limit_month_total", "tokens_month_total", "month_total"),
            ("limit_month_code", "tokens_month_code", "month_code"),
        ] {
            if pools.iter().any(|pool| pool.id == id) {
                continue;
            }
            let Some(entry) = usages.get(field).and_then(Value::as_object) else {
                continue;
            };
            let Some(ratio) = entry.get("used_ratio").and_then(number_f64) else {
                continue;
            };
            if !ratio.is_finite() || ratio < 0.0 {
                continue;
            }
            let reset = entry
                .get("reset_time")
                .or_else(|| entry.get("resetTime"))
                .and_then(kimi_reset_millis);
            pools.push(used_percent_pool(id, window, ratio * 100.0, reset));
        }
    }
    Ok(ParseOutput::Balance(NormalizedBalance {
        items: Vec::new(),
        pools,
    }))
}

fn kimi_legacy_pool(object: &Map<String, Value>, id: &str, window: &str) -> Option<QuotaPool> {
    let limit = object.get("limit").and_then(number_f64)?;
    let remaining = object.get("remaining").and_then(number_f64)?;
    if limit <= 0.0 {
        return None;
    }
    let used = ((limit - remaining) / limit) * 100.0;
    let reset = object
        .get("resetTime")
        .or_else(|| object.get("reset_time"))
        .and_then(kimi_reset_millis);
    Some(used_percent_pool(id, window, used, reset))
}

fn kimi_reset_millis(value: &Value) -> Option<i64> {
    match value {
        Value::String(text) => kimi_iso_seconds(text)
            .filter(|secs| *secs > 0)
            .map(|secs| secs.saturating_mul(1000)),
        Value::Number(_) => {
            let raw = number_f64(value)?;
            if !raw.is_finite() || raw <= 0.0 {
                return None;
            }
            let millis = if raw < 1_000_000_000_000.0 {
                (raw * 1000.0).round() as i64
            } else {
                raw as i64
            };
            (millis > 0).then_some(millis)
        }
        _ => None,
    }
}

/// 接受秒级 RFC 3339（可带小数秒）；统一换算成 Unix 秒。
fn kimi_iso_seconds(text: &str) -> Option<i64> {
    let trimmed = text.trim();
    if let Some(secs) = crate::time::unix_from_rfc3339(trimmed) {
        return Some(secs);
    }
    let (head, tail) = trimmed.split_once('.')?;
    let digits = tail
        .find(|c: char| !c.is_ascii_digit())
        .unwrap_or(tail.len());
    if digits == 0 {
        return None;
    }
    let rest = &tail[digits..];
    if !(rest.starts_with('Z')
        || rest.starts_with('z')
        || rest.starts_with('+')
        || rest.starts_with('-'))
    {
        return None;
    }
    crate::time::unix_from_rfc3339(&format!("{head}{rest}"))
}

fn used_percent_pool(id: &str, window: &str, used: f64, reset_millis: Option<i64>) -> QuotaPool {
    let used = used.clamp(0.0, 100.0);
    let remaining = (100.0 - used).clamp(0.0, 100.0);
    QuotaPool {
        id: id.to_string(),
        window: window.to_string(),
        unit: "%".to_string(),
        limit: 100,
        used,
        remaining,
        reset_at: reset_millis.and_then(millis_to_rfc3339),
        unlimited: false,
        state: state_for(remaining).to_string(),
    }
}

fn percent_pool(id: &str, window: &str, remaining: f64, reset_millis: Option<i64>) -> QuotaPool {
    let remaining = remaining.clamp(0.0, 100.0);
    let used = (100.0 - remaining).clamp(0.0, 100.0);
    QuotaPool {
        id: id.to_string(),
        window: window.to_string(),
        unit: "%".to_string(),
        limit: 100,
        used,
        remaining,
        reset_at: reset_millis.and_then(millis_to_rfc3339),
        unlimited: false,
        state: state_for(remaining).to_string(),
    }
}

fn state_for(remaining: f64) -> &'static str {
    if remaining <= 0.0 {
        "exhausted"
    } else {
        "active"
    }
}

// ─── 十进制字符串（避免浮点误差） ─────────────────────────────────────────────

#[derive(Clone, Debug, PartialEq, Eq)]
struct Decimal {
    negative: bool,
    /// 去掉前导零后的纯数字串，含小数部分（小数点位置由 `scale` 决定）。
    digits: String,
    scale: u32,
}

impl Decimal {
    fn parse(raw: &str) -> Option<Self> {
        let text = raw.trim();
        if text.is_empty() {
            return None;
        }
        let (negative, body) = match text.as_bytes()[0] {
            b'-' => (true, &text[1..]),
            b'+' => (false, &text[1..]),
            _ => (false, text),
        };
        if body.is_empty() {
            return None;
        }
        // serde_json 会把很小 / 很大的浮点输出成科学计数法（如 1e-6、1e16）；
        // 解析器要接受它并展开为普通十进制，否则合法金额会被判成解析失败。
        let (mantissa, exponent) = match body.find(['e', 'E']) {
            Some(index) => {
                let exponent_text = &body[index + 1..];
                if exponent_text.is_empty()
                    || !exponent_text
                        .strip_prefix(['+', '-'])
                        .unwrap_or(exponent_text)
                        .chars()
                        .all(|c| c.is_ascii_digit())
                {
                    return None;
                }
                (&body[..index], exponent_text.parse::<i32>().ok()?)
            }
            None => (body, 0),
        };
        if exponent.unsigned_abs() > 1000 {
            return None;
        }
        let mut parts = mantissa.split('.');
        let integer = parts.next()?;
        let fraction = parts.next().unwrap_or("");
        if parts.next().is_some() {
            return None;
        }
        if integer.is_empty() && fraction.is_empty() {
            return None;
        }
        if !integer.chars().all(|c| c.is_ascii_digit())
            || !fraction.chars().all(|c| c.is_ascii_digit())
        {
            return None;
        }
        let mut scale = i64::try_from(fraction.len()).ok()? - i64::from(exponent);
        if !(-1000..=1000).contains(&scale) {
            return None;
        }
        let mut digits = String::with_capacity(integer.len() + fraction.len() + 16);
        digits.push_str(integer);
        digits.push_str(fraction);
        if scale < 0 {
            for _ in 0..usize::try_from(-scale).ok()? {
                digits.push('0');
            }
            scale = 0;
        }
        let scale = u32::try_from(scale).ok()?;
        let trimmed = digits.trim_start_matches('0');
        let digits = if trimmed.is_empty() {
            "0".to_string()
        } else {
            trimmed.to_string()
        };
        let negative = negative && digits != "0";
        Some(Self {
            negative,
            digits,
            scale,
        })
    }

    fn sub(&self, other: &Self) -> Self {
        let scale = self.scale.max(other.scale);
        let left = pad_scale(&self.digits, scale - self.scale);
        let right = pad_scale(&other.digits, scale - other.scale);
        let left_negative = self.negative;
        let right_negative = !other.negative;
        if left_negative == right_negative {
            return Self {
                negative: left_negative,
                digits: add_abs(&left, &right),
                scale,
            };
        }
        match cmp_abs(&left, &right) {
            Ordering::Equal => Self {
                negative: false,
                digits: "0".to_string(),
                scale,
            },
            Ordering::Greater => Self {
                negative: left_negative,
                digits: sub_abs(&left, &right),
                scale,
            },
            Ordering::Less => Self {
                negative: right_negative,
                digits: sub_abs(&right, &left),
                scale,
            },
        }
    }
}

impl std::fmt::Display for Decimal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.negative {
            f.write_str("-")?;
        }
        if self.scale == 0 {
            return f.write_str(&self.digits);
        }
        let scale = self.scale as usize;
        if self.digits.len() <= scale {
            f.write_str("0.")?;
            for _ in 0..scale - self.digits.len() {
                f.write_str("0")?;
            }
            f.write_str(&self.digits)
        } else {
            let split = self.digits.len() - scale;
            f.write_str(&self.digits[..split])?;
            f.write_str(".")?;
            f.write_str(&self.digits[split..])
        }
    }
}

fn pad_scale(digits: &str, extra: u32) -> String {
    let mut out = String::with_capacity(digits.len() + extra as usize);
    out.push_str(digits);
    for _ in 0..extra {
        out.push('0');
    }
    out
}

fn cmp_abs(left: &str, right: &str) -> Ordering {
    left.len().cmp(&right.len()).then_with(|| left.cmp(right))
}

fn add_abs(left: &str, right: &str) -> String {
    let left = left.as_bytes();
    let right = right.as_bytes();
    let mut i = left.len();
    let mut j = right.len();
    let mut carry = 0u8;
    let mut out = Vec::with_capacity(left.len().max(right.len()) + 1);
    while i > 0 || j > 0 || carry > 0 {
        let a = if i > 0 {
            i -= 1;
            left[i] - b'0'
        } else {
            0
        };
        let b = if j > 0 {
            j -= 1;
            right[j] - b'0'
        } else {
            0
        };
        let sum = a + b + carry;
        out.push(b'0' + sum % 10);
        carry = sum / 10;
    }
    out.reverse();
    String::from_utf8(out).unwrap_or_default()
}

fn sub_abs(left: &str, right: &str) -> String {
    let left = left.as_bytes();
    let right = right.as_bytes();
    let mut i = left.len();
    let mut j = right.len();
    let mut borrow = 0i8;
    let mut out = Vec::with_capacity(left.len());
    while i > 0 || j > 0 {
        let a = if i > 0 {
            i -= 1;
            (left[i] - b'0') as i8
        } else {
            0
        };
        let b = if j > 0 {
            j -= 1;
            (right[j] - b'0') as i8
        } else {
            0
        };
        let mut diff = a - b - borrow;
        if diff < 0 {
            diff += 10;
            borrow = 1;
        } else {
            borrow = 0;
        }
        out.push(b'0' + diff as u8);
    }
    while out.len() > 1 && *out.last().unwrap_or(&0) == b'0' {
        out.pop();
    }
    out.reverse();
    String::from_utf8(out).unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};

    fn parse(adapter: &str, payload: Value) -> Result<ParseOutput, ParseError> {
        parse_balance(adapter, &payload, None)
    }

    fn balance(adapter: &str, payload: Value, hint: Option<&str>) -> NormalizedBalance {
        match parse_balance(adapter, &payload, hint).expect("解析应成功") {
            ParseOutput::Balance(balance) => balance,
            ParseOutput::NoActivePlan => panic!("不应是 no_active_plan"),
        }
    }

    fn deepseek_fixture() -> Value {
        json!({
            "is_available": true,
            "balance_infos": [
                {
                    "currency": "CNY",
                    "total_balance": "110.00",
                    "granted_balance": "10.00",
                    "topped_up_balance": "100.00"
                },
                {
                    "currency": "USD",
                    "total_balance": "20.50",
                    "granted_balance": "0.50",
                    "topped_up_balance": "20.00"
                }
            ]
        })
    }

    #[test]
    fn deepseek_parses_multi_currency_wallet_items() {
        let out = balance("deepseek_balance", deepseek_fixture(), None);
        assert_eq!(out.items.len(), 2);
        assert!(out.pools.is_empty());
        let cny = &out.items[0];
        assert_eq!(cny.kind, "wallet");
        assert_eq!(cny.currency, "CNY");
        assert_eq!(cny.remaining.as_deref(), Some("110.00"));
        assert_eq!(cny.total.as_deref(), Some("110.00"));
        assert_eq!(cny.granted.as_deref(), Some("10.00"));
        assert_eq!(cny.topped_up.as_deref(), Some("100.00"));
        assert_eq!(cny.used, None);
        assert!(!cny.unlimited);
        assert!(cny.available);
        assert!(cny.components.is_empty());
        let usd = &out.items[1];
        assert_eq!(usd.currency, "USD");
        assert_eq!(usd.remaining.as_deref(), Some("20.50"));
    }

    #[test]
    fn deepseek_unavailable_still_returns_items() {
        let mut payload = deepseek_fixture();
        payload["is_available"] = json!(false);
        let out = balance("deepseek_balance", payload, None);
        assert_eq!(out.items.len(), 2);
        assert!(out.items.iter().all(|item| !item.available));
    }

    #[test]
    fn deepseek_empty_infos_yields_no_items() {
        let out = balance(
            "deepseek_balance",
            json!({"is_available": true, "balance_infos": []}),
            None,
        );
        assert!(out.items.is_empty());
        assert!(out.pools.is_empty());
    }

    #[test]
    fn deepseek_rejects_invalid_amounts_and_missing_fields() {
        for bad in ["abc", "NaN", "Inf", "-1.00", ""] {
            let mut payload = deepseek_fixture();
            payload["balance_infos"][0]["total_balance"] = json!(bad);
            assert!(
                parse("deepseek_balance", payload).is_err(),
                "total_balance={bad} 应解析失败"
            );
        }
        assert!(parse("deepseek_balance", json!({"is_available": true})).is_err());
        let mut missing_total = deepseek_fixture();
        missing_total["balance_infos"][0]
            .as_object_mut()
            .unwrap()
            .remove("total_balance");
        assert!(parse("deepseek_balance", missing_total).is_err());
        let mut bad_currency = deepseek_fixture();
        bad_currency["balance_infos"][0]["currency"] = json!("EURO");
        assert!(parse("deepseek_balance", bad_currency).is_err());
        assert!(parse(
            "deepseek_balance",
            json!({"is_available": "yes", "balance_infos": []})
        )
        .is_err());
    }

    #[test]
    fn openrouter_parses_data_wrapper_and_subtracts_usage() {
        let out = balance(
            "openrouter_credits",
            json!({"data": {"total_credits": 100, "total_usage": 12.5}}),
            None,
        );
        assert_eq!(out.items.len(), 1);
        assert!(out.pools.is_empty());
        let item = &out.items[0];
        assert_eq!(item.kind, "credits");
        assert_eq!(item.currency, "USD");
        assert_eq!(item.total.as_deref(), Some("100"));
        assert_eq!(item.used.as_deref(), Some("12.5"));
        assert_eq!(item.remaining.as_deref(), Some("87.5"));
        assert!(item.available);
        assert!(!item.unlimited);
        assert!(item.granted.is_none() && item.topped_up.is_none());

        // 数字字符串 + 顶层字段，以及小数精度保留。
        let out = balance(
            "openrouter_credits",
            json!({"total_credits": "100.00", "total_usage": "12.50"}),
            None,
        );
        assert_eq!(out.items[0].remaining.as_deref(), Some("87.50"));
        let out = balance(
            "openrouter_credits",
            json!({"data": {"total_credits": "10", "total_usage": "12.5"}}),
            None,
        );
        assert_eq!(out.items[0].remaining.as_deref(), Some("-2.5"));
    }

    #[test]
    fn openrouter_rejects_missing_or_invalid_numbers() {
        for payload in [
            json!({"data": {"total_credits": 100}}),
            json!({"data": {"total_usage": 1}}),
            json!({"data": {"total_credits": "abc", "total_usage": 1}}),
            json!({"data": {"total_credits": -1, "total_usage": 1}}),
            json!({}),
        ] {
            assert!(parse("openrouter_credits", payload).is_err());
        }
    }

    #[test]
    fn numeric_amounts_in_scientific_notation_are_parsed() {
        // serde_json 会把极小 / 极大的浮点数输出为科学计数法（1e-6、1e16、5e-7）。
        let out = balance(
            "openrouter_credits",
            json!({"data": {"total_credits": 100, "total_usage": 0.000001}}),
            None,
        );
        assert_eq!(out.items[0].total.as_deref(), Some("100"));
        assert_eq!(out.items[0].used.as_deref(), Some("0.000001"));
        assert_eq!(out.items[0].remaining.as_deref(), Some("99.999999"));

        let out = balance(
            "openrouter_credits",
            json!({"total_credits": 1e16, "total_usage": 5e-7}),
            None,
        );
        assert_eq!(out.items[0].total.as_deref(), Some("10000000000000000"));
        assert_eq!(
            out.items[0].remaining.as_deref(),
            Some("9999999999999999.9999995")
        );

        // Zhipu 余额同样是数值型字段。
        let out = balance(
            "zhipu_balance",
            json!({"success": true, "data": {"availableBalance": 0.000001}}),
            Some("CNY"),
        );
        assert_eq!(out.items[0].remaining.as_deref(), Some("0.000001"));
    }

    #[test]
    fn moonshot_parses_wallet_and_components() {
        let payload = json!({
            "code": 0,
            "status": true,
            "data": {
                "available_balance": "88.88",
                "voucher_balance": "8.88",
                "cash_balance": "80.00"
            }
        });
        let out = balance("moonshot_balance", payload.clone(), Some("CNY"));
        assert_eq!(out.items.len(), 1);
        let item = &out.items[0];
        assert_eq!(item.kind, "wallet");
        assert_eq!(item.currency, "CNY");
        assert_eq!(item.remaining.as_deref(), Some("88.88"));
        assert_eq!(item.total.as_deref(), Some("88.88"));
        assert_eq!(item.components.len(), 2);
        assert_eq!(item.components[0].name, "voucher");
        assert_eq!(item.components[0].amount, "8.88");
        assert_eq!(item.components[1].name, "cash");
        assert_eq!(item.components[1].amount, "80.00");
        // 缺省币种按 CNY。
        let out = balance("moonshot_balance", payload, None);
        assert_eq!(out.items[0].currency, "CNY");
    }

    #[test]
    fn moonshot_rejects_business_failures_and_bad_values() {
        let base = json!({
            "code": 0,
            "status": true,
            "data": {"available_balance": "1", "voucher_balance": "0", "cash_balance": "1"}
        });
        let mut failed = base.clone();
        failed["code"] = json!(1);
        assert!(parse("moonshot_balance", failed).is_err());
        let mut failed = base.clone();
        failed["status"] = json!(false);
        assert!(parse("moonshot_balance", failed).is_err());
        let mut missing = base.clone();
        missing.as_object_mut().unwrap().remove("status");
        assert!(parse("moonshot_balance", missing).is_err());
        let mut bad = base.clone();
        bad["data"]["cash_balance"] = json!("NaN");
        assert!(parse("moonshot_balance", bad).is_err());
        let mut negative = base;
        negative["data"]["available_balance"] = json!("-1");
        assert!(parse("moonshot_balance", negative).is_err());
    }

    #[test]
    fn siliconflow_parses_wallet_and_charge_balance() {
        let out = balance(
            "siliconflow_balance",
            json!({
                "code": 20000,
                "status": true,
                "data": {"balance": "5", "chargeBalance": "10.00", "totalBalance": "30.00"}
            }),
            Some("CNY"),
        );
        assert_eq!(out.items.len(), 1);
        let item = &out.items[0];
        assert_eq!(item.kind, "wallet");
        assert_eq!(item.currency, "CNY");
        assert_eq!(item.remaining.as_deref(), Some("30.00"));
        assert_eq!(item.total.as_deref(), Some("30.00"));
        assert_eq!(item.topped_up.as_deref(), Some("10.00"));
        assert!(out.pools.is_empty());
    }

    #[test]
    fn siliconflow_rejects_business_failure_and_missing_fields() {
        let mut payload = json!({
            "code": 20000,
            "status": true,
            "data": {"chargeBalance": "10.00", "totalBalance": "30.00"}
        });
        payload["code"] = json!(40001);
        assert!(parse("siliconflow_balance", payload).is_err());
        assert!(parse(
            "siliconflow_balance",
            json!({"code": 20000, "data": {"totalBalance": "30"}})
        )
        .is_err());
        assert!(parse(
            "siliconflow_balance",
            json!({"code": 20000, "data": {"chargeBalance": "abc", "totalBalance": "30"}})
        )
        .is_err());
        assert!(parse(
            "siliconflow_balance",
            json!({"code": "20000", "data": {"chargeBalance": "1", "totalBalance": "2"}})
        )
        .is_ok());
    }

    #[test]
    fn zhipu_balance_prefers_available_and_falls_back_to_balance() {
        let out = balance(
            "zhipu_balance",
            json!({"success": true, "data": {"availableBalance": "12.34", "currency": "cny"}}),
            Some("USD"),
        );
        assert_eq!(out.items.len(), 1);
        assert_eq!(out.items[0].kind, "wallet");
        assert_eq!(out.items[0].currency, "CNY");
        assert_eq!(out.items[0].remaining.as_deref(), Some("12.34"));
        assert_eq!(out.items[0].total.as_deref(), Some("12.34"));

        let out = balance(
            "zhipu_balance",
            json!({"success": true, "data": {"balance": "5.67"}}),
            Some("USD"),
        );
        assert_eq!(out.items[0].currency, "USD");
        assert_eq!(out.items[0].remaining.as_deref(), Some("5.67"));

        let out = balance(
            "zhipu_balance",
            json!({"success": true, "data": {"balance": "5.67"}}),
            None,
        );
        assert_eq!(out.items[0].currency, "CNY");
    }

    #[test]
    fn zhipu_balance_rejects_failures_and_bad_values() {
        assert!(parse(
            "zhipu_balance",
            json!({"success": false, "data": {"balance": "1"}})
        )
        .is_err());
        assert!(parse("zhipu_balance", json!({"success": true, "data": {}})).is_err());
        assert!(parse(
            "zhipu_balance",
            json!({"success": true, "data": {"balance": "NaN"}})
        )
        .is_err());
        assert!(parse(
            "zhipu_balance",
            json!({"success": true, "data": {"balance": "-2"}})
        )
        .is_err());
    }

    fn zhipu_coding_fixture() -> Value {
        json!({
            "success": true,
            "msg": "ok",
            "data": {
                "limits": [
                    {"type": "TOKENS_LIMIT", "unit": 3, "percentage": 30, "nextResetTime": 1_766_500_000_000i64},
                    {"type": "TOKENS_LIMIT", "unit": 6, "percentage": 60, "nextResetTime": 1_767_000_000_000i64}
                ]
            }
        })
    }

    #[test]
    fn zhipu_coding_parses_5h_and_week_pools() {
        let out = balance("zhipu_coding_quota", zhipu_coding_fixture(), None);
        assert!(out.items.is_empty());
        assert_eq!(out.pools.len(), 2);
        let five = &out.pools[0];
        assert_eq!(five.id, "tokens_5h");
        assert_eq!(five.window, "5h");
        assert_eq!(five.unit, "%");
        assert_eq!(five.limit, 100);
        assert_eq!(five.used, 30.0);
        assert_eq!(five.remaining, 70.0);
        assert_eq!(five.state, "active");
        assert!(!five.unlimited);
        assert_eq!(
            five.reset_at.as_deref(),
            Some(crate::time::rfc3339_from_unix(1_766_500_000).as_str())
        );
        let week = &out.pools[1];
        assert_eq!(week.id, "tokens_week");
        assert_eq!(week.window, "week");
        assert_eq!(week.used, 60.0);
        assert_eq!(week.remaining, 40.0);
    }

    #[test]
    fn zhipu_coding_old_plan_single_window_and_credit_limit() {
        let out = balance(
            "zhipu_coding_quota",
            json!({"success": true, "data": {"limits": [
                {"type": "TOKENS_LIMIT", "unit": 3, "percentage": 10}
            ]}}),
            None,
        );
        assert_eq!(out.pools.len(), 1);
        assert_eq!(out.pools[0].window, "5h");
        assert!(out.pools[0].reset_at.is_none());

        let out = balance(
            "zhipu_coding_quota",
            json!({"success": true, "data": {"limits": [
                {"type": "credit_limit", "unit": 6, "percentage": 25},
                {"type": "UNKNOWN_LIMIT", "unit": 3, "percentage": 90}
            ]}}),
            None,
        );
        assert_eq!(out.pools.len(), 1);
        assert_eq!(out.pools[0].id, "tokens_week");
        assert_eq!(out.pools[0].used, 25.0);
    }

    #[test]
    fn zhipu_coding_missing_unit_uses_reset_time_heuristic() {
        let out = balance(
            "zhipu_coding_quota",
            json!({"success": true, "data": {"limits": [
                {"type": "TOKENS_LIMIT", "percentage": 50, "nextResetTime": 1_767_000_000_000i64},
                {"type": "TOKENS_LIMIT", "percentage": 20, "nextResetTime": 1_766_500_000_000i64}
            ]}}),
            None,
        );
        assert_eq!(out.pools.len(), 2);
        assert_eq!(out.pools[0].id, "tokens_5h");
        assert_eq!(out.pools[0].used, 20.0, "更早重置的进 5h");
        assert_eq!(out.pools[1].id, "tokens_week");
        assert_eq!(out.pools[1].used, 50.0);

        // 无重置时间优先 5h；第三个无法归类时跳过。
        let out = balance(
            "zhipu_coding_quota",
            json!({"success": true, "data": {"limits": [
                {"type": "TOKENS_LIMIT", "percentage": 11},
                {"type": "TOKENS_LIMIT", "percentage": 22, "nextResetTime": 1_766_500_000_000i64},
                {"type": "TOKENS_LIMIT", "percentage": 33, "nextResetTime": 1_767_000_000_000i64}
            ]}}),
            None,
        );
        assert_eq!(out.pools.len(), 2);
        assert_eq!(out.pools[0].id, "tokens_5h");
        assert_eq!(out.pools[0].used, 11.0);
        assert_eq!(out.pools[1].id, "tokens_week");
        assert_eq!(out.pools[1].used, 22.0);
    }

    #[test]
    fn zhipu_coding_no_active_plan_and_other_business_errors() {
        let out = parse_balance(
            "zhipu_coding_quota",
            &json!({"success": false, "msg": "当前用户不存在coding plan"}),
            None,
        );
        assert!(matches!(out, Ok(ParseOutput::NoActivePlan)), "{out:?}");
        for msg in [
            "No coding plan subscribed",
            "user does not have a coding-plan",
            "not found: coding plan",
        ] {
            let out = parse_balance(
                "zhipu_coding_quota",
                &json!({"success": false, "msg": msg}),
                None,
            );
            assert!(
                matches!(out, Ok(ParseOutput::NoActivePlan)),
                "{msg}: {out:?}"
            );
        }
        assert!(parse(
            "zhipu_coding_quota",
            json!({"success": false, "msg": "系统繁忙"})
        )
        .is_err());
        assert!(parse("zhipu_coding_quota", json!({"success": false})).is_err());
    }

    #[test]
    fn zhipu_coding_reset_time_conversion() {
        for (value, expect_reset) in [
            (json!(1_766_500_000_000i64), true),
            (json!(0), false),
            (json!(-5), false),
            (json!(null), false),
            (json!(1_766_500_000i64), false),
            (json!(500), false),
        ] {
            let out = balance(
                "zhipu_coding_quota",
                json!({"success": true, "data": {"limits": [
                    {"type": "TOKENS_LIMIT", "unit": 3, "percentage": 1, "nextResetTime": value}
                ]}}),
                None,
            );
            let reset = out.pools[0].reset_at.as_deref();
            if expect_reset {
                assert_eq!(
                    reset,
                    Some(crate::time::rfc3339_from_unix(1_766_500_000).as_str())
                );
            } else {
                assert_eq!(reset, None, "nextResetTime={value}");
            }
        }
        let out = balance(
            "zhipu_coding_quota",
            json!({"success": true, "data": {"limits": [
                {"type": "TOKENS_LIMIT", "unit": 3, "percentage": 1}
            ]}}),
            None,
        );
        assert!(out.pools[0].reset_at.is_none());
    }

    #[test]
    fn zhipu_coding_percentage_boundaries_and_invalid() {
        let out = balance(
            "zhipu_coding_quota",
            json!({"success": true, "data": {"limits": [
                {"type": "TOKENS_LIMIT", "unit": 3, "percentage": -5},
                {"type": "TOKENS_LIMIT", "unit": 6, "percentage": 120}
            ]}}),
            None,
        );
        assert_eq!(out.pools[0].used, 0.0);
        assert_eq!(out.pools[0].remaining, 100.0);
        assert_eq!(out.pools[0].state, "active");
        assert_eq!(out.pools[1].used, 100.0);
        assert_eq!(out.pools[1].remaining, 0.0);
        assert_eq!(out.pools[1].state, "exhausted");
        assert!(parse(
            "zhipu_coding_quota",
            json!({"success": true, "data": {"limits": [
                {"type": "TOKENS_LIMIT", "unit": 3, "percentage": "abc"}
            ]}})
        )
        .is_err());
        assert!(parse(
            "zhipu_coding_quota",
            json!({"success": true, "data": {"limits": [{"type": "TOKENS_LIMIT", "unit": 3}]}})
        )
        .is_err());
        assert!(parse("zhipu_coding_quota", json!({"success": true})).is_err());
    }

    fn minimax_fixture() -> Value {
        json!({
            "base_resp": {"status_code": 0, "status_msg": "success"},
            "model_remains": [
                {
                    "model_name": "general",
                    "current_interval_remaining_percent": 70,
                    "end_time": 1_766_500_000_000i64,
                    "current_weekly_status": 1,
                    "current_weekly_remaining_percent": 40,
                    "weekly_end_time": 1_767_000_000_000i64
                },
                {
                    "model_name": "video",
                    "current_interval_remaining_percent": 10,
                    "end_time": 1_766_500_000_000i64,
                    "current_weekly_status": 1,
                    "current_weekly_remaining_percent": 10
                }
            ]
        })
    }

    #[test]
    fn minimax_parses_general_interval_and_weekly_pools() {
        let out = balance("minimax_coding_quota", minimax_fixture(), None);
        assert!(out.items.is_empty());
        assert_eq!(out.pools.len(), 2);
        let five = &out.pools[0];
        assert_eq!(five.id, "interval_5h");
        assert_eq!(five.window, "5h");
        assert_eq!(five.unit, "%");
        assert_eq!(five.limit, 100);
        assert_eq!(five.remaining, 70.0);
        assert_eq!(five.used, 30.0);
        assert_eq!(five.state, "active");
        assert_eq!(
            five.reset_at.as_deref(),
            Some(crate::time::rfc3339_from_unix(1_766_500_000).as_str())
        );
        let week = &out.pools[1];
        assert_eq!(week.id, "weekly");
        assert_eq!(week.window, "week");
        assert_eq!(week.remaining, 40.0);
        assert_eq!(week.used, 60.0);
        assert_eq!(
            week.reset_at.as_deref(),
            Some(crate::time::rfc3339_from_unix(1_767_000_000).as_str())
        );
    }

    #[test]
    fn minimax_weekly_status_rules() {
        let make = |status: Value, remaining: Value| {
            json!({
                "base_resp": {"status_code": 0},
                "model_remains": [{
                    "model_name": "general",
                    "current_interval_remaining_percent": 50,
                    "current_weekly_status": status,
                    "current_weekly_remaining_percent": remaining
                }]
            })
        };
        // status=2 返回且 remaining=0 → used=100 → exhausted。
        let out = balance("minimax_coding_quota", make(json!(2), json!(0)), None);
        assert_eq!(out.pools.len(), 2);
        assert_eq!(out.pools[1].remaining, 0.0);
        assert_eq!(out.pools[1].used, 100.0);
        assert_eq!(out.pools[1].state, "exhausted");
        // status=3 跳过；缺失也跳过。
        for status in [json!(3), json!(null)] {
            let out = balance(
                "minimax_coding_quota",
                make(status.clone(), json!(10)),
                None,
            );
            assert_eq!(out.pools.len(), 1, "status={status}");
            assert_eq!(out.pools[0].id, "interval_5h");
        }
        // status=1 但缺 weekly 字段 → 解析失败。
        assert!(parse(
            "minimax_coding_quota",
            json!({
                "base_resp": {"status_code": 0},
                "model_remains": [{
                    "model_name": "general",
                    "current_interval_remaining_percent": 50,
                    "current_weekly_status": 1
                }]
            })
        )
        .is_err());
    }

    #[test]
    fn minimax_filters_general_and_handles_empty() {
        let out = balance(
            "minimax_coding_quota",
            json!({
                "base_resp": {"status_code": 0},
                "model_remains": [{
                    "model_name": "video",
                    "current_interval_remaining_percent": 10
                }]
            }),
            None,
        );
        assert!(out.pools.is_empty());
        assert!(out.items.is_empty());

        let out = balance(
            "minimax_coding_quota",
            json!({"base_resp": {"status_code": 0}, "model_remains": []}),
            None,
        );
        assert!(out.pools.is_empty());
    }

    #[test]
    fn minimax_rejects_business_errors_and_missing_fields() {
        let mut payload = minimax_fixture();
        payload["base_resp"]["status_code"] = json!(1001);
        assert!(parse("minimax_coding_quota", payload).is_err());
        assert!(parse("minimax_coding_quota", json!({"model_remains": []})).is_err());
        assert!(parse(
            "minimax_coding_quota",
            json!({"base_resp": {"status_code": 0}})
        )
        .is_err());
        let mut missing_interval = minimax_fixture();
        missing_interval["model_remains"][0]
            .as_object_mut()
            .unwrap()
            .remove("current_interval_remaining_percent");
        assert!(parse("minimax_coding_quota", missing_interval).is_err());
    }

    #[test]
    fn minimax_clamps_percentages() {
        let make = |remaining: Value| {
            json!({
                "base_resp": {"status_code": 0},
                "model_remains": [{
                    "model_name": "general",
                    "current_interval_remaining_percent": remaining,
                    "current_weekly_status": 3
                }]
            })
        };
        let high = balance("minimax_coding_quota", make(json!(120)), None);
        assert_eq!(high.pools[0].remaining, 100.0);
        assert_eq!(high.pools[0].used, 0.0);
        assert_eq!(high.pools[0].state, "active");
        let low = balance("minimax_coding_quota", make(json!(-5)), None);
        assert_eq!(low.pools[0].remaining, 0.0);
        assert_eq!(low.pools[0].used, 100.0);
        assert_eq!(low.pools[0].state, "exhausted");
        assert!(parse("minimax_coding_quota", make(json!("NaN"))).is_err());
    }

    #[test]
    fn minimax_reset_time_zero_or_missing_is_null() {
        for value in [json!(0), json!(-10), json!(null)] {
            let payload = json!({
                "base_resp": {"status_code": 0},
                "model_remains": [{
                    "model_name": "general",
                    "current_interval_remaining_percent": 50,
                    "end_time": value
                }]
            });
            let out = balance("minimax_coding_quota", payload, None);
            assert!(out.pools[0].reset_at.is_none(), "end_time={value}");
        }
    }

    #[test]
    fn kimi_coding_parses_legacy_limits_and_usage() {
        let out = balance(
            "kimi_coding_quota",
            json!({
                "limits": [{"detail": {"limit": "100", "remaining": "77", "resetTime": "2030-01-01T05:00:00Z"}}],
                "usage": {"limit": 100, "remaining": 40, "resetTime": "2030-01-08T00:00:00Z"}
            }),
            None,
        );
        assert!(out.items.is_empty());
        assert_eq!(out.pools.len(), 2);
        let five = &out.pools[0];
        assert_eq!(five.id, "tokens_5h");
        assert_eq!(five.window, "5h");
        assert!((five.used - 23.0).abs() < 1e-9);
        assert!((five.remaining - 77.0).abs() < 1e-9);
        assert_eq!(five.reset_at.as_deref(), Some("2030-01-01T05:00:00Z"));
        let week = &out.pools[1];
        assert_eq!(week.id, "tokens_week");
        assert_eq!(week.window, "week");
        assert!((week.used - 60.0).abs() < 1e-9);
        assert_eq!(week.reset_at.as_deref(), Some("2030-01-08T00:00:00Z"));
    }

    #[test]
    fn kimi_coding_parses_ratio_fields_without_inventing_weekly() {
        let out = balance(
            "kimi_coding_quota",
            json!({"usages": {
                "limit_5h": {"used_ratio": 0.23, "reset_time": "2030-01-01T05:00:00Z"},
                "limit_month_total": {"used_ratio": 0.4, "reset_time": "2030-02-01T00:00:00Z"},
                "limit_month_code": {"used_ratio": 0.35, "reset_time": "2030-02-01T00:00:00Z"}
            }}),
            None,
        );
        assert_eq!(out.pools.len(), 3);
        assert_eq!(out.pools[0].id, "tokens_5h");
        assert_eq!(out.pools[0].window, "5h");
        assert!((out.pools[0].used - 23.0).abs() < 1e-9);
        assert_eq!(out.pools[1].id, "tokens_month_total");
        assert_eq!(out.pools[1].window, "month_total");
        assert!((out.pools[1].used - 40.0).abs() < 1e-9);
        assert_eq!(out.pools[2].id, "tokens_month_code");
        assert_eq!(out.pools[2].window, "month_code");
        assert!((out.pools[2].used - 35.0).abs() < 1e-9);

        let out = balance(
            "kimi_coding_quota",
            json!({"usages": {
                "limit_5h": {"used_ratio": 0, "reset_time": "2030-01-01T05:00:00Z"},
                "limit_7d": {"used_ratio": "0.6", "reset_time": "2030-01-08T00:00:00Z"}
            }}),
            None,
        );
        assert_eq!(out.pools.len(), 2);
        assert_eq!(out.pools[0].used, 0.0);
        assert_eq!(out.pools[1].id, "tokens_week");
        assert!((out.pools[1].used - 60.0).abs() < 1e-9);
    }

    #[test]
    fn kimi_coding_legacy_takes_precedence_and_invalid_ratio_skipped() {
        let out = balance(
            "kimi_coding_quota",
            json!({
                "limits": [{"detail": {"limit": "100", "remaining": "75"}}],
                "usage": {"limit": "100", "remaining": "40"},
                "usages": {
                    "limit_5h": {"used_ratio": 0},
                    "limit_7d": {"used_ratio": 0}
                }
            }),
            None,
        );
        assert_eq!(out.pools.len(), 2);
        assert!((out.pools[0].used - 25.0).abs() < 1e-9);
        assert!((out.pools[1].used - 60.0).abs() < 1e-9);

        let out = balance(
            "kimi_coding_quota",
            json!({"usages": {
                "limit_5h": null,
                "limit_7d": {"reset_time": "2030-01-08T00:00:00Z"},
                "limit_month_total": {"used_ratio": "NaN"},
                "limit_month_code": {"used_ratio": -0.1}
            }}),
            None,
        );
        assert!(out.pools.is_empty());

        let out = balance(
            "kimi_coding_quota",
            json!({"usages": {
                "limit_5h": {"used_ratio": 2.5},
                "limit_7d": {"used_ratio": 0.0000001}
            }}),
            None,
        );
        assert_eq!(out.pools[0].used, 100.0);
        assert_eq!(out.pools[0].remaining, 0.0);
        assert_eq!(out.pools[0].state, "exhausted");
        assert!(out.pools[1].used > 0.0);

        for invalid in [json!({}), json!({"limits": "x"}), json!([])] {
            assert!(parse("kimi_coding_quota", invalid).is_err());
        }
    }

    #[test]
    fn kimi_coding_reset_time_formats() {
        let epoch = crate::time::rfc3339_from_unix(1_766_500_000);
        for (value, expected) in [
            (json!("2026-12-23T07:00:00Z"), Some("2026-12-23T07:00:00Z")),
            (
                json!("2026-12-23T07:00:00.500Z"),
                Some("2026-12-23T07:00:00Z"),
            ),
            (json!(1_766_500_000_000i64), Some(epoch.as_str())),
            (json!(1_766_500_000i64), Some(epoch.as_str())),
            (json!(0), None),
            (json!(-5), None),
            (json!(null), None),
            (json!("not-a-date"), None),
        ] {
            let out = balance(
                "kimi_coding_quota",
                json!({"usages": {"limit_5h": {"used_ratio": 0.1, "reset_time": value}}}),
                None,
            );
            assert_eq!(out.pools[0].reset_at.as_deref(), expected, "{value}");
        }
    }

    #[test]
    fn balance_and_quota_outputs_stay_separate() {
        let wallet = balance("deepseek_balance", deepseek_fixture(), None);
        assert!(!wallet.items.is_empty());
        assert!(wallet.pools.is_empty());
        let quota = balance("zhipu_coding_quota", zhipu_coding_fixture(), None);
        assert!(quota.items.is_empty());
        assert!(!quota.pools.is_empty());
    }

    #[test]
    fn unknown_adapter_is_rejected() {
        assert!(parse("no_such_adapter", json!({})).is_err());
    }
}
