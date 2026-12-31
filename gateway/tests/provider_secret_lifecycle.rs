//! #203 上游密钥生命周期黑盒集成测试。
//!
//! 覆盖 AC-2 / AC-3 的缺口：
//! - `admin import-credentials`：加密迁移、dry-run、缺环境变量跳过、缺总钥匙/参数/IO 错误退出码、
//!   中途失败整事务回滚且不破坏原数据、输出只有编号/掩码/指纹、绝不含明文与密文；
//! - 迁移后重载：原本因缺环境变量被跳过的接入点，迁移后不带环境变量也能重载加载并路由成功；
//! - 网关启动缺总钥匙：启动不失败、存库行被跳过并给出中文原因、正常接入点继续路由；
//! - 历史用量归属：被跳过接入点已有的历史用量行保持不变，新请求按实际服务接入点归属；
//! - 网关启动/重载日志与响应不含明文字符串、密文或总钥匙。
//!
//! 只使用临时 SQLite 库与子进程网关，不碰 `.local/` 与生产数据。

mod common;

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::{Duration, Instant};

use chacha20poly1305::aead::{Aead, KeyInit};
use chacha20poly1305::{Key, XChaCha20Poly1305, XNonce};
use common::{
    build_key_db, chat_client, mock_upstream, random_token, read_log, spawn_gateway, TestGateway,
};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::Row;
use wiremock::matchers::{method, path};
use wiremock::{Mock, ResponseTemplate};

