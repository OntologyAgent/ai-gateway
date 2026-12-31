//! Responses 转换路径的三条统计型测量 + `/v1/messages` 直通基线对照。
//!
//! 与 `tests/chat_latency.rs` 同构（同一套反作弊三条、同一套统计口径），
//! 只是打的是 `/v1/responses`。**本文件自包含**：不改 `tests/chat_latency.rs`，
//! 也不改 `tests/common`（两者都不在本 WP 的写域内）。
//!
//! 反作弊三条（沿用 `tests/latency.rs`，C-002）：
//! 1. `t_up` 在假上游 `write_all` **返回之后**取；
//! 2. 前 10 次预热不计入；
//! 3. `NFR_LATENCY_SKIP=1` 显式打印 `SKIPPED`（不用 `#[ignore]`，那会被遗忘）。
//!
//! 串行（C-004）：三条测量共用一个进程内异步互斥锁，避免互相抢 CPU 造成假失败。
//!
//! 三条测量都走 `spawn_chat_gateway`（虚拟 key 库）——生产形态带身份解析，
//! 这部分开销要算进「网关附加延迟」。**直通基线也必须用虚拟 key**：声明了 key 库之后
//! 静态 token 不再用于鉴权，用错会得到一串 401。
//!
//! `GATEWAY_UPSTREAM_MAX_RETRIES=0`：上游重试会让一次请求产生多个上游时间戳，
//! 样本会错位；关掉重试，让它变成响亮的失败。
mod common;

use std::{
    net::SocketAddr,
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

// ─── 可重复的脚本化假上游 ────────────────────────────────────────────────────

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

/// SSE 响应头。**必须带 `connection: close`**——否则网关的连接池会复用上一条已被关闭的连接。
const SSE_HEAD: &str = "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncache-control: no-cache\r\nconnection: close\r\n\r\n";

fn sse(event: &str, data: &str) -> Vec<u8> {
    format!("event: {event}\ndata: {data}\n\n").into_bytes()
}

/// 起一个**接受多次连接**的 TCP 假上游：每条连接读完请求后按脚本写响应。
///
/// 每条连接恰好发一次 `Mark`，接收端按顺序一一对应。
async fn spawn_scripted_upstream(
    script: Vec<Step>,
) -> (SocketAddr, mpsc::UnboundedReceiver<Instant>) {
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind fake upstream");
    let addr = listener.local_addr().expect("fake upstream addr");
    let (tx, rx) = mpsc::unbounded_channel::<Instant>();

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
                for step in script {
                    match step {
                        Step::Bytes(bytes) => {
                            if sock.write_all(&bytes).await.is_err() {
                                return;
                            }
                        }
                        Step::Sleep(d) => tokio::time::sleep(d).await,
                        Step::Mark => {
                            let _ = tx.send(Instant::now());
                        }
                    }
                }
                let _ = sock.shutdown().await;
            });
        }
    });

    (addr, rx)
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

// ─── 测量 1：Responses 流式首字节（NFR-001）──────────────────────────────────

const RESPONSES_STREAM_BODY: &str = r#"{"model":"gpt-5","input":"hi","stream":true}"#;
const PASSTHROUGH_STREAM_BODY: &str = r#"{"model":"claude-nfr","max_tokens":16,"messages":[{"role":"user","content":"hi"}],"stream":true}"#;

const MESSAGE_START: &str = r#"{"type":"message_start","message":{"id":"msg_nfr","type":"message","role":"assistant","model":"claude-nfr","content":[],"usage":{"input_tokens":10,"output_tokens":1}}}"#;

/// 先写响应头 → 停 50ms → 写第一个事件 → 记 `t_up` → 再写 5 个 `ping` → 关闭。
///
/// 时序与 `tests/latency.rs` / `tests/chat_latency.rs` 完全一致，三个文件的数字可以直接对比。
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

