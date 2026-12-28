//! #190：`POST /admin/reload` 成功体带出被跳过接入点与原因。
//!
//! 契约要点：
//! - 成功体新增 `loaded_endpoint_count` 与 `skipped_endpoints`（每项固定 `endpoint_id`、`reason`、`reason_text`），
//!   原有 `reloaded` / `endpoint_count` / `content_hash` / `loaded_at` / `group_count` 字段口径不变；
//! - `endpoint_count` 仍是参与选路的全部行数（含被跳过行），`loaded_endpoint_count` 是真正加载成功的行数；
//! - `skipped_endpoints` 按 `endpoint_id` 升序，一接入点一条、不合并；与重载后快照 `diagnostics`
//!   按「接入点编号 + 原因句」集合匹配，不假定同序；
//! - 四类原因在两个进程环境覆盖：环境 A 未配置总钥匙（缺密文/缺总钥匙/环境变量未设），
//!   环境 B 配置不匹配的总钥匙（密文解不开/缺密文/环境变量未设）；
//! - 全部被跳过时加载数为 0，但 `endpoint_count` 仍大于 0，不触发 #188 的清空确认与 409；
//! - 没有跳过时 `skipped_endpoints` 为空数组且 `loaded_endpoint_count == endpoint_count`；
//! - 跳过判定与选路行为不变：正常接入点可完成模型请求，被跳过接入点所在组按无可用上游处理；
//! - 响应与诊断不含凭证值、密文、总钥匙值。
mod common;

use std::collections::BTreeSet;

use common::{chat_client, mock_upstream, random_token, spawn_gateway, TempDb, TestGateway};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use wiremock::matchers::{method, path};
use wiremock::{Mock, ResponseTemplate};

struct ProviderSeed {
    id: &'static str,
    credential_ref: &'static str,
    mode: Option<&'static str>,
    ciphertext: Option<String>,
}

impl ProviderSeed {
    fn env(id: &'static str, credential_ref: &'static str) -> Self {
        Self {
            id,
            credential_ref,
            mode: None,
            ciphertext: None,
        }
    }

    fn stored(id: &'static str, ciphertext: Option<String>) -> Self {
        Self {
            id,
            credential_ref: "UNUSED_CREDENTIAL_REF",
            mode: Some("stored"),
            ciphertext,
        }
    }
}

struct EndpointSeed {
    id: &'static str,
    provider_id: &'static str,
    group: &'static str,
    base_url: String,
}

impl EndpointSeed {
    fn new(id: &'static str, provider_id: &'static str, group: &'static str) -> Self {
        Self {
            id,
            provider_id,
            group,
            base_url: "http://127.0.0.1:9".to_string(),
        }
    }

    fn at(mut self, base_url: &str) -> Self {
        self.base_url = base_url.to_string();
        self
    }
}

async fn build_registry(providers: &[ProviderSeed], endpoints: &[EndpointSeed]) -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-reload-skipped-{}.db",
        uuid::Uuid::new_v4().simple()
    ));
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(&path)
                .create_if_missing(true),
        )
        .await
        .expect("open registry fixture");
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, credential_mode TEXT, credential_ciphertext TEXT)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("create table");
    }
    for seed in providers {
        sqlx::query(
            "INSERT INTO providers (id, name, credential_ref, enabled, credential_mode, credential_ciphertext) VALUES (?1, ?1, ?2, 1, ?3, ?4)",
        )
        .bind(seed.id)
        .bind(seed.credential_ref)
        .bind(seed.mode)
        .bind(seed.ciphertext.as_deref())
        .execute(&pool)
        .await
        .expect("seed provider");
    }
    for seed in endpoints {
        sqlx::query(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES (?1, ?2, ?3, 'anthropic_messages', ?3, ?4, 'chat', 10, 1)",
        )
        .bind(seed.id)
        .bind(seed.provider_id)
        .bind(seed.group)
        .bind(&seed.base_url)
        .execute(&pool)
        .await
        .expect("seed endpoint");
    }
    pool.close().await;
    TempDb { path }
}

