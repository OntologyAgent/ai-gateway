//! 议题 #312 AC-1：请求记录、用量记录与转换诊断零泄露且可追踪。
//!
//! 全部经子进程网关 + 假上游验证：虚拟密钥模式保证产生 UsageFact；
//! 用唯一标记覆盖客户端令牌、上游密钥、请求体内容与查询串内容；
//! Chat 入口（#290）转换诊断带 `request_id`（与响应头、请求观测、用量事件一致），
//! 其余入口（Responses、Messages、链式两段）诊断保持 #312 契约：不含请求编号与字段值。

mod common;

use std::collections::BTreeSet;
use std::path::Path;
use std::time::Duration;

use common::{
    build_key_db, conversion_diagnostics, mock_upstream, observations, read_log, spawn_gateway,
    usage_facts, TempDb, TestGateway,
};
use serde_json::{json, Map, Value};
use wiremock::{
    matchers::{body_string_contains, method, path},
    Mock, MockServer, ResponseTemplate,
};

const ANTHROPIC_TEXT: &str = r#"{"id":"msg_1","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;

const ANTHROPIC_SSE: &str = concat!(
    "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"model\":\"deepseek-chat\",\"usage\":{\"input_tokens\":10}}}\n\n",
    "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
    "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\n",
    "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
    "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":7}}\n\n",
    "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
);

const CHAT_JSON: &str = r#"{"id":"chatcmpl-1","model":"glm-4.7-flash","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":4}}"#;

const CHAT_SSE: &str = concat!(
    "data: {\"id\":\"chatcmpl-1\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{\"role\":\"assistant\",\"content\":\"ok\"}}]}\n\n",
    "data: {\"id\":\"chatcmpl-1\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":4}}\n\n",
    "data: [DONE]\n\n",
);

const CHAT_JSON_WITH_REASONING: &str = r#"{"id":"chatcmpl-1","model":"glm-4.7-flash","choices":[{"index":0,"message":{"role":"assistant","content":"你好","reasoning_content":"thought"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":4}}"#;

fn marker() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

fn client() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

async fn settle() {
    tokio::time::sleep(Duration::from_millis(300)).await;
}

