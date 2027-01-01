import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #199：新建与改名组织（页面与对话核心流程）。
// 设计：docs/design/199-新建与改名组织.md。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

test("AC-3 对话组织改名/恢复原样带回隐藏联系人并提交模型上限，新建不伪造联系人", async () => {
  const renamed = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", name: "财务一部", cost_center: "CC-1001", models: "m-alpha" },
    { contact_name: "  张三  ", contact_email: "legacy@@bad", models_supported: "1" },
    deps
  );
  assert.equal(renamed.type, "pending");
  assert.deepEqual(
    renamed.ops,
    [
      {
        op: "org.upsert",
        id: "org-a",
        kind: "internal",
        enabled: true,
        name: "财务一部",
        cost_center: "CC-1001",
        contact_name: "  张三  ",
        contact_email: "legacy@@bad",
        models: ["m-alpha"],
      },
    ],
    "对话改名要把隐藏默认值里的联系人原样带回，并按 #140 口径提交模型上限"
  );

  const disabled = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-off", kind: "external", enabled: "false", name: "外部改名", cost_center: "", models: "" },
    { contact_name: "李四", contact_email: "lisi@example.com", models_supported: "1" },
    deps
  );
  assert.equal(disabled.type, "pending");
  assert.equal(disabled.ops[0].enabled, false, "停用组织的改名仍保持停用");
  assert.equal(disabled.ops[0].kind, "external");
  assert.equal(disabled.ops[0].contact_name, "李四");
  assert.equal(disabled.ops[0].contact_email, "lisi@example.com");
  assert.equal("cost_center" in disabled.ops[0], false);
  assert.deepEqual(disabled.ops[0].models, [], "清空输入提交空名单（#140 口径）");

  const restored = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-off", kind: "external", enabled: "true", name: "外部", cost_center: "CC-2", models: "m-alpha" },
    { contact_name: "张三", contact_email: "owner@example.com", models_supported: "1" },
    deps
  );
  assert.equal(restored.type, "pending");
  assert.equal(restored.ops[0].enabled, true);
  assert.equal(restored.ops[0].contact_name, "张三");
  assert.equal(restored.ops[0].contact_email, "owner@example.com");
  assert.deepEqual(restored.ops[0].models, ["m-alpha"]);

  const created = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-new", kind: "internal", enabled: "true", name: "新组织", cost_center: "", models: "" },
    { models_supported: "1" },
    deps
  );
  assert.equal(created.type, "pending");
  assert.deepEqual(created.ops, [
    { op: "org.upsert", id: "org-new", kind: "internal", enabled: true, name: "新组织", models: [] },
  ]);

  const empty = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", name: "改名", models: "" },
    { contact_name: "", contact_email: "", models_supported: "1" },
    deps
  );
  assert.equal("contact_name" in empty.ops[0], false, "空串默认值不带回，不伪造空联系人");
  assert.equal("contact_email" in empty.ops[0], false);

  const blank = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", name: "改名", models: "" },
    { contact_name: "   ", contact_email: "", models_supported: "1" },
    deps
  );
  assert.equal(blank.ops[0].contact_name, "   ", "非空存量值原样带回，交给网关失败关闭而不是静默清空");

  const withModels = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", name: "改名", models: "m-alpha" },
    { contact_name: "张三", contact_email: "owner@example.com", models_supported: "1" },
    deps
  );
  assert.deepEqual(withModels.ops[0].models, ["m-alpha"], "对话表单提交可见的模型上限（#140 口径）");

  const oldDbBlank = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-old", kind: "internal", enabled: "true", name: "旧库改名", models: "" },
    { models_supported: "0" },
    deps
  );
  assert.equal("models" in oldDbBlank.ops[0], false, "旧库缺列且未填模型时不发送空名单");

  const disabledOp = await buildChatFormOutcome("plan_org_disable", { id: "org-a" }, {}, deps);
  assert.deepEqual(disabledOp, {
    type: "pending",
    title: "对话表单：停用组织 org-a",
    ops: [{ op: "org.disable", id: "org-a" }],
  });
});

