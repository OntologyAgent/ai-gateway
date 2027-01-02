import test from "node:test";
import assert from "node:assert/strict";

import {
  ACCOUNT_EMAIL_REAUTH_ACTION,
  accountEmailInfo,
  accountInviteBlockedReason,
  canResendInvitation,
  canRevokeInvitation,
  deliveryErrorText,
  deliveryStatusText,
  deliveryStatusTone,
  deliverySummaryText,
  emailInputError,
  formatIsoTime,
  formatUnixUtc,
  invitationErrorText,
  invitationErrorTextFrom,
  invitationLinkDisplay,
  invitationPermissionAction,
  invitationRoleText,
  invitationRolesFor,
  invitationScopeText,
  invitationStatusText,
  invitationStatusTone,
  invitationTargetText,
  normalizeEmailInput,
  sortInvitations,
  toInvitationDisplay,
} from "../../src/lib/invitations.ts";

test("invitations：角色中文文案与默认角色选项", () => {
  assert.equal(invitationRoleText("org_admin"), "组织管理员");
  assert.equal(invitationRoleText("org_member"), "组织成员");
  assert.equal(invitationRoleText("user"), "团队成员");
  assert.equal(invitationRoleText("admin"), "团队管理员");
  assert.equal(invitationRoleText(null), "—");
  assert.equal(invitationRoleText("custom_role"), "custom_role");

  assert.deepEqual(
    invitationRolesFor("organization").map((item) => item.value),
    ["org_member", "org_admin"],
  );
  assert.deepEqual(
    invitationRolesFor("team").map((item) => item.value),
    ["user", "admin"],
  );
  assert.deepEqual(invitationRolesFor("account"), []);
});

test("invitations：状态文案、颜色分档与旧 invited 兼容", () => {
  assert.equal(invitationStatusText("pending"), "待接受");
  assert.equal(invitationStatusText("invited"), "待接受");
  assert.equal(invitationStatusText("applying"), "开通中");
  assert.equal(invitationStatusText("accepted"), "已接受");
  assert.equal(invitationStatusText("failed"), "开通失败");
  assert.equal(invitationStatusText("revoked"), "已撤销");
  assert.equal(invitationStatusText("expired"), "已过期");
  assert.equal(invitationStatusText("something_new"), "something_new");
  assert.equal(invitationStatusText(null), "未知");

  assert.equal(invitationStatusTone("accepted"), "ok");
  assert.equal(invitationStatusTone("pending"), "pending");
  assert.equal(invitationStatusTone("invited"), "pending");
  assert.equal(invitationStatusTone("applying"), "pending");
  assert.equal(invitationStatusTone("failed"), "off");
  assert.equal(invitationStatusTone("revoked"), "off");
  assert.equal(invitationStatusTone("expired"), "off");
  assert.equal(invitationStatusTone("unknown"), "pending");
});

