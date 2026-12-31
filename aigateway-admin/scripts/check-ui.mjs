import assert from "node:assert/strict";
import { chromium } from "./browser-runtime.mjs";
import { loginAdmin } from "./login-helper.mjs";
import { tmpFile, validateBaseEnv } from "./regression-runtime.mjs";
validateBaseEnv();

const BASE = process.env.AGW_WEB_BASE ?? "http://localhost:5177";
const browser = await chromium.launch({ channel: "chrome" });

try {
  const p1 = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  await p1.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
  await loginAdmin(p1, { waitMs: 1200 });
  await p1.waitForTimeout(500);
  const at1280 = await p1.evaluate(() => {
    const containers = [...document.querySelectorAll('[data-slot="table-container"]')];
    const heads = [...document.querySelectorAll('[data-slot="table-head"]')];
    const table = document.querySelector('[data-slot="table"]');
    const cell = document.querySelector('[data-slot="table-cell"]');
    const head = heads[0] ?? null;
    const fontOf = (el) => (el ? getComputedStyle(el).fontSize : null);
    return {
      sheet: !!document.querySelector('[data-slot="sheet-content"]'),
      closeBtns: document.querySelectorAll('[data-slot="sheet-content"] [data-slot="sheet-close"]').length,
      xButtons: [...document.querySelectorAll('[data-slot="sheet-content"] button')].filter((b) => /收起|关闭|Close/.test((b.getAttribute("aria-label") ?? "") + " " + (b.textContent ?? ""))).length,
      topbarChips: document.querySelectorAll('header [data-slot="badge"]').length,
      toggle: !!document.querySelector('header button[aria-label="收起右侧面板"], header button[aria-label="展开右侧面板"]'),
      navTodo: (document.body.innerText.match(/未实现/g) || []).length,
      main: Math.round(document.querySelector("main").getBoundingClientRect().width),
      heading: document.querySelector("main h1")?.textContent?.trim() ?? null,
      docOverflow: document.documentElement.scrollWidth > window.innerWidth + 1,
      containerOverflow: containers.filter((el) => el.scrollWidth > el.clientWidth + 1).length,
      clippedHeads: heads.filter((el) => el.scrollWidth > el.clientWidth + 1).map((el) => (el.textContent ?? "").trim()),
      tableFont: fontOf(table),
      headFont: fontOf(head),
      cellFont: fontOf(cell),
    };
  });
  await p1.screenshot({ path: tmpFile("ui-1280.png") });

  assert.ok(at1280.heading, "1280 页面缺少主标题");
  assert.equal(at1280.toggle, true, "1280 顶栏缺少右侧面板开关");
  assert.equal(at1280.docOverflow, false, "1280 页面出现横向溢出");
  assert.equal(at1280.containerOverflow, 0, "1280 表格容器出现横向滚动");
  assert.deepEqual(at1280.clippedHeads, [], "1280 表头出现截断");
  assert.equal(at1280.headFont, "10.5px", "表头字号应为 --text-table-head（10.5px）");
  assert.equal(at1280.cellFont, "11.5px", "表格正文字号应为 --text-table（11.5px）");

  const p2 = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  await p2.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
  await loginAdmin(p2, { waitMs: 1200 });
  await p2.waitForTimeout(400);
  const before = await p2.evaluate(() => ({ main: Math.round(document.querySelector("main").getBoundingClientRect().width), aside: !!document.querySelector("aside") }));
  assert.equal(before.aside, true, "1440 右侧 Agent 面板应默认以 aside 展开");
  await p2.getByLabel("收起右侧面板").click();
  await p2.waitForTimeout(400);
  const after = await p2.evaluate(() => ({ main: Math.round(document.querySelector("main").getBoundingClientRect().width), aside: !!document.querySelector("aside") }));
  await p2.screenshot({ path: tmpFile("ui-1440-collapsed.png") });
  assert.equal(after.aside, false, "1440 收起后右侧 aside 应消失");
  assert.ok(after.main > before.main, "1440 收起右侧面板后主区应变宽");

  await p2.goto(BASE + "/providers", { waitUntil: "networkidle" });
  await p2.waitForTimeout(500);
  const trigger = p2.locator('button[aria-label^="更多操作"]').first();
  assert.ok((await trigger.count()) > 0, "接入方卡片缺少「更多操作」菜单触发器");
  await trigger.click();
  await p2.waitForTimeout(200);
  const menuFont = await p2.locator('[data-slot="dropdown-menu-item"]').first().evaluate((el) => getComputedStyle(el).fontSize);
  assert.equal(menuFont, "12.5px", "下拉菜单项字号应为 --text-control（12.5px）");

  console.log(JSON.stringify({ at1280, at1440: { before, after }, menuFont }));
} finally {
  await browser.close();
}
