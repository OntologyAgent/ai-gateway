import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
// V1.1 阶段 5：自然语言查账端到端回归（真实 uvicorn + 假模型 + 临时管理库 / 登记库 / 用量库 + Playwright）。
// 覆盖：发布价格、重算、锁账、生成结算单后，/api/costs/report 与重算记录 / 结算单 API 明细数字一致；
// 对话自然语言「查账」调用 cost_report，面板表格与回答数字等于报表接口；1280 无横向溢出。
import { execFileSync, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const WORK = fs.mkdtempSync(path.join(os.tmpdir(), "agw-billing-"));
const ADMIN_DB = path.join(WORK, "admin.db");
const REGISTRY_DB = path.join(WORK, "reg.db");
const USAGE_DB = path.join(WORK, "usage.db");
const LOG_FILE = path.join(WORK, "admin.log");
const PORT = 9400 + Math.floor(Math.random() * 400);
const FAKE_PORT = 18500 + Math.floor(Math.random() * 400);
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "billing-regress-" + crypto.randomBytes(8).toString("hex");
const TEST_KEY = "billing-chat-" + crypto.randomBytes(8).toString("hex");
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
    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('ep-anth', 'deepseek', 'm-shared', 'anthropic_messages', 'm-shared', 'https://api.deepseek.com', 'chat', 10, 1);",
    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('ep-oai', 'deepseek', 'm-shared', 'openai_chat', 'm-shared', 'https://api.deepseek.com', 'chat', 5, 1);",
    "INSERT INTO settings (key, value) VALUES ('usage.day_offset', '+08:00');",
  ].join("\n");
  execFileSync("sqlite3", [REGISTRY_DB, sql]);
}

