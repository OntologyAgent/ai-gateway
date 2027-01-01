//! 登记读取：接入方 / 模型组 / 部署。只读 SQLite，启动时一次加载成内存快照。
//!
//! 边界：不认识 HTTP、不认识协议、不做选路。只回答「系统里有哪些可用的部署」。
//! 选路的过滤与排序在 router；本模块只保证「读出来的顺序是全局默认顺序」。
//!
//! 默认顺序：priority 降序，同优先级按 id 升序。后者是为了确定性——同样的库
//! 每次启动给同样的顺序，排查时不会因为排序不稳定而以为是别的原因。

use std::collections::HashMap;
use std::fmt;
use std::path::Path;

use serde::Serialize;
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqliteRow};
use sqlx::Row;
use url::Url;

use crate::mcp_bridge::policy::{McpPolicy, MCP_POLICY_KEY};
use crate::secret::SecretString;
use crate::secret_box::SecretBox;

/// 接入点讲哪种对话协议：决定请求路径、鉴权方式，以及响应是否需要转换。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NativeFormat {
    AnthropicMessages,
    OpenAiChat,
    OpenAiResponses,
}

impl NativeFormat {
    pub(crate) fn parse(raw: &str) -> Option<Self> {
        match raw {
            "anthropic_messages" => Some(Self::AnthropicMessages),
            "openai_chat" => Some(Self::OpenAiChat),
            "openai_responses" => Some(Self::OpenAiResponses),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::AnthropicMessages => "anthropic_messages",
            Self::OpenAiChat => "openai_chat",
            Self::OpenAiResponses => "openai_responses",
        }
    }
}

/// 一个可路由单元：凭证 + 模型 + 协议 + 接入点。只携带选路与转发要读的字段——
/// 组名在 `Registry::by_group` 的键上，凭证变量名只进快照哈希（`RowValues`），都不随它流转。
#[derive(Debug, Clone)]
pub struct Endpoint {
    /// 稳定标识，来自登记表主键。熔断器按它分键。
    pub id: String,
    /// 接入方展示名，只用于日志。
    pub provider: String,
    /// 这个接入点讲哪种协议。
    pub native_format: NativeFormat,
    /// 上游真实模型名。
    pub upstream_model: String,
    /// 协议面地址前缀，不含 /v1/messages。
    pub base_url: String,
    /// 该部署自己的凭证（启动时从环境变量解析好的）。
    pub api_key: SecretString,
    /// 人工顺序，越大越先试。
    pub priority: i64,
    /// 模型版本快照名。上游会悄悄切换，只做展示与告警，不参与路由。
    pub model_version: Option<String>,
    /// 上下文窗口总容量：输入与输出 token 合计。
    pub context_window: Option<i64>,
    /// 单次响应输出上限，含思考 token。
    pub max_output_tokens: Option<i64>,
    /// #349：是否对 OpenAI Chat 上游启用 MCP 桥接；默认关闭，非 openai_chat 一律按关闭。
    pub mcp_bridge_enabled: bool,
}

/// 类别键与固定顺序（#186）：`changed_categories` 按此顺序输出。
/// #352：新增第八类 `mcp`（`mcp.policy` 与已保存 MCP 凭证元数据）。
const CATEGORY_KEYS: [&str; 8] = [
    "endpoints",
    "model_groups",
    "quotas",
    "routing",
    "timing",
    "circuit",
    "usage_timezone",
    "mcp",
];

/// 八类配置的类别指纹。加载快照与库侧探测各存一份，用来得出 `changed_categories`。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CategoryFingerprints {
    pub endpoints: String,
    pub model_groups: String,
    pub quotas: String,
    pub routing: String,
    pub timing: String,
    pub circuit: String,
    pub usage_timezone: String,
    pub mcp: String,
}

impl CategoryFingerprints {
    fn compute(endpoint_lines: &[String], config: &ConfigSnapshot) -> Self {
        Self {
            endpoints: hash_lines(endpoint_lines),
            model_groups: hash_lines(&model_group_lines(&config.model_groups)),
            quotas: hash_lines(&quota_lines(&config.quotas)),
            routing: hash_lines(&[routing_line(&config.routing_policy)]),
            timing: hash_lines(&[timing_line(config.timing_policy)]),
            circuit: hash_lines(&[circuit_line(config.circuit_policy)]),
            usage_timezone: hash_lines(&[format!("{}\n", config.day_offset_minutes)]),
            mcp: hash_lines(&mcp_lines(config)),
        }
    }

    fn ordered(&self) -> [(&'static str, &str); 8] {
        [
            (CATEGORY_KEYS[0], self.endpoints.as_str()),
            (CATEGORY_KEYS[1], self.model_groups.as_str()),
            (CATEGORY_KEYS[2], self.quotas.as_str()),
            (CATEGORY_KEYS[3], self.routing.as_str()),
            (CATEGORY_KEYS[4], self.timing.as_str()),
            (CATEGORY_KEYS[5], self.circuit.as_str()),
            (CATEGORY_KEYS[6], self.usage_timezone.as_str()),
            (CATEGORY_KEYS[7], self.mcp.as_str()),
        ]
    }

    /// 两个指纹之间不一致的类别键，按固定顺序排列。
    pub(crate) fn differing(&self, other: &Self) -> Vec<&'static str> {
        self.ordered()
            .into_iter()
            .zip(other.ordered())
            .filter_map(|((key, left), (_, right))| (left != right).then_some(key))
            .collect()
    }
}

fn total_hash(categories: &CategoryFingerprints) -> String {
    let mut hasher = Sha256::new();
    for (key, fingerprint) in categories.ordered() {
        hasher.update(key.as_bytes());
        hasher.update(b"\x1F");
        hasher.update(fingerprint.as_bytes());
        hasher.update(b"\n");
    }
    hex_digest(hasher.finalize().as_slice())
}

/// 已加载快照的元数据：加载时一次算好，随快照存亡。
///
/// 这是 M0.2「对比配置快照版本」的网关侧一半：管理面用**同一套算法**对库复算，
/// 两个哈希不同 = 「库里改了、网关还没生效」。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SnapshotMeta {
    /// 参与选路的接入点条数（= 加载查询返回的行数）。
    pub endpoint_count: usize,
    /// 快照内容哈希，SHA-256 的小写十六进制（64 字符）。
    ///
    /// 规范序列化算法（管理面按此复算，字段顺序就是契约）：
    /// 1. 八个类别按固定顺序 `endpoints, model_groups, quotas, routing, timing,`
    ///    `circuit, usage_timezone, mcp` 各算一个类别指纹（SHA-256，小写十六进制）：
    ///    - `endpoints`：加载查询的全部结果行，过滤条件与加载查询一致
    ///      `endpoints.enabled = 1 AND providers.enabled = 1 AND model_kind = 'chat'` 并 JOIN
    ///      `providers`。按 `id` 升序，每行 14 个字段：`id, model_name, native_format,`
    ///      `provider_name, upstream_model, base_url, priority, model_version,`
    ///      `context_window, max_output_tokens, credential_ref, credential_mode,`
    ///      `credential_ciphertext_digest, mcp_bridge_enabled`。`mcp_bridge_enabled` 缺列按 0（关闭）。
    ///      `credential_mode` 只在 `stored`（大小写不敏感）
    ///      时写 `stored`，否则为空；密文去掉首尾空白后非空时写其 SHA-256 摘要，否则为空。
    ///    - `model_groups`：模型组按 `id` 升序，字段 `id, display_name, description,`
    ///      `published, default_context_window, default_max_output_tokens, sort_strategy,`
    ///      `sort_order` 与该组可见组织集合（`org_id` 排序去重）；空 id 行与无对应组的可见行忽略。
    ///    - `quotas`：按 `(scope_kind, scope_id)` 升序，字段 `scope_kind, scope_id, period,`
    ///      `max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode,`
    ///      `overage_action`；空 scope 行忽略，`reason` 与审计列不计入。
    ///    - `routing`：加载器解析后的 `failover_enabled, allow_cross_provider, candidate_order`。
    ///    - `timing` / `circuit`：加载器返回有效设置（`Some`）时编码标记与归一化后的字段；
    ///      无有效设置（`None`：缺键、读不到值、非法 JSON）时只编码无有效设置。
    ///    - `usage_timezone`：解析后的 UTC 偏移分钟数（缺省或不可解析按 0）。
    /// 2. 每类记录的字符串字段用长度前缀编码 `<UTF-8 字节数>:<原字节>`（空串 `0:`），
    ///    列表带元素个数并逐项编码；布尔写 1/0，数值写十进制；字段间以 0x1F 连接，每行以换行结尾。
    /// 3. 再把固定 7 个类别键与类别指纹按固定顺序拼接取 SHA-256，小写十六进制。
    ///
    /// 凭证**值**不参与——它来自环境变量或库内密文，密文只以摘要参与，原文不进指纹文本与响应。
    pub content_hash: String,
    /// 加载完成时刻，RFC 3339 UTC（秒级）。
    pub loaded_at: String,
    categories: CategoryFingerprints,
}

impl SnapshotMeta {
    fn from_lines(lines: &[String]) -> Self {
        let categories = CategoryFingerprints::compute(lines, &ConfigSnapshot::default());
        Self::from_categories(lines.len(), categories)
    }

    fn from_categories(endpoint_count: usize, categories: CategoryFingerprints) -> Self {
        let content_hash = total_hash(&categories);
        Self {
            endpoint_count,
            content_hash,
            loaded_at: crate::time::rfc3339_now(),
            categories,
        }
    }

    pub(crate) fn categories(&self) -> &CategoryFingerprints {
        &self.categories
    }
}

impl Default for SnapshotMeta {
    fn default() -> Self {
        Self::from_lines(&[])
    }
}

/// 模型组属性（M3.2）与对外发布范围（M3.3）：组名就是客户端请求的 model。
#[derive(Debug, Clone, Default)]
#[allow(dead_code)]
pub struct ModelGroupInfo {
    pub id: String,
    pub display_name: Option<String>,
    pub description: Option<String>,
    pub published: bool,
    pub default_context_window: Option<i64>,
    pub default_max_output_tokens: Option<i64>,
    pub sort_strategy: String,
    pub sort_order: Option<i64>,
    /// all = 发布后所有组织可见；selected = 仅 visible_orgs 里的组织可见。
    pub visibility_mode: String,
    pub visible_orgs: Vec<String>,
}

/// 配额与限流策略（M4.5 / M6）：按 scope_kind（org / project / key）+ scope_id 一条。
/// 可空字段：None = 继承上级，0 = 零额度（禁止），-1 = 不限。
#[derive(Debug, Clone, Default)]
pub struct QuotaPolicy {
    pub scope_kind: String,
    pub scope_id: String,
    pub period: String,
    pub max_amount_micros: Option<i64>,
    pub max_tokens: Option<i64>,
    pub max_requests: Option<i64>,
    pub rpm: Option<i64>,
    pub tpm: Option<i64>,
    pub concurrency: Option<i64>,
    pub limit_mode: String,
    pub overage_action: String,
    #[allow(dead_code)]
    pub reason: String,
}

