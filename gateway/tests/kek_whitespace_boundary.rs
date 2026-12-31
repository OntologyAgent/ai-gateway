//! #438：`AGW_KEK` 末字节为 ASCII 空白时被裁剪成 31 字节导致加密写入失败。
//!
//! 黑盒口径：通过真实网关二进制的 `admin apply` 受控写入路径（`provider.set_secret`）
//! 与网关子进程加载/转发验证 AC-1、AC-2；密钥与凭据全部是测试夹具值，断言消息不打印
//! 密钥样本。登记库由 `admin migrate` 在独占临时目录生成，网关端口由 `common::spawn_gateway`
//! 从系统分配；假上游用 `wiremock` 校验请求确实带上了保存的凭据。

mod common;

use std::path::{Path, PathBuf};
use std::process::Stdio;

use common::{
    chat_client, gateway_bin, mock_upstream, random_token, read_log, spawn_gateway, TestGateway,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::Row;
use tokio::io::AsyncWriteExt;
use tokio::process::Command;
use wiremock::matchers::{header, method, path};
use wiremock::{Mock, ResponseTemplate};

const WS_LAST_BYTES: [u8; 6] = [0x20, 0x09, 0x0a, 0x0d, 0x0b, 0x0c];

/// 只记末字节类别名称，不记录字节值或密钥片段；证据与断言消息只用类别名。
fn ws_label(last: u8) -> &'static str {
    match last {
        0x20 => "空格",
        0x09 => "制表",
        0x0a => "换行",
        0x0d => "回车",
        0x0b => "垂直制表",
        0x0c => "换页",
        _ => "非空白",
    }
}

/// 断言失败信息脱敏：凡 32 位以上连续十六进制串与 `sk-` 开头令牌都替换掉，
/// 即使实现有 bug 把总钥匙或凭据写进输出，测试输出也不会记录密钥样本。
fn sanitize(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch.is_ascii_hexdigit() {
            let mut run = String::new();
            run.push(ch);
            while let Some(&next) = chars.peek() {
                if next.is_ascii_hexdigit() {
                    run.push(next);
                    chars.next();
                } else {
                    break;
                }
            }
            if run.len() >= 32 {
                out.push_str("<hex-redacted>");
            } else {
                out.push_str(&run);
            }
        } else if ch == 's' {
            let mut run = String::new();
            run.push(ch);
            while let Some(&next) = chars.peek() {
                if next.is_ascii_alphanumeric() || matches!(next, '-' | '_') {
                    run.push(next);
                    chars.next();
                } else {
                    break;
                }
            }
            if run.starts_with("sk-") && run.len() >= 8 {
                out.push_str("<secret-redacted>");
            } else {
                out.push_str(&run);
            }
        } else {
            out.push(ch);
        }
    }
    out
}

const LEGACY_KEY_HEX: &str = "0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1fae";
const LEGACY_SEALED_HEX: &str = "a0a1a2a3a4a5a6a7a8a9aaabacadaeafb0b1b2b3b4b5b6b79ef012bc71fee5445a5a5a3457042b115dec8feed80b48c37a6d34a6535f575e09da5aa18cbeeb8886794aa4d018fbb5";
const LEGACY_PLAIN: &str = "sk-legacy-kek-fixture-0123456789";

