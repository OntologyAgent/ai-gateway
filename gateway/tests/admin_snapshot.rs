//! M0.2 后端地基：`GET /admin/snapshot` 暴露已加载快照的行数、哈希与加载时间。
//!
//! 契约要点（对应 design/ai-gateway-管理面功能规划-全量.md 的 M0.2）：
//! - 未配置管理令牌 → 404 `admin_surface_disabled`（不给匿名探测任何信息）；
//! - 令牌错误 → 401，Anthropic 错误信封，message 为 invalid admin token，不回显令牌；
//! - 令牌正确 → 200 `{registry_loaded, endpoint_count, content_hash, loaded_at}`；
//! - 同一个库起两个进程，哈希必须一致（管理面跨进程比对的前提）；
//! - 改参与选路的行（优先级）→ 哈希变；只加停用行 → 哈希与条数都不变（防误报）；
//! - 未配置登记库（单上游模式）→ 404 `registry_not_configured`；
//! - M0.3 闭环：改库后 `in_sync` 变 false，`POST /admin/reload` 成功后回到 true；
//!   reload 失败（表结构坏）→ 500 + 原因，旧快照原样保留（loaded 侧不变）；
//! - M0.3 边界：重载只换登记快照，不碰虚拟密钥——密钥每请求查库，
//!   新密钥写进库即生效、旧密钥不受重载影响。
mod common;

use common::{
    build_key_db, build_registry_db, chat_client, mock_upstream, random_token, spawn_gateway,
    RegistrySeed, TempDb, TestGateway, CHAT_KEY,
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use wiremock::matchers::method;
use wiremock::{Mock, ResponseTemplate};

async fn get_snapshot(gw: &TestGateway, token: Option<&str>) -> (u16, Value) {
    let mut req = chat_client().get(format!("{}/admin/snapshot", gw.base));
    if let Some(t) = token {
        req = req.header("authorization", format!("Bearer {t}"));
    }
    let resp = req.send().await.expect("send snapshot request");
    let status = resp.status().as_u16();
    let body: Value = resp.json().await.expect("snapshot body is json");
    (status, body)
}

fn seed_two() -> Vec<RegistrySeed> {
    vec![
        RegistrySeed::chat("d1", "deepseek-flash", 20),
        RegistrySeed::chat("d2", "deepseek-v4-pro", 10),
    ]
}

/// 起一个带登记库与管理令牌的网关，返回快照哈希与条数。
async fn snapshot_of(base: &str, db: &TempDb, admin: &str) -> (String, i64) {
    let path = db.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin),
        ],
    )
    .await;
    let (_, body) = get_snapshot(&gw, Some(admin)).await;
    (
        body["content_hash"].as_str().expect("hash").to_string(),
        body["endpoint_count"].as_i64().expect("count"),
    )
}

#[tokio::test]
async fn admin_surface_disabled_without_token() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let path = db.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(&base, &[("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str())]).await;
    let (status, body) = get_snapshot(&gw, None).await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "admin_surface_disabled");
}

#[tokio::test]
async fn wrong_admin_token_is_401_envelope() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let wrong = random_token();
    let (status, body) = get_snapshot(&gw, Some(&wrong)).await;
    assert_eq!(status, 401);
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "authentication_error");
    assert_eq!(body["error"]["message"], "invalid admin token");
    let raw = body.to_string();
    assert!(
        !raw.contains(&admin),
        "401 body must not echo the admin token"
    );
}

#[tokio::test]
async fn correct_token_returns_snapshot_meta() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let (status, body) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["registry_loaded"], true);
    assert_eq!(body["endpoint_count"], 2);
    let hash = body["content_hash"].as_str().expect("content_hash string");
    assert_eq!(hash.len(), 64);
    assert!(
        hash.chars()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()),
        "哈希必须是小写十六进制: {hash}"
    );
    let loaded_at = body["loaded_at"].as_str().expect("loaded_at string");
    assert_eq!(loaded_at.len(), 20);
    assert!(loaded_at.ends_with('Z'), "{loaded_at}");
}

/// 同一个库起两个网关进程：哈希必须一致——管理面跨进程比对的前提。
#[tokio::test]
async fn hash_is_deterministic_across_restarts() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let env = [
        ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
        ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
    ];
    let gw1 = spawn_gateway(&base, &env).await;
    let (_, b1) = get_snapshot(&gw1, Some(&admin)).await;
    let gw2 = spawn_gateway(&base, &env).await;
    let (_, b2) = get_snapshot(&gw2, Some(&admin)).await;
    assert_eq!(b1["content_hash"], b2["content_hash"]);
}

