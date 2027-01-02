//! #352 MCP 桥接安全连接、凭证与治理配置：黑盒集成测试。
//!
//! 只通过真实网关二进制、`admin apply` / `admin migrate` 子命令与 SQLite 文件观察行为，
//! 不引用 `mcp_bridge` 内部模块。命中 HTTPS 自签假 MCP 的用例在 macOS 上因
//! rustls-native-certs 不读 `SSL_CERT_FILE` 按 #349 先例标注 ignore，由 Linux CI 覆盖；
//! 地址拒绝、超时/连接失败重试、熔断打开、缺失总钥匙、迁移与治理配置校验在 macOS 可跑。
mod common;
mod mcp_governance_support;

use std::collections::BTreeSet;
use std::time::{Duration, Instant};

use common::{chat_client, read_log};
use mcp_governance_support::*;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

fn weather_tool() -> Value {
    json!({
        "name": "weather",
        "description": "查询城市天气",
        "inputSchema": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"]
        }
    })
}

fn search_tool() -> Value {
    json!({
        "name": "search",
        "description": "搜索资料",
        "inputSchema": {
            "type": "object",
            "properties": {"q": {"type": "string"}}
        }
    })
}

fn header_str(headers: &reqwest::header::HeaderMap, name: &str) -> Option<String> {
    headers
        .get(name)
        .and_then(|value| value.to_str().ok())
        .map(str::to_string)
}

fn sha256_prefix(text: &str, len: usize) -> String {
    Sha256::digest(text.as_bytes())[..len / 2]
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

async fn apply_setting(
    registry: &std::path::Path,
    change_id: &str,
    key: &str,
    value: &str,
    plan_only: bool,
) -> CommandOutcome {
    let doc = change_doc(
        change_id,
        vec![json!({"op": "setting.upsert", "key": key, "value": value})],
    );
    apply_doc(registry, None, &doc, plan_only, None).await
}

async fn audit_all_text(registry: &std::path::Path) -> String {
    let rows = table_rows_json(registry, "admin_changes").await;
    rows.iter()
        .map(|row| row.to_string())
        .collect::<Vec<_>>()
        .join("\n")
}

fn initialize_requests(mcp: &FakeMcp) -> Vec<Value> {
    mcp.requests()
        .into_iter()
        .filter(|entry| entry.get("method") == Some(&json!("initialize")))
        .collect()
}

fn last_initialize_auth(mcp: &FakeMcp) -> Option<String> {
    initialize_requests(mcp)
        .last()
        .and_then(|entry| entry.get("headers"))
        .and_then(|headers| headers.get("authorization"))
        .and_then(Value::as_str)
        .map(str::to_string)
}

fn init_count(mcp: &FakeMcp) -> usize {
    initialize_requests(mcp).len()
}

fn find_config_object<'a>(value: &'a Value, keys: &[&str]) -> Option<&'a Value> {
    match value {
        Value::Object(map) => {
            if keys.iter().all(|key| map.contains_key(*key)) {
                return Some(value);
            }
            map.values().find_map(|item| find_config_object(item, keys))
        }
        Value::Array(items) => items.iter().find_map(|item| find_config_object(item, keys)),
        _ => None,
    }
}

// ─── AC-1：允许地址范围与 SSRF 防护 ──────────────────────────────────────────

/// AC-1：`mcp.policy` 走 `setting.upsert`，拒绝未知字段、非法来源条目与越界数值；
/// 合法边界值接受并归一化来源（小写、去尾部点、IPv6 带方括号）；空数组合法（失败关闭）。
#[tokio::test]
async fn ac1_policy_setting_validates_unknown_fields_origins_and_ranges() {
    let stores = migrate_legacy_stores("ac1-policy").await;
    assert_eq!(
        stores.outcome.code, 0,
        "迁移应成功: {} {}",
        stores.outcome.stderr, stores.outcome.report
    );

    let invalid_values = vec![
        json!({"allowed_origins": [], "unknown_field": true}).to_string(),
        json!({"allowed_origins": ["https://mcp.example.test"]}).to_string(),
        json!({"allowed_origins": ["mcp.example.test/mcp"]}).to_string(),
        json!({"allowed_origins": ["*.example.test"]}).to_string(),
        json!({"allowed_origins": ["user@mcp.example.test"]}).to_string(),
        json!({"allowed_origins": "mcp.example.test"}).to_string(),
        "[]".to_string(),
        json!({"allowed_origins": [], "max_tool_rounds": 0}).to_string(),
        json!({"allowed_origins": [], "max_tool_rounds": 65}).to_string(),
        json!({"allowed_origins": [], "request_timeout_ms": 99}).to_string(),
        json!({"allowed_origins": [], "request_timeout_ms": 120_001}).to_string(),
        json!({"allowed_origins": [], "max_retries": -1}).to_string(),
        json!({"allowed_origins": [], "max_retries": 11}).to_string(),
        json!({"allowed_origins": [], "failure_threshold": 0}).to_string(),
        json!({"allowed_origins": [], "failure_threshold": 1001}).to_string(),
        json!({"allowed_origins": [], "open_cooldown_ms": -1}).to_string(),
        json!({"allowed_origins": [], "open_cooldown_ms": 3_600_001}).to_string(),
        json!({"allowed_origins": [], "half_open_successes": 0}).to_string(),
        json!({"allowed_origins": [], "half_open_successes": 1001}).to_string(),
        json!({"allowed_origins": [], "half_open_permits": 0}).to_string(),
        json!({"allowed_origins": [], "half_open_permits": 1001}).to_string(),
    ];
    for (index, value) in invalid_values.iter().enumerate() {
        let outcome = apply_setting(
            &stores.registry,
            &format!("c_bad_policy_{index}"),
            "mcp.policy",
            value,
            true,
        )
        .await;
        assert_eq!(
            outcome.code, 2,
            "非法 mcp.policy 应以校验失败拒绝（case {index}: {value}）: report={} stderr={}",
            outcome.report, outcome.stderr
        );
    }

    let valid = json!({
        "allowed_origins": ["MCP.EXAMPLE.TEST.", "Example.COM:8443", "[::1]:9443", "127.0.0.1:8443"],
        "max_tool_rounds": 64,
        "request_timeout_ms": 100,
        "max_retries": 0,
        "failure_threshold": 1,
        "open_cooldown_ms": 0,
        "half_open_successes": 1,
        "half_open_permits": 1
    })
    .to_string();
    let accepted = apply_setting(
        &stores.registry,
        "c_good_policy_boundary",
        "mcp.policy",
        &valid,
        false,
    )
    .await;
    assert_eq!(
        accepted.code, 0,
        "合法边界值应接受: report={} stderr={}",
        accepted.report, accepted.stderr
    );
    assert_eq!(accepted.report["ok"], json!(true), "{}", accepted.report);
    assert_eq!(
        accepted.report["reload_required"],
        json!(true),
        "mcp.policy 变更应要求重载: {}",
        accepted.report
    );

    let stored = scalar_string(
        &stores.registry,
        "SELECT value FROM settings WHERE key = 'mcp.policy'",
    )
    .await
    .expect("应写入 mcp.policy");
    let stored: Value = serde_json::from_str(&stored).expect("存储值为 JSON");
    let origins: Vec<String> = stored["allowed_origins"]
        .as_array()
        .expect("allowed_origins 是数组")
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect();
    let origin_set: BTreeSet<String> = origins.iter().cloned().collect();
    for expected in [
        "mcp.example.test",
        "example.com:8443",
        "[::1]:9443",
        "127.0.0.1:8443",
    ] {
        assert!(
            origin_set.contains(expected),
            "来源应归一化为 {expected}: {origins:?}"
        );
    }
    assert_eq!(stored["max_tool_rounds"], json!(64), "{stored}");
    assert_eq!(stored["request_timeout_ms"], json!(100), "{stored}");
    assert_eq!(stored["max_retries"], json!(0), "{stored}");
    assert_eq!(stored["failure_threshold"], json!(1), "{stored}");
    assert_eq!(stored["open_cooldown_ms"], json!(0), "{stored}");
    assert_eq!(stored["half_open_successes"], json!(1), "{stored}");
    assert_eq!(stored["half_open_permits"], json!(1), "{stored}");

    let empty_ok = apply_setting(
        &stores.registry,
        "c_good_policy_empty",
        "mcp.policy",
        &policy_value(&[], json!({})),
        false,
    )
    .await;
    assert_eq!(
        empty_ok.code, 0,
        "空 allowed_origins 合法（失败关闭）: report={} stderr={}",
        empty_ok.report, empty_ok.stderr
    );
}

/// AC-1：缺省、空数组或非法 JSON 的 `mcp.policy` 一律失败关闭：任何 MCP 地址都在连接前
/// 返回 400 统一错误信封 `MCP server address is not allowed`，假服务器无连接、不请求上游，
/// 客户端错误与网关日志不含地址或令牌。
#[tokio::test]
async fn ac1_empty_or_missing_policy_rejects_all_mcp_addresses_before_connection() {
    let peer = TcpPeer::dropping().await;
    let upstream = FakeUpstream::start(vec![
        FakeReply::chat_text("普通回答"),
        FakeReply::chat_text("普通回答"),
        FakeReply::chat_text("普通回答"),
    ])
    .await;
    let cases: Vec<(&str, Option<String>)> = vec![
        ("缺省策略", None),
        ("空来源数组", Some(policy_value(&[], json!({})))),
        ("非法 JSON", Some("not-json".to_string())),
    ];
    for (label, policy) in cases {
        let mut options = HarnessOptions::new(upstream.base());
        options.policy = policy;
        let harness = spawn_harness(options, true).await;
        let body = mcp_request(MODEL, SERVER, &peer.url(), Some("SENTINEL-TOKEN-AC1"));
        let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
        let raw = assert_error_envelope(
            status,
            &bytes,
            400,
            "invalid_request_error",
            "MCP server address is not allowed",
        );
        assert_no_sentinels(
            &raw,
            &[&peer.origin(), "SENTINEL-TOKEN-AC1"],
            &format!("{label}: 客户端错误"),
        );
        assert_eq!(peer.connections(), 0, "{label}: 拒绝前不得建立连接");
        assert_eq!(upstream.request_count(), 0, "{label}: 拒绝时不得请求上游");
        let log = read_log(&harness.gw).await;
        assert_no_sentinels(
            &log,
            &[&peer.origin(), "SENTINEL-TOKEN-AC1"],
            &format!("{label}: 网关日志"),
        );
    }
}