/// 与 `secret_box::seal` 格式一致：24 字节 nonce 在前 + 密文，十六进制。
fn seal_for_test(key: &[u8; 32], nonce: [u8; 24], plaintext: &str) -> String {
    use chacha20poly1305::aead::{Aead, KeyInit};
    use chacha20poly1305::{Key, XChaCha20Poly1305, XNonce};

    let cipher = XChaCha20Poly1305::new(Key::from_slice(key));
    let sealed = cipher
        .encrypt(XNonce::from_slice(&nonce), plaintext.as_bytes())
        .expect("seal test credential");
    let mut out = nonce.to_vec();
    out.extend_from_slice(&sealed);
    out.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn key_hex(key: &[u8; 32]) -> String {
    key.iter().map(|byte| format!("{byte:02x}")).collect()
}

async fn post_reload(gw: &TestGateway, token: &str) -> (u16, Value, String) {
    let resp = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("send reload");
    let status = resp.status().as_u16();
    let raw = resp.text().await.expect("reload body");
    let body: Value = serde_json::from_str(&raw).unwrap_or(Value::Null);
    (status, body, raw)
}

async fn get_snapshot(gw: &TestGateway, token: &str) -> Value {
    let resp = chat_client()
        .get(format!("{}/admin/snapshot", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("send snapshot");
    assert_eq!(resp.status().as_u16(), 200, "snapshot 必须 200");
    resp.json().await.expect("snapshot json")
}

fn skipped_items(body: &Value) -> &Vec<Value> {
    body["skipped_endpoints"]
        .as_array()
        .unwrap_or_else(|| panic!("skipped_endpoints 必须是数组：{body}"))
}

fn assert_skip_shape(item: &Value) {
    let object = item
        .as_object()
        .unwrap_or_else(|| panic!("skipped_endpoints 条目必须是对象：{item}"));
    let keys: BTreeSet<&str> = object.keys().map(String::as_str).collect();
    let expected: BTreeSet<&str> = ["endpoint_id", "reason", "reason_text"]
        .into_iter()
        .collect();
    assert_eq!(keys, expected, "条目固定三字段：{item}");
    assert!(
        item["endpoint_id"].as_str().is_some_and(|s| !s.is_empty()),
        "endpoint_id 必须非空字符串：{item}"
    );
    assert!(
        item["reason"].as_str().is_some(),
        "reason 必须是字符串：{item}"
    );
    assert!(
        item["reason_text"].as_str().is_some_and(|s| !s.is_empty()),
        "reason_text 必须非空字符串：{item}"
    );
}

/// 按「接入点编号 + 原因句」集合匹配 `skipped_endpoints` 与快照 `diagnostics`，不假定同序。
fn assert_matches_diagnostics(skipped: &[Value], diagnostics: &[String]) {
    assert_eq!(
        skipped.len(),
        diagnostics.len(),
        "跳过条数必须等于快照诊断条数：skipped={skipped:?} diagnostics={diagnostics:?}"
    );
    let diag_set: BTreeSet<&str> = diagnostics.iter().map(String::as_str).collect();
    assert_eq!(
        diag_set.len(),
        diagnostics.len(),
        "诊断不应重复：{diagnostics:?}"
    );
    let mut seen_ids = BTreeSet::new();
    for item in skipped {
        assert_skip_shape(item);
        let id = item["endpoint_id"].as_str().expect("endpoint_id");
        let text = item["reason_text"].as_str().expect("reason_text");
        assert!(seen_ids.insert(id), "同一接入点不能出现多条：{id}");
        assert!(
            diag_set.contains(text),
            "reason_text 必须与快照 diagnostics 原句一致：{text} 不在 {diagnostics:?}"
        );
    }
    assert_eq!(
        seen_ids.len(),
        diagnostics.len(),
        "必须一接入点一条、不合并、不遗漏"
    );
}

fn skip_item<'a>(body: &'a Value, id: &str) -> &'a Value {
    skipped_items(body)
        .iter()
        .find(|item| item["endpoint_id"] == id)
        .unwrap_or_else(|| panic!("skipped_endpoints 缺少 {id}：{body}"))
}

/// AC-1：部分跳过时成功体带两个新字段；旧字段口径不变；原因句与快照诊断同源；不泄露凭证值。
#[tokio::test]
async fn reload_response_reports_loaded_count_and_skipped_endpoints_matching_diagnostics() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(
        &[
            ProviderSeed::env("p-ok", "DEEPSEEK_API_KEY"),
            ProviderSeed::env("p-missing", "AGW_RELOAD_TEST_UNSET"),
        ],
        &[
            EndpointSeed::new("d-ok", "p-ok", "m-ok"),
            EndpointSeed::new("d-skip", "p-missing", "m-skip"),
        ],
    )
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_RELOAD_TEST_UNSET", ""),
            ("AGW_KEK", ""),
            ("AGW_KEK_FILE", ""),
        ],
    )
    .await;

    let (status, body, raw) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "重载必须成功：{raw}");
    assert_eq!(body["reloaded"], true);
    assert_eq!(body["endpoint_count"], 2, "endpoint_count 仍含被跳过行");
    assert_eq!(body["loaded_endpoint_count"], 1, "成功加载数不含被跳过行");
    let hash = body["content_hash"].as_str().expect("content_hash");
    assert_eq!(hash.len(), 64, "原有 content_hash 口径不变");
    let loaded_at = body["loaded_at"].as_str().expect("loaded_at");
    assert_eq!(loaded_at.len(), 20, "原有 loaded_at 口径不变");
    assert!(
        body["group_count"].as_i64().is_some(),
        "原有 group_count 保留"
    );

    let skipped = skipped_items(&body);
    assert_eq!(skipped.len(), 1);
    let entry = skip_item(&body, "d-skip");
    assert_eq!(entry["reason"], "credential_env_missing");
    let expected_text = "接入点 d-skip 的凭证环境变量 AGW_RELOAD_TEST_UNSET 没设或为空：已跳过";
    assert_eq!(entry["reason_text"], expected_text);

    let snapshot = get_snapshot(&gw, &admin).await;
    let diagnostics: Vec<String> = snapshot["diagnostics"]
        .as_array()
        .expect("diagnostics array")
        .iter()
        .map(|item| item.as_str().expect("diagnostic string").to_string())
        .collect();
    assert_matches_diagnostics(skipped, &diagnostics);
    assert_eq!(snapshot["endpoint_count"], 2);
    assert_eq!(snapshot["content_hash"], body["content_hash"]);
    assert_eq!(snapshot["loaded_at"], body["loaded_at"]);
    assert_eq!(snapshot["in_sync"], true);

    assert!(
        !raw.contains(&gw.upstream_key),
        "重载响应不得包含正常接入点的凭证值：{raw}"
    );
    assert!(
        !snapshot.to_string().contains(&gw.upstream_key),
        "快照诊断不得包含凭证值"
    );
}

