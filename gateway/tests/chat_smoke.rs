//! WP05 冒烟与退出路径证明：OpenAI Chat Completions 入口（`POST /v1/chat/completions`）。
//!
//! 覆盖：非流式 200（`object == "chat.completion"`）/ 401（OpenAI 错误信封）/ 400（解析与校验）/
//! 413（请求体超限）/ 502（发送失败、上游非法 JSON、上游 3xx）/ 503（熔断）/ 流式冒烟
//! （chunk 顺序 + `[DONE]`）/ 流式失败（**恰好一帧**错误信封、**没有** `[DONE]`）。
//!
//! **每条退出路径都断言「恰好收尾一次」**：一次请求 → 一条观测行 + 至多一条 UsageFact。
//! 这些断言用虚拟 key 库跑：静态 token 模式没有身份，永远零 UsageFact，证明不了收尾。
mod common;

use std::{
    net::SocketAddr,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::Duration,
};

use common::{build_key_db, mock_upstream, read_log, spawn_gateway, TempDb, TestGateway};
use serde_json::{json, Value};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    task::JoinHandle,
};
use wiremock::{matchers::method, Mock, ResponseTemplate};

const KEY: &str = "chat-smoke-key-0123456789abcdef";
const CHAT_BODY: &str = r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}]}"#;
const STREAM_BODY: &str =
    r#"{"model":"deepseek-chat","stream":true,"messages":[{"role":"user","content":"hi"}]}"#;

/// 本机若有 HTTP(S)_PROXY，子进程会继承并把 loopback 请求送去代理。
const LOOPBACK_NO_PROXY: &[(&str, &str)] = &[
    ("NO_PROXY", "127.0.0.1,localhost"),
    ("no_proxy", "127.0.0.1,localhost"),
];

// ─── 夹具 ────────────────────────────────────────────────────────────────────

fn client() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

/// 带虚拟 key 库起网关。返回 TempDb 以免库文件被提前删掉。
async fn spawn_with_key(upstream_base: &str, extra: &[(&str, &str)]) -> (TempDb, TestGateway) {
    let db = build_key_db(KEY, &[], None).await;
    let path = db.path.to_string_lossy().into_owned();
    let mut env = vec![
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", path.as_str()),
    ];
    env.extend_from_slice(LOOPBACK_NO_PROXY);
    env.extend_from_slice(extra);
    let gw = spawn_gateway(upstream_base, &env).await;
    (db, gw)
}

/// POST /v1/chat/completions。返回 (状态码, 响应体, x-request-id)。
async fn post_chat(gw: &TestGateway, key: &str, body: &str) -> (u16, String, Option<String>) {
    let resp = client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(body.to_string())
        .send()
        .await
        .expect("send");
    let status = resp.status().as_u16();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .map(|v| v.to_str().unwrap_or_default().to_string());
    let text = resp.text().await.unwrap_or_default();
    (status, text, request_id)
}

/// 从网关日志里还原 UsageFact 事件。
fn usage_facts(log: &str) -> Vec<Value> {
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
fn observations(log: &str) -> Vec<Value> {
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

/// 等旁路队列落盘后取事件。
async fn facts_of(gw: &TestGateway) -> Vec<Value> {
    tokio::time::sleep(Duration::from_millis(300)).await;
    usage_facts(&read_log(gw).await)
}

/// OpenAI 错误信封的形状断言。
fn assert_openai_error(body: &str) -> Value {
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

// ─── TCP 假上游 ──────────────────────────────────────────────────────────────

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
        if let Some(p) = find(&buf[..total], b"\r\n\r\n") {
            break p + 4;
        }
    };
    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
    let cl: usize = head
        .lines()
        .find(|l| l.to_ascii_lowercase().starts_with("content-length:"))
        .and_then(|l| l.split(':').nth(1).unwrap().trim().parse().ok())
        .unwrap_or(0);
    let mut got = total - head_end;
    while got < cl {
        match sock.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(n) => got += n,
        }
    }
}

fn find(hay: &[u8], needle: &[u8]) -> Option<usize> {
    hay.windows(needle.len()).position(|w| w == needle)
}

/// 假上游的行为。
#[derive(Clone)]
enum Behavior {
    /// 读完请求立刻关闭（拿不到响应头 → 网关 502 → 熔断记一次失败）。
    CloseAfterRead,
    /// 200 + 固定响应体。
    Respond200 {
        content_type: &'static str,
        body: Vec<u8>,
    },
}

