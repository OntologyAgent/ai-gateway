//! 主题3 WP02：熔断器的黑盒证明——真实子进程 + 可编程 TCP 假上游。
//!
//! 关键断言不是状态码，而是**上游连接计数**：503 必须意味着「根本没碰上游」。
mod common;

use std::net::SocketAddr;
use std::sync::{
    atomic::{AtomicUsize, Ordering},
    Arc,
};
use std::time::Duration;

use common::{build_key_db, read_log, spawn_gateway, TestGateway};
use serde_json::Value;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    task::JoinHandle,
};

const KEY: &str = "circuit-test-key-0123456789";
const REQUEST_BODY: &str = r#"{"model":"deepseek-chat","messages":[]}"#;
const LOOPBACK: &[(&str, &str)] = &[
    ("NO_PROXY", "127.0.0.1,localhost"),
    ("no_proxy", "127.0.0.1,localhost"),
    ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
];

// ─── 可编程假上游 ────────────────────────────────────────────────────────────

#[derive(Clone, Copy)]
enum Behavior {
    /// 读完请求立即关闭（拿不到响应头 → 计一次熔断失败）。
    CloseAfterRead,
    /// 200 + 带 model/usage 的 JSON。
    Respond200,
    /// 500（拿到响应头 → 上游存活，不得计入熔断）。
    Respond500,
    /// 写 SSE 头与一个事件后保持连接（用于探测中途断连）。
    SseHang,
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
    let cl: usize = head
        .lines()
        .find(|l| l.to_ascii_lowercase().starts_with("content-length:"))
        .and_then(|l| l.split(':').nth(1).unwrap().trim().parse().ok())
        .unwrap_or(0);
    let mut got = total - head_end;
    while got < cl {
        match sock.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(n) => got += n,
        }
    }
}

fn find(hay: &[u8], needle: &[u8]) -> Option<usize> {
    hay.windows(needle.len()).position(|w| w == needle)
}

async fn spawn_fake(script: Vec<Behavior>) -> (SocketAddr, Arc<AtomicUsize>, JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let accepts = Arc::new(AtomicUsize::new(0));
    let counter = accepts.clone();
    let handle = tokio::spawn(async move {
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
                    Behavior::Respond200 => {
                        let body = r#"{"model":"deepseek-chat","usage":{"input_tokens":1,"output_tokens":2}}"#;
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    }
                    Behavior::Respond500 => {
                        let body = r#"{"type":"error","error":{"type":"server_error"}}"#;
                        let resp = format!(
                            "HTTP/1.1 500 Internal Server Error\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    }
                    Behavior::SseHang => {
                        let _ = sock
                            .write_all(
                                b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\r\n",
                            )
                            .await;
                        let _ = sock
                            .write_all(b"event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"model\":\"m\",\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n")
                            .await;
                        let _ = sock.flush().await;
                        tokio::time::sleep(Duration::from_secs(20)).await;
                    }
                }
            });
        }
    });
    (addr, accepts, handle)
}

// ─── 请求与事件辅助 ──────────────────────────────────────────────────────────

fn client() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

async fn spawn(addr: SocketAddr, extra: &[(&str, &str)]) -> TestGateway {
    let mut env = LOOPBACK.to_vec();
    env.extend_from_slice(extra);
    spawn_gateway(&format!("http://{addr}"), &env).await
}

async fn post(gw: &TestGateway) -> (u16, String) {
    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(REQUEST_BODY)
        .send()
        .await
        .expect("send");
    let status = resp.status().as_u16();
    let body = resp.text().await.unwrap_or_default();
    (status, body)
}

async fn key_env(db: &common::TempDb) -> Vec<(&str, String)> {
    vec![
        ("GATEWAY_KEYS_STORE", "sqlite".to_string()),
        (
            "GATEWAY_KEYS_SQLITE_PATH",
            db.path.to_string_lossy().into_owned(),
        ),
    ]
}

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

// ─── SC-001：阈值与快速失败 ──────────────────────────────────────────────────

