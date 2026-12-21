import { chromium } from "playwright";
import { loginAdmin } from "./login-helper.mjs";
const browser = await chromium.launch({ channel: "chrome" });

const p1 = await browser.newPage({ viewport: { width: 1280, height: 900 } });
await p1.goto((process.env.AGW_WEB_BASE ?? "http://localhost:5177") + "/upstreams", { waitUntil: "networkidle" });
await loginAdmin(p1, { waitMs: 1200 });
await p1.waitForTimeout(500);
const at1280 = await p1.evaluate(() => ({
  sheet: !!document.querySelector('[data-slot="sheet-content"]'),
  closeBtns: document.querySelectorAll('[data-slot="sheet-content"] [data-slot="sheet-close"]').length,
  xButtons: [...document.querySelectorAll('[data-slot="sheet-content"] button')].filter((b) => /收起|关闭|Close/.test((b.getAttribute("aria-label") ?? "") + " " + (b.textContent ?? ""))).length,
  topbarChips: document.querySelectorAll("header [data-slot=\"badge\"]").length,
  toggle: !!document.querySelector('header button[aria-label="收起右侧面板"], header button[aria-label="展开右侧面板"]'),
  navTodo: (document.body.innerText.match(/未实现/g) || []).length,
  main: Math.round(document.querySelector("main").getBoundingClientRect().width),
  heading: document.querySelector("main h1")?.textContent?.trim() ?? null,
}));
await p1.screenshot({ path: "/tmp/ui-1280.png" });

const p2 = await browser.newPage({ viewport: { width: 1440, height: 900 } });
await p2.goto((process.env.AGW_WEB_BASE ?? "http://localhost:5177") + "/upstreams", { waitUntil: "networkidle" });
await loginAdmin(p2, { waitMs: 1200 });
await p2.waitForTimeout(400);
const before = await p2.evaluate(() => ({ main: Math.round(document.querySelector("main").getBoundingClientRect().width), aside: !!document.querySelector("aside") }));
await p2.getByLabel("收起右侧面板").click();
await p2.waitForTimeout(400);
const after = await p2.evaluate(() => ({ main: Math.round(document.querySelector("main").getBoundingClientRect().width), aside: !!document.querySelector("aside") }));
await p2.screenshot({ path: "/tmp/ui-1440-collapsed.png" });
console.log(JSON.stringify({ at1280, at1440: { before, after } }));
await browser.close();
