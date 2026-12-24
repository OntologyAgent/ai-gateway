import test from "node:test";
import assert from "node:assert/strict";

import {
  consumeSsoCallbackNotice,
  identityLastLoginText,
  identityProviderLabel,
  parseSsoEmailInfo,
  parseSsoIdentities,
  parseSsoProviders,
  safeAuthorizationUrl,
  ssoBindMessage,
  ssoErrorMessage,
  ssoStartHref,
} from "../../src/lib/sso.ts";

test("sso：提供商解析只保留白名单字段并去重", () => {
  const providers = parseSsoProviders({
    providers: [
      { provider_id: "dingtalk", display_name: "钉钉", icon: "dingtalk", client_secret: "nope" },
      { provider_id: "feishu", display_name: "", icon: null },
      { provider_id: "dingtalk", display_name: "重复", icon: "x" },
      { provider_id: "", display_name: "空" },
      null,
    ],
  });
  assert.deepEqual(providers, [
    { provider_id: "dingtalk", display_name: "钉钉", icon: "dingtalk" },
    { provider_id: "feishu", display_name: "feishu", icon: null },
  ]);
  assert.equal(JSON.stringify(providers).includes("secret"), false);
  assert.deepEqual(parseSsoProviders(null), []);
  assert.deepEqual(parseSsoProviders({ providers: "x" }), []);
});

test("sso：外部身份解析只取非敏感字段", () => {
  const rows = parseSsoIdentities({
    identities: [
      {
        provider: "dingtalk",
        external_subject: "sub-1",
        email_at_provider: "alice@example.com",
        verified_at: "2026-12-22T00:00:00Z",
        last_login_at: null,
        created_at: "2026-12-21T00:00:00Z",
        access_token: "secret-token",
        refresh_token: "secret-refresh",
      },
      { provider: "", external_subject: "x" },
      null,
    ],
  });
  assert.equal(rows.length, 1);
  assert.equal(rows[0].provider, "dingtalk");
  assert.equal(rows[0].external_subject, "sub-1");
  assert.equal(rows[0].email_at_provider, "alice@example.com");
  assert.equal(rows[0].last_login_at, null);
  assert.equal(JSON.stringify(rows).includes("token"), false);
  assert.deepEqual(parseSsoIdentities([]), []);
  assert.deepEqual(parseSsoIdentities({ identities: null }), []);
});

test("sso：登录错误码文案覆盖关键稳定码", () => {
  assert.match(ssoErrorMessage("sso_provider_not_configured"), /未配置/);
  assert.match(ssoErrorMessage("sso_state_mismatch"), /状态不匹配/);
  assert.match(ssoErrorMessage("sso_transaction_expired"), /过期/);
  assert.match(ssoErrorMessage("sso_login_denied"), /不满足登录条件/);
  assert.match(ssoErrorMessage("sso_account_disabled"), /停用/);
  assert.match(ssoErrorMessage("sso_account_exists_bind_required"), /绑定/);
  assert.match(ssoErrorMessage("sso_account_link_conflict"), /自动合并/);
  assert.match(ssoErrorMessage("sso_email_ticket_invalid"), /验证请求无效/);
  assert.match(ssoErrorMessage("sso_email_ticket_expired"), /过期/);
  assert.match(ssoErrorMessage("sso_email_ticket_used"), /已使用/);
  assert.match(ssoErrorMessage("sso_email_invalid"), /链接无效/);
  assert.match(ssoErrorMessage("sso_email_expired"), /链接已过期/);
  assert.match(ssoErrorMessage("sso_email_used"), /已使用/);
  assert.match(ssoErrorMessage("sso_email_delivery_unavailable"), /暂时无法发送/);
  assert.match(ssoErrorMessage("sso_bind_session_mismatch"), /会话/);
  assert.match(ssoErrorMessage("sso_provider_error"), /提供商/);
  assert.match(ssoErrorMessage("sso_provider_unavailable"), /暂时不可用/);
  assert.equal(ssoErrorMessage(""), "登录失败，请重新发起登录或联系管理员。");
  assert.equal(ssoErrorMessage("unknown_code"), "登录失败，请重新发起登录或联系管理员。");
});

