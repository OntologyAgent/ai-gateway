//! WP06 黑盒验收（T020）：OpenAI Responses 入口（`POST /v1/responses`）**流式**矩阵。
//!
//! 上游用 `common::tcp_upstream` 脚本化：只有它能控制分片时序（wiremock 一个响应体
//! 要么整体到要么不到），从而测出「首字节先到、事件逐个到」「客户端中途断连」这类行为。
//!
//! 覆盖：流式文本完整生命周期 / 工具增量可拼成合法 JSON / `ping` 不产事件 /
//! `sequence_number` 从 1 起连续 / `response.completed` + `data: [DONE]` 收尾 /
//! 提前 EOF 写 `response.failed` 且不补 `[DONE]` / 上游 `error` 事件 /
//! 客户端断连 / 流式请求但上游回 JSON（按非流式收集）/
//! 上游第一帧之前就返回错误状态（不开始 SSE 流）。
mod common;

use std::time::Duration;

use common::{
    assert_openai_error, chat_client, mock_upstream, read_log, spawn_chat_gateway, tcp_upstream,
    TestGateway, UpstreamStep,
};
use serde_json::{json, Value};
use wiremock::{
    matchers::{body_string_contains, method},
    Mock, ResponseTemplate,
};

/// 虚拟 key 库里的明文 key（只进请求头，不进日志）。
const KEY: &str = common::CHAT_KEY;

// ─── 助手 ────────────────────────────────────────────────────────────────────

/// 一个上游 SSE 事件（两行分帧 + 结尾空行）。
fn sse(event: &str, data: Value) -> Vec<u8> {
    format!("event: {event}\ndata: {data}\n\n").into_bytes()
}

/// SSE 响应头（无 content-length：以关连接为结束）。
fn sse_headers() -> UpstreamStep {
    UpstreamStep::Headers {
        status: "200 OK",
        content_type: "text/event-stream",
        content_length: None,
    }
}

/// POST `/v1/responses`（流式），把上游吐出的字节全读回来。
async fn post_stream(gw: &TestGateway, body: &str) -> (u16, String, Option<String>) {
    let resp = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(body.to_string())
        .send()
        .await
        .expect("send streaming request");
    let status = resp.status().as_u16();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .map(|v| v.to_str().unwrap_or_default().to_string());
    let text = resp.text().await.unwrap_or_default();
    (status, text, request_id)
}

/// 一个下游帧。
struct Frame {
    /// `event:` 行；结束标记没有这一行。
    event: Option<String>,
    /// `data:` 载荷（结束标记是 `[DONE]`）。
    data: String,
}

/// 把下游 SSE 文本切成帧。
fn frames(text: &str) -> Vec<Frame> {
    text.split("\n\n")
        .filter(|block| !block.trim().is_empty())
        .map(|block| {
            let mut event = None;
            let mut data = String::new();
            for line in block.lines() {
                if let Some(rest) = line.strip_prefix("event: ") {
                    event = Some(rest.to_string());
                } else if let Some(rest) = line.strip_prefix("data: ") {
                    data.push_str(rest);
                }
            }
            Frame { event, data }
        })
        .collect()
}

/// 事件类型序列（跳过结束标记）。
fn event_types(text: &str) -> Vec<String> {
    frames(text)
        .into_iter()
        .filter_map(|frame| frame.event)
        .collect()
}

/// 官方 Responses 流式事件名：`event:` 行与数据 `type` 一致且带 `response.` 前缀。
fn assert_official_event_names(text: &str) {
    for frame in frames(text) {
        let Some(event) = frame.event else {
            assert_eq!(frame.data, "[DONE]", "无 event 行的只能是结束标记");
            continue;
        };
        assert!(
            event.starts_with("response."),
            "事件名必须带官方 response. 前缀：{event}"
        );
        let payload: Value = serde_json::from_str(&frame.data).expect("data 是 JSON");
        assert_eq!(
            payload["type"],
            json!(event),
            "data.type 必须与 event: 行一致：{event}"
        );
    }
}

/// 事件序号序列。
fn sequence_numbers(text: &str) -> Vec<u64> {
    frames(text)
        .iter()
        .filter(|frame| frame.event.is_some())
        .map(|frame| {
            serde_json::from_str::<Value>(&frame.data).expect("data 是 JSON")["sequence_number"]
                .as_u64()
                .expect("每个事件都带序号")
        })
        .collect()
}

