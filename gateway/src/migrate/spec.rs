//! 迁移版本规格与三库静态迁移表。
//!
//! 纯数据：版本号从 1 开始，步骤有「整条 SQL」「缺才加列」「列在才执行」三种形状。
//! 修改这里就是改迁移链：版本号保持有序，既有版本的内容与顺序不可改。

pub(crate) const EXIT_OK: i32 = 0;
pub(crate) const EXIT_INVALID: i32 = 2;
pub(crate) const EXIT_FAILED: i32 = 4;

/// 迁移记录表。每个库各一张，列固定这三列。
pub(crate) const MIGRATIONS_DDL: &str = "CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
)";

/// 一个迁移步骤。三种形状让「全新库」「只有核心列的老库」「半新半旧的库」都收敛到同一形状，
/// 重复跑是空操作。
pub(crate) enum Step {
    /// 建表、建索引这类用 `IF NOT EXISTS` 写的语句。
    Sql(&'static str),
    /// 加一列：SQLite 的 `ADD COLUMN` 不支持 `IF NOT EXISTS`，先查表结构、缺才加。
    AddColumn {
        table: &'static str,
        column: &'static str,
        ddl: &'static str,
    },
    /// 列存在才执行：给既有版本补兼容（老库有旧列才回填/删除，新形状库没有该列时跳过）。
    SqlIfColumn {
        table: &'static str,
        column: &'static str,
        sql: &'static str,
    },
}

/// 一个版本：版本号从 1 开始，`0` 表示「没有迁移记录的老库」。
pub(crate) struct Migration {
    pub version: i32,
    pub name: &'static str,
    pub steps: &'static [Step],
}

// ─── 登记库：核心表 → 展示列 → 审计表 ────────────────────────────────────────
//
// 权威形状是仓库里的 `gateway/registry-schema.sql`（单测直接拿它比对列集合）。
pub(crate) const REGISTRY: &[Migration] = &[
    Migration {
        version: 1,
        name: "core tables",
        steps: &[
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS providers (
                   id TEXT PRIMARY KEY,
                   name TEXT NOT NULL,
                   credential_ref TEXT NOT NULL,
                   enabled INTEGER NOT NULL DEFAULT 1
                 )",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS endpoints (
                   id TEXT PRIMARY KEY,
                   provider_id TEXT NOT NULL REFERENCES providers(id),
                   model_name TEXT NOT NULL,
                   native_format TEXT NOT NULL DEFAULT 'anthropic_messages',
                   upstream_model TEXT NOT NULL,
                   base_url TEXT NOT NULL,
                   model_kind TEXT NOT NULL DEFAULT 'chat',
                   priority INTEGER NOT NULL DEFAULT 0,
                   enabled INTEGER NOT NULL DEFAULT 1,
                   model_version TEXT,
                   context_window INTEGER,
                   max_output_tokens INTEGER
                 )",
            ),
            Step::Sql("CREATE INDEX IF NOT EXISTS idx_endpoints_model ON endpoints(model_name)"),
        ],
    },
    Migration {
        version: 2,
        name: "display columns",
        steps: &[
            Step::AddColumn {
                table: "providers",
                column: "logo",
                ddl: "ALTER TABLE providers ADD COLUMN logo TEXT",
            },
            Step::AddColumn {
                table: "providers",
                column: "logo_color",
                ddl: "ALTER TABLE providers ADD COLUMN logo_color TEXT",
            },
            Step::AddColumn {
                table: "endpoints",
                column: "input_modalities",
                ddl: "ALTER TABLE endpoints ADD COLUMN input_modalities TEXT",
            },
            Step::AddColumn {
                table: "endpoints",
                column: "effort_levels",
                ddl: "ALTER TABLE endpoints ADD COLUMN effort_levels TEXT",
            },
            Step::AddColumn {
                table: "endpoints",
                column: "effort_default",
                ddl: "ALTER TABLE endpoints ADD COLUMN effort_default TEXT",
            },
            Step::AddColumn {
                table: "endpoints",
                column: "system_prompt_update",
                ddl: "ALTER TABLE endpoints ADD COLUMN system_prompt_update TEXT",
            },
            Step::AddColumn {
                table: "endpoints",
                column: "tool_update",
                ddl: "ALTER TABLE endpoints ADD COLUMN tool_update TEXT",
            },
        ],
    },
    Migration {
        version: 3,
        name: "audit table",
        steps: &[
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS admin_changes (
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
                 )",
            ),
            // 第一版审计表只有 5 列；后补的几列在这里补齐（写入路径的 ensure_audit 仍是兜底）。
            Step::AddColumn {
                table: "admin_changes",
                column: "payload_sha256",
                ddl: "ALTER TABLE admin_changes ADD COLUMN payload_sha256 TEXT NOT NULL DEFAULT ''",
            },
            Step::AddColumn {
                table: "admin_changes",
                column: "source_ip",
                ddl: "ALTER TABLE admin_changes ADD COLUMN source_ip TEXT NOT NULL DEFAULT ''",
            },
            Step::AddColumn {
                table: "admin_changes",
                column: "category",
                ddl: "ALTER TABLE admin_changes ADD COLUMN category TEXT NOT NULL DEFAULT 'config'",
            },
            Step::AddColumn {
                table: "admin_changes",
                column: "scope",
                ddl: "ALTER TABLE admin_changes ADD COLUMN scope TEXT",
            },
            Step::AddColumn {
                table: "admin_changes",
                column: "detail",
                ddl: "ALTER TABLE admin_changes ADD COLUMN detail TEXT NOT NULL DEFAULT ''",
            },
            Step::AddColumn {
                table: "admin_changes",
                column: "changes_json",
                ddl: "ALTER TABLE admin_changes ADD COLUMN changes_json TEXT NOT NULL DEFAULT '[]'",
            },
        ],
    },
    Migration {
        version: 4,
        name: "provider catalog & credentials",
        steps: &[
            // 接入方目录（M2.1）：类型、官网、取 key 链接、排序。全部可空或有默认值，老行不受影响。
            Step::AddColumn {
                table: "providers",
                column: "type",
                ddl: "ALTER TABLE providers ADD COLUMN type TEXT DEFAULT 'custom'",
            },
            Step::AddColumn {
                table: "providers",
                column: "website",
                ddl: "ALTER TABLE providers ADD COLUMN website TEXT",
            },
            Step::AddColumn {
                table: "providers",
                column: "api_key_url",
                ddl: "ALTER TABLE providers ADD COLUMN api_key_url TEXT",
            },
            Step::AddColumn {
                table: "providers",
                column: "sort_order",
                ddl: "ALTER TABLE providers ADD COLUMN sort_order INTEGER",
            },
            // 上游密钥（M2.1）：密文、指纹、掩码。明文永不落库。
            Step::AddColumn {
                table: "providers",
                column: "credential_mode",
                // 不给默认值：老行留 NULL，读路径据此继续走环境变量，等 import-credentials 搬完再变 stored。
                ddl: "ALTER TABLE providers ADD COLUMN credential_mode TEXT",
            },
            Step::AddColumn {
                table: "providers",
                column: "credential_ciphertext",
                ddl: "ALTER TABLE providers ADD COLUMN credential_ciphertext TEXT",
            },
            Step::AddColumn {
                table: "providers",
                column: "credential_fingerprint",
                ddl: "ALTER TABLE providers ADD COLUMN credential_fingerprint TEXT",
            },
            Step::AddColumn {
                table: "providers",
                column: "credential_hint",
                ddl: "ALTER TABLE providers ADD COLUMN credential_hint TEXT",
            },
        ],
    },
    Migration {
        version: 5,
        name: "settings",
        steps: &[Step::Sql(
            "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        )],
    },
    Migration {
        version: 6,
        name: "model prices",
        steps: &[
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS model_prices (
                   id TEXT NOT NULL,
                   version INTEGER NOT NULL,
                   provider_id TEXT NOT NULL DEFAULT '',
                   model TEXT NOT NULL,
                   native_format TEXT NOT NULL DEFAULT '',
                   currency TEXT NOT NULL DEFAULT 'USD',
                   input_price_micros INTEGER NOT NULL,
                   output_price_micros INTEGER NOT NULL,
                   cache_read_price_micros INTEGER NOT NULL,
                   cache_write_price_micros INTEGER,
                   effective_from TEXT NOT NULL,
                   effective_to TEXT,
                   note TEXT,
                   created_at TEXT NOT NULL,
                   change_id TEXT,
                   PRIMARY KEY (id, version)
                 )",
            ),
            Step::Sql(
                "CREATE INDEX IF NOT EXISTS idx_model_prices_scope ON model_prices(provider_id, model, native_format, effective_from)",
            ),
            Step::Sql(
                "CREATE INDEX IF NOT EXISTS idx_model_prices_model ON model_prices(model)",
            ),
        ],
    },
    Migration {
        version: 7,
        name: "remove model prices",
        steps: &[Step::Sql("DROP TABLE IF EXISTS model_prices")],
    },
    Migration {
        version: 8,
        name: "model catalog, visibility and quotas",
        steps: &[
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS model_groups (\n                   id TEXT PRIMARY KEY,\n                   display_name TEXT,\n                   description TEXT,\n                   published INTEGER NOT NULL DEFAULT 1,\n                   default_context_window INTEGER,\n                   default_max_output_tokens INTEGER,\n                   sort_strategy TEXT NOT NULL DEFAULT 'priority',\n                   sort_order INTEGER\n                 )",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS model_group_visibility (\n                   model_group_id TEXT NOT NULL,\n                   org_id TEXT NOT NULL,\n                   PRIMARY KEY (model_group_id, org_id)\n                 )",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS quota_policies (\n                   scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','project','key')),\n                   scope_id TEXT NOT NULL,\n                   period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')),\n                   max_amount_micros INTEGER,\n                   max_tokens INTEGER,\n                   max_requests INTEGER,\n                   rpm INTEGER,\n                   tpm INTEGER,\n                   concurrency INTEGER,\n                   limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')),\n                   overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('reject','alert','downgrade')),\n                   reason TEXT NOT NULL DEFAULT '',\n                   updated_by TEXT NOT NULL DEFAULT '',\n                   updated_at TEXT NOT NULL DEFAULT '',\n                   PRIMARY KEY (scope_kind, scope_id)\n                 )",
            ),
            Step::Sql(
                "CREATE INDEX IF NOT EXISTS idx_model_group_visibility_org ON model_group_visibility(org_id)",
            ),
        ],
    },
    Migration {
        version: 9,
        name: "quota scopes for identity model",
        steps: &[
            // 作用域从 org/project/key 扩到 org/team/team_member/project/user/key；
            // SQLite 无法改 CHECK，只能建新表 → 搬数据 → 删旧表 → 改名。
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS quota_policies_v9 (\n                   scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','team','team_member','project','user','key')),\n                   scope_id TEXT NOT NULL,\n                   period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')),\n                   max_amount_micros INTEGER,\n                   max_tokens INTEGER,\n                   max_requests INTEGER,\n                   rpm INTEGER,\n                   tpm INTEGER,\n                   concurrency INTEGER,\n                   limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')),\n                   overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')),\n                   reason TEXT NOT NULL DEFAULT '',\n                   updated_by TEXT NOT NULL DEFAULT '',\n                   updated_at TEXT NOT NULL DEFAULT '',\n                   PRIMARY KEY (scope_kind, scope_id)\n                 )",
            ),
            Step::Sql(
                "INSERT INTO quota_policies_v9 (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at) SELECT scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at FROM quota_policies",
            ),
            Step::Sql("DROP TABLE quota_policies"),
            Step::Sql("ALTER TABLE quota_policies_v9 RENAME TO quota_policies"),
        ],
    },
    Migration {
        version: 10,
        name: "quota scopes for agent and customer budgets",
        steps: &[
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS quota_policies_v10 (\n                   scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','team','team_member','project','user','key','agent','customer')),\n                   scope_id TEXT NOT NULL,\n                   period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')),\n                   max_amount_micros INTEGER,\n                   max_tokens INTEGER,\n                   max_requests INTEGER,\n                   rpm INTEGER,\n                   tpm INTEGER,\n                   concurrency INTEGER,\n                   limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')),\n                   overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')),\n                   reason TEXT NOT NULL DEFAULT '',\n                   updated_by TEXT NOT NULL DEFAULT '',\n                   updated_at TEXT NOT NULL DEFAULT '',\n                   PRIMARY KEY (scope_kind, scope_id)\n                 )",
            ),
            Step::Sql(
                "INSERT INTO quota_policies_v10 (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at) SELECT scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at FROM quota_policies",
            ),
            Step::Sql("DROP TABLE quota_policies"),
            Step::Sql("ALTER TABLE quota_policies_v10 RENAME TO quota_policies"),
        ],
    },
    Migration {
        version: 11,
        name: "remove customer quota scope",
        steps: &[
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS quota_policies_v11 (\n                   scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','team','team_member','project','user','key','agent')),\n                   scope_id TEXT NOT NULL,\n                   period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')),\n                   max_amount_micros INTEGER,\n                   max_tokens INTEGER,\n                   max_requests INTEGER,\n                   rpm INTEGER,\n                   tpm INTEGER,\n                   concurrency INTEGER,\n                   limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')),\n                   overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')),\n                   reason TEXT NOT NULL DEFAULT '',\n                   updated_by TEXT NOT NULL DEFAULT '',\n                   updated_at TEXT NOT NULL DEFAULT '',\n                   PRIMARY KEY (scope_kind, scope_id)\n                 )",
            ),
            Step::Sql(
                "INSERT INTO quota_policies_v11 (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at) SELECT scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at FROM quota_policies WHERE scope_kind != 'customer'",
            ),
            Step::Sql("DROP TABLE quota_policies"),
            Step::Sql("ALTER TABLE quota_policies_v11 RENAME TO quota_policies"),
        ],
    },
    Migration {
        version: 12,
        name: "mcp bridge switch",
        steps: &[Step::AddColumn {
            table: "endpoints",
            column: "mcp_bridge_enabled",
            ddl: "ALTER TABLE endpoints ADD COLUMN mcp_bridge_enabled INTEGER NOT NULL DEFAULT 0",
        }],
    },
    Migration {
        version: 13,
        name: "mcp credentials",
        steps: &[Step::Sql(
            "CREATE TABLE IF NOT EXISTS mcp_credentials (origin TEXT PRIMARY KEY, ciphertext TEXT NOT NULL, fingerprint TEXT NOT NULL, hint TEXT NOT NULL, updated_at TEXT NOT NULL)",
        )],
    },
];

