import test from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 视觉规范 §3.6：页签只允许用 src/components/ui/tabs.tsx（shadcn Tabs），
// 页面与业务组件里不得再出现手写 role="tab"/"tablist"、aria-selected 或自绘页签按钮组。
const root = fileURLToPath(new URL("../../src", import.meta.url));
const scanDirs = ["pages", "components/app"];

function sourceFiles(dir) {
  const out = [];
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) out.push(...sourceFiles(full));
    else if (/\.(tsx|ts)$/.test(entry)) out.push(full);
  }
  return out;
}

const files = scanDirs.flatMap((dir) => sourceFiles(join(root, dir)));

test("页签不使用手写 role=tab / aria-selected", () => {
  const offenders = [];
  for (const file of files) {
    const text = readFileSync(file, "utf8");
    if (/role=(?:"|\{["'`])(?:tab|tablist)\b/.test(text) || /\baria-selected=/.test(text)) {
      offenders.push(file.slice(root.length));
    }
  }
  assert.deepEqual(offenders, [], "请改用 @/components/ui/tabs 的 Tabs / TabsList / TabsTrigger / TabsContent");
});

test("页签统一从 @/components/ui/tabs 引入", () => {
  const offenders = [];
  for (const file of files) {
    const text = readFileSync(file, "utf8");
    if (/\b(?:TabsList|TabsTrigger|TabsContent)\b/.test(text) && !/from "@\/components\/ui\/tabs"/.test(text)) {
      offenders.push(file.slice(root.length));
    }
  }
  assert.deepEqual(offenders, []);
});
