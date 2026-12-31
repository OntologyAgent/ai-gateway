//! 集成测试夹具：以**子进程**方式起网关（黑盒，最接近真实部署，也能捕获 stdout），
//! 外加 wiremock 假上游。后续 WP（WP03–WP06）直接复用，用法示例见 `tests/skeleton.rs`。
//!
//! 子进程方式是 WP05 leak 测试的前提：日志必须能从外部读回来断言。
#![allow(dead_code)] // 共享夹具：每个集成测试文件只用到其中一部分

use std::{
    collections::HashSet,
    fs::File,
    net::{SocketAddr, TcpListener},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{Arc, LazyLock, Mutex},
    time::{Duration, Instant},
};

use serde_json::Value;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener as AsyncTcpListener, TcpStream},
    task::JoinHandle,
};
use wiremock::MockServer;

/// 已启动的网关子进程。`Drop` 时 kill + wait，测试 panic 也不残留进程。
pub struct TestGateway {
    pub addr: SocketAddr,
    /// `http://127.0.0.1:{port}`，无尾斜杠。
    pub base: String,
    pub child: Child,
    /// 子进程 stdout + stderr 合并写入的日志文件。
    pub log_path: PathBuf,
    pub gateway_token: String,
    pub upstream_key: String,
}

impl Drop for TestGateway {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        release_port(self.addr);
    }
}

/// Cargo 在集成测试里自动提供的网关二进制路径。不要用 `current_exe()`——那指向测试二进制。
pub fn gateway_bin() -> &'static str {
    env!("CARGO_BIN_EXE_ai-gateway-passthrough")
}

/// 32 个十六进制字符的随机串，避免与日志中的普通英文词撞车。
pub fn random_token() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

/// 起一个 wiremock 假上游（`http://`，随机端口，测试间不冲突），返回 `(server, base_url)`。
pub async fn mock_upstream() -> (MockServer, String) {
    let server = MockServer::start().await;
    let base = server.uri();
    (server, base)
}

/// 起网关子进程并等到 `/healthz` 返回 200（超时 `GATEWAY_TEST_TIMEOUT_MS`，默认 10 s）。
///
/// 端口来源是 `reserve_port`；撞上端口竞争时会自动换端口重试（见 `spawn_gateway_with_ports`）。
pub async fn spawn_gateway(upstream_base: &str, extra_env: &[(&str, &str)]) -> TestGateway {
    spawn_gateway_with_ports(upstream_base, extra_env, reserve_port).await
}

/// 端口来源可注入的 `spawn_gateway`。
///
/// **为什么要重试**：`reserve_port` 先占端口再立即释放、交给子进程去绑；同一测试二进制里
/// 并行用例可能抢走这个刚释放的端口，子进程绑不上就启动即退出（`Address already in use`）。
/// 这里只在「子进程确实已经退出 **且** 日志里是端口被占」时换端口重试，其余失败一律按原语义
/// panic 并附日志尾部——**重试不能掩盖真实启动失败**。
///
/// `next_addr` 每尝试一次调用一次；默认路径传 `reserve_port`，回归用例可以注入一个
/// 「头几次返回被占端口」的来源来**确定性地**构造冲突。
pub async fn spawn_gateway_with_ports<F>(
    upstream_base: &str,
    extra_env: &[(&str, &str)],
    mut next_addr: F,
) -> TestGateway
where
    F: FnMut() -> SocketAddr,
{
    /// 重试上限。用完仍然 panic——不无限重试。
    const ATTEMPTS: usize = 5;
    let mut last_log = String::new();
    for attempt in 1..=ATTEMPTS {
        let mut gw = start_gateway_at(next_addr(), upstream_base, extra_env);
        match wait_healthy(&mut gw).await {
            Ok(()) => return gw,
            Err(StartupFailure::PortConflict) => {
                last_log = log_tail(&gw.log_path, 2048);
                eprintln!("spawn_gateway: 第 {attempt} 次撞上端口竞争，换端口重试");
            }
            Err(StartupFailure::Other(log)) => panic!(
                "gateway at {} failed to start; last 2 KiB of {}:\n{log}",
                gw.base,
                gw.log_path.display()
            ),
        }
    }
    panic!(
        "gateway failed to start after {ATTEMPTS} attempts (port conflict every time); last 2 KiB of log:\n{last_log}"
    );
}

