import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { ProjectFormSheet } from "@/components/app/ProjectFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { BatchActionBar } from "@/components/app/BatchActionBar";
import { canCreateProject, canManageProject, usePermissions } from "@/lib/permissions";
import { fetchProjects, type IdentityProject } from "@/lib/identity";
import { selectedRows, toggleAllSelection, toggleSelection } from "@/lib/batch";
import {
  projectEnableBlocked,
  projectEnableHint,
  projectFilterParams,
  projectModelsText,
} from "@/lib/projectMaintenance";

type Pending = { title: string; ops: Record<string, unknown>[] };

export function Projects() {
  const permissions = usePermissions();
  const [rows, setRows] = useState<IdentityProject[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [q, setQ] = useState("");
  const [teamFilter, setTeamFilter] = useState("");
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<IdentityProject | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());

  const load = useCallback(() => {
    setSelected(new Set());
    setLoading(true);
    fetchProjects(projectFilterParams({ q, team: teamFilter }))
      .then((payload) => { setRows(payload.projects); setError(null); })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [q, teamFilter]);

  useEffect(() => { load(); }, [load]);

  const toggle = (project: IdentityProject) => {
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

  const canManageRow = (project: IdentityProject) =>
    canManageProject(permissions, project.organization_id, project.team_id);
  const selectableRows = rows.filter((project) => canManageRow(project));

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">项目管理</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            项目属于团队，是密钥与用量的子范围。点击项目查看所属团队与项目下密钥。
          </p>
        </div>
        {canCreateProject(permissions) ? (
          <div className="ml-auto flex gap-2">
            <Button className="h-8.5 bg-primary" onClick={() => { setEditing(null); setFormOpen(true); }} disabled={loading || error !== null}>
              <Plus animated={false} className="mr-1.5 size-3.5" /> 新建项目
            </Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-2.5">
        <Input className="h-8 w-[240px]" placeholder="搜索项目编号 / 名称 / 别名" value={q} onChange={(event) => setQ(event.target.value)} />
        <Input className="h-8 w-[180px] font-mono" placeholder="按团队 id 筛选" value={teamFilter} onChange={(event) => setTeamFilter(event.target.value)} />
        <span className="ml-auto text-[length:var(--text-table)] text-muted-foreground">共 {loading ? "—" : rows.length} 个项目</span>
      </div>

      <BatchActionBar
        count={selected.size}
        onClear={() => setSelected(new Set())}
        actions={[
          {
            label: "批量停用",
            tone: "warn" as const,
            onClick: () => {
              const picked = selectedRows(rows, selected).filter((row) => row.enabled && canManageRow(row));
              if (picked.length) setPending({ title: "批量停用 " + picked.length + " 个项目", ops: picked.map((row) => ({ op: "project.disable", id: row.id })) });
            },
          },
          {
            label: "批量启用",
            onClick: () => {
              const picked = selectedRows(rows, selected).filter((row) => !row.enabled && row.team_id && canManageRow(row));
              if (picked.length) setPending({
                title: "批量启用 " + picked.length + " 个项目",
                ops: picked.map((row) => ({
                  op: "project.upsert", id: row.id, team_id: row.team_id,
                  project_alias: row.project_alias ?? null, name: row.name ?? null,
                  description: row.description ?? null, enabled: true,
                })),
              });
            },
          },
        ].filter((action) => selectedRows(rows, selected).some((row) => canManageRow(row) && (action.label === "批量停用" ? row.enabled : !row.enabled && Boolean(row.team_id))))}
      />

      <div className="glass overflow-hidden rounded-card">
        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          <TableState kind="error" title="读取项目失败" description={error} detail={error} onRetry={load} />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="没有匹配的项目。" description="点右上角「新建项目」创建第一个项目，或调整筛选条件。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="w-[36px] px-3">
                    {selectableRows.length > 0 ? (
                      <input
                        type="checkbox"
                        aria-label="全选项目"
                        className="size-3.5 accent-[var(--color-primary)]"
                        checked={selectableRows.length > 0 && selectableRows.every((p) => selected.has(p.id))}
                        onChange={(e) => setSelected(toggleAllSelection(selected, selectableRows.map((p) => p.id), e.target.checked))}
                      />
                    ) : null}
                  </TableHead>
                  <TableHead className="h-10 px-4.5">项目</TableHead>
                  <TableHead>所属团队</TableHead>
                  <TableHead className="w-[80px]">所属组织</TableHead>
                  <TableHead className="w-[150px]">模型限制</TableHead>
                  <TableHead className="w-[80px] text-right">密钥数</TableHead>
                  <TableHead className="w-[92px]">状态</TableHead>
                  <TableHead className="w-[130px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((project) => (
                  <TableRow key={project.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-3 py-3">
                      {canManageProject(permissions, project.organization_id, project.team_id) ? (
                        <input
                          type="checkbox"
                          aria-label={"选择项目 " + project.id}
                          className="size-3.5 accent-[var(--color-primary)]"
                          checked={selected.has(project.id)}
                          onChange={(e) => setSelected(toggleSelection(selected, project.id, e.target.checked))}
                        />
                      ) : null}
                    </TableCell>
                    <TableCell className="px-4.5 py-3">
                      <Link to={`/projects/${encodeURIComponent(project.id)}`} className="text-[length:var(--text-page-desc)] font-medium text-primary hover:underline">
                        {project.name || project.project_alias || project.id}
                      </Link>
                      <div className="font-mono text-[length:var(--text-mono)] text-faint">{project.id}</div>
                      {projectEnableHint(project) ? (
                        <div className="mt-1 text-[length:var(--text-caption)] text-warn">{projectEnableHint(project)}</div>
                      ) : null}
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{project.team_name ?? project.team_id ?? "未归属团队"}</TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{project.organization_id ?? "—"}</TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{projectModelsText(project.models)}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-table)] tabular-nums">{project.key_count}</TableCell>
                    <TableCell><StatusBadge tone={project.enabled ? "ok" : "off"} /></TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canManageProject(permissions, project.organization_id, project.team_id) ? (
                        <>
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary" onClick={() => { setEditing(project); setFormOpen(true); }}>编辑</Button>
                          <Button
                            variant="ghost"
                            className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-warn disabled:cursor-not-allowed disabled:opacity-45"
                            disabled={projectEnableBlocked(project)}
                            title={projectEnableHint(project) || undefined}
                            onClick={() => toggle(project)}
                          >
                            {project.enabled ? "停用" : "启用"}
                          </Button>
                        </>
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <ProjectFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        project={editing}
        onSubmit={(ops) => {
          const title = editing ? "编辑项目 " + editing.id : "新建项目";
          setFormOpen(false);
          setPending({ title, ops });
        }}
      />
      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={load}
      />
    </>
  );
}
