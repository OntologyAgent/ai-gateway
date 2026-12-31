//! #314 试运行场（Playground）浏览器直连验收相关的网关协议边界：
//!
//! - 无效/已吊销虚拟密钥在三条入口（Anthropic Messages / OpenAI Chat / OpenAI Responses）
//!   与 `/v1/models` 上返回入口协议形状的 401，且不泄露内部信息、不接触上游；
//! - 不可见（未发布 / 组织不可见）与密钥不允许的模型在三条入口上返回协议形状 404；
//! - `/v1/models` 按密钥可见性过滤，OpenAI / Anthropic 两种形状一致；
//! - 响应带 CORS 允许头并暴露 `x-request-id`；
//! - Responses 流式转换路径（OpenAI Chat 上游）的事件名与 `type` 按官方 `response.*`
//!   前缀（依赖 #294；#294 未合入 main 前该用例预期失败）。
mod common;

use common::{assert_openai_error, chat_client, mock_upstream, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use std::path::PathBuf;
use wiremock::matchers::{method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};

const KEY_VALID: &str = "playground-key-valid-plaintext";
const KEY_REVOKED: &str = "playground-key-revoked-plaintext";
const KEY_LIMITED: &str = "playground-key-limited-plaintext";
const ADMIN_ORIGIN: &str = "http://127.0.0.1:8788";

const SHORT_RESPONSE_EVENT_NAMES: [&str; 12] = [
    "output_item.added",
    "output_item.done",
    "content_part.added",
    "content_part.done",
    "output_text.delta",
    "output_text.done",
    "function_call_arguments.delta",
    "function_call_arguments.done",
    "reasoning_summary_part.added",
    "reasoning_summary_part.done",
    "reasoning_summary_text.delta",
    "reasoning_summary_text.done",
];

struct TempFile {
    path: PathBuf,
}

impl TempFile {
    fn new(prefix: &str) -> Self {
        let path =
            std::env::temp_dir().join(format!("{prefix}-{}.db", uuid::Uuid::new_v4().simple()));
        Self { path }
    }
    fn as_env(&self) -> String {
        self.path.to_string_lossy().into_owned()
    }
}

impl Drop for TempFile {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
        for suffix in ["-wal", "-shm"] {
            let _ = std::fs::remove_file(format!("{}{suffix}", self.path.display()));
        }
    }
}

async fn open(path: &PathBuf) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("open sqlite")
}

fn sha256_hex(text: &str) -> String {
    Sha256::digest(text.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

async fn build_registry(base_url: &str) -> TempFile {
    let file = TempFile::new("agw-playground-registry");
    let pool = open(&file.path).await;
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER NOT NULL DEFAULT 1, default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT NOT NULL DEFAULT 'priority', sort_order INTEGER)",
        "CREATE TABLE model_group_visibility (model_group_id TEXT NOT NULL, org_id TEXT NOT NULL, PRIMARY KEY (model_group_id, org_id))",
        "CREATE TABLE quota_policies (scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','team','team_member','project','user','key','agent')), scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')), max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')), overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')), reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id))",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("ddl");
    }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1)")
        .execute(&pool)
        .await
        .expect("seed provider");
    for (id, group) in [
        ("ep-alpha", "alpha"),
        ("ep-beta", "beta"),
        ("ep-hidden", "hidden"),
        ("ep-selected", "selected"),
    ] {
        let sql = format!(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('{id}', 'p1', '{group}', 'anthropic_messages', '{group}', '{base_url}', 'chat', 10, 1)"
        );
        sqlx::query(sqlx::AssertSqlSafe(sql))
            .execute(&pool)
            .await
            .expect("seed endpoint");
    }
    sqlx::query("INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('alpha', 'Alpha', 1, 'priority'), ('beta', 'Beta', 1, 'priority'), ('hidden', 'Hidden', 0, 'priority'), ('selected', 'Selected', 1, 'priority')")
        .execute(&pool)
        .await
        .expect("seed groups");
    sqlx::query(
        "INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('selected', 'o2')",
    )
    .execute(&pool)
    .await
    .expect("seed visibility");
    pool.close().await;
    file
}