/// 改参与选路的行（优先级）→ 哈希必须变；只加一条停用行 → 哈希与条数都不变。
#[tokio::test]
async fn hash_tracks_participating_rows_and_ignores_disabled() {
    let (_up, base) = mock_upstream().await;
    let admin = random_token();
    let db1 = build_registry_db(&seed_two()).await;

    let mut bumped = RegistrySeed::chat("d1", "deepseek-flash", 20);
    bumped.priority = 5;
    let db2 = build_registry_db(&[bumped, RegistrySeed::chat("d2", "deepseek-v4-pro", 10)]).await;

    let mut disabled = RegistrySeed::chat("d3", "deepseek-flash", 1);
    disabled.enabled = false;
    let mut with_disabled = seed_two();
    with_disabled.push(disabled);
    let db3 = build_registry_db(&with_disabled).await;

    let (h1, c1) = snapshot_of(&base, &db1, &admin).await;
    let (h2, c2) = snapshot_of(&base, &db2, &admin).await;
    let (h3, c3) = snapshot_of(&base, &db3, &admin).await;
    assert_ne!(h1, h2, "优先级变化必须改变哈希");
    assert_eq!(h1, h3, "停用行不得影响哈希");
    assert_eq!(c1, c2);
    assert_eq!(c1, c3);
}

#[tokio::test]
async fn single_upstream_mode_reports_registry_not_configured() {
    let (_up, base) = mock_upstream().await;
    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, body) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "registry_not_configured");
}

// ─── M0.3：重载与待重载闭环 ─────────────────────────────────────────────────

/// 直接改夹具库。网关加载完就关连接，测试可安全写回。
async fn exec_db(path: &std::path::Path, sql: &str) {
    use sqlx::sqlite::SqliteConnectOptions;
    let pool = sqlx::SqlitePool::connect_with(
        SqliteConnectOptions::new()
            .filename(path)
            .create_if_missing(false),
    )
    .await
    .expect("open fixture db for write");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .expect("execute fixture sql");
    pool.close().await;
}

async fn post_reload(gw: &TestGateway, token: &str) -> (u16, Value) {
    let resp = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("send reload request");
    let status = resp.status().as_u16();
    let body: Value = resp.json().await.expect("reload body is json");
    (status, body)
}

/// 新起网关：两侧哈希逐字节一致（加载与探测共用同一套读取与序列化的闭环证明）。
#[tokio::test]
async fn fresh_start_is_in_sync_and_hashes_match() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let (status, body) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["in_sync"], true);
    assert_eq!(body["content_hash"], body["db_content_hash"]);
    assert_eq!(body["db_endpoint_count"], 2);
    assert!(body["db_error"].is_null());
    assert!(body["db_error_text"].is_null());
}

/// 改库（新增启用行）→ in_sync 变 false 且 db 侧条数更新 → reload 成功 → in_sync 回 true。
#[tokio::test]
async fn db_change_flags_pending_and_reload_syncs() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    exec_db(
        &db.path,
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('d3', 'p1', 'deepseek-flash', 'anthropic_messages', 'deepseek-flash', 'http://127.0.0.1:9', 'chat', 1, 1)",
    )
    .await;

    let (_, before) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(before["in_sync"], false);
    assert_eq!(before["db_endpoint_count"], 3);

    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200);
    assert_eq!(reloaded["reloaded"], true);
    assert_eq!(reloaded["endpoint_count"], 3);
    assert!(reloaded["content_hash"].as_str().expect("hash").len() == 64);

    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["in_sync"], true);
    assert_eq!(after["endpoint_count"], 3);
    assert_eq!(after["content_hash"], after["db_content_hash"]);
}

/// reload 失败（表结构坏）→ 500 + 原因（不含令牌），旧快照原样保留，db_error 如实上报。
#[tokio::test]
async fn reload_failure_keeps_old_snapshot_and_reports_reason() {
    let (up, base) = mock_upstream().await;
    // 假上游对任何 POST 都回一份合法的 Anthropic 响应，用来证明「旧快照真的还能跑」
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "deepseek-v4-pro",
            "content": [{"type": "text", "text": "still-serving"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1}
        })))
        .mount(&up)
        .await;
    // 种子默认指向死端口 (127.0.0.1:9)；这里改成假上游，才谈得上「旧快照还能服务」
    let upstream_base: &'static str = Box::leak(base.clone().into_boxed_str());
    let seeds: Vec<RegistrySeed> = seed_two()
        .into_iter()
        .map(|mut seed| {
            seed.base = upstream_base;
            seed
        })
        .collect();
    let db = build_registry_db(&seeds).await;
    let path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    exec_db(&db.path, "DROP TABLE endpoints").await;

    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 500);
    assert_eq!(body["error"], "registry_reload_failed");
    let reason = body["reason"].as_str().expect("reason string");
    assert!(
        reason.contains("GATEWAY_REGISTRY_SQLITE_PATH"),
        "原因必须指向配置变量名: {reason}"
    );
    assert!(!reason.contains(&admin), "失败原因不得回显令牌: {reason}");
    let reason_text = body["reason_text"]
        .as_str()
        .expect("失败体必须带中文 reason_text");
    assert!(reason_text.contains("endpoints"), "{reason_text}");
    assert!(
        !reason_text.contains("GATEWAY_REGISTRY_SQLITE_PATH"),
        "中文原因不含环境变量名: {reason_text}"
    );
    // 旧快照保留：kept_* 与 loaded 侧一致（仍是起网关时那两行）。
    assert_eq!(body["kept_endpoint_count"], 2);
    let (_, snap) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(snap["endpoint_count"], 2);
    assert_eq!(snap["in_sync"], false);
    assert!(snap["db_error"].is_string(), "表坏了必须如实上报: {}", snap);
    assert!(
        snap["db_error"]
            .as_str()
            .expect("db_error string")
            .contains("GATEWAY_REGISTRY_SQLITE_PATH"),
        "原英文字段保留: {}",
        snap["db_error"]
    );
    let db_error_text = snap["db_error_text"]
        .as_str()
        .expect("库探测失败必须带中文 db_error_text");
    assert!(db_error_text.contains("endpoints"), "{db_error_text}");
    assert!(
        !db_error_text.contains("GATEWAY_REGISTRY_SQLITE_PATH"),
        "中文原因不含环境变量名: {db_error_text}"
    );
    assert!(snap["db_content_hash"].is_null());

    // 报错说「网关还在用旧快照」，那就要证明旧快照真的还能服务。
    let resp = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("x-api-key", &gw.gateway_token)
        .header("content-type", "application/json")
        .body(
            serde_json::json!({
                "model": "deepseek-v4-pro",
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}]
            })
            .to_string(),
        )
        .send()
        .await
        .expect("send messages request");
    let status = resp.status().as_u16();
    let served = resp.text().await.unwrap_or_default();
    assert_eq!(status, 200, "重载失败后旧快照必须还能服务: {served}");
    assert!(
        served.contains("still-serving"),
        "应当真的拿到上游响应: {served}"
    );
}

