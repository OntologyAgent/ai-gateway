// 运行时状态表达检查（AC-3）：在真实管理面页面采集渲染后的状态元素、文字/图标提示与计算样式，
// 判定「状态不只靠颜色」与 WCAG 2.2 AA 对比度（普通文本 4.5:1、大字号 3:1、组件/状态图形 3:1）。
// 自包含临时环境（临时库 + 假网关 + uvicorn + Vite 预览 + Playwright），不访问外网、不读写 .local/。
// 用法：npm run build && node scripts/check-ui-a11y.mjs
import { chromium } from "./browser-runtime.mjs";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { startUiRegressionEnv, loginRegressionAdmin } from "./ui-regression-env.mjs";
import { backgroundCandidates, evaluateNonTextContrast, evaluateTextContrast, parseColor } from "./ui-a11y-rules.mjs";
import { validateBaseEnv } from "./regression-runtime.mjs";
validateBaseEnv();

const PAGES = [
  ["/", "概览"],
  ["/providers", "接入方"],
  ["/upstreams", "模型与路由"],
  ["/keys", "虚拟 Key"],
  ["/changes", "变更记录"],
  ["/pending", "待重载"],
  ["/health", "熔断与失败"],
  ["/system", "系统信息"],
  ["/ui", "UI 视觉手册"],
];

const STATUS_WORD_RE =
  /启用|停用|已停用|在线|离线|待重载|已同步|不可达|正常|熔断|半开|失败|成功|已应用|已驳回|已忽略|已生效|确认中|未完成|被拒绝|已吊销|已过期|已配置|未配置|缺密钥|密钥已存库|环境变量里有|凭证状态未知|必需|必需项|可用|不可用|未绑定|异常|错误|警告/;

const OUT_DIR = process.env.AGW_UI_A11Y_OUT || fs.mkdtempSync(path.join(os.tmpdir(), "agw-ui-a11y-"));

