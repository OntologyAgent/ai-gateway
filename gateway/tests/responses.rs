//! WP06 黑盒验收（T019）：OpenAI Responses 入口（`POST /v1/responses`）**非流式**矩阵。
//!
//! 全部经**子进程网关** + 假上游，只断言 HTTP 形状与日志内容，不碰网关内部模块。
//!
//! 覆盖：非流式文本形状 / `instructions` 与 system 消息合并 / 工具调用往返
//! （`tools` → `function_call` → `function_call_output`）/
//! `max_output_tokens` 透传与 `max_tokens` 停止 → `incomplete` /
//! 上游 400·401·429·500 错误信封（保留状态码与 message 原文、URL 遮蔽）/
//! 网关 401·413·502·503 / 400 拒绝清单逐条 / 忽略清单的诊断 /
//! `x-request-id` / 不转发上游响应头 / UsageFact 口径 / 静态 token 模式零事件。
//!
//! 助手函数都在本文件内（`tests/common/mod.rs` 是共享夹具，不在本 WP 的写域内）：
//! 只把「POST /v1/responses」这一层薄封装加在这里，其余全部复用 `common`。
mod common;

use common::{
    assert_openai_error, chat_client, conversion_diagnostics, mock_upstream, observations,
    read_log, spawn_chat_gateway, spawn_gateway, usage_facts, TestGateway,
};
use serde_json::{json, Value};
use wiremock::{
    matchers::{body_string_contains, method},
    Mock, MockServer, ResponseTemplate,
};

/// 虚拟 key 库里的明文 key（只进请求头，不进日志）。
const KEY: &str = common::CHAT_KEY;

/// 一条典型的上游 Anthropic 消息响应（文本）。
const UPSTREAM_TEXT: &str = r#"{"id":"msg_1","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"你好"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;

// ─── 本文件的薄封装 ──────────────────────────────────────────────────────────

/// POST `/v1/responses`。返回 `(状态码, 响应体, x-request-id)`。
async fn post_responses(gw: &TestGateway, key: &str, body: &str) -> (u16, String, Option<String>) {
    let resp = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(body.to_string())
        .send()
        .await
        .expect("send responses request");
    let status = resp.status().as_u16();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .map(|v| v.to_str().unwrap_or_default().to_string());
    let text = resp.text().await.unwrap_or_default();
    (status, text, request_id)
}

/// 挂一个「200 + 固定 Anthropic 消息」的假上游。
async fn mount_message(up: &MockServer, body: &str) {
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(body.as_bytes().to_vec(), "application/json"),
        )
        .mount(up)
        .await;
}

/// 诊断代码列表。
fn diag_codes(log: &str) -> Vec<String> {
    conversion_diagnostics(log)
        .iter()
        .filter_map(|line| {
            line.get("fields")
                .and_then(|f| f.get("code"))
                .and_then(|c| c.as_str())
                .map(str::to_string)
        })
        .collect()
}

/// 等旁路队列落盘后取 UsageFact。
async fn facts_of(gw: &TestGateway) -> Vec<Value> {
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    usage_facts(&read_log(gw).await)
}

/// 上游收到的第一个请求体。
async fn upstream_body(up: &MockServer) -> Value {
    let received = up.received_requests().await.expect("received requests");
    assert_eq!(received.len(), 1, "上游应当恰好收到一次请求");
    serde_json::from_slice(&received[0].body).expect("上游请求体是 JSON")
}

// ─── 非流式文本 ──────────────────────────────────────────────────────────────

/// 非流式文本：客户端拿到合法 `response` 对象，且不转发上游响应头。
#[tokio::test]
async fn non_stream_text_returns_response_object() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .insert_header("x-upstream-only", "leak-me")
                .set_body_raw(UPSTREAM_TEXT.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = r#"{"model":"gpt-5","input":"你好"}"#;
    let (status, resp_body, request_id) = post_responses(&gw, KEY, body).await;
    assert_eq!(status, 200, "body={resp_body}");
    assert!(request_id.is_some(), "响应必须带 x-request-id");

    let v: Value = serde_json::from_str(&resp_body).expect("响应是 JSON");
    assert_eq!(v["object"], json!("response"));
    assert_eq!(v["id"], json!("msg_1"), "id 用上游 id 原样，不编造");
    assert_eq!(v["model"], json!("claude-x"), "model 用上游实际模型");
    assert_eq!(v["status"], json!("completed"));
    assert!(
        v["created_at"].as_u64().expect("created_at 是整数") > 1_700_000_000,
        "created_at 必须是网关当前时间: {v}"
    );

    // 一个文本块 = 一个 message item，id 可回溯到上游。
    let output = v["output"].as_array().expect("output 是数组");
    assert_eq!(output.len(), 1);
    assert_eq!(output[0]["type"], json!("message"));
    assert_eq!(output[0]["id"], json!("msg_1_msg_0"));
    assert_eq!(output[0]["role"], json!("assistant"));
    assert_eq!(output[0]["status"], json!("completed"));
    assert_eq!(output[0]["content"][0]["type"], json!("output_text"));
    assert_eq!(output[0]["content"][0]["text"], json!("你好"));
    assert_eq!(output[0]["content"][0]["annotations"], json!([]));

    // usage 走 OpenAI 语义（input_tokens 含缓存）。
    assert_eq!(v["usage"]["input_tokens"], json!(10));
    assert_eq!(v["usage"]["output_tokens"], json!(7));
    assert_eq!(v["usage"]["total_tokens"], json!(17));
    assert_eq!(
        v["usage"]["input_tokens_details"]["cached_tokens"],
        json!(0)
    );

    // 不做托管状态；回显字段写 null 不省略。
    assert!(v["previous_response_id"].is_null());
    assert_eq!(v["store"], json!(false));
    assert!(v["error"].is_null());
    assert!(v["incomplete_details"].is_null());
    for key in [
        "instructions",
        "tools",
        "tool_choice",
        "metadata",
        "truncation",
        "user",
    ] {
        assert!(v.get(key).is_some(), "缺字段：{key}");
        assert!(v[key].is_null(), "应为 null：{key}");
    }

    // 上游响应头不得转发给客户端。
    let resp = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(body.to_string())
        .send()
        .await
        .expect("second request");
    assert_eq!(resp.status().as_u16(), 200);
    assert!(
        resp.headers().get("x-upstream-only").is_none(),
        "不许转发上游响应头"
    );
}

