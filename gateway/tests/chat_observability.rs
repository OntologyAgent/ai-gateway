//! #290 OpenAI Chat 入口错误、诊断与用量可观测：黑盒集成测试。
//!
//! 全部经子进程网关 + wiremock 假上游验证，不碰网关内部模块：
//! - AC-1：上游错误矩阵与网关拒绝都返回 OpenAI 错误信封，保留状态码、可判信息与
//!   `x-request-id`，上游 URL 被遮蔽，响应与日志不含密钥、令牌、请求正文或敏感头；
//! - AC-2：Chat 入口转换诊断带 `request_id`（与响应头、请求观测、用量事件一致），
//!   请求校验拒绝与转换阶段拒绝落诊断（校验拒绝代码 `request_rejected`，路径指向
//!   出错字段），流式与非流式一致，客户端响应不暴露诊断细节；
//! - AC-3：虚拟密钥模式下成功与各类失败各落一条用量事件，口径与 `/v1/messages`
//!   直通一致；静态令牌模式不落用量事件但保留观测行；日志与事件不含敏感材料。
mod common;

use std::collections::{BTreeSet, HashMap};
use std::path::Path;
use std::time::Duration;

use common::{
    assert_openai_error, build_key_db, conversion_diagnostics, mock_upstream, observations,
    read_log, spawn_gateway, usage_facts, TempDb, TestGateway,
};
use serde_json::{json, Map, Value};
use wiremock::{
    matchers::{body_string_contains, method, path},
    Mock, ResponseTemplate,
};

const ANTHROPIC_TEXT: &str = r#"{"id":"msg_1","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;
const ANTHROPIC_TEXT_REDACTED: &str = r#"{"id":"msg_1","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"redacted_thinking","data":"encrypted"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;

fn marker() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

fn client() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

async fn settle() {
    tokio::time::sleep(Duration::from_millis(300)).await;
}

/// 建登记库：可控接入点 + 可选不可见模型组 + 可选硬限配额。
async fn build_registry(
    upstream_base: &str,
    endpoints: &[(&str, &str, &str)],
    hidden_groups: &[&str],
    quota: Option<(&str, &str, i64)>,
) -> TempDb {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};

    let path = std::env::temp_dir().join(format!("aigateway-issue290-registry-{}.db", marker()));
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(&path)
                .create_if_missing(true),
        )
        .await
        .expect("open fixture registry db");
    let schema: String = include_str!("../registry-schema.sql")
        .lines()
        .filter(|line| !line.trim_start().starts_with("--"))
        .collect::<Vec<_>>()
        .join("\n");
    for stmt in schema.split(';') {
        let stmt = stmt.trim();
        if !stmt.is_empty() {
            sqlx::query(sqlx::AssertSqlSafe(stmt))
                .execute(&pool)
                .await
                .expect("create registry table");
        }
    }
    for table in [
        "endpoints",
        "providers",
        "model_groups",
        "model_group_visibility",
        "quota_policies",
    ] {
        sqlx::query(sqlx::AssertSqlSafe(format!("DELETE FROM {table}")))
            .execute(&pool)
            .await
            .expect("clear registry seed");
    }
    sqlx::query(
        "INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p', 'P', 'DEEPSEEK_API_KEY', 1)",
    )
    .execute(&pool)
    .await
    .expect("insert provider");
    for (id, format, model) in endpoints {
        sqlx::query(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) \
             VALUES (?1, 'p', ?2, ?3, ?2, ?4, 'chat', 10, 1)",
        )
        .bind(id)
        .bind(model)
        .bind(format)
        .bind(upstream_base)
        .execute(&pool)
        .await
        .expect("insert endpoint");
        sqlx::query(
            "INSERT OR REPLACE INTO model_groups (id, display_name, published, sort_strategy) VALUES (?1, ?1, 1, 'priority')",
        )
        .bind(model)
        .execute(&pool)
        .await
        .expect("insert visible model group");
    }
    for group in hidden_groups {
        sqlx::query(
            "INSERT OR REPLACE INTO model_groups (id, display_name, published, sort_strategy) VALUES (?1, ?1, 0, 'priority')",
        )
        .bind(group)
        .execute(&pool)
        .await
        .expect("insert hidden model group");
    }
    if let Some((scope_kind, scope_id, max_requests)) = quota {
        sqlx::query(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action, reason) \
             VALUES (?1, ?2, 'total', ?3, 'hard', 'reject', 'test')",
        )
        .bind(scope_kind)
        .bind(scope_id)
        .bind(max_requests)
        .execute(&pool)
        .await
        .expect("insert quota policy");
    }
    pool.close().await;
    TempDb { path }
}

/// 虚拟密钥模式起网关（会产生 UsageFact），可选登记库与额外环境变量。
async fn spawn_with_key(
    key: &str,
    upstream_base: &str,
    registry: Option<&Path>,
    extra: &[(&str, &str)],
) -> (TempDb, TestGateway) {
    let db = build_key_db(key, &[], None).await;
    let db_path = db.path.to_string_lossy().into_owned();
    let registry_path = registry.map(|p| p.to_string_lossy().into_owned());
    let mut env: Vec<(&str, &str)> = vec![
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", db_path.as_str()),
        ("GATEWAY_USAGE_SINK", "log"),
    ];
    if let Some(path) = registry_path.as_deref() {
        env.push(("GATEWAY_REGISTRY_SQLITE_PATH", path));
    }
    env.extend_from_slice(extra);
    let gw = spawn_gateway(upstream_base, &env).await;
    (db, gw)
}

struct Posted {
    status: u16,
    request_id: String,
    content_type: String,
    body: String,
}

async fn post_path(
    gw: &TestGateway,
    key: &str,
    path_with_query: &str,
    body: &str,
    headers: &[(&str, &str)],
) -> Posted {
    let mut req = client()
        .post(format!("{}{path_with_query}", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(body.to_string());
    for (name, value) in headers {
        req = req.header(*name, *value);
    }
    let resp = req.send().await.expect("send gateway request");
    let status = resp.status().as_u16();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .and_then(|v| v.to_str().ok())
        .map(str::to_string)
        .unwrap_or_default();
    let content_type = resp
        .headers()
        .get("content-type")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_string();
    let body = resp.text().await.unwrap_or_default();
    Posted {
        status,
        request_id,
        content_type,
        body,
    }
}

fn diagnostic_fields(line: &Value) -> &Map<String, Value> {
    line["fields"]
        .as_object()
        .expect("conversion_diagnostics 行必须有 fields 对象")
}

fn diagnostics_with_request_id<'a>(lines: &'a [Value], request_id: &str) -> Vec<&'a Value> {
    lines
        .iter()
        .filter(|line| {
            diagnostic_fields(line)
                .get("request_id")
                .and_then(Value::as_str)
                == Some(request_id)
        })
        .collect()
}

fn has_diagnostic<'a>(lines: &[&'a Value], code: &str, path: &str) -> Option<&'a Value> {
    lines.iter().copied().find(|line| {
        let fields = diagnostic_fields(line);
        fields["code"].as_str() == Some(code) && fields["path"].as_str() == Some(path)
    })
}

/// Chat 入口诊断行的形状：多带 `request_id`，其余字段集合固定。
fn assert_chat_diagnostic_shape(line: &Value, expected_request_id: &str) {
    let top = line.as_object().expect("诊断日志行是 JSON 对象");
    for key in top.keys() {
        assert!(
            ["timestamp", "level", "fields"].contains(&key.as_str()),
            "诊断日志行出现多余顶层字段 {key}: {line}"
        );
    }
    let fields = diagnostic_fields(line);
    let allowed: BTreeSet<&str> = [
        "request_id",
        "code",
        "path",
        "source_format",
        "target_format",
        "message",
    ]
    .into_iter()
    .collect();
    let keys: BTreeSet<&str> = fields.keys().map(String::as_str).collect();
    assert_eq!(
        keys, allowed,
        "Chat 入口诊断字段集合固定（含 request_id）: {line}"
    );
    assert_eq!(
        fields["request_id"],
        json!(expected_request_id),
        "诊断 request_id 必须等于响应头 x-request-id: {line}"
    );
    assert_eq!(fields["message"], "conversion_diagnostics");
    assert_eq!(fields["source_format"], "openai.chat_completions");
    assert_eq!(fields["target_format"], "anthropic.messages");
    assert!(fields["code"].is_string(), "诊断必须有字符串 code: {line}");
    assert!(fields["path"].is_string(), "诊断必须有字符串 path: {line}");
    let level = line["level"].as_str().expect("诊断行有 level");
    assert!(
        ["INFO", "WARN", "ERROR"].contains(&level),
        "诊断日志级别非法: {line}"
    );
}

