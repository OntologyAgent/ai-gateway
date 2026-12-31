//! #298 Anthropic Messages 直通：原生流式与工具调用/工具结果往返。
//!
//! 原生直通路径不做协议转换：SSE 事件按字节原样、按序透传，工具调用块与工具结果块
//! 原样往返，`input_json_delta` 增量可拼接为合法 JSON，两轮后得到最终文本回答。
mod common;

use std::time::Duration;

use common::{
    mock_upstream, observations, read_log, spawn_gateway, tcp_upstream, TestGateway, UpstreamStep,
};
use serde_json::{json, Value};
use wiremock::{
    matchers::{body_string_contains, method},
    Mock, ResponseTemplate,
};

/// 一条 Anthropic Messages SSE 事件。
fn sse(event: &str, data: &str) -> String {
    format!("event: {event}\ndata: {data}\n\n")
}

/// 上游原生 Messages 最终文本响应（第二轮）。
const ANTHROPIC_FINAL: &str = r#"{"id":"msg_final","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"北京晴 25 度"}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":12,"output_tokens":6}}"#;

fn client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .expect("build client")
}

/// 以 Anthropic 客户端方式 POST `/v1/messages`，返回完整响应字节。
async fn post_messages(
    gw: &TestGateway,
    body: &[u8],
) -> (u16, reqwest::header::HeaderMap, Vec<u8>) {
    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("x-api-key", gw.gateway_token.clone())
        .header("anthropic-version", "2023-06-01")
        .header("content-type", "application/json")
        .body(body.to_vec())
        .send()
        .await
        .expect("send messages request");
    let status = resp.status().as_u16();
    let headers = resp.headers().clone();
    let bytes = resp.bytes().await.expect("read response body").to_vec();
    (status, headers, bytes)
}

/// 解析 Anthropic SSE 为 (事件名, data JSON) 列表。
fn parse_sse(text: &str) -> Vec<(String, Value)> {
    text.split("\n\n")
        .map(str::trim)
        .filter(|frame| !frame.is_empty())
        .map(|frame| {
            let event = frame
                .lines()
                .find_map(|line| line.strip_prefix("event: "))
                .expect("每帧有 event 行")
                .to_string();
            let data: Value = frame
                .lines()
                .find_map(|line| line.strip_prefix("data: "))
                .map(|data| serde_json::from_str(data).expect("data 是 JSON"))
                .expect("每帧有 data 行");
            (event, data)
        })
        .collect()
}

// ─── AC-1 原生流式事件顺序与内容不变 ─────────────────────────────────────────