#[derive(Debug, Clone)]
pub struct RoutingPolicy {
    pub failover_enabled: bool,
    pub allow_cross_provider: bool,
    pub candidate_order: Vec<String>,
}

impl Default for RoutingPolicy {
    fn default() -> Self {
        Self {
            failover_enabled: true,
            allow_cross_provider: true,
            candidate_order: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, Copy)]
pub struct TimingPolicy {
    pub connect_timeout_ms: u64,
    pub headers_timeout_ms: u64,
    pub max_retries: u32,
}

impl Default for TimingPolicy {
    fn default() -> Self {
        Self {
            connect_timeout_ms: 5000,
            headers_timeout_ms: 60000,
            max_retries: 1,
        }
    }
}

#[derive(Debug, Clone, Copy)]
pub struct CircuitPolicy {
    pub failure_threshold: u32,
    pub open_cooldown_ms: u64,
    pub half_open_successes: u32,
    pub half_open_permits: u32,
}

impl Default for CircuitPolicy {
    fn default() -> Self {
        Self {
            failure_threshold: 5,
            open_cooldown_ms: 30000,
            half_open_successes: 2,
            half_open_permits: 1,
        }
    }
}

/// 登记快照：按模型组索引，附带加载元数据。
#[derive(Debug, Default)]
pub struct Registry {
    by_group: HashMap<String, Vec<Endpoint>>,
    meta: SnapshotMeta,
    /// 模型组属性与可见性（M3.2 / M3.3）；组没有行时按「未登记组、全部可见」兼容。
    model_groups: HashMap<String, ModelGroupInfo>,
    /// 配额策略（M6）：键是 (scope_kind, scope_id)。
    quotas: HashMap<(String, String), QuotaPolicy>,
    routing_policy: RoutingPolicy,
    timing_policy: Option<TimingPolicy>,
    circuit_policy: Option<CircuitPolicy>,
    /// 各接入点引用的凭证环境变量名（去重、排序）。加载时就把变量名换成密钥了，
    /// 名字单独留一份：管理接口只报「有没有配」，不报值。
    credential_refs: Vec<String>,
    /// 启动时被跳过的接入点及原因（M2.1）：缺密钥、缺总钥匙、解不开密文。
    /// 只含接入点 id 与变量名，不含任何密钥材料；`/admin/snapshot` 原样报出。
    diagnostics: Vec<String>,
    /// #190：被跳过接入点的结构化条目，按 `endpoint_id` 升序；与 `diagnostics` 同源同数，
    /// 由 `POST /admin/reload` 成功体带出。
    skipped_endpoints: Vec<SkippedEndpoint>,
    /// 统计时区偏移（分钟，M5.2/M5.3）：来自登记库 settings 的 usage.day_offset，缺省 0（UTC）。
    day_offset_minutes: i32,
    /// #352：MCP 桥接治理策略；缺省或非法一律按默认（空来源，失败关闭）。
    mcp_policy: McpPolicy,
    /// #352：按来源保存的 MCP 凭证（解密进内存，`token` 为 None 表示不可用）。
    mcp_credentials: HashMap<String, McpCredential>,
}

/// #352：一条已保存的 MCP 凭证在快照里的样子（不含密文与明文之外的敏感材料）。
#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct McpCredential {
    pub origin: String,
    pub fingerprint: String,
    pub hint: String,
    pub updated_at: String,
    /// 解密成功时为明文令牌；总钥匙缺失或解不开时为 None（使用它的请求失败关闭）。
    pub token: Option<SecretString>,
}

/// 一行 `mcp_credentials` 的原始内容（只用于加载解密与指纹计算，不进快照）。
#[derive(Debug, Clone)]
struct McpCredentialRow {
    origin: String,
    ciphertext: String,
    fingerprint: String,
    hint: String,
    updated_at: String,
}

/// 一条被跳过接入点的结构化说明（#190）。
///
/// `reason_text` 与快照 `diagnostics` 里的句子由同一模板函数生成，保证一字不差；
/// 只含接入点编号、固定原因模板与模板里的配置变量名，不含凭证值、密文或总钥匙。
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct SkippedEndpoint {
    pub endpoint_id: String,
    pub reason: &'static str,
    pub reason_text: String,
}

/// 从加载查询的一行结果读出的字段值。
///
/// 加载与库侧探测（`probe_db`）共用同一套读取函数与默认值——两边算出的哈希
/// 要逐字节一致，读取口径就不能有两份（原则 12）。
#[derive(Clone)]
struct RowValues {
    id: String,
    group: String,
    format_raw: String,
    provider: String,
    upstream_model: String,
    base_url: String,
    priority: i64,
    model_version: Option<String>,
    context_window: Option<i64>,
    max_output_tokens: Option<i64>,
    credential_ref: String,
    /// 凭证模式与密文（M2.1）。老库没有这两列时为 None。
    /// 两列按归一化后的凭证来源与密文摘要进 endpoints 指纹，明文与密文原文都不进。
    credential_mode: Option<String>,
    credential_ciphertext: Option<String>,
    /// #349：老库没有 mcp_bridge_enabled 列时按 0（关闭）参与指纹。
    mcp_bridge_enabled: bool,
}

fn read_row_values(row: &SqliteRow) -> Result<RowValues, sqlx::Error> {
    Ok(RowValues {
        id: row.try_get("d_id")?,
        group: row.try_get("d_group")?,
        format_raw: row.try_get("d_format")?,
        provider: row.try_get("p_name")?,
        upstream_model: row.try_get("d_model")?,
        base_url: row.try_get("d_base")?,
        priority: row.try_get("d_priority")?,
        model_version: row.try_get("d_version")?,
        context_window: row.try_get("d_ctx")?,
        max_output_tokens: row.try_get("d_max_out")?,
        credential_ref: row.try_get("p_credential")?,
        credential_mode: row.try_get::<Option<String>, _>("p_mode").ok().flatten(),
        credential_ciphertext: row.try_get::<Option<String>, _>("p_cipher").ok().flatten(),
        mcp_bridge_enabled: row.try_get::<i64, _>("d_bridge").unwrap_or(0) != 0,
    })
}

/// 字符串字段的长度前缀编码：`<UTF-8 字节数>:<原字节>`，空串为 `0:`。
fn encode_text(value: &str) -> String {
    format!("{}:{value}", value.len())
}

fn encode_opt_text(value: Option<&str>) -> String {
    encode_text(value.unwrap_or(""))
}

fn encode_opt_i64(value: Option<i64>) -> String {
    value.map(|n| n.to_string()).unwrap_or_default()
}

/// 列表带元素个数并逐项用长度前缀编码，元素间以 0x1F 分隔。
fn encode_list(items: &[String]) -> String {
    let mut out = items.len().to_string();
    for item in items {
        out.push('\u{1F}');
        out.push_str(&encode_text(item));
    }
    out
}

fn encode_bool(value: bool) -> &'static str {
    if value {
        "1"
    } else {
        "0"
    }
}

/// 凭证来源两字段的规范化值：非 `stored` 归一化为空；`stored` 时密文去首尾空白后取摘要。
fn credential_source_fields(v: &RowValues) -> (String, String) {
    let stored = v
        .credential_mode
        .as_deref()
        .is_some_and(|mode| mode.eq_ignore_ascii_case("stored"));
    if !stored {
        return (String::new(), String::new());
    }
    let digest = v
        .credential_ciphertext
        .as_deref()
        .map(str::trim)
        .filter(|text| !text.is_empty())
        .map(hash_text)
        .unwrap_or_default();
    ("stored".to_string(), digest)
}

/// 规范序列化的一行。字段顺序与 `SnapshotMeta::content_hash` 的文档一一对应。
fn canonical_line(v: &RowValues) -> String {
    let (credential_mode, ciphertext_digest) = credential_source_fields(v);
    [
        encode_text(&v.id),
        encode_text(&v.group),
        encode_text(&v.format_raw),
        encode_text(&v.provider),
        encode_text(&v.upstream_model),
        encode_text(&v.base_url),
        v.priority.to_string(),
        encode_opt_text(v.model_version.as_deref()),
        encode_opt_i64(v.context_window),
        encode_opt_i64(v.max_output_tokens),
        encode_text(&v.credential_ref),
        encode_text(&credential_mode),
        encode_text(&ciphertext_digest),
        encode_bool(v.mcp_bridge_enabled).to_string(),
    ]
    .join("\u{1F}")
        + "\n"
}

/// 按 id 升序排序并序列化。加载与库侧探测共用这一个排序口径。
fn sorted_canonical_lines(mut values: Vec<RowValues>) -> Vec<String> {
    values.sort_by(|a, b| a.id.cmp(&b.id));
    values.iter().map(canonical_line).collect()
}

fn hex_digest(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn hash_text(text: &str) -> String {
    hex_digest(Sha256::digest(text.as_bytes()).as_slice())
}

fn hash_lines(lines: &[String]) -> String {
    let mut hasher = Sha256::new();
    for line in lines {
        hasher.update(line.as_bytes());
    }
    hex_digest(hasher.finalize().as_slice())
}

fn model_group_line(group: &ModelGroupInfo) -> String {
    let mut orgs = group.visible_orgs.clone();
    orgs.sort();
    orgs.dedup();
    [
        encode_text(&group.id),
        encode_opt_text(group.display_name.as_deref()),
        encode_opt_text(group.description.as_deref()),
        encode_bool(group.published).to_string(),
        encode_opt_i64(group.default_context_window),
        encode_opt_i64(group.default_max_output_tokens),
        encode_text(&group.sort_strategy),
        encode_opt_i64(group.sort_order),
        encode_list(&orgs),
    ]
    .join("\u{1F}")
        + "\n"
}

fn model_group_lines(groups: &HashMap<String, ModelGroupInfo>) -> Vec<String> {
    let mut list: Vec<&ModelGroupInfo> = groups.values().collect();
    list.sort_by(|a, b| a.id.cmp(&b.id));
    list.into_iter().map(model_group_line).collect()
}

fn quota_line(policy: &QuotaPolicy) -> String {
    [
        encode_text(&policy.scope_kind),
        encode_text(&policy.scope_id),
        encode_text(&policy.period),
        encode_opt_i64(policy.max_amount_micros),
        encode_opt_i64(policy.max_tokens),
        encode_opt_i64(policy.max_requests),
        encode_opt_i64(policy.rpm),
        encode_opt_i64(policy.tpm),
        encode_opt_i64(policy.concurrency),
        encode_text(&policy.limit_mode),
        encode_text(&policy.overage_action),
    ]
    .join("\u{1F}")
        + "\n"
}

fn quota_lines(quotas: &HashMap<(String, String), QuotaPolicy>) -> Vec<String> {
    let mut list: Vec<&QuotaPolicy> = quotas.values().collect();
    list.sort_by(|a, b| {
        a.scope_kind
            .cmp(&b.scope_kind)
            .then_with(|| a.scope_id.cmp(&b.scope_id))
    });
    list.into_iter().map(quota_line).collect()
}

fn routing_line(policy: &RoutingPolicy) -> String {
    [
        encode_bool(policy.failover_enabled).to_string(),
        encode_bool(policy.allow_cross_provider).to_string(),
        encode_list(&policy.candidate_order),
    ]
    .join("\u{1F}")
        + "\n"
}

fn timing_line(policy: Option<TimingPolicy>) -> String {
    match policy {
        None => "none\n".to_string(),
        Some(p) => format!(
            "some\u{1F}{}\u{1F}{}\u{1F}{}\n",
            p.connect_timeout_ms, p.headers_timeout_ms, p.max_retries
        ),
    }
}

fn circuit_line(policy: Option<CircuitPolicy>) -> String {
    match policy {
        None => "none\n".to_string(),
        Some(p) => format!(
            "some\u{1F}{}\u{1F}{}\u{1F}{}\u{1F}{}\n",
            p.failure_threshold, p.open_cooldown_ms, p.half_open_successes, p.half_open_permits
        ),
    }
}

/// 库侧探测结果：登记库**当前内容**的行数与哈希（不含凭证解析）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DbProbe {
    pub endpoint_count: usize,
    pub content_hash: String,
    pub(crate) categories: CategoryFingerprints,
}