fn assert_all_chat_diagnostics(lines: &[&Value], expected_request_id: &str) {
    assert!(
        !lines.is_empty(),
        "请求 {expected_request_id} 必须产生转换诊断"
    );
    for line in lines {
        assert_chat_diagnostic_shape(line, expected_request_id);
    }
}

fn assert_no_markers(text: &str, markers: &[String], what: &str) {
    for m in markers {
        assert!(!text.contains(m), "{what} 泄露了标记 {m}: {text}");
    }
}

fn assert_error_object_keys(body: &str) {
    let v = assert_openai_error(body);
    let mut keys: Vec<&str> = v["error"]
        .as_object()
        .expect("error 是对象")
        .keys()
        .map(String::as_str)
        .collect();
    keys.sort();
    assert_eq!(
        keys,
        ["code", "message", "param", "type"],
        "客户端只收到固定错误信封字段: {body}"
    );
}

fn fact_for<'a>(facts: &'a [Value], request_id: &str) -> &'a Value {
    let matching: Vec<&Value> = facts
        .iter()
        .filter(|fact| fact["request_id"].as_str() == Some(request_id))
        .collect();
    assert_eq!(
        matching.len(),
        1,
        "请求 {request_id} 应恰好对应一条用量事件: {facts:?}"
    );
    matching[0]
}

fn observation_for(log: &str, request_id: &str) -> Value {
    let matching: Vec<Value> = observations(log)
        .into_iter()
        .filter(|line| line["fields"]["request_id"].as_str() == Some(request_id))
        .collect();
    assert_eq!(
        matching.len(),
        1,
        "请求 {request_id} 应恰好对应一条请求观测: {log}"
    );
    matching[0].clone()
}

// ─── AC-1：错误信封与脱敏 ────────────────────────────────────────────────────

/// AC-1 上游错误矩阵用例：(标签, 状态码, 上游 type, 上游 message, 上游 code, 期望 type, 期望 message)。
type UpstreamErrorCase<'a> = (
    &'a str,
    u16,
    &'a str,
    String,
    Option<&'a str>,
    &'a str,
    String,
);

/// 上游错误矩阵：状态码、message 原文、type 映射、code 保留、URL 遮蔽、零泄露。
#[tokio::test]
async fn ac1_upstream_errors_keep_openai_envelope_and_mask_urls() {
    let (up, base) = mock_upstream().await;
    let url_marker = marker();
    let cases: Vec<UpstreamErrorCase> = vec![
        (
            "upstream-400",
            400,
            "invalid_request_error",
            "bad request".to_string(),
            None,
            "invalid_request_error",
            "bad request".to_string(),
        ),
        (
            "upstream-401",
            401,
            "authentication_error",
            "invalid key".to_string(),
            None,
            "authentication_error",
            "invalid key".to_string(),
        ),
        (
            "upstream-403",
            403,
            "permission_error",
            "forbidden".to_string(),
            None,
            "permission_error",
            "forbidden".to_string(),
        ),
        (
            "upstream-404",
            404,
            "not_found_error",
            "no such model".to_string(),
            None,
            "not_found_error",
            "no such model".to_string(),
        ),
        (
            "upstream-429",
            429,
            "rate_limit_error",
            "slow down".to_string(),
            Some("429"),
            "rate_limit_error",
            "slow down".to_string(),
        ),
        (
            "upstream-500",
            500,
            "api_error",
            "boom".to_string(),
            None,
            "api_error",
            "boom".to_string(),
        ),
        (
            "upstream-529",
            529,
            "overloaded_error",
            "overloaded".to_string(),
            None,
            "server_error",
            "overloaded".to_string(),
        ),
        (
            "upstream-unknown-type",
            500,
            "brand_new_error",
            "mystery".to_string(),
            None,
            "api_error",
            "mystery".to_string(),
        ),
        (
            "upstream-url",
            500,
            "api_error",
            format!("failed at https://upstream.internal/{url_marker}/v1/messages"),
            None,
            "api_error",
            "failed at [redacted-url]".to_string(),
        ),
    ];
    for (tag, status, upstream_type, message, code, _, _) in &cases {
        let mut error = json!({
            "type": upstream_type,
            "message": message,
        });
        if let Some(code) = code {
            error["code"] = json!(code);
        }
        Mock::given(method("POST"))
            .and(path("/v1/messages"))
            .and(body_string_contains(*tag))
            .respond_with(
                ResponseTemplate::new(*status)
                    .set_body_json(json!({"type": "error", "error": error})),
            )
            .mount(&up)
            .await;
    }

    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, None, &[]).await;
    let header_marker = format!("client-header-{}", marker());

    let mut markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
        header_marker.clone(),
        url_marker.clone(),
    ];
    let mut posted = Vec::new();
    for (tag, status, _, _, code, expected_type, expected_message) in &cases {
        let body_marker = marker();
        markers.push(body_marker.clone());
        let body = json!({
            "model": "deepseek-chat",
            "messages": [{"role": "user", "content": format!("{tag} {body_marker}")}],
        })
        .to_string();
        let resp = post_path(
            &gw,
            &key,
            "/v1/chat/completions",
            &body,
            &[("x-api-key", header_marker.as_str())],
        )
        .await;
        assert_eq!(resp.status, *status, "tag={tag} body={}", resp.body);
        assert_eq!(resp.content_type, "application/json", "tag={tag}");
        assert!(!resp.request_id.is_empty(), "tag={tag} 必须带 x-request-id");
        let v = assert_openai_error(&resp.body);
        assert_eq!(v["error"]["message"], json!(expected_message), "tag={tag}");
        assert_eq!(v["error"]["type"], json!(expected_type), "tag={tag}");
        assert_eq!(v["error"]["param"], Value::Null, "tag={tag}");
        match code {
            Some(code) => assert_eq!(v["error"]["code"], json!(code), "tag={tag}"),
            None => assert_eq!(v["error"]["code"], Value::Null, "tag={tag}"),
        }
        assert!(!resp.body.contains("upstream.internal"), "tag={tag}");
        assert_no_markers(&resp.body, &markers, &format!("响应({tag})"));
        posted.push((resp, *status));
    }

    assert_eq!(
        up.received_requests().await.unwrap().len(),
        cases.len(),
        "每个上游错误场景都应到达上游一次"
    );
    settle().await;
    let log = read_log(&gw).await;
    assert_no_markers(&log, &markers, "日志");
    let facts = usage_facts(&log);
    for (resp, status) in &posted {
        let obs = observation_for(&log, &resp.request_id);
        assert_eq!(obs["fields"]["path"], json!("/v1/chat/completions"));
        assert_eq!(obs["fields"]["status"], json!(status));
        let fact = fact_for(&facts, &resp.request_id);
        assert_eq!(fact["status_code"], json!(status), "上游错误也要落事件");
        assert_eq!(fact["usage_state"], json!("not_captured"));
    }
}

