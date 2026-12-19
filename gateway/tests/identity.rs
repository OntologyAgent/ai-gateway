//! 主题1 身份解析的黑盒证明：真实子进程 + 临时 SQLite key 库 + wiremock 假上游。
//!
//! 覆盖：有效 key 到达上游；未知 key / 静态 token / 链不完整一律 401 且上游零请求；
//! key 库打不开或缺表时启动失败；未声明 key 库时行为不变；日志与响应体零泄露；
//! 带到期时间的 key：没到点照常，到点 401 且原因 key_expired，格式坏 401 且原因 key_expiry_invalid，
//! 已吊销优先于已过期，改了库里的到期值下一个请求就按新值判。
mod common;

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use common::{gateway_bin, mock_upstream, random_token, spawn_gateway, TestGateway};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqliteJournalMode, SqlitePoolOptions};
use sqlx::SqlitePool;
use wiremock::MockServer;

#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;

// ─── 夹具：临时 key 库 ───────────────────────────────────────────────────────

const CREATE_VIRTUAL_KEYS: &str = "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL)";
const CREATE_SUBJECTS: &str = "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL)";
const CREATE_ORGANIZATIONS: &str = "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)";

struct OrgSeed {
    id: &'static str,
    tenant: &'static str,
    kind: &'static str,
    enabled: bool,
}

struct SubjectSeed {
    id: &'static str,
    tenant: &'static str,
    kind: &'static str,
    org_id: &'static str,
    enabled: bool,
}

struct KeySeed {
    id: &'static str,
    tenant: &'static str,
    subject_id: &'static str,
    plaintext: &'static str,
    enabled: bool,
}

/// 测试用的 key 明文。故意取得很 distinctive，泄露断言好查。
const KEY_ALPHA: &str = "aigateway-test-key-alpha-0123456789";
const KEY_BETA: &str = "aigateway-test-key-beta-9876543210";
const KEY_DISABLED: &str = "aigateway-test-key-disabled-1111";
const KEY_ORG_DISABLED: &str = "aigateway-test-key-orgdisabled-2222";
const KEY_TENANT: &str = "aigateway-test-key-tenant-3333";
const KEY_BAD_SUBJECT_KIND: &str = "aigateway-test-key-subjectkind-4444";
const KEY_ORG_MISSING: &str = "aigateway-test-key-orgmissing-5555";
const KEY_SUBJECT_DISABLED: &str = "aigateway-test-key-subjectdisabled-6666";
const KEY_BAD_ORG_KIND: &str = "aigateway-test-key-orgkind-7777";
const KEY_SUBJECT_MISSING: &str = "aigateway-test-key-subjectmissing-8888";
const KEY_SIBLING: &str = "aigateway-test-key-sibling-9999";

fn key_hash(plaintext: &str) -> String {
    let digest = Sha256::digest(plaintext.as_bytes());
    digest.iter().map(|b| format!("{b:02x}")).collect()
}

/// 临时 key 库文件。Drop 时删除。
struct TempDb {
    path: PathBuf,
}

impl TempDb {
    fn as_env(&self) -> String {
        self.path.to_string_lossy().into_owned()
    }
}

impl Drop for TempDb {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
        // WAL 模式的伴随文件一并清理（失败不影响测试结论）。
        for suffix in ["-wal", "-shm"] {
            let _ = std::fs::remove_file(format!("{}{suffix}", self.path.display()));
        }
    }
}

/// 建库并写入种子数据。`tables` 决定建哪几张表——用来构造「缺表」。
async fn build_db(
    tables: &[&str],
    orgs: &[OrgSeed],
    subjects: &[SubjectSeed],
    keys: &[KeySeed],
) -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-keys-{}.db",
        uuid::Uuid::new_v4().simple()
    ));
    let options = SqliteConnectOptions::new()
        .filename(&path)
        .create_if_missing(true);
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(options)
        .await
        .expect("open fixture db");

    for (name, sql) in [
        ("virtual_keys", CREATE_VIRTUAL_KEYS),
        ("subjects", CREATE_SUBJECTS),
        ("organizations", CREATE_ORGANIZATIONS),
    ] {
        if tables.contains(&name) {
            sqlx::query(sql).execute(&pool).await.expect("create table");
        }
    }

    for org in orgs {
        sqlx::query(
            "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES (?1, ?2, ?3, ?4)",
        )
        .bind(org.id)
        .bind(org.tenant)
        .bind(org.kind)
        .bind(i64::from(org.enabled))
        .execute(&pool)
        .await
        .expect("insert organization");
    }
    for subject in subjects {
        sqlx::query(
            "INSERT INTO subjects (id, tenant_id, kind, org_id, enabled) VALUES (?1, ?2, ?3, ?4, ?5)",
        )
        .bind(subject.id)
        .bind(subject.tenant)
        .bind(subject.kind)
        .bind(subject.org_id)
        .bind(i64::from(subject.enabled))
        .execute(&pool)
        .await
        .expect("insert subject");
    }
    for key in keys {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled) VALUES (?1, ?2, ?3, ?4, ?5)",
        )
        .bind(key.id)
        .bind(key.tenant)
        .bind(key.subject_id)
        .bind(key_hash(key.plaintext))
        .bind(i64::from(key.enabled))
        .execute(&pool)
        .await
        .expect("insert key");
    }

    pool.close().await;
    TempDb { path }
}

fn healthy_org() -> OrgSeed {
    OrgSeed {
        id: "o1",
        tenant: "t1",
        kind: "internal",
        enabled: true,
    }
}

fn healthy_subject() -> SubjectSeed {
    SubjectSeed {
        id: "u1",
        tenant: "t1",
        kind: "person",
        org_id: "o1",
        enabled: true,
    }
}

fn healthy_keys() -> Vec<KeySeed> {
    vec![
        KeySeed {
            id: "k1",
            tenant: "t1",
            subject_id: "u1",
            plaintext: KEY_ALPHA,
            enabled: true,
        },
        KeySeed {
            id: "k2",
            tenant: "t1",
            subject_id: "u1",
            plaintext: KEY_BETA,
            enabled: true,
        },
    ]
}

/// 一张完整可用的 key 库：组织 o1、主体 u1（person）、两把 key。
async fn healthy_db() -> TempDb {
    build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[healthy_org()],
        &[healthy_subject()],
        &healthy_keys(),
    )
    .await
}

// ─── 断言助手 ────────────────────────────────────────────────────────────────

fn probe() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

async fn spawn_with_keys(db: &TempDb) -> (MockServer, TestGateway) {
    let (up, base) = mock_upstream().await;
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", &db.as_env()),
        ],
    )
    .await;
    (up, gw)
}

