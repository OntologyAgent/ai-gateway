//! 议题 #543：组织管理员邀请接受开通根因修复（网关同文档顺序校验）。
//!
//! 对应 docs/test/543-组织管理员邀请接受开通失败修复.md 的 AC-1、AC-2、AC-4。
//! 通过真实二进制 `admin apply`（黑盒）与临时登记库/身份库验证：
//! - 同一变更文档按序 `org.member.upsert(enabled=true)` 在前、`team.member.upsert` 在后时，
//!   计划与应用通过；覆盖改前不存在、改前停用被前操作重新启用、团队启用/停用组合；
//! - 逆序（团队在前）仍拒且零写入；单独团队操作对组织团队仍拒；`org.member.upsert(enabled=false)`
//!   后接团队仍拒；
//! - 同文档「第二个操作非法」（引用不存在/范围非法/字段非法）整体计划 `ok=false`、零写入；
//! - 既有独立团队单操作、已是启用组织成员单团队操作不回归。
//!
//! 夹具只用明显测试哨兵；临时库由 `TempDb` 在 Drop 时删除；不写死端口与绝对时间。

mod common;

use std::path::Path;
use std::process::Stdio;

use common::{build_registry_db, gateway_bin, TempDb};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};
use tokio::io::AsyncWriteExt;

const ORG: &str = "org-a";
const TEAM: &str = "tm-a";
const SOLO_TEAM: &str = "tm-solo";

const CREATE_TABLES: [&str; 8] = [
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT)",
    "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
    "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
    "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)",
    "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
    "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)",
    "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
];

const SEED_SQL: [&str; 10] = [
    "INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-a','t1','internal',1,'组织 A')",
    "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-new','t1','internal','u-new','新成员',1,'active')",
    "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-disabled','t1','internal','u-disabled','停用成员',1,'active')",
    "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-existing','t1','internal','u-existing','已有成员',1,'active')",
    "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u-disabled','org-a','org_member',0)",
    "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u-existing','org-a','org_member',1)",
    "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1)",
    "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm-a2','t1','org-a','团队 A2',NULL,NULL,1)",
    "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm-solo','t1',NULL,'独立团队',NULL,NULL,1)",
    "INSERT INTO agents (id, tenant_id, name, enabled) VALUES ('a1','t1','Agent 一',1)",
];

async fn build_keys_db() -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-onboarding543-{}.db",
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
        .expect("create fixture keys db");
    for ddl in CREATE_TABLES {
        sqlx::query(ddl).execute(&pool).await.expect("create table");
    }
    for seed in SEED_SQL {
        sqlx::query(seed).execute(&pool).await.expect("seed db");
    }
    pool.close().await;
    TempDb { path }
}

/// 一份独立夹具：登记库放审计，身份库放身份模型与成员关系。
async fn fixture() -> (TempDb, TempDb) {
    let registry = build_registry_db(&[]).await;
    let keys = build_keys_db().await;
    (registry, keys)
}

async fn open_db(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open db")
}

async fn run_admin_apply(
    registry: &Path,
    keys: &Path,
    plan_only: bool,
    doc: &Value,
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
    let output = child.wait_with_output().await.expect("admin apply exits");
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).to_string();
    let report: Value = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    (output.status.code().unwrap_or(-1), report, stdout, stderr)
}

fn change_doc(change_id: &str, ops: Vec<Value>) -> Value {
    json!({
        "change_id": change_id,
        "actor": "test-543",
        "reason": "邀请接受开通顺序校验 543",
        "source_ip": "127.0.0.1",
        "ops": ops,
    })
}

fn org_member(user_id: &str, enabled: bool) -> Value {
    json!({
        "op": "org.member.upsert",
        "user_id": user_id,
        "organization_id": ORG,
        "user_role": "org_member",
        "enabled": enabled,
    })
}

fn team_member(team_id: &str, user_id: &str, enabled: bool) -> Value {
    json!({
        "op": "team.member.upsert",
        "team_id": team_id,
        "user_id": user_id,
        "role": "user",
        "enabled": enabled,
    })
}

