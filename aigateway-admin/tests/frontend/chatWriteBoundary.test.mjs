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

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function source(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件：src/${relativePath}`);
  return readFileSync(full, "utf8");
}

test("AC-1 对话 11 类写操作有前端分派且与页面共用接口与二次验证", async () => {
  // #235 统一确认层：19 条独立写路由的前端分派统一为 confirm 描述符（kind/target/params），
  // plan 链路写操作仍为 pending，模型同步仍打开同一同步对话框。
  const confirmCases = [
    ["plan_alert_channel_upsert", { id: "c1", kind: "webhook", name: "运维群", url_ref: "HOOK_URL" }, "alert_channel_upsert", "c1", (params) => params.id === "c1" && params.config?.url_ref === "HOOK_URL"],
    ["plan_alert_rule_upsert", { id: "r1", kind: "quota_threshold", name: "配额阈值", config_json: '{"thresholds":[50]}' }, "alert_rule_upsert", "r1", (params) => params.id === "r1" && params.config?.thresholds?.[0] === 50],
    ["plan_alert_silence_add", { reason: "维护", hours: "1" }, "alert_silence_add", "silence", (params) => params.reason === "维护" && params.hours === 1],
    ["plan_alert_silence_end", { silence_id: "sil_1" }, "alert_silence_end", "sil_1", () => true],
    ["plan_alert_event_ack", { event_id: "1" }, "alert_event_ack", "1", () => true],
    ["plan_alert_evaluate", {}, "alert_evaluate", "alerts", () => true],
    ["plan_tracking_run", {}, "tracking_run", "all", () => true],
    ["plan_subscription_lifecycle_run", {}, "subscription_lifecycle_run", "subscriptions", () => true, true],
    ["plan_cost_allocation_run", { period: "2026-12" }, "cost_allocation_run", "2026-12", (params) => params.period === "2026-12"],
  ];
  for (const [name, values, kind, target, paramsMatch, reauth] of confirmCases) {
    const outcome = await buildChatFormOutcome(name, values);
    assert.equal(outcome.type, "confirm", `${name} 应产出统一确认描述符，实际：${JSON.stringify(outcome)}`);
    assert.equal(outcome.action?.kind, kind, `${name} 确认动作 kind 不符：${JSON.stringify(outcome)}`);
    assert.equal(outcome.action?.target, target, `${name} 确认动作 target 不符：${JSON.stringify(outcome)}`);
    assert.equal(paramsMatch(outcome.action?.params ?? {}), true, `${name} 确认动作 params 不符：${JSON.stringify(outcome)}`);
    if (reauth) assert.equal(outcome.reauth, true, `${name} 应要求二次验证：${JSON.stringify(outcome)}`);
  }
  const cases = [
    [
      "plan_key_set_expiry",
      { id: "k1", expires_at: "" },
      (outcome) => outcome.type === "pending" && outcome.ops[0]?.op === "key.set_expiry",
    ],
    [
      "plan_model_sync",
      { provider_id: "deepseek" },
      (outcome) => outcome.type === "modelSync" && outcome.providerId === "deepseek",
    ],
  ];
  for (const [name, values, matches] of cases) {
    const outcome = await buildChatFormOutcome(name, values);
    assert.equal(matches(outcome), true, `${name} 应产出预期分派，实际：${JSON.stringify(outcome)}`);
  }

  const alerts = source("pages/Alerts.tsx");
  const panel = source("components/app/AgentPanel.tsx");
  const writeActions = source("lib/writeActions.ts");
  // #235 统一确认层：对话经 executeConfirmAction + ActionConfirmDialog 执行，共享动作集中在 lib/writeActions.ts
  assert.ok(panel.includes("executeConfirmAction"), "AgentPanel.tsx 应经统一确认执行器调用写动作");
  assert.ok(panel.includes("ActionConfirmDialog"), "AgentPanel.tsx 应使用统一确认框 ActionConfirmDialog");
  for (const fn of [
    "saveAlertChannel",
    "saveAlertRule",
    "createAlertSilence",
    "endAlertSilence",
    "ackAlert",
    "evaluateAlerts",
  ]) {
    assert.ok(alerts.includes(fn), `Alerts.tsx 应调用 ${fn}`);
    assert.ok(writeActions.includes(fn), `共享确认执行器 writeActions.ts 应与页面共用 ${fn}`);
  }
  const tracking = source("pages/Tracking.tsx");
  for (const fn of ["triggerTrackingRun", "retryTrackingSource"]) {
    assert.ok(tracking.includes(fn), `Tracking.tsx 应调用 ${fn}`);
    assert.ok(writeActions.includes(fn), `共享确认执行器 writeActions.ts 应与页面共用 ${fn}`);
  }
  const keyEdit = source("components/app/KeyEditSheet.tsx");
  const formOps = source("lib/chatFormOps.ts");
  assert.match(keyEdit, /key\.set_expiry/, "KeyEditSheet.tsx 应产出 key.set_expiry 变更");
  assert.match(formOps, /key\.set_expiry/, "chatFormOps.ts 应产出 key.set_expiry 变更");
  const subscriptions = source("pages/Subscriptions.tsx");
  for (const fn of ["reauthSubscriptionLifecycle", "runSubscriptionLifecycle"]) {
    assert.ok(subscriptions.includes(fn), `Subscriptions.tsx 应调用 ${fn}`);
    assert.ok(writeActions.includes(fn), `共享确认执行器 writeActions.ts 应与页面共用 ${fn}`);
  }
  assert.ok(source("pages/CostAllocation.tsx").includes("runCostAllocation"), "CostAllocation.tsx 应调用 runCostAllocation");
  assert.ok(writeActions.includes("runCostAllocation"), "共享确认执行器 writeActions.ts 应与页面共用 runCostAllocation");
  assert.ok(source("pages/ProviderDetail.tsx").includes("ProviderModelSyncDialog"), "ProviderDetail.tsx 应使用 ProviderModelSyncDialog");
  assert.ok(panel.includes("ProviderModelSyncDialog"), "AgentPanel.tsx 应共用 ProviderModelSyncDialog");
});

test("AC-2 对话不提供入驻、组织/团队邀请与 SSO 写表单动作，账号重发邀请仍保留", async () => {
  const pageOnly = [
    "plan_onboarding_mail_upsert",
    "plan_onboarding_mail_template_upsert",
    "plan_onboarding_policy_upsert",
    "plan_org_invite",
    "plan_team_invite",
    "plan_sso_bind",
    "plan_sso_unbind",
  ];
  for (const name of pageOnly) {
    assert.deepEqual(await buildChatFormOutcome(name, {}), {
      type: "notice",
      text: "这个动作我还不会处理：" + name,
    });
  }
  const chatSource = source("components/app/AgentPanel.tsx") + "\n" + source("lib/chatFormOps.ts");
  for (const marker of ["/api/onboarding", "/api/auth/sso", "/invitations"]) {
    assert.equal(chatSource.includes(marker), false, `对话前端不应调用页面专属写接口：${marker}`);
  }
  assert.match(chatSource, /account_invite/, "账号重发邀请仍保留为账号操作");
  assert.deepEqual(await buildChatFormOutcome("plan_account_invite", { id: "u1", login_name: "alice", status_text: "待激活" }), {
    type: "confirm",
    title: "确认重发邀请",
    action: { kind: "account_invite", target: "u1", params: {} },
  });
});

test("AC-2 入驻、邀请、SSO 页面入口与权限保持不变", () => {
  const app = source("App.tsx");
  assert.match(app, /path="onboarding"[\s\S]{0,160}action="onboarding\.read"[\s\S]{0,80}<Onboarding/, "入驻页路由按 #122 改挂 onboarding.read 只读放行");
  assert.match(app, /path="security"[\s\S]{0,120}<Security/);
  assert.match(app, /path="organizations\/:id"[\s\S]{0,120}<OrganizationDetail/);
  assert.match(app, /path="teams\/:id"[\s\S]{0,120}<TeamDetail/);
  assert.ok(source("pages/Onboarding.tsx").includes("账号入驻"));
  for (const page of ["pages/OrganizationDetail.tsx", "pages/TeamDetail.tsx"]) {
    assert.ok(source(page).includes("邀请成员"), `${page} 应保留「邀请成员」入口`);
  }
  const security = source("pages/Security.tsx");
  assert.ok(security.includes("安全设置"));
  assert.ok(security.includes("外部身份"));
});