/// 网关自身拒绝矩阵：401 / 400 / 404 / 429 / 502 / 503 都走同一 OpenAI 错误信封。
#[tokio::test]
async fn ac1_gateway_rejections_use_openai_envelope_and_redact_markers() {
    // 401 / 400 / 502 / 503：基础网关（无登记库）。
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, None, &[]).await;
    let mut markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
    ];

    // 401：错误令牌，不读 body、不碰上游。
    let wrong_token = format!("wrong-token-{}", marker());
    let body_marker = marker();
    markers.push(wrong_token.clone());
    let resp = post_path(
        &gw,
        &wrong_token,
        "/v1/chat/completions",
        &json!({
            "model": "deepseek-chat",
            "messages": [{"role": "user", "content": body_marker}],
        })
        .to_string(),
        &[],
    )
    .await;
    assert_eq!(resp.status, 401);
    assert!(!resp.request_id.is_empty());
    let v = assert_openai_error(&resp.body);
    assert_eq!(v["error"]["type"], json!("authentication_error"));
    assert_eq!(v["error"]["message"], json!("invalid gateway token"));
    assert_eq!(v["error"]["param"], Value::Null);
    assert_eq!(v["error"]["code"], Value::Null);
    assert_no_markers(&resp.body, &markers, "401 响应");

    // 400：非法 JSON / 缺 model / 空 messages / n != 1 / 非法 tool_choice。
    let mut invalid_cases: Vec<(String, Value, &str)> = Vec::new();
    let invalid_marker = marker();
    markers.push(invalid_marker.clone());
    invalid_cases.push((
        format!("not json at all {invalid_marker}"),
        Value::Null,
        "request body is not valid JSON",
    ));
    let missing_model_marker = marker();
    markers.push(missing_model_marker.clone());
    invalid_cases.push((
        json!({"messages": [{"role": "user", "content": missing_model_marker}]}).to_string(),
        json!("model"),
        "model is required",
    ));
    let empty_messages_marker = marker();
    markers.push(empty_messages_marker.clone());
    invalid_cases.push((
        json!({"model": "m", "messages": [], "custom_marker": empty_messages_marker}).to_string(),
        json!("messages"),
        "messages must not be empty",
    ));
    let n_marker = marker();
    markers.push(n_marker.clone());
    invalid_cases.push((
        json!({
            "model": "m",
            "n": 2,
            "messages": [{"role": "user", "content": n_marker}],
        })
        .to_string(),
        json!("n"),
        "n must be 1",
    ));
    let tool_choice_marker = marker();
    markers.push(tool_choice_marker.clone());
    invalid_cases.push((
        json!({
            "model": "m",
            "tool_choice": {"type": "custom"},
            "messages": [{"role": "user", "content": tool_choice_marker}],
        })
        .to_string(),
        json!("tool_choice"),
        "unsupported tool_choice",
    ));
    for (body, expected_param, expected_message) in &invalid_cases {
        let resp = post_path(&gw, &key, "/v1/chat/completions", body, &[]).await;
        assert_eq!(resp.status, 400, "body={body} resp={}", resp.body);
        assert!(!resp.request_id.is_empty());
        let v = assert_openai_error(&resp.body);
        assert_eq!(v["error"]["type"], json!("invalid_request_error"));
        assert_eq!(v["error"]["param"], *expected_param);
        assert_eq!(v["error"]["message"], json!(expected_message));
        assert_eq!(v["error"]["code"], Value::Null);
        assert_no_markers(&resp.body, &markers, "400 响应");
    }
    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "401 / 400 不得接触上游"
    );
    settle().await;
    let log = read_log(&gw).await;
    assert_no_markers(&log, &markers, "基础网关日志");
    assert_eq!(observations(&log).len(), 6, "401 + 5 个 400 各一条观测");

    // 502 / 503：上游不可达与熔断打开。
    let unreachable_key = format!("aigateway-vk-{}", marker());
    let (_db2, gw2) = spawn_with_key(
        &unreachable_key,
        "http://127.0.0.1:9",
        None,
        &[
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "300"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
        ],
    )
    .await;
    let mut unreachable_markers = vec![
        unreachable_key.clone(),
        gw2.upstream_key.clone(),
        gw2.gateway_token.clone(),
    ];
    let first_marker = marker();
    unreachable_markers.push(first_marker.clone());
    let first = post_path(
        &gw2,
        &unreachable_key,
        "/v1/chat/completions",
        &json!({
            "model": "deepseek-chat",
            "messages": [{"role": "user", "content": first_marker}],
        })
        .to_string(),
        &[],
    )
    .await;
    assert_eq!(first.status, 502, "body={}", first.body);
    assert!(!first.request_id.is_empty());
    let v = assert_openai_error(&first.body);
    assert_eq!(v["error"]["type"], json!("api_error"));
    assert_eq!(v["error"]["message"], json!("upstream unreachable"));
    assert_eq!(v["error"]["param"], Value::Null);
    assert_eq!(v["error"]["code"], Value::Null);
    assert_no_markers(&first.body, &unreachable_markers, "502 响应");

    let second_marker = marker();
    unreachable_markers.push(second_marker.clone());
    let second = post_path(
        &gw2,
        &unreachable_key,
        "/v1/chat/completions",
        &json!({
            "model": "deepseek-chat",
            "messages": [{"role": "user", "content": second_marker}],
        })
        .to_string(),
        &[],
    )
    .await;
    assert_eq!(second.status, 503, "body={}", second.body);
    assert!(!second.request_id.is_empty());
    let v = assert_openai_error(&second.body);
    assert_eq!(v["error"]["type"], json!("api_error"));
    assert_eq!(v["error"]["message"], json!("upstream circuit is open"));
    assert_eq!(v["error"]["param"], Value::Null);
    assert_eq!(v["error"]["code"], json!("circuit_open"));
    assert_no_markers(&second.body, &unreachable_markers, "503 响应");
    settle().await;
    let log2 = read_log(&gw2).await;
    assert_no_markers(&log2, &unreachable_markers, "不可达网关日志");
    let facts2 = usage_facts(&log2);
    assert_eq!(facts2.len(), 2, "502 与 503 各一条事件");
    assert_eq!(fact_for(&facts2, &first.request_id)["status_code"], 502);
    assert_eq!(fact_for(&facts2, &second.request_id)["status_code"], 503);
    assert_eq!(
        fact_for(&facts2, &second.request_id)["provider"],
        Value::Null
    );

    // 404 模型不可见 / 429 配额：同一登记库下按路径区分。
    let hidden_key = format!("aigateway-vk-{}", marker());
    let hidden_registry = build_registry(
        &base,
        &[("e-g2", "anthropic_messages", "g2")],
        &["hidden"],
        Some(("key", "k1", 0)),
    )
    .await;
    let (_db3, gw3) = spawn_with_key(
        &hidden_key,
        &base,
        Some(hidden_registry.path.as_path()),
        &[],
    )
    .await;
    let mut hidden_markers = vec![
        hidden_key.clone(),
        gw3.upstream_key.clone(),
        gw3.gateway_token.clone(),
    ];
    let hidden_body_marker = marker();
    hidden_markers.push(hidden_body_marker.clone());
    let not_found = post_path(
        &gw3,
        &hidden_key,
        "/v1/chat/completions",
        &json!({
            "model": "hidden",
            "messages": [{"role": "user", "content": hidden_body_marker}],
        })
        .to_string(),
        &[],
    )
    .await;
    assert_eq!(not_found.status, 404, "body={}", not_found.body);
    assert!(!not_found.request_id.is_empty());
    let v = assert_openai_error(&not_found.body);
    assert_eq!(v["error"]["type"], json!("not_found_error"));
    assert_eq!(v["error"]["message"], json!("model not found"));
    assert_eq!(v["error"]["param"], Value::Null);
    assert_eq!(v["error"]["code"], Value::Null);
    assert_no_markers(&not_found.body, &hidden_markers, "404 响应");

    let quota_body_marker = marker();
    hidden_markers.push(quota_body_marker.clone());
    let quota = post_path(
        &gw3,
        &hidden_key,
        "/v1/chat/completions",
        &json!({
            "model": "g2",
            "messages": [{"role": "user", "content": quota_body_marker}],
        })
        .to_string(),
        &[],
    )
    .await;
    assert_eq!(quota.status, 429, "body={}", quota.body);
    assert!(!quota.request_id.is_empty());
    let v = assert_openai_error(&quota.body);
    assert_eq!(v["error"]["type"], json!("rate_limit_error"));
    assert_eq!(v["error"]["message"], json!("quota exceeded"));
    assert_eq!(v["error"]["param"], Value::Null);
    assert_eq!(v["error"]["code"], json!("quota_exceeded"));
    assert_no_markers(&quota.body, &hidden_markers, "429 响应");
    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "404 / 429 不得接触上游"
    );
    settle().await;
    let log3 = read_log(&gw3).await;
    assert_no_markers(&log3, &hidden_markers, "登记库网关日志");
    assert_eq!(
        observation_for(&log3, &not_found.request_id)["fields"]["status"],
        404
    );
    assert_eq!(
        observation_for(&log3, &quota.request_id)["fields"]["status"],
        429
    );
}