function collectInPage(statusWordPattern) {
  const statusWordRe = new RegExp(statusWordPattern);
  const norm = (value) => {
    const probe = document.createElement("span");
    probe.style.color = value;
    probe.style.backgroundColor = value;
    document.body.appendChild(probe);
    const style = getComputedStyle(probe);
    const out = { color: style.color, backgroundColor: style.backgroundColor };
    probe.remove();
    return out;
  };
  const visible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden") return false;
    const rects = el.getClientRects();
    if (rects.length === 0) return false;
    let opacity = 1;
    let node = el;
    while (node && node.nodeType === 1) {
      opacity *= parseFloat(getComputedStyle(node).opacity || "1");
      node = node.parentElement;
    }
    if (opacity <= 0.001) return false;
    const rect = el.getBoundingClientRect();
    return !(rect.width <= 1 && rect.height <= 1);
  };
  const directText = (el) => {
    let text = "";
    for (const child of el.childNodes) {
      if (child.nodeType === 3) text += child.nodeValue;
    }
    return text.replace(/\s+/g, " ").trim();
  };
  const describe = (el) => {
    const parts = [];
    let node = el;
    for (let i = 0; node && node.nodeType === 1 && node !== document.body && i < 9; i += 1, node = node.parentElement) {
      let seg = node.tagName.toLowerCase();
      if (node.id) seg += "#" + node.id;
      const slot = node.getAttribute("data-slot");
      const role = node.getAttribute("role");
      if (slot) seg += `[data-slot="${slot}"]`;
      else if (role) seg += `[role="${role}"]`;
      else if (typeof node.className === "string" && node.className.trim()) {
        const cls = node.className
          .trim()
          .split(/\s+/)
          .filter((item) => !item.includes(":") && item.length < 40)
          .slice(0, 2);
        if (cls.length) seg += "." + cls.join(".");
      }
      parts.unshift(seg);
    }
    return parts.join(" > ");
  };
  const snippet = (el) => (el.outerHTML || "").replace(/\s+/g, " ").slice(0, 180);
  const layersOf = (el) => {
    const layers = [];
    let node = el;
    while (node && node.nodeType === 1) {
      const cs = getComputedStyle(node);
      layers.push({ color: cs.backgroundColor, image: cs.backgroundImage });
      node = node.parentElement;
    }
    layers.reverse();
    return layers;
  };
  const opacityOf = (el) => {
    let opacity = 1;
    let node = el;
    while (node && node.nodeType === 1) {
      opacity *= parseFloat(getComputedStyle(node).opacity || "1");
      node = node.parentElement;
    }
    return round4(opacity);
  };
  const round4 = (value) => Math.round(value * 10000) / 10000;
  const alphaOf = (value) => {
    if (!value || value === "transparent" || value === "none") return 0;
    const match = /rgba?\(([^)]+)\)/.exec(value);
    if (!match) return 1;
    const parts = match[1].split(/[\s,/]+/).filter(Boolean);
    return parts.length >= 4 ? parseFloat(parts[3]) : 1;
  };

  // ── 文本样本：含直接文本的元素、input/textarea 值与占位符、select 当前值 ──
  const textSamples = [];
  const roots = [...document.querySelectorAll("body *")];
  for (const el of roots) {
    if (!visible(el)) continue;
    if (el.closest('[aria-hidden="true"]')) continue;
    const tag = el.tagName.toLowerCase();
    if (["script", "style", "noscript", "template", "svg", "path", "option", "optgroup"].includes(tag)) continue;
    const cs = getComputedStyle(el);
    const disabled = !!el.closest('button:disabled, input:disabled, textarea:disabled, select:disabled, [aria-disabled="true"]');
    const base = {
      tag,
      path: describe(el),
      html: snippet(el),
      fontSize: parseFloat(cs.fontSize),
      fontWeight: parseInt(cs.fontWeight, 10) || 400,
      opacity: opacityOf(el),
      layers: layersOf(el),
      disabled,
    };
    if (tag === "input" || tag === "textarea") {
      if (tag === "input" && ["hidden", "checkbox", "radio", "button", "submit", "reset", "file", "range", "color"].includes(el.type)) continue;
      const value = el.value ?? "";
      if (value) {
        textSamples.push({ ...base, kind: "field-value", text: value.replace(/\s+/g, " ").trim().slice(0, 60), color: cs.color, placeholder: false });
      } else if (el.placeholder) {
        const placeholderStyle = getComputedStyle(el, "::placeholder");
        textSamples.push({ ...base, kind: "placeholder", text: el.placeholder, color: placeholderStyle.color, placeholder: true });
      }
      continue;
    }
    if (tag === "select") {
      const selected = el.selectedOptions?.[0];
      if (selected) textSamples.push({ ...base, kind: "select-value", text: (selected.textContent ?? "").trim(), color: cs.color, placeholder: false });
      continue;
    }
    if (el.childElementCount > 0 && directText(el) === "") continue;
    const text = directText(el);
    if (!text) continue;
    textSamples.push({ ...base, kind: "text", text: text.slice(0, 80), color: cs.color, placeholder: false });
  }

  // ── 状态指示元素：小圆点/小图标（按语义状态色或颜色圆点）──
  const tokenProbe = document.createElement("div");
  document.body.appendChild(tokenProbe);
  const stateTokens = {};
  for (const name of ["--ok", "--warn", "--off", "--destructive"]) {
    tokenProbe.style.backgroundColor = `var(${name})`;
    const color = getComputedStyle(tokenProbe).backgroundColor;
    stateTokens[name] = norm(color).backgroundColor;
  }
  tokenProbe.remove();
  const tokenValues = new Set(Object.values(stateTokens));
  const indicators = [];
  for (const el of roots) {
    if (!visible(el)) continue;
    if (el.closest('[aria-hidden="true"]')) continue;
    const cs = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    const radius = parseFloat(cs.borderTopLeftRadius) || 0;
    const bg = norm(cs.backgroundColor).backgroundColor;
    const hasBg = alphaOf(bg) > 0;
    const isRound = radius >= Math.min(rect.width, rect.height) / 2 - 0.5;
    const smallSquare = Math.max(rect.width, rect.height) <= 10 && Math.min(rect.width, rect.height) >= 2 && rect.width / rect.height <= 2 && rect.height / rect.width <= 2;
    const colorClass = typeof el.className === "string" && /(?:^|\s)(?:bg|text|border)-(?:ok|warn|off|destructive)(?:\/\d+)?(?:\s|$)/.test(el.className);
    const semanticBg = hasBg && (tokenValues.has(bg) || colorClass);
    const hasText = (el.textContent ?? "").trim() !== "";
    // 只把无文字的小圆点/小方块与语义色小图形当作状态指示；进度条等数据图形归文本+图例覆盖。
    if (!hasText && smallSquare && ((isRound && hasBg) || semanticBg)) {
      const parent = el.parentElement;
      const ownName = [el.getAttribute("aria-label"), el.getAttribute("title")].filter(Boolean).join(" ").trim();
      const parentName = parent ? [parent.getAttribute("aria-label"), parent.getAttribute("title")].filter(Boolean).join(" ").trim() : "";
      const parentText = parent ? (parent.textContent ?? "").replace(/\s+/g, " ").trim() : "";
      const ownText = directText(el);
      const parentHasIcon = parent ? !!parent.querySelector("svg") : false;
      const row = el.closest('tr, li, [role="row"], [data-slot="badge"]');
      const rowText = row ? (row.textContent ?? "").replace(/\s+/g, " ").trim() : "";
      const rowName = row ? [row.getAttribute("aria-label"), row.getAttribute("title")].filter(Boolean).join(" ").trim() : "";
      const nonColorHint =
        ownText.length > 0 ||
        ownName.length > 0 ||
        parentName.length > 0 ||
        (parentText.length > 0 && parentText !== ownText) ||
        parentHasIcon ||
        statusWordRe.test(rowText) ||
        rowName.length > 0;
      indicators.push({
        path: describe(el),
        html: snippet(el),
        width: round4(rect.width),
        height: round4(rect.height),
        background: bg,
        ownName,
        parentText: parentText.slice(0, 80),
        nonColorHint,
        layers: parent ? layersOf(parent) : layersOf(el),
      });
    }
  }

  // 语义状态色的图标（无文字）：需要独立的 title/aria-label 或相邻文字
  const stateIcons = [];
  for (const svg of document.querySelectorAll("svg")) {
    if (!visible(svg) || svg.closest('[aria-hidden="true"]')) continue;
    const cs = getComputedStyle(svg);
    const color = norm(cs.color).color;
    if (!tokenValues.has(color)) continue;
    const parent = svg.parentElement;
    const parentText = parent ? (parent.textContent ?? "").replace(/\s+/g, " ").trim() : "";
    const name = [svg.getAttribute("aria-label"), svg.getAttribute("title"), parent?.getAttribute("aria-label"), parent?.getAttribute("title")]
      .filter(Boolean)
      .join(" ")
      .trim();
    if (!parentText && !name) {
      stateIcons.push({ path: describe(svg), html: snippet(svg), color });
    } else if (parentText && !statusWordRe.test(parentText) && !name) {
      // 图标旁边只有非状态文字时，也不能说明状态
      stateIcons.push({ path: describe(svg), html: snippet(svg), color, parentText: parentText.slice(0, 80) });
    }
  }

  // ── 界面组件边界：输入框、文本域、下拉触发器、日期选择器 ──
  const controls = [];
  const controlSelector = [
    'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="button"]):not([type="submit"]):not([type="reset"]):not([type="file"]):not([type="range"]):not([type="color"])',
    "textarea",
    "select",
    '[data-slot="select-trigger"]',
    '[data-slot="date-picker"]',
    '[data-slot="date-time-picker"]',
  ].join(",");
  for (const el of document.querySelectorAll(controlSelector)) {
    if (!visible(el)) continue;
    if (el.matches(":disabled") || el.getAttribute("aria-disabled") === "true") continue;
    const cs = getComputedStyle(el);
    const borderWidth = parseFloat(cs.borderTopWidth) || 0;
    const borderStyle = cs.borderTopStyle;
    const borderColor = norm(cs.borderTopColor).color;
    const bg = norm(cs.backgroundColor).backgroundColor;
    const parent = el.parentElement;
    controls.push({
      path: describe(el),
      html: snippet(el),
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute("type") || "",
      borderWidth,
      borderStyle,
      borderColor,
      backgroundColor: bg,
      layers: parent ? layersOf(parent) : layersOf(el),
    });
  }

  // 禁用态控件样本（WCAG 豁免，但需核对有 disabled/aria-disabled 语义）
  const disabledControls = [...document.querySelectorAll("button:disabled, input:disabled, textarea:disabled, select:disabled, [aria-disabled='true']")]
    .filter((el) => visible(el))
    .map((el) => ({ path: describe(el), html: snippet(el) }));

  return { textSamples, indicators, stateIcons, controls, disabledControls };
}

