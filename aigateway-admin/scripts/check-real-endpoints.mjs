import { loginAdmin } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { onExit, tmpFile, validateBaseEnv } from "./regression-runtime.mjs";
const { adminBase: ADMIN_BASE } = validateBaseEnv();
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const DB = path.join(LOCAL, "db", "gw-reg.db");
// 制造真实漂移：用自己命名的临时行（不改共享种子 ds-cn-7），退出时删除并让网关重载。
const DRIFT_ID = "real-endpoints-drift-1";
execFileSync("sqlite3", [DB, "DELETE FROM endpoints WHERE id='" + DRIFT_ID + "';"]);
execFileSync("sqlite3", [DB, `INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens) VALUES ('${DRIFT_ID}','deepseek','deepseek-v4-pro','anthropic_messages','deepseek-v4-pro','https://api.deepseek.com','chat',50,1,NULL,NULL,NULL);`]);
onExit(() => {
  try {
    execFileSync("sqlite3", [DB, "DELETE FROM endpoints WHERE id='" + DRIFT_ID + "';"]);
  } catch {
    // 退出清理失败不掩盖原本错误
  }
});

const browser = await chromium.launch({ channel: "chrome" });
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();
const snap = () => page.evaluate(() => ({
  kpi: [...document.querySelectorAll("section")][0]?.innerText.replace(/\n+/g, " / "),
  panel: document.querySelector('[data-slot="sidebar-footer"]')?.innerText.replace(/\n+/g, " | "),
}));

await page.goto(ADMIN_BASE + "/upstreams", { waitUntil: "networkidle" });
await loginAdmin(page, { waitMs: 1600 });
const drifted = await snap();
await page.screenshot({ path: tmpFile("real-endpoints-drifted.png") });

await page.getByRole("button", { name: /^重载$/ }).click();
await page.waitForTimeout(2000);
const after = await snap();
await page.screenshot({ path: tmpFile("real-endpoints-reloaded.png") });
console.log(JSON.stringify({ drifted, after }));
await page.evaluate(() => fetch("/api/gateway/reload", { method: "POST" }).catch(() => {}));
execFileSync("sqlite3", [DB, "DELETE FROM endpoints WHERE id='" + DRIFT_ID + "';"]);
await browser.close();
