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

// 议题 #76：模型组属性 / 发布可见性变更确认卡的影响面贴合展示。
// 实现落点：src/lib/impact.ts（describeModelImpact 模型组分支 + modelGroupChangeLines 摘要）
// 与 src/components/app/ChangeDiff.tsx 的 ChangeImpact 模型组分支。
const impactModule = await import("../../src/lib/impact.ts");
const { confirmCardReady, describeModelImpact } = impactModule;

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function exported(name) {
  const value = impactModule[name];
  assert.equal(typeof value, "function", `src/lib/impact.ts 尚未导出纯函数 ${name}`);
  return value;
}

const available = (patch = {}) => ({
  available: true,
  model_groups: [],
  organizations: [],
  keys: 0,
  ...patch,
});

const baseGroup = {
  id: "m-alpha",
  display_name: "Alpha",
  description: "说明",
  published: true,
  default_context_window: 128000,
  default_max_output_tokens: 8192,
  sort_strategy: "priority",
  sort_order: 10,
  visibility_mode: "all",
  visible_orgs: [],
};

const groupRow = (before, after, id = "m-alpha") => ({
  op: "model_group.upsert",
  id,
  before,
  after,
});

function changeLines(changes) {
  return exported("modelGroupChangeLines")(changes);
}

test("AC-1 模型组变更解释为模型组属性/发布可见性变化，不落入通用空文案", () => {
  for (const op of ["model_group.upsert"]) {
    const line = describeModelImpact(available({ keys: 0 }), [{ op, id: "m-alpha" }]);
    assert.ok(line.trim().length > 0, `${op} 影响面说明不得为空`);
    assert.match(line, /模型组/, `${op}: ${line}`);
    assert.match(line, /不直接改变客户端模型路由/, `${op}: ${line}`);
    assert.doesNotMatch(line, /没有匹配的模型组/, `${op} 不得落入通用空文案：${line}`);
    assert.doesNotMatch(line, /不涉及客户端模型/, `${op} 不得落入通用空文案：${line}`);
  }
  // 非模型组、无匹配模型组的历史分支保持原样（公共文案不误伤）
  assert.match(describeModelImpact(available(), [{ op: "endpoint.disable" }]), /没有匹配的模型组/);
  // 影响面不可用时仍返回空字符串（公共门禁不变）
  assert.equal(describeModelImpact(available({ available: false }), [{ op: "model_group.upsert" }]), "");
});

test("AC-1 模型组三项齐备可确认，影响面不可用时仍不给确认", () => {
  const changes = [{ op: "model_group.upsert", id: "m-alpha" }];
  const modelLine = describeModelImpact(available(), changes);
  const whatLine = "1 条——模型组 修改 m-alpha";
  assert.equal(confirmCardReady(whatLine, modelLine, "需要，应用后会自动重载"), true);
  const blocked = describeModelImpact(available({ available: false }), changes);
  assert.equal(blocked, "");
  assert.equal(confirmCardReady(whatLine, blocked, "需要，应用后会自动重载"), false);
});

test("AC-1 仅模型组属性变更（展示名/简介/上限/排序）不列发布或可见前后", () => {
  const before = { ...baseGroup, published: false, visibility_mode: "selected", visible_orgs: ["org-a"] };
  const after = {
    ...before,
    display_name: "Alpha 2",
    description: "新说明",
    default_context_window: 200000,
    default_max_output_tokens: 16384,
    sort_strategy: "alphabetical",
    sort_order: 20,
  };
  assert.deepEqual(changeLines([groupRow(before, after)]), []);
  assert.deepEqual(changeLines([]), []);
});

test("AC-1 发布状态变化按 before→after 列出", () => {
  const lines = changeLines([
    groupRow({ ...baseGroup, published: false }, { ...baseGroup, published: true }),
  ]);
  assert.equal(lines.length, 1, JSON.stringify(lines));
  const line = lines[0];
  assert.match(line, /对外发布/);
  assert.match(line, /未发布/);
  assert.match(line, /已发布/);
  assert.match(line, /→/);
  assert.ok(line.indexOf("未发布") < line.indexOf("已发布"), `改前在前：${line}`);

  const reverse = changeLines([
    groupRow({ ...baseGroup, published: true }, { ...baseGroup, published: false }),
  ]);
  assert.equal(reverse.length, 1, JSON.stringify(reverse));
  assert.match(reverse[0], /已发布/);
  assert.match(reverse[0], /未发布/);
  assert.ok(reverse[0].indexOf("已发布") < reverse[0].indexOf("未发布"), `改前在前：${reverse[0]}`);
});

