import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const readSource = (relativePath) =>
  readFileSync(fileURLToPath(new URL("../../src/" + relativePath, import.meta.url)), "utf8");

test("AC-1 治理写操作中文标签与确认框二次验证输入接线", () => {
  const format = readSource("components/app/changeFormat.ts");
  const labels = [
    ["subscription_binding.upsert", "订阅绑定", "绑定接入"],
    ["subscription_binding.remove", "订阅绑定", "解除绑定"],
    ["quota.upsert", "配额策略", "配置"],
    ["quota.remove", "配额策略", "移除"],
    ["model_group.upsert", "模型组", "修改"],
  ];
  for (const [op, label, verb] of labels) {
    const escaped = op.replace(/\./g, "\\.");
    assert.match(
      format,
      new RegExp(`"${escaped}": \\{ label: "${label}", verb: "${verb}" \\}`),
      `${op} 应有中文确认卡标签`
    );
  }

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /id="reauth-password"/, "确认框按计划响应显示当前密码输入");
  assert.match(dialog, /type="password"/, "密码输入以掩码显示");
  assert.match(dialog, /autoComplete="current-password"/, "密码框不使用明文存储提示");
  assert.match(dialog, /if \(needReauth\)/, "是否二次验证只由计划响应决定");
  assert.match(dialog, /reauthForChange\(usableToken, password\)/, "确认前兑换绑定计划的凭证");
  assert.match(dialog, /reauthRequired && password\.length === 0/, "空密码禁用确认按钮");
  assert.match(dialog, /setPassword\(""\)/, "成功后清空密码状态");
  assert.match(dialog, /setStep\("review"\)/, "验证失败停留预览可重试");
  assert.doesNotMatch(dialog, /SENSITIVE_CHANGE_OPS/, "确认框不维护第二份敏感操作清单");

  const changes = readSource("lib/changes.ts");
  assert.match(changes, /\/api\/auth\/reauth/, "二次验证走统一接口");
  assert.match(changes, /change_token: changeToken, password/, "验证请求只带计划编号与当前密码");
  assert.match(changes, /X-Reauth-Token/, "应用请求携带一次性凭证");
});

test("AC-2 页面与对话复用同一确认框且不维护第二份敏感操作清单", () => {
  const entryFiles = [
    "components/app/AgentPanel.tsx",
    "pages/Governance.tsx",
    "pages/Subscriptions.tsx",
    "components/app/EntityQuotaCard.tsx",
    "pages/Keys.tsx",
    "pages/ProviderDetail.tsx",
  ];
  for (const file of entryFiles) {
    const source = readSource(file);
    assert.match(source, /PlanApplyDialog/, `${file} 复用统一确认框`);
    assert.doesNotMatch(
      source,
      /SENSITIVE_CHANGE_OPS|reauth_required[\s\S]{0,80}password/,
      `${file} 不自建敏感操作二次验证规则`
    );
  }
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /planChange\(/, "确认框复用计划接口");
  assert.match(dialog, /applyChange\(/, "确认框复用应用接口");
  assert.match(dialog, /Boolean\(res\.reauth\?\.required\)/, "确认框消费服务端二次验证判定");
  assert.doesNotMatch(dialog, /subscription_binding\.upsert|quota\.upsert|model_group\.upsert/, "确认框不硬编码治理操作名单");
});