// ─── AC-2：转换诊断的可关联性与零泄露 ────────────────────────────────────────

/// 非流式转换：稳定路径、别名、忽略字段、响应侧诊断与上游错误诊断均带 request_id。
#[tokio::test]
async fn ac2_chat_conversion_diagnostics_carry_request_id_and_never_leak() {
    let (up, base) = mock_upstream().await;
    let url_marker = marker();
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .and(body_string_contains("case-normal"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            ANTHROPIC_TEXT_REDACTED.as_bytes().to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .and(body_string_contains("case-upstream-error"))
        .respond_with(ResponseTemplate::new(500).set_body_json(json!({
            "type": "error",
            "error": {
                "type": "brand_new_error",
                "message": format!("boom at https://upstream.internal/{url_marker}/v1/messages"),
            }
        })))
        .mount(&up)
        .await;

    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, None, &[]).await;
    let query_marker = marker();
    let sys_a = marker();
    let sys_b = marker();
    let body_marker = marker();
    let desc_marker = marker();
    let format_marker = marker();
    let unknown_value_marker = marker();
    let header_marker = marker();
    let error_body_marker = marker();
    let error_format_marker = marker();
    let markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
        query_marker.clone(),
        sys_a.clone(),
        sys_b.clone(),
        body_marker.clone(),
        desc_marker.clone(),
        format_marker.clone(),
        unknown_value_marker.clone(),
        header_marker.clone(),
        error_body_marker.clone(),
        error_format_marker.clone(),
        url_marker.clone(),
    ];

    let normal_body = json!({
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": sys_a},
            {"role": "system", "content": sys_b},
            {"role": "user", "content": format!("case-normal {body_marker}")},
        ],
        "tools": [{
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": desc_marker,
                "strict": true,
            },
        }],
        "max_tokens": 64,
        "max_completion_tokens": 256,
        "response_format": {"type": "json_object", "note": format_marker},
        "seed": 42,
        "custom_flag": unknown_value_marker,
    })
    .to_string();
    let normal = post_path(
        &gw,
        &key,
        &format!("/v1/chat/completions?marker={query_marker}"),
        &normal_body,
        &[("x-client-secret", header_marker.as_str())],
    )
    .await;
    assert_eq!(normal.status, 200, "body={}", normal.body);
    assert!(!normal.request_id.is_empty());
    assert_eq!(normal.content_type, "application/json");
    let normal_json: Value = serde_json::from_str(&normal.body).expect("响应是 JSON");
    assert_eq!(normal_json["object"], json!("chat.completion"));
    assert_no_markers(&normal.body, &markers, "正常响应");
    for token in [
        "conversion_diagnostics",
        "request_rejected",
        "client_query_dropped",
        "system_merged",
        "redacted_thinking_dropped",
        "system[0]",
    ] {
        assert!(
            !normal.body.contains(token),
            "客户端响应不得包含内部诊断细节 {token}: {}",
            normal.body
        );
    }

    let error_body = json!({
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": format!("case-upstream-error {error_body_marker}")}],
        "response_format": {"type": "json_object", "note": error_format_marker},
    })
    .to_string();
    let errored = post_path(
        &gw,
        &key,
        "/v1/chat/completions",
        &error_body,
        &[("x-client-secret", header_marker.as_str())],
    )
    .await;
    assert_eq!(errored.status, 500, "body={}", errored.body);
    assert!(!errored.request_id.is_empty());
    let error_json = assert_openai_error(&errored.body);
    assert_eq!(error_json["error"]["type"], json!("api_error"));
    assert_eq!(
        error_json["error"]["message"],
        json!("boom at [redacted-url]")
    );
    assert_eq!(error_json["error"]["param"], Value::Null);
    assert_eq!(error_json["error"]["code"], Value::Null);
    assert_error_object_keys(&errored.body);
    for token in [
        "conversion_diagnostics",
        "request_rejected",
        "unmapped_error_type",
        "upstream_error_url_masked",
        "response_format_dropped",
        "upstream.internal",
    ] {
        assert!(
            !errored.body.contains(token),
            "客户端响应不得包含内部诊断细节 {token}: {}",
            errored.body
        );
    }
    assert_no_markers(&errored.body, &markers, "上游错误响应");

    settle().await;
    let log = read_log(&gw).await;
    assert_no_markers(&log, &markers, "日志");
    assert!(!log.contains("upstream.internal"), "上游 URL 不得进日志");
    let lines = conversion_diagnostics(&log);

    let normal_diags = diagnostics_with_request_id(&lines, &normal.request_id);
    assert_all_chat_diagnostics(&normal_diags, &normal.request_id);
    for (code, path, level) in [
        ("client_query_dropped", "query", "WARN"),
        ("system_merged", "messages[0].role", "INFO"),
        ("system_merged", "messages[1].role", "INFO"),
        ("tool_input_schema_completed", "tools[0].function", "INFO"),
        ("tool_strict_dropped", "tools[0].function.strict", "WARN"),
        ("max_tokens_alias_used", "max_tokens", "INFO"),
        ("response_format_dropped", "response_format", "WARN"),
        ("seed_dropped", "seed", "WARN"),
        ("unknown_parameter", "custom_flag", "WARN"),
        ("redacted_thinking_dropped", "content[0]", "WARN"),
    ] {
        let line = has_diagnostic(&normal_diags, code, path)
            .unwrap_or_else(|| panic!("缺少诊断 {code}@{path}: {normal_diags:?}"));
        assert_eq!(line["level"], json!(level), "诊断 {code}@{path} 级别错误");
    }
    let obs = observation_for(&log, &normal.request_id);
    assert_eq!(obs["fields"]["path"], json!("/v1/chat/completions"));
    assert_eq!(obs["fields"]["status"], 200);
    let facts = usage_facts(&log);
    let normal_fact = fact_for(&facts, &normal.request_id);
    assert_eq!(normal_fact["status_code"], 200);
    assert_eq!(normal_fact["usage_state"], "captured");
    assert_eq!(normal_fact["tokens_in"], 10);
    assert_eq!(normal_fact["tokens_out"], 7);

    let error_diags = diagnostics_with_request_id(&lines, &errored.request_id);
    assert_all_chat_diagnostics(&error_diags, &errored.request_id);
    for (code, path, level) in [
        ("response_format_dropped", "response_format", "WARN"),
        ("upstream_error_url_masked", "error.message", "INFO"),
        ("unmapped_error_type", "error.type", "WARN"),
    ] {
        let line = has_diagnostic(&error_diags, code, path)
            .unwrap_or_else(|| panic!("缺少诊断 {code}@{path}: {error_diags:?}"));
        assert_eq!(line["level"], json!(level), "诊断 {code}@{path} 级别错误");
    }
    let error_obs = observation_for(&log, &errored.request_id);
    assert_eq!(error_obs["fields"]["status"], 500);
    let error_fact = fact_for(&facts, &errored.request_id);
    assert_eq!(error_fact["status_code"], 500);
    assert_eq!(error_fact["usage_state"], "not_captured");

    // 所有诊断都必须属于这两个请求之一，且没有任何一条漏带 request_id。
    let known: BTreeSet<&str> = [normal.request_id.as_str(), errored.request_id.as_str()]
        .into_iter()
        .collect();
    for line in &lines {
        let rid = diagnostic_fields(line)
            .get("request_id")
            .and_then(Value::as_str)
            .unwrap_or_else(|| panic!("Chat 诊断必须带 request_id: {line}"));
        assert!(known.contains(rid), "出现不属于请求集合的诊断: {line}");
    }
}