/// AC-1 / AC-2：`skipped_endpoints` 按 `endpoint_id` 升序；多条逐个列出、不按原因合并；
/// 与快照 `diagnostics` 按集合匹配且不假定同序。
#[tokio::test]
async fn skipped_endpoints_sorted_by_endpoint_id_and_not_merged() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(
        &[ProviderSeed::env("p-missing", "AGW_RELOAD_TEST_UNSET")],
        &[
            EndpointSeed::new("d-z", "p-missing", "m-same"),
            EndpointSeed::new("d-a", "p-missing", "m-same"),
            EndpointSeed::new("d-m", "p-missing", "m-same"),
        ],
    )
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_RELOAD_TEST_UNSET", ""),
            ("AGW_KEK", ""),
            ("AGW_KEK_FILE", ""),
        ],
    )
    .await;

    let (status, body, raw) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{raw}");
    assert_eq!(body["endpoint_count"], 3);
    assert_eq!(body["loaded_endpoint_count"], 0);

    let skipped = skipped_items(&body);
    let ids: Vec<&str> = skipped
        .iter()
        .map(|item| item["endpoint_id"].as_str().expect("endpoint_id"))
        .collect();
    assert_eq!(ids, vec!["d-a", "d-m", "d-z"], "按 endpoint_id 升序");
    assert_eq!(skipped.len(), 3, "多个跳过逐个列出、不合并");
    for item in skipped {
        let id = item["endpoint_id"].as_str().expect("endpoint_id");
        assert_eq!(item["reason"], "credential_env_missing");
        assert_eq!(
            item["reason_text"],
            format!("接入点 {id} 的凭证环境变量 AGW_RELOAD_TEST_UNSET 没设或为空：已跳过")
        );
    }

    let snapshot = get_snapshot(&gw, &admin).await;
    let diagnostics: Vec<String> = snapshot["diagnostics"]
        .as_array()
        .expect("diagnostics array")
        .iter()
        .map(|item| item.as_str().expect("diagnostic string").to_string())
        .collect();
    assert_matches_diagnostics(skipped, &diagnostics);
}

