import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { registerHooks } from "node:module";

// 议题 #124：统计时区保存后自动重载并重建用量日汇总（前端纯函数与接线）。
// 新模块导出缺失时按用例失败，不拖垮其余前端测试。
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

let buildChatFormOutcome = null;
try {
  ({ buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts"));
} catch {
  buildChatFormOutcome = null;
}

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const RETRY_MESSAGE = "统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建";

test("重建阻塞提示文案：概览、用量汇总、健康与密钥库改为引导重试，错误码不变", () => {
  for (const file of ["pages/Overview.tsx", "pages/UsageSummary.tsx", "pages/Health.tsx", "lib/keys.ts"]) {
    const source = readSource(file);
    assert.match(source, /usage_summary_rebuild_required/, `${file} 必须保留原错误码`);
    assert.ok(source.includes(RETRY_MESSAGE), `${file} 缺少新的重试提示文案`);
    assert.ok(!source.includes("admin rebuild-usage-daily"), `${file} 不应再指引手工运行重建命令`);
  }
  const usage = readSource("lib/usage.ts");
  const tzStart = usage.indexOf("export type UsageTimezoneInfo");
  assert.ok(tzStart >= 0, "usage.ts 缺少 UsageTimezoneInfo 类型");
  const tzType = usage.slice(tzStart, usage.indexOf("};", tzStart));
  assert.match(tzType, /rebuilding\s*:\s*boolean/, "UsageTimezoneInfo 需要 rebuilding 字段");
  assert.ok(usage.includes("/api/system/usage-rebuild"), "usage.ts 需要提供重试重建接口地址");
  assert.match(
    usage,
    /export\s+(?:async\s+)?function\s+rebuildUsageDaily\b|export\s+const\s+rebuildUsageDaily\b/,
    "usage.ts 需要导出 rebuildUsageDaily",
  );
});

test("系统信息页统计时区卡片与共用重建确认框：进行中、禁用、重试与取消不发请求", () => {
  const system = readSource("pages/System.tsx");
  const start = system.indexOf("function UsageTimezoneCard(");
  assert.ok(start >= 0, "System.tsx 缺少 UsageTimezoneCard");
  const end = system.indexOf("function formatBytes(", start);
  assert.ok(end > start, "找不到 UsageTimezoneCard 的结束位置");
  const card = system.slice(start, end);
  assert.ok(card.includes("重试重建日汇总"), "待重建时需要有「重试重建日汇总」按钮");
  assert.ok(card.includes("UsageRebuildConfirmDialog"), "统计时区卡片需要挂载共用重建确认框");
  assert.ok(card.includes("rebuilding"), "卡片需要读取 rebuilding 状态");
  assert.match(card, /(?:进行中|重建中|正在重建)/, "重建进行中需要显示明确状态文字");
  assert.match(card, /Loader2/, "重建进行中需要使用加载图标");
  assert.ok(!card.includes("admin rebuild-usage-daily"), "卡片不再指引手工运行重建命令");
  assert.ok(!/运行 admin rebuild/.test(card), "卡片不再指引手工运行重建命令");
  assert.match(card, /disabled=\{[^}]*(?:rebuild|rebuilding|busy|working|running)[^}]*\}/i, "进行中需要禁用保存与重试按钮");

  const dialogPath = "components/app/UsageRebuildConfirmDialog.tsx";
  assert.equal(existsSync(join(sourceRoot, dialogPath)), true, "缺少共用重建确认框组件");
  const dialog = readSource(dialogPath);
  for (const phrase of ["当前配置", "已生成", "全量重建", "不可用", "备份", "重试重建"]) {
    assert.ok(dialog.includes(phrase), `重建确认框缺少说明：${phrase}`);
  }
  assert.ok(dialog.includes("Dialog"), "重建确认框需要复用既有 Dialog");
  assert.ok(dialog.includes("Loader2"), "加载态需要加载图标");
  assert.match(dialog, /rebuildUsageDaily\s*\(/, "确认后调用共用重建接口");
  assert.match(dialog, /disabled=\{[^}]*loading/i, "加载中需要禁用按钮");
  assert.match(dialog, /onClick=\{\(\)\s*=>\s*void\s+confirm\(\)\}/, "只有点击确认才发起重建请求，关闭/取消不发请求");
});

test("PlanApplyDialog 统计时区结果与重试：重载与重建分开显示、失败不伪装成功", () => {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.ok(dialog.includes("应用后会自动重载并重建用量日汇总"), "确认卡需要写明统计时区会自动重载并重建");
  assert.ok(dialog.includes("正在保存时区、重载网关并重建用量日汇总…"), "应用进行中文案需要覆盖保存、重载与重建");
  assert.ok(dialog.includes("已保存统计时区、网关已重载、日汇总已按"), "成功结果卡需要写明已保存、已重载并按新时区重建");
  assert.ok(dialog.includes("已保存时区并已重载网关，但日汇总重建失败"), "重建失败不能显示成成功");
  assert.ok(dialog.includes("重试重建"), "重建失败需要「重试重建」按钮");
  assert.ok(dialog.includes("重试重载并重建"), "重载失败需要「重试重载并重建」按钮");
  assert.match(dialog, /result\??\.rebuild/, "结果卡需要按 rebuild 字段展示");
  assert.match(dialog, /rebuildUsageDaily\s*\(/, "重试按钮调用共用重试重建接口");

  const changes = readSource("lib/changes.ts");
  const applyStart = changes.indexOf("export type ApplyResult");
  assert.ok(applyStart >= 0, "changes.ts 缺少 ApplyResult");
  const applyType = changes.slice(applyStart, changes.indexOf("};", applyStart));
  assert.match(applyType, /rebuild\??\s*:/, "ApplyResult 需要可选 rebuild 字段");
  for (const key of ["required", "attempted", "ok", "detail", "offset_minutes", "timezone_label", "events"]) {
    assert.match(applyType, new RegExp(`\\b${key}\\b`), `ApplyResult.rebuild 缺少字段 ${key}`);
  }
});

test("对话重建表单与确认框接线：usage_rebuild 直连确认框、取消不改数据", async () => {
  assert.equal(typeof buildChatFormOutcome, "function", "chatFormOps 无法加载");
  assert.deepEqual(
    await buildChatFormOutcome("plan_usage_rebuild", {}),
    { type: "usageRebuild" },
    "usage_rebuild 表单提交应直连重建确认框结果路由",
  );
  const agent = readSource("components/app/AgentPanel.tsx");
  assert.ok(agent.includes("UsageRebuildConfirmDialog"), "对话面板需要挂载共用重建确认框");
  assert.match(agent, /outcome\.type\s*===\s*["']usageRebuild["']/, "对话需要处理 usageRebuild 结果路由");
  assert.match(agent, /<UsageRebuildConfirmDialog\b/, "对话面板需要渲染共用重建确认框");
  const ops = readSource("lib/chatFormOps.ts");
  assert.match(ops, /usage_rebuild/, "chatFormOps 需要接入 usage_rebuild 表单");
  const dialog = readSource("components/app/UsageRebuildConfirmDialog.tsx");
  assert.match(dialog, /rebuildUsageDaily\s*\(/, "对话与页面共用同一个重试重建接口");
});

test("对话修改统计时区表单仍产出共用变更计划（历史守卫）", async () => {
  assert.equal(typeof buildChatFormOutcome, "function", "chatFormOps 无法加载");
  assert.deepEqual(
    await buildChatFormOutcome("plan_setting_upsert", { key: "usage.day_offset", value: " +08:00 " }),
    {
      type: "pending",
      title: "对话表单：修改统计时区",
      ops: [{ op: "setting.upsert", key: "usage.day_offset", value: "+08:00" }],
    },
  );
  const empty = await buildChatFormOutcome("plan_setting_upsert", { key: "usage.day_offset", value: " " });
  assert.equal(empty.type, "notice");
  assert.ok(empty.text.includes("UTC"));
});
