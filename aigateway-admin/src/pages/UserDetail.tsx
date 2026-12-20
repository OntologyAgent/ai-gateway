import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityUsageTrend } from "@/components/app/EntityUsageTrend";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { UserFormSheet } from "@/components/app/UserFormSheet";
import { MembershipFormSheet } from "@/components/app/MembershipFormSheet";
import { UserAuthCard } from "@/components/app/UserAuthCard";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  fetchUserDetail,
  identityKindText,
  membershipRoleText,
  userDisplayName,
  userStatusText,
  type UserDetailPayload,
} from "@/lib/identity";
import { useCan } from "@/lib/permissions";
import { disableAccount, enableAccount, type AccountRow } from "@/lib/accounts";

type Pending = { title: string; ops: Record<string, unknown>[]; deleting?: boolean };
type EditingMembership = { mode: "org" | "team"; user_id: string; role: string; enabled?: boolean; orgId?: string; teamId?: string } | null;

export function UserDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const can = useCan();
  const canWriteUser = can("user.write");
  const canWriteOrgMember = can("identity.write");
  const canWriteTeamMember = can("team.write");
  const [data, setData] = useState<UserDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [userFormOpen, setUserFormOpen] = useState(false);
  const [memberFormOpen, setMemberFormOpen] = useState(false);
  const [editingMember, setEditingMember] = useState<EditingMembership>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [authAccount, setAuthAccount] = useState<AccountRow | null | undefined>(undefined);
  const [authRefresh, setAuthRefresh] = useState(0);
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchUserDetail(id)
      .then((payload) => { setData(payload); setError(null); })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [id]);

  useEffect(() => { load(); }, [load]);

  if (loading && !data) return <TableState kind="loading" title="读取用户详情…" />;
  if (error || !data) return <TableState kind="error" title="读取用户详情失败" description={error ?? ""} detail={error ?? ""} onRetry={load} />;
  const { user } = data;

  const toggleUser = async () => {
    if (authAccount) {
      setAuthBusy(true);
      setAuthError(null);
      try {
        const shouldEnable = !(user.enabled && user.status !== "disabled");
        if (shouldEnable) await enableAccount(user.id);
        else await disableAccount(user.id);
        load();
        setAuthRefresh((n) => n + 1);
      } catch (e) {
        setAuthError(e instanceof Error ? e.message : "操作失败");
      } finally {
        setAuthBusy(false);
      }
      return;
    }
    if (user.enabled && user.status !== "disabled") setPending({ title: "停用用户 " + user.id, ops: [{ op: "user.disable", id: user.id }] });
    else setPending({ title: "启用用户 " + user.id, ops: [{ op: "user.enable", id: user.id }] });
  };
  const removeOrg = (orgId: string) => setPending({ title: "移除组织成员 " + user.id + "@" + orgId, ops: [{ op: "org.member.remove", user_id: user.id, organization_id: orgId }] });
  const removeTeam = (teamId: string) => setPending({ title: "移除团队成员 " + user.id + "@" + teamId, ops: [{ op: "team.member.remove", team_id: teamId, user_id: user.id }] });

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <Link to="/users" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回用户列表</Link>
          <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{userDisplayName(user)}</h1>
          <p className="font-mono text-[length:var(--text-table)] text-faint">{user.id} · {identityKindText(user.kind)} · {userStatusText(user.status)}</p>
        </div>
        {canWriteUser ? (
          <div className="ml-auto flex items-center gap-2">
            <Button variant="outline" className="h-8.5" onClick={() => setUserFormOpen(true)}>编辑用户</Button>
            <Button variant="ghost" className="h-8.5 text-warn" onClick={() => void toggleUser()} disabled={authBusy}>{user.enabled && user.status !== "disabled" ? "停用" : "启用"}</Button>
            <Button variant="ghost" className="h-8.5 text-warn" onClick={() => setPending({ title: "删除用户 " + user.id, ops: [{ op: "user.delete", id: user.id }], deleting: true })}>删除</Button>
          </div>
        ) : null}
      </div>
      {authError ? <p className="mb-3 rounded-ctl border border-[#c0392b]/30 bg-[#c0392b]/5 px-3 py-2 text-[length:var(--text-table)] text-[#c0392b]">{authError}</p> : null}

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricCard label="密钥总数" value={String(user.key_count)} hint="user_id 归属本用户的密钥" />
        <MetricCard label="启用中密钥" value={String(user.enabled_key_count)} hint="当前可认证的密钥" />
        <MetricCard label="组织数" value={String(data.organizations.length)} hint="组织成员关系" />
        <MetricCard label="团队数" value={String(data.teams.length)} hint="团队成员关系" />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <div className="glass overflow-hidden rounded-card">
          <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
            <span className="text-[length:var(--text-section-title)] font-medium">组织与团队</span>
            <div className="flex gap-1">
              {canWriteOrgMember ? <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-primary" onClick={() => { setEditingMember(null); setMemberFormOpen(true); }}>加入组织</Button> : null}
              {canWriteTeamMember ? (
                <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-primary" onClick={() => { setEditingMember({ mode: "team", user_id: user.id, role: "user", enabled: true }); setMemberFormOpen(true); }}>加入团队</Button>
              ) : null}
            </div>
          </div>
          <div className="space-y-2 px-4.5 py-3 text-[length:var(--text-table)]">
            {data.organizations.length === 0 && data.teams.length === 0 ? <span className="text-faint">未加入任何组织或团队</span> : null}
            {data.organizations.map((org) => (
              <div key={org.organization_id} className="flex items-center justify-between gap-2">
                <span>{org.organization_name ?? org.organization_id}</span>
                <span className="flex items-center gap-1.5 text-muted-foreground">
                  {membershipRoleText(org.user_role)} · {org.enabled ? "启用" : "停用"}
                  {canWriteOrgMember ? (
                    <>
                      <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)]" onClick={() => { setEditingMember({ mode: "org", user_id: user.id, role: org.user_role, enabled: org.enabled, orgId: org.organization_id }); setMemberFormOpen(true); }}>改角色</Button>
                      <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)] text-warn" onClick={() => removeOrg(org.organization_id)}>移除</Button>
                    </>
                  ) : null}
                </span>
              </div>
            ))}
            {data.teams.map((team) => (
              <div key={team.team_id} className="flex items-center justify-between gap-2">
                <Link to={`/teams/${encodeURIComponent(team.team_id)}`} className="text-primary hover:underline">{team.team_name ?? team.team_id}</Link>
                <span className="flex items-center gap-1.5 text-muted-foreground">
                  {membershipRoleText(team.role)} · {team.enabled ? "启用" : "停用"}
                  {canWriteTeamMember ? (
                    <>
                      <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)]" onClick={() => { setEditingMember({ mode: "team", user_id: user.id, role: team.role, enabled: team.enabled, teamId: team.team_id }); setMemberFormOpen(true); }}>改角色</Button>
                      <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)] text-warn" onClick={() => removeTeam(team.team_id)}>移除</Button>
                    </>
                  ) : null}
                </span>
              </div>
            ))}
          </div>
        </div>

        <div className="glass overflow-hidden rounded-card">
          <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">名下的密钥</div>
          {data.keys.length === 0 ? (
            <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">名下没有密钥</div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-9 px-4.5">密钥</TableHead>
                  <TableHead>团队 / 项目</TableHead>
                  <TableHead className="w-[80px]">状态</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.keys.map((key) => (
                  <TableRow key={key.id} className="border-border/60">
                    <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{key.id}</TableCell>
                    <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">{key.team_id ?? "—"} / {key.project_id ?? "—"}</TableCell>
                    <TableCell><StatusBadge tone={key.enabled ? "ok" : "off"} /></TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      </div>

      <UserAuthCard
        userId={user.id}
        userKind={user.kind}
        defaultLoginName={user.login_name}
        defaultDisplayName={user.display_name}
        refreshSignal={authRefresh}
        onChanged={() => { load(); }}
        onAuthState={setAuthAccount}
      />

      <EntityUsageTrend kind="user" id={user.id} />
      <EntityQuotaCard
        scopes={[
          { kind: "user", id: user.id, label: userDisplayName(user) },
          ...data.teams.map((team) => ({
            kind: "team_member" as const,
            id: team.team_id + ":" + user.id,
            label: (team.team_name || team.team_id) + " · " + userDisplayName(user),
          })),
        ]}
        canWrite={can("quota.write")}
        onChanged={load}
      />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>

      <UserFormSheet
        open={userFormOpen}
        onOpenChange={setUserFormOpen}
        user={user}
        onSubmit={(ops) => { setUserFormOpen(false); setPending({ title: "编辑用户 " + user.id, ops }); }}
      />
      <MembershipFormSheet
        open={memberFormOpen}
        onOpenChange={setMemberFormOpen}
        mode={editingMember?.mode ?? "org"}
        fixedUserId={user.id}
        fixedOrgId={editingMember?.mode === "org" ? editingMember.orgId : undefined}
        fixedTeamId={editingMember?.mode === "team" ? editingMember.teamId : undefined}
        editing={editingMember ? { user_id: user.id, role: editingMember.role, enabled: editingMember.enabled } : null}
        onSubmit={(ops) => {
          setMemberFormOpen(false);
          setPending({ title: (editingMember ? "修改成员关系 " : "添加成员关系 ") + user.id, ops });
        }}
      />
      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={pending?.deleting ? () => { setPending(null); navigate("/users"); } : () => { load(); setAuthRefresh((n) => n + 1); }}
      />
    </>
  );
}