/// AC-2 环境 A：未配置总钥匙（`AGW_KEK` / `AGW_KEK_FILE` 都未设）时覆盖
/// 缺密文、缺总钥匙、环境变量未设三类原因；响应不泄露密文与凭证明文。
#[tokio::test]
async fn env_without_kek_covers_missing_ciphertext_missing_kek_and_missing_env() {
    let (_up, base) = mock_upstream().await;
    let ciphertext = "ab".repeat(32);
    let registry = build_registry(
        &[
            ProviderSeed::env("p-ok", "DEEPSEEK_API_KEY"),
            ProviderSeed::stored("p-cipher-missing", None),
            ProviderSeed::stored("p-kek-missing", Some(ciphertext.clone())),
            ProviderSeed::env("p-env-missing", "AGW_RELOAD_TEST_UNSET"),
        ],
        &[
            EndpointSeed::new("d-ok", "p-ok", "m-ok"),
            EndpointSeed::new("d1", "p-cipher-missing", "m-skip"),
            EndpointSeed::new("d2", "p-kek-missing", "m-skip"),
            EndpointSeed::new("d3", "p-env-missing", "m-skip"),
        ],
    )
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_RELOAD_TEST_UNSET", ""),
            ("AGW_KEK", ""),
            ("AGW_KEK_FILE", ""),
        ],
    )
    .await;

    let (status, body, raw) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{raw}");
    assert_eq!(body["endpoint_count"], 4);
    assert_eq!(body["loaded_endpoint_count"], 1);

    let skipped = skipped_items(&body);
    let ids: Vec<&str> = skipped
        .iter()
        .map(|item| item["endpoint_id"].as_str().expect("endpoint_id"))
        .collect();
    assert_eq!(ids, vec!["d1", "d2", "d3"]);

    assert_eq!(
        skip_item(&body, "d1")["reason"],
        "credential_missing_ciphertext"
    );
    assert_eq!(
        skip_item(&body, "d1")["reason_text"],
        "接入点 d1 标成存密文，但库里没有密文（先跑 admin import-credentials 或在界面上录入）：已跳过"
    );
    assert_eq!(skip_item(&body, "d2")["reason"], "credential_missing_kek");
    assert_eq!(
        skip_item(&body, "d2")["reason_text"],
        "接入点 d2 的密钥存在库里，但没配总钥匙（AGW_KEK / AGW_KEK_FILE）：已跳过"
    );
    assert_eq!(skip_item(&body, "d3")["reason"], "credential_env_missing");
    assert_eq!(
        skip_item(&body, "d3")["reason_text"],
        "接入点 d3 的凭证环境变量 AGW_RELOAD_TEST_UNSET 没设或为空：已跳过"
    );

    let snapshot = get_snapshot(&gw, &admin).await;
    let diagnostics: Vec<String> = snapshot["diagnostics"]
        .as_array()
        .expect("diagnostics array")
        .iter()
        .map(|item| item.as_str().expect("diagnostic string").to_string())
        .collect();
    assert_matches_diagnostics(skipped, &diagnostics);

    assert!(!raw.contains(&ciphertext), "响应不得包含库内密文：{raw}");
    assert!(
        !snapshot.to_string().contains(&ciphertext),
        "快照诊断不得包含库内密文"
    );
    assert!(
        !raw.contains(&gw.upstream_key),
        "响应不得包含正常接入点的凭证值：{raw}"
    );
}

