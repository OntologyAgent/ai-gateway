import test from "node:test";
import assert from "node:assert/strict";

import {
  DEFAULT_ALLOWED_TEMPLATE_VARIABLES,
  DOMAIN_POLICY_HINT,
  POLICY_IMPACT_WARNING,
  REGISTER_NEUTRAL_HINT,
  TEMPLATE_LIMITS,
  TEMPLATE_PREVIEW_HINT,
  buildMailSettingsPayload,
  deliveryStatusText,
  deliveryStatusTone,
  formatPublicDomainWarnings,
  inviteAcceptEntersAdmin,
  inviteAcceptOutcome,
  inviteAcceptPayload,
  inviteRequiresPassword,
  inviteStatusText,
  inviteStatusTone,
  inviteTargetSummary,
  isValidEmail,
  mailSecurityText,
  mailSettingsDraft,
  normalizeDomain,
  normalizeEmailInput,
  parseDomainList,
  parseListInput,
  parseModelsInput,
  parseTemplateVariables,
  provisioningText,
  publicAuthRoute,
  registerInvalidReasonText,
  registerManualVerifyLink,
  roleScopeText,
  roleText,
  templateKeyText,
  tokenFromHash,
  validateTemplateDraft,
} from "../../src/lib/onboarding.ts";

test("onboarding：邮箱规范化与基本格式校验", () => {
  assert.equal(normalizeEmailInput("  Alice@Example.COM  "), "alice@example.com");
  assert.equal(normalizeEmailInput("   "), "");
  assert.equal(isValidEmail("alice@example.com"), true);
  assert.equal(isValidEmail("  Alice+tag@Example.CO.UK "), true);
  assert.equal(isValidEmail("a@b.c"), true);
  for (const bad of ["", "   ", "alice", "alice@", "@example.com", "a b@example.com", "a@@b.com", ".a@example.com", "a.@example.com", "a..b@example.com", "a@example..com", "a@.example.com", "a@example.com."]) {
    assert.equal(isValidEmail(bad), false, "应拒绝非法邮箱：" + bad);
  }
  assert.equal(isValidEmail("a".repeat(65) + "@example.com"), false);
  assert.equal(isValidEmail("a@" + "b".repeat(252) + ".com"), false);
});

test("onboarding：域名规范化、去重与错误提示", () => {
  assert.deepEqual(normalizeDomain(" Example.COM. "), { ok: true, value: "example.com" });
  assert.deepEqual(normalizeDomain("sub.example.com."), { ok: true, value: "sub.example.com" });
  for (const [raw, expected] of [
    ["", "邮箱域名无效。"],
    ["example", "邮箱域名无效。"],
    ["*.example.com", "邮箱域名不支持通配符，请显式列出完整域名。"],
    ["a b.com", "邮箱域名不能包含空白或控制字符。"],
    ["例子.com", "国际化域名不受支持，请使用 ASCII 或 Punycode 域名。"],
    ["a@b.com", "邮箱域名无效。"],
    ["-bad.com", "邮箱域名无效。"],
    ["bad-.com", "邮箱域名无效。"],
    ["a..com", "邮箱域名无效。"],
    ["a." + "b".repeat(64) + ".com", "邮箱域名无效。"],
  ]) {
    const result = normalizeDomain(raw);
    assert.equal(result.ok, false, "应拒绝域名：" + raw);
    if (!result.ok) assert.equal(result.error, expected, "错误文案：" + raw);
  }
});

test("onboarding：多行域名解析过滤空项并收集错误", () => {
  const parsed = parseDomainList("Example.com\n example.com.\n\nbad\n*.x.com, partner.org");
  assert.deepEqual(parsed.domains, ["example.com", "partner.org"]);
  assert.equal(parsed.errors.length, 2);
  assert.match(parsed.errors[0], /bad/);
  assert.match(parsed.errors[1], /通配符/);
  assert.deepEqual(parseDomainList("   \n\n"), { domains: [], errors: [] });
  assert.deepEqual(parseListInput("a\n b, a\n\n C "), ["a", "b", "C"]);
  assert.deepEqual(parseModelsInput("m-alpha\n\nm-beta, m-alpha"), ["m-alpha", "m-beta"]);
  assert.ok(DOMAIN_POLICY_HINT.includes("通配符"));
});

