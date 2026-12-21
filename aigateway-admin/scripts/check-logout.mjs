import { chromium } from "playwright";
import { loginAdmin } from "./login-helper.mjs";
const browser = await chromium.launch({ channel: "chrome" });
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();
await page.goto((process.env.AGW_ADMIN_BASE ?? "http://localhost:8788") + "/upstreams", { waitUntil: "networkidle" });
await loginAdmin(page, { waitMs: 1000 });
await page.getByTitle("退出登录").click();
await page.waitForTimeout(1000);
const backToLogin = await page.evaluate(() => document.body.innerText.includes("登录名"));
const cookies = await ctx.cookies();
const apiAfterLogout = await page.evaluate(async () => {
  const r = await fetch("/api/gateway/status");
  return r.status;
});
console.log(JSON.stringify({ backToLogin, cookiesLeft: cookies.length, apiAfterLogout }));
await browser.close();
