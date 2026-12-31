//! V1.2.1 数据面模型列表：`GET /v1/models`。
//!
//! 契约要点：
//! - 同一个路径按 `anthropic-version` 请求头切形状：带它 → Anthropic 模型列表；不带 → OpenAI 模型列表；
//! - 可见性 = 组织发布矩阵（M3.3）× 密钥可用模型（M4.7），与数据面放行口径一致；
//! - 只列当前快照已加载的模型组：停用接入点、无接入点的组不出现；未登记组按兼容口径可见；
//! - 401 的错误信封同样按 `anthropic-version` 切换；列表请求不产出 UsageFact，只发一条请求观测行。
mod common;

use common::{
    assert_openai_error, chat_client, mock_upstream, observations, read_log, spawn_gateway,
    usage_facts, TestGateway,
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use std::path::PathBuf;

const KEY_MAIN: &str = "models-key-main-plaintext";
const KEY_ALPHA_ONLY: &str = "models-key-alpha-only-plaintext";
const KEY_WILD_O2: &str = "models-key-wild-o2-plaintext";
const KEY_EMPTY: &str = "models-key-empty-plaintext";
const KEY_UNKNOWN: &str = "models-key-unknown-plaintext";
const KEY_DISABLED: &str = "models-key-disabled-plaintext";
const KEY_BLOCKED: &str = "models-key-blocked-plaintext";
const KEY_EXPIRED: &str = "models-key-expired-plaintext";

struct TempFile {
    path: PathBuf,
}

impl TempFile {
    fn new(prefix: &str) -> Self {
        let path =
            std::env::temp_dir().join(format!("{prefix}-{}.db", uuid::Uuid::new_v4().simple()));
        Self { path }
    }
    fn as_env(&self) -> String {
        self.path.to_string_lossy().into_owned()
    }
}

impl Drop for TempFile {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
        for suffix in ["-wal", "-shm"] {
            let _ = std::fs::remove_file(format!("{}{suffix}", self.path.display()));
        }
    }
}

async fn open(path: &PathBuf) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("open sqlite")
}

async fn build_registry(base_url: &str) -> TempFile {
    let file = TempFile::new("agw-models-registry");
    let pool = open(&file.path).await;
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER NOT NULL DEFAULT 1, default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT NOT NULL DEFAULT 'priority', sort_order INTEGER)",
        "CREATE TABLE model_group_visibility (model_group_id TEXT NOT NULL, org_id TEXT NOT NULL, PRIMARY KEY (model_group_id, org_id))",
        "CREATE TABLE quota_policies (scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','project','key')), scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')), max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')), overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')), reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id))",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("ddl");
    }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1)")
        .execute(&pool)
        .await
        .expect("seed provider");
    for (id, group, priority, enabled) in [
        ("ep-alpha-a", "alpha", 20_i64, 1_i64),
        ("ep-alpha-b", "alpha", 10_i64, 1_i64),
        ("ep-beta", "beta", 20, 1),
        ("ep-delta", "delta", 20, 1),
        ("ep-gamma", "gamma", 20, 1),
        ("ep-zeta", "zeta", 20, 1),
        ("ep-ghost", "ghost", 20, 0),
    ] {
        let sql = format!(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('{id}', 'p1', '{group}', 'anthropic_messages', '{group}', '{base_url}', 'chat', {priority}, {enabled})"
        );
        sqlx::query(sqlx::AssertSqlSafe(sql))
            .execute(&pool)
            .await
            .expect("seed endpoint");
    }
    sqlx::query(
        "INSERT INTO model_groups (id, display_name, description, published, default_context_window, default_max_output_tokens, sort_strategy) VALUES ('alpha', 'Alpha Display', 'Alpha 描述', 1, 200000, 8192, 'priority')",
    )
    .execute(&pool)
    .await
    .expect("seed group alpha");
    sqlx::query("INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('beta', 'Beta', 1, 'priority')")
        .execute(&pool)
        .await
        .expect("seed group beta");
    // gamma 未发布；epsilon 只有模型组行没有接入点；delta 不建行（未登记组按兼容可见）。
    sqlx::query("INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('gamma', 'Gamma Hidden', 0, 'priority')")
        .execute(&pool)
        .await
        .expect("seed group gamma");
    sqlx::query("INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('zeta', 'Zeta O2', 1, 'priority')")
        .execute(&pool)
        .await
        .expect("seed group zeta");
    sqlx::query("INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('epsilon', 'Epsilon No Endpoint', 1, 'priority')")
        .execute(&pool)
        .await
        .expect("seed group epsilon");
    // beta 只对 o1 可见，zeta 只对 o2 可见。
    sqlx::query("INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('beta', 'o1'), ('zeta', 'o2')")
        .execute(&pool)
        .await
        .expect("seed visibility");
    pool.close().await;
    file
}

