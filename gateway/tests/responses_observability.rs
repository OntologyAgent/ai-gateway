//! #295 OpenAI Responses 入口：错误、诊断与用量可观测补验收。
//!
//! 全部经子进程网关 + 假上游，只断言 HTTP 形状、日志与用量事件。
//! 覆盖：上游错误 `error.code` 原样保留与 URL 遮蔽、400 拒绝清单逐条 `error.param`
//! 结构性路径、未知/忽略字段诊断与哨兵零泄露、Responses 诊断不携带请求编号、
//! 失败路径用量事件（上游 4xx/5xx、网关 502/503）与 Chat 入口字段口径一致、
//! 静态令牌模式成功与失败均不产出用量事件、流式成功用量与官方 `response.*` 事件名。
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
/// 一条典型的上游 Anthropic 消息响应（文本）。
const UPSTREAM_TEXT: &str = r#"{"id":"msg_1","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"你好"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;

// ─── 助手 ────────────────────────────────────────────────────────────────────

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

/// 挂一个固定 JSON 响应的假上游。
async fn mount_json(up: &MockServer, status: u16, body: &str) {
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(status)
                .set_body_raw(body.as_bytes().to_vec(), "application/json"),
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

/// 一条诊断的字段路径。
fn diag_paths(log: &str) -> Vec<String> {
    conversion_diagnostics(log)
        .iter()
        .filter_map(|line| {
            line.get("fields")
                .and_then(|f| f.get("path"))
                .and_then(|p| p.as_str())
                .map(str::to_string)
        })
        .collect()
}

/// 等旁路队列落盘后取 UsageFact。
async fn facts_of(gw: &TestGateway) -> Vec<Value> {
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    usage_facts(&read_log(gw).await)
}

/// 诊断行只含日志信封与 code / path / 两端格式名，不携带请求编号或其它字段。
fn assert_diagnostic_shape(lines: &[Value]) {
    assert!(!lines.is_empty(), "转换请求必须产生转换诊断");
    let allowed: std::collections::BTreeSet<&str> =
        ["code", "path", "source_format", "target_format", "message"]
            .into_iter()
            .collect();
    for line in lines {
        let top = line.as_object().expect("诊断日志行是 JSON 对象");
        for key in top.keys() {
            assert!(
                ["timestamp", "level", "fields"].contains(&key.as_str()),
                "诊断日志行出现多余顶层字段 {key}: {line}"
            );
        }
        let fields = line["fields"]
            .as_object()
            .expect("conversion_diagnostics 行必须有 fields 对象");
        let keys: std::collections::BTreeSet<&str> = fields.keys().map(String::as_str).collect();
        assert_eq!(keys, allowed, "诊断字段集合固定，不得新增字段: {line}");
        assert_eq!(fields["message"], "conversion_diagnostics");
        assert_eq!(
            fields["source_format"], "openai.responses",
            "Responses 入口诊断的源格式名固定: {line}"
        );
        assert_eq!(
            fields["target_format"], "anthropic.messages",
            "上游格式名固定: {line}"
        );
        assert!(
            !fields.contains_key("request_id"),
            "Responses 诊断不携带请求编号: {line}"
        );
    }
}

// ─── AC-1 上游错误 code / URL 遮蔽 ──────────────────────────────────────────

/// 上游错误的 `error.code` 原样保留；消息里的 URL 被遮蔽，不泄露 URL 内哨兵值。
#[tokio::test]
async fn upstream_error_preserves_code_and_masks_url_credentials() {
    let (up, base) = mock_upstream().await;
    let sentinel = format!("SENTINEL-295-URL-{}", uuid::Uuid::new_v4().simple());
    let upstream_body = json!({
        "type": "error",
        "error": {
            "type": "rate_limit_error",
            "message": format!(
                "slow down at https://user:pass@api.example.com/v1/messages?key={sentinel}"
            ),
            "code": "rate_limit_exceeded"
        }
    });
    mount_json(&up, 429, &upstream_body.to_string()).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, body, request_id) =
        post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 429, "保留上游状态码；body={body}");
    assert!(request_id.is_some(), "上游错误也要带 x-request-id");
    let v = assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("rate_limit_error"));
    assert_eq!(
        v["error"]["code"],
        json!("rate_limit_exceeded"),
        "上游 error.code 原样保留: {body}"
    );
    assert_eq!(v["error"]["param"], Value::Null);
    let message = v["error"]["message"].as_str().expect("message 是字符串");
    assert!(
        message.contains("slow down at"),
        "message 原文保留：{message}"
    );
    assert!(message.contains("[redacted-url]"), "{message}");
    assert!(
        !message.contains("api.example.com"),
        "URL 主机必须遮蔽：{message}"
    );
    assert!(
        !message.contains("user:pass"),
        "URL 凭据必须遮蔽：{message}"
    );
    assert!(!body.contains(&sentinel), "哨兵值不得出现在响应：{body}");

    let log = read_log(&gw).await;
    assert!(
        diag_codes(&log)
            .iter()
            .any(|c| c == "upstream_error_url_masked"),
        "URL 遮蔽要留诊断：{log}"
    );
    let lines = conversion_diagnostics(&log);
    assert_diagnostic_shape(&lines);
    assert!(!log.contains(&sentinel), "哨兵值不得进日志：{log}");
    assert!(!log.contains("user:pass"), "URL 凭据不得进日志：{log}");
    assert!(!log.contains(KEY), "虚拟 key 明文不得进日志");
    assert!(!log.contains(&gw.upstream_key), "上游密钥不得进日志");
}

