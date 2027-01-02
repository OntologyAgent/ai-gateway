/** 账号入驻前端纯函数：邮箱 / 域名 / 模板校验 / 状态文案 / 邀请分支。
 * 不依赖 React 或 DOM；最终安全校验仍以服务端为准。
 */

import { membershipRoleText } from "./identity.ts";

export type StatusTone = "ok" | "pending" | "warn" | "off";

// ── 邮箱与域名 ────────────────────────────────────────────────

const EMAIL_MAX_LENGTH = 254;

/** 与后端 normalize_email 一致的规范化：去首尾空白并转小写。 */
export function normalizeEmailInput(raw: string): string {
  return String(raw ?? "").trim().toLowerCase();
}

/** 与后端 normalize_email 一致的基本格式校验；不做 DNS 或可达性判断。 */
export function isValidEmail(raw: string): boolean {
  const email = normalizeEmailInput(raw);
  if (!email || email.length > EMAIL_MAX_LENGTH) return false;
  if (Array.from(email).some((ch) => ch.charCodeAt(0) < 32 || ch.charCodeAt(0) === 127 || /\s/.test(ch))) return false;
  if ((email.match(/@/g) ?? []).length !== 1) return false;
  const [local, domain] = email.split("@");
  if (!local || local.length > 64 || local.startsWith(".") || local.endsWith(".") || local.includes("..")) return false;
  if (!domain || domain.length > 253 || domain.startsWith(".") || domain.endsWith(".") || domain.includes("..")) return false;
  if (!domain.includes(".") || domain.split(".").some((label) => !label)) return false;
  return true;
}

export type DomainParse = { ok: true; value: string } | { ok: false; error: string };

const DOMAIN_LABEL_CHARS = /^[a-z0-9-]+$/;

/** 与后端 normalize_domain 一致的域名校验：小写、去尾点、拒绝通配符与非 ASCII。 */
export function normalizeDomain(raw: string): DomainParse {
  if (typeof raw !== "string") return { ok: false, error: "邮箱域名必须是字符串。" };
  const text = raw.trim().toLowerCase().replace(/\.+$/, "");
  if (!text || text.length > 253) return { ok: false, error: "邮箱域名无效。" };
  if (text.includes("*")) return { ok: false, error: "邮箱域名不支持通配符，请显式列出完整域名。" };
  if (Array.from(text).some((ch) => ch.charCodeAt(0) < 32 || ch.charCodeAt(0) === 127 || /\s/.test(ch))) {
    return { ok: false, error: "邮箱域名不能包含空白或控制字符。" };
  }
  if (Array.from(text).some((ch) => ch.charCodeAt(0) > 127)) {
    return { ok: false, error: "国际化域名不受支持，请使用 ASCII 或 Punycode 域名。" };
  }
  if (text.includes("@") || text.includes("/") || text.includes(":")) {
    return { ok: false, error: "邮箱域名无效。" };
  }
  const labels = text.split(".");
  if (labels.length < 2) return { ok: false, error: "邮箱域名无效。" };
  for (const label of labels) {
    if (
      !label
      || label.length > 63
      || label.startsWith("-")
      || label.endsWith("-")
      || !DOMAIN_LABEL_CHARS.test(label)
    ) {
      return { ok: false, error: "邮箱域名无效。" };
    }
  }
  return { ok: true, value: text };
}

/** 按多行 / 逗号拆分文本，去空白、丢空项、去重（保留首次出现顺序与大小写）。 */
export function parseListInput(raw: string): string[] {
  const result: string[] = [];
  const seen = new Set<string>();
  for (const piece of String(raw ?? "").split(/[\n,]/)) {
    const item = piece.trim();
    if (!item || seen.has(item)) continue;
    seen.add(item);
    result.push(item);
  }
  return result;
}

/** 默认模型列表：保留编号大小写，其余规则与普通列表一致。 */
export function parseModelsInput(raw: string): string[] {
  return parseListInput(raw);
}

