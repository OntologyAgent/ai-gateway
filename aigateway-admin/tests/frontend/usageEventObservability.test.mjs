import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// #279：用量事件页展示上游尝试次数与半开探测结果，类型与文案按设计固定。
const sourceRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src");
const readSource = (...parts) => readFileSync(join(sourceRoot, ...parts), "utf8");

const usageLib = readSource("lib", "usage.ts");
const usagePage = readSource("pages", "UsageEvents.tsx");
const pageAndLib = `${usagePage}\n${usageLib}`;

test("AC-1 用量事件类型包含 upstream_attempts 与 circuit_probe", () => {
  const start = usageLib.indexOf("export type UsageEvent = {");
  assert.ok(start >= 0, "找不到 UsageEvent 类型");
  const typeBlock = usageLib.slice(start, usageLib.indexOf("};", start));
  assert.match(typeBlock, /upstream_attempts:\s*number\s*\|\s*null/, "upstream_attempts 应为可空整数");
  assert.match(typeBlock, /circuit_probe:\s*[^;]+;/, "circuit_probe 应为可空固定类别");
});

test("AC-1/AC-2 用量事件页新增「上游尝试」列并展示次数或「—」", () => {
  assert.match(usagePage, /上游尝试/, "表头应新增「上游尝试」列");
  assert.match(usagePage, /upstream_attempts/, "页面应读取 upstream_attempts");
  assert.match(usagePage, /次/, "有值时显示「N 次」");
  assert.match(usagePage, /—/, "缺失时显示「—」而不是 0");
  assert.match(usagePage, /circuit_probe/, "页面应读取 circuit_probe");
});

test("AC-2 半开探测三种结果分别展示固定徽标文案，非探测不显示", () => {
  for (const label of ["半开探测·已恢复", "半开探测·成功未恢复", "半开探测·再熔断"]) {
    assert.ok(pageAndLib.includes(label), `缺少探测徽标文案：${label}`);
  }
  for (const value of ["recovered", "unrecovered", "reopened"]) {
    assert.ok(pageAndLib.includes(`"${value}"`), `缺少探测类别取值：${value}`);
  }
  // 非探测行不显示徽标的最终表现由人工验收步骤 2 在页面核对（FM-24）。
});

test("AC-1 Playground 请求追踪卡保持原字段清单，不新增这两个字段", () => {
  const trace = readSource("components", "app", "PlaygroundTrace.tsx");
  assert.doesNotMatch(trace, /upstream_attempts|circuit_probe|上游尝试/, "Playground 追踪卡不新增展示");
});
