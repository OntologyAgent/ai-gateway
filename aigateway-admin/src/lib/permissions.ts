import { createContext, createElement, useContext, type ReactNode } from "react";
import type { Permissions } from "@/lib/auth";

export const ROLE_LABELS: Record<string, string> = {
  platform_admin: "平台超管",
  ops: "运维",
  cost_admin: "成本管理员",
  internal_readonly: "内部只读",
  internal_member: "内部成员",
  org_admin: "组织管理员",
  org_member: "组织成员",
  machine: "机器账号",
};

export const INTERNAL_ROLE_OPTIONS: { value: string; label: string }[] = [
  { value: "internal_readonly", label: "内部只读" },
  { value: "ops", label: "运维" },
  { value: "cost_admin", label: "成本管理员" },
  { value: "platform_admin", label: "平台超管" },
];

export type PermissionActionRow = {
  id: string;
  category: string;
  label: string;
  rules: Record<string, string>;
};

export type PermissionMatrix = {
  roles: { id: string; label: string }[];
  actions: PermissionActionRow[];
};

export async function fetchPermissionMatrix(): Promise<PermissionMatrix> {
  const res = await fetch("/api/auth/permissions", { headers: { Accept: "application/json" } });
  if (res.status === 401) window.dispatchEvent(new Event("agw:unauthorized"));
  const body = (await res.json().catch(() => ({}))) as { roles?: PermissionMatrix["roles"]; actions?: PermissionMatrix["actions"]; message?: string };
  if (!res.ok) throw new Error(body.message || `读取权限矩阵失败（HTTP ${res.status}）`);
  return { roles: body.roles ?? [], actions: body.actions ?? [] };
}

const DEFAULT_PERMISSIONS: Permissions = { role: null, actions: [], scope: null, accountId: null };
const PermissionsContext = createContext<Permissions>(DEFAULT_PERMISSIONS);

export function PermissionsProvider({
  permissions,
  accountId,
  children,
}: {
  permissions: Permissions;
  accountId?: string | null;
  children: ReactNode;
}) {
  const value: Permissions = { ...permissions, accountId: accountId ?? permissions.accountId ?? null };
  return createElement(PermissionsContext.Provider, { value }, children);
}

export function usePermissions(): Permissions {
  return useContext(PermissionsContext);
}

export function useCan(): (action: string) => boolean {
  const permissions = usePermissions();
  return (action: string) => permissions.actions.includes(action);
}

export type WriteScope = {
  adminOrgIds: string[];
  managedTeamIds: string[];
};

const EMPTY_WRITE_SCOPE: WriteScope = { adminOrgIds: [], managedTeamIds: [] };

type SelfScopePayload = {
  organizations?: { organization_id?: string | null; user_role?: string | null; enabled?: boolean | number | null }[] | null;
  teams?: { team_id?: string | null; role?: string | null; enabled?: boolean | number | null }[] | null;
} | null | undefined;

type TeamsScopePayload = {
  teams?: { id?: string | null; enabled?: boolean | number | null }[] | null;
} | null | undefined;

/** 嵌套组织/团队 enabled 在真实响应中可能是布尔 true/false 或数值 1/0：只认这两类真值，其他值不算启用。 */
function enabledFlag(value: unknown): boolean {
  return value === true || value === 1;
}

/** 从既有只读接口响应推导逐组织 / 逐团队写范围：任何读取缺失都按空集合失败关闭。 */
export function deriveWriteScope(
  permissions: Permissions,
  self: SelfScopePayload,
  teamsPayload: TeamsScopePayload,
): WriteScope {
  if (permissions.role === "platform_admin") return { ...EMPTY_WRITE_SCOPE };
  if (!self || !teamsPayload) return { ...EMPTY_WRITE_SCOPE };
  if (!Array.isArray(self.organizations) || !Array.isArray(self.teams) || !Array.isArray(teamsPayload.teams)) {
    return { ...EMPTY_WRITE_SCOPE };
  }
  const adminOrgIds =
    permissions.role === "org_admin"
      ? self.organizations
          .filter((org) => enabledFlag(org.enabled) && org.user_role === "org_admin" && Boolean(org.organization_id))
          .map((org) => String(org.organization_id))
      : [];
  const enabledTeamIds = new Set(
    teamsPayload.teams
      .filter((team) => enabledFlag(team.enabled) && Boolean(team.id))
      .map((team) => String(team.id)),
  );
  const managedTeamIds = self.teams
    .filter(
      (team) =>
        enabledFlag(team.enabled) &&
        team.role === "admin" &&
        Boolean(team.team_id) &&
        enabledTeamIds.has(String(team.team_id)),
    )
    .map((team) => String(team.team_id));
  return {
    adminOrgIds: Array.from(new Set(adminOrgIds)),
    managedTeamIds: Array.from(new Set(managedTeamIds)),
  };
}

