/** 组织管理：管理面只读身份库（GET /api/organizations），写入走变更文档的 org.upsert / org.disable。 */

import { orgKindLabel } from "@/lib/keys";
import { formatMicrosAmount } from "@/lib/money";

export type OrgUsageState = {
  status: "ok" | "unavailable" | string;
  reason?: string | null;
  reason_text?: string | null;
  calls_30d: number | null;
};

export type OrgUsageTrendPoint = { day: string; calls: number };

export type OrgDetailUsageState = OrgUsageState & {
  trend_7d?: OrgUsageTrendPoint[] | null;
};

export type OrgQuotaPolicy = {
  period?: string;
  max_requests: number | null;
  max_tokens: number | null;
  max_amount_micros: number | null;
  usage?: { requests: number; tokens: number; spent_micros: number; unpriced_tokens: number } | null;
  remaining?: { requests: number | null; tokens: number | null; spent_micros: number | null } | null;
  over_by?: { requests: number; tokens: number; spent_micros: number } | null;
  used_percent?: number | null;
  expected_exhaust_at?: string | null;
  expected_exhaust_dimension?: string | null;
};

export type OrgQuotaState = {
  /** ok / not_configured / unavailable（#480 三态）。 */
  status: "ok" | "not_configured" | "unavailable" | string;
  reason?: string | null;
  reason_text?: string | null;
  policy?: OrgQuotaPolicy | null;
};

export type OrganizationSummary = {
  subject_count: number;
  key_count: number;
  enabled_key_count: number;
  team_count: number;
  project_count: number;
};

export type Organization = {
  id: string;
  kind: string;
  enabled: boolean;
  /** 展示名。身份库没有这一列时接口不带这个键；有列但没起名是 null。 */
  name?: string | null;
  /** 成本中心（M1.5）。身份库没有这一列时接口不带这个键；有列但没填是 null。 */
  cost_center?: string | null;
  /** 组织联系人（M1.6）。身份库没有这两列时接口不带这些键。 */
  contact_name?: string | null;
  contact_email?: string | null;
  /** 组织可用模型上限（organizations.models）；缺列时接口不带这个键。 */
  models?: string[] | null;
  /** 成员关系数（含停用，按 user_id 去重）；页面列名「成员数」。 */
  subject_count: number;
  /** 归属该组织的密钥合计（含停用 / 到期 / 封禁 / 团队继承，按可见范围裁剪）。 */
  key_count: number;
  /** 密钥启用且组织启用且未过期（不含停用密钥与到期密钥；不叠加主体启用、不区分封禁）。 */
  enabled_key_count: number;
  /** 团队数（含停用，按可见范围）。 */
  team_count: number;
  /** 项目数（含停用，沿用展示范围）。 */
  project_count: number;
  /** 近 30 天调用量：ok 时 calls_30d 为有效整数（无调用是 0）；不可读时 status=unavailable 且 calls_30d=null。 */
  usage: OrgUsageState;
  /** 组织配额余量：ok 带 policy；not_configured 仅策略可读且无该组织策略；unavailable 附原因。 */
  quota: OrgQuotaState;
};

/** 策略在但无正上限时按值显示：不限 / 禁止 / 未设上限。 */
export function orgQuotaLimitValueText(value: number | null | undefined): string {
  if (value === null || value === undefined) return "未设上限";
  if (value === -1) return "不限";
  if (value === 0) return "禁止";
  return String(value);
}

/**
 * 组织目录/对话列表的配额余量文本（与后端共用同一状态对象）：
 * 仅按已设正上限维度展示余量（请求/令牌原数、金额美元文本；仅设金额时附已用百分比）；
 * 策略可读且无策略行显示「未配置预算」；算不出来显示「暂时无法计算：原因」，不伪造 0。
 */
export function orgQuotaRemainingText(quota: OrgQuotaState | null | undefined): string {
  if (!quota) return "暂时无法计算：原因未知";
  if (quota.status === "unavailable") return "暂时无法计算：" + (quota.reason_text || "原因未知");
  if (quota.status === "not_configured") return "未配置预算";
  if (quota.status !== "ok" || !quota.policy) return "暂时无法计算：" + (quota.reason_text || "原因未知");
  const policy = quota.policy;
  const remaining = policy.remaining ?? { requests: null, tokens: null, spent_micros: null };
  const parts: string[] = [];
  const positive: string[] = [];
  if (typeof policy.max_requests === "number" && policy.max_requests > 0) {
    positive.push("requests");
    const value = remaining.requests;
    parts.push("请求剩 " + (value === null || value === undefined ? "—" : value));
  }
  if (typeof policy.max_tokens === "number" && policy.max_tokens > 0) {
    positive.push("tokens");
    const value = remaining.tokens;
    parts.push("令牌剩 " + (value === null || value === undefined ? "—" : value));
  }
  if (typeof policy.max_amount_micros === "number" && policy.max_amount_micros > 0) {
    positive.push("amount");
    const value = remaining.spent_micros;
    parts.push("金额剩 " + (value === null || value === undefined ? "—" : formatMicrosAmount(value, "USD")));
  }
  if (parts.length > 0) {
    if (
      positive.length === 1 &&
      positive[0] === "amount" &&
      policy.used_percent !== null &&
      policy.used_percent !== undefined
    ) {
      parts.push("已用 " + policy.used_percent + "%");
    }
    return parts.join(" · ");
  }
  return [
    "请求 " + orgQuotaLimitValueText(policy.max_requests),
    "令牌 " + orgQuotaLimitValueText(policy.max_tokens),
    "金额 " + orgQuotaLimitValueText(policy.max_amount_micros),
  ].join(" · ");
}

