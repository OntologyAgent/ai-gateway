//! 主题1 存储端口：语义层与存储适配层之间**唯一**的接口。
//!
//! 端口是**一次逻辑读**：给定 key 哈希，存储一次返回三段原始数据
//!（key / subject / organization），三段各自可缺。物理布局由适配器决定——
//! SQLite 用一条 `LEFT JOIN`，将来的 Redis 用一次取值。
//!
//! 边界：
//! - 语义层不关心下面是什么存储，只关心「这三段有没有、值是什么」；
//! - 适配器不关心链校验与失败原因，只负责把数据取出来；
//! - 端口不暴露表结构、键名或连接方式。

use std::future::Future;
use std::pin::Pin;

/// 存储不可用。**不带细节**：底层错误文本可能含库路径或连接串。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StoreUnavailable;

pub(crate) type StoreFuture<'a, T> =
    Pin<Box<dyn Future<Output = Result<T, StoreUnavailable>> + Send + 'a>>;

/// 存储里的一行 key。`key_hash` 只用于常量时间复核，不随身份流转。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct VirtualKeyRow {
    pub id: String,
    pub tenant_id: String,
    pub subject_id: String,
    pub key_hash: String,
    pub enabled: bool,
    /// 三个可选默认归属列。旧库没有这些列时适配器填 `None`。
    pub default_project_id: Option<String>,
    pub default_application_id: Option<String>,
    pub default_tool_id: Option<String>,
    /// 可选的到期列 `expires_at`，放库里的**原始字符串**：怎么解释由语义层判定。
    /// 列不存在（旧库）或值为 `NULL` 时适配器填 `None`，表示「没有到期时间」。
    pub expires_at: Option<String>,
    /// 密钥可用模型（M4.7）原始列值（JSON 数组或逗号分隔）；空或缺失 = 不限制。
    pub allowed_models: Option<String>,
    /// keys v7 新归属列。旧库（没有这些列）适配器填 `None` / `false`。
    pub user_id: Option<String>,
    pub organization_id: Option<String>,
    pub team_id: Option<String>,
    pub project_id: Option<String>,
    pub agent_id: Option<String>,
    pub is_service_account: bool,
}

/// 内部用户一行（keys v7 `users`）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct UserRow {
    pub id: String,
    pub tenant_id: String,
    pub enabled: bool,
    pub status: String,
}

/// 团队一行（keys v7 `teams`）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct TeamRow {
    pub id: String,
    pub tenant_id: String,
    pub organization_id: Option<String>,
    pub enabled: bool,
}

/// 项目一行（keys v7 `projects`）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct ProjectRow {
    pub id: String,
    pub tenant_id: String,
    pub team_id: Option<String>,
    pub enabled: bool,
}

/// Agent 一行（keys v7 `agents`）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct AgentRow {
    pub id: String,
    pub tenant_id: String,
    pub enabled: bool,
    pub kill_switch: bool,
}

/// 成员关系是否启用（组织成员 / 团队成员）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct MembershipRow {
    pub enabled: bool,
}

/// 存储里的一行主体。`kind` 是原始字符串，语义由语义层判定。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct SubjectRow {
    pub id: String,
    pub tenant_id: String,
    pub kind: String,
    pub org_id: String,
    pub enabled: bool,
}

/// 存储里的一行组织。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct OrganizationRow {
    pub id: String,
    pub tenant_id: String,
    pub kind: String,
    pub enabled: bool,
}

/// 一次逻辑读的结果：三段各自可缺。
///
/// - 三段全缺 → key 不存在；
/// - key 有、subject 缺 → 主体缺失；
/// - key 与 subject 有、organization 缺 → 组织缺失。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct IdentityRows {
    pub key: Option<VirtualKeyRow>,
    pub subject: Option<SubjectRow>,
    pub organization: Option<OrganizationRow>,
    /// `true` = 密钥库具备 keys v7 新归属列，按新模型（LiteLLM 归属）校验；
    /// `false` = 旧库，保持旧的 key → subject → organization 链。
    pub ownership_model: bool,
    pub user: Option<UserRow>,
    pub team: Option<TeamRow>,
    pub project: Option<ProjectRow>,
    pub agent: Option<AgentRow>,
    pub org_membership: Option<MembershipRow>,
    pub team_membership: Option<MembershipRow>,
}

/// 存储读取接口。实现只有读取语义；不建表、不迁移、不写入。
pub(crate) trait KeyStore: Send + Sync {
    /// 按 key 哈希一次取回三段原始数据。
    fn load<'a>(&'a self, key_hash: &'a str) -> StoreFuture<'a, IdentityRows>;
}
