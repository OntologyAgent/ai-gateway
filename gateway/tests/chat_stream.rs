//! WP06 黑盒验收（T026）：OpenAI Chat Completions 入口的**流式**矩阵。
//!
//! 覆盖：首字节在流结束前到达（不整体缓冲）/ chunk 顺序 + `[DONE]` 收尾 /
//! 上游事件被拆成任意分片仍能重组 / `ping` 与注释行不产 chunk /
//! 流式工具增量拼成合法 JSON / `include_usage` 真假 / 提前 EOF 不补造 /
//! 客户端断连取消上游流 / 日志零泄露 / 流中途上游 `error` 事件与传输错误
//! 各只发**一帧** OpenAI 错误信封（spec 第 27 条）。
//!
//! 假上游用自建 TCP（`common::tcp_upstream`）：wiremock 发不出「分片 + 停顿」的时序，
//! 而「不整体缓冲」「客户端断连取消上游」这两条只能用时序证明。
mod common;

use std::time::Duration;

use common::{
    chat_client, mock_upstream, observations, read_log, spawn_chat_gateway, tcp_upstream,
    usage_facts, UpstreamStep,
};
use serde_json::{json, Value};
use wiremock::{
    matchers::{body_string_contains, method},
    Mock, ResponseTemplate,
};

/// 客户端请求体（流式）。
const STREAM_BODY: &str =
    r#"{"model":"deepseek-chat","stream":true,"messages":[{"role":"user","content":"hi"}]}"#;

// ─── 上游 SSE 夹具 ───────────────────────────────────────────────────────────

/// 一条上游 SSE 事件。
fn sse(event: &str, data: &str) -> Vec<u8> {
    format!("event: {event}\ndata: {data}\n\n").into_bytes()
}

/// 上游的 `message_start`（带 id / model / 输入用量）。
fn message_start() -> Vec<u8> {
    sse(
        "message_start",
        r#"{"type":"message_start","message":{"id":"msg_123","type":"message","role":"assistant","model":"deepseek-chat","content":[],"usage":{"input_tokens":10,"output_tokens":1}}}"#,
    )
}

