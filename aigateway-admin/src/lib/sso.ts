/**
 * V1.6 企业 SSO API 客户端与纯函数辅助。
 *
 * 不依赖 React/DOM 顶层对象，可被 `node --test` 直接导入；只处理接口返回的
 * 非敏感字段（provider 元数据、外部身份绑定信息），不保存任何 token/secret。
 */

export type SsoProvider = {
  provider_id: string;
  display_name: string;
  icon: string | null;
};

export type ExternalIdentity = {
  provider: string;
  external_subject: string;
  email_at_provider: string | null;
  verified_at: string | null;
  last_login_at: string | null;
  created_at: string | null;
};

export type SsoIdentitiesPayload = {
  identities: ExternalIdentity[];
};

export type SsoStartResult = {
  authorization_url: string;
  expires_at?: number;
};

export type SsoCallbackNotice = {
  message: string | null;
  tone: "ok" | "error" | null;
  cleanSearch: string;
};

const ENV = (import.meta as { env?: Record<string, string> }).env ?? {};

function apiBase(): string {
  return ENV.VITE_ADMIN_API_BASE ?? "";
}

const BUILTIN_PROVIDER_LABELS: Record<string, string> = {
  dingtalk: "钉钉",
  feishu: "飞书",
  entra: "Microsoft Entra",
};

// ── 纯函数 ───────────────────────────────────────────────────────

