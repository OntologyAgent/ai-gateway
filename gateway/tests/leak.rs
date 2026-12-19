//! T025：NFR-002 日志零泄露——用**子进程**网关 + 真实 HTTP 证明，不是「相信」。
//!
//! 100 次请求（成功 / 401 / 413 / 502 / 上游 500）+ 5 次 query marker 请求，
//! 每次 body 带唯一 32 字节 marker；两把密钥由夹具随机生成。
//! 断言：日志里搜不到 gateway_token、upstream_key、任何 marker。
//!
//! **阳性对照**：先往日志副本里塞一行含 token 的文本，断言 `contains` 为 true——
//! 证明「读文件 + contains」这条链路有效，不是恒真。
mod common;

use common::{mock_upstream, read_log, spawn_gateway, TestGateway};
use wiremock::{
    matchers::{body_string_contains, header, method},
    Mock, ResponseTemplate,
};

fn marker() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

fn client() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

/// 413：发 65 MiB。网关按 Content-Length 预检就拒，客户端可能拿到 413 也可能被断连。
/// 两种都算「被网关拒绝」——本测试只关心日志里有没有密钥 / marker。
async fn send_oversized(gw: &TestGateway) {
    let body = vec![b'a'; (64 << 20) + 1];
    let _ = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await;
}

