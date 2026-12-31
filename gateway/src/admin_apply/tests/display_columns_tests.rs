use super::*;
use serde_json::json;

/// 建表脚本的完整形状：核心列加展示用列。
async fn full_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, logo TEXT, logo_color TEXT, type TEXT DEFAULT 'custom', website TEXT, api_key_url TEXT, sort_order INTEGER, credential_mode TEXT DEFAULT 'stored', credential_ciphertext TEXT, credential_fingerprint TEXT, credential_hint TEXT)",
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT, effort_default TEXT)",
        ] {
            sqlx::query(ddl).execute(&pool).await.unwrap();
        }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled, logo, logo_color) VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'whale','#4d6bfe')")
            .execute(&pool)
            .await
            .unwrap();
    pool
}

/// 老库：只有核心列，没有展示用列。
async fn plain_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
        ] {
            sqlx::query(ddl).execute(&pool).await.unwrap();
        }
    sqlx::query("INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1)")
        .execute(&pool)
        .await
        .unwrap();
    pool
}

fn owned(items: &[&str]) -> Vec<String> {
    items.iter().map(|item| item.to_string()).collect()
}

fn provider(logo: Option<&str>, logo_color: Option<&str>) -> Op {
    Op::ProviderUpsert {
        id: "deepseek".into(),
        name: "DeepSeek".into(),
        credential_ref: "DEEPSEEK_API_KEY".into(),
        enabled: true,
        logo: logo.map(Into::into),
        logo_color: logo_color.map(Into::into),
        provider_type: None,
        website: None,
        api_key_url: None,
        sort_order: None,
    }
}

fn endpoint(id: &str, priority: i64) -> Op {
    Op::EndpointUpsert {
        id: id.into(),
        provider_id: "deepseek".into(),
        model_name: "m".into(),
        native_format: "anthropic_messages".into(),
        upstream_model: "m".into(),
        base_url: "https://api.example.com".into(),
        model_kind: "chat".into(),
        priority,
        enabled: true,
        model_version: None,
        context_window: None,
        max_output_tokens: None,
        input_modalities: None,
        effort_levels: None,
        effort_default: None,
        mcp_bridge_enabled: None,
    }
}

/// 给接入点操作补上三项模型元数据。
fn with_metadata(
    mut op: Op,
    modalities: Option<&[&str]>,
    levels: Option<&[&str]>,
    default: Option<&str>,
) -> Op {
    if let Op::EndpointUpsert {
        input_modalities,
        effort_levels,
        effort_default,
        ..
    } = &mut op
    {
        *input_modalities = modalities.map(owned);
        *effort_levels = levels.map(owned);
        *effort_default = default.map(Into::into);
    }
    op
}

