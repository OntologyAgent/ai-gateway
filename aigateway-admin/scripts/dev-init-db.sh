#!/usr/bin/env bash
# 重建联调用的三个库：gw-reg.db（登记库）、gw-keys.db（身份库）、gw-usage.db（用量库）。不动 env.sh。
# 管理库 gw-admin.db 不重建：首个管理员用 server.bootstrap_admin 初始化；回归脚本会自动创建测试账号 regress-admin。
# 旧库整个换掉——回归脚本改乱了的优先级、停用状态、审计记录都会清零。跑之前先 stop.sh，跑完再 restart-*.sh。
#
# 登记库 = 仓库里的表结构（自带 DeepSeek 示例数据）+ 回归脚本点名要的测试接入点；
# 身份库 = 两个组织（org-int 内部 / org-ext 外部）各挂一个主体，env.sh 里有 AGW_LOCAL_VIRTUAL_KEY 时再挂一把本机客户端用的密钥；
#          organizations 与 subjects 各多一列展示名 name（数据面不读，管理面用）；
# 用量库 = 空文件，表由网关启动时自己建。
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="$REPO/.local"
DB="$DIR/db"
mkdir -p "$DB"
GW="${AGW_GATEWAY_ROOT:-$(cd "$REPO/.." && pwd)}"
SQL="$GW/gateway/registry-schema.sql"

for port in 18080 8788; do
  if lsof -nP -iTCP:"$port" -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "端口 ${port} 还有服务在跑：先执行 stop.sh 再重建。" >&2
    exit 1
  fi
done
[ -f "$SQL" ] || { echo "找不到登记表结构：$SQL" >&2; exit 1; }
[ -f "$DIR/env.sh" ] || { echo "找不到 $DIR/env.sh" >&2; exit 1; }
# 只为拿 AGW_LOCAL_VIRTUAL_KEY；里面的口令不会被打印
# shellcheck source=env.sh
source "$DIR/env.sh"

# ── 登记库 ──
rm -f "$DB/gw-reg.db" "$DB/gw-reg.db-journal" "$DB/gw-reg.db-wal" "$DB/gw-reg.db-shm"
sqlite3 "$DB/gw-reg.db" < "$SQL"
sqlite3 "$DB/gw-reg.db" <<'SQL'
-- 回归脚本点名要的测试接入点（都挂在 deepseek 名下）。展示列留空，和「表单新建出来的一行」一致，
-- 这样 check-audit-trail 比对「改前 → 改后」时只会出现优先级一项。
INSERT OR REPLACE INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, context_window, max_output_tokens) VALUES
  -- check-routes-order / check-audit-trail / check-change-impact：优先级 45、上下文 128000、输出上限 8192
  ('ds-form-1',    'deepseek', 'deepseek-v4-pro', 'anthropic_messages', 'deepseek-v4-pro', 'https://api.deepseek.com', 'chat', 45, 1, 128000, 8192),
  -- check-routes-order / check-change-impact / check-sidebar-badge：优先级 44，和 ds-form-1 同组，用来调换先后
  ('ds-form-e2e',  'deepseek', 'deepseek-v4-pro', 'anthropic_messages', 'deepseek-v4-pro', 'https://api.deepseek.com', 'chat', 44, 1, NULL, NULL),
  -- check-pending-hashes / check-sidebar-status：每次在 50 与 55 之间来回改优先级，制造「库改了、没重载」
  ('ds-cn-7',      'deepseek', 'deepseek-v4-pro', 'anthropic_messages', 'deepseek-v4-pro', 'https://api.deepseek.com', 'chat', 55, 1, NULL, NULL),
  ('ds-cn-4',      'deepseek', 'deepseek-v4-pro', 'anthropic_messages', 'deepseek-v4-pro', 'https://api.deepseek.com', 'chat', 70, 1, NULL, NULL),
  -- check-endpoint-probe：指向死端口，测试按钮要显示「不可达」
  ('e2e-dead',     'deepseek', 'e2e-dead',        'anthropic_messages', 'e2e-dead',        'http://127.0.0.1:9',           'chat', 1,  1, NULL, NULL),
  -- check-change-impact：接入方名下要有 deepseek-flash / deepseek-v4-pro / e2e-dead / e2e-model 这几个模型组
  ('e2e-model-1',  'deepseek', 'e2e-model',       'anthropic_messages', 'e2e-model',       'https://api.deepseek.com',      'chat', 1,  1, NULL, NULL),
  -- check-endpoint-probe：停用的接入点不在网关已加载的快照里，测试按钮要显示「测不了」
  ('ds-missing-1', 'deepseek', 'deepseek-v4-pro', 'anthropic_messages', 'deepseek-v4-pro', 'https://api.deepseek.com',      'chat', 1,  0, NULL, NULL);
