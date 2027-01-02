//! #279 用量事件记录上游尝试次数与半开探测结果：黑盒集成测试。
//!
//! 全部经真实网关子进程 + 可编程 TCP 假上游 + 临时 key 库 / 登记库 / 用量库：
//! - AC-1：重试成功、重试耗尽、多候选故障转移（含熔断跳过）、熔断直接拒绝、
//!   进入选路前拒绝、用量库写入与 v9 迁移（含 #352 追加的 mcp 列）；
//! - AC-2：半开探测 `recovered` / `unrecovered` / `reopened` 与多候选归一；
//! - AC-3：新字段不含凭据、正文或身份敏感值，既有日汇总口径不变。
mod common;

use std::{
    net::SocketAddr,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};

use common::{
    build_full_registry_db, build_key_db, build_registry_db, chat_client, gateway_bin, read_log,
    spawn_gateway, usage_facts, RegistrySeed, TempDb, TestGateway,
};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::Row;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
};

const KEY: &str = "usage-observability-key-0123456789";
const REQUEST_BODY: &str = r#"{"model":"deepseek-chat","messages":[]}"#;
const ANTHROPIC_OK: &str = r#"{"id":"msg_279","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":4}}"#;
const ERROR_500: &str =
    r#"{"type":"error","error":{"type":"server_error","message":"upstream failed"}}"#;
const LOOPBACK: &[(&str, &str)] = &[
    ("NO_PROXY", "127.0.0.1,localhost"),
    ("no_proxy", "127.0.0.1,localhost"),
];

// ─── 可编程假上游 ────────────────────────────────────────────────────────────

#[derive(Clone, Copy)]
enum Behavior {
    /// 读完请求立即断开（拿不到响应头）。
    CloseAfterRead,
    /// 返回 Anthropic 消息 200。
    RespondOk,
    /// 返回 500：拿到响应头，按熔断健康口径算存活。
    Respond500,
}

async fn read_request(sock: &mut TcpStream) {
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

async fn spawn_fake(script: Vec<Behavior>) -> (SocketAddr, Arc<AtomicUsize>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let accepts = Arc::new(AtomicUsize::new(0));
    let counter = accepts.clone();
    tokio::spawn(async move {
        let mut i = 0usize;
        loop {
            let (mut sock, _) = match listener.accept().await {
                Ok(v) => v,
                Err(_) => break,
            };
            counter.fetch_add(1, Ordering::SeqCst);
            let behavior = script
                .get(i)
                .or_else(|| script.last())
                .copied()
                .unwrap_or(Behavior::CloseAfterRead);
            i += 1;
            tokio::spawn(async move {
                read_request(&mut sock).await;
                match behavior {
                    Behavior::CloseAfterRead => {
                        let _ = sock.shutdown().await;
                    }
                    Behavior::RespondOk => {
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{}",
                            ANTHROPIC_OK.len(),
                            ANTHROPIC_OK
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    }
                    Behavior::Respond500 => {
                        let resp = format!(
                            "HTTP/1.1 500 Internal Server Error\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{}",
                            ERROR_500.len(),
                            ERROR_500
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    }
                }
            });
        }
    });
    (addr, accepts)
}

// ─── 夹具与断言辅助 ──────────────────────────────────────────────────────────

fn client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(5))
        .build()
        .unwrap()
}

/// 带临时虚拟 key 库起网关：走虚拟 key 模式，保证产生 UsageFact。
async fn spawn_vk(upstream_base: &str, extra: &[(&str, &str)]) -> (TempDb, TestGateway) {
    let db = build_key_db(KEY, &[], None).await;
    let path = db.path.to_string_lossy().into_owned();
    let mut env = vec![
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", path.as_str()),
    ];
    env.extend_from_slice(LOOPBACK);
    env.extend_from_slice(extra);
    let gw = spawn_gateway(upstream_base, &env).await;
    (db, gw)
}