/// 库侧快照探测（M0.2/M0.3 闭环的「库」一半）：只读打开登记库，按与加载查询
/// 相同的过滤与排序，对库的当前内容算行数与哈希。
///
/// 与 `load` 的差别：不解析凭证、不校验 base_url、不构建可路由快照——
/// 它只描述「库现在写的是什么」；这些内容能不能加载成功由 `POST /admin/reload` 回答。
/// `native_format` 直接取库里的原始串：对可加载的库，它与 `NativeFormat::as_str()`
/// 逐字节相同，因此两边哈希一致。
pub async fn probe_db(path: &Path) -> Result<DbProbe, RegistryError> {
    let pool = open_read_only(path).await?;
    for (table, probe) in REQUIRED_PROBES {
        if sqlx::query(probe).fetch_all(&pool).await.is_err() {
            pool.close().await;
            return Err(RegistryError::Schema(table));
        }
    }
    let sql = load_sql(&pool).await;
    let rows = match sqlx::query(sql).fetch_all(&pool).await {
        Ok(rows) => rows,
        Err(_) => {
            pool.close().await;
            return Err(RegistryError::Unreadable);
        }
    };
    let config = load_config_snapshot(&pool).await;
    pool.close().await;
    let values: Vec<RowValues> = rows
        .iter()
        .map(read_row_values)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| RegistryError::Unreadable)?;
    let lines = sorted_canonical_lines(values);
    let categories = CategoryFingerprints::compute(&lines, &config);
    let content_hash = total_hash(&categories);
    Ok(DbProbe {
        endpoint_count: lines.len(),
        content_hash,
        categories,
    })
}

/// 启动期失败。文案只含本模块自己的变量名与表名，不含路径、不含凭证值。
#[derive(Debug, PartialEq, Eq)]
pub enum RegistryError {
    /// 文件打不开：不存在、不是 SQLite、无权限。
    Open,
    /// 打开了但读不出来（WAL 缺 -wal/-shm 且目录不可写，或查询失败）。
    Unreadable,
    /// 缺表或缺列。
    Schema(&'static str),

    /// base_url 不是合法地址，或用了非 https 且主机不在 loopback。只带部署 id。
    BaseUrl(String),
    /// native_format 不是已知取值。只带接入点 id。
    Format(String),
}

impl fmt::Display for RegistryError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Open => f.write_str(
                "GATEWAY_REGISTRY_SQLITE_PATH cannot be opened as a read-only SQLite database",
            ),
            Self::Unreadable => f.write_str(
                "GATEWAY_REGISTRY_SQLITE_PATH cannot be read by a read-only connection (for a WAL database this usually means the -wal/-shm files are absent and the directory is not writable)",
            ),
            Self::Schema(table) => write!(
                f,
                "GATEWAY_REGISTRY_SQLITE_PATH is missing a required table or column in {}",
                table
            ),

            Self::Format(id) => write!(
                f,
                "GATEWAY_REGISTRY_SQLITE_PATH has an endpoint {id} whose native_format is not one of anthropic_messages, openai_chat, openai_responses"
            ),
            Self::BaseUrl(id) => write!(
                f,
                "GATEWAY_REGISTRY_SQLITE_PATH has a endpoint {id} whose base_url must be https (plain http is only allowed on a loopback host)"
            ),
        }
    }
}

impl RegistryError {
    /// 给运维看的中文原因。只含接入点编号、表名等本模块自己的信息，不含路径、环境变量名和凭证值。
    pub fn reason_text(&self) -> String {
        match self {
            Self::Open => "登记库打不开：文件不存在、不是有效的数据库或没有读取权限".to_string(),
            Self::Unreadable => {
                "登记库读不出来：只读连接查询失败（文件损坏或没有读取权限）".to_string()
            }
            Self::Schema(table) => format!("登记库缺少表或列：{table}"),
            Self::BaseUrl(id) => {
                format!("接入点 {id} 的地址必须是 https（只有本机回环地址允许 http）")
            }
            Self::Format(id) => format!(
                "接入点 {id} 的格式不受支持（只支持 anthropic_messages、openai_chat、openai_responses）"
            ),
        }
    }
}

/// 启动探测：三张主表各做一次零行查询。缺表或缺列 -> RegistryError::Schema。
const REQUIRED_PROBES: [(&str, &str); 2] = [
    (
        "providers",
        "SELECT id, name, credential_ref, enabled FROM providers LIMIT 0",
    ),
    (
        "endpoints",
        "SELECT id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled FROM endpoints LIMIT 0",
    ),
];

/// 本二进制对登记库的结构要求（`/admin/schema` 与 `admin apply` 的写前校验共用）。
///
/// 是「加载要读的列」与「`admin apply` 要写的列」的并集：比上面的 `REQUIRED_PROBES` 多出
/// `model_version` / `context_window` / `max_output_tokens` 三列，它们由 `LOAD_SQL` 读。
/// 只列必需列——建表脚本里的展示用列（logo、effort_* 等）缺了不影响读写，不算不兼容：
/// `admin apply` 按库的实际列决定读不读、写不写，缺列时只拒绝想写这些字段的变更。
/// 这份清单同时是「要不要重载」的依据：一条改动前后只在这些列上相同，才算没动网关的快照。
pub const REQUIRED_TABLES: [crate::schema::RequiredTable; 2] = [
    crate::schema::RequiredTable {
        name: "providers",
        columns: &["id", "name", "credential_ref", "enabled"],
    },
    crate::schema::RequiredTable {
        name: "endpoints",
        columns: &[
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
        ],
    },
];

/// v1 只服务对话类模型。embedding / rerank 等即使登记了也不进候选池。
const LOAD_SQL_BASE: &str = "SELECT d.id AS d_id, d.model_name AS d_group, d.native_format AS d_format, d.upstream_model AS d_model, d.base_url AS d_base, d.priority AS d_priority, d.model_version AS d_version, d.context_window AS d_ctx, d.max_output_tokens AS d_max_out, p.name AS p_name, p.credential_ref AS p_credential, 0 AS d_bridge FROM endpoints d JOIN providers p ON p.id = d.provider_id WHERE d.enabled = 1 AND p.enabled = 1 AND d.model_kind = 'chat'";

/// 带密文两列的版本（M2.1）。老库没有这两列时仍用上面那条——读路径不能因为
/// 少了可选列就起不来。加载与库侧探测必须选同一条，否则两边的哈希会不一致。
const LOAD_SQL_SECRET: &str = "SELECT d.id AS d_id, d.model_name AS d_group, d.native_format AS d_format, d.upstream_model AS d_model, d.base_url AS d_base, d.priority AS d_priority, d.model_version AS d_version, d.context_window AS d_ctx, d.max_output_tokens AS d_max_out, p.name AS p_name, p.credential_ref AS p_credential, p.credential_mode AS p_mode, p.credential_ciphertext AS p_cipher, 0 AS d_bridge FROM endpoints d JOIN providers p ON p.id = d.provider_id WHERE d.enabled = 1 AND p.enabled = 1 AND d.model_kind = 'chat'";

/// 带可选 `mcp_bridge_enabled` 列的版本（#349）：老库缺列时用 `0 AS d_bridge`，两边指纹一致。
const LOAD_SQL_BASE_BRIDGE: &str = "SELECT d.id AS d_id, d.model_name AS d_group, d.native_format AS d_format, d.upstream_model AS d_model, d.base_url AS d_base, d.priority AS d_priority, d.model_version AS d_version, d.context_window AS d_ctx, d.max_output_tokens AS d_max_out, p.name AS p_name, p.credential_ref AS p_credential, d.mcp_bridge_enabled AS d_bridge FROM endpoints d JOIN providers p ON p.id = d.provider_id WHERE d.enabled = 1 AND p.enabled = 1 AND d.model_kind = 'chat'";

const LOAD_SQL_SECRET_BRIDGE: &str = "SELECT d.id AS d_id, d.model_name AS d_group, d.native_format AS d_format, d.upstream_model AS d_model, d.base_url AS d_base, d.priority AS d_priority, d.model_version AS d_version, d.context_window AS d_ctx, d.max_output_tokens AS d_max_out, p.name AS p_name, p.credential_ref AS p_credential, p.credential_mode AS p_mode, p.credential_ciphertext AS p_cipher, d.mcp_bridge_enabled AS d_bridge FROM endpoints d JOIN providers p ON p.id = d.provider_id WHERE d.enabled = 1 AND p.enabled = 1 AND d.model_kind = 'chat'";

async fn table_columns(pool: &sqlx::SqlitePool, table: &str) -> Vec<String> {
    let sql = format!("SELECT name FROM pragma_table_info('{table}')");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .fetch_all(pool)
        .await
        .map(|rows| {
            rows.iter()
                .map(|row| row.get::<String, _>("name"))
                .collect::<Vec<_>>()
        })
        .unwrap_or_default()
}

async fn load_sql(pool: &sqlx::SqlitePool) -> &'static str {
    let providers = table_columns(pool, "providers").await;
    let endpoints = table_columns(pool, "endpoints").await;
    let has_provider = |name: &str| providers.iter().any(|column| column == name);
    let has_bridge = endpoints
        .iter()
        .any(|column| column == "mcp_bridge_enabled");
    let has_secret = has_provider("credential_mode") && has_provider("credential_ciphertext");
    match (has_secret, has_bridge) {
        (true, true) => LOAD_SQL_SECRET_BRIDGE,
        (true, false) => LOAD_SQL_SECRET,
        (false, true) => LOAD_SQL_BASE_BRIDGE,
        (false, false) => LOAD_SQL_BASE,
    }
}

