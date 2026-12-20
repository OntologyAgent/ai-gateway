//! 主题2 WP04：UsageFact 的黑盒证明——真实子进程 + 临时 SQLite key 库 + 假上游。
//!
//! 逐条覆盖 spec 的 SC-001…SC-006：身份与归属、事件边界、用量采集、未采集语义、
//! 队列丢弃、旧库兼容。事件的断言对象是**网关 stdout 里读回来的 JSON**，不是内部状态。
mod common;

use std::time::Duration;

use common::{build_key_db, mock_upstream, read_log, spawn_gateway, TempDb, TestGateway};
use serde_json::{json, Value};
use wiremock::{matchers::method, Mock, MockServer, ResponseTemplate};

const KEY: &str = "usage-test-key-0123456789abcdef";
const ALL_COLUMNS: &[&str] = &[
    "default_project_id",
    "default_application_id",
    "default_tool_id",
];

const SSE_START: &str = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"model\":\"deepseek-chat\",\"usage\":{\"input_tokens\":11,\"output_tokens\":1,\"cache_read_input_tokens\":3}}}\n\n";
const SSE_TEXT: &str = "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"delta\":{\"text\":\"hello\"}}\n\n";
const SSE_DELTA: &str = "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":27}}\n\n";
const SSE_STOP: &str = "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n";

// ─── 夹具 ────────────────────────────────────────────────────────────────────

async fn spawn_with(db: &TempDb, extra: &[(&str, &str)]) -> (MockServer, TestGateway) {
    let (up, base) = mock_upstream().await;
    let path = db.path.to_string_lossy().into_owned();
    let mut env = vec![
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", path.as_str()),
    ];
    env.extend_from_slice(LOOPBACK_NO_PROXY);
    env.extend_from_slice(extra);
    let gw = spawn_gateway(&base, &env).await;
    (up, gw)
}

fn client() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

async fn post(gw: &TestGateway, key: &str, headers: &[(&str, &str)], body: &str) -> (u16, String) {
    let mut req = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(body.to_string());
    for (name, value) in headers {
        req = req.header(*name, *value);
    }
    let resp = req.send().await.expect("send");
    let status = resp.status().as_u16();
    let text = resp.text().await.expect("body");
    (status, text)
}

const REQUEST_BODY: &str = r#"{"model":"deepseek-chat","messages":[]}"#;

/// 本机若有 HTTP(S)_PROXY，子进程会继承并把 loopback 请求送去代理（见 resilience.rs 的踩坑注释）。
const LOOPBACK_NO_PROXY: &[(&str, &str)] = &[
    ("NO_PROXY", "127.0.0.1,localhost"),
    ("no_proxy", "127.0.0.1,localhost"),
];

/// 从网关日志里还原 UsageFact 事件。tracing 把自定义字段放在 fields 下，值是 JSON 文本。
fn usage_facts(log: &str) -> Vec<Value> {
    log.lines()
        .filter(|line| line.contains("\"usage_fact\""))
        .filter_map(|line| {
            let parsed: Value = serde_json::from_str(line).ok()?;
            let raw = parsed
                .get("usage_fact")
                .or_else(|| parsed.get("fields")?.get("usage_fact"))?
                .as_str()?
                .to_string();
            serde_json::from_str(&raw).ok()
        })
        .collect()
}

async fn facts_of(gw: &TestGateway) -> Vec<Value> {
    // 事件经旁路队列写出，给消费者一个短暂的落盘窗口。
    tokio::time::sleep(Duration::from_millis(300)).await;
    usage_facts(&read_log(gw).await)
}

async fn mount_json(up: &MockServer, status: u16, body: Value) {
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(status).set_body_json(body))
        .mount(up)
        .await;
}

fn upstream_saw_gateway_headers(requests: &[wiremock::Request]) -> bool {
    requests.iter().any(|req| {
        req.headers
            .iter()
            .any(|(name, _)| name.as_str().starts_with("x-ai-gateway-"))
    })
}

// ─── SC-001：成功调用留下一条带身份与用量的事件 ───────────────────────────────