function parseColorSafe(value) {
  try {
    return parseColor(value);
  } catch {
    return null;
  }
}

function evaluateTextSample(sample) {  if (sample.disabled) return { ...sample, exempt: "disabled", pass: true, ratio: null, required: null };
  const backgrounds = backgroundCandidates(sample.layers);
  const result = evaluateTextContrast({
    foreground: sample.color,
    backgrounds,
    fontSizePx: sample.fontSize,
    fontWeight: sample.fontWeight,
    opacity: sample.opacity,
  });
  return { ...sample, backgrounds, ...result, exempt: null };
}

function evaluateIndicator(sample) {
  const backgrounds = backgroundCandidates(sample.layers);
  const result = evaluateNonTextContrast({ foreground: sample.background, backgrounds });
  return { ...sample, backgrounds, ...result };
}

function evaluateControl(sample) {
  const backgrounds = backgroundCandidates(sample.layers);
  let foreground = null;
  let kind = null;
  if (sample.borderWidth > 0 && sample.borderStyle !== "none" && sample.borderStyle !== "hidden") {
    foreground = sample.borderColor;
    kind = "border";
  } else if (parseColorSafe(sample.backgroundColor)?.a > 0) {
    foreground = sample.backgroundColor;
    kind = "background";
  }
  if (!foreground) {
    return { ...sample, backgrounds, foreground: null, ratio: null, required: 3, pass: true, kind: "none" };
  }
  const result = evaluateNonTextContrast({ foreground, backgrounds });
  return { ...sample, backgrounds, foreground, ...result, kind };
}