fn change(change_id: &str, ops: Vec<Op>) -> ChangeDoc {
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

async fn text(pool: &SqlitePool, sql: &str, column: &str) -> Option<String> {
    let row = sqlx::query(sqlx::AssertSqlSafe(sql))
        .fetch_one(pool)
        .await
        .unwrap();
    row.try_get::<Option<String>, _>(column).ok().flatten()
}

/// 目录列（M2.1）：类型、官网、取 key 链接、排序落到各自列，且出现在差异里。
#[tokio::test]
async fn provider_catalog_fields_land_in_their_columns() {
    let pool = full_pool().await;
    let mut op = provider(None, None);
    if let Op::ProviderUpsert {
        provider_type,
        website,
        api_key_url,
        sort_order,
        ..
    } = &mut op
    {
        *provider_type = Some("deepseek".into());
        *website = Some("https://www.deepseek.com".into());
        *api_key_url = Some("https://platform.deepseek.com/api_keys".into());
        *sort_order = Some(30);
    }
    let applied = apply(&pool, &change("c_catalog_1", vec![op]))
        .await
        .unwrap();
    assert!(applied.ok, "{:?}", applied.errors);

    let sql = "SELECT type, website, api_key_url FROM providers WHERE id = 'deepseek'";
    assert_eq!(text(&pool, sql, "type").await.as_deref(), Some("deepseek"));
    assert_eq!(
        text(&pool, sql, "website").await.as_deref(),
        Some("https://www.deepseek.com")
    );
    assert_eq!(
        text(&pool, sql, "api_key_url").await.as_deref(),
        Some("https://platform.deepseek.com/api_keys")
    );
    let sort: Option<i64> =
        sqlx::query_scalar("SELECT sort_order FROM providers WHERE id = 'deepseek'")
            .fetch_one(&pool)
            .await
            .unwrap();
    assert_eq!(sort, Some(30));
}

/// 老库没有目录列：想写就被拦下，并指名缺的是哪几列。
#[tokio::test]
async fn catalog_write_without_columns_is_rejected() {
    let pool = plain_pool().await;
    let mut op = provider(None, None);
    if let Op::ProviderUpsert { provider_type, .. } = &mut op {
        *provider_type = Some("deepseek".into());
    }
    let planned = apply(&pool, &change("c_catalog_2", vec![op]))
        .await
        .unwrap();
    assert!(!planned.ok, "缺列时不能写成功");
    let errors = planned.errors.join("；");
    assert!(errors.contains("接入方目录"), "{errors}");
    assert!(errors.contains("type"), "{errors}");
}

/// 写入密钥：库里只有密文，报告与审计只出现掩码与指纹。
#[tokio::test]
async fn provider_secret_is_sealed_and_never_reaches_audit() {
    let key_text = "ab".repeat(32);
    let pool = full_pool().await;
    let plain = "sk-live-abcdefghijklmnop";
    let applied = apply_with_secret(
        &pool,
        &change(
            "c_secret_1",
            vec![Op::ProviderSetSecret {
                id: "deepseek".into(),
                secret: plain.into(),
            }],
        ),
        &|| crate::secret_box::SecretBox::from_key_text(&key_text),
    )
    .await
    .unwrap();
    assert!(applied.ok, "{:?}", applied.errors);

    let ciphertext: Option<String> =
        sqlx::query_scalar("SELECT credential_ciphertext FROM providers WHERE id = 'deepseek'")
            .fetch_one(&pool)
            .await
            .unwrap();
    let ciphertext = ciphertext.expect("密文要写上");
    assert_ne!(ciphertext, plain);
    let keys = crate::secret_box::SecretBox::from_key_text(&key_text).expect("钥匙");
    assert_eq!(keys.open(&ciphertext).expect("解回"), plain);

    let hint: Option<String> =
        sqlx::query_scalar("SELECT credential_hint FROM providers WHERE id = 'deepseek'")
            .fetch_one(&pool)
            .await
            .unwrap();
    assert_eq!(hint.as_deref(), Some("sk-l…mnop"));

    // 审计的 ops_json 里不该出现明文，也不该出现 secret 字段。
    let ops_json: String =
        sqlx::query_scalar("SELECT ops_json FROM admin_changes WHERE change_id = 'c_secret_1'")
            .fetch_one(&pool)
            .await
            .unwrap();
    assert!(!ops_json.contains(plain), "{ops_json}");
    assert!(!ops_json.contains("\"secret\""), "{ops_json}");
}

/// 密钥形状不对：拒绝，且报错里不回显密钥。
#[tokio::test]
async fn provider_secret_shape_is_checked() {
    let pool = full_pool().await;
    let planned = apply(
        &pool,
        &change(
            "c_secret_2",
            vec![Op::ProviderSetSecret {
                id: "deepseek".into(),
                secret: "short".into(),
            }],
        ),
    )
    .await
    .unwrap();
    assert!(!planned.ok);
    let errors = planned.errors.join("；");
    assert!(errors.contains("至少 8"), "{errors}");
    assert!(!errors.contains("short"), "报错不该回显密钥：{errors}");
}

#[tokio::test]
async fn display_fields_land_in_their_columns() {
    let pool = full_pool().await;
    assert_eq!(
        DisplayColumns::detect(&pool).await,
        DisplayColumns {
            provider: true,
            provider_catalog: true,
            provider_credentials: true,
            endpoint: true,
            endpoint_bridge: false,
            mcp_credentials: false,
            // 登记库里探测不到身份库的列
            org_name: false,
            org_cost_center: false,
            org_contact: false,
            org_models: false,
            dictionary: false,
            users: false,
            org_memberships: false,
            teams: false,
            team_memberships: false,
            projects: false,
            team_models: false,
            project_models: false,
            agents: false,
            agent_manage: false,
            key: KeyColumns::default(),
            settings: false,
            model_catalog: false,
            quota_policies: false,
        }
    );

    let applied = apply(
        &pool,
        &change(
            "c_display_1",
            vec![
                provider(Some("bolt"), Some("#4D6BFE")),
                with_metadata(
                    endpoint("ds-1", 100),
                    Some(&["text", "image"]),
                    Some(&["low", "high", "max"]),
                    Some("high"),
                ),
            ],
        ),
    )
    .await
    .unwrap();
    assert!(applied.ok, "{:?}", applied.errors);

    let by_provider = "SELECT logo, logo_color FROM providers WHERE id = 'deepseek'";
    assert_eq!(
        text(&pool, by_provider, "logo").await.as_deref(),
        Some("bolt")
    );
    assert_eq!(
        text(&pool, by_provider, "logo_color").await.as_deref(),
        Some("#4D6BFE")
    );
    let by_endpoint =
        "SELECT input_modalities, effort_levels, effort_default FROM endpoints WHERE id = 'ds-1'";
    assert_eq!(
        text(&pool, by_endpoint, "input_modalities")
            .await
            .as_deref(),
        Some(json_text(&owned(&["text", "image"])).as_str())
    );
    assert_eq!(
        text(&pool, by_endpoint, "effort_levels").await.as_deref(),
        Some(json_text(&owned(&["low", "high", "max"])).as_str())
    );
    assert_eq!(
        text(&pool, by_endpoint, "effort_default").await.as_deref(),
        Some("high")
    );

    // 审计里记关键字段的差异：图标 whale → bolt，模态是新增
    let audit = text(
        &pool,
        "SELECT changes_json FROM admin_changes WHERE change_id = 'c_display_1'",
        "changes_json",
    )
    .await
    .unwrap();
    let recorded: serde_json::Value = serde_json::from_str(&audit).unwrap();
    assert_eq!(recorded[0]["diff"]["logo"], json!(["whale", "bolt"]));
    assert_eq!(
        recorded[1]["diff"]["input_modalities"],
        json!([null, ["text", "image"]])
    );
}

#[tokio::test]
async fn display_only_changes_do_not_require_a_reload() {
    let pool = full_pool().await;
    let created = apply(&pool, &change("c_display_2", vec![endpoint("ds-1", 100)]))
        .await
        .unwrap();
    assert!(created.reload_required, "新建接入点要重载");

    let icon_only = change("c_display_3", vec![provider(Some("bolt"), None)]);
    let planned = plan(&pool, &icon_only).await.unwrap();
    assert!(planned.ok, "{:?}", planned.errors);
    assert!(!planned.reload_required, "只换图标不动网关快照");
    assert!(!apply(&pool, &icon_only).await.unwrap().reload_required);

    let metadata_only = change(
        "c_display_4",
        vec![with_metadata(
            endpoint("ds-1", 100),
            Some(&["text", "image"]),
            None,
            None,
        )],
    );
    assert!(
        !plan(&pool, &metadata_only).await.unwrap().reload_required,
        "只登记多模态不动网关快照"
    );

    let routing = change("c_display_5", vec![endpoint("ds-1", 90)]);
    assert!(
        plan(&pool, &routing).await.unwrap().reload_required,
        "改优先级要重载"
    );
}

#[tokio::test]
async fn a_full_row_upsert_clears_display_fields_it_does_not_carry() {
    let pool = full_pool().await;
    for (id, op) in [
        ("c_display_6", endpoint("ds-1", 100)),
        (
            "c_display_7",
            with_metadata(
                endpoint("ds-1", 100),
                Some(&["text", "image"]),
                Some(&["high"]),
                Some("high"),
            ),
        ),
    ] {
        apply(&pool, &change(id, vec![op])).await.unwrap();
    }

    // 漏带的按整行替换处理——清空，预览的差异里看得到，也不要求重载
    let cleared = plan(&pool, &change("c_display_8", vec![endpoint("ds-1", 100)]))
        .await
        .unwrap();
    let after = cleared.changes[0].after.as_ref().unwrap();
    assert_eq!(after["input_modalities"], serde_json::Value::Null);
    assert_eq!(
        after["effort_default"],
        serde_json::Value::Null,
        "漏带的展示字段在预览里就是空"
    );
    assert!(!cleared.reload_required);
    apply(&pool, &change("c_display_8", vec![endpoint("ds-1", 100)]))
        .await
        .unwrap();
    let by_endpoint = "SELECT input_modalities, effort_default FROM endpoints WHERE id = 'ds-1'";
    assert!(text(&pool, by_endpoint, "input_modalities").await.is_none());
    assert!(text(&pool, by_endpoint, "effort_default").await.is_none());
}

#[tokio::test]
async fn a_registry_without_display_columns_keeps_working_for_everything_else() {
    let pool = plain_pool().await;
    assert_eq!(
        DisplayColumns::detect(&pool).await,
        DisplayColumns::default()
    );

    // 不碰展示字段的变更照常落库
    let fine = apply(
        &pool,
        &change(
            "c_display_9",
            vec![provider(None, None), endpoint("ds-1", 100)],
        ),
    )
    .await
    .unwrap();
    assert!(fine.ok, "{:?}", fine.errors);

    // 想写展示字段：拒绝，并指名缺哪几列
    let blocked = apply(
        &pool,
        &change("c_display_10", vec![provider(Some("bolt"), None)]),
    )
    .await
    .unwrap();
    assert!(!blocked.ok);
    let text = blocked.errors.join("；");
    assert!(
        text.contains("providers.logo、providers.logo_color"),
        "{text}"
    );
    assert!(text.contains("图标与品牌色"), "{text}");

    let blocked = apply(
        &pool,
        &change(
            "c_display_11",
            vec![with_metadata(
                endpoint("ds-1", 100),
                Some(&["text"]),
                None,
                None,
            )],
        ),
    )
    .await
    .unwrap();
    assert!(!blocked.ok);
    let text = blocked.errors.join("；");
    assert!(
        text.contains(
            "endpoints.input_modalities、endpoints.effort_levels、endpoints.effort_default"
        ),
        "{text}"
    );
    assert!(text.contains("多模态能力与思考档位"), "{text}");
}

#[test]
fn display_values_are_shape_checked() {
    let full = DisplayColumns {
        provider: true,
        provider_catalog: true,
        provider_credentials: true,
        endpoint: true,
        endpoint_bridge: false,
        mcp_credentials: false,
        org_name: false,
        org_cost_center: false,
        org_contact: false,
        org_models: false,
        dictionary: false,
        users: false,
        org_memberships: false,
        teams: false,
        team_memberships: false,
        projects: false,
        team_models: false,
        project_models: false,
        agents: false,
        agent_manage: false,
        key: KeyColumns::default(),
        settings: false,
        model_catalog: false,
        quota_policies: false,
    };
    let errors = |op: &Op| validate_op(op, full).join("；");

    assert!(errors(&provider(Some("bolt"), Some("#4d6bfe"))).is_empty());
    assert!(errors(&provider(Some("Deep Seek"), None)).contains("logo 是图标名"));
    assert!(
        errors(&provider(Some("https://cdn.example.com/a.png"), None)).contains("logo 是图标名")
    );
    assert!(errors(&provider(None, Some("red"))).contains("#RRGGBB"));
    assert!(errors(&provider(None, Some("url(javascript:alert(1))"))).contains("#RRGGBB"));
    assert!(errors(&provider(None, Some("#4D6BFE12"))).contains("#RRGGBB"));
    assert!(errors(&provider(None, Some("#ZZZZZZ"))).contains("#RRGGBB"));

    let no_text = with_metadata(endpoint("ds-1", 100), Some(&["image"]), None, None);
    assert!(errors(&no_text).contains("必须包含 text"));
    let unknown = with_metadata(
        endpoint("ds-1", 100),
        Some(&["text", "hologram"]),
        None,
        None,
    );
    assert!(errors(&unknown).contains("不认识的值：hologram"));
    let duplicated = with_metadata(
        endpoint("ds-1", 100),
        Some(&["text", "image", "image"]),
        None,
        None,
    );
    assert!(errors(&duplicated).contains("有重复项"));

    let bad_level = with_metadata(endpoint("ds-1", 100), None, Some(&["High"]), None);
    assert!(errors(&bad_level).contains("不认识的值：High"));
    let outside = with_metadata(
        endpoint("ds-1", 100),
        None,
        Some(&["low", "high"]),
        Some("max"),
    );
    assert!(errors(&outside).contains("必须是 effort_levels 里的一个"));
    let no_levels = with_metadata(endpoint("ds-1", 100), None, Some(&[]), Some("high"));
    assert!(errors(&no_levels).contains("就不能再设 effort_default"));

    // 只给默认档、不给档位清单：拒绝——默认档必须是档位之一，口径和「清单为空」一致
    assert!(errors(&with_metadata(
        endpoint("ds-1", 100),
        None,
        None,
        Some("high"),
    ))
    .contains("同时给 effort_levels"));
    // 登记过、这个模型不提供档位：允许
    assert!(errors(&with_metadata(endpoint("ds-1", 100), None, Some(&[]), None)).is_empty());
}

#[test]
fn only_display_only_changes_spare_the_reload() {
    let endpoint_before = json!({
        "id": "ds-1", "provider_id": "deepseek", "model_name": "m",
        "native_format": "anthropic_messages", "upstream_model": "m",
        "base_url": "https://a.com", "model_kind": "chat", "priority": 100,
        "enabled": true, "context_window": null, "max_output_tokens": null,
        "input_modalities": ["text"]
    });
    let needs = |before, after| {
        !touches_only_display_columns(&Change {
            op: "endpoint.upsert".into(),
            id: "ds-1".into(),
            secret: None,
            before,
            after,
        })
    };
    // 只改展示字段：免重载
    let mut display_only = endpoint_before.clone();
    display_only["input_modalities"] = json!(["text", "image"]);
    assert!(!needs(Some(endpoint_before.clone()), Some(display_only)));
    // 改了网关会读的字段：要
    let mut routing = endpoint_before.clone();
    routing["priority"] = json!(90);
    assert!(needs(Some(endpoint_before.clone()), Some(routing)));
    // 一个字段都没改：也要——这是「落库成功、重载失败」之后的原样重试
    assert!(needs(
        Some(endpoint_before.clone()),
        Some(endpoint_before.clone())
    ));
    // 停用一律要，包括停用一个已经停用的
    let mut off = endpoint_before.clone();
    off["enabled"] = json!(false);
    assert!(needs(Some(off.clone()), None));
    // 两头都停用时改字段：网关不加载它，多重载一次无害，规则保持简单
    let mut off_moved = off.clone();
    off_moved["priority"] = json!(1);
    assert!(needs(Some(off), Some(off_moved)));
    // 两头都停用时只改展示字段：也要——看不出网关那边是不是还留着旧状态
    //（上次停用落库后重载失败时，网关还开着它）
    let mut off_before = endpoint_before.clone();
    off_before["enabled"] = json!(false);
    let mut off_recolored = off_before.clone();
    off_recolored["input_modalities"] = json!(["text", "image"]);
    assert!(needs(Some(off_before), Some(off_recolored)));

    let provider_before = json!({
        "id": "deepseek", "name": "DeepSeek", "credential_ref": "DEEPSEEK_API_KEY",
        "enabled": true, "logo": "whale"
    });
    let provider_needs = |before, after| {
        !touches_only_display_columns(&Change {
            op: "provider.upsert".into(),
            id: "deepseek".into(),
            secret: None,
            before,
            after,
        })
    };
    let mut recolored = provider_before.clone();
    recolored["logo"] = json!("bolt");
    assert!(!provider_needs(
        Some(provider_before.clone()),
        Some(recolored)
    ));
    let mut renamed = provider_before.clone();
    renamed["name"] = json!("DeepSeek 备用");
    assert!(provider_needs(Some(provider_before.clone()), Some(renamed)));
    // 只把展示字段清空，也算只动了展示字段
    let mut cleared = provider_before.clone();
    cleared["logo"] = serde_json::Value::Null;
    assert!(!provider_needs(
        Some(provider_before.clone()),
        Some(cleared)
    ));
    // 接入方目录列（类型 / 官网 / 取 key 链接 / 排序）数据面不读，只改它们也免重载
    let mut catalog = provider_before.clone();
    catalog["website"] = json!("https://platform.deepseek.com");
    catalog["sort_order"] = json!(3);
    assert!(!provider_needs(
        Some(provider_before.clone()),
        Some(catalog)
    ));
    assert!(touches_only_display_columns(&Change {
        op: "provider.upsert".into(),
        id: "deepseek".into(),
        secret: None,
        before: Some(provider_before.clone()),
        after: Some({
            let mut moved = provider_before.clone();
            moved["type"] = json!("custom");
            moved
        }),
    }));
}

/// #196 AC-1：接入方图标与品牌色写入对应列并进入审计差异，只改这两项免重载，不碰线路与密钥列。
#[tokio::test]
async fn provider_logo_and_color_save_audit_and_skip_reload_without_touching_routing() {
    let pool = full_pool().await;
    sqlx::query(
        "INSERT INTO endpoints VALUES ('ds-1','deepseek','m','anthropic_messages','m','https://api.example.com','chat',100,1,NULL,NULL,NULL,NULL,NULL,NULL)",
    )
    .execute(&pool)
    .await
    .unwrap();
    sqlx::query("UPDATE providers SET credential_hint='sk-l…mnop', credential_fingerprint='fp-1' WHERE id='deepseek'")
        .execute(&pool)
        .await
        .unwrap();

    let planned = plan(
        &pool,
        &change(
            "c_196_plan",
            vec![provider(Some("sparkles"), Some("#1F5FA8"))],
        ),
    )
    .await
    .unwrap();
    assert!(planned.ok, "{:?}", planned.errors);
    assert!(!planned.reload_required, "只改接入方图标与品牌色不要求重载");
    let first = &planned.changes[0];
    assert_eq!(first.before.as_ref().unwrap()["logo"], json!("whale"));
    assert_eq!(first.after.as_ref().unwrap()["logo"], json!("sparkles"));
    assert_eq!(
        first.after.as_ref().unwrap()["logo_color"],
        json!("#1F5FA8")
    );
    let row = "SELECT logo, logo_color FROM providers WHERE id = 'deepseek'";
    assert_eq!(
        text(&pool, row, "logo").await.as_deref(),
        Some("whale"),
        "预览计划不写库"
    );

    let applied = apply(
        &pool,
        &change(
            "c_196_apply",
            vec![provider(Some("sparkles"), Some("#1F5FA8"))],
        ),
    )
    .await
    .unwrap();
    assert!(applied.ok, "{:?}", applied.errors);
    assert!(!applied.reload_required);
    assert_eq!(text(&pool, row, "logo").await.as_deref(), Some("sparkles"));
    assert_eq!(
        text(&pool, row, "logo_color").await.as_deref(),
        Some("#1F5FA8")
    );

    let audit = text(
        &pool,
        "SELECT changes_json FROM admin_changes WHERE change_id = 'c_196_apply'",
        "changes_json",
    )
    .await
    .unwrap();
    let recorded: serde_json::Value = serde_json::from_str(&audit).unwrap();
    assert_eq!(recorded[0]["diff"]["logo"], json!(["whale", "sparkles"]));
    assert_eq!(
        recorded[0]["diff"]["logo_color"],
        json!(["#4d6bfe", "#1F5FA8"]),
        "审计记录图标与品牌色两项差异"
    );

    let endpoint_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM endpoints")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(endpoint_count, 1, "改展示字段不增删线路");
    let priority: i64 = sqlx::query_scalar("SELECT priority FROM endpoints WHERE id = 'ds-1'")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(priority, 100, "改展示字段不改选路优先级");
    assert_eq!(
        text(
            &pool,
            "SELECT credential_hint FROM providers WHERE id = 'deepseek'",
            "credential_hint"
        )
        .await
        .as_deref(),
        Some("sk-l…mnop"),
        "改展示字段不碰密钥列"
    );

    let mut renamed = provider(Some("sparkles"), Some("#1F5FA8"));
    if let Op::ProviderUpsert { name, .. } = &mut renamed {
        *name = "DeepSeek 新名".into();
    }
    let needs = plan(&pool, &change("c_196_rename", vec![renamed]))
        .await
        .unwrap();
    assert!(needs.ok, "{:?}", needs.errors);
    assert!(
        needs.reload_required,
        "改展示名等网关会读的字段仍然要求重载"
    );
}

/// #196 AC-2：清空图标与品牌色写 NULL、不残留旧值，审计记清空前值，且免重载。
#[tokio::test]
async fn provider_logo_and_color_clear_writes_null_and_audit_records_cleared() {
    let pool = full_pool().await;
    let planned = plan(
        &pool,
        &change("c_196_clear_plan", vec![provider(None, None)]),
    )
    .await
    .unwrap();
    assert!(planned.ok, "{:?}", planned.errors);
    assert!(!planned.reload_required, "清空展示字段只动展示列");
    assert_eq!(
        planned.changes[0].after.as_ref().unwrap()["logo"],
        serde_json::Value::Null
    );
    assert_eq!(
        planned.changes[0].after.as_ref().unwrap()["logo_color"],
        serde_json::Value::Null
    );

    let applied = apply(
        &pool,
        &change("c_196_clear_apply", vec![provider(None, None)]),
    )
    .await
    .unwrap();
    assert!(applied.ok, "{:?}", applied.errors);
    assert!(!applied.reload_required);
    let row = "SELECT logo, logo_color FROM providers WHERE id = 'deepseek'";
    assert!(
        text(&pool, row, "logo").await.is_none(),
        "清空图标写 NULL，不残留旧值"
    );
    assert!(
        text(&pool, row, "logo_color").await.is_none(),
        "清空品牌色写 NULL，不残留旧值"
    );

    let audit = text(
        &pool,
        "SELECT changes_json FROM admin_changes WHERE change_id = 'c_196_clear_apply'",
        "changes_json",
    )
    .await
    .unwrap();
    let recorded: serde_json::Value = serde_json::from_str(&audit).unwrap();
    assert_eq!(recorded[0]["diff"]["logo"], json!(["whale", null]));
    assert_eq!(recorded[0]["diff"]["logo_color"], json!(["#4d6bfe", null]));
}

/// #196 AC-1：非法图标名与品牌色被校验/应用拒绝并指出字段，库内原值不变。
#[tokio::test]
async fn provider_logo_and_color_invalid_values_are_rejected_without_write() {
    let pool = full_pool().await;
    let display = DisplayColumns::detect(&pool).await;
    let errors = |op: &Op| validate_op(op, display).join("；");
    for (op, needle) in [
        (
            provider(Some("https://cdn.example.com/a.png"), None),
            "logo 是图标名",
        ),
        (provider(Some("Sparkles"), Some("#4d6bfe")), "logo 是图标名"),
        (provider(None, Some("red")), "#RRGGBB"),
        (provider(None, Some("url(javascript:alert(1))")), "#RRGGBB"),
        (provider(None, Some("#4D6BFE12")), "#RRGGBB"),
    ] {
        let message = errors(&op);
        assert!(message.contains(needle), "{message}");
    }

    let rejected = apply(
        &pool,
        &change("c_196_bad", vec![provider(Some("Bad Logo"), Some("red"))]),
    )
    .await
    .unwrap();
    assert!(!rejected.ok, "非法图标名/品牌色不能落库");
    let rejection = rejected.errors.join("；");
    assert!(rejection.contains("logo 是图标名"), "{rejection}");
    assert!(rejection.contains("#RRGGBB"), "{rejection}");

    let row = "SELECT logo, logo_color FROM providers WHERE id = 'deepseek'";
    assert_eq!(
        text(&pool, row, "logo").await.as_deref(),
        Some("whale"),
        "非法输入被拒后原图标不变"
    );
    assert_eq!(
        text(&pool, row, "logo_color").await.as_deref(),
        Some("#4d6bfe"),
        "非法输入被拒后原品牌色不变"
    );
}

/// AC-1/AC-2 网关第二道校验：重复模态/档位、档位上限与正整数都按字段拒绝，不静默去重。
#[tokio::test]
async fn display_values_reject_duplicates_limits_and_non_positive_integers() {
    let pool = full_pool().await;
    let display = DisplayColumns::detect(&pool).await;
    let errors = |op: &Op| validate_op(op, display).join("；");

    let duplicates = with_metadata(
        endpoint("ds-1", 100),
        Some(&["text", "image", "image"]),
        None,
        None,
    );
    let message = errors(&duplicates);
    assert!(message.contains("input_modalities 有重复项"), "{message}");

    let duplicate_levels = with_metadata(
        endpoint("ds-1", 100),
        None,
        Some(&["low", "high", "low"]),
        None,
    );
    let message = errors(&duplicate_levels);
    assert!(message.contains("effort_levels 有重复项"), "{message}");

    let mut too_many = with_metadata(endpoint("ds-1", 100), None, Some(&["low"]), None);
    if let Op::EndpointUpsert { effort_levels, .. } = &mut too_many {
        *effort_levels = Some((0..17).map(|index| format!("l{index}")).collect());
    }
    let message = errors(&too_many);
    assert!(
        message.contains("effort_levels 最多 16 项：17"),
        "{message}"
    );

    let bad_default = with_metadata(
        endpoint("ds-1", 100),
        None,
        Some(&["low", "high"]),
        Some("High"),
    );
    let message = errors(&bad_default);
    assert!(message.contains("effort_default 非法"), "{message}");

    let mut zero_context = endpoint("ds-1", 100);
    if let Op::EndpointUpsert { context_window, .. } = &mut zero_context {
        *context_window = Some(0);
    }
    assert!(errors(&zero_context).contains("context_window 必须为正整数：0"));

    let mut negative_max = endpoint("ds-1", 100);
    if let Op::EndpointUpsert {
        max_output_tokens, ..
    } = &mut negative_max
    {
        *max_output_tokens = Some(-1);
    }
    assert!(errors(&negative_max).contains("max_output_tokens 必须为正整数：-1"));
}

/// AC-1/AC-2 三态落库：空档位数组落 [] 与未登记 NULL 分开；省略三键即整行清空。
#[tokio::test]
async fn empty_effort_levels_persist_as_empty_array_and_omitted_keys_clear() {
    let pool = full_pool().await;
    let only_text_no_levels =
        with_metadata(endpoint("ds-1", 100), Some(&["text"]), Some(&[]), None);
    let applied = apply(&pool, &change("c_no_levels", vec![only_text_no_levels]))
        .await
        .unwrap();
    assert!(applied.ok, "{:?}", applied.errors);
    assert!(
        applied.reload_required,
        "新建启用接入点要重载（即使只登记能力字段）"
    );

    let sql =
        "SELECT input_modalities, effort_levels, effort_default FROM endpoints WHERE id = 'ds-1'";
    assert_eq!(
        text(&pool, sql, "input_modalities").await.as_deref(),
        Some(json_text(&owned(&["text"])).as_str())
    );
    assert_eq!(
        text(&pool, sql, "effort_levels").await.as_deref(),
        Some("[]")
    );
    assert!(text(&pool, sql, "effort_default").await.is_none());

    // 已有行只改能力字段：不解网关快照，不需要重载；空档位数组继续原样保留
    let metadata_only = with_metadata(
        endpoint("ds-1", 100),
        Some(&["text", "image"]),
        Some(&[]),
        None,
    );
    let updated = apply(&pool, &change("c_metadata_only", vec![metadata_only]))
        .await
        .unwrap();
    assert!(updated.ok, "{:?}", updated.errors);
    assert!(!updated.reload_required, "只改能力字段不动网关快照");
    assert_eq!(
        text(&pool, sql, "input_modalities").await.as_deref(),
        Some(json_text(&owned(&["text", "image"])).as_str())
    );
    assert_eq!(
        text(&pool, sql, "effort_levels").await.as_deref(),
        Some("[]")
    );
    assert!(text(&pool, sql, "effort_default").await.is_none());

    let cleared = apply(
        &pool,
        &change("c_clear_levels", vec![endpoint("ds-1", 100)]),
    )
    .await
    .unwrap();
    assert!(cleared.ok, "{:?}", cleared.errors);
    assert!(!cleared.reload_required, "只清展示字段也不动网关快照");
    assert!(text(&pool, sql, "input_modalities").await.is_none());
    assert!(text(&pool, sql, "effort_levels").await.is_none());
    assert!(text(&pool, sql, "effort_default").await.is_none());
}