async fn build_keys() -> TempFile {
    let file = TempFile::new("agw-models-keys");
    let pool = open(&file.path).await;
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, blocked INTEGER NOT NULL DEFAULT 0, expires_at TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("ddl");
    }
    sqlx::query("INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1), ('o2','t1','internal',1)")
        .execute(&pool)
        .await
        .expect("seed orgs");
    sqlx::query("INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active'), ('u2','t1',1,'active')")
        .execute(&pool)
        .await
        .expect("seed users");
    sqlx::query("INSERT INTO organization_memberships VALUES ('u1','o1',1), ('u2','o2',1)")
        .execute(&pool)
        .await
        .expect("seed memberships");
    for (id, user, org, plaintext, allowed) in [
        (
            "k-main",
            "u1",
            "o1",
            KEY_MAIN,
            Some(r#"["alpha","beta","gamma","delta","zeta","epsilon","ghost"]"#),
        ),
        (
            "k-alpha-only",
            "u1",
            "o1",
            KEY_ALPHA_ONLY,
            Some(r#"["alpha"]"#),
        ),
        ("k-wild", "u2", "o2", KEY_WILD_O2, Some(r#"["*"]"#)),
        ("k-empty", "u1", "o1", KEY_EMPTY, None),
    ] {
        let hash = Sha256::digest(plaintext.as_bytes())
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>();
        sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, allowed_models, user_id, organization_id) VALUES (?1,'t1',?2,1,?3,?4,?5)")
            .bind(id)
            .bind(hash)
            .bind(allowed)
            .bind(user)
            .bind(org)
            .execute(&pool)
            .await
            .expect("seed key");
    }
    // 失败关闭的密钥状态：吊销（enabled=0）、封禁（blocked=1）、过期（expires_at 已过）。
    // 归属链本身完整（u1/o1 启用），确保失败原因只来自密钥状态。
    for (id, plaintext, enabled, blocked, expires_at) in [
        ("k-disabled", KEY_DISABLED, 0_i64, 0_i64, None),
        ("k-blocked", KEY_BLOCKED, 1, 1, None),
        ("k-expired", KEY_EXPIRED, 1, 0, Some("2000-01-01T00:00:00Z")),
    ] {
        let hash = Sha256::digest(plaintext.as_bytes())
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>();
        sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, blocked, expires_at, allowed_models, user_id, organization_id) VALUES (?1,'t1',?2,?3,?4,?5,?6,'u1','o1')")
            .bind(id)
            .bind(hash)
            .bind(enabled)
            .bind(blocked)
            .bind(expires_at)
            .bind(r#"["*"]"#)
            .execute(&pool)
            .await
            .expect("seed state key");
    }
    pool.close().await;
    file
}

async fn spawn_models(base: &str, registry: &TempFile, keys: &TempFile) -> TestGateway {
    let registry_path = registry.as_env();
    let keys_path = keys.as_env();
    spawn_gateway(
        base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", &keys_path),
            ("GATEWAY_REGISTRY_SQLITE_PATH", &registry_path),
            ("GATEWAY_USAGE_SINK", "log"),
        ],
    )
    .await
}

async fn get_models(
    gw: &TestGateway,
    token: Option<&str>,
    use_api_key: bool,
    anthropic: bool,
) -> (u16, Value, Option<String>, String) {
    let mut req = chat_client().get(format!("{}/v1/models", gw.base));
    if let Some(token) = token {
        if use_api_key {
            req = req.header("x-api-key", token);
        } else {
            req = req.header("authorization", format!("Bearer {token}"));
        }
    }
    if anthropic {
        req = req.header("anthropic-version", "2023-06-01");
    }
    let resp = req.send().await.expect("send request");
    let status = resp.status().as_u16();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .and_then(|v| v.to_str().ok())
        .map(str::to_string);
    let content_type = resp
        .headers()
        .get("content-type")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let text = resp.text().await.expect("read body");
    let body: Value =
        serde_json::from_str(&text).unwrap_or_else(|e| panic!("非 JSON ({e}): {text}"));
    (status, body, request_id, content_type)
}

fn ids(body: &Value) -> Vec<String> {
    body["data"]
        .as_array()
        .expect("data 必须是数组")
        .iter()
        .map(|model| model["id"].as_str().expect("id 是字符串").to_string())
        .collect()
}

#[tokio::test]
async fn openai_format_lists_models_visible_to_the_key() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(&base).await;
    let keys = build_keys().await;
    let gw = spawn_models(&base, &registry, &keys).await;

    // 组织 o1、密钥允许名单覆盖全部组：未发布 gamma、只对 o2 的 zeta、无接入点的 epsilon、
    // 停用接入点的 ghost 都不出现；alpha 两个接入点只列一次；未登记的 delta 可见。
    let (status, body, request_id, content_type) =
        get_models(&gw, Some(KEY_MAIN), false, false).await;
    assert_eq!(status, 200);
    assert!(request_id.is_some(), "成功响应带 x-request-id");
    assert!(content_type.contains("application/json"));
    assert_eq!(body["object"], "list");
    assert_eq!(ids(&body), ["alpha", "beta", "delta"]);
    let first = &body["data"][0];
    assert_eq!(first["id"], "alpha");
    assert_eq!(first["object"], "model");
    assert_eq!(first["created"], 1_677_610_602u64);
    assert_eq!(first["owned_by"], "ai-gateway");

    // 密钥可用模型只有 alpha。
    let (status, body, _, _) = get_models(&gw, Some(KEY_ALPHA_ONLY), false, false).await;
    assert_eq!(status, 200);
    assert_eq!(ids(&body), ["alpha"]);

    // allowed_models 为空 = 不限：o1 可见的组都列。
    let (status, body, _, _) = get_models(&gw, Some(KEY_EMPTY), false, false).await;
    assert_eq!(status, 200);
    assert_eq!(ids(&body), ["alpha", "beta", "delta"]);

    // 通配 "*" + 组织 o2：能看到 zeta，看不到只对 o1 的 beta。
    let (status, body, _, _) = get_models(&gw, Some(KEY_WILD_O2), false, false).await;
    assert_eq!(status, 200);
    assert_eq!(ids(&body), ["alpha", "delta", "zeta"]);

    // 列表不是模型调用：不产出 UsageFact，只发一条状态 200 的请求观测。
    let log = read_log(&gw).await;
    assert!(
        usage_facts(&log).is_empty(),
        "GET /v1/models 不得产出用量事件"
    );
    let list_obs: Vec<Value> = observations(&log)
        .into_iter()
        .filter(|v| v["fields"]["path"] == "/v1/models")
        .collect();
    assert!(!list_obs.is_empty());
    assert!(list_obs.iter().all(|v| {
        let upstream_ms = &v["fields"]["upstream_ms"];
        v["fields"]["status"] == 200 && (upstream_ms.is_null() || upstream_ms == "None")
    }));
}

