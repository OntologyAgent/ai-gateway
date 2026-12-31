use serde_json::{json, Value};

use crate::responses::diagnostics::{
    DIAG_EVENT_TOO_LARGE, DIAG_MISSING_MESSAGE_DELTA, DIAG_MISSING_MESSAGE_ID,
    DIAG_MISSING_TOOL_CALL_ID, DIAG_MISSING_TOOL_CALL_NAME, DIAG_REDACTED_THINKING_DROPPED,
    DIAG_SIGNATURE_DELTA_IGNORED, DIAG_STREAM_TRUNCATED, DIAG_TOOL_INPUT_MISSING,
    DIAG_UNKNOWN_CONTENT_BLOCK, DIAG_UNKNOWN_EVENT, DIAG_UPSTREAM_STREAM_ERROR,
};
use crate::responses::response::{
    to_responses_response, RequestEcho, DIAG_TEXT_BLOCK_WITHOUT_TEXT,
    DIAG_UPSTREAM_ERROR_URL_MASKED,
};
use crate::responses::types::ResponsesRequest;
use crate::wire::anthropic::MessagesResponse;
use crate::wire::framing::{SseFramer, StreamError};

use super::converter::{ResponsesStreamConverter, ResponsesStreamFeed, FAILURE_MESSAGE_TRUNCATED};
use super::encode::payload;
use super::{
    ResponsesSseEncoder, DIAG_DUPLICATE_CONTENT_BLOCK, DIAG_MISSING_CONTENT_BLOCK_STOP,
    DIAG_UNMAPPED_BLOCK_STOP, DIAG_UNMAPPED_DELTA,
};

// ─── 夹具 ────────────────────────────────────────────────────────────────

/// 一个上游 SSE 事件（两行分帧 + 结尾空行）。
fn sse(event: &str, data: Value) -> String {
    format!("event: {event}\ndata: {data}\n\n")
}

/// 没有回显内容的请求快照。
fn no_echo() -> RequestEcho {
    RequestEcho::default()
}

/// 一条完整的文本流：message_start → 文本块（两个增量）→ message_delta → message_stop。
fn text_stream() -> String {
    format!(
        "{}{}{}{}{}{}{}",
        sse(
            "message_start",
            json!({
                "type": "message_start",
                "message": {"id": "msg_123", "model": "claude-x", "usage": {"input_tokens": 10}}
            }),
        ),
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "你好"}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "世界"}
            }),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ),
        sse(
            "message_delta",
            json!({
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 7}
            }),
        ),
        sse("message_stop", json!({"type": "message_stop"})),
    )
}

/// 文本块 + 工具块 + 思考块，三个块的内容与非流式对照用例一致。
fn mixed_stream() -> String {
    format!(
        "{}{}{}{}{}{}{}{}{}{}{}{}",
        sse(
            "message_start",
            json!({
                "type": "message_start",
                "message": {"id": "msg_1", "model": "claude-x", "usage": {"input_tokens": 3}}
            }),
        ),
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "你好世界"}
            }),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ),
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {}}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": "{\"city\":\""}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": "北京\"}"}
            }),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 1}),
        ),
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 2,
                "content_block": {"type": "thinking", "thinking": ""}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "thinking_delta", "thinking": "想一下"}
            }),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 2}),
        ),
        sse(
            "message_delta",
            json!({
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 5}
            }),
        ),
    )
}

/// 一次跑完的产出。
struct Run {
    /// 正常产出的帧（不含失败帧）。
    frames: Vec<String>,
    /// 失败帧（每个失败一帧）。
    failures: Vec<String>,
    /// 转换器（跑完后可以查状态与诊断）。
    converter: ResponsesStreamConverter,
}

/// 喂完所有分片并收尾。
fn drive(parts: &[&[u8]]) -> Run {
    let mut converter = ResponsesStreamConverter::new(no_echo());
    let mut frames = Vec::new();
    let mut failures = Vec::new();
    for part in parts {
        absorb(converter.feed(part), &mut frames, &mut failures);
    }
    absorb(converter.finish(), &mut frames, &mut failures);
    Run {
        frames,
        failures,
        converter,
    }
}

/// 喂完一个字符串流并收尾。
fn drive_str(stream: &str) -> Run {
    drive(&[stream.as_bytes()])
}

/// 把一次喂入的产出收进两个桶。
fn absorb(feed: ResponsesStreamFeed, frames: &mut Vec<String>, failures: &mut Vec<String>) {
    match feed {
        ResponsesStreamFeed::Events(events) => {
            frames.extend(events.into_iter().flat_map(|event| event.frames));
        }
        ResponsesStreamFeed::Failed {
            events,
            failure_frame,
            ..
        } => {
            frames.extend(events.into_iter().flat_map(|event| event.frames));
            failures.push(failure_frame);
        }
    }
}

/// 帧里的事件类型；结束标记没有 event 行，返回 `None`。
fn event_of(frame: &str) -> Option<String> {
    frame
        .lines()
        .find(|line| line.starts_with("event: "))
        .map(|line| line.trim_start_matches("event: ").to_string())
}

/// 帧里的事件类型（结束标记会 panic，用之前先确认是事件帧）。
fn frame_event(frame: &str) -> String {
    event_of(frame).expect("帧里有 event 行")
}

/// 帧里的 data 载荷。
fn frame_json(frame: &str) -> Value {
    let data = frame
        .lines()
        .find(|line| line.starts_with("data: "))
        .expect("帧里有 data 行");
    serde_json::from_str(data.trim_start_matches("data: ")).expect("data 是 JSON")
}

/// 所有事件帧的类型（跳过结束标记）。
fn event_types(frames: &[String]) -> Vec<String> {
    frames
        .iter()
        .filter(|frame| frame.starts_with("event: "))
        .map(|frame| frame_event(frame))
        .collect()
}

/// 所有事件帧的序号。
fn sequence_numbers(frames: &[String]) -> Vec<u64> {
    frames
        .iter()
        .filter(|frame| frame.starts_with("event: "))
        .map(|frame| {
            frame_json(frame)["sequence_number"]
                .as_u64()
                .expect("每个事件都带序号")
        })
        .collect()
}

