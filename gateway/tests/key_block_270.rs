//! 议题 #270：临时封禁与解封密钥（网关写入层的状态边界、旧库兼容与数据面立即生效）。
//!
//! 设计：`docs/design/270-临时封禁与解封密钥.md`；测试方案：`docs/test/270-临时封禁与解封密钥.md`。
//! 只通过真实网关二进制的 `admin apply`（`--plan` / 应用）、真实网关子进程与临时 SQLite 身份库验证：
//! - 封禁仅 `active` 允许、解封仅 `blocked` 允许（已吊销 > 已封禁 > 到期 > 归属链）；
//! - 非法状态与重复封禁在预览被拒并给逐字中文原因、不写库、不写审计；直接应用同拒、零变化；
//! - 合法封禁/解封落库只改 `blocked`，审计分类 `key` 含 `blocked` 改前改后、无明文/哈希，免重载；
//! - 封禁后下一请求 401、上游零请求、不产生用量、不泄露原因；解封立即恢复；封禁期间到期解封后仍过期失败关闭；
//! - 旧库缺 `blocked` 列或无法判定状态的新身份模型表/列失败关闭并提示 `admin migrate --keys <path>`，不自动迁移。
mod common;

use std::path::Path;
use std::process::Stdio;

use common::{
    build_registry_db, chat_client, gateway_bin, mock_upstream, read_log, spawn_gateway, TempDb,
    TestGateway,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};
use tokio::io::AsyncWriteExt;
use wiremock::{matchers::method, Mock, MockServer, ResponseTemplate};

// ─── 夹具 ────────────────────────────────────────────────────────────────────

/// 全列密钥表：内嵌的虚拟密钥 DDL 与建库脚本一致（不含 metadata 列）。
const CREATE_VIRTUAL_KEYS_FULL: &str = "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)";
/// 旧库：其余列都齐，唯独缺 `blocked` 列。
const CREATE_VIRTUAL_KEYS_NO_BLOCKED: &str = "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, key_alias TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)";

const PLAIN_ACTIVE: &str = "agw-t1-270-active-sentinel-0123456789abcdef";
const PLAIN_CONTROL: &str = "agw-t1-270-control-sentinel-0123456789abcdef";
const PLAIN_BLOCKED: &str = "agw-t1-270-blocked-sentinel-0123456789abcdef";
const PLAIN_BLOCKED_EXPIRED: &str = "agw-t1-270-blkexp-sentinel-0123456789abcdef";

