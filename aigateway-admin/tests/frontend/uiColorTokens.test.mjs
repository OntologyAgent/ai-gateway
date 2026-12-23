import test from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 视觉规范 §2.1：状态色只通过 token（destructive / ok / warn / primary 等）引用，
// 不在页面与组件里写十六进制颜色。
const root = fileURLToPath(new URL("../../src", import.meta.url));

function sourceFiles(dir) {
  const out = [];
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) out.push(...sourceFiles(full));
    else if (/\.(tsx|ts)$/.test(entry)) out.push(full);
  }
  return out;
}

const files = ["pages", "components/app", "components/ui", "lib", "hooks", "data"].flatMap((dir) => sourceFiles(join(root, dir)));

test("状态与交互颜色只使用 token，不写十六进制 utilities", () => {
  const offenders = [];
  for (const file of files) {
    const text = readFileSync(file, "utf8");
    for (const match of text.matchAll(/[a-z:-]*\[#[0-9a-fA-F]{3,8}\][^\s"'`]*/g)) {
      offenders.push(`${file.slice(root.length)}: ${match[0]}`);
    }
  }
  assert.deepEqual(offenders, []);
});