/// 校验一条部署的 base_url。
///
/// 规则与配置层一致但**不依赖那个开关**：https 一律放行；http 只允许 loopback 主机，
/// 因为 loopback 本身不出网，凭证明文不会过网络，没必要再让人确认一次。
/// 其它 scheme、缺主机、解析失败一律拒绝。
///
/// 为什么必须在加载时校验：配置层的 GATEWAY_UPSTREAM_BASE_URL 有这道关，
/// 但登记库绕过了它——不补的话运维在库里写一个 http 地址，凭证就明文出去了。
pub(crate) fn validate_base_url(endpoint_id: &str, raw: &str) -> Result<(), RegistryError> {
    let parsed = Url::parse(raw).map_err(|_| RegistryError::BaseUrl(endpoint_id.to_string()))?;
    let allowed = match parsed.scheme() {
        "https" => parsed.host().is_some(),
        "http" => crate::config::is_loopback_http_host(&parsed),
        _ => false,
    };
    if allowed {
        Ok(())
    } else {
        Err(RegistryError::BaseUrl(endpoint_id.to_string()))
    }
}

/// 只读打开登记库。加载与库侧探测共用同一个连接口径（WAL 行为一致，哈希才可比）。
async fn open_read_only(path: &Path) -> Result<sqlx::SqlitePool, RegistryError> {
    let options = SqliteConnectOptions::new().filename(path).read_only(true);
    sqlx::SqlitePool::connect_with(options)
        .await
        .map_err(|_| RegistryError::Open)
}

/// 取密钥失败的类别；诊断消息与 HTTP 错误码由调用方各自映射，不把内部细节带出去。
enum CredentialFailure {
    MissingCiphertext,
    MissingKek,
    DecryptFailed,
    MissingEnv,
}

/// 统一的凭证解析口径：stored 行解开库里的密文，其余行读 credential_ref 指向的环境变量。
fn resolve_credential(
    credential_mode: Option<&str>,
    credential_ciphertext: Option<&str>,
    credential_ref: &str,
    keys: Option<&SecretBox>,
) -> Result<SecretString, CredentialFailure> {
    // 只有显式标成 stored 的行才走密文；老行（NULL）继续按 credential_ref 取环境变量。
    let stored = credential_mode.is_some_and(|mode| mode.eq_ignore_ascii_case("stored"));
    if stored {
        let ciphertext = credential_ciphertext
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .ok_or(CredentialFailure::MissingCiphertext)?;
        let sealed = keys.ok_or(CredentialFailure::MissingKek)?;
        let plaintext = sealed
            .open(ciphertext)
            .map_err(|_| CredentialFailure::DecryptFailed)?;
        return Ok(SecretString::from_env_value(plaintext));
    }
    match std::env::var(credential_ref) {
        Ok(raw) if !raw.is_empty() => Ok(SecretString::from_env_value(raw)),
        _ => Err(CredentialFailure::MissingEnv),
    }
}

/// 由跳过原因生成结构化条目：原因码与诊断句模板集中在这一处，二者必须同源。
fn skipped_endpoint_for(row: &RowValues, failure: &CredentialFailure) -> SkippedEndpoint {
    let (reason, reason_text) = match failure {
        CredentialFailure::MissingCiphertext => (
            "credential_missing_ciphertext",
            format!(
                "接入点 {} 标成存密文，但库里没有密文（先跑 admin import-credentials 或在界面上录入）：已跳过",
                row.id
            ),
        ),
        CredentialFailure::MissingKek => (
            "credential_missing_kek",
            format!(
                "接入点 {} 的密钥存在库里，但没配总钥匙（AGW_KEK / AGW_KEK_FILE）：已跳过",
                row.id
            ),
        ),
        CredentialFailure::DecryptFailed => (
            "credential_decrypt_failed",
            format!(
                "接入点 {} 的密文解不开（总钥匙不对或密文被改过）：已跳过",
                row.id
            ),
        ),
        CredentialFailure::MissingEnv => (
            "credential_env_missing",
            format!(
                "接入点 {} 的凭证环境变量 {} 没设或为空：已跳过",
                row.id, row.credential_ref
            ),
        ),
    };
    SkippedEndpoint {
        endpoint_id: row.id.clone(),
        reason,
        reason_text,
    }
}

/// 取一条部署的密钥：优先用库里的密文（M2.1），老行仍按环境变量取。
/// 拿不到只跳过这一行——诊断里只出现接入点 id 与变量名，永远不带密钥材料。
fn credential_for(
    row: &RowValues,
    keys: Option<&SecretBox>,
    diagnostics: &mut Vec<String>,
    skipped: &mut Vec<SkippedEndpoint>,
) -> Option<SecretString> {
    match resolve_credential(
        row.credential_mode.as_deref(),
        row.credential_ciphertext.as_deref(),
        &row.credential_ref,
        keys,
    ) {
        Ok(secret) => Some(secret),
        Err(failure) => {
            let entry = skipped_endpoint_for(row, &failure);
            diagnostics.push(entry.reason_text.clone());
            skipped.push(entry);
            None
        }
    }
}

/// 管理面使用接入方自己的凭证访问上游（拉模型列表、查余额）前读出的材料：
/// 模板键、可用凭证与明文指纹（仅用于缓存键，不是密钥材料）。
/// 不返回库路径或失败细节；拿不到凭证时 credential 为 None，由调用方决定是否必须。
pub(crate) struct ProviderModelsCredential {
    pub provider_type: Option<String>,
    pub credential: Option<SecretString>,
    /// 老登记库没有 `credential_fingerprint` 列时为 None；缓存按固定占位处理。
    pub credential_fingerprint: Option<String>,
}

/// 对已有接入方读它的模板键、凭证与指纹（不解密返回给管理面）。
pub(crate) async fn provider_models_credential(
    path: &Path,
    provider_id: &str,
) -> Result<Option<ProviderModelsCredential>, RegistryError> {
    let pool = open_read_only(path).await?;
    let columns = sqlx::query("SELECT name FROM pragma_table_info('providers')")
        .fetch_all(&pool)
        .await
        .map_err(|_| RegistryError::Open)?
        .iter()
        .map(|row| row.get::<String, _>("name"))
        .collect::<Vec<_>>();
    let has = |name: &str| columns.iter().any(|column| column == name);
    let type_expr = if has("type") { "\"type\"" } else { "NULL" };
    let mode_expr = if has("credential_mode") {
        "credential_mode"
    } else {
        "NULL"
    };
    let cipher_expr = if has("credential_ciphertext") {
        "credential_ciphertext"
    } else {
        "NULL"
    };
    let fingerprint_expr = if has("credential_fingerprint") {
        "credential_fingerprint"
    } else {
        "NULL"
    };
    let sql = format!(
        "SELECT {type_expr} AS p_type, credential_ref AS p_ref, {mode_expr} AS p_mode, {cipher_expr} AS p_cipher, {fingerprint_expr} AS p_fingerprint FROM providers WHERE id = ?1"
    );
    let row = sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(provider_id)
        .fetch_optional(&pool)
        .await
        .map_err(|_| RegistryError::Open)?;
    let Some(row) = row else {
        return Ok(None);
    };
    let provider_type = row
        .try_get::<Option<String>, _>("p_type")
        .ok()
        .flatten()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty());
    let credential_ref = row.try_get::<String, _>("p_ref").unwrap_or_default();
    let credential_mode = row.try_get::<Option<String>, _>("p_mode").ok().flatten();
    let credential_ciphertext = row.try_get::<Option<String>, _>("p_cipher").ok().flatten();
    let credential_fingerprint = row
        .try_get::<Option<String>, _>("p_fingerprint")
        .ok()
        .flatten()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty());
    let keys = SecretBox::from_env().ok();
    let credential = resolve_credential(
        credential_mode.as_deref(),
        credential_ciphertext.as_deref(),
        &credential_ref,
        keys.as_ref(),
    )
    .ok();
    Ok(Some(ProviderModelsCredential {
        provider_type,
        credential,
        credential_fingerprint,
    }))
}

async fn read_setting_value(pool: &sqlx::SqlitePool, key: &str) -> Option<String> {
    let row = sqlx::query("SELECT value FROM settings WHERE key = ?1")
        .bind(key)
        .fetch_optional(pool)
        .await
        .ok()??;
    row.try_get::<String, _>("value").ok()
}

async fn load_model_groups(pool: &sqlx::SqlitePool) -> HashMap<String, ModelGroupInfo> {
    let mut out = HashMap::new();
    let Ok(rows) = sqlx::query(
        "SELECT id, display_name, description, published, default_context_window, default_max_output_tokens, sort_strategy, sort_order FROM model_groups",
    )
    .fetch_all(pool)
    .await
    else {
        return out;
    };
    for row in rows {
        let id: String = row.try_get("id").unwrap_or_default();
        if id.is_empty() {
            continue;
        }
        let info = ModelGroupInfo {
            id: id.clone(),
            display_name: row
                .try_get::<Option<String>, _>("display_name")
                .ok()
                .flatten(),
            description: row
                .try_get::<Option<String>, _>("description")
                .ok()
                .flatten(),
            published: row
                .try_get::<i64, _>("published")
                .map(|v| v != 0)
                .unwrap_or(true),
            default_context_window: row
                .try_get::<Option<i64>, _>("default_context_window")
                .ok()
                .flatten(),
            default_max_output_tokens: row
                .try_get::<Option<i64>, _>("default_max_output_tokens")
                .ok()
                .flatten(),
            sort_strategy: row
                .try_get::<String, _>("sort_strategy")
                .unwrap_or_else(|_| "priority".into()),
            sort_order: row.try_get::<Option<i64>, _>("sort_order").ok().flatten(),
            visibility_mode: "all".into(),
            visible_orgs: Vec::new(),
        };
        out.insert(id, info);
    }
    if let Ok(rows) = sqlx::query("SELECT model_group_id, org_id FROM model_group_visibility")
        .fetch_all(pool)
        .await
    {
        for row in rows {
            let group: String = row.try_get("model_group_id").unwrap_or_default();
            let org: String = row.try_get("org_id").unwrap_or_default();
            if let Some(info) = out.get_mut(&group) {
                info.visibility_mode = "selected".into();
                info.visible_orgs.push(org);
            }
        }
    }
    out
}

const QUOTA_SELECT_SQL: &str = "SELECT scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason FROM quota_policies";