/// 非流式验收证据：一次正常文本请求（完整 response 对象 + 上游请求记录）
/// 与长度截断、内容拒答两种结束场景（状态、不完整原因与输出上限传递）。
#[tokio::test]
async fn non_stream_full_response_and_three_stop_scenarios() {
    let (up, base) = mock_upstream().await;
    let normal_marker = format!("normal-{}", uuid::Uuid::new_v4().simple());
    let length_marker = format!("length-{}", uuid::Uuid::new_v4().simple());
    let refusal_marker = format!("refusal-{}", uuid::Uuid::new_v4().simple());
    // 按输入正文区分三种上游响应，模拟可控上游。
    Mock::given(method("POST"))
        .and(body_string_contains(normal_marker.as_str()))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(UPSTREAM_TEXT.as_bytes().to_vec(), "application/json"),
        )
        .with_priority(1)
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .and(body_string_contains(length_marker.as_str()))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            r#"{"id":"msg_len","model":"claude-x","content":[{"type":"text","text":"截断"}],"stop_reason":"max_tokens","usage":{"input_tokens":5,"output_tokens":9}}"#
                .as_bytes()
                .to_vec(),
            "application/json",
        ))
        .with_priority(1)
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .and(body_string_contains(refusal_marker.as_str()))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            r#"{"id":"msg_ref","model":"claude-x","content":[],"stop_reason":"refusal","usage":{"input_tokens":5,"output_tokens":0}}"#
                .as_bytes()
                .to_vec(),
            "application/json",
        ))
        .with_priority(1)
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // ① 正常结束：完整 response 对象 + 上游请求记录。
    let normal_body = json!({
        "model": "gpt-5",
        "instructions": "be brief",
        "input": [
            {"role": "system", "content": "rule one"},
            {"role": "user", "content": normal_marker}
        ]
    })
    .to_string();
    let (status, resp_body, _) = post_responses(&gw, KEY, &normal_body).await;
    assert_eq!(status, 200, "body={resp_body}");
    let v: Value = serde_json::from_str(&resp_body).expect("响应是 JSON");
    for key in [
        "id",
        "object",
        "created_at",
        "status",
        "model",
        "output",
        "usage",
        "incomplete_details",
        "error",
        "instructions",
        "tools",
        "tool_choice",
        "temperature",
        "top_p",
        "parallel_tool_calls",
        "metadata",
        "previous_response_id",
        "store",
        "truncation",
        "user",
    ] {
        assert!(v.get(key).is_some(), "response 缺字段：{key}");
    }
    assert_eq!(v["object"], json!("response"));
    assert_eq!(v["id"], json!("msg_1"), "id 用上游 id 原样");
    assert_eq!(v["status"], json!("completed"));
    assert_eq!(v["model"], json!("claude-x"), "model 用上游实际模型");
    assert!(
        v["created_at"].as_u64().expect("created_at 是整数") > 1_700_000_000,
        "created_at 是当前 Unix 秒: {v}"
    );
    assert_eq!(v["instructions"], json!("be brief"), "回显系统指令");
    assert!(v["error"].is_null(), "成功响应 error 为 null");
    assert!(
        v["incomplete_details"].is_null(),
        "完成响应 incomplete_details 为 null"
    );
    assert!(v["previous_response_id"].is_null());
    assert_eq!(v["store"], json!(false));
    let output = v["output"].as_array().expect("output 是数组");
    assert_eq!(output.len(), 1);
    assert_eq!(output[0]["type"], json!("message"));
    assert_eq!(output[0]["role"], json!("assistant"));
    assert_eq!(output[0]["status"], json!("completed"));
    assert_eq!(output[0]["content"][0]["type"], json!("output_text"));
    assert_eq!(output[0]["content"][0]["text"], json!("你好"));
    assert_eq!(output[0]["content"][0]["annotations"], json!([]));
    assert_eq!(v["usage"]["input_tokens"], json!(10));
    assert_eq!(v["usage"]["output_tokens"], json!(7));
    assert_eq!(v["usage"]["total_tokens"], json!(17));
    let received = up.received_requests().await.expect("received requests");
    assert_eq!(received.len(), 1, "首轮上游恰好收到一次请求");
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求体是 JSON");
    assert_eq!(sent["model"], json!("gpt-5"));
    assert_eq!(sent["max_tokens"], json!(4096), "缺省输出上限用默认值");
    let system = sent["system"].as_str().expect("上游有 system 字符串");
    let instructions = system.find("be brief").expect("instructions 进 system");
    let rule = system.find("rule one").expect("system 消息进 system");
    assert!(instructions < rule, "instructions 在 system 最前：{system}");
    let messages = sent["messages"].as_array().expect("messages");
    assert_eq!(messages.len(), 1, "system 消息不进 messages");
    assert_eq!(messages[0]["role"], json!("user"));
    assert_eq!(messages[0]["content"][0]["text"], json!(normal_marker));

    // ② 达到输出上限：incomplete + max_output_tokens，且输出上限原样传上游。
    let length_body = json!({
        "model": "gpt-5",
        "input": length_marker,
        "max_output_tokens": 42
    })
    .to_string();
    let (status, resp_body, _) = post_responses(&gw, KEY, &length_body).await;
    assert_eq!(status, 200, "body={resp_body}");
    let v: Value = serde_json::from_str(&resp_body).expect("JSON");
    assert_eq!(v["status"], json!("incomplete"), "截断不得报 completed");
    assert_eq!(
        v["incomplete_details"]["reason"],
        json!("max_output_tokens")
    );
    assert!(v["error"].is_null());
    assert_eq!(v["output"][0]["type"], json!("message"));
    assert_eq!(v["output"][0]["content"][0]["text"], json!("截断"));
    let received = up.received_requests().await.expect("received requests");
    assert_eq!(received.len(), 2);
    let sent: Value = serde_json::from_slice(&received[1].body).expect("上游请求体是 JSON");
    assert_eq!(
        sent["max_tokens"],
        json!(42),
        "max_output_tokens 原样传上游"
    );

    // ③ 内容安全拒答：incomplete + content_filter，不得报 completed。
    let refusal_body = json!({"model": "gpt-5", "input": refusal_marker}).to_string();
    let (status, resp_body, _) = post_responses(&gw, KEY, &refusal_body).await;
    assert_eq!(status, 200, "body={resp_body}");
    let v: Value = serde_json::from_str(&resp_body).expect("JSON");
    assert_eq!(v["status"], json!("incomplete"), "拒答不得报 completed");
    assert_eq!(v["incomplete_details"]["reason"], json!("content_filter"));
    assert!(v["error"].is_null());
    assert!(
        v["output"].as_array().expect("output 是数组").is_empty(),
        "拒答无文本块"
    );
    let received = up.received_requests().await.expect("received requests");
    assert_eq!(received.len(), 3);
    let sent: Value = serde_json::from_slice(&received[2].body).expect("上游请求体是 JSON");
    assert_eq!(sent["max_tokens"], json!(4096));
}