test("onboarding：公共域名提示只整理服务端结果，不硬编码黑名单", () => {
  assert.deepEqual(
    formatPublicDomainWarnings([" gmail.com 是公共邮箱域名 ", "gmail.com 是公共邮箱域名", "", "qq.com 是公共邮箱域名"]),
    ["gmail.com 是公共邮箱域名", "qq.com 是公共邮箱域名"],
  );
  assert.deepEqual(formatPublicDomainWarnings(null), []);
});

test("onboarding：模板变量解析、白名单与带空格变量名", () => {
  const parsed = parseTemplateVariables(
    "{{site_name}} 你好 {{ recipient_email }} {{ site name }} {{ unknown_x }}",
    DEFAULT_ALLOWED_TEMPLATE_VARIABLES,
  );
  assert.deepEqual(parsed.variables, ["site_name", "recipient_email"]);
  assert.deepEqual(parsed.unknown, ["site name", "unknown_x"]);
  assert.equal(parsed.malformed, false);
  assert.equal(parseTemplateVariables("{{ }}", DEFAULT_ALLOWED_TEMPLATE_VARIABLES).malformed, true);
  assert.equal(parseTemplateVariables("{{foo{{bar}}}}", DEFAULT_ALLOWED_TEMPLATE_VARIABLES).malformed, true);
  assert.equal(parseTemplateVariables("{{site_name", DEFAULT_ALLOWED_TEMPLATE_VARIABLES).malformed, true);
  assert.equal(parseTemplateVariables("{% if site_name %}", DEFAULT_ALLOWED_TEMPLATE_VARIABLES).malformed, true);
  assert.equal(parseTemplateVariables("plain text", DEFAULT_ALLOWED_TEMPLATE_VARIABLES).malformed, false);
  assert.ok(TEMPLATE_LIMITS.subject === 200 && TEMPLATE_LIMITS.html_body === 50000 && TEMPLATE_LIMITS.text_body === 50000);
  assert.ok(TEMPLATE_PREVIEW_HINT.includes("样例"));
});

test("onboarding：模板即时校验（变量白名单、必须包含邀请链接、长度）", () => {
  const allowed = DEFAULT_ALLOWED_TEMPLATE_VARIABLES;
  const valid = {
    subject: "[{{site_name}}] 邀请",
    html_body: "<p><a href=\"{{invitation_link}}\">接受邀请</a></p>",
    text_body: "请打开 {{ invitation_link }}",
  };
  assert.deepEqual(validateTemplateDraft(valid, allowed), {});

  const missing = validateTemplateDraft(
    { subject: "", html_body: "<p>没有链接</p>", text_body: "没有链接" },
    allowed,
  );
  assert.ok(missing.subject);
  assert.ok(missing.html_body);
  assert.ok(missing.text_body);

  const badVars = validateTemplateDraft(
    {
      subject: "{{invitation_link}}\n换行",
      html_body: "<p>{{invitation_link}}{{unknown_var}}</p>",
      text_body: "{{invitation_link}} {{ site name }}",
    },
    allowed,
  );
  assert.match(badVars.subject, /主题/);
  assert.match(badVars.html_body, /未知变量/);
  assert.match(badVars.text_body, /未知变量/);

  const tooLong = validateTemplateDraft(
    { ...valid, subject: "a".repeat(201), html_body: "a".repeat(50_001), text_body: "a".repeat(50_001) },
    allowed,
  );
  assert.ok(tooLong.subject);
  assert.ok(tooLong.html_body);
  assert.ok(tooLong.text_body);

  assert.equal(templateKeyText("account_invite"), "账号邀请");
  assert.equal(templateKeyText("organization_invite"), "组织邀请");
  assert.equal(templateKeyText("team_invite"), "团队邀请");
  assert.equal(templateKeyText("other"), "other");
});