SQL

# ── 身份库 ──
# 核心列照 gateway/src/identity/store_sqlite.rs；三个可选归属列是管理面 /api/keys 要读的；
# 密钥表另有四个签发用到的可选列（expires_at / key_prefix / created_at / note）：expires_at 数据面要读，建库先于网关启动，所以网关看得到；
# 已有的库要手工补这四列再重启网关（README 有语句）。organizations 与 subjects 各多一列展示名 name；
# M1.4 / M1.5（keys v5）另加 dictionary_entries 与 organizations.cost_center；V1.2（keys v6）再加 organizations.contact_name / contact_email 与 virtual_keys.allowed_models；身份模型重构（keys v7）再加 users / organization_memberships / teams / team_memberships / projects / agents / customers 与 virtual_keys 新归属列，老库用 admin migrate --keys 补齐。
rm -f "$DB/gw-keys.db" "$DB/gw-keys.db-journal" "$DB/gw-keys.db-wal" "$DB/gw-keys.db-shm"
sqlite3 "$DB/gw-keys.db" <<'SQL'
CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT);
CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT);
CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT);
CREATE TABLE dictionary_entries (kind TEXT NOT NULL CHECK(kind IN ('project','application','tool')), id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id));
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
CREATE TABLE customers (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, alias TEXT, metadata TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-int', 't1', 'internal', 1, '内部团队');
INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-ext', 't1', 'external', 1, '外部合作方');
INSERT INTO subjects (id, tenant_id, kind, org_id, enabled) VALUES ('subj-int', 't1', 'person', 'org-int', 1);
INSERT INTO subjects (id, tenant_id, kind, org_id, enabled) VALUES ('subj-ext', 't1', 'person', 'org-ext', 1);
-- keys v7/v8 新身份模型夹具：主体同步为内部用户 + 组织成员关系，默认密钥带归属（数据面新模型要求）
INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) VALUES ('subj-int', 't1', 'internal', 'subj-int', '内部用户', '内部用户', 1, 'active');
INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) VALUES ('subj-ext', 't1', 'internal', 'subj-ext', '外部用户', '外部用户', 1, 'active');
INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('subj-int', 'org-int', 'org_member', 1);
INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('subj-ext', 'org-ext', 'org_member', 1);
SQL
if [ -n "${AGW_LOCAL_VIRTUAL_KEY:-}" ]; then
  # 库里只存明文的 SHA-256（小写十六进制），明文只在 env.sh 里
  hash="$(printf '%s' "$AGW_LOCAL_VIRTUAL_KEY" | shasum -a 256 | cut -d' ' -f1)"
  sqlite3 "$DB/gw-keys.db" "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, organization_id, is_service_account) VALUES ('key-local-1', 't1', 'subj-int', '$hash', 1, 'subj-int', 'org-int', 0);"
fi

# ── 用量库 ──
rm -f "$DB/gw-usage.db" "$DB/gw-usage.db-journal"
: > "$DB/gw-usage.db"

echo "三个库已重建：${DB}（接入点 $(sqlite3 "$DB/gw-reg.db" 'SELECT count(*) FROM endpoints;') 条，组织 $(sqlite3 "$DB/gw-keys.db" 'SELECT count(*) FROM organizations;') 个，密钥 $(sqlite3 "$DB/gw-keys.db" 'SELECT count(*) FROM virtual_keys;') 把）"
