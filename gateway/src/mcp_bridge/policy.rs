//! #352 MCP 桥接治理策略：`mcp.policy` 解析、来源归一化与匹配、地址分类。
//!
//! 策略值按 JSON 对象校验：拒绝未知字段、非法来源条目与越界数值；缺失字段补默认值。
//! 来源只接受 `host` 或 `host:port`，归一化为小写、去尾部点、IPv6 带方括号、默认端口 443 省略。
//! 缺省或空 `allowed_origins` 失败关闭：不允许任何 MCP 地址。

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

use serde_json::Value;

use crate::config::CircuitBreakerConfig;

/// `mcp.policy` 设置键。
pub const MCP_POLICY_KEY: &str = "mcp.policy";

pub const DEFAULT_MAX_TOOL_ROUNDS: u32 = 8;
pub const DEFAULT_REQUEST_TIMEOUT_MS: u64 = 15000;
pub const DEFAULT_MAX_RETRIES: u32 = 1;
pub const DEFAULT_FAILURE_THRESHOLD: u32 = 5;
pub const DEFAULT_OPEN_COOLDOWN_MS: u64 = 30000;
pub const DEFAULT_HALF_OPEN_SUCCESSES: u32 = 2;
pub const DEFAULT_HALF_OPEN_PERMITS: u32 = 1;

const POLICY_FIELDS: [&str; 8] = [
    "allowed_origins",
    "max_tool_rounds",
    "request_timeout_ms",
    "max_retries",
    "failure_threshold",
    "open_cooldown_ms",
    "half_open_successes",
    "half_open_permits",
];

/// 全局 MCP 桥接策略（归一化后的有效值）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct McpPolicy {
    pub allowed_origins: Vec<String>,
    pub max_tool_rounds: u32,
    pub request_timeout_ms: u64,
    pub max_retries: u32,
    pub failure_threshold: u32,
    pub open_cooldown_ms: u64,
    pub half_open_successes: u32,
    pub half_open_permits: u32,
}

impl Default for McpPolicy {
    fn default() -> Self {
        Self {
            allowed_origins: Vec::new(),
            max_tool_rounds: DEFAULT_MAX_TOOL_ROUNDS,
            request_timeout_ms: DEFAULT_REQUEST_TIMEOUT_MS,
            max_retries: DEFAULT_MAX_RETRIES,
            failure_threshold: DEFAULT_FAILURE_THRESHOLD,
            open_cooldown_ms: DEFAULT_OPEN_COOLDOWN_MS,
            half_open_successes: DEFAULT_HALF_OPEN_SUCCESSES,
            half_open_permits: DEFAULT_HALF_OPEN_PERMITS,
        }
    }
}

impl McpPolicy {
    /// 从 JSON 文本解析并校验。任何非法输入都返回错误列表（首条可读原因）。
    pub fn parse_json(raw: &str) -> Result<Self, Vec<String>> {
        let value: Value = serde_json::from_str(raw)
            .map_err(|_| vec!["mcp.policy 必须是合法 JSON 对象".to_string()])?;
        Self::from_value(&value)
    }

    pub fn from_value(value: &Value) -> Result<Self, Vec<String>> {
        let Some(object) = value.as_object() else {
            return Err(vec!["mcp.policy 必须是 JSON 对象".to_string()]);
        };
        let mut errors = Vec::new();
        for key in object.keys() {
            if !POLICY_FIELDS.contains(&key.as_str()) {
                errors.push(format!("mcp.policy 不认识的字段：{key}"));
            }
        }
        let mut policy = Self::default();
        if let Some(origins) = object.get("allowed_origins") {
            match origins.as_array() {
                None => errors.push("allowed_origins 必须是字符串数组".to_string()),
                Some(items) => {
                    let mut normalized = Vec::with_capacity(items.len());
                    for item in items {
                        match item.as_str() {
                            None => {
                                errors.push("allowed_origins 的每一项都必须是字符串".to_string())
                            }
                            Some(raw) => match normalize_origin_entry(raw) {
                                Ok(origin) => normalized.push(origin),
                                Err(message) => errors
                                    .push(format!("allowed_origins 非法条目 {raw}：{message}")),
                            },
                        }
                    }
                    normalized.sort();
                    normalized.dedup();
                    policy.allowed_origins = normalized;
                }
            }
        }
        policy.max_tool_rounds = int_field(
            object,
            &mut errors,
            "max_tool_rounds",
            DEFAULT_MAX_TOOL_ROUNDS as i64,
            1,
            64,
        ) as u32;
        policy.request_timeout_ms = int_field(
            object,
            &mut errors,
            "request_timeout_ms",
            DEFAULT_REQUEST_TIMEOUT_MS as i64,
            100,
            120_000,
        ) as u64;
        policy.max_retries = int_field(
            object,
            &mut errors,
            "max_retries",
            DEFAULT_MAX_RETRIES as i64,
            0,
            10,
        ) as u32;
        policy.failure_threshold = int_field(
            object,
            &mut errors,
            "failure_threshold",
            DEFAULT_FAILURE_THRESHOLD as i64,
            1,
            1000,
        ) as u32;
        policy.open_cooldown_ms = int_field(
            object,
            &mut errors,
            "open_cooldown_ms",
            DEFAULT_OPEN_COOLDOWN_MS as i64,
            0,
            3_600_000,
        ) as u64;
        policy.half_open_successes = int_field(
            object,
            &mut errors,
            "half_open_successes",
            DEFAULT_HALF_OPEN_SUCCESSES as i64,
            1,
            1000,
        ) as u32;
        policy.half_open_permits = int_field(
            object,
            &mut errors,
            "half_open_permits",
            DEFAULT_HALF_OPEN_PERMITS as i64,
            1,
            1000,
        ) as u32;
        if errors.is_empty() {
            Ok(policy)
        } else {
            Err(errors)
        }
    }