/// 官方 Responses 流式事件名：对外 event: 与 data.type 都必须带 `response.` 前缀，不得出现短名。
const SHORT_RESPONSE_EVENT_NAMES: [&str; 12] = [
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

fn assert_official_response_event_names(frames: &[String]) {
    for frame in frames {
        if frame == "data: [DONE]\n\n" || !frame.starts_with("event: ") {
            continue;
        }
        let event = frame_event(frame);
        assert!(
            event.starts_with("response."),
            "事件名必须带官方 response. 前缀：{event}"
        );
        assert!(
            !SHORT_RESPONSE_EVENT_NAMES.contains(&event.as_str()),
            "不得输出省略前缀的短名事件：{event}"
        );
        let payload = frame_json(frame);
        assert_eq!(
            payload["type"],
            json!(event),
            "data.type 必须与 event: 行一致：{frame}"
        );
    }
}

/// 抹掉 created_at 的差异（跨次运行时间会变）。
fn normalize_created(frames: &[String]) -> Vec<String> {
    frames
        .iter()
        .map(|frame| {
            if !frame.starts_with("event: ") {
                return frame.clone();
            }
            let mut value = frame_json(frame);
            if let Some(response) = value.get_mut("response").and_then(Value::as_object_mut) {
                response.insert("created_at".to_string(), json!(0));
            }
            format!("event: {}\ndata: {value}\n\n", frame_event(frame))
        })
        .collect()
}

/// 诊断代码列表。
fn codes(converter: &mut ResponsesStreamConverter) -> Vec<&'static str> {
    converter
        .take_diagnostics()
        .iter()
        .map(|diagnostic| diagnostic.code)
        .collect()
}

// ─── 生命周期 ────────────────────────────────────────────────────────────

/// 文本流：事件顺序与官方契约一致，结尾是结束标记。
#[test]
fn text_stream_produces_the_full_lifecycle_in_order() {
    let run = drive_str(&text_stream());
    assert_eq!(
        event_types(&run.frames),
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
    assert_eq!(run.frames.last().expect("有帧"), "data: [DONE]\n\n");
    assert!(run.failures.is_empty(), "正常完成不该有失败帧");
    assert!(run.converter.is_finished());
    assert!(!run.converter.is_failed());
}

/// 序号从 1 起连续，无断号、无重复。
#[test]
fn sequence_numbers_start_at_one_and_are_contiguous() {
    let run = drive_str(&text_stream());
    let numbers = sequence_numbers(&run.frames);
    let expected: Vec<u64> = (1..=numbers.len() as u64).collect();
    assert_eq!(numbers, expected);
}

/// 结束标记不带 event 行、不占序号。
#[test]
fn done_frame_has_no_event_line_and_no_sequence_number() {
    let run = drive_str(&text_stream());
    let done = run.frames.last().expect("有帧");
    assert_eq!(done, "data: [DONE]\n\n");
    assert!(!done.contains("event:"), "结束标记不带 event 行");
    assert!(!done.contains("sequence_number"), "结束标记不占序号");
}

/// 每个事件帧都是两行分帧：event 行 + data 行 + 结尾空行。
#[test]
fn every_event_frame_is_two_line_framing() {
    let run = drive_str(&text_stream());
    for frame in run
        .frames
        .iter()
        .filter(|frame| frame.starts_with("event: "))
    {
        let lines: Vec<&str> = frame.lines().filter(|line| !line.is_empty()).collect();
        assert_eq!(lines.len(), 2, "两行：{frame}");
        assert!(lines[0].starts_with("event: "), "{frame}");
        assert!(lines[1].starts_with("data: "), "{frame}");
        assert!(frame.ends_with("\n\n"), "{frame}");
    }
}

/// 开头两个事件带同一份进行中快照。
#[test]
fn created_and_in_progress_carry_the_same_in_progress_snapshot() {
    let run = drive_str(&text_stream());
    let created = frame_json(&run.frames[0]);
    let in_progress = frame_json(&run.frames[1]);
    assert_eq!(created["type"], json!("response.created"));
    assert_eq!(in_progress["type"], json!("response.in_progress"));
    assert_eq!(created["response"], in_progress["response"]);
    assert_eq!(created["response"]["status"], json!("in_progress"));
    assert_eq!(created["response"]["output"], json!([]));
    assert!(created["response"]["usage"].is_null());
}

/// ping 不产事件、不占序号、不阻塞后续。
#[test]
fn ping_produces_no_event_and_consumes_no_sequence_number() {
    let with_ping = format!(
        "{}{}{}",
        sse("ping", json!({"type": "ping"})),
        sse("ping", json!({"type": "ping"})),
        text_stream()
    );
    let run = drive_str(&with_ping);
    assert_eq!(
        event_types(&run.frames),
        event_types(&drive_str(&text_stream()).frames),
        "ping 不该产事件"
    );
    let numbers = sequence_numbers(&run.frames);
    let expected: Vec<u64> = (1..=numbers.len() as u64).collect();
    assert_eq!(numbers, expected, "ping 不占序号");
}

/// signature_delta 不产事件、不占序号，只留痕。
#[test]
fn signature_delta_produces_no_event() {
    let stream = format!(
        "{}{}{}{}",
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "想一下"}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "abc"}
            }),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ),
    );
    let mut run = drive_str(&stream);
    assert_eq!(
        event_types(&run.frames),
        vec![
            "response.output_item.added",
            "response.reasoning_summary_part.added",
            "response.reasoning_summary_text.delta",
            "response.reasoning_summary_text.done",
            "response.reasoning_summary_part.done",
            "response.output_item.done",
        ]
    );
    let numbers = sequence_numbers(&run.frames);
    let expected: Vec<u64> = (1..=numbers.len() as u64).collect();
    assert_eq!(numbers, expected, "签名不占序号");
    assert!(codes(&mut run.converter).contains(&DIAG_SIGNATURE_DELTA_IGNORED));
}

/// message_delta 只累积，不产事件。
#[test]
fn message_delta_produces_no_event() {
    let run = drive_str(&text_stream());
    let types = event_types(&run.frames);
    assert!(
        !types.iter().any(|event| event.contains("message_delta")),
        "message_delta 不该产事件：{types:?}"
    );
    // 但终止事件里的 status 来自它累积的 stop_reason。
    let completed = run
        .frames
        .iter()
        .find(|frame| event_of(frame).as_deref() == Some("response.completed"))
        .map(|frame| frame_json(frame))
        .expect("有终止事件");
    assert_eq!(completed["response"]["status"], json!("completed"));
}