fn quota_policy_from_row(row: &SqliteRow, scope_kind: String, scope_id: String) -> QuotaPolicy {
    QuotaPolicy {
        scope_kind,
        scope_id,
        period: row.try_get("period").unwrap_or_else(|_| "month".into()),
        max_amount_micros: row
            .try_get::<Option<i64>, _>("max_amount_micros")
            .ok()
            .flatten(),
        max_tokens: row.try_get::<Option<i64>, _>("max_tokens").ok().flatten(),
        max_requests: row.try_get::<Option<i64>, _>("max_requests").ok().flatten(),
        rpm: row.try_get::<Option<i64>, _>("rpm").ok().flatten(),
        tpm: row.try_get::<Option<i64>, _>("tpm").ok().flatten(),
        concurrency: row.try_get::<Option<i64>, _>("concurrency").ok().flatten(),
        limit_mode: row.try_get("limit_mode").unwrap_or_else(|_| "soft".into()),
        overage_action: row
            .try_get("overage_action")
            .unwrap_or_else(|_| "alert".into()),
        reason: row.try_get("reason").unwrap_or_default(),
    }
}

/// 快照只加载其他作用域配额；组织层、密钥层与团队成员预算由数据面按请求实时读取（#140/#485 共享配额契约）。
async fn load_quotas(pool: &sqlx::SqlitePool) -> HashMap<(String, String), QuotaPolicy> {
    let mut out = HashMap::new();
    let Ok(rows) = sqlx::query(QUOTA_SELECT_SQL).fetch_all(pool).await else {
        return out;
    };
    for row in rows {
        let scope_kind: String = row.try_get("scope_kind").unwrap_or_default();
        let scope_id: String = row.try_get("scope_id").unwrap_or_default();
        if scope_kind.is_empty()
            || scope_id.is_empty()
            || scope_kind == "org"
            || scope_kind == "key"
            || scope_kind == "team_member"
        {
            continue;
        }
        let policy = quota_policy_from_row(&row, scope_kind.clone(), scope_id.clone());
        out.insert((scope_kind, scope_id), policy);
    }
    out
}

/// 按请求实时读取一条配额策略（数据面用于组织层、密钥层与团队成员预算）；缺配额表或读失败由调用方按失败放行处理。
pub async fn load_quota_for(
    pool: &sqlx::SqlitePool,
    scope_kind: &str,
    scope_id: &str,
) -> Result<Option<QuotaPolicy>, sqlx::Error> {
    let sql = format!("{QUOTA_SELECT_SQL} WHERE scope_kind = ?1 AND scope_id = ?2");
    let row = sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(scope_kind)
        .bind(scope_id)
        .fetch_optional(pool)
        .await?;
    Ok(row.map(|row| quota_policy_from_row(&row, scope_kind.to_string(), scope_id.to_string())))
}

/// 数据面实时读配额用的只读连接池（#140 共享配额契约）。
pub async fn open_runtime_pool(path: &Path) -> Result<sqlx::SqlitePool, RegistryError> {
    open_read_only(path).await
}

async fn load_routing_policy(pool: &sqlx::SqlitePool) -> RoutingPolicy {
    let mut policy = RoutingPolicy::default();
    let Some(raw) = read_setting_value(pool, "routing.policy").await else {
        return policy;
    };
    let Ok(value) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return policy;
    };
    if let Some(v) = value.get("failover_enabled").and_then(|v| v.as_bool()) {
        policy.failover_enabled = v;
    }
    if let Some(v) = value.get("allow_cross_provider").and_then(|v| v.as_bool()) {
        policy.allow_cross_provider = v;
    }
    if let Some(items) = value.get("candidate_order").and_then(|v| v.as_array()) {
        policy.candidate_order = items
            .iter()
            .filter_map(|item| item.as_str().map(str::to_string))
            .collect();
    }
    policy
}

async fn load_timing_policy(pool: &sqlx::SqlitePool) -> Option<TimingPolicy> {
    let mut policy = TimingPolicy::default();
    let raw = read_setting_value(pool, "upstream.timing").await?;
    let Ok(value) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return None;
    };
    if let Some(v) = value.get("connect_timeout_ms").and_then(|v| v.as_u64()) {
        if v > 0 {
            policy.connect_timeout_ms = v;
        }
    }
    if let Some(v) = value.get("headers_timeout_ms").and_then(|v| v.as_u64()) {
        if v > 0 {
            policy.headers_timeout_ms = v;
        }
    }
    if let Some(v) = value.get("max_retries").and_then(|v| v.as_u64()) {
        policy.max_retries = v.min(u32::MAX as u64) as u32;
    }
    Some(policy)
}

async fn load_circuit_policy(pool: &sqlx::SqlitePool) -> Option<CircuitPolicy> {
    let mut policy = CircuitPolicy::default();
    let raw = read_setting_value(pool, "circuit.policy").await?;
    let Ok(value) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return None;
    };
    if let Some(v) = value.get("failure_threshold").and_then(|v| v.as_u64()) {
        if v > 0 {
            policy.failure_threshold = v.min(u32::MAX as u64) as u32;
        }
    }
    if let Some(v) = value.get("open_cooldown_ms").and_then(|v| v.as_u64()) {
        policy.open_cooldown_ms = v;
    }
    if let Some(v) = value.get("half_open_successes").and_then(|v| v.as_u64()) {
        if v > 0 {
            policy.half_open_successes = v.min(u32::MAX as u64) as u32;
        }
    }
    if let Some(v) = value.get("half_open_permits").and_then(|v| v.as_u64()) {
        if v > 0 {
            policy.half_open_permits = v.min(u32::MAX as u64) as u32;
        }
    }
    Some(policy)
}

/// 六类非接入点配置的统一读取结果（#186）：加载与库侧探测共用同一入口，
/// 过滤条件、默认值、解析器与规范序列化因此只有一份。
#[derive(Default)]
struct ConfigSnapshot {
    model_groups: HashMap<String, ModelGroupInfo>,
    quotas: HashMap<(String, String), QuotaPolicy>,
    routing_policy: RoutingPolicy,
    timing_policy: Option<TimingPolicy>,
    circuit_policy: Option<CircuitPolicy>,
    day_offset_minutes: i32,
    mcp_policy: McpPolicy,
    mcp_credentials: Vec<McpCredentialRow>,
}

async fn load_config_snapshot(pool: &sqlx::SqlitePool) -> ConfigSnapshot {
    ConfigSnapshot {
        model_groups: load_model_groups(pool).await,
        quotas: load_quotas(pool).await,
        routing_policy: load_routing_policy(pool).await,
        timing_policy: load_timing_policy(pool).await,
        circuit_policy: load_circuit_policy(pool).await,
        day_offset_minutes: crate::usage_time::read_day_offset(pool).await,
        mcp_policy: load_mcp_policy(pool).await,
        mcp_credentials: load_mcp_credential_rows(pool).await,
    }
}

async fn load_mcp_policy(pool: &sqlx::SqlitePool) -> McpPolicy {
    match read_setting_value(pool, MCP_POLICY_KEY).await {
        Some(raw) => McpPolicy::parse_json(&raw).unwrap_or_default(),
        None => McpPolicy::default(),
    }
}

async fn load_mcp_credential_rows(pool: &sqlx::SqlitePool) -> Vec<McpCredentialRow> {
    let Ok(rows) = sqlx::query(
        "SELECT origin, ciphertext, fingerprint, hint, updated_at FROM mcp_credentials ORDER BY origin",
    )
    .fetch_all(pool)
    .await
    else {
        return Vec::new();
    };
    rows.iter()
        .filter_map(|row| {
            Some(McpCredentialRow {
                origin: row.try_get("origin").ok()?,
                ciphertext: row.try_get("ciphertext").ok()?,
                fingerprint: row.try_get("fingerprint").ok()?,
                hint: row.try_get("hint").ok()?,
                updated_at: row.try_get("updated_at").ok()?,
            })
        })
        .collect()
}

/// MCP 类别的规范行：策略规范化 JSON 与凭证元数据（密文只以摘要出现）。
fn mcp_lines(config: &ConfigSnapshot) -> Vec<String> {
    let mut lines = vec![format!("policy\t{}\n", config.mcp_policy.canonical_json())];
    let mut credentials = config.mcp_credentials.clone();
    credentials.sort_by(|a, b| a.origin.cmp(&b.origin));
    for row in credentials {
        lines.push(format!(
            "cred\t{}\t{}\t{}\t{}\t{}\n",
            encode_text(&row.origin),
            encode_text(&hash_text(&row.ciphertext)),
            encode_text(&row.fingerprint),
            encode_text(&row.hint),
            encode_text(&row.updated_at),
        ));
    }
    lines
}

impl Registry {
    /// 打开只读库并加载全部部署。失败一律返回错误，不静默降级到单上游——
    /// 运维配了登记却读不出来，静默退回单上游会让「为什么只有一家在跑」无从追查。
    pub async fn load(path: &Path) -> Result<Self, RegistryError> {
        Self::load_with_keys(path, SecretBox::from_env().ok()).await
    }

    /// 总钥匙由调用方传入，便于测试注入；生产路径 `load` 只从环境读。
    async fn load_with_keys(
        path: &Path,
        secret_box: Option<SecretBox>,
    ) -> Result<Self, RegistryError> {
        let pool = open_read_only(path).await?;

        for (table, probe) in REQUIRED_PROBES {
            if sqlx::query(probe).fetch_all(&pool).await.is_err() {
                pool.close().await;
                return Err(RegistryError::Schema(table));
            }
        }

        let sql = load_sql(&pool).await;
        let rows = match sqlx::query(sql).fetch_all(&pool).await {
            Ok(rows) => rows,
            Err(_) => {
                pool.close().await;
                return Err(RegistryError::Unreadable);
            }
        };
        // 统计时区、模型组、配额、设置与接入点行共用同一套读取入口，
        // settings 表或键缺失按默认值处理（老库没有这张表也能起）。
        let config = load_config_snapshot(&pool).await;
        pool.close().await;

        let values: Vec<RowValues> = rows
            .iter()
            .map(read_row_values)
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| RegistryError::Unreadable)?;

        // 快照哈希按**全部**参与选路的行与六类配置算，与库侧探测同一口径
        // （见 SnapshotMeta::content_hash）：凭证是否解析成功不影响它，
        // 否则「少一把钥匙」会被误判成「库改过、待重载」。
        let lines = sorted_canonical_lines(values.clone());
        let categories = CategoryFingerprints::compute(&lines, &config);
        let meta = SnapshotMeta::from_categories(lines.len(), categories);

        // 逐行准备可用部署。凭证拿不到就跳过这一行并记诊断（M1.1），不再拦整个启动。
        let mut diagnostics: Vec<String> = Vec::new();
        let mut skipped_endpoints: Vec<SkippedEndpoint> = Vec::new();
        let mut prepared: Vec<(RowValues, NativeFormat, SecretString)> =
            Vec::with_capacity(values.len());
        let mut by_group: HashMap<String, Vec<Endpoint>> = HashMap::new();
        for v in values {
            let group = v.group.clone();
            let Some(api_key) = credential_for(
                &v,
                secret_box.as_ref(),
                &mut diagnostics,
                &mut skipped_endpoints,
            ) else {
                // 组本身仍然存在，只是这次没有可用部署：选路会按「无可用上游」处理，
                // 而不是当成「这个组没登记」退回单上游。
                by_group.entry(group).or_default();
                continue;
            };
            let Some(native_format) = NativeFormat::parse(&v.format_raw) else {
                return Err(RegistryError::Format(v.id.clone()));
            };
            validate_base_url(&v.id, &v.base_url)?;
            prepared.push((v, native_format, api_key));
        }

