use super::org_write_tests::{audit_column, audit_rows, change, registry_pool};
use super::*;

/// 密钥表上签发用得到的可选列，建库脚本建全的形态。
const ALL_KEY_COLUMNS: &[&str] = &[
    "default_project_id",
    "default_application_id",
    "default_tool_id",
    "expires_at",
    "key_prefix",
    "created_at",
    "note",
    "allowed_models",
    "blocked",
    "key_alias",
];
/// 明文的固定开头：这组测试的主体都在租户 t1。
const PLAIN_HEAD: &str = "agw-t1-";

/// 身份库：密钥表除核心五列外，按参数补可选列。
async fn keys_pool(columns: &[&str]) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal', login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active')",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE dictionary_entries (kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id))",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    for column in columns {
        sqlx::query(sqlx::AssertSqlSafe(format!(
            "ALTER TABLE virtual_keys ADD COLUMN {column} TEXT"
        )))
        .execute(&pool)
        .await
        .unwrap();
    }
    pool
}

/// 种一对启用的组织与用户（含组织成员关系），租户 t1。
async fn seed_pair(pool: &SqlitePool, org: &str, subject: &str) {
    sqlx::query(
            "INSERT OR IGNORE INTO organizations (id, tenant_id, kind, enabled) VALUES (?1, 't1', 'internal', 1)",
        )
        .bind(org)
        .execute(pool)
        .await
        .unwrap();
    sqlx::query(
            "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES (?1, 't1', 'internal', 1, 'active')",
        )
        .bind(subject)
        .execute(pool)
        .await
        .unwrap();
    sqlx::query(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?1, ?2, 'org_member', 1)",
        )
        .bind(subject)
        .bind(org)
        .execute(pool)
        .await
        .unwrap();
}

fn create_in(subject_id: &str, org_id: &str) -> Op {
    Op::KeyCreate {
        user_id: Some(subject_id.into()),
        team_id: None,
        organization_id: Some(org_id.into()),
        agent_id: None,
        service_account: false,
        id: None,
        project_id: None,
        application_id: None,
        tool_id: None,
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
    }
}

fn revoke(id: &str) -> Op {
    Op::KeyRevoke { id: id.into() }
}

/// 报告里每一条带明文的改动，按顺序取出明文。单测里唯一一处 `expose()`：
/// 明文只用来核对形状、哈希与「别处有没有它」，断言信息里不带它。
fn plaintexts_of(report: &Report) -> Vec<String> {
    report
        .changes
        .iter()
        .filter_map(|change| change.secret.as_ref())
        .map(|secret| secret.expose().to_string())
        .collect()
}

fn no_plaintext(report: &Report) -> bool {
    report.changes.iter().all(|change| change.secret.is_none())
}

async fn count_keys(pool: &SqlitePool) -> i64 {
    sqlx::query("SELECT COUNT(*) AS n FROM virtual_keys")
        .fetch_one(pool)
        .await
        .map(|row| row.get::<i64, _>("n"))
        .unwrap_or(0)
}

/// 密钥行的核心列：(租户, 主体, 哈希, 启用)。
async fn key_row_core(pool: &SqlitePool, id: &str) -> Option<(String, String, String, bool)> {
    let row = sqlx::query(
        "SELECT tenant_id, COALESCE(user_id, team_id, agent_id, '') AS subject_id, key_hash, enabled FROM virtual_keys WHERE id = ?1",
    )
    .bind(id)
    .fetch_optional(pool)
    .await
    .unwrap()?;
    Some((
        row.get::<String, _>("tenant_id"),
        row.get::<String, _>("subject_id"),
        row.get::<String, _>("key_hash"),
        row.get::<i64, _>("enabled") != 0,
    ))
}

/// 密钥行某个文本列的值。只在建了这一列的库里用——没有这一列时 SQLite 会报错。
async fn key_text(pool: &SqlitePool, id: &str, column: &str) -> Option<String> {
    let sql = format!("SELECT {column} FROM virtual_keys WHERE id = ?1");
    let row = sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()?;
    row.get::<Option<String>, _>(column)
}

