//! 接入方模板（M2.1）：谁提供 API、默认协议面与地址、品牌资产、推荐模型。
//!
//! 目录是仓库里的 `gateway/provider-presets.json`，编译期嵌进二进制，`GET /admin/presets` 只读给出。
//! 为什么不进登记库：它是产品知识，跟版本走，不需要迁移，也没有「谁能改模板」的权限问题。

use std::collections::BTreeMap;
use std::sync::OnceLock;

use serde::{Deserialize, Serialize};

const PRESETS_JSON: &str = include_str!("../provider-presets.json");

/// 目录里允许的协议面：与 `registry::NativeFormat` 一一对应。
pub const ALLOWED_PROTOCOLS: [&str; 3] = ["anthropic_messages", "openai_chat", "openai_responses"];

/// 模板卡上的小标签：官方 / 云厂商 / 聚合网关。custom 这类空壳模板不填。
pub const ALLOWED_CATEGORIES: [&str; 3] = ["official", "cloud", "aggregator"];

/// 拉模型列表时怎么带密钥：Bearer（多数）、Anthropic 头（x-api-key + anthropic-version）、不用密钥。
pub const ALLOWED_MODELS_AUTH: [&str; 3] = ["bearer", "anthropic", "none"];

/// 余额 / 额度查询能力（M2.6）：状态、适配器闭集、鉴权方式与不支持原因。
pub const ALLOWED_BALANCE_STATUSES: [&str; 2] = ["supported", "unsupported"];
pub const ALLOWED_BALANCE_ADAPTERS: [&str; 8] = [
    "deepseek_balance",
    "openrouter_credits",
    "moonshot_balance",
    "siliconflow_balance",
    "zhipu_balance",
    "zhipu_coding_quota",
    "minimax_coding_quota",
    "kimi_coding_quota",
];
pub const ALLOWED_BALANCE_AUTH: [&str; 4] = ["bearer", "raw_authorization", "x_api_key", "none"];
pub const ALLOWED_BALANCE_REASONS: [&str; 5] = [
    "requires_admin_key",
    "requires_cloud_credentials",
    "no_public_api",
    "inference_key_not_accepted",
    "custom_required",
];
/// 余额请求可以带的固定头白名单；其余（尤其是凭证 / 转发头）一律拒绝。
pub const ALLOWED_BALANCE_HEADERS: [&str; 5] = [
    "accept",
    "content-type",
    "accept-language",
    "user-agent",
    "anthropic-version",
];
pub const BALANCE_URL_MAX_CHARS: usize = 2048;
pub const BALANCE_HEADERS_MAX: usize = 5;
pub const BALANCE_HEADER_VALUE_MAX_CHARS: usize = 256;
pub const BALANCE_TIMEOUT_MIN_MS: u64 = 1000;
pub const BALANCE_TIMEOUT_MAX_MS: u64 = 15000;
pub const BALANCE_TIMEOUT_DEFAULT_MS: u64 = 5000;
pub const BALANCE_MAX_RESPONSE_MIN_BYTES: usize = 1024;
pub const BALANCE_MAX_RESPONSE_MAX_BYTES: usize = 262144;
pub const BALANCE_MAX_RESPONSE_DEFAULT_BYTES: usize = 65536;
pub const BALANCE_PARSER_VERSION: u32 = 1;

/// 推荐模型最多带多少个思考档位：与 admin apply 对 endpoint 的上限一致。
const MAX_EFFORT_LEVELS: usize = 16;

/// 上游动态跟踪（M15）：模板可登记的价格 / 模型 / 产品 / 更新日志来源类型。
pub const ALLOWED_SOURCE_KINDS: [&str; 4] = ["price", "model", "product", "changelog"];
/// 数据源优先级范围（M15.1）：数值大的先跟踪，同值按 source_id；缺省 0。
pub const SOURCE_PRIORITY_MIN: i64 = 0;
pub const SOURCE_PRIORITY_MAX: i64 = 10_000;
const MAX_DATA_SOURCES: usize = 32;
const MAX_SOURCE_ID_CHARS: usize = 64;
const MAX_SOURCE_URL_CHARS: usize = 2048;
const MAX_SOURCE_LABEL_CHARS: usize = 128;
const MAX_SOURCE_HINT_CHARS: usize = 500;

fn default_source_enabled() -> bool {
    true
}

/// 模板里的一个上游数据源（M15.1）：只给管理面跟踪任务登记公开页面，模板本身不抓取。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PresetDataSource {
    pub source_id: String,
    pub kind: String,
    pub url: String,
    #[serde(default)]
    pub label: String,
    #[serde(default)]
    pub extract_hint: String,
    #[serde(default = "default_source_enabled")]
    pub enabled_by_default: bool,
    /// 优先级（M15.1）：0–10000，缺省 0；数值大的先跟踪，同值按 source_id 升序。
    #[serde(default)]
    pub priority: i64,
}

/// 模板里的一个推荐模型：只是建议，新建接入点时预填，人还可以改。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PresetModel {
    pub client: String,
    pub upstream: String,
    #[serde(default)]
    pub context_window: Option<i64>,
    #[serde(default)]
    pub max_output_tokens: Option<i64>,
    #[serde(default)]
    pub input_modalities: Vec<String>,
    /// 思考档位（M2.1 补）：与 endpoint 的 effort_levels 同一套命名规则；空数组表示模板没给。
    #[serde(default)]
    pub effort_levels: Vec<String>,
    #[serde(default)]
    pub effort_default: Option<String>,
}

/// 模板里的余额 / 额度查询能力声明（M2.6）：固定 URL + 鉴权枚举 + 编译期适配器。
///
/// 支持时必填 `status` / `adapter` / `parser_version` / `url` / `auth`；不支持时只写
/// `status` / `reason`，不得带支持字段。字段约束见设计 §5.1 与 [`validate`]。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct PresetBalance {
    pub status: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub adapter: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub parser_version: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub auth: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub headers: Option<BTreeMap<String, String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub timeout_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_response_bytes: Option<usize>,
    #[serde(default)]
    pub experimental: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub currency_hint: Option<String>,
}

impl PresetBalance {
    /// 查询总超时（毫秒）；模板省略时用 5000。
    pub fn timeout_ms(&self) -> u64 {
        self.timeout_ms.unwrap_or(BALANCE_TIMEOUT_DEFAULT_MS)
    }

    /// 响应体读取上限（字节）；模板省略时用 65536。
    pub fn max_response_bytes(&self) -> usize {
        self.max_response_bytes
            .unwrap_or(BALANCE_MAX_RESPONSE_DEFAULT_BYTES)
    }
}

/// 一个接入方模板。字段含义见 provider-presets.json 顶部的 `_schema`。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Preset {
    pub preset_id: String,
    pub name: String,
    #[serde(default)]
    pub family: Option<String>,
    /// 小标签用的归类（设计 4.3）：official / cloud / aggregator；空壳模板可以不填。
    #[serde(default)]
    pub category: Option<String>,
    pub protocols: Vec<String>,
    /// 按协议面各给一个默认地址：同一家不同协议面地址不同（DeepSeek 就是）。
    pub base_urls: BTreeMap<String, String>,
    pub icon_key: String,
    pub brand_color: String,
    #[serde(default)]
    pub website: Option<String>,
    #[serde(default)]
    pub api_key_url: Option<String>,
    /// 获取模型列表的地址（GET，OpenAI 兼容的 {"data":[{"id":...}]}）；空壳模板可以不填，界面退回 default_models。
    #[serde(default)]
    pub models_url: Option<String>,
    /// 拉模型列表怎么带密钥：bearer / anthropic / none；写了 models_url 就必须写它。
    #[serde(default)]
    pub models_auth: Option<String>,
    #[serde(default)]
    pub default_models: Vec<PresetModel>,
    /// 上游动态跟踪来源（M15.1）；老模板没有这个字段时按空列表处理。
    #[serde(default)]
    pub data_sources: Vec<PresetDataSource>,
    /// 余额 / 额度查询能力（M2.6）；老模板没有这个字段时解析为 None（按不支持处理）。
    #[serde(default)]
    pub balance: Option<PresetBalance>,
}

