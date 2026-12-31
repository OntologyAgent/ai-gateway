import { chromium } from "./browser-runtime.mjs";
import { tmpFile } from "./regression-runtime.mjs";

const widths = process.argv.slice(2).map(Number);
const browser = await chromium.launch({ channel: "chrome" });
const page = await browser.newPage();

for (const w of widths) {
  await page.setViewportSize({ width: w, height: 900 });
  await page.goto("http://localhost:5177/upstreams", { waitUntil: "networkidle" });
  const m = await page.evaluate(() => {
    const q = (s) => document.querySelector(s);
    const side = q('[data-sidebar="sidebar"]');
    const agent = q("aside");
    const main = q("main");
    const table = q("table");
    return {
      vw: window.innerWidth,
      sidebar: side ? Math.round(side.getBoundingClientRect().width) : 0,
      agent: agent ? Math.round(agent.getBoundingClientRect().width) : 0,
      agentVisible: !!agent && getComputedStyle(agent).display !== "none",
      main: main ? Math.round(main.getBoundingClientRect().width) : 0,
      tableOverflow: table ? table.scrollWidth > table.clientWidth + 1 : null,
      tableW: table ? table.clientWidth : 0,
    };
  });
  console.log(JSON.stringify(m));
  await page.screenshot({ path: tmpFile(`vw-${w}.png`) });
}
await browser.close();
