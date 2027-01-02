//! L2 入口鉴权：静态 token 校验（FR-002）。
//!
//! 接受两种**等价**的凭据头，同一个 token 换成同一个身份：
//! - `Authorization: Bearer <token>`——OpenAI 风格客户端；
//! - `x-api-key: <token>`——Anthropic 官方 SDK、Claude Code 的 `--bare` 模式都发这个头。
//!
//! 两者同时出现时的规则见 `presented_token`（同值放行、异值拒绝、畸形 Bearer 拒绝）。
//!
//! 为什么在 upstream.rs 之外单独一个文件：鉴权是「有没有资格进」，
//! 出站构造是「进来后长什么样」——两者变化原因不同（原则 1）。
//!
//! 两个安全约束：
//! - 常量时间比较（subtle::ConstantTimeEq）：== 的短路会让错误 token 的响应更快，
//!   计时攻击可逐字节猜出 token。
//! - 401 不读 body：调用方必须先 verify_static_token 再 read_request_body，
//!   否则一个伪造 token 的请求也能让网关吃 64 MiB 内存。

use axum::{
    http::{header, HeaderMap, HeaderValue, StatusCode},
    response::{IntoResponse, Response},
};
use subtle::ConstantTimeEq;

use crate::identity::{
    IdentityError, IdentityFailure, ResolvedKey, StoreUnavailable, VirtualKeyResolver,
};
use crate::secret::SecretString;

// 保留 `StoreUnavailable → IdentityError::StoreUnavailable` 的转换。
// 语义层生产代码不得出现 SQL 关键字 `FROM`（AC-1 检索口径，见 docs/design/284-语义与存储各管各的.md），
// 因此转换实现放在读取错误类别的入口模块，不放进 `identity/mod.rs`。
impl From<StoreUnavailable> for IdentityError {
    fn from(_: StoreUnavailable) -> Self {
        Self::StoreUnavailable
    }
}

/// 契约 contracts/http.md「网关 token 无效」响应体。
pub const AUTH_ERROR_BODY: &str =
    r#"{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}"#;

/// 鉴权失败。**无字段**——不携带任何 token 片段，日志里也不可能泄露。
#[derive(Debug, PartialEq, Eq)]
pub struct AuthError;

/// Authorization 头的 scheme。只接受 Bearer（大小写不敏感）。
const BEARER: &str = "bearer";

/// Anthropic 风格的凭据头名。
const API_KEY_HEADER: &str = "x-api-key";

/// 取出 `Authorization: Bearer <token>` 的 token 字节。两种鉴权模式共用这一段解析。
///
/// 解析规则（T012）：scheme 大小写不敏感；scheme 后**恰好一个空格**；其余整体为 token。
/// Bearer 后无空格、两个空格、Basic xxx、空 token、尾随空格 都 → Err。
fn bearer_token(headers: &HeaderMap) -> Result<&[u8], AuthError> {
    let value = headers.get(header::AUTHORIZATION).ok_or(AuthError)?;
    // 先按字节切，不要求 token 是合法 UTF-8（token 可含任意非空白字节）。
    let bytes = value.as_bytes();
    let space = bytes.iter().position(|b| *b == b' ').ok_or(AuthError)?;
    // scheme 不含空格；rest 从空格之后开始（rest[0] 若仍是空格 = 双空格）。
    let scheme = &bytes[..space];
    let rest = &bytes[space + 1..];
    if !scheme.eq_ignore_ascii_case(BEARER.as_bytes()) {
        return Err(AuthError);
    }
    // scheme 后恰好一个空格：rest 不以空格开头，且非空。
    if rest.is_empty() || rest[0] == b' ' {
        return Err(AuthError);
    }
    // 尾随空格也算错（T012 单测：Bearer <token>空格 → Err）。
    if rest.last() == Some(&b' ') {
        return Err(AuthError);
    }
    Ok(rest)
}

/// `x-api-key` 头的值：非空、首尾无空白。
///
/// 头值里的裸空白几乎一定是配置失误（多复制了一个空格、或把换行带了进来），
/// 与其猜「是不是想输这个 token」，不如直接判非法。
fn api_key_token(value: &HeaderValue) -> Result<&[u8], AuthError> {
    let bytes = value.as_bytes();
    let Some(first) = bytes.first() else {
        return Err(AuthError);
    };
    let last = bytes.last().expect("首字节存在则尾字节存在");
    if is_blank(*first) || is_blank(*last) {
        return Err(AuthError);
    }
    Ok(bytes)
}

/// 空白判定：只认空格与制表符（头值里不会有换行）。
fn is_blank(byte: u8) -> bool {
    byte == b' ' || byte == b'\t'
}

