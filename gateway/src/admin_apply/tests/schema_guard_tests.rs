use super::*;

/// 写入语句写了哪些列：INSERT INTO <表> (…) VALUES 括号里的那一串。
fn inserted_columns(sql: &str) -> (&str, Vec<String>) {
    let (head, _) = sql.split_once("VALUES").expect("写入语句有 VALUES");
    let (table, list) = head
        .trim_start()
        .strip_prefix("INSERT INTO")
        .expect("INSERT INTO")
        .split_once('(')
        .expect("列清单");
    let columns = list
        .trim_end_matches([')', ' ', '\n'])
        .split(',')
        .map(|column| column.trim().to_string())
        .collect();
    (table.trim(), columns)
}

/// 所需清单不能落后于实际写的列：写进去的每一列都必须在 registry::REQUIRED_TABLES 里声明，
/// 否则写前校验会放行一个随后写不进去的库。
#[test]
fn every_written_column_is_declared_as_required() {
    for sql in [PROVIDER_UPSERT_SQL, ENDPOINT_UPSERT_SQL] {
        let (table, columns) = inserted_columns(sql);
        let declared = crate::registry::REQUIRED_TABLES
            .iter()
            .find(|t| t.name == table)
            .unwrap_or_else(|| panic!("写入的表 {table} 没在 REQUIRED_TABLES 里声明"));
        for column in columns {
            assert!(
                declared.columns.contains(&column.as_str()),
                "{table}.{column} 会被写入，但没在 REQUIRED_TABLES 里声明"
            );
        }
    }
}

/// 展示列另写一句 UPDATE，不在上面的 INSERT 里。它们不在 REQUIRED_TABLES 中，
/// 靠这张常量表守住「写前校验放行的库一定写得进去」：执行前先确认这几列齐全。
#[test]
fn display_updates_only_touch_declared_display_columns() {
    for (sql, table, declared) in [
        (
            PROVIDER_DISPLAY_UPDATE_SQL,
            "providers",
            &PROVIDER_DISPLAY_COLUMNS[..],
        ),
        (
            ENDPOINT_DISPLAY_UPDATE_SQL,
            "endpoints",
            &ENDPOINT_DISPLAY_COLUMNS[..],
        ),
    ] {
        let (head, _) = sql.split_once(" WHERE ").expect("UPDATE … WHERE");
        let sets = head.split_once(" SET ").expect("SET").1;
        let columns: Vec<String> = sets
            .split(',')
            .map(|item| {
                item.split('=')
                    .next()
                    .unwrap_or_default()
                    .trim()
                    .to_string()
            })
            .collect();
        assert_eq!(columns, declared, "{table}");
        assert!(head.starts_with(&format!("UPDATE {table} ")), "{sql}");
    }
}

/// 组织的整行写入撞上已有编号时只许动启用标志，且类型与租户必须一致——写死在语句里，不靠调用方记得。
#[test]
fn org_upsert_never_overwrites_kind_or_tenant() {
    assert!(ORG_UPSERT_SQL.contains("DO UPDATE SET enabled=excluded.enabled"));
    assert!(ORG_UPSERT_SQL.contains("WHERE organizations.kind = excluded.kind"));
    assert!(ORG_UPSERT_SQL.contains("organizations.tenant_id = excluded.tenant_id"));
    let set = ORG_UPSERT_SQL.split_once("DO UPDATE SET").unwrap().1;
    let set = set.split_once(" WHERE ").unwrap().0;
    assert!(!set.contains("kind") && !set.contains("tenant_id"), "{set}");
}
