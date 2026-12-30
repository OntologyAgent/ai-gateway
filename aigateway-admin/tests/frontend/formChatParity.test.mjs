import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, statSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #237：表单与对话一一对应。前端改动以源码接线断言验证（React 组件不在此进程渲染），
// 行为与截图由测试方案的人工验收步骤覆盖。
const srcRoot = fileURLToPath(new URL("../../src/", import.meta.url));

function readSource(relativePath) {
  const full = join(srcRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function resolveImport(specifier, fromFile) {
  let base;
  if (specifier.startsWith("@/")) base = join(srcRoot, specifier.slice(2));
  else if (specifier.startsWith(".")) base = resolve(dirname(fromFile), specifier);
  else return null;
  const candidates = [base, base + ".ts", base + ".tsx", join(base, "index.ts"), join(base, "index.tsx")];
  return candidates.find((candidate) => existsSync(candidate) && statSync(candidate).isFile()) ?? null;
}

function importSpecifiers(text) {
  const found = new Set();
  for (const source of [text]) {
    for (const pattern of [
      /(?:from|import)\s+["']([^"']+)["']/g,
      /import\s*\(\s*["']([^"']+)["']\s*\)/g,
    ]) {
      for (const match of source.matchAll(pattern)) found.add(match[1]);
    }
  }
  return [...found];
}

/** 从入口文件出发递归收集可静态解析到的前端源码（路径 -> 文本）。 */
function reachableFiles(entryRelativePath) {
  const entry = join(srcRoot, entryRelativePath);
  assert.equal(existsSync(entry), true, `缺少前端源文件 ${entryRelativePath}`);
  const seen = new Map();
  const visit = (file) => {
    if (seen.has(file)) return;
    const text = readFileSync(file, "utf8");
    seen.set(file, text);
    for (const specifier of importSpecifiers(text)) {
      const target = resolveImport(specifier, file);
      if (target) visit(target);
    }
  };
  visit(entry);
  return seen;
}

function reaches(files, pattern) {
  const re = pattern instanceof RegExp ? new RegExp(pattern.source, pattern.flags.replace("g", "")) : null;
  for (const text of files.values()) {
    if (re ? re.test(text) : text.includes(pattern)) return true;
  }
  return false;
}

function filesMatching(files, pattern) {
  const re = pattern instanceof RegExp ? new RegExp(pattern.source, pattern.flags.replace("g", "")) : null;
  return [...files.entries()]
    .filter(([, text]) => (re ? re.test(text) : text.includes(pattern)))
    .map(([file]) => file);
}

const VALIDATE_ENDPOINT = "/api/forms/validate";
const SPEC_ENDPOINT_RE = /\/api\/forms\/(?!validate)/;

const REPRESENTATIVE_PAGE_FORMS = [
  "components/app/PriceFormSheet.tsx",
  "components/app/EndpointFormSheet.tsx",
  "components/app/KeyFormSheet.tsx",
  "components/app/OrganizationFormSheet.tsx",
  "components/app/BillingPlanFormSheet.tsx",
  "components/app/ProviderEditSheet.tsx",
  "pages/Alerts.tsx",
  "pages/CostAllocation.tsx",
];

function callChunks(source, callee) {
  const chunks = [];
  let index = source.indexOf(callee + "(");
  while (index >= 0) {
    const start = index + callee.length + 1;
    let depth = 1;
    let cursor = start;
    while (cursor < source.length && depth > 0) {
      const ch = source[cursor];
      if (ch === "(") depth += 1;
      else if (ch === ")") depth -= 1;
      cursor += 1;
    }
    chunks.push(source.slice(start, cursor));
    index = source.indexOf(callee + "(", cursor);
  }
  return chunks;
}

// ─── AC-1 ChatUI 表单提交先经服务端完整校验 ─────────────────────────────────

test("AC-1 ChatUI 表单提交先调用 /api/forms/validate，失败按字段回填并停在表单", () => {
  const agentPanel = readSource("components/app/AgentPanel.tsx");
  const reachable = reachableFiles("components/app/AgentPanel.tsx");
  assert.equal(
    reaches(reachable, VALIDATE_ENDPOINT),
    true,
    "AgentPanel 应通过共享客户端调用 POST /api/forms/validate",
  );

  const onActionStart = agentPanel.indexOf("const onAction");
  assert.ok(onActionStart >= 0, "AgentPanel 应有 onAction 提交入口");
  const buildAt = agentPanel.indexOf("buildChatFormOutcome(", onActionStart);
  assert.ok(buildAt > onActionStart, "onAction 仍应调用 buildChatFormOutcome");
  const beforeBuild = agentPanel.slice(onActionStart, buildAt);
  assert.match(beforeBuild, /validate/i, "onAction 在 buildChatFormOutcome 之前先调用服务端校验");
  assert.match(beforeBuild, /errors?|field/i, "校验失败时按字段/错误结果拦截，不进入预览或确认");

  const surface = readSource("components/app/a2ui/A2uiSurface.tsx");
  assert.match(surface, /\berrors\b|fieldErrors/, "A2UI 表单应接收并展示服务端逐字段错误");

  // 计划类提交把 form 声明带给确认链路
  const applyChunkStart = agentPanel.indexOf("<PlanApplyDialog");
  assert.ok(applyChunkStart >= 0, "AgentPanel 应挂载 PlanApplyDialog");
  const applyChunk = agentPanel.slice(applyChunkStart, agentPanel.indexOf("/>", applyChunkStart) + 2);
  assert.match(applyChunk, /\bform\b/, "对话表单提交给 PlanApplyDialog 时携带 form:{kind, values}");
});

test("AC-1 计划提交携带 form 并保留现有预览确认链路", () => {
  const changes = readSource("lib/changes.ts");
  const fnStart = changes.indexOf("export async function planChange");
  assert.ok(fnStart >= 0, "changes.ts 应保留 planChange");
  const fnEnd = changes.indexOf("\n}\n", fnStart);
  const planFn = changes.slice(fnStart, fnEnd < 0 ? undefined : fnEnd + 3);
  assert.match(planFn, /\bform\b/, "planChange 应接受并发送可选的 form:{kind, values}");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /\bform\s*\??\s*:/, "PlanApplyDialog 应声明可选 form 属性");
  const planCalls = callChunks(dialog, "planChange");
  assert.ok(planCalls.length > 0, "PlanApplyDialog 仍调用 planChange");
  assert.ok(
    planCalls.some((chunk) => /\bform\b/.test(chunk)),
    "PlanApplyDialog 调 planChange 时转发 form（含修改原因后重新 dry-run）",
  );
});

// ─── AC-2 页面表单与对话表单统一字段与校验结果 ───────────────────────────────

test("AC-2 代表性页面表单从 /api/forms/{kind} 取字段规格并调用 /api/forms/validate", () => {
  for (const relativePath of REPRESENTATIVE_PAGE_FORMS) {
    const reachable = reachableFiles(relativePath);
    assert.equal(
      reaches(reachable, VALIDATE_ENDPOINT),
      true,
      `${relativePath} 应调用 POST /api/forms/validate 做提交前校验`,
    );
    assert.equal(
      reaches(reachable, SPEC_ENDPOINT_RE),
      true,
      `${relativePath} 应从 GET /api/forms/{kind} 取标签、必填与枚举选项，不再自带第二份规则`,
    );
  }
});

test("AC-2 页面表单与对话表单共用同一校验客户端，且页面不依赖对话服务", () => {
  const chatReachable = reachableFiles("components/app/AgentPanel.tsx");
  const chatValidateFiles = filesMatching(chatReachable, VALIDATE_ENDPOINT);
  const pageReachable = reachableFiles("components/app/PriceFormSheet.tsx");
  const pageValidateFiles = filesMatching(pageReachable, VALIDATE_ENDPOINT);
  const shared = pageValidateFiles.filter((file) => chatValidateFiles.includes(file));
  assert.ok(
    shared.length > 0,
    "对话表单与页面表单应共用同一校验客户端模块（同一套字段规则与校验结果）",
  );

  for (const relativePath of [
    "components/app/PriceFormSheet.tsx",
    "components/app/EndpointFormSheet.tsx",
    "components/app/KeyFormSheet.tsx",
    "components/app/OrganizationFormSheet.tsx",
    "pages/Alerts.tsx",
  ]) {
    const reachable = reachableFiles(relativePath);
    for (const file of reachable.keys()) {
      assert.equal(
        file.endsWith("/src/lib/chat.ts") || file.endsWith("/src/components/app/AgentPanel.tsx"),
        false,
        `${relativePath} 的页面表单不得依赖对话服务（${file}）`,
      );
    }
  }
});
