//! WP06 黑盒验收（T025）：OpenAI Chat Completions 入口（`POST /v1/chat/completions`）非流式矩阵。
//!
//! 全部经**子进程网关** + 假上游，只断言 HTTP 形状与日志内容，不碰网关内部模块。
//!
//! 覆盖：非流式文本形状 / `system` 多条合并 / 工具调用往返（`tools` → `tool_calls` →
//! `role: "tool"`）/ `max_tokens` 缺省与 `max_completion_tokens` 别名 /
//! 上游 400·401·429·500 错误信封（保留状态码与 message 原文、URL 遮蔽）/
//! 网关 401·413·502·503 / 四条 400 拒绝规则 / 转换诊断日志行 /
//! UsageFact 字段 / 静态 token 模式零事件 / 出站头不含客户端头。
//!
//! 与 `tests/chat_smoke.rs` 的分工：smoke 证明「每条退出路径能走通」，
//! 这里断言**具体字段**（形状、数值、诊断代码、上游请求体）。
mod common;

use common::{
    assert_openai_error, chat_client, conversion_diagnostics, mock_upstream, observations,
    post_chat, read_log, spawn_chat_gateway, spawn_gateway, usage_facts, TestGateway,
};
use serde_json::{json, Value};
use wiremock::{
    matchers::{body_string_contains, method},
    Mock, MockServer, ResponseTemplate,
};

/// 虚拟 key 库里的明文 key（只进请求头，不进日志）。
const KEY: &str = common::CHAT_KEY;
const CHAT_BODY: &str = r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}]}"#;

/// 一条典型的上游 Anthropic 消息响应（文本）。
const UPSTREAM_TEXT: &str = r#"{"id":"msg_1","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"你好"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;

/// 上游内容安全拒答（`stop_reason: refusal`）→ `finish_reason: content_filter`。
///
/// 回归：以前 `refusal` 落「未映射值」分支回退成 `stop`，客户端看到
/// 「正常结束、内容为空」，把拒答误当成功。OpenAI 本来就有
/// `content_filter` 这个取值，语义正好对得上。
#[tokio::test]
async fn refusal_stop_becomes_content_filter() {
    let (up, base) = mock_upstream().await;
    mount_message(
        &up,
        r#"{"id":"msg_ref","model":"deepseek-chat","content":[],"stop_reason":"refusal","usage":{"input_tokens":5,"output_tokens":0}}"#,
    )
    .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, body, _) = post_chat(&gw, KEY, CHAT_BODY).await;
    assert_eq!(status, 200, "body={body}");
    let v: Value = serde_json::from_str(&body).expect("响应是 JSON");
    assert_eq!(
        v["choices"][0]["finish_reason"],
        json!("content_filter"),
        "拒答不能落 stop: {v}"
    );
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

/// 诊断代码列表（从日志的诊断行里取）。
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

/// 诊断的字段路径列表。
fn diag_paths(log: &str) -> Vec<String> {
    conversion_diagnostics(log)
        .iter()
        .filter_map(|line| {
            line.get("fields")
                .and_then(|f| f.get("path"))
                .and_then(|c| c.as_str())
                .map(str::to_string)
        })
        .collect()
}

/// 等旁路队列落盘后取事件。
async fn facts_of(gw: &TestGateway) -> Vec<Value> {
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    usage_facts(&read_log(gw).await)
}

// ─── 非流式文本 ──────────────────────────────────────────────────────────────

