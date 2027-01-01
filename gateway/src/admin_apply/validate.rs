//! admin_apply · 输入校验与结构探测：各操作字段校验、展示列与密钥列探测、缺列时的明确拒绝。

use super::*;

pub(super) fn valid_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 64
        && id
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_')
}

/// `credential_ref` 只校验形状（环境变量名），不校验变量是否存在——二进制看不到数据面的环境变量。
pub(super) fn valid_credential_ref(raw: &str) -> bool {
    let mut chars = raw.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    first.is_ascii_uppercase()
        && raw.len() <= 64
        && chars.all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_')
}

pub(super) fn validate_provider(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    let Op::ProviderUpsert {
        id,
        name,
        credential_ref,
        logo,
        logo_color,
        provider_type,
        website,
        api_key_url,
        ..
    } = op
    else {
        return errors;
    };
    if !valid_id(id) {
        errors.push(format!("接入方编号非法（只允许小写字母、数字、- _）：{id}"));
    }
    if name.trim().is_empty() {
        errors.push("接入方名称不能为空".into());
    }
    if !valid_credential_ref(credential_ref) {
        errors.push(format!(
            "credential_ref 必须是环境变量名（大写字母开头，只含大写字母、数字、下划线）：{credential_ref}"
        ));
    }
    if let Some(logo) = logo {
        if !valid_logo(logo) {
            errors.push(format!(
                "logo 是图标名，只能用小写字母、数字、- 和 _（不是图片地址）：{logo}"
            ));
        }
    }
    if let Some(color) = logo_color {
        if !valid_logo_color(color) {
            errors.push(format!("logo_color 必须是 #RRGGBB 形式的颜色：{color}"));
        }
    }
    if let Some(kind) = provider_type {
        // 模板键：小写字母、数字、- 与 _，认不出模板时用 custom。
        if !valid_id(kind) {
            errors.push(format!(
                "type 是接入方模板键（只允许小写字母、数字、- _）：{kind}"
            ));
        }
    }
    if let Some(url) = website {
        if !valid_https_url(url) {
            errors.push(format!("website 必须是 https 地址：{url}"));
        }
    }
    if let Some(url) = api_key_url {
        if !valid_https_url(url) {
            errors.push(format!("api_key_url 必须是 https 地址：{url}"));
        }
    }
    errors
}

/// 官网与取 key 链接只认 https：http 与相对地址一律拒绝（与 base_url 的口径一致）。
pub(super) fn valid_https_url(raw: &str) -> bool {
    let trimmed = raw.trim();
    trimmed.starts_with("https://")
        && trimmed.len() > "https://".len()
        && !trimmed.contains(char::is_whitespace)
}

/// 写入密钥（M2.1）：只校验形状，不在这里读总钥匙——读钥匙失败留给 apply 阶段报。
/// 报错信息里永远不回显密钥本身。
pub(super) fn validate_provider_secret(op: &Op) -> Vec<String> {
    let Op::ProviderSetSecret { id, secret } = op else {
        return Vec::new();
    };
    let mut errors = Vec::new();
    if !valid_id(id) {
        errors.push(format!("接入方编号非法：{id}"));
    }
    let trimmed = secret.trim();
    if trimmed.len() < 8 {
        errors.push("密钥至少 8 个字符".into());
    }
    if trimmed.len() > 512 {
        errors.push("密钥太长（最多 512 个字符）".into());
    }
    if secret.chars().any(|c| c.is_whitespace() || c.is_control()) {
        errors.push("密钥里不能有空白或控制字符（多半是复制时带了换行）".into());
    }
    errors
}

pub(super) fn validate_endpoint(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    let Op::EndpointUpsert {
        id,
        provider_id,
        model_name,
        native_format,
        upstream_model,
        base_url,
        model_kind,
        priority,
        context_window,
        max_output_tokens,
        input_modalities,
        effort_levels,
        effort_default,
        mcp_bridge_enabled,
        ..
    } = op
    else {
        return errors;
    };
    if !valid_id(id) {
        errors.push(format!("id 非法（只允许小写字母、数字、- _）：{id}"));
    }
    if provider_id.trim().is_empty() {
        errors.push("provider_id 不能为空".into());
    }
    if model_name.trim().is_empty() {
        errors.push("model_name 不能为空".into());
    }
    if upstream_model.trim().is_empty() {
        errors.push("upstream_model 不能为空".into());
    }
    if !ALLOWED_FORMATS.contains(&native_format.as_str())
        || NativeFormat::parse(native_format).is_none()
    {
        errors.push(format!("native_format 非法：{native_format}"));
    }
    if model_kind != "chat" {
        errors.push(format!("model_kind 目前只支持 chat：{model_kind}"));
    }
    if *mcp_bridge_enabled == Some(true) && native_format != "openai_chat" {
        errors.push("只有 openai_chat 接入点可以开启 MCP 桥接（mcp_bridge_enabled）".into());
    }
    if !(0..=10_000).contains(priority) {
        errors.push(format!("priority 超出范围 0..=10000：{priority}"));
    }
    if let Some(ctx) = context_window {
        if *ctx <= 0 {
            errors.push(format!("context_window 必须为正整数：{ctx}"));
        }
    }
    if let Some(max) = max_output_tokens {
        if *max <= 0 {
            errors.push(format!("max_output_tokens 必须为正整数：{max}"));
        }
    }
    if let Err(e) = crate::registry::validate_base_url(id, base_url) {
        errors.push(e.to_string());
    }
    if let Some(list) = input_modalities {
        errors.extend(validate_list("input_modalities", list, valid_modality));
        if !list.iter().any(|item| item == "text") {
            errors.push("input_modalities 必须包含 text（对话模型至少收文本）".into());
        }
    }
    if let Some(list) = effort_levels {
        errors.extend(validate_list("effort_levels", list, valid_effort_level));
    }
    if let Some(default) = effort_default {
        if !valid_effort_level(default) {
            errors.push(format!(
                "effort_default 非法（小写字母开头的档位名）：{default}"
            ));
        }
        match effort_levels {
            None => errors.push(
                "设了 effort_default 就要同时给 effort_levels（默认档必须是档位之一）".into(),
            ),
            // 登记过、但没有档位：没得选，就不该有默认档
            Some(levels) if levels.is_empty() => {
                errors.push("effort_levels 是空的（没有档位），就不能再设 effort_default".into());
            }
            Some(levels) if !levels.contains(default) => {
                errors.push(format!(
                    "effort_default 必须是 effort_levels 里的一个：{default}"
                ));
            }
            _ => {}
        }
    }
    errors
}
/// 租户编号只卡「非空、不太长、不含空白与控制字符」：它是既有数据的键，
/// 已有的租户编号长什么样不由这里决定，卡严了会把老租户挡在外面。
pub(super) fn valid_tenant_id(raw: &str) -> bool {
    !raw.is_empty() && raw.len() <= 64 && !raw.chars().any(|c| c.is_whitespace() || c.is_control())
}

pub(super) fn validate_org(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    let Op::OrgUpsert {
        id,
        tenant_id,
        kind,
        name,
        cost_center,
        contact_name,
        contact_email,
        models,
        ..
    } = op
    else {
        return errors;
    };
    if !valid_id(id) {
        errors.push(format!("组织 id 非法（只允许小写字母、数字、- _）：{id}"));
    }
    if !valid_tenant_id(tenant_id) {
        errors.push(format!(
            "tenant_id 非法（非空、不超过 64 字节、不含空白字符）：{tenant_id}"
        ));
    }
    if !ORG_KINDS.contains(&kind.as_str()) {
        errors.push(format!(
            "组织类型非法：{kind}（只能是 internal / external）"
        ));
    }
    if let Some(error) = display_name_error(name.as_deref(), "组织展示名") {
        errors.push(error);
    }
    if let Some(error) = cost_center_error(cost_center.as_deref()) {
        errors.push(error);
    }
    if let Some(value) = contact_name {
        let trimmed = value.trim();
        if trimmed.is_empty() {
            errors.push("联系人姓名不能是空白（不想要联系人就不带这一项）".into());
        } else if trimmed.chars().count() > MAX_NAME_CHARS {
            errors.push(format!(
                "联系人姓名最长 {MAX_NAME_CHARS} 字：{}",
                trimmed.chars().count()
            ));
        } else if value.chars().any(char::is_control) {
            errors.push("联系人姓名里不能有控制字符".into());
        }
    }
    if let Some(value) = contact_email {
        if let Some(error) = contact_email_error(value) {
            errors.push(error);
        }
    }
    if let Some(list) = models {
        errors.extend(validate_list("models", list, valid_model_name));
    }
    errors
}