#[tokio::test]
async fn anthropic_version_header_switches_to_anthropic_shape() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(&base).await;
    let keys = build_keys().await;
    let gw = spawn_models(&base, &registry, &keys).await;

    // Anthropic 客户端通常用 x-api-key；带 anthropic-version → Anthropic 形状。
    let (status, body, request_id, _) = get_models(&gw, Some(KEY_MAIN), true, true).await;
    assert_eq!(status, 200);
    assert!(request_id.is_some());
    assert!(
        body.get("object").is_none(),
        "Anthropic 形状没有顶层 object"
    );
    assert_eq!(ids(&body), ["alpha", "beta", "delta"]);
    assert_eq!(body["has_more"], false);
    assert_eq!(body["first_id"], "alpha");
    assert_eq!(body["last_id"], "delta");

    let alpha = &body["data"][0];
    assert_eq!(alpha["type"], "model");
    assert_eq!(alpha["id"], "alpha");
    assert_eq!(alpha["display_name"], "Alpha Display");
    assert_eq!(alpha["description"], "Alpha 描述");
    assert_eq!(alpha["created_at"], "2023-02-28T18:56:42Z");
    assert_eq!(alpha["max_input_tokens"], 200000);
    assert_eq!(alpha["max_tokens"], 8192);

    let beta = &body["data"][1];
    assert_eq!(beta["display_name"], "Beta");
    assert_eq!(beta["max_input_tokens"], Value::Null);
    assert_eq!(beta["max_tokens"], Value::Null);
    assert!(
        beta.get("description").is_none(),
        "未配置描述时不出现该字段"
    );

    // 未登记模型组：display_name 回退为 id，令牌上限为 null。
    let delta = &body["data"][2];
    assert_eq!(delta["display_name"], "delta");
    assert_eq!(delta["max_input_tokens"], Value::Null);
    assert_eq!(delta["max_tokens"], Value::Null);

    // 同样的 x-api-key 但不带 anthropic-version → 仍按 OpenAI 形状。
    let (status, body, _, _) = get_models(&gw, Some(KEY_MAIN), true, false).await;
    assert_eq!(status, 200);
    assert_eq!(body["object"], "list");
    assert_eq!(ids(&body), ["alpha", "beta", "delta"]);

    // 过滤同样作用于 Anthropic 形状。
    let (status, body, _, _) = get_models(&gw, Some(KEY_ALPHA_ONLY), true, true).await;
    assert_eq!(status, 200);
    assert_eq!(ids(&body), ["alpha"]);
    assert_eq!(body["first_id"], "alpha");
    assert_eq!(body["last_id"], "alpha");
}

