//! 浏览器 CORS 白名单：让管理面 Playground 从浏览器直连网关 `/v1/*`。
//!
//! 纯策略 `origin_allowed` 只做字符串比对；HTTP 细节（预检、响应头）都在中间件里。
//! 白名单来自 `GATEWAY_CORS_ORIGINS`（配置解析在 `config.rs`），空列表 = 关闭。
//! 非白名单来源不拦请求，只是不加任何 CORS 响应头。

use axum::{
    extract::{Request, State},
    http::{header, HeaderMap, HeaderName, HeaderValue, Method, StatusCode},
    middleware::Next,
    response::{IntoResponse, Response},
};

use crate::app::AppState;

const ALLOW_METHODS: &str = "GET, POST, OPTIONS";
const ALLOW_HEADERS: &str =
    "content-type, authorization, x-api-key, anthropic-version, anthropic-beta";
const MAX_AGE_SECONDS: &str = "600";

/// 请求的 `Origin` 是否在白名单里。精确匹配（浏览器发来的值本身就是不带尾斜杠的 origin）。
pub fn origin_allowed(origins: &[String], origin: &str) -> bool {
    origins.iter().any(|allowed| allowed == origin)
}

/// 最外层 CORS 中间件。挂载在所有路由和 `DefaultBodyLimit` 之上，保证 401/404/413/429 也带 CORS 头。
pub async fn cors_middleware(State(state): State<AppState>, req: Request, next: Next) -> Response {
    let origin = req
        .headers()
        .get(header::ORIGIN)
        .and_then(|value| value.to_str().ok())
        .map(str::to_owned);
    let allowed = origin
        .as_deref()
        .filter(|value| origin_allowed(&state.cfg.cors_origins, value))
        .map(str::to_owned);

    if is_preflight(req.method(), req.headers()) {
        let Some(origin) = allowed else {
            return next.run(req).await;
        };
        let mut resp = StatusCode::NO_CONTENT.into_response();
        write_cors_headers(resp.headers_mut(), &origin);
        resp.headers_mut().insert(
            header::ACCESS_CONTROL_ALLOW_METHODS,
            HeaderValue::from_static(ALLOW_METHODS),
        );
        resp.headers_mut().insert(
            header::ACCESS_CONTROL_ALLOW_HEADERS,
            HeaderValue::from_static(ALLOW_HEADERS),
        );
        resp.headers_mut().insert(
            header::ACCESS_CONTROL_MAX_AGE,
            HeaderValue::from_static(MAX_AGE_SECONDS),
        );
        return resp;
    }

    let mut resp = next.run(req).await;
    if let Some(origin) = allowed {
        write_cors_headers(resp.headers_mut(), &origin);
    } else if origin.is_some() {
        // 响应内容会随 Origin 变化（是否带 CORS 头），共享缓存必须按 Origin 分键。
        resp.headers_mut()
            .append(header::VARY, HeaderValue::from_static("Origin"));
    }
    resp
}

fn is_preflight(method: &Method, headers: &HeaderMap) -> bool {
    *method == Method::OPTIONS
        && headers.contains_key(HeaderName::from_static("access-control-request-method"))
}

fn write_cors_headers(headers: &mut HeaderMap, origin: &str) {
    let Ok(value) = HeaderValue::from_str(origin) else {
        return;
    };
    headers.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, value);
    headers.insert(
        header::ACCESS_CONTROL_EXPOSE_HEADERS,
        HeaderValue::from_static("x-request-id"),
    );
    headers.append(header::VARY, HeaderValue::from_static("Origin"));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn origin_allowed_matches_exactly() {
        let origins = vec!["http://127.0.0.1:8788".to_string()];
        assert!(origin_allowed(&origins, "http://127.0.0.1:8788"));
        assert!(!origin_allowed(&origins, "http://127.0.0.1:8789"));
        assert!(!origin_allowed(&origins, "http://127.0.0.1:8788/"));
        assert!(!origin_allowed(&[], "http://127.0.0.1:8788"));
    }
}