/// 网关启动日志里「端口被别的进程占着」的标记。
const PORT_CONFLICT_MARKER: &str = "Address already in use";

/// 日志里是否出现了端口被占用。**只有它为真时才允许重试**。
pub fn log_indicates_port_conflict(log: &str) -> bool {
    log.contains(PORT_CONFLICT_MARKER)
}

/// 本测试进程已分配但尚未释放的端口租约（#302）。
///
/// 只靠操作系统分配，同一进程里并行用例可能把刚释放的端口再分给另一个用例，
/// 而前一个用例的子进程还没来得及退出。租约保证端口在夹具释放（`TestGateway` 被 drop）
/// 前不再分给本进程的其它用例；跨进程的竞争仍由重试兜底。
static LEASED_PORTS: LazyLock<Mutex<HashSet<u16>>> = LazyLock::new(|| Mutex::new(HashSet::new()));

/// 先占一个临时端口再立即释放，返回它的地址。
///
/// 释放之后、网关子进程绑上之前存在竞争窗口；后果由 `spawn_gateway_with_ports` 的重试兜住。
/// 端口会登记到进程内租约，直到对应 `TestGateway` 释放。
pub fn reserve_port() -> SocketAddr {
    let mut leased = LEASED_PORTS
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    loop {
        let probe = TcpListener::bind("127.0.0.1:0").expect("bind ephemeral loopback port");
        let addr = probe.local_addr().expect("local_addr");
        drop(probe);
        if leased.insert(addr.port()) {
            return addr;
        }
    }
}

/// 归还 `reserve_port` 登记的端口租约；未登记过的地址忽略。
pub fn release_port(addr: SocketAddr) {
    let mut leased = LEASED_PORTS
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    leased.remove(&addr.port());
}

/// 只起子进程、不等就绪。供「预期启动失败」的测试使用（退出码 / stderr 断言）。
///
/// `extra_env` 在夹具默认值**之后**应用，可覆盖任意变量；若覆盖了两把密钥变量，
/// 结构体里记录的 token 不再反映子进程的真实环境。
pub fn start_gateway(upstream_base: &str, extra_env: &[(&str, &str)]) -> TestGateway {
    start_gateway_at(reserve_port(), upstream_base, extra_env)
}

/// 在指定地址上起子进程、不等就绪。
pub fn start_gateway_at(
    addr: SocketAddr,
    upstream_base: &str,
    extra_env: &[(&str, &str)],
) -> TestGateway {
    let gateway_token = random_token();
    let upstream_key = random_token();
    let log_path = std::env::temp_dir().join(format!(
        "ai-gateway-passthrough-{}.log",
        uuid::Uuid::new_v4().simple()
    ));
    let log_file = File::create(&log_path).expect("create gateway log file");

    let child = Command::new(gateway_bin())
        .env("GATEWAY_LISTEN_ADDR", addr.to_string())
        .env("GATEWAY_UPSTREAM_BASE_URL", upstream_base)
        // wiremock 是 http://；Config 只在 loopback 监听 + 此开关下接受 http 上游（T003）。夹具永远绑 127.0.0.1。
        .env("GATEWAY_UPSTREAM_ALLOW_HTTP", "1")
        .env("GATEWAY_TOKEN", &gateway_token)
        .env("DEEPSEEK_API_KEY", &upstream_key)
        // 固定日志级别，避免开发机 shell 的 RUST_LOG 让「listening」断言漂移；可被 extra_env 覆盖。
        .env("RUST_LOG", "info")
        // T023 / C-009：默认隔离开发机代理。开发机常带 HTTP_PROXY，子进程会继承并把
        // 发往 loopback 上游（wiremock / 自建 TCP 假上游）的请求送去代理——那样断言的
        // 是代理的行为，不是网关的行为（tests/leak.rs 的 502 断言就是这样在开发机上
        // 「假通过」的）。这里默认给 loopback 开豁免，extra_env 仍可覆盖。
        .env("NO_PROXY", "127.0.0.1,localhost")
        .env("no_proxy", "127.0.0.1,localhost")
        .envs(extra_env.iter().copied())
        .stdout(Stdio::from(
            log_file.try_clone().expect("clone log file handle"),
        ))
        .stderr(Stdio::from(log_file))
        .spawn()
        .expect("spawn gateway binary");

    TestGateway {
        addr,
        base: format!("http://{addr}"),
        child,
        log_path,
        gateway_token,
        upstream_key,
    }
}