/// AC-2 环境 B：配置与加密时不匹配的总钥匙（`AGW_KEK` 为另一把钥匙）时覆盖
/// 密文解不开、缺密文、环境变量未设三类原因；响应不泄露密文、总钥匙与凭证明文。
#[tokio::test]
async fn env_with_mismatched_kek_covers_decrypt_failed_missing_ciphertext_and_missing_env() {
    const SECRET: &str = "sk-reload-leak-check-secret-0123456789";
    let key_used_to_seal = [1_u8; 32];
    let configured_key = [2_u8; 32];
    let sealed = seal_for_test(&key_used_to_seal, [9_u8; 24], SECRET);
    let sealed_key_hex = key_hex(&key_used_to_seal);
    let configured_key_hex = key_hex(&configured_key);

    let (_up, base) = mock_upstream().await;
    let registry = build_registry(
        &[
            ProviderSeed::env("p-ok", "DEEPSEEK_API_KEY"),
            ProviderSeed::stored("p-decrypt-failed", Some(sealed.clone())),
            ProviderSeed::stored("p-cipher-missing", None),
            ProviderSeed::env("p-env-missing", "AGW_RELOAD_TEST_UNSET"),
        ],
        &[
            EndpointSeed::new("d-ok", "p-ok", "m-ok"),
            EndpointSeed::new("d1", "p-decrypt-failed", "m-skip"),
            EndpointSeed::new("d2", "p-cipher-missing", "m-skip"),
            EndpointSeed::new("d3", "p-env-missing", "m-skip"),
        ],
    )
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_RELOAD_TEST_UNSET", ""),
            ("AGW_KEK", configured_key_hex.as_str()),
            ("AGW_KEK_FILE", ""),
        ],
    )
    .await;

    let (status, body, raw) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{raw}");
    assert_eq!(body["endpoint_count"], 4);
    assert_eq!(body["loaded_endpoint_count"], 1);

    let skipped = skipped_items(&body);
    let ids: Vec<&str> = skipped
        .iter()
        .map(|item| item["endpoint_id"].as_str().expect("endpoint_id"))
        .collect();
    assert_eq!(ids, vec!["d1", "d2", "d3"]);

    assert_eq!(
        skip_item(&body, "d1")["reason"],
        "credential_decrypt_failed"
    );
    assert_eq!(
        skip_item(&body, "d1")["reason_text"],
        "接入点 d1 的密文解不开（总钥匙不对或密文被改过）：已跳过"
    );
    assert_eq!(
        skip_item(&body, "d2")["reason"],
        "credential_missing_ciphertext"
    );
    assert_eq!(
        skip_item(&body, "d2")["reason_text"],
        "接入点 d2 标成存密文，但库里没有密文（先跑 admin import-credentials 或在界面上录入）：已跳过"
    );
    assert_eq!(skip_item(&body, "d3")["reason"], "credential_env_missing");
    assert_eq!(
        skip_item(&body, "d3")["reason_text"],
        "接入点 d3 的凭证环境变量 AGW_RELOAD_TEST_UNSET 没设或为空：已跳过"
    );

    let snapshot = get_snapshot(&gw, &admin).await;
    let diagnostics: Vec<String> = snapshot["diagnostics"]
        .as_array()
        .expect("diagnostics array")
        .iter()
        .map(|item| item.as_str().expect("diagnostic string").to_string())
        .collect();
    assert_matches_diagnostics(skipped, &diagnostics);

    for forbidden in [
        SECRET,
        sealed.as_str(),
        sealed_key_hex.as_str(),
        configured_key_hex.as_str(),
        gw.upstream_key.as_str(),
    ] {
        assert!(
            !raw.contains(forbidden),
            "重载响应不得包含凭证值、密文或总钥匙：{raw}"
        );
        assert!(
            !snapshot.to_string().contains(forbidden),
            "快照诊断不得包含凭证值、密文或总钥匙"
        );
    }
}

