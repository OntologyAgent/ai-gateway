import { loginAdmin } from "./login-helper.mjs";
// 首页概览（/）回归：各块有数、分块降级（用量接口 503 只影响用量块）、快捷入口与侧栏。
import { chromium } from "playwright";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const envText = fs.existsSync(path.join(LOCAL, "env.sh")) ? fs.readFileSync(path.join(LOCAL, "env.sh"), "utf8") : "";
const pick = (name) =>
  (new RegExp("^export " + name + "=(.*)$", "m").exec(envText)?.[1] ?? "").trim().replace(/^['"]|['"]$/g, "");
const BASE = process.env.AGW_ADMIN_BASE ?? "http://localhost:8788";

const browser = await chromium.launch({ channel: "chrome" });
const out = { ok: false, checks: {} };
let page;
try {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  page = await ctx.newPage();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  await page.getByRole("heading", { name: "概览" }).waitFor({ timeout: 15000 });
  await page.waitForFunction(
    () => !document.body.innerText.includes("正在校验会话") && document.body.innerText.includes("快捷入口"),
    null,
    { timeout: 20000 },
  );
  await page.waitForTimeout(600);
  const timezone = await page
    .evaluate(() => fetch("/api/system/usage-timezone").then((r) => (r.ok ? r.json() : {})).catch(() => ({})));
  const tzLabel = typeof timezone.label === "string" && timezone.label ? timezone.label : "UTC";
  const text = await page.evaluate(() => document.body.innerText);
  out.checks.heading = text.includes("概览");
  out.checks.gatewayCard = text.includes("网关") && text.includes("版本");
  out.checks.metricCards = ["线路 / 接入方", "启用中密钥", "今日（" + tzLabel + "）请求", "待处理熔断"].every((label) => text.includes(label));
  out.checks.sections = text.includes("今日状态码分布（" + tzLabel + "）") && text.includes("最近变更") && text.includes("快捷入口");
  out.checks.notPlaceholder = !text.includes("这一页还没做");
  out.checks.quickLinks = await page.evaluate(() => {
    const hrefs = [...document.querySelectorAll("a")].map((a) => a.getAttribute("href") ?? "");
    return ["/providers", "/upstreams", "/keys", "/changes", "/pending", "/health", "/system"].every((p) => hrefs.includes(p));
  });
  out.checks.sidebarNoTodo = await page.evaluate(() => ![...document.querySelectorAll("aside, nav")].some((el) => el.innerText.includes("未实现")));
  out.checks.noOverflow1440 = await page.evaluate(() => {
    const main = document.querySelector("main");
    return !!main && main.scrollWidth <= main.clientWidth + 1;
  });
  await page.screenshot({ path: "/tmp/overview-1440.png" });

  // 分块降级：只让用量汇总接口 503，页面其它块照常渲染
  await page.route("**/api/usage/summary*", (route) =>
    route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ error: "usage_db_not_configured" }) }),
  );
  await page.reload({ waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "概览" }).waitFor({ timeout: 15000 });
  await page.waitForTimeout(900);
  const degraded = await page.evaluate(() => document.body.innerText);
  out.checks.degradedShowsReason = degraded.includes("管理面没有接用量库");
  out.checks.degradedKeepsOthers = degraded.includes("快捷入口") && degraded.includes("最近变更");
  await page.unroute("**/api/usage/summary*");

  out.ok = Object.values(out.checks).every(Boolean);
} catch (err) {
  out.error = String(err?.stack ?? err).slice(0, 1200);
} finally {
  await browser.close();
}
console.log(JSON.stringify(out, null, 2));
process.exit(out.ok ? 0 : 1);