/// 签发落库：哈希对得上明文、前缀、创建时间、到期换算成协调世界时、默认项目、备注；
/// 差异里没有哈希，审计里既没有明文也没有哈希。
#[tokio::test]
async fn issuing_lands_the_row_and_hands_out_the_plaintext_once() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert_eq!(
        display.key,
        KeyColumns {
            project: true,
            application: true,
            tool: true,
            expires_at: true,
            key_prefix: true,
            created_at: true,
            note: true,
            allowed_models: true,
            blocked: true,
            key_alias: true,
            user: true,
            organization: true,
            team: true,
            owner_project: true,
            agent: true,
            service_account: true,
            metadata: false,
        }
    );
    seed_pair(&keys, "org-fin", "svc-pay").await;
    sqlx::query("INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('team-fin', 't1', 'org-fin', 1)").execute(&keys).await.unwrap();
    sqlx::query("INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('team-fin', 'svc-pay', 'admin', 1)").execute(&keys).await.unwrap();
    sqlx::query("INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('payment-gateway', 't1', 'team-fin', 1)").execute(&keys).await.unwrap();
    sqlx::query("INSERT INTO dictionary_entries (kind, id, tenant_id, enabled) VALUES ('application', 'payment-ui', 't1', 1)").execute(&keys).await.unwrap();
    sqlx::query("INSERT INTO dictionary_entries (kind, id, tenant_id, enabled) VALUES ('tool', 'billing-bot', 't1', 1)").execute(&keys).await.unwrap();

    let issued = apply_keys(
        &registry,
        &keys,
        &change(
            "c_key_1",
            vec![Op::KeyCreate {
                user_id: Some("svc-pay".into()),
                team_id: Some("team-fin".into()),
                organization_id: Some("org-fin".into()),
                agent_id: None,
                service_account: false,
                id: None,
                project_id: Some(" payment-gateway ".into()),
                application_id: Some(" payment-ui ".into()),
                tool_id: Some(" billing-bot ".into()),
                expires_at: Some("2999-12-31T23:59:59+08:00".into()),
                note: Some("支付服务".into()),
                allowed_models: None,
                key_alias: None,
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(issued.ok, "{:?}", issued.errors);
    assert_eq!(issued.exit_code, EXIT_OK);
    assert!(!issued.replayed);
    assert!(!issued.reload_required, "身份库的改动不用重载");
    assert!(issued.notes.is_none(), "第一次成功应用不带提示");
    assert_eq!(issued.changes.len(), 1);
    assert_eq!(issued.changes[0].op, "key.create");

    // 明文的形状：agw-<租户编号>-<64 位小写十六进制>
    let plains = plaintexts_of(&issued);
    assert_eq!(plains.len(), 1, "签发成功恰好交出一份明文");
    let plain = &plains[0];
    assert!(plain.starts_with(PLAIN_HEAD), "明文应以租户前缀开头");
    let random = &plain[PLAIN_HEAD.len()..];
    assert_eq!(random.len(), KEY_RANDOM_HEX_CHARS);
    assert!(
        random
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)),
        "随机部分应是十六进制"
    );

    // 编号由变更号推出来：vk_ 加 12 位十六进制
    let id = &issued.changes[0].id;
    assert!(id.starts_with("vk_") && id.len() == 15, "编号形状不对");

    // 落库
    let (tenant, subject, hash, enabled) = key_row_core(&keys, id).await.unwrap();
    assert_eq!(tenant, "t1", "租户取自主体");
    assert_eq!(subject, "svc-pay");
    assert!(enabled);
    assert_eq!(
        hash,
        crate::identity::query_digest(plain.as_bytes()),
        "库里的哈希必须对得上明文"
    );
    let prefix = format!("{PLAIN_HEAD}{}", &random[..KEY_PREFIX_RANDOM_CHARS]);
    assert_eq!(
        key_text(&keys, id, "key_prefix").await.as_deref(),
        Some(prefix.as_str())
    );
    let created_at = key_text(&keys, id, "created_at").await.unwrap();
    let created = crate::time::unix_from_rfc3339(&created_at).expect("创建时间是规范写法");
    assert!((crate::time::unix_now() - created).abs() < 60);
    // 23:59:59+08:00 就是当天的 15:59:59Z
    assert_eq!(
        key_text(&keys, id, "expires_at").await.as_deref(),
        Some("2999-12-31T15:59:59Z")
    );
    assert_eq!(
        key_text(&keys, id, "note").await.as_deref(),
        Some("支付服务")
    );
    assert_eq!(
        key_text(&keys, id, "default_project_id").await.as_deref(),
        Some("payment-gateway"),
        "项目编号 trim 后落库"
    );
    assert_eq!(
        key_text(&keys, id, "default_application_id")
            .await
            .as_deref(),
        Some("payment-ui"),
        "应用编号 trim 后落库"
    );
    assert_eq!(
        key_text(&keys, id, "default_tool_id").await.as_deref(),
        Some("billing-bot"),
        "工具编号 trim 后落库"
    );

    // 差异：改前为空，改后是非机密视图，没有哈希
    assert!(issued.changes[0].before.is_none());
    let after = issued.changes[0].after.as_ref().unwrap();
    assert!(after.get("key_hash").is_none(), "差异里不得有哈希");
    assert_eq!(after["id"], id.as_str());
    assert_eq!(after["tenant_id"], "t1");
    assert_eq!(after["enabled"], true);
    assert_eq!(after["key_prefix"], prefix.as_str());
    assert_eq!(after["expires_at"], "2999-12-31T15:59:59Z");
    assert_eq!(after["created_at"], created_at.as_str());
    assert_eq!(after["default_project_id"], "payment-gateway");
    assert_eq!(after["default_application_id"], "payment-ui");
    assert_eq!(after["default_tool_id"], "billing-bot");

    // 审计：分类 key、已应用；没有明文也没有哈希
    assert_eq!(audit_column(&registry, "c_key_1", "category").await, "key");
    assert_eq!(
        audit_column(&registry, "c_key_1", "result").await,
        "applied"
    );
    for column in ["ops_json", "changes_json", "reason", "actor", "detail"] {
        let text = audit_column(&registry, "c_key_1", column).await;
        assert!(
            !text.contains(plain.as_str()) && !text.contains(&hash),
            "审计的 {column} 里不得有明文或哈希"
        );
    }
    let diff = audit_column(&registry, "c_key_1", "changes_json").await;
    assert!(
        diff.contains("key.create") && diff.contains("支付服务"),
        "{diff}"
    );
}

#[test]
fn key_values_are_shape_checked() {
    let with =
        |id: Option<&str>, project: Option<&str>, expires: Option<&str>, note: Option<&str>| {
            Op::KeyCreate {
                user_id: Some("u-1".into()),
                team_id: None,
                organization_id: Some("org-a".into()),
                agent_id: None,
                service_account: false,
                id: id.map(Into::into),
                project_id: project.map(Into::into),
                application_id: None,
                tool_id: None,
                expires_at: expires.map(Into::into),
                note: note.map(Into::into),
                allowed_models: None,
                key_alias: None,
            }
        };
    let errors = |op: &Op| validate_key(op).join("；");
    assert!(errors(&with(None, None, None, None)).is_empty());
    assert!(errors(&with(None, None, Some("2999-12-31T23:59:59+08:00"), None)).is_empty());
    assert!(errors(&with(None, None, Some("2999-12-31T23:59:59Z"), None)).is_empty());
    assert!(errors(&with(Some("vk_abc123def456"), None, None, None)).is_empty());
    assert!(errors(&with(None, Some("a/b:c.d-e_f9"), None, None)).is_empty());
    assert!(errors(&with(None, None, Some("2000-01-01T00:00:00Z"), None)).contains("已经过去"));
    assert!(errors(&with(None, None, Some("2999-12-31T23:59:59"), None)).contains("到期时间不合法"));
    assert!(
        errors(&with(None, None, Some("2999-12-31 23:59:59Z"), None)).contains("到期时间不合法")
    );
    assert!(
        errors(&with(None, None, Some("2999-02-30T00:00:00Z"), None)).contains("到期时间不合法")
    );
    assert!(
        errors(&with(None, None, Some("2999-12-31T23:59:59.000Z"), None))
            .contains("到期时间不合法")
    );
    let legacy_only = Op::KeyCreate {
        user_id: None,
        team_id: None,
        organization_id: None,
        agent_id: None,
        service_account: false,
        id: None,
        project_id: None,
        application_id: None,
        tool_id: None,
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
    };
    assert!(errors(&legacy_only).contains("密钥必须至少给"));
    let bad_user = Op::KeyCreate {
        user_id: Some("U 1".into()),
        team_id: None,
        organization_id: Some("org-a".into()),
        agent_id: None,
        service_account: false,
        id: None,
        project_id: None,
        application_id: None,
        tool_id: None,
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
    };
    assert!(errors(&bad_user).contains("user_id 非法"));
    assert!(errors(&with(Some("VK 1"), None, None, None)).contains("密钥 id 非法"));
    assert!(errors(&with(None, Some("has space"), None, None)).contains("project_id 非法"));
    let too_long = "p".repeat(65);
    assert!(errors(&with(None, Some(too_long.as_str()), None, None)).contains("project_id 非法"));
    assert!(errors(&with(None, Some(""), None, None)).contains("project_id 非法"));
    let with_application = Op::KeyCreate {
        user_id: Some("u-1".into()),
        team_id: None,
        organization_id: Some("org-a".into()),
        agent_id: None,
        service_account: false,
        id: None,
        project_id: None,
        application_id: Some("has space".into()),
        tool_id: None,
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
    };
    assert!(errors(&with_application).contains("application_id 非法"));
    let with_tool = Op::KeyCreate {
        user_id: Some("u-1".into()),
        team_id: None,
        organization_id: Some("org-a".into()),
        agent_id: None,
        service_account: false,
        id: None,
        project_id: None,
        application_id: None,
        tool_id: Some("has space".into()),
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
    };
    assert!(errors(&with_tool).contains("tool_id 非法"));
    let too_long_note = "长".repeat(MAX_NOTE_CHARS + 1);
    let fits = "长".repeat(MAX_NOTE_CHARS);
    assert!(errors(&with(None, None, None, Some(too_long_note.as_str()))).contains("备注最长"));
    assert!(errors(&with(None, None, None, Some(fits.as_str()))).is_empty());
    assert!(errors(&with(None, None, None, Some("备注\n换行"))).contains("控制字符"));
    assert!(
        validate_key(&revoke("vk_1")).is_empty(),
        "吊销没有自己的形状规则，编号在 validate_op 里查"
    );
    assert!(validate_op(&revoke("VK 1"), DisplayColumns::default())
        .join("；")
        .contains("id 非法"));
}

/// 用户不存在、已停用、组织已停用、组织不存在/不是成员：分别被拒并指名，库里不留密钥，审计记被拒绝。
#[tokio::test]
async fn issuing_requires_an_enabled_subject_under_an_enabled_org() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-on", "u-on").await;
    seed_pair(&keys, "org-on", "u-off").await;
    seed_pair(&keys, "org-off", "u-under-off").await;
    sqlx::query("UPDATE users SET enabled = 0, status = 'disabled' WHERE id = 'u-off'")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("UPDATE organizations SET enabled = 0 WHERE id = 'org-off'")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-nomember', 't1', 'internal', 1, 'active')")
        .execute(&keys)
        .await
        .unwrap();

    let cases = [
        ("c_key_13", "u-nope", "org-on", "用户不存在"),
        ("c_key_14", "u-off", "org-on", "用户已停用"),
        ("c_key_15", "u-under-off", "org-off", "组织已停用"),
        ("c_key_16", "u-on", "org-gone", "组织不存在"),
        ("c_key_16b", "u-nomember", "org-on", "还不是组织"),
    ];
    for (change_id, user_id, org_id, expected) in cases {
        let report = apply_keys(
            &registry,
            &keys,
            &change(change_id, vec![create_in(user_id, org_id)]),
            display,
        )
        .await
        .unwrap();
        assert!(!report.ok, "{user_id} 应当被拒");
        assert_eq!(report.exit_code, EXIT_INVALID);
        let text = report.errors.join("；");
        assert!(text.contains(expected), "{user_id}: {text}");
        assert!(
            text.contains(user_id) || text.contains(org_id),
            "要指名是哪个用户或组织：{text}"
        );
        assert!(no_plaintext(&report), "被拒绝的签发不交明文");
        assert_eq!(
            audit_column(&registry, change_id, "result").await,
            "rejected"
        );
    }
    assert_eq!(count_keys(&keys).await, 0, "被拒绝的变更不得留下密钥");

    let missing = apply_keys(
        &registry,
        &keys,
        &change("c_key_17", vec![create_in("u-nope", "org-on")]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert!(missing.errors.join("；").contains("用户不存在"));
}

/// 老库没有到期列：填了到期被拒并指名 virtual_keys.expires_at，不填照常签发；
/// 前缀、创建时间、备注三列也缺，缺哪列就不写哪列。
#[tokio::test]
async fn a_keys_store_without_the_expiry_column_rejects_expiry_but_issues_the_rest() {
    let registry = registry_pool().await;
    let keys = keys_pool(&[]).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert_eq!(
        display.key,
        KeyColumns {
            user: true,
            organization: true,
            team: true,
            owner_project: true,
            agent: true,
            service_account: true,
            ..KeyColumns::default()
        },
        "只有归属列，五个可选列都没有"
    );
    seed_pair(&keys, "org-old", "u-old").await;

    // 填了到期：预览和应用都拒绝，指名缺的列，库里不动
    let with_expiry = Op::KeyCreate {
        user_id: Some("u-old".into()),
        team_id: None,
        organization_id: Some("org-old".into()),
        agent_id: None,
        service_account: false,
        id: None,
        project_id: None,
        application_id: None,
        tool_id: None,
        expires_at: Some("2999-01-01T00:00:00Z".into()),
        note: None,
        allowed_models: None,
        key_alias: None,
    };
    let doc = change("c_key_18", vec![with_expiry.clone()]);
    let (preview, _) = plan_keys(&keys, &doc, display, false).await.unwrap();
    assert!(!preview.ok);
    assert!(preview
        .errors
        .iter()
        .any(|e| e.contains("virtual_keys.expires_at")));
    let blocked = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(!blocked.ok);
    assert_eq!(blocked.exit_code, EXIT_INVALID);
    assert!(
        blocked
            .errors
            .iter()
            .any(|e| e.contains("virtual_keys.expires_at")),
        "{:?}",
        blocked.errors
    );
    assert!(no_plaintext(&blocked));
    assert_eq!(count_keys(&keys).await, 0);

    // 不填到期、只带备注：照常签发；备注列也缺，就不写它
    let plain_issue = Op::KeyCreate {
        user_id: Some("u-old".into()),
        team_id: None,
        organization_id: Some("org-old".into()),
        agent_id: None,
        service_account: false,
        id: None,
        project_id: None,
        application_id: None,
        tool_id: None,
        expires_at: None,
        note: Some("备注".into()),
        allowed_models: None,
        key_alias: None,
    };
    let issued = apply_keys(
        &registry,
        &keys,
        &change("c_key_19", vec![plain_issue]),
        display,
    )
    .await
    .unwrap();
    assert!(issued.ok, "{:?}", issued.errors);
    let plains = plaintexts_of(&issued);
    assert_eq!(plains.len(), 1);
    let id = &issued.changes[0].id;
    let (_, _, hash, _) = key_row_core(&keys, id).await.unwrap();
    assert_eq!(hash, crate::identity::query_digest(plains[0].as_bytes()));
    let after = issued.changes[0].after.as_ref().unwrap();
    for absent in [
        "expires_at",
        "key_prefix",
        "created_at",
        "note",
        "default_project_id",
        "default_application_id",
        "default_tool_id",
    ] {
        assert!(
            after.get(absent).is_none(),
            "库里没有 {absent} 列，差异里也不该有它"
        );
    }
    assert_eq!(after["tenant_id"], "t1");
    assert_eq!(after["enabled"], true);

    // 填了默认项目而没有这一列：同样拒绝并指名
    sqlx::query("INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('team-old', 't1', 'org-old', 1)").execute(&keys).await.unwrap();
    sqlx::query("INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('proj', 't1', 'team-old', 1)").execute(&keys).await.unwrap();
    let with_project = Op::KeyCreate {
        user_id: None,
        team_id: Some("team-old".into()),
        organization_id: Some("org-old".into()),
        agent_id: None,
        service_account: false,
        id: None,
        project_id: Some("proj".into()),
        application_id: None,
        tool_id: None,
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
    };
    let report = apply_keys(
        &registry,
        &keys,
        &change("c_key_20", vec![with_project]),
        display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    assert!(report
        .errors
        .iter()
        .any(|e| e.contains("virtual_keys.default_project_id")));
    assert_eq!(count_keys(&keys).await, 1);

    // 填了默认应用 / 工具而没有对应列：同样拒绝并指名
    for (change_id, application, tool, column) in [
        (
            "c_key_20a",
            Some("app"),
            None,
            "virtual_keys.default_application_id",
        ),
        (
            "c_key_20b",
            None,
            Some("tool"),
            "virtual_keys.default_tool_id",
        ),
    ] {
        let op = Op::KeyCreate {
            user_id: Some("u-old".into()),
            team_id: None,
            organization_id: Some("org-old".into()),
            agent_id: None,
            service_account: false,
            id: None,
            project_id: None,
            application_id: application.map(Into::into),
            tool_id: tool.map(Into::into),
            expires_at: None,
            note: None,
            allowed_models: None,
            key_alias: None,
        };
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(!report.ok);
        assert!(
            report.errors.iter().any(|e| e.contains(column)),
            "{:?}",
            report.errors
        );
    }
    assert_eq!(count_keys(&keys).await, 1);
}

/// 密钥操作走身份库、审计记 key；给了分类就必须是 key；与组织、主体操作混在一份文档里拒绝。
#[test]
fn key_ops_are_keys_store_ops_audited_as_key_and_never_mixed_with_principals() {
    assert_eq!(
        store_usage(&change("c", vec![create_in("u1", "org-a")])),
        (false, true)
    );
    assert_eq!(
        store_usage(&change("c", vec![revoke("vk_1")])),
        (false, true)
    );
    assert_eq!(
        store_usage(&change(
            "c",
            vec![
                create_in("u1", "org-a"),
                Op::EndpointDisable { id: "ds-1".into() }
            ]
        )),
        (true, true),
        "同时动两个库的变更要能被认出来"
    );

    assert_eq!(
        category_of(&change("c", vec![create_in("u1", "org-a")])).unwrap(),
        "key"
    );
    assert_eq!(
        category_of(&change("c", vec![revoke("vk_1")])).unwrap(),
        "key"
    );
    assert_eq!(
        category_of(&change("c", vec![create_in("u1", "org-a"), revoke("vk_1")])).unwrap(),
        "key"
    );
    let mut labeled = change("c", vec![revoke("vk_1")]);
    labeled.kind = Some("key".into());
    assert_eq!(category_of(&labeled).unwrap(), "key");
    for wrong in ["config", "permission", "quota", "price", "reload"] {
        labeled.kind = Some(wrong.into());
        let error = category_of(&labeled).unwrap_err();
        assert!(error.contains("只能是 key"), "{wrong}: {error}");
    }

    // 密钥操作与组织、主体操作混在一份文档：拒绝，给不给 kind 都一样
    let mut mixed = change(
        "c",
        vec![revoke("vk_1"), Op::OrgDisable { id: "o1".into() }],
    );
    let error = category_of(&mixed).unwrap_err();
    assert!(error.contains("拆成两份"), "{error}");
    mixed.kind = Some("key".into());
    assert!(category_of(&mixed).is_err());
    mixed.kind = Some("permission".into());
    assert!(category_of(&mixed).is_err());
    // 反过来：组织、主体类变更仍然不能记成 key
    let mut mislabeled = change("c", vec![Op::OrgDisable { id: "o1".into() }]);
    mislabeled.kind = Some("key".into());
    assert!(category_of(&mislabeled)
        .unwrap_err()
        .contains("只能是 permission"));
}

/// 重放：已应用、内容相同 → replayed、退出码 0、不给明文、不新增行；内容不同 → 退出码 3，数据与审计都不动。
#[tokio::test]
async fn replaying_an_issued_change_hands_out_no_plaintext_and_adds_no_row() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-a", "u-a").await;
    let doc = change("c_key_21", vec![create_in("u-a", "org-a")]);
    let first = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(first.ok, "{:?}", first.errors);
    let plain = plaintexts_of(&first).remove(0);
    let (_, _, hash, _) = key_row_core(&keys, &first.changes[0].id).await.unwrap();

    let replay = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(replay.ok);
    assert!(replay.replayed);
    assert_eq!(replay.mode, "replay");
    assert_eq!(replay.exit_code, EXIT_OK);
    assert!(no_plaintext(&replay), "重放不返明文");
    assert!(replay.changes.is_empty(), "重放没有改动明细");
    let notes = replay.notes.clone().expect("重放要带一句提示");
    assert!(
        notes
            .iter()
            .any(|note| note.contains("明文只在第一次应用时给过")),
        "{notes:?}"
    );
    assert!(!notes.iter().any(|note| note.contains(&plain)));
    assert_eq!(count_keys(&keys).await, 1, "重放不新增行");
    assert_eq!(audit_rows(&registry).await, 1, "重放不新增审计行");
    assert_eq!(
        audit_column(&registry, "c_key_21", "result").await,
        "applied"
    );

    let other = change(
        "c_key_21",
        vec![create_in("u-a", "org-a"), create_in("u-a", "org-a")],
    );
    let conflict = apply_keys(&registry, &keys, &other, display).await.unwrap();
    assert!(!conflict.ok);
    assert_eq!(conflict.exit_code, EXIT_CONFLICT);
    assert!(no_plaintext(&conflict));
    assert_eq!(count_keys(&keys).await, 1, "冲突的一方可不能写数据");
    let (_, _, hash_after, _) = key_row_core(&keys, &first.changes[0].id).await.unwrap();
    assert_eq!(hash_after, hash);
    assert_eq!(
        audit_column(&registry, "c_key_21", "result").await,
        "applied"
    );
    assert_eq!(audit_rows(&registry).await, 1);
}

/// 补完：数据落了、审计停在「未完成」→ 把审计补成「已应用」，不给明文、不新增行。
/// 只占了位、数据没落的那种按首次写入继续，这一把的明文照给。
#[tokio::test]
async fn completing_an_interrupted_issuance_marks_it_applied_without_the_plaintext() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-b", "u-b").await;
    let doc = change("c_key_22", vec![create_in("u-b", "org-b")]);
    let first = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(first.ok, "{:?}", first.errors);
    let plain = plaintexts_of(&first).remove(0);
    let id = first.changes[0].id.clone();

    // 手工造出「数据落了、审计停在未完成」的现场
    sqlx::query("UPDATE admin_changes SET result = 'pending' WHERE change_id = 'c_key_22'")
        .execute(&registry)
        .await
        .unwrap();
    let completed = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(completed.ok, "{:?}", completed.errors);
    assert_eq!(completed.exit_code, EXIT_OK);
    assert!(!completed.replayed);
    assert_eq!(completed.mode, "apply");
    assert!(no_plaintext(&completed), "补完不返明文");
    assert!(completed.changes.is_empty());
    let notes = completed.notes.clone().expect("补完要带一句提示");
    assert!(
        notes.iter().any(|note| note.contains("补成「已应用」")),
        "{notes:?}"
    );
    assert_eq!(
        audit_column(&registry, "c_key_22", "result").await,
        "applied"
    );
    assert_eq!(audit_rows(&registry).await, 1);
    assert_eq!(count_keys(&keys).await, 1, "补完不新增行");
    let (_, _, hash, _) = key_row_core(&keys, &id).await.unwrap();
    assert_eq!(
        hash,
        crate::identity::query_digest(plain.as_bytes()),
        "库里还是原来那一把"
    );

    // 只占了位、数据没落：按首次写入继续
    let pending = change("c_key_23", vec![create_in("u-b", "org-b")]);
    ensure_audit(&registry).await.unwrap();
    let mut conn = registry.acquire().await.unwrap();
    Audit::new(
        &pending,
        &payload_hash(&pending),
        "key",
        "[]",
        RESULT_PENDING,
    )
    .insert(&mut conn, true)
    .await
    .unwrap();
    drop(conn);
    let resumed = apply_keys(&registry, &keys, &pending, display)
        .await
        .unwrap();
    assert!(resumed.ok, "{:?}", resumed.errors);
    assert_eq!(plaintexts_of(&resumed).len(), 1, "首次写入的明文照给");
    assert_eq!(count_keys(&keys).await, 2);
    assert_eq!(
        audit_column(&registry, "c_key_23", "result").await,
        "applied"
    );
}

/// 并发的两个进程签同一份变更：后到的在事务里撞编号（最后一道关），apply_keys 的收尾据此按重放处理，
/// 不把审计改写成「被拒绝」——数据在库里。
#[tokio::test]
async fn a_racing_duplicate_issuance_settles_as_a_replay_instead_of_a_rejection() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-c", "u-c").await;
    let doc = change("c_key_24", vec![create_in("u-c", "org-c")]);
    let first = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(first.ok, "{:?}", first.errors);
    let id = first.changes[0].id.clone();
    let hash = payload_hash(&doc);

    // 后到的那个进程：预览时编号还在，事务里才发现已被占用
    let late = KeyDraft {
        id: id.clone(),
        user_id: Some("u-c".into()),
        team_id: None,
        organization_id: Some("org-c".into()),
        agent_id: None,
        service_account: false,
        project_id: None,
        application_id: None,
        tool_id: None,
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
        sealed: Some(SealedKey::issue("t1")),
    };
    match write_keys(&keys, &doc, display, &[Some(late)]).await {
        KeysWrite::Rejected(message) => {
            assert!(message.contains("密钥编号已存在"), "{message}")
        }
        other => panic!("应当被拒，实际是 {other:?}"),
    }

    // 收尾：审计已是「已应用」、内容相同、密钥在库里 → 按重放处理，审计一行不改
    let mut conn = registry.acquire().await.unwrap();
    let settled = key_create_settled(&mut conn, &keys, &doc, &hash, "key")
        .await
        .unwrap()
        .expect("应当认出是重放");
    assert!(settled.replayed);
    assert!(no_plaintext(&settled));

    // 内容不同、没有审计行、数据没落：都不算，交回原来的路
    let other = change(
        "c_key_24",
        vec![create_in("u-c", "org-c"), create_in("u-c", "org-c")],
    );
    assert!(
        key_create_settled(&mut conn, &keys, &other, &payload_hash(&other), "key")
            .await
            .unwrap()
            .is_none()
    );
    let never = change("c_key_never", vec![create_in("u-c", "org-c")]);
    assert!(
        key_create_settled(&mut conn, &keys, &never, &payload_hash(&never), "key")
            .await
            .unwrap()
            .is_none()
    );
    let not_landed = change("c_key_25", vec![create_in("u-c", "org-c")]);
    Audit::new(
        &not_landed,
        &payload_hash(&not_landed),
        "key",
        "[]",
        RESULT_PENDING,
    )
    .insert(&mut conn, true)
    .await
    .unwrap();
    assert!(
        key_create_settled(
            &mut conn,
            &keys,
            &not_landed,
            &payload_hash(&not_landed),
            "key"
        )
        .await
        .unwrap()
        .is_none(),
        "只占了位、数据没落：不能记成已应用"
    );
    // 登记库的连接池只有一个连接：查审计之前先把它还回去
    drop(conn);

    assert_eq!(
        audit_column(&registry, "c_key_24", "result").await,
        "applied",
        "重放的收尾一行不改"
    );
    assert_eq!(count_keys(&keys).await, 1);
    assert_eq!(
        audit_column(&registry, "c_key_25", "result").await,
        "pending"
    );
    assert_eq!(audit_rows(&registry).await, 2, "只多了手工造的那一行未完成");
}

