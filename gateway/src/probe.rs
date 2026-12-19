//! 接入点连通性测试（规划 M2.4）：由网关侧发一个最小请求，判断线路能不能跑，并顺手量速度。
//!
//! - **和真实流量同一套拼法**：地址用 `router::endpoint_of`，头用 `wire::headers` 的两个构造函数
//!   （Anthropic 面 x-api-key，OpenAI 面 Bearer），凭证是已加载快照里那个接入点的。
//! - 两种模式分开，由调用方选（`POST /admin/endpoints/{id}/probe` 的可选 `{"stream": true}`）：
//!   * 非流式（默认）：只问「通不通 + 响应时间」。请求是一句 `hi`、1 个输出 token 的最小合法请求，
//!     不读响应体；2xx = 通、401/403 = 凭证被拒、400/422 = 请求被拒（模型名或参数可能不对）。
//!     只消耗几个输出 token，只有 `elapsed_ms`。
//!   * 流式：让上游写一段约 200 字的自我介绍（`stream: true`，上限 512 个输出 token）；
//!     2xx 且是 SSE 时把流读完（有界），量首字时间、总耗时、输出 token 数与每秒 token 数：
//!     首字 = 第一个 SSE 数据块到达（和真实流量的 first_byte_ms 同一口径）；
//!     输出 token 数优先读流里的 usage，一条 usage 都没有就数带增量的块；
//!     每秒 token 数 = 输出 token / 生成耗时（总耗时 - 首字）。
//! - 4xx / 5xx 与非 SSE 响应不读体——别让上游正文进管理面。
//! - **不走选路、不碰熔断器**：直接用出站客户端发，只发一次（重试逻辑在 `upstream::send` 里，
//!   这里不经过它）；结果既不记成功也不记失败——可达不等于可用，可用由真实流量判断。
//!   也不产生用量事件和请求观测。
//! - 收到任何 HTTP 响应（含 4xx / 5xx）即算可达；没拿到响应只报类别，不回显地址。

use std::time::{Duration, Instant};

use axum::http::HeaderMap;
use futures_util::StreamExt;

use crate::registry::NativeFormat;
use crate::secret::SecretString;
use crate::upstream::UpstreamError;

/// 非流式探测的输出上限：能回 2xx 就说明这条线路是通的，不用更多。
pub const PROBE_MAX_TOKENS: u32 = 1;

/// Responses 面的输出上限下限比 1 大，给 16。
pub const PROBE_RESPONSES_MAX_TOKENS: u32 = 16;

/// 流式探测的提示词：让上游写一段约 200 字的自我介绍，输出够长速度才有意义。
pub const PROBE_STREAM_PROMPT: &str = "请用大约200字做个自我介绍。";

/// 流式探测的输出上限：200 字中文留点余量。
pub const PROBE_STREAM_MAX_TOKENS: u32 = 512;

/// 非流式探测的上限。连通性测试不该让人干等。
pub const PROBE_TIMEOUT: Duration = Duration::from_secs(5);

/// 流式探测的上限（要把 200 字写完，思考模型还得算上思考时间）。
pub const PROBE_STREAM_TIMEOUT: Duration = Duration::from_secs(30);

/// 读流时最多留这么多字节做 SSE 解析，防止上游异常刷屏。
const MAX_SSE_BYTES: usize = 64 * 1024;

/// 按协议面拼出一份「最小合法请求」：一句 hi 的最小对话，并且要流式（量首字与速度要用）。
///
/// 空对象 `{}` 会被参数校验严格的上游打回（DeepSeek 回 422），那时分不清是通道不通
/// 还是请求不合法；所以这里发一份能过校验、只要一两个 token 的真实请求。
pub fn build_body(upstream_model: &str, native_format: NativeFormat) -> String {
    let body = match native_format {
        NativeFormat::AnthropicMessages | NativeFormat::OpenAiChat => serde_json::json!({
            "model": upstream_model,
            "max_tokens": PROBE_MAX_TOKENS,
            "messages": [{ "role": "user", "content": "hi" }],
        }),
        // Responses 面的字段叫 input / max_output_tokens，它的下限比 1 大
        NativeFormat::OpenAiResponses => serde_json::json!({
            "model": upstream_model,
            "max_output_tokens": PROBE_RESPONSES_MAX_TOKENS,
            "input": "hi",
        }),
    };
    body.to_string()
}