function textOrNull(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

/** 解析公开提供商列表：只保留 provider_id/display_name/icon，按 provider_id 去重。 */
export function parseSsoProviders(raw: unknown): SsoProvider[] {
  const payload = raw && typeof raw === "object" ? (raw as { providers?: unknown }) : null;
  const items = Array.isArray(payload?.providers) ? payload.providers : [];
  const seen = new Set<string>();
  const out: SsoProvider[] = [];
  for (const item of items) {
    if (!item || typeof item !== "object") continue;
    const record = item as Record<string, unknown>;
    const providerId = textOrNull(record.provider_id);
    if (!providerId || seen.has(providerId)) continue;
    seen.add(providerId);
    out.push({
      provider_id: providerId,
      display_name: textOrNull(record.display_name) ?? providerId,
      icon: textOrNull(record.icon),
    });
  }
  return out;
}

/** 解析外部身份列表：只暴露白名单字段，忽略 token/secret 等任何额外键。 */
export function parseSsoIdentities(raw: unknown): ExternalIdentity[] {
  const payload = raw && typeof raw === "object" && !Array.isArray(raw)
    ? (raw as { identities?: unknown }).identities
    : raw;
  const items = Array.isArray(payload) ? payload : [];
  const out: ExternalIdentity[] = [];
  for (const item of items) {
    if (!item || typeof item !== "object") continue;
    const record = item as Record<string, unknown>;
    const provider = textOrNull(record.provider);
    const subject = textOrNull(record.external_subject);
    if (!provider || !subject) continue;
    out.push({
      provider,
      external_subject: subject,
      email_at_provider: textOrNull(record.email_at_provider),
      verified_at: textOrNull(record.verified_at),
      last_login_at: textOrNull(record.last_login_at),
      created_at: textOrNull(record.created_at),
    });
  }
  return out;
}

const LOGIN_ERROR_TEXT: Record<string, string> = {
  sso_provider_not_configured: "该登录方式未配置，请联系管理员。",
  sso_state_mismatch: "登录状态不匹配，请重新发起登录。",
  sso_transaction_expired: "登录请求已过期，请重新发起登录。",
  sso_transaction_invalid: "登录状态无效，请重新发起登录。",
  sso_transaction_unavailable: "SSO 登录暂时不可用，请稍后再试。",
  sso_callback_invalid: "登录回调参数无效，请重新发起登录。",
  sso_nonce_invalid: "登录校验失败，请重新发起登录。",
  sso_login_denied: "当前账号不满足登录条件，请联系管理员邀请或配置域名白名单。",
  sso_account_disabled: "账号已停用，请联系管理员。",
  sso_account_exists_bind_required: "该邮箱已有本地账号，请先用密码登录后绑定此登录方式。",
  sso_account_link_conflict: "该账号已绑定其他同提供商身份，无法自动合并，请联系管理员处理。",
  sso_email_ticket_invalid: "邮箱验证请求无效，请重新发起单点登录。",
  sso_email_ticket_expired: "邮箱验证请求已过期，请重新发起单点登录。",
  sso_email_ticket_used: "邮箱验证请求已使用，请重新发起单点登录。",
  sso_email_invalid: "邮箱验证链接无效，请重新发送验证邮件。",
  sso_email_expired: "邮箱验证链接已过期，请重新发送验证邮件。",
  sso_email_used: "邮箱验证链接已使用，请重新发起单点登录。",
  sso_email_delivery_unavailable: "验证邮件暂时无法发送，请稍后重试或联系管理员。",
  sso_unavailable: "SSO 登录暂时不可用，请稍后再试。",
  sso_bind_session_mismatch: "当前登录会话与绑定请求不一致，请重新登录后再绑定。",
  sso_provider_error: "身份提供商校验失败，请重新发起登录。",
  sso_provider_unavailable: "身份提供商暂时不可用，请稍后再试。",
  sso_public_url_missing: "管理面公开访问地址未配置，请联系管理员。",
};

/** 登录/回调失败文案；未知错误码不直接回显，统一给安全兜底。 */
export function ssoErrorMessage(code: string | null | undefined): string {
  if (!code) return "登录失败，请重新发起登录或联系管理员。";
  return LOGIN_ERROR_TEXT[code] ?? "登录失败，请重新发起登录或联系管理员。";
}

const BIND_ERROR_TEXT: Record<string, string> = {
  last_login_method: "至少保留一种登录方式，不能解绑最后一个外部身份或唯一登录方式。",
  identity_already_bound: "该外部身份已绑定其他账号，请先解绑原账号。",
  identity_account_conflict: "当前账号已绑定该提供商，请先解绑后再重新绑定。",
  identity_not_found: "外部身份绑定不存在，可能已被解绑。",
  sso_bind_session_mismatch: "当前登录会话与绑定请求不一致，请重新登录后再绑定。",
  sso_provider_not_configured: "该登录方式未配置，请联系管理员。",
  sso_account_disabled: "账号已停用，请联系管理员。",
  sso_provider_error: "身份提供商校验失败，请重新发起绑定。",
  sso_provider_unavailable: "身份提供商暂时不可用，请稍后再试。",
  sso_public_url_missing: "管理面公开访问地址未配置，请联系管理员。",
  sso_transaction_expired: "绑定请求已过期，请重新发起绑定。",
  sso_transaction_invalid: "绑定状态无效，请重新发起绑定。",
  sso_state_mismatch: "绑定状态不匹配，请重新发起绑定。",
};

/** 绑定/解绑文案；`ok` 为绑定成功提示，其他按稳定错误码映射。 */
export function ssoBindMessage(code: string | null | undefined): string {
  if (code === "ok") return "外部身份已绑定。";
  if (!code) return "操作失败，请稍后重试。";
  return BIND_ERROR_TEXT[code] ?? "操作失败，请稍后重试。";
}

export function identityProviderLabel(
  providerId: string | null | undefined,
  providers?: SsoProvider[] | null,
): string {
  const id = typeof providerId === "string" ? providerId.trim() : "";
  if (!id) return "外部身份";
  const matched = providers?.find((item) => item.provider_id === id);
  if (matched && matched.display_name) return matched.display_name;
  return BUILTIN_PROVIDER_LABELS[id] ?? id;
}

export function identityLastLoginText(identity: { last_login_at?: string | null } | null | undefined): string {
  const value = textOrNull(identity?.last_login_at);
  return value ?? "尚未通过该方式登录";
}

/** 生成 SSO 开始登录/绑定的 API 地址（纯字符串，不含 provider secret）。 */
export function ssoStartHref(providerId: string, base = ""): string {
  const normalizedBase = base.replace(/\/+$/, "");
  return `${normalizedBase}/api/auth/sso/${encodeURIComponent(providerId)}/start`;
}

/** 只允许跳转到 http/https 授权地址，阻止 javascript:/data: 等伪协议。 */
export function safeAuthorizationUrl(url: unknown): string | null {
  if (typeof url !== "string" || !url.trim()) return null;
  try {
    const parsed = new URL(url.trim());
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return null;
    return url.trim();
  } catch {
    return null;
  }
}

/**
 * 消费回调查询参数（`sso_error` / `sso_bind=ok`）：返回展示文案与清理后的 query，
 * 调用方用 history.replaceState 清掉一次性参数，避免刷新重复提示。
 */
export function consumeSsoCallbackNotice(
  search: string,
  context: "login" | "security" = "login",
): SsoCallbackNotice {
  let params: URLSearchParams;
  try {
    params = new URLSearchParams(search.startsWith("?") ? search.slice(1) : search);
  } catch {
    return { message: null, tone: null, cleanSearch: search || "" };
  }
  const error = params.get("sso_error");
  const bind = params.get("sso_bind");
  params.delete("sso_error");
  params.delete("sso_bind");
  const rest = params.toString();
  const cleanSearch = rest ? `?${rest}` : "";
  if (error) {
    return {
      message: context === "security" ? ssoBindMessage(error) : ssoErrorMessage(error),
      tone: "error",
      cleanSearch,
    };
  }
  if (bind === "ok") {
    return { message: ssoBindMessage("ok"), tone: "ok", cleanSearch };
  }
  return { message: null, tone: null, cleanSearch };
}

export type SsoEmailInfo = {
  valid: boolean;
  provider?: string;
  expires_at?: number;
  site_name?: string;
  reason?: string;
};

export type SsoEmailStartResult = {
  ok: true;
  message: string;
};

/** 解析补录请求状态：只保留白名单字段，不把 subject/ticket/token 等带回页面状态。 */
export function parseSsoEmailInfo(raw: unknown): SsoEmailInfo {
  const data = raw && typeof raw === "object" && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : {};
  const valid = data.valid === true;
  return {
    valid,
    provider: valid ? textOrNull(data.provider) ?? undefined : undefined,
    expires_at: valid && typeof data.expires_at === "number" ? data.expires_at : undefined,
    site_name: valid ? textOrNull(data.site_name) ?? undefined : undefined,
    reason: valid ? undefined : textOrNull(data.reason) ?? undefined,
  };
}

// ── API 客户端 ───────────────────────────────────────────────────

export class SsoApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "SsoApiError";
    this.status = status;
    this.code = code;
  }
}

