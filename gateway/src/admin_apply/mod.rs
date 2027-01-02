//! `admin apply`：管理面的唯一写入路径。
//!
//! 边界：只写登记库（providers / endpoints）、身份库里的组织、主体与密钥
//! （organizations / subjects / virtual_keys）与审计表；不碰请求路径、不解释选路。
//! 签发的明文只在第一次成功应用的标准输出里出现一次：库里只写哈希，预览、重放、补完、审计、日志里都没有。
//! 校验复用读路径的同一批函数（`registry::validate_base_url`、`NativeFormat::parse`），
//! 保证「apply 接受的行，`Registry::load` 必须读得出来」。
//!
//! 用法（stdin 读变更文档）：
//!   ai-gateway-passthrough admin apply --registry <path> [--keys <path>] [--plan]
//! 退出码：0 成功（含幂等重放）/ 2 校验失败 / 3 change_id 冲突 / 4 IO 或 schema 错误。
//!
//! 模块划分：model（数据与常量）/ validate（校验与列探测）/ store（读现状）/
//! plan（dry-run 差异）/ apply（事务落库）/ keys（密钥签发与重放）/ audit（审计）/ output（报告出口）。

use std::io::Read;
use std::path::PathBuf;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};

use crate::registry::NativeFormat;
use crate::schema;
use crate::secret::SecretString;

mod apply;
mod audit;
mod keys;
mod model;
mod output;
mod plan;
mod store;
mod validate;

use apply::*;
use audit::*;
use keys::*;
use model::*;
use output::*;
use plan::*;
use store::*;
use validate::*;

#[cfg(test)]
#[path = "tests/agent_write_tests.rs"]
mod agent_write_tests;
#[cfg(test)]
#[path = "tests/audit_trail_tests.rs"]
mod audit_trail_tests;
#[cfg(test)]
#[path = "tests/cascade_tests.rs"]
mod cascade_tests;
#[cfg(test)]
#[path = "tests/display_columns_tests.rs"]
mod display_columns_tests;
#[cfg(test)]
#[path = "tests/endpoint_model_manage_tests.rs"]
mod endpoint_model_manage_tests;
#[cfg(test)]
#[path = "tests/key_budget_tests.rs"]
mod key_budget_tests;
#[cfg(test)]
#[path = "tests/key_ownership_tests.rs"]
mod key_ownership_tests;
#[cfg(test)]
#[path = "tests/key_write_tests.rs"]
mod key_write_tests;
#[cfg(test)]
#[path = "tests/model_group_tests.rs"]
mod model_group_tests;
#[cfg(test)]
#[path = "tests/org_admin_guard_tests.rs"]
mod org_admin_guard_tests;
#[cfg(test)]
#[path = "tests/org_delete_guard_tests.rs"]
mod org_delete_guard_tests;
#[cfg(test)]
#[path = "tests/org_write_tests.rs"]
mod org_write_tests;
#[cfg(test)]
#[path = "tests/quota_reload_tests.rs"]
mod quota_reload_tests;
#[cfg(test)]
#[path = "tests/schema_guard_tests.rs"]
mod schema_guard_tests;
#[cfg(test)]
#[path = "tests/setting_tests.rs"]
mod setting_tests;
#[cfg(test)]
#[path = "tests/team_lifecycle_484_tests.rs"]
mod team_lifecycle_484_tests;
#[cfg(test)]
#[path = "tests/team_member_tests.rs"]
mod team_member_tests;
#[cfg(test)]
#[path = "tests/team_project_write_tests.rs"]
mod team_project_write_tests;
#[cfg(test)]
#[path = "tests/tests.rs"]
mod tests;
#[cfg(test)]
#[path = "tests/user_merge_tests.rs"]
mod user_merge_tests;
#[cfg(test)]
#[path = "tests/user_write_tests.rs"]
mod user_write_tests;

// ─── 命令行入口 ───────────────────────────────────────────────────────────────

fn open_options(path: &std::path::Path) -> SqliteConnectOptions {
    SqliteConnectOptions::new()
        .filename(path)
        .busy_timeout(Duration::from_secs(5))
}

fn usage() -> &'static str {
    "usage: ai-gateway-passthrough admin apply --registry <path> [--keys <path>] [--plan]  (change doc on stdin)"
}