async function collectFocusState(page) {
  const selectors = [
    ["button-default", 'main [data-slot="button"][data-variant="default"]:not(:disabled)'],
    ["button-outline", 'main [data-slot="button"][data-variant="outline"]:not(:disabled)'],
    ["button-secondary", 'main [data-slot="button"][data-variant="secondary"]:not(:disabled)'],
    ["button-ghost", 'main [data-slot="button"][data-variant="ghost"]:not(:disabled)'],
    ["button-destructive", 'main [data-slot="button"][data-variant="destructive"]:not(:disabled)'],
    ["button-link", 'main [data-slot="button"][data-variant="link"]:not(:disabled)'],
    ["input", 'main input[data-slot="input"]:not(:disabled)'],
    ["select", 'main [data-slot="select-trigger"]:not(:disabled)'],
    ["textarea", 'main textarea[data-slot="textarea"]:not(:disabled)'],
    ["tab", 'main [data-slot="tabs-trigger"]:not(:disabled)'],
    ["date-picker", 'main [data-slot="date-picker"]:not(:disabled)'],
  ];
  const results = [];
  for (const [label, selector] of selectors) {
    const handles = await page.$$(selector);
    for (let i = 0; i < Math.min(handles.length, 1); i += 1) {
      const handle = handles[i];
      const before = await handle.evaluate((el) => {
        const cs = getComputedStyle(el);
        return {
          outlineColor: cs.outlineColor,
          outlineWidth: cs.outlineWidth,
          outlineStyle: cs.outlineStyle,
          boxShadow: cs.boxShadow,
          borderColor: cs.borderTopColor,
          borderWidth: cs.borderTopWidth,
          layers: (() => {
            const layers = [];
            let node = el.parentElement;
            while (node && node.nodeType === 1) {
              const style = getComputedStyle(node);
              layers.push({ color: style.backgroundColor, image: style.backgroundImage });
              node = node.parentElement;
            }
            layers.reverse();
            return layers;
          })(),
        };
      });
      await handle.evaluate((el) => el.focus());
      await page.waitForTimeout(320);
      const after = await handle.evaluate((el) => {
        const cs = getComputedStyle(el);
        return {
          active: document.activeElement === el,
          focusVisible: el.matches(":focus-visible"),
          outlineColor: cs.outlineColor,
          outlineWidth: cs.outlineWidth,
          outlineStyle: cs.outlineStyle,
          boxShadow: cs.boxShadow,
          borderColor: cs.borderTopColor,
          borderWidth: cs.borderTopWidth,
          text: (el.textContent || el.getAttribute("aria-label") || el.value || "").replace(/\s+/g, " ").trim().slice(0, 40),
        };
      });
      const candidates = [];
      if (after.focusVisible && after.outlineStyle !== "none" && parseFloat(after.outlineWidth) > 0) {
        candidates.push({ kind: "outline", color: after.outlineColor, width: parseFloat(after.outlineWidth) });
      }
      for (const match of String(after.boxShadow || "").matchAll(/(?:rgba?|color|oklab|oklch)\([^)]*\)|#[0-9a-fA-F]{3,8}/g)) {
        candidates.push({ kind: "box-shadow", color: match[0] });
      }
      if (after.borderColor !== before.borderColor) {
        candidates.push({ kind: "border", color: after.borderColor, width: parseFloat(after.borderWidth) });
      }
      const backgrounds = backgroundCandidates(before.layers);
      let best = { ratio: null, required: 3, pass: false, kind: "none", color: null };
      for (const candidate of candidates) {
        const judged = evaluateNonTextContrast({ foreground: candidate.color, backgrounds });
        if (judged.ratio !== null && (best.ratio === null || judged.ratio > best.ratio)) {
          best = { ...judged, kind: candidate.kind, color: candidate.color };
        }
      }
      results.push({
        label,
        selector,
        path: await handle.evaluate((el) => {
          const parts = [];
          let node = el;
          for (let i = 0; node && node.nodeType === 1 && node !== document.body && i < 6; i += 1, node = node.parentElement) {
            let seg = node.tagName.toLowerCase();
            const slot = node.getAttribute("data-slot");
            if (slot) seg += `[data-slot="${slot}"]`;
            if (node.getAttribute("data-variant")) seg += `[data-variant="${node.getAttribute("data-variant")}"]`;
            parts.unshift(seg);
          }
          return parts.join(" > ");
        }),
        text: after.text,
        active: after.active,
        focusVisible: after.focusVisible,
        candidates: candidates.map((item) => ({ kind: item.kind, color: item.color })),
        backgrounds,
        ...best,
      });
      await handle.evaluate((el) => el.blur());
      await page.waitForTimeout(50);
    }
  }
  return results;
}

