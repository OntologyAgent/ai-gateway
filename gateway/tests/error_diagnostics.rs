//! 议题 #299 AC-2 / 查看点 3、4：失败场景的请求编号关联与网关日志零泄露。
//!
//! 子进程网关 + 虚拟密钥身份库 + 可控假上游；记录客户端侧错误响应/SSE 事件与
//! `x-request-id`，断言网关日志按同一 `request_id` 可定位出站/上游响应/错误收尾阶段，
//! 且虚拟密钥、网关令牌、上游密钥、请求体、查询串与上游错误正文标记零命中。
mod common;

use std::{
    net::SocketAddr,
    time::{Duration, Instant},
};

use common::{build_key_db, mock_upstream, observations, read_log, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
};
use wiremock::{
    matchers::{body_string_contains, method},
    Mock, ResponseTemplate,
};

fn marker(prefix: &str) -> String {
    format!("{prefix}-{}", uuid::Uuid::new_v4().simple())
}

fn client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .unwrap()
}

/// 虚拟密钥模式起网关，关闭上游重试并抬高熔断阈值，避免失败场景互相干扰。
async fn spawn_with_vk(db_path: &str, upstream_base: &str, extra: &[(&str, &str)]) -> TestGateway {
    let mut env = vec![
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", db_path),
        ("GATEWAY_USAGE_SINK", "log"),
        ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "100"),
        ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
    ];
    env.extend_from_slice(extra);
    spawn_gateway(upstream_base, &env).await
}

#[derive(Debug)]
struct ClientOutcome {
    status: u16,
    request_id: String,
    content_type: String,
    upstream_request_id: Option<String>,
    body: String,
    read_error: bool,
}

async fn post_messages(
    gw: &TestGateway,
    vk: &str,
    body_marker: &str,
    query_marker: &str,
    stream: bool,
) -> ClientOutcome {
    let mut body = json!({
        "model": "deepseek-chat",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": body_marker}],
    });
    if stream {
        body["stream"] = json!(true);
    }
    let mut resp = client()
        .post(format!("{}/v1/messages?marker={query_marker}", gw.base))
        .header("authorization", format!("Bearer {vk}"))
        .header("content-type", "application/json")
        .body(body.to_string())
        .send()
        .await
        .expect("send gateway request");
    let status = resp.status().as_u16();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let content_type = resp
        .headers()
        .get("content-type")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_string();
    let upstream_request_id = resp
        .headers()
        .get("request-id")
        .and_then(|v| v.to_str().ok())
        .map(str::to_string);
    let mut bytes = Vec::new();
    let mut read_error = false;
    loop {
        match resp.chunk().await {
            Ok(Some(chunk)) => bytes.extend_from_slice(&chunk),
            Ok(None) => break,
            Err(_) => {
                read_error = true;
                break;
            }
        }
    }
    ClientOutcome {
        status,
        request_id,
        content_type,
        upstream_request_id,
        body: String::from_utf8_lossy(&bytes).into_owned(),
        read_error,
    }
}

fn observation_for(log: &str, request_id: &str) -> Option<Value> {
    observations(log)
        .into_iter()
        .find(|row| row["fields"]["request_id"] == request_id)
}

/// 等日志里出现指定请求编号的观测行，避免固定 sleep 猜时序。
async fn wait_observation(gw: &TestGateway, request_id: &str) -> Value {
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        let log = read_log(gw).await;
        if let Some(row) = observation_for(&log, request_id) {
            return row;
        }
        assert!(
            Instant::now() < deadline,
            "等待请求 {request_id} 的观测行超时；日志末尾：\n{log}"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

fn ms_present(v: &Value) -> bool {
    match v {
        Value::Number(_) => true,
        Value::String(s) => s.starts_with("Some("),
        _ => false,
    }
}

fn assert_ms_none(v: &Value, label: &str) {
    assert!(
        v.is_null() || v == "None",
        "{label}: 不应记录上游耗时，实际 {v}"
    );
}

fn assert_no_leaks(log: &str, secrets: &[String], label: &str) {
    assert!(
        log.contains("\"message\":\"request\""),
        "{label}: 日志里没有请求观测行，捕获链路可能失效"
    );
    for secret in secrets {
        assert!(!log.contains(secret), "{label}: 日志泄露标记 {secret}");
    }
    assert!(
        !log.contains("authorization"),
        "{label}: 日志不得记录敏感头"
    );
    assert!(!log.contains("x-api-key"), "{label}: 日志不得记录敏感头");
}

fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
    hay.windows(needle.len()).position(|w| w == needle)
}

/// 假上游：读完请求后写 SSE 响应头（声明 4096 字节）与一个事件，提前关连接制造流中断。
async fn truncated_sse_upstream() -> SocketAddr {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        let (mut sock, _) = listener.accept().await.unwrap();
        drain_request(&mut sock).await;
        let partial =
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncontent-length: 4096\r\n\r\n\
event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\"}}\n\n";
        let _ = sock.write_all(partial).await;
        let _ = sock.shutdown().await;
    });
    addr
}