/// 调用方自带编号撞上已有密钥：拒绝，不按修改处理；预览与应用都拦下。
#[tokio::test]
async fn a_taken_key_id_is_rejected_instead_of_treated_as_an_update() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-d", "u-d").await;
    let first = apply_keys(
        &registry,
        &keys,
        &change("c_key_26", vec![create_in("u-d", "org-d")]),
        display,
    )
    .await
    .unwrap();
    assert!(first.ok);
    let id = first.changes[0].id.clone();
    let (_, _, hash, _) = key_row_core(&keys, &id).await.unwrap();

    let mut again = create_in("u-d", "org-d");
    if let Op::KeyCreate { id: taken, .. } = &mut again {
        *taken = Some(id.clone());
    }
    let doc = change("c_key_27", vec![again]);
    let (preview, _) = plan_keys(&keys, &doc, display, false).await.unwrap();
    assert!(!preview.ok);
    let rejected = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(!rejected.ok);
    assert_eq!(rejected.exit_code, EXIT_INVALID);
    assert!(rejected
        .errors
        .iter()
        .any(|e| e.contains("密钥编号已存在") && e.contains(&id)));
    assert!(no_plaintext(&rejected));
    assert_eq!(
        audit_column(&registry, "c_key_27", "result").await,
        "rejected"
    );
    assert_eq!(count_keys(&keys).await, 1, "已有的那把不能被改动");
    let (_, _, hash_after, _) = key_row_core(&keys, &id).await.unwrap();
    assert_eq!(hash_after, hash);
}

/// 同一份文档里两条签发操作：序号不同，编号不同，各给一份明文。
#[tokio::test]
async fn two_issuances_in_one_document_get_different_ids_and_secrets() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-e", "u-e").await;

    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_key_28",
            vec![create_in("u-e", "org-e"), create_in("u-e", "org-e")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(report.ok, "{:?}", report.errors);
    assert_eq!(report.changes.len(), 2);
    let ids: std::collections::HashSet<&str> =
        report.changes.iter().map(|c| c.id.as_str()).collect();
    assert_eq!(ids.len(), 2, "两条签发操作的编号不同");
    let plains = plaintexts_of(&report);
    assert_eq!(plains.len(), 2);
    assert_ne!(plains[0], plains[1]);
    assert_eq!(count_keys(&keys).await, 2);
    for (change, plain) in report.changes.iter().zip(&plains) {
        let (_, _, hash, _) = key_row_core(&keys, &change.id).await.unwrap();
        assert_eq!(hash, crate::identity::query_digest(plain.as_bytes()));
    }
    // 同一份变更再推一次，编号还是这两个
    let again = change(
        "c_key_28",
        vec![create_in("u-e", "org-e"), create_in("u-e", "org-e")],
    );
    let (preview, drafts) = plan_keys(&keys, &again, display, false).await.unwrap();
    assert!(!preview.ok, "编号已被上一次签走，预览拦下");
    let derived: Vec<&str> = drafts
        .iter()
        .flatten()
        .map(|draft| draft.id.as_str())
        .collect();
    assert!(
        ids.contains(derived[0]) && ids.contains(derived[1]),
        "重试推出来的编号相同"
    );
}

