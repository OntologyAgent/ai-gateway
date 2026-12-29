//! 停机是优雅的——容器正常停止（SIGTERM）与本机 Ctrl-C（SIGINT）走同一条优雅退出路径。
//!
//! 用现有子进程夹具起网关，再对**子进程**发真实信号：`kill -TERM <pid>` / `kill -INT <pid>`。
//! 不能用 `Child::kill()`——那是 SIGKILL，测不到优雅关闭。
//!
//! 覆盖：空载与在途流式请求两种状态；在途流式请求用可控节奏的 TCP 假上游，
//! 流在宽限期内自然结束后才核对进程退出。整个文件只在 unix 下编译（SIGTERM 是 unix 概念）。
#![cfg(unix)]

mod common;

use std::{
    net::SocketAddr,
    process::{Child, Command, ExitStatus},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};

use common::{chat_client, spawn_gateway};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::oneshot,
};

/// 容器编排的宽限期（`compose.yaml` 的 `stop_grace_period: 15s`）。超过它容器会发 SIGKILL（退出码 137）。
const CONTAINER_GRACE_PERIOD: Duration = Duration::from_secs(15);
/// 正常停止后要求 5 秒内退出。
const EXIT_LIMIT: Duration = Duration::from_secs(5);

/// 向子进程发真实信号。
fn send_signal(pid: u32, signal: &str) {
    let sent = Command::new("kill")
        .arg(format!("-{signal}"))
        .arg(pid.to_string())
        .status()
        .expect("run kill");
    assert!(sent.success(), "kill -{signal} {pid} 失败");
}