async function readJson(res: Response): Promise<Record<string, unknown>> {
  try {
    const data = await res.json();
    return data && typeof data === "object" ? (data as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (init?.body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(`${apiBase()}${path}`, { ...init, headers: { ...headers, ...(init?.headers ?? {}) } });
  const body = await readJson(res);
  if (res.status === 401) {
    if (typeof window !== "undefined") window.dispatchEvent(new Event("agw:unauthorized"));
    throw new SsoApiError(res.status, "unauthenticated", "未登录");
  }
  if (!res.ok) {
    const code = typeof body.error === "string" ? body.error : "";
    const message =
      typeof body.message === "string" && body.message
        ? body.message
        : code
          ? ssoErrorMessage(code)
          : `请求失败（HTTP ${res.status}）`;
    throw new SsoApiError(res.status, code, message);
  }
  return body as T;
}

export async function getSsoProviders(): Promise<SsoProvider[]> {
  const res = await fetch(`${apiBase()}/api/auth/sso/providers`, { headers: { Accept: "application/json" } });
  if (!res.ok) throw new SsoApiError(res.status, "", "读取登录方式失败");
  return parseSsoProviders(await readJson(res));
}

export async function getSsoIdentities(): Promise<ExternalIdentity[]> {
  return parseSsoIdentities(await request<unknown>("/api/auth/sso/identities"));
}

export async function startSsoLogin(providerId: string): Promise<SsoStartResult> {
  const data = await request<SsoStartResult>(ssoStartHref(providerId));
  const url = safeAuthorizationUrl(data.authorization_url);
  if (!url) throw new SsoApiError(502, "sso_provider_error", ssoErrorMessage("sso_provider_error"));
  return { authorization_url: url, expires_at: data.expires_at };
}

export async function startSsoBind(providerId: string): Promise<SsoStartResult> {
  const data = await request<SsoStartResult>(
    `/api/auth/sso/bind/${encodeURIComponent(providerId)}/start`,
    { method: "POST", body: "{}" },
  );
  const url = safeAuthorizationUrl(data.authorization_url);
  if (!url) throw new SsoApiError(502, "sso_provider_error", ssoBindMessage("sso_provider_error"));
  return { authorization_url: url, expires_at: data.expires_at };
}

export async function unbindSsoIdentity(providerId: string): Promise<void> {
  await request(`/api/auth/sso/identities/${encodeURIComponent(providerId)}`, { method: "DELETE" });
}

export async function getAccountSsoIdentities(accountId: string): Promise<ExternalIdentity[]> {
  return parseSsoIdentities(
    await request<unknown>(`/api/auth/accounts/${encodeURIComponent(accountId)}/identities`),
  );
}

export async function unbindAccountSsoIdentity(accountId: string, providerId: string): Promise<void> {
  await request(
    `/api/auth/accounts/${encodeURIComponent(accountId)}/identities/${encodeURIComponent(providerId)}`,
    { method: "DELETE" },
  );
}

export async function getSsoEmailInfo(): Promise<SsoEmailInfo> {
  return parseSsoEmailInfo(
    await request<Record<string, unknown>>("/api/auth/sso/email/info", {
      method: "POST",
      body: "{}",
    }),
  );
}

export async function startSsoEmailVerification(email: string): Promise<SsoEmailStartResult> {
  const data = await request<Record<string, unknown>>("/api/auth/sso/email/start", {
    method: "POST",
    body: JSON.stringify({ email }),
  });
  const message = textOrNull(data.message) ?? "如果该邮箱可用于登录，验证邮件已发送，请查收。";
  return { ok: true, message };
}

export async function verifySsoEmail(token: string): Promise<{ ok: true; path?: string }> {
  const data = await request<Record<string, unknown>>("/api/auth/sso/email/verify", {
    method: "POST",
    body: JSON.stringify({ token }),
  });
  return { ok: true, path: textOrNull(data.path) ?? undefined };
}