#[tokio::test]
async fn non_stream_success_emits_one_fact_with_identity_and_usage() {
    let db = build_key_db(KEY, ALL_COLUMNS, Some(("proj-key", "app-key", "tool-key"))).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(&up, 200, json!({"model":"deepseek-chat","usage":{"input_tokens":11,"output_tokens":7,"cache_read_input_tokens":3}})).await;
    let (status, _) = post(&gw, KEY, &[], REQUEST_BODY).await;
    assert_eq!(status, 200);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "一次请求只能有一条 UsageFact");
    let f = &facts[0];
    assert_eq!(f["tenant_id"], "t1");
    assert_eq!(f["virtual_key_id"], "k1");
    assert_eq!(f["subject_id"], "u1");
    assert_eq!(f["subject_kind"], "person");
    assert_eq!(f["org_id"], "o1");
    assert_eq!(f["org_kind"], "internal");
    assert_eq!(f["user_id"], "u1");
    assert_eq!(f["team_id"], Value::Null);
    assert_eq!(f["agent_id"], Value::Null);
    assert_eq!(f["customer_id"], Value::Null);
    assert_eq!(f["model"], "deepseek-chat");
    assert_eq!(f["tokens_in"], 11);
    assert_eq!(f["tokens_out"], 7);
    assert_eq!(f["cached_tokens"], 3);
    assert_eq!(f["usage_state"], "captured");
    assert_eq!(f["status_code"], 200);
    assert_eq!(f["project_id"], "proj-key");
    assert_eq!(f["project_source"], "key");
    assert!(f["latency_ms"].is_number());
    assert!(f["ts"].as_str().unwrap().contains('T'));
    assert!(f["provider"].as_str().unwrap().contains("127.0.0.1"));
}

#[tokio::test]
async fn stream_success_captures_tokens_and_keeps_bytes_identical() {
    let db = build_key_db(KEY, ALL_COLUMNS, Some(("proj-key", "app-key", "tool-key"))).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    let sse = format!("{SSE_START}{SSE_TEXT}{SSE_DELTA}{SSE_STOP}");
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_bytes(sse.as_bytes().to_vec())
                .insert_header("content-type", "text/event-stream"),
        )
        .mount(&up)
        .await;
    let (status, body) = post(&gw, KEY, &[], REQUEST_BODY).await;
    assert_eq!(status, 200);
    assert_eq!(body, sse, "客户端收到的字节必须与上游 SSE 完全一致");
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    let f = &facts[0];
    assert_eq!(f["model"], "deepseek-chat");
    assert_eq!(f["tokens_in"], 11);
    assert_eq!(f["tokens_out"], 27, "末帧输出 token 覆盖首帧初值");
    assert_eq!(f["cached_tokens"], 3);
    assert_eq!(f["usage_state"], "captured");
    assert!(f["ttft_ms"].is_number(), "流式必须有首字节耗时");
}

// ─── SC-002：归属按优先级逐字段合并，且头被剥离 ───────────────────────────────

#[tokio::test]
async fn request_header_overrides_only_its_own_field() {
    let db = build_key_db(KEY, ALL_COLUMNS, Some(("proj-key", "app-key", "tool-key"))).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(
        &up,
        200,
        json!({"model":"m","usage":{"input_tokens":1,"output_tokens":1}}),
    )
    .await;
    let (status, _) = post(
        &gw,
        KEY,
        &[("x-ai-gateway-project-id", "proj-request")],
        REQUEST_BODY,
    )
    .await;
    assert_eq!(status, 200);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    let f = &facts[0];
    assert_eq!(f["project_id"], "proj-request");
    assert_eq!(f["project_source"], "request");
    assert_eq!(f["application_id"], "app-key", "应用仍取 key 绑定");
    assert_eq!(f["application_source"], "key");
    assert_eq!(f["tool_id"], "tool-key");
    assert_eq!(f["tool_source"], "key");
    let recorded = up.received_requests().await.expect("recorded");
    assert!(
        !upstream_saw_gateway_headers(&recorded),
        "归属头不得转发到上游"
    );
}