/// 上游的文本流（`message_start` 到 `message_stop`）。
fn upstream_text_stream() -> Vec<u8> {
    let mut out = Vec::new();
    out.extend(message_start());
    out.extend(sse(
        "content_block_start",
        r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
    ));
    out.extend(sse(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你好 🌍"}}"#,
    ));
    out.extend(sse(
        "content_block_stop",
        r#"{"type":"content_block_stop","index":0}"#,
    ));
    out.extend(sse(
        "message_delta",
        r#"{"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":7}}"#,
    ));
    out.extend(sse("message_stop", r#"{"type":"message_stop"}"#));
    out
}

/// 上游的文本流尾部（不含 `message_start`）：用于「先发头、再停顿」的时序。
fn upstream_text_stream_tail() -> Vec<u8> {
    let mut out = Vec::new();
    out.extend(sse(
        "content_block_start",
        r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
    ));
    out.extend(sse(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你好 🌍"}}"#,
    ));
    out.extend(sse(
        "content_block_stop",
        r#"{"type":"content_block_stop","index":0}"#,
    ));
    out.extend(sse(
        "message_delta",
        r#"{"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":7}}"#,
    ));
    out.extend(sse("message_stop", r#"{"type":"message_stop"}"#));
    out
}

// ─── 下游帧工具 ─────────────────────────────────────────────────────────────

/// 把 SSE 响应体拆成帧（每帧是 `data: …`）。
fn sse_frames(body: &str) -> Vec<String> {
    body.split("\n\n")
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .collect()
}

/// 帧的 `data:` 载荷（`[DONE]` 返回 `None`）。
fn frame_payload(frame: &str) -> Option<Value> {
    let rest = frame.strip_prefix("data: ")?;
    if rest == "[DONE]" {
        return None;
    }
    serde_json::from_str(rest).ok()
}

/// 帧载荷（去掉 `created`——它是网关当前时间，两次运行可能差一秒）。
fn frame_payloads(frames: &[String]) -> Vec<Value> {
    frames
        .iter()
        .filter_map(|f| frame_payload(f))
        .map(|mut v| {
            if let Some(obj) = v.as_object_mut() {
                obj.remove("created");
            }
            v
        })
        .collect()
}

/// 带非空 `finish_reason` 的终止 chunk。
fn terminal_chunks(frames: &[String]) -> Vec<String> {
    frames
        .iter()
        .filter(|f| {
            frame_payload(f)
                .and_then(|v| v["choices"].as_array().cloned())
                .map(|choices| {
                    choices.iter().any(|c| {
                        c.get("finish_reason")
                            .map(|r| !r.is_null())
                            .unwrap_or(false)
                    })
                })
                .unwrap_or(false)
        })
        .cloned()
        .collect()
}

/// 错误帧（`data: {"error":…}`）。
fn error_frames(frames: &[String]) -> Vec<String> {
    frames
        .iter()
        .filter(|f| f.starts_with("data: {\"error\""))
        .cloned()
        .collect()
}

/// 发一个流式请求并收完整条流，返回 (状态码, 响应体, x-request-id)。
async fn post_stream(gw: &common::TestGateway, body: &str) -> (u16, String, Option<String>) {
    let resp = chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {}", common::CHAT_KEY))
        .header("content-type", "application/json")
        .body(body.to_string())
        .send()
        .await
        .expect("send stream request");
    let status = resp.status().as_u16();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .map(|v| v.to_str().unwrap_or_default().to_string());
    let text = resp.text().await.unwrap_or_default();
    (status, text, request_id)
}

/// 起一个 SSE 假上游（一次写完整条流）。
async fn sse_upstream(body: Vec<u8>) -> std::net::SocketAddr {
    let (addr, _log, _h) = tcp_upstream(vec![
        UpstreamStep::Headers {
            status: "200 OK",
            content_type: "text/event-stream",
            content_length: None,
        },
        UpstreamStep::Bytes(body),
        UpstreamStep::Close,
    ])
    .await;
    addr
}

// ─── 首字节时机 ──────────────────────────────────────────────────────────────

/// 上游还在流的时候，客户端就已经收到首字节（网关不得整体缓冲）。
#[tokio::test]
async fn first_chunk_arrives_before_upstream_stream_ends() {
    let (addr, _log, _h) = tcp_upstream(vec![
        UpstreamStep::Headers {
            status: "200 OK",
            content_type: "text/event-stream",
            content_length: None,
        },
        UpstreamStep::Bytes(message_start()),
        // 上游在这里停 4 秒——客户端必须在此之前就拿到首字节。
        UpstreamStep::Sleep(Duration::from_secs(4)),
        UpstreamStep::Bytes(upstream_text_stream_tail()),
        UpstreamStep::Close,
    ])
    .await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let mut resp = chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {}", common::CHAT_KEY))
        .header("content-type", "application/json")
        .body(STREAM_BODY)
        .send()
        .await
        .expect("send stream request");
    assert_eq!(resp.status().as_u16(), 200);
    assert_eq!(
        resp.headers()
            .get("content-type")
            .map(|v| v.to_str().unwrap()),
        Some("text/event-stream")
    );

    // 上游还要再睡 4 秒：首字节必须在 2 秒内到达，否则就是整体缓冲。
    let first = tokio::time::timeout(Duration::from_secs(2), resp.chunk())
        .await
        .expect("上游还没结束，客户端就必须收到首字节（不得整体缓冲）")
        .expect("chunk 读取成功")
        .expect("必须有首字节");
    assert!(!first.is_empty(), "首字节不得为空");
    let first = String::from_utf8_lossy(&first).to_string();
    assert!(
        first.contains("chat.completion.chunk"),
        "首字节必须是一帧 chat.completion.chunk: {first}"
    );

    // 后面的流照常发完，并以 `[DONE]` 收尾。
    let mut rest = String::new();
    while let Some(chunk) = resp.chunk().await.unwrap() {
        rest.push_str(&String::from_utf8_lossy(&chunk));
    }
    let frames = sse_frames(&format!("{first}{rest}"));
    assert_eq!(frames.last().map(String::as_str), Some("data: [DONE]"));
}

// ─── chunk 顺序与收尾 ────────────────────────────────────────────────────────

/// chunk 顺序固定，末帧是 `[DONE]`；同一条流里所有 chunk 的 `created` 相同。
#[tokio::test]
async fn stream_chunks_are_in_order_and_end_with_done() {
    let addr = sse_upstream(upstream_text_stream()).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let (status, body, request_id) = post_stream(&gw, STREAM_BODY).await;
    assert_eq!(status, 200, "body={body}");
    assert!(request_id.is_some(), "流式响应必须带 x-request-id");
    let frames = sse_frames(&body);
    assert_eq!(
        frames.len(),
        4,
        "角色块 + 文本块 + 终止块 + [DONE]: {frames:?}"
    );
    assert_eq!(frames[3], "data: [DONE]");

    let first = frame_payload(&frames[0]).expect("第一帧是 JSON");
    assert_eq!(first["object"], json!("chat.completion.chunk"));
    assert_eq!(first["id"], json!("msg_123"), "id 用上游 id 原样");
    assert_eq!(first["model"], json!("deepseek-chat"));
    assert_eq!(first["choices"][0]["delta"]["role"], json!("assistant"));

    let second = frame_payload(&frames[1]).expect("第二帧是 JSON");
    assert_eq!(second["choices"][0]["delta"]["content"], json!("你好 🌍"));

    let third = frame_payload(&frames[2]).expect("第三帧是 JSON");
    assert_eq!(third["choices"][0]["finish_reason"], json!("stop"));

    // 同一条流里 created 取同一个值（每条流取一次，不每帧取当前时间）。
    let created: Vec<u64> = frames
        .iter()
        .filter_map(|f| frame_payload(f))
        .filter_map(|v| v["created"].as_u64())
        .collect();
    assert_eq!(created.len(), 3, "三个数据 chunk 都带 created: {frames:?}");
    assert!(
        created.windows(2).all(|w| w[0] == w[1]),
        "同一条流里 created 必须相同: {created:?}"
    );
}

// ─── 分片重组 ────────────────────────────────────────────────────────────────

/// 上游事件被拆成任意分片（含多字节 UTF-8 中间），下游结果与整块发送一致。
#[tokio::test]
async fn upstream_events_split_into_arbitrary_fragments_are_reassembled() {
    // 整块发送的基线。
    let whole_addr = sse_upstream(upstream_text_stream()).await;
    let (_db, gw_whole) = spawn_chat_gateway(&format!("http://{whole_addr}"), &[]).await;
    let (_status, whole_body, _) = post_stream(&gw_whole, STREAM_BODY).await;
    let whole = sse_frames(&whole_body);

    // 按 13 字节切：必然切在 JSON 中间，也会切在「你好 🌍」的多字节字符中间。
    let stream = upstream_text_stream();
    let mut script = vec![UpstreamStep::Headers {
        status: "200 OK",
        content_type: "text/event-stream",
        content_length: None,
    }];
    for chunk in stream.chunks(13) {
        script.push(UpstreamStep::Bytes(chunk.to_vec()));
        script.push(UpstreamStep::Sleep(Duration::from_millis(2)));
    }
    script.push(UpstreamStep::Close);
    let (addr, _log, _h) = tcp_upstream(script).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;
    let (_status, body, _) = post_stream(&gw, STREAM_BODY).await;
    let fragmented = sse_frames(&body);

    assert_eq!(
        fragmented.len(),
        whole.len(),
        "分片不得增删帧: {fragmented:?} vs {whole:?}"
    );
    assert_eq!(
        frame_payloads(&fragmented),
        frame_payloads(&whole),
        "分片不得改变任何一帧的内容"
    );
}

// ─── ping 与注释行 ──────────────────────────────────────────────────────────

/// `ping` 事件与注释行不产生下游 chunk，也不阻塞后续事件。
#[tokio::test]
async fn ping_events_produce_no_chunks() {
    let mut stream = Vec::new();
    stream.extend(message_start());
    stream.extend(sse("ping", r#"{"type":"ping"}"#));
    stream.extend(b": keep-alive\n\n".to_vec());
    stream.extend(sse("ping", r#"{"type":"ping"}"#));
    stream.extend(upstream_text_stream_tail());

    let addr = sse_upstream(stream).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;
    let (status, body, _) = post_stream(&gw, STREAM_BODY).await;
    assert_eq!(status, 200, "body={body}");

    let frames = sse_frames(&body);
    assert_eq!(
        frames.len(),
        4,
        "ping 不产 chunk，帧数与无 ping 时一致: {frames:?}"
    );
    assert_eq!(frames[3], "data: [DONE]");
    assert!(!body.contains("ping"), "ping 不得出现在下游流里: {body}");
    assert!(
        !body.contains("keep-alive"),
        "注释行不得出现在下游流里: {body}"
    );
}

// ─── 流式工具增量 ───────────────────────────────────────────────────────────

/// 流式工具调用：首块带 index / id / name，`arguments` 增量拼成合法 JSON。
#[tokio::test]
async fn streaming_tool_deltas_assemble_into_valid_json() {
    let mut stream = Vec::new();
    stream.extend(message_start());
    stream.extend(sse(
        "content_block_start",
        r#"{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_1","name":"get_weather","input":{}}}"#,
    ));
    stream.extend(sse(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"city\":"}}"#,
    ));
    stream.extend(sse(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"\"Beijing\"}"}}"#,
    ));
    stream.extend(sse(
        "content_block_stop",
        r#"{"type":"content_block_stop","index":0}"#,
    ));
    stream.extend(sse(
        "message_delta",
        r#"{"type":"message_delta","delta":{"stop_reason":"tool_use","stop_sequence":null},"usage":{"output_tokens":7}}"#,
    ));
    stream.extend(sse("message_stop", r#"{"type":"message_stop"}"#));

    let addr = sse_upstream(stream).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;
    let (status, body, _) = post_stream(&gw, STREAM_BODY).await;
    assert_eq!(status, 200, "body={body}");

    let frames = sse_frames(&body);
    let payloads = frame_payloads(&frames);

    // 首块：index / id / type / name 齐全，arguments 是空串（不是 "{}"）。
    let tool_first = payloads
        .iter()
        .find(|v| {
            !v["choices"][0]["delta"]["tool_calls"]
                .as_array()
                .unwrap_or(&vec![])
                .is_empty()
        })
        .expect("有工具增量块");
    let call = &tool_first["choices"][0]["delta"]["tool_calls"][0];
    assert_eq!(call["index"], json!(0), "工具序号稠密，从 0 开始");
    assert_eq!(call["id"], json!("toolu_1"));
    assert_eq!(call["type"], json!("function"));
    assert_eq!(call["function"]["name"], json!("get_weather"));
    assert_eq!(
        call["function"]["arguments"],
        json!(""),
        "工具首块的 arguments 必须是空串，不能是 JSON 空对象（否则客户端会拼出两段 JSON）"
    );

    // 所有 arguments 增量拼起来必须是合法 JSON。
    let mut arguments = String::new();
    for payload in &payloads {
        if let Some(calls) = payload["choices"][0]["delta"]["tool_calls"].as_array() {
            for call in calls {
                if let Some(part) = call["function"]["arguments"].as_str() {
                    arguments.push_str(part);
                }
            }
        }
    }
    assert_eq!(arguments, "{\"city\":\"Beijing\"}");
    let parsed: Value =
        serde_json::from_str(&arguments).expect("拼出来的 arguments 必须是合法 JSON");
    assert_eq!(parsed, json!({"city": "Beijing"}));

    // 终止块的 finish_reason 是 tool_calls。
    let terminal = terminal_chunks(&frames);
    assert_eq!(terminal.len(), 1, "有且只有一个终止块: {frames:?}");
    let terminal = frame_payload(&terminal[0]).expect("终止块是 JSON");
    assert_eq!(terminal["choices"][0]["finish_reason"], json!("tool_calls"));
}

// ─── 流式工具调用往返 ────────────────────────────────────────────────────────

/// 流式工具调用往返：首轮流式工具增量拼接成合法调用，次轮回传 `role: "tool"`
/// 后流式输出最终文本；两轮事件顺序、终止原因与调用编号一致。
#[tokio::test]
async fn streaming_tool_call_roundtrip_completes_with_final_text_stream() {
    let (up, base) = mock_upstream().await;
    let tool_stream = [
        message_start(),
        sse(
            "content_block_start",
            r#"{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_rt","name":"get_weather","input":{}}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"city\":"}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"\"Beijing\"}"}}"#,
        ),
        sse(
            "content_block_stop",
            r#"{"type":"content_block_stop","index":0}"#,
        ),
        sse(
            "message_delta",
            r#"{"type":"message_delta","delta":{"stop_reason":"tool_use","stop_sequence":null},"usage":{"output_tokens":4}}"#,
        ),
        sse("message_stop", r#"{"type":"message_stop"}"#),
    ]
    .concat();
    let mut text_stream = Vec::new();
    text_stream.extend(sse(
        "message_start",
        r#"{"type":"message_start","message":{"id":"msg_fin","type":"message","role":"assistant","model":"deepseek-chat","content":[],"usage":{"input_tokens":12,"output_tokens":1}}}"#,
    ));
    text_stream.extend(sse(
        "content_block_start",
        r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
    ));
    text_stream.extend(sse(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"北京晴 25 度"}}"#,
    ));
    text_stream.extend(sse(
        "content_block_stop",
        r#"{"type":"content_block_stop","index":0}"#,
    ));
    text_stream.extend(sse(
        "message_delta",
        r#"{"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":8}}"#,
    ));
    text_stream.extend(sse("message_stop", r#"{"type":"message_stop"}"#));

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

    let tools = r#"[{"type":"function","function":{"name":"get_weather","description":"查天气","parameters":{"type":"object","properties":{"city":{"type":"string"}}}}}]"#;
    // ① 首轮：流式工具调用增量。
    let first_body = format!(
        r#"{{"model":"deepseek-chat","stream":true,"messages":[{{"role":"user","content":"北京天气"}}],"tools":{tools}}}"#
    );
    let (status, first_resp, _) = post_stream(&gw, &first_body).await;
    assert_eq!(status, 200, "body={first_resp}");
    let first_frames = sse_frames(&first_resp);
    assert_eq!(
        first_frames.last().map(String::as_str),
        Some("data: [DONE]"),
        "首轮流以 [DONE] 收尾: {first_frames:?}"
    );
    let first_payloads = frame_payloads(&first_frames);
    let tool_first = first_payloads
        .iter()
        .find(|v| {
            !v["choices"][0]["delta"]["tool_calls"]
                .as_array()
                .unwrap_or(&vec![])
                .is_empty()
        })
        .expect("首轮有工具增量块");
    let first_call = &tool_first["choices"][0]["delta"]["tool_calls"][0];
    assert_eq!(first_call["index"], json!(0));
    let call_id = first_call["id"].as_str().expect("工具增量带调用编号");
    assert_eq!(call_id, "toolu_rt");
    assert_eq!(first_call["type"], json!("function"));
    assert_eq!(first_call["function"]["name"], json!("get_weather"));
    assert_eq!(first_call["function"]["arguments"], json!(""));
    let mut first_args = String::new();
    for payload in &first_payloads {
        if let Some(calls) = payload["choices"][0]["delta"]["tool_calls"].as_array() {
            for call in calls {
                if let Some(part) = call["function"]["arguments"].as_str() {
                    first_args.push_str(part);
                }
            }
        }
    }
    assert_eq!(first_args, "{\"city\":\"Beijing\"}");
    let parsed: Value = serde_json::from_str(&first_args).expect("流式工具参数拼接后是合法 JSON");
    assert_eq!(parsed, json!({"city": "Beijing"}));
    let first_terminal = terminal_chunks(&first_frames);
    assert_eq!(first_terminal.len(), 1, "首轮有且只有一个终止块");
    assert_eq!(
        frame_payload(&first_terminal[0]).unwrap()["choices"][0]["finish_reason"],
        json!("tool_calls")
    );

    // ② 次轮：携带首轮调用编号回传工具结果，流式拿到最终文本。
    let second_body = json!({
        "model": "deepseek-chat",
        "stream": true,
        "messages": [
            {"role": "user", "content": "北京天气"},
            {
                "role": "assistant",
                "content": null,
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": first_args}
                }]
            },
            {"role": "tool", "tool_call_id": call_id, "content": "晴 25 度"}
        ],
        "tools": serde_json::from_str::<Value>(tools).unwrap()
    })
    .to_string();
    let (status, second_resp, _) = post_stream(&gw, &second_body).await;
    assert_eq!(status, 200, "body={second_resp}");
    let second_frames = sse_frames(&second_resp);
    assert_eq!(
        second_frames.last().map(String::as_str),
        Some("data: [DONE]"),
        "次轮流以 [DONE] 收尾: {second_frames:?}"
    );
    let second_payloads = frame_payloads(&second_frames);
    let mut final_text = String::new();
    let mut saw_tool_delta = false;
    for payload in &second_payloads {
        if let Some(calls) = payload["choices"][0]["delta"]["tool_calls"].as_array() {
            if !calls.is_empty() {
                saw_tool_delta = true;
            }
        }
        if let Some(part) = payload["choices"][0]["delta"]["content"].as_str() {
            final_text.push_str(part);
        }
    }
    assert_eq!(final_text, "北京晴 25 度", "流式文本拼接即最终回答");
    assert!(!saw_tool_delta, "最终回答流不再产生工具调用增量");
    let second_terminal = terminal_chunks(&second_frames);
    assert_eq!(second_terminal.len(), 1, "次轮有且只有一个终止块");
    assert_eq!(
        frame_payload(&second_terminal[0]).unwrap()["choices"][0]["finish_reason"],
        json!("stop")
    );

    // 上游两轮请求记录：工具定义与 tool_use / tool_result 映射。
    let received = up.received_requests().await.unwrap();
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
    let messages = second_upstream["messages"].as_array().expect("messages");
    let tool_use = messages[1]["content"]
        .as_array()
        .and_then(|blocks| blocks.iter().find(|b| b["type"] == json!("tool_use")))
        .expect("上游收到 tool_use");
    assert_eq!(tool_use["id"], json!(call_id), "往返调用编号一致");
    assert_eq!(tool_use["input"], json!({"city": "Beijing"}));
    let tool_result = messages[2]["content"]
        .as_array()
        .and_then(|blocks| blocks.iter().find(|b| b["type"] == json!("tool_result")))
        .expect("上游收到 tool_result");
    assert_eq!(tool_result["tool_use_id"], json!(call_id));
    assert_eq!(tool_result["content"], json!("晴 25 度"));
}

// ─── include_usage ──────────────────────────────────────────────────────────

/// `stream_options.include_usage` 为真时多一个 usage chunk（`choices` 是空数组），
/// 为假时不下发 usage 字段。
#[tokio::test]
async fn include_usage_controls_the_usage_chunk() {
    let addr = sse_upstream(upstream_text_stream()).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    // 缺省：没有 usage chunk。
    let (status, body, _) = post_stream(&gw, STREAM_BODY).await;
    assert_eq!(status, 200, "body={body}");
    let frames = sse_frames(&body);
    assert_eq!(frames.len(), 4, "缺省不下发 usage chunk: {frames:?}");
    for frame in &frames {
        if let Some(payload) = frame_payload(frame) {
            assert!(
                payload.get("usage").is_none(),
                "缺省时任何 chunk 都不得带 usage: {payload}"
            );
        }
    }

    // 为真：终止 chunk → usage chunk → [DONE]。
    let with_usage = r#"{"model":"deepseek-chat","stream":true,"stream_options":{"include_usage":true},"messages":[{"role":"user","content":"hi"}]}"#;
    let (status, body, _) = post_stream(&gw, with_usage).await;
    assert_eq!(status, 200, "body={body}");
    let frames = sse_frames(&body);
    assert_eq!(
        frames.len(),
        5,
        "终止 chunk → usage chunk → [DONE]: {frames:?}"
    );
    assert_eq!(frames[4], "data: [DONE]");
    let usage_chunk = frame_payload(&frames[3]).expect("usage chunk 是 JSON");
    assert!(
        usage_chunk["choices"].as_array().unwrap().is_empty(),
        "usage chunk 的 choices 是空数组: {usage_chunk}"
    );
    assert_eq!(usage_chunk["usage"]["prompt_tokens"], json!(10));
    assert_eq!(usage_chunk["usage"]["completion_tokens"], json!(7));
    assert_eq!(usage_chunk["usage"]["total_tokens"], json!(17));

    // 用量事件照常落一条。
    tokio::time::sleep(Duration::from_millis(300)).await;
    let facts = usage_facts(&read_log(&gw).await);
    assert_eq!(facts.len(), 2, "两次请求各一条 UsageFact");
    assert_eq!(facts[1]["status_code"], json!(200));
    assert_eq!(facts[1]["tokens_in"], json!(10));
    assert_eq!(facts[1]["tokens_out"], json!(7));
}

// ─── 提前 EOF 不补造 ────────────────────────────────────────────────────────

/// 上游在 `message_stop` 之前断流：不补造 `[DONE]`、不补终止 chunk，只发一帧错误信封。
#[tokio::test]
async fn early_eof_does_not_fabricate_done_or_terminal_chunk() {
    let mut stream = Vec::new();
    stream.extend(message_start());
    stream.extend(sse(
        "content_block_delta",
        r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"半句"}}"#,
    ));

    let addr = sse_upstream(stream).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let (status, body, _) = post_stream(&gw, STREAM_BODY).await;
    assert_eq!(status, 200, "响应头已发出，状态码仍是 200: {body}");
    assert!(!body.contains("[DONE]"), "提前断流不得补 [DONE]: {body}");

    let frames = sse_frames(&body);
    assert!(
        terminal_chunks(&frames).is_empty(),
        "提前断流不得补终止 chunk: {frames:?}"
    );
    let errors = error_frames(&frames);
    assert_eq!(errors.len(), 1, "截断只发一帧错误信封: {frames:?}");
    let envelope: Value =
        serde_json::from_str(errors[0].strip_prefix("data: ").expect("data: 前缀"))
            .expect("错误帧是 JSON");
    assert_eq!(envelope["error"]["type"], json!("api_error"));
    assert_eq!(
        envelope["error"]["message"],
        json!("upstream stream ended before completion")
    );
}

// ─── 流中途失败（spec 第 27 条）────────────────────────────────────────────

/// 上游 `error` 事件：恰好一帧 OpenAI 错误信封，没有 `[DONE]`、没有终止 chunk。
#[tokio::test]
async fn midstream_upstream_error_emits_exactly_one_error_frame() {
    let mut stream = Vec::new();
    stream.extend(message_start());
    stream.extend(sse(
        "error",
        r#"{"type":"error","error":{"type":"brand_new_error","message":"upstream exploded at https://upstream.internal/x","code":"e_42"}}"#,
    ));

    let addr = sse_upstream(stream).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let (status, body, _) = post_stream(&gw, STREAM_BODY).await;
    assert_eq!(status, 200, "响应头已发出，状态码仍是 200: {body}");
    assert!(!body.contains("[DONE]"), "失败流不得补 [DONE]: {body}");

    let frames = sse_frames(&body);
    assert!(
        terminal_chunks(&frames).is_empty(),
        "失败流不得补终止 chunk: {frames:?}"
    );
    let errors = error_frames(&frames);
    assert_eq!(
        errors.len(),
        1,
        "失败流必须**恰好一帧**错误信封: {frames:?}"
    );
    let envelope: Value =
        serde_json::from_str(errors[0].strip_prefix("data: ").expect("data: 前缀"))
            .expect("错误帧是 JSON");
    assert_eq!(
        envelope["error"]["type"],
        json!("api_error"),
        "未映射的类型回退 api_error"
    );
    assert_eq!(
        envelope["error"]["message"],
        json!("upstream exploded at [redacted-url]"),
        "message 原文保留（URL 遮蔽）"
    );
    assert_eq!(
        envelope["error"]["code"],
        json!("e_42"),
        "上游 code 原样保留"
    );

    // 失败前已产出的帧照常发给客户端。
    assert!(
        frames.iter().any(|f| f.contains("chat.completion.chunk")),
        "失败前已产出的帧必须照常发给客户端: {frames:?}"
    );
}

/// 上游传输中途出错（响应体比 `content-length` 短）：同样恰好一帧错误信封，
/// 没有 `[DONE]`、没有终止 chunk。
#[tokio::test]
async fn midstream_transport_error_emits_exactly_one_error_frame() {
    let stream = message_start();
    // 承诺 4096 字节，只给一小段就关连接 → reqwest 报 body 不完整。
    let (addr, _log, _h) = tcp_upstream(vec![
        UpstreamStep::Headers {
            status: "200 OK",
            content_type: "text/event-stream",
            content_length: Some(4096),
        },
        UpstreamStep::Bytes(stream),
        UpstreamStep::Close,
    ])
    .await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let (status, body, _) = post_stream(&gw, STREAM_BODY).await;
    assert_eq!(status, 200, "响应头已发出，状态码仍是 200: {body}");
    assert!(!body.contains("[DONE]"), "失败流不得补 [DONE]: {body}");

    let frames = sse_frames(&body);
    assert!(
        terminal_chunks(&frames).is_empty(),
        "失败流不得补终止 chunk: {frames:?}"
    );
    let errors = error_frames(&frames);
    assert_eq!(
        errors.len(),
        1,
        "失败流必须**恰好一帧**错误信封: {frames:?}"
    );
    let envelope: Value =
        serde_json::from_str(errors[0].strip_prefix("data: ").expect("data: 前缀"))
            .expect("错误帧是 JSON");
    assert_eq!(envelope["error"]["type"], json!("api_error"));
    assert_eq!(
        envelope["error"]["message"],
        json!("upstream stream ended before completion"),
        "传输错误按截断处理，用固定文案"
    );
}

// ─── 客户端断连 ─────────────────────────────────────────────────────────────

/// 客户端在流中途断连：网关取消对应上游流（上游观察到写失败）。
#[tokio::test]
async fn client_disconnect_cancels_upstream_stream() {
    let mut script = vec![UpstreamStep::Headers {
        status: "200 OK",
        content_type: "text/event-stream",
        content_length: None,
    }];
    for _ in 0..20 {
        script.push(UpstreamStep::Bytes(sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"x"}}"#,
        )));
        script.push(UpstreamStep::Sleep(Duration::from_millis(100)));
    }
    script.push(UpstreamStep::Close);
    let (addr, log, _h) = tcp_upstream(script).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let mut resp = chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {}", common::CHAT_KEY))
        .header("content-type", "application/json")
        .body(STREAM_BODY)
        .send()
        .await
        .expect("send stream request");
    assert_eq!(resp.status().as_u16(), 200);
    // 读两块就断连。
    let _ = resp.chunk().await.unwrap().unwrap();
    let _ = resp.chunk().await.unwrap().unwrap();
    drop(resp);

    // 上游必须在 3 秒内观察到写失败（= 网关关掉了上游连接）。
    let deadline = std::time::Instant::now() + Duration::from_secs(3);
    loop {
        if log.lock().unwrap().write_error_at.is_some() {
            break;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "上游没有观察到客户端断连（网关没有取消上游流）"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

// ─── 零泄露 ─────────────────────────────────────────────────────────────────

/// 流式路径的日志零泄露：两把密钥与请求体/响应体 marker 都不许出现。
#[tokio::test]
async fn stream_logs_never_contain_secrets_or_request_content() {
    let marker = uuid::Uuid::new_v4().simple().to_string();
    let response_marker = format!("resp-{}", uuid::Uuid::new_v4().simple());
    let mut stream = Vec::new();
    stream.extend(message_start());
    stream.extend(sse(
        "content_block_start",
        r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
    ));
    stream.extend(sse(
        "content_block_delta",
        &format!(
            r#"{{"type":"content_block_delta","index":0,"delta":{{"type":"text_delta","text":"{response_marker}"}}}}"#
        ),
    ));
    stream.extend(sse(
        "content_block_stop",
        r#"{"type":"content_block_stop","index":0}"#,
    ));
    stream.extend(sse(
        "message_delta",
        r#"{"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":7}}"#,
    ));
    stream.extend(sse("message_stop", r#"{"type":"message_stop"}"#));
    let addr = sse_upstream(stream).await;
    let (_db, gw) = spawn_chat_gateway(&format!("http://{addr}"), &[]).await;

    let body = format!(
        r#"{{"model":"deepseek-chat","stream":true,"messages":[{{"role":"user","content":"{marker}"}}]}}"#
    );
    let (status, resp_body, _) = post_stream(&gw, &body).await;
    assert_eq!(status, 200, "body={resp_body}");
    assert!(
        resp_body.contains(&response_marker),
        "阳性对照：响应正文确实带响应哨兵: {resp_body}"
    );

    tokio::time::sleep(Duration::from_millis(300)).await;
    let log = read_log(&gw).await;

    // 阳性对照：确实抓到了这条请求的观测行（否则下面的断言是空的）。
    let observations = observations(&log);
    assert_eq!(observations.len(), 1, "一次请求一条观测行: {log}");
    assert_eq!(
        observations[0]["fields"]["path"],
        json!("/v1/chat/completions")
    );
    assert_eq!(observations[0]["fields"]["stream"], json!(true));

    for banned in [
        &gw.gateway_token,
        &gw.upstream_key,
        &marker,
        &response_marker,
    ] {
        assert!(!log.contains(banned), "日志泄露了敏感材料: {banned}");
    }
}
