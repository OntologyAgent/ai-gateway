// 管理面浏览器视觉回归与运行时状态检查共用的自包含测试环境：
// 临时管理库 / 身份库 / 登记库 / 用量库 + 本机假网关 HTTP + 真实 uvicorn 管理面 + Vite 预览 + Playwright。
// 不访问外网、不读写仓库 .local/、退出时清理全部子进程与临时目录。
import { execFileSync, spawn, spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { nowAnchor, utcSeconds, MINUTE_MS, DAY_MS } from "./test-resources.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const REPO = path.resolve(ROOT, "..");
const DIST = path.join(ROOT, "dist");
const ADMIN_USER = "ui-regress-admin";
const ADMIN_PASSWORD = "ui regress password 0";

function resolvePython() {
  const candidates = [process.env.PYTHON, path.join(ROOT, ".venv/bin/python"), "python3"].filter(Boolean);
  for (const candidate of candidates) {
    try {
      const probe = spawnSync(candidate, ["-c", "import fastapi, cryptography"], { encoding: "utf8" });
      if (probe.status === 0) return candidate;
    } catch {}
  }
  return process.env.PYTHON || path.join(ROOT, ".venv/bin/python");
}

const PYTHON = resolvePython();
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function sqlQuote(value) {
  return "'" + String(value).replace(/'/g, "''") + "'";
}

function sqlite(db, sql, input = sql) {
  if (input === sql) execFileSync("sqlite3", ["-cmd", ".timeout 5000", db], { input: sql, encoding: "utf8" });
  else execFileSync("sqlite3", ["-cmd", ".timeout 5000", db, sql], { encoding: "utf8" });
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const port = srv.address().port;
      srv.close(() => resolve(port));
    });
  });
}

async function waitUntil(fn, label, { timeoutMs = 30000, intervalMs = 120 } = {}) {
  const deadline = Date.now() + timeoutMs;
  let lastError = null;
  while (Date.now() < deadline) {
    try {
      const value = await fn();
      if (value) return value;
    } catch (error) {
      lastError = error;
    }
    await delay(intervalMs);
  }
  if (lastError) throw new Error("等待超时：" + label + "（" + lastError.message + "）");
  throw new Error("等待超时：" + label);
}

function stopChild(child) {
  return new Promise((resolve) => {
    if (!child || child.exitCode !== null || child.signalCode !== null) return resolve();
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(finish, 3000);
    timer.unref?.();
    child.once("exit", finish);
    try {
      child.kill("SIGTERM");
    } catch {
      finish();
    }
  });
}

const USAGE_SCHEMA = `
CREATE TABLE IF NOT EXISTS usage_events (
  request_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tenant_id TEXT NOT NULL,
  virtual_key_id TEXT, subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT,
  project_id TEXT, project_source TEXT, application_id TEXT, application_source TEXT,
  tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT, endpoint_id TEXT,
  status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
  usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER, user_id TEXT, team_id TEXT, agent_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts);
CREATE TABLE IF NOT EXISTS usage_daily (
  day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL, project_id TEXT NOT NULL,
  application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL, model TEXT NOT NULL,
  provider TEXT NOT NULL, endpoint_id TEXT NOT NULL, status_code INTEGER NOT NULL,
  calls INTEGER NOT NULL, failed INTEGER NOT NULL, rejected INTEGER NOT NULL,
  tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cached_tokens INTEGER NOT NULL,
  not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
  user_id TEXT NOT NULL DEFAULT '', team_id TEXT NOT NULL DEFAULT '', agent_id TEXT NOT NULL DEFAULT '',
  customer_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, customer_id, model, provider, endpoint_id, status_code)
);
CREATE TABLE IF NOT EXISTS usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rejected_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, request_id TEXT NOT NULL, path TEXT NOT NULL,
  status_code INTEGER NOT NULL, reason TEXT NOT NULL, key_prefix TEXT, source_ip TEXT, client_id TEXT,
  detail TEXT, organization_id TEXT
);
CREATE TABLE IF NOT EXISTS quota_usage (
  day TEXT NOT NULL, org_id TEXT NOT NULL, project_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL,
  requests INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
  PRIMARY KEY (day, org_id, project_id, virtual_key_id)
);
`;

