//! 数据面夹具并行就绪判定的确定性回归用例(议题 #302 AC-4)。
//!
//! 背景：`wait_healthy` 原来先探 `/healthz`、再看子进程退出，且只认 200；
//! 并行用例共用刚释放的端口时，绑不上端口的输家会收到赢家的 200 并当作自己已就绪，
//! 赢家退出后输家请求被拒，表现为与产品无关的偶发失败。
//!
//! 这里用「占着端口的假健康服务」确定性复现：网关子进程绑不上端口退出，但端口上
//! 另一个服务的 `/healthz` 返回 200。判定必须要求本子进程存活且日志出现自己的
//! `listening` 记录，否则只能判为端口竞争并重试换端口，不能当成自己的网关就绪。
mod common;

use std::{
    net::SocketAddr,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
};

use common::{
    chat_client, mock_upstream, reserve_port, spawn_gateway_with_ports, start_gateway_at,
    wait_healthy, StartupFailure,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
};

/// 起一个只会回 `/healthz` 200 的假服务，占住指定端口，模拟「抢走端口并已就绪的并行用例」。
async fn decoy_health_server() -> SocketAddr {
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind decoy listener");
    let addr = listener.local_addr().expect("decoy local_addr");
    tokio::spawn(async move {
        loop {
            let Ok((mut socket, _)) = listener.accept().await else {
                break;
            };
            tokio::spawn(async move {
                let mut request = [0u8; 2048];
                let _ = socket.read(&mut request).await;
                let body = r#"{"ok":true}"#;
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = socket.write_all(response.as_bytes()).await;
                let _ = socket.shutdown().await;
            });
        }
    });
    addr
}

/// 假服务的 `/healthz` 返回 200，但网关子进程绑不上端口已退出：必须判为端口竞争，
/// 而不是「网关已就绪」。
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn foreign_healthz_on_taken_port_is_not_treated_as_gateway_ready() {
    let decoy = decoy_health_server().await;
    let (_up, base) = mock_upstream().await;
    let mut gw = start_gateway_at(decoy, &base, &[]);

    match wait_healthy(&mut gw).await {
        Err(StartupFailure::PortConflict) => {}
        Ok(()) => panic!(
            "端口 {} 上只有别人的 /healthz 200、本子进程已退出时，不能判定网关就绪",
            decoy
        ),
        Err(StartupFailure::Other(log)) => {
            panic!("网关子进程因端口被占退出，应判为 PortConflict（可重试），不是其它失败：\n{log}")
        }
    }
}

/// 头一次分配到的端口被假健康服务占着：必须识别为端口竞争并换到空闲端口，
/// 最终返回的网关地址不能是假服务地址，且真实网关健康。
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn port_conflict_against_healthy_decoy_is_retried_to_a_free_port() {
    let decoy = decoy_health_server().await;
    let (_up, base) = mock_upstream().await;
    let calls = Arc::new(AtomicUsize::new(0));
    let calls_in_source = calls.clone();

    let gw = spawn_gateway_with_ports(&base, &[], || {
        let n = calls_in_source.fetch_add(1, Ordering::SeqCst) + 1;
        if n == 1 {
            decoy
        } else {
            reserve_port()
        }
    })
    .await;

    assert_eq!(
        calls.load(Ordering::SeqCst),
        2,
        "第一次落到假健康服务占用的端口，应识别端口竞争并换端口重试一次"
    );
    assert_ne!(
        gw.addr, decoy,
        "不能把占着端口、只回 /healthz 200 的假服务当成自己的网关"
    );
    let resp = chat_client()
        .get(format!("{}/healthz", gw.base))
        .send()
        .await
        .expect("probe real gateway healthz");
    assert_eq!(resp.status(), 200, "重试后拿到的网关必须真实健康");
}
