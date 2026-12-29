//! #276 网关故障处理与熔断恢复（合并 #276/#277/#278/#305/#306/#307）的验收测试。
//!
//! 全程黑盒：真实网关子进程 + 可编程 TCP 假上游。关键证据是假上游侧的连接尝试次数，
//! 以及客户端看到的最终响应（状态码、错误类别、耗时）。所有参数调到短值并逐个用例隔离。
mod common;

use std::{
    net::SocketAddr,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};

use common::{read_log, spawn_gateway, TestGateway};
use serde_json::Value;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
};

const REQUEST_BODY: &str = r#"{"model":"deepseek-chat","messages":[]}"#;
const SSE_EVENT: &str = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"model\":\"deepseek-chat\",\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n";
const OK_JSON: &str = r#"{"model":"deepseek-chat","usage":{"input_tokens":1,"output_tokens":2}}"#;
const ERR400_BODY: &str =
    r#"{"type":"error","error":{"type":"invalid_request_error","message":"bad request"}}"#;
const ERR500_BODY: &str =
    r#"{"type":"error","error":{"type":"server_error","message":"upstream exploded"}}"#;

// ─── 可编程假上游 ────────────────────────────────────────────────────────────

#[derive(Clone, Copy)]
enum Behavior {
    /// 读完请求立即关闭（拿不到响应头 → 传输失败）。
    CloseAfterRead,
    /// 200 JSON 正常响应。
    RespondOk,
    /// 400 应用层错误响应（拿到响应头 → 上游存活）。
    Respond400,
    /// 500 应用层错误响应（拿到响应头 → 上游存活）。
    Respond500,
    /// 写了 200 响应头与少量 body 后断开（body 读取失败，但响应头已拿到）。
    TruncatedBody,
    /// 写 SSE 头与一个事件后关闭（流式中途断开）。
    SseThenClose,
    /// 写 SSE 头与一个事件后保持连接（用于持有半开探测或客户端中断）。
    SseHang,
    /// 接受连接、读完请求后一直不写响应头（上游挂起）。
    Silent,
}

async fn read_request(sock: &mut TcpStream) {
    let mut buf = vec![0u8; 65536];
    let mut total = 0usize;
    let head_end = loop {
        let n = match sock.read(&mut buf[total..]).await {
            Ok(n) => n,
            Err(_) => return,
        };
        if n == 0 {
            return;
        }
        total += n;
        if let Some(p) = find(&buf[..total], b"\r\n\r\n") {
            break p + 4;
        }
    };
    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
    let content_length: usize = head
        .lines()
        .find(|l| l.to_ascii_lowercase().starts_with("content-length:"))
        .and_then(|l| l.split(':').nth(1).unwrap().trim().parse().ok())
        .unwrap_or(0);
    let mut got = total - head_end;
    while got < content_length {
        match sock.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(n) => got += n,
        }
    }
}

fn find(hay: &[u8], needle: &[u8]) -> Option<usize> {
    hay.windows(needle.len()).position(|w| w == needle)
}

