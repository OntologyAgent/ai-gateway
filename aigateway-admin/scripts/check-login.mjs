import { chromium } from "playwright";
import { loginAdmin } from "./login-helper.mjs";
const browser = await chromium.launch({ channel: "chrome" });
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();

await page.goto((process.env.AGW_ADMIN_BASE ?? "http://localhost:8788") + "/upstreams", { waitUntil: "networkidle" });
await page.waitForTimeout(500);
const loginVisible = await page.evaluate(() => document.body.innerText.includes("登录名"));
const legacyEntryVisible = await page.evaluate(() => document.body.innerText.includes("共享口令"));
const cookies = await ctx.cookies();
await page.screenshot({ path: "/tmp/login-1440.png" });

await loginAdmin(page, { waitMs: 1200 });
const afterLogin = await page.evaluate(() => ({
  table: !!document.querySelector("table"),
  panel: document.querySelector('[data-slot="sidebar-footer"]')?.innerText.replace(/\n+/g, " | ") ?? null,
}));
const cookiesAfter = await ctx.cookies();
await page.screenshot({ path: "/tmp/after-login-1440.png" });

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
