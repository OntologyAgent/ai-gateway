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


const permissionsModule = await import("../../src/lib/permissions.ts");
const MATRIX_SOURCE = readFileSync(
  fileURLToPath(new URL("../../server/auth/permissions.py", import.meta.url)),
  "utf8",
);

function backendMatrixRows() {
  const start = MATRIX_SOURCE.indexOf("MATRIX_ZH");
  assert.ok(start >= 0, "server/auth/permissions.py 应声明 MATRIX_ZH");
  const end = MATRIX_SOURCE.indexOf("# 中文规则", start);
  assert.ok(end > start, "应能定位 MATRIX_ZH 结束位置");
  const rows = {};
  for (const line of MATRIX_SOURCE.slice(start, end).split("\n")) {
    const match = /^\s*"([a-z_.]+)":\s*\{([^}]*)\}/.exec(line);
    if (!match) continue;
    const cells = {};
    for (const cell of match[2].matchAll(/"([a-z_]+)":\s*"([^"]+)"/g)) {
      cells[cell[1]] = cell[2];
    }
    rows[match[1]] = cells;
  }
  return rows;
}

const BACKEND_MATRIX = backendMatrixRows();

/** 按后端权限矩阵生成真实权限动作集合（仅绑定范围/本组织相关按 bound 判定），避免只配放行顺路径。 */
function realActionsFor(role, { bound = false } = {}) {
  const actions = [];
  for (const [action, cells] of Object.entries(BACKEND_MATRIX)) {
    const rule = cells[role];
    if (rule === "允许" || rule === "配置类" || rule === "价格与配额类") actions.push(action);
    else if ((rule === "仅绑定范围" || rule === "本组织相关") && bound) actions.push(action);
  }
  return actions;
}

function permsFor(role, { bound = false, ...extra } = {}) {
  return {
    role,
    actions: realActionsFor(role, { bound }),
    scope: role === "platform_admin" ? null : "org",
    accountId: "acct-self-543",
    adminOrgIds: [],
    managedTeamIds: [],
    ...extra,
  };
}

const TEAM_MEMBERS_543 = [
  { user_id: "acct-self-543", role: "admin", enabled: true },
  { user_id: "acct-other-543", role: "user", enabled: true },
  { user_id: "acct-off-admin-543", role: "admin", enabled: false },
];
const OTHER_MEMBERS_543 = [{ user_id: "acct-other-543", role: "admin", enabled: true }];

function teamCtx543(overrides = {}) {
  return {
    teamEnabled: true,
    members: TEAM_MEMBERS_543,
    teamOrgId: "org-a",
    ...overrides,
  };
}

