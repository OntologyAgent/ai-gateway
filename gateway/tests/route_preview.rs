//! 议题 #79：选路预演结果（对话线只读工具与双线对齐）数据面集成测试。
//!
//! 黑盒集成：`common` 夹具起真实网关子进程 + 临时 SQLite 登记库 / 密钥库 / 用量库；
//! 只通过 `/admin/route-preview`、`/admin/routes`、`/admin/circuits` 与真实请求入口观察，
//! 不引用内部模块。测试方案：`docs/test/79-选路预演结果.md`。

mod common;

use std::path::PathBuf;

use common::{mock_upstream, spawn_gateway, TestGateway};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use wiremock::matchers::method;
use wiremock::{Mock, ResponseTemplate};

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

struct SeedEndpoint<'a> {
    id: &'a str,
    provider: &'a str,
    model: &'a str,
    format: &'a str,
    priority: i64,
    base_url: &'a str,
}

async fn build_registry(
    endpoints: &[SeedEndpoint<'_>],
    model_groups: &[(&str, i64)],
    visibility: &[(&str, &str)],
    settings: &[(&str, &str)],
) -> TempFile {
    let file = TempFile::new("agw-preview-registry");
    let pool = open(&file.path).await;
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER NOT NULL DEFAULT 1, default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT NOT NULL DEFAULT 'priority', sort_order INTEGER)",
        "CREATE TABLE model_group_visibility (model_group_id TEXT NOT NULL, org_id TEXT NOT NULL, PRIMARY KEY (model_group_id, org_id))",
        "CREATE TABLE quota_policies (scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month', max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, limit_mode TEXT NOT NULL DEFAULT 'soft', overage_action TEXT NOT NULL DEFAULT 'alert', reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id))",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("ddl");
    }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1)")
        .execute(&pool)
        .await
        .expect("seed p1");
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p2', 'Provider Two', 'DEEPSEEK_API_KEY', 1)")
        .execute(&pool)
        .await
        .expect("seed p2");
    // 缺环境变量的接入方：端点行仍参与登记，但启动加载时被跳过 → 组存在且候选为空。
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p-skip', 'Provider Skip', 'MISSING_CREDENTIAL_79', 1)")
        .execute(&pool)
        .await
        .expect("seed p-skip");
    for item in endpoints {
        sqlx::query(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES (?1, ?2, ?3, ?4, ?5, ?6, 'chat', ?7, 1)",
        )
        .bind(item.id)
        .bind(item.provider)
        .bind(item.model)
        .bind(item.format)
        .bind(format!("{}-upstream", item.model))
        .bind(item.base_url)
        .bind(item.priority)
        .execute(&pool)
        .await
        .expect("seed endpoint");
    }
    for (id, published) in model_groups {
        sqlx::query(
            "INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES (?1, ?1, ?2, 'priority')",
        )
        .bind(id)
        .bind(published)
        .execute(&pool)
        .await
        .expect("seed model group");
    }
    for (group, org) in visibility {
        sqlx::query("INSERT INTO model_group_visibility (model_group_id, org_id) VALUES (?1, ?2)")
            .bind(group)
            .bind(org)
            .execute(&pool)
            .await
            .expect("seed visibility");
    }
    for (key, value) in settings {
        sqlx::query("INSERT INTO settings (key, value) VALUES (?1, ?2)")
            .bind(key)
            .bind(value)
            .execute(&pool)
            .await
            .expect("seed setting");
    }
    pool.close().await;
    file
}

const KEY: &str = "test-key-preview-79";

async fn build_keys() -> TempFile {
    let file = TempFile::new("agw-preview-keys");
    let pool = open(&file.path).await;
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("ddl");
    }
    sqlx::query(
        "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1)",
    )
    .execute(&pool)
    .await
    .expect("seed org");
    sqlx::query("INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active')")
        .execute(&pool)
        .await
        .expect("seed user");
    sqlx::query("INSERT INTO organization_memberships VALUES ('u1','o1',1)")
        .execute(&pool)
        .await
        .expect("seed membership");
    let hash = Sha256::digest(KEY.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, allowed_models, user_id, organization_id) VALUES ('k1','t1',?1,1,NULL,'u1','o1')")
        .bind(hash)
        .execute(&pool)
        .await
        .expect("seed key");
    pool.close().await;
    file
}

