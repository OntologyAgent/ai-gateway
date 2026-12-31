use super::*;
use serde_json::json;

/// 登记库里的模型组两张表（与迁移 v8 同形状）。
async fn full_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
        "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER NOT NULL DEFAULT 1, default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT NOT NULL DEFAULT 'priority', sort_order INTEGER)",
        "CREATE TABLE model_group_visibility (model_group_id TEXT NOT NULL, org_id TEXT NOT NULL, PRIMARY KEY (model_group_id, org_id))",
    ] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    pool
}

/// 老库：没有模型组表。
async fn plain_pool() -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite")
}

fn model_group(id: &str) -> Op {
    Op::ModelGroupUpsert {
        id: id.into(),
        display_name: Some("Alpha Display".into()),
        description: Some("Alpha 描述".into()),
        published: true,
        default_context_window: Some(200_000),
        default_max_output_tokens: Some(8_192),
        sort_strategy: "priority".into(),
        sort_order: None,
        visibility_mode: "all".into(),
        visible_orgs: Vec::new(),
    }
}

fn doc(change_id: &str, ops: Vec<Op>) -> ChangeDoc {
    ChangeDoc {
        change_id: change_id.into(),
        actor: "admin".into(),
        reason: "test".into(),
        source_ip: "127.0.0.1".into(),
        ops,
        kind: None,
        affected_orgs: None,
        detail: None,
        outcome: None,
    }
}

fn catalog_display() -> DisplayColumns {
    DisplayColumns {
        model_catalog: true,
        ..DisplayColumns::default()
    }
}

fn errors_of(op: &Op) -> Vec<String> {
    validate_op(op, catalog_display())
}

/// 模型组字段的形状校验：非法排序策略、非法发布模式、默认上下文/输出上限非正都拒绝。
#[test]
fn invalid_model_group_fields_are_rejected() {
    let cases: Vec<(Op, &str)> = vec![
        (
            {
                let mut op = model_group("m-alpha");
                if let Op::ModelGroupUpsert { sort_strategy, .. } = &mut op {
                    *sort_strategy = "random".into();
                }
                op
            },
            "sort_strategy 非法",
        ),
        (
            {
                let mut op = model_group("m-alpha");
                if let Op::ModelGroupUpsert {
                    visibility_mode, ..
                } = &mut op
                {
                    *visibility_mode = "nobody".into();
                }
                op
            },
            "visibility_mode 非法",
        ),
        (
            {
                let mut op = model_group("m-alpha");
                if let Op::ModelGroupUpsert {
                    visibility_mode,
                    visible_orgs,
                    ..
                } = &mut op
                {
                    *visibility_mode = "selected".into();
                    visible_orgs.clear();
                }
                op
            },
            "至少要有一个组织",
        ),
        (
            {
                let mut op = model_group("m-alpha");
                if let Op::ModelGroupUpsert {
                    default_context_window,
                    ..
                } = &mut op
                {
                    *default_context_window = Some(0);
                }
                op
            },
            "default_context_window 必须为正整数",
        ),
        (
            {
                let mut op = model_group("m-alpha");
                if let Op::ModelGroupUpsert {
                    default_max_output_tokens,
                    ..
                } = &mut op
                {
                    *default_max_output_tokens = Some(-1);
                }
                op
            },
            "default_max_output_tokens 必须为正整数",
        ),
        (
            {
                let mut op = model_group("m-alpha");
                if let Op::ModelGroupUpsert { id, .. } = &mut op {
                    *id = "Bad Group".into();
                }
                op
            },
            "模型组名非法",
        ),
        (
            {
                let mut op = model_group("m-alpha");
                if let Op::ModelGroupUpsert { display_name, .. } = &mut op {
                    *display_name = Some("   ".into());
                }
                op
            },
            "模型组展示名不能是空白",
        ),
        (
            {
                let mut op = model_group("m-alpha");
                if let Op::ModelGroupUpsert { description, .. } = &mut op {
                    *description = Some("说明\u{0007}".into());
                }
                op
            },
            "模型组简介里不能有控制字符",
        ),
    ];
    for (op, fragment) in cases {
        let errors = errors_of(&op);
        assert!(
            errors.iter().any(|error| error.contains(fragment)),
            "期望包含「{fragment}」，实际 {errors:?}"
        );
    }
    // 合法形状（含 selected + 组织列表）没有错误。
    let mut valid = model_group("m-alpha");
    if let Op::ModelGroupUpsert {
        visibility_mode,
        visible_orgs,
        sort_strategy,
        sort_order,
        ..
    } = &mut valid
    {
        *visibility_mode = "selected".into();
        *visible_orgs = vec!["org-a".into()];
        *sort_strategy = "alphabetical".into();
        *sort_order = Some(30);
    }
    assert!(errors_of(&valid).is_empty());
}

