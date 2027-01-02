import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { UserFormSheet } from "@/components/app/UserFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { BatchActionBar } from "@/components/app/BatchActionBar";
import { useCan } from "@/lib/permissions";
import { fetchUsers, identityErrorText, userDisplayName, userStatusText, type IdentityUser } from "@/lib/identity";
import { selectedRows, toggleAllSelection, toggleSelection } from "@/lib/batch";

type Pending = { title: string; ops: Record<string, unknown>[] };
type LoadError = { code?: string; message: string };

export function Users() {
  const can = useCan();
  const canWrite = can("user.write");
  const [rows, setRows] = useState<IdentityUser[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [q, setQ] = useState("");
  const [status, setStatus] = useState("");
  const [team, setTeam] = useState("");
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<IdentityUser | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());

  const load = useCallback(() => {
    setSelected(new Set());
    setLoading(true);
    fetchUsers({ q: q.trim(), status, team: team.trim() })
      .then((payload) => {
        setRows(payload.users);
        setError(null);
      })
      .catch((e: unknown) => {
        const err = e as { code?: string; message?: string };
        setError({ code: err.code, message: err.message || "读取用户失败" });
      })
      .finally(() => setLoading(false));
  }, [q, status, team]);

  useEffect(() => {
    load();
  }, [load]);

  const errorText = identityErrorText(error?.code);
  const errorTitle = errorText ? errorText[0] : "读取用户失败";
  const errorDescription = errorText ? errorText[1] : (error?.message ?? "");

  const toggle = (user: IdentityUser) => {
    if (user.enabled && user.status !== "disabled") {
      setPending({ title: "停用用户 " + user.id, ops: [{ op: "user.disable", id: user.id }] });
    } else {
      setPending({ title: "启用用户 " + user.id, ops: [{ op: "user.enable", id: user.id }] });
    }
  };

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">用户管理</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            内部用户是全局身份：可加入多个组织与团队，密钥与花费按用户归属汇总。点击用户查看成员关系、名下密钥与活动。
          </p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex gap-2">
            <Button className="h-8.5 bg-primary" onClick={() => { setEditing(null); setFormOpen(true); }} disabled={loading || error !== null}>
              <Plus animated={false} className="mr-1.5 size-3.5" /> 新建用户
            </Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-2.5">
        <Input className="h-8 w-[240px]" placeholder="搜索编号 / 登录名 / 展示名" value={q} onChange={(event) => setQ(event.target.value)} />
        <select className="h-8 rounded-md border border-border bg-transparent px-2 text-[length:var(--text-control)]" value={status} onChange={(event) => setStatus(event.target.value)}>
          <option value="">全部状态</option>
          <option value="active">启用中</option>
          <option value="invited">待激活</option>
          <option value="disabled">已停用</option>
        </select>
        <Input
          className="h-8 w-[200px]"
          placeholder="按团队编号筛选"
          value={team}
          onChange={(event) => setTeam(event.target.value)}
        />
        <span className="ml-auto text-[length:var(--text-table)] text-muted-foreground">共 {loading ? "—" : rows.length} 个用户</span>
      </div>

      {canWrite ? (
        <BatchActionBar
          count={selected.size}
          onClear={() => setSelected(new Set())}
          actions={[
            {
              label: "批量停用",
              tone: "warn" as const,
              onClick: () => {
                const picked = selectedRows(rows, selected).filter((u) => u.enabled && u.status !== "disabled");
                if (picked.length) setPending({ title: "批量停用 " + picked.length + " 个用户", ops: picked.map((u) => ({ op: "user.disable", id: u.id })) });
              },
            },
            {
              label: "批量启用",
              onClick: () => {
                const picked = selectedRows(rows, selected).filter((u) => !u.enabled || u.status === "disabled");
                if (picked.length) setPending({ title: "批量启用 " + picked.length + " 个用户", ops: picked.map((u) => ({ op: "user.enable", id: u.id })) });
              },
            },
          ].filter((action) => {
            if (action.label === "批量停用") return selectedRows(rows, selected).some((u) => u.enabled && u.status !== "disabled");
            return selectedRows(rows, selected).some((u) => !u.enabled || u.status === "disabled");
          })}
        />
      ) : null}

      <div className="glass overflow-hidden rounded-card">
        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          <TableState kind="error" title={errorTitle} description={errorDescription} detail={error?.message ?? errorDescription} onRetry={load} />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="没有匹配的用户。" description="点右上角「新建用户」创建第一用户，或调整筛选条件。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  {canWrite ? (
                    <TableHead className="w-[36px] px-3">
                      <input
                        type="checkbox"
                        aria-label="全选用户"
                        className="size-3.5 accent-[var(--color-primary)]"
                        checked={rows.length > 0 && rows.every((u) => selected.has(u.id))}
                        onChange={(e) => setSelected(toggleAllSelection(selected, rows.map((u) => u.id), e.target.checked))}
                      />
                    </TableHead>
                  ) : null}
                  <TableHead className="h-10 px-4.5">用户</TableHead>
                  <TableHead className="w-[80px]">类型</TableHead>
                  <TableHead>组织</TableHead>
                  <TableHead>团队</TableHead>
                  <TableHead className="w-[140px] text-right">密钥数（启用中/合计）</TableHead>
                  <TableHead className="w-[92px]">状态</TableHead>
                  <TableHead className="w-[130px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((user) => (
                  <TableRow key={user.id} className="border-border/60 hover:bg-white/60">
                    {canWrite ? (
                      <TableCell className="px-3 py-3">
                        <input
                          type="checkbox"
                          aria-label={"选择用户 " + user.id}
                          className="size-3.5 accent-[var(--color-primary)]"
                          checked={selected.has(user.id)}
                          onChange={(e) => setSelected(toggleSelection(selected, user.id, e.target.checked))}
                        />
                      </TableCell>
                    ) : null}
                    <TableCell className="px-4.5 py-3">
                      <Link to={`/users/${encodeURIComponent(user.id)}`} className="text-[length:var(--text-page-desc)] font-medium text-primary hover:underline">{userDisplayName(user)}</Link>
                      <div className="font-mono text-[length:var(--text-mono)] text-faint">{user.id}</div>
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-ink-2">{user.kind === "external" ? "外部" : "内部"}</TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{user.org_ids.length > 0 ? user.org_ids.join("、") : "—"}</TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{user.team_ids.length > 0 ? user.team_ids.join("、") : "—"}</TableCell>
                    <TableCell className="pr-4.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums">
                      <span className="text-ok">{user.enabled_key_count}</span>
                      <span className="text-faint"> / {user.key_count}</span>
                    </TableCell>
                    <TableCell><StatusBadge tone={user.enabled ? "ok" : "off"}>{userStatusText(user.status)}</StatusBadge></TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canWrite ? (
                        <>
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary" onClick={() => { setEditing(user); setFormOpen(true); }}>编辑</Button>
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-warn" onClick={() => toggle(user)}>
                            {user.enabled && user.status !== "disabled" ? "停用" : "启用"}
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

      <UserFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        user={editing}
        onSubmit={(ops) => {
          const title = editing ? "编辑用户 " + editing.id : "新建用户";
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