async fn spawn_preview_gateway(
    base: &str,
    registry: &TempFile,
    keys: &TempFile,
    usage: &TempFile,
) -> TestGateway {
    let registry_path = registry.as_env();
    let keys_path = keys.as_env();
    let usage_path = usage.as_env();
    spawn_gateway(
        base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", &keys_path),
            ("GATEWAY_REGISTRY_SQLITE_PATH", &registry_path),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", &usage_path),
            ("GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN),
        ],
    )
    .await
}

const ADMIN_TOKEN: &str = "admin-token-preview-79";

fn client() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

async fn admin_post(
    gw: &TestGateway,
    path: &str,
    token: Option<&str>,
    payload: serde_json::Value,
) -> (u16, serde_json::Value) {
    let mut req = client().post(format!("{}{path}", gw.base));
    if let Some(token) = token {
        req = req.header("authorization", format!("Bearer {token}"));
    }
    let resp = req.json(&payload).send().await.expect("send admin request");
    let status = resp.status().as_u16();
    let body = resp.json().await.unwrap_or(serde_json::Value::Null);
    (status, body)
}

async fn preview(gw: &TestGateway, payload: serde_json::Value) -> (u16, serde_json::Value) {
    admin_post(gw, "/admin/route-preview", Some(ADMIN_TOKEN), payload).await
}

async fn get_json(gw: &TestGateway, path: &str) -> serde_json::Value {
    client()
        .get(format!("{}{path}", gw.base))
        .header("authorization", format!("Bearer {ADMIN_TOKEN}"))
        .send()
        .await
        .expect("send admin get")
        .json()
        .await
        .expect("json")
}

fn candidate<'a>(body: &'a serde_json::Value, endpoint_id: &str) -> &'a serde_json::Value {
    body["candidates"]
        .as_array()
        .expect("candidates array")
        .iter()
        .find(|item| item["endpoint_id"] == endpoint_id)
        .unwrap_or_else(|| panic!("candidate {endpoint_id} missing: {body}"))
}

async fn set_setting(registry: &TempFile, key: &str, value: &str) {
    let pool = open(&registry.path).await;
    sqlx::query("INSERT OR REPLACE INTO settings (key, value) VALUES (?1, ?2)")
        .bind(key)
        .bind(value)
        .execute(&pool)
        .await
        .expect("set setting");
    pool.close().await;
}

async fn reload(gw: &TestGateway) {
    let resp = client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {ADMIN_TOKEN}"))
        .json(&serde_json::json!({}))
        .send()
        .await
        .expect("reload");
    assert_eq!(resp.status().as_u16(), 200, "reload failed");
}

/// 熔断快照里会随时间变化的字段（`sampled_at`、`cooldown_remaining_ms`）不参与前后对比。
fn circuits_stable(body: &serde_json::Value) -> Vec<(String, String, i64, i64, bool)> {
    body["circuits"]
        .as_array()
        .map(|items| {
            items
                .iter()
                .map(|item| {
                    (
                        item["key"].as_str().unwrap_or("").to_string(),
                        item["state"].as_str().unwrap_or("").to_string(),
                        item["consecutive_failures"].as_i64().unwrap_or(0),
                        item["consecutive_successes"].as_i64().unwrap_or(0),
                        item["loaded"].as_bool().unwrap_or(false),
                    )
                })
                .collect()
        })
        .unwrap_or_default()
}

