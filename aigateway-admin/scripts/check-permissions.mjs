// 管理面权限管理端到端回归（V1.0）：真实 uvicorn 进程 + 临时 ADMIN_DB / 登记库 + 真实 HTTP + Playwright。
// 覆盖角色创建与默认值、权限矩阵接口、各角色代表接口与写操作守卫、未登记路由默认拒绝、
// 对话工具按动作裁剪、改角色撤销会话与审计、最后平台超管保护、审计类别过滤、界面裁剪与权限对照页。
// 不打印任何口令、会话 Cookie 或邀请令牌明文。用法：npm run build && node scripts/check-permissions.mjs
import { execFileSync, spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), "agw-perms-"));
const ADMIN_DB = path.join(TMP, "admin.db");
const REGISTRY_DB = path.join(TMP, "reg.db");
const LOG_FILE = path.join(TMP, "admin.log");
const PORT = 9300 + Math.floor(Math.random() * 400);
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "gw-" + crypto.randomBytes(16).toString("hex");
const children = [];
const secrets = [];
const sessionSecrets = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const logFd = fs.openSync(LOG_FILE, "a");

const P_ROOT = "root permissions password 0";
const P_OPS = "ops permissions password 1";
const P_COST = "cost permissions password 2";
const P_VIEWER = "viewer permissions password 3";
const P_EXT = "external permissions password 4";
const P_PROMOTE = "promote permissions password 5";
const P_SECOND = "second permissions password 6";
secrets.push(P_ROOT, P_OPS, P_COST, P_VIEWER, P_EXT, P_PROMOTE, P_SECOND);

function setupRegistry() {
  const sql = [
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1);",
    "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT, upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);",
    "INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1);",
    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('ds-1', 'deepseek', 'deepseek-v4-pro', 'anthropic_messages', 'deepseek-v4-pro', 'https://api.deepseek.com', 'chat', 10, 1);",
    "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT, source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT, scope TEXT, detail TEXT, changes_json TEXT);",
    "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, result, category, scope, detail, changes_json) VALUES ('cfg-1', '', '2026-12-15T01:00:01Z', 'admin', '10.0.0.1', '配置变更样本-config', '[{\"op\":\"provider.disable\",\"id\":\"deepseek\"}]', 'applied', 'config', NULL, '', '[]');",
    "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, result, category, scope, detail, changes_json) VALUES ('reload-1', '', '2026-12-15T01:00:02Z', 'admin', '10.0.0.1', '重载样本-reload', '[]', 'applied', 'reload', NULL, '', '[]');",
    "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, result, category, scope, detail, changes_json) VALUES ('price-1', '', '2026-12-15T01:00:03Z', 'admin', '10.0.0.1', '计价样本-price', '[{\"op\":\"price.upsert\",\"id\":\"p1\"}]', 'applied', 'price', NULL, '', '[]');",
    "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, result, category, scope, detail, changes_json) VALUES ('quota-1', '', '2026-12-15T01:00:04Z', 'admin', '10.0.0.1', '配额样本-quota', '[{\"op\":\"quota.upsert\",\"id\":\"q1\"}]', 'applied', 'quota', NULL, '', '[]');",
  ].join("\n");
  execFileSync("sqlite3", [REGISTRY_DB, sql]);
}

function startServer(port, extraEnv) {
  const child = spawn(path.join(ROOT, ".venv/bin/python"), ["-m", "uvicorn", "server.main:app", "--port", String(port)], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: {
      ...process.env,
      SESSION_IDLE_TTL_SECONDS: "",
      SESSION_MAX_TTL_SECONDS: "",
      MAX_SESSIONS_PER_ACCOUNT: "",
      ADMIN_DB,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BASE_URL: "http://127.0.0.1:9",
      GATEWAY_BIN: "",
      GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
      GATEWAY_KEYS_SQLITE_PATH: "",
      GATEWAY_USAGE_SQLITE_PATH: "",
      ...extraEnv,
    },
  });
  children.push(child);
  return child;
}

async function waitHealth(port) {
  for (let i = 0; i < 80; i++) {
    try {
      const r = await fetch("http://127.0.0.1:" + port + "/api/health");
      if (r.ok) {
        const body = await r.json();
        if (body.admin_db_ready === true) return body;
      }
    } catch {}
    await sleep(200);
  }
  throw new Error("管理面没有起来：" + port);
}

function assert(cond, msg) {
  if (!cond) throw new Error("断言失败：" + msg);
}

function bootstrap(args, input) {
  const res = spawnSync(
    path.join(ROOT, ".venv/bin/python"),
    ["-m", "server.bootstrap_admin", ...args],
    { cwd: ROOT, encoding: "utf8", input }
  );
  if (res.status !== 0) throw new Error("bootstrap_admin 失败：" + (res.stderr || "").trim());
  return JSON.parse(res.stdout.trim());
}

class Client {
  constructor(base = BASE) {
    this.base = base;
    this.cookie = "";
  }
  async req(method, p, body, extraHeaders = {}) {
    const headers = { Accept: "application/json", ...extraHeaders };
    if (this.cookie) headers.Cookie = this.cookie;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const res = await fetch(this.base + p, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    const setCookies = typeof res.headers.getSetCookie === "function" ? res.headers.getSetCookie() : [res.headers.get("set-cookie")].filter(Boolean);
    for (const h of setCookies) {
      const m = /agw_session=([^;]*)/.exec(h);
      if (m) {
        if (m[1]) {
          this.cookie = "agw_session=" + m[1];
          if (!sessionSecrets.includes(m[1])) sessionSecrets.push(m[1]);
        } else {
          this.cookie = "";
        }
      }
    }
    const text = await res.text();
    let json = null;
    try { json = text ? JSON.parse(text) : null; } catch {}
    return { status: res.status, json, text, headers: res.headers };
  }
}

async function login(client, username, password) {
  const r = await client.req("POST", "/api/auth/login", { username, password });
  assert(r.status === 200, "登录失败：" + username + " status=" + r.status);
  return r;
}

async function createAccount(admin, loginName, kind, role) {
  const body = { login_name: loginName, kind, display_name: loginName };
  if (role !== undefined) body.role = role;
  const r = await admin.req("POST", "/api/auth/accounts", body);
  assert(r.status === 200, "创建账号失败：" + loginName + " " + r.text);
  assert(r.json.account && r.json.account.id && r.json.invite && r.json.invite.token, "创建账号应返回邀请");
  secrets.push(r.json.invite.token);
  return { account: r.json.account, token: r.json.invite.token };
}

async function activate(token, password) {
  const c = new Client();
  const r = await c.req("POST", "/api/auth/invite/accept", { token, password });
  assert(r.status === 200 && r.json.activated === true, "邀请激活失败");
}

async function uiLogin(browser, username, password) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await ctx.newPage();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await page.locator("#username").fill(username);
  await page.locator("#password").fill(password);
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await page.waitForTimeout(1300);
  return { ctx, page };
}