        let mut credential_refs: Vec<String> = prepared
            .iter()
            .map(|(v, _, _)| v.credential_ref.clone())
            .collect();
        credential_refs.sort();
        credential_refs.dedup();

        for (v, native_format, api_key) in prepared {
            let mcp_bridge_enabled =
                native_format == NativeFormat::OpenAiChat && v.mcp_bridge_enabled;
            by_group.entry(v.group.clone()).or_default().push(Endpoint {
                id: v.id,
                native_format,
                provider: v.provider,
                upstream_model: v.upstream_model,
                base_url: v.base_url,
                api_key,
                priority: v.priority,
                model_version: v.model_version,
                context_window: v.context_window,
                max_output_tokens: v.max_output_tokens,
                mcp_bridge_enabled,
            });
        }

        for list in by_group.values_mut() {
            // 全局默认顺序：priority 降序，同优先级按 id 升序（确定性）。
            list.sort_by(|a, b| b.priority.cmp(&a.priority).then_with(|| a.id.cmp(&b.id)));
        }

        let ConfigSnapshot {
            model_groups,
            quotas,
            routing_policy,
            timing_policy,
            circuit_policy,
            day_offset_minutes,
            mcp_policy,
            mcp_credentials: credential_rows,
        } = config;

        // #352：凭证在快照加载时解密进内存；总钥匙缺失或解不开不拦加载，
        // 只把该凭标记为不可用，使用它的请求失败关闭。
        let mut mcp_credentials: HashMap<String, McpCredential> = HashMap::new();
        for row in credential_rows {
            let token = secret_box
                .as_ref()
                .and_then(|keys| keys.open(&row.ciphertext).ok())
                .map(SecretString::new);
            mcp_credentials.insert(
                row.origin.clone(),
                McpCredential {
                    origin: row.origin,
                    fingerprint: row.fingerprint,
                    hint: row.hint,
                    updated_at: row.updated_at,
                    token,
                },
            );
        }

        // #190：结构化条目按 endpoint_id 升序；诊断仍按原有顺序返回。
        skipped_endpoints.sort_by(|a, b| a.endpoint_id.cmp(&b.endpoint_id));