/// 非流式文本：客户端拿到合法 `chat.completion`，上游收到转换后的 Anthropic 请求。
#[tokio::test]
async fn non_stream_text_returns_chat_completion() {
    let (up, base) = mock_upstream().await;
    // 上游响应带一个网关不认识的响应头：它不得被转发给 OpenAI 客户端。
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .insert_header("x-upstream-only", "leak-me")
                .set_body_raw(UPSTREAM_TEXT.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, body, request_id) = post_chat(&gw, KEY, CHAT_BODY).await;
    assert_eq!(status, 200, "body={body}");
    assert!(request_id.is_some(), "响应必须带 x-request-id");
    let v: Value = serde_json::from_str(&body).expect("响应是 JSON");

    // OpenAI `chat.completion` 形状。
    assert_eq!(v["object"], json!("chat.completion"));
    assert_eq!(v["id"], json!("msg_1"), "id 用上游 id 原样，不编造");
    assert_eq!(v["model"], json!("deepseek-chat"), "model 用上游实际模型");
    assert!(
        v["created"].as_u64().expect("created 是整数") > 1_700_000_000,
        "created 必须是网关当前时间: {v}"
    );
    assert_eq!(v["choices"].as_array().expect("choices 是数组").len(), 1);
    let choice = &v["choices"][0];
    assert_eq!(choice["index"], json!(0));
    assert_eq!(choice["message"]["role"], json!("assistant"));
    assert_eq!(choice["message"]["content"], json!("你好"));
    assert_eq!(choice["finish_reason"], json!("stop"), "end_turn → stop");
    assert_eq!(choice["logprobs"], Value::Null, "logprobs 恒为 null");
    assert!(
        choice["message"].get("tool_calls").is_none(),
        "纯文本响应不得出现 tool_calls 字段: {v}"
    );
    assert!(
        choice["message"].get("reasoning_content").is_none(),
        "没有 thinking 不得出现 reasoning_content 字段: {v}"
    );
    assert_eq!(v["usage"]["prompt_tokens"], json!(10));
    assert_eq!(v["usage"]["completion_tokens"], json!(7));
    assert_eq!(v["usage"]["total_tokens"], json!(17));

    // 上游收到的是转换后的 Anthropic Messages 请求。
    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求体是 JSON");
    assert_eq!(sent["model"], json!("deepseek-chat"), "模型名原样转发");
    assert_eq!(
        sent["max_tokens"],
        json!(4096),
        "缺省 max_tokens 用配置默认值"
    );
    assert_eq!(sent["messages"].as_array().unwrap().len(), 1);
    assert_eq!(sent["messages"][0]["role"], json!("user"));
    assert_eq!(sent["messages"][0]["content"][0]["type"], json!("text"));
    assert_eq!(sent["messages"][0]["content"][0]["text"], json!("hi"));
    assert!(
        sent.get("system").is_none(),
        "没有 system 消息时不得发 system 字段: {sent}"
    );

    // 上游响应头不转发（它描述的是 Anthropic 响应，不是 OpenAI 响应）。
    let resp = chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .body(CHAT_BODY)
        .send()
        .await
        .unwrap();
    assert!(
        resp.headers().get("x-upstream-only").is_none(),
        "上游响应头不得转发给客户端"
    );
    let _ = resp.text().await;
}

/// `system` 消息（不论出现在哪个位置）合并进上游的顶层 `system` 字段。
#[tokio::test]
async fn system_messages_are_merged_into_upstream_system() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = r#"{"model":"deepseek-chat","messages":[
        {"role":"system","content":"第一段"},
        {"role":"user","content":"hi"},
        {"role":"system","content":"第二段"}
    ]}"#;
    let (status, resp_body, _) = post_chat(&gw, KEY, body).await;
    assert_eq!(status, 200, "body={resp_body}");
    // 多条 system + user 的请求同样返回形状合法的 Chat 响应。
    let response: Value = serde_json::from_str(&resp_body).expect("响应是 JSON");
    assert_eq!(response["object"], json!("chat.completion"));
    assert_eq!(
        response["choices"][0]["message"]["role"],
        json!("assistant")
    );
    assert_eq!(response["choices"][0]["message"]["content"], json!("你好"));
    assert_eq!(response["choices"][0]["finish_reason"], json!("stop"));
    assert!(response["choices"][0]["message"]
        .get("tool_calls")
        .is_none());
    assert_eq!(response["usage"]["prompt_tokens"], json!(10));
    assert_eq!(response["usage"]["completion_tokens"], json!(7));
    assert_eq!(response["usage"]["total_tokens"], json!(17));

    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求体是 JSON");
    assert_eq!(
        sent["system"],
        json!("第一段\n\n第二段"),
        "多条 system 用 \\n\\n 合并"
    );
    let messages = sent["messages"].as_array().unwrap();
    assert_eq!(messages.len(), 1, "system 不留在 messages 里: {sent}");
    assert_eq!(messages[0]["role"], json!("user"));
    assert!(
        !sent["messages"].to_string().contains("第一段"),
        "system 内容不得留在 messages 里"
    );

    // 合并留痕：每条 system 一条诊断。
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    let log = read_log(&gw).await;
    let codes = diag_codes(&log);
    assert_eq!(
        codes.iter().filter(|c| *c == "system_merged").count(),
        2,
        "两条 system 各记一条诊断: {codes:?}"
    );
    let paths = diag_paths(&log);
    assert!(paths.contains(&"messages[0].role".to_string()));
    assert!(paths.contains(&"messages[2].role".to_string()));
}