let browser;
try {
  setupRegistry();
  startServer(PORT);
  const health = await waitHealth(PORT);
  assert(health.admin_db_ready === true, "管理库就绪");

  // ── 1. 首个管理员与角色默认值 ─────────────────────────
  const rootBoot = bootstrap(["--db", ADMIN_DB, "--login-name", "root", "--display-name", "平台超管", "--password-stdin"], P_ROOT + "\n");
  assert(rootBoot.created === true && rootBoot.account.login_name === "root", "bootstrap 创建首个管理员");
  const rootRec = rootBoot.account;
  const admin = new Client();
  const rootLogin = await login(admin, "root", P_ROOT);
  assert(rootLogin.json.account.role === "platform_admin", "登录响应 account.role 为 platform_admin");
  assert(rootLogin.json.permissions && rootLogin.json.permissions.role === "platform_admin", "登录响应带权限");
  assert(rootLogin.json.permissions.actions.includes("account.write") && rootLogin.json.permissions.actions.includes("ops.run"), "平台超管动作齐全");
  let r = await admin.req("GET", "/api/auth/session");
  assert(r.status === 200 && r.json.account.role === "platform_admin" && Array.isArray(r.json.permissions.actions), "会话带角色与权限");

  const opsRec = await createAccount(admin, "perm-ops", "internal", "ops");
  const costRec = await createAccount(admin, "perm-cost", "internal", "cost_admin");
  const viewerRec = await createAccount(admin, "perm-viewer", "internal");
  const extRec = await createAccount(admin, "perm-ext", "external", "ops");
  const promoteRec = await createAccount(admin, "perm-promote", "internal", "internal_readonly");
  assert(viewerRec.account.role === "internal_readonly", "内部账号不传角色默认 internal_readonly");
  assert(extRec.account.role === null, "外部账号忽略角色，创建返回 null");

  await activate(opsRec.token, P_OPS);
  await activate(costRec.token, P_COST);
  await activate(viewerRec.token, P_VIEWER);
  await activate(extRec.token, P_EXT);
  await activate(promoteRec.token, P_PROMOTE);

  r = await admin.req("GET", "/api/auth/accounts");
  assert(r.status === 200, "账号列表");
  const byName = Object.fromEntries(r.json.accounts.map((a) => [a.login_name, a]));
  assert(byName["root"].role === "platform_admin", "root 角色 platform_admin");
  assert(byName["perm-ops"].role === "ops" && byName["perm-cost"].role === "cost_admin", "内部角色落库");
  assert(byName["perm-viewer"].role === "internal_readonly", "默认角色落库");
  assert(byName["perm-ext"].role === null, "外部账号无角色");
  assert(!r.text.includes("password_hash"), "账号列表不含哈希");

  const ops = new Client();
  const cost = new Client();
  const viewer = new Client();
  const ext = new Client();
  const promote = new Client();
  const opsLogin = await login(ops, "perm-ops", P_OPS);
  const costLogin = await login(cost, "perm-cost", P_COST);
  const viewerLogin = await login(viewer, "perm-viewer", P_VIEWER);
  const extLogin = await login(ext, "perm-ext", P_EXT);
  await login(promote, "perm-promote", P_PROMOTE);
  const detailApi = await admin.req("GET", "/api/auth/accounts/" + encodeURIComponent(viewerRec.account.id));
  assert(detailApi.status === 200 && detailApi.json.account.login_name === "perm-viewer" && Array.isArray(detailApi.json.sessions), "账号详情接口包含账号与登录会话");
  const detailOps = await ops.req("GET", "/api/auth/accounts/" + encodeURIComponent(viewerRec.account.id));
  assert(detailOps.status === 403 && detailOps.json.action === "account.read", "运维读账号详情被拒");


  assert(opsLogin.json.account.role === "ops" && opsLogin.json.permissions.role === "ops", "ops 登录角色");
  const opsActions = opsLogin.json.permissions.actions;
  assert(opsActions.includes("config.write") && opsActions.includes("reload.run") && opsActions.includes("probe.run") && opsActions.includes("chat.use") && opsActions.includes("usage.events.read"), "ops 动作集");
  assert(!opsActions.includes("identity.write") && !opsActions.includes("key.write") && !opsActions.includes("account.read") && !opsActions.includes("price.write") && !opsActions.includes("ops.run"), "ops 无组织/密钥/账号/价格/运维动作");
  const costActions = costLogin.json.permissions.actions;
  assert(costActions.includes("price.write") && costActions.includes("quota.write") && costActions.includes("usage.summary.read") && costActions.includes("chat.use") && costActions.includes("audit.read"), "成本管理员动作集");
  assert(!costActions.includes("usage.events.read") && !costActions.includes("config.write") && !costActions.includes("account.read") && !costActions.includes("probe.run"), "成本管理员无明细/配置/账号/探测动作");
  const viewerActions = viewerLogin.json.permissions.actions;
  assert(viewerActions.includes("config.read") && viewerActions.includes("key.read") && viewerActions.includes("usage.events.read") && viewerActions.includes("audit.read") && viewerActions.includes("chat.use"), "内部只读动作集");
  assert(!viewerActions.includes("config.write") && !viewerActions.includes("probe.run") && !viewerActions.includes("account.read") && !viewerActions.includes("reload.run"), "内部只读无写/探测/账号/重载动作");
  assert(extLogin.json.account.role === null && extLogin.json.permissions.role === null && extLogin.json.permissions.actions.length === 0, "外部账号无角色无动作");

  // ── 2. 权限矩阵接口 ───────────────────────────────────
  r = await admin.req("GET", "/api/auth/permissions");
  assert(r.status === 200 && r.json.roles.length === 7 && r.json.actions.length >= 24, "权限矩阵 7 角色 × 至少 24 动作");
  const roleMap = Object.fromEntries(r.json.roles.map((x) => [x.id, x]));
  assert(roleMap.platform_admin.label === "平台超管" && roleMap.cost_admin.label === "成本管理员" && roleMap.machine.label === "机器账号", "角色中文名");
  const acts = Object.fromEntries(r.json.actions.map((a) => [a.id, a]));
  assert(r.json.actions.length === 30, "权限矩阵 30 动作（新增用户/团队/项目读写 6 项）");
  assert(acts["user.read"].rules.platform_admin === "允许" && acts["user.read"].rules.org_admin === "仅绑定范围", "矩阵 user.read 规则");
  assert(acts["team.write"].rules.org_member === "仅绑定范围" && acts["project.write"].rules.org_member === "仅绑定范围", "矩阵 team/project.write 规则");
  assert(acts["key.write"].rules.org_admin === "仅绑定范围" && acts["key.write"].rules.org_member === "仅绑定范围", "矩阵 key.write 组织范围委托");
  assert(acts["user.read"].rules.org_member === "仅绑定范围" && acts["team.read"].rules.org_member === "仅绑定范围" && acts["project.read"].rules.org_member === "仅绑定范围", "矩阵组织成员绑定范围读");
  assert(acts["system.read"].rules.platform_admin === "允许", "矩阵 system.read/平台超管");
  assert(acts["audit.read"].rules.ops === "配置类" && acts["audit.read"].rules.cost_admin === "价格与配额类", "矩阵审计分类规则");
  assert(acts["audit.read"].rules.org_admin === "本组织相关", "矩阵组织管理员审计规则");
  assert(acts["account.read"].rules.internal_readonly === "禁止", "矩阵 account.read/内部只读");
  assert(acts["quota.request"].rules.org_admin === "仅绑定范围", "矩阵 quota.request/组织管理员");
  assert(acts["machine_token.write"].rules.machine === "永不授予", "矩阵 machine_token.write/机器账号");
  for (const c of [ops, cost, viewer, ext]) {
    r = await c.req("GET", "/api/auth/permissions");
    assert(r.status === 403 && r.json.error === "forbidden" && r.json.action === "account.read", "无 account.read 不能看权限矩阵");
  }

  // ── 3. 接口守卫与写操作动作映射 ────────────────────────
  r = await ops.req("GET", "/api/providers");
  assert(r.status === 200 && r.json.providers.length === 1, "运维可读接入方");
  r = await ops.req("GET", "/api/prices");
  assert(r.status === 200 && Array.isArray(r.json.prices), "运维可读价格表");
  r = await ops.req("GET", "/api/pricing/aliases");
  assert(r.status === 200 && Array.isArray(r.json.aliases), "运维可读模型别名");
  r = await ops.req("GET", "/api/pricing/endpoint-bindings");
  assert(r.status === 200 && Array.isArray(r.json.bindings), "运维可读接入点绑价");
  r = await ops.req("GET", "/api/costs/recompute-runs?period=2026-11");
  assert(r.status === 200 && Array.isArray(r.json.runs), "运维可读成本重算历史");
  r = await ops.req("GET", "/api/costs/statements?period=2026-11");
  assert(r.status === 200 && Array.isArray(r.json.statements), "运维可读组织结算单列表");
  r = await ops.req("GET", "/api/exports/runs");
  assert(r.status === 200 && Array.isArray(r.json.runs), "运维可读导出留痕");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "settlement.generate", period: "2026-11", org_id: "o1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "运维生成组织结算单被拒");
  r = await ops.req("POST", "/api/exports", { kind: "usage_events", format: "csv", period: "2026-11" });
  assert(r.status === 403 && r.json.error === "reauth_required", "运维导出缺二次验证被拒");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "price.publish", id: "p1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "运维写价格表被拒");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "cost_recompute.run", period: "2026-11" }] });
  assert(r.status === 403 && r.json.action === "price.write", "运维重算账期成本被拒");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "model_alias.upsert", alias: "ops-alias", actual_model: "ops-model" }] });
  assert(r.status !== 403 && !/forbidden/.test(String(r.json?.error ?? "")), "运维写模型别名通过权限门");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "endpoint_price_binding.upsert", endpoint_id: "ds-1", price_id: "p1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "运维写接入点绑价被拒");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "price_rule.publish", id: "r1", model: "m", pricing_model_type: "rule_set", rule_json: {} }] });
  assert(r.status === 403 && r.json.action === "price.write", "运维发布规则集被拒");
  r = await ops.req("GET", "/api/pricing/rules");
  assert(r.status === 200 && Array.isArray(r.json.rules), "运维可读规则集列表");
  r = await ops.req("GET", "/api/pricing/fees");
  assert(r.status === 200 && Array.isArray(r.json.fees), "运维可读平台费列表");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "provider_fee.publish", id: "f1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "运维发布平台费被拒");
  r = await ops.req("GET", "/api/pricing/credit-packs");
  assert(r.status === 200 && Array.isArray(r.json.packs), "运维可读积分包目录");
  r = await ops.req("GET", "/api/pricing/ledger");
  assert(r.status === 200 && Array.isArray(r.json.entries) && Array.isArray(r.json.balances), "运维可读积分账本");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "credit_pack.publish", id: "p1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "运维发布积分包被拒");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "credit_ledger.append", id: "l1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "运维追加账本被拒");
  r = await ops.req("GET", "/api/pricing/plans");
  assert(r.status === 200 && Array.isArray(r.json.plans), "运维可读订阅套餐目录");
  r = await ops.req("GET", "/api/pricing/holdings");
  assert(r.status === 200 && Array.isArray(r.json.holdings), "运维可读套餐持有实例");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "billing_plan.publish", id: "p1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "运维发布订阅套餐被拒");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "billing_plan_holding.upsert", id: "h1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "运维登记套餐持有被拒");
  r = await ops.req("GET", "/api/tracking/overview");
  assert(r.status === 200 && typeof r.json.pending?.total === "number" && Array.isArray(r.json.latest_proposals), "运维可读跟踪概览");
  r = await ops.req("GET", "/api/tracking/providers");
  assert(r.status === 200 && Array.isArray(r.json.providers), "运维可读跟踪接入方");
  r = await ops.req("GET", "/api/tracking/runs");
  assert(r.status === 200 && Array.isArray(r.json.runs), "运维可读跟踪运行记录");
  r = await ops.req("GET", "/api/tracking/proposals");
  assert(r.status === 200 && Array.isArray(r.json.proposals), "运维可读跟踪提案");
  r = await ops.req("PUT", "/api/tracking/providers/deepseek", { enabled: false });
  assert(r.status === 200 && r.json.provider?.explicit_enabled === false, "运维可设置跟踪开关（配置写权限）");
  r = await ops.req("PUT", "/api/tracking/providers/deepseek", { enabled: true });
  assert(r.status === 200 && r.json.provider?.explicit_enabled === true, "运维可恢复跟踪开关");
  r = await ops.req("PUT", "/api/tracking/providers/deepseek/sources/pricing", { enabled: false });
  assert(r.status === 404 && r.json.error === "tracking_source_not_found", "运维覆盖来源通过权限门（不存在返回 404）");
  r = await ops.req("POST", "/api/tracking/providers/deepseek/sources", { source_id: "x" });
  assert(r.status === 422 && r.json.error === "invalid_tracking_request", "运维新增来源通过权限门（字段不全返回 422）");
  r = await ops.req("GET", "/api/pricing/official-drafts?provider_id=deepseek&model=deepseek-flash&preset_id=deepseek");
  assert(r.status === 200 && r.json.drafts?.[0]?.draft_id === "deepseek-deepseek-flash" && r.json.drafts?.[0]?.source?.kind === "official_template", "运维可读官方计价草案");
  r = await ops.req("GET", "/api/pricing/official-drafts?provider_id=deepseek");
  assert(r.status === 422 && r.json.error === "invalid_draft_query" && r.json.field === "model", "官方计价草案坏参数 422 并指出字段");
  r = await ops.req("POST", "/api/pricing/simulate", { model: "deepseek-flash", usage: { input_tokens: 1000 } });
  assert(r.status === 200 && r.json.ok === true && r.json.status === "unpriced", "运维可调用只读试算接口（无价格时未计价）");
  r = await ops.req("GET", "/api/auth/accounts");
  assert(r.status === 403 && r.json.error === "forbidden" && r.json.action === "account.read", "运维看账号被拒");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "org.upsert", id: "o1" }] });
  assert(r.status === 403 && r.json.action === "identity.write", "运维写组织被拒");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "key.create", id: "k1" }] });
  assert(r.status === 403 && r.json.action === "key.write", "运维签发密钥被拒");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "provider.upsert", id: "p1" }] });
  assert(r.status === 500 && r.json.error === "change_document_rejected" && r.json.detail === "apply_binary_not_configured", "运维配置写入通过权限门（后续失败于未配二进制）");
  r = await ops.req("POST", "/api/change/plan", { ops: [{ op: "mystery.op" }] });
  assert(r.status === 403 && r.json.reason === "unknown_op", "未登记 op 默认拒绝");

  r = await cost.req("GET", "/api/providers");
  assert(r.status === 200, "成本管理员可读接入方");
  r = await cost.req("GET", "/api/prices");
  assert(r.status === 200 && Array.isArray(r.json.prices), "成本管理员可读价格表");
  r = await cost.req("GET", "/api/costs/recompute-runs?period=2026-11");
  assert(r.status === 200 && Array.isArray(r.json.runs), "成本管理员可读成本重算历史");
  r = await cost.req("GET", "/api/costs/statements?period=2026-11");
  assert(r.status === 200 && Array.isArray(r.json.statements), "成本管理员可读组织结算单列表");
  r = await cost.req("GET", "/api/exports/runs");
  assert(r.status === 200 && Array.isArray(r.json.runs), "成本管理员可读导出留痕");
  r = await cost.req("POST", "/api/change/plan", { ops: [{ op: "settlement.generate", period: "2026-11", org_id: "o1" }] });
  assert(r.status !== 403 && !/forbidden/.test(String(r.json?.error ?? "")), "成本管理员生成组织结算单通过权限门");
  r = await cost.req("POST", "/api/change/plan", { ops: [{ op: "cost_recompute.run", period: "2026-11" }] });
  assert(r.status !== 403 && !/forbidden/.test(String(r.json?.error ?? "")), "成本管理员重算账期成本通过权限门");
  r = await cost.req("GET", "/api/pricing/official-drafts?provider_id=minimax&model=MiniMax-M4");
  assert(r.status === 200 && r.json.drafts?.[0]?.draft_id === "minimax-minimax-m4" && r.json.drafts?.[0]?.match?.preset_id === "minimax", "成本管理员读官方计价草案（MiniMax 兜底）");
  r = await cost.req("POST", "/api/change/plan", { ops: [{ op: "price.publish", id: "p1" }] });
  assert(r.status === 422 && r.json.error === "change_document_rejected" && /price\.publish/.test(r.json.detail), "成本管理员价格写入通过权限门，交给管理面本地校验");
  r = await cost.req("POST", "/api/change/plan", {
    ops: [{
      op: "price_rule.publish", id: "r-cost", provider_id: "deepseek", model: "deepseek-v4-pro",
      native_format: "anthropic_messages", currency: "USD", effective_from: "2026-12-01T00:00:00Z",
      pricing_model_type: "rule_set",
      rule_json: { include_base_price: false, components: [{ meter: "input_tokens", primitive: "unit", params: { unit_size: 1000000, price_micros: 300000 } }] },
    }],
    reason: "权限回归：规则发布",
  });
  assert(r.status === 200 && r.json.report?.ok === true && r.json.reauth?.required === true && JSON.stringify(r.json.reauth?.ops) === JSON.stringify(["price_rule.publish"]), "成本管理员规则发布通过权限门并经本地校验");
  r = await cost.req("GET", "/api/pricing/fees");
  assert(r.status === 200 && Array.isArray(r.json.fees), "成本管理员可读平台费列表");
  r = await cost.req("POST", "/api/change/plan", {
    ops: [{
      op: "provider_fee.publish", id: "f-cost", provider_id: "", name: "权限回归平台费",
      fee_type: "platform_fee", basis: "topup_amount", currency: "USD", charge_to: "on_top",
      condition_json: { payment_method: "card" },
      effect_json: { percentage: "5.5", minimum_micros: 800000, period: "one_time" },
      effective_from: "2031-01-01T00:00:00Z",
    }],
    reason: "权限回归：平台费发布",
  });
  assert(r.status === 200 && r.json.report?.ok === true && r.json.reauth?.required === true && JSON.stringify(r.json.reauth?.ops) === JSON.stringify(["provider_fee.publish"]), "成本管理员平台费发布通过权限门并经本地校验");
  r = await cost.req("GET", "/api/pricing/credit-packs");
  assert(r.status === 200 && Array.isArray(r.json.packs), "成本管理员可读积分包目录");
  r = await cost.req("GET", "/api/pricing/ledger");
  assert(r.status === 200 && Array.isArray(r.json.entries), "成本管理员可读积分账本");
  r = await cost.req("POST", "/api/change/plan", {
    ops: [{
      op: "credit_pack.publish", id: "glm-cost-pack", provider_id: "", kind: "pack", name: "权限回归积分包",
      currency: "CNY", credits_json: { mode: "fixed", credits: 10000 }, validity_json: { months: 2 },
      effective_from: "2031-01-01T00:00:00Z",
    }],
    reason: "权限回归：积分包发布",
  });
  assert(r.status === 200 && r.json.report?.ok === true && r.json.reauth?.required === true && JSON.stringify(r.json.reauth?.ops) === JSON.stringify(["credit_pack.publish"]), "成本管理员积分包发布通过权限门并经本地校验");
  r = await cost.req("POST", "/api/change/plan", {
    ops: [{
      op: "credit_ledger.append", provider_id: "deepseek", wallet_id: "", entry_type: "grant",
      source_kind: "manual", credits: 100, currency: "USD", effective_from: "2031-01-01T00:00:00Z",
    }],
    reason: "权限回归：账本追加",
  });
  assert(r.status === 200 && r.json.report?.ok === true && r.json.reauth?.required === true && JSON.stringify(r.json.reauth?.ops) === JSON.stringify(["credit_ledger.append"]), "成本管理员账本追加通过权限门并经本地校验");
  r = await cost.req("GET", "/api/pricing/plans");
  assert(r.status === 200 && Array.isArray(r.json.plans), "成本管理员可读订阅套餐目录");
  r = await cost.req("GET", "/api/pricing/holdings");
  assert(r.status === 200 && Array.isArray(r.json.holdings), "成本管理员可读套餐持有实例");
  r = await cost.req("POST", "/api/change/plan", {
    ops: [{
      op: "billing_plan.publish", id: "glm-cost-plan", provider_id: "", product_line: "glm_coding",
      name: "权限回归订阅套餐", tier: "lite", currency: "CNY",
      price_json: { cycle: "month", price_micros: 94000000 },
      quotas_json: { pools: [{ id: "5h", credits: 2000, window: "5h" }] },
      credit_charge_json: { mode: "api_price" },
      rate_limits_json: {},
      overage_json: { mode: "wait", wait_for: "5h" },
      eligibility_json: { key_isolation: "shared" },
      effective_from: "2031-01-01T00:00:00Z",
    }],
    reason: "权限回归：订阅套餐发布",
  });
  assert(r.status === 200 && r.json.report?.ok === true && r.json.reauth?.required === true && JSON.stringify(r.json.reauth?.ops) === JSON.stringify(["billing_plan.publish"]), "成本管理员订阅套餐发布通过权限门并经本地校验");
  r = await cost.req("GET", "/api/tracking/overview");
  assert(r.status === 200 && typeof r.json.pending?.total === "number", "成本管理员可读跟踪概览");
  r = await cost.req("GET", "/api/tracking/providers");
  assert(r.status === 200 && Array.isArray(r.json.providers), "成本管理员可读跟踪接入方");
  r = await cost.req("GET", "/api/tracking/runs");
  assert(r.status === 200 && Array.isArray(r.json.runs), "成本管理员可读跟踪运行记录");
  r = await cost.req("GET", "/api/tracking/proposals");
  assert(r.status === 200 && Array.isArray(r.json.proposals), "成本管理员可读跟踪提案");
  r = await cost.req("PUT", "/api/tracking/providers/deepseek", { enabled: false });
  assert(r.status === 403 && r.json.action === "config.write", "成本管理员改跟踪开关被拒");
  r = await cost.req("POST", "/api/tracking/run");
  assert(r.status === 403 && r.json.action === "config.write", "成本管理员手动触发跟踪被拒");
  r = await cost.req("GET", "/api/usage/summary");
  assert(r.status !== 403, "成本管理员可读用量汇总");
  r = await cost.req("GET", "/api/usage/events");
  assert(r.status === 403 && r.json.action === "usage.events.read", "成本管理员看用量明细被拒");
  r = await cost.req("GET", "/api/auth/accounts");
  assert(r.status === 403 && r.json.action === "account.read", "成本管理员看账号被拒");
  r = await cost.req("POST", "/api/change/plan", { ops: [{ op: "provider.upsert", id: "p1" }] });
  assert(r.status === 403 && r.json.action === "config.write", "成本管理员改配置被拒");
  r = await cost.req("POST", "/api/change/plan", { ops: [{ op: "org.upsert", id: "o1" }] });
  assert(r.status === 403 && r.json.action === "identity.write", "成本管理员改组织被拒");
  r = await cost.req("POST", "/api/change/plan", { ops: [{ op: "price.upsert", id: "pr1" }] });
  assert(r.status === 422 && r.json.error === "change_document_rejected" && /未知操作/.test(r.json.detail), "成本管理员未知价格操作由管理面本地校验拒绝");
  r = await cost.req("POST", "/api/change/plan", { ops: [{ op: "quota.upsert", id: "q1" }] });
  assert(r.status === 422 && r.json.error === "change_document_rejected" && /配额/.test(r.json.detail), "成本管理员配额写入通过权限门并由本地校验拒绝");

  r = await viewer.req("GET", "/api/providers");
  assert(r.status === 200, "内部只读可读接入方");
  r = await viewer.req("GET", "/api/prices");
  assert(r.status === 200 && Array.isArray(r.json.prices), "内部只读可读价格表");
  r = await viewer.req("POST", "/api/change/plan", { ops: [{ op: "price.publish", id: "p1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "内部只读写价格表被拒");
  r = await viewer.req("GET", "/api/costs/recompute-runs?period=2026-11");
  assert(r.status === 200 && Array.isArray(r.json.runs), "内部只读可读成本重算历史");
  r = await viewer.req("GET", "/api/costs/statements?period=2026-11");
  assert(r.status === 200 && Array.isArray(r.json.statements), "内部只读可读组织结算单列表");
  r = await viewer.req("GET", "/api/exports/runs");
  assert(r.status === 200 && Array.isArray(r.json.runs), "内部只读可读导出留痕");
  r = await viewer.req("POST", "/api/change/plan", { ops: [{ op: "settlement.generate", period: "2026-11", org_id: "o1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "内部只读生成组织结算单被拒");
  r = await viewer.req("POST", "/api/change/plan", { ops: [{ op: "cost_recompute.run", period: "2026-11" }] });
  assert(r.status === 403 && r.json.action === "price.write", "内部只读重算账期成本被拒");
  r = await viewer.req("GET", "/api/pricing/rules");
  assert(r.status === 200 && Array.isArray(r.json.rules), "内部只读可读规则集列表");
  r = await viewer.req("GET", "/api/pricing/fees");
  assert(r.status === 200 && Array.isArray(r.json.fees), "内部只读可读平台费列表");
  r = await viewer.req("POST", "/api/change/plan", { ops: [{ op: "provider_fee.publish", id: "f1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "内部只读发布平台费被拒");
  r = await viewer.req("GET", "/api/pricing/credit-packs");
  assert(r.status === 200 && Array.isArray(r.json.packs), "内部只读可读积分包目录");
  r = await viewer.req("GET", "/api/pricing/ledger");
  assert(r.status === 200 && Array.isArray(r.json.entries), "内部只读可读积分账本");
  r = await viewer.req("POST", "/api/change/plan", { ops: [{ op: "credit_pack.publish", id: "p1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "内部只读发布积分包被拒");
  r = await viewer.req("POST", "/api/change/plan", { ops: [{ op: "credit_ledger.append", id: "l1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "内部只读追加账本被拒");
  r = await viewer.req("GET", "/api/pricing/plans");
  assert(r.status === 200 && Array.isArray(r.json.plans), "内部只读可读订阅套餐目录");
  r = await viewer.req("GET", "/api/pricing/holdings");
  assert(r.status === 200 && Array.isArray(r.json.holdings), "内部只读可读套餐持有实例");
  r = await viewer.req("POST", "/api/change/plan", { ops: [{ op: "billing_plan.publish", id: "p1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "内部只读发布订阅套餐被拒");
  r = await viewer.req("POST", "/api/change/plan", { ops: [{ op: "billing_plan_holding.upsert", id: "h1" }] });
  assert(r.status === 403 && r.json.action === "price.write", "内部只读登记套餐持有被拒");
  r = await viewer.req("GET", "/api/tracking/overview");
  assert(r.status === 200 && typeof r.json.pending?.total === "number", "内部只读可读跟踪概览");
  r = await viewer.req("GET", "/api/tracking/providers");
  assert(r.status === 200 && Array.isArray(r.json.providers), "内部只读可读跟踪接入方");
  r = await viewer.req("GET", "/api/tracking/runs");
  assert(r.status === 200 && Array.isArray(r.json.runs), "内部只读可读跟踪运行记录");
  r = await viewer.req("GET", "/api/tracking/proposals");
  assert(r.status === 200 && Array.isArray(r.json.proposals), "内部只读可读跟踪提案");
  r = await viewer.req("PUT", "/api/tracking/providers/deepseek", { enabled: false });
  assert(r.status === 403 && r.json.action === "config.write", "内部只读改跟踪开关被拒");
  r = await viewer.req("PUT", "/api/tracking/providers/deepseek/sources/pricing", { enabled: false });
  assert(r.status === 403 && r.json.action === "config.write", "内部只读覆盖跟踪来源被拒");
  r = await viewer.req("POST", "/api/tracking/providers/deepseek/sources", { source_id: "x" });
  assert(r.status === 403 && r.json.action === "config.write", "内部只读新增跟踪来源被拒");
  r = await viewer.req("POST", "/api/tracking/run");
  assert(r.status === 403 && r.json.action === "config.write", "内部只读手动触发跟踪被拒");
  r = await viewer.req("GET", "/api/pricing/official-drafts?provider_id=deepseek&model=deepseek-flash");
  assert(r.status === 200 && r.json.drafts?.[0]?.draft_id === "deepseek-deepseek-flash", "内部只读可读官方计价草案");
  r = await viewer.req("POST", "/api/change/plan", { ops: [{ op: "price_rule.publish", id: "r1", model: "m", pricing_model_type: "rule_set", rule_json: {} }] });
  assert(r.status === 403 && r.json.action === "price.write", "内部只读发布规则集被拒");
  r = await viewer.req("POST", "/api/pricing/simulate", { model: "deepseek-flash", usage: { input_tokens: 1000 } });
  assert(r.status === 200 && r.json.ok === true, "内部只读可调用只读试算接口");
  r = await viewer.req("GET", "/api/keys");
  assert(r.status !== 403, "内部只读可读密钥");
  r = await viewer.req("POST", "/api/gateway/reload");
  assert(r.status === 403 && r.json.action === "reload.run", "内部只读不能重载");
  r = await viewer.req("POST", "/api/endpoints/e1/probe");
  assert(r.status === 403 && r.json.action === "probe.run", "内部只读不能探测");
  r = await viewer.req("POST", "/api/providers/deepseek/model-sync");
  assert(r.status === 403 && r.json.action === "probe.run", "内部只读不能同步上游模型清单");
  r = await viewer.req("POST", "/api/change/plan", { ops: [{ op: "provider.upsert", id: "p1" }] });
  assert(r.status === 403 && r.json.action === "config.write", "内部只读不能改配置");
  r = await viewer.req("POST", "/api/subscriptions/verify-key", { template_id: "glm-coding-lite", api_key: "" });
  assert(r.status === 403 && r.json.action === "price.write", "内部只读不能验证订阅 API-Key");
  r = await ops.req("POST", "/api/subscriptions/verify-key", { template_id: "glm-coding-lite", api_key: "" });
  assert(r.status === 403 && r.json.action === "price.write", "运维不能验证订阅 API-Key");
  r = await cost.req("POST", "/api/subscriptions/verify-key", { template_id: "glm-coding-lite", api_key: "" });
  assert(r.status === 422 && r.json.error === "api_key_required", "成本管理员可调用订阅 Key 验证（缺 Key 报 422）");
  r = await admin.req("POST", "/api/subscriptions/verify-key", { template_id: "glm-coding-lite", api_key: "" });
  assert(r.status === 422 && r.json.error === "api_key_required", "超管可调用订阅 Key 验证（缺 Key 报 422）");

  r = await ext.req("GET", "/api/providers");
  assert(r.status === 403 && r.json.action === "config.read", "外部账号读业务接口被拒");
  r = await ext.req("GET", "/api/prices");
  assert(r.status === 403 && r.json.action === "config.read", "外部账号读价格表被拒");
  r = await ext.req("GET", "/api/pricing/aliases");
  assert(r.status === 403 && r.json.action === "config.read", "外部账号读模型别名被拒");
  r = await ext.req("GET", "/api/pricing/endpoint-bindings");
  assert(r.status === 403 && r.json.action === "config.read", "外部账号读接入点绑价被拒");
  r = await ext.req("GET", "/api/pricing/official-drafts?provider_id=deepseek&model=deepseek-flash");
  assert(r.status === 403 && r.json.action === "config.read", "外部账号读官方计价草案被拒");
  r = await ext.req("GET", "/api/tracking/overview");
  assert(r.status === 403 && r.json.action === "config.read", "外部账号读跟踪概览被拒");
  r = await ext.req("GET", "/api/tracking/proposals");
  assert(r.status === 403 && r.json.action === "config.read", "外部账号读跟踪提案被拒");
  r = await ext.req("GET", "/api/auth/session");
  assert(r.status === 200 && r.json.account.login_name === "perm-ext", "外部账号本人会话可用");
  r = await ext.req("GET", "/api/auth/sessions");
  assert(r.status === 200, "外部账号本人安全操作可用");
  r = await ext.req("GET", "/api/chat/info");
  assert(r.status === 403 && r.json.action === "chat.use", "外部账号不能用对话");
  r = await ext.req("POST", "/api/chat", { message: "hi" });
  assert(r.status === 403 && r.json.action === "chat.use", "外部账号不能发对话消息");

  r = await admin.req("GET", "/api/tracking/providers");
  assert(r.status === 200 && r.json.providers.some((p) => p.provider_id === "deepseek" && p.tracking_enabled === true), "超管可读跟踪接入方（deepseek 默认进入任务）");
  r = await admin.req("PUT", "/api/tracking/providers/deepseek", { enabled: false });
  assert(r.status === 200 && r.json.provider?.explicit_enabled === false && r.json.provider?.tracking_enabled === false, "超管可设置显式跟踪开关");
  r = await admin.req("PUT", "/api/tracking/providers/deepseek", { enabled: true });
  assert(r.status === 200 && r.json.provider?.explicit_enabled === true && r.json.provider?.tracking_enabled === true, "超管可恢复跟踪开关");
  r = await admin.req("GET", "/api/tracking/overview");
  assert(r.status === 200 && typeof r.json.pending?.total === "number", "超管可读跟踪概览");
  r = await admin.req("GET", "/api/tracking/runs");
  assert(r.status === 200 && Array.isArray(r.json.runs), "超管可读跟踪运行记录");
  r = await admin.req("GET", "/api/tracking/proposals");
  assert(r.status === 200 && Array.isArray(r.json.proposals), "超管可读跟踪提案");
  r = await admin.req("PUT", "/api/tracking/providers/deepseek/sources/no-such", { enabled: false });
  assert(r.status === 404 && r.json.error === "tracking_source_not_found", "覆盖不存在跟踪来源 404");
  r = await admin.req("POST", "/api/tracking/providers/deepseek/sources", { source_id: "perm-source", kind: "price", url: "https://example.com/pricing", label: "权限回归来源" });
  assert(r.status === 200 && r.json.source?.origin === "custom" && r.json.source?.enabled === true, "超管可新增自定义跟踪来源");
  r = await admin.req("PUT", "/api/tracking/providers/deepseek/sources/perm-source", { enabled: false });
  assert(r.status === 200 && r.json.source?.enabled === false && r.json.source?.template_overridden === true, "超管可覆盖启停跟踪来源");

  r = await admin.req("GET", "/api/not-registered-route");
  assert(r.status === 403 && r.json.error === "forbidden" && r.json.reason === "unregistered_route", "未登记路由默认拒绝");

  // ── 4. 对话工具按动作裁剪 ─────────────────────────────
  const infoRoot = await admin.req("GET", "/api/chat/info");
  assert(infoRoot.status === 200 && infoRoot.json.tools.includes("probe_endpoint") && infoRoot.json.tools.includes("propose_key_create") && infoRoot.json.tools.includes("propose_change"), "超管对话工具齐全");
  assert(["list_circuits", "list_backups", "usage_timezone_status", "usage_health", "list_accounts", "list_permission_matrix", "list_auth_events", "list_dictionary"].every((name) => infoRoot.json.tools.includes(name)), "超管具备 M12.11 与 M1.4 新增只读工具");
  assert(infoRoot.json.tools.includes("provider_model_diff"), "超管具备上游模型清单差异读工具");
  assert(["propose_key_rotate", "propose_reload", "propose_setting_upsert"].every((name) => infoRoot.json.tools.includes(name)), "超管具备 M12.12-A 新增写表单");
  const m12bForms = ["propose_account_create", "propose_account_disable", "propose_account_enable", "propose_account_role", "propose_account_invite", "propose_account_reset_password", "propose_backup"];
  assert(m12bForms.every((name) => infoRoot.json.tools.includes(name)), "超管具备 M12.12-B 账号与备份写表单");
  assert(["propose_dictionary_upsert", "propose_dictionary_disable"].every((name) => infoRoot.json.tools.includes(name)), "超管具备 M1.4 归属字典写表单");
  assert(infoRoot.json.tools.includes("list_prices") && infoRoot.json.tools.includes("propose_price_publish"), "超管具备 M5.4 价格表读写工具");
  assert(["list_model_aliases", "list_endpoint_price_bindings", "propose_model_alias_upsert", "propose_endpoint_price_binding_upsert", "propose_endpoint_price_binding_remove"].every((name) => infoRoot.json.tools.includes(name)), "超管具备模型别名与接入点绑价读写工具");
  assert(infoRoot.json.tools.includes("list_price_rules") && infoRoot.json.tools.includes("propose_price_rule_publish"), "超管具备 V1.2 WP1 计价规则读写工具");
  assert(infoRoot.json.tools.includes("list_official_price_drafts"), "超管具备 V1.2 WP5E-1 官方计价草案只读工具");
  assert(infoRoot.json.tools.includes("list_provider_fees") && infoRoot.json.tools.includes("propose_provider_fee_publish"), "超管具备 V1.2 WP2 平台费读写工具");
  assert(infoRoot.json.tools.includes("list_credit_packs") && infoRoot.json.tools.includes("propose_credit_pack_publish"), "超管具备 V1.2 WP3 积分包读写工具");
  assert(infoRoot.json.tools.includes("list_billing_plans") && infoRoot.json.tools.includes("propose_billing_plan_publish"), "超管具备 V1.2 WP4 订阅套餐读写工具");
  assert(["list_subscription_templates", "list_subscriptions", "list_subscription_costs"].every((name) => infoRoot.json.tools.includes(name)), "超管具备 M5.15–M5.18 订阅模板 / 订阅 / 成本分摊读工具");
  assert(["propose_subscription_create", "propose_subscription_binding_upsert", "propose_subscription_binding_remove", "propose_subscription_cost_record", "propose_cost_adjustment_create", "propose_cost_period_lock"].every((name) => infoRoot.json.tools.includes(name)), "超管具备 M5.15–M5.18 订阅与成本分摊写表单");
  assert(infoRoot.json.tools.includes("list_cost_recompute_runs") && infoRoot.json.tools.includes("propose_cost_recompute_run"), "超管具备账期成本重算读写工具");
  assert(["list_settlement_statements", "list_export_runs", "propose_settlement_generate"].every((name) => infoRoot.json.tools.includes(name)), "超管具备组织结算单与导出留痕读写工具");
  assert(infoRoot.json.tools.includes("list_change_proposals") && infoRoot.json.tools.includes("propose_tracking_proposal_ignore") && infoRoot.json.tools.includes("propose_tracking_proposal_reject"), "超管具备 V1.2 WP5B 跟踪提案读写工具");
  const infoOps = await ops.req("GET", "/api/chat/info");
  const opsTools = infoOps.json.tools;
  assert(infoOps.status === 200 && opsTools.includes("probe_endpoint") && opsTools.includes("provider_model_diff") && opsTools.includes("list_changes"), "运维有探测与审计读工具");
  assert(opsTools.includes("list_circuits") && opsTools.includes("list_backups") && opsTools.includes("usage_timezone_status") && opsTools.includes("usage_health"), "运维有系统只读工具");
  assert(opsTools.includes("list_dictionary") && !opsTools.includes("propose_dictionary_upsert") && !opsTools.includes("propose_dictionary_disable"), "运维可读归属字典但无写表单");
  assert(opsTools.includes("list_prices") && !opsTools.includes("propose_price_publish"), "运维可读价格表但无写表单");
  assert(opsTools.includes("list_model_aliases") && opsTools.includes("propose_model_alias_upsert") && opsTools.includes("list_endpoint_price_bindings") && !opsTools.includes("propose_endpoint_price_binding_upsert") && !opsTools.includes("propose_endpoint_price_binding_remove"), "运维可维护模型别名、只读接入点绑价");
  assert(opsTools.includes("list_price_rules") && !opsTools.includes("propose_price_rule_publish"), "运维可读计价规则但无写表单");
  assert(opsTools.includes("list_official_price_drafts") && !opsTools.includes("propose_price_publish"), "运维可读官方计价草案但无价格写表单");
  assert(opsTools.includes("list_provider_fees") && !opsTools.includes("propose_provider_fee_publish"), "运维可读平台费但无写表单");
  assert(opsTools.includes("list_credit_packs") && !opsTools.includes("propose_credit_pack_publish"), "运维可读积分包但无写表单");
  assert(opsTools.includes("list_billing_plans") && !opsTools.includes("propose_billing_plan_publish"), "运维可读订阅套餐但无写表单");
  assert(["list_subscription_templates", "list_subscriptions", "list_subscription_costs"].every((name) => opsTools.includes(name)), "运维可读订阅模板 / 订阅 / 成本分摊");
  assert(opsTools.includes("propose_subscription_binding_upsert") && opsTools.includes("propose_subscription_binding_remove"), "运维具备订阅绑定写表单");
  assert(!opsTools.includes("propose_subscription_create") && !opsTools.includes("propose_subscription_cost_record") && !opsTools.includes("propose_cost_adjustment_create") && !opsTools.includes("propose_cost_period_lock"), "运维无订阅与账单调整写表单");
  assert(opsTools.includes("list_cost_recompute_runs") && !opsTools.includes("propose_cost_recompute_run"), "运维可读成本重算历史但无重算写表单");
  assert(opsTools.includes("list_settlement_statements") && opsTools.includes("list_export_runs") && !opsTools.includes("propose_settlement_generate"), "运维可读结算单与导出留痕但无结算单生成表单");
  assert(opsTools.includes("cost_report"), "运维具备自然语言查账工具");
  assert(opsTools.includes("list_change_proposals") && opsTools.includes("propose_tracking_proposal_ignore") && opsTools.includes("propose_tracking_proposal_reject"), "运维具备跟踪提案读与忽略/驳回表单（按类型判权）");
  assert(!opsTools.includes("list_auth_events") && !opsTools.includes("list_accounts") && !opsTools.includes("list_permission_matrix"), "运维看不到完整账号审计与账号工具");
  assert(opsTools.includes("propose_provider_upsert") && opsTools.includes("propose_endpoint_upsert") && opsTools.includes("propose_change"), "运维有配置类写表单");
  assert(opsTools.includes("propose_reload") && opsTools.includes("propose_setting_upsert"), "运维有重载与统计时区写表单");
  assert(!opsTools.includes("propose_key_create") && !opsTools.includes("propose_key_rotate") && !opsTools.includes("propose_org_upsert") && !opsTools.includes("propose_key_revoke"), "运维无密钥/组织写表单");
  assert(m12bForms.every((name) => !opsTools.includes(name)), "运维无账号与备份写表单");
  const infoCost = await cost.req("GET", "/api/chat/info");
  const costTools = infoCost.json.tools;
  assert(infoCost.status === 200 && costTools.includes("usage_summary") && costTools.includes("list_changes") && costTools.includes("list_keys"), "成本管理员有汇总与审计读工具");
  assert(!costTools.includes("usage_events") && !costTools.includes("probe_endpoint") && !costTools.includes("provider_model_diff") && !costTools.includes("propose_change") && !costTools.includes("propose_provider_upsert") && !costTools.includes("propose_key_rotate") && !costTools.includes("propose_reload") && !costTools.includes("propose_setting_upsert"), "成本管理员对话工具已裁剪");
  assert(m12bForms.every((name) => !costTools.includes(name)), "成本管理员无账号与备份写表单");
  assert(costTools.includes("list_dictionary") && !costTools.includes("propose_dictionary_upsert") && !costTools.includes("propose_dictionary_disable"), "成本管理员可读归属字典但无写表单");
  assert(costTools.includes("list_prices") && costTools.includes("propose_price_publish"), "成本管理员具备价格表读写工具");
  assert(costTools.includes("list_model_aliases") && !costTools.includes("propose_model_alias_upsert") && costTools.includes("list_endpoint_price_bindings") && costTools.includes("propose_endpoint_price_binding_upsert") && costTools.includes("propose_endpoint_price_binding_remove"), "成本管理员只读模型别名、可维护接入点绑价");
  assert(costTools.includes("list_price_rules") && costTools.includes("propose_price_rule_publish"), "成本管理员具备计价规则读写工具");
  assert(costTools.includes("list_official_price_drafts"), "成本管理员具备官方计价草案只读工具");
  assert(costTools.includes("list_provider_fees") && costTools.includes("propose_provider_fee_publish"), "成本管理员具备平台费读写工具");
  assert(costTools.includes("list_credit_packs") && costTools.includes("propose_credit_pack_publish"), "成本管理员具备积分包读写工具");
  assert(costTools.includes("list_billing_plans") && costTools.includes("propose_billing_plan_publish"), "成本管理员具备订阅套餐读写工具");
  assert(["list_subscription_templates", "list_subscriptions", "list_subscription_costs"].every((name) => costTools.includes(name)), "成本管理员具备订阅模板 / 订阅 / 成本分摊读工具");
  assert(["propose_subscription_create", "propose_subscription_cost_record", "propose_cost_adjustment_create", "propose_cost_period_lock"].every((name) => costTools.includes(name)), "成本管理员具备订阅与账单调整写表单");
  assert(costTools.includes("list_cost_recompute_runs") && costTools.includes("propose_cost_recompute_run"), "成本管理员具备账期成本重算读写工具");
  assert(costTools.includes("list_settlement_statements") && costTools.includes("list_export_runs") && costTools.includes("propose_settlement_generate"), "成本管理员具备组织结算单与导出留痕读写工具");
  assert(costTools.includes("cost_report"), "成本管理员具备自然语言查账工具");
  assert(!costTools.includes("propose_subscription_binding_upsert") && !costTools.includes("propose_subscription_binding_remove"), "成本管理员无订阅绑定写表单");
  assert(costTools.includes("list_change_proposals") && costTools.includes("propose_tracking_proposal_ignore") && costTools.includes("propose_tracking_proposal_reject"), "成本管理员具备跟踪提案读与忽略/驳回表单（按类型判权）");
  assert(!costTools.includes("list_auth_events") && !costTools.includes("list_accounts") && !costTools.includes("list_permission_matrix"), "成本管理员看不到完整账号审计与账号工具");
  const infoViewer = await viewer.req("GET", "/api/chat/info");
  const viewerTools = infoViewer.json.tools;
  assert(infoViewer.status === 200 && viewerTools.includes("usage_events") && viewerTools.includes("list_keys") && viewerTools.includes("list_changes"), "内部只读有读工具");
  assert(viewerTools.includes("list_auth_events") && viewerTools.includes("list_circuits") && viewerTools.includes("list_backups") && viewerTools.includes("usage_timezone_status") && viewerTools.includes("usage_health"), "内部只读有完整审计与系统只读工具");
  assert(!viewerTools.includes("list_accounts") && !viewerTools.includes("list_permission_matrix"), "内部只读无账号管理读工具");
  assert(!viewerTools.includes("probe_endpoint") && !viewerTools.includes("provider_model_diff") && !viewerTools.includes("propose_change") && !viewerTools.includes("propose_provider_upsert") && !viewerTools.includes("propose_key_create") && !viewerTools.includes("propose_key_rotate") && !viewerTools.includes("propose_reload") && !viewerTools.includes("propose_setting_upsert"), "内部只读无探测与写表单");
  assert(m12bForms.every((name) => !viewerTools.includes(name)), "内部只读无账号与备份写表单");
  assert(viewerTools.includes("list_dictionary") && !viewerTools.includes("propose_dictionary_upsert") && !viewerTools.includes("propose_dictionary_disable"), "内部只读可读归属字典但无写表单");
  assert(viewerTools.includes("list_prices") && !viewerTools.includes("propose_price_publish"), "内部只读可读价格表但无写表单");
  assert(viewerTools.includes("list_model_aliases") && viewerTools.includes("list_endpoint_price_bindings") && !viewerTools.includes("propose_model_alias_upsert") && !viewerTools.includes("propose_endpoint_price_binding_upsert") && !viewerTools.includes("propose_endpoint_price_binding_remove"), "内部只读可读模型别名与接入点绑价但无写表单");
  assert(viewerTools.includes("list_price_rules") && !viewerTools.includes("propose_price_rule_publish"), "内部只读可读计价规则但无写表单");
  assert(viewerTools.includes("list_official_price_drafts") && !viewerTools.includes("propose_price_publish"), "内部只读可读官方计价草案但无价格写表单");
  assert(viewerTools.includes("list_provider_fees") && !viewerTools.includes("propose_provider_fee_publish"), "内部只读可读平台费但无写表单");
  assert(viewerTools.includes("list_credit_packs") && !viewerTools.includes("propose_credit_pack_publish"), "内部只读可读积分包但无写表单");
  assert(viewerTools.includes("list_billing_plans") && !viewerTools.includes("propose_billing_plan_publish"), "内部只读可读订阅套餐但无写表单");
  assert(["list_subscription_templates", "list_subscriptions", "list_subscription_costs"].every((name) => viewerTools.includes(name)), "内部只读可读订阅模板 / 订阅 / 成本分摊");
  assert(["propose_subscription_create", "propose_subscription_binding_upsert", "propose_subscription_binding_remove", "propose_subscription_cost_record", "propose_cost_adjustment_create", "propose_cost_period_lock", "propose_cost_recompute_run"].every((name) => !viewerTools.includes(name)), "内部只读无订阅与成本分摊写表单");
  assert(viewerTools.includes("list_cost_recompute_runs"), "内部只读可读成本重算历史");
  assert(viewerTools.includes("list_settlement_statements") && viewerTools.includes("list_export_runs") && !viewerTools.includes("propose_settlement_generate"), "内部只读可读结算单与导出留痕但无生成表单");
  assert(viewerTools.includes("cost_report"), "内部只读具备自然语言查账工具");
  assert(viewerTools.includes("list_change_proposals") && !viewerTools.includes("propose_tracking_proposal_ignore") && !viewerTools.includes("propose_tracking_proposal_reject"), "内部只读可读跟踪提案但无忽略/驳回表单");

  // ── 5. 角色修改、会话撤销与审计 ───────────────────────
  r = await admin.req("POST", "/api/auth/accounts/" + promoteRec.account.id + "/role", { role: "ops" });
  assert(r.status === 200 && r.json.before === "internal_readonly" && r.json.account.role === "ops" && r.json.revoked_sessions >= 1, "改角色成功并撤销原会话");
  r = await promote.req("GET", "/api/auth/session");
  assert(r.status === 401, "改角色后旧会话立即失效");
  r = await promote.req("GET", "/api/providers");
  assert(r.status === 401, "改角色后旧会话不能调接口");
  const promoteAgain = new Client();
  r = await login(promoteAgain, "perm-promote", P_PROMOTE);
  assert(r.json.account.role === "ops" && r.json.permissions.actions.includes("config.write"), "重新登录按新角色生效");
  r = await promoteAgain.req("POST", "/api/auth/accounts/" + viewerRec.account.id + "/role", { role: "ops" });
  assert(r.status === 403 && r.json.action === "account.write", "运维不能改角色");
  r = await admin.req("POST", "/api/auth/accounts/" + promoteRec.account.id + "/role", { role: "org_admin" });
  assert(r.status === 400 && r.json.error === "invalid_role", "V1.0 不可分配角色被拒");
  r = await admin.req("POST", "/api/auth/accounts/" + extRec.account.id + "/role", { role: "ops" });
  assert(r.status === 400 && r.json.error === "role_not_applicable", "外部账号不能设内部角色");
  r = await admin.req("GET", "/api/auth/events?event=role_changed&limit=50");
  assert(r.status === 200 && r.json.events.some((e) => e.target_account_id === promoteRec.account.id && JSON.stringify(e.detail || {}).includes("internal_readonly") && JSON.stringify(e.detail || {}).includes("ops")), "角色变更审计含改前改后");

  // ── 6. 最后平台超管保护 ───────────────────────────────
  r = await admin.req("POST", "/api/auth/accounts/" + rootRec.id + "/disable");
  assert(r.status === 409 && r.json.error === "last_platform_admin", "最后平台超管不能停用");
  r = await admin.req("POST", "/api/auth/accounts/" + rootRec.id + "/role", { role: "ops" });
  assert(r.status === 409 && r.json.error === "last_platform_admin", "最后平台超管不能降级");
  const secondRec = await createAccount(admin, "perm-second", "internal", "platform_admin");
  await activate(secondRec.token, P_SECOND);
  r = await admin.req("POST", "/api/auth/accounts/" + secondRec.account.id + "/role", { role: "internal_readonly" });
  assert(r.status === 200 && r.json.before === "platform_admin" && r.json.account.role === "internal_readonly" && r.json.revoked_sessions === 0, "有多个平台超管时可降级其中一个");
  r = await admin.req("POST", "/api/auth/accounts/" + rootRec.id + "/role", { role: "ops" });
  assert(r.status === 409 && r.json.error === "last_platform_admin", "降级一个后仍保护最后平台超管");

  // ── 7. 审计类别过滤 ───────────────────────────────────
  r = await ops.req("GET", "/api/changes?limit=50");
  assert(r.status === 200 && JSON.stringify(r.json.changes.map((x) => x.change_id).sort()) === JSON.stringify(["cfg-1", "reload-1"]), "运维只看配置与重载审计");
  r = await cost.req("GET", "/api/changes?limit=50");
  assert(r.status === 200 && JSON.stringify(r.json.changes.map((x) => x.change_id).sort()) === JSON.stringify(["price-1", "quota-1"]), "成本管理员只看价格与配额审计");
  r = await viewer.req("GET", "/api/changes?limit=50");
  assert(r.status === 200, "内部只读看完整审计");
  const viewerIds = r.json.changes.map((x) => x.change_id);
  assert(
    ["cfg-1", "price-1", "quota-1", "reload-1"].every((id) => viewerIds.includes(id)) &&
      r.json.changes.every((x) => ["cfg-1", "price-1", "quota-1", "reload-1"].includes(x.change_id) || (x.category === "permission" && x.source === "admin_auth_events")),
    "内部只读看完整审计（含权限类）"
  );
  assert(r.json.changes.some((x) => x.category === "permission" && x.ops?.[0]?.op === "account.role" && JSON.stringify(x.changes).includes("运维")), "权限类审计含角色变更与改前改后");
  r = await admin.req("GET", "/api/changes?limit=50");
  assert(r.status === 200 && ["cfg-1", "price-1", "quota-1", "reload-1"].every((id) => r.json.changes.some((x) => x.change_id === id)), "平台超管看完整审计");
  r = await admin.req("GET", "/api/changes?category=permission&limit=50");
  assert(r.status === 200 && r.json.changes.length > 0 && r.json.changes.every((x) => x.category === "permission" && x.source === "admin_auth_events"), "按权限分类过滤");
  r = await ops.req("GET", "/api/changes?category=permission&limit=50");
  assert(r.status === 200 && r.json.changes.length === 0, "部分审计角色看不到权限类");
  r = await admin.req("GET", "/api/changes?category=bogus&limit=5");
  assert(r.status === 422 && r.json.error === "invalid_category", "未知审计分类被拒");
  r = await ext.req("GET", "/api/changes?limit=50");
  assert(r.status === 403 && r.json.action === "audit.read", "外部账号看审计被拒");

  r = await ops.req("GET", "/api/auth/events");
  assert(r.status === 403 && r.json.reason === "partial_audit", "运维不能看完整账号审计");
  r = await cost.req("GET", "/api/auth/events");
  assert(r.status === 403 && r.json.reason === "partial_audit", "成本管理员不能看完整账号审计");
  r = await viewer.req("GET", "/api/auth/events");
  assert(r.status === 200, "内部只读可看账号审计");
  r = await ext.req("GET", "/api/auth/events");
  assert(r.status === 403 && r.json.action === "audit.read", "外部账号不能看账号审计");

  // ── 8. 前端裁剪与权限对照页 ───────────────────────────
  browser = await chromium.launch({ channel: "chrome" });
  const rootUI = await uiLogin(browser, "root", P_ROOT);
  await rootUI.page.goto(BASE + "/permissions", { waitUntil: "networkidle" });
  await rootUI.page.getByText("chat.use", { exact: true }).waitFor({ timeout: 15000 });
  const permText = await rootUI.page.evaluate(() => document.body.innerText);
  assert(permText.includes("权限对照") && permText.includes("平台超管") && permText.includes("成本管理员") && permText.includes("按令牌授权") && permText.includes("永不授予"), "权限对照页内容");
  const rowCount = await rootUI.page.locator("table tbody tr").count();
  assert(rowCount === 30, "权限矩阵渲染 30 行，实际 " + rowCount);
  assert(permText.includes("user.read") && permText.includes("team.write") && permText.includes("project.read"), "权限对照页包含新身份模型动作");
  assert(!permText.includes("账号管理") && !permText.includes("账号绑定"), "旧账号与绑定导航已退场");
  await rootUI.page.goto(BASE + "/changes", { waitUntil: "networkidle" });
  await rootUI.page.getByRole("button", { name: "权限", exact: true }).waitFor({ timeout: 15000 });
  await rootUI.page.getByRole("button", { name: "权限", exact: true }).click();
  await rootUI.page.waitForTimeout(600);
  const permChangesText = await rootUI.page.evaluate(() => document.body.innerText);
  assert(permChangesText.includes("账号与权限审计") && /角色变更：/.test(permChangesText), "变更记录页权限分类展示来源与角色变更");
  assert(!permChangesText.includes("配置变更样本-config"), "权限分类不混入配置类审计");
  await rootUI.ctx.close();

  const opsUI = await uiLogin(browser, "perm-ops", P_OPS);
  await opsUI.page.waitForTimeout(500);
  const opsText = await opsUI.page.evaluate(() => document.body.innerText);
  assert(opsText.includes("接入方") && opsText.includes("用量事件"), "运维看到对应导航");
  assert(!opsText.includes("账号管理") && !opsText.includes("权限对照"), "运维看不到账号与权限对照导航");
  await opsUI.page.goto(BASE + "/keys", { waitUntil: "networkidle" });
  await opsUI.page.waitForTimeout(500);
  assert((await opsUI.page.locator('button:has-text("签发 Key")').count()) === 0, "运维看不到签发按钮");
  await opsUI.page.goto(BASE + "/organizations", { waitUntil: "networkidle" });
  await opsUI.page.waitForTimeout(500);
  assert((await opsUI.page.getByRole("button", { name: /新建组织/ }).count()) === 0, "运维看不到新建组织按钮");
  await opsUI.page.goto(BASE + "/permissions", { waitUntil: "networkidle" });
  await opsUI.page.waitForTimeout(500);
  assert(opsUI.page.url().endsWith("/security"), "运维打开权限对照被转到安全页");
  assert((await opsUI.page.locator('button[aria-label="收起右侧面板"], button[aria-label="展开右侧面板"]').count()) > 0, "运维有对话面板入口");
  await opsUI.ctx.close();

  const costUI = await uiLogin(browser, "perm-cost", P_COST);
  await costUI.page.goto(BASE + "/providers", { waitUntil: "networkidle" });
  await costUI.page.waitForTimeout(600);
  const costProvText = await costUI.page.evaluate(() => document.body.innerText);
  assert(costProvText.includes("DeepSeek"), "成本管理员可读接入方");
  assert((await costUI.page.getByRole("button", { name: /新增接入方/ }).count()) === 0, "成本管理员看不到新增接入方按钮");
  await costUI.page.goto(BASE + "/changes", { waitUntil: "networkidle" });
  await costUI.page.waitForTimeout(600);
  const costChangesText = await costUI.page.evaluate(() => document.body.innerText);
  assert(costChangesText.includes("计价样本-price") && costChangesText.includes("配额样本-quota"), "成本管理员看到价格与配额审计");
  assert(!costChangesText.includes("配置变更样本-config") && !costChangesText.includes("重载样本-reload"), "成本管理员看不到配置类审计");
  await costUI.page.goto(BASE + "/usage", { waitUntil: "networkidle" });
  await costUI.page.waitForTimeout(500);
  assert(costUI.page.url().endsWith("/security"), "成本管理员打开用量明细被转到安全页");
  await costUI.ctx.close();

  const viewerUI = await uiLogin(browser, "perm-viewer", P_VIEWER);
  await viewerUI.page.goto(BASE + "/providers", { waitUntil: "networkidle" });
  await viewerUI.page.waitForTimeout(500);
  assert((await viewerUI.page.getByRole("button", { name: /新增接入方/ }).count()) === 0, "内部只读看不到新增接入方按钮");
  await viewerUI.page.goto(BASE + "/organizations", { waitUntil: "networkidle" });
  await viewerUI.page.waitForTimeout(500);
  assert((await viewerUI.page.getByRole("button", { name: /新建组织/ }).count()) === 0, "内部只读看不到新建组织按钮");
  await viewerUI.page.goto(BASE + "/usage", { waitUntil: "networkidle" });
  await viewerUI.page.waitForTimeout(500);
  assert(!viewerUI.page.url().endsWith("/security"), "内部只读可看用量明细");
  assert((await viewerUI.page.locator('button[aria-label="收起右侧面板"], button[aria-label="展开右侧面板"]').count()) > 0, "内部只读有对话面板入口");
  await viewerUI.ctx.close();

  const extUI = await uiLogin(browser, "perm-ext", P_EXT);
  await extUI.page.waitForTimeout(600);
  assert(extUI.page.url().endsWith("/security"), "外部账号登录后落到安全页");
  const extText = await extUI.page.evaluate(() => document.body.innerText);
  assert(extText.includes("当前账号暂无管理功能权限"), "外部账号看到无权限提示");
  assert(!extText.includes("账号管理") && !extText.includes("账号绑定") && !extText.includes("接入方"), "外部账号看不到业务导航");
  assert((await extUI.page.locator('button[aria-label="收起右侧面板"], button[aria-label="展开右侧面板"]').count()) === 0, "外部账号看不到对话面板入口");
  await extUI.ctx.close();

  // ── 9. 零泄露 ─────────────────────────────────────────
  await sleep(300);
  const dbBytes = fs.readFileSync(ADMIN_DB);
  const logText = fs.readFileSync(LOG_FILE, "utf8");
  for (const secret of secrets) {
    assert(!dbBytes.includes(Buffer.from(secret)), "数据库出现明文敏感值");
    assert(!logText.includes(secret), "服务日志出现明文敏感值");
  }
  for (const s of sessionSecrets) {
    assert(!dbBytes.includes(Buffer.from(s)), "数据库出现明文会话凭据");
    assert(!logText.includes(s), "日志出现明文会话凭据");
  }
  assert(dbBytes.includes(Buffer.from("$argon2id$")), "管理库应有 Argon2id 哈希");

  console.log(JSON.stringify({ ok: true, checks: ["roles", "matrix_api", "api_guard", "change_ops", "route_default_deny", "chat_tools", "role_change", "last_admin", "audit_filter", "ui_trimming", "permission_page"], port: PORT }));
} finally {
  if (browser) {
    try { await browser.close(); } catch {}
  }
  for (const child of children) {
    try { child.kill("SIGTERM"); } catch {}
  }
  try { fs.closeSync(logFd); } catch {}
  await sleep(300);
  fs.rmSync(TMP, { recursive: true, force: true });
}
