/**
 * 账号/组织/团队邀请 API 客户端与纯函数辅助。
 *
 * 本文件不依赖 React/DOM 顶层对象，可被 `node --test` 直接导入做纯函数测试；
 * 所有写操作不持久化一次性令牌或邀请链接，令牌只在响应对象里短暂存在。
 */

import { confirmHeaders } from "./confirm.ts";

export type InvitationMode = "account" | "organization" | "team";
export type InvitationTargetType = "account" | "organization" | "team" | string;
export type InvitationRole = "org_admin" | "org_member" | "user" | "admin" | string;
export type InvitationStatus = "pending" | "applying" | "accepted" | "failed" | "revoked" | "expired" | string;
export type DeliveryStatus = "pending" | "sending" | "sent" | "failed" | string;

export type DeliverySummary = {
  id?: string | null;
  status?: DeliveryStatus | null;
  attempts?: number | null;
  last_error?: string | null;
};

export type InvitationRow = {
  id: string;
  target_type: InvitationTargetType;
  email?: string | null;
  organization_id?: string | null;
  team_id?: string | null;
  role?: InvitationRole | null;
  initial_team_ids?: string[];
  status: InvitationStatus;
  expires_at?: number | null;
  created_by?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  consumed_at?: string | null;
  revoked_at?: string | null;
  delivery?: DeliverySummary | null;
  error?: string | null;
};

/** 列表渲染只使用白名单字段：不包含 token、token_hash、link、invite 等敏感键。 */
export type InvitationDisplayRow = {
  id: string;
  target_type: InvitationTargetType;
  email: string | null;
  role: InvitationRole | null;
  initial_team_ids: string[];
  status: InvitationStatus;
  expires_at: number | null;
  created_by: string | null;
  created_at: string | null;
  consumed_at: string | null;
  revoked_at: string | null;
  delivery: DeliverySummary | null;
  error: string | null;
};

export type InviteLink = {
  token?: string | null;
  link?: string | null;
  expires_at?: number | null;
};

export type CreatedInvitation = {
  invitation?: InvitationRow | null;
  invite?: InviteLink | null;
  delivery?: DeliverySummary | null;
};

export type InvitationRetryResult = {
  invitation_id?: string | null;
  job_id?: string | null;
  provisioning?: string | null;
  ok?: boolean;
  error?: string | null;
  retryable?: boolean;
  invitation_status?: string | null;
};

export type CreateInvitationResult = {
  invitation: InvitationRow;
  invite: InviteLink;
  delivery?: DeliverySummary | null;
};

export type AccountInviteResult = {
  account?: Record<string, unknown>;
  invite?: InviteLink | null;
  delivery?: DeliverySummary | null;
};

export type AccountEmailAccount = {
  id?: string;
  email?: string | null;
  email_verified_at?: string | null;
};

export type InvitationRoleOption = { value: string; label: string };
export type InvitationTeamOption = { id: string; name?: string | null };

export type CreateOrgInvitationInput = {
  email: string;
  role?: string;
  initial_team_ids?: string[];
};

export type CreateTeamInvitationInput = {
  email: string;
  role?: string;
};

export type UpdateAccountEmailInput = {
  email: string;
  verified?: boolean;
};

export type InvitationErrorBody = {
  error?: unknown;
  message?: unknown;
  detail?: unknown;
  retry_after?: unknown;
  fields?: unknown;
};

export const ACCOUNT_EMAIL_REAUTH_ACTION = "account.email";

const ENV = (import.meta as { env?: Record<string, string> }).env ?? {};

function apiBase(): string {
  return ENV.VITE_ADMIN_API_BASE ?? "";
}

// ── 状态与文案（纯函数） ─────────────────────────────────────────

const ROLE_TEXT: Record<string, string> = {
  org_admin: "组织管理员",
  org_member: "组织成员",
  user: "团队成员",
  admin: "团队管理员",
};

export function invitationRoleText(role: string | null | undefined): string {
  if (role === null || role === undefined || role === "") return "—";
  return ROLE_TEXT[role] ?? role;
}

export function invitationRolesFor(mode: InvitationMode): InvitationRoleOption[] {
  if (mode === "organization") {
    return [
      { value: "org_member", label: ROLE_TEXT.org_member },
      { value: "org_admin", label: ROLE_TEXT.org_admin },
    ];
  }
  if (mode === "team") {
    return [
      { value: "user", label: ROLE_TEXT.user },
      { value: "admin", label: ROLE_TEXT.admin },
    ];
  }
  return [];
}

