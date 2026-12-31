import { chromium } from "./browser-runtime.mjs";
import { tmpFile, validateBaseEnv } from "./regression-runtime.mjs";
validateBaseEnv();
const browser = await chromium.launch({ channel: "chrome" });
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
await page.goto((process.env.AGW_WEB_BASE ?? "http://localhost:5177") + "/upstreams", { waitUntil: "networkidle" });
await page.waitForTimeout(600);

const read = () => page.evaluate(() => {
  const sheet = document.querySelector('[data-slot="sheet-content"]');
  const main = document.querySelector("main");
  return {
    main: Math.round(main.getBoundingClientRect().width),
    sheetOpen: !!sheet,
    sheetW: sheet ? Math.round(sheet.getBoundingClientRect().width) : 0,
    closeBtn: !!document.querySelector('[data-slot="sheet-content"] [data-slot="sheet-close"], [data-slot="sheet-content"] button'),
  };
});

const initial = await read();
await page.screenshot({ path: tmpFile("agent-default-open-1280.png") });
await page.keyboard.press("Escape");
await page.waitForTimeout(500);
const afterClose = await read();
await page.getByLabel("打开 Agent").click();
await page.waitForTimeout(500);
const reopened = await read();
console.log(JSON.stringify({ initial, afterClose, reopened }));
await browser.close();