/// 工具调用：增量拼成合法 JSON；done 的 arguments 与拼接结果一致。
#[test]
fn tool_call_lifecycle_and_arguments_concatenate_into_valid_json() {
    let run = drive_str(&mixed_stream());
    let types = event_types(&run.frames);
    let position = types
        .iter()
        .position(|event| event == "response.function_call_arguments.delta")
        .expect("有参数增量");
    assert_eq!(types[position - 1], "response.output_item.added");
    assert_eq!(types[position + 2], "response.function_call_arguments.done");
    assert_eq!(types[position + 3], "response.output_item.done");

    // 稠密 output_index：文本块 0、工具块 1（内容块 index 也是 1，但口径是稠密）。
    let added = run
        .frames
        .iter()
        .filter(|frame| event_of(frame).as_deref() == Some("response.output_item.added"))
        .map(|frame| frame_json(frame))
        .collect::<Vec<_>>();
    assert_eq!(added[0]["output_index"], json!(0));
    assert_eq!(added[1]["output_index"], json!(1));
    assert_eq!(added[2]["output_index"], json!(2));
    assert_eq!(added[1]["item"]["type"], json!("function_call"));
    assert_eq!(added[1]["item"]["status"], json!("in_progress"));
    assert_eq!(added[1]["item"]["id"], json!("toolu_1"));
    assert_eq!(added[1]["item"]["call_id"], json!("toolu_1"));
    assert_eq!(added[1]["item"]["name"], json!("get_weather"));
    assert_eq!(added[1]["item"]["arguments"], json!(""), "首帧参数是空串");

    let concatenated: String = run
        .frames
        .iter()
        .filter(|frame| {
            event_of(frame).as_deref() == Some("response.function_call_arguments.delta")
        })
        .map(|frame| {
            frame_json(frame)["delta"]
                .as_str()
                .expect("增量是字符串")
                .to_string()
        })
        .collect();
    assert_eq!(concatenated, "{\"city\":\"北京\"}");
    let parsed: Value = serde_json::from_str(&concatenated).expect("拼起来是合法 JSON");
    assert_eq!(parsed["city"], json!("北京"));

    let done = run
        .frames
        .iter()
        .find(|frame| event_of(frame).as_deref() == Some("response.function_call_arguments.done"))
        .map(|frame| frame_json(frame))
        .expect("有参数完成事件");
    assert_eq!(done["arguments"], json!(concatenated));
    assert_eq!(done["item_id"], json!("toolu_1"));
    assert_eq!(done["output_index"], json!(1));
}

/// 工具块一个参数增量都没收到：done 的 arguments 按 {} 给 + 诊断。
#[test]
fn tool_call_without_arguments_becomes_empty_object() {
    let stream = format!(
        "{}{}",
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "f", "input": {}}
            }),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ),
    );
    let mut run = drive_str(&stream);
    let done = run
        .frames
        .iter()
        .find(|frame| event_of(frame).as_deref() == Some("response.function_call_arguments.done"))
        .map(|frame| frame_json(frame))
        .expect("有参数完成事件");
    assert_eq!(done["arguments"], json!("{}"));
    assert!(codes(&mut run.converter).contains(&DIAG_TOOL_INPUT_MISSING));
}

/// 起始 input 非空：按参数增量发出去，不丢。
#[test]
fn non_empty_initial_input_is_seeded_as_arguments_delta() {
    let stream = format!(
        "{}{}",
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "f",
                    "input": {"a": 1}
                }
            }),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ),
    );
    let run = drive_str(&stream);
    assert_eq!(
        event_types(&run.frames),
        vec![
            "response.output_item.added",
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
            "response.output_item.done",
        ]
    );
    let delta = frame_json(&run.frames[1]);
    assert_eq!(delta["delta"], json!("{\"a\":1}"));
}

/// 思考块：reasoning 事件序列；完成态 item 不带 status（与非流式同形）。
#[test]
fn thinking_lifecycle_uses_reasoning_events() {
    let run = drive_str(&mixed_stream());
    let types = event_types(&run.frames);
    assert!(types.contains(&"response.reasoning_summary_part.added".to_string()));
    assert!(types.contains(&"response.reasoning_summary_text.delta".to_string()));
    assert!(types.contains(&"response.reasoning_summary_text.done".to_string()));
    assert!(types.contains(&"response.reasoning_summary_part.done".to_string()));

    let added = run
        .frames
        .iter()
        .filter(|frame| event_of(frame).as_deref() == Some("response.output_item.added"))
        .map(|frame| frame_json(frame))
        .collect::<Vec<_>>();
    assert_eq!(added[2]["item"]["type"], json!("reasoning"));
    assert_eq!(added[2]["item"]["status"], json!("in_progress"));
    assert_eq!(added[2]["item"]["summary"], json!([]));

    let done_item = run
        .frames
        .iter()
        .filter(|frame| event_of(frame).as_deref() == Some("response.output_item.done"))
        .map(|frame| frame_json(frame))
        .collect::<Vec<_>>();
    assert_eq!(done_item[2]["item"]["type"], json!("reasoning"));
    assert!(
        done_item[2]["item"].get("status").is_none(),
        "完成态 reasoning item 不带 status"
    );
    assert_eq!(
        done_item[2]["item"]["summary"],
        json!([{"type": "summary_text", "text": "想一下"}])
    );
}

/// 流式与非流式的输出项**完全相同**（id 与形状都不可能对不上）。
#[test]
fn stream_items_are_identical_to_non_stream_items() {
    let stream = format!(
        "{}{}",
        mixed_stream(),
        sse("message_stop", json!({"type": "message_stop"}))
    );
    let run = drive_str(&stream);
    let stream_items: Vec<Value> = run
        .frames
        .iter()
        .filter(|frame| event_of(frame).as_deref() == Some("response.output_item.done"))
        .map(|frame| frame_json(frame)["item"].clone())
        .collect();
    assert_eq!(stream_items.len(), 3);

    let upstream: MessagesResponse = serde_json::from_value(json!({
        "id": "msg_1",
        "model": "claude-x",
        "content": [
            {"type": "text", "text": "你好世界"},
            {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "北京"}},
            {"type": "thinking", "thinking": "想一下"}
        ],
        "stop_reason": "tool_use"
    }))
    .expect("合法的上游响应");
    let non_stream = to_responses_response(&upstream, &no_echo()).expect("可转");
    let non_stream_items: Vec<Value> = non_stream
        .response
        .output
        .iter()
        .map(|item| serde_json::to_value(item).expect("可序列化"))
        .collect();

    assert_eq!(stream_items, non_stream_items);
    // id 可回溯到上游：message_item_id / tool_use.id / reasoning_item_id。
    assert_eq!(stream_items[0]["id"], json!("msg_1_msg_0"));
    assert_eq!(stream_items[1]["id"], json!("toolu_1"));
    assert_eq!(stream_items[2]["id"], json!("rs_msg_1_2"));
}

