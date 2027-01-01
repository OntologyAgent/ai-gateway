/** 组织管理：管理面只读身份库（GET /api/organizations），写入走变更文档的 org.upsert / org.disable。 */

import { orgKindLabel } from "@/lib/keys";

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
  /** 名下主体数。 */
  subject_count: number;
  /** 经主体挂在该组织下的密钥数。 */
  key_count: number;
  /** 其中主体和密钥都启用的。 */
  enabled_key_count: number;
};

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

export async function fetchOrganizations(): Promise<OrganizationsPayload> {
  const res = await fetch(`${BASE}/api/organizations`, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string };
    throw new Error(body.error ?? `HTTP ${res.status}`);
  }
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
    const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string };
    if (res.status === 404 || body.error === "organization_not_found") {
      throw new Error("未找到该组织");
    }
    throw new Error(body.detail || body.error || `HTTP ${res.status}`);
  }
  return (await res.json()) as OrganizationDetailPayload;
}
