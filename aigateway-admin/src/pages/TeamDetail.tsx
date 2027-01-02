import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityUsageTrend } from "@/components/app/EntityUsageTrend";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { QuotaFormSheet } from "@/components/app/QuotaFormSheet";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { keyStatusText, keyStatusTone } from "@/lib/keys";
import { TeamFormSheet } from "@/components/app/TeamFormSheet";
import { MembershipFormSheet } from "@/components/app/MembershipFormSheet";
import { ProjectFormSheet } from "@/components/app/ProjectFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { InvitationDialog } from "@/components/app/InvitationDialog";
import { InvitationList } from "@/components/app/InvitationList";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { fetchTeamDetail, identityErrorText, membershipRoleText, quotaLimitText, type TeamDetailPayload } from "@/lib/identity";
import { formatMicrosAmount } from "@/lib/money";
import { fetchQuotas, type QuotaPolicyRow } from "@/lib/v12";
import { canManageProject, canManageTeam, canManageTeamInvites, canManageTeamMembers, useCan, usePermissions } from "@/lib/permissions";
import {
  fetchTeamInvitations,
  invitationErrorTextFrom,
  resendTeamInvitation,
  retryTeamInvitation,
  revokeTeamInvitation,
  type InvitationRow,
} from "@/lib/invitations";

type Pending = { title: string; ops: Record<string, unknown>[]; deleting?: boolean };
type LoadError = { code?: string; message: string };

