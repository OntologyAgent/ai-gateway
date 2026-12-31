// 管理面浏览器视觉回归（AC-1 / AC-2）：
// AC-1：1280×900 与 1440×900 下逐页测量概览、接入方、模型与路由、密钥、变更记录、待重载、熔断与失败、系统信息、UI 视觉手册页：
//       无页面横向溢出、表格容器无横向滚动、表头不截断、表头 10.5px / 表格正文 11.5px；输出逐页逐宽度测量与截图，失败退出码非 0。
// AC-2：UI 视觉手册页在 1280/1440 下 12 个分区与导航对应、无横向溢出、点击复制示例代码出现「已复制」、只读且无额外后端接口依赖。
// 自包含临时环境（临时库 + 假网关 + uvicorn + Vite 预览 + Playwright），不访问外网、不读写 .local/。
// 用法：npm run build && node scripts/check-ui-visual.mjs
import { chromium } from "./browser-runtime.mjs";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { startUiRegressionEnv, loginRegressionAdmin } from "./ui-regression-env.mjs";
import { validateBaseEnv } from "./regression-runtime.mjs";
validateBaseEnv();

const PAGES = [
  { route: "/", heading: "概览", slug: "overview", table: false },
  { route: "/providers", heading: "接入方", slug: "providers", table: false },
  { route: "/upstreams", heading: "模型与路由", slug: "upstreams", table: true },
  { route: "/keys", heading: "虚拟 Key", slug: "keys", table: true },
  { route: "/changes", heading: "变更记录", slug: "changes", table: true },
  { route: "/pending", heading: "待重载", slug: "pending", table: false },
  { route: "/health", heading: "熔断与失败", slug: "health", table: true },
  { route: "/system", heading: "系统信息", slug: "system", table: false },
  { route: "/ui", heading: "UI 视觉手册", slug: "ui", table: true },
];

const WIDTHS = [1280, 1440];

const UI_SECTIONS = [
  ["principles", "原则", "设计原则"],
  ["colors", "颜色", "颜色 Tokens"],
  ["type", "字阶", "字阶与字体"],
  ["surface", "材质与圆角", "材质与圆角"],
  ["buttons", "按钮", "按钮 Button"],
  ["tabs", "页签", "页签 Tabs"],
  ["forms", "表单", "表单控件"],
  ["badges", "状态与徽标", "状态与徽标"],
  ["cards", "卡片与指标", "卡片与指标"],
  ["tables", "表格与四态", "表格与四态"],
  ["overlays", "弹层与浮层", "弹层与浮层"],
  ["rules", "写法与禁忌", "写法与禁忌"],
];

const UI_ALLOWED_API = /^\/api\/(?:auth\/session|gateway\/status|gateway\/version|endpoints|chat\/info)(?:\?|$)/;

const OUT_DIR = process.env.AGW_UI_VISUAL_OUT || fs.mkdtempSync(path.join(os.tmpdir(), "agw-ui-visual-"));

function measurePixels() {
  const main = document.querySelector("main");
  const scrollBox = document.querySelector('[data-slot="sidebar-inset"] > div.overflow-auto');
  const tables = [...document.querySelectorAll('[data-slot="table"]')];
  const containers = [...document.querySelectorAll('[data-slot="table-container"]')];
  const heads = [...document.querySelectorAll('[data-slot="table-head"]')];
  const cells = [...document.querySelectorAll('[data-slot="table-cell"]')];
  const fontSize = (el) => getComputedStyle(el).fontSize;
  const outerScrollers = [];
  for (const table of tables) {
    let parent = table.parentElement;
    for (let depth = 0; parent && depth < 3; depth += 1, parent = parent.parentElement) {
      if (parent.matches('[data-slot="table-container"]')) continue;
      const cs = getComputedStyle(parent);
      if (/(auto|scroll)/.test(cs.overflowX) && parent.scrollWidth > parent.clientWidth + 1) {
        outerScrollers.push({ depth, className: String(parent.className || "").slice(0, 80), scrollWidth: parent.scrollWidth, clientWidth: parent.clientWidth });
      }
    }
  }
  return {
    heading: main?.querySelector("h1")?.textContent?.trim() ?? null,
    title: document.title,
    viewport: { width: window.innerWidth, height: window.innerHeight },
    docScrollWidth: document.documentElement.scrollWidth,
    bodyScrollWidth: document.body.scrollWidth,
    docOverflow: document.documentElement.scrollWidth > window.innerWidth + 1 || document.body.scrollWidth > window.innerWidth + 1,
    mainWidth: main ? Math.round(main.getBoundingClientRect().width) : null,
    scrollContainer: scrollBox ? { scrollWidth: scrollBox.scrollWidth, clientWidth: scrollBox.clientWidth } : null,
    scrollContainerOverflow: !!scrollBox && scrollBox.scrollWidth > scrollBox.clientWidth + 1,
    asideOpen: !!document.querySelector("aside"),
    sheetOpen: !!document.querySelector('[data-slot="sheet-content"]'),
    tableCount: tables.length,
    containerCount: containers.length,
    headCount: heads.length,
    cellCount: cells.length,
    tableContainers: containers.map((el, index) => ({
      index,
      scrollWidth: el.scrollWidth,
      clientWidth: el.clientWidth,
      overflow: el.scrollWidth > el.clientWidth + 1,
    })),
    tableContainerOverflow: containers.filter((el) => el.scrollWidth > el.clientWidth + 1).map((el) => ({ scrollWidth: el.scrollWidth, clientWidth: el.clientWidth })),
    outerScrollerOverflow: outerScrollers,
    clippedHeads: heads
      .filter((el) => el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1)
      .map((el) => (el.textContent ?? "").trim()),
    tableFonts: [...new Set(tables.map(fontSize))],
    headFonts: [...new Set(heads.map(fontSize))],
    cellFonts: [...new Set(cells.map(fontSize))],
  };
}