/// 64 位十六进制总钥匙（32 字节 0xaa）。
const KEK_HEX: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const KEK_BYTES: [u8; 32] = [0xaa; 32];
const MESSAGE_BODY: &str = r#"{"id":"msg_203","type":"message","role":"assistant","model":"m","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":2}}"#;

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(tag: &str) -> Self {
        let path = std::env::temp_dir().join(format!(
            "aigateway-203-{tag}-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&path).expect("建临时目录");
        Self { path }
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

struct ProviderSeed {
    id: &'static str,
    credential_ref: &'static str,
    mode: Option<&'static str>,
    ciphertext: Option<String>,
    fingerprint: Option<&'static str>,
    hint: Option<&'static str>,
}

impl ProviderSeed {
    fn env(id: &'static str, credential_ref: &'static str) -> Self {
        Self {
            id,
            credential_ref,
            mode: None,
            ciphertext: None,
            fingerprint: None,
            hint: None,
        }
    }

    fn stored(id: &'static str, ciphertext: Option<String>) -> Self {
        Self {
            id,
            credential_ref: "UNUSED_CREDENTIAL_REF",
            mode: Some("stored"),
            ciphertext,
            fingerprint: Some("fp-203-stored"),
            hint: Some("sk-2…ored"),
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

async fn build_registry(path: &Path, providers: &[ProviderSeed], endpoints: &[EndpointSeed]) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("打开登记库夹具");
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, credential_mode TEXT, credential_ciphertext TEXT, credential_fingerprint TEXT, credential_hint TEXT)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("建表");
    }
    for seed in providers {
        sqlx::query(
            "INSERT INTO providers (id, name, credential_ref, enabled, credential_mode, credential_ciphertext, credential_fingerprint, credential_hint) VALUES (?1, ?1, ?2, 1, ?3, ?4, ?5, ?6)",
        )
        .bind(seed.id)
        .bind(seed.credential_ref)
        .bind(seed.mode)
        .bind(seed.ciphertext.as_deref())
        .bind(seed.fingerprint)
        .bind(seed.hint)
        .execute(&pool)
        .await
        .expect("插入接入方");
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
        .expect("插入接入点");
    }
    pool.close().await;
}

async fn run_import(
    registry: Option<&Path>,
    extra_args: &[&str],
    envs: &[(&str, &str)],
) -> (i32, String, String) {
    let mut command = tokio::process::Command::new(common::gateway_bin());
    command.arg("admin").arg("import-credentials");
    if let Some(path) = registry {
        command.arg("--registry").arg(path);
    }
    command.args(extra_args);
    command
        .env_remove("AGW_KEK")
        .env_remove("AGW_KEK_FILE")
        .envs(envs.iter().copied())
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let out = command
        .output()
        .await
        .expect("运行 admin import-credentials");
    (
        out.status.code().unwrap_or(-1),
        String::from_utf8_lossy(&out.stdout).to_string(),
        String::from_utf8_lossy(&out.stderr).to_string(),
    )
}

fn parse_report(stdout: &str) -> Value {
    serde_json::from_str(stdout)
        .unwrap_or_else(|error| panic!("标准输出不是 JSON（{error}）：{stdout}"))
}

fn item_keys(item: &Value) -> BTreeSet<&str> {
    item.as_object()
        .unwrap_or_else(|| panic!("条目必须是对象：{item}"))
        .keys()
        .map(String::as_str)
        .collect()
}

async fn provider_row(
    path: &Path,
    id: &str,
) -> (
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("只读打开登记库");
    let row = sqlx::query(
        "SELECT credential_mode, credential_ciphertext, credential_fingerprint, credential_hint FROM providers WHERE id = ?1",
    )
    .bind(id)
    .fetch_one(&pool)
    .await
    .expect("查接入方行");
    let result = (row.get(0), row.get(1), row.get(2), row.get(3));
    pool.close().await;
    result
}

fn fingerprint(plaintext: &str) -> String {
    use sha2::{Digest, Sha256};
    let digest = Sha256::digest(plaintext.as_bytes());
    let hex: String = digest.iter().map(|byte| format!("{byte:02x}")).collect();
    hex[..12].to_string()
}

fn hint(plaintext: &str) -> String {
    let chars: Vec<char> = plaintext.chars().collect();
    if chars.len() <= 12 {
        return "…".to_string();
    }
    format!(
        "{}…{}",
        chars[..4].iter().collect::<String>(),
        chars[chars.len() - 4..].iter().collect::<String>()
    )
}

fn encode_hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn decode_hex(text: &str) -> Vec<u8> {
    let trimmed = text.trim();
    assert!(
        trimmed.len().is_multiple_of(2),
        "密文必须是偶数位十六进制：{trimmed}"
    );
    trimmed
        .as_bytes()
        .chunks(2)
        .map(|pair| {
            u8::from_str_radix(std::str::from_utf8(pair).expect("十六进制文本"), 16)
                .expect("合法十六进制")
        })
        .collect()
}

/// 与 `secret_box::seal` 同格式：24 字节 nonce 在前 + XChaCha20-Poly1305 密文，十六进制。
fn seal_for_test(key: &[u8; 32], nonce: [u8; 24], plaintext: &str) -> String {
    let cipher = XChaCha20Poly1305::new(Key::from_slice(key));
    let sealed = cipher
        .encrypt(XNonce::from_slice(&nonce), plaintext.as_bytes())
        .expect("测试加密");
    let mut out = nonce.to_vec();
    out.extend_from_slice(&sealed);
    encode_hex(&out)
}

fn open_for_test(key: &[u8; 32], sealed_hex: &str) -> String {
    let bytes = decode_hex(sealed_hex);
    let (nonce, body) = bytes.split_at(24);
    let cipher = XChaCha20Poly1305::new(Key::from_slice(key));
    let plaintext = cipher
        .decrypt(XNonce::from_slice(nonce), body)
        .expect("解开密文");
    String::from_utf8(plaintext).expect("UTF-8 明文")
}

async fn get_snapshot(gw: &TestGateway, admin: &str) -> Value {
    let response = chat_client()
        .get(format!("{}/admin/snapshot", gw.base))
        .header("authorization", format!("Bearer {admin}"))
        .send()
        .await
        .expect("请求 snapshot");
    assert_eq!(response.status().as_u16(), 200, "snapshot 必须 200");
    response.json().await.expect("snapshot json")
}

async fn post_reload(gw: &TestGateway, admin: &str) -> (u16, Value, String) {
    let response = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {admin}"))
        .send()
        .await
        .expect("请求 reload");
    let status = response.status().as_u16();
    let raw = response.text().await.expect("reload body");
    let body: Value = serde_json::from_str(&raw).unwrap_or(Value::Null);
    (status, body, raw)
}

async fn post_messages(gw: &TestGateway, bearer: &str, model: &str) -> (u16, String) {
    let body = format!(
        r#"{{"model":"{model}","max_tokens":8,"messages":[{{"role":"user","content":"hi"}}]}}"#
    );
    let response = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {bearer}"))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .expect("发送模型请求");
    let status = response.status().as_u16();
    let text = response.text().await.unwrap_or_default();
    (status, text)
}

fn diagnostics(snapshot: &Value) -> Vec<String> {
    snapshot["diagnostics"]
        .as_array()
        .unwrap_or_else(|| panic!("diagnostics 必须是数组：{snapshot}"))
        .iter()
        .map(|item| item.as_str().expect("diagnostics 条目是字符串").to_string())
        .collect()
}

async fn mount_ok_upstream() -> (wiremock::MockServer, String) {
    let (upstream, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(MESSAGE_BODY, "application/json"))
        .mount(&upstream)
        .await;
    (upstream, base)
}

/// 按到达顺序取出假上游收到的上游凭证（`x-api-key`），用来核对网关实际用的是哪把密钥。
async fn upstream_x_api_keys(upstream: &wiremock::MockServer) -> Vec<String> {
    upstream
        .received_requests()
        .await
        .expect("上游请求记录")
        .iter()
        .map(|request| {
            request
                .headers
                .get("x-api-key")
                .and_then(|value| value.to_str().ok())
                .unwrap_or("")
                .to_string()
        })
        .collect()
}

// ─── AC-3：命令行加密迁移、输出、退出码与失败回滚 ─────────────────────────────

/// AC-3：dry-run 只预览不写库；正式迁移把密钥加密写回，输出只有编号/掩码/指纹，
/// 绝不含明文或密文，回读能解密为原文。
#[tokio::test]
async fn import_dry_run_and_real_run_write_only_encrypted_secret_and_never_print_it() {
    let dir = TempDir::new("import-ok");
    let registry = dir.path.join("registry.db");
    build_registry(
        &registry,
        &[ProviderSeed::env("p1", "AGW_MIGRATE_TEST_KEY")],
        &[],
    )
    .await;
    let secret = "sk-203-migrate-plaintext-0123456789";
    let envs = [("AGW_KEK", KEK_HEX), ("AGW_MIGRATE_TEST_KEY", secret)];

    let (code, stdout, stderr) = run_import(Some(&registry), &["--dry-run"], &envs).await;
    assert_eq!(code, 0, "stdout={stdout} stderr={stderr}");
    assert!(stderr.is_empty(), "成功时 stderr 不应有内容：{stderr}");
    let report = parse_report(&stdout);
    assert_eq!(report["ok"], json!(true));
    assert_eq!(report["dry_run"], json!(true));
    let imported = report["imported"].as_array().expect("imported 数组");
    assert_eq!(imported.len(), 1);
    let expected_keys: BTreeSet<&str> = ["fingerprint", "hint", "id"].into_iter().collect();
    assert_eq!(
        item_keys(&imported[0]),
        expected_keys,
        "只输出编号、指纹与掩码"
    );
    assert_eq!(imported[0]["id"], json!("p1"));
    assert_eq!(imported[0]["fingerprint"], json!(fingerprint(secret)));
    assert_eq!(imported[0]["hint"], json!(hint(secret)));
    assert!(!stdout.contains(secret), "dry-run 输出不得含明文：{stdout}");
    assert!(!stderr.contains(secret));
    let (mode, cipher, fp, h) = provider_row(&registry, "p1").await;
    assert_eq!(
        (mode, cipher, fp, h),
        (None, None, None, None),
        "dry-run 不得写库"
    );

    let (code, stdout, stderr) = run_import(Some(&registry), &[], &envs).await;
    assert_eq!(code, 0, "stdout={stdout} stderr={stderr}");
    let report = parse_report(&stdout);
    assert_eq!(report["ok"], json!(true));
    assert_eq!(report["dry_run"], json!(false));
    let imported = report["imported"].as_array().expect("imported 数组");
    assert_eq!(item_keys(&imported[0]), expected_keys);
    let (mode, cipher, fp, h) = provider_row(&registry, "p1").await;
    let cipher = cipher.expect("库里必须有密文");
    assert_eq!(mode.as_deref(), Some("stored"), "迁移后变成加密存储模式");
    assert_ne!(cipher, secret, "库里不得存明文");
    assert_eq!(
        open_for_test(&KEK_BYTES, &cipher),
        secret,
        "密文可用总钥匙解开"
    );
    assert_eq!(fp.as_deref(), Some(fingerprint(secret).as_str()));
    assert_eq!(h.as_deref(), Some(hint(secret).as_str()));
    assert!(!stdout.contains(secret), "迁移输出不得含明文：{stdout}");
    assert!(!stdout.contains(&cipher), "迁移输出不得含密文：{stdout}");
    assert!(!stdout.contains("credential_ciphertext"), "{stdout}");
    assert!(!stderr.contains(secret));
    assert!(!stderr.contains(&cipher));
}

/// AC-3：环境变量没设或为空的行跳过并给出原因，不影响其他行迁移，退出码仍为 0。
#[tokio::test]
async fn import_skips_missing_env_rows_without_touching_them() {
    let dir = TempDir::new("import-skip");
    let registry = dir.path.join("registry.db");
    build_registry(
        &registry,
        &[
            ProviderSeed::env("p-ok", "AGW_MIGRATE_TEST_KEY"),
            ProviderSeed::env("p-missing", "AGW_MIGRATE_MISSING_KEY"),
            ProviderSeed::env("p-empty", "AGW_MIGRATE_EMPTY_KEY"),
        ],
        &[],
    )
    .await;
    let secret = "sk-203-migrate-ok-0123456789";
    let envs = [
        ("AGW_KEK", KEK_HEX),
        ("AGW_MIGRATE_TEST_KEY", secret),
        ("AGW_MIGRATE_MISSING_KEY", ""),
        ("AGW_MIGRATE_EMPTY_KEY", "   "),
    ];
    let (code, stdout, stderr) = run_import(Some(&registry), &[], &envs).await;
    assert_eq!(code, 0, "stdout={stdout} stderr={stderr}");
    let report = parse_report(&stdout);
    assert_eq!(report["ok"], json!(true));
    let imported = report["imported"].as_array().expect("imported");
    assert_eq!(imported.len(), 1);
    assert_eq!(imported[0]["id"], json!("p-ok"));
    let skipped = report["skipped"].as_array().expect("skipped");
    assert_eq!(skipped.len(), 2);
    let skipped_ids: BTreeSet<&str> = skipped
        .iter()
        .map(|item| item["id"].as_str().expect("skipped id"))
        .collect();
    assert_eq!(skipped_ids, ["p-empty", "p-missing"].into_iter().collect());
    for item in skipped {
        let reason = item["reason"].as_str().expect("跳过原因");
        let expected_ref = if item["id"] == "p-missing" {
            "AGW_MIGRATE_MISSING_KEY"
        } else {
            "AGW_MIGRATE_EMPTY_KEY"
        };
        assert!(reason.contains(expected_ref), "跳过原因要写变量名：{item}");
    }
    assert!(!stdout.contains(secret));
    let ok_cipher = provider_row(&registry, "p-ok")
        .await
        .1
        .expect("p-ok 有密文");
    assert_eq!(open_for_test(&KEK_BYTES, &ok_cipher), secret);
    let (mode, cipher, fp, h) = provider_row(&registry, "p-missing").await;
    assert_eq!((mode, cipher, fp, h), (None, None, None, None));
    let (mode, cipher, fp, h) = provider_row(&registry, "p-empty").await;
    assert_eq!((mode, cipher, fp, h), (None, None, None, None));
}

/// AC-3：缺总钥匙时以退出码 4 失败，不改任何行，输出不回显明文。
#[tokio::test]
async fn import_without_master_key_exits_4_and_writes_nothing() {
    let dir = TempDir::new("import-no-kek");
    let registry = dir.path.join("registry.db");
    build_registry(
        &registry,
        &[ProviderSeed::env("p1", "AGW_MIGRATE_TEST_KEY")],
        &[],
    )
    .await;
    let secret = "sk-203-no-kek-plaintext-0123456789";
    let (code, stdout, stderr) = run_import(
        Some(&registry),
        &[],
        &[
            ("AGW_KEK", ""),
            ("AGW_KEK_FILE", ""),
            ("AGW_MIGRATE_TEST_KEY", secret),
        ],
    )
    .await;
    assert_eq!(code, 4, "stdout={stdout} stderr={stderr}");
    let report = parse_report(&stdout);
    assert_eq!(report["ok"], json!(false));
    let error = report["error"].as_str().expect("error 字段");
    assert!(
        error.contains("总钥匙") || error.contains("AGW_KEK"),
        "失败原因要点名缺总钥匙：{error}"
    );
    assert!(!stdout.contains(secret), "失败输出不得含明文：{stdout}");
    assert!(!stderr.contains(secret));
    let (mode, cipher, fp, h) = provider_row(&registry, "p1").await;
    assert_eq!((mode, cipher, fp, h), (None, None, None, None));
}

/// AC-3：参数错误退出码 2，登记库不存在或结构缺列退出码 4；都不打印密钥材料。
#[tokio::test]
async fn import_reports_usage_and_io_failures_with_exit_codes_2_and_4() {
    let dir = TempDir::new("import-errors");
    let secret = "sk-203-errors-plaintext-0123456789";
    let envs = [("AGW_KEK", KEK_HEX), ("AGW_MIGRATE_TEST_KEY", secret)];

    // 缺 --registry 参数：退出码 2，stderr 有用法。
    let (code, stdout, stderr) = run_import(None, &[], &envs).await;
    assert_eq!(code, 2, "stdout={stdout} stderr={stderr}");
    assert!(stdout.is_empty(), "参数错误不应输出报告：{stdout}");
    assert!(stderr.contains("用法"), "stderr 要提示用法：{stderr}");

    // 不认识的参数：退出码 2。
    let registry = dir.path.join("registry.db");
    build_registry(
        &registry,
        &[ProviderSeed::env("p1", "AGW_MIGRATE_TEST_KEY")],
        &[],
    )
    .await;
    let (code, stdout, stderr) = run_import(Some(&registry), &["--bogus"], &envs).await;
    assert_eq!(code, 2, "stdout={stdout} stderr={stderr}");
    assert!(stderr.contains("不认识的参数"), "{stderr}");

    // 登记库不存在：退出码 4，不创建空文件。
    let missing_path = dir.path.join("missing.db");
    let (code, stdout, stderr) = run_import(Some(&missing_path), &[], &envs).await;
    assert_eq!(code, 4, "stdout={stdout} stderr={stderr}");
    let report = parse_report(&stdout);
    assert_eq!(report["ok"], json!(false));
    assert!(report["error"]
        .as_str()
        .expect("error")
        .contains("登记库不存在"));
    assert!(!missing_path.exists(), "不存在的路径不得被创建");
    assert!(!stdout.contains(secret));

    // 登记库缺凭证列：退出码 4，提示先跑 admin migrate。
    let old_registry = dir.path.join("old.db");
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(&old_registry)
                .create_if_missing(true),
        )
        .await
        .expect("打开老库");
    sqlx::query(
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
    )
    .execute(&pool)
    .await
    .expect("建老表");
    sqlx::query(
        "INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'p1', 'AGW_MIGRATE_TEST_KEY', 1)",
    )
    .execute(&pool)
    .await
    .expect("插老行");
    pool.close().await;
    let (code, stdout, stderr) = run_import(Some(&old_registry), &[], &envs).await;
    assert_eq!(code, 4, "stdout={stdout} stderr={stderr}");
    let report = parse_report(&stdout);
    assert_eq!(report["ok"], json!(false));
    let error = report["error"].as_str().expect("error");
    assert!(error.contains("凭证列"), "提示缺凭证列：{error}");
    assert!(error.contains("admin migrate"), "提示先跑迁移：{error}");
    assert!(!stdout.contains(secret));
}

/// AC-3：写到第二行失败时整笔事务回滚，第一行也不能留下半截；失败输出不含明文。
#[tokio::test]
async fn import_failure_mid_transaction_rolls_back_previous_rows() {
    let dir = TempDir::new("import-rollback");
    let registry = dir.path.join("registry.db");
    build_registry(
        &registry,
        &[
            ProviderSeed::env("p1", "AGW_MIGRATE_KEY_ONE"),
            ProviderSeed::env("p2", "AGW_MIGRATE_KEY_TWO"),
        ],
        &[],
    )
    .await;
    {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(&registry))
            .await
            .expect("打开登记库");
        sqlx::query(
            "CREATE TRIGGER fail_second BEFORE UPDATE ON providers WHEN NEW.id = 'p2' BEGIN SELECT RAISE(ABORT, 'injected failure'); END;",
        )
        .execute(&pool)
        .await
        .expect("建注入失败触发器");
        pool.close().await;
    }
    let first = "sk-203-rollback-first-0123456789";
    let second = "sk-203-rollback-second-0123456789";
    let (code, stdout, stderr) = run_import(
        Some(&registry),
        &[],
        &[
            ("AGW_KEK", KEK_HEX),
            ("AGW_MIGRATE_KEY_ONE", first),
            ("AGW_MIGRATE_KEY_TWO", second),
        ],
    )
    .await;
    assert_eq!(
        code, 4,
        "中途失败应返回退出码 4：stdout={stdout} stderr={stderr}"
    );
    let report = parse_report(&stdout);
    assert_eq!(report["ok"], json!(false));
    let error = report["error"].as_str().expect("error");
    assert!(error.contains("p2"), "失败原因要点名写入失败的行：{error}");
    assert!(
        !stdout.contains(first) && !stdout.contains(second),
        "{stdout}"
    );
    assert!(!stderr.contains(first) && !stderr.contains(second));
    for id in ["p1", "p2"] {
        let (mode, cipher, fp, h) = provider_row(&registry, id).await;
        assert_eq!(
            (mode, cipher, fp, h),
            (None, None, None, None),
            "{id} 必须保持原样（事务回滚）"
        );
    }
}

// ─── AC-2 / AC-3：迁移后重载路由、缺总钥匙启动、正常接入点与跳过的接入点 ──────

/// AC-3：老行原本因环境变量没设被跳过；命令行加密迁移后，网关不带环境变量也能重载加载并路由成功。
#[tokio::test]
async fn migrated_secret_loads_after_reload_and_routes_without_env_key() {
    const SECRET: &str = "sk-203-route-after-migrate-0123456789";
    let (upstream, base) = mount_ok_upstream().await;
    let dir = TempDir::new("migrate-route");
    let registry = dir.path.join("registry.db");
    build_registry(
        &registry,
        &[ProviderSeed::env("p-migrate", "AGW_MIGRATE_SOURCE_KEY")],
        &[EndpointSeed::new("d-migrate", "p-migrate", "m-migrate").at(&base)],
    )
    .await;
    let registry_text = registry.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_text.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_KEK", KEK_HEX),
            ("AGW_KEK_FILE", ""),
            ("AGW_MIGRATE_SOURCE_KEY", ""),
            ("NO_PROXY", "127.0.0.1,localhost"),
            ("no_proxy", "127.0.0.1,localhost"),
        ],
    )
    .await;

    let before = get_snapshot(&gw, &admin).await;
    let before_diagnostics = diagnostics(&before);
    assert_eq!(before_diagnostics.len(), 1, "{before_diagnostics:?}");
    assert!(
        before_diagnostics[0]
            .contains("接入点 d-migrate 的凭证环境变量 AGW_MIGRATE_SOURCE_KEY 没设或为空"),
        "{before_diagnostics:?}"
    );
    let (status, _) = post_messages(&gw, &gw.gateway_token, "m-migrate").await;
    assert_eq!(status, 503, "迁移前缺环境变量应按无可用上游处理");
    assert_eq!(
        upstream.received_requests().await.expect("上游请求").len(),
        0
    );

    let (code, stdout, stderr) = run_import(
        Some(&registry),
        &[],
        &[("AGW_KEK", KEK_HEX), ("AGW_MIGRATE_SOURCE_KEY", SECRET)],
    )
    .await;
    assert_eq!(code, 0, "stdout={stdout} stderr={stderr}");
    let cipher = provider_row(&registry, "p-migrate")
        .await
        .1
        .expect("迁移后应有密文");
    assert!(!stdout.contains(SECRET), "迁移输出不得含明文：{stdout}");
    assert!(!stdout.contains(&cipher), "迁移输出不得含密文：{stdout}");

    let (status, body, raw) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "迁移后重载必须成功：{raw}");
    assert_eq!(body["reloaded"], json!(true));
    assert_eq!(body["endpoint_count"], json!(1));
    assert_eq!(body["loaded_endpoint_count"], json!(1));
    assert_eq!(body["skipped_endpoints"], json!([]));

    let after = get_snapshot(&gw, &admin).await;
    assert_eq!(after["diagnostics"], json!([]), "迁移后不再有跳过诊断");

    let (status, text) = post_messages(&gw, &gw.gateway_token, "m-migrate").await;
    assert_eq!(status, 200, "迁移后重载应路由成功：{text}");
    assert!(text.contains("ok"), "{text}");
    assert_eq!(
        upstream.received_requests().await.expect("上游请求").len(),
        1
    );

    let log = read_log(&gw).await;
    for forbidden in [SECRET, cipher.as_str(), KEK_HEX] {
        assert!(!log.contains(forbidden), "网关日志不得含密钥材料");
        assert!(!raw.contains(forbidden), "重载响应不得含密钥材料：{raw}");
        assert!(
            !after.to_string().contains(forbidden),
            "快照诊断不得含密钥材料：{after}"
        );
    }
}