/// 建一个只含待测接入点的登记库，覆盖 `registry-schema.sql` 的完整表结构。
async fn build_registry(endpoints: &[(&str, &str)], upstream_base: &str) -> TempDb {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};

    let path = std::env::temp_dir().join(format!(
        "aigateway-issue312-registry-{}.db",
        uuid::Uuid::new_v4().simple()
    ));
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
    for table in ["endpoints", "providers"] {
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
    for (index, (format, model)) in endpoints.iter().enumerate() {
        sqlx::query(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) \
             VALUES (?1, 'p', ?2, ?3, ?2, ?4, 'chat', 10, 1)",
        )
        .bind(format!("e{index}"))
        .bind(*model)
        .bind(*format)
        .bind(upstream_base)
        .execute(&pool)
        .await
        .expect("insert endpoint");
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

/// 按上游接入点协议挂响应：Anthropic 接入点返回 Anthropic 形状，Chat 与 Responses
/// 接入点返回 OpenAI Chat 形状（Responses 接入点在本测试只做原生直通，响应体不解析）。
async fn mount_anthropic_default(up: &MockServer) {
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .and(body_string_contains("\"stream\":true"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_SSE.as_bytes().to_vec(), "text/event-stream"),
        )
        .mount(up)
        .await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_TEXT.as_bytes().to_vec(), "application/json"),
        )
        .mount(up)
        .await;
    Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .and(body_string_contains("\"stream\":true"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(CHAT_SSE.as_bytes().to_vec(), "text/event-stream"),
        )
        .mount(up)
        .await;
    Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(CHAT_JSON.as_bytes().to_vec(), "application/json"),
        )
        .mount(up)
        .await;
    Mock::given(method("POST"))
        .and(path("/responses"))
        .and(body_string_contains("\"stream\":true"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(CHAT_SSE.as_bytes().to_vec(), "text/event-stream"),
        )
        .mount(up)
        .await;
    Mock::given(method("POST"))
        .and(path("/responses"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(CHAT_JSON.as_bytes().to_vec(), "application/json"),
        )
        .mount(up)
        .await;
}

struct Posted {
    status: u16,
    request_id: String,
    content_type: String,
    body: String,
}

/// 带唯一查询串标记与请求体标记发一次 POST；两个标记都记进 `markers`。
async fn post_marked(
    gw: &TestGateway,
    key: &str,
    route: &str,
    build_body: impl FnOnce(&str) -> Value,
    markers: &mut Vec<String>,
) -> Posted {
    let body_marker = marker();
    let query_marker = marker();
    markers.push(body_marker.clone());
    markers.push(query_marker.clone());
    let body = serde_json::to_string(&build_body(&body_marker)).expect("serialize request body");
    let resp = client()
        .post(format!("{}{route}?marker={query_marker}", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .expect("send gateway request");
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
    let text = resp.text().await.unwrap_or_default();
    Posted {
        status,
        request_id,
        content_type,
        body: text,
    }
}

/// 请求编号在同一请求的响应头、请求观测与用量事件三处一致。
fn assert_tracking(log: &str, posted: &Posted, path: &str, stream: bool) {
    assert!(!posted.request_id.is_empty(), "响应必须带 x-request-id");
    let matching_obs: Vec<Value> = observations(log)
        .into_iter()
        .filter(|line| line["fields"]["request_id"].as_str() == Some(posted.request_id.as_str()))
        .collect();
    assert_eq!(
        matching_obs.len(),
        1,
        "请求编号 {} 应恰好对应一条请求观测: {log}",
        posted.request_id
    );
    assert_eq!(matching_obs[0]["fields"]["path"], json!(path));
    assert_eq!(matching_obs[0]["fields"]["stream"], json!(stream));
    let matching_facts: Vec<Value> = usage_facts(log)
        .into_iter()
        .filter(|fact| fact["request_id"].as_str() == Some(posted.request_id.as_str()))
        .collect();
    assert_eq!(
        matching_facts.len(),
        1,
        "请求编号 {} 应恰好对应一条用量事件: {log}",
        posted.request_id
    );
}

fn diagnostic_fields(line: &Value) -> &Map<String, Value> {
    line["fields"]
        .as_object()
        .expect("conversion_diagnostics 行必须有 fields 对象")
}

fn diagnostic_code(line: &Value) -> &str {
    diagnostic_fields(line)["code"]
        .as_str()
        .expect("诊断必须有字符串 code")
}

fn diagnostic_pair(line: &Value) -> (&str, &str) {
    let fields = diagnostic_fields(line);
    (
        fields["source_format"]
            .as_str()
            .expect("诊断必须有 source_format"),
        fields["target_format"]
            .as_str()
            .expect("诊断必须有 target_format"),
    )
}

/// 诊断行只含日志信封与 code / path / 两端格式名。
/// `expected_request_id` 为 `Some` 时（仅 OpenAI Chat 入口）允许并强制带同值 `request_id`；
/// 为 `None` 时（Responses、Messages、链式等其余入口）字段集合固定且不得携带请求编号。
fn assert_diagnostic_shape(lines: &[Value], expected_request_id: Option<&str>) {
    assert!(!lines.is_empty(), "转换请求必须产生转换诊断");
    let mut allowed: BTreeSet<&str> = ["code", "path", "source_format", "target_format", "message"]
        .into_iter()
        .collect();
    if expected_request_id.is_some() {
        allowed.insert("request_id");
    }
    for line in lines {
        let top = line.as_object().expect("诊断日志行是 JSON 对象");
        for key in top.keys() {
            assert!(
                ["timestamp", "level", "fields"].contains(&key.as_str()),
                "诊断日志行出现多余顶层字段 {key}: {line}"
            );
        }
        let fields = diagnostic_fields(line);
        let keys: BTreeSet<&str> = fields.keys().map(String::as_str).collect();
        assert_eq!(
            keys, allowed,
            "诊断字段集合与入口契约不符（expected_request_id={expected_request_id:?}）: {line}"
        );
        assert_eq!(fields["message"], "conversion_diagnostics");
        let level = line["level"].as_str().unwrap_or("");
        assert!(
            ["INFO", "WARN", "ERROR"].contains(&level),
            "诊断日志级别非法: {line}"
        );
        match expected_request_id {
            Some(expected) => assert_eq!(
                fields["request_id"],
                json!(expected),
                "Chat 入口诊断的 request_id 必须等于响应头 x-request-id: {line}"
            ),
            None => assert!(
                !fields.contains_key("request_id"),
                "非 Chat 入口的转换诊断不得携带请求编号: {line}"
            ),
        }
    }
}

/// 非 Chat 入口的所有诊断行都不得出现 `request_id`。
fn assert_no_diagnostic_request_id(lines: &[Value]) {
    for line in lines {
        assert!(
            !diagnostic_fields(line).contains_key("request_id"),
            "非 Chat 入口的转换诊断不得携带请求编号: {line}"
        );
    }
}

fn assert_diagnostic_pairs(lines: &[Value], allowed: &[(&str, &str)]) {
    for line in lines {
        let pair = diagnostic_pair(line);
        assert!(
            allowed.contains(&pair),
            "诊断两端格式名不在允许集合 {allowed:?} 内: {} -> {} / {line}",
            pair.0,
            pair.1
        );
    }
}

/// 指定代码的诊断行都存在，且每一行的两端格式名都等于期望值。
fn assert_code_pair(lines: &[Value], code: &str, expected: (&str, &str)) -> usize {
    let matching: Vec<&Value> = lines
        .iter()
        .filter(|line| diagnostic_code(line) == code)
        .collect();
    assert!(
        !matching.is_empty(),
        "缺少诊断代码 {code}，实际代码: {:?}",
        lines.iter().map(diagnostic_code).collect::<Vec<_>>()
    );
    for line in &matching {
        assert_eq!(
            diagnostic_pair(line),
            expected,
            "诊断 {code} 两端格式名错误: {line}"
        );
    }
    matching.len()
}

fn assert_no_markers(log: &str, markers: &[String]) {
    for m in markers {
        assert!(!log.contains(m), "日志泄露了标记 {m}: {log}");
    }
}

/// 三条入口各发直通与转换请求（流式与非流式），标记不泄露且请求编号可追踪。
#[tokio::test]
async fn three_entries_track_request_id_and_never_leak_markers() {
    let (up, base) = mock_upstream().await;
    mount_anthropic_default(&up).await;

    let registry = build_registry(
        &[
            ("anthropic_messages", "claude-x"),
            ("openai_chat", "chat-x"),
            ("openai_responses", "resp-x"),
        ],
        &base,
    )
    .await;
    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, Some(registry.path.as_path()), &[]).await;
    let mut markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
    ];

    // (入口路径, 模型, 是否流式)
    let cases = [
        ("/v1/messages", "claude-x", false),
        ("/v1/messages", "claude-x", true),
        ("/v1/messages", "chat-x", false),
        ("/v1/messages", "chat-x", true),
        ("/v1/chat/completions", "chat-x", false),
        ("/v1/chat/completions", "chat-x", true),
        ("/v1/chat/completions", "claude-x", false),
        ("/v1/chat/completions", "claude-x", true),
        ("/v1/responses", "resp-x", false),
        ("/v1/responses", "resp-x", true),
        ("/v1/responses", "claude-x", false),
        ("/v1/responses", "claude-x", true),
    ];

    let mut posted = Vec::new();
    for (path, model, stream) in cases {
        let result = post_marked(
            &gw,
            &key,
            path,
            |m| match path {
                "/v1/messages" => {
                    let mut body = json!({
                        "model": model,
                        "max_tokens": 16,
                        "messages": [{"role": "user", "content": m}],
                    });
                    if stream {
                        body["stream"] = json!(true);
                    }
                    body
                }
                "/v1/chat/completions" => {
                    let mut body = json!({
                        "model": model,
                        "messages": [{"role": "user", "content": m}],
                    });
                    if stream {
                        body["stream"] = json!(true);
                    }
                    body
                }
                _ => {
                    let mut body = json!({"model": model, "input": m});
                    if stream {
                        body["stream"] = json!(true);
                    }
                    body
                }
            },
            &mut markers,
        )
        .await;
        assert_eq!(
            result.status, 200,
            "path={path} model={model} stream={stream} body={}",
            result.body
        );
        assert!(!result.request_id.is_empty(), "响应必须带 x-request-id");
        if stream {
            assert!(
                result.content_type.starts_with("text/event-stream"),
                "path={path} stream 请求应返回 SSE，实际 content-type={}",
                result.content_type
            );
        }
        posted.push((path, stream, result));
    }

    settle().await;
    let log = read_log(&gw).await;

    // 阳性对照：请求观测与用量事件确实落盘。
    assert!(log.contains("\"message\":\"request\""), "没有请求观测日志");
    assert!(log.contains("\"usage_fact\""), "没有用量事件日志");
    assert_eq!(observations(&log).len(), cases.len());
    assert_eq!(usage_facts(&log).len(), cases.len());

    for (path, stream, result) in &posted {
        assert_tracking(&log, result, path, *stream);
    }
    assert_no_markers(&log, &markers);
}

/// Chat 入口 → Anthropic 上游：两端格式名为 openai.chat_completions → anthropic.messages。
#[tokio::test]
async fn chat_to_anthropic_diagnostics_use_entry_and_upstream_formats() {
    let (up, base) = mock_upstream().await;
    let stream_sse = format!(
        "{}{}{}",
        concat!(
            "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"model\":\"deepseek-chat\",\"usage\":{\"input_tokens\":10}}}\n\n",
            "event: mystery\ndata: {\"type\":\"mystery\"}\n\n",
            "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
            "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\n",
            "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
        ),
        "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":7}}\n\n",
        "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
    );
    Mock::given(method("POST"))
        .and(body_string_contains("\"stream\":true"))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(stream_sse.into_bytes(), "text/event-stream"),
        )
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            br#"{"id":"msg_1","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"redacted_thinking","data":"encrypted"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#.to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;

    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, None, &[]).await;
    let mut markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
    ];
    let pair = ("openai.chat_completions", "anthropic.messages");

    // 非流式：请求侧 response_format 触发诊断，响应侧 redacted_thinking 触发诊断。
    let non_stream = post_marked(
        &gw,
        &key,
        "/v1/chat/completions",
        |m| {
            json!({
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": m}],
                "response_format": {"type": "json_object"}
            })
        },
        &mut markers,
    )
    .await;
    assert_eq!(non_stream.status, 200, "body={}", non_stream.body);
    settle().await;
    let log = read_log(&gw).await;
    let first_lines = conversion_diagnostics(&log);
    assert_diagnostic_shape(&first_lines, Some(&non_stream.request_id));
    assert_diagnostic_pairs(&first_lines, &[pair]);
    assert!(assert_code_pair(&first_lines, "response_format_dropped", pair) >= 1);
    assert!(assert_code_pair(&first_lines, "redacted_thinking_dropped", pair) >= 1);
    assert_tracking(&log, &non_stream, "/v1/chat/completions", false);

    // 流式：请求侧 logprobs 触发诊断，流内未知事件触发诊断。
    let before = first_lines.len();
    let stream = post_marked(
        &gw,
        &key,
        "/v1/chat/completions",
        |m| {
            json!({
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": m}],
                "stream": true,
                "logprobs": true
            })
        },
        &mut markers,
    )
    .await;
    assert_eq!(stream.status, 200, "body={}", stream.body);
    assert!(stream.content_type.starts_with("text/event-stream"));
    settle().await;
    let log = read_log(&gw).await;
    let all_lines = conversion_diagnostics(&log);
    let stream_lines = &all_lines[before..];
    assert_diagnostic_shape(stream_lines, Some(&stream.request_id));
    assert_diagnostic_pairs(stream_lines, &[pair]);
    assert!(assert_code_pair(stream_lines, "logprobs_dropped", pair) >= 1);
    assert!(assert_code_pair(stream_lines, "unknown_event", pair) >= 1);
    assert_tracking(&log, &stream, "/v1/chat/completions", true);
    for line in &all_lines {
        let rid = diagnostic_fields(line)["request_id"]
            .as_str()
            .expect("Chat 入口诊断必须带 request_id");
        assert!(
            rid == non_stream.request_id || rid == stream.request_id,
            "诊断 request_id 必须属于本次两条 Chat 请求: {line}"
        );
    }
    assert_no_markers(&log, &markers);
}

