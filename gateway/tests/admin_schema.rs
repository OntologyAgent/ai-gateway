//! M0.4 数据库迁移状态：`GET /admin/schema` 报告登记库与密钥库各自的结构是否齐、缺什么；
//! `admin apply` 在结构不齐时拒绝写入。
//!
//! 迁移由 `admin migrate` 写入 schema_migrations；兼容与否只看本二进制要读、要写的表和列在不在；
//! `user_version` 与结构指纹只是信息；迁移版本与最近迁移时间取 schema_migrations 里 version 最大的一行，
//! 老库没有迁移记录时如实报 null。
//!
//! 契约要点：
//! - 不要求配置任何一个库：没配写 `configured: false`，照样 200（与 `/admin/snapshot` 的 404 不同）；
//! - 一律只读打开，探测不存在的路径不会把库建出来；
//! - `write_allowed` 只看登记库——写入路径只碰登记库，用的是同一份所需清单；
//! - 缺列：`compatible: false` + `missing` 逐项列出，`write_allowed: false`；
//! - 守卫与其它管理接口同族：未配置令牌 → 404，令牌错误 → 401；
//! - `admin apply` 遇到不匹配的库：退出码 4、`write_blocked: schema_mismatch`，库保持原样；
//! - 密钥库那一份多一项 `gateway_sees`（只增不改）：网关**启动时**看到的四个可选列各在不在；
//!   登记库那一份与没接密钥库时没有这一项。管理面据此判断「网关认不认得到期列」。
mod common;

use common::{
    build_key_db, build_registry_db, chat_client, gateway_bin, mock_upstream, random_token,
    spawn_gateway, RegistrySeed, TempDb, TestGateway, CHAT_KEY,
};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::Row;
use std::path::Path;
use std::process::Stdio;
use tokio::io::AsyncWriteExt;

async fn get_schema(gw: &TestGateway, token: Option<&str>) -> (u16, Value, String) {
    let mut req = chat_client().get(format!("{}/admin/schema", gw.base));
    if let Some(t) = token {
        req = req.header("authorization", format!("Bearer {t}"));
    }
    let resp = req.send().await.expect("send schema request");
    let status = resp.status().as_u16();
    let cache_control = resp
        .headers()
        .get("cache-control")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let body = resp.json().await.expect("schema body is json");
    (status, body, cache_control)
}

async fn exec_db(path: &Path, sql: &str) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open db");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .expect("run sql");
    pool.close().await;
}

async fn count(path: &Path, sql: &str) -> i64 {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open db");
    let n = sqlx::query_scalar::<_, i64>(sqlx::AssertSqlSafe(sql))
        .fetch_one(&pool)
        .await
        .expect("count");
    pool.close().await;
    n
}

/// 两个库都配了且结构齐全：各报各的，写入放行；信息项齐全且不含路径。
#[tokio::test]
async fn schema_reports_both_stores_when_compatible() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let (status, body, cache_control) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(cache_control, "no-store");
    assert_eq!(body["write_allowed"], true);

    let reg = &body["registry"];
    assert_eq!(reg["configured"], true);
    assert_eq!(reg["compatible"], true);
    assert_eq!(reg["missing"], json!([]));
    assert!(reg["error"].is_null());
    // 所需形状是读与写的并集：接入点 12 列
    let endpoints = reg["required"]
        .as_array()
        .expect("required is a list")
        .iter()
        .find(|t| t["name"] == "endpoints")
        .expect("endpoints declared");
    assert_eq!(endpoints["columns"].as_array().unwrap().len(), 12);
    // 信息项
    assert_eq!(reg["user_version"], 0, "没人声明过就是 0");
    assert_eq!(reg["fingerprint"].as_str().map(str::len), Some(16));
    assert!(
        reg.get("migration_version").is_some(),
        "报告要带迁移版本字段（没有记录时为空）：{reg}"
    );
    assert!(
        reg["migration_version"].is_null(),
        "没有迁移记录时版本号也为空"
    );
    assert!(reg["last_migration_at"].is_null(), "没有迁移记录就如实为空");
    // 实际结构
    let names: Vec<&str> = reg["tables"]
        .as_array()
        .unwrap()
        .iter()
        .map(|t| t["name"].as_str().unwrap())
        .collect();
    assert!(
        names.contains(&"providers") && names.contains(&"endpoints"),
        "{names:?}"
    );

    let store = &body["keys"];
    assert_eq!(store["configured"], true);
    assert_eq!(store["compatible"], true);

    let raw = body.to_string();
    assert!(
        !raw.contains(&registry_path) && !raw.contains(&keys_path),
        "报告不得带库路径"
    );
}

/// 有迁移记录的库：返回最高 version 与同一行的 applied_at（时钟回拨也不按时间取）。
#[tokio::test]
async fn schema_reports_the_highest_migration_version_and_its_time() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    exec_db(
        &registry.path,
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
         INSERT INTO schema_migrations VALUES
           (1, 'one', '2026-12-20T00:00:00Z'),
           (2, 'two', '2026-12-10T00:00:00Z'),
           (3, 'three', '2026-12-15T00:00:00Z');",
    )
    .await;
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["registry"]["migration_version"], 3);
    assert_eq!(
        body["registry"]["last_migration_at"], "2026-12-15T00:00:00Z",
        "取 version 最大那一行的时间，不按时间倒序"
    );
    assert!(
        body["keys"]["migration_version"].is_null(),
        "没配密钥库时为空"
    );
}

