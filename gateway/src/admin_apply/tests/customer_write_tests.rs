use super::org_write_tests::{audit_column, change, registry_pool};
use super::*;

async fn keys_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
        "CREATE TABLE customers (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, alias TEXT, metadata TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT)",
    ] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    pool
}

fn customer(id: &str, name: Option<&str>, alias: Option<&str>) -> Op {
    Op::CustomerUpsert {
        id: id.into(),
        tenant_id: "t1".into(),
        name: name.map(Into::into),
        alias: alias.map(Into::into),
    }
}

#[tokio::test]
async fn customer_upsert_keeps_spend_and_tenant_immutable() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.customers);

    let created = apply_keys(
        &registry,
        &keys,
        &change(
            "c_cust_1",
            vec![customer("cust-1", Some("Acme"), Some("acme"))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert_eq!(
        audit_column(&registry, "c_cust_1", "category").await,
        "permission"
    );
    sqlx::query("UPDATE customers SET spend_micros = 123, budget_id = 'b1' WHERE id = 'cust-1'")
        .execute(&keys)
        .await
        .unwrap();

    let renamed = apply_keys(
        &registry,
        &keys,
        &change("c_cust_2", vec![customer("cust-1", Some("Acme 2"), None)]),
        display,
    )
    .await
    .unwrap();
    assert!(renamed.ok, "{:?}", renamed.errors);
    let row = sqlx::query(
        "SELECT name, alias, spend_micros, budget_id FROM customers WHERE id = 'cust-1'",
    )
    .fetch_one(&keys)
    .await
    .unwrap();
    assert_eq!(row.get::<Option<String>, _>("name"), Some("Acme 2".into()));
    assert_eq!(row.get::<Option<String>, _>("alias"), None);
    assert_eq!(row.get::<i64, _>("spend_micros"), 123);
    assert_eq!(row.get::<Option<String>, _>("budget_id"), Some("b1".into()));

    let mut moved = customer("cust-1", None, None);
    if let Op::CustomerUpsert { tenant_id, .. } = &mut moved {
        *tenant_id = "t2".into();
    }
    let preview = plan_keys(&keys, &change("c_cust_3", vec![moved]), display, false)
        .await
        .unwrap()
        .0;
    assert!(!preview.ok);
    assert!(
        preview.errors.iter().any(|e| e.contains("租户")),
        "{:?}",
        preview.errors
    );
}
