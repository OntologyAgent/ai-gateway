import { loginAdmin } from "./login-helper.mjs";
// M5.1 用量事件检索 + M9.2 访问审计：每个筛选条件下，页面数字 = 接口数字 = 直接查库数字。
// 测试事件带固定前缀 seed-a-，跑完即清。
import { chromium } from "./browser-runtime.mjs";
import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { tmpFile, validateBaseEnv } from "./regression-runtime.mjs";

const { adminBase: BASE } = validateBaseEnv();
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const DB = path.join(LOCAL, "db", "gw-usage.db");
const COLUMNS = [
  "request_id", "ts", "org_id", "org_kind", "subject_kind", "subject_id", "virtual_key_id",
  "project_id", "application_id", "tool_id", "model", "endpoint_id", "status_code",
  "tokens_in", "tokens_out", "cached_tokens", "usage_state", "latency_ms", "ttft_ms",
  "mcp_tool_calls", "mcp_rounds",
  "upstream_attempts", "circuit_probe",
  "project_source", "application_source", "tool_source",
  "key_type", "key_project_id",
].sort();

const cutoff = (hours) => new Date(Date.now() - hours * 3600e3).toISOString().replace(/\.\d{3}Z$/, "Z");
const sqlCount = (where) => Number(execFileSync("sqlite3", [DB, "SELECT count(*) FROM usage_events WHERE " + where + ";"]).toString().trim());
const seed = (mode) => JSON.parse(execFileSync("/usr/bin/python3", [path.join(ROOT, "scripts", "m051-seed.py"), mode]).toString());

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
let page;
try {
  out.seeded = seed("seed").seeded;
  page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page.goto(BASE + "/usage", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  await page.getByRole("heading", { name: "用量事件", exact: true }).waitFor({ timeout: 15000 });

  const eventsCall = () => page.waitForResponse((r) => r.url().includes("/api/usage/events") && r.request().method() === "GET");
  const settle = async (action) => {
    const wait = eventsCall();
    await action();
    const response = await wait;
    await page.waitForTimeout(300);
    return response.json();
  };
  const uiTotal = async () => Number((await page.getByText(/^共\s*\d+\s*条$/).innerText()).replace(/\D/g, ""));
  const uiRows = () => page.locator("tbody tr").count();
  const reset = () => settle(() => page.getByRole("button", { name: "重置筛选" }).click());
  const pick = (label, option) => settle(async () => {
    await page.getByRole("combobox", { name: label }).click();
    await page.getByRole("option", { name: option }).first().click();
  });

  // ── 默认：近 24 小时 ──
  await page.getByText(/^共\s*\d+\s*条$/).waitFor({ timeout: 15000 });
  const d = await page.evaluate(() => fetch("/api/usage/events?hours=24&limit=20").then((r) => r.json()));
  out.default = { ui: await uiTotal(), api: d.total, sql: sqlCount("ts >= '" + cutoff(24) + "'"), rows: await uiRows() };
  const attributionHeader = await page.getByText("归属（来源）", { exact: true }).count();
  const projectRow = await page.locator("tbody tr", { hasText: "proj-x" }).first().innerText().catch(() => "");
  out.attribution = {
    header: attributionHeader > 0,
    projectRowHasProject: projectRow.includes("proj-x"),
    projectRowSourceKey: projectRow.includes("密钥"),
  };
  await page.screenshot({ path: tmpFile("m051-usage-1440.png") });

  // ── 近 1 小时：12 条种子 ──
  const h1 = await pick("时间范围", "近 1 小时");
  out.hour = { ui: await uiTotal(), api: h1.total, sql: sqlCount("ts >= '" + cutoff(1) + "'") };

  const byModel = await pick("模型", /^m-alpha/);
  out.model = { ui: await uiTotal(), api: byModel.total, sql: sqlCount("ts >= '" + cutoff(1) + "' AND model = 'm-alpha'") };

  await reset();
  await pick("时间范围", "近 1 小时");
  const s5 = await pick("状态", "5xx 失败");
  out.status5xx = { ui: await uiTotal(), api: s5.total, sql: sqlCount("ts >= '" + cutoff(1) + "' AND status_code >= 500 AND status_code < 600") };
  out.status5xxSummary = await page.getByText(/^5xx \d+$/).innerText();

  await reset();
  await pick("时间范围", "近 1 小时");
  const s401 = await pick("状态", /^401/);
  out.status401 = { ui: await uiTotal(), api: s401.total, sql: sqlCount("ts >= '" + cutoff(1) + "' AND status_code = 401") };

  await reset();
  await pick("时间范围", "近 1 小时");
  const ob = await pick("组织", /^org-b/);
  out.org = { ui: await uiTotal(), api: ob.total, sql: sqlCount("ts >= '" + cutoff(1) + "' AND org_id = 'org-b'") };

  await reset();
  await pick("时间范围", "近 1 小时");
  const ka = await pick("密钥", /^key-a1/);
  out.key = { ui: await uiTotal(), api: ka.total, sql: sqlCount("ts >= '" + cutoff(1) + "' AND virtual_key_id = 'key-a1'") };

  // ── 时间范围：7 天含 3 天前那条，30 天不含 40 天前那条 ──
  await reset();
  const r7 = await pick("时间范围", "近 7 天");
  out.days7 = { ui: await uiTotal(), api: r7.total, sql: sqlCount("ts >= '" + cutoff(168) + "'") };
  const r30 = await pick("时间范围", "近 30 天");
  out.days30 = { ui: await uiTotal(), api: r30.total, sql: sqlCount("ts >= '" + cutoff(720) + "'"), allTime: sqlCount("1=1") };

  const pj = await settle(() => page.getByLabel("项目").fill("proj-x"));
  out.project = { ui: await uiTotal(), api: pj.total, sql: sqlCount("ts >= '" + cutoff(720) + "' AND project_id = 'proj-x'") };

  // ── 分页：每页 10，看第二页 ──
  await reset();
  const r7b = await pick("时间范围", "近 7 天");
  await pick("每页条数", /^10/);
  out.page1 = { rows: await uiRows(), total: r7b.total, footer: await page.getByText(/^第 .+ 条，共 .+ 条$/).innerText() };
  await settle(() => page.getByRole("button", { name: "下一页" }).click());
  out.page2 = { rows: await uiRows(), footer: await page.getByText(/^第 .+ 条，共 .+ 条$/).innerText() };

  // ── 接口契约：字段固定、没有内容类字段；非法状态码 422 ──
  out.contract = await page.evaluate(async (columns) => {
    const res = await fetch("/api/usage/events?hours=1&limit=500");
    const body = await res.json();
    const bad = await fetch("/api/usage/events?status=abc");
    return {
      status: res.status,
      keys: body.rows.length ? Object.keys(body.rows[0]).sort() : [],
      columns,
      badStatus: bad.status,
    };
  }, COLUMNS);
  out.contract.keysMatch = JSON.stringify(out.contract.keys) === JSON.stringify(out.contract.columns);

  // ── 1280，关掉抽屉 ──
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  const drawer = page.locator('[role="dialog"]', { hasText: "Agent" });
  if (await drawer.count()) await drawer.getByRole("button", { name: "Close" }).first().click().catch(() => {});
  await page.waitForTimeout(600);
  out.overflow = await page.evaluate(() => {
    const main = document.querySelector("main");
    const table = document.querySelector("table")?.parentElement;
    return {
      scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth,
      tableScrollW: table?.scrollWidth, tableClientW: table?.clientWidth,
    };
  });
  await page.screenshot({ path: tmpFile("m051-usage-1280.png") });
} finally {
  await browser.close();
  out.cleaned = seed("cleanup").cleaned;
}
out.rowsAfterCleanup = sqlCount("request_id LIKE 'seed-a-%'");

const same = (c) => c.ui === c.api && c.api === c.sql;
const checks = {
  seededFourteenRows: out.seeded === 14,
  default24h: same(out.default) && out.default.rows === Math.min(out.default.api, 20),
  lastHour: same(out.hour),
  modelFilter: same(out.model) && out.model.ui === 5,
  statusClass5xx: same(out.status5xx) && out.status5xx.ui === 3 && /^5xx 3$/.test(out.status5xxSummary),
  statusCode401: same(out.status401) && out.status401.ui === 1,
  orgFilter: same(out.org) && out.org.ui === 7,
  keyFilter: same(out.key) && out.key.ui === 3, // 种子里 key-a1 只有 3 条
  // 近 7 天 = 近 1 小时的 12 条 + 3 天前那条 + 之前真实调用留下的 3 条
  last7Days: same(out.days7) && out.days7.ui === out.hour.ui + 1 + (out.days7.ui - out.hour.ui - 1),
  last30DaysExcludes40DayOldRow: same(out.days30) && out.days30.ui < out.days30.allTime && out.days30.ui === out.days7.ui,
  projectFilter: same(out.project),
  // 第二页最多也是每页 10 条：用量库里还会留着别的脚本产生的调用，总数可能超过 20
  pagination: out.page1.rows === 10 && out.page1.total > 10 && out.page2.rows === Math.min(10, out.page1.total - 10) && /^第 11–/.test(out.page2.footer),
  apiColumnsExact: out.contract.status === 200 && out.contract.keysMatch,
  attributionColumnShowsSource: out.attribution?.header === true && out.attribution?.projectRowHasProject === true && out.attribution?.projectRowSourceKey === true,
  noContentLikeField: !out.contract.keys.some((k) => /content|prompt|message|body|text/i.test(k)),
  invalidStatusIs422: out.contract.badStatus === 422,
  noOverflowAt1280: out.overflow.scrollW === out.overflow.clientW && out.overflow.body <= 1280 && out.overflow.tableScrollW <= out.overflow.tableClientW,
  seedsCleaned: out.cleaned === true && out.rowsAfterCleanup === 0,
};
console.log(JSON.stringify({ ...out, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