async fn drain_request(sock: &mut TcpStream) {
    let mut buf = vec![0u8; 65536];
    let mut total = 0;
    let head_end = loop {
        let n = sock.read(&mut buf[total..]).await.unwrap_or(0);
        if n == 0 {
            return;
        }
        total += n;
        if let Some(pos) = find_subslice(&buf[..total], b"\r\n\r\n") {
            break pos + 4;
        }
    };
    let head = String::from_utf8_lossy(&buf[..head_end]).to_ascii_lowercase();
    let content_length: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    let mut got = total - head_end;
    while got < content_length {
        let n = sock.read(&mut buf).await.unwrap_or(0);
        if n == 0 {
            break;
        }
        got += n;
    }
}

/// AC-2 / 查看点 4：上游 400/401/429/500 与流中 error 事件的失败场景。
/// 错误响应与 SSE 均带 `x-request-id`；网关日志按同一编号可定位阶段与状态，
/// 虚拟密钥、网关令牌、上游密钥、请求体、查询串与上游响应正文标记零命中。
#[tokio::test]
async fn upstream_failure_scenarios_share_request_id_and_never_leak_markers() {
    let (up, base) = mock_upstream().await;
    let vk = format!("aigateway-vk-{}", marker("vk"));
    let db = build_key_db(&vk, &[], None).await;
    let db_path = db.path.to_string_lossy().into_owned();

    let cases = [
        ("err-400", 400u16, "invalid_request_error", "bad request at"),
        ("err-401", 401u16, "authentication_error", "invalid key at"),
        ("err-429", 429u16, "rate_limit_error", "slow down at"),
        ("err-500", 500u16, "api_error", "upstream boom at"),
    ];
    let mut secrets: Vec<String> = vec![vk.clone()];
    let mut jobs: Vec<(String, u16, String, String, String, &'static str)> = Vec::new();
    for (label, status, error_type, prefix) in cases {
        let body_marker = marker("req-body");
        let query_marker = marker("query");
        let response_sentinel = marker("upstream-response");
        secrets.push(body_marker.clone());
        secrets.push(query_marker.clone());
        secrets.push(response_sentinel.clone());
        let message =
            format!("{prefix} https://upstream.internal/v1/messages?key={response_sentinel}");
        let upstream_body = format!(
            r#"{{"type":"error","error":{{"type":"{error_type}","message":"{message}"}}}}"#
        );
        Mock::given(method("POST"))
            .and(body_string_contains(body_marker.clone()))
            .respond_with(
                ResponseTemplate::new(status)
                    .insert_header("request-id", format!("upstream-{label}"))
                    .set_body_raw(upstream_body.into_bytes(), "application/json"),
            )
            .mount(&up)
            .await;
        jobs.push((
            label.to_string(),
            status,
            error_type.to_string(),
            body_marker,
            query_marker,
            prefix,
        ));
    }

    let sse_body_marker = marker("req-body");
    let sse_query_marker = marker("query");
    let sse_response_sentinel = marker("upstream-response");
    secrets.push(sse_body_marker.clone());
    secrets.push(sse_query_marker.clone());
    secrets.push(sse_response_sentinel.clone());
    let sse_stream = format!(
        "event: message_start\ndata: {{\"type\":\"message_start\",\"message\":{{\"id\":\"msg_1\"}}}}\n\n\
event: error\ndata: {{\"type\":\"error\",\"error\":{{\"type\":\"overloaded_error\",\"message\":\"boom at https://upstream.internal/v1/messages?key={sse_response_sentinel}\"}}}}\n\n"
    );
    Mock::given(method("POST"))
        .and(body_string_contains(sse_body_marker.clone()))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(sse_stream.into_bytes(), "text/event-stream"),
        )
        .mount(&up)
        .await;

    let gw = spawn_with_vk(&db_path, &base, &[]).await;
    secrets.push(gw.gateway_token.clone());
    secrets.push(gw.upstream_key.clone());

    let mut posted_ids = Vec::new();
    for (label, status, error_type, body_marker, query_marker, prefix) in &jobs {
        let out = post_messages(&gw, &vk, body_marker, query_marker, false).await;
        assert_eq!(out.status, *status, "{label}: 应原样返回上游状态");
        assert!(
            !out.request_id.is_empty(),
            "{label}: 错误响应必须带 x-request-id"
        );
        let upstream_request_id = format!("upstream-{label}");
        assert_eq!(
            out.upstream_request_id.as_deref(),
            Some(upstream_request_id.as_str()),
            "{label}: 上游 request-id 应原样透传"
        );
        posted_ids.push(out.request_id.clone());
        assert_eq!(out.content_type, "application/json", "{label}");
        assert!(!out.read_error, "{label}: 错误响应体应完整可读");
        assert!(
            out.body.contains(error_type.as_str()),
            "{label}: 原生直通错误信封不得改写: {}",
            out.body
        );
        assert!(
            out.body.contains("https://upstream.internal"),
            "{label}: 原生直通错误体中的 URL 应原样保留: {}",
            out.body
        );
        assert!(
            out.body.contains(*prefix),
            "{label}: 错误消息应原样保留: {}",
            out.body
        );

        let obs = wait_observation(&gw, &out.request_id).await;
        assert_eq!(obs["fields"]["path"], "/v1/messages", "{label}");
        assert_eq!(obs["fields"]["stream"], false, "{label}");
        assert_eq!(obs["fields"]["status"], json!(*status), "{label}");
        assert_eq!(
            obs["fields"]["outcome"], "Completed",
            "{label}: 已收到上游响应头并读完成应记 Completed: {obs}"
        );
        assert!(
            ms_present(&obs["fields"]["upstream_ms"]),
            "{label}: 收到上游响应头应记录 upstream_ms: {obs}"
        );
        assert!(
            obs["fields"]["total_ms"].is_number(),
            "{label}: 应记录 total_ms: {obs}"
        );
    }

    let out = post_messages(&gw, &vk, &sse_body_marker, &sse_query_marker, true).await;
    assert_eq!(out.status, 200);
    assert!(!out.request_id.is_empty(), "SSE 响应必须带 x-request-id");
    posted_ids.push(out.request_id.clone());
    assert_eq!(out.content_type, "text/event-stream");
    assert!(!out.read_error);
    assert!(
        out.body.contains("event: error"),
        "客户端应收到原生 error 事件"
    );
    assert!(
        out.body.contains(&sse_response_sentinel),
        "原生直通流中 error 事件应原样保留上游消息"
    );
    let obs = wait_observation(&gw, &out.request_id).await;
    assert_eq!(obs["fields"]["path"], "/v1/messages");
    assert_eq!(obs["fields"]["stream"], true);
    assert_eq!(obs["fields"]["status"], 200);
    assert_eq!(obs["fields"]["outcome"], "Completed");
    assert!(ms_present(&obs["fields"]["upstream_ms"]), "{obs}");
    assert!(
        ms_present(&obs["fields"]["first_byte_ms"]),
        "流式应记录 first_byte_ms: {obs}"
    );

    tokio::time::sleep(Duration::from_millis(300)).await;
    let log = read_log(&gw).await;
    assert_no_leaks(&log, &secrets, "上游错误失败场景");
    let rows = observations(&log);
    assert_eq!(rows.len(), 5, "5 次失败请求应各落一条观测行: {log}");
    for id in &posted_ids {
        assert_eq!(
            rows.iter()
                .filter(|row| row["fields"]["request_id"] == id.as_str())
                .count(),
            1,
            "请求编号 {id} 应恰好对应一条观测行"
        );
    }
}