/// #294：下游每一帧的 event: 与 data.type 都必须带官方 `response.` 前缀且无短名。
fn assert_official_response_frames(text: &str) {
    const SHORT: [&str; 12] = [
        "output_item.added",
        "output_item.done",
        "content_part.added",
        "content_part.done",
        "output_text.delta",
        "output_text.done",
        "function_call_arguments.delta",
        "function_call_arguments.done",
        "reasoning_summary_part.added",
        "reasoning_summary_part.done",
        "reasoning_summary_text.delta",
        "reasoning_summary_text.done",
    ];
    for frame in frames(text) {
        let Some(event) = frame.event else { continue };
        assert!(
            event.starts_with("response."),
            "事件名必须带官方 response. 前缀：{event} body={text}"
        );
        assert!(
            !SHORT.contains(&event.as_str()),
            "不得输出短名事件：{event} body={text}"
        );
        let payload: Value = serde_json::from_str(&frame.data).expect("data 是 JSON");
        assert_eq!(
            payload["type"],
            json!(event),
            "data.type 必须与 event: 行一致：{event}"
        );
    }
}

/// 按事件类型取第一个载荷。
fn first_payload(text: &str, event: &str) -> Value {
    frames(text)
        .into_iter()
        .find(|frame| frame.event.as_deref() == Some(event))
        .map(|frame| serde_json::from_str(&frame.data).expect("data 是 JSON"))
        .unwrap_or_else(|| panic!("没有 {event} 事件：{text}"))
}