    /// 归一化后的规范 JSON（设置落库与指纹共用）。
    pub fn canonical_json(&self) -> String {
        serde_json::json!({
            "allowed_origins": self.allowed_origins,
            "max_tool_rounds": self.max_tool_rounds,
            "request_timeout_ms": self.request_timeout_ms,
            "max_retries": self.max_retries,
            "failure_threshold": self.failure_threshold,
            "open_cooldown_ms": self.open_cooldown_ms,
            "half_open_successes": self.half_open_successes,
            "half_open_permits": self.half_open_permits,
        })
        .to_string()
    }

    pub fn origin_allowed(&self, origin: &str) -> bool {
        self.allowed_origins.iter().any(|item| item == origin)
    }

    pub fn circuit_config(&self) -> CircuitBreakerConfig {
        CircuitBreakerConfig {
            failure_threshold: self.failure_threshold,
            open_cooldown: std::time::Duration::from_millis(self.open_cooldown_ms),
            half_open_successes: self.half_open_successes,
            half_open_permits: self.half_open_permits,
        }
    }
}

fn int_field(
    object: &serde_json::Map<String, Value>,
    errors: &mut Vec<String>,
    field: &str,
    default: i64,
    min: i64,
    max: i64,
) -> i64 {
    let Some(item) = object.get(field) else {
        return default;
    };
    match item.as_i64() {
        Some(value) if (min..=max).contains(&value) => value,
        _ => {
            errors.push(format!("{field} 必须是 {min}–{max} 的整数"));
            default
        }
    }
}

/// 来源条目归一化：只接受 `host` 或 `host:port`；拒绝协议、路径、通配符、用户信息与空白。
pub fn normalize_origin_entry(raw: &str) -> Result<String, String> {
    let raw = raw.trim();
    if raw.is_empty() {
        return Err("不能为空".to_string());
    }
    if raw.contains("://")
        || raw.contains('/')
        || raw.contains('@')
        || raw.contains('*')
        || raw.contains('?')
        || raw.contains('#')
        || raw.chars().any(|c| c.is_whitespace() || c.is_control())
    {
        return Err("只允许 host 或 host:port".to_string());
    }
    let (host, port) = if let Some(rest) = raw.strip_prefix('[') {
        let Some(end) = rest.find(']') else {
            return Err("IPv6 主机缺少右方括号".to_string());
        };
        let inner = &rest[..end];
        let ip: Ipv6Addr = inner.parse().map_err(|_| "IPv6 地址不合法".to_string())?;
        let after = &rest[end + 1..];
        let port = parse_port_suffix(after)?;
        (format!("[{}]", ip), port)
    } else {
        if raw.contains('[') || raw.contains(']') {
            return Err("方括号只能包 IPv6 主机".to_string());
        }
        let colons = raw.matches(':').count();
        let (host_part, port_text) = match colons {
            0 => (raw, None),
            1 => match raw.split_once(':') {
                Some((host, port)) => (host, Some(port)),
                None => return Err("主机或端口格式不合法".to_string()),
            },
            _ => return Err("IPv6 主机要带方括号".to_string()),
        };
        if host_part.is_empty() {
            return Err("主机不能为空".to_string());
        }
        let host = normalize_host(host_part)?;
        let port = match port_text {
            None => None,
            Some(text) => Some(parse_port(text)?),
        };
        (host, port)
    };
    Ok(match port {
        None | Some(443) => host,
        Some(port) => format!("{host}:{port}"),
    })
}