#[tokio::test]
async fn customer_header_is_captured_validated_and_stripped() {
    let db = build_key_db(KEY, &[], None).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(
        &up,
        200,
        json!({"model":"m","usage":{"input_tokens":1,"output_tokens":1}}),
    )
    .await;
    let (status, _) = post(
        &gw,
        KEY,
        &[("x-ai-gateway-customer-id", "cust-acme-1")],
        REQUEST_BODY,
    )
    .await;
    assert_eq!(status, 200);
    let (status2, _) = post(
        &gw,
        KEY,
        &[("x-ai-gateway-customer-id", "bad value")],
        REQUEST_BODY,
    )
    .await;
    assert_eq!(status2, 200, "非法客户值不得让请求失败");
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 2);
    assert_eq!(facts[0]["customer_id"], "cust-acme-1");
    assert_eq!(facts[1]["customer_id"], Value::Null);
    let recorded = up.received_requests().await.expect("recorded");
    assert!(
        !upstream_saw_gateway_headers(&recorded),
        "客户归属头不得转发到上游"
    );
}

#[tokio::test]
async fn no_binding_and_no_header_yields_null_attribution() {
    let db = build_key_db(KEY, &[], None).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(
        &up,
        200,
        json!({"model":"m","usage":{"input_tokens":1,"output_tokens":1}}),
    )
    .await;
    let (status, _) = post(&gw, KEY, &[], REQUEST_BODY).await;
    assert_eq!(status, 200);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "旧库无绑定也必须落事件");
    let f = &facts[0];
    assert_eq!(f["project_id"], Value::Null);
    assert_eq!(f["project_source"], Value::Null);
    assert_eq!(f["application_id"], Value::Null);
    assert_eq!(f["tool_id"], Value::Null);
}

#[tokio::test]
async fn blank_and_invalid_headers_fall_back_without_failing() {
    // 空值 → 缺失回退；非法非空值 → 丢弃回退，请求不失败。
    let db = build_key_db(KEY, ALL_COLUMNS, Some(("proj-key", "app-key", "tool-key"))).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(
        &up,
        200,
        json!({"model":"m","usage":{"input_tokens":1,"output_tokens":1}}),
    )
    .await;
    let (status, _) = post(
        &gw,
        KEY,
        &[("x-ai-gateway-project-id", "   ")],
        REQUEST_BODY,
    )
    .await;
    assert_eq!(status, 200);
    let (status2, _) = post(
        &gw,
        KEY,
        &[("x-ai-gateway-project-id", "bad value")],
        REQUEST_BODY,
    )
    .await;
    assert_eq!(status2, 200, "非法归属值不得让请求失败");
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 2);
    for f in &facts {
        assert_eq!(
            f["project_id"], "proj-key",
            "空值与非法值都必须回退到 key 绑定"
        );
        assert_eq!(f["project_source"], "key");
    }
}

#[tokio::test]
async fn forged_identity_headers_change_nothing_and_are_stripped() {
    let db = build_key_db(KEY, ALL_COLUMNS, Some(("proj-key", "app-key", "tool-key"))).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(
        &up,
        200,
        json!({"model":"m","usage":{"input_tokens":1,"output_tokens":1}}),
    )
    .await;
    let (status, _) = post(
        &gw,
        KEY,
        &[
            ("x-ai-gateway-tenant-id", "forged-tenant"),
            ("x-ai-gateway-org-id", "forged-org"),
            ("x-ai-gateway-subject-id", "forged-subject"),
        ],
        REQUEST_BODY,
    )
    .await;
    assert_eq!(status, 200);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    let f = &facts[0];
    assert_eq!(f["tenant_id"], "t1", "身份只能来自 key 链");
    assert_eq!(f["org_id"], "o1");
    assert_eq!(f["subject_id"], "u1");
    let log = read_log(&gw).await;
    assert!(!log.contains("forged-tenant"), "伪造值不得进入任何日志行");
    assert!(!log.contains("forged-org"));
    let recorded = up.received_requests().await.expect("recorded");
    assert!(!upstream_saw_gateway_headers(&recorded));
}

// ─── SC-003：失败与中断路径的事件边界 ─────────────────────────────────────────

#[tokio::test]
async fn invalid_key_emits_no_fact() {
    let db = build_key_db(KEY, ALL_COLUMNS, None).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(&up, 200, json!({"model":"m"})).await;
    let (status, _) = post(&gw, "wrong-key", &[], REQUEST_BODY).await;
    assert_eq!(status, 401);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 0, "401 不得产生 UsageFact");
    assert_eq!(up.received_requests().await.unwrap().len(), 0);
}

