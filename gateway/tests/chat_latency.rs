//! chat 转换路径的三条统计型测量 + `/v1/messages` 直通基线对照。
//!
//! 与 `tests/latency.rs` 的关系：那两个用例打的是 `/v1/messages` **直通**链路；
//! 本文件给 `/v1/chat/completions` **转换**路径补上同口径的测量，并在同一次运行里
//! 打印直通基线，好知道「转换本身贵多少」（设计文档要求直通单独测一组基线）。
//!
//! 反作弊三条（沿用 `tests/latency.rs`，C-002）：
//! 1. `t_up` 在假上游 `write_all` **返回之后**取；
//! 2. 前 10 次预热不计入；
//! 3. `NFR_LATENCY_SKIP=1` 显式打印 `SKIPPED`（不用 `#[ignore]`，那会被遗忘）。
//!
//! 串行（C-004）：三条测量共用一个进程内异步互斥锁，避免互相抢 CPU 造成假失败。
//! 不改 `gateway/src/**`（C-001）：本文件只加测试。
//!
//! 三条测量都走 `spawn_chat_gateway`（虚拟 key 库）——生产形态带身份解析，
//! 这部分开销要算进「网关附加延迟」。**直通基线也必须用虚拟 key**：声明了 key 库之后
//! 静态 token 不再用于鉴权（`gateway/src/request_ctx.rs`），用错会得到一串 401。
//!
//! `GATEWAY_UPSTREAM_MAX_RETRIES=0`：上游重试会让一次请求产生多个上游时间戳，
//! 样本会错位；关掉重试，让它变成响亮的失败。
mod common;

use std::{
    collections::VecDeque,
    net::SocketAddr,
    sync::Arc,
    time::{Duration, Instant},
};

use common::{chat_client, spawn_chat_gateway, CHAT_KEY};
use serde_json::Value;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::{mpsc, Mutex},
};

/// 三条测量串行执行（C-004）。用异步锁：同步锁的 guard 跨 `.await` 会被 clippy 拦。
static SERIAL: Mutex<()> = Mutex::const_new(());

fn skipped() -> bool {
    if std::env::var("NFR_LATENCY_SKIP").as_deref() == Ok("1") {
        println!("SKIPPED (NFR_LATENCY_SKIP=1)");
        return true;
    }
    false
}

/// (min, median, p95, max)，单位与输入相同。p95 取 `ceil(n*0.95)-1` 下标（n=100 → sorted[94]）。
fn stats(mut v: Vec<u128>) -> (u128, u128, u128, u128) {
    v.sort_unstable();
    let p95 = ((v.len() as f64) * 0.95).ceil() as usize - 1;
    (v[0], v[v.len() / 2], v[p95], v[v.len() - 1])
}

fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
    hay.windows(needle.len()).position(|w| w == needle)
}

/// 测量用例单个请求的超时：网关或假上游挂住时必须明确失败，不能无限等待。
const REQUEST_TIMEOUT: Duration = Duration::from_secs(10);

/// 带超时读下一个分片：`None` 表示流正常结束，超时或传输错误直接失败。
async fn next_chunk(resp: &mut reqwest::Response, label: &str) -> Option<bytes::Bytes> {
    match tokio::time::timeout(REQUEST_TIMEOUT, resp.chunk()).await {
        Ok(Ok(chunk)) => chunk,
        Ok(Err(e)) => panic!("{label} 读取分片失败: {e}"),
        Err(_) => panic!(
            "{label} 超过 {}s 未返回分片（疑似挂死）",
            REQUEST_TIMEOUT.as_secs()
        ),
    }
}

// ─── 可重复的脚本化假上游（T001）────────────────────────────────────────────

/// 假上游的一个动作。
#[derive(Clone)]
enum Step {
    /// 写一段字节（响应头或一个 SSE 事件）。
    Bytes(Vec<u8>),
    /// 等待一段时间。
    Sleep(Duration),
    /// 记下「上游写出第一个可转发事件」的时刻。
    ///
    /// 必须排在那个事件的 `Bytes` **之后**（反作弊第 1 条）。
    Mark,
}

/// 每条连接的上游时刻：首个可转发事件写出时刻与整段脚本写完（上游流结束）时刻。
///
/// 用一个结构体整条发送，避免两条时间戳被拆到不同连接上配对。
#[derive(Clone, Copy, Debug)]
struct UpstreamTimes {
    first_event: Option<Instant>,
    stream_end: Instant,
}