/// 老库没有模型组表：校验拦下并指名缺什么。
#[tokio::test]
async fn model_group_upsert_without_tables_is_rejected() {
    let pool = plain_pool().await;
    let planned = plan(&pool, &doc("c_mg_0", vec![model_group("m-alpha")]))
        .await
        .unwrap();
    assert!(!planned.ok);
    let errors = planned.errors.join("；");
    assert!(errors.contains("缺少模型组表"), "{errors}");
    assert!(errors.contains("model_groups"), "{errors}");
}

/// 预览不落库；应用后全部字段与发布矩阵落库，报告带前后差异且要求重载。
#[tokio::test]
async fn model_group_upsert_lands_fields_and_visibility_matrix() {
    let pool = full_pool().await;
    let mut op = model_group("m-alpha");
    if let Op::ModelGroupUpsert {
        sort_strategy,
        sort_order,
        visibility_mode,
        visible_orgs,
        ..
    } = &mut op
    {
        *sort_strategy = "alphabetical".into();
        *sort_order = Some(5);
        *visibility_mode = "selected".into();
        *visible_orgs = vec!["org-b".into(), "org-a".into()];
    }
    let change = doc("c_mg_1", vec![op]);

    let planned = plan(&pool, &change).await.unwrap();
    assert!(planned.ok, "{:?}", planned.errors);
    assert!(planned.reload_required, "模型组变更要重载");
    assert!(planned.changes[0].before.is_none());
    assert_eq!(
        planned.changes[0].after.as_ref().unwrap()["sort_strategy"],
        json!("alphabetical")
    );
    // 预览不写库。
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM model_groups")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(count, 0);

    let applied = apply(&pool, &change).await.unwrap();
    assert!(applied.ok, "{:?}", applied.errors);
    assert_eq!(applied.exit_code, EXIT_OK);
    assert!(applied.reload_required);
    let after = applied.changes[0].after.as_ref().unwrap();
    assert_eq!(after["display_name"], json!("Alpha Display"));
    assert_eq!(after["description"], json!("Alpha 描述"));
    assert_eq!(after["published"], json!(true));
    assert_eq!(after["default_context_window"], json!(200000));
    assert_eq!(after["default_max_output_tokens"], json!(8192));
    assert_eq!(after["sort_strategy"], json!("alphabetical"));
    assert_eq!(after["sort_order"], json!(5));
    assert_eq!(after["visibility_mode"], json!("selected"));
    assert_eq!(
        after["visible_orgs"],
        json!(["org-a", "org-b"]),
        "去重排序后落库"
    );

    let row = sqlx::query(
        "SELECT display_name, description, published, default_context_window, default_max_output_tokens, sort_strategy, sort_order FROM model_groups WHERE id = 'm-alpha'",
    )
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(
        row.get::<Option<String>, _>("display_name").as_deref(),
        Some("Alpha Display")
    );
    assert_eq!(
        row.get::<Option<String>, _>("description").as_deref(),
        Some("Alpha 描述")
    );
    assert_eq!(row.get::<i64, _>("published"), 1);
    assert_eq!(
        row.get::<Option<i64>, _>("default_context_window"),
        Some(200_000)
    );
    assert_eq!(
        row.get::<Option<i64>, _>("default_max_output_tokens"),
        Some(8_192)
    );
    assert_eq!(row.get::<String, _>("sort_strategy"), "alphabetical");
    assert_eq!(row.get::<Option<i64>, _>("sort_order"), Some(5));
    let visible: Vec<String> = sqlx::query_scalar(
        "SELECT org_id FROM model_group_visibility WHERE model_group_id = 'm-alpha' ORDER BY org_id",
    )
    .fetch_all(&pool)
    .await
    .unwrap();
    assert_eq!(visible, vec!["org-a".to_string(), "org-b".to_string()]);

    // 再次修改：可见性改回 all 清空矩阵，其他字段改前值出现在报告里。
    let mut next = model_group("m-alpha");
    if let Op::ModelGroupUpsert {
        published,
        sort_order,
        display_name,
        description,
        default_context_window,
        default_max_output_tokens,
        sort_strategy,
        visibility_mode,
        visible_orgs,
        ..
    } = &mut next
    {
        *published = false;
        *sort_order = Some(10);
        *display_name = Some("Alpha 2".into());
        *description = None;
        *default_context_window = None;
        *default_max_output_tokens = Some(4096);
        *sort_strategy = "priority".into();
        *visibility_mode = "all".into();
        *visible_orgs = vec!["org-a".into()];
    }
    let second = doc("c_mg_2", vec![next]);
    let planned = plan(&pool, &second).await.unwrap();
    assert!(planned.ok, "{:?}", planned.errors);
    assert!(planned.reload_required);
    let before = planned.changes[0].before.as_ref().unwrap();
    assert_eq!(before["sort_order"], json!(5));
    assert_eq!(before["visibility_mode"], json!("selected"));
    assert_eq!(before["visible_orgs"], json!(["org-a", "org-b"]));
    let applied = apply(&pool, &second).await.unwrap();
    assert!(applied.ok, "{:?}", applied.errors);
    let visible_left: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM model_group_visibility WHERE model_group_id = 'm-alpha'",
    )
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(visible_left, 0, "visibility_mode=all 不应保留名单行");
    let published: i64 =
        sqlx::query_scalar("SELECT published FROM model_groups WHERE id = 'm-alpha'")
            .fetch_one(&pool)
            .await
            .unwrap();
    assert_eq!(published, 0);
}