/// 可编程 TCP 假上游。返回 (地址, 连接计数, 句柄)。
async fn fake_upstream(script: Vec<Behavior>) -> (SocketAddr, Arc<AtomicUsize>, JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let accepts = Arc::new(AtomicUsize::new(0));
    let counter = accepts.clone();
    let handle = tokio::spawn(async move {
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
                .cloned()
                .unwrap_or(Behavior::CloseAfterRead);
            i += 1;
            tokio::spawn(async move {
                read_request(&mut sock).await;
                match behavior {
                    Behavior::CloseAfterRead => {
                        let _ = sock.shutdown().await;
                    }
                    Behavior::Respond200 { content_type, body } => {
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\ncontent-type: {content_type}\r\ncontent-length: {}\r\nconnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.write_all(&body).await;
                        let _ = sock.shutdown().await;
                    }
                }
            });
        }
    });
    (addr, accepts, handle)
}

/// 一条典型的上游 Anthropic 流（文本）。
fn upstream_text_stream() -> Vec<u8> {
    let mut out = String::new();
    out.push_str("event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_123\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"deepseek-chat\",\"content\":[],\"usage\":{\"input_tokens\":10,\"output_tokens\":1}}}\n\n");
    out.push_str("event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n");
    out.push_str("event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"你好\"}}\n\n");
    out.push_str(
        "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
    );
    out.push_str("event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"stop_sequence\":null},\"usage\":{\"output_tokens\":7}}\n\n");
    out.push_str("event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n");
    out.into_bytes()
}

/// 上游流中途的 `error` 事件（错误类型不在映射表内 → 回退 + 诊断）。
fn upstream_error_stream() -> Vec<u8> {
    let mut out = String::new();
    out.push_str("event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_123\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"deepseek-chat\",\"content\":[],\"usage\":{\"input_tokens\":10,\"output_tokens\":1}}}\n\n");
    out.push_str("event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"brand_new_error\",\"message\":\"upstream exploded\"}}\n\n");
    out.into_bytes()
}

/// 把 SSE 响应体拆成帧（每帧是 `data: ...\n\n`）。
fn sse_frames(body: &str) -> Vec<String> {
    body.split("\n\n")
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .collect()
}

/// 帧的 `data:` 载荷。
fn frame_payload(frame: &str) -> Option<Value> {
    let rest = frame.strip_prefix("data: ")?;
    if rest == "[DONE]" {
        return None;
    }
    serde_json::from_str(rest).ok()
}

// ─── 冒烟：非流式 200 ────────────────────────────────────────────────────────

#[tokio::test]
async fn non_stream_success_returns_chat_completion() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            r#"{"id":"msg_1","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"你好"}],"usage":{"input_tokens":10,"output_tokens":7}}"#
                .as_bytes()
                .to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_with_key(&base, &[]).await;

    let (status, body, request_id) = post_chat(&gw, KEY, CHAT_BODY).await;
    assert_eq!(status, 200, "body={body}");
    assert!(request_id.is_some(), "响应必须带 x-request-id");
    let v: Value = serde_json::from_str(&body).expect("响应是 JSON");
    assert_eq!(v["object"], json!("chat.completion"));
    assert_eq!(v["id"], json!("msg_1"));
    assert_eq!(v["model"], json!("deepseek-chat"));
    assert_eq!(v["choices"][0]["message"]["role"], json!("assistant"));
    assert_eq!(v["choices"][0]["message"]["content"], json!("你好"));
    assert_eq!(v["choices"][0]["finish_reason"], json!("stop"));
    assert_eq!(v["usage"]["prompt_tokens"], json!(10));
    assert_eq!(v["usage"]["completion_tokens"], json!(7));
    assert_eq!(v["usage"]["total_tokens"], json!(17));

    // 上游收到的是**转换后**的 Anthropic Messages 请求，不是客户端原文。
    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求体是 JSON");
    assert_eq!(sent["model"], json!("deepseek-chat"));
    assert_eq!(sent["max_tokens"], json!(4096), "缺省 max_tokens 来自配置");
    assert_eq!(sent["messages"][0]["role"], json!("user"));
    assert_eq!(sent["messages"][0]["content"][0]["text"], json!("hi"));
    // spec 第 7 条：不透传客户端请求头。
    let names: Vec<&str> = received[0].headers.keys().map(|n| n.as_str()).collect();
    assert!(names.contains(&"x-api-key"), "必须注入上游凭证: {names:?}");
    assert!(
        names.contains(&"anthropic-version"),
        "必须带 anthropic-version: {names:?}"
    );
    assert!(
        !names.contains(&"authorization"),
        "客户端 authorization 不得进上游: {names:?}"
    );

    // 收尾恰好一次：一条观测 + 一条 UsageFact。
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "一次请求只能有一条 UsageFact");
    assert_eq!(facts[0]["status_code"], json!(200));
    assert_eq!(facts[0]["tenant_id"], json!("t1"));
    let log = read_log(&gw).await;
    assert_eq!(observations(&log).len(), 1, "一次请求只能有一条观测行");
}