/// 工具调用往返：`tools` → 上游 `input_schema`；上游 `tool_use` → `tool_calls`；
/// 客户端回传 `role: "tool"` → 上游 `tool_result`。
#[tokio::test]
async fn tool_call_roundtrip_converts_both_directions() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            br#"{"id":"msg_2","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"tool_use","id":"toolu_1","name":"get_weather","input":{"city":"Beijing"}}],"stop_reason":"tool_use","usage":{"input_tokens":5,"output_tokens":3}}"#
                .to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // ① 客户端带工具 → 上游收到 `input_schema`。
    let with_tools = r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"北京天气"}],"tools":[{"type":"function","function":{"name":"get_weather","description":"查天气","parameters":{"type":"object","properties":{"city":{"type":"string"}}}}}]}"#;
    let (status, body, _) = post_chat(&gw, KEY, with_tools).await;
    assert_eq!(status, 200, "body={body}");

    let received = up.received_requests().await.unwrap();
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求体是 JSON");
    assert_eq!(sent["tools"].as_array().unwrap().len(), 1);
    assert_eq!(sent["tools"][0]["name"], json!("get_weather"));
    assert_eq!(sent["tools"][0]["description"], json!("查天气"));
    assert_eq!(
        sent["tools"][0]["input_schema"]["type"],
        json!("object"),
        "parameters 原样作 input_schema"
    );
    assert_eq!(
        sent["tools"][0]["input_schema"]["properties"]["city"]["type"],
        json!("string")
    );

    // ② 上游 `tool_use` → 客户端 `tool_calls`（arguments 是**字符串**化 JSON）。
    let v: Value = serde_json::from_str(&body).expect("响应是 JSON");
    assert_eq!(v["choices"][0]["finish_reason"], json!("tool_calls"));
    assert_eq!(v["choices"][0]["message"]["content"], Value::Null);
    let call = &v["choices"][0]["message"]["tool_calls"][0];
    assert_eq!(
        call["id"],
        json!("toolu_1"),
        "tool_call id 与上游 tool_use.id 一致"
    );
    assert_eq!(call["type"], json!("function"));
    assert_eq!(call["function"]["name"], json!("get_weather"));
    assert!(
        call["function"]["arguments"].is_string(),
        "arguments 必须是字符串化 JSON，不是对象: {call}"
    );
    assert_eq!(
        call["function"]["arguments"],
        json!("{\"city\":\"Beijing\"}")
    );

    // ③ 客户端回传 `role: "tool"` → 上游收到 `tool_result`。
    let with_result = r#"{"model":"deepseek-chat","messages":[
        {"role":"user","content":"北京天气"},
        {"role":"assistant","content":null,"tool_calls":[{"id":"toolu_1","type":"function","function":{"name":"get_weather","arguments":"{\"city\":\"Beijing\"}"}}]},
        {"role":"tool","tool_call_id":"toolu_1","content":"晴 25 度"}
    ]}"#;
    let (status, body, _) = post_chat(&gw, KEY, with_result).await;
    assert_eq!(status, 200, "body={body}");

    let received = up.received_requests().await.unwrap();
    let sent: Value = serde_json::from_slice(&received[1].body).expect("上游请求体是 JSON");
    let messages = sent["messages"].as_array().unwrap();
    assert_eq!(messages.len(), 3, "{sent}");
    assert_eq!(messages[1]["role"], json!("assistant"));
    assert_eq!(messages[1]["content"][0]["type"], json!("tool_use"));
    assert_eq!(messages[1]["content"][0]["id"], json!("toolu_1"));
    assert_eq!(messages[1]["content"][0]["name"], json!("get_weather"));
    assert_eq!(
        messages[1]["content"][0]["input"],
        json!({"city": "Beijing"})
    );
    assert_eq!(
        messages[2]["role"],
        json!("user"),
        "tool 结果并进一条 user 消息"
    );
    assert_eq!(messages[2]["content"][0]["type"], json!("tool_result"));
    assert_eq!(
        messages[2]["content"][0]["tool_use_id"],
        json!("toolu_1"),
        "tool_use_id 必须对应客户端回传的 tool_call_id"
    );
    assert_eq!(messages[2]["content"][0]["content"], json!("晴 25 度"));
}