/** 读取当前账号详情与团队列表推导写范围；任一请求失败或响应异常按空集合失败关闭。 */
export async function loadWriteScope(permissions: Permissions): Promise<WriteScope> {
  if (permissions.role === "platform_admin") return { ...EMPTY_WRITE_SCOPE };
  const accountId = permissions.accountId;
  if (!accountId) return { ...EMPTY_WRITE_SCOPE };
  try {
    const [userRes, teamsRes] = await Promise.all([
      fetch("/api/users/" + encodeURIComponent(accountId), { headers: { Accept: "application/json" } }),
      fetch("/api/teams", { headers: { Accept: "application/json" } }),
    ]);
    if (!userRes.ok || !teamsRes.ok) return { ...EMPTY_WRITE_SCOPE };
    const [userBody, teamsBody] = await Promise.all([userRes.json(), teamsRes.json()]);
    return deriveWriteScope(permissions, userBody, teamsBody);
  } catch {
    return { ...EMPTY_WRITE_SCOPE };
  }
}

function isOrgAdminFor(permissions: Permissions, orgId: string | null | undefined): boolean {
  if (!orgId) return false;
  const adminOrgIds = permissions.adminOrgIds ?? [];
  return adminOrgIds.includes(orgId);
}

function isActiveTeamAdmin(
  permissions: Permissions,
  context: { teamEnabled: boolean | number; members: { user_id: string; role: string; enabled: boolean | number }[] },
): boolean {
  const accountId = permissions.accountId;
  if (!accountId || !enabledFlag(context.teamEnabled)) return false;
  return context.members.some(
    (member) => member.user_id === accountId && member.role === "admin" && enabledFlag(member.enabled),
  );
}

/** 团队本身（编辑/停用/启用/删除）与组织成员写入口判权：与后端 check_team / check_org_member 同口径。 */
export function canManageTeam(permissions: Permissions, orgId?: string | null): boolean {
  if (!permissions.actions.includes("team.write")) return false;
  if (permissions.role === "platform_admin") return true;
  if (permissions.role !== "org_admin") return false;
  const adminOrgIds = permissions.adminOrgIds ?? [];
  if (orgId === undefined) return adminOrgIds.length > 0;
  if (!orgId) return false;
  return adminOrgIds.includes(orgId);
}

/** 组织成员写入口判权：与后端 check_org_member 同口径——具备 team.write 且为平台超管或该组织管理员。 */
export function canManageOrgMembers(permissions: Permissions, orgId?: string | null): boolean {
  return canManageTeam(permissions, orgId);
}

/** 组织邀请入口判权：与后端 org.invite + 逐组织 admin_org_ids 同口径。 */
export function canManageOrgInvites(permissions: Permissions, orgId?: string | null): boolean {
  if (!permissions.actions.includes("org.invite")) return false;
  if (permissions.role === "platform_admin") return true;
  if (permissions.role !== "org_admin") return false;
  const adminOrgIds = permissions.adminOrgIds ?? [];
  if (orgId === undefined) return adminOrgIds.length > 0;
  if (!orgId) return false;
  return adminOrgIds.includes(orgId);
}

/**
 * 团队成员写入口判权：与后端 check_team_member 同口径——平台超管、目标组织的管理员
 * （adminOrgIds，需 team.write），或当前账号是该启用团队里启用中的团队管理员。
 * internal_member 角色矩阵不含 team.write，与后端 _check_ops_permission 特判一致：
 * 启用中团队管理员仅按 isActiveTeamAdmin 放行本团队成员维护，不依赖 team.write。
 */
export function canManageTeamMembers(
  permissions: Permissions,
  context: {
    teamEnabled: boolean | number;
    members: { user_id: string; role: string; enabled: boolean | number }[];
    teamOrgId?: string | null;
  },
): boolean {
  if (permissions.role === "internal_member") {
    return isActiveTeamAdmin(permissions, context);
  }
  if (!permissions.actions.includes("team.write")) return false;
  if (permissions.role === "platform_admin") return true;
  if (permissions.role === "org_admin" && isOrgAdminFor(permissions, context.teamOrgId)) return true;
  if (permissions.role === "org_admin" || permissions.role === "org_member") {
    return isActiveTeamAdmin(permissions, context);
  }
  return false;
}