test("AC-1 可见性与可见组织变化按 before→after 列出", () => {
  // 仅可见组织名单变化
  const orgsLines = changeLines([
    groupRow(
      { ...baseGroup, visibility_mode: "selected", visible_orgs: ["org-a"] },
      { ...baseGroup, visibility_mode: "selected", visible_orgs: ["org-b", "org-c"] },
    ),
  ]);
  assert.equal(orgsLines.length, 1, JSON.stringify(orgsLines));
  assert.match(orgsLines[0], /可见组织/);
  assert.match(orgsLines[0], /org-a/);
  assert.match(orgsLines[0], /org-b/);
  assert.match(orgsLines[0], /org-c/);
  assert.match(orgsLines[0], /→/);
  assert.ok(orgsLines[0].indexOf("org-a") < orgsLines[0].indexOf("org-b"), `改前在前：${orgsLines[0]}`);

  // 仅可见性模式变化（全部 ↔ 仅选定组织）
  const modeLines = changeLines([
    groupRow({ ...baseGroup, visibility_mode: "all", visible_orgs: [] }, { ...baseGroup, visibility_mode: "selected", visible_orgs: [] }),
  ]);
  assert.equal(modeLines.length, 1, JSON.stringify(modeLines));
  assert.match(modeLines[0], /可见性/);
  assert.match(modeLines[0], /所有组织可见/);
  assert.match(modeLines[0], /仅选定组织可见/);
  assert.match(modeLines[0], /→/);

  // 发布与可见性同时变化：三项都列出
  const both = changeLines([
    groupRow(
      { ...baseGroup, published: false, visibility_mode: "all", visible_orgs: [] },
      { ...baseGroup, published: true, visibility_mode: "selected", visible_orgs: ["org-a"] },
    ),
  ]);
  assert.equal(both.length, 3, JSON.stringify(both));
  assert.ok(both.some((line) => /对外发布/.test(line)));
  assert.ok(both.some((line) => /可见性/.test(line)));
  assert.ok(both.some((line) => /可见组织/.test(line)));
  for (const line of both) assert.match(line, /→/, line);

  // 切回全部组织：可见组织列出去名单前的值到「无」
  const backToAll = changeLines([
    groupRow(
      { ...baseGroup, visibility_mode: "selected", visible_orgs: ["org-a"] },
      { ...baseGroup, visibility_mode: "all", visible_orgs: [] },
    ),
  ]);
  const orgBack = backToAll.find((line) => /可见组织/.test(line));
  assert.ok(orgBack, JSON.stringify(backToAll));
  assert.match(orgBack, /org-a/);
  assert.match(orgBack, /无/);
  assert.match(orgBack, /→/);
});

test("AC-1 新建模型组 before=null 按「无 → 当前值」展示，不伪造改前值", () => {
  const after = { ...baseGroup, published: true, visibility_mode: "selected", visible_orgs: ["org-a"] };
  const lines = changeLines([groupRow(null, after)]);
  assert.equal(lines.length, 3, JSON.stringify(lines));
  const text = lines.join("\n");
  assert.match(text, /对外发布/);
  assert.match(text, /已发布/);
  assert.match(text, /可见性/);
  assert.match(text, /仅选定组织可见/);
  assert.match(text, /可见组织/);
  assert.match(text, /org-a/);
  for (const line of lines) {
    assert.match(
      line,
      /(无\s*→\s*\S+|新增[：:]\s*\S+)/,
      `新建行要按「无 → 当前值」或「新增：当前值」展示：${line}`,
    );
  }
  assert.doesNotMatch(text, /未发布/, "新建不得伪造改前发布状态");
  assert.doesNotMatch(text, /所有组织可见/, "新建不得伪造改前可见性");
});

