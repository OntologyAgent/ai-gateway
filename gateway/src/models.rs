//! 数据面模型列表：`GET /v1/models`（V1.2.1）。
//!
//! 对齐 LiteLLM 的 `/v1/models` 做法：同一路径按请求头切换协议形状——
//! - 带 `anthropic-version` → Anthropic 模型列表（`type: "model"`、`display_name`、`created_at`、
//!   `max_input_tokens` / `max_tokens`，外加 `has_more` / `first_id` / `last_id`）；
//! - 不带 → OpenAI 模型列表（`object: "list"` + `{id, object, created, owned_by}`）。
//!
//! 可见性复用数据面同一套判定（`governance::model_visible`：组织发布矩阵 M3.3 + 密钥可用模型 M4.7），
//! 只列**当前快照里已加载且有可用部署**的模型组（停用接入点、凭证缺失被跳过导致候选为空的组、
//! 没有接入点的组不会出现）；静态 token 模式没有身份，
//! 与数据面放行口径一致（不过滤）。列表本身不是一次模型调用：不产出 UsageFact，只发一条请求观测行。
//! 鉴权失败（401）按同一请求头选错误信封（Anthropic 或 OpenAI 形状）。

use axum::{
    extract::{Request, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    Json,
};
use serde::Serialize;

use crate::{
    app::{AppState, UsageContext},
    auth::{with_request_id, AuthError},
    governance,
    observe::{self, Outcome, RequestObservation},
    request_ctx,
    wire::error::GatewayError,
};

/// OpenAI `created` 与 Anthropic `created_at` 的固定时间戳，取 LiteLLM 的同款默认值
/// （`DEFAULT_MODEL_CREATED_AT_TIME = 1677610602`），模型登记表没有创建时间列。
const MODEL_CREATED_AT_UNIX: u64 = 1_677_610_602;

/// OpenAI 模型对象的 `owned_by`：模型组可能聚合多家供应商，不归属某一家。
const MODEL_OWNED_BY: &str = "ai-gateway";

#[derive(Serialize)]
struct OpenAiModel {
    id: String,
    object: &'static str,
    created: u64,
    owned_by: &'static str,
}

#[derive(Serialize)]
struct OpenAiModelList {
    object: &'static str,
    data: Vec<OpenAiModel>,
}

#[derive(Serialize)]
struct AnthropicModel {
    #[serde(rename = "type")]
    kind: &'static str,
    id: String,
    display_name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    description: Option<String>,
    created_at: String,
    max_input_tokens: Option<i64>,
    max_tokens: Option<i64>,
}

#[derive(Serialize)]
struct AnthropicModelList {
    data: Vec<AnthropicModel>,
    has_more: bool,
    first_id: Option<String>,
    last_id: Option<String>,
}

/// 列表里的一行（协议无关的中间形态）：可见性过滤后从模型组属性取展示字段。
struct ListedModel {
    id: String,
    display_name: String,
    description: Option<String>,
    max_input_tokens: Option<i64>,
    max_tokens: Option<i64>,
}

/// 取调用方可见的模型组，按模型组 `sort_order` 升序、空值最后、同值按组名（M3.2）。
///
/// 没有登记快照（单上游模式）→ 空列表：网关不知道上游有哪些模型，不编造。
/// 候选接入点为空的组（凭证缺失被跳过，#190）按「无可用接入点」不列出：它们进快照只为选路时
/// 报「无可用上游」，不是可用模型。
/// 有身份（虚拟密钥）→ `governance::model_visible` 同时检验组织发布矩阵与密钥 allowed_models；
/// 静态 token 没有身份 → 与数据面一致，不过滤。
fn visible_models(state: &AppState, usage: Option<&UsageContext>) -> Vec<ListedModel> {
    let Some(registry) = state.registry_snapshot() else {
        return Vec::new();
    };
    registry
        .model_list()
        .into_iter()
        .filter(|(group, endpoints)| {
            !endpoints.is_empty() && governance::model_visible(state, usage, group)
        })
        .map(|(group, _)| {
            let info = registry.model_group(group);
            let display_name = info
                .and_then(|group| group.display_name.clone())
                .filter(|name| !name.trim().is_empty())
                .unwrap_or_else(|| group.to_string());
            let description = info
                .and_then(|group| group.description.clone())
                .filter(|description| !description.trim().is_empty());
            ListedModel {
                id: group.to_string(),
                display_name,
                description,
                max_input_tokens: info.and_then(|group| group.default_context_window),
                max_tokens: info.and_then(|group| group.default_max_output_tokens),
            }
        })
        .collect()
}

fn openai_list(models: Vec<ListedModel>) -> OpenAiModelList {
    OpenAiModelList {
        object: "list",
        data: models
            .into_iter()
            .map(|model| OpenAiModel {
                id: model.id,
                object: "model",
                created: MODEL_CREATED_AT_UNIX,
                owned_by: MODEL_OWNED_BY,
            })
            .collect(),
    }
}

fn anthropic_list(models: Vec<ListedModel>) -> AnthropicModelList {
    let created_at = crate::time::rfc3339_from_unix(MODEL_CREATED_AT_UNIX);
    let first_id = models.first().map(|model| model.id.clone());
    let last_id = models.last().map(|model| model.id.clone());
    let data = models
        .into_iter()
        .map(|model| AnthropicModel {
            kind: "model",
            id: model.id,
            display_name: model.display_name,
            description: model.description,
            created_at: created_at.clone(),
            max_input_tokens: model.max_input_tokens,
            max_tokens: model.max_tokens,
        })
        .collect();
    AnthropicModelList {
        data,
        has_more: false,
        first_id,
        last_id,
    }
}

/// 401 响应：按请求头选 Anthropic 或 OpenAI 错误信封。
fn unauthorized_response(is_anthropic: bool, request_id: &str) -> Response {
    if is_anthropic {
        return AuthError.into_response_with_id(request_id);
    }
    let envelope = GatewayError::Authentication("invalid gateway token".to_string()).envelope();
    let resp = (StatusCode::UNAUTHORIZED, Json(envelope)).into_response();
    with_request_id(resp, request_id)
}

/// `GET /v1/models` 处理器。
///
/// 顺序：鉴权（不读 body、不碰上游）→ 过滤可见模型 → 按协议头输出 → 一条请求观测；
/// 401 照常写被拒记录并单独发观测行（不产出 UsageFact）。
pub async fn handle_models(State(state): State<AppState>, req: Request) -> Response {
    let is_anthropic = has_anthropic_version(req.headers());
    let request_id = observe::new_request_id();
    let started = std::time::Instant::now();
    // path 只取路径，不含 query（FR-007）。
    let path = req.uri().path().to_string();
    let source_ip = governance::peer_ip(&req);
    let client = governance::client_id(&req);
    let key_prefix = governance::masked_bearer_prefix(&req);

    let usage = match request_ctx::authenticate(&state, req.headers(), &request_id).await {
        request_ctx::AuthOutcome::Unauthorized(reason) => {
            governance::record_rejection(
                &state,
                &request_id,
                &path,
                401,
                reason,
                source_ip.as_deref(),
                client.as_deref(),
                key_prefix.as_deref(),
                None,
                Some("authentication failed"),
            )
            .await;
            observe::emit(&observe::gateway_rejection(
                &request_id,
                &path,
                401,
                Outcome::Completed,
                started.elapsed().as_millis() as u64,
            ));
            return unauthorized_response(is_anthropic, &request_id);
        }
        request_ctx::AuthOutcome::Authorized(identity) => identity.usage,
    };

    let models = visible_models(&state, usage.as_ref());
    // 列表请求不产出 UsageFact：usage 只用于可见性判定，不调用 finish。
    let response = if is_anthropic {
        Json(anthropic_list(models)).into_response()
    } else {
        Json(openai_list(models)).into_response()
    };
    observe::emit(&RequestObservation {
        request_id: request_id.clone(),
        path,
        stream: false,
        status: 200,
        upstream_ms: None,
        total_ms: started.elapsed().as_millis() as u64,
        first_byte_ms: None,
        outcome: Outcome::Completed,
    });
    with_request_id(response, &request_id)
}

/// LiteLLM 同款判定：只有 `anthropic-version` 请求头的存在与否决定协议形状。
fn has_anthropic_version(headers: &HeaderMap) -> bool {
    headers.contains_key("anthropic-version")
}
