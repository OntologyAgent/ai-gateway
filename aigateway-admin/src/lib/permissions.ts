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

/** 团队本身（编辑/停用/启用/删除）写入口判权：与后端 check_team 同口径——具备 team.write 且为平台超管或组织管理员。 */
export function canManageTeam(permissions: Permissions): boolean {
  return (
    permissions.actions.includes("team.write") &&
    (permissions.role === "platform_admin" || permissions.role === "org_admin")
  );
}

/** 组织成员写入口判权：与后端 check_org_member 同口径——具备 team.write 且为平台超管或组织管理员。 */
export function canManageOrgMembers(permissions: Permissions): boolean {
  return canManageTeam(permissions);
}

/**
 * 团队成员写入口判权：与后端 check_team_member 同口径——具备 team.write 且为平台超管、
 * 绑定组织管理员，或当前账号是该启用团队里启用中的团队管理员。
 */
export function canManageTeamMembers(
  permissions: Permissions,
  context: { teamEnabled: boolean; members: { user_id: string; role: string; enabled: boolean }[] },
): boolean {
  if (!permissions.actions.includes("team.write")) return false;
  if (permissions.role === "platform_admin" || permissions.role === "org_admin") return true;
  if (permissions.role !== "org_member") return false;
  const accountId = permissions.accountId;
  if (!accountId || !context.teamEnabled) return false;
  return context.members.some(
    (member) => member.user_id === accountId && member.role === "admin" && member.enabled === true,
  );
}
