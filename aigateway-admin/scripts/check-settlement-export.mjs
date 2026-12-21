import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
// V1.1 阶段 4：结算单与导出端到端回归（真实 uvicorn + 临时管理库 / 登记库 / 用量库 + Playwright）。
// 覆盖：锁定账期生成组织结算单版本、未计价占比与量价明细、CSV / PDF 下载二次验证、
// 用量事件 CSV / Parquet 导出与留痕、成本聚合行导出、接口缺二次验证与错密码拒绝、
// 1280 宽度无横向溢出。不打印任何口令、会话 Cookie 或签名密钥。
import { execFileSync, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const WORK = fs.mkdtempSync(path.join(os.tmpdir(), "agw-settlement-"));
const ADMIN_DB = path.join(WORK, "admin.db");
const REGISTRY_DB = path.join(WORK, "reg.db");
const USAGE_DB = path.join(WORK, "usage.db");
const LOG_FILE = path.join(WORK, "admin.log");
const PORT = 9400 + Math.floor(Math.random() * 400);
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "settlement-regress-" + crypto.randomBytes(8).toString("hex");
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
    ["e5", "2026-11-30T15:59:59Z", "o1", "p1", "deepseek", "m-shared", "ep-anth", 200, 100, 0, 0, "captured"],
    ["e6", "2026-11-30T16:00:00Z", "o2", "p2", "deepseek", "m-shared", "ep-anth", 200, 999, 0, 0, "captured"],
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
        if (body.admin_db_ready === true && body.registry_db_ready !== false) return body;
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
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, acceptDownloads: true });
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
  const plan = async (ops, reason = "结算导出回归") => {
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
  const applyWithReauth = async (ops, reason = "结算导出回归") => {
    const planned = await plan(ops, reason);
    if (!planned.body.change_token) return { planned, applied: null };
    let proof = "";
    if (planned.body.reauth?.required) proof = await reauth(planned.body.change_token);
    const applied = await postJson("/api/change/apply", { change_token: planned.body.change_token }, proof ? { "X-Reauth-Token": proof } : {});
    return { planned, applied };
  };

  // ── 1. 准备：发布两个协议面的价格、重算并锁定 2026-11 ──────
  const basePrice = {
    op: "price.publish", provider_id: "deepseek", model: "m-shared", currency: "USD",
    input_price_micros: 1000000, output_price_micros: 2000000, cache_read_price_micros: 200000,
    effective_from: "2026-01-01T00:00:00Z", note: "基础价",
  };
  assert((await applyWithReauth([{ ...basePrice, id: "p-anth", native_format: "anthropic_messages" }], "结算回归：价格一")).applied?.body?.exit_code === 0, "Anthropic 价格发布应成功");
  assert((await applyWithReauth([{ ...basePrice, id: "p-oai", native_format: "openai_chat" }], "结算回归：价格二")).applied?.body?.exit_code === 0, "OpenAI 价格发布应成功");
  const rec = await applyWithReauth([{ op: "cost_recompute.run", period: "2026-11", note: "结算前重算" }], "结算回归：重算");
  assert(rec.planned.report.ok === true && rec.applied?.body?.exit_code === 0, "成本重算应成功：" + rec.planned.errors);
  const lock = await applyWithReauth([{ op: "cost_period.lock", period: "2026-11" }], "结算回归：锁账");
  assert(lock.planned.report.ok === true && lock.applied?.body?.exit_code === 0, "锁定账期应成功：" + lock.planned.errors);

  // 接口守卫：直接导出缺二次验证，错密码换取凭证被拒
  const noProof = await postJson("/api/exports", { kind: "usage_events", format: "csv", period: "2026-11" });
  assert(noProof.status === 403 && noProof.body.error === "reauth_required", "缺二次验证应返回 403 reauth_required");
  const badReauth = await postJson("/api/auth/reauth-export", {
    password: "definitely wrong password 9", kind: "usage_events", format: "csv", period: "2026-11",
  });
  assert(badReauth.status === 401, "导出二次验证错密码应返回 401");

  // ── 2. 页面：生成结算单、查看明细与未计价说明 ──────────────
  await page.goto(BASE + "/settlements", { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "结算与导出" }).waitFor({ timeout: 15000 });
  await page.getByRole("textbox", { name: "结算账期" }).fill("2026-11");
  await page.getByRole("button", { name: "切换账期" }).click();
  await page.waitForTimeout(500);
  await page.locator('[data-testid="settlement-generate-button"]').click();
  const sheet = page.locator('[data-slot="sheet-content"]').filter({ hasText: "生成组织结算单" });
  await sheet.locator("#settlement-org-id").fill("o1");
  await sheet.locator("#settlement-note").fill("客户对账");
  await sheet.getByRole("button", { name: "预览变更" }).click();
  const dialog = page.locator('[role="dialog"]').filter({ hasText: "生成组织结算单 2026-11 / o1" });
  await dialog.locator("#reauth-password").waitFor({ timeout: 20000 });
  const reviewText = await dialog.innerText();
  assert(reviewText.includes("不涉及（这份变更生成组织结算单）"), "结算单确认框应说明不涉及接入配置");
  await dialog.locator("#reauth-password").fill(TEST_PASSWORD);
  await dialog.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const done = page.getByRole("button", { name: "完成" });
  if (await done.count()) await done.first().click();
  await page.waitForTimeout(800);
  await page.locator("tr", { hasText: "o1" }).filter({ hasText: "v1" }).first().waitFor({ timeout: 15000 });
  const totalEl = page.locator('[data-testid="statement-total-USD"]');
  await totalEl.waitFor({ timeout: 15000 });
  assert((await totalEl.innerText()).includes("$0.00268"), "结算单 USD 合计应为 $0.00268");
  const mainText = await page.locator("main").innerText();
  assert(mainText.includes("未计价") && mainText.includes("缺少令牌数"), "结算单详情应展示未计价占比与原因说明");
  assert(mainText.includes("m-shared") && mainText.includes("ep-anth") && mainText.includes("ep-oai"), "结算单详情应展示 API 量价明细行");

  const statements = await getJson("/api/costs/statements?period=2026-11&org_id=o1");
  assert(statements.status === 200 && statements.body.statements.length === 1, "结算单列表应返回 1 个版本");
  const st = statements.body.statements[0];
  assert(st.version === 1 && st.org_id === "o1" && (st.sha256 || "").length === 64, "结算单版本与快照摘要应落库");

  // ── 3. 结算单 CSV / PDF 下载（密码二次验证）────────────────
  await page.locator('[data-testid="statement-download-csv"]').click();
  const dlDialog = page.locator('[role="dialog"]').filter({ hasText: "下载结算单 o1 v1" });
  await dlDialog.locator("#export-reauth-password").waitFor({ timeout: 15000 });
  await dlDialog.locator("#export-reauth-password").fill(TEST_PASSWORD);
  const [csvDownload] = await Promise.all([
    page.waitForEvent("download"),
    dlDialog.getByRole("button", { name: "验证并导出" }).click(),
  ]);
  const csvFile = await csvDownload.path();
  assert(csvDownload.suggestedFilename().endsWith(".csv"), "结算单 CSV 文件名应以 .csv 结尾");
  const csvText = fs.readFileSync(csvFile, "utf8");
  assert(csvText.includes("o1") && csvText.includes("2680") && csvText.includes("api_lines"), "结算单 CSV 应含组织、合计与 API 明细段");
  await page.getByText("已导出", { exact: false }).first().waitFor({ timeout: 10000 });

  await page.locator('[data-testid="statement-download-pdf"]').click();
  const pdfDialog = page.locator('[role="dialog"]').filter({ hasText: "下载结算单 o1 v1" });
  await pdfDialog.locator("#export-reauth-password").waitFor({ timeout: 15000 });
  await pdfDialog.locator("#export-reauth-password").fill(TEST_PASSWORD);
  const [pdfDownload] = await Promise.all([
    page.waitForEvent("download"),
    pdfDialog.getByRole("button", { name: "验证并导出" }).click(),
  ]);
  const pdfFile = await pdfDownload.path();
  assert(pdfDownload.suggestedFilename().endsWith(".pdf"), "结算单 PDF 文件名应以 .pdf 结尾");
  const pdfBytes = fs.readFileSync(pdfFile);
  assert(pdfBytes.subarray(0, 5).toString("ascii") === "%PDF-", "结算单 PDF 应以 %PDF- 开头");

  // ── 4. 导出页：校验、用量事件 CSV / Parquet、成本聚合行、留痕 ─
  await page.locator('[data-testid="settlements-tab-exports"]').click();
  await page.locator("#export-kind").waitFor({ timeout: 10000 });
  await page.locator("#export-period").fill("2026-13");
  await page.locator('[data-testid="export-submit-button"]').click();
  assert((await page.getByRole("alert").innerText()).includes("账期格式"), "非法账期应在表单内提示");
  await page.locator("#export-period").fill("2026-11");
  await page.locator("#export-reason").fill("回归导出");
  await page.locator('[data-testid="export-submit-button"]').click();
  const expDialog = page.locator('[role="dialog"]').filter({ hasText: "导出用量事件明细" });
  await expDialog.locator("#export-reauth-password").waitFor({ timeout: 15000 });
  await expDialog.locator("#export-reauth-password").fill(TEST_PASSWORD);
  const [usageCsv] = await Promise.all([
    page.waitForEvent("download"),
    expDialog.getByRole("button", { name: "验证并导出" }).click(),
  ]);
  assert(usageCsv.suggestedFilename().endsWith(".csv"), "用量导出 CSV 文件名应以 .csv 结尾");
  const usageCsvText = fs.readFileSync(await usageCsv.path(), "utf8");
  assert(usageCsvText.includes("request_id") && usageCsvText.includes("e1") && usageCsvText.includes("e5") && !usageCsvText.includes("e6"), "用量 CSV 应只含账期内事件");
  await page.getByText("已导出", { exact: false }).first().waitFor({ timeout: 10000 });

  await page.locator("#export-format").selectOption("parquet");
  await page.locator('[data-testid="export-submit-button"]').click();
  const pqDialog = page.locator('[role="dialog"]').filter({ hasText: "导出用量事件明细" });
  await pqDialog.locator("#export-reauth-password").waitFor({ timeout: 15000 });
  await pqDialog.locator("#export-reauth-password").fill(TEST_PASSWORD);
  const [usagePq] = await Promise.all([
    page.waitForEvent("download"),
    pqDialog.getByRole("button", { name: "验证并导出" }).click(),
  ]);
  assert(usagePq.suggestedFilename().endsWith(".parquet"), "用量导出 Parquet 文件名应以 .parquet 结尾");
  const pqBytes = fs.readFileSync(await usagePq.path());
  assert(pqBytes.subarray(0, 4).toString("ascii") === "PAR1" && pqBytes.subarray(-4).toString("ascii") === "PAR1", "Parquet 应以 PAR1 魔数包裹");

  await page.locator("#export-kind").selectOption("cost_lines");
  await page.locator("#export-format").selectOption("csv");
  await page.locator("#export-org").fill("o1");
  await page.locator('[data-testid="export-submit-button"]').click();
  const costDialog = page.locator('[role="dialog"]').filter({ hasText: "导出成本聚合行" });
  await costDialog.locator("#export-reauth-password").waitFor({ timeout: 15000 });
  await costDialog.locator("#export-reauth-password").fill(TEST_PASSWORD);
  const [costCsv] = await Promise.all([
    page.waitForEvent("download"),
    costDialog.getByRole("button", { name: "验证并导出" }).click(),
  ]);
  const costText = fs.readFileSync(await costCsv.path(), "utf8");
  assert(costText.includes("o1") && costText.includes("ep-anth") && costText.includes("1600"), "成本聚合 CSV 应含 o1 的 Anthropic 行");
  await page.getByText("已导出", { exact: false }).first().waitFor({ timeout: 10000 });
  await page.waitForTimeout(600);

  const runs = await getJson("/api/exports/runs");
  assert(runs.status === 200 && runs.body.runs.length >= 5, "导出留痕至少应有 5 条");
  assert(runs.body.runs.every((r) => (r.sha256 || "").length === 64 && (r.signature || "").length === 64), "导出留痕应带 SHA-256 与 HMAC 签名");
  const exportsText = await page.locator("main").innerText();
  assert(exportsText.includes("用量事件明细") && exportsText.includes("成本聚合行") && exportsText.includes("截断"), "导出页应展示留痕类型、行数与截断标记");

  // ── 5. 1280 宽度无横向溢出 ───────────────────────────────
  const agentToggle = page.getByLabel("收起右侧面板");
  if (await agentToggle.count()) await agentToggle.first().click();
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(400);
  const overflowExports = await page.evaluate(() => {
    const main = document.querySelector("main");
    return { mainOverflow: !!main && main.scrollWidth > main.clientWidth + 1, bodyOverflow: document.body.scrollWidth > window.innerWidth + 1 };
  });
  assert(overflowExports.mainOverflow === false && overflowExports.bodyOverflow === false, "1280 宽度导出页不应横向溢出");
  await page.locator('[data-testid="settlements-tab-statements"]').click();
  await page.waitForTimeout(500);
  const overflowStatements = await page.evaluate(() => {
    const main = document.querySelector("main");
    return { mainOverflow: !!main && main.scrollWidth > main.clientWidth + 1, bodyOverflow: document.body.scrollWidth > window.innerWidth + 1 };
  });
  assert(overflowStatements.mainOverflow === false && overflowStatements.bodyOverflow === false, "1280 宽度结算单页不应横向溢出");

  const bodyText = await page.evaluate(() => document.body.innerText);
  assert(!bodyText.includes(TEST_PASSWORD), "页面不应出现登录口令");
  console.log(JSON.stringify({ ok: true, checks: ["statement_generate", "statement_detail", "statement_download_csv_pdf", "export_usage_csv_parquet", "export_cost_lines", "export_runs", "reauth_guard", "overflow1280"], port: PORT }));
} finally {
  if (browser) await browser.close().catch(() => {});
  for (const child of children) {
    try { child.kill("SIGTERM"); } catch {}
  }
}
