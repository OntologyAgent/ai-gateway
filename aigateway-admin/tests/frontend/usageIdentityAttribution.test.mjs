import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// #280：用量事件页/类型展示归属类别（key_type）与密钥项目（key_project_id）。
// 与 #98/#279 相同：React 页面按既有惯例做源码接线断言（不渲染），页面行为由 FM-24 人工验收覆盖。
const sourceRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src");
const readSource = (...parts) => readFileSync(join(sourceRoot, ...parts), "utf8");

const usageLib = readSource("lib", "usage.ts");
const usagePage = readSource("pages", "UsageEvents.tsx");
const keysLib = readSource("lib", "keys.ts");
const pageAndClassification = `${usagePage}\n${usageLib}\n${keysLib}`;

function usageEventTypeBlock() {
  const start = usageLib.indexOf("export type UsageEvent = {");
  assert.ok(start >= 0, "找不到 UsageEvent 类型");
  return usageLib.slice(start, usageLib.indexOf("};", start));
}

test("AC-1/AC-2 用量事件类型包含 key_type 与 key_project_id（可空）", () => {
  const typeBlock = usageEventTypeBlock();
  assert.match(typeBlock, /key_type:\s*[^;]*\|\s*null/, "key_type 应为可空字段");
  assert.match(typeBlock, /key_project_id:\s*string\s*\|\s*null/, "key_project_id 应为可空字符串");
});

test("AC-1/AC-2 用量事件页组织/主体行显示五类归属类别中文，空时回退既有主体", () => {
  assert.match(usagePage, /key_type/, "用量事件页应读取 key_type");
  assert.match(
    `${usagePage}\n${keysLib}`,
    /(?:KEY_TYPE_TEXT|keyTypeText|keyTypeLabel|keyTypeOf)/,
    "归属类别中文应来自共享映射或页面映射",
  );
  for (const [value, label] of [
    ["personal", "个人"],
    ["team_member", "团队成员"],
    ["team", "团队"],
    ["service_account", "服务账号"],
    ["agent", "Agent"],
  ]) {
    const mapping = new RegExp(`(?:["']${value}["']|\\b${value}\\b)[^\\n]{0,40}${label}|${label}[^\\n]{0,40}(?:["']${value}["']|\\b${value}\\b)`);
    assert.match(pageAndClassification, mapping, `缺少归属类别映射：${value} → ${label}`);
  }
  assert.match(usagePage, /subject_kind/, "key_type 为空时回退既有 subject_kind");
  assert.match(usagePage, /subject_id/, "key_type 为空时回退既有 subject_id");
  assert.match(usagePage, /—/, "缺失值显示「—」而不是空串或 0");
});

test("AC-3 用量事件页归属（来源）在密钥项目非空且不同时追加「密钥项目」", () => {
  assert.match(usagePage, /key_project_id/, "用量事件页应读取 key_project_id");
  assert.match(usagePage, /密钥项目/, "用量事件页应展示「密钥项目」后缀");
  const labelAt = usagePage.indexOf("密钥项目");
  assert.ok(labelAt >= 0, "找不到「密钥项目」展示点");
  const window = usagePage.slice(Math.max(0, labelAt - 700), labelAt + 700);
  assert.match(window, /key_project_id/, "「密钥项目」文案应读取 key_project_id");
  assert.match(window, /project_id/, "密钥项目展示需与有效项目 project_id 比较");
  assert.match(window, /!==|!=/, "仅当 key_project_id 不等于 project_id 时追加密钥项目");
});

test("AC-3 历史守卫：用量事件页不新增请求项目或密钥侧应用/工具字段，既有列保留", () => {
  for (const [name, source] of [
    ["usage.ts", usageLib],
    ["UsageEvents.tsx", usagePage],
  ]) {
    for (const forbidden of ["request_project_id", "key_application_id", "key_tool_id"]) {
      assert.ok(!source.includes(forbidden), `${name} 不得新增字段 ${forbidden}`);
    }
  }
  assert.match(usagePage, /组织 \/ 主体/, "既有「组织 / 主体」列保留");
  assert.match(usagePage, /归属（来源）/, "既有「归属（来源）」列保留");
  assert.match(usagePage, /label:\s*"项目"/, "既有项目归属展示保留");
});