/// AC-1：候选表在原有可用候选之后追加协议不匹配与跨服务商关闭被排除的已加载接入点；
/// 可用候选的顺序、`selected` 与原有原因口径不变；协议不匹配优先于跨服务商关闭。
#[tokio::test]
async fn ac1_preview_appends_excluded_candidates_after_usable() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(
        &[
            SeedEndpoint {
                id: "e-a",
                provider: "p1",
                model: "g-self",
                format: "anthropic_messages",
                priority: 30,
                base_url: &base,
            },
            SeedEndpoint {
                id: "e-b",
                provider: "p1",
                model: "g-self",
                format: "openai_chat",
                priority: 20,
                base_url: &base,
            },
            SeedEndpoint {
                id: "e-c",
                provider: "p2",
                model: "g-self",
                format: "anthropic_messages",
                priority: 25,
                base_url: &base,
            },
            SeedEndpoint {
                id: "e-resp",
                provider: "p1",
                model: "g-self",
                format: "openai_responses",
                priority: 10,
                base_url: &base,
            },
            SeedEndpoint {
                id: "e-p2-resp",
                provider: "p2",
                model: "g-self",
                format: "openai_responses",
                priority: 40,
                base_url: &base,
            },
        ],
        &[("g-self", 1)],
        &[],
        &[("routing.policy", r#"{"allow_cross_provider":false}"#)],
    )
    .await;
    let keys = build_keys().await;
    let usage = TempFile::new("agw-preview-usage");
    let gw = spawn_preview_gateway(&base, &registry, &keys, &usage).await;

    let (status, body) = preview(
        &gw,
        serde_json::json!({"model": "g-self", "entry_format": "anthropic_messages"}),
    )
    .await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["reason"], "selected", "{body}");
    assert_eq!(body["selected_endpoint_id"], "e-a", "{body}");

    let candidates = body["candidates"].as_array().expect("candidates");
    assert_eq!(
        candidates.len(),
        5,
        "可用 2 条 + 被排除 3 条都应出现在候选表: {body}"
    );
    assert_eq!(
        candidates[0]["endpoint_id"], "e-a",
        "可用候选顺序不变: {body}"
    );
    assert_eq!(
        candidates[1]["endpoint_id"], "e-b",
        "可用候选顺序不变（跨服务商截掉 e-c 后）: {body}"
    );
    assert_eq!(candidates[0]["selected"], true, "{body}");
    assert_eq!(
        candidates[0]["blocked_reason"],
        serde_json::Value::Null,
        "{body}"
    );
    assert_eq!(candidates[1]["selected"], false, "{body}");
    assert_eq!(
        candidates[1]["blocked_reason"],
        serde_json::Value::Null,
        "{body}"
    );

    let excluded = &candidates[2..];
    assert!(
        excluded.iter().all(|item| item["selected"] == false),
        "被排除候选一律 selected=false: {body}"
    );
    let e_c = candidate(&body, "e-c");
    assert_eq!(e_c["blocked_reason"], "cross_provider_disabled", "{body}");
    let e_resp = candidate(&body, "e-resp");
    assert_eq!(e_resp["blocked_reason"], "entry_format_mismatch", "{body}");
    let e_p2_resp = candidate(&body, "e-p2-resp");
    assert_eq!(
        e_p2_resp["blocked_reason"], "entry_format_mismatch",
        "同时协议不匹配且跨服务商被截掉时，协议不匹配优先: {body}"
    );
    for item in excluded {
        assert_eq!(item["circuit_state"], "closed", "{body}");
    }
}