/// 一个库都没配：照样 200，各自写 configured: false，写入不放行（没有登记库可写）。
#[tokio::test]
async fn schema_reports_unconfigured_stores_without_failing() {
    let (_up, base) = mock_upstream().await;
    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;

    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200, "与 /admin/snapshot 不同，没配库也是 200");
    assert_eq!(body["registry"]["configured"], false);
    assert_eq!(body["keys"]["configured"], false);
    assert!(
        body["keys"].get("gateway_sees").is_none(),
        "没接密钥库就没有「启动时看到的可选列」: {}",
        body["keys"]
    );
    assert!(body["registry"]["compatible"].is_null());
    assert_eq!(body["write_allowed"], false);
}

/// 网关跑着的时候库被改坏一列：如实报缺哪一列，并禁止写入。
#[tokio::test]
async fn schema_flags_a_missing_column_and_disallows_writes() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    exec_db(
        &registry.path,
        "ALTER TABLE endpoints DROP COLUMN max_output_tokens",
    )
    .await;

    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["registry"]["compatible"], false);
    assert_eq!(body["write_allowed"], false);
    let missing = body["registry"]["missing"]
        .as_array()
        .expect("missing list");
    assert!(
        missing.iter().any(|m| m == "endpoints.max_output_tokens"),
        "要指名道姓：{missing:?}"
    );
}

/// 守卫与其它管理接口同族：没配令牌 → 404；配了但没带或带错 → 401。
#[tokio::test]
async fn schema_requires_admin_token() {
    let (_up, base) = mock_upstream().await;

    let disabled = spawn_gateway(&base, &[]).await;
    let (status, body, _) = get_schema(&disabled, Some(&random_token())).await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "admin_surface_disabled");

    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, _, _) = get_schema(&gw, None).await;
    assert_eq!(status, 401);
    let wrong = random_token();
    let (status, body, _) = get_schema(&gw, Some(&wrong)).await;
    assert_eq!(status, 401);
    assert_eq!(body["error"]["message"], "invalid admin token");
}

/// 密钥库文件不在了：如实报打不开，且探测本身不得把库建出来。
#[tokio::test]
async fn schema_never_creates_a_missing_keys_file() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    std::fs::remove_file(&keys.path).expect("remove keys file");

    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    let store = &body["keys"];
    assert_eq!(store["configured"], true);
    assert!(store["compatible"].is_null());
    assert!(store["error"].is_string(), "打不开要给原因: {store}");
    assert!(!keys.path.exists(), "只读探测不得把库建出来");
    assert_eq!(
        body["registry"]["compatible"], true,
        "密钥库打不开不影响登记库的判断"
    );
}

// ─── 网关启动时看到的可选列（key-lifecycle WP01）────────────────────────────
//
// 密钥库那一份多一项 `gateway_sees`：四个可选列（三个默认归属列 + 到期列）各在不在。
// 它回答的是「网关**启动时**看到了什么」，不是「库里现在有什么」——网关在加列之前启动的话，
// 之后才补的列它不认，签出的带到期时间的密钥不会过期，管理面要据此拦下并提示重启。

const ATTRIBUTION_COLUMNS: &[&str] = &[
    "default_project_id",
    "default_application_id",
    "default_tool_id",
];

fn sees(
    project: bool,
    application: bool,
    tool: bool,
    expires_at: bool,
    allowed_models: bool,
    blocked: bool,
) -> Value {
    json!({
        "default_project_id": project,
        "default_application_id": application,
        "default_tool_id": tool,
        "expires_at": expires_at,
        "allowed_models": allowed_models,
        "blocked": blocked,
    })
}

/// 只接密钥库起网关（配了管理令牌），返回网关与管理令牌。
async fn spawn_with_keys_store(base: &str, keys_path: &Path) -> (TestGateway, String) {
    let keys_path = keys_path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    (gw, admin)
}

/// 建库脚本建全的库：四个可选列都在，逐个报 true；登记库那一份没有这一项。
#[tokio::test]
async fn schema_reports_all_four_optional_columns_when_the_keys_store_has_them() {
    let (_up, base) = mock_upstream().await;
    let keys = build_key_db(CHAT_KEY, ATTRIBUTION_COLUMNS, None).await;
    exec_db(
        &keys.path,
        "ALTER TABLE virtual_keys ADD COLUMN expires_at TEXT",
    )
    .await;
    exec_db(
        &keys.path,
        "ALTER TABLE virtual_keys ADD COLUMN allowed_models TEXT",
    )
    .await;
    exec_db(
        &keys.path,
        "ALTER TABLE virtual_keys ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0",
    )
    .await;
    let (gw, admin) = spawn_with_keys_store(&base, &keys.path).await;
    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(
        body["keys"]["gateway_sees"],
        sees(true, true, true, true, true, true)
    );
    assert_eq!(body["keys"]["compatible"], true, "可选列不在必填清单里");
    assert_eq!(body["keys"]["missing"], json!([]));
    assert!(body["registry"].get("gateway_sees").is_none());
}