/// Responses 入口 → Anthropic 上游：非流式与流式诊断都写 openai.responses → anthropic.messages。
#[tokio::test]
async fn responses_to_anthropic_diagnostics_use_entry_and_upstream_formats() {
    let (up, base) = mock_upstream().await;
    const STREAM_SSE: &str = concat!(
        "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"model\":\"deepseek-chat\",\"usage\":{\"input_tokens\":10}}}\n\n",
        "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
    );
    Mock::given(method("POST"))
        .and(body_string_contains("\"stream\":true"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(STREAM_SSE.as_bytes().to_vec(), "text/event-stream"),
        )
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            br#"{"id":"msg_1","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"redacted_thinking","data":"encrypted"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#.to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;

    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, None, &[]).await;
    let mut markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
    ];
    let pair = ("openai.responses", "anthropic.messages");

    // 非流式：请求侧 metadata、响应侧 redacted_thinking 各自产生诊断。
    let non_stream = post_marked(
        &gw,
        &key,
        "/v1/responses",
        |m| json!({"model": "gpt-5", "input": m, "metadata": {"note": "x"}}),
        &mut markers,
    )
    .await;
    assert_eq!(non_stream.status, 200, "body={}", non_stream.body);
    settle().await;
    let log = read_log(&gw).await;
    let first_lines = conversion_diagnostics(&log);
    assert_diagnostic_shape(&first_lines, None);
    assert_diagnostic_pairs(&first_lines, &[pair]);
    assert!(assert_code_pair(&first_lines, "metadata_dropped", pair) >= 1);
    assert!(assert_code_pair(&first_lines, "redacted_thinking_dropped", pair) >= 1);
    assert_tracking(&log, &non_stream, "/v1/responses", false);

    // 流式：请求侧 store 产生诊断；上游流缺 message_delta 由流式骨架收尾时落诊断。
    let before = first_lines.len();
    let stream = post_marked(
        &gw,
        &key,
        "/v1/responses",
        |m| json!({"model": "gpt-5", "input": m, "stream": true, "store": true}),
        &mut markers,
    )
    .await;
    assert_eq!(stream.status, 200, "body={}", stream.body);
    assert!(stream.content_type.starts_with("text/event-stream"));
    settle().await;
    let log = read_log(&gw).await;
    let all_lines = conversion_diagnostics(&log);
    let stream_lines = &all_lines[before..];
    assert_diagnostic_shape(stream_lines, None);
    assert_no_diagnostic_request_id(&all_lines);
    assert_diagnostic_pairs(stream_lines, &[pair]);
    assert!(assert_code_pair(stream_lines, "store_dropped", pair) >= 1);
    assert!(assert_code_pair(stream_lines, "missing_message_delta", pair) >= 1);
    assert_tracking(&log, &stream, "/v1/responses", true);
    assert_no_markers(&log, &markers);
}

