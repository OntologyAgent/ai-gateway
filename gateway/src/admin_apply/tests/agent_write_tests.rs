use super::org_write_tests::{audit_column, change, registry_pool};
use super::*;

async fn keys_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    pool
}

fn agent(id: &str, name: Option<&str>, enabled: bool, kill_switch: bool) -> Op {
    Op::AgentUpsert {
        id: id.into(),
        tenant_id: "t1".into(),
        name: name.map(Into::into),
        enabled,
        kill_switch,
    }
}

async fn agent_row(pool: &SqlitePool, id: &str) -> Option<(String, Option<String>, bool, bool)> {
    let row = sqlx::query("SELECT tenant_id, name, enabled, kill_switch FROM agents WHERE id = ?1")
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()?;
    Some((
        row.get("tenant_id"),
        row.get("name"),
        row.get::<i64, _>("enabled") != 0,
        row.get::<i64, _>("kill_switch") != 0,
    ))
}

#[tokio::test]
async fn agent_upsert_lands_renames_and_isolates() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.agent_manage);

    let created = apply_keys(
        &registry,
        &keys,
        &change(
            "c_agent_1",
            vec![agent("agent-1", Some("客服机器人"), true, false)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert_eq!(
        agent_row(&keys, "agent-1").await,
        Some(("t1".into(), Some("客服机器人".into()), true, false))
    );
    assert_eq!(
        audit_column(&registry, "c_agent_1", "category").await,
        "permission"
    );

    let isolated = apply_keys(
        &registry,
        &keys,
        &change(
            "c_agent_2",
            vec![agent("agent-1", Some("客服机器人"), true, true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(isolated.ok, "{:?}", isolated.errors);
    assert_eq!(
        agent_row(&keys, "agent-1").await,
        Some(("t1".into(), Some("客服机器人".into()), true, true))
    );

    let disabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_agent_3",
            vec![Op::AgentDisable {
                id: "agent-1".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert_eq!(
        agent_row(&keys, "agent-1").await,
        Some(("t1".into(), Some("客服机器人".into()), false, true))
    );

    let enabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_agent_4",
            vec![Op::AgentEnable {
                id: "agent-1".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(enabled.ok, "{:?}", enabled.errors);
    assert_eq!(
        agent_row(&keys, "agent-1").await,
        Some(("t1".into(), Some("客服机器人".into()), true, true))
    );
}

#[tokio::test]
async fn agent_tenant_is_immutable_and_missing_agent_is_rejected() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    apply_keys(
        &registry,
        &keys,
        &change("c_agent_5", vec![agent("agent-1", None, true, false)]),
        display,
    )
    .await
    .unwrap();

    let mut moved = agent("agent-1", None, true, false);
    if let Op::AgentUpsert { tenant_id, .. } = &mut moved {
        *tenant_id = "t2".into();
    }
    let preview = plan_keys(&keys, &change("c_agent_6", vec![moved]), display, false)
        .await
        .unwrap()
        .0;
    assert!(!preview.ok);
    assert!(
        preview.errors.iter().any(|e| e.contains("租户")),
        "{:?}",
        preview.errors
    );

    let missing = plan_keys(
        &keys,
        &change("c_agent_7", vec![Op::AgentDisable { id: "nope".into() }]),
        display,
        false,
    )
    .await
    .unwrap()
    .0;
    assert!(!missing.ok);
    assert!(
        missing.errors.iter().any(|e| e.contains("不存在")),
        "{:?}",
        missing.errors
    );
}
