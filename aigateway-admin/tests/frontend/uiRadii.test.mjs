import test from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 视觉规范 §2.2：圆角只使用 token（rounded-lg / rounded-card / rounded-tag / rounded-chip / rounded-mark 等）
// 与 shadcn 既有写法，不在页面与组件里另写任意 rounded-[Npx]。
const root = fileURLToPath(new URL("../../src", import.meta.url));
const ALLOWED_ARBITRARY = new Set([
  "rounded-[inherit]",
  "rounded-[min(var(--radius-md),10px)]",
  "rounded-[min(var(--radius-md),12px)]",
]);

function sourceFiles(dir) {
  const out = [];
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) out.push(...sourceFiles(full));
    else if (/\.(tsx|ts)$/.test(entry)) out.push(full);
  }
  return out;
}

const files = ["pages", "components/app", "components/ui"].flatMap((dir) => sourceFiles(join(root, dir)));

test("圆角不写任意像素值，只用 token 或 shadcn 既有写法", () => {
  const offenders = [];
  for (const file of files) {
    const text = readFileSync(file, "utf8");
    for (const match of text.matchAll(/\brounded-\[[^\]]+\]/g)) {
      if (!ALLOWED_ARBITRARY.has(match[0])) offenders.push(`${file.slice(root.length)}: ${match[0]}`);
    }
  }
  assert.deepEqual(offenders, []);
});

test("小圆角 token 在 index.css 中定义且取值符合规范", () => {
  const css = readFileSync(join(root, "index.css"), "utf8");
  for (const [name, value] of [
    ["radius-tag", "7px"],
    ["radius-chip", "5px"],
    ["radius-mark", "4px"],
    ["radius-ctl", "11px"],
    ["radius-card", "20px"],
  ]) {
    assert.match(css, new RegExp(`--${name}:\\s*${value};`), `缺少或漂移的圆角 token：--${name}`);
  }
});