async fn post_path(gw: &TestGateway, path: &str, key: &str, body: &str) -> (u16, String, String) {
    let resp = client()
        .post(format!("{}{path}", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(body.to_string())
        .send()
        .await
        .expect("send request");
    let status = resp.status().as_u16();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let text = resp.text().await.unwrap_or_default();
    (status, text, request_id)
}

async fn post_messages(gw: &TestGateway, body: &str) -> (u16, String, String) {
    post_path(gw, "/v1/messages", KEY, body).await
}

/// 等指定 request_id 的 UsageFact 落盘（旁路队列异步写出）。
async fn wait_fact(gw: &TestGateway, request_id: &str) -> Value {
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        let facts = usage_facts(&read_log(gw).await);
        if let Some(fact) = facts
            .into_iter()
            .find(|fact| fact.get("request_id").and_then(Value::as_str) == Some(request_id))
        {
            return fact;
        }
        assert!(
            Instant::now() < deadline,
            "等待请求 {request_id} 的 UsageFact 超时；日志末尾：\n{}",
            tail(&read_log(gw).await, 2048)
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

async fn wait_fact_count(gw: &TestGateway, expected: usize) -> Vec<Value> {
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        let facts = usage_facts(&read_log(gw).await);
        if facts.len() >= expected {
            return facts;
        }
        assert!(
            Instant::now() < deadline,
            "等待 {expected} 条 UsageFact 超时，当前 {}；日志末尾：\n{}",
            facts.len(),
            tail(&read_log(gw).await, 2048)
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

fn tail(s: &str, max: usize) -> &str {
    if s.len() <= max {
        s
    } else {
        &s[s.len() - max..]
    }
}

fn seed(id: &'static str, group: &'static str, base: &str, priority: i64) -> RegistrySeed {
    let base: &'static str = Box::leak(base.to_string().into_boxed_str());
    RegistrySeed {
        id,
        provider: "p1",
        group,
        format: "anthropic_messages",
        model: group,
        base,
        priority,
        enabled: true,
    }
}

fn temp_db_path(tag: &str) -> std::path::PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "aigateway-usage-obs-{tag}-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    dir.join("usage.db")
}

async fn open_sqlite(path: &std::path::Path) -> sqlx::SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("打开 SQLite")
}

async fn table_columns(path: &std::path::Path, table: &str) -> Vec<(String, String, bool)> {
    let pool = open_sqlite(path).await;
    let rows = sqlx::query(sqlx::AssertSqlSafe(format!(
        "PRAGMA table_info(\"{table}\")"
    )))
    .fetch_all(&pool)
    .await
    .expect("读表结构");
    pool.close().await;
    rows.iter()
        .map(|row| {
            (
                row.get::<String, _>("name"),
                row.get::<String, _>("type"),
                row.get::<i64, _>("notnull") == 0,
            )
        })
        .collect()
}

fn column_names(cols: &[(String, String, bool)]) -> Vec<&str> {
    cols.iter().map(|(name, _, _)| name.as_str()).collect()
}

const FAST_CIRCUIT: &[(&str, &str)] = &[
    ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
    ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
    ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
];

// ─── AC-1：尝试次数 ──────────────────────────────────────────────────────────

#[tokio::test]
async fn ac1_retry_success_records_two_upstream_attempts() {
    let (addr, accepts) = spawn_fake(vec![Behavior::CloseAfterRead, Behavior::RespondOk]).await;
    let extra = [
        ("GATEWAY_UPSTREAM_MAX_RETRIES", "1"),
        ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
        ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "10"),
    ];
    let (_db, gw) = spawn_vk(&format!("http://{addr}"), &extra).await;

    let (status, body, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 200, "重试后应成功：{body}");
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        2,
        "首次失败 + 重试成功共 2 次"
    );

    let fact = wait_fact(&gw, &request_id).await;
    assert_eq!(
        fact.get("upstream_attempts"),
        Some(&json!(2)),
        "重试成功应记实际发送的 2 次：{fact}"
    );
    assert_eq!(
        fact.get("circuit_probe"),
        Some(&Value::Null),
        "正常重试不是半开探测：{fact}"
    );
    assert_eq!(fact["status_code"], json!(200));
}

#[tokio::test]
async fn ac1_retry_exhausted_records_all_upstream_attempts() {
    let (addr, accepts) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let extra = [
        ("GATEWAY_UPSTREAM_MAX_RETRIES", "2"),
        ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
        ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "10"),
    ];
    let (_db, gw) = spawn_vk(&format!("http://{addr}"), &extra).await;

    let (status, body, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 502, "重试耗尽应失败：{body}");
    assert_eq!(accepts.load(Ordering::SeqCst), 3, "首次 + 2 次重试共 3 次");

    let fact = wait_fact(&gw, &request_id).await;
    assert_eq!(
        fact.get("upstream_attempts"),
        Some(&json!(3)),
        "重试耗尽应记实际发送的 3 次：{fact}"
    );
    assert_eq!(fact.get("circuit_probe"), Some(&Value::Null));
    assert_eq!(fact["status_code"], json!(502));
}

#[tokio::test]
async fn ac1_circuit_open_rejection_records_zero_attempts_without_probe() {
    let (addr, accepts) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let mut extra = FAST_CIRCUIT.to_vec();
    extra.extend_from_slice(&[
        ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
        ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "60000"),
    ]);
    let (_db, gw) = spawn_vk(&format!("http://{addr}"), &extra).await;

    let (status1, _, request_id1) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status1, 502);
    let fact1 = wait_fact(&gw, &request_id1).await;
    assert_eq!(fact1.get("upstream_attempts"), Some(&json!(1)));
    assert_eq!(fact1.get("circuit_probe"), Some(&Value::Null));

    let (status2, body2, request_id2) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status2, 503, "熔断打开直接拒绝：{body2}");
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        1,
        "熔断打开后不得再触达上游"
    );
    let fact2 = wait_fact(&gw, &request_id2).await;
    assert_eq!(
        fact2.get("upstream_attempts"),
        Some(&json!(0)),
        "未向上游发送必须记 0，不能是 null：{fact2}"
    );
    assert_eq!(
        fact2.get("circuit_probe"),
        Some(&Value::Null),
        "熔断直接拒绝没有拿到探测名额，不能标成探测：{fact2}"
    );
    assert_eq!(fact2["status_code"], json!(503));
}