/// 取出请求里**出示的凭据**。两种鉴权模式共用这一段解析。
///
/// 优先级：`Authorization` 优先，它不存在时才看 `x-api-key`。
///
/// - `Authorization` 存在 → 只看它，**且必须是合法 Bearer**；畸形（`Basic …`、双空格、
///   空 token）一律 401，**不**退回到 `x-api-key`——畸形头本身就是要拒绝的东西。
/// - `Authorization` 不存在 → 用 `x-api-key`。
///
/// 为什么不是「两个都给且不同就拒绝」：有工具会在每个请求上无差别注入 `x-api-key`，
/// 值往往和真正的凭据不同。Bearer 已经验过的情况下，为这个空白头把请求打回 401 是误伤；
/// 而「Bearer 错、api-key 对」的情形两种设计都拒绝，没有放松。
fn presented_token(headers: &HeaderMap) -> Result<&[u8], AuthError> {
    if headers.contains_key(header::AUTHORIZATION) {
        return bearer_token(headers);
    }
    match headers.get(API_KEY_HEADER) {
        Some(api_key) => api_key_token(api_key),
        None => Err(AuthError),
    }
}

/// 静态 token 模式：校验出示的凭据（Bearer 或 x-api-key）。
///
/// 比较用 ct_eq；长度不同 ct_eq 本身返回 0u8，但先比长度可避免把长度也卷进
/// 常量时间路径（静态 token 的长度不是机密，但**不要**在任何日志里打印它）。
pub fn verify_static_token(headers: &HeaderMap, expected: &SecretString) -> Result<(), AuthError> {
    let token = presented_token(headers)?;
    let expected_bytes = expected.expose().as_bytes();
    if token.len() != expected_bytes.len() {
        return Err(AuthError);
    }
    if token.ct_eq(expected_bytes).into() {
        Ok(())
    } else {
        Err(AuthError)
    }
}

/// 虚拟 key 模式（主题1）：取出 Bearer key，交给解析器换成完整身份。
///
/// 失败一律由调用方转成现有 401；这里只负责把失败归类，供身份错误事件使用。
pub async fn verify_virtual_key(
    headers: &HeaderMap,
    resolver: &dyn VirtualKeyResolver,
) -> Result<ResolvedKey, IdentityFailure> {
    let token = presented_token(headers).map_err(|_| IdentityFailure::Malformed)?;
    match resolver.resolve(token).await {
        Ok(Some(resolved)) => Ok(resolved),
        Ok(None) => Err(IdentityFailure::UnknownKey),
        Err(IdentityError::ChainBroken(reason)) => Err(IdentityFailure::ChainBroken(reason)),
        Err(IdentityError::StoreUnavailable) => Err(IdentityFailure::StoreUnavailable),
    }
}

/// 给 Response 追加 x-request-id。空 id 不插（与 body_limit 策略一致）。
pub fn with_request_id(mut resp: Response, request_id: &str) -> Response {
    if !request_id.is_empty() {
        if let Ok(v) = HeaderValue::from_str(request_id) {
            resp.headers_mut()
                .insert(header::HeaderName::from_static("x-request-id"), v);
        }
    }
    resp
}

impl AuthError {
    pub fn into_response_with_id(self, request_id: &str) -> Response {
        let resp = (
            StatusCode::UNAUTHORIZED,
            [(header::CONTENT_TYPE, "application/json")],
            AUTH_ERROR_BODY,
        )
            .into_response();
        with_request_id(resp, request_id)
    }
}

