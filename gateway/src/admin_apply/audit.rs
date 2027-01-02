//! admin_apply · 审计：载荷哈希、审计表、分类与结果、关键字段改前改后摘要、占位与重放判定。

use super::*;

pub(super) fn payload_hash(doc: &ChangeDoc) -> String {
    let canonical = serde_json::to_string(&doc.ops).unwrap_or_default();
    let digest = Sha256::digest(canonical.as_bytes());
    let mut out = String::with_capacity(64);
    for byte in digest {
        out.push_str(&format!("{byte:02x}"));
    }
    out
}

pub(super) const AUDIT_DDL: &str = "CREATE TABLE IF NOT EXISTS admin_changes (
    change_id TEXT PRIMARY KEY,
    payload_sha256 TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL,
    actor TEXT,
    source_ip TEXT NOT NULL DEFAULT '',
    reason TEXT,
    ops_json TEXT NOT NULL,
    result TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'config',
    scope TEXT,
    detail TEXT NOT NULL DEFAULT '',
    changes_json TEXT NOT NULL DEFAULT '[]'
)";

/// 审计表归 Rust 所有。老库缺的列这里补一次（失败即已存在）：
/// 第一版只有 5 列；后来补了 payload_sha256 / source_ip；M9.1 再补分类、数据范围、结果摘要、关键字段差异。
pub(super) async fn ensure_audit(pool: &SqlitePool) -> Result<(), sqlx::Error> {
    sqlx::query(AUDIT_DDL).execute(pool).await?;
    for stmt in [
        "ALTER TABLE admin_changes ADD COLUMN payload_sha256 TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE admin_changes ADD COLUMN source_ip TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE admin_changes ADD COLUMN category TEXT NOT NULL DEFAULT 'config'",
        // scope 可空：NULL 表示「未知」，空串表示「估过了、没有人用」
        "ALTER TABLE admin_changes ADD COLUMN scope TEXT",
        "ALTER TABLE admin_changes ADD COLUMN detail TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE admin_changes ADD COLUMN changes_json TEXT NOT NULL DEFAULT '[]'",
    ] {
        let _ = sqlx::query(stmt).execute(pool).await;
    }
    Ok(())
}

/// 审计分类的取值（M9.1）。前五个对应五类管理操作，reload 是重载自己的那一行。
pub(super) const KINDS: [&str; 6] = ["config", "key", "quota", "price", "permission", "reload"];

/// 变更文档的审计分类。只认这六个；没有操作又没给分类的记录没法归类，直接拒绝。
///
/// 分类跟着操作走：只有密钥操作记 `key`，只有组织、主体操作记 `permission`，其余记 `config`；
/// 给了 `kind` 就必须和操作对得上。密钥操作与组织、主体操作混在一份文档里直接拒绝——
/// 两类的分类不同，一份文档只能记一种。
pub(super) fn category_of(doc: &ChangeDoc) -> Result<String, String> {
    let only_key_ops = !doc.ops.is_empty() && doc.ops.iter().all(is_key_op);
    let only_principal_ops = !doc.ops.is_empty() && doc.ops.iter().all(is_principal_op);
    let only_quota_ops = !doc.ops.is_empty() && doc.ops.iter().all(is_quota_op);
    if doc.ops.iter().any(is_quota_op) && !only_quota_ops {
        return Err(
            "配额类变更不能和非配额类变更写在同一份文档里（审计分类不同），请拆成两份再提交".into(),
        );
    }
    if doc.ops.iter().any(is_key_op) && doc.ops.iter().any(is_principal_op) {
        return Err(
            "密钥类变更不能和组织、主体类变更写在同一份文档里（审计分类不同），请拆成两份再提交"
                .into(),
        );
    }
    match doc.kind.as_deref() {
        Some(kind) if only_principal_ops && kind != "permission" => Err(format!(
            "组织与主体类变更的审计分类只能是 permission，不能记成 {kind}"
        )),
        Some(kind) if only_key_ops && kind != "key" => {
            Err(format!("密钥类变更的审计分类只能是 key，不能记成 {kind}"))
        }
        Some(kind) if only_quota_ops && kind != "quota" => {
            Err(format!("配额类变更的审计分类只能是 quota，不能记成 {kind}"))
        }
        Some(kind) if KINDS.contains(&kind) => Ok(kind.to_string()),
        Some(kind) => Err(format!(
            "审计分类不认识：{kind}（只能是 {}）",
            KINDS.join(" / ")
        )),
        None if doc.ops.is_empty() => {
            Err("没有操作的审计记录必须说明分类（kind），例如重载记 kind = reload".into())
        }
        None if only_key_ops => Ok("key".into()),
        None if only_principal_ops => Ok("permission".into()),
        None if only_quota_ops => Ok("quota".into()),
        None => Ok("config".into()),
    }
}
/// 一条记录落什么结果。rejected 留给「被校验拒绝的变更」，不和「重载失败」混在一起：
/// 只记审计的行用 outcome 说明结果，failed 就是 failed。
pub(super) fn result_of(doc: &ChangeDoc) -> Result<&'static str, String> {
    match doc.outcome.as_deref() {
        None | Some("ok") => Ok("applied"),
        Some("failed") => Ok("failed"),
        Some(other) => Err(format!("outcome 不认识：{other}（只能是 ok / failed）")),
    }
}