async function closeAgentSheetIfOpen(page) {
  const close = page.locator('[data-slot="sheet-content"] [data-slot="sheet-close"]');
  if (await close.count()) {
    await close.click();
    await page.locator('[data-slot="sheet-content"]').waitFor({ state: "detached", timeout: 5000 }).catch(() => {});
    await page.waitForTimeout(250);
  }
}

function checkVisual(target, width, m) {
  const failures = [];
  const add = (check, detail) => failures.push({ page: target.route, width, check, detail });
  if (m.heading !== target.heading) add("页面标题", `期望「${target.heading}」，实际「${m.heading ?? "无"}」`);
  if (m.docOverflow) add("页面横向溢出", `documentElement.scrollWidth=${m.docScrollWidth} / body=${m.bodyScrollWidth} > viewport=${m.viewport.width}`);
  if (m.scrollContainerOverflow) add("内容区横向溢出", `scrollWidth=${m.scrollContainer?.scrollWidth} > clientWidth=${m.scrollContainer?.clientWidth}`);
  if (target.table) {
    if (m.tableCount === 0) add("表格未渲染", "表格页未找到 [data-slot=\"table\"]");
    if (m.headCount === 0) add("表头未渲染", "表格页未找到 [data-slot=\"table-head\"]");
    if (m.tableContainerOverflow.length > 0) {
      add("表格容器横向滚动", m.tableContainerOverflow.map((item) => `${item.scrollWidth}/${item.clientWidth}`).join("，"));
    }
    if (m.outerScrollerOverflow.length > 0) {
      add("表格外层容器横向滚动", m.outerScrollerOverflow.map((item) => `${item.className} ${item.scrollWidth}/${item.clientWidth}`).join("，"));
    }
    if (m.clippedHeads.length > 0) add("表头截断", m.clippedHeads.slice(0, 10).join("、"));
    const badTableFonts = m.tableFonts.filter((item) => item !== "11.5px");
    if (badTableFonts.length > 0) add("表格正文字号", `期望 11.5px，实际 ${badTableFonts.join("、")}`);
    const badCellFonts = m.cellFonts.filter((item) => item !== "11.5px");
    if (badCellFonts.length > 0) add("表格单元格字号", `期望 11.5px，实际 ${badCellFonts.join("、")}`);
    const badHeadFonts = m.headFonts.filter((item) => item !== "10.5px");
    if (badHeadFonts.length > 0) add("表头字号", `期望 10.5px，实际 ${badHeadFonts.join("、")}`);
  }
  return failures;
}

async function measureUiGuideMeta(page) {
  return page.evaluate(
    ([expected]) => {
      const navLinks = [...document.querySelectorAll('nav[aria-label="手册目录"] a')];
      const sections = [...document.querySelectorAll("main section[id]")];
      const nav = navLinks.map((link) => ({
        href: link.getAttribute("href"),
        label: (link.textContent ?? "").trim(),
        targetExists: !!document.querySelector(link.getAttribute("href") || ""),
      }));
      const sectionInfo = sections.map((section) => {
        const rect = section.getBoundingClientRect();
        return {
          id: section.id,
          title: (section.querySelector("h2")?.textContent ?? "").trim(),
          visible: rect.width > 0 && rect.height > 0,
          height: Math.round(rect.height),
        };
      });
      return {
        navCount: nav.length,
        nav,
        sections: sectionInfo,
        sectionIds: sections.map((section) => section.id),
        expected: expected.map(([id, label, title]) => ({ id, label, title })),
        readOnly: {
          contentEditable: document.querySelectorAll("main [contenteditable='true']").length,
          inputs: document.querySelectorAll("main input:not([disabled]), main textarea:not([disabled])").length,
        },
      };
    },
    [UI_SECTIONS],
  );
}

