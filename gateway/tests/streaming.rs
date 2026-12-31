//! T022：用真实 TCP 分片证明流式透传的正确性。
//!
//! wiremock 控制不了分片时序，所以自建最小 TCP 假上游：接受连接 → 读请求 → 按 script 写响应。
//! 每个用例独立起网关 + 假上游，互不干扰。
//!
//! 覆盖：分片不当作事件边界 / ping 与注释行保留 / 顺序 / 提前 EOF 不补造 /
//! 客户端断连取消上游（FR-009）/ 20 轮零丢失零重排零伪造（NFR-003）/ 错误与 307 透传。
mod common;

use std::{
    sync::{Arc, Mutex},
    time::Duration,
};

use common::{mock_upstream, read_log, spawn_gateway, TestGateway};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
};

/// 假上游的脚本步骤。
enum Step {
    Bytes(Vec<u8>),
    Sleep(Duration),
    Close,
}

/// 假上游记录的事件，供 Cancel 用例断言。
#[derive(Default)]
struct ServerLog {
    /// 每次 write 成功的时间戳（毫秒，相对启动）。
    writes: Vec<u64>,
    /// write 返回错误的时间戳（BrokenPipe / ConnectionReset）。
    errors: Vec<u64>,
}

/// 起一个 TCP 假上游，按 script 写 SSE 响应。返回 (地址, 句柄, 日志)。
async fn sse_upstream(
    script: Vec<Step>,
) -> (
    std::net::SocketAddr,
    tokio::task::JoinHandle<()>,
    Arc<Mutex<ServerLog>>,
) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let log = Arc::new(Mutex::new(ServerLog::default()));
    let log2 = log.clone();
    let handle = tokio::spawn(async move {
        let (mut sock, _) = listener.accept().await.unwrap();
        // 读请求头直到空行，再按 Content-Length 读完 body（避免 RST）
        let mut buf = vec![0u8; 65536];
        let mut total = 0;
        let head_end = loop {
            let n = sock.read(&mut buf[total..]).await.unwrap();
            if n == 0 {
                break total;
            }
            total += n;
            if let Some(p) = find_subslice(&buf[..total], b"\r\n\r\n") {
                break p + 4;
            }
        };
        let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
        let cl: usize = head
            .lines()
            .find(|l| l.to_ascii_lowercase().starts_with("content-length:"))
            .and_then(|l| l.split(':').nth(1).unwrap().trim().parse().ok())
            .unwrap_or(0);
        let mut got = total - head_end;
        while got < cl {
            let n = sock.read(&mut buf).await.unwrap();
            if n == 0 {
                break;
            }
            got += n;
        }
        // 写响应头
        let _ = sock.write_all(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncache-control: no-cache\r\n\r\n").await;
        let started = std::time::Instant::now();
        for step in script {
            match step {
                Step::Bytes(b) => match sock.write_all(&b).await {
                    Ok(_) => log2
                        .lock()
                        .unwrap()
                        .writes
                        .push(started.elapsed().as_millis() as u64),
                    Err(_) => {
                        log2.lock()
                            .unwrap()
                            .errors
                            .push(started.elapsed().as_millis() as u64);
                        break;
                    }
                },
                Step::Sleep(d) => tokio::time::sleep(d).await,
                Step::Close => break,
            }
        }
        let _ = sock.shutdown().await;
    });
    (addr, handle, log)
}

fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
    hay.windows(needle.len()).position(|w| w == needle)
}

/// 生成一条 Anthropic Messages SSE 事件。
fn sse(event: &str, data: &str) -> Vec<u8> {
    format!("event: {event}\ndata: {data}\n\n").into_bytes()
}