test("onboarding：邀请与投递状态文案、颜色档位与未知兜底", () => {
  const cases = [
    ["pending", "待接受", "pending"],
    ["applying", "处理中", "pending"],
    ["accepted", "已接受", "ok"],
    ["failed", "失败", "warn"],
    ["revoked", "已撤销", "off"],
    ["expired", "已过期", "off"],
  ];
  for (const [status, text, tone] of cases) {
    assert.equal(inviteStatusText(status), text);
    assert.equal(inviteStatusTone(status), tone);
  }
  assert.equal(inviteStatusText("mystery"), "未知状态");
  assert.equal(inviteStatusTone("mystery"), "off");

  assert.equal(deliveryStatusText("pending"), "待发送");
  assert.equal(deliveryStatusText("sending"), "发送中");
  assert.equal(deliveryStatusText("sent"), "已发送");
  assert.equal(deliveryStatusText("failed"), "发送失败");
  assert.equal(deliveryStatusText("other"), "未知状态");
  assert.equal(deliveryStatusTone("pending"), "pending");
  assert.equal(deliveryStatusTone("sending"), "pending");
  assert.equal(deliveryStatusTone("sent"), "ok");
  assert.equal(deliveryStatusTone("failed"), "warn");
  assert.equal(deliveryStatusTone("other"), "off");

  assert.equal(provisioningText("applied"), "已开通");
  assert.equal(provisioningText("pending"), "开通处理中");
  assert.equal(provisioningText("failed"), "开通失败");
  assert.equal(provisioningText("weird"), "未知状态");
});

test("onboarding：角色中文名与范围标签复用现有映射", () => {
  assert.equal(roleText("org_admin"), "组织管理员");
  assert.equal(roleText("org_member"), "组织成员");
  assert.equal(roleText("admin"), "团队管理员");
  assert.equal(roleText("user"), "团队成员");
  assert.equal(roleText("internal_member"), "内部成员");
  assert.equal(roleText("custom_role"), "custom_role");
  assert.equal(roleText(null), "未知");
  assert.equal(roleScopeText("account"), "账号激活");
  assert.equal(roleScopeText("organization"), "组织");
  assert.equal(roleScopeText("team"), "团队");
  assert.equal(roleScopeText("weird"), "邀请");
});

test("onboarding：fragment 令牌读取与旧邀请缺省行为", () => {
  assert.equal(tokenFromHash("#token=abc%2Bdef"), "abc+def");
  assert.equal(tokenFromHash("#foo=1&token=xyz"), "xyz");
  assert.equal(tokenFromHash("#token="), "");
  assert.equal(tokenFromHash("?token=query-not-allowed"), "");
  assert.equal(tokenFromHash(""), "");
  const clean = { status: "200", fragment: "#token=secret-value" };
  assert.equal(tokenFromHash(clean.fragment), "secret-value");

  assert.equal(inviteRequiresPassword({ target_type: "account" }), true);
  assert.equal(inviteRequiresPassword({ target_type: "account", requires_password: false }), true);
  assert.equal(inviteRequiresPassword({ target_type: "organization" }), true);
  assert.equal(inviteRequiresPassword({ target_type: "organization", requires_password: false }), false);
  assert.equal(inviteRequiresPassword({ target_type: "team", requires_password: true }), true);
});

test("onboarding：邀请接受请求体按目标与账号分支构造", () => {
  assert.deepEqual(inviteAcceptPayload("t", { target_type: "account" }, "pass12345678", "ignored"), {
    token: "t",
    password: "pass12345678",
  });
  assert.deepEqual(
    inviteAcceptPayload("t", { target_type: "organization", requires_password: false }, "pass12345678", "名字"),
    { token: "t" },
  );
  assert.deepEqual(
    inviteAcceptPayload("t", { target_type: "organization", requires_password: true }, "pass12345678", " 小明 "),
    { token: "t", password: "pass12345678", display_name: "小明" },
  );
  assert.deepEqual(
    inviteAcceptPayload("t", { target_type: "team", requires_password: true }, "pass12345678", "   "),
    { token: "t", password: "pass12345678" },
  );
});

