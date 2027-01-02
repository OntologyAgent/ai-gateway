export type Permissions = {
  role: string | null;
  role_label?: string | null;
  actions: string[];
  scope?: string | null;
  audit_filter?: boolean | string | null;
  /** 当前账号编号（仅前端权限上下文内部传递，不来自接口响应字段）。 */
  accountId?: string | null;
  /** #482：逐组织 / 逐团队写范围，由既有只读接口在前端推导，不来自接口响应字段。 */
  adminOrgIds?: string[];
  managedTeamIds?: string[];
};

export type Account = {
  id: string;
  kind: "internal" | "external" | string;
  login_name: string;
  display_name: string;
  role?: string | null;
  must_change_password: boolean;
};

export type Session = {
  authenticated: boolean;
  via?: string;
  account?: Account | null;
  permissions?: Permissions;
  expires_at: number;
  ttl?: number;
  idle_ttl?: number;
  idle_expires_at?: number;
};

export type InviteInfo = {
  valid: boolean;
  reason?: string;
  message?: string;
  target_type?: string;
  account_id?: string | null;
  login_name?: string;
  display_name?: string;
  email?: string;
  organization_id?: string | null;
  organization_name?: string | null;
  team_id?: string | null;
  team_name?: string | null;
  role?: string | null;
  role_label?: string | null;
  initial_teams?: { id?: string | null; name?: string | null }[];
  requires_password?: boolean;
  expires_at?: number;
};

export type ResetInfo = {
  valid: boolean;
  reason?: string;
  login_name?: string;
  display_name?: string;
  expires_at?: string;
};

export type RegisterInfo = {
  enabled: boolean;
  site_name?: string;
  support_email?: string;
};

export type RegisterVerifyInfo = {
  valid: boolean;
  reason?: string;
  email?: string;
  expires_at?: number;
  site_name?: string;
};

export type AcceptRegistrationResult =
  | { ok: true; activated: boolean; login_name?: string; provisioning: string }
  | { ok: false; error: string };

export type AcceptInviteResult =
  | {
      ok: true;
      activated?: boolean;
      accepted?: boolean;
      created_account?: boolean;
      login_name?: string;
      provisioning?: string;
      message?: string;
    }
  | { ok: false; error: string };

export type RegisterSubmitResult =
  | { ok: true; message: string; verificationLink?: string; verificationExpiresAt?: number }
  | { ok: false; error: string; retryAfter?: number };

export type ApiErrorBody = {
  error?: string;
  message?: string;
  detail?: string;
  retry_after?: number;
  fields?: Record<string, string>;
  field?: string;
};

/** 结构化接口错误：保留字段级错误、错误码与限流等待秒数，页面不展示后端内部细节。 */
export class ApiError extends Error {
  code: string;
  status: number;
  fields?: Record<string, string>;
  field?: string;
  retryAfter?: number;

  constructor(
    message: string,
    init: { code?: string; status?: number; fields?: Record<string, string>; field?: string; retryAfter?: number } = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.code = init.code ?? "";
    this.status = init.status ?? 0;
    this.fields = init.fields;
    this.field = init.field;
    this.retryAfter = init.retryAfter;
  }
}

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