/** 团队邀请入口判权：team.invite 且为平台超管、目标组织管理员或本团队启用中团队管理员。 */
export function canManageTeamInvites(
  permissions: Permissions,
  context: {
    teamEnabled: boolean | number;
    members: { user_id: string; role: string; enabled: boolean | number }[];
    teamOrgId?: string | null;
  },
): boolean {
  if (!permissions.actions.includes("team.invite")) return false;
  if (permissions.role === "platform_admin") return true;
  if (permissions.role === "org_admin") return isOrgAdminFor(permissions, context.teamOrgId);
  if (permissions.role === "org_member" || permissions.role === "internal_member") {
    return isActiveTeamAdmin(permissions, context);
  }
  return false;
}

/** 项目写入口判权：project.write 且为平台超管、目标组织管理员或该团队启用中团队管理员。 */
export function canManageProject(
  permissions: Permissions,
  orgId: string | null | undefined,
  teamId: string | null | undefined,
): boolean {
  if (!permissions.actions.includes("project.write")) return false;
  if (permissions.role === "platform_admin") return true;
  if (permissions.role === "org_admin" && isOrgAdminFor(permissions, orgId)) return true;
  if (
    permissions.role === "org_admin" ||
    permissions.role === "org_member" ||
    permissions.role === "internal_member"
  ) {
    const managedTeamIds = permissions.managedTeamIds ?? [];
    return Boolean(teamId) && managedTeamIds.includes(String(teamId));
  }
  return false;
}

/** 项目列表顶部新建入口：仅平台超管或有管理组织的组织管理员（团队管理员从团队详情新建）。 */
export function canCreateProject(permissions: Permissions): boolean {
  if (!permissions.actions.includes("project.write")) return false;
  if (permissions.role === "platform_admin") return true;
  return permissions.role === "org_admin" && (permissions.adminOrgIds ?? []).length > 0;
}

/** 密钥写入口判权：key.write 且为平台超管、密钥所属组织管理员或密钥所属团队启用中团队管理员。 */
export function canManageKey(
  permissions: Permissions,
  orgId: string | null | undefined,
  teamId: string | null | undefined,
): boolean {
  if (!permissions.actions.includes("key.write")) return false;
  if (permissions.role === "platform_admin") return true;
  if (permissions.role === "org_admin" && isOrgAdminFor(permissions, orgId)) return true;
  if (
    permissions.role === "org_admin" ||
    permissions.role === "org_member" ||
    permissions.role === "internal_member"
  ) {
    const managedTeamIds = permissions.managedTeamIds ?? [];
    return Boolean(teamId) && managedTeamIds.includes(String(teamId));
  }
  return false;
}

/** 密钥列表顶部签发入口：平台超管、有管理组织的组织管理员或有管理团队的绑定团队管理员。 */
export function canIssueKeys(permissions: Permissions): boolean {
  if (!permissions.actions.includes("key.write")) return false;
  if (permissions.role === "platform_admin") return true;
  if (permissions.role === "org_admin") return (permissions.adminOrgIds ?? []).length > 0;
  if (permissions.role === "org_member" || permissions.role === "internal_member") {
    return (permissions.managedTeamIds ?? []).length > 0;
  }
  return false;
}

/** 签发表单可选归属类型：组织管理员与平台超管四类；绑定团队管理员仅团队成员密钥 / 团队服务账号。 */
export function keyFormGrantTypes(permissions: Permissions): string[] {
  if (!permissions.actions.includes("key.write")) return [];
  if (
    permissions.role === "platform_admin" ||
    (permissions.role === "org_admin" && (permissions.adminOrgIds ?? []).length > 0)
  ) {
    return ["personal", "team_member", "service_account", "agent"];
  }
  if (
    (permissions.role === "org_member" || permissions.role === "internal_member") &&
    (permissions.managedTeamIds ?? []).length > 0
  ) {
    return ["team_member", "service_account"];
  }
  return [];
}

/** 归属类型收敛：始终落在当前账号允许的归属类型内；不在允许集合取第一个允许类型，允许集合为空返回 null。 */
export function resolveKeyFormGrantType(permissions: Permissions, requested?: string | null): string | null {
  const allowed = keyFormGrantTypes(permissions);
  if (allowed.length === 0) return null;
  if (requested && allowed.includes(requested)) return requested;
  return allowed[0];
}

