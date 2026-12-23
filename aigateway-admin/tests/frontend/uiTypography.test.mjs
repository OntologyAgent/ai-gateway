import test from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 视觉规范 §2.3 / §3.1 / §3.4 / §3.6：
// 基础组件的默认字号必须消费字阶 token，页面表格单元格不得另写非表格字阶，
// 否则会静默继承 shadcn 的 text-sm（14px），盖过规范值。
const root = fileURLToPath(new URL("../../src", import.meta.url));
const uiDir = join(root, "components/ui");

function ui(name) {
  return readFileSync(join(uiDir, name), "utf8");
}

function sourceFiles(dir) {
  const out = [];
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) out.push(...sourceFiles(full));
    else if (/\.(tsx|ts)$/.test(entry)) out.push(full);
  }
  return out;
}

const appFiles = ["pages", "components/app"].flatMap((dir) => sourceFiles(join(root, dir)));

test("Table 正文默认消费 --text-table，不继承 14px text-sm", () => {
  const text = ui("table.tsx");
  assert.match(text, /function Table\([\s\S]*?w-full caption-bottom text-\[length:var\(--text-table\)\] leading-5/);
  assert.doesNotMatch(text, /\btext-sm\b/);
});

test("DropdownMenu 菜单项默认消费 --text-control", () => {
  const text = ui("dropdown-menu.tsx");
  assert.doesNotMatch(text, /\btext-sm\b/);
  const matches = text.match(/text-\[length:var\(--text-control\)\]/g) ?? [];
  assert.ok(matches.length >= 4, "菜单项、复选项、单选项、子菜单触发器都应使用 --text-control");
});

test("Dialog 正文与标题消费字阶 token", () => {
  const text = ui("dialog.tsx");
  assert.doesNotMatch(text, /\btext-(?:sm|base)\b/);
  assert.match(text, /text-\[length:var\(--text-body\)\]/);
  assert.match(text, /text-\[length:var\(--text-dialog-title\)\]/);
  assert.match(text, /text-\[length:var\(--text-table\)\]/);
});

test("Sheet 正文与标题消费字阶 token", () => {
  const text = ui("sheet.tsx");
  assert.doesNotMatch(text, /\btext-(?:sm|base)\b/);
  assert.match(text, /text-\[length:var\(--text-body\)\]/);
  assert.match(text, /text-\[length:var\(--text-sheet-title\)\]/);
  assert.match(text, /text-\[length:var\(--text-table\)\]/);
});

test("Label 默认 11.5px 且使用次要文字色", () => {
  const text = ui("label.tsx");
  assert.doesNotMatch(text, /\btext-sm\b/);
  assert.match(text, /text-\[length:var\(--text-table\)\]/);
  assert.match(text, /text-ink-2/);
});

test("页面与业务组件不直接写 Tailwind 命名字号", () => {
  const offenders = [];
  for (const file of appFiles) {
    const text = readFileSync(file, "utf8");
    if (/\btext-(?:xs|sm|base|lg|xl|2xl)\b/.test(text)) offenders.push(file.slice(root.length));
  }
  assert.deepEqual(offenders, []);
});

test("表头不覆写字号、字距、大小写或颜色", () => {
  const offenders = [];
  for (const file of appFiles) {
    const text = readFileSync(file, "utf8");
    for (const tag of text.match(/<TableHead\b[^>]*>/g) ?? []) {
      if (/--text-|tracking-|\buppercase\b|text-faint/.test(tag)) offenders.push(`${file.slice(root.length)}: ${tag}`);
    }
  }
  assert.deepEqual(offenders, []);
});

test("表格单元格只用表格字阶（table / mono / caption），不混入 12 / 12.5px token", () => {
  const offenders = [];
  for (const file of appFiles) {
    const text = readFileSync(file, "utf8");
    for (const tag of text.match(/<TableCell\b[^>]*>/g) ?? []) {
      const hit = tag.match(/--text-(page-title|page-desc|sheet-title|dialog-title|section-title|control|body)/);
      if (hit) offenders.push(`${file.slice(root.length)}: ${hit[0]}`);
    }
  }
  assert.deepEqual(offenders, []);
});

// 展示型白名单（任务卡 04）：大数字指标与登录 / 待重载等单页大字，规范允许保留。
const DISPLAY_SIZE_WHITELIST = new Set([
  "/pages/Health.tsx:text-[24px]",
  "/pages/Login.tsx:text-[16px]",
  "/pages/CostAllocation.tsx:text-[18px]",
  "/pages/Pending.tsx:text-[16px]",
  "/pages/Subscriptions.tsx:text-[20px]",
  "/pages/Subscriptions.tsx:text-[17px]",
  "/pages/ProviderDetail.tsx:text-[18px]",
  "/pages/Security.tsx:text-[16px]",
  "/components/app/MetricCard.tsx:text-[27px]",
]);

test("任意像素字号不得超出展示型白名单", () => {
  const offenders = [];
  for (const file of appFiles) {
    if (file.endsWith("/UiGuide.tsx")) continue; // 手册正文里的反例说明
    const text = readFileSync(file, "utf8");
    for (const match of text.matchAll(/text-\[([0-9.]+(?:px|rem))\]/g)) {
      const key = `${file.slice(root.length)}:${match[0]}`;
      if (!DISPLAY_SIZE_WHITELIST.has(key)) offenders.push(key);
    }
  }
  assert.deepEqual(offenders, []);
});

test("字阶 token 取值与视觉规范一致", () => {
  const css = readFileSync(join(root, "index.css"), "utf8");
  const expected = {
    "text-page-title": "22px",
    "text-page-desc": "12.5px",
    "text-sheet-title": "14.5px",
    "text-dialog-title": "15px",
    "text-section-title": "12px",
    "text-body": "13px",
    "text-control": "12.5px",
    "text-table": "11.5px",
    "text-table-head": "10.5px",
    "text-caption": "10.5px",
    "text-mono": "11.5px",
  };
  for (const [name, px] of Object.entries(expected)) {
    assert.match(css, new RegExp(`--${name}:\\s*${px.replace(".", "\\.")};`), `缺少或漂移的字阶 token：--${name}`);
  }
  assert.match(css, /--tracking-table-head:\s*0\.09em;/);
  assert.match(css, /\[data-slot="button"\]\s*\{\s*font-size:\s*var\(--text-control\);/);
});