#[tokio::test]
async fn ac1_failover_accumulates_attempts_and_skips_open_circuit_candidates() {
    let (addr_a, accepts_a) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let (addr_b, accepts_b) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let (addr_c, accepts_c) = spawn_fake(vec![Behavior::RespondOk]).await;
    let seeds = [
        seed("a", "m-skip", &format!("http://{addr_a}"), 30),
        seed("b", "m-skip", &format!("http://{addr_b}"), 20),
        seed("c", "m-skip", &format!("http://{addr_c}"), 10),
    ];
    let registry = build_registry_db(&seeds).await;
    let reg_path = registry.path.to_string_lossy().into_owned();
    let extra = [
        ("GATEWAY_REGISTRY_SQLITE_PATH", reg_path.as_str()),
        ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
        ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "3"),
        ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "60000"),
        ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "1"),
        ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "1"),
    ];
    let (_db, gw) = spawn_vk("http://127.0.0.1:9", &extra).await;

    let body = r#"{"model":"m-skip","messages":[]}"#;
    // 1–3：a、b 各连续失败 3 次达到阈值；c 成功。每次请求都要累计 a、b、c 的 3 次尝试。
    for round in 1..=3 {
        let (status, resp, request_id) = post_messages(&gw, body).await;
        assert_eq!(status, 200, "第 {round} 轮应由 c 服务：{resp}");
        let fact = wait_fact(&gw, &request_id).await;
        assert_eq!(
            fact.get("upstream_attempts"),
            Some(&json!(3)),
            "第 {round} 轮应累计 a、b、c 三个候选的实际尝试：{fact}"
        );
        assert_eq!(fact.get("circuit_probe"), Some(&Value::Null));
    }
    // 4：a、b 熔断打开被跳过，不计入尝试次数；只有 c 实际发送 1 次。
    let (status, resp, request_id) = post_messages(&gw, body).await;
    assert_eq!(status, 200, "第 4 轮仍由 c 服务：{resp}");
    let fact = wait_fact(&gw, &request_id).await;
    assert_eq!(
        fact.get("upstream_attempts"),
        Some(&json!(1)),
        "熔断跳过的候选不得计入尝试次数：{fact}"
    );
    assert_eq!(accepts_a.load(Ordering::SeqCst), 3, "a 第 4 轮被熔断跳过");
    assert_eq!(accepts_b.load(Ordering::SeqCst), 3, "b 第 4 轮被熔断跳过");
    assert_eq!(accepts_c.load(Ordering::SeqCst), 4);
}