/// AC-2：缺总钥匙时网关仍正常启动；存库行被跳过并写明原因；正常接入点继续路由；日志不泄露。
#[tokio::test]
async fn startup_without_master_key_skips_stored_endpoint_and_routes_normal_endpoint() {
    const STORED_SECRET: &str = "sk-203-stored-plaintext-0123456789";
    let sealed = seal_for_test(&[0x11; 32], [7; 24], STORED_SECRET);
    let (upstream, base) = mount_ok_upstream().await;
    let dir = TempDir::new("startup-no-kek");
    let registry = dir.path.join("registry.db");
    build_registry(
        &registry,
        &[
            ProviderSeed::env("p-ok", "DEEPSEEK_API_KEY"),
            ProviderSeed::stored("p-stored", Some(sealed.clone())),
        ],
        &[
            EndpointSeed::new("d-ok", "p-ok", "m-ok").at(&base),
            EndpointSeed::new("d-stored", "p-stored", "m-stored").at(&base),
        ],
    )
    .await;
    let registry_text = registry.to_string_lossy().into_owned();
    let admin = random_token();
    // 网关正常启动（spawn_gateway 内部等 /healthz 200）。
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_text.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_KEK", ""),
            ("AGW_KEK_FILE", ""),
            ("NO_PROXY", "127.0.0.1,localhost"),
            ("no_proxy", "127.0.0.1,localhost"),
        ],
    )
    .await;

    let snapshot = get_snapshot(&gw, &admin).await;
    assert_eq!(snapshot["registry_loaded"], json!(true));
    assert_eq!(snapshot["endpoint_count"], json!(2));
    let diagnostics = diagnostics(&snapshot);
    assert_eq!(diagnostics.len(), 1, "{diagnostics:?}");
    assert!(
        diagnostics[0].contains("接入点 d-stored 的密钥存在库里，但没配总钥匙"),
        "诊断要区分缺总钥匙：{diagnostics:?}"
    );
    assert!(
        !diagnostics[0].contains("d-ok"),
        "正常接入点不应被跳过：{diagnostics:?}"
    );

    let (status, _) = post_messages(&gw, &gw.gateway_token, "m-stored").await;
    assert_eq!(status, 503, "存库行缺总钥匙应按无可用上游处理");
    assert_eq!(
        upstream.received_requests().await.expect("上游请求").len(),
        0
    );
    let (status, text) = post_messages(&gw, &gw.gateway_token, "m-ok").await;
    assert_eq!(status, 200, "正常接入点必须继续路由：{text}");

    let log = read_log(&gw).await;
    for forbidden in [STORED_SECRET, sealed.as_str()] {
        assert!(!log.contains(forbidden), "网关启动日志不得含密钥材料");
        assert!(
            !snapshot.to_string().contains(forbidden),
            "快照诊断不得含密钥材料"
        );
    }
}