// ─── 身份库：核心表 → 展示名 → 密钥归属列 → 密钥签发列 ──────────────────────
//
// 权威形状是管理面仓库 `scripts/dev-init-db.sh` 里那三条建表语句。
pub(crate) const KEYS: &[Migration] = &[
    Migration {
        version: 1,
        name: "core tables",
        steps: &[
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS organizations (
                   id TEXT PRIMARY KEY,
                   tenant_id TEXT NOT NULL,
                   kind TEXT NOT NULL,
                   enabled INTEGER NOT NULL
                 )",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS subjects (
                   id TEXT PRIMARY KEY,
                   tenant_id TEXT NOT NULL,
                   kind TEXT NOT NULL,
                   org_id TEXT NOT NULL,
                   enabled INTEGER NOT NULL
                 )",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS virtual_keys (
                   id TEXT PRIMARY KEY,
                   tenant_id TEXT NOT NULL,
                   subject_id TEXT NOT NULL,
                   key_hash TEXT NOT NULL UNIQUE,
                   enabled INTEGER NOT NULL
                 )",
            ),
        ],
    },
    Migration {
        version: 2,
        name: "display names",
        steps: &[
            Step::AddColumn {
                table: "organizations",
                column: "name",
                ddl: "ALTER TABLE organizations ADD COLUMN name TEXT",
            },
            Step::AddColumn {
                table: "subjects",
                column: "name",
                ddl: "ALTER TABLE subjects ADD COLUMN name TEXT",
            },
        ],
    },
    Migration {
        version: 3,
        name: "key attribution columns",
        steps: &[
            Step::AddColumn {
                table: "virtual_keys",
                column: "default_project_id",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN default_project_id TEXT",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "default_application_id",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN default_application_id TEXT",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "default_tool_id",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN default_tool_id TEXT",
            },
        ],
    },
    Migration {
        version: 4,
        name: "key issuance columns",
        steps: &[
            Step::AddColumn {
                table: "virtual_keys",
                column: "expires_at",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN expires_at TEXT",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "key_prefix",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN key_prefix TEXT",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "created_at",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN created_at TEXT",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "note",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN note TEXT",
            },
        ],
    },
    Migration {
        version: 5,
        name: "attribution dictionary and cost center",
        steps: &[
            Step::AddColumn {
                table: "organizations",
                column: "cost_center",
                ddl: "ALTER TABLE organizations ADD COLUMN cost_center TEXT",
            },
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS dictionary_entries (
                   kind TEXT NOT NULL CHECK(kind IN ('project', 'application', 'tool')),
                   id TEXT NOT NULL,
                   tenant_id TEXT NOT NULL,
                   name TEXT,
                   enabled INTEGER NOT NULL,
                   PRIMARY KEY (kind, id)
                 )",
            ),
        ],
    },
    Migration {
        version: 6,
        name: "contacts and key model visibility",
        steps: &[
            Step::AddColumn {
                table: "virtual_keys",
                column: "allowed_models",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN allowed_models TEXT",
            },
            Step::AddColumn {
                table: "organizations",
                column: "contact_name",
                ddl: "ALTER TABLE organizations ADD COLUMN contact_name TEXT",
            },
            Step::AddColumn {
                table: "organizations",
                column: "contact_email",
                ddl: "ALTER TABLE organizations ADD COLUMN contact_email TEXT",
            },
        ],
    },
    Migration {
        version: 7,
        name: "identity model: users, memberships, teams, projects, agents, customers",
        steps: &[
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS users (\n                   id TEXT PRIMARY KEY,\n                   tenant_id TEXT NOT NULL,\n                   kind TEXT NOT NULL DEFAULT 'internal',\n                   login_name TEXT,\n                   display_name TEXT,\n                   password_hash TEXT,\n                   enabled INTEGER NOT NULL DEFAULT 1,\n                   status TEXT NOT NULL DEFAULT 'active',\n                   must_change_password INTEGER NOT NULL DEFAULT 0,\n                   user_role TEXT,\n                   budget_id TEXT,\n                   spend_micros INTEGER NOT NULL DEFAULT 0,\n                   last_login_at TEXT,\n                   name TEXT,\n                   created_by TEXT,\n                   created_at TEXT,\n                   updated_by TEXT,\n                   updated_at TEXT\n                 )",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS organization_memberships (\n                   user_id TEXT NOT NULL,\n                   organization_id TEXT NOT NULL,\n                   user_role TEXT NOT NULL DEFAULT 'org_member',\n                   enabled INTEGER NOT NULL DEFAULT 1,\n                   spend_micros INTEGER NOT NULL DEFAULT 0,\n                   budget_id TEXT,\n                   created_by TEXT,\n                   created_at TEXT,\n                   updated_by TEXT,\n                   updated_at TEXT,\n                   PRIMARY KEY (user_id, organization_id)\n                 )",
            ),
            Step::Sql(
                "CREATE INDEX IF NOT EXISTS idx_org_memberships_org ON organization_memberships(organization_id)",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS teams (\n                   id TEXT PRIMARY KEY,\n                   tenant_id TEXT NOT NULL,\n                   organization_id TEXT,\n                   name TEXT,\n                   team_alias TEXT,\n                   description TEXT,\n                   enabled INTEGER NOT NULL DEFAULT 1,\n                   budget_id TEXT,\n                   spend_micros INTEGER NOT NULL DEFAULT 0,\n                   models TEXT,\n                   created_by TEXT,\n                   created_at TEXT,\n                   updated_by TEXT,\n                   updated_at TEXT\n                 )",
            ),
            Step::Sql(
                "CREATE INDEX IF NOT EXISTS idx_teams_org ON teams(organization_id)",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS team_memberships (\n                   team_id TEXT NOT NULL,\n                   user_id TEXT NOT NULL,\n                   role TEXT NOT NULL DEFAULT 'user',\n                   enabled INTEGER NOT NULL DEFAULT 1,\n                   spend_micros INTEGER NOT NULL DEFAULT 0,\n                   budget_id TEXT,\n                   created_by TEXT,\n                   created_at TEXT,\n                   updated_by TEXT,\n                   updated_at TEXT,\n                   PRIMARY KEY (team_id, user_id)\n                 )",
            ),
            Step::Sql(
                "CREATE INDEX IF NOT EXISTS idx_team_memberships_user ON team_memberships(user_id)",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS projects (\n                   id TEXT PRIMARY KEY,\n                   tenant_id TEXT NOT NULL,\n                   team_id TEXT,\n                   project_alias TEXT,\n                   name TEXT,\n                   description TEXT,\n                   enabled INTEGER NOT NULL DEFAULT 1,\n                   budget_id TEXT,\n                   spend_micros INTEGER NOT NULL DEFAULT 0,\n                   models TEXT,\n                   created_by TEXT,\n                   created_at TEXT,\n                   updated_by TEXT,\n                   updated_at TEXT\n                 )",
            ),
            Step::Sql(
                "CREATE INDEX IF NOT EXISTS idx_projects_team ON projects(team_id)",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS agents (\n                   id TEXT PRIMARY KEY,\n                   tenant_id TEXT NOT NULL,\n                   name TEXT,\n                   enabled INTEGER NOT NULL DEFAULT 1,\n                   kill_switch INTEGER NOT NULL DEFAULT 0,\n                   metadata TEXT,\n                   prompt TEXT,\n                   budget_id TEXT,\n                   spend_micros INTEGER NOT NULL DEFAULT 0,\n                   created_by TEXT,\n                   created_at TEXT,\n                   updated_by TEXT,\n                   updated_at TEXT\n                 )",
            ),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS customers (\n                   id TEXT PRIMARY KEY,\n                   tenant_id TEXT NOT NULL,\n                   name TEXT,\n                   alias TEXT,\n                   metadata TEXT,\n                   budget_id TEXT,\n                   spend_micros INTEGER NOT NULL DEFAULT 0,\n                   created_by TEXT,\n                   created_at TEXT,\n                   updated_by TEXT,\n                   updated_at TEXT\n                 )",
            ),
            // virtual_keys 新归属列（全部可空 / 有默认值，旧行不受影响）；旧 subject_id 保留过渡。
            Step::AddColumn {
                table: "virtual_keys",
                column: "user_id",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN user_id TEXT",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "organization_id",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN organization_id TEXT",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "team_id",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN team_id TEXT",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "project_id",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN project_id TEXT",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "agent_id",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN agent_id TEXT",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "is_service_account",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN is_service_account INTEGER NOT NULL DEFAULT 0",
            },
            Step::AddColumn {
                table: "virtual_keys",
                column: "metadata",
                ddl: "ALTER TABLE virtual_keys ADD COLUMN metadata TEXT",
            },
            // 回填：旧 subjects 拆开（person → users，agent → agents），字典 project → projects，
            // 密钥归属列按旧 subject 推导；team/project 归属留空等后续补录。
            Step::Sql(
                "INSERT OR IGNORE INTO users (id, tenant_id, kind, enabled, status, name) SELECT id, tenant_id, 'internal', enabled, CASE WHEN enabled <> 0 THEN 'active' ELSE 'disabled' END, name FROM subjects WHERE kind = 'person'",
            ),
            Step::Sql(
                "INSERT OR IGNORE INTO agents (id, tenant_id, name, enabled) SELECT id, tenant_id, name, enabled FROM subjects WHERE kind = 'agent'",
            ),
            Step::Sql(
                "INSERT OR IGNORE INTO projects (id, tenant_id, name, enabled) SELECT id, tenant_id, name, enabled FROM dictionary_entries WHERE kind = 'project'",
            ),
            // 三条密钥回填按 subject_id 列探测：老库有旧归属列才执行；新形状库没有该列时跳过。
            // 只填空列；同标识用户 / 智能体跨租户、或旧 person 对应的用户已在其他组织有成员关系时，
            // 视为跨组织冲突不回填归属列，避免把老密钥转给别的组织。
            Step::SqlIfColumn {
                table: "virtual_keys",
                column: "subject_id",
                sql: "UPDATE virtual_keys SET user_id = subject_id WHERE user_id IS NULL AND EXISTS (SELECT 1 FROM subjects s WHERE s.id = virtual_keys.subject_id AND s.kind = 'person' AND EXISTS (SELECT 1 FROM users u WHERE u.id = s.id AND u.tenant_id = s.tenant_id) AND NOT EXISTS (SELECT 1 FROM organization_memberships m WHERE m.user_id = s.id AND m.organization_id <> s.org_id))",
            },
            Step::SqlIfColumn {
                table: "virtual_keys",
                column: "subject_id",
                sql: "UPDATE virtual_keys SET agent_id = subject_id WHERE agent_id IS NULL AND EXISTS (SELECT 1 FROM subjects s WHERE s.id = virtual_keys.subject_id AND s.kind = 'agent' AND EXISTS (SELECT 1 FROM agents a WHERE a.id = s.id AND a.tenant_id = s.tenant_id))",
            },
            Step::SqlIfColumn {
                table: "virtual_keys",
                column: "subject_id",
                sql: "UPDATE virtual_keys SET organization_id = (SELECT s.org_id FROM subjects s WHERE s.id = virtual_keys.subject_id) WHERE organization_id IS NULL AND EXISTS (SELECT 1 FROM subjects s WHERE s.id = virtual_keys.subject_id AND (s.kind NOT IN ('person', 'agent') OR (s.kind = 'person' AND EXISTS (SELECT 1 FROM users u WHERE u.id = s.id AND u.tenant_id = s.tenant_id) AND NOT EXISTS (SELECT 1 FROM organization_memberships m WHERE m.user_id = s.id AND m.organization_id <> s.org_id)) OR (s.kind = 'agent' AND EXISTS (SELECT 1 FROM agents a WHERE a.id = s.id AND a.tenant_id = s.tenant_id))))",
            },
        ],
    },
    Migration {
        version: 8,
        name: "backfill org memberships for migrated subjects",
        steps: &[
            // v7 把旧 person 主体迁进 users，但没建组织成员关系；新模型数据面要求用户具备
            // 启用中的组织成员关系，这里按旧主体所属组织补一条（已有同组织行不动）。
            // 只补同租户且尚无其他组织成员关系的用户，避免把组织可见性带给别的组织或租户。
            Step::Sql(
                "INSERT OR IGNORE INTO organization_memberships (user_id, organization_id, user_role, enabled) SELECT s.id, s.org_id, 'org_member', CASE WHEN s.enabled <> 0 THEN 1 ELSE 0 END FROM subjects s JOIN users u ON u.id = s.id WHERE s.kind = 'person' AND u.tenant_id = s.tenant_id AND NOT EXISTS (SELECT 1 FROM organization_memberships m WHERE m.user_id = s.id AND m.organization_id <> s.org_id)",
            ),
        ],
    },
    Migration {
        version: 9,
        name: "drop legacy subjects and virtual_keys.subject_id",
        steps: &[
            // 只删 subject_id 一列，其余列与值（含手工补的 blocked / key_alias）原样保留；
            // 没有该列的新形状库跳过。旧行新归属列已由 v7/v8 回填。
            Step::SqlIfColumn {
                table: "virtual_keys",
                column: "subject_id",
                sql: "ALTER TABLE virtual_keys DROP COLUMN subject_id",
            },
            Step::Sql("DROP TABLE subjects"),
            // 项目已迁入 projects（v7）；归属字典不再保留 project 旧行与旧约束入口。
            Step::Sql("DELETE FROM dictionary_entries WHERE kind = 'project'"),
        ],
    },
    Migration {
        version: 10,
        name: "block virtual keys",
        steps: &[Step::AddColumn {
            table: "virtual_keys",
            column: "blocked",
            ddl: "ALTER TABLE virtual_keys ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0",
        }],
    },
    Migration {
        version: 11,
        name: "remove customers table",
        steps: &[Step::Sql("DROP TABLE IF EXISTS customers")],
    },
    Migration {
        version: 12,
        name: "organization models list",
        steps: &[Step::AddColumn {
            table: "organizations",
            column: "models",
            ddl: "ALTER TABLE organizations ADD COLUMN models TEXT",
        }],
    },
    Migration {
        version: 13,
        name: "virtual key alias",
        steps: &[Step::AddColumn {
            table: "virtual_keys",
            column: "key_alias",
            ddl: "ALTER TABLE virtual_keys ADD COLUMN key_alias TEXT",
        }],
    },
    Migration {
        version: 14,
        name: "display names and dictionary cleanup",
        steps: &[
            // v7 只写了 users.name；用户列表、搜索与详情读 display_name，从同一行回填。
            Step::Sql(
                "UPDATE users SET display_name = name WHERE display_name IS NULL AND name IS NOT NULL",
            ),
            // 按新模型重建字典表：只保留 application / tool，去掉 project 旧约束入口；残留 project 行直接删除。
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS dictionary_entries_v14 (\n                   kind TEXT NOT NULL CHECK(kind IN ('application','tool')),\n                   id TEXT NOT NULL,\n                   tenant_id TEXT NOT NULL,\n                   name TEXT,\n                   enabled INTEGER NOT NULL,\n                   PRIMARY KEY (kind, id)\n                 )",
            ),
            Step::Sql(
                "INSERT INTO dictionary_entries_v14 (kind, id, tenant_id, name, enabled) SELECT kind, id, tenant_id, name, enabled FROM dictionary_entries WHERE kind IN ('application', 'tool')",
            ),
            Step::Sql("DROP TABLE dictionary_entries"),
            Step::Sql("ALTER TABLE dictionary_entries_v14 RENAME TO dictionary_entries"),
        ],
    },
];

