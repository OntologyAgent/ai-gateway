//! T002：停机是优雅的——SIGTERM 与 SIGINT 都以退出码 0、限时内退出。
//!
//! 用现有子进程夹具起网关，再对**子进程**发真实信号：`kill -TERM <pid>` / `kill -INT <pid>`。
//! 不能用 `Child::kill()`——那是 SIGKILL，测不到优雅关闭。
//!
//! 整个文件只在 unix 下编译（SIGTERM 是 unix 概念；`kill` 命令也是）。
#![cfg(unix)]

mod common;

use std::{
    process::Command,
    time::{Duration, Instant},
};

use common::spawn_gateway;

/// 发信号并等子进程退出，返回 `(退出码, 耗时毫秒)`；5 秒内没退出就 panic（避免回归成挂死）。
async fn stop_with(signal: &str) -> (Option<i32>, u128) {
    let mut gw = spawn_gateway("https://api.deepseek.com/anthropic", &[]).await;
    let pid = gw.child.id();

    let sent = Command::new("kill")
        .arg(format!("-{signal}"))
        .arg(pid.to_string())
        .status()
        .expect("run kill");
    assert!(sent.success(), "kill -{signal} {pid} 失败");

    let started = Instant::now();
    let status = loop {
        match gw.child.try_wait().expect("try_wait") {
            Some(status) => break status,
            None => {
                assert!(
                    started.elapsed() <= Duration::from_secs(5),
                    "网关收到 {signal} 后 5 秒内没有退出（回归成挂死）"
                );
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        }
    };
    // gw 在这里 Drop：夹具会 kill + wait；进程已退出，不影响上面拿到的 status。
    (status.code(), started.elapsed().as_millis())
}

/// 容器 `docker stop` 发的是 SIGTERM：必须优雅退出（退出码 0），不能等宽限期满被 SIGKILL。
#[tokio::test]
async fn sigterm_exits_zero_within_5s() {
    let (code, ms) = stop_with("TERM").await;
    assert_eq!(code, Some(0), "SIGTERM 应触发优雅退出（退出码 0）");
    assert!(
        ms < 5000,
        "SIGTERM 退出耗时 {ms}ms，应远小于容器 10s 宽限期"
    );
}

/// 本机 Ctrl-C 行为不变（FR-002）。
#[tokio::test]
async fn sigint_exits_zero_within_5s() {
    let (code, ms) = stop_with("INT").await;
    assert_eq!(code, Some(0), "SIGINT 应触发优雅退出（退出码 0）");
    assert!(ms < 5000, "SIGINT 退出耗时 {ms}ms");
}