const STATUS_TEXT: Record<string, string> = {
  pending: "待接受",
  invited: "待接受",
  applying: "开通中",
  accepted: "已接受",
  failed: "开通失败",
  revoked: "已撤销",
  expired: "已过期",
};

export function invitationStatusText(status: string | null | undefined): string {
  if (!status) return "未知";
  return STATUS_TEXT[status] ?? status;
}

export type StatusTone = "ok" | "pending" | "off";

export function invitationStatusTone(status: string | null | undefined): StatusTone {
  if (status === "accepted") return "ok";
  if (status === "failed" || status === "revoked" || status === "expired") return "off";
  return "pending";
}

const DELIVERY_STATUS_TEXT: Record<string, string> = {
  pending: "待发送",
  sending: "发送中",
  sent: "已发送",
  failed: "投递失败",
};

export function deliveryStatusText(status: string | null | undefined): string {
  if (!status) return "未投递";
  return DELIVERY_STATUS_TEXT[status] ?? status;
}

export function deliveryStatusTone(status: string | null | undefined): StatusTone {
  if (status === "sent") return "ok";
  if (status === "pending" || status === "sending") return "pending";
  return "off";
}

const DELIVERY_ERROR_TEXT: Record<string, string> = {
  smtp_auth_failed: "SMTP 认证失败",
  smtp_connect_failed: "无法连接 SMTP 服务器",
  smtp_tls_failed: "SMTP 加密握手失败",
  smtp_timeout: "SMTP 发送超时",
  smtp_send_failed: "SMTP 发送失败",
  provisioning_failed: "开通任务执行失败",
  provisioning_apply_failed: "成员关系写入未完成，可重试开通",
  provisioning_target_invalid: "目标成员或组织/团队校验未通过，可重试开通",
  provisioning_unsupported_op: "开通操作不受支持，请联系管理员处理",
  provisioning_internal_error: "开通任务内部错误，可稍后重试开通",
  onboarding_job_payload_invalid: "开通任务数据异常，请联系管理员处理",
};

export function deliveryErrorText(code: string | null | undefined): string {
  if (!code) return "未知原因";
  return DELIVERY_ERROR_TEXT[code] ?? "未知错误";
}

export function deliverySummaryText(
  delivery: DeliverySummary | null | undefined,
  options?: { resendHint?: boolean },
): string {
  const status = delivery?.status ?? null;
  if (!status) {
    return options?.resendHint ? "未通过邮件投递；如需新链接请重发邀请" : "未通过邮件投递，可复制上述一次性链接人工发送";
  }
  if (status === "failed") {
    const attempts =
      typeof delivery?.attempts === "number" && delivery.attempts > 0 ? `（已尝试 ${delivery.attempts} 次）` : "";
    return `投递失败${attempts}：${deliveryErrorText(delivery?.last_error)}`;
  }
  if (status === "sent") return "邮件已发送";
  if (status === "sending") return "邮件发送中";
  if (status === "pending") return "邮件待发送";
  return `邮件状态：${status}`;
}

/** 未消费邀请可撤销；已接受、开通中、开通失败（已消费）或已撤销不可撤销。 */
export function canRevokeInvitation(row: {
  status?: string | null;
  consumed_at?: string | null;
  revoked_at?: string | null;
}): boolean {
  if (row.revoked_at) return false;
  if (row.consumed_at) return false;
  return row.status === "pending" || row.status === "invited" || row.status === "expired";
}

/** 仅未消费、未撤销、未过期且待接受/已过期/旧 invited 的邀请可重发；已消费（含开通失败）后端返回 409。 */
export function canResendInvitation(row: {
  status?: string | null;
  consumed_at?: string | null;
  revoked_at?: string | null;
}): boolean {
  if (row.revoked_at) return false;
  if (row.consumed_at) return false;
  return row.status === "pending" || row.status === "invited" || row.status === "expired";
}

const TARGET_TEXT: Record<string, string> = {
  account: "账号激活",
  organization: "组织",
  team: "团队",
};

export function invitationTargetText(targetType: string | null | undefined): string {
  if (!targetType) return "未知";
  return TARGET_TEXT[targetType] ?? targetType;
}