/// `instructions` 与 system / developer 消息合并进上游顶层 `system`，`instructions` 在最前。
#[tokio::test]
async fn instructions_and_system_messages_merge_into_upstream_system() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = r#"{"model":"gpt-5","instructions":"be brief","input":[{"role":"system","content":"rule one"},{"role":"user","content":"hi"}]}"#;
    let (status, resp_body, _) = post_responses(&gw, KEY, body).await;
    assert_eq!(status, 200, "body={resp_body}");

    let sent = upstream_body(&up).await;
    let system = sent["system"].as_str().expect("上游必须有 system 字符串");
    let instructions = system
        .find("be brief")
        .expect("instructions 必须在 system 里");
    let rule = system
        .find("rule one")
        .expect("system 消息必须在 system 里");
    assert!(instructions < rule, "instructions 必须在最前：{system}");
    // 消息列表里只剩那条 user。
    assert_eq!(sent["messages"].as_array().expect("messages").len(), 1);
    assert_eq!(sent["messages"][0]["role"], json!("user"));
    assert_eq!(sent["model"], json!("gpt-5"), "模型原样转发");
}

/// `max_output_tokens` 原样成为上游 `max_tokens`。
#[tokio::test]
async fn max_output_tokens_is_forwarded_as_max_tokens() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, resp_body, _) = post_responses(
        &gw,
        KEY,
        r#"{"model":"gpt-5","input":"hi","max_output_tokens":42}"#,
    )
    .await;
    assert_eq!(status, 200, "body={resp_body}");
    assert_eq!(upstream_body(&up).await["max_tokens"], json!(42));
}

/// 上游 `max_tokens` 停止 → `status: incomplete` + `incomplete_details.reason`。
#[tokio::test]
async fn max_tokens_stop_becomes_incomplete() {
    let (up, base) = mock_upstream().await;
    mount_message(
        &up,
        r#"{"id":"msg_2","model":"claude-x","content":[{"type":"text","text":"截断"}],"stop_reason":"max_tokens","usage":{"input_tokens":5,"output_tokens":9}}"#,
    )
    .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, resp_body, _) =
        post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 200, "body={resp_body}");
    let v: Value = serde_json::from_str(&resp_body).expect("JSON");
    assert_eq!(v["status"], json!("incomplete"));
    assert_eq!(
        v["incomplete_details"]["reason"],
        json!("max_output_tokens")
    );
}

/// 上游内容安全拒答（`stop_reason: refusal`）→ `incomplete` + `content_filter`。
///
/// 回归：以前落 `completed`，客户端看到「成功但内容为空」，把拒答误当成功。
#[tokio::test]
async fn refusal_stop_becomes_incomplete_with_content_filter() {
    let (up, base) = mock_upstream().await;
    mount_message(
        &up,
        r#"{"id":"msg_ref","model":"claude-x","content":[],"stop_reason":"refusal","usage":{"input_tokens":5,"output_tokens":0}}"#,
    )
    .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, resp_body, _) =
        post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 200, "body={resp_body}");
    let v: Value = serde_json::from_str(&resp_body).expect("JSON");
    assert_eq!(
        v["status"],
        json!("incomplete"),
        "拒答不能落 completed: {v}"
    );
    assert_eq!(v["incomplete_details"]["reason"], json!("content_filter"));
}