test("onboarding：邀请目标摘要与接受结果文案", () => {
  const orgInfo = {
    valid: true,
    target_type: "organization",
    email: "bob@partner.example",
    organization_id: "org-1",
    organization_name: "Partner",
    role: "org_member",
    role_label: "组织成员",
    initial_teams: [{ id: "team-1", name: "Project A" }],
    requires_password: true,
  };
  const summary = inviteTargetSummary(orgInfo);
  assert.equal(summary.scope, "组织");
  assert.equal(summary.target, "Partner");
  assert.equal(summary.role, "组织成员");
  assert.deepEqual(summary.initialTeams, ["Project A"]);
  assert.deepEqual(summary.lines, ["组织：Partner", "角色：组织成员", "初始团队：Project A", "邮箱：bob@partner.example"]);

  const teamInfo = {
    valid: true,
    target_type: "team",
    email: "carol@partner.example",
    organization_name: "Partner",
    team_id: "team-2",
    team_name: "Ops",
    role: "admin",
    role_label: "管理员",
    initial_teams: [],
    requires_password: false,
  };
  assert.deepEqual(inviteTargetSummary(teamInfo).lines, ["组织：Partner", "团队：Ops", "角色：管理员", "邮箱：carol@partner.example"]);
  const bareTeam = inviteTargetSummary({ valid: true, target_type: "team", team_id: "team-3", role: "user" });
  assert.equal(bareTeam.target, "team-3");
  assert.equal(bareTeam.role, "团队成员");

  const legacy = inviteAcceptOutcome({ result: { activated: true, login_name: "alice" }, info: { valid: true, target_type: "account" } });
  assert.equal(legacy.tone, "ok");
  assert.equal(legacy.title, "密码已设置，正在进入管理面");
  assert.match(legacy.detail, /正在打开管理面/);

  const applied = inviteAcceptOutcome({
    result: { accepted: true, created_account: true, provisioning: "applied" },
    info: { valid: true, target_type: "organization", requires_password: true },
  });
  assert.equal(applied.tone, "ok");
  assert.equal(applied.title, "邀请已接受");
  assert.match(applied.detail, /账号已创建/);
  assert.match(applied.detail, /正在进入管理面/);

  const existing = inviteAcceptOutcome({
    result: { accepted: true, created_account: false, provisioning: "applied" },
    info: { valid: true, target_type: "team", requires_password: false },
  });
  assert.match(existing.detail, /原账号/);

  const pending = inviteAcceptOutcome({
    result: { accepted: true, provisioning: "pending" },
    info: { valid: true, target_type: "team", requires_password: false },
  });
  assert.equal(pending.tone, "pending");
  assert.match(pending.title, /开通处理中/);

  const failed = inviteAcceptOutcome({
    result: { accepted: true, provisioning: "failed" },
    info: { valid: true, target_type: "team", requires_password: false },
  });
  assert.equal(failed.tone, "warn");
  // #543：失败标题保留「开通失败」语义（「默认开通失败」或「开通失败」均可），说明保留可重试与管理员提示。
  assert.match(failed.title, /开通失败/);
  assert.match(failed.detail, /管理员/);
  assert.match(failed.detail, /重试/);
});


test("onboarding：邀请接受后自动进入管理面的判定不越过处理中/失败门禁", () => {
  const orgInfo = { valid: true, target_type: "organization", requires_password: true };
  assert.equal(inviteAcceptEntersAdmin({ result: { activated: true }, info: orgInfo }), true);
  assert.equal(
    inviteAcceptEntersAdmin({
      result: { accepted: true, created_account: true, provisioning: "applied" },
      info: orgInfo,
    }),
    true,
  );
  assert.equal(
    inviteAcceptEntersAdmin({
      result: { accepted: true, created_account: false, provisioning: "applied" },
      info: orgInfo,
    }),
    false,
  );
  assert.equal(
    inviteAcceptEntersAdmin({
      result: { accepted: true, created_account: true, provisioning: "pending" },
      info: orgInfo,
    }),
    false,
  );
  assert.equal(
    inviteAcceptEntersAdmin({
      result: { accepted: true, created_account: true, provisioning: "failed" },
      info: orgInfo,
    }),
    false,
  );
  assert.equal(
    inviteAcceptEntersAdmin({
      result: { accepted: true, created_account: true },
      info: orgInfo,
    }),
    false,
  );
  assert.equal(inviteAcceptEntersAdmin({ result: {}, info: orgInfo }), false);
});