fn parse_port_suffix(suffix: &str) -> Result<Option<u16>, String> {
    if suffix.is_empty() {
        return Ok(None);
    }
    let Some(text) = suffix.strip_prefix(':') else {
        return Err("主机后面只能接 :端口".to_string());
    };
    Ok(Some(parse_port(text)?))
}

fn parse_port(text: &str) -> Result<u16, String> {
    if text.is_empty() || !text.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err("端口必须是 1–65535 的整数".to_string());
    }
    let port: u32 = text.parse().map_err(|_| "端口不合法".to_string())?;
    if !(1..=65535).contains(&port) {
        return Err("端口必须是 1–65535 的整数".to_string());
    }
    Ok(port as u16)
}

fn normalize_host(host: &str) -> Result<String, String> {
    let lowered = host.trim_end_matches('.').to_ascii_lowercase();
    if lowered.is_empty() {
        return Err("主机不能为空".to_string());
    }
    if lowered.parse::<Ipv4Addr>().is_ok() {
        return Ok(lowered);
    }
    if lowered
        .bytes()
        .all(|byte| byte.is_ascii_digit() || byte == b'.')
    {
        return Err("IPv4 地址不合法".to_string());
    }
    if lowered.len() > 253 {
        return Err("域名过长".to_string());
    }
    for label in lowered.split('.') {
        if label.is_empty()
            || label.len() > 63
            || label.starts_with('-')
            || label.ends_with('-')
            || !label
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-')
        {
            return Err("域名不合法".to_string());
        }
    }
    Ok(lowered)
}

/// 一个已解析声明的来源信息（供白名单匹配与地址校验）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UrlOrigin {
    /// 归一化来源（`host` 或 `host:port`）。
    pub origin: String,
    /// 用于连接/解析的主机名（IPv6 不带方括号）。
    pub host: String,
    /// 主机是 IP 字面量时给出该地址；域名时为 None。
    pub literal_ip: Option<IpAddr>,
    pub port: u16,
}

/// 从已通过仅 HTTPS 校验的 URL 计算来源；带 userinfo 的 URL 返回错误。
pub fn url_origin(url: &url::Url) -> Result<UrlOrigin, ()> {
    if url.scheme() != "https" {
        return Err(());
    }
    if !url.username().is_empty() || url.password().is_some() {
        return Err(());
    }
    let port = url.port().unwrap_or(443);
    let (host_render, resolve_host, literal_ip) = match url.host().ok_or(())? {
        url::Host::Domain(domain) => {
            // #352 复审：URL 主机带尾点会让实际请求主机（url 保留尾点）与归一化后的
            // 固定解析键不一致，reqwest 回退系统 DNS 造成 DNS 重绑定绕过；明确拒绝。
            if domain.ends_with('.') {
                return Err(());
            }
            let normalized = normalize_host(domain).map_err(|_| ())?;
            (normalized.clone(), normalized, None)
        }
        url::Host::Ipv4(ip) => (ip.to_string(), ip.to_string(), Some(IpAddr::V4(ip))),
        url::Host::Ipv6(ip) => (format!("[{}]", ip), ip.to_string(), Some(IpAddr::V6(ip))),
    };
    let origin = if port == 443 {
        host_render
    } else {
        format!("{host_render}:{port}")
    };
    Ok(UrlOrigin {
        origin,
        host: resolve_host,
        literal_ip,
        port,
    })
}

/// IP 地址分类：能否作为 MCP 出站目标。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IpClass {
    /// 公网地址：允许。
    Public,
    /// 私有或回环：仅当 IP 字面量被白名单显式列出才允许。
    PrivateOrLoopback,
    /// 链路本地、云元数据、未指定、组播、广播、保留：一律拒绝。
    Forbidden,
}

pub fn classify_ip(ip: IpAddr) -> IpClass {
    match ip {
        IpAddr::V4(v4) => classify_v4(v4),
        IpAddr::V6(v6) => {
            if let Some(mapped) = v6.to_ipv4_mapped() {
                return classify_v4(mapped);
            }
            if v6.is_unspecified() || v6.is_multicast() || v6.is_unicast_link_local() {
                return IpClass::Forbidden;
            }
            if v6.is_loopback() {
                return IpClass::PrivateOrLoopback;
            }
            let first = v6.segments()[0];
            let second = v6.segments()[1];
            // fc00::/7 唯一本地地址
            if first & 0xfe00 == 0xfc00 {
                return IpClass::PrivateOrLoopback;
            }
            // 文档与保留段
            if (first == 0x2001 && second == 0x0db8)
                || (first == 0x0100
                    && second == 0
                    && v6.segments()[2] == 0
                    && v6.segments()[3] == 0)
            {
                return IpClass::Forbidden;
            }
            IpClass::Public
        }
    }
}