/// reload 同样受管理守卫保护：缺令牌 / 错令牌 → 401；管理面未开启 → 404。
#[tokio::test]
async fn reload_requires_admin_token() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    // 管理面开着：凭据必须出示，缺令牌 → 401。
    let resp = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .send()
        .await
        .expect("send reload without token");
    assert_eq!(resp.status().as_u16(), 401);
    let body: Value = resp.json().await.expect("json");
    assert_eq!(body["error"]["message"], "invalid admin token");

    // 错误令牌 → 401。
    let wrong = random_token();
    let (status, body) = post_reload(&gw, &wrong).await;
    assert_eq!(status, 401);
    assert_eq!(body["error"]["message"], "invalid admin token");

    // 管理面未开启的网关（未配置令牌）→ 404 admin_surface_disabled。
    let gw_off = spawn_gateway(&base, &[("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str())]).await;
    let resp = chat_client()
        .post(format!("{}/admin/reload", gw_off.base))
        .header("authorization", format!("Bearer {}", random_token()))
        .send()
        .await
        .expect("send reload to disabled surface");
    assert_eq!(resp.status().as_u16(), 404);
    let body: Value = resp.json().await.expect("json");
    assert_eq!(body["error"], "admin_surface_disabled");
}

/// 只加停用行：两侧哈希不受影响，in_sync 保持 true（防误报）。
#[tokio::test]
async fn disabled_row_change_does_not_flag_pending() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    exec_db(
        &db.path,
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('d4', 'p1', 'deepseek-flash', 'anthropic_messages', 'deepseek-flash', 'http://127.0.0.1:9', 'chat', 1, 0)",
    )
    .await;

    let (_, body) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(body["in_sync"], true);
    assert_eq!(body["db_endpoint_count"], 2);

    // 再修改这条停用行的其他字段，仍不得影响两侧哈希与条数。
    exec_db(
        &db.path,
        "UPDATE endpoints SET priority = 99, base_url = 'https://example.net/v1' WHERE id = 'd4'",
    )
    .await;
    let (_, modified) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(modified["in_sync"], true);
    assert_eq!(modified["db_endpoint_count"], 2);
}

/// AC-4：重载成功后已加载时间更新为刚才重载的时刻（秒级，先等跨到下一秒）。
#[tokio::test]
async fn reload_refreshes_loaded_at() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let (_, before) = get_snapshot(&gw, Some(&admin)).await;
    let loaded_at = before["loaded_at"].as_str().expect("loaded_at").to_string();
    tokio::time::sleep(std::time::Duration::from_millis(1100)).await;

    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    let new_loaded_at = reloaded["loaded_at"]
        .as_str()
        .expect("reload loaded_at string");
    assert_ne!(new_loaded_at, loaded_at, "重载后加载时间必须更新");

    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["loaded_at"], reloaded["loaded_at"]);
    assert_eq!(after["in_sync"], true);
}