/// 分段返回带文本、工具调用与心跳的 SSE：客户端收到的完整原文与上游逐字节一致，
/// 事件类型、顺序、文本/工具增量与结束原因均不被改写、重排或补造。
#[tokio::test]
async fn native_stream_preserves_event_order_content_and_bytes() {
    let upstream_sse = [
        sse(
            "message_start",
            r#"{"type":"message_start","message":{"id":"msg_stream","type":"message","role":"assistant","model":"deepseek-chat","content":[],"usage":{"input_tokens":10,"output_tokens":1}}}"#,
        ),
        sse(
            "content_block_start",
            r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你好"}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"，世界"}}"#,
        ),
        sse("ping", r#"{"type":"ping"}"#),
        sse(
            "content_block_stop",
            r#"{"type":"content_block_stop","index":0}"#,
        ),
        sse(
            "content_block_start",
            r#"{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_w1","name":"get_weather","input":{}}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"city\":\""}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"北京\"}"}}"#,
        ),
        sse(
            "content_block_stop",
            r#"{"type":"content_block_stop","index":1}"#,
        ),
        sse(
            "message_delta",
            r#"{"type":"message_delta","delta":{"stop_reason":"tool_use","stop_sequence":null},"usage":{"output_tokens":12}}"#,
        ),
        sse("message_stop", r#"{"type":"message_stop"}"#),
    ]
    .concat();
    let all = upstream_sse.as_bytes().to_vec();
    // 分 3 段写入，模拟上游分段；任意切点都不能改变最终字节或事件顺序。
    let cut1 = all.len() / 3;
    let cut2 = (all.len() * 2) / 3;
    let (addr, _log, _handle) = tcp_upstream(vec![
        UpstreamStep::Headers {
            status: "200 OK",
            content_type: "text/event-stream",
            content_length: None,
        },
        UpstreamStep::Bytes(all[..cut1].to_vec()),
        UpstreamStep::Sleep(Duration::from_millis(5)),
        UpstreamStep::Bytes(all[cut1..cut2].to_vec()),
        UpstreamStep::Sleep(Duration::from_millis(5)),
        UpstreamStep::Bytes(all[cut2..].to_vec()),
        UpstreamStep::Close,
    ])
    .await;
    let gw = spawn_gateway(&format!("http://{addr}"), &[]).await;

    let body = r#"{"model":"deepseek-flash","max_tokens":256,"stream":true,"tools":[{"name":"get_weather","description":"查天气","input_schema":{"type":"object","properties":{"city":{"type":"string"}}}}],"messages":[{"role":"user","content":"北京天气"}]}"#;
    let (status, headers, bytes) = post_messages(&gw, body.as_bytes()).await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&bytes));
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );
    assert!(headers.get("x-request-id").is_some());
    assert_eq!(
        bytes,
        upstream_sse.as_bytes(),
        "客户端收到的完整 SSE 原文必须与上游逐字节一致"
    );

    let text = String::from_utf8(bytes).expect("SSE 是 UTF-8");
    let events = parse_sse(&text);
    let event_names: Vec<&str> = events.iter().map(|(name, _)| name.as_str()).collect();
    assert_eq!(
        event_names,
        vec![
            "message_start",
            "content_block_start",
            "content_block_delta",
            "content_block_delta",
            "ping",
            "content_block_stop",
            "content_block_start",
            "content_block_delta",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ],
        "事件类型与顺序必须原样保留（含 ping 与文本/工具块）"
    );
    let mut reply_text = String::new();
    let mut tool_json = String::new();
    let mut tool_block = None;
    let mut stop_reason = None;
    for (event, data) in &events {
        assert_eq!(data["type"], event.as_str(), "event 名与 data.type 一致");
        match event.as_str() {
            "content_block_start" => {
                if data["content_block"]["type"] == "tool_use" {
                    tool_block = Some(data["content_block"].clone());
                }
            }
            "content_block_delta" => match data["delta"]["type"].as_str() {
                Some("text_delta") => {
                    reply_text.push_str(data["delta"]["text"].as_str().expect("text_delta"));
                }
                Some("input_json_delta") => {
                    tool_json.push_str(
                        data["delta"]["partial_json"]
                            .as_str()
                            .expect("partial_json"),
                    );
                }
                other => panic!("意外增量类型: {other:?} / {data}"),
            },
            "message_delta" => {
                stop_reason = data["delta"]["stop_reason"].as_str().map(str::to_string);
            }
            _ => {}
        }
    }
    assert_eq!(reply_text, "你好，世界");
    let block = tool_block.expect("收到 tool_use 内容块");
    assert_eq!(block["id"], json!("toolu_w1"));
    assert_eq!(block["name"], json!("get_weather"));
    assert_eq!(tool_json, "{\"city\":\"北京\"}");
    let parsed_input: Value = serde_json::from_str(&tool_json).expect("参数增量可拼为合法 JSON");
    assert_eq!(parsed_input, json!({"city": "北京"}));
    assert_eq!(stop_reason.as_deref(), Some("tool_use"));
    assert_eq!(events.last().expect("有事件").0, "message_stop");

    let log = read_log(&gw).await;
    let obs = observations(&log);
    assert_eq!(obs.len(), 1);
    assert_eq!(obs[0]["fields"]["path"], json!("/v1/messages"));
    assert_eq!(obs[0]["fields"]["stream"], json!(true));
    assert_eq!(obs[0]["fields"]["status"], json!(200));
}

// ─── AC-2 原生工具调用与工具结果往返 ─────────────────────────────────────────

