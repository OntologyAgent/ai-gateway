import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { keyStatusText, keyStatusTone } from "@/lib/keys";
import { OrganizationFormSheet } from "@/components/app/OrganizationFormSheet";
import { MembershipFormSheet } from "@/components/app/MembershipFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { InvitationDialog } from "@/components/app/InvitationDialog";
import { InvitationList } from "@/components/app/InvitationList";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { membershipRoleText } from "@/lib/identity";
import { canManageOrgInvites, canManageOrgMembers, useCan, usePermissions } from "@/lib/permissions";
import { fetchOrganizationDetail, orgCostCenterDisplay, orgKindText, type OrganizationDetailPayload } from "@/lib/organizations";
import {
  fetchOrgInvitations,
  invitationErrorTextFrom,
  resendOrgInvitation,
  retryOrgInvitation,
  revokeOrgInvitation,
  type InvitationRow,
} from "@/lib/invitations";

type Pending = { title: string; ops: Record<string, unknown>[]; form?: { kind: string; values: Record<string, unknown> }; deleting?: boolean };

export function OrganizationDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const can = useCan();
  const permissions = usePermissions();
  const canWrite = can("identity.write");
  const canWriteMember = canManageOrgMembers(permissions, id);
  const canInvite = canManageOrgInvites(permissions, id);
  const [data, setData] = useState<OrganizationDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [orgFormOpen, setOrgFormOpen] = useState(false);
  const [memberFormOpen, setMemberFormOpen] = useState(false);
  const [editingMember, setEditingMember] = useState<{ user_id: string; role: string; enabled?: boolean } | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [invitations, setInvitations] = useState<InvitationRow[]>([]);
  const [invLoading, setInvLoading] = useState(false);
  const [invError, setInvError] = useState<string | null>(null);
  const [inviteOpen, setInviteOpen] = useState(false);

  const load = useCallback(() => {
    setLoading(true);
    fetchOrganizationDetail(id)
      .then((payload) => { setData(payload); setError(null); })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [id]);

  const orgEnabled = data?.organization.id === id && data.organization.enabled === true;

  const loadInvitations = useCallback(() => {
    if (!canInvite || !id || !orgEnabled) {
      setInvitations([]);
      setInvLoading(false);
      setInvError(null);
      return;
    }
    setInvLoading(true);
    fetchOrgInvitations(id)
      .then((rows) => { setInvitations(rows); setInvError(null); })
      .catch((e: unknown) => { setInvitations([]); setInvError(invitationErrorTextFrom(e)); })
      .finally(() => setInvLoading(false));
  }, [canInvite, id, orgEnabled]);

  useEffect(() => { load(); }, [load]);
  useEffect(() => { loadInvitations(); }, [loadInvitations]);

  if (loading && !data) return <TableState kind="loading" title="读取组织详情…" />;
  if (error || !data) {
    const notFound = error !== null && error.includes("未找到该组织");
    return <TableState kind="error" title={notFound ? "未找到该组织" : "读取组织详情失败"} description={error ?? ""} detail={error ?? ""} onRetry={notFound ? undefined : load} />;
  }
  const { organization } = data;
  const modelsKnown = organization.models !== undefined;
  const modelsText = modelsKnown
    ? organization.models && organization.models.length > 0
      ? organization.models.join("、")
      : "未设置（不限）"
    : "未迁移（旧库缺 organizations.models 列，请运行 admin migrate --keys <path> 补齐）";
  const teamNameMap: Record<string, string> = {};
  for (const team of data.teams) teamNameMap[team.id] = team.name || team.team_alias || team.id;

  const toggleOrg = () => {
    if (organization.enabled) {
      setPending({ title: "停用组织 " + organization.id, ops: [{ op: "org.disable", id: organization.id }] });
      return;
    }
    setPending({
      title: "启用组织 " + organization.id,
      ops: [{
        op: "org.upsert", id: organization.id, kind: organization.kind, enabled: true,
        ...(organization.name ? { name: organization.name } : {}),
        ...(organization.cost_center ? { cost_center: organization.cost_center } : {}),
        ...(organization.contact_name ? { contact_name: organization.contact_name } : {}),
        ...(organization.contact_email ? { contact_email: organization.contact_email } : {}),
      }],
    });
  };

  const removeMember = (userId: string) => {
    setPending({ title: "移除组织成员 " + userId, ops: [{ op: "org.member.remove", user_id: userId, organization_id: organization.id }] });
  };

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <Link to="/organizations" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回组织管理</Link>
          <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{organization.name || organization.id}</h1>
          <p className="font-mono text-[length:var(--text-table)] text-faint">{organization.id} · {orgKindText(organization.kind)} · {organization.enabled ? "启用中" : "已停用"} · 模型上限：{modelsText}{orgCostCenterDisplay(organization) !== null ? " · 成本中心：" + orgCostCenterDisplay(organization) : ""}</p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex items-center gap-2">
            <Button variant="outline" className="h-8.5" onClick={() => setOrgFormOpen(true)}>编辑组织</Button>
            <Button variant="ghost" className="h-8.5 text-warn" onClick={toggleOrg}>{organization.enabled ? "停用" : "启用"}</Button>
            <Button variant="ghost" className="h-8.5 text-warn" onClick={() => setPending({ title: "删除组织 " + organization.id, ops: [{ op: "org.delete", id: organization.id }], deleting: true })}>删除</Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricCard label="成员" value={String(data.summary.subject_count)} hint="organization_memberships（含停用）" />
        <MetricCard label="团队" value={String(data.summary.team_count)} hint="挂在本组织下的团队（含停用）" />
        <MetricCard label="项目" value={String(data.summary.project_count)} hint="团队下的项目（展示范围）" />
        <MetricCard label="组织归属密钥" value={String(data.summary.key_count)} hint={"启用中 " + data.summary.enabled_key_count + " · 显式组织或团队继承"} />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <div className="glass overflow-hidden rounded-card">
          <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
            <span className="text-[length:var(--text-section-title)] font-medium">成员</span>
            <div className="flex items-center gap-1">
              {canWriteMember ? <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-primary" onClick={() => { setEditingMember(null); setMemberFormOpen(true); }}>添加成员</Button> : null}
              {canInvite ? (
                <Button
                  variant="ghost"
                  className="h-7 px-2 text-[length:var(--text-section-title)] text-primary"
                  onClick={() => setInviteOpen(true)}
                  disabled={!organization.enabled}
                  title={!organization.enabled ? "组织已停用，不能发送邀请" : undefined}
                >
                  邀请成员
                </Button>
              ) : null}
            </div>
          </div>
          {data.members.length === 0 ? (
            <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">暂无成员</div>
          ) : (
            <div className="divide-y divide-border/60">
              {data.members.map((member) => (
                <div key={member.user_id} className="flex items-center justify-between gap-2 px-4.5 py-2.5 text-[length:var(--text-table)]">
                  <Link to={`/users/${encodeURIComponent(member.user_id)}`} className="text-primary hover:underline">{member.display_name || member.login_name || member.user_id}</Link>
                  <span className="flex items-center gap-1.5 text-muted-foreground">
                    {membershipRoleText(member.user_role)} · {member.enabled ? "启用" : "停用"}
                    {canWriteMember ? (
                      <>
                        <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)]" onClick={() => { setEditingMember({ user_id: member.user_id, role: member.user_role, enabled: member.enabled }); setMemberFormOpen(true); }}>改角色</Button>
                        <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)] text-warn" onClick={() => removeMember(member.user_id)}>移除</Button>
                      </>
                    ) : null}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="glass overflow-hidden rounded-card">
          <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">团队</div>
          {data.teams.length === 0 ? (
            <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">暂无团队</div>
          ) : (
            <div className="divide-y divide-border/60">
              {data.teams.map((team) => (
                <div key={team.id} className="flex items-center justify-between gap-2 px-4.5 py-2.5 text-[length:var(--text-table)]">
                  <Link to={`/teams/${encodeURIComponent(team.id)}`} className="text-primary hover:underline">{team.name || team.team_alias || team.id}</Link>
                  <span className="text-muted-foreground">{team.member_count} 人 · {team.project_count} 项目 · {team.key_count} 密钥</span>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      {canInvite ? (
        <div className="glass mt-4 overflow-hidden rounded-card">
          <div className="border-b border-border px-4.5 py-3">
            <div className="text-[length:var(--text-section-title)] font-medium">邀请记录</div>
            <div className="mt-0.5 text-[length:var(--text-table)] text-muted-foreground">
              邀请历史与投递状态独立于上方成员列表；一次性链接只在创建/重发响应中显示。
            </div>
          </div>
          {organization.enabled ? (
            <InvitationList
              mode="organization"
              invitations={invitations}
              loading={invLoading}
              error={invError}
              onRefresh={loadInvitations}
              teamNames={teamNameMap}
              onResend={(row) => resendOrgInvitation(organization.id, row.id)}
              onRevoke={(row) => revokeOrgInvitation(organization.id, row.id)}
              onRetry={(row) => retryOrgInvitation(organization.id, row.id)}
              emptyHint="邀请成员加入组织后，这里会显示待接受、投递与过期状态。"
            />
          ) : (
            <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">组织已停用，无法查看或创建邀请记录。</div>
          )}
        </div>
      ) : null}

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">项目</div>
        {data.projects.length === 0 ? (
          <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">暂无项目</div>
        ) : (
          <div className="divide-y divide-border/60">
            {data.projects.map((project) => (
              <div key={project.id} className="flex items-center justify-between gap-2 px-4.5 py-2.5 text-[length:var(--text-table)]">
                <Link to={`/projects/${encodeURIComponent(project.id)}`} className="text-primary hover:underline">{project.name || project.project_alias || project.id}</Link>
                <span className="text-muted-foreground">{project.team_name ?? project.team_id ?? "—"} · {project.key_count} 密钥</span>
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">组织归属密钥</div>
        {data.keys.length === 0 ? (
          <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">组织名下没有密钥</div>
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-9 px-4.5">密钥</TableHead>
                <TableHead>用户</TableHead>
                <TableHead>团队 / 项目</TableHead>
                <TableHead className="w-[80px]">状态</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.keys.map((key) => (
                <TableRow key={key.id} className="border-border/60">
                  <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{key.id}</TableCell>
                  <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">{key.user_id ?? (key.is_service_account ? "服务账号" : "—")}</TableCell>
                  <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">{key.team_id ?? "—"} / {key.project_id ?? "—"}</TableCell>
                  <TableCell><StatusBadge tone={keyStatusTone[key.status] ?? "off"}>{keyStatusText(key.status)}</StatusBadge></TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>

      <EntityQuotaCard
        scopes={[{ kind: "org", id: organization.id, label: organization.name || organization.id }]}
        canWrite={can("quota.write")}
        onChanged={load}
      />

      <div className="glass mt-4 rounded-card px-4.5 py-3.5">
        <div className="mb-2 flex items-center justify-between gap-2">
          <span className="text-[length:var(--text-section-title)] font-medium">近 7 天调用趋势</span>
          <span className="font-mono text-[length:var(--text-table)] text-muted-foreground">
            {data.usage.status === "ok"
              ? "近 30 天 " + (data.usage.calls_30d === null ? "—" : data.usage.calls_30d) + " 次 · 近 7 天 " + (data.usage.trend_7d ?? []).reduce((sum, point) => sum + point.calls, 0) + " 次"
              : "暂时无法计算"}
          </span>
        </div>
        {data.usage.status !== "ok" ? (
          <div className="text-[length:var(--text-table)] text-faint">
            趋势暂时无法计算：{data.usage.reason_text || "原因未知"}
          </div>
        ) : (
          (() => {
            const trend = data.usage.trend_7d ?? [];
            const max = Math.max(1, ...trend.map((point) => point.calls));
            return trend.length === 0 ? (
              <div className="text-[length:var(--text-table)] text-faint">近 7 天没有调用记录</div>
            ) : (
              <div className="flex h-16 items-end gap-1.5">
                {trend.map((point) => (
                  <div key={point.day} className="flex h-full min-w-0 flex-1 flex-col justify-end" title={`${point.day} · ${point.calls} 次`}>
                    <div
                      className="w-full rounded-sm bg-primary/70"
                      style={{ height: Math.max(Math.round((point.calls / max) * 100), point.calls > 0 ? 4 : 0) + "%" }}
                    />
                    <span className="mt-1 truncate text-center font-mono text-[length:var(--text-caption)] text-faint">
                      {point.day.slice(5)}
                    </span>
                  </div>
                ))}
              </div>
            );
          })()
        )}
      </div>

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>

      {canInvite ? (
        <InvitationDialog
          open={inviteOpen && organization.enabled}
          onOpenChange={setInviteOpen}
          mode="organization"
          targetId={organization.id}
          targetLabel={organization.name || organization.id}
          teamOptions={data.teams
            .filter((team) => team.enabled)
            .map((team) => ({ id: team.id, name: team.name || team.team_alias || team.id }))}
          onCreated={() => loadInvitations()}
        />
      ) : null}
      <OrganizationFormSheet
        open={orgFormOpen}
        onOpenChange={setOrgFormOpen}
        organization={organization}
        onSubmit={(ops, form) => { setOrgFormOpen(false); setPending({ title: "编辑组织 " + organization.id, ops, form }); }}
      />
      <MembershipFormSheet
        open={memberFormOpen}
        onOpenChange={setMemberFormOpen}
        mode="org"
        fixedOrgId={organization.id}
        editing={editingMember}
        onSubmit={(ops) => {
          setMemberFormOpen(false);
          setPending({ title: (editingMember ? "修改组织成员 " : "添加组织成员 ") + organization.id, ops });
        }}
      />
      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        form={pending?.form ?? null}
        onApplied={pending?.deleting ? () => { setPending(null); navigate("/organizations"); } : load}
      />
    </>
  );
}