const ERROR_MESSAGES: Record<string, string> = {
  invalid_credentials: "登录名或密码不正确",
  too_many_attempts: "尝试次数过多，请稍后再试",
  admin_db_unavailable: "管理库不可用，请联系管理员",
  invite_invalid: "邀请链接无效，或账号/目标组织与团队已停用。",
  invite_expired: "邀请链接已过期",
  invite_used: "邀请链接已使用",
  current_password_invalid: "当前密码不正确",
  password_same: "新密码不能与当前密码相同",
  password_state_changed: "密码状态已变化，请重新登录后再试",
  admin_password_invalid: "管理员密码不正确",
  password_policy: "密码至少 12 个字符",
  password_mismatch: "两次输入的密码不一致",
  invalid_display_name: "展示名无效",
  reset_invalid: "重置链接无效",
  reset_expired: "重置链接已过期",
  reset_used: "重置链接已使用",
  invalid_email: "邮箱格式无效",
  registration_invalid: "注册验证链接无效",
  registration_expired: "注册验证链接已过期",
  registration_used: "注册验证链接已使用",
  registration_unavailable: "注册暂时不可用，请稍后再试",
  onboarding_policy_invalid: "自助注册配置不可用，请联系管理员",
  email_conflict: "邮箱已被其他账号使用",
  provisioning_failed: "开通未完成，可点击「重试开通」再试；若仍失败，请联系组织管理员或平台管理员重试。",
  reauth_required: "敏感操作需要输入当前密码再次验证",
  reauth_expired: "二次验证已过期，请重新输入当前密码",
  reauth_consumed: "这次二次验证已经用过，请重新输入当前密码",
  reauth_invalid: "二次验证无效，请重新输入当前密码",
  reauth_scope_mismatch: "二次验证与当前操作不匹配，请重新验证",
  invalid_reauth_action: "二次验证动作无效",
  invalid_parameters: "请求参数无效",
  invalid_mail_settings: "邮件配置无效",
  invalid_mail_template: "邮件模板无效",
  invalid_template_key: "模板键无效",
  invalid_recipient: "收件人邮箱格式无效",
  invalid_onboarding_policy: "入驻策略无效",
  mail_not_configured: "系统邮件服务未配置",
  mail_secret_key_unavailable: "系统邮件密钥未配置，无法处理授权码",
  mail_secret_invalid: "系统邮件密钥无效",
  mail_secret_unreadable: "系统邮件凭据无法解密，请重新保存授权码",
  mail_secret_unavailable: "系统邮件凭据无法解密，请重新保存授权码",
  delivery_not_found: "投递记录不存在",
  delivery_not_failed: "只有失败的投递可以重试",
  invalid_delivery_status: "投递状态无效",
  onboarding_job_not_found: "开通任务不存在",
};

function messageForBody(body: ApiErrorBody, fallback: string, status: number): string {
  if (typeof body.message === "string" && body.message) return body.message;
  if (body.error === "too_many_attempts" && typeof body.retry_after === "number" && body.retry_after > 0) {
    return `尝试次数过多，请 ${body.retry_after} 秒后再试`;
  }
  const mapped = ERROR_MESSAGES[body.error ?? ""];
  if (mapped) return mapped;
  return `${fallback}（HTTP ${status}）`;
}

async function readErrorBody(res: Response): Promise<ApiErrorBody> {
  return (await res.json().catch(() => ({}))) as ApiErrorBody;
}

async function errorMessage(res: Response, fallback: string): Promise<string> {
  return messageForBody(await readErrorBody(res), fallback, res.status);
}

async function apiFailure(res: Response, fallback: string): Promise<ApiError> {
  const body = await readErrorBody(res);
  return new ApiError(messageForBody(body, fallback, res.status), {
    code: body.error ?? "",
    status: res.status,
    fields: body.fields,
    field: body.field,
    retryAfter: body.retry_after,
  });
}

async function onboardingRequest<T>(
  path: string,
  init: RequestInit | undefined,
  fallback: string,
): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(init?.body ? { "Content-Type": "application/json" } : {}),
    ...((init?.headers as Record<string, string> | undefined) ?? {}),
  };
  const res = await fetch(`${BASE}${path}`, { ...init, headers });
  if (res.status === 401) window.dispatchEvent(new Event("agw:unauthorized"));
  if (!res.ok) throw await apiFailure(res, fallback);
  return (await res.json()) as T;
}

export async function getSession(): Promise<Session | null> {
  const res = await fetch(`${BASE}/api/auth/session`, { headers: { Accept: "application/json" } });
  if (res.status === 401) return null;
  if (!res.ok) throw new Error(`session ${res.status}`);
  return (await res.json()) as Session;
}