/// 请求校验拒绝：400 落 `request_rejected` 诊断，路径指向出错字段，且不泄露请求内容。
#[tokio::test]
async fn ac2_chat_validation_rejections_emit_request_rejected_with_field_paths() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, None, &[]).await;

    // (请求体, 期望 param, 期望 message, 期望诊断 path, 随机标记)
    struct Case {
        tag: &'static str,
        body: String,
        param: Value,
        message: &'static str,
        path: &'static str,
        marker: String,
    }
    // 每个用例把随机标记写进请求内容，后面核对日志与响应都没有它。
    let invalid_json_marker = marker();
    let non_object_marker = marker();
    let missing_model_marker = marker();
    let model_type_marker = marker();
    let empty_messages_marker = marker();
    let n_marker = marker();
    let tool_choice_marker = marker();
    let role_marker = marker();
    let multimodal_marker = marker();
    let schema_marker = marker();
    let cases = vec![
        Case {
            tag: "invalid-json",
            body: format!("not json at all {invalid_json_marker}"),
            param: Value::Null,
            message: "request body is not valid JSON",
            path: "body",
            marker: invalid_json_marker,
        },
        Case {
            tag: "non-object",
            body: format!("[\"{non_object_marker}\"]"),
            param: Value::Null,
            message: "request body must be a JSON object",
            path: "body",
            marker: non_object_marker,
        },
        Case {
            tag: "missing-model",
            body: json!({"messages": [{"role": "user", "content": missing_model_marker}]})
                .to_string(),
            param: json!("model"),
            message: "model is required",
            path: "model",
            marker: missing_model_marker,
        },
        Case {
            tag: "model-not-string",
            body: json!({"model": 42, "messages": [{"role": "user", "content": model_type_marker}]})
                .to_string(),
            param: json!("model"),
            message: "model must be a string",
            path: "model",
            marker: model_type_marker,
        },
        Case {
            tag: "empty-messages",
            body: json!({"model": "m", "messages": [], "custom_marker": empty_messages_marker})
                .to_string(),
            param: json!("messages"),
            message: "messages must not be empty",
            path: "messages",
            marker: empty_messages_marker,
        },
        Case {
            tag: "n-not-one",
            body: json!({
                "model": "m",
                "n": 2,
                "messages": [{"role": "user", "content": n_marker}],
            })
            .to_string(),
            param: json!("n"),
            message: "n must be 1",
            path: "n",
            marker: n_marker,
        },
        Case {
            tag: "bad-tool-choice",
            body: json!({
                "model": "m",
                "tool_choice": {"type": "custom"},
                "messages": [{"role": "user", "content": tool_choice_marker}],
            })
            .to_string(),
            param: json!("tool_choice"),
            message: "unsupported tool_choice",
            path: "tool_choice",
            marker: tool_choice_marker,
        },
        Case {
            tag: "unknown-role",
            body: json!({
                "model": "m",
                "messages": [{"role": "wizard", "content": role_marker}],
            })
            .to_string(),
            param: Value::Null,
            message: "unsupported message role",
            path: "messages",
            marker: role_marker,
        },
        Case {
            tag: "multimodal",
            body: json!({
                "model": "m",
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": multimodal_marker},
                        {"type": "image_url", "image_url": {"url": format!("https://example.invalid/{multimodal_marker}.png")}},
                    ],
                }],
            })
            .to_string(),
            param: Value::Null,
            message: "multimodal content blocks are not supported",
            path: "messages",
            marker: multimodal_marker,
        },
        Case {
            tag: "schema-mismatch",
            body: json!({"model": "m", "messages": format!("not-an-array-{schema_marker}")})
                .to_string(),
            param: Value::Null,
            message: "request body does not match the OpenAI chat completions schema",
            path: "body",
            marker: schema_marker,
        },
    ];

    let mut markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
    ];
    for case in &cases {
        markers.push(case.marker.clone());
    }

    let mut rids = Vec::new();
    for case in &cases {
        let resp = post_path(&gw, &key, "/v1/chat/completions", &case.body, &[]).await;
        assert_eq!(
            resp.status, 400,
            "tag={} body={} resp={}",
            case.tag, case.body, resp.body
        );
        assert!(
            !resp.request_id.is_empty(),
            "tag={} 400 必须带 x-request-id",
            case.tag
        );
        let v = assert_openai_error(&resp.body);
        assert_eq!(
            v["error"]["type"],
            json!("invalid_request_error"),
            "tag={}",
            case.tag
        );
        assert_eq!(v["error"]["param"], case.param, "tag={}", case.tag);
        assert_eq!(
            v["error"]["message"],
            json!(case.message),
            "tag={}",
            case.tag
        );
        assert_eq!(v["error"]["code"], Value::Null, "tag={}", case.tag);
        assert_error_object_keys(&resp.body);
        for token in [
            "request_rejected",
            "conversion_diagnostics",
            "source_format",
            "target_format",
            "openai.chat_completions",
            "anthropic.messages",
        ] {
            assert!(
                !resp.body.contains(token),
                "tag={} 响应不得暴露诊断细节 {token}: {}",
                case.tag,
                resp.body
            );
        }
        assert_no_markers(&resp.body, &markers, &format!("响应({})", case.tag));
        rids.push(resp.request_id);
    }

    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "校验拒绝不得接触上游"
    );
    settle().await;
    let log = read_log(&gw).await;
    assert_no_markers(&log, &markers, "日志");
    let lines = conversion_diagnostics(&log);
    for (case, rid) in cases.iter().zip(rids.iter()) {
        let diags = diagnostics_with_request_id(&lines, rid);
        assert_eq!(
            diags.len(),
            1,
            "tag={} 每个被拒请求恰一条诊断: {diags:?}",
            case.tag
        );
        assert_chat_diagnostic_shape(diags[0], rid);
        let fields = diagnostic_fields(diags[0]);
        assert_eq!(
            fields["code"],
            json!("request_rejected"),
            "tag={}",
            case.tag
        );
        assert_eq!(fields["path"], json!(case.path), "tag={}", case.tag);
        assert_eq!(diags[0]["level"], json!("ERROR"), "tag={}", case.tag);
        let obs = observation_for(&log, rid);
        assert_eq!(obs["fields"]["status"], 400, "tag={}", case.tag);
        assert_eq!(obs["fields"]["path"], json!("/v1/chat/completions"));
    }
    assert!(
        usage_facts(&log).is_empty(),
        "校验阶段拒绝尚未得到模型，不得落用量事件"
    );
}