/// 401 且上游零请求；响应体不得回显任何 key 材料。
async fn assert_401_and_upstream_untouched(
    gw: &TestGateway,
    upstream: &MockServer,
    auth: Option<(&str, String)>,
    secrets: &[&str],
) {
    let mut req = probe().post(format!("{}/v1/messages", gw.base)).body("{}");
    if let Some((k, v)) = auth {
        req = req.header(k, v);
    }
    let resp = req.send().await.expect("send");
    assert_eq!(resp.status(), reqwest::StatusCode::UNAUTHORIZED);
    assert!(
        resp.headers().get("x-request-id").is_some(),
        "401 must carry x-request-id"
    );
    let body = resp.text().await.expect("body");
    for secret in secrets {
        assert!(!body.contains(secret), "401 body must not echo {secret}");
    }
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        0,
        "upstream must NOT be touched"
    );
}

/// 阳性对照：正确 key 时上游确实收到请求。
async fn assert_key_reaches_upstream(gw: &TestGateway, upstream: &MockServer, key: &str) {
    use wiremock::{matchers::method, Mock, ResponseTemplate};
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok":true})))
        .expect(1)
        .mount(upstream)
        .await;
    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .body("{}")
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
    upstream.verify().await;
}

/// 预期启动失败：`spawn` + `try_wait` 轮询 + 10 秒上限，绝不挂死。
fn run_gateway_expect_failure(extra: &[(&str, &str)]) -> (bool, String) {
    let token = random_token();
    let upstream_key = random_token();
    let mut child = Command::new(gateway_bin())
        .env_clear()
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .env("GATEWAY_TOKEN", &token)
        .env("DEEPSEEK_API_KEY", &upstream_key)
        .envs(extra.iter().copied())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn gateway binary");

    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    panic!("网关 10s 内没有退出——它本应启动失败");
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(e) => panic!("try_wait 失败: {e}"),
        }
    }
    let out = child.wait_with_output().expect("collect gateway output");
    (
        out.status.success(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    )
}

// ─── 成功路径 ────────────────────────────────────────────────────────────────

#[tokio::test]
async fn valid_key_reaches_upstream() {
    let db = healthy_db().await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_ALPHA).await;
}

// ─── 可选默认归属列（主题2 WP01）──────────────────────────────────────────────
//
// 既有用例的建表语句**不改**——它们全部走「旧库无三列」路径，本身就是兼容性回归证明。
// 这里补「带三列」的库也能启动并解析；归属值本身要到 WP02 的事件里才可见，
// 读取正确性由 store_sqlite.rs 的适配器测试直接断言。

/// 模拟管理面给旧库补列，并写入绑定值。
async fn add_attribution_columns(db: &TempDb, values: Option<(&str, &str, &str)>) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(&db.path))
        .await
        .expect("reopen fixture db");
    for column in [
        "default_project_id",
        "default_application_id",
        "default_tool_id",
    ] {
        sqlx::query(&format!(
            "ALTER TABLE virtual_keys ADD COLUMN {column} TEXT"
        ))
        .execute(&pool)
        .await
        .expect("add optional column");
    }
    if let Some((project, application, tool)) = values {
        sqlx::query("UPDATE virtual_keys SET default_project_id=?1, default_application_id=?2, default_tool_id=?3")
            .bind(project)
            .bind(application)
            .bind(tool)
            .execute(&pool)
            .await
            .expect("seed attribution");
    }
    pool.close().await;
}

#[tokio::test]
async fn db_with_attribution_bindings_reaches_upstream() {
    let db = healthy_db().await;
    add_attribution_columns(&db, Some(("proj-1", "app-1", "tool-1"))).await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_ALPHA).await;
}

#[tokio::test]
async fn db_with_null_attribution_reaches_upstream() {
    let db = healthy_db().await;
    add_attribution_columns(&db, None).await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_ALPHA).await;
}

#[tokio::test]
async fn db_with_invalid_attribution_binding_still_reaches_upstream() {
    // 库里的非法绑定值视同无绑定，**不得**影响身份解析与启动。
    let db = healthy_db().await;
    add_attribution_columns(&db, Some(("bad binding", "app-1", "tool-1"))).await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_ALPHA).await;
}

// ─── 到期时间（key-lifecycle WP01）──────────────────────────────────────────
//
// 上面既有用例的密钥表**没有到期列**（老库），它们本身就是「老库零回归」的证明，一个字没改。
// 这里用带 `expires_at` 列的建表语句另建一种库；到期值由夹具直接写库——签发是 WP02 的事，
// 这个包里没有任何签发路径。「恰好等于到期时刻」这类边界在 validate_chain 的单测里用显式的
// 「现在」钉死；这里只验粗粒度（未来 / 过去 / 坏格式），不靠休眠卡点。

/// 带 `expires_at` 列的密钥表：建库脚本建全的形态。核心五列与 [`CREATE_VIRTUAL_KEYS`] 逐字相同。
const CREATE_VIRTUAL_KEYS_WITH_EXPIRY: &str = "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, expires_at TEXT)";

/// 一把带到期时间的密钥。到期值**原样**写库：是规范写法还是坏格式，由用例决定；
/// `None` 写进去是 NULL，表示永不过期。
struct ExpiringKey {
    id: &'static str,
    plaintext: &'static str,
    enabled: bool,
    expires_at: Option<&'static str>,
}

const KEY_NOT_YET_EXPIRED: &str = "aigateway-test-key-notyetexpired-1111";
const KEY_NEVER_EXPIRES: &str = "aigateway-test-key-neverexpires-2222";
const KEY_EXPIRED: &str = "aigateway-test-key-expired-3333";
const KEY_EXPIRY_INVALID: &str = "aigateway-test-key-expiryinvalid-4444";
const KEY_REVOKED_AND_EXPIRED: &str = "aigateway-test-key-revokedexpired-5555";

/// 到期值取得足够远，不依赖机器时钟的精确值。
const EXPIRY_FUTURE: &str = "2999-12-31T23:59:59Z";
const EXPIRY_PAST: &str = "2000-01-01T00:00:00Z";
/// 手工改库时漏了时区的典型写法：读不出来。
const EXPIRY_WITHOUT_ZONE: &str = "2000-01-01 00:00:00";

/// 建库：组织 o1、主体 u1（都启用，租户 t1），密钥各带自己的到期值。
async fn build_db_with_expiry(keys: &[ExpiringKey]) -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-keys-{}.db",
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
        .expect("open fixture db");
    for sql in [
        CREATE_ORGANIZATIONS,
        CREATE_SUBJECTS,
        CREATE_VIRTUAL_KEYS_WITH_EXPIRY,
    ] {
        sqlx::query(sql).execute(&pool).await.expect("create table");
    }
    sqlx::query("INSERT INTO organizations VALUES ('o1','t1','internal',1)")
        .execute(&pool)
        .await
        .expect("insert organization");
    sqlx::query("INSERT INTO subjects VALUES ('u1','t1','person','o1',1)")
        .execute(&pool)
        .await
        .expect("insert subject");
    for key in keys {
        sqlx::query("INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, expires_at) VALUES (?1, 't1', 'u1', ?2, ?3, ?4)")
            .bind(key.id)
            .bind(key_hash(key.plaintext))
            .bind(i64::from(key.enabled))
            .bind(key.expires_at)
            .execute(&pool)
            .await
            .expect("insert key");
    }
    pool.close().await;
    TempDb { path }
}