#[derive(Deserialize)]
struct PresetFile {
    presets: Vec<Preset>,
}

fn parse(text: &str) -> Result<Vec<Preset>, String> {
    let file: PresetFile = serde_json::from_str(text)
        .map_err(|error| format!("provider-presets.json 解析失败：{error}"))?;
    let problems = validate(&file.presets);
    if !problems.is_empty() {
        return Err(problems.join("；"));
    }
    Ok(file.presets)
}

/// 目录自检：形状与约定。新增一家时不必改代码，但下面每一条都得成立。
pub fn validate(presets: &[Preset]) -> Vec<String> {
    let mut problems = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    for preset in presets {
        let id = &preset.preset_id;
        if !seen.insert(id.clone()) {
            problems.push(format!("模板 id 重复：{id}"));
        }
        let id_ok = !id.is_empty()
            && id
                .chars()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_');
        if !id_ok {
            problems.push(format!(
                "模板 id 只能用大写字母以外的小写字母、数字、- 与 _：{id}"
            ));
        }
        if let Some(category) = &preset.category {
            if !ALLOWED_CATEGORIES.contains(&category.as_str()) {
                problems.push(format!(
                    "{id} 的 category 只能是 {}：{category}",
                    ALLOWED_CATEGORIES.join(" / ")
                ));
            }
        }
        if preset.protocols.is_empty() {
            problems.push(format!("{id} 没写 protocols"));
        }
        for protocol in &preset.protocols {
            if !ALLOWED_PROTOCOLS.contains(&protocol.as_str()) {
                problems.push(format!("{id} 的协议面不认识：{protocol}"));
            }
        }
        for protocol in &preset.protocols {
            match preset.base_urls.get(protocol) {
                None => problems.push(format!("{id} 缺 {protocol} 的默认地址")),
                Some(url) => {
                    // custom 是空壳模板，地址留给人填；其余必须 https。
                    if id != "custom" && !url.starts_with("https://") {
                        problems.push(format!("{id} 的 {protocol} 默认地址必须是 https：{url}"));
                    }
                }
            }
        }
        match (&preset.models_url, &preset.models_auth) {
            (Some(url), Some(auth)) => {
                if !url.starts_with("https://") {
                    problems.push(format!("{id} 的 models_url 必须是 https：{url}"));
                }
                if !ALLOWED_MODELS_AUTH.contains(&auth.as_str()) {
                    problems.push(format!(
                        "{id} 的 models_auth 只能是 {}：{auth}",
                        ALLOWED_MODELS_AUTH.join(" / ")
                    ));
                }
            }
            (Some(_), None) => problems.push(format!("{id} 写了 models_url 却没写 models_auth")),
            (None, Some(_)) => problems.push(format!("{id} 写了 models_auth 却没写 models_url")),
            (None, None) => {}
        }
        if !valid_color(&preset.brand_color) {
            problems.push(format!(
                "{id} 的 brand_color 要是 #RRGGBB：{}",
                preset.brand_color
            ));
        }
        if preset.data_sources.len() > MAX_DATA_SOURCES {
            problems.push(format!("{id} 的 data_sources 最多 {MAX_DATA_SOURCES} 条"));
        }
        let mut seen_sources = std::collections::BTreeSet::new();
        for source in &preset.data_sources {
            let source_id = source.source_id.as_str();
            let id_ok = !source_id.is_empty()
                && source_id.len() <= MAX_SOURCE_ID_CHARS
                && source_id
                    .chars()
                    .next()
                    .map(|c| c.is_ascii_lowercase() || c.is_ascii_digit())
                    .unwrap_or(false)
                && source_id
                    .chars()
                    .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_');
            if !id_ok {
                problems.push(format!(
                    "{id} 的数据源编号非法：{source_id}（小写字母或数字开头，只含小写字母、数字、- _，最长 {MAX_SOURCE_ID_CHARS}）"
                ));
            } else if !seen_sources.insert(source_id.to_string()) {
                problems.push(format!("{id} 的数据源编号重复：{source_id}"));
            }
            if !ALLOWED_SOURCE_KINDS.contains(&source.kind.as_str()) {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 类型不合法：{}（只能是 {}）",
                    source.kind,
                    ALLOWED_SOURCE_KINDS.join(" / ")
                ));
            }
            let url = source.url.trim();
            let host_part = url
                .strip_prefix("https://")
                .unwrap_or("")
                .split(['/', '?', '#'])
                .next()
                .unwrap_or("");
            if !url.starts_with("https://")
                || url.len() > MAX_SOURCE_URL_CHARS
                || url.chars().any(|c| c.is_whitespace() || c.is_control())
            {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 网址必须是 https 且不超过 {MAX_SOURCE_URL_CHARS} 字：{}",
                    source.url
                ));
            } else if host_part.contains('@') {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 网址不能内嵌用户名或密码"
                ));
            }
            let label = source.label.trim();
            if label.is_empty() || label.chars().count() > MAX_SOURCE_LABEL_CHARS {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 名称必填且最长 {MAX_SOURCE_LABEL_CHARS} 字"
                ));
            } else if source.label.chars().any(|c| c.is_control()) {
                problems.push(format!("{id} 的数据源 {source_id} 名称不能有控制字符"));
            }
            if source.extract_hint.chars().count() > MAX_SOURCE_HINT_CHARS {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 抽取提示最长 {MAX_SOURCE_HINT_CHARS} 字"
                ));
            } else if source.extract_hint.chars().any(|c| c.is_control()) {
                problems.push(format!("{id} 的数据源 {source_id} 抽取提示不能有控制字符"));
            }
            if !(SOURCE_PRIORITY_MIN..=SOURCE_PRIORITY_MAX).contains(&source.priority) {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 优先级必须在 {SOURCE_PRIORITY_MIN}–{SOURCE_PRIORITY_MAX}：{}",
                    source.priority
                ));
            }
        }
        for model in &preset.default_models {
            if model.client.trim().is_empty() || model.upstream.trim().is_empty() {
                problems.push(format!("{id} 有一个推荐模型缺 client 或 upstream"));
            }
            if model.effort_levels.len() > MAX_EFFORT_LEVELS {
                problems.push(format!(
                    "{id} 的 {} 思考档位最多 {MAX_EFFORT_LEVELS} 个",
                    model.client
                ));
            }
            let mut seen_levels = std::collections::BTreeSet::new();
            for level in &model.effort_levels {
                if !valid_effort_level(level) {
                    problems.push(format!(
                        "{id} 的 {} 有一个不合法档位：{level}（小写字母开头，只能小写字母、数字、- 与 _，最长 32）",
                        model.client
                    ));
                }
                if !seen_levels.insert(level) {
                    problems.push(format!("{id} 的 {} 思考档位重复：{level}", model.client));
                }
            }
            if let Some(default_level) = &model.effort_default {
                if model.effort_levels.is_empty() {
                    problems.push(format!(
                        "{id} 的 {} 写了默认档位 {default_level}，却没给 effort_levels",
                        model.client
                    ));
                } else if !model.effort_levels.contains(default_level) {
                    problems.push(format!(
                        "{id} 的 {} 默认档位 {default_level} 不在 effort_levels 里",
                        model.client
                    ));
                }
            }
        }
        if let Some(balance) = &preset.balance {
            validate_balance(id, balance, &mut problems);
        }
    }
    problems
}

