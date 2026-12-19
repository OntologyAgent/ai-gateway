//! L6 响应侧：按上游 Content-Type 分流——SSE 逐字节透传，非 SSE 收集后返回。
//!
//! **旁路只读解析（主题2 起）**：转发语义仍是不解析——响应字节原样透传，
//! 分流只看 Content-Type 头。主题2 在此基础上增加了**只读**的用量观测：
//! 非流式在已收集的字节缓冲上提取一次，流式把每个分片的只读引用喂给滚动汇总器。
//! 观测器**不拥有、不改写、不重排**任何字节；解析失败只影响事件字段，绝不影响转发。
//! 任何 serde_json 解析结果都不得用于构造下游响应体。
//!
//! Cancel 语义（FR-009，已收窄为流式阶段）：RAII——hyper 在客户端断连时 drop Body →
//! drop ObservedStream → drop 内层 bytes_stream → reqwest 关闭连接。不写显式 abort()。
//!
//! 提前 EOF 不补造：上游在 message_stop 之前关闭，客户端收到的就是它收到的，
//! 网关绝不往下游写 message_stop / [DONE] / 空行。

use std::{
    cell::Cell,
    pin::Pin,
    task::{Context, Poll},
    time::Instant,
};

use axum::{
    body::Body,
    http::{header, HeaderMap, StatusCode},
    response::Response,
};
use futures_util::{ready, Stream};

use crate::{
    edge,
    observe::{self, Outcome, RequestObservation},
    stream_finish::StreamFinish,
};

/// 上游响应是否 SSE。纯函数，只看 Content-Type。
///
/// 按 ; 切出 media type 再比较——charset 等参数不影响判定。
pub fn is_sse(upstream_headers: &HeaderMap) -> bool {
    upstream_headers
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .map(|ct| {
            ct.split(';')
                .next()
                .map(|mt| mt.trim().eq_ignore_ascii_case("text/event-stream"))
                .unwrap_or(false)
        })
        .unwrap_or(false)
}

/// 包装上游字节流，记录 outcome 并在 Drop 时输出一条 RequestObservation。
///
/// 为什么需要 Drop：hyper 在客户端断连时直接 drop Body，没有回调。把「记录」放在
/// Drop 里，不管怎么退出（正常、断连、panic）都会执行——原则 16，RAII。
pub struct ObservedStream<S> {
    inner: Pin<Box<S>>,
    first_byte_at: Option<Instant>,
    outcome: Cell<Option<Outcome>>,
    /// 收尾凭据：观测、用量、熔断名额由共享的 `StreamFinish` 统一收尾（主题2/3）。
    finish: StreamFinish,
}

impl<S> ObservedStream<S> {
    pub fn new(
        inner: S,
        request_id: String,
        path: String,
        status: u16,
        started: Instant,
        upstream_ms: Option<u64>,
        ctx: crate::app::RequestContext,
    ) -> Self {
        let crate::app::RequestContext { usage, permit } = ctx;
        Self {
            inner: Box::pin(inner),
            first_byte_at: None,
            outcome: Cell::new(None),
            finish: StreamFinish {
                request_id,
                path,
                started,
                status,
                upstream_ms,
                usage,
                accumulator: crate::usage::stream::StreamUsageAccumulator::new(),
                permit: Some(permit),
            },
        }
    }
}

impl<S> Drop for ObservedStream<S> {
    fn drop(&mut self) {
        // Drop 时 outcome 还是 None → 客户端断连（没走到 None 也没走到 Err）。
        // 主题2：正常结束、上游错误、客户端断连都汇聚到 Drop——一次请求只在这里收尾一次。
        let outcome = self.outcome.get().unwrap_or(Outcome::ClientDisconnected);
        self.finish.finish(self.first_byte_at, outcome);
    }
}

impl<S: Stream<Item = Result<bytes::Bytes, reqwest::Error>>> Stream for ObservedStream<S> {
    type Item = Result<bytes::Bytes, std::io::Error>;

    fn poll_next(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        // SAFETY: inner 是 Pin<Box<S>>，Unpin 成立；其它字段不依赖 Pin。
        let this = self.get_mut();
        // ready! 把 Pending 直接透传出去；这里拿到的已经是 Ready 内部的值。
        match ready!(this.inner.as_mut().poll_next(cx)) {
            Some(Ok(chunk)) => {
                if this.first_byte_at.is_none() {
                    this.first_byte_at = Some(Instant::now());
                }
                // 主题2：旁路喂一份只读引用给滚动汇总器，chunk 本身原样往下传。
                this.finish.push_usage(&chunk);
                Poll::Ready(Some(Ok(chunk)))
            }
            Some(Err(_e)) => {
                // 不把 e.to_string() 传给下游——可能含 URL。
                this.outcome.set(Some(Outcome::UpstreamError));
                Poll::Ready(Some(Err(std::io::Error::other("upstream stream error"))))
            }
            None => {
                this.outcome.set(Some(Outcome::Completed));
                Poll::Ready(None) // 绝不补造任何字节
            }
        }
    }
}