/// 结束时上游脚本：一条完整的文本流。
fn text_stream_steps() -> Vec<UpstreamStep> {
    vec![
        sse_headers(),
        UpstreamStep::Bytes(sse(
            "message_start",
            json!({"type": "message_start", "message": {
                "id": "msg_s", "model": "claude-x", "usage": {"input_tokens": 10}
            }}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_start",
            json!({"type": "content_block_start", "index": 0,
                   "content_block": {"type": "text", "text": ""}}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_delta",
            json!({"type": "content_block_delta", "index": 0,
                   "delta": {"type": "text_delta", "text": "你好"}}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_delta",
            json!({"type": "content_block_delta", "index": 0,
                   "delta": {"type": "text_delta", "text": "世界"}}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        )),
        UpstreamStep::Bytes(sse(
            "message_delta",
            json!({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                   "usage": {"output_tokens": 7}}),
        )),
        UpstreamStep::Bytes(sse("message_stop", json!({"type": "message_stop"}))),
        UpstreamStep::Close,
    ]
}

// ─── 正常流 ──────────────────────────────────────────────────────────────────

/// 流式文本：事件顺序、序号连续、以 `response.completed` + `[DONE]` 收尾。
#[tokio::test]
async fn stream_text_produces_full_lifecycle_and_done() {
    let (addr, _log, _handle) = tcp_upstream(text_stream_steps()).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let (status, text, request_id) =
        post_stream(&gw, r#"{"model":"gpt-5","input":"hi","stream":true}"#).await;
    assert_eq!(status, 200, "text={text}");
    assert!(request_id.is_some(), "流式响应也要带 x-request-id");
    assert_official_response_frames(&text);

    assert_eq!(
        event_types(&text),
        vec![
            "response.created",
            "response.in_progress",
            "response.output_item.added",
            "response.content_part.added",
            "response.output_text.delta",
            "response.output_text.delta",
            "response.output_text.done",
            "response.content_part.done",
            "response.output_item.done",
            "response.completed",
        ]
    );
    // 序号从 1 起连续，无断号无重复。
    let numbers = sequence_numbers(&text);
    assert_eq!(
        numbers,
        (1..=numbers.len() as u64).collect::<Vec<_>>(),
        "序号必须从 1 起连续"
    );
    // 收尾：`[DONE]` 不带 event 行、不占序号。
    let all = frames(&text);
    let last = all.last().expect("有帧");
    assert!(last.event.is_none(), "结束标记不带 event 行");
    assert_eq!(last.data, "[DONE]");

    // 正文与用量在终止事件里。
    let completed = first_payload(&text, "response.completed");
    assert_eq!(completed["response"]["status"], json!("completed"));
    assert_eq!(completed["response"]["output"][0]["type"], json!("message"));
    assert_eq!(
        completed["response"]["output"][0]["content"][0]["text"],
        json!("你好世界")
    );
    assert_eq!(completed["response"]["usage"]["input_tokens"], json!(10));
    assert_eq!(completed["response"]["usage"]["output_tokens"], json!(7));
    assert_eq!(
        completed["response"]["id"],
        json!("msg_s"),
        "id 用上游 id 原样"
    );
}

/// `ping` 不产事件、不占序号。
#[tokio::test]
async fn ping_produces_no_event_and_consumes_no_sequence_number() {
    let mut steps = vec![
        sse_headers(),
        UpstreamStep::Bytes(sse("ping", json!({"type": "ping"}))),
    ];
    steps.extend(text_stream_steps().into_iter().skip(1));
    let (addr, _log, _handle) = tcp_upstream(steps).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let (status, text, _) =
        post_stream(&gw, r#"{"model":"gpt-5","input":"hi","stream":true}"#).await;
    assert_eq!(status, 200);
    let types = event_types(&text);
    assert_eq!(types.len(), 10, "ping 不该产事件：{types:?}");
    let numbers = sequence_numbers(&text);
    assert_eq!(numbers, (1..=numbers.len() as u64).collect::<Vec<_>>());
}

/// 工具增量：可拼成合法 JSON；done 的 arguments 与拼接结果一致。
#[tokio::test]
async fn stream_tool_arguments_concatenate_into_valid_json() {
    let steps = vec![
        sse_headers(),
        UpstreamStep::Bytes(sse(
            "message_start",
            json!({"type": "message_start", "message": {"id": "msg_t", "model": "claude-x"}}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_start",
            json!({"type": "content_block_start", "index": 0,
                   "content_block": {"type": "tool_use", "id": "toolu_1",
                                     "name": "get_weather", "input": {}}}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_delta",
            json!({"type": "content_block_delta", "index": 0,
                   "delta": {"type": "input_json_delta", "partial_json": "{\"city\":\""}}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_delta",
            json!({"type": "content_block_delta", "index": 0,
                   "delta": {"type": "input_json_delta", "partial_json": "北京\"}"}}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        )),
        UpstreamStep::Bytes(sse(
            "message_delta",
            json!({"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
        )),
        UpstreamStep::Bytes(sse("message_stop", json!({"type": "message_stop"}))),
        UpstreamStep::Close,
    ];
    let (addr, _log, _handle) = tcp_upstream(steps).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let (status, text, _) =
        post_stream(&gw, r#"{"model":"gpt-5","input":"hi","stream":true}"#).await;
    assert_eq!(status, 200, "text={text}");
    assert_official_response_frames(&text);

    let added = first_payload(&text, "response.output_item.added");
    assert_eq!(added["item"]["type"], json!("function_call"));
    assert_eq!(added["item"]["id"], json!("toolu_1"));
    assert_eq!(added["item"]["call_id"], json!("toolu_1"));
    assert_eq!(added["item"]["arguments"], json!(""), "首帧参数是空串");

    let concatenated: String = frames(&text)
        .iter()
        .filter(|frame| frame.event.as_deref() == Some("response.function_call_arguments.delta"))
        .map(|frame| {
            serde_json::from_str::<Value>(&frame.data).expect("JSON")["delta"]
                .as_str()
                .expect("增量是字符串")
                .to_string()
        })
        .collect();
    assert_eq!(concatenated, "{\"city\":\"北京\"}");
    let parsed: Value = serde_json::from_str(&concatenated).expect("拼起来是合法 JSON");
    assert_eq!(parsed["city"], json!("北京"));

    let done = first_payload(&text, "response.function_call_arguments.done");
    assert_eq!(done["arguments"], json!(concatenated));

    // 完成态 item 与非流式同形。
    let item_done = first_payload(&text, "response.output_item.done");
    assert_eq!(item_done["item"]["type"], json!("function_call"));
    assert_eq!(item_done["item"]["status"], json!("completed"));
    assert_eq!(item_done["item"]["arguments"], json!(concatenated));
}

/// 完整流式往返：首轮流式工具调用（官方 `response.*` 事件名）→ 回传函数调用输出
/// → 次轮流式最终文本；两轮调用编号一致、事件顺序与终止正确。
///
/// 官方 `response.*` 前缀由 #294 修复后生效；#294 未合入 main 前，本用例在事件名
/// 断言处预期失败。
#[tokio::test]
async fn stream_tool_roundtrip_uses_official_event_names_and_completes() {
    let (up, base) = mock_upstream().await;
    let tool_stream = [
        sse(
            "message_start",
            json!({"type": "message_start", "message": {"id": "msg_t", "model": "claude-x"}}),
        ),
        sse(
            "content_block_start",
            json!({"type": "content_block_start", "index": 0,
                   "content_block": {"type": "tool_use", "id": "toolu_1",
                                     "name": "get_weather", "input": {}}}),
        ),
        sse(
            "content_block_delta",
            json!({"type": "content_block_delta", "index": 0,
                   "delta": {"type": "input_json_delta", "partial_json": "{\"city\":\""}}),
        ),
        sse(
            "content_block_delta",
            json!({"type": "content_block_delta", "index": 0,
                   "delta": {"type": "input_json_delta", "partial_json": "北京\"}"}}),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ),
        sse(
            "message_delta",
            json!({"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
        ),
        sse("message_stop", json!({"type": "message_stop"})),
    ]
    .concat();
    let text_stream = [
        sse(
            "message_start",
            json!({"type": "message_start", "message": {
                "id": "msg_fin", "model": "claude-x",
                "usage": {"input_tokens": 14}
            }}),
        ),
        sse(
            "content_block_start",
            json!({"type": "content_block_start", "index": 0,
                   "content_block": {"type": "text", "text": ""}}),
        ),
        sse(
            "content_block_delta",
            json!({"type": "content_block_delta", "index": 0,
                   "delta": {"type": "text_delta", "text": "北京晴 "}}),
        ),
        sse(
            "content_block_delta",
            json!({"type": "content_block_delta", "index": 0,
                   "delta": {"type": "text_delta", "text": "25 度"}}),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ),
        sse(
            "message_delta",
            json!({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                   "usage": {"output_tokens": 5}}),
        ),
        sse("message_stop", json!({"type": "message_stop"})),
    ]
    .concat();

    // 次轮请求带 `tool_result`：优先返回最终文本流；首轮返回工具调用流。
    Mock::given(method("POST"))
        .and(body_string_contains("\"type\":\"tool_result\""))
        .respond_with(ResponseTemplate::new(200).set_body_raw(text_stream, "text/event-stream"))
        .with_priority(1)
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(tool_stream, "text/event-stream"))
        .with_priority(2)
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let tools = json!([{
        "type": "function",
        "name": "get_weather",
        "description": "查天气",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}
    }]);
    // ① 首轮：流式工具调用。
    let first_body =
        json!({"model": "gpt-5", "input": "北京天气", "tools": tools, "stream": true}).to_string();
    let (status, first_stream, _) = post_stream(&gw, &first_body).await;
    assert_eq!(status, 200, "first_stream={first_stream}");

    assert_eq!(
        event_types(&first_stream),
        vec![
            "response.created",
            "response.in_progress",
            "response.output_item.added",
            "response.function_call_arguments.delta",
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
            "response.output_item.done",
            "response.completed",
        ],
        "首轮工具流事件序列: {first_stream}"
    );
    assert_official_event_names(&first_stream);
    let numbers = sequence_numbers(&first_stream);
    assert_eq!(
        numbers,
        (1..=numbers.len() as u64).collect::<Vec<_>>(),
        "序号从 1 起连续"
    );
    let last = frames(&first_stream).pop().expect("有帧");
    assert!(last.event.is_none());
    assert_eq!(last.data, "[DONE]");

    let added = first_payload(&first_stream, "response.output_item.added");
    assert_eq!(added["item"]["type"], json!("function_call"));
    let call_id = added["item"]["call_id"]
        .as_str()
        .expect("function_call 带 call_id")
        .to_string();
    assert_eq!(call_id, "toolu_1");
    assert_eq!(added["item"]["name"], json!("get_weather"));
    let arguments: String = frames(&first_stream)
        .iter()
        .filter(|frame| frame.event.as_deref() == Some("response.function_call_arguments.delta"))
        .map(|frame| {
            serde_json::from_str::<Value>(&frame.data).expect("JSON")["delta"]
                .as_str()
                .expect("增量是字符串")
                .to_string()
        })
        .collect();
    assert_eq!(arguments, "{\"city\":\"北京\"}");
    let parsed: Value = serde_json::from_str(&arguments).expect("拼接后是合法 JSON");
    assert_eq!(parsed, json!({"city": "北京"}));
    let done = first_payload(&first_stream, "response.function_call_arguments.done");
    assert_eq!(done["arguments"], json!(arguments));
    let item_done = first_payload(&first_stream, "response.output_item.done");
    assert_eq!(item_done["item"]["type"], json!("function_call"));
    assert_eq!(item_done["item"]["status"], json!("completed"));
    assert_eq!(item_done["item"]["arguments"], json!(arguments));

    // ② 次轮：回传函数调用输出，流式拿到最终文本回答。
    let second_body = json!({
        "model": "gpt-5",
        "stream": true,
        "input": [
            {"role": "user", "content": "北京天气"},
            {
                "type": "function_call",
                "call_id": call_id,
                "name": "get_weather",
                "arguments": arguments
            },
            {"type": "function_call_output", "call_id": call_id, "output": "晴 25 度"}
        ],
        "tools": tools
    })
    .to_string();
    let (status, second_stream, _) = post_stream(&gw, &second_body).await;
    assert_eq!(status, 200, "second_stream={second_stream}");

    assert_eq!(
        event_types(&second_stream),
        vec![
            "response.created",
            "response.in_progress",
            "response.output_item.added",
            "response.content_part.added",
            "response.output_text.delta",
            "response.output_text.delta",
            "response.output_text.done",
            "response.content_part.done",
            "response.output_item.done",
            "response.completed",
        ],
        "次轮文本流事件序列: {second_stream}"
    );
    assert_official_event_names(&second_stream);
    let numbers = sequence_numbers(&second_stream);
    assert_eq!(
        numbers,
        (1..=numbers.len() as u64).collect::<Vec<_>>(),
        "序号从 1 起连续"
    );
    let last = frames(&second_stream).pop().expect("有帧");
    assert_eq!(last.data, "[DONE]");

    let second_text: String = frames(&second_stream)
        .iter()
        .filter(|frame| frame.event.as_deref() == Some("response.output_text.delta"))
        .map(|frame| {
            serde_json::from_str::<Value>(&frame.data).expect("JSON")["delta"]
                .as_str()
                .expect("增量是字符串")
                .to_string()
        })
        .collect();
    assert_eq!(second_text, "北京晴 25 度");
    let completed = first_payload(&second_stream, "response.completed");
    assert_eq!(completed["response"]["status"], json!("completed"));
    assert_eq!(completed["response"]["output"][0]["type"], json!("message"));
    assert_eq!(
        completed["response"]["output"][0]["content"][0]["text"],
        json!("北京晴 25 度")
    );

    // 上游两轮请求记录：工具定义与 tool_result 调用编号一致。
    let received = up.received_requests().await.expect("received requests");
    assert_eq!(received.len(), 2, "两轮各一次上游请求");
    let first_upstream: Value =
        serde_json::from_slice(&received[0].body).expect("首轮上游请求体是 JSON");
    assert_eq!(first_upstream["tools"][0]["name"], json!("get_weather"));
    assert_eq!(
        first_upstream["tools"][0]["input_schema"]["properties"]["city"]["type"],
        json!("string")
    );
    let second_upstream: Value =
        serde_json::from_slice(&received[1].body).expect("次轮上游请求体是 JSON");
    let blocks: Vec<Value> = second_upstream["messages"]
        .as_array()
        .expect("messages")
        .iter()
        .flat_map(|m| m["content"].as_array().cloned().unwrap_or_default())
        .collect();
    let tool_use = blocks
        .iter()
        .find(|b| b["type"] == json!("tool_use"))
        .expect("上游收到 tool_use");
    assert_eq!(tool_use["id"], json!(call_id), "往返调用编号一致");
    assert_eq!(tool_use["input"], json!({"city": "北京"}));
    let tool_result = blocks
        .iter()
        .find(|b| b["type"] == json!("tool_result"))
        .expect("上游收到 tool_result");
    assert_eq!(tool_result["tool_use_id"], json!(call_id));
    assert_eq!(tool_result["content"], json!("晴 25 度"));
}

// ─── 终止纪律 ────────────────────────────────────────────────────────────────

/// 提前 EOF（没有 `message_stop`）：写一帧 `response.failed`，不补 `[DONE]`。
#[tokio::test]
async fn early_eof_writes_response_failed_without_done() {
    let steps = vec![
        sse_headers(),
        UpstreamStep::Bytes(sse(
            "message_start",
            json!({"type": "message_start", "message": {"id": "msg_e", "model": "claude-x"}}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_start",
            json!({"type": "content_block_start", "index": 0,
                   "content_block": {"type": "text", "text": ""}}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_delta",
            json!({"type": "content_block_delta", "index": 0,
                   "delta": {"type": "text_delta", "text": "半句"}}),
        )),
        // 没有 content_block_stop / message_stop，直接关连接。
        UpstreamStep::Close,
    ];
    let (addr, _log, _handle) = tcp_upstream(steps).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let (status, text, _) =
        post_stream(&gw, r#"{"model":"gpt-5","input":"hi","stream":true}"#).await;
    assert_eq!(status, 200, "响应头早已发出，状态码仍是 200：{text}");
    assert_official_response_frames(&text);

    let types = event_types(&text);
    assert_eq!(
        types.last().map(String::as_str),
        Some("response.failed"),
        "截断必须以失败事件收尾：{types:?}"
    );
    assert_eq!(
        types.iter().filter(|t| *t == "response.failed").count(),
        1,
        "失败帧只有一帧：{types:?}"
    );
    assert!(
        !types.iter().any(|t| t == "response.completed"),
        "不许补造成功事件：{types:?}"
    );
    assert!(!text.contains("[DONE]"), "失败路径不补 [DONE]：{text}");

    let failed = first_payload(&text, "response.failed");
    assert_eq!(failed["response"]["status"], json!("failed"));
    assert_eq!(
        failed["response"]["error"]["code"],
        json!("stream_truncated")
    );

    // 序号在失败帧上继续连续。
    let numbers = sequence_numbers(&text);
    assert_eq!(numbers, (1..=numbers.len() as u64).collect::<Vec<_>>());
}

/// 上游 `error` 事件：一帧 `response.failed`，不补 `[DONE]`，message 原文保留但 URL 遮蔽。
#[tokio::test]
async fn upstream_error_event_writes_response_failed() {
    let steps = vec![
        sse_headers(),
        UpstreamStep::Bytes(sse(
            "message_start",
            json!({"type": "message_start", "message": {"id": "msg_x", "model": "claude-x"}}),
        )),
        UpstreamStep::Bytes(sse(
            "error",
            json!({"type": "error", "error": {
                "type": "overloaded_error",
                "message": "boom at https://api.example.com/v1/messages?key=abc"
            }}),
        )),
        UpstreamStep::Close,
    ];
    let (addr, _log, _handle) = tcp_upstream(steps).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let (status, text, _) =
        post_stream(&gw, r#"{"model":"gpt-5","input":"hi","stream":true}"#).await;
    assert_eq!(status, 200, "text={text}");
    assert_official_response_frames(&text);

    let types = event_types(&text);
    assert_eq!(types.iter().filter(|t| *t == "response.failed").count(), 1);
    assert!(!types.iter().any(|t| t == "response.completed"));
    assert!(!text.contains("[DONE]"));

    let failed = first_payload(&text, "response.failed");
    let message = failed["response"]["error"]["message"]
        .as_str()
        .expect("message 是字符串");
    assert!(
        !message.contains("api.example.com"),
        "URL 必须遮蔽：{message}"
    );
    assert!(message.contains("[redacted-url]"));
    assert!(message.contains("boom at"), "message 原文保留：{message}");
}

/// 客户端中途断连：流的观测结局记为客户端断连，且只收尾一次。
#[tokio::test]
async fn client_disconnect_is_recorded_as_client_disconnected() {
    // 上游先给两个事件，然后长时间等待——客户端在此期间断开。
    let steps = vec![
        sse_headers(),
        UpstreamStep::Bytes(sse(
            "message_start",
            json!({"type": "message_start", "message": {"id": "msg_d", "model": "claude-x"}}),
        )),
        UpstreamStep::Bytes(sse(
            "content_block_start",
            json!({"type": "content_block_start", "index": 0,
                   "content_block": {"type": "text", "text": ""}}),
        )),
        UpstreamStep::Sleep(Duration::from_secs(5)),
        UpstreamStep::Bytes(sse("message_stop", json!({"type": "message_stop"}))),
        UpstreamStep::Close,
    ];
    let (addr, _log, _handle) = tcp_upstream(steps).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    // 收下第一块就丢掉响应体。
    let resp = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(r#"{"model":"gpt-5","input":"hi","stream":true}"#.to_string())
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status().as_u16(), 200);
    drop(resp);

    // 等收尾把观测行写出来。
    let mut saw = None;
    for _ in 0..40 {
        tokio::time::sleep(Duration::from_millis(100)).await;
        let log = read_log(&gw).await;
        if let Some(row) = common::observations(&log)
            .into_iter()
            .find(|row| row["fields"]["path"] == json!("/v1/responses"))
        {
            saw = Some(row);
            break;
        }
    }
    let row = saw.expect("断连也必须落一条观测行（恰好收尾一次）");
    assert_eq!(row["fields"]["stream"], json!(true));
    assert_eq!(
        row["fields"]["outcome"],
        json!("ClientDisconnected"),
        "客户端断连不能记成上游失败：{row}"
    );
}

// ─── 分流：流式请求但上游回 JSON / 上游错误状态 ──────────────────────────────

/// 客户端要流式，但上游回的是 JSON：按非流式收集后返回 `response` 对象。
#[tokio::test]
async fn stream_request_with_json_upstream_is_collected_as_non_stream() {
    let body = r#"{"id":"msg_j","type":"message","model":"claude-x","content":[{"type":"text","text":"一次性"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":2}}"#;
    let steps = vec![
        UpstreamStep::Headers {
            status: "200 OK",
            content_type: "application/json",
            content_length: Some(body.len()),
        },
        UpstreamStep::Bytes(body.as_bytes().to_vec()),
        UpstreamStep::Close,
    ];
    let (addr, _log, _handle) = tcp_upstream(steps).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let resp = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(r#"{"model":"gpt-5","input":"hi","stream":true}"#.to_string())
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status().as_u16(), 200);
    assert_eq!(
        resp.headers()
            .get("content-type")
            .and_then(|v| v.to_str().ok()),
        Some("application/json"),
        "上游回 JSON 时不开始 SSE 流"
    );
    let text = resp.text().await.unwrap_or_default();
    let v: Value = serde_json::from_str(&text).expect("响应是 JSON");
    assert_eq!(v["object"], json!("response"));
    assert_eq!(v["output"][0]["content"][0]["text"], json!("一次性"));
    assert!(!text.contains("event:"), "不该出现 SSE 帧");
}

/// 上游在第一帧之前就返回错误状态：客户端拿到 OpenAI 错误信封，不开始 SSE 流。
#[tokio::test]
async fn upstream_error_status_before_first_frame_does_not_start_sse() {
    let body = json!({
        "type": "error",
        "error": {"type": "invalid_request_error", "message": "bad upstream request"}
    })
    .to_string();
    let steps = vec![
        UpstreamStep::Headers {
            status: "400 Bad Request",
            content_type: "application/json",
            content_length: Some(body.len()),
        },
        UpstreamStep::Bytes(body.as_bytes().to_vec()),
        UpstreamStep::Close,
    ];
    let (addr, _log, _handle) = tcp_upstream(steps).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let (status, text, request_id) =
        post_stream(&gw, r#"{"model":"gpt-5","input":"hi","stream":true}"#).await;
    assert_eq!(status, 400, "保留上游状态码；text={text}");
    assert!(request_id.is_some(), "必须带 x-request-id");
    let v = assert_openai_error(&text);
    assert_eq!(v["error"]["type"], json!("invalid_request_error"));
    assert_eq!(v["error"]["message"], json!("bad upstream request"));
    assert!(!text.contains("event:"), "不许开始 SSE 流");
}