/// 完整两轮工具调用往返：首轮上游返回 `tool_use`，客户端回传 `role: "tool"`，
/// 次轮上游返回文本；核对客户端两轮响应、上游两轮请求体与调用编号一致。
#[tokio::test]
async fn tool_call_roundtrip_completes_with_final_text_answer() {
    let (up, base) = mock_upstream().await;
    let final_text = r#"{"id":"msg_4","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"北京晴 25 度，适合出行"}],"stop_reason":"end_turn","usage":{"input_tokens":11,"output_tokens":9}}"#;
    // 次轮请求带 `tool_result`：优先返回最终文本；首轮请求返回工具调用意图。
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
            br#"{"id":"msg_3","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"tool_use","id":"toolu_1","name":"get_weather","input":{"city":"Beijing"}}],"stop_reason":"tool_use","usage":{"input_tokens":5,"output_tokens":3}}"#
                .to_vec(),
            "application/json",
        ))
        .with_priority(2)
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let tools = r#"[{"type":"function","function":{"name":"get_weather","description":"查天气","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]"#;
    // ① 首轮：带工具定义请求，上游返回 tool_use。
    let first_body = format!(
        r#"{{"model":"deepseek-chat","messages":[{{"role":"user","content":"北京天气"}}],"tools":{tools}}}"#
    );
    let (status, first_resp, _) = post_chat(&gw, KEY, &first_body).await;
    assert_eq!(status, 200, "body={first_resp}");
    let first: Value = serde_json::from_str(&first_resp).expect("首轮响应是 JSON");
    assert_eq!(first["object"], json!("chat.completion"));
    assert_eq!(first["choices"][0]["message"]["role"], json!("assistant"));
    assert_eq!(first["choices"][0]["finish_reason"], json!("tool_calls"));
    assert_eq!(first["choices"][0]["message"]["content"], Value::Null);
    let calls = first["choices"][0]["message"]["tool_calls"]
        .as_array()
        .expect("首轮有 tool_calls");
    assert_eq!(calls.len(), 1, "单工具调用：{first}");
    let call = &calls[0];
    let call_id = call["id"].as_str().expect("调用编号是字符串");
    assert_eq!(call_id, "toolu_1", "调用编号与上游 intent 一致");
    assert_eq!(call["type"], json!("function"));
    assert_eq!(call["function"]["name"], json!("get_weather"));
    let arguments = call["function"]["arguments"]
        .as_str()
        .expect("arguments 是 JSON 字符串");
    let parsed: Value = serde_json::from_str(arguments).expect("arguments 必须是合法 JSON 字符串");
    assert_eq!(
        parsed,
        json!({"city": "Beijing"}),
        "工具参数与上游意图一致且不丢失"
    );
    assert_eq!(first["usage"]["prompt_tokens"], json!(5));
    assert_eq!(first["usage"]["completion_tokens"], json!(3));
    assert_eq!(first["usage"]["total_tokens"], json!(8));

    // 上游第一轮收到转换后的工具定义。
    let received = up.received_requests().await.unwrap();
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

    // ② 次轮：回传 assistant 工具调用与 `role: "tool"` 工具结果。
    let second_body = json!({
        "model": "deepseek-chat",
        "messages": [
            {"role": "user", "content": "北京天气"},
            {
                "role": "assistant",
                "content": null,
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": arguments}
                }]
            },
            {"role": "tool", "tool_call_id": call_id, "content": "晴 25 度"}
        ],
        "tools": serde_json::from_str::<Value>(tools).unwrap()
    })
    .to_string();
    let (status, second_resp, _) = post_chat(&gw, KEY, &second_body).await;
    assert_eq!(status, 200, "body={second_resp}");
    let second: Value = serde_json::from_str(&second_resp).expect("次轮响应是 JSON");
    assert_eq!(second["object"], json!("chat.completion"));
    assert_eq!(second["id"], json!("msg_4"), "次轮 id 用次轮上游 id");
    assert_eq!(second["choices"][0]["message"]["role"], json!("assistant"));
    assert_eq!(
        second["choices"][0]["message"]["content"],
        json!("北京晴 25 度，适合出行"),
        "模型生成最终文本回答"
    );
    assert_eq!(
        second["choices"][0]["finish_reason"],
        json!("stop"),
        "正常结束原因"
    );
    assert!(
        second["choices"][0]["message"].get("tool_calls").is_none(),
        "最终回答不再要求调用工具: {second}"
    );
    assert_eq!(second["usage"]["prompt_tokens"], json!(11));
    assert_eq!(second["usage"]["completion_tokens"], json!(9));
    assert_eq!(second["usage"]["total_tokens"], json!(20));

    // 上游第二轮收到工具调用与工具结果结构，调用编号一致。
    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 2, "两轮各一次上游请求");
    let second_upstream: Value =
        serde_json::from_slice(&received[1].body).expect("次轮上游请求体是 JSON");
    let messages = second_upstream["messages"].as_array().expect("messages");
    assert_eq!(messages.len(), 3, "{second_upstream}");
    let tool_use = messages[1]["content"]
        .as_array()
        .and_then(|blocks| blocks.iter().find(|b| b["type"] == json!("tool_use")))
        .expect("上游收到同轮 tool_use");
    assert_eq!(tool_use["id"], json!(call_id), "往返调用编号一致");
    assert_eq!(tool_use["name"], json!("get_weather"));
    assert_eq!(tool_use["input"], json!({"city": "Beijing"}));
    let tool_result = messages[2]["content"]
        .as_array()
        .and_then(|blocks| blocks.iter().find(|b| b["type"] == json!("tool_result")))
        .expect("上游收到 tool_result");
    assert_eq!(
        tool_result["tool_use_id"],
        json!(call_id),
        "工具结果的调用编号与工具调用匹配"
    );
    assert_eq!(tool_result["content"], json!("晴 25 度"));
}

