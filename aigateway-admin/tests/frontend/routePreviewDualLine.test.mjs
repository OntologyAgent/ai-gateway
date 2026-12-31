import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const readSource = (relativePath) =>
  readFileSync(fileURLToPath(new URL("../../src/" + relativePath, import.meta.url)), "utf8");

const governanceSource = readSource("pages/Governance.tsx");
const v12Source = readSource("lib/v12.ts");

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, "找不到片段起点：" + startMarker);
  const end = source.indexOf(endMarker, start);
  assert.ok(end > start, "找不到片段终点：" + endMarker);
  return source.slice(start, end);
}

const routingBlock = between(
  governanceSource,
  '<TabsContent value="routing">',
  '<TabsContent value="mcp">',
);
const previewType = between(v12Source, "export type PreviewResult = {", "export type DeniedRow");

test("AC-1 治理页预演表单提供可选密钥下拉并复用既有密钥列表接口", () => {
  assert.match(
    governanceSource,
    /import\s*\{[^}]*fetchKeys[^}]*\}\s*from\s*["'](?:@\/lib|\.\.\/lib)\/keys["']/,
    "治理页应复用 lib/keys 的 fetchKeys 加载密钥归属下拉",
  );
  assert.match(governanceSource, /fetchKeys\s*\(/, "治理页必须调用既有密钥列表接口");
  assert.match(
    governanceSource,
    /const \[previewForm, setPreviewForm\] = useState\(\{[^}]*key_id/,
    "预演表单状态应包含 key_id",
  );
  const runPreview =
    between(governanceSource, "const runPreview = () => {", "};") + "};";
  assert.match(
    runPreview,
    /previewRoute\(\{[\s\S]*?key_id\s*:\s*previewForm\.key_id/,
    "提交预演时必须带 key_id",
  );

  // 密钥下拉：加载失败只隐藏该下拉（空列表不渲染），不阻塞模型/组织/协议与预演按钮。
  assert.match(routingBlock, /id="preview-key"|preview-key/, "预演表单缺少密钥（归属）下拉");
  const keySelectAt = routingBlock.search(/preview-key/);
  const keyGuardWindow = routingBlock.slice(Math.max(0, keySelectAt - 700), keySelectAt + 80);
  assert.match(
    keyGuardWindow,
    /(?:keys|previewKeys|keyOptions)\??\.length\s*>\s*0/,
    "密钥下拉仅在密钥列表有数据时渲染，加载失败隐藏该下拉",
  );
  assert.match(
    routingBlock,
    /disabled=\{!previewForm\.model\}/,
    "预演按钮只受模型必填约束，不因密钥列表加载失败而阻塞",
  );
  for (const id of ["preview-model", "preview-org", "preview-format"]) {
    assert.match(routingBlock, new RegExp(id), `既有预演控件丢失：${id}`);
  }
});

test("AC-1 AC-2 治理页结果展示中文原因、候选排除原因、命中判定与待重载提示", () => {
  assert.match(
    routingBlock,
    /preview\.reason_text\s*(\?\?|\|\|)\s*preview\.reason/,
    "结果区应展示 reason_text，缺失时回退原 reason 代码",
  );
  assert.match(
    routingBlock,
    /[A-Za-z_$][\w$]*\.blocked_reason_text\s*(\?\?|\|\|)\s*[A-Za-z_$][\w$]*\.blocked_reason/,
    "候选表应展示 blocked_reason_text，缺失时回退 blocked_reason",
  );
  assert.match(
    routingBlock,
    /snapshot\??\.needs_reload/,
    "结果区应依据 snapshot.needs_reload 判断待重载",
  );
  assert.match(routingBlock, /以网关当前已加载快照为准/, "待重载提示缺固定文案");
  assert.match(routingBlock, /加载于/, "待重载提示应带快照加载时间");
  assert.match(routingBlock, /数据库有变更待重载/, "待重载提示缺固定文案");

  // 命中只认 selected=true 且 selected_endpoint_id 非空。
  const hitAt = routingBlock.indexOf("会命中");
  assert.ok(hitAt >= 0, "候选表缺少「会命中」文案");
  const hitWindow = routingBlock.slice(Math.max(0, hitAt - 600), hitAt + 80);
  assert.match(hitWindow, /selected_endpoint_id/, "「会命中」必须同时要求 selected_endpoint_id 非空");
  assert.match(hitWindow, /\w+\.selected/, "「会命中」必须同时要求候选 selected=true");

  // 警示在结果上方。
  const warningAt = routingBlock.indexOf("以网关当前已加载快照为准");
  const summaryAt = routingBlock.indexOf("命中：");
  assert.ok(warningAt >= 0 && summaryAt >= 0, "缺少命中摘要或待重载提示");
  assert.ok(warningAt < summaryAt, "待重载提示应显示在结果上方");

  // 页面只依赖管理面接口，不依赖对话通道。
  assert.doesNotMatch(routingBlock, /\/api\/chat/, "预演页面不得依赖对话接口");
});

test("AC-1 预演结果类型补齐 reason_text、blocked_reason_text 与 snapshot", () => {
  assert.match(previewType, /reason_text\s*:\s*string/, "PreviewResult 缺 reason_text");
  assert.match(
    previewType,
    /blocked_reason_text\s*\??\s*:\s*(?:string\s*\|\s*null|null\s*\|\s*string|string)/,
    "候选类型缺 blocked_reason_text",
  );
  assert.match(
    previewType,
    /snapshot\s*\??\s*:\s*[^;]*null/,
    "PreviewResult 的 snapshot 应可空",
  );
  for (const field of ["loaded_at", "in_sync", "needs_reload", "changed_categories", "db_error_text"]) {
    assert.match(
      v12Source,
      new RegExp(`${field}\\s*\\??\\s*:`),
      `快照类型缺字段：${field}`,
    );
  }
});