/// SSE 响应头。**必须带 `connection: close`**——否则网关的连接池会复用上一条已被关闭的连接。
const SSE_HEAD: &str = "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncache-control: no-cache\r\nconnection: close\r\n\r\n";

fn sse(event: &str, data: &str) -> Vec<u8> {
    format!("event: {event}\ndata: {data}\n\n").into_bytes()
}

/// 起一个**接受多次连接**的 TCP 假上游：每条连接读完请求后按脚本写响应。
///
/// `common::tcp_upstream` 的响应头不带 `connection: close`，所以这里自己写一个。
/// 每条连接在脚本写完后发送一条 [`UpstreamTimes`]，接收端按顺序一一对应。
async fn spawn_scripted_upstream(
    script: Vec<Step>,
) -> (SocketAddr, mpsc::UnboundedReceiver<UpstreamTimes>) {
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind fake upstream");
    let addr = listener.local_addr().expect("fake upstream addr");
    let (tx, rx) = mpsc::unbounded_channel::<UpstreamTimes>();

    tokio::spawn(async move {
        loop {
            let (mut sock, _) = match listener.accept().await {
                Ok(v) => v,
                Err(_) => break,
            };
            let script = script.clone();
            let tx = tx.clone();
            tokio::spawn(async move {
                read_http_request(&mut sock).await;
                let mut first_event = None;
                for step in script {
                    match step {
                        Step::Bytes(bytes) => {
                            if sock.write_all(&bytes).await.is_err() {
                                return;
                            }
                        }
                        Step::Sleep(d) => tokio::time::sleep(d).await,
                        Step::Mark => {
                            first_event = Some(Instant::now());
                        }
                    }
                }
                // 上游最后一个字节写完之后记流结束时刻：整段缓冲的实现只能在这之后才出首字节。
                let stream_end = Instant::now();
                let _ = tx.send(UpstreamTimes {
                    first_event,
                    stream_end,
                });
                let _ = sock.shutdown().await;
            });
        }
    });

    (addr, rx)
}

/// 按连接顺序消费不同脚本的 TCP 假上游：第 n 条连接使用第 n 份脚本。
async fn spawn_scripted_sequence(scripts: Vec<Vec<Step>>) -> SocketAddr {
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind fake upstream sequence");
    let addr = listener.local_addr().expect("fake upstream addr");
    let queue = Arc::new(Mutex::new(VecDeque::from(scripts)));
    tokio::spawn(async move {
        loop {
            let (mut sock, _) = match listener.accept().await {
                Ok(v) => v,
                Err(_) => break,
            };
            let queue = queue.clone();
            tokio::spawn(async move {
                read_http_request(&mut sock).await;
                let script = { queue.lock().await.pop_front().unwrap_or_default() };
                for step in script {
                    match step {
                        Step::Bytes(bytes) => {
                            if sock.write_all(&bytes).await.is_err() {
                                return;
                            }
                        }
                        Step::Sleep(d) => tokio::time::sleep(d).await,
                        Step::Mark => {}
                    }
                }
                let _ = sock.shutdown().await;
            });
        }
    });
    addr
}