export function invitationScopeText(
  row: { target_type?: string | null; role?: string | null; initial_team_ids?: string[] | null },
  teamNames: Record<string, string> = {},
): string {
  const parts: string[] = [invitationTargetText(row.target_type)];
  if (row.role) parts.push(invitationRoleText(row.role));
  const text = parts.join(" · ");
  if (row.target_type === "organization" && Array.isArray(row.initial_team_ids) && row.initial_team_ids.length > 0) {
    const names = row.initial_team_ids.map((id) => teamNames[id] || id);
    return `${text} · 初始团队：${names.join("、")}`;
  }
  return text;
}

/** 按创建时间倒序；缺失时间排最后，同一时间保持原顺序。 */
export function sortInvitations<T extends { created_at?: string | null }>(rows: T[]): T[] {
  return rows
    .map((row, index) => ({ row, index }))
    .sort((a, b) => {
      const ta = a.row.created_at ?? "";
      const tb = b.row.created_at ?? "";
      if (ta !== tb) {
        if (!ta) return 1;
        if (!tb) return -1;
        return tb.localeCompare(ta);
      }
      return a.index - b.index;
    })
    .map((entry) => entry.row);
}

/** 白名单复制展示字段：列表绝不透传 token/token_hash/link/invite 等字段。 */
export function toInvitationDisplay(row: InvitationRow): InvitationDisplayRow {
  const delivery = row.delivery
    ? {
        id: row.delivery.id ?? null,
        status: row.delivery.status ?? null,
        attempts: typeof row.delivery.attempts === "number" ? row.delivery.attempts : null,
        last_error: typeof row.delivery.last_error === "string" ? row.delivery.last_error : null,
      }
    : null;
  return {
    id: typeof row.id === "string" ? row.id : "",
    target_type: row.target_type ?? "",
    email: typeof row.email === "string" && row.email ? row.email : null,
    role: row.role ?? null,
    initial_team_ids: Array.isArray(row.initial_team_ids)
      ? row.initial_team_ids.filter((item): item is string => typeof item === "string")
      : [],
    status: row.status ?? "",
    expires_at: typeof row.expires_at === "number" ? row.expires_at : null,
    created_by: typeof row.created_by === "string" && row.created_by ? row.created_by : null,
    created_at: typeof row.created_at === "string" && row.created_at ? row.created_at : null,
    consumed_at: typeof row.consumed_at === "string" && row.consumed_at ? row.consumed_at : null,
    revoked_at: typeof row.revoked_at === "string" && row.revoked_at ? row.revoked_at : null,
    delivery,
    error: typeof row.error === "string" && row.error ? row.error : null,
  };
}

/** 只展示业务返回的相对链接（或由 token 拼出的相对片段），不构造任何假域名。 */
export function invitationLinkDisplay(invite: InviteLink | null | undefined): string {
  const link = typeof invite?.link === "string" ? invite.link.trim() : "";
  if (link) return link;
  const token = typeof invite?.token === "string" ? invite.token.trim() : "";
  if (token) return `/accept-invite#token=${encodeURIComponent(token)}`;
  return "";
}

// ── 邮箱校验 ─────────────────────────────────────────────────────

export function normalizeEmailInput(value: string | null | undefined): string {
  return (value ?? "").trim().toLowerCase();
}

function hasInvalidEmailChar(email: string): boolean {
  for (let i = 0; i < email.length; i += 1) {
    const code = email.charCodeAt(i);
    if (code < 32 || code === 127 || /\s/.test(email[i])) return true;
  }
  return false;
}

/** 与后端 normalize_email 规则保持一致；合法返回 null，否则返回中文提示。 */
export function emailInputError(value: string | null | undefined): string | null {
  const normalized = normalizeEmailInput(value);
  if (!normalized) return "请输入邮箱地址";
  if (normalized.length > 254) return "邮箱格式不正确";
  if (hasInvalidEmailChar(normalized)) return "邮箱格式不正确";
  if ((normalized.match(/@/g) ?? []).length !== 1) return "邮箱格式不正确";
  const [local, domain] = normalized.split("@");
  if (!local || local.length > 64 || local.startsWith(".") || local.endsWith(".") || local.includes("..")) {
    return "邮箱格式不正确";
  }
  if (
    !domain ||
    domain.length > 253 ||
    domain.startsWith(".") ||
    domain.endsWith(".") ||
    domain.includes("..")
  ) {
    return "邮箱格式不正确";
  }
  if (!domain.includes(".") || domain.split(".").some((label) => !label)) return "邮箱格式不正确";
  return null;
}