/// 等就绪的失败原因。
#[derive(Debug)]
pub enum StartupFailure {
    /// 子进程已经退出，日志里是端口被占用：换端口重试。
    PortConflict,
    /// 其它失败（真实启动失败或等满超时）：附日志文件尾部 2 KiB，由调用方 panic。
    Other(String),
}

/// 日志里是否出现「本子进程自己」的 `listening` 记录。
///
/// 网关以 JSON 结构化日志输出 `info!(listen = %addr, "listening")`，`listen` 在
/// `fields.listen`；只认分配地址，不认别的进程在同一端口上的响应。
pub fn log_reports_listening(log: &str, expected: SocketAddr) -> bool {
    log.lines().any(|line| {
        serde_json::from_str::<Value>(line)
            .ok()
            .and_then(|value| {
                value
                    .get("fields")
                    .and_then(|fields| fields.get("listen"))
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .map(|listen| listen_matches(listen, expected))
            })
            .unwrap_or(false)
    })
}

/// 比对日志里的监听地址与分配的地址，兼容 IPv6 `[::1]:port` 与回环写法。
fn listen_matches(reported: &str, expected: SocketAddr) -> bool {
    if reported == expected.to_string() {
        return true;
    }
    let Ok(actual) = reported.parse::<SocketAddr>() else {
        return false;
    };
    if actual == expected {
        return true;
    }
    actual.port() == expected.port()
        && actual.ip().is_loopback()
        && expected.ip().is_loopback()
        && actual.ip().to_canonical() == expected.ip().to_canonical()
}

