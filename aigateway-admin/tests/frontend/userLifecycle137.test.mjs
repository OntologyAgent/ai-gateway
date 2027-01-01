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

// 议题 #137：内部用户新建、编辑、停用与启用（前端纯函数与两线接线）。
// 测试方案：docs/test/137-内部用户启停.md。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};
const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

test("AC-1/AC-3 对话 user_upsert 矛盾启停组合被拒并说明原因，一致组合产出一致操作", async () => {
  const contradictory = [
    { id: "u-disabled", kind: "internal", status: "disabled", enabled: "true" },
    { id: "u-active", kind: "internal", status: "active", enabled: "false" },
    { id: "u-invited", kind: "internal", status: "invited", enabled: "true" },
  ];
  for (const values of contradictory) {
    const outcome = await buildChatFormOutcome("plan_user_upsert", values, {}, deps);
    assert.equal(outcome.type, "notice", JSON.stringify(values));
    assert.match(outcome.text, /启用/, outcome.text);
    assert.match(outcome.text, /状态/, outcome.text);
  }

  const consistent = [
    [
      { id: "u-active", kind: "internal", login_name: "alice", display_name: "Alice", status: "active", enabled: "true" },
      { enabled: true, status: "active" },
    ],
    [
      { id: "u-disabled", kind: "internal", login_name: "bob", display_name: "Bob", status: "disabled", enabled: "false" },
      { enabled: false, status: "disabled" },
    ],
    [
      { id: "u-invited", kind: "internal", login_name: "carol", display_name: "Carol", status: "invited", enabled: "false" },
      { enabled: false, status: "invited" },
    ],
    // 表单未带 enabled 时沿用 flag 默认启用，与 status=active 一致
    [
      { id: "u-default", status: "active" },
      { enabled: true, status: "active" },
    ],
  ];
  for (const [values, expected] of consistent) {
    const outcome = await buildChatFormOutcome("plan_user_upsert", values, {}, deps);
    assert.equal(outcome.type, "pending", JSON.stringify(values));
    assert.equal(outcome.ops.length, 1);
    const op = outcome.ops[0];
    assert.equal(op.op, "user.upsert");
    assert.equal(op.id, values.id);
    assert.equal(op.enabled, expected.enabled, JSON.stringify(values));
    assert.equal(op.status, expected.status, JSON.stringify(values));
    assert.equal(op.kind, values.kind ?? "internal");
    assert.equal(Object.prototype.hasOwnProperty.call(op, "tenant_id"), false, "对话不产生租户修改");
  }

  // 停用 / 启用表单与页面共享同一操作形状（只有 op 与 id）
  assert.deepEqual(await buildChatFormOutcome("plan_user_disable", { id: " u1 " }), {
    type: "pending",
    title: "对话表单：停用用户 u1",
    ops: [{ op: "user.disable", id: "u1" }],
  });
  assert.deepEqual(await buildChatFormOutcome("plan_user_enable", { id: "u2" }), {
    type: "pending",
    title: "对话表单：启用用户 u2",
    ops: [{ op: "user.enable", id: "u2" }],
  });
});