// ─── 工具调用往返 ────────────────────────────────────────────────────────────

/// 工具定义 → 上游 `tools`；上游 `tool_use` → `function_call` item。
#[tokio::test]
async fn tool_definitions_and_tool_use_convert_both_directions() {
    let (up, base) = mock_upstream().await;
    mount_message(
        &up,
        r#"{"id":"msg_3","model":"claude-x","content":[{"type":"tool_use","id":"toolu_1","name":"get_weather","input":{"city":"北京"}}],"stop_reason":"tool_use","usage":{"input_tokens":12,"output_tokens":4}}"#,
    )
    .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = r#"{"model":"gpt-5","input":"天气","tools":[{"type":"function","name":"get_weather","parameters":{"type":"object","properties":{"city":{"type":"string"}}}}]}"#;
    let (status, resp_body, _) = post_responses(&gw, KEY, body).await;
    assert_eq!(status, 200, "body={resp_body}");

    // 上游：工具定义被转换（扁平 Responses 形状 → Anthropic `input_schema`）。
    let sent = upstream_body(&up).await;
    let tools = sent["tools"].as_array().expect("上游必须有 tools");
    assert_eq!(tools.len(), 1);
    assert_eq!(tools[0]["name"], json!("get_weather"));
    assert_eq!(tools[0]["input_schema"]["type"], json!("object"));

    // 下游：tool_use → function_call，id 与 call_id 都用上游 tool_use.id 原样。
    let v: Value = serde_json::from_str(&resp_body).expect("JSON");
    assert_eq!(v["status"], json!("completed"), "tool_use 也完成");
    let item = &v["output"][0];
    assert_eq!(item["type"], json!("function_call"));
    assert_eq!(item["id"], json!("toolu_1"));
    assert_eq!(item["call_id"], json!("toolu_1"));
    assert_eq!(item["name"], json!("get_weather"));
    assert_eq!(item["status"], json!("completed"));
    let arguments = item["arguments"].as_str().expect("arguments 是字符串");
    let parsed: Value = serde_json::from_str(arguments).expect("arguments 是字符串化 JSON");
    assert_eq!(parsed["city"], json!("北京"));
}

/// `function_call` + `function_call_output` 输入项 → 上游 `tool_use` + `tool_result` 块。
#[tokio::test]
async fn function_call_and_output_items_become_tool_blocks() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = json!({
        "model": "gpt-5",
        "input": [
            {"role": "user", "content": "天气"},
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "get_weather",
                "arguments": json!({"city": "北京"}).to_string()
            },
            {"type": "function_call_output", "call_id": "call_1", "output": "晴 25 度"}
        ]
    })
    .to_string();
    let (status, resp_body, _) = post_responses(&gw, KEY, &body).await;
    assert_eq!(status, 200, "body={resp_body}");

    let sent = upstream_body(&up).await;
    let messages = sent["messages"].as_array().expect("messages");
    // user → assistant(tool_use) → user(tool_result)
    let kinds: Vec<String> = messages
        .iter()
        .flat_map(|m| {
            m["content"]
                .as_array()
                .map(|blocks| {
                    blocks
                        .iter()
                        .filter_map(|b| b["type"].as_str().map(str::to_string))
                        .collect::<Vec<_>>()
                })
                .unwrap_or_default()
        })
        .collect();
    assert!(kinds.contains(&"tool_use".to_string()), "{kinds:?}");
    assert!(kinds.contains(&"tool_result".to_string()), "{kinds:?}");

    // tool_use 带 id 与入参对象；tool_result 用同一个 id 配对。
    let tool_use = messages
        .iter()
        .flat_map(|m| m["content"].as_array().cloned().unwrap_or_default())
        .find(|b| b["type"] == json!("tool_use"))
        .expect("有 tool_use");
    assert_eq!(tool_use["id"], json!("call_1"), "call_id 原样进上游");
    assert_eq!(tool_use["name"], json!("get_weather"));
    assert_eq!(tool_use["input"]["city"], json!("北京"));

    let tool_result = messages
        .iter()
        .flat_map(|m| m["content"].as_array().cloned().unwrap_or_default())
        .find(|b| b["type"] == json!("tool_result"))
        .expect("有 tool_result");
    assert_eq!(tool_result["tool_use_id"], json!("call_1"));
    assert_eq!(tool_result["content"], json!("晴 25 度"));
}