function canWrite543(permissions, mode) {
  return permissions.actions.includes(invitations.invitationPermissionAction(mode));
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

test("页面判权逐角色：系统超管组织/团队重试入口与范围", () => {
  assert.ok(BACKEND_MATRIX["org.invite"], "后端矩阵应有 org.invite");
  assert.ok(BACKEND_MATRIX["team.invite"], "后端矩阵应有 team.invite");
  const p = permsFor("platform_admin");
  assert.ok(p.actions.includes("org.invite"));
  assert.ok(p.actions.includes("team.invite"));
  assert.equal(canWrite543(p, "organization"), true);
  assert.equal(canWrite543(p, "team"), true);
  assert.equal(permissionsModule.canManageOrgInvites(p, "org-a"), true);
  assert.equal(permissionsModule.canManageOrgInvites(p, "org-b"), true);
  assert.equal(permissionsModule.canManageTeamInvites(p, teamCtx543({ teamOrgId: "org-a" })), true);
  assert.equal(permissionsModule.canManageTeamInvites(p, teamCtx543({ teamOrgId: "org-b", members: OTHER_MEMBERS_543 })), true);
  assert.equal(permissionsModule.canManageTeamInvites(p, teamCtx543({ teamOrgId: null, members: OTHER_MEMBERS_543 })), true);
});

test("页面判权逐角色：绑定组织管理员仅本组织与挂组织团队可见可用", () => {
  const p = permsFor("org_admin", {
    bound: true,
    adminOrgIds: ["org-a"],
    managedTeamIds: ["tm-a"],
  });
  assert.equal(canWrite543(p, "organization"), true);
  assert.equal(canWrite543(p, "team"), true);
  assert.equal(permissionsModule.canManageOrgInvites(p, "org-a"), true);
  assert.equal(permissionsModule.canManageOrgInvites(p, "org-b"), false, "跨组织邀请入口隐藏");
  assert.equal(permissionsModule.canManageOrgInvites(p, ""), false);
  assert.equal(permissionsModule.canManageTeamInvites(p, teamCtx543({ teamOrgId: "org-a" })), true);
  assert.equal(
    permissionsModule.canManageTeamInvites(
      p,
      teamCtx543({ teamOrgId: "org-b", members: OTHER_MEMBERS_543 }),
    ),
    false,
    "非本组织管理范围团队邀请入口隐藏",
  );
  // 读取失败导致 adminOrgIds 为空：入口失败关闭，不放开。
  const empty = permsFor("org_admin", { bound: true, adminOrgIds: [], managedTeamIds: [] });
  assert.equal(permissionsModule.canManageOrgInvites(empty, "org-a"), false);
  assert.equal(permissionsModule.canManageTeamInvites(empty, teamCtx543()), false);
});

test("页面判权逐角色：组织来源与内部成员来源团队管理员本团队可用、跨团队与 org.invite 隐藏", () => {
  const cases = [
    { role: "org_member", label: "组织来源团队管理员" },
    { role: "internal_member", label: "内部成员来源团队管理员" },
  ];
  for (const { role, label } of cases) {
    const p = permsFor(role, { bound: true, managedTeamIds: ["tm-a"] });
    assert.ok(p.actions.includes("team.invite"), `${label} 具备 team.invite`);
    assert.equal(p.actions.includes("org.invite"), false, `${label} 不开通 org.invite`);
    assert.equal(canWrite543(p, "team"), true, `${label} 本团队邀请写权限`);
    assert.equal(canWrite543(p, "organization"), false, `${label} 组织邀请写权限隐藏`);
    assert.equal(permissionsModule.canManageTeamInvites(p, teamCtx543({ teamOrgId: "org-a" })), true);
    assert.equal(
      permissionsModule.canManageTeamInvites(
        p,
        teamCtx543({ teamOrgId: "org-a", members: OTHER_MEMBERS_543 }),
      ),
      false,
      `${label} 非本团队管理员不显示邀请入口`,
    );
    assert.equal(
      permissionsModule.canManageTeamInvites(
        p,
        teamCtx543({ teamOrgId: "org-b", members: OTHER_MEMBERS_543 }),
      ),
      false,
      `${label} 跨团队邀请入口隐藏`,
    );
    assert.equal(
      permissionsModule.canManageTeamInvites(p, teamCtx543({ teamEnabled: false })),
      false,
      `${label} 停用团队不显示邀请入口`,
    );
    assert.equal(permissionsModule.canManageOrgInvites(p, "org-a"), false, `${label} 无组织邀请入口`);
    // 账号非当前团队管理员（即使仍绑定组织）不放开。
    const other = permsFor(role, { bound: true, accountId: "acct-other-543" });
    assert.equal(
      permissionsModule.canManageTeamInvites(
        other,
        teamCtx543({ teamOrgId: "org-a", members: [TEAM_MEMBERS_543[0], TEAM_MEMBERS_543[1]] }),
      ),
      false,
    );
  }
  // 权限矩阵对照：org_member/internal_member 的 org.invite 为禁止，team.invite 为仅绑定范围。
  assert.equal(BACKEND_MATRIX["org.invite"]["org_member"], "禁止");
  assert.equal(BACKEND_MATRIX["org.invite"]["internal_member"], "禁止");
  assert.equal(BACKEND_MATRIX["team.invite"]["org_member"], "仅绑定范围");
  assert.equal(BACKEND_MATRIX["team.invite"]["internal_member"], "仅绑定范围");
});

test("页面判权逐角色：独立团队管理员无团队/邀请入口且后端 no_binding 口径不变", () => {
  for (const role of ["org_admin", "org_member", "internal_member"]) {
    const p = permsFor(role, { bound: false, managedTeamIds: ["tm-standalone"] });
    assert.equal(p.actions.includes("team.invite"), false, `${role} 无绑定会话无 team.invite`);
    assert.equal(p.actions.includes("org.invite"), false, `${role} 无绑定会话无 org.invite`);
    assert.equal(canWrite543(p, "team"), false, `${role} 独立团队无重试/邀请写入口`);
    assert.equal(canWrite543(p, "organization"), false, `${role} 独立团队无组织邀请写入口`);
    assert.equal(
      permissionsModule.canManageTeamInvites(
        p,
        teamCtx543({ teamOrgId: null, members: TEAM_MEMBERS_543 }),
      ),
      false,
      `${role} 独立团队详情页不显示邀请/重试入口`,
    );
    assert.equal(permissionsModule.canManageOrgInvites(p, "org-a"), false);
  }
  // #142 中间件例外只覆盖既有四个团队邀请路由；新重试路由不加入例外（后端用例见测试方案引用）。
  const mainSource = readFileSync(
    fileURLToPath(new URL("../../server/main.py", import.meta.url)),
    "utf8",
  );
  const actionRouteLine = /_TEAM_INVITE_ACTION_ROUTE\s*=\s*re\.compile\(r"([^"]+)"\)/.exec(mainSource);
  assert.ok(actionRouteLine, "应声明 _TEAM_INVITE_ACTION_ROUTE");
  assert.ok(actionRouteLine[1].includes("(?:resend|revoke)$"), "服务器中间件例外保持 resend|revoke");
  assert.ok(!/retry/.test(actionRouteLine[1]), "新重试路由不加入 #142 中间件例外");
});