/// 空串文本块：流式与非流式都保留（不是差异）。
#[test]
fn empty_text_block_is_kept_by_both_paths() {
    let stream = format!(
        "{}{}",
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""}
            }),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ),
    );
    let run = drive_str(&stream);
    assert_eq!(
        event_types(&run.frames),
        vec![
            "response.output_item.added",
            "response.content_part.added",
            "response.output_text.done",
            "response.content_part.done",
            "response.output_item.done",
        ],
        "added 之后必须有 done"
    );
    let done = run
        .frames
        .iter()
        .find(|frame| event_of(frame).as_deref() == Some("response.output_item.done"))
        .map(|frame| frame_json(frame))
        .expect("有完成事件");
    assert_eq!(done["item"]["content"][0]["text"], json!(""));

    let upstream: MessagesResponse = serde_json::from_value(json!({
        "id": "msg_1",
        "model": "claude-x",
        "content": [{"type": "text", "text": ""}],
        "stop_reason": "end_turn"
    }))
    .expect("合法的上游响应");
    let non_stream = to_responses_response(&upstream, &no_echo()).expect("可转");
    assert_eq!(non_stream.response.output.len(), 1, "非流式也保留空串块");
    assert_eq!(
        serde_json::to_value(&non_stream.response.output[0]).expect("可序列化")["content"][0]
            ["text"],
        json!("")
    );
}

/// 缺 text 字段的块：流式闭合生命周期（产空 item），非流式整块丢弃——有意的差异。
#[test]
fn block_without_text_field_closes_lifecycle_in_stream_but_is_dropped_in_non_stream() {
    let stream = format!(
        "{}{}",
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text"}
            }),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ),
    );
    let run = drive_str(&stream);
    assert_eq!(
        event_types(&run.frames),
        vec![
            "response.output_item.added",
            "response.content_part.added",
            "response.output_text.done",
            "response.content_part.done",
            "response.output_item.done",
        ],
        "生命周期必须闭合"
    );
    let done = run
        .frames
        .iter()
        .find(|frame| event_of(frame).as_deref() == Some("response.output_item.done"))
        .map(|frame| frame_json(frame))
        .expect("有完成事件");
    assert_eq!(done["item"]["content"][0]["text"], json!(""));

    let upstream: MessagesResponse = serde_json::from_value(json!({
        "id": "msg_1",
        "model": "claude-x",
        "content": [{"type": "text"}],
        "stop_reason": "end_turn"
    }))
    .expect("合法的上游响应");
    let non_stream = to_responses_response(&upstream, &no_echo()).expect("可转");
    assert!(
        non_stream.response.output.is_empty(),
        "非流式丢弃缺 text 字段的块"
    );
    assert!(non_stream
        .diagnostics
        .iter()
        .any(|diagnostic| diagnostic.code == DIAG_TEXT_BLOCK_WITHOUT_TEXT));
}

/// 上游没发 content_block_stop：收尾时补齐 done 序列（只闭合，不补内容）。
#[test]
fn blocks_without_content_block_stop_are_closed_at_message_stop() {
    let stream = format!(
        "{}{}{}{}",
        sse(
            "message_start",
            json!({"type": "message_start", "message": {"id": "msg_1", "model": "m"}}),
        ),
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "半句"}
            }),
        ),
        sse("message_stop", json!({"type": "message_stop"})),
    );
    let mut run = drive_str(&stream);
    let types = event_types(&run.frames);
    let done_at = types
        .iter()
        .position(|event| event == "response.output_item.done")
        .expect("有完成事件");
    let terminal_at = types
        .iter()
        .position(|event| event == "response.completed")
        .expect("有终止事件");
    assert!(done_at < terminal_at, "先闭合再终止：{types:?}");
    let done = run
        .frames
        .iter()
        .find(|frame| event_of(frame).as_deref() == Some("response.output_item.done"))
        .map(|frame| frame_json(frame))
        .expect("有完成事件");
    assert_eq!(done["item"]["content"][0]["text"], json!("半句"));
    let noted = codes(&mut run.converter);
    assert!(noted.contains(&DIAG_MISSING_CONTENT_BLOCK_STOP));
    assert!(noted.contains(&DIAG_MISSING_MESSAGE_DELTA));
}

// ─── 终止事件 ────────────────────────────────────────────────────────────

/// 撞到输出上限：response.incomplete + incomplete_details.reason。
#[test]
fn max_tokens_produces_response_incomplete_with_reason() {
    let stream = text_stream().replace(
        "{\"stop_reason\":\"end_turn\"}",
        "{\"stop_reason\":\"max_tokens\"}",
    );
    let run = drive_str(&stream);
    let terminal = run
        .frames
        .iter()
        .find(|frame| event_of(frame).as_deref() == Some("response.incomplete"))
        .map(|frame| frame_json(frame))
        .expect("有 incomplete 事件");
    assert_eq!(terminal["response"]["status"], json!("incomplete"));
    assert_eq!(
        terminal["response"]["incomplete_details"]["reason"],
        json!("max_output_tokens")
    );
    assert_eq!(run.frames.last().expect("有帧"), "data: [DONE]\n\n");
}

/// 终止事件的 response 对象：输出、用量、回显字段齐全。
#[test]
fn terminal_response_object_carries_output_usage_and_echo() {
    let run = drive_str(&text_stream());
    let terminal = run
        .frames
        .iter()
        .find(|frame| event_of(frame).as_deref() == Some("response.completed"))
        .map(|frame| frame_json(frame))
        .expect("有终止事件");
    let response = &terminal["response"];
    assert_eq!(response["object"], json!("response"));
    assert_eq!(response["id"], json!("msg_123"));
    assert_eq!(response["model"], json!("claude-x"));
    assert_eq!(response["status"], json!("completed"));
    assert_eq!(response["output"][0]["type"], json!("message"));
    assert_eq!(
        response["output"][0]["content"][0]["text"],
        json!("你好世界")
    );
    assert_eq!(response["usage"]["input_tokens"], json!(10));
    assert_eq!(response["usage"]["output_tokens"], json!(7));
    assert_eq!(response["usage"]["total_tokens"], json!(17));
    // 不做托管状态
    assert!(response["previous_response_id"].is_null());
    assert_eq!(response["store"], json!(false));
    assert!(response["error"].is_null());
    // 回显字段写 null 不省略
    for key in [
        "instructions",
        "tools",
        "tool_choice",
        "temperature",
        "top_p",
        "parallel_tool_calls",
        "metadata",
        "truncation",
        "user",
    ] {
        assert!(response.get(key).is_some(), "缺字段：{key}");
        assert!(response[key].is_null(), "应为 null：{key}");
    }
}