/// 只有核心列的老库：四个都 false，照样兼容。网关跑着的时候才补的列它看不到——库里现在有了，
/// `gateway_sees` 里仍然没有，要重启才认。
#[tokio::test]
async fn schema_reports_a_legacy_keys_store_as_having_no_optional_columns() {
    let (_up, base) = mock_upstream().await;
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let (gw, admin) = spawn_with_keys_store(&base, &keys.path).await;
    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(
        body["keys"]["gateway_sees"],
        sees(false, false, false, false, false, false)
    );
    assert_eq!(body["keys"]["compatible"], true, "老库照样兼容");

    exec_db(
        &keys.path,
        "ALTER TABLE virtual_keys ADD COLUMN expires_at TEXT",
    )
    .await;
    let (_, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(
        body["keys"]["gateway_sees"],
        sees(false, false, false, false, false, false),
        "启动时看到的，不随库变"
    );
    // 库的实际形状是现查的，照实报——两项对比正好说明差别。
    let virtual_keys = body["keys"]["tables"]
        .as_array()
        .expect("tables")
        .iter()
        .find(|t| t["name"] == "virtual_keys")
        .expect("virtual_keys");
    let columns: Vec<&str> = virtual_keys["columns"]
        .as_array()
        .expect("columns")
        .iter()
        .map(|c| c.as_str().expect("column name"))
        .collect();
    assert!(columns.contains(&"expires_at"), "{columns:?}");
}

/// 只带部分列（只有到期列、没有三个归属列）：四列各自独立判断。
#[tokio::test]
async fn schema_reports_partial_optional_columns_one_by_one() {
    let (_up, base) = mock_upstream().await;
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    exec_db(
        &keys.path,
        "ALTER TABLE virtual_keys ADD COLUMN expires_at TEXT",
    )
    .await;
    let (gw, admin) = spawn_with_keys_store(&base, &keys.path).await;
    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(
        body["keys"]["gateway_sees"],
        sees(false, false, false, true, false, false)
    );
}

/// 跑一遍命令行。返回（退出码, stdout 里的报告, stderr）。
async fn run_apply(path: &Path, doc: &Value, plan_only: bool) -> (i32, Value, String) {
    run_apply_on(path, None, doc, plan_only).await
}

/// 同上，可以同时给身份库（改组织的变更要两个库都给：数据在身份库，审计在登记库）。
async fn run_apply_on(
    registry: &Path,
    keys: Option<&Path>,
    doc: &Value,
    plan_only: bool,
) -> (i32, Value, String) {
    let mut args = vec![
        "admin".to_string(),
        "apply".to_string(),
        "--registry".to_string(),
        registry.to_string_lossy().into_owned(),
    ];
    if let Some(keys) = keys {
        args.push("--keys".to_string());
        args.push(keys.to_string_lossy().into_owned());
    }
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
    let report = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    (
        out.status.code().unwrap_or(-1),
        report,
        String::from_utf8_lossy(&out.stderr).to_string(),
    )
}

/// 读一格文本，用来核对落库的值。
async fn text(path: &Path, sql: &str) -> String {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open db");
    let value = sqlx::query_scalar::<_, String>(sqlx::AssertSqlSafe(sql))
        .fetch_one(&pool)
        .await
        .expect("text");
    pool.close().await;
    value
}
/// 写前守卫：库缺一列时 apply 与 --plan 都拒绝（退出码 4、write_blocked），库保持原样——
/// 不写数据，也不建审计表。
#[tokio::test]
async fn admin_apply_refuses_to_write_into_mismatched_registry() {
    let registry = build_registry_db(&[]).await;
    exec_db(
        &registry.path,
        "ALTER TABLE endpoints DROP COLUMN max_output_tokens",
    )
    .await;
    let doc = json!({
        "change_id": "c_schema_block",
        "actor": "admin",
        "reason": "test",
        "ops": [
            {"op": "provider.upsert", "id": "px", "name": "P", "credential_ref": "PX_API_KEY", "enabled": true},
            {"op": "endpoint.upsert", "id": "ex", "provider_id": "px", "model_name": "m",
             "native_format": "anthropic_messages", "upstream_model": "m",
             "base_url": "https://api.example.com", "model_kind": "chat", "priority": 1, "enabled": true}
        ]
    });
    let providers_before = count(&registry.path, "SELECT count(*) FROM providers").await;

    for plan_only in [true, false] {
        let (code, report, stderr) = run_apply(&registry.path, &doc, plan_only).await;
        assert_eq!(code, 4, "stderr: {stderr}");
        assert_eq!(report["ok"], false);
        assert_eq!(report["write_blocked"], "schema_mismatch");
        assert_eq!(report["mode"], if plan_only { "plan" } else { "apply" });
        let errors = report["errors"].as_array().expect("errors list");
        let text = errors.first().and_then(|e| e.as_str()).unwrap_or_default();
        assert!(text.contains("已禁止写入"), "{text}");
        assert!(
            text.contains("endpoints.max_output_tokens"),
            "要指名道姓: {text}"
        );
    }

    assert_eq!(
        count(
            &registry.path,
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = 'admin_changes'"
        )
        .await,
        0,
        "被拒绝的写入不得留下审计表"
    );
    assert_eq!(
        count(&registry.path, "SELECT count(*) FROM providers").await,
        providers_before,
        "被拒绝的写入不得改动数据"
    );
    assert_eq!(
        count(&registry.path, "SELECT count(*) FROM endpoints").await,
        0
    );
}

/// 只配了登记库：密钥库如实写未配置，写入照常放行。
#[tokio::test]
async fn schema_handles_a_registry_only_gateway() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["registry"]["compatible"], true);
    assert_eq!(body["keys"]["configured"], false);
    assert_eq!(body["write_allowed"], true);
}

