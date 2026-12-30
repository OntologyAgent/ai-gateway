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
  const cases = [
    [
      "plan_alert_channel_upsert",
      { id: "c1", kind: "webhook", name: "运维群", url_ref: "HOOK_URL" },
      (outcome) => outcome.type === "apiAction" && outcome.action.kind === "alert_channel_upsert",
    ],
    [
      "plan_alert_rule_upsert",
      { id: "r1", kind: "quota_threshold", name: "配额阈值", config_json: '{"thresholds":[50]}' },
      (outcome) => outcome.type === "apiAction" && outcome.action.kind === "alert_rule_upsert",
    ],
    [
      "plan_alert_silence_add",
      { reason: "维护", hours: "1" },
      (outcome) => outcome.type === "apiAction" && outcome.action.kind === "alert_silence_add",
    ],
    [
      "plan_alert_silence_end",
      { silence_id: "sil_1" },
      (outcome) => outcome.type === "apiAction" && outcome.action.kind === "alert_silence_end",
    ],
    [
      "plan_alert_event_ack",
      { event_id: "1" },
      (outcome) => outcome.type === "apiAction" && outcome.action.kind === "alert_event_ack",
    ],
    [
      "plan_alert_evaluate",
      {},
      (outcome) => outcome.type === "apiAction" && outcome.action.kind === "alert_evaluate",
    ],
    ["plan_tracking_run", {}, (outcome) => outcome.type === "trackingRun"],
    [
      "plan_key_set_expiry",
      { id: "k1", expires_at: "" },
      (outcome) => outcome.type === "pending" && outcome.ops[0]?.op === "key.set_expiry",
    ],
    [
      "plan_subscription_lifecycle_run",
      {},
      (outcome) => outcome.type === "apiAction" && outcome.action.kind === "subscription_lifecycle_run",
    ],
    [
      "plan_cost_allocation_run",
      { period: "2026-12" },
      (outcome) => outcome.type === "apiAction" && outcome.action.kind === "cost_allocation_run",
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
  for (const fn of [
    "saveAlertChannel",
    "saveAlertRule",
    "createAlertSilence",
    "endAlertSilence",
    "ackAlert",
    "evaluateAlerts",
  ]) {
    assert.ok(alerts.includes(fn), `Alerts.tsx 应调用 ${fn}`);
    assert.ok(panel.includes(fn), `AgentPanel.tsx 应与页面共用 ${fn}`);
  }
  const tracking = source("pages/Tracking.tsx");
  for (const fn of ["triggerTrackingRun", "retryTrackingSource"]) {
    assert.ok(tracking.includes(fn), `Tracking.tsx 应调用 ${fn}`);
    assert.ok(panel.includes(fn), `AgentPanel.tsx 应与页面共用 ${fn}`);
  }
  const keyEdit = source("components/app/KeyEditSheet.tsx");
  const formOps = source("lib/chatFormOps.ts");
  assert.match(keyEdit, /key\.set_expiry/, "KeyEditSheet.tsx 应产出 key.set_expiry 变更");
  assert.match(formOps, /key\.set_expiry/, "chatFormOps.ts 应产出 key.set_expiry 变更");
  const subscriptions = source("pages/Subscriptions.tsx");
  const lifecycle = source("components/app/ChatLifecycleDialog.tsx");
  for (const fn of ["reauthSubscriptionLifecycle", "runSubscriptionLifecycle"]) {
    assert.ok(subscriptions.includes(fn), `Subscriptions.tsx 应调用 ${fn}`);
    assert.ok(lifecycle.includes(fn), `ChatLifecycleDialog.tsx 应与页面共用 ${fn}`);
  }
  assert.ok(source("pages/CostAllocation.tsx").includes("runCostAllocation"), "CostAllocation.tsx 应调用 runCostAllocation");
  assert.ok(panel.includes("runCostAllocation"), "AgentPanel.tsx 应与页面共用 runCostAllocation");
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
    type: "accountAction",
    action: { kind: "invite", id: "u1", loginName: "alice" },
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