/// AC-1：未列入来源、userinfo、未列入的私有/回环 IP 字面量、白名单域名解析到回环、
/// 链路本地/组播/IPv4 映射回环等地址都在任何连接前返回 400 统一错误信封，且无连接、无上游请求。
#[tokio::test]
async fn ac1_unlisted_invalid_and_internal_addresses_rejected_before_connection() {
    let peer = TcpPeer::dropping().await;
    let port = peer.addr.port();
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("普通回答")]).await;
    let localhost_origin = format!("localhost:{port}");
    let policy = policy_value(
        &[
            localhost_origin.as_str(),
            "mcp.example.test",
            "169.254.169.254",
            "[fe80::1]",
            "224.0.0.1",
        ],
        json!({}),
    );
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    let harness = spawn_harness(options, true).await;

    let cases: Vec<(&str, String)> = vec![
        (
            "未列入来源",
            "https://unlisted.example.test/mcp".to_string(),
        ),
        (
            "未列入回环 IP 字面量",
            format!("https://127.0.0.1:{port}/mcp"),
        ),
        (
            "白名单域名解析到回环",
            format!("https://localhost:{port}/mcp"),
        ),
        (
            "链路本地与云元数据",
            "https://169.254.169.254/latest/meta-data".to_string(),
        ),
        ("IPv6 链路本地", "https://[fe80::1]/mcp".to_string()),
        ("组播地址", "https://224.0.0.1/mcp".to_string()),
        (
            "IPv4 映射 IPv6 回环",
            format!("https://[::ffff:127.0.0.1]:{port}/mcp"),
        ),
        (
            "URL 带用户信息",
            "https://user:pass@mcp.example.test/mcp".to_string(),
        ),
    ];
    for (label, url) in cases {
        let body = mcp_request(MODEL, SERVER, &url, Some("SENTINEL-TOKEN-AC1"));
        let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
        let raw = assert_error_envelope(
            status,
            &bytes,
            400,
            "invalid_request_error",
            "MCP server address is not allowed",
        );
        assert_no_sentinels(
            &raw,
            &["SENTINEL-TOKEN-AC1"],
            &format!("{label}: 客户端错误"),
        );
    }

    let invalid_url = mcp_request(MODEL, SERVER, "not-a-url", None);
    let (status, _, bytes) =
        post_messages(&harness.gw, &harness.gw.gateway_token, &invalid_url).await;
    assert_error_envelope(
        status,
        &bytes,
        400,
        "invalid_request_error",
        "MCP server URL must use https",
    );

    assert_eq!(peer.connections(), 0, "被拒地址不得建立连接");
    assert_eq!(upstream.request_count(), 0, "被拒地址不得请求上游");
    let log = read_log(&harness.gw).await;
    assert_no_sentinels(
        &log,
        &[
            &peer.origin(),
            "SENTINEL-TOKEN-AC1",
            "unlisted.example.test",
        ],
        "网关日志",
    );
}

/// AC-1：明文 HTTP 仍由 #349 的最小安全约束拒绝，不进入白名单判断也不连接。
#[tokio::test]
async fn ac1_plaintext_http_still_rejected_by_minimal_constraint() {
    let peer = TcpPeer::dropping().await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("普通回答")]).await;
    let policy = policy_value(&[peer.origin().as_str()], json!({}));
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    let harness = spawn_harness(options, true).await;
    let url = format!("http://127.0.0.1:{}/mcp", peer.addr.port());
    let body = mcp_request(MODEL, SERVER, &url, None);
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_error_envelope(
        status,
        &bytes,
        400,
        "invalid_request_error",
        "MCP server URL must use https",
    );
    assert_eq!(peer.connections(), 0, "明文 HTTP 不得连接");
    assert_eq!(upstream.request_count(), 0);
}

/// AC-1：`mcp.policy` 改动在应用后进入待重载类别 `mcp`，重载后状态恢复同步。
#[tokio::test]
async fn ac1_mcp_policy_change_exposes_mcp_category_until_reload() {
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("普通回答")]).await;
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy_value(&[], json!({})));
    let harness = spawn_harness(options, true).await;

    let value = policy_value(&["mcp.example.test"], json!({}));
    let outcome = apply_setting(
        &harness.registry,
        "c_policy_pending",
        "mcp.policy",
        &value,
        false,
    )
    .await;
    assert_eq!(
        outcome.code, 0,
        "mcp.policy 写入应成功: report={} stderr={}",
        outcome.report, outcome.stderr
    );

    let (status, snapshot) =
        get_admin_json(&harness.gw, &harness.admin_token, "/admin/snapshot").await;
    assert_eq!(status, 200, "{snapshot}");
    let categories: Vec<String> = snapshot["changed_categories"]
        .as_array()
        .unwrap_or_else(|| panic!("缺少 changed_categories: {snapshot}"))
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect();
    assert!(
        categories.iter().any(|item| item == "mcp"),
        "改 mcp.policy 后待重载类别应含 mcp: {snapshot}"
    );
    assert_eq!(snapshot["in_sync"], json!(false), "{snapshot}");

    let (status, _) = reload_gateway(&harness.gw, &harness.admin_token).await;
    assert_eq!(status, 200, "重载应成功");
    let (_, snapshot) = get_admin_json(&harness.gw, &harness.admin_token, "/admin/snapshot").await;
    assert_eq!(snapshot["in_sync"], json!(true), "重载后应同步: {snapshot}");
    let categories = snapshot["changed_categories"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    assert!(
        !categories.iter().any(|item| item == "mcp"),
        "重载后不应再报 mcp 待重载: {snapshot}"
    );
}

/// AC-1：显式把 `127.0.0.1:<端口>` 列入 `allowed_origins` 后允许连接并完成工具发现与回答。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac1_explicit_loopback_literal_connects_and_discovers_tools() {
    let mcp = FakeMcp::start(json!({"tools": [weather_tool()]})).await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("桥接完成")]).await;
    let policy = policy_value(&[mcp.origin().as_str()], json!({"max_retries": 0}));
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    let harness = spawn_harness(options, true).await;

    let body = mcp_request(MODEL, SERVER, &mcp.url(), None);
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(
        status,
        200,
        "允许来源应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "桥接完成");
    assert!(
        wait_for_condition(Duration::from_secs(2), || {
            mcp.methods().iter().any(|method| method == "initialize")
        })
        .await
    );
    let methods = mcp.methods();
    assert!(
        methods.iter().any(|method| method == "initialize"),
        "{methods:?}"
    );
    assert!(
        methods.iter().any(|method| method == "tools/list"),
        "{methods:?}"
    );
    assert!(mcp.connections() >= 1, "应建立 HTTPS 连接");
    assert_eq!(upstream.request_count(), 1, "应请求上游一次");
    let sent = upstream.requests()[0].body_json();
    let sent_text = sent.to_string();
    assert!(
        sent_text.contains("mcp__srv__weather"),
        "上游应收到映射后的 MCP 工具: {sent_text}"
    );
    assert!(
        !sent_text.contains("mcp_servers"),
        "上游不得收到 mcp_servers: {sent_text}"
    );
}

/// AC-1：同一地址在策略修改并重载后按新范围放行；未重载前仍按旧范围拒绝。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac1_policy_change_takes_effect_after_reload_for_same_address() {
    let mcp = FakeMcp::start(json!({"tools": [weather_tool()]})).await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("重载后成功")]).await;
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy_value(&[], json!({})));
    let harness = spawn_harness(options, true).await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), None);

    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_error_envelope(
        status,
        &bytes,
        400,
        "invalid_request_error",
        "MCP server address is not allowed",
    );
    assert_eq!(mcp.connections(), 0, "旧范围拒绝不得连接");

    let policy = policy_value(&[mcp.origin().as_str()], json!({"max_retries": 0}));
    let outcome = apply_setting(
        &harness.registry,
        "c_policy_allow",
        "mcp.policy",
        &policy,
        false,
    )
    .await;
    assert_eq!(
        outcome.code, 0,
        "report={} stderr={}",
        outcome.report, outcome.stderr
    );
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_error_envelope(
        status,
        &bytes,
        400,
        "invalid_request_error",
        "MCP server address is not allowed",
    );
    assert_eq!(mcp.connections(), 0, "未重载前仍按旧策略拒绝");

    let (status, _) = reload_gateway(&harness.gw, &harness.admin_token).await;
    assert_eq!(status, 200, "重载应成功");
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(
        status,
        200,
        "重载后应按新范围放行: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "重载后成功");
    assert!(mcp.connections() >= 1, "重载后应连接同一地址");
    assert_eq!(upstream.request_count(), 1);
}

/// AC-1（QA 补充①）：带 `HTTP(S)_PROXY` 环境时 MCP 出站仍直连已校验解析地址，
/// 不被环境代理绕过；被拒地址同样不触达代理。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac1_env_proxy_cannot_bypass_allowed_origin_or_validation() {
    let mcp = FakeMcp::start(json!({
        "tools": [weather_tool()],
        "initialize_status": 500
    }))
    .await;
    let proxy = TcpPeer::proxy_recorder().await;
    let upstream = FakeUpstream::start(vec![]).await;
    let policy = policy_value(
        &[mcp.origin().as_str()],
        json!({"max_retries": 0, "request_timeout_ms": 5000}),
    );
    let proxy_url = format!("http://127.0.0.1:{}", proxy.addr.port());
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    options.extra_env = vec![
        ("HTTPS_PROXY".into(), proxy_url.clone()),
        ("https_proxy".into(), proxy_url.clone()),
        ("HTTP_PROXY".into(), proxy_url.clone()),
        ("http_proxy".into(), proxy_url.clone()),
        ("ALL_PROXY".into(), proxy_url.clone()),
        ("all_proxy".into(), proxy_url),
        ("NO_PROXY".into(), String::new()),
        ("no_proxy".into(), String::new()),
    ];
    let harness = spawn_harness(options, true).await;

    let body = mcp_request(MODEL, SERVER, &mcp.url(), None);
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_error_envelope(
        status,
        &bytes,
        502,
        "api_error",
        "MCP tool discovery failed",
    );
    assert!(mcp.connections() >= 1, "应直连已校验的 MCP 地址");
    assert!(
        mcp.methods().iter().any(|method| method == "initialize"),
        "假 MCP 应收到 initialize: {:?}",
        mcp.methods()
    );
    assert_eq!(proxy.connections(), 0, "MCP 出站不得走环境代理");

    let rejected = mcp_request(MODEL, SERVER, "https://unlisted.example.test/mcp", None);
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &rejected).await;
    assert_error_envelope(
        status,
        &bytes,
        400,
        "invalid_request_error",
        "MCP server address is not allowed",
    );
    assert_eq!(proxy.connections(), 0, "被拒地址不得触达代理");
}