/// 等子进程在截止时间前退出；到点仍活着直接 panic（避免回归成挂死或等宽限期被强杀）。
async fn wait_exit_before(child: &mut Child, deadline: Instant, context: &str) -> ExitStatus {
    loop {
        if let Some(status) = child.try_wait().expect("try_wait") {
            return status;
        }
        if Instant::now() >= deadline {
            panic!("{context}：规定时限内没有退出（未按优雅退出路径结束，可能挂死或被强杀）");
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

/// 退出码必须是 0：被 SIGKILL 强杀时没有退出码（shell 里显示 137），不能用它冒充正常退出。
fn assert_exit_zero(status: ExitStatus, context: &str) {
    assert_eq!(
        status.code(),
        Some(0),
        "{context}：应正常退出（退出码 0），实际 {status:?}；无退出码说明被信号强杀（如 SIGKILL=137）"
    );
}

/// 停止信号发出后，网关必须在宽限时间内停止接受新连接（监听端口拒绝连接）。
async fn assert_new_connections_rejected(addr: SocketAddr, patience: Duration, context: &str) {
    let deadline = Instant::now() + patience;
    loop {
        match TcpStream::connect(addr).await {
            Err(_) => return,
            Ok(stream) => {
                drop(stream);
                if Instant::now() >= deadline {
                    panic!(
                        "{context}：停止信号发出 {patience:?} 后仍能建立新连接，未停止接受新请求"
                    );
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        }
    }
}

/// 日志里是否记录了指定信号触发优雅关闭。
fn shutdown_logged(log: &str, expected_signal: &str) -> bool {
    log.lines()
        .filter_map(|line| serde_json::from_str::<serde_json::Value>(line).ok())
        .any(|value| {
            value.pointer("/fields/message").and_then(|v| v.as_str()) == Some("shutdown requested")
                && value.pointer("/fields/signal").and_then(|v| v.as_str()) == Some(expected_signal)
        })
}

/// 空载状态发信号：停止接受新请求 → 正常退出（退出码 0）且 5 秒内结束。
async fn stop_idle_with(signal: &str) -> (Option<i32>, u128) {
    let mut gw = spawn_gateway("https://api.deepseek.com/anthropic", &[]).await;
    let log_signal = format!("SIG{signal}");
    let pid = gw.child.id();
    let started = Instant::now();
    send_signal(pid, signal);

    assert_new_connections_rejected(
        gw.addr,
        Duration::from_secs(1),
        &format!("空载收到 {log_signal}"),
    )
    .await;
    let status = wait_exit_before(
        &mut gw.child,
        started + EXIT_LIMIT,
        &format!("空载收到 {log_signal}"),
    )
    .await;
    let ms = started.elapsed().as_millis();
    assert_exit_zero(status, &format!("空载收到 {log_signal}"));
    assert!(
        ms < EXIT_LIMIT.as_millis(),
        "空载收到 {log_signal} 后退出耗时 {ms}ms，应小于 5 秒且远小于容器 {}s 宽限期",
        CONTAINER_GRACE_PERIOD.as_secs()
    );
    let log = tokio::fs::read_to_string(&gw.log_path)
        .await
        .unwrap_or_default();
    assert!(
        shutdown_logged(&log, &log_signal),
        "日志应记录 {log_signal} 触发优雅关闭: {log}"
    );
    (status.code(), ms)
}

// ─── 可控节奏的流式假上游 ────────────────────────────────────────────────────

const SSE_HEAD: &[u8] =
    b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncache-control: no-cache\r\n\r\n";

fn sse_event(event: &str, data: &str) -> Vec<u8> {
    format!("event: {event}\ndata: {data}\n\n").into_bytes()
}

/// 在途长流脚本：`first` 在停止信号前已经到达客户端，`rest` 由测试释放后才发。
/// 两段合起来是包含完整 `message_stop` 的正常流式响应。
fn inflight_script() -> (Vec<u8>, Vec<u8>) {
    let mut first = Vec::new();
    first.extend_from_slice(&sse_event(
        "message_start",
        r#"{"type":"message_start","message":{"id":"msg_shutdown","role":"assistant"}}"#,
    ));
    first.extend_from_slice(&sse_event(
        "content_block_start",
        r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
    ));
    first.extend_from_slice(&sse_event(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"part 1 "}}"#,
    ));

    let mut rest = Vec::new();
    rest.extend_from_slice(&sse_event(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"part 2"}}"#,
    ));
    rest.extend_from_slice(&sse_event(
        "content_block_stop",
        r#"{"type":"content_block_stop","index":0}"#,
    ));
    rest.extend_from_slice(&sse_event(
        "message_delta",
        r#"{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}"#,
    ));
    rest.extend_from_slice(&sse_event("message_stop", r#"{"type":"message_stop"}"#));
    (first, rest)
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

/// 读完一个 HTTP 请求（头 + 按 Content-Length 读 body），避免对端拿到 RST。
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
        .find(|line| line.to_ascii_lowercase().starts_with("content-length:"))
        .and_then(|line| line.split(':').nth(1))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    let mut got = total - head_end;
    while got < content_length {
        match sock.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(n) => got += n,
        }
    }
}

struct GatedUpstream {
    addr: SocketAddr,
    /// 释放后上游才写 `rest`（含 `message_stop`）并关闭连接。
    release: oneshot::Sender<()>,
    /// 第一条流式连接之外的新连接数：停止接受新请求后应为 0。
    late_connections: Arc<AtomicUsize>,
    handle: tokio::task::JoinHandle<()>,
}

/// 起一个两段式流式假上游：
/// - 第 1 条连接：立刻写响应头与 `first`，停在 `release` 前等待，释放后再写 `rest` 并正常关闭；
/// - 后续连接：记录数量并立刻回 200，供“停止后仍接受新请求”的回退被测试发现。
async fn start_gated_stream_upstream(first: Vec<u8>, rest: Vec<u8>) -> GatedUpstream {
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind gated upstream");
    let addr = listener.local_addr().expect("gated upstream addr");
    let (release_tx, release_rx) = oneshot::channel::<()>();
    let late_connections = Arc::new(AtomicUsize::new(0));
    let late_for_task = late_connections.clone();

    let handle = tokio::spawn(async move {
        let mut conn_index = 0usize;
        let mut release_rx = Some(release_rx);
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let index = conn_index;
            conn_index += 1;
            if index == 0 {
                let rx = release_rx.take().expect("第一条连接持有释放开关");
                let first = first.clone();
                let rest = rest.clone();
                tokio::spawn(async move {
                    read_http_request(&mut sock).await;
                    if sock.write_all(SSE_HEAD).await.is_err()
                        || sock.write_all(&first).await.is_err()
                    {
                        return;
                    }
                    let _ = rx.await;
                    if sock.write_all(&rest).await.is_ok() {
                        let _ = sock.shutdown().await;
                    }
                });
            } else {
                let late = late_for_task.clone();
                tokio::spawn(async move {
                    read_http_request(&mut sock).await;
                    late.fetch_add(1, Ordering::SeqCst);
                    let body = r#"{"id":"late","type":"message","role":"assistant","content":[]}"#;
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: {}\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                    let _ = sock.shutdown().await;
                });
            }
        }
    });

    GatedUpstream {
        addr,
        release: release_tx,
        late_connections,
        handle,
    }
}

/// 在途流式请求状态下发信号：
/// 1. 收到首块后发信号；
/// 2. 网关停止接受新连接，且不立即打断仍在进行的流；
/// 3. 宽限期内让上游自然写完并关闭，客户端收到完整流（含 `message_stop`）；
/// 4. 流结束后 5 秒内退出码 0，且从停止信号到退出总耗时不超过容器 15 秒宽限期。
async fn inflight_shutdown(signal: &str) {
    let log_signal = format!("SIG{signal}");
    let (first, rest) = inflight_script();
    let expected_body = [first.clone(), rest.clone()].concat();
    let GatedUpstream {
        addr,
        release,
        late_connections,
        handle,
    } = start_gated_stream_upstream(first, rest).await;
    let mut gw = spawn_gateway(&format!("http://{addr}"), &[]).await;
    let pid = gw.child.id();

    let (first_chunk_tx, first_chunk_rx) = oneshot::channel::<()>();
    let (body_tx, mut body_rx) = oneshot::channel::<Result<(u16, Vec<u8>), String>>();
    let base = gw.base.clone();
    let token = gw.gateway_token.clone();
    let stream_task = tokio::spawn(async move {
        let client = chat_client();
        let resp = client
            .post(format!("{base}/v1/messages"))
            .header("authorization", format!("Bearer {token}"))
            .header("content-type", "application/json")
            .body(r#"{"model":"deepseek-flash","stream":true}"#)
            .send()
            .await;
        let mut resp = match resp {
            Ok(resp) => resp,
            Err(e) => {
                let _ = body_tx.send(Err(format!("发送流式请求失败: {e}")));
                return;
            }
        };
        let status = resp.status().as_u16();
        if status != 200 {
            let _ = body_tx.send(Err(format!("期望 200，实际 {status}")));
            return;
        }
        let mut first_chunk_tx = Some(first_chunk_tx);
        let mut all = Vec::new();
        loop {
            match resp.chunk().await {
                Ok(Some(chunk)) => {
                    all.extend_from_slice(&chunk);
                    if let Some(tx) = first_chunk_tx.take() {
                        let _ = tx.send(());
                    }
                }
                Ok(None) => {
                    let _ = body_tx.send(Ok((status, all)));
                    break;
                }
                Err(e) => {
                    let _ = body_tx.send(Err(format!(
                        "读取流失败（流被中断）；已收到 {} 字节: {e}",
                        all.len()
                    )));
                    break;
                }
            }
        }
    });

    tokio::time::timeout(Duration::from_secs(5), first_chunk_rx)
        .await
        .expect("5 秒内没收到流式响应首块；网关未把流式响应送达客户端")
        .expect("首块通知通道关闭");

    let signal_at = Instant::now();
    send_signal(pid, signal);
    assert_new_connections_rejected(
        gw.addr,
        Duration::from_secs(1),
        &format!("在途流式请求收到 {log_signal}"),
    )
    .await;

    // 流还在进行：网关必须保持存活，不能立即强行中断在途响应。
    tokio::time::sleep(Duration::from_millis(300)).await;
    assert!(
        gw.child.try_wait().expect("try_wait").is_none(),
        "在途流式响应未结束，网关不应在收到 {log_signal} 后立即退出"
    );
    assert!(
        matches!(body_rx.try_recv(), Err(oneshot::error::TryRecvError::Empty)),
        "在途流式响应未结束，客户端不应提前收到结束（流被中断）"
    );
    assert!(!stream_task.is_finished(), "客户端流任务不应提前结束");

    // 宽限期内让上游自然写完并关闭连接。
    release.send(()).expect("释放上游剩余流");
    let body = tokio::time::timeout(Duration::from_secs(5), body_rx)
        .await
        .expect("释放上游后 5 秒内流没有结束")
        .expect("响应通道关闭");
    let stream_finished_at = Instant::now();
    let (status, got) = body.unwrap_or_else(|e| panic!("客户端未收到完整流：{e}"));
    assert_eq!(status, 200);
    assert_eq!(
        got, expected_body,
        "在途流式响应必须按正常流程收尾，客户端收到完整流（含 message_stop）"
    );
    assert!(
        String::from_utf8_lossy(&got).contains("event: message_stop"),
        "客户端缺少流结束事件 message_stop"
    );
    stream_task.await.expect("客户端流任务结束");

    let exit_status = wait_exit_before(
        &mut gw.child,
        stream_finished_at + EXIT_LIMIT,
        &format!("流结束后 {log_signal}"),
    )
    .await;
    let after_stream = stream_finished_at.elapsed();
    let total = signal_at.elapsed();
    assert_exit_zero(exit_status, &format!("在途流式请求收到 {log_signal}"));
    assert!(
        after_stream <= EXIT_LIMIT,
        "流结束后 {after_stream:?} 才退出，超过 5 秒"
    );
    assert!(
        total <= CONTAINER_GRACE_PERIOD,
        "从停止信号到退出共 {total:?}，超过容器宽限期 {CONTAINER_GRACE_PERIOD:?}（会被 SIGKILL/137）"
    );
    assert_eq!(
        late_connections.load(Ordering::SeqCst),
        0,
        "停止接受新请求后不应再把新请求转给上游"
    );
    let log = tokio::fs::read_to_string(&gw.log_path)
        .await
        .unwrap_or_default();
    assert!(
        shutdown_logged(&log, &log_signal),
        "日志应记录 {log_signal} 触发优雅关闭: {log}"
    );
    handle.abort();
}

// ─── 用例 ────────────────────────────────────────────────────────────────────

/// AC-1：容器正常停止（`docker stop` 发 SIGTERM）空载——停止接受新请求、退出码 0、5 秒内退出。
#[tokio::test]
async fn sigterm_idle_rejects_new_connections_and_exits_zero_within_5s() {
    let (code, ms) = stop_idle_with("TERM").await;
    assert_eq!(code, Some(0), "SIGTERM 应触发优雅退出（退出码 0）");
    assert!(ms < 5000, "SIGTERM 退出耗时 {ms}ms，应小于 5 秒");
}

/// AC-2：容器正常停止（SIGTERM）时有在途流式请求——先收尾再退出，退出码 0，不等宽限期满被强杀。
#[tokio::test]
async fn sigterm_inflight_stream_finishes_completely_then_exits_zero_within_grace_period() {
    inflight_shutdown("TERM").await;
}

/// AC-3：本机 Ctrl-C（SIGINT）空载——与容器正常停止走同一优雅退出路径，退出码 0，5 秒内退出。
#[tokio::test]
async fn sigint_idle_rejects_new_connections_and_exits_zero_within_5s() {
    let (code, ms) = stop_idle_with("INT").await;
    assert_eq!(code, Some(0), "SIGINT 应触发优雅退出（退出码 0）");
    assert!(ms < 5000, "SIGINT 退出耗时 {ms}ms");
}

/// AC-3：本机 Ctrl-C（SIGINT）时有在途流式请求——流按正常流程收尾后退出码 0、5 秒内退出。
#[tokio::test]
async fn sigint_inflight_stream_finishes_completely_then_exits_zero_within_grace_period() {
    inflight_shutdown("INT").await;
}
