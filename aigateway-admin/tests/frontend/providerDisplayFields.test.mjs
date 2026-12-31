import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { sortProviders } = await import("../../src/lib/providers.ts");

const adminRoot = join(fileURLToPath(new URL("../..", import.meta.url)));
const sourceRoot = join(adminRoot, "src");

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 src/${relativePath}`);
  return readFileSync(full, "utf8");
}

function readRepo(relativePath) {
  const full = join(adminRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少仓库文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

// 议题 #202：维护接入方展示属性、排序与启停（AC-1 / AC-2）。
// 页面与对话两线共用字段规格、校验与确认/重载链路；页面开放「模板类型」字段为实现阶段小缺口，
// 本文件对应断言先在 main 上失败（RED），实现补齐后转绿。
const PROVIDER_VALUES = {
  id: "deepseek",
  name: "DeepSeek 备用",
  enabled: "false",
  logo: "sparkles",
  logo_color: "#4d6bfe",
  type: "custom",
  website: "https://www.deepseek.com",
  api_key_url: "https://platform.deepseek.com/api_keys",
  sort_order: "5",
};

test("AC-1 对话接入方写表单维护展示属性、排序与启停，产出完整 provider.upsert / provider.disable", async () => {
  const outcome = await buildChatFormOutcome("plan_provider_upsert", PROVIDER_VALUES, {
    credential_ref: "DEEPSEEK_API_KEY",
  });
  assert.equal(outcome.type, "pending");
  assert.deepEqual(outcome.ops, [
    {
      op: "provider.upsert",
      id: "deepseek",
      name: "DeepSeek 备用",
      credential_ref: "DEEPSEEK_API_KEY",
      enabled: false,
      logo: "sparkles",
      logo_color: "#4d6bfe",
      type: "custom",
      website: "https://www.deepseek.com",
      api_key_url: "https://platform.deepseek.com/api_keys",
      sort_order: 5,
    },
  ]);

  // 清空可选项时不带旧值（整行替换由网关执行），枚举与排序按表单输入落库。
  const cleared = await buildChatFormOutcome(
    "plan_provider_upsert",
    { ...PROVIDER_VALUES, enabled: "true", logo: "", logo_color: "", website: "", api_key_url: "", sort_order: "" },
    { credential_ref: "DEEPSEEK_API_KEY" }
  );
  assert.ok("ops" in cleared, cleared.notice);
  const clearedOp = cleared.ops[0];
  for (const key of ["logo", "logo_color", "website", "api_key_url", "sort_order"]) {
    assert.equal(key in clearedOp, false, `清空 ${key} 后不应再带旧值`);
  }
  assert.equal(clearedOp.enabled, true);

  const disable = await buildChatFormOutcome("plan_provider_disable", { id: "deepseek" });
  assert.deepEqual(disable, {
    type: "pending",
    title: "对话表单：停用接入方 deepseek",
    ops: [{ op: "provider.disable", id: "deepseek" }],
  });

  const configForms = readRepo("server/chat/forms/config_forms.py");
  const start = configForms.indexOf('"provider_upsert": {');
  const end = configForms.indexOf('"provider_set_secret": {', start + 1);
  assert.ok(start >= 0 && end > start, "config_forms.py 缺少 provider_upsert 表单定义");
  const providerBlock = configForms.slice(start, end);
  const chatFields = [...providerBlock.matchAll(/_field\("([a-z_]+)"/g)].map((match) => match[1]);
  for (const key of ["id", "name", "enabled", "logo", "logo_color", "type", "website", "api_key_url", "sort_order"]) {
    assert.ok(chatFields.includes(key), `对话接入方表单缺少字段 ${key}`);
  }
});

test("AC-1 页面编辑抽屉开放模板类型字段，并接入既有校验与 provider.upsert", () => {
  const sheet = readSource("components/app/ProviderEditSheet.tsx");
  assert.match(sheet, /const \[type,\s*setType\]\s*=\s*useState\(/, "编辑抽屉应有可编辑的模板类型状态");
  assert.match(sheet, /initialValues[\s\S]*?type:\s*provider\.type/, "打开抽屉时回显当前模板类型");
  assert.match(
    sheet,
    /isFormDirty\(open,\s*initialValues,\s*\{[^}]*\btype\b[^}]*\}\)/s,
    "模板类型改动应计入未保存改动"
  );

  const typeAt = sheet.indexOf('id="pv-type"');
  assert.ok(typeAt >= 0, "编辑抽屉应保留模板类型字段");
  const fieldStart = sheet.lastIndexOf("<FormField", typeAt);
  const fieldEnd = sheet.indexOf("</FormField>", typeAt);
  assert.ok(fieldStart >= 0 && fieldEnd > typeAt, "模板类型字段应由 FormField 包裹");
  const typeField = sheet.slice(fieldStart, fieldEnd + "</FormField>".length);
  assert.doesNotMatch(typeField, /\bdisabled\b/, "模板类型字段必须可编辑（AC-1 页面线）");
  assert.match(typeField, /value=\{type\}/, "模板类型输入应绑定编辑状态");
  assert.match(typeField, /setType\(/, "模板类型输入应可修改状态");
  assert.match(typeField, /error=\{fieldErrors\.type\}/, "模板类型校验错误应回填到字段");

  assert.match(sheet, /type:\s*mapped\.type/, "服务端 type 字段错误应映射到表单字段");
  const valuesStart = sheet.indexOf("const values");
  const valuesEnd = sheet.indexOf("};", valuesStart);
  assert.ok(valuesStart >= 0 && valuesEnd > valuesStart, "编辑抽屉应组装提交校验的 values");
  const valuesBlock = sheet.slice(valuesStart, valuesEnd);
  assert.match(valuesBlock, /\btype:/, "提交校验的 values 应包含模板类型");
  assert.doesNotMatch(valuesBlock, /provider\.type/, "提交校验的 values 应使用编辑后的模板类型");
  assert.doesNotMatch(
    sheet,
    /if \(provider\.type\) op\.type = provider\.type/,
    "provider.upsert 应使用编辑后的模板类型而不是旧值"
  );
  assert.match(sheet, /op\.type\s*=\s*(?!provider\.type)[^;]+;/, "provider.upsert 应写入编辑后的模板类型");
  assert.doesNotMatch(sheet, /编号与类型建好后不可改|类型建好后不可改/, "提示文案不应再说模板类型不可改");
});

test("AC-1 两线接入方字段同源，列表/详情按排序展示名称、模板类型、官网、取密钥与启停", () => {
  const sheet = readSource("components/app/ProviderEditSheet.tsx");
  assert.match(sheet, /validateForm\("provider_upsert", values\)/, "页面提交前走共用 /api/forms/validate");
  assert.match(sheet, /onSubmit\(\[op\], \{ kind: "provider_upsert", values \}\)/, "页面把表单值一并交给确认框复核");
  for (const mapping of ["name: mapped.name", "logoColor: mapped.logo_color", "sort: mapped.sort_order", "website: mapped.website", "apiKeyUrl: mapped.api_key_url"]) {
    assert.ok(sheet.includes(mapping), `页面校验错误应映射到字段：${mapping}`);
  }
  for (const key of ["name", "enabled", "logo", "logo_color", "type", "website", "api_key_url", "sort_order"]) {
    assert.ok(sheet.includes(key), `页面编辑抽屉缺少与对话一致的字段 ${key}`);
  }

  const sorted = sortProviders([
    { id: "b", name: "Beta", sort_order: 2 },
    { id: "a", name: "Alpha", sort_order: null },
    { id: "c", name: "Gamma", sort_order: 1 },
    { id: "d", name: "Delta", sort_order: 2 },
  ]);
  assert.deepEqual(sorted.map((item) => item.id), ["c", "b", "d", "a"], "列表按 sort_order 升序、未填排后、同序按名称");

  for (const page of ["pages/Providers.tsx", "pages/ProviderDetail.tsx"]) {
    const source = readSource(page);
    assert.match(source, /presetName\(presets, provider\.type\)/, `${page} 展示模板类型`);
    assert.match(source, /href=\{provider\.website\}/, `${page} 提供官网入口`);
    assert.match(source, /href=\{provider\.api_key_url\}/, `${page} 提供取密钥入口`);
    assert.ok(source.includes("已停用"), `${page} 展示停用状态文字`);
    if (page === "pages/Providers.tsx") {
      assert.match(source, /sortProviders\(/, "接入方列表按排序字段展示");
    }
  }
});

test("AC-1 取消零变化：页面编辑抽屉与确认框取消只关闭，不提交或应用", () => {
  const sheet = readSource("components/app/ProviderEditSheet.tsx");
  assert.equal((sheet.match(/onSubmit\(/g) ?? []).length, 1, "编辑抽屉只有预览提交一处会触发确认框");
  assert.match(sheet, /<FormSheetCancel \/>/, "编辑抽屉取消走 FormSheet 受控关闭，不触发提交");
  assert.equal(sheet.includes("applyChange("), false, "编辑抽屉不直接应用变更");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  const sharedDialog = readSource("components/app/ActionConfirmDialog.tsx");
  assert.equal((dialog.match(/applyChange\(/g) ?? []).length, 1, "确认框只有确认操作会调用 applyChange");
  assert.match(dialog, /<ActionConfirmDialog/, "确认框复用共享 ActionConfirmDialog（#235/#431）");
  assert.match(
    sharedDialog,
    /onClick=\{\(\) => onOpenChange\(false\)\}\s*disabled=\{running\}\s*>\s*取消\s*<\/Button>/,
    "取消只关闭确认框，不触达应用"
  );
  for (const page of ["pages/Providers.tsx", "pages/ProviderDetail.tsx", "components/app/AgentPanel.tsx"]) {
    const source = readSource(page);
    assert.equal(source.includes("applyChange("), false, `${page} 不在确认框外直接应用变更`);
    assert.match(source, /<PlanApplyDialog/, `${page} 使用统一确认框`);
  }
});

test("AC-2 两线重载口径一致：仅展示字段免重载、启停/改名需重载并走待重载闭环", () => {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  const sharedDialog = readSource("components/app/ActionConfirmDialog.tsx");
  const changeResult = readSource("lib/changeResult.ts");
  assert.match(dialog, /report\.reload_required/, "确认卡按网关报告决定是否重载");
  assert.ok(dialog.includes("需要，应用后会自动重载"), "需重载时确认卡明确提示");
  assert.ok(dialog.includes("不需要重载"), "仅展示字段变动时确认卡明确不需重载");
  assert.match(dialog, /confirmCardReady\s*\(\s*whatLine\s*,\s*modelLine\s*,\s*reloadLine\s*\)/, "确认卡三项门禁保持");
  assert.match(changeResult, /export function reloadDisplayFromApply\(/, "落库结果与重载结果分开显示（#235 共享结果库）");
  assert.match(changeResult, /export function reloadDisplayAfterRetry\(/, "重载失败重试结果回写结果卡（#235 共享结果库）");
  assert.ok(sharedDialog.includes("已落库、未重载"), "重载失败明确显示已落库、未重载");
  assert.ok(sharedDialog.includes("重试重载"), "重载失败提供重试入口");
  assert.match(dialog, /<ActionConfirmDialog/, "确认框复用共享 ActionConfirmDialog（#235/#431）");
  assert.match(dialog, /onRetryReload=\{retryAfterFailure\}/, "重载失败重试回调由共享确认卡触发");

  for (const page of ["pages/Providers.tsx", "pages/ProviderDetail.tsx"]) {
    const source = readSource(page);
    assert.match(source, /op: "provider\.disable"/, `${page} 停用走 provider.disable`);
    assert.match(source, /function enableOp\(provider: Provider\)/, `${page} 启用走整行 provider.upsert`);
    const enableStart = source.indexOf("function enableOp(provider: Provider)");
    const enableEnd = source.indexOf("return op;", enableStart);
    const enableBlock = source.slice(enableStart, enableEnd);
    for (const key of ["provider.name", "provider.credential_ref", "provider.logo", "provider.logo_color", "provider.type", "provider.website", "provider.api_key_url", "provider.sort_order"]) {
      assert.ok(enableBlock.includes(key), `${page} 启用时原样带回 ${key}，避免清空展示字段`);
    }
    assert.match(source, /<PlanApplyDialog/, `${page} 与对话共用同一确认/重载框`);
  }

  const agent = readSource("components/app/AgentPanel.tsx");
  assert.match(agent, /<PlanApplyDialog/, "对话线使用同一确认/重载框");

  const pending = readSource("pages/Pending.tsx");
  assert.match(pending, /snapshot\.in_sync/, "待重载页按网关快照 in_sync 判断状态");
  assert.ok(pending.includes("待重载"), "待重载页显示待重载状态文字");
  assert.ok(pending.includes("已同步"), "待重载页显示已同步状态文字");
  assert.ok(pending.includes("立即重载"), "待重载页提供立即重载入口");
});