/// 联系人邮箱：单行、无空白与控制字符、恰好一个 @ 且两侧都非空、长度不超过 254。
pub(super) fn contact_email_error(value: &str) -> Option<String> {
    let trimmed = value.trim();
    if trimmed.is_empty() {
        return Some("联系人邮箱不能是空白（不想要联系人不带这一项）".into());
    }
    if trimmed.chars().count() > 254 {
        return Some(format!(
            "联系人邮箱最长 254 字：{}",
            trimmed.chars().count()
        ));
    }
    if trimmed.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Some("联系人邮箱里不能有空白或控制字符".into());
    }
    let parts: Vec<&str> = trimmed.split('@').collect();
    if parts.len() != 2 || parts[0].is_empty() || parts[1].is_empty() || !parts[1].contains('.') {
        return Some(format!("联系人邮箱格式不合法：{trimmed}"));
    }
    None
}

/// 成本中心编码的可选文本规则：非空、最长 64 字、无控制字符。
pub(super) fn cost_center_error(raw: Option<&str>) -> Option<String> {
    let value = raw?;
    let trimmed = value.trim();
    if trimmed.is_empty() {
        Some("成本中心不能是空白（不想要成本中心就不带这一项）".into())
    } else if trimmed.chars().count() > MAX_NAME_CHARS {
        Some(format!(
            "成本中心最长 {MAX_NAME_CHARS} 字：{}",
            trimmed.chars().count()
        ))
    } else if value.chars().any(char::is_control) {
        Some("成本中心里不能有控制字符".into())
    } else {
        None
    }
}

/// 展示名的形状：organizations.name 与 subjects.name 共用一份规则，只差叫什么。
pub(super) fn display_name_error(name: Option<&str>, what: &str) -> Option<String> {
    let name = name?;
    let trimmed = name.trim();
    if trimmed.is_empty() {
        Some(format!("{what}不能是空白（不想要展示名就不带这一项）"))
    } else if trimmed.chars().count() > MAX_NAME_CHARS {
        Some(format!(
            "{what}最长 {MAX_NAME_CHARS} 字：{}",
            trimmed.chars().count()
        ))
    } else if name.chars().any(|c| c.is_control()) {
        Some(format!("{what}里不能有控制字符"))
    } else {
        None
    }
}

/// 内部用户（keys v7）：编号/租户/种类/状态与登录名、展示名的形状。
pub(super) fn validate_user(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    let Op::UserUpsert {
        id,
        tenant_id,
        kind,
        login_name,
        display_name,
        enabled,
        status,
    } = op
    else {
        return errors;
    };
    if !valid_id(id) {
        errors.push(format!("用户 id 非法（只允许小写字母、数字、- _）：{id}"));
    }
    if !valid_tenant_id(tenant_id) {
        errors.push(format!(
            "tenant_id 非法（非空、不超过 64 字节、不含空白字符）：{tenant_id}"
        ));
    }
    if !USER_KINDS.contains(&kind.as_str()) {
        errors.push(format!(
            "用户类型非法：{kind}（只能是 internal / external）"
        ));
    }
    if !USER_STATUSES.contains(&status.as_str()) {
        errors.push(format!(
            "用户状态非法：{status}（只能是 invited / active / disabled）"
        ));
    }
    // 启停口径唯一：只有 active 才能启用，invited / disabled 一律不启用（#137）。
    if USER_STATUSES.contains(&status.as_str()) && *enabled != (*status == "active") {
        errors.push(format!(
            "用户启用与状态矛盾：只有状态为 active（启用中）时才能启用，{status} 状态不能启用（当前 enabled={enabled}）。请把启用与状态改成一致"
        ));
    }
    if let Some(name) = login_name {
        let trimmed = name.trim();
        if trimmed.is_empty() {
            errors.push("登录名不能是空白（不想要登录名就不带这一项）".into());
        } else if trimmed.chars().count() > 128 {
            errors.push("登录名最长 128 字".into());
        } else if name.chars().any(|c| c.is_whitespace() || c.is_control()) {
            errors.push("登录名里不能有空白或控制字符".into());
        }
    }
    if let Some(error) = display_name_error(display_name.as_deref(), "用户展示名") {
        errors.push(error);
    }
    errors
}

/// 手工用户合并：两边编号合法且不能相同。
pub(super) fn validate_user_merge(op: &Op) -> Vec<String> {
    let Op::UserMerge {
        source_user_id,
        target_user_id,
    } = op
    else {
        return Vec::new();
    };
    let mut errors = Vec::new();
    if !valid_id(source_user_id) {
        errors.push(format!(
            "待合并用户 id 非法（只允许小写字母、数字、- _）：{source_user_id}"
        ));
    }
    if !valid_id(target_user_id) {
        errors.push(format!(
            "目标用户 id 非法（只允许小写字母、数字、- _）：{target_user_id}"
        ));
    }
    if source_user_id == target_user_id {
        errors.push("不能把用户合并到自己".into());
    }
    errors
}

/// 组织成员关系（keys v7）：两边编号与角色枚举。
pub(super) fn validate_org_member(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    match op {
        Op::OrgMemberUpsert {
            user_id,
            organization_id,
            user_role,
            ..
        } => {
            if !valid_id(user_id) {
                errors.push(format!(
                    "用户 id 非法（只允许小写字母、数字、- _）：{user_id}"
                ));
            }
            if !valid_id(organization_id) {
                errors.push(format!(
                    "组织 id 非法（只允许小写字母、数字、- _）：{organization_id}"
                ));
            }
            if !ORG_MEMBER_ROLES.contains(&user_role.as_str()) {
                errors.push(format!(
                    "组织内角色非法：{user_role}（只能是 org_admin / org_member）"
                ));
            }
        }
        Op::OrgMemberRemove {
            user_id,
            organization_id,
        } => {
            if !valid_id(user_id) {
                errors.push(format!(
                    "用户 id 非法（只允许小写字母、数字、- _）：{user_id}"
                ));
            }
            if !valid_id(organization_id) {
                errors.push(format!(
                    "组织 id 非法（只允许小写字母、数字、- _）：{organization_id}"
                ));
            }
        }
        _ => {}
    }
    errors
}

/// 团队（keys v7）：编号/租户/可选组织/展示字段的形状。
pub(super) fn validate_team(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    let Op::TeamUpsert {
        id,
        tenant_id,
        organization_id,
        name,
        team_alias,
        description,
        models,
        ..
    } = op
    else {
        return errors;
    };
    if !valid_id(id) {
        errors.push(format!("团队 id 非法（只允许小写字母、数字、- _）：{id}"));
    }
    if !valid_tenant_id(tenant_id) {
        errors.push(format!(
            "tenant_id 非法（非空、不超过 64 字节、不含空白字符）：{tenant_id}"
        ));
    }
    if let Some(org_id) = organization_id {
        if !valid_id(org_id) {
            errors.push(format!(
                "所属组织 id 非法（只允许小写字母、数字、- _）：{org_id}"
            ));
        }
    }
    if let Some(error) = display_name_error(name.as_deref(), "团队展示名") {
        errors.push(error);
    }
    if let Some(error) = display_name_error(team_alias.as_deref(), "团队别名") {
        errors.push(error);
    }
    if let Some(value) = description {
        if value.chars().count() > 512 {
            errors.push("团队简介最长 512 字".into());
        }
        if value.chars().any(char::is_control) {
            errors.push("团队简介里不能有控制字符".into());
        }
    }
    if let Some(list) = models {
        errors.extend(validate_list("models", list, valid_model_name));
    }
    errors
}

/// Agent（keys v7）：编号/租户/展示名。
pub(super) fn validate_agent(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    let Op::AgentUpsert {
        id,
        tenant_id,
        name,
        ..
    } = op
    else {
        return errors;
    };
    if !valid_id(id) {
        errors.push(format!("Agent id 非法（只允许小写字母、数字、- _）：{id}"));
    }
    if !valid_tenant_id(tenant_id) {
        errors.push(format!(
            "tenant_id 非法（非空、不超过 64 字节、不含空白字符）：{tenant_id}"
        ));
    }
    if let Some(error) = display_name_error(name.as_deref(), "Agent 名称") {
        errors.push(error);
    }
    errors
}