async fn build_keys() -> TempFile {
    let file = TempFile::new("agw-playground-keys");
    let pool = open(&file.path).await;
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("ddl");
    }
    sqlx::query("INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1), ('o2','t1','internal',1)")
        .execute(&pool)
        .await
        .expect("seed orgs");
    sqlx::query("INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active')")
        .execute(&pool)
        .await
        .expect("seed user");
    sqlx::query("INSERT INTO organization_memberships VALUES ('u1','o1',1)")
        .execute(&pool)
        .await
        .expect("seed membership");
    for (id, plaintext, enabled, allowed) in [
        ("k-valid", KEY_VALID, 1_i64, None::<&str>),
        ("k-revoked", KEY_REVOKED, 0_i64, None),
        ("k-limited", KEY_LIMITED, 1_i64, Some(r#"["alpha"]"#)),
    ] {
        sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, allowed_models, user_id, organization_id) VALUES (?1,'t1',?2,?3,?4,'u1','o1')")
            .bind(id)
            .bind(sha256_hex(plaintext))
            .bind(enabled)
            .bind(allowed)
            .execute(&pool)
            .await
            .expect("seed key");
    }
    pool.close().await;
    file
}

async fn spawn_acceptance(base: &str, registry: &TempFile, keys: &TempFile) -> TestGateway {
    let registry_path = registry.as_env();
    let keys_path = keys.as_env();
    spawn_gateway(
        base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", &keys_path),
            ("GATEWAY_REGISTRY_SQLITE_PATH", &registry_path),
            ("GATEWAY_USAGE_SINK", "log"),
            ("GATEWAY_CORS_ORIGINS", ADMIN_ORIGIN),
        ],
    )
    .await
}

struct Reply {
    status: u16,
    text: String,
    request_id: Option<String>,
    headers: reqwest::header::HeaderMap,
}

impl Reply {
    fn header(&self, name: &str) -> String {
        self.headers
            .get(name)
            .and_then(|v| v.to_str().ok())
            .unwrap_or_default()
            .to_string()
    }

    fn json(&self) -> Value {
        serde_json::from_str(&self.text)
            .unwrap_or_else(|e| panic!("响应体不是 JSON（{e}）：{}", self.text))
    }
}

async fn post_entry(gw: &TestGateway, entry: &str, key: &str, model: &str) -> Reply {
    let client = chat_client();
    let req = match entry {
        "messages" => client
            .post(format!("{}/v1/messages", gw.base))
            .header("x-api-key", key)
            .header("anthropic-version", "2023-06-01")
            .json(&json!({
                "model": model,
                "max_tokens": 16,
                "messages": [{ "role": "user", "content": "hi" }]
            })),
        "chat" => client
            .post(format!("{}/v1/chat/completions", gw.base))
            .header("authorization", format!("Bearer {key}"))
            .json(&json!({
                "model": model,
                "messages": [{ "role": "user", "content": "hi" }]
            })),
        "responses" => client
            .post(format!("{}/v1/responses", gw.base))
            .header("authorization", format!("Bearer {key}"))
            .json(&json!({ "model": model, "input": "hi" })),
        other => panic!("未知入口：{other}"),
    };
    let resp = req
        .header("origin", ADMIN_ORIGIN)
        .send()
        .await
        .expect("send request");
    Reply {
        status: resp.status().as_u16(),
        request_id: resp
            .headers()
            .get("x-request-id")
            .and_then(|v| v.to_str().ok())
            .map(str::to_string),
        headers: resp.headers().clone(),
        text: resp.text().await.unwrap_or_default(),
    }
}

async fn get_models(gw: &TestGateway, key: &str, anthropic: bool) -> Reply {
    let client = chat_client();
    let mut req = client
        .get(format!("{}/v1/models", gw.base))
        .header("origin", ADMIN_ORIGIN);
    if anthropic {
        req = req
            .header("x-api-key", key)
            .header("anthropic-version", "2023-06-01");
    } else {
        req = req.header("authorization", format!("Bearer {key}"));
    }
    let resp = req.send().await.expect("send models request");
    Reply {
        status: resp.status().as_u16(),
        request_id: resp
            .headers()
            .get("x-request-id")
            .and_then(|v| v.to_str().ok())
            .map(str::to_string),
        headers: resp.headers().clone(),
        text: resp.text().await.unwrap_or_default(),
    }
}