async function testUiCopy(page) {
  const button = page.locator("main button").filter({ hasText: /^复制$/ }).first();
  const count = await button.count();
  if (count === 0) return { ok: false, detail: "未找到「复制」按钮" };
  const expectedCode = await button.evaluate((el) => {
    const root = el.closest("div[class*='overflow-hidden'][class*='rounded-ctl']") || el.parentElement?.parentElement;
    return root?.querySelector("pre code")?.textContent ?? "";
  });
  await button.click();
  const feedback = page.locator("main button").filter({ hasText: /^已复制$/ }).first();
  let feedbackShown = false;
  try {
    await feedback.waitFor({ timeout: 4000 });
    feedbackShown = true;
  } catch {}
  let clipboard = "";
  try {
    clipboard = await page.evaluate(() => navigator.clipboard.readText());
  } catch (error) {
    return { ok: false, detail: "读取剪贴板失败：" + (error instanceof Error ? error.message : String(error)), feedbackShown, expectedCode };
  }
  const feedbackText = feedbackShown ? (await feedback.textContent())?.trim() ?? "" : "";
  return {
    ok: feedbackShown && clipboard === expectedCode && expectedCode.length > 0,
    feedbackShown,
    feedbackText,
    clipboardMatches: clipboard === expectedCode,
    expectedCodeLength: expectedCode.length,
    clipboardLength: clipboard.length,
    detail: !feedbackShown ? "点击复制后未出现「已复制」" : clipboard !== expectedCode ? "剪贴板内容与代码块不一致" : null,
  };
}

