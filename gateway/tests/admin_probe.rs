//! M2.4 接入点连通性测试：POST /admin/endpoints/{id}/probe 由网关侧发一个最小请求，
//! 只回答「能不能到达」。
//!
//! 契约要点：
//! - 请求与真实流量同一套拼法：Anthropic 面 x-api-key，OpenAI 面 Bearer；请求体是
//!   最小合法请求（模型名取线路的 upstream_model、1 个输出 token、一句 hi），不是空对象；
//! - 收到任何 HTTP 响应（含 4xx / 5xx）即算可达（reachable=true）；其中 2xx 才算线路能跑，
//!   400/401 等状态码如实报回；没拿到响应只报类别，不回显地址与凭证；
//! - **不写熔断状态**，两个方向都验：探测多次后真实请求仍是「发出去但连不上」的 502，
//!   说明探测没被计入失败；熔断打开后再探测，冷却期内真实请求仍是 503，说明探测没把熔断器推去半开；
//! - 不产生用量事件，管理接口不进请求日志；
//! - 只认已加载快照：停用的、改了还没重载的接入点 → 404；守卫与其它管理接口同族。
mod common;

use common::{
    build_registry_db, chat_client, mock_upstream, random_token, read_log, reserve_port,
    spawn_gateway, RegistrySeed, TestGateway,
};
use serde_json::{json, Value};
use wiremock::matchers::{header, method, path};
use wiremock::{Mock, ResponseTemplate};

fn leak(value: String) -> &'static str {
    Box::leak(value.into_boxed_str())
}

fn seed(
    id: &'static str,
    group: &'static str,
    format: &'static str,
    base: &'static str,
) -> RegistrySeed {
    RegistrySeed {
        id,
        provider: "p1",
        group,
        format,
        model: group,
        base,
        priority: 10,
        enabled: true,
    }
}

/// 发一次探测（可选择流式模式）。返回（状态码, 响应体, cache-control, 响应原文）。
async fn probe_with(
    gw: &TestGateway,
    id: &str,
    token: &str,
    stream: bool,
) -> (u16, Value, String, String) {
    let resp = chat_client()
        .post(format!("{}/admin/endpoints/{id}/probe", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .header("content-type", "application/json")
        .body(json!({ "stream": stream }).to_string())
        .send()
        .await
        .expect("send probe");
    let status = resp.status().as_u16();
    let cache_control = resp
        .headers()
        .get("cache-control")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let raw = resp.text().await.unwrap_or_default();
    let body = serde_json::from_str(&raw).unwrap_or(Value::Null);
    (status, body, cache_control, raw)
}

/// 默认非流式探测（老调用点用这个）。
async fn probe(gw: &TestGateway, id: &str, token: &str) -> (u16, Value, String, String) {
    probe_with(gw, id, token, false).await
}

/// 一次真实流量：客户端带静态令牌调 /v1/messages。返回状态码。
async fn real_call(gw: &TestGateway, model: &str) -> u16 {
    let resp = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("x-api-key", &gw.gateway_token)
        .header("content-type", "application/json")
        .body(
            json!({
                "model": model,
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}]
            })
            .to_string(),
        )
        .send()
        .await
        .expect("send real request");
    resp.status().as_u16()
}

async fn usage_lines(gw: &TestGateway) -> usize {
    read_log(gw)
        .await
        .lines()
        .filter(|line| line.contains("\"usage_fact\""))
        .count()
}

