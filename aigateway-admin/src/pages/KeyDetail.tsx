import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityUsageTrend } from "@/components/app/EntityUsageTrend";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { KeyEditSheet } from "@/components/app/KeyEditSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import {
  allowedModelsDetailText,
  fetchKeyDetail,
  fmtTimeShort,
  keyBlockControl,
  keyStatusHint,
  keyStatusText,
  keyStatusTone,
  keyTypeOf,
  keyTypeText,
  resolveExpirySupported,
  usageUnavailableWhy,
  type KeyDetailPayload,
} from "@/lib/keys";
import { canManageKey, useCan, usePermissions } from "@/lib/permissions";
import { fetchGatewaySchema, type GatewaySchemaState } from "@/lib/gateway";

type Pending = { title: string; ops: Record<string, unknown>[]; deleting?: boolean };

export function KeyDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const can = useCan();
  const permissions = usePermissions();
  const canQuota = can("quota.write");
  const [data, setData] = useState<KeyDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<{ code: string; message: string } | null>(null);
  const [editOpen, setEditOpen] = useState(false);
  // 探测被拒/失败时不误报缺列，回退按当前密钥行 expires_at 推断
  const [schemaState, setSchemaState] = useState<GatewaySchemaState | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchKeyDetail(id)
      .then((payload) => { setData(payload); setError(null); })
      .catch((e: Error & { code?: string }) => setError({ code: e.code ?? "unknown", message: e.message }))
      .finally(() => setLoading(false));
  }, [id]);

  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    fetchGatewaySchema()
      .then((state) => setSchemaState(state))
      .catch(() => setSchemaState({ kind: "unreachable", detail: "network" }));
  }, []);

  if (loading && !data) return <TableState kind="loading" title="读取密钥详情…" />;
  if (error || !data) {
    if (error?.code === "key_not_found") {
      return (
        <TableState
          kind="error"
          title="未找到该密钥，或当前账号无权查看"
          description="密钥不存在，或当前账号无权查看。请返回密钥列表重新选择。"
          detail="key_not_found"
          onRetry={load}
        />
      );
    }
    return (
      <TableState
        kind="error"
        title="读取密钥详情失败"
        description={error?.message ?? ""}
        detail={error?.code}
        onRetry={load}
      />
    );
  }
  const { key } = data;
  const expirySupported = resolveExpirySupported(schemaState, [key]);
  const canWrite = can("key.write") && canManageKey(permissions, key.organization_id || key.org_id, key.team_id);
  const usageWhy = data.usage && !data.usage.available ? (usageUnavailableWhy[data.usage.reason ?? ""] ?? "用量库不可用") : null;
  const label = key.key_prefix ? key.key_prefix + "…" : key.id;
  const blockControl = keyBlockControl(key);
  const revoke = () => setPending({
    title: "吊销密钥 " + label,
    ops: [{ op: "key.revoke", id: key.id }],
  });
  const toggleBlocked = () => setPending({
    title: (blockControl.op === "key.unblock" ? "解封密钥 " : "封禁密钥 ") + label,
    ops: [{ op: blockControl.op === "key.unblock" ? "key.unblock" : "key.block", id: key.id }],
  });
  const deleteKey = () => setPending({
    title: "删除密钥 " + label,
    ops: [{ op: "key.delete", id: key.id }],
    deleting: true,
  });

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <Link to="/keys" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回密钥列表</Link>
          <h1 className="mt-1.5 mb-1 font-mono text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{label}</h1>
          <p className="font-mono text-[length:var(--text-table)] text-faint">{key.id} · {keyTypeText(keyTypeOf(key))}</p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex items-center gap-2">
            <Button variant="outline" className="h-8.5" onClick={() => setEditOpen(true)}>编辑密钥</Button>
            <Button
              variant="ghost"
              className="h-8.5 text-warn"
              disabled={!blockControl.allowed}
              title={blockControl.reason || undefined}
              onClick={toggleBlocked}
            >{blockControl.op === "key.unblock" ? "解除封禁" : "封禁"}</Button>
            <Button variant="ghost" className="h-8.5 text-warn" disabled={!key.enabled} onClick={revoke}>吊销</Button>
            <Button variant="ghost" className="h-8.5 text-warn" onClick={deleteKey}>删除</Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricCard label="状态" value={keyStatusText(key.status)} hint={keyStatusHint(key.status)} />
        <MetricCard label="本月调用" value={data.usage?.available ? (key.month_calls ? String(key.month_calls) : "本月无调用") : "—"} hint={usageWhy ?? "按统计月聚合"} />
        <MetricCard label="本月令牌" value={data.usage?.available ? (key.month_calls ? String((key.month_tokens_in ?? 0) + (key.month_tokens_out ?? 0)) : "本月无调用") : "—"} hint="输入 + 输出" />
        <MetricCard label="最后使用" value={data.usage?.available ? (key.last_used_at ? fmtTimeShort(key.last_used_at) : `近 ${data.usage?.window_days ?? 30} 天未使用`) : "—"} hint={usageWhy ?? `近 ${data.usage?.window_days ?? 30} 天最近一次调用时间（含失败/被拒）`} />
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">基本信息</span>
          <StatusBadge tone={keyStatusTone[key.status] ?? "off"}>{keyStatusText(key.status)}</StatusBadge>
        </div>
        <dl className="grid gap-x-6 gap-y-3 px-4.5 py-4 text-[length:var(--text-table)] sm:grid-cols-2">
          <div><dt className="text-faint">别名</dt><dd className="mt-0.5 text-ink-2">{key.key_alias || "未设置别名"}</dd></div>
          <div><dt className="text-faint">备注</dt><dd className="mt-0.5 text-ink-2">{key.note || "未设置备注"}</dd></div>
          <div><dt className="text-faint">到期时间</dt><dd className="mt-0.5 text-ink-2">{key.expires_at === undefined ? "库缺到期列" : key.expires_at === null ? "永不过期" : fmtTimeShort(key.expires_at)}</dd></div>
          <div><dt className="text-faint">可用模型</dt><dd className="mt-0.5 font-mono text-ink-2">{allowedModelsDetailText(key.allowed_models)}</dd></div>
          <div><dt className="text-faint">创建时间</dt><dd className="mt-0.5 text-ink-2">{key.created_at === undefined ? "库缺创建时间列" : key.created_at ? fmtTimeShort(key.created_at) : "—"}</dd></div>
          <div><dt className="text-faint">用户</dt><dd className="mt-0.5 font-mono text-ink-2">{key.is_service_account ? "服务账号（无持有人）" : key.user_id ? <Link to={`/users/${encodeURIComponent(key.user_id)}`} className="text-primary hover:underline">{key.user_id}</Link> : "—"}</dd></div>
          <div><dt className="text-faint">团队</dt><dd className="mt-0.5 font-mono text-ink-2">{key.team_id ? <Link to={`/teams/${encodeURIComponent(key.team_id)}`} className="text-primary hover:underline">{key.team_id}</Link> : "—"}</dd></div>
          <div><dt className="text-faint">项目</dt><dd className="mt-0.5 font-mono text-ink-2">{key.project_id ? <Link to={`/projects/${encodeURIComponent(key.project_id)}`} className="text-primary hover:underline">{key.project_id}</Link> : "—"}</dd></div>
          <div><dt className="text-faint">Agent</dt><dd className="mt-0.5 font-mono text-ink-2">{key.agent_id ? <Link to={`/agents/${encodeURIComponent(key.agent_id)}`} className="text-primary hover:underline">{key.agent_id}</Link> : "—"}</dd></div>
          <div><dt className="text-faint">所属组织</dt><dd className="mt-0.5 font-mono text-ink-2">{key.organization_id || key.org_id || "—"}</dd></div>
          <div><dt className="text-faint">默认项目</dt><dd className="mt-0.5 font-mono text-ink-2">{key.default_project_id || "—"}</dd></div>
          <div><dt className="text-faint">默认应用</dt><dd className="mt-0.5 font-mono text-ink-2">{key.default_application_id || "—"}</dd></div>
          <div><dt className="text-faint">默认工具</dt><dd className="mt-0.5 font-mono text-ink-2">{key.default_tool_id || "—"}</dd></div>
        </dl>
      </div>

      <EntityUsageTrend kind="key" id={key.id} />
      <EntityQuotaCard
        scopes={[{ kind: "key", id: key.id, label }]}
        canWrite={canQuota}
        onChanged={load}
      />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>

      <KeyEditSheet
        open={editOpen}
        onOpenChange={setEditOpen}
        row={key}
        expirySupported={expirySupported}
        onSubmit={(ops) => { setEditOpen(false); setPending({ title: "编辑密钥 " + label, ops }); }}
      />
      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={pending?.deleting ? () => { setPending(null); navigate("/keys"); } : load}
      />
    </>
  );
}
