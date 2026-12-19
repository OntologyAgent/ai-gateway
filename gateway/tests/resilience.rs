//! T003：上游超时与有限重试的黑盒证明（SC-001..SC-005）。
//!
//! 自建 TCP 假上游，**在假上游侧记录 accept 次数**——重试次数不靠猜。
//! 每次 accept 都 spawn 独立任务，避免一个静默连接卡住后续 accept。
//!
//! 关键：假上游**读完请求头与 body 之后**才按脚本行动。这样 hyper 认为请求已发出，
//! 不会触发它自己的「连接在请求前被关闭」内部重连，accept 计数才等于我们的 attempt 数。
mod common;

use std::{
    net::SocketAddr,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};

use common::{mock_upstream, spawn_gateway, TestGateway};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    task::JoinHandle,
};
use wiremock::{matchers::method, Mock, ResponseTemplate};

/// 每次连接要做什么。
#[derive(Clone, Copy)]
enum Behavior {
    /// 读完请求后立刻关闭，不写任何响应（模拟「没拿到响应头」的失败）。
    CloseAfterRead,
    /// 返回 200 JSON。
    Respond200,
    /// 读完请求后保持静默，不写任何字节（模拟上游挂起）。
    Silent,
    /// 写 SSE 响应头 + 一个事件后关闭（模拟流式中途断开）。
    SseThenClose,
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

/// 起假上游：第 i 次连接用 `script[i]`，超出后用最后一个。返回 (地址, accept 计数, 句柄)。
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
                        let _ = sock
                            .write_all(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: 11\r\nconnection: close\r\n\r\n{\"ok\":true}")
                            .await;
                        let _ = sock.shutdown().await;
                    }
                    Behavior::Silent => {
                        // 不写任何字节，保持连接，让网关的响应头超时触发。
                        tokio::time::sleep(Duration::from_secs(10)).await;
                        let _ = sock.shutdown().await;
                    }
                    Behavior::SseThenClose => {
                        let _ = sock
                            .write_all(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\nconnection: close\r\n\r\n")
                            .await;
                        let _ = sock
                            .write_all(
                                b"event: message_start\ndata: {\"type\":\"message_start\"}\n\n",
                            )
                            .await;
                        let _ = sock.shutdown().await;
                    }
                }
            });
        }
    });

    (addr, accepts, handle)
}

/// 本机 shell 里有 HTTP(S)_PROXY / ALL_PROXY 时，**网关子进程会继承**，reqwest 默认走系统代理：
/// 代理转发到假上游、拿不到响应时会自己回 502，于是 send 在第一次就拿到 Ok(502)，
/// 既不会重试，accept 计数也对不上（本文件两个用例最初就是这么挂的）。
/// 所以这里显式让 loopback 绕过代理，只影响本测试的子进程环境。
const LOOPBACK_NO_PROXY: &[(&str, &str)] = &[
    ("NO_PROXY", "127.0.0.1,localhost"),
    ("no_proxy", "127.0.0.1,localhost"),
];

async fn spawn_direct(upstream: &str, extra: &[(&str, &str)]) -> TestGateway {
    let env: Vec<(&str, &str)> = LOOPBACK_NO_PROXY
        .iter()
        .copied()
        .chain(extra.iter().copied())
        .collect();
    spawn_gateway(upstream, &env).await
}

fn client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        // 防挂死：网关侧一旦失去超时保护，客户端自己在 5s 后失败，测试随之失败而不是挂住。
        .timeout(Duration::from_secs(5))
        .build()
        .unwrap()
}

fn post(gw: &TestGateway) -> reqwest::RequestBuilder {
    client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body("{}")
}

/// SC-002：第一次连接失败、第二次正常 → 客户端拿到 200，且恰好连接 2 次。
#[tokio::test]
async fn connect_failure_is_retried_and_succeeds() {
    let (addr, accepts, _h) =
        spawn_fake(vec![Behavior::CloseAfterRead, Behavior::Respond200]).await;
    let gw = spawn_direct(&format!("http://{addr}"), &[]).await;

    let resp = post(&gw).send().await.unwrap();
    assert_eq!(resp.status(), 200, "第一次失败后应被重试救回");
    let _ = resp.bytes().await.unwrap();
    assert_eq!(accepts.load(Ordering::SeqCst), 2, "应恰好尝试 2 次");
}

/// SC-003：持续连接失败 → 总尝试次数 == max_retries + 1，最后 502。
#[tokio::test]
async fn persistent_connect_failure_stops_after_max_retries() {
    let (addr, accepts, _h) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let gw = spawn_direct(&format!("http://{addr}"), &[]).await;

    let resp = post(&gw).send().await.unwrap();
    assert_eq!(resp.status(), 502);
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        2,
        "默认重试 1 次，共 2 次尝试"
    );
}

/// SC-001：上游静默（接受连接但不写响应头）→ 客户端在 5 秒内拿到 502，不再永久等待。
#[tokio::test]
async fn silent_upstream_fails_fast() {
    let (addr, _accepts, _h) = spawn_fake(vec![Behavior::Silent]).await;
    let gw = spawn_direct(
        &format!("http://{addr}"),
        &[("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "300")],
    )
    .await;

    let started = Instant::now();
    let resp = post(&gw).send().await.unwrap();
    let elapsed = started.elapsed();
    assert_eq!(resp.status(), 502);
    assert!(
        elapsed < Duration::from_secs(5),
        "上游静默时应在 5 秒内失败，实际 {:?}",
        elapsed
    );
}

/// SC-004a：上游 500 → 只请求 1 次（HTTP 错误不重试）。
#[tokio::test]
async fn http_500_is_not_retried() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(500)
                .set_body_raw(br#"{"type":"error"}"#.to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    let gw = spawn_direct(&base, &[]).await;

    let resp = post(&gw).send().await.unwrap();
    assert_eq!(resp.status(), 500);
    assert_eq!(
        up.received_requests().await.unwrap().len(),
        1,
        "HTTP 500 不应触发重试"
    );
}

/// SC-004b：流式中途断开 → 只连接 1 次（响应开始后不重试）。
#[tokio::test]
async fn stream_started_is_not_retried() {
    let (addr, accepts, _h) = spawn_fake(vec![Behavior::SseThenClose]).await;
    let gw = spawn_direct(&format!("http://{addr}"), &[]).await;

    let mut resp = post(&gw).send().await.unwrap();
    assert_eq!(resp.status(), 200);
    let mut got = Vec::new();
    while let Some(chunk) = resp.chunk().await.unwrap() {
        got.extend_from_slice(&chunk);
    }
    assert!(
        got.windows(b"message_start".len())
            .any(|w| w == b"message_start"),
        "应收到那个 SSE 事件"
    );
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        1,
        "流式断开后不得重新发起请求"
    );
}

/// `max_retries = 0`：只尝试 1 次。
#[tokio::test]
async fn retries_zero_attempts_once() {
    let (addr, accepts, _h) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let gw = spawn_direct(
        &format!("http://{addr}"),
        &[("GATEWAY_UPSTREAM_MAX_RETRIES", "0")],
    )
    .await;

    let resp = post(&gw).send().await.unwrap();
    assert_eq!(resp.status(), 502);
    assert_eq!(accepts.load(Ordering::SeqCst), 1, "retries=0 时只尝试 1 次");
}
