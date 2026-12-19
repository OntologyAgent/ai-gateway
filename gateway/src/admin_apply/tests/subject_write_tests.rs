use super::org_write_tests::{
    audit_column, audit_rows, change, registry_pool, KEYS_DDL, SUBJECTS_DDL,
};
use super::*;

/// 身份库按参数决定组织表、主体表各有没有展示名列。
async fn keys_pool(with_org_name: bool, with_subject_name: bool) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    let orgs = if with_org_name {
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT)"
    } else {
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)"
    };
    let subjects = if with_subject_name {
        "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT)"
    } else {
        SUBJECTS_DDL
    };
    for ddl in [orgs, subjects, KEYS_DDL] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    pool
}

/// 种一个内部组织。
async fn seed_org(pool: &SqlitePool, id: &str, tenant: &str, enabled: bool) {
    sqlx::query(
        "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES (?1, ?2, 'internal', ?3)",
    )
    .bind(id)
    .bind(tenant)
    .bind(i64::from(enabled))
    .execute(pool)
    .await
    .unwrap();
}

fn subject(id: &str, kind: &str, org_id: &str, name: Option<&str>) -> Op {
    Op::SubjectUpsert {
        id: id.into(),
        tenant_id: "t1".into(),
        kind: kind.into(),
        org_id: org_id.into(),
        enabled: true,
        name: name.map(Into::into),
    }
}

/// 主体行的（类型, 所属组织, 启用）。
async fn subject_row_core(pool: &SqlitePool, id: &str) -> Option<(String, String, bool)> {
    let row = sqlx::query("SELECT kind, org_id, enabled FROM subjects WHERE id = ?1")
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()?;
    Some((
        row.get::<String, _>("kind"),
        row.get::<String, _>("org_id"),
        row.get::<i64, _>("enabled") != 0,
    ))
}

/// 主体行的展示名。
async fn subject_name(pool: &SqlitePool, id: &str) -> Option<Option<String>> {
    let row = sqlx::query("SELECT name FROM subjects WHERE id = ?1")
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()?;
    Some(row.get::<Option<String>, _>("name"))
}

async fn count_subjects(pool: &SqlitePool) -> i64 {
    sqlx::query("SELECT COUNT(*) AS n FROM subjects")
        .fetch_one(pool)
        .await
        .map(|row| row.get::<i64, _>("n"))
        .unwrap_or(0)
}