/// 入口：若不是 admin 子命令返回 None，让进程继续走服务模式。
pub async fn maybe_run() -> Option<i32> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) != Some("admin") {
        return None;
    }
    if args.get(1).map(String::as_str) != Some("apply") {
        eprintln!("{}", usage());
        return Some(EXIT_INVALID);
    }

    let mut registry: Option<PathBuf> = None;
    let mut keys: Option<PathBuf> = None;
    let mut plan_only = false;
    let mut i = 2;
    while i < args.len() {
        match args[i].as_str() {
            "--registry" => {
                i += 1;
                registry = args.get(i).map(PathBuf::from);
            }
            "--keys" => {
                i += 1;
                keys = args.get(i).map(PathBuf::from);
            }
            "--plan" => plan_only = true,
            _ => {
                eprintln!("{}", usage());
                return Some(EXIT_INVALID);
            }
        }
        i += 1;
    }
    // 审计表在登记库：不管改哪个库，登记库都要给
    let Some(registry_path) = registry else {
        eprintln!("{}", usage());
        return Some(EXIT_INVALID);
    };

    let mut buf = String::new();
    if std::io::stdin().read_to_string(&mut buf).is_err() {
        eprintln!("cannot read change document from stdin");
        return Some(EXIT_INVALID);
    }
    let doc: ChangeDoc = match serde_json::from_str(&buf) {
        Ok(d) => d,
        Err(e) => {
            eprintln!("invalid change document: {e}");
            return Some(EXIT_INVALID);
        }
    };
    // 审计分类与结果说明不合法的，开库之前就拒掉
    for check in [category_of(&doc).map(|_| ()), result_of(&doc).map(|_| ())] {
        if let Err(message) = check {
            eprintln!("{message}");
            return Some(EXIT_INVALID);
        }
    }

    let pool = match SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(open_options(&registry_path))
        .await
    {
        Ok(p) => p,
        Err(e) => {
            eprintln!("cannot open registry: {e}");
            return Some(4);
        }
    };

    // 一个变更文档只能动一个库；改身份库要同时给 --keys（数据）与 --registry（审计）。
    let (uses_registry, uses_keys) = store_usage(&doc);
    let mut early = Report::empty(if plan_only { "plan" } else { "apply" }, &doc.change_id);
    if uses_registry && uses_keys {
        early.errors.push(
            "一个变更文档只能动一个库：这份变更既有登记库的操作，又有身份库的操作，请拆成两份再提交".into(),
        );
    }
    if uses_keys && keys.is_none() {
        early
            .errors
            .push("这份变更改的是身份库，必须用 --keys 指定身份库文件".into());
    }
    if !early.errors.is_empty() {
        early.exit_code = EXIT_INVALID;
        pool.close().await;
        println!("{}", stdout_report(early));
        return Some(EXIT_INVALID);
    }

    let keys_pool = match &keys {
        // 只在文档确实动了身份库时才打开它：带了 --keys 但只改登记库的变更照旧走登记库路径。
        Some(path) if uses_keys => {
            match SqlitePoolOptions::new()
                .max_connections(1)
                .connect_with(open_options(path))
                .await
            {
                Ok(p) => Some(p),
                Err(e) => {
                    eprintln!("cannot open keys store: {e}");
                    pool.close().await;
                    return Some(4);
                }
            }
        }
        // 没给 --keys，或者文档没动身份库
        _ => None,
    };

    // M0.4：版本不匹配禁止写入。排在一切写入之前——连审计表都不建，库保持原样。
    // 与 /admin/schema 用同一份所需清单；预览也拦，对着不匹配的库算差异只会误导人。
    // 身份库按它自己的所需清单核对，口径一致。
    let registry_structure = schema::inspect_pool(&pool, &crate::registry::REQUIRED_TABLES).await;
    let keys_structure = match &keys_pool {
        Some(keys_pool) => Some(
            schema::inspect_pool(keys_pool, &crate::identity::store_sqlite::REQUIRED_TABLES).await,
        ),
        None => None,
    };
    let credential_only = !doc.ops.is_empty()
        && doc.ops.iter().all(|op| {
            matches!(
                op,
                Op::McpCredentialSet { .. } | Op::McpCredentialRemove { .. }
            )
        });
    // #352：老库缺 mcp_credentials 表时，凭证写操作要走校验阶段给出
    // 「先运行 admin migrate --registry」的明确提示（exit 2），而不是结构不匹配（exit 4）。
    let missing_mcp_table = credential_only
        && schema::table_columns(&pool, "mcp_credentials")
            .await
            .is_empty();
    let blocked = if registry_structure.compatible != Some(true) && !missing_mcp_table {
        Some(("登记库", registry_structure.missing))
    } else {
        keys_structure
            .filter(|structure| structure.compatible != Some(true))
            .map(|structure| ("身份库", structure.missing))
    };
    if let Some((store, missing)) = blocked {
        let missing = if missing.is_empty() {
            "原因未知".to_string()
        } else {
            missing.join("、")
        };
        // #270：封禁/解封要读新身份模型判定状态，缺表缺列时给出迁移入口（其余变更保持原文案）。
        let needs_key_status = store == "身份库"
            && doc
                .ops
                .iter()
                .any(|op| matches!(op, Op::KeyBlock { .. } | Op::KeyUnblock { .. }));
        let migrate_hint = if needs_key_status {
            "；先运行 admin migrate --keys <path> 补齐"
        } else {
            ""
        };
        let mut report = Report::empty(if plan_only { "plan" } else { "apply" }, &doc.change_id);
        report.errors.push(format!(
            "{store}结构与本二进制不匹配，已禁止写入（缺：{missing}）{migrate_hint}"
        ));
        report.write_blocked = Some("schema_mismatch".into());
        report.exit_code = 4;
        if let Some(keys_pool) = &keys_pool {
            keys_pool.close().await;
        }
        pool.close().await;
        println!("{}", stdout_report(report));
        return Some(4);
    }

    let outcome = if let Some(keys_pool) = &keys_pool {
        let display = DisplayColumns::detect_keys(keys_pool).await;
        if plan_only {
            plan_keys(keys_pool, &doc, display, false)
                .await
                .map(|(report, _)| report)
        } else {
            apply_keys(&pool, keys_pool, &doc, display).await
        }
    } else if plan_only {
        plan(&pool, &doc).await
    } else {
        apply(&pool, &doc).await
    };
    if let Some(keys_pool) = &keys_pool {
        keys_pool.close().await;
    }
    pool.close().await;

    match outcome {
        Ok(report) => {
            let code = report.exit_code;
            println!("{}", stdout_report(report));
            Some(code)
        }
        Err(e) => {
            eprintln!("apply failed: {e}");
            Some(4)
        }
    }
}