/// 完整往返：工具定义 → 上游 `tool_use` → `function_call` → `function_call_output`
/// → 上游 `tool_result` → 最终文本回答；核对两轮响应、上游请求记录与调用编号一致。
#[tokio::test]
async fn tool_call_roundtrip_completes_with_final_text_answer() {
    let (up, base) = mock_upstream().await;
    let final_text = r#"{"id":"msg_4","model":"claude-x","content":[{"type":"text","text":"北京晴 25 度"}],"stop_reason":"end_turn","usage":{"input_tokens":15,"output_tokens":6}}"#;
    // 次轮请求带 `tool_result`：优先返回最终文本；首轮返回工具调用意图。
    Mock::given(method("POST"))
        .and(body_string_contains("\"type\":\"tool_result\""))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(final_text.as_bytes().to_vec(), "application/json"),
        )
        .with_priority(1)
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            r#"{"id":"msg_3","model":"claude-x","content":[{"type":"tool_use","id":"toolu_1","name":"get_weather","input":{"city":"北京"}}],"stop_reason":"tool_use","usage":{"input_tokens":12,"output_tokens":4}}"#
                .as_bytes()
                .to_vec(),
            "application/json",
        ))
        .with_priority(2)
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let tools = json!([{
        "type": "function",
        "name": "get_weather",
        "description": "查天气",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
    }]);
    // ① 首轮：带工具定义请求，上游返回 tool_use。
    let first_body = json!({
        "model": "gpt-5",
        "input": "北京天气",
        "tools": tools
    })
    .to_string();
    let (status, first_resp, _) = post_responses(&gw, KEY, &first_body).await;
    assert_eq!(status, 200, "body={first_resp}");
    let first: Value = serde_json::from_str(&first_resp).expect("首轮响应是 JSON");
    assert_eq!(first["object"], json!("response"));
    assert_eq!(first["status"], json!("completed"), "tool_use 也完成");
    assert!(first["error"].is_null());
    assert!(first["incomplete_details"].is_null());
    let first_output = first["output"].as_array().expect("output 是数组");
    assert_eq!(first_output.len(), 1, "单工具调用：{first}");
    let item = &first_output[0];
    assert_eq!(item["type"], json!("function_call"));
    let call_id = item["call_id"].as_str().expect("function_call 带 call_id");
    assert_eq!(call_id, "toolu_1", "调用编号与上游意图一致");
    assert_eq!(item["id"], json!(call_id));
    assert_eq!(item["name"], json!("get_weather"));
    assert_eq!(item["status"], json!("completed"));
    let arguments = item["arguments"]
        .as_str()
        .expect("arguments 是 JSON 字符串");
    let parsed: Value = serde_json::from_str(arguments).expect("arguments 必须是合法 JSON 字符串");
    assert_eq!(parsed, json!({"city": "北京"}));

    // 上游第一轮收到转换后的工具定义（扁平 Responses 形状 → Anthropic input_schema）。
    let received = up.received_requests().await.expect("received requests");
    assert_eq!(received.len(), 1, "首轮上游恰好收到一次请求");
    let first_upstream: Value =
        serde_json::from_slice(&received[0].body).expect("上游请求体是 JSON");
    let tool = &first_upstream["tools"][0];
    assert_eq!(tool["name"], json!("get_weather"));
    assert_eq!(tool["description"], json!("查天气"));
    assert_eq!(tool["input_schema"]["type"], json!("object"));
    assert_eq!(tool["input_schema"]["required"], json!(["city"]));
    assert_eq!(
        tool["input_schema"]["properties"]["city"]["type"],
        json!("string")
    );

    // ② 次轮：把函数调用项与函数调用输出项（同一调用编号）回传。
    let second_body = json!({
        "model": "gpt-5",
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
    let (status, second_resp, _) = post_responses(&gw, KEY, &second_body).await;
    assert_eq!(status, 200, "body={second_resp}");
    let second: Value = serde_json::from_str(&second_resp).expect("次轮响应是 JSON");
    assert_eq!(second["object"], json!("response"));
    assert_eq!(second["id"], json!("msg_4"), "次轮 id 用次轮上游 id");
    assert_eq!(second["status"], json!("completed"));
    assert!(second["error"].is_null());
    assert!(second["incomplete_details"].is_null());
    let second_output = second["output"].as_array().expect("output 是数组");
    assert_eq!(second_output.len(), 1, "最终回答只有一个文本项: {second}");
    assert!(
        second_output
            .iter()
            .all(|item| item["type"] != json!("function_call")),
        "最终回答不再要求继续调用同一工具: {second}"
    );
    let message = &second_output[0];
    assert_eq!(message["type"], json!("message"));
    assert_eq!(message["role"], json!("assistant"));
    assert_eq!(message["status"], json!("completed"));
    assert_eq!(message["content"][0]["type"], json!("output_text"));
    assert_eq!(message["content"][0]["text"], json!("北京晴 25 度"));
    assert_eq!(second["usage"]["input_tokens"], json!(15));
    assert_eq!(second["usage"]["output_tokens"], json!(6));
    assert_eq!(second["usage"]["total_tokens"], json!(21));

    // 上游第二轮收到对应的工具调用块与工具结果块，调用编号一致。
    let received = up.received_requests().await.expect("received requests");
    assert_eq!(received.len(), 2, "两轮各一次上游请求");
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
        .expect("上游收到 tool_use 块");
    assert_eq!(tool_use["id"], json!(call_id), "往返调用编号一致");
    assert_eq!(tool_use["name"], json!("get_weather"));
    assert_eq!(tool_use["input"], json!({"city": "北京"}));
    let tool_result = blocks
        .iter()
        .find(|b| b["type"] == json!("tool_result"))
        .expect("上游收到 tool_result 块");
    assert_eq!(
        tool_result["tool_use_id"],
        json!(call_id),
        "工具结果调用编号与工具调用匹配"
    );
    assert_eq!(tool_result["content"], json!("晴 25 度"));
}

// ─── 上游错误 ────────────────────────────────────────────────────────────────

/// 上游错误：保留状态码与 message 原文，只换信封；URL 被遮蔽。
#[tokio::test]
async fn upstream_error_envelopes_keep_status_and_message_and_mask_urls() {
    for (upstream_status, error_type) in [
        (400u16, "invalid_request_error"),
        (401, "authentication_error"),
        (429, "rate_limit_error"),
        (500, "api_error"),
    ] {
        let (up, base) = mock_upstream().await;
        Mock::given(method("POST"))
            .respond_with(
                ResponseTemplate::new(upstream_status).set_body_raw(
                    json!({
                        "type": "error",
                        "error": {
                            "type": error_type,
                            "message": "boom at https://api.example.com/v1/messages?key=abc"
                        }
                    })
                    .to_string()
                    .into_bytes(),
                    "application/json",
                ),
            )
            .mount(&up)
            .await;
        let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

        let (status, body, request_id) =
            post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
        assert_eq!(status, upstream_status, "保留上游状态码；body={body}");
        assert!(request_id.is_some(), "上游错误也要带 x-request-id");
        let v = assert_openai_error(&body);
        assert_eq!(v["error"]["type"], json!(error_type), "错误类型走映射表");
        let message = v["error"]["message"].as_str().expect("message 是字符串");
        assert!(
            !message.contains("api.example.com"),
            "URL 必须遮蔽：{message}"
        );
        assert!(message.contains("[redacted-url]"), "{message}");
        assert!(message.contains("boom at"), "message 原文保留：{message}");
    }
}

/// 上游 3xx 原样透传（不再变成 502）。
#[tokio::test]
async fn upstream_redirect_is_passed_through() {
    let (up, base) = mock_upstream().await;
    let location = "https://evil.example/leak";
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(302)
                .insert_header("location", location)
                .set_body_raw(b"redirect-body".to_vec(), "text/plain"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let resp = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(r#"{"model":"gpt-5","input":"hi"}"#)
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

// ─── 网关自身拒绝 ────────────────────────────────────────────────────────────

/// 网关 401 与 413：OpenAI 错误信封，且不接触上游。
#[tokio::test]
async fn gateway_rejections_401_and_413_use_openai_error_envelope() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // 401：错 token。
    let (status, body, request_id) =
        post_responses(&gw, "wrong-token", r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 401);
    assert!(request_id.is_some(), "401 必须带 x-request-id");
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("authentication_error"));

    // 413：请求体超限。按 Content-Length 预检就拒，客户端可能拿到 413 也可能被断连。
    let oversized = vec![b'a'; (64 << 20) + 1];
    match chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(oversized)
        .send()
        .await
    {
        Ok(resp) => {
            assert_eq!(resp.status().as_u16(), 413);
            assert!(
                resp.headers().get("x-request-id").is_some(),
                "413 应带 x-request-id"
            );
            let text = resp.text().await.unwrap_or_default();
            let v = assert_openai_error(&text);
            assert_eq!(v["error"]["type"], json!("invalid_request_error"));
        }
        Err(e) => assert!(
            e.is_connect() || e.is_body() || e.is_request(),
            "意外的错误类型: {e:?}"
        ),
    }

    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "401 / 413 不得接触上游"
    );
}

/// 网关 502 与 503：OpenAI 错误信封。
#[tokio::test]
async fn gateway_rejections_502_and_503_use_openai_error_envelope() {
    // 上游不可达 → 502。
    let (_db, gw) = spawn_chat_gateway("http://127.0.0.1:1", &[]).await;
    let (status, body, request_id) =
        post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 502, "body={body}");
    assert!(request_id.is_some(), "502 必须带 x-request-id");
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("api_error"));
    assert_eq!(v["error"]["message"], json!("upstream unreachable"));

    // 熔断打开 → 503。
    let (_db2, gw2) = spawn_chat_gateway(
        "http://127.0.0.1:1",
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ],
    )
    .await;
    let (status, body, _) = post_responses(&gw2, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 502, "第一次应当是上游连不上: {body}");
    let (status, body, request_id) =
        post_responses(&gw2, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 503, "熔断打开后必须快速失败: {body}");
    assert!(request_id.is_some(), "503 必须带 x-request-id");
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("api_error"));
    assert_eq!(v["error"]["code"], json!("circuit_open"));
}