fn errors_text(report: &Value) -> String {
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

async fn org_member_state(
    pool: &SqlitePool,
    user_id: &str,
    org_id: &str,
) -> Option<(String, bool)> {
    let row = sqlx::query(
        "SELECT user_role, enabled FROM organization_memberships WHERE user_id = ?1 AND organization_id = ?2",
    )
    .bind(user_id)
    .bind(org_id)
    .fetch_optional(pool)
    .await
    .expect("read org membership")?;
    Some((row.get("user_role"), row.get::<i64, _>("enabled") != 0))
}

async fn team_member_state(
    pool: &SqlitePool,
    team_id: &str,
    user_id: &str,
) -> Option<(String, bool)> {
    let row = sqlx::query(
        "SELECT role, enabled FROM team_memberships WHERE team_id = ?1 AND user_id = ?2",
    )
    .bind(team_id)
    .bind(user_id)
    .fetch_optional(pool)
    .await
    .expect("read team membership")?;
    Some((row.get("role"), row.get::<i64, _>("enabled") != 0))
}

// ─── AC-1：同文档组织在前、团队在后 ─────────────────────────────────────────

#[tokio::test]
async fn same_doc_org_before_team_plans_and_applies_for_new_and_reenabled_members() {
    // (标签, 用户, 团队关系期望启用, 预期组织成员改前状态)
    for (label, user_id, team_enabled, expected_org_before) in [
        ("new-member", "u-new", true, None),
        (
            "reenable-disabled-member",
            "u-disabled",
            true,
            Some(("org_member", false)),
        ),
        ("new-member-team-disabled", "u-new", false, None),
    ] {
        let (registry, keys) = fixture().await;
        let pool = open_db(&keys.path).await;
        if let Some((role, enabled)) = expected_org_before {
            assert_eq!(
                org_member_state(&pool, user_id, ORG).await,
                Some((role.to_string(), enabled)),
                "{label} 改前组织成员状态"
            );
        } else {
            assert_eq!(
                org_member_state(&pool, user_id, ORG).await,
                None,
                "{label} 改前无组织成员"
            );
        }

        let doc = change_doc(
            &format!("c_543_ordered_{label}"),
            vec![
                org_member(user_id, true),
                team_member(TEAM, user_id, team_enabled),
            ],
        );
        let (code, report, stdout, stderr) =
            run_admin_apply(&registry.path, &keys.path, true, &doc).await;
        assert_eq!(
            code, 0,
            "{label} 计划应通过：report={report} stdout={stdout} stderr={stderr}"
        );
        assert_eq!(report["ok"], true, "{label}: {report}");
        assert_eq!(report["errors"], json!([]), "{label}: {report}");

        let (code, report, stdout, stderr) =
            run_admin_apply(&registry.path, &keys.path, false, &doc).await;
        assert_eq!(
            code, 0,
            "{label} 应用应通过：report={report} stdout={stdout} stderr={stderr}"
        );
        assert_eq!(report["ok"], true, "{label}: {report}");
        assert_eq!(
            report["reload_required"], false,
            "{label} 身份库改动不需重载"
        );

        assert_eq!(
            org_member_state(&pool, user_id, ORG).await,
            Some(("org_member".to_string(), true)),
            "{label} 组织成员关系已启用"
        );
        assert_eq!(
            team_member_state(&pool, TEAM, user_id).await,
            Some(("user".to_string(), team_enabled)),
            "{label} 团队成员关系按操作启用/停用"
        );
        pool.close().await;
    }
}

// ─── AC-2 / AC-4：逆序与非法组合仍拒且零写入 ─────────────────────────────────

#[tokio::test]
async fn reversed_team_before_org_is_rejected_with_zero_writes() {
    for (label, user_id, expected_error) in [
        ("no-membership", "u-new", "还不是团队所属组织"),
        ("disabled-membership", "u-disabled", "成员关系已停用"),
    ] {
        let (registry, keys) = fixture().await;
        let before_org = {
            let pool = open_db(&keys.path).await;
            let state = org_member_state(&pool, user_id, ORG).await;
            pool.close().await;
            state
        };
        let doc = change_doc(
            &format!("c_543_reversed_{label}"),
            vec![team_member(TEAM, user_id, true), org_member(user_id, true)],
        );
        for plan_only in [true, false] {
            let (code, report, stdout, stderr) =
                run_admin_apply(&registry.path, &keys.path, plan_only, &doc).await;
            assert_eq!(
                code, 2,
                "{label} plan_only={plan_only} 逆序应拒绝：report={report} stdout={stdout} stderr={stderr}"
            );
            assert_eq!(report["ok"], false, "{label}: {report}");
            let errors = errors_text(&report);
            assert!(
                errors.contains(expected_error) && errors.contains(ORG),
                "{label} 错误应说明组织成员前置：{errors}"
            );
        }
        let pool = open_db(&keys.path).await;
        assert_eq!(
            org_member_state(&pool, user_id, ORG).await,
            before_org,
            "{label} 逆序拒绝不改组织成员关系"
        );
        assert_eq!(
            team_member_state(&pool, TEAM, user_id).await,
            None,
            "{label} 逆序拒绝零写入团队关系"
        );
        pool.close().await;
    }
}

#[tokio::test]
async fn single_team_upsert_rejected_for_org_team_but_standalone_team_still_allowed() {
    let (registry, keys) = fixture().await;

    // 组织团队成员单独操作仍拒且零写入。
    let rejected = change_doc(
        "c_543_single_org_team",
        vec![team_member(TEAM, "u-new", true)],
    );
    for plan_only in [true, false] {
        let (code, report, _, _) =
            run_admin_apply(&registry.path, &keys.path, plan_only, &rejected).await;
        assert_eq!(code, 2, "单独团队操作应在计划被拒：{report}");
        assert_eq!(report["ok"], false);
        assert!(
            errors_text(&report).contains("还不是团队所属组织"),
            "{report}"
        );
    }
    let pool = open_db(&keys.path).await;
    assert_eq!(org_member_state(&pool, "u-new", ORG).await, None);
    assert_eq!(team_member_state(&pool, TEAM, "u-new").await, None);

    // 已是启用中的组织成员：单独团队操作保持既有通过路径。
    let existing = change_doc(
        "c_543_single_existing",
        vec![team_member(TEAM, "u-existing", true)],
    );
    for plan_only in [true, false] {
        let (code, report, stdout, stderr) =
            run_admin_apply(&registry.path, &keys.path, plan_only, &existing).await;
        assert_eq!(
            code, 0,
            "已有组织成员单独加入团队应通过：report={report} stdout={stdout} stderr={stderr}"
        );
        assert_eq!(report["ok"], true);
    }
    assert_eq!(
        team_member_state(&pool, TEAM, "u-existing").await,
        Some(("user".to_string(), true)),
        "已有组织成员加入团队已写入"
    );

    // 独立团队（organization_id 为空）：单独团队操作保持既有通过路径，不要求组织成员。
    let standalone = change_doc(
        "c_543_single_standalone",
        vec![team_member(SOLO_TEAM, "u-new", true)],
    );
    for plan_only in [true, false] {
        let (code, report, stdout, stderr) =
            run_admin_apply(&registry.path, &keys.path, plan_only, &standalone).await;
        assert_eq!(
            code, 0,
            "独立团队单独加成员应通过：report={report} stdout={stdout} stderr={stderr}"
        );
        assert_eq!(report["ok"], true);
    }
    assert_eq!(
        team_member_state(&pool, SOLO_TEAM, "u-new").await,
        Some(("user".to_string(), true)),
        "独立团队关系已写入"
    );
    assert_eq!(
        org_member_state(&pool, "u-new", ORG).await,
        None,
        "独立团队不写组织关系"
    );
    pool.close().await;
}

#[tokio::test]
async fn org_upsert_disabled_before_team_is_still_rejected_with_zero_writes() {
    for (label, user_id, expected_error) in [
        ("no-membership", "u-new", "还不是团队所属组织"),
        ("disabled-membership", "u-disabled", "成员关系已停用"),
    ] {
        let (registry, keys) = fixture().await;
        let doc = change_doc(
            &format!("c_543_disabled_org_{label}"),
            vec![org_member(user_id, false), team_member(TEAM, user_id, true)],
        );
        for plan_only in [true, false] {
            let (code, report, _, _) =
                run_admin_apply(&registry.path, &keys.path, plan_only, &doc).await;
            assert_eq!(
                code, 2,
                "{label} enabled=false 不构成启用组织成员，应拒绝：{report}"
            );
            assert_eq!(report["ok"], false);
            let errors = errors_text(&report);
            assert!(
                errors.contains(expected_error) && errors.contains(ORG),
                "{label}: {errors}"
            );
        }
        let pool = open_db(&keys.path).await;
        if label == "no-membership" {
            assert_eq!(
                org_member_state(&pool, user_id, ORG).await,
                None,
                "{label} 零写入"
            );
        } else {
            assert_eq!(
                org_member_state(&pool, user_id, ORG).await,
                Some(("org_member".to_string(), false)),
                "{label} 停用成员保持停用"
            );
        }
        assert_eq!(
            team_member_state(&pool, TEAM, user_id).await,
            None,
            "{label} 零写入团队关系"
        );
        pool.close().await;
    }
}

#[tokio::test]
async fn second_op_invalid_rejects_whole_doc_with_zero_writes() {
    let (registry, keys) = fixture().await;
    let cases: [(&str, Vec<Value>, &str); 3] = [
        (
            "missing-user",
            vec![org_member("u-new", true), org_member("u-ghost", true)],
            "用户不存在：u-ghost",
        ),
        (
            "missing-team",
            vec![
                org_member("u-new", true),
                team_member("tm-missing", "u-new", true),
            ],
            "团队不存在：tm-missing",
        ),
        (
            "invalid-field",
            vec![
                org_member("u-new", true),
                json!({
                    "op": "team.member.upsert",
                    "team_id": TEAM,
                    "user_id": "u-new",
                    "role": "bogus",
                    "enabled": true,
                }),
            ],
            "团队角色非法",
        ),
    ];
    for (label, ops, expected_error) in cases {
        let doc = change_doc(&format!("c_543_second_invalid_{label}"), ops);
        for plan_only in [true, false] {
            let (code, report, stdout, stderr) =
                run_admin_apply(&registry.path, &keys.path, plan_only, &doc).await;
            assert_eq!(
                code, 2,
                "{label} 整份应拒绝：report={report} stdout={stdout} stderr={stderr}"
            );
            assert_eq!(report["ok"], false, "{label}: {report}");
            let errors = errors_text(&report);
            assert!(
                errors.contains(expected_error),
                "{label} 错误应指明第二个操作非法：{errors}"
            );
        }
        let pool = open_db(&keys.path).await;
        assert_eq!(
            org_member_state(&pool, "u-new", ORG).await,
            None,
            "{label} 第一个合法操作也不得留下半截写入"
        );
        assert_eq!(
            team_member_state(&pool, TEAM, "u-new").await,
            None,
            "{label} 零写入团队关系"
        );
        pool.close().await;
    }
}
