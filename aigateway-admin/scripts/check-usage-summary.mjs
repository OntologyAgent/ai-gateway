// M5.2 / M5.3 用量汇总回归：日汇总表只读、六维聚合、UTC 日窗口、权限与页面。
// 临时管理库 + 临时用量库（只有 usage_daily 种子、没有 usage_events 表，证明汇总不扫明细）；
// 另起一个只有旧 usage_events 表的实例验证缺表 503 usage_summary_not_ready。
// 不打印口令 / Cookie / 邀请令牌明文。用法：npm run build && node scripts/check-usage-summary.mjs
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { chromium } from "./browser-runtime.mjs";
import { inspectDatePicker, setDate } from "./date-time-helper.mjs";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { requestWithConfirm } from "./confirm-helper.mjs";
import { unreachableUrl } from "./test-resources.mjs";

validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const TMP = createTempDir("agw-usage-summary-");
const ADMIN_DB = path.join(TMP, "admin.db");
const GOOD_DB = path.join(TMP, "usage-good.db");
const OLD_DB = path.join(TMP, "usage-old.db");
const KEYS_DB = path.join(TMP, "keys.db");
const LOG_FILE = path.join(TMP, "admin.log");
const PORT = await allocatePort();
const OLD_PORT = await allocatePort();
const BASE = "http://127.0.0.1:" + PORT;
const OLD_BASE = "http://127.0.0.1:" + OLD_PORT;
const GATEWAY_ADMIN = "gw-" + crypto.randomBytes(16).toString("hex");
const children = [];
const secrets = [];
const sessionSecrets = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const logFd = fs.openSync(LOG_FILE, "a");

const P_ROOT = "root usage summary uat 0";
const P_COST = "cost usage summary uat 1";
const P_VIEWER = "viewer usage summary uat 2";
const P_EXT = "ext usage summary uat 3";
const P_ORG = "org usage summary uat 4";
secrets.push(P_ROOT, P_COST, P_VIEWER, P_EXT, P_ORG);

function day(offset) {
  return new Date(Date.now() - offset * 86400e3).toISOString().slice(0, 10);
}
const TODAY = day(0);
const DAY2 = day(2);
const DAY20 = day(20);
const DAY40 = day(40);

const DAILY_DDL = "CREATE TABLE usage_daily (day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL, project_id TEXT NOT NULL, application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL, endpoint_id TEXT NOT NULL, status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL, rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL, PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code));";

