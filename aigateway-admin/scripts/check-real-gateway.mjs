import { loginAdmin } from "./login-helper.mjs";
import { chromium } from "playwright";
import fs from "node:fs";
import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { clickConfirmReload, postConfirmInPage } from "./confirm-helper.mjs";
import { tempDir } from "./test-resources.mjs";
const TMP_ARTIFACTS = tempDir("agw-real-gw");

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const DB = path.join(LOCAL, "db", "gw-reg.db");
const browser = await chromium.launch({ channel: "chrome" });
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();

const panel = () => page.evaluate(() => {
  const f = document.querySelector('[data-slot="sidebar-footer"]');
  return f ? f.innerText.replace(/\n+/g, " | ") : "（未登录）";
});

await page.goto((process.env.AGW_ADMIN_BASE ?? "http://localhost:8788") + "/upstreams", { waitUntil: "networkidle" });
await loginAdmin(page, { waitMs: 1200 });
// ds-cn-4 是这支脚本自己造的漂移样本。建库脚本种过一行一模一样的，库里已经有了，「直接插一行」就不算变化：
// 先删掉它并让网关重新加载，回到「库里没有、网关也没加载」的干净状态。
execFileSync("sqlite3", [DB, "DELETE FROM endpoints WHERE id='ds-cn-4';"]);
await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
await page.reload({ waitUntil: "networkidle" });
await page.waitForTimeout(800);
const synced = await panel();
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "real-gw-synced.png") });

execFileSync("sqlite3", [DB, "INSERT OR REPLACE INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens) VALUES ('ds-cn-4','deepseek','deepseek-v4-pro','anthropic_messages','deepseek-v4-pro','https://api.deepseek.com','chat',70,1,NULL,NULL,NULL);"]);
await page.reload({ waitUntil: "networkidle" });
await page.waitForTimeout(1000);
const drifted = await panel();
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "real-gw-drifted.png") });

await page.getByRole("button", { name: /^重载$/ }).click();
await clickConfirmReload(page);
await page.locator('[data-slot="sidebar-footer"] b', { hasText: "在线" }).waitFor({ timeout: 20000 });
await page.waitForTimeout(500);
const reloaded = await panel();
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "real-gw-reloaded.png") });

console.log(JSON.stringify({ synced, drifted, reloaded }));
await browser.close();
