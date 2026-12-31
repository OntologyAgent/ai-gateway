import { chromium } from "./browser-runtime.mjs";
import { tmpFile, validateBaseEnv } from "./regression-runtime.mjs";
validateBaseEnv();
const browser = await chromium.launch({ channel: "chrome" });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
for (const path of ["/health", "/usage", "/keys"]) {
  await page.goto((process.env.AGW_WEB_BASE ?? "http://localhost:5177") + path, { waitUntil: "networkidle" });
  const t = await page.evaluate(() => ({ h1: document.querySelector("h1")?.innerText, todo: document.body.innerText.includes("未实现"), crumb: document.querySelector('[data-slot="breadcrumb-page"]')?.innerText }));
  console.log(path, JSON.stringify(t));
}
await page.goto((process.env.AGW_WEB_BASE ?? "http://localhost:5177") + "/health", { waitUntil: "networkidle" });
await page.screenshot({ path: tmpFile("ui-placeholder.png") });
await browser.close();