/// 转换阶段拒绝：保留既有诊断代码与路径，带 request_id，客户端不暴露诊断。
#[tokio::test]
async fn ac2_chat_conversion_rejections_carry_request_id_and_hide_internals() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, None, &[]).await;

    let args_marker = marker();
    let call_id_marker = marker();
    let tool_choice_marker = marker();
    let cases: [(&str, String, Value, &str, &str, &str, &str); 3] = [
        (
            "tool-arguments-invalid",
            json!({
                "model": "deepseek-chat",
                "messages": [{
                    "role": "assistant",
                    "content": null,
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "f", "arguments": format!("not-json-{args_marker}")},
                    }],
                }],
            })
            .to_string(),
            Value::Null,
            "tool call arguments must be a JSON object",
            "tool_arguments_invalid",
            "messages[0].tool_calls[0].function.arguments",
            "WARN",
        ),
        (
            "tool-call-id-missing",
            json!({
                "model": "deepseek-chat",
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "tool", "content": format!("result-{call_id_marker}")},
                ],
            })
            .to_string(),
            Value::Null,
            "tool_call_id is required for tool messages",
            "tool_call_id_missing",
            "messages[1].tool_call_id",
            "WARN",
        ),
        (
            "tool-choice-requires-tools",
            json!({
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": format!("hi-{tool_choice_marker}")}],
                "tool_choice": "required",
            })
            .to_string(),
            Value::Null,
            "tool_choice requires tools",
            "tool_choice_requires_tools",
            "tool_choice",
            "WARN",
        ),
    ];
    let markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
        args_marker.clone(),
        call_id_marker.clone(),
        tool_choice_marker.clone(),
    ];
    let mut rids = Vec::new();
    for (tag, body, param, message, code, path, level) in &cases {
        let resp = post_path(&gw, &key, "/v1/chat/completions", body, &[]).await;
        assert_eq!(resp.status, 400, "tag={tag} body={}", resp.body);
        assert!(!resp.request_id.is_empty(), "tag={tag}");
        let v = assert_openai_error(&resp.body);
        assert_eq!(v["error"]["type"], json!("invalid_request_error"));
        assert_eq!(v["error"]["param"], *param, "tag={tag}");
        assert_eq!(v["error"]["message"], json!(message), "tag={tag}");
        assert_eq!(v["error"]["code"], Value::Null, "tag={tag}");
        assert_error_object_keys(&resp.body);
        for token in [
            code,
            "conversion_diagnostics",
            "source_format",
            "target_format",
            "openai.chat_completions",
            "anthropic.messages",
        ] {
            assert!(
                !resp.body.contains(token),
                "tag={tag} 响应不得暴露诊断细节 {token}: {}",
                resp.body
            );
        }
        assert_no_markers(&resp.body, &markers, &format!("响应({tag})"));
        rids.push((resp.request_id, *code, *path, *level));
    }

    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "转换阶段拒绝不得接触上游"
    );
    settle().await;
    let log = read_log(&gw).await;
    assert_no_markers(&log, &markers, "日志");
    let lines = conversion_diagnostics(&log);
    let facts = usage_facts(&log);
    for (rid, code, path, level) in &rids {
        let diags = diagnostics_with_request_id(&lines, rid);
        assert_eq!(diags.len(), 1, "请求 {rid} 恰一条转换诊断: {diags:?}");
        assert_chat_diagnostic_shape(diags[0], rid);
        let fields = diagnostic_fields(diags[0]);
        assert_eq!(fields["code"], json!(code));
        assert_eq!(fields["path"], json!(path));
        assert_eq!(diags[0]["level"], json!(level));
        let obs = observation_for(&log, rid);
        assert_eq!(obs["fields"]["status"], 400);
        let fact = fact_for(&facts, rid);
        assert_eq!(fact["status_code"], 400);
        assert_eq!(fact["usage_state"], "not_captured");
        assert_eq!(fact["tokens_in"], Value::Null);
        assert_eq!(fact["tokens_out"], Value::Null);
    }
}

/// 流式：请求侧与响应侧诊断都带 request_id，流失败诊断与错误帧零泄露。
#[tokio::test]
async fn ac2_chat_stream_diagnostics_carry_request_id_and_never_leak() {
    let (up, base) = mock_upstream().await;
    let url_marker = marker();
    let stream_ok = concat!(
        "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"model\":\"deepseek-chat\",\"usage\":{\"input_tokens\":10}}}\n\n",
        "event: mystery\ndata: {\"type\":\"mystery\"}\n\n",
        "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
        "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\n",
        "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
        "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":7}}\n\n",
        "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
    );
    let stream_error = format!(
        "event: message_start\ndata: {{\"type\":\"message_start\",\"message\":{{\"id\":\"msg_1\",\"model\":\"deepseek-chat\",\"usage\":{{\"input_tokens\":10}}}}}}\n\n\
         event: error\ndata: {{\"type\":\"error\",\"error\":{{\"type\":\"brand_new_error\",\"message\":\"boom at https://upstream.internal/{url_marker}/v1/messages\"}}}}\n\n"
    );
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .and(body_string_contains("case-stream-ok"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(stream_ok.as_bytes().to_vec(), "text/event-stream"),
        )
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .and(body_string_contains("case-stream-error"))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(stream_error.into_bytes(), "text/event-stream"),
        )
        .mount(&up)
        .await;

    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, None, &[]).await;
    let query_marker = marker();
    let body_ok_marker = marker();
    let body_err_marker = marker();
    let format_marker = marker();
    let header_marker = marker();
    let markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
        query_marker.clone(),
        body_ok_marker.clone(),
        body_err_marker.clone(),
        format_marker.clone(),
        header_marker.clone(),
        url_marker.clone(),
    ];

    let ok_body = json!({
        "model": "deepseek-chat",
        "stream": true,
        "messages": [{"role": "user", "content": format!("case-stream-ok {body_ok_marker}")}],
        "logprobs": true,
        "response_format": {"type": "json_object", "note": format_marker},
    })
    .to_string();
    let ok = post_path(
        &gw,
        &key,
        &format!("/v1/chat/completions?marker={query_marker}"),
        &ok_body,
        &[("x-client-secret", header_marker.as_str())],
    )
    .await;
    assert_eq!(ok.status, 200, "body={}", ok.body);
    assert!(ok.content_type.starts_with("text/event-stream"));
    assert!(ok.body.contains("data: [DONE]"), "正常流以 [DONE] 收尾");
    assert!(!ok.request_id.is_empty());
    assert_no_markers(&ok.body, &markers, "正常流");
    for token in [
        "conversion_diagnostics",
        "unknown_event",
        "logprobs_dropped",
        "response_format_dropped",
        "client_query_dropped",
    ] {
        assert!(
            !ok.body.contains(token),
            "流响应不得包含内部诊断细节 {token}: {}",
            ok.body
        );
    }

    let err_body = json!({
        "model": "deepseek-chat",
        "stream": true,
        "messages": [{"role": "user", "content": format!("case-stream-error {body_err_marker}")}],
        "response_format": {"type": "json_object", "note": format_marker},
    })
    .to_string();
    let failed = post_path(
        &gw,
        &key,
        "/v1/chat/completions",
        &err_body,
        &[("x-client-secret", header_marker.as_str())],
    )
    .await;
    assert_eq!(failed.status, 200, "body={}", failed.body);
    assert!(failed.content_type.starts_with("text/event-stream"));
    assert!(!failed.request_id.is_empty());
    assert!(
        !failed.body.contains("data: [DONE]"),
        "失败流不得补 [DONE]: {}",
        failed.body
    );
    assert!(
        failed.body.contains("data: {\"error\""),
        "流失败应写一帧错误信封: {}",
        failed.body
    );
    assert!(
        failed.body.contains("boom at [redacted-url]"),
        "流错误消息应遮蔽 URL: {}",
        failed.body
    );
    assert!(!failed.body.contains("upstream.internal"));
    assert_no_markers(&failed.body, &markers, "失败流");
    for token in [
        "conversion_diagnostics",
        "upstream_stream_error",
        "upstream_error_url_masked",
        "unmapped_error_type",
        "response_format_dropped",
    ] {
        assert!(
            !failed.body.contains(token),
            "流响应不得包含内部诊断细节 {token}: {}",
            failed.body
        );
    }

    settle().await;
    let log = read_log(&gw).await;
    assert_no_markers(&log, &markers, "日志");
    assert!(!log.contains("upstream.internal"), "上游 URL 不得进日志");
    let lines = conversion_diagnostics(&log);

    let ok_diags = diagnostics_with_request_id(&lines, &ok.request_id);
    assert_all_chat_diagnostics(&ok_diags, &ok.request_id);
    for (code, path, level) in [
        ("client_query_dropped", "query", "WARN"),
        ("logprobs_dropped", "logprobs", "WARN"),
        ("response_format_dropped", "response_format", "WARN"),
        ("unknown_event", "event", "WARN"),
    ] {
        let line = has_diagnostic(&ok_diags, code, path)
            .unwrap_or_else(|| panic!("缺少诊断 {code}@{path}: {ok_diags:?}"));
        assert_eq!(line["level"], json!(level), "诊断 {code}@{path} 级别错误");
    }
    let ok_obs = observation_for(&log, &ok.request_id);
    assert_eq!(ok_obs["fields"]["stream"], json!(true));
    assert_eq!(ok_obs["fields"]["status"], 200);
    let facts = usage_facts(&log);
    let ok_fact = fact_for(&facts, &ok.request_id);
    assert_eq!(ok_fact["status_code"], 200);
    assert_eq!(ok_fact["usage_state"], "captured");
    assert_eq!(ok_fact["tokens_in"], 10);
    assert_eq!(ok_fact["tokens_out"], 7);

    let err_diags = diagnostics_with_request_id(&lines, &failed.request_id);
    assert_all_chat_diagnostics(&err_diags, &failed.request_id);
    for (code, path, level) in [
        ("response_format_dropped", "response_format", "WARN"),
        ("upstream_stream_error", "error.type", "ERROR"),
        ("upstream_error_url_masked", "error.message", "INFO"),
        ("unmapped_error_type", "error.type", "WARN"),
    ] {
        let line = has_diagnostic(&err_diags, code, path)
            .unwrap_or_else(|| panic!("缺少诊断 {code}@{path}: {err_diags:?}"));
        assert_eq!(line["level"], json!(level), "诊断 {code}@{path} 级别错误");
    }
    let err_obs = observation_for(&log, &failed.request_id);
    assert_eq!(err_obs["fields"]["stream"], json!(true));
    assert_eq!(err_obs["fields"]["status"], 200);
    let err_fact = fact_for(&facts, &failed.request_id);
    assert_eq!(err_fact["status_code"], 200);
    assert_eq!(err_fact["usage_state"], "not_captured");
    assert_eq!(err_fact["tokens_in"], Value::Null);
    assert_eq!(err_fact["tokens_out"], Value::Null);

    let known: BTreeSet<&str> = [ok.request_id.as_str(), failed.request_id.as_str()]
        .into_iter()
        .collect();
    for line in &lines {
        let rid = diagnostic_fields(line)
            .get("request_id")
            .and_then(Value::as_str)
            .unwrap_or_else(|| panic!("Chat 流式诊断必须带 request_id: {line}"));
        assert!(known.contains(rid), "出现不属于请求集合的诊断: {line}");
    }
}

