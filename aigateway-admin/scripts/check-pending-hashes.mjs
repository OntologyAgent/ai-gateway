// M0.2：待重载页并排显示两份内容哈希——网关内存快照 vs 数据库当前登记。
// 覆盖：同步、行数不变的真实漂移（只有哈希行标黄）、新增启用接入点后条数行与指纹行都标黄、
//       加停用行仍是已同步、重载完成提示与加载时间更新、重载中按钮禁用、
//       重载失败保留旧快照并给出中文原因、失败提示随库内容变化消失、
//       1280 关掉 Agent 抽屉后的并排布局、库探测失败（中文原因）、网关不可达、管理接口未开启。
import path from "node:path";
import fs from "node:fs";
import { loginAdmin } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { allocatePort, onExit, validateBaseEnv } from "./regression-runtime.mjs";
import { clickConfirmReload, postConfirmInPage } from "./confirm-helper.mjs";
import { tempDir, unreachableUrl } from "./test-resources.mjs";

const TMP_ARTIFACTS = tempDir("agw-m02");

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const BIN = path.resolve(ROOT, "..", "gateway", "target", "debug", "ai-gateway-passthrough");
const { adminBase: BASE } = validateBaseEnv();
const DB = path.join(LOCAL, "db", "gw-reg.db");
const HEX64 = /^[0-9a-f]{64}$/;
const ADMIN = "m02-admin-placeholder";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const TMP = tempDir("agw-m02");
const TMP_DB = path.join(TMP, "m02-reg.db");
const PROBE_GW_PORT = await allocatePort();
const PROBE_API_PORT = await allocatePort();
const DOWN_API_PORT = await allocatePort();
const DISABLED_GW_PORT = await allocatePort();
const DISABLED_API_PORT = await allocatePort();

const readTable = (page) =>
  page.evaluate(() => {
    const card = [...document.querySelectorAll("main .glass")].find((el) => el.innerText.includes("数据库当前登记"));
    if (!card) return null;
    const rows = [...card.querySelectorAll(":scope > div.grid")].slice(1);
    const cells = (row) =>
      [...row.children].slice(1).map((c) => {
        const box = c.getBoundingClientRect();
        return {
          text: c.innerText.trim(),
          warn: c.className.includes("text-warn"),
          title: c.getAttribute("title"),
          fits: c.scrollWidth <= c.clientWidth + 1 && box.right <= window.innerWidth,
        };
      });
    const [count, hash, time] = rows.map(cells);
    const glasses = [...document.querySelectorAll("main .glass")];
    return { count, hash, time, status: document.querySelector("main .glass b")?.innerText ?? null, banner: glasses[0]?.innerText ?? "", notice: glasses[glasses.length - 1]?.innerText ?? "", fingerprintNote: card.querySelector("p")?.innerText.trim() ?? "" };
  });

const api = (page) => page.evaluate(() => fetch("/api/gateway/status").then((r) => r.json()));