/// AC-1 / AC-2：全部启用接入点被跳过时加载数为 0；`endpoint_count` 仍大于 0，
/// 不触发 #188 的清空确认与 409。
#[tokio::test]
async fn reload_with_all_endpoints_skipped_reports_zero_loaded_without_clearing() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(
        &[ProviderSeed::env("p-missing", "AGW_RELOAD_TEST_UNSET")],
        &[
            EndpointSeed::new("d1", "p-missing", "m1"),
            EndpointSeed::new("d2", "p-missing", "m2"),
        ],
    )
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_RELOAD_TEST_UNSET", ""),
            ("AGW_KEK", ""),
            ("AGW_KEK_FILE", ""),
        ],
    )
    .await;

    let (status, body, raw) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "全部被跳过不是清空，也不该要确认：{raw}");
    assert_eq!(body["endpoint_count"], 2, "被跳过行仍计入 endpoint_count");
    assert_eq!(body["loaded_endpoint_count"], 0);
    let skipped = skipped_items(&body);
    assert_eq!(skipped.len(), 2);
    assert_eq!(
        body["loaded_endpoint_count"].as_u64().expect("loaded") + skipped.len() as u64,
        body["endpoint_count"].as_u64().expect("count"),
        "loaded_endpoint_count = endpoint_count - skipped_endpoints 条数"
    );
    assert!(
        body.get("endpoints_cleared").and_then(Value::as_bool) != Some(true),
        "#188 清空标记不得在只剩被跳过线路时出现：{body}"
    );

    let snapshot = get_snapshot(&gw, &admin).await;
    let diagnostics: Vec<String> = snapshot["diagnostics"]
        .as_array()
        .expect("diagnostics array")
        .iter()
        .map(|item| item.as_str().expect("diagnostic string").to_string())
        .collect();
    assert_matches_diagnostics(skipped, &diagnostics);
}

/// AC-3：没有跳过时 `skipped_endpoints` 为空数组，`loaded_endpoint_count == endpoint_count`。
#[tokio::test]
async fn reload_without_skips_returns_empty_array_and_loaded_equals_total() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry(
        &[ProviderSeed::env("p-ok", "DEEPSEEK_API_KEY")],
        &[
            EndpointSeed::new("d1", "p-ok", "m1"),
            EndpointSeed::new("d2", "p-ok", "m2"),
        ],
    )
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_KEK", ""),
            ("AGW_KEK_FILE", ""),
        ],
    )
    .await;

    let (status, body, raw) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{raw}");
    assert_eq!(body["endpoint_count"], 2);
    assert_eq!(body["loaded_endpoint_count"], 2);
    assert_eq!(body["skipped_endpoints"], json!([]));
    assert_eq!(body["reloaded"], true);

    let snapshot = get_snapshot(&gw, &admin).await;
    assert_eq!(snapshot["diagnostics"], json!([]));
    assert!(!raw.contains(&gw.upstream_key), "响应不得包含凭证值");
}