/// 一次完整的文本响应脚本（≥ 30 个事件，含 ping 与注释行）。
fn full_script() -> Vec<(Vec<u8>, bool)> {
    // (字节, 是否是 message_stop)
    let mut v: Vec<(Vec<u8>, bool)> = vec![];
    v.push((
        sse(
            "message_start",
            r#"{"type":"message_start","message":{"id":"msg_1","role":"assistant"}}"#,
        ),
        false,
    ));
    v.push((
        sse(
            "content_block_start",
            r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
        ),
        false,
    ));
    for i in 0..14 {
        v.push((sse("content_block_delta", &format!(r#"{{"type":"content_block_delta","index":0,"delta":{{"type":"text_delta","text":"chunk {i} "}}}}"#)), false));
    }
    v.push((sse("ping", r#"{"type":"ping"}"#), false));
    v.push((b": keep-alive\n\n".to_vec(), false)); // 注释行
    v.push((sse("ping", r#"{"type":"ping"}"#), false));
    v.push((
        sse(
            "content_block_stop",
            r#"{"type":"content_block_stop","index":0}"#,
        ),
        false,
    ));
    // 工具调用
    v.push((sse("content_block_start", r#"{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_1","name":"read","input":{}}}"#), false));
    for i in 0..6 {
        v.push((sse("content_block_delta", &format!(r#"{{"type":"content_block_delta","index":1,"delta":{{"type":"input_json_delta","partial_json":"\"k{i}\":"}}}}"#)), false));
    }
    v.push((
        sse(
            "content_block_stop",
            r#"{"type":"content_block_stop","index":1}"#,
        ),
        false,
    ));
    v.push((sse("message_delta", r#"{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":42}}"#), false));
    v.push((sse("message_stop", r#"{"type":"message_stop"}"#), true));
    v
}

async fn spawn_against(addr: std::net::SocketAddr) -> TestGateway {
    spawn_gateway(&format!("http://{addr}"), &[]).await
}

/// 用 reqwest 收完整个流，返回拼接后的字节。
async fn drain_stream(gw: &TestGateway) -> Vec<u8> {
    let client = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .unwrap();
    let mut resp = client
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .body(r#"{"model":"deepseek-flash","stream":true}"#)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
    assert_eq!(
        resp.headers().get("content-type").unwrap(),
        "text/event-stream"
    );
    let mut out = Vec::new();
    while let Some(chunk) = resp.chunk().await.unwrap() {
        out.extend_from_slice(&chunk);
    }
    out
}

// ─── 用例 ────────────────────────────────────────────────────────────────────

/// 分片不当作事件边界：一个事件拆成 7 个 TCP 写（含多字节 UTF-8 中间），拼接后字节相等。
#[tokio::test]
async fn fragmented_event_is_reassembled_byte_identical() {
    let event = sse(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你好 🌍"}}"#,
    );
    // 在 7 个位置切：event: / data: / JSON 中间 / UTF-8 中间
    let cuts = [7, 14, 40, 60, 63, 70, 85];
    let mut script = Vec::new();
    let mut prev = 0;
    for &c in &cuts {
        script.push(Step::Bytes(event[prev..c].to_vec()));
        script.push(Step::Sleep(Duration::from_millis(5)));
        prev = c;
    }
    script.push(Step::Bytes(event[prev..].to_vec()));
    script.push(Step::Close);

    let (addr, h, _) = sse_upstream(script).await;
    let gw = spawn_against(addr).await;
    let got = drain_stream(&gw).await;
    assert_eq!(got, event);
    h.await.unwrap();
}

/// ping 与注释行各 3 次都要保留（按子串计数）。
#[tokio::test]
async fn ping_and_comment_lines_are_preserved() {
    let ping = sse("ping", r#"{"type":"ping"}"#);
    let comment = b": keep-alive\n\n".to_vec();
    let mut script = Vec::new();
    for _ in 0..3 {
        script.push(Step::Bytes(ping.clone()));
        script.push(Step::Bytes(comment.clone()));
    }
    script.push(Step::Close);
    let (addr, h, _) = sse_upstream(script).await;
    let gw = spawn_against(addr).await;
    let got = drain_stream(&gw).await;
    assert_eq!(count_subslice(&got, &ping), 3);
    assert_eq!(count_subslice(&got, &comment), 3);
    h.await.unwrap();
}

fn count_subslice(hay: &[u8], needle: &[u8]) -> usize {
    if needle.is_empty() {
        return 0;
    }
    hay.windows(needle.len()).filter(|w| *w == needle).count()
}

/// 20 个不同 index 的事件交替，客户端字节与 script 拼接完全一致。
#[tokio::test]
async fn event_order_is_preserved() {
    let mut script = Vec::new();
    let mut expected = Vec::new();
    for i in 0..20 {
        let b = sse(
            "content_block_delta",
            &format!(r#"{{"type":"content_block_delta","index":{i}}}"#),
        );
        script.push(Step::Bytes(b.clone()));
        expected.extend_from_slice(&b);
    }
    script.push(Step::Close);
    let (addr, h, _) = sse_upstream(script).await;
    let gw = spawn_against(addr).await;
    let got = drain_stream(&gw).await;
    assert_eq!(got, expected);
    h.await.unwrap();
}

/// 提前 EOF：上游只发 message_start + 一个 delta 就关，客户端**不得**收到 message_stop。
#[tokio::test]
async fn early_eof_does_not_fabricate_message_stop() {
    let a = sse("message_start", r#"{"type":"message_start"}"#);
    let b = sse(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0}"#,
    );
    let mut expected = Vec::new();
    expected.extend_from_slice(&a);
    expected.extend_from_slice(&b);
    let script = vec![Step::Bytes(a), Step::Bytes(b), Step::Close];
    let (addr, h, _) = sse_upstream(script).await;
    let gw = spawn_against(addr).await;
    let got = drain_stream(&gw).await;
    assert_eq!(
        got, expected,
        "must be exactly the two events, nothing more"
    );
    assert!(
        !contains(&got, b"message_stop"),
        "gateway must not fabricate message_stop"
    );
    h.await.unwrap();
}

fn contains(hay: &[u8], needle: &[u8]) -> bool {
    find_subslice(hay, needle).is_some()
}

/// FR-009：客户端读 2 个事件后 drop，假上游在 1s 内观察到写错误。
#[tokio::test]
async fn client_disconnect_cancels_upstream() {
    let ev = sse("content_block_delta", r#"{"type":"content_block_delta"}"#);
    let mut script = Vec::new();
    for _ in 0..10 {
        script.push(Step::Bytes(ev.clone()));
        script.push(Step::Sleep(Duration::from_millis(100)));
    }
    script.push(Step::Close);
    let (addr, h, log) = sse_upstream(script).await;
    let gw = spawn_against(addr).await;

    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    let mut resp = client
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .body("{}")
        .send()
        .await
        .unwrap();
    // 读 2 个 chunk 然后 drop
    let _ = resp.chunk().await.unwrap().unwrap();
    let _ = resp.chunk().await.unwrap().unwrap();
    drop(resp);

    // 等假上游写完（它会在 BrokenPipe 时 break）
    let deadline = std::time::Instant::now() + Duration::from_secs(2);
    loop {
        if !log.lock().unwrap().errors.is_empty() {
            break;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "upstream never observed the disconnect"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    h.await.unwrap();
}

/// NFR-003 硬断言：20 轮零丢失零重排零伪造。
#[tokio::test]
async fn twenty_rounds_no_loss_no_reorder_no_fabrication() {
    let events = full_script();
    assert!(
        events.len() >= 30,
        "script must have >= 30 events, got {}",
        events.len()
    );
    let mut expected = Vec::new();
    for (b, _) in &events {
        expected.extend_from_slice(b);
    }
    // 用和 got 同样的字节计数方式——script 里 message_stop 出现 2 次（event: 行 + data: 行），
    // got 里也应是 2 次。用「标记为 true 的事件数」会错配。
    let stops_in_script = count_subslice(&expected, b"message_stop");

    let (mut lost, mut reordered, mut fabricated) = (0, 0, 0);
    let mut first_byte_latencies = Vec::new();
    for round in 0..20 {
        let script = events
            .iter()
            .map(|(b, _)| Step::Bytes(b.clone()))
            .chain(std::iter::once(Step::Close))
            .collect();
        let (addr, h, _) = sse_upstream(script).await;
        let gw = spawn_against(addr).await;
        let t0 = std::time::Instant::now();
        let got = drain_stream(&gw).await;
        first_byte_latencies.push(t0.elapsed());
        h.await.unwrap();
        if got.len() < expected.len() {
            lost += 1;
        }
        if got != expected {
            reordered += 1;
        }
        if count_subslice(&got, b"message_stop") != stops_in_script {
            fabricated += 1;
        }
        let _ = round;
    }
    eprintln!("20 rounds: lost={lost} reordered={reordered} fabricated={fabricated}; first-byte latencies: {:?}", first_byte_latencies.iter().map(|d| d.as_millis()).collect::<Vec<_>>());
    assert_eq!((lost, reordered, fabricated), (0, 0, 0));
}

/// 非流式错误透传：429 + 重试头 + 错误体，status / 头 / body 全部原样。
#[tokio::test]
async fn non_stream_error_passes_through_verbatim() {
    use wiremock::{matchers::method, Mock, ResponseTemplate};
    let (up, base) = mock_upstream().await;
    let body = r#"{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}"#;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(429)
                .insert_header("retry-after", "30")
                .insert_header("x-should-retry", "true")
                .insert_header("anthropic-ratelimit-unified-reset", "2026-01-01T00:00:00Z")
                .set_body_string(body),
        )
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;
    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    let resp = client
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .body("{}")
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 429);
    assert_eq!(resp.headers().get("retry-after").unwrap(), "30");
    assert_eq!(resp.headers().get("x-should-retry").unwrap(), "true");
    assert_eq!(
        resp.headers()
            .get("anthropic-ratelimit-unified-reset")
            .unwrap(),
        "2026-01-01T00:00:00Z"
    );
    assert_eq!(resp.bytes().await.unwrap(), body.as_bytes());
}

/// 307 透传：status 与 Location 原样（WP06 会更严格地断言「第二个 host 零请求」）。
#[tokio::test]
async fn redirect_passes_through_with_location() {
    use wiremock::{matchers::method, Mock, ResponseTemplate};
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(307)
                .insert_header("location", "https://elsewhere.example/v1/messages"),
        )
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;
    let client = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .unwrap();
    let resp = client
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .body("{}")
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 307);
    assert_eq!(
        resp.headers().get("location").unwrap(),
        "https://elsewhere.example/v1/messages"
    );
}

/// SC-003 硬断言：400 / 401 / 429 / 500 各 3 个错误体 = 12 个样例，
/// 状态码 + body 字节 + 重试头全部原样透传（字节相等，不是 JSON 等价）。
///
/// 自检：把 `relay` 的 429 改成网关自己的 502 → 3 个 429 样例必须失败（matched < 12）。
#[tokio::test]
async fn upstream_errors_pass_through_verbatim() {
    use wiremock::{matchers::method, Mock, ResponseTemplate};

    let samples: [(&str, Vec<u8>); 3] = [
        (
            "anthropic-json",
            br#"{"type":"error","error":{"type":"invalid_request_error","message":"bad request"}}"#
                .to_vec(),
        ),
        ("html", b"<html><body>upstream boom</body></html>".to_vec()),
        ("empty", Vec::new()),
    ];
    let statuses: [u16; 4] = [400, 401, 429, 500];

    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    let mut matched = 0usize;
    for &status in &statuses {
        for (label, body) in &samples {
            let (up, base) = mock_upstream().await;
            let mut tmpl = ResponseTemplate::new(status).set_body_bytes(body.clone());
            if status == 429 {
                tmpl = tmpl
                    .insert_header("retry-after", "30")
                    .insert_header("x-should-retry", "true")
                    .insert_header("anthropic-ratelimit-unified-reset", "2026-01-01T00:00:00Z");
            }
            Mock::given(method("POST"))
                .respond_with(tmpl)
                .mount(&up)
                .await;
            let gw = spawn_gateway(&base, &[]).await;

            let resp = client
                .post(format!("{}/v1/messages", gw.base))
                .header("authorization", format!("Bearer {}", gw.gateway_token))
                .body("{}")
                .send()
                .await
                .unwrap();

            let got_status = resp.status().as_u16();
            let headers_ok = if status == 429 {
                resp.headers()
                    .get("retry-after")
                    .map(|v| v.to_str().unwrap_or("") == "30")
                    .unwrap_or(false)
                    && resp
                        .headers()
                        .get("x-should-retry")
                        .map(|v| v.to_str().unwrap_or("") == "true")
                        .unwrap_or(false)
                    && resp
                        .headers()
                        .get("anthropic-ratelimit-unified-reset")
                        .map(|v| v.to_str().unwrap_or("") == "2026-01-01T00:00:00Z")
                        .unwrap_or(false)
            } else {
                true
            };
            let got_body = resp.bytes().await.unwrap();
            if got_status == status && got_body.as_ref() == body.as_slice() && headers_ok {
                matched += 1;
            } else {
                eprintln!("MISMATCH status={status} sample={label} got_status={got_status} got_len={} want_len={} headers_ok={headers_ok}", got_body.len(), body.len());
            }
        }
    }
    assert_eq!(matched, 12);
}

/// AC-1 / 查看点 1：原生直通流中上游 `event: error` 专用用例。
/// 上游错误事件的字节（含错误类型、消息与 URL）逐字节到达客户端，不改写、不遮蔽，
/// 不补造 message_stop；响应带 x-request-id，网关日志不记录上游错误正文。
#[tokio::test]
async fn midstream_error_event_passes_through_verbatim() {
    let sentinel = uuid::Uuid::new_v4().simple().to_string();
    let error_url = format!("https://upstream.internal/v1/messages?key=SENTINEL-{sentinel}");
    let started = sse(
        "message_start",
        r#"{"type":"message_start","message":{"id":"msg_1","role":"assistant"}}"#,
    );
    let delta = sse(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"partial"}}"#,
    );
    let error = sse(
        "error",
        &format!(
            r#"{{"type":"error","error":{{"type":"overloaded_error","message":"upstream exploded at {error_url}"}}}}"#
        ),
    );
    let mut expected = Vec::new();
    for chunk in [&started, &delta, &error] {
        expected.extend_from_slice(chunk);
    }
    let script = vec![
        Step::Bytes(started),
        Step::Bytes(delta),
        Step::Bytes(error),
        Step::Close,
    ];
    let (addr, h, _) = sse_upstream(script).await;
    let gw = spawn_against(addr).await;
    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    let mut resp = client
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .body(r#"{"model":"deepseek-flash","stream":true}"#)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
    assert_eq!(
        resp.headers().get("content-type").unwrap(),
        "text/event-stream"
    );
    let request_id = resp
        .headers()
        .get("x-request-id")
        .expect("SSE 响应必须带 x-request-id")
        .to_str()
        .unwrap()
        .to_string();
    let mut got = Vec::new();
    while let Some(chunk) = resp.chunk().await.unwrap() {
        got.extend_from_slice(&chunk);
    }
    assert_eq!(
        got, expected,
        "上游流中 error 事件必须逐字节原样透传，不改写 URL 或消息"
    );
    assert!(
        !contains(&got, b"message_stop"),
        "网关不得补造 message_stop"
    );
    let text = String::from_utf8(got).unwrap();
    let data_line = text
        .lines()
        .skip_while(|line| *line != "event: error")
        .nth(1)
        .expect("应有 event: error 事件");
    let payload: serde_json::Value = serde_json::from_str(
        data_line
            .strip_prefix("data: ")
            .expect("error 事件应有 data 行"),
    )
    .expect("error 事件数据是 JSON");
    assert_eq!(payload["type"], "error");
    assert_eq!(payload["error"]["type"], "overloaded_error");
    assert_eq!(
        payload["error"]["message"],
        format!("upstream exploded at {error_url}")
    );
    assert!(text.contains(&error_url), "上游 URL 必须原样保留");
    h.await.unwrap();

    tokio::time::sleep(Duration::from_millis(200)).await;
    let log = read_log(&gw).await;
    assert!(
        log.lines().any(|line| {
            serde_json::from_str::<serde_json::Value>(line)
                .ok()
                .is_some_and(|v| {
                    v["fields"]["message"] == "request"
                        && v["fields"]["request_id"] == request_id.as_str()
                })
        }),
        "SSE 请求观测行应按 x-request-id 可关联"
    );
    assert!(
        !log.contains(&sentinel),
        "网关日志不得记录上游错误正文中的哨兵"
    );
    assert!(
        !log.contains("upstream.internal"),
        "网关日志不得记录上游错误正文中的 URL"
    );
}

/// AC-1 / 查看点 1：原生直通非流式上游错误体（含 URL）逐字节对照。
/// 400/401/429/500 的 Anthropic 错误信封状态、错误类型/消息与 URL 均原样到达，
/// 不被改写或遮蔽；响应带网关 x-request-id 且保留上游 request-id。
#[tokio::test]
async fn upstream_error_body_with_url_passes_through_byte_identical() {
    use wiremock::{matchers::method, Mock, ResponseTemplate};
    let cases = [
        (400u16, "invalid_request_error", "bad request at"),
        (401, "authentication_error", "invalid key at"),
        (429, "rate_limit_error", "slow down at"),
        (500, "api_error", "server boom at"),
    ];
    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    for (status, error_type, prefix) in cases {
        let sentinel = uuid::Uuid::new_v4().simple().to_string();
        let url = format!("https://upstream.internal/v1/messages?key=SENTINEL-{sentinel}");
        let message = format!("{prefix} {url}");
        let body = format!(
            r#"{{"type":"error","error":{{"type":"{error_type}","message":"{message}"}}}}"#
        );
        let upstream_request_id = format!("upstream-err-{status}");
        let (up, base) = mock_upstream().await;
        Mock::given(method("POST"))
            .respond_with(
                ResponseTemplate::new(status)
                    .insert_header("request-id", upstream_request_id.clone())
                    .set_body_raw(body.as_bytes().to_vec(), "application/json"),
            )
            .mount(&up)
            .await;
        let gw = spawn_gateway(&base, &[]).await;
        let resp = client
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", format!("Bearer {}", gw.gateway_token))
            .header("content-type", "application/json")
            .body("{}")
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status().as_u16(), status);
        assert_eq!(
            resp.headers()
                .get("content-type")
                .and_then(|v| v.to_str().ok()),
            Some("application/json")
        );
        assert_eq!(
            resp.headers()
                .get("request-id")
                .and_then(|v| v.to_str().ok()),
            Some(upstream_request_id.as_str()),
            "上游 request-id 应原样透传"
        );
        let request_id = resp
            .headers()
            .get("x-request-id")
            .expect("错误响应必须带 x-request-id")
            .to_str()
            .unwrap()
            .to_string();
        assert_ne!(request_id, upstream_request_id);
        let got = resp.bytes().await.unwrap();
        assert_eq!(
            got.as_ref(),
            body.as_bytes(),
            "状态 {status}: 上游错误体必须逐字节原样透传"
        );
        let v: serde_json::Value = serde_json::from_slice(&got).unwrap();
        assert_eq!(v["type"], "error");
        assert_eq!(v["error"]["type"], error_type);
        assert_eq!(v["error"]["message"], message, "错误消息与 URL 不得改写");
        assert!(v["error"]["message"].as_str().unwrap().contains(&url));
        assert!(!String::from_utf8_lossy(&got).contains("[redacted-url]"));
    }
}