/// 请求侧回显进终止事件的 response 对象。
#[test]
fn request_echo_fields_reach_the_terminal_response() {
    let request: ResponsesRequest = serde_json::from_value(json!({
        "model": "gpt-5",
        "input": "hi",
        "instructions": "be brief",
        "tools": [{"type": "function", "name": "f", "parameters": {"type": "object"}}],
        "tool_choice": "auto",
        "temperature": 0.3,
        "top_p": 0.9,
        "parallel_tool_calls": true,
        "metadata": {"k": "v"},
        "truncation": "auto",
        "user": "u-1"
    }))
    .expect("合法的 ResponsesRequest");
    let mut converter = ResponsesStreamConverter::new(RequestEcho::from_request(&request));
    let mut frames = Vec::new();
    if let ResponsesStreamFeed::Events(events) = converter.feed(text_stream().as_bytes()) {
        frames.extend(events.into_iter().flat_map(|event| event.frames));
    }
    let terminal = frames
        .iter()
        .find(|frame| event_of(frame).as_deref() == Some("response.completed"))
        .map(|frame| frame_json(frame))
        .expect("有终止事件");
    assert_eq!(terminal["response"]["instructions"], json!("be brief"));
    assert_eq!(terminal["response"]["tools"][0]["name"], json!("f"));
    assert_eq!(terminal["response"]["tool_choice"], json!("auto"));
    assert_eq!(terminal["response"]["temperature"], json!(0.3));
    assert_eq!(terminal["response"]["top_p"], json!(0.9));
    assert_eq!(terminal["response"]["parallel_tool_calls"], json!(true));
    assert_eq!(terminal["response"]["metadata"], json!({"k": "v"}));
    assert_eq!(terminal["response"]["truncation"], json!("auto"));
    assert_eq!(terminal["response"]["user"], json!("u-1"));
}

/// 上游一个 usage 都没给：usage 写 null（不写全 null 的对象）。
#[test]
fn absent_usage_stays_null() {
    let stream = format!(
        "{}{}",
        sse(
            "message_start",
            json!({"type": "message_start", "message": {"id": "msg_1", "model": "m"}}),
        ),
        sse("message_stop", json!({"type": "message_stop"})),
    );
    let run = drive_str(&stream);
    let terminal = run
        .frames
        .iter()
        .find(|frame| event_of(frame).as_deref() == Some("response.completed"))
        .map(|frame| frame_json(frame))
        .expect("有终止事件");
    assert!(terminal["response"]["usage"].is_null());
}

/// 同一条流里所有事件的 created_at 是同一个值。
#[test]
fn created_at_is_identical_across_all_events() {
    let run = drive_str(&text_stream());
    let created: Vec<Value> = run
        .frames
        .iter()
        .filter(|frame| frame.starts_with("event: "))
        .filter_map(|frame| {
            frame_json(frame)
                .get("response")
                .map(|r| r["created_at"].clone())
        })
        .collect();
    assert_eq!(created.len(), 3, "created / in_progress / completed");
    assert!(
        created.windows(2).all(|pair| pair[0] == pair[1]),
        "created_at 必须全流一致：{created:?}"
    );
}

// ─── 终止纪律 ────────────────────────────────────────────────────────────

/// 提前 EOF：只写一帧 response.failed，不补 completed、不补结束标记。
#[test]
fn early_eof_writes_one_failed_frame_and_no_done() {
    let stream = format!(
        "{}{}",
        sse(
            "message_start",
            json!({
                "type": "message_start",
                "message": {"id": "msg_1", "model": "m", "usage": {"input_tokens": 1}}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "半句"}
            }),
        ),
    );
    let mut run = drive_str(&stream);
    assert_eq!(run.failures.len(), 1, "失败帧只有一帧");
    let failure = &run.failures[0];
    assert_eq!(frame_event(failure), "response.failed");
    assert!(
        !failure.contains("[DONE]"),
        "失败帧本身不许带结束标记：{failure}"
    );
    let value = frame_json(failure);
    assert_eq!(value["response"]["status"], json!("failed"));
    assert_eq!(
        value["response"]["error"]["code"],
        json!("stream_truncated")
    );
    assert_eq!(
        value["response"]["error"]["message"],
        json!(FAILURE_MESSAGE_TRUNCATED)
    );
    assert!(
        !run.frames.iter().any(|frame| frame.contains("[DONE]")),
        "不许补结束标记"
    );
    assert!(
        !event_types(&run.frames)
            .iter()
            .any(|event| event == "response.completed"),
        "不许补造终止事件"
    );
    assert!(run.converter.is_failed());
    assert!(!run.converter.is_finished());
    assert!(codes(&mut run.converter).contains(&DIAG_STREAM_TRUNCATED));
}

/// 失败帧的序号接在已发事件之后（连续，不回退）。
#[test]
fn failure_frame_sequence_number_continues_the_stream() {
    let stream = sse(
        "message_start",
        json!({"type": "message_start", "message": {"id": "msg_1", "model": "m"}}),
    );
    let run = drive_str(&stream);
    let mut numbers = sequence_numbers(&run.frames);
    numbers.extend(sequence_numbers(&run.failures));
    let expected: Vec<u64> = (1..=numbers.len() as u64).collect();
    assert_eq!(numbers, expected);
}

/// 上游 error 事件：只写一帧 response.failed，message 原文保留但 URL 被遮蔽。
#[test]
fn upstream_error_event_writes_one_failed_frame_and_no_done() {
    let stream = format!(
        "{}{}",
        sse(
            "message_start",
            json!({
                "type": "message_start",
                "message": {"id": "msg_1", "model": "m", "usage": {"input_tokens": 1}}
            }),
        ),
        sse(
            "error",
            json!({"type": "error", "error": {
                "type": "overloaded_error",
                "message": "boom at https://api.example.com/v1/messages?key=abc"
            }}),
        ),
    );
    let mut run = drive_str(&stream);
    assert_eq!(run.failures.len(), 1);
    assert!(
        !run.failures[0].contains("[DONE]"),
        "失败帧本身不许带结束标记"
    );
    let value = frame_json(&run.failures[0]);
    assert_eq!(value["type"], json!("response.failed"));
    assert_eq!(value["response"]["status"], json!("failed"));
    // 没有 code 时用上游 error.type 当 code。
    assert_eq!(
        value["response"]["error"]["code"],
        json!("overloaded_error")
    );
    let message = value["response"]["error"]["message"]
        .as_str()
        .expect("message 是字符串");
    assert!(
        !message.contains("api.example.com"),
        "URL 必须遮蔽：{message}"
    );
    assert!(message.contains("[redacted-url]"));
    assert!(message.contains("boom at"));
    assert!(
        !run.frames.iter().any(|frame| frame.contains("[DONE]")),
        "失败不许补结束标记"
    );
    assert!(run.converter.is_failed());
    let noted = codes(&mut run.converter);
    assert!(noted.contains(&DIAG_UPSTREAM_STREAM_ERROR));
    assert!(noted.contains(&DIAG_UPSTREAM_ERROR_URL_MASKED));
}