// ─── 400 拒绝清单逐条 ────────────────────────────────────────────────────────

/// 每一条不支持的请求都点名 400，并留一条稳定诊断码；都不接触上游。
#[tokio::test]
async fn rejection_list_each_entry_is_400_with_its_own_diagnostic() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // (请求体, 期望的诊断码)
    let cases: [(&str, &str); 19] = [
        ("not json at all", "body_not_json"),
        ("[1,2,3]", "body_not_object"),
        (r#"{"input":"hi"}"#, "model_missing"),
        (r#"{"model":123,"input":"hi"}"#, "model_not_string"),
        (r#"{"model":"gpt-5"}"#, "input_missing"),
        (
            r#"{"model":"gpt-5","input":"hi","previous_response_id":"resp_1"}"#,
            "previous_response_id_rejected",
        ),
        (
            r#"{"model":"gpt-5","input":"hi","conversation":{"id":"conv_1"}}"#,
            "conversation_rejected",
        ),
        (
            r#"{"model":"gpt-5","input":"hi","background":true}"#,
            "background_rejected",
        ),
        (
            r#"{"model":"gpt-5","input":"hi","text":{"format":{"type":"json_schema"}}}"#,
            "text_format_rejected",
        ),
        (
            r#"{"model":"gpt-5","input":"hi","prompt":{"id":"pmpt_1"}}"#,
            "prompt_rejected",
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tools":[{"type":"web_search"}]}"#,
            "hosted_tool_rejected",
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tools":[{"type":"custom","name":"f"}]}"#,
            "custom_tool_rejected",
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tools":[{"type":"brand_new_tool"}]}"#,
            "unsupported_tool_type",
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tools":[{"type":"function","parameters":{}}]}"#,
            "tool_name_missing",
        ),
        (
            r#"{"model":"gpt-5","input":[{"type":"item_reference","id":"msg_1"}]}"#,
            "item_reference_rejected",
        ),
        (
            r#"{"model":"gpt-5","input":[{"type":"reasoning","id":"rs_1"}]}"#,
            "reasoning_item_rejected",
        ),
        (
            r#"{"model":"gpt-5","input":[{"role":"user","content":[{"type":"input_image","image_url":"http://x/i.png"}]}]}"#,
            "multimodal_rejected",
        ),
        (
            r#"{"model":"gpt-5","input":[{"role":"tool","content":"hi"}]}"#,
            "role_unsupported",
        ),
        (
            r#"{"model":"gpt-5","input":[{"type":"brand_new_item"}]}"#,
            "unknown_item_type",
        ),
    ];

    for (body, expect_code) in cases {
        let (status, resp_body, request_id) = post_responses(&gw, KEY, body).await;
        assert_eq!(status, 400, "body={body} resp={resp_body}");
        assert!(request_id.is_some(), "400 必须带 x-request-id；body={body}");
        let v = assert_openai_error(&resp_body);
        assert_eq!(
            v["error"]["type"],
            json!("invalid_request_error"),
            "body={body}"
        );
        let codes = diag_codes(&read_log(&gw).await);
        assert!(
            codes.iter().any(|code| code == expect_code),
            "body={body} 期望诊断 {expect_code}，实际 {codes:?}"
        );
    }

    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "400 不得接触上游"
    );
}

/// 未知顶层字段：**忽略并记诊断**（不是 400），且字段名与值都不进日志与响应。
#[tokio::test]
async fn unknown_top_level_field_is_ignored_with_diagnostic() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, resp_body, _) = post_responses(
        &gw,
        KEY,
        r#"{"model":"gpt-5","input":"hi","future_parameter":{"a":1}}"#,
    )
    .await;
    assert_eq!(status, 200, "未知字段能安全忽略：{resp_body}");

    let log = read_log(&gw).await;
    let codes = diag_codes(&log);
    assert!(
        codes.iter().any(|code| code == "unknown_parameter"),
        "必须留痕：{codes:?}"
    );
    // 路径固定是 body（结构位置），不含客户端写的字段名。
    let paths: Vec<String> = conversion_diagnostics(&log)
        .iter()
        .filter_map(|line| {
            line.get("fields")
                .and_then(|f| f.get("path"))
                .and_then(|c| c.as_str())
                .map(str::to_string)
        })
        .collect();
    assert!(paths.iter().any(|p| p == "body"), "{paths:?}");
    assert!(
        !log.contains("future_parameter"),
        "客户端字段名不许进日志：{log}"
    );

    // 上游确实收到了请求（忽略而不是拒绝）。
    assert_eq!(up.received_requests().await.unwrap().len(), 1);
}

