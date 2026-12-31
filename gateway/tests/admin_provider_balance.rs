//! M2.6：POST /admin/providers/{id}/balance 的守卫、错误语义、统一信封与零泄露。
//!
//! 复用 tests/admin_provider_models.rs 的子进程夹具：真实网关进程 + 本地 wiremock。
//! 模板余额地址在 `provider-presets.json` 里固定为公网 https；测试夹具按既有
//! `GATEWAY_UPSTREAM_ALLOW_HTTP=1` + loopback 口径把支持模板的地址改写到本地假上游，
//! 生产配置不触发（见 admin.rs 的 `loopback_test_balance_template`）。
mod common;

use common::{chat_client, mock_upstream, random_token, read_log, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::Row;
use std::path::{Path, PathBuf};
use wiremock::matchers::{header, method, path};
use wiremock::{Mock, ResponseTemplate};

// ─── 登记库夹具 ───────────────────────────────────────────────────────────────

struct TempRegistry {
    path: PathBuf,
}

impl Drop for TempRegistry {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

const ENDPOINTS_DDL: &str = "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)";

#[derive(Clone)]
struct ProviderSeed {
    id: String,
    provider_type: Option<String>,
    credential_ref: String,
    mode: Option<String>,
    ciphertext: Option<String>,
    fingerprint: Option<String>,
}

impl ProviderSeed {
    fn env(id: &str, provider_type: Option<&str>, credential_ref: &str) -> Self {
        Self {
            id: id.to_string(),
            provider_type: provider_type.map(str::to_string),
            credential_ref: credential_ref.to_string(),
            mode: None,
            ciphertext: None,
            fingerprint: None,
        }
    }

    fn stored(
        id: &str,
        provider_type: &str,
        ciphertext: Option<&str>,
        fingerprint: Option<&str>,
    ) -> Self {
        Self {
            id: id.to_string(),
            provider_type: Some(provider_type.to_string()),
            credential_ref: "UNUSED_CREDENTIAL_REF".to_string(),
            mode: Some("stored".to_string()),
            ciphertext: ciphertext.map(str::to_string),
            fingerprint: fingerprint.map(str::to_string),
        }
    }

    fn fingerprint(mut self, fingerprint: &str) -> Self {
        self.fingerprint = Some(fingerprint.to_string());
        self
    }
}

async fn open_db(path: &Path) -> sqlx::SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("open registry")
}

fn temp_registry_path(tag: &str) -> PathBuf {
    std::env::temp_dir().join(format!(
        "aigateway-provider-balance-{tag}-{}.db",
        uuid::Uuid::new_v4().simple()
    ))
}

/// 完整 schema（含可选列）：providers 的 type / credential_* / credential_fingerprint。
async fn registry_with(providers: &[ProviderSeed], endpoints: &[(&str, &str)]) -> TempRegistry {
    registry_with_base(providers, endpoints, "http://127.0.0.1:9").await
}

async fn registry_with_base(
    providers: &[ProviderSeed],
    endpoints: &[(&str, &str)],
    base_url: &str,
) -> TempRegistry {
    let path = temp_registry_path("full");
    let pool = open_db(&path).await;
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, type TEXT, credential_mode TEXT, credential_ciphertext TEXT, credential_fingerprint TEXT)",
        ENDPOINTS_DDL,
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("create table");
    }
    for seed in providers {
        sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled, type, credential_mode, credential_ciphertext, credential_fingerprint) VALUES (?1, ?1, ?2, 1, ?3, ?4, ?5, ?6)")
            .bind(&seed.id)
            .bind(&seed.credential_ref)
            .bind(&seed.provider_type)
            .bind(&seed.mode)
            .bind(&seed.ciphertext)
            .bind(&seed.fingerprint)
            .execute(&pool)
            .await
            .expect("seed provider");
    }
    for (endpoint_id, provider_id) in endpoints {
        sqlx::query("INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES (?1, ?2, ?1, 'anthropic_messages', ?1, ?3, 'chat', 10, 1)")
            .bind(endpoint_id)
            .bind(provider_id)
            .bind(base_url)
            .execute(&pool)
            .await
            .expect("seed endpoint");
    }
    pool.close().await;
    TempRegistry { path }
}

/// 旧登记库：providers 只有 id / name / credential_ref / enabled（没有 type 与凭证列）。
async fn legacy_registry_minimal(provider_id: &str, credential_ref: &str) -> TempRegistry {
    let path = temp_registry_path("legacy-minimal");
    let pool = open_db(&path).await;
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
        ENDPOINTS_DDL,
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("create table");
    }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES (?1, ?1, ?2, 1)")
        .bind(provider_id)
        .bind(credential_ref)
        .execute(&pool)
        .await
        .expect("seed provider");
    pool.close().await;
    TempRegistry { path }
}

/// 旧登记库：有 type，但没有 credential_mode / credential_ciphertext / credential_fingerprint。
async fn legacy_registry_type_only(
    provider_id: &str,
    provider_type: &str,
    credential_ref: &str,
) -> TempRegistry {
    let path = temp_registry_path("legacy-type");
    let pool = open_db(&path).await;
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, type TEXT, credential_mode TEXT, credential_ciphertext TEXT)",
        ENDPOINTS_DDL,
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("create table");
    }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES (?1, ?1, ?2, 1, ?3)")
        .bind(provider_id)
        .bind(credential_ref)
        .bind(provider_type)
        .execute(&pool)
        .await
        .expect("seed provider");
    pool.close().await;
    TempRegistry { path }
}

// ─── HTTP 夹具 ────────────────────────────────────────────────────────────────

struct Reply {
    status: u16,
    body: Value,
    raw: String,
    cache_control: String,
    content_type: String,
}

