//! 夹具端口竞争的**确定性**回归用例。
//!
//! 背景：`common::reserve_port` 先占端口再立即释放、交给网关子进程去绑；同一测试二进制里
//! 并行用例可能抢走这个刚释放的端口，子进程绑不上就启动即退出，表现为「网关 10 秒内没就绪」。
//!
//! 这里不靠概率撞：测试自己占住一个端口，端口来源闭包头两次返回它、第三次返回空闲端口，
//! 于是冲突百分之百发生。去掉 `spawn_gateway_with_ports` 的重试逻辑，用例一必然变红。
mod common;

use std::{
    net::TcpListener,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
};

use common::{
    chat_client, log_indicates_port_conflict, mock_upstream, reserve_port, spawn_gateway_with_ports,
};

/// 端口来源被调用了几次。
static CALLS: AtomicUsize = AtomicUsize::new(0);

/// 头两次给被占端口、第三次给空闲端口；断言夹具重试到第三次并拿到健康的网关。
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn port_conflict_is_retried_until_a_free_port_is_found() {
    // 测试自己占住端口 P，模拟「并行用例抢走了刚释放的端口」。
    let held = TcpListener::bind("127.0.0.1:0").expect("bind held port");
    let held_addr = held.local_addr().expect("held addr");

    let (_up, base) = mock_upstream().await;
    CALLS.store(0, Ordering::SeqCst);
    let gw = spawn_gateway_with_ports(&base, &[], || {
        let n = CALLS.fetch_add(1, Ordering::SeqCst) + 1;
        if n <= 2 {
            held_addr
        } else {
            reserve_port()
        }
    })
    .await;

    assert_eq!(
        CALLS.load(Ordering::SeqCst),
        3,
        "端口来源应被调用三次：两次撞上被占端口，第三次换成空闲端口"
    );
    // 拿到的网关确实就绪，而不是一个已退出的子进程。
    let resp = chat_client()
        .get(format!("{}/healthz", gw.base))
        .send()
        .await
        .expect("probe healthz");
    assert_eq!(resp.status(), 200, "重试后拿到的网关必须健康");
    drop(held);
}

/// 端口占用标记的判定：只有真的出现 `Address already in use` 才允许重试。
#[test]
fn port_conflict_marker_is_recognised_only_for_real_conflicts() {
    let real = concat!(
        "{\"timestamp\":\"2026-12-08T21:57:54Z\",\"level\":\"INFO\",",
        "\"fields\":{\"message\":\"startup\",\"startup\":\"listen=127.0.0.1:53452 ...\"}}\n",
        "serve failed: listen 127.0.0.1:53452 failed: Address already in use (os error 48)\n",
    );
    assert!(log_indicates_port_conflict(real));

    // 真实启动失败不能被当成端口竞争（否则重试会掩盖它）。
    assert!(!log_indicates_port_conflict(
        "GATEWAY_TOKEN and DEEPSEEK_API_KEY must differ"
    ));
    assert!(!log_indicates_port_conflict(
        "keys store sqlite: unable to open database file"
    ));
    assert!(!log_indicates_port_conflict(""));
}

/// 真实启动失败（两把密钥相等）**不得**被重试：端口来源只应被调用一次。
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn real_startup_failure_is_not_retried() {
    let (_up, base) = mock_upstream().await;
    let calls = Arc::new(AtomicUsize::new(0));
    let calls_in_task = calls.clone();

    let handle = tokio::spawn(async move {
        spawn_gateway_with_ports(
            &base,
            &[
                ("GATEWAY_TOKEN", "same-token"),
                ("DEEPSEEK_API_KEY", "same-token"),
            ],
            || {
                calls_in_task.fetch_add(1, Ordering::SeqCst);
                reserve_port()
            },
        )
        .await
    });

    match handle.await {
        Ok(_) => panic!("真实启动失败必须让 spawn_gateway_with_ports 失败，而不是返回网关"),
        Err(join_error) => {
            assert!(join_error.is_panic(), "应通过 panic 报告失败: {join_error}");
        }
    }
    assert_eq!(
        calls.load(Ordering::SeqCst),
        1,
        "非端口竞争的启动失败不得重试（重试会掩盖真实问题）"
    );
}
