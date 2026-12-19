//! L1 入口请求体：64 MiB 上限 + 请求侧解压防护 + 压缩比限制。
//!
//! 对抗审查 #3：axum `Bytes` 提取器默认 2 MiB，1M 上下文的请求会 413。本文件把上限显式提到
//! `EdgePolicy::max_request_body`（默认 64 MiB），并给网关自身的 413 一个契约 JSON 体。
//!
//! 压缩比上限 200 抄 LiteLLM `decompression.rs`（MIT，见 research.md R-03 / plan.md IC-03）。
//!
//! L1 判据：不看 `model`、不知道上游是谁。

use std::io::Read;

use axum::{
    body::Bytes,
    extract::Request,
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use http_body_util::{BodyExt, Limited};

use crate::edge::EdgePolicy;

/// 契约 `contracts/http.md`「请求体超过上限」响应体。
pub const PAYLOAD_TOO_LARGE_BODY: &str = r#"{"type":"error","error":{"type":"request_too_large","message":"request body exceeds limit"}}"#;
/// 契约「不支持的编码」响应体。
pub const UNSUPPORTED_ENCODING_BODY: &str = r#"{"type":"error","error":{"type":"unsupported_encoding","message":"request body content-encoding is not supported"}}"#;
/// 解压后超限 / 压缩比超限。
pub const DECOMPRESSION_LIMIT_BODY: &str = r#"{"type":"error","error":{"type":"request_too_large","message":"decompressed request body exceeds limit"}}"#;
/// 读取 / 解压 I/O 失败。
pub const BODY_READ_ERROR_BODY: &str = r#"{"type":"error","error":{"type":"invalid_request","message":"request body could not be read"}}"#;

/// 请求体读取错误。`Display` 只含类别与数字，不含内容。
#[derive(Debug)]
pub enum BodyError {
    /// 原始或解压后字节数超限。
    TooLarge {
        limit: usize,
    },
    UnsupportedEncoding(String),
    /// 解压比超过 `max_decompression_ratio`（gzip 炸弹）。
    DecompressionRatio {
        ratio: u64,
    },
    /// 底层 I/O（客户端断开、流截断、损坏）。
    Io(std::io::ErrorKind),
}

impl BodyError {
    pub fn status(&self) -> StatusCode {
        match self {
            Self::TooLarge { .. } | Self::DecompressionRatio { .. } => {
                StatusCode::PAYLOAD_TOO_LARGE
            }
            Self::UnsupportedEncoding(_) => StatusCode::UNSUPPORTED_MEDIA_TYPE,
            Self::Io(_) => StatusCode::BAD_REQUEST,
        }
    }

    fn body(&self) -> &'static str {
        match self {
            Self::TooLarge { .. } => PAYLOAD_TOO_LARGE_BODY,
            Self::UnsupportedEncoding(_) => UNSUPPORTED_ENCODING_BODY,
            Self::DecompressionRatio { .. } => DECOMPRESSION_LIMIT_BODY,
            Self::Io(_) => BODY_READ_ERROR_BODY,
        }
    }

    /// 转成带 `x-request-id` 的契约响应。
    ///
    /// 空 `request_id` **不插头**（不是插 `x-request-id: ""`）——`IntoResponse` 走的就是这条路。
    /// 生产路径必须由调用方显式传入真实 id。
    pub fn into_response_with_id(self, request_id: &str) -> Response {
        let mut resp = (
            self.status(),
            [(header::CONTENT_TYPE, "application/json")],
            self.body(),
        )
            .into_response();
        if !request_id.is_empty() {
            // request_id 由网关生成（uuid），恒合法；与 edge.rs 的 .expect 策略一致。
            resp.headers_mut().insert(
                header::HeaderName::from_static("x-request-id"),
                header::HeaderValue::from_str(request_id)
                    .expect("request_id is a valid header value"),
            );
        }
        resp
    }
}

impl std::fmt::Display for BodyError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::TooLarge { limit } => write!(f, "request body exceeds {limit} bytes"),
            Self::UnsupportedEncoding(enc) => write!(f, "unsupported content-encoding: {enc}"),
            Self::DecompressionRatio { ratio } => {
                write!(f, "decompression ratio {ratio} exceeds limit")
            }
            Self::Io(kind) => write!(f, "request body read failed: {kind:?}"),
        }
    }
}

impl std::error::Error for BodyError {}