#[tokio::test]
async fn static_token_mode_emits_no_fact() {
    let (up, base) = mock_upstream().await;
    mount_json(
        &up,
        200,
        json!({"model":"m","usage":{"input_tokens":1,"output_tokens":1}}),
    )
    .await;
    // 不声明 key 库 → 静态 token 模式。
    let gw = spawn_gateway(&base, &[]).await;
    let (status, _) = post(&gw, &gw.gateway_token.clone(), &[], REQUEST_BODY).await;
    assert_eq!(status, 200);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 0, "静态 token 模式没有身份，不得落 UsageFact");
    let log = read_log(&gw).await;
    assert!(log.contains("\"request\""), "既有 8 字段观测行必须仍在");
}

#[tokio::test]
async fn upstream_error_statuses_emit_fact_with_final_status() {
    let db = build_key_db(KEY, ALL_COLUMNS, Some(("proj-key", "app-key", "tool-key"))).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(
        &up,
        429,
        json!({"type":"error","error":{"type":"rate_limit"}}),
    )
    .await;
    let (status, _) = post(&gw, KEY, &[], REQUEST_BODY).await;
    assert_eq!(status, 429);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "上游 4xx 也要落事件");
    assert_eq!(facts[0]["status_code"], 429);
    assert!(
        facts[0]["provider"].is_string(),
        "有 Served attempt 就有 provider"
    );
}

#[tokio::test]
async fn unreachable_upstream_emits_502_fact_with_null_provider() {
    let db = build_key_db(KEY, ALL_COLUMNS, Some(("proj-key", "app-key", "tool-key"))).await;
    // 上游地址指向一个没人监听的端口。
    let path = db.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        "http://127.0.0.1:9",
        &[
            ("NO_PROXY", "127.0.0.1,localhost"),
            ("no_proxy", "127.0.0.1,localhost"),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", path.as_str()),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "300"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ],
    )
    .await;
    let (status, _) = post(&gw, KEY, &[], REQUEST_BODY).await;
    assert_eq!(status, 502);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "身份已解析的 502 也要落事件");
    assert_eq!(facts[0]["status_code"], 502);
    assert_eq!(
        facts[0]["provider"],
        Value::Null,
        "没有 Served attempt 就没有 provider"
    );
    assert_eq!(facts[0]["usage_state"], "not_captured");
    assert_eq!(facts[0]["tokens_in"], Value::Null);
}

// ─── SC-004：未采集语义与队列丢弃 ─────────────────────────────────────────────

#[tokio::test]
async fn missing_usage_is_not_captured_and_not_zero() {
    let db = build_key_db(KEY, ALL_COLUMNS, None).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(&up, 200, json!({"model":"deepseek-chat"})).await;
    let (status, _) = post(&gw, KEY, &[], REQUEST_BODY).await;
    assert_eq!(status, 200);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    let f = &facts[0];
    assert_eq!(f["usage_state"], "not_captured");
    assert_eq!(f["tokens_in"], Value::Null, "未采集不得写成 0");
    assert_eq!(f["tokens_out"], Value::Null);
    assert_eq!(f["cached_tokens"], Value::Null);
}

#[cfg(unix)]
#[tokio::test]
async fn full_queue_drops_events_without_affecting_requests() {
    let db = build_key_db(KEY, ALL_COLUMNS, None).await;
    let (up, mut gw) = spawn_with(&db, &[("GATEWAY_USAGE_QUEUE_CAPACITY", "1")]).await;
    mount_json(
        &up,
        200,
        json!({"model":"m","usage":{"input_tokens":1,"output_tokens":1}}),
    )
    .await;
    // 顺序请求时消费者总跟得上，必须**并发**才能把容量 1 的队列打满。
    let mut handles = Vec::new();
    for _ in 0..50 {
        let base = gw.base.clone();
        handles.push(tokio::spawn(async move {
            client()
                .post(format!("{base}/v1/messages"))
                .header("authorization", format!("Bearer {KEY}"))
                .header("content-type", "application/json")
                .body(REQUEST_BODY)
                .send()
                .await
                .expect("send")
                .status()
                .as_u16()
        }));
    }
    for handle in handles {
        assert_eq!(handle.await.expect("join"), 200, "队列满不得影响请求结果");
    }
    let facts = facts_of(&gw).await;
    assert!(
        facts.len() < 50,
        "容量 1 的队列必须丢弃事件，实际 {}",
        facts.len()
    );
    // 丢弃计数随**停机摘要**暴露（周期日志 60s，测试等不到）。
    let pid = gw.child.id();
    std::process::Command::new("kill")
        .arg("-TERM")
        .arg(pid.to_string())
        .status()
        .expect("send SIGTERM");
    let _ = gw.child.wait();
    let log = read_log(&gw).await;
    assert!(log.contains("usage_counters"), "停机摘要必须含计数: {log}");
    let counters = log
        .lines()
        .filter(|l| l.contains("usage_counters"))
        .filter_map(|l| serde_json::from_str::<Value>(l).ok())
        .next_back()
        .expect("counters line");
    let dropped = counters["fields"]["dropped"].as_u64().unwrap_or(0);
    assert!(dropped > 0, "必须报告非零丢弃计数: {counters}");
}

