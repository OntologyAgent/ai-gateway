// M3.1 查看模型组选路顺序：页面展示的必须是网关**已加载**的顺序。
// 制造一次真实的「库改了、没重载」：表里的行序跟着库变，「网关实际尝试顺序」必须不变并带警示；
// 重载之后才跟着变。另验一个库里新增、网关还没加载的模型组。
import path from "node:path";
import { loginAdmin } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { allocatePort, onExit, validateBaseEnv } from "./regression-runtime.mjs";
import { postConfirmInPage } from "./confirm-helper.mjs";
import { tempDir, unreachableUrl } from "./test-resources.mjs";

const TMP_ARTIFACTS = tempDir("agw-m31");

const { adminBase: BASE } = validateBaseEnv();
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const DB = path.join(LOCAL, "db", "gw-reg.db");
const MODEL = "deepseek-v4-pro";
const A = "ds-form-1";
const B = "ds-form-e2e";
const PA = 45;
const PB = 44;
const GHOST = "ghost-route-1";
const GHOST_MODEL = "ghost-route-model";

const sql = (statement) => execFileSync("sqlite3", [DB, statement]).toString().trim();
const dbOrder = (model) =>
  sql("select id from endpoints where model_name='" + model + "' and enabled=1 order by priority desc, id asc;").split("\n").filter(Boolean);
const setPriority = (id, priority) => sql("update endpoints set priority = " + priority + " where id = '" + id + "';");

