import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { isFormDirty } from "@/lib/unsavedChanges";
import { fetchUsers, type IdentityUser } from "@/lib/identity";
import { fetchOrganizations, type Organization } from "@/lib/organizations";
import { fetchTeams, type IdentityTeam } from "@/lib/identity";
import { scopedOrgOptions, usePermissions } from "@/lib/permissions";

const selectClass = "h-9 w-full rounded-ctl border border-input bg-transparent px-2.5 text-[length:var(--text-control)] outline-none focus-visible:ring-3 focus-visible:ring-ring/50 disabled:opacity-50";

export type MembershipMode = "org" | "team";

/** 组织成员 / 团队成员表单：添加或编辑成员角色；组织/团队固定时只选用户，用户固定时只选组织/团队。 */
export function MembershipFormSheet({
  open,
  onOpenChange,
  mode,
  fixedUserId,
  fixedOrgId,
  fixedTeamId,
  editing,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  mode: MembershipMode;
  fixedUserId?: string;
  fixedOrgId?: string;
  fixedTeamId?: string;
  editing?: { user_id: string; role: string; enabled?: boolean } | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const permissions = usePermissions();
  const [users, setUsers] = useState<IdentityUser[]>([]);
  const [orgs, setOrgs] = useState<Organization[]>([]);
  const [teams, setTeams] = useState<IdentityTeam[]>([]);
  const [userId, setUserId] = useState("");
  const [manualUserId, setManualUserId] = useState("");
  const [orgId, setOrgId] = useState("");
  const [teamId, setTeamId] = useState("");
  const [role, setRole] = useState(mode === "org" ? "org_member" : "user");
  const [enabled, setEnabled] = useState("1");
  const [error, setError] = useState<string | null>(null);

  const initialValues = useMemo(
    () => ({
      userId: editing?.user_id ?? fixedUserId ?? "",
      orgId: fixedOrgId ?? "",
      teamId: fixedTeamId ?? "",
      role: editing?.role ?? (mode === "org" ? "org_member" : "user"),
      enabled: editing ? (editing.enabled === false ? "0" : "1") : "1",
    }),
    [editing, fixedUserId, fixedOrgId, fixedTeamId, mode],
  );
  useEffect(() => {
    if (!open) return;
    setError(null);
    setUserId(initialValues.userId);
    setManualUserId("");
    setOrgId(initialValues.orgId);
    setTeamId(initialValues.teamId);
    setRole(initialValues.role);
    setEnabled(initialValues.enabled);
    if (!fixedUserId) fetchUsers().then((p) => setUsers(p.users.filter((u) => u.enabled))).catch(() => setUsers([]));
    if (mode === "org" && !fixedOrgId) fetchOrganizations().then((p) => setOrgs(p.organizations.filter((o) => o.enabled))).catch(() => setOrgs([]));
    if (mode === "team" && !fixedTeamId) fetchTeams().then((p) => setTeams(p.teams.filter((t) => t.enabled))).catch(() => setTeams([]));
  }, [open, initialValues, mode, fixedUserId, fixedOrgId, fixedTeamId]);

  const dirty = isFormDirty(open, initialValues, { userId, manualUserId, orgId, teamId, role, enabled });
  const editingMode = Boolean(editing);
  const orgOptions = scopedOrgOptions(permissions, orgs);

  const submit = () => {
    const effectiveUserId = (manualUserId.trim() || userId).trim();
    if (!effectiveUserId) return setError("要选择一个用户");
    if (mode === "org" && !orgId.trim()) return setError("要选择一个组织");
    if (mode === "team" && !teamId.trim()) return setError("要选择一个团队");
    setError(null);
    if (mode === "org") {
      onSubmit([{ op: "org.member.upsert", user_id: effectiveUserId, organization_id: orgId.trim(), user_role: role, enabled: enabled === "1" }]);
    } else {
      onSubmit([{ op: "team.member.upsert", team_id: teamId.trim(), user_id: effectiveUserId, role, enabled: enabled === "1" }]);
    }
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">
            {(editingMode ? "编辑" : "添加") + (mode === "org" ? "组织成员" : "团队成员")}
          </SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            {mode === "org"
              ? "组织成员关系带组织内角色（组织管理员 / 组织成员）；最后一名启用中的组织管理员不能移除或降级。"
              : "团队成员关系带团队角色（管理员 / 普通成员）；团队成员必须属于团队所在组织（独立团队除外）。重复添加已有成员按修改处理，不新增成员行；停用用户仅新加入时被拒，已有成员关系仍可改角色、启停或移除；至少保留一个启用中的团队管理员。停用或移除成员只停本团队非服务账号密钥，立即失效且不需要重载；重新加入或重新启用不会恢复旧密钥。"}
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          {!fixedUserId ? (
            <>
              <FormField id="member-form-user" label="用户" required>
                <select id="member-form-user" className={selectClass} value={userId} onChange={(e) => { setUserId(e.target.value); if (e.target.value) setManualUserId(""); }} disabled={editingMode}>
                  <option value="">选一个启用中的用户</option>
                  {users.map((u) => <option key={u.id} value={u.id}>{(u.display_name || u.login_name || u.id) + " · " + u.id}</option>)}
                </select>
              </FormField>
              {!editingMode ? (
                <FormField id="member-form-user-manual" label="或直接填用户编号（可选）" help="不在下拉列表里的用户可在这里填编号；填了就优先用它。">
                  <Input id="member-form-user-manual" value={manualUserId} onChange={(e) => setManualUserId(e.target.value)} placeholder="user-1" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
                </FormField>
              ) : null}
            </>
          ) : (
            <FormField id="member-form-user-fixed" label="用户" help="固定为用户详情当前用户。">
              <div className="h-9 rounded-ctl border border-border bg-muted/30 px-2.5 py-2 font-mono text-[length:var(--text-table)]">{fixedUserId}</div>
            </FormField>
          )}
          {mode === "org" && !fixedOrgId ? (
            <FormField id="member-form-org" label="组织" required>
              <select id="member-form-org" className={selectClass} value={orgId} onChange={(e) => setOrgId(e.target.value)}>
                <option value="">选一个启用中的组织</option>
                {orgOptions.map((o) => <option key={o.id} value={o.id}>{o.name || o.id}</option>)}
              </select>
            </FormField>
          ) : null}
          {mode === "team" && !fixedTeamId ? (
            <FormField id="member-form-team" label="团队" required>
              <select id="member-form-team" className={selectClass} value={teamId} onChange={(e) => setTeamId(e.target.value)}>
                <option value="">选一个启用中的团队</option>
                {teams.map((t) => <option key={t.id} value={t.id}>{t.name || t.team_alias || t.id}</option>)}
              </select>
            </FormField>
          ) : null}
          <FormField id="member-form-role" label={mode === "org" ? "组织角色" : "团队角色"} required>
            <select id="member-form-role" className={selectClass} value={role} onChange={(e) => setRole(e.target.value)}>
              {mode === "org" ? (
                <>
                  <option value="org_member">组织成员</option>
                  <option value="org_admin">组织管理员</option>
                </>
              ) : (
                <>
                  <option value="user">团队成员</option>
                  <option value="admin">团队管理员</option>
                </>
              )}
            </select>
          </FormField>
          <FormField id="member-form-enabled" label="状态" help="停用成员关系后，对应范围不会生效。">
            <select id="member-form-enabled" className={selectClass} value={enabled} onChange={(e) => setEnabled(e.target.value)}>
              <option value="1">启用</option>
              <option value="0">停用</option>
            </select>
          </FormField>
          {error ? <p className="text-[length:var(--text-table)] text-warn">{error}</p> : null}
        </div>
        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={submit}>预览变更</Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