/// 400 的 `param` 是结构性字段路径，不含客户端写的字段名与字段值。
#[tokio::test]
async fn rejection_param_is_structural_and_never_leaks_client_field_names() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, body, _) = post_responses(
        &gw,
        KEY,
        r#"{"model":"gpt-5","input":"hi","previous_response_id":"resp_1"}"#,
    )
    .await;
    assert_eq!(status, 400, "body={body}");
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["param"], json!("previous_response_id"));

    // 未知字段：忽略 + 诊断，但路径是 `body` 这类结构性位置，不带客户端写的名字。
    let (status, body, _) = post_responses(
        &gw,
        KEY,
        r#"{"model":"gpt-5","input":"hi","super_secret_custom_flag":true}"#,
    )
    .await;
    assert_eq!(status, 200, "未知字段可安全忽略：{body}");
    assert!(
        !body.contains("super_secret_custom_flag"),
        "不许把客户端字段名回显出去：{body}"
    );
    let log = read_log(&gw).await;
    assert!(
        !log.contains("super_secret_custom_flag"),
        "不许把客户端字段名写进日志"
    );
}

// ─── 忽略清单的诊断 ──────────────────────────────────────────────────────────

/// 能安全忽略的字段：忽略但每条都留诊断（静默丢字段是红线）。
#[tokio::test]
async fn ignored_fields_each_produce_a_diagnostic() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = r#"{"model":"gpt-5","input":"hi",
        "metadata":{"k":"v"},"store":true,"include":["reasoning.encrypted_content"],
        "truncation":"auto","user":"u-1","service_tier":"auto",
        "prompt_cache_key":"pc-1","safety_identifier":"s-1","top_logprobs":2,
        "parallel_tool_calls":true,"reasoning":{"effort":"turbo"}}"#;
    let (status, resp_body, _) = post_responses(&gw, KEY, body).await;
    assert_eq!(status, 200, "忽略字段不该拒绝请求：{resp_body}");

    let codes = diag_codes(&read_log(&gw).await);
    for expect in [
        "metadata_dropped",
        "store_dropped",
        "include_dropped",
        "truncation_dropped",
        "user_dropped",
        "service_tier_dropped",
        "prompt_cache_key_dropped",
        "safety_identifier_dropped",
        "top_logprobs_dropped",
        "parallel_tool_calls_dropped",
        "reasoning_config_ignored",
    ] {
        assert!(
            codes.iter().any(|c| c == expect),
            "缺诊断 {expect}：{codes:?}"
        );
    }

    // 诊断行里不得出现客户端给的值。
    let log = read_log(&gw).await;
    assert!(!log.contains("pc-1"), "prompt_cache_key 的值不许进日志");
    assert!(!log.contains("s-1"), "safety_identifier 的值不许进日志");

    // 回显：metadata / truncation / user 原样回给客户端（不做托管状态但能回显）。
    let v: Value = serde_json::from_str(&resp_body).expect("JSON");
    assert_eq!(v["metadata"], json!({"k": "v"}));
    assert_eq!(v["truncation"], json!("auto"));
    assert_eq!(v["user"], json!("u-1"));
    assert_eq!(v["store"], json!(false), "store 恒为 false");
}

