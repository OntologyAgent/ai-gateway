use super::*;
use sqlx::sqlite::SqlitePoolOptions;

async fn pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        ] {
            sqlx::query(ddl).execute(&pool).await.unwrap();
        }
    pool
}

fn setting_doc(change_id: &str, value: &str) -> ChangeDoc {
    ChangeDoc {
        change_id: change_id.into(),
        actor: "tester".into(),
        reason: "test".into(),
        source_ip: "".into(),
        ops: vec![Op::SettingUpsert {
            key: "usage.day_offset".into(),
            value: value.into(),
        }],
        kind: None,
        affected_orgs: None,
        detail: None,
        outcome: None,
    }
}

#[tokio::test]
async fn setting_upsert_applies_and_requires_reload() {
    let pool = pool().await;
    let report = apply(&pool, &setting_doc("c_setting_1", "+08:00"))
        .await
        .expect("apply");
    assert!(report.ok, "{report:?}");
    assert!(report.reload_required, "改统计时区必须重载网关");
    let value: String =
        sqlx::query_scalar("SELECT value FROM settings WHERE key = 'usage.day_offset'")
            .fetch_one(&pool)
            .await
            .unwrap();
    assert_eq!(value, "+08:00", "存储规范化成 +HH:MM");
    let again = apply(&pool, &setting_doc("c_setting_2", "+08:00"))
        .await
        .expect("apply again");
    assert!(again.ok);
    assert!(again.reload_required);
    let bad = apply(&pool, &setting_doc("c_setting_3", "Asia/Shanghai"))
        .await
        .expect("apply bad");
    assert!(!bad.ok);
    assert!(bad.errors.iter().any(|e| e.contains("只能")));
    pool.close().await;
}