/// AC-2 / 查看点 4：上游不可达。网关自身错误用固定文案、带 `x-request-id`，
/// 日志 `status=502`、`outcome=UpstreamError`、`upstream_ms` 为空，标记零命中。
#[tokio::test]
async fn unreachable_upstream_logs_fixed_error_with_request_id_and_no_leaks() {
    let vk = format!("aigateway-vk-{}", marker("vk"));
    let db = build_key_db(&vk, &[], None).await;
    let db_path = db.path.to_string_lossy().into_owned();
    let body_marker = marker("req-body");
    let query_marker = marker("query");
    let gw = spawn_with_vk(&db_path, "http://127.0.0.1:1", &[]).await;

    let out = post_messages(&gw, &vk, &body_marker, &query_marker, false).await;
    assert_eq!(out.status, 502);
    assert!(!out.request_id.is_empty(), "502 响应必须带 x-request-id");
    assert_eq!(out.content_type, "application/json");
    assert_eq!(
        out.body,
        r#"{"type":"error","error":{"type":"api_error","message":"upstream unreachable"}}"#,
        "网关自身连接失败使用固定 Anthropic 错误信封"
    );
    assert!(!out.body.contains("127.0.0.1"), "固定文案不含上游地址");

    let obs = wait_observation(&gw, &out.request_id).await;
    assert_eq!(obs["fields"]["path"], "/v1/messages");
    assert_eq!(obs["fields"]["stream"], false);
    assert_eq!(obs["fields"]["status"], 502);
    assert_eq!(obs["fields"]["outcome"], "UpstreamError");
    assert_ms_none(&obs["fields"]["upstream_ms"], "上游不可达");

    let log = read_log(&gw).await;
    let secrets = vec![
        vk.clone(),
        gw.gateway_token.clone(),
        gw.upstream_key.clone(),
        body_marker.clone(),
        query_marker.clone(),
    ];
    assert_no_leaks(&log, &secrets, "上游不可达");
}