/// 日志里的身份错误事件必须标了 `reason`，而且没出现 `others` 里的任何一个——原因要分得开。
async fn assert_identity_reason(gw: &TestGateway, reason: &str, others: &[&str]) {
    let log = common::read_log(gw).await;
    assert!(
        log.contains(reason),
        "身份错误事件应标明原因 {reason}: {log}"
    );
    for other in others {
        assert!(
            !log.contains(other),
            "原因 {reason} 不得与 {other} 混在一起: {log}"
        );
    }
}

/// 用这把密钥打一次 `/v1/messages`，返回（状态码, 响应体）。
async fn post_with(gw: &TestGateway, key: &str) -> (reqwest::StatusCode, String) {
    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .body("{}")
        .send()
        .await
        .expect("send");
    let status = resp.status();
    (status, resp.text().await.expect("body"))
}

/// 一把带未来到期、一把到期值为 NULL：都没到点，照常到达上游。列在、值为空就是永不过期。
#[tokio::test]
async fn keys_that_have_not_expired_reach_upstream() {
    let db = build_db_with_expiry(&[
        ExpiringKey {
            id: "k-future",
            plaintext: KEY_NOT_YET_EXPIRED,
            enabled: true,
            expires_at: Some(EXPIRY_FUTURE),
        },
        ExpiringKey {
            id: "k-null",
            plaintext: KEY_NEVER_EXPIRES,
            enabled: true,
            expires_at: None,
        },
    ])
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_NOT_YET_EXPIRED).await;
    // 上一条断言挂的桩期望恰好一次，第二条请求之前先清掉它。
    up.reset().await;
    assert_key_reaches_upstream(&gw, &up, KEY_NEVER_EXPIRES).await;
}

/// 到了点：401、上游零请求、日志原因 key_expired；响应体与其它认证失败**逐字相同**，不透露原因。
#[tokio::test]
async fn expired_key_is_rejected_without_touching_upstream_or_saying_why() {
    let db = build_db_with_expiry(&[ExpiringKey {
        id: "k-expired",
        plaintext: KEY_EXPIRED,
        enabled: true,
        expires_at: Some(EXPIRY_PAST),
    }])
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_EXPIRED}"))),
        &[KEY_EXPIRED],
    )
    .await;
    assert_identity_reason(&gw, "key_expired", &["key_expiry_invalid"]).await;

    // 不向调用端透露原因：和一把根本不存在的密钥得到的 401 一模一样。
    let (expired_status, expired_body) = post_with(&gw, KEY_EXPIRED).await;
    let unknown = format!("aigateway-unknown-{}", random_token());
    let (unknown_status, unknown_body) = post_with(&gw, &unknown).await;
    assert_eq!(expired_status, reqwest::StatusCode::UNAUTHORIZED);
    assert_eq!(expired_status, unknown_status);
    assert_eq!(
        expired_body, unknown_body,
        "过期的 401 不得与其它认证失败不同"
    );
    for leaked in ["expired", "expiry", KEY_EXPIRED] {
        assert!(
            !expired_body.contains(leaked),
            "401 body 泄露了 {leaked}: {expired_body}"
        );
    }
}

/// 库里的到期时间读不出来：同样 401、上游零请求，但日志原因与「已过期」分得开。
#[tokio::test]
async fn key_with_an_unreadable_expiry_fails_closed_under_its_own_reason() {
    let db = build_db_with_expiry(&[ExpiringKey {
        id: "k-invalid",
        plaintext: KEY_EXPIRY_INVALID,
        enabled: true,
        expires_at: Some(EXPIRY_WITHOUT_ZONE),
    }])
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_EXPIRY_INVALID}"))),
        &[KEY_EXPIRY_INVALID],
    )
    .await;
    assert_identity_reason(&gw, "key_expiry_invalid", &["key_expired"]).await;
}

/// 既吊销又过期：日志报「已吊销」，不被「已过期」盖掉。
#[tokio::test]
async fn revoked_key_with_a_past_expiry_is_reported_as_revoked() {
    let db = build_db_with_expiry(&[ExpiringKey {
        id: "k-revoked",
        plaintext: KEY_REVOKED_AND_EXPIRED,
        enabled: false,
        expires_at: Some(EXPIRY_PAST),
    }])
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_REVOKED_AND_EXPIRED}"))),
        &[KEY_REVOKED_AND_EXPIRED],
    )
    .await;
    assert_identity_reason(&gw, "key_disabled", &["key_expired"]).await;
}

/// 库里的到期值被手工改了：下一个请求就按新值判，不缓存、不重启。
#[tokio::test]
async fn editing_the_stored_expiry_takes_effect_on_the_next_request() {
    let db = build_db_with_expiry(&[ExpiringKey {
        id: "k-edited",
        plaintext: KEY_NOT_YET_EXPIRED,
        enabled: true,
        expires_at: Some(EXPIRY_FUTURE),
    }])
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_NOT_YET_EXPIRED).await;

    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(&db.path))
        .await
        .expect("reopen fixture db");
    sqlx::query("UPDATE virtual_keys SET expires_at=?1 WHERE id='k-edited'")
        .bind(EXPIRY_PAST)
        .execute(&pool)
        .await
        .expect("move the expiry into the past");
    pool.close().await;

    up.reset().await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_NOT_YET_EXPIRED}"))),
        &[KEY_NOT_YET_EXPIRED],
    )
    .await;
    assert_identity_reason(&gw, "key_expired", &["key_expiry_invalid"]).await;
}

/// 同一 Subject 的第二把 key 同样通过（轮换 / 多环境）。
#[tokio::test]
async fn second_key_of_same_subject_reaches_upstream() {
    let db = healthy_db().await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_BETA).await;
}

// ─── 失败关闭 ────────────────────────────────────────────────────────────────

#[tokio::test]
async fn unknown_key_returns_401_and_upstream_untouched() {
    let db = healthy_db().await;
    let (up, gw) = spawn_with_keys(&db).await;
    let unknown = format!("aigateway-unknown-{}", random_token());
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {unknown}"))),
        &[&unknown],
    )
    .await;
}

/// 声明 key 库后，静态 GATEWAY_TOKEN 不再能通过鉴权。
#[tokio::test]
async fn static_token_is_rejected_in_virtual_key_mode() {
    let db = healthy_db().await;
    let (up, gw) = spawn_with_keys(&db).await;
    let token = gw.gateway_token.clone();
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {token}"))),
        &[&token],
    )
    .await;
}

#[tokio::test]
async fn missing_authorization_header_returns_401() {
    let db = healthy_db().await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(&gw, &up, None, &[]).await;
}

#[tokio::test]
async fn disabled_key_returns_401() {
    let mut keys = healthy_keys();
    keys[0].enabled = false;
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[healthy_org()],
        &[healthy_subject()],
        &keys,
    )
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;
}

