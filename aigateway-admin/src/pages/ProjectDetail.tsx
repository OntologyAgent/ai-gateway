import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityUsageTrend } from "@/components/app/EntityUsageTrend";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { fetchProjectDetail, type ProjectDetailPayload } from "@/lib/identity";

export function ProjectDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const [data, setData] = useState<ProjectDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchProjectDetail(id)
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

  if (loading && !data) return <TableState kind="loading" title="读取项目详情…" />;
  if (error || !data) return <TableState kind="error" title="读取项目详情失败" description={error ?? ""} detail={error ?? ""} onRetry={load} />;
  const { project } = data;
  return (
    <>
      <div className="mb-5.5">
        <Link to="/projects" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回项目列表</Link>
        <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{project.name || project.project_alias || project.id}</h1>
        <p className="font-mono text-[length:var(--text-table)] text-faint">
          {project.id} ·{" "}
          {project.team_id ? (
            <Link to={`/teams/${encodeURIComponent(project.team_id)}`} className="text-primary hover:underline">
              {project.team_name ?? project.team_id}
            </Link>
          ) : (
            "未归属团队"
          )}{" "}
          · {project.organization_id ?? "—"}
        </p>
      </div>

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricCard label="项目密钥" value={String(data.keys.length)} hint="project_id 归属本项目的密钥" />
        <MetricCard label="所属团队" value={project.team_name ?? project.team_id ?? "—"} hint="项目属于且只属于一个团队" />
        <MetricCard label="所属组织" value={project.organization_id ?? "—"} hint="团队所属组织" />
        <MetricCard label="状态" value={project.enabled ? "启用中" : "已停用"} hint={project.description || "知识库、产品线等子范围"} />
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">项目密钥</span>
          {project.team_id ? (
            <Link to={`/teams/${encodeURIComponent(project.team_id)}`} className="text-[length:var(--text-table)] text-primary hover:underline">
              查看团队
            </Link>
          ) : null}
        </div>
        {data.keys.length === 0 ? (
          <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">项目名下没有密钥</div>
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-9 px-4.5">密钥</TableHead>
                <TableHead>用户</TableHead>
                <TableHead>团队</TableHead>
                <TableHead className="w-[80px]">状态</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.keys.map((key) => (
                <TableRow key={key.id} className="border-border/60">
                  <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{key.id}</TableCell>
                  <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">{key.user_id ?? (key.is_service_account ? "服务账号" : "—")}</TableCell>
                  <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">{key.team_id ?? "—"}</TableCell>
                  <TableCell><StatusBadge tone={key.enabled ? "ok" : "off"} /></TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>

      <EntityUsageTrend kind="project" id={project.id} />

      <EntityQuotaCard scopes={[{ kind: "project", id: project.id }]} />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>
    </>
  );
}