export async function loginWithPassword(username: string, password: string): Promise<{ ok: true } | { ok: false; error: string }> {
  const res = await fetch(`${BASE}/api/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  if (res.ok) return { ok: true };
  return { ok: false, error: await errorMessage(res, "登录失败") };
}

export async function logout(): Promise<void> {
  await fetch(`${BASE}/api/auth/logout`, { method: "POST" });
}

export async function getRegisterInfo(): Promise<RegisterInfo> {
  const res = await fetch(`${BASE}/api/auth/register/info`, { headers: { Accept: "application/json" } });
  if (!res.ok) throw await apiFailure(res, "读取注册信息失败");
  const body = (await res.json()) as RegisterInfo;
  return {
    enabled: Boolean(body.enabled),
    site_name: typeof body.site_name === "string" ? body.site_name : undefined,
    support_email: typeof body.support_email === "string" ? body.support_email : undefined,
  };
}

export async function submitRegistration(email: string): Promise<RegisterSubmitResult> {
  let res: Response;
  try {
    res = await fetch(`${BASE}/api/auth/register`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ email }),
    });
  } catch {
    return { ok: false, error: "管理面不可达，请稍后再试" };
  }
  const body = (await res.json().catch(() => ({}))) as ApiErrorBody & {
    message?: string;
    verification_link?: string;
    verification_expires_at?: number;
  };
  if (res.ok) {
    const link = typeof body.verification_link === "string" && body.verification_link
      ? body.verification_link
      : undefined;
    return {
      ok: true,
      message: typeof body.message === "string" && body.message
        ? body.message
        : "如果该邮箱符合条件，验证邮件已发送，请查收；否则请联系外部组织管理员邀请加入。",
      ...(link ? { verificationLink: link } : {}),
      ...(link && typeof body.verification_expires_at === "number"
        ? { verificationExpiresAt: body.verification_expires_at }
        : {}),
    };
  }
  if (res.status === 429) {
    const wait = typeof body.retry_after === "number" && body.retry_after > 0 ? body.retry_after : undefined;
    return {
      ok: false,
      error: wait ? `请求过于频繁，请 ${wait} 秒后再试` : "请求过于频繁，请稍后再试",
      retryAfter: wait,
    };
  }
  return { ok: false, error: messageForBody(body, "提交注册申请失败", res.status) };
}

export async function getRegisterVerifyInfo(token: string): Promise<RegisterVerifyInfo> {
  if (!token) return { valid: false, reason: "invalid" };
  let res: Response;
  try {
    res = await fetch(`${BASE}/api/auth/register/verify/info`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ token }),
    });
  } catch {
    return { valid: false, reason: "unavailable" };
  }
  if (!res.ok) return { valid: false, reason: res.status >= 500 ? "unavailable" : "invalid" };
  const body = (await res.json().catch(() => ({}))) as RegisterVerifyInfo;
  return {
    valid: Boolean(body.valid),
    reason: typeof body.reason === "string" ? body.reason : undefined,
    email: typeof body.email === "string" ? body.email : undefined,
    expires_at: typeof body.expires_at === "number" ? body.expires_at : undefined,
    site_name: typeof body.site_name === "string" ? body.site_name : undefined,
  };
}

export async function acceptRegistration(
  token: string,
  password: string,
  displayName: string,
): Promise<AcceptRegistrationResult> {
  let res: Response;
  try {
    res = await fetch(`${BASE}/api/auth/register/verify/accept`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ token, password, display_name: displayName }),
    });
  } catch {
    return { ok: false, error: "管理面不可达，请稍后再试" };
  }
  const body = (await res.json().catch(() => ({}))) as ApiErrorBody & {
    activated?: boolean;
    login_name?: string;
    provisioning?: string;
  };
  if (res.ok) {
    return {
      ok: true,
      activated: Boolean(body.activated),
      login_name: typeof body.login_name === "string" ? body.login_name : undefined,
      provisioning: typeof body.provisioning === "string" ? body.provisioning : "pending",
    };
  }
  return { ok: false, error: messageForBody(body, "设置密码并激活失败", res.status) };
}

export async function getInviteInfo(token: string): Promise<InviteInfo> {
  const res = await fetch(`${BASE}/api/auth/invite/info`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ token }),
  });
  if (!res.ok) return { valid: false, reason: "invalid" };
  return (await res.json()) as InviteInfo;
}

export async function acceptInvite(
  token: string,
  passwordOrOptions?: string | { password?: string; display_name?: string },
  displayName?: string,
): Promise<AcceptInviteResult> {
  const options = typeof passwordOrOptions === "string"
    ? { password: passwordOrOptions, display_name: displayName }
    : (passwordOrOptions ?? {});
  const payload: Record<string, string> = { token };
  if (options.password !== undefined) payload.password = options.password;
  const name = typeof options.display_name === "string" ? options.display_name.trim() : "";
  if (name) payload.display_name = name;
  let res: Response;
  try {
    res = await fetch(`${BASE}/api/auth/invite/accept`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(payload),
    });
  } catch {
    return { ok: false, error: "管理面不可达，请稍后再试" };
  }
  const body = (await res.json().catch(() => ({}))) as ApiErrorBody & {
    activated?: boolean;
    accepted?: boolean;
    created_account?: boolean;
    login_name?: string;
    provisioning?: string;
  };
  if (res.ok) {
    return {
      ok: true,
      activated: body.activated === true,
      accepted: body.accepted === true,
      created_account: body.created_account === true,
      login_name: typeof body.login_name === "string" ? body.login_name : undefined,
      provisioning: typeof body.provisioning === "string" ? body.provisioning : undefined,
    };
  }
  if (res.status === 503 && body.accepted === true) {
    return {
      ok: true,
      accepted: true,
      provisioning: "failed",
      message: typeof body.message === "string" ? body.message : "开通未完成，可点击「重试开通」再试；若仍失败，请联系组织管理员或平台管理员重试。",
    };
  }
  return { ok: false, error: messageForBody(body, "接受邀请失败", res.status) };
}

export async function forgotPassword(login: string): Promise<{ ok: true; message: string } | { ok: false; error: string }> {
  const res = await fetch(`${BASE}/api/auth/forgot-password`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ login_name: login }),
  });
  if (res.ok) {
    const body = (await res.json().catch(() => ({}))) as { message?: string };
    return { ok: true, message: body.message ?? "如果该账号存在，重置链接已发送到账号邮箱" };
  }
  return { ok: false, error: await errorMessage(res, "提交找回请求失败") };
}

export async function getResetPasswordInfo(token: string): Promise<ResetInfo> {
  const res = await fetch(`${BASE}/api/auth/reset-password/info`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ token }),
  });
  if (!res.ok) return { valid: false, reason: "invalid" };
  return (await res.json()) as ResetInfo;
}

export async function acceptResetPassword(token: string, password: string, confirm_password: string): Promise<{ ok: true } | { ok: false; error: string }> {
  const res = await fetch(`${BASE}/api/auth/reset-password/accept`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token, password, confirm_password }),
  });
  if (res.ok) return { ok: true };
  return { ok: false, error: await errorMessage(res, "重置密码失败") };
}

export async function changePassword(currentPassword: string, newPassword: string): Promise<{ ok: true } | { ok: false; error: string }> {
  const res = await fetch(`${BASE}/api/auth/password/change`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
  });
  if (res.status === 401) window.dispatchEvent(new Event("agw:unauthorized"));
  if (res.ok) return { ok: true };
  return { ok: false, error: await errorMessage(res, "修改密码失败") };
}

// ── 入驻设置：二次认证与平台配置接口 ─────────────────────────

export type ReauthOnboardingResult = { ok: true; token: string } | { ok: false; error: string };

/** 敏感操作二次验证：换取绑定固定动作 + 目标的一次性凭证，仅在内存中返回给调用方。 */
export async function reauthOnboarding(
  password: string,
  action: string,
  target = "",
): Promise<ReauthOnboardingResult> {
  let res: Response;
  try {
    res = await fetch(`${BASE}/api/auth/reauth`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ password, purpose: "onboarding", action, target }),
    });
  } catch {
    return { ok: false, error: "管理面不可达，请稍后再试" };
  }
  const body = (await res.json().catch(() => ({}))) as ApiErrorBody & { reauth_token?: string };
  if (res.ok) {
    const token = typeof body.reauth_token === "string" ? body.reauth_token : "";
    if (!token) return { ok: false, error: "二次验证没有返回凭证" };
    return { ok: true, token };
  }
  if (res.status === 401 && body.error === "unauthenticated") {
    window.dispatchEvent(new Event("agw:unauthorized"));
  }
  if (res.status === 401 && body.error === "invalid_credentials") {
    return { ok: false, error: "密码不正确" };
  }
  return { ok: false, error: messageForBody(body, "二次验证失败", res.status) };
}

/** 订阅生命周期手动检查的二次验证：换取一次性凭证，服务端核销后执行。 */
export async function reauthSubscriptionLifecycle(password: string): Promise<ReauthOnboardingResult> {
  let res: Response;
  try {
    res = await fetch(`${BASE}/api/auth/reauth`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ password, purpose: "subscription_lifecycle" }),
    });
  } catch {
    return { ok: false, error: "管理面不可达，请稍后再试" };
  }
  const body = (await res.json().catch(() => ({}))) as ApiErrorBody & { reauth_token?: string };
  if (res.ok) {
    const token = typeof body.reauth_token === "string" ? body.reauth_token : "";
    if (!token) return { ok: false, error: "二次验证没有返回凭证" };
    return { ok: true, token };
  }
  if (res.status === 401 && body.error === "unauthenticated") {
    window.dispatchEvent(new Event("agw:unauthorized"));
  }
  if (res.status === 401 && body.error === "invalid_credentials") {
    return { ok: false, error: "密码不正确" };
  }
  return { ok: false, error: messageForBody(body, "二次验证失败", res.status) };
}

export type MailSettings = {
  enabled: boolean;
  host: string;
  port: number;
  security: string;
  username: string | null;
  from_address: string;
  from_name: string;
  reply_to: string | null;
  public_base_url: string;
  site_name: string;
  support_email: string | null;
  password_configured: boolean;
  password_set_at?: string | null;
  secret_key_available: boolean;
  updated_by?: string | null;
  updated_at?: string | null;
  created_at?: string | null;
};

export type MailSettingsPayload = {
  enabled: boolean;
  host: string;
  port: number;
  security: string;
  username: string;
  from_address: string;
  from_name: string;
  reply_to: string;
  public_base_url: string;
  site_name: string;
  support_email: string;
  password?: string;
  clear_password?: boolean;
};

export type DeliveryRef = { id: string; status: string };

export type MailTemplateDefault = { subject: string; html_body: string; text_body: string };

export type MailTemplate = {
  template_key: string;
  version: number;
  subject: string;
  html_body: string;
  text_body: string;
  updated_by?: string | null;
  updated_at?: string | null;
  default?: MailTemplateDefault | null;
};

export type MailTemplatesPayload = {
  templates: MailTemplate[];
  allowed_variables: string[];
  limits: { subject: number; html_body: number; text_body: number };
};

export type MailTemplateDraft = { subject: string; html_body: string; text_body: string };

export type MailTemplatePreview = { subject: string; html: string; text: string };

export type OnboardingPolicy = {
  self_registration_enabled: boolean;
  allowed_email_domains: string[];
  default_account_kind: string;
  default_role: string;
  default_organization_id: string;
  default_org_role: string;
  default_team_id: string;
  default_team_role: string;
  default_project_id: string | null;
  default_models: string[];
  updated_by?: string | null;
  updated_at?: string | null;
  validation?: { valid: boolean; fields: Record<string, string> };
  public_domain_warnings?: string[];
};

export type OnboardingPolicyInput = {
  self_registration_enabled: boolean;
  allowed_email_domains: string[];
  default_account_kind?: string;
  default_role?: string;
  default_organization_id: string;
  default_org_role: string;
  default_team_id: string;
  default_team_role: string;
  default_project_id: string | null;
  default_models: string[];
};

export type MailDelivery = {
  id: string;
  mail_type: string;
  template_key?: string | null;
  template_version?: number | null;
  recipient_email: string;
  related_kind?: string | null;
  related_id?: string | null;
  status: string;
  attempts: number;
  next_attempt_at?: string | number | null;
  last_error?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  sent_at?: string | null;
};

export async function getMailSettings(): Promise<MailSettings> {
  return onboardingRequest<MailSettings>("/api/onboarding/mail", undefined, "读取邮件配置失败");
}

export async function updateMailSettings(input: MailSettingsPayload, reauthToken: string): Promise<MailSettings> {
  return onboardingRequest<MailSettings>(
    "/api/onboarding/mail",
    { method: "PUT", headers: { "X-Reauth-Token": reauthToken }, body: JSON.stringify(input) },
    "保存邮件配置失败",
  );
}

export async function testMail(to: string, reauthToken: string): Promise<{ delivery: DeliveryRef }> {
  return onboardingRequest<{ delivery: DeliveryRef }>(
    "/api/onboarding/mail/test",
    { method: "POST", headers: { "X-Reauth-Token": reauthToken }, body: JSON.stringify({ to }) },
    "发送测试邮件失败",
  );
}

export async function getMailTemplates(): Promise<MailTemplatesPayload> {
  return onboardingRequest<MailTemplatesPayload>("/api/onboarding/mail/templates", undefined, "读取邮件模板失败");
}

export async function updateMailTemplate(
  key: string,
  draft: MailTemplateDraft,
  reauthToken: string,
): Promise<MailTemplate> {
  return onboardingRequest<MailTemplate>(
    `/api/onboarding/mail/templates/${encodeURIComponent(key)}`,
    { method: "PUT", headers: { "X-Reauth-Token": reauthToken }, body: JSON.stringify(draft) },
    "保存邮件模板失败",
  );
}

export async function previewMailTemplate(key: string, draft: MailTemplateDraft): Promise<MailTemplatePreview> {
  return onboardingRequest<MailTemplatePreview>(
    `/api/onboarding/mail/templates/${encodeURIComponent(key)}/preview`,
    { method: "POST", body: JSON.stringify(draft) },
    "预览邮件模板失败",
  );
}

export async function resetMailTemplate(key: string, reauthToken: string): Promise<MailTemplate> {
  return onboardingRequest<MailTemplate>(
    `/api/onboarding/mail/templates/${encodeURIComponent(key)}/reset`,
    { method: "POST", headers: { "X-Reauth-Token": reauthToken }, body: "{}" },
    "恢复默认模板失败",
  );
}

export async function testMailTemplate(
  key: string,
  to: string,
  reauthToken: string,
): Promise<{ delivery: DeliveryRef }> {
  return onboardingRequest<{ delivery: DeliveryRef }>(
    `/api/onboarding/mail/templates/${encodeURIComponent(key)}/test`,
    { method: "POST", headers: { "X-Reauth-Token": reauthToken }, body: JSON.stringify({ to }) },
    "发送模板测试邮件失败",
  );
}

export async function getOnboardingPolicy(): Promise<OnboardingPolicy> {
  return onboardingRequest<OnboardingPolicy>("/api/onboarding/policy", undefined, "读取入驻策略失败");
}

export async function updateOnboardingPolicy(
  input: OnboardingPolicyInput,
  reauthToken: string,
): Promise<OnboardingPolicy> {
  return onboardingRequest<OnboardingPolicy>(
    "/api/onboarding/policy",
    { method: "PUT", headers: { "X-Reauth-Token": reauthToken }, body: JSON.stringify(input) },
    "保存入驻策略失败",
  );
}

export type DeliveryQuery = {
  status?: string;
  related_kind?: string;
  related_id?: string;
  limit?: number;
  offset?: number;
};

export async function getOnboardingDeliveries(
  query: DeliveryQuery = {},
): Promise<{ deliveries: MailDelivery[] }> {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === "") continue;
    search.set(key, String(value));
  }
  const suffix = search.toString() ? "?" + search.toString() : "";
  return onboardingRequest<{ deliveries: MailDelivery[] }>(
    "/api/onboarding/deliveries" + suffix,
    undefined,
    "读取投递记录失败",
  );
}

export async function retryOnboardingDelivery(
  id: string,
  reauthToken: string,
): Promise<{ delivery: MailDelivery; requeued: boolean }> {
  return onboardingRequest<{ delivery: MailDelivery; requeued: boolean }>(
    `/api/onboarding/deliveries/${encodeURIComponent(id)}/retry`,
    { method: "POST", headers: { "X-Reauth-Token": reauthToken }, body: "{}" },
    "重试投递失败",
  );
}