/// 可达 = 收到任何 HTTP 响应：400、401、500 都算。探测请求头与真实流量一致，请求体是空对象。
#[tokio::test]
async fn reachable_means_any_http_response() {
    let (server, base) = mock_upstream().await;
    let live = leak(base.clone());
    let registry = build_registry_db(&[
        seed("probe-anthropic", "m-probe-a", "anthropic_messages", live),
        seed("probe-chat", "m-probe-c", "openai_chat", live),
        seed("probe-responses", "m-probe-r", "openai_responses", live),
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

    let key = gw.upstream_key.clone();
    // 请求体在下面按路径逐条核对（序列化键序不固定，不用字符串精确匹配）
    let anthropic = Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .and(header("x-api-key", key.as_str()))
        .respond_with(ResponseTemplate::new(400))
        .expect(1);
    anthropic.mount(&server).await;
    let chat = Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .and(header("Authorization", format!("Bearer {key}")))
        .respond_with(ResponseTemplate::new(401))
        .expect(1);
    chat.mount(&server).await;
    let responses = Mock::given(method("POST"))
        .and(path("/responses"))
        .and(header("Authorization", format!("Bearer {key}")))
        .respond_with(ResponseTemplate::new(500))
        .expect(1);
    responses.mount(&server).await;

    for (id, expected) in [
        ("probe-anthropic", 400),
        ("probe-chat", 401),
        ("probe-responses", 500),
    ] {
        let (status, body, cache_control, raw) = probe(&gw, id, &admin).await;
        assert_eq!(status, 200, "{id}: {raw}");
        assert_eq!(cache_control, "no-store");
        assert_eq!(body["endpoint_id"], id);
        assert_eq!(
            body["reachable"], true,
            "{id}: 收到 HTTP {expected} 就算可达"
        );
        assert_eq!(body["status"], expected);
        assert!(body["error"].is_null());
        assert!(
            body["elapsed_ms"].as_u64().unwrap() < 5000,
            "探测有自己的总超时"
        );
        assert!(!raw.contains(&key), "探测结果不得带上游凭证");
    }
    server.verify().await;
    // 认证头不能串：Anthropic 面只带 x-api-key，OpenAI 面只带 Bearer
    let received = server.received_requests().await.expect("recorded");
    assert_eq!(received.len(), 3, "每个接入点恰好探测一次，不带重试");
    for request in &received {
        let has_bearer = request.headers.contains_key("authorization");
        let has_x_api_key = request.headers.contains_key("x-api-key");
        // 请求体是最小合法请求：一句 hi、1 个输出 token（Responses 面是 input + 16）、模型名带上游的
        let body: Value = serde_json::from_slice(&request.body).expect("探测请求体是 JSON");
        match request.url.path() {
            "/v1/messages" => {
                assert_eq!(body["model"], "m-probe-a");
                assert_eq!(body["max_tokens"], 1);
                assert!(body.get("stream").is_none(), "非流式探测不带 stream");
                assert_eq!(body["messages"][0]["role"], "user");
                assert_eq!(body["messages"][0]["content"], "hi");
            }
            "/chat/completions" => {
                assert_eq!(body["model"], "m-probe-c");
                assert_eq!(body["max_tokens"], 1);
                assert!(body.get("stream").is_none());
                assert_eq!(body["messages"][0]["content"], "hi");
            }
            "/responses" => {
                assert_eq!(body["model"], "m-probe-r");
                assert_eq!(body["input"], "hi");
                assert_eq!(body["max_output_tokens"], 16);
                assert!(body.get("stream").is_none());
            }
            other => panic!("没预料到的探测路径：{other}"),
        }
        if request.url.path() == "/v1/messages" {
            assert!(
                has_x_api_key && !has_bearer,
                "Anthropic 面：x-api-key 有、Bearer 无"
            );
        } else {
            assert!(
                has_bearer && !has_x_api_key,
                "OpenAI 面：Bearer 有、x-api-key 无"
            );
        }
    }

    let log = read_log(&gw).await;
    assert!(
        !log.contains("usage_fact"),
        "探测不是客户端调用，不落用量事件"
    );
    assert!(!log.contains("/admin/"), "管理接口不进请求日志");
}

/// 2xx 的 SSE 响应：把流读完，量出首字时间、总耗时、输出 token 数与每秒 token 数。
#[tokio::test]
async fn streaming_probe_measures_ttft_tokens_and_tps() {
    let (server, base) = mock_upstream().await;
    let live = leak(base.clone());
    let registry =
        build_registry_db(&[seed("probe-sse", "m-sse", "anthropic_messages", live)]).await;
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

    // 一份最小的 Anthropic 流：message_start → 一个文本增量 → message_delta 带 output_tokens
    let sse = concat!(
        "event: message_start\n",
        "data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":4,\"output_tokens\":0}}}\n\n",
        "event: content_block_delta\n",
        "data: {\"type\":\"content_block_delta\",\"delta\":{\"type\":\"text_delta\",\"text\":\"hi\"}}\n\n",
        "event: message_delta\n",
        "data: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":1}}\n\n",
        "event: message_stop\n",
        "data: {\"type\":\"message_stop\"}\n\n",
    );
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(sse, "text/event-stream"))
        .expect(1)
        .mount(&server)
        .await;

    let (status, body, _, raw) = probe_with(&gw, "probe-sse", &admin, true).await;
    assert_eq!(status, 200, "{raw}");
    assert_eq!(body["reachable"], true);
    assert_eq!(body["status"], 200);
    assert_eq!(
        body["output_tokens"], 1,
        "输出 token 数从流里的 usage 取：{raw}"
    );
    assert!(body["ttft_ms"].as_u64().is_some(), "首字时间是数字：{raw}");
    assert!(body["total_ms"].as_u64().is_some(), "总耗时是数字：{raw}");
    let ttft = body["ttft_ms"].as_u64().unwrap();
    let total = body["total_ms"].as_u64().unwrap();
    assert!(ttft <= total, "首字不能晚于总耗时");
    // 本地假上游一次回完，总耗时可能等于首字（生成耗时 0）→ tps 为 null；有差值时必须是数字
    if total > ttft {
        assert!(body["tps"].as_f64().is_some(), "{raw}");
    } else {
        assert!(body["tps"].is_null(), "生成耗时为 0 时不给 TPS：{raw}");
    }
    server.verify().await;
    let received = server.received_requests().await.expect("recorded");
    let sent: Value = serde_json::from_slice(&received[0].body).expect("探测请求体");
    assert_eq!(sent["stream"], true);
    assert_eq!(sent["max_tokens"], 512);
    assert!(
        sent["messages"][0]["content"]
            .as_str()
            .is_some_and(|text| text.contains("自我介绍")),
        "流式探测让上游写一段自我介绍：{sent}"
    );
}