/// AC-2：组存在但已加载快照无可用接入点 → `no_loaded_endpoints`；模型未登记 → `model_not_registered`
/// 且 `visible=false`；未配置登记库 → `registry_not_configured` 且 `visible=false`。
#[tokio::test]
async fn ac2_no_loaded_endpoints_unregistered_and_no_registry_are_distinct() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(
        &[
            SeedEndpoint {
                id: "e-skip",
                provider: "p-skip",
                model: "g-skipped",
                format: "anthropic_messages",
                priority: 10,
                base_url: &base,
            },
            SeedEndpoint {
                id: "e-ok",
                provider: "p1",
                model: "g-ok",
                format: "anthropic_messages",
                priority: 10,
                base_url: &base,
            },
        ],
        &[("g-skipped", 1), ("g-ok", 1)],
        &[],
        &[],
    )
    .await;
    let keys = build_keys().await;
    let usage = TempFile::new("agw-preview-usage-empty");
    let gw = spawn_preview_gateway(&base, &registry, &keys, &usage).await;

    let (status, skipped) = preview(&gw, serde_json::json!({"model": "g-skipped"})).await;
    assert_eq!(status, 200, "{skipped}");
    assert_eq!(skipped["reason"], "no_loaded_endpoints", "{skipped}");
    assert_eq!(
        skipped["visible"], true,
        "模型组存在且发布 → 可见: {skipped}"
    );
    assert_eq!(
        skipped["selected_endpoint_id"],
        serde_json::Value::Null,
        "{skipped}"
    );
    assert_eq!(skipped["candidates"], serde_json::json!([]), "{skipped}");

    let (status, missing) = preview(&gw, serde_json::json!({"model": "g-never-registered"})).await;
    assert_eq!(status, 200, "{missing}");
    assert_eq!(missing["reason"], "model_not_registered", "{missing}");
    assert_eq!(
        missing["visible"], false,
        "未登记模型 visible=false: {missing}"
    );
    assert_eq!(
        missing["selected_endpoint_id"],
        serde_json::Value::Null,
        "{missing}"
    );
    assert_eq!(missing["candidates"], serde_json::json!([]), "{missing}");

    let (status, ok) = preview(&gw, serde_json::json!({"model": "g-ok"})).await;
    assert_eq!(status, 200, "{ok}");
    assert_eq!(ok["reason"], "selected", "有可用接入点的组仍正常命中: {ok}");
    assert_eq!(ok["visible"], true, "{ok}");

    // 未配置登记库：网关仍能起，预演明确报 registry_not_configured 且 visible=false。
    let bare = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN)]).await;
    let (status, no_registry) = preview(&bare, serde_json::json!({"model": "g-ok"})).await;
    assert_eq!(status, 200, "{no_registry}");
    assert_eq!(
        no_registry["reason"], "registry_not_configured",
        "{no_registry}"
    );
    assert_eq!(no_registry["visible"], false, "{no_registry}");
    assert_eq!(
        no_registry["selected_endpoint_id"],
        serde_json::Value::Null,
        "{no_registry}"
    );
    assert_eq!(
        no_registry["candidates"],
        serde_json::json!([]),
        "{no_registry}"
    );
}

