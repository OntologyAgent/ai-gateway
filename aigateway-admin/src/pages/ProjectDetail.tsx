import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityUsageTrend } from "@/components/app/EntityUsageTrend";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { keyStatusText, keyStatusTone } from "@/lib/keys";
import { ProjectFormSheet } from "@/components/app/ProjectFormSheet";
import { KeyFormSheet } from "@/components/app/KeyFormSheet";
import { OneTimeKeyCard } from "@/components/app/OneTimeKeyCard";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { fetchProjectDetail, fetchTeamDetail, type ProjectDetailPayload } from "@/lib/identity";
import { fetchOrganizationDetail } from "@/lib/organizations";
import { fetchGatewaySchema } from "@/lib/gateway";
import { resolveExpirySupported } from "@/lib/keys";
import { canManageKey, canManageProject, useCan, usePermissions } from "@/lib/permissions";
import {
  projectEnableBlocked,
  projectEnableHint,
  projectModelsText,
} from "@/lib/projectMaintenance";

type Pending = { title: string; ops: Record<string, unknown>[]; form?: { kind: string; values: Record<string, unknown> }; issuing?: boolean; label?: string; deleting?: boolean };

export function ProjectDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const can = useCan();
  const permissions = usePermissions();
  const [data, setData] = useState<ProjectDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [keyFormOpen, setKeyFormOpen] = useState(false);
  const [expirySupported, setExpirySupported] = useState<boolean | null>(null);
  const [teamModels, setTeamModels] = useState<string[] | null>(null);
  const [orgModels, setOrgModels] = useState<string[] | null>(null);
  const [issued, setIssued] = useState<{ secret: string; label: string } | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchProjectDetail(id)
      .then((payload) => {
        setData(payload);
        setError(null);
        const { team_id: teamId, organization_id: orgId } = payload.project;
        if (teamId) {
          fetchTeamDetail(teamId)
            .then((teamPayload) => setTeamModels(teamPayload.team.models ?? null))
            .catch(() => setTeamModels(null));
        } else {
          setTeamModels(null);
        }
        if (orgId) {
          fetchOrganizationDetail(orgId)
            .then((orgPayload) => setOrgModels(orgPayload.organization.models ?? null))
            .catch(() => setOrgModels(null));
        } else {
          setOrgModels(null);
        }
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [id]);

  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    if (!keyFormOpen) return;
    // 探测被拒/失败不误报缺列：取不到结构报告时按可用兜底，由预览时的网关校验给真实原因
    fetchGatewaySchema()
      .then((state) => setExpirySupported(resolveExpirySupported(state, null) ?? true))
      .catch(() => setExpirySupported(true));
  }, [keyFormOpen]);

  if (loading && !data) return <TableState kind="loading" title="读取项目详情…" />;
  if (error || !data) return <TableState kind="error" title="读取项目详情失败" description={error ?? ""} detail={error ?? ""} onRetry={load} />;
  const { project } = data;
  const canWrite = can("project.write") && canManageProject(permissions, project.organization_id, project.team_id);
  const canKeyWrite = can("key.write") && canManageKey(permissions, project.organization_id, project.team_id);

  const toggle = () => {
    if (project.enabled) {
      setPending({ title: "停用项目 " + project.id, ops: [{ op: "project.disable", id: project.id }] });
      return;
    }
    if (!project.team_id) return;
    setPending({
      title: "启用项目 " + project.id,
      ops: [{
        op: "project.upsert", id: project.id, team_id: project.team_id,
        project_alias: project.project_alias ?? null, name: project.name ?? null,
        description: project.description ?? null, enabled: true,
      }],
    });
  };

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <Link to="/projects" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回项目列表</Link>
          <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{project.name || project.project_alias || project.id}</h1>
          <p className="font-mono text-[length:var(--text-table)] text-faint">
            {project.id} ·{" "}
            {project.team_id ? (
              <Link to={`/teams/${encodeURIComponent(project.team_id)}`} className="text-primary hover:underline">{project.team_name ?? project.team_id}</Link>
            ) : "未归属团队"}{" "}· {project.organization_id ?? "—"}
            {" · 模型限制：" + projectModelsText(project.models)}
          </p>
          {projectEnableHint(project) ? (
            <p className="mt-1 text-[length:var(--text-caption)] text-warn">{projectEnableHint(project)}</p>
          ) : null}
        </div>
        {canWrite ? (
          <div className="ml-auto flex items-center gap-2">
            {canKeyWrite && project.team_id ? (
              <Button variant="outline" className="h-8.5" onClick={() => setKeyFormOpen(true)}>签发项目密钥</Button>
            ) : null}
            <Button variant="outline" className="h-8.5" onClick={() => setFormOpen(true)}>编辑项目</Button>
            <Button
              variant="ghost"
              className="h-8.5 text-warn disabled:cursor-not-allowed disabled:opacity-45"
              disabled={projectEnableBlocked(project)}
              title={projectEnableHint(project) || undefined}
              onClick={toggle}
            >
              {project.enabled ? "停用" : "启用"}
            </Button>
            <Button variant="ghost" className="h-8.5 text-warn" onClick={() => setPending({ title: "删除项目 " + project.id, ops: [{ op: "project.delete", id: project.id }], deleting: true })}>删除</Button>
          </div>
        ) : null}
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
            <Link to={`/teams/${encodeURIComponent(project.team_id)}`} className="text-[length:var(--text-table)] text-primary hover:underline">查看团队</Link>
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
                  <TableCell><StatusBadge tone={keyStatusTone[key.status] ?? "off"}>{keyStatusText(key.status)}</StatusBadge></TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>

      <EntityUsageTrend kind="project" id={project.id} />
      <EntityQuotaCard
        scopes={[{ kind: "project", id: project.id, label: project.name || project.project_alias || project.id }]}
        canWrite={can("quota.write")}
        onChanged={load}
      />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>

      <ProjectFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        project={project}
        onSubmit={(ops) => { setFormOpen(false); setPending({ title: "编辑项目 " + project.id, ops }); }}
      />
      <KeyFormSheet
        open={keyFormOpen}
        onOpenChange={setKeyFormOpen}
        expirySupported={expirySupported}
        initialGrantType="service_account"
        fixedTeamId={project.team_id ?? undefined}
        fixedProjectId={project.id}
        modelLimits={{ project: project.models ?? null, team: teamModels, org: orgModels }}
        onSubmit={(ops, form) => {
          const label = "项目 " + project.id + " 服务账号";
          setKeyFormOpen(false);
          setPending({ title: "签发密钥 · " + label, ops, form, issuing: true, label });
        }}
      />
      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        form={pending?.form ?? null}
        onApplied={pending?.deleting ? () => { setPending(null); navigate("/projects"); } : load}
        onSecret={pending?.issuing ? (secret) => setIssued({ secret, label: pending.label ?? "" }) : undefined}
      />
      <OneTimeKeyCard issued={issued} onClose={() => setIssued(null)} />
    </>
  );
}