// ─── AC-2：授权令牌凭证保护 ──────────────────────────────────────────────────

/// AC-2：登记库迁移到版本 13，新增 `mcp_credentials` 表（origin 主键 + 密文/指纹/掩码/更新时间）。
#[tokio::test]
async fn ac2_registry_migration_adds_mcp_credentials_table_at_version_13() {
    let stores = migrate_legacy_stores("ac2-migrate").await;
    assert_eq!(
        stores.outcome.code, 0,
        "迁移应成功: {} {}",
        stores.outcome.stderr, stores.outcome.report
    );
    assert_eq!(
        store_version(&stores.outcome.report, "registry"),
        Some(13),
        "登记库迁移应到版本 13（接 #349 版本 12）: {}",
        stores.outcome.report
    );
    assert!(
        table_exists(&stores.registry, "mcp_credentials").await,
        "应创建 mcp_credentials 表"
    );
    let columns = column_names(&stores.registry, "mcp_credentials").await;
    for expected in ["origin", "ciphertext", "fingerprint", "hint", "updated_at"] {
        assert!(
            columns.iter().any(|column| column == expected),
            "mcp_credentials 缺列 {expected}: {columns:?}"
        );
    }
}

/// AC-2：`mcp_credential.set` 计划不落库不回显明文；应用后只存密文、指纹与掩码，
/// 审计与报告无明文或密文；`remove` 删除行；非法来源/空/超长/控制字符/换行被拒绝。
#[tokio::test]
async fn ac2_credential_set_encrypts_masks_audits_and_removes_without_leaking() {
    let stores = migrate_legacy_stores("ac2-credential").await;
    assert_eq!(
        stores.outcome.code, 0,
        "迁移应成功: {} {}",
        stores.outcome.stderr, stores.outcome.report
    );
    let secret = "SENTINEL-MCP-CREDENTIAL-352-abcdef";
    let set_doc = change_doc(
        "c_cred_set",
        vec![json!({
            "op": "mcp_credential.set",
            "origin": "MCP.EXAMPLE.TEST.",
            "secret": secret
        })],
    );

    let plan = apply_doc(&stores.registry, None, &set_doc, true, Some(KEK_FOR_TEST)).await;
    assert_eq!(
        plan.code, 0,
        "凭证设置计划应成功: report={} stderr={}",
        plan.report, plan.stderr
    );
    assert_eq!(plan.report["ok"], json!(true), "{}", plan.report);
    assert_no_sentinels(&plan.report.to_string(), &[secret], "计划输出");
    assert!(
        table_rows_json(&stores.registry, "mcp_credentials")
            .await
            .is_empty(),
        "计划阶段不得落库"
    );

    let applied = apply_doc(&stores.registry, None, &set_doc, false, Some(KEK_FOR_TEST)).await;
    assert_eq!(
        applied.code, 0,
        "凭证设置应用应成功: report={} stderr={}",
        applied.report, applied.stderr
    );
    assert_eq!(applied.report["ok"], json!(true), "{}", applied.report);
    assert_no_sentinels(&applied.report.to_string(), &[secret], "应用输出");

    let rows = table_rows_json(&stores.registry, "mcp_credentials").await;
    assert_eq!(rows.len(), 1, "应有一行凭证: {rows:?}");
    let row = &rows[0];
    assert_eq!(
        row["origin"],
        json!("mcp.example.test"),
        "origin 应归一化: {row}"
    );
    let ciphertext = row["ciphertext"].as_str().expect("ciphertext 是字符串");
    assert!(!ciphertext.is_empty(), "密文非空");
    assert!(!ciphertext.contains(secret), "密文不得含明文");
    assert_ne!(ciphertext, secret, "不得明文落库");
    let expected_fp = sha256_prefix(secret, 12);
    assert_eq!(
        row["fingerprint"],
        json!(expected_fp),
        "指纹应是明文 SHA-256 前 12 位: {row}"
    );
    let hint = row["hint"].as_str().expect("hint 是字符串");
    assert!(!hint.contains("CREDENTIAL"), "掩码不得泄露中段: {hint}");
    assert!(
        hint.starts_with("SENT") && hint.ends_with("cdef"),
        "掩码格式: {hint}"
    );
    assert!(
        row["updated_at"]
            .as_str()
            .is_some_and(|value| !value.is_empty()),
        "updated_at 应非空: {row}"
    );

    let audit_text = audit_all_text(&stores.registry).await;
    assert_no_sentinels(
        &audit_text,
        &[secret, ciphertext],
        "配置审计（admin_changes）",
    );
    assert!(
        audit_text.contains(&expected_fp) || audit_text.contains(hint),
        "审计应记录指纹或掩码，而不是明文: {audit_text}"
    );
    assert!(
        audit_text.contains("mcp_credential.set"),
        "审计应记录操作: {audit_text}"
    );

    let remove_doc = change_doc(
        "c_cred_remove",
        vec![json!({"op": "mcp_credential.remove", "origin": "mcp.example.test"})],
    );
    let removed = apply_doc(
        &stores.registry,
        None,
        &remove_doc,
        false,
        Some(KEK_FOR_TEST),
    )
    .await;
    assert_eq!(
        removed.code, 0,
        "删除凭证应成功: report={} stderr={}",
        removed.report, removed.stderr
    );
    assert!(
        table_rows_json(&stores.registry, "mcp_credentials")
            .await
            .is_empty(),
        "remove 应删行"
    );
    let audit_text = audit_all_text(&stores.registry).await;
    assert_no_sentinels(&audit_text, &[secret, ciphertext], "删除后的审计");
    assert!(
        audit_text.contains("mcp_credential.remove"),
        "审计应记录删除: {audit_text}"
    );

    let invalid_docs = vec![
        (
            "空密钥",
            json!({"op": "mcp_credential.set", "origin": "mcp.example.test", "secret": ""}),
        ),
        (
            "超长密钥",
            json!({"op": "mcp_credential.set", "origin": "mcp.example.test", "secret": "a".repeat(4097)}),
        ),
        (
            "换行注入",
            json!({"op": "mcp_credential.set", "origin": "mcp.example.test", "secret": "abc\ndef"}),
        ),
        (
            "回车注入",
            json!({"op": "mcp_credential.set", "origin": "mcp.example.test", "secret": "abc\rdef"}),
        ),
        (
            "控制字符",
            json!({"op": "mcp_credential.set", "origin": "mcp.example.test", "secret": "abc\u{0001}def"}),
        ),
        (
            "非法来源",
            json!({"op": "mcp_credential.set", "origin": "https://mcp.example.test", "secret": "valid-secret"}),
        ),
        (
            "删除缺来源",
            json!({"op": "mcp_credential.remove", "origin": ""}),
        ),
    ];
    for (index, (label, op)) in invalid_docs.into_iter().enumerate() {
        let doc = change_doc(&format!("c_cred_bad_{index}"), vec![op]);
        let outcome = apply_doc(&stores.registry, None, &doc, true, Some(KEK_FOR_TEST)).await;
        assert_eq!(
            outcome.code, 2,
            "{label} 应被拒绝: report={} stderr={}",
            outcome.report, outcome.stderr
        );
    }
}

/// AC-2：老库缺少 `mcp_credentials` 表时写操作拒绝，并提示先运行 `admin migrate --registry`。
#[tokio::test]
async fn ac2_credential_write_requires_migrated_table() {
    let dir = TempDir::new("ac2-notable");
    let registry = dir.path.join("registry.db");
    exec_sql(
        &registry,
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);
         CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL);
         CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);",
    )
    .await;
    let doc = change_doc(
        "c_cred_notable",
        vec![
            json!({"op": "mcp_credential.set", "origin": "mcp.example.test", "secret": "valid-secret-value"}),
        ],
    );
    let outcome = apply_doc(&registry, None, &doc, false, Some(KEK_FOR_TEST)).await;
    assert_eq!(
        outcome.code, 2,
        "缺表应拒绝: report={} stderr={}",
        outcome.report, outcome.stderr
    );
    let text = format!("{} {}", outcome.report, outcome.stderr);
    assert!(
        text.contains("admin migrate --registry"),
        "应提示先执行 admin migrate --registry: {text}"
    );
}