#[tokio::test]
async fn model_list_follows_sort_order_then_id_with_nulls_last() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(&base).await;
    let pool = open(&registry.path).await;
    // o1 可见的组：alpha / beta / delta。delta 设 5、beta 设 10、alpha 留空：
    // 期望 delta、beta 在前（小值优先），空值 alpha 排最后。
    sqlx::query(
        "INSERT INTO model_groups (id, display_name, published, sort_strategy, sort_order) VALUES ('delta', 'Delta', 1, 'priority', 5)",
    )
    .execute(&pool)
    .await
    .expect("delta sort_order");
    sqlx::query("UPDATE model_groups SET sort_order = 10 WHERE id = 'beta'")
        .execute(&pool)
        .await
        .expect("beta sort_order");
    pool.close().await;
    let keys = build_keys().await;
    let gw = spawn_models(&base, &registry, &keys).await;

    let (status, body, _, _) = get_models(&gw, Some(KEY_MAIN), false, false).await;
    assert_eq!(status, 200);
    assert_eq!(
        ids(&body),
        ["delta", "beta", "alpha"],
        "sort_order 小的在前，空值排最后"
    );
    let (status, body, _, _) = get_models(&gw, Some(KEY_MAIN), true, true).await;
    assert_eq!(status, 200);
    assert_eq!(ids(&body), ["delta", "beta", "alpha"]);
    assert_eq!(body["first_id"], "delta");
    assert_eq!(body["last_id"], "alpha");
}