/// 上游 error 事件带 code：code 原样保留。
#[test]
fn upstream_error_code_is_kept_verbatim() {
    let stream = sse(
        "error",
        json!({"type": "error", "error": {
            "type": "rate_limit_error",
            "message": "slow down",
            "code": "429"
        }}),
    );
    let run = drive_str(&stream);
    let value = frame_json(&run.failures[0]);
    assert_eq!(value["response"]["error"]["code"], json!("429"));
    assert_eq!(value["response"]["error"]["message"], json!("slow down"));
}

/// 单事件超限：一帧 response.failed，code 是 event_too_large。
#[test]
fn oversized_event_writes_one_failed_frame() {
    let mut converter = ResponsesStreamConverter::new(no_echo());
    converter.framer = SseFramer::with_max_event_bytes(64);
    let huge = format!("data: {}\n\n", "x".repeat(200));
    let failure_frame = match converter.feed(huge.as_bytes()) {
        ResponsesStreamFeed::Failed {
            failure_frame,
            error,
            ..
        } => {
            assert_eq!(error, StreamError::EventTooLarge { limit: 64 });
            failure_frame
        }
        ResponsesStreamFeed::Events(_) => panic!("超限必须失败"),
    };
    let value = frame_json(&failure_frame);
    assert_eq!(value["response"]["error"]["code"], json!("event_too_large"));
    assert!(!failure_frame.contains("[DONE]"));
    assert!(converter.is_failed());
    assert!(codes(&mut converter).contains(&DIAG_EVENT_TOO_LARGE));
}

/// 终止事件已经发出之后不再补错误帧——成功就是成功。
#[test]
fn no_failed_frame_after_terminal_event() {
    let stream = format!(
        "{}{}",
        text_stream(),
        sse(
            "error",
            json!({"type": "error", "error": {"type": "overloaded_error", "message": "boom"}}),
        ),
    );
    let run = drive_str(&stream);
    assert!(run.failures.is_empty(), "终止之后不再补错误帧");
    assert!(run.converter.is_finished());
    assert!(!run.converter.is_failed());
    assert_eq!(run.frames.last().expect("有帧"), "data: [DONE]\n\n");
}

/// 失败之后继续喂字节：不再产出任何东西。
#[test]
fn nothing_is_emitted_after_a_failure() {
    let mut converter = ResponsesStreamConverter::new(no_echo());
    let error = sse(
        "error",
        json!({"type": "error", "error": {"type": "api_error", "message": "boom"}}),
    );
    assert!(matches!(
        converter.feed(error.as_bytes()),
        ResponsesStreamFeed::Failed { .. }
    ));
    let after = match converter.feed(text_stream().as_bytes()) {
        ResponsesStreamFeed::Events(events) => events,
        ResponsesStreamFeed::Failed { .. } => panic!("已经失败过，不该再失败"),
    };
    assert!(after.is_empty(), "失败之后不再产出");
    assert!(converter.is_failed());
}

// ─── 分片与行结束 ────────────────────────────────────────────────────────

/// 事件被拆成任意分片，产出的帧完全一样。
#[test]
fn split_at_any_boundary_produces_the_same_frames() {
    let stream = text_stream();
    let bytes = stream.as_bytes();
    let expected = normalize_created(&drive_str(&stream).frames);

    for split in 0..=bytes.len() {
        let run = drive(&[&bytes[..split], &bytes[split..]]);
        assert_eq!(normalize_created(&run.frames), expected, "切在 {split}");
    }

    // 一个字节一个字节地喂
    let parts: Vec<&[u8]> = bytes.chunks(1).collect();
    let run = drive(&parts);
    assert_eq!(normalize_created(&run.frames), expected, "逐字节喂必须一样");
}

/// UTF-8 多字节被切成两半也不丢字。
#[test]
fn utf8_multibyte_split_across_chunks_is_intact() {
    let stream = text_stream();
    let bytes = stream.as_bytes();
    let position = bytes
        .windows("你好".len())
        .position(|window| window == "你好".as_bytes())
        .expect("流里有中文");
    // 切在「好」的中间
    let split = position + "你".len() + 1;
    let run = drive(&[&bytes[..split], &bytes[split..]]);
    let delta: String = run
        .frames
        .iter()
        .filter(|frame| event_of(frame).as_deref() == Some("response.output_text.delta"))
        .map(|frame| {
            frame_json(frame)["delta"]
                .as_str()
                .expect("增量是字符串")
                .to_string()
        })
        .collect();
    assert_eq!(delta, "你好世界");
}

/// 三种行结束都认（LF / CRLF / 裸 CR）。
#[test]
fn three_line_endings_are_accepted() {
    let base = text_stream();
    let expected = normalize_created(&drive_str(&base).frames);
    for (name, stream) in [
        ("crlf", base.replace('\n', "\r\n")),
        ("cr", base.replace('\n', "\r")),
    ] {
        let run = drive_str(&stream);
        assert_eq!(normalize_created(&run.frames), expected, "{name}");
    }
}

/// 尾部没有空行的最后一个事件照样处理。
#[test]
fn tail_without_trailing_blank_line_is_still_processed() {
    let stream = text_stream();
    let trimmed = stream.trim_end_matches('\n');
    let run = drive_str(trimmed);
    let expected = normalize_created(&drive_str(&stream).frames);
    assert_eq!(normalize_created(&run.frames), expected);
    assert!(run.converter.is_finished());
}

/// 不整体缓冲：事件没凑齐时不产帧，凑齐后立刻产帧（NFR-002）。
#[test]
fn frames_are_emitted_as_soon_as_an_event_is_complete() {
    let stream = text_stream();
    let split = stream
        .find("event: content_block_start")
        .expect("流里有这个事件");
    let partial = drive_str(&stream[..split]);
    assert_eq!(
        event_types(&partial.frames),
        vec!["response.created", "response.in_progress"],
        "只到 message_start"
    );
    let whole = drive_str(&stream);
    assert_eq!(event_types(&whole.frames).len(), 10);
}

// ─── 异常上游输入 ────────────────────────────────────────────────────────

/// 同一个内容块序号开两次：后来的整块丢弃 + 诊断。
#[test]
fn duplicate_content_block_is_dropped_with_diagnostic() {
    let stream = format!(
        "{}{}",
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""}
            }),
        ),
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "f", "input": {}}
            }),
        ),
    );
    let mut run = drive_str(&stream);
    assert_eq!(
        event_types(&run.frames),
        vec!["response.output_item.added", "response.content_part.added"]
    );
    assert!(codes(&mut run.converter).contains(&DIAG_DUPLICATE_CONTENT_BLOCK));
}