/// 跑 110 次流式请求，返回 `(首字节延迟微秒样本, 超过 100ms 的次数)`。
///
/// 每个请求新建客户端（避免连接复用）；前 10 次预热不计入。
async fn measure_first_byte(
    base: &str,
    path: &str,
    body: &str,
    rx: &mut mpsc::UnboundedReceiver<Instant>,
) -> (Vec<u128>, usize) {
    let mut samples: Vec<u128> = Vec::new();
    let mut failures = 0usize;
    for i in 0..110 {
        let client = chat_client();
        let mut resp = client
            .post(format!("{base}{path}"))
            .header("authorization", format!("Bearer {CHAT_KEY}"))
            .header("content-type", "application/json")
            .body(body.to_string())
            .send()
            .await
            .unwrap_or_else(|e| panic!("{path} 第 {i} 次请求发送失败: {e}"));
        assert_eq!(resp.status(), 200, "{path} 第 {i} 次请求不是 200");

        let t_gw = loop {
            match resp.chunk().await.expect("read chunk") {
                Some(chunk) if !chunk.is_empty() => break Instant::now(),
                Some(_) => continue,
                None => panic!("{path} 第 {i} 次：流在首字节之前就结束了"),
            }
        };
        // 加超时：假上游万一没记 t_up，用例必须**失败**而不是无限挂起。
        let t_up = tokio::time::timeout(Duration::from_secs(5), rx.recv())
            .await
            .unwrap_or_else(|_| panic!("{path} 第 {i} 次：假上游 5 秒内没有记录 t_up"))
            .unwrap_or_else(|| panic!("{path} 第 {i} 次：假上游的时间戳通道已关闭"));
        // 读完剩余字节，避免连接堆积。
        while let Some(_chunk) = resp.chunk().await.expect("drain stream") {}

        if i < 10 {
            continue; // 预热
        }
        let d = t_gw.saturating_duration_since(t_up);
        if d > Duration::from_millis(100) {
            failures += 1;
        }
        // 用微秒记录：loopback 上真实延迟是亚毫秒级，as_millis() 会把全部样本截成 0。
        samples.push(d.as_micros());
    }
    (samples, failures)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn responses_stream_first_byte_latency_under_100ms() {
    if skipped() {
        return;
    }
    let _guard = SERIAL.lock().await;

    let (addr, mut rx) = spawn_scripted_upstream(first_byte_script()).await;
    let (_db, gw) = spawn_measured_gateway(addr).await;

    let (samples, failures) =
        measure_first_byte(&gw.base, "/v1/responses", RESPONSES_STREAM_BODY, &mut rx).await;
    let n = samples.len();
    let (min, med, p95, max) = stats(samples);
    println!(
        "responses NFR-001 first-byte us: min={min} median={med} p95={p95} max={max} failures={failures}/{n} (threshold 100000us)"
    );
    assert!(
        failures <= 1,
        "responses NFR-001 failures={failures}/{n} > 1"
    );

    // 直通基线：只打印对照，不设门槛。
    let (base_samples, base_failures) =
        measure_first_byte(&gw.base, "/v1/messages", PASSTHROUGH_STREAM_BODY, &mut rx).await;
    let bn = base_samples.len();
    let (bmin, bmed, bp95, bmax) = stats(base_samples);
    println!(
        "passthrough baseline first-byte us: min={bmin} median={bmed} p95={bp95} max={bmax} failures={base_failures}/{bn} (对照，不设门槛)"
    );
}

// ─── 测量 2：Responses 非流式附加延迟（NFR-002）───────────────────────────────

const RESPONSES_NON_STREAM_BODY: &str = r#"{"model":"gpt-5","input":"hi"}"#;
const PASSTHROUGH_NON_STREAM_BODY: &str =
    r#"{"model":"claude-nfr","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#;

/// 固定延迟 30ms、200、`application/json`、响应体是**合法的 Anthropic 消息**且落在 32–60 KiB。
///
/// 响应体量级是刻意的：量得出来的才算数，200 字节满足字面要求却量不出转换开销。
fn non_stream_script() -> Vec<Step> {
    let text = "x".repeat(48 * 1024);
    let body = format!(
        r#"{{"id":"msg_nfr2","type":"message","role":"assistant","model":"claude-nfr","content":[{{"type":"text","text":"{text}"}}],"stop_reason":"end_turn","usage":{{"input_tokens":10,"output_tokens":7}}}}"#
    );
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

/// 跑 110 次非流式请求，返回「总耗时 − 上游固定 30ms」的毫秒样本（前 10 次预热不计入）。
async fn measure_non_stream_overhead(base: &str, path: &str, body: &str) -> Vec<u128> {
    let client = chat_client();
    let mut overheads: Vec<u128> = Vec::new();
    for i in 0..110 {
        let t0 = Instant::now();
        let resp = client
            .post(format!("{base}{path}"))
            .header("authorization", format!("Bearer {CHAT_KEY}"))
            .header("content-type", "application/json")
            .body(body.to_string())
            .send()
            .await
            .unwrap_or_else(|e| panic!("{path} 第 {i} 次请求发送失败: {e}"));
        assert_eq!(resp.status(), 200, "{path} 第 {i} 次请求不是 200");
        let _ = resp.bytes().await.expect("read body");
        let total = t0.elapsed();
        if i < 10 {
            continue; // 预热
        }
        // 上游固定延迟 30ms；扣掉它就是网关自身的附加开销。
        overheads.push(total.saturating_sub(Duration::from_millis(30)).as_millis());
    }
    overheads
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn responses_non_stream_overhead_p95_under_50ms() {
    if skipped() {
        return;
    }
    let _guard = SERIAL.lock().await;

    let (addr, _rx) = spawn_scripted_upstream(non_stream_script()).await;
    let (_db, gw) = spawn_measured_gateway(addr).await;

    let overheads =
        measure_non_stream_overhead(&gw.base, "/v1/responses", RESPONSES_NON_STREAM_BODY).await;
    let n = overheads.len();
    let (min, med, p95, max) = stats(overheads);
    println!("responses NFR-002 overhead ms: min={min} median={med} p95={p95} max={max} (n={n})");
    assert!(p95 <= 50, "responses NFR-002 p95 = {p95}ms > 50ms");

    // 直通基线：只打印对照，不设门槛。
    let base_overheads =
        measure_non_stream_overhead(&gw.base, "/v1/messages", PASSTHROUGH_NON_STREAM_BODY).await;
    let bn = base_overheads.len();
    let (bmin, bmed, bp95, bmax) = stats(base_overheads);
    println!("passthrough baseline overhead ms: min={bmin} median={bmed} p95={bp95} max={bmax} (n={bn})（对照，不设门槛）");
}

// ─── 测量 3：Responses 流式事件完整性，连续 20 次（NFR-003）────────────────────

/// 固定脚本：文本块 + `ping` + `tool_use` 块（两段 `input_json_delta`）+ `message_delta` + `message_stop`。
///
/// 期望下游恰好 15 个事件帧 + 1 个 `[DONE]`：
/// created、in_progress、item.added、part.added、两个 text.delta、
/// text.done、part.done、item.done、tool item.added、两个 arguments.delta、
/// arguments.done、tool item.done、response.completed。
/// `ping`、`content_block_stop` 的文本块收尾已计入其中，`message_delta` 不产事件——
/// 多出来的任何一帧都是伪造或重排。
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

/// 一个下游帧。
struct Frame {
    /// `event:` 行；结束标记没有这一行。
    event: Option<String>,
    /// `data:` 载荷。
    data: String,
}

/// 发一次 Responses 流式请求，把下游 SSE 帧切出来。
async fn read_all_frames(base: &str) -> Vec<Frame> {
    let resp = chat_client()
        .post(format!("{base}/v1/responses"))
        .header("authorization", format!("Bearer {CHAT_KEY}"))
        .header("content-type", "application/json")
        .body(RESPONSES_STREAM_BODY.to_string())
        .send()
        .await
        .expect("send responses stream request");
    assert_eq!(resp.status(), 200, "responses 流式请求不是 200");
    let text = resp.text().await.expect("read stream body");
    text.split("\n\n")
        .filter(|block| !block.trim().is_empty())
        .map(|block| {
            let mut event = None;
            let mut data = String::new();
            for line in block.lines() {
                if let Some(rest) = line.strip_prefix("event: ") {
                    event = Some(rest.to_string());
                } else if let Some(rest) = line.strip_prefix("data: ") {
                    data.push_str(rest);
                }
            }
            Frame { event, data }
        })
        .collect()
}

/// 逐次断言：零丢失、零重排、零伪造结束、序号零断号。**不取平均、不容忍任何一次**。
fn assert_integrity(frames: &[Frame], run: usize) {
    // 1. `[DONE]` 恰好一个、在最后、不带 event 行。
    let done_positions: Vec<usize> = frames
        .iter()
        .enumerate()
        .filter(|(_, frame)| frame.event.is_none())
        .map(|(i, _)| i)
        .collect();
    assert_eq!(
        done_positions,
        vec![frames.len() - 1],
        "第 {run} 次：结束标记必须恰好一个且在最后"
    );
    assert_eq!(frames[frames.len() - 1].data, "[DONE]", "第 {run} 次");

    let events: Vec<(&str, Value)> = frames[..frames.len() - 1]
        .iter()
        .map(|frame| {
            let event = frame
                .event
                .as_deref()
                .unwrap_or_else(|| panic!("第 {run} 次：缺 event 行"));
            let value = serde_json::from_str::<Value>(&frame.data)
                .unwrap_or_else(|e| panic!("第 {run} 次：data 不是 JSON ({e}): {}", frame.data));
            (event, value)
        })
        .collect();

    // 2. 事件类型序列固定：多一个少一个都是伪造或丢失。
    let types: Vec<&str> = events.iter().map(|(event, _)| *event).collect();
    assert!(
        types.iter().all(|event| event.starts_with("response.")),
        "第 {run} 次：事件名必须带官方 response. 前缀：{types:?}"
    );
    assert_eq!(
        types,
        vec![
            "response.created",
            "response.in_progress",
            "response.output_item.added",
            "response.content_part.added",
            "response.output_text.delta",
            "response.output_text.delta",
            "response.output_text.done",
            "response.content_part.done",
            "response.output_item.done",
            "response.output_item.added",
            "response.function_call_arguments.delta",
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
            "response.output_item.done",
            "response.completed",
        ],
        "第 {run} 次：事件序列不对"
    );

    // 3. 序号从 1 起连续，无断号无重复。
    let numbers: Vec<u64> = events
        .iter()
        .map(|(_, value)| {
            value["sequence_number"]
                .as_u64()
                .unwrap_or_else(|| panic!("第 {run} 次：事件缺 sequence_number"))
        })
        .collect();
    assert_eq!(
        numbers,
        (1..=numbers.len() as u64).collect::<Vec<_>>(),
        "第 {run} 次：序号断号或重复"
    );

    // 4. 文本增量完整且顺序正确。
    let deltas: Vec<&str> = events
        .iter()
        .filter(|(event, _)| *event == "response.output_text.delta")
        .map(|(_, value)| value["delta"].as_str().expect("delta 是字符串"))
        .collect();
    assert_eq!(deltas, vec!["Hel", "lo"], "第 {run} 次：文本增量丢失或重排");

    // 5. 工具入参增量拼成合法 JSON。
    let arguments: String = events
        .iter()
        .filter(|(event, _)| *event == "response.function_call_arguments.delta")
        .map(|(_, value)| value["delta"].as_str().expect("delta 是字符串").to_string())
        .collect();
    let parsed: Value = serde_json::from_str(&arguments)
        .unwrap_or_else(|e| panic!("第 {run} 次：参数拼不成 JSON ({e}): {arguments}"));
    assert_eq!(parsed["city"], Value::from("BJ"), "第 {run} 次");

    // 6. 终止事件里的输出项与正文完整（不是空壳）。
    let completed = events
        .iter()
        .find(|(event, _)| *event == "response.completed")
        .map(|(_, value)| value)
        .expect("有终止事件");
    assert_eq!(
        completed["response"]["status"],
        Value::from("completed"),
        "第 {run} 次"
    );
    let output = completed["response"]["output"]
        .as_array()
        .expect("output 是数组");
    assert_eq!(output.len(), 2, "第 {run} 次：两个输出项");
    assert_eq!(
        output[0]["content"][0]["text"],
        Value::from("Hello"),
        "第 {run} 次"
    );
    assert_eq!(
        output[1]["type"],
        Value::from("function_call"),
        "第 {run} 次"
    );
    assert_eq!(
        output[1]["arguments"],
        Value::from(arguments),
        "第 {run} 次"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn responses_stream_events_are_complete_across_twenty_runs() {
    if skipped() {
        return;
    }
    let _guard = SERIAL.lock().await;

    let (addr, _rx) = spawn_scripted_upstream(integrity_script()).await;
    let (_db, gw) = spawn_measured_gateway(addr).await;

    for run in 1..=20 {
        let frames = read_all_frames(&gw.base).await;
        assert_integrity(&frames, run);
    }
    println!("responses NFR-003: 20 次连续运行，事件完整性零失败");
}