/// #76 AC-2：模型列表的模型组顺序只看 sort_order（小值在前、空值最后、同值按组名升序），
/// sort_strategy 只影响同组候选接入点选路，不得改变模型列表的组顺序。
#[tokio::test]
async fn model_list_group_order_uses_sort_order_and_ignores_sort_strategy() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(&base).await;
    let pool = open(&registry.path).await;
    // o1 可见的组：alpha / beta / delta。delta 设 5、beta 设 10、alpha 留空；
    // 三组都设成 alphabetical（按编号选接入点的策略），列表组顺序仍只由 sort_order 决定。
    sqlx::query(
        "INSERT INTO model_groups (id, display_name, published, sort_strategy, sort_order) VALUES ('delta', 'Delta', 1, 'alphabetical', 5)",
    )
    .execute(&pool)
    .await
    .expect("delta sort_order");
    sqlx::query(
        "UPDATE model_groups SET sort_strategy = 'alphabetical', sort_order = 10 WHERE id = 'beta'",
    )
    .execute(&pool)
    .await
    .expect("beta sort_order");
    sqlx::query("UPDATE model_groups SET sort_strategy = 'alphabetical' WHERE id = 'alpha'")
        .execute(&pool)
        .await
        .expect("alpha sort_strategy");
    pool.close().await;
    let keys = build_keys().await;
    let gw = spawn_models(&base, &registry, &keys).await;

    let (status, body, _, _) = get_models(&gw, Some(KEY_MAIN), false, false).await;
    assert_eq!(status, 200);
    assert_eq!(
        ids(&body),
        ["delta", "beta", "alpha"],
        "模型组顺序只看 sort_order，sort_strategy 改为 alphabetical 也不改列表组顺序"
    );
    let (status, body, _, _) = get_models(&gw, Some(KEY_MAIN), true, true).await;
    assert_eq!(status, 200);
    assert_eq!(ids(&body), ["delta", "beta", "alpha"]);

    // 同值按组名升序：alpha 与 delta 都设 5，beta 设 10（改库后重新起网关加载新快照）。
    drop(gw);
    let pool = open(&registry.path).await;
    sqlx::query("UPDATE model_groups SET sort_order = 5 WHERE id IN ('alpha', 'delta')")
        .execute(&pool)
        .await
        .expect("tie sort_order");
    pool.close().await;
    let gw = spawn_models(&base, &registry, &keys).await;
    let (status, body, _, _) = get_models(&gw, Some(KEY_MAIN), false, false).await;
    assert_eq!(status, 200);
    assert_eq!(ids(&body), ["alpha", "delta", "beta"], "同值按组名升序");

    // 三组都改回 priority：重新加载后组顺序保持不变，证明 sort_strategy 与列表组顺序无关。
    drop(gw);
    let pool = open(&registry.path).await;
    sqlx::query("UPDATE model_groups SET sort_strategy = 'priority'")
        .execute(&pool)
        .await
        .expect("priority sort_strategy");
    pool.close().await;
    let gw = spawn_models(&base, &registry, &keys).await;
    let (status, body, _, _) = get_models(&gw, Some(KEY_MAIN), false, false).await;
    assert_eq!(status, 200);
    assert_eq!(ids(&body), ["alpha", "delta", "beta"]);
}

#[tokio::test]
async fn unauthorized_error_envelope_follows_the_same_header() {
    let (_up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[]).await;

    // 不带 anthropic-version → OpenAI 错误信封。
    let (status, body, request_id, _) = get_models(&gw, None, false, false).await;
    assert_eq!(status, 401);
    assert!(request_id.is_some());
    assert_openai_error(&body.to_string());
    assert_eq!(body["error"]["type"], "authentication_error");
    assert_eq!(body["error"]["message"], "invalid gateway token");

    // 带 anthropic-version → Anthropic 错误信封。
    let (status, body, request_id, _) = get_models(&gw, None, false, true).await;
    assert_eq!(status, 401);
    assert!(request_id.is_some());
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "authentication_error");
    assert_eq!(body["error"]["message"], "invalid gateway token");

    // 静态 token 正确时可用；没有登记库 → 空列表（不编造模型）。
    let token = gw.gateway_token.clone();
    let (status, body, _, _) = get_models(&gw, Some(&token), false, false).await;
    assert_eq!(status, 200);
    assert_eq!(body["object"], "list");
    assert!(ids(&body).is_empty());

    let (status, body, _, _) = get_models(&gw, Some(&token), true, true).await;
    assert_eq!(status, 200);
    assert!(ids(&body).is_empty());
    assert_eq!(body["has_more"], false);
    assert!(body["first_id"].is_null());
    assert!(body["last_id"].is_null());
}