/// AC-2：被跳过接入点的历史用量归属不变；新请求按实际服务接入点记录 provider 与 endpoint_id。
#[tokio::test]
async fn historical_usage_attribution_survives_skipped_endpoint_reload() {
    const KEY: &str = "sk-203-usage-key-0123456789abcdef";
    let (upstream, base) = mount_ok_upstream().await;
    let dir = TempDir::new("usage-attr");
    let registry = dir.path.join("registry.db");
    build_registry(
        &registry,
        &[
            ProviderSeed::env("p-ok", "DEEPSEEK_API_KEY"),
            ProviderSeed::env("p-skip", "GATEWAY_SKIP_KEY"),
        ],
        &[
            EndpointSeed::new("d-ok", "p-ok", "m-usage").at(&base),
            EndpointSeed::new("d-skip", "p-skip", "m-skip").at(&base),
        ],
    )
    .await;
    let keys = build_key_db(KEY, &[], None).await;
    let usage = dir.path.join("usage.db");
    let registry_text = registry.to_string_lossy().into_owned();
    let keys_text = keys.path.to_string_lossy().into_owned();
    let usage_text = usage.to_string_lossy().into_owned();

    // 第一次启动：p-skip 的环境变量还在，d-skip 正常服务一次请求，留下历史用量。
    let gw_before = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_text.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_text.as_str()),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", usage_text.as_str()),
            ("AGW_KEK", ""),
            ("AGW_KEK_FILE", ""),
            ("GATEWAY_SKIP_KEY", "sk-203-skip-old-key"),
            ("NO_PROXY", "127.0.0.1,localhost"),
            ("no_proxy", "127.0.0.1,localhost"),
        ],
    )
    .await;
    let (status, text) = post_messages(&gw_before, KEY, "m-skip").await;
    assert_eq!(status, 200, "第一次请求应成功：{text}");
    wait_usage_events(&usage, 1).await;
    let old_events = count_usage_events(&usage, "d-skip", "127.0.0.1").await;
    assert_eq!(old_events, 1, "历史用量归属到 d-skip");
    drop(gw_before);

    // 第二次启动：GATEWAY_SKIP_KEY 为空，d-skip 被跳过；d-ok 正常服务。
    let gw_after = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_text.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_text.as_str()),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", usage_text.as_str()),
            ("AGW_KEK", ""),
            ("AGW_KEK_FILE", ""),
            ("GATEWAY_SKIP_KEY", ""),
            ("NO_PROXY", "127.0.0.1,localhost"),
            ("no_proxy", "127.0.0.1,localhost"),
        ],
    )
    .await;
    let (status, text) = post_messages(&gw_after, KEY, "m-usage").await;
    assert_eq!(status, 200, "正常接入点请求应成功：{text}");
    wait_usage_events(&usage, 2).await;

    // 历史行保持不变，新行按实际服务的 d-ok 归属。
    assert_eq!(
        count_usage_events(&usage, "d-skip", "127.0.0.1").await,
        1,
        "被跳过接入点的历史用量行不变"
    );
    assert_eq!(
        count_usage_events(&usage, "d-ok", "127.0.0.1").await,
        1,
        "新请求按实际服务接入点归属"
    );
    let old_daily = usage_daily_calls(&usage, "d-skip", "127.0.0.1").await;
    let new_daily = usage_daily_calls(&usage, "d-ok", "127.0.0.1").await;
    assert_eq!(old_daily, (1, 5, 2), "历史日汇总不变");
    assert_eq!(new_daily, (1, 5, 2), "新请求日汇总归属到 d-ok");

    let log = read_log(&gw_after).await;
    assert!(
        !log.contains("sk-203-skip-old-key") && !log.contains(KEY),
        "网关日志不得含凭证明文"
    );
    assert_eq!(
        upstream.received_requests().await.expect("上游请求").len(),
        2
    );
}