/** 域名白名单输入：拆行、规范化、去重，并把不合法的原始项汇总成可读错误。 */
export function parseDomainList(raw: string): { domains: string[]; errors: string[] } {
  const domains: string[] = [];
  const seen = new Set<string>();
  const errors: string[] = [];
  for (const piece of String(raw ?? "").split(/[\n,]/)) {
    const item = piece.trim();
    if (!item) continue;
    const parsed = normalizeDomain(item);
    if (!parsed.ok) {
      errors.push(item + "：" + parsed.error);
      continue;
    }
    if (!seen.has(parsed.value)) {
      seen.add(parsed.value);
      domains.push(parsed.value);
    }
  }
  return { domains, errors };
}

/** 只整理服务端返回的公共邮箱域名提示，不在前端硬编码公共域名黑名单。 */
export function formatPublicDomainWarnings(warnings: readonly string[] | null | undefined): string[] {
  const result: string[] = [];
  const seen = new Set<string>();
  for (const raw of warnings ?? []) {
    const text = typeof raw === "string" ? raw.trim() : "";
    if (!text || seen.has(text)) continue;
    seen.add(text);
    result.push(text);
  }
  return result;
}

export const DOMAIN_POLICY_HINT = "白名单只精确匹配完整域名，不支持通配符或子域继承；加入公共邮箱域名前请确认风险。";

// ── 模板变量与即时校验 ─────────────────────────────────────

export const DEFAULT_ALLOWED_TEMPLATE_VARIABLES: readonly string[] = [
  "site_name",
  "recipient_email",
  "inviter_name",
  "invitation_link",
  "expires_at",
  "organization_name",
  "team_name",
  "role_name",
  "invitation_scope",
  "support_contact",
  "support_email",
];

export const TEMPLATE_LIMITS = { subject: 200, html_body: 50_000, text_body: 50_000 } as const;

export const TEMPLATE_PREVIEW_HINT = "预览由服务端使用样例变量渲染，不会生成真实令牌，也不会发送邮件。";

const TEMPLATE_VAR_NAME = /^[a-z][a-z0-9_]*$/;
const TEMPLATE_KEY_TEXT: Record<string, string> = {
  account_invite: "账号邀请",
  organization_invite: "组织邀请",
  team_invite: "团队邀请",
};

export function templateKeyText(key: string | null | undefined): string {
  return TEMPLATE_KEY_TEXT[key ?? ""] ?? (key || "模板");
}

export type TemplateVariableParse = {
  variables: string[];
  unknown: string[];
  malformed: boolean;
};