/// 上游响应 → 客户端响应。按 Content-Type 分流，3xx 原样透传 Location。
///
/// 响应头：先经 edge::response_headers_to_client 过滤（白名单 + 去 content-length + 加 x-request-id），
/// 再对 3xx 额外逐值复制 Location（契约清单没有 location，但 C-009 要求原样透传）。
pub async fn relay(
    resp: reqwest::Response,
    request_id: String,
    path: String,
    started: Instant,
    upstream_ms: u64,
    format: crate::registry::NativeFormat,
    ctx: crate::app::RequestContext,
) -> Response {
    let crate::app::RequestContext { mut usage, permit } = ctx;
    let status = StatusCode::from_u16(resp.status().as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
    let is_redirect = status.is_redirection();
    let mut headers = edge::response_headers_to_client(resp.headers(), &request_id);
    if is_redirect {
        for v in resp.headers().get_all(header::LOCATION) {
            if let Ok(v) = axum::http::HeaderValue::from_bytes(v.as_bytes()) {
                headers.append(header::LOCATION, v);
            }
        }
    }

    if is_sse(resp.headers()) {
        let stream = resp.bytes_stream();
        let observed = ObservedStream::new(
            stream,
            request_id,
            path,
            status.as_u16(),
            started,
            Some(upstream_ms),
            crate::app::RequestContext { usage, permit },
        );
        build_response(status, headers, Body::from_stream(observed))
    } else {
        // 非流式：收集完整 body。拿到响应头之后的 body 错误，客户端还没收到任何字节，
        // 所以可以安全返回网关 502（与 WP03「没拿到响应头 → 502」统一）。
        let response = match resp.bytes().await {
            Ok(bytes) => {
                // 主题2：在**同一字节缓冲**上旁路提取，解析失败只影响事件字段。
                // 原生面回的是客户端要的形状，不做 Anthropic 旁路提取（2b 再按协议补）。
                // 按接入点协议取用量：形状不同，字段名不同。
                if let Some(u) = usage.as_mut() {
                    use crate::registry::NativeFormat;
                    let extracted = match format {
                        NativeFormat::AnthropicMessages => {
                            crate::usage::extract::extract_non_stream(&bytes)
                        }
                        NativeFormat::OpenAiChat => {
                            crate::usage::extract::extract_openai_chat(&bytes)
                        }
                        NativeFormat::OpenAiResponses => {
                            crate::usage::extract::extract_openai_responses(&bytes)
                        }
                    };
                    u.record.served_model = extracted.model;
                    u.record.usage = extracted.usage;
                }
                observe::emit(&RequestObservation {
                    request_id,
                    path,
                    stream: false,
                    status: status.as_u16(),
                    upstream_ms: Some(upstream_ms),
                    total_ms: started.elapsed().as_millis() as u64,
                    // 非流式没有「首字节」语义。
                    first_byte_ms: None,
                    outcome: Outcome::Completed,
                });
                if let Some(u) = usage {
                    u.finish(started, None, status.as_u16());
                }
                build_response(status, headers, Body::from(bytes))
            }
            Err(_) => {
                observe::emit(&RequestObservation {
                    request_id: request_id.clone(),
                    path,
                    stream: false,
                    // 客户端拿到的是网关 502，不是上游状态码。
                    status: 502,
                    upstream_ms: Some(upstream_ms),
                    total_ms: started.elapsed().as_millis() as u64,
                    first_byte_ms: None,
                    outcome: Outcome::UpstreamError,
                });
                if let Some(u) = usage {
                    u.finish(started, None, 502);
                }
                crate::upstream::UpstreamError { kind: "body" }.into_response_with_id(&request_id)
            }
        };
        // 主题3：非流式在响应构造完成后归还 HalfOpen 名额。
        drop(permit);
        response
    }
}

/// 逐头插入（不用 set_headers——它的合并/替换语义不直观，会丢多值）。
fn build_response(status: StatusCode, headers: HeaderMap, body: Body) -> Response {
    let mut builder = Response::builder().status(status);
    for (k, v) in &headers {
        builder = builder.header(k, v);
    }
    builder.body(body).expect("valid status and headers")
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::HeaderValue;

    fn ct(v: &str) -> HeaderMap {
        let mut h = HeaderMap::new();
        h.insert(header::CONTENT_TYPE, HeaderValue::from_str(v).unwrap());
        h
    }

    #[test]
    fn is_sse_recognizes_event_stream() {
        assert!(is_sse(&ct("text/event-stream")));
        assert!(is_sse(&ct("text/event-stream; charset=utf-8")));
        assert!(is_sse(&ct("TEXT/EVENT-STREAM")));
        assert!(is_sse(&ct("text/event-stream;charset=utf-8"))); // 无空格也要认
    }

    #[test]
    fn is_sse_rejects_other_types() {
        assert!(!is_sse(&ct("application/json")));
        assert!(!is_sse(&ct("application/json; charset=utf-8")));
        assert!(!is_sse(&ct("text/plain")));
        assert!(!is_sse(&HeaderMap::new())); // 缺失
    }

    #[test]
    fn is_sse_takes_first_value_when_multiple() {
        let mut h = HeaderMap::new();
        h.append(
            header::CONTENT_TYPE,
            HeaderValue::from_static("text/event-stream"),
        );
        h.append(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/json"),
        );
        assert!(is_sse(&h)); // get() 取第一个
    }
}
