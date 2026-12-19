import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityUsageTrend } from "@/components/app/EntityUsageTrend";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { fetchTeamDetail, membershipRoleText, type TeamDetailPayload } from "@/lib/identity";

export function TeamDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const [data, setData] = useState<TeamDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchTeamDetail(id)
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

  if (loading && !data) return <TableState kind="loading" title="读取团队详情…" />;
  if (error || !data) return <TableState kind="error" title="读取团队详情失败" description={error ?? ""} detail={error ?? ""} onRetry={load} />;
  const { team } = data;
  return (
    <>
      <div className="mb-5.5">
        <Link to="/teams" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回团队列表</Link>
        <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{team.name || team.team_alias || team.id}</h1>
        <p className="font-mono text-[length:var(--text-table)] text-faint">
          {team.id} · {team.organization_id ?? "独立团队"} · {team.enabled ? "启用中" : "已停用"}
        </p>
      </div>

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricCard label="成员" value={String(data.members.length)} hint="团队成员关系" />
        <MetricCard label="项目" value={String(data.projects.length)} hint="团队下的项目" />
        <MetricCard label="团队密钥" value={String(data.keys.length)} hint="team_id 归属本团队的密钥" />
        <MetricCard label="所属组织" value={team.organization_id ?? "独立"} hint="团队可独立或挂一个组织" />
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
                  <span className="text-muted-foreground">{membershipRoleText(member.role)} · {member.enabled ? "启用" : "停用"}</span>
                </div>
              ))}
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
                  <Link to={`/projects/${encodeURIComponent(project.id)}`} className="text-primary hover:underline">
                    {project.name || project.project_alias || project.id}
                  </Link>
                  <StatusBadge tone={project.enabled ? "ok" : "off"} />
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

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
                  <TableCell><StatusBadge tone={key.enabled ? "ok" : "off"} /></TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>

      <EntityUsageTrend kind="team" id={team.id} />

      <EntityQuotaCard scopes={[{ kind: "team", id: team.id }]} />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>
    </>
  );
}