/// 校验模板的 `balance` 块（设计 §5.1）。
fn validate_balance(id: &str, balance: &PresetBalance, problems: &mut Vec<String>) {
    match balance.status.as_str() {
        "supported" => validate_supported_balance(id, balance, problems),
        "unsupported" => validate_unsupported_balance(id, balance, problems),
        other => problems.push(format!(
            "{id} 的 balance.status 只能是 {}：{other}",
            ALLOWED_BALANCE_STATUSES.join(" / ")
        )),
    }
}

fn validate_supported_balance(id: &str, balance: &PresetBalance, problems: &mut Vec<String>) {
    match &balance.adapter {
        None => problems.push(format!("{id} 的 balance 缺 adapter")),
        Some(adapter) if !ALLOWED_BALANCE_ADAPTERS.contains(&adapter.as_str()) => {
            problems.push(format!(
                "{id} 的 balance.adapter 不认识：{adapter}（只能是 {}）",
                ALLOWED_BALANCE_ADAPTERS.join(" / ")
            ))
        }
        Some(_) => {}
    }
    match balance.parser_version {
        None => problems.push(format!("{id} 的 balance 缺 parser_version")),
        Some(version) if version != BALANCE_PARSER_VERSION => problems.push(format!(
            "{id} 的 balance.parser_version 只接受 {BALANCE_PARSER_VERSION}：{version}"
        )),
        Some(_) => {}
    }
    match &balance.url {
        None => problems.push(format!("{id} 的 balance 缺 url")),
        Some(url) => validate_balance_url(id, url, problems),
    }
    match &balance.auth {
        None => problems.push(format!("{id} 的 balance 缺 auth")),
        Some(auth) if !ALLOWED_BALANCE_AUTH.contains(&auth.as_str()) => problems.push(format!(
            "{id} 的 balance.auth 只能是 {}：{auth}",
            ALLOWED_BALANCE_AUTH.join(" / ")
        )),
        Some(_) => {}
    }
    if let Some(headers) = &balance.headers {
        validate_balance_headers(id, headers, problems);
    }
    if let Some(timeout_ms) = balance.timeout_ms {
        if !(BALANCE_TIMEOUT_MIN_MS..=BALANCE_TIMEOUT_MAX_MS).contains(&timeout_ms) {
            problems.push(format!(
                "{id} 的 balance.timeout_ms 必须在 {BALANCE_TIMEOUT_MIN_MS}–{BALANCE_TIMEOUT_MAX_MS} 之间：{timeout_ms}"
            ));
        }
    }
    if let Some(max_response_bytes) = balance.max_response_bytes {
        if !(BALANCE_MAX_RESPONSE_MIN_BYTES..=BALANCE_MAX_RESPONSE_MAX_BYTES)
            .contains(&max_response_bytes)
        {
            problems.push(format!(
                "{id} 的 balance.max_response_bytes 必须在 {BALANCE_MAX_RESPONSE_MIN_BYTES}–{BALANCE_MAX_RESPONSE_MAX_BYTES} 之间：{max_response_bytes}"
            ));
        }
    }
    if let Some(currency_hint) = &balance.currency_hint {
        if !valid_currency_hint(currency_hint) {
            problems.push(format!(
                "{id} 的 balance.currency_hint 要是 3 位大写币种：{currency_hint}"
            ));
        }
    }
}

fn validate_unsupported_balance(id: &str, balance: &PresetBalance, problems: &mut Vec<String>) {
    match &balance.reason {
        None => problems.push(format!("{id} 的 balance 是 unsupported，缺 reason")),
        Some(reason) if !ALLOWED_BALANCE_REASONS.contains(&reason.as_str()) => {
            problems.push(format!(
                "{id} 的 balance.reason 不认识：{reason}（只能是 {}）",
                ALLOWED_BALANCE_REASONS.join(" / ")
            ))
        }
        Some(_) => {}
    }
    let fields = [
        ("adapter", balance.adapter.is_some()),
        ("parser_version", balance.parser_version.is_some()),
        ("url", balance.url.is_some()),
        ("auth", balance.auth.is_some()),
        ("headers", balance.headers.is_some()),
        ("currency_hint", balance.currency_hint.is_some()),
        ("timeout_ms", balance.timeout_ms.is_some()),
        ("max_response_bytes", balance.max_response_bytes.is_some()),
    ];
    for (field, present) in fields {
        if present {
            problems.push(format!(
                "{id} 的 balance 是 unsupported，不能同时写 {field}"
            ));
        }
    }
}

fn validate_balance_url(id: &str, url: &str, problems: &mut Vec<String>) {
    if url.chars().count() > BALANCE_URL_MAX_CHARS {
        problems.push(format!(
            "{id} 的 balance.url 最长 {BALANCE_URL_MAX_CHARS} 字"
        ));
    }
    if url.chars().any(|c| c.is_whitespace() || c.is_control()) {
        problems.push(format!("{id} 的 balance.url 不能含空白或控制字符"));
    }
    if url.contains('{') || url.contains('}') {
        problems.push(format!("{id} 的 balance.url 不能含占位符：{url}"));
    }
    if !url.starts_with("https://") {
        problems.push(format!("{id} 的 balance.url 必须是 https：{url}"));
        return;
    }
    let Ok(parsed) = url::Url::parse(url) else {
        problems.push(format!("{id} 的 balance.url 不是合法网址：{url}"));
        return;
    };
    if parsed.scheme() != "https" {
        problems.push(format!("{id} 的 balance.url 必须是 https：{url}"));
        return;
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        problems.push(format!("{id} 的 balance.url 不能内嵌用户名或密码"));
    }
    match parsed.host() {
        None => problems.push(format!("{id} 的 balance.url 缺主机：{url}")),
        Some(url::Host::Ipv4(_)) | Some(url::Host::Ipv6(_)) => {
            problems.push(format!("{id} 的 balance.url 主机不能是 IP 字面量：{url}"))
        }
        Some(url::Host::Domain(domain)) => {
            let host = domain.trim_end_matches('.').to_ascii_lowercase();
            if host == "localhost" || host.ends_with(".localhost") {
                problems.push(format!("{id} 的 balance.url 主机不能是 localhost：{url}"));
            } else if host == "local" || host.ends_with(".local") {
                problems.push(format!("{id} 的 balance.url 主机不能是 *.local：{url}"));
            } else if host == "internal" || host.ends_with(".internal") {
                problems.push(format!("{id} 的 balance.url 主机不能是 *.internal：{url}"));
            } else if host.parse::<std::net::Ipv4Addr>().is_ok() {
                problems.push(format!("{id} 的 balance.url 主机不能是 IP 字面量：{url}"));
            }
        }
    }
}

fn validate_balance_headers(
    id: &str,
    headers: &BTreeMap<String, String>,
    problems: &mut Vec<String>,
) {
    if headers.len() > BALANCE_HEADERS_MAX {
        problems.push(format!(
            "{id} 的 balance.headers 最多 {BALANCE_HEADERS_MAX} 项"
        ));
    }
    let mut seen = std::collections::BTreeSet::new();
    for (name, value) in headers {
        let lower = name.to_ascii_lowercase();
        if !ALLOWED_BALANCE_HEADERS.contains(&lower.as_str()) {
            problems.push(format!(
                "{id} 的 balance.headers 不允许 {name}（只允许 {}）",
                ALLOWED_BALANCE_HEADERS.join(" / ")
            ));
        } else if !seen.insert(lower) {
            problems.push(format!("{id} 的 balance.headers 名称重复：{name}"));
        }
        if value.contains('\r') || value.contains('\n') {
            problems.push(format!(
                "{id} 的 balance.headers 中 {name} 的值不能含 CR/LF"
            ));
        }
        if value.chars().count() > BALANCE_HEADER_VALUE_MAX_CHARS {
            problems.push(format!(
                "{id} 的 balance.headers 中 {name} 的值最长 {BALANCE_HEADER_VALUE_MAX_CHARS} 字"
            ));
        }
    }
}