// ─── SC-006：旧 key 库兼容 ────────────────────────────────────────────────────

#[tokio::test]
async fn legacy_db_without_attribution_columns_still_starts() {
    let db = build_key_db(KEY, &[], None).await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(
        &up,
        200,
        json!({"model":"m","usage":{"input_tokens":2,"output_tokens":5}}),
    )
    .await;
    let (status, _) = post(&gw, KEY, &[], REQUEST_BODY).await;
    assert_eq!(status, 200);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    assert_eq!(facts[0]["tokens_out"], 5);
}

#[tokio::test]
async fn partial_attribution_column_still_binds_project() {
    // 管理面只补了项目列：项目绑定生效，其余两列为 null。
    let db = build_key_db(
        KEY,
        &["default_project_id"],
        Some(("proj-key", "app-key", "tool-key")),
    )
    .await;
    let (up, gw) = spawn_with(&db, &[]).await;
    mount_json(
        &up,
        200,
        json!({"model":"m","usage":{"input_tokens":1,"output_tokens":1}}),
    )
    .await;
    let (status, _) = post(&gw, KEY, &[], REQUEST_BODY).await;
    assert_eq!(status, 200);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    assert_eq!(facts[0]["project_id"], "proj-key");
    assert_eq!(facts[0]["application_id"], Value::Null);
}

// ─── 断连与重试：一次请求只落一条 ───────────────────────────────────────────

#[cfg(unix)]
#[tokio::test]
async fn client_disconnect_still_emits_one_fact() {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        let (mut sock, _) = listener.accept().await.unwrap();
        let mut buf = [0u8; 8192];
        let _ = sock.read(&mut buf).await;
        sock.write_all(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\r\n")
            .await
            .unwrap();
        sock.write_all(SSE_START.as_bytes()).await.unwrap();
        sock.flush().await.unwrap();
        // 不再发末帧：客户端会在中途断开，网关必须在 Drop 里收尾。
        tokio::time::sleep(Duration::from_secs(20)).await;
    });
    let db = build_key_db(KEY, ALL_COLUMNS, None).await;
    let path = db.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &format!("http://{addr}"),
        &[
            ("NO_PROXY", "127.0.0.1,localhost"),
            ("no_proxy", "127.0.0.1,localhost"),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", path.as_str()),
        ],
    )
    .await;
    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .body(REQUEST_BODY)
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 200);
    // 读到第一个分片就主动断开。
    use futures_util::StreamExt;
    let mut stream = resp.bytes_stream();
    let _ = stream.next().await;
    drop(stream);
    tokio::time::sleep(Duration::from_millis(800)).await;
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "客户端断连也要落一条事件");
    assert_eq!(facts[0]["tokens_in"], 11);
    assert_eq!(facts[0]["tokens_out"], 1, "没有末帧，输出 token 保持首帧值");
}