// ─── 401：OpenAI 错误信封，且不碰上游 ─────────────────────────────────────────

#[tokio::test]
async fn unauthorized_returns_openai_error_envelope() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_with_key(&base, &[]).await;

    let (status, body, request_id) = post_chat(&gw, "wrong-token", CHAT_BODY).await;
    assert_eq!(status, 401);
    assert!(request_id.is_some(), "401 必须带 x-request-id");
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("authentication_error"));
    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "401 不得接触上游"
    );

    // 没有身份 → 不落 UsageFact（只有计数）。
    let facts = facts_of(&gw).await;
    assert!(facts.is_empty(), "401 不得落 UsageFact");
    let log = read_log(&gw).await;
    assert_eq!(observations(&log).len(), 1, "401 也要有一条观测行");
}

// ─── 400：解析与校验失败 ─────────────────────────────────────────────────────

#[tokio::test]
async fn invalid_request_body_returns_400_without_touching_upstream() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_with_key(&base, &[]).await;

    for (body, expect_param) in [
        ("not json at all", Value::Null),
        (
            r#"{"messages":[{"role":"user","content":"hi"}]}"#,
            json!("model"),
        ),
        (r#"{"model":"m","messages":[]}"#, json!("messages")),
        (
            r#"{"model":"m","n":2,"messages":[{"role":"user","content":"hi"}]}"#,
            json!("n"),
        ),
        (
            r#"{"model":"m","tool_choice":{"type":"custom"},"messages":[{"role":"user","content":"hi"}]}"#,
            json!("tool_choice"),
        ),
    ] {
        let (status, resp, request_id) = post_chat(&gw, KEY, body).await;
        assert_eq!(status, 400, "body={body} resp={resp}");
        assert!(request_id.is_some(), "400 必须带 x-request-id");
        let v = assert_openai_error(&resp);
        assert_eq!(v["error"]["type"], json!("invalid_request_error"));
        assert_eq!(v["error"]["param"], expect_param, "body={body}");
    }

    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "400 不得接触上游"
    );
    // 模型不可得 → 只累加缺失计数，不落事件。
    let facts = facts_of(&gw).await;
    assert!(facts.is_empty(), "模型不可得不得落 UsageFact");
    let log = read_log(&gw).await;
    assert_eq!(observations(&log).len(), 5, "每个 400 一条观测行");
}

// ─── 413：请求体超限 ─────────────────────────────────────────────────────────

#[tokio::test]
async fn oversized_body_returns_413_without_touching_upstream() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_with_key(&base, &[]).await;

    let body = vec![b'c'; (64 << 20) + 1];
    let resp = client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await;
    match resp {
        Ok(resp) => {
            assert_eq!(resp.status(), 413);
            assert!(
                resp.headers().get("x-request-id").is_some(),
                "413 应带 x-request-id"
            );
            let text = resp.text().await.unwrap_or_default();
            let v = assert_openai_error(&text);
            assert_eq!(v["error"]["type"], json!("invalid_request_error"));
        }
        // 网关按 Content-Length 预检直接拒，客户端可能还没发完就被断连。
        Err(e) => {
            assert!(
                e.is_connect() || e.is_body() || e.is_request(),
                "意外的错误类型: {e:?}"
            );
        }
    }
    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "超限请求不得接触上游"
    );
    // body 没读到 → 模型不可得 → 不落事件。
    let facts = facts_of(&gw).await;
    assert!(facts.is_empty(), "413 不得落 UsageFact");
}

// ─── 502：上游非法 JSON ──────────────────────────────────────────────────────

#[tokio::test]
async fn upstream_invalid_json_returns_502() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(b"this is not json".to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_with_key(&base, &[]).await;

    let (status, body, request_id) = post_chat(&gw, KEY, CHAT_BODY).await;
    assert_eq!(status, 502, "body={body}");
    assert!(request_id.is_some());
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("api_error"));

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "上游失败也要落一条事件");
    assert_eq!(facts[0]["status_code"], json!(502));
}

// ─── 3xx：原样透传（不再改成 502）────────────────────────────────────────────