async function login(page, base, route) {
  await page.goto(base + route, { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
}

async function openPending(page) {
  await login(page, BASE, "/pending");
  await page.getByText("内容哈希", { exact: true }).waitFor({ timeout: 15000 });
  await page.waitForTimeout(600);
}

/** <1440 时 Agent 面板是盖在右侧的抽屉，顶栏的开关被它自己挡住，只能用它自带的关闭按钮或 Esc。 */
async function closeAgentDrawer(page) {
  const drawer = page.locator('[role="dialog"]', { hasText: "Agent" });
  for (let i = 0; i < 6; i++) {
    if ((await drawer.count()) === 0) return true;
    const close = drawer.getByRole("button", { name: "Close" });
    if (await close.count()) await close.first().click().catch(() => {});
    else await page.keyboard.press("Escape");
    await page.waitForTimeout(500);
  }
  return (await drawer.count()) === 0;
}

async function waitHealthy(url) {
  for (let i = 0; i < 40; i++) {
    if (await fetch(url + "/healthz").then((r) => r.ok).catch(() => false)) return true;
    await sleep(250);
  }
  return false;
}

const children = [];
function start(cmd, args, env) {
  const child = spawn(cmd, args, { cwd: ROOT, stdio: "ignore", env: { ...process.env, ...env } });
  children.push(child);
  return child;
}

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();

  // ── 1. 同步 ──
  await login(page, BASE, "/pending");
  await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
  await openPending(page);
  out.synced = await readTable(page);
  const snapSynced = await api(page);
  out.syncedApi = { loaded: snapSynced.content_hash, stored: snapSynced.db_content_hash, changedCategories: snapSynced.changed_categories ?? null };

  // ── 2. 行数不变的真实漂移：只改一个已启用接入点的优先级 ──
  const togglePriority = () => {
    const now = execFileSync("sqlite3", [DB, "SELECT priority FROM endpoints WHERE id='ds-cn-7';"]).toString().trim();
    execFileSync("sqlite3", [DB, "UPDATE endpoints SET priority = " + (now === "55" ? 50 : 55) + " WHERE id='ds-cn-7';"]);
  };
  // ds-cn-7 是漂移校验公用的样本行，别的脚本跑完会把它删掉：这里自己补上，并让网关先加载它，之后的改动才算漂移。
  execFileSync("sqlite3", [DB, "INSERT OR IGNORE INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens) VALUES ('ds-cn-7','deepseek','deepseek-v4-pro','anthropic_messages','deepseek-v4-pro','https://api.deepseek.com','chat',50,1,NULL,NULL,NULL);"]);
  onExit(() => {
    try {
      execFileSync("sqlite3", [DB, "UPDATE endpoints SET priority=55, base_url='https://api.deepseek.com' WHERE id='ds-cn-7';"]);
    } catch {
      // 退出恢复失败不掩盖原本错误
    }
  });
  await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
  await openPending(page);
  togglePriority();
  await openPending(page);
  out.drift = await readTable(page);
  const snapDrift = await api(page);
  out.driftApi = { loaded: snapDrift.content_hash, stored: snapDrift.db_content_hash, in_sync: snapDrift.in_sync, loadedAt: snapDrift.loaded_at, changedCategories: snapDrift.changed_categories ?? null };
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m02-pending-drift-1440.png") });

  // AC-10：延迟重载接口的响应，期间按钮禁用、文字为「重载中…」；AC-4：loaded_at 是秒级，先等到下一秒。
  await sleep(1100);
  await page.route("**/api/gateway/reload", async (route) => {
    await sleep(900);
    await route.continue();
  });
  await page.getByRole("button", { name: "立即重载" }).click();
  await clickConfirmReload(page);
  // 确认卡弹窗打开期间页面主体被模态遮罩设为 aria-hidden，角色选择器找不到页内按钮，改按 DOM 文本定位待重载页按钮。
  const reloadingButton = page.locator("button", { hasText: "重载中…" });
  await reloadingButton.waitFor({ state: "visible", timeout: 3000 });
  out.inFlight = {
    disabled: await reloadingButton.isDisabled(),
    text: (await reloadingButton.innerText()).trim(),
  };
  await page.getByText("已同步", { exact: true }).waitFor({ timeout: 20000 });
  await page.getByText(/重载完成，网关已加载 \d+ 个接入点/).waitFor({ timeout: 10000 });
  await page.unroute("**/api/gateway/reload");
  await page.waitForTimeout(600);
  out.afterReload = await readTable(page);
  const snapAfterReload = await api(page);
  out.afterReloadApi = { loadedAt: snapAfterReload.loaded_at, changedCategories: snapAfterReload.changed_categories ?? null };

  // ── 2b. AC-2：新增一条启用接入点 → 条数行与指纹行都标黄 ──
  execFileSync("sqlite3", [DB, "INSERT OR REPLACE INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens) VALUES ('m02-count-extra','deepseek','deepseek-v4-pro','anthropic_messages','deepseek-v4-pro','https://api.deepseek.com','chat',49,1,NULL,NULL,NULL);"]);
  await openPending(page);
  out.enabledAdded = await readTable(page);
  execFileSync("sqlite3", [DB, "DELETE FROM endpoints WHERE id='m02-count-extra';"]);
  await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
  // ── AC-3：加一条停用行后仍是已同步 ──
  execFileSync("sqlite3", [DB, "INSERT OR REPLACE INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens) VALUES ('m02-disabled-row','deepseek','deepseek-v4-pro','anthropic_messages','deepseek-v4-pro','https://api.deepseek.com','chat',48,0,NULL,NULL,NULL);"]);
  await openPending(page);
  out.disabledAdded = await readTable(page);
  out.disabledAddedApi = { changedCategories: (await api(page)).changed_categories ?? null };
  execFileSync("sqlite3", [DB, "DELETE FROM endpoints WHERE id='m02-disabled-row';"]);

  // ── 3. 1280，关掉 Agent 抽屉：漂移与同步各看一次 ──
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  out.drawerClosed = await closeAgentDrawer(page);
  out.synced1280 = await readTable(page);
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m02-pending-synced-1280.png") });

  togglePriority();
  await openPending(page); // 重新进入页面，抽屉回到默认展开
  out.drawerClosedAgain = await closeAgentDrawer(page);
  out.drift1280 = await readTable(page);
  out.overflow1280 = await page.evaluate(() => {
    const main = document.querySelector("main");
    return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
  });
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m02-pending-drift-1280.png") });
  await page.getByRole("button", { name: "立即重载" }).click();
  await clickConfirmReload(page);
  await page.getByText("已同步", { exact: true }).waitFor({ timeout: 20000 });

  // ── 3b. AC-5 / AC-9：重载失败显示中文原因并保留旧快照；库内容变了失败提示消失 ──
  await page.setViewportSize({ width: 1440, height: 900 });
  await openPending(page);
  await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
  const origPriority = execFileSync("sqlite3", [DB, "SELECT priority FROM endpoints WHERE id='ds-cn-7';"]).toString().trim();
  const origBase = execFileSync("sqlite3", [DB, "SELECT base_url FROM endpoints WHERE id='ds-cn-7';"]).toString().trim();
  execFileSync("sqlite3", [DB, "UPDATE endpoints SET base_url='http://example.com/v1' WHERE id='ds-cn-7';"]);
  await openPending(page);
  const failedBefore = await readTable(page);
  const failedBeforeApi = await api(page);
  await page.getByRole("button", { name: "立即重载" }).click();
  await clickConfirmReload(page);
  await page.getByText(/重载失败：.*接入点 ds-cn-7.*https/).waitFor({ timeout: 15000 });
  // 失败结果留在共享确认卡内：先取消关闭确认卡，再读页面并点「重新采样」
  await page.getByRole("dialog").getByRole("button", { name: "取消", exact: true }).click();
  await page.waitForTimeout(600);
  out.failedReload = await readTable(page);
  const failedAfterApi = await api(page);
  out.failedReloadApi = {
    beforeLoaded: failedBeforeApi.content_hash,
    afterLoaded: failedAfterApi.content_hash,
    afterDb: failedAfterApi.db_content_hash,
  };
  out.failedReload.hashBefore = failedBefore.hash[0].text;
  // 库里又改了一处（仍在待重载）：旧的失败提示不再出现
  execFileSync("sqlite3", [DB, "UPDATE endpoints SET priority=" + (Number(origPriority) + 1) + " WHERE id='ds-cn-7';"]);
  await page.getByRole("button", { name: "重新采样" }).click();
  await page.waitForTimeout(900);
  out.failedNoticeCleared = await readTable(page);
  // 变更记录最新一行显示重载失败与这句中文原因
  await page.goto(BASE + "/changes", { waitUntil: "networkidle" });
  await page.waitForTimeout(800);
  out.failedChangesLatest = await page.locator("tbody tr").first().innerText().catch(() => "");
  // 恢复样本行并重载，回到一致
  execFileSync("sqlite3", [DB, "UPDATE endpoints SET base_url='" + origBase + "', priority=" + origPriority + " WHERE id='ds-cn-7';"]);
  await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");

  // ── 4. 库探测失败：临时网关指向登记库副本，再把表弄坏 ──
  execFileSync("rm", ["-f", TMP_DB]);
  execFileSync("sqlite3", [DB, ".backup " + TMP_DB]);
  start(BIN, [], {
    GATEWAY_LISTEN_ADDR: "127.0.0.1:" + PROBE_GW_PORT,
    GATEWAY_TOKEN: "m02-client-placeholder",
    GATEWAY_ADMIN_TOKEN: ADMIN,
    GATEWAY_REGISTRY_SQLITE_PATH: TMP_DB,
    GATEWAY_UPSTREAM_BASE_URL: "https://api.deepseek.com",
    DEEPSEEK_API_KEY: "placeholder",
  });
  out.tempGatewayUp = await waitHealthy("http://127.0.0.1:" + PROBE_GW_PORT);
  execFileSync("sqlite3", [TMP_DB, "DROP TABLE endpoints;"]);
  start(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", String(PROBE_API_PORT)], {
    GATEWAY_BASE_URL: "http://127.0.0.1:" + PROBE_GW_PORT,
    GATEWAY_ADMIN_TOKEN: ADMIN,
  });
  for (let i = 0; i < 30 && !(await fetch("http://localhost:" + PROBE_API_PORT + "/api/health").then((r) => r.ok).catch(() => false)); i++) await sleep(300);

  const page4 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page4, "http://localhost:" + PROBE_API_PORT, "/pending");
  await page4.getByText("库探测失败", { exact: true }).waitFor({ timeout: 15000 });
  await page4.waitForTimeout(500);
  out.probeFailed = await readTable(page4);
  out.probeFailedReloadDisabled = await page4.getByRole("button", { name: "立即重载" }).isDisabled();
  await page4.screenshot({ path: path.join(TMP_ARTIFACTS, "m02-pending-probe-failed.png") });

  // ── 5. 网关不可达 ──
  start(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", String(DOWN_API_PORT)], {
    GATEWAY_BASE_URL: unreachableUrl(),
    GATEWAY_ADMIN_TOKEN: ADMIN,
  });
  for (let i = 0; i < 30 && !(await fetch("http://localhost:" + DOWN_API_PORT + "/api/health").then((r) => r.ok).catch(() => false)); i++) await sleep(300);
  const page5 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page5, "http://localhost:" + DOWN_API_PORT, "/pending");
  await page5.getByText("状态不可用", { exact: true }).waitFor({ timeout: 15000 });
  await page5.waitForTimeout(500);
  out.unreachable = await readTable(page5);
  out.unreachableUrl = page5.url();
  await page5.screenshot({ path: path.join(TMP_ARTIFACTS, "m02-pending-unreachable.png") });

  // ── 5b. 管理接口未开启：网关没配管理令牌 ──
  start(BIN, [], {
    GATEWAY_LISTEN_ADDR: "127.0.0.1:" + DISABLED_GW_PORT,
    GATEWAY_TOKEN: "m02-client-placeholder",
    GATEWAY_REGISTRY_SQLITE_PATH: DB,
    GATEWAY_UPSTREAM_BASE_URL: "https://api.deepseek.com",
    DEEPSEEK_API_KEY: "placeholder",
  });
  out.disabledGatewayUp = await waitHealthy("http://127.0.0.1:" + DISABLED_GW_PORT);
  start(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", String(DISABLED_API_PORT)], {
    GATEWAY_BASE_URL: "http://127.0.0.1:" + DISABLED_GW_PORT,
    GATEWAY_ADMIN_TOKEN: ADMIN,
  });
  for (let i = 0; i < 30 && !(await fetch("http://localhost:" + DISABLED_API_PORT + "/api/health").then((r) => r.ok).catch(() => false)); i++) await sleep(300);
  const page5b = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page5b, "http://localhost:" + DISABLED_API_PORT, "/pending");
  await page5b.getByText("状态不可用", { exact: true }).waitFor({ timeout: 15000 });
  await page5b.waitForTimeout(500);
  out.disabled = await readTable(page5b);
  out.disabledUrl = page5b.url();
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  fs.rmSync(TMP, { recursive: true, force: true });
}