#[tokio::test]
async fn retries_emit_only_one_fact() {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        // 第一次：读完请求立即关闭，不回应 → 触发重试。
        let (mut sock, _) = listener.accept().await.unwrap();
        let mut buf = [0u8; 8192];
        let _ = sock.read(&mut buf).await;
        drop(sock);
        // 第二次：正常返回。
        let (mut sock2, _) = listener.accept().await.unwrap();
        let _ = sock2.read(&mut buf).await;
        let body = r#"{"model":"deepseek-chat","usage":{"input_tokens":3,"output_tokens":4}}"#;
        let resp = format!(
            "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{}",
            body.len(),
            body
        );
        sock2.write_all(resp.as_bytes()).await.unwrap();
        tokio::time::sleep(Duration::from_millis(100)).await;
    });
    let db = build_key_db(KEY, ALL_COLUMNS, None).await;
    let path = db.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &format!("http://{addr}"),
        &[
            ("NO_PROXY", "127.0.0.1,localhost"),
            ("no_proxy", "127.0.0.1,localhost"),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", path.as_str()),
        ],
    )
    .await;
    let (status, _) = post(&gw, KEY, &[], REQUEST_BODY).await;
    assert_eq!(status, 200);
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "重试只落一条，不按 attempt 重复计量");
    assert_eq!(facts[0]["tokens_out"], 4);
}

// ─── provider 口径：实际服务接入点 base_url 的主机名 ──────────────────────────

/// 登记选路命中时，UsageFact.provider 记录实际接入点 base_url 的主机名。
///
/// 全局兜底上游故意设成 `localhost` 的未监听端口，与登记接入点（`127.0.0.1`）主机不同：
/// 登记没生效请求会 502；旧口径（取全局配置主机）会把 provider 写成 `localhost`。
#[tokio::test]
async fn provider_uses_routed_endpoint_base_url_host() {
    let (up, up_base) = mock_upstream().await;
    mount_json(
        &up,
        200,
        json!({"model":"deepseek-chat","usage":{"input_tokens":5,"output_tokens":2}}),
    )
    .await;

    let db = build_key_db(KEY, ALL_COLUMNS, None).await;
    let reg_dir = std::env::temp_dir().join(format!(
        "aigateway-reg-host-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&reg_dir).expect("建临时目录");
    let reg_path = reg_dir.join("registry.db");
    {
        let pool = sqlx::sqlite::SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(
                sqlx::sqlite::SqliteConnectOptions::new()
                    .filename(&reg_path)
                    .create_if_missing(true),
            )
            .await
            .expect("打开登记库");
        let schema: String = include_str!("../registry-schema.sql")
            .lines()
            .filter(|line| !line.trim_start().starts_with("--"))
            .collect::<Vec<_>>()
            .join("\n");
        for stmt in schema.split(';') {
            let stmt = stmt.trim();
            if !stmt.is_empty() {
                sqlx::query(stmt).execute(&pool).await.expect("建表语句");
            }
        }
        for table in ["endpoints", "providers"] {
            sqlx::query(&format!("DELETE FROM {table}"))
                .execute(&pool)
                .await
                .expect("清空示例数据");
        }
        sqlx::query(
            "INSERT INTO providers (id, name, credential_ref, enabled) \
             VALUES ('reg-prov', '登记上游', 'DEEPSEEK_API_KEY', 1)",
        )
        .execute(&pool)
        .await
        .expect("插入接入方");
        sqlx::query(
            "INSERT INTO endpoints (id, provider_id, model_name, upstream_model, base_url, model_kind, priority, enabled) \
             VALUES ('reg-ep', 'reg-prov', 'deepseek-chat', 'deepseek-chat', ?, 'chat', 10, 1)",
        )
        .bind(&up_base)
        .execute(&pool)
        .await
        .expect("插入部署");
        pool.close().await;
    }

    let closed = std::net::TcpListener::bind("127.0.0.1:0").expect("占端口");
    let closed_port = closed.local_addr().expect("端口").port();
    drop(closed);
    let keys_path = db.path.to_string_lossy().into_owned();
    let reg_path_str = reg_path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &format!("http://localhost:{closed_port}"),
        &[
            ("NO_PROXY", "127.0.0.1,localhost"),
            ("no_proxy", "127.0.0.1,localhost"),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_REGISTRY_SQLITE_PATH", reg_path_str.as_str()),
        ],
    )
    .await;

    let (status, body) = post(&gw, KEY, &[], REQUEST_BODY).await;
    assert_eq!(status, 200, "body={body}");
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    let f = &facts[0];
    assert_eq!(f["endpoint_id"], json!("reg-ep"));
    assert_eq!(
        f["provider"],
        json!("127.0.0.1"),
        "provider 必须是实际服务接入点 base_url 的主机名，而不是全局兜底配置的主机"
    );
    let _ = std::fs::remove_dir_all(&reg_dir);
}