/// 只改 sort_order 也必须重载：模型组在网关快照里，不能被当成「只动展示列」。
#[tokio::test]
async fn changing_only_model_group_sort_order_requires_a_reload() {
    let pool = full_pool().await;
    let mut created = model_group("m-alpha");
    if let Op::ModelGroupUpsert { sort_order, .. } = &mut created {
        *sort_order = Some(1);
    }
    assert!(
        apply(&pool, &doc("c_mg_3", vec![created]))
            .await
            .unwrap()
            .ok
    );

    let mut moved = model_group("m-alpha");
    if let Op::ModelGroupUpsert { sort_order, .. } = &mut moved {
        *sort_order = Some(2);
    }
    let planned = plan(&pool, &doc("c_mg_4", vec![moved.clone()]))
        .await
        .unwrap();
    assert!(planned.ok, "{:?}", planned.errors);
    assert!(planned.reload_required, "只改模型组 sort_order 也要重载");
    assert_eq!(
        planned.changes[0].before.as_ref().unwrap()["sort_order"],
        json!(1)
    );
    assert_eq!(
        planned.changes[0].after.as_ref().unwrap()["sort_order"],
        json!(2)
    );
    assert!(
        apply(&pool, &doc("c_mg_4", vec![moved]))
            .await
            .unwrap()
            .reload_required
    );

    // 只改展示名同样要重载。
    let mut renamed = model_group("m-alpha");
    if let Op::ModelGroupUpsert {
        display_name,
        sort_order,
        ..
    } = &mut renamed
    {
        *display_name = Some("Alpha Renamed".into());
        *sort_order = Some(2);
    }
    assert!(
        plan(&pool, &doc("c_mg_5", vec![renamed]))
            .await
            .unwrap()
            .reload_required
    );
}

/// 非模型组操作（例如配额）在 snapshot_view 里不映射成接入方/接入点列，一律要求重载。
#[test]
fn snapshot_view_only_maps_provider_and_endpoint_rows() {
    let row = json!({"id": "m-alpha", "sort_order": 1});
    assert!(snapshot_view("model_group.upsert", Some(&row)).is_none());
    assert!(snapshot_view("quota.upsert", Some(&row)).is_none());
    let provider = json!({
        "id": "p1", "name": "P", "credential_ref": "KEY", "enabled": true, "sort_order": 1
    });
    let view = snapshot_view("provider.upsert", Some(&provider)).expect("provider 行有快照视图");
    assert!(
        view.get("sort_order").is_none(),
        "接入方 sort_order 不进网关快照"
    );
}