fn classify_v4(ip: Ipv4Addr) -> IpClass {
    let octets = ip.octets();
    if ip.is_unspecified() || ip.is_broadcast() || ip.is_multicast() || ip.is_link_local() {
        return IpClass::Forbidden;
    }
    if ip.is_loopback() || ip.is_private() {
        return IpClass::PrivateOrLoopback;
    }
    // 0.0.0.0/8 保留、240.0.0.0/4 保留（含广播）
    if octets[0] == 0 || octets[0] >= 240 {
        return IpClass::Forbidden;
    }
    // 100.64.0.0/10 共享地址、192.0.0.0/24 与文档/基准段
    if octets[0] == 100 && (64..128).contains(&octets[1]) {
        return IpClass::Forbidden;
    }
    if octets[0] == 192 && octets[1] == 0 && (octets[2] == 0 || octets[2] == 2) {
        return IpClass::Forbidden;
    }
    if octets[0] == 198 && (octets[1] == 18 || octets[1] == 19) {
        return IpClass::Forbidden;
    }
    if octets[0] == 198 && octets[1] == 51 && octets[2] == 100 {
        return IpClass::Forbidden;
    }
    if octets[0] == 203 && octets[1] == 0 && octets[2] == 113 {
        return IpClass::Forbidden;
    }
    IpClass::Public
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn normalizes_origin_entries() {
        assert_eq!(
            normalize_origin_entry("MCP.EXAMPLE.TEST.").unwrap(),
            "mcp.example.test"
        );
        assert_eq!(
            normalize_origin_entry("Example.COM:8443").unwrap(),
            "example.com:8443"
        );
        assert_eq!(normalize_origin_entry("[::1]:9443").unwrap(), "[::1]:9443");
        assert_eq!(
            normalize_origin_entry("127.0.0.1:8443").unwrap(),
            "127.0.0.1:8443"
        );
        assert_eq!(
            normalize_origin_entry("mcp.example.test:443").unwrap(),
            "mcp.example.test"
        );
        for bad in [
            "https://mcp.example.test",
            "mcp.example.test/mcp",
            "*.example.test",
            "user@mcp.example.test",
            "",
            "mcp.example.test:",
            "mcp.example.test:70000",
        ] {
            assert!(normalize_origin_entry(bad).is_err(), "应拒绝: {bad}");
        }
    }

    #[test]
    fn validates_policy_ranges_and_unknown_fields() {
        let ok = McpPolicy::parse_json(
            &json!({"allowed_origins": ["MCP.EXAMPLE.TEST."], "max_tool_rounds": 64}).to_string(),
        )
        .expect("合法策略");
        assert_eq!(ok.allowed_origins, vec!["mcp.example.test".to_string()]);
        assert_eq!(ok.max_tool_rounds, 64);
        assert_eq!(ok.request_timeout_ms, DEFAULT_REQUEST_TIMEOUT_MS);
        for bad in [
            json!({"allowed_origins": [], "unknown_field": true}),
            json!({"allowed_origins": "x"}),
            "[]".parse::<Value>().unwrap(),
            json!({"allowed_origins": [], "max_tool_rounds": 0}),
            json!({"allowed_origins": [], "max_tool_rounds": 65}),
            json!({"allowed_origins": [], "max_retries": -1}),
        ] {
            assert!(McpPolicy::from_value(&bad).is_err(), "应拒绝: {bad}");
        }
    }

    #[test]
    fn classifies_addresses() {
        assert_eq!(
            classify_ip("127.0.0.1".parse().unwrap()),
            IpClass::PrivateOrLoopback
        );
        assert_eq!(
            classify_ip("10.1.2.3".parse().unwrap()),
            IpClass::PrivateOrLoopback
        );
        assert_eq!(
            classify_ip("169.254.169.254".parse().unwrap()),
            IpClass::Forbidden
        );
        assert_eq!(
            classify_ip("224.0.0.1".parse().unwrap()),
            IpClass::Forbidden
        );
        assert_eq!(classify_ip("0.0.0.0".parse().unwrap()), IpClass::Forbidden);
        assert_eq!(
            classify_ip("::1".parse().unwrap()),
            IpClass::PrivateOrLoopback
        );
        assert_eq!(classify_ip("fe80::1".parse().unwrap()), IpClass::Forbidden);
        assert_eq!(
            classify_ip("::ffff:127.0.0.1".parse().unwrap()),
            IpClass::PrivateOrLoopback
        );
        assert_eq!(classify_ip("8.8.8.8".parse().unwrap()), IpClass::Public);
    }
}