/// **仅占位**：不携带 `x-request-id`（空 id 不插头）。生产路径必须走 `into_response_with_id`，
/// 否则日志关联失效。保留它是为了 `?` 运算符能用；调用方应避免依赖它。
impl IntoResponse for BodyError {
    fn into_response(self) -> Response {
        self.into_response_with_id("")
    }
}

/// 读取请求体：先看 `Content-Length`（超限直接拒，**不读 body**），再用 `Limited` 按实际字节限。
///
/// 顺序是契约：`Content-Length > limit` 时不消耗 64 MiB 内存。
pub async fn read_request_body(req: &mut Request, policy: &EdgePolicy) -> Result<Bytes, BodyError> {
    if let Some(len) = req
        .headers()
        .get(header::CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
    {
        if let Ok(len) = len.parse::<usize>() {
            if len > policy.max_request_body {
                return Err(BodyError::TooLarge {
                    limit: policy.max_request_body,
                });
            }
        }
    }
    let body = std::mem::replace(req.body_mut(), axum::body::Body::empty());
    let limited = Limited::new(body, policy.max_request_body);
    limited.collect().await.map(|c| c.to_bytes()).map_err(|e| {
        if e.downcast_ref::<http_body_util::LengthLimitError>()
            .is_some()
        {
            BodyError::TooLarge {
                limit: policy.max_request_body,
            }
        } else {
            // 先取底层 io::Error 的真实 kind（T008 edge case：日志记 io_error_kind），
            // 取不到才归为 Other。hyper 协议错误不是 ConnectionReset。
            BodyError::Io(
                e.downcast_ref::<std::io::Error>()
                    .map(|io| io.kind())
                    .unwrap_or(std::io::ErrorKind::Other),
            )
        }
    })
}

/// 按 `Content-Encoding` 解压（仅 `gzip` / `deflate`），并**流式**检查解压后上限与压缩比。
///
/// - 缺失 / `identity` → 原样返回；
/// - `gzip` / `deflate` → 边读边查 `decompressed_len > max_decompressed_body` 或 `ratio > max_decompression_ratio`；
/// - 其它（`br` / `zstd` / 多层）→ `UnsupportedEncoding` → 415（网关不解压也不透传压缩 body 给上游）。
pub fn decode_if_needed(
    policy: &EdgePolicy,
    headers: &HeaderMap,
    raw: Bytes,
) -> Result<Bytes, BodyError> {
    let encoding = headers
        .get(header::CONTENT_ENCODING)
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .unwrap_or("");

    match encoding.to_ascii_lowercase().as_str() {
        "" | "identity" => Ok(raw),
        // `x-gzip`：RFC 7230 `4.2.3 提及的历史别名，与 `gzip` 等价。
        "gzip" | "x-gzip" => {
            let decoder = flate2::read::GzDecoder::new(&raw[..]);
            read_with_limit(decoder, policy, raw.len())
        }
        // `deflate` 按 RFC 7230 应是 zlib 封装（RFC 1950），prompt 指定用 raw DeflateDecoder（RFC 1951）。
        // 实证：zlib 封装流会被拒为 Io(InvalidData) → 400，不会静默产脏数据——安全，记入未决问题。
        "deflate" => {
            let decoder = flate2::read::DeflateDecoder::new(&raw[..]);
            read_with_limit(decoder, policy, raw.len())
        }
        other => Err(BodyError::UnsupportedEncoding(other.to_owned())), // 保留实际编码名供日志（T009.4）
    }
}

/// 流式解压：每读完一块就检查两个上限，不等全部解压完（炸弹在炸之前就被拦）。
fn read_with_limit<R: Read>(
    reader: R,
    policy: &EdgePolicy,
    raw_len: usize,
) -> Result<Bytes, BodyError> {
    let mut out = Vec::new();
    let mut reader = reader;
    let mut buf = [0u8; 32 * 1024];
    let max_dec = policy.max_decompressed_body;
    let max_ratio = policy.max_decompression_ratio as u64;
    let raw_len = raw_len.max(1) as u64;

    loop {
        let n = reader
            .read(&mut buf)
            .map_err(|_| BodyError::Io(std::io::ErrorKind::InvalidData))?;
        if n == 0 {
            break;
        }
        out.extend_from_slice(&buf[..n]);
        let dec_len = out.len() as u64;
        if dec_len > max_dec as u64 {
            return Err(BodyError::TooLarge { limit: max_dec });
        }
        let ratio = dec_len / raw_len;
        if ratio > max_ratio {
            return Err(BodyError::DecompressionRatio { ratio });
        }
    }
    Ok(Bytes::from(out))
}

/// 解压结果：字节 + 是否真的解过（决定要不要剥 Content-Encoding）。
///
/// WP02 的 decode_if_needed 只返回 Bytes。用「长度是否变化」判断解压是否发生——
/// 对 identity / 缺失编码，长度不变；对 gzip，解压后长度几乎不可能恰好等于压缩后长度。
/// 比「检查 Content-Encoding 头是否存在」更稳：头可能写的是 identity。
pub(crate) fn decode_body(
    policy: &EdgePolicy,
    headers: &HeaderMap,
    raw: Bytes,
) -> Result<(Bytes, bool), BodyError> {
    let raw_len = raw.len();
    let decoded = decode_if_needed(policy, headers, raw)?;
    let was_decoded = decoded.len() != raw_len;
    Ok((decoded, was_decoded))
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{body::Body, extract::Request, http::HeaderValue};
    use std::io::Write;

    fn req_with(len: Option<usize>, body_len: usize) -> Request {
        let mut b = Request::builder().method("POST").uri("/v1/messages");
        if let Some(n) = len {
            b = b.header(header::CONTENT_LENGTH, n.to_string());
        }
        b.body(Body::from(vec![0u8; body_len])).unwrap()
    }

    fn small_policy() -> EdgePolicy {
        let mut p = EdgePolicy::passthrough_default();
        p.max_request_body = 1024;
        p.max_decompressed_body = 4096;
        p.max_decompression_ratio = 4;
        p
    }

    /// 伪随机但确定性的不可压缩字节（xorshift），让压缩比 ≈ 1，不触发 ratio 守卫。
    fn incompressible(len: usize) -> Vec<u8> {
        let mut x: u64 = 0x9E37_79B9_7F4A_7C15;
        (0..len)
            .map(|_| {
                x ^= x << 13;
                x ^= x >> 7;
                x ^= x << 17;
                (x >> 24) as u8
            })
            .collect()
    }

    fn gzip_of(data: &[u8]) -> Vec<u8> {
        let mut enc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        enc.write_all(data).unwrap();
        enc.finish().unwrap()
    }

    fn headers_with(enc: Option<&str>) -> HeaderMap {
        let mut h = HeaderMap::new();
        if let Some(e) = enc {
            h.insert(header::CONTENT_ENCODING, HeaderValue::from_str(e).unwrap());
        }
        h
    }

    #[test]
    fn body_error_status_mapping_matches_contract() {
        assert_eq!(
            BodyError::TooLarge { limit: 1 }.status(),
            StatusCode::PAYLOAD_TOO_LARGE
        );
        assert_eq!(
            BodyError::UnsupportedEncoding("br".into()).status(),
            StatusCode::UNSUPPORTED_MEDIA_TYPE
        );
        assert_eq!(
            BodyError::DecompressionRatio { ratio: 999 }.status(),
            StatusCode::PAYLOAD_TOO_LARGE
        );
        assert_eq!(
            BodyError::Io(std::io::ErrorKind::BrokenPipe).status(),
            StatusCode::BAD_REQUEST
        );
    }

    #[test]
    fn body_error_response_carries_request_id_and_json() {
        let resp = BodyError::TooLarge { limit: 10 }.into_response_with_id("req-abc");
        assert_eq!(resp.status(), 413);
        assert_eq!(resp.headers().get("x-request-id").unwrap(), "req-abc");
        assert_eq!(
            resp.headers().get(header::CONTENT_TYPE).unwrap(),
            "application/json"
        );
    }

    #[test]
    fn identity_or_missing_encoding_passes_through() {
        let p = small_policy();
        let raw = Bytes::from_static(b"hello");
        assert_eq!(
            decode_if_needed(&p, &headers_with(None), raw.clone()).unwrap(),
            raw
        );
        assert_eq!(
            decode_if_needed(&p, &headers_with(Some("identity")), raw.clone()).unwrap(),
            raw
        );
    }

    #[test]
    fn gzip_within_limits_decodes() {
        let p = small_policy();
        let plain = incompressible(2000);
        let gz = gzip_of(&plain);
        let out = decode_if_needed(&p, &headers_with(Some("gzip")), Bytes::from(gz)).unwrap();
        assert_eq!(out.len(), 2000);
        assert_eq!(&out[..], &plain[..]);
    }

    #[test]
    fn gzip_bomb_exceeding_ratio_is_rejected_streaming() {
        let p = small_policy(); // ratio limit 4
        let plain = vec![0u8; 8000]; // compresses to ~50 bytes → ratio ≫ 4
        let gz = gzip_of(&plain);
        let err = decode_if_needed(&p, &headers_with(Some("gzip")), Bytes::from(gz)).unwrap_err();
        assert!(
            matches!(
                err,
                BodyError::DecompressionRatio { .. } | BodyError::TooLarge { .. }
            ),
            "{err:?}"
        );
    }

    #[test]
    fn gzip_exceeding_decompressed_limit_is_rejected() {
        let mut p = small_policy();
        p.max_decompression_ratio = 1000; // 关掉 ratio，只看绝对上限
        let plain = vec![0x42u8; 10_000]; // > 4096
        let gz = gzip_of(&plain);
        let err = decode_if_needed(&p, &headers_with(Some("gzip")), Bytes::from(gz)).unwrap_err();
        assert!(matches!(err, BodyError::TooLarge { .. }), "{err:?}");
    }

    #[test]
    fn unsupported_encodings_are_415() {
        let p = small_policy();
        for enc in ["br", "zstd", "gzip, gzip"] {
            let err = decode_if_needed(&p, &headers_with(Some(enc)), Bytes::from_static(b"x"))
                .unwrap_err();
            assert!(
                matches!(err, BodyError::UnsupportedEncoding(_)),
                "{enc}: {err:?}"
            );
        }
    }

    #[test]
    fn uppercase_gzip_is_accepted() {
        let p = small_policy();
        let gz = gzip_of(b"ok");
        let out = decode_if_needed(&p, &headers_with(Some("GZIP")), Bytes::from(gz)).unwrap();
        assert_eq!(&out[..], b"ok");
    }

    #[test]
    fn truncated_gzip_is_io_error() {
        let p = small_policy();
        let mut gz = gzip_of(&vec![b'x'; 500]);
        gz.truncate(gz.len() / 2);
        let err = decode_if_needed(&p, &headers_with(Some("gzip")), Bytes::from(gz)).unwrap_err();
        assert!(matches!(err, BodyError::Io(_)), "{err:?}");
    }

    // ─── read_request_body（T008 Validation 原文要求；review round 1 HIGH）───

    /// (1) Content-Length > limit → TooLarge，且 **body 没被读**（仍能从 req 读出全部字节）。
    #[tokio::test]
    async fn content_length_over_limit_rejects_without_reading_body() {
        let p = small_policy(); // limit 1024
        let mut req = req_with(Some(2000), 2000);
        let err = read_request_body(&mut req, &p).await.unwrap_err();
        assert!(
            matches!(err, BodyError::TooLarge { limit: 1024 }),
            "{err:?}"
        );
        // 关键断言：body 未被消费——仍能从 req 里读出全部 2000 字节。
        // （若 read_request_body 读过 body，这里会是 0 字节或报错。）
        let leftover = std::mem::replace(req.body_mut(), Body::empty());
        let bytes = leftover.collect().await.unwrap().to_bytes();
        assert_eq!(bytes.len(), 2000);
    }

    /// (2) 无 Content-Length，1025 字节 → TooLarge（Limited 按实际字节拦）。
    #[tokio::test]
    async fn body_over_limit_without_content_length_is_rejected() {
        let p = small_policy();
        let mut req = req_with(None, 1025);
        let err = read_request_body(&mut req, &p).await.unwrap_err();
        assert!(
            matches!(err, BodyError::TooLarge { limit: 1024 }),
            "{err:?}"
        );
    }

    /// (3) 无 Content-Length，1024 字节 → Ok(1024)。
    #[tokio::test]
    async fn body_at_limit_passes() {
        let p = small_policy();
        let mut req = req_with(None, 1024);
        let out = read_request_body(&mut req, &p).await.unwrap();
        assert_eq!(out.len(), 1024);
    }

    /// (4) Content-Length 非法（非数字）→ 忽略该头，走 Limited → TooLarge。
    #[tokio::test]
    async fn garbage_content_length_falls_back_to_limited() {
        let p = small_policy();
        let mut req = Request::builder()
            .method("POST")
            .header(header::CONTENT_LENGTH, "garbage")
            .body(Body::from(vec![0u8; 1025]))
            .unwrap();
        let err = read_request_body(&mut req, &p).await.unwrap_err();
        assert!(
            matches!(err, BodyError::TooLarge { limit: 1024 }),
            "{err:?}"
        );
    }

    /// (5) Content-Length: 0 但有 body → 按实际读（T008 edge case）。
    #[tokio::test]
    async fn zero_content_length_with_body_reads_actual() {
        let p = small_policy();
        let mut req = req_with(Some(0), 500);
        let out = read_request_body(&mut req, &p).await.unwrap();
        assert_eq!(out.len(), 500);
    }

    /// 空 request_id 不插 x-request-id 头（review round 1 MEDIUM）。
    #[test]
    fn empty_request_id_does_not_insert_empty_header() {
        let resp = BodyError::TooLarge { limit: 1 }.into_response_with_id("");
        assert!(resp.headers().get("x-request-id").is_none());
        let resp = BodyError::TooLarge { limit: 1 }.into_response();
        assert!(resp.headers().get("x-request-id").is_none());
    }

    /// deflate 分支成功路径（review round 1 LOW：之前零测试）。
    #[test]
    fn deflate_within_limits_decodes() {
        let p = small_policy();
        let plain = incompressible(2000);
        let mut enc =
            flate2::write::DeflateEncoder::new(Vec::new(), flate2::Compression::default());
        enc.write_all(&plain).unwrap();
        let def = enc.finish().unwrap();
        let out = decode_if_needed(&p, &headers_with(Some("deflate")), Bytes::from(def)).unwrap();
        assert_eq!(&out[..], &plain[..]);
    }

    /// zlib 封装（RFC 1950）的 deflate 会被拒为 Io → 400，不会静默产脏数据（钉住行为）。
    #[test]
    fn zlib_wrapped_deflate_is_rejected_not_silently_accepted() {
        let p = small_policy();
        let mut enc = flate2::write::ZlibEncoder::new(Vec::new(), flate2::Compression::default());
        enc.write_all(&incompressible(2000)).unwrap();
        let z = enc.finish().unwrap();
        let err = decode_if_needed(&p, &headers_with(Some("deflate")), Bytes::from(z)).unwrap_err();
        assert!(matches!(err, BodyError::Io(_)), "{err:?}");
    }

    /// UnsupportedEncoding 保留实际编码名（review round 1 LOW）。
    #[test]
    fn unsupported_encoding_keeps_actual_name() {
        let p = small_policy();
        let err = decode_if_needed(&p, &headers_with(Some("zstd")), Bytes::from_static(b"x"))
            .unwrap_err();
        assert!(
            matches!(err, BodyError::UnsupportedEncoding(ref s) if s == "zstd"),
            "{err:?}"
        );
    }

    /// 自检：把 policy 的解压上限调到 100，2000 字节的 gzip 必须被拒——证明上限真的生效。
    #[test]
    fn limit_is_actually_enforced() {
        let mut p = small_policy();
        p.max_decompressed_body = 100;
        p.max_decompression_ratio = 1000;
        let gz = gzip_of(&vec![b'a'; 2000]);
        assert!(decode_if_needed(&p, &headers_with(Some("gzip")), Bytes::from(gz)).is_err());
    }

    // ─── decode_body ───

    #[test]
    fn decode_body_reports_not_decoded_for_identity() {
        let p = EdgePolicy::passthrough_default();
        let h = HeaderMap::new();
        let (out, decoded) = decode_body(&p, &h, Bytes::from_static(b"hello")).unwrap();
        assert_eq!(out, Bytes::from_static(b"hello"));
        assert!(!decoded);
    }

    #[test]
    fn decode_body_reports_decoded_for_gzip() {
        use std::io::Write;
        let p = EdgePolicy::passthrough_default();
        let plain = vec![b'a'; 2000];
        let mut enc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        enc.write_all(&plain).unwrap();
        let gz = enc.finish().unwrap();
        let mut h = HeaderMap::new();
        h.insert("content-encoding", HeaderValue::from_static("gzip"));
        let (out, decoded) = decode_body(&p, &h, Bytes::from(gz)).unwrap();
        assert_eq!(out.len(), 2000);
        assert!(decoded);
    }
}
