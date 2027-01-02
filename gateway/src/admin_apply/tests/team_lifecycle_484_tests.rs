//! #484 团队生命周期：已停用组织保存拦截、删除引用一次列全、改前快照与旧库失败关闭（网关侧）。
//!
//! 对应 docs/test/484-团队生命周期模型上限与停用失败关闭.md 的 AC-1、AC-4。只写测试与夹具，不改产品实现。

use super::org_write_tests::{audit_column, change, registry_pool};
use super::*;

#[derive(Clone, Copy)]
enum ProjectsShape {
    Full,
    MissingTable,
    MissingColumn,
}

/// 按需建身份库：teams/projects 可选 models 列，virtual_keys 可选 key_alias 列，projects 可选表/列。
async fn fixture_keys(
    projects: ProjectsShape,
    with_key_alias: bool,
    with_models: bool,
) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    let teams_models = if with_models { ", models TEXT" } else { "" };
    let projects_models = if with_models { ", models TEXT" } else { "" };
    let key_alias = if with_key_alias {
        ", key_alias TEXT"
    } else {
        ""
    };
    let mut ddls: Vec<String> = vec![
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)".into(),
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)".into(),
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))".into(),
        format!("CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL{teams_models})"),
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))".into(),
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)".into(),
        format!("CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0{key_alias})"),
    ];
    match projects {
        ProjectsShape::Full => ddls.push(format!(
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL{projects_models})"
        )),
        ProjectsShape::MissingTable => {}
        ProjectsShape::MissingColumn => ddls.push(format!(
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, description TEXT, enabled INTEGER NOT NULL{projects_models})"
        )),
    }
    for ddl in ddls {
        sqlx::query(sqlx::AssertSqlSafe(ddl))
            .execute(&pool)
            .await
            .expect("ddl");
    }
    pool
}

async fn seed_org(pool: &SqlitePool, id: &str, tenant: &str, enabled: bool) {
    sqlx::query(
        "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES (?1, ?2, 'internal', ?3)",
    )
    .bind(id)
    .bind(tenant)
    .bind(i64::from(enabled))
    .execute(pool)
    .await
    .expect("seed org");
}

#[allow(clippy::too_many_arguments)]
async fn seed_team(
    pool: &SqlitePool,
    id: &str,
    org_id: Option<&str>,
    name: Option<&str>,
    alias: Option<&str>,
    description: Option<&str>,
    models: Option<&str>,
    enabled: bool,
    with_models: bool,
) {
    let sql = if with_models {
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models) VALUES (?1,'t1',?2,?3,?4,?5,?6,?7)"
    } else {
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES (?1,'t1',?2,?3,?4,?5,?6)"
    };
    let mut query = sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(id)
        .bind(org_id)
        .bind(name)
        .bind(alias)
        .bind(description)
        .bind(i64::from(enabled));
    if with_models {
        query = query.bind(models);
    }
    query.execute(pool).await.expect("seed team");
}

fn team(id: &str, org_id: Option<&str>, name: Option<&str>, enabled: bool) -> Op {
    Op::TeamUpsert {
        id: id.into(),
        tenant_id: "t1".into(),
        organization_id: org_id.map(Into::into),
        name: name.map(Into::into),
        team_alias: None,
        description: None,
        models: None,
        enabled,
    }
}