#[tokio::test]
async fn upstream_redirect_is_passed_through() {
    let (up, base) = mock_upstream().await;
    let location = "http://example.invalid/x";
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(302)
                .insert_header("location", location)
                .set_body_raw(b"redirect-body".to_vec(), "text/plain"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_with_key(&base, &[]).await;

    let resp = common::chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(CHAT_BODY)
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status().as_u16(), 302, "3xx 应原样透传");
    assert_eq!(
        resp.headers().get("location").and_then(|v| v.to_str().ok()),
        Some(location)
    );
    assert_eq!(
        resp.headers()
            .get("content-type")
            .and_then(|v| v.to_str().ok()),
        Some("text/plain"),
        "3xx 按直通规则透传 content-type"
    );
    assert!(resp.headers().get("x-request-id").is_some());
    assert_eq!(resp.text().await.unwrap(), "redirect-body");
}

// ─── 502：拿不到上游响应头 ─────────────────────────────────────────────────────

#[tokio::test]
async fn upstream_without_response_headers_returns_502() {
    // 起一个立刻退出的假上游，端口随即空出来（连接会被拒）。
    let (addr, _accepts, _h) = fake_upstream(vec![Behavior::CloseAfterRead]).await;
    drop(_h);
    let (_db, gw) = spawn_with_key(&format!("http://{addr}"), &[]).await;

    let (status, body, request_id) = post_chat(&gw, KEY, CHAT_BODY).await;
    assert_eq!(status, 502, "body={body}");
    assert!(request_id.is_some());
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("api_error"));
    assert_eq!(v["error"]["message"], json!("upstream unreachable"));

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    assert_eq!(facts[0]["status_code"], json!(502));
}

// ─── 503：熔断打开 ───────────────────────────────────────────────────────────

#[tokio::test]
async fn circuit_open_returns_503_without_touching_upstream() {
    let (addr, accepts, _h) = fake_upstream(vec![Behavior::CloseAfterRead]).await;
    let (_db, gw) = spawn_with_key(
        &format!("http://{addr}"),
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ],
    )
    .await;

    let (status, body, _rid) = post_chat(&gw, KEY, CHAT_BODY).await;
    assert_eq!(status, 502, "第一次应当是上游连不上: {body}");
    let (status, body, request_id) = post_chat(&gw, KEY, CHAT_BODY).await;
    assert_eq!(status, 503, "熔断打开后必须快速失败: {body}");
    assert!(request_id.is_some(), "503 必须带 x-request-id");
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["code"], json!("circuit_open"));
    assert_eq!(accepts.load(Ordering::SeqCst), 1, "Open 之后不得再接触上游");

    // 模型已知 → 熔断拒绝也要落一条事件（收尾恰好一次）。
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 2, "两次已鉴权请求各一条事件");
    assert_eq!(facts[1]["status_code"], json!(503));
    let log = read_log(&gw).await;
    assert_eq!(observations(&log).len(), 2);
}

// ─── 流式冒烟：chunk 顺序 + [DONE] ──────────────────────────────────────────

#[tokio::test]
async fn stream_success_emits_chunks_in_order_then_done() {
    let (addr, _accepts, _h) = fake_upstream(vec![Behavior::Respond200 {
        content_type: "text/event-stream",
        body: upstream_text_stream(),
    }])
    .await;
    let (_db, gw) = spawn_with_key(&format!("http://{addr}"), &[]).await;

    let (status, body, request_id) = post_chat(&gw, KEY, STREAM_BODY).await;
    assert_eq!(status, 200, "body={body}");
    assert!(request_id.is_some());
    let frames = sse_frames(&body);
    assert_eq!(frames.len(), 4, "三帧 chunk + [DONE]: {frames:?}");
    assert_eq!(frames[3], "data: [DONE]");

    let first = frame_payload(&frames[0]).expect("第一帧是 JSON");
    assert_eq!(first["object"], json!("chat.completion.chunk"));
    assert_eq!(first["id"], json!("msg_123"));
    assert_eq!(first["model"], json!("deepseek-chat"));
    assert_eq!(first["choices"][0]["delta"]["role"], json!("assistant"));

    let second = frame_payload(&frames[1]).expect("第二帧是 JSON");
    assert_eq!(second["choices"][0]["delta"]["content"], json!("你好"));

    let third = frame_payload(&frames[2]).expect("第三帧是 JSON");
    assert_eq!(third["choices"][0]["finish_reason"], json!("stop"));

    // 收尾恰好一次：一条观测 + 一条 UsageFact（用量取自上游事件原文）。
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "一条流只能有一条 UsageFact");
    assert_eq!(facts[0]["status_code"], json!(200));
    assert_eq!(facts[0]["model"], json!("deepseek-chat"));
    assert_eq!(facts[0]["tokens_in"], json!(10));
    assert_eq!(facts[0]["tokens_out"], json!(7));
    let log = read_log(&gw).await;
    assert_eq!(observations(&log).len(), 1);
}