function setupUsage() {
  const rows = [
    ["e1", "2026-11-15T02:00:00Z", "o1", "p1", "deepseek", "m-shared", "ep-anth", 200, 1000, 200, 500, "captured"],
    ["e2", "2026-11-16T02:00:00Z", "o1", "p1", "deepseek", "m-shared", "ep-oai", 200, 1000, 200, 400, "captured"],
    ["e3", "2026-11-18T02:00:00Z", "o2", "p2", "deepseek", "m-unknown", "", 200, 100, 50, 0, "captured"],
    ["e4", "2026-11-19T02:00:00Z", "o1", "p1", "deepseek", "m-shared", "ep-anth", 200, 40, 60, null, "not_captured"],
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
      CHAT_LLM_BASE_URL: "http://127.0.0.1:" + FAKE_PORT,
      CHAT_LLM_API_KEY: TEST_KEY,
      CHAT_LLM_MODEL: "deepseek-flash",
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
  children.push(spawn(path.join(ROOT, ".venv/bin/python"), [path.join(ROOT, "scripts", "fake-llm.py"), String(FAKE_PORT)], {
    stdio: "ignore",
    env: { ...process.env, NO_PROXY: "127.0.0.1,localhost", no_proxy: "127.0.0.1,localhost" },
  }));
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
  const applyWithReauth = async (ops, reason) => {
    const planned = await postJson("/api/change/plan", { ops, reason });
    if (!planned.body.change_token) return { planned, applied: null };
    let proof = "";
    if (planned.body.reauth?.required) {
      const re = await postJson("/api/auth/reauth", { password: TEST_PASSWORD, change_token: planned.body.change_token });
      proof = String(re.body.reauth_token || "");
    }
    const applied = await postJson("/api/change/apply", { change_token: planned.body.change_token }, proof ? { "X-Reauth-Token": proof } : {});
    return { planned, applied };
  };

  // ── 1. 准备：发布价格、重算、锁账、生成 o1 结算单 ──────────
  const basePrice = {
    op: "price.publish", provider_id: "deepseek", model: "m-shared", currency: "USD",
    input_price_micros: 1000000, output_price_micros: 2000000, cache_read_price_micros: 200000,
    effective_from: "2026-01-01T00:00:00Z", note: "基础价",
  };
  assert((await applyWithReauth([{ ...basePrice, id: "p-anth", native_format: "anthropic_messages" }], "查账回归：价格一")).applied?.body?.exit_code === 0, "Anthropic 价格发布应成功");
  assert((await applyWithReauth([{ ...basePrice, id: "p-oai", native_format: "openai_chat" }], "查账回归：价格二")).applied?.body?.exit_code === 0, "OpenAI 价格发布应成功");
  assert((await applyWithReauth([{ op: "cost_recompute.run", period: "2026-11", note: "查账前重算" }], "查账回归：重算")).applied?.body?.exit_code === 0, "成本重算应成功");
  assert((await applyWithReauth([{ op: "cost_period.lock", period: "2026-11" }], "查账回归：锁账")).applied?.body?.exit_code === 0, "锁定账期应成功");
  assert((await applyWithReauth([{ op: "settlement.generate", period: "2026-11", org_id: "o1", note: "查账对账" }], "查账回归：结算")).applied?.body?.exit_code === 0, "生成结算单应成功");

  // ── 2. 报表接口与重算记录 / 结算单同口径 ──────────────────
  const report = await getJson("/api/costs/report?period=2026-11&org_id=o1&group_by=model");
  assert(report.status === 200 && report.body.ok === true, "查账报表接口应可读：" + JSON.stringify(report));
  assert(report.body.source === "recompute" && report.body.estimated === false, "已重算账期应使用冻结重算快照");
  assert(report.body.recompute_version === 1, "报表应标注重算版本");
  assert(report.body.totals.calls === 3 && report.body.totals.by_currency?.USD === 2580, "报表合计应为 3 次调用、USD 2580");
  assert(report.body.top_models?.[0]?.id === "m-shared" && report.body.top_models[0].by_currency.USD === 2580, "主要模型应为 m-shared");
  const reportAll = await getJson("/api/costs/report?period=2026-11&group_by=org");
  const recompute = await getJson("/api/costs/recompute-runs?period=2026-11");
  assert(
    reportAll.status === 200 && recompute.status === 200 && recompute.body.latest.version === 1 &&
      recompute.body.latest.totals.calls === reportAll.body.totals.calls &&
      recompute.body.latest.totals.by_currency.USD.amount_micros === reportAll.body.totals.by_currency.USD,
    "全范围查账数字应与重算记录一致"
  );
  const statements = await getJson("/api/costs/statements?period=2026-11&org_id=o1");
  const statementDetail = await getJson("/api/costs/statements/" + statements.body.statements[0].id);
  assert(
    statementDetail.status === 200 &&
      statementDetail.body.snapshot.api.currency_totals.USD.amount_micros === report.body.totals.by_currency.USD,
    "回话数字应与结算单 API 明细一致"
  );

  // ── 3. 自然语言查账：对话调用 cost_report，答案与面板表格同数 ──
  await page.waitForTimeout(700);
  const composer = page.getByPlaceholder(/描述要改什么|对话通道未配置/);
  await composer.fill('查账 {"period":"2026-11","org_id":"o1","group_by":"model"}');
  await page.getByRole("button", { name: "发送" }).click();
  await page.getByText("查了：cost_report").last().waitFor({ timeout: 20000 });
  await page.getByText("查账结果（重算快照）", { exact: false }).first().waitFor({ timeout: 20000 });
  const chatText = await page.evaluate(() => document.body.innerText);
  assert(chatText.includes("成本查账 2026-11（重算 v1 冻结快照）"), "面板应展示重算快照查账表");
  assert(chatText.includes("m-shared") && chatText.includes("USD $0.00258"), "面板表格应展示模型与按币种金额");
  assert(chatText.includes("调用 3 次") && chatText.includes("USD $0.00258"), "回答数字应与报表接口一致");
  assert(chatText.includes("主要模型：m-shared"), "回答应给出主要模型");

  // ── 4. 1280 宽度无横向溢出 ───────────────────────────────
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
  assert(overflow.mainOverflow === false && overflow.bodyOverflow === false, "1280 宽度查账页不应横向溢出");
  const bodyText = await page.evaluate(() => document.body.innerText);
  assert(!bodyText.includes(TEST_PASSWORD), "页面不应出现登录口令");
  console.log(JSON.stringify({ ok: true, checks: ["cost_report_recompute", "matches_recompute_and_statement", "chat_billing_answer", "a2ui_table", "overflow1280"], port: PORT }));
} finally {
  if (browser) await browser.close().catch(() => {});
  for (const child of children) {
    try { child.kill("SIGTERM"); } catch {}
  }
}