#[tokio::test]
async fn subject_upsert_lands_renames_and_is_audited_as_permission() {
    let registry = registry_pool().await;
    let keys = keys_pool(true, true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.subject_name);
    seed_org(&keys, "org-fin", "t1", true).await;

    let created = apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_1",
            vec![subject("svc-pay", "agent", "org-fin", Some("支付服务"))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert!(!created.reload_required, "身份库的改动不用重载");
    assert_eq!(
        subject_row_core(&keys, "svc-pay").await,
        Some(("agent".into(), "org-fin".into(), true))
    );
    assert_eq!(
        subject_name(&keys, "svc-pay").await,
        Some(Some("支付服务".into()))
    );
    assert_eq!(
        audit_column(&registry, "c_sub_1", "category").await,
        "permission"
    );
    let diff = audit_column(&registry, "c_sub_1", "changes_json").await;
    assert!(
        diff.contains("subject.upsert") && diff.contains("支付服务"),
        "{diff}"
    );

    // 改名：只动展示名，类型、租户与所属组织不变
    let renamed = apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_2",
            vec![subject(
                "svc-pay",
                "agent",
                "org-fin",
                Some("支付服务（新）"),
            )],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(renamed.ok, "{:?}", renamed.errors);
    assert_eq!(
        subject_name(&keys, "svc-pay").await,
        Some(Some("支付服务（新）".into()))
    );
    let diff: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_sub_2", "changes_json").await).unwrap();
    assert_eq!(
        diff[0]["diff"]["name"],
        serde_json::json!(["支付服务", "支付服务（新）"])
    );
}

#[tokio::test]
async fn subject_kind_tenant_and_org_are_immutable() {
    let registry = registry_pool().await;
    let keys = keys_pool(true, true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    for org in ["org-a", "org-b"] {
        seed_org(&keys, org, "t1", true).await;
    }
    apply_keys(
        &registry,
        &keys,
        &change("c_sub_3", vec![subject("u1", "person", "org-a", None)]),
        display,
    )
    .await
    .unwrap();

    let rekind = apply_keys(
        &registry,
        &keys,
        &change("c_sub_4", vec![subject("u1", "agent", "org-a", None)]),
        display,
    )
    .await
    .unwrap();
    assert!(!rekind.ok);
    assert!(rekind
        .errors
        .iter()
        .any(|e| e.contains("主体类型建好后不可修改")));

    let mut retenant = subject("u1", "person", "org-a", None);
    if let Op::SubjectUpsert { tenant_id, .. } = &mut retenant {
        *tenant_id = "t2".into();
    }
    let report = apply_keys(
        &registry,
        &keys,
        &change("c_sub_5", vec![retenant]),
        display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    assert!(report
        .errors
        .iter()
        .any(|e| e.contains("主体所属租户建好后不可修改")));

    let moved = apply_keys(
        &registry,
        &keys,
        &change("c_sub_6", vec![subject("u1", "person", "org-b", None)]),
        display,
    )
    .await
    .unwrap();
    assert!(!moved.ok);
    assert!(moved
        .errors
        .iter()
        .any(|e| e.contains("主体所属组织建好后不可改")));

    assert_eq!(
        subject_row_core(&keys, "u1").await,
        Some(("person".into(), "org-a".into(), true)),
        "被拒绝的变更不得改动数据"
    );
    assert_eq!(
        audit_column(&registry, "c_sub_6", "result").await,
        "rejected"
    );
}

#[tokio::test]
async fn creating_a_subject_checks_its_org() {
    let registry = registry_pool().await;
    let keys = keys_pool(true, true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-t2", "t2", true).await;
    seed_org(&keys, "org-off", "t1", false).await;
    seed_org(&keys, "org-later", "t1", true).await;

    let missing = apply_keys(
        &registry,
        &keys,
        &change("c_sub_7", vec![subject("u9", "person", "nope", None)]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert!(missing
        .errors
        .iter()
        .any(|e| e.contains("所属组织不存在：nope")));

    let foreign = apply_keys(
        &registry,
        &keys,
        &change("c_sub_8", vec![subject("u9", "person", "org-t2", None)]),
        display,
    )
    .await
    .unwrap();
    assert!(!foreign.ok);
    assert!(foreign
        .errors
        .iter()
        .any(|e| e.contains("必须在同一个租户")));

    let under_disabled = apply_keys(
        &registry,
        &keys,
        &change("c_sub_9", vec![subject("u9", "person", "org-off", None)]),
        display,
    )
    .await
    .unwrap();
    assert!(!under_disabled.ok);
    assert!(under_disabled
        .errors
        .iter()
        .any(|e| e.contains("所属组织已停用")));
    assert_eq!(count_subjects(&keys).await, 0, "被拒绝的变更不得留下数据");

    // 已有的主体不受组织启停的影响：组织停用后，改名、停用、恢复照常
    apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_10",
            vec![subject("u-later", "person", "org-later", None)],
        ),
        display,
    )
    .await
    .unwrap();
    sqlx::query("UPDATE organizations SET enabled = 0 WHERE id = 'org-later'")
        .execute(&keys)
        .await
        .unwrap();
    let renamed = apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_11",
            vec![subject("u-later", "person", "org-later", Some("后来改名"))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(renamed.ok, "{:?}", renamed.errors);
    let disabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_12",
            vec![Op::SubjectDisable {
                id: "u-later".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    let restored = apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_13",
            vec![subject("u-later", "person", "org-later", None)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(restored.ok, "{:?}", restored.errors);
}

#[test]
fn subject_values_are_shape_checked() {
    let errors = |op: &Op| validate_subject(op).join("；");
    assert!(errors(&subject("u-1", "person", "org-1", Some("名字"))).is_empty());
    assert!(errors(&subject("u-1", "agent", "org-1", None)).is_empty());
    assert!(errors(&subject("U 1", "person", "org-1", None)).contains("主体 id 非法"));
    assert!(errors(&subject("u-1", "service", "org-1", None)).contains("主体类型非法"));
    assert!(errors(&subject("u-1", "person", "Org 1", None)).contains("所属组织 id 非法"));
    assert!(errors(&subject("u-1", "person", "org-1", Some("  "))).contains("不能是空白"));
    let long = "长".repeat(MAX_NAME_CHARS + 1);
    assert!(errors(&subject("u-1", "person", "org-1", Some(&long))).contains("主体展示名最长"));
    assert!(errors(&subject("u-1", "person", "org-1", Some("名字\n换行"))).contains("控制字符"));
    let mut bad_tenant = subject("u-1", "person", "org-1", None);
    if let Op::SubjectUpsert { tenant_id, .. } = &mut bad_tenant {
        *tenant_id = "has space".into();
    }
    assert!(errors(&bad_tenant).contains("tenant_id 非法"));
    // 非法编号的停用也拦
    let disable = Op::SubjectDisable {
        id: "U 1".to_string(),
    };
    assert!(validate_op(&disable, DisplayColumns::default())
        .join("；")
        .contains("id 非法"));
}

#[tokio::test]
async fn disabling_a_subject_needs_no_reload_and_can_repeat() {
    let registry = registry_pool().await;
    let keys = keys_pool(true, true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-x", "t1", true).await;
    apply_keys(
        &registry,
        &keys,
        &change("c_sub_14", vec![subject("u-x", "person", "org-x", None)]),
        display,
    )
    .await
    .unwrap();

    let disabled = apply_keys(
        &registry,
        &keys,
        &change("c_sub_15", vec![Op::SubjectDisable { id: "u-x".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert!(!disabled.reload_required);
    assert_eq!(
        subject_row_core(&keys, "u-x").await,
        Some(("person".into(), "org-x".into(), false))
    );
    assert_eq!(
        audit_column(&registry, "c_sub_15", "category").await,
        "permission"
    );
    let diff = audit_column(&registry, "c_sub_15", "changes_json").await;
    assert!(diff.contains("\"enabled\":[true,false]"), "{diff}");

    // 停用一个已经停用的：允许，照常记审计
    let again = apply_keys(
        &registry,
        &keys,
        &change("c_sub_16", vec![Op::SubjectDisable { id: "u-x".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(again.ok, "{:?}", again.errors);
    assert_eq!(audit_rows(&registry).await, 3);

    // 恢复启用：同样不用重载
    let restored = apply_keys(
        &registry,
        &keys,
        &change("c_sub_17", vec![subject("u-x", "person", "org-x", None)]),
        display,
    )
    .await
    .unwrap();
    assert!(restored.ok, "{:?}", restored.errors);
    assert!(!restored.reload_required);
    assert_eq!(
        subject_row_core(&keys, "u-x").await,
        Some(("person".into(), "org-x".into(), true))
    );

    // 停用不存在的主体：拒绝
    let missing = apply_keys(
        &registry,
        &keys,
        &change("c_sub_18", vec![Op::SubjectDisable { id: "nope".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert!(missing.errors.iter().any(|e| e.contains("主体不存在")));
}

#[tokio::test]
async fn keys_store_without_the_subject_name_column_allows_the_rest() {
    let registry = registry_pool().await;
    let keys = keys_pool(true, false).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.org_name, "组织有展示名列");
    assert!(!display.subject_name, "主体没有展示名列");
    seed_org(&keys, "org-plain", "t1", true).await;

    let fine = apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_19",
            vec![subject("u-plain", "person", "org-plain", None)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(fine.ok, "{:?}", fine.errors);
    assert_eq!(
        subject_row_core(&keys, "u-plain").await,
        Some(("person".into(), "org-plain".into(), true))
    );

    let blocked = apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_20",
            vec![subject("u-named", "person", "org-plain", Some("起名"))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!blocked.ok);
    let text = blocked.errors.join("；");
    assert!(
        text.contains("身份库的展示用列不全") && text.contains("subjects.name"),
        "{text}"
    );
    assert!(text.contains("主体展示名"), "{text}");
}

#[test]
fn subject_ops_are_keys_store_ops_audited_as_permission() {
    let disable = || Op::SubjectDisable {
        id: "u1".to_string(),
    };
    assert_eq!(store_usage(&change("c", vec![disable()])), (false, true));
    assert_eq!(
        store_usage(&change(
            "c",
            vec![disable(), Op::EndpointDisable { id: "ds-1".into() }],
        )),
        (true, true),
        "同时动两个库的变更要能被认出来"
    );
    assert_eq!(
        category_of(&change("c", vec![subject("u1", "person", "o1", None)])).unwrap(),
        "permission"
    );
    let mut mislabeled = change("c", vec![disable()]);
    mislabeled.kind = Some("config".into());
    assert!(category_of(&mislabeled)
        .unwrap_err()
        .contains("只能是 permission"));
}

/// 预览之后、写入之前，组织可能被停用：事务里要重读，拦下来。
#[tokio::test]
async fn the_transaction_rechecks_the_org() {
    let keys = keys_pool(true, true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-off", "t1", false).await;

    let mut tx = keys.begin().await.unwrap();
    let error = apply_op(
        &mut tx,
        &subject("u-new", "person", "org-off", None),
        display,
        None,
        "",
    )
    .await
    .unwrap_err()
    .to_string();
    assert!(
        error.contains(REJECTED_PREFIX) && error.contains("所属组织已停用"),
        "{error}"
    );
    tx.rollback().await.unwrap();
    assert!(subject_row_core(&keys, "u-new").await.is_none());

    let mut tx = keys.begin().await.unwrap();
    let error = apply_op(
        &mut tx,
        &Op::SubjectDisable {
            id: "nope".to_string(),
        },
        display,
        None,
        "",
    )
    .await
    .unwrap_err()
    .to_string();
    assert!(error.contains("主体不存在"), "{error}");
    tx.rollback().await.unwrap();
}

/// 预览按改动前的状态算，写入在事务里按顺序执行：同一份文档里先停用组织、再在它下面新建主体，
/// 预览通过，事务里第二条被拒、整体回滚。这条走完整的 apply_keys：退出码 2、审计记 rejected、数据原样。
#[tokio::test]
async fn a_rejection_inside_the_transaction_rolls_everything_back() {
    let registry = registry_pool().await;
    let keys = keys_pool(true, true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-tx", "t1", true).await;

    let doc = change(
        "c_sub_21",
        vec![
            Op::OrgDisable {
                id: "org-tx".into(),
            },
            subject("u-tx", "person", "org-tx", None),
        ],
    );
    // 预览：组织此刻还启用，能过
    let (preview, _) = plan_keys(&keys, &doc, display, false).await.unwrap();
    assert!(preview.ok, "{:?}", preview.errors);

    let applied = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(!applied.ok);
    assert_eq!(applied.exit_code, EXIT_INVALID);
    assert!(
        applied.errors.iter().any(|e| e.contains("所属组织已停用")),
        "{:?}",
        applied.errors
    );
    assert_eq!(
        audit_column(&registry, "c_sub_21", "result").await,
        "rejected",
        "占位那一行要如实改成被拒绝，不能停在未完成"
    );
    assert_eq!(count_subjects(&keys).await, 0, "事务回滚，主体不能留下");
    let org_enabled = sqlx::query("SELECT enabled FROM organizations WHERE id = 'org-tx'")
        .fetch_one(&keys)
        .await
        .unwrap()
        .get::<i64, _>("enabled");
    assert_eq!(org_enabled, 1, "事务回滚，组织不能被停用");
}