test("AC-1/AC-2 页面组织表单与启停带回现状字段、编辑禁用编号与类型且不触发重载", () => {
  const form = readSource("components/app/OrganizationFormSheet.tsx");
  assert.match(form, /fetchFormSpec\("org_upsert"\)/, "页面表单字段规格来自 /api/forms/org_upsert");
  assert.match(form, /validateForm\("org_upsert", values\)/, "页面提交前走共享表单校验");
  assert.match(form, /op: "org\.upsert"/, "页面新建/编辑提交 org.upsert");
  assert.match(form, /organization\?\.contact_name \?\? ""/, "编辑时带出联系人姓名");
  assert.match(form, /organization\?\.contact_email \?\? ""/, "编辑时带出联系人邮箱");
  assert.match(form, /organization\?\.models \?\? \[\]/, "编辑时带出模型上限");
  assert.match(form, /if \(canContact && trimmedContactName\) op\.contact_name = trimmedContactName;/, "提交时带回联系人姓名");
  assert.match(form, /if \(canContact && trimmedContactEmail\) op\.contact_email = trimmedContactEmail;/, "提交时带回联系人邮箱");
  assert.match(form, /if \(canModels && /, "提交时带回模型上限避免误清空");
  assert.equal(
    (form.match(/disabled=\{editing\}/g) ?? []).length >= 2,
    true,
    "编辑时编号与类型入口禁用（不可修改）"
  );

  const page = readSource("pages/Organizations.tsx");
  const detail = readSource("pages/OrganizationDetail.tsx");
  for (const [name, source] of [["Organizations.tsx", page], ["OrganizationDetail.tsx", detail]]) {
    assert.match(source, /const canWrite = can\("identity\.write"\)/, `${name} 按 identity.write 决定写入口`);
    assert.match(source, /op: "org\.disable"/, `${name} 停用走 org.disable`);
    assert.match(source, /op: "org\.upsert"/, `${name} 新建/改名/启用走 org.upsert`);
    assert.match(source, /contact_name: org(?:anization)?\.contact_name/, `${name} 启用时带回联系人姓名`);
    assert.match(source, /contact_email: org(?:anization)?\.contact_email/, `${name} 启用时带回联系人邮箱`);
    assert.match(source, /cost_center: org(?:anization)?\.cost_center/, `${name} 启用时带回成本中心`);
    assert.match(source, /<PlanApplyDialog/, `${name} 经共享预览确认框`);
    assert.doesNotMatch(source, /gateway\/reload|op: "reload"/, `${name} 组织写操作不触发或调用重载`);
  }
  assert.match(page, /name: org\.name/, "启用时带回展示名");
  assert.match(detail, /name: organization\.name/, "详情页启用时带回展示名");
});

test("AC-4 无组织写权限时页面不渲染新建/编辑/停用入口", () => {
  const page = readSource("pages/Organizations.tsx");
  assert.match(page, /const canWrite = can\("identity\.write"\);/);
  const newButton = page.slice(page.indexOf("新建组织") - 400, page.indexOf("新建组织"));
  assert.match(newButton, /canWrite \?/, "「新建组织」按钮只在有 identity.write 时渲染");
  const actionsStart = page.indexOf('className="pr-4.5 text-right"');
  const actionsEnd = page.indexOf("<OrganizationFormSheet", actionsStart);
  assert.ok(actionsStart >= 0 && actionsEnd > actionsStart, "未找到组织列表行操作区块");
  const rowActions = page.slice(actionsStart, actionsEnd);
  assert.match(rowActions, /\{canWrite \? \(/, "列表行写操作只在有 identity.write 时渲染");
  assert.match(rowActions, /编辑/);
  assert.match(rowActions, /停用/);
  assert.doesNotMatch(page, /canWrite \|\||canWrite = true/, "不得绕过权限判断显示写入口");

  const detail = readSource("pages/OrganizationDetail.tsx");
  assert.match(detail, /const canWrite = can\("identity\.write"\);/);
  const headerActions = detail.slice(detail.indexOf("const canWrite"), detail.indexOf("<MetricCard"));
  assert.match(headerActions, /canWrite \?[\s\S]*编辑组织[\s\S]*停用[\s\S]*删除/, "详情页写入口只在有 identity.write 时渲染");
  assert.doesNotMatch(detail, /canWrite \|\||canWrite = true/, "不得绕过权限判断显示写入口");
});
