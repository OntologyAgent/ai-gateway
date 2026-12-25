//! M1.4 / 7.4 熔断状态只读快照：GET /admin/circuits。
//!
//! 契约要点：
//! - 守卫与其它管理接口同族：未配置令牌 404 admin_surface_disabled，错令牌 401；
//! - 已加载但还没有流量的线路按 closed 补齐，带路由元数据（provider / model_name / upstream_model / native_format）；
//! - 连续失败达到阈值后 state=open，给出 opened_at / open_until / cooldown_remaining_ms / last_failure_at；
//! - **只读**：反复 GET 不改变状态与计数，也不创建熔断器；
//! - 重载后已不在选路表里的旧键保留（loaded=false、元数据为空）；
//! - 单上游兜底模式（无登记库）也能答：键是 ::single-upstream::，loaded=false。
mod common;

use common::{
    build_registry_db, chat_client, random_token, spawn_gateway, RegistrySeed, TempDb, TestGateway,
};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use std::path::Path;

async fn get_circuits(gw: &TestGateway, token: Option<&str>) -> (u16, Value, String) {
    let mut req = chat_client().get(format!("{}/admin/circuits", gw.base));
    if let Some(token) = token {
        req = req.header("authorization", format!("Bearer {token}"));
    }
    let resp = req.send().await.expect("send");
    let status = resp.status().as_u16();
    let cache_control = resp
        .headers()
        .get("cache-control")
        .and_then(|value| value.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let body = resp.json().await.unwrap_or(Value::Null);
    (status, body, cache_control)
}

async fn post_chat(gw: &TestGateway, model: &str) -> u16 {
    let resp = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(
            json!({
                "model": model,
                "max_tokens": 1,
                "messages": [{ "role": "user", "content": "hi" }],
            })
            .to_string(),
        )
        .send()
        .await
        .expect("send chat");
    resp.status().as_u16()
}

fn circuit<'a>(body: &'a Value, key: &str) -> &'a Value {
    body["circuits"]
        .as_array()
        .expect("circuits array")
        .iter()
        .find(|item| item["key"] == key)
        .unwrap_or_else(|| panic!("{key} 不在熔断表里：{body}"))
}

async fn exec_db(path: &Path, sql: &str) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open db");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .expect("run sql");
    pool.close().await;
}

fn registry_env(registry: &TempDb) -> String {
    registry.path.to_string_lossy().into_owned()
}

#[tokio::test]
async fn circuits_list_loaded_endpoints_closed_and_stay_unchanged_on_reads() {
    let registry = build_registry_db(&[
        RegistrySeed::chat("d1", "m-alpha", 10),
        RegistrySeed::chat("d2", "m-beta", 20),
    ])
    .await;
    let registry_path = registry_env(&registry);
    let admin = random_token();
    let gw = spawn_gateway(
        "http://127.0.0.1:9",
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ],
    )
    .await;

    let (status, body, cache_control) = get_circuits(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(cache_control, "no-store");
    let circuits = body["circuits"].as_array().expect("circuits");
    assert_eq!(circuits.len(), 2, "已加载但无流量的线路也要列出");
    let d1 = circuit(&body, "d1");
    assert_eq!(d1["state"], "closed");
    assert_eq!(d1["consecutive_failures"], 0);
    assert_eq!(d1["loaded"], true);
    assert_eq!(d1["opened_at"], Value::Null);
    assert_eq!(d1["open_until"], Value::Null);
    assert_eq!(d1["cooldown_remaining_ms"], Value::Null);
    assert_eq!(d1["last_failure_at"], Value::Null);
    assert_eq!(d1["provider"], "Provider One");
    assert_eq!(d1["model_name"], "m-alpha");
    assert_eq!(d1["upstream_model"], "m-alpha");
    assert_eq!(d1["native_format"], "anthropic_messages");
    assert_eq!(circuit(&body, "d2")["state"], "closed");
    let config = &body["config"];
    assert_eq!(config["failure_threshold"], 5);
    assert_eq!(config["open_cooldown_ms"], 30_000);
    assert_eq!(config["half_open_successes"], 2);
    assert_eq!(config["half_open_permits"], 1);
    assert!(body["sampled_at"]
        .as_str()
        .is_some_and(|ts| ts.ends_with('Z')));

    // 连续 GET：除 sampled_at 外完全一致，不改变任何状态
    let (status, again, _) = get_circuits(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["circuits"], again["circuits"]);

    // 令牌错误 → 401，错误信封与其它管理接口同族
    let (status, body, _) = get_circuits(&gw, Some("not-the-admin-token")).await;
    assert_eq!(status, 401);
    assert_eq!(body["error"]["type"], "authentication_error");
}