test("onboarding：注册中性提示与手工验证链接", () => {
  assert.match(REGISTER_NEUTRAL_HINT, /请联系外部组织管理员邀请加入/);
  assert.equal(
    registerManualVerifyLink("/register/verify#token=abc%2Bdef"),
    "/register/verify#token=abc%2Bdef",
  );
  assert.equal(
    registerManualVerifyLink(" /register/verify#token=abc ", "https://admin.example.com/"),
    "https://admin.example.com/register/verify#token=abc",
  );
  assert.equal(
    registerManualVerifyLink("/register/verify#token=abc", "https://admin.example.com"),
    "https://admin.example.com/register/verify#token=abc",
  );
  for (const bad of [
    null,
    undefined,
    "",
    "   ",
    "/register/verify#token=",
    "https://evil.example/register/verify#token=abc",
    "javascript:alert(1)",
    "/accept-invite#token=abc",
  ]) {
    assert.equal(registerManualVerifyLink(bad), null, "应拒绝非法链接：" + String(bad));
  }
});

test("onboarding：公开认证页路由分类", () => {
  assert.equal(publicAuthRoute("/register"), "register");
  assert.equal(publicAuthRoute("/register/"), "register");
  assert.equal(publicAuthRoute("/register/verify"), "register-verify");
  assert.equal(publicAuthRoute("/accept-invite"), "accept-invite");
  assert.equal(publicAuthRoute("/reset-password"), "reset-password");
  assert.equal(publicAuthRoute("/sso/email"), "sso-email");
  assert.equal(publicAuthRoute("/sso/email/"), "sso-email");
  assert.equal(publicAuthRoute("/sso/email/extra"), null);
  assert.equal(publicAuthRoute("/sso/other"), null);
  assert.equal(publicAuthRoute("/"), null);
  assert.equal(publicAuthRoute("/registerx"), null);
  assert.equal(publicAuthRoute("/onboarding"), null);
});

test("onboarding：注册验证链接无效原因文案", () => {
  assert.equal(registerInvalidReasonText("expired"), "验证链接已过期，请重新提交注册申请。");
  assert.equal(registerInvalidReasonText("used"), "验证链接已使用，请重新提交注册申请或直接登录。");
  assert.equal(registerInvalidReasonText("unavailable"), "注册服务暂时不可用，请稍后重试。");
  assert.equal(registerInvalidReasonText("invalid"), "验证链接无效，请检查链接是否完整或重新提交注册申请。");
  assert.equal(registerInvalidReasonText("whatever"), "验证链接无效，请检查链接是否完整或重新提交注册申请。");
});

test("onboarding：邮件配置草稿、加密方式与更新请求体", () => {
  const settings = {
    enabled: true,
    host: "smtp.example.com",
    port: 587,
    security: "starttls",
    username: "mailer",
    from_address: "noreply@example.com",
    from_name: "AI Gateway",
    reply_to: null,
    public_base_url: "https://admin.example.com",
    site_name: "AI Gateway",
    support_email: "support@example.com",
    password_configured: true,
    secret_key_available: true,
  };
  assert.deepEqual(mailSettingsDraft(settings), {
    enabled: true,
    host: "smtp.example.com",
    port: "587",
    security: "starttls",
    username: "mailer",
    from_address: "noreply@example.com",
    from_name: "AI Gateway",
    reply_to: "",
    public_base_url: "https://admin.example.com",
    site_name: "AI Gateway",
    support_email: "support@example.com",
  });
  const draft = mailSettingsDraft(settings);
  assert.equal(mailSecurityText("ssl"), "SSL/TLS");
  assert.equal(mailSecurityText("starttls"), "STARTTLS");
  assert.equal(mailSecurityText("none"), "不加密");
  assert.equal(mailSecurityText("weird"), "weird");

  const keep = buildMailSettingsPayload(draft, { password: "  keep-secret  ", clearPassword: false });
  assert.equal(keep.password, "  keep-secret  ");
  assert.equal("clear_password" in keep, false);
  assert.equal(keep.port, 587);

  const noPassword = buildMailSettingsPayload(draft, { password: "", clearPassword: false });
  assert.equal("password" in noPassword, false);
  assert.equal("clear_password" in noPassword, false);

  const cleared = buildMailSettingsPayload(draft, { password: "ignored", clearPassword: true });
  assert.equal("password" in cleared, false);
  assert.equal(cleared.clear_password, true);
  assert.equal(cleared.enabled, true);
  assert.equal(cleared.reply_to, "");
  assert.ok(POLICY_IMPACT_WARNING.includes("默认模型"));
});