/// Messages 入口 → OpenAI Chat 上游：非流式与流式诊断都写 anthropic.messages → openai.chat_completions。
#[tokio::test]
async fn messages_to_openai_chat_diagnostics_use_messages_to_chat_formats() {
    let (up, base) = mock_upstream().await;
    const CHAT_SSE_TRUNCATED: &str =
        "data: {\"id\":\"chatcmpl-1\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\n";
    Mock::given(method("POST"))
        .and(body_string_contains("\"stream\":true"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(CHAT_SSE_TRUNCATED.as_bytes().to_vec(), "text/event-stream"),
        )
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            CHAT_JSON_WITH_REASONING.as_bytes().to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;

    let registry = build_registry(&[("openai_chat", "glm-4.7-flash")], &base).await;
    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, Some(registry.path.as_path()), &[]).await;
    let mut markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
    ];
    let pair = ("anthropic.messages", "openai.chat_completions");

    // 非流式：请求侧未支持字段 + 响应侧 reasoning_content 各产生诊断。
    let non_stream = post_marked(
        &gw,
        &key,
        "/v1/messages",
        |m| {
            json!({
                "model": "glm-4.7-flash",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": m}],
                "metadata": {"note": "x"}
            })
        },
        &mut markers,
    )
    .await;
    assert_eq!(non_stream.status, 200, "body={}", non_stream.body);
    settle().await;
    let log = read_log(&gw).await;
    let first_lines = conversion_diagnostics(&log);
    assert_diagnostic_shape(&first_lines, None);
    assert_diagnostic_pairs(&first_lines, &[pair]);
    assert!(assert_code_pair(&first_lines, "anthropic_field_unsupported", pair) >= 1);
    assert!(assert_code_pair(&first_lines, "reasoning_content_dropped", pair) >= 1);
    assert_tracking(&log, &non_stream, "/v1/messages", false);

    // 流式：请求侧未支持字段 + 上游断流触发的 stream_truncated。
    let before = first_lines.len();
    let stream = post_marked(
        &gw,
        &key,
        "/v1/messages",
        |m| {
            json!({
                "model": "glm-4.7-flash",
                "max_tokens": 16,
                "stream": true,
                "messages": [{"role": "user", "content": m}],
                "top_k": 40
            })
        },
        &mut markers,
    )
    .await;
    assert_eq!(stream.status, 200, "body={}", stream.body);
    assert!(stream.content_type.starts_with("text/event-stream"));
    settle().await;
    let log = read_log(&gw).await;
    let all_lines = conversion_diagnostics(&log);
    let stream_lines = &all_lines[before..];
    assert_diagnostic_shape(stream_lines, None);
    assert_no_diagnostic_request_id(&all_lines);
    assert_diagnostic_pairs(stream_lines, &[pair]);
    assert!(assert_code_pair(stream_lines, "anthropic_field_unsupported", pair) >= 1);
    assert!(assert_code_pair(stream_lines, "stream_truncated", pair) >= 1);
    assert_tracking(&log, &stream, "/v1/messages", true);
    assert_no_markers(&log, &markers);
}