function setupRegistryDb(db) {
  const schema = fs.readFileSync(path.join(REPO, "gateway", "registry-schema.sql"), "utf8");
  // 相对当前时刻生成审计记录时间夹具，不硬编码绝对日期。
  const anchor = nowAnchor();
  const ago = (minutes) => utcSeconds(anchor - minutes * MINUTE_MS);
  const seed = `
CREATE TABLE IF NOT EXISTS admin_changes (
  change_id TEXT PRIMARY KEY, payload_sha256 TEXT NOT NULL DEFAULT '', ts TEXT NOT NULL, actor TEXT,
  source_ip TEXT NOT NULL DEFAULT '', reason TEXT, result TEXT NOT NULL,
  ops_json TEXT NOT NULL DEFAULT '[]', category TEXT NOT NULL DEFAULT 'config',
  scope TEXT, detail TEXT NOT NULL DEFAULT '', changes_json TEXT NOT NULL DEFAULT '[]'
);
INSERT OR IGNORE INTO providers (id, name, credential_ref, enabled, logo, type, website, api_key_url, sort_order)
  VALUES ('moonshot', 'Moonshot AI', 'MOONSHOT_API_KEY', 1, 'moonshot', 'moonshot', 'https://platform.moonshot.cn', 'https://platform.moonshot.cn/console/api-keys', 2);
INSERT OR IGNORE INTO providers (id, name, credential_ref, enabled, logo, type, website, sort_order)
  VALUES ('siliconflow', 'SiliconFlow', 'SILICONFLOW_API_KEY', 0, 'siliconflow', 'siliconflow', 'https://cloud.siliconflow.cn', 3);
INSERT OR IGNORE INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens)
  VALUES ('kimi-k2-chat', 'moonshot', 'kimi-k2', 'openai_chat', 'kimi-k2', 'https://api.moonshot.cn/v1', 'chat', 30, 1, 'kimi-k2-1215', 262144, 32768);
INSERT OR IGNORE INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens)
  VALUES ('kimi-k2-chat-legacy', 'moonshot', 'kimi-k2', 'openai_chat', 'kimi-k2-legacy', 'https://api.moonshot.cn/v1', 'chat', 10, 0, 'kimi-k2-1106', 131072, 16384);
INSERT OR IGNORE INTO settings (key, value) VALUES ('usage.day_offset', 'UTC');
INSERT INTO admin_changes (change_id, ts, actor, source_ip, reason, result, ops_json, category, scope, detail, changes_json) VALUES
  ('ui-cfg-1', '${ago(120)}', 'root', '127.0.0.1', '调整接入点优先级', 'applied', '[{"op":"endpoint.upsert","id":"deepseek-flash-anthropic"}]', 'config', 'deepseek', '已生效', '[{"op":"endpoint.upsert","id":"deepseek-flash-anthropic","fields":[{"field":"priority","before":"20","after":"25"}]}]'),
  ('ui-key-1', '${ago(100)}', 'root', '127.0.0.1', '吊销测试密钥', 'applied', '[{"op":"key.revoke","id":"key-revoked-1"}]', 'key', 'org-int', '已生效', '[]'),
  ('ui-reload-1', '${ago(80)}', 'root', '127.0.0.1', '手动重载', 'failed', '[]', 'reload', NULL, '网关不可达', '[]'),
  ('ui-price-1', '${ago(60)}', 'root', '127.0.0.1', '发布价格版本', 'rejected', '[{"op":"price.upsert","id":"price-1"}]', 'price', NULL, '被拒绝', '[]'),
  ('ui-quota-1', '${ago(40)}', 'root', '127.0.0.1', '设置配额', 'pending', '[{"op":"quota.upsert","id":"quota-1"}]', 'quota', 'org-int', '未完成', '[]');
`;
  sqlite(db, schema + "\n" + seed);
}