/// AC-5 / AC-8：库读得出来但内容不合法（启用接入点地址非 https）→ 重载失败，失败体带中文原因
/// 与接入点编号；旧快照原样保留，已有虚拟密钥照常可用，新签密钥不用重载就能用。
#[tokio::test]
async fn reload_rejects_invalid_row_keeps_old_snapshot_and_virtual_keys_keep_working() {
    let (up, base) = mock_upstream().await;
    mount_reply(&up, "still-serving").await;
    let live: &'static str = Box::leak(base.clone().into_boxed_str());
    let seeds: Vec<RegistrySeed> = seed_two()
        .into_iter()
        .map(|mut seed| {
            seed.base = live;
            seed
        })
        .collect();
    let registry = build_registry_db(&seeds).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    async fn assert_served(gw: &TestGateway, key: &str, why: &str) {
        let resp = chat_client()
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", format!("Bearer {key}"))
            .header("content-type", "application/json")
            .body(
                serde_json::json!({
                    "model": "deepseek-flash",
                    "max_tokens": 8,
                    "messages": [{"role": "user", "content": "hi"}]
                })
                .to_string(),
            )
            .send()
            .await
            .expect("send messages request");
        let status = resp.status().as_u16();
        let body = resp.text().await.unwrap_or_default();
        assert_eq!(status, 200, "{why}: {body}");
        assert!(body.contains("still-serving"), "{why}: {body}");
    }

    let (_, before) = get_snapshot(&gw, Some(&admin)).await;
    let loaded_hash = before["content_hash"].as_str().expect("hash").to_string();
    let loaded_at = before["loaded_at"].clone();
    assert_eq!(before["in_sync"], true);
    assert_served(&gw, CHAT_KEY, "重载前已有密钥可用").await;

    // 库读得出来、但内容不合法：启用接入点 d1 的地址改成非 https 的外网地址。
    exec_db(
        &registry.path,
        "UPDATE endpoints SET base_url = 'http://example.com/v1' WHERE id = 'd1'",
    )
    .await;

    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 500, "{body}");
    assert_eq!(body["error"], "registry_reload_failed");
    let reason_text = body["reason_text"].as_str().expect("reason_text string");
    assert!(
        reason_text.contains("接入点 d1"),
        "中文原因要带接入点编号: {reason_text}"
    );
    assert!(
        reason_text.contains("https"),
        "中文原因要说明 https 要求: {reason_text}"
    );
    assert!(
        !reason_text.contains("GATEWAY_REGISTRY_SQLITE_PATH"),
        "中文原因不含环境变量名: {reason_text}"
    );
    let reason = body["reason"].as_str().expect("reason string");
    assert!(
        reason.contains("GATEWAY_REGISTRY_SQLITE_PATH"),
        "英文原字段保留: {reason}"
    );
    assert!(!reason.contains(&admin));
    assert_eq!(body["kept_endpoint_count"], 2);
    assert_eq!(
        body["kept_content_hash"].as_str(),
        Some(loaded_hash.as_str())
    );

    // 旧快照原样保留
    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["endpoint_count"], 2);
    assert_eq!(after["content_hash"].as_str(), Some(loaded_hash.as_str()));
    assert_eq!(after["loaded_at"], loaded_at);
    assert_eq!(after["in_sync"], false);
    assert!(after["db_error"].is_null());
    assert!(after["db_error_text"].is_null());

    // AC-8：失败后已有密钥照常可用；新签密钥不用重载就能用。
    assert_served(&gw, CHAT_KEY, "重载失败后旧密钥仍可用").await;
    let late_key = "late-failure-key-0123456789ab";
    let hash = Sha256::digest(late_key.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    exec_db(
        &keys.path,
        &format!(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES ('k3', 't1', '{hash}', 1, 'u1', 'o1')"
        ),
    )
    .await;
    assert_served(&gw, late_key, "新密钥不用重载就能用").await;
}

/// 两台假上游回同一形状、不同正文的 Anthropic 响应，用来分辨请求到底打到了哪一台。
async fn mount_reply(server: &wiremock::MockServer, text: &str) {
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "m",
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1}
        })))
        .mount(server)
        .await;
}