        Ok(Self {
            by_group,
            meta,
            model_groups,
            quotas,
            routing_policy,
            timing_policy,
            circuit_policy,
            credential_refs,
            diagnostics,
            skipped_endpoints,
            day_offset_minutes,
            mcp_policy,
            mcp_credentials,
        })
    }

    /// 某个模型组的候选部署，已按全局默认顺序排好。
    ///
    /// 返回 None 表示这个组没登记（调用方退回单上游）；返回空切片表示组存在但没有可用部署
    /// （调用方按「无可用上游」处理）。两者语义不同，不能合并。
    /// 启动时被跳过的接入点及原因（M2.1）。只给管理接口看，不含任何密钥材料。
    pub fn diagnostics(&self) -> &[String] {
        &self.diagnostics
    }

    /// #190：被跳过接入点的结构化条目，按 `endpoint_id` 升序；与 `diagnostics` 同源同数。
    pub fn skipped_endpoints(&self) -> &[SkippedEndpoint] {
        &self.skipped_endpoints
    }

    /// #190：真正加载进入选路表的接入点数 = `endpoint_count` 减被跳过行数。
    pub fn loaded_endpoint_count(&self) -> usize {
        self.meta
            .endpoint_count
            .saturating_sub(self.skipped_endpoints.len())
    }

    /// 统计时区偏移（分钟）。
    pub fn day_offset_minutes(&self) -> i32 {
        self.day_offset_minutes
    }

    pub fn candidates(&self, model: &str) -> Option<&[Endpoint]> {
        self.by_group.get(model).map(Vec::as_slice)
    }

    /// 对外模型列表（`/v1/models`）的模型组顺序（M3.2）：按模型组 `sort_order` 升序，
    /// 空值排最后，同值（或都为空）按组名升序。
    ///
    /// 只影响对外列表展示；选路候选的 `sort_strategy` 与 `routes()`（`/admin/routes` 按组名）
    /// 都不受它影响。
    pub fn model_list(&self) -> Vec<(&str, &[Endpoint])> {
        let mut groups: Vec<(&str, &[Endpoint])> = self
            .by_group
            .iter()
            .map(|(model, list)| (model.as_str(), list.as_slice()))
            .collect();
        // 显式把「空值」排在最后：Option 自身的序是 None 在前，不能直接比较。
        groups.sort_by(|a, b| {
            let a_order = self
                .model_groups
                .get(a.0)
                .and_then(|group| group.sort_order);
            let b_order = self
                .model_groups
                .get(b.0)
                .and_then(|group| group.sort_order);
            (a_order.is_none(), a_order.unwrap_or(0), a.0).cmp(&(
                b_order.is_none(),
                b_order.unwrap_or(0),
                b.0,
            ))
        });
        groups
    }

    /// 选路表的只读导出（规划 M3.1）：每个模型组的候选接入点，按**已加载的顺序**，组按名字排序。
    ///
    /// 顺序就是选路时逐个尝试的顺序（priority 降序、同优先级 id 升序）。这里**不再排序**，
    /// 交出的就是选路器迭代的那同一个切片——界面照它展示，才不会在待重载时误导人。
    pub fn routes(&self) -> Vec<(&str, &[Endpoint])> {
        let mut groups: Vec<(&str, &[Endpoint])> = self
            .by_group
            .iter()
            .map(|(model, list)| (model.as_str(), list.as_slice()))
            .collect();
        groups.sort_by(|a, b| a.0.cmp(b.0));
        groups
    }

    /// 按 id 找一个**已加载**的接入点。停用的、改了还没重载的都不在快照里，找不到就是找不到——
    /// 连通性测试要的是「网关现在实际会连的那一头」。
    pub fn find(&self, id: &str) -> Option<&Endpoint> {
        self.by_group
            .values()
            .flatten()
            .find(|endpoint| endpoint.id == id)
    }

    /// 已登记的模型组数量，只用于启动日志。
    pub fn group_count(&self) -> usize {
        self.by_group.len()
    }

    /// 登记里各接入点引用的凭证环境变量名（去重、排序）。只给名字，不给值。
    pub fn credential_refs(&self) -> Vec<String> {
        self.credential_refs.clone()
    }

    /// 已加载快照的元数据（行数、哈希、加载时间）。管理只读接口对外暴露它。
    pub fn meta(&self) -> &SnapshotMeta {
        &self.meta
    }

    /// 模型组属性；没有这一行返回 None（按兼容口径全部可见）。
    #[allow(dead_code)]
    pub fn model_group(&self, model: &str) -> Option<&ModelGroupInfo> {
        self.model_groups.get(model)
    }

    /// 模型组对该组织是否可见（M3.3）：未登记组、未发布、或限定组织而不在名单里都不可见。
    pub fn is_model_visible(&self, model: &str, org_id: Option<&str>) -> bool {
        let Some(group) = self.model_groups.get(model) else {
            return true;
        };
        if !group.published {
            return false;
        }
        if group.visibility_mode == "selected" {
            return match org_id {
                Some(org) => group.visible_orgs.iter().any(|allowed| allowed == org),
                None => false,
            };
        }
        true
    }

    /// 取某个 scope 的配额策略（M6）。
    pub fn quota(&self, scope_kind: &str, scope_id: &str) -> Option<&QuotaPolicy> {
        self.quotas
            .get(&(scope_kind.to_string(), scope_id.to_string()))
    }

    pub fn routing_policy(&self) -> &RoutingPolicy {
        &self.routing_policy
    }

    pub fn timing_policy(&self) -> Option<TimingPolicy> {
        self.timing_policy
    }

    pub fn circuit_policy(&self) -> Option<CircuitPolicy> {
        self.circuit_policy
    }

    /// #352：MCP 桥接治理策略（缺省为空来源，失败关闭）。
    pub fn mcp_policy(&self) -> &McpPolicy {
        &self.mcp_policy
    }

    /// #352：按规范化来源取保存的 MCP 凭证。
    pub fn mcp_credential(&self, origin: &str) -> Option<&McpCredential> {
        self.mcp_credentials.get(origin)
    }

    /// 模型组的候选部署在路由时采用的排序策略（M3.2）。
    pub fn sort_strategy(&self, model: &str) -> &str {
        self.model_groups
            .get(model)
            .map(|group| group.sort_strategy.as_str())
            .unwrap_or("priority")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 一行参与选路的数据。凭证值不在其中——哈希在类型上就与凭证值无关。
    fn value(id: &str, group: &str, priority: i64) -> RowValues {
        RowValues {
            id: id.to_string(),
            group: group.to_string(),
            format_raw: "anthropic_messages".to_string(),
            provider: "p".to_string(),
            upstream_model: "m".to_string(),
            base_url: "https://example.test/anthropic".to_string(),
            priority,
            model_version: None,
            context_window: None,
            max_output_tokens: None,
            credential_ref: "DEEPSEEK_API_KEY".to_string(),
            credential_mode: None,
            credential_ciphertext: None,
            mcp_bridge_enabled: false,
        }
    }

    fn registry_of(values: Vec<RowValues>) -> Registry {
        // 与 load() 一致：排序 → 哈希 → 分组 → 组内默认顺序。
        let lines = sorted_canonical_lines(values.clone());
        let meta = SnapshotMeta::from_lines(&lines);
        let mut by_group: HashMap<String, Vec<Endpoint>> = HashMap::new();
        for v in values {
            by_group.entry(v.group.clone()).or_default().push(Endpoint {
                id: v.id,
                native_format: NativeFormat::parse(&v.format_raw).expect("测试用合法协议"),
                provider: v.provider,
                upstream_model: v.upstream_model,
                base_url: v.base_url,
                api_key: SecretString::from_str_for_test("sk-test"),
                priority: v.priority,
                model_version: v.model_version,
                context_window: v.context_window,
                max_output_tokens: v.max_output_tokens,
                mcp_bridge_enabled: v.mcp_bridge_enabled
                    && NativeFormat::parse(&v.format_raw) == Some(NativeFormat::OpenAiChat),
            });
        }
        for group in by_group.values_mut() {
            group.sort_by(|a, b| b.priority.cmp(&a.priority).then_with(|| a.id.cmp(&b.id)));
        }
        Registry {
            by_group,
            meta,
            model_groups: HashMap::new(),
            quotas: HashMap::new(),
            routing_policy: RoutingPolicy::default(),
            timing_policy: None,
            circuit_policy: None,
            credential_refs: Vec::new(),
            diagnostics: Vec::new(),
            skipped_endpoints: Vec::new(),
            day_offset_minutes: 0,
            mcp_policy: McpPolicy::default(),
            mcp_credentials: HashMap::new(),
        }
    }

    /// 默认顺序：priority 降序；同优先级按 id 升序，保证确定性。
    #[test]
    fn default_order_is_priority_desc_then_id() {
        let r = registry_of(vec![
            value("b", "g", 5),
            value("a", "g", 5),
            value("c", "g", 9),
            value("d", "g", 1),
        ]);
        let ids: Vec<&str> = r
            .candidates("g")
            .expect("组存在")
            .iter()
            .map(|d| d.id.as_str())
            .collect();
        assert_eq!(ids, vec!["c", "a", "b", "d"]);
    }

    /// 对外模型列表顺序（M3.2）：sort_order 升序、空值最后、同值按组名升序；
    /// 不改变选路表 routes() 的按名排序。
    #[test]
    fn model_list_orders_by_sort_order_then_id_with_nulls_last() {
        let mut r = registry_of(vec![
            value("e1", "alpha", 1),
            value("e2", "beta", 1),
            value("e3", "delta", 1),
            value("e4", "gamma", 1),
        ]);
        for (id, sort_order) in [
            ("alpha", None),
            ("beta", Some(10)),
            ("delta", Some(10)),
            ("gamma", None),
        ] {
            r.model_groups.insert(
                id.to_string(),
                ModelGroupInfo {
                    id: id.to_string(),
                    sort_order,
                    ..ModelGroupInfo::default()
                },
            );
        }
        let names: Vec<&str> = r.model_list().iter().map(|(model, _)| *model).collect();
        assert_eq!(
            names,
            ["beta", "delta", "alpha", "gamma"],
            "小值在前，同值按组名，空值最后也按组名"
        );
        // 选路表契约不变：组仍按名字排序。
        let routes: Vec<&str> = r.routes().iter().map(|(model, _)| *model).collect();
        assert_eq!(routes, ["alpha", "beta", "delta", "gamma"]);
    }

    /// 未登记的组返回 None（-> 退回单上游），不是空切片。
    #[test]
    fn unknown_group_is_none_not_empty() {
        let r = registry_of(vec![value("a", "g", 1)]);
        assert!(r.candidates("nope").is_none());
        assert_eq!(r.candidates("g").expect("组存在").len(), 1);
    }

    /// base_url 校验：https 一律放行；http 只放 loopback；其它一律拒绝。
    #[test]
    fn base_url_must_be_https_or_loopback_http() {
        for ok in [
            "https://api.deepseek.com/anthropic",
            "https://api.deepseek.com/anthropic/",
            "http://127.0.0.1:1234",
            "http://127.0.0.1",
            "http://[::1]:1234",
            "http://localhost:1234",
            "http://LOCALHOST:1234",
        ] {
            assert!(validate_base_url("d", ok).is_ok(), "应当放行: {ok}");
        }
        for bad in [
            "http://api.deepseek.com",
            "http://169.254.169.254",
            "ftp://api.deepseek.com/anthropic",
            "api.deepseek.com/anthropic",
            "https://",
            "",
        ] {
            assert_eq!(
                validate_base_url("d", bad),
                Err(RegistryError::BaseUrl("d".to_string())),
                "应当拒绝: {bad}"
            );
        }
    }

    /// 快照元数据：条数正确；同一组行不管以什么顺序给出，哈希一致（确定性）。
    #[test]
    fn meta_hash_is_order_independent_and_counts_rows() {
        let r1 = registry_of(vec![value("a", "g", 1), value("b", "g", 2)]);
        let r2 = registry_of(vec![value("b", "g", 2), value("a", "g", 1)]);
        assert_eq!(r1.meta.endpoint_count, 2);
        assert_eq!(r1.meta.content_hash, r2.meta.content_hash);
    }

    /// 参与选路的字段变化必须改变哈希——抽优先级与凭证变量名两个代表。
    #[test]
    fn meta_hash_changes_when_participating_fields_change() {
        let base = registry_of(vec![value("a", "g", 1)]);
        let r2 = registry_of(vec![value("a", "g", 2)]);
        assert_ne!(base.meta.content_hash, r2.meta.content_hash);

        let mut switched = value("a", "g", 1);
        switched.credential_ref = "OTHER_API_KEY".to_string();
        let r3 = registry_of(vec![switched]);
        assert_ne!(base.meta.content_hash, r3.meta.content_hash);
    }
    // 凭证值不进哈希由类型保证：`RowValues` 没有 api_key 字段，凭证值在哈希计算之后才出现。

    /// #186：空快照的哈希不再等于 SHA-256 空串——七类配置分段后固定值变了；
    /// 零行快照两次计算稳定，管理面复算零行时必须得到同一个值。
    #[test]
    fn empty_snapshot_hash_is_not_sha256_of_nothing_and_is_stable() {
        let r = registry_of(Vec::new());
        let again = registry_of(Vec::new());
        assert_eq!(r.meta.endpoint_count, 0);
        assert_eq!(r.meta.content_hash, again.meta.content_hash);
        assert_eq!(r.meta.content_hash.len(), 64);
        assert!(r
            .meta
            .content_hash
            .chars()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
        assert_ne!(
            r.meta.content_hash, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            "七类配置分段后空快照哈希不再是空串摘要"
        );
    }

    /// #186：凭证来源参与 endpoints 指纹——stored 大小写不敏感、其余归一化为空、
    /// 密文只取摘要；元数据文本不出现密文原文。
    #[test]
    fn meta_hash_tracks_credential_source_without_reading_plaintext() {
        let env_row = value("a", "g", 1);
        let mut stored = env_row.clone();
        stored.credential_mode = Some("stored".to_string());
        stored.credential_ciphertext = Some("ciphertext-one".to_string());
        let mut stored_upper = stored.clone();
        stored_upper.credential_mode = Some("StOrEd".to_string());
        let mut non_stored = env_row.clone();
        non_stored.credential_mode = Some("env".to_string());
        non_stored.credential_ciphertext = Some("ignored-ciphertext".to_string());
        let mut other_cipher = stored.clone();
        other_cipher.credential_ciphertext = Some("ciphertext-two".to_string());

        let base = registry_of(vec![env_row]);
        let r_non_stored = registry_of(vec![non_stored]);
        let r_stored = registry_of(vec![stored]);
        let r_stored_upper = registry_of(vec![stored_upper]);
        let r_other_cipher = registry_of(vec![other_cipher]);

        assert_eq!(
            base.meta.content_hash, r_non_stored.meta.content_hash,
            "非 stored 的 mode 与密文归一化为空"
        );
        assert_eq!(
            r_stored.meta.content_hash, r_stored_upper.meta.content_hash,
            "stored 大小写不敏感"
        );
        assert_ne!(
            base.meta.content_hash, r_stored.meta.content_hash,
            "环境变量改 stored 必须改变哈希"
        );
        assert_ne!(
            r_stored.meta.content_hash, r_other_cipher.meta.content_hash,
            "密文摘要变化必须改变哈希"
        );
        let meta_text = format!("{:?}", r_stored.meta);
        assert!(
            !meta_text.contains("ciphertext-one"),
            "指纹元数据不得出现密文原文: {meta_text}"
        );
    }

    /// 加载时间戳：RFC 3339 UTC（秒级）形态，供管理面直接显示。
    #[test]
    fn meta_loaded_at_is_rfc3339_utc() {
        let r = registry_of(vec![value("a", "g", 1)]);
        assert_eq!(r.meta.loaded_at.len(), 20);
        assert!(r.meta.loaded_at.ends_with('Z'), "{}", r.meta.loaded_at);
    }

    // ─── M0.3：库侧探测 ───

    /// 探测夹具：最小登记库，行内容 (id, group, priority, enabled)。
    async fn probe_fixture(rows: &[(&str, &str, i64, bool)]) -> std::path::PathBuf {
        use sqlx::sqlite::SqliteConnectOptions;
        let path = std::env::temp_dir().join(format!(
            "aigateway-probe-{}.db",
            uuid::Uuid::new_v4().simple()
        ));
        let pool = sqlx::SqlitePool::connect_with(
            SqliteConnectOptions::new()
                .filename(&path)
                .create_if_missing(true),
        )
        .await
        .expect("open probe fixture");
        sqlx::query("CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)")
            .execute(&pool).await.expect("create providers");
        sqlx::query("CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)")
            .execute(&pool).await.expect("create endpoints");
        sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'P', 'DEEPSEEK_API_KEY', 1)")
            .execute(&pool).await.expect("seed provider");
        for (id, group, priority, enabled) in rows {
            sqlx::query("INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES (?1, 'p1', ?2, 'anthropic_messages', ?2, 'http://127.0.0.1:9', 'chat', ?3, ?4)")
                .bind(id)
                .bind(group)
                .bind(priority)
                .bind(*enabled as i64)
                .execute(&pool)
                .await
                .expect("seed endpoint");
        }
        pool.close().await;
        path
    }

    /// M2.1 的夹具：providers 带密文两列，一个接入点。`sealed` 为 None 时留空，
    /// 走「老库还没导入」的环境变量分支。
    async fn stored_fixture(
        mode: Option<&str>,
        sealed: Option<&str>,
        credential_ref: &str,
    ) -> std::path::PathBuf {
        use sqlx::sqlite::SqliteConnectOptions;
        let path = std::env::temp_dir().join(format!(
            "aigateway-secret-{}.db",
            uuid::Uuid::new_v4().simple()
        ));
        let pool = sqlx::SqlitePool::connect_with(
            SqliteConnectOptions::new()
                .filename(&path)
                .create_if_missing(true),
        )
        .await
        .expect("open secret fixture");
        for ddl in [
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, credential_mode TEXT, credential_ciphertext TEXT)",
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
        ] {
            sqlx::query(ddl).execute(&pool).await.expect("ddl");
        }
        sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled, credential_mode, credential_ciphertext) VALUES ('p1', 'P', ?1, 1, ?2, ?3)")
            .bind(credential_ref)
            .bind(mode)
            .bind(sealed)
            .execute(&pool)
            .await
            .expect("seed provider");
        sqlx::query("INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('e1', 'p1', 'g', 'anthropic_messages', 'm', 'https://example.test/anthropic', 'chat', 10, 1)")
            .execute(&pool)
            .await
            .expect("seed endpoint");
        pool.close().await;
        path
    }

    /// 库里的密文用总钥匙解开；同一把钥匙改一个字节就解不开——只跳过并记诊断，不影响加载。
    #[tokio::test]
    async fn stored_secret_is_decrypted_or_skipped_with_diagnostic() {
        let keys = SecretBox::from_key_text(&"ef".repeat(32)).expect("钥匙");
        let sealed = keys.seal("sk-live-registry-test").expect("加密");
        let path = stored_fixture(Some("stored"), Some(&sealed), "").await;
        let registry = Registry::load_with_keys(&path, Some(keys))
            .await
            .expect("加载成功");
        assert!(
            registry.diagnostics().is_empty(),
            "{:?}",
            registry.diagnostics()
        );
        assert_eq!(registry.candidates("g").expect("组在").len(), 1);
        let _ = std::fs::remove_file(&path);

        // 换一把钥匙加密同一段明文：解不开，但加载仍然成功。
        let other = SecretBox::from_key_text(&"34".repeat(32)).expect("另一把钥匙");
        let sealed_other = other.seal("sk-live-registry-test").expect("加密");
        let path = stored_fixture(Some("stored"), Some(&sealed_other), "").await;
        let env_key = SecretBox::from_key_text(&"ef".repeat(32)).expect("环境那把钥匙");
        let registry = Registry::load_with_keys(&path, Some(env_key))
            .await
            .expect("加载不该失败");
        assert_eq!(registry.candidates("g").expect("组还在").len(), 0);
        let joined = registry.diagnostics().join("；");
        assert!(joined.contains("解不开"), "{joined}");
        assert!(!joined.contains("sk-live"), "诊断不能带密钥：{joined}");
        let _ = std::fs::remove_file(&path);
    }

    /// 老库还没导入密钥：只跳过并记诊断，不再让启动失败（M1.1）。
    #[tokio::test]
    async fn missing_env_credential_is_skipped_not_fatal() {
        let path = stored_fixture(None, None, "MISSING_KEY_FOR_TEST").await;
        let registry = Registry::load(&path).await.expect("加载不该失败");
        assert_eq!(registry.candidates("g").expect("组还在").len(), 0);
        let joined = registry.diagnostics().join("；");
        assert!(joined.contains("MISSING_KEY_FOR_TEST"), "{joined}");
        let _ = std::fs::remove_file(&path);
    }

    /// 探测只数参与选路的行：停用行不进计数也不进哈希（M0.2 防误报）。
    #[tokio::test]
    async fn probe_db_counts_only_participating_rows() {
        let path = probe_fixture(&[
            ("a", "g", 1, true),
            ("b", "g", 2, true),
            ("c", "g", 3, false),
        ])
        .await;
        let probe = probe_db(&path).await.expect("probe ok");
        assert_eq!(probe.endpoint_count, 2);
        let _ = std::fs::remove_file(&path);
    }

    /// 同一库探测两次哈希一致；库文件不存在 → Open。
    #[tokio::test]
    async fn probe_db_is_deterministic_and_missing_file_is_open() {
        let path = probe_fixture(&[("a", "g", 1, true)]).await;
        let p1 = probe_db(&path).await.expect("probe ok");
        let p2 = probe_db(&path).await.expect("probe deterministic");
        assert_eq!(p1.content_hash, p2.content_hash);
        let _ = std::fs::remove_file(&path);
        assert_eq!(
            probe_db(Path::new("/nonexistent/aigateway-probe-x.db")).await,
            Err(RegistryError::Open)
        );
    }

    /// 启动文案不带路径、不带凭证值。
    #[test]
    fn errors_never_expose_paths_or_secrets() {
        for err in [
            RegistryError::Open,
            RegistryError::Unreadable,
            RegistryError::Schema("endpoints"),
        ] {
            let msg = err.to_string();
            // 只查两件事：文案指向本模块的变量名或凭证变量名；不含凭证值。
            // 不查斜杠——Unreadable 的文案里本来就有 -wal/-shm。
            assert!(
                msg.contains("GATEWAY_REGISTRY_SQLITE_PATH") || msg.contains("SOME_KEY"),
                "{msg}"
            );
            assert!(!msg.contains("sk-"), "{msg}");
        }
    }

    /// 给运维看的中文原因：五种失败各有一句，带接入点编号或表名，不含路径、环境变量名和凭证值。
    #[test]
    fn reason_text_is_chinese_and_hides_paths_env_and_secrets() {
        let cases: Vec<(RegistryError, &[&str])> = vec![
            (RegistryError::Open, &["登记库", "打不开"]),
            (RegistryError::Unreadable, &["登记库", "读不出来"]),
            (
                RegistryError::Schema("endpoints"),
                &["登记库", "缺", "endpoints"],
            ),
            (
                RegistryError::BaseUrl("d1".to_string()),
                &["接入点 d1", "https", "回环"],
            ),
            (
                RegistryError::Format("e9".to_string()),
                &["接入点 e9", "格式"],
            ),
        ];
        for (err, expected) in cases {
            let text = err.reason_text();
            assert!(
                text.chars().any(|c| ('\u{4e00}'..='\u{9fff}').contains(&c)),
                "必须是中文原因: {text}"
            );
            for part in expected {
                assert!(text.contains(part), "缺少「{part}」: {text}");
            }
            for forbidden in [
                "GATEWAY_REGISTRY_SQLITE_PATH",
                "DEEPSEEK_API_KEY",
                "sk-",
                "/tmp",
                "/nonexistent",
            ] {
                assert!(!text.contains(forbidden), "不得泄露 {forbidden}: {text}");
            }
            assert_ne!(text, err.to_string(), "中文原因不能照抄英文原因");
        }
        assert_eq!(
            RegistryError::BaseUrl("d1".to_string()).reason_text(),
            "接入点 d1 的地址必须是 https（只有本机回环地址允许 http）"
        );
    }
}