/// 起假上游：第 i 次连接用 `script[i]`，超出后用最后一个。
async fn spawn_fake(script: Vec<Behavior>) -> (SocketAddr, Arc<AtomicUsize>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let accepts = Arc::new(AtomicUsize::new(0));
    let counter = accepts.clone();
    tokio::spawn(async move {
        let mut i = 0usize;
        loop {
            let (mut sock, _) = match listener.accept().await {
                Ok(v) => v,
                Err(_) => break,
            };
            counter.fetch_add(1, Ordering::SeqCst);
            let behavior = script
                .get(i)
                .or_else(|| script.last())
                .copied()
                .unwrap_or(Behavior::CloseAfterRead);
            i += 1;
            tokio::spawn(async move {
                read_request(&mut sock).await;
                match behavior {
                    Behavior::CloseAfterRead => {
                        let _ = sock.shutdown().await;
                    }
                    Behavior::RespondOk => {
                        write_json(&mut sock, "200 OK", OK_JSON).await;
                    }
                    Behavior::Respond400 => {
                        write_json(&mut sock, "400 Bad Request", ERR400_BODY).await;
                    }
                    Behavior::Respond500 => {
                        write_json(&mut sock, "500 Internal Server Error", ERR500_BODY).await;
                    }
                    Behavior::TruncatedBody => {
                        let partial = "{\"model\":\"deepseek-chat\"";
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: 128\r\nconnection: close\r\n\r\n{partial}"
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    }
                    Behavior::SseThenClose => {
                        let head = "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncache-control: no-cache\r\nconnection: close\r\n\r\n";
                        let _ = sock.write_all(head.as_bytes()).await;
                        let _ = sock.write_all(SSE_EVENT.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    }
                    Behavior::SseHang => {
                        let head = "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncache-control: no-cache\r\n\r\n";
                        let _ = sock.write_all(head.as_bytes()).await;
                        let _ = sock.write_all(SSE_EVENT.as_bytes()).await;
                        let _ = sock.flush().await;
                        tokio::time::sleep(Duration::from_secs(30)).await;
                        let _ = sock.shutdown().await;
                    }
                    Behavior::Silent => {
                        tokio::time::sleep(Duration::from_secs(10)).await;
                        let _ = sock.shutdown().await;
                    }
                }
            });
        }
    });
    (addr, accepts)
}

async fn write_json(sock: &mut TcpStream, status: &str, body: &str) {
    let resp = format!(
        "HTTP/1.1 {status}\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = sock.write_all(resp.as_bytes()).await;
    let _ = sock.shutdown().await;
}

// ─── 请求、日志与等待辅助 ────────────────────────────────────────────────────

fn client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(5))
        .build()
        .unwrap()
}

async fn spawn(addr: SocketAddr, extra: &[(&str, &str)]) -> TestGateway {
    spawn_gateway(&format!("http://{addr}"), extra).await
}

fn post_builder(gw: &TestGateway, c: &reqwest::Client) -> reqwest::RequestBuilder {
    c.post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(REQUEST_BODY)
}

async fn post(gw: &TestGateway) -> (u16, String) {
    let resp = post_builder(gw, &client()).send().await.expect("send");
    let status = resp.status().as_u16();
    let body = resp.text().await.unwrap_or_default();
    (status, body)
}

fn x_request_id(resp: &reqwest::Response) -> String {
    resp.headers()
        .get("x-request-id")
        .expect("x-request-id response header")
        .to_str()
        .unwrap()
        .to_string()
}

fn is_observation(line: &str, request_id: &str, outcome: &str) -> bool {
    let Ok(v) = serde_json::from_str::<Value>(line) else {
        return false;
    };
    let fields = &v["fields"];
    if fields["message"] != "request" {
        return false;
    }
    if fields["request_id"] != request_id {
        return false;
    }
    fields["outcome"] == outcome
}

