import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TeamFormSheet } from "@/components/app/TeamFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { BatchActionBar } from "@/components/app/BatchActionBar";
import { canManageTeam, usePermissions } from "@/lib/permissions";
import { fetchTeams, identityErrorText, type IdentityTeam } from "@/lib/identity";
import { selectedRows, toggleAllSelection, toggleSelection } from "@/lib/batch";

type Pending = { title: string; ops: Record<string, unknown>[] };
type LoadError = { code?: string; message: string };

export function Teams() {
  const permissions = usePermissions();
  const canCreateTeam = canManageTeam(permissions);
  const [rows, setRows] = useState<IdentityTeam[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [q, setQ] = useState("");
  const [orgFilter, setOrgFilter] = useState("");
  const [memberFilter, setMemberFilter] = useState("");
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<IdentityTeam | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());

  const load = useCallback(() => {
    setSelected(new Set());
    setLoading(true);
    fetchTeams({ q: q.trim(), org: orgFilter.trim() || undefined, member: memberFilter.trim() || undefined })
      .then((payload) => { setRows(payload.teams); setError(null); })
      .catch((e: unknown) => {
        const err = e as { code?: string; message?: string };
        setError({ code: err.code, message: err.message || "读取团队失败" });
      })
      .finally(() => setLoading(false));
  }, [q, orgFilter, memberFilter]);

  useEffect(() => { load(); }, [load]);

  const errorText = identityErrorText(error?.code);
  const errorTitle = errorText ? errorText[0] : "读取团队失败";
  const errorDescription = errorText ? errorText[1] : (error?.message ?? "");

  const toggle = (team: IdentityTeam) => {
    if (team.enabled) setPending({ title: "停用团队 " + team.id, ops: [{ op: "team.disable", id: team.id }] });
    else setPending({ title: "启用团队 " + team.id, ops: [{ op: "team.enable", id: team.id }] });
  };

  const selectableTeams = rows.filter((team) => canManageTeam(permissions, team.organization_id));

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">团队管理</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            团队是核心授权单元：可挂组织或独立存在，拥有成员、项目与团队密钥。点击团队查看成员、项目与活动。
          </p>
        </div>
        {canCreateTeam ? (
          <div className="ml-auto flex gap-2">
            <Button className="h-8.5 bg-primary" onClick={() => { setEditing(null); setFormOpen(true); }} disabled={loading || error !== null}>
              <Plus animated={false} className="mr-1.5 size-3.5" /> 新建团队
            </Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-2.5">
        <Input className="h-8 w-[240px]" placeholder="搜索团队编号 / 名称 / 别名" value={q} onChange={(event) => setQ(event.target.value)} />
        <Input className="h-8 w-[180px] font-mono" placeholder="按组织 id 筛选" value={orgFilter} onChange={(event) => setOrgFilter(event.target.value)} />
        <Input className="h-8 w-[180px] font-mono" placeholder="按成员编号筛选" value={memberFilter} onChange={(event) => setMemberFilter(event.target.value)} />
        <span className="ml-auto text-[length:var(--text-table)] text-muted-foreground">共 {loading ? "—" : rows.length} 个团队</span>
      </div>

      <BatchActionBar
        count={selected.size}
        onClear={() => setSelected(new Set())}
        actions={[
          {
            label: "批量停用",
            tone: "warn" as const,
            onClick: () => {
              const picked = selectedRows(rows, selected).filter((t) => t.enabled && canManageTeam(permissions, t.organization_id));
              if (picked.length) setPending({ title: "批量停用 " + picked.length + " 个团队", ops: picked.map((t) => ({ op: "team.disable", id: t.id })) });
            },
          },
          {
            label: "批量启用",
            onClick: () => {
              const picked = selectedRows(rows, selected).filter((t) => !t.enabled && canManageTeam(permissions, t.organization_id));
              if (picked.length) setPending({ title: "批量启用 " + picked.length + " 个团队", ops: picked.map((t) => ({ op: "team.enable", id: t.id })) });
            },
          },
        ].filter((action) => selectedRows(rows, selected).some((t) => canManageTeam(permissions, t.organization_id) && (action.label === "批量停用" ? t.enabled : !t.enabled)))}
      />

      <div className="glass overflow-hidden rounded-card">
        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          <TableState kind="error" title={errorTitle} description={errorDescription} detail={errorDescription} onRetry={load} />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="没有匹配的团队。" description="点右上角「新建团队」创建第一支团队，或调整筛选条件。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="w-[36px] px-3">
                    {selectableTeams.length > 0 ? (
                      <input
                        type="checkbox"
                        aria-label="全选团队"
                        className="size-3.5 accent-[var(--color-primary)]"
                        checked={selectableTeams.length > 0 && selectableTeams.every((t) => selected.has(t.id))}
                        onChange={(e) => setSelected(toggleAllSelection(selected, selectableTeams.map((t) => t.id), e.target.checked))}
                      />
                    ) : null}
                  </TableHead>
                  <TableHead className="h-10 px-4.5">团队</TableHead>
                  <TableHead>所属组织</TableHead>
                  <TableHead className="w-[80px] text-right">成员数</TableHead>
                  <TableHead className="w-[80px] text-right">项目数</TableHead>
                  <TableHead className="w-[80px] text-right">密钥数</TableHead>
                  <TableHead className="w-[92px]">状态</TableHead>
                  <TableHead className="w-[130px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((team) => (
                  <TableRow key={team.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-3 py-3">
                      {canManageTeam(permissions, team.organization_id) ? (
                        <input
                          type="checkbox"
                          aria-label={"选择团队 " + team.id}
                          className="size-3.5 accent-[var(--color-primary)]"
                          checked={selected.has(team.id)}
                          onChange={(e) => setSelected(toggleSelection(selected, team.id, e.target.checked))}
                        />
                      ) : null}
                    </TableCell>
                    <TableCell className="px-4.5 py-3">
                      <Link to={`/teams/${encodeURIComponent(team.id)}`} className="text-[length:var(--text-page-desc)] font-medium text-primary hover:underline">
                        {team.name || team.team_alias || team.id}
                      </Link>
                      <div className="font-mono text-[length:var(--text-mono)] text-faint">{team.id}</div>
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{team.organization_name || team.organization_id || "独立团队"}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-table)] tabular-nums">{team.member_count}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-table)] tabular-nums">{team.project_count}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-table)] tabular-nums">{team.key_count}</TableCell>
                    <TableCell><StatusBadge tone={team.enabled ? "ok" : "off"} /></TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canManageTeam(permissions, team.organization_id) ? (
                        <>
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary" onClick={() => { setEditing(team); setFormOpen(true); }}>编辑</Button>
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-warn" onClick={() => toggle(team)}>{team.enabled ? "停用" : "启用"}</Button>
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

      <TeamFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        team={editing}
        onSubmit={(ops) => {
          const title = editing ? "编辑团队 " + editing.id : "新建团队";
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