/** 签发表单团队选项：平台超管全部；组织管理员限所属组织在管理组织内或 id 在管理团队内；绑定团队管理员限 managedTeamIds。 */
export function keyFormTeamOptions<T extends { id: string; organization_id?: string | null }>(
  permissions: Permissions,
  teams: T[],
): T[] {
  if (!permissions.actions.includes("key.write")) return [];
  if (permissions.role === "platform_admin") return teams;
  if (permissions.role === "org_admin") {
    const adminOrgIds = permissions.adminOrgIds ?? [];
    const managedTeamIds = permissions.managedTeamIds ?? [];
    return teams.filter(
      (team) =>
        (Boolean(team.organization_id) && adminOrgIds.includes(String(team.organization_id))) ||
        managedTeamIds.includes(team.id),
    );
  }
  if (permissions.role === "org_member" || permissions.role === "internal_member") {
    const managedTeamIds = permissions.managedTeamIds ?? [];
    return teams.filter((team) => managedTeamIds.includes(team.id));
  }
  return [];
}

/** 签发表单用户选项：个人只列可见且启用管理组织内成员；团队成员只列 keyFormTeams 及其中成员；服务账号/Agent 无用户字段。 */
export function keyFormUserOptions<
  U extends { id: string; enabled: boolean | number; org_ids: string[]; team_ids: string[] },
  T extends { id: string; organization_id?: string | null },
  O extends { id: string; enabled?: boolean | number },
>(permissions: Permissions, grantType: string, users: U[], teams: T[], orgs: O[]): U[] {
  if (!permissions.actions.includes("key.write")) return [];
  if (grantType === "personal") {
    const allowedOrgIds = new Set(keyFormOrgOptions(permissions, orgs).map((org) => org.id));
    if (allowedOrgIds.size === 0) return [];
    return users.filter(
      (user) => enabledFlag(user.enabled) && user.org_ids.some((orgId) => allowedOrgIds.has(orgId)),
    );
  }
  if (grantType === "team_member") {
    const teamIds = new Set(keyFormTeamOptions(permissions, teams).map((team) => team.id));
    if (teamIds.size === 0) return [];
    return users.filter(
      (user) => enabledFlag(user.enabled) && user.team_ids.some((teamId) => teamIds.has(teamId)),
    );
  }
  return [];
}

/** 签发表单个人/Agent 与独立团队所属组织选项：平台超管与组织管理员取管理范围内启用组织，其余角色空集合失败关闭。 */
export function keyFormOrgOptions<T extends { id: string; enabled?: boolean | number }>(
  permissions: Permissions,
  orgs: T[],
): T[] {
  if (!permissions.actions.includes("key.write")) return [];
  const enabledOrgs = orgs.filter((org) => enabledFlag(org.enabled));
  if (permissions.role === "platform_admin") return enabledOrgs;
  if (permissions.role !== "org_admin") return [];
  const adminOrgIds = permissions.adminOrgIds ?? [];
  return enabledOrgs.filter((org) => adminOrgIds.includes(org.id));
}

/** 签发表单团队所属组织选项：团队已归属组织时始终展示该组织只读项；独立团队沿用可见启用组织选项。 */
export function keyFormTeamOrgOptions<T extends { id: string; enabled?: boolean | number }>(
  permissions: Permissions,
  orgs: T[],
  teamOrgId: string | null | undefined,
): (T & { readonly: boolean })[] {
  if (teamOrgId) {
    const found = orgs.find((org) => org.id === teamOrgId);
    const base = found ?? ({ id: teamOrgId } as T);
    return [{ ...base, readonly: true }];
  }
  return keyFormOrgOptions(permissions, orgs).map((org) => ({ ...org, readonly: false }));
}

/** 组织选项按写范围限定：平台超管与组织管理员取 adminOrgIds，其余角色空集合失败关闭。 */
export function scopedOrgOptions<T extends { id: string }>(permissions: Permissions, orgs: T[]): T[] {
  if (permissions.role === "platform_admin") return orgs;
  if (permissions.role !== "org_admin") return [];
  const adminOrgIds = permissions.adminOrgIds ?? [];
  return orgs.filter((org) => adminOrgIds.includes(org.id));
}

/** 是否允许新建独立团队：只有平台超管可以；组织管理员只能挂管理范围内的组织。 */
export function allowIndependentTeam(permissions: Permissions): boolean {
  return permissions.role === "platform_admin";
}