/// 上游错误类型不在映射表内：回退 `api_error`、保留 `error.code` 并留诊断。
#[tokio::test]
async fn upstream_unmapped_error_type_keeps_code_and_emits_diagnostic() {
    let (up, base) = mock_upstream().await;
    mount_json(
        &up,
        500,
        r#"{"type":"error","error":{"type":"brand_new_error","message":"boom","code":"E_BRAND"}}"#,
    )
    .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, body, request_id) =
        post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 500, "body={body}");
    assert!(request_id.is_some());
    let v = assert_openai_error(&body);
    assert_eq!(
        v["error"]["type"],
        json!("api_error"),
        "未知类型回退 api_error"
    );
    assert_eq!(v["error"]["code"], json!("E_BRAND"), "code 仍原样保留");
    assert_eq!(v["error"]["message"], json!("boom"));
    let log = read_log(&gw).await;
    assert!(
        diag_codes(&log).iter().any(|c| c == "unmapped_error_type"),
        "未知类型必须留诊断：{log}"
    );
}

// ─── AC-1 400 拒绝清单逐条 param ─────────────────────────────────────────────

/// 每条不支持的请求都返回 400，`error.param` 为结构性字段路径（整请求问题为 null），
/// 且不把客户端手写的字段名泄露为结构错误。
#[tokio::test]
async fn rejection_list_returns_structural_param_for_every_entry() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // (请求体, 诊断码, 期望 error.param)
    let cases: [(&str, &str, Option<&str>); 26] = [
        ("not json at all", "body_not_json", None),
        ("[1,2,3]", "body_not_object", None),
        (r#"{"input":"hi"}"#, "model_missing", Some("model")),
        (
            r#"{"model":123,"input":"hi"}"#,
            "model_not_string",
            Some("model"),
        ),
        (r#"{"model":"gpt-5"}"#, "input_missing", Some("input")),
        (
            r#"{"model":"gpt-5","input":"hi","previous_response_id":"resp_1"}"#,
            "previous_response_id_rejected",
            Some("previous_response_id"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","conversation":{"id":"conv_1"}}"#,
            "conversation_rejected",
            Some("conversation"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","background":true}"#,
            "background_rejected",
            Some("background"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","text":{"format":{"type":"json_schema"}}}"#,
            "text_format_rejected",
            Some("text.format"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","prompt":{"id":"pmpt_1"}}"#,
            "prompt_rejected",
            Some("prompt"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tools":[{"type":"web_search"}]}"#,
            "hosted_tool_rejected",
            Some("tools[0].type"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tools":[{"type":"custom","name":"f"}]}"#,
            "custom_tool_rejected",
            Some("tools[0].type"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tools":[{"type":"brand_new_tool"}]}"#,
            "unsupported_tool_type",
            Some("tools[0].type"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tools":[{"type":"function","parameters":{}}]}"#,
            "tool_name_missing",
            Some("tools[0].name"),
        ),
        (
            r#"{"model":"gpt-5","input":[{"type":"item_reference","id":"msg_1"}]}"#,
            "item_reference_rejected",
            Some("input[0].type"),
        ),
        (
            r#"{"model":"gpt-5","input":[{"type":"reasoning","id":"rs_1"}]}"#,
            "reasoning_item_rejected",
            Some("input[0].type"),
        ),
        (
            r#"{"model":"gpt-5","input":[{"role":"user","content":[{"type":"input_image","image_url":"http://x/i.png"}]}]}"#,
            "multimodal_rejected",
            Some("input[0].content[0].type"),
        ),
        (
            r#"{"model":"gpt-5","input":[{"role":"tool","content":"hi"}]}"#,
            "role_unsupported",
            Some("input[0].role"),
        ),
        (
            r#"{"model":"gpt-5","input":[{"type":"brand_new_item"}]}"#,
            "unknown_item_type",
            Some("input[0].type"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tools":"nope"}"#,
            "body_schema_mismatch",
            None,
        ),
        (
            r#"{"model":"gpt-5","input":"hi","instructions":123}"#,
            "instructions_unsupported",
            Some("instructions"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tool_choice":{"type":"allowed_tools"}}"#,
            "tool_choice_unsupported",
            Some("tool_choice"),
        ),
        (
            r#"{"model":"gpt-5","input":[]}"#,
            "no_conversation_messages",
            Some("input"),
        ),
        (
            r#"{"model":"gpt-5","input":[{"type":"function_call","name":"f","arguments":"{}"}]}"#,
            "call_id_missing",
            Some("input[0].call_id"),
        ),
        (
            r#"{"model":"gpt-5","input":[{"type":"function_call","call_id":"c1","name":"f","arguments":"not-json"}]}"#,
            "tool_arguments_invalid",
            Some("input[0].arguments"),
        ),
        (
            r#"{"model":"gpt-5","input":"hi","tool_choice":"required"}"#,
            "tool_choice_requires_tools",
            Some("tool_choice"),
        ),
    ];

    for (body, expect_code, expect_param) in cases {
        let (status, resp_body, request_id) = post_responses(&gw, KEY, body).await;
        assert_eq!(status, 400, "body={body} resp={resp_body}");
        assert!(request_id.is_some(), "400 必须带 x-request-id；body={body}");
        let v = assert_openai_error(&resp_body);
        assert_eq!(
            v["error"]["type"],
            json!("invalid_request_error"),
            "body={body}"
        );
        match expect_param {
            Some(param) => assert_eq!(
                v["error"]["param"],
                json!(param),
                "body={body} 应有结构性 param"
            ),
            None => assert_eq!(
                v["error"]["param"],
                Value::Null,
                "body={body} 整请求级问题 param 为 null"
            ),
        }
        assert!(
            v["error"]["code"].is_null(),
            "400 不编造 code：body={body} resp={resp_body}"
        );
        let log = read_log(&gw).await;
        let codes = diag_codes(&log);
        assert!(
            codes.iter().any(|code| code == expect_code),
            "body={body} 期望诊断 {expect_code}，实际 {codes:?}"
        );
        let lines = conversion_diagnostics(&log);
        assert_diagnostic_shape(&lines);
    }

    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "400 不得接触上游"
    );
}

// ─── AC-1 未知 / 忽略字段诊断与哨兵零泄露 ────────────────────────────────────

/// 未知字段忽略并留诊断，忽略字段各留诊断；响应与日志不含哨兵值与客户端字段名，
/// 诊断行不携带请求编号。
#[tokio::test]
async fn diagnostics_never_leak_client_sentinels_or_request_id() {
    let (up, base) = mock_upstream().await;
    mount_json(&up, 200, UPSTREAM_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let tag = uuid::Uuid::new_v4().simple().to_string();
    let body_sentinel = format!("SENTINEL-295-BODY-{tag}");
    let cache_sentinel = format!("SENTINEL-295-CACHE-{tag}");
    let safety_sentinel = format!("SENTINEL-295-SAFETY-{tag}");
    let unknown_field = format!("SENTINEL-295-FIELD-{tag}");
    let unknown_value = format!("SENTINEL-295-VALUE-{tag}");
    let mut body = json!({
        "model": "gpt-5",
        "input": body_sentinel,
        "prompt_cache_key": cache_sentinel,
        "safety_identifier": safety_sentinel,
        "reasoning": {"effort": "turbo"},
    });
    body[unknown_field.as_str()] = json!(unknown_value);

    let (status, resp_body, request_id) = post_responses(&gw, KEY, &body.to_string()).await;
    assert_eq!(status, 200, "未知字段能安全忽略：{resp_body}");
    assert!(request_id.is_some());
    for sentinel in [
        &body_sentinel,
        &cache_sentinel,
        &safety_sentinel,
        &unknown_field,
        &unknown_value,
    ] {
        assert!(
            !resp_body.contains(sentinel.as_str()),
            "响应不得回显哨兵 {sentinel}: {resp_body}"
        );
    }

    let log = read_log(&gw).await;
    let codes = diag_codes(&log);
    for expect in [
        "unknown_parameter",
        "prompt_cache_key_dropped",
        "safety_identifier_dropped",
        "reasoning_config_ignored",
    ] {
        assert!(
            codes.iter().any(|c| c == expect),
            "缺诊断 {expect}: {codes:?}"
        );
    }
    let paths = diag_paths(&log);
    assert!(
        paths.iter().any(|p| p == "body"),
        "未知字段路径固定 body: {paths:?}"
    );
    assert!(
        !paths.iter().any(|p| p.contains(&unknown_field)),
        "客户端字段名不得进入诊断路径: {paths:?}"
    );
    let lines = conversion_diagnostics(&log);
    assert_diagnostic_shape(&lines);
    for sentinel in [
        &body_sentinel,
        &cache_sentinel,
        &safety_sentinel,
        &unknown_field,
        &unknown_value,
    ] {
        assert!(
            !log.contains(sentinel.as_str()),
            "日志不得包含哨兵 {sentinel}: {log}"
        );
    }
    assert!(!log.contains(KEY), "虚拟 key 明文不得进日志");
    assert!(!log.contains(&gw.upstream_key), "上游密钥不得进日志");
    // 请求观测仍携带请求编号；诊断行没有它（上面 assert_diagnostic_shape 已核对）。
    assert_eq!(observations(&log).len(), 1);
    assert_eq!(
        observations(&log)[0]["fields"]["request_id"],
        json!(request_id.clone().expect("观测行应有 request_id"))
    );

    // 400 schema 不匹配：固定文案，不回显客户端值；param 为 null。
    let schema_sentinel = format!("SENTINEL-295-SCHEMA-{tag}");
    let schema_body = json!({
        "model": "gpt-5",
        "input": "hi",
        "max_output_tokens": schema_sentinel,
    });
    let (status, resp_body, _) = post_responses(&gw, KEY, &schema_body.to_string()).await;
    assert_eq!(status, 400, "body={resp_body}");
    let v = assert_openai_error(&resp_body);
    assert_eq!(v["error"]["param"], Value::Null);
    assert!(!resp_body.contains(&schema_sentinel));
    assert!(
        !v["error"]["message"]
            .as_str()
            .unwrap_or("")
            .contains(&schema_sentinel),
        "固定文案不得回显客户端值: {resp_body}"
    );

    // 400 非法 tool_choice：哨兵值不进响应与日志，param 是结构性路径。
    let choice_sentinel = format!("SENTINEL-295-CHOICE-{tag}");
    let choice_body = json!({
        "model": "gpt-5",
        "input": "hi",
        "tool_choice": {"type": choice_sentinel, "name": choice_sentinel},
    });
    let (status, resp_body, _) = post_responses(&gw, KEY, &choice_body.to_string()).await;
    assert_eq!(status, 400, "body={resp_body}");
    let v = assert_openai_error(&resp_body);
    assert_eq!(v["error"]["param"], json!("tool_choice"));
    assert!(!resp_body.contains(&choice_sentinel));
    let log = read_log(&gw).await;
    assert_diagnostic_shape(&conversion_diagnostics(&log));
    assert!(
        !log.contains(&schema_sentinel),
        "schema 哨兵不得进日志: {log}"
    );
    assert!(
        !log.contains(&choice_sentinel),
        "tool_choice 哨兵不得进日志: {log}"
    );
}

// ─── AC-2 失败路径用量事件 ───────────────────────────────────────────────────

/// 上游 4xx/5xx 与 Chat 入口字段口径一致：各落一条 UsageFact，status 为最终状态码，
/// provider 为主机名，usage_state 为 not_captured，token 字段为 null。
#[tokio::test]
async fn upstream_error_paths_emit_usage_fact_consistent_with_chat_entry() {
    for upstream_status in [400u16, 429, 500] {
        let (up, base) = mock_upstream().await;
        mount_json(
            &up,
            upstream_status,
            r#"{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}"#,
        )
        .await;
        let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

        let (chat_status, chat_body, _) = post_chat(
            &gw,
            KEY,
            r#"{"model":"gpt-5","messages":[{"role":"user","content":"hi"}]}"#,
        )
        .await;
        assert_eq!(
            chat_status, upstream_status,
            "Chat 保留上游状态码；body={chat_body}"
        );
        let (resp_status, resp_body, _) =
            post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
        assert_eq!(
            resp_status, upstream_status,
            "Responses 保留上游状态码；body={resp_body}"
        );

        let facts = facts_of(&gw).await;
        assert_eq!(facts.len(), 2, "两个入口各一条 UsageFact: {facts:?}");
        for fact in &facts {
            assert_eq!(fact["status_code"], json!(upstream_status));
            assert_eq!(fact["model"], json!("gpt-5"), "model 取请求模型: {fact}");
            assert_eq!(
                fact["provider"],
                json!("127.0.0.1"),
                "有 Served attempt 就有 provider: {fact}"
            );
            assert_eq!(fact["usage_state"], json!("not_captured"));
            assert_eq!(fact["tokens_in"], Value::Null);
            assert_eq!(fact["tokens_out"], Value::Null);
            assert_eq!(fact["cached_tokens"], Value::Null);
        }
        // 与 Chat 入口逐字段口径一致（忽略身份与请求编号等各自字段）。
        for field in [
            "status_code",
            "model",
            "provider",
            "usage_state",
            "tokens_in",
            "tokens_out",
            "cached_tokens",
        ] {
            assert_eq!(
                facts[0][field], facts[1][field],
                "两入口 UsageFact.{field} 口径必须一致"
            );
        }

        let log = read_log(&gw).await;
        let obs = observations(&log);
        assert_eq!(obs.len(), 2, "两个入口各一条观测行");
        let paths: Vec<&str> = obs
            .iter()
            .filter_map(|line| line["fields"]["path"].as_str())
            .collect();
        assert!(paths.contains(&"/v1/chat/completions"), "{paths:?}");
        assert!(paths.contains(&"/v1/responses"), "{paths:?}");
        for line in &obs {
            assert_eq!(line["fields"]["status"], json!(upstream_status));
        }
    }
}

/// 网关 502（上游不可达）与 503（熔断打开）：各落一条事件，provider 为 null。
#[tokio::test]
async fn gateway_502_and_503_emit_usage_fact_with_null_provider() {
    let (_db, gw) = spawn_chat_gateway(
        "http://127.0.0.1:1",
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "1"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ],
    )
    .await;

    let (status, body, _) = post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 502, "第一次上游不可达: {body}");
    let (status, body, _) = post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi"}"#).await;
    assert_eq!(status, 503, "熔断打开后快速失败: {body}");

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 2, "两次失败各一条事件: {facts:?}");
    for (fact, status) in facts.iter().zip([502u16, 503]) {
        assert_eq!(fact["status_code"], json!(status));
        assert_eq!(fact["provider"], Value::Null, "没有 Served attempt");
        assert_eq!(fact["model"], json!("gpt-5"));
        assert_eq!(fact["usage_state"], json!("not_captured"));
        assert_eq!(fact["tokens_in"], Value::Null);
        assert_eq!(fact["tokens_out"], Value::Null);
    }
    let log = read_log(&gw).await;
    let statuses: Vec<u64> = observations(&log)
        .iter()
        .filter_map(|line| line["fields"]["status"].as_u64())
        .collect();
    assert!(statuses.contains(&502), "{statuses:?}");
    assert!(statuses.contains(&503), "{statuses:?}");
}

/// 静态令牌模式：成功与失败请求都不产生用量事件，但仍各有一条观测行。
#[tokio::test]
async fn static_token_mode_emits_no_usage_fact_on_success_or_failure() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(body_string_contains("ok-295-marker"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(UPSTREAM_TEXT.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .and(body_string_contains("fail-295-marker"))
        .respond_with(ResponseTemplate::new(500).set_body_raw(
            br#"{"type":"error","error":{"type":"api_error","message":"boom"}}"#.to_vec(),
            "application/json",
        ))
        .mount(&up)
        .await;
    // 不配 GATEWAY_KEYS_STORE → 静态 token 模式。
    let gw = spawn_gateway(&base, &[]).await;

    let (status, body, _) = post_responses(
        &gw,
        &gw.gateway_token,
        r#"{"model":"gpt-5","input":"ok-295-marker"}"#,
    )
    .await;
    assert_eq!(status, 200, "body={body}");
    let (status, body, _) = post_responses(
        &gw,
        &gw.gateway_token,
        r#"{"model":"gpt-5","input":"fail-295-marker"}"#,
    )
    .await;
    assert_eq!(status, 500, "上游错误按上游状态返回: {body}");

    let facts = facts_of(&gw).await;
    assert!(
        facts.is_empty(),
        "静态 token 模式不得落 UsageFact: {facts:?}"
    );
    assert_eq!(
        observations(&read_log(&gw).await).len(),
        2,
        "每次请求仍要有一条观测行"
    );
}

// ─── AC-2 流式成功用量与官方事件名 ───────────────────────────────────────────

/// 一条上游 Anthropic 文本流的 SSE 原文。
fn text_sse() -> String {
    [
        r#"event: message_start
data: {"type":"message_start","message":{"id":"msg_s","type":"message","role":"assistant","model":"claude-x","usage":{"input_tokens":10,"output_tokens":1}}}

"#,
        r#"event: content_block_start
data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}

"#,
        r#"event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你好"}}

"#,
        r#"event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"世界"}}

"#,
        r#"event: content_block_stop
data: {"type":"content_block_stop","index":0}

"#,
        r#"event: message_delta
data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}

"#,
        r#"event: message_stop
data: {"type":"message_stop"}

"#,
    ]
    .concat()
}

/// 流式成功同样落一条 captured 用量事件；事件名与 type 使用官方 `response.*` 前缀。
///
/// 注：#294 未合入 main 前，当前实现部分事件仍用省略 `response.` 的短名，
/// 本用例的官方前缀断言预期失败；#294 合入后应转绿。
#[tokio::test]
async fn stream_success_emits_usage_fact_and_official_response_event_names() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(text_sse().into_bytes(), "text/event-stream"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, text, request_id) =
        post_responses(&gw, KEY, r#"{"model":"gpt-5","input":"hi","stream":true}"#).await;
    assert_eq!(status, 200, "text={text}");
    assert!(request_id.is_some(), "流式响应也要带 x-request-id");

    let frames: Vec<&str> = text
        .split("\n\n")
        .map(str::trim)
        .filter(|frame| !frame.is_empty())
        .collect();
    let mut events: Vec<String> = Vec::new();
    let mut numbers: Vec<u64> = Vec::new();
    let mut deltas = String::new();
    for frame in &frames {
        if !frame.starts_with("event: ") {
            assert_eq!(*frame, "data: [DONE]", "结束标记不带 event 行");
            continue;
        }
        let event = frame
            .lines()
            .find_map(|line| line.strip_prefix("event: "))
            .expect("event 行");
        let data: Value = frame
            .lines()
            .find_map(|line| line.strip_prefix("data: "))
            .map(|data| serde_json::from_str(data).expect("data 是 JSON"))
            .expect("每帧有 data 行");
        assert_eq!(data["type"], event, "event 行与数据 type 一致：{frame}");
        assert!(
            event.starts_with("response."),
            "事件名必须带官方 response. 前缀（#294 修复范围）：{event}"
        );
        events.push(event.to_string());
        numbers.push(
            data["sequence_number"]
                .as_u64()
                .expect("每帧有 sequence_number"),
        );
        if event == "response.output_text.delta" {
            deltas.push_str(data["delta"].as_str().expect("delta 是字符串"));
        }
    }
    assert_eq!(deltas, "你好世界");
    for required in [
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
            events.iter().any(|e| e == required),
            "缺少事件 {required}: {events:?}"
        );
    }
    assert_eq!(
        numbers,
        (1..=numbers.len() as u64).collect::<Vec<_>>(),
        "sequence_number 从 1 起连续"
    );
    assert_eq!(
        frames.last().copied(),
        Some("data: [DONE]"),
        "流以 [DONE] 收尾"
    );

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "流式成功也只落一条事件: {facts:?}");
    let fact = &facts[0];
    assert_eq!(fact["status_code"], json!(200));
    assert_eq!(fact["model"], json!("claude-x"));
    assert_eq!(fact["provider"], json!("127.0.0.1"));
    assert_eq!(fact["tokens_in"], json!(10));
    assert_eq!(fact["tokens_out"], json!(7));
    assert_eq!(fact["usage_state"], json!("captured"));
    let log = read_log(&gw).await;
    let obs = observations(&log);
    assert_eq!(obs.len(), 1);
    assert_eq!(obs[0]["fields"]["path"], json!("/v1/responses"));
    assert_eq!(obs[0]["fields"]["stream"], json!(true));
    assert_eq!(obs[0]["fields"]["status"], json!(200));
}