/// AC-2（QA 补充②）：有保存凭证但总钥匙缺失或解不开时只让需要使用该凭证的请求失败关闭：
/// 返回 502 `MCP server credential unavailable` 且不建连、不退回匿名；健康检查、快照与普通请求正常。
#[tokio::test]
async fn ac2_missing_or_wrong_kek_fails_closed_only_for_requests_needing_saved_credential() {
    let peer = TcpPeer::dropping().await;
    let saved_secret = "SENTINEL-SAVED-TOKEN-KEK-352";
    let policy = policy_value(&[peer.origin().as_str()], json!({"max_retries": 0}));
    let cases: Vec<(&str, Option<String>)> = vec![
        ("总钥匙缺失", None),
        ("总钥匙解不开密文", Some("cd".repeat(32))),
    ];
    for (index, (label, gateway_kek)) in cases.into_iter().enumerate() {
        let stores = migrate_legacy_stores(&format!("ac2-kek-{index}")).await;
        assert_eq!(
            stores.outcome.code, 0,
            "{label}: 迁移应成功: {} {}",
            stores.outcome.stderr, stores.outcome.report
        );
        let set_doc = change_doc(
            &format!("c_kek_set_{index}"),
            vec![json!({
                "op": "mcp_credential.set",
                "origin": peer.origin(),
                "secret": saved_secret
            })],
        );
        let set = apply_doc(&stores.registry, None, &set_doc, false, Some(KEK_FOR_TEST)).await;
        assert_eq!(
            set.code, 0,
            "{label}: 设置凭证应成功: report={} stderr={}",
            set.report, set.stderr
        );
        let upstream = FakeUpstream::start(vec![FakeReply::chat_text("普通回答")]).await;
        let mut options = HarnessOptions::new(upstream.base());
        options.policy = Some(policy.clone());
        options.kek = gateway_kek;
        let harness = spawn_harness_from(stores, options, true).await;

        let body = mcp_request(MODEL, SERVER, &peer.url(), None);
        let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
        let raw = assert_error_envelope(
            status,
            &bytes,
            502,
            "api_error",
            "MCP server credential unavailable",
        );
        assert_no_sentinels(
            &raw,
            &[saved_secret, &peer.origin()],
            &format!("{label}: 错误响应"),
        );
        assert_eq!(
            peer.connections(),
            0,
            "{label}: 凭证不可用不得建连或退回匿名"
        );
        assert_eq!(
            upstream.request_count(),
            0,
            "{label}: 凭证不可用请求不得请求上游"
        );

        let health = chat_client()
            .get(format!("{}/healthz", harness.gw.base))
            .send()
            .await
            .expect("健康检查");
        assert_eq!(health.status().as_u16(), 200, "{label}: 网关应正常存活");
        let (snapshot_status, snapshot) =
            get_admin_json(&harness.gw, &harness.admin_token, "/admin/snapshot").await;
        assert_eq!(snapshot_status, 200, "{label}: 快照应可读: {snapshot}");
        let plain = json!({"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]});
        let (status, _, bytes) =
            post_messages(&harness.gw, &harness.gw.gateway_token, &plain).await;
        assert_eq!(
            status,
            200,
            "{label}: 普通请求应正常: {}",
            String::from_utf8_lossy(&bytes)
        );
        assert_eq!(response_text(&json_of(&bytes)), "普通回答");
        assert_eq!(upstream.request_count(), 1, "{label}: 只有普通请求到达上游");
    }
}

/// AC-2：保存凭证与请求级令牌各自只发往对应来源；请求令牌优先于保存凭证；
/// 多服务器互不串令牌；删除凭证并重载后不再发送。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac2_saved_and_request_tokens_are_scoped_and_removed_after_reload() {
    let mcp_a = FakeMcp::start(json!({"tools": [weather_tool()], "session_id": "sess-a"})).await;
    let mcp_b = FakeMcp::start(json!({"tools": [search_tool()], "session_id": "sess-b"})).await;
    let upstream = FakeUpstream::start(vec![
        FakeReply::chat_text("A 完成"),
        FakeReply::chat_text("B 完成"),
        FakeReply::chat_text("覆盖完成"),
        FakeReply::chat_text("多服务完成"),
        FakeReply::chat_text("移除后完成"),
    ])
    .await;
    let saved_a = "SENTINEL-SAVED-A-352";
    let saved_b = "SENTINEL-SAVED-B-352";
    let policy = policy_value(
        &[&mcp_a.origin(), &mcp_b.origin()],
        json!({"max_retries": 0}),
    );
    let stores = migrate_legacy_stores("ac2-token").await;
    assert_eq!(
        stores.outcome.code, 0,
        "迁移应成功: {} {}",
        stores.outcome.stderr, stores.outcome.report
    );
    for (change_id, origin, secret) in [
        ("c_set_a", mcp_a.origin(), saved_a),
        ("c_set_b", mcp_b.origin(), saved_b),
    ] {
        let doc = change_doc(
            change_id,
            vec![json!({"op": "mcp_credential.set", "origin": origin, "secret": secret})],
        );
        let outcome = apply_doc(&stores.registry, None, &doc, false, Some(KEK_FOR_TEST)).await;
        assert_eq!(
            outcome.code, 0,
            "设置凭证应成功: report={} stderr={}",
            outcome.report, outcome.stderr
        );
    }
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    options.kek = Some(KEK_FOR_TEST.to_string());
    let harness = spawn_harness_from(stores, options, true).await;

    // 1) 未带请求令牌：使用 A 的保存凭证。
    let body = mcp_request(MODEL, SERVER, &mcp_a.url(), None);
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    assert_eq!(response_text(&json_of(&bytes)), "A 完成");
    assert_eq!(
        last_initialize_auth(&mcp_a),
        Some(format!("Bearer {saved_a}")),
        "A 应收到自己的保存凭证"
    );

    // 2) B 带请求令牌：优先请求令牌，不发保存凭证。
    let body = mcp_request(MODEL, SERVER, &mcp_b.url(), Some("SENTINEL-REQ-B"));
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    assert_eq!(response_text(&json_of(&bytes)), "B 完成");
    assert_eq!(
        last_initialize_auth(&mcp_b),
        Some("Bearer SENTINEL-REQ-B".to_string()),
        "请求级令牌应优先于保存凭证"
    );

    // 3) A 带请求令牌：覆盖保存凭证。
    let body = mcp_request(MODEL, SERVER, &mcp_a.url(), Some("SENTINEL-REQ-A"));
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    assert_eq!(response_text(&json_of(&bytes)), "覆盖完成");
    assert_eq!(
        last_initialize_auth(&mcp_a),
        Some("Bearer SENTINEL-REQ-A".to_string()),
        "请求级令牌应覆盖保存凭证"
    );

    // 4) 多服务器：各自令牌不串。
    let mut body = mcp_request(MODEL, "a", &mcp_a.url(), Some("SENTINEL-MULTI-A"));
    body["mcp_servers"]
        .as_array_mut()
        .expect("数组")
        .push(json!({
            "type": "url",
            "name": "b",
            "url": mcp_b.url(),
            "authorization_token": "SENTINEL-MULTI-B"
        }));
    body["tools"] = json!([
        {"type": "mcp_toolset", "mcp_server_name": "a"},
        {"type": "mcp_toolset", "mcp_server_name": "b"}
    ]);
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    assert_eq!(response_text(&json_of(&bytes)), "多服务完成");
    assert_eq!(
        last_initialize_auth(&mcp_a),
        Some("Bearer SENTINEL-MULTI-A".to_string())
    );
    assert_eq!(
        last_initialize_auth(&mcp_b),
        Some("Bearer SENTINEL-MULTI-B".to_string())
    );
    let a_log = mcp_a
        .entries()
        .iter()
        .map(Value::to_string)
        .collect::<Vec<_>>()
        .join("\n");
    let b_log = mcp_b
        .entries()
        .iter()
        .map(Value::to_string)
        .collect::<Vec<_>>()
        .join("\n");
    assert_no_sentinels(
        &a_log,
        &[saved_b, "SENTINEL-REQ-B", "SENTINEL-MULTI-B"],
        "A 服务器日志",
    );
    assert_no_sentinels(
        &b_log,
        &[saved_a, "SENTINEL-REQ-A", "SENTINEL-MULTI-A"],
        "B 服务器日志",
    );

    // 5) 删除 A 的保存凭证并重载：不再发送该令牌。
    let remove_doc = change_doc(
        "c_remove_a",
        vec![json!({"op": "mcp_credential.remove", "origin": mcp_a.origin()})],
    );
    let removed = apply_doc(
        &harness.registry,
        None,
        &remove_doc,
        false,
        Some(KEK_FOR_TEST),
    )
    .await;
    assert_eq!(
        removed.code, 0,
        "删除应成功: report={} stderr={}",
        removed.report, removed.stderr
    );
    let (status, _) = reload_gateway(&harness.gw, &harness.admin_token).await;
    assert_eq!(status, 200, "重载应成功");
    let body = mcp_request(MODEL, SERVER, &mcp_a.url(), None);
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    assert_eq!(response_text(&json_of(&bytes)), "移除后完成");
    assert_eq!(
        last_initialize_auth(&mcp_a),
        None,
        "删除凭证并重载后不得再发送 Authorization"
    );
}

/// AC-2：令牌明文不进入客户端响应、OpenAI Chat 上游请求、网关日志、用量库与配置审计。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac2_tokens_never_leak_to_upstream_client_logs_usage_or_audit() {
    let mcp = FakeMcp::start(json!({"tools": [weather_tool()]})).await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("完成")]).await;
    let token = "SENTINEL-REQUEST-TOKEN-LEAK-352";
    let policy = policy_value(&[mcp.origin().as_str()], json!({"max_retries": 0}));
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    options.virtual_key = Some("vk-352-token-leak".to_string());
    options.usage_sqlite = true;
    let harness = spawn_harness(options, true).await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), Some(token));
    let (status, _, bytes) = post_messages(
        &harness.gw,
        harness.virtual_key.as_deref().expect("virtual key"),
        &body,
    )
    .await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    assert_eq!(
        last_initialize_auth(&mcp),
        Some(format!("Bearer {token}")),
        "令牌应只发往对应 MCP 来源"
    );
    assert_eq!(upstream.request_count(), 1, "应请求上游一次");
    assert_no_sentinels(&String::from_utf8_lossy(&bytes), &[token], "客户端响应");
    assert_no_sentinels(
        &upstream.requests()[0].raw_text(),
        &[token],
        "OpenAI Chat 上游请求",
    );
    let log = read_log(&harness.gw).await;
    assert_no_sentinels(&log, &[token], "网关日志");
    let _ = wait_usage_events(&harness.usage, 1).await;
    let usage_dump = format!(
        "{}{}",
        Value::Array(table_rows_json(&harness.usage, "usage_events").await),
        Value::Array(table_rows_json(&harness.usage, "mcp_tool_calls").await)
    );
    assert_no_sentinels(&usage_dump, &[token], "用量库");
    let audit = audit_all_text(&harness.registry).await;
    assert_no_sentinels(&audit, &[token], "配置审计");
}

/// AC-2：缺失或错误令牌返回 401 `MCP server authorization failed`，文案不含令牌，且 401 不重试。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac2_missing_or_wrong_token_returns_401_without_token_and_no_retry() {
    let mcp = FakeMcp::start(json!({
        "tools": [weather_tool()],
        "auth_status": 401
    }))
    .await;
    let upstream = FakeUpstream::start(vec![]).await;
    let wrong_token = "SENTINEL-WRONG-TOKEN-352";
    let policy = policy_value(&[mcp.origin().as_str()], json!({"max_retries": 2}));
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    let harness = spawn_harness(options, true).await;
    for token in [None, Some(wrong_token)] {
        let body = mcp_request(MODEL, SERVER, &mcp.url(), token);
        let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
        let raw = assert_error_envelope(
            status,
            &bytes,
            401,
            "authentication_error",
            "MCP server authorization failed",
        );
        assert_no_sentinels(&raw, &[wrong_token], "错误响应");
    }
    assert_eq!(
        init_count(&mcp),
        2,
        "401 不得重试：两次请求各一次 initialize"
    );
    assert_eq!(upstream.request_count(), 0);
    let log = read_log(&harness.gw).await;
    assert_no_sentinels(&log, &[wrong_token], "网关日志");
}

// ─── AC-3：工具循环轮数上限 ──────────────────────────────────────────────────