test("AC-1 页面用户表单：编辑按状态归一启用，编号与类型不可改且不产生租户修改", () => {
  const form = readSource("components/app/UserFormSheet.tsx");
  assert.doesNotMatch(
    form,
    /enabled:\s*editing\s*\?\s*user\.enabled/,
    "编辑旧矛盾行不能原样回写 user.enabled，必须按 status 归一"
  );
  assert.match(
    form,
    /status[^\n]{0,60}===\s*["']active["']/,
    "提交的 enabled 必须由 status === active 推导"
  );
  assert.match(
    form,
    /(?:const\s+status\s*=|status:)\s*editing\s*\?\s*user\.status\s*:\s*["']active["']/,
    "新建默认 active"
  );
  assert.match(form, /id="user-form-id"[\s\S]{0,220}?disabled=\{editing\}/, "编辑时用户编号不可改");
  assert.match(form, /<Select value=\{kind\}[\s\S]{0,160}?disabled=\{editing\}/, "编辑时类型不可改");
  assert.equal(form.includes("tenant_id"), false, "页面用户表单不暴露或提交租户字段");
  assert.match(form, /op:\s*"user\.upsert"/);
});

test("AC-2 用户详情顶栏停用/启用统一走 user.disable / user.enable 预览确认链路", () => {
  const detail = readSource("pages/UserDetail.tsx");
  assert.equal(detail.includes("disableAccount"), false, "详情顶栏不得再分叉调用账号停用接口");
  assert.equal(detail.includes("enableAccount"), false, "详情顶栏不得再分叉调用账号启用接口");
  assert.doesNotMatch(detail, /if\s*\(\s*authAccount\s*\)\s*\{/, "详情顶栏不按登录账号是否存在分叉");
  assert.match(detail, /op:\s*"user\.disable"/);
  assert.match(detail, /op:\s*"user\.enable"/);
  assert.match(detail, /setPending\(\{\s*title:\s*"停用用户/, "停用走共享预览确认框");
  assert.match(detail, /setPending\(\{\s*title:\s*"启用用户/, "启用走共享预览确认框");
  assert.match(detail, /<PlanApplyDialog/, "详情顶栏与列表/对话共用预览确认弹窗");
  assert.match(detail, /<UserAuthCard/, "登录账号卡片仍保留独立登录账号管理");

  const users = readSource("pages/Users.tsx");
  assert.match(users, /op:\s*"user\.disable"/);
  assert.match(users, /op:\s*"user\.enable"/);
  assert.match(users, /<PlanApplyDialog/);
  assert.match(users, /批量停用/);
  assert.match(users, /批量启用/);
});

test("AC-2/AC-3 确认与对话文案：停用立即失效且保留服务账号/其他用户，启用不恢复密钥", () => {
  const diff = readSource("components/app/ChangeDiff.tsx");
  assert.match(diff, /user\.disable/, "确认卡需针对 user.disable 专门说明");
  assert.match(diff, /user\.enable/, "确认卡需针对 user.enable 专门说明");
  for (const phrase of ["服务账号", "其他用户", "不需要重载"]) {
    assert.ok(diff.includes(phrase), `停用/启用说明应包含「${phrase}」`);
  }
  assert.ok(
    diff.includes("立即停用") || diff.includes("立即认证失败") || diff.includes("认证失败"),
    "停用说明应写清立即认证失败"
  );
  assert.ok(diff.includes("登录账号"), "启用说明应写清恢复关联登录账号");
  assert.ok(
    diff.includes("不会自动恢复") || diff.includes("不自动恢复") || diff.includes("不恢复"),
    "启用说明应写清被级联停用的密钥不会自动恢复"
  );
  assert.ok(
    diff.includes("单独启用") || diff.includes("重发") || diff.includes("重新签发"),
    "启用说明应提示需单独启用或重发"
  );

  const format = readSource("components/app/changeFormat.ts");
  assert.match(format, /cascade_key_ids\s*:\s*["']级联停用的密钥["']/, "变更记录字段名应显示级联停用的密钥");
});

test("AC-4 无 user.write 页面无写入口，取消预览只关闭不提交", () => {
  const users = readSource("pages/Users.tsx");
  assert.ok(users.includes('can("user.write")'), "用户列表按 user.write 控制写入口");
  assert.match(users, /const canWrite = can\("user\.write"\)/);
  const userGuards = users.match(/canWrite \? \(/g) ?? [];
  assert.ok(userGuards.length >= 2, "新建按钮与行内编辑/停用按钮都应受 user.write 门控");
  assert.match(users, /canWrite \? \(\s*<div[^>]*>[\s\S]{0,400}?新建用户/, "新建用户按钮受 user.write 门控");

  const detail = readSource("pages/UserDetail.tsx");
  assert.ok(detail.includes('can("user.write")'), "用户详情按 user.write 控制写入口");
  assert.match(detail, /canWriteUser \? \(/, "详情顶栏编辑/停用/删除按钮受 user.write 门控");

  const dialog = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(dialog, /onClick=\{\(\) => onOpenChange\(false\)\}/, "取消只关闭确认卡");
  const planDialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(planDialog, /onConfirm=\{runApply\}/, "确认提交才进入 runApply");
  const runApply = planDialog.slice(planDialog.indexOf("const runApply"), planDialog.indexOf("const retryAfterFailure"));
  assert.ok(runApply.includes("applyChange("), "只有 runApply 会调用应用接口");
  assert.ok(
    !runApply.slice(0, runApply.indexOf("applyChange(")).includes("onOpenChange(false)"),
    "取消路径不触发应用"
  );
  for (const page of ["pages/Users.tsx", "pages/UserDetail.tsx", "components/app/AgentPanel.tsx"]) {
    assert.ok(readSource(page).includes("PlanApplyDialog"), `${page} 使用同一预览确认弹窗`);
  }
});