/// `max_tokens` 缺省用配置默认值；`max_completion_tokens` 是别名，且同时出现时以别名为准。
#[tokio::test]
async fn max_tokens_defaults_and_alias_wins() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // 缺省 → 4096（配置默认值）。
    let (status, body, _) = post_chat(&gw, KEY, CHAT_BODY).await;
    assert_eq!(status, 200, "body={body}");
    let received = up.received_requests().await.unwrap();
    let sent: Value = serde_json::from_slice(&received[0].body).unwrap();
    assert_eq!(sent["max_tokens"], json!(4096));

    // 只有别名 → 用别名。
    let alias_only = r#"{"model":"deepseek-chat","max_completion_tokens":128,"messages":[{"role":"user","content":"hi"}]}"#;
    let (status, body, _) = post_chat(&gw, KEY, alias_only).await;
    assert_eq!(status, 200, "body={body}");
    let received = up.received_requests().await.unwrap();
    let sent: Value = serde_json::from_slice(&received[1].body).unwrap();
    assert_eq!(sent["max_tokens"], json!(128));

    // 两个都给 → 以别名为准，并记诊断。
    let both = r#"{"model":"deepseek-chat","max_tokens":64,"max_completion_tokens":256,"messages":[{"role":"user","content":"hi"}]}"#;
    let (status, body, _) = post_chat(&gw, KEY, both).await;
    assert_eq!(status, 200, "body={body}");
    let received = up.received_requests().await.unwrap();
    let sent: Value = serde_json::from_slice(&received[2].body).unwrap();
    assert_eq!(
        sent["max_tokens"],
        json!(256),
        "同时出现时以 max_completion_tokens 为准"
    );

    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    let log = read_log(&gw).await;
    assert_eq!(
        diag_codes(&log)
            .iter()
            .filter(|c| *c == "max_tokens_alias_used")
            .count(),
        1,
        "别名优先只记一条诊断"
    );
}

/// 仅给 `max_tokens`（未给 `max_completion_tokens`）时按该值生效，端到端返回合法 Chat 响应且不记别名诊断。
#[tokio::test]
async fn explicit_max_tokens_only_is_forwarded_to_upstream() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body =
        r#"{"model":"deepseek-chat","max_tokens":77,"messages":[{"role":"user","content":"hi"}]}"#;
    let (status, resp_body, _) = post_chat(&gw, KEY, body).await;
    assert_eq!(status, 200, "body={resp_body}");
    let v: Value = serde_json::from_str(&resp_body).expect("响应是 JSON");
    assert_eq!(v["object"], json!("chat.completion"));
    assert_eq!(v["choices"][0]["message"]["role"], json!("assistant"));
    assert_eq!(v["choices"][0]["message"]["content"], json!("你好"));
    assert_eq!(v["choices"][0]["finish_reason"], json!("stop"));
    assert!(v["choices"][0]["message"].get("tool_calls").is_none());
    assert_eq!(v["usage"]["prompt_tokens"], json!(10));
    assert_eq!(v["usage"]["completion_tokens"], json!(7));
    assert_eq!(v["usage"]["total_tokens"], json!(17));

    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求体是 JSON");
    assert_eq!(sent["max_tokens"], json!(77), "仅 max_tokens 时应直接生效");
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    let log = read_log(&gw).await;
    assert!(
        !diag_codes(&log)
            .iter()
            .any(|c| c == "max_tokens_alias_used"),
        "仅 max_tokens 不应出现别名优先诊断: {log}"
    );
}

// ─── 上游错误信封 ────────────────────────────────────────────────────────────

