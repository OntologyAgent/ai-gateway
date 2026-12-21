import { loginAdmin } from "./login-helper.mjs";
// M0.2：待重载页并排显示两份内容哈希——网关内存快照 vs 数据库当前登记。
// 覆盖：同步、行数不变的真实漂移（只有哈希行标黄）、重载后回到一致、
//       1280 关掉 Agent 抽屉后的并排布局、库探测失败、网关不可达。
import { chromium } from "playwright";
import { execFileSync, spawn } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const BIN = path.resolve(ROOT, "..", "gateway", "target", "debug", "ai-gateway-passthrough");
const BASE = process.env.AGW_ADMIN_BASE ?? "http://localhost:8788";
const DB = path.join(LOCAL, "db", "gw-reg.db");
const HEX64 = /^[0-9a-f]{64}$/;
const ADMIN = "m02-admin-placeholder";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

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
    return { count, hash, time, status: document.querySelector("main .glass b")?.innerText ?? null, banner: document.querySelector("main .glass")?.innerText ?? "" };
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
  await page.evaluate(() => fetch("/api/gateway/reload", { method: "POST" }));
  await openPending(page);
  out.synced = await readTable(page);
  const snapSynced = await api(page);
  out.syncedApi = { loaded: snapSynced.content_hash, stored: snapSynced.db_content_hash };

  // ── 2. 行数不变的真实漂移：只改一个已启用接入点的优先级 ──
  const togglePriority = () => {
    const now = execFileSync("sqlite3", [DB, "SELECT priority FROM endpoints WHERE id='ds-cn-7';"]).toString().trim();
    execFileSync("sqlite3", [DB, "UPDATE endpoints SET priority = " + (now === "55" ? 50 : 55) + " WHERE id='ds-cn-7';"]);
  };
  // ds-cn-7 是漂移校验公用的样本行，别的脚本跑完会把它删掉：这里自己补上，并让网关先加载它，之后的改动才算漂移。
  execFileSync("sqlite3", [DB, "INSERT OR IGNORE INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens) VALUES ('ds-cn-7','deepseek','deepseek-v4-pro','anthropic_messages','deepseek-v4-pro','https://api.deepseek.com','chat',50,1,NULL,NULL,NULL);"]);
  await page.evaluate(() => fetch("/api/gateway/reload", { method: "POST" }));
  await openPending(page);
  togglePriority();
  await openPending(page);
  out.drift = await readTable(page);
  const snapDrift = await api(page);
  out.driftApi = { loaded: snapDrift.content_hash, stored: snapDrift.db_content_hash, in_sync: snapDrift.in_sync };
  await page.screenshot({ path: "/tmp/m02-pending-drift-1440.png" });

  await page.getByRole("button", { name: "立即重载" }).click();
  await page.getByText("已同步", { exact: true }).waitFor({ timeout: 20000 });
  await page.waitForTimeout(800);
  out.afterReload = await readTable(page);

  // ── 3. 1280，关掉 Agent 抽屉：漂移与同步各看一次 ──
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  out.drawerClosed = await closeAgentDrawer(page);
  out.synced1280 = await readTable(page);
  await page.screenshot({ path: "/tmp/m02-pending-synced-1280.png" });

  togglePriority();
  await openPending(page); // 重新进入页面，抽屉回到默认展开
  out.drawerClosedAgain = await closeAgentDrawer(page);
  out.drift1280 = await readTable(page);
  out.overflow1280 = await page.evaluate(() => {
    const main = document.querySelector("main");
    return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
  });
  await page.screenshot({ path: "/tmp/m02-pending-drift-1280.png" });
  await page.getByRole("button", { name: "立即重载" }).click();
  await page.getByText("已同步", { exact: true }).waitFor({ timeout: 20000 });

  // ── 4. 库探测失败：临时网关指向登记库副本，再把表弄坏 ──
  const TMP_DB = "/tmp/m02-reg.db";
  execFileSync("rm", ["-f", TMP_DB]);
  execFileSync("sqlite3", [DB, ".backup " + TMP_DB]);
  start(BIN, [], {
    GATEWAY_LISTEN_ADDR: "127.0.0.1:18181",
    GATEWAY_TOKEN: "m02-client-placeholder",
    GATEWAY_ADMIN_TOKEN: ADMIN,
    GATEWAY_REGISTRY_SQLITE_PATH: TMP_DB,
    GATEWAY_UPSTREAM_BASE_URL: "https://api.deepseek.com",
    DEEPSEEK_API_KEY: "placeholder",
  });
  out.tempGatewayUp = await waitHealthy("http://127.0.0.1:18181");
  execFileSync("sqlite3", [TMP_DB, "DROP TABLE endpoints;"]);
  start(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", "8794"], {
    GATEWAY_BASE_URL: "http://127.0.0.1:18181",
    GATEWAY_ADMIN_TOKEN: ADMIN,
  });
  for (let i = 0; i < 30 && !(await fetch("http://localhost:8794/api/health").then((r) => r.ok).catch(() => false)); i++) await sleep(300);

  const page4 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page4, "http://localhost:8794", "/pending");
  await page4.getByText("库探测失败", { exact: true }).waitFor({ timeout: 15000 });
  await page4.waitForTimeout(500);
  out.probeFailed = await readTable(page4);
  out.probeFailedReloadDisabled = await page4.getByRole("button", { name: "立即重载" }).isDisabled();
  await page4.screenshot({ path: "/tmp/m02-pending-probe-failed.png" });

  // ── 5. 网关不可达 ──
  start(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", "8793"], {
    GATEWAY_BASE_URL: "http://127.0.0.1:9",
    GATEWAY_ADMIN_TOKEN: ADMIN,
  });
  for (let i = 0; i < 30 && !(await fetch("http://localhost:8793/api/health").then((r) => r.ok).catch(() => false)); i++) await sleep(300);
  const page5 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page5, "http://localhost:8793", "/pending");
  await page5.getByText("状态不可用", { exact: true }).waitFor({ timeout: 15000 });
  await page5.waitForTimeout(500);
  out.unreachable = await readTable(page5);
  await page5.screenshot({ path: "/tmp/m02-pending-unreachable.png" });
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  execFileSync("rm", ["-f", "/tmp/m02-reg.db"]);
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
  pageMatchesApi: s.hash[0].text === out.syncedApi.loaded && s.hash[1].text === out.syncedApi.stored,
  driftHashesDiffer: d.hash[0].text !== d.hash[1].text && out.driftApi.in_sync === false,
  driftHighlightsHashRowOnly: d.hash[0].warn && d.hash[1].warn && !d.count[0].warn && !d.count[1].warn && !d.time[0].warn,
  driftCountUnchanged: d.count[0].text === d.count[1].text,
  driftLoadedUnchanged: d.hash[0].text === s.hash[0].text,
  driftStoredMatchesApi: d.hash[1].text === out.driftApi.stored,
  driftStatus: d.status === "待重载" && s.status === "已同步",
  reloadResyncs: a.hash[0].text === a.hash[1].text && a.hash[1].text === d.hash[1].text,
  drawerClosedAt1280: out.drawerClosed === true && out.drawerClosedAgain === true,
  sideBySideFitsAt1280: [s13, d13].every((t) => [...t.hash, ...t.count].every((c) => c.fits)),
  driftAt1280HighlightsHashOnly: d13.hash[0].warn && d13.hash[1].warn && !d13.count[0].warn && d13.status === "待重载",
  syncedAt1280Equal: s13.hash[0].text === s13.hash[1].text && !s13.hash[0].warn,
  noOverflowAt1280: out.overflow1280.scrollW === out.overflow1280.clientW && out.overflow1280.body <= 1280,
  probeFailedReached: out.tempGatewayUp === true && out.probeFailed.status === "库探测失败",
  probeFailedCells: out.probeFailed.count[1].text === "探测失败" && out.probeFailed.hash[1].text === "探测失败",
  probeFailedHasReason: !!out.probeFailed.hash[1].title && /no such table|endpoint/i.test(out.probeFailed.hash[1].title),
  probeFailedReloadDisabled: out.probeFailedReloadDisabled === true,
  unreachableHonest: out.unreachable.status === "状态不可用" && /网关不可达/.test(out.unreachable.banner),
  unreachableCellsAreDashes: cellsOf(out.unreachable).every((t) => t === "—"),
};
console.log(JSON.stringify({ ...out, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