#[tokio::test]
async fn ac1_pre_routing_rejections_record_zero_attempts_or_no_event() {
    let (addr, accepts) = spawn_fake(vec![Behavior::RespondOk]).await;
    let base = format!("http://{addr}");
    let seeds = [
        seed("d-quota", "quota-model", &base, 10),
        seed("d-hidden", "hidden-model", &base, 10),
    ];
    let registry = build_full_registry_db(&seeds).await;
    {
        let pool = open_sqlite(&registry.path).await;
        sqlx::query(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action) \
             VALUES ('org', 'o1', 'month', 0, 'hard', 'reject')",
        )
        .execute(&pool)
        .await
        .expect("写入配额策略");
        sqlx::query(
            "INSERT INTO model_groups (id, display_name, description, published, sort_strategy) \
             VALUES ('hidden-model', 'Hidden', '', 0, 'priority')",
        )
        .execute(&pool)
        .await
        .expect("写入未发布模型组");
        pool.close().await;
    }
    let reg_path = registry.path.to_string_lossy().into_owned();
    let extra = [
        ("GATEWAY_REGISTRY_SQLITE_PATH", reg_path.as_str()),
        ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
    ];
    let (_db, gw) = spawn_vk("http://127.0.0.1:9", &extra).await;

    // 配额拒绝（429）与模型不可见（404）：进入选路前拒绝，记 0 次且无探测。
    let (status, _, _) = post_messages(&gw, r#"{"model":"quota-model","messages":[]}"#).await;
    assert_eq!(status, 429, "配额拒绝应为 429");
    let facts = wait_fact_count(&gw, 1).await;
    assert_eq!(facts.len(), 1);
    assert_eq!(facts[0].get("upstream_attempts"), Some(&json!(0)));
    assert_eq!(facts[0].get("circuit_probe"), Some(&Value::Null));
    assert_eq!(facts[0]["status_code"], json!(429));

    let auth_fail = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", "Bearer not-a-valid-key")
        .header("content-type", "application/json")
        .body(r#"{"model":"quota-model","messages":[]}"#)
        .send()
        .await
        .expect("send invalid key request");
    assert_eq!(auth_fail.status().as_u16(), 401);

    let (status, _, request_id) =
        post_messages(&gw, r#"{"model":"hidden-model","messages":[]}"#).await;
    assert_eq!(status, 404, "未发布模型不可见");
    let fact = wait_fact(&gw, &request_id).await;
    assert_eq!(fact.get("upstream_attempts"), Some(&json!(0)));
    assert_eq!(fact.get("circuit_probe"), Some(&Value::Null));

    tokio::time::sleep(Duration::from_millis(300)).await;
    let all = usage_facts(&read_log(&gw).await);
    assert_eq!(
        all.len(),
        2,
        "401 不得产生 UsageFact，只剩 429 与 404 两条：{all:?}"
    );
    assert_eq!(
        accepts.load(Ordering::SeqCst),
        0,
        "进入选路前的拒绝不得触达上游"
    );
}

#[tokio::test]
async fn ac1_chat_and_responses_entries_record_attempts_and_probe() {
    let (addr, accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::RespondOk,
        Behavior::RespondOk,
    ])
    .await;
    let mut extra = FAST_CIRCUIT.to_vec();
    extra.extend_from_slice(&[
        ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
        ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "0"),
        ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "1"),
        ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "1"),
    ]);
    let (_db, gw) = spawn_vk(&format!("http://{addr}"), &extra).await;

    let (status, _, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 502, "首次失败打开熔断");
    let fact = wait_fact(&gw, &request_id).await;
    assert_eq!(fact.get("upstream_attempts"), Some(&json!(1)));
    assert_eq!(fact.get("circuit_probe"), Some(&Value::Null));

    let (status, body, request_id) = post_path(
        &gw,
        "/v1/chat/completions",
        KEY,
        r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}]}"#,
    )
    .await;
    assert_eq!(status, 200, "chat 入口半开探测应成功：{body}");
    let fact = wait_fact(&gw, &request_id).await;
    assert_eq!(
        fact.get("upstream_attempts"),
        Some(&json!(1)),
        "chat 入口也要写入尝试次数：{fact}"
    );
    assert_eq!(
        fact.get("circuit_probe"),
        Some(&json!("recovered")),
        "chat 入口半开探测成功并使线路恢复：{fact}"
    );

    let (status, body, request_id) = post_path(
        &gw,
        "/v1/responses",
        KEY,
        r#"{"model":"gpt-5","input":"hi"}"#,
    )
    .await;
    assert_eq!(status, 200, "responses 入口正常请求：{body}");
    let fact = wait_fact(&gw, &request_id).await;
    assert_eq!(
        fact.get("upstream_attempts"),
        Some(&json!(1)),
        "responses 入口也要写入尝试次数：{fact}"
    );
    assert_eq!(fact.get("circuit_probe"), Some(&Value::Null));
    assert_eq!(accepts.load(Ordering::SeqCst), 3);
}

// ─── AC-2：半开探测结果 ──────────────────────────────────────────────────────

fn probe_env() -> Vec<(&'static str, &'static str)> {
    let mut env = FAST_CIRCUIT.to_vec();
    env.extend_from_slice(&[
        ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
        ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "0"),
        ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "1"),
    ]);
    env
}