/// 只存关键字段的差异，不存整份文档（M9.1）。
///
/// 每条改动给出「操作、id、diff：字段 → [改前, 改后]」：
/// - 新增：改后值里非空的字段，改前是 null；
/// - 停用：只有启用标志，true → false；
/// - 修改：只留值变了的字段。「没写这一项」和「写了 null」算相同。
pub(super) fn key_changes(changes: &[Change]) -> serde_json::Value {
    changes
        .iter()
        .map(|change| {
            let mut diff = serde_json::Map::new();
            let or_null = |value: Option<&serde_json::Value>| {
                value.cloned().unwrap_or(serde_json::Value::Null)
            };
            match (&change.before, &change.after) {
                (None, Some(after)) => {
                    if let Some(map) = after.as_object() {
                        for (name, value) in map {
                            if !value.is_null() {
                                diff.insert(
                                    name.clone(),
                                    serde_json::json!([serde_json::Value::Null, value]),
                                );
                            }
                        }
                    }
                }
                (Some(before), None) => {
                    if change.op == "team.delete" {
                        // #484 确认④：团队删除保留既有 diff（只记启用位），改前完整信息另放 snapshot。
                        if let Some(enabled) = before.get("enabled") {
                            diff.insert("enabled".into(), serde_json::json!([enabled, false]));
                        }
                    } else if change.op.ends_with(".delete") {
                        // 物理删除：保留改前快照，便于追溯删掉的是哪一行。
                        if let Some(map) = before.as_object() {
                            for (name, value) in map {
                                if !value.is_null() {
                                    diff.insert(
                                        name.clone(),
                                        serde_json::json!([value, serde_json::Value::Null]),
                                    );
                                }
                            }
                        }
                    } else if let Some(enabled) = before.get("enabled") {
                        diff.insert("enabled".into(), serde_json::json!([enabled, false]));
                    }
                }
                (Some(before), Some(after)) => {
                    if let (Some(before), Some(after)) = (before.as_object(), after.as_object()) {
                        let mut names: Vec<&String> = before.keys().chain(after.keys()).collect();
                        names.sort();
                        names.dedup();
                        for name in names {
                            let old = or_null(before.get(name));
                            let new = or_null(after.get(name));
                            if old != new {
                                diff.insert(name.clone(), serde_json::json!([old, new]));
                            }
                        }
                    }
                }
                (None, None) => {}
            }
            let mut entry = serde_json::json!({ "op": change.op, "id": change.id, "diff": diff });
            // 团队删除成功审计附带改前完整快照（仅团队自身非机密字段，独立团队组织显式 null）；其他删除不变。
            if change.op == "team.delete" {
                if let Some(before) = &change.before {
                    let field =
                        |name: &str| before.get(name).cloned().unwrap_or(serde_json::Value::Null);
                    entry["snapshot"] = serde_json::json!({
                        "id": field("id"),
                        "organization_id": field("organization_id"),
                        "name": field("name"),
                        "team_alias": field("team_alias"),
                        "description": field("description"),
                        "models": field("models"),
                        "enabled": field("enabled"),
                    });
                }
            }
            entry
        })
        .collect()
}

/// 一条审计记录。三个写入点（被拒绝的尝试、事务内抢占、改写旧的被拒记录）共用这一份列清单，
/// 列就不可能在三处各写一遍然后漂移。
pub(super) struct Audit {
    pub(super) change_id: String,
    pub(super) hash: String,
    pub(super) ts: String,
    pub(super) actor: String,
    pub(super) source_ip: String,
    pub(super) reason: String,
    pub(super) ops_json: String,
    pub(super) category: String,
    /// None = 未知（没接用量库，估不出来）；Some(空串) = 估过了，近 N 天没有人调过。
    pub(super) scope: Option<String>,
    pub(super) detail: String,
    pub(super) changes_json: String,
    pub(super) result: String,
}

/// 应用阶段被拒变更的 detail：多条原因以「；」连接，超过 500 字时截断并以「…」收尾。
pub(super) fn rejection_detail(errors: &[String]) -> String {
    let joined = errors.join("；");
    if joined.chars().count() <= 500 {
        return joined;
    }
    let mut out: String = joined.chars().take(499).collect();
    out.push('…');
    out
}