function setupKeysDb(db) {
  const schema = fs.readFileSync(path.join(ROOT, "scripts", "identity-schema.sql"), "utf8");
  // 相对当前时刻生成账号时间与密钥到期时间夹具，不硬编码绝对日期。
  const anchor = nowAnchor();
  const now = utcSeconds(anchor - DAY_MS);
  const keyCreated1 = utcSeconds(anchor - 60 * DAY_MS);
  const keyCreated2 = utcSeconds(anchor - 45 * DAY_MS);
  const keyCreated3 = utcSeconds(anchor - 90 * DAY_MS);
  const keyFutureExpiry = utcSeconds(anchor + 365 * DAY_MS);
  const seed = `
INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES
  ('org-int', 't1', 'internal', 1, '内部团队'),
  ('org-ext', 't1', 'external', 1, '外部合作方');
INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status, created_at, updated_at) VALUES
  ('user-1', 't1', 'internal', 'zhangsan', '张三', '张三', 1, 'active', ${sqlQuote(now)}, ${sqlQuote(now)}),
  ('user-2', 't1', 'internal', 'lisi', '李四', '李四', 1, 'active', ${sqlQuote(now)}, ${sqlQuote(now)});
INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES
  ('user-1', 'org-int', 'org_member', 1), ('user-2', 'org-ext', 'org_member', 1);
INSERT INTO teams (id, tenant_id, organization_id, name, enabled, models) VALUES
  ('team-1', 't1', 'org-int', '平台团队', 1, NULL);
INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('team-1', 'user-1', 'user', 1);
INSERT INTO projects (id, tenant_id, team_id, project_alias, name, enabled, models) VALUES
  ('proj-1', 't1', 'team-1', 'prod', '生产项目', 1, NULL);
INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, default_project_id, default_application_id, default_tool_id, expires_at, key_prefix, created_at, note, allowed_models, user_id, organization_id, team_id, project_id, agent_id, is_service_account, blocked, key_alias) VALUES
  ('key-active-1', 't1', '${"a".repeat(64)}', 1, 'proj-1', 'app-1', NULL, NULL, 'agw_live_ab12', '${keyCreated1}', '生产调用密钥', '["deepseek-v4-pro","deepseek-flash"]', 'user-1', 'org-int', 'team-1', 'proj-1', NULL, 0, 0, '主密钥'),
  ('key-active-2', 't1', '${"b".repeat(64)}', 1, NULL, NULL, NULL, '${keyFutureExpiry}', 'agw_svc_cd34', '${keyCreated2}', '服务账号密钥', NULL, NULL, 'org-int', NULL, NULL, NULL, 1, 0, 'CI 服务账号'),
  ('key-revoked-1', 't1', '${"c".repeat(64)}', 0, NULL, NULL, NULL, NULL, 'agw_old_ef56', '${keyCreated3}', '已吊销密钥', NULL, 'user-2', 'org-ext', 'team-2', NULL, NULL, 0, 0, NULL);
`;
  sqlite(db, schema + "\n" + seed);
}

function setupUsageDb(db) {
  const now = new Date().toISOString().replace(/\.\d+Z$/, "Z");
  const day = now.slice(0, 10);
  const seed = `
${USAGE_SCHEMA}
INSERT INTO usage_meta (key, value) VALUES ('day_offset_minutes', '0');
INSERT INTO usage_daily (day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, customer_id, model, provider, endpoint_id, status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts) VALUES
  (${sqlQuote(day)}, 'org-int', 'internal', 'proj-1', 'app-1', 'key-active-1', 'user-1', 'team-1', '', '', 'deepseek-v4-pro', 'deepseek', 'deepseek-v4-pro-anthropic', 200, 12, 0, 0, 1200, 800, 0, 0, ${sqlQuote(now)}),
  (${sqlQuote(day)}, 'org-int', 'internal', 'proj-1', 'app-1', 'key-active-1', 'user-1', 'team-1', '', '', 'deepseek-v4-pro', 'deepseek', 'deepseek-v4-pro-anthropic', 500, 1, 1, 0, 100, 0, 0, 0, ${sqlQuote(now)});
INSERT INTO usage_events (request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind, project_id, application_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state, latency_ms, ttft_ms, user_id, team_id, agent_id) VALUES
  ('req-ui-1', ${sqlQuote(now)}, 't1', 'key-active-1', 'person', 'user-1', 'org-int', 'internal', 'proj-1', 'app-1', 'deepseek', 'deepseek-v4-pro', 'deepseek-v4-pro-anthropic', 500, 100, 0, 0, 'ok', 420, 120, 'user-1', 'team-1', ''),
  ('req-ui-2', ${sqlQuote(now)}, 't1', 'key-active-1', 'person', 'user-1', 'org-int', 'internal', 'proj-1', 'app-1', 'deepseek', 'deepseek-v4-pro', 'deepseek-v4-pro-anthropic', 200, 1200, 800, 0, 'ok', 1260, 240, 'user-1', 'team-1', '');
`;
  sqlite(db, seed);
}