#[tokio::test]
async fn team_upsert_rejects_disabled_org_for_new_and_existing_while_disable_enable_delete_continue(
) {
    let registry = registry_pool().await;
    let keys = fixture_keys(ProjectsShape::Full, true, true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-on", "t1", true).await;
    seed_org(&keys, "org-off", "t1", false).await;
    seed_team(
        &keys,
        "tm-off-keep",
        Some("org-off"),
        Some("旧名"),
        None,
        None,
        Some(r#"["m1"]"#),
        true,
        true,
    )
    .await;

    // 新建挂到已停用组织：预览与应用都拒绝，保留关键词与组织编号，零落库、被拒审计无 changes。
    let doc = change(
        "c_484_disabled_new",
        vec![team("tm-new-off", Some("org-off"), Some("新团队"), true)],
    );
    let plan = plan_with(&keys, &doc, display, false)
        .await
        .expect("plan")
        .0;
    assert!(!plan.ok, "挂到已停用组织应被拒");
    let plan_text = plan.errors.join("；");
    assert!(plan_text.contains("所属组织已停用"), "{plan_text}");
    assert!(plan_text.contains("org-off"), "{plan_text}");
    assert!(plan_text.contains("先启用组织"), "{plan_text}");

    let applied = apply_keys(&registry, &keys, &doc, display)
        .await
        .expect("apply");
    assert!(!applied.ok, "挂到已停用组织应用也应被拒");
    let applied_text = applied.errors.join("；");
    assert!(applied_text.contains("所属组织已停用"), "{applied_text}");
    assert!(applied_text.contains("org-off"), "{applied_text}");
    assert!(applied_text.contains("先启用组织"), "{applied_text}");
    assert!(existing_team(&keys, "tm-new-off").await.unwrap().is_none());
    assert_eq!(
        audit_column(&registry, "c_484_disabled_new", "changes_json").await,
        "[]",
        "被拒绝的保存不写成功审计"
    );

    // 编辑既有团队、保持原已停用组织：同样拒绝（方案 A），原值不变。
    let edit_doc = change(
        "c_484_disabled_edit",
        vec![team("tm-off-keep", Some("org-off"), Some("改名"), true)],
    );
    let edit_plan = plan_with(&keys, &edit_doc, display, false)
        .await
        .expect("plan")
        .0;
    assert!(!edit_plan.ok, "编辑既有团队且组织已停用应被拒");
    let edit_plan_text = edit_plan.errors.join("；");
    assert!(
        edit_plan_text.contains("所属组织已停用"),
        "{edit_plan_text}"
    );
    assert!(edit_plan_text.contains("org-off"), "{edit_plan_text}");
    let edit_applied = apply_keys(&registry, &keys, &edit_doc, display)
        .await
        .expect("apply");
    assert!(!edit_applied.ok, "编辑既有团队且组织已停用应用也应被拒");
    let kept = existing_team(&keys, "tm-off-keep")
        .await
        .unwrap()
        .expect("team kept");
    assert_eq!(kept.name.as_deref(), Some("旧名"), "拒绝后团队名称不变");
    assert_eq!(
        kept.models,
        Some(serde_json::json!(["m1"])),
        "拒绝后模型上限不变"
    );
    assert_eq!(
        audit_column(&registry, "c_484_disabled_edit", "changes_json").await,
        "[]",
        "被拒绝的编辑不写成功审计"
    );

    // team.disable / team.enable / team.delete 不校验组织启停：组织停用后仍可清理团队。
    let disabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_484_off_disable",
            vec![Op::TeamDisable {
                id: "tm-off-keep".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert!(
        !existing_team(&keys, "tm-off-keep")
            .await
            .unwrap()
            .unwrap()
            .enabled
    );
    let enabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_484_off_enable",
            vec![Op::TeamEnable {
                id: "tm-off-keep".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(enabled.ok, "{:?}", enabled.errors);
    assert!(
        existing_team(&keys, "tm-off-keep")
            .await
            .unwrap()
            .unwrap()
            .enabled
    );
    let deleted = apply_keys(
        &registry,
        &keys,
        &change(
            "c_484_off_delete",
            vec![Op::TeamDelete {
                id: "tm-off-keep".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(deleted.ok, "{:?}", deleted.errors);
    assert!(existing_team(&keys, "tm-off-keep").await.unwrap().is_none());

    // 独立团队不受影响；挂到启用中的组织正常保存。
    let free = apply_keys(
        &registry,
        &keys,
        &change(
            "c_484_free_ok",
            vec![team("tm-free-484", None, Some("独立"), true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(free.ok, "{:?}", free.errors);
    let attached = apply_keys(
        &registry,
        &keys,
        &change(
            "c_484_on_ok",
            vec![team("tm-on-484", Some("org-on"), Some("启用组织"), true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(attached.ok, "{:?}", attached.errors);
}

#[tokio::test]
async fn team_delete_lists_all_project_and_key_refs_untruncated_in_plan_and_apply() {
    let registry = registry_pool().await;
    let keys = fixture_keys(ProjectsShape::Full, true, true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_team(
        &keys,
        "tm-all",
        None,
        Some("全引用团队"),
        None,
        None,
        None,
        true,
        true,
    )
    .await;
    let project_ids: Vec<String> = (0..12).map(|i| format!("p-{i:02}")).collect();
    for (i, pid) in project_ids.iter().enumerate() {
        let name = if i % 2 == 0 {
            Some(format!("项目-{i:02}"))
        } else {
            None
        };
        sqlx::query("INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES (?1, 't1', 'tm-all', ?2, ?3, NULL, 1)")
            .bind(pid)
            .bind(format!("alias-{i:02}"))
            .bind(name)
            .execute(&keys)
            .await
            .expect("seed project");
    }
    let key_ids: Vec<String> = (0..15).map(|i| format!("k-{i:02}")).collect();
    for (i, kid) in key_ids.iter().enumerate() {
        let alias = if i % 2 == 0 {
            Some(format!("密钥-{i:02}"))
        } else {
            None
        };
        let (user_id, service_account) = match i % 3 {
            0 => (Some("u-member"), 0_i64),
            1 => (None, 0_i64),
            _ => (None, 1_i64),
        };
        let hash = format!("HASH-SENTINEL-484-{i:02}");
        sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, key_alias, is_service_account) VALUES (?1, 't1', ?2, 1, ?3, 'org-a', 'tm-all', ?4, ?5)")
            .bind(kid)
            .bind(hash)
            .bind(user_id)
            .bind(alias)
            .bind(service_account)
            .execute(&keys)
            .await
            .expect("seed key");
    }
    sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, team_id, is_service_account) VALUES ('k-other', 't1', 'hash-other', 1, 'tm-other', 0)")
        .execute(&keys)
        .await
        .expect("seed other key");

    let plan_doc = change(
        "c_484_refs_plan",
        vec![Op::TeamDelete {
            id: "tm-all".into(),
        }],
    );
    let plan = plan_with(&keys, &plan_doc, display, false)
        .await
        .expect("plan")
        .0;
    assert!(!plan.ok, "有引用的团队预览应被拒");
    assert_eq!(
        plan.errors.len(),
        2,
        "项目与密钥两类各一行：{:?}",
        plan.errors
    );
    let project_error = plan
        .errors
        .iter()
        .find(|e| e.contains("项目引用"))
        .expect("项目错误行");
    let key_error = plan
        .errors
        .iter()
        .find(|e| e.contains("密钥引用"))
        .expect("密钥错误行");
    assert!(
        project_error.contains("12"),
        "项目数量一次列全：{project_error}"
    );
    assert!(project_error.contains("tm-all"), "{project_error}");
    assert!(
        !project_error.contains("…") && !project_error.contains("..."),
        "不截断"
    );
    let mut last = 0;
    for pid in &project_ids {
        let pos = project_error
            .find(pid)
            .unwrap_or_else(|| panic!("缺项目 {pid}: {project_error}"));
        assert!(pos >= last, "项目按编号排序: {project_error}");
        last = pos;
    }
    for (i, _) in project_ids.iter().enumerate().filter(|(i, _)| *i % 2 == 0) {
        let name = format!("项目-{i:02}");
        assert!(
            project_error.contains(&name),
            "项目名称存在时附上：{project_error}"
        );
    }
    assert!(key_error.contains("15"), "密钥数量一次列全：{key_error}");
    assert!(key_error.contains("tm-all"), "{key_error}");
    assert!(
        !key_error.contains("…") && !key_error.contains("..."),
        "不截断"
    );
    let mut last = 0;
    for kid in &key_ids {
        let pos = key_error
            .find(kid)
            .unwrap_or_else(|| panic!("缺密钥 {kid}: {key_error}"));
        assert!(pos >= last, "密钥按编号排序: {key_error}");
        last = pos;
    }
    assert!(
        key_error.contains("密钥-00"),
        "密钥别名存在时附上：{key_error}"
    );
    assert!(key_error.contains("密钥-14"), "{key_error}");
    assert!(
        !key_error.contains("k-other"),
        "其他团队的密钥不列入：{key_error}"
    );
    assert!(
        !project_error.contains("HASH-SENTINEL"),
        "不出哈希: {project_error}"
    );
    assert!(
        !key_error.contains("HASH-SENTINEL"),
        "不出哈希: {key_error}"
    );

    // 应用阶段复用同一检查：同一完整清单、零落库、无成功审计。
    let apply_doc = change(
        "c_484_refs_apply",
        vec![Op::TeamDelete {
            id: "tm-all".into(),
        }],
    );
    let applied = apply_keys(&registry, &keys, &apply_doc, display)
        .await
        .expect("apply");
    assert!(!applied.ok, "有引用的团队应用应被拒");
    assert_eq!(applied.errors, plan.errors, "预览与应用返回同一完整清单");
    assert!(
        existing_team(&keys, "tm-all").await.unwrap().is_some(),
        "团队未删除"
    );
    let project_count: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM projects WHERE team_id = 'tm-all'")
            .fetch_one(&keys)
            .await
            .unwrap();
    let key_count: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys WHERE team_id = 'tm-all'")
            .fetch_one(&keys)
            .await
            .unwrap();
    assert_eq!((project_count, key_count), (12, 15), "引用未被删除");
    assert_eq!(
        audit_column(&registry, "c_484_refs_apply", "changes_json").await,
        "[]"
    );
    assert_eq!(
        audit_column(&registry, "c_484_refs_apply", "result").await,
        "rejected"
    );

    // 仅项目 / 仅密钥 / 不存在的团队：提示类别与数量正确。
    seed_team(&keys, "tm-only-p", None, None, None, None, None, true, true).await;
    for pid in ["pp-1", "pp-2"] {
        sqlx::query("INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES (?1, 't1', 'tm-only-p', NULL, NULL, NULL, 1)")
            .bind(pid)
            .execute(&keys)
            .await
            .unwrap();
    }
    let only_p = plan_with(
        &keys,
        &change(
            "c_484_only_p",
            vec![Op::TeamDelete {
                id: "tm-only-p".into(),
            }],
        ),
        display,
        false,
    )
    .await
    .unwrap()
    .0;
    assert_eq!(only_p.errors.len(), 1, "{:?}", only_p.errors);
    assert!(only_p.errors[0].contains("项目引用 2"));
    assert!(!only_p.errors[0].contains("密钥引用"));

    seed_team(&keys, "tm-only-k", None, None, None, None, None, true, true).await;
    for kid in ["kk-1", "kk-2", "kk-3"] {
        sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, team_id, is_service_account) VALUES (?1, 't1', ?1, 1, 'tm-only-k', 0)")
            .bind(kid)
            .execute(&keys)
            .await
            .unwrap();
    }
    let only_k = plan_with(
        &keys,
        &change(
            "c_484_only_k",
            vec![Op::TeamDelete {
                id: "tm-only-k".into(),
            }],
        ),
        display,
        false,
    )
    .await
    .unwrap()
    .0;
    assert_eq!(only_k.errors.len(), 1, "{:?}", only_k.errors);
    assert!(only_k.errors[0].contains("密钥引用 3"));
    assert!(!only_k.errors[0].contains("项目引用"));

    let ghost = plan_with(
        &keys,
        &change(
            "c_484_ghost",
            vec![Op::TeamDelete {
                id: "tm-ghost-484".into(),
            }],
        ),
        display,
        false,
    )
    .await
    .unwrap()
    .0;
    assert_eq!(ghost.errors, vec!["团队不存在：tm-ghost-484".to_string()]);
}

#[tokio::test]
async fn team_delete_audit_snapshot_keeps_diff_independent_null_and_other_deletes_unchanged() {
    let registry = registry_pool().await;
    let keys = fixture_keys(ProjectsShape::Full, true, true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", "t1", true).await;
    seed_team(
        &keys,
        "tm-snap",
        Some("org-a"),
        Some("快照团队"),
        Some("snap"),
        Some("简介"),
        Some(r#"["m-alpha","m-beta"]"#),
        true,
        true,
    )
    .await;
    seed_team(&keys, "tm-free", None, None, None, None, None, true, true).await;
    sqlx::query("INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-snap', 'u1', 'user', 1)")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models) VALUES ('tm-rej', 't1', NULL, '待拒团队', NULL, NULL, 1, NULL)")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-rej', 't1', 'tm-rej', NULL, '引用项目', NULL, 1)")
        .execute(&keys)
        .await
        .unwrap();

    let deleted = apply_keys(
        &registry,
        &keys,
        &change(
            "c_484_snap_ok",
            vec![Op::TeamDelete {
                id: "tm-snap".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(deleted.ok, "{:?}", deleted.errors);
    assert!(existing_team(&keys, "tm-snap").await.unwrap().is_none());
    let members: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM team_memberships WHERE team_id = 'tm-snap'")
            .fetch_one(&keys)
            .await
            .unwrap();
    assert_eq!(members, 0, "团队成员关系随团队删除清理，不作为阻断引用");

    let raw = audit_column(&registry, "c_484_snap_ok", "changes_json").await;
    let parsed: serde_json::Value = serde_json::from_str(&raw).expect("audit json");
    let entries = parsed.as_array().expect("entries");
    assert_eq!(entries.len(), 1, "{raw}");
    let entry = &entries[0];
    assert_eq!(entry["op"], "team.delete");
    assert_eq!(entry["id"], "tm-snap");
    assert_eq!(
        entry["diff"]["enabled"],
        serde_json::json!([true, false]),
        "既有 diff 保留"
    );
    let snapshot = entry["snapshot"].as_object().expect("snapshot 对象");
    assert_eq!(snapshot.get("id").and_then(|v| v.as_str()), Some("tm-snap"));
    assert_eq!(
        snapshot.get("organization_id").and_then(|v| v.as_str()),
        Some("org-a")
    );
    assert_eq!(
        snapshot.get("name").and_then(|v| v.as_str()),
        Some("快照团队")
    );
    assert_eq!(
        snapshot.get("team_alias").and_then(|v| v.as_str()),
        Some("snap")
    );
    assert_eq!(
        snapshot.get("description").and_then(|v| v.as_str()),
        Some("简介")
    );
    assert_eq!(
        snapshot.get("models"),
        Some(&serde_json::json!(["m-alpha", "m-beta"]))
    );
    assert_eq!(snapshot.get("enabled"), Some(&serde_json::json!(true)));
    assert!(
        !snapshot.contains_key("tenant_id"),
        "snapshot 不展示 tenant_id"
    );

    // 独立团队 + 未设置字段：显式 null 键齐全。
    let deleted_free = apply_keys(
        &registry,
        &keys,
        &change(
            "c_484_snap_free",
            vec![Op::TeamDelete {
                id: "tm-free".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(deleted_free.ok, "{:?}", deleted_free.errors);
    let raw = audit_column(&registry, "c_484_snap_free", "changes_json").await;
    let parsed: serde_json::Value = serde_json::from_str(&raw).expect("audit json");
    let snapshot = parsed[0]["snapshot"].as_object().expect("snapshot");
    for key in [
        "id",
        "organization_id",
        "name",
        "team_alias",
        "description",
        "models",
        "enabled",
    ] {
        assert!(snapshot.contains_key(key), "独立团队快照缺键 {key}: {raw}");
    }
    assert_eq!(
        snapshot.get("organization_id"),
        Some(&serde_json::Value::Null)
    );
    assert_eq!(snapshot.get("name"), Some(&serde_json::Value::Null));
    assert_eq!(snapshot.get("team_alias"), Some(&serde_json::Value::Null));
    assert_eq!(snapshot.get("description"), Some(&serde_json::Value::Null));
    assert_eq!(snapshot.get("models"), Some(&serde_json::Value::Null));
    assert_eq!(snapshot.get("enabled"), Some(&serde_json::json!(true)));

    // 被拒绝的删除：rejected 且 changes_json 为空，不写快照。
    let rejected = apply_keys(
        &registry,
        &keys,
        &change(
            "c_484_snap_rej",
            vec![Op::TeamDelete {
                id: "tm-rej".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!rejected.ok);
    assert_eq!(
        audit_column(&registry, "c_484_snap_rej", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry, "c_484_snap_rej", "changes_json").await,
        "[]"
    );
    assert!(existing_team(&keys, "tm-rej").await.unwrap().is_some());

    // org.delete 按 #481 规则：启用中组织不可删除，停用后删除成功；成功审计只留
    // op/id/snapshot/member_impact，不再写旧 diff（见 org_delete_guard_tests.rs）。
    seed_org(&keys, "org-del", "t1", false).await;
    let org_deleted = apply_keys(
        &registry,
        &keys,
        &change(
            "c_484_org_del",
            vec![Op::OrgDelete {
                id: "org-del".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(org_deleted.ok, "{:?}", org_deleted.errors);
    let org_changes: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_484_org_del", "changes_json").await)
            .unwrap();
    let org_entry = org_changes[0].as_object().expect("org.delete 审计条目");
    let org_entry_keys: std::collections::BTreeSet<&str> =
        org_entry.keys().map(String::as_str).collect();
    assert_eq!(
        org_entry_keys,
        ["id", "member_impact", "op", "snapshot"]
            .into_iter()
            .collect(),
        "org.delete 成功审计只留 op/id/snapshot/member_impact：{org_changes}"
    );
    assert_eq!(org_changes[0]["op"], "org.delete");
    assert_eq!(org_changes[0]["id"], "org-del");
    assert!(
        org_changes[0].get("diff").is_none(),
        "org.delete 成功审计不再写旧 diff：{org_changes}"
    );
    assert_eq!(
        org_changes[0]["snapshot"],
        serde_json::json!({
            "id": "org-del",
            "tenant_id": "t1",
            "kind": "internal",
            "enabled": false
        }),
        "org.delete 快照取删除前已停用状态与删除前字段（夹具表无展示列）：{org_changes}"
    );
    assert_eq!(
        org_changes[0]["member_impact"],
        serde_json::json!({"count": 0, "members": []}),
        "org.delete 审计带随删成员影响面：{org_changes}"
    );
    // 其他删除（project.delete）保持既有形状：不新增 snapshot。
    seed_team(
        &keys,
        "tm-proj-del",
        None,
        None,
        None,
        None,
        None,
        true,
        true,
    )
    .await;
    sqlx::query("INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-del-484', 't1', 'tm-proj-del', NULL, NULL, NULL, 1)")
        .execute(&keys)
        .await
        .unwrap();
    let project_deleted = apply_keys(
        &registry,
        &keys,
        &change(
            "c_484_project_del",
            vec![Op::ProjectDelete {
                id: "p-del-484".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(project_deleted.ok, "{:?}", project_deleted.errors);
    let project_changes: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_484_project_del", "changes_json").await)
            .unwrap();
    assert!(
        project_changes[0].get("snapshot").is_none(),
        "project.delete 不新增 snapshot：{project_changes}"
    );

    // 旧身份库：teams 无 models 列时快照 models 显式 null。
    let old_keys = fixture_keys(ProjectsShape::Full, true, false).await;
    let old_display = DisplayColumns::detect_keys(&old_keys).await;
    seed_team(
        &old_keys,
        "tm-old-models",
        None,
        Some("旧库团队"),
        None,
        None,
        None,
        true,
        false,
    )
    .await;
    let deleted_old = apply_keys(
        &registry,
        &old_keys,
        &change(
            "c_484_snap_old",
            vec![Op::TeamDelete {
                id: "tm-old-models".into(),
            }],
        ),
        old_display,
    )
    .await
    .unwrap();
    assert!(deleted_old.ok, "{:?}", deleted_old.errors);
    let old_changes: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_484_snap_old", "changes_json").await)
            .unwrap();
    let old_snapshot = old_changes[0]["snapshot"].as_object().expect("snapshot");
    assert_eq!(old_snapshot.get("models"), Some(&serde_json::Value::Null));
    assert_eq!(
        old_snapshot.get("name").and_then(|v| v.as_str()),
        Some("旧库团队")
    );
}

#[tokio::test]
async fn team_delete_old_db_without_projects_or_key_alias_fails_closed_or_lists_ids_only() {
    let registry = registry_pool().await;

    // 旧库缺 projects 表：team.delete 按迁移提示失败关闭（不误删），预览与应用均失败、零落库。
    let no_projects = fixture_keys(ProjectsShape::MissingTable, true, true).await;
    let display = DisplayColumns::detect_keys(&no_projects).await;
    assert!(!display.projects);
    seed_team(
        &no_projects,
        "tm-old",
        None,
        None,
        None,
        None,
        None,
        true,
        true,
    )
    .await;
    let doc = change(
        "c_484_old_no_projects",
        vec![Op::TeamDelete {
            id: "tm-old".into(),
        }],
    );
    let plan = plan_with(&no_projects, &doc, display, false)
        .await
        .expect("plan")
        .0;
    assert!(!plan.ok, "缺 projects 表时 team.delete 预览应失败关闭");
    let plan_text = plan.errors.join("；");
    assert!(plan_text.contains("projects"), "{plan_text}");
    assert!(plan_text.contains("admin migrate --keys"), "{plan_text}");
    let applied = apply_keys(&registry, &no_projects, &doc, display)
        .await
        .expect("apply");
    assert!(!applied.ok);
    let applied_text = applied.errors.join("；");
    assert!(
        applied_text.contains("admin migrate --keys"),
        "{applied_text}"
    );
    assert_eq!(applied.exit_code, 2);
    assert!(
        existing_team(&no_projects, "tm-old")
            .await
            .unwrap()
            .is_some(),
        "不误删"
    );
    assert_eq!(
        audit_column(&registry, "c_484_old_no_projects", "changes_json").await,
        "[]"
    );

    // 旧库 projects 表缺必需列（name）：同样失败关闭。
    let missing_col = fixture_keys(ProjectsShape::MissingColumn, true, true).await;
    let display = DisplayColumns::detect_keys(&missing_col).await;
    assert!(!display.projects);
    seed_team(
        &missing_col,
        "tm-old-col",
        None,
        None,
        None,
        None,
        None,
        true,
        true,
    )
    .await;
    let doc = change(
        "c_484_old_missing_col",
        vec![Op::TeamDelete {
            id: "tm-old-col".into(),
        }],
    );
    let plan = plan_with(&missing_col, &doc, display, false)
        .await
        .expect("plan")
        .0;
    assert!(!plan.ok, "projects 缺必需列时 team.delete 预览应失败关闭");
    let plan_text = plan.errors.join("；");
    assert!(plan_text.contains("projects"), "{plan_text}");
    assert!(plan_text.contains("admin migrate --keys"), "{plan_text}");
    let applied = apply_keys(&registry, &missing_col, &doc, display)
        .await
        .expect("apply");
    assert!(!applied.ok);
    assert_eq!(applied.exit_code, 2);
    assert!(existing_team(&missing_col, "tm-old-col")
        .await
        .unwrap()
        .is_some());
    assert_eq!(
        audit_column(&registry, "c_484_old_missing_col", "changes_json").await,
        "[]"
    );

    // 旧库 virtual_keys 缺 key_alias 列：引用清单只列密钥编号，不因缺列崩溃。
    let no_alias = fixture_keys(ProjectsShape::Full, false, true).await;
    let display = DisplayColumns::detect_keys(&no_alias).await;
    assert!(!display.key.key_alias);
    seed_team(
        &no_alias,
        "tm-old-alias",
        None,
        None,
        None,
        None,
        None,
        true,
        true,
    )
    .await;
    sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, team_id, is_service_account) VALUES ('k-no-alias', 't1', 'hash-no-alias', 1, 'tm-old-alias', 0)")
        .execute(&no_alias)
        .await
        .unwrap();
    let plan = plan_with(
        &no_alias,
        &change(
            "c_484_old_no_alias",
            vec![Op::TeamDelete {
                id: "tm-old-alias".into(),
            }],
        ),
        display,
        false,
    )
    .await
    .expect("plan")
    .0;
    assert!(!plan.ok);
    assert_eq!(plan.errors.len(), 1, "{:?}", plan.errors);
    assert!(plan.errors[0].contains("密钥引用 1"), "{:?}", plan.errors);
    assert!(plan.errors[0].contains("k-no-alias"), "{:?}", plan.errors);
}