async fn wait_usage_events(path: &Path, expected: i64) {
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        if let Ok(count) = usage_event_count(path).await {
            if count >= expected {
                return;
            }
        }
        if Instant::now() >= deadline {
            panic!("等用量事件落库超时（期望 >= {expected}）");
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

async fn open_usage(path: &Path) -> sqlx::SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("打开用量库")
}

async fn usage_event_count(path: &Path) -> Result<i64, sqlx::Error> {
    let pool = open_usage(path).await;
    let result = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
        .fetch_one(&pool)
        .await;
    pool.close().await;
    result
}

async fn count_usage_events(path: &Path, endpoint_id: &str, provider: &str) -> i64 {
    let pool = open_usage(path).await;
    let count: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM usage_events WHERE endpoint_id = ?1 AND provider = ?2 AND status_code = 200",
    )
    .bind(endpoint_id)
    .bind(provider)
    .fetch_one(&pool)
    .await
    .expect("统计用量明细");
    pool.close().await;
    count
}

async fn usage_daily_calls(path: &Path, endpoint_id: &str, provider: &str) -> (i64, i64, i64) {
    let pool = open_usage(path).await;
    let row = sqlx::query(
        "SELECT calls, tokens_in, tokens_out FROM usage_daily WHERE endpoint_id = ?1 AND provider = ?2 AND status_code = 200",
    )
    .bind(endpoint_id)
    .bind(provider)
    .fetch_one(&pool)
    .await
    .expect("读取用量日汇总");
    let result = (row.get(0), row.get(1), row.get(2));
    pool.close().await;
    result
}

