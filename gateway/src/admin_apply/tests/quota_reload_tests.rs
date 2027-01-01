use super::*;

fn change_doc(change_id: &str, ops: Vec<Op>) -> ChangeDoc {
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

fn quota_upsert(scope_kind: &str, scope_id: &str) -> Op {
    Op::QuotaUpsert {
        scope_kind: scope_kind.into(),
        scope_id: scope_id.into(),
        period: "month".into(),
        max_amount_micros: Some(1_000_000),
        max_tokens: None,
        max_requests: Some(10),
        rpm: None,
        tpm: None,
        concurrency: None,
        limit_mode: "soft".into(),
        overage_action: "alert".into(),
        reason: None,
    }
}

fn quota_remove(scope_kind: &str, scope_id: &str) -> Op {
    Op::QuotaRemove {
        scope_kind: scope_kind.into(),
        scope_id: scope_id.into(),
    }
}

async fn quota_pool(with_quota_table: bool) -> SqlitePool {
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
    if with_quota_table {
        sqlx::query(
            "CREATE TABLE quota_policies (scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, \
             period TEXT NOT NULL DEFAULT 'month', max_amount_micros INTEGER, max_tokens INTEGER, \
             max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, \
             limit_mode TEXT NOT NULL DEFAULT 'soft', overage_action TEXT NOT NULL DEFAULT 'alert', \
             reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', \
             updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id))",
        )
        .execute(&pool)
        .await
        .unwrap();
    }
    pool
}

async fn seed_quota(pool: &SqlitePool, scope_kind: &str, scope_id: &str) {
    sqlx::query(
        "INSERT OR REPLACE INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action) \
         VALUES (?1, ?2, 'month', 10, 'soft', 'alert')",
    )
    .bind(scope_kind)
    .bind(scope_id)
    .execute(pool)
    .await
    .unwrap();
}

/// #140 共享配额契约 / #485：组织层、密钥层与团队成员预算配额（upsert / remove）免重载；
/// 团队、项目、用户、Agent 等其他作用域仍要求重载。
#[tokio::test]
async fn org_and_key_quota_ops_do_not_require_reload() {
    let pool = quota_pool(true).await;
    for (kind, scope_id) in [("org", "org-a"), ("key", "k1"), ("team_member", "tm1:u1")] {
        let planned = plan(
            &pool,
            &change_doc(
                &format!("c_q_up_{kind}"),
                vec![quota_upsert(kind, scope_id)],
            ),
        )
        .await
        .unwrap();
        assert!(planned.ok, "{kind} upsert plan: {:?}", planned.errors);
        assert!(!planned.reload_required, "{kind} 配额 upsert 应免重载");

        seed_quota(&pool, kind, scope_id).await;
        let removed = plan(
            &pool,
            &change_doc(
                &format!("c_q_rm_{kind}"),
                vec![quota_remove(kind, scope_id)],
            ),
        )
        .await
        .unwrap();
        assert!(removed.ok, "{kind} remove plan: {:?}", removed.errors);
        assert!(!removed.reload_required, "{kind} 配额 remove 应免重载");
    }

    for (kind, scope_id) in [
        ("team", "tm1"),
        ("project", "p1"),
        ("user", "u1"),
        ("agent", "a1"),
    ] {
        let planned = plan(
            &pool,
            &change_doc(
                &format!("c_q_other_up_{kind}"),
                vec![quota_upsert(kind, scope_id)],
            ),
        )
        .await
        .unwrap();
        assert!(planned.ok, "{kind} upsert plan: {:?}", planned.errors);
        assert!(planned.reload_required, "{kind} 配额 upsert 仍应要求重载");

        seed_quota(&pool, kind, scope_id).await;
        let removed = plan(
            &pool,
            &change_doc(
                &format!("c_q_other_rm_{kind}"),
                vec![quota_remove(kind, scope_id)],
            ),
        )
        .await
        .unwrap();
        assert!(removed.ok, "{kind} remove plan: {:?}", removed.errors);
        assert!(removed.reload_required, "{kind} 配额 remove 仍应要求重载");
    }
}

/// 同一份文档里同时改实时范围配额与其他作用域配额：只要有一条实时范围外的配额改动，整份仍要求重载。
#[tokio::test]
async fn org_quota_mixed_with_other_scope_still_requires_reload() {
    let pool = quota_pool(true).await;
    let planned = plan(
        &pool,
        &change_doc(
            "c_q_mixed",
            vec![quota_upsert("org", "org-a"), quota_upsert("team", "tm1")],
        ),
    )
    .await
    .unwrap();
    assert!(planned.ok, "{:?}", planned.errors);
    assert!(
        planned.reload_required,
        "混合文档含其他作用域配额时仍要求重载"
    );

    // #485：团队成员预算 + 非实时作用域（团队）混合仍要求重载。
    let mixed_member = plan(
        &pool,
        &change_doc(
            "c_q_mixed_member_team",
            vec![
                quota_upsert("team_member", "tm1:u1"),
                quota_upsert("team", "tm1"),
            ],
        ),
    )
    .await
    .unwrap();
    assert!(mixed_member.ok, "{:?}", mixed_member.errors);
    assert!(
        mixed_member.reload_required,
        "团队成员预算与非实时作用域混合时整份仍要求重载"
    );

    // 全部属于实时范围（组织 / 密钥 / 团队成员）时免重载。
    let all_realtime = plan(
        &pool,
        &change_doc(
            "c_q_all_realtime",
            vec![
                quota_upsert("org", "org-a"),
                quota_upsert("key", "k1"),
                quota_upsert("team_member", "tm1:u1"),
            ],
        ),
    )
    .await
    .unwrap();
    assert!(all_realtime.ok, "{:?}", all_realtime.errors);
    assert!(
        !all_realtime.reload_required,
        "只含实时范围配额（组织 / 密钥 / 团队成员）的文档应免重载"
    );
}

/// #485：团队成员预算 upsert/remove 的幂等重放保持免重载；与非实时作用域混合重放仍要求重载。
#[tokio::test]
async fn team_member_quota_replay_keeps_no_reload_and_mixed_keeps_reload_485() {
    let pool = quota_pool(true).await;
    let upsert = change_doc(
        "c_485_member_up",
        vec![quota_upsert("team_member", "tm1:u1")],
    );
    let planned = plan(&pool, &upsert).await.unwrap();
    assert!(planned.ok, "{:?}", planned.errors);
    assert!(!planned.reload_required, "团队成员预算 upsert 计划应免重载");
    let first = apply(&pool, &upsert).await.unwrap();
    assert!(first.ok, "{:?}", first.errors);
    assert!(
        !first.replayed && !first.reload_required,
        "团队成员预算 apply 应免重载"
    );
    let replay = apply(&pool, &upsert).await.unwrap();
    assert!(replay.ok && replay.replayed, "{:?}", replay.errors);
    assert!(
        !replay.reload_required,
        "团队成员预算 upsert 重放应保留免重载"
    );

    let remove = change_doc(
        "c_485_member_rm",
        vec![quota_remove("team_member", "tm1:u1")],
    );
    let planned_remove = plan(&pool, &remove).await.unwrap();
    assert!(planned_remove.ok, "{:?}", planned_remove.errors);
    assert!(
        !planned_remove.reload_required,
        "团队成员预算 remove 计划应免重载"
    );
    let first_remove = apply(&pool, &remove).await.unwrap();
    assert!(first_remove.ok && !first_remove.replayed && !first_remove.reload_required);
    let replay_remove = apply(&pool, &remove).await.unwrap();
    assert!(
        replay_remove.ok && replay_remove.replayed,
        "{:?}",
        replay_remove.errors
    );
    assert!(
        !replay_remove.reload_required,
        "团队成员预算 remove 重放应保留免重载"
    );

    let mixed = change_doc(
        "c_485_member_mixed",
        vec![
            quota_upsert("team_member", "tm1:u1"),
            quota_upsert("team", "tm1"),
        ],
    );
    let first_mixed = apply(&pool, &mixed).await.unwrap();
    assert!(first_mixed.ok && !first_mixed.replayed && first_mixed.reload_required);
    let replay_mixed = apply(&pool, &mixed).await.unwrap();
    assert!(
        replay_mixed.ok && replay_mixed.replayed,
        "{:?}",
        replay_mixed.errors
    );
    assert!(
        replay_mixed.reload_required,
        "团队成员预算与非实时作用域混合重放仍要求重载"
    );
}

/// 写前校验失败关闭：登记库缺配额表时配额写入仍被拒绝（不因免重载改动放松）。
#[tokio::test]
async fn quota_write_still_fails_closed_when_quota_table_is_missing() {
    let pool = quota_pool(false).await;
    let planned = plan(
        &pool,
        &change_doc("c_q_no_table", vec![quota_upsert("org", "org-a")]),
    )
    .await
    .unwrap();
    assert!(!planned.ok, "缺配额表时预览应拒绝");
    let text = planned.errors.join("；");
    assert!(text.contains("quota_policies"), "{text}");
    assert!(text.contains("admin migrate --registry"), "{text}");

    let applied = apply(
        &pool,
        &change_doc("c_q_no_table_apply", vec![quota_upsert("org", "org-a")]),
    )
    .await
    .unwrap();
    assert!(!applied.ok, "缺配额表时应用应拒绝");
    assert!(applied.errors.join("；").contains("quota_policies"));
}
