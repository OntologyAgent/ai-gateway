//! T017：FR-001 / SC-004「上游收到的请求体与客户端原始请求体字节级一致，协议头 100% 保留」。
//!
//! 30 个样例（spec 要求），每个样例用独立网关 + 独立 mock，避免 received_requests 顺序问题。
//! 断言的是 **wiremock 录下来的原始字节**，不是 JSON 等价。
mod common;

use common::{mock_upstream, spawn_gateway};
use wiremock::{matchers::method, Mock, Request, ResponseTemplate};

fn probe() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

/// 30 个形态各异的请求体（SC-004）。覆盖：空、Unicode、重复键、非字母序键、大数字、
/// pretty JSON、非 JSON、二进制、全字节范围。
fn sample_bodies() -> Vec<Vec<u8>> {
    let mut v: Vec<Vec<u8>> = vec![
        b"{}".to_vec(),
        b"[]".to_vec(),
        b"null".to_vec(),
        b"".to_vec(),
        r#"{"model":"deepseek-flash","messages":[{"role":"user","content":"你好，世界 🌍"}]}"#
            .as_bytes()
            .to_vec(),
        r#"{"a":1,"a":2}"#.as_bytes().to_vec(),
        r#"{"z":1,"a":2,"m":3}"#.as_bytes().to_vec(),
        r#"{"big":1e400}"#.as_bytes().to_vec(),
        r#"{"nested":{"deep":{"deeper":[1,2,{"x":null}]}}}"#
            .as_bytes()
            .to_vec(),
        "{\n  \"model\": \"deepseek-flash\",\n  \"stream\": true\n}"
            .as_bytes()
            .to_vec(),
        b"not json at all".to_vec(),
        b"\x00\x01\x02\x03\xff\xfe\xfd".to_vec(),
        vec![0u8; 1024],
        vec![b'x'; 64 * 1024],
        (0u8..=255).collect::<Vec<u8>>(),
    ];
    // 补足到 30 个：变化 messages 长度、含/不含 tools、含/不含 system
    for i in 0..15 {
        let n = i + 1;
        let body = serde_json::json!({
            "model": "deepseek-flash",
            "max_tokens": 64 + i,
            "system": if i % 2 == 0 { serde_json::Value::String("You are helpful".into()) } else { serde_json::Value::Null },
            "messages": (0..n).map(|k| serde_json::json!({"role": if k % 2 == 0 {"user"} else {"assistant"}, "content": format!("msg {k}")})).collect::<Vec<_>>(),
            "tools": if i % 3 == 0 { serde_json::json!([{"name":"t","input_schema":{"type":"object"}}]) } else { serde_json::Value::Null },
        });
        v.push(serde_json::to_vec(&body).unwrap());
    }
    assert_eq!(v.len(), 30);
    v
}

async fn passthrough_case(body: Vec<u8>, query: &str) {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok":true})))
        .expect(1)
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    let url = if query.is_empty() {
        format!("{}/v1/messages", gw.base)
    } else {
        format!("{}/v1/messages?{query}", gw.base)
    };
    let resp = probe()
        .post(url)
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("anthropic-version", "2023-06-01")
        .header(
            "anthropic-beta",
            "prompt-caching-2024-07-31,pdfs-2024-09-25",
        )
        .header("content-type", "application/json")
        .header("accept-encoding", "gzip, br")
        .header("x-client-custom", "keep-me")
        .header("user-agent", "claude-cli/2.1.252 (external)")
        .body(body.clone())
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);

    let received = up.received_requests().await.expect("recording enabled");
    assert_eq!(received.len(), 1);
    let r: &Request = &received[0];

    // 字节级相等（不是 JSON 等价）
    assert_eq!(r.body, body, "upstream body must be byte-identical");
    // 鉴权替换
    assert_eq!(
        r.headers.get("x-api-key").unwrap().to_str().unwrap(),
        gw.upstream_key,
        "x-api-key must be the upstream key"
    );
    assert!(
        r.headers.get("authorization").is_none(),
        "client Authorization must be stripped"
    );
    // 压缩策略（C-008）
    assert_eq!(
        r.headers.get("accept-encoding").unwrap(),
        "identity",
        "Accept-Encoding must be forced to identity"
    );
    // 协议头保留（开放列表，不白名单）
    assert_eq!(r.headers.get("anthropic-version").unwrap(), "2023-06-01");
    assert_eq!(
        r.headers.get("anthropic-beta").unwrap(),
        "prompt-caching-2024-07-31,pdfs-2024-09-25"
    );
    assert_eq!(
        r.headers.get("x-client-custom").unwrap(),
        "keep-me",
        "unknown headers must pass through"
    );
    assert_eq!(
        r.headers.get("user-agent").unwrap(),
        "claude-cli/2.1.252 (external)"
    );
    // Host 不是网关自己
    let host = r.headers.get("host").unwrap().to_str().unwrap();
    assert!(
        !host.contains(&gw.addr.port().to_string()),
        "Host must be upstream, not gateway; got {host}"
    );
    // 路径与 query 原样
    assert_eq!(r.url.path(), "/v1/messages");
    if !query.is_empty() {
        assert_eq!(
            r.url.query().unwrap(),
            query,
            "query must be appended verbatim"
        );
    }
}