/// 不可达接入点：显示不可达，且熔断状态不变——两个方向都验。
#[tokio::test]
async fn unreachable_endpoint_leaves_the_circuit_untouched() {
    let (_server, upstream_base) = mock_upstream().await;
    // 用一个刚释放的端口当「连不上」的地址：比写死 127.0.0.1:9 稳，不怕那端口恰好被占。
    let dead = leak(format!("http://{}", reserve_port()));
    let registry =
        build_registry_db(&[seed("dead-1", "dead-model", "anthropic_messages", dead)]).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &upstream_base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "2"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "600000"),
        ],
    )
    .await;

    // 真实请求 1：发出去但连不上 → 502；熔断器记第 1 次失败（阈值 2，还没打开）。
    assert_eq!(real_call(&gw, "dead-model").await, 502);
    let usage_before = usage_lines(&gw).await;

    // 探测 5 次：全部不可达。如果探测被计入失败，第 2 次就会把熔断器打开。
    for _ in 0..5 {
        let (status, body, _, raw) = probe(&gw, "dead-1", &admin).await;
        assert_eq!(status, 200, "{raw}");
        assert_eq!(body["reachable"], false, "连不上的接入点必须显示不可达");
        assert!(body["status"].is_null(), "没拿到响应就没有状态码");
        assert_eq!(body["error"], "connect");
        assert!(!raw.contains(dead), "探测结果不回显地址");
    }
    assert_eq!(usage_lines(&gw).await, usage_before, "探测不产生用量事件");

    // 真实请求 2：仍是「发出去但连不上」的 502，不是熔断跳过的 503——探测没有被计入。
    assert_eq!(
        real_call(&gw, "dead-model").await,
        502,
        "探测不得计入熔断器的失败数"
    );
    // 这是第 2 次真实失败 → 熔断打开。真实请求 3：一次都没发 → 503。
    assert_eq!(
        real_call(&gw, "dead-model").await,
        503,
        "两次真实失败后熔断应打开"
    );

    // 熔断打开后再探测：结论不变，也不会把熔断器推去半开。
    let (_, body, _, _) = probe(&gw, "dead-1", &admin).await;
    assert_eq!(body["reachable"], false);
    assert_eq!(
        real_call(&gw, "dead-model").await,
        503,
        "冷却期内探测不得改变熔断状态"
    );

    let log = read_log(&gw).await;
    let switches = log
        .lines()
        .filter(|line| line.contains("\"circuit\""))
        .count();
    assert_eq!(
        switches, 1,
        "只应有一次切换（closed → open），由第 2 次真实失败触发"
    );
    assert!(!log.contains("half_open"), "探测不得让熔断器进入半开");
    assert!(!log.contains("/admin/"));
}

/// 只认已加载快照：不存在的、停用的接入点 → 404；没配登记库 → 404。
#[tokio::test]
async fn probe_only_accepts_loaded_endpoints() {
    let (_server, base) = mock_upstream().await;
    let live = leak(base.clone());
    let mut off = seed("off-1", "m-off", "anthropic_messages", live);
    off.enabled = false;
    let registry =
        build_registry_db(&[seed("on-1", "m-on", "anthropic_messages", live), off]).await;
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

    let (status, body, _, _) = probe(&gw, "no-such-endpoint", &admin).await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "endpoint_not_found");

    let (status, body, _, _) = probe(&gw, "off-1", &admin).await;
    assert_eq!(status, 404, "停用的接入点不在快照里");
    assert_eq!(body["error"], "endpoint_not_found");

    let bare = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, body, _, _) = probe(&bare, "on-1", &admin).await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "registry_not_configured");
}

/// 守卫与其它管理接口同族：没配令牌 → 404；配了但没带令牌 → 401（不能顺手真去探测）。
#[tokio::test]
async fn probe_requires_admin_token() {
    let (_server, base) = mock_upstream().await;
    let live = leak(base.clone());
    let registry = build_registry_db(&[seed("on-1", "m-on", "anthropic_messages", live)]).await;
    let registry_path = registry.path.to_string_lossy().into_owned();

    let disabled = spawn_gateway(
        &base,
        &[("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str())],
    )
    .await;
    let (status, body, _, _) = probe(&disabled, "on-1", &random_token()).await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "admin_surface_disabled");

    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let resp = chat_client()
        .post(format!("{}/admin/endpoints/on-1/probe", gw.base))
        .send()
        .await
        .expect("send probe without token");
    assert_eq!(
        resp.status().as_u16(),
        401,
        "没带令牌也要拦住，不能顺手真去探测"
    );
}