#[cfg(test)]
mod schema_drift_tests {
    use super::*;

    /// `SELECT a, b FROM t …` 里选了哪些列。
    fn selected_columns(sql: &str) -> Vec<String> {
        sql.split("SELECT ")
            .nth(1)
            .and_then(|rest| rest.split(" FROM ").next())
            .unwrap_or_default()
            .split(',')
            .map(|column| column.trim().to_string())
            .filter(|column| !column.is_empty())
            .collect()
    }

    /// 语句里所有 `别名.列` 引用。
    fn qualified_references(sql: &str) -> Vec<(char, String)> {
        sql.split(|c: char| !(c.is_ascii_alphanumeric() || c == '_' || c == '.'))
            .filter_map(|token| {
                let (alias, column) = token.split_once('.')?;
                let mut chars = alias.chars();
                let first = chars.next()?;
                (chars.next().is_none() && !column.is_empty()).then(|| (first, column.to_string()))
            })
            .collect()
    }

    fn declared(table: &str) -> &'static [&'static str] {
        REQUIRED_TABLES
            .iter()
            .find(|t| t.name == table)
            .unwrap_or_else(|| panic!("{table} 没在 REQUIRED_TABLES 里声明"))
            .columns
    }

    /// 所需清单不能落后于实际读的列：探测查询与加载查询引用到的每一列都得声明，
    /// 否则写前校验会放行一个随后加载失败的库。
    #[test]
    fn required_tables_cover_every_column_the_loader_reads() {
        for (table, probe) in REQUIRED_PROBES {
            for column in selected_columns(probe) {
                assert!(
                    declared(table).contains(&column.as_str()),
                    "{table}.{column} 被启动探测读取，但没在 REQUIRED_TABLES 里声明"
                );
            }
        }
        for (alias, column) in qualified_references(LOAD_SQL_BASE) {
            let table = match alias {
                'd' => "endpoints",
                'p' => "providers",
                other => panic!("LOAD_SQL 里出现未知别名 {other}.{column}"),
            };
            assert!(
                declared(table).contains(&column.as_str()),
                "{table}.{column} 被加载查询读取，但没在 REQUIRED_TABLES 里声明"
            );
        }
        // 并集确实比启动探测多：这三列由 LOAD_SQL 读，写前校验也必须管到它们。
        for column in ["model_version", "context_window", "max_output_tokens"] {
            assert!(declared("endpoints").contains(&column));
        }
    }

    /// #186：凭证来源两列与模型组、配额、设置表都是可选结构，老库缺它们仍要能加载；
    /// 不能把它们写进必需清单，否则旧库启动会被判缺列。
    #[test]
    fn credential_columns_and_config_tables_stay_optional() {
        for column in ["credential_mode", "credential_ciphertext"] {
            assert!(
                !declared("providers").contains(&column),
                "providers.{column} 是可选列，不能进 REQUIRED_TABLES"
            );
        }
        assert_eq!(
            REQUIRED_TABLES
                .iter()
                .map(|table| table.name)
                .collect::<Vec<_>>(),
            vec!["providers", "endpoints"],
            "模型组、配额、settings 是可选表，不进必需表清单"
        );
    }
}

#[cfg(test)]
mod routes_export_tests {
    use super::*;

    fn endpoint(id: &str, priority: i64) -> Endpoint {
        Endpoint {
            id: id.into(),
            provider: "p".into(),
            native_format: NativeFormat::AnthropicMessages,
            upstream_model: "m".into(),
            base_url: "https://a.example".into(),
            api_key: SecretString::from_env_value("k".into()),
            priority,
            model_version: None,
            context_window: None,
            max_output_tokens: None,
            mcp_bridge_enabled: false,
        }
    }

    /// 导出的顺序就是选路时逐个尝试的顺序：每个模型组交出的都是选路器迭代的那同一个切片。
    #[test]
    fn routes_preserve_the_exact_order_the_router_iterates() {
        let mut by_group: HashMap<String, Vec<Endpoint>> = HashMap::new();
        by_group.insert(
            "z-model".into(),
            vec![endpoint("b", 20), endpoint("a", 20), endpoint("c", 10)],
        );
        by_group.insert("a-model".into(), vec![endpoint("x", 5)]);
        let registry = Registry {
            by_group,
            meta: SnapshotMeta::from_lines(&[]),
            model_groups: HashMap::new(),
            quotas: HashMap::new(),
            routing_policy: RoutingPolicy::default(),
            timing_policy: None,
            circuit_policy: None,
            credential_refs: Vec::new(),
            diagnostics: Vec::new(),
            skipped_endpoints: Vec::new(),
            day_offset_minutes: 0,
            mcp_policy: McpPolicy::default(),
            mcp_credentials: HashMap::new(),
        };

        let routes = registry.routes();
        let names: Vec<&str> = routes.iter().map(|(model, _)| *model).collect();
        assert_eq!(
            names,
            ["a-model", "z-model"],
            "模型组按名字排序，界面上顺序稳定"
        );
        for (model, list) in &routes {
            let candidates = registry.candidates(model).expect("组存在");
            assert!(
                std::ptr::eq(list.as_ptr(), candidates.as_ptr()),
                "{model}: 导出的必须是选路器迭代的同一个切片"
            );
        }
        let order: Vec<&str> = routes[1].1.iter().map(|e| e.id.as_str()).collect();
        assert_eq!(
            order,
            ["b", "a", "c"],
            "已加载的顺序原样交出：priority 降序，同优先级 id 升序"
        );
    }
}
