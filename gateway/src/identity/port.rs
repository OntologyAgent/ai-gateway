//! 主题1 存储端口：语义层与存储适配层之间**唯一**的接口。
//!
//! 端口是**一次逻辑读**：给定查询摘要，存储一次交回三段中立身份事实——密钥段、主体段、
//! 候选组织段；每段各自可缺。事实字段只按身份概念命名，不带表名、列名或物理布局。
//! 语义层不关心下面是什么存储，只关心值是什么。

use std::future::Future;
use std::pin::Pin;

/// 存储不可用。**不带细节**：底层错误文本可能含库路径或连接串。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StoreUnavailable;

pub(crate) type StoreFuture<'a, T> =
    Pin<Box<dyn Future<Output = Result<T, StoreUnavailable>> + Send + 'a>>;

/// 密钥段事实：一把密钥自身的事实。整段缺 = 存储里没有这把密钥。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct KeyFacts {
    pub id: String,
    pub tenant: String,
    /// 服务端算出的查询摘要；只用于命中后的常量时间复核，不流出。
    pub query_digest: String,
    pub active: bool,
    /// 可缺：缺或空 = 无值，含义由语义层定。
    pub banned: Option<bool>,
    /// 到期原文；怎么解释由语义层定。
    pub expiry_raw: Option<String>,
    /// 可用模型原文；缺或空 = 不限制，含义由语义层定。
    pub model_allowlist_raw: Option<String>,
    /// 三个可选默认归属引用；缺 = 无默认归属。
    pub default_project_ref: Option<String>,
    pub default_application_ref: Option<String>,
    pub default_tool_ref: Option<String>,
    /// 五类声明的归属引用；各自可缺。
    pub user_ref: Option<String>,
    pub organization_ref: Option<String>,
    pub team_ref: Option<String>,
    pub project_ref: Option<String>,
    pub agent_ref: Option<String>,
    /// 是否服务账号；缺 = 由语义层按缺省处理。
    pub service_account: Option<bool>,
}

/// 用户事实。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct UserFact {
    pub id: String,
    pub tenant: String,
    pub active: bool,
    /// 账号状态原文；含义由语义层判定。
    pub account_state_raw: String,
}

/// 团队事实。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct TeamFact {
    pub id: String,
    pub tenant: String,
    pub organization_ref: Option<String>,
    pub active: bool,
    /// 团队模型限制原文；缺 = 不限制。
    pub model_limit_raw: Option<String>,
}

/// 项目事实。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct ProjectFact {
    pub id: String,
    pub tenant: String,
    pub team_ref: Option<String>,
    pub active: bool,
    /// 项目模型限制原文；缺 = 不限制。
    pub model_limit_raw: Option<String>,
}

/// Agent 事实。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct AgentFact {
    pub id: String,
    pub tenant: String,
    pub active: bool,
    /// 停止开关；缺 = 由语义层按缺省处理。
    pub stop_switch: Option<bool>,
}

/// 候选组织事实。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct OrganizationFact {
    pub id: String,
    pub tenant: String,
    /// 组织类型原文；含义由语义层判定。
    pub org_type_raw: String,
    pub active: bool,
    /// 组织模型限制原文；缺 = 不限制。
    pub model_limit_raw: Option<String>,
}

/// 组织成员关系记录：候选组织引用 + 是否启用。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct OrgMembershipFact {
    pub organization_ref: String,
    pub active: bool,
}

/// 团队成员关系记录：团队引用 + 是否启用。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct TeamMembershipFact {
    pub team_ref: String,
    pub active: bool,
}

/// 主体段事实：没有任何主体侧记录时整段可缺；存在时内部关联事实仍各自可缺。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct SubjectFacts {
    pub user: Option<UserFact>,
    pub team: Option<TeamFact>,
    pub project: Option<ProjectFact>,
    pub agent: Option<AgentFact>,
    /// 按「已声明用户 × 候选组织」取回的组织成员关系记录。
    pub org_membership_records: Vec<OrgMembershipFact>,
    /// 按「已声明团队 × 已声明用户」取回的团队成员关系记录。
    pub team_membership_records: Vec<TeamMembershipFact>,
}

/// 一次逻辑读的结果：三段中立身份事实，各自可缺。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct IdentityFacts {
    /// 缺 = 存储里没有这把密钥（未知密钥）。
    pub key: Option<KeyFacts>,
    /// 缺 = 没有任何主体侧记录。
    pub subject: Option<SubjectFacts>,
    /// 候选组织事实 0–2 条；缺或空 = 未取回候选组织。
    pub candidate_organizations: Vec<OrganizationFact>,
}

/// 存储读取接口。实现只有读取语义；不建表、不迁移、不写入。
pub(crate) trait KeyStore: Send + Sync {
    /// 按查询摘要一次取回三段中立身份事实。
    fn load<'a>(&'a self, query_digest: &'a str) -> StoreFuture<'a, IdentityFacts>;
}
