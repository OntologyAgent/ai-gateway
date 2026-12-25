//! 登记选路的故障转移：第一家连不上，就换第二家。
//!
//! 这条用例的重点是**让它能失败**：兜底上游故意指向「坏」的那家。所以
//! 如果登记没生效、或选路没换家，请求只会 502；能拿到 200 只可能来自第二家。
mod common;

use std::net::TcpListener;

use common::{chat_client, mock_upstream, spawn_gateway};
use serde_json::{json, Value};
use wiremock::{matchers::method, Mock, ResponseTemplate};

/// 第二家假上游返回的 Anthropic 消息。
const UPSTREAM_BODY: &str = r#"{"id":"msg_fo","type":"message","role":"assistant","model":"failover-test","content":[{"type":"text","text":"第二家接的"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":4}}"#;

/// 造登记库：一个模型组、两条部署。第一条优先级更高，但地址连不上。
async fn build_registry(db: &std::path::Path, bad_base: &str, good_base: &str) {
    let options = sqlx::sqlite::SqliteConnectOptions::new()
        .filename(db)
        .create_if_missing(true);
    let pool = sqlx::sqlite::SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(options)
        .await
        .expect("打开登记库");

    // 建表直接用仓库里的脚本，schema 漂移会让这条用例一起红——这是有意的。
    let schema: String = include_str!("../registry-schema.sql")
        .lines()
        .filter(|line| !line.trim_start().starts_with("--"))
        .collect::<Vec<_>>()
        .join("\n");
    for stmt in schema.split(';') {
        let stmt = stmt.trim();
        if stmt.is_empty() {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(stmt))
            .execute(&pool)
            .await
            .expect("建表语句");
    }

    // 清掉示例 seed，只留本用例的两条部署。
    for table in ["endpoints", "providers"] {
        sqlx::query(sqlx::AssertSqlSafe(format!("DELETE FROM {table}")))
            .execute(&pool)
            .await
            .expect("清空示例数据");
    }

    for (id, name) in [("bad", "坏上游"), ("good", "好上游")] {
        sqlx::query(
            "INSERT INTO providers (id, name, credential_ref, enabled) VALUES (?, ?, 'DEEPSEEK_API_KEY', 1)",
        )
        .bind(id)
        .bind(name)
        .execute(&pool)
        .await
        .expect("插入接入方");
    }
    for (id, provider, base, priority) in [
        ("d-bad", "bad", bad_base, 10),
        ("d-good", "good", good_base, 5),
    ] {
        sqlx::query(
            "INSERT INTO endpoints (id, provider_id, model_name, upstream_model, base_url, model_kind, priority, enabled) \
             VALUES (?, ?, 'failover-test', 'failover-test', ?, 'chat', ?, 1)",
        )
        .bind(id)
        .bind(provider)
        .bind(base)
        .bind(priority)
        .execute(&pool)
        .await
        .expect("插入部署");
    }
    pool.close().await;
}

/// 找一个当前没人监听的本地端口（绑上拿到号再释放，连接时就会立刻被拒）。
fn closed_port() -> u16 {
    let listener = TcpListener::bind("127.0.0.1:0").expect("占一个临时端口");
    let port = listener.local_addr().expect("取端口号").port();
    drop(listener);
    port
}

#[tokio::test]
async fn failover_to_second_endpoint_when_first_is_unreachable() {
    let (upstream, good_base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(UPSTREAM_BODY, "application/json"))
        .mount(&upstream)
        .await;

    let bad_base = format!("http://127.0.0.1:{}", closed_port());
    let dir = std::env::temp_dir().join(format!(
        "ai-gateway-registry-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    let db = dir.join("registry.db");
    build_registry(&db, &bad_base, &good_base).await;

    // 兜底上游故意指向坏的那家：登记若没生效，这个请求只会 502。
    let gw = spawn_gateway(
        &bad_base,
        &[(
            "GATEWAY_REGISTRY_SQLITE_PATH",
            db.to_str().expect("临时路径是 UTF-8"),
        )],
    )
    .await;

    let body =
        r#"{"model":"failover-test","max_tokens":8,"messages":[{"role":"user","content":"hi"}]}"#;
    let response = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .expect("发请求");

    assert_eq!(
        response.status(),
        200,
        "第一家连不上时应当换到第二家；502 说明没有换家"
    );
    let value: Value = response.json().await.expect("响应是 JSON");
    assert_eq!(value["content"][0]["text"], json!("第二家接的"));
    assert_eq!(
        upstream
            .received_requests()
            .await
            .expect("取请求记录")
            .len(),
        1,
        "第二家应当恰好收到一次"
    );
}