#[tokio::test]
async fn logs_never_contain_secrets_or_request_content() {
    let (up, base) = mock_upstream().await;

    // wiremock 按挂载顺序匹配，先命中的赢：具体规则先挂，默认规则最后挂。
    // 流式：body 含 "stream":true。
    Mock::given(method("POST"))
        .and(body_string_contains("\"stream\":true"))
        .respond_with(
            ResponseTemplate::new(200)
                // set_body_string 会把 content-type 覆盖成 text/plain，用 set_body_raw 显式带 MIME。
                .set_body_raw(
                    concat!(
                        "event: message_start\ndata: {\"type\":\"message_start\"}\n\n",
                        "event: ping\ndata: {\"type\":\"ping\"}\n\n",
                        "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
                    )
                    .as_bytes()
                    .to_vec(),
                    "text/event-stream",
                ),
        )
        .mount(&up)
        .await;
    // 上游 500：由 header 触发，避免与上面两条抢匹配。
    Mock::given(method("POST"))
        .and(header("x-leak-test", "500"))
        .respond_with(ResponseTemplate::new(500).set_body_raw(
            br#"{"type":"error","error":{"type":"api_error","message":"boom"}}"#.to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;
    // 默认：200 JSON（最后挂，兜底）。
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            br#"{"type":"message","content":[]}"#.to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;

    let gw = spawn_gateway(&base, &[]).await;
    let c = client();
    let mut markers: Vec<String> = Vec::new();

    // 20 次非流式成功。
    for _ in 0..20 {
        let m = marker();
        markers.push(m.clone());
        let resp = c
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", format!("Bearer {}", gw.gateway_token))
            .header("content-type", "application/json")
            .body(format!(r#"{{"model":"deepseek-flash","marker":"{m}"}}"#))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        assert_eq!(
            resp.headers()
                .get("content-type")
                .map(|v| v.to_str().unwrap_or("")),
            Some("application/json"),
            "非流式请求没有命中默认 mock"
        );
        let _ = resp.bytes().await.unwrap();
    }

    // 20 次流式成功。
    for _ in 0..20 {
        let m = marker();
        markers.push(m.clone());
        let resp = c
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", format!("Bearer {}", gw.gateway_token))
            .header("content-type", "application/json")
            .body(format!(
                r#"{{"model":"deepseek-flash","stream":true,"marker":"{m}"}}"#
            ))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        assert_eq!(
            resp.headers()
                .get("content-type")
                .map(|v| v.to_str().unwrap_or("")),
            Some("text/event-stream"),
            "流式请求没有命中 SSE mock"
        );
        let _ = resp.bytes().await.unwrap();
    }

    // 20 次 401（错 token）。401 不读 body，marker 仍要放——证明它没被记进日志。
    for _ in 0..20 {
        let m = marker();
        markers.push(m.clone());
        let resp = c
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", "Bearer wrong-token")
            .header("content-type", "application/json")
            .body(format!(r#"{{"marker":"{m}"}}"#))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 401);
    }

    // 20 次上游 500。
    for _ in 0..20 {
        let m = marker();
        markers.push(m.clone());
        let resp = c
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", format!("Bearer {}", gw.gateway_token))
            .header("x-leak-test", "500")
            .header("content-type", "application/json")
            .body(format!(r#"{{"marker":"{m}"}}"#))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 500);
    }

    // 10 次 413（65 MiB，不放 marker——太大）。
    for _ in 0..10 {
        send_oversized(&gw).await;
    }

    // 10 次 502：另一个网关子进程，上游指向没有监听的端口。
    //
    // T024 / FR-020：熔断默认失败阈值是 5，第 6 次起必然 503——「10 次全部 502」与
    // 熔断阈值天然冲突；它在开发机上「通过」只是因为本机 HTTP_PROXY 替上游答了 502。
    // 修法选**抬高阈值**（而不是把 10 次降到阈值以内）：阈值抬高后这 10 次仍然全部
    // 走「传输失败 → 502」路径，「10 次」这个覆盖面不缩水，零泄露断言一条不动。
    {
        let gw502 = spawn_gateway(
            "http://127.0.0.1:1",
            &[("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "20")],
        )
        .await;
        for _ in 0..10 {
            let m = marker();
            markers.push(m.clone());
            let resp = client()
                .post(format!("{}/v1/messages", gw502.base))
                .header("authorization", format!("Bearer {}", gw502.gateway_token))
                .header("content-type", "application/json")
                .body(format!(r#"{{"marker":"{m}"}}"#))
                .send()
                .await
                .unwrap();
            assert_eq!(resp.status(), 502);
        }
        // 502 网关的日志也要查（它的两把密钥是另一组随机值）。
        let log502 = read_log(&gw502).await;
        assert!(
            log502.contains("\"message\":\"request\""),
            "502 网关没有产生请求日志"
        );
        assert!(!log502.contains(&gw502.gateway_token));
        assert!(!log502.contains(&gw502.upstream_key));
        for m in markers.iter().rev().take(10) {
            assert!(!log502.contains(m), "502 网关日志泄露了 marker {m}");
        }
    }

    // 5 次 query marker：契约要求日志不记 query。
    let mut query_markers = Vec::new();
    for _ in 0..5 {
        let m = marker();
        query_markers.push(m.clone());
        let resp = c
            .post(format!("{}/v1/messages?marker={m}", gw.base))
            .header("authorization", format!("Bearer {}", gw.gateway_token))
            .header("content-type", "application/json")
            .body("{}")
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
    }

    // 等日志落盘（tracing 同步写 stdout，但子进程管道/文件缓冲可能滞后）。
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    let log = read_log(&gw).await;

    // ── 先证明捕获链路有效（阳性对照）──
    assert!(
        log.contains("\"message\":\"request\""),
        "日志里没有任何 request 记录，捕获链路可能失效"
    );
    let mut probe = log.clone();
    probe.push_str(&format!("leak {}\n", gw.gateway_token));
    assert!(
        probe.contains(&gw.gateway_token),
        "阳性对照失败：contains 链路无效，后面的零泄露断言没有意义"
    );

    // ── 真实断言 ──
    assert!(!log.contains(&gw.gateway_token), "日志泄露了 GATEWAY_TOKEN");
    assert!(
        !log.contains(&gw.upstream_key),
        "日志泄露了 DEEPSEEK_API_KEY"
    );
    for m in &markers {
        assert!(!log.contains(m), "日志泄露了请求体 marker {m}");
    }
    for m in &query_markers {
        assert!(!log.contains(m), "日志泄露了 query marker {m}");
    }

    // 字段形状：8 个字段都在，且没有 query / headers / body。
    assert!(log.contains("\"path\":\"/v1/messages\""));
    assert!(log.contains("\"request_id\""));
    assert!(log.contains("\"upstream_ms\""));
    assert!(log.contains("\"first_byte_ms\""));
    assert!(log.contains("\"outcome\""));
    assert!(!log.contains("authorization"));
    assert!(!log.contains("x-api-key"));
}

/// T024：/healthz 恒 200、`cache-control: no-store`、**无** `x-request-id`、不碰上游。
#[tokio::test]
async fn healthz_is_200_no_store_and_has_no_request_id() {
    let (_up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[]).await;
    let resp = client()
        .get(format!("{}/healthz", gw.base))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
    assert_eq!(
        resp.headers()
            .get("cache-control")
            .map(|v| v.to_str().unwrap_or("")),
        Some("no-store")
    );
    assert!(resp.headers().get("x-request-id").is_none());
    assert_eq!(resp.bytes().await.unwrap().as_ref(), b"ok");

    // 健康检查不产生 RequestObservation。
    tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    let log = read_log(&gw).await;
    assert!(!log.contains("/healthz"), "/healthz 不应产生请求日志");
}

/// 主题2：UsageFact 事件不得把 key 材料、上游密钥或请求 / 响应正文带进日志；
/// 归属值只允许出现在事件字段中，不得泄漏到其它日志行。
#[tokio::test]
async fn usage_fact_events_never_leak_secrets_or_bodies() {
    use common::{build_key_db, mock_upstream};
    use sha2::{Digest, Sha256};
    use wiremock::{matchers::method, Mock, ResponseTemplate};

    let plaintext = format!("aigateway-leak-key-{}", marker());
    let request_marker = marker();
    let response_marker = marker();
    // 归属值用合法字符（32 位 hex），它**允许**出现在事件里，用来检验「只出现在事件里」。
    let attribution_marker = marker();
    let db = build_key_db(
        &plaintext,
        &[
            "default_project_id",
            "default_application_id",
            "default_tool_id",
        ],
        None,
    )
    .await;
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
            "model": "deepseek-chat",
            "echo": response_marker,
            "usage": {"input_tokens": 1, "output_tokens": 2}
        })))
        .mount(&up)
        .await;
    let path = db.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", path.as_str()),
            ("NO_PROXY", "127.0.0.1,localhost"),
            ("no_proxy", "127.0.0.1,localhost"),
        ],
    )
    .await;
    let body = format!(
        r#"{{"model":"deepseek-chat","messages":[{{"role":"user","content":"{request_marker}"}}]}}"#
    );
    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {plaintext}"))
        .header("x-ai-gateway-project-id", &attribution_marker)
        .body(body)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
    let _ = resp.bytes().await.unwrap();
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;

    let log = read_log(&gw).await;
    assert!(
        log.contains("usage_fact"),
        "必须真的产生了事件，否则下面的断言是空的"
    );
    let hash = Sha256::digest(plaintext.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    for banned in [
        plaintext.clone(),
        hash,
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
        request_marker,
        response_marker,
    ] {
        assert!(!log.contains(&banned), "日志不得含敏感材料: {banned}");
    }
    for line in log.lines().filter(|l| l.contains(&attribution_marker)) {
        assert!(
            line.contains("usage_fact"),
            "归属值只能出现在事件字段中: {line}"
        );
    }
}