/// 增量落在没有对应输出项的内容块上：丢弃 + 诊断（不编造 item）。
#[test]
fn delta_without_block_is_dropped_with_diagnostic() {
    let stream = format!(
        "{}{}",
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 3,
                "delta": {"type": "text_delta", "text": "孤儿"}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 3,
                "delta": {"type": "input_json_delta", "partial_json": "{"}
            }),
        ),
    );
    let mut run = drive_str(&stream);
    assert!(run.frames.is_empty());
    let noted = codes(&mut run.converter);
    assert_eq!(
        noted
            .iter()
            .filter(|code| **code == DIAG_UNMAPPED_DELTA)
            .count(),
        2
    );
}

/// 增量类型与块类型不匹配：丢弃 + 诊断（不给文本项发参数增量）。
#[test]
fn delta_of_the_wrong_kind_is_dropped_with_diagnostic() {
    let stream = format!(
        "{}{}",
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": "{"}
            }),
        ),
    );
    let mut run = drive_str(&stream);
    assert_eq!(
        event_types(&run.frames),
        vec!["response.output_item.added", "response.content_part.added"]
    );
    assert!(codes(&mut run.converter).contains(&DIAG_UNMAPPED_DELTA));
}

/// content_block_stop 落在没有对应输出项的块上：丢弃 + 诊断。
#[test]
fn block_stop_without_block_is_dropped_with_diagnostic() {
    let stream = sse(
        "content_block_stop",
        json!({"type": "content_block_stop", "index": 7}),
    );
    let mut run = drive_str(&stream);
    assert!(run.frames.is_empty());
    assert!(codes(&mut run.converter).contains(&DIAG_UNMAPPED_BLOCK_STOP));
}

/// 未知事件类型 / 未知内容块 / 未知增量：留痕，不阻塞后续。
#[test]
fn unknown_events_and_blocks_are_diagnosed_without_blocking() {
    let stream = format!(
        "{}{}{}{}",
        sse("brand_new", json!({"type": "brand_new", "x": 1})),
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "brand_new_block"}
            }),
        ),
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "text", "text": ""}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "brand_new_delta", "x": 1}
            }),
        ),
    );
    let mut run = drive_str(&stream);
    assert_eq!(
        event_types(&run.frames),
        vec!["response.output_item.added", "response.content_part.added"]
    );
    let noted = codes(&mut run.converter);
    assert!(noted.contains(&DIAG_UNKNOWN_EVENT));
    assert!(noted.contains(&DIAG_UNKNOWN_CONTENT_BLOCK));
}

/// redacted_thinking：没有明文，丢弃 + 诊断（不许伪装成思考文本）。
#[test]
fn redacted_thinking_is_dropped_with_diagnostic() {
    let stream = sse(
        "content_block_start",
        json!({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "redacted_thinking", "data": "xxx"}
        }),
    );
    let mut run = drive_str(&stream);
    assert!(run.frames.is_empty());
    assert!(codes(&mut run.converter).contains(&DIAG_REDACTED_THINKING_DROPPED));
}

/// 被整块丢弃的块：后续增量与结束事件不再重复记「没有对应输出项」。
#[test]
fn ignored_block_does_not_produce_follow_up_diagnostics() {
    let stream = format!(
        "{}{}{}",
        sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "redacted_thinking", "data": "xxx"}
            }),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "不该出现"}
            }),
        ),
        sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ),
    );
    let mut run = drive_str(&stream);
    assert!(run.frames.is_empty(), "丢弃的块不产任何事件");
    let noted = codes(&mut run.converter);
    assert!(noted.contains(&DIAG_REDACTED_THINKING_DROPPED));
    assert!(
        !noted.contains(&DIAG_UNMAPPED_DELTA),
        "丢弃的块不该再记「增量没有对应输出项」：{noted:?}"
    );
    assert!(
        !noted.contains(&DIAG_UNMAPPED_BLOCK_STOP),
        "丢弃的块不该再记「结束没有对应输出项」：{noted:?}"
    );
}

/// 事件体解析不成已知事件：留痕、不产帧、不阻塞。
#[test]
fn unparsable_event_is_diagnosed_and_produces_no_frame() {
    let stream = format!("data: not json at all\n\n{}", text_stream());
    let mut run = drive_str(&stream);
    assert_eq!(event_types(&run.frames).len(), 10);
    assert!(codes(&mut run.converter).contains(&DIAG_UNKNOWN_EVENT));
}

/// 纯注释行（没有 data 字段）：不产帧、不留痕。
#[test]
fn comment_only_block_produces_no_frame() {
    let stream = format!(": keep-alive\n\n{}", text_stream());
    let mut run = drive_str(&stream);
    assert_eq!(event_types(&run.frames).len(), 10);
    assert!(codes(&mut run.converter).is_empty());
}

// ─── 兜底与观测 ──────────────────────────────────────────────────────────

/// 上游没给 id：不编造，response.id 是空串 + 诊断。
#[test]
fn missing_message_id_is_not_fabricated() {
    let stream = sse(
        "message_start",
        json!({"type": "message_start", "message": {"model": "m"}}),
    );
    let mut run = drive_str(&stream);
    let created = frame_json(&run.frames[0]);
    assert_eq!(created["response"]["id"], json!(""));
    assert!(codes(&mut run.converter).contains(&DIAG_MISSING_MESSAGE_ID));
}

/// 上游没给模型：回退请求模型。
#[test]
fn model_falls_back_to_request_model() {
    let echo = RequestEcho {
        model: Some("gpt-5".to_string()),
        ..RequestEcho::default()
    };
    let mut converter = ResponsesStreamConverter::new(echo);
    let stream = sse(
        "message_start",
        json!({"type": "message_start", "message": {"id": "msg_1"}}),
    );
    let ResponsesStreamFeed::Events(events) = converter.feed(stream.as_bytes()) else {
        panic!("正常事件不该失败");
    };
    let frames: Vec<String> = events.into_iter().flat_map(|event| event.frames).collect();
    assert_eq!(frame_json(&frames[0])["response"]["model"], json!("gpt-5"));
}