/// 团队成员关系（keys v7）：两边编号与角色枚举。
pub(super) fn validate_team_member(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    match op {
        Op::TeamMemberUpsert {
            team_id,
            user_id,
            role,
            ..
        } => {
            if !valid_id(team_id) {
                errors.push(format!(
                    "团队 id 非法（只允许小写字母、数字、- _）：{team_id}"
                ));
            }
            if !valid_id(user_id) {
                errors.push(format!(
                    "用户 id 非法（只允许小写字母、数字、- _）：{user_id}"
                ));
            }
            if !TEAM_MEMBER_ROLES.contains(&role.as_str()) {
                errors.push(format!("团队角色非法：{role}（只能是 admin / user）"));
            }
        }
        Op::TeamMemberRemove { team_id, user_id } => {
            if !valid_id(team_id) {
                errors.push(format!(
                    "团队 id 非法（只允许小写字母、数字、- _）：{team_id}"
                ));
            }
            if !valid_id(user_id) {
                errors.push(format!(
                    "用户 id 非法（只允许小写字母、数字、- _）：{user_id}"
                ));
            }
        }
        _ => {}
    }
    errors
}

/// 项目（keys v7）：新建/修改必填团队；展示字段形状。
pub(super) fn validate_project(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    let Op::ProjectUpsert {
        id,
        tenant_id,
        team_id,
        project_alias,
        name,
        description,
        models,
        ..
    } = op
    else {
        return errors;
    };
    if !valid_id(id) {
        errors.push(format!("项目 id 非法（只允许小写字母、数字、- _）：{id}"));
    }
    if !valid_tenant_id(tenant_id) {
        errors.push(format!(
            "tenant_id 非法（非空、不超过 64 字节、不含空白字符）：{tenant_id}"
        ));
    }
    if !valid_id(team_id) {
        errors.push(format!(
            "所属团队 id 必填且合法（只允许小写字母、数字、- _）：{team_id}"
        ));
    }
    if let Some(error) = display_name_error(name.as_deref(), "项目展示名") {
        errors.push(error);
    }
    if let Some(error) = display_name_error(project_alias.as_deref(), "项目别名") {
        errors.push(error);
    }
    if let Some(value) = description {
        if value.chars().count() > 512 {
            errors.push("项目简介最长 512 字".into());
        }
        if value.chars().any(char::is_control) {
            errors.push("项目简介里不能有控制字符".into());
        }
    }
    if let Some(list) = models {
        errors.extend(validate_list("models", list, valid_model_name));
    }
    errors
}

/// 归属字典条目（M1.4）：kind 枚举、id 与请求路径归属值同形、租户与名称规则。
pub(super) fn validate_dictionary(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    match op {
        Op::DictionaryUpsert {
            kind,
            id,
            tenant_id,
            name,
            ..
        } => {
            if !DICTIONARY_KINDS.contains(&kind.as_str()) {
                errors.push(format!("字典类型非法：{kind}（只能是 application / tool）"));
            }
            if crate::usage::valid_value(id).is_none() {
                errors.push(format!(
                    "归属字典 id 非法（1 到 64 字节，只含字母、数字和 - _ . / :）：{id}"
                ));
            }
            if !valid_tenant_id(tenant_id) {
                errors.push(format!(
                    "tenant_id 非法（非空、不超过 64 字节、不含空白字符）：{tenant_id}"
                ));
            }
            if let Some(error) = display_name_error(name.as_deref(), "字典条目名称") {
                errors.push(error);
            }
        }
        Op::DictionaryDisable { kind, id } => {
            if !DICTIONARY_KINDS.contains(&kind.as_str()) {
                errors.push(format!("字典类型非法：{kind}（只能是 application / tool）"));
            }
            if crate::usage::valid_value(id).is_none() {
                errors.push(format!(
                    "归属字典 id 非法（1 到 64 字节，只含字母、数字和 - _ . / :）：{id}"
                ));
            }
        }
        _ => {}
    }
    errors
}

/// 签发与吊销不查库就判得了的形状规则，与 `validate_org` / `validate_user` 并列。
/// 要查库的三条（主体存在且启用、所属组织存在且启用、编号没被占用）在 `check_key_issue`。
pub(super) fn validate_key(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    match op {
        Op::KeyCreate {
            id,
            user_id,
            team_id,
            organization_id,
            agent_id,
            service_account,
            project_id,
            application_id,
            tool_id,
            expires_at,
            note,
            allowed_models,
            key_alias,
        } => {
            let has_new_owner =
                user_id.is_some() || team_id.is_some() || agent_id.is_some() || *service_account;
            if !has_new_owner {
                errors.push(
                    "密钥必须至少给 user_id / team_id / agent_id 之一（组织不是所有者）".into(),
                );
            }
            for (field, value) in [
                ("user_id", user_id),
                ("team_id", team_id),
                ("organization_id", organization_id),
                ("agent_id", agent_id),
            ] {
                if let Some(raw) = value {
                    if !valid_id(raw) {
                        errors.push(format!("{field} 非法（只允许小写字母、数字、- _）：{raw}"));
                    }
                }
            }
            if *service_account && (team_id.is_none() || user_id.is_some()) {
                errors.push("服务账号密钥必须指定 team_id，且 user_id 必须为空".into());
            }
            if *service_account && agent_id.is_some() {
                errors.push("服务账号密钥不能同时指定 agent_id".into());
            }
            if let Some(id) = id {
                if !valid_id(id) {
                    errors.push(format!("密钥 id 非法（只允许小写字母、数字、- _）：{id}"));
                }
            }
            // 项目编号沿用用量归属的规则，和请求路径读的是同一份判断（1 到 64 字节，只含字母、数字和 - _ . / :）
            for (field, value) in [
                ("project_id", project_id),
                ("application_id", application_id),
                ("tool_id", tool_id),
            ] {
                if let Some(raw) = value {
                    if crate::usage::valid_value(raw).is_none() {
                        errors.push(format!(
                            "{field} 非法（1 到 64 字节，只含字母、数字和 - _ . / :）：{raw}"
                        ));
                    }
                }
            }
            if let Some(error) = note_error(note.as_deref()) {
                errors.push(error);
            }
            if let Some(error) = alias_error(key_alias.as_deref()) {
                errors.push(error);
            }
            if let Some(error) = expires_at_error(expires_at.as_deref()) {
                errors.push(error);
            }
            if let Some(list) = allowed_models {
                errors.extend(validate_list(
                    "allowed_models",
                    list,
                    valid_allowed_model_name,
                ));
            }
        }
        Op::KeySetAllowedModels { id, allowed_models } => {
            if !valid_id(id) {
                errors.push(format!("密钥 id 非法（只允许小写字母、数字、- _）：{id}"));
            }
            errors.extend(validate_list(
                "allowed_models",
                allowed_models,
                valid_allowed_model_name,
            ));
        }
        Op::KeySetExpiry { id, expires_at } => {
            if !valid_id(id) {
                errors.push(format!("密钥 id 非法（只允许小写字母、数字、- _）：{id}"));
            }
            if let Some(error) = expires_at_error(expires_at.as_deref()) {
                errors.push(error);
            }
        }
        Op::KeySetNote { id, note } => {
            if !valid_id(id) {
                errors.push(format!("密钥 id 非法（只允许小写字母、数字、- _）：{id}"));
            }
            if let Some(error) = note_error(note.as_deref()) {
                errors.push(error);
            }
        }
        Op::KeySetAlias { id, key_alias } => {
            if !valid_id(id) {
                errors.push(format!("密钥 id 非法（只允许小写字母、数字、- _）：{id}"));
            }
            if let Some(error) = alias_error(key_alias.as_deref()) {
                errors.push(error);
            }
        }
        Op::KeyBlock { id } | Op::KeyUnblock { id } | Op::KeyDelete { id } => {
            if !valid_id(id) {
                errors.push(format!("密钥 id 非法（只允许小写字母、数字、- _）：{id}"));
            }
        }
        _ => {}
    }
    errors
}