test("invitations：投递状态、失败原因与重试次数文案", () => {
  assert.equal(deliveryStatusText("pending"), "待发送");
  assert.equal(deliveryStatusText("sending"), "发送中");
  assert.equal(deliveryStatusText("sent"), "已发送");
  assert.equal(deliveryStatusText("failed"), "投递失败");
  assert.equal(deliveryStatusText(null), "未投递");
  assert.equal(deliveryStatusText("weird"), "weird");
  assert.equal(deliveryStatusTone("sent"), "ok");
  assert.equal(deliveryStatusTone("pending"), "pending");
  assert.equal(deliveryStatusTone("sending"), "pending");
  assert.equal(deliveryStatusTone("failed"), "off");
  assert.equal(deliveryStatusTone(null), "off");

  assert.equal(deliveryErrorText("smtp_auth_failed"), "SMTP 认证失败");
  assert.equal(deliveryErrorText("smtp_connect_failed"), "无法连接 SMTP 服务器");
  assert.equal(deliveryErrorText("smtp_timeout"), "SMTP 发送超时");
  assert.equal(deliveryErrorText(null), "未知原因");
  assert.equal(deliveryErrorText("custom_code"), "未知错误");
  // #543：开通公开码已有可读原因映射，不再落入「未知错误」；未识别码兜底语义保持不变。
  assert.notEqual(deliveryErrorText("provisioning_internal_error"), "未知错误");
  assert.ok(deliveryErrorText("provisioning_internal_error").length > 0);

  assert.equal(deliverySummaryText(null), "未通过邮件投递，可复制上述一次性链接人工发送");
  assert.equal(deliverySummaryText(null, { resendHint: true }), "未通过邮件投递；如需新链接请重发邀请");
  assert.equal(deliverySummaryText({ status: "pending" }), "邮件待发送");
  assert.equal(deliverySummaryText({ status: "sending" }), "邮件发送中");
  assert.equal(deliverySummaryText({ status: "sent", attempts: 1 }), "邮件已发送");
  assert.equal(
    deliverySummaryText({ status: "failed", attempts: 3, last_error: "smtp_timeout" }),
    "投递失败（已尝试 3 次）：SMTP 发送超时",
  );
  assert.equal(
    deliverySummaryText({ status: "failed", attempts: null, last_error: null }),
    "投递失败：未知原因",
  );
});

test("invitations：可重发/可撤销判断", () => {
  for (const status of ["pending", "expired", "invited"]) {
    assert.equal(canResendInvitation({ status }), true, `${status} 可重发`);
  }
  for (const status of ["failed", "accepted", "applying", "revoked"]) {
    assert.equal(canResendInvitation({ status }), false, `${status} 不可重发`);
  }
  assert.equal(canResendInvitation({ status: "" }), false);
  assert.equal(
    canResendInvitation({ status: "pending", consumed_at: "2026-01-01T00:00:00Z" }),
    false,
  );
  assert.equal(
    canResendInvitation({ status: "pending", revoked_at: "2026-01-01T00:00:00Z" }),
    false,
  );
  assert.equal(
    canResendInvitation({ status: "failed", consumed_at: "2026-01-01T00:00:00Z" }),
    false,
  );

  assert.equal(canRevokeInvitation({ status: "pending" }), true);
  assert.equal(canRevokeInvitation({ status: "expired" }), true);
  for (const status of ["accepted", "applying", "failed", "revoked"]) {
    assert.equal(canRevokeInvitation({ status }), false, `${status} 不可撤销`);
  }
  assert.equal(canRevokeInvitation({ status: "pending", revoked_at: "2026-01-01T00:00:00Z" }), false);
  assert.equal(canRevokeInvitation({ status: "pending", consumed_at: "2026-01-01T00:00:00Z" }), false);
});

test("invitations：范围描述（含初始团队名回退）", () => {
  assert.equal(invitationTargetText("account"), "账号激活");
  assert.equal(invitationTargetText("organization"), "组织");
  assert.equal(invitationTargetText("team"), "团队");
  assert.equal(invitationTargetText("x"), "x");
  assert.equal(
    invitationScopeText({ target_type: "account", role: null, initial_team_ids: [] }),
    "账号激活",
  );
  assert.equal(
    invitationScopeText({ target_type: "organization", role: "org_admin", initial_team_ids: ["t1", "t2"] }, { t1: "平台组" }),
    "组织 · 组织管理员 · 初始团队：平台组、t2",
  );
  assert.equal(
    invitationScopeText({ target_type: "team", role: "user", initial_team_ids: [] }),
    "团队 · 团队成员",
  );
});

test("invitations：列表按创建时间倒序且稳定", () => {
  const rows = [
    { id: "a", created_at: "2026-01-01T00:00:00Z" },
    { id: "b", created_at: null },
    { id: "c", created_at: "2026-01-03T00:00:00Z" },
    { id: "d", created_at: "2026-01-02T00:00:00Z" },
    { id: "e", created_at: "2026-01-02T00:00:00Z" },
  ];
  assert.deepEqual(
    sortInvitations(rows).map((row) => row.id),
    ["c", "d", "e", "a", "b"],
  );
});