/// 等网关日志里出现指定请求的观测行（例如客户端断连后的收尾），避免用固定 sleep 猜时序。
async fn wait_observation(gw: &TestGateway, request_id: &str, outcome: &str) {
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        let log = read_log(gw).await;
        if log
            .lines()
            .any(|line| is_observation(line, request_id, outcome))
        {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "等待请求 {request_id} 的观测行 outcome={outcome} 超时；日志末尾：\n{}",
            tail(&log, 2048)
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

fn tail(s: &str, max: usize) -> &str {
    if s.len() <= max {
        s
    } else {
        &s[s.len() - max..]
    }
}

async fn wait_accepts(accepts: &AtomicUsize, expected: usize) {
    let deadline = Instant::now() + Duration::from_secs(2);
    while accepts.load(Ordering::SeqCst) < expected {
        assert!(
            Instant::now() < deadline,
            "等待上游连接数达到 {expected} 超时，当前 {}",
            accepts.load(Ordering::SeqCst)
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

// ─── AC-1：连续传输失败达到阈值后熔断并快速拒绝，不触达上游 ─────────────────

#[tokio::test]
async fn failures_below_threshold_forward_success_resets_and_threshold_rejects() {
    let (addr, accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::CloseAfterRead,
        Behavior::RespondOk,
        Behavior::CloseAfterRead,
        Behavior::CloseAfterRead,
        Behavior::RespondOk,
        Behavior::CloseAfterRead,
        Behavior::CloseAfterRead,
        Behavior::CloseAfterRead,
    ])
    .await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "3"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "60000"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    // 两次失败未达阈值仍转发；成功一次清零；再累计到 3 次才打开；打开后快速拒绝且不触达上游。
    let expected = [502, 502, 200, 502, 502, 200, 502, 502, 502, 503];
    for (i, want) in expected.iter().enumerate() {
        let (status, body) = post(&gw).await;
        assert_eq!(status, *want, "第 {} 次请求", i + 1);
        if *want == 502 {
            assert!(
                body.contains("upstream unreachable"),
                "上游不可用 502 应有独立错误体: {body}"
            );
        }
        if *want == 503 {
            assert!(
                body.contains("circuit_open"),
                "熔断快速拒绝必须与上游不可用可区分: {body}"
            );
            assert!(
                !body.contains("upstream unreachable"),
                "熔断响应不能复用上游不可用错误体: {body}"
            );
        }
    }
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        9,
        "前 9 次请求各触达上游一次，熔断打开后第 10 次不得再触达"
    );
}

#[tokio::test]
async fn http_error_after_headers_resets_failure_count() {
    let (addr, accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::CloseAfterRead,
        Behavior::Respond500,
        Behavior::CloseAfterRead,
        Behavior::CloseAfterRead,
        Behavior::RespondOk,
    ])
    .await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "3"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "60000"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let expected = [502, 502, 500, 502, 502, 200];
    for (i, want) in expected.iter().enumerate() {
        let (status, body) = post(&gw).await;
        assert_eq!(status, *want, "第 {} 次请求", i + 1);
        if *want == 500 {
            assert!(
                body.contains("server_error"),
                "500 响应体应原样返回: {body}"
            );
        }
    }
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        6,
        "500 已拿到响应头，应清零连续失败，后续两次失败不得触发熔断"
    );
}

#[tokio::test]
async fn body_error_after_response_headers_does_not_open_circuit() {
    let (addr, accepts) = spawn_fake(vec![Behavior::TruncatedBody, Behavior::RespondOk]).await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "60000"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let (s1, body1) = post(&gw).await;
    assert_eq!(s1, 502, "响应头已拿到但 body 截断，转发阶段返回 502");
    assert!(body1.contains("upstream unreachable"), "{body1}");
    let (s2, _) = post(&gw).await;
    assert_eq!(
        s2, 200,
        "响应头已视为上游存活，body 截断不得计入熔断（阈值 1 也不得打开）"
    );
    assert_eq!(accepts.load(Ordering::SeqCst), 2);
}

// ─── AC-2：熔断冷却后有限探测，探测成功恢复、失败重新打开 ──────────────────

#[tokio::test]
async fn half_open_probe_limit_blocks_extra_probes_until_successes_close_circuit() {
    let (addr, accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::CloseAfterRead,
        Behavior::SseHang,
        Behavior::RespondOk,
        Behavior::CloseAfterRead,
        Behavior::RespondOk,
    ])
    .await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "2"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "1000"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "2"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "1"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let (s1, _) = post(&gw).await;
    assert_eq!(s1, 502, "第一次失败未达阈值，仍转发");
    let (s2, _) = post(&gw).await;
    assert_eq!(s2, 502, "第二次失败达到阈值，熔断打开");
    let (s3, body3) = post(&gw).await;
    assert_eq!(s3, 503, "冷却未结束必须快速拒绝");
    assert!(body3.contains("circuit_open"), "{body3}");
    assert_eq!(accepts.load(Ordering::SeqCst), 2);

    tokio::time::sleep(Duration::from_millis(1100)).await;

    // 第一个探测拿到 SSE 响应头（成功计数 1/2），流仍被客户端持有，占住唯一探测名额。
    let resp = post_builder(&gw, &client()).send().await.unwrap();
    assert_eq!(resp.status(), 200);
    let probe_id = x_request_id(&resp);
    assert_eq!(accepts.load(Ordering::SeqCst), 3, "冷却后放行第一个探测");

    // 探测未完成时并发请求不得占用额外探测名额，也不得触达上游。
    let (a, b) = tokio::join!(post(&gw), post(&gw));
    for (status, body) in [a, b] {
        assert_eq!(status, 503, "半开探测名额用尽必须拒绝");
        assert!(body.contains("circuit_open"), "{body}");
    }
    assert_eq!(accepts.load(Ordering::SeqCst), 3, "并发请求不得穿透到上游");

    // 断开探测流，名额归还。
    drop(resp);
    wait_observation(&gw, &probe_id, "ClientDisconnected").await;

    // 第二个成功探测达到 half_open_successes=2，熔断关闭。
    let (s4, _) = post(&gw).await;
    assert_eq!(s4, 200, "名额归还后第二个探测应放行并关闭熔断");
    assert_eq!(accepts.load(Ordering::SeqCst), 4);

    // 关闭后单次失败（阈值 2）不会重新打开；若仍停在下半开，这次失败会立刻打开并拒绝下一次请求。
    let (s5, _) = post(&gw).await;
    assert_eq!(s5, 502, "关闭后单次失败仍正常转发");
    let (s6, _) = post(&gw).await;
    assert_eq!(
        s6, 200,
        "连续成功达到配置次数后必须关闭，单次失败不得重新打开"
    );
    assert_eq!(accepts.load(Ordering::SeqCst), 6);
}