// ─── 观测与用量 ──────────────────────────────────────────────────────────────

/// 一次请求一条观测行、一条 UsageFact；字段口径与 chat 入口一致。
#[tokio::test]
async fn usage_fact_records_provider_model_tokens_and_status() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, body, _) = post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 200, "body={body}");

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "一次请求只能有一条 UsageFact");
    let fact = &facts[0];
    assert_eq!(fact["status_code"], json!(200));
    assert_eq!(fact["model"], json!("claude-x"), "model 用上游实际模型");
    assert_eq!(fact["provider"], json!("127.0.0.1"));
    assert_eq!(fact["tokens_in"], json!(10));
    assert_eq!(fact["tokens_out"], json!(7));
    assert_eq!(fact["usage_state"], json!("captured"));
    assert_eq!(fact["tenant_id"], json!("t1"));

    let log = read_log(&gw).await;
    let rows = observations(&log);
    assert_eq!(rows.len(), 1, "一次请求只能有一条观测行");
    assert_eq!(rows[0]["fields"]["path"], json!("/v1/responses"));
    assert_eq!(rows[0]["fields"]["status"], json!(200));
}

/// 静态 token 模式：零 UsageFact，但仍有一条观测行。
#[tokio::test]
async fn static_token_mode_emits_no_usage_fact() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    // 不配 GATEWAY_KEYS_STORE → 静态 token 模式（没有身份）。
    let gw = spawn_gateway(&base, &[]).await;

    let (status, body, _) =
        post_responses(&gw, &gw.gateway_token, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 200, "body={body}");

    let facts = facts_of(&gw).await;
    assert!(
        facts.is_empty(),
        "静态 token 模式不得落 UsageFact: {facts:?}"
    );
    assert_eq!(
        observations(&read_log(&gw).await).len(),
        1,
        "静态 token 模式仍要有一条观测行"
    );
}

/// 观测行与诊断行都不含凭证、请求正文与工具参数/结果正文。
#[tokio::test]
async fn logs_never_contain_secrets_or_request_content() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let secret = "user-secret-payload-0123456789";
    let arg_marker = format!("arg-{}", uuid::Uuid::new_v4().simple());
    let output_marker = format!("out-{}", uuid::Uuid::new_v4().simple());
    let body = json!({
        "model": "gpt-5",
        "input": [
            {"role": "user", "content": secret},
            {
                "type": "function_call",
                "call_id": "call_leak",
                "name": "lookup",
                "arguments": json!({"token": arg_marker}).to_string()
            },
            {"type": "function_call_output", "call_id": "call_leak", "output": output_marker}
        ],
        "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]
    })
    .to_string();
    let (status, _, _) = post_responses(&gw, KEY, &body).await;
    assert_eq!(status, 200);

    let log = read_log(&gw).await;
    assert!(!log.contains(KEY), "虚拟 key 明文不许进日志");
    assert!(!log.contains(&gw.upstream_key), "上游密钥不许进日志");
    assert!(!log.contains(secret), "请求正文不许进日志：{log}");
    assert!(!log.contains(&arg_marker), "工具参数正文不许进日志：{log}");
    assert!(
        !log.contains(&output_marker),
        "工具结果正文不许进日志：{log}"
    );
}

// ─── 出站请求 ────────────────────────────────────────────────────────────────

/// 出站只发最小头集合：客户端自带的凭证 / 专有头一律不进上游。
#[tokio::test]
async fn outbound_request_headers_exclude_client_headers() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let resp = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .header("x-api-key", "client-supplied-key")
        .header("openai-organization", "org-client")
        .header("x-client-secret", "client-secret-value")
        .body(r#"{"model":"gpt-5","input":"hi"}"#)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status().as_u16(), 200);
    let _ = resp.text().await;

    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    let names: Vec<String> = received[0]
        .headers
        .keys()
        .map(|n| n.as_str().to_string())
        .collect();
    let has = |name: &str| names.iter().any(|n| n == name);
    // 客户端的头一个都不许进上游。
    for forbidden in ["authorization", "openai-organization", "x-client-secret"] {
        assert!(!has(forbidden), "不许透传 {forbidden}：{names:?}");
    }
    // `x-api-key` 允许出现，但**必须是网关自己的上游凭证**，不是客户端给的那个。
    let forwarded = received[0]
        .headers
        .get("x-api-key")
        .expect("必须注入上游凭证")
        .to_str()
        .expect("header value");
    assert_eq!(forwarded, gw.upstream_key, "上游凭证必须是网关自己的 key");
    assert_ne!(forwarded, "client-supplied-key", "客户端 key 不许进上游");
    // 上游路径固定是 /v1/messages。
    assert_eq!(received[0].url.path(), "/v1/messages");
}

/// 客户端 query 被丢弃并留痕（只记字段路径，不记值）。
#[tokio::test]
async fn client_query_is_dropped_with_diagnostic() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let resp = chat_client()
        .post(format!("{}/v1/responses?api_key=leak-me", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(r#"{"model":"gpt-5","input":"hi"}"#)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status().as_u16(), 200);
    let _ = resp.text().await;

    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    assert!(
        received[0].url.query().is_none_or(str::is_empty),
        "客户端 query 不许进上游：{:?}",
        received[0].url
    );

    let log = read_log(&gw).await;
    assert!(diag_codes(&log).iter().any(|c| c == "client_query_dropped"));
    assert!(!log.contains("leak-me"), "query 的值不许进日志");
}