#[tokio::test]
async fn ac2_half_open_success_probe_closes_circuit_as_recovered() {
    let (addr, accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::RespondOk,
        Behavior::RespondOk,
    ])
    .await;
    let mut extra = probe_env();
    extra.push(("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "1"));
    let (_db, gw) = spawn_vk(&format!("http://{addr}"), &extra).await;

    let (status, _, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 502);
    let open = wait_fact(&gw, &request_id).await;
    assert_eq!(
        open.get("circuit_probe"),
        Some(&Value::Null),
        "打开熔断的失败请求不是探测"
    );

    let (status, body, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 200, "半开探测成功：{body}");
    let probe = wait_fact(&gw, &request_id).await;
    assert_eq!(probe.get("upstream_attempts"), Some(&json!(1)));
    assert_eq!(
        probe.get("circuit_probe"),
        Some(&json!("recovered")),
        "成功次数达到阈值并使熔断关闭应记 recovered：{probe}"
    );

    // 线路已关闭，后续正常请求不得再标成探测。
    let (status, _, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 200);
    let normal = wait_fact(&gw, &request_id).await;
    assert_eq!(normal.get("upstream_attempts"), Some(&json!(1)));
    assert_eq!(normal.get("circuit_probe"), Some(&Value::Null));
    assert_eq!(accepts.load(Ordering::SeqCst), 3);
}

#[tokio::test]
async fn ac2_half_open_success_below_threshold_marks_unrecovered_then_recovered() {
    let (addr, _accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::RespondOk,
        Behavior::RespondOk,
    ])
    .await;
    let mut extra = probe_env();
    extra.push(("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "2"));
    let (_db, gw) = spawn_vk(&format!("http://{addr}"), &extra).await;

    let (status, _, _) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 502);

    let (status, body, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 200, "第一次成功探测：{body}");
    let first = wait_fact(&gw, &request_id).await;
    assert_eq!(
        first.get("circuit_probe"),
        Some(&json!("unrecovered")),
        "半开成功次数 2 时一次成功探测不算恢复：{first}"
    );

    let (status, body, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 200, "第二次成功探测：{body}");
    let second = wait_fact(&gw, &request_id).await;
    assert_eq!(
        second.get("circuit_probe"),
        Some(&json!("recovered")),
        "达到成功次数使线路关闭应记 recovered：{second}"
    );
}

#[tokio::test]
async fn ac2_half_open_failure_probe_reopens_circuit_as_reopened() {
    let (addr, _accepts) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let mut extra = probe_env();
    extra.push(("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "1"));
    let (_db, gw) = spawn_vk(&format!("http://{addr}"), &extra).await;

    let (status, _, _) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 502);

    let (status, _, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 502, "探测失败仍返回 502");
    let probe = wait_fact(&gw, &request_id).await;
    assert_eq!(probe.get("upstream_attempts"), Some(&json!(1)));
    assert_eq!(
        probe.get("circuit_probe"),
        Some(&json!("reopened")),
        "半开探测失败使线路回到熔断应记 reopened：{probe}"
    );
}

#[tokio::test]
async fn ac2_http_error_headers_count_as_probe_success_not_reopened() {
    let (addr, _accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::Respond500,
        Behavior::Respond500,
    ])
    .await;
    let mut extra = probe_env();
    extra.push(("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "2"));
    let (_db, gw) = spawn_vk(&format!("http://{addr}"), &extra).await;

    let (status, _, _) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 502);

    // 拿到 500 响应头即算上游存活：是成功的探测，但成功次数未到阈值。
    let (status, _, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 500);
    let first = wait_fact(&gw, &request_id).await;
    assert_eq!(
        first.get("circuit_probe"),
        Some(&json!("unrecovered")),
        "拿到 500 响应头应算探测成功而非 reopened：{first}"
    );

    let (status, _, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 500);
    let second = wait_fact(&gw, &request_id).await;
    assert_eq!(
        second.get("circuit_probe"),
        Some(&json!("recovered")),
        "第二次成功探测达到阈值并使线路关闭：{second}"
    );
}

#[tokio::test]
async fn ac2_failover_after_probe_failure_keeps_reopened_priority() {
    let (addr_a, accepts_a) = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let (addr_b, _accepts_b) = spawn_fake(vec![Behavior::RespondOk]).await;
    let seeds = [
        seed("a", "m-probe", &format!("http://{addr_a}"), 30),
        seed("b", "m-probe", &format!("http://{addr_b}"), 10),
    ];
    let registry = build_registry_db(&seeds).await;
    let reg_path = registry.path.to_string_lossy().into_owned();
    let mut extra = probe_env();
    extra.extend_from_slice(&[
        ("GATEWAY_REGISTRY_SQLITE_PATH", reg_path.as_str()),
        ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "1"),
    ]);
    let (_db, gw) = spawn_vk("http://127.0.0.1:9", &extra).await;

    let body = r#"{"model":"m-probe","messages":[]}"#;
    // 第 1 轮：a 失败打开熔断，故障转移到 b 成功；没有探测。
    let (status, resp, request_id) = post_messages(&gw, body).await;
    assert_eq!(status, 200, "故障转移到 b：{resp}");
    let first = wait_fact(&gw, &request_id).await;
    assert_eq!(first.get("upstream_attempts"), Some(&json!(2)));
    assert_eq!(first.get("circuit_probe"), Some(&Value::Null));

    // 第 2 轮：a 冷却后接受半开探测并失败（reopened），故障转移到 b 成功；
    // 同一请求的探测结果按 reopened 优先归并。
    let (status, resp, request_id) = post_messages(&gw, body).await;
    assert_eq!(status, 200, "a 探测失败后仍由 b 服务：{resp}");
    let second = wait_fact(&gw, &request_id).await;
    assert_eq!(
        second.get("upstream_attempts"),
        Some(&json!(2)),
        "探测失败尝试 + b 成功尝试共 2 次：{second}"
    );
    assert_eq!(
        second.get("circuit_probe"),
        Some(&json!("reopened")),
        "同一请求含 reopened 与其它结果时应保留 reopened：{second}"
    );
    assert_eq!(accepts_a.load(Ordering::SeqCst), 2);
}

// ─── AC-3：不泄露敏感内容、统计口径不变 ──────────────────────────────────────

#[tokio::test]
async fn ac3_new_fields_do_not_leak_secrets_or_bodies() {
    const UPSTREAM_KEY: &str = "SENTINEL-UPSTREAM-KEY-279";
    const REQUEST_BODY_SENTINEL: &str = r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"SENTINEL-REQUEST-BODY-279"}]}"#;
    const VKEY: &str = "SENTINEL-VIRTUAL-KEY-279-0123456789";

    let (addr, _accepts) = spawn_fake(vec![
        Behavior::CloseAfterRead,
        Behavior::CloseAfterRead,
        Behavior::RespondOk,
    ])
    .await;
    let db = build_key_db(VKEY, &[], None).await;
    let db_path = db.path.to_string_lossy().into_owned();
    let extra = [
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", db_path.as_str()),
        ("DEEPSEEK_API_KEY", UPSTREAM_KEY),
        ("GATEWAY_UPSTREAM_MAX_RETRIES", "1"),
        ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
        ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
        ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
        ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "0"),
        ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "1"),
        ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "1"),
    ];
    let mut env = extra.to_vec();
    env.extend_from_slice(LOOPBACK);
    let gw = spawn_gateway(&format!("http://{addr}"), &env).await;

    // 第 1 个请求：首次与重试都失败（2 次尝试），打开熔断。
    let (status, _, request_id1) =
        post_path(&gw, "/v1/messages", VKEY, REQUEST_BODY_SENTINEL).await;
    assert_eq!(status, 502);
    let fact1 = wait_fact(&gw, &request_id1).await;
    assert_eq!(fact1.get("upstream_attempts"), Some(&json!(2)));
    assert_eq!(fact1.get("circuit_probe"), Some(&Value::Null));

    // 第 2 个请求：半开探测成功并恢复线路。
    let (status, body, request_id2) =
        post_path(&gw, "/v1/messages", VKEY, REQUEST_BODY_SENTINEL).await;
    assert_eq!(status, 200, "探测成功：{body}");
    let fact2 = wait_fact(&gw, &request_id2).await;
    assert_eq!(fact2.get("upstream_attempts"), Some(&json!(1)));
    assert_eq!(fact2.get("circuit_probe"), Some(&json!("recovered")));

    let expected_keys: Vec<&str> = vec![
        "ts",
        "request_id",
        "tenant_id",
        "virtual_key_id",
        "subject_kind",
        "subject_id",
        "org_id",
        "org_kind",
        "user_id",
        "team_id",
        "agent_id",
        "project_id",
        "project_source",
        "application_id",
        "application_source",
        "tool_id",
        "tool_source",
        "provider",
        "endpoint_id",
        "model",
        "tokens_in",
        "tokens_out",
        "cached_tokens",
        "usage_state",
        "latency_ms",
        "ttft_ms",
        "status_code",
        "upstream_attempts",
        "circuit_probe",
        // #280 末尾追加：密钥归属类别与密钥项目（C-1、C-2、C-4）。
        "key_type",
        "key_project_id",
    ];
    for fact in [&fact1, &fact2] {
        let mut keys: Vec<&str> = fact
            .as_object()
            .expect("事件是对象")
            .keys()
            .map(String::as_str)
            .collect();
        keys.sort_unstable();
        let mut expected = expected_keys.clone();
        expected.sort_unstable();
        assert_eq!(
            keys, expected,
            "事件字段集合应与固定契约一致（含 #279 与 #280 追加字段）：{fact}"
        );
        assert!(
            fact["upstream_attempts"].is_u64(),
            "尝试次数必须是整数：{fact}"
        );
        let probe = &fact["circuit_probe"];
        assert!(
            probe.is_null()
                || matches!(
                    probe.as_str(),
                    Some("recovered" | "unrecovered" | "reopened")
                ),
            "探测结果只能是固定枚举或 null：{fact}"
        );
    }

    // 结构化事件输出（usage_fact 日志行）不得出现任何哨兵。
    let log = read_log(&gw).await;
    let event_lines: Vec<&str> = log
        .lines()
        .filter(|l| l.contains("\"usage_fact\""))
        .collect();
    assert_eq!(event_lines.len(), 2, "恰好两条用量事件");
    for line in event_lines {
        for sentinel in [
            UPSTREAM_KEY,
            REQUEST_BODY_SENTINEL,
            "SENTINEL-REQUEST-BODY-279",
            VKEY,
        ] {
            assert!(
                !line.contains(sentinel),
                "用量事件不得包含哨兵 {sentinel}：{line}"
            );
        }
    }
}