/// AC-3：`max_tool_rounds=2` 时最多两轮上游请求与 MCP 工具执行，随后在第 3 轮上游请求前
/// 返回 502 `MCP tool call round limit exceeded`，不再请求上游/MCP；用量轮数与调用数不超过配置。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac3_max_tool_rounds_stops_loop_returns_502_and_records_usage() {
    let mcp = FakeMcp::start(json!({"tools": [weather_tool()]})).await;
    let calls = [
        ("call_1", "mcp__srv__weather", r#"{"city":"北京"}"#),
        ("call_2", "mcp__srv__weather", r#"{"city":"上海"}"#),
    ];
    let upstream = FakeUpstream::start(vec![
        FakeReply::chat_tool_calls(&[calls[0]]),
        FakeReply::chat_tool_calls(&[calls[1]]),
        FakeReply::chat_text("不应到达"),
    ])
    .await;
    let policy = policy_value(
        &[mcp.origin().as_str()],
        json!({"max_tool_rounds": 2, "max_retries": 0}),
    );
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    options.virtual_key = Some("vk-ac3-rounds".to_string());
    options.usage_sqlite = true;
    let harness = spawn_harness(options, true).await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), None);
    let (status, headers, bytes) = post_messages(
        &harness.gw,
        harness.virtual_key.as_deref().expect("virtual key"),
        &body,
    )
    .await;
    assert_error_envelope(
        status,
        &bytes,
        502,
        "api_error",
        "MCP tool call round limit exceeded",
    );
    let request_id = header_str(&headers, "x-request-id").expect("x-request-id");
    assert_eq!(upstream.request_count(), 2, "最多 2 轮上游请求");
    assert_eq!(mcp.tool_calls().len(), 2, "最多 2 轮 MCP 工具执行");
    tokio::time::sleep(Duration::from_millis(300)).await;
    assert_eq!(upstream.request_count(), 2, "达到上限后不得再请求上游");
    assert_eq!(mcp.tool_calls().len(), 2, "达到上限后不得再调用 MCP");
    assert!(
        wait_usage_request_row(&harness.usage, &request_id).await,
        "轮数超限请求应有用量记录"
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT status_code FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(502)
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT mcp_rounds FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(2),
        "mcp_rounds 应为实际进行的 2 轮"
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT mcp_tool_calls FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(2),
        "mcp_tool_calls 应为 2 次且不超过配置"
    );
}

/// AC-3：流式达到轮数上限时以单帧 `event: error` 结束，不发 `message_stop`。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac3_round_limit_stream_ends_with_single_error_frame_no_message_stop() {
    let mcp = FakeMcp::start(json!({"tools": [weather_tool()]})).await;
    let call = ("call_1", "mcp__srv__weather", r#"{"city":"北京"}"#);
    let upstream = FakeUpstream::start(vec![
        FakeReply::sse(sse_chat_tool_calls(&[call])),
        FakeReply::sse(sse_chat_tool_calls(&[call])),
        FakeReply::sse(sse_chat_tool_calls(&[call])),
    ])
    .await;
    let policy = policy_value(
        &[mcp.origin().as_str()],
        json!({"max_tool_rounds": 2, "max_retries": 0}),
    );
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    let harness = spawn_harness(options, true).await;
    let mut body = mcp_request(MODEL, SERVER, &mcp.url(), None);
    body["stream"] = json!(true);
    let (status, headers, bytes) =
        post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    let content_type = headers
        .get("content-type")
        .and_then(|value| value.to_str().ok())
        .unwrap_or_default()
        .to_string();
    assert!(
        content_type.starts_with("text/event-stream"),
        "流式错误应以 SSE 返回: status={status} content-type={content_type} body={}",
        String::from_utf8_lossy(&bytes)
    );
    let raw = String::from_utf8_lossy(&bytes).to_string();
    let events = parse_anthropic_sse(&raw);
    let errors: Vec<&SseEvent> = events
        .iter()
        .filter(|event| event.event == "error")
        .collect();
    assert_eq!(errors.len(), 1, "只允许一帧 event: error: {raw}");
    assert_eq!(errors[0].data["type"], "error", "{raw}");
    assert_eq!(errors[0].data["error"]["type"], "api_error", "{raw}");
    assert_eq!(
        errors[0].data["error"]["message"], "MCP tool call round limit exceeded",
        "{raw}"
    );
    assert!(
        !events.iter().any(|event| event.event == "message_stop"),
        "轮数超限后不得补 message_stop: {raw}"
    );
    assert_eq!(upstream.request_count(), 2, "流式同样最多 2 轮上游请求");
    assert_eq!(mcp.tool_calls().len(), 2, "流式同样最多 2 轮 MCP 执行");
}

/// AC-3：正常给出最终回答不触发轮数上限。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac3_normal_final_answer_within_limit_succeeds() {
    let mcp = FakeMcp::start(json!({"tools": [weather_tool()]})).await;
    let upstream = FakeUpstream::start(vec![
        FakeReply::chat_tool_calls(&[("call_1", "mcp__srv__weather", r#"{"city":"北京"}"#)]),
        FakeReply::chat_text("完成"),
    ])
    .await;
    let policy = policy_value(
        &[mcp.origin().as_str()],
        json!({"max_tool_rounds": 2, "max_retries": 0}),
    );
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    let harness = spawn_harness(options, true).await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), None);
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    assert_eq!(response_text(&json_of(&bytes)), "完成");
    assert_eq!(upstream.request_count(), 2);
    assert_eq!(mcp.tool_calls().len(), 1);
}

/// AC-3：普通非 MCP 工具请求不进入桥接循环，不受 `max_tool_rounds` 限制（历史守卫）。
#[tokio::test]
async fn ac3_ordinary_non_mcp_tool_request_not_limited() {
    let upstream = FakeUpstream::start(vec![FakeReply::chat_tool_calls(&[(
        "call_x",
        "local_calc",
        r#"{"expr":"1+1"}"#,
    )])])
    .await;
    let policy = policy_value(&[], json!({"max_tool_rounds": 1}));
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    let harness = spawn_harness(options, true).await;
    let body = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "算一下"}],
        "tools": [{
            "name": "local_calc",
            "description": "本地计算",
            "input_schema": {
                "type": "object",
                "properties": {"expr": {"type": "string"}}
            }
        }]
    });
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    let response = json_of(&bytes);
    assert_eq!(response["stop_reason"], "tool_use", "{response}");
    let has_tool_use = response["content"]
        .as_array()
        .map(|blocks| blocks.iter().any(|block| block["type"] == "tool_use"))
        .unwrap_or(false);
    assert!(has_tool_use, "普通工具调用应原样返回客户端: {response}");
    assert_eq!(upstream.request_count(), 1, "普通工具续轮不在网关循环内");
}

// ─── AC-4：超时、有限重试与熔断 ──────────────────────────────────────────────

/// AC-4：挂起的 MCP 请求在 `request_timeout_ms` 内结束，返回 504 `MCP server request timed out`，
/// 不永久等待，并在用量事件留下 504 失败记录（轮数与工具数 0）。
#[tokio::test]
async fn ac4_hanging_mcp_request_times_out_with_504_and_records_usage() {
    let peer = TcpPeer::hanging().await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("不应到达")]).await;
    let policy = policy_value(
        &[peer.origin().as_str()],
        json!({"request_timeout_ms": 300, "max_retries": 0}),
    );
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    options.virtual_key = Some("vk-ac4-timeout".to_string());
    options.usage_sqlite = true;
    let harness = spawn_harness(options, true).await;
    let started = Instant::now();
    let body = mcp_request(MODEL, SERVER, &peer.url(), None);
    let (status, headers, bytes) = post_messages(
        &harness.gw,
        harness.virtual_key.as_deref().expect("virtual key"),
        &body,
    )
    .await;
    let elapsed = started.elapsed();
    assert_error_envelope(
        status,
        &bytes,
        504,
        "api_error",
        "MCP server request timed out",
    );
    assert!(
        elapsed >= Duration::from_millis(250),
        "应在超时配置附近结束而不是提前失败: {elapsed:?}"
    );
    assert!(
        elapsed < Duration::from_secs(5),
        "超时后不得永久等待: {elapsed:?}"
    );
    assert_eq!(peer.connections(), 1, "超时只尝试一次（max_retries=0）");
    assert_eq!(upstream.request_count(), 0, "MCP 发现超时不得请求上游");
    let request_id = header_str(&headers, "x-request-id").expect("x-request-id");
    assert!(
        wait_usage_request_row(&harness.usage, &request_id).await,
        "超时请求应有用量记录"
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT status_code FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(504)
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT mcp_rounds FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(0)
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT mcp_tool_calls FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(0)
    );
}

/// AC-4：发现阶段的连接失败与超时按 `max_retries` 有限重试，次数不超过 1 + max_retries，
/// 重试用尽按原阶段返回连接失败或超时类别。
#[tokio::test]
async fn ac4_discovery_failures_retry_at_most_max_retries() {
    struct Case {
        label: &'static str,
        hanging: bool,
        max_retries: i64,
        timeout_ms: i64,
        expected_status: u16,
        expected_type: &'static str,
        expected_message: &'static str,
        expected_connections: usize,
        max_elapsed_ms: u64,
    }
    let cases = vec![
        Case {
            label: "超时重试 1 次",
            hanging: true,
            max_retries: 1,
            timeout_ms: 150,
            expected_status: 504,
            expected_type: "api_error",
            expected_message: "MCP server request timed out",
            expected_connections: 2,
            max_elapsed_ms: 4000,
        },
        Case {
            label: "连接失败重试 2 次",
            hanging: false,
            max_retries: 2,
            timeout_ms: 1000,
            expected_status: 502,
            expected_type: "api_error",
            expected_message: "MCP server connection failed",
            expected_connections: 3,
            max_elapsed_ms: 5000,
        },
        Case {
            label: "不重试",
            hanging: false,
            max_retries: 0,
            timeout_ms: 1000,
            expected_status: 502,
            expected_type: "api_error",
            expected_message: "MCP server connection failed",
            expected_connections: 1,
            max_elapsed_ms: 5000,
        },
    ];
    for (index, case) in cases.into_iter().enumerate() {
        let peer = if case.hanging {
            TcpPeer::hanging().await
        } else {
            TcpPeer::dropping().await
        };
        let upstream = FakeUpstream::start(vec![FakeReply::chat_text("不应到达")]).await;
        let policy = policy_value(
            &[peer.origin().as_str()],
            json!({
                "max_retries": case.max_retries,
                "request_timeout_ms": case.timeout_ms
            }),
        );
        let mut options = HarnessOptions::new(upstream.base());
        options.policy = Some(policy);
        let harness = spawn_harness(options, true).await;
        let started = Instant::now();
        let body = mcp_request(MODEL, SERVER, &peer.url(), None);
        let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
        let elapsed = started.elapsed();
        assert_error_envelope(
            status,
            &bytes,
            case.expected_status,
            case.expected_type,
            case.expected_message,
        );
        assert_eq!(
            peer.connections(),
            case.expected_connections,
            "{}: 尝试次数应为 1 + max_retries（case {index}）",
            case.label
        );
        assert!(
            elapsed.as_millis() < u128::from(case.max_elapsed_ms),
            "{}: 重试应有界，耗时 {elapsed:?}",
            case.label
        );
        assert_eq!(upstream.request_count(), 0, "{}: 不得请求上游", case.label);
    }
}