/// 预览不生成明文：签发材料里没有它，签发时才有的字段在差异里留空。
#[tokio::test]
async fn the_preview_generates_no_plaintext() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-f", "u-f").await;
    sqlx::query("INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('team-f', 't1', 'org-f', 1)").execute(&keys).await.unwrap();
    sqlx::query(
        "INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('proj', 't1', 'team-f', 1)",
    )
    .execute(&keys)
    .await
    .unwrap();
    let doc = change(
        "c_key_29",
        vec![Op::KeyCreate {
            user_id: None,
            team_id: Some("team-f".into()),
            organization_id: Some("org-f".into()),
            agent_id: None,
            service_account: false,
            id: None,
            project_id: Some("proj".into()),
            application_id: None,
            tool_id: None,
            expires_at: Some("2999-01-01T00:00:00Z".into()),
            note: Some("备注".into()),
            allowed_models: None,
            key_alias: None,
        }],
    );
    let (preview, drafts) = plan_keys(&keys, &doc, display, false).await.unwrap();
    assert!(preview.ok, "{:?}", preview.errors);
    assert!(!preview.reload_required);
    assert!(no_plaintext(&preview));
    assert!(
        drafts.iter().flatten().all(|draft| draft.sealed.is_none()),
        "预览不生成明文"
    );
    let after = preview.changes[0].after.as_ref().unwrap();
    assert!(
        after.get("key_prefix").is_none() && after.get("created_at").is_none(),
        "签发时才有的字段在预览里留空"
    );
    assert_eq!(after["expires_at"], "2999-01-01T00:00:00Z");
    assert_eq!(after["note"], "备注");
    assert_eq!(after["default_project_id"], "proj");
    assert_eq!(count_keys(&keys).await, 0, "预览不写库");
    assert_eq!(audit_rows(&registry).await, 0, "预览不记审计");
}

/// 吊销落库、立即生效、可重复、不存在的被拒；审计行记录，差异里只有启用标志、没有哈希。
#[tokio::test]
async fn revoking_lands_is_audited_and_can_repeat() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-g", "u-g").await;
    let first = apply_keys(
        &registry,
        &keys,
        &change("c_key_30", vec![create_in("u-g", "org-g")]),
        display,
    )
    .await
    .unwrap();
    assert!(first.ok);
    let id = first.changes[0].id.clone();
    let (_, _, hash, _) = key_row_core(&keys, &id).await.unwrap();

    let revoked = apply_keys(
        &registry,
        &keys,
        &change("c_key_31", vec![revoke(&id)]),
        display,
    )
    .await
    .unwrap();
    assert!(revoked.ok, "{:?}", revoked.errors);
    assert!(!revoked.reload_required, "吊销不用重载");
    assert!(no_plaintext(&revoked));
    assert_eq!(key_row_core(&keys, &id).await.map(|row| row.3), Some(false));
    assert_eq!(audit_column(&registry, "c_key_31", "category").await, "key");
    let diff: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_key_31", "changes_json").await).unwrap();
    assert_eq!(diff[0]["diff"]["enabled"], serde_json::json!([true, false]));
    assert_eq!(
        diff[0]["diff"].as_object().unwrap().len(),
        1,
        "只动了启用标志"
    );

    // 改前改后是同一行的非机密视图：除了启用标志都相同，没有哈希
    let before = revoked.changes[0].before.as_ref().unwrap();
    let after = revoked.changes[0].after.as_ref().unwrap();
    assert_eq!(before["enabled"], true);
    assert_eq!(after["enabled"], false);
    assert_eq!(before["key_prefix"], after["key_prefix"]);
    assert!(before.get("key_hash").is_none() && after.get("key_hash").is_none());
    assert!(!serde_json::to_string(&revoked.changes)
        .unwrap()
        .contains(&hash));

    // 已吊销再吊销：允许、不产生数据变化、照常记审计
    let again = apply_keys(
        &registry,
        &keys,
        &change("c_key_32", vec![revoke(&id)]),
        display,
    )
    .await
    .unwrap();
    assert!(again.ok, "{:?}", again.errors);
    let diff: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_key_32", "changes_json").await).unwrap();
    assert_eq!(diff[0]["diff"], serde_json::json!({}));
    assert_eq!(audit_rows(&registry).await, 3);

    // 不存在的：拒绝，不写库
    let missing = apply_keys(
        &registry,
        &keys,
        &change("c_key_33", vec![revoke("vk_nope")]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert_eq!(missing.exit_code, EXIT_INVALID);
    assert!(missing.errors.iter().any(|e| e.contains("密钥不存在")));
    assert_eq!(
        audit_column(&registry, "c_key_33", "result").await,
        "rejected"
    );
}

/// 预览之后、写入之前，主体被停用、编号被占、主体的租户变了：事务里重读，拦下来。
#[tokio::test]
async fn the_transaction_rechecks_the_subject_the_tenant_and_the_key_id() {
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-tx", "u-tx").await;
    let draft = |id: &str, tenant: &str| KeyDraft {
        id: id.into(),
        user_id: Some("u-tx".into()),
        team_id: None,
        organization_id: Some("org-tx".into()),
        agent_id: None,
        service_account: false,
        project_id: None,
        application_id: None,
        tool_id: None,
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
        sealed: Some(SealedKey::issue(tenant)),
    };
    let op = create_in("u-tx", "org-tx");

    // 用户在预览之后被停用
    sqlx::query("UPDATE users SET enabled = 0, status = 'disabled' WHERE id = 'u-tx'")
        .execute(&keys)
        .await
        .unwrap();
    let mut tx = keys.begin().await.unwrap();
    let error = apply_op(&mut tx, &op, display, Some(&draft("vk_tx_1", "t1")), "")
        .await
        .unwrap_err()
        .to_string();
    assert!(
        error.contains(REJECTED_PREFIX) && error.contains("用户已停用"),
        "{error}"
    );
    tx.rollback().await.unwrap();
    assert_eq!(count_keys(&keys).await, 0);

    // 编号已被占用：事务里的最后一道关，一行都不写
    sqlx::query("UPDATE users SET enabled = 1, status = 'active' WHERE id = 'u-tx'")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled) VALUES ('vk_tx_2', 't1', 'someone-elses-hash', 1)",
        )
        .execute(&keys)
        .await
        .unwrap();
    let mut tx = keys.begin().await.unwrap();
    let error = apply_op(&mut tx, &op, display, Some(&draft("vk_tx_2", "t1")), "")
        .await
        .unwrap_err()
        .to_string();
    assert!(error.contains("密钥编号已存在"), "{error}");
    tx.rollback().await.unwrap();
    assert_eq!(
        key_row_core(&keys, "vk_tx_2").await.map(|row| row.2),
        Some("someone-elses-hash".into()),
        "别人的那一把不能被顶掉"
    );

    // 明文的租户前缀和事务里读到的租户对不上：拒掉
    let mut tx = keys.begin().await.unwrap();
    let error = apply_op(&mut tx, &op, display, Some(&draft("vk_tx_3", "t2")), "")
        .await
        .unwrap_err()
        .to_string();
    assert!(error.contains("租户在预览之后变了"), "{error}");
    tx.rollback().await.unwrap();

    // 吊销不存在的密钥：事务里拦下
    let mut tx = keys.begin().await.unwrap();
    let error = apply_op(&mut tx, &revoke("vk_nope"), display, None, "")
        .await
        .unwrap_err()
        .to_string();
    assert!(error.contains("密钥不存在"), "{error}");
    tx.rollback().await.unwrap();
    assert_eq!(count_keys(&keys).await, 1);
}

/// 明文的出口只有一条：报告的直接序列化、Debug 输出、审计的差异里都没有它；
/// 只有输出视图里有，而且每份明文恰好出现一次。
#[tokio::test]
async fn the_plaintext_only_ever_leaves_through_the_output_view() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-h", "u-h").await;
    let report = apply_keys(
        &registry,
        &keys,
        &change("c_key_34", vec![create_in("u-h", "org-h")]),
        display,
    )
    .await
    .unwrap();
    assert!(report.ok, "{:?}", report.errors);
    let plains = plaintexts_of(&report);
    assert_eq!(plains.len(), 1);
    let (_, _, hash, _) = key_row_core(&keys, &report.changes[0].id).await.unwrap();
    let plain = plains[0].as_str();

    let serialized = serde_json::to_string(&report).unwrap();
    assert!(!serialized.contains(plain), "报告的直接序列化不得含明文");
    assert!(
        !serialized.contains("secret"),
        "没有输出视图就没有 secret 字段"
    );
    let debug = format!("{report:?}");
    assert!(!debug.contains(plain), "Debug 输出不得含明文");
    assert!(!format!("{:?}", report.changes).contains(plain));
    assert!(!format!("{:?}", report.changes[0].secret).contains(plain));
    let diff = key_changes(&report.changes).to_string();
    assert!(
        !diff.contains(plain) && !diff.contains(&hash),
        "审计的差异里不得有明文或哈希"
    );
    assert!(!serialized.contains(&hash), "差异里不得有哈希");

    // 输出视图：明文只出现在它那一条改动的 secret 字段里，恰好一次
    let id = report.changes[0].id.clone();
    let out = stdout_report(report);
    assert_eq!(out.matches(plain).count(), 1, "输出视图里明文恰好出现一次");
    let value: serde_json::Value = serde_json::from_str(&out).unwrap();
    assert!(value["changes"][0]["secret"] == serde_json::Value::String(plains[0].clone()));
    assert!(value.get("notes").is_none(), "第一次成功应用不带提示");
    assert!(!out.contains(&hash));

    // 没有明文的报告走同一个出口，也不带 secret 字段：吊销的、重放的都一样
    let revoked = apply_keys(
        &registry,
        &keys,
        &change("c_key_35", vec![revoke(&id)]),
        display,
    )
    .await
    .unwrap();
    assert!(revoked.ok, "{:?}", revoked.errors);
    let revoked_out = stdout_report(revoked);
    assert!(!revoked_out.contains("secret") && !revoked_out.contains(plain));
    let bare = stdout_report(key_replay_report("replay", "c", true, "提示".into()));
    assert!(!bare.contains("secret"));
    assert!(bare.contains("notes") && bare.contains("replayed"));
}

/// 写进密钥表的列都在清单里：核心五列在 REQUIRED_TABLES，其余是这里声明的可选列；
/// 读取语句永远不碰哈希列。
#[test]
fn every_written_key_column_is_declared_and_reads_never_touch_the_hash() {
    let core = crate::identity::store_sqlite::REQUIRED_TABLES
        .iter()
        .find(|table| table.name == "virtual_keys")
        .expect("virtual_keys 声明")
        .columns;
    let optional = [
        KEY_EXPIRES_AT_COLUMN,
        KEY_PREFIX_COLUMN,
        KEY_CREATED_AT_COLUMN,
        KEY_NOTE_COLUMN,
        KEY_PROJECT_COLUMN,
        KEY_APPLICATION_COLUMN,
        KEY_TOOL_COLUMN,
    ];
    let sql = key_insert_sql(
        &optional
            .iter()
            .map(|column| (*column, Some("x".into())))
            .collect::<Vec<_>>(),
    );
    let list = sql
        .split_once("INSERT INTO virtual_keys (")
        .expect("INSERT INTO")
        .1
        .split_once(')')
        .expect("列清单")
        .0;
    let columns: Vec<&str> = list.split(',').map(str::trim).collect();
    assert_eq!(columns.len(), 4 + optional.len());
    for column in &columns {
        assert!(
            core.contains(column) || optional.contains(column),
            "{column} 既不是核心列，也没在这里声明成可选列"
        );
    }
    let values = sql
        .split_once(" SELECT ")
        .expect("SELECT")
        .1
        .split_once(" WHERE ")
        .expect("WHERE")
        .0;
    assert_eq!(
        values.split(',').count(),
        columns.len(),
        "占位符个数要和列数对得上"
    );
    assert!(
        sql.contains("WHERE NOT EXISTS (SELECT 1 FROM virtual_keys WHERE id = ?1)"),
        "事务里的最后一道关要写死在语句里"
    );
    let select = key_select_sql(KeyColumns {
        project: true,
        application: true,
        tool: true,
        expires_at: true,
        key_prefix: true,
        created_at: true,
        note: true,
        allowed_models: true,
        blocked: true,
        key_alias: true,
        user: false,
        organization: false,
        team: false,
        owner_project: false,
        agent: false,
        service_account: false,
        metadata: false,
    });
    assert!(!select.contains("key_hash"), "读取语句永远不选哈希列");
    for column in optional {
        assert!(select.contains(column), "{column}");
    }
    assert!(
        !key_select_sql(KeyColumns::default()).contains("expires_at"),
        "老库：不引用不存在的列"
    );
    assert_eq!(
        KEY_DISABLE_SQL,
        "UPDATE virtual_keys SET enabled = 0 WHERE id = ?1"
    );
}

