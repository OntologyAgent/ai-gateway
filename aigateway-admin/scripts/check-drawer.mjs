import { chromium } from "./browser-runtime.mjs";
import { tmpFile, validateBaseEnv } from "./regression-runtime.mjs";
validateBaseEnv();

const browser = await chromium.launch({ channel: "chrome" });
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
await page.goto((process.env.AGW_WEB_BASE ?? "http://localhost:5177") + "/upstreams", { waitUntil: "networkidle" });

const read = () => page.evaluate(() => {
  const main = document.querySelector("main");
  const sheet = document.querySelector('[data-slot="sheet-content"]');
  const docked = document.querySelector("aside");
  return {
    vw: window.innerWidth,
    main: Math.round(main.getBoundingClientRect().width),
    dockedAgent: docked ? Math.round(docked.getBoundingClientRect().width) : 0,
    sheetOpen: !!sheet,
    sheetW: sheet ? Math.round(sheet.getBoundingClientRect().width) : 0,
  };
});

const before = await read();
await page.getByLabel("打开 Agent").click();
await page.waitForTimeout(500);
const opened = await read();
await page.screenshot({ path: tmpFile("drawer-open-1280.png") });
await page.keyboard.press("Escape");
await page.waitForTimeout(400);
const closed = await read();

console.log(JSON.stringify({ before, opened, closed }));
await browser.close();