/// 密钥别名的形状：最长 128 字、不含控制字符。
pub(super) fn alias_error(alias: Option<&str>) -> Option<String> {
    let alias = alias?;
    if alias.chars().count() > 128 {
        Some("密钥别名最长 128 字".into())
    } else if alias.chars().any(char::is_control) {
        Some("密钥别名里不能有控制字符".into())
    } else {
        None
    }
}

/// 备注的形状：最长 256 字、不含控制字符。
pub(super) fn note_error(note: Option<&str>) -> Option<String> {
    let note = note?;
    let count = note.chars().count();
    if count > MAX_NOTE_CHARS {
        Some(format!("备注最长 {MAX_NOTE_CHARS} 字：{count}"))
    } else if note.chars().any(char::is_control) {
        Some("备注里不能有控制字符".into())
    } else {
        None
    }
}

/// 到期时间的形状：只认带时区的 RFC 3339 秒级写法（与读取端同一个解析函数），且必须晚于现在。
pub(super) fn expires_at_error(expires_at: Option<&str>) -> Option<String> {
    let expires_at = expires_at?;
    match crate::time::unix_from_rfc3339(expires_at) {
        None => Some(format!(
            "到期时间不合法：{expires_at}（只接受带时区的 RFC 3339 写法，如 2026-12-31T23:59:59+08:00）"
        )),
        Some(secs) if secs <= crate::time::unix_now() => Some(format!(
            "到期时间已经过去：{expires_at}（必须晚于现在）"
        )),
        Some(_) => None,
    }
}

pub(super) fn validate_setting(op: &Op, has_settings: bool) -> Vec<String> {
    let Op::SettingUpsert { key, value } = op else {
        return Vec::new();
    };
    let mut errors = Vec::new();
    match key.as_str() {
        crate::usage_time::DAY_OFFSET_KEY => {
            if crate::usage_time::parse_offset_minutes(value).is_none() {
                errors.push(format!(
                    "{key} 只能是 UTC 或 ±HH:MM（例如 +08:00，范围 -12:00～+14:00）：{value}"
                ));
            }
        }
        "routing.policy" => errors.extend(validate_routing_policy(value)),
        "upstream.timing" => errors.extend(validate_upstream_timing(value)),
        "circuit.policy" => errors.extend(validate_circuit_policy(value)),
        crate::mcp_bridge::policy::MCP_POLICY_KEY => {
            if let Err(messages) = crate::mcp_bridge::policy::McpPolicy::parse_json(value) {
                errors.extend(messages);
            }
        }
        other => errors.push(format!(
            "设置项不支持：{other}（支持 {} / routing.policy / upstream.timing / circuit.policy / mcp.policy）",
            crate::usage_time::DAY_OFFSET_KEY
        )),
    }
    if !has_settings {
        errors.push("登记库缺少 settings 表，先运行 admin migrate --registry <path> 补齐".into());
    }
    errors
}

fn parse_json_object(field: &str, value: &str) -> Result<serde_json::Value, String> {
    let parsed: serde_json::Value =
        serde_json::from_str(value).map_err(|_| format!("{field} 必须是合法 JSON 对象"))?;
    if !parsed.is_object() {
        return Err(format!("{field} 必须是 JSON 对象"));
    }
    Ok(parsed)
}

fn json_bool_field(field: &str, value: &serde_json::Value) -> Option<String> {
    match value.get(field) {
        None => None,
        Some(serde_json::Value::Bool(_)) => None,
        Some(_) => Some(format!("{field} 必须是 true / false")),
    }
}

pub(super) fn validate_routing_policy(value: &str) -> Vec<String> {
    let mut errors = Vec::new();
    let doc = match parse_json_object("routing.policy", value) {
        Ok(doc) => doc,
        Err(error) => return vec![error],
    };
    for field in ["failover_enabled", "allow_cross_provider"] {
        if let Some(error) = json_bool_field(field, &doc) {
            errors.push(error);
        }
    }
    if let Some(order) = doc.get("candidate_order") {
        match order.as_array() {
            None => errors.push("candidate_order 必须是接入点 id 数组".into()),
            Some(items) => {
                let list: Vec<String> = items
                    .iter()
                    .filter_map(|item| item.as_str().map(str::to_string))
                    .collect();
                if list.len() != items.len() {
                    errors.push("candidate_order 的每一项都必须是字符串".into());
                }
                errors.extend(validate_list("candidate_order", &list, valid_id));
            }
        }
    }
    errors
}

pub(super) fn validate_upstream_timing(value: &str) -> Vec<String> {
    let mut errors = Vec::new();
    let doc = match parse_json_object("upstream.timing", value) {
        Ok(doc) => doc,
        Err(error) => return vec![error],
    };
    for field in ["connect_timeout_ms", "headers_timeout_ms"] {
        if let Some(item) = doc.get(field) {
            match item.as_u64() {
                Some(ms) if ms > 0 && ms <= 600_000 => {}
                _ => errors.push(format!("{field} 必须是 1–600000 的整数（毫秒）")),
            }
        }
    }
    if let Some(item) = doc.get("max_retries") {
        match item.as_u64() {
            Some(v) if v <= 10 => {}
            _ => errors.push("max_retries 必须是 0–10 的整数".into()),
        }
    }
    errors
}

pub(super) fn validate_circuit_policy(value: &str) -> Vec<String> {
    let mut errors = Vec::new();
    let doc = match parse_json_object("circuit.policy", value) {
        Ok(doc) => doc,
        Err(error) => return vec![error],
    };
    for field in [
        "failure_threshold",
        "half_open_successes",
        "half_open_permits",
    ] {
        if let Some(item) = doc.get(field) {
            match item.as_u64() {
                Some(v) if (1..=1000).contains(&v) => {}
                _ => errors.push(format!("{field} 必须是 1–1000 的整数")),
            }
        }
    }
    if let Some(item) = doc.get("open_cooldown_ms") {
        match item.as_u64() {
            Some(v) if v <= 3_600_000 => {}
            _ => errors.push("open_cooldown_ms 必须是 0–3600000 的整数（毫秒）".into()),
        }
    }
    errors
}

/// #352：MCP 凭证来源与密钥形状校验。
pub(super) fn validate_mcp_credential(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    match op {
        Op::McpCredentialSet { origin, secret } => {
            if let Err(message) = crate::mcp_bridge::policy::normalize_origin_entry(origin) {
                errors.push(format!("MCP 凭证来源非法（{origin}）：{message}"));
            }
            if secret.is_empty() {
                errors.push("MCP 凭证密钥不能为空".into());
            } else if secret.len() > 4096 {
                errors.push("MCP 凭证密钥最长 4096 字节".into());
            } else if secret.chars().any(char::is_control) {
                errors.push("MCP 凭证密钥不能包含控制字符或换行".into());
            }
        }
        Op::McpCredentialRemove { origin } => {
            if let Err(message) = crate::mcp_bridge::policy::normalize_origin_entry(origin) {
                errors.push(format!("MCP 凭证来源非法（{origin}）：{message}"));
            }
        }
        _ => {}
    }
    errors
}

/// 模型组属性与对外发布范围（M3.2 / M3.3）的形状校验。
fn validate_model_group(op: &Op) -> Vec<String> {
    let Op::ModelGroupUpsert {
        id,
        display_name,
        description,
        default_context_window,
        default_max_output_tokens,
        sort_strategy,
        visibility_mode,
        visible_orgs,
        ..
    } = op
    else {
        return Vec::new();
    };
    let mut errors = Vec::new();
    if !valid_model_name(id) {
        errors.push(format!("模型组名非法：{id}"));
    }
    if let Some(error) = display_name_error(display_name.as_deref(), "模型组展示名") {
        errors.push(error);
    }
    if let Some(value) = description {
        if value.chars().count() > 512 {
            errors.push("模型组简介最长 512 字".into());
        }
        if value.chars().any(char::is_control) {
            errors.push("模型组简介里不能有控制字符".into());
        }
    }
    for (field, value) in [
        ("default_context_window", default_context_window),
        ("default_max_output_tokens", default_max_output_tokens),
    ] {
        if let Some(v) = value {
            if *v <= 0 {
                errors.push(format!("{field} 必须为正整数：{v}"));
            }
        }
    }
    if !MODEL_GROUP_SORT_STRATEGIES.contains(&sort_strategy.as_str()) {
        errors.push(format!(
            "sort_strategy 非法：{sort_strategy}（只能是 priority / alphabetical）"
        ));
    }
    if !MODEL_GROUP_VISIBILITY_MODES.contains(&visibility_mode.as_str()) {
        errors.push(format!(
            "visibility_mode 非法：{visibility_mode}（只能是 all / selected）"
        ));
    }
    if visibility_mode == "selected" && visible_orgs.is_empty() {
        errors.push("visibility_mode=selected 时 visible_orgs 至少要有一个组织".into());
    }
    errors.extend(validate_list("visible_orgs", visible_orgs, valid_id));
    errors
}

