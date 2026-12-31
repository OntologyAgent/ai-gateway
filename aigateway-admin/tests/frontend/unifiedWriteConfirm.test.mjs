import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #235：写操作统一确认卡与确认层（前端纯函数与接线）。
// 实现未完成时源码断言按条失败；不依赖 React DOM 渲染。

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function readIfExists(relativePath) {
  const full = join(sourceRoot, relativePath);
  return existsSync(full) ? readFileSync(full, "utf8") : "";
}

// ─── AC-1 对话写操作统一确认卡 ────────────────────────────────────────────────

test("AC-1 共享确认卡组件展示三项信息、缺项禁用、二次验证与取消不执行", () => {
  const dialog = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(dialog, /export (function|const) ActionConfirmDialog/, "ActionConfirmDialog 应导出共享确认卡");
  for (const label of ["改了什么", "影响哪些模型组", "是否需要重载"]) {
    assert.ok(dialog.includes(label), `共享确认卡缺少三项标签：${label}`);
  }
  assert.match(dialog, /confirmable/, "共享确认卡按服务端 confirmable 判定能否确认");
  assert.match(dialog, /missing/, "共享确认卡展示缺项原因");
  assert.match(dialog, /reauth/, "共享确认卡按 reauth 显示二次验证区");
  assert.match(dialog, /type="password"/, "二次验证需要当前密码输入框");
  assert.match(dialog, /disabled=\{/, "缺项或未二次验证时确认按钮禁用");
  assert.match(dialog, /onOpenChange\(false\)/, "取消只关闭确认卡，不调用执行接口");
  assert.match(dialog, /取消/, "确认卡提供「取消」按钮");
});

test("AC-1 ChatUI 独立写操作不再直接执行并统一经共享确认卡", () => {
  const agent = readSource("components/app/AgentPanel.tsx");
  assert.match(agent, /ActionConfirmDialog/, "AgentPanel 应挂载共享确认卡");
  assert.match(agent, /previewConfirm|from "@\/lib\/confirm"/, "AgentPanel 应先调统一预览接口");
  for (const forbidden of [
    "saveAlertChannel",
    "saveAlertRule",
    "createAlertSilence",
    "endAlertSilence",
    "ackAlert",
    "evaluateAlerts",
    "runCostAllocation",
    "triggerTrackingRun",
    "retryTrackingSource",
  ]) {
    assert.ok(!agent.includes(forbidden), `AgentPanel 不得在表单提交后直接执行 ${forbidden}`);
  }
  for (const oldDialog of [
    "AccountActionDialog",
    "BackupConfirmDialog",
    "ReloadConfirmDialog",
    "ChatLifecycleDialog",
    "TrackingDecisionDialog",
  ]) {
    assert.ok(!agent.includes(oldDialog), `AgentPanel 不应再使用各自独立的确认对话框 ${oldDialog}`);
  }
});

test("AC-1 对话表单产出动作描述符并交由统一预览", () => {
  const chatForm = readSource("lib/chatFormOps.ts");
  assert.match(chatForm, /confirm/i, "chatFormOps 应产出确认动作描述符");
  assert.match(chatForm, /target/, "动作描述符应包含 target");
  assert.match(chatForm, /params/, "动作描述符应包含非敏感规范化参数 params");
  assert.doesNotMatch(chatForm, /type:\s*"reload"/, "reload 不应再直接返回重载执行结果");
  assert.doesNotMatch(chatForm, /type:\s*"backup"/, "backup 不应再直接返回备份执行结果");
  assert.doesNotMatch(chatForm, /type:\s*"apiAction"/, "独立告警/成本操作不应再直接返回执行结果");
  assert.doesNotMatch(chatForm, /type:\s*"accountAction"/, "账号操作不应再直接返回执行结果");
  assert.doesNotMatch(chatForm, /type:\s*"trackingRun"/, "跟踪运行不应再直接返回执行结果");
  assert.doesNotMatch(chatForm, /type:\s*"trackingDecision"/, "跟踪提案处理不应再直接返回执行结果");
});

// ─── AC-2 页面与对话共用确认信息与规则 ────────────────────────────────────────

test("AC-2 页面与 ChatUI 共用确认预览接口与共享组件，页面不依赖对话服务", () => {
  const confirmLib = readSource("lib/confirm.ts");
  assert.match(confirmLib, /previewConfirm/, "共享确认客户端应导出 previewConfirm");
  assert.match(confirmLib, /\/api\/confirm\/preview/, "共享确认客户端调用 /api/confirm/preview");
  const allSources = [
    confirmLib,
    readSource("lib/v12.ts"),
    readSource("lib/tracking.ts"),
    readSource("lib/accounts.ts"),
    readSource("lib/backups.ts"),
    readSource("lib/gateway.ts"),
    readSource("lib/subscriptions.ts"),
  ].join("\n");
  assert.match(allSources, /X-Confirm-Token/, "执行写接口时必须携带 X-Confirm-Token 请求头");
  for (const file of [
    "lib/v12.ts",
    "lib/tracking.ts",
    "lib/accounts.ts",
    "lib/backups.ts",
    "lib/gateway.ts",
    "lib/subscriptions.ts",
  ]) {
    const source = readSource(file);
    assert.match(source, /confirmToken|confirm_token|X-Confirm-Token|confirmHeaders/, `${file} 的写接口应接受并发送确认令牌`);
  }

  const pageFiles = [
    "pages/Alerts.tsx",
    "pages/CostAllocation.tsx",
    "pages/Subscriptions.tsx",
    "pages/Tracking.tsx",
    "pages/System.tsx",
    "components/app/UserAuthCard.tsx",
  ];
  for (const file of pageFiles) {
    const source = readSource(file);
    assert.match(
      source,
      /from "@\/lib\/confirm"|previewConfirm/,
      `${file} 的写操作入口应先走同一确认预览`,
    );
    assert.match(
      source,
      /ActionConfirmDialog|use[A-Za-z]*Confirm|confirmCard|requireConfirm/i,
      `${file} 的写操作应使用共享确认卡`,
    );
    assert.doesNotMatch(
      source,
      /from "@\/lib\/chat"|AgentPanel/,
      `${file} 的写操作不得依赖对话通道`,
    );
  }
  const reloadSources = [
    "lib/gateway-store.ts",
    "hooks/use-gateway-status.ts",
    "components/app/GatewayStatusPanel.tsx",
    "pages/Pending.tsx",
  ].map(readSource).join("\n");
  assert.match(
    reloadSources,
    /from "@\/lib\/confirm"|previewConfirm/,
    "重载入口（待重载页 / 网关状态卡 / 网关状态存储）应先走同一确认预览",
  );
  assert.match(
    reloadSources,
    /ActionConfirmDialog|use[A-Za-z]*Confirm|confirmCard|requireConfirm/i,
    "重载入口应使用共享确认卡",
  );

  const plan = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(plan, /ActionConfirmDialog/, "计划卡应改用共享确认组件");
  assert.match(plan, /confirm/, "计划卡应使用服务端返回的 confirm 三项");
  const providerDetail = readSource("pages/ProviderDetail.tsx");
  assert.match(providerDetail, /PlanApplyDialog/, "模型同步写入仍转计划卡并经共享确认组件");
  assert.doesNotMatch(providerDetail, /from "@\/lib\/chat"|AgentPanel/, "接入方详情写操作不得依赖对话通道");
});

// ─── AC-3 确认后受控执行、重载失败区分与二次验证 ──────────────────────────────

test("AC-3 共享确认卡区分重载失败可重试且不需要重载的操作不出现重试入口", () => {
  const dialog = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(dialog, /未重载|重载失败/, "重载失败应与已落库分开提示");
  assert.match(dialog, /重试重载/, "重载失败时提供重试重载入口");
  assert.match(dialog, /reload/, "重试入口仅在需要重载且重载失败时出现");
  assert.match(dialog, /已落库/, "结果提示区分已落库与重载结果");
  assert.match(dialog, /reauth/, "敏感操作沿用二次验证提示与禁用规则");
});

test("AC-3 计划链路与应用外确认卡片均保留受控执行路径", () => {
  const plan = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(plan, /applyChange/, "计划卡确认后仍调用既有 apply 接口，不直接写库");
  const dialog = readIfExists("components/app/ActionConfirmDialog.tsx");
  assert.ok(dialog.length > 0, "缺少共享确认卡 ActionConfirmDialog.tsx");
  assert.match(dialog, /onConfirm/, "共享确认卡通过调用方注入的执行回调确认");
});