/// AC-4：发现阶段偶发 HTTP 5xx/连接失败在 `max_retries` 内恢复后可正常完成。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_transient_discovery_failure_recovers_within_retry_budget() {
    let mcp = FakeMcp::start(json!({
        "tools": [weather_tool()],
        "initialize_fail_first": 1
    }))
    .await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("恢复成功")]).await;
    let policy = policy_value(
        &[mcp.origin().as_str()],
        json!({"max_retries": 2, "request_timeout_ms": 2000}),
    );
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    let harness = spawn_harness(options, true).await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), None);
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    assert_eq!(response_text(&json_of(&bytes)), "恢复成功");
    assert_eq!(init_count(&mcp), 2, "首次 503 重试一次后成功");
    assert_eq!(upstream.request_count(), 1);
}

/// AC-4（QA 补充③）：工具调用已发出后超时或 HTTP 5xx 不重试，`tools/call` 恰好一次。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_sent_tool_call_timeout_or_5xx_is_not_retried() {
    struct Case {
        label: &'static str,
        reply: Value,
        timeout_ms: i64,
        expected_status: u16,
        expected_message: &'static str,
    }
    let cases = vec![
        Case {
            label: "已发出工具调用超时",
            reply: json!({"kind": "delay_then_text", "delay_ms": 600, "text": "迟到结果"}),
            timeout_ms: 150,
            expected_status: 504,
            expected_message: "MCP server request timed out",
        },
        Case {
            label: "已发出工具调用 HTTP 5xx",
            reply: json!({"kind": "http_status", "status": 500, "body": "{\"error\":\"boom\"}"}),
            timeout_ms: 1000,
            expected_status: 502,
            expected_message: "MCP tool execution failed",
        },
    ];
    for (index, case) in cases.into_iter().enumerate() {
        let mcp = FakeMcp::start(json!({
            "tools": [weather_tool()],
            "tool_replies": {"weather": case.reply}
        }))
        .await;
        let upstream = FakeUpstream::start(vec![FakeReply::chat_tool_calls(&[(
            "call_1",
            "mcp__srv__weather",
            r#"{"city":"北京"}"#,
        )])])
        .await;
        let policy = policy_value(
            &[mcp.origin().as_str()],
            json!({"max_retries": 2, "request_timeout_ms": case.timeout_ms}),
        );
        let mut options = HarnessOptions::new(upstream.base());
        options.policy = Some(policy);
        let harness = spawn_harness(options, true).await;
        let body = mcp_request(MODEL, SERVER, &mcp.url(), None);
        let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
        assert_error_envelope(
            status,
            &bytes,
            case.expected_status,
            "api_error",
            case.expected_message,
        );
        assert_eq!(
            mcp.tool_calls().len(),
            1,
            "{}: 已发出的工具调用不得重试（case {index}）",
            case.label
        );
        assert_eq!(
            upstream.request_count(),
            1,
            "{}: 不得继续下一轮上游",
            case.label
        );
    }
}

/// AC-4：401/403、工具错误（`isError: true`）与 `-32602` 工具不存在不重试。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_auth_and_tool_errors_are_not_retried() {
    // 401：不重试，假 MCP 只收到一次 initialize。
    {
        let mcp = FakeMcp::start(json!({"tools": [weather_tool()], "auth_status": 401})).await;
        let upstream = FakeUpstream::start(vec![]).await;
        let policy = policy_value(&[mcp.origin().as_str()], json!({"max_retries": 2}));
        let mut options = HarnessOptions::new(upstream.base());
        options.policy = Some(policy);
        let harness = spawn_harness(options, true).await;
        let body = mcp_request(MODEL, SERVER, &mcp.url(), None);
        let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
        assert_error_envelope(
            status,
            &bytes,
            401,
            "authentication_error",
            "MCP server authorization failed",
        );
        assert_eq!(init_count(&mcp), 1, "401 不重试");
        assert_eq!(upstream.request_count(), 0);
    }
    // isError: true 与 -32602：工具调用各恰好一次。
    for (label, reply, expected_status, expected_type, expected_message) in [
        (
            "isError",
            json!({"kind": "is_error", "text": "SENTINEL-RAW-TOOL-ERROR"}),
            502,
            "api_error",
            "MCP tool execution failed",
        ),
        (
            "-32602",
            json!({"kind": "rpc_error", "code": -32602, "message": "unknown tool"}),
            400,
            "invalid_request_error",
            "MCP tool not found",
        ),
    ] {
        let mcp = FakeMcp::start(json!({
            "tools": [weather_tool()],
            "tool_replies": {"weather": reply}
        }))
        .await;
        let upstream = FakeUpstream::start(vec![FakeReply::chat_tool_calls(&[(
            "call_1",
            "mcp__srv__weather",
            r#"{"city":"北京"}"#,
        )])])
        .await;
        let policy = policy_value(&[mcp.origin().as_str()], json!({"max_retries": 2}));
        let mut options = HarnessOptions::new(upstream.base());
        options.policy = Some(policy);
        let harness = spawn_harness(options, true).await;
        let body = mcp_request(MODEL, SERVER, &mcp.url(), None);
        let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
        let raw = assert_error_envelope(
            status,
            &bytes,
            expected_status,
            expected_type,
            expected_message,
        );
        assert_no_sentinels(&raw, &["SENTINEL-RAW-TOOL-ERROR"], label);
        assert_eq!(mcp.tool_calls().len(), 1, "{label}: 工具错误不重试");
        assert_eq!(upstream.request_count(), 1, "{label}: 不进入下一轮");
    }
}

/// AC-4：持续失败达到 `failure_threshold` 后 MCP 熔断打开，后续请求快速返回
/// 503 `MCP server circuit is open` 且不再连接；`/admin/circuits` 只读返回 `mcp_circuits`
/// 与配置且不创建熔断器；普通请求与上游熔断互不影响。
#[tokio::test]
async fn ac4_circuit_opens_at_threshold_fast_fails_and_snapshot_is_readonly() {
    let peer = TcpPeer::dropping().await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("普通请求正常")]).await;
    let policy = policy_value(
        &[peer.origin().as_str()],
        json!({
            "max_retries": 0,
            "failure_threshold": 2,
            "open_cooldown_ms": 30000,
            "half_open_successes": 1,
            "half_open_permits": 1
        }),
    );
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    options.virtual_key = Some("vk-ac4-circuit".to_string());
    options.usage_sqlite = true;
    let harness = spawn_harness(options, true).await;

    let (status, circuits) =
        get_admin_json(&harness.gw, &harness.admin_token, "/admin/circuits").await;
    assert_eq!(status, 200, "{circuits}");
    assert!(
        circuits.get("circuits").is_some(),
        "既有上游熔断字段应保留: {circuits}"
    );
    assert!(
        circuits
            .get("mcp_circuits")
            .map(Value::is_array)
            .unwrap_or(false),
        "应返回 mcp_circuits 数组: {circuits}"
    );
    let config = find_config_object(
        &circuits,
        &[
            "failure_threshold",
            "open_cooldown_ms",
            "half_open_successes",
            "half_open_permits",
        ],
    )
    .unwrap_or_else(|| panic!("应返回 MCP 熔断配置: {circuits}"));
    assert_eq!(config["failure_threshold"], json!(2), "{config}");
    assert_eq!(config["open_cooldown_ms"], json!(30000), "{config}");
    assert_eq!(config["half_open_successes"], json!(1), "{config}");
    assert_eq!(config["half_open_permits"], json!(1), "{config}");
    let before = circuits["mcp_circuits"].clone();
    let (_, circuits_again) =
        get_admin_json(&harness.gw, &harness.admin_token, "/admin/circuits").await;
    assert_eq!(
        circuits_again["mcp_circuits"], before,
        "只读快照不得修改 MCP 熔断状态"
    );
    assert_eq!(peer.connections(), 0, "只读快照不得创建连接");

    let body = mcp_request(MODEL, SERVER, &peer.url(), None);
    for _ in 0..2 {
        let (status, _, bytes) = post_messages(
            &harness.gw,
            harness.virtual_key.as_deref().expect("virtual key"),
            &body,
        )
        .await;
        assert_error_envelope(
            status,
            &bytes,
            502,
            "api_error",
            "MCP server connection failed",
        );
    }
    assert_eq!(peer.connections(), 2, "阈值前每次请求各尝试一次");

    let (status, headers, bytes) = post_messages(
        &harness.gw,
        harness.virtual_key.as_deref().expect("virtual key"),
        &body,
    )
    .await;
    assert_error_envelope(
        status,
        &bytes,
        503,
        "overloaded_error",
        "MCP server circuit is open",
    );
    assert_eq!(peer.connections(), 2, "熔断打开后不得再连接该服务器");
    assert_eq!(upstream.request_count(), 0, "熔断拒绝不得请求上游");
    let request_id = header_str(&headers, "x-request-id").expect("x-request-id");
    assert!(
        wait_usage_request_row(&harness.usage, &request_id).await,
        "熔断拒绝请求应有用量记录"
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT status_code FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(503)
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT mcp_rounds FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(0)
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT mcp_tool_calls FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(0)
    );

    let (_, circuits_after) =
        get_admin_json(&harness.gw, &harness.admin_token, "/admin/circuits").await;
    let entries = circuits_after["mcp_circuits"]
        .as_array()
        .expect("mcp_circuits 是数组");
    let entry = entries
        .iter()
        .find(|entry| {
            entry["key"]
                .as_str()
                .is_some_and(|key| key.contains(&peer.addr.port().to_string()))
        })
        .unwrap_or_else(|| panic!("应出现该来源的 MCP 熔断条目: {circuits_after}"));
    assert_eq!(entry["state"], json!("open"), "{entry}");
    assert!(
        entry["consecutive_failures"].as_i64().unwrap_or(0) >= 2,
        "应记录连续失败次数: {entry}"
    );

    let plain =
        json!({"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]});
    let (status, _, bytes) = post_messages(
        &harness.gw,
        harness.virtual_key.as_deref().expect("virtual key"),
        &plain,
    )
    .await;
    assert_eq!(
        status,
        200,
        "MCP 熔断打开不得影响普通请求: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "普通请求正常");
}

/// AC-4：冷却结束后按半开参数探测，探测成功恢复调用；打开期间不触达假服务器。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_circuit_half_open_probe_recovers_after_cooldown() {
    let mcp = FakeMcp::start(json!({
        "tools": [weather_tool()],
        "initialize_fail_first": 2
    }))
    .await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("恢复完成")]).await;
    let policy = policy_value(
        &[mcp.origin().as_str()],
        json!({
            "max_retries": 0,
            "failure_threshold": 2,
            "open_cooldown_ms": 200,
            "half_open_successes": 1,
            "half_open_permits": 1
        }),
    );
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    let harness = spawn_harness(options, true).await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), None);
    for _ in 0..2 {
        let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
        assert_error_envelope(
            status,
            &bytes,
            502,
            "api_error",
            "MCP tool discovery failed",
        );
    }
    assert_eq!(init_count(&mcp), 2, "两次失败各尝试一次 initialize");
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_error_envelope(
        status,
        &bytes,
        503,
        "overloaded_error",
        "MCP server circuit is open",
    );
    assert_eq!(init_count(&mcp), 2, "冷却期间不得触达 MCP 服务器");

    tokio::time::sleep(Duration::from_millis(350)).await;
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_eq!(
        status,
        200,
        "冷却后半开探测成功应恢复: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "恢复完成");
    assert_eq!(init_count(&mcp), 3, "半开探测应只再发一次 initialize");
    let (_, circuits) = get_admin_json(&harness.gw, &harness.admin_token, "/admin/circuits").await;
    let entries = circuits["mcp_circuits"].as_array().expect("mcp_circuits");
    let entry = entries
        .iter()
        .find(|entry| {
            entry["key"]
                .as_str()
                .is_some_and(|key| key.contains(&mcp.origin()))
                || entry.to_string().contains(&mcp.origin())
        })
        .unwrap_or_else(|| panic!("应出现 MCP 熔断条目: {circuits}"));
    assert_ne!(
        entry["state"],
        json!("open"),
        "探测成功后应退出打开态: {entry}"
    );
}