function setupUsage() {
  const insert = (db, values) => execFileSync("sqlite3", [db, "INSERT INTO usage_daily VALUES (" + values.join(",") + ");"]);
  execFileSync("sqlite3", [GOOD_DB, DAILY_DDL]);
  const row = (d, org, kind, proj, app, key, model, prov, ep, status, calls, failed, rejected, tin, tout, cached, nc, ts) =>
    ["'" + d + "'", "'" + org + "'", "'" + kind + "'", "'" + proj + "'", "'" + app + "'", "'" + key + "'", "'" + model + "'", "'" + prov + "'", "'" + ep + "'", status, calls, failed, rejected, tin, tout, cached, nc, "'" + ts + "'"];
  insert(GOOD_DB, row(TODAY, "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "ep1", 200, 3, 0, 0, 30, 15, 2, 0, TODAY + "T09:00:00Z"));
  insert(GOOD_DB, row(TODAY, "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "ep1", 500, 1, 1, 0, 5, 0, 0, 0, TODAY + "T10:00:00Z"));
  insert(GOOD_DB, row(TODAY, "org-b", "external", "", "", "k2", "m-alpha", "deepseek", "ep2", 401, 2, 0, 2, 7, 3, 1, 1, TODAY + "T08:00:00Z"));
  insert(GOOD_DB, row(TODAY, "", "", "", "", "k3", "m-beta", "", "", 200, 1, 0, 0, 1, 1, 0, 0, TODAY + "T07:00:00Z"));
  insert(GOOD_DB, row(DAY2, "org-a", "internal", "p1", "app1", "k1", "m-alpha", "deepseek", "ep1", 200, 4, 0, 0, 40, 20, 2, 0, DAY2 + "T09:00:00Z"));
  insert(GOOD_DB, row(DAY20, "org-b", "external", "", "", "k2", "m-beta", "deepseek", "ep2", 429, 1, 0, 1, 2, 2, 0, 0, DAY20 + "T09:00:00Z"));
  insert(GOOD_DB, row(DAY40, "org-old", "external", "", "", "kx", "m-alpha", "deepseek", "ep2", 200, 6, 0, 0, 60, 30, 0, 0, DAY40 + "T09:00:00Z"));

  // 旧库：只有 usage_events，没有 usage_daily；用于验证 503 失败关闭且不回退扫明细。
  execFileSync("sqlite3", [OLD_DB, "CREATE TABLE usage_events (request_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tenant_id TEXT NOT NULL, virtual_key_id TEXT, org_id TEXT, model TEXT, status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER); INSERT INTO usage_events VALUES ('e1','" + TODAY + "T01:00:00Z','t1','k1','org-a','m-alpha',200,10,5);"]);
}

function setupKeys() {
  // 身份库最小表：只用于组织成员关系推导 org_admin 绑定范围（M10.2 / M10.9）。
  execFileSync("sqlite3", [
    KEYS_DB,
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, enabled INTEGER NOT NULL);" +
      "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id));" +
      "INSERT INTO organizations VALUES ('org-a', 1); INSERT INTO organizations VALUES ('org-b', 1);",
  ]);
}

function startServer(port, usageDb) {
  const child = spawn(path.join(ROOT, ".venv/bin/python"), ["-m", "uvicorn", "server.main:app", "--port", String(port)], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: {
      ...process.env,
      SESSION_IDLE_TTL_SECONDS: "",
      SESSION_MAX_TTL_SECONDS: "",
      MAX_SESSIONS_PER_ACCOUNT: "10",
      ADMIN_DB,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BASE_URL: unreachableUrl(),
      GATEWAY_BIN: "",
      GATEWAY_REGISTRY_SQLITE_PATH: "",
      GATEWAY_KEYS_SQLITE_PATH: KEYS_DB,
      GATEWAY_USAGE_SQLITE_PATH: usageDb,
    },
  });
  children.push(child);
  return child;
}

async function waitHealth(base) {
  for (let i = 0; i < 80; i++) {
    try {
      const r = await fetch(base + "/api/health");
      if (r.ok && (await r.json()).admin_db_ready === true) return;
    } catch {}
    await sleep(200);
  }
  throw new Error("管理面没有起来：" + base);
}

function assert(cond, msg) {
  if (!cond) throw new Error("断言失败：" + msg);
}

function bootstrap(args, input) {
  const res = spawnSync(path.join(ROOT, ".venv/bin/python"), ["-m", "server.bootstrap_admin", ...args], {
    cwd: ROOT, encoding: "utf8", input,
  });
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
    return { status: res.status, json, text };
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
  const r = await requestWithConfirm(admin, "account_create", loginName, body, "/api/auth/accounts", body);
  assert(r.status === 200, "创建账号失败：" + loginName);
  secrets.push(r.json.invite.token);
  return { account: r.json.account, token: r.json.invite.token };
}

async function activate(base, token, password) {
  const c = new Client(base);
  const r = await c.req("POST", "/api/auth/invite/accept", { token, password });
  assert(r.status === 200 && r.json.activated === true, "激活失败");
}

async function uiLogin(browser, username, password) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await ctx.newPage();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await page.locator("#username").fill(username);
  await page.locator("#password").fill(password);
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await page.waitForTimeout(1200);
  return { ctx, page };
}

let browser;
try {
  setupUsage();
  setupKeys();
  startServer(PORT, GOOD_DB);
  startServer(OLD_PORT, OLD_DB);
  await waitHealth(BASE);
  await waitHealth(OLD_BASE);

  bootstrap(["--db", ADMIN_DB, "--login-name", "root", "--display-name", "平台超管", "--password-stdin"], P_ROOT + "\n");
  const admin = new Client();
  const rootLogin = await login(admin, "root", P_ROOT);
  assert(rootLogin.json.permissions.actions.includes("usage.summary.read"), "平台超管应有 usage.summary.read");

  const costRec = await createAccount(admin, "usage-cost", "internal", "cost_admin");
  const viewerRec = await createAccount(admin, "usage-viewer", "internal", "internal_readonly");
  const extRec = await createAccount(admin, "usage-ext", "external");
  const orgRec = await createAccount(admin, "usage-org", "external");
  await activate(BASE, costRec.token, P_COST);
  await activate(BASE, viewerRec.token, P_VIEWER);
  await activate(BASE, extRec.token, P_EXT);
  await activate(BASE, orgRec.token, P_ORG);
  execFileSync("sqlite3", [
    KEYS_DB,
    "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('" +
      orgRec.account.id + "','org-a','org_admin',1);",
  ]);
  const cost = new Client();
  const viewer = new Client();
  const ext = new Client();
  const org = new Client();
  await login(cost, "usage-cost", P_COST);
  await login(viewer, "usage-viewer", P_VIEWER);
  await login(ext, "usage-ext", P_EXT);
  await login(org, "usage-org", P_ORG);

  // ── 1. 摘要：只有 usage_daily 的库上返回正确结果 ──
  let r = await admin.req("GET", "/api/usage/summary?window_days=1");
  assert(r.status === 200, "summary window_days=1 应 200");
  const s1 = r.json;
  r = await admin.req("GET", "/api/system/usage-timezone");
  assert(r.status === 200 && r.json.key === "usage.day_offset" && r.json.offset_minutes === 0 && r.json.label === "UTC", "统计时区设置接口");
  assert(r.json.usage_db_configured === true && r.json.rebuild_required === false, "统计时区实况字段");
  assert(s1.from_day === TODAY && s1.to_day === TODAY && s1.window_days === 1 && s1.window_hours === 24, "summary 日范围");
  assert(s1.total === 7 && s1.failed === 1 && s1.rejected === 2, "summary 调用/失败/被拒");
  assert(s1.tokens_in === 43 && s1.tokens_out === 19 && s1.cached_tokens === 3 && s1.not_captured === 1, "summary 令牌与未采集");
  assert(s1.last_event_at === TODAY + "T10:00:00Z", "summary last_event_at");
  assert(s1.by_status["200"] === 4 && s1.by_status["401"] === 2 && s1.by_status["500"] === 1, "summary by_status");
  assert(s1.by_endpoint.some((e) => e.endpoint_id === "ep1" && e.total === 4 && e.failed === 1), "summary by_endpoint ep1");
  assert(s1.by_endpoint.some((e) => e.endpoint_id === null && e.total === 1 && e.failed === 0), "summary by_endpoint 空接入点");
  assert(s1.stored_events === 18, "summary stored_events 应等于日汇总 calls 总和");
  assert(s1.timezone_offset_minutes === 0 && s1.timezone_label === "UTC", "summary 时区/偏移字段");

  r = await admin.req("GET", "/api/usage/summary?window_hours=168");
  assert(r.status === 200 && r.json.window_days === 7 && r.json.from_day === day(6), "window_hours=168 映射 7 个 UTC 日");
  assert(r.json.total === 11 && r.json.tokens_in === 83 && r.json.tokens_out === 39, "7 日汇总数值");
  assert(s1.availability_rate === 0.8571 && s1.error_rate === 0.4286, "summary 可用率（非 5xx）/ 错误率（5xx + 被拒）");

  // 绑定 org-a 的 org_admin：只统计本组织近 7 天，不含 org-b；可用率/错误率随字段返回
  r = await org.req("GET", "/api/usage/summary?window_days=7");
  assert(r.status === 200, "org_admin 读本组织汇总应 200");
  const os = r.json;
  assert(os.window_days === 7 && os.from_day === day(6) && os.to_day === TODAY, "org_admin 7 天窗口");
  assert(os.total === 8 && os.failed === 1 && os.rejected === 0, "org_admin 只统计 org-a（今日 4 + 2 天前 4，不含 org-b）");
  assert(os.tokens_in === 75 && os.tokens_out === 35, "org_admin 令牌只含 org-a");
  assert(os.by_status["200"] === 7 && os.by_status["500"] === 1, "org_admin by_status 只含 org-a");
  assert(os.by_endpoint.length === 1 && os.by_endpoint[0].endpoint_id === "ep1" && os.by_endpoint[0].total === 8, "org_admin by_endpoint 只含本组织");
  assert(os.availability_rate === 0.875 && os.error_rate === 0.125, "org_admin 可用率/错误率");
  assert(!r.text.includes("org-b"), "org_admin 响应不含其他组织编号");

  // ── 2. 聚合：单维 / 多维 / 过滤 / 截断 / 显式日期 ──
  r = await admin.req("GET", "/api/usage/aggregate?window_days=1&group_by=org");
  assert(r.status === 200, "aggregate 应 200");
  let agg = r.json;
  assert(JSON.stringify(agg.group_by) === JSON.stringify(["org"]) && agg.total_groups === 3, "aggregate 分组信息");
  assert(agg.rows[0].label === "org-a" && agg.rows[0].calls === 4, "aggregate org-a 第一");
  assert(agg.rows.some((x) => x.label === "(未归属)" && x.group.org === null && x.calls === 1), "aggregate 未归属标签");
  assert(agg.totals.calls === 7 && agg.totals.failed === 1 && agg.totals.rejected === 2 && agg.totals.tokens_in === 43 && agg.totals.not_captured === 1, "aggregate totals");
  assert(agg.truncated === false && agg.limit === 50, "aggregate 默认不截断");
  assert(agg.timezone_offset_minutes === 0 && agg.timezone_label === "UTC", "aggregate 时区/偏移字段");

  r = await admin.req("GET", "/api/usage/aggregate?window_days=7&group_by=org,model");
  agg = r.json;
  assert(r.status === 200 && JSON.stringify(agg.group_by) === JSON.stringify(["org", "model"]), "aggregate 多维");
  const pairMap = Object.fromEntries(agg.rows.map((x) => [x.label, x.calls]));
  assert(pairMap["org-a / m-alpha"] === 8 && pairMap["org-b / m-alpha"] === 2 && pairMap["(未归属) / m-beta"] === 1, "aggregate 多维数值");
  assert(agg.totals.calls === 11 && agg.total_groups === 3, "aggregate 多维合计");

  r = await admin.req("GET", "/api/usage/aggregate?window_days=7&group_by=model&org=org-b&model=m-alpha");
  agg = r.json;
  assert(r.status === 200 && agg.rows.length === 1 && agg.rows[0].label === "m-alpha" && agg.totals.calls === 2, "aggregate 过滤");
  assert(agg.filters.org === "org-b" && agg.filters.model === "m-alpha", "aggregate filters 回显");

  r = await admin.req("GET", "/api/usage/aggregate?window_days=1&group_by=org&limit=1");
  agg = r.json;
  assert(r.status === 200 && agg.rows.length === 1 && agg.total_groups === 3 && agg.truncated === true && agg.totals.calls === 7, "aggregate 截断但仍给全量合计");

  r = await admin.req("GET", "/api/usage/aggregate?from_day=" + DAY40 + "&to_day=" + TODAY + "&group_by=model");
  agg = r.json;
  assert(r.status === 200 && agg.from_day === DAY40 && agg.to_day === TODAY && agg.window_days === 41, "aggregate 显式日期");
  assert(agg.totals.calls === 18, "aggregate 显式日期包含 40 天前样本");

  // ── 3. 参数校验 422、缺表 503、权限 ──
  for (const q of [
    "group_by=region",
    "from_day=2026-13-01&to_day=" + TODAY,
    "from_day=" + TODAY + "&to_day=" + DAY2,
    "window_days=0",
    "window_days=367",
    "window_hours=0",
    "limit=0",
    "limit=201",
    "status=abc",
    "status=999",
  ]) {
    r = await admin.req("GET", "/api/usage/aggregate?" + q);
    assert(r.status === 422 && r.json.error === "invalid_parameters", "非法参数应 422：" + q);
  }

  r = await admin.req("GET", "/api/usage/facets");
  assert(r.status === 200 && r.json.orgs[0].id === "org-a" && r.json.orgs[0].total === 8, "facets orgs 来自日汇总");
  assert(r.json.models.find((m) => m.id === "m-alpha").total === 16, "facets models");
  assert(r.json.statuses.some((s) => s.code === 401 && s.total === 2), "facets statuses");

  const oldAdmin = new Client(OLD_BASE);
  await login(oldAdmin, "root", P_ROOT);
  for (const p of ["/api/usage/summary?window_days=1", "/api/usage/aggregate?group_by=org", "/api/usage/facets"]) {
    r = await oldAdmin.req("GET", p);
    assert(r.status === 503 && r.json.error === "usage_summary_not_ready", "缺 usage_daily 应 503：" + p);
  }

  r = await cost.req("GET", "/api/usage/aggregate?window_days=1&group_by=org");
  assert(r.status === 200 && r.json.totals.calls === 7, "成本管理员可读汇总");
  r = await viewer.req("GET", "/api/usage/summary?window_days=1");
  assert(r.status === 200, "内部只读可读摘要");
  r = await ext.req("GET", "/api/usage/aggregate?window_days=1&group_by=org");
  assert(r.status === 403 && r.json.action === "usage.summary.read", "外部账号读汇总应 403");
  r = await cost.req("POST", "/api/change/plan", { ops: [{ op: "setting.upsert", key: "usage.day_offset", value: "+08:00" }], reason: "uat" });
  assert(r.status === 403 && r.json.action === "config.write", "改统计时区需要 config.write");

  // ── 4. 前端：汇总页、时间/维度切换、侧栏裁剪、外部账号重定向 ──
  browser = await chromium.launch({ channel: "chrome" });
  const costUI = await uiLogin(browser, "usage-cost", P_COST);
  await costUI.page.waitForTimeout(500);
  let text = await costUI.page.evaluate(() => document.querySelector('[data-slot="sidebar"]')?.innerText ?? "");
  assert(text.includes("用量汇总"), "成本管理员侧栏应显示用量汇总");
  assert(!text.includes("用量事件"), "成本管理员无 usage.events.read，不应显示用量事件");
  text = await costUI.page.evaluate(() => document.body.innerText);
  await costUI.page.goto(BASE + "/usage-summary", { waitUntil: "networkidle" });
  await costUI.page.getByRole("heading", { name: "用量汇总", exact: true }).waitFor({ timeout: 15000 });
  await costUI.page.getByText("org-a").first().waitFor({ timeout: 15000 });
  text = await costUI.page.evaluate(() => document.body.innerText);
  assert(text.includes("共 3 组") && text.includes("org-a") && text.includes("org-b") && text.includes("(未归属)"), "汇总页默认今日按组织");
  assert(text.includes("输入") && text.includes("输出") && text.includes("缓存令牌"), "汇总页令牌列");
  assert(text.includes("统计时区") && text.includes("UTC"), "汇总页显示统计时区标签");
  assert(text.includes("错误率（5xx + 被拒）"), "汇总页错误率标注（5xx + 被拒）口径");
  assert(text.includes("预算执行情况") && text.includes("还没有设置任何配额上限"), "汇总页预算执行情况空态");
  assert(text.includes("预计耗尽时间由服务端按当前周期已用速率与剩余额度估算"), "汇总页预计耗尽时间口径说明");
  // 上游余额摘要面板是独立的只读区块（该用例未接登记库时会单独显示读取失败），只断言用量汇总自身无错。
  assert(!text.includes("读取失败："), "汇总页不应报错");

  const waitAgg = () => costUI.page.waitForResponse((res) => res.url().includes("/api/usage/aggregate") && res.request().method() === "GET");
  let wait = waitAgg();
  await costUI.page.getByRole("combobox", { name: "汇总维度" }).click();
  await costUI.page.getByRole("option", { name: "模型", exact: true }).click();
  await wait;
  await costUI.page.waitForTimeout(300);
  text = await costUI.page.evaluate(() => document.body.innerText);
  assert(text.includes("m-alpha") && text.includes("m-beta") && text.includes("共 2 组"), "切换模型维度");
  wait = waitAgg();
  await costUI.page.getByRole("combobox", { name: "时间范围" }).click();
  await costUI.page.getByRole("option", { name: "近 7 天", exact: true }).click();
  await wait;
  await costUI.page.waitForTimeout(300);
  text = await costUI.page.evaluate(() => document.body.innerText);
  assert(text.includes("共 2 组"), "近 7 天模型维度仍 2 组");
  await costUI.page.getByRole("combobox", { name: "时间范围" }).click();
  await costUI.page.getByRole("option", { name: "自定义日期", exact: true }).click();
  await costUI.page.getByText("请选择开始日期与结束日期（最多 366 天）。").waitFor({ timeout: 10000 });
  const fromPicker = costUI.page.locator("button[data-slot=date-picker][aria-label='开始日期']");
  const toPicker = costUI.page.locator("button[data-slot=date-picker][aria-label='结束日期']");
  assert((await fromPicker.count()) === 1 && (await toPicker.count()) === 1, "自定义日期使用日期选择器");
  const pickerInfo = await inspectDatePicker(costUI.page, fromPicker);
  assert(
    pickerInfo.dayButtons === 42 && pickerInfo.hasToday && pickerInfo.hasClear && pickerInfo.timeSelects === 0,
    "日期选择器月历 42 天、只有日期没有时间下拉",
  );
  assert((await fromPicker.getAttribute("data-value")) === "" && (await toPicker.getAttribute("data-value")) === "", "自定义日期初始为空");
  const waitCustom = costUI.page.waitForResponse(
    (res) =>
      res.url().includes("/api/usage/aggregate") &&
      res.url().includes("from_day=" + DAY2) &&
      res.url().includes("to_day=" + TODAY),
  );
  assert((await setDate(costUI.page, fromPicker, DAY2)) === DAY2, "开始日期选择器写回所选日期");
  assert((await setDate(costUI.page, toPicker, TODAY)) === TODAY, "结束日期选择器写回所选日期");
  const customRes = await waitCustom;
  assert(customRes.status() === 200, "选择自定义日期后请求聚合");
  await costUI.page.waitForTimeout(300);
  text = await costUI.page.evaluate(() => document.body.innerText);
  assert(text.includes("共 2 组") && text.includes(DAY2) && text.includes(TODAY), "自定义日期范围触发聚合与回显");
  assert((await fromPicker.getAttribute("data-value")) === DAY2 && (await toPicker.getAttribute("data-value")) === TODAY, "日期选择器保持所选日期");
  await costUI.page.goto(BASE + "/system", { waitUntil: "networkidle" });
  text = await costUI.page.evaluate(() => document.body.innerText);
  assert(text.includes("统计时区") && text.includes("当前配置") && text.includes("UTC"), "系统页统计时区卡片");
  await costUI.ctx.close();

  const viewerUI = await uiLogin(browser, "usage-viewer", P_VIEWER);
  await viewerUI.page.goto(BASE + "/usage-summary", { waitUntil: "networkidle" });
  await viewerUI.page.getByRole("heading", { name: "用量汇总", exact: true }).waitFor({ timeout: 15000 });
  text = await viewerUI.page.evaluate(() => document.querySelector('[data-slot="sidebar"]')?.innerText ?? "");
  assert(text.includes("用量汇总") && text.includes("用量事件"), "内部只读侧栏两项都在");
  const activeNav = await viewerUI.page.evaluate(() =>
    Array.from(document.querySelectorAll('[data-slot="sidebar"] [data-active="true"]')).map((el) => el.textContent?.trim() ?? ""),
  );
  assert(
    activeNav.length === 1 && activeNav[0]?.includes("用量汇总"),
    "用量汇总页侧栏应只高亮用量汇总，实际：" + JSON.stringify(activeNav),
  );
  await viewerUI.ctx.close();

  const orgUI = await uiLogin(browser, "usage-org", P_ORG);
  await orgUI.page.goto(BASE + "/usage-summary", { waitUntil: "networkidle" });
  await orgUI.page.getByRole("heading", { name: "用量汇总", exact: true }).waitFor({ timeout: 15000 });
  await orgUI.page.getByText("org-a").first().waitFor({ timeout: 15000 });
  text = await orgUI.page.evaluate(() => document.body.innerText);
  assert(text.includes("org-a") && !text.includes("org-b"), "org_admin 汇总页只显示本组织，不泄露其他组织");
  assert(text.includes("错误率（5xx + 被拒）"), "org_admin 汇总页显示错误率口径");
  assert(text.includes("模型目录"), "org_admin 侧栏可见模型目录（catalog.read 绑定范围）");
  await orgUI.ctx.close();

  const extUI = await uiLogin(browser, "usage-ext", P_EXT);
  await extUI.page.waitForTimeout(500);
  assert(extUI.page.url().endsWith("/security"), "外部账号登录后落安全页");
  text = await extUI.page.evaluate(() => document.querySelector('[data-slot="sidebar"]')?.innerText ?? "");
  assert(!text.includes("用量汇总"), "外部账号侧栏不应显示用量汇总");
  await extUI.page.goto(BASE + "/usage-summary", { waitUntil: "networkidle" });
  await extUI.page.waitForTimeout(500);
  assert(extUI.page.url().endsWith("/security"), "外部账号直接打开汇总页应转安全页");
  await extUI.ctx.close();

  // ── 5. 日志零明文 ──
  await sleep(300);
  const logText = fs.readFileSync(LOG_FILE, "utf8");
  for (const secret of secrets) assert(!logText.includes(secret), "服务日志出现明文敏感值");
  for (const s of sessionSecrets) assert(!logText.includes(s), "日志出现明文会话凭据");

  console.log(JSON.stringify({
    ok: true,
    checks: ["summary", "window_hours_map", "aggregate_single", "aggregate_multi", "aggregate_filter_limit_date", "validation_422", "facets", "missing_daily_503", "permissions", "ui_summary_page", "ui_trimming", "zero_leak"],
    port: PORT,
  }));
} finally {
  if (browser) { try { await browser.close(); } catch {} }
  for (const child of children) { try { child.kill("SIGTERM"); } catch {} }
  try { fs.closeSync(logFd); } catch {}
  await sleep(300);
  fs.rmSync(TMP, { recursive: true, force: true });
}