/// M0.3：重载只换登记快照，不碰虚拟密钥——密钥是每请求查库的。
///
/// 模型组没登记时会走单上游兜底，所以不能用状态码判断「新模型进没进快照」：
/// 登记里的接入点与兜底各指一台假上游，看响应来自哪一台。
/// 同一次重载里三件事同时成立：登记生效（新模型从兜底改走登记）、
/// 旧密钥照常可用、直接写进库里的新密钥不用重载就能用。
#[tokio::test]
async fn reload_swaps_registry_but_leaves_virtual_keys_untouched() {
    let (registry_up, registry_base) = mock_upstream().await;
    mount_reply(&registry_up, "from-registry").await;
    let (fallback_up, fallback_base) = mock_upstream().await;
    mount_reply(&fallback_up, "from-fallback").await;

    // 种子默认指向死端口，这里指到假上游，才能证明「登记里的接入点真的在服务」
    let live: &'static str = Box::leak(registry_base.clone().into_boxed_str());
    let seeds: Vec<RegistrySeed> = seed_two()
        .into_iter()
        .map(|mut seed| {
            seed.base = live;
            seed
        })
        .collect();
    let registry = build_registry_db(&seeds).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &fallback_base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    /// 断言：状态 200，且响应正文带着某台假上游的标记（网关原样透传上游正文）。
    async fn assert_from(gw: &TestGateway, key: &str, model: &str, origin: &str, why: &str) {
        let resp = chat_client()
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", format!("Bearer {key}"))
            .header("content-type", "application/json")
            .body(
                serde_json::json!({
                    "model": model,
                    "max_tokens": 8,
                    "messages": [{"role": "user", "content": "hi"}]
                })
                .to_string(),
            )
            .send()
            .await
            .expect("send messages request");
        let status = resp.status().as_u16();
        let body = resp.text().await.unwrap_or_default();
        assert_eq!(status, 200, "{why}: {body}");
        assert!(
            body.contains(origin),
            "{why}：期望来自 {origin}，实际 {body}"
        );
    }

    // 重载前：虚拟密钥可用；快照里没有的模型只能走兜底。
    assert_from(
        &gw,
        CHAT_KEY,
        "deepseek-flash",
        "from-registry",
        "重载前已有密钥可用",
    )
    .await;
    assert_from(
        &gw,
        CHAT_KEY,
        "late-model",
        "from-fallback",
        "重载前新模型不在快照里，只能走兜底",
    )
    .await;

    // 不经管理面，直接写库：登记加一个模型（指向登记那台假上游），密钥库加一把密钥。
    exec_db(
        &registry.path,
        &format!(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('d9', 'p1', 'late-model', 'anthropic_messages', 'late-model', '{registry_base}', 'chat', 5, 1)"
        ),
    )
    .await;
    let late_key = "late-key-0123456789abcdef";
    let hash = Sha256::digest(late_key.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    exec_db(
        &keys.path,
        &format!(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES ('k2', 't1', '{hash}', 1, 'u1', 'o1')"
        ),
    )
    .await;

    // 新密钥不用重载：此刻还没重载，它已经能用。
    assert_from(
        &gw,
        late_key,
        "deepseek-flash",
        "from-registry",
        "密钥即时生效，不依赖重载",
    )
    .await;
    // 而新模型此刻仍走兜底——登记改动必须等重载。
    assert_from(
        &gw,
        CHAT_KEY,
        "late-model",
        "from-fallback",
        "登记改动要等重载才生效",
    )
    .await;

    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{body}");

    // 同一次重载之后：登记生效，旧密钥与新密钥都不受影响。
    assert_from(
        &gw,
        CHAT_KEY,
        "late-model",
        "from-registry",
        "重载后新模型改走登记里的接入点",
    )
    .await;
    assert_from(
        &gw,
        CHAT_KEY,
        "deepseek-flash",
        "from-registry",
        "旧密钥不受重载影响",
    )
    .await;
    assert_from(
        &gw,
        late_key,
        "late-model",
        "from-registry",
        "重载前写入的密钥仍可用",
    )
    .await;
}

// ─── #188 清空启用接入点后的重载保护 ─────────────────────────────────────────

async fn live_seeds(base: &str) -> Vec<RegistrySeed> {
    let live: &'static str = Box::leak(base.to_string().into_boxed_str());
    seed_two()
        .into_iter()
        .map(|mut seed| {
            seed.base = live;
            seed
        })
        .collect()
}

async fn spawn_registry_gateway(upstream_base: &str, db: &TempDb, admin: &str) -> TestGateway {
    let path = db.path.to_string_lossy().into_owned();
    spawn_gateway(
        upstream_base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin),
        ],
    )
    .await
}

async fn post_reload_with_body(gw: &TestGateway, token: &str, body: &str) -> (u16, Value) {
    let resp = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .header("content-type", "application/json")
        .body(body.to_string())
        .send()
        .await
        .expect("send reload request with body");
    let status = resp.status().as_u16();
    let body: Value = resp.json().await.expect("reload body is json");
    (status, body)
}

async fn get_admin_json(gw: &TestGateway, token: &str, path: &str) -> (u16, Value) {
    let resp = chat_client()
        .get(format!("{}{path}", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("send admin get");
    let status = resp.status().as_u16();
    let body: Value = resp.json().await.expect("admin body is json");
    (status, body)
}

async fn mount_delayed_reply(server: &wiremock::MockServer, text: &str, delay_ms: u64) {
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_delay(std::time::Duration::from_millis(delay_ms))
                .set_body_json(serde_json::json!({
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "m",
                    "content": [{"type": "text", "text": text}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1}
                })),
        )
        .mount(server)
        .await;
}

async fn ask_registry_model(gw: &TestGateway, model: &str) -> (u16, String) {
    let resp = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("x-api-key", &gw.gateway_token)
        .header("content-type", "application/json")
        .body(
            serde_json::json!({
                "model": model,
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}]
            })
            .to_string(),
        )
        .send()
        .await
        .expect("send messages request");
    let status = resp.status().as_u16();
    (status, resp.text().await.unwrap_or_default())
}