/// 配额策略的形状校验（M4.5 / M6）：-1 不限、0 禁止、正数上限。
pub(super) fn validate_quota(op: &Op) -> Vec<String> {
    let mut errors = Vec::new();
    match op {
        Op::QuotaUpsert {
            scope_kind,
            scope_id,
            period,
            max_amount_micros,
            max_tokens,
            max_requests,
            rpm,
            tpm,
            concurrency,
            limit_mode,
            overage_action,
            reason,
        } => {
            if !QUOTA_SCOPE_KINDS.contains(&scope_kind.as_str()) {
                errors.push(format!(
                    "scope_kind 非法：{scope_kind}（只能是 org / team / team_member / project / user / key / agent）"
                ));
            }
            if scope_id.trim().is_empty()
                || scope_id
                    .chars()
                    .any(|c| c.is_whitespace() || c.is_control())
                || scope_id.chars().count() > 64
            {
                errors.push(format!("scope_id 非法：{scope_id}"));
            }
            if scope_kind == "team_member" {
                let parts: Vec<&str> = scope_id.split(':').collect();
                if parts.len() != 2 || !valid_id(parts[0]) || !valid_id(parts[1]) {
                    errors.push(format!(
                        "team_member 的 scope_id 必须是 team_id:user_id：{scope_id}"
                    ));
                }
            }
            if !QUOTA_PERIODS.contains(&period.as_str()) {
                errors.push(format!(
                    "period 非法：{period}（只能是 day / month / total）"
                ));
            }
            if !QUOTA_LIMIT_MODES.contains(&limit_mode.as_str()) {
                errors.push(format!(
                    "limit_mode 非法：{limit_mode}（只能是 soft / hard）"
                ));
            }
            if !QUOTA_OVERAGE_ACTIONS.contains(&overage_action.as_str()) {
                errors.push(format!(
                    "overage_action 非法：{overage_action}（只能是 reject / alert / downgrade）"
                ));
            }
            for (field, value) in [
                ("max_amount_micros", max_amount_micros),
                ("max_tokens", max_tokens),
                ("max_requests", max_requests),
                ("rpm", rpm),
                ("tpm", tpm),
                ("concurrency", concurrency),
            ] {
                if let Some(v) = value {
                    if *v < -1 {
                        errors.push(format!("{field} 只能是 -1（不限）、0（禁止）或正整数：{v}"));
                    }
                }
            }
            if let Some(value) = reason {
                if value.chars().count() > MAX_NOTE_CHARS {
                    errors.push(format!("配额理由最长 {MAX_NOTE_CHARS} 字"));
                }
                if value.chars().any(char::is_control) {
                    errors.push("配额理由里不能有控制字符".into());
                }
            }
        }
        Op::QuotaRemove {
            scope_kind,
            scope_id,
        } => {
            if !QUOTA_SCOPE_KINDS.contains(&scope_kind.as_str()) {
                errors.push(format!(
                    "scope_kind 非法：{scope_kind}（只能是 org / team / team_member / project / user / key / agent）"
                ));
            }
            if scope_id.trim().is_empty() {
                errors.push("scope_id 不能为空".into());
            }
        }
        _ => {}
    }
    errors
}

pub(super) fn valid_model_name(raw: &str) -> bool {
    crate::usage::valid_value(raw).is_some()
}

/// 密钥可用模型名单的单项：`*` 表示不限制（与数据面既有通配一致），其余沿用模型组名形状。
/// 模型组名不允许首尾空白：`valid_model_name` 内部会先 trim，这里按原值判，带空白照原样报错。
pub(super) fn valid_allowed_model_name(raw: &str) -> bool {
    raw == "*" || (raw.trim() == raw && valid_model_name(raw))
}