/// 流式探测的请求体：让上游写约 200 字的自我介绍（`stream: true`），输出够多才量得出速度。
pub fn build_stream_body(upstream_model: &str, native_format: NativeFormat) -> String {
    let body = match native_format {
        NativeFormat::AnthropicMessages | NativeFormat::OpenAiChat => serde_json::json!({
            "model": upstream_model,
            "max_tokens": PROBE_STREAM_MAX_TOKENS,
            "messages": [{ "role": "user", "content": PROBE_STREAM_PROMPT }],
            "stream": true,
        }),
        NativeFormat::OpenAiResponses => serde_json::json!({
            "model": upstream_model,
            "max_output_tokens": PROBE_STREAM_MAX_TOKENS,
            "input": PROBE_STREAM_PROMPT,
            "stream": true,
        }),
    };
    body.to_string()
}

pub struct Outcome {
    pub reachable: bool,
    pub status: Option<u16>,
    /// 发请求 → 收到响应头。
    pub elapsed_ms: u64,
    /// 没拿到响应时的类别标签（connect / timeout / …），不含地址。
    pub error: Option<&'static str>,
    /// 第一个 SSE 数据块到达的耗时；非 SSE / 非 2xx 为 None。
    pub ttft_ms: Option<u64>,
    /// 整个流读完的耗时；非 SSE / 非 2xx 为 None。
    pub total_ms: Option<u64>,
    /// 输出 token 数：优先流里的 usage，没有再数增量块。
    pub output_tokens: Option<u32>,
    /// 每秒输出 token 数 = 输出 token / 生成耗时（总耗时 - 首字）。
    pub tps: Option<f64>,
}

/// 按接入点的协议面拼地址和头，与三个入口发给上游的完全一致。
pub fn build_request(
    base_url: &str,
    api_key: &SecretString,
    native_format: NativeFormat,
) -> (String, HeaderMap) {
    let headers = match native_format {
        NativeFormat::AnthropicMessages => crate::wire::headers::build_conversion_headers(api_key),
        NativeFormat::OpenAiChat | NativeFormat::OpenAiResponses => {
            crate::wire::headers::build_openai_headers(api_key)
        }
    };
    (crate::router::endpoint_of(base_url, native_format), headers)
}

/// 每秒输出 token 数：输出 token 数 / 生成耗时（总耗时 - 首字）。生成耗时为 0 不算。
pub fn tokens_per_second(output_tokens: u32, ttft_ms: u64, total_ms: u64) -> Option<f64> {
    let generation_ms = total_ms.saturating_sub(ttft_ms);
    if generation_ms == 0 {
        return None;
    }
    let value = f64::from(output_tokens) * 1000.0 / generation_ms as f64;
    Some((value * 10.0).round() / 10.0)
}

/// 从 SSE 文本里取输出 token 数：优先读 usage（Anthropic 的 message_start / message_delta，
/// OpenAI chat 的尾块，Responses 的 response.completed），一条 usage 都没有就数带增量的块。
pub fn output_tokens_from_sse(raw: &str) -> Option<u32> {
    let mut usage_tokens: Option<u32> = None;
    let mut delta_chunks: u32 = 0;
    for line in raw.lines() {
        let Some(payload) = line.strip_prefix("data:") else {
            continue;
        };
        let payload = payload.trim();
        if payload.is_empty() || payload == "[DONE]" {
            continue;
        }
        let Ok(value) = serde_json::from_str::<serde_json::Value>(payload) else {
            continue;
        };
        let usages = [
            value.get("usage"),
            value.get("message").and_then(|m| m.get("usage")),
            value.get("response").and_then(|r| r.get("usage")),
        ];
        for usage in usages.into_iter().flatten() {
            let n = usage
                .get("output_tokens")
                .or_else(|| usage.get("completion_tokens"))
                .and_then(serde_json::Value::as_u64);
            if let Some(n) = n {
                let n = u32::try_from(n).unwrap_or(u32::MAX);
                usage_tokens = Some(usage_tokens.map_or(n, |prev| prev.max(n)));
            }
        }
        let has_delta = value
            .get("delta")
            .is_some_and(|d| d.is_object() || d.is_string())
            || value
                .pointer("/choices/0/delta")
                .is_some_and(|d| d.is_object());
        if has_delta {
            delta_chunks = delta_chunks.saturating_add(1);
        }
    }
    usage_tokens
        .filter(|n| *n > 0)
        .or((delta_chunks > 0).then_some(delta_chunks))
}