async fn call(gw_base: &str, token: Option<&str>, id: &str, body: Option<&str>) -> Reply {
    let mut req = chat_client()
        .post(format!("{gw_base}/admin/providers/{id}/balance"))
        .header("content-type", "application/json");
    if let Some(token) = token {
        req = req.header("authorization", format!("Bearer {token}"));
    }
    if let Some(body) = body {
        req = req.body(body.to_string());
    }
    let resp = req.send().await.expect("send balance");
    let status = resp.status().as_u16();
    let header = |name: &str| {
        resp.headers()
            .get(name)
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default()
            .to_string()
    };
    let cache_control = header("cache-control");
    let content_type = header("content-type");
    let raw = resp.text().await.unwrap_or_default();
    let body = serde_json::from_str(&raw).unwrap_or(Value::Null);
    Reply {
        status,
        body,
        raw,
        cache_control,
        content_type,
    }
}

async fn admin_get(gw_base: &str, token: &str, path: &str) -> (u16, Value) {
    let resp = chat_client()
        .get(format!("{gw_base}{path}"))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("send admin get");
    let status = resp.status().as_u16();
    let body = resp.json().await.unwrap_or(Value::Null);
    (status, body)
}

async fn spawn_with_registry(
    base: &str,
    registry: &TempRegistry,
    admin: &str,
    extra: &[(&str, &str)],
) -> TestGateway {
    let registry_path = registry.path.to_string_lossy().into_owned();
    let mut env = vec![
        ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
        ("GATEWAY_ADMIN_TOKEN", admin),
    ];
    env.extend_from_slice(extra);
    spawn_gateway(base, &env).await
}

fn deepseek_payload(remaining: &str) -> Value {
    json!({
        "is_available": true,
        "balance_infos": [{
            "currency": "CNY",
            "total_balance": remaining,
            "granted_balance": "0.00",
            "topped_up_balance": remaining
        }]
    })
}

fn is_rfc3339_utc(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.len() != 20 || !value.is_ascii() {
        return false;
    }
    let digit = |index: usize| bytes[index].is_ascii_digit();
    if bytes[4] != b'-'
        || bytes[7] != b'-'
        || bytes[10] != b'T'
        || bytes[13] != b':'
        || bytes[16] != b':'
        || bytes[19] != b'Z'
    {
        return false;
    }
    for range in [0..4, 5..7, 8..10, 11..13, 14..16, 17..19] {
        if !range.into_iter().all(digit) {
            return false;
        }
    }
    let number =
        |start: usize, end: usize| -> u32 { value[start..end].parse::<u32>().unwrap_or(u32::MAX) };
    (1..=12).contains(&number(5, 7))
        && (1..=31).contains(&number(8, 10)) // 只做形状/粗范围检查；测试夹具日期都在月中
        && number(11, 13) < 24
        && number(14, 16) < 60
        && number(17, 19) < 60
}

fn assert_envelope_keys(body: &Value) {
    let object = body.as_object().expect("envelope object");
    assert_eq!(object.len(), 14, "信封字段数固定：{body}");
    for key in [
        "provider_id",
        "preset_id",
        "ok",
        "status",
        "adapter",
        "parser_version",
        "experimental",
        "fetched_at",
        "cached",
        "balance",
        "quota",
        "reason",
        "error",
        "upstream_status",
    ] {
        assert!(object.contains_key(key), "缺字段 {key}: {body}");
    }
}

// 测试用 XChaCha20-Poly1305（与 secret_box::seal 的格式一致：24 字节 nonce 在前 + 密文，十六进制）。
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

fn test_kek() -> ([u8; 32], String) {
    let mut key = [0_u8; 32];
    for (index, byte) in key.iter_mut().enumerate() {
        *byte = index as u8;
    }
    let hex = key.iter().map(|byte| format!("{byte:02x}")).collect();
    (key, hex)
}

// ─── UT-ADMIN-GW-01 / 02 ──────────────────────────────────────────────────────

