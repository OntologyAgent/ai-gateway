//! 入口共用管道：鉴权（虚拟 key / 静态 token）+ 归属头读取 + `UsageContext` 构造。
//!
//! 两条入口共用这一段：
//! - `POST /v1/messages`——Anthropic Messages 原生直通（`upstream::handle_messages`）；
//! - `POST /v1/chat/completions`——OpenAI Chat Completions 转换入口（`chat::handle_chat_completions`）。
//!
//! **为什么不各自写一份**：鉴权与归属的失败语义（401 不读 body、不碰上游；
//! 身份失败只发原因类别不回显 key）一旦两处漂移，运维看到的日志就会自相矛盾。
//!
//! **行为等价性**（WP05 T018 的验收口径）：本模块只做搬运，**不新增任何判断**。
//! 直通链路原有的顺序——
//! `auth → 归属头 → 用量上下文 → 读 body → 解压 → 读请求模型 → 熔断 → 构造 → 发送`
//! ——原样保留；错误体、状态码、日志一行都没变。
//!
//! 401 的**响应体**不在本模块产出：直通链路用 Anthropic 形状，转换路径用 OpenAI 形状，
//! 由各自的调用方决定（原则 8：错误分类可 `match`，传播途中不改写）。

use axum::http::HeaderMap;

use crate::{
    app::{AppState, UsageContext},
    auth::{verify_static_token, verify_virtual_key},
    observe,
};

/// 一次请求的身份上下文：鉴权通过后的产物。
pub struct IdentityContext {
    /// 用量上下文。**静态 token 模式下恒为 `None`**——没有身份就没有 UsageFact，
    /// 只有既有的观测行。
    pub usage: Option<UsageContext>,
}

/// 鉴权结果。
pub enum AuthOutcome {
    /// 鉴权通过。
    ///
    /// **装箱**是为了让枚举本身小到指针大小：`UsageContext` 有几百字节，
    /// 直接内联会让这个枚举变成 600 多字节（clippy `large_enum_variant`）。
    Authorized(Box<IdentityContext>),
    /// 鉴权失败（401）。响应体由调用方决定（直通是 Anthropic 形状，转换是 OpenAI 形状）。
    /// 携带稳定的拒绝原因，供被拒记录（M9.3）落库。
    Unauthorized(&'static str),
}

/// 鉴权 → 归属头 → 用量上下文。两条入口共用的第一段管道。
///
/// 失败语义与直通链路**逐字一致**：
/// - 虚拟 key 模式解析失败 → `observe::emit_identity_failure`（只含 request_id 与原因类别）；
/// - 静态 token 模式比较失败 → 不发身份事件（与原实现一致）。
///
/// 归属头必须在 body 被移走之前读出（调用方传入的 `headers` 就是那一刻的快照）。
pub async fn authenticate(state: &AppState, headers: &HeaderMap, request_id: &str) -> AuthOutcome {
    // 1. auth：声明了 key 库 → 虚拟 key（静态 token 不再用于鉴权）；否则静态 token。
    //    两种模式都在读 body 之前完成，401 不读 body、不碰上游。
    //    主题2：解析出的身份**不再丢弃**——它是一次请求能产出 UsageFact 的唯一来源。
    let mut resolved_key = None;
    let mut denial = "invalid_static_token";
    let authorized = match state.identity.as_deref() {
        Some(resolver) => match verify_virtual_key(headers, resolver).await {
            Ok(resolved) => {
                resolved_key = Some(resolved);
                true
            }
            Err(failure) => {
                denial = failure.reason();
                observe::emit_identity_failure(request_id, failure.reason());
                false
            }
        },
        None => verify_static_token(headers, &state.cfg.gateway_token).is_ok(),
    };
    if !authorized {
        return AuthOutcome::Unauthorized(denial);
    }

    // 2. 主题2：归属覆盖头（在 body 被移走之前取出，转发前由剥离谓词统一去除）。
    let attr_project = attribution_header(headers, "x-ai-gateway-project-id");
    let attr_application = attribution_header(headers, "x-ai-gateway-application-id");
    let attr_tool = attribution_header(headers, "x-ai-gateway-tool-id");
    let attr_customer = attribution_header(headers, "x-ai-gateway-customer-id");

    // 3. 主题2：只有完整身份才有用量上下文；静态 token 模式恒为 `None`，零 UsageFact。
    let usage = resolved_key.map(|resolved| {
        let (attributions, mut discards) = crate::usage::merge_attributions(
            crate::usage::RequestAttributionInput {
                project: attr_project.as_deref(),
                application: attr_application.as_deref(),
                tool: attr_tool.as_deref(),
            },
            &resolved.key,
        );
        let customer_id = attr_customer.as_deref().and_then(|raw| {
            match crate::usage::classify_attribution(raw) {
                crate::usage::AttributionValue::Valid => crate::usage::valid_value(raw),
                crate::usage::AttributionValue::Invalid => {
                    discards.invalid_request_values += 1;
                    None
                }
                crate::usage::AttributionValue::Missing => None,
            }
        });
        let mut record = crate::usage::CallRecord::new(
            crate::time::rfc3339_now(),
            request_id.to_string(),
            resolved,
            attributions,
            discards,
        );
        record.customer_id = customer_id;
        UsageContext {
            record,
            sender: state.usage.clone(),
            quota: None,
        }
    });

    AuthOutcome::Authorized(Box::new(IdentityContext { usage }))
}

/// 读取一个归属覆盖头。非 UTF-8 视为非法值（由合并规则丢弃并计数），不报错。
fn attribution_header(headers: &HeaderMap, name: &'static str) -> Option<String> {
    headers
        .get(name)
        .map(|v| String::from_utf8_lossy(v.as_bytes()).into_owned())
}
