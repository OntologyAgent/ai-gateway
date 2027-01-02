import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #543：组织管理员邀请接受开通失败修复（前端失败原因、重试入口与文案接线）。
// 设计：docs/design/543-组织管理员邀请接受开通失败修复.md；
// 测试方案：docs/test/543-组织管理员邀请接受开通失败修复.md。
const invitations = await import("../../src/lib/invitations.ts");
const onboarding = await import("../../src/lib/onboarding.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const RETRY_MESSAGE = "开通未完成，可点击「重试开通」再试；若仍失败，请联系组织管理员或平台管理员重试。";
const UNIFIED_INVALID = "邀请链接无效，或账号/目标组织与团队已停用。";

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function exportedFn(module, name) {
  const value = module[name];
  assert.equal(typeof value, "function", `src/lib/invitations.ts 尚未导出 ${name}`);
  return value;
}

async function withFetch(fakeFetch, run) {
  const original = globalThis.fetch;
  globalThis.fetch = fakeFetch;
  try {
    return await run();
  } finally {
    globalThis.fetch = original;
  }
}

test("AC-2 失败原因公开码映射为可读文案，不再显示未知错误", () => {
  assert.equal(invitations.deliveryErrorText("provisioning_apply_failed"), "成员关系写入未完成，可重试开通");
  assert.equal(
    invitations.deliveryErrorText("provisioning_target_invalid"),
    "目标成员或组织/团队校验未通过，可重试开通",
  );
  for (const code of [
    "provisioning_unsupported_op",
    "provisioning_internal_error",
    "onboarding_job_payload_invalid",
    "provisioning_failed",
  ]) {
    const text = invitations.deliveryErrorText(code);
    assert.equal(typeof text, "string", `${code} 应有可读文案`);
    assert.ok(text.length > 0, `${code} 文案不能为空`);
    assert.notEqual(text, "未知错误", `${code} 不应显示未知错误`);
    assert.notEqual(text, "未知原因", `${code} 不应显示未知原因`);
    assert.notEqual(text, code, `${code} 不应原样显示公开码`);
  }
  // 未识别码仍按既有兜底语义。
  assert.equal(invitations.deliveryErrorText("custom_code"), "未知错误");
  assert.equal(invitations.deliveryErrorText(null), "未知原因");
});

test("AC-2 无效态文案统一，过期与已使用保留各自提示", () => {
  assert.equal(invitations.invitationErrorText(400, { error: "invite_invalid" }), UNIFIED_INVALID);
  assert.equal(
    invitations.invitationErrorText(400, { error: "invite_invalid", message: UNIFIED_INVALID }),
    UNIFIED_INVALID,
  );
  assert.equal(invitations.invitationErrorText(400, { error: "invite_expired" }), "邀请链接已过期。");
  assert.equal(invitations.invitationErrorText(400, { error: "invite_used" }), "邀请链接已使用。");

  const acceptSource = readSource("pages/AcceptInvite.tsx");
  assert.ok(acceptSource.includes(UNIFIED_INVALID), "无效态应显示统一文案");
  assert.match(acceptSource, /reason\s*===\s*["']expired["']/, "过期应保留各自提示");
  assert.match(acceptSource, /reason\s*===\s*["']used["']/, "已使用应保留各自提示");
  assert.match(acceptSource, /reason\s*===\s*["']unavailable["']/, "旧库不可用应有独立状态");
  assert.match(acceptSource, /info\.message/, "不可用态应优先显示后端 message");
});

test("AC-2 接受失败结果说明为约定文案，接受页保留重试开通入口", () => {
  const failed = onboarding.inviteAcceptOutcome({
    result: { accepted: true, provisioning: "failed" },
    info: { valid: true, target_type: "team", requires_password: false },
  });
  assert.equal(failed.tone, "warn");
  assert.equal(failed.detail, RETRY_MESSAGE);

  const acceptSource = readSource("pages/AcceptInvite.tsx");
  assert.ok(acceptSource.includes("重试开通"), "失败结果页应保留重试开通按钮");
  assert.match(acceptSource, /reason\s*===\s*["']retry["']/, "刷新后按 reason=retry 恢复重试入口");
  assert.match(acceptSource, /acceptInvite\(token/, "重试使用同一令牌调用既有接受接口");

  const retryInfo = {
    valid: true,
    reason: "retry",
    target_type: "team",
    organization_id: "org-a",
    organization_name: "组织 A",
    team_id: "tm-a",
    team_name: "团队 A",
    email: "retry@example.invalid",
    role: "user",
    role_label: "成员",
    account_id: null,
    requires_password: false,
    initial_teams: [],
  };
  assert.equal(onboarding.inviteRequiresPassword(retryInfo), false, "失败重试无需密码");
  assert.deepEqual(
    onboarding.inviteAcceptPayload("tok-543", retryInfo, "ignored-password", "ignored"),
    { token: "tok-543" },
    "重试只带同一令牌，不要求口令",
  );
  assert.deepEqual(onboarding.inviteTargetSummary(retryInfo).lines, [
    "组织：组织 A",
    "团队：团队 A",
    "角色：成员",
    "邮箱：retry@example.invalid",
  ]);
});

test("AC-2 重试接口客户端调用组织/团队新路由并复用既有错误解析", async () => {
  const retryTeam = exportedFn(invitations, "retryTeamInvitation");
  const retryOrg = exportedFn(invitations, "retryOrgInvitation");
  const calls = [];
  const body = {
    invitation_id: "inv-543",
    job_id: "job-543",
    provisioning: "applied",
    ok: true,
    error: null,
    retryable: false,
    invitation_status: "accepted",
  };
  await withFetch(
    async (url, init) => {
      calls.push({ url: String(url), init: init ?? {} });
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    },
    async () => {
      const teamResult = await retryTeam("tm-a", "inv-543");
      assert.deepEqual(teamResult, body);
      const orgResult = await retryOrg("org-a", "inv-543");
      assert.deepEqual(orgResult, body);
    },
  );
  assert.equal(calls[0].url, "/api/teams/tm-a/invitations/inv-543/retry");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[1].url, "/api/organizations/org-a/invitations/inv-543/retry");
  assert.equal(calls[1].init.method, "POST");
  for (const call of calls) {
    assert.ok(
      !JSON.stringify(call.init.body ?? "").includes("token"),
      "重试请求体不得携带邀请令牌",
    );
  }

  await withFetch(
    async () =>
      new Response(JSON.stringify({ error: "invite_state_conflict" }), {
        status: 409,
        headers: { "Content-Type": "application/json" },
      }),
    async () => {
      await assert.rejects(
        () => retryTeam("tm-a", "inv-543"),
        (error) => error instanceof invitations.InvitationApiError && error.status === 409,
      );
    },
  );
});

test("AC-2 邀请列表失败行按权限显示重试开通并刷新列表", () => {
  const listSource = readSource("components/app/InvitationList.tsx");
  const teamPage = readSource("pages/TeamDetail.tsx");
  const orgPage = readSource("pages/OrganizationDetail.tsx");
  assert.ok(listSource.includes("重试开通"), "邀请列表应提供重试开通按钮");
  assert.match(listSource, /onRetry/, "列表应接收重试回调");
  assert.match(listSource, /onRefresh\?\.\(\)/, "操作后刷新列表");
  assert.match(listSource, /row\.status\s*===\s*["']failed["']\s*&&\s*row\.error/, "失败原因仅在失败行展示");
  const canWriteIndex = listSource.indexOf("canWrite ?");
  const retryIndex = listSource.lastIndexOf("重试开通");
  assert.ok(canWriteIndex >= 0, "列表应按写权限渲染操作区");
  assert.ok(retryIndex > canWriteIndex, "重试开通按钮必须在 canWrite 权限分支内");
  const retryContext = listSource.slice(Math.max(0, retryIndex - 1600), retryIndex + 200);
  assert.match(
    retryContext,
    /row\.status\s*===\s*["']failed["']|canRetryInvitation\s*\(/,
    "重试开通按钮仅 failed 行可见",
  );
  assert.match(teamPage, /onRetry=/, "团队详情页应接线团队重试");
  assert.match(teamPage, /retryTeamInvitation\s*\(/, "团队详情页调用团队重试接口");
  assert.match(orgPage, /onRetry=/, "组织详情页应接线组织重试");
  assert.match(orgPage, /retryOrgInvitation\s*\(/, "组织详情页调用组织重试接口");

  assert.equal(invitations.invitationStatusText("accepted"), "已接受");
  assert.equal(invitations.invitationStatusText("failed"), "开通失败");
  assert.equal(invitations.invitationStatusText("applying"), "开通中");
});

test("AC-4 InviteInfo 增加 message 字段处理 retry/unavailable", () => {
  const authSource = readSource("lib/auth.ts");
  const block = /export type InviteInfo = \{([\s\S]*?)\};/.exec(authSource);
  assert.ok(block, "auth.ts 应声明 InviteInfo");
  assert.match(block[1], /message\??:\s*string/, "InviteInfo 应增加 message 字段");
  assert.match(block[1], /reason\??:\s*string/);
  const acceptSource = readSource("pages/AcceptInvite.tsx");
  assert.match(acceptSource, /reason\s*===\s*["']unavailable["']/);
  assert.match(acceptSource, /info\.message/);
  assert.match(acceptSource, /reason\s*===\s*["']retry["']/);
});

test("AC-3 邀请动作与对话线不变：无新增邀请重试工具或表单", () => {
  assert.equal(invitations.invitationPermissionAction("organization"), "org.invite");
  assert.equal(invitations.invitationPermissionAction("team"), "team.invite");
  assert.equal(invitations.invitationPermissionAction("account"), "account.write");
  const onboardingSource = readSource("lib/onboarding.ts");
  assert.ok(
    !/invitation[_-]?retry|retry_invitation/i.test(onboardingSource),
    "对话线不新增邀请重试工具或表单",
  );
  const listSource = readSource("components/app/InvitationList.tsx");
  assert.ok(!/chat/i.test(listSource), "邀请列表不新增对话入口");
});