/// AC-2：模型不可见或密钥无模型权限时，所有候选 selected=false、blocked_reason 为模型级原因，
/// 熔断状态保留在 circuit_state，visible=false；有权限时仍正常命中。
#[tokio::test]
async fn ac2_model_not_visible_and_key_not_allowed_clear_selected_and_mark_candidates() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(
        &[
            SeedEndpoint {
                id: "e-h1",
                provider: "p1",
                model: "g-hidden",
                format: "anthropic_messages",
                priority: 20,
                base_url: &base,
            },
            SeedEndpoint {
                id: "e-h2",
                provider: "p1",
                model: "g-hidden",
                format: "openai_chat",
                priority: 10,
                base_url: &base,
            },
            SeedEndpoint {
                id: "e-v1",
                provider: "p1",
                model: "g-org",
                format: "anthropic_messages",
                priority: 20,
                base_url: &base,
            },
            SeedEndpoint {
                id: "e-v2",
                provider: "p1",
                model: "g-org",
                format: "openai_chat",
                priority: 10,
                base_url: &base,
            },
        ],
        &[("g-hidden", 0), ("g-org", 1)],
        &[("g-org", "org-a")],
        &[],
    )
    .await;
    let keys = build_keys().await;
    let usage = TempFile::new("agw-preview-usage-visibility");
    let gw = spawn_preview_gateway(&base, &registry, &keys, &usage).await;

    // 未发布模型：模型级原因覆盖每个候选。
    let (status, hidden) = preview(&gw, serde_json::json!({"model": "g-hidden"})).await;
    assert_eq!(status, 200, "{hidden}");
    assert_eq!(hidden["reason"], "model_not_visible", "{hidden}");
    assert_eq!(hidden["visible"], false, "{hidden}");
    assert_eq!(
        hidden["selected_endpoint_id"],
        serde_json::Value::Null,
        "{hidden}"
    );
    let hidden_candidates = hidden["candidates"].as_array().expect("candidates");
    assert_eq!(hidden_candidates.len(), 2, "{hidden}");
    assert!(
        hidden_candidates
            .iter()
            .all(|item| item["selected"] == false),
        "模型不可见时不得把任何候选标成会命中: {hidden}"
    );
    assert!(
        hidden_candidates
            .iter()
            .all(|item| item["blocked_reason"] == "model_not_visible"),
        "所有候选 blocked_reason 为模型级原因: {hidden}"
    );
    assert!(
        hidden_candidates
            .iter()
            .all(|item| item["circuit_state"] == "closed"),
        "熔断状态仍保留在 circuit_state: {hidden}"
    );

    // 只对 org-a 可见的模型：org-b 看不到，org-a 正常命中。
    let (status, other_org) = preview(
        &gw,
        serde_json::json!({"model": "g-org", "org_id": "org-b"}),
    )
    .await;
    assert_eq!(status, 200, "{other_org}");
    assert_eq!(other_org["reason"], "model_not_visible", "{other_org}");
    assert_eq!(other_org["visible"], false, "{other_org}");
    assert_eq!(
        other_org["selected_endpoint_id"],
        serde_json::Value::Null,
        "{other_org}"
    );
    assert!(
        other_org["candidates"]
            .as_array()
            .expect("candidates")
            .iter()
            .all(|item| item["selected"] == false && item["blocked_reason"] == "model_not_visible"),
        "{other_org}"
    );

    let (status, allowed_org) = preview(
        &gw,
        serde_json::json!({"model": "g-org", "org_id": "org-a"}),
    )
    .await;
    assert_eq!(status, 200, "{allowed_org}");
    assert_eq!(allowed_org["reason"], "selected", "{allowed_org}");
    assert_eq!(allowed_org["visible"], true, "{allowed_org}");
    assert_eq!(allowed_org["selected_endpoint_id"], "e-v1", "{allowed_org}");
    assert_eq!(
        candidate(&allowed_org, "e-v1")["selected"],
        true,
        "{allowed_org}"
    );
    assert_eq!(
        candidate(&allowed_org, "e-v2")["selected"],
        false,
        "{allowed_org}"
    );

    // 密钥可用模型不含 g-org：模型级原因 model_not_allowed_for_key。
    let (status, key_denied) = preview(
        &gw,
        serde_json::json!({
            "model": "g-org",
            "org_id": "org-a",
            "key_allowed_models": "[\"other-model\"]",
        }),
    )
    .await;
    assert_eq!(status, 200, "{key_denied}");
    assert_eq!(
        key_denied["reason"], "model_not_allowed_for_key",
        "{key_denied}"
    );
    assert_eq!(key_denied["visible"], false, "{key_denied}");
    assert_eq!(
        key_denied["selected_endpoint_id"],
        serde_json::Value::Null,
        "{key_denied}"
    );
    let denied_candidates = key_denied["candidates"].as_array().expect("candidates");
    assert_eq!(denied_candidates.len(), 2, "{key_denied}");
    assert!(
        denied_candidates
            .iter()
            .all(|item| item["selected"] == false),
        "密钥无权限时不得把任何候选标成会命中: {key_denied}"
    );
    assert!(
        denied_candidates
            .iter()
            .all(|item| item["blocked_reason"] == "model_not_allowed_for_key"),
        "所有候选 blocked_reason 为密钥模型级原因: {key_denied}"
    );
}

