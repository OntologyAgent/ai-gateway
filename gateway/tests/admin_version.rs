//! M0.1 网关健康与版本：\`GET /admin/version\` 暴露版本、构建提交号、启动时刻与运行时长。
//!
//! 契约要点：
//! - 不要求配置登记库：单上游模式下 \`/admin/snapshot\` 是 404，版本照样能答——
//!   「跑的是哪个提交、起来多久了」与登记无关；
//! - 只读：四个值全部来自进程自身，不探测库、不碰上游；
//! - 守卫与其它管理接口同族：未配置令牌 → 404 \`admin_surface_disabled\`，令牌错误 → 401；
//! - \`cache-control: no-store\`：反代不得缓存。
mod common;

use common::{chat_client, mock_upstream, random_token, spawn_gateway, TestGateway};
use serde_json::Value;

async fn get_version(gw: &TestGateway, token: Option<&str>) -> (u16, Value, String) {
    let mut req = chat_client().get(format!("{}/admin/version", gw.base));
    if let Some(t) = token {
        req = req.header("authorization", format!("Bearer {t}"));
    }
    let resp = req.send().await.expect("send version request");
    let status = resp.status().as_u16();
    let cache_control = resp
        .headers()
        .get("cache-control")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let body = resp.json().await.expect("version body is json");
    (status, body, cache_control)
}

/// 没配登记库也要 200：四个字段齐、类型对、值自洽。
#[tokio::test]
async fn version_reports_build_and_start_without_registry() {
    let (_up, base) = mock_upstream().await;
    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;

    let (status, body, cache_control) = get_version(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(cache_control, "no-store");
    assert_eq!(body["version"], env!("CARGO_PKG_VERSION"));

    let commit = body["build_commit"]
        .as_str()
        .expect("build_commit is a string");
    let bare = commit.strip_suffix("-dirty").unwrap_or(commit);
    assert!(
        bare == "unknown"
            || ((7..=64).contains(&bare.len()) && bare.bytes().all(|b| b.is_ascii_hexdigit())),
        "build_commit 形如提交号或 unknown: {commit}"
    );

    let started = body["started_at"].as_str().expect("started_at is a string");
    assert_eq!(started.len(), 20, "RFC 3339 秒级: {started}");
    assert!(started.ends_with('Z'), "必须是 UTC: {started}");

    let uptime = body["uptime_seconds"]
        .as_u64()
        .expect("uptime_seconds is a non-negative integer");
    assert!(uptime < 120, "刚起的网关运行时长应当很小: {uptime}");
}

/// 守卫与其它管理接口同族，两段语义不同：
/// - 没配管理令牌 → 404 `admin_surface_disabled`（管理面没开就是没开，带什么令牌都一样）；
/// - 配了令牌但请求没带或带错 → 401，且不回显令牌。
#[tokio::test]
async fn version_requires_admin_token() {
    let (_up, base) = mock_upstream().await;

    let disabled = spawn_gateway(&base, &[]).await;
    let (status, body, _) = get_version(&disabled, Some(&random_token())).await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "admin_surface_disabled");

    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, _, _) = get_version(&gw, None).await;
    assert_eq!(status, 401, "配了令牌却没带 → 401，不是 404");

    let wrong = random_token();
    let (status, body, _) = get_version(&gw, Some(&wrong)).await;
    assert_eq!(status, 401);
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "authentication_error");
    assert_eq!(body["error"]["message"], "invalid admin token");
    let raw = body.to_string();
    assert!(
        !raw.contains(&admin) && !raw.contains(&wrong),
        "401 body 不得回显令牌"
    );
}