pub(super) fn validate_op(op: &Op, display: DisplayColumns) -> Vec<String> {
    let mut errors = validate_provider(op);
    errors.extend(validate_provider_secret(op));
    errors.extend(validate_endpoint(op));
    errors.extend(validate_org(op));
    errors.extend(validate_user(op));
    errors.extend(validate_user_merge(op));
    errors.extend(validate_org_member(op));
    errors.extend(validate_team(op));
    errors.extend(validate_team_member(op));
    errors.extend(validate_project(op));
    errors.extend(validate_agent(op));
    errors.extend(validate_dictionary(op));
    errors.extend(validate_key(op));
    errors.extend(validate_setting(op, display.settings));
    errors.extend(validate_mcp_credential(op));
    if matches!(
        op,
        Op::McpCredentialSet { .. } | Op::McpCredentialRemove { .. }
    ) && !display.mcp_credentials
    {
        errors.push(
            "登记库缺少 mcp_credentials 表，先运行 admin migrate --registry <path> 补齐".into(),
        );
    }
    errors.extend(validate_model_group(op));
    errors.extend(validate_quota(op));
    if matches!(op, Op::ModelGroupUpsert { .. }) && !display.model_catalog {
        errors.push(
            "登记库缺少模型组表（model_groups / model_group_visibility），先运行 admin migrate --registry <path> 补齐".into(),
        );
    }
    if matches!(op, Op::QuotaUpsert { .. } | Op::QuotaRemove { .. }) && !display.quota_policies {
        errors.push(
            "登记库缺少配额表（quota_policies），先运行 admin migrate --registry <path> 补齐"
                .into(),
        );
    }
    if matches!(
        op,
        Op::DictionaryUpsert { .. } | Op::DictionaryDisable { .. }
    ) && !display.dictionary
    {
        errors.push(
            "身份库缺少归属字典表或列不全（需要 dictionary_entries：kind / id / tenant_id / name / enabled），先运行 admin migrate --keys <path> 补齐".into(),
        );
    }
    if matches!(op, Op::UserDelete { .. }) && !display.users {
        errors.push(
            "身份库缺少用户表或列不全（需要 users：id / tenant_id / kind / login_name / display_name / enabled / status），先运行 admin migrate --keys <path> 补齐".into(),
        );
    }
    if matches!(
        op,
        Op::UserUpsert { .. } | Op::UserDisable { .. } | Op::UserEnable { .. }
    ) {
        let missing = missing_identity_model(display);
        if !missing.is_empty() {
            errors.push(format!(
                "身份库缺少用户写操作所需的表或列（缺：{}），先运行 admin migrate --keys <path> 补齐",
                missing.join("、")
            ));
        }
    }
    if matches!(op, Op::UserMerge { .. }) {
        let mut missing = Vec::new();
        for (name, present) in [
            ("users", display.users),
            ("organization_memberships", display.org_memberships),
            ("team_memberships", display.team_memberships),
            ("virtual_keys(新归属列)", display.key.ownership_ready()),
        ] {
            if !present {
                missing.push(name);
            }
        }
        if !missing.is_empty() {
            errors.push(format!(
                "身份库缺少用户合并所需的表或列（缺：{}），先运行 admin migrate --keys <path> 补齐",
                missing.join("、")
            ));
        }
    }
    if matches!(op, Op::OrgMemberUpsert { .. } | Op::OrgMemberRemove { .. })
        && !display.org_memberships
    {
        errors.push(
            "身份库缺少组织成员表或列不全（需要 organization_memberships：user_id / organization_id / user_role / enabled），先运行 admin migrate --keys <path> 补齐".into(),
        );
    }
    if matches!(
        op,
        Op::TeamUpsert { .. }
            | Op::TeamDisable { .. }
            | Op::TeamEnable { .. }
            | Op::TeamDelete { .. }
    ) && !display.teams
    {
        errors.push(
            "身份库缺少团队表或列不全（需要 teams：id / tenant_id / organization_id / name / team_alias / description / enabled），先运行 admin migrate --keys <path> 补齐".into(),
        );
    }
    if let Op::TeamUpsert {
        models: Some(_), ..
    } = op
    {
        if !display.team_models {
            errors.push("身份库的 teams 表没有 models 列，存不了团队可用模型（teams.models）。先运行 admin migrate --keys <path> 补齐".into());
        }
    }
    if let Op::ProjectUpsert {
        models: Some(_), ..
    } = op
    {
        if !display.project_models {
            errors.push("身份库的 projects 表没有 models 列，存不了项目可用模型（projects.models）。先运行 admin migrate --keys <path> 补齐".into());
        }
    }
    if matches!(
        op,
        Op::TeamMemberUpsert { .. } | Op::TeamMemberRemove { .. }
    ) {
        if !display.users {
            errors.push(
                "身份库缺少用户表或列不全（需要 users：id / tenant_id / kind / login_name / display_name / enabled / status），先运行 admin migrate --keys <path> 补齐".into(),
            );
        }
        if !display.team_memberships {
            errors.push(
                "身份库缺少团队成员表或列不全（需要 team_memberships：team_id / user_id / role / enabled），先运行 admin migrate --keys <path> 补齐".into(),
            );
        }
    }
    if matches!(
        op,
        Op::ProjectUpsert { .. } | Op::ProjectDisable { .. } | Op::ProjectDelete { .. }
    ) && !display.projects
    {
        errors.push(
            "身份库缺少项目表或列不全（需要 projects：id / tenant_id / team_id / project_alias / name / description / enabled），先运行 admin migrate --keys <path> 补齐".into(),
        );
    }
    if matches!(
        op,
        Op::AgentUpsert { .. } | Op::AgentDisable { .. } | Op::AgentEnable { .. }
    ) && !display.agent_manage
    {
        errors.push(
            "身份库缺少 Agent 表或列不全（需要 agents：id / tenant_id / name / enabled / kill_switch），先运行 admin migrate --keys <path> 补齐".into(),
        );
    }
    if let Op::OrgUpsert {
        models: Some(_), ..
    } = op
    {
        if !display.org_models {
            errors.push("身份库的 organizations 表没有 models 列，存不了组织可用模型上限（organizations.models）。先运行 admin migrate --keys <path> 补齐".into());
        }
    }
    if let Op::OrgUpsert {
        cost_center: Some(_),
        ..
    } = op
    {
        if !display.org_cost_center {
            errors.push(
                "身份库的 organizations 表没有 cost_center 列，存不了成本中心（organizations.cost_center）。给 organizations 表补上这一列（或运行 admin migrate --keys <path>）再来；不填成本中心则照常".into(),
            );
        }
    }
    match op {
        Op::ProviderDisable { id }
        | Op::EndpointDisable { id }
        | Op::OrgDisable { id }
        | Op::UserDisable { id }
        | Op::UserEnable { id }
        | Op::TeamDisable { id }
        | Op::TeamEnable { id }
        | Op::ProjectDisable { id }
        | Op::AgentDisable { id }
        | Op::AgentEnable { id }
        | Op::KeyRevoke { id } => {
            if !valid_id(id) {
                errors.push(format!("id 非法：{id}"));
            }
        }
        _ => {}
    }
    if matches!(op, Op::KeyCreate { .. }) {
        let mut missing = Vec::new();
        for (name, present) in [
            ("users", display.users),
            ("teams", display.teams),
            ("team_memberships", display.team_memberships),
            ("projects", display.projects),
            ("agents", display.agents),
            ("organization_memberships", display.org_memberships),
        ] {
            if !present {
                missing.push(name);
            }
        }
        if !missing.is_empty() {
            errors.push(format!(
                "身份库缺少新身份模型表或列不全（{}），先运行 admin migrate --keys <path> 补齐",
                missing.join("、")
            ));
        }
    }
    errors.extend(missing_key_columns(op, display.key));
    // 想写展示字段而库里没有地方存：指名缺哪几列、怎么补。各组并列检查，缺哪组报哪组，其余字段照常可改。
    for (table, missing, what) in missing_display_columns(op, display) {
        let names = missing
            .iter()
            .map(|column| format!("{table}.{column}"))
            .collect::<Vec<_>>()
            .join("、");
        let (store, advice) = if table == "organizations" {
            (
                "身份库",
                "先运行 admin migrate --keys <path> 升级身份库补上这一列（或给 organizations 表补上这一列）再来",
            )
        } else {
            ("登记库", "按 registry-schema.sql 给这张表补上这几列再来")
        };
        errors.push(format!(
            "{store}的展示用列不全（这组要有：{names}），存不了{what}。{advice}；其它字段照常可改。"
        ));
    }
    if matches!(
        op,
        Op::EndpointUpsert {
            mcp_bridge_enabled: Some(_),
            ..
        }
    ) && !display.endpoint_bridge
    {
        errors.push(format!(
            "登记库的 endpoints 表没有 {ENDPOINT_BRIDGE_COLUMN} 列，存不了 MCP 桥接开关（endpoints.{ENDPOINT_BRIDGE_COLUMN}）。先运行 admin migrate --registry <path> 补齐"
        ));
    }
    errors
}