// ─── AC-3：用量事件口径 ──────────────────────────────────────────────────────

fn assert_same_usage_fields(a: &Value, b: &Value, context: &str) {
    for field in [
        "status_code",
        "usage_state",
        "tokens_in",
        "tokens_out",
        "cached_tokens",
        "model",
        "provider",
        "tenant_id",
        "virtual_key_id",
        "org_id",
    ] {
        assert_eq!(
            a[field], b[field],
            "{context}：Chat 与直通的用量字段 {field} 口径不一致"
        );
    }
}

/// 成功、上游 5xx 与流式失败：Chat 入口与 `/v1/messages` 直通都各落一条口径一致的用量事件。
#[tokio::test]
async fn ac3_chat_usage_facts_match_passthrough_for_success_upstream_error_and_stream_failure() {
    // 1) 成功（非流式）。
    {
        let (up, base) = mock_upstream().await;
        Mock::given(method("POST"))
            .and(path("/v1/messages"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_raw(ANTHROPIC_TEXT.as_bytes().to_vec(), "application/json"),
            )
            .mount(&up)
            .await;
        let registry =
            build_registry(&base, &[("e-g2", "anthropic_messages", "g2")], &[], None).await;
        let key = format!("aigateway-vk-{}", marker());
        let (_db, gw) = spawn_with_key(&key, &base, Some(registry.path.as_path()), &[]).await;
        let chat_marker = marker();
        let messages_marker = marker();
        let markers = vec![
            key.clone(),
            gw.upstream_key.clone(),
            gw.gateway_token.clone(),
            chat_marker.clone(),
            messages_marker.clone(),
        ];

        let chat = post_path(
            &gw,
            &key,
            "/v1/chat/completions",
            &json!({
                "model": "g2",
                "messages": [{"role": "user", "content": chat_marker}],
            })
            .to_string(),
            &[],
        )
        .await;
        assert_eq!(chat.status, 200, "body={}", chat.body);
        let messages = post_path(
            &gw,
            &key,
            "/v1/messages",
            &json!({
                "model": "g2",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": messages_marker}],
            })
            .to_string(),
            &[],
        )
        .await;
        assert_eq!(messages.status, 200, "body={}", messages.body);

        settle().await;
        let log = read_log(&gw).await;
        assert_no_markers(&log, &markers, "成功场景日志");
        let facts = usage_facts(&log);
        assert_eq!(facts.len(), 2, "两条请求各一条用量事件");
        let chat_fact = fact_for(&facts, &chat.request_id);
        let messages_fact = fact_for(&facts, &messages.request_id);
        for (fact, status) in [(chat_fact, 200), (messages_fact, 200)] {
            assert_eq!(fact["status_code"], json!(status));
            assert_eq!(fact["usage_state"], "captured");
            assert_eq!(fact["tokens_in"], 10);
            assert_eq!(fact["tokens_out"], 7);
            assert_eq!(fact["model"], "deepseek-chat");
            assert_eq!(fact["provider"], "127.0.0.1");
            assert_eq!(fact["tenant_id"], "t1");
        }
        assert_same_usage_fields(chat_fact, messages_fact, "成功场景");
        assert_eq!(
            observation_for(&log, &chat.request_id)["fields"]["status"],
            200
        );
        assert_eq!(
            observation_for(&log, &messages.request_id)["fields"]["path"],
            json!("/v1/messages")
        );
    }

    // 2) 上游 5xx（非流式）。
    {
        let (up, base) = mock_upstream().await;
        Mock::given(method("POST"))
            .and(path("/v1/messages"))
            .respond_with(ResponseTemplate::new(500).set_body_json(json!({
                "type": "error",
                "error": {"type": "api_error", "message": "upstream boom"},
            })))
            .mount(&up)
            .await;
        let registry =
            build_registry(&base, &[("e-g2", "anthropic_messages", "g2")], &[], None).await;
        let key = format!("aigateway-vk-{}", marker());
        let (_db, gw) = spawn_with_key(&key, &base, Some(registry.path.as_path()), &[]).await;
        let chat_marker = marker();
        let messages_marker = marker();
        let markers = vec![chat_marker.clone(), messages_marker.clone()];

        let chat = post_path(
            &gw,
            &key,
            "/v1/chat/completions",
            &json!({
                "model": "g2",
                "messages": [{"role": "user", "content": chat_marker}],
            })
            .to_string(),
            &[],
        )
        .await;
        assert_eq!(chat.status, 500);
        let messages = post_path(
            &gw,
            &key,
            "/v1/messages",
            &json!({
                "model": "g2",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": messages_marker}],
            })
            .to_string(),
            &[],
        )
        .await;
        assert_eq!(messages.status, 500);

        settle().await;
        let log = read_log(&gw).await;
        assert_no_markers(&log, &markers, "上游错误场景日志");
        let facts = usage_facts(&log);
        assert_eq!(facts.len(), 2);
        let chat_fact = fact_for(&facts, &chat.request_id);
        let messages_fact = fact_for(&facts, &messages.request_id);
        for fact in [chat_fact, messages_fact] {
            assert_eq!(fact["status_code"], 500);
            assert_eq!(fact["usage_state"], "not_captured");
            assert_eq!(fact["tokens_in"], Value::Null);
            assert_eq!(fact["tokens_out"], Value::Null);
            assert_eq!(fact["model"], "g2");
            assert_eq!(fact["provider"], "127.0.0.1");
        }
        assert_same_usage_fields(chat_fact, messages_fact, "上游错误场景");
    }

    // 3) 流式失败（上游流内 error 事件，未给 output_tokens）。
    {
        let (up, base) = mock_upstream().await;
        let stream_error = concat!(
            "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"model\":\"deepseek-chat\",\"usage\":{\"input_tokens\":10}}}\n\n",
            "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":\"upstream exploded\"}}\n\n",
        );
        Mock::given(method("POST"))
            .and(path("/v1/messages"))
            .and(body_string_contains("\"stream\":true"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_raw(stream_error.as_bytes().to_vec(), "text/event-stream"),
            )
            .mount(&up)
            .await;
        let registry =
            build_registry(&base, &[("e-g2", "anthropic_messages", "g2")], &[], None).await;
        let key = format!("aigateway-vk-{}", marker());
        let (_db, gw) = spawn_with_key(&key, &base, Some(registry.path.as_path()), &[]).await;
        let chat_marker = marker();
        let messages_marker = marker();
        let markers = vec![chat_marker.clone(), messages_marker.clone()];

        let chat = post_path(
            &gw,
            &key,
            "/v1/chat/completions",
            &json!({
                "model": "g2",
                "stream": true,
                "messages": [{"role": "user", "content": chat_marker}],
            })
            .to_string(),
            &[],
        )
        .await;
        assert_eq!(chat.status, 200, "body={}", chat.body);
        assert!(chat.content_type.starts_with("text/event-stream"));
        let messages = post_path(
            &gw,
            &key,
            "/v1/messages",
            &json!({
                "model": "g2",
                "max_tokens": 16,
                "stream": true,
                "messages": [{"role": "user", "content": messages_marker}],
            })
            .to_string(),
            &[],
        )
        .await;
        assert_eq!(messages.status, 200, "body={}", messages.body);

        settle().await;
        let log = read_log(&gw).await;
        assert_no_markers(&log, &markers, "流失败场景日志");
        let facts = usage_facts(&log);
        assert_eq!(facts.len(), 2);
        let chat_fact = fact_for(&facts, &chat.request_id);
        let messages_fact = fact_for(&facts, &messages.request_id);
        for fact in [chat_fact, messages_fact] {
            assert_eq!(fact["status_code"], 200);
            assert_eq!(fact["usage_state"], "not_captured");
            assert_eq!(fact["tokens_in"], Value::Null);
            assert_eq!(fact["tokens_out"], Value::Null);
            assert_eq!(fact["model"], "deepseek-chat");
            assert_eq!(fact["provider"], "127.0.0.1");
        }
        assert_same_usage_fields(chat_fact, messages_fact, "流失败场景");
    }
}

/// 上游不可达 502 与熔断 503：两个入口都落失败事件且口径一致。
#[tokio::test]
async fn ac3_chat_usage_facts_match_passthrough_for_unreachable_and_circuit_open() {
    // 上游不可达（502）。
    {
        let key = format!("aigateway-vk-{}", marker());
        let (_db, gw) = spawn_with_key(
            &key,
            "http://127.0.0.1:9",
            None,
            &[
                ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "300"),
                ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "500"),
                ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ],
        )
        .await;
        let chat_marker = marker();
        let messages_marker = marker();
        let markers = vec![
            key.clone(),
            gw.upstream_key.clone(),
            gw.gateway_token.clone(),
            chat_marker.clone(),
            messages_marker.clone(),
        ];
        let chat = post_path(
            &gw,
            &key,
            "/v1/chat/completions",
            &json!({
                "model": "g2",
                "messages": [{"role": "user", "content": chat_marker}],
            })
            .to_string(),
            &[],
        )
        .await;
        assert_eq!(chat.status, 502, "body={}", chat.body);
        let messages = post_path(
            &gw,
            &key,
            "/v1/messages",
            &json!({
                "model": "g2",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": messages_marker}],
            })
            .to_string(),
            &[],
        )
        .await;
        assert_eq!(messages.status, 502, "body={}", messages.body);

        settle().await;
        let log = read_log(&gw).await;
        assert_no_markers(&log, &markers, "502 场景日志");
        let facts = usage_facts(&log);
        assert_eq!(facts.len(), 2);
        let chat_fact = fact_for(&facts, &chat.request_id);
        let messages_fact = fact_for(&facts, &messages.request_id);
        for fact in [chat_fact, messages_fact] {
            assert_eq!(fact["status_code"], 502);
            assert_eq!(fact["usage_state"], "not_captured");
            assert_eq!(fact["tokens_in"], Value::Null);
            assert_eq!(fact["tokens_out"], Value::Null);
            assert_eq!(fact["provider"], Value::Null);
            assert_eq!(fact["model"], "g2");
        }
        assert_same_usage_fields(chat_fact, messages_fact, "502 场景");
    }

    // 熔断打开（503）：每个入口各自先打一次 502 开闸，再打一次拿 503。
    let extra = [
        ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "300"),
        ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "500"),
        ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
    ];
    let key_chat = format!("aigateway-vk-{}", marker());
    let (_db_chat, gw_chat) = spawn_with_key(&key_chat, "http://127.0.0.1:9", None, &extra).await;
    let chat_body = |m: &str| {
        json!({
            "model": "g2",
            "messages": [{"role": "user", "content": m}],
        })
        .to_string()
    };
    let chat_first = post_path(
        &gw_chat,
        &key_chat,
        "/v1/chat/completions",
        &chat_body(&marker()),
        &[],
    )
    .await;
    assert_eq!(chat_first.status, 502);
    let chat_second = post_path(
        &gw_chat,
        &key_chat,
        "/v1/chat/completions",
        &chat_body(&marker()),
        &[],
    )
    .await;
    assert_eq!(chat_second.status, 503, "body={}", chat_second.body);
    settle().await;
    let chat_log = read_log(&gw_chat).await;
    let chat_facts = usage_facts(&chat_log);
    assert_eq!(chat_facts.len(), 2);
    let chat_503 = fact_for(&chat_facts, &chat_second.request_id);

    let key_messages = format!("aigateway-vk-{}", marker());
    let (_db_messages, gw_messages) =
        spawn_with_key(&key_messages, "http://127.0.0.1:9", None, &extra).await;
    let messages_body = |m: &str| {
        json!({
            "model": "g2",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": m}],
        })
        .to_string()
    };
    let messages_first = post_path(
        &gw_messages,
        &key_messages,
        "/v1/messages",
        &messages_body(&marker()),
        &[],
    )
    .await;
    assert_eq!(messages_first.status, 502);
    let messages_second = post_path(
        &gw_messages,
        &key_messages,
        "/v1/messages",
        &messages_body(&marker()),
        &[],
    )
    .await;
    assert_eq!(messages_second.status, 503, "body={}", messages_second.body);
    settle().await;
    let messages_log = read_log(&gw_messages).await;
    let messages_facts = usage_facts(&messages_log);
    assert_eq!(messages_facts.len(), 2);
    let messages_503 = fact_for(&messages_facts, &messages_second.request_id);

    for fact in [chat_503, messages_503] {
        assert_eq!(fact["status_code"], 503);
        assert_eq!(fact["usage_state"], "not_captured");
        assert_eq!(fact["tokens_in"], Value::Null);
        assert_eq!(fact["tokens_out"], Value::Null);
        assert_eq!(fact["provider"], Value::Null);
        assert_eq!(fact["model"], "g2");
    }
    assert_same_usage_fields(chat_503, messages_503, "503 场景");
}