fn model_ids(body: &Value) -> Vec<String> {
    body["data"]
        .as_array()
        .expect("data 必须是数组")
        .iter()
        .map(|item| item["id"].as_str().expect("模型 id").to_string())
        .collect()
}

fn assert_anthropic_error(reply: &Reply, status: u16, error_type: &str) {
    assert_eq!(reply.status, status, "body={}", reply.text);
    let body = reply.json();
    assert_eq!(
        body["type"], "error",
        "Anthropic 错误信封 body={}",
        reply.text
    );
    assert_eq!(body["error"]["type"], error_type, "body={}", reply.text);
    assert!(
        body["error"].as_object().is_some_and(|obj| obj.len() == 2),
        "Anthropic error 只含 type 与 message：{}",
        reply.text
    );
    assert!(
        body["error"]["message"]
            .as_str()
            .is_some_and(|m| !m.is_empty()),
        "body={}",
        reply.text
    );
}

fn assert_openai_envelope(reply: &Reply, status: u16, error_type: &str, message: &str) {
    assert_eq!(reply.status, status, "body={}", reply.text);
    let body = assert_openai_error(&reply.text);
    assert_eq!(body["error"]["type"], error_type, "body={}", reply.text);
    assert_eq!(body["error"]["message"], message, "body={}", reply.text);
    assert!(
        body["error"]["param"].is_null(),
        "param 应为 null：{}",
        reply.text
    );
    assert!(
        body["error"]["code"].is_null(),
        "code 应为 null：{}",
        reply.text
    );
}

fn assert_cors_and_request_id(reply: &Reply, context: &str) {
    assert_eq!(
        reply.header("access-control-allow-origin"),
        ADMIN_ORIGIN,
        "{context} 应带 CORS 允许头"
    );
    assert_eq!(
        reply.header("access-control-expose-headers"),
        "x-request-id",
        "{context} 应暴露 x-request-id"
    );
    assert!(
        reply.request_id.as_deref().is_some_and(|id| !id.is_empty()),
        "{context} 应带 x-request-id"
    );
}

fn assert_no_internal_leak(text: &str, secrets: &[&str]) {
    for secret in secrets {
        assert!(!text.contains(secret), "响应不得回显密钥/内部信息：{text}");
    }
    for marker in [
        "unknown_key",
        "key_disabled",
        "key_hash",
        "gateway/src",
        "backtrace",
        "Backtrace",
    ] {
        assert!(
            !text.contains(marker),
            "响应不得泄露内部标记 {marker}：{text}"
        );
    }
}

async fn mount_ok(up: &MockServer) {
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": "msg_ok",
            "type": "message",
            "role": "assistant",
            "model": "alpha",
            "content": [{ "type": "text", "text": "ok" }],
            "stop_reason": "end_turn",
            "stop_sequence": null,
            "usage": { "input_tokens": 3, "output_tokens": 1 }
        })))
        .mount(up)
        .await;
}

#[tokio::test]
async fn invalid_and_revoked_keys_return_protocol_shaped_401_without_leaking_internals() {
    let (up, base) = mock_upstream().await;
    mount_ok(&up).await;
    let registry = build_registry(&base).await;
    let keys = build_keys().await;
    let gw = spawn_acceptance(&base, &registry, &keys).await;

    let invalid = "sk-playground-invalid-not-in-store";
    for (label, key) in [("invalid", invalid), ("revoked", KEY_REVOKED)] {
        let hash = sha256_hex(key);
        for entry in ["messages", "chat", "responses"] {
            let reply = post_entry(&gw, entry, key, "alpha").await;
            if entry == "messages" {
                assert_anthropic_error(&reply, 401, "authentication_error");
            } else {
                assert_openai_envelope(
                    &reply,
                    401,
                    "authentication_error",
                    "invalid gateway token",
                );
            }
            assert_cors_and_request_id(&reply, &format!("{label} {entry} 401"));
            assert_no_internal_leak(&reply.text, &[key, &hash]);
        }

        for anthropic in [false, true] {
            let reply = get_models(&gw, key, anthropic).await;
            if anthropic {
                assert_anthropic_error(&reply, 401, "authentication_error");
            } else {
                assert_openai_envelope(
                    &reply,
                    401,
                    "authentication_error",
                    "invalid gateway token",
                );
            }
            assert_cors_and_request_id(&reply, &format!("{label} models 401"));
            assert_no_internal_leak(&reply.text, &[key, &hash]);
        }
    }

    assert!(
        up.received_requests().await.expect("recorded").is_empty(),
        "401 不得接触上游"
    );

    // 阳性对照：同一入口、有效密钥与可见模型能到达上游。
    let ok = post_entry(&gw, "messages", KEY_VALID, "alpha").await;
    assert_eq!(ok.status, 200, "阳性对照应通过：{}", ok.text);
    assert_eq!(
        up.received_requests().await.expect("recorded").len(),
        1,
        "阳性对照上游恰好收到一次请求"
    );
}

