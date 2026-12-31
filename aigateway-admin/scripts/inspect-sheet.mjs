import { chromium } from "./browser-runtime.mjs";
const browser = await chromium.launch({ channel: "chrome" });
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
await page.goto("http://localhost:5177/upstreams", { waitUntil: "networkidle" });
await page.getByLabel("打开 Agent").click();
await page.waitForTimeout(400);
const info = await page.evaluate(() => {
  const s = document.querySelector('[data-slot="sheet-content"]');
  const c = getComputedStyle(s);
  const overlay = document.querySelector('[data-slot="sheet-overlay"]');
  return {
    cls: s.className,
    width: c.width, maxWidth: c.maxWidth, minWidth: c.minWidth, boxSizing: c.boxSizing,
    overlayCls: overlay ? overlay.className : null,
    overlayFilter: overlay ? getComputedStyle(overlay).backdropFilter : null,
  };
});
console.log(JSON.stringify(info));
await browser.close();
