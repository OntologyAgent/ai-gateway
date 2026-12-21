//! M0.6 / M13.4 用量通道健康：`GET /admin/usage-health` 暴露队列容量、排队、丢弃计数与写库指标。
//!
//! 契约要点：
//! - 守卫与其它管理接口同族：未配置令牌 → 404 `admin_surface_disabled`，令牌错误 / 缺失 → 401；
//! - `sink=log` 时不写库，`write` 为 `null`；
//! - `sink=sqlite` 时 `write` 有次数 / 失败 / 最近与最大耗时；
//! - 响应不含库路径、密钥或事件内容。
mod common;

use common::{chat_client, mock_upstream, random_token, spawn_gateway, TestGateway};
use serde_json::Value;
use std::path::PathBuf;

fn temp_usage_path() -> PathBuf {
    let dir = std::env::temp_dir().join(format!("usage-health-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    dir.join("usage.db")
}

async fn get_health(gw: &TestGateway, token: Option<&str>) -> (u16, Value, String) {
    let mut req = chat_client().get(format!("{}/admin/usage-health", gw.base));
    if let Some(t) = token {
        req = req.header("authorization", format!("Bearer {t}"));
    }
    let resp = req.send().await.expect("send usage-health request");
    let status = resp.status().as_u16();
    let cache_control = resp
        .headers()
        .get("cache-control")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let body = resp.json().await.expect("usage-health body is json");
    (status, body, cache_control)
}

#[tokio::test]
async fn usage_health_reports_log_sink_queue_and_null_write() {
    let (_up, base) = mock_upstream().await;
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("GATEWAY_USAGE_QUEUE_CAPACITY", "16"),
        ],
    )
    .await;

    let (status, body, cache_control) = get_health(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(cache_control, "no-store");
    assert_eq!(body["sink"], "log");
    assert!(body["write"].is_null(), "日志模式不写库，write 应为 null");
    assert_eq!(body["queue"]["capacity"], 16);
    assert_eq!(body["queue"]["queued"], 0);
    assert_eq!(body["queue"]["dropped"], 0);
    assert_eq!(body["queue"]["dropped_closed"], 0);
    assert_eq!(body["queue"]["missing_model"], 0);
    assert_eq!(body["queue"]["attribution_discards"], 0);
    let raw = body.to_string();
    assert!(!raw.contains("usage.db"), "响应不得暴露库路径: {raw}");
}

#[tokio::test]
async fn usage_health_reports_sqlite_write_metrics() {
    let (_up, base) = mock_upstream().await;
    let admin = random_token();
    let usage_path = temp_usage_path();
    let usage_path_text = usage_path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", usage_path_text.as_str()),
        ],
    )
    .await;

    let (status, body, _) = get_health(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["sink"], "sqlite");
    let write = body["write"].as_object().expect("sqlite 模式 write 是对象");
    for field in ["count", "failed", "last_ms", "max_ms"] {
        assert!(write[field].is_u64(), "write.{field} 应为非负整数: {body}");
    }
    assert_eq!(write["count"], 0, "还没写事件时次数为 0");
    assert_eq!(write["failed"], 0);
}

#[tokio::test]
async fn usage_health_requires_admin_token() {
    let (_up, base) = mock_upstream().await;

    let disabled = spawn_gateway(&base, &[]).await;
    let (status, body, _) = get_health(&disabled, Some(&random_token())).await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "admin_surface_disabled");

    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, _, _) = get_health(&gw, None).await;
    assert_eq!(status, 401);
    let wrong = random_token();
    let (status, body, _) = get_health(&gw, Some(&wrong)).await;
    assert_eq!(status, 401);
    let raw = body.to_string();
    assert!(
        !raw.contains(&admin) && !raw.contains(&wrong),
        "401 body 不得回显令牌"
    );
}