#[tokio::test]
async fn invisible_selected_and_disallowed_models_return_protocol_shaped_404() {
    let (up, base) = mock_upstream().await;
    mount_ok(&up).await;
    let registry = build_registry(&base).await;
    let keys = build_keys().await;
    let gw = spawn_acceptance(&base, &registry, &keys).await;

    let cases = [
        ("unpublished", KEY_VALID, "hidden"),
        ("org-not-visible", KEY_VALID, "selected"),
        ("key-not-allowed", KEY_LIMITED, "beta"),
    ];
    for (label, key, model) in cases {
        for entry in ["messages", "chat", "responses"] {
            let reply = post_entry(&gw, entry, key, model).await;
            if entry == "messages" {
                assert_anthropic_error(&reply, 404, "not_found_error");
                assert!(
                    reply.text.contains("model not found"),
                    "{label} {entry}：{}",
                    reply.text
                );
            } else {
                assert_openai_envelope(&reply, 404, "not_found_error", "model not found");
            }
            assert_cors_and_request_id(&reply, &format!("{label} {entry} 404"));
            assert_no_internal_leak(&reply.text, &[KEY_VALID, KEY_LIMITED, model, "o2"]);
        }
    }
    assert!(
        up.received_requests().await.expect("recorded").is_empty(),
        "不可见模型 404 不得接触上游"
    );

    // 模型列表按密钥/组织可见性过滤，OpenAI 与 Anthropic 形状一致。
    let valid_openai = get_models(&gw, KEY_VALID, false).await;
    assert_eq!(valid_openai.status, 200, "{}", valid_openai.text);
    assert_eq!(model_ids(&valid_openai.json()), ["alpha", "beta"]);
    assert_cors_and_request_id(&valid_openai, "models 200 openai");

    let valid_anthropic = get_models(&gw, KEY_VALID, true).await;
    assert_eq!(valid_anthropic.status, 200, "{}", valid_anthropic.text);
    assert_eq!(model_ids(&valid_anthropic.json()), ["alpha", "beta"]);
    assert_cors_and_request_id(&valid_anthropic, "models 200 anthropic");

    let limited_openai = get_models(&gw, KEY_LIMITED, false).await;
    assert_eq!(limited_openai.status, 200, "{}", limited_openai.text);
    assert_eq!(model_ids(&limited_openai.json()), ["alpha"]);

    let limited_anthropic = get_models(&gw, KEY_LIMITED, true).await;
    assert_eq!(limited_anthropic.status, 200, "{}", limited_anthropic.text);
    assert_eq!(model_ids(&limited_anthropic.json()), ["alpha"]);

    // 阳性对照：允许的模型能到达上游。
    let ok = post_entry(&gw, "chat", KEY_LIMITED, "alpha").await;
    assert_eq!(ok.status, 200, "阳性对照应通过：{}", ok.text);
}