/// 一份变更文档的审计数据范围：优先取文档自带的受影响组织；未带且含 `org.delete` 时取被删组织编号（#481）。
pub(super) fn audit_scope(doc: &ChangeDoc) -> Option<String> {
    if let Some(orgs) = &doc.affected_orgs {
        return Some(orgs.join(","));
    }
    let mut ids: Vec<String> = Vec::new();
    for op in &doc.ops {
        if let Op::OrgDelete { id } = op {
            if !ids.contains(id) {
                ids.push(id.clone());
            }
        }
    }
    if ids.is_empty() {
        None
    } else {
        Some(ids.join(","))
    }
}

impl Audit {
    pub(super) fn new(
        doc: &ChangeDoc,
        hash: &str,
        category: &str,
        changes_json: &str,
        result: &str,
    ) -> Self {
        Audit {
            change_id: doc.change_id.clone(),
            hash: hash.to_string(),
            ts: crate::time::rfc3339_now(),
            actor: doc.actor.clone(),
            source_ip: doc.source_ip.clone(),
            reason: doc.reason.clone(),
            ops_json: serde_json::to_string(&doc.ops).unwrap_or_else(|_| "[]".into()),
            category: category.to_string(),
            scope: audit_scope(doc),
            detail: doc.detail.clone().unwrap_or_default(),
            changes_json: changes_json.to_string(),
            result: result.to_string(),
        }
    }

    /// 插入一行。ignore_conflict = 绝不覆盖已有行——已经 applied 的 change_id
    /// 不能被一次失败的提交顶掉，否则审计就被洗了。
    pub(super) async fn insert(
        &self,
        conn: &mut sqlx::SqliteConnection,
        ignore_conflict: bool,
    ) -> Result<u64, sqlx::Error> {
        let verb = if ignore_conflict {
            "INSERT OR IGNORE"
        } else {
            "INSERT OR REPLACE"
        };
        let sql = format!(
            "{verb} INTO admin_changes
               (change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, result,
                category, scope, detail, changes_json)
             VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12)"
        );
        let done = sqlx::query(sqlx::AssertSqlSafe(sql))
            .bind(&self.change_id)
            .bind(&self.hash)
            .bind(&self.ts)
            .bind(&self.actor)
            .bind(&self.source_ip)
            .bind(&self.reason)
            .bind(&self.ops_json)
            .bind(&self.result)
            .bind(&self.category)
            .bind(self.scope.clone())
            .bind(&self.detail)
            .bind(&self.changes_json)
            .execute(conn)
            .await?;
        Ok(done.rows_affected())
    }

    /// 上一次是被拒绝（或重载失败）的同 id 记录：改写成本次的，不新增行。
    pub(super) async fn overwrite(
        &self,
        conn: &mut sqlx::SqliteConnection,
    ) -> Result<(), sqlx::Error> {
        sqlx::query(
            "UPDATE admin_changes SET payload_sha256 = ?2, ts = ?3, actor = ?4, source_ip = ?5,
               reason = ?6, ops_json = ?7, result = ?8, category = ?9, scope = ?10,
               detail = ?11, changes_json = ?12 WHERE change_id = ?1",
        )
        .bind(&self.change_id)
        .bind(&self.hash)
        .bind(&self.ts)
        .bind(&self.actor)
        .bind(&self.source_ip)
        .bind(&self.reason)
        .bind(&self.ops_json)
        .bind(&self.result)
        .bind(&self.category)
        .bind(self.scope.clone())
        .bind(&self.detail)
        .bind(&self.changes_json)
        .execute(conn)
        .await?;
        Ok(())
    }
}

/// 事务内抢占 change_id。返回 None = 这一行是本次插进去的；
/// 返回 Some((previous_hash, previous_result)) = 别人先写过。
/// 抢占用 INSERT OR IGNORE：同一事务里的第一次写就拿到写锁，并发的第二个进程会在这里排队，
/// 等前一个提交后再看到已存在的行，于是幂等判定和写入不可能分开。
pub(super) async fn claim_change_id(
    conn: &mut sqlx::SqliteConnection,
    audit: &Audit,
) -> Result<Option<(String, String)>, sqlx::Error> {
    if audit.insert(conn, true).await? == 1 {
        return Ok(None);
    }
    let row = sqlx::query("SELECT payload_sha256, result FROM admin_changes WHERE change_id = ?1")
        .bind(&audit.change_id)
        .fetch_one(&mut *conn)
        .await?;
    Ok(Some((
        row.get::<String, _>("payload_sha256"),
        row.get::<String, _>("result"),
    )))
}