/// AC-4：部分跳过时重载仍成功、正常接入点照常服务请求、被跳过接入点所在组按
/// 原有「无可用上游」行为处理；哈希、`in_sync`、跳过判定与快照诊断内容不变。
#[tokio::test]
async fn skipped_endpoint_keeps_routing_behavior_and_reload_still_succeeds() {
    const UPSTREAM_BODY: &str = r#"{"id":"msg_reload_skip","type":"message","role":"assistant","model":"m-good","content":[{"type":"text","text":"正常接入点生效"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}"#;

    let (upstream, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(UPSTREAM_BODY, "application/json"))
        .mount(&upstream)
        .await;

    let registry = build_registry(
        &[
            ProviderSeed::env("p-ok", "DEEPSEEK_API_KEY"),
            ProviderSeed::env("p-missing", "AGW_RELOAD_TEST_UNSET"),
        ],
        &[
            EndpointSeed::new("d-good", "p-ok", "m-good").at(&base),
            EndpointSeed::new("d-skip", "p-missing", "m-skip"),
        ],
    )
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_RELOAD_TEST_UNSET", ""),
            ("AGW_KEK", ""),
            ("AGW_KEK_FILE", ""),
        ],
    )
    .await;

    let before = get_snapshot(&gw, &admin).await;
    let expected_text = "接入点 d-skip 的凭证环境变量 AGW_RELOAD_TEST_UNSET 没设或为空：已跳过";
    assert_eq!(before["diagnostics"], json!([expected_text]));
    assert_eq!(before["in_sync"], true);
    assert_eq!(before["endpoint_count"], 2);

    let (status, reloaded, raw) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{raw}");
    assert_eq!(reloaded["reloaded"], true);
    assert_eq!(reloaded["endpoint_count"], 2);
    assert_eq!(reloaded["loaded_endpoint_count"], 1);
    assert_eq!(
        reloaded["content_hash"], before["content_hash"],
        "哈希口径不变"
    );
    let skipped = skipped_items(&reloaded);
    assert_eq!(skipped.len(), 1);
    assert_eq!(
        skip_item(&reloaded, "d-skip")["reason"],
        "credential_env_missing"
    );
    assert_eq!(skip_item(&reloaded, "d-skip")["reason_text"], expected_text);

    let after = get_snapshot(&gw, &admin).await;
    assert_eq!(after["diagnostics"], before["diagnostics"], "诊断内容不变");
    assert_eq!(after["content_hash"], before["content_hash"]);
    assert_eq!(after["in_sync"], true);

    // 正常接入点进入选路表并完成模型请求。
    let chat = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(r#"{"model":"m-good","max_tokens":8,"messages":[{"role":"user","content":"hi"}]}"#)
        .send()
        .await
        .expect("send chat to good group");
    assert_eq!(chat.status().as_u16(), 200, "正常接入点应可服务请求");
    let chat_body: Value = chat.json().await.expect("chat body json");
    assert_eq!(chat_body["content"][0]["text"], "正常接入点生效");
    assert_eq!(
        upstream
            .received_requests()
            .await
            .expect("upstream requests")
            .len(),
        1
    );

    // 被跳过接入点所在组仍保留空候选表：按原有「无可用上游」处理，不出站。
    let skipped_chat = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(r#"{"model":"m-skip","max_tokens":8,"messages":[{"role":"user","content":"hi"}]}"#)
        .send()
        .await
        .expect("send chat to skipped group");
    assert_eq!(
        skipped_chat.status().as_u16(),
        503,
        "被跳过组应按原有「无可用上游」处理"
    );
    assert_eq!(
        upstream
            .received_requests()
            .await
            .expect("upstream requests")
            .len(),
        1,
        "被跳过接入点不得发起上游请求"
    );
}