// ── 错误解析 ─────────────────────────────────────────────────────

const ERROR_CODE_TEXT: Record<string, string> = {
  invalid_email: "邮箱格式无效。",
  invalid_role: "邀请角色无效。",
  invalid_initial_teams: "初始团队无效或不属于该组织。",
  email_conflict: "该邮箱已被其他账号使用。",
  out_of_scope: "无权操作该目标：可能跨组织/跨团队，或当前角色不能邀请该邮箱。",
  invite_state_conflict: "邀请已使用或状态已变化，无法继续操作。",
  invite_not_found: "邀请不存在或已被删除。",
  invite_invalid: "邀请链接无效，或账号/目标组织与团队已停用。",
  invite_used: "邀请链接已使用。",
  invite_expired: "邀请链接已过期。",
  reauth_required: "此操作需要再次输入当前登录密码。",
  reauth_expired: "二次验证已过期，请重新输入当前登录密码。",
  reauth_consumed: "二次验证已使用，请重新输入当前登录密码。",
  reauth_invalid: "二次验证无效，请重新输入当前登录密码。",
  reauth_scope_mismatch: "二次验证无效，请重新输入当前登录密码。",
  invalid_credentials: "当前登录密码不正确。",
  account_active: "账号已激活，重发邀请仅适用于待激活或已停用账号。",
  account_not_found: "账号不存在。",
  invitation_unavailable: "邀请服务暂时不可用，请稍后重试。",
  admin_db_unavailable: "管理服务暂时不可用，请稍后重试。",
};

function statusFallback(status: number): string {
  if (status === 400) return "请求无效，请检查后重试。";
  if (status === 401) return "登录会话已失效，请重新登录。";
  if (status === 403) return "没有权限执行该操作。";
  if (status === 404) return "目标不存在或已被删除。";
  if (status === 409) return "当前状态冲突，请刷新后重试。";
  if (status === 422) return "提交的内容未通过校验，请检查后重试。";
  if (status === 429) return "操作过于频繁，请稍后再试。";
  if (status >= 500) return "服务暂时不可用，请稍后重试。";
  return "操作失败。";
}

export function invitationErrorText(status: number, body: InvitationErrorBody | null | undefined): string {
  const code = typeof body?.error === "string" ? body.error : "";
  if (code === "too_many_attempts") {
    const retry = typeof body?.retry_after === "number" && body.retry_after > 0 ? Math.ceil(body.retry_after) : null;
    return retry ? `操作过于频繁，请 ${retry} 秒后再试。` : "操作过于频繁，请稍后再试。";
  }
  const mapped = code ? ERROR_CODE_TEXT[code] : undefined;
  if (mapped) return mapped;
  const message = typeof body?.message === "string" ? body.message.trim() : "";
  if (message) return message;
  const detail = typeof body?.detail === "string" ? body.detail.trim() : "";
  if (detail) return detail;
  return statusFallback(status);
}

export class InvitationApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryAfter?: number;
  readonly fields?: Record<string, string>;

  constructor(status: number, body: InvitationErrorBody | null | undefined) {
    super(invitationErrorText(status, body));
    this.name = "InvitationApiError";
    this.status = status;
    this.code = typeof body?.error === "string" ? body.error : "";
    if (typeof body?.retry_after === "number" && body.retry_after > 0) {
      this.retryAfter = body.retry_after;
    }
    if (body?.fields && typeof body.fields === "object" && !Array.isArray(body.fields)) {
      const fields: Record<string, string> = {};
      for (const [key, value] of Object.entries(body.fields as Record<string, unknown>)) {
        if (typeof value === "string" && value) fields[key] = value;
      }
      if (Object.keys(fields).length > 0) this.fields = fields;
    }
  }
}

export function invitationErrorTextFrom(error: unknown): string {
  if (error instanceof Error) return error.message || "操作失败";
  if (typeof error === "string" && error) return error;
  return "操作失败";
}

// ── 权限动作与展示辅助 ───────────────────────────────────────────

const WRITE_ACTIONS: Record<InvitationMode, string> = {
  account: "account.write",
  organization: "org.invite",
  team: "team.invite",
};

export function invitationPermissionAction(mode: InvitationMode): string {
  return WRITE_ACTIONS[mode];
}

export type AccountEmailInfo = {
  email: string | null;
  verified: boolean;
  verifiedAt: string | null;
};