test("AC-1 确认卡前端接线：ChangeImpact 模型组分支使用共享摘要且不展示通用计数空文案", () => {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /describeModelImpact\s*\(\s*impact\s*,\s*changes\s*\)/, "确认卡影响面行继续复用 describeModelImpact");
  // D1：真实确认卡优先使用服务端 /api/change/plan 的 confirm.model_groups（不再只靠 fallbackConfirm）
  assert.match(dialog, /confirmInfo = segmentReady \? \(confirm \?\? fallbackConfirm\) : null/, "真实确认卡使用服务端 confirm 投影");
  assert.match(dialog, /confirm=\{confirmInfo\}/, "ActionConfirmDialog 接收真实 confirmInfo");
  // O1：计划被 422 拒绝时退出加载态并经 previewError 展示服务端字段与原因，不生成计划不落库
  assert.match(
    dialog,
    /\.catch\(\(e: Error\) => \{[\s\S]{0,260}?setPlanError\(e\.message\)[\s\S]{0,260}?setReportKey\(segmentKey\)[\s\S]{0,120}?setLoading\(false\)/,
    "计划失败（422）也置 reportKey 退出加载态并保留服务端错误",
  );
  assert.match(dialog, /previewError=\{planError\}/, "服务端错误经 previewError 传给共享确认卡");
  assert.match(dialog, /extraDisabled=\{!report\?\.ok[\s\S]{0,160}?\}/, "计划失败（report 为空）时确认按钮禁用，不落库");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(shared, /!loading && previewError \?/, "ActionConfirmDialog 退出 loading 后展示 previewError");
  assert.match(shared, /!loading && !previewError && !done \?/, "演示确认区在 previewError 时不显示");

  const source = readSource("components/app/ChangeDiff.tsx");
  assert.match(
    source,
    /import\s*\{[^}]*modelGroupChangeLines[^}]*\}\s*from\s*["'][^"']*lib\/impact["']/,
    "ChangeImpact 应复用 src/lib/impact.ts 的 modelGroupChangeLines 摘要",
  );
  assert.ok(source.includes("不直接改变客户端模型路由"), "ChangeImpact 模型组分支应展示贴合说明");
  const branchAt = source.search(/startsWith\(\s*["']model_group\./);
  assert.ok(branchAt >= 0, "ChangeImpact 缺少全部模型组操作的独立分支");
  const summaryAt = source.indexOf("modelGroupChangeLines(changes)", branchAt);
  assert.ok(summaryAt > branchAt, "模型组分支应调用 modelGroupChangeLines(changes)");
  const genericAt = source.indexOf("影响客户端模型", summaryAt);
  assert.ok(genericAt === -1 || summaryAt < genericAt, "模型组分支必须早于通用模型/组织/密钥计数展示");
  const branchText = source.slice(branchAt, genericAt === -1 ? source.length : genericAt);
  assert.doesNotMatch(branchText, /不涉及任何客户端模型|没有匹配的模型组/, "模型组分支不得出现通用空文案");
  assert.doesNotMatch(
    branchText,
    /impact\.keys|models\.length|organizations\.length|affectedModels/,
    "模型组分支不得展示或伪造受影响模型组/组织/密钥数量",
  );
});

test("AC-1 页面线与对话线共用同一确认卡与模型组操作口径", () => {
  const governance = readSource("pages/Governance.tsx");
  assert.ok(governance.includes('op: "model_group.upsert"'), "治理页模型组表单应产出 model_group.upsert");
  assert.ok(governance.includes("<PlanApplyDialog"), "治理页模型组保存应走同一确认卡");
  const panel = readSource("components/app/AgentPanel.tsx");
  assert.ok(panel.includes("<PlanApplyDialog"), "ChatUI 应使用同一确认卡");
  const formOps = readSource("lib/chatFormOps.ts");
  assert.ok(formOps.includes("model_group_upsert"), "ChatUI 模型组写表单应走 model_group_upsert 操作构建");
  assert.ok(formOps.includes('op: "model_group.upsert"'), "ChatUI 模型组写表单应产出 model_group.upsert");
});
