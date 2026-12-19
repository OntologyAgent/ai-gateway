import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { membershipRoleText } from "@/lib/identity";
import {
  fetchOrganizationDetail,
  orgKindText,
  type OrganizationDetailPayload,
} from "@/lib/organizations";

export function OrganizationDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const [data, setData] = useState<OrganizationDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchOrganizationDetail(id)
      .then((payload) => {
        setData(payload);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [id]);

  useEffect(() => {
    load();
  }, [load]);

  if (loading && !data) return <TableState kind="loading" title="读取组织详情…" />;
  if (error || !data) return <TableState kind="error" title="读取组织详情失败" description={error ?? ""} detail={error ?? ""} onRetry={load} />;
  const { organization } = data;
  return (
    <>
      <div className="mb-5.5">
        <Link to="/organizations" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回组织管理</Link>
        <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">
          {organization.name || organization.id}
        </h1>
        <p className="font-mono text-[length:var(--text-table)] text-faint">
          {organization.id} · {orgKindText(organization.kind)} · {organization.enabled ? "启用中" : "已停用"}
        </p>
      </div>

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricCard label="成员" value={String(data.members.length)} hint="organization_memberships" />
        <MetricCard label="团队" value={String(data.teams.length)} hint="挂在本组织下的团队" />
        <MetricCard label="项目" value={String(data.projects.length)} hint="团队下的项目" />
        <MetricCard label="组织归属密钥" value={String(data.keys.length)} hint="显式组织或团队继承" />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <div className="glass overflow-hidden rounded-card">
          <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">成员</div>
          {data.members.length === 0 ? (
            <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">暂无成员</div>
          ) : (
            <div className="divide-y divide-border/60">
              {data.members.map((member) => (
                <div key={member.user_id} className="flex items-center justify-between gap-2 px-4.5 py-2.5 text-[length:var(--text-table)]">
                  <Link to={`/users/${encodeURIComponent(member.user_id)}`} className="text-primary hover:underline">
                    {member.display_name || member.login_name || member.user_id}
                  </Link>
                  <span className="text-muted-foreground">
                    {membershipRoleText(member.user_role)} · {member.enabled ? "启用" : "停用"}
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
                  <Link to={`/teams/${encodeURIComponent(team.id)}`} className="text-primary hover:underline">
                    {team.name || team.team_alias || team.id}
                  </Link>
                  <span className="text-muted-foreground">
                    {team.member_count} 人 · {team.project_count} 项目 · {team.key_count} 密钥
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">项目</div>
        {data.projects.length === 0 ? (
          <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">暂无项目</div>
        ) : (
          <div className="divide-y divide-border/60">
            {data.projects.map((project) => (
              <div key={project.id} className="flex items-center justify-between gap-2 px-4.5 py-2.5 text-[length:var(--text-table)]">
                <Link to={`/projects/${encodeURIComponent(project.id)}`} className="text-primary hover:underline">
                  {project.name || project.project_alias || project.id}
                </Link>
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
                  <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">
                    {key.user_id ?? (key.is_service_account ? "服务账号" : "—")}
                  </TableCell>
                  <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">
                    {key.team_id ?? "—"} / {key.project_id ?? "—"}
                  </TableCell>
                  <TableCell><StatusBadge tone={key.enabled ? "ok" : "off"} /></TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>

      <EntityQuotaCard scopes={[{ kind: "org", id: organization.id }]} />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>
    </>
  );
}