#[tokio::test]
async fn ac1_sqlite_sink_persists_new_columns_and_keeps_daily_summary() {
    let (addr, _accepts) = spawn_fake(vec![Behavior::RespondOk]).await;
    let usage_path = temp_db_path("sink");
    let usage_text = usage_path.to_string_lossy().into_owned();
    let extra = [
        ("GATEWAY_USAGE_SINK", "sqlite"),
        ("GATEWAY_USAGE_SQLITE_PATH", usage_text.as_str()),
        ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
    ];
    let (_db, gw) = spawn_vk(&format!("http://{addr}"), &extra).await;

    let (status, body, request_id) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 200, "正常请求：{body}");

    let deadline = Instant::now() + Duration::from_secs(3);
    let row = loop {
        let pool = open_sqlite(&usage_path).await;
        let row = sqlx::query(
            "SELECT upstream_attempts, circuit_probe, status_code, model, tokens_in, tokens_out \
             FROM usage_events WHERE request_id = ?1",
        )
        .bind(&request_id)
        .fetch_optional(&pool)
        .await
        .expect("读 usage_events");
        pool.close().await;
        if let Some(row) = row {
            break row;
        }
        assert!(
            Instant::now() < deadline,
            "等待用量事件写入 SQLite 超时（request_id={request_id}）"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    assert_eq!(
        row.get::<Option<i64>, _>("upstream_attempts"),
        Some(1),
        "正常请求实际向上游发送 1 次"
    );
    assert_eq!(
        row.get::<Option<String>, _>("circuit_probe"),
        None,
        "正常请求探测结果为 null"
    );
    assert_eq!(row.get::<i64, _>("status_code"), 200);
    assert_eq!(row.get::<String, _>("model"), "deepseek-chat");
    assert_eq!(row.get::<Option<i64>, _>("tokens_in"), Some(3));
    assert_eq!(row.get::<Option<i64>, _>("tokens_out"), Some(4));

    let cols = table_columns(&usage_path, "usage_events").await;
    let names = column_names(&cols);
    assert!(names.contains(&"upstream_attempts"));
    assert!(names.contains(&"circuit_probe"));
    let upstream = cols
        .iter()
        .find(|(name, _, _)| name == "upstream_attempts")
        .expect("upstream_attempts 列");
    assert_eq!(upstream.1, "INTEGER", "upstream_attempts 应为可空 INTEGER");
    assert!(upstream.2, "upstream_attempts 必须允许 NULL");
    let probe = cols
        .iter()
        .find(|(name, _, _)| name == "circuit_probe")
        .expect("circuit_probe 列");
    assert_eq!(probe.1, "TEXT", "circuit_probe 应为可空 TEXT");
    assert!(probe.2, "circuit_probe 必须允许 NULL");

    // 既有日汇总结构不新增列、口径不变。
    let daily_cols = table_columns(&usage_path, "usage_daily").await;
    let daily_names = column_names(&daily_cols);
    assert!(!daily_names.contains(&"upstream_attempts"));
    assert!(!daily_names.contains(&"circuit_probe"));
    let pool = open_sqlite(&usage_path).await;
    let daily = sqlx::query(
        "SELECT calls, failed, rejected, tokens_in, tokens_out FROM usage_daily WHERE model = 'deepseek-chat'",
    )
    .fetch_one(&pool)
    .await
    .expect("读日汇总");
    assert_eq!(daily.get::<i64, _>("calls"), 1);
    assert_eq!(daily.get::<i64, _>("failed"), 0);
    assert_eq!(daily.get::<i64, _>("rejected"), 0);
    assert_eq!(daily.get::<i64, _>("tokens_in"), 3);
    assert_eq!(daily.get::<i64, _>("tokens_out"), 4);
    pool.close().await;
}

// ─── 存储：v9 迁移与未迁移写入容错 ───────────────────────────────────────────

const LEGACY_USAGE_DDL: &str = "
CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
INSERT INTO schema_migrations VALUES
  (1, 'usage events table', '2026-12-01T00:00:00Z'),
  (2, 'usage daily summary', '2026-12-01T00:00:00Z'),
  (3, 'usage meta', '2026-12-01T00:00:00Z'),
  (4, 'rejected requests and quota usage', '2026-12-01T00:00:00Z'),
  (5, 'team, user, agent and customer dimensions', '2026-12-01T00:00:00Z'),
  (6, 'remove customer dimension', '2026-12-01T00:00:00Z'),
  (7, 'rejected requests organization attribution', '2026-12-01T00:00:00Z');
CREATE TABLE usage_events (
  request_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tenant_id TEXT NOT NULL,
  virtual_key_id TEXT, subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT,
  project_id TEXT, project_source TEXT, application_id TEXT, application_source TEXT,
  tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT, endpoint_id TEXT,
  status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
  usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER,
  user_id TEXT, team_id TEXT, agent_id TEXT
);
CREATE TABLE usage_daily (
  day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL, project_id TEXT NOT NULL,
  application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL,
  endpoint_id TEXT NOT NULL, status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
  rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cached_tokens INTEGER NOT NULL,
  not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
  user_id TEXT NOT NULL DEFAULT '', team_id TEXT NOT NULL DEFAULT '', agent_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, model, provider, endpoint_id, status_code)
);
CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
CREATE TABLE rejected_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, request_id TEXT NOT NULL,
  path TEXT NOT NULL, status_code INTEGER NOT NULL, reason TEXT NOT NULL,
  key_prefix TEXT, source_ip TEXT, client_id TEXT, detail TEXT, organization_id TEXT
);
CREATE TABLE quota_usage (
  day TEXT NOT NULL, org_id TEXT NOT NULL, project_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL,
  requests INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
  PRIMARY KEY (day, org_id, project_id, virtual_key_id)
);
INSERT INTO usage_events (request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind, provider, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state, latency_ms, ttft_ms, user_id, team_id, agent_id)
VALUES ('legacy-279', '2026-12-30T00:00:00Z', 't1', 'k1', 'person', 'u1', 'o1', 'internal', 'api.example', 'deepseek-chat', 'e1', 200, 1, 2, 0, 'captured', 50, 10, 'u1', NULL, NULL);
";