function createFakeGateway(adminToken) {
  const presets = JSON.parse(fs.readFileSync(path.join(REPO, "gateway", "provider-presets.json"), "utf8"));
  const now = new Date().toISOString().replace(/\.\d+Z$/, "Z");
  const snapshot = {
    registry_loaded: true,
    endpoint_count: 8,
    content_hash: "sha256:loaded0001",
    loaded_at: now,
    db_sampled_at: now,
    db_endpoint_count: 9,
    db_content_hash: "sha256:stored0002",
    in_sync: false,
    changed_categories: ["endpoints"],
    db_error: null,
    db_error_text: null,
    diagnostics: [],
  };
  const version = {
    version: "v0.2.4-ui-regress",
    build_commit: "0123456789abcdef0123456789abcdef01234567",
    started_at: new Date(Date.now() - 3600e3).toISOString().replace(/\.\d+Z$/, "Z"),
    uptime_seconds: 3600,
  };
  const circuits = {
    sampled_at: now,
    config: { failure_threshold: 5, open_cooldown_ms: 30000, half_open_successes: 2, half_open_permits: 1 },
    circuits: [
      {
        key: "deepseek-v4-pro-anthropic", state: "closed", consecutive_failures: 0, consecutive_successes: 3,
        half_open_in_flight: 0, opened_at: null, open_until: null, cooldown_remaining_ms: null, last_failure_at: null,
        loaded: true, provider: "deepseek", model_name: "deepseek-v4-pro", upstream_model: "deepseek-v4-pro", native_format: "anthropic_messages",
      },
      {
        key: "kimi-k2-chat", state: "half_open", consecutive_failures: 5, consecutive_successes: 1,
        half_open_in_flight: 1, opened_at: now, open_until: null, cooldown_remaining_ms: 0, last_failure_at: now,
        loaded: true, provider: "moonshot", model_name: "kimi-k2", upstream_model: "kimi-k2", native_format: "openai_chat",
      },
      {
        key: "deepseek-flash-chat", state: "open", consecutive_failures: 6, consecutive_successes: 0,
        half_open_in_flight: 0, opened_at: now, open_until: now, cooldown_remaining_ms: 12000, last_failure_at: now,
        loaded: true, provider: "deepseek", model_name: "deepseek-flash", upstream_model: "deepseek-flash", native_format: "openai_chat",
      },
    ],
  };
  const schema = {
    registry: {
      configured: true, error: null, compatible: true, user_version: 0, fingerprint: "sha256:reg-ui",
      required: [], tables: [], missing: [], migration_version: 3, last_migration_at: now,
    },
    keys: {
      configured: true, error: null, compatible: true, user_version: 0, fingerprint: "sha256:keys-ui",
      required: [], tables: [], missing: [], migration_version: 14, last_migration_at: null,
      gateway_sees: {
        default_project_id: true, default_application_id: true, default_tool_id: true,
        expires_at: true, allowed_models: true, blocked: true,
      },
    },
    write_allowed: true,
  };
  const config = {
    items: [
      { name: "GATEWAY_TOKEN", description: "客户端访问令牌", required: true, secret: true, configured: true },
      { name: "GATEWAY_ADMIN_TOKEN", description: "管理接口令牌", required: true, secret: true, configured: true },
      { name: "GATEWAY_REGISTRY_SQLITE_PATH", description: "登记库路径", required: false, secret: false, configured: true },
      { name: "GATEWAY_KEYS_SQLITE_PATH", description: "密钥库路径", required: false, secret: false, configured: true },
      { name: "GATEWAY_USAGE_SQLITE_PATH", description: "用量库路径", required: false, secret: false, configured: true },
      { name: "CHAT_LLM_API_KEY", description: "对话模型密钥", required: false, secret: true, configured: false },
    ],
    credential_refs: [
      { name: "DEEPSEEK_API_KEY", configured: true },
      { name: "MOONSHOT_API_KEY", configured: false },
      { name: "SILICONFLOW_API_KEY", configured: false },
    ],
  };
  const routes = {
    registry_loaded: true,
    loaded_at: now,
    content_hash: "sha256:loaded0001",
    groups: [
      {
        model: "deepseek-flash",
        endpoints: [
          { id: "deepseek-flash-anthropic", priority: 20, native_format: "anthropic_messages", upstream_model: "deepseek-flash", provider: "deepseek" },
          { id: "deepseek-flash-chat", priority: 20, native_format: "openai_chat", upstream_model: "deepseek-flash", provider: "deepseek" },
        ],
      },
      {
        model: "deepseek-v4-pro",
        endpoints: [
          { id: "deepseek-v4-pro-anthropic", priority: 10, native_format: "anthropic_messages", upstream_model: "deepseek-v4-pro", provider: "deepseek" },
          { id: "deepseek-v4-pro-chat", priority: 10, native_format: "openai_chat", upstream_model: "deepseek-v4-pro", provider: "deepseek" },
        ],
      },
      {
        model: "kimi-k2",
        endpoints: [
          { id: "kimi-k2-chat", priority: 30, native_format: "openai_chat", upstream_model: "kimi-k2", provider: "moonshot" },
        ],
      },
    ],
  };
  const send = (res, code, body) => {
    res.writeHead(code, { "Content-Type": "application/json" });
    res.end(JSON.stringify(body));
  };
  const server = http.createServer((req, res) => {
    if (req.headers.authorization !== "Bearer " + adminToken) {
      return send(res, 401, { error: "unauthorized" });
    }
    const url = new URL(req.url, "http://127.0.0.1");
    if (url.pathname === "/admin/snapshot") return send(res, 200, snapshot);
    if (url.pathname === "/admin/version") return send(res, 200, version);
    if (url.pathname === "/admin/circuits") return send(res, 200, circuits);
    if (url.pathname === "/admin/schema") return send(res, 200, schema);
    if (url.pathname === "/admin/config") return send(res, 200, config);
    if (url.pathname === "/admin/presets" || url.pathname === "/admin/routes") {
      return send(res, 200, url.pathname === "/admin/presets" ? { presets: presets.presets ?? presets } : routes);
    }
    if (url.pathname === "/admin/usage-health") {
      return send(res, 200, {
        sink: "sqlite",
        queue: { capacity: 1024, queued: 0, dropped: 0, dropped_closed: 0, missing_model: 0, attribution_discards: 0 },
        write: { count: 42, failed: 0, last_ms: 1, max_ms: 3 },
      });
    }
    // 余额查询走不到真实上游：明确回 404，管理面降级为不支持，页面不会外发请求。
    if (url.pathname.startsWith("/admin/providers/")) {
      return send(res, 404, { error: "gateway_endpoint_missing" });
    }
    return send(res, 404, { error: "not_found" });
  });
  return server;
}

