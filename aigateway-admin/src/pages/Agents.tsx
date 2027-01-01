import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { AgentFormSheet } from "@/components/app/AgentFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { BatchActionBar } from "@/components/app/BatchActionBar";
import { useCan } from "@/lib/permissions";
import {
  agentDisplayName,
  agentListAvailableKeyCount,
  fetchAgents,
  identityErrorText,
  type IdentityAgent,
} from "@/lib/identity";
import { selectedRows, toggleAllSelection, toggleSelection } from "@/lib/batch";

type Pending = { title: string; ops: Record<string, unknown>[] };
type LoadError = { code?: string; message: string };

export function Agents() {
  const can = useCan();
  const canWrite = can("identity.write");
  const [rows, setRows] = useState<IdentityAgent[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [q, setQ] = useState("");
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<IdentityAgent | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());

  const load = useCallback(() => {
    setSelected(new Set());
    setLoading(true);
    fetchAgents({ q: q.trim() })
      .then((payload) => { setRows(payload.agents); setError(null); })
      .catch((e: unknown) => {
        const err = e as { code?: string; message?: string };
        setError({ code: err.code, message: err.message || "读取 Agent 失败" });
      })
      .finally(() => setLoading(false));
  }, [q]);

  useEffect(() => { load(); }, [load]);

  const errorText = identityErrorText(error?.code);
  const errorTitle = errorText ? errorText[0] : "读取 Agent 失败";
  const errorDescription = errorText ? errorText[1] : (error?.message ?? "");

  const toggle = (agent: IdentityAgent) => {
    if (agent.enabled) setPending({ title: "停用 Agent " + agent.id, ops: [{ op: "agent.disable", id: agent.id }] });
    else setPending({ title: "启用 Agent " + agent.id, ops: [{ op: "agent.enable", id: agent.id }] });
  };

  const toggleKillSwitch = (agent: IdentityAgent) => {
    const next = !agent.kill_switch;
    setPending({
      title: (next ? "隔离 Agent " : "恢复 Agent ") + agent.id,
      ops: [{
        op: "agent.upsert",
        id: agent.id,
        name: agent.name ?? null,
        enabled: agent.enabled,
        kill_switch: next,
      }],
    });
  };

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">Agent 管理</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            登记调用网关的 Agent 实体；密钥通过 agent_id 归属到 Agent。停用或隔离后名下密钥立即认证失败，不需要重载网关。
          </p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex gap-2">
            <Button className="h-8.5 bg-primary" onClick={() => { setEditing(null); setFormOpen(true); }} disabled={loading || error !== null}>
              <Plus animated={false} className="mr-1.5 size-3.5" /> 新建 Agent
            </Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-2.5">
        <Input className="h-8 w-[240px]" placeholder="搜索编号 / 名称" value={q} onChange={(event) => setQ(event.target.value)} />
        <span className="ml-auto text-[length:var(--text-table)] text-muted-foreground">共 {loading ? "—" : rows.length} 个 Agent</span>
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
                const picked = selectedRows(rows, selected).filter((a) => a.enabled);
                if (picked.length) setPending({ title: "批量停用 " + picked.length + " 个 Agent", ops: picked.map((a) => ({ op: "agent.disable", id: a.id })) });
              },
            },
            {
              label: "批量启用",
              onClick: () => {
                const picked = selectedRows(rows, selected).filter((a) => !a.enabled);
                if (picked.length) setPending({ title: "批量启用 " + picked.length + " 个 Agent", ops: picked.map((a) => ({ op: "agent.enable", id: a.id })) });
              },
            },
          ].filter((action) => selectedRows(rows, selected).some((a) => action.label === "批量停用" ? a.enabled : !a.enabled))}
        />
      ) : null}

      <div className="glass overflow-hidden rounded-card">
        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          <TableState kind="error" title={errorTitle} description={errorDescription} detail={error?.message ?? errorDescription} onRetry={load} />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="没有匹配的 Agent。" description="点右上角「新建 Agent」登记第一个实体，或调整筛选条件。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  {canWrite ? (
                    <TableHead className="w-[36px] px-3">
                      <input
                        type="checkbox"
                        aria-label="全选 Agent"
                        className="size-3.5 accent-[var(--color-primary)]"
                        checked={rows.length > 0 && rows.every((a) => selected.has(a.id))}
                        onChange={(e) => setSelected(toggleAllSelection(selected, rows.map((a) => a.id), e.target.checked))}
                      />
                    </TableHead>
                  ) : null}
                  <TableHead className="h-10 px-4.5">Agent</TableHead>
                  <TableHead className="w-[140px]">隔离</TableHead>
                  <TableHead className="w-[140px] text-right">密钥数（可用/合计）</TableHead>
                  <TableHead className="w-[92px]">状态</TableHead>
                  <TableHead className="w-[190px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((agent) => (
                  <TableRow key={agent.id} className="border-border/60 hover:bg-white/60">
                    {canWrite ? (
                      <TableCell className="px-3 py-3">
                        <input
                          type="checkbox"
                          aria-label={"选择 Agent " + agent.id}
                          className="size-3.5 accent-[var(--color-primary)]"
                          checked={selected.has(agent.id)}
                          onChange={(e) => setSelected(toggleSelection(selected, agent.id, e.target.checked))}
                        />
                      </TableCell>
                    ) : null}
                    <TableCell className="px-4.5 py-3">
                      <Link to={`/agents/${encodeURIComponent(agent.id)}`} className="text-[length:var(--text-page-desc)] font-medium text-primary hover:underline">{agentDisplayName(agent)}</Link>
                      <div className="font-mono text-[length:var(--text-mono)] text-faint">{agent.id}</div>
                    </TableCell>
                    <TableCell>
                      <StatusBadge tone={agent.kill_switch ? "pending" : "ok"}>{agent.kill_switch ? "已隔离" : "正常"}</StatusBadge>
                    </TableCell>
                    <TableCell className="pr-4.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums">
                      <span className="text-ok">{agentListAvailableKeyCount(agent)}</span>
                      <span className="text-faint"> / {agent.key_count}</span>
                    </TableCell>
                    <TableCell><StatusBadge tone={agent.enabled ? "ok" : "off"}>{agent.enabled ? "启用中" : "已停用"}</StatusBadge></TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canWrite ? (
                        <>
                          <Button variant="ghost" className="h-7 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-primary" onClick={() => { setEditing(agent); setFormOpen(true); }}>编辑</Button>
                          <Button variant="ghost" className="h-7 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-warn" onClick={() => toggleKillSwitch(agent)}>{agent.kill_switch ? "恢复" : "隔离"}</Button>
                          <Button variant="ghost" className="h-7 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-warn" onClick={() => toggle(agent)}>{agent.enabled ? "停用" : "启用"}</Button>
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

      <AgentFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        agent={editing}
        onSubmit={(ops) => {
          const title = editing ? "编辑 Agent " + editing.id : "新建 Agent";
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