/// 上游 400 / 401 / 429 / 500：状态码与 message 原文保留，type 走映射，URL 被遮蔽。
#[tokio::test]
async fn upstream_error_envelopes_keep_status_and_message_and_mask_urls() {
    let (up, base) = mock_upstream().await;
    // 用**请求体里的标记**区分用例：转换路径不透传客户端请求头，客户端的头到不了上游，
    // 所以只能靠请求体选 mock（这也顺带证明「客户端头不进上游」）。
    let cases: [(&str, u16, &str, &str, Option<&str>); 5] = [
        (
            "case-c400",
            400,
            "invalid_request_error",
            "bad request",
            None,
        ),
        (
            "case-c401",
            401,
            "authentication_error",
            "invalid key",
            None,
        ),
        (
            "case-c429",
            429,
            "rate_limit_error",
            "slow down",
            Some("429"),
        ),
        ("case-c500", 500, "api_error", "boom", None),
        (
            "case-curl",
            500,
            "api_error",
            "failed at https://upstream.internal/v1/messages",
            None,
        ),
    ];
    for (marker, status, upstream_type, message, code) in cases {
        let error = match code {
            Some(code) => {
                format!(r#""type":"{upstream_type}","message":"{message}","code":"{code}""#)
            }
            None => format!(r#""type":"{upstream_type}","message":"{message}""#),
        };
        Mock::given(method("POST"))
            .and(body_string_contains(marker))
            .respond_with(ResponseTemplate::new(status).set_body_raw(
                format!(r#"{{"type":"error","error":{{{error}}}}}"#).into_bytes(),
                "application/json",
            ))
            .mount(&up)
            .await;
    }
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    for (marker, status, upstream_type, message, code) in cases {
        let client_body = format!(
            r#"{{"model":"deepseek-chat","messages":[{{"role":"user","content":"{marker}"}}]}}"#
        );
        let resp = chat_client()
            .post(format!("{}/v1/chat/completions", gw.base))
            .header("authorization", format!("Bearer {KEY}"))
            .header("content-type", "application/json")
            .body(client_body)
            .send()
            .await
            .unwrap();
        assert_eq!(
            resp.status().as_u16(),
            status,
            "上游状态码必须原样返回: case={marker}"
        );
        assert_eq!(
            resp.headers()
                .get("content-type")
                .map(|v| v.to_str().unwrap()),
            Some("application/json"),
            "上游错误不得开始 chunk 流: case={marker}"
        );
        let body = resp.text().await.unwrap();
        let v = assert_openai_error(&body);
        let expected_message = if message.contains("http") {
            "failed at [redacted-url]"
        } else {
            message
        };
        assert_eq!(
            v["error"]["message"],
            json!(expected_message),
            "message 原文保留（URL 遮蔽）: case={marker}"
        );
        assert_eq!(
            v["error"]["type"],
            json!(upstream_type),
            "error.type 走映射表: case={marker}"
        );
        match code {
            Some(code) => assert_eq!(v["error"]["code"], json!(code), "上游 code 原样保留"),
            None => assert_eq!(v["error"]["code"], Value::Null),
        }
        assert!(
            !body.contains("upstream.internal"),
            "上游 URL 不得出现在客户端可见的错误体里: {body}"
        );
    }
}

// ─── 网关自身拒绝 ────────────────────────────────────────────────────────────

/// 网关自身拒绝（401 / 413）：OpenAI 错误信封 + `x-request-id`，且不接触上游。
#[tokio::test]
async fn gateway_rejections_401_and_413_use_openai_error_envelope() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // 401：错 token。
    let (status, body, request_id) = post_chat(&gw, "wrong-token", CHAT_BODY).await;
    assert_eq!(status, 401);
    assert!(request_id.is_some(), "401 必须带 x-request-id");
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("authentication_error"));

    // 413：请求体超限。网关按 Content-Length 预检就拒，客户端可能拿到 413 也可能被断连。
    let oversized = vec![b'a'; (64 << 20) + 1];
    match chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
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
        Err(e) => {
            assert!(
                e.is_connect() || e.is_body() || e.is_request(),
                "意外的错误类型: {e:?}"
            );
        }
    }

    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "401 / 413 不得接触上游"
    );
}

/// 网关自身拒绝（502 / 503）：OpenAI 错误信封 + `x-request-id`。
#[tokio::test]
async fn gateway_rejections_502_and_503_use_openai_error_envelope() {
    // 上游不可达 → 502。
    let (_db, gw) = spawn_chat_gateway("http://127.0.0.1:1", &[]).await;
    let (status, body, request_id) = post_chat(&gw, KEY, CHAT_BODY).await;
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
    let (status, body, _) = post_chat(&gw2, KEY, CHAT_BODY).await;
    assert_eq!(status, 502, "第一次应当是上游连不上: {body}");
    let (status, body, request_id) = post_chat(&gw2, KEY, CHAT_BODY).await;
    assert_eq!(status, 503, "熔断打开后必须快速失败: {body}");
    assert!(request_id.is_some(), "503 必须带 x-request-id");
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("api_error"));
    assert_eq!(v["error"]["code"], json!("circuit_open"));
}

// ─── 四条 400 拒绝规则 ───────────────────────────────────────────────────────