/// 静态令牌模式：两个入口都零用量事件，但各有一条请求观测，且日志不泄露敏感材料。
#[tokio::test]
async fn ac3_static_token_mode_emits_no_usage_fact_but_keeps_observation() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_TEXT.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    // 不配 GATEWAY_KEYS_STORE → 静态 token 模式（没有身份）。
    let gw = spawn_gateway(&base, &[]).await;
    let chat_marker = marker();
    let messages_marker = marker();
    let markers = vec![
        gw.gateway_token.clone(),
        gw.upstream_key.clone(),
        chat_marker.clone(),
        messages_marker.clone(),
    ];

    let chat = post_path(
        &gw,
        &gw.gateway_token,
        "/v1/chat/completions",
        &json!({
            "model": "g2",
            "messages": [{"role": "user", "content": chat_marker}],
        })
        .to_string(),
        &[],
    )
    .await;
    assert_eq!(chat.status, 200, "body={}", chat.body);
    let messages = post_path(
        &gw,
        &gw.gateway_token,
        "/v1/messages",
        &json!({
            "model": "g2",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": messages_marker}],
        })
        .to_string(),
        &[],
    )
    .await;
    assert_eq!(messages.status, 200, "body={}", messages.body);

    settle().await;
    let log = read_log(&gw).await;
    assert_no_markers(&log, &markers, "静态令牌日志");
    assert!(
        usage_facts(&log).is_empty(),
        "静态令牌模式不得落 UsageFact: {}",
        log
    );
    let mut paths: HashMap<String, Value> = HashMap::new();
    for response_id in [&chat.request_id, &messages.request_id] {
        let obs = observation_for(&log, response_id);
        assert_eq!(obs["fields"]["status"], 200);
        paths.insert(response_id.clone(), obs["fields"]["path"].clone());
    }
    assert_eq!(
        paths.get(&chat.request_id),
        Some(&json!("/v1/chat/completions"))
    );
    assert_eq!(
        paths.get(&messages.request_id),
        Some(&json!("/v1/messages"))
    );
}