#[tokio::test]
async fn half_open_probe_failure_reopens_circuit_immediately() {
    let (addr, accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::CloseAfterRead,
        Behavior::RespondOk,
        Behavior::RespondOk,
    ])
    .await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "300"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "2"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "1"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let (s1, _) = post(&gw).await;
    assert_eq!(s1, 502);
    assert_eq!(accepts.load(Ordering::SeqCst), 1);

    tokio::time::sleep(Duration::from_millis(360)).await;
    let (s2, _) = post(&gw).await;
    assert_eq!(s2, 502, "半开探测失败");
    assert_eq!(accepts.load(Ordering::SeqCst), 2);

    let (s3, body3) = post(&gw).await;
    assert_eq!(s3, 503, "探测失败后必须立即重新打开熔断");
    assert!(body3.contains("circuit_open"), "{body3}");
    assert_eq!(accepts.load(Ordering::SeqCst), 2, "重新打开后不得触达上游");

    // 重新打开后同样要等新一轮冷却结束才允许再次探测，连续成功达到次数后恢复。
    tokio::time::sleep(Duration::from_millis(360)).await;
    let (s4, _) = post(&gw).await;
    assert_eq!(s4, 200, "新一轮冷却结束后放行探测");
    let (s5, _) = post(&gw).await;
    assert_eq!(s5, 200, "第二次成功达到阈值后关闭");
    assert_eq!(accepts.load(Ordering::SeqCst), 4);
}

// ─── AC-3：半开探测名额在任何退出路径归还，旧轮次不影响新轮次 ────────────────

#[tokio::test]
async fn half_open_permit_is_released_when_client_disconnects_mid_stream() {
    let (addr, accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::SseHang,
        Behavior::RespondOk,
        Behavior::RespondOk,
    ])
    .await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "0"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "2"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "1"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let (s1, _) = post(&gw).await;
    assert_eq!(s1, 502);
    assert_eq!(accepts.load(Ordering::SeqCst), 1);

    let resp = post_builder(&gw, &client()).send().await.unwrap();
    assert_eq!(resp.status(), 200);
    let request_id = x_request_id(&resp);
    {
        use futures_util::StreamExt;
        let mut stream = resp.bytes_stream();
        let first = stream
            .next()
            .await
            .expect("应有首个分片")
            .expect("分片可读");
        assert!(
            String::from_utf8_lossy(&first).contains("message_start"),
            "应收到首个 SSE 事件"
        );
    }
    // stream 与 resp 已丢弃，模拟客户端中途断开。
    wait_observation(&gw, &request_id, "ClientDisconnected").await;

    let (s3, _) = post(&gw).await;
    assert_eq!(
        s3, 200,
        "断连必须归还名额，否则这里会被 503 拒绝并永久卡在半开"
    );
    let (s4, _) = post(&gw).await;
    assert_eq!(s4, 200);
    assert_eq!(accepts.load(Ordering::SeqCst), 4);
}