#[tokio::test]
async fn missing_subject_returns_401() {
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[healthy_org()],
        &[],
        &healthy_keys(),
    )
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;
}

#[tokio::test]
async fn disabled_subject_returns_401() {
    let mut subject = healthy_subject();
    subject.enabled = false;
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[healthy_org()],
        &[subject],
        &healthy_keys(),
    )
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;
}

#[tokio::test]
async fn missing_organization_returns_401() {
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[],
        &[healthy_subject()],
        &healthy_keys(),
    )
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;
}

#[tokio::test]
async fn disabled_organization_returns_401() {
    let mut org = healthy_org();
    org.enabled = false;
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[org],
        &[healthy_subject()],
        &healthy_keys(),
    )
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;
}

/// key 与 Subject 的 tenant 不一致。
#[tokio::test]
async fn tenant_mismatch_returns_401() {
    let mut keys = healthy_keys();
    keys[0].tenant = "t2";
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[healthy_org()],
        &[healthy_subject()],
        &keys,
    )
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;
}

/// Subject 与 Organization 的 tenant 不一致。
#[tokio::test]
async fn organization_tenant_mismatch_returns_401() {
    let mut org = healthy_org();
    org.tenant = "t2";
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[org],
        &[healthy_subject()],
        &healthy_keys(),
    )
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;
}

/// kind 不是 person / agent。
#[tokio::test]
async fn invalid_subject_kind_returns_401() {
    let mut subject = healthy_subject();
    subject.kind = "robot";
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[healthy_org()],
        &[subject],
        &healthy_keys(),
    )
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;
}

/// kind 不是 internal / external。
#[tokio::test]
async fn invalid_organization_kind_returns_401() {
    let mut org = healthy_org();
    org.kind = "partner";
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[org],
        &[healthy_subject()],
        &healthy_keys(),
    )
    .await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;
}

// ─── WAL 模式夹具 ───────────────────────────────────────────────────────────

fn temp_path(tag: &str) -> PathBuf {
    std::env::temp_dir().join(format!(
        "aigateway-{tag}-{}.db",
        uuid::Uuid::new_v4().simple()
    ))
}

/// 以 WAL 模式打开一个**已存在**的库（不创建）。
async fn open_wal(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(false)
                .journal_mode(SqliteJournalMode::Wal),
        )
        .await
        .expect("open fixture db in WAL mode")
}

/// 写一帧进 WAL，确保 `-wal` / `-shm` 真的落到磁盘上。
async fn touch(pool: &SqlitePool) {
    sqlx::query("UPDATE virtual_keys SET enabled = enabled WHERE id = 'k1'")
        .execute(pool)
        .await
        .expect("touch row");
}

/// 复制单文件到 `dest` 并切成**干净 WAL**（连接关闭后不留 `-wal`/`-shm`）。
async fn wal_clean_copy(src: &TempDb, dest: &Path) -> TempDb {
    std::fs::copy(&src.path, dest).expect("copy db");
    let pool = open_wal(dest).await;
    touch(&pool).await;
    pool.close().await;
    TempDb {
        path: dest.to_path_buf(),
    }
}

/// 源库切成 WAL 并写入一帧，**连接仍在时**把 `db` / `db-wal` / `db-shm` 一起复制到 `dest_dir`。
async fn wal_files_copy(src: &TempDb, dest_dir: &Path) -> TempDb {
    let pool = open_wal(&src.path).await;
    touch(&pool).await;
    let name = src
        .path
        .file_name()
        .expect("file name")
        .to_string_lossy()
        .into_owned();
    let dest = dest_dir.join(&name);
    for suffix in ["", "-wal", "-shm"] {
        let from = format!("{}{suffix}", src.path.display());
        if Path::new(&from).exists() {
            std::fs::copy(&from, dest_dir.join(format!("{name}{suffix}"))).expect("copy wal file");
        }
    }
    pool.close().await;
    TempDb { path: dest }
}

fn has_wal_file(db: &TempDb) -> bool {
    Path::new(&format!("{}-wal", db.path.display())).exists()
}

/// 只读目录夹具（unix）。`make_readonly()` 返回权限位是否**真的**生效——root 下不生效。
#[cfg(unix)]
struct ReadOnlyDir {
    path: PathBuf,
}