/// 空 messages / 非法 JSON / `n != 1` / 未知 tool_choice：都是 400 且不接触上游。
#[tokio::test]
async fn four_invalid_requests_are_rejected_with_400() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let cases: [(&str, Value, &str); 4] = [
        (
            r#"{"model":"m","messages":[]}"#,
            json!("messages"),
            "messages must not be empty",
        ),
        (
            "not json at all",
            Value::Null,
            "request body is not valid JSON",
        ),
        (
            r#"{"model":"m","n":2,"messages":[{"role":"user","content":"hi"}]}"#,
            json!("n"),
            "n must be 1",
        ),
        (
            r#"{"model":"m","tool_choice":{"type":"custom"},"messages":[{"role":"user","content":"hi"}]}"#,
            json!("tool_choice"),
            "unsupported tool_choice",
        ),
    ];

    for (body, expect_param, expect_message) in cases {
        let (status, resp_body, request_id) = post_chat(&gw, KEY, body).await;
        assert_eq!(status, 400, "body={body} resp={resp_body}");
        assert!(request_id.is_some(), "400 必须带 x-request-id");
        let v = assert_openai_error(&resp_body);
        assert_eq!(v["error"]["type"], json!("invalid_request_error"));
        assert_eq!(v["error"]["param"], expect_param, "body={body}");
        assert_eq!(v["error"]["message"], json!(expect_message), "body={body}");
    }

    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "400 不得接触上游"
    );
}

// ─── 转换诊断 ────────────────────────────────────────────────────────────────

/// 转换诊断：独立 JSON 日志行，含稳定代码与字段路径，不含请求正文。
#[tokio::test]
async fn conversion_diagnostics_are_logged_without_payload() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}],"response_format":{"type":"json_object"},"seed":42,"logprobs":true,"my_custom_flag":true}"#;
    let (status, resp_body, _) = post_chat(&gw, KEY, body).await;
    assert_eq!(status, 200, "body={resp_body}");

    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    let log = read_log(&gw).await;
    let codes = diag_codes(&log);
    assert!(
        codes.contains(&"response_format_dropped".to_string()),
        "response_format 必须记诊断: {codes:?}"
    );
    assert!(
        codes.contains(&"seed_dropped".to_string()),
        "seed 必须记诊断: {codes:?}"
    );
    assert!(
        codes.contains(&"logprobs_dropped".to_string()),
        "logprobs 必须记诊断: {codes:?}"
    );
    assert!(
        codes.contains(&"unknown_parameter".to_string()),
        "不认识的顶层参数必须记诊断: {codes:?}"
    );

    let paths = diag_paths(&log);
    assert!(paths.contains(&"response_format".to_string()), "{paths:?}");
    assert!(paths.contains(&"seed".to_string()), "{paths:?}");
    assert!(paths.contains(&"my_custom_flag".to_string()), "{paths:?}");

    // 诊断行只带代码 / 路径 / 级别，不带正文。
    let lines = conversion_diagnostics(&log);
    assert!(!lines.is_empty());
    for line in &lines {
        let fields = line.get("fields").expect("诊断行有 fields");
        let keys: Vec<&str> = fields
            .as_object()
            .unwrap()
            .keys()
            .map(|k| k.as_str())
            .collect();
        for banned in ["message_text", "body", "content", "value"] {
            assert!(
                !keys.contains(&banned),
                "诊断行不得带正文类字段: {banned} in {keys:?}"
            );
        }
    }
    assert!(
        !log.contains("json_object"),
        "诊断与日志不得出现请求正文片段"
    );
}

// ─── 用量事件 ────────────────────────────────────────────────────────────────

/// UsageFact：provider / model / tokens / status_code 与直通链路口径一致。
#[tokio::test]
async fn usage_fact_records_provider_model_tokens_and_status() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, body, _) = post_chat(&gw, KEY, CHAT_BODY).await;
    assert_eq!(status, 200, "body={body}");

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "一次请求只能有一条 UsageFact");
    let fact = &facts[0];
    assert_eq!(
        fact["status_code"],
        json!(200),
        "status_code 是客户端实际收到的状态码"
    );
    assert_eq!(
        fact["model"],
        json!("deepseek-chat"),
        "model 用上游实际模型"
    );
    assert_eq!(
        fact["provider"],
        json!("127.0.0.1"),
        "provider 是配置的上游主机名"
    );
    assert_eq!(fact["tokens_in"], json!(10));
    assert_eq!(fact["tokens_out"], json!(7));
    assert_eq!(fact["usage_state"], json!("captured"));
    assert_eq!(fact["tenant_id"], json!("t1"));

    // 一次请求一条观测行。
    let log = read_log(&gw).await;
    let observations = observations(&log);
    assert_eq!(observations.len(), 1, "一次请求只能有一条观测行");
    assert_eq!(
        observations[0]["fields"]["path"],
        json!("/v1/chat/completions")
    );
    assert_eq!(observations[0]["fields"]["status"], json!(200));
}