/// 只配了密钥库（单上游 + 虚拟密钥）：登记库如实写未配置，写入不放行。
#[tokio::test]
async fn schema_handles_a_keys_only_gateway() {
    let (_up, base) = mock_upstream().await;
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["keys"]["compatible"], true);
    assert_eq!(body["registry"]["configured"], false);
    assert_eq!(body["write_allowed"], false);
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

/// M2.1 / M2.2：展示列不在所需清单里——缺了照样能写其它字段，想写展示字段就被拒绝并指名缺的列；
/// 补齐之后能存，且只改展示字段的变更不要求重载。
#[tokio::test]
async fn display_fields_are_written_only_when_the_registry_has_them() {
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let providers_before = count(&registry.path, "SELECT count(*) FROM providers").await;
    let icon = json!({
        "change_id": "c_display_icon", "actor": "admin", "reason": "test",
        "ops": [{"op": "provider.upsert", "id": "px", "name": "P",
                 "credential_ref": "PX_API_KEY", "enabled": true, "logo": "bolt"}]
    });

    // 缺列：拒绝并指名，库不动
    let (code, report, _) = run_apply(&registry.path, &icon, false).await;
    assert_eq!(code, 2, "{report}");
    assert!(
        errors_of(&report).contains("providers.logo、providers.logo_color"),
        "{}",
        errors_of(&report)
    );
    assert_eq!(
        count(&registry.path, "SELECT count(*) FROM providers").await,
        providers_before,
        "缺列的库不得被改动"
    );

    // 不带展示字段的变更照常
    let plain = json!({
        "change_id": "c_display_plain", "actor": "admin", "reason": "test",
        "ops": [{"op": "provider.upsert", "id": "px", "name": "P",
                 "credential_ref": "PX_API_KEY", "enabled": true}]
    });
    let (code, report, stderr) = run_apply(&registry.path, &plain, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");

    // 补齐展示列（模拟按建表脚本升级过的库）
    for stmt in [
        "ALTER TABLE providers ADD COLUMN logo TEXT",
        "ALTER TABLE providers ADD COLUMN logo_color TEXT",
        "ALTER TABLE endpoints ADD COLUMN input_modalities TEXT",
        "ALTER TABLE endpoints ADD COLUMN effort_levels TEXT",
        "ALTER TABLE endpoints ADD COLUMN effort_default TEXT",
    ] {
        exec_db(&registry.path, stmt).await;
    }

    // 只改图标与主题色：预览就说不用重载，落库后值对得上
    let recolor = json!({
        "change_id": "c_display_recolor", "actor": "admin", "reason": "test",
        "ops": [{"op": "provider.upsert", "id": "px", "name": "P",
                 "credential_ref": "PX_API_KEY", "enabled": true,
                 "logo": "bolt", "logo_color": "#4D6BFE"}]
    });
    let (code, planned, _) = run_apply(&registry.path, &recolor, true).await;
    assert_eq!(code, 0, "{planned}");
    assert_eq!(planned["reload_required"], false);
    let (code, applied, stderr) = run_apply(&registry.path, &recolor, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {applied}");
    assert_eq!(applied["reload_required"], false);
    assert_eq!(
        text(&registry.path, "SELECT logo FROM providers WHERE id = 'px'").await,
        "bolt"
    );
    assert_eq!(
        text(
            &registry.path,
            "SELECT logo_color FROM providers WHERE id = 'px'"
        )
        .await,
        "#4D6BFE"
    );

    // 接入点的三项元数据：新建接入点要重载；之后只改默认档位，不用
    let endpoint = |change_id: &str, default: &str| {
        json!({
            "change_id": change_id, "actor": "admin", "reason": "test",
            "ops": [{"op": "endpoint.upsert", "id": "ex", "provider_id": "px",
                     "model_name": "m", "native_format": "anthropic_messages",
                     "upstream_model": "m", "base_url": "https://api.example.com",
                     "model_kind": "chat", "priority": 1, "enabled": true,
                     "input_modalities": ["text", "image"],
                     "effort_levels": ["low", "high"], "effort_default": default}]
        })
    };
    let (code, created, stderr) =
        run_apply(&registry.path, &endpoint("c_display_ep_1", "high"), false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {created}");
    assert_eq!(created["reload_required"], true, "新建接入点要重载");
    assert_eq!(
        text(
            &registry.path,
            "SELECT input_modalities FROM endpoints WHERE id = 'ex'"
        )
        .await,
        "[\"text\",\"image\"]"
    );
    let (code, retuned, stderr) =
        run_apply(&registry.path, &endpoint("c_display_ep_2", "low"), false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {retuned}");
    assert_eq!(retuned["reload_required"], false, "只改默认档位不用重载");
    assert_eq!(
        text(
            &registry.path,
            "SELECT effort_default FROM endpoints WHERE id = 'ex'"
        )
        .await,
        "low"
    );
}

/// M1.1：改身份库必须给 --keys；一个变更只能动一个库；身份库结构不齐先拦下，两个库都保持原样。
#[tokio::test]
async fn admin_apply_checks_the_keys_store_and_keeps_one_store_per_change() {
    let registry = build_registry_db(&[]).await;
    let keys = build_key_db("k", &[], None).await;
    let org_only = json!({
        "change_id": "c_keys_1", "actor": "admin", "reason": "test",
        "ops": [{"op": "org.upsert", "id": "o2", "tenant_id": "t1",
                 "kind": "external", "enabled": true}]
    });

    // 没给 --keys：拒绝
    let (code, report, _) = run_apply(&registry.path, &org_only, false).await;
    assert_eq!(code, 2, "{report}");
    assert!(
        errors_of(&report).contains("--keys"),
        "{}",
        errors_of(&report)
    );

    // 一个变更同时动两个库：拒绝
    let mixed = json!({
        "change_id": "c_keys_2", "actor": "admin", "reason": "test",
        "ops": [{"op": "org.disable", "id": "o1"},
                {"op": "provider.upsert", "id": "px", "name": "P",
                 "credential_ref": "PX_API_KEY", "enabled": true}]
    });
    let (code, report, _) = run_apply_on(&registry.path, Some(&keys.path), &mixed, false).await;
    assert_eq!(code, 2, "{report}");
    assert!(
        errors_of(&report).contains("只能动一个库"),
        "{}",
        errors_of(&report)
    );

    // 身份库结构不齐：退出码 4，两个库都保持原样——不写数据，也不建审计表
    exec_db(&keys.path, "DROP TABLE users;").await;
    let orgs_before = count(&keys.path, "SELECT count(*) FROM organizations").await;
    let (code, report, stderr) =
        run_apply_on(&registry.path, Some(&keys.path), &org_only, false).await;
    assert_eq!(code, 4, "stderr: {stderr}; {report}");
    assert_eq!(report["write_blocked"], "schema_mismatch");
    let joined = errors_of(&report);
    assert!(joined.contains("身份库"), "{joined}");
    assert!(joined.contains("users"), "{joined}");
    assert_eq!(
        count(&keys.path, "SELECT count(*) FROM organizations").await,
        orgs_before
    );
    assert_eq!(
        count(
            &registry.path,
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = 'admin_changes'"
        )
        .await,
        0,
        "被拦下的写入不得留下审计表"
    );

    // 补回缺的表：写入放行，不用重载；审计记在登记库，分类是权限
    exec_db(
        &keys.path,
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
    )
    .await;
    let (code, report, stderr) =
        run_apply_on(&registry.path, Some(&keys.path), &org_only, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["reload_required"], false);
    assert_eq!(
        count(
            &keys.path,
            "SELECT count(*) FROM organizations WHERE id = 'o2' AND enabled = 1"
        )
        .await,
        1
    );
    assert_eq!(
        text(
            &registry.path,
            "SELECT category FROM admin_changes WHERE change_id = 'c_keys_1'"
        )
        .await,
        "permission"
    );
}

/// 带了 --keys 但文档只动登记库：照旧走登记库路径，身份库坏不坏都不关它的事。
#[tokio::test]
async fn a_keys_store_flag_does_not_hijack_registry_only_changes() {
    let registry = build_registry_db(&[]).await;
    let keys = build_key_db("k", &[], None).await;
    exec_db(&keys.path, "DROP TABLE users;").await;
    let doc = json!({
        "change_id": "c_keys_flag", "actor": "admin", "reason": "test",
        "ops": [{"op": "provider.upsert", "id": "px", "name": "P",
                 "credential_ref": "PX_API_KEY", "enabled": true}]
    });
    let (code, report, stderr) = run_apply_on(&registry.path, Some(&keys.path), &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(
        count(
            &registry.path,
            "SELECT count(*) FROM providers WHERE id = 'px'"
        )
        .await,
        1
    );
}

// ─── 议题 #40：库结构只读展示、最近迁移时间与写前拦截 ─────────────────────────

fn file_bytes(path: &Path) -> Vec<u8> {
    std::fs::read(path).expect("read db file")
}

/// 审计表的逐行快照，用来核对被拒绝的写入没留下任何审计变化。
async fn audit_snapshot(path: &Path) -> Vec<String> {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open db for audit snapshot");
    let rows = sqlx::query(
        "SELECT change_id || '|' || ts || '|' || result || '|' || category || '|' || detail || '|' || ops_json
         FROM admin_changes ORDER BY change_id",
    )
    .fetch_all(&pool)
    .await
    .expect("read admin_changes");
    pool.close().await;
    rows.iter()
        .map(|row| row.try_get::<String, _>(0).expect("audit snapshot row"))
        .collect()
}

/// 给库补一张 schema_migrations 表并写入一条真实迁移记录。
async fn seed_real_migration(path: &Path, version: i64, name: &str, applied_at: &str) {
    exec_db(
        path,
        &format!(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
             INSERT INTO schema_migrations VALUES ({version}, '{name}', '{applied_at}');"
        ),
    )
    .await;
}

/// AC-1：两库结构齐全且都真实迁移过：各报结构齐全、缺失为空、可写性只看登记库，
/// 最近迁移时间与库记录一致；只读查看不改变两个库文件。
#[tokio::test]
async fn schema_reports_complete_stores_with_real_migration_times_read_only() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    exec_db(
        &registry.path,
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
         INSERT INTO schema_migrations VALUES
           (10, 'quota scopes', '2026-12-20T00:00:00Z'),
           (11, 'display columns', '2026-12-27T08:00:00Z');",
    )
    .await;
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    exec_db(
        &keys.path,
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
         INSERT INTO schema_migrations VALUES
           (12, 'virtual key alias', '2026-12-21T00:00:00Z'),
           (13, 'identity model', '2026-12-27T09:15:00Z');",
    )
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let registry_before = file_bytes(&registry.path);
    let keys_before = file_bytes(&keys.path);
    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["write_allowed"], true);

    let reg = &body["registry"];
    assert_eq!(reg["configured"], true);
    assert_eq!(reg["compatible"], true);
    assert_eq!(reg["missing"], json!([]));
    assert_eq!(reg["migration_version"], 11);
    assert_eq!(reg["last_migration_at"], "2026-12-27T08:00:00Z");

    let store = &body["keys"];
    assert_eq!(store["configured"], true);
    assert_eq!(store["compatible"], true);
    assert_eq!(store["missing"], json!([]));
    assert_eq!(store["migration_version"], 13);
    assert_eq!(store["last_migration_at"], "2026-12-27T09:15:00Z");

    assert_eq!(
        file_bytes(&registry.path),
        registry_before,
        "只读查看不得改动登记库"
    );
    assert_eq!(
        file_bytes(&keys.path),
        keys_before,
        "只读查看不得改动密钥库"
    );
}

/// AC-2：登记库缺一列时逐项列出缺项并禁止写入，另一库照常显示齐全和自己的最近迁移时间。
#[tokio::test]
async fn schema_lists_registry_missing_column_while_keys_stays_complete() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    seed_real_migration(&keys.path, 13, "identity model", "2026-12-27T09:15:00Z").await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    exec_db(
        &registry.path,
        "ALTER TABLE endpoints DROP COLUMN max_output_tokens",
    )
    .await;

    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    let reg = &body["registry"];
    assert_eq!(reg["compatible"], false);
    assert_eq!(reg["missing"], json!(["endpoints.max_output_tokens"]));
    assert_eq!(body["write_allowed"], false, "登记库不齐就不允许写入");

    let store = &body["keys"];
    assert_eq!(store["compatible"], true);
    assert_eq!(store["missing"], json!([]));
    assert_eq!(store["last_migration_at"], "2026-12-27T09:15:00Z");
}

/// AC-2：密钥库缺表与缺列都逐项列出，登记库结构正常与最近迁移时间不受影响，仍可写入。
#[tokio::test]
async fn schema_lists_keys_missing_table_and_column_while_registry_stays_complete() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    seed_real_migration(
        &registry.path,
        11,
        "display columns",
        "2026-12-27T08:00:00Z",
    )
    .await;
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    exec_db(
        &keys.path,
        "DROP TABLE users; ALTER TABLE agents DROP COLUMN kill_switch;",
    )
    .await;

    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    let reg = &body["registry"];
    assert_eq!(reg["compatible"], true);
    assert_eq!(reg["missing"], json!([]));
    assert_eq!(reg["last_migration_at"], "2026-12-27T08:00:00Z");
    assert_eq!(body["write_allowed"], true);

    let store = &body["keys"];
    assert_eq!(store["compatible"], false);
    assert_eq!(store["missing"], json!(["users", "agents.kill_switch"]));
}

/// AC-3：登记库缺列时，预览（含预览通过后库被改坏再提交）与提交都被拒绝；
/// 提示指向登记库与本二进制，两库数据和审计记录保持原样。
#[tokio::test]
async fn registry_schema_mismatch_blocks_preview_and_apply_without_touching_stores_or_audit() {
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let seed = json!({
        "change_id": "c_ac3_seed", "actor": "admin", "reason": "seed audit",
        "ops": [{"op": "provider.upsert", "id": "seeded", "name": "Seeded",
                 "credential_ref": "DEEPSEEK_API_KEY", "enabled": true}]
    });
    let (code, report, stderr) = run_apply(&registry.path, &seed, false).await;
    assert_eq!(code, 0, "seed apply failed: {stderr}; {report}");
    assert_eq!(
        count(&registry.path, "SELECT count(*) FROM admin_changes").await,
        1
    );

    let blocked_doc = json!({
        "change_id": "c_ac3_block", "actor": "admin", "reason": "test",
        "ops": [{"op": "provider.upsert", "id": "should-not-land", "name": "Blocked",
                 "credential_ref": "DEEPSEEK_API_KEY", "enabled": true}]
    });
    let (code, preview, stderr) = run_apply(&registry.path, &blocked_doc, true).await;
    assert_eq!(code, 0, "healthy preview failed: {stderr}; {preview}");
    assert_eq!(preview["ok"], true);

    // 预览通过后库被改坏，再提交同一份变更。
    exec_db(
        &registry.path,
        "ALTER TABLE endpoints DROP COLUMN max_output_tokens",
    )
    .await;
    let registry_before = file_bytes(&registry.path);
    let keys_before = file_bytes(&keys.path);
    let audit_before = audit_snapshot(&registry.path).await;
    let providers_before = count(&registry.path, "SELECT count(*) FROM providers").await;
    let endpoints_before = count(&registry.path, "SELECT count(*) FROM endpoints").await;
    let expected = "登记库结构与本二进制不匹配，已禁止写入（缺：endpoints.max_output_tokens）";

    for plan_only in [true, false] {
        let (code, report, stderr) = run_apply(&registry.path, &blocked_doc, plan_only).await;
        assert_eq!(code, 4, "stderr: {stderr}; {report}");
        assert_eq!(report["ok"], false);
        assert_eq!(report["write_blocked"], "schema_mismatch");
        assert_eq!(report["mode"], if plan_only { "plan" } else { "apply" });
        assert_eq!(report["errors"], json!([expected]));
    }

    // 经身份库的变更也先被登记库结构挡住，不能绕过。
    let keys_doc = json!({
        "change_id": "c_ac3_keys_block", "actor": "admin", "reason": "test",
        "ops": [{"op": "org.upsert", "id": "o2", "tenant_id": "t1",
                 "kind": "external", "enabled": true}]
    });
    for plan_only in [true, false] {
        let (code, report, stderr) =
            run_apply_on(&registry.path, Some(&keys.path), &keys_doc, plan_only).await;
        assert_eq!(code, 4, "stderr: {stderr}; {report}");
        assert_eq!(report["ok"], false);
        assert_eq!(report["write_blocked"], "schema_mismatch");
        assert_eq!(report["errors"], json!([expected]));
    }

    assert_eq!(
        file_bytes(&registry.path),
        registry_before,
        "被拒后登记库不得变化"
    );
    assert_eq!(file_bytes(&keys.path), keys_before, "被拒后身份库不得变化");
    assert_eq!(
        audit_snapshot(&registry.path).await,
        audit_before,
        "被拒后审计记录不得变化"
    );
    assert_eq!(
        count(&registry.path, "SELECT count(*) FROM providers").await,
        providers_before
    );
    assert_eq!(
        count(&registry.path, "SELECT count(*) FROM endpoints").await,
        endpoints_before
    );
}

/// AC-4：登记库正常、身份库缺表与缺列时，写入身份库的预览与提交都被拒绝，
/// 提示指向身份库与本二进制，两库与审计记录不变；只改登记库的变更不受影响。
#[tokio::test]
async fn keys_schema_mismatch_blocks_preview_and_apply_without_touching_stores_or_audit() {
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let keys = build_key_db("k", &[], None).await;
    let seed = json!({
        "change_id": "c_ac4_seed", "actor": "admin", "reason": "seed audit",
        "ops": [{"op": "provider.upsert", "id": "seeded", "name": "Seeded",
                 "credential_ref": "DEEPSEEK_API_KEY", "enabled": true}]
    });
    let (code, report, stderr) = run_apply(&registry.path, &seed, false).await;
    assert_eq!(code, 0, "seed apply failed: {stderr}; {report}");

    exec_db(
        &keys.path,
        "DROP TABLE users; ALTER TABLE agents DROP COLUMN kill_switch;",
    )
    .await;
    let registry_before = file_bytes(&registry.path);
    let keys_before = file_bytes(&keys.path);
    let audit_before = audit_snapshot(&registry.path).await;
    let orgs_before = count(&keys.path, "SELECT count(*) FROM organizations").await;
    let keys_doc = json!({
        "change_id": "c_ac4_block", "actor": "admin", "reason": "test",
        "ops": [{"op": "org.upsert", "id": "o2", "tenant_id": "t1",
                 "kind": "external", "enabled": true}]
    });
    let expected = "身份库结构与本二进制不匹配，已禁止写入（缺：users、agents.kill_switch）";

    for plan_only in [true, false] {
        let (code, report, stderr) =
            run_apply_on(&registry.path, Some(&keys.path), &keys_doc, plan_only).await;
        assert_eq!(code, 4, "stderr: {stderr}; {report}");
        assert_eq!(report["ok"], false);
        assert_eq!(report["write_blocked"], "schema_mismatch");
        assert_eq!(report["mode"], if plan_only { "plan" } else { "apply" });
        assert_eq!(report["errors"], json!([expected]));
    }

    assert_eq!(
        file_bytes(&registry.path),
        registry_before,
        "被拒后登记库不得变化"
    );
    assert_eq!(file_bytes(&keys.path), keys_before, "被拒后身份库不得变化");
    assert_eq!(
        audit_snapshot(&registry.path).await,
        audit_before,
        "被拒后审计记录不得变化"
    );
    assert_eq!(
        count(&keys.path, "SELECT count(*) FROM organizations").await,
        orgs_before
    );

    // 只改登记库的变更不受身份库缺项影响，带了 --keys 也不看身份库结构。
    let registry_only = json!({
        "change_id": "c_ac4_registry_only", "actor": "admin", "reason": "test",
        "ops": [{"op": "provider.upsert", "id": "registry-only", "name": "Registry Only",
                 "credential_ref": "DEEPSEEK_API_KEY", "enabled": true}]
    });
    let (code, report, stderr) =
        run_apply_on(&registry.path, Some(&keys.path), &registry_only, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(
        count(
            &registry.path,
            "SELECT count(*) FROM providers WHERE id = 'registry-only'"
        )
        .await,
        1
    );
    assert_eq!(
        file_bytes(&keys.path),
        keys_before,
        "只改登记库不得碰身份库"
    );
}

/// AC-5：密钥库未配置显示未配置；已配置但启动后文件被移走显示打不开与原因，
/// 登记库状态与最近迁移时间照常，路径不被创建。
#[tokio::test]
async fn schema_reports_missing_keys_as_unconfigured_or_unopenable_without_creating_file() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    seed_real_migration(
        &registry.path,
        11,
        "display columns",
        "2026-12-27T08:00:00Z",
    )
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();

    // 1) 未配置密钥库：登记库照常报告，密钥库为未配置。
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["registry"]["configured"], true);
    assert_eq!(body["registry"]["compatible"], true);
    assert_eq!(
        body["registry"]["last_migration_at"],
        "2026-12-27T08:00:00Z"
    );
    assert_eq!(body["write_allowed"], true);
    assert_eq!(body["keys"]["configured"], false);
    assert_eq!(body["keys"]["compatible"], Value::Null);
    assert!(body["keys"]["error"].is_null());
    assert!(body["keys"].get("gateway_sees").is_none());
    drop(gw);

    // 2) 已配置但服务启动后把库文件移走：打不开，给原因，不创建空文件。
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    std::fs::remove_file(&keys.path).expect("move keys file away after startup");

    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert!(!keys.path.exists(), "只读探测不得把库建出来");
    let store = &body["keys"];
    assert_eq!(store["configured"], true);
    assert_eq!(store["compatible"], Value::Null);
    assert_eq!(store["missing"], json!([]));
    let error = store["error"].as_str().expect("unopenable reason");
    assert!(!error.is_empty());
    assert!(!error.contains(&keys_path), "错误文案不含路径: {error}");
    assert_eq!(body["registry"]["compatible"], true);
    assert_eq!(
        body["registry"]["last_migration_at"],
        "2026-12-27T08:00:00Z"
    );
    assert_eq!(body["write_allowed"], true);
    drop(gw);
}