/// AC-1 / AC-2：删除全部启用接入点后不带确认重载 → 409，旧快照与旧线路原样保留。
#[tokio::test]
async fn reload_after_deleting_all_endpoints_requires_confirmation_and_keeps_old_snapshot() {
    let (up, base) = mock_upstream().await;
    mount_reply(&up, "still-serving").await;
    let seeds = live_seeds(&base).await;
    let db = build_registry_db(&seeds).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&base, &db, &admin).await;
    let (_, before) = get_snapshot(&gw, Some(&admin)).await;
    let old_hash = before["content_hash"].as_str().expect("hash").to_string();
    let old_loaded_at = before["loaded_at"].clone();
    assert_eq!(before["endpoint_count"], 2);
    assert_eq!(before["in_sync"], true);

    exec_db(&db.path, "DELETE FROM endpoints").await;
    // 等到跨秒，若 409 分支误换快照，loaded_at 会变。
    tokio::time::sleep(std::time::Duration::from_millis(1100)).await;

    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 409, "{body}");
    assert_eq!(body["error"], "empty_endpoints_confirmation_required");
    assert_eq!(body["reason"], "endpoints_would_be_empty");
    let reason_text = body["reason_text"].as_str().expect("reason_text string");
    assert!(reason_text.contains("从 2 个变成 0 个"), "{reason_text}");
    assert!(
        reason_text.contains("所有模型请求会退到单上游兜底"),
        "{reason_text}"
    );
    assert!(
        reason_text.contains("confirm_empty_endpoints=true"),
        "{reason_text}"
    );
    assert!(reason_text.contains("网关仍在用旧快照"), "{reason_text}");
    assert!(
        !reason_text.contains(&admin),
        "失败原因不得回显令牌: {reason_text}"
    );
    assert_eq!(body["kept_endpoint_count"], 2);
    assert_eq!(body["kept_content_hash"].as_str(), Some(old_hash.as_str()));
    assert_eq!(body["next_endpoint_count"], 0);

    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["endpoint_count"], 2, "409 后已加载条数不变");
    assert_eq!(after["content_hash"].as_str(), Some(old_hash.as_str()));
    assert_eq!(after["loaded_at"], old_loaded_at, "409 后加载时间不变");
    assert_eq!(after["db_endpoint_count"], 0);
    assert_eq!(after["in_sync"], false);

    // AC-2：旧快照仍按原接入点处理请求。
    let (status, served) = ask_registry_model(&gw, "deepseek-flash").await;
    assert_eq!(status, 200, "{served}");
    assert!(served.contains("still-serving"), "{served}");
}

/// AC-1 / AC-2：停用全部启用接入点后不带确认重载同样被 409 拦下，快照不变。
#[tokio::test]
async fn reload_after_disabling_all_endpoints_requires_confirmation() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&base, &db, &admin).await;
    let (_, before) = get_snapshot(&gw, Some(&admin)).await;
    let old_hash = before["content_hash"].as_str().expect("hash").to_string();
    let old_loaded_at = before["loaded_at"].clone();

    exec_db(&db.path, "UPDATE endpoints SET enabled = 0").await;
    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 409, "{body}");
    assert_eq!(body["error"], "empty_endpoints_confirmation_required");
    assert_eq!(body["kept_endpoint_count"], 2);
    assert_eq!(body["next_endpoint_count"], 0);

    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["endpoint_count"], 2);
    assert_eq!(after["content_hash"].as_str(), Some(old_hash.as_str()));
    assert_eq!(after["loaded_at"], old_loaded_at);
    assert_eq!(after["db_endpoint_count"], 0);
    assert_eq!(after["in_sync"], false);
}

/// AC-1：带 confirm_empty_endpoints=true 后加载 0 个启用接入点，如实报告已清空，请求走单上游兜底。
#[tokio::test]
async fn reload_with_confirm_empty_endpoints_loads_zero_and_reports_cleared() {
    let (registry_up, registry_base) = mock_upstream().await;
    mount_reply(&registry_up, "from-registry").await;
    let (fallback_up, fallback_base) = mock_upstream().await;
    mount_reply(&fallback_up, "from-fallback").await;

    let seeds = live_seeds(&registry_base).await;
    let db = build_registry_db(&seeds).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&fallback_base, &db, &admin).await;
    let (status, served) = ask_registry_model(&gw, "deepseek-flash").await;
    assert_eq!(status, 200, "{served}");
    assert!(served.contains("from-registry"), "{served}");

    exec_db(&db.path, "DELETE FROM endpoints").await;
    let (status, body) =
        post_reload_with_body(&gw, &admin, r#"{"confirm_empty_endpoints":true}"#).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["reloaded"], true);
    assert_eq!(body["endpoint_count"], 0);
    assert_eq!(body["endpoints_cleared"], true);
    assert_eq!(body["content_hash"].as_str().map(str::len), Some(64));
    assert!(body["loaded_at"].is_string(), "{body}");

    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["endpoint_count"], 0);
    assert_eq!(after["db_endpoint_count"], 0);
    assert_eq!(after["in_sync"], true);
    assert_eq!(after["content_hash"], after["db_content_hash"]);
    assert_eq!(after["loaded_at"], body["loaded_at"]);

    // 确认清空后所有模型请求退到单上游兜底。
    let (status, served) = ask_registry_model(&gw, "deepseek-flash").await;
    assert_eq!(status, 200, "{served}");
    assert!(served.contains("from-fallback"), "{served}");
}

/// AC-1：空请求体按 false；显式 false 同样被 409 拦下，快照不变。
#[tokio::test]
async fn reload_confirm_flag_false_and_empty_object_still_require_confirmation() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&base, &db, &admin).await;
    let (_, before) = get_snapshot(&gw, Some(&admin)).await;
    let old_hash = before["content_hash"].as_str().expect("hash").to_string();

    exec_db(&db.path, "DELETE FROM endpoints").await;
    for body in ["{}", r#"{"confirm_empty_endpoints":false}"#] {
        let (status, response) = post_reload_with_body(&gw, &admin, body).await;
        assert_eq!(status, 409, "body={body}: {response}");
        assert_eq!(response["error"], "empty_endpoints_confirmation_required");
    }
    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["endpoint_count"], 2);
    assert_eq!(after["content_hash"].as_str(), Some(old_hash.as_str()));
}

