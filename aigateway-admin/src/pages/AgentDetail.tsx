import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityUsageTrend } from "@/components/app/EntityUsageTrend";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { AgentFormSheet } from "@/components/app/AgentFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  agentDisplayName,
  agentStatusText,
  fetchAgentDetail,
  identityErrorText,
  type AgentDetailPayload,
} from "@/lib/identity";
import { agentAvailableKeyCount, agentKeyStatusText, fetchKeys, type VirtualKey } from "@/lib/keys";
import { useCan } from "@/lib/permissions";
import { formatMicrosAmount } from "@/lib/money";

type Pending = { title: string; ops: Record<string, unknown>[] };
type LoadError = { code?: string; message: string };

export function AgentDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const can = useCan();
  const canWrite = can("identity.write");
  const [data, setData] = useState<AgentDetailPayload | null>(null);
  const [keys, setKeys] = useState<VirtualKey[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    Promise.all([fetchAgentDetail(id), fetchKeys({ agent: id })])
      .then(([payload, keyPayload]) => {
        setData(payload);
        setKeys(keyPayload.keys);
        setError(null);
      })
      .catch((e: unknown) => {
        const err = e as { code?: string; message?: string };
        setError({ code: err.code, message: err.message || "读取 Agent 详情失败" });
      })
      .finally(() => setLoading(false));
  }, [id]);

  useEffect(() => { load(); }, [load]);

  const errorText = identityErrorText(error?.code);
  const errorTitle = errorText ? errorText[0] : "读取 Agent 详情失败";
  const errorDescription = errorText ? errorText[1] : (error?.message ?? "");

  if (loading && !data) return <TableState kind="loading" title="读取 Agent 详情…" />;
  if (error || !data) return (<TableState kind="error" title={errorTitle} description={errorDescription} detail={error?.message ?? errorDescription} onRetry={load} />);
  const { agent } = data;

  const toggle = () => {
    if (agent.enabled) setPending({ title: "停用 Agent " + agent.id, ops: [{ op: "agent.disable", id: agent.id }] });
    else setPending({ title: "启用 Agent " + agent.id, ops: [{ op: "agent.enable", id: agent.id }] });
  };
  const toggleKillSwitch = () => {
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
          <Link to="/agents" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回 Agent 列表</Link>
          <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{agentDisplayName(agent)}</h1>
          <p className="font-mono text-[length:var(--text-table)] text-faint">{agent.id} · {agentStatusText(agent)}</p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex items-center gap-2">
            <Button variant="outline" className="h-8.5" onClick={() => setFormOpen(true)}>编辑 Agent</Button>
            <Button variant="ghost" className="h-8.5 text-warn" onClick={toggleKillSwitch}>{agent.kill_switch ? "恢复" : "隔离"}</Button>
            <Button variant="ghost" className="h-8.5 text-warn" onClick={toggle}>{agent.enabled ? "停用" : "启用"}</Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-5">
        <MetricCard label="密钥总数" value={String(keys.length)} hint="agent_id 归属本 Agent 的密钥" />
        <MetricCard label="当前可用密钥" value={String(agentAvailableKeyCount(keys, agent))} hint="密钥自身启用且 Agent 启用未隔离" />
        <MetricCard label="隔离状态" value={agent.kill_switch ? "已隔离" : "正常"} hint="隔离后名下密钥全部认证失败" tone={agent.kill_switch ? "warn" : "neutral"} />
        <MetricCard label="状态" value={agent.enabled ? "启用中" : "已停用"} hint="停用后名下密钥全部认证失败" />
        <MetricCard
          label="本月估算花费（USD）"
          value={data.usage ? formatMicrosAmount(data.usage.spent_micros, "USD") : "—"}
          hint={
            data.usage
              ? "估算口径，非账单 · 调用 " + data.usage.requests + " 次 · 未计价令牌 " + data.usage.unpriced_tokens
              : "估算口径，非账单 · 按最新模型价格估算"
          }
        />
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">名下的密钥</div>
        {keys.length === 0 ? (
          <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">名下没有密钥</div>
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-9 px-4.5">密钥</TableHead>
                <TableHead>团队 / 项目</TableHead>
                <TableHead className="w-[140px]">当前状态</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {keys.map((key) => (
                <TableRow key={key.id} className="border-border/60">
                  <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{key.id}</TableCell>
                  <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">{key.team_id ?? "—"} / {key.project_id ?? "—"}</TableCell>
                  <TableCell>
                    <StatusBadge tone={key.enabled && agent.enabled && !agent.kill_switch && key.status === "active" ? "ok" : "off"}>
                      {agentKeyStatusText(key, agent)}
                    </StatusBadge>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>

      <EntityUsageTrend kind="agent" id={agent.id} />
      <EntityQuotaCard
        scopes={[{ kind: "agent", id: agent.id, label: agentDisplayName(agent) }]}
        canWrite={can("quota.write")}
        onChanged={load}
      />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>

      <AgentFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        agent={agent}
        onSubmit={(ops) => { setFormOpen(false); setPending({ title: "编辑 Agent " + agent.id, ops }); }}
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