#[tokio::test]
async fn threshold_trips_then_open_rejects_without_touching_upstream() {
    let (addr, accepts, _h) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let db = build_key_db(KEY, &[], None).await;
    let extra = key_env(&db).await;
    let gw = spawn(addr, &[("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "3")]).await;
    // key_env 通过 spawn 的 extra 传入：这里单独再带一次以覆盖库配置。
    drop(gw);
    let mut env = LOOPBACK.to_vec();
    env.push(("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "3"));
    for (k, v) in &extra {
        env.push((k, v.as_str()));
    }
    let gw = spawn_gateway(&format!("http://{addr}"), &env).await;

    for expected in [502, 502, 502] {
        let (status, _) = post(&gw).await;
        assert_eq!(status, expected);
    }
    assert_eq!(accepts.load(Ordering::SeqCst), 3);
    let (status, body) = post(&gw).await;
    assert_eq!(status, 503, "达阈值后必须快速失败");
    assert!(body.contains("circuit_open"), "必须是独立熔断类别: {body}");
    let (status2, _) = post(&gw).await;
    assert_eq!(status2, 503);
    assert_eq!(accepts.load(Ordering::SeqCst), 3, "Open 之后不得再接触上游");
}

#[tokio::test]
async fn below_threshold_does_not_trip() {
    let (addr, accepts, _h) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::CloseAfterRead,
        Behavior::Respond200,
    ])
    .await;
    let db = build_key_db(KEY, &[], None).await;
    let extra = key_env(&db).await;
    let mut env = LOOPBACK.to_vec();
    env.push(("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "3"));
    for (k, v) in &extra {
        env.push((k, v.as_str()));
    }
    let gw = spawn_gateway(&format!("http://{addr}"), &env).await;
    let (s1, _) = post(&gw).await;
    assert_eq!(s1, 502);
    let (s2, _) = post(&gw).await;
    assert_eq!(s2, 502);
    let (s3, _) = post(&gw).await;
    assert_eq!(s3, 200, "第三次成功即清零，不应熔断");
    let (s4, _) = post(&gw).await;
    assert_eq!(s4, 200);
    assert_eq!(accepts.load(Ordering::SeqCst), 4);
}

#[tokio::test]
async fn http_500_does_not_trip_circuit() {
    let (addr, accepts, _h) = spawn_fake(vec![Behavior::Respond500]).await;
    let db = build_key_db(KEY, &[], None).await;
    let extra = key_env(&db).await;
    let mut env = LOOPBACK.to_vec();
    env.push(("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "2"));
    for (k, v) in &extra {
        env.push((k, v.as_str()));
    }
    let gw = spawn_gateway(&format!("http://{addr}"), &env).await;
    for _ in 0..4 {
        let (status, _) = post(&gw).await;
        assert_eq!(status, 500, "拿到响应头即存活，500 不得触发熔断");
    }
    assert_eq!(accepts.load(Ordering::SeqCst), 4);
}

// ─── SC-002：冷却恢复与探测失败 ──────────────────────────────────────────────

#[tokio::test]
async fn cooled_down_probe_recovers_to_closed() {
    let (addr, accepts, _h) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::Respond200,
        Behavior::Respond200,
        Behavior::Respond200,
    ])
    .await;
    let db = build_key_db(KEY, &[], None).await;
    let extra = key_env(&db).await;
    let mut env = LOOPBACK.to_vec();
    env.push(("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"));
    env.push(("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "500"));
    env.push(("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "2"));
    for (k, v) in &extra {
        env.push((k, v.as_str()));
    }
    let gw = spawn_gateway(&format!("http://{addr}"), &env).await;
    let (s1, _) = post(&gw).await;
    assert_eq!(s1, 502);
    let (s2, _) = post(&gw).await;
    assert_eq!(s2, 503, "冷却未到必须仍拒绝");
    assert_eq!(accepts.load(Ordering::SeqCst), 1);
    tokio::time::sleep(Duration::from_millis(650)).await;
    let (s3, _) = post(&gw).await;
    assert_eq!(s3, 200, "冷却后探测应放行");
    let (s4, _) = post(&gw).await;
    assert_eq!(s4, 200);
    let (s5, _) = post(&gw).await;
    assert_eq!(s5, 200, "恢复后正常转发");
    assert_eq!(accepts.load(Ordering::SeqCst), 4);
}

#[tokio::test]
async fn half_open_failure_returns_to_open() {
    let (addr, accepts, _h) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let db = build_key_db(KEY, &[], None).await;
    let extra = key_env(&db).await;
    let mut env = LOOPBACK.to_vec();
    env.push(("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"));
    env.push(("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "300"));
    for (k, v) in &extra {
        env.push((k, v.as_str()));
    }
    let gw = spawn_gateway(&format!("http://{addr}"), &env).await;
    let (s1, _) = post(&gw).await;
    assert_eq!(s1, 502);
    tokio::time::sleep(Duration::from_millis(400)).await;
    let (s2, _) = post(&gw).await;
    assert_eq!(s2, 502, "HalfOpen 探测失败");
    let (s3, body) = post(&gw).await;
    assert_eq!(s3, 503, "探测失败后立即回 Open");
    assert!(body.contains("circuit_open"));
    assert_eq!(accepts.load(Ordering::SeqCst), 2);
}

// ─── SC-003：断连归还名额 ────────────────────────────────────────────────────

#[tokio::test]
async fn client_disconnect_releases_half_open_permit() {
    let (addr, accepts, _h) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::SseHang,
        Behavior::Respond200,
    ])
    .await;
    let db = build_key_db(KEY, &[], None).await;
    let extra = key_env(&db).await;
    let mut env = LOOPBACK.to_vec();
    env.push(("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"));
    env.push(("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "0"));
    env.push(("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "1"));
    for (k, v) in &extra {
        env.push((k, v.as_str()));
    }
    let gw = spawn_gateway(&format!("http://{addr}"), &env).await;
    let (s1, _) = post(&gw).await;
    assert_eq!(s1, 502);
    // HalfOpen 探测：读到第一个分片就断开。
    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .body(REQUEST_BODY)
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 200);
    use futures_util::StreamExt;
    let mut stream = resp.bytes_stream();
    let _ = stream.next().await;
    drop(stream);
    tokio::time::sleep(Duration::from_millis(600)).await;
    // 名额已归还：新的探测仍能放行并拿到 200。
    let (s3, _) = post(&gw).await;
    assert_eq!(s3, 200, "断连必须归还名额，否则这里会被 503 拒绝");
    assert_eq!(accepts.load(Ordering::SeqCst), 3);
}

// ─── SC-004：事件与配置 ──────────────────────────────────────────────────────

#[tokio::test]
async fn open_rejection_emits_usage_fact_with_null_provider() {
    let (addr, _accepts, _h) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let db = build_key_db(KEY, &[], None).await;
    let extra = key_env(&db).await;
    let mut env = LOOPBACK.to_vec();
    env.push(("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"));
    for (k, v) in &extra {
        env.push((k, v.as_str()));
    }
    let gw = spawn_gateway(&format!("http://{addr}"), &env).await;
    let _ = post(&gw).await;
    let (status, _) = post(&gw).await;
    assert_eq!(status, 503);
    tokio::time::sleep(Duration::from_millis(300)).await;
    let facts = usage_facts(&read_log(&gw).await);
    assert_eq!(facts.len(), 2, "两次已鉴权请求各一条事件");
    let last = &facts[facts.len() - 1];
    assert_eq!(last["status_code"], 503);
    assert_eq!(last["provider"], Value::Null);
    assert_eq!(last["usage_state"], "not_captured");
    assert_eq!(last["tenant_id"], "t1");
}

#[tokio::test]
async fn static_mode_circuit_works_but_emits_no_fact() {
    let (addr, _accepts, _h) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let mut env = LOOPBACK.to_vec();
    env.push(("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"));
    let gw = spawn_gateway(&format!("http://{addr}"), &env).await;
    let token = gw.gateway_token.clone();
    for expected in [502, 503] {
        let resp = client()
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", format!("Bearer {token}"))
            .body(REQUEST_BODY)
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status().as_u16(), expected, "静态模式熔断同样生效");
    }
    tokio::time::sleep(Duration::from_millis(300)).await;
    let log = read_log(&gw).await;
    assert!(!log.contains("usage_fact"), "无身份不得落 UsageFact");
}

#[tokio::test]
async fn invalid_circuit_config_refuses_to_start() {
    let mut cmd = std::process::Command::new(common::gateway_bin());
    cmd.env("GATEWAY_TOKEN", "t1")
        .env("DEEPSEEK_API_KEY", "t2")
        .env("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "0")
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::piped());
    let out = cmd.output().expect("run");
    assert_eq!(out.status.code(), Some(2));
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        stderr.contains("GATEWAY_CIRCUIT_FAILURE_THRESHOLD"),
        "{stderr}"
    );
    assert!(!stderr.contains("\"0\""), "stderr 不得回显输入值: {stderr}");
}