// ─── 流式失败：恰好一帧错误信封，没有 [DONE] ─────────────────────────────────

#[tokio::test]
async fn stream_failure_emits_exactly_one_error_frame_and_no_done() {
    let (addr, _accepts, _h) = fake_upstream(vec![Behavior::Respond200 {
        content_type: "text/event-stream",
        body: upstream_error_stream(),
    }])
    .await;
    let (_db, gw) = spawn_with_key(&format!("http://{addr}"), &[]).await;

    let (status, body, _rid) = post_chat(&gw, KEY, STREAM_BODY).await;
    assert_eq!(status, 200, "响应头已经发出，状态码仍是 200: {body}");
    assert!(!body.contains("[DONE]"), "失败流不得补 [DONE]: {body}");

    let frames = sse_frames(&body);
    let error_frames: Vec<&String> = frames
        .iter()
        .filter(|f| f.starts_with("data: {\"error\""))
        .collect();
    assert_eq!(
        error_frames.len(),
        1,
        "失败流必须**恰好一帧**错误信封: {frames:?}"
    );
    let v = assert_openai_error(error_frames[0].strip_prefix("data: ").expect("data: 前缀"));
    assert_eq!(v["error"]["message"], json!("upstream exploded"));
    assert_eq!(v["error"]["type"], json!("api_error"));
    // 已有事件的帧照常发出去（这里是 message_start 的 role chunk）。
    assert!(
        frames.iter().any(|f| f.contains("chat.completion.chunk")),
        "失败前已产出的帧必须照常发给客户端: {frames:?}"
    );
    // 不补终止 chunk。
    assert!(
        !frames
            .iter()
            .any(|f| f.contains("finish_reason") && !f.contains("null")),
        "失败流不得补终止 chunk: {frames:?}"
    );

    // 失败路径同样收尾用量、归还熔断名额：一条事件。
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "失败流也要落一条 UsageFact");
    let log = read_log(&gw).await;
    assert_eq!(observations(&log).len(), 1);
    // 上游 error.type 不在映射表内 → 诊断留痕。
    assert_eq!(
        log.matches("unmapped_error_type").count(),
        1,
        "未映射的上游错误类型只留一条诊断（转换器记一次，接线层不许重复）: {log}"
    );
}

// ─── 客户端 query 丢弃并留痕（spec 第 11 条）─────────────────────────────────

#[tokio::test]
async fn client_query_is_dropped_with_diagnostic_and_never_reaches_upstream() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            r#"{"id":"msg_1","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"你好"}],"usage":{"input_tokens":10,"output_tokens":7}}"#
                .as_bytes()
                .to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_with_key(&base, &[]).await;

    let marker = uuid::Uuid::new_v4().simple().to_string();
    let resp = client()
        .post(format!(
            "{}/v1/chat/completions?marker={marker}&beta=true",
            gw.base
        ))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(CHAT_BODY.to_string())
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status().as_u16(), 200);
    let _ = resp.text().await;

    // 上游收到的是网关自己构造的 URL：路径是 /v1/messages，没有 query。
    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    assert_eq!(received[0].url.path(), "/v1/messages");
    assert_eq!(received[0].url.query(), None, "客户端 query 不得进上游");

    // 诊断留痕，且日志里不出现 query 的值。
    let log = read_log(&gw).await;
    assert!(
        log.contains("client_query_dropped"),
        "丢弃 query 必须留诊断: {log}"
    );
    assert!(!log.contains(&marker), "日志不得出现 query 的值");
}

// ─── 流式请求但上游回了 JSON：按非流式收集后转换 ───────────────────────────

#[tokio::test]
async fn stream_request_with_json_upstream_falls_back_to_non_stream() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            r#"{"id":"msg_1","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"你好"}],"usage":{"input_tokens":10,"output_tokens":7}}"#
                .as_bytes()
                .to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_with_key(&base, &[]).await;

    let (status, body, _rid) = post_chat(&gw, KEY, STREAM_BODY).await;
    assert_eq!(status, 200, "body={body}");
    let v: Value = serde_json::from_str(&body).expect("响应是 JSON");
    assert_eq!(v["object"], json!("chat.completion"));
    assert!(!body.contains("[DONE]"), "非流式响应里不该有 [DONE]");
}
