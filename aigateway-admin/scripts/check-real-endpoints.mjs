import { loginAdmin } from "./login-helper.mjs";
import { chromium } from "playwright";
import fs from "node:fs";
import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { clickConfirmReload } from "./confirm-helper.mjs";
import { tempDir } from "./test-resources.mjs";
const TMP_ARTIFACTS = tempDir("agw-real-endpoints");
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const DB = path.join(LOCAL, "db", "gw-reg.db");
// 制造真实漂移：在 50 / 55 之间来回切，保证每次跑都有 diff（否则快照和库一致，永远看不到重载按钮）
const now = execFileSync("sqlite3", [DB, "SELECT priority FROM endpoints WHERE id='ds-cn-7';"]).toString().trim();
const next = now === "55" ? 50 : 55;
execFileSync("sqlite3", [DB, "DELETE FROM endpoints WHERE id='ds-cn-7';"]);
execFileSync("sqlite3", [DB, `INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens) VALUES ('ds-cn-7','deepseek','deepseek-v4-pro','anthropic_messages','deepseek-v4-pro','https://api.deepseek.com','chat',${next},1,NULL,NULL,NULL);`]);

const browser = await chromium.launch({ channel: "chrome" });
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();
const snap = () => page.evaluate(() => ({
  kpi: [...document.querySelectorAll("section")][0]?.innerText.replace(/\n+/g, " / "),
  panel: document.querySelector('[data-slot="sidebar-footer"]')?.innerText.replace(/\n+/g, " | "),
}));

await page.goto((process.env.AGW_ADMIN_BASE ?? "http://localhost:8788") + "/upstreams", { waitUntil: "networkidle" });
await loginAdmin(page, { waitMs: 1600 });
const drifted = await snap();
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "real-endpoints-drifted.png") });

await page.getByRole("button", { name: /^重载$/ }).click();
await clickConfirmReload(page);
await page.locator('[data-slot="sidebar-footer"] b', { hasText: "在线" }).waitFor({ timeout: 20000 });
await page.waitForTimeout(500);
const after = await snap();
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "real-endpoints-reloaded.png") });
console.log(JSON.stringify({ drifted, after }));
await browser.close();