async fn build_conv_registry(base_url: &str) -> TempFile {
    let file = TempFile::new("agw-playground-conv-registry");
    let pool = open(&file.path).await;
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER NOT NULL DEFAULT 1, default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT NOT NULL DEFAULT 'priority', sort_order INTEGER)",
        "CREATE TABLE model_group_visibility (model_group_id TEXT NOT NULL, org_id TEXT NOT NULL, PRIMARY KEY (model_group_id, org_id))",
        "CREATE TABLE quota_policies (scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','team','team_member','project','user','key','agent')), scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')), max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')), overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')), reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id))",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("ddl");
    }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1)")
        .execute(&pool)
        .await
        .expect("seed provider");
    sqlx::query(
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('ep-conv', 'p1', 'conv', 'openai_chat', 'conv', ?1, 'chat', 10, 1)",
    )
    .bind(base_url)
    .execute(&pool)
    .await
    .expect("seed conv endpoint");
    sqlx::query("INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('conv', 'Conv', 1, 'priority')")
        .execute(&pool)
        .await
        .expect("seed conv group");
    pool.close().await;
    file
}

const CHAT_SSE: &str = "data: {\"id\":\"chatcmpl-1\",\"model\":\"conv\",\"choices\":[{\"delta\":{\"role\":\"assistant\",\"content\":\"你\"}}]}\n\n\
data: {\"id\":\"chatcmpl-1\",\"model\":\"conv\",\"choices\":[{\"delta\":{\"content\":\"好\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":4}}\n\n\
data: [DONE]\n\n";

#[tokio::test]
async fn responses_stream_conversion_uses_official_response_prefixed_event_names() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(CHAT_SSE.as_bytes().to_vec(), "text/event-stream"),
        )
        .mount(&up)
        .await;
    let registry = build_conv_registry(&base).await;
    let registry_path = registry.as_env();
    let gw = spawn_gateway(&base, &[("GATEWAY_REGISTRY_SQLITE_PATH", &registry_path)]).await;

    let resp = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .json(&json!({ "model": "conv", "input": "你好", "stream": true }))
        .send()
        .await
        .expect("send responses stream");
    assert_eq!(resp.status().as_u16(), 200, "Responses 流式应返回 200");
    let text = resp.text().await.expect("read body");

    let mut events = Vec::new();
    let mut saw_done = false;
    for block in text.split("\n\n") {
        let mut event_name: Option<String> = None;
        let mut data: Option<String> = None;
        for line in block.lines() {
            if let Some(rest) = line.strip_prefix("event:") {
                event_name = Some(rest.trim().to_string());
            } else if let Some(rest) = line.strip_prefix("data:") {
                data = Some(rest.trim().to_string());
            }
        }
        let Some(data) = data else { continue };
        if data == "[DONE]" {
            assert!(event_name.is_none(), "结束标记不得带 event 行：{block}");
            saw_done = true;
            continue;
        }
        events.push((event_name, data));
    }
    assert!(saw_done, "流应以 data: [DONE] 收尾：{text}");
    assert!(!events.is_empty(), "流应至少有一个事件：{text}");

    let mut names = Vec::new();
    let mut text_delta = String::new();
    for (index, (event_name, data)) in events.iter().enumerate() {
        let event = event_name.clone().unwrap_or_default();
        assert!(
            event.starts_with("response."),
            "事件名必须带官方 response. 前缀：{event}；完整流：{text}"
        );
        assert!(
            !SHORT_RESPONSE_EVENT_NAMES.contains(&event.as_str()),
            "不得输出省略前缀的短名事件：{event}"
        );
        let payload: Value = serde_json::from_str(data)
            .unwrap_or_else(|e| panic!("事件数据不是 JSON（{e}）：{data}"));
        assert_eq!(
            payload["type"],
            json!(event),
            "data.type 必须与 event: 行一致：{data}"
        );
        assert_eq!(
            payload["sequence_number"],
            json!(index + 1),
            "sequence_number 从 1 起连续：{data}"
        );
        if event == "response.output_text.delta" {
            text_delta.push_str(payload["delta"].as_str().unwrap_or_default());
        }
        names.push(event);
    }
    assert!(
        names
            .iter()
            .any(|name| name == "response.output_text.delta"),
        "应有官方文本增量事件：{names:?}"
    );
    assert!(
        names.iter().any(|name| name == "response.completed"),
        "应有官方完成事件：{names:?}"
    );
    assert_eq!(text_delta, "你好", "文本增量拼接应等于上游回答");
}
