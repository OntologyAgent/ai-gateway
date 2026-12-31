// M9.1 审计补全：分类、数据范围、改前改后关键字段、理由、来源地址。
// 覆盖：配置变更的审计行、应用后的自动重载、手动重载、重载失败（网关不可达）、
// 登记库坏掉时审计行写不进去且接口不崩，以及变更记录页的展示。
import fs from "node:fs";
import path from "node:path";
import { loginAdmin } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { allocatePort, onExit, validateBaseEnv } from "./regression-runtime.mjs";
import { postConfirmInPage } from "./confirm-helper.mjs";
import { tempDir, unreachableUrl } from "./test-resources.mjs";

const TMP_ARTIFACTS = tempDir("agw-m91");

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const BIN = path.resolve(ROOT, "..", "gateway", "target", "debug", "ai-gateway-passthrough");
const { adminBase: BASE, gatewayBase: GATEWAY_BASE } = validateBaseEnv();
const REGISTRY = path.join(LOCAL, "db", "gw-reg.db");
const TMP = tempDir("agw-m91");
const BROKEN = path.join(TMP, "m91-reg.db");
const DEAD_API_PORT = await allocatePort();
const BROKEN_API_PORT = await allocatePort();
const BROKEN_GW_PORT = await allocatePort();
onExit(() => {
  try {
    execFileSync("sqlite3", [REGISTRY, "UPDATE endpoints SET priority=45, base_url='https://api.deepseek.com' WHERE id='ds-form-1';"]);
  } catch {
    // 夹具恢复失败不掩盖原本错误
  }
});
const children = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const seed = (mode) => JSON.parse(execFileSync("/usr/bin/python3", [path.join(ROOT, "scripts", "seed-usage-impact.py"), mode], { env: { ...process.env, AGW_LOCAL_DIR: LOCAL } }).toString());
const env = fs.readFileSync(path.join(LOCAL, "env.sh"), "utf8");
const gatewayAdmin = (/export GATEWAY_ADMIN_TOKEN=(.*)/.exec(env) || [])[1];

