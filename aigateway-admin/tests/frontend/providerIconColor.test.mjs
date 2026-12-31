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

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const readSource = (relativePath) => {
  const full = join(sourceRoot, relativePath);
  assert.ok(existsSync(full), `缺少文件：src/${relativePath}`);
  return readFileSync(full, "utf8");
};

function callIndex(source, marker, from = 0) {
  const index = source.indexOf(marker, from);
  assert.ok(index >= 0, `缺少调用标记：${marker}`);
  return index;
}

const PROVIDER_VALUES = {
  id: "deepseek",
  name: "DeepSeek 新名",
  enabled: "true",
  logo: " sparkles ",
  logo_color: " #1f5fa8 ",
};

test("AC-1 对话接入方表单产出图标与品牌色字段且两线共用同一校验与确认链路", async () => {
  const outcome = await buildChatFormOutcome("plan_provider_upsert", PROVIDER_VALUES);
  assert.ok("ops" in outcome, outcome.notice);
  assert.equal(outcome.type, "pending");
  const op = outcome.ops[0];
  assert.equal(op.op, "provider.upsert");
  assert.equal(op.id, "deepseek");
  assert.equal(op.logo, "sparkles", "对话表单应裁剪并带上图标名");
  assert.equal(op.logo_color, "#1f5fa8", "对话表单应裁剪并带上品牌色");

  const editSheet = readSource("components/app/ProviderEditSheet.tsx");
  assert.match(editSheet, /validateForm\("provider_upsert", values\)/, "页面编辑抽屉提交前走同一 /api/forms/validate");
  assert.match(editSheet, /const values: Record<string, unknown> = \{[\s\S]*logo,[\s\S]*logo_color: color,/, "页面表单值使用同名 logo / logo_color 字段");
  assert.match(editSheet, /LOGO_GLYPHS\.map/, "页面图标从内置图形集选择");
  assert.match(editSheet, /onClick=\{\(\) => setLogo\(glyph\.name\)\}/, "选择内置图标写入图标名");
  assert.match(editSheet, /LOGO_COLORS\.map/, "页面提供品牌色预设");
  assert.match(editSheet, /onClick=\{\(\) => setLogoColor\(color\)\}/, "选择预设品牌色");
  assert.match(editSheet, /id="pv-color"[\s\S]*placeholder="也可以手填/, "品牌色可手输");
  assert.match(editSheet, /const validColor = logoColor && LOGO_COLOR_RE\.test\(logoColor\)/, "品牌色按 #RRGGBB 校验后才用于展示");
  assert.match(editSheet, /logoColor: mapped\.logo_color/, "服务端 logo_color 字段错误回填到品牌色输入");
  assert.match(editSheet, /fieldErrors\.logoColor \? \([\s\S]*role="alert"/, "非法品牌色在字段旁提示");
  assert.match(editSheet, /if \(logo\) op\.logo = logo;/, "页面提交只带非空图标名");
  assert.match(editSheet, /if \(color\) op\.logo_color = color;/, "页面提交只带非空品牌色");
  assert.match(editSheet, /op: "provider\.upsert"/, "页面与对话产出同一 provider.upsert 操作");

  const agentPanel = readSource("components/app/AgentPanel.tsx");
  const validateAt = callIndex(agentPanel, "validateForm(actionKind, values)");
  const buildAt = callIndex(agentPanel, "buildChatFormOutcome(name, values, defaults)");
  assert.ok(validateAt < buildAt, "对话提交先经服务端校验再拼 ops");
  assert.match(agentPanel, /setFieldErrors\(errors\)/, "对话校验失败按字段回填");
  assert.match(agentPanel, /<A2uiSurface[^>]*errors=\{fieldErrors\}/, "字段错误传给 A2UI 表单");
  const surface = readSource("components/app/a2ui/A2uiSurface.tsx");
  assert.match(surface, /const fieldError = fieldErrors\[field\.name\]/, "对话表单按字段名取出错误");
  assert.match(surface, /aria-invalid=\{fieldError \? true : undefined\}/, "非法字段标记 aria-invalid");
  assert.match(surface, /role="alert"[\s\S]*\{fieldError\}/, "对话字段旁展示字段级错误");

  for (const path of ["pages/Providers.tsx", "pages/ProviderDetail.tsx"]) {
    const page = readSource(path);
    assert.match(page, /<ProviderEditSheet[\s\S]*onSubmit=\{\(ops, form\) => \{[\s\S]*?setPending\(\{[\s\S]*?\bform\b[\s\S]*?\}\)/, `${path} 编辑器提交带表单值进确认框`);
    assert.match(page, /<PlanApplyDialog[\s\S]*form=\{pending\?\.form \?\? null\}/, `${path} 确认框带表单声明`);
  }
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /planChange\(ops, title, proposalId, form\)/, "计划请求带表单声明走 /api/change/plan");
  assert.match(dialog, /<ActionConfirmDialog/, "确认卡复用共享 ActionConfirmDialog（#235/#431）");
  const confirmAt = callIndex(dialog, "const runApply = async");
  const applyAt = callIndex(dialog, "applyChange(");
  assert.ok(confirmAt > 0 && applyAt > confirmAt, "只有确认后才调用 /api/change/apply");
  const effectChunk = dialog.slice(callIndex(dialog, "useEffect(() => {"), confirmAt);
  assert.match(effectChunk, /planChange\(ops, title, proposalId, form\)/, "打开确认框只做只读计划");
  assert.doesNotMatch(effectChunk, /applyChange\(/, "打开或取消确认框不发送写请求，取消零变化");
});

test("AC-2 清空图标品牌色两线都不带字段且列表回落默认样式不空白", async () => {
  const cleared = await buildChatFormOutcome("plan_provider_upsert", {
    id: "deepseek",
    name: "DeepSeek",
    enabled: "true",
    logo: "   ",
    logo_color: " ",
  });
  assert.ok("ops" in cleared, cleared.notice);
  const op = cleared.ops[0];
  assert.equal("logo" in op, false, "对话清空图标时不带 logo（整行替换写空）");
  assert.equal("logo_color" in op, false, "对话清空品牌色时不带 logo_color（整行替换写空）");

  const editSheet = readSource("components/app/ProviderEditSheet.tsx");
  assert.match(editSheet, /logo: provider\.logo \?\? ""/, "页面回填图标为空时用空串");
  assert.match(editSheet, /logoColor: provider\.logo_color \?\? ""/, "页面回填品牌色为空时用空串");
  assert.match(editSheet, /onClick=\{\(\) => setLogo\(""\)\}/, "页面选「自动」清空图标");
  assert.match(editSheet, /onClick=\{\(\) => setLogoColor\(""\)\}/, "页面选「不设品牌色」清空品牌色");
  assert.match(editSheet, /const validColor = logoColor && LOGO_COLOR_RE\.test\(logoColor\) \? logoColor : "";/, "页面预览非法/空品牌色回落默认样式");

  const logo = readSource("components/app/ProviderLogo.tsx");
  assert.match(logo, /const Icon = logo \? LOGO_GLYPHS\.find\(\(glyph\) => glyph\.name === logo\)\?\.Icon : undefined;/, "未设置或未知图标按名字查表失败回退");
  assert.match(logo, /const color = logoColor && LOGO_COLOR_RE\.test\(logoColor\) \? logoColor : undefined;/, "未设置或非法品牌色不进入 style");
  assert.match(logo, /const initial = Array\.from\(\(name \?\? ""\)\.trim\(\)\)\[0\] \?\? "·";/, "无图标时取名称首字，空名称显示圆点不空白");
  assert.match(logo, /\{Icon \? <Icon className="size-3" strokeWidth=\{2\} \/> : initial\}/, "有图标画图形，否则显示首字");
  assert.match(logo, /!color && \(Icon \? "bg-primary\/85" : "bg-foreground\/10 text-foreground"\)/, "未设品牌色使用默认底色");
  assert.match(logo, /style=\{color \? \{ backgroundColor: color \} : undefined\}/, "合法品牌色作为底色展示");
  assert.doesNotMatch(logo, /<img\b|fetch\(|https?:\/\//, "图标是内置图形或首字，不发请求、不存图片地址");

  for (const path of ["pages/Providers.tsx", "pages/ProviderDetail.tsx"]) {
    const page = readSource(path);
    assert.match(
      page,
      /<ProviderLogo[\s\S]{0,200}logo=\{provider\.logo\}[\s\S]{0,200}logoColor=\{provider\.logo_color\}/,
      `${path} 列表/详情按保存的图标与品牌色展示`,
    );
  }
});
