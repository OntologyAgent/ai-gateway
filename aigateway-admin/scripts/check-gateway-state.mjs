import { chromium } from "./browser-runtime.mjs";
import { tmpFile, validateBaseEnv } from "./regression-runtime.mjs";
validateBaseEnv();
const browser = await chromium.launch({ channel: "chrome" });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });

const panel = () => page.evaluate(() => {
  const f = document.querySelector('[data-slot="sidebar-footer"]');
  return f ? f.innerText.replace(/\n+/g, " | ") : null;
});

await page.goto((process.env.AGW_WEB_BASE ?? "http://localhost:5177") + "/upstreams", { waitUntil: "networkidle" });
await page.waitForTimeout(600);
const synced = await panel();
await page.screenshot({ path: tmpFile("gw-synced.png") });

// 模拟「库里新增一个接入点」，网关快照未变
await page.evaluate(() => fetch("/mock/add-endpoint", { method: "POST" }));
await page.reload({ waitUntil: "networkidle" });
await page.waitForTimeout(700);
const drifted = await panel();
await page.screenshot({ path: tmpFile("gw-drifted.png") });

await page.getByRole("button", { name: /^重载$/ }).click();
await page.waitForTimeout(900);
const after = await panel();
await page.screenshot({ path: tmpFile("gw-after-reload.png") });

console.log(JSON.stringify({ synced, drifted, after }));
await browser.close();