const children = [];
const DEAD_API_PORT = await allocatePort();

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
let page;
const restore = () => {
  try {
    setPriority(A, PA);
    setPriority(B, PB);
    sql("delete from endpoints where id = '" + GHOST + "';");
  } catch {}
};
onExit(restore);
try {
  restore();
  page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  const reloadGateway = () => postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload").then((r) => r.status);
  const open = async () => {
    await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
    await page.getByText("网关实际尝试顺序").first().waitFor({ timeout: 15000 });
    // 设计 4.5 起模型组默认折叠：读行之前先全部展开
    const expand = page.getByRole("button", { name: "全部展开" });
    if (await expand.count()) {
      await expand.first().click();
      await page.waitForTimeout(400);
    }
    await page.waitForTimeout(500);
  };
  // 读了某个模型组的：表头里的「实际尝试顺序」、表里的行序、表头整行文字
  const readGroup = (model) =>
    page.evaluate((model) => {
      let inGroup = false;
      const chips = [];
      const table = [];
      let note = "";
      for (const row of document.querySelectorAll("tbody tr")) {
        if (row.innerText.includes("客户端模型")) {
          if (inGroup) break;
          inGroup = row.querySelector("b.font-mono")?.innerText.trim() === model;
          if (inGroup) {
            note = row.innerText;
            chips.push(...[...row.querySelectorAll("[data-slot='route-chip']")].map((span) => span.innerText.replace(/^\d+\s*/, "").trim()));
          }
          continue;
        }
        if (inGroup) {
          // 表里连停用的接入点也列（带「已停用」标记）；选路表里只有启用的，比对时只看启用的行
          if (!row.innerText.includes("已停用")) {
            // 行里的线路 id 用 data-slot 标出来（设计 4.5 改了列的排布，别再靠标签名找）
            const id = row.querySelector("[data-slot='endpoint-id']")?.innerText.trim();
            if (id) table.push(id);
          }
        }
      }
      return { chips, table, note };
    }, model);
  const api = (model) =>
    page.evaluate((model) => fetch("/api/gateway/routes?model=" + encodeURIComponent(model)).then(async (r) => ({ status: r.status, body: await r.json() })), model);
  const apiIds = (response) => (response.body.groups ?? []).flatMap((group) => group.endpoints.map((entry) => entry.id));

  // ── 1. 同步时：页面 = 接口 = 库 ──
  out.reloadToSync = await reloadGateway();
  await open();
  out.synced = await readGroup(MODEL);
  out.syncedApi = apiIds(await api(MODEL));
  out.syncedDb = dbOrder(MODEL);

  // ── 2. 库改了、没重载：行序跟着库变，「实际尝试顺序」不变并带警示 ──
  setPriority(A, PB);
  setPriority(B, PA);
  await open();
  out.drift = await readGroup(MODEL);
  out.driftApi = apiIds(await api(MODEL));
  out.driftDb = dbOrder(MODEL);

  // ── 3. 重载之后：「实际尝试顺序」才跟着变 ──
  out.reloadAfterDrift = await reloadGateway();
  await open();
  out.afterReload = await readGroup(MODEL);
  await page.locator("tr", { hasText: "网关实际尝试顺序" }).filter({ hasText: MODEL }).first().scrollIntoViewIfNeeded();
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m31-routes-1440.png") });

  // ── 4. 复原 ──
  setPriority(A, PA);
  setPriority(B, PB);
  out.reloadRestore = await reloadGateway();
  await open();
  out.restored = await readGroup(MODEL);

  // ── 4b. 界面上的上移/下移（设计 4.5）：一次一份变更，落库即重载 ──
  const applyMove = async (label) => {
    await page.getByRole("button", { name: label }).click();
    await page.getByText("确认并应用").waitFor({ timeout: 20000 });
    await page.waitForTimeout(300);
    await page.getByRole("button", { name: "确认并应用" }).click();
    await page.getByText(/已落库/).waitFor({ timeout: 30000 });
    await page.waitForTimeout(500);
    await page.getByRole("button", { name: "完成" }).first().click();
    await page.waitForTimeout(800);
  };
  // A = ds-form-1（45）、B = ds-form-e2e（44）：点 B 的上移应当越过 A
  await applyMove("上移 " + B);
  out.movedUpDb = dbOrder(MODEL);
  await reloadGateway();
  await open();
  out.movedUpPage = (await readGroup(MODEL)).chips;
  await applyMove("下移 " + B);
  out.movedBackDb = dbOrder(MODEL);

  // ── 5. 库里新增一个模型组、网关还没加载 ──
  sql("insert into endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) values ('" + GHOST + "','deepseek','" + GHOST_MODEL + "','anthropic_messages','ghost-model','https://api.deepseek.com','chat',1,1);");
  await open();
  out.ghostBefore = await readGroup(GHOST_MODEL);
  out.ghostApiBefore = (await api(GHOST_MODEL)).status;
  out.reloadGhost = await reloadGateway();
  await open();
  out.ghostAfter = await readGroup(GHOST_MODEL);

  // ── 6. 接口：非法模型名 → 422 ──
  out.invalid = await page.evaluate(() => fetch("/api/gateway/routes?model=bad%20name").then((r) => r.status));

  // ── 7. 1280，关掉抽屉 ──
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  const drawer = page.locator('[role="dialog"]', { hasText: "Agent" });
  if (await drawer.count()) await drawer.getByRole("button", { name: "Close" }).first().click().catch(() => {});
  await page.waitForTimeout(600);
  out.overflow = await page.evaluate(() => {
    const main = document.querySelector("main");
    return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
  });
  // 顺序卡片要量在它自己的容器上：不撑出表头单元格，也不撑出卡片
  out.headerFits = await page.evaluate((model) => {
    for (const row of document.querySelectorAll("tbody tr")) {
      if (!row.innerText.includes("客户端模型") || row.querySelector("b.font-mono")?.innerText.trim() !== model) continue;
      const cell = row.querySelector("td");
      const chips = [...row.querySelectorAll("div")].find((div) => div.className.includes("flex-wrap"));
      const card = row.closest(".glass");
      if (!cell || !chips || !card) return null;
      const chipLines = Math.round(chips.getBoundingClientRect().height / 18);
      return {
        cellFits: cell.scrollWidth <= cell.clientWidth + 1,
        chipsFit: chips.scrollWidth <= chips.clientWidth + 1,
        insideCard: chips.getBoundingClientRect().right <= card.getBoundingClientRect().right + 1,
        chipLines,
      };
    }
    return null;
  }, MODEL);
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m31-routes-1280.png") });

  // ── 8. 网关不可达：这一行要说确认不了，而不是编一个顺序 ──
  const dead = spawn(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", String(DEAD_API_PORT)], {
    cwd: ROOT,
    stdio: "ignore",
    env: {
      ...process.env,
      GATEWAY_BASE_URL: unreachableUrl(),
      GATEWAY_ADMIN_TOKEN: "placeholder-for-unreachable-check",
      GATEWAY_REGISTRY_SQLITE_PATH: DB,
    },
  });
  children.push(dead);
  for (let i = 0; i < 40 && !(await fetch("http://localhost:" + DEAD_API_PORT + "/api/health").then((r) => r.ok).catch(() => false)); i++) {
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
  const page2 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page2.goto("http://localhost:" + DEAD_API_PORT + "/upstreams", { waitUntil: "networkidle" });
  await loginAdmin(page2, { waitMs: 1200 });
  await page2.getByText("网关不可达，实际的尝试顺序暂时确认不了").first().waitFor({ timeout: 15000 });
  out.unreachable = await page2.evaluate(() => ({
    note: document.body.innerText.match(/网关不可达，实际的尝试顺序暂时确认不了/g)?.length ?? 0,
    chips: document.querySelectorAll("tbody tr [data-slot='route-chip']").length,
  }));
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  restore();
}
out.dbAfterCleanup = { a: sql("select priority from endpoints where id='" + A + "';"), b: sql("select priority from endpoints where id='" + B + "';"), ghost: sql("select count(*) from endpoints where id='" + GHOST + "';") };

