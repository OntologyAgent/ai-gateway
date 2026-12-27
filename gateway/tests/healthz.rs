//! 议题 #17：负载均衡器存活探针契约（黑盒：子进程网关 + 假上游）。
//!
//! 覆盖两条验收场景：探活不依赖登记库与令牌、不访问上游、不被缓存；
//! 业务请求进行中周期性探活，不进入请求观测与用量统计。

mod common;

use std::time::Duration;

use common::{build_key_db, mock_upstream, observations, read_log, spawn_gateway, usage_facts};
use serde_json::json;
use wiremock::{
    matchers::{any, method},
    Mock, ResponseTemplate,
};

const KEY: &str = "healthz-probe-test-key-0123456789abcdef";
const REQUEST_BODY: &str = r#"{"model":"deepseek-chat","messages":[]}"#;

fn client() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

/// 场景 1：没有配置登记库和身份库、配置了管理员令牌，不带或带无效鉴权头都能探活。
#[tokio::test]
async fn healthz_contract_needs_no_registry_tokens_or_upstream() {
    let (up, base) = mock_upstream().await;
    // 挂兜底 mock，让 received_requests 能录制；探活若访问上游就会留下记录。
    Mock::given(any())
        .respond_with(ResponseTemplate::new(200).set_body_raw(b"upstream".to_vec(), "text/plain"))
        .mount(&up)
        .await;

    // 夹具默认不设 GATEWAY_REGISTRY_SQLITE_PATH / GATEWAY_KEYS_STORE。
    let admin = common::random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let c = client();

    // 不带任何鉴权头，周期探活多次。
    for _ in 0..3 {
        let resp = c
            .get(format!("{}/healthz", gw.base))
            .send()
            .await
            .expect("GET /healthz");
        assert_eq!(resp.status(), 200);
        assert_eq!(
            resp.headers()
                .get("content-type")
                .map(|v| v.to_str().unwrap_or("")),
            Some("text/plain")
        );
        assert_eq!(
            resp.headers()
                .get("cache-control")
                .map(|v| v.to_str().unwrap_or("")),
            Some("no-store")
        );
        assert!(resp.headers().get("x-request-id").is_none());
        assert_eq!(resp.bytes().await.expect("body").as_ref(), b"ok");
    }

    // 带无效鉴权头也照常 200：服务端不校验鉴权头。
    let resp = c
        .get(format!("{}/healthz", gw.base))
        .header("authorization", "Bearer not-a-real-token")
        .header("x-api-key", "not-a-real-key")
        .send()
        .await
        .expect("GET /healthz with bogus auth");
    assert_eq!(resp.status(), 200);
    assert_eq!(resp.bytes().await.expect("body").as_ref(), b"ok");

    let received = up.received_requests().await.expect("recorded");
    assert!(received.is_empty(), "探活不得访问上游");

    tokio::time::sleep(Duration::from_millis(300)).await;
    let log = read_log(&gw).await;
    assert!(
        observations(&log).is_empty(),
        "探活不得产生请求观测日志: {log}"
    );
    assert!(usage_facts(&log).is_empty(), "探活不得计入用量: {log}");
    assert!(!log.contains("/healthz"), "日志里不应出现探活路径: {log}");
}

/// 场景 2：业务请求在途时周期性探活，只有业务请求留下观测与用量事件。
#[tokio::test]
async fn healthz_probes_stay_out_of_business_observations() {
    let db = build_key_db(KEY, &[], None).await;
    let db_path = db.path.to_string_lossy().into_owned();
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_delay(Duration::from_millis(300))
                .set_body_json(json!({
                    "model": "deepseek-chat",
                    "content": [],
                    "usage": {"input_tokens": 3, "output_tokens": 2}
                })),
        )
        .mount(&up)
        .await;

    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", db_path.as_str()),
        ],
    )
    .await;
    let c = client();

    // 业务请求发出去后先不回，模拟网关正在处理业务请求。
    let business_base = gw.base.clone();
    let business_client = c.clone();
    let business = tokio::spawn(async move {
        business_client
            .post(format!("{}/v1/messages", business_base))
            .header("authorization", format!("Bearer {KEY}"))
            .header("content-type", "application/json")
            .body(REQUEST_BODY)
            .send()
            .await
            .expect("POST /v1/messages")
    });

    for _ in 0..5 {
        let resp = c
            .get(format!("{}/healthz", gw.base))
            .send()
            .await
            .expect("GET /healthz");
        assert_eq!(resp.status(), 200);
        assert!(resp.headers().get("x-request-id").is_none());
        assert_eq!(resp.bytes().await.expect("body").as_ref(), b"ok");
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    let resp = business.await.expect("business task");
    assert_eq!(resp.status(), 200);
    assert!(
        resp.headers().get("x-request-id").is_some(),
        "业务请求应带请求编号"
    );
    let _ = resp.bytes().await.expect("business body");

    // 等旁路用量事件落日志。
    tokio::time::sleep(Duration::from_millis(300)).await;
    let log = read_log(&gw).await;
    let obs = observations(&log);
    assert_eq!(obs.len(), 1, "只应有业务请求一条观测: {log}");
    assert_eq!(obs[0]["fields"]["path"], json!("/v1/messages"));
    let facts = usage_facts(&log);
    assert_eq!(facts.len(), 1, "只应有业务请求一条用量事件: {log}");
    assert!(!log.contains("/healthz"), "日志里不应出现探活路径: {log}");
}
