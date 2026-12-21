import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
// V1.1 阶段 3：账期切分与成本重算端到端回归（真实 uvicorn + 临时管理库 / 登记库 / 用量库 + Playwright）。
// 覆盖：时区偏移与自然月 UTC 边界、逐事件回放价格版本、协议面 token 语义、未计价不记 0、
// 重算快照 / 前后差异、锁定账期拒绝重算、页面重算 / 二次认证 / 历史与差异表、1280 宽度无横向溢出。
import { execFileSync, spawn, spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const WORK = fs.mkdtempSync(path.join(os.tmpdir(), "agw-recompute-"));
const ADMIN_DB = path.join(WORK, "admin.db");
const REGISTRY_DB = path.join(WORK, "reg.db");
const USAGE_DB = path.join(WORK, "usage.db");
const LOG_FILE = path.join(WORK, "admin.log");
const PORT = 9400 + Math.floor(Math.random() * 400);
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "recompute-regress-" + crypto.randomBytes(8).toString("hex");
const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const logFd = fs.openSync(LOG_FILE, "a");
process.env.ADMIN_DB = ADMIN_DB;

function setupRegistry() {
  const sql = [
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1);",
    "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT, upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);",
    "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);",
    "INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1);",
    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('ep-anth', 'deepseek', 'deepseek-flash', 'anthropic_messages', 'deepseek-flash', 'https://api.deepseek.com', 'chat', 10, 1);",
    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('ep-oai', 'deepseek', 'deepseek-chat', 'openai_chat', 'deepseek-chat', 'https://api.deepseek.com', 'chat', 5, 1);",
    "INSERT INTO settings (key, value) VALUES ('usage.day_offset', '+08:00');",
  ].join("\n");
  execFileSync("sqlite3", [REGISTRY_DB, sql]);
}

function setupUsage() {
  const rows = [
    // 本地 10 月 31 日 23:59:59，落在账期外
    ["x-before", "2026-10-31T15:59:59Z", "o1", "p1", "deepseek", "deepseek-flash", "ep-anth", 200, 999, 999, 0, "captured"],
    // 本地 11 月 1 日 00:00:00，左闭包含；Anthropic 输入不含缓存
    ["e1", "2026-10-31T16:00:00Z", "o1", "p1", "deepseek", "deepseek-flash", "ep-anth", 200, 1000, 500, 500, "captured"],
    // 本地 11 月 10 日；价格版本 2 生效后改按新价
    ["e2", "2026-11-10T00:00:00Z", "o1", "p1", "deepseek", "deepseek-flash", "ep-anth", 200, 100, 100, 0, "captured"],
    // OpenAI 协议面：输入含缓存，先扣缓存
    ["e3", "2026-11-20T00:00:00Z", "o2", "p2", "deepseek", "deepseek-chat", "ep-oai", 200, 1000, 200, 200, "captured"],
    // 没有价格：记 missing_price
    ["e4", "2026-11-25T00:00:00Z", "o2", "p2", "deepseek", "unknown-model", "ep-anth", 200, 100, 50, 0, "captured"],
    // 未采集令牌：记 missing_tokens
    ["e5", "2026-11-26T00:00:00Z", "o2", "p2", "deepseek", "deepseek-flash", "ep-anth", 200, null, null, null, "not_captured"],
    // 本地 12 月 1 日 00:00:00，右开不含
    ["x-after", "2026-11-30T16:00:00Z", "o1", "p1", "deepseek", "deepseek-flash", "ep-anth", 200, 888, 888, 0, "captured"],
  ];
  const sql = `
    CREATE TABLE usage_events (
      request_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tenant_id TEXT NOT NULL,
      virtual_key_id TEXT, subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT,
      project_id TEXT, project_source TEXT, application_id TEXT, application_source TEXT,
      tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT, endpoint_id TEXT,
      status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
      usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER,
      user_id TEXT, team_id TEXT, agent_id TEXT
    );
    CREATE INDEX idx_usage_ts ON usage_events(ts);
  ` + rows.map((row) => {
    const [rid, ts, org, project, provider, model, endpoint, status, ti, to, cached, state] = row;
    const v = (x) => (x === null ? "NULL" : typeof x === "number" ? String(x) : "'" + x + "'");
    return "INSERT INTO usage_events (request_id, ts, tenant_id, org_id, org_kind, project_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state) VALUES (" +
      [v(rid), v(ts), v("t1"), v(org), v("internal"), v(project), v(provider), v(model), v(endpoint), v(status), v(ti), v(to), v(cached), v(state)].join(", ") + ");";
  }).join("\n");
  execFileSync("sqlite3", [USAGE_DB, sql]);
}