export function accountEmailInfo(account: AccountEmailAccount | null | undefined): AccountEmailInfo {
  const email = typeof account?.email === "string" && account.email.trim() ? account.email.trim() : null;
  const verifiedAt =
    typeof account?.email_verified_at === "string" && account.email_verified_at
      ? account.email_verified_at
      : null;
  return { email, verified: Boolean(email && verifiedAt), verifiedAt };
}

export function accountInviteBlockedReason(input: {
  hasAccount: boolean;
  email: string | null | undefined;
  status: string | null | undefined;
}): string | null {
  if (!input.hasAccount) return "该用户还没有登录账号，无法设置权威邮箱或发送账号邀请。";
  if (!input.email) return "账号还没有权威邮箱，请先设置邮箱后再发送邀请。";
  if (input.status === "active") return "账号已激活，发送邀请仅适用于待激活或已停用账号。";
  return null;
}

export function formatUnixUtc(ts: number | null | undefined): string {
  if (typeof ts !== "number" || !Number.isFinite(ts) || ts <= 0) return "—";
  const date = new Date(ts * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toISOString().slice(0, 16).replace("T", " ") + " UTC";
}

export function formatIsoTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toISOString().slice(0, 16).replace("T", " ") + " UTC";
}

// ── API 客户端 ───────────────────────────────────────────────────

type RequestOptions = {
  method?: string;
  body?: unknown;
  reauthToken?: string | null;
  headers?: Record<string, string>;
};

async function readJson(res: Response): Promise<Record<string, unknown>> {
  return (await res.json().catch(() => ({}))) as Record<string, unknown>;
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (options.reauthToken) headers["x-reauth-token"] = options.reauthToken;
  if (options.headers) Object.assign(headers, options.headers);
  const res = await fetch(`${apiBase()}${path}`, {
    method: options.method ?? "GET",
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  });
  const body = await readJson(res);
  if (res.status === 401) {
    if (typeof window !== "undefined") window.dispatchEvent(new Event("agw:unauthorized"));
    throw new InvitationApiError(res.status, body);
  }
  if (!res.ok) throw new InvitationApiError(res.status, body);
  return body as T;
}

/**
 * 二次验证（onboarding 用途）：密码只用于本次请求，不落盘；令牌一次性使用。
 * 注意：`/api/auth/reauth` 密码错误返回 401，这里不派发全局未登录事件，避免误把当前会话踢掉。
 */
export async function obtainOnboardingReauth(password: string, action: string, target: string): Promise<string> {
  const res = await fetch(`${apiBase()}/api/auth/reauth`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ password, purpose: "onboarding", action, target }),
  });
  const body = await readJson(res);
  if (!res.ok) throw new InvitationApiError(res.status, body);
  const token = typeof body.reauth_token === "string" ? body.reauth_token : "";
  if (!token) throw new Error("二次验证失败，请重试。");
  return token;
}

export async function reauthForAccountEmail(accountId: string, password: string): Promise<string> {
  return obtainOnboardingReauth(password, ACCOUNT_EMAIL_REAUTH_ACTION, accountId);
}

function invitationsArray(data: { invitations?: unknown }): InvitationRow[] {
  return Array.isArray(data.invitations) ? (data.invitations as InvitationRow[]) : [];
}

const enc = encodeURIComponent;

// 账号

export async function fetchAccountInvitations(accountId: string, status?: string): Promise<InvitationRow[]> {
  const query = status ? `?status=${enc(status)}` : "";
  const data = await request<{ invitations?: unknown }>(
    `/api/auth/accounts/${enc(accountId)}/invitations${query}`,
  );
  return invitationsArray(data);
}

export async function updateAccountEmail(
  accountId: string,
  input: UpdateAccountEmailInput,
  reauthToken?: string | null,
): Promise<AccountEmailAccount> {
  const data = await request<{ account?: AccountEmailAccount }>(
    `/api/auth/accounts/${enc(accountId)}/email`,
    {
      method: "PUT",
      body: { email: normalizeEmailInput(input.email), verified: input.verified === true },
      reauthToken,
    },
  );
  return data.account ?? {};
}

export async function sendAccountInvite(accountId: string, confirmToken?: string | null): Promise<AccountInviteResult> {
  const data = await request<AccountInviteResult>(`/api/auth/accounts/${enc(accountId)}/invite`, {
    method: "POST",
    body: {},
    headers: confirmHeaders(confirmToken),
  });
  return {
    account: data.account,
    invite: data.invite ?? null,
    delivery: data.delivery ?? null,
  };
}