#[tokio::test]
async fn set_note_updates_and_clears_note() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    seed_pair(&keys, "o1", "u1").await;
    let display = DisplayColumns::detect_keys(&keys).await;
    let created = apply_keys(
        &registry,
        &keys,
        &change("c_note_1", vec![create_in("u1", "o1")]),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    let id = created.changes[0].id.clone();
    let updated = apply_keys(
        &registry,
        &keys,
        &change(
            "c_note_2",
            vec![Op::KeySetNote {
                id: id.clone(),
                note: Some("给详情页用".into()),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(updated.ok, "{:?}", updated.errors);
    assert_eq!(audit_column(&registry, "c_note_2", "category").await, "key");
    let note: Option<String> = sqlx::query_scalar("SELECT note FROM virtual_keys WHERE id = ?1")
        .bind(&id)
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(note.as_deref(), Some("给详情页用"));
    let cleared = apply_keys(
        &registry,
        &keys,
        &change(
            "c_note_3",
            vec![Op::KeySetNote {
                id: id.clone(),
                note: None,
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(cleared.ok, "{:?}", cleared.errors);
    let note: Option<String> = sqlx::query_scalar("SELECT note FROM virtual_keys WHERE id = ?1")
        .bind(&id)
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(note, None);
}

/// 议题 #486：密钥除目标列外的全部展示/归属列快照（quote 成文本便于跨列比较）。
async fn key_snapshot(pool: &SqlitePool, id: &str) -> serde_json::Value {
    let row = sqlx::query(
        "SELECT id, tenant_id, key_hash, CAST(enabled AS INTEGER) AS enabled, quote(note) AS note, \
         quote(key_alias) AS key_alias, quote(allowed_models) AS allowed_models, quote(user_id) AS user_id, \
         quote(organization_id) AS organization_id, quote(team_id) AS team_id, quote(project_id) AS project_id, \
         quote(agent_id) AS agent_id, CAST(is_service_account AS INTEGER) AS is_service_account, \
         quote(key_prefix) AS key_prefix, quote(created_at) AS created_at, quote(expires_at) AS expires_at, \
         quote(blocked) AS blocked FROM virtual_keys WHERE id = ?1",
    )
    .bind(id)
    .fetch_one(pool)
    .await
    .unwrap();
    serde_json::json!({
        "id": row.get::<String, _>("id"),
        "tenant_id": row.get::<String, _>("tenant_id"),
        "key_hash": row.get::<String, _>("key_hash"),
        "enabled": row.get::<i64, _>("enabled"),
        "note": row.get::<String, _>("note"),
        "key_alias": row.get::<String, _>("key_alias"),
        "allowed_models": row.get::<String, _>("allowed_models"),
        "user_id": row.get::<String, _>("user_id"),
        "organization_id": row.get::<String, _>("organization_id"),
        "team_id": row.get::<String, _>("team_id"),
        "project_id": row.get::<String, _>("project_id"),
        "agent_id": row.get::<String, _>("agent_id"),
        "is_service_account": row.get::<i64, _>("is_service_account"),
        "key_prefix": row.get::<String, _>("key_prefix"),
        "created_at": row.get::<String, _>("created_at"),
        "expires_at": row.get::<String, _>("expires_at"),
        "blocked": row.get::<String, _>("blocked"),
    })
}

fn snapshot_without(mut snapshot: serde_json::Value, column: &str) -> serde_json::Value {
    snapshot
        .as_object_mut()
        .unwrap_or_else(|| panic!("快照应是对象"))
        .remove(column);
    snapshot
}

fn audit_diff_of(changes_json: &str) -> serde_json::Value {
    let parsed: serde_json::Value = serde_json::from_str(changes_json).unwrap();
    parsed[0]["diff"].clone()
}

async fn create_rich_key(
    registry: &SqlitePool,
    keys: &SqlitePool,
    id: &str,
    subject: &str,
    note: Option<&str>,
    key_alias: Option<&str>,
) -> String {
    let display = DisplayColumns::detect_keys(keys).await;
    let allowed_models = if display.key.allowed_models {
        Some(vec!["m-alpha".into()])
    } else {
        None
    };
    let created = apply_keys(
        registry,
        keys,
        &change(
            id,
            vec![Op::KeyCreate {
                user_id: Some(subject.into()),
                team_id: None,
                organization_id: Some("org-486".into()),
                agent_id: None,
                service_account: false,
                id: None,
                project_id: None,
                application_id: None,
                tool_id: None,
                expires_at: None,
                note: note.map(Into::into),
                allowed_models,
                key_alias: key_alias.map(Into::into),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    created.changes[0].id.clone()
}

/// 议题 #486 AC-1/AC-2：key.set_alias 设置、修改、清空（含仅空白归 null）、128 边界通过/129 拒绝、
/// 控制字符逐字拒绝、密钥不存在报错、单列更新不见其他列、审计 diff 仅 key_alias、reload_required=false。
#[tokio::test]
async fn key_set_alias_updates_clears_validates_and_only_touches_alias_column() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    seed_pair(&keys, "org-486", "u-486").await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.key.key_alias && display.key.note);
    let id = create_rich_key(
        &registry,
        &keys,
        "c_alias_create",
        "u-486",
        Some("原备注"),
        Some("原别名"),
    )
    .await;
    let baseline = key_snapshot(&keys, &id).await;

    // 设置别名：只动 key_alias，其余列、审计与重载口径不变
    let set = apply_keys(
        &registry,
        &keys,
        &change(
            "c_alias_set",
            vec![Op::KeySetAlias {
                id: id.clone(),
                key_alias: Some("新别名".into()),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(set.ok, "{:?}", set.errors);
    assert_eq!(set.exit_code, EXIT_OK);
    assert!(!set.reload_required, "别名修改不需要重载");
    assert!(no_plaintext(&set));
    assert_eq!(
        key_text(&keys, &id, "key_alias").await.as_deref(),
        Some("新别名")
    );
    assert_eq!(
        snapshot_without(key_snapshot(&keys, &id).await, "key_alias"),
        snapshot_without(baseline.clone(), "key_alias"),
        "单列更新不得改其他列"
    );
    assert_eq!(
        audit_column(&registry, "c_alias_set", "category").await,
        "key"
    );
    assert_eq!(
        audit_column(&registry, "c_alias_set", "result").await,
        "applied"
    );
    let diff = audit_diff_of(&audit_column(&registry, "c_alias_set", "changes_json").await);
    assert_eq!(
        diff,
        serde_json::json!({ "key_alias": ["原别名", "新别名"] })
    );
    assert_eq!(
        diff.as_object().unwrap().len(),
        1,
        "审计 diff 只含 key_alias"
    );

    // 再次修改：diff 从上一值到新值
    let modified = apply_keys(
        &registry,
        &keys,
        &change(
            "c_alias_modify",
            vec![Op::KeySetAlias {
                id: id.clone(),
                key_alias: Some("改后别名".into()),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(modified.ok, "{:?}", modified.errors);
    assert_eq!(
        key_text(&keys, &id, "key_alias").await.as_deref(),
        Some("改后别名")
    );
    assert_eq!(
        audit_diff_of(&audit_column(&registry, "c_alias_modify", "changes_json").await),
        serde_json::json!({ "key_alias": ["新别名", "改后别名"] })
    );

    // 128 个 Unicode 字符（中文/emoji）边界通过
    for (index, boundary) in ["别".repeat(128), "😀".repeat(128)].into_iter().enumerate() {
        let applied = apply_keys(
            &registry,
            &keys,
            &change(
                &format!("c_alias_128_{index}"),
                vec![Op::KeySetAlias {
                    id: id.clone(),
                    key_alias: Some(boundary.clone()),
                }],
            ),
            display,
        )
        .await
        .unwrap();
        assert!(applied.ok, "{:?}", applied.errors);
        assert_eq!(
            key_text(&keys, &id, "key_alias").await.as_deref(),
            Some(boundary.as_str())
        );
    }

    // 129 个字符：预览与应用都被拒、可读中文原因、零变化、被拒审计无 diff
    let too_long = "别".repeat(129);
    let (preview, _) = plan_keys(
        &keys,
        &change(
            "c_alias_129_plan",
            vec![Op::KeySetAlias {
                id: id.clone(),
                key_alias: Some(too_long.clone()),
            }],
        ),
        display,
        false,
    )
    .await
    .unwrap();
    assert!(!preview.ok);
    assert_eq!(preview.exit_code, EXIT_INVALID);
    assert!(
        preview.errors.join("；").contains("密钥别名最长 128 字"),
        "{:?}",
        preview.errors
    );
    let before_reject = key_snapshot(&keys, &id).await;
    let rejected = apply_keys(
        &registry,
        &keys,
        &change(
            "c_alias_129",
            vec![Op::KeySetAlias {
                id: id.clone(),
                key_alias: Some(too_long),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!rejected.ok);
    assert_eq!(rejected.exit_code, EXIT_INVALID);
    assert!(rejected.errors.join("；").contains("密钥别名最长 128 字"));
    assert_eq!(
        key_snapshot(&keys, &id).await,
        before_reject,
        "超限拒绝零变化"
    );
    assert_eq!(
        audit_column(&registry, "c_alias_129", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry, "c_alias_129", "category").await,
        "key"
    );
    assert_eq!(
        audit_column(&registry, "c_alias_129", "changes_json").await,
        "[]"
    );

    // 控制字符逐字拒绝（换行 / 制表 / 响铃），预览与应用都报可读中文原因且零变化
    for (index, control) in ['\n', '\t', '\u{0007}'].into_iter().enumerate() {
        let bad = format!("别名{control}尾");
        let (bad_preview, _) = plan_keys(
            &keys,
            &change(
                &format!("c_alias_ctrl_plan_{index}"),
                vec![Op::KeySetAlias {
                    id: id.clone(),
                    key_alias: Some(bad.clone()),
                }],
            ),
            display,
            false,
        )
        .await
        .unwrap();
        assert!(!bad_preview.ok, "控制字符应被预览拒绝：{control:?}");
        assert!(
            bad_preview.errors.join("；").contains("控制字符"),
            "{:?}",
            bad_preview.errors
        );
        let bad_applied = apply_keys(
            &registry,
            &keys,
            &change(
                &format!("c_alias_ctrl_{index}"),
                vec![Op::KeySetAlias {
                    id: id.clone(),
                    key_alias: Some(bad),
                }],
            ),
            display,
        )
        .await
        .unwrap();
        assert!(!bad_applied.ok);
        assert_eq!(bad_applied.exit_code, EXIT_INVALID);
        assert!(bad_applied.errors.join("；").contains("控制字符"));
        assert_eq!(key_snapshot(&keys, &id).await, before_reject);
        assert_eq!(
            audit_column(&registry, &format!("c_alias_ctrl_{index}"), "result").await,
            "rejected"
        );
        assert_eq!(
            audit_column(&registry, &format!("c_alias_ctrl_{index}"), "changes_json").await,
            "[]"
        );
    }

    // 仅空白按清空写 NULL；None 也是清空
    let before_clear = key_snapshot(&keys, &id).await;
    let current_alias = key_text(&keys, &id, "key_alias").await;
    let cleared = apply_keys(
        &registry,
        &keys,
        &change(
            "c_alias_blank_clear",
            vec![Op::KeySetAlias {
                id: id.clone(),
                key_alias: Some("   ".into()),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(cleared.ok, "{:?}", cleared.errors);
    assert!(!cleared.reload_required);
    assert!(no_plaintext(&cleared));
    assert_eq!(
        key_text(&keys, &id, "key_alias").await,
        None,
        "仅空白应清空为 NULL"
    );
    assert_eq!(
        snapshot_without(key_snapshot(&keys, &id).await, "key_alias"),
        snapshot_without(before_clear, "key_alias"),
        "清空别名不得改其他列"
    );
    assert_eq!(
        audit_diff_of(&audit_column(&registry, "c_alias_blank_clear", "changes_json").await),
        serde_json::json!({ "key_alias": [current_alias, null] })
    );

    let set_again = apply_keys(
        &registry,
        &keys,
        &change(
            "c_alias_set_again",
            vec![Op::KeySetAlias {
                id: id.clone(),
                key_alias: Some("待清空".into()),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(set_again.ok, "{:?}", set_again.errors);
    let none_cleared = apply_keys(
        &registry,
        &keys,
        &change(
            "c_alias_none_clear",
            vec![Op::KeySetAlias {
                id: id.clone(),
                key_alias: None,
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(none_cleared.ok, "{:?}", none_cleared.errors);
    assert_eq!(key_text(&keys, &id, "key_alias").await, None);
    assert_eq!(
        audit_diff_of(&audit_column(&registry, "c_alias_none_clear", "changes_json").await),
        serde_json::json!({ "key_alias": ["待清空", null] })
    );

    // 密钥不存在：预览与应用都报「密钥不存在：id」，被拒审计无 diff，零变化
    let (missing_plan, _) = plan_keys(
        &keys,
        &change(
            "c_alias_missing_plan",
            vec![Op::KeySetAlias {
                id: "k-nope-486".into(),
                key_alias: Some("x".into()),
            }],
        ),
        display,
        false,
    )
    .await
    .unwrap();
    assert!(!missing_plan.ok);
    assert!(missing_plan
        .errors
        .join("；")
        .contains("密钥不存在：k-nope-486"));
    let missing = apply_keys(
        &registry,
        &keys,
        &change(
            "c_alias_missing",
            vec![Op::KeySetAlias {
                id: "k-nope-486".into(),
                key_alias: Some("x".into()),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert_eq!(missing.exit_code, EXIT_INVALID);
    assert!(missing.errors.join("；").contains("密钥不存在：k-nope-486"));
    assert_eq!(count_keys(&keys).await, 1);
    assert_eq!(
        audit_column(&registry, "c_alias_missing", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry, "c_alias_missing", "changes_json").await,
        "[]"
    );
}

/// 议题 #486 AC-2/AC-4：key.set_note 对等覆盖（256/257、控制字符、仅空白清空、单列更新、审计 diff 仅 note、
/// 密钥不存在、reload_required=false），并回归既有 set_note 能力。
#[tokio::test]
async fn key_set_note_boundaries_control_chars_single_column_and_missing_key() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    seed_pair(&keys, "org-486", "u-486").await;
    let display = DisplayColumns::detect_keys(&keys).await;
    let id = create_rich_key(
        &registry,
        &keys,
        "c_note486_create",
        "u-486",
        Some("原备注"),
        Some("原别名"),
    )
    .await;
    let baseline = key_snapshot(&keys, &id).await;

    // 256 个 Unicode 字符（中文/emoji）边界通过，只动 note
    for (index, boundary) in ["备".repeat(MAX_NOTE_CHARS), "😀".repeat(MAX_NOTE_CHARS)]
        .into_iter()
        .enumerate()
    {
        let change_id = format!("c_note486_256_{index}");
        let applied = apply_keys(
            &registry,
            &keys,
            &change(
                &change_id,
                vec![Op::KeySetNote {
                    id: id.clone(),
                    note: Some(boundary.clone()),
                }],
            ),
            display,
        )
        .await
        .unwrap();
        assert!(applied.ok, "{:?}", applied.errors);
        assert!(!applied.reload_required);
        assert!(no_plaintext(&applied));
        assert_eq!(
            key_text(&keys, &id, "note").await.as_deref(),
            Some(boundary.as_str())
        );
        assert_eq!(
            snapshot_without(key_snapshot(&keys, &id).await, "note"),
            snapshot_without(baseline.clone(), "note"),
            "单列更新不得改别名与其他配置"
        );
        assert_eq!(
            audit_diff_of(&audit_column(&registry, &change_id, "changes_json").await)
                .as_object()
                .unwrap()
                .len(),
            1
        );
    }

    // 257 个字符：预览与应用被拒，中文可读，零变化，被拒审计无 diff
    let before_reject = key_snapshot(&keys, &id).await;
    let too_long = "备".repeat(MAX_NOTE_CHARS + 1);
    let (preview, _) = plan_keys(
        &keys,
        &change(
            "c_note486_257_plan",
            vec![Op::KeySetNote {
                id: id.clone(),
                note: Some(too_long.clone()),
            }],
        ),
        display,
        false,
    )
    .await
    .unwrap();
    assert!(!preview.ok);
    assert_eq!(preview.exit_code, EXIT_INVALID);
    assert!(
        preview.errors.join("；").contains("备注最长 256 字"),
        "{:?}",
        preview.errors
    );
    let rejected = apply_keys(
        &registry,
        &keys,
        &change(
            "c_note486_257",
            vec![Op::KeySetNote {
                id: id.clone(),
                note: Some(too_long),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!rejected.ok);
    assert_eq!(rejected.exit_code, EXIT_INVALID);
    assert!(rejected.errors.join("；").contains("备注最长 256 字"));
    assert_eq!(key_snapshot(&keys, &id).await, before_reject);
    assert_eq!(
        audit_column(&registry, "c_note486_257", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry, "c_note486_257", "changes_json").await,
        "[]"
    );

    // 控制字符拒绝（备注与别名对等）
    for (index, control) in ['\n', '\t', '\u{0007}'].into_iter().enumerate() {
        let bad = format!("备注{control}尾");
        let applied = apply_keys(
            &registry,
            &keys,
            &change(
                &format!("c_note486_ctrl_{index}"),
                vec![Op::KeySetNote {
                    id: id.clone(),
                    note: Some(bad),
                }],
            ),
            display,
        )
        .await
        .unwrap();
        assert!(!applied.ok, "控制字符应被拒绝：{control:?}");
        assert_eq!(applied.exit_code, EXIT_INVALID);
        assert!(
            applied.errors.join("；").contains("控制字符"),
            "{:?}",
            applied.errors
        );
        assert_eq!(key_snapshot(&keys, &id).await, before_reject);
        assert_eq!(
            audit_column(&registry, &format!("c_note486_ctrl_{index}"), "result").await,
            "rejected"
        );
    }

    // 仅空白按清空写 NULL；diff 从上一值到 null
    let current_note = key_text(&keys, &id, "note").await;
    let cleared = apply_keys(
        &registry,
        &keys,
        &change(
            "c_note486_blank_clear",
            vec![Op::KeySetNote {
                id: id.clone(),
                note: Some("   ".into()),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(cleared.ok, "{:?}", cleared.errors);
    assert!(!cleared.reload_required);
    assert_eq!(key_text(&keys, &id, "note").await, None);
    assert_eq!(
        snapshot_without(key_snapshot(&keys, &id).await, "note"),
        snapshot_without(before_reject, "note"),
        "清空备注不得改别名与其他配置"
    );
    let diff =
        audit_diff_of(&audit_column(&registry, "c_note486_blank_clear", "changes_json").await);
    assert_eq!(diff, serde_json::json!({ "note": [current_note, null] }));
    assert_eq!(diff.as_object().unwrap().len(), 1);

    // 密钥不存在报错且被拒审计无 diff
    let missing = apply_keys(
        &registry,
        &keys,
        &change(
            "c_note486_missing",
            vec![Op::KeySetNote {
                id: "k-nope-486".into(),
                note: Some("x".into()),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert_eq!(missing.exit_code, EXIT_INVALID);
    assert!(missing.errors.join("；").contains("密钥不存在：k-nope-486"));
    assert_eq!(count_keys(&keys).await, 1);
    assert_eq!(
        audit_column(&registry, "c_note486_missing", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry, "c_note486_missing", "changes_json").await,
        "[]"
    );
}

/// 单列 UPDATE 语句形态：key.set_alias 只写 key_alias，key.set_note 只写 note。
#[test]
fn key_set_alias_and_note_sql_only_update_their_own_column() {
    assert_eq!(
        KEY_SET_ALIAS_SQL,
        "UPDATE virtual_keys SET key_alias = ?1 WHERE id = ?2"
    );
    assert_eq!(
        KEY_SET_NOTE_SQL,
        "UPDATE virtual_keys SET note = ?1 WHERE id = ?2"
    );
    assert!(!KEY_SET_ALIAS_SQL.contains("note"));
    assert!(!KEY_SET_NOTE_SQL.contains("key_alias"));
}

/// 议题 #486 AC-3：旧库缺可选列 key_alias / note 时对应 op 被拒（exit 2）并提示先运行
/// `admin migrate --keys`，零落库、被拒审计无 diff；另一列与其他字段照常写入。
#[tokio::test]
async fn key_set_alias_and_note_missing_columns_rejected_with_migrate_hint_and_other_fields_work() {
    // 缺 note 列（key_alias 在）：set_note 拒绝并提示迁移，set_alias 等照常
    let registry = registry_pool().await;
    let keys = keys_pool(&["key_alias"]).await;
    seed_pair(&keys, "org-486", "u-486").await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.key.key_alias && !display.key.note);
    let id = create_rich_key(&registry, &keys, "c_old_note_create", "u-486", None, None).await;
    let before_alias = key_text(&keys, &id, "key_alias").await;

    let (no_note_plan, _) = plan_keys(
        &keys,
        &change(
            "c_old_note_plan",
            vec![Op::KeySetNote {
                id: id.clone(),
                note: Some("新备注".into()),
            }],
        ),
        display,
        false,
    )
    .await
    .unwrap();
    assert!(!no_note_plan.ok);
    assert_eq!(no_note_plan.exit_code, EXIT_INVALID);
    let plan_text = no_note_plan.errors.join("；");
    assert!(plan_text.contains("virtual_keys.note"), "{plan_text}");
    assert!(plan_text.contains("admin migrate --keys"), "{plan_text}");
    let audit_before = audit_rows(&registry).await;
    let no_note = apply_keys(
        &registry,
        &keys,
        &change(
            "c_old_note",
            vec![Op::KeySetNote {
                id: id.clone(),
                note: Some("新备注".into()),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!no_note.ok);
    assert_eq!(no_note.exit_code, EXIT_INVALID);
    let text = no_note.errors.join("；");
    assert!(text.contains("virtual_keys.note"), "{text}");
    assert!(text.contains("admin migrate --keys"), "{text}");
    assert_eq!(
        key_text(&keys, &id, "key_alias").await,
        before_alias,
        "被拒零变化"
    );
    assert_eq!(
        audit_rows(&registry).await,
        audit_before + 1,
        "只多一条被拒审计"
    );
    assert_eq!(
        audit_column(&registry, "c_old_note", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry, "c_old_note", "changes_json").await,
        "[]"
    );

    // 其他字段照常：别名写入不受缺 note 列影响
    let alias_ok = apply_keys(
        &registry,
        &keys,
        &change(
            "c_old_note_alias_ok",
            vec![Op::KeySetAlias {
                id: id.clone(),
                key_alias: Some("缺备注列仍可写别名".into()),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(alias_ok.ok, "{:?}", alias_ok.errors);
    assert_eq!(
        key_text(&keys, &id, "key_alias").await.as_deref(),
        Some("缺备注列仍可写别名")
    );
    assert_eq!(
        audit_column(&registry, "c_old_note_alias_ok", "result").await,
        "applied"
    );

    // 缺 key_alias 列（note 在）：set_alias 拒绝并提示迁移，set_note 与其他字段照常
    let registry_alias = registry_pool().await;
    let keys_no_alias = keys_pool(&["note"]).await;
    seed_pair(&keys_no_alias, "org-486", "u-486").await;
    let display_no_alias = DisplayColumns::detect_keys(&keys_no_alias).await;
    assert!(display_no_alias.key.note && !display_no_alias.key.key_alias);
    let id2 = create_rich_key(
        &registry_alias,
        &keys_no_alias,
        "c_old_alias_create",
        "u-486",
        None,
        None,
    )
    .await;
    let before_note = key_text(&keys_no_alias, &id2, "note").await;

    let (no_alias_plan, _) = plan_keys(
        &keys_no_alias,
        &change(
            "c_old_alias_plan",
            vec![Op::KeySetAlias {
                id: id2.clone(),
                key_alias: Some("新别名".into()),
            }],
        ),
        display_no_alias,
        false,
    )
    .await
    .unwrap();
    assert!(!no_alias_plan.ok);
    assert_eq!(no_alias_plan.exit_code, EXIT_INVALID);
    let plan_alias_text = no_alias_plan.errors.join("；");
    assert!(
        plan_alias_text.contains("virtual_keys.key_alias"),
        "{plan_alias_text}"
    );
    assert!(
        plan_alias_text.contains("admin migrate --keys"),
        "{plan_alias_text}"
    );
    let audit_alias_before = audit_rows(&registry_alias).await;
    let no_alias = apply_keys(
        &registry_alias,
        &keys_no_alias,
        &change(
            "c_old_alias",
            vec![Op::KeySetAlias {
                id: id2.clone(),
                key_alias: Some("新别名".into()),
            }],
        ),
        display_no_alias,
    )
    .await
    .unwrap();
    assert!(!no_alias.ok);
    assert_eq!(no_alias.exit_code, EXIT_INVALID);
    let alias_text = no_alias.errors.join("；");
    assert!(
        alias_text.contains("virtual_keys.key_alias"),
        "{alias_text}"
    );
    assert!(alias_text.contains("admin migrate --keys"), "{alias_text}");
    assert_eq!(
        key_text(&keys_no_alias, &id2, "note").await,
        before_note,
        "被拒零变化"
    );
    assert_eq!(audit_rows(&registry_alias).await, audit_alias_before + 1);
    assert_eq!(
        audit_column(&registry_alias, "c_old_alias", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry_alias, "c_old_alias", "changes_json").await,
        "[]"
    );

    // 其他字段照常：备注写入不受缺 key_alias 列影响
    let note_ok = apply_keys(
        &registry_alias,
        &keys_no_alias,
        &change(
            "c_old_alias_note_ok",
            vec![Op::KeySetNote {
                id: id2.clone(),
                note: Some("缺别名列仍可写备注".into()),
            }],
        ),
        display_no_alias,
    )
    .await
    .unwrap();
    assert!(note_ok.ok, "{:?}", note_ok.errors);
    assert_eq!(
        key_text(&keys_no_alias, &id2, "note").await.as_deref(),
        Some("缺别名列仍可写备注")
    );
    assert_eq!(
        audit_column(&registry_alias, "c_old_alias_note_ok", "result").await,
        "applied"
    );
}

/// 议题 #249 AC-2：有未完成的签发记录、密钥尚未生成 → 重试按首次签发写入一次，只给一次明文；
/// 写入完成后再重试 → 按重放处理，不再给明文、不再签发第二把、审计不新增行。
#[tokio::test]
async fn ac2_pending_without_a_key_issues_once_then_replays_without_plaintext() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-p", "u-p").await;
    let doc = change("c_key_249_pending_nokey", vec![create_in("u-p", "org-p")]);

    // 只占位、密钥尚未生成的中断现场
    ensure_audit(&registry).await.unwrap();
    let mut conn = registry.acquire().await.unwrap();
    Audit::new(&doc, &payload_hash(&doc), "key", "[]", RESULT_PENDING)
        .insert(&mut conn, true)
        .await
        .unwrap();
    drop(conn);
    assert_eq!(count_keys(&keys).await, 0);
    assert_eq!(audit_rows(&registry).await, 1);

    let first = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(first.ok, "{:?}", first.errors);
    assert_eq!(first.exit_code, EXIT_OK);
    assert!(!first.replayed);
    assert_eq!(first.mode, "apply");
    assert_eq!(
        plaintexts_of(&first).len(),
        1,
        "未生成密钥的中断重试只签发一次、只给一次明文"
    );
    assert_eq!(count_keys(&keys).await, 1, "最终只有一把密钥");
    assert_eq!(
        audit_column(&registry, "c_key_249_pending_nokey", "result").await,
        "applied"
    );
    assert_eq!(audit_rows(&registry).await, 1, "补写同一行审计，不新增行");
    let id = first.changes[0].id.clone();
    let (_, _, hash, _) = key_row_core(&keys, &id).await.unwrap();
    let plain = plaintexts_of(&first).remove(0);
    assert_eq!(hash, crate::identity::query_digest(plain.as_bytes()));

    let replay = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(replay.ok, "{:?}", replay.errors);
    assert!(replay.replayed);
    assert_eq!(replay.mode, "replay");
    assert!(no_plaintext(&replay), "已完成后再重试不再返回明文");
    assert!(replay.changes.is_empty());
    assert!(replay.notes.as_ref().is_some_and(|notes| notes
        .iter()
        .any(|note| note.contains("明文只在第一次应用时给过"))));
    assert_eq!(count_keys(&keys).await, 1, "重放不再签发第二把");
    assert_eq!(audit_rows(&registry).await, 1, "重放不新增审计行");
    assert_eq!(
        audit_column(&registry, "c_key_249_pending_nokey", "result").await,
        "applied"
    );
}

/// 议题 #249 AC-3：预览通过后、写入前主体被停用 / 编号被占 / 归属租户变化，
/// 多操作变更整单拒绝并回滚：第一条操作也不能落库，已有密钥不被覆盖。
#[tokio::test]
async fn ac3_preview_then_state_change_rejects_and_rolls_back_the_whole_document() {
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_pair(&keys, "org-r", "u-r1").await;
    seed_pair(&keys, "org-r", "u-r2").await;
    let op_for = |subject: &str, id: &str| {
        let mut op = create_in(subject, "org-r");
        if let Op::KeyCreate { id: slot, .. } = &mut op {
            *slot = Some(id.into());
        }
        op
    };
    let doc = change(
        "c_key_249_multi",
        vec![
            op_for("u-r1", "vk_multi_249_a"),
            op_for("u-r2", "vk_multi_249_b"),
        ],
    );
    let (preview, issued) = plan_keys(&keys, &doc, display, true).await.unwrap();
    assert!(preview.ok, "{:?}", preview.errors);
    assert_eq!(issued.iter().flatten().count(), 2, "两份签发材料都生成");

    // 1) 预览后主体被停用：第二条操作在事务里被拒，第一条已插入的行随整单回滚
    sqlx::query("UPDATE users SET enabled = 0, status = 'disabled' WHERE id = 'u-r2'")
        .execute(&keys)
        .await
        .unwrap();
    match write_keys(&keys, &doc, display, &issued).await {
        KeysWrite::Rejected(message) => assert!(message.contains("用户已停用"), "{message}"),
        other => panic!("预览后主体停用应整单被拒，实际是 {other:?}"),
    }
    assert_eq!(count_keys(&keys).await, 0, "整单回滚：第一条也不能落库");
    sqlx::query("UPDATE users SET enabled = 1, status = 'active' WHERE id = 'u-r2'")
        .execute(&keys)
        .await
        .unwrap();

    // 2) 预览后第二把的编号被占：不覆盖已有密钥，第一条也回滚
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled) VALUES ('vk_multi_249_b', 't1', 'someone-elses-hash', 1)",
    )
    .execute(&keys)
    .await
    .unwrap();
    match write_keys(&keys, &doc, display, &issued).await {
        KeysWrite::Rejected(message) => assert!(message.contains("密钥编号已存在"), "{message}"),
        other => panic!("预览后编号被占应整单被拒，实际是 {other:?}"),
    }
    assert!(
        key_row_core(&keys, "vk_multi_249_a").await.is_none(),
        "整单回滚：第一把不能留下"
    );
    assert_eq!(
        key_row_core(&keys, "vk_multi_249_b").await.map(|row| row.2),
        Some("someone-elses-hash".into()),
        "已有密钥不能被覆盖"
    );
    sqlx::query("DELETE FROM virtual_keys WHERE id = 'vk_multi_249_b'")
        .execute(&keys)
        .await
        .unwrap();

    // 3) 预览后归属租户变化：与明文租户/组织对不上，整单拒绝且无任何写入
    sqlx::query("UPDATE users SET tenant_id = 't2' WHERE id = 'u-r2'")
        .execute(&keys)
        .await
        .unwrap();
    match write_keys(&keys, &doc, display, &issued).await {
        KeysWrite::Rejected(message) => assert!(message.contains("租户"), "{message}"),
        other => panic!("预览后归属变化应整单被拒，实际是 {other:?}"),
    }
    assert_eq!(count_keys(&keys).await, 0, "归属变化整单拒绝，不留任何密钥");
    sqlx::query("UPDATE users SET tenant_id = 't1' WHERE id = 'u-r2'")
        .execute(&keys)
        .await
        .unwrap();
}

// ─── #99：限制密钥可用模型（允许名单接受 * 并统一形状规则） ──────────────────

#[test]
fn allowed_models_accept_wildcard_for_key_ops_only_and_check_shape() {
    let create_error = |items: Vec<&str>| -> String {
        let op = Op::KeyCreate {
            user_id: Some("u1".into()),
            team_id: None,
            organization_id: Some("o1".into()),
            agent_id: None,
            service_account: false,
            id: None,
            project_id: None,
            application_id: None,
            tool_id: None,
            expires_at: None,
            note: None,
            allowed_models: Some(items.into_iter().map(Into::into).collect()),
            key_alias: None,
        };
        validate_key(&op).join("；")
    };
    let set_error = |items: Vec<&str>| -> String {
        validate_key(&Op::KeySetAllowedModels {
            id: "vk_1".into(),
            allowed_models: items.into_iter().map(Into::into).collect(),
        })
        .join("；")
    };

    // * 单独、与模型组名混写、空数组都合法；非 * 项存在性由管理面另查，形状层不误报
    for items in [
        vec!["*"],
        vec!["*", "m-alpha"],
        vec!["*", "m-missing"],
        vec!["m-alpha", "m-beta"],
        vec!["a/b:c.d-e_f9"],
    ] {
        assert!(create_error(items.clone()).is_empty(), "{items:?}");
        assert!(set_error(items).is_empty());
    }
    assert!(set_error(vec![]).is_empty(), "空数组表示清空");

    // 重复项一律拒绝（含 * 重复与 * 混写重复）
    for items in [
        vec!["m-alpha", "m-alpha"],
        vec!["*", "*"],
        vec!["*", "m-alpha", "m-alpha"],
    ] {
        assert!(create_error(items.clone()).contains("重复"), "{items:?}");
        assert!(set_error(items).contains("重复"));
    }

    // 非法字符、空白、首尾空白、超长逐项报错并带原值
    for bad in ["bad!name", "bad name", "坏模型", " m-alpha "] {
        for text in [create_error(vec!["*", bad]), set_error(vec![bad])] {
            assert!(text.contains(bad), "{bad:?} -> {text}");
            assert!(text.contains("不认识"), "{bad:?} -> {text}");
        }
    }
    let long = "a".repeat(65);
    assert!(set_error(vec![long.as_str()]).contains(&long));

    // 最多 16 项：16 通过（含 * 占一项），17 拒绝
    let sixteen: Vec<String> = (0..15)
        .map(|index| format!("m-{index:02}"))
        .chain(std::iter::once("*".to_string()))
        .collect();
    let sixteen_refs: Vec<&str> = sixteen.iter().map(String::as_str).collect();
    assert!(create_error(sixteen_refs.clone()).is_empty());
    assert!(set_error(sixteen_refs).is_empty());
    let seventeen: Vec<String> = (0..16)
        .map(|index| format!("m-{index:02}"))
        .chain(std::iter::once("*".to_string()))
        .collect();
    let seventeen_refs: Vec<&str> = seventeen.iter().map(String::as_str).collect();
    let text = create_error(seventeen_refs.clone());
    assert!(text.contains("16"), "{text}");
    assert!(set_error(seventeen_refs).contains("16"));

    // 其余模型字段（组织 / 团队 / 项目）保持拒绝 *
    let org = Op::OrgUpsert {
        id: "o1".into(),
        tenant_id: "t1".into(),
        kind: "internal".into(),
        enabled: true,
        name: None,
        cost_center: None,
        contact_name: None,
        contact_email: None,
        models: Some(vec!["*".into()]),
    };
    assert!(validate_org(&org)
        .join("；")
        .contains("models 里有不认识的值：*"));
    let team = Op::TeamUpsert {
        id: "tm1".into(),
        tenant_id: "t1".into(),
        organization_id: Some("o1".into()),
        name: None,
        team_alias: None,
        description: None,
        models: Some(vec!["*".into()]),
        enabled: true,
    };
    assert!(validate_team(&team)
        .join("；")
        .contains("models 里有不认识的值：*"));
    let project = Op::ProjectUpsert {
        id: "p1".into(),
        tenant_id: "t1".into(),
        team_id: "tm1".into(),
        project_alias: None,
        name: None,
        description: None,
        models: Some(vec!["*".into()]),
        enabled: true,
    };
    assert!(validate_project(&project)
        .join("；")
        .contains("models 里有不认识的值：*"));
}

#[tokio::test]
async fn allowed_models_wildcard_is_stored_raw_cleared_and_legacy_column_rejects_nonempty() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    seed_pair(&keys, "o1", "u1").await;
    let display = DisplayColumns::detect_keys(&keys).await;

    // 签发带 * 混写的名单：按提交值原样落 JSON 数组，不进审计敏感信息
    let created = apply_keys(
        &registry,
        &keys,
        &change(
            "c_99_create",
            vec![Op::KeyCreate {
                user_id: Some("u1".into()),
                team_id: None,
                organization_id: Some("o1".into()),
                agent_id: None,
                service_account: false,
                id: None,
                project_id: None,
                application_id: None,
                tool_id: None,
                expires_at: None,
                note: None,
                allowed_models: Some(vec!["*".into(), "m-alpha".into()]),
                key_alias: None,
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert!(!created.reload_required, "密钥身份库改动不需要重载");
    let id = created.changes[0].id.clone();
    assert_eq!(
        key_text(&keys, &id, "allowed_models").await.as_deref(),
        Some(r#"["*","m-alpha"]"#)
    );
    let after = created.changes[0].after.as_ref().unwrap();
    assert_eq!(
        after["allowed_models"],
        serde_json::json!(["*", "m-alpha"]),
        "报告里原样呈现提交的名单"
    );
    let plains = plaintexts_of(&created);
    assert_eq!(plains.len(), 1);
    let audit = audit_column(&registry, "c_99_create", "changes_json").await;
    assert!(
        audit.contains("allowed_models") && audit.contains("*"),
        "{audit}"
    );
    assert!(!audit.contains(&plains[0]));

    // 修改为单独 *：原样存 ["*"]，不折叠成空；报告改前改后都带名单
    let set_wild = change(
        "c_99_set_wild",
        vec![Op::KeySetAllowedModels {
            id: id.clone(),
            allowed_models: vec!["*".into()],
        }],
    );
    let applied = apply_keys(&registry, &keys, &set_wild, display)
        .await
        .unwrap();
    assert!(applied.ok, "{:?}", applied.errors);
    assert!(!applied.reload_required);
    assert!(no_plaintext(&applied));
    assert_eq!(
        key_text(&keys, &id, "allowed_models").await.as_deref(),
        Some(r#"["*"]"#)
    );
    let set_change = &applied.changes[0];
    assert_eq!(
        set_change.before.as_ref().unwrap()["allowed_models"],
        serde_json::json!(["*", "m-alpha"])
    );
    assert_eq!(
        set_change.after.as_ref().unwrap()["allowed_models"],
        serde_json::json!(["*"])
    );
    let audit = audit_column(&registry, "c_99_set_wild", "changes_json").await;
    assert!(audit.contains("allowed_models"), "{audit}");
    assert!(audit.contains("\"*\""), "{audit}");

    // 清空：空数组落 NULL；报告改后不再带名单
    let clear = change(
        "c_99_clear",
        vec![Op::KeySetAllowedModels {
            id: id.clone(),
            allowed_models: vec![],
        }],
    );
    let cleared = apply_keys(&registry, &keys, &clear, display).await.unwrap();
    assert!(cleared.ok, "{:?}", cleared.errors);
    assert!(key_text(&keys, &id, "allowed_models").await.is_none());
    let after = cleared.changes[0].after.as_ref().unwrap();
    assert!(
        after
            .get("allowed_models")
            .is_none_or(|value| value.is_null()),
        "{after}"
    );

    // 重复项在应用阶段被网关拒绝：整单拒绝、密钥行零变化、留 rejected 审计
    let before_rows = count_keys(&keys).await;
    let duplicate = change(
        "c_99_dup",
        vec![Op::KeySetAllowedModels {
            id: id.clone(),
            allowed_models: vec!["m-alpha".into(), "m-alpha".into()],
        }],
    );
    let rejected = apply_keys(&registry, &keys, &duplicate, display)
        .await
        .unwrap();
    assert!(!rejected.ok);
    assert_eq!(rejected.exit_code, EXIT_INVALID);
    assert!(rejected.errors.iter().any(|error| error.contains("重复")));
    assert_eq!(count_keys(&keys).await, before_rows);
    assert!(key_text(&keys, &id, "allowed_models").await.is_none());
    assert_eq!(
        audit_column(&registry, "c_99_dup", "result").await,
        "rejected"
    );

    // 老库缺 allowed_models 列：非空名单（含 *）拒绝并指名补列，空名单/不带字段照常
    let legacy_registry = registry_pool().await;
    let legacy = keys_pool(&[]).await;
    seed_pair(&legacy, "org-old", "u-old").await;
    let legacy_display = DisplayColumns::detect_keys(&legacy).await;
    let with_wild = Op::KeyCreate {
        user_id: Some("u-old".into()),
        team_id: None,
        organization_id: Some("org-old".into()),
        agent_id: None,
        service_account: false,
        id: None,
        project_id: None,
        application_id: None,
        tool_id: None,
        expires_at: None,
        note: None,
        allowed_models: Some(vec!["*".into()]),
        key_alias: None,
    };
    let legacy_doc = change("c_99_legacy_create", vec![with_wild.clone()]);
    let (preview, _) = plan_keys(&legacy, &legacy_doc, legacy_display, false)
        .await
        .unwrap();
    assert!(!preview.ok);
    assert!(preview
        .errors
        .iter()
        .any(|error| error.contains("virtual_keys.allowed_models")));
    let blocked = apply_keys(&legacy_registry, &legacy, &legacy_doc, legacy_display)
        .await
        .unwrap();
    assert!(!blocked.ok);
    assert!(blocked
        .errors
        .iter()
        .any(|error| error.contains("virtual_keys.allowed_models")));
    assert_eq!(count_keys(&legacy).await, 0);
    assert_eq!(
        audit_column(&legacy_registry, "c_99_legacy_create", "result").await,
        "rejected"
    );

    // 老库已有密钥：set 非空（含 *）拒绝指名列；set 空数组照常清空；不带名单签发照常
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES ('vk_legacy','t1','hash',1,'u-old','org-old')",
    )
    .execute(&legacy)
    .await
    .unwrap();
    for models in [vec!["*".to_string()], vec!["m-alpha".to_string()]] {
        let doc = change(
            "c_99_legacy_set",
            vec![Op::KeySetAllowedModels {
                id: "vk_legacy".into(),
                allowed_models: models,
            }],
        );
        let report = apply_keys(&legacy_registry, &legacy, &doc, legacy_display)
            .await
            .unwrap();
        assert!(!report.ok);
        assert!(report
            .errors
            .iter()
            .any(|error| error.contains("virtual_keys.allowed_models")));
    }
    let clear_doc = change(
        "c_99_legacy_clear",
        vec![Op::KeySetAllowedModels {
            id: "vk_legacy".into(),
            allowed_models: vec![],
        }],
    );
    let cleared = apply_keys(&legacy_registry, &legacy, &clear_doc, legacy_display)
        .await
        .unwrap();
    assert!(cleared.ok, "{:?}", cleared.errors);
    let no_models = Op::KeyCreate {
        user_id: Some("u-old".into()),
        team_id: None,
        organization_id: Some("org-old".into()),
        agent_id: None,
        service_account: false,
        id: None,
        project_id: None,
        application_id: None,
        tool_id: None,
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
    };
    let issued = apply_keys(
        &legacy_registry,
        &legacy,
        &change("c_99_legacy_plain", vec![no_models]),
        legacy_display,
    )
    .await
    .unwrap();
    assert!(issued.ok, "{:?}", issued.errors);
}

/// #99：设计口径「不带字段按清空」——key.set_allowed_models 省略 allowed_models 与显式空数组等价；
/// 显式 null 仍按类型非法拒绝（保持原有语义）。
#[test]
fn allowed_models_omitted_field_clears_like_empty_array_and_rejects_null() {
    let omitted: Op =
        serde_json::from_str(r#"{"op":"key.set_allowed_models","id":"vk_1"}"#).unwrap();
    let empty: Op =
        serde_json::from_str(r#"{"op":"key.set_allowed_models","id":"vk_1","allowed_models":[]}"#)
            .unwrap();
    match (omitted, empty) {
        (
            Op::KeySetAllowedModels {
                id: omitted_id,
                allowed_models: omitted_models,
            },
            Op::KeySetAllowedModels {
                id: empty_id,
                allowed_models: empty_models,
            },
        ) => {
            assert_eq!(omitted_id, "vk_1");
            assert_eq!(omitted_id, empty_id);
            assert!(
                omitted_models.is_empty(),
                "省略字段按清空处理：{omitted_models:?}"
            );
            assert_eq!(omitted_models, empty_models);
        }
        other => panic!("应解析为 key.set_allowed_models：{other:?}"),
    }
    let err = serde_json::from_str::<Op>(
        r#"{"op":"key.set_allowed_models","id":"vk_1","allowed_models":null}"#,
    )
    .unwrap_err();
    assert!(err.to_string().contains("invalid type"), "{err}");
}

/// #99：省略 allowed_models 的变更文档经 apply 落库为清空（NULL），不重载；老库缺列时跳过写列照常成功。
#[tokio::test]
async fn allowed_models_omitted_field_clears_on_apply_and_legacy_column_skips_write() {
    let registry = registry_pool().await;
    let keys = keys_pool(ALL_KEY_COLUMNS).await;
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, allowed_models) VALUES ('vk_99','t1','hash99',1,'u1','o1','[\"m-alpha\"]')",
    )
    .execute(&keys)
    .await
    .unwrap();
    let display = DisplayColumns::detect_keys(&keys).await;
    let doc: ChangeDoc = serde_json::from_str(
        r#"{"change_id":"c_99_omitted","actor":"admin","reason":"test","source_ip":"127.0.0.1","ops":[{"op":"key.set_allowed_models","id":"vk_99"}]}"#,
    )
    .unwrap();
    let applied = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(applied.ok, "{:?}", applied.errors);
    assert!(!applied.reload_required);
    assert!(no_plaintext(&applied));
    assert!(
        key_text(&keys, "vk_99", "allowed_models").await.is_none(),
        "省略字段按清空落 NULL"
    );
    let change = &applied.changes[0];
    assert_eq!(
        change.before.as_ref().unwrap()["allowed_models"],
        serde_json::json!(["m-alpha"])
    );
    assert!(
        change
            .after
            .as_ref()
            .unwrap()
            .get("allowed_models")
            .is_none_or(|value| value.is_null()),
        "{:?}",
        change.after
    );

    // 老库缺 allowed_models 列：显式空数组与省略字段都不写缺列、照常成功
    let legacy_registry = registry_pool().await;
    let legacy = keys_pool(&[]).await;
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES ('vk_legacy','t1','hash-legacy',1,'u1','o1')",
    )
    .execute(&legacy)
    .await
    .unwrap();
    let legacy_display = DisplayColumns::detect_keys(&legacy).await;
    let legacy_doc: ChangeDoc = serde_json::from_str(
        r#"{"change_id":"c_99_omitted_legacy","actor":"admin","reason":"test","source_ip":"127.0.0.1","ops":[{"op":"key.set_allowed_models","id":"vk_legacy"}]}"#,
    )
    .unwrap();
    let cleared = apply_keys(&legacy_registry, &legacy, &legacy_doc, legacy_display)
        .await
        .unwrap();
    assert!(cleared.ok, "{:?}", cleared.errors);
}
