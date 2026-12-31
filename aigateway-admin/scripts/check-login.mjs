import assert from "node:assert/strict";
import { chromium } from "./browser-runtime.mjs";
import { loginAdmin } from "./login-helper.mjs";
import { tmpFile, validateBaseEnv } from "./regression-runtime.mjs";
const { adminBase: ADMIN_BASE } = validateBaseEnv();
const browser = await chromium.launch({ channel: "chrome" });
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();

await page.goto(ADMIN_BASE + "/upstreams", { waitUntil: "networkidle" });
await page.waitForTimeout(500);
const loginVisible = await page.evaluate(() => document.body.innerText.includes("登录名"));
const legacyEntryVisible = await page.evaluate(() => document.body.innerText.includes("共享口令"));
const cookies = await ctx.cookies();
await page.screenshot({ path: tmpFile("login-1440.png") });

const passwordInput = page.locator("#password");
await passwordInput.fill("toggle-check-password");
assert.equal(await passwordInput.getAttribute("type"), "password", "密码默认应隐藏");
await page.getByRole("button", { name: "显示密码", exact: true }).click();
assert.equal(await passwordInput.getAttribute("type"), "text", "点击后应显示明文密码");
assert.equal(await passwordInput.inputValue(), "toggle-check-password", "切换明文时不应清空密码");
await page.getByRole("button", { name: "隐藏密码", exact: true }).click();
assert.equal(await passwordInput.getAttribute("type"), "password", "再次点击应隐藏密码");
await passwordInput.fill("");

await loginAdmin(page, { waitMs: 1200 });
const afterLogin = await page.evaluate(() => ({
  table: !!document.querySelector("table"),
  panel: document.querySelector('[data-slot="sidebar-footer"]')?.innerText.replace(/\n+/g, " | ") ?? null,
}));
const cookiesAfter = await ctx.cookies();
await page.screenshot({ path: tmpFile("after-login-1440.png") });

await page.reload({ waitUntil: "networkidle" });
await page.waitForTimeout(600);
const persists = await page.evaluate(() => !!document.querySelector("table"));

console.log(JSON.stringify({
  loginVisible,
  legacyEntryVisible,
  cookiesBefore: cookies.map((c) => ({ name: c.name, httpOnly: c.httpOnly, sameSite: c.sameSite })),
  afterLogin,
  cookiesAfter: cookiesAfter.map((c) => ({ name: c.name, expiresDays: Math.round((c.expires - Date.now() / 1000) / 86400) })),
  persistsAcrossReload: persists,
}));
await browser.close();