/// 工具块缺 id / 缺名字：不编造，用空串 + 诊断。
#[test]
fn missing_tool_id_and_name_are_not_fabricated() {
    let stream = sse(
        "content_block_start",
        json!({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "input": {}}
        }),
    );
    let mut run = drive_str(&stream);
    let added = frame_json(&run.frames[0]);
    assert_eq!(added["item"]["id"], json!(""));
    assert_eq!(added["item"]["call_id"], json!(""));
    assert_eq!(added["item"]["name"], json!(""));
    let noted = codes(&mut run.converter);
    assert!(noted.contains(&DIAG_MISSING_TOOL_CALL_ID));
    assert!(noted.contains(&DIAG_MISSING_TOOL_CALL_NAME));
}

/// 每个上游事件的原文都交出去：WP05 要用它喂既有的用量累加器。
#[test]
fn raw_event_text_is_handed_out_verbatim() {
    let stream = text_stream();
    let mut converter = ResponsesStreamConverter::new(no_echo());
    let mut raws: Vec<String> = Vec::new();
    match converter.feed(stream.as_bytes()) {
        ResponsesStreamFeed::Events(events) => {
            raws.extend(events.into_iter().map(|event| event.raw));
        }
        ResponsesStreamFeed::Failed { events, .. } => {
            raws.extend(events.into_iter().map(|event| event.raw));
        }
    }
    assert_eq!(raws.len(), 7);
    assert!(raws[0].starts_with("event: message_start"));
    assert!(
        !raws.iter().any(|raw| raw.ends_with('\n')),
        "原文不含结尾的分隔空行"
    );

    // 原文 + 空行能被既有的用量累加器识别（WP05 的接法）。
    let mut accumulator = crate::usage::stream::StreamUsageAccumulator::new();
    for raw in &raws {
        accumulator.push(raw.as_bytes());
        accumulator.push(b"\n\n");
    }
    let (model, usage) = accumulator.finish();
    assert_eq!(model.as_deref(), Some("claude-x"));
    assert_eq!(usage.tokens_in, Some(10));
    assert_eq!(usage.tokens_out, Some(7));
}

/// 失败时出错的那个事件原文照样交出去（用量累加器要看）。
#[test]
fn failed_feed_still_hands_out_the_raw_event() {
    let stream = sse(
        "error",
        json!({"type": "error", "error": {"type": "api_error", "message": "boom"}}),
    );
    let mut converter = ResponsesStreamConverter::new(no_echo());
    let ResponsesStreamFeed::Failed { events, .. } = converter.feed(stream.as_bytes()) else {
        panic!("上游 error 事件必须让流失败");
    };
    assert_eq!(events.len(), 1);
    assert!(events[0].raw.starts_with("event: error"));
    assert!(events[0].frames.is_empty(), "出错的事件不产帧");
}

/// 编码器：序号从 1 起，结束标记不占序号。
#[test]
fn encoder_numbers_events_from_one() {
    let mut encoder = ResponsesSseEncoder::new();
    let first = encoder
        .event("response.created", payload(json!({"response": {}})))
        .expect("可编码");
    assert!(first.starts_with("event: response.created\ndata: "));
    assert_eq!(frame_json(&first)["sequence_number"], json!(1));
    assert_eq!(frame_json(&first)["type"], json!("response.created"));
    let second = encoder
        .event("response.in_progress", payload(json!({"response": {}})))
        .expect("可编码");
    assert_eq!(frame_json(&second)["sequence_number"], json!(2));
    assert_eq!(encoder.done(), "data: [DONE]\n\n");

    // 结束标记不占序号：下一个事件拿到的还是 3。
    let fallback = encoder.fallback_event("response.failed");
    assert_eq!(frame_json(&fallback)["sequence_number"], json!(3));
    assert!(frame_json(&fallback)["response"].is_null());
    let third = encoder
        .event("response.failed", payload(json!({"response": {}})))
        .expect("可编码");
    assert_eq!(frame_json(&third)["sequence_number"], json!(4));
}

/// 兜底事件帧仍然是两行分帧。
#[test]
fn fallback_event_is_two_line_framing() {
    let mut encoder = ResponsesSseEncoder::new();
    let frame = encoder.fallback_event("response.failed");
    let lines: Vec<&str> = frame.lines().filter(|line| !line.is_empty()).collect();
    assert_eq!(lines.len(), 2);
    assert_eq!(lines[0], "event: response.failed");
    assert!(lines[1].starts_with("data: "));
    assert!(frame.ends_with("\n\n"));
}

// ─── #294：官方 response.* 事件名对齐 ─────────────────────────────────────

/// AC-1：文本流全部事件名与 data.type 使用官方 `response.*` 前缀，无短名。
#[test]
fn ac1_text_stream_uses_official_response_prefixed_event_names() {
    let run = drive_str(&text_stream());
    assert_official_response_event_names(&run.frames);
    let types = event_types(&run.frames);
    for expected in [
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "response.content_part.added",
        "response.output_text.delta",
        "response.output_text.done",
        "response.content_part.done",
        "response.output_item.done",
        "response.completed",
    ] {
        assert!(
            types.iter().any(|event| event == expected),
            "缺官方事件 {expected}：{types:?}"
        );
    }
}

/// AC-2：工具调用与思考摘要事件使用官方 `response.*` 前缀，参数增量与生命周期保持。
#[test]
fn ac2_tool_and_reasoning_events_use_official_response_prefix() {
    let run = drive_str(&mixed_stream());
    assert_official_response_event_names(&run.frames);
    let types = event_types(&run.frames);
    for expected in [
        "response.output_item.added",
        "response.function_call_arguments.delta",
        "response.function_call_arguments.done",
        "response.output_item.done",
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_text.delta",
        "response.reasoning_summary_text.done",
        "response.reasoning_summary_part.done",
    ] {
        assert!(
            types.iter().any(|event| event == expected),
            "缺官方事件 {expected}：{types:?}"
        );
    }
}

/// AC-3：流中失败帧只发一帧官方 `response.failed`，不补 completed/[DONE]，无短名。
#[test]
fn ac3_failed_stream_uses_official_response_prefix_without_done() {
    let stream = format!(
        "{}{}{}",
        sse(
            "message_start",
            json!({
                "type": "message_start",
                "message": {"id": "msg_294", "model": "m", "usage": {"input_tokens": 1}}
            }),
        ),
        sse(
            "content_block_start",
            json!({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ),
        sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "半句"}
            }),
        ),
    );
    let run = drive_str(&stream);
    assert_official_response_event_names(&run.frames);
    assert_official_response_event_names(&run.failures);
    assert_eq!(run.failures.len(), 1, "失败帧只有一帧");
    assert_eq!(frame_event(&run.failures[0]), "response.failed");
    assert!(!run.frames.iter().any(|frame| frame.contains("[DONE]")));
    assert!(!event_types(&run.frames)
        .iter()
        .any(|event| event == "response.completed"));
}