/// Responses 入口 → OpenAI Chat 上游（链式两段）：两段各自按自己的格式对成组落盘。
#[tokio::test]
async fn responses_to_openai_chat_chain_emits_both_format_pairs() {
    let (up, base) = mock_upstream().await;
    const CHAT_SSE_ERROR: &str =
        "data: {\"error\":{\"type\":\"api_error\",\"message\":\"boom\"}}\n\n";
    Mock::given(method("POST"))
        .and(body_string_contains("\"stream\":true"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(CHAT_SSE_ERROR.as_bytes().to_vec(), "text/event-stream"),
        )
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            CHAT_JSON_WITH_REASONING.as_bytes().to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;

    let registry = build_registry(&[("openai_chat", "glm-4.7-flash")], &base).await;
    let key = format!("aigateway-vk-{}", marker());
    let (_db, gw) = spawn_with_key(&key, &base, Some(registry.path.as_path()), &[]).await;
    let mut markers = vec![
        key.clone(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
    ];
    let responses_pair = ("openai.responses", "anthropic.messages");
    let chat_pair = ("anthropic.messages", "openai.chat_completions");
    let allowed = [responses_pair, chat_pair];

    // 非流式：metadata 属第一段；reasoning 产生的 thinking/output_config 与上游
    // reasoning_content 属第二段。
    let non_stream = post_marked(
        &gw,
        &key,
        "/v1/responses",
        |m| {
            json!({
                "model": "glm-4.7-flash",
                "input": m,
                "max_output_tokens": 16,
                "metadata": {"note": "x"},
                "reasoning": {"effort": "medium"}
            })
        },
        &mut markers,
    )
    .await;
    assert_eq!(non_stream.status, 200, "body={}", non_stream.body);
    settle().await;
    let log = read_log(&gw).await;
    let first_lines = conversion_diagnostics(&log);
    assert_diagnostic_shape(&first_lines, None);
    assert_diagnostic_pairs(&first_lines, &allowed);
    assert!(assert_code_pair(&first_lines, "metadata_dropped", responses_pair) >= 1);
    assert!(assert_code_pair(&first_lines, "thinking_dropped", chat_pair) >= 1);
    assert!(assert_code_pair(&first_lines, "reasoning_content_dropped", chat_pair) >= 1);
    assert_tracking(&log, &non_stream, "/v1/responses", false);

    // 流式：请求侧两段各产诊断；上游 error chunk 让两段流式转换器各产
    // upstream_stream_error，必须分别以各自格式对落盘，不能合并成同一种格式名。
    let before = first_lines.len();
    let stream = post_marked(
        &gw,
        &key,
        "/v1/responses",
        |m| {
            json!({
                "model": "glm-4.7-flash",
                "input": m,
                "stream": true,
                "metadata": {"note": "x"},
                "reasoning": {"effort": "medium"}
            })
        },
        &mut markers,
    )
    .await;
    assert_eq!(stream.status, 200, "body={}", stream.body);
    assert!(stream.content_type.starts_with("text/event-stream"));
    settle().await;
    let log = read_log(&gw).await;
    let all_lines = conversion_diagnostics(&log);
    let stream_lines = &all_lines[before..];
    assert_diagnostic_shape(stream_lines, None);
    assert_no_diagnostic_request_id(&all_lines);
    assert_diagnostic_pairs(stream_lines, &allowed);
    assert!(assert_code_pair(stream_lines, "metadata_dropped", responses_pair) >= 1);
    assert!(assert_code_pair(stream_lines, "thinking_dropped", chat_pair) >= 1);
    let stream_error_pairs: BTreeSet<(&str, &str)> = stream_lines
        .iter()
        .filter(|line| diagnostic_code(line) == "upstream_stream_error")
        .map(diagnostic_pair)
        .collect();
    assert!(
        stream_error_pairs.contains(&responses_pair),
        "链式流式诊断缺少第一段格式对: {stream_lines:?}"
    );
    assert!(
        stream_error_pairs.contains(&chat_pair),
        "链式流式诊断缺少第二段格式对: {stream_lines:?}"
    );
    assert_tracking(&log, &stream, "/v1/responses", true);
    assert_no_markers(&log, &markers);
}