#[tokio::test]
async fn failing_line_opens_with_times_and_disabled_line_is_loaded_false_after_reload() {
    let registry = build_registry_db(&[
        RegistrySeed::chat("d1", "m-alpha", 10),
        RegistrySeed::chat("d2", "m-beta", 20),
    ])
    .await;
    let registry_path = registry_env(&registry);
    let admin = random_token();
    let gw = spawn_gateway(
        "http://127.0.0.1:9",
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "60000"),
        ],
    )
    .await;

    let status = post_chat(&gw, "m-alpha").await;
    assert_eq!(status, 502, "连不上上游应是 502");
    let (_, body, _) = get_circuits(&gw, Some(&admin)).await;
    let d1 = circuit(&body, "d1");
    assert_eq!(d1["state"], "open");
    assert_eq!(d1["consecutive_failures"], 1);
    assert_eq!(d1["loaded"], true);
    assert!(
        d1["opened_at"].as_str().is_some_and(|ts| ts.ends_with('Z')),
        "opened_at 应是 RFC 3339 UTC：{d1}"
    );
    assert!(
        d1["open_until"].as_str().is_some(),
        "Open 应给开放到什么时候"
    );
    assert!(
        d1["cooldown_remaining_ms"]
            .as_u64()
            .is_some_and(|ms| ms > 0 && ms <= 60_000),
        "冷却期内应给剩余毫秒：{d1}"
    );
    assert!(d1["last_failure_at"].as_str().is_some());

    // 再读一次：状态与计数、opened_at 不变（只读，不推熔断器前进）
    let (_, again, _) = get_circuits(&gw, Some(&admin)).await;
    let d1b = circuit(&again, "d1");
    assert_eq!(d1b["state"], "open");
    assert_eq!(d1b["consecutive_failures"], 1);
    assert_eq!(d1b["opened_at"], d1["opened_at"]);
    assert_eq!(d1b["last_failure_at"], d1["last_failure_at"]);
    // 无流量的 d2 仍是 closed
    assert_eq!(circuit(&body, "d2")["state"], "closed");

    // 给 d2 制造流量 → 禁用 d2 并重载：旧键留在熔断表里，loaded=false、元数据为空
    assert_eq!(post_chat(&gw, "m-beta").await, 502);
    exec_db(
        &registry.path,
        "UPDATE endpoints SET enabled = 0 WHERE id = 'd2'",
    )
    .await;
    let reload = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {admin}"))
        .send()
        .await
        .expect("reload");
    assert_eq!(reload.status().as_u16(), 200, "重载应成功");

    let (_, after, _) = get_circuits(&gw, Some(&admin)).await;
    let d2 = circuit(&after, "d2");
    assert_eq!(d2["loaded"], false, "不在当前选路表的旧键要标记");
    assert_eq!(d2["state"], "open");
    assert_eq!(d2["model_name"], Value::Null);
    let loaded: Vec<Value> = after["circuits"]
        .as_array()
        .expect("circuits")
        .iter()
        .filter(|item| item["loaded"] == true)
        .map(|item| item["key"].clone())
        .collect();
    assert_eq!(loaded, vec![json!("d1")], "停用的 d2 不再算已加载");
}

#[tokio::test]
async fn admin_token_disabled_is_404_and_single_upstream_mode_reports_default_key() {
    // 没配管理令牌：整个管理面 404 admin_surface_disabled
    let disabled = spawn_gateway(
        "http://127.0.0.1:9",
        &[
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
        ],
    )
    .await;
    let (status, body, _) = get_circuits(&disabled, None).await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "admin_surface_disabled");

    // 单上游兜底：键是 ::single-upstream::，loaded=false，没有路由元数据
    let admin = random_token();
    let single = spawn_gateway(
        "http://127.0.0.1:9",
        &[
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
        ],
    )
    .await;
    let (_, empty, _) = get_circuits(&single, Some(&admin)).await;
    assert_eq!(empty["circuits"], json!([]), "还没有流量时没有熔断器条目");
    assert_eq!(post_chat(&single, "any-model").await, 502);
    let (status, body, _) = get_circuits(&single, Some(&admin)).await;
    assert_eq!(status, 200);
    let item = circuit(&body, "::single-upstream::");
    assert_eq!(item["state"], "open");
    assert_eq!(item["loaded"], false);
    assert_eq!(item["provider"], Value::Null);
    assert_eq!(item["model_name"], Value::Null);
}
