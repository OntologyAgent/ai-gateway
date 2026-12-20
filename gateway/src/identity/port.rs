//! 主题1 存储端口：语义层与存储适配层之间**唯一**的接口。
//!
//! 端口是**一次逻辑读**：给定 key 哈希，存储一次返回密钥行、归属与关联表行（用户 / 团队 / 项目 /
//! Agent / 组织 / 成员关系）。物理布局由适配器决定；语义层不关心下面是什么存储，只关心值是什么。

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
    pub key_hash: String,
    pub enabled: bool,
    /// 三个可选默认归属列。旧库没有这些列时适配器填 `None`。
    pub default_project_id: Option<String>,
    pub default_application_id: Option<String>,
    pub default_tool_id: Option<String>,
    /// 可选的到期列 `expires_at`，放库里的**原始字符串**：怎么解释由语义层判定。
    pub expires_at: Option<String>,
    /// 密钥可用模型（M4.7）原始列值（JSON 数组或逗号分隔）；空或缺失 = 不限制。
    pub allowed_models: Option<String>,
    /// 密钥封禁标志（keys v10）：封禁后认证失败，可解封；老库缺列恒为 false。
    pub blocked: bool,
    /// keys v7+ 新归属列：用户 / 组织 / 团队 / 项目 / Agent；`is_service_account` 标记服务账号。
    pub user_id: Option<String>,
    pub organization_id: Option<String>,
    pub team_id: Option<String>,
    pub project_id: Option<String>,
    pub agent_id: Option<String>,
    pub is_service_account: bool,
}

/// 内部用户一行（`users`）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct UserRow {
    pub id: String,
    pub tenant_id: String,
    pub enabled: bool,
    pub status: String,
}

/// 团队一行（`teams`）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct TeamRow {
    pub id: String,
    pub tenant_id: String,
    pub organization_id: Option<String>,
    pub enabled: bool,
    /// teams.models 原始列值（JSON 数组或逗号分隔）；None = 不限制模型。
    pub models: Option<String>,
}

/// 项目一行（`projects`）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct ProjectRow {
    pub id: String,
    pub tenant_id: String,
    pub team_id: Option<String>,
    pub enabled: bool,
    /// projects.models 原始列值；None = 不限制模型。
    pub models: Option<String>,
}

/// Agent 一行（`agents`）。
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

/// 存储里的一行组织。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct OrganizationRow {
    pub id: String,
    pub tenant_id: String,
    pub kind: String,
    pub enabled: bool,
    /// organizations.models 原始列值；None = 不限制模型。
    pub models: Option<String>,
}

/// 一次逻辑读的结果：key 可缺（表示库里没有这把 key），其余是归属关联行。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct IdentityRows {
    pub key: Option<VirtualKeyRow>,
    pub organization: Option<OrganizationRow>,
    pub user: Option<UserRow>,
    pub team: Option<TeamRow>,
    pub project: Option<ProjectRow>,
    pub agent: Option<AgentRow>,
    pub org_membership: Option<MembershipRow>,
    pub team_membership: Option<MembershipRow>,
}

/// 存储读取接口。实现只有读取语义；不建表、不迁移、不写入。
pub(crate) trait KeyStore: Send + Sync {
    /// 按 key 哈希一次取回密钥行与归属关联行。
    fn load<'a>(&'a self, key_hash: &'a str) -> StoreFuture<'a, IdentityRows>;
}