#[cfg(unix)]
impl ReadOnlyDir {
    fn new() -> Self {
        let path =
            std::env::temp_dir().join(format!("aigateway-ro-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&path).expect("create ro dir");
        Self { path }
    }

    fn make_readonly(&self) -> bool {
        let mut perms = std::fs::metadata(&self.path)
            .expect("stat dir")
            .permissions();
        perms.set_mode(0o555);
        std::fs::set_permissions(&self.path, perms).expect("chmod dir");
        let probe = self.path.join("write-probe");
        match std::fs::File::create(&probe) {
            Ok(_) => {
                let _ = std::fs::remove_file(&probe);
                false
            }
            Err(_) => true,
        }
    }

    fn restore(&self) {
        if let Ok(meta) = std::fs::metadata(&self.path) {
            let mut perms = meta.permissions();
            perms.set_mode(0o755);
            let _ = std::fs::set_permissions(&self.path, perms);
        }
    }
}

#[cfg(unix)]
impl Drop for ReadOnlyDir {
    fn drop(&mut self) {
        self.restore();
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

// ─── WAL 模式：只读连接仍能解析身份 ─────────────────────────────────────────

/// WAL 干净关闭（无 `-wal`/`-shm`）+ 目录可写 → 解析成功。
#[tokio::test]
async fn wal_clean_db_resolves_in_writable_dir() {
    let base = healthy_db().await;
    let db = wal_clean_copy(&base, &temp_path("walclean")).await;
    assert!(!has_wal_file(&db), "干净关闭后不应留 -wal");
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_ALPHA).await;
}

/// WAL 带 `-wal`/`-shm`（管理面仍在写）+ 目录可写 → 解析成功。
#[tokio::test]
async fn wal_db_with_wal_files_resolves_in_writable_dir() {
    let base = healthy_db().await;
    let dir = temp_path("walcopy").with_extension("dir");
    std::fs::create_dir_all(&dir).expect("create dest dir");
    let db = wal_files_copy(&base, &dir).await;
    assert!(has_wal_file(&db), "副本应保留 -wal");
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_ALPHA).await;
    let _ = std::fs::remove_dir_all(&dir);
}

/// WAL 带 `-wal`/`-shm` + 目录只读 → 解析成功（只读 WAL 访问可行）。
#[cfg(unix)]
#[tokio::test]
async fn wal_db_with_wal_files_resolves_in_readonly_dir() {
    let base = healthy_db().await;
    let dir = ReadOnlyDir::new();
    let db = wal_files_copy(&base, &dir.path).await;
    if !dir.make_readonly() {
        println!("SKIPPED: 目录权限位未生效（可能是 root），只读目录用例不成立");
        return;
    }
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_ALPHA).await;
}

// ─── 启动失败 ────────────────────────────────────────────────────────────────

#[test]
fn missing_db_file_refuses_to_start() {
    let missing = std::env::temp_dir().join(format!(
        "aigateway-absent-{}.db",
        uuid::Uuid::new_v4().simple()
    ));
    let path = missing.to_string_lossy().into_owned();
    let (ok, err) = run_gateway_expect_failure(&[
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", &path),
    ]);
    assert!(!ok, "库文件不存在必须拒绝启动");
    assert!(
        err.contains("GATEWAY_KEYS_SQLITE_PATH"),
        "stderr 应指出变量名: {err}"
    );
    assert!(!err.contains(&path), "stderr 不得回显库路径: {err}");
}

#[tokio::test]
async fn missing_table_refuses_to_start() {
    // 只建 virtual_keys，缺 subjects 与 organizations。
    let db = build_db(&["virtual_keys"], &[], &[], &healthy_keys()).await;
    let (ok, err) = run_gateway_expect_failure(&[
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", &db.as_env()),
    ]);
    assert!(!ok, "缺表必须拒绝启动");
    assert!(err.contains("GATEWAY_KEYS_SQLITE_PATH"), "stderr: {err}");
    assert!(err.contains("subjects"), "stderr 应指出缺的是哪张表: {err}");
    assert!(!err.contains(&db.as_env()), "stderr 不得回显库路径: {err}");
}

/// 接缝：选中 `redis` 时启动失败，且不静默回退到静态 token。
#[test]
fn redis_store_refuses_to_start() {
    let (ok, err) = run_gateway_expect_failure(&[("GATEWAY_KEYS_STORE", "redis")]);
    assert!(!ok, "redis 尚未实现，必须拒绝启动");
    assert!(err.contains("GATEWAY_KEYS_STORE"), "stderr: {err}");
    assert!(
        err.contains("not implemented"),
        "stderr 应说明未实现: {err}"
    );
}

/// `sqlite` 但没给路径 → 启动失败，错误只含变量名。
#[test]
fn sqlite_without_path_refuses_to_start() {
    let (ok, err) = run_gateway_expect_failure(&[("GATEWAY_KEYS_STORE", "sqlite")]);
    assert!(!ok, "缺路径必须拒绝启动");
    assert!(err.contains("GATEWAY_KEYS_SQLITE_PATH"), "stderr: {err}");
}

/// 未知存储类型 → 启动失败，错误列出支持的值且不回显输入。
#[test]
fn unknown_store_refuses_to_start() {
    let (ok, err) = run_gateway_expect_failure(&[("GATEWAY_KEYS_STORE", "mysql")]);
    assert!(!ok, "未知存储类型必须拒绝启动");
    assert!(err.contains("GATEWAY_KEYS_STORE"), "stderr: {err}");
    assert!(
        err.contains("sqlite") && err.contains("redis"),
        "stderr: {err}"
    );
    assert!(!err.contains("mysql"), "stderr 不得回显输入值: {err}");
}

// ─── M1.1 / M1.2：经 admin apply 维护组织，停用即失败关闭 ───────────────────

/// 跑一遍 `admin apply`，登记库（审计）与身份库都给。返回（退出码, stdout 报告, stderr）。
async fn run_apply_org(
    registry: &Path,
    keys: &Path,
    change_id: &str,
    ops: serde_json::Value,
) -> (i32, serde_json::Value, String) {
    use tokio::io::AsyncWriteExt;

    let registry_text = registry.to_string_lossy().into_owned();
    let keys_text = keys.to_string_lossy().into_owned();
    let doc = serde_json::json!({
        "change_id": change_id, "actor": "admin", "reason": "test", "ops": ops
    });
    let mut child = tokio::process::Command::new(gateway_bin())
        .args([
            "admin",
            "apply",
            "--registry",
            &registry_text,
            "--keys",
            &keys_text,
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn admin apply");
    child
        .stdin
        .as_mut()
        .expect("stdin")
        .write_all(doc.to_string().as_bytes())
        .await
        .expect("write change doc");
    let out = child.wait_with_output().await.expect("admin apply exits");
    (
        out.status.code().unwrap_or(-1),
        serde_json::from_slice(&out.stdout).unwrap_or(serde_json::Value::Null),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    )
}

/// M1.2：经 `admin apply --keys` 停用组织后，名下密钥立刻认证失败、上游零请求；
/// 恢复启用后立刻恢复。全程不重载——身份解析每次请求按哈希查库，而且这个网关没配管理令牌，
/// 想重载也调不了，所以「立即生效」只能是查库的结果。
#[tokio::test]
async fn disabling_an_org_through_admin_apply_fails_closed_without_reload() {
    let db = healthy_db().await;
    let registry = common::build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&db).await;

    // 阳性对照：停用前这把 key 能到达上游
    assert_key_reaches_upstream(&gw, &upstream, KEY_ALPHA).await;

    // 停用组织 o1
    let (code, report, stderr) = run_apply_org(
        &registry.path,
        &db.path,
        "c_identity_disable_org",
        serde_json::json!([{"op": "org.disable", "id": "o1"}]),
    )
    .await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["reload_required"], false, "身份库的改动不用重载");

    // 立刻失败关闭：401 且上游零请求（先把阳性对照那一次请求从记录里清掉）
    upstream.reset().await;
    assert_401_and_upstream_untouched(
        &gw,
        &upstream,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;

    // 恢复启用：立刻恢复
    let (code, report, stderr) = run_apply_org(
        &registry.path,
        &db.path,
        "c_identity_enable_org",
        serde_json::json!([{"op": "org.upsert", "id": "o1", "tenant_id": "t1",
                            "kind": "internal", "enabled": true}]),
    )
    .await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_key_reaches_upstream(&gw, &upstream, KEY_ALPHA).await;
}

/// M1.3：经 `admin apply --keys` 停用主体后，名下密钥立刻认证失败、上游零请求；恢复启用后立刻恢复。
/// 同样不重载——身份解析每次请求按哈希查库。读侧「主体停用 → 401」早有专门的用例，这条补的是写入一侧的闭环。
#[tokio::test]
async fn disabling_a_subject_through_admin_apply_fails_closed_without_reload() {
    let db = healthy_db().await;
    let registry = common::build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&db).await;

    // 阳性对照：停用前这把 key 能到达上游
    assert_key_reaches_upstream(&gw, &upstream, KEY_ALPHA).await;

    // 停用主体 u1
    let (code, report, stderr) = run_apply_org(
        &registry.path,
        &db.path,
        "c_identity_disable_subject",
        serde_json::json!([{"op": "subject.disable", "id": "u1"}]),
    )
    .await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["reload_required"], false, "身份库的改动不用重载");