#[tokio::test]
async fn thirty_bodies_pass_through_byte_identical() {
    for (i, body) in sample_bodies().into_iter().enumerate() {
        let _ = i; // 样例编号，panic 时由 passthrough_case 内部断言带上
        passthrough_case(body, "").await;
    }
}

#[tokio::test]
async fn query_is_appended_verbatim() {
    passthrough_case(b"{}".to_vec(), "beta=true&b=2&a=1").await;
}

/// CROSS-WP（WP02 review）：gzip 请求体被解压后，上游**不得**收到 content-encoding。
#[tokio::test]
async fn gzip_body_is_decompressed_and_content_encoding_stripped() {
    use std::io::Write;
    let plain = br#"{"model":"deepseek-flash","messages":[{"role":"user","content":"hi"}]}"#;
    let mut enc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
    enc.write_all(plain).unwrap();
    let gz = enc.finish().unwrap();

    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok":true})))
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-encoding", "gzip")
        .body(gz)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);

    let received = up.received_requests().await.unwrap();
    let r = &received[0];
    assert_eq!(
        r.body,
        plain.to_vec(),
        "upstream must receive the decompressed plaintext"
    );
    assert!(
        r.headers.get("content-encoding").is_none(),
        "content-encoding must be stripped after decompression"
    );
}

/// 阳性对照：identity 编码的 content-encoding 头**保留**（没解压就不剥）。
#[tokio::test]
async fn identity_content_encoding_is_kept() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;
    probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-encoding", "identity")
        .body("{}")
        .send()
        .await
        .unwrap();
    let received = up.received_requests().await.unwrap();
    assert_eq!(
        received[0].headers.get("content-encoding").unwrap(),
        "identity"
    );
}

// ─── 唯一的有意例外：客户端能力后缀 `[1m]` ─────────────────────────────────
//
// 「字节级一致」有一个例外：模型名末尾的 `[1m]`（Claude Code 用来声明百万上下文）
// 是客户端本地标记，上游不认，转发前必须剥掉。这两条一起把例外的边界钉住：
// 带标记 → 只改 model；不带标记 → 一个字节都不许动。

/// 带 `[1m]`：转发前剥掉，其它字段原样保留。
#[tokio::test]
async fn model_suffix_is_stripped_before_forwarding() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok":true})))
        .expect(1)
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    let body = r#"{"model":"deepseek-chat[1m]","max_tokens":16,"messages":[],"temperature":0.3}"#;
    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 200);

    let received = up.received_requests().await.expect("recorded");
    assert_eq!(received.len(), 1);
    let sent: serde_json::Value =
        serde_json::from_slice(&received[0].body).expect("转发出去仍是 JSON");
    assert_eq!(sent["model"], "deepseek-chat", "后缀必须剥掉");
    assert_eq!(sent["max_tokens"], 16, "其它字段不许丢");
    assert_eq!(sent["temperature"], 0.3);
}

/// 不带 `[1m]`：仍然逐字节一致（新逻辑不能把常态也改了）。
#[tokio::test]
async fn body_without_suffix_stays_byte_identical() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok":true})))
        .expect(1)
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    // 刻意用非字母序键 + 空格，字节序与 serde 的输出不同——一旦被「解析-重排」就会露馅。
    let body = br#"{"z":1,"model":"deepseek-chat",  "a":2}"#;
    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(&body[..])
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 200);

    let received = up.received_requests().await.expect("recorded");
    assert_eq!(received.len(), 1);
    assert_eq!(received[0].body, body, "没有标记时必须一个字节都不差");
}