/// 签发想写、而密钥表没有地方存的列。到期时间填了就必须有地方存——签出一把「以为会过期」的密钥，
/// 等于一道安全控制静默失效；默认项目同理，调用方点名要的归属不能悄悄丢掉。
/// 前缀、创建时间、备注不在此列：缺哪列就不写哪列，签发照常。
pub(super) fn missing_key_columns(op: &Op, key: KeyColumns) -> Vec<String> {
    let mut errors = Vec::new();
    match op {
        Op::KeyCreate {
            id: _,
            user_id: _,
            team_id: _,
            organization_id: _,
            agent_id: _,
            service_account: _,
            project_id,
            application_id,
            tool_id,
            expires_at,
            note: _,
            allowed_models,
            key_alias,
        } => {
            if !key.ownership_ready() {
                errors.push(
                    "身份库的 virtual_keys 表缺少新归属列（需要 user_id / organization_id / team_id / project_id / agent_id / is_service_account 六列），存不了新的密钥归属。先运行 admin migrate --keys <path> 补齐再来".into(),
                );
            }
            if key_alias.is_some() && !key.key_alias {
                errors.push(
                    "身份库的 virtual_keys 表没有 key_alias 列，存不了密钥别名（virtual_keys.key_alias）。先运行 admin migrate --keys <path> 补齐".into(),
                );
            }
            if allowed_models.as_ref().is_some_and(|list| !list.is_empty()) && !key.allowed_models {
                errors.push(
                    "身份库的 virtual_keys 表没有 allowed_models 列，存不了密钥可用模型（virtual_keys.allowed_models）。给 virtual_keys 表补上这一列、重启网关后再来；不限制模型则照常签发".into(),
                );
            }
            if expires_at.is_some() && !key.expires_at {
                errors.push(
                    "身份库的 virtual_keys 表没有 expires_at 列，存不了到期时间（virtual_keys.expires_at）。给 virtual_keys 表补上这一列、重启网关后再来；不填到期时间则照常签发".into(),
                );
            }
            for (field, column, label, present) in [
                ("project_id", KEY_PROJECT_COLUMN, "默认项目", key.project),
                (
                    "application_id",
                    KEY_APPLICATION_COLUMN,
                    "默认应用",
                    key.application,
                ),
                ("tool_id", KEY_TOOL_COLUMN, "默认工具", key.tool),
            ] {
                let wanted = match field {
                    "project_id" => project_id.is_some(),
                    "application_id" => application_id.is_some(),
                    _ => tool_id.is_some(),
                };
                if wanted && !present {
                    errors.push(format!(
                        "身份库的 virtual_keys 表没有 {column} 列，存不了{label}（virtual_keys.{column}）。给 virtual_keys 表补上这一列再来；不填 {field} 则照常签发"
                    ));
                }
            }
        }
        Op::KeySetAllowedModels { allowed_models, .. } => {
            if !allowed_models.is_empty() && !key.allowed_models {
                errors.push(
                    "身份库的 virtual_keys 表没有 allowed_models 列，存不了密钥可用模型（virtual_keys.allowed_models）。给 virtual_keys 表补上这一列、重启网关后再来".into(),
                );
            }
        }
        Op::KeySetExpiry { .. } => {
            if !key.expires_at {
                errors.push(
                    "身份库的 virtual_keys 表没有 expires_at 列，存不了到期时间（virtual_keys.expires_at）。给 virtual_keys 表补上这一列、重启网关后再来".into(),
                );
            }
        }
        Op::KeySetNote { .. } => {
            if !key.note {
                errors.push(
                    "身份库的 virtual_keys 表没有 note 列，存不了备注（virtual_keys.note）。先运行 admin migrate --keys <path> 补齐".into(),
                );
            }
        }
        Op::KeySetAlias { .. } => {
            if !key.key_alias {
                errors.push(
                    "身份库的 virtual_keys 表没有 key_alias 列，存不了密钥别名（virtual_keys.key_alias）。先运行 admin migrate --keys <path> 补齐".into(),
                );
            }
        }
        Op::KeyBlock { .. } | Op::KeyUnblock { .. } => {
            if !key.blocked {
                errors.push(
                    "身份库的 virtual_keys 表没有 blocked 列，存不了密钥封禁状态（virtual_keys.blocked）。先运行 admin migrate --keys <path> 补齐".into(),
                );
            }
        }
        _ => {}
    }
    errors
}
/// 本次写入涉及的两个库里，各组列齐不齐。
///
/// 展示列按组算：缺其中任何一列，整组都当没有——半套展示列没有意义，报错时一次把缺的列列全。
/// 密钥表上签发用到的列相反，**逐列**判（见 `KeyColumns`）。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub(super) struct DisplayColumns {
    pub(super) provider: bool,
    /// providers 上的目录列（类型 / 官网 / 取 key / 排序）齐不齐。整组算——半套没有意义。
    pub(super) provider_catalog: bool,
    /// providers 上存密文的那几列（凭证）齐不齐。
    pub(super) provider_credentials: bool,
    pub(super) endpoint: bool,
    /// 登记库 endpoints 有没有 mcp_bridge_enabled 列（#349，迁移版本 12 补列）。
    pub(super) endpoint_bridge: bool,
    /// 登记库有没有 mcp_credentials 表（#352，迁移版本 13）。
    pub(super) mcp_credentials: bool,
    /// 身份库的 organizations 有没有展示名列。
    pub(super) org_name: bool,
    /// 身份库的 organizations 有没有成本中心列（M1.5）。
    pub(super) org_cost_center: bool,
    /// 身份库的 organizations 有没有组织联系人两列（M1.6）。
    pub(super) org_contact: bool,
    /// 身份库的 organizations 有没有 models 列（组织模型上限）。
    pub(super) org_models: bool,
    /// 身份库有没有完整的归属字典表（M1.4）。
    pub(super) dictionary: bool,
    /// 身份库有没有 keys v7 的 users 表（且核心列齐）。
    pub(super) users: bool,
    /// 身份库有没有 keys v7 的 organization_memberships 表（且核心列齐）。
    pub(super) org_memberships: bool,
    /// 身份库有没有 keys v7 的 teams 表（且核心列齐）。
    pub(super) teams: bool,
    /// 身份库有没有 keys v7 的 team_memberships 表（且核心列齐）。
    pub(super) team_memberships: bool,
    /// 身份库有没有 keys v7 的 projects 表（且核心列齐）。
    pub(super) projects: bool,
    /// 身份库 teams / projects 上的 models 列（模型可见性约束）。
    pub(super) team_models: bool,
    pub(super) project_models: bool,
    /// 身份库有没有 keys v7 的 agents 表（且核心列齐）。
    pub(super) agents: bool,
    /// 身份库的 agents 表是否带展示名（Agent 管理用；老库缺 name 不拦密钥签发）。
    pub(super) agent_manage: bool,
    /// 身份库的 virtual_keys 上签发用得到的可选列。
    pub(super) key: KeyColumns,
    /// 登记库有没有 settings 表（M5.2/M5.3 统计时区）。老库缺它不影响读，只拦 setting.upsert。
    pub(super) settings: bool,
    /// 登记库有没有模型组表与发布矩阵表（M3.2/M3.3）。
    pub(super) model_catalog: bool,
    /// 登记库有没有配额表（M4.5/M6）。
    pub(super) quota_policies: bool,
}

/// 密钥表上签发用得到的可选列，逐列探测、逐列判断——缺哪列就不写哪列，签发照常；
/// 只有两列例外，填了值就必须有地方存（见 `missing_key_columns`）。
///
/// 都不进 `identity::store_sqlite::REQUIRED_TABLES`：迁移由 `admin migrate` 补列，老库缺列不算不兼容。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub(super) struct KeyColumns {
    /// `default_project_id`：既有的三个默认归属列之一，签发时填的 `project_id` 落在这里。
    pub(super) project: bool,
    /// `default_application_id`：默认应用（M4.6）。
    pub(super) application: bool,
    /// `default_tool_id`：默认工具（M4.6）。
    pub(super) tool: bool,
    /// `expires_at`：数据面要读，四个新列里唯一的。
    pub(super) expires_at: bool,
    /// `key_prefix`：脱敏前缀，只在列表上认钥匙用。
    pub(super) key_prefix: bool,
    /// `created_at`：签发时刻。
    pub(super) created_at: bool,
    /// `note`：备注。
    pub(super) note: bool,
    /// `allowed_models`：密钥可用模型（M4.7）。
    pub(super) allowed_models: bool,
    /// `blocked`：密钥临时封禁列（keys v10）。
    pub(super) blocked: bool,
    /// `key_alias`：密钥别名列（keys v13）。
    pub(super) key_alias: bool,
    /// keys v7 新归属列（六列）。
    pub(super) user: bool,
    pub(super) organization: bool,
    pub(super) team: bool,
    pub(super) owner_project: bool,
    pub(super) agent: bool,
    pub(super) service_account: bool,
    pub(super) metadata: bool,
}

impl KeyColumns {
    /// 六列全齐才启用新模型签发校验（与数据面开关一致）。
    pub(super) fn ownership_ready(self) -> bool {
        self.user
            && self.organization
            && self.team
            && self.owner_project
            && self.agent
            && self.service_account
    }
}

/// 用户写操作要求的身份模型：六张核心表 + virtual_keys 六列归属列全齐。
/// 缺任一项都拒绝，避免出现用户已停用但密钥没级联之类的半截状态（#137）。
pub(super) fn missing_identity_model(display: DisplayColumns) -> Vec<String> {
    let mut missing = Vec::new();
    for (name, present) in [
        ("users", display.users),
        ("organization_memberships", display.org_memberships),
        ("teams", display.teams),
        ("team_memberships", display.team_memberships),
        ("projects", display.projects),
        ("agents", display.agents),
    ] {
        if !present {
            missing.push(name.to_string());
        }
    }
    if !display.key.ownership_ready() {
        let mut columns = Vec::new();
        for (name, present) in [
            ("user_id", display.key.user),
            ("organization_id", display.key.organization),
            ("team_id", display.key.team),
            ("project_id", display.key.owner_project),
            ("agent_id", display.key.agent),
            ("is_service_account", display.key.service_account),
        ] {
            if !present {
                columns.push(name);
            }
        }
        missing.push(format!("virtual_keys 归属列（{}）", columns.join(" / ")));
    }
    missing
}

impl DisplayColumns {
    pub(super) async fn detect(pool: &SqlitePool) -> Self {
        Self {
            provider: Self::has_all(pool, "providers", &PROVIDER_DISPLAY_COLUMNS).await,
            provider_catalog: Self::has_all(pool, "providers", &PROVIDER_CATALOG_COLUMNS).await,
            provider_credentials: Self::has_all(pool, "providers", &PROVIDER_SECRET_COLUMNS).await,
            endpoint: Self::has_all(pool, "endpoints", &ENDPOINT_DISPLAY_COLUMNS).await,
            endpoint_bridge: Self::has(pool, "endpoints", ENDPOINT_BRIDGE_COLUMN).await,
            mcp_credentials: !schema::table_columns(pool, "mcp_credentials")
                .await
                .is_empty(),
            settings: !schema::table_columns(pool, "settings").await.is_empty(),
            model_catalog: !schema::table_columns(pool, "model_groups").await.is_empty()
                && !schema::table_columns(pool, "model_group_visibility")
                    .await
                    .is_empty(),
            quota_policies: !schema::table_columns(pool, "quota_policies")
                .await
                .is_empty(),
            // 登记库里探测不到身份库的列
            ..Self::default()
        }
    }