    upstream.reset().await;
    assert_401_and_upstream_untouched(
        &gw,
        &upstream,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;

    // 恢复启用：立刻恢复
    let (code, report, stderr) = run_apply_org(
        &registry.path,
        &db.path,
        "c_identity_enable_subject",
        serde_json::json!([{"op": "subject.upsert", "id": "u1", "tenant_id": "t1",
                            "kind": "person", "org_id": "o1", "enabled": true}]),
    )
    .await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_key_reaches_upstream(&gw, &upstream, KEY_ALPHA).await;
}

/// M1.3：停用一个主体，同一组织下另一个主体的密钥不受影响。
#[tokio::test]
async fn disabling_one_subject_leaves_its_siblings_alone() {
    let sibling = SubjectSeed {
        id: "u2",
        tenant: "t1",
        kind: "agent",
        org_id: "o1",
        enabled: true,
    };
    let mut keys = healthy_keys();
    keys.push(KeySeed {
        id: "k3",
        tenant: "t1",
        subject_id: "u2",
        plaintext: KEY_SIBLING,
        enabled: true,
    });
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &[healthy_org()],
        &[healthy_subject(), sibling],
        &keys,
    )
    .await;
    let registry = common::build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &upstream, KEY_SIBLING).await;

    let (code, report, stderr) = run_apply_org(
        &registry.path,
        &db.path,
        "c_identity_disable_u1_only",
        serde_json::json!([{"op": "subject.disable", "id": "u1"}]),
    )
    .await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");

    // u1 名下的密钥失败关闭；u2 名下的那把照常到达上游
    upstream.reset().await;
    assert_401_and_upstream_untouched(
        &gw,
        &upstream,
        Some(("authorization", format!("Bearer {KEY_ALPHA}"))),
        &[KEY_ALPHA],
    )
    .await;
    assert_key_reaches_upstream(&gw, &upstream, KEY_SIBLING).await;
}

/// WAL 干净库 + 只读目录 → 启动失败，错误必须是「读不出来」而不是「缺表」。
#[cfg(unix)]
#[tokio::test]
async fn wal_clean_db_in_readonly_dir_fails_as_unreadable() {
    let base = healthy_db().await;
    let dir = ReadOnlyDir::new();
    let db = wal_clean_copy(&base, &dir.path.join("keys.db")).await;
    assert!(!has_wal_file(&db), "干净关闭后不应留 -wal");
    if !dir.make_readonly() {
        println!("SKIPPED: 目录权限位未生效（可能是 root），只读目录用例不成立");
        return;
    }
    let (ok, err) = run_gateway_expect_failure(&[
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", &db.as_env()),
    ]);
    assert!(!ok, "只读目录 + 干净 WAL 库必须拒绝启动");
    assert!(err.contains("GATEWAY_KEYS_SQLITE_PATH"), "stderr: {err}");
    assert!(
        err.contains("cannot be read"),
        "错误类别应为读不出来: {err}"
    );
    assert!(
        !err.contains("missing a required table"),
        "读不出来不得报成缺表: {err}"
    );
    assert!(!err.contains(&db.as_env()), "stderr 不得回显库路径: {err}");
}

// ─── 回归与零泄露 ────────────────────────────────────────────────────────────

/// 未声明 key 库 → 静态 token 行为不变（现有 tests/auth.rs 已覆盖，这里只做一次显式回归）。
#[tokio::test]
async fn unset_keys_db_keeps_static_token_mode() {
    let (up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[]).await;
    let token = gw.gateway_token.clone();
    assert_key_reaches_upstream(&gw, &up, &token).await;
}

/// 成功与失败路径的日志里都不出现 key 明文或哈希。
#[tokio::test]
async fn logs_never_contain_key_material() {
    let db = healthy_db().await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_key_reaches_upstream(&gw, &up, KEY_ALPHA).await;
    // 同一上游已经收过上面的成功请求，所以这里比较「前后计数」而不是绝对零。
    let before = up.received_requests().await.expect("recorded").len();
    let unknown = format!("aigateway-unknown-{}", random_token());
    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {unknown}"))
        .body("{}")
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), reqwest::StatusCode::UNAUTHORIZED);
    let body = resp.text().await.expect("body");
    assert!(!body.contains(&unknown), "401 body must not echo the key");
    assert_eq!(
        up.received_requests().await.expect("recorded").len(),
        before,
        "401 不得新增上游请求"
    );

    let log = common::read_log(&gw).await;
    for secret in [KEY_ALPHA, KEY_BETA, unknown.as_str()] {
        assert!(!log.contains(secret), "日志不得含 key 明文: {secret}");
    }
    for hash in [key_hash(KEY_ALPHA), key_hash(KEY_BETA)] {
        assert!(!log.contains(&hash), "日志不得含 key 哈希: {hash}");
    }
    // 身份失败必须留下可区分原因的事件。
    assert!(log.contains("identity rejected"), "应记录身份失败事件");
    assert!(log.contains("unknown_key"), "应能区分未知 key: {log}");
}

/// 每一种链不完整都留下**可区分**的原因（SC-006）：身份错误事件必须能告诉运维哪一环坏了。
#[tokio::test]
async fn failure_reasons_are_distinguishable_in_logs() {
    let orgs = vec![
        OrgSeed {
            id: "o1",
            tenant: "t1",
            kind: "internal",
            enabled: true,
        },
        OrgSeed {
            id: "o2",
            tenant: "t1",
            kind: "internal",
            enabled: false,
        },
        OrgSeed {
            id: "o3",
            tenant: "t2",
            kind: "internal",
            enabled: true,
        },
        OrgSeed {
            id: "o4",
            tenant: "t1",
            kind: "partner",
            enabled: true,
        },
    ];
    let subjects = vec![
        SubjectSeed {
            id: "u1",
            tenant: "t1",
            kind: "person",
            org_id: "o1",
            enabled: true,
        },
        SubjectSeed {
            id: "u2",
            tenant: "t1",
            kind: "person",
            org_id: "o2",
            enabled: true,
        },
        SubjectSeed {
            id: "u3",
            tenant: "t2",
            kind: "person",
            org_id: "o3",
            enabled: true,
        },
        SubjectSeed {
            id: "u4",
            tenant: "t1",
            kind: "robot",
            org_id: "o1",
            enabled: true,
        },
        SubjectSeed {
            id: "u5",
            tenant: "t1",
            kind: "person",
            org_id: "o-absent",
            enabled: true,
        },
        SubjectSeed {
            id: "u6",
            tenant: "t1",
            kind: "person",
            org_id: "o1",
            enabled: false,
        },
        SubjectSeed {
            id: "u7",
            tenant: "t1",
            kind: "person",
            org_id: "o4",
            enabled: true,
        },
    ];
    let keys = vec![
        KeySeed {
            id: "kd",
            tenant: "t1",
            subject_id: "u1",
            plaintext: KEY_DISABLED,
            enabled: false,
        },
        KeySeed {
            id: "ko",
            tenant: "t1",
            subject_id: "u2",
            plaintext: KEY_ORG_DISABLED,
            enabled: true,
        },
        KeySeed {
            id: "kt",
            tenant: "t1",
            subject_id: "u3",
            plaintext: KEY_TENANT,
            enabled: true,
        },
        KeySeed {
            id: "ks",
            tenant: "t1",
            subject_id: "u4",
            plaintext: KEY_BAD_SUBJECT_KIND,
            enabled: true,
        },
        KeySeed {
            id: "km",
            tenant: "t1",
            subject_id: "u5",
            plaintext: KEY_ORG_MISSING,
            enabled: true,
        },
        KeySeed {
            id: "ku",
            tenant: "t1",
            subject_id: "u6",
            plaintext: KEY_SUBJECT_DISABLED,
            enabled: true,
        },
        KeySeed {
            id: "kp",
            tenant: "t1",
            subject_id: "u7",
            plaintext: KEY_BAD_ORG_KIND,
            enabled: true,
        },
        KeySeed {
            id: "kn",
            tenant: "t1",
            subject_id: "u-absent",
            plaintext: KEY_SUBJECT_MISSING,
            enabled: true,
        },
    ];
    let db = build_db(
        &["virtual_keys", "subjects", "organizations"],
        &orgs,
        &subjects,
        &keys,
    )
    .await;
    let (up, gw) = spawn_with_keys(&db).await;

    for (key, reason) in [
        (KEY_DISABLED, "key_disabled"),
        (KEY_ORG_DISABLED, "organization_disabled"),
        (KEY_TENANT, "tenant_mismatch"),
        (KEY_BAD_SUBJECT_KIND, "subject_kind_invalid"),
        (KEY_ORG_MISSING, "organization_missing"),
        (KEY_SUBJECT_DISABLED, "subject_disabled"),
        (KEY_BAD_ORG_KIND, "organization_kind_invalid"),
        (KEY_SUBJECT_MISSING, "subject_missing"),
    ] {
        assert_401_and_upstream_untouched(
            &gw,
            &up,
            Some(("authorization", format!("Bearer {key}"))),
            &[key],
        )
        .await;
        let log = common::read_log(&gw).await;
        assert!(
            log.contains(reason),
            "身份错误事件应标明原因 {reason}: {log}"
        );
    }
}