/// 轮询就绪：要求本子进程存活、日志出现自己的 `listening` 记录且 `/healthz` 返回 200。
///
/// 先查子进程退出并按日志区分端口竞争与真实失败；日志出现 `listening` 后探 `/healthz`，
/// 探活成功后还要确认子进程未退出——端口上别人的 200 不能当成就绪。进程还活着就继续等，直到超时。
pub async fn wait_healthy(gw: &mut TestGateway) -> Result<(), StartupFailure> {
    let timeout = Duration::from_millis(
        std::env::var("GATEWAY_TEST_TIMEOUT_MS")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(10_000),
    );
    // 开发机的 HTTP_PROXY 不得把 loopback 探活送去代理。
    let client = reqwest::Client::builder()
        .no_proxy()
        .connect_timeout(Duration::from_millis(500))
        // 只有 connect 超时是不够的：端口上如果蹲着一个「只 accept 不回话」的监听，
        // 连接会成功、请求会永远等下去，探活就把整个测试挂死。这里给整个请求加超时。
        .timeout(Duration::from_millis(1000))
        .build()
        .expect("build probe client");
    let deadline = Instant::now() + timeout;
    loop {
        // 先看子进程是否已经退出：要么端口被抢，要么真的启动失败。
        if let Ok(Some(_status)) = gw.child.try_wait() {
            let log = std::fs::read_to_string(&gw.log_path).unwrap_or_default();
            return Err(if log_indicates_port_conflict(&log) {
                StartupFailure::PortConflict
            } else {
                StartupFailure::Other(log_tail(&gw.log_path, 2048))
            });
        }
        let log = std::fs::read_to_string(&gw.log_path).unwrap_or_default();
        if log_reports_listening(&log, gw.addr) {
            if let Ok(resp) = client.get(format!("{}/healthz", gw.base)).send().await {
                if resp.status() == reqwest::StatusCode::OK {
                    // 探活后再确认本子进程还活着，避免把刚退出进程留下的 200 当成就绪。
                    if let Ok(None) = gw.child.try_wait() {
                        return Ok(());
                    }
                    let log = std::fs::read_to_string(&gw.log_path).unwrap_or_default();
                    return Err(if log_indicates_port_conflict(&log) {
                        StartupFailure::PortConflict
                    } else {
                        StartupFailure::Other(log_tail(&gw.log_path, 2048))
                    });
                }
            }
        }
        if Instant::now() >= deadline {
            return Err(StartupFailure::Other(format!(
                "gateway at {} not healthy within {timeout:?} (no matching listening log); last 2 KiB of {}:\n{}",
                gw.base,
                gw.log_path.display(),
                log_tail(&gw.log_path, 2048)
            )));
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

/// 读整个日志文件（WP05 的 leak 测试用）。
pub async fn read_log(g: &TestGateway) -> String {
    std::fs::read_to_string(&g.log_path).unwrap_or_default()
}

// ─── 主题2：临时 key 库夹具（usage / leak 共用）───────────────────────────────

/// 临时 SQLite key 库文件，Drop 时删除。
pub struct TempDb {
    pub path: PathBuf,
}

impl Drop for TempDb {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

/// 健康身份链（org o1 / subject u1 / key k1，tenant t1）+ 可选归属列与绑定值。
///
/// 库里只存 `plaintext` 的 SHA-256 小写十六进制哈希，明文不落库。
/// 归属列可只给一部分（模拟管理面逐步补列）。
pub async fn build_key_db(
    plaintext: &str,
    columns: &[&str],
    bindings: Option<(&str, &str, &str)>,
) -> TempDb {
    use sha2::{Digest, Sha256};
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};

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
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal', login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active')",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("create table");
    }
    for column in columns {
        sqlx::query(sqlx::AssertSqlSafe(format!(
            "ALTER TABLE virtual_keys ADD COLUMN {column} TEXT"
        )))
        .execute(&pool)
        .await
        .expect("add optional column");
    }
    for seed in [
        "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u1','t1','internal',1,'active')",
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u1','o1','org_member',1)",
    ] {
        sqlx::query(seed).execute(&pool).await.expect("seed");
    }
    let hash = Sha256::digest(plaintext.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES ('k1','t1',?1,1,'u1','o1')")
        .bind(hash)
        .execute(&pool).await.expect("seed key");
    if let Some((project, application, tool)) = bindings {
        for (column, value) in [
            ("default_project_id", project),
            ("default_application_id", application),
            ("default_tool_id", tool),
        ] {
            if columns.contains(&column) {
                sqlx::query(sqlx::AssertSqlSafe(format!(
                    "UPDATE virtual_keys SET {column}=?1 WHERE id='k1'"
                )))
                .bind(value)
                .execute(&pool)
                .await
                .expect("seed attribution");
            }
        }
    }
    pool.close().await;
    TempDb { path }
}

fn log_tail(path: &Path, max: usize) -> String {
    let bytes = std::fs::read(path).unwrap_or_default();
    let start = bytes.len().saturating_sub(max);
    String::from_utf8_lossy(&bytes[start..]).into_owned()
}

// ─── 主题：OpenAI Chat 入口的共享夹具（WP06）────────────────────────────────

/// WP06 虚拟 key 库里的明文 key（只进请求头，不进日志）。
pub const CHAT_KEY: &str = "wp06-chat-key-0123456789abcdef";

/// 带虚拟 key 库起网关。返回 TempDb 以免库文件被提前删掉。
pub async fn spawn_chat_gateway(
    upstream_base: &str,
    extra: &[(&str, &str)],
) -> (TempDb, TestGateway) {
    let db = build_key_db(CHAT_KEY, &[], None).await;
    let path = db.path.to_string_lossy().into_owned();
    let mut env = vec![
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", path.as_str()),
    ];
    env.extend_from_slice(extra);
    let gw = spawn_gateway(upstream_base, &env).await;
    (db, gw)
}

/// 不走代理的 HTTP 客户端。
///
/// 开发机常带 `HTTP_PROXY`：走代理的客户端会把 loopback 请求送去代理，
/// 断言的就不再是网关的行为（C-009）。这里一律 `no_proxy()`。
pub fn chat_client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        // 网关自己不重定向；不跟随才能看清它真的回了 3xx（而不是被客户端悄悄跟掉）。
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .expect("build chat client")
}

/// POST `/v1/chat/completions`。返回 `(状态码, 响应体, x-request-id)`。
pub async fn post_chat(gw: &TestGateway, key: &str, body: &str) -> (u16, String, Option<String>) {
    let resp = chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(body.to_string())
        .send()
        .await
        .expect("send chat request");
    let status = resp.status().as_u16();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .map(|v| v.to_str().unwrap_or_default().to_string());
    let text = resp.text().await.unwrap_or_default();
    (status, text, request_id)
}

/// 从网关日志里还原 UsageFact 事件。
pub fn usage_facts(log: &str) -> Vec<Value> {
    log.lines()
        .filter(|line| line.contains("\"usage_fact\""))
        .filter_map(|line| {
            let parsed: Value = serde_json::from_str(line).ok()?;
            let raw = parsed
                .get("usage_fact")
                .or_else(|| parsed.get("fields")?.get("usage_fact"))?
                .as_str()?
                .to_string();
            serde_json::from_str(&raw).ok()
        })
        .collect()
}

/// 观测行：一次请求一条。
pub fn observations(log: &str) -> Vec<Value> {
    log.lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter(|v| {
            v.get("fields")
                .and_then(|f| f.get("message"))
                .and_then(|m| m.as_str())
                == Some("request")
        })
        .collect()
}

/// 转换诊断日志行（`fields.message == "conversion_diagnostics"`）。
pub fn conversion_diagnostics(log: &str) -> Vec<Value> {
    log.lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter(|v| {
            v.get("fields")
                .and_then(|f| f.get("message"))
                .and_then(|m| m.as_str())
                == Some("conversion_diagnostics")
        })
        .collect()
}

/// OpenAI 错误信封的形状断言：必须是 `{"error":{message,type,param,code}}`。
pub fn assert_openai_error(body: &str) -> Value {
    let v: Value =
        serde_json::from_str(body).unwrap_or_else(|e| panic!("错误体不是 JSON: {e}: {body}"));
    assert!(v.get("error").is_some(), "必须有 error 对象: {body}");
    let err = &v["error"];
    assert!(err["message"].is_string(), "message 必须是字符串: {body}");
    assert!(err["type"].is_string(), "type 必须是字符串: {body}");
    assert!(
        err.get("param").is_some() && err.get("code").is_some(),
        "param / code 必须存在（可为 null）: {body}"
    );
    v
}

/// 假上游的脚本动作。
#[derive(Clone)]
pub enum UpstreamStep {
    /// 写响应头。
    Headers {
        /// 状态行，如 `"200 OK"`。
        status: &'static str,
        /// `content-type`。
        content_type: &'static str,
        /// `content-length`：给了就写进响应头。
        ///
        /// 故意「承诺多、给少」可以造出**传输中途的错误**（reqwest 报 body 不完整），
        /// 这与「干净 EOF」是两条不同的失败路径。
        content_length: Option<usize>,
    },
    /// 写一段字节（可以是 SSE 事件的一部分）。
    Bytes(Vec<u8>),
    /// 等待一段时间（用来观察「上游还没结束，客户端已经收到首字节」）。
    Sleep(Duration),
    /// 关闭连接。
    Close,
}

/// 假上游的观测数据。
#[derive(Clone, Default)]
pub struct UpstreamLog {
    /// 每次 write 成功的相对时刻（毫秒）。
    pub writes: Vec<u64>,
    /// 第一次 write 失败的相对时刻（毫秒）：客户端断连的证据。
    pub write_error_at: Option<u64>,
}

/// 起一个 TCP 假上游：接受连接 → 读完请求 → 按脚本写响应。
///
/// wiremock 控制不了分片时序（一个响应体要么整体到要么不到），
/// 所以流式用例要自己造上游。返回 `(地址, 日志, 句柄)`。
pub async fn tcp_upstream(
    script: Vec<UpstreamStep>,
) -> (SocketAddr, Arc<Mutex<UpstreamLog>>, JoinHandle<()>) {
    let listener = AsyncTcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind fake upstream");
    let addr = listener.local_addr().expect("fake upstream addr");
    let log = Arc::new(Mutex::new(UpstreamLog::default()));
    let log2 = log.clone();
    let handle = tokio::spawn(async move {
        loop {
            let (mut sock, _) = match listener.accept().await {
                Ok(v) => v,
                Err(_) => break,
            };
            let script = script.clone();
            let log3 = log2.clone();
            tokio::spawn(async move {
                read_http_request(&mut sock).await;
                let started = std::time::Instant::now();
                for step in script {
                    match step {
                        UpstreamStep::Headers {
                            status,
                            content_type,
                            content_length,
                        } => {
                            let length = match content_length {
                                Some(len) => format!("content-length: {len}\r\n"),
                                None => String::new(),
                            };
                            let head = format!(
                                "HTTP/1.1 {status}\r\ncontent-type: {content_type}\r\ncache-control: no-cache\r\n{length}\r\n"
                            );
                            if sock.write_all(head.as_bytes()).await.is_err() {
                                break;
                            }
                        }
                        UpstreamStep::Bytes(b) => {
                            if sock.write_all(&b).await.is_err() {
                                log3.lock().unwrap().write_error_at =
                                    Some(started.elapsed().as_millis() as u64);
                                break;
                            }
                            log3.lock()
                                .unwrap()
                                .writes
                                .push(started.elapsed().as_millis() as u64);
                        }
                        UpstreamStep::Sleep(d) => tokio::time::sleep(d).await,
                        UpstreamStep::Close => break,
                    }
                }
                let _ = sock.shutdown().await;
            });
        }
    });
    (addr, log, handle)
}

/// 读完一个 HTTP 请求（头 + 按 `Content-Length` 读 body），避免对端拿到 RST。
async fn read_http_request(sock: &mut TcpStream) {
    let mut buf = vec![0u8; 65536];
    let mut total = 0usize;
    let head_end = loop {
        let n = match sock.read(&mut buf[total..]).await {
            Ok(n) => n,
            Err(_) => return,
        };
        if n == 0 {
            return;
        }
        total += n;
        if let Some(p) = buf[..total].windows(4).position(|w| w == b"\r\n\r\n") {
            break p + 4;
        }
    };
    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
    let content_length: usize = head
        .lines()
        .find(|l| l.to_ascii_lowercase().starts_with("content-length:"))
        .and_then(|l| l.split(':').nth(1).unwrap().trim().parse().ok())
        .unwrap_or(0);
    let mut got = total - head_end;
    while got < content_length {
        match sock.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(n) => got += n,
        }
    }
}