// ─── AC-5：用量、计费与审计 ──────────────────────────────────────────────────

/// AC-5：用量库迁移到当前版本 10（接 #279 v9 与 #280 v10），`usage_events` 含 v8 两可空列与 `mcp_tool_calls` 明细表。
#[tokio::test]
async fn ac5_usage_migration_adds_columns_and_detail_table_at_version_9() {
    let stores = migrate_legacy_stores("ac5-migrate").await;
    assert_eq!(
        stores.outcome.code, 0,
        "迁移应成功: {} {}",
        stores.outcome.stderr, stores.outcome.report
    );
    assert_eq!(
        store_version(&stores.outcome.report, "usage"),
        Some(10),
        "用量库迁移应到版本 10（含 #352 v8、#279 v9 与 #280 v10）: {}",
        stores.outcome.report
    );
    let columns = column_names(&stores.usage, "usage_events").await;
    for expected in ["mcp_tool_calls", "mcp_rounds"] {
        assert!(
            columns.iter().any(|column| column == expected),
            "usage_events 缺列 {expected}: {columns:?}"
        );
        assert_eq!(
            scalar_i64(
                &stores.usage,
                &format!(
                    "SELECT \"notnull\" FROM pragma_table_info('usage_events') WHERE name = '{expected}'"
                )
            )
            .await,
            Some(0),
            "{expected} 必须可空（非桥接请求与旧库兼容）"
        );
    }
    assert!(
        table_exists(&stores.usage, "mcp_tool_calls").await,
        "应创建 mcp_tool_calls 表"
    );
    let detail_columns = column_names(&stores.usage, "mcp_tool_calls").await;
    for expected in [
        "request_id",
        "call_index",
        "round",
        "server_name",
        "tool_name",
        "outcome",
        "duration_ms",
    ] {
        assert!(
            detail_columns.iter().any(|column| column == expected),
            "mcp_tool_calls 缺列 {expected}: {detail_columns:?}"
        );
    }
}

/// AC-5（历史守卫）：非桥接请求仍只落一条用量事件，`mcp_tool_calls` / `mcp_rounds` 为空，
/// 不产生调用明细行。
#[tokio::test]
async fn ac5_non_bridge_request_keeps_null_mcp_columns_and_no_detail_rows() {
    let stores = migrate_legacy_stores("ac5-nonbridge").await;
    assert_eq!(
        stores.outcome.code, 0,
        "迁移应成功: {} {}",
        stores.outcome.stderr, stores.outcome.report
    );
    ensure_usage_mcp_schema(&stores.usage).await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("普通回答")]).await;
    let mut options = HarnessOptions::new(upstream.base());
    options.virtual_key = Some("vk-ac5-nonbridge".to_string());
    options.usage_sqlite = true;
    let harness = spawn_harness_from(stores, options, false).await;
    let body =
        json!({"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]});
    let (status, headers, bytes) = post_messages(
        &harness.gw,
        harness.virtual_key.as_deref().expect("virtual key"),
        &body,
    )
    .await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    let request_id = header_str(&headers, "x-request-id").expect("x-request-id");
    assert!(
        wait_usage_request_row(&harness.usage, &request_id).await,
        "非桥接请求应有用量事件"
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT mcp_rounds FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        None,
        "非桥接请求 mcp_rounds 应为空"
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT mcp_tool_calls FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        None,
        "非桥接请求 mcp_tool_calls 应为空"
    );
    assert_eq!(
        scalar_i64(&harness.usage, "SELECT COUNT(*) FROM mcp_tool_calls").await,
        Some(0),
        "非桥接请求不得有调用明细行"
    );
}

/// AC-5：一次含 MCP 工具调用的请求只落一条用量事件，记录实际轮数/调用次数与累加令牌；
/// 明细行含轮次/来源/工具/结果/耗时，不含令牌、参数或结果正文；非桥接请求两列为空。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac5_bridge_request_records_rounds_calls_and_details_without_sensitive_content() {
    let mcp = FakeMcp::start(json!({
        "tools": [weather_tool()],
        "tool_replies": {"weather": {"kind": "text", "text": "SENTINEL-TOOL-RESULT-352"}}
    }))
    .await;
    let upstream = FakeUpstream::start(vec![
        FakeReply::chat_tool_calls(&[(
            "call_1",
            "mcp__srv__weather",
            r#"{"city":"SENTINEL-ARGS-352"}"#,
        )]),
        FakeReply::chat_text("最终回答"),
        FakeReply::chat_text("普通回答"),
    ])
    .await;
    let token = "SENTINEL-TOKEN-AC5-352";
    let policy = policy_value(
        &[mcp.origin().as_str()],
        json!({"max_tool_rounds": 4, "max_retries": 0}),
    );
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    options.virtual_key = Some("vk-ac5-bridge".to_string());
    options.usage_sqlite = true;
    let harness = spawn_harness(options, true).await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), Some(token));
    let (status, headers, bytes) = post_messages(
        &harness.gw,
        harness.virtual_key.as_deref().expect("virtual key"),
        &body,
    )
    .await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    assert_eq!(response_text(&json_of(&bytes)), "最终回答");
    let request_id = header_str(&headers, "x-request-id").expect("x-request-id");
    assert!(
        wait_usage_request_row(&harness.usage, &request_id).await,
        "桥接请求应有用量事件"
    );
    let event_sql = |column: &str| {
        format!("SELECT {column} FROM usage_events WHERE request_id = '{request_id}'")
    };
    assert_eq!(
        scalar_i64(&harness.usage, &event_sql("status_code")).await,
        Some(200)
    );
    assert_eq!(
        scalar_i64(&harness.usage, &event_sql("mcp_rounds")).await,
        Some(2),
        "工具调用轮 + 最终回答轮"
    );
    assert_eq!(
        scalar_i64(&harness.usage, &event_sql("mcp_tool_calls")).await,
        Some(1),
        "实际执行一次 MCP 工具调用"
    );
    assert_eq!(
        scalar_i64(&harness.usage, &event_sql("tokens_in")).await,
        Some(20),
        "两轮上游令牌累加 10+10"
    );
    assert_eq!(
        scalar_i64(&harness.usage, &event_sql("tokens_out")).await,
        Some(8),
        "两轮输出令牌累加 4+4"
    );
    let details = table_rows_json(&harness.usage, "mcp_tool_calls").await;
    assert_eq!(details.len(), 1, "一次工具调用一条明细: {details:?}");
    let detail = &details[0];
    assert_eq!(detail["request_id"], json!(request_id));
    assert_eq!(detail["server_name"], json!("srv"));
    assert_eq!(detail["tool_name"], json!("weather"));
    assert_eq!(detail["outcome"], json!("ok"));
    let round: i64 = detail["round"]
        .as_str()
        .and_then(|value| value.parse().ok())
        .unwrap_or(-1);
    assert!(
        (1..=2).contains(&round),
        "round 应在 1..=mcp_rounds: {detail:?}"
    );
    let duration: i64 = detail["duration_ms"]
        .as_str()
        .and_then(|value| value.parse().ok())
        .unwrap_or(-1);
    assert!(duration >= 0, "duration_ms 应为非负毫秒: {detail:?}");
    assert!(
        detail.get("call_index").is_some(),
        "明细应有 call_index: {detail:?}"
    );
    assert_eq!(
        upstream.request_count(),
        2,
        "工具轮 + 最终回答轮共两次上游请求"
    );

    let usage_dump = format!(
        "{}{}",
        Value::Array(table_rows_json(&harness.usage, "usage_events").await),
        Value::Array(details.clone())
    );
    let sentinels = [token, "SENTINEL-ARGS-352", "SENTINEL-TOOL-RESULT-352"];
    assert_no_sentinels(&usage_dump, &sentinels, "用量事件与调用明细");
    let log = read_log(&harness.gw).await;
    assert_no_sentinels(&log, &sentinels, "网关日志");
    assert_no_sentinels(
        &upstream.requests()[0].raw_text(),
        &[token],
        "OpenAI 上游请求",
    );

    let plain =
        json!({"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]});
    let (status, headers, _) = post_messages(
        &harness.gw,
        harness.virtual_key.as_deref().expect("virtual key"),
        &plain,
    )
    .await;
    assert_eq!(status, 200);
    let plain_id = header_str(&headers, "x-request-id").expect("x-request-id");
    assert!(wait_usage_request_row(&harness.usage, &plain_id).await);
    let plain_sql =
        |column: &str| format!("SELECT {column} FROM usage_events WHERE request_id = '{plain_id}'");
    assert_eq!(
        scalar_i64(&harness.usage, &plain_sql("mcp_rounds")).await,
        None
    );
    assert_eq!(
        scalar_i64(&harness.usage, &plain_sql("mcp_tool_calls")).await,
        None
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT COUNT(*) FROM mcp_tool_calls WHERE request_id = '{plain_id}'")
        )
        .await,
        Some(0)
    );
}