test("sso：绑定/解绑文案与防锁死提示", () => {
  assert.match(ssoBindMessage("last_login_method"), /至少保留一种登录方式/);
  assert.match(ssoBindMessage("last_login_method"), /最后一个/);
  assert.match(ssoBindMessage("identity_already_bound"), /已绑定/);
  assert.match(ssoBindMessage("identity_account_conflict"), /先解绑/);
  assert.match(ssoBindMessage("identity_not_found"), /不存在/);
  assert.match(ssoBindMessage("sso_bind_session_mismatch"), /会话/);
  assert.equal(ssoBindMessage("ok"), "外部身份已绑定。");
  assert.equal(ssoBindMessage(null), "操作失败，请稍后重试。");
  assert.equal(ssoBindMessage("unknown"), "操作失败，请稍后重试。");
});

test("sso：提供商名与最近登录展示", () => {
  assert.equal(identityProviderLabel("dingtalk"), "钉钉");
  assert.equal(identityProviderLabel("feishu"), "飞书");
  assert.equal(identityProviderLabel("entra"), "Microsoft Entra");
  assert.equal(identityProviderLabel("custom", [{ provider_id: "custom", display_name: "企业 SSO", icon: null }]), "企业 SSO");
  assert.equal(identityProviderLabel("custom"), "custom");
  assert.equal(identityProviderLabel(""), "外部身份");
  assert.equal(identityLastLoginText({ last_login_at: null }), "尚未通过该方式登录");
  assert.equal(identityLastLoginText({ last_login_at: "2026-12-22T00:00:00Z" }), "2026-12-22T00:00:00Z");
  assert.equal(identityLastLoginText(null), "尚未通过该方式登录");
});

test("sso：登录开始地址编码与安全跳转校验", () => {
  assert.equal(ssoStartHref("dingtalk"), "/api/auth/sso/dingtalk/start");
  assert.equal(ssoStartHref("a/b c"), "/api/auth/sso/a%2Fb%20c/start");
  assert.equal(ssoStartHref("dingtalk", "https://admin.example.com"), "https://admin.example.com/api/auth/sso/dingtalk/start");
  assert.equal(safeAuthorizationUrl("https://login.example.com/auth?state=x"), "https://login.example.com/auth?state=x");
  assert.equal(safeAuthorizationUrl("http://localhost:8080/auth"), "http://localhost:8080/auth");
  assert.equal(safeAuthorizationUrl("javascript:alert(1)"), null);
  assert.equal(safeAuthorizationUrl("data:text/html,x"), null);
  assert.equal(safeAuthorizationUrl(""), null);
});

test("sso：回调查询参数提示一次性消费并清理", () => {
  const login = consumeSsoCallbackNotice("?sso_error=sso_account_disabled&tab=login", "login");
  assert.match(login.message, /停用/);
  assert.equal(login.tone, "error");
  assert.equal(login.cleanSearch, "?tab=login");

  const security = consumeSsoCallbackNotice("?sso_error=last_login_method", "security");
  assert.match(security.message, /至少保留一种登录方式/);
  assert.equal(security.tone, "error");
  assert.equal(security.cleanSearch, "");

  const ok = consumeSsoCallbackNotice("?sso_bind=ok&sso_error=", "security");
  assert.equal(ok.message, "外部身份已绑定。");
  assert.equal(ok.tone, "ok");
  assert.equal(ok.cleanSearch, "");

  const none = consumeSsoCallbackNotice("?foo=bar", "login");
  assert.equal(none.message, null);
  assert.equal(none.tone, null);
  assert.equal(none.cleanSearch, "?foo=bar");
});

test("sso：邮箱补录状态解析只保留白名单字段", () => {
  assert.deepEqual(
    parseSsoEmailInfo({
      valid: true,
      provider: "dingtalk",
      expires_at: 1800000600,
      site_name: "AI Gateway",
      subject: "sub-secret",
      ticket: "ticket-secret",
      token: "token-secret",
    }),
    {
      valid: true,
      provider: "dingtalk",
      expires_at: 1800000600,
      site_name: "AI Gateway",
      reason: undefined,
    },
  );
  assert.deepEqual(
    parseSsoEmailInfo({ valid: false, reason: "expired", provider: "dingtalk", expires_at: 1 }),
    { valid: false, provider: undefined, expires_at: undefined, site_name: undefined, reason: "expired" },
  );
  assert.deepEqual(parseSsoEmailInfo(null), {
    valid: false, provider: undefined, expires_at: undefined, site_name: undefined, reason: undefined,
  });
  assert.deepEqual(parseSsoEmailInfo({ valid: true, provider: "", expires_at: "soon", site_name: "  " }), {
    valid: true, provider: undefined, expires_at: undefined, site_name: undefined, reason: undefined,
  });
  const rendered = JSON.stringify(parseSsoEmailInfo({ valid: true, subject: "s", ticket: "t", token: "x" }));
  assert.equal(rendered.includes("secret"), false);
});