/// 3 位大写币种。
pub fn valid_currency_hint(raw: &str) -> bool {
    raw.len() == 3 && raw.chars().all(|c| c.is_ascii_uppercase())
}

/// 与 admin apply 对 endpoint.effort_levels 的规则一致：小写字母开头，小写字母/数字/-/_，最长 32。
fn valid_effort_level(raw: &str) -> bool {
    let mut chars = raw.chars();
    match chars.next() {
        Some(first) if first.is_ascii_lowercase() => {}
        _ => return false,
    }
    raw.len() <= 32
        && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_')
}

fn valid_color(raw: &str) -> bool {
    raw.len() == 7 && raw.starts_with('#') && raw[1..].chars().all(|c| c.is_ascii_hexdigit())
}

fn cache() -> Result<&'static [Preset], String> {
    static CACHE: OnceLock<Result<Vec<Preset>, String>> = OnceLock::new();
    let parsed = CACHE.get_or_init(|| parse(PRESETS_JSON));
    match parsed {
        Ok(list) => Ok(list.as_slice()),
        Err(error) => Err(error.clone()),
    }
}

/// 全部模板。解析失败返回原因——接口据此报 500，不假装目录是空的。
pub fn all() -> Result<&'static [Preset], String> {
    cache()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_shipped_catalog_is_valid() {
        let presets = all().expect("随二进制的目录要能解析通过");
        assert!(presets.len() >= 8, "内置模板至少八家：{}", presets.len());
        for preset in presets {
            assert!(
                !preset.name.trim().is_empty(),
                "{} 缺名字",
                preset.preset_id
            );
            assert!(
                !preset.icon_key.trim().is_empty(),
                "{} 缺图标键",
                preset.preset_id
            );
        }
    }

    #[test]
    fn every_protocol_has_its_own_default_base_url() {
        for preset in all().expect("目录有效") {
            for protocol in &preset.protocols {
                let url = preset
                    .base_urls
                    .get(protocol)
                    .unwrap_or_else(|| panic!("{} 缺 {protocol} 地址", preset.preset_id));
                if preset.preset_id != "custom" {
                    assert!(
                        url.starts_with("https://"),
                        "{} 的 {protocol} 不是 https",
                        preset.preset_id
                    );
                }
            }
        }
    }

    #[test]
    fn the_catalog_carries_the_expected_deepseek_entry() {
        let presets = all().expect("目录有效");
        let deepseek = presets
            .iter()
            .find(|preset| preset.preset_id == "deepseek")
            .expect("内置要包含 DeepSeek");
        assert_eq!(
            deepseek.protocols,
            vec!["anthropic_messages", "openai_chat", "openai_responses"],
            "DeepSeek 的三种协议面（Messages / Chat Completions / Responses）"
        );
        assert_eq!(
            deepseek
                .base_urls
                .get("anthropic_messages")
                .map(String::as_str),
            Some("https://api.deepseek.com/anthropic")
        );
        assert_eq!(
            deepseek.base_urls.get("openai_chat").map(String::as_str),
            Some("https://api.deepseek.com")
        );
        assert_eq!(
            deepseek
                .base_urls
                .get("openai_responses")
                .map(String::as_str),
            Some("https://api.deepseek.com")
        );
        assert!(deepseek
            .default_models
            .iter()
            .any(|model| model.client == "deepseek-v4-pro"));
        assert!(presets
            .iter()
            .all(|preset| preset.preset_id != "no-such-provider"));
    }

    #[test]
    fn bad_catalogs_are_rejected_with_reasons() {
        let not_json = "{ nope";
        assert!(parse(not_json).is_err(), "不是 JSON 就要报错");

        let wrong_url = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "http://x"}, "icon_key": "k", "brand_color": "#12XZZZ"}]}"##;
        let error = parse(wrong_url).unwrap_err();
        assert!(error.contains("https"), "地址要 https：{error}");
        assert!(error.contains("brand_color"), "颜色形状错也要报：{error}");

        let unknown_protocol = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["grpc"],
            "base_urls": {"grpc": "https://x"}, "icon_key": "k", "brand_color": "#112233"}]}"##;
        let error = parse(unknown_protocol).unwrap_err();
        assert!(error.contains("协议面不认识"), "{error}");

        let unknown_category = r##"{"presets": [{"preset_id": "ok", "name": "n", "category": "vendor",
            "protocols": ["anthropic_messages"], "base_urls": {"anthropic_messages": "https://x"},
            "icon_key": "k", "brand_color": "#112233"}]}"##;
        let error = parse(unknown_category).unwrap_err();
        assert!(error.contains("category"), "小标签写错也要报：{error}");
    }

    /// DeepSeek 的推荐模型要跟随官方 GET /models 的元数据（2026-12-14 实测返回）。
    #[test]
    fn deepseek_models_match_the_published_metadata() {
        let presets = all().expect("目录有效");
        let deepseek = presets
            .iter()
            .find(|preset| preset.preset_id == "deepseek")
            .expect("内置要包含 DeepSeek");
        for model in &deepseek.default_models {
            assert_eq!(
                model.context_window,
                Some(1_048_576),
                "{} 的上下文",
                model.client
            );
            assert_eq!(
                model.max_output_tokens,
                Some(393_216),
                "{} 的输出上限",
                model.client
            );
            assert_eq!(
                model.effort_levels,
                vec!["low", "high", "max"],
                "{} 的思考档位",
                model.client
            );
            assert_eq!(
                model.effort_default.as_deref(),
                Some("high"),
                "{} 的默认档位",
                model.client
            );
        }
        let flash = deepseek
            .default_models
            .iter()
            .find(|model| model.client == "deepseek-flash")
            .expect("有 deepseek-flash");
        assert_eq!(
            flash.input_modalities,
            vec!["text", "image"],
            "flash 支持图片"
        );
        let pro = deepseek
            .default_models
            .iter()
            .find(|model| model.client == "deepseek-v4-pro")
            .expect("有 deepseek-v4-pro");
        assert_eq!(pro.input_modalities, vec!["text"], "v4-pro 仅文本");
    }

    /// 智谱两种接入方式各一份模板：协议面相同、Chat 地址与取 Key 页不同，模型参数按官方模型页。
    #[test]
    fn zhipu_splits_standard_api_and_coding_plan() {
        let presets = all().expect("目录有效");
        let standard = presets
            .iter()
            .find(|preset| preset.preset_id == "zhipu")
            .expect("内置要包含智谱标准 API");
        let coding = presets
            .iter()
            .find(|preset| preset.preset_id == "zhipu-coding")
            .expect("内置要包含智谱 Coding Plan");

        for preset in [standard, coding] {
            assert_eq!(
                preset.protocols,
                vec!["anthropic_messages", "openai_chat", "openai_responses"],
                "{} 的三种协议面",
                preset.preset_id
            );
            assert_eq!(
                preset
                    .base_urls
                    .get("anthropic_messages")
                    .map(String::as_str),
                Some("https://open.bigmodel.cn/api/anthropic"),
                "{} 的 Anthropic 地址",
                preset.preset_id
            );
            assert_eq!(
                preset.base_urls.get("openai_responses").map(String::as_str),
                Some("https://open.bigmodel.cn/api/v1"),
                "{} 的 Responses 地址",
                preset.preset_id
            );
            let model = &preset.default_models[0];
            assert_eq!(model.client, "glm-5.4");
            assert_eq!(model.context_window, Some(1_000_000));
            assert_eq!(model.max_output_tokens, Some(131_072));
            assert_eq!(model.effort_levels, vec!["low", "high", "max"]);
            assert_eq!(model.effort_default.as_deref(), Some("max"));
            assert_eq!(
                model.input_modalities,
                vec!["text", "image", "video", "file"]
            );
        }
        // 区分两家的地方：名字、Chat 地址、取 Key 页面
        assert_eq!(
            standard.base_urls.get("openai_chat").map(String::as_str),
            Some("https://open.bigmodel.cn/api/paas/v4")
        );
        assert_eq!(
            coding.base_urls.get("openai_chat").map(String::as_str),
            Some("https://open.bigmodel.cn/api/coding/paas/v4")
        );
        assert_ne!(standard.name, coding.name);
        assert_ne!(standard.api_key_url, coding.api_key_url);
        // 模型列表地址也按各自端点：标准 /api/paas/v4/models vs Coding Plan /api/coding/paas/v4/models
        assert_eq!(
            standard.models_url.as_deref(),
            Some("https://open.bigmodel.cn/api/paas/v4/models")
        );
        assert_eq!(
            coding.models_url.as_deref(),
            Some("https://open.bigmodel.cn/api/coding/paas/v4/models")
        );
        assert_eq!(standard.models_auth.as_deref(), Some("bearer"));
        assert_eq!(coding.models_auth.as_deref(), Some("bearer"));
    }

    #[test]
    fn models_list_fields_must_be_https_and_pair_with_auth() {
        let only_url = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "models_url": "https://x/models"}]}"##;
        assert!(parse(only_url).unwrap_err().contains("models_auth"));
        let only_auth = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "models_auth": "bearer"}]}"##;
        assert!(parse(only_auth).unwrap_err().contains("models_url"));
        let bad_auth = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "models_url": "https://x/models", "models_auth": "basic"}]}"##;
        assert!(parse(bad_auth).unwrap_err().contains("models_auth"));
        let bad_url = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "models_url": "http://x/models", "models_auth": "bearer"}]}"##;
        assert!(parse(bad_url).unwrap_err().contains("https"));
    }

    /// 默认档位不在档位表里：解析阶段就要报出来。
    #[test]
    fn effort_default_must_be_one_of_the_levels() {
        let bad = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "default_models": [{"client": "m", "upstream": "m", "effort_levels": ["low"], "effort_default": "high"}]}]}"##;
        let error = parse(bad).unwrap_err();
        assert!(error.contains("默认档位"), "{error}");
    }

    /// 除了空壳的自定义模板，随二进制的每家都要有小标签（设计 4.3 的官方 / 云厂商 / 聚合网关）。
    #[test]
    fn shipped_catalog_labels_every_vendor() {
        for preset in all().expect("目录有效") {
            if preset.preset_id == "custom" {
                continue;
            }
            let category = preset
                .category
                .as_deref()
                .unwrap_or_else(|| panic!("{} 缺 category", preset.preset_id));
            assert!(
                ALLOWED_CATEGORIES.contains(&category),
                "{} 的 category 不合法：{category}",
                preset.preset_id
            );
        }
    }

    #[test]
    fn shipped_catalog_registers_tracking_sources() {
        let presets = all().expect("目录有效");
        let mut kinds = std::collections::BTreeSet::new();
        for preset in presets {
            // custom 是空壳模板，允许不登记来源；其余内置模板都要有可跟踪来源。
            if preset.preset_id == "custom" {
                continue;
            }
            assert!(
                !preset.data_sources.is_empty(),
                "{} 应登记跟踪来源",
                preset.preset_id
            );
            for source in &preset.data_sources {
                assert!(
                    ALLOWED_SOURCE_KINDS.contains(&source.kind.as_str()),
                    "{} 的数据源 {} 类型不合法：{}",
                    preset.preset_id,
                    source.source_id,
                    source.kind
                );
                assert!(source.url.starts_with("https://"));
                assert!(
                    (SOURCE_PRIORITY_MIN..=SOURCE_PRIORITY_MAX).contains(&source.priority),
                    "{} 的数据源 {} 优先级越界：{}",
                    preset.preset_id,
                    source.source_id,
                    source.priority
                );
                kinds.insert(source.kind.clone());
            }
        }
        for kind in ALLOWED_SOURCE_KINDS {
            assert!(kinds.contains(kind), "首批模板应覆盖来源类型 {kind}");
        }
        let deepseek = presets
            .iter()
            .find(|preset| preset.preset_id == "deepseek")
            .expect("内置要包含 DeepSeek");
        let price = deepseek
            .data_sources
            .iter()
            .find(|source| source.source_id == "price")
            .expect("DeepSeek 应有价格来源");
        assert!(price.enabled_by_default);
        assert!(price.url.contains("api-docs.deepseek.com"));
        assert!(price.priority > 0, "价格来源应排在前面");
    }

    #[test]
    fn old_templates_without_data_sources_stay_compatible() {
        let old = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233"}]}"##;
        let parsed = parse(old).expect("老模板缺 data_sources 也要能解析");
        assert!(parsed[0].data_sources.is_empty());
        let with_source = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "data_sources": [{"source_id": "price", "kind": "price", "url": "https://x/pricing", "label": "价格"}]}]}"##;
        let parsed = parse(with_source).expect("只写必填字段的数据源应能解析");
        assert_eq!(parsed[0].data_sources.len(), 1);
        assert!(parsed[0].data_sources[0].enabled_by_default);
        assert_eq!(parsed[0].data_sources[0].extract_hint, "");
        assert_eq!(
            parsed[0].data_sources[0].priority, 0,
            "老模板缺 priority 按默认 0"
        );
        let json = serde_json::to_value(&parsed[0].data_sources[0]).expect("序列化");
        assert_eq!(
            json["priority"],
            serde_json::json!(0),
            "接口要带出 priority：{json}"
        );
        assert_eq!(json["source_id"], serde_json::json!("price"));
    }

    #[test]
    fn bad_data_sources_are_rejected() {
        let cases = [
            (
                r##"[{"source_id": "price", "kind": "price", "url": "https://x/p", "label": "a"}, {"source_id": "price", "kind": "product", "url": "https://x/q", "label": "b"}]"##,
                "重复",
            ),
            (
                r##"[{"source_id": "price", "kind": "bogus", "url": "https://x/p", "label": "a"}]"##,
                "类型不合法",
            ),
            (
                r##"[{"source_id": "price", "kind": "price", "url": "http://x/p", "label": "a"}]"##,
                "https",
            ),
            (
                r##"[{"source_id": "price", "kind": "price", "url": "https://user:pass@x/p", "label": "a"}]"##,
                "用户名或密码",
            ),
            (
                r##"[{"source_id": "Bad Id", "kind": "price", "url": "https://x/p", "label": "a"}]"##,
                "数据源编号非法",
            ),
            (
                r##"[{"source_id": "price", "kind": "price", "url": "https://x/p", "label": ""}]"##,
                "名称",
            ),
            (
                r##"[{"source_id": "price", "kind": "price", "url": "https://x/p", "label": "x", "extract_hint": "bad\u0001"}]"##,
                "抽取提示",
            ),
            (
                r##"[{"source_id": "price", "kind": "price", "url": "https://x/p", "label": "x", "priority": -1}]"##,
                "优先级",
            ),
            (
                r##"[{"source_id": "price", "kind": "price", "url": "https://x/p", "label": "x", "priority": 10001}]"##,
                "优先级",
            ),
        ];
        for (sources, fragment) in cases {
            let raw = format!(
                r##"{{"presets": [{{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
                "base_urls": {{"anthropic_messages": "https://x"}}, "icon_key": "k", "brand_color": "#112233",
                "data_sources": {sources}}}]}}"##
            );
            let error = parse(&raw).unwrap_err();
            assert!(error.contains(fragment), "期望 {fragment} 实际 {error}");
        }
        let long_label = "长".repeat(129);
        let raw = format!(
            r##"{{"presets": [{{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {{"anthropic_messages": "https://x"}}, "icon_key": "k", "brand_color": "#112233",
            "data_sources": [{{"source_id": "price", "kind": "price", "url": "https://x/p", "label": "{long_label}"}}]}}]}}"##
        );
        assert!(parse(&raw).unwrap_err().contains("名称"));
        let long_hint = "h".repeat(501);
        let raw = format!(
            r##"{{"presets": [{{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {{"anthropic_messages": "https://x"}}, "icon_key": "k", "brand_color": "#112233",
            "data_sources": [{{"source_id": "price", "kind": "price", "url": "https://x/p", "label": "a", "extract_hint": "{long_hint}"}}]}}]}}"##
        );
        assert!(parse(&raw).unwrap_err().contains("抽取提示"));
        let many: Vec<String> = (0..33)
            .map(|i| {
                format!(
                    r#"{{"source_id": "s{i}", "kind": "price", "url": "https://x/p{i}", "label": "l{i}"}}"#
                )
            })
            .collect();
        let raw = format!(
            r##"{{"presets": [{{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {{"anthropic_messages": "https://x"}}, "icon_key": "k", "brand_color": "#112233",
            "data_sources": [{}]}}]}}"##,
            many.join(",")
        );
        assert!(parse(&raw).unwrap_err().contains("最多 32"));
    }

    // ─── 余额 / 额度能力声明（M2.6） ────────────────────────────────────────────

    use serde_json::{json, Value};

    fn preset_json(balance: Option<Value>) -> String {
        let mut preset = json!({
            "preset_id": "ok",
            "name": "n",
            "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"},
            "icon_key": "k",
            "brand_color": "#112233"
        });
        if let Some(balance) = balance {
            preset["balance"] = balance;
        }
        json!({"presets": [preset]}).to_string()
    }

    fn ok_balance() -> Value {
        json!({
            "status": "supported",
            "adapter": "deepseek_balance",
            "parser_version": 1,
            "url": "https://api.example.com/balance",
            "auth": "bearer"
        })
    }

    fn parse_balance(balance: Value) -> Result<Vec<Preset>, String> {
        parse(&preset_json(Some(balance)))
    }

    #[test]
    fn shipped_catalog_declares_balance_for_every_preset() {
        let presets = all().expect("目录有效");
        // 15 个为 #549 设计定稿契约值（docs/design/549-MiniMax国内版模板.md「方案」：
        // 14 个既有模板 + 新增 minimax-cn）；模板目录增减时按对应设计同步此断言。
        assert_eq!(presets.len(), 15, "内置模板应为 15 个");
        for preset in presets {
            let balance = preset
                .balance
                .as_ref()
                .unwrap_or_else(|| panic!("{} 缺 balance 声明", preset.preset_id));
            if balance.status == "supported" {
                assert!(balance.adapter.is_some(), "{} 缺 adapter", preset.preset_id);
                assert!(balance.url.is_some(), "{} 缺 url", preset.preset_id);
                assert!(balance.auth.is_some(), "{} 缺 auth", preset.preset_id);
                assert_eq!(
                    balance.parser_version,
                    Some(1),
                    "{} 的 parser_version",
                    preset.preset_id
                );
            }
        }
    }

    #[test]
    fn missing_balance_means_unsupported() {
        let parsed = parse(&preset_json(None)).expect("旧模板缺 balance 也要能解析");
        assert!(parsed[0].balance.is_none(), "旧模板 balance 解析为 None");
    }

    #[test]
    fn balance_supported_requires_adapter_url_auth_parser_version() {
        for field in ["adapter", "parser_version", "url", "auth"] {
            let mut balance = ok_balance();
            balance.as_object_mut().unwrap().remove(field);
            let error = parse_balance(balance).expect_err(field);
            assert!(
                error.contains(field),
                "缺 {field} 的错误应点名字段：{error}"
            );
        }
        // 字段存在但为空字符串 / null 也要报错。
        for field in ["adapter", "url", "auth"] {
            let mut balance = ok_balance();
            balance[field] = Value::Null;
            let error = parse_balance(balance).expect_err(field);
            assert!(error.contains(field), "{field} 为 null：{error}");
        }
    }

    #[test]
    fn balance_url_rejects_http_ip_literal_localhost_userinfo() {
        let cases = [
            ("http://api.example.com/balance", "https"),
            ("https://127.0.0.1/balance", "IP"),
            ("https://[::1]/balance", "IP"),
            ("https://localhost/balance", "localhost"),
            ("https://api.local/balance", "*.local"),
            ("https://api.internal/balance", "*.internal"),
            ("https://user:pass@api.example.com/balance", "用户名或密码"),
            ("https://api.exa mple.com/balance", "空白"),
            ("https://api.example.com/{base_url}", "占位符"),
        ];
        for (url, fragment) in cases {
            let mut balance = ok_balance();
            balance["url"] = json!(url);
            let error = parse_balance(balance).expect_err(url);
            assert!(
                error.contains(fragment),
                "{url} 应报含「{fragment}」的错误：{error}"
            );
        }
        let long_url = format!("https://api.example.com/{}", "a".repeat(2048));
        let mut balance = ok_balance();
        balance["url"] = json!(long_url);
        let error = parse_balance(balance).expect_err("过长 URL");
        assert!(error.contains("2048"), "{error}");
        // 合法 URL 不应误伤。
        let mut balance = ok_balance();
        balance["url"] = json!("https://openrouter.ai/api/v1/credits?x=1");
        assert!(parse_balance(balance).is_ok());
    }

    #[test]
    fn balance_headers_whitelist() {
        for name in [
            "authorization",
            "cookie",
            "host",
            "x-forwarded-for",
            "x-custom",
        ] {
            let mut balance = ok_balance();
            balance["headers"] = json!({ name: "value" });
            let error = parse_balance(balance).expect_err(name);
            assert!(error.contains("headers"), "{name} 应被拒：{error}");
        }
        let mut balance = ok_balance();
        balance["headers"] = json!({"accept": "application/json"});
        assert!(parse_balance(balance).is_ok());

        let mut balance = ok_balance();
        balance["headers"] = json!({"accept": "a\r\nb"});
        let error = parse_balance(balance).expect_err("CR/LF");
        assert!(error.contains("CR/LF"), "{error}");

        let mut balance = ok_balance();
        balance["headers"] = json!({"accept": "a".repeat(257)});
        let error = parse_balance(balance).expect_err("过长值");
        assert!(error.contains("256"), "{error}");

        let mut balance = ok_balance();
        balance["headers"] = json!({
            "accept": "a",
            "content-type": "b",
            "accept-language": "c",
            "user-agent": "d",
            "anthropic-version": "e",
            "host2": "f"
        });
        let error = parse_balance(balance).expect_err("超过 5 项");
        assert!(error.contains("最多 5"), "{error}");
    }

    #[test]
    fn balance_defaults_and_ranges() {
        let base = ok_balance();
        assert_eq!(
            parse_balance(base.clone()).unwrap()[0]
                .balance
                .as_ref()
                .unwrap()
                .timeout_ms(),
            5000
        );
        assert_eq!(
            parse_balance(base).unwrap()[0]
                .balance
                .as_ref()
                .unwrap()
                .max_response_bytes(),
            65536
        );
        for (field, value, ok) in [
            ("timeout_ms", json!(999), false),
            ("timeout_ms", json!(1000), true),
            ("timeout_ms", json!(15000), true),
            ("timeout_ms", json!(15001), false),
            ("max_response_bytes", json!(1023), false),
            ("max_response_bytes", json!(1024), true),
            ("max_response_bytes", json!(262144), true),
            ("max_response_bytes", json!(262145), false),
        ] {
            let mut balance = ok_balance();
            balance[field] = value.clone();
            let result = parse_balance(balance);
            assert_eq!(result.is_ok(), ok, "{field}={value}: {result:?}");
            if !ok {
                assert!(result.unwrap_err().contains(field));
            }
        }
        // currency_hint 形状
        for value in ["cny", "CN", "CNYY", ""] {
            let mut balance = ok_balance();
            balance["currency_hint"] = json!(value);
            let error = parse_balance(balance).expect_err(value);
            assert!(error.contains("currency_hint"), "{value}: {error}");
        }
        let mut balance = ok_balance();
        balance["currency_hint"] = json!("USD");
        assert!(parse_balance(balance).is_ok());
    }

    #[test]
    fn balance_unsupported_rejects_adapter_fields() {
        let valid = json!({"status": "unsupported", "reason": "requires_admin_key"});
        let parsed = parse_balance(valid).expect("合法 unsupported");
        let balance = parsed[0].balance.as_ref().unwrap();
        assert_eq!(balance.status, "unsupported");
        assert_eq!(balance.reason.as_deref(), Some("requires_admin_key"));

        let error = parse_balance(json!({"status": "unsupported"})).expect_err("缺 reason");
        assert!(error.contains("reason"), "{error}");

        let error = parse_balance(json!({"status": "unsupported", "reason": "because"}))
            .expect_err("非法 reason");
        assert!(error.contains("reason"), "{error}");

        for (field, value) in [
            ("adapter", json!("deepseek_balance")),
            ("parser_version", json!(1)),
            ("url", json!("https://api.example.com/balance")),
            ("auth", json!("bearer")),
            ("headers", json!({})),
            ("currency_hint", json!("CNY")),
            ("timeout_ms", json!(5000)),
            ("max_response_bytes", json!(65536)),
        ] {
            let mut balance = json!({"status": "unsupported", "reason": "requires_admin_key"});
            balance[field] = value;
            let error = parse_balance(balance).expect_err(field);
            assert!(
                error.contains(field),
                "unsupported 带 {field} 应被拒：{error}"
            );
        }
    }

    #[test]
    fn balance_closed_enums() {
        let mut balance = ok_balance();
        balance["adapter"] = json!("no_such_adapter");
        assert!(parse_balance(balance).unwrap_err().contains("adapter"));

        let mut balance = ok_balance();
        balance["auth"] = json!("basic");
        assert!(parse_balance(balance).unwrap_err().contains("auth"));

        let mut balance = ok_balance();
        balance["parser_version"] = json!(2);
        assert!(parse_balance(balance)
            .unwrap_err()
            .contains("parser_version"));

        let mut balance = ok_balance();
        balance["status"] = json!("maybe");
        assert!(parse_balance(balance).unwrap_err().contains("status"));
    }

    #[test]
    fn shipped_balance_declarations_snapshot() {
        let presets = all().expect("目录有效");
        let supported = [
            (
                "deepseek",
                "deepseek_balance",
                "https://api.deepseek.com/user/balance",
                "bearer",
                false,
            ),
            (
                "openrouter",
                "openrouter_credits",
                "https://openrouter.ai/api/v1/credits",
                "bearer",
                false,
            ),
            (
                "moonshot",
                "moonshot_balance",
                "https://api.moonshot.cn/v1/users/me/balance",
                "bearer",
                true,
            ),
            (
                "siliconflow",
                "siliconflow_balance",
                "https://api.siliconflow.cn/v1/user/info",
                "bearer",
                true,
            ),
            (
                "zhipu",
                "zhipu_balance",
                "https://open.bigmodel.cn/api/biz/account/query-customer-account-report",
                "raw_authorization",
                true,
            ),
            (
                "zhipu-coding",
                "zhipu_coding_quota",
                "https://open.bigmodel.cn/api/monitor/usage/quota/limit",
                "raw_authorization",
                true,
            ),
            (
                "minimax-coding",
                "minimax_coding_quota",
                "https://api.minimax.io/v1/api/openplatform/coding_plan/remains",
                "bearer",
                true,
            ),
            (
                "kimi-coding",
                "kimi_coding_quota",
                "https://api.kimi.com/coding/v1/usages",
                "bearer",
                true,
            ),
        ];
        for (id, adapter, url, auth, experimental) in supported {
            let preset = presets
                .iter()
                .find(|preset| preset.preset_id == id)
                .unwrap_or_else(|| panic!("缺 {id}"));
            let balance = preset.balance.as_ref().expect("有 balance");
            assert_eq!(balance.status, "supported", "{id}");
            assert_eq!(balance.adapter.as_deref(), Some(adapter), "{id}");
            assert_eq!(balance.url.as_deref(), Some(url), "{id}");
            assert_eq!(balance.auth.as_deref(), Some(auth), "{id}");
            assert_eq!(balance.parser_version, Some(1), "{id}");
            assert_eq!(balance.experimental, experimental, "{id}");
        }
        let unsupported = [
            ("openai", "requires_admin_key"),
            ("anthropic", "inference_key_not_accepted"),
            ("dashscope", "requires_cloud_credentials"),
            ("volcengine", "requires_cloud_credentials"),
            ("minimax", "no_public_api"),
            ("minimax-cn", "no_public_api"),
            ("custom", "custom_required"),
        ];
        for (id, reason) in unsupported {
            let preset = presets
                .iter()
                .find(|preset| preset.preset_id == id)
                .unwrap_or_else(|| panic!("缺 {id}"));
            let balance = preset.balance.as_ref().expect("有 balance");
            assert_eq!(balance.status, "unsupported", "{id}");
            assert_eq!(balance.reason.as_deref(), Some(reason), "{id}");
            assert!(balance.adapter.is_none(), "{id}");
            assert!(balance.url.is_none(), "{id}");
        }
        let coding = presets
            .iter()
            .find(|preset| preset.preset_id == "zhipu-coding")
            .unwrap();
        let headers = coding
            .balance
            .as_ref()
            .unwrap()
            .headers
            .as_ref()
            .expect("智谱 Coding 带固定头");
        assert_eq!(
            headers.get("content-type").map(String::as_str),
            Some("application/json")
        );
        assert_eq!(
            headers.get("accept-language").map(String::as_str),
            Some("en-US,en")
        );
    }

    // ─── #549 MiniMax 国内版模板补齐 ──────────────────────────────────────────
    // 字段口径见 docs/design/549-MiniMax国内版模板.md「方案」与「验证映射」；
    // 其余模板用基线快照（提交 5b912f32）动态对照，不手写全集。

    const MINIMAX_BASELINE_SNAPSHOT: &str =
        include_str!("../tests/fixtures/presets-549-baseline.json");

    fn baseline_presets() -> Vec<Value> {
        let file: Value =
            serde_json::from_str(MINIMAX_BASELINE_SNAPSHOT).expect("基线快照是合法 JSON");
        file["presets"]
            .as_array()
            .expect("基线快照含 presets 数组")
            .clone()
    }

    fn catalog_presets_json() -> Vec<Value> {
        let file: Value = serde_json::from_str(PRESETS_JSON).expect("目录是合法 JSON");
        file["presets"]
            .as_array()
            .expect("目录含 presets 数组")
            .clone()
    }

    /// 除 minimax 只改名、minimax 前新增 minimax-cn 外，其余模板内容与相对顺序必须与基线一致。
    #[test]
    fn shipped_catalog_keeps_other_templates_and_minimax_coding_unchanged_against_baseline_snapshot(
    ) {
        let baseline = baseline_presets();
        let current = catalog_presets_json();
        let current_ids: Vec<&str> = current
            .iter()
            .map(|item| item["preset_id"].as_str().expect("preset_id"))
            .collect();
        let baseline_ids: Vec<&str> = baseline
            .iter()
            .map(|item| item["preset_id"].as_str().expect("preset_id"))
            .collect();

        let current_without_new: Vec<&str> = current_ids
            .iter()
            .copied()
            .filter(|id| *id != "minimax-cn")
            .collect();
        assert_eq!(
            current_without_new, baseline_ids,
            "既有模板相对顺序必须与基线快照一致（仅允许新增 minimax-cn）：{current_ids:?}"
        );

        for base in &baseline {
            let id = base["preset_id"].as_str().unwrap();
            let now = current
                .iter()
                .find(|item| item["preset_id"] == base["preset_id"])
                .unwrap_or_else(|| panic!("缺基线模板 {id}"));
            if id == "minimax" {
                continue;
            }
            assert_eq!(
                now, base,
                "{id} 的模板内容必须与基线 5b912f32 完全一致（#549 只新增 minimax-cn、改 minimax.name）"
            );
        }
    }

    #[test]
    fn minimax_international_only_renamed_and_adjacent_after_cn() {
        let presets = all().expect("目录有效");
        let ids: Vec<&str> = presets.iter().map(|p| p.preset_id.as_str()).collect();
        let cn = ids
            .iter()
            .position(|id| *id == "minimax-cn")
            .expect("缺 minimax-cn");
        let intl = ids
            .iter()
            .position(|id| *id == "minimax")
            .expect("缺 minimax");
        assert_eq!(cn + 1, intl, "minimax-cn 必须紧邻在 minimax 之前：{ids:?}");

        let current = catalog_presets_json();
        let baseline = baseline_presets();
        let base_minimax = baseline
            .iter()
            .find(|item| item["preset_id"] == "minimax")
            .expect("基线含 minimax");
        assert_eq!(
            base_minimax["name"],
            json!("MiniMax"),
            "基线 minimax 原名为 MiniMax"
        );
        let now_minimax = current
            .iter()
            .find(|item| item["preset_id"] == "minimax")
            .expect("当前含 minimax");
        assert_eq!(
            now_minimax["name"],
            json!("MiniMax 国际版"),
            "minimax 改名 MiniMax 国际版"
        );
        let mut now_rest = now_minimax.clone();
        let mut base_rest = base_minimax.clone();
        now_rest["name"] = json!("MiniMax");
        base_rest["name"] = json!("MiniMax");
        assert_eq!(now_rest, base_rest, "minimax 除名称外字段必须与基线一致");

        let minimax = presets.iter().find(|p| p.preset_id == "minimax").unwrap();
        assert_eq!(
            minimax
                .default_models
                .iter()
                .map(|m| m.client.as_str())
                .collect::<Vec<_>>(),
            vec!["MiniMax-M4", "MiniMax-M3.1-Flash"]
        );
        assert_eq!(
            minimax.models_url.as_deref(),
            Some("https://api.minimax.io/v1/models")
        );
        assert_eq!(
            minimax.website.as_deref(),
            Some("https://platform.minimax.io")
        );
        assert_eq!(
            minimax.api_key_url.as_deref(),
            Some("https://platform.minimax.io")
        );
    }

    #[test]
    fn minimax_cn_template_matches_design_fields_and_official_models() {
        let presets = all().expect("目录有效");
        let cn = presets
            .iter()
            .find(|p| p.preset_id == "minimax-cn")
            .expect("内置目录要包含 minimax-cn");
        assert_eq!(cn.name, "MiniMax 国内版");
        assert_eq!(cn.preset_id, "minimax-cn");
        assert_eq!(cn.family.as_deref(), Some("MiniMax"));
        assert_eq!(cn.category.as_deref(), Some("official"));
        assert_eq!(cn.icon_key, "minimax");
        assert_eq!(cn.brand_color, "#FF4D2A");
        assert_eq!(cn.website.as_deref(), Some("https://platform.minimax.cn"));
        assert_eq!(
            cn.api_key_url.as_deref(),
            Some("https://platform.minimax.cn")
        );
        let mut protocols = cn.protocols.clone();
        protocols.sort();
        assert_eq!(
            protocols,
            vec!["anthropic_messages", "openai_chat"],
            "国内版协议面"
        );
        assert_eq!(cn.base_urls.len(), 2, "只声明两个协议面的默认地址");
        assert_eq!(
            cn.base_urls.get("openai_chat").map(String::as_str),
            Some("https://api.minimax.cn/v1")
        );
        assert_eq!(
            cn.base_urls.get("anthropic_messages").map(String::as_str),
            Some("https://api.minimax.cn/anthropic")
        );
        assert_eq!(
            cn.models_url.as_deref(),
            Some("https://api.minimax.cn/v1/models")
        );
        assert_eq!(cn.models_auth.as_deref(), Some("bearer"));

        let price = cn
            .data_sources
            .iter()
            .find(|s| s.kind == "price")
            .expect("国内版要登记价格来源");
        assert_eq!(
            price.url,
            "https://platform.minimax.cn/docs/pricing/overview"
        );
        let model = cn
            .data_sources
            .iter()
            .find(|s| s.kind == "model")
            .expect("国内版要登记模型来源");
        assert_eq!(
            model.url,
            "https://platform.minimax.cn/docs/api-reference/text-openai-api"
        );
        assert!(
            cn.data_sources
                .iter()
                .all(|s| s.url.starts_with("https://platform.minimax.cn/")),
            "国内版 data_sources 必须全部指向国内官方页"
        );

        let balance = cn.balance.as_ref().expect("国内版要声明 balance");
        assert_eq!(balance.status, "unsupported");
        assert_eq!(balance.reason.as_deref(), Some("no_public_api"));
        assert!(balance.adapter.is_none());
        assert!(balance.url.is_none());
        assert!(balance.auth.is_none());

        let clients: Vec<&str> = cn
            .default_models
            .iter()
            .map(|m| m.client.as_str())
            .collect();
        assert_eq!(
            clients,
            vec![
                "MiniMax-M4",
                "MiniMax-M4-Highspeed",
                "MiniMax-M3.1-Flash",
                "MiniMax-M3",
                "DeepSeek-Flash"
            ],
            "国内版推荐模型为官方摘录 5 个且保持顺序"
        );
        for model in &cn.default_models {
            assert_eq!(model.upstream, model.client, "{} 的 upstream", model.client);
        }
        let m4 = cn
            .default_models
            .iter()
            .find(|m| m.client == "MiniMax-M4")
            .unwrap();
        assert_eq!(m4.context_window, Some(1_000_000));
        assert_eq!(m4.max_output_tokens, Some(131_072));
        assert_eq!(m4.input_modalities, vec!["text", "image"]);
        assert_eq!(
            m4.effort_levels,
            vec!["low", "medium", "high", "xhigh", "max"]
        );
        assert_eq!(m4.effort_default.as_deref(), Some("max"));
        let flash = cn
            .default_models
            .iter()
            .find(|m| m.client == "MiniMax-M3.1-Flash")
            .unwrap();
        assert_eq!(flash.context_window, Some(1_000_000));
        assert_eq!(flash.max_output_tokens, Some(131_072));
        assert_eq!(flash.input_modalities, vec!["text", "image"]);
        for name in ["MiniMax-M4-Highspeed", "MiniMax-M3", "DeepSeek-Flash"] {
            let model = cn.default_models.iter().find(|m| m.client == name).unwrap();
            assert_eq!(model.context_window, None, "{name} 上下文留空");
            assert_eq!(model.max_output_tokens, None, "{name} 输出上限留空");
            assert!(model.input_modalities.is_empty(), "{name} 输入模态留空");
            assert!(model.effort_levels.is_empty(), "{name} 思考档位留空");
            assert_eq!(model.effort_default, None, "{name} 默认档位留空");
        }
    }
}