fn elapsed_ms(started: Instant) -> u64 {
    u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX)
}

/// 发一次并给出结论。只有流式模式、2xx 且是 SSE 时才把流读完量首字与速度；其余不读体。
pub async fn run(
    client: &reqwest::Client,
    url: &str,
    headers: HeaderMap,
    body: String,
    stream: bool,
) -> Outcome {
    let started = Instant::now();
    let timeout = if stream {
        PROBE_STREAM_TIMEOUT
    } else {
        PROBE_TIMEOUT
    };
    let result = client
        .post(url)
        .headers(headers)
        .body(body)
        .timeout(timeout)
        .send()
        .await;
    let elapsed = elapsed_ms(started);
    let response = match result {
        Ok(response) => response,
        Err(error) => {
            return Outcome {
                reachable: false,
                status: None,
                elapsed_ms: elapsed,
                error: Some(UpstreamError::from_reqwest(&error).kind),
                ttft_ms: None,
                total_ms: None,
                output_tokens: None,
                tps: None,
            };
        }
    };
    let status = response.status().as_u16();
    let mut outcome = Outcome {
        reachable: true,
        status: Some(status),
        elapsed_ms: elapsed,
        error: None,
        ttft_ms: None,
        total_ms: None,
        output_tokens: None,
        tps: None,
    };
    if stream && status < 300 && crate::forward::is_sse(response.headers()) {
        let mut stream = response.bytes_stream();
        let mut first_at: Option<u64> = None;
        let mut raw = String::new();
        while let Some(chunk) = stream.next().await {
            let Ok(bytes) = chunk else { break };
            if bytes.is_empty() {
                continue;
            }
            if first_at.is_none() {
                first_at = Some(elapsed_ms(started));
            }
            if raw.len() < MAX_SSE_BYTES {
                raw.push_str(&String::from_utf8_lossy(&bytes));
            }
        }
        let total = elapsed_ms(started);
        let tokens = output_tokens_from_sse(&raw);
        outcome.ttft_ms = first_at;
        outcome.total_ms = Some(total);
        outcome.output_tokens = tokens;
        outcome.tps =
            tokens.and_then(|n| first_at.and_then(|first| tokens_per_second(n, first, total)));
    }
    outcome
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn request_matches_what_real_traffic_sends_for_each_face() {
        let key = SecretString::from_env_value("sk-test-value".into());

        let (url, headers) =
            build_request("https://a.example", &key, NativeFormat::AnthropicMessages);
        assert_eq!(url, "https://a.example/v1/messages");
        assert_eq!(headers.get("x-api-key").unwrap(), "sk-test-value");
        assert!(
            headers.get("authorization").is_none(),
            "Anthropic 面不用 Bearer"
        );
        assert_eq!(headers.get("anthropic-version").unwrap(), "2023-06-01");

        // OpenAI 两个面不带 /v1：要不要 /v1 由基址自己决定（登记里写的就是不含 /v1 的地址）
        for (format, path) in [
            (NativeFormat::OpenAiChat, "/chat/completions"),
            (NativeFormat::OpenAiResponses, "/responses"),
        ] {
            let (url, headers) = build_request("https://a.example", &key, format);
            assert_eq!(url, format!("https://a.example{path}"));
            assert_eq!(
                headers.get("authorization").unwrap(),
                "Bearer sk-test-value"
            );
            assert!(
                headers.get("x-api-key").is_none(),
                "OpenAI 面不用 x-api-key"
            );
        }

        // 请求体是最小合法请求：一句 hi、1 个输出 token、流式、模型名原样带上
        let anthropic: serde_json::Value = serde_json::from_str(&build_body(
            "deepseek-v4-pro",
            NativeFormat::AnthropicMessages,
        ))
        .unwrap();
        assert_eq!(anthropic["model"], "deepseek-v4-pro");
        assert_eq!(anthropic["max_tokens"], 1);
        assert!(anthropic.get("stream").is_none(), "非流式体不带 stream");
        assert_eq!(anthropic["messages"][0]["role"], "user");
        assert_eq!(anthropic["messages"][0]["content"], "hi");

        let chat: serde_json::Value =
            serde_json::from_str(&build_body("deepseek-v4-pro", NativeFormat::OpenAiChat)).unwrap();
        assert_eq!(chat["model"], "deepseek-v4-pro");
        assert_eq!(chat["max_tokens"], 1);
        assert!(chat.get("stream").is_none());
        assert_eq!(chat["messages"][0]["content"], "hi");

        let responses: serde_json::Value = serde_json::from_str(&build_body(
            "deepseek-v4-pro",
            NativeFormat::OpenAiResponses,
        ))
        .unwrap();
        assert_eq!(responses["input"], "hi");
        assert_eq!(responses["max_output_tokens"], 16);
        assert!(responses.get("stream").is_none());
        assert!(responses.get("messages").is_none());

        // 流式体：约 200 字的自我介绍、512 个输出 token 的上限、`stream: true`
        let stream_anthropic: serde_json::Value = serde_json::from_str(&build_stream_body(
            "deepseek-v4-pro",
            NativeFormat::AnthropicMessages,
        ))
        .unwrap();
        assert_eq!(stream_anthropic["stream"], true);
        assert_eq!(stream_anthropic["max_tokens"], PROBE_STREAM_MAX_TOKENS);
        assert_eq!(
            stream_anthropic["messages"][0]["content"],
            PROBE_STREAM_PROMPT
        );
        assert!(PROBE_STREAM_PROMPT.contains("自我介绍"));

        let stream_chat: serde_json::Value = serde_json::from_str(&build_stream_body(
            "deepseek-v4-pro",
            NativeFormat::OpenAiChat,
        ))
        .unwrap();
        assert_eq!(stream_chat["stream"], true);
        assert_eq!(stream_chat["messages"][0]["content"], PROBE_STREAM_PROMPT);

        let stream_responses: serde_json::Value = serde_json::from_str(&build_stream_body(
            "deepseek-v4-pro",
            NativeFormat::OpenAiResponses,
        ))
        .unwrap();
        assert_eq!(stream_responses["stream"], true);
        assert_eq!(stream_responses["input"], PROBE_STREAM_PROMPT);
        assert_eq!(
            stream_responses["max_output_tokens"],
            PROBE_STREAM_MAX_TOKENS
        );

        assert!(PROBE_TIMEOUT <= Duration::from_secs(5));
        assert!(PROBE_STREAM_TIMEOUT <= Duration::from_secs(30));
    }

    #[test]
    fn output_tokens_come_from_usage_first_then_delta_chunks() {
        // Anthropic：message_start 里 output_tokens 为 0，message_delta 里才是最终值
        let anthropic = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":4,\"output_tokens\":0}}}\n\nevent: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"delta\":{\"type\":\"text_delta\",\"text\":\"hi\"}}\n\nevent: message_delta\ndata: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":3}}\n\n";
        assert_eq!(output_tokens_from_sse(anthropic), Some(3));

        // OpenAI chat：尾块 usage 的 completion_tokens
        let chat = "data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\ndata: {\"choices\":[],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":5}}\n\ndata: [DONE]\n\n";
        assert_eq!(output_tokens_from_sse(chat), Some(5));

        // Responses：response.completed 里的 response.usage
        let responses = "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"hi\"}\n\nevent: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"usage\":{\"input_tokens\":2,\"output_tokens\":4}}}\n\n";
        assert_eq!(output_tokens_from_sse(responses), Some(4));

        // 一条 usage 都没有：数带增量的块
        let deltas = "data: {\"choices\":[{\"delta\":{\"content\":\"a\"}}]}\n\ndata: {\"choices\":[{\"delta\":{\"content\":\"b\"}}]}\n\ndata: [DONE]\n\n";
        assert_eq!(output_tokens_from_sse(deltas), Some(2));

        // 什么也没有
        assert_eq!(output_tokens_from_sse(""), None);
    }

    #[test]
    fn tokens_per_second_uses_generation_time_only() {
        assert_eq!(tokens_per_second(10, 200, 1200), Some(10.0));
        assert_eq!(tokens_per_second(1, 100, 100), None, "生成耗时为 0 不算");
        assert_eq!(tokens_per_second(1, 150, 100), None, "总耗时小于首字不算");
    }
}
