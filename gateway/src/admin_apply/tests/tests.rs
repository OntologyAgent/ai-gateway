use super::*;

fn upsert(id: &str, format: &str, base: &str) -> Op {
    Op::EndpointUpsert {
        id: id.into(),
        provider_id: "deepseek".into(),
        model_name: "m".into(),
        native_format: format.into(),
        upstream_model: "m".into(),
        base_url: base.into(),
        model_kind: "chat".into(),
        priority: 100,
        enabled: true,
        model_version: None,
        context_window: None,
        max_output_tokens: None,
        input_modalities: None,
        effort_levels: None,
        effort_default: None,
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

async fn pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    sqlx::query("CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)")
            .execute(&pool)
            .await
            .unwrap();
    sqlx::query("CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)")
            .execute(&pool)
            .await
            .unwrap();
    sqlx::query("INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1)")
        .execute(&pool)
        .await
        .unwrap();
    pool
}

async fn audit_rows(pool: &SqlitePool) -> i64 {
    sqlx::query("SELECT COUNT(*) AS n FROM admin_changes")
        .fetch_one(pool)
        .await
        .map(|r| r.get::<i64, _>("n"))
        .unwrap_or(0)
}

#[test]
fn accepts_valid_endpoint() {
    assert!(validate_endpoint(&upsert(
        "ds-1",
        "anthropic_messages",
        "https://api.example.com"
    ))
    .is_empty());
    assert!(validate_endpoint(&upsert("ds-1", "openai_chat", "http://127.0.0.1:9000")).is_empty());
}

#[test]
fn rejects_bad_id_format_and_url() {
    assert!(!validate_endpoint(&upsert("DS 1", "anthropic_messages", "https://a.com")).is_empty());
    assert!(!validate_endpoint(&upsert("ds-1", "grpc", "https://a.com")).is_empty());
    assert!(!validate_endpoint(&upsert(
        "ds-1",
        "anthropic_messages",
        "http://api.example.com"
    ))
    .is_empty());
}

#[test]
fn rejects_bad_priority_and_kind() {
    let mut op = upsert("ds-1", "anthropic_messages", "https://a.com");
    if let Op::EndpointUpsert {
        priority,
        model_kind,
        ..
    } = &mut op
    {
        *priority = -1;
        *model_kind = "embedding".into();
    }
    let errors = validate_endpoint(&op);
    assert_eq!(errors.len(), 2, "{errors:?}");
}

#[test]
fn validates_provider_shape() {
    let ok = Op::ProviderUpsert {
        id: "deepseek-2".into(),
        name: "DeepSeek 备用".into(),
        credential_ref: "DEEPSEEK_API_KEY_2".into(),
        enabled: true,
        logo: None,
        logo_color: None,
        provider_type: None,
        website: None,
        api_key_url: None,
        sort_order: None,
    };
    assert!(
        validate_op(&ok, DisplayColumns::default()).is_empty(),
        "{:?}",
        validate_op(&ok, DisplayColumns::default())
    );
    let bad = Op::ProviderUpsert {
        id: "DS 2".into(),
        name: " ".into(),
        credential_ref: "deepseek_key".into(),
        enabled: true,
        logo: None,
        logo_color: None,
        provider_type: None,
        website: None,
        api_key_url: None,
        sort_order: None,
    };
    assert_eq!(validate_op(&bad, DisplayColumns::default()).len(), 3);
}

#[tokio::test]
async fn upsert_lands_and_replay_is_idempotent() {
    let pool = pool().await;
    let change = doc(
        "c_test_1",
        vec![upsert(
            "ds-9",
            "anthropic_messages",
            "https://api.example.com",
        )],
    );

    let planned = plan(&pool, &change).await.unwrap();
    assert!(planned.ok, "{:?}", planned.errors);
    assert!(planned.reload_required);
    assert!(planned.changes[0].before.is_none());

    let applied = apply(&pool, &change).await.unwrap();
    assert!(applied.ok);
    assert_eq!(applied.exit_code, EXIT_OK);
    assert!(!applied.replayed);
    assert_eq!(audit_rows(&pool).await, 1);

    let replay = apply(&pool, &change).await.unwrap();
    assert!(replay.ok);
    assert!(replay.replayed);
    assert_eq!(replay.exit_code, EXIT_OK);
    assert_eq!(audit_rows(&pool).await, 1, "重放不应新增审计行");
}

#[tokio::test]
async fn same_change_id_with_different_payload_conflicts() {
    let pool = pool().await;
    let first = doc(
        "c_test_2",
        vec![upsert(
            "ds-9",
            "anthropic_messages",
            "https://api.example.com",
        )],
    );
    assert!(apply(&pool, &first).await.unwrap().ok);

    let mut second = doc(
        "c_test_2",
        vec![upsert(
            "ds-9",
            "anthropic_messages",
            "https://api.example.com",
        )],
    );
    if let Op::EndpointUpsert { priority, .. } = &mut second.ops[0] {
        *priority = 50;
    }
    let conflicted = apply(&pool, &second).await.unwrap();
    assert!(!conflicted.ok);
    assert_eq!(conflicted.exit_code, EXIT_CONFLICT);
    assert_eq!(audit_rows(&pool).await, 1);
}

#[tokio::test]
async fn disable_marks_disabled_and_requires_reload() {
    let pool = pool().await;
    apply(
        &pool,
        &doc(
            "c_test_3",
            vec![upsert(
                "ds-9",
                "anthropic_messages",
                "https://api.example.com",
            )],
        ),
    )
    .await
    .unwrap();

    let disabled = apply(
        &pool,
        &doc("c_test_4", vec![Op::EndpointDisable { id: "ds-9".into() }]),
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert!(disabled.reload_required);
    let row = existing_endpoint(&pool, "ds-9", DisplayColumns::default())
        .await
        .unwrap()
        .unwrap();
    assert!(!row.enabled);
}

#[tokio::test]
async fn rejection_is_audited_but_retry_with_same_id_still_allowed() {
    let pool = pool().await;
    let bad = doc(
        "c_test_5",
        vec![upsert(
            "ds-9",
            "anthropic_messages",
            "http://api.example.com",
        )],
    );
    let rejected = apply(&pool, &bad).await.unwrap();
    assert!(!rejected.ok);
    assert_eq!(rejected.exit_code, EXIT_INVALID);
    assert!(!rejected.reload_required);
    assert_eq!(audit_rows(&pool).await, 1);

    let fixed = doc(
        "c_test_5",
        vec![upsert(
            "ds-9",
            "anthropic_messages",
            "https://api.example.com",
        )],
    );
    let applied = apply(&pool, &fixed).await.unwrap();
    assert!(applied.ok, "{:?}", applied.errors);
    assert_eq!(
        audit_rows(&pool).await,
        1,
        "同 change_id 覆盖旧的 rejected 行"
    );
    assert!(existing_endpoint(&pool, "ds-9", DisplayColumns::default())
        .await
        .unwrap()
        .is_some());
}

#[tokio::test]
async fn unknown_provider_reference_is_rejected() {
    let pool = pool().await;
    let mut op = upsert("ds-9", "anthropic_messages", "https://api.example.com");
    if let Op::EndpointUpsert { provider_id, .. } = &mut op {
        *provider_id = "nope".into();
    }
    let report = apply(&pool, &doc("c_test_6", vec![op])).await.unwrap();
    assert!(!report.ok);
    assert!(report.errors.iter().any(|e| e.contains("接入方不存在")));
}

#[test]
fn quota_scope_kinds_cover_identity_model_scopes() {
    let quota = |kind: &str, id: &str| Op::QuotaUpsert {
        scope_kind: kind.into(),
        scope_id: id.into(),
        period: "month".into(),
        max_amount_micros: None,
        max_tokens: None,
        max_requests: Some(10),
        rpm: None,
        tpm: None,
        concurrency: None,
        limit_mode: "hard".into(),
        overage_action: "reject".into(),
        reason: None,
    };
    for (kind, id) in [
        ("org", "org-a"),
        ("team", "tm1"),
        ("team_member", "tm1:u1"),
        ("project", "p1"),
        ("user", "u1"),
        ("key", "k1"),
        ("agent", "agent-1"),
        ("customer", "cust-1"),
    ] {
        assert!(
            validate_quota(&quota(kind, id)).is_empty(),
            "{kind}/{id}: {:?}",
            validate_quota(&quota(kind, id))
        );
    }
    assert!(validate_quota(&quota("team_member", "bad"))
        .join("；")
        .contains("team_id:user_id"));
    assert!(validate_quota(&quota("bogus", "x"))
        .join("；")
        .contains("只能是 org / team / team_member / project / user / key / agent / customer"));
}