/// AC-2 / 查看点 4：上游响应头超时。固定 502 文案与 `x-request-id`，
/// 日志按同一编号落 `status=502`、`outcome=UpstreamError`、`upstream_ms` 为空，标记零命中。
#[tokio::test]
async fn headers_timeout_logs_upstream_error_with_request_id_and_no_leaks() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let hang = tokio::spawn(async move {
        let (_sock, _) = listener.accept().await.unwrap();
        tokio::time::sleep(Duration::from_secs(10)).await;
    });
    let vk = format!("aigateway-vk-{}", marker("vk"));
    let db = build_key_db(&vk, &[], None).await;
    let db_path = db.path.to_string_lossy().into_owned();
    let body_marker = marker("req-body");
    let query_marker = marker("query");
    let gw = spawn_with_vk(
        &db_path,
        &format!("http://{addr}"),
        &[("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "200")],
    )
    .await;

    let out = post_messages(&gw, &vk, &body_marker, &query_marker, false).await;
    assert_eq!(out.status, 502);
    assert!(!out.request_id.is_empty(), "502 响应必须带 x-request-id");
    assert_eq!(out.content_type, "application/json");
    assert_eq!(
        out.body,
        r#"{"type":"error","error":{"type":"api_error","message":"upstream unreachable"}}"#,
        "网关自身超时使用固定 Anthropic 错误信封"
    );
    assert!(
        !out.body.contains(&addr.to_string()),
        "固定文案不含上游地址"
    );

    let obs = wait_observation(&gw, &out.request_id).await;
    assert_eq!(obs["fields"]["path"], "/v1/messages");
    assert_eq!(obs["fields"]["status"], 502);
    assert_eq!(obs["fields"]["outcome"], "UpstreamError");
    assert_ms_none(&obs["fields"]["upstream_ms"], "响应头超时");

    let log = read_log(&gw).await;
    let secrets = vec![
        vk.clone(),
        gw.gateway_token.clone(),
        gw.upstream_key.clone(),
        body_marker.clone(),
        query_marker.clone(),
    ];
    assert_no_leaks(&log, &secrets, "响应头超时");
    hang.abort();
}

/// AC-2 / 查看点 4：流中途传输错误。客户端读到流错误且响应带 `x-request-id`；
/// 日志按同一编号落 `status=200`、`stream=true`、`outcome=UpstreamError`、`first_byte_ms` 有值，
/// 标记零命中。
#[tokio::test]
async fn midstream_transport_error_logs_upstream_error_with_request_id_and_no_leaks() {
    let addr = truncated_sse_upstream().await;
    let vk = format!("aigateway-vk-{}", marker("vk"));
    let db = build_key_db(&vk, &[], None).await;
    let db_path = db.path.to_string_lossy().into_owned();
    let body_marker = marker("req-body");
    let query_marker = marker("query");
    let gw = spawn_with_vk(&db_path, &format!("http://{addr}"), &[]).await;

    let out = post_messages(&gw, &vk, &body_marker, &query_marker, true).await;
    assert_eq!(out.status, 200);
    assert!(!out.request_id.is_empty(), "SSE 响应必须带 x-request-id");
    assert_eq!(out.content_type, "text/event-stream");
    assert!(
        out.read_error,
        "上游提前断开应让客户端读到流错误（已收到部分事件：{}）",
        out.body
    );
    assert!(
        out.body.contains("event: message_start"),
        "错误前已到达的事件应照常下行: {}",
        out.body
    );

    let obs = wait_observation(&gw, &out.request_id).await;
    assert_eq!(obs["fields"]["path"], "/v1/messages");
    assert_eq!(obs["fields"]["stream"], true);
    assert_eq!(obs["fields"]["status"], 200);
    assert_eq!(
        obs["fields"]["outcome"], "UpstreamError",
        "上游流中断应记 UpstreamError: {obs}"
    );
    assert!(ms_present(&obs["fields"]["upstream_ms"]), "{obs}");
    assert!(
        ms_present(&obs["fields"]["first_byte_ms"]),
        "流中断前已收到首字节应记录 first_byte_ms: {obs}"
    );

    let log = read_log(&gw).await;
    let secrets = vec![
        vk.clone(),
        gw.gateway_token.clone(),
        gw.upstream_key.clone(),
        body_marker.clone(),
        query_marker.clone(),
    ];
    assert_no_leaks(&log, &secrets, "流中途传输错误");
}