export async function revokeAccountInvitation(
  accountId: string,
  invitationId: string,
  reauthToken?: string | null,
): Promise<InvitationRow | null> {
  const data = await request<{ invitation?: InvitationRow }>(
    `/api/auth/accounts/${enc(accountId)}/invitations/${enc(invitationId)}/revoke`,
    { method: "POST", body: {}, reauthToken },
  );
  return data.invitation ?? null;
}

// 组织

export async function fetchOrgInvitations(orgId: string, status?: string): Promise<InvitationRow[]> {
  const query = status ? `?status=${enc(status)}` : "";
  const data = await request<{ invitations?: unknown }>(
    `/api/organizations/${enc(orgId)}/invitations${query}`,
  );
  return invitationsArray(data);
}

export async function createOrgInvitation(
  orgId: string,
  input: CreateOrgInvitationInput,
  reauthToken?: string | null,
): Promise<CreateInvitationResult> {
  const body: Record<string, unknown> = { email: normalizeEmailInput(input.email) };
  if (input.role) body.role = input.role;
  body.initial_team_ids = Array.isArray(input.initial_team_ids) ? input.initial_team_ids : [];
  return request<CreateInvitationResult>(`/api/organizations/${enc(orgId)}/invitations`, {
    method: "POST",
    body,
    reauthToken,
  });
}

export async function resendOrgInvitation(
  orgId: string,
  invitationId: string,
  reauthToken?: string | null,
): Promise<CreateInvitationResult> {
  return request<CreateInvitationResult>(
    `/api/organizations/${enc(orgId)}/invitations/${enc(invitationId)}/resend`,
    { method: "POST", body: {}, reauthToken },
  );
}

export async function revokeOrgInvitation(
  orgId: string,
  invitationId: string,
  reauthToken?: string | null,
): Promise<InvitationRow | null> {
  const data = await request<{ invitation?: InvitationRow }>(
    `/api/organizations/${enc(orgId)}/invitations/${enc(invitationId)}/revoke`,
    { method: "POST", body: {}, reauthToken },
  );
  return data.invitation ?? null;
}

export async function retryOrgInvitation(
  orgId: string,
  invitationId: string,
  reauthToken?: string | null,
): Promise<InvitationRetryResult> {
  return request<InvitationRetryResult>(
    `/api/organizations/${enc(orgId)}/invitations/${enc(invitationId)}/retry`,
    { method: "POST", body: {}, reauthToken },
  );
}

// 团队

export async function fetchTeamInvitations(teamId: string, status?: string): Promise<InvitationRow[]> {
  const query = status ? `?status=${enc(status)}` : "";
  const data = await request<{ invitations?: unknown }>(`/api/teams/${enc(teamId)}/invitations${query}`);
  return invitationsArray(data);
}

export async function createTeamInvitation(
  teamId: string,
  input: CreateTeamInvitationInput,
  reauthToken?: string | null,
): Promise<CreateInvitationResult> {
  const body: Record<string, unknown> = { email: normalizeEmailInput(input.email) };
  if (input.role) body.role = input.role;
  return request<CreateInvitationResult>(`/api/teams/${enc(teamId)}/invitations`, {
    method: "POST",
    body,
    reauthToken,
  });
}

export async function resendTeamInvitation(
  teamId: string,
  invitationId: string,
  reauthToken?: string | null,
): Promise<CreateInvitationResult> {
  return request<CreateInvitationResult>(
    `/api/teams/${enc(teamId)}/invitations/${enc(invitationId)}/resend`,
    { method: "POST", body: {}, reauthToken },
  );
}

export async function revokeTeamInvitation(
  teamId: string,
  invitationId: string,
  reauthToken?: string | null,
): Promise<InvitationRow | null> {
  const data = await request<{ invitation?: InvitationRow }>(
    `/api/teams/${enc(teamId)}/invitations/${enc(invitationId)}/revoke`,
    { method: "POST", body: {}, reauthToken },
  );
  return data.invitation ?? null;
}

export async function retryTeamInvitation(
  teamId: string,
  invitationId: string,
  reauthToken?: string | null,
): Promise<InvitationRetryResult> {
  return request<InvitationRetryResult>(
    `/api/teams/${enc(teamId)}/invitations/${enc(invitationId)}/retry`,
    { method: "POST", body: {}, reauthToken },
  );
}
