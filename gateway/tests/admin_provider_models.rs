//! M2.5：POST /admin/providers/{id}/models 的守卫与本地错误路径。
//! 成功拉取在 admin.rs 单元测试里用 wiremock 覆盖；这里验证真实网关进程的鉴权、
//! 登记库不可用 / 接入方不存在 / 模板缺 models_url / 凭证不可用，且错误体不带密文或地址。
mod common;

use common::{chat_client, mock_upstream, random_token, spawn_gateway};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use std::path::PathBuf;

struct TempRegistry {
    path: PathBuf,
}

impl Drop for TempRegistry {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

type ProviderSeed = (
    &'static str,
    Option<&'static str>,
    &'static str,
    Option<&'static str>,
    Option<&'static str>,
);

async fn registry_with(providers: &[ProviderSeed]) -> TempRegistry {
    let path = std::env::temp_dir().join(format!(
        "aigateway-provider-models-{}.db",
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
        .expect("open registry");
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, type TEXT, credential_mode TEXT, credential_ciphertext TEXT)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("create table");
    }
    for (id, provider_type, credential_ref, mode, cipher) in providers {
        sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled, type, credential_mode, credential_ciphertext) VALUES (?1, ?1, ?2, 1, ?3, ?4, ?5)")
            .bind(id)
            .bind(credential_ref)
            .bind(provider_type)
            .bind(mode)
            .bind(cipher)
            .execute(&pool)
            .await
            .expect("seed provider");
    }
    pool.close().await;
    TempRegistry { path }
}

async fn call(gw_base: &str, token: Option<&str>, id: &str) -> (u16, Value, String) {
    let mut req = chat_client().post(format!("{gw_base}/admin/providers/{id}/models"));
    if let Some(token) = token {
        req = req.header("authorization", format!("Bearer {token}"));
    }
    let resp = req.send().await.expect("send provider models");
    let status = resp.status().as_u16();
    let raw = resp.text().await.unwrap_or_default();
    let body = serde_json::from_str(&raw).unwrap_or(Value::Null);
    (status, body, raw)
}

#[tokio::test]
async fn guards_provider_lookup_template_and_credential_errors() {
    let (_server, base) = mock_upstream().await;
    let registry = registry_with(&[
        ("no-type", None, "MISSING_MODELS_ENV", None, None),
        (
            "custom-type",
            Some("custom"),
            "MISSING_MODELS_ENV",
            None,
            None,
        ),
        (
            "no-secret",
            Some("deepseek"),
            "MISSING_MODELS_ENV",
            None,
            None,
        ),
        (
            "stored-empty",
            Some("deepseek"),
            "MISSING_MODELS_ENV",
            Some("stored"),
            None,
        ),
        (
            "stored-unopenable",
            Some("deepseek"),
            "MISSING_MODELS_ENV",
            Some("stored"),
            Some("deadbeef"),
        ),
    ])
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let (status, _, _) = call(&gw.base, None, "no-secret").await;
    assert_eq!(status, 401, "未带管理令牌要被拦住");

    let (status, body, raw) = call(&gw.base, Some(&admin), "absent").await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "provider_not_found");
    assert!(!raw.contains("MISSING_MODELS_ENV"));

    for id in ["no-type", "custom-type"] {
        let (status, body, raw) = call(&gw.base, Some(&admin), id).await;
        assert_eq!(status, 422, "{id}");
        assert_eq!(body["error"], "models_url_missing", "{id}");
        assert!(!raw.contains("MISSING_MODELS_ENV"));
    }

    for id in ["no-secret", "stored-empty", "stored-unopenable"] {
        let (status, body, raw) = call(&gw.base, Some(&admin), id).await;
        assert_eq!(status, 409, "{id}");
        assert_eq!(body["error"], "credential_unavailable", "{id}");
        assert!(!raw.contains("sk-"));
        assert!(!raw.contains("api.deepseek.com"));
    }
}

#[tokio::test]
async fn without_registry_returns_not_configured_and_admin_disabled_returns_404() {
    let (_server, base) = mock_upstream().await;
    let disabled = spawn_gateway(&base, &[]).await;
    let (status, body, _) = call(&disabled.base, Some(&random_token()), "deepseek").await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "admin_surface_disabled");

    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, body, _) = call(&gw.base, Some(&admin), "deepseek").await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "registry_not_configured");
    let _ = json!({});
}