/// 网关接口约定：请求体不是 JSON 对象或字段不是布尔值 → 422 invalid_request，不加载也不换快照。
#[tokio::test]
async fn reload_invalid_confirm_body_returns_422_without_loading_or_swapping() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&base, &db, &admin).await;
    let (_, before) = get_snapshot(&gw, Some(&admin)).await;
    let old_hash = before["content_hash"].as_str().expect("hash").to_string();
    let old_loaded_at = before["loaded_at"].clone();

    exec_db(
        &db.path,
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('d3', 'p1', 'deepseek-flash', 'anthropic_messages', 'deepseek-flash', 'http://127.0.0.1:9', 'chat', 1, 1)",
    )
    .await;
    for bad in [
        "not json",
        "[]",
        "null",
        "true",
        r#"{"confirm_empty_endpoints":"true"}"#,
        r#"{"confirm_empty_endpoints":1}"#,
        r#"{"confirm_empty_endpoints":null}"#,
    ] {
        let (status, body) = post_reload_with_body(&gw, &admin, bad).await;
        assert_eq!(status, 422, "body={bad}: {body}");
        assert_eq!(body["error"], "invalid_request", "body={bad}: {body}");
    }
    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["endpoint_count"], 2, "422 不得加载新快照");
    assert_eq!(after["content_hash"].as_str(), Some(old_hash.as_str()));
    assert_eq!(after["loaded_at"], old_loaded_at);
    assert_eq!(after["db_endpoint_count"], 3);
    assert_eq!(after["in_sync"], false);

    // 不改变基数的正常重载不受影响；清空场景下同样先返回 422 而不是 409。
    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["endpoint_count"], 3);
    exec_db(&db.path, "DELETE FROM endpoints").await;
    let (status, body) = post_reload_with_body(&gw, &admin, "not json").await;
    assert_eq!(status, 422, "{body}");
    assert_eq!(body["error"], "invalid_request");
    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["endpoint_count"], 3);
}

/// 边界：库中只剩非对话模型（model_kind != 'chat'）时计数为 0，同样要求确认。
#[tokio::test]
async fn reload_when_only_non_chat_endpoints_remain_requires_confirmation() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&base, &db, &admin).await;

    exec_db(&db.path, "UPDATE endpoints SET model_kind = 'embedding'").await;
    let (_, snap) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(snap["db_endpoint_count"], 0);

    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 409, "{body}");
    assert_eq!(body["kept_endpoint_count"], 2);
    assert_eq!(body["next_endpoint_count"], 0);

    let (status, body) =
        post_reload_with_body(&gw, &admin, r#"{"confirm_empty_endpoints":true}"#).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["endpoint_count"], 0);
    assert_eq!(body["endpoints_cleared"], true);
    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["endpoint_count"], 0);
    assert_eq!(after["in_sync"], true);
}

/// 边界：接入方被停用（providers.enabled = 0）导致启用计数为 0，同样要求确认。
#[tokio::test]
async fn reload_when_provider_disabled_to_zero_requires_confirmation() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&base, &db, &admin).await;

    exec_db(&db.path, "UPDATE providers SET enabled = 0 WHERE id = 'p1'").await;
    let (_, snap) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(snap["db_endpoint_count"], 0);

    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 409, "{body}");
    assert_eq!(body["kept_endpoint_count"], 2);
    assert_eq!(body["next_endpoint_count"], 0);

    let (status, body) =
        post_reload_with_body(&gw, &admin, r#"{"confirm_empty_endpoints":true}"#).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["endpoint_count"], 0);
    assert_eq!(body["endpoints_cleared"], true);
}

/// AC-3：保留至少一个启用接入点时照常重载，不弹确认、不标记 endpoints_cleared。
#[tokio::test]
async fn reload_keeping_one_enabled_endpoint_succeeds_without_confirmation() {
    let (up, base) = mock_upstream().await;
    mount_reply(&up, "still-serving").await;
    let seeds = live_seeds(&base).await;
    let db = build_registry_db(&seeds).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&base, &db, &admin).await;

    exec_db(&db.path, "DELETE FROM endpoints WHERE id = 'd2'").await;
    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["reloaded"], true);
    assert_eq!(body["endpoint_count"], 1);
    assert_eq!(body["endpoints_cleared"], false);

    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["endpoint_count"], 1);
    assert_eq!(after["db_endpoint_count"], 1);
    assert_eq!(after["in_sync"], true);

    let (status, served) = ask_registry_model(&gw, "deepseek-flash").await;
    assert_eq!(status, 200, "{served}");
    assert!(served.contains("still-serving"), "{served}");
}

/// AC-3 回归：已加载就是 0 时重载不要求确认，endpoints_cleared 保持 false。
#[tokio::test]
async fn reload_when_loaded_endpoints_already_zero_succeeds_without_confirmation() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&[]).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&base, &db, &admin).await;
    let (_, before) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(before["endpoint_count"], 0);
    assert_eq!(before["in_sync"], true);

    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["reloaded"], true);
    assert_eq!(body["endpoint_count"], 0);
    assert_eq!(body["endpoints_cleared"], false);

    let (status, body) =
        post_reload_with_body(&gw, &admin, r#"{"confirm_empty_endpoints":true}"#).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["endpoint_count"], 0);
    assert_eq!(body["endpoints_cleared"], false);
    let (_, after) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(after["endpoint_count"], 0);
    assert_eq!(after["in_sync"], true);
}