/// AC-5（QA 补充④）：调用明细与用量事件在同一落库事务里写入；明细写入失败时整体回滚，
/// 不留下半截用量事件或明细行。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac5_usage_event_and_details_roll_back_together_on_write_failure() {
    let mcp = FakeMcp::start(json!({
        "tools": [weather_tool()],
        "tool_replies": {"weather": {"kind": "text", "text": "结果"}}
    }))
    .await;
    let upstream = FakeUpstream::start(vec![
        FakeReply::chat_tool_calls(&[("call_1", "mcp__srv__weather", r#"{"city":"北京"}"#)]),
        FakeReply::chat_text("最终回答"),
    ])
    .await;
    let policy = policy_value(
        &[mcp.origin().as_str()],
        json!({"max_tool_rounds": 4, "max_retries": 0}),
    );
    let stores = migrate_legacy_stores("ac5-rollback").await;
    assert_eq!(
        stores.outcome.code, 0,
        "迁移应成功: {} {}",
        stores.outcome.stderr, stores.outcome.report
    );
    exec_sql(
        &stores.usage,
        "CREATE TRIGGER fail_mcp_tool_calls BEFORE INSERT ON mcp_tool_calls \
         BEGIN SELECT RAISE(ABORT, 'forced detail write failure'); END;",
    )
    .await;
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    options.virtual_key = Some("vk-ac5-rollback".to_string());
    options.usage_sqlite = true;
    let harness = spawn_harness_from(stores, options, true).await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), None);
    let (status, headers, bytes) = post_messages(
        &harness.gw,
        harness.virtual_key.as_deref().expect("virtual key"),
        &body,
    )
    .await;
    assert_eq!(status, 200, "{}", String::from_utf8_lossy(&bytes));
    let request_id = header_str(&headers, "x-request-id").expect("x-request-id");
    tokio::time::sleep(Duration::from_millis(800)).await;
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT COUNT(*) FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(0),
        "明细写入失败时用量事件必须随事务整体回滚"
    );
    assert_eq!(
        scalar_i64(&harness.usage, "SELECT COUNT(*) FROM mcp_tool_calls").await,
        Some(0),
        "明细表不得残留半截行"
    );
}

/// AC-5：地址拒绝的失败请求同样有用量记录与失败结果，轮数与调用次数为 0。
#[tokio::test]
async fn ac5_address_rejected_request_records_failed_usage_with_zero_counts() {
    let peer = TcpPeer::dropping().await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("普通回答")]).await;
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy_value(&[], json!({})));
    options.virtual_key = Some("vk-ac5-reject".to_string());
    options.usage_sqlite = true;
    let harness = spawn_harness(options, true).await;
    let body = mcp_request(MODEL, SERVER, &peer.url(), Some("SENTINEL-TOKEN-REJECT"));
    let (status, headers, bytes) = post_messages(
        &harness.gw,
        harness.virtual_key.as_deref().expect("virtual key"),
        &body,
    )
    .await;
    assert_error_envelope(
        status,
        &bytes,
        400,
        "invalid_request_error",
        "MCP server address is not allowed",
    );
    let request_id = header_str(&headers, "x-request-id").expect("x-request-id");
    assert!(
        wait_usage_request_row(&harness.usage, &request_id).await,
        "地址拒绝请求应有用量记录"
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT status_code FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(400)
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT mcp_rounds FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(0)
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT mcp_tool_calls FROM usage_events WHERE request_id = '{request_id}'")
        )
        .await,
        Some(0)
    );
    assert_eq!(
        scalar_i64(
            &harness.usage,
            &format!("SELECT COUNT(*) FROM mcp_tool_calls WHERE request_id = '{request_id}'")
        )
        .await,
        Some(0)
    );
    assert_eq!(peer.connections(), 0);
}

/// AC-5（QA 补充⑤）：v13 / v8 只是追加表与可空列——旧读查询仍能执行，旧写语句（不列新列）
/// 仍可插入，回退旧二进制时新增表列被忽略。
#[tokio::test]
async fn ac5_migrated_schema_is_additive_for_old_readers_and_writers() {
    let stores = migrate_legacy_stores("ac5-compat").await;
    assert_eq!(
        stores.outcome.code, 0,
        "迁移应成功: {} {}",
        stores.outcome.stderr, stores.outcome.report
    );
    assert_eq!(
        scalar_i64(&stores.registry, "SELECT COUNT(*) FROM providers").await,
        Some(1),
        "旧登记数据保留"
    );
    assert_eq!(
        scalar_i64(&stores.registry, "SELECT COUNT(*) FROM endpoints").await,
        Some(1),
        "旧接入点数据保留"
    );
    assert!(
        scalar_i64(
            &stores.usage,
            "SELECT COUNT(*) FROM usage_events WHERE status_code IS NOT NULL"
        )
        .await
        .is_some(),
        "旧用量读查询可执行"
    );
    let endpoint_columns = column_names(&stores.registry, "endpoints").await;
    assert!(
        endpoint_columns
            .iter()
            .any(|column| column == "mcp_bridge_enabled"),
        "登记库应有 mcp_bridge_enabled（#349 v12）: {endpoint_columns:?}"
    );
    exec_sql(
        &stores.registry,
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) \
         VALUES ('old-writer', 'legacy', 'm', 'anthropic_messages', 'm', 'https://api.example.com', 'chat', 1, 1)",
    )
    .await;
    assert_eq!(
        scalar_i64(
            &stores.registry,
            "SELECT mcp_bridge_enabled FROM endpoints WHERE id = 'old-writer'"
        )
        .await,
        Some(0),
        "旧写语句不列新列时按默认 0 落下，回退旧二进制写入仍可用"
    );
    let usage_columns = column_names(&stores.usage, "usage_events").await;
    for column in ["status_code", "tokens_in", "tokens_out", "latency_ms"] {
        assert!(
            usage_columns.iter().any(|item| item == column),
            "旧用量列应保留 {column}: {usage_columns:?}"
        );
    }
}

// ─── #352 复审回归（合并门禁 FAIL 阻塞项：尾点主机名绕过固定解析等）─────────────

/// #352 复审：白名单按去尾点主机归一化，但 URL 主机带尾点时实际出站主机（url 保留尾点）
/// 与固定解析键不一致会回退系统 DNS；必须在连接前明确拒绝并返回固定 400，不解析、不连接。
#[tokio::test]
async fn ac1_retest_trailing_dot_host_url_is_rejected_before_connection() {
    let mcp = FakeMcp::start(json!({"tools": [weather_tool()]})).await;
    let upstream = FakeUpstream::start(vec![FakeReply::chat_text("不应到达上游")]).await;
    let allowed = format!("mcp.example.test:{}", mcp.port);
    let policy = policy_value(&[allowed.as_str()], json!({"max_retries": 0}));
    let mut options = HarnessOptions::new(upstream.base());
    options.policy = Some(policy);
    let harness = spawn_harness(options, true).await;

    // 同一白名单（去尾点后的 mcp.example.test:端口）下，带尾点的等价主机名也不得放行。
    let trailing_url = format!("https://mcp.example.test.:{}/mcp", mcp.port);
    let body = mcp_request(
        MODEL,
        SERVER,
        &trailing_url,
        Some("SENTINEL-TRAILING-DOT-TOKEN"),
    );
    let (status, _, bytes) = post_messages(&harness.gw, &harness.gw.gateway_token, &body).await;
    assert_error_envelope(
        status,
        &bytes,
        400,
        "invalid_request_error",
        "MCP server address is not allowed",
    );
    assert_eq!(mcp.connections(), 0, "尾点主机名 URL 不得发起任何连接");
    assert_eq!(upstream.request_count(), 0, "被拒 URL 不得请求上游");
    let raw = String::from_utf8_lossy(&bytes);
    assert!(
        !raw.contains("mcp.example.test.") && !raw.contains("SENTINEL-TRAILING-DOT-TOKEN"),
        "错误响应不得回显主机地址或令牌: {raw}"
    );
    let log = read_log(&harness.gw).await;
    assert_no_sentinels(&log, &["SENTINEL-TRAILING-DOT-TOKEN"], "网关日志");
}

/// #352 复审：固定解析必须一次写入全部已校验地址（resolve_to_addrs），不能循环 .resolve 覆盖只剩最后一个。
/// 该接线在网关二进制私有模块内，黑盒测试用源文本接线守卫锁定（防回归为逐地址覆盖）。
#[test]
fn ac1_retest_fixed_resolution_registers_all_validated_addresses() {
    let governance = include_str!("../src/mcp_bridge/governance.rs");
    assert!(
        governance.contains("resolve_to_addrs(&origin.host, addresses)"),
        "固定解析应使用 resolve_to_addrs 一次写入全部已校验地址"
    );
    assert!(
        !governance.contains(".resolve(&origin.host, *address)"),
        "不得回到循环 .resolve 覆盖导致只保留最后一个地址"
    );
    assert!(
        governance.contains("if origin.literal_ip.is_none()"),
        "仅域名来源需要固定解析；IP 字面量来源不写 DNS 覆盖"
    );
}

/// #352 复审：McpCredentialSet.secret 的 Debug 输出必须脱敏，避免经 Op 的 Debug 打印泄露明文。
/// Op/SecretInput 位于网关二进制私有模块，黑盒测试用源文本守卫锁定脱敏实现与 skip_serializing。
#[test]
fn ac2_retest_credential_secret_debug_is_redacted_and_skips_serialization() {
    let model = include_str!("../src/admin_apply/model.rs");
    assert!(
        model.contains("struct SecretInput(String)"),
        "McpCredentialSet.secret 应使用 SecretInput 包装明文"
    );
    assert!(
        model.contains("impl std::fmt::Debug for SecretInput"),
        "SecretInput 应实现脱敏 Debug"
    );
    assert!(
        model.contains("SecretInput(<redacted>)"),
        "Debug 输出只应显示 <redacted>，不得输出明文"
    );
    let mcp_set = model
        .split("McpCredentialSet {")
        .nth(1)
        .expect("应存在 McpCredentialSet 变体");
    assert!(
        mcp_set.contains("secret: SecretInput"),
        "McpCredentialSet.secret 字段类型应为 SecretInput"
    );
    assert!(
        mcp_set.contains("#[serde(skip_serializing)]"),
        "secret 字段应跳过序列化，不进审计/报告"
    );
}