/** 提取 `{{ variable }}` 变量；未知变量 / 非法变量名 / 不完整语法分别报告。 */
export function parseTemplateVariables(
  text: string,
  allowed: readonly string[] = DEFAULT_ALLOWED_TEMPLATE_VARIABLES,
): TemplateVariableParse {
  const source = typeof text === "string" ? text : "";
  const allowedSet = new Set(allowed);
  const variables: string[] = [];
  const unknown: string[] = [];
  let malformed = /(\{%|%\}|\{#|#\})/.test(source);
  let cursor = 0;
  let stripped = "";
  while (cursor < source.length) {
    const start = source.indexOf("{{", cursor);
    if (start < 0) {
      stripped += source.slice(cursor);
      break;
    }
    stripped += source.slice(cursor, start);
    const end = source.indexOf("}}", start + 2);
    if (end < 0) {
      malformed = true;
      stripped += source.slice(start);
      break;
    }
    const inner = source.slice(start + 2, end);
    if (inner.includes("{") || inner.includes("}")) {
      malformed = true;
    } else {
      const name = inner.trim();
      if (!name) {
        malformed = true;
      } else if (!TEMPLATE_VAR_NAME.test(name) || !allowedSet.has(name)) {
        if (!unknown.includes(name)) unknown.push(name);
      } else if (!variables.includes(name)) {
        variables.push(name);
      }
    }
    cursor = end + 2;
  }
  if (stripped.includes("{") || stripped.includes("}")) malformed = true;
  return { variables, unknown, malformed };
}

export type TemplateDraft = { subject: string; html_body: string; text_body: string };

/** 前端即时校验：只做变量、必填与长度提示；HTML 结构安全仍由服务端拒绝。 */
export function validateTemplateDraft(
  draft: TemplateDraft,
  allowed: readonly string[] = DEFAULT_ALLOWED_TEMPLATE_VARIABLES,
  limits: { subject: number; html_body: number; text_body: number } = TEMPLATE_LIMITS,
): Record<string, string> {
  const errors: Record<string, string> = {};
  const subject = typeof draft.subject === "string" ? draft.subject : "";
  const htmlBody = typeof draft.html_body === "string" ? draft.html_body : "";
  const textBody = typeof draft.text_body === "string" ? draft.text_body : "";

  if (!subject.trim()) {
    errors.subject = "邮件主题不能为空。";
  } else if (subject.length > limits.subject) {
    errors.subject = "邮件主题最长 " + limits.subject + " 个字符。";
  } else if (/\r|\n/.test(subject)) {
    errors.subject = "邮件主题不能包含换行。";
  } else {
    const parsed = parseTemplateVariables(subject, allowed);
    if (parsed.malformed) errors.subject = "邮件主题包含无效的变量语法。";
    else if (parsed.unknown.length > 0) errors.subject = "邮件主题包含未知变量：" + parsed.unknown.join("、") + "。";
    else if (parsed.variables.includes("invitation_link")) errors.subject = "邮件主题不能包含邀请链接变量。";
  }

  if (!htmlBody.trim()) {
    errors.html_body = "HTML 正文不能为空。";
  } else if (htmlBody.length > limits.html_body) {
    errors.html_body = "HTML 正文最长 " + limits.html_body + " 个字符。";
  } else {
    const parsed = parseTemplateVariables(htmlBody, allowed);
    if (parsed.malformed) errors.html_body = "HTML 正文包含无效的变量语法。";
    else if (parsed.unknown.length > 0) errors.html_body = "HTML 正文包含未知变量：" + parsed.unknown.join("、") + "。";
    else if (!parsed.variables.includes("invitation_link")) errors.html_body = "HTML 正文必须包含 {{invitation_link}}。";
  }

  if (!textBody.trim()) {
    errors.text_body = "纯文本正文不能为空。";
  } else if (textBody.length > limits.text_body) {
    errors.text_body = "纯文本正文最长 " + limits.text_body + " 个字符。";
  } else {
    const parsed = parseTemplateVariables(textBody, allowed);
    if (parsed.malformed) errors.text_body = "纯文本正文包含无效的变量语法。";
    else if (parsed.unknown.length > 0) errors.text_body = "纯文本正文包含未知变量：" + parsed.unknown.join("、") + "。";
    else if (!parsed.variables.includes("invitation_link")) errors.text_body = "纯文本正文必须包含 {{invitation_link}}。";
  }
  return errors;
}

// ── 状态、角色与范围文案 ────────────────────────────────────

const INVITE_STATUS_TEXT: Record<string, string> = {
  pending: "待接受",
  applying: "处理中",
  accepted: "已接受",
  failed: "失败",
  revoked: "已撤销",
  expired: "已过期",
};

const INVITE_STATUS_TONE: Record<string, StatusTone> = {
  pending: "pending",
  applying: "pending",
  accepted: "ok",
  failed: "warn",
  revoked: "off",
  expired: "off",
};

export function inviteStatusText(status: string | null | undefined): string {
  return INVITE_STATUS_TEXT[status ?? ""] ?? "未知状态";
}

export function inviteStatusTone(status: string | null | undefined): StatusTone {
  return INVITE_STATUS_TONE[status ?? ""] ?? "off";
}

const DELIVERY_STATUS_TEXT: Record<string, string> = {
  pending: "待发送",
  sending: "发送中",
  sent: "已发送",
  failed: "发送失败",
};

const DELIVERY_STATUS_TONE: Record<string, StatusTone> = {
  pending: "pending",
  sending: "pending",
  sent: "ok",
  failed: "warn",
};

export function deliveryStatusText(status: string | null | undefined): string {
  return DELIVERY_STATUS_TEXT[status ?? ""] ?? "未知状态";
}

export function deliveryStatusTone(status: string | null | undefined): StatusTone {
  return DELIVERY_STATUS_TONE[status ?? ""] ?? "off";
}

const PROVISIONING_TEXT: Record<string, string> = {
  applied: "已开通",
  pending: "开通处理中",
  failed: "开通失败",
};

export function provisioningText(state: string | null | undefined): string {
  return PROVISIONING_TEXT[state ?? ""] ?? "未知状态";
}

const EXTRA_ROLE_LABEL: Record<string, string> = {
  internal_member: "内部成员",
};

/** 角色中文名：复用身份页的 membershipRoleText，仅补齐后端新增的 internal_member。 */
export function roleText(role: string | null | undefined): string {
  if (role && role in EXTRA_ROLE_LABEL) return EXTRA_ROLE_LABEL[role];
  return membershipRoleText(role);
}

const SCOPE_TEXT: Record<string, string> = {
  account: "账号激活",
  organization: "组织",
  team: "团队",
};

export function roleScopeText(targetType: string | null | undefined): string {
  return SCOPE_TEXT[targetType ?? ""] ?? "邀请";
}

// ── 公开链接 fragment 与邀请接受分支 ────────────────────────

/** 只从 URL 片段（`#token=...`）读取一次性令牌；查询串不参与。 */
export function tokenFromHash(hash: string): string {
  if (typeof hash !== "string" || !hash.startsWith("#")) return "";
  try {
    return (new URLSearchParams(hash.slice(1)).get("token") ?? "").trim();
  } catch {
    return "";
  }
}

export type InviteInfoLike = {
  valid?: boolean;
  reason?: string;
  target_type?: string | null;
  email?: string | null;
  login_name?: string | null;
  display_name?: string | null;
  organization_id?: string | null;
  organization_name?: string | null;
  team_id?: string | null;
  team_name?: string | null;
  role?: string | null;
  role_label?: string | null;
  initial_teams?: { id?: string | null; name?: string | null }[] | null;
  requires_password?: boolean | null;
};

/** 旧账号邀请固定要密码；组织/团队邀请缺省按旧流程需要密码，只有明确 false 才免密。 */
export function inviteRequiresPassword(info: InviteInfoLike): boolean {
  if (info.target_type === "account") return true;
  return info.requires_password !== false;
}

export type InviteAcceptBody = {
  token: string;
  password?: string;
  display_name?: string;
};

/** 构造 `POST /api/auth/invite/accept` 请求体：已有账号只带令牌，不发送密码。 */
export function inviteAcceptPayload(
  token: string,
  info: InviteInfoLike,
  password: string,
  displayName: string,
): InviteAcceptBody {
  if (info.target_type === "account") return { token, password };
  if (!inviteRequiresPassword(info)) return { token };
  const body: InviteAcceptBody = { token, password };
  const name = String(displayName ?? "").trim();
  if (name) body.display_name = name;
  return body;
}

export type InviteTargetSummary = {
  scope: string;
  target: string;
  role: string;
  initialTeams: string[];
  email: string;
  lines: string[];
};

export function inviteTargetSummary(info: InviteInfoLike): InviteTargetSummary {
  const targetType = info.target_type ?? "account";
  const scope = roleScopeText(targetType);
  const role = (info.role_label ?? "").trim() || roleText(info.role);
  const initialTeams = (info.initial_teams ?? [])
    .map((team) => (team.name ?? team.id ?? "").trim())
    .filter(Boolean);
  const email = (info.email ?? "").trim();
  const organizationName = (info.organization_name ?? "").trim();
  const teamName = (info.team_name ?? "").trim();
  const lines: string[] = [];
  let target = "";
  if (targetType === "organization") {
    target = organizationName || (info.organization_id ?? "").trim() || "组织";
    lines.push("组织：" + target);
    if (role && role !== "未知") lines.push("角色：" + role);
    if (initialTeams.length > 0) lines.push("初始团队：" + initialTeams.join("、"));
    if (email) lines.push("邮箱：" + email);
  } else if (targetType === "team") {
    target = teamName || (info.team_id ?? "").trim() || "团队";
    if (organizationName) lines.push("组织：" + organizationName);
    lines.push("团队：" + target);
    if (role && role !== "未知") lines.push("角色：" + role);
    if (email) lines.push("邮箱：" + email);
  } else {
    target = (info.login_name ?? "").trim() || email || (info.display_name ?? "").trim();
    if (info.login_name) lines.push("登录名：" + info.login_name);
    if (email) lines.push("邮箱：" + email);
  }
  return { scope, target, role, initialTeams, email, lines };
}

export type InviteAcceptResultLike = {
  activated?: boolean;
  accepted?: boolean;
  created_account?: boolean;
  provisioning?: string | null;
  login_name?: string | null;
};

export type InviteAcceptOutcome = {
  tone: "ok" | "pending" | "warn";
  title: string;
  detail: string;
};

/** 接受邀请成功后展示的标题 / 说明 / 语气，按旧账号激活或开通任务状态分支。 */
export function inviteAcceptOutcome(input: {
  result: InviteAcceptResultLike;
  info: InviteInfoLike;
}): InviteAcceptOutcome {
  const { result, info } = input;
  if (result.activated && (info.target_type === "account" || !result.accepted)) {
    return {
      tone: "ok",
      title: "密码已设置，正在进入管理面",
      detail: "账号已激活，正在打开管理面。",
    };
  }
  const provisioning = result.provisioning ?? "pending";
  if (provisioning === "applied") {
    return {
      tone: "ok",
      title: "邀请已接受",
      detail: result.created_account
        ? "账号已创建并开通，正在进入管理面。"
        : "已加入目标组织或团队，请使用原账号登录管理面。",
    };
  }
  if (provisioning === "failed") {
    return {
      tone: "warn",
      title: "邀请已接受，但开通失败",
      detail: "开通未完成，可点击「重试开通」再试；若仍失败，请联系组织管理员或平台管理员重试。",
    };
  }
  return {
    tone: "pending",
    title: "邀请已接受，开通处理中",
    detail: "成员关系正在处理，处理完成后可返回登录页进入管理面。",
  };
}

/** 接受邀请后是否可直接进入管理面：仅激活成功或新账号已开通，处理中/失败/原账号不自动进入。 */
export function inviteAcceptEntersAdmin(input: {
  result: InviteAcceptResultLike;
  info: InviteInfoLike;
}): boolean {
  const { result } = input;
  if (result.activated) return true;
  return Boolean(
    result.accepted &&
    result.created_account &&
    (result.provisioning ?? "") === "applied",
  );
}

/** 公开认证页面的路径分类；由 App 在路由订阅后使用，避免页面外读取 window.location。 */
export type PublicAuthRoute = "register" | "register-verify" | "accept-invite" | "reset-password" | "sso-email";

export function publicAuthRoute(pathname: string): PublicAuthRoute | null {
  if (pathname.startsWith("/accept-invite")) return "accept-invite";
  if (pathname.startsWith("/reset-password")) return "reset-password";
  if (pathname.startsWith("/register/verify")) return "register-verify";
  if (pathname === "/register" || pathname === "/register/") return "register";
  if (pathname === "/sso/email" || pathname === "/sso/email/") return "sso-email";
  return null;
}

/** 注册验证链接无效原因文案。 */
export function registerInvalidReasonText(reason: string | null | undefined): string {
  if (reason === "expired") return "验证链接已过期，请重新提交注册申请。";
  if (reason === "used") return "验证链接已使用，请重新提交注册申请或直接登录。";
  if (reason === "unavailable") return "注册服务暂时不可用，请稍后重试。";
  return "验证链接无效，请检查链接是否完整或重新提交注册申请。";
}

/** 注册成功/中性受理的统一引导：不区分邮箱是否在白名单内。 */
export const REGISTER_NEUTRAL_HINT = "如果长时间未收到验证邮件，或无法自助注册，请联系外部组织管理员邀请加入。";

/** 发信入队失败时后端返回的一次性验证链接，转换为可复制地址；非法链接返回 null。 */
export function registerManualVerifyLink(link: string | null | undefined, origin = ""): string | null {
  const value = typeof link === "string" ? link.trim() : "";
  if (!value.startsWith("/register/verify#token=")) return null;
  if (value.length <= "/register/verify#token=".length) return null;
  const base = String(origin ?? "").trim().replace(/\/+$/, "");
  return base ? base + value : value;
}

// ── 系统邮件配置表单 ────────────────────────────────────────

const SECURITY_TEXT: Record<string, string> = {
  ssl: "SSL/TLS",
  starttls: "STARTTLS",
  none: "不加密",
};

export function mailSecurityText(security: string | null | undefined): string {
  return SECURITY_TEXT[security ?? ""] ?? (security || "未知");
}

export type MailSettingsLike = {
  enabled?: boolean;
  host?: string | null;
  port?: number | null;
  security?: string | null;
  username?: string | null;
  from_address?: string | null;
  from_name?: string | null;
  reply_to?: string | null;
  public_base_url?: string | null;
  site_name?: string | null;
  support_email?: string | null;
};

export type MailSettingsDraft = {
  enabled: boolean;
  host: string;
  port: string;
  security: string;
  username: string;
  from_address: string;
  from_name: string;
  reply_to: string;
  public_base_url: string;
  site_name: string;
  support_email: string;
};

export type MailSettingsPayload = Omit<MailSettingsDraft, "port"> & { port: number } & {
  password?: string;
  clear_password?: boolean;
};

/** 后端脱敏配置 → 表单草稿（表单里永远没有密码字段）。 */
export function mailSettingsDraft(settings: MailSettingsLike): MailSettingsDraft {
  const text = (value: string | null | undefined) => (typeof value === "string" ? value : "");
  return {
    enabled: Boolean(settings.enabled),
    host: text(settings.host),
    port: settings.port === null || settings.port === undefined ? "" : String(settings.port),
    security: text(settings.security) || "starttls",
    username: text(settings.username),
    from_address: text(settings.from_address),
    from_name: text(settings.from_name),
    reply_to: text(settings.reply_to),
    public_base_url: text(settings.public_base_url),
    site_name: text(settings.site_name),
    support_email: text(settings.support_email),
  };
}

/** 构造 `PUT /api/onboarding/mail` 请求体：密码留空不发送，清除优先于新密码。 */
export function buildMailSettingsPayload(
  draft: MailSettingsDraft,
  options: { password: string; clearPassword: boolean },
): MailSettingsPayload {
  const port = Number.parseInt(String(draft.port).trim(), 10);
  const payload: MailSettingsPayload = {
    enabled: Boolean(draft.enabled),
    host: draft.host.trim(),
    port: Number.isFinite(port) ? port : 0,
    security: draft.security,
    username: draft.username.trim(),
    from_address: draft.from_address.trim(),
    from_name: draft.from_name.trim(),
    reply_to: draft.reply_to.trim(),
    public_base_url: draft.public_base_url.trim(),
    site_name: draft.site_name.trim(),
    support_email: draft.support_email.trim(),
  };
  if (options.clearPassword) {
    payload.clear_password = true;
  } else if (options.password !== "") {
    payload.password = options.password;
  }
  return payload;
}

export const POLICY_IMPACT_WARNING = "默认模型将写入默认团队/项目并影响其现有成员，请确认后再保存。";
