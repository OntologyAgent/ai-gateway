-- 身份库建表脚本（keys v14）。本机联调与测试环境的空库都用这一份，改结构时与 gateway/src/migrate/spec.rs 同步。
-- 空库建好即到当前最高版本：schema_migrations 写入 v14，避免空库再被当成版本 0 走完整条迁移链。
-- 这一行是初始化标记，不是真实迁移记录：name 固定为 __schema_init__、applied_at 留空，gateway 据此报「无迁移记录」
-- （与 gateway/src/schema.rs 的 INITIAL_SCHEMA_MARKER 同步）。
CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
INSERT INTO schema_migrations (version, name, applied_at) VALUES (14, '__schema_init__', '');
CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, models TEXT);
CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT, blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT);
CREATE TABLE dictionary_entries (kind TEXT NOT NULL CHECK(kind IN ('application','tool')), id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id));
CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal', login_name TEXT, display_name TEXT, password_hash TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active', must_change_password INTEGER NOT NULL DEFAULT 0, user_role TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, last_login_at TEXT, name TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, spend_micros INTEGER NOT NULL DEFAULT 0, budget_id TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT, PRIMARY KEY (user_id, organization_id));
CREATE INDEX idx_org_memberships_org ON organization_memberships(organization_id);
CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, models TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
CREATE INDEX idx_teams_org ON teams(organization_id);
CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', enabled INTEGER NOT NULL DEFAULT 1, spend_micros INTEGER NOT NULL DEFAULT 0, budget_id TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT, PRIMARY KEY (team_id, user_id));
CREATE INDEX idx_team_memberships_user ON team_memberships(user_id);
CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, models TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
CREATE INDEX idx_projects_team ON projects(team_id);
CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0, metadata TEXT, prompt TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