#[tokio::test]
async fn half_open_permit_is_released_when_client_cancels_before_headers() {
    let (addr, accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::Silent,
        Behavior::RespondOk,
    ])
    .await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "0"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "1"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "1"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "5000"),
        ],
    )
    .await;

    let (s1, _) = post(&gw).await;
    assert_eq!(s1, 502);
    assert_eq!(accepts.load(Ordering::SeqCst), 1);

    // 客户端直接断开原始 TCP 连接：此时网关正等 Silent 上游返回响应头，探测未完成。
    let mut sock = TcpStream::connect(gw.addr).await.unwrap();
    let raw = format!(
        "POST /v1/messages HTTP/1.1\r\nhost: {}\r\nauthorization: Bearer {}\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{}",
        gw.addr,
        gw.gateway_token,
        REQUEST_BODY.len(),
        REQUEST_BODY
    );
    sock.write_all(raw.as_bytes()).await.unwrap();
    wait_accepts(&accepts, 2).await;
    drop(sock);
    tokio::time::sleep(Duration::from_millis(300)).await;

    let (s3, _) = post(&gw).await;
    assert_eq!(s3, 200, "请求取消后名额必须归还，否则新的探测会被 503 拒绝");
    assert_eq!(accepts.load(Ordering::SeqCst), 3);
}

#[tokio::test]
async fn stale_round_permit_release_does_not_free_new_round_slots() {
    let (addr, accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::SseHang,
        Behavior::CloseAfterRead,
        Behavior::SseHang,
        Behavior::SseHang,
        Behavior::SseHang,
    ])
    .await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "0"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "3"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "2"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    // 1) 先打开熔断。
    let (s1, _) = post(&gw).await;
    assert_eq!(s1, 502);
    assert_eq!(accepts.load(Ordering::SeqCst), 1);

    // 2) 第一轮半开：探测 A 保持未结束（占用轮次 1 的名额），探测 B 失败回到 Open。
    let resp_a = post_builder(&gw, &client()).send().await.unwrap();
    assert_eq!(resp_a.status(), 200, "第一轮探测 A 拿到响应头");
    let id_a = x_request_id(&resp_a);
    let (s_b, _) = post(&gw).await;
    assert_eq!(s_b, 502, "第一轮探测 B 失败，熔断重新打开");
    assert_eq!(accepts.load(Ordering::SeqCst), 3);

    // 3) 第二轮半开：冷却为 0，探测 C、D 占满 half_open_permits=2 与两个成功计数（阈值 3）。
    let resp_c = post_builder(&gw, &client()).send().await.unwrap();
    assert_eq!(resp_c.status(), 200, "第二轮探测 C 拿到响应头");
    let resp_d = post_builder(&gw, &client()).send().await.unwrap();
    assert_eq!(resp_d.status(), 200, "第二轮探测 D 拿到响应头");
    assert_eq!(accepts.load(Ordering::SeqCst), 5);

    // 4) 第一轮探测 A 晚到结束：归还的是轮次 1 的名额，不得释放第二轮的名额。
    drop(resp_a);
    wait_observation(&gw, &id_a, "ClientDisconnected").await;

    // 5) 第二轮名额已满（2/2），新请求必须被拒绝；若旧轮次误释放名额，这里会放行并触达上游。
    let (s_e, body_e) = post(&gw).await;
    assert_eq!(s_e, 503, "旧轮次晚到归还不能释放新一轮名额");
    assert!(body_e.contains("circuit_open"), "{body_e}");
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        5,
        "新一轮探测名额已满时不得再触达上游"
    );
    drop(resp_c);
    drop(resp_d);
}

// ─── AC-4：上游挂起或连不上时在可预期时间内快速失败 ────────────────────────

#[tokio::test]
async fn unreachable_upstream_port_fails_fast_with_502() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    drop(listener);
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "200"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "300"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ],
    )
    .await;

    let started = Instant::now();
    let (status, body) = post(&gw).await;
    let elapsed = started.elapsed();
    assert_eq!(status, 502);
    assert!(body.contains("upstream unreachable"), "{body}");
    assert!(
        elapsed < Duration::from_secs(2),
        "无监听端口应在可预期时间内失败，实际 {elapsed:?}"
    );
}

#[tokio::test]
async fn silent_upstream_headers_timeout_fails_fast_with_502() {
    let (addr, accepts) = spawn_fake(vec![Behavior::Silent]).await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "300"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ],
    )
    .await;

    let started = Instant::now();
    let (status, body) = post(&gw).await;
    let elapsed = started.elapsed();
    assert_eq!(status, 502);
    assert!(body.contains("upstream unreachable"), "{body}");
    assert!(
        elapsed >= Duration::from_millis(200),
        "应等满配置的响应头超时才失败，实际 {elapsed:?}"
    );
    assert!(
        elapsed < Duration::from_secs(2),
        "上游挂起时应在可预期时间内失败，实际 {elapsed:?}"
    );
    assert_eq!(accepts.load(Ordering::SeqCst), 1);
}