export type OrganizationsPayload = { sampled_at: string; organizations: Organization[] };

/** 类型标签复用密钥页那一份：网关 identity::OrgKind 只认 internal / external。 */
export { orgKindLabel };

/** 组织类型写成中文；库里出现不认识的值就原样显示。 */
export function orgKindText(kind: string | null | undefined): string {
  return orgKindLabel[kind ?? ""] ?? kind ?? "未知";
}

/** 成本中心进 org.upsert 的口径：空串/缺省＝清空（省略字段）；仅空白原样带入交网关拒绝；其他 trim。 */
export function orgCostCenterForOp(raw: string | null | undefined): string | undefined {
  if (raw === null || raw === undefined || raw === "") return undefined;
  if (raw.trim() === "") return raw;
  return raw.trim();
}

/** 详情展示成本中心：接口缺 cost_center 键（旧库）返回 null 不展示；有列未填或清空显示 —。 */
export function orgCostCenterDisplay(organization: Pick<Organization, "cost_center"> | null | undefined): string | null {
  if (!organization || organization.cost_center === undefined) return null;
  return organization.cost_center || "—";
}

/** 列表是否显示成本中心列：非空表按行里有没有该键；空表看结构报告里 organizations 的列清单；取不到回退显示。 */
export function orgHasCostCenterColumn(
  rows: Organization[],
  schemaState: { kind?: string; info?: { keys?: { tables?: { name?: string; columns?: string[] }[] } } } | null | undefined,
): boolean {
  if (rows.length > 0) return rows.some((row) => row.cost_center !== undefined);
  if (schemaState?.kind === "ok") {
    const tables = schemaState.info?.keys?.tables;
    if (Array.isArray(tables)) {
      const organizations = tables.find((table) => table.name === "organizations");
      if (organizations && Array.isArray(organizations.columns)) {
        return organizations.columns.includes("cost_center");
      }
    }
  }
  return true;
}

const BASE = import.meta.env?.VITE_ADMIN_API_BASE ?? "";

type OrgApiError = Error & { code?: string; detail?: string };

const ORG_ERROR_TEXT: Record<string, string> = {
  organization_not_found: "未找到该组织，或当前账号无权查看",
  identity_model_not_ready: "身份模型尚未迁移：身份库缺少新身份模型表或列，先运行 admin migrate --keys <path> 补齐",
};

async function orgRequestError(res: Response): Promise<OrgApiError> {
  const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string };
  const code = typeof body.error === "string" ? body.error : undefined;
  const detail = typeof body.detail === "string" ? body.detail : undefined;
  const fallback = code ? ORG_ERROR_TEXT[code] : undefined;
  const message =
    code === "organization_not_found"
      ? (fallback ?? "未找到该组织，或当前账号无权查看")
      : detail || fallback || code || `HTTP ${res.status}`;
  const error = new Error(message) as OrgApiError;
  error.code = code;
  error.detail = detail;
  return error;
}

export async function fetchOrganizations(): Promise<OrganizationsPayload> {
  const res = await fetch(`${BASE}/api/organizations`, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) throw await orgRequestError(res);
  return (await res.json()) as OrganizationsPayload;
}

import type { IdentityKey, IdentityProject, IdentityTeam, TimelineEvent } from "@/lib/identity";

export type OrganizationMember = {
  user_id: string;
  user_role: string;
  enabled: boolean;
  login_name?: string | null;
  display_name?: string | null;
  user_enabled?: boolean | null;
  user_status?: string | null;
};

export type OrganizationDetailPayload = {
  sampled_at: string;
  organization: Organization;
  members: OrganizationMember[];
  teams: IdentityTeam[];
  projects: IdentityProject[];
  keys: IdentityKey[];
  timeline: TimelineEvent[];
  summary: OrganizationSummary;
  usage: OrgDetailUsageState;
  quota: OrgQuotaState;
};

export async function fetchOrganizationDetail(id: string): Promise<OrganizationDetailPayload> {
  const res = await fetch(`${BASE}/api/organizations/${encodeURIComponent(id)}`, {
    headers: { Accept: "application/json" },
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    if (res.status === 404) {
      const error = new Error("未找到该组织，或当前账号无权查看") as OrgApiError;
      error.code = "organization_not_found";
      throw error;
    }
    throw await orgRequestError(res);
  }
  return (await res.json()) as OrganizationDetailPayload;
}