/// 静态 token 模式：零 UsageFact（与既有语义一致），但仍有一条观测行。
#[tokio::test]
async fn static_token_mode_emits_no_usage_fact() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    // 不配 GATEWAY_KEYS_STORE → 静态 token 模式（没有身份）。
    let gw = spawn_gateway(&base, &[]).await;

    let (status, body, _) = post_chat(&gw, &gw.gateway_token, CHAT_BODY).await;
    assert_eq!(status, 200, "body={body}");

    let facts = facts_of(&gw).await;
    assert!(
        facts.is_empty(),
        "静态 token 模式不得落 UsageFact: {facts:?}"
    );

    let log = read_log(&gw).await;
    assert_eq!(
        observations(&log).len(),
        1,
        "静态 token 模式仍要有一条观测行"
    );
}

// ─── 出站头 ──────────────────────────────────────────────────────────────────

/// 转换路径不透传客户端请求头：只发网关自己构造的最小头集合。
#[tokio::test]
async fn outbound_request_headers_exclude_client_headers() {
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let resp = chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-type", "application/json")
        .header("x-api-key", "client-supplied-key")
        .header("openai-organization", "org-client")
        .header("x-client-secret", "client-secret-value")
        .body(CHAT_BODY)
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

    // 网关构造的最小头集合。
    assert!(has("x-api-key"), "必须注入上游凭证: {names:?}");
    assert_eq!(
        received[0]
            .headers
            .get("x-api-key")
            .expect("x-api-key")
            .to_str()
            .unwrap(),
        gw.upstream_key,
        "上游凭证是网关自己的 key，不是客户端给的"
    );
    assert_eq!(
        received[0]
            .headers
            .get("anthropic-version")
            .expect("anthropic-version")
            .to_str()
            .unwrap(),
        "2023-06-01"
    );
    assert_eq!(
        received[0]
            .headers
            .get("content-type")
            .expect("content-type")
            .to_str()
            .unwrap(),
        "application/json"
    );
    assert_eq!(
        received[0]
            .headers
            .get("accept-encoding")
            .expect("accept-encoding")
            .to_str()
            .unwrap(),
        "identity"
    );

    // 客户端的头一个都不许进上游。
    for banned in ["authorization", "openai-organization", "x-client-secret"] {
        assert!(!has(banned), "客户端头 {banned} 不得进上游: {names:?}");
    }
}

/// 401 不读、不解析请求体：先鉴权，后读 body。
///
/// 两条可观测的判据：
/// - 401 请求带**非法 JSON** body → 必须回 401（先读 body 就会回 400）；
/// - 401 请求带**超限** body → 必须回 401（先读 body 就会回 413）。
#[tokio::test]
async fn unauthorized_request_never_reads_the_body() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // 判据一：非法 JSON body。
    let (status, body, request_id) = post_chat(&gw, "wrong-token", "not json at all").await;
    assert_eq!(status, 401, "401 必须先于 400（body 不得在鉴权前被解析）");
    assert!(request_id.is_some(), "401 必须带 x-request-id");
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("authentication_error"));

    // 判据二：超限 body。
    let oversized = vec![b'a'; (64 << 20) + 1];
    match chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", "Bearer wrong-token")
        .header("content-type", "application/json")
        .body(oversized)
        .send()
        .await
    {
        Ok(resp) => {
            assert_eq!(
                resp.status().as_u16(),
                401,
                "401 必须先于 413（body 不得在鉴权前被读取）"
            );
        }
        Err(e) => {
            // 客户端还在发 body 时被断开：这也是「网关没读 body」的合法表现。
            assert!(
                e.is_connect() || e.is_body() || e.is_request(),
                "意外的错误类型: {e:?}"
            );
        }
    }

    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "401 不得接触上游"
    );
}

/// 非流式路径的日志零泄露：两把密钥与请求体 marker 都不许出现。
///
/// `tests/leak.rs` 守的是直通链路（`/v1/messages`）；这里守转换链路（`/v1/chat/completions`）。
#[tokio::test]
async fn non_stream_logs_never_contain_secrets_or_request_content() {
    let marker = uuid::Uuid::new_v4().simple().to_string();
    let (up, base) = mock_upstream().await;
    mount_message(&up, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = format!(
        r#"{{"model":"deepseek-chat","messages":[{{"role":"user","content":"{marker}"}}]}}"#
    );
    let (status, resp_body, _) = post_chat(&gw, KEY, &body).await;
    assert_eq!(status, 200, "body={resp_body}");

    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    let log = read_log(&gw).await;

    // 阳性对照：确实抓到了这条请求的观测行（否则下面的断言是空的）。
    let observations = observations(&log);
    assert_eq!(observations.len(), 1, "一次请求一条观测行: {log}");
    assert_eq!(
        observations[0]["fields"]["path"],
        json!("/v1/chat/completions")
    );

    for banned in [&gw.gateway_token, &gw.upstream_key, &marker] {
        assert!(!log.contains(banned), "日志泄露了敏感材料: {banned}");
    }
}