// ─── AC-1：换密钥经 admin apply 加密落库、替换旧密钥、审计与报告零明文密文 ────

async fn run_admin_apply(
    registry: &Path,
    plan_only: bool,
    envs: &[(&str, &str)],
    doc: &Value,
) -> (i32, Value, String, String) {
    use tokio::io::AsyncWriteExt;

    let mut command = tokio::process::Command::new(common::gateway_bin());
    command
        .arg("admin")
        .arg("apply")
        .arg("--registry")
        .arg(registry);
    if plan_only {
        command.arg("--plan");
    }
    command
        .env_remove("AGW_KEK")
        .env_remove("AGW_KEK_FILE")
        .envs(envs.iter().copied())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = command.spawn().expect("启动 admin apply");
    {
        let mut stdin = child.stdin.take().expect("stdin");
        stdin
            .write_all(doc.to_string().as_bytes())
            .await
            .expect("写变更文档");
    }
    let out = child.wait_with_output().await.expect("等待 admin apply");
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();
    let report = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    (out.status.code().unwrap_or(-1), report, stdout, stderr)
}

fn secret_doc(change_id: &str, secret: &str) -> Value {
    json!({
        "change_id": change_id,
        "actor": "admin",
        "reason": "更换上游密钥",
        "source_ip": "127.0.0.1",
        "ops": [{"op": "provider.set_secret", "id": "p1", "secret": secret}],
    })
}