// ─── keys v7 新模型（LiteLLM 归属）────────────────────────────────────────────
//
// 库具备全部六个新归属列时启用新模型校验：key 的 user / team / project / agent / organization
// 绑定逐项校验，任一环缺失、停用或不一致都 401 失败关闭并记下原因。旧列模式的用例在文件
// 前面，建表语句没有新列，它们继续证明旧行为不变。

struct LiteKey {
    id: &'static str,
    plaintext: &'static str,
    tenant: &'static str,
    subject_id: &'static str,
    user_id: Option<&'static str>,
    organization_id: Option<&'static str>,
    team_id: Option<&'static str>,
    project_id: Option<&'static str>,
    agent_id: Option<&'static str>,
    is_service_account: bool,
}

impl LiteKey {
    fn new(id: &'static str, plaintext: &'static str) -> Self {
        Self {
            id,
            plaintext,
            tenant: "t1",
            subject_id: "u1",
            user_id: None,
            organization_id: None,
            team_id: None,
            project_id: None,
            agent_id: None,
            is_service_account: false,
        }
    }
}

async fn build_lite_db(seed_sql: &str, keys: &[LiteKey]) -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-lite-{}.db",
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
        .expect("open fixture db");
    for sql in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(sql).execute(&pool).await.expect("create table");
    }
    for statement in seed_sql.split(';') {
        let statement = statement.trim();
        if statement.is_empty() {
            continue;
        }
        sqlx::query(statement)
            .execute(&pool)
            .await
            .expect("seed lite db");
    }
    for key in keys {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES (?1,?2,?3,?4,1,?5,?6,?7,?8,?9,?10)",
        )
        .bind(key.id)
        .bind(key.tenant)
        .bind(key.subject_id)
        .bind(key_hash(key.plaintext))
        .bind(key.user_id)
        .bind(key.organization_id)
        .bind(key.team_id)
        .bind(key.project_id)
        .bind(key.agent_id)
        .bind(i64::from(key.is_service_account))
        .execute(&pool)
        .await
        .expect("insert lite key");
    }
    pool.close().await;
    TempDb { path }
}

const LITE_SEED_OK: &str = "
    INSERT INTO organizations VALUES ('o1','t1','internal',1);
    INSERT INTO subjects VALUES ('u1','t1','person','o1',1);
    INSERT INTO users VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships VALUES ('u1','o1',1);
    INSERT INTO teams VALUES ('tm1','t1','o1',1);
    INSERT INTO team_memberships VALUES ('tm1','u1',1);
    INSERT INTO projects VALUES ('p1','t1','tm1',1);
    INSERT INTO agents VALUES ('a1','t1',1,0);
";

#[tokio::test]
async fn lite_model_personal_team_service_account_and_agent_keys_reach_upstream() {
    let keys = [
        {
            let mut k = LiteKey::new("kp", "aigateway-lite-personal");
            k.user_id = Some("u1");
            k.organization_id = Some("o1");
            k
        },
        {
            let mut k = LiteKey::new("ktm", "aigateway-lite-team-member");
            k.user_id = Some("u1");
            k.organization_id = Some("o1");
            k.team_id = Some("tm1");
            k
        },
        {
            let mut k = LiteKey::new("ktp", "aigateway-lite-team-project");
            k.user_id = Some("u1");
            k.organization_id = Some("o1");
            k.team_id = Some("tm1");
            k.project_id = Some("p1");
            k
        },
        {
            let mut k = LiteKey::new("kt", "aigateway-lite-team-key");
            k.organization_id = Some("o1");
            k.team_id = Some("tm1");
            k
        },
        {
            let mut k = LiteKey::new("ksa", "aigateway-lite-service-account");
            k.organization_id = Some("o1");
            k.team_id = Some("tm1");
            k.is_service_account = true;
            k
        },
        {
            let mut k = LiteKey::new("ka", "aigateway-lite-agent");
            k.organization_id = Some("o1");
            k.agent_id = Some("a1");
            k
        },
    ];
    let db = build_lite_db(LITE_SEED_OK, &keys).await;
    let (up, gw) = spawn_with_keys(&db).await;
    for key in &keys {
        assert_key_reaches_upstream(&gw, &up, key.plaintext).await;
        up.reset().await;
    }
}