function startServer() {
  const child = spawn(path.join(ROOT, ".venv/bin/python"), ["-m", "uvicorn", "server.main:app", "--port", String(PORT)], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: {
      ...process.env,
      ADMIN_DB,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BASE_URL: "http://127.0.0.1:9",
      GATEWAY_BIN: "",
      GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
      GATEWAY_KEYS_SQLITE_PATH: "",
      GATEWAY_USAGE_SQLITE_PATH: USAGE_DB,
      NO_PROXY: "127.0.0.1,localhost",
      no_proxy: "127.0.0.1,localhost",
    },
  });
  children.push(child);
  return child;
}

async function waitHealth() {
  for (let i = 0; i < 100; i++) {
    try {
      const r = await fetch(BASE + "/api/health");
      if (r.ok) {
        const body = await r.json();
        if (body.admin_db_ready === true) return body;
      }
    } catch {}
    await sleep(200);
  }
  throw new Error("管理面没有起来");
}

function assert(cond, msg) {
  if (!cond) throw new Error("断言失败：" + msg);
}

let browser;
try {
  setupRegistry();
  setupUsage();
  startServer();
  await waitHealth();

  browser = await chromium.launch({ channel: "chrome" });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });

  const getJson = (url) =>
    page.evaluate((u) => fetch(u).then(async (r) => ({ status: r.status, body: await r.json().catch(() => ({})) })), url);
  const postJson = (url, body, headers = {}) =>
    page.evaluate(
      ({ url, body, headers }) =>
        fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json", ...headers },
          body: JSON.stringify(body),
        }).then(async (r) => ({ status: r.status, body: await r.json().catch(() => ({})) })),
      { url, body, headers }
    );
  const plan = async (ops, reason = "成本重算回归") => {
    const res = await postJson("/api/change/plan", { ops, reason });
    return {
      status: res.status,
      body: res.body,
      report: res.body.report ?? {},
      errors: (res.body.report?.errors ?? []).join("；") || res.body.detail || res.body.error || "",
    };
  };
  const reauth = async (token) => {
    const res = await postJson("/api/auth/reauth", { password: TEST_PASSWORD, change_token: token });
    return String(res.body.reauth_token || "");
  };
  const applyToken = async (token, proof = "") => {
    const res = await postJson("/api/change/apply", { change_token: token }, proof ? { "X-Reauth-Token": proof } : {});
    return { status: res.status, body: res.body };
  };
  const applyWithReauth = async (ops, reason = "成本重算回归") => {
    const planned = await plan(ops, reason);
    if (!planned.body.change_token) return { planned, applied: null };
    let proof = "";
    if (planned.body.reauth?.required) proof = await reauth(planned.body.change_token);
    if (planned.body.reauth?.required && !proof) return { planned, applied: null, proof };
    const applied = await applyToken(planned.body.change_token, proof);
    return { planned, applied, proof };
  };

  // ── 1. 发布两个协议面的价格 ───────────────────────────────
  const priceAnth = {
    op: "price.publish",
    id: "p-anth",
    provider_id: "deepseek",
    model: "deepseek-flash",
    native_format: "anthropic_messages",
    currency: "USD",
    input_price_micros: 300000,
    output_price_micros: 1200000,
    cache_read_price_micros: 6000,
    effective_from: "2026-01-01T00:00:00Z",
    note: "基础价",
  };
  const priceOai = {
    op: "price.publish",
    id: "p-oai",
    provider_id: "deepseek",
    model: "deepseek-chat",
    native_format: "openai_chat",
    currency: "USD",
    input_price_micros: 200000,
    output_price_micros: 800000,
    cache_read_price_micros: 5000,
    effective_from: "2026-01-01T00:00:00Z",
    note: "基础价",
  };
  assert((await applyWithReauth([priceAnth], "成本重算回归：价格一")).applied?.body?.exit_code === 0, "Anthropic 价格发布应成功");
  assert((await applyWithReauth([priceOai], "成本重算回归：价格二")).applied?.body?.exit_code === 0, "OpenAI 价格发布应成功");

  // ── 2. plan 预演不写库，apply 生成首个快照 ──────────────────
  const recomputeOp = { op: "cost_recompute.run", period: "2026-11", note: "首次重算" };
  const planned = await plan([recomputeOp], "成本重算回归：首次");
  assert(planned.status === 200 && planned.report.ok === true, "重算 plan 应通过：" + planned.errors);
  assert(planned.report.reload_required === false && planned.body.reauth?.required === true, "重算应要求二次认证且无需重载");
  assert(planned.body.reauth?.ops?.includes("cost_recompute.run"), "二次认证应覆盖 cost_recompute.run");
  const beforeApply = await getJson("/api/costs/recompute-runs?period=2026-11");
  assert(beforeApply.status === 200 && beforeApply.body.runs.length === 0, "plan 阶段不应写入重算记录");
  const firstProof = await reauth(planned.body.change_token);
  const firstApplied = await applyToken(planned.body.change_token, firstProof);
  assert(firstApplied.status === 200 && firstApplied.body.exit_code === 0, "重算 apply 应成功");

  const runs1 = await getJson("/api/costs/recompute-runs?period=2026-11");
  assert(runs1.status === 200, "重算记录接口应可读");
  const r1 = runs1.body;
  assert(
    r1.day_offset_minutes === 480 && r1.timezone_label === "UTC+08:00" &&
      r1.period_start === "2026-10-31T16:00:00Z" && r1.period_end === "2026-11-30T16:00:00Z",
    "账期应按统计时区 +08:00 切出自然月 UTC 边界"
  );
  assert(r1.latest.version === 1 && r1.latest.totals.event_count === 5, "账期应包含 5 个边界内事件");
  assert(r1.latest.priced_events === 3 && r1.latest.unpriced_events === 2, "应区分已计价与未计价事件");
  assert(
    r1.latest.totals.by_currency?.USD?.amount_micros === 1374,
    "Anthropic 输入不含缓存、OpenAI 输入扣缓存后合计应为 1374 micros"
  );
  assert(
    r1.latest.totals.by_reason?.missing_price === 1 && r1.latest.totals.by_reason?.missing_tokens === 1,
    "未计价原因应区分缺价格与缺令牌"
  );
  assert(r1.latest.diff?.baseline === "none", "首次重算差异基线应为 none");
  const periods1 = await getJson("/api/costs/periods");
  const periodRow = (periods1.body.periods ?? []).find((row) => row.period === "2026-11");
  assert(
    periods1.body.current_period && periodRow && periodRow.api_cost?.latest_version === 1 &&
      periodRow.timezone_offset_minutes === 480,
    "/api/costs/periods 应补最新重算摘要与偏移"
  );

  // ── 3. 页面：切账期、重算、二次认证、历史表 ────────────────
  await page.goto(BASE + "/cost-periods", { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "账期与重算" }).waitFor({ timeout: 15000 });
  await page.getByRole("textbox", { name: "账期" }).fill("2026-11");
  await page.getByRole("button", { name: "切换账期" }).click();
  await page.locator("tr", { hasText: "v1" }).first().waitFor({ timeout: 15000 });
  const pageText1 = await page.locator("main").innerText();
  assert(pageText1.includes("UTC+08:00") && pageText1.includes("2026-10-31 16:00 UTC"), "页面应展示统计时区与 UTC 边界");
  assert(pageText1.includes("$0.001374"), "页面应展示首次重算按币种合计");
  assert(pageText1.includes("首次重算") && pageText1.includes("没有上一版本可对比"), "首次重算应提示无上一版本差异");

  // 发布第二个价格版本：本地 11 月内事件改按双倍价
  const priceAnthV2 = {
    ...priceAnth,
    input_price_micros: 600000,
    output_price_micros: 2400000,
    cache_read_price_micros: 12000,
    effective_from: "2026-11-01T00:00:00Z",
    note: "调价",
  };
  const p2 = await applyWithReauth([priceAnthV2], "成本重算回归：调价");
  assert(p2.applied?.body?.exit_code === 0, "第二个价格版本发布应成功");

  await page.locator('[data-testid="cost-recompute-button"]').click();
  const dialog = page.locator('[role="dialog"]').filter({ hasText: "重算账期成本 2026-11" });
  await dialog.locator("#reauth-password").waitFor({ timeout: 20000 });
  const reviewText = await dialog.innerText();
  assert(
    reviewText.includes("不涉及（这份变更重算账期 API 用量成本）") && reviewText.includes("不需要重载"),
    "重算确认框应说明影响面与无需重载"
  );
  await dialog.locator("#reauth-password").fill(TEST_PASSWORD);
  await dialog.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const done = page.getByRole("button", { name: "完成" });
  if (await done.count()) await done.first().click();
  await page.waitForTimeout(700);
  await page.locator("tr", { hasText: "v2" }).first().waitFor({ timeout: 15000 });
  const pageText2 = await page.locator("main").innerText();
  assert(pageText2.includes("$0.001524"), "页面应展示调价后重算合计 1524 micros");
  assert(pageText2.includes("对比上一版本") && pageText2.includes("变更 1 行"), "页面应展示与上一版本的差异摘要");

  const runs2 = await getJson("/api/costs/recompute-runs?period=2026-11");
  assert(
    runs2.body.latest.version === 2 && runs2.body.latest.diff?.baseline === "previous" &&
      runs2.body.latest.diff?.changed_lines === 1 &&
      runs2.body.latest.totals.by_currency?.USD?.amount_micros === 1524 &&
      runs2.body.runs.map((item) => item.version).join(",") === "2,1",
    "第二次重算应保存与上一版本的差异并版本倒序返回"
  );

  // ── 4. 锁定账期后拒绝重算，页面禁用按钮 ────────────────────
  await page.locator('[data-testid="cost-lock-button"]').click();
  const lockDialog = page.locator('[role="dialog"]').filter({ hasText: "锁定账期 2026-11" });
  await lockDialog.locator("#reauth-password").waitFor({ timeout: 20000 });
  await lockDialog.locator("#reauth-password").fill(TEST_PASSWORD);
  await lockDialog.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const done2 = page.getByRole("button", { name: "完成" });
  if (await done2.count()) await done2.first().click();
  await page.waitForTimeout(700);
  const lockedText = await page.locator("main").innerText();
  assert(lockedText.includes("已锁定") && lockedText.includes("只能开调整单"), "锁定后页面应提示只能开调整单");
  assert(await page.locator('[data-testid="cost-recompute-button"]').isDisabled(), "锁定后重算按钮应禁用");
  assert(await page.locator('[data-testid="cost-lock-button"]').isDisabled(), "锁定后锁定按钮应禁用");
  const lockedPlan = await plan([recomputeOp], "成本重算回归：锁定后");
  assert(lockedPlan.report.ok === false && /锁定/.test(lockedPlan.errors), "锁定账期后 plan 应报错拒绝重算");
  const lockedApply = lockedPlan.body.change_token ? await applyToken(lockedPlan.body.change_token, await reauth(lockedPlan.body.change_token)) : null;
  assert(!lockedApply || lockedApply.body.exit_code !== 0, "锁定账期后 apply 不应成功");
  const runsAfter = await getJson("/api/costs/recompute-runs?period=2026-11");
  assert(runsAfter.body.status === "locked" && runsAfter.body.runs.length === 2, "锁定后重算记录数不变");

  // ── 5. 1280 宽度无横向溢出 ───────────────────────────────
  const agentToggle = page.getByLabel("收起右侧面板");
  if (await agentToggle.count()) await agentToggle.first().click();
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(400);
  const overflow = await page.evaluate(() => {
    const main = document.querySelector("main");
    return {
      mainOverflow: !!main && main.scrollWidth > main.clientWidth + 1,
      bodyOverflow: document.body.scrollWidth > window.innerWidth + 1,
    };
  });
  assert(overflow.mainOverflow === false && overflow.bodyOverflow === false, "1280 宽度账期与重算页不应横向溢出");

  const bodyText = await page.evaluate(() => document.body.innerText);
  assert(!bodyText.includes(TEST_PASSWORD), "页面不应出现登录口令");
  console.log(JSON.stringify({ ok: true, checks: ["period_bounds", "replay_totals", "diff_snapshot", "locked_reject", "ui", "overflow1280"], port: PORT }));
} finally {
  if (browser) await browser.close().catch(() => {});
  for (const child of children) {
    try { child.kill("SIGTERM"); } catch {}
  }
}