/// AC-1：计划只回掩码与指纹并标记需重载；应用只加密存库，旧密钥被替换，
/// 报告、审计与标准输出都不含明文、密文或 `secret` 字段。
#[tokio::test]
async fn secret_change_via_admin_apply_reports_reload_required_and_only_mask_fingerprint() {
    let dir = TempDir::new("secret-apply");
    let registry = dir.path.join("registry.db");
    build_registry(&registry, &[ProviderSeed::env("p1", "UNUSED_REF")], &[]).await;
    let first = "sk-203-apply-first-0123456789";
    let second = "sk-203-apply-second-zyxwvutsrq";
    let envs = [("AGW_KEK", KEK_HEX), ("AGW_KEK_FILE", "")];

    let (code, planned, stdout, stderr) = run_admin_apply(
        &registry,
        true,
        &envs,
        &secret_doc("c_203_secret_plan", first),
    )
    .await;
    assert_eq!(code, 0, "stdout={stdout} stderr={stderr}");
    assert_eq!(planned["ok"], json!(true));
    assert_eq!(planned["reload_required"], json!(true), "换密钥需要重载");
    let after = &planned["changes"][0]["after"];
    let after_keys: BTreeSet<&str> = after
        .as_object()
        .expect("after 对象")
        .keys()
        .map(String::as_str)
        .collect();
    assert_eq!(
        after_keys,
        ["credential_fingerprint", "credential_hint"]
            .into_iter()
            .collect()
    );
    assert_eq!(after["credential_hint"], json!(hint(first)));
    assert_eq!(after["credential_fingerprint"], json!(fingerprint(first)));
    assert!(!stdout.contains(first), "计划输出不得含明文：{stdout}");
    let (mode, cipher, fp, h) = provider_row(&registry, "p1").await;
    assert_eq!(
        (mode, cipher, fp, h),
        (None, None, None, None),
        "预览不写库"
    );

    let (code, applied, stdout, stderr) = run_admin_apply(
        &registry,
        false,
        &envs,
        &secret_doc("c_203_secret_1", first),
    )
    .await;
    assert_eq!(code, 0, "stdout={stdout} stderr={stderr}");
    assert_eq!(applied["ok"], json!(true));
    assert_eq!(applied["reload_required"], json!(true), "应用后仍需重载");
    let (mode, cipher, fp, h) = provider_row(&registry, "p1").await;
    let first_cipher = cipher.expect("密文");
    assert_eq!(mode.as_deref(), Some("stored"));
    assert_ne!(first_cipher, first);
    assert_eq!(open_for_test(&KEK_BYTES, &first_cipher), first);
    assert_eq!(fp.as_deref(), Some(fingerprint(first).as_str()));
    assert_eq!(h.as_deref(), Some(hint(first).as_str()));
    assert!(!stdout.contains(first), "应用输出不得含明文：{stdout}");
    assert!(
        !stdout.contains(&first_cipher),
        "应用输出不得含密文：{stdout}"
    );
    assert!(
        !stdout.contains("\"secret\""),
        "报告不得含 secret 字段：{stdout}"
    );

    let (code, applied2, stdout2, stderr2) = run_admin_apply(
        &registry,
        false,
        &envs,
        &secret_doc("c_203_secret_2", second),
    )
    .await;
    assert_eq!(code, 0, "stdout={stdout2} stderr={stderr2}");
    assert_eq!(applied2["ok"], json!(true));
    assert_eq!(
        applied2["reload_required"],
        json!(true),
        "再次换密钥仍需重载"
    );
    let (mode, cipher, fp, h) = provider_row(&registry, "p1").await;
    let second_cipher = cipher.expect("新密文");
    assert_eq!(mode.as_deref(), Some("stored"));
    assert_ne!(second_cipher, first_cipher, "旧密文必须被替换");
    assert_eq!(open_for_test(&KEK_BYTES, &second_cipher), second);
    assert_ne!(fingerprint(second), fingerprint(first));
    assert_eq!(fp.as_deref(), Some(fingerprint(second).as_str()));
    assert_eq!(h.as_deref(), Some(hint(second).as_str()));
    for forbidden in [first, second, first_cipher.as_str(), second_cipher.as_str()] {
        assert!(
            !stdout2.contains(forbidden),
            "报告不得含明文或密文：{stdout2}"
        );
        assert!(
            !applied2.to_string().contains(forbidden),
            "报告解析结果不得含密钥材料"
        );
    }
    let old_cipher_rows: i64 = {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(
                SqliteConnectOptions::new()
                    .filename(&registry)
                    .read_only(true),
            )
            .await
            .expect("只读打开登记库");
        let count =
            sqlx::query_scalar("SELECT COUNT(*) FROM providers WHERE credential_ciphertext = ?1")
                .bind(&first_cipher)
                .fetch_one(&pool)
                .await
                .expect("查旧密文");
        pool.close().await;
        count
    };
    assert_eq!(old_cipher_rows, 0, "旧密文不得残留");

    for change_id in ["c_203_secret_1", "c_203_secret_2"] {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(
                SqliteConnectOptions::new()
                    .filename(&registry)
                    .read_only(true),
            )
            .await
            .expect("只读打开登记库");
        let row =
            sqlx::query("SELECT ops_json, changes_json FROM admin_changes WHERE change_id = ?1")
                .bind(change_id)
                .fetch_one(&pool)
                .await
                .expect("查审计");
        let ops_json: String = row.get("ops_json");
        let changes_json: String = row.get("changes_json");
        pool.close().await;
        for blob in [&ops_json, &changes_json] {
            for forbidden in [first, second, first_cipher.as_str(), second_cipher.as_str()] {
                assert!(
                    !blob.contains(forbidden),
                    "审计 {change_id} 不得含明文或密文：{blob}"
                );
            }
            assert!(
                !blob.contains("\"secret\""),
                "审计不得含 secret 字段：{blob}"
            );
        }
        assert!(
            changes_json.contains(&hint(first)) || changes_json.contains(&hint(second)),
            "审计差异要保留掩码：{changes_json}"
        );
    }
}