const MESSAGES_OK_BODY: &str = r#"{"id":"msg_kek","type":"message","role":"assistant","model":"m-kek","content":[{"type":"text","text":"kek ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}"#;

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(tag: &str) -> Self {
        let path = std::env::temp_dir().join(format!(
            "aigateway-kek-{tag}-{}",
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

struct CmdOutcome {
    code: Option<i32>,
    stdout: String,
    stderr: String,
}

impl CmdOutcome {
    fn combined(&self) -> String {
        format!("{}{}", self.stdout, self.stderr)
    }
}

async fn run_gateway_bin(args: &[&str], stdin: Option<&str>, envs: &[(&str, &str)]) -> CmdOutcome {
    let mut command = Command::new(gateway_bin());
    command
        .args(args)
        .env_clear()
        .env("NO_PROXY", "127.0.0.1,localhost")
        .env("no_proxy", "127.0.0.1,localhost")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for (name, value) in envs {
        command.env(name, value);
    }
    let mut child = command.spawn().expect("启动网关二进制子命令");
    if let Some(text) = stdin {
        if let Some(mut handle) = child.stdin.take() {
            handle
                .write_all(text.as_bytes())
                .await
                .expect("写子命令 stdin");
            drop(handle);
        }
    }
    let output = child.wait_with_output().await.expect("等待子命令退出");
    CmdOutcome {
        code: output.status.code(),
        stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
        stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
    }
}

fn key_with_last_byte(last: u8) -> [u8; 32] {
    let mut key = [0_u8; 32];
    for (index, slot) in key.iter_mut().take(31).enumerate() {
        *slot = 0x80 + index as u8;
    }
    key[31] = last;
    key
}

fn hex_key(key: &[u8; 32]) -> String {
    key.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn decode_hex(text: &str) -> Vec<u8> {
    (0..text.len())
        .step_by(2)
        .map(|index| u8::from_str_radix(&text[index..index + 2], 16).expect("十六进制样本"))
        .collect()
}

fn key_from_hex(text: &str) -> [u8; 32] {
    decode_hex(text).try_into().expect("32 字节总钥匙样本")
}

/// 独立于 `SecretBox` 的解密：只有完整 32 字节总钥匙才能解开。
fn open_with_key(key: &[u8; 32], sealed_hex: &str) -> Option<String> {
    use chacha20poly1305::aead::{Aead, KeyInit};
    use chacha20poly1305::{Key, XChaCha20Poly1305, XNonce};

    let bytes = decode_hex(sealed_hex);
    if bytes.len() <= 24 {
        return None;
    }
    let (nonce, body) = bytes.split_at(24);
    let cipher = XChaCha20Poly1305::new(Key::from_slice(key));
    let plaintext = cipher.decrypt(XNonce::from_slice(nonce), body).ok()?;
    String::from_utf8(plaintext).ok()
}

fn sha256_prefix(text: &str, chars: usize) -> String {
    let digest = Sha256::digest(text.as_bytes());
    digest
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>()[..chars]
        .to_string()
}

async fn init_empty_sqlite(path: &Path) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("建空登记库文件");
    sqlx::query("CREATE TABLE IF NOT EXISTS __init_tmp (id INTEGER)")
        .execute(&pool)
        .await
        .expect("初始化 SQLite 文件头");
    sqlx::query("DROP TABLE __init_tmp")
        .execute(&pool)
        .await
        .expect("清理临时表");
    pool.close().await;
}

/// 在独占临时目录用 `admin migrate` 生成最新登记库结构。
async fn new_registry(dir: &Path) -> PathBuf {
    let path = dir.join("registry.db");
    init_empty_sqlite(&path).await;
    let registry = path.to_string_lossy().into_owned();
    let backups = dir.join("backups");
    let backups_text = backups.to_string_lossy().into_owned();
    let outcome = run_gateway_bin(
        &[
            "admin",
            "migrate",
            "--registry",
            registry.as_str(),
            "--backup-dir",
            backups_text.as_str(),
        ],
        None,
        &[],
    )
    .await;
    assert_eq!(
        outcome.code,
        Some(0),
        "迁移空登记库应成功：输出已脱敏：{}",
        sanitize(&outcome.combined())
    );
    let report: Value = serde_json::from_str(&outcome.stdout).unwrap_or(Value::Null);
    assert_eq!(report["ok"], json!(true), "迁移报告：{report}");
    path
}

async fn db_exec(path: &Path, sql: &str) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("打开登记库写入夹具");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .unwrap_or_else(|error| panic!("执行夹具 SQL 失败：{error}"));
    pool.close().await;
}

async fn seed_provider(path: &Path, id: &str) {
    db_exec(
        path,
        &format!(
            "INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('{id}', 'KEK Provider', 'UNUSED_CREDENTIAL_REF', 1)"
        ),
    )
    .await;
}

async fn seed_endpoint(path: &Path, endpoint_id: &str, provider_id: &str, group: &str, base: &str) {
    db_exec(
        path,
        &format!(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('{endpoint_id}', '{provider_id}', '{group}', 'anthropic_messages', '{group}', '{base}', 'chat', 10, 1)"
        ),
    )
    .await;
}

struct StoredSecret {
    mode: Option<String>,
    ciphertext: Option<String>,
    fingerprint: Option<String>,
    hint: Option<String>,
}

async fn read_stored_secret(path: &Path, id: &str) -> StoredSecret {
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
    .expect("读取接入方凭证列");
    let stored = StoredSecret {
        mode: row
            .try_get::<Option<String>, _>("credential_mode")
            .expect("credential_mode 列"),
        ciphertext: row
            .try_get::<Option<String>, _>("credential_ciphertext")
            .expect("credential_ciphertext 列"),
        fingerprint: row
            .try_get::<Option<String>, _>("credential_fingerprint")
            .expect("credential_fingerprint 列"),
        hint: row
            .try_get::<Option<String>, _>("credential_hint")
            .expect("credential_hint 列"),
    };
    pool.close().await;
    stored
}

async fn apply_set_secret(
    registry: &Path,
    provider_id: &str,
    secret: &str,
    envs: &[(&str, &str)],
) -> CmdOutcome {
    let doc = json!({
        "change_id": format!("kek-test-{}", random_token()),
        "actor": "kek-boundary-test",
        "reason": "总钥匙尾空白边界测试",
        "source_ip": "",
        "ops": [{"op": "provider.set_secret", "id": provider_id, "secret": secret}],
    });
    let registry_text = registry.to_string_lossy().into_owned();
    let doc_text = serde_json::to_string(&doc).expect("序列化变更文档");
    run_gateway_bin(
        &["admin", "apply", "--registry", registry_text.as_str()],
        Some(&doc_text),
        envs,
    )
    .await
}

async fn get_snapshot(gw: &TestGateway, token: &str) -> Value {
    let resp = chat_client()
        .get(format!("{}/admin/snapshot", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("GET /admin/snapshot");
    assert_eq!(resp.status().as_u16(), 200, "snapshot 必须 200");
    resp.json().await.expect("snapshot JSON")
}

async fn send_messages(gw: &TestGateway, model: &str) -> (u16, String) {
    let resp = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(format!(
            r#"{{"model":"{model}","max_tokens":8,"messages":[{{"role":"user","content":"hi"}}]}}"#
        ))
        .send()
        .await
        .expect("发送 /v1/messages");
    let status = resp.status().as_u16();
    let body = resp.text().await.unwrap_or_default();
    (status, body)
}

/// AC-1：六类 ASCII 空白末字节的 64 位十六进制总钥匙经 `AGW_KEK` 配置，都能完成
/// `provider.set_secret` 加密保存、用完整 32 字节独立解密、启动加载并向假上游使用凭据；
/// 日志、响应与错误不含总钥匙或凭据明文。
#[tokio::test]
async fn six_whitespace_last_byte_kek_text_saves_credential_decrypts_and_is_used_by_gateway() {
    for last in WS_LAST_BYTES {
        let label = ws_label(last);
        let dir = TempDir::new(&format!("text-{last:02x}"));
        let registry = new_registry(&dir.path).await;
        seed_provider(&registry, "p-kek").await;
        let key = key_with_last_byte(last);
        let key_hex = hex_key(&key);
        let secret = format!("sk-kek-ws-{last:02x}-secret-0123456789");

        let outcome = apply_set_secret(
            &registry,
            "p-kek",
            &secret,
            &[("AGW_KEK", key_hex.as_str()), ("AGW_KEK_FILE", "")],
        )
        .await;
        assert_eq!(
            outcome.code,
            Some(0),
            "末字节类别{label}的合法 32 字节总钥匙应能加密保存凭据：输出已脱敏：{}",
            sanitize(&outcome.combined())
        );
        let report: Value = serde_json::from_str(&outcome.stdout).expect("apply 报告 JSON");
        let report_safe = sanitize(&report.to_string());
        assert_eq!(
            report["ok"],
            json!(true),
            "末字节类别{label}：{report_safe}"
        );

        let stored = read_stored_secret(&registry, "p-kek").await;
        assert_eq!(stored.mode.as_deref(), Some("stored"));
        let ciphertext = stored.ciphertext.expect("密文应落库");
        assert!(!ciphertext.is_empty());
        assert!(
            open_with_key(&key, &ciphertext).as_deref() == Some(secret.as_str()),
            "库内密文应能用完整 32 字节总钥匙解开且解密结果与保存前一致（末字节类别{label}）"
        );
        assert_eq!(
            stored.fingerprint.as_deref(),
            Some(sha256_prefix(&secret, 12).as_str()),
            "指纹应为明文 SHA-256 前 12 位（末字节类别{label}）"
        );
        assert!(
            stored
                .hint
                .as_deref()
                .is_some_and(|hint| !hint.contains("secret")),
            "掩码不得泄露凭据中段（末字节类别{label}）"
        );

        let (upstream, base) = mock_upstream().await;
        Mock::given(method("POST"))
            .and(path("/v1/messages"))
            .and(header("x-api-key", secret.as_str()))
            .respond_with(
                ResponseTemplate::new(200).set_body_raw(MESSAGES_OK_BODY, "application/json"),
            )
            .mount(&upstream)
            .await;
        seed_endpoint(&registry, "d-kek", "p-kek", "m-kek", &base).await;
        let admin = random_token();
        let registry_text = registry.to_string_lossy().into_owned();
        let gw = spawn_gateway(
            &base,
            &[
                ("GATEWAY_REGISTRY_SQLITE_PATH", registry_text.as_str()),
                ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
                ("AGW_KEK", key_hex.as_str()),
                ("AGW_KEK_FILE", ""),
            ],
        )
        .await;

        let snapshot = get_snapshot(&gw, &admin).await;
        let snapshot_safe = sanitize(&snapshot.to_string());
        assert_eq!(
            snapshot["diagnostics"],
            json!([]),
            "末字节类别{label}启动加载不应跳过凭据：{snapshot_safe}"
        );
        let (status, body) = send_messages(&gw, "m-kek").await;
        let body_safe = sanitize(&body);
        assert_eq!(
            status, 200,
            "末字节类别{label}使用保存凭据的请求应成功：{body_safe}"
        );
        assert!(
            body.contains("kek ok"),
            "响应异常（末字节类别{label}）：{body_safe}"
        );
        let requests = upstream.received_requests().await.expect("读取假上游请求");
        assert_eq!(
            requests.len(),
            1,
            "应恰好有一次上游请求（末字节类别{label}）"
        );
        let sent_key = requests[0]
            .headers
            .get("x-api-key")
            .and_then(|value| value.to_str().ok());
        assert!(
            sent_key == Some(secret.as_str()),
            "上游应收到解密后的完整凭据（末字节类别{label}）"
        );

        let log = read_log(&gw).await;
        let snapshot_text = snapshot.to_string();
        let truncated_hex = &key_hex[..62];
        for forbidden in [
            key_hex.as_str(),
            truncated_hex,
            secret.as_str(),
            ciphertext.as_str(),
        ] {
            assert!(
                !outcome.combined().contains(forbidden),
                "apply 输出不得包含总钥匙、凭据明文或密文（末字节类别{label}）"
            );
            assert!(
                !snapshot_text.contains(forbidden),
                "快照响应不得包含总钥匙、凭据明文或密文（末字节类别{label}）"
            );
            assert!(
                !log.contains(forbidden),
                "网关日志不得包含总钥匙、凭据明文或密文（末字节类别{label}）"
            );
        }
        drop(gw);
    }
}

/// AC-1 / AC-2 十六进制文本文件形式：64 位十六进制总钥匙文本带结尾换行或空白，
/// 解码后末字节为六类 ASCII 空白之一，仍应被接受并可用完整 32 字节解密。
/// 设计边界：原始二进制 32 字节密钥文件末字节空白按 AC-2 保留去尾空白，不纳入 AC-1。
#[tokio::test]
async fn hex_kek_file_with_newline_accepts_whitespace_last_byte() {
    for last in WS_LAST_BYTES {
        let label = ws_label(last);
        let key = key_with_last_byte(last);
        let key_hex = hex_key(&key);
        let secret = format!("sk-kek-file-{last:02x}-secret-0123456789");
        let dir = TempDir::new(&format!("file-hex-{last:02x}"));
        let registry = new_registry(&dir.path).await;
        seed_provider(&registry, "p-kek").await;
        let key_path = dir.path.join("kek.hex");
        std::fs::write(&key_path, format!("{key_hex}\n")).expect("写十六进制总钥匙文件");
        let path_text = key_path.to_string_lossy().into_owned();
        let outcome = apply_set_secret(
            &registry,
            "p-kek",
            &secret,
            &[("AGW_KEK", ""), ("AGW_KEK_FILE", path_text.as_str())],
        )
        .await;
        assert_eq!(
            outcome.code,
            Some(0),
            "带结尾换行的十六进制总钥匙文件（解码末字节类别{label}）应可用，输出已脱敏：{}",
            sanitize(&outcome.combined())
        );
        let stored = read_stored_secret(&registry, "p-kek").await;
        let ciphertext = stored.ciphertext.expect("密文应落库");
        assert!(
            open_with_key(&key, &ciphertext).as_deref() == Some(secret.as_str()),
            "完整 32 字节密钥应能解密且结果与保存前一致（末字节类别{label}）"
        );
        for forbidden in [key_hex.as_str(), &key_hex[..62], secret.as_str()] {
            assert!(
                !outcome.combined().contains(forbidden),
                "apply 输出不得包含总钥匙或凭据明文（十六进制文件，末字节类别{label}）"
            );
        }
    }
}

/// AC-2：末字节非空白的合法总钥匙与固定既有密文样本保持可解；网关加载既有密文
/// 并向假上游发送解密后的凭据，行为不回归。
#[tokio::test]
async fn gateway_loads_non_whitespace_kek_and_legacy_ciphertext_unchanged() {
    let key = key_from_hex(LEGACY_KEY_HEX);
    assert!(
        open_with_key(&key, LEGACY_SEALED_HEX).as_deref() == Some(LEGACY_PLAIN),
        "静态既有密文样本应能用完整密钥解开"
    );
    let secret = "sk-kek-nonws-secret-0123456789";

    let dir = TempDir::new("legacy-apply");
    let registry = new_registry(&dir.path).await;
    seed_provider(&registry, "p-kek").await;
    let outcome = apply_set_secret(
        &registry,
        "p-kek",
        secret,
        &[("AGW_KEK", LEGACY_KEY_HEX), ("AGW_KEK_FILE", "")],
    )
    .await;
    assert_eq!(
        outcome.code,
        Some(0),
        "末字节非空白的合法总钥匙应能加密保存凭据：输出已脱敏：{}",
        sanitize(&outcome.combined())
    );
    let stored = read_stored_secret(&registry, "p-kek").await;
    assert!(
        open_with_key(&key, &stored.ciphertext.expect("密文应落库")).as_deref() == Some(secret),
        "非空白末字节总钥匙应能解密保存的凭据"
    );
    for forbidden in [LEGACY_KEY_HEX, secret] {
        assert!(
            !outcome.combined().contains(forbidden),
            "apply 输出不得包含总钥匙或凭据明文"
        );
    }

    let (upstream, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .and(header("x-api-key", LEGACY_PLAIN))
        .respond_with(ResponseTemplate::new(200).set_body_raw(MESSAGES_OK_BODY, "application/json"))
        .mount(&upstream)
        .await;
    let dir = TempDir::new("legacy-load");
    let registry = new_registry(&dir.path).await;
    seed_provider(&registry, "p-legacy").await;
    db_exec(
        &registry,
        &format!(
            "UPDATE providers SET credential_mode = 'stored', credential_ciphertext = '{LEGACY_SEALED_HEX}', credential_fingerprint = 'legacy-fp', credential_hint = 'sk-l…6789' WHERE id = 'p-legacy'"
        ),
    )
    .await;
    seed_endpoint(&registry, "d-legacy", "p-legacy", "m-legacy", &base).await;
    let admin = random_token();
    let registry_text = registry.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_text.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("AGW_KEK", LEGACY_KEY_HEX),
            ("AGW_KEK_FILE", ""),
        ],
    )
    .await;
    let snapshot = get_snapshot(&gw, &admin).await;
    let snapshot_safe = sanitize(&snapshot.to_string());
    assert_eq!(
        snapshot["diagnostics"],
        json!([]),
        "既有密文应在非空白末字节总钥匙下正常加载：{snapshot_safe}"
    );
    let (status, body) = send_messages(&gw, "m-legacy").await;
    let body_safe = sanitize(&body);
    assert_eq!(status, 200, "既有密文凭据应可用于请求：{body_safe}");
    let requests = upstream.received_requests().await.expect("读取假上游请求");
    assert_eq!(requests.len(), 1);
    let sent_key = requests[0]
        .headers
        .get("x-api-key")
        .and_then(|value| value.to_str().ok());
    assert!(sent_key == Some(LEGACY_PLAIN), "既有密文应解出原凭据");
    let log = read_log(&gw).await;
    for forbidden in [LEGACY_KEY_HEX, LEGACY_PLAIN] {
        assert!(!log.contains(forbidden), "网关日志不得包含总钥匙或凭据明文");
    }
}

/// AC-2：文本/文件总钥匙尾随空白仍先去除再使用（非空白与空白末字节两类），
/// 32 字节非空白原始钥匙加装饰换行仍接受。
#[tokio::test]
async fn text_and_file_kek_with_trailing_whitespace_are_trimmed_and_usable() {
    let plain = "sk-kek-trim-0123456789";
    let legacy_key = key_from_hex(LEGACY_KEY_HEX);

    for suffix in ["\n", " \t\r\n", "\n\n"] {
        let dir = TempDir::new("trim-text-nonws");
        let registry = new_registry(&dir.path).await;
        seed_provider(&registry, "p-kek").await;
        let env_value = format!("{LEGACY_KEY_HEX}{suffix}");
        let outcome = apply_set_secret(
            &registry,
            "p-kek",
            plain,
            &[("AGW_KEK", env_value.as_str()), ("AGW_KEK_FILE", "")],
        )
        .await;
        assert_eq!(
            outcome.code,
            Some(0),
            "带尾随空白的非空白末字节文本总钥匙应可用（尾部 {suffix:?}）：输出已脱敏：{}",
            sanitize(&outcome.combined())
        );
        let stored = read_stored_secret(&registry, "p-kek").await;
        assert!(
            open_with_key(&legacy_key, &stored.ciphertext.expect("密文应落库")).as_deref()
                == Some(plain),
            "带尾随空白的文本总钥匙应能解密保存的凭据"
        );
        assert!(!outcome.combined().contains(LEGACY_KEY_HEX));
    }

    for last in WS_LAST_BYTES {
        let label = ws_label(last);
        let key = key_with_last_byte(last);
        let hex = hex_key(&key);
        let dir = TempDir::new(&format!("trim-text-ws-{last:02x}"));
        let registry = new_registry(&dir.path).await;
        seed_provider(&registry, "p-kek").await;
        let env_value = format!("{hex}\t\r\n");
        let outcome = apply_set_secret(
            &registry,
            "p-kek",
            plain,
            &[("AGW_KEK", env_value.as_str()), ("AGW_KEK_FILE", "")],
        )
        .await;
        assert_eq!(
            outcome.code,
            Some(0),
            "解码末字节类别{label}的文本总钥匙带尾随空白应可用：输出已脱敏：{}",
            sanitize(&outcome.combined())
        );
        let stored = read_stored_secret(&registry, "p-kek").await;
        assert!(
            open_with_key(&key, &stored.ciphertext.expect("密文应落库")).as_deref() == Some(plain),
            "末字节类别{label}的总钥匙带尾随空白应能解密保存的凭据"
        );

        let dir = TempDir::new(&format!("trim-file-ws-{last:02x}"));
        let registry = new_registry(&dir.path).await;
        seed_provider(&registry, "p-kek").await;
        let key_path = dir.path.join("kek.hex");
        std::fs::write(&key_path, format!("{hex}\n")).expect("写总钥匙文件");
        let path_text = key_path.to_string_lossy().into_owned();
        let outcome = apply_set_secret(
            &registry,
            "p-kek",
            plain,
            &[("AGW_KEK", ""), ("AGW_KEK_FILE", path_text.as_str())],
        )
        .await;
        assert_eq!(
            outcome.code,
            Some(0),
            "带结尾换行的十六进制总钥匙文件（解码末字节类别{label}）应可用：输出已脱敏：{}",
            sanitize(&outcome.combined())
        );
        let stored = read_stored_secret(&registry, "p-kek").await;
        assert!(
            open_with_key(&key, &stored.ciphertext.expect("密文应落库")).as_deref() == Some(plain),
            "末字节类别{label}的十六进制文件总钥匙应能解密保存的凭据"
        );
    }

    for suffix in [" \t", "\r\n", "\n\n"] {
        let dir = TempDir::new("trim-file-nonws");
        let registry = new_registry(&dir.path).await;
        seed_provider(&registry, "p-kek").await;
        let key_path = dir.path.join("kek.hex");
        std::fs::write(&key_path, format!("{LEGACY_KEY_HEX}{suffix}")).expect("写总钥匙文件");
        let path_text = key_path.to_string_lossy().into_owned();
        let outcome = apply_set_secret(
            &registry,
            "p-kek",
            plain,
            &[("AGW_KEK", ""), ("AGW_KEK_FILE", path_text.as_str())],
        )
        .await;
        assert_eq!(
            outcome.code,
            Some(0),
            "带尾随空白的非空白末字节十六进制文件应可用（尾部 {suffix:?}）：输出已脱敏：{}",
            sanitize(&outcome.combined())
        );
        let stored = read_stored_secret(&registry, "p-kek").await;
        assert!(
            open_with_key(&legacy_key, &stored.ciphertext.expect("密文应落库")).as_deref()
                == Some(plain),
            "带尾随空白的非空白末字节文件总钥匙应能解密保存的凭据"
        );
    }

    let dir = TempDir::new("trim-raw-newline");
    let registry = new_registry(&dir.path).await;
    seed_provider(&registry, "p-kek").await;
    let mut raw_with_newline = legacy_key.to_vec();
    raw_with_newline.push(b'\n');
    let key_path = dir.path.join("kek.raw");
    std::fs::write(&key_path, &raw_with_newline).expect("写原始总钥匙加换行");
    let path_text = key_path.to_string_lossy().into_owned();
    let outcome = apply_set_secret(
        &registry,
        "p-kek",
        plain,
        &[("AGW_KEK", ""), ("AGW_KEK_FILE", path_text.as_str())],
    )
    .await;
    assert_eq!(
        outcome.code,
        Some(0),
        "32 字节非空白原始总钥匙加装饰换行仍应接受：输出已脱敏：{}",
        sanitize(&outcome.combined())
    );
    let stored = read_stored_secret(&registry, "p-kek").await;
    assert!(
        open_with_key(&legacy_key, &stored.ciphertext.expect("密文应落库")).as_deref()
            == Some(plain),
        "32 字节非空白原始总钥匙加装饰换行应能解密保存的凭据"
    );
}

/// AC-2：长度不足、超长（含有效 32 字节前缀也不得截短）、奇数位、非法编码与空值
/// 都失败关闭，不产生写操作；错误信息含总钥匙说明但不回显总钥匙或凭据明文。
#[tokio::test]
async fn invalid_kek_samples_fail_closed_without_echoing_or_writing() {
    let secret = "sk-kek-invalid-write-0123456789";
    let text_cases: Vec<(&str, String)> = vec![
        ("31 字节十六进制（62 位）", "ab".repeat(31)),
        (
            "31 字节且末字节为空白（62 位）",
            format!("{}20", "ab".repeat(30)),
        ),
        (
            "33 字节十六进制（66 位，不得截短为 32 字节）",
            format!("{}00", "ab".repeat(32)),
        ),
        ("奇数位 63 位", format!("{}2", "ab".repeat(31))),
        ("奇数位 65 位", format!("{}0", "ab".repeat(32))),
        ("非十六进制字符", "zz".repeat(32)),
        ("空值", String::new()),
        ("仅空白", " \t\r\n".to_string()),
    ];
    for (label, sample) in &text_cases {
        let dir = TempDir::new("invalid-text");
        let registry = new_registry(&dir.path).await;
        seed_provider(&registry, "p-kek").await;
        let outcome = apply_set_secret(
            &registry,
            "p-kek",
            secret,
            &[("AGW_KEK", sample.as_str()), ("AGW_KEK_FILE", "")],
        )
        .await;
        assert_ne!(outcome.code, Some(0), "{label} 必须失败关闭");
        let combined = outcome.combined();
        assert!(
            combined.contains("总钥匙"),
            "{label} 的错误应指出总钥匙（输出不打印）"
        );
        if !sample.is_empty() {
            assert!(
                !combined.contains(sample.as_str()),
                "{label} 的错误不得回显总钥匙内容"
            );
        }
        assert!(
            !combined.contains("abababab"),
            "{label} 的错误不得回显总钥匙片段"
        );
        assert!(!combined.contains(secret), "{label} 的错误不得回显凭据明文");
        let stored = read_stored_secret(&registry, "p-kek").await;
        assert!(
            stored.ciphertext.is_none(),
            "{label} 非法总钥匙不得产生写操作"
        );
        assert!(stored.mode.is_none(), "{label} 非法总钥匙不得改变凭证模式");
    }

    let mut short_whitespace = vec![0x41_u8; 30];
    short_whitespace.push(b'\n');
    let mut raw_cases: Vec<(String, Vec<u8>)> = vec![
        ("31 字节原始值".to_string(), vec![0x41; 31]),
        ("31 字节原始值末尾空白".to_string(), short_whitespace),
        ("33 字节原始值".to_string(), vec![0x41; 33]),
        ("空文件".to_string(), Vec::new()),
        (
            "62 位十六进制文件".to_string(),
            "ab".repeat(31).into_bytes(),
        ),
        (
            "66 位十六进制文件".to_string(),
            format!("{}00", "ab".repeat(32)).into_bytes(),
        ),
        ("非十六进制文件".to_string(), "zz".repeat(32).into_bytes()),
    ];
    // 设计边界：原始二进制 32 字节密钥文件末字节空白按 AC-2 保留去尾空白、不纳入 AC-1，
    // 不要求支持。既有空白判定不把垂直制表当空白，这里也不对原始文件的垂直制表设断言，
    // 避免把未纳入范围的原始文件行为锁死。
    for last in WS_LAST_BYTES.into_iter().filter(|byte| *byte != 0x0b) {
        raw_cases.push((
            format!(
                "32 字节原始值末字节类别{}（按 AC-2 去尾空白，不纳入 AC-1）",
                ws_label(last)
            ),
            key_with_last_byte(last).to_vec(),
        ));
    }
    for (label, sample) in &raw_cases {
        let dir = TempDir::new("invalid-file");
        let registry = new_registry(&dir.path).await;
        seed_provider(&registry, "p-kek").await;
        let key_path = dir.path.join("kek.bad");
        std::fs::write(&key_path, sample).expect("写非法总钥匙文件");
        let path_text = key_path.to_string_lossy().into_owned();
        let outcome = apply_set_secret(
            &registry,
            "p-kek",
            secret,
            &[("AGW_KEK", ""), ("AGW_KEK_FILE", path_text.as_str())],
        )
        .await;
        assert_ne!(outcome.code, Some(0), "{label} 必须失败关闭");
        let combined = outcome.combined();
        assert!(
            combined.contains("总钥匙"),
            "{label} 的错误应指出总钥匙（输出不打印）"
        );
        if let Ok(text) = std::str::from_utf8(sample) {
            if !text.is_empty() {
                assert!(!combined.contains(text), "{label} 的错误不得回显文件内容");
            }
        }
        assert!(
            !combined.contains("abababab"),
            "{label} 的错误不得回显总钥匙片段"
        );
        assert!(!combined.contains(secret), "{label} 的错误不得回显凭据明文");
        let stored = read_stored_secret(&registry, "p-kek").await;
        assert!(
            stored.ciphertext.is_none(),
            "{label} 非法总钥匙不得产生写操作"
        );
    }

    let dir = TempDir::new("invalid-empty-env");
    let registry = new_registry(&dir.path).await;
    seed_provider(&registry, "p-kek").await;
    let outcome = apply_set_secret(
        &registry,
        "p-kek",
        secret,
        &[("AGW_KEK", ""), ("AGW_KEK_FILE", "")],
    )
    .await;
    assert_ne!(outcome.code, Some(0), "空总钥匙必须失败关闭");
    assert!(
        outcome.combined().contains("总钥匙"),
        "空总钥匙错误应指出总钥匙（输出不打印）"
    );
    assert!(read_stored_secret(&registry, "p-kek")
        .await
        .ciphertext
        .is_none());
}

/// AC-2 / 设计回归：`admin import-credentials` 在合法非空白末字节总钥匙下退出码 0，
/// 非法总钥匙下退出码 4 且错误 JSON 前缀/字段不变，错误不回显总钥匙或凭据明文、不写库。
#[tokio::test]
async fn import_credentials_cli_keeps_exit_codes_and_error_prefix_for_valid_and_invalid_kek() {
    let secret = "sk-kek-import-cli-0123456789";
    let dir = TempDir::new("import-valid");
    let registry = new_registry(&dir.path).await;
    seed_provider(&registry, "p-import").await;
    db_exec(
        &registry,
        "UPDATE providers SET credential_ref = 'KEK_IMPORT_TEST_KEY' WHERE id = 'p-import'",
    )
    .await;
    let registry_text = registry.to_string_lossy().into_owned();
    let outcome = run_gateway_bin(
        &[
            "admin",
            "import-credentials",
            "--registry",
            registry_text.as_str(),
        ],
        None,
        &[
            ("AGW_KEK", LEGACY_KEY_HEX),
            ("AGW_KEK_FILE", ""),
            ("KEK_IMPORT_TEST_KEY", secret),
        ],
    )
    .await;
    assert_eq!(
        outcome.code,
        Some(0),
        "import-credentials 合法总钥匙应成功，输出已脱敏：{}",
        sanitize(&outcome.combined())
    );
    let report: Value =
        serde_json::from_str(&outcome.stdout).expect("import-credentials 报告 JSON");
    assert_eq!(report["ok"], json!(true));
    assert_eq!(report["mode"], json!("import-credentials"));
    let stored = read_stored_secret(&registry, "p-import").await;
    assert!(
        open_with_key(
            &key_from_hex(LEGACY_KEY_HEX),
            &stored.ciphertext.expect("密文应落库")
        )
        .as_deref()
            == Some(secret),
        "import-credentials 保存的密文应能用完整密钥解开"
    );
    for forbidden in [LEGACY_KEY_HEX, secret] {
        assert!(
            !outcome.combined().contains(forbidden),
            "import-credentials 输出不得包含总钥匙或凭据明文"
        );
    }

    let dir = TempDir::new("import-invalid");
    let registry = new_registry(&dir.path).await;
    seed_provider(&registry, "p-import").await;
    db_exec(
        &registry,
        "UPDATE providers SET credential_ref = 'KEK_IMPORT_TEST_KEY' WHERE id = 'p-import'",
    )
    .await;
    let bad_key = "ab".repeat(31);
    let registry_text = registry.to_string_lossy().into_owned();
    let outcome = run_gateway_bin(
        &[
            "admin",
            "import-credentials",
            "--registry",
            registry_text.as_str(),
        ],
        None,
        &[
            ("AGW_KEK", bad_key.as_str()),
            ("AGW_KEK_FILE", ""),
            ("KEK_IMPORT_TEST_KEY", secret),
        ],
    )
    .await;
    assert_eq!(
        outcome.code,
        Some(4),
        "import-credentials 非法总钥匙应退出码 4，输出已脱敏：{}",
        sanitize(&outcome.combined())
    );
    let report: Value =
        serde_json::from_str(&outcome.stdout).expect("import-credentials 错误 JSON");
    assert_eq!(report["mode"], json!("import-credentials"));
    assert_eq!(report["ok"], json!(false));
    let error = report["error"].as_str().expect("error 字段");
    assert!(error.contains("总钥匙"), "错误应指出总钥匙（输出不打印）");
    assert!(!error.contains(bad_key.as_str()), "错误不得回显总钥匙内容");
    assert!(!error.contains(secret), "错误不得回显凭据明文");
    assert!(read_stored_secret(&registry, "p-import")
        .await
        .ciphertext
        .is_none());
}