fn sha256_hex(text: &str) -> String {
    Sha256::digest(text.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

async fn open_db(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open db")
}

async fn exec_db(path: &Path, sql: &str) {
    let pool = open_db(path).await;
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .expect("run sql");
    pool.close().await;
}

async fn count(path: &Path, sql: &str) -> i64 {
    let pool = open_db(path).await;
    let n = sqlx::query_scalar::<_, i64>(sqlx::AssertSqlSafe(sql))
        .fetch_one(&pool)
        .await
        .expect("count");
    pool.close().await;
    n
}

async fn table_exists(path: &Path, name: &str) -> bool {
    count(
        path,
        &format!("SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = '{name}'"),
    )
    .await
        > 0
}

/// 建身份库：新身份模型表齐备（除非测试后置删表/删列），种子覆盖 25 种状态需要的组织/用户/团队/项目/Agent。
async fn build_keys_db(with_blocked_column: bool) -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-keyblock270-{}.db",
        uuid::Uuid::new_v4().simple()
    ));
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(&path)
                .create_if_missing(true),
        )
        .await
        .expect("create fixture db");
    for sql in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal', login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active')",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE dictionary_entries (kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id))",
        if with_blocked_column {
            CREATE_VIRTUAL_KEYS_FULL
        } else {
            CREATE_VIRTUAL_KEYS_NO_BLOCKED
        },
    ] {
        sqlx::query(sql).execute(&pool).await.expect("create table");
    }
    for seed in [
        // 组织：正常内部/外部、停用、类型不受支持
        "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
        "INSERT INTO organizations VALUES ('o2','t1','external',1)",
        "INSERT INTO organizations VALUES ('o-off','t1','internal',0)",
        "INSERT INTO organizations VALUES ('o-badkind','t1','weird',1)",
        // 用户：启用/停用、缺组织成员、组织成员停用、缺团队关系、团队关系停用、租户不一致
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u1','t1','internal',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-off','t1','internal',0,'disabled')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-nomem','t1','internal',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-offmem','t1','internal',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-noteam','t1','internal',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-offteam','t1','internal',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-t2','t2','internal',1,'active')",
        // 组织成员关系
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u1','o1','org_member',1)",
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u1','o-off','org_member',1)",
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u-off','o1','org_member',1)",
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u-offmem','o1','org_member',0)",
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u-noteam','o1','org_member',1)",
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u-offteam','o1','org_member',1)",
        // 团队：正常、停用、其他组织、外部项目团队
        "INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1)",
        "INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm2','t1','o1',0)",
        "INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm-other','t1','o2',1)",
        // 团队成员关系
        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm1','u1','admin',1)",
        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm1','u-offmem','user',1)",
        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm1','u-offteam','user',0)",
        // 项目：正常、停用、属于另一个团队
        "INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p1','t1','tm1',1)",
        "INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p-off','t1','tm1',0)",
        "INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p-other','t1','tm-other',1)",
        // Agent：启用、已隔离
        "INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('ag1','t1',1,0)",
        "INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('ag-kill','t1',1,1)",
    ] {
        sqlx::query(seed).execute(&pool).await.expect("seed db");
    }
    // 密钥：覆盖状态判定表的每一行；到期时间按相对当前时间生成，不写死日期。
    struct Seed {
        id: &'static str,
        hash: String,
        enabled: i64,
        blocked: i64,
        expires_expr: Option<&'static str>,
        prefix: Option<&'static str>,
        user: Option<&'static str>,
        org: Option<&'static str>,
        team: Option<&'static str>,
        project: Option<&'static str>,
        agent: Option<&'static str>,
        is_sa: i64,
    }
    let seeds: Vec<Seed> = vec![
        Seed {
            id: "k-active",
            hash: sha256_hex(PLAIN_ACTIVE),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-active"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-control",
            hash: sha256_hex(PLAIN_CONTROL),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-control"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-blocked",
            hash: sha256_hex(PLAIN_BLOCKED),
            enabled: 1,
            blocked: 1,
            expires_expr: None,
            prefix: Some("agw-270-blocked"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-blocked-expired",
            hash: sha256_hex(PLAIN_BLOCKED_EXPIRED),
            enabled: 1,
            blocked: 1,
            expires_expr: Some("-1 day"),
            prefix: Some("agw-270-blkexp"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-blocked-expiry-invalid",
            hash: "HASH-270-blkexpinv".into(),
            enabled: 1,
            blocked: 1,
            expires_expr: Some("'not-a-time'"),
            prefix: Some("agw-270-blkexpinv"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-blocked-chain-off",
            hash: "HASH-270-blkchain".into(),
            enabled: 1,
            blocked: 1,
            expires_expr: None,
            prefix: Some("agw-270-blkchain"),
            user: Some("u-off"),
            org: Some("o1"),
            team: None,
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-blocked-team-off",
            hash: "HASH-270-blkteam".into(),
            enabled: 1,
            blocked: 1,
            expires_expr: None,
            prefix: Some("agw-270-blkteam"),
            user: None,
            org: Some("o1"),
            team: Some("tm2"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-revoked",
            hash: "HASH-270-revoked".into(),
            enabled: 0,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-revoked"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-revoked-blocked-expired",
            hash: "HASH-270-revexp".into(),
            enabled: 0,
            blocked: 1,
            expires_expr: Some("-1 day"),
            prefix: Some("agw-270-revexp"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-expired",
            hash: "HASH-270-expired".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: Some("-1 day"),
            prefix: Some("agw-270-expired"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-expiry-invalid",
            hash: "HASH-270-expinv".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: Some("'not-a-time'"),
            prefix: Some("agw-270-expinv"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        // 归属链异常：每把只触发一个失败环
        Seed {
            id: "k-sa-invalid",
            hash: "HASH-270-sainvalid".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-sainvalid"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 1,
        },
        Seed {
            id: "k-owner-missing",
            hash: "HASH-270-ownermiss".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-ownermiss"),
            user: None,
            org: Some("o1"),
            team: None,
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-team-missing",
            hash: "HASH-270-teammiss".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-teammiss"),
            user: None,
            org: Some("o1"),
            team: Some("tm-missing"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-project-missing",
            hash: "HASH-270-projmiss".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-projmiss"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: Some("p-missing"),
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-project-team-mismatch",
            hash: "HASH-270-projmis".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-projmis"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: Some("p-other"),
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-agent-missing",
            hash: "HASH-270-agentmiss".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-agentmiss"),
            user: None,
            org: Some("o1"),
            team: None,
            project: None,
            agent: Some("ag-missing"),
            is_sa: 0,
        },
        Seed {
            id: "k-org-team-mismatch",
            hash: "HASH-270-orgteam".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-orgteam"),
            user: Some("u1"),
            org: Some("o2"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-org-missing",
            hash: "HASH-270-orgmiss".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-orgmiss"),
            user: Some("u1"),
            org: Some("o-missing"),
            team: None,
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-org-kind-invalid",
            hash: "HASH-270-orgkind".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-orgkind"),
            user: Some("u1"),
            org: Some("o-badkind"),
            team: None,
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-tenant-mismatch",
            hash: "HASH-270-tenant".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-tenant"),
            user: Some("u-t2"),
            org: Some("o1"),
            team: None,
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-user-missing",
            hash: "HASH-270-usermiss".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-usermiss"),
            user: Some("u-missing"),
            org: Some("o1"),
            team: None,
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-user-disabled",
            hash: "HASH-270-useroff".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-useroff"),
            user: Some("u-off"),
            org: Some("o1"),
            team: None,
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-org-member-missing",
            hash: "HASH-270-orgmemmiss".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-orgmemmiss"),
            user: Some("u-nomem"),
            org: Some("o1"),
            team: None,
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-org-member-disabled",
            hash: "HASH-270-orgmemoff".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-orgmemoff"),
            user: Some("u-offmem"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-team-member-missing",
            hash: "HASH-270-teammemmiss".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-teammemmiss"),
            user: Some("u-noteam"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-team-member-disabled",
            hash: "HASH-270-teammemoff".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-teammemoff"),
            user: Some("u-offteam"),
            org: Some("o1"),
            team: Some("tm1"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-team-disabled",
            hash: "HASH-270-teamoff".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-teamoff"),
            user: None,
            org: Some("o1"),
            team: Some("tm2"),
            project: None,
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-project-disabled",
            hash: "HASH-270-projoff".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-projoff"),
            user: Some("u1"),
            org: Some("o1"),
            team: Some("tm1"),
            project: Some("p-off"),
            agent: None,
            is_sa: 0,
        },
        Seed {
            id: "k-agent-disabled",
            hash: "HASH-270-agentoff".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-agentoff"),
            user: None,
            org: Some("o1"),
            team: None,
            project: None,
            agent: Some("ag-kill"),
            is_sa: 0,
        },
        Seed {
            id: "k-org-disabled",
            hash: "HASH-270-orgoff".into(),
            enabled: 1,
            blocked: 0,
            expires_expr: None,
            prefix: Some("agw-270-orgoff"),
            user: Some("u1"),
            org: Some("o-off"),
            team: None,
            project: None,
            agent: None,
            is_sa: 0,
        },
    ];
    for seed in seeds {
        let expires_sql = match seed.expires_expr {
            Some("-1 day") => "strftime('%Y-%m-%dT%H:%M:%SZ','now','-1 day')".to_string(),
            Some(literal) => literal.to_string(),
            None => "NULL".to_string(),
        };
        let (id, hash, enabled, blocked, prefix, user, org, team, project, agent, is_sa) = (
            seed.id,
            seed.hash.as_str(),
            seed.enabled,
            seed.blocked,
            opt_sql(seed.prefix),
            opt_sql(seed.user),
            opt_sql(seed.org),
            opt_sql(seed.team),
            opt_sql(seed.project),
            opt_sql(seed.agent),
            seed.is_sa,
        );
        let sql = if with_blocked_column {
            format!(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, blocked, expires_at, key_prefix, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES ('{id}','t1','{hash}',{enabled},{blocked},{expires_sql},{prefix},{user},{org},{team},{project},{agent},{is_sa})"
            )
        } else {
            format!(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES ('{id}','t1','{hash}',{enabled},{expires_sql},{prefix},{user},{org},{team},{project},{agent},{is_sa})"
            )
        };
        sqlx::query(sqlx::AssertSqlSafe(sql))
            .execute(&pool)
            .await
            .expect("seed key");
    }
    pool.close().await;
    TempDb { path }
}

fn opt_sql(value: Option<&str>) -> String {
    match value {
        Some(text) => format!("'{text}'"),
        None => "NULL".to_string(),
    }
}

/// 跑一遍 `admin apply`：登记库放审计，身份库放数据。返回（退出码, 报告, 标准输出, 标准错误）。
async fn run_apply(
    registry: &Path,
    keys: &Path,
    doc: &Value,
    plan_only: bool,
) -> (i32, Value, String, String) {
    let mut args = vec![
        "admin".to_string(),
        "apply".to_string(),
        "--registry".to_string(),
        registry.to_string_lossy().into_owned(),
        "--keys".to_string(),
        keys.to_string_lossy().into_owned(),
    ];
    if plan_only {
        args.push("--plan".to_string());
    }
    let mut child = tokio::process::Command::new(gateway_bin())
        .args(&args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn admin apply");
    child
        .stdin
        .as_mut()
        .expect("stdin")
        .write_all(doc.to_string().as_bytes())
        .await
        .expect("write change doc");
    let out = child.wait_with_output().await.expect("admin apply exits");
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();
    let report = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    (out.status.code().unwrap_or(-1), report, stdout, stderr)
}

fn op_doc(change_id: &str, op: &str, id: &str) -> Value {
    json!({
        "change_id": change_id,
        "actor": "admin",
        "reason": "test-270",
        "ops": [{"op": op, "id": id}],
    })
}

fn errors_of(report: &Value) -> String {
    report["errors"]
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str())
                .collect::<Vec<_>>()
                .join("；")
        })
        .unwrap_or_default()
}

fn unique_change(prefix: &str) -> String {
    format!("{prefix}_{}", uuid::Uuid::new_v4().simple())
}

/// 密钥表快照（全列库）：逐行拼成字符串比较。只用于确认「零变化」。
async fn keys_snapshot(keys: &Path) -> String {
    let pool = open_db(keys).await;
    let rows = sqlx::query(
        "SELECT id, tenant_id, key_hash, enabled, blocked, COALESCE(expires_at,'<null>') AS expires_at, COALESCE(user_id,'<null>') AS user_id, COALESCE(organization_id,'<null>') AS organization_id, COALESCE(team_id,'<null>') AS team_id, COALESCE(project_id,'<null>') AS project_id, COALESCE(agent_id,'<null>') AS agent_id, is_service_account, COALESCE(key_prefix,'<null>') AS key_prefix FROM virtual_keys ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("read keys snapshot");
    pool.close().await;
    rows.iter()
        .map(|row| {
            format!(
                "{}|{}|{}|{}|{}|{}|{}|{}|{}|{}|{}|{}|{}",
                row.get::<String, _>("id"),
                row.get::<String, _>("tenant_id"),
                row.get::<String, _>("key_hash"),
                row.get::<i64, _>("enabled"),
                row.get::<i64, _>("blocked"),
                row.get::<String, _>("expires_at"),
                row.get::<String, _>("user_id"),
                row.get::<String, _>("organization_id"),
                row.get::<String, _>("team_id"),
                row.get::<String, _>("project_id"),
                row.get::<String, _>("agent_id"),
                row.get::<i64, _>("is_service_account"),
                row.get::<String, _>("key_prefix"),
            )
        })
        .collect::<Vec<_>>()
        .join("\n")
}

/// 密钥表快照（旧库缺 blocked 列）。
async fn legacy_keys_snapshot(keys: &Path) -> String {
    let pool = open_db(keys).await;
    let rows = sqlx::query(
        "SELECT id, tenant_id, key_hash, enabled, COALESCE(expires_at,'<null>') AS expires_at, COALESCE(user_id,'<null>') AS user_id, COALESCE(organization_id,'<null>') AS organization_id, COALESCE(team_id,'<null>') AS team_id, COALESCE(project_id,'<null>') AS project_id, COALESCE(agent_id,'<null>') AS agent_id, is_service_account, COALESCE(key_prefix,'<null>') AS key_prefix FROM virtual_keys ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("read legacy keys snapshot");
    pool.close().await;
    rows.iter()
        .map(|row| {
            format!(
                "{}|{}|{}|{}|{}|{}|{}|{}|{}|{}|{}|{}",
                row.get::<String, _>("id"),
                row.get::<String, _>("tenant_id"),
                row.get::<String, _>("key_hash"),
                row.get::<i64, _>("enabled"),
                row.get::<String, _>("expires_at"),
                row.get::<String, _>("user_id"),
                row.get::<String, _>("organization_id"),
                row.get::<String, _>("team_id"),
                row.get::<String, _>("project_id"),
                row.get::<String, _>("agent_id"),
                row.get::<i64, _>("is_service_account"),
                row.get::<String, _>("key_prefix"),
            )
        })
        .collect::<Vec<_>>()
        .join("\n")
}

/// 某把密钥的（启用, 封禁, 到期时间, 归属列）——用于确认只改了 blocked。
async fn key_state(keys: &Path, id: &str) -> (i64, i64, Option<String>, String) {
    let pool = open_db(keys).await;
    let row = sqlx::query(
        "SELECT enabled, blocked, expires_at, COALESCE(user_id,'') || '|' || COALESCE(organization_id,'') || '|' || COALESCE(team_id,'') || '|' || COALESCE(project_id,'') || '|' || COALESCE(agent_id,'') AS owner FROM virtual_keys WHERE id = ?1",
    )
    .bind(id)
    .fetch_one(&pool)
    .await
    .expect("read key state");
    pool.close().await;
    (
        row.get::<i64, _>("enabled"),
        row.get::<i64, _>("blocked"),
        row.get::<Option<String>, _>("expires_at"),
        row.get::<String, _>("owner"),
    )
}

/// 审计行（按写入顺序）：（结果, 分类, 差异 JSON 文本, detail）。
async fn audit_rows(registry: &Path) -> Vec<(String, String, String, String)> {
    let pool = open_db(registry).await;
    if sqlx::query("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='admin_changes'")
        .fetch_one(&pool)
        .await
        .map(|row| row.get::<i64, _>(0))
        .unwrap_or(0)
        == 0
    {
        pool.close().await;
        return Vec::new();
    }
    let rows = sqlx::query(
        "SELECT result, category, changes_json, detail FROM admin_changes ORDER BY rowid",
    )
    .fetch_all(&pool)
    .await
    .expect("read audit");
    pool.close().await;
    rows.iter()
        .map(|row| {
            (
                row.get::<String, _>("result"),
                row.get::<String, _>("category"),
                row.get::<String, _>("changes_json"),
                row.get::<String, _>("detail"),
            )
        })
        .collect()
}

/// 带身份库起真实网关（单上游直通、无管理令牌可取重载）。返回（假上游, 网关）。
async fn spawn_with_keys(keys: &TempDb) -> (MockServer, TestGateway) {
    let (upstream, base) = mock_upstream().await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
        ],
    )
    .await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(&upstream)
        .await;
    (upstream, gw)
}

async fn post_with(gw: &TestGateway, key: &str) -> (u16, String) {
    let resp = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(r#"{"model":"deepseek-chat","messages":[]}"#)
        .send()
        .await
        .expect("send");
    let status = resp.status().as_u16();
    (status, resp.text().await.expect("body"))
}

fn usage_fact_count(log: &str) -> usize {
    log.lines()
        .filter(|line| line.contains("\"usage_fact\""))
        .count()
}

fn cleanup_gateway(gw: TestGateway) {
    let log = gw.log_path.clone();
    drop(gw);
    let _ = std::fs::remove_file(log);
}

// ─── AC-3：状态边界（预览逐项判定，逐字拒绝文案） ───────────────────────────────

#[tokio::test]
async fn block_is_allowed_only_for_active_and_unblock_only_for_blocked_in_plan() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let keys_before = keys_snapshot(&keys.path).await;

    let allowed_block = ["k-active"];
    let allowed_unblock = [
        "k-blocked",
        "k-blocked-expired",
        "k-blocked-expiry-invalid",
        "k-blocked-chain-off",
        "k-blocked-team-off",
    ];

    for id in allowed_block {
        let doc = op_doc(&unique_change("p270_block_ok"), "key.block", id);
        let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, true).await;
        assert_eq!(code, 0, "plan key.block {id}: stderr={stderr}; {report}");
        assert_eq!(report["ok"], true, "{report}");
        assert_eq!(report["reload_required"], false, "{report}");
        assert_eq!(report["changes"][0]["op"], "key.block");
        assert_eq!(report["changes"][0]["before"]["blocked"], false);
        assert_eq!(report["changes"][0]["after"]["blocked"], true);
    }

    for id in allowed_unblock {
        let doc = op_doc(&unique_change("p270_unblock_ok"), "key.unblock", id);
        let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, true).await;
        assert_eq!(code, 0, "plan key.unblock {id}: stderr={stderr}; {report}");
        assert_eq!(report["ok"], true, "{report}");
        assert_eq!(report["reload_required"], false, "{report}");
        assert_eq!(report["changes"][0]["op"], "key.unblock");
        assert_eq!(report["changes"][0]["before"]["blocked"], true);
        assert_eq!(report["changes"][0]["after"]["blocked"], false);
    }

    assert_eq!(
        keys_snapshot(&keys.path).await,
        keys_before,
        "预览不得改密钥库"
    );
    assert!(
        !table_exists(&registry.path, "admin_changes").await,
        "预览被拒/通过都不写审计，连审计表都不建"
    );
}

#[tokio::test]
async fn plan_rejects_duplicate_block_and_revoked_keys_with_exact_copy() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let keys_before = keys_snapshot(&keys.path).await;

    let cases: Vec<(&str, &str, Option<&str>)> = vec![
        // 已封禁：重复封禁拒绝（含封禁期间到期/到期无效/归属链停用——已封禁优先），解封允许
        ("key.block", "k-blocked", Some("密钥已封禁，无需重复封禁")),
        (
            "key.block",
            "k-blocked-expired",
            Some("密钥已封禁，无需重复封禁"),
        ),
        (
            "key.block",
            "k-blocked-expiry-invalid",
            Some("密钥已封禁，无需重复封禁"),
        ),
        (
            "key.block",
            "k-blocked-chain-off",
            Some("密钥已封禁，无需重复封禁"),
        ),
        (
            "key.block",
            "k-blocked-team-off",
            Some("密钥已封禁，无需重复封禁"),
        ),
        ("key.unblock", "k-blocked", None),
        ("key.unblock", "k-blocked-expired", None),
        ("key.unblock", "k-blocked-expiry-invalid", None),
        ("key.unblock", "k-blocked-chain-off", None),
        ("key.unblock", "k-blocked-team-off", None),
        // 已吊销：封禁/解封都拒绝；带封禁标记与到期也优先判已吊销
        ("key.block", "k-revoked", Some("密钥已吊销，不能封禁")),
        ("key.unblock", "k-revoked", Some("密钥已吊销，不能解封")),
        (
            "key.block",
            "k-revoked-blocked-expired",
            Some("密钥已吊销，不能封禁"),
        ),
        (
            "key.unblock",
            "k-revoked-blocked-expired",
            Some("密钥已吊销，不能解封"),
        ),
        // 启用中解封拒绝
        ("key.unblock", "k-active", Some("密钥未封禁，不能解封")),
        // 不存在
        ("key.block", "k-missing", Some("密钥不存在：k-missing")),
        ("key.unblock", "k-missing", Some("密钥不存在：k-missing")),
    ];

    for (index, (op, id, expected)) in cases.iter().enumerate() {
        let doc = op_doc(&unique_change(&format!("p270_reject_{index}")), op, id);
        let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, true).await;
        match expected {
            Some(message) => {
                assert_eq!(code, 2, "{op} {id}: stderr={stderr}; {report}");
                assert_eq!(report["ok"], false, "{op} {id}: {report}");
                assert_eq!(
                    errors_of(&report),
                    *message,
                    "{op} {id} 拒绝文案必须逐字一致"
                );
            }
            None => {
                assert_eq!(code, 0, "{op} {id} 应允许: stderr={stderr}; {report}");
                assert_eq!(report["ok"], true, "{report}");
            }
        }
    }

    assert_eq!(
        keys_snapshot(&keys.path).await,
        keys_before,
        "预览判定不得改库"
    );
    assert!(
        !table_exists(&registry.path, "admin_changes").await,
        "预览不写审计"
    );
}

#[tokio::test]
async fn plan_rejects_expired_and_expiry_invalid_with_exact_copy() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let keys_before = keys_snapshot(&keys.path).await;

    let cases = [
        ("key.block", "k-expired", "密钥已过期，不能封禁"),
        ("key.unblock", "k-expired", "密钥未封禁，不能解封"),
        (
            "key.block",
            "k-expiry-invalid",
            "密钥到期时间无效，不能封禁",
        ),
        ("key.unblock", "k-expiry-invalid", "密钥未封禁，不能解封"),
    ];
    for (index, (op, id, message)) in cases.into_iter().enumerate() {
        let doc = op_doc(&unique_change(&format!("p270_exp_{index}")), op, id);
        let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, true).await;
        assert_eq!(code, 2, "{op} {id}: stderr={stderr}; {report}");
        assert_eq!(report["ok"], false, "{op} {id}: {report}");
        assert_eq!(errors_of(&report), message, "{op} {id}");
    }
    assert_eq!(keys_snapshot(&keys.path).await, keys_before);
    assert!(!table_exists(&registry.path, "admin_changes").await);
}

#[tokio::test]
async fn plan_rejects_inactive_identity_chains_and_names_the_current_status() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let keys_before = keys_snapshot(&keys.path).await;

    // 归属链异常状态 -> 状态文案（与 #250 状态映射一致）
    let chain_cases = [
        ("k-sa-invalid", "服务账号归属异常"),
        ("k-owner-missing", "缺少归属"),
        ("k-team-missing", "团队缺失"),
        ("k-project-missing", "项目缺失"),
        ("k-project-team-mismatch", "项目与团队不一致"),
        ("k-agent-missing", "Agent 缺失"),
        ("k-org-team-mismatch", "组织与团队不一致"),
        ("k-org-missing", "组织缺失"),
        ("k-org-kind-invalid", "组织类型不受支持"),
        ("k-tenant-mismatch", "租户不一致"),
        ("k-user-missing", "用户缺失"),
        ("k-user-disabled", "用户已停用"),
        ("k-org-member-missing", "非组织成员"),
        ("k-org-member-disabled", "组织成员关系已停用"),
        ("k-team-member-missing", "非团队成员"),
        ("k-team-member-disabled", "团队成员关系已停用"),
        ("k-team-disabled", "团队已停用"),
        ("k-project-disabled", "项目已停用"),
        ("k-agent-disabled", "Agent 已停用或已隔离"),
        ("k-org-disabled", "组织已停用"),
    ];

    for (index, (id, status_label)) in chain_cases.iter().enumerate() {
        let block_doc = op_doc(
            &unique_change(&format!("p270_chain_b_{index}")),
            "key.block",
            id,
        );
        let (code, report, _, stderr) =
            run_apply(&registry.path, &keys.path, &block_doc, true).await;
        assert_eq!(code, 2, "key.block {id}: stderr={stderr}; {report}");
        assert_eq!(report["ok"], false, "{id}: {report}");
        assert_eq!(
            errors_of(&report),
            format!("密钥当前不是启用中（{status_label}），不能封禁"),
            "key.block {id} 必须点名当前状态"
        );

        let unblock_doc = op_doc(
            &unique_change(&format!("p270_chain_u_{index}")),
            "key.unblock",
            id,
        );
        let (code, report, _, stderr) =
            run_apply(&registry.path, &keys.path, &unblock_doc, true).await;
        assert_eq!(code, 2, "key.unblock {id}: stderr={stderr}; {report}");
        assert_eq!(report["ok"], false, "{id}: {report}");
        assert_eq!(
            errors_of(&report),
            "密钥未封禁，不能解封",
            "key.unblock {id}"
        );
    }

    assert_eq!(keys_snapshot(&keys.path).await, keys_before, "预览不得改库");
    assert!(!table_exists(&registry.path, "admin_changes").await);
}

// ─── AC-3：应用阶段复用同一判定与幂等零变化 ───────────────────────────────────

#[tokio::test]
async fn direct_apply_of_illegal_state_rejects_with_zero_change_and_no_applied_audit() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let keys_before = keys_snapshot(&keys.path).await;

    let cases = [
        ("key.block", "k-revoked", "密钥已吊销，不能封禁"),
        ("key.unblock", "k-revoked", "密钥已吊销，不能解封"),
        (
            "key.block",
            "k-revoked-blocked-expired",
            "密钥已吊销，不能封禁",
        ),
        (
            "key.unblock",
            "k-revoked-blocked-expired",
            "密钥已吊销，不能解封",
        ),
        ("key.block", "k-expired", "密钥已过期，不能封禁"),
        ("key.unblock", "k-expired", "密钥未封禁，不能解封"),
        (
            "key.block",
            "k-expiry-invalid",
            "密钥到期时间无效，不能封禁",
        ),
        ("key.block", "k-blocked", "密钥已封禁，无需重复封禁"),
        ("key.block", "k-blocked-expired", "密钥已封禁，无需重复封禁"),
        (
            "key.block",
            "k-user-disabled",
            "密钥当前不是启用中（用户已停用），不能封禁",
        ),
        (
            "key.block",
            "k-team-disabled",
            "密钥当前不是启用中（团队已停用），不能封禁",
        ),
        ("key.unblock", "k-active", "密钥未封禁，不能解封"),
        ("key.block", "k-missing", "密钥不存在：k-missing"),
        ("key.unblock", "k-missing", "密钥不存在：k-missing"),
    ];

    for (index, (op, id, message)) in cases.iter().enumerate() {
        let doc = op_doc(&unique_change(&format!("a270_reject_{index}")), op, id);
        let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
        assert_eq!(code, 2, "apply {op} {id}: stderr={stderr}; {report}");
        assert_eq!(report["ok"], false, "apply {op} {id}: {report}");
        assert_eq!(errors_of(&report), *message, "apply {op} {id} 拒绝文案");
    }
    // 特别：重复封禁不落库、不产生成功审计。
    assert_eq!(
        keys_snapshot(&keys.path).await,
        keys_before,
        "被拒应用零变化"
    );
    let rows = audit_rows(&registry.path).await;
    assert_eq!(rows.len(), cases.len(), "每次被拒各留一条 rejected 审计");
    for (result, category, changes, detail) in &rows {
        assert_eq!(result, "rejected", "被拒不记成已应用");
        assert_eq!(category, "key");
        assert_eq!(changes, "[]", "被拒审计无改前改后");
        assert!(!detail.is_empty(), "被拒审计带可读原因");
    }
    assert!(
        rows.iter()
            .all(|(_, _, changes, _)| !changes.contains("blocked")),
        "被拒审计不得含 blocked 差异"
    );
}

#[tokio::test]
async fn allowed_block_and_unblock_land_only_blocked_flag_and_audit_without_reload() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;

    // 1) 启用中封禁：只改 blocked，审计一条 key 类、差异 blocked [false,true]
    let (_, _, _, owner_before) = key_state(&keys.path, "k-active").await;
    let (_, _, expires_before, _) = key_state(&keys.path, "k-active").await;
    let block_change = unique_change("a270_block");
    let doc = op_doc(&block_change, "key.block", "k-active");
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr={stderr}; {report}");
    assert_eq!(report["ok"], true, "{report}");
    assert_eq!(report["exit_code"], 0);
    assert_eq!(report["reload_required"], false, "身份库改动不改重载");
    assert!(!stdout.contains("\"secret\""), "封禁不交明文");
    let (enabled, blocked, expires, owner) = key_state(&keys.path, "k-active").await;
    assert_eq!((enabled, blocked), (1, 1), "仅 blocked 置 1，enabled 不变");
    assert_eq!(expires, expires_before);
    assert_eq!(owner, owner_before, "归属字段不变");
    let rows = audit_rows(&registry.path).await;
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].0, "applied");
    assert_eq!(rows[0].1, "key");
    let audit_json: Value = serde_json::from_str(&rows[0].2).expect("audit json");
    assert_eq!(
        audit_json,
        json!([{"op": "key.block", "id": "k-active", "diff": {"blocked": [false, true]}}]),
        "审计 changes_json 含 blocked 改前改后"
    );
    let audit_text = serde_json::to_string(&rows).unwrap();
    for secret in [
        PLAIN_ACTIVE,
        PLAIN_CONTROL,
        PLAIN_BLOCKED,
        PLAIN_BLOCKED_EXPIRED,
    ] {
        assert!(!audit_text.contains(secret), "审计不得含明文");
    }
    assert!(
        !audit_text.contains(&sha256_hex(PLAIN_ACTIVE)),
        "审计不得含哈希"
    );

    // 2) 解封：只改 blocked，差异 blocked [true,false]
    let unblock_change = unique_change("a270_unblock");
    let doc = op_doc(&unblock_change, "key.unblock", "k-active");
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr={stderr}; {report}");
    assert_eq!(report["ok"], true, "{report}");
    let (enabled, blocked, _, owner) = key_state(&keys.path, "k-active").await;
    assert_eq!((enabled, blocked), (1, 0));
    assert_eq!(owner, owner_before);
    let rows = audit_rows(&registry.path).await;
    assert_eq!(rows.len(), 2);
    let audit_json: Value = serde_json::from_str(&rows[1].2).expect("audit json");
    assert_eq!(
        audit_json,
        json!([{"op": "key.unblock", "id": "k-active", "diff": {"blocked": [true, false]}}])
    );

    // 3) 已封禁直接解封成功；已封禁期间到期解封成功且 expires_at 不变（解封后仍是过期状态）
    let expired_before = key_state(&keys.path, "k-blocked-expired").await.2;
    let doc = op_doc(
        &unique_change("a270_unblock_exp"),
        "key.unblock",
        "k-blocked-expired",
    );
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr={stderr}; {report}");
    assert_eq!(report["ok"], true);
    let (enabled, blocked, expires, _) = key_state(&keys.path, "k-blocked-expired").await;
    assert_eq!(
        (enabled, blocked),
        (1, 0),
        "解封只清封禁标记，不把密钥改成吊销"
    );
    assert_eq!(
        expires, expired_before,
        "到期时间不变，解封后仍按到期失败关闭"
    );

    // 4) 已封禁且归属链停用：解封成功，只改 blocked
    let (_, _, _, chain_owner) = key_state(&keys.path, "k-blocked-chain-off").await;
    let doc = op_doc(
        &unique_change("a270_unblock_chain"),
        "key.unblock",
        "k-blocked-chain-off",
    );
    let (code, report, _, _) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "{report}");
    let (_, blocked, _, owner) = key_state(&keys.path, "k-blocked-chain-off").await;
    assert_eq!(blocked, 0);
    assert_eq!(owner, chain_owner, "解封不改归属字段");
}