/// AC-1：换密钥落库后，运行中的网关仍用旧密钥；重载后才改用新密钥。
/// 旧密钥被替换、重载生效，且网关日志/快照/重载响应不含明文、密文或总钥匙。
#[tokio::test]
async fn secret_change_takes_effect_only_after_reload() {
    const OLD: &str = "sk-203-reload-old-0123456789abcd";
    const NEW: &str = "sk-203-reload-new-zyxwvutsrq9876";
    let (upstream, base) = mount_ok_upstream().await;
    let dir = TempDir::new("secret-reload");
    let registry = dir.path.join("registry.db");
    build_registry(
        &registry,
        &[ProviderSeed::env("p1", "AGW_OLD_KEY")],
        &[EndpointSeed::new("d1", "p1", "m-secret").at(&base)],
    )
    .await;
    let registry_text = registry.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_text.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_KEK", KEK_HEX),
            ("AGW_KEK_FILE", ""),
            ("AGW_OLD_KEY", OLD),
        ],
    )
    .await;

    let (status, text) = post_messages(&gw, &gw.gateway_token, "m-secret").await;
    assert_eq!(status, 200, "启动后应能路由：{text}");
    assert_eq!(
        upstream_x_api_keys(&upstream).await,
        vec![OLD.to_string()],
        "启动后网关使用环境变量里的旧密钥"
    );

    let (code, applied, stdout, stderr) = run_admin_apply(
        &registry,
        false,
        &[("AGW_KEK", KEK_HEX), ("AGW_KEK_FILE", "")],
        &secret_doc("c_203_reload_1", NEW),
    )
    .await;
    assert_eq!(code, 0, "stdout={stdout} stderr={stderr}");
    assert_eq!(applied["ok"], json!(true));
    assert_eq!(applied["reload_required"], json!(true), "换密钥需要重载");
    assert!(!stdout.contains(NEW), "应用输出不得含新明文：{stdout}");
    let (mode, cipher, fp, _h) = provider_row(&registry, "p1").await;
    assert_eq!(mode.as_deref(), Some("stored"));
    let cipher = cipher.expect("换密钥后应有密文");
    assert_eq!(open_for_test(&KEK_BYTES, &cipher), NEW);
    assert_eq!(fp.as_deref(), Some(fingerprint(NEW).as_str()));

    // 重载前：网关快照还是旧配置，继续用旧密钥。
    let (status, text) = post_messages(&gw, &gw.gateway_token, "m-secret").await;
    assert_eq!(status, 200, "重载前仍应路由成功：{text}");
    assert_eq!(
        upstream_x_api_keys(&upstream).await,
        vec![OLD.to_string(), OLD.to_string()],
        "未重载前继续使用旧密钥"
    );

    let (status, body, raw) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "重载必须成功：{raw}");
    assert_eq!(body["reloaded"], json!(true));
    assert_eq!(body["endpoint_count"], json!(1));
    assert_eq!(body["loaded_endpoint_count"], json!(1));
    assert_eq!(body["skipped_endpoints"], json!([]));

    let (status, text) = post_messages(&gw, &gw.gateway_token, "m-secret").await;
    assert_eq!(status, 200, "重载后应路由成功：{text}");
    assert_eq!(
        upstream_x_api_keys(&upstream).await,
        vec![OLD.to_string(), OLD.to_string(), NEW.to_string()],
        "重载后改用新密钥"
    );

    let snapshot = get_snapshot(&gw, &admin).await;
    assert_eq!(snapshot["diagnostics"], json!([]), "重载后不应有跳过诊断");
    let log = read_log(&gw).await;
    for forbidden in [OLD, NEW, cipher.as_str(), KEK_HEX] {
        assert!(!log.contains(forbidden), "网关日志不得含密钥材料");
        assert!(!raw.contains(forbidden), "重载响应不得含密钥材料：{raw}");
        assert!(
            !snapshot.to_string().contains(forbidden),
            "快照不得含密钥材料：{snapshot}"
        );
    }
}