function writeViteConfig(file, backendPort) {
  const target = "http://127.0.0.1:" + backendPort;
  const configUrl = pathToFileURL(path.join(ROOT, "vite.config.ts")).href;
  fs.writeFileSync(
    file,
    [
      `import base from ${JSON.stringify(configUrl)};`,
      "export default {",
      "  ...base,",
      "  preview: {",
      "    ...(base.preview || {}),",
      "    proxy: {",
      "      ...((base.preview && base.preview.proxy) || {}),",
      `      "/api": ${JSON.stringify(target)},`,
      "    },",
      "  },",
      "};",
      "",
    ].join("\n"),
    "utf8",
  );
}

export async function startUiRegressionEnv({ keepTmp = false } = {}) {
  if (!fs.existsSync(path.join(DIST, "index.html"))) {
    throw new Error("缺少前端构建产物 aigateway-admin/dist/index.html：先执行 cd aigateway-admin && npm run build");
  }
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "agw-ui-regress-"));
  const adminDb = path.join(tmp, "admin.db");
  const keysDb = path.join(tmp, "keys.db");
  const registryDb = path.join(tmp, "registry.db");
  const usageDb = path.join(tmp, "usage.db");
  const adminLog = path.join(tmp, "admin.log");
  const webLog = path.join(tmp, "vite-preview.log");
  const viteConfig = path.join(tmp, "vite.preview.config.mjs");
  const gatewayAdminToken = "gw-ui-regress-" + crypto.randomBytes(16).toString("hex");
  const mailSecret = "ui-regress-mail-" + crypto.randomBytes(16).toString("hex");

  sqlite(adminDb, "PRAGMA journal_mode=WAL;");
  setupRegistryDb(registryDb);
  setupKeysDb(keysDb);
  setupUsageDb(usageDb);

  const gatewayServer = createFakeGateway(gatewayAdminToken);
  const gatewayPort = await getFreePort();
  await new Promise((resolve) => gatewayServer.listen(gatewayPort, "127.0.0.1", resolve));
  const backendPort = await getFreePort();
  const webPort = await getFreePort();
  const base = "http://127.0.0.1:" + webPort;
  writeViteConfig(viteConfig, backendPort);

  const children = [];
  const logFds = [];
  const env = {
    ...process.env,
    NO_PROXY: "127.0.0.1,localhost",
    no_proxy: "127.0.0.1,localhost",
    SESSION_IDLE_TTL_SECONDS: "",
    SESSION_MAX_TTL_SECONDS: "",
    MAX_SESSIONS_PER_ACCOUNT: "20",
    ADMIN_DB: adminDb,
    ADMIN_MAIL_SECRET_KEY: mailSecret,
    ADMIN_MAIL_WORKER_DISABLED: "1",
    ADMIN_COOKIE_SECURE: "0",
    ADMIN_DIST: DIST,
    GATEWAY_ADMIN_TOKEN: gatewayAdminToken,
    GATEWAY_BASE_URL: "http://127.0.0.1:" + gatewayPort,
    GATEWAY_PUBLIC_URL: "http://127.0.0.1:" + gatewayPort,
    GATEWAY_REGISTRY_SQLITE_PATH: registryDb,
    GATEWAY_KEYS_SQLITE_PATH: keysDb,
    GATEWAY_USAGE_SQLITE_PATH: usageDb,
    GATEWAY_BIN: "",
    TRACKING_ENABLED: "0",
    CHAT_LLM_API_KEY: "",
  };

  const adminFd = fs.openSync(adminLog, "a");
  logFds.push(adminFd);
  children.push(
    spawn(PYTHON, ["-m", "uvicorn", "server.main:app", "--host", "127.0.0.1", "--port", String(backendPort)], {
      cwd: ROOT,
      stdio: ["ignore", adminFd, adminFd],
      env,
    }),
  );
  await waitUntil(async () => {
    try {
      const res = await fetch("http://127.0.0.1:" + backendPort + "/api/health");
      if (!res.ok) return null;
      const body = await res.json();
      return body.admin_db_ready === true ? body : null;
    } catch {
      return null;
    }
  }, "管理面启动");

  const webFd = fs.openSync(webLog, "a");
  logFds.push(webFd);
  children.push(
    spawn(
      path.join(ROOT, "node_modules/.bin/vite"),
      ["preview", "--config", viteConfig, "--host", "127.0.0.1", "--port", String(webPort), "--strictPort"],
      { cwd: ROOT, stdio: ["ignore", webFd, webFd], env: process.env },
    ),
  );
  await waitUntil(async () => {
    try {
      const res = await fetch(base + "/api/health");
      if (!res.ok) return null;
      const body = await res.json();
      return body.admin_db_ready === true ? body : null;
    } catch {
      return null;
    }
  }, "Vite 预览与后端代理启动");

  const boot = spawnSync(
    PYTHON,
    ["-m", "server.bootstrap_admin", "--db", adminDb, "--login-name", ADMIN_USER, "--display-name", "界面回归管理员", "--password-stdin"],
    { cwd: ROOT, encoding: "utf8", input: ADMIN_PASSWORD + "\n", env },
  );
  if (boot.status !== 0) throw new Error("bootstrap_admin 失败：" + (boot.stderr || "").trim());

  const close = async () => {
    await new Promise((resolve) => gatewayServer.close(() => resolve()));
    for (const child of children) await stopChild(child);
    for (const fd of logFds) {
      try {
        fs.closeSync(fd);
      } catch {}
    }
    if (!keepTmp) {
      try {
        fs.rmSync(tmp, { recursive: true, force: true });
      } catch {}
    }
  };

  return {
    base,
    tmpDir: tmp,
    adminLog,
    webLog,
    username: ADMIN_USER,
    password: ADMIN_PASSWORD,
    close,
  };
}

/** 用验收管理员登录页面（Playwright Page）。 */
export async function loginRegressionAdmin(page, env) {
  await page.goto(env.base + "/", { waitUntil: "domcontentloaded" });
  await page.locator("#username").waitFor({ timeout: 20000 });
  await page.locator("#username").fill(env.username);
  await page.locator("#password").fill(env.password);
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await page.locator("#username").waitFor({ state: "detached", timeout: 20000 });
  await page.locator("main h1").first().waitFor({ timeout: 20000 });
}