#[tokio::test]
async fn admin_token_guard_disabled_and_wrong_token() {
    let (_server, base) = mock_upstream().await;
    let disabled = spawn_gateway(&base, &[]).await;
    let reply = call(&disabled.base, Some(&random_token()), "p1", None).await;
    assert_eq!(reply.status, 404);
    assert_eq!(reply.body["error"], "admin_surface_disabled");
    assert_eq!(reply.cache_control, "no-store");

    let registry = registry_with(
        &[ProviderSeed::env("p1", Some("deepseek"), "BALANCE_ENV_KEY")],
        &[],
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(&base, &registry, &admin, &[]).await;

    let wrong = call(&gw.base, Some(&random_token()), "p1", None).await;
    assert_eq!(wrong.status, 401);
    assert_eq!(wrong.cache_control, "no-store");
    assert!(
        wrong.raw.contains("authentication_error"),
        "401 沿用管理鉴权错误体：{}",
        wrong.raw
    );
    assert!(!wrong.raw.contains("admin_surface_disabled"));

    let missing = call(&gw.base, None, "p1", None).await;
    assert_eq!(missing.status, 401);
}

// ─── UT-ADMIN-GW-03 / 04 ──────────────────────────────────────────────────────

#[tokio::test]
async fn registry_and_provider_lookup_errors() {
    let (_server, base) = mock_upstream().await;
    let admin = random_token();

    let without_registry = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let reply = call(&without_registry.base, Some(&admin), "p1", None).await;
    assert_eq!(reply.status, 404);
    assert_eq!(reply.body["error"], "registry_not_configured");
    assert_eq!(reply.cache_control, "no-store");

    let registry = registry_with(
        &[ProviderSeed::env(
            "known",
            Some("deepseek"),
            "BALANCE_ENV_KEY",
        )],
        &[],
    )
    .await;
    let gw = spawn_with_registry(&base, &registry, &admin, &[]).await;

    let absent = call(&gw.base, Some(&admin), "absent", None).await;
    assert_eq!(absent.status, 404);
    assert_eq!(absent.body["error"], "provider_not_found");
    assert_eq!(absent.cache_control, "no-store");

    std::fs::remove_file(&registry.path).expect("remove registry file");
    let unreadable = call(&gw.base, Some(&admin), "known", None).await;
    assert_eq!(unreadable.status, 503);
    assert_eq!(unreadable.body["error"], "registry_unreadable");
    assert_eq!(unreadable.cache_control, "no-store");
}

// ─── UT-ADMIN-GW-05 ───────────────────────────────────────────────────────────

#[tokio::test]
async fn unsupported_templates_return_200_without_upstream_calls() {
    let (up, base) = mock_upstream().await;
    let registry = registry_with(
        &[
            ProviderSeed::env("no-type", None, "BALANCE_MISSING_ENV"),
            ProviderSeed::env("blank-type", Some("   "), "BALANCE_MISSING_ENV"),
            ProviderSeed::env(
                "unknown-preset",
                Some("does-not-exist"),
                "BALANCE_MISSING_ENV",
            ),
            ProviderSeed::env("openai-1", Some("openai"), "BALANCE_MISSING_ENV"),
            ProviderSeed::env("custom-1", Some("custom"), "BALANCE_MISSING_ENV"),
            ProviderSeed::env("dashscope-1", Some("dashscope"), "BALANCE_MISSING_ENV"),
        ],
        &[],
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(&base, &registry, &admin, &[]).await;

    for (id, preset, reason) in [
        ("no-type", Value::Null, "unknown_preset"),
        ("blank-type", Value::Null, "unknown_preset"),
        ("unknown-preset", json!("does-not-exist"), "unknown_preset"),
        ("openai-1", json!("openai"), "requires_admin_key"),
        ("custom-1", json!("custom"), "custom_required"),
        (
            "dashscope-1",
            json!("dashscope"),
            "requires_cloud_credentials",
        ),
    ] {
        let reply = call(&gw.base, Some(&admin), id, None).await;
        assert_eq!(reply.status, 200, "{id}: {}", reply.raw);
        assert_eq!(reply.cache_control, "no-store", "{id}");
        assert_eq!(reply.content_type, "application/json", "{id}");
        assert_envelope_keys(&reply.body);
        let body = &reply.body;
        assert_eq!(body["provider_id"], id, "{id}");
        assert_eq!(body["preset_id"], preset, "{id}");
        assert_eq!(body["ok"], true, "{id}");
        assert_eq!(body["status"], "unsupported", "{id}");
        assert_eq!(body["adapter"], Value::Null, "{id}");
        assert_eq!(body["parser_version"], Value::Null, "{id}");
        assert_eq!(body["experimental"], false, "{id}");
        assert_eq!(body["fetched_at"], Value::Null, "{id}");
        assert_eq!(body["cached"], false, "{id}");
        assert_eq!(body["balance"], json!({"items": []}), "{id}");
        assert_eq!(body["quota"], json!({"pools": []}), "{id}");
        assert_eq!(body["reason"], reason, "{id}");
        assert_eq!(body["error"], Value::Null, "{id}");
        assert_eq!(body["upstream_status"], Value::Null, "{id}");
        assert!(!reply.raw.contains("BALANCE_MISSING_ENV"), "{id}");
    }
    let requests = up.received_requests().await.unwrap_or_default();
    assert!(
        requests.is_empty(),
        "不支持的模板不得出站，实际收到 {} 个请求",
        requests.len()
    );
}

// ─── UT-ADMIN-GW-06 ───────────────────────────────────────────────────────────

#[tokio::test]
async fn missing_and_unopenable_credentials_return_409() {
    let (up, base) = mock_upstream().await;
    let registry = registry_with(
        &[
            ProviderSeed::env("env-missing", Some("deepseek"), "BALANCE_MISSING_ENV"),
            ProviderSeed::stored("stored-empty", "deepseek", None, None),
            ProviderSeed::stored("stored-bad", "deepseek", Some("deadbeef"), None),
        ],
        &[],
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(&base, &registry, &admin, &[]).await;

    for id in ["env-missing", "stored-empty", "stored-bad"] {
        let reply = call(&gw.base, Some(&admin), id, None).await;
        assert_eq!(reply.status, 409, "{id}: {}", reply.raw);
        assert_eq!(reply.body["error"], "credential_unavailable", "{id}");
        assert!(reply.body.get("status").is_none(), "{id}: 不带上游状态");
        assert_eq!(reply.cache_control, "no-store", "{id}");
        assert!(!reply.raw.contains("BALANCE_MISSING_ENV"), "{id}");
        assert!(!reply.raw.contains("deadbeef"), "{id}");
        assert!(!reply.raw.contains("UNUSED_CREDENTIAL_REF"), "{id}");
    }
    let requests = up.received_requests().await.unwrap_or_default();
    assert!(requests.is_empty(), "缺凭证不得出站");
}

#[tokio::test]
async fn stored_credentials_decrypt_and_tampered_ciphertext_is_rejected() {
    const SECRET: &str = "sk-balance-stored-secret-7f3a";
    let (key, kek) = test_kek();
    let sealed = seal_for_test(&key, [9_u8; 24], SECRET);
    let tampered = "deadbeef";

    let (up, base) = mock_upstream().await;
    Mock::given(method("GET"))
        .and(path("/user/balance"))
        .and(header("authorization", format!("Bearer {SECRET}")))
        .respond_with(ResponseTemplate::new(200).set_body_json(deepseek_payload("42.00")))
        .expect(1)
        .mount(&up)
        .await;

    let registry = registry_with(
        &[
            ProviderSeed::stored("stored-ok", "deepseek", Some(&sealed), Some("fp-sealed-1")),
            ProviderSeed::stored("stored-tampered", "deepseek", Some(tampered), Some("fp-2")),
        ],
        &[],
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(&base, &registry, &admin, &[("AGW_KEK", kek.as_str())]).await;

    let ok = call(&gw.base, Some(&admin), "stored-ok", None).await;
    assert_eq!(ok.status, 200, "{}", ok.raw);
    assert_envelope_keys(&ok.body);
    assert_eq!(ok.body["status"], "ok");
    assert_eq!(ok.body["balance"]["items"][0]["remaining"], "42.00");
    assert!(!ok.raw.contains(SECRET), "响应不得含解密后的密钥");
    assert!(!ok.raw.contains(&sealed), "响应不得含存储密文");
    assert!(!ok.raw.contains("api.deepseek.com"));

    let bad = call(&gw.base, Some(&admin), "stored-tampered", None).await;
    assert_eq!(bad.status, 409, "{}", bad.raw);
    assert_eq!(bad.body["error"], "credential_unavailable");
    assert!(!bad.raw.contains(tampered));
    assert!(!bad.raw.contains(SECRET));
    assert_eq!(up.received_requests().await.unwrap().len(), 1);
}

// ─── UT-ADMIN-GW-07 ───────────────────────────────────────────────────────────

#[tokio::test]
async fn successful_balance_query_returns_envelope_and_uses_cache_and_refresh() {
    const KEY: &str = "sk-balance-success-secret-0123456789abcdef";
    let (up, base) = mock_upstream().await;
    Mock::given(method("GET"))
        .and(path("/user/balance"))
        .and(header("authorization", format!("Bearer {KEY}")))
        .and(header("accept", "application/json"))
        .respond_with(ResponseTemplate::new(200).set_body_json(deepseek_payload("12.34")))
        .expect(3)
        .mount(&up)
        .await;

    let registry = registry_with(
        &[
            ProviderSeed::env("deepseek-ok", Some("deepseek"), "BALANCE_OK_KEY")
                .fingerprint("fp-1"),
        ],
        &[],
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(&base, &registry, &admin, &[("BALANCE_OK_KEY", KEY)]).await;

    let first = call(&gw.base, Some(&admin), "deepseek-ok", None).await;
    assert_eq!(first.status, 200, "{}", first.raw);
    assert_eq!(first.cache_control, "no-store");
    assert_eq!(first.content_type, "application/json");
    assert_envelope_keys(&first.body);
    let body = &first.body;
    assert_eq!(body["provider_id"], "deepseek-ok");
    assert_eq!(body["preset_id"], "deepseek");
    assert_eq!(body["ok"], true);
    assert_eq!(body["status"], "ok");
    assert_eq!(body["adapter"], "deepseek_balance");
    assert_eq!(body["parser_version"], 1);
    assert_eq!(body["experimental"], false);
    assert!(
        is_rfc3339_utc(body["fetched_at"].as_str().unwrap_or_default()),
        "fetched_at 应是 RFC3339 UTC：{}",
        body["fetched_at"]
    );
    assert_eq!(body["cached"], false);
    assert_eq!(body["reason"], Value::Null);
    assert_eq!(body["error"], Value::Null);
    assert_eq!(body["upstream_status"], Value::Null);
    assert_eq!(body["quota"], json!({"pools": []}));

    let items = body["balance"]["items"].as_array().expect("balance items");
    assert_eq!(items.len(), 1);
    let item = &items[0];
    assert_eq!(item["type"], "wallet");
    assert_eq!(item["currency"], "CNY");
    assert_eq!(item["remaining"], "12.34");
    assert_eq!(item["total"], "12.34");
    assert_eq!(item["granted"], "0.00");
    assert_eq!(item["topped_up"], "12.34");
    assert_eq!(item["unlimited"], false);
    assert_eq!(item["available"], true);
    assert_eq!(item["components"], json!([]));

    assert!(!first.raw.contains(KEY));
    assert!(!first.raw.contains("sk-"));
    assert!(!first.raw.contains("api.deepseek.com"));
    assert!(!first.raw.contains(&base));
    assert!(!first.raw.contains("http://"));
    assert!(!first.raw.contains("https://"));

    // TTL 内再查：命中缓存，不再出站。
    let second = call(&gw.base, Some(&admin), "deepseek-ok", Some("   ")).await;
    assert_eq!(second.status, 200);
    assert_eq!(second.body["cached"], true);
    assert_eq!(second.body["fetched_at"], body["fetched_at"]);
    assert_eq!(up.received_requests().await.unwrap().len(), 1);

    // refresh=true 绕过缓存；未知字段忽略，不得改写 URL / 凭证。
    let third = call(
        &gw.base,
        Some(&admin),
        "deepseek-ok",
        Some(
            r#"{"refresh":true,"url":"http://198.51.100.7/evil","credential":"sk-injected","headers":{"x":"y"}}"#,
        ),
    )
    .await;
    assert_eq!(third.status, 200, "{}", third.raw);
    assert_eq!(third.body["cached"], false);
    assert_eq!(up.received_requests().await.unwrap().len(), 2);
    let requests = up.received_requests().await.unwrap();
    for request in &requests {
        assert_eq!(request.url.path(), "/user/balance");
        let auth = request
            .headers
            .get("authorization")
            .and_then(|value| value.to_str().ok());
        assert_eq!(auth, Some(format!("Bearer {KEY}").as_str()));
    }

    // 刷新后的结果重新进入缓存。
    let fourth = call(&gw.base, Some(&admin), "deepseek-ok", Some("{}")).await;
    assert_eq!(fourth.status, 200);
    assert_eq!(fourth.body["cached"], true);
    assert_eq!(up.received_requests().await.unwrap().len(), 2);

    // credential_fingerprint 变化会换缓存键：库里的指纹被真正读到并传给了 balance 模块。
    let pool = open_db(&registry.path).await;
    sqlx::query("UPDATE providers SET credential_fingerprint = 'fp-2' WHERE id = 'deepseek-ok'")
        .execute(&pool)
        .await
        .expect("rotate fingerprint");
    pool.close().await;
    let fifth = call(&gw.base, Some(&admin), "deepseek-ok", None).await;
    assert_eq!(fifth.status, 200, "{}", fifth.raw);
    assert_eq!(fifth.body["cached"], false);
    assert_eq!(up.received_requests().await.unwrap().len(), 3);
}

// ─── UT-ADMIN-GW-08 ───────────────────────────────────────────────────────────

#[tokio::test]
async fn invalid_request_body_returns_422() {
    let (up, base) = mock_upstream().await;
    let registry = registry_with(
        &[ProviderSeed::env(
            "deepseek-ok",
            Some("deepseek"),
            "BALANCE_OK_KEY",
        )],
        &[],
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(
        &base,
        &registry,
        &admin,
        &[("BALANCE_OK_KEY", "sk-balance-never-sent")],
    )
    .await;

    for bad in [
        "not json",
        "{\"refresh\":\"yes\"}",
        "{\"refresh\":null}",
        "{\"refresh\":1}",
        "[]",
        "null",
        "\"true\"",
        "{\"refresh\":true",
    ] {
        let reply = call(&gw.base, Some(&admin), "deepseek-ok", Some(bad)).await;
        assert_eq!(reply.status, 422, "body={bad} raw={}", reply.raw);
        assert_eq!(reply.body["error"], "invalid_request", "body={bad}");
        assert_eq!(reply.cache_control, "no-store", "body={bad}");
        assert_eq!(reply.content_type, "application/json", "body={bad}");
        assert!(!reply.raw.contains("sk-balance-never-sent"));
    }
    let requests = up.received_requests().await.unwrap_or_default();
    assert!(requests.is_empty(), "非法请求体不得触发出站");
}

// ─── UT-ADMIN-GW-09 ───────────────────────────────────────────────────────────

#[tokio::test]
async fn errors_do_not_leak_secrets_hosts_or_upstream_body() {
    const KEY: &str = "sk-balance-leak-secret-abcdef012345";
    const CIPHER: &str = "c0dec0dec0dec0dec0dec0dec0dec0de";
    const RAW_ERROR_MARKER: &str = "RAW-UPSTREAM-ERROR-MARKER-9f8e";

    let (up, base) = mock_upstream().await;
    Mock::given(method("GET"))
        .and(path("/user/balance"))
        .and(header("authorization", format!("Bearer {KEY}")))
        .respond_with(ResponseTemplate::new(500).set_body_raw(
            format!(
                r#"{{"error":"{RAW_ERROR_MARKER}","secret":"{KEY}","host":"api.deepseek.com","url":"{base}/user/balance"}}"#
            )
            .into_bytes(),
            "application/json",
        ))
        .expect(1)
        .mount(&up)
        .await;

    let registry = registry_with(
        &[
            ProviderSeed::env("p-leak", Some("deepseek"), "BALANCE_LEAK_KEY"),
            ProviderSeed::stored("p-cipher", "deepseek", Some(CIPHER), Some("fp-cipher")),
        ],
        &[],
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(&base, &registry, &admin, &[("BALANCE_LEAK_KEY", KEY)]).await;

    let upstream_error = call(&gw.base, Some(&admin), "p-leak", None).await;
    assert_eq!(upstream_error.status, 502, "{}", upstream_error.raw);
    assert_eq!(upstream_error.body["error"], "balance_http_error");
    assert_eq!(upstream_error.body["status"], 500);
    assert_eq!(upstream_error.cache_control, "no-store");
    for banned in [
        KEY,
        "sk-",
        RAW_ERROR_MARKER,
        "api.deepseek.com",
        base.as_str(),
        "/user/balance",
        "http://",
        "https://",
    ] {
        assert!(
            !upstream_error.raw.contains(banned),
            "响应不得含 {banned:?}：{}",
            upstream_error.raw
        );
    }

    let bad_cipher = call(&gw.base, Some(&admin), "p-cipher", None).await;
    assert_eq!(bad_cipher.status, 409);
    assert_eq!(bad_cipher.body["error"], "credential_unavailable");
    assert!(!bad_cipher.raw.contains(CIPHER));
    assert!(!bad_cipher.raw.contains("fp-cipher"));

    let log = read_log(&gw).await;
    for banned in [
        KEY,
        CIPHER,
        "fp-cipher",
        RAW_ERROR_MARKER,
        "api.deepseek.com",
        "sk-",
    ] {
        assert!(!log.contains(banned), "日志不得含 {banned:?}");
    }
}

// ─── UT-ADMIN-GW-10 ───────────────────────────────────────────────────────────

async fn provider_state(path: &Path, id: &str) -> Value {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("open registry read-only");
    let row = sqlx::query("SELECT enabled, type, credential_ref, credential_mode, credential_ciphertext, credential_fingerprint FROM providers WHERE id = ?1")
        .bind(id)
        .fetch_one(&pool)
        .await
        .expect("read provider row");
    let value = json!({
        "enabled": row.get::<i64, _>("enabled"),
        "type": row.try_get::<Option<String>, _>("type").ok().flatten(),
        "credential_ref": row.try_get::<String, _>("credential_ref").ok(),
        "credential_mode": row.try_get::<Option<String>, _>("credential_mode").ok().flatten(),
        "credential_ciphertext": row.try_get::<Option<String>, _>("credential_ciphertext").ok().flatten(),
        "credential_fingerprint": row.try_get::<Option<String>, _>("credential_fingerprint").ok().flatten(),
    });
    pool.close().await;
    value
}

#[tokio::test]
async fn failure_leaves_circuit_usage_and_enabled_state_unchanged() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("GET"))
        .and(path("/user/balance"))
        .respond_with(ResponseTemplate::new(503))
        .expect(1)
        .mount(&up)
        .await;

    let registry = registry_with(
        &[ProviderSeed::env(
            "p-fail",
            Some("deepseek"),
            "BALANCE_FAIL_KEY",
        )],
        &[("e-fail", "p-fail")],
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(
        &base,
        &registry,
        &admin,
        &[("BALANCE_FAIL_KEY", "sk-balance-fail-key")],
    )
    .await;

    let (status, circuits_before) = admin_get(&gw.base, &admin, "/admin/circuits").await;
    assert_eq!(status, 200);
    let circuits_before = &circuits_before;
    let entry = circuits_before["circuits"]
        .as_array()
        .expect("circuits")
        .iter()
        .find(|item| item["key"] == "e-fail")
        .expect("e-fail 应在熔断表里")
        .clone();
    assert_eq!(entry["state"], "closed");
    assert_eq!(entry["consecutive_failures"], 0);

    let (status, usage_before) = admin_get(&gw.base, &admin, "/admin/usage-health").await;
    assert_eq!(status, 200);
    let db_before = provider_state(&registry.path, "p-fail").await;
    assert_eq!(db_before["enabled"], 1);

    let failed = call(&gw.base, Some(&admin), "p-fail", None).await;
    assert_eq!(failed.status, 502, "{}", failed.raw);
    assert_eq!(failed.body["error"], "balance_http_error");
    assert_eq!(failed.body["status"], 503);

    let (status, circuits_after) = admin_get(&gw.base, &admin, "/admin/circuits").await;
    assert_eq!(status, 200);
    assert_eq!(circuits_after["circuits"], circuits_before["circuits"]);
    assert_eq!(circuits_after["config"], circuits_before["config"]);

    let (status, usage_after) = admin_get(&gw.base, &admin, "/admin/usage-health").await;
    assert_eq!(status, 200);
    assert_eq!(usage_after, usage_before, "余额查询失败不得改变用量状态");

    let db_after = provider_state(&registry.path, "p-fail").await;
    assert_eq!(db_after, db_before, "余额查询失败不得改接入方启停 / 凭证");

    let log = read_log(&gw).await;
    assert!(!log.contains("usage_fact"), "余额查询不产生用量事件");
}

// ─── UT-ADMIN-GW-11 ───────────────────────────────────────────────────────────

#[tokio::test]
async fn quota_response_returns_pools_with_valid_timestamps() {
    const KEY: &str = "raw-zhipu-balance-key";
    let (up, base) = mock_upstream().await;
    Mock::given(method("GET"))
        .and(path("/api/monitor/usage/quota/limit"))
        .and(header("authorization", KEY))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "success": true,
            "msg": "ok",
            "data": {"limits": [
                {"type": "TOKENS_LIMIT", "unit": 3, "percentage": 30, "nextResetTime": 1_766_500_000_000_i64},
                {"type": "TOKENS_LIMIT", "unit": 6, "percentage": 60, "nextResetTime": 1_767_000_000_000_i64}
            ]}
        })))
        .expect(1)
        .mount(&up)
        .await;

    let registry = registry_with(
        &[ProviderSeed::env(
            "zhipu-coding-1",
            Some("zhipu-coding"),
            "BALANCE_ZHIPU_KEY",
        )],
        &[],
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(&base, &registry, &admin, &[("BALANCE_ZHIPU_KEY", KEY)]).await;

    let reply = call(&gw.base, Some(&admin), "zhipu-coding-1", None).await;
    assert_eq!(reply.status, 200, "{}", reply.raw);
    assert_eq!(reply.cache_control, "no-store");
    assert_envelope_keys(&reply.body);
    let body = &reply.body;
    assert_eq!(body["provider_id"], "zhipu-coding-1");
    assert_eq!(body["preset_id"], "zhipu-coding");
    assert_eq!(body["ok"], true);
    assert_eq!(body["status"], "ok");
    assert_eq!(body["adapter"], "zhipu_coding_quota");
    assert_eq!(body["parser_version"], 1);
    assert_eq!(body["experimental"], true);
    assert!(is_rfc3339_utc(
        body["fetched_at"].as_str().unwrap_or_default()
    ));
    assert_eq!(body["balance"], json!({"items": []}));

    let pools = body["quota"]["pools"].as_array().expect("quota pools");
    assert_eq!(pools.len(), 2);
    let five = &pools[0];
    assert_eq!(five["id"], "tokens_5h");
    assert_eq!(five["window"], "5h");
    assert_eq!(five["unit"], "%");
    assert_eq!(five["limit"], 100);
    assert_eq!(five["used"], 30.0);
    assert_eq!(five["remaining"], 70.0);
    assert_eq!(five["unlimited"], false);
    assert_eq!(five["state"], "active");
    assert!(is_rfc3339_utc(
        five["reset_at"].as_str().unwrap_or_default()
    ));
    let week = &pools[1];
    assert_eq!(week["id"], "tokens_week");
    assert_eq!(week["window"], "week");
    assert_eq!(week["used"], 60.0);
    assert_eq!(week["remaining"], 40.0);
    assert!(is_rfc3339_utc(
        week["reset_at"].as_str().unwrap_or_default()
    ));
    assert!(!reply.raw.contains(KEY));
}

// ─── 上游错误映射 ─────────────────────────────────────────────────────────────

#[tokio::test]
async fn upstream_failures_map_to_stable_errors() {
    const KEY_500: &str = "sk-balance-500";
    const KEY_302: &str = "sk-balance-302";
    const KEY_BAD: &str = "sk-balance-badjson";
    const KEY_BIG: &str = "sk-balance-big";
    let (up, base) = mock_upstream().await;

    Mock::given(method("GET"))
        .and(path("/user/balance"))
        .and(header("authorization", format!("Bearer {KEY_500}")))
        .respond_with(ResponseTemplate::new(500).set_body_string("upstream boom"))
        .expect(1)
        .mount(&up)
        .await;
    Mock::given(method("GET"))
        .and(path("/user/balance"))
        .and(header("authorization", format!("Bearer {KEY_302}")))
        .respond_with(
            ResponseTemplate::new(302)
                .insert_header("location", "https://example.invalid/redirect"),
        )
        .expect(1)
        .mount(&up)
        .await;
    Mock::given(method("GET"))
        .and(path("/user/balance"))
        .and(header("authorization", format!("Bearer {KEY_BAD}")))
        .respond_with(ResponseTemplate::new(200).set_body_string("not json"))
        .expect(1)
        .mount(&up)
        .await;
    Mock::given(method("GET"))
        .and(path("/user/balance"))
        .and(header("authorization", format!("Bearer {KEY_BIG}")))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(vec![b'x'; 70_000], "application/json"),
        )
        .expect(1)
        .mount(&up)
        .await;

    let registry = registry_with(
        &[
            ProviderSeed::env("p-500", Some("deepseek"), "BALANCE_500_KEY"),
            ProviderSeed::env("p-302", Some("deepseek"), "BALANCE_302_KEY"),
            ProviderSeed::env("p-bad", Some("deepseek"), "BALANCE_BAD_KEY"),
            ProviderSeed::env("p-big", Some("deepseek"), "BALANCE_BIG_KEY"),
        ],
        &[],
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(
        &base,
        &registry,
        &admin,
        &[
            ("BALANCE_500_KEY", KEY_500),
            ("BALANCE_302_KEY", KEY_302),
            ("BALANCE_BAD_KEY", KEY_BAD),
            ("BALANCE_BIG_KEY", KEY_BIG),
        ],
    )
    .await;

    for (id, code, upstream_status, key) in [
        ("p-500", "balance_http_error", Some(500), KEY_500),
        ("p-302", "balance_http_error", Some(302), KEY_302),
        ("p-bad", "balance_invalid_json", None, KEY_BAD),
        ("p-big", "balance_response_too_large", None, KEY_BIG),
    ] {
        let reply = call(&gw.base, Some(&admin), id, None).await;
        assert_eq!(reply.status, 502, "{id}: {}", reply.raw);
        assert_eq!(reply.cache_control, "no-store", "{id}");
        assert_eq!(reply.body["error"], code, "{id}: {}", reply.raw);
        match upstream_status {
            Some(status) => assert_eq!(reply.body["status"], status, "{id}"),
            None => assert!(reply.body.get("status").is_none(), "{id}"),
        }
        assert!(!reply.raw.contains(key), "{id}");
        assert!(!reply.raw.contains("upstream boom"), "{id}");
        assert!(!reply.raw.contains("api.deepseek.com"), "{id}");
    }
}

#[tokio::test]
async fn unreachable_upstream_maps_to_502_balance_unreachable() {
    let admin = random_token();
    let registry = registry_with(
        &[ProviderSeed::env(
            "p-unreachable",
            Some("deepseek"),
            "BALANCE_UNREACHABLE_KEY",
        )],
        &[],
    )
    .await;
    let gw = spawn_with_registry(
        "http://127.0.0.1:9",
        &registry,
        &admin,
        &[("BALANCE_UNREACHABLE_KEY", "sk-balance-unreachable-secret")],
    )
    .await;

    let reply = call(&gw.base, Some(&admin), "p-unreachable", None).await;
    assert_eq!(reply.status, 502, "{}", reply.raw);
    assert_eq!(reply.body["error"], "balance_unreachable");
    assert!(reply.body.get("status").is_none());
    assert_eq!(reply.cache_control, "no-store");
    assert!(!reply.raw.contains("sk-balance-unreachable-secret"));
    assert!(!reply.raw.contains("127.0.0.1"));
}

// ─── 旧登记库缺列兼容 ─────────────────────────────────────────────────────────

#[tokio::test]
async fn legacy_registry_missing_optional_columns_is_tolerated() {
    let (up, base) = mock_upstream().await;
    let admin = random_token();

    // 1) 最老的 providers 表：没有 type 与任何凭证列 → 模板键为空，按 unknown_preset 正常语义。
    let minimal = legacy_registry_minimal("old-no-type", "BALANCE_LEGACY_KEY").await;
    let gw = spawn_with_registry(&base, &minimal, &admin, &[]).await;
    let reply = call(&gw.base, Some(&admin), "old-no-type", None).await;
    assert_eq!(reply.status, 200, "{}", reply.raw);
    assert_envelope_keys(&reply.body);
    assert_eq!(reply.body["status"], "unsupported");
    assert_eq!(reply.body["reason"], "unknown_preset");
    assert_eq!(reply.body["preset_id"], Value::Null);

    // 同一旧库上的 provider_models 行为不受影响（缺 type 仍是 models_url_missing）。
    let models = chat_client()
        .post(format!("{}/admin/providers/old-no-type/models", gw.base))
        .header("authorization", format!("Bearer {admin}"))
        .send()
        .await
        .expect("send models");
    assert_eq!(models.status().as_u16(), 422);
    let models_body: Value = models.json().await.unwrap_or(Value::Null);
    assert_eq!(models_body["error"], "models_url_missing");

    // 2) 有 type 与凭证列，但缺 credential_fingerprint 列 → 按环境变量取凭证，指纹为 None。
    const KEY: &str = "sk-balance-legacy-secret";
    Mock::given(method("GET"))
        .and(path("/user/balance"))
        .and(header("authorization", format!("Bearer {KEY}")))
        .respond_with(ResponseTemplate::new(200).set_body_json(deepseek_payload("7.77")))
        .expect(1)
        .mount(&up)
        .await;
    let typed = legacy_registry_type_only("old-deepseek", "deepseek", "BALANCE_LEGACY_KEY").await;
    let gw2 = spawn_with_registry(&base, &typed, &admin, &[("BALANCE_LEGACY_KEY", KEY)]).await;
    let reply = call(&gw2.base, Some(&admin), "old-deepseek", None).await;
    assert_eq!(reply.status, 200, "{}", reply.raw);
    assert_eq!(reply.body["status"], "ok");
    assert_eq!(reply.body["balance"]["items"][0]["remaining"], "7.77");
    let cached = call(&gw2.base, Some(&admin), "old-deepseek", None).await;
    assert_eq!(cached.status, 200);
    assert_eq!(cached.body["cached"], true);
    assert_eq!(up.received_requests().await.unwrap().len(), 1);
}

// ─── #189 验收补强：异常隔离与旧登记库不影响推理 ───────────────────────────────

#[tokio::test]
async fn acceptance_balance_failure_and_unsupported_template_leave_inference_untouched() {
    const KEY: &str = "sk-balance-189-secret";
    let (up, base) = mock_upstream().await;
    Mock::given(method("GET"))
        .and(path("/user/balance"))
        .and(header("authorization", format!("Bearer {KEY}")))
        .respond_with(ResponseTemplate::new(503))
        .expect(1)
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": "msg_189",
            "type": "message",
            "role": "assistant",
            "model": "e-chat",
            "content": [{"type": "text", "text": "推理正常"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 2, "output_tokens": 2}
        })))
        .expect(1)
        .mount(&up)
        .await;

    let registry = registry_with_base(
        &[
            ProviderSeed::env("p-fail", Some("deepseek"), "BALANCE_189_KEY"),
            ProviderSeed::env("p-openai", Some("openai"), "BALANCE_189_KEY"),
        ],
        &[("e-chat", "p-fail")],
        &base,
    )
    .await;
    let admin = random_token();
    let gw = spawn_with_registry(&base, &registry, &admin, &[("BALANCE_189_KEY", KEY)]).await;

    let (status, circuits_before) = admin_get(&gw.base, &admin, "/admin/circuits").await;
    assert_eq!(status, 200);
    let (status, usage_before) = admin_get(&gw.base, &admin, "/admin/usage-health").await;
    assert_eq!(status, 200);
    let state_before = provider_state(&registry.path, "p-fail").await;

    let failed = call(&gw.base, Some(&admin), "p-fail", None).await;
    assert_eq!(failed.status, 502, "{}", failed.raw);
    assert_eq!(failed.body["error"], "balance_http_error");
    assert_eq!(failed.body["status"], 503);

    let unsupported = call(&gw.base, Some(&admin), "p-openai", None).await;
    assert_eq!(unsupported.status, 200, "{}", unsupported.raw);
    assert_eq!(unsupported.body["status"], "unsupported");
    assert_eq!(unsupported.body["reason"], "requires_admin_key");
    let after_balance = up.received_requests().await.unwrap_or_default();
    assert_eq!(after_balance.len(), 1, "不支持的模板不得出站");
    assert_eq!(after_balance[0].url.path(), "/user/balance");

    let (status, circuits_after) = admin_get(&gw.base, &admin, "/admin/circuits").await;
    assert_eq!(status, 200);
    assert_eq!(circuits_after["circuits"], circuits_before["circuits"]);
    assert_eq!(circuits_after["config"], circuits_before["config"]);
    let (status, usage_after) = admin_get(&gw.base, &admin, "/admin/usage-health").await;
    assert_eq!(status, 200);
    assert_eq!(usage_after, usage_before, "余额失败不得改变用量状态");
    assert_eq!(provider_state(&registry.path, "p-fail").await, state_before);

    let infer = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(r#"{"model":"e-chat","max_tokens":8,"messages":[{"role":"user","content":"ping"}]}"#)
        .send()
        .await
        .expect("send inference");
    assert_eq!(
        infer.status().as_u16(),
        200,
        "余额失败与不支持模板不得影响正常推理与路由"
    );
    let inferred: Value = infer.json().await.expect("inference response json");
    assert_eq!(inferred["content"][0]["text"], json!("推理正常"));

    let requests = up.received_requests().await.unwrap_or_default();
    assert_eq!(
        requests
            .iter()
            .map(|request| request.url.path().to_string())
            .collect::<Vec<_>>(),
        vec!["/user/balance".to_string(), "/v1/messages".to_string()]
    );

    let (status, circuits_final) = admin_get(&gw.base, &admin, "/admin/circuits").await;
    assert_eq!(status, 200);
    assert_eq!(
        circuits_final["circuits"], circuits_before["circuits"],
        "成功推理不改变熔断快照"
    );
    assert_eq!(provider_state(&registry.path, "p-fail").await, state_before);
}

#[tokio::test]
async fn acceptance_old_registry_without_type_column_keeps_inference_working() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": "msg_old",
            "type": "message",
            "role": "assistant",
            "model": "old-chat",
            "content": [{"type": "text", "text": "旧库推理正常"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 2, "output_tokens": 2}
        })))
        .expect(1)
        .mount(&up)
        .await;

    let legacy = legacy_registry_minimal("old-no-type", "DEEPSEEK_API_KEY").await;
    let pool = open_db(&legacy.path).await;
    sqlx::query("INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('e-old', 'old-no-type', 'old-chat', 'anthropic_messages', 'old-chat', ?1, 'chat', 10, 1)")
        .bind(&base)
        .execute(&pool)
        .await
        .expect("seed legacy endpoint");
    pool.close().await;

    let admin = random_token();
    let gw = spawn_with_registry(&base, &legacy, &admin, &[]).await;

    let balance = call(&gw.base, Some(&admin), "old-no-type", None).await;
    assert_eq!(balance.status, 200, "{}", balance.raw);
    assert_eq!(balance.body["status"], "unsupported");
    assert_eq!(balance.body["reason"], "unknown_preset");
    assert_eq!(balance.body["preset_id"], Value::Null);
    assert_eq!(balance.body["balance"], json!({"items": []}));

    let infer = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(
            r#"{"model":"old-chat","max_tokens":8,"messages":[{"role":"user","content":"ping"}]}"#,
        )
        .send()
        .await
        .expect("send inference");
    assert_eq!(
        infer.status().as_u16(),
        200,
        "旧登记库缺 type 列不得影响推理路由"
    );
    let inferred: Value = infer.json().await.expect("inference response json");
    assert_eq!(inferred["content"][0]["text"], json!("旧库推理正常"));

    let requests = up.received_requests().await.unwrap_or_default();
    assert_eq!(requests.len(), 1, "旧登记库不支持余额时不得出站查余额");
    assert_eq!(requests[0].url.path(), "/v1/messages");
}