/// 第一轮流式返回工具调用（`input_json_delta` 拼出合法 JSON）；把助手 `tool_use` 块与
/// 用户 `tool_result` 块回传后，上游收到原样字节，第二轮返回最终文本与正常结束原因。
#[tokio::test]
async fn native_tool_use_and_tool_result_round_trip_stream_to_final_answer() {
    let (up, base) = mock_upstream().await;
    let tool_sse = [
        sse(
            "message_start",
            r#"{"type":"message_start","message":{"id":"msg_tool_stream","type":"message","role":"assistant","model":"deepseek-chat","content":[],"usage":{"input_tokens":5,"output_tokens":1}}}"#,
        ),
        sse(
            "content_block_start",
            r#"{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_r1","name":"get_weather","input":{}}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"city\":\""}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"北京\"}"}}"#,
        ),
        sse(
            "content_block_stop",
            r#"{"type":"content_block_stop","index":0}"#,
        ),
        sse(
            "message_delta",
            r#"{"type":"message_delta","delta":{"stop_reason":"tool_use","stop_sequence":null},"usage":{"output_tokens":8}}"#,
        ),
        sse("message_stop", r#"{"type":"message_stop"}"#),
    ]
    .concat();
    Mock::given(method("POST"))
        .and(body_string_contains("tool_result"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_FINAL.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .and(body_string_contains("\"stream\":true"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(tool_sse.clone().into_bytes(), "text/event-stream"),
        )
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    let tools = json!([{
        "name": "get_weather",
        "description": "查天气",
        "input_schema": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"]
        }
    }]);
    // 第一轮：客户端定义工具并发起流式请求。
    let round_one = serde_json::to_vec(&json!({
        "model": "deepseek-flash",
        "max_tokens": 256,
        "stream": true,
        "tools": tools,
        "messages": [{"role": "user", "content": "北京天气"}]
    }))
    .unwrap();
    let (status, headers, bytes) = post_messages(&gw, &round_one).await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&bytes));
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );
    assert_eq!(bytes, tool_sse.as_bytes(), "第一轮流式原文逐字节一致");

    let events = parse_sse(&String::from_utf8(bytes).expect("SSE 是 UTF-8"));
    let mut tool_block: Option<Value> = None;
    let mut partial = String::new();
    let mut stop_reason = None;
    for (event, data) in &events {
        match event.as_str() {
            "content_block_start" if data["content_block"]["type"] == "tool_use" => {
                tool_block = Some(data["content_block"].clone());
            }
            "content_block_delta" if data["delta"]["type"] == "input_json_delta" => {
                partial.push_str(
                    data["delta"]["partial_json"]
                        .as_str()
                        .expect("partial_json"),
                );
            }
            "message_delta" => {
                stop_reason = data["delta"]["stop_reason"].as_str().map(str::to_string);
            }
            _ => {}
        }
    }
    let block = tool_block.expect("第一轮收到 tool_use 块");
    assert_eq!(block["id"], json!("toolu_r1"));
    assert_eq!(block["name"], json!("get_weather"));
    assert_eq!(partial, "{\"city\":\"北京\"}");
    let parsed: Value = serde_json::from_str(&partial).expect("流式参数增量可拼为合法 JSON");
    assert_eq!(parsed, json!({"city": "北京"}));
    assert_eq!(stop_reason.as_deref(), Some("tool_use"));

    // 第二轮：回传助手 tool_use 块与用户 tool_result 块，继续对话。
    let tool_result = json!({
        "type": "tool_result",
        "tool_use_id": "toolu_r1",
        "content": [{"type": "text", "text": "晴 25 度"}],
        "is_error": false
    });
    let round_two = serde_json::to_vec(&json!({
        "model": "deepseek-flash",
        "max_tokens": 256,
        "tools": tools,
        "messages": [
            {"role": "user", "content": "北京天气"},
            {"role": "assistant", "content": [{
                "type": "tool_use",
                "id": "toolu_r1",
                "name": "get_weather",
                "input": {"city": "北京"}
            }]},
            {"role": "user", "content": [tool_result]}
        ]
    }))
    .unwrap();
    let (status, headers, bytes) = post_messages(&gw, &round_two).await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&bytes));
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("application/json")
    );
    assert_eq!(
        bytes,
        ANTHROPIC_FINAL.as_bytes(),
        "第二轮最终回答逐字节一致"
    );
    let final_response: Value = serde_json::from_slice(&bytes).expect("响应是 JSON");
    assert_eq!(final_response["id"], json!("msg_final"));
    assert_eq!(final_response["type"], json!("message"));
    assert_eq!(final_response["role"], json!("assistant"));
    assert_eq!(final_response["content"][0]["type"], json!("text"));
    assert_eq!(final_response["content"][0]["text"], json!("北京晴 25 度"));
    assert_eq!(final_response["stop_reason"], json!("end_turn"));
    assert_eq!(final_response["usage"]["input_tokens"], json!(12));
    assert_eq!(final_response["usage"]["output_tokens"], json!(6));

    // 上游收到两轮原始请求体，工具定义、tool_use 块、tool_result 块均不被改写。
    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 2);
    assert_eq!(received[0].body, round_one, "第一轮请求体逐字节一致");
    assert_eq!(received[1].body, round_two, "第二轮请求体逐字节一致");
    let forwarded: Value = serde_json::from_slice(&received[1].body).expect("上游请求是 JSON");
    assert_eq!(forwarded["tools"], tools, "工具定义原样");
    assert_eq!(
        forwarded["messages"][1]["content"][0],
        json!({
            "type": "tool_use",
            "id": "toolu_r1",
            "name": "get_weather",
            "input": {"city": "北京"}
        }),
        "助手 tool_use 块不被改写"
    );
    assert_eq!(
        forwarded["messages"][2]["content"][0],
        json!({
            "type": "tool_result",
            "tool_use_id": "toolu_r1",
            "content": [{"type": "text", "text": "晴 25 度"}],
            "is_error": false
        }),
        "用户 tool_result 块（结果内容、调用编号、错误标记）原样到达上游"
    );
}