const start = (cmd, args, extra) => {
  const child = spawn(cmd, args, { cwd: ROOT, stdio: "ignore", env: { ...process.env, ...extra } });
  children.push(child);
  return child;
};
const waitHealthy = async (url, want) => {
  for (let i = 0; i < 60; i++) {
    if ((await fetch(url + "/healthz").then((r) => r.ok).catch(() => false)) === want) return true;
    await sleep(250);
  }
  return false;
};
const waitApi = async (port) => {
  for (let i = 0; i < 40; i++) {
    if (await fetch("http://localhost:" + port + "/api/health").then((r) => r.ok).catch(() => false)) return true;
    await sleep(300);
  }
  return false;
};
const plane = (port, extra) =>
  start(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", String(port)], {
    GATEWAY_BASE_URL: GATEWAY_BASE,
    GATEWAY_ADMIN_TOKEN: gatewayAdmin,
    GATEWAY_BIN: BIN,
    GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY,
    ...extra,
  });

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  out.seeded = seed("seed").seeded;
  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page.goto(BASE + "/changes", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  out.actorAccountId = await page.evaluate(() => fetch("/api/auth/session").then((r) => r.json()).then((b) => b.account?.id ?? ""));
  const apply = (ops, reason) =>
    page.evaluate(async (payload) => {
      const plan = await fetch("/api/change/plan", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }).then((r) => r.json());
      if (!plan.change_token) return { plan };
      const applied = await fetch("/api/change/apply", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ change_token: plan.change_token }) }).then((r) => r.json());
      return { plan: { impact: plan.impact }, applied };
    }, { ops, reason });
  const changes = (target = page) => target.evaluate(() => fetch("/api/changes?limit=40").then((r) => r.json()).then((b) => b.changes));
  const endpoint = (priority) => ({
    op: "endpoint.upsert", id: "ds-form-1", provider_id: "deepseek", model_name: "deepseek-v4-pro",
    native_format: "anthropic_messages", upstream_model: "deepseek-v4-pro", base_url: "https://api.deepseek.com",
    model_kind: "chat", priority, enabled: true, context_window: 128000, max_output_tokens: 8192,
  });

  // ── 1. 一次配置变更：审计行要有分类、数据范围、改前改后 ──
  const first = await apply([endpoint(46)], "审计补全校验：改优先级 45 → 46");
  out.first = first;
  await page.waitForTimeout(600);
  let rows = await changes();
  const configRow = rows.find((row) => row.change_id === first.applied.change_id);
  out.configRow = configRow && {
    category: configRow.category, result: configRow.result, scope: configRow.scope,
    changes: configRow.changes, reason: configRow.reason, source_ip: configRow.source_ip, actor: configRow.actor,
  };
  const autoReload = rows.find((row) => row.category === "reload" && (row.reason || "").includes(first.applied.change_id));
  out.autoReload = autoReload && { category: autoReload.category, result: autoReload.result, detail: autoReload.detail, reason: autoReload.reason };

  // ── 2. 手动重载 ──
  out.manualStatus = (await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload")).status;
  await page.waitForTimeout(600);
  rows = await changes();
  out.manualReload = rows.find((row) => row.category === "reload" && row.reason === "手动重load".replace("load", "载") && row.result === "applied");

  // ── 3. 网关不可达：重载失败如实记成「失败」，接口不崩 ──
  plane(DEAD_API_PORT, { GATEWAY_BASE_URL: unreachableUrl() });
  out.deadPlaneUp = await waitApi(DEAD_API_PORT);
  const page2 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page2.goto("http://localhost:" + DEAD_API_PORT + "/changes", { waitUntil: "networkidle" });
  await loginAdmin(page2, { waitMs: 1000 });
  // 列表一次最多取 40 条、库里早就不止 40 条，所以不能数条数——看「最新一条是不是刚写的那一行」
  out.deadReload = await postConfirmInPage(page2, "reload", "gateway", {}, "/api/gateway/reload");
  await page2.waitForTimeout(700);
  rows = await changes(page2);
  out.failedReload = rows.find((row) => row.category === "reload" && row.result === "failed" && /网关不可达/.test(row.detail || ""));
  out.rowsAfterFailed = out.failedReload && rows[0]?.change_id === out.failedReload.change_id ? 1 : 0;

  // ── 4. 登记库坏掉：网关重载失败，审计行也写不进去（写前校验拒绝），接口照常返回网关的结果 ──
  fs.rmSync(BROKEN, { force: true });
  execFileSync("sqlite3", [REGISTRY, ".backup " + BROKEN]);
  start(BIN, [], {
    GATEWAY_LISTEN_ADDR: "127.0.0.1:" + BROKEN_GW_PORT, GATEWAY_TOKEN: "m91-client-placeholder", GATEWAY_ADMIN_TOKEN: gatewayAdmin,
    GATEWAY_REGISTRY_SQLITE_PATH: BROKEN, GATEWAY_UPSTREAM_BASE_URL: "https://api.deepseek.com", DEEPSEEK_API_KEY: "placeholder",
  });
  out.brokenGatewayUp = await waitHealthy("http://127.0.0.1:" + BROKEN_GW_PORT, true);
  execFileSync("sqlite3", [BROKEN, "DROP TABLE endpoints;"]);
  plane(BROKEN_API_PORT, { GATEWAY_BASE_URL: "http://127.0.0.1:" + BROKEN_GW_PORT, GATEWAY_REGISTRY_SQLITE_PATH: BROKEN });
  out.brokenPlaneUp = await waitApi(BROKEN_API_PORT);
  const page3 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page3.goto("http://localhost:" + BROKEN_API_PORT + "/changes", { waitUntil: "networkidle" });
  await loginAdmin(page3, { waitMs: 1000 });
  const newestBeforeBroken = (await changes(page3))[0]?.change_id;
  out.brokenReload = await postConfirmInPage(page3, "reload", "gateway", {}, "/api/gateway/reload");
  await page3.waitForTimeout(700);
  // 写不进去：最新一条还是刚才那条，没有多出任何记录
  out.rowsAfterBroken = (await changes(page3))[0]?.change_id === newestBeforeBroken ? 0 : 1;

  // 造一条「审计补全之前」样子的老记录：没存改前改后、数据范围未知。新重建的库里没有这种历史行，自己造一条才验得到。
  execFileSync("sqlite3", [REGISTRY, "INSERT OR REPLACE INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, result, category, scope, detail, changes_json) VALUES ('legacy-row-for-check', '', '" + new Date().toISOString().slice(0, 19) + "Z', 'admin', '10.0.0.8', '审计补全之前的老记录（回归脚本造的样本）', '[{\"op\":\"provider.disable\",\"id\":\"deepseek\"}]', 'applied', 'config', NULL, '', '[]');"]);

  // ── 5. 页面：分类标记、重载失败（不是「被拒绝」）、展开改前改后、影响范围 ──
  // 前面 page2 / page3 用同一账号登录会按 MAX_SESSIONS_PER_ACCOUNT 挤掉本页会话；
  // 这里显式等待变更记录页标题与说明文案就绪，未就绪则重新登录并重试。
  let changesPageReady = false;
  let lastErr;
  for (let attempt = 1; attempt <= 3 && !changesPageReady; attempt++) {
    try {
      await page.goto(BASE + "/changes", { waitUntil: "networkidle" });
      await loginAdmin(page, { waitMs: 800 });
      await page.getByRole("heading", { name: "变更记录" }).waitFor({ state: "visible", timeout: 8000 });
      await page.getByText("审计行与数据在同一个事务里写").waitFor({ state: "visible", timeout: 8000 });
      changesPageReady = true;
    } catch (err) {
      lastErr = err;
      if (attempt < 3) await page.waitForTimeout(500);
    }
  }
  if (!changesPageReady) throw lastErr ?? new Error("变更记录页未就绪");
  await page.waitForTimeout(800);
  const main = await page.evaluate(() => document.querySelector("main")?.innerText ?? "");
  out.page = {
    hasConfigTag: /配置/.test(main),
    hasReloadTag: /重载/.test(main),
    failedSaysReloadFailed: /重载失败/.test(main),
    failedNeverSaysRejected: !main.split("\n").some((line) => /重载失败/.test(line) && /被拒绝/.test(line)),
    hasScope: /影响到 org-ext、org-int/.test(main),
    oldRowsSayNoDiff: /没有存改前改后/.test(main),
    oldRowsSayScopeUnknown: /影响范围未知/.test(main),
  };
  const configRowLocator = page.locator("tr", { hasText: first.applied.change_id }).filter({ hasText: "改前 → 改后" }).first();
  await configRowLocator.getByRole("button", { name: "改前 → 改后" }).click();
  await page.waitForTimeout(400);
  out.page.diffExpanded = /优先级\s+45\s+→\s+46/.test(await page.evaluate(() => document.querySelector("main")?.innerText ?? ""));
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m91-audit-1440.png") });
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  const drawer = page.locator('[role="dialog"]', { hasText: "Agent" });
  if (await drawer.count()) await drawer.getByRole("button", { name: "Close" }).first().click().catch(() => {});
  await page.waitForTimeout(600);
  out.overflow = await page.evaluate(() => {
    const m = document.querySelector("main");
    const table = document.querySelector("table")?.parentElement;
    return { scrollW: m?.scrollWidth, clientW: m?.clientWidth, body: document.body.scrollWidth, tableScrollW: table?.scrollWidth, tableClientW: table?.clientWidth };
  });
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m91-audit-1280.png") });

  // ── 6. 复原优先级（同样走真实流程） ──
  out.restored = (await apply([endpoint(45)], "审计补全校验：复原优先级")).applied?.exit_code === 0;
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  out.cleaned = seed("cleanup").cleaned;
  try {
    execFileSync("sqlite3", [REGISTRY, "DELETE FROM admin_changes WHERE change_id='legacy-row-for-check';"]);
  } catch {
    out.cleaned = false;
  }
  fs.rmSync(TMP, { recursive: true, force: true });
}