// ─── AC-1 / AC-2 / AC-3：真实数据面立即生效与失败关闭 ──────────────────────────

#[tokio::test]
async fn blocked_key_fails_closed_immediately_and_unblock_recovers_without_reload() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&keys).await;

    // 基线：启用中密钥与对照密钥都可达上游。
    assert_eq!(post_with(&gw, PLAIN_ACTIVE).await.0, 200);
    assert_eq!(post_with(&gw, PLAIN_CONTROL).await.0, 200);
    assert_eq!(
        upstream.received_requests().await.unwrap_or_default().len(),
        2,
        "两把启用中密钥都到达上游"
    );
    tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    let facts_before = usage_fact_count(&read_log(&gw).await);

    // 封禁 k-active：应用后不重载，下一请求 401、上游零请求、不产生用量、不泄露原因。
    let doc = op_doc(&unique_change("d270_block"), "key.block", "k-active");
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr={stderr}; {report}");
    upstream.reset().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(&upstream)
        .await;
    let (status, body) = post_with(&gw, PLAIN_ACTIVE).await;
    assert_eq!(status, 401, "封禁后无需重载立即认证失败");
    assert!(
        !body.contains("key_blocked") && !body.contains("封禁") && !body.contains(PLAIN_ACTIVE),
        "响应不得泄露具体原因或明文：{body}"
    );
    assert!(
        upstream
            .received_requests()
            .await
            .unwrap_or_default()
            .is_empty(),
        "已封禁密钥不得转发上游"
    );
    tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    let log_after_block = read_log(&gw).await;
    assert!(
        log_after_block.contains("key_blocked"),
        "日志记录失败原因 key_blocked"
    );
    assert_eq!(
        usage_fact_count(&log_after_block),
        facts_before,
        "已封禁请求不产生用量"
    );

    // 对照密钥正常。
    let (status, _) = post_with(&gw, PLAIN_CONTROL).await;
    assert_eq!(status, 200, "对照密钥不受影响");
    assert_eq!(
        upstream.received_requests().await.unwrap_or_default().len(),
        1
    );
    tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    let facts_after_control = usage_fact_count(&read_log(&gw).await);
    assert_eq!(
        facts_after_control,
        facts_before + 1,
        "对照密钥正常产生用量"
    );

    // 解封 k-active：不重载，下一请求立即到达上游并正常产生用量。
    let doc = op_doc(&unique_change("d270_unblock"), "key.unblock", "k-active");
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr={stderr}; {report}");
    upstream.reset().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(&upstream)
        .await;
    let (status, _) = post_with(&gw, PLAIN_ACTIVE).await;
    assert_eq!(status, 200, "解封后下一请求立即恢复");
    assert_eq!(
        upstream.received_requests().await.unwrap_or_default().len(),
        1,
        "解封后请求到达上游"
    );
    tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    assert_eq!(
        usage_fact_count(&read_log(&gw).await),
        facts_after_control + 1,
        "解封后正常产生用量"
    );

    // 已封禁期间到期：封禁中仍按封禁失败关闭（key_blocked）；解封后仍按过期失败关闭（key_expired），
    // 上游零请求、不产生用量，不恢复为启用中。
    let log_before_expired = read_log(&gw).await;
    let (status, _) = post_with(&gw, PLAIN_BLOCKED_EXPIRED).await;
    assert_eq!(status, 401, "封禁期间到期仍按已封禁失败关闭");
    assert!(
        read_log(&gw).await.matches("key_blocked").count()
            > log_before_expired.matches("key_blocked").count(),
        "封禁期间到期按 key_blocked 拒绝（已封禁优先于到期）"
    );
    upstream.reset().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(&upstream)
        .await;
    let doc = op_doc(
        &unique_change("d270_unblock_exp"),
        "key.unblock",
        "k-blocked-expired",
    );
    let (code, report, _, _) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "{report}");
    let facts_before_expired = usage_fact_count(&read_log(&gw).await);
    let (status, body) = post_with(&gw, PLAIN_BLOCKED_EXPIRED).await;
    assert_eq!(status, 401, "解封后已过期仍失败关闭");
    assert!(!body.contains(PLAIN_BLOCKED_EXPIRED));
    assert!(
        upstream
            .received_requests()
            .await
            .unwrap_or_default()
            .is_empty(),
        "已过期密钥不得转发上游"
    );
    tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    let log_after_expired = read_log(&gw).await;
    assert!(
        log_after_expired.matches("key_expired").count() >= 1,
        "解封后按 key_expired 拒绝，不恢复为启用中"
    );
    assert_eq!(
        usage_fact_count(&log_after_expired),
        facts_before_expired,
        "过期密钥不产生用量"
    );

    cleanup_gateway(gw);
}