/// 读完一个 HTTP 请求（头 + 按 `Content-Length` 读 body），避免对端拿到 RST。
async fn read_http_request(sock: &mut TcpStream) {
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
        if let Some(p) = find_subslice(&buf[..total], b"\r\n\r\n") {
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

async fn spawn_measured_gateway(addr: SocketAddr) -> (common::TempDb, common::TestGateway) {
    spawn_chat_gateway(
        &format!("http://{addr}"),
        &[("GATEWAY_UPSTREAM_MAX_RETRIES", "0")],
    )
    .await
}

// ─── 测量 1：chat 流式首字节（FR-001 / FR-004 / NFR-001）──────────────────────

const CHAT_STREAM_BODY: &str =
    r#"{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}],"stream":true}"#;
const PASSTHROUGH_STREAM_BODY: &str = r#"{"model":"claude-nfr","max_tokens":16,"messages":[{"role":"user","content":"hi"}],"stream":true}"#;

const MESSAGE_START: &str = r#"{"type":"message_start","message":{"id":"msg_nfr","type":"message","role":"assistant","model":"claude-nfr","content":[],"usage":{"input_tokens":10,"output_tokens":1}}}"#;

/// 先写响应头 → 停 50ms → 写第一个事件 → 记 `t_up` → 再写 5 个 `ping` → 关闭。
///
/// 时序与 `tests/latency.rs` 完全一致，两个文件的数字可以直接对比。
fn first_byte_script() -> Vec<Step> {
    let mut script = vec![
        Step::Bytes(SSE_HEAD.as_bytes().to_vec()),
        Step::Sleep(Duration::from_millis(50)),
        Step::Bytes(sse("message_start", MESSAGE_START)),
        Step::Mark,
    ];
    for _ in 0..5 {
        script.push(Step::Sleep(Duration::from_millis(20)));
        script.push(Step::Bytes(sse("ping", r#"{"type":"ping"}"#)));
    }
    script
}

/// 一轮流式首字节测量的结果（断言、汇总与原始日志共用同一口径）。
struct FirstByteMeasurement {
    /// 100 个有效样本（前 10 次预热不计入），单位微秒。
    samples_us: Vec<u128>,
    /// 110 次全部样本（含前 10 次预热），单位微秒。
    raw_us: Vec<u128>,
    /// 有效样本中超过 100ms 门槛的次数。
    failures: usize,
    /// 110 次请求中首字节晚于上游流结束的次数（整段缓冲的表现）。
    first_byte_after_upstream_end: usize,
}

impl FirstByteMeasurement {
    fn valid_count(&self) -> usize {
        self.samples_us.len()
    }

    fn request_count(&self) -> usize {
        self.raw_us.len()
    }
}

fn print_first_byte_report(tag: &str, m: &FirstByteMeasurement) {
    let n = m.valid_count();
    let (min, med, p95, max) = stats(m.samples_us.clone());
    let warmups: Vec<u128> = m.raw_us.iter().take(10).copied().collect();
    println!(
        "{tag} first-byte us: min={min} median={med} p95={p95} max={max} failures={}/{} (threshold 100000us, warmups=10) first_byte_after_upstream_end={}/{}",
        m.failures,
        n,
        m.first_byte_after_upstream_end,
        m.request_count()
    );
    println!("{tag} warmup_samples_us={warmups:?}");
    println!("{tag} valid_samples_us={:?}", m.samples_us);
}

fn assert_first_byte_measurement(tag: &str, m: &FirstByteMeasurement) {
    assert_eq!(m.request_count(), 110, "{tag}：总请求数应为 110");
    assert_eq!(m.valid_count(), 100, "{tag}：有效样本数应为 100");
    assert_eq!(
        m.first_byte_after_upstream_end, 0,
        "{tag}：有 {} 次请求首字节晚于上游流结束（疑似整段缓冲）",
        m.first_byte_after_upstream_end
    );
    assert!(
        m.failures <= 1,
        "{tag} failures={}/{} > 1",
        m.failures,
        m.valid_count()
    );
}

/// 跑 110 次流式请求，返回原始样本、有效样本、超阈值次数与首字节晚于上游流结束次数。
///
/// 每个请求新建客户端（避免连接复用）；前 10 次预热不计入。
async fn measure_first_byte(
    base: &str,
    path: &str,
    body: &str,
    rx: &mut mpsc::UnboundedReceiver<UpstreamTimes>,
) -> FirstByteMeasurement {
    let mut measurement = FirstByteMeasurement {
        samples_us: Vec::new(),
        raw_us: Vec::new(),
        failures: 0,
        first_byte_after_upstream_end: 0,
    };
    for i in 0..110 {
        let label = format!("{path} 第 {i} 次");
        let client = chat_client();
        let request = client
            .post(format!("{base}{path}"))
            .header("authorization", format!("Bearer {CHAT_KEY}"))
            .header("content-type", "application/json")
            .body(body.to_string());
        let mut resp = tokio::time::timeout(REQUEST_TIMEOUT, request.send())
            .await
            .unwrap_or_else(|_| {
                panic!(
                    "{label} 请求超过 {}s 未完成（疑似挂死）",
                    REQUEST_TIMEOUT.as_secs()
                )
            })
            .unwrap_or_else(|e| panic!("{label} 请求发送失败: {e}"));
        assert_eq!(resp.status(), 200, "{label} 请求不是 200");

        let t_gw = loop {
            match next_chunk(&mut resp, &label).await {
                Some(chunk) if !chunk.is_empty() => break Instant::now(),
                Some(_) => continue,
                None => panic!("{label}：流在首字节之前就结束了"),
            }
        };
        // 假上游写完整段脚本才发时间戳；超时保证没记录时用例失败而不是挂起。
        let times = tokio::time::timeout(Duration::from_secs(5), rx.recv())
            .await
            .unwrap_or_else(|_| panic!("{label}：假上游 5 秒内没有记录时间戳"))
            .unwrap_or_else(|| panic!("{label}：假上游的时间戳通道已关闭"));
        let t_up = times
            .first_event
            .unwrap_or_else(|| panic!("{label}：假上游没有记录首个可转发事件时刻"));
        // 读完剩余字节，避免连接堆积。
        while next_chunk(&mut resp, &label).await.is_some() {}

        // 首字节到达必须早于上游流结束：整段缓冲后一次性返回时这里必然不成立。
        if t_gw >= times.stream_end {
            measurement.first_byte_after_upstream_end += 1;
        }
        let d = t_gw.saturating_duration_since(t_up);
        measurement.raw_us.push(d.as_micros());
        if i < 10 {
            continue; // 预热
        }
        if d > Duration::from_millis(100) {
            measurement.failures += 1;
        }
        // 用微秒记录：loopback 上真实延迟是亚毫秒级，as_millis() 会把全部样本截成 0。
        measurement.samples_us.push(d.as_micros());
    }
    measurement
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn chat_stream_first_byte_latency_under_100ms() {
    if skipped() {
        return;
    }
    let _guard = SERIAL.lock().await;

    let (addr, mut rx) = spawn_scripted_upstream(first_byte_script()).await;
    let (_db, gw) = spawn_measured_gateway(addr).await;

    let measurement =
        measure_first_byte(&gw.base, "/v1/chat/completions", CHAT_STREAM_BODY, &mut rx).await;
    print_first_byte_report("chat NFR-001", &measurement);
    assert_first_byte_measurement("chat NFR-001", &measurement);

    // 直通基线：只打印对照，不设门槛（FR-004）。
    let baseline =
        measure_first_byte(&gw.base, "/v1/messages", PASSTHROUGH_STREAM_BODY, &mut rx).await;
    print_first_byte_report("passthrough baseline", &baseline);
}

/// AC-2：同一脚本、同一网关连续重复测量 2 轮，每轮都满足 100ms 门槛与到达时序。
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn chat_stream_first_byte_latency_repeats_within_threshold() {
    if skipped() {
        return;
    }
    let _guard = SERIAL.lock().await;

    let (addr, mut rx) = spawn_scripted_upstream(first_byte_script()).await;
    let (_db, gw) = spawn_measured_gateway(addr).await;

    for round in 0..2 {
        let measurement =
            measure_first_byte(&gw.base, "/v1/chat/completions", CHAT_STREAM_BODY, &mut rx).await;
        let tag = format!("chat NFR-001 repeat round={round}");
        print_first_byte_report(&tag, &measurement);
        assert_first_byte_measurement(&tag, &measurement);
    }
}

// ─── 测量 2：chat 非流式附加延迟（FR-002 / FR-004 / NFR-002）──────────────────

const CHAT_NON_STREAM_BODY: &str =
    r#"{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}]}"#;
const PASSTHROUGH_NON_STREAM_BODY: &str =
    r#"{"model":"claude-nfr","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#;

/// 固定延迟 30ms、200、`application/json`、响应体是**合法的 Anthropic 消息**且落在 32–60 KiB。
///
/// 响应体量级是刻意的：spec 的 NFR 写的是「响应小于 64 KiB」，200 字节虽然满足字面要求，
/// 却量不出这个量级下转换的真实开销。
fn non_stream_text() -> String {
    "x".repeat(48 * 1024)
}

/// 假上游返回的合法 Anthropic 消息响应体（约 48 KiB，落在 32–60 KiB）。
fn non_stream_upstream_body() -> String {
    let text = non_stream_text();
    format!(
        r#"{{"id":"msg_nfr2","type":"message","role":"assistant","model":"claude-nfr","content":[{{"type":"text","text":"{text}"}}],"stop_reason":"end_turn","usage":{{"input_tokens":10,"output_tokens":7}}}}"#
    )
}

fn non_stream_script() -> Vec<Step> {
    let body = non_stream_upstream_body();
    assert!(
        (32 * 1024..60 * 1024).contains(&body.len()),
        "响应体应落在 32–60 KiB，实际 {} 字节",
        body.len()
    );
    let head = format!(
        "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n",
        body.len()
    );
    vec![
        Step::Sleep(Duration::from_millis(30)),
        Step::Bytes(head.into_bytes()),
        Step::Bytes(body.into_bytes()),
    ]
}

/// 非流式测量的单个请求超时：上游或网关卡在响应体阶段时明确失败，不能无限等待。
const NON_STREAM_REQUEST_TIMEOUT: Duration = Duration::from_secs(10);

async fn read_body_with_timeout(resp: reqwest::Response, label: &str) -> bytes::Bytes {
    match tokio::time::timeout(NON_STREAM_REQUEST_TIMEOUT, resp.bytes()).await {
        Ok(Ok(body)) => body,
        Ok(Err(e)) => panic!("{label} 读取响应体失败: {e}"),
        Err(_) => panic!(
            "{label} 超过 {}s 未读完响应体（疑似挂死）",
            NON_STREAM_REQUEST_TIMEOUT.as_secs()
        ),
    }
}

/// 一轮非流式附加延迟测量的结果（断言、汇总与原始日志共用同一口径）。
struct NonStreamMeasurement {
    /// 110 次全部请求的总耗时（毫秒，含前 10 次预热）。
    raw_total_ms: Vec<u128>,
    /// 110 次全部请求扣除上游固定 30ms 后的附加延迟（毫秒，含前 10 次预热）。
    raw_overhead_ms: Vec<u128>,
    /// 上游实际响应体字节数。
    upstream_body_bytes: usize,
    /// 客户端收到的转换后响应体字节数（取最后一次，所有请求同形）。
    client_body_bytes: usize,
}

impl NonStreamMeasurement {
    /// 后 100 次有效样本（前 10 次预热不计入）。
    fn valid_overheads(&self) -> Vec<u128> {
        self.raw_overhead_ms.iter().skip(10).copied().collect()
    }
}

fn print_non_stream_report(tag: &str, m: &NonStreamMeasurement) {
    let valid = m.valid_overheads();
    let n = valid.len();
    let (min, med, p95, max) = stats(valid.clone());
    let warmups: Vec<u128> = m.raw_overhead_ms.iter().take(10).copied().collect();
    println!(
        "{tag} overhead ms: min={min} median={med} p95={p95} max={max} (n={n}, warmups=10, threshold=50ms, upstream_delay_ms=30)"
    );
    println!(
        "{tag} upstream_response_body_bytes={} client_response_body_bytes={} expected_text_chars={}",
        m.upstream_body_bytes,
        m.client_body_bytes,
        non_stream_text().len()
    );
    println!("{tag} raw_total_ms={:?}", m.raw_total_ms);
    println!("{tag} warmup_overhead_ms={warmups:?}");
    println!("{tag} valid_overhead_ms={valid:?}");
}

fn assert_non_stream_measurement(tag: &str, m: &NonStreamMeasurement) {
    assert_eq!(m.raw_total_ms.len(), 110, "{tag}：总请求数应为 110");
    assert_eq!(m.raw_overhead_ms.len(), 110, "{tag}：原始样本数应为 110");
    assert!(
        (32 * 1024..60 * 1024).contains(&m.upstream_body_bytes),
        "{tag}：上游响应体 {} 字节不在 32–60 KiB",
        m.upstream_body_bytes
    );
    assert!(m.client_body_bytes > 0, "{tag}：客户端响应体为空壳");
    let valid = m.valid_overheads();
    assert_eq!(valid.len(), 100, "{tag}：有效样本数应为 100");
    let (_, _, p95, _) = stats(valid);
    assert!(p95 <= 50, "{tag} p95 = {p95}ms > 50ms");
}

/// 跑 110 次非流式请求，逐次校验响应内容（`expected_text` 为 `Some` 时校验 OpenAI 形状）。
///
/// 返回总耗时原始样本、扣除上游固定 30ms 的附加延迟样本与响应体字节数。
async fn measure_non_stream_overhead(
    base: &str,
    path: &str,
    body: &str,
    expected_text: Option<&str>,
) -> NonStreamMeasurement {
    let client = chat_client();
    let mut measurement = NonStreamMeasurement {
        raw_total_ms: Vec::new(),
        raw_overhead_ms: Vec::new(),
        upstream_body_bytes: non_stream_upstream_body().len(),
        client_body_bytes: 0,
    };
    for i in 0..110 {
        let label = format!("{path} 第 {i} 次");
        let t0 = Instant::now();
        let request = client
            .post(format!("{base}{path}"))
            .header("authorization", format!("Bearer {CHAT_KEY}"))
            .header("content-type", "application/json")
            .body(body.to_string());
        let resp = tokio::time::timeout(NON_STREAM_REQUEST_TIMEOUT, request.send())
            .await
            .unwrap_or_else(|_| {
                panic!(
                    "{label} 请求超过 {}s 未完成（疑似挂死）",
                    NON_STREAM_REQUEST_TIMEOUT.as_secs()
                )
            })
            .unwrap_or_else(|e| panic!("{label} 请求发送失败: {e}"));
        assert_eq!(resp.status(), 200, "{label} 请求不是 200");
        let response_body = read_body_with_timeout(resp, &label).await;
        let total = t0.elapsed();
        measurement.client_body_bytes = response_body.len();

        if let Some(expected_text) = expected_text {
            let value: Value = serde_json::from_slice(&response_body).unwrap_or_else(|e| {
                panic!("{label} 响应不是 JSON（len={}）: {e}", response_body.len())
            });
            assert_eq!(value["object"], "chat.completion", "{label}");
            assert_eq!(value["id"], "msg_nfr2", "{label}");
            assert_eq!(value["model"], "claude-nfr", "{label}");
            let choice = &value["choices"][0];
            assert_eq!(choice["message"]["role"], "assistant", "{label}");
            let content = choice["message"]["content"].as_str().unwrap_or_default();
            assert!(
                content == expected_text,
                "{label} 回答文本不完整或被截断（实际 {} 字符，期望 {} 字符）",
                content.len(),
                expected_text.len()
            );
            assert_eq!(choice["finish_reason"], "stop", "{label} 结束原因不对");
            assert_eq!(value["usage"]["prompt_tokens"], 10, "{label}");
            assert_eq!(value["usage"]["completion_tokens"], 7, "{label}");
            assert_eq!(value["usage"]["total_tokens"], 17, "{label}");
        }

        measurement.raw_total_ms.push(total.as_millis());
        // 上游固定延迟 30ms；扣掉它就是网关自身的附加开销。
        measurement
            .raw_overhead_ms
            .push(total.saturating_sub(Duration::from_millis(30)).as_millis());
    }
    measurement
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn chat_non_stream_overhead_p95_under_50ms() {
    if skipped() {
        return;
    }
    let _guard = SERIAL.lock().await;

    let (addr, _rx) = spawn_scripted_upstream(non_stream_script()).await;
    let (_db, gw) = spawn_measured_gateway(addr).await;

    let expected_text = non_stream_text();
    let measurement = measure_non_stream_overhead(
        &gw.base,
        "/v1/chat/completions",
        CHAT_NON_STREAM_BODY,
        Some(expected_text.as_str()),
    )
    .await;
    print_non_stream_report("chat NFR-002", &measurement);
    assert_non_stream_measurement("chat NFR-002", &measurement);

    // 直通基线：只打印对照，不设门槛（FR-004）。
    let baseline =
        measure_non_stream_overhead(&gw.base, "/v1/messages", PASSTHROUGH_NON_STREAM_BODY, None)
            .await;
    print_non_stream_report("passthrough baseline", &baseline);
}

/// AC-2：同一脚本、同一网关连续重复测量 2 轮，每轮 p95 ≤ 50ms、响应体量级与口径一致。
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn chat_non_stream_overhead_repeats_within_threshold() {
    if skipped() {
        return;
    }
    let _guard = SERIAL.lock().await;

    let (addr, _rx) = spawn_scripted_upstream(non_stream_script()).await;
    let (_db, gw) = spawn_measured_gateway(addr).await;

    let expected_text = non_stream_text();
    for round in 0..2 {
        let measurement = measure_non_stream_overhead(
            &gw.base,
            "/v1/chat/completions",
            CHAT_NON_STREAM_BODY,
            Some(expected_text.as_str()),
        )
        .await;
        let tag = format!("chat NFR-002 repeat round={round}");
        print_non_stream_report(&tag, &measurement);
        assert_non_stream_measurement(&tag, &measurement);
    }
}

// ─── 测量 3：chat 流式事件完整性，连续 20 次（FR-003 / NFR-003）───────────────

/// 固定脚本：文本块 + `ping` + `tool_use` 块（两段 `input_json_delta`）+ `message_delta` + `message_stop`。
///
/// 期望下游恰好 7 个 chunk + 1 个 `[DONE]`：
/// role、两个文本增量、工具首块、两个工具入参增量、终止 chunk。
/// `content_block_stop` 与 `ping` 不产 chunk——多出来的任何一帧都是伪造或重排。
fn integrity_script() -> Vec<Step> {
    vec![
        Step::Bytes(SSE_HEAD.as_bytes().to_vec()),
        Step::Bytes(sse("message_start", MESSAGE_START)),
        Step::Bytes(sse(
            "content_block_start",
            r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
        )),
        Step::Bytes(sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hel"}}"#,
        )),
        Step::Bytes(sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"lo"}}"#,
        )),
        Step::Bytes(sse(
            "content_block_stop",
            r#"{"type":"content_block_stop","index":0}"#,
        )),
        Step::Bytes(sse("ping", r#"{"type":"ping"}"#)),
        Step::Bytes(sse(
            "content_block_start",
            r#"{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_nfr3","name":"get_weather","input":{}}}"#,
        )),
        Step::Bytes(sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"city\":"}}"#,
        )),
        Step::Bytes(sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"\"BJ\"}"}}"#,
        )),
        Step::Bytes(sse(
            "content_block_stop",
            r#"{"type":"content_block_stop","index":1}"#,
        )),
        Step::Bytes(sse(
            "message_delta",
            r#"{"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":7}}"#,
        )),
        Step::Bytes(sse("message_stop", r#"{"type":"message_stop"}"#)),
    ]
}

/// 发一次 chat 流式请求，把下游的 SSE 帧按 `\n\n` 切开返回。
async fn read_all_frames(base: &str) -> Vec<String> {
    let fut = async {
        let resp = chat_client()
            .post(format!("{base}/v1/chat/completions"))
            .header("authorization", format!("Bearer {CHAT_KEY}"))
            .header("content-type", "application/json")
            .body(CHAT_STREAM_BODY.to_string())
            .send()
            .await
            .expect("send chat stream request");
        assert_eq!(resp.status(), 200, "chat 流式请求不是 200");
        let text = resp.text().await.expect("read stream body");
        text.split("\n\n")
            .filter(|frame| !frame.trim().is_empty())
            .map(|frame| frame.to_string())
            .collect::<Vec<String>>()
    };
    tokio::time::timeout(Duration::from_secs(10), fut)
        .await
        .expect("chat 流式请求超过 10s 未结束（疑似挂死）")
}

/// 逐次断言：零丢失、零重排、零伪造结束。**不取平均、不容忍任何一次**。
fn assert_integrity(frames: &[String], run: usize) {
    // 1. `[DONE]` 恰好一个，且在最后。
    let done_positions: Vec<usize> = frames
        .iter()
        .enumerate()
        .filter(|(_, frame)| frame.trim() == "data: [DONE]")
        .map(|(i, _)| i)
        .collect();
    assert_eq!(
        done_positions,
        vec![frames.len() - 1],
        "第 {run} 次：[DONE] 必须恰好一个且在最后（frames={}, done_positions={done_positions:?}）",
        frames.len()
    );

    let chunks: Vec<Value> = frames
        .iter()
        .filter(|frame| frame.trim() != "data: [DONE]")
        .enumerate()
        .map(|(index, frame)| {
            let payload = frame.strip_prefix("data: ").unwrap_or_else(|| {
                panic!(
                    "第 {run} 次：第 {index} 帧不是 data: 开头（len={}）",
                    frame.len()
                )
            });
            serde_json::from_str::<Value>(payload).unwrap_or_else(|e| {
                panic!(
                    "第 {run} 次：第 {index} 帧 chunk 不是 JSON（{e}, len={}）",
                    payload.len()
                )
            })
        })
        .collect();

    // 2. chunk 总数固定：多出来的就是伪造或重排。
    assert_eq!(
        chunks.len(),
        7,
        "第 {run} 次：chunk 数不对（实际 {}）",
        chunks.len()
    );

    // 3. 首帧带 role=assistant（来自 message_start）。
    assert_eq!(
        chunks[0]["choices"][0]["delta"]["role"],
        Value::from("assistant"),
        "第 {run} 次"
    );

    // 4. 文本增量完整且顺序正确；文本 chunk 恰好两个。
    let text_chunks: Vec<&str> = chunks
        .iter()
        .filter_map(|c| c["choices"][0]["delta"]["content"].as_str())
        .collect();
    assert_eq!(
        text_chunks,
        vec!["Hel", "lo"],
        "第 {run} 次：文本增量不完整或顺序错"
    );

    // 5. 工具调用：首块带 id / type / name / 空参数，后续增量拼成合法 JSON。
    let tool_chunks: Vec<&Value> = chunks
        .iter()
        .filter(|c| c["choices"][0]["delta"]["tool_calls"].is_array())
        .collect();
    assert_eq!(
        tool_chunks.len(),
        3,
        "第 {run} 次：工具 chunk 数不对（实际 {}）",
        tool_chunks.len()
    );
    let first = &tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0];
    assert_eq!(first["index"], Value::from(0), "第 {run} 次");
    assert_eq!(first["id"], Value::from("toolu_nfr3"), "第 {run} 次");
    assert_eq!(first["type"], Value::from("function"), "第 {run} 次");
    assert_eq!(
        first["function"]["name"],
        Value::from("get_weather"),
        "第 {run} 次"
    );
    assert_eq!(
        first["function"]["arguments"],
        Value::from(""),
        "第 {run} 次"
    );
    let arguments: String = tool_chunks
        .iter()
        .map(|c| {
            c["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"]
                .as_str()
                .unwrap_or_default()
                .to_string()
        })
        .collect();
    let parsed: Value = serde_json::from_str(&arguments).unwrap_or_else(|e| {
        panic!(
            "第 {run} 次：工具入参拼不出合法 JSON（{e}, len={}）",
            arguments.len()
        )
    });
    assert_eq!(
        parsed,
        serde_json::json!({"city": "BJ"}),
        "第 {run} 次：工具入参内容不对"
    );

    // 6. 终止 chunk 恰好一个，且是最后一个 chunk。
    let terminals = chunks
        .iter()
        .filter(|c| c["choices"][0]["finish_reason"].is_string())
        .count();
    assert_eq!(
        terminals, 1,
        "第 {run} 次：终止 chunk 必须恰好一个（实际 {terminals}）"
    );
    assert_eq!(
        chunks[chunks.len() - 1]["choices"][0]["finish_reason"],
        Value::from("tool_calls"),
        "第 {run} 次"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn chat_stream_events_complete_across_20_runs() {
    if skipped() {
        return;
    }
    let _guard = SERIAL.lock().await;

    let (addr, _rx) = spawn_scripted_upstream(integrity_script()).await;
    let (_db, gw) = spawn_measured_gateway(addr).await;

    for run in 0..20 {
        let frames = read_all_frames(&gw.base).await;
        assert_integrity(&frames, run);
    }
    println!("chat NFR-003: 20/20 次流式事件完整（零丢失、零重排、零伪造结束事件）");
}

/// 失败请求夹在成功请求之间：失败流不补 `[DONE]`/终止 chunk，且不污染后续成功请求。
fn truncated_script() -> Vec<Step> {
    vec![
        Step::Bytes(SSE_HEAD.as_bytes().to_vec()),
        Step::Bytes(sse("message_start", MESSAGE_START)),
        Step::Bytes(sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"半句"}}"#,
        )),
    ]
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn failed_stream_between_successes_does_not_pollute_following_requests() {
    if skipped() {
        return;
    }
    let _guard = SERIAL.lock().await;

    let addr = spawn_scripted_sequence(vec![
        integrity_script(),
        truncated_script(),
        integrity_script(),
    ])
    .await;
    let (_db, gw) = spawn_measured_gateway(addr).await;

    let first = read_all_frames(&gw.base).await;
    assert_integrity(&first, 0);

    let failed = read_all_frames(&gw.base).await;
    assert!(
        !failed.iter().any(|frame| frame.trim() == "data: [DONE]"),
        "失败请求不得伪造 [DONE]"
    );
    let has_terminal_chunk = failed.iter().any(|frame| {
        let Some(payload) = frame.strip_prefix("data: ") else {
            return false;
        };
        let Ok(value) = serde_json::from_str::<Value>(payload) else {
            return false;
        };
        value["choices"][0]["finish_reason"].is_string()
    });
    assert!(!has_terminal_chunk, "失败请求不得伪造终止 chunk");
    let errors = failed
        .iter()
        .filter(|frame| frame.starts_with("data: {\"error\""))
        .count();
    assert_eq!(errors, 1, "失败请求应只发一帧错误信封（实际 {errors}）");

    let third = read_all_frames(&gw.base).await;
    assert_integrity(&third, 2);
}