const same = (x, y) => JSON.stringify(x) === JSON.stringify(y);
const diffOf = (row) => row?.changes?.[0]?.diff ?? null;
const checks = {
  configRowHasCategory: out.configRow?.category === "config" && out.configRow?.result === "applied",
  configRowHasScope: same(out.configRow?.scope, ["org-ext", "org-int"]),
  configRowHasKeyChangesOnly: same(diffOf(out.configRow), { priority: [45, 46] }),
  configRowHasReasonAndSource: /改优先级/.test(out.configRow?.reason ?? "") && out.configRow?.source_ip === "127.0.0.1" && Boolean(out.actorAccountId) && out.configRow?.actor === out.actorAccountId,
  autoReloadIsAudited: out.autoReload?.category === "reload" && out.autoReload?.result === "applied" && /已加载 \d+ 个接入点/.test(out.autoReload?.detail ?? ""),
  manualReloadIsAudited: out.manualReload?.category === "reload" && /已加载/.test(out.manualReload?.detail ?? ""),
  unreachableReloadRecordedAsFailed: out.deadReload?.status === 502 && out.failedReload?.result === "failed" && out.failedReload?.category === "reload" && out.rowsAfterFailed === 1,
  brokenRegistryReloadDoesNotCrash: out.brokenReload?.status === 500 && out.brokenReload?.body?.error === "registry_reload_failed" && out.rowsAfterBroken === 0,
  pageShowsCategories: out.page.hasConfigTag && out.page.hasReloadTag,
  pageDistinguishesFailedFromRejected: out.page.failedSaysReloadFailed && out.page.failedNeverSaysRejected,
  pageShowsScope: out.page.hasScope,
  pageTellsOldRowsApart: out.page.oldRowsSayNoDiff && out.page.oldRowsSayScopeUnknown,
  pageExpandsDiff: out.page.diffExpanded === true,
  noOverflowAt1280: out.overflow.scrollW === out.overflow.clientW && out.overflow.body <= 1280 && out.overflow.tableScrollW <= out.overflow.tableClientW,
  priorityRestored: out.restored === true,
  seedsCleaned: out.cleaned === true,
};
console.log(JSON.stringify({ ...out, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