function summarizeFailures(list, limit = 200) {
  return list.slice(0, limit);
}

async function main() {
  const env = await startUiRegressionEnv();
  const browser = await chromium.launch({ channel: "chrome" });
  const report = {
    generated_at: new Date().toISOString(),
    env: { base: env.base, note: "临时环境（临时库 + 假网关 + uvicorn + Vite 预览），不读写仓库 .local/" },
    viewport: { width: 1280, height: 900 },
    pages: {},
    totals: { textViolations: 0, nonTextViolations: 0, colorOnlyViolations: 0, samples: 0, disabledExempt: 0 },
    failures: [],
  };
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    await loginRegressionAdmin(page, env);
    for (const [route, heading] of PAGES) {
      await page.goto(env.base + route, { waitUntil: "domcontentloaded" });
      await page.locator("main h1", { hasText: heading }).waitFor({ timeout: 15000 });
      await page.waitForLoadState("networkidle").catch(() => {});
      await page.waitForTimeout(400);
      const closeBtn = page.locator('[data-slot="sheet-content"] [data-slot="sheet-close"]');
      if (await closeBtn.count()) {
        await closeBtn.click();
        await page.waitForTimeout(300);
      }
      const raw = await page.evaluate(collectInPage, STATUS_WORD_RE.source);
      const text = raw.textSamples.map(evaluateTextSample);
      const textViolations = text.filter((item) => !item.pass);
      const indicators = raw.indicators.map(evaluateIndicator);
      const indicatorViolations = indicators.filter((item) => !item.pass);
      const colorOnlyViolations = raw.indicators.filter((item) => !item.nonColorHint);
      const colorOnlyIcons = raw.stateIcons;
      const controls = raw.controls.map(evaluateControl);
      const controlViolations = controls.filter((item) => !item.pass);
      let focus = [];
      if (route === "/ui") {
        focus = await collectFocusState(page);
      }
      const focusViolations = focus.filter((item) => !item.active || !item.focusVisible || !item.pass);

      const slug = route === "/" ? "overview" : route.replace(/^\//, "").replace(/\//g, "-");
      const screenshot = path.join(OUT_DIR, `1280-${slug}.png`);
      await page.screenshot({ path: screenshot, fullPage: true });

      for (const item of textViolations) {
        report.failures.push({
          category: "text-contrast",
          page: route,
          element: item.path,
          text: item.text,
          foreground: item.color,
          backgrounds: item.backgrounds,
          ratio: item.ratio,
          required: item.required,
          fontSize: item.fontSize,
          fontWeight: item.fontWeight,
          opacity: item.opacity,
          html: item.html,
        });
      }
      for (const item of indicatorViolations) {
        report.failures.push({
          category: "non-text-contrast",
          page: route,
          element: item.path,
          detail: "状态指示图形对比度不足",
          foreground: item.background,
          backgrounds: item.backgrounds,
          ratio: item.ratio,
          required: item.required,
          html: item.html,
        });
      }
      for (const item of controlViolations) {
        report.failures.push({
          category: "non-text-contrast",
          page: route,
          element: item.path,
          detail: "界面组件边界对比度不足（" + item.kind + "）",
          foreground: item.foreground,
          backgrounds: item.backgrounds,
          ratio: item.ratio,
          required: item.required,
          html: item.html,
        });
      }
      for (const item of colorOnlyViolations) {
        report.failures.push({
          category: "color-only-state",
          page: route,
          element: item.path,
          detail: "状态图形仅用颜色表达，缺少文字或图标提示",
          foreground: item.background,
          html: item.html,
        });
      }
      for (const item of colorOnlyIcons) {
        report.failures.push({
          category: "color-only-state",
          page: route,
          element: item.path,
          detail: "状态图标仅用颜色表达，缺少文字或文字说明",
          foreground: item.color,
          html: item.html,
        });
      }
      for (const item of focusViolations) {
        report.failures.push({
          category: "non-text-contrast",
          page: route,
          element: item.path,
          detail:
            "焦点指示不足（active=" + item.active + ", focusVisible=" + item.focusVisible + ", " + item.kind + "）",
          foreground: item.color,
          backgrounds: item.backgrounds,
          ratio: item.ratio,
          required: item.required,
          html: item.text,
        });
      }

      const byColor = {};
      for (const item of textViolations) {
        const key = item.color + " on " + (item.backgrounds ?? []).join(" | ");
        byColor[key] = (byColor[key] ?? 0) + 1;
      }
      report.pages[route] = {
        heading,
        screenshot,
        textSamples: text.length,
        textViolations: textViolations.length,
        disabledExempt: text.filter((item) => item.exempt).length,
        textViolationsByColor: byColor,
        indicators: indicators.length,
        indicatorViolations: indicatorViolations.length,
        controls: controls.length,
        controlViolations: controlViolations.length,
        colorOnlyIndicators: colorOnlyViolations.length,
        colorOnlyIcons: colorOnlyIcons.length,
        focusIndicators: focus.length,
        focusViolations: focusViolations.length,
        focus,
        topTextViolations: summarizeFailures(textViolations, 10).map((item) => ({
          ratio: item.ratio,
          required: item.required,
          text: item.text,
          foreground: item.color,
          backgrounds: item.backgrounds,
          fontSize: item.fontSize,
          path: item.path,
        })),
        controlViolationSamples: summarizeFailures(controlViolations, 5).map((item) => ({
          ratio: item.ratio,
          kind: item.kind,
          foreground: item.foreground,
          backgrounds: item.backgrounds,
          path: item.path,
        })),
      };
      report.totals.textViolations += textViolations.length;
      report.totals.nonTextViolations += indicatorViolations.length + controlViolations.length + focusViolations.length;
      report.totals.colorOnlyViolations += colorOnlyViolations.length + colorOnlyIcons.length;
      report.totals.samples += text.length;
      report.totals.disabledExempt += text.filter((item) => item.exempt).length;
      console.log(
        JSON.stringify({
          page: route,
          textViolations: textViolations.length,
          indicatorViolations: indicatorViolations.length,
          controlViolations: controlViolations.length,
          colorOnly: colorOnlyViolations.length + colorOnlyIcons.length,
          focusViolations: focusViolations.length,
        }),
      );
    }
    await context.close();
  } finally {
    await browser.close();
    await env.close();
  }

  // 报告只保留必要字段，避免把整页 HTML 写进证据
  const reportPath = path.join(OUT_DIR, "report.json");
  fs.writeFileSync(reportPath, JSON.stringify(report, null, 2) + "\n", "utf8");
  const failed = report.totals.textViolations + report.totals.nonTextViolations + report.totals.colorOnlyViolations > 0;
  const summary = {
    ok: !failed,
    report: reportPath,
    outputDir: OUT_DIR,
    totals: report.totals,
    pages: Object.fromEntries(
      Object.entries(report.pages).map(([route, item]) => [
        route,
        {
          textViolations: item.textViolations,
          indicatorViolations: item.indicatorViolations,
          controlViolations: item.controlViolations,
          colorOnly: item.colorOnlyIndicators + item.colorOnlyIcons,
          focusViolations: item.focusViolations,
        },
      ]),
    ),
    failureSamples: report.failures.slice(0, 25),
  };
  console.log(JSON.stringify(summary, null, 2));
  if (failed) {
    console.error(
      `FAILED: 文本对比度 ${report.totals.textViolations} 处，非文本对比度 ${report.totals.nonTextViolations} 处，颜色唯一表达 ${report.totals.colorOnlyViolations} 处；详见 ${reportPath}`,
    );
    process.exit(1);
  }
}

try {
  await main();
} catch (error) {
  console.error("check-ui-a11y 失败：" + (error instanceof Error ? error.stack : String(error)));
  process.exit(1);
}