test("invitations：展示行只保留白名单字段，不回显 token/hash/link", () => {
  const raw = {
    id: "inv_1",
    target_type: "organization",
    email: "bob@partner.example",
    organization_id: "org-1",
    team_id: null,
    role: "org_member",
    initial_team_ids: ["team-1"],
    status: "pending",
    expires_at: 1766400000,
    created_by: "u-admin",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: null,
    consumed_at: null,
    revoked_at: null,
    delivery: {
      id: "mail_1",
      status: "failed",
      attempts: 2,
      last_error: "smtp_timeout",
      token: "must-not-leak",
    },
    error: null,
    token: "secret-token-should-be-stripped",
    token_hash: "a".repeat(64),
    link: "/accept-invite#token=secret-token-should-be-stripped",
    invite: { token: "secret-token-should-be-stripped", link: "/accept-invite#token=secret-token-should-be-stripped" },
  };
  const display = toInvitationDisplay(raw);
  assert.equal(display.id, "inv_1");
  assert.equal(display.email, "bob@partner.example");
  assert.deepEqual(display.initial_team_ids, ["team-1"]);
  assert.deepEqual(display.delivery, {
    id: "mail_1",
    status: "failed",
    attempts: 2,
    last_error: "smtp_timeout",
  });
  assert.equal("token" in display, false);
  assert.equal("token_hash" in display, false);
  assert.equal("link" in display, false);
  assert.equal("invite" in display, false);
  const serialized = JSON.stringify(display);
  assert.equal(serialized.includes("secret-token-should-be-stripped"), false);
  assert.equal(serialized.includes("must-not-leak"), false);
  assert.equal(serialized.includes("a".repeat(64)), false);
});

test("invitations：一次性链接只展示业务返回相对地址，不构造域名", () => {
  assert.equal(
    invitationLinkDisplay({ link: "/accept-invite#token=abc", token: "abc" }),
    "/accept-invite#token=abc",
  );
  assert.equal(invitationLinkDisplay({ token: "abc" }), "/accept-invite#token=abc");
  assert.equal(invitationLinkDisplay({ link: null, token: null }), "");
  assert.equal(invitationLinkDisplay(null), "");
  assert.equal(invitationLinkDisplay({ link: "  /accept-invite#token=x  " }), "/accept-invite#token=x");
});

test("invitations：邮箱规范化与格式校验", () => {
  assert.equal(normalizeEmailInput("  Bob@Partner.Example "), "bob@partner.example");
  assert.equal(emailInputError(""), "请输入邮箱地址");
  assert.equal(emailInputError("   "), "请输入邮箱地址");
  assert.equal(emailInputError("bob@example.com"), null);
  assert.equal(emailInputError("  BOB@Example.COM "), null);
  assert.equal(emailInputError("bob"), "邮箱格式不正确");
  assert.equal(emailInputError("bob@@example.com"), "邮箱格式不正确");
  assert.equal(emailInputError(".bob@example.com"), "邮箱格式不正确");
  assert.equal(emailInputError("bob..x@example.com"), "邮箱格式不正确");
  assert.equal(emailInputError("bob@example"), "邮箱格式不正确");
  assert.equal(emailInputError("bob@example..com"), "邮箱格式不正确");
  assert.equal(emailInputError("bob@exa mple.com"), "邮箱格式不正确");
  assert.equal(emailInputError("a".repeat(65) + "@example.com"), "邮箱格式不正确");
});