// ─── AC-5：未拿到响应头前的瞬时连接故障按配置重试救回 ──────────────────────

#[tokio::test]
async fn transient_pre_header_failure_is_retried_and_succeeds() {
    let (addr, accepts) = spawn_fake(vec![Behavior::CloseAfterRead, Behavior::RespondOk]).await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "1"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let (status, body) = post(&gw).await;
    assert_eq!(status, 200, "第一次连接失败后应被重试救回");
    assert!(body.contains("deepseek-chat"), "{body}");
    assert_eq!(accepts.load(Ordering::SeqCst), 2, "应恰好尝试两次连接");
}

#[tokio::test]
async fn persistent_pre_header_failure_attempts_max_retries_plus_one_then_502() {
    let (addr, accepts) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "1"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let (status, body) = post(&gw).await;
    assert_eq!(status, 502);
    assert!(body.contains("upstream unreachable"), "{body}");
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        2,
        "重试一次时总共只尝试两次"
    );
}

#[tokio::test]
async fn zero_retries_attempts_once_even_if_second_connection_would_succeed() {
    let (addr, accepts) = spawn_fake(vec![Behavior::CloseAfterRead, Behavior::RespondOk]).await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let (status, body) = post(&gw).await;
    assert_eq!(status, 502);
    assert!(body.contains("upstream unreachable"), "{body}");
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        1,
        "重试次数为 0 时只尝试一次，不得碰第二次连接"
    );
}

// ─── AC-6：上游已返回响应头或响应已开始后绝不重试 ──────────────────────────

#[tokio::test]
async fn application_error_responses_are_not_retried() {
    let (addr, accepts) = spawn_fake(vec![
        Behavior::Respond400,
        Behavior::Respond500,
        Behavior::RespondOk,
    ])
    .await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "3"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let (s1, b1) = post(&gw).await;
    assert_eq!(s1, 400);
    assert!(b1.contains("invalid_request_error"), "{b1}");
    assert_eq!(accepts.load(Ordering::SeqCst), 1, "400 不重试");

    let (s2, b2) = post(&gw).await;
    assert_eq!(s2, 500);
    assert!(b2.contains("server_error"), "{b2}");
    assert_eq!(accepts.load(Ordering::SeqCst), 2, "500 不重试");
}

#[tokio::test]
async fn stream_started_disconnect_is_not_retried() {
    let (addr, accepts) = spawn_fake(vec![Behavior::SseThenClose, Behavior::RespondOk]).await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "3"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let resp = post_builder(&gw, &client()).send().await.unwrap();
    assert_eq!(resp.status(), 200);
    let body = resp.text().await.unwrap_or_default();
    assert!(
        body.contains("message_start"),
        "客户端应收到已发出的 SSE 事件: {body}"
    );
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        1,
        "流已开始后上游中途断开也不得重发请求"
    );
}

#[tokio::test]
async fn client_abort_mid_stream_does_not_retry_upstream() {
    let (addr, accepts) = spawn_fake(vec![Behavior::SseHang, Behavior::RespondOk]).await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "3"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let resp = post_builder(&gw, &client()).send().await.unwrap();
    assert_eq!(resp.status(), 200);
    let request_id = x_request_id(&resp);
    {
        use futures_util::StreamExt;
        let mut stream = resp.bytes_stream();
        let first = stream
            .next()
            .await
            .expect("应有首个分片")
            .expect("分片可读");
        assert!(String::from_utf8_lossy(&first).contains("message_start"));
    }
    wait_observation(&gw, &request_id, "ClientDisconnected").await;
    tokio::time::sleep(Duration::from_millis(300)).await;
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        1,
        "客户端读取中断不得导致网关重新向上游发请求"
    );
}

#[tokio::test]
async fn truncated_non_stream_body_is_not_retried() {
    let (addr, accepts) = spawn_fake(vec![Behavior::TruncatedBody, Behavior::RespondOk]).await;
    let gw = spawn(
        addr,
        &[
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "3"),
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ],
    )
    .await;

    let (status, body) = post(&gw).await;
    assert_eq!(status, 502, "响应头已返回，body 截断按转发失败返回 502");
    assert!(body.contains("upstream unreachable"), "{body}");
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        1,
        "响应已开始后 body 失败不得重试"
    );
}