    pub(super) async fn detect_keys(pool: &SqlitePool) -> Self {
        Self {
            org_name: Self::has_all(pool, "organizations", &ORG_DISPLAY_COLUMNS).await,
            org_cost_center: Self::has(pool, "organizations", ORG_COST_CENTER_COLUMN).await,
            org_contact: Self::has_all(pool, "organizations", &ORG_CONTACT_COLUMNS).await,
            org_models: Self::has(pool, "organizations", ORG_MODELS_COLUMN).await,
            dictionary: Self::has_all(pool, "dictionary_entries", &DICTIONARY_COLUMNS).await,
            users: Self::has_all(pool, "users", &USER_COLUMNS).await,
            org_memberships: Self::has_all(
                pool,
                "organization_memberships",
                &ORG_MEMBERSHIP_COLUMNS,
            )
            .await,
            teams: Self::has_all(pool, "teams", &TEAM_COLUMNS).await,
            team_memberships: Self::has_all(pool, "team_memberships", &TEAM_MEMBERSHIP_COLUMNS)
                .await,
            projects: Self::has_all(pool, "projects", &PROJECT_COLUMNS).await,
            team_models: Self::has(pool, "teams", TEAM_MODELS_COLUMN).await,
            project_models: Self::has(pool, "projects", PROJECT_MODELS_COLUMN).await,
            agents: Self::has_all(pool, "agents", &AGENT_COLUMNS).await,
            agent_manage: Self::has_all(pool, "agents", &AGENT_MANAGE_COLUMNS).await,
            key: Self::detect_key_columns(pool).await,
            ..Self::default()
        }
    }

    /// 密钥表的七个可选列，逐列探测。
    pub(super) async fn detect_key_columns(pool: &SqlitePool) -> KeyColumns {
        let table = "virtual_keys";
        KeyColumns {
            project: Self::has(pool, table, KEY_PROJECT_COLUMN).await,
            application: Self::has(pool, table, KEY_APPLICATION_COLUMN).await,
            tool: Self::has(pool, table, KEY_TOOL_COLUMN).await,
            expires_at: Self::has(pool, table, KEY_EXPIRES_AT_COLUMN).await,
            key_prefix: Self::has(pool, table, KEY_PREFIX_COLUMN).await,
            created_at: Self::has(pool, table, KEY_CREATED_AT_COLUMN).await,
            note: Self::has(pool, table, KEY_NOTE_COLUMN).await,
            allowed_models: Self::has(pool, table, KEY_ALLOWED_MODELS_COLUMN).await,
            blocked: Self::has(pool, table, KEY_BLOCKED_COLUMN).await,
            key_alias: Self::has(pool, table, KEY_ALIAS_COLUMN).await,
            user: Self::has(pool, table, KEY_USER_COLUMN).await,
            organization: Self::has(pool, table, KEY_ORGANIZATION_COLUMN).await,
            team: Self::has(pool, table, KEY_TEAM_COLUMN).await,
            owner_project: Self::has(pool, table, KEY_OWNER_PROJECT_COLUMN).await,
            agent: Self::has(pool, table, KEY_AGENT_COLUMN).await,
            service_account: Self::has(pool, table, KEY_SERVICE_ACCOUNT_COLUMN).await,
            metadata: Self::has(pool, table, KEY_METADATA_COLUMN).await,
        }
    }

    pub(super) async fn has(pool: &SqlitePool, table: &str, column: &str) -> bool {
        schema::table_columns(pool, table)
            .await
            .iter()
            .any(|found| found == column)
    }

    pub(super) async fn has_all(pool: &SqlitePool, table: &str, columns: &[&str]) -> bool {
        let present = schema::table_columns(pool, table).await;
        columns
            .iter()
            .all(|column| present.iter().any(|found| found == column))
    }
}

/// 这条操作想写的展示字段，按组列出库里存不了的：返回（表， 缺的列， 存不了的东西）列表。
/// 各组并列检查，不因前面某组齐全就跳过后面的组。
pub(super) fn missing_display_columns(
    op: &Op,
    display: DisplayColumns,
) -> Vec<(&'static str, Vec<&'static str>, &'static str)> {
    let mut missing = Vec::new();
    let mut want =
        |table: &'static str, columns: &[&'static str], present: bool, what: &'static str| {
            if !present {
                missing.push((table, columns.to_vec(), what));
            }
        };
    match op {
        Op::ProviderSetSecret { .. } => want(
            "providers",
            &PROVIDER_SECRET_COLUMNS[..],
            display.provider_credentials,
            "上游密钥的密文列",
        ),
        Op::ProviderUpsert {
            provider_type,
            website,
            api_key_url,
            sort_order,
            logo,
            logo_color,
            ..
        } => {
            if provider_type.is_some()
                || website.is_some()
                || api_key_url.is_some()
                || sort_order.is_some()
            {
                want(
                    "providers",
                    &PROVIDER_CATALOG_COLUMNS[..],
                    display.provider_catalog,
                    "接入方目录（类型 / 官网 / 取 key / 排序）",
                );
            }
            if logo.is_some() || logo_color.is_some() {
                want(
                    "providers",
                    &PROVIDER_DISPLAY_COLUMNS[..],
                    display.provider,
                    "图标与品牌色",
                );
            }
        }
        Op::EndpointUpsert {
            input_modalities,
            effort_levels,
            effort_default,
            ..
        } => {
            if input_modalities.is_some() || effort_levels.is_some() || effort_default.is_some() {
                want(
                    "endpoints",
                    &ENDPOINT_DISPLAY_COLUMNS[..],
                    display.endpoint,
                    "多模态能力与思考档位",
                );
            }
        }
        Op::OrgUpsert {
            name,
            contact_name,
            contact_email,
            ..
        } => {
            if name.is_some() {
                want(
                    "organizations",
                    &ORG_DISPLAY_COLUMNS[..],
                    display.org_name,
                    "组织展示名",
                );
            }
            if contact_name.is_some() || contact_email.is_some() {
                want(
                    "organizations",
                    &ORG_CONTACT_COLUMNS[..],
                    display.org_contact,
                    "组织联系人",
                );
            }
        }
        _ => {}
    }
    missing
}

/// 图标名：前端按它查本地的图标集，所以只卡形状、不限定取值——加一枚图标不该要求网关发版，
/// 查不到的名字由前端自己兜底。
pub(super) fn valid_logo(raw: &str) -> bool {
    valid_id(raw)
}

/// 品牌色只收 #RRGGBB。这个值会原样进页面的样式，形状卡死，别的一概不存。
pub(super) fn valid_logo_color(raw: &str) -> bool {
    raw.len() == 7
        && raw.starts_with('#')
        && raw.as_bytes()[1..]
            .iter()
            .all(|byte| byte.is_ascii_hexdigit())
}

/// 输入模态的取值。对话模型至少收文本，所以 text 必须在。
pub(super) const MODALITIES: [&str; 5] = ["text", "image", "audio", "video", "file"];

pub(super) fn valid_modality(raw: &str) -> bool {
    MODALITIES.contains(&raw)
}

/// 档位名是各家自己定的（low / high / max / xhigh …），只卡形状。
pub(super) fn valid_effort_level(raw: &str) -> bool {
    !raw.is_empty()
        && raw.len() <= 32
        && raw.starts_with(|first: char| first.is_ascii_lowercase())
        && raw
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_')
}

pub(super) const MAX_LIST_ITEMS: usize = 16;

/// 列表字段的通用检查：项数有上限、不重复、每一项形状合法。
pub(super) fn validate_list(field: &str, list: &[String], valid: fn(&str) -> bool) -> Vec<String> {
    let mut errors = Vec::new();
    if list.len() > MAX_LIST_ITEMS {
        errors.push(format!("{field} 最多 {MAX_LIST_ITEMS} 项：{}", list.len()));
    }
    let distinct: std::collections::HashSet<&String> = list.iter().collect();
    if distinct.len() != list.len() {
        errors.push(format!("{field} 有重复项"));
    }
    for item in list.iter().filter(|item| !valid(item)) {
        errors.push(format!("{field} 里有不认识的值：{item}"));
    }
    errors
}