// ─── AC-3：旧库失败关闭、提示迁移、不自动迁移 ──────────────────────────────────

#[tokio::test]
async fn legacy_store_without_blocked_column_fails_closed_with_migrate_hint() {
    let keys = build_keys_db(false).await;
    let registry = build_registry_db(&[]).await;
    let before = legacy_keys_snapshot(&keys.path).await;

    for (index, (op, plan_only)) in [
        ("key.block", true),
        ("key.unblock", true),
        ("key.block", false),
        ("key.unblock", false),
    ]
    .into_iter()
    .enumerate()
    {
        let doc = op_doc(
            &unique_change(&format!("l270_noblock_{index}")),
            op,
            "k-active",
        );
        let (code, report, _, stderr) =
            run_apply(&registry.path, &keys.path, &doc, plan_only).await;
        assert_eq!(code, 2, "{op} plan={plan_only}: stderr={stderr}; {report}");
        assert_eq!(report["ok"], false, "{op}: {report}");
        let text = errors_of(&report);
        assert!(
            text.contains("virtual_keys.blocked")
                && text.contains("admin migrate --keys <path>")
                && text.contains("补齐"),
            "缺 blocked 列要提示先运行 admin migrate --keys <path> 补齐：{text}"
        );
    }
    assert_eq!(legacy_keys_snapshot(&keys.path).await, before, "旧库零变化");
    assert_eq!(
        count(
            &keys.path,
            "SELECT count(*) FROM sqlite_master WHERE name='schema_migrations'"
        )
        .await,
        0,
        "写侧不得自动迁移"
    );
    let rows = audit_rows(&registry.path).await;
    assert!(
        rows.iter()
            .all(|(result, _, changes, _)| result == "rejected" && changes == "[]"),
        "旧库被拒只留 rejected 审计、无已应用记录"
    );
}

