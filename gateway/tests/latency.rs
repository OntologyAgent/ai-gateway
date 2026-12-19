//! T026：NFR-001 流式首字节 ≤100ms（99/100）与 NFR-004 非流式附加延迟 p95 ≤50ms。
//!
//! 反作弊三条：
//! 1. `t_up` 在假上游 `write_all` **返回之后**取；
//! 2. 前 10 次预热不计入；
//! 3. `NFR_LATENCY_SKIP=1` 显式打印 `SKIPPED`（不用 `#[ignore]`，那会被遗忘）。
mod common;

use std::time::{Duration, Instant};

use common::{mock_upstream, spawn_gateway};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
};
use wiremock::{matchers::method, Mock, ResponseTemplate};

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

// ─── NFR-004：非流式附加延迟 ────────────────────────────────────────────────────

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn non_stream_overhead_p95_under_50ms() {
    if skipped() {
        return;
    }
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_delay(Duration::from_millis(30))
                .insert_header("content-type", "application/json")
                .set_body_string("x".repeat(1024)),
        )
        .mount(&up)
        .await;

    let gw = spawn_gateway(&base, &[]).await;
    let c = reqwest::Client::builder().no_proxy().build().unwrap();
    let mut overheads: Vec<u128> = Vec::new();
    for i in 0..110 {
        let t0 = Instant::now();
        let resp = c
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", format!("Bearer {}", gw.gateway_token))
            .header("content-type", "application/json")
            .body("{}")
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let _ = resp.bytes().await.unwrap();
        let total = t0.elapsed();
        if i < 10 {
            continue; // 预热
        }
        // 上游固定延迟 30ms；扣掉它就是网关自身的附加开销。
        overheads.push(total.saturating_sub(Duration::from_millis(30)).as_millis());
    }
    let n = overheads.len();
    let (min, med, p95, max) = stats(overheads);
    println!("NFR-004 overhead ms: min={min} median={med} p95={p95} max={max} (n={n})");
    assert!(p95 <= 50, "NFR-004 p95 = {p95}ms > 50ms");
}

// ─── NFR-001：流式首字节 ────────────────────────────────────────────────────────

/// 一个可接受**多次连接**的 TCP 假上游：每条连接写一次脚本。
///
/// 响应头带 `connection: close`——否则网关的连接池会复用上一条已被关闭的连接。
async fn spawn_repeatable_sse_upstream() -> (
    std::net::SocketAddr,
    tokio::sync::mpsc::UnboundedReceiver<Instant>,
) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let (tx, rx) = tokio::sync::mpsc::unbounded_channel::<Instant>();

    tokio::spawn(async move {
        loop {
            let (mut sock, _) = match listener.accept().await {
                Ok(v) => v,
                Err(_) => break,
            };
            let tx = tx.clone();
            tokio::spawn(async move {
                // 读请求头 + 按 Content-Length 读完 body，避免 RST。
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
                let cl: usize = head
                    .lines()
                    .find(|l| l.to_ascii_lowercase().starts_with("content-length:"))
                    .and_then(|l| l.split(':').nth(1).unwrap().trim().parse().ok())
                    .unwrap_or(0);
                let mut got = total - head_end;
                while got < cl {
                    let n = match sock.read(&mut buf).await {
                        Ok(n) => n,
                        Err(_) => return,
                    };
                    if n == 0 {
                        break;
                    }
                    got += n;
                }

                let head = b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncache-control: no-cache\r\nconnection: close\r\n\r\n";
                if sock.write_all(head).await.is_err() {
                    return;
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
                let first = b"event: message_start\ndata: {\"type\":\"message_start\"}\n\n";
                if sock.write_all(first).await.is_err() {
                    return;
                }
                // t_up 必须在 write 返回**之后**取（反作弊）。
                let t_up = Instant::now();
                let _ = tx.send(t_up);
                let ping = b"event: ping\ndata: {\"type\":\"ping\"}\n\n";
                for _ in 0..5 {
                    tokio::time::sleep(Duration::from_millis(20)).await;
                    if sock.write_all(ping).await.is_err() {
                        break;
                    }
                }
                let _ = sock.shutdown().await;
            });
        }
    });

    (addr, rx)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn stream_first_byte_latency_under_100ms() {
    if skipped() {
        return;
    }
    let (addr, mut rx) = spawn_repeatable_sse_upstream().await;
    let gw = spawn_gateway(&format!("http://{addr}"), &[]).await;

    let mut latencies: Vec<u128> = Vec::new();
    let mut failures = 0usize;
    for i in 0..110 {
        let c = reqwest::Client::builder().no_proxy().build().unwrap();
        let mut resp = c
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", format!("Bearer {}", gw.gateway_token))
            .header("content-type", "application/json")
            .body(r#"{"model":"deepseek-flash","stream":true}"#)
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);

        let t_gw = loop {
            match resp.chunk().await.unwrap() {
                Some(chunk) if !chunk.is_empty() => break Instant::now(),
                Some(_) => continue,
                None => panic!("流在首字节之前就结束了"),
            }
        };
        let t_up = rx.recv().await.expect("假上游没有记录 t_up");
        // 读完剩余字节，避免连接堆积。
        while let Some(_chunk) = resp.chunk().await.unwrap() {}

        if i < 10 {
            continue; // 预热
        }
        let d = t_gw.saturating_duration_since(t_up);
        if d > Duration::from_millis(100) {
            failures += 1;
        }
        // 用微秒记录：loopback 上真实延迟是亚毫秒级，as_millis() 会把全部样本截成 0。
        latencies.push(d.as_micros());
    }

    let n = latencies.len();
    let (min, med, p95, max) = stats(latencies);
    println!(
        "NFR-001 first-byte latency us: min={min} median={med} p95={p95} max={max} failures={failures}/{n} (threshold 100000us)"
    );
    assert!(failures <= 1, "NFR-001 failures={failures}/{n} > 1");
}