/// AC-1/AC-2 回归守卫：既有候选口径（熔断打开、故障转移关闭）、`/admin/routes` 与
/// `/admin/circuits` 只读、预演不发上游请求、不改库、不改熔断状态。
#[tokio::test]
async fn ac1_preview_circuit_and_failover_reasons_and_no_side_effects() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
            "type": "message", "role": "assistant", "model": "m",
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1}
        })))
        .mount(&up)
        .await;
    let dead = "http://127.0.0.1:1";
    let registry = build_registry(
        &[
            SeedEndpoint {
                id: "e-dead",
                provider: "p1",
                model: "g-circuit",
                format: "anthropic_messages",
                priority: 30,
                base_url: dead,
            },
            SeedEndpoint {
                id: "e-live",
                provider: "p1",
                model: "g-circuit",
                format: "anthropic_messages",
                priority: 20,
                base_url: &base,
            },
            SeedEndpoint {
                id: "e-all",
                provider: "p1",
                model: "g-all",
                format: "anthropic_messages",
                priority: 10,
                base_url: dead,
            },
            SeedEndpoint {
                id: "e-f1",
                provider: "p1",
                model: "g-fail",
                format: "anthropic_messages",
                priority: 30,
                base_url: &base,
            },
            SeedEndpoint {
                id: "e-f2",
                provider: "p1",
                model: "g-fail",
                format: "anthropic_messages",
                priority: 20,
                base_url: &base,
            },
        ],
        &[("g-circuit", 1), ("g-all", 1), ("g-fail", 1)],
        &[],
        &[
            (
                "circuit.policy",
                r#"{"failure_threshold":1,"open_cooldown_ms":60000,"half_open_successes":1,"half_open_permits":1}"#,
            ),
            (
                "upstream.timing",
                r#"{"connect_timeout_ms":200,"headers_timeout_ms":500,"max_retries":0}"#,
            ),
        ],
    )
    .await;
    let keys = build_keys().await;
    let usage = TempFile::new("agw-preview-usage-circuit");
    let gw = spawn_preview_gateway(&base, &registry, &keys, &usage).await;

    // 真实请求经 failover 打到 e-live 成功，e-dead 熔断打开。
    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .json(&serde_json::json!({
            "model": "g-circuit", "max_tokens": 8,
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 200, "e-dead 失败后应故障转移到 e-live");
    // g-all 唯一接入点失败 → 返回错误并打开熔断。
    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .json(&serde_json::json!({
            "model": "g-all", "max_tokens": 8,
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .send()
        .await
        .expect("send");
    assert_ne!(resp.status(), 200, "g-all 唯一接入点不可达应失败");

    let (status, circuit) = preview(&gw, serde_json::json!({"model": "g-circuit"})).await;
    assert_eq!(status, 200, "{circuit}");
    assert_eq!(circuit["reason"], "selected", "{circuit}");
    assert_eq!(circuit["selected_endpoint_id"], "e-live", "{circuit}");
    assert_eq!(
        candidate(&circuit, "e-dead")["circuit_state"],
        "open",
        "{circuit}"
    );
    assert_eq!(
        candidate(&circuit, "e-dead")["blocked_reason"],
        "circuit_open",
        "{circuit}"
    );
    assert_eq!(
        candidate(&circuit, "e-dead")["selected"],
        false,
        "{circuit}"
    );
    assert_eq!(candidate(&circuit, "e-live")["selected"], true, "{circuit}");
    assert_eq!(
        candidate(&circuit, "e-live")["blocked_reason"],
        serde_json::Value::Null,
        "{circuit}"
    );

    let (status, all_open) = preview(&gw, serde_json::json!({"model": "g-all"})).await;
    assert_eq!(status, 200, "{all_open}");
    assert_eq!(all_open["reason"], "all_circuits_open", "{all_open}");
    assert_eq!(
        all_open["selected_endpoint_id"],
        serde_json::Value::Null,
        "{all_open}"
    );
    assert_eq!(
        candidate(&all_open, "e-all")["blocked_reason"],
        "circuit_open",
        "{all_open}"
    );
    assert_eq!(
        candidate(&all_open, "e-all")["selected"],
        false,
        "{all_open}"
    );

    // 关闭故障转移后重载：首选命中，次选标记 failover_disabled。
    set_setting(&registry, "routing.policy", r#"{"failover_enabled":false}"#).await;
    reload(&gw).await;
    let (status, failover) = preview(&gw, serde_json::json!({"model": "g-fail"})).await;
    assert_eq!(status, 200, "{failover}");
    assert_eq!(failover["reason"], "selected", "{failover}");
    assert_eq!(failover["selected_endpoint_id"], "e-f1", "{failover}");
    assert_eq!(candidate(&failover, "e-f1")["selected"], true, "{failover}");
    assert_eq!(
        candidate(&failover, "e-f2")["blocked_reason"],
        "failover_disabled",
        "{failover}"
    );
    assert_eq!(
        candidate(&failover, "e-f2")["selected"],
        false,
        "{failover}"
    );

    // 无副作用：预演前后路由快照、熔断快照、上游请求数与登记库文件不变。
    tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    let routes_before = get_json(&gw, "/admin/routes").await;
    let circuits_before = get_json(&gw, "/admin/circuits").await;
    let upstream_before = up.received_requests().await.unwrap_or_default().len();
    let registry_before = std::fs::read(&registry.path).expect("read registry");
    let first = preview(&gw, serde_json::json!({"model": "g-circuit"})).await;
    let second = preview(&gw, serde_json::json!({"model": "g-circuit"})).await;
    assert_eq!(first, second, "预演应确定性可重复");
    tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    assert_eq!(
        get_json(&gw, "/admin/routes").await,
        routes_before,
        "预演不得改路由快照"
    );
    assert_eq!(
        circuits_stable(&get_json(&gw, "/admin/circuits").await),
        circuits_stable(&circuits_before),
        "预演不得改熔断状态"
    );
    assert_eq!(
        up.received_requests().await.unwrap_or_default().len(),
        upstream_before,
        "预演不得发真实上游请求"
    );
    assert_eq!(
        std::fs::read(&registry.path).expect("read registry"),
        registry_before,
        "预演不得写登记库"
    );
}

/// 既有错误口径与鉴权不变（历史守卫）：缺模型、非法入口协议、非法 JSON 与未带令牌的拒绝。
#[tokio::test]
async fn ac2_preview_errors_and_auth_unchanged() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(
        &[SeedEndpoint {
            id: "e-1",
            provider: "p1",
            model: "g-1",
            format: "anthropic_messages",
            priority: 10,
            base_url: &base,
        }],
        &[("g-1", 1)],
        &[],
        &[],
    )
    .await;
    let keys = build_keys().await;
    let usage = TempFile::new("agw-preview-usage-errors");
    let gw = spawn_preview_gateway(&base, &registry, &keys, &usage).await;

    let (status, body) = admin_post(
        &gw,
        "/admin/route-preview",
        None,
        serde_json::json!({"model": "g-1"}),
    )
    .await;
    assert_eq!(status, 401, "未带管理令牌应 401: {body}");

    let (status, body) = preview(
        &gw,
        serde_json::json!({"entry_format": "anthropic_messages"}),
    )
    .await;
    assert_eq!(status, 400, "{body}");
    assert_eq!(body["error"], "model_required", "{body}");

    let (status, body) = preview(
        &gw,
        serde_json::json!({"model": "g-1", "entry_format": "not-a-format"}),
    )
    .await;
    assert_eq!(status, 400, "{body}");
    assert_eq!(body["error"], "invalid_entry_format", "{body}");

    let resp = client()
        .post(format!("{}/admin/route-preview", gw.base))
        .header("authorization", format!("Bearer {ADMIN_TOKEN}"))
        .body("not json")
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status().as_u16(), 400);
    let body: serde_json::Value = resp.json().await.expect("json");
    assert_eq!(body["error"], "invalid_json", "{body}");
}