async function main() {
  const env = await startUiRegressionEnv();
  const browser = await chromium.launch({ channel: "chrome" });
  const report = {
    generated_at: new Date().toISOString(),
    env: { base: env.base, note: "临时环境（临时库 + 假网关 + uvicorn + Vite 预览），不读写仓库 .local/" },
    widths: WIDTHS,
    measurements: [],
    ac1: { ok: true, failures: [] },
    ac2: { ok: true, failures: [], pages: {} },
  };
  try {
    for (const width of WIDTHS) {
      const context = await browser.newContext({
        viewport: { width, height: 900 },
        permissions: ["clipboard-read", "clipboard-write"],
      });
      const page = await context.newPage();
      await loginRegressionAdmin(page, env);
      for (const target of PAGES) {
        const requests = [];
        const onRequest = (req) => {
          const url = new URL(req.url());
          if (url.pathname.startsWith("/api/")) requests.push({ method: req.method(), path: url.pathname + url.search });
        };
        page.on("request", onRequest);
        await page.goto(env.base + target.route, { waitUntil: "domcontentloaded" });
        await page.locator("main h1", { hasText: target.heading }).waitFor({ timeout: 20000 });
        await page.waitForLoadState("networkidle").catch(() => {});
        await page.waitForTimeout(500);
        if (width === 1280) await closeAgentSheetIfOpen(page);
        if (target.table) {
          await page.locator('[data-slot="table"]').first().waitFor({ timeout: 10000 }).catch(() => {});
          await page.waitForTimeout(200);
        }
        const measured = await page.evaluate(measurePixels);
        const screenshot = path.join(OUT_DIR, `${width}-${target.slug}.png`);
        await page.screenshot({ path: screenshot, fullPage: true });
        const entry = { route: target.route, heading: target.heading, width, screenshot, ...measured };
        report.measurements.push(entry);
        const failures = checkVisual(target, width, measured);
        if (failures.length > 0) {
          report.ac1.ok = false;
          report.ac1.failures.push(...failures);
        }

        if (target.route === "/ui") {
          const meta = await measureUiGuideMeta(page);
          const uiFailures = [];
          const addUi = (check, detail) => uiFailures.push({ page: "/ui", width, check, detail });
          if (meta.navCount !== UI_SECTIONS.length) addUi("导航数量", `期望 ${UI_SECTIONS.length}，实际 ${meta.navCount}`);
          if (meta.sections.length !== UI_SECTIONS.length) addUi("分区数量", `期望 ${UI_SECTIONS.length}，实际 ${meta.sections.length}`);
          UI_SECTIONS.forEach(([id, label, title], index) => {
            const navItem = meta.nav[index];
            const section = meta.sections.find((item) => item.id === id);
            if (!navItem) addUi("缺少导航项", `${label} -> #${id}`);
            else {
              if (navItem.href !== "#" + id) addUi("导航顺序或锚点不一致", `第 ${index + 1} 项期望 #${id}，实际 ${navItem.href}`);
              if (navItem.label !== label) addUi("导航文字不一致", `#${id} 期望「${label}」，实际「${navItem.label}」`);
              if (!navItem.targetExists) addUi("导航目标分区缺失", `#${id}`);
            }
            if (!section) addUi("缺少分区", `#${id}（${title}）`);
            else {
              if (!section.visible) addUi("分区不可见", `#${id}`);
              if (section.title !== title) addUi("分区标题不一致", `#${id} 期望「${title}」，实际「${section.title}」`);
            }
          });
          for (const navItem of meta.nav) {
            if (!navItem.targetExists) addUi("导航指向不存在分区", navItem.href);
          }
          const storageBefore = await page.evaluate(() => ({
            href: location.href,
            keys: Object.keys(localStorage).sort(),
            data: JSON.stringify(localStorage),
          }));
          const requestsBeforeCopy = requests.length;
          const copy = await testUiCopy(page);
          await page.waitForTimeout(150);
          const storageAfter = await page.evaluate(() => ({
            href: location.href,
            keys: Object.keys(localStorage).sort(),
            data: JSON.stringify(localStorage),
          }));
          if (!copy.ok) addUi("复制交互", copy.detail ?? "复制反馈或剪贴板断言失败");
          if (storageAfter.href !== storageBefore.href) addUi("复制交互", "点击复制后页面跳转");
          if (storageAfter.data !== storageBefore.data) addUi("页面只读", "点击复制后本地存储发生变化");
          if (meta.readOnly.contentEditable > 0) addUi("页面只读", `存在 ${meta.readOnly.contentEditable} 个可编辑区域`);
          const writeRequests = requests.filter((item) => item.method !== "GET");
          if (writeRequests.length > 0) addUi("页面只读", `出现写请求：${writeRequests.map((item) => item.method + " " + item.path).join("，")}`);
          const unexpected = requests.filter((item) => !UI_ALLOWED_API.test(item.path));
          if (unexpected.length > 0) addUi("后端接口依赖", unexpected.map((item) => item.method + " " + item.path).join("，"));
          const copyRequests = requests.slice(requestsBeforeCopy).filter((item) => !UI_ALLOWED_API.test(item.path));
          if (copyRequests.length > 0) addUi("复制交互", `点击复制触发额外请求：${copyRequests.map((item) => item.path).join("，")}`);
          report.ac2.pages[String(width)] = {
            navCount: meta.navCount,
            sections: meta.sections,
            nav: meta.nav,
            copy,
            requests: requests.map((item) => item.method + " " + item.path),
            readOnly: meta.readOnly,
            storageStable: storageAfter.data === storageBefore.data && storageAfter.href === storageBefore.href,
          };
          if (uiFailures.length > 0) {
            report.ac2.ok = false;
            report.ac2.failures.push(...uiFailures);
          }
        }
        page.off("request", onRequest);
      }
      await context.close();
    }
  } finally {
    await browser.close();
    await env.close();
  }

  const reportPath = path.join(OUT_DIR, "report.json");
  fs.writeFileSync(reportPath, JSON.stringify(report, null, 2) + "\n", "utf8");
  const ok = report.ac1.ok && report.ac2.ok;
  const summary = {
    ok,
    report: reportPath,
    outputDir: OUT_DIR,
    ac1: { ok: report.ac1.ok, failures: report.ac1.failures },
    ac2: { ok: report.ac2.ok, failures: report.ac2.failures, pages: report.ac2.pages },
    measurements: report.measurements.map((item) => ({
      page: item.route,
      width: item.width,
      heading: item.heading,
      docOverflow: item.docOverflow,
      scrollContainerOverflow: item.scrollContainerOverflow,
      tables: item.tableCount,
      tableContainerOverflow: item.tableContainerOverflow.length,
      clippedHeads: item.clippedHeads.length,
      tableFonts: item.tableFonts,
      headFonts: item.headFonts,
      cellFonts: item.cellFonts,
      asideOpen: item.asideOpen,
      screenshot: item.screenshot,
    })),
  };
  console.log(JSON.stringify(summary, null, 2));
  if (!ok) {
    console.error(
      `FAILED: AC-1 ${report.ac1.failures.length} 项，AC-2 ${report.ac2.failures.length} 项；详见 ${reportPath}`,
    );
    process.exit(1);
  }
}

try {
  await main();
} catch (error) {
  console.error("check-ui-visual 失败：" + (error instanceof Error ? error.stack : String(error)));
  process.exit(1);
}