async fn build_legacy_usage_db(path: &std::path::Path) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("建旧用量库");
    for stmt in LEGACY_USAGE_DDL.split(';') {
        let stmt = stmt.trim();
        if stmt.is_empty() {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(stmt))
            .execute(&pool)
            .await
            .unwrap_or_else(|error| panic!("执行旧库 DDL 失败：{error}\n{stmt}"));
    }
    pool.close().await;
}

#[tokio::test]
async fn ac1_usage_v9_migration_adds_columns_without_backfill() {
    let path = temp_db_path("migrate-v9");
    build_legacy_usage_db(&path).await;
    let backups = path.parent().unwrap().join("backups");
    std::fs::create_dir_all(&backups).expect("建备份目录");

    let out = tokio::process::Command::new(gateway_bin())
        .arg("admin")
        .arg("migrate")
        .arg("--usage")
        .arg(&path)
        .arg("--backup-dir")
        .arg(&backups)
        .output()
        .await
        .expect("运行 admin migrate --usage");
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();
    assert_eq!(
        out.status.code(),
        Some(0),
        "usage 迁移应成功：stdout={stdout} stderr={stderr}"
    );
    let report: Value = serde_json::from_str(&stdout).expect("迁移报告是 JSON");
    let store = report["stores"]
        .as_array()
        .and_then(|stores| stores.iter().find(|s| s["store"] == json!("usage")))
        .unwrap_or_else(|| panic!("报告缺少 usage：{report}"));
    assert_eq!(store["after_version"], json!(10), "{store}");

    let cols = table_columns(&path, "usage_events").await;
    let names: Vec<&str> = column_names(&cols);
    assert!(
        names.contains(&"upstream_attempts"),
        "缺 upstream_attempts：{names:?}"
    );
    assert!(
        names.contains(&"circuit_probe"),
        "缺 circuit_probe：{names:?}"
    );
    assert!(names.contains(&"key_type"), "缺 key_type：{names:?}");
    assert!(
        names.contains(&"key_project_id"),
        "缺 key_project_id：{names:?}"
    );
    assert_eq!(
        &names[names.len() - 4..],
        &[
            "upstream_attempts",
            "circuit_probe",
            "key_type",
            "key_project_id"
        ],
        "v9/v10 新列依次追加在末尾：{names:?}"
    );
    for (name, kind, nullable) in &cols {
        if name == "upstream_attempts" {
            assert_eq!(kind, "INTEGER");
            assert!(*nullable, "必须可空");
        }
        if name == "circuit_probe" {
            assert_eq!(kind, "TEXT");
            assert!(*nullable, "必须可空");
        }
    }

    let pool = open_sqlite(&path).await;
    let row = sqlx::query(
        "SELECT upstream_attempts, circuit_probe, status_code, tokens_in FROM usage_events WHERE request_id = 'legacy-279'",
    )
    .fetch_one(&pool)
    .await
    .expect("读历史行");
    assert_eq!(
        row.get::<Option<i64>, _>("upstream_attempts"),
        None,
        "历史行不得回填 0，保持 NULL"
    );
    assert_eq!(
        row.get::<Option<String>, _>("circuit_probe"),
        None,
        "历史行不得补探测类别"
    );
    assert_eq!(row.get::<i64, _>("status_code"), 200);
    assert_eq!(row.get::<Option<i64>, _>("tokens_in"), Some(1));
    pool.close().await;
}