/// AC-3 回归：启动加载路径不要求确认，加载 0 个启用接入点照常启动。
#[tokio::test]
async fn startup_with_zero_enabled_endpoints_loads_empty_snapshot_without_confirmation() {
    let (_up, base) = mock_upstream().await;
    let mut disabled = RegistrySeed::chat("d1", "deepseek-flash", 10);
    disabled.enabled = false;
    let db = build_registry_db(&[disabled]).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&base, &db, &admin).await;
    let (status, body) = get_snapshot(&gw, Some(&admin)).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["endpoint_count"], 0);
    assert_eq!(body["db_endpoint_count"], 0);
    assert_eq!(body["in_sync"], true);
}

/// 旧字段兼容：普通重载成功体沿用既有字段并新增 endpoints_cleared=false。
#[tokio::test]
async fn normal_reload_reports_endpoints_cleared_false_and_keeps_existing_fields() {
    let (_up, base) = mock_upstream().await;
    let db = build_registry_db(&seed_two()).await;
    let admin = random_token();
    let gw = spawn_registry_gateway(&base, &db, &admin).await;
    exec_db(
        &db.path,
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('d3', 'p1', 'deepseek-flash', 'anthropic_messages', 'deepseek-flash', 'http://127.0.0.1:9', 'chat', 1, 1)",
    )
    .await;

    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["reloaded"], true);
    assert_eq!(body["endpoint_count"], 3);
    assert_eq!(body["endpoints_cleared"], false);
    assert_eq!(body["group_count"], 2);
    assert_eq!(body["content_hash"].as_str().map(str::len), Some(64));
    assert_eq!(body["loaded_at"].as_str().map(str::len), Some(20));

    let (status, body) =
        post_reload_with_body(&gw, &admin, r#"{"confirm_empty_endpoints":true}"#).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["endpoint_count"], 3);
    assert_eq!(
        body["endpoints_cleared"], false,
        "未清空时确认字段不得误报 cleared"
    );
}

/// AC-2 / 设计约束：409 分支在更新统计时区、超时重试、熔断配置和快照指针之前返回。
/// 用 `GET /admin/circuits` 的熔断配置与慢上游下的超时行为证明未应用新设置；确认后才应用。
#[tokio::test]
async fn blocked_reload_does_not_apply_circuit_or_timing_policy_before_confirmation() {
    let (up, base) = mock_upstream().await;
    mount_delayed_reply(&up, "still-serving", 150).await;
    let seeds = live_seeds(&base).await;
    let db = build_registry_db(&seeds).await;
    let admin = random_token();
    let path = db.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "7"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "45000"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "4"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "3"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "60000"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ],
    )
    .await;

    // 启动后写入新设置并清空启用接入点：库里有新策略，但本次重载应被 409 拦下。
    exec_db(
        &db.path,
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)",
    )
    .await;
    exec_db(
        &db.path,
        "INSERT INTO settings (key, value) VALUES ('circuit.policy', '{\"failure_threshold\":99,\"open_cooldown_ms\":1234,\"half_open_successes\":9,\"half_open_permits\":8}')",
    )
    .await;
    exec_db(
        &db.path,
        "INSERT INTO settings (key, value) VALUES ('upstream.timing', '{\"connect_timeout_ms\":5000,\"headers_timeout_ms\":5,\"max_retries\":0}')",
    )
    .await;
    exec_db(&db.path, "DELETE FROM endpoints").await;

    let (status, body) = post_reload(&gw, &admin).await;
    assert_eq!(status, 409, "{body}");

    let (status, circuits) = get_admin_json(&gw, &admin, "/admin/circuits").await;
    assert_eq!(status, 200, "{circuits}");
    assert_eq!(
        circuits["config"]["failure_threshold"], 7,
        "409 后熔断阈值不得变成新设置: {circuits}"
    );
    assert_eq!(circuits["config"]["open_cooldown_ms"], 45_000);
    assert_eq!(circuits["config"]["half_open_successes"], 4);
    assert_eq!(circuits["config"]["half_open_permits"], 3);

    // 旧时序仍为 60 秒响应头超时：150ms 慢上游应成功；若误用新设置 5ms 会 502。
    let (status, served) = ask_registry_model(&gw, "deepseek-flash").await;
    assert_eq!(status, 200, "{served}");
    assert!(served.contains("still-serving"), "{served}");

    // 确认清空后新策略才随快照生效，证明上面的未变断言不是空转。
    let (status, body) =
        post_reload_with_body(&gw, &admin, r#"{"confirm_empty_endpoints":true}"#).await;
    assert_eq!(status, 200, "{body}");
    let (_, circuits) = get_admin_json(&gw, &admin, "/admin/circuits").await;
    assert_eq!(circuits["config"]["failure_threshold"], 99);
    assert_eq!(circuits["config"]["open_cooldown_ms"], 1234);
    assert_eq!(circuits["config"]["half_open_successes"], 9);
    assert_eq!(circuits["config"]["half_open_permits"], 8);
    let (status, served) = ask_registry_model(&gw, "deepseek-flash").await;
    assert_eq!(status, 502, "确认重载后 5ms 超时生效: {served}");
}