// ─── 用量库：用量事件表 ──────────────────────────────────────────────────────
//
// 权威形状是 `usage::sink` 的 `DDL`（网关第一次写入时也自建同一份）。
pub(crate) const USAGE: &[Migration] = &[
    Migration {
        version: 1,
        name: "usage events table",
        steps: &[
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS usage_events (
               request_id     TEXT PRIMARY KEY,
               ts             TEXT NOT NULL,
               tenant_id      TEXT NOT NULL,
               virtual_key_id TEXT,
               subject_kind   TEXT,
               subject_id     TEXT,
               org_id         TEXT,
               org_kind       TEXT,
               project_id     TEXT,
               project_source TEXT,
               application_id TEXT,
               application_source TEXT,
               tool_id        TEXT,
               tool_source    TEXT,
               provider       TEXT,
               model          TEXT,
               endpoint_id    TEXT,
               status_code    INTEGER,
               tokens_in      INTEGER,
               tokens_out     INTEGER,
               cached_tokens  INTEGER,
               usage_state    TEXT,
               latency_ms     INTEGER,
               ttft_ms        INTEGER
             )",
            ),
            Step::Sql("CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts)"),
            Step::Sql("CREATE INDEX IF NOT EXISTS idx_usage_status ON usage_events(status_code)"),
            Step::Sql("CREATE INDEX IF NOT EXISTS idx_usage_endpoint ON usage_events(endpoint_id)"),
        ],
    },
    Migration {
        version: 2,
        name: "usage daily summary",
        steps: &[
            Step::Sql(
                r#"CREATE TABLE IF NOT EXISTS usage_daily (
        day            TEXT NOT NULL,
        org_id         TEXT NOT NULL,
        org_kind       TEXT NOT NULL,
        project_id     TEXT NOT NULL,
        application_id TEXT NOT NULL,
        virtual_key_id TEXT NOT NULL,
        model          TEXT NOT NULL,
        provider       TEXT NOT NULL,
        endpoint_id    TEXT NOT NULL,
        status_code    INTEGER NOT NULL,
        calls          INTEGER NOT NULL,
        failed         INTEGER NOT NULL,
        rejected       INTEGER NOT NULL,
        tokens_in      INTEGER NOT NULL,
        tokens_out     INTEGER NOT NULL,
        cached_tokens  INTEGER NOT NULL,
        not_captured   INTEGER NOT NULL,
        last_ts        TEXT NOT NULL,
        PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
    )"#,
            ),
            Step::Sql(
                r#"INSERT OR REPLACE INTO usage_daily (
        day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code,
        calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts
    )
    SELECT
        substr(ts, 1, 10),
        COALESCE(org_id, ''),
        COALESCE(org_kind, ''),
        COALESCE(project_id, ''),
        COALESCE(application_id, ''),
        COALESCE(virtual_key_id, ''),
        COALESCE(model, ''),
        COALESCE(provider, ''),
        COALESCE(endpoint_id, ''),
        COALESCE(status_code, 0),
        COUNT(*),
        COALESCE(SUM(CASE WHEN status_code >= 500 THEN 1 ELSE 0 END), 0),
        COALESCE(SUM(CASE WHEN status_code IN (401, 429) THEN 1 ELSE 0 END), 0),
        COALESCE(SUM(tokens_in), 0),
        COALESCE(SUM(tokens_out), 0),
        COALESCE(SUM(cached_tokens), 0),
        COALESCE(SUM(CASE WHEN usage_state = 'not_captured' THEN 1 ELSE 0 END), 0),
        COALESCE(MAX(ts), '')
    FROM usage_events
    GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10"#,
            ),
        ],
    },
    Migration {
        version: 3,
        name: "usage meta",
        steps: &[Step::Sql(
            "CREATE TABLE IF NOT EXISTS usage_meta (\n        key   TEXT PRIMARY KEY,\n        value TEXT NOT NULL\n    )",
        )],
    },
    Migration {
        version: 4,
        name: "rejected requests and quota usage",
        steps: &[
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS rejected_requests (\n                   id             INTEGER PRIMARY KEY AUTOINCREMENT,\n                   ts             TEXT NOT NULL,\n                   request_id     TEXT NOT NULL,\n                   path           TEXT NOT NULL,\n                   status_code    INTEGER NOT NULL,\n                   reason         TEXT NOT NULL,\n                   key_prefix     TEXT,\n                   source_ip      TEXT,\n                   client_id      TEXT,\n                   detail         TEXT\n                 )",
            ),
            Step::Sql("CREATE INDEX IF NOT EXISTS idx_rejected_ts ON rejected_requests(ts)"),
            Step::Sql("CREATE INDEX IF NOT EXISTS idx_rejected_status ON rejected_requests(status_code)"),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS quota_usage (\n                   day            TEXT NOT NULL,\n                   org_id         TEXT NOT NULL,\n                   project_id     TEXT NOT NULL,\n                   virtual_key_id TEXT NOT NULL,\n                   requests       INTEGER NOT NULL DEFAULT 0,\n                   tokens         INTEGER NOT NULL DEFAULT 0,\n                   updated_at     TEXT NOT NULL,\n                   PRIMARY KEY (day, org_id, project_id, virtual_key_id)\n                 )",
            ),
        ],
    },
    Migration {
        version: 5,
        name: "team, user, agent and customer dimensions",
        steps: &[
            Step::AddColumn {
                table: "usage_events",
                column: "user_id",
                ddl: "ALTER TABLE usage_events ADD COLUMN user_id TEXT",
            },
            Step::AddColumn {
                table: "usage_events",
                column: "team_id",
                ddl: "ALTER TABLE usage_events ADD COLUMN team_id TEXT",
            },
            Step::AddColumn {
                table: "usage_events",
                column: "agent_id",
                ddl: "ALTER TABLE usage_events ADD COLUMN agent_id TEXT",
            },
            Step::AddColumn {
                table: "usage_events",
                column: "customer_id",
                ddl: "ALTER TABLE usage_events ADD COLUMN customer_id TEXT",
            },
            // 旧事件回填可推导维度：person 主体 → user_id，agent 主体 → agent_id；team/customer 保留空值。
            Step::Sql(
                "UPDATE usage_events SET user_id = subject_id WHERE user_id IS NULL AND subject_kind = 'person'",
            ),
            Step::Sql(
                "UPDATE usage_events SET agent_id = subject_id WHERE agent_id IS NULL AND subject_kind = 'agent'",
            ),
            // 日汇总主键变了（多四维），只能重建；按 usage_meta 记录的统计时区从明细回填。
            Step::Sql("DROP TABLE IF EXISTS usage_daily"),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS usage_daily (\n                   day            TEXT NOT NULL,\n                   org_id         TEXT NOT NULL,\n                   org_kind       TEXT NOT NULL,\n                   project_id     TEXT NOT NULL,\n                   application_id TEXT NOT NULL,\n                   virtual_key_id TEXT NOT NULL,\n                   model          TEXT NOT NULL,\n                   provider       TEXT NOT NULL,\n                   endpoint_id    TEXT NOT NULL,\n                   status_code    INTEGER NOT NULL,\n                   calls          INTEGER NOT NULL,\n                   failed         INTEGER NOT NULL,\n                   rejected       INTEGER NOT NULL,\n                   tokens_in      INTEGER NOT NULL,\n                   tokens_out     INTEGER NOT NULL,\n                   cached_tokens  INTEGER NOT NULL,\n                   not_captured   INTEGER NOT NULL,\n                   last_ts        TEXT NOT NULL,\n                   user_id        TEXT NOT NULL DEFAULT '',\n                   team_id        TEXT NOT NULL DEFAULT '',\n                   agent_id       TEXT NOT NULL DEFAULT '',\n                   customer_id    TEXT NOT NULL DEFAULT '',\n                   PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, customer_id, model, provider, endpoint_id, status_code)\n                 )",
            ),
            Step::Sql(
                r#"INSERT INTO usage_daily (
                   day, org_id, org_kind, project_id, application_id, virtual_key_id,
                   user_id, team_id, agent_id, customer_id, model, provider, endpoint_id, status_code,
                   calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts
               )
               SELECT
                   date(substr(ts, 1, 19), printf('%+d minutes', COALESCE((SELECT CAST(value AS INTEGER) FROM usage_meta WHERE key = 'day_offset_minutes'), 0))),
                   COALESCE(org_id, ''),
                   COALESCE(org_kind, ''),
                   COALESCE(project_id, ''),
                   COALESCE(application_id, ''),
                   COALESCE(virtual_key_id, ''),
                   COALESCE(user_id, ''),
                   COALESCE(team_id, ''),
                   COALESCE(agent_id, ''),
                   COALESCE(customer_id, ''),
                   COALESCE(model, ''),
                   COALESCE(provider, ''),
                   COALESCE(endpoint_id, ''),
                   COALESCE(status_code, 0),
                   COUNT(*),
                   COALESCE(SUM(CASE WHEN status_code >= 500 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN status_code IN (401, 429) THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(tokens_in), 0),
                   COALESCE(SUM(tokens_out), 0),
                   COALESCE(SUM(cached_tokens), 0),
                   COALESCE(SUM(CASE WHEN usage_state = 'not_captured' THEN 1 ELSE 0 END), 0),
                   COALESCE(MAX(ts), '')
               FROM usage_events
               GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14"#,
            ),
        ],
    },
    Migration {
        version: 6,
        name: "remove customer dimension",
        steps: &[
            Step::Sql("ALTER TABLE usage_events DROP COLUMN customer_id"),
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS usage_daily_v6 (\n                   day            TEXT NOT NULL,\n                   org_id         TEXT NOT NULL,\n                   org_kind       TEXT NOT NULL,\n                   project_id     TEXT NOT NULL,\n                   application_id TEXT NOT NULL,\n                   virtual_key_id TEXT NOT NULL,\n                   model          TEXT NOT NULL,\n                   provider       TEXT NOT NULL,\n                   endpoint_id    TEXT NOT NULL,\n                   status_code    INTEGER NOT NULL,\n                   calls          INTEGER NOT NULL,\n                   failed         INTEGER NOT NULL,\n                   rejected       INTEGER NOT NULL,\n                   tokens_in      INTEGER NOT NULL,\n                   tokens_out     INTEGER NOT NULL,\n                   cached_tokens  INTEGER NOT NULL,\n                   not_captured   INTEGER NOT NULL,\n                   last_ts        TEXT NOT NULL,\n                   user_id        TEXT NOT NULL DEFAULT '',\n                   team_id        TEXT NOT NULL DEFAULT '',\n                   agent_id       TEXT NOT NULL DEFAULT '',\n                   PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, model, provider, endpoint_id, status_code)\n                 )",
            ),
            Step::Sql(
                r#"INSERT INTO usage_daily_v6 (
        day, org_id, org_kind, project_id, application_id, virtual_key_id,
        user_id, team_id, agent_id, model, provider, endpoint_id, status_code,
        calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts
    )
    SELECT
        date(substr(ts, 1, 19), printf('%+d minutes', COALESCE((SELECT CAST(value AS INTEGER) FROM usage_meta WHERE key = 'day_offset_minutes'), 0))),
        COALESCE(org_id, ''),
        COALESCE(org_kind, ''),
        COALESCE(project_id, ''),
        COALESCE(application_id, ''),
        COALESCE(virtual_key_id, ''),
        COALESCE(user_id, ''),
        COALESCE(team_id, ''),
        COALESCE(agent_id, ''),
        COALESCE(model, ''),
        COALESCE(provider, ''),
        COALESCE(endpoint_id, ''),
        COALESCE(status_code, 0),
        COUNT(*),
        COALESCE(SUM(CASE WHEN status_code >= 500 THEN 1 ELSE 0 END), 0),
        COALESCE(SUM(CASE WHEN status_code IN (401, 429) THEN 1 ELSE 0 END), 0),
        COALESCE(SUM(tokens_in), 0),
        COALESCE(SUM(tokens_out), 0),
        COALESCE(SUM(cached_tokens), 0),
        COALESCE(SUM(CASE WHEN usage_state = 'not_captured' THEN 1 ELSE 0 END), 0),
        COALESCE(MAX(ts), '')
    FROM usage_events
    GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13"#,
            ),
            Step::Sql("DROP TABLE usage_daily"),
            Step::Sql("ALTER TABLE usage_daily_v6 RENAME TO usage_daily"),
        ],
    },
    Migration {
        version: 7,
        name: "rejected requests organization attribution",
        steps: &[Step::AddColumn {
            table: "rejected_requests",
            column: "organization_id",
            ddl: "ALTER TABLE rejected_requests ADD COLUMN organization_id TEXT",
        }],
    },
    Migration {
        version: 8,
        name: "mcp tool call accounting",
        steps: &[
            Step::AddColumn {
                table: "usage_events",
                column: "mcp_tool_calls",
                ddl: "ALTER TABLE usage_events ADD COLUMN mcp_tool_calls INTEGER",
            },
            Step::AddColumn {
                table: "usage_events",
                column: "mcp_rounds",
                ddl: "ALTER TABLE usage_events ADD COLUMN mcp_rounds INTEGER",
            },
            Step::Sql(
                "CREATE TABLE IF NOT EXISTS mcp_tool_calls (request_id TEXT NOT NULL, call_index INTEGER NOT NULL, round INTEGER NOT NULL, server_name TEXT NOT NULL, tool_name TEXT NOT NULL, outcome TEXT NOT NULL, duration_ms INTEGER NOT NULL, PRIMARY KEY (request_id, call_index))",
            ),
        ],
    },
    Migration {
        version: 9,
        name: "usage event attempts and circuit probe",
        steps: &[
            Step::AddColumn {
                table: "usage_events",
                column: "upstream_attempts",
                ddl: "ALTER TABLE usage_events ADD COLUMN upstream_attempts INTEGER",
            },
            Step::AddColumn {
                table: "usage_events",
                column: "circuit_probe",
                ddl: "ALTER TABLE usage_events ADD COLUMN circuit_probe TEXT",
            },
        ],
    },
    Migration {
        version: 10,
        name: "usage event key type and key project",
        steps: &[
            Step::AddColumn {
                table: "usage_events",
                column: "key_type",
                ddl: "ALTER TABLE usage_events ADD COLUMN key_type TEXT",
            },
            Step::AddColumn {
                table: "usage_events",
                column: "key_project_id",
                ddl: "ALTER TABLE usage_events ADD COLUMN key_project_id TEXT",
            },
        ],
    },
];