/// AC-3：虚拟密钥模式下缺失、无效、吊销（enabled=0）、封禁（blocked=1）、过期密钥
/// 在 OpenAI / Anthropic 两种请求方式下都返回 401、对应协议错误信封、零模型泄露，
/// 且日志只记录原因类别、不落密钥明文。
#[tokio::test]
async fn virtual_key_auth_failures_return_401_for_both_protocols_without_leaks() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(&base).await;
    let keys = build_keys().await;
    let gw = spawn_models(&base, &registry, &keys).await;

    // 先确认列表本身有可见模型：否则「401 不泄露模型」无法被真正验证。
    let (status, body, _, _) = get_models(&gw, Some(KEY_MAIN), false, false).await;
    assert_eq!(status, 200);
    let visible = ids(&body);
    assert!(!visible.is_empty(), "有效密钥应能看到模型，才能验证零泄露");
    let visible_markers = [
        "alpha", "beta", "delta", "zeta", "gamma", "epsilon", "ghost",
    ];
    assert!(
        visible
            .iter()
            .any(|id| visible_markers.contains(&id.as_str())),
        "有效密钥应能看到至少一个已知模型组"
    );

    let cases = [
        ("missing", None),
        ("unknown", Some(KEY_UNKNOWN)),
        ("revoked", Some(KEY_DISABLED)),
        ("blocked", Some(KEY_BLOCKED)),
        ("expired", Some(KEY_EXPIRED)),
    ];
    for (name, token) in cases {
        for anthropic in [false, true] {
            let label = format!(
                "{name} / {}",
                if anthropic { "anthropic" } else { "openai" }
            );
            let (status, body, request_id, content_type) =
                get_models(&gw, token, anthropic, anthropic).await;
            assert_eq!(status, 401, "{label}: 应返回 401");
            assert!(request_id.is_some(), "{label}: 401 也应带 x-request-id");
            assert!(
                content_type.contains("application/json"),
                "{label}: content-type 应为 JSON，实际 {content_type}"
            );
            if anthropic {
                assert_eq!(
                    body,
                    serde_json::json!({
                        "type": "error",
                        "error": {
                            "type": "authentication_error",
                            "message": "invalid gateway token"
                        }
                    }),
                    "{label}: Anthropic 错误信封不符"
                );
            } else {
                assert_eq!(
                    body,
                    serde_json::json!({
                        "error": {
                            "message": "invalid gateway token",
                            "type": "authentication_error",
                            "param": null,
                            "code": null
                        }
                    }),
                    "{label}: OpenAI 错误信封不符"
                );
            }
            // 零模型泄露：错误体不含 data 列表、可见模型标识或内部配置字段。
            assert!(body.get("data").is_none(), "{label}: 不得含模型 data");
            let raw = body.to_string();
            for marker in visible_markers {
                assert!(
                    !raw.contains(marker),
                    "{label}: 错误体不得泄露模型标识 {marker}"
                );
            }
            for internal in ["display_name", "owned_by", "max_input_tokens", "provider"] {
                assert!(
                    !raw.contains(internal),
                    "{label}: 错误体不得含内部配置字段 {internal}"
                );
            }
        }
    }

    // 脱敏日志：只留失败原因类别，不落密钥明文。
    let log = read_log(&gw).await;
    let reasons = [
        ("malformed_authorization", None),
        ("unknown_key", Some(KEY_UNKNOWN)),
        ("key_disabled", Some(KEY_DISABLED)),
        ("key_blocked", Some(KEY_BLOCKED)),
        ("key_expired", Some(KEY_EXPIRED)),
    ];
    for (reason, secret) in reasons {
        assert!(
            log.contains(reason),
            "日志应记录身份失败原因 {reason}（缺失/无效/吊销/封禁/过期）"
        );
        if let Some(secret) = secret {
            assert!(!log.contains(secret), "日志不得含密钥明文（{reason}）");
        }
    }
    for secret in [
        KEY_MAIN,
        KEY_ALPHA_ONLY,
        KEY_WILD_O2,
        KEY_EMPTY,
        KEY_UNKNOWN,
        KEY_DISABLED,
        KEY_BLOCKED,
        KEY_EXPIRED,
    ] {
        assert!(!log.contains(secret), "日志不得含任何密钥明文");
    }
    println!(
        "identity failure log summary: malformed_authorization={} unknown_key={} key_disabled={} key_blocked={} key_expired={}",
        log.matches("malformed_authorization").count(),
        log.matches("unknown_key").count(),
        log.matches("key_disabled").count(),
        log.matches("key_blocked").count(),
        log.matches("key_expired").count(),
    );
    // 被拒请求不产出用量事件（列表本身也不是模型调用）。
    assert!(
        usage_facts(&log).is_empty(),
        "401 请求与模型列表不得产出用量事件"
    );
}