// ─── 规划 M0.2：临时登记库夹具（admin_snapshot 共用）─────────────────────────

/// 登记夹具的一行种子（对应 `endpoints` 表的一行）。
pub struct RegistrySeed {
    pub id: &'static str,
    pub provider: &'static str,
    pub group: &'static str,
    pub format: &'static str,
    pub model: &'static str,
    pub base: &'static str,
    pub priority: i64,
    pub enabled: bool,
}

impl RegistrySeed {
    /// 一条常规对话部署：p1 接入方、anthropic_messages、loopback http 地址。
    pub fn chat(id: &'static str, group: &'static str, priority: i64) -> Self {
        Self {
            id,
            provider: "p1",
            group,
            format: "anthropic_messages",
            model: group,
            base: "http://127.0.0.1:9",
            priority,
            enabled: true,
        }
    }
}

/// 建一个最小登记库：providers 两家（凭证都指向 `DEEPSEEK_API_KEY`，`spawn_gateway`
/// 已设置该变量）、`endpoints` 按种子插入。表结构只含网关探测与加载用到的列。
pub async fn build_registry_db(seeds: &[RegistrySeed]) -> TempDb {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};

    let path = std::env::temp_dir().join(format!(
        "aigateway-registry-{}.db",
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
        .expect("open fixture registry db");
    sqlx::query(
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
    )
    .execute(&pool)
    .await
    .expect("create providers");
    sqlx::query(
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
    )
    .execute(&pool)
    .await
    .expect("create endpoints");
    for (pid, name) in [("p1", "Provider One"), ("p2", "Provider Two")] {
        sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES (?1, ?2, 'DEEPSEEK_API_KEY', 1)")
            .bind(pid)
            .bind(name)
            .execute(&pool)
            .await
            .expect("seed provider");
    }
    for seed in seeds {
        sqlx::query("INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES (?1, ?2, ?3, ?4, ?5, ?6, 'chat', ?7, ?8)")
            .bind(seed.id)
            .bind(seed.provider)
            .bind(seed.group)
            .bind(seed.format)
            .bind(seed.model)
            .bind(seed.base)
            .bind(seed.priority)
            .bind(seed.enabled as i64)
            .execute(&pool)
            .await
            .expect("seed endpoint");
    }
    pool.close().await;
    TempDb { path }
}

/// 完整登记库夹具（#186）：在 `build_registry_db` 的最小表之外补齐
/// 模型组与可见性、配额策略、设置表，以及接入方与接入点的可选列。
/// 老库兼容路径仍由 `build_registry_db` 的最小表覆盖。
pub async fn build_full_registry_db(seeds: &[RegistrySeed]) -> TempDb {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};

    let path = std::env::temp_dir().join(format!(
        "aigateway-registry-full-{}.db",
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
        .expect("open full fixture registry db");
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, logo TEXT, logo_color TEXT, type TEXT DEFAULT 'custom', website TEXT, api_key_url TEXT, sort_order INTEGER, credential_mode TEXT, credential_ciphertext TEXT, credential_fingerprint TEXT, credential_hint TEXT)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT, effort_default TEXT, system_prompt_update TEXT, tool_update TEXT)",
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER NOT NULL DEFAULT 1, default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT NOT NULL DEFAULT 'priority', sort_order INTEGER)",
        "CREATE TABLE model_group_visibility (model_group_id TEXT NOT NULL, org_id TEXT NOT NULL, PRIMARY KEY (model_group_id, org_id))",
        "CREATE TABLE quota_policies (scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month', max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, limit_mode TEXT NOT NULL DEFAULT 'soft', overage_action TEXT NOT NULL DEFAULT 'alert', reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id))",
    ] {
        sqlx::query(ddl)
            .execute(&pool)
            .await
            .expect("create full fixture table");
    }
    for (pid, name) in [("p1", "Provider One"), ("p2", "Provider Two")] {
        sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES (?1, ?2, 'DEEPSEEK_API_KEY', 1)")
            .bind(pid)
            .bind(name)
            .execute(&pool)
            .await
            .expect("seed full fixture provider");
    }
    for seed in seeds {
        sqlx::query("INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES (?1, ?2, ?3, ?4, ?5, ?6, 'chat', ?7, ?8)")
            .bind(seed.id)
            .bind(seed.provider)
            .bind(seed.group)
            .bind(seed.format)
            .bind(seed.model)
            .bind(seed.base)
            .bind(seed.priority)
            .bind(seed.enabled as i64)
            .execute(&pool)
            .await
            .expect("seed full fixture endpoint");
    }
    pool.close().await;
    TempDb { path }
}