const same = (x, y) => JSON.stringify(x) === JSON.stringify(y);
const position = (list, id) => list.indexOf(id);
const checks = {
  syncedPageEqualsApiEqualsDb: same(out.synced.chips, out.syncedApi) && same(out.synced.chips, out.syncedDb) && same(out.synced.table, out.syncedDb),
  driftKeepsLoadedOrder: same(out.drift.chips, out.syncedApi) && same(out.driftApi, out.syncedApi),
  driftReordersTableRows: position(out.drift.table, B) < position(out.drift.table, A) && same(out.drift.table, out.driftDb),
  driftShowsWarning: /库已改、网关未重载/.test(out.drift.note),
  reloadUpdatesOrder: position(out.afterReload.chips, B) < position(out.afterReload.chips, A) && same(out.afterReload.chips, out.driftDb),
  restoredToOriginal: same(out.restored.chips, out.syncedApi),
  uiMoveUpWorks:
    position(out.movedUpDb ?? [], B) >= 0 && position(out.movedUpDb ?? [], B) < position(out.movedUpDb ?? [], A) &&
    position(out.movedUpPage ?? [], B) < position(out.movedUpPage ?? [], A),
  uiMoveRestored: same(out.movedBackDb ?? [], out.syncedDb ?? []),
  unloadedGroupSaysSo: out.ghostBefore.chips.length === 0 && /网关还没加载这个模型/.test(out.ghostBefore.note),
  unloadedGroupIs404: out.ghostApiBefore === 404,
  loadedAfterReload: same(out.ghostAfter.chips, [GHOST]),
  invalidModelIs422: out.invalid === 422,
  noOverflowAt1280: out.overflow.scrollW === out.overflow.clientW && out.overflow.body <= 1280,
  headerChipsFitAt1280: !!out.headerFits && out.headerFits.cellFits && out.headerFits.chipsFit && out.headerFits.insideCard,
  unreachableSaysSo: out.unreachable?.note > 0 && out.unreachable?.chips === 0,
  dbRestored: out.dbAfterCleanup.a === String(PA) && out.dbAfterCleanup.b === String(PB) && out.dbAfterCleanup.ghost === "0",
};
console.log(JSON.stringify({ ...out, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