#[tokio::test]
async fn ac1_unmigrated_usage_db_write_is_counted_not_blocking() {
    let (addr, _accepts) = spawn_fake(vec![Behavior::RespondOk]).await;
    let usage_path = temp_db_path("unmigrated");
    build_legacy_usage_db(&usage_path).await;
    // 模拟未迁移老库：旧表缺新列，也没有迁移记录。
    let usage_text = usage_path.to_string_lossy().into_owned();
    let admin = common::random_token();
    let extra = [
        ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ("GATEWAY_USAGE_SINK", "sqlite"),
        ("GATEWAY_USAGE_SQLITE_PATH", usage_text.as_str()),
        ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
    ];
    let (_db, gw) = spawn_vk(&format!("http://{addr}"), &extra).await;

    let (status, body, _) = post_messages(&gw, REQUEST_BODY).await;
    assert_eq!(status, 200, "用量写库失败不得阻塞转发：{body}");

    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        let resp = chat_client()
            .get(format!("{}/admin/usage-health", gw.base))
            .header("authorization", format!("Bearer {admin}"))
            .send()
            .await
            .expect("读 usage-health");
        let health: Value = resp.json().await.expect("usage-health JSON");
        let write = &health["write"];
        if write["failed"].as_u64().unwrap_or(0) >= 1 {
            assert!(
                write["count"].as_u64().unwrap_or(0) >= 1,
                "失败也要计入写库次数：{health}"
            );
            break;
        }
        assert!(
            Instant::now() < deadline,
            "未迁移库写入失败应计入 usage-health write.failed：{health}"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    }

    // 老库保持原状，没有新列也没有被写入的新事件。
    let cols = table_columns(&usage_path, "usage_events").await;
    let names = column_names(&cols);
    assert!(!names.contains(&"upstream_attempts"));
    assert!(!names.contains(&"circuit_probe"));
    let pool = open_sqlite(&usage_path).await;
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
        .fetch_one(&pool)
        .await
        .expect("数事件");
    assert_eq!(count, 1, "只有历史行，新事件写库失败未落库");
    pool.close().await;
}