/// 仅占位：不带 x-request-id。生产路径用 AuthError::into_response_with_id。
impl IntoResponse for AuthError {
    fn into_response(self) -> Response {
        self.into_response_with_id("")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const TOKEN: &str = "gateway-token-0123456789abcdef";

    fn expected() -> SecretString {
        SecretString::from_str_for_test(TOKEN)
    }

    fn hdr(value: &str) -> HeaderMap {
        let mut h = HeaderMap::new();
        h.insert(header::AUTHORIZATION, HeaderValue::from_str(value).unwrap());
        h
    }

    /// 只带 `x-api-key`。
    fn hdr_api(value: &str) -> HeaderMap {
        let mut h = HeaderMap::new();
        h.insert(API_KEY_HEADER, HeaderValue::from_str(value).unwrap());
        h
    }

    /// 两个头都带。
    fn hdr_both(authorization: Option<&str>, api_key: &str) -> HeaderMap {
        let mut h = hdr_api(api_key);
        if let Some(value) = authorization {
            h.insert(header::AUTHORIZATION, HeaderValue::from_str(value).unwrap());
        }
        h
    }

    #[test]
    fn valid_token_passes() {
        assert_eq!(
            verify_static_token(&hdr(&format!("Bearer {TOKEN}")), &expected()),
            Ok(())
        );
    }

    #[test]
    fn scheme_is_case_insensitive() {
        assert_eq!(
            verify_static_token(&hdr(&format!("bearer {TOKEN}")), &expected()),
            Ok(())
        );
        assert_eq!(
            verify_static_token(&hdr(&format!("BEARER {TOKEN}")), &expected()),
            Ok(())
        );
    }

    #[test]
    fn wrong_token_fails() {
        assert_eq!(
            verify_static_token(&hdr("Bearer wrong"), &expected()),
            Err(AuthError)
        );
    }

    #[test]
    fn missing_header_fails() {
        assert_eq!(
            verify_static_token(&HeaderMap::new(), &expected()),
            Err(AuthError)
        );
    }

    #[test]
    fn non_bearer_scheme_fails() {
        assert_eq!(
            verify_static_token(&hdr(&format!("Basic {TOKEN}")), &expected()),
            Err(AuthError)
        );
    }

    #[test]
    fn no_space_after_scheme_fails() {
        assert_eq!(
            verify_static_token(&hdr(&format!("Bearer{TOKEN}")), &expected()),
            Err(AuthError)
        );
    }

    #[test]
    fn two_spaces_fail() {
        assert_eq!(
            verify_static_token(&hdr(&format!("Bearer  {TOKEN}")), &expected()),
            Err(AuthError)
        );
    }

    #[test]
    fn trailing_space_fails() {
        assert_eq!(
            verify_static_token(&hdr(&format!("Bearer {TOKEN} ")), &expected()),
            Err(AuthError)
        );
    }

    #[test]
    fn empty_token_fails() {
        assert_eq!(
            verify_static_token(&hdr("Bearer "), &expected()),
            Err(AuthError)
        );
    }

    #[test]
    fn different_length_fails_without_comparing() {
        assert_eq!(
            verify_static_token(&hdr("Bearer short"), &expected()),
            Err(AuthError)
        );
    }

    // ─── x-api-key（Anthropic 风格客户端）───────────────────────────────

    #[test]
    fn x_api_key_alone_passes() {
        assert_eq!(
            verify_static_token(&hdr_api(TOKEN), &expected()),
            Ok(()),
            "x-api-key 与 Bearer 等价"
        );
    }

    #[test]
    fn x_api_key_wrong_token_fails() {
        assert_eq!(
            verify_static_token(&hdr_api("gateway-token-wrong"), &expected()),
            Err(AuthError)
        );
    }

    #[test]
    fn x_api_key_empty_fails() {
        assert_eq!(
            verify_static_token(&hdr_api(""), &expected()),
            Err(AuthError)
        );
    }

    #[test]
    fn x_api_key_with_surrounding_space_fails() {
        assert_eq!(
            verify_static_token(&hdr_api(&format!(" {TOKEN}")), &expected()),
            Err(AuthError),
            "前导空格是配置失误，不能猜"
        );
        assert_eq!(
            verify_static_token(&hdr_api(&format!("{TOKEN} ")), &expected()),
            Err(AuthError),
            "尾随空格同理（常见于多复制了一个空格）"
        );
    }

    /// 两个头都给、且值相同 → 放行（有的客户端两个都发）。
    #[test]
    fn both_headers_with_same_value_pass() {
        let headers = hdr_both(Some(&format!("Bearer {TOKEN}")), TOKEN);
        assert_eq!(verify_static_token(&headers, &expected()), Ok(()));
    }

    /// 两个头都给且值不同：`Authorization` 优先，Bearer 正确即放行。
    ///
    /// 有工具会无差别注入 `x-api-key`；凭据已由 Bearer 证明，不该被这个空白头打回。
    #[test]
    fn authorization_wins_when_both_headers_disagree() {
        let headers = hdr_both(Some(&format!("Bearer {TOKEN}")), "stale-injected-key");
        assert_eq!(verify_static_token(&headers, &expected()), Ok(()));
    }

    /// 反向：Bearer 是错的、`x-api-key` 是对的 → 仍然 401（优先看不代表会退让）。
    #[test]
    fn wrong_authorization_is_not_rescued_by_valid_api_key() {
        let headers = hdr_both(Some("Bearer wrong-token"), TOKEN);
        assert_eq!(verify_static_token(&headers, &expected()), Err(AuthError));
    }

    /// Authorization 是畸形 Bearer，即使 x-api-key 正确也拒绝——不放过畸形头。
    #[test]
    fn malformed_authorization_is_rejected_even_with_valid_api_key() {
        let basic = hdr_both(Some(&format!("Basic {TOKEN}")), TOKEN);
        assert_eq!(verify_static_token(&basic, &expected()), Err(AuthError));

        let two_spaces = hdr_both(Some(&format!("Bearer  {TOKEN}")), TOKEN);
        assert_eq!(
            verify_static_token(&two_spaces, &expected()),
            Err(AuthError)
        );
    }

    #[test]
    fn error_response_is_contract_shape_with_request_id() {
        let resp = AuthError.into_response_with_id("rid-1");
        assert_eq!(resp.status(), 401);
        assert_eq!(resp.headers().get("x-request-id").unwrap(), "rid-1");
        assert_eq!(
            resp.headers().get(header::CONTENT_TYPE).unwrap(),
            "application/json"
        );
    }

    #[test]
    fn error_response_has_no_request_id_when_empty() {
        let resp = AuthError.into_response();
        assert!(resp.headers().get("x-request-id").is_none());
    }
}
