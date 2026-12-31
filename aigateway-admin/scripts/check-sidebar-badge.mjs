import path from "node:path";
import { loginAdmin } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { onExit, validateBaseEnv } from "./regression-runtime.mjs";
import { postConfirmInPage } from "./confirm-helper.mjs";
import { tempDir } from "./test-resources.mjs";

const TMP_ARTIFACTS = tempDir("agw-badge");

const { adminBase: BASE } = validateBaseEnv();
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const DB = path.join(LOCAL, "db", "gw-reg.db");
const EP = "ds-form-e2e";

// 夹具：确保这个接入点是启用状态，且库与网关一致；退出时（含失败/中断）恢复启用。
execFileSync("sqlite3", [DB, "UPDATE endpoints SET enabled = 1 WHERE id = '" + EP + "';"]);
onExit(() => {
  try {
    execFileSync("sqlite3", [DB, "UPDATE endpoints SET enabled = 1 WHERE id = '" + EP + "';"]);
  } catch {
    // 退出恢复失败不掩盖原本错误
  }
});

const browser = await chromium.launch({ channel: "chrome" });
const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();

await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
await loginAdmin(page, { waitMs: 1500 });
await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
await page.reload({ waitUntil: "networkidle" });
await page.waitForTimeout(1200);

const badge = page.locator('li:has(a[href="/upstreams"]) [data-slot="sidebar-menu-badge"]');
const read = async () => ({
  text: (await badge.count()) ? (await badge.innerText()).trim() : null,
  title: (await badge.count()) ? await badge.getAttribute("title") : null,
});

const out = {};
out.before = await read();
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "badge-before.png") });

async function toggleTo(actionName) {
  // 模型组默认折叠（设计 4.5）：行操作前先全部展开（已展开时没有这个按钮，直接跳过）
  const expand = page.getByRole("button", { name: "全部展开" });
  for (let i = 0; i < 24; i++) {
    if ((await expand.count()) > 0) break;
    await page.waitForTimeout(250);
  }
  if ((await expand.count()) > 0) {
    await expand.first().click();
    await page.waitForTimeout(400);
  }
  await page.locator("tr", { hasText: EP }).getByRole("button", { name: actionName }).click();
  await page.getByText("确认并应用").waitFor({ timeout: 20000 });
  await page.waitForTimeout(300);
  await page.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText(/^已落库 · 变更号/).waitFor({ timeout: 25000 });
  await page.getByRole("button", { name: "完成" }).click();
  await page.waitForTimeout(1500);
}

// 停用 → 徽标应当立刻变，且不刷新页面
await toggleTo("停用");
out.afterDisable = await read();
out.kpiAfterDisable = await page.evaluate(() => document.querySelector("section")?.innerText.replace(/\n+/g, " / "));
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "badge-disabled.png") });

// 再启用
await toggleTo("启用");
out.afterEnable = await read();
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "badge-enabled.png") });

console.log(JSON.stringify(out, null, 2));
await browser.close();