const s = out.synced;
const d = out.drift;
const a = out.afterReload;
const s13 = out.synced1280;
const d13 = out.drift1280;
const cellsOf = (t) => [...t.count, ...t.hash, ...t.time].map((c) => c.text);
const checks = {
  syncedShowsBothHashes: s.hash[0].text === s.hash[1].text && HEX64.test(s.hash[0].text),
  syncedNotHighlighted: !s.hash[0].warn && !s.count[0].warn,
  syncedCountEqual: s.count[0].text === s.count[1].text && s.count[0].text !== "" && s.count[0].text !== "—",
  syncedTimesPresent: /^加载于 /.test(s.time[0].text) && /^采样于 /.test(s.time[1].text) && !/—$/.test(s.time[0].text),
  pageMatchesApi: s.hash[0].text === out.syncedApi.loaded && s.hash[1].text === out.syncedApi.stored,
  syncedCategoriesEmpty: Array.isArray(out.syncedApi.changedCategories) && out.syncedApi.changedCategories.length === 0,
  fingerprintDescriptionUpdated: /指纹覆盖启用的接入点与接入方（含凭证来源）、模型组属性与可见性、配额策略、选路策略、超时重试设置、熔断阈值和统计时区；停用的接入点、非对话模型和不影响网关生效结果的展示字段不计入。/.test(s.fingerprintNote) && !/只覆盖真正参与选路的行/.test(s.fingerprintNote),
  driftHashesDiffer: d.hash[0].text !== d.hash[1].text && out.driftApi.in_sync === false,
  driftHighlightsHashRowOnly: d.hash[0].warn && d.hash[1].warn && !d.count[0].warn && !d.count[1].warn && !d.time[0].warn,
  driftCountUnchanged: d.count[0].text === d.count[1].text,
  driftLoadedUnchanged: d.hash[0].text === s.hash[0].text,
  driftStoredMatchesApi: d.hash[1].text === out.driftApi.stored,
  driftStatus: d.status === "待重载" && s.status === "已同步",
  driftCategoriesEndpoints: Array.isArray(out.driftApi.changedCategories) && out.driftApi.changedCategories.join(",") === "endpoints",
  driftReasonSentence: /库里的「接入点或接入方（含凭证来源）」有改动，网关还在用启动或上次重载时读进来的快照/.test(d.banner + "\n" + d.notice),
  enabledAddedHighlightsCountAndHash: out.enabledAdded.status === "待重载" && out.enabledAdded.count[0].warn && out.enabledAdded.count[1].warn && out.enabledAdded.hash[0].warn && out.enabledAdded.hash[1].warn,
  enabledAddedCountDiffers: out.enabledAdded.count[0].text !== out.enabledAdded.count[1].text,
  disabledAddedStaysSynced: out.disabledAdded.status === "已同步" && !out.disabledAdded.hash[0].warn && Array.isArray(out.disabledAddedApi.changedCategories) && out.disabledAddedApi.changedCategories.length === 0,
  reloadButtonDisabledInFlight: out.inFlight.disabled === true && /重载中/.test(out.inFlight.text),
  reloadResyncs: a.hash[0].text === a.hash[1].text && a.hash[1].text === d.hash[1].text,
  reloadCategoriesEmpty: Array.isArray(out.afterReloadApi.changedCategories) && out.afterReloadApi.changedCategories.length === 0,
  reloadDoneNotice: /重载完成，网关已加载 \d+ 个接入点/.test(a.notice) && a.status === "已同步",
  reloadLoadedAtUpdated: !!out.afterReloadApi.loadedAt && out.afterReloadApi.loadedAt !== out.driftApi.loadedAt && /^加载于 /.test(a.time[0].text) && a.time[0].text !== d.time[0].text,
  failedReloadShowsReason: /重载失败：.*接入点 ds-cn-7.*https/.test(out.failedReload.notice) && /网关仍在用旧快照/.test(out.failedReload.notice),
  failedReloadKeepsOldSnapshot: out.failedReload.hash[0].text === out.failedReload.hashBefore && out.failedReloadApi.afterLoaded === out.failedReloadApi.beforeLoaded && out.failedReload.status === "待重载",
  failedReloadChangesRow: /重载失败/.test(out.failedChangesLatest) && /接入点 ds-cn-7/.test(out.failedChangesLatest) && /https/.test(out.failedChangesLatest),
  failedNoticeClearedWhenDbChanges: !/重载失败：/.test(out.failedNoticeCleared.notice) && out.failedNoticeCleared.status === "待重载",
  drawerClosedAt1280: out.drawerClosed === true && out.drawerClosedAgain === true,
  sideBySideFitsAt1280: [s13, d13].every((t) => [...t.hash, ...t.count].every((c) => c.fits)),
  driftAt1280HighlightsHashOnly: d13.hash[0].warn && d13.hash[1].warn && !d13.count[0].warn && d13.status === "待重载",
  syncedAt1280Equal: s13.hash[0].text === s13.hash[1].text && !s13.hash[0].warn,
  noOverflowAt1280: out.overflow1280.scrollW === out.overflow1280.clientW && out.overflow1280.body <= 1280,
  probeFailedReached: out.tempGatewayUp === true && out.probeFailed.status === "库探测失败",
  probeFailedCells: out.probeFailed.count[1].text === "探测失败" && out.probeFailed.hash[1].text === "探测失败",
  probeFailedHasReason: !!out.probeFailed.hash[1].title && /登记库/.test(out.probeFailed.hash[1].title) && /endpoints|表|列/.test(out.probeFailed.hash[1].title) && !/GATEWAY_REGISTRY_SQLITE_PATH/.test(out.probeFailed.hash[1].title),
  probeFailedStatusReasonChinese: /登记库/.test(out.probeFailed.banner) && !/GATEWAY_REGISTRY_SQLITE_PATH/.test(out.probeFailed.banner),
  probeFailedReloadDisabled: out.probeFailedReloadDisabled === true,
  unreachableHonest: out.unreachable.status === "状态不可用" && /网关不可达/.test(out.unreachable.banner),
  unreachableCellsAreDashes: cellsOf(out.unreachable).every((t) => t === "—"),
  unreachableStaysOnPending: out.unreachableUrl.endsWith("/pending"),
  disabledHonest: out.disabledGatewayUp === true && out.disabled.status === "状态不可用" && /管理接口未开启|管理接口没开/.test(out.disabled.banner + out.disabled.notice),
  disabledCellsAreDashes: cellsOf(out.disabled).every((t) => t === "—"),
  disabledStaysOnPending: out.disabledUrl.endsWith("/pending"),
};
console.log(JSON.stringify({ ...out, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