test("invitations：错误解析覆盖 403/409/422/429 与兜底", () => {
  assert.equal(
    invitationErrorText(403, { error: "out_of_scope", message: "无权访问该目标。" }),
    "无权操作该目标：可能跨组织/跨团队，或当前角色不能邀请该邮箱。",
  );
  assert.equal(
    invitationErrorText(403, { error: "reauth_required" }),
    "此操作需要再次输入当前登录密码。",
  );
  assert.equal(
    invitationErrorText(409, { error: "invite_state_conflict" }),
    "邀请已使用或状态已变化，无法继续操作。",
  );
  assert.equal(invitationErrorText(409, { error: "email_conflict" }), "该邮箱已被其他账号使用。");
  assert.equal(invitationErrorText(422, { error: "invalid_email" }), "邮箱格式无效。");
  assert.equal(
    invitationErrorText(422, { error: "invalid_initial_teams" }),
    "初始团队无效或不属于该组织。",
  );
  assert.equal(
    invitationErrorText(429, { error: "too_many_attempts", retry_after: 30 }),
    "操作过于频繁，请 30 秒后再试。",
  );
  assert.equal(
    invitationErrorText(429, { error: "too_many_attempts" }),
    "操作过于频繁，请稍后再试。",
  );
  assert.equal(invitationErrorText(400, { error: "custom", message: "自定义错误" }), "自定义错误");
  assert.equal(invitationErrorText(400, { detail: "详细说明" }), "详细说明");
  assert.equal(invitationErrorText(403, {}), "没有权限执行该操作。");
  assert.equal(invitationErrorText(409, {}), "当前状态冲突，请刷新后重试。");
  assert.equal(invitationErrorText(422, {}), "提交的内容未通过校验，请检查后重试。");
  assert.equal(invitationErrorText(500, {}), "服务暂时不可用，请稍后重试。");
  assert.equal(invitationErrorText(0, {}), "操作失败。");
  assert.equal(invitationErrorTextFrom(new Error("网络异常")), "网络异常");
  assert.equal(invitationErrorTextFrom(null), "操作失败");
});

test("invitations：账号邮箱信息、可邀请前置条件与权限动作", () => {
  assert.deepEqual(accountEmailInfo({ email: "a@example.com", email_verified_at: "2026-01-01T00:00:00Z" }), {
    email: "a@example.com",
    verified: true,
    verifiedAt: "2026-01-01T00:00:00Z",
  });
  assert.deepEqual(accountEmailInfo({ email: "a@example.com", email_verified_at: null }), {
    email: "a@example.com",
    verified: false,
    verifiedAt: null,
  });
  assert.deepEqual(accountEmailInfo({ email: "  ", email_verified_at: "2026-01-01T00:00:00Z" }), {
    email: null,
    verified: false,
    verifiedAt: "2026-01-01T00:00:00Z",
  });
  assert.deepEqual(accountEmailInfo(null), { email: null, verified: false, verifiedAt: null });

  assert.equal(
    accountInviteBlockedReason({ hasAccount: false, email: null, status: null }),
    "该用户还没有登录账号，无法设置权威邮箱或发送账号邀请。",
  );
  assert.equal(
    accountInviteBlockedReason({ hasAccount: true, email: null, status: "invited" }),
    "账号还没有权威邮箱，请先设置邮箱后再发送邀请。",
  );
  assert.equal(
    accountInviteBlockedReason({ hasAccount: true, email: "a@example.com", status: "active" }),
    "账号已激活，发送邀请仅适用于待激活或已停用账号。",
  );
  assert.equal(
    accountInviteBlockedReason({ hasAccount: true, email: "a@example.com", status: "invited" }),
    null,
  );
  assert.equal(
    accountInviteBlockedReason({ hasAccount: true, email: "a@example.com", status: "disabled" }),
    null,
  );

  assert.equal(invitationPermissionAction("account"), "account.write");
  assert.equal(invitationPermissionAction("organization"), "org.invite");
  assert.equal(invitationPermissionAction("team"), "team.invite");
  assert.equal(ACCOUNT_EMAIL_REAUTH_ACTION, "account.email");

  assert.equal(formatUnixUtc(1766400000), "2025-12-22 10:40 UTC");
  assert.equal(formatUnixUtc(null), "—");
  assert.equal(formatIsoTime("2026-01-02T03:04:05Z"), "2026-01-02 03:04 UTC");
  assert.equal(formatIsoTime(null), "—");
  assert.equal(formatIsoTime("not-a-date"), "not-a-date");
});