#[tokio::test]
async fn legacy_store_missing_identity_model_table_or_column_fails_closed_with_migrate_hint() {
    // 缺新身份模型表：users 表整张不在
    let missing_table = build_keys_db(true).await;
    let registry_table = build_registry_db(&[]).await;
    let table_before = keys_snapshot(&missing_table.path).await;
    exec_db(&missing_table.path, "DROP TABLE users").await;
    let after_drop = keys_snapshot(&missing_table.path).await;

    for plan_only in [true, false] {
        let doc = op_doc(&unique_change("l270_notable"), "key.block", "k-active");
        let (code, report, _, stderr) =
            run_apply(&registry_table.path, &missing_table.path, &doc, plan_only).await;
        assert_ne!(
            code, 0,
            "缺身份模型表必须失败关闭: stderr={stderr}; {report}"
        );
        assert_eq!(report["ok"], false, "{report}");
        let text = format!(
            "{} {} {}",
            errors_of(&report),
            report,
            report["write_blocked"]
        );
        assert!(
            text.contains("admin migrate --keys"),
            "缺身份模型表要提示迁移（admin migrate --keys）：{text}"
        );
        assert!(text.contains("users"), "要点名缺失的表：{text}");
    }
    assert_eq!(
        keys_snapshot(&missing_table.path).await,
        after_drop,
        "缺表不写库"
    );
    assert_eq!(
        count(
            &missing_table.path,
            "SELECT count(*) FROM sqlite_master WHERE name='users'"
        )
        .await,
        0,
        "不得自动补建 users 表（不自动迁移）"
    );
    assert_eq!(table_before.len(), after_drop.len(), "缺表前原密钥行保留");
    assert!(
        audit_rows(&registry_table.path)
            .await
            .iter()
            .all(|(result, _, _, _)| result != "applied"),
        "缺身份模型表不得记已应用审计"
    );

    // 缺新身份模型列：users.status（判定用户停用必需）
    let missing_column = build_keys_db(true).await;
    let registry_column = build_registry_db(&[]).await;
    exec_db(&missing_column.path, "ALTER TABLE users DROP COLUMN status").await;
    let col_before = keys_snapshot(&missing_column.path).await;
    for plan_only in [true, false] {
        let doc = op_doc(&unique_change("l270_nocol"), "key.block", "k-active");
        let (code, report, _, stderr) =
            run_apply(&registry_column.path, &missing_column.path, &doc, plan_only).await;
        assert_ne!(
            code, 0,
            "缺身份模型列必须失败关闭: stderr={stderr}; {report}"
        );
        assert_eq!(report["ok"], false, "{report}");
        let text = format!(
            "{} {} {}",
            errors_of(&report),
            report,
            report["write_blocked"]
        );
        assert!(
            text.contains("admin migrate --keys"),
            "缺身份模型列要提示迁移：{text}"
        );
        assert!(text.contains("users.status"), "要点名缺失的列：{text}");
    }
    assert_eq!(
        keys_snapshot(&missing_column.path).await,
        col_before,
        "缺列不写库"
    );
    let has_status = count(
        &missing_column.path,
        "SELECT count(*) FROM pragma_table_info('users') WHERE name='status'",
    )
    .await;
    assert_eq!(has_status, 0, "不得自动补列（不自动迁移）");
    assert!(
        audit_rows(&registry_column.path)
            .await
            .iter()
            .all(|(result, _, _, _)| result != "applied"),
        "缺身份模型列不得记已应用审计"
    );
}