test("页面判权逐角色：无邀请写权限角色与普通成员不渲染重试开通、直接提交 403 中文可读", () => {
  const deniedRoles = ["internal_readonly", "ops", "cost_admin"];
  for (const role of deniedRoles) {
    for (const bound of [true, false]) {
      const p = permsFor(role, { bound });
      assert.equal(canWrite543(p, "organization"), false, `${role} bound=${bound} 无组织邀请写权限`);
      assert.equal(canWrite543(p, "team"), false, `${role} bound=${bound} 无团队邀请写权限`);
      assert.equal(permissionsModule.canManageOrgInvites(p, "org-a"), false, `${role} 无组织邀请入口`);
      assert.equal(
        permissionsModule.canManageTeamInvites(p, teamCtx543()),
        false,
        `${role} 无团队邀请入口（即使成员夹具含当前账号 admin）`,
      );
    }
  }
  // 普通组织成员：有 team.invite 动作但不是当前团队管理员，页面邀请区块（含重试开通）不渲染。
  const plainMember = permsFor("org_member", { bound: true });
  assert.ok(plainMember.actions.includes("team.invite"));
  assert.equal(
    permissionsModule.canManageTeamInvites(
      plainMember,
      teamCtx543({
        members: [
          { user_id: "acct-self-543", role: "user", enabled: true },
          { user_id: "acct-other-543", role: "admin", enabled: true },
        ],
      }),
    ),
    false,
    "普通成员非团队管理员不显示邀请记录与重试按钮",
  );
  assert.equal(permissionsModule.canManageOrgInvites(plainMember, "org-a"), false);
  // 无角色/无权限上下文失败关闭。
  const anon = permsFor(null, { bound: false });
  assert.equal(canWrite543(anon, "team"), false);
  assert.equal(canWrite543(anon, "organization"), false);
  assert.equal(permissionsModule.canManageTeamInvites(anon, teamCtx543()), false);

  // 源码接线：邀请列表只在页面 canInvite 分支内渲染，列表内重试按钮只在 canWrite 分支且仅 failed 行。
  const listSource = readSource("components/app/InvitationList.tsx");
  const teamPage = readSource("pages/TeamDetail.tsx");
  const orgPage = readSource("pages/OrganizationDetail.tsx");
  assert.match(listSource, /const canWrite = can\(invitationPermissionAction\(mode\)\)/);
  assert.match(listSource, /const retryAvailable = row\.status === "failed" && Boolean\(onRetry\)/);
  assert.match(listSource, /\{row\.status === "failed" && onRetry \? \(/);
  assert.equal((listSource.match(/重试开通/g) ?? []).length, 1, "列表只有失败行重试开通一个入口");
  const canWriteIdx = listSource.indexOf("const canWrite = can(invitationPermissionAction(mode))");
  const retryBtnIdx = listSource.indexOf("重试开通");
  assert.ok(canWriteIdx >= 0 && retryBtnIdx > canWriteIdx, "重试开通按钮在 canWrite 分支内");
  const retryRegion = listSource.slice(
    listSource.indexOf('{row.status === "failed" && onRetry ? ('),
    retryBtnIdx + 20,
  );
  assert.match(retryRegion, /onClick=\{\(\) => void handleRetry\(row\)\}/, "按钮调用列表重试处理");
  assert.match(listSource, /await onRetry\(row\);[\s\S]{0,80}onRefresh\?\.\(\)/, "重试后刷新列表");
  assert.match(listSource, /setActionError\(invitationErrorTextFrom\(e\)\)/, "失败提示使用中文可读文案");
  const actionErrorStart = listSource.indexOf("{actionError ? (");
  assert.ok(actionErrorStart >= 0, "应渲染 actionError 提示区");
  const actionErrorBlock = listSource.slice(actionErrorStart, actionErrorStart + 400);
  assert.match(actionErrorBlock, /role="alert"/, "操作错误显示在可读提示区");
  assert.match(actionErrorBlock, /\{actionError\}/);
  assert.ok(
    teamPage.indexOf("const canInvite = canManageTeamInvites(permissions, {") >= 0,
    "团队详情邀请入口用统一团队邀请判定",
  );
  assert.ok(
    orgPage.indexOf("const canInvite = canManageOrgInvites(permissions, id)") >= 0,
    "组织详情邀请入口用统一组织邀请判定",
  );
  const teamInviteAt = teamPage.indexOf("{canInvite ? (");
  const teamListAt = teamPage.indexOf("<InvitationList");
  assert.ok(teamInviteAt >= 0 && teamListAt > teamInviteAt, "团队邀请记录区块受 canInvite 门控");
  const orgInviteAt = orgPage.indexOf("{canInvite ? (");
  const orgListAt = orgPage.indexOf("<InvitationList");
  assert.ok(orgInviteAt >= 0 && orgListAt > orgInviteAt, "组织邀请记录区块受 canInvite 门控");

  // 403 响应统一转中文可读提示，不回显裸 forbidden/no_binding。
  const samples = [
    { status: 403, body: { error: "forbidden", action: "team.invite", reason: "no_binding", message: "当前账号没有该操作权限。" } },
    { status: 403, body: { error: "forbidden", reason: "no_binding" } },
    { status: 403, body: { error: "forbidden" } },
    { status: 403, body: { error: "no_binding" } },
    { status: 403, body: { error: "out_of_scope" } },
    { status: 404, body: { error: "invite_not_found" } },
  ];
  for (const sample of samples) {
    const text = invitations.invitationErrorText(sample.status, sample.body);
    assert.match(text, /[\u4e00-\u9fff]/, `403/404 应显示中文可读原因: ${text}`);
    assert.ok(!/forbidden|no_binding|out_of_scope|invite_not_found/.test(text), `不得回显裸错误码: ${text}`);
  }
});

test("页面判权与能力探测：不新增 schema 探测、判权动作/字段与后端一致、403 降级中文提示", async () => {
  const files = [
    "components/app/InvitationList.tsx",
    "pages/TeamDetail.tsx",
    "pages/OrganizationDetail.tsx",
    "pages/AcceptInvite.tsx",
    "lib/invitations.ts",
  ];
  for (const file of files) {
    const source = readSource(file);
    assert.ok(
      !/\/api\/gateway\/schema|gatewaySchema|schemaProbe|checkSchemaCapability/.test(source),
      `${file} 不新增 /api/gateway/schema 类能力探测`,
    );
  }
  const permissionsSource = readSource("lib/permissions.ts");
  assert.match(permissionsSource, /permissions\.actions\.includes\(action\)/, "useCan 按会话 actions 判权");
  assert.match(permissionsSource, /actions\.includes\("org\.invite"\)/, "组织邀请入口按 org.invite 动作");
  assert.match(permissionsSource, /actions\.includes\("team\.invite"\)/, "团队邀请入口按 team.invite 动作");
  assert.match(permissionsSource, /adminOrgIds/, "组织范围字段与后端 admin_org_ids 一致");
  assert.match(permissionsSource, /managedTeamIds/, "团队范围字段与后端 admin_team_ids 一致");

  // 逐角色动作集合来自后端矩阵解析；动作守卫字段名与夹具一致。
  assert.equal(BACKEND_MATRIX["team.invite"]["platform_admin"], "允许");
  assert.equal(BACKEND_MATRIX["team.invite"]["org_admin"], "仅绑定范围");
  assert.equal(BACKEND_MATRIX["org.invite"]["org_admin"], "仅绑定范围");
  for (const role of ["platform_admin", "org_admin", "org_member", "internal_member", "internal_readonly", "ops", "cost_admin"]) {
    const boundPerms = permsFor(role, { bound: true });
    assert.equal(
      boundPerms.actions.includes("team.invite"),
      ["platform_admin", "org_admin", "org_member", "internal_member"].includes(role),
      `${role} team.invite 动作与后端矩阵一致`,
    );
    assert.equal(
      boundPerms.actions.includes("org.invite"),
      ["platform_admin", "org_admin"].includes(role),
      `${role} org.invite 动作与后端矩阵一致`,
    );
  }

  // 直接调用重试 API 被 403 拒：错误提示中文可读、非裸 forbidden，页面降级走既有 error 文案。
  const retryTeam = exportedFn(invitations, "retryTeamInvitation");
  const retryOrg = exportedFn(invitations, "retryOrgInvitation");
  const forbiddenBody = {
    error: "forbidden",
    action: "team.invite",
    reason: "no_binding",
    message: "当前账号没有该操作权限。",
  };
  await withFetch(
    async () =>
      new Response(JSON.stringify(forbiddenBody), {
        status: 403,
        headers: { "Content-Type": "application/json" },
      }),
    async () => {
      for (const call of [() => retryTeam("tm-a", "inv-1"), () => retryOrg("org-a", "inv-1")]) {
        await assert.rejects(call, (error) => {
          assert.ok(error instanceof invitations.InvitationApiError);
          assert.equal(error.status, 403);
          assert.equal(error.code, "forbidden");
          assert.equal(error.message, "当前账号没有该操作权限。");
          assert.ok(!/forbidden|no_binding/.test(error.message));
          assert.match(invitations.invitationErrorTextFrom(error), /[\u4e00-\u9fff]/);
          return true;
        });
      }
    },
  );
  await withFetch(
    async () =>
      new Response(JSON.stringify({ error: "forbidden" }), {
        status: 403,
        headers: { "Content-Type": "application/json" },
      }),
    async () => {
      await assert.rejects(
        () => retryTeam("tm-a", "inv-1"),
        (error) =>
          error instanceof invitations.InvitationApiError &&
          error.status === 403 &&
          error.message === "没有权限执行该操作。",
      );
    },
  );
});

test("被邀人接受页逐状态：failed 重试、reason retry/used/expired/invalid/unavailable", () => {
  const failed = onboarding.inviteAcceptOutcome({
    result: { accepted: true, provisioning: "failed" },
    info: { valid: true, target_type: "team", requires_password: false },
  });
  assert.equal(failed.tone, "warn");
  assert.equal(failed.detail, RETRY_MESSAGE);
  assert.equal(
    onboarding.inviteAcceptEntersAdmin({
      result: { accepted: true, created_account: true, provisioning: "failed" },
      info: { valid: true, target_type: "team" },
    }),
    false,
    "失败态不自动进入管理面",
  );
  const retryInfo = {
    valid: true,
    reason: "retry",
    target_type: "team",
    requires_password: false,
    organization_id: "org-a",
    organization_name: "组织 A",
    team_id: "tm-a",
    team_name: "团队 A",
    email: "retry@example.invalid",
    role: "user",
    role_label: "成员",
    account_id: null,
    initial_teams: [],
  };
  assert.equal(onboarding.inviteRequiresPassword(retryInfo), false);
  assert.deepEqual(onboarding.inviteAcceptPayload("tok-543", retryInfo, "ignored", "ignored"), {
    token: "tok-543",
  });

  const acceptSource = readSource("pages/AcceptInvite.tsx");
  assert.match(acceptSource, /async function retryAfterFailure\(\)[\s\S]{0,400}?acceptInvite\(token, \{\}\)/, "失败页重试用同一令牌且不带口令");
  assert.match(acceptSource, /done\.outcome\.tone === "warn" \? \([\s\S]{0,600}?重试开通/, "仅失败结果页显示重试开通按钮");
  assert.match(acceptSource, /info\.reason === "retry" \? \([\s\S]{0,200}?上次开通未完成，可点击「重试开通」再试。/, "刷新后 reason=retry 恢复重试提示");
  assert.match(acceptSource, /info\.reason === "retry"\s*\?\s*"重试开通"/, "刷新后提交按钮显示重试开通");
  assert.match(acceptSource, /reason === "unavailable"[\s\S]{0,160}?info\.message/, "unavailable 优先显示 message");
  assert.match(acceptSource, /info\.reason === "unavailable" \? null : \(/, "unavailable 不显示重发邀请提示、不声称可重试");
  assert.ok(acceptSource.includes("邀请链接已过期。"), "expired 保留过期提示");
  assert.ok(acceptSource.includes("邀请链接已使用。"), "used 保留已使用提示");
  assert.ok(acceptSource.includes(UNIFIED_INVALID), "invalid 统一无效文案");
  const invalidStart = acceptSource.indexOf("!info.valid ? (");
  const formStart = acceptSource.indexOf("<form onSubmit={submit}", invalidStart);
  assert.ok(invalidStart >= 0 && formStart > invalidStart);
  const invalidBranch = acceptSource.slice(invalidStart, formStart);
  assert.ok(!invalidBranch.includes("重试开通"), "used/expired/invalid/unavailable 无效态不显示重试开通");
  assert.match(invalidBranch, /info\.reason === "unavailable"/);
  assert.match(invalidBranch, /info\.message/);
  assert.match(invalidBranch, /info\.reason === "expired"/);
  assert.match(invalidBranch, /info\.reason === "used"/);
});