const LITE_SEED_FAILURES: &str = "
    INSERT INTO organizations VALUES ('o1','t1','internal',1);
    INSERT INTO organizations VALUES ('o2','t1','internal',1);
    INSERT INTO organizations VALUES ('o_dis','t1','internal',0);
    INSERT INTO subjects VALUES ('u1','t1','person','o1',1);
    INSERT INTO users VALUES ('u1','t1',1,'active');
    INSERT INTO users VALUES ('u_dis','t1',0,'active');
    INSERT INTO users VALUES ('u_om','t1',1,'active');
    INSERT INTO users VALUES ('u_tm2','t1',1,'active');
    INSERT INTO users VALUES ('u_ts','t1',1,'active');
    INSERT INTO users VALUES ('u_od','t1',1,'active');
    INSERT INTO organization_memberships VALUES ('u1','o1',1);
    INSERT INTO organization_memberships VALUES ('u_dis','o1',1);
    INSERT INTO organization_memberships VALUES ('u_om','o1',0);
    INSERT INTO organization_memberships VALUES ('u_tm2','o1',1);
    INSERT INTO organization_memberships VALUES ('u_ts','o1',1);
    INSERT INTO organization_memberships VALUES ('u_od','o_dis',1);
    INSERT INTO teams VALUES ('tm1','t1','o1',1);
    INSERT INTO teams VALUES ('tm2','t1','o1',1);
    INSERT INTO teams VALUES ('tm_dis','t1','o1',0);
    INSERT INTO teams VALUES ('tm_other','t1','o1',1);
    INSERT INTO team_memberships VALUES ('tm1','u1',1);
    INSERT INTO team_memberships VALUES ('tm_dis','u_ts',1);
    INSERT INTO projects VALUES ('p_other','t1','tm_other',1);
    INSERT INTO agents VALUES ('a_dis','t1',0,0);
";

#[tokio::test]
async fn lite_model_broken_ownership_fails_closed_with_distinct_reasons() {
    let mut keys: Vec<LiteKey> = Vec::new();
    // user_disabled
    let mut k = LiteKey::new("k_user_disabled", "aigateway-lite-fail-user-disabled");
    k.user_id = Some("u_dis");
    k.organization_id = Some("o1");
    keys.push(k);
    // org_member_disabled
    let mut k = LiteKey::new(
        "k_org_member_disabled",
        "aigateway-lite-fail-org-member-disabled",
    );
    k.user_id = Some("u_om");
    k.organization_id = Some("o1");
    keys.push(k);
    // team_member_missing
    let mut k = LiteKey::new(
        "k_team_member_missing",
        "aigateway-lite-fail-team-member-missing",
    );
    k.user_id = Some("u_tm2");
    k.organization_id = Some("o1");
    k.team_id = Some("tm2");
    keys.push(k);
    // team_disabled
    let mut k = LiteKey::new("k_team_disabled", "aigateway-lite-fail-team-disabled");
    k.user_id = Some("u_ts");
    k.organization_id = Some("o1");
    k.team_id = Some("tm_dis");
    keys.push(k);
    // project_team_mismatch
    let mut k = LiteKey::new("k_project_mismatch", "aigateway-lite-fail-project-mismatch");
    k.user_id = Some("u1");
    k.organization_id = Some("o1");
    k.team_id = Some("tm1");
    k.project_id = Some("p_other");
    keys.push(k);
    // agent_disabled
    let mut k = LiteKey::new("k_agent_disabled", "aigateway-lite-fail-agent-disabled");
    k.organization_id = Some("o1");
    k.agent_id = Some("a_dis");
    keys.push(k);
    // service_account_invalid
    let mut k = LiteKey::new("k_service_invalid", "aigateway-lite-fail-service-invalid");
    k.user_id = Some("u1");
    k.organization_id = Some("o1");
    k.team_id = Some("tm1");
    k.is_service_account = true;
    keys.push(k);
    // key_owner_missing
    let k = LiteKey::new("k_owner_missing", "aigateway-lite-fail-owner-missing");
    keys.push(k);
    // organization_team_mismatch
    let mut k = LiteKey::new(
        "k_org_team_mismatch",
        "aigateway-lite-fail-org-team-mismatch",
    );
    k.user_id = Some("u1");
    k.organization_id = Some("o2");
    k.team_id = Some("tm1");
    keys.push(k);
    // user_missing
    let mut k = LiteKey::new("k_user_missing", "aigateway-lite-fail-user-missing");
    k.user_id = Some("u_missing");
    k.organization_id = Some("o1");
    keys.push(k);
    // team_missing
    let mut k = LiteKey::new("k_team_missing", "aigateway-lite-fail-team-missing");
    k.user_id = Some("u1");
    k.organization_id = Some("o1");
    k.team_id = Some("tm_missing");
    keys.push(k);
    // project_missing
    let mut k = LiteKey::new("k_project_missing", "aigateway-lite-fail-project-missing");
    k.user_id = Some("u1");
    k.organization_id = Some("o1");
    k.team_id = Some("tm1");
    k.project_id = Some("p_missing");
    keys.push(k);
    // agent_missing
    let mut k = LiteKey::new("k_agent_missing", "aigateway-lite-fail-agent-missing");
    k.organization_id = Some("o1");
    k.agent_id = Some("a_missing");
    keys.push(k);
    // organization_missing
    let mut k = LiteKey::new("k_org_missing", "aigateway-lite-fail-org-missing");
    k.user_id = Some("u1");
    k.organization_id = Some("o_missing");
    keys.push(k);
    // organization_disabled
    let mut k = LiteKey::new("k_org_disabled", "aigateway-lite-fail-org-disabled");
    k.user_id = Some("u_od");
    k.organization_id = Some("o_dis");
    keys.push(k);
    // tenant_mismatch
    let mut k = LiteKey::new("k_tenant_mismatch", "aigateway-lite-fail-tenant-mismatch");
    k.tenant = "t2";
    k.user_id = Some("u1");
    k.organization_id = Some("o1");
    keys.push(k);

    let db = build_lite_db(LITE_SEED_FAILURES, &keys).await;
    let (up, gw) = spawn_with_keys(&db).await;
    let expected = [
        ("aigateway-lite-fail-user-disabled", "user_disabled"),
        (
            "aigateway-lite-fail-org-member-disabled",
            "org_member_disabled",
        ),
        (
            "aigateway-lite-fail-team-member-missing",
            "team_member_missing",
        ),
        ("aigateway-lite-fail-team-disabled", "team_disabled"),
        (
            "aigateway-lite-fail-project-mismatch",
            "project_team_mismatch",
        ),
        ("aigateway-lite-fail-agent-disabled", "agent_disabled"),
        (
            "aigateway-lite-fail-service-invalid",
            "service_account_invalid",
        ),
        ("aigateway-lite-fail-owner-missing", "key_owner_missing"),
        (
            "aigateway-lite-fail-org-team-mismatch",
            "organization_team_mismatch",
        ),
        ("aigateway-lite-fail-user-missing", "user_missing"),
        ("aigateway-lite-fail-team-missing", "team_missing"),
        ("aigateway-lite-fail-project-missing", "project_missing"),
        ("aigateway-lite-fail-agent-missing", "agent_missing"),
        ("aigateway-lite-fail-org-missing", "organization_missing"),
        ("aigateway-lite-fail-org-disabled", "organization_disabled"),
        ("aigateway-lite-fail-tenant-mismatch", "tenant_mismatch"),
    ];
    for (key, _) in expected {
        assert_401_and_upstream_untouched(
            &gw,
            &up,
            Some(("authorization", format!("Bearer {key}"))),
            &[key],
        )
        .await;
    }
    let log = common::read_log(&gw).await;
    for (key, reason) in expected {
        assert!(
            log.contains(reason),
            "身份错误事件应标明原因 {reason}（{key}）: {log}"
        );
    }
}