/// 按身份库建表脚本建一个库（含脚本写入的初始化记录）。
async fn build_identity_db_from_script() -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-identity-script-{}.db",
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
        .expect("open identity script db");
    let script = include_str!("../../aigateway-admin/scripts/identity-schema.sql");
    let cleaned: String = script
        .lines()
        .filter(|line| !line.trim_start().starts_with("--"))
        .collect::<Vec<_>>()
        .join("\n");
    for statement in cleaned.split(';') {
        let statement = statement.trim();
        if statement.is_empty() {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(statement))
            .execute(&pool)
            .await
            .unwrap_or_else(|error| panic!("身份库建表语句失败：{statement}：{error}"));
    }
    pool.close().await;
    TempDb { path }
}

/// AC-7：初始化脚本写入的记录是初始化标记（name=__schema_init__、applied_at 为空），
/// 不算真实迁移：版本仍报 14，最近迁移时间为空；有真实迁移记录后按最大版本返回真实时间。
#[tokio::test]
async fn schema_shows_real_migration_time_and_hides_initialization_marker() {
    let (_up, base) = mock_upstream().await;
    let keys = build_identity_db_from_script().await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let before = file_bytes(&keys.path);
    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    let store = &body["keys"];
    assert_eq!(store["configured"], true);
    assert_eq!(store["compatible"], true, "初始化脚本建库结构齐全");
    assert_eq!(store["migration_version"], 14, "初始化记录仍报结构版本");
    assert!(
        store["last_migration_at"].is_null(),
        "初始化标记不算真实迁移，不得显示建库固定时间或其他非迁移时间: {store}"
    );
    assert_eq!(file_bytes(&keys.path), before, "只读查看不改库");

    let (name, applied_at): (String, String) =
        sqlx::query_as("SELECT name, applied_at FROM schema_migrations WHERE version = 14")
            .fetch_one(
                &SqlitePoolOptions::new()
                    .max_connections(1)
                    .connect_with(SqliteConnectOptions::new().filename(&keys.path))
                    .await
                    .expect("open keys db"),
            )
            .await
            .expect("初始化记录行");
    assert_eq!(name, "__schema_init__");
    assert!(
        applied_at.is_empty(),
        "初始化记录不写迁移时间: {applied_at:?}"
    );

    // 真实迁移记录与初始化标记并存：取版本最大的真实迁移时间。
    exec_db(
        &keys.path,
        "INSERT INTO schema_migrations (version, name, applied_at)
         VALUES (15, 'real migration', '2026-12-28T10:00:00Z');",
    )
    .await;
    let (status, body, _) = get_schema(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    let store = &body["keys"];
    assert_eq!(store["migration_version"], 15);
    assert_eq!(store["last_migration_at"], "2026-12-28T10:00:00Z");
}