export function TeamDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const can = useCan();
  const permissions = usePermissions();
  const [data, setData] = useState<TeamDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [teamFormOpen, setTeamFormOpen] = useState(false);
  const [memberFormOpen, setMemberFormOpen] = useState(false);
  const [editingMember, setEditingMember] = useState<{ user_id: string; role: string; enabled?: boolean } | null>(null);
  const [projectFormOpen, setProjectFormOpen] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [invitations, setInvitations] = useState<InvitationRow[]>([]);
  const [invLoading, setInvLoading] = useState(false);
  const [invError, setInvError] = useState<string | null>(null);
  const [inviteOpen, setInviteOpen] = useState(false);
  const canWriteQuota = can("quota.write");
  const [memberPolicies, setMemberPolicies] = useState<QuotaPolicyRow[] | null>(null);
  const [memberQuotaError, setMemberQuotaError] = useState<string | null>(null);
  const [quotaFormMember, setQuotaFormMember] = useState<{ user_id: string; label: string } | null>(null);
  const [quotaPending, setQuotaPending] = useState<Pending | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchTeamDetail(id)
      .then((payload) => { setData(payload); setError(null); })
      .catch((e: unknown) => {
        const err = e as { code?: string; message?: string };
        setError({ code: err.code, message: err.message || "读取团队详情失败" });
      })
      .finally(() => setLoading(false));
  }, [id]);

  const loadMemberQuotas = useCallback(() => {
    fetchQuotas()
      .then((payload) => {
        setMemberPolicies(payload.policies);
        setMemberQuotaError(null);
      })
      .catch((e: Error) => {
        setMemberPolicies([]);
        setMemberQuotaError(e.message);
      });
  }, []);

  const teamEnabled = data?.team.id === id && data.team.enabled === true;
  const canInvite = canManageTeamInvites(permissions, {
    teamEnabled: teamEnabled,
    members: data?.members ?? [],
    teamOrgId: data?.team.id === id ? (data.team.organization_id ?? null) : null,
  });

  const loadInvitations = useCallback(() => {
    if (!canInvite || !id || !teamEnabled) {
      setInvitations([]);
      setInvLoading(false);
      setInvError(null);
      return;
    }
    setInvLoading(true);
    fetchTeamInvitations(id)
      .then((rows) => { setInvitations(rows); setInvError(null); })
      .catch((e: unknown) => { setInvitations([]); setInvError(invitationErrorTextFrom(e)); })
      .finally(() => setInvLoading(false));
  }, [canInvite, id, teamEnabled]);

  useEffect(() => { load(); }, [load]);
  useEffect(() => { loadInvitations(); }, [loadInvitations]);
  useEffect(() => { loadMemberQuotas(); }, [loadMemberQuotas]);

  const errorText = identityErrorText(error?.code);
  const errorTitle = errorText ? errorText[0] : "读取团队详情失败";
  const errorDescription = errorText ? errorText[1] : (error?.message ?? "");

  if (loading && !data) return <TableState kind="loading" title="读取团队详情…" />;
  if (error || !data) return (<TableState kind="error" title={errorTitle} description={errorDescription} detail={error?.message ?? errorDescription} onRetry={load} />);
  const { team } = data;
  const orgLabel = team.organization_name || team.organization_id || "独立团队";
  const canWriteTeam = canManageTeam(permissions, team.organization_id);
  const canWriteProject = can("project.write") && canManageProject(permissions, team.organization_id, team.id);
  const canManageMembers = canManageTeamMembers(permissions, {
    teamEnabled: team.enabled,
    members: data.members,
    teamOrgId: team.organization_id,
  });

  const toggleTeam = () => {
    if (team.enabled) setPending({ title: "停用团队 " + team.id, ops: [{ op: "team.disable", id: team.id }] });
    else setPending({ title: "启用团队 " + team.id, ops: [{ op: "team.enable", id: team.id }] });
  };
  const removeMember = (userId: string) => {
    setPending({ title: "移除团队成员 " + userId, ops: [{ op: "team.member.remove", team_id: team.id, user_id: userId }] });
  };
  const memberScopeId = (userId: string) => team.id + ":" + userId;
  const memberPolicyOf = (userId: string) => (memberPolicies ?? []).find(
    (policy) => policy.scope_kind === "team_member" && policy.scope_id === memberScopeId(userId),
  ) ?? null;
  const amountLimitText = (micros: number | null) => {
    if (micros === null) return "继承";
    if (micros === -1) return "不限";
    if (micros === 0) return "禁止";
    return formatMicrosAmount(micros, "USD");
  };
  const openMemberQuotaForm = (userId: string, label: string) => {
    setQuotaFormMember({ user_id: userId, label });
  };
  const removeMemberQuota = (userId: string, label: string) => {
    setQuotaPending({
      title: "移除成员预算 · " + label,
      ops: [{ op: "quota.remove", scope_kind: "team_member", scope_id: memberScopeId(userId) }],
    });
  };

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <Link to="/teams" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回团队列表</Link>
          <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{team.name || team.team_alias || team.id}</h1>
          <p className="font-mono text-[length:var(--text-table)] text-faint">{team.id} · {orgLabel} · {team.enabled ? "启用中" : "已停用"}{team.models && team.models.length > 0 ? " · 模型限制：" + team.models.join("、") : ""}</p>
        </div>
        <div className="ml-auto flex items-center gap-2">
          {canWriteTeam ? (
            <>
              <Button variant="outline" className="h-8.5" onClick={() => setTeamFormOpen(true)}>编辑团队</Button>
              <Button variant="ghost" className="h-8.5 text-warn" onClick={toggleTeam}>{team.enabled ? "停用" : "启用"}</Button>
              <Button variant="ghost" className="h-8.5 text-warn" onClick={() => setPending({ title: "删除团队 " + team.id, ops: [{ op: "team.delete", id: team.id }], deleting: true })}>删除</Button>
            </>
          ) : null}
          {canWriteProject ? <Button className="h-8.5 bg-primary" onClick={() => setProjectFormOpen(true)}>新建项目</Button> : null}
        </div>
      </div>

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricCard label="成员" value={String(data.members.length)} hint="团队成员关系" />
        <MetricCard label="项目" value={String(data.projects.length)} hint="团队下的项目" />
        <MetricCard label="团队密钥" value={String(data.keys.length)} hint="team_id 归属本团队的密钥" />
        <MetricCard label="所属组织" value={orgLabel} hint="团队可独立或挂一个组织" />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <div className="glass overflow-hidden rounded-card">
          <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
            <span className="text-[length:var(--text-section-title)] font-medium">成员</span>
            <div className="flex items-center gap-1">
              {canManageMembers ? <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-primary" onClick={() => { setEditingMember(null); setMemberFormOpen(true); }}>添加成员</Button> : null}
              {canInvite ? (
                <Button
                  variant="ghost"
                  className="h-7 px-2 text-[length:var(--text-section-title)] text-primary"
                  onClick={() => setInviteOpen(true)}
                  disabled={!team.enabled}
                  title={!team.enabled ? "团队已停用，不能发送邀请" : undefined}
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
              {data.members.map((member) => {
                const label = member.display_name || member.login_name || member.user_id;
                const policy = memberPolicyOf(member.user_id);
                const quotaDisabledReason = !team.enabled
                  ? "团队已停用，不能配置成员预算"
                  : member.enabled ? null : "团队成员关系已停用，不能配置成员预算";
                return (
                <div key={member.user_id} className="flex flex-col gap-1 px-4.5 py-2.5 text-[length:var(--text-table)]">
                  <div className="flex items-center justify-between gap-2">
                    <Link to={`/users/${encodeURIComponent(member.user_id)}`} className="text-primary hover:underline">{label}</Link>
                    <span className="flex items-center gap-1.5 text-muted-foreground">
                      {membershipRoleText(member.role)} · {member.enabled ? "启用" : "停用"}
                      {canManageMembers ? (
                        <>
                          <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)]" onClick={() => { setEditingMember({ user_id: member.user_id, role: member.role, enabled: member.enabled }); setMemberFormOpen(true); }}>改角色</Button>
                          <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)] text-warn" onClick={() => removeMember(member.user_id)}>移除</Button>
                        </>
                      ) : null}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[length:var(--text-caption)] text-muted-foreground">
                    {member.spend_state === "unavailable" ? (
                      <span>花费暂时无法计算</span>
                    ) : (
                      <span>
                        花费 {formatMicrosAmount(member.spend_micros ?? 0, "USD")}（周期 {member.spend_period || "month"}）
                        {member.unpriced_tokens > 0 ? ` · 未计价令牌 ${member.unpriced_tokens}（未计入估算）` : ""}
                      </span>
                    )}
                    {member.budget_state === "unconfigured" ? (
                      <span>未配置预算</span>
                    ) : member.budget_state === "unavailable" ? (
                      <span>预算暂时无法读取</span>
                    ) : member.budget ? (
                      <span>
                        预算：请求 {quotaLimitText(member.budget.max_requests)} · 令牌 {quotaLimitText(member.budget.max_tokens)} · 金额{" "}
                        {member.budget.max_amount_micros === null
                          ? "继承"
                          : member.budget.max_amount_micros === -1
                            ? "不限"
                            : member.budget.max_amount_micros === 0
                              ? "禁止"
                              : formatMicrosAmount(member.budget.max_amount_micros, "USD")}
                        {member.spend_state === "unavailable" ? (
                          <> · 已用与余量暂时无法计算</>
                        ) : (
                          <>
                            {" "}· 已用 请求 {member.budget.usage?.requests ?? 0} · 令牌 {member.budget.usage?.tokens ?? 0} · 金额{" "}
                            {formatMicrosAmount(member.budget.usage?.spent_micros ?? 0, "USD")}
                            {" "}· 余量 请求 {member.budget.remaining?.requests ?? "—"} · 令牌 {member.budget.remaining?.tokens ?? "—"} · 金额{" "}
                            {member.budget.remaining?.spent_micros == null ? "—" : formatMicrosAmount(member.budget.remaining.spent_micros, "USD")}
                            {member.budget.over_by && (member.budget.over_by.requests > 0 || member.budget.over_by.tokens > 0 || member.budget.over_by.spent_micros > 0) ? (
                              <> · 超出 请求 {member.budget.over_by.requests} · 令牌 {member.budget.over_by.tokens} · 金额 {formatMicrosAmount(member.budget.over_by.spent_micros, "USD")}</>
                            ) : null}
                            {member.budget.used_percent !== null ? <> · 已用 {member.budget.used_percent}%</> : null}
                          </>
                        )}
                      </span>
                    ) : null}
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-2 text-[length:var(--text-caption)] text-faint">
                    {memberQuotaError ? (
                      <span>配额读不了</span>
                    ) : memberPolicies === null ? (
                      <span>正在读取成员预算…</span>
                    ) : policy ? (
                      policy.usage ? (
                        <span>
                          成员预算：请求 {policy.usage.requests} / {quotaLimitText(policy.max_requests)} · 令牌 {policy.usage.tokens} / {quotaLimitText(policy.max_tokens)} · 花费 {formatMicrosAmount(policy.usage.spent_micros, "USD")} / {amountLimitText(policy.max_amount_micros)}
                        </span>
                      ) : (
                        <span>用量暂时无法计算：{policy.usage_reason_text || "原因未知"}</span>
                      )
                    ) : (
                      <span>未配置预算</span>
                    )}
                    {canWriteQuota ? (
                      <span className="flex items-center gap-1">
                        {quotaDisabledReason ? <span className="text-warn">{quotaDisabledReason}</span> : null}
                        {policy ? (
                          <>
                            <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)]" disabled={quotaDisabledReason !== null} title={quotaDisabledReason ?? undefined} onClick={() => openMemberQuotaForm(member.user_id, label)}>编辑预算</Button>
                            <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)] text-warn" disabled={quotaDisabledReason !== null} title={quotaDisabledReason ?? undefined} onClick={() => removeMemberQuota(member.user_id, label)}>移除预算</Button>
                          </>
                        ) : (
                          <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)] text-primary" disabled={quotaDisabledReason !== null} title={quotaDisabledReason ?? undefined} onClick={() => openMemberQuotaForm(member.user_id, label)}>配置预算</Button>
                        )}
                      </span>
                    ) : null}
                  </div>
                </div>
                );
              })}
            </div>
          )}
        </div>

        <div className="glass overflow-hidden rounded-card">
          <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">项目</div>
          {data.projects.length === 0 ? (
            <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">暂无项目</div>
          ) : (
            <div className="divide-y divide-border/60">
              {data.projects.map((project) => (
                <div key={project.id} className="flex items-center justify-between gap-2 px-4.5 py-2.5 text-[length:var(--text-table)]">
                  <Link to={`/projects/${encodeURIComponent(project.id)}`} className="text-primary hover:underline">{project.name || project.project_alias || project.id}</Link>
                  <StatusBadge tone={project.enabled ? "ok" : "off"} />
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
          {team.enabled ? (
            <InvitationList
              mode="team"
              invitations={invitations}
              loading={invLoading}
              error={invError}
              onRefresh={loadInvitations}
              onResend={(row) => resendTeamInvitation(team.id, row.id)}
              onRevoke={(row) => revokeTeamInvitation(team.id, row.id)}
              onRetry={(row) => retryTeamInvitation(team.id, row.id)}
              emptyHint="邀请成员加入团队后，这里会显示待接受、投递与过期状态。"
            />
          ) : (
            <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">团队已停用，无法查看或创建邀请记录。</div>
          )}
        </div>
      ) : null}

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">团队密钥</div>
        {data.keys.length === 0 ? (
          <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">团队名下没有密钥</div>
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-9 px-4.5">密钥</TableHead>
                <TableHead>用户</TableHead>
                <TableHead>项目</TableHead>
                <TableHead className="w-[80px]">状态</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.keys.map((key) => (
                <TableRow key={key.id} className="border-border/60">
                  <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{key.id}</TableCell>
                  <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">{key.user_id ?? (key.is_service_account ? "服务账号" : "—")}</TableCell>
                  <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">{key.project_id ?? "—"}</TableCell>
                  <TableCell><StatusBadge tone={keyStatusTone[key.status] ?? "off"}>{keyStatusText(key.status)}</StatusBadge></TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>

      <EntityUsageTrend kind="team" id={team.id} />
      <EntityQuotaCard
        scopes={[{ kind: "team", id: team.id, label: team.name || team.team_alias || team.id }]}
        canWrite={can("quota.write")}
        onChanged={() => { load(); loadMemberQuotas(); }}
      />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>

      {canInvite ? (
        <InvitationDialog
          open={inviteOpen && team.enabled}
          onOpenChange={setInviteOpen}
          mode="team"
          targetId={team.id}
          targetLabel={team.name || team.team_alias || team.id}
          onCreated={() => loadInvitations()}
        />
      ) : null}
      <TeamFormSheet
        open={teamFormOpen}
        onOpenChange={setTeamFormOpen}
        team={team}
        onSubmit={(ops) => { setTeamFormOpen(false); setPending({ title: "编辑团队 " + team.id, ops }); }}
      />
      <MembershipFormSheet
        open={memberFormOpen}
        onOpenChange={setMemberFormOpen}
        mode="team"
        fixedTeamId={team.id}
        editing={editingMember}
        onSubmit={(ops) => { setMemberFormOpen(false); setPending({ title: (editingMember ? "修改团队成员 " : "添加团队成员 ") + team.id, ops }); }}
      />
      <ProjectFormSheet
        open={projectFormOpen}
        onOpenChange={setProjectFormOpen}
        project={null}
        fixedTeamId={team.id}
        onSubmit={(ops) => { setProjectFormOpen(false); setPending({ title: "在团队下新建项目", ops }); }}
      />
      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={pending?.deleting ? () => { setPending(null); navigate("/teams"); } : load}
      />
      <QuotaFormSheet
        open={quotaFormMember !== null}
        onOpenChange={(open) => { if (!open) setQuotaFormMember(null); }}
        scopes={quotaFormMember ? [{ kind: "team_member", id: memberScopeId(quotaFormMember.user_id), label: quotaFormMember.label }] : []}
        policies={memberPolicies ?? []}
        initialScopeKey={quotaFormMember ? "team_member:" + memberScopeId(quotaFormMember.user_id) : undefined}
        onSubmit={(ops) => {
          const member = quotaFormMember;
          setQuotaFormMember(null);
          setQuotaPending({ title: "配置成员预算 · " + (member?.label ?? ""), ops });
        }}
      />
      <PlanApplyDialog
        open={quotaPending !== null}
        onOpenChange={(open) => { if (!open) setQuotaPending(null); }}
        title={quotaPending?.title ?? ""}
        ops={quotaPending?.ops ?? null}
        onApplied={() => { setQuotaPending(null); load(); loadMemberQuotas(); }}
      />
    </>
  );
}
