import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { FormField } from "@/components/app/FormField";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { TableState } from "@/components/app/TableState";
import { fetchFormSpec, formErrorMap, validateForm, type FormSpec } from "@/lib/formValidation";
import { buildRoutingPolicyOps } from "@/lib/routingPolicy";
import { buildQuotaUpsertOp, emptyQuotaDraft, quotaPolicyToDraft, type QuotaDraft, type QuotaField } from "@/lib/quotaForm";
import { formatMicrosAmount } from "@/lib/money";
import { useCan } from "@/lib/permissions";
import { canReadProviderBalance } from "@/lib/providerBalance";
import { fetchKeys, type VirtualKey } from "@/lib/keys";
import {
  fetchMcpPolicy,
  fetchModelGroups,
  fetchQuotas,
  fetchRoutingPolicy,
  previewRoute,
  syncQuotaSpend,
  type McpPolicy,
  type McpPolicyPayload,
  type ModelGroupRow,
  type ModelGroupsPayload,
  type PreviewResult,
  type QuotaPolicyRow,
  type QuotasPayload,
  type RoutingPayload,
} from "@/lib/v12";

type Pending = {
  title: string;
  ops: Record<string, unknown>[];
  form?: { kind: string; values: Record<string, unknown> };
};
type FormState = Record<string, string>;

const EMPTY_GROUP: FormState = {
  id: "", display_name: "", description: "", published: "1", sort_strategy: "priority",
  sort_order: "", default_context_window: "", default_max_output_tokens: "",
  visibility_mode: "all", visible_orgs: "",
};
const MCP_POLICY_FIELDS: Array<[keyof McpPolicy, string]> = [
  ["max_tool_rounds", "最大工具调用轮数"],
  ["request_timeout_ms", "单次 MCP 请求超时（ms）"],
  ["max_retries", "最大重试次数"],
  ["failure_threshold", "熔断连续失败阈值"],
  ["open_cooldown_ms", "熔断冷却（ms）"],
  ["half_open_successes", "半开恢复成功次数"],
  ["half_open_permits", "半开探测名额"],
];

const EMPTY_QUOTA: FormState = {
  scope_kind: "org", scope_id: "", period: "month", max_amount: "", max_tokens: "",
  max_requests: "", rpm: "", tpm: "", concurrency: "", limit_mode: "soft",
  overage_action: "alert", reason: "",
};

function quotaFormFromDraft(scopeKind: string, scopeId: string, draft: QuotaDraft): FormState {
  return {
    scope_kind: scopeKind,
    scope_id: scopeId,
    period: draft.period,
    max_amount: draft.maxAmount,
    max_tokens: draft.maxTokens,
    max_requests: draft.maxRequests,
    rpm: draft.rpm,
    tpm: draft.tpm,
    concurrency: draft.concurrency,
    limit_mode: draft.limitMode,
    overage_action: draft.overageAction,
    reason: draft.reason,
  };
}

function numOrUndefined(value: string): number | undefined {
  const trimmed = value.trim();
  if (!trimmed) return undefined;
  const n = Number(trimmed);
  return Number.isFinite(n) ? Math.trunc(n) : undefined;
}

function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined) return "继承";
  if (value === -1) return "不限";
  if (value === 0) return "禁止";
  return String(value);
}

export function Governance() {
  const can = useCan();
  const canModelWrite = can("model_catalog.write");
  const canQuotaWrite = can("quota.write");
  const canConfigWrite = can("config.write");
  const canReadBalance = canReadProviderBalance(can);
  const [tab, setTab] = useState<"models" | "quotas" | "routing" | "mcp">("models");
  const [models, setModels] = useState<ModelGroupsPayload | null>(null);
  const [quotas, setQuotas] = useState<QuotasPayload | null>(null);
  const [routing, setRouting] = useState<RoutingPayload | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [groupOpen, setGroupOpen] = useState(false);
  const [groupForm, setGroupForm] = useState<FormState>(EMPTY_GROUP);
  const [groupEditing, setGroupEditing] = useState<string | null>(null);
  const [quotaOpen, setQuotaOpen] = useState(false);
  const [quotaForm, setQuotaForm] = useState<FormState>(EMPTY_QUOTA);
  const [quotaEditing, setQuotaEditing] = useState<QuotaPolicyRow | null>(null);
  const [quotaErrors, setQuotaErrors] = useState<Partial<Record<QuotaField, string>>>({});
  const [routingOpen, setRoutingOpen] = useState(false);
  const [routingForm, setRoutingForm] = useState<FormState>({});
  const [routingSpec, setRoutingSpec] = useState<FormSpec | null>(null);
  const [routingErrors, setRoutingErrors] = useState<Record<string, string>>({});
  const [previewForm, setPreviewForm] = useState({ model: "", org_id: "", entry_format: "anthropic_messages", key_id: "" });
  const [previewKeys, setPreviewKeys] = useState<VirtualKey[]>([]);
  const [preview, setPreview] = useState<PreviewResult | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [syncMessage, setSyncMessage] = useState<string | null>(null);
  const [mcpPolicy, setMcpPolicy] = useState<McpPolicyPayload | null>(null);
  const [mcpPolicyOpen, setMcpPolicyOpen] = useState(false);
  const [mcpPolicyForm, setMcpPolicyForm] = useState<FormState>({});
  const [mcpSecretOpen, setMcpSecretOpen] = useState(false);
  const [mcpSecretForm, setMcpSecretForm] = useState<{ origin: string; secret: string }>({ origin: "", secret: "" });

  const load = useCallback(() => {
    Promise.all([fetchModelGroups(), fetchQuotas(), fetchRoutingPolicy(), fetchMcpPolicy()])
      .then(([m, q, r, mcp]) => {
        setModels(m);
        setQuotas(q);
        setRouting(r);
        setMcpPolicy(mcp);
        setError(null);
        setPreviewForm((prev) => ({ ...prev, model: prev.model || m.model_groups[0]?.id || "" }));
      })
      .catch((e: Error) => setError(e.message));
    fetchKeys()
      .then((res) => setPreviewKeys(res.keys))
      .catch(() => setPreviewKeys([]));
  }, []);

  useEffect(() => { load(); }, [load]);

  const openGroup = (row: ModelGroupRow | null) => {
    setGroupEditing(row?.id ?? null);
    setGroupForm(
      row
        ? {
            id: row.id, display_name: row.display_name ?? "", description: row.description ?? "",
            published: row.published ? "1" : "0", sort_strategy: row.sort_strategy || "priority",
            sort_order: row.sort_order === null ? "" : String(row.sort_order),
            default_context_window: row.default_context_window === null ? "" : String(row.default_context_window),
            default_max_output_tokens: row.default_max_output_tokens === null ? "" : String(row.default_max_output_tokens),
            visibility_mode: row.visibility_mode || "all", visible_orgs: (row.visible_orgs || []).join(","),
          }
        : EMPTY_GROUP,
    );
    setGroupOpen(true);
  };

  const submitGroup = () => {
    const orgs = groupForm.visible_orgs.split(",").map((s) => s.trim()).filter(Boolean);
    const op: Record<string, unknown> = {
      op: "model_group.upsert",
      id: groupForm.id.trim(),
      published: groupForm.published === "1",
      sort_strategy: groupForm.sort_strategy,
      visibility_mode: groupForm.visibility_mode,
      visible_orgs: groupForm.visibility_mode === "selected" ? orgs : [],
    };
    if (groupForm.display_name.trim()) op.display_name = groupForm.display_name.trim();
    if (groupForm.description.trim()) op.description = groupForm.description.trim();
    const sortOrder = numOrUndefined(groupForm.sort_order);
    if (sortOrder !== undefined) op.sort_order = sortOrder;
    const ctx = numOrUndefined(groupForm.default_context_window);
    if (ctx !== undefined) op.default_context_window = ctx;
    const out = numOrUndefined(groupForm.default_max_output_tokens);
    if (out !== undefined) op.default_max_output_tokens = out;
    setGroupOpen(false);
    setPending({ title: "模型组 " + op.id, ops: [op] });
  };

  const openQuota = (row: QuotaPolicyRow | null) => {
    setQuotaEditing(row);
    setQuotaErrors({});
    setQuotaForm(
      row
        ? quotaFormFromDraft(row.scope_kind, row.scope_id, quotaPolicyToDraft(row, row.scope_kind, row.scope_id))
        : { ...EMPTY_QUOTA },
    );
    setQuotaOpen(true);
  };

  const quotaError = (field: QuotaField) =>
    quotaErrors[field] ? (
      <p role="alert" className="text-[length:var(--text-caption)] text-destructive">{quotaErrors[field]}</p>
    ) : null;

  const submitQuota = () => {
    const draft: QuotaDraft = {
      ...emptyQuotaDraft(),
      period: quotaForm.period ?? "month",
      maxRequests: quotaForm.max_requests ?? "",
      maxTokens: quotaForm.max_tokens ?? "",
      maxAmount: quotaForm.max_amount ?? "",
      rpm: quotaForm.rpm ?? "",
      tpm: quotaForm.tpm ?? "",
      concurrency: quotaForm.concurrency ?? "",
      limitMode: quotaForm.limit_mode ?? "soft",
      overageAction: quotaForm.overage_action ?? "alert",
      reason: quotaForm.reason ?? "",
    };
    const result = buildQuotaUpsertOp(quotaForm.scope_kind ?? "org", quotaForm.scope_id.trim(), draft);
    if (!result.ok) {
      setQuotaErrors(result.errors);
      return;
    }
    setQuotaErrors({});
    setQuotaOpen(false);
    const op: Record<string, unknown> = { op: "quota.upsert", ...result.op };
    setPending({ title: "配额 " + op.scope_kind + "/" + op.scope_id, ops: [op] });
  };

  const openRouting = () => {
    if (!routing) return;
    setRoutingErrors({});
    fetchFormSpec("routing_policy_update")
      .then((spec) => {
        setRoutingSpec(spec);
        setRoutingForm({
          failover_enabled: routing.routing.failover_enabled ? "true" : "false",
          allow_cross_provider: routing.routing.allow_cross_provider ? "true" : "false",
          candidate_order: routing.routing.candidate_order.join(","),
          connect_timeout_ms: String(routing.timing.connect_timeout_ms),
          headers_timeout_ms: String(routing.timing.headers_timeout_ms),
          max_retries: String(routing.timing.max_retries),
          failure_threshold: String(routing.circuit.failure_threshold),
          open_cooldown_ms: String(routing.circuit.open_cooldown_ms),
          half_open_successes: String(routing.circuit.half_open_successes),
          half_open_permits: String(routing.circuit.half_open_permits),
        });
        setRoutingOpen(true);
      })
      .catch((e: Error) => setError(e.message));
  };

  const submitRouting = async () => {
    setRoutingErrors({});
    try {
      const validation = await validateForm("routing_policy_update", routingForm);
      if (!validation.ok) {
        setRoutingErrors(formErrorMap(validation.errors));
        return;
      }
    } catch (e) {
      setRoutingErrors({ general: e instanceof Error ? e.message : "表单校验失败" });
      return;
    }
    const built = buildRoutingPolicyOps(routingForm);
    if (!built.ok) {
      setRoutingErrors({ general: built.error });
      return;
    }
    setRoutingOpen(false);
    setPending({
      title: "路由与超时策略",
      ops: built.ops,
      form: { kind: "routing_policy_update", values: routingForm },
    });
  };

  const openMcpPolicy = () => {
    const policy = mcpPolicy?.policy;
    if (!policy) return;
    setMcpPolicyForm({
      allowed_origins: policy.allowed_origins.join("\n"),
      ...Object.fromEntries(MCP_POLICY_FIELDS.map(([field]) => [field, String(policy[field])])),
    });
    setMcpPolicyOpen(true);
  };

  const submitMcpPolicy = () => {
    const origins = mcpPolicyForm.allowed_origins
      .split(/[\n,]/)
      .map((item) => item.trim())
      .filter(Boolean);
    const value: Record<string, unknown> = { allowed_origins: origins };
    for (const [field] of MCP_POLICY_FIELDS) {
      value[field] = numOrUndefined(mcpPolicyForm[field] ?? "") ?? mcpPolicy?.defaults?.[field] ?? 0;
    }
    setMcpPolicyOpen(false);
    setPending({
      title: "MCP 桥接治理策略",
      ops: [{ op: "setting.upsert", key: "mcp.policy", value: JSON.stringify(value) }],
    });
  };

  const openMcpSecret = (origin: string) => {
    setMcpSecretForm({ origin, secret: "" });
    setMcpSecretOpen(true);
  };

  const submitMcpSecret = () => {
    const origin = mcpSecretForm.origin.trim();
    const secret = mcpSecretForm.secret.trim();
    if (!origin || !secret) return;
    setMcpSecretOpen(false);
    setMcpSecretForm({ origin: "", secret: "" });
    setPending({
      title: "MCP 凭证 " + origin,
      ops: [{ op: "mcp_credential.set", origin, secret }],
    });
  };

  const removeMcpSecret = (origin: string) => {
    setPending({
      title: "删除 MCP 凭证 " + origin,
      ops: [{ op: "mcp_credential.remove", origin }],
    });
  };

  const runPreview = () => {
    setPreviewError(null);
    previewRoute({
      model: previewForm.model,
      org_id: previewForm.org_id || undefined,
      entry_format: previewForm.entry_format,
      key_id: previewForm.key_id || undefined,
    })
      .then(setPreview)
      .catch((e: Error) => setPreviewError(e.message));
  };

  const runSync = () => {
    setSyncMessage(null);
    syncQuotaSpend()
      .then((res) => {
        setSyncMessage("已同步 " + res.synced + " 条策略的金额消耗到网关");
        load();
      })
      .catch((e: Error) => setSyncMessage(e.message));
  };

  return (
    <>
      <Tabs
        value={tab}
        onValueChange={(value) => setTab(value as "models" | "quotas" | "routing" | "mcp")}
        className="gap-0"
      >
      <div className="mb-5 flex items-start justify-between gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">配额与模型治理</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">模型组属性与可见性、组织 / 项目 / 密钥三级配额与限流、路由策略与选路预演。</p>
        </div>
        <TabsList aria-label="配额与模型治理">
          <TabsTrigger value="models">模型组与可见性</TabsTrigger>
          <TabsTrigger value="quotas">配额与限流</TabsTrigger>
          <TabsTrigger value="routing">路由策略与预演</TabsTrigger>
          <TabsTrigger value="mcp">MCP 桥接治理</TabsTrigger>
        </TabsList>
      </div>

      {error ? <p className="mb-3 text-[length:var(--text-table)] text-destructive">{error}</p> : null}

      <TabsContent value="models">
        <div className="space-y-4">
          <div className="flex justify-end">
            {canModelWrite ? (
              <Button className="h-8.5 bg-primary" onClick={() => openGroup(null)}><Plus animated={false} className="size-3.5" /> 新建模型组属性</Button>
            ) : null}
          </div>
          <div className="rounded-card border border-border bg-white/70">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="px-4.5">模型组</TableHead>
                  <TableHead>展示名</TableHead>
                  <TableHead>对外发布</TableHead>
                  <TableHead>可见性</TableHead>
                  <TableHead>排序策略</TableHead>
                  <TableHead>默认上下文 / 输出</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {(models?.model_groups ?? []).map((row) => (
                  <TableRow key={row.id}>
                    <TableCell className="px-4.5 py-3 font-mono text-[length:var(--text-mono)]">{row.id}</TableCell>
                    <TableCell>{row.display_name || "—"}</TableCell>
                    <TableCell>{row.published ? "已发布" : "未发布"}</TableCell>
                    <TableCell>{row.visibility_mode === "selected" ? "仅 " + row.visible_orgs.join("、") : "所有组织"}</TableCell>
                    <TableCell>{row.sort_strategy === "alphabetical" ? "按编号升序" : "优先级降序"}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-table)]">{row.default_context_window ?? "—"} / {row.default_max_output_tokens ?? "—"}</TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canModelWrite ? (
                        <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)]" onClick={() => openGroup(row)}>编辑</Button>
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {!models ? <TableState kind="loading" /> : models.model_groups.length === 0 ? <TableState kind="empty" title="还没有模型组" /> : null}
          </div>
        </div>
      </TabsContent>

      <TabsContent value="quotas">
        <div className="space-y-4">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[length:var(--text-caption)] text-faint">
            <span>这里配置的是网关本地配额与限流；上游账户余额与套餐额度见接入方详情</span>
            {canReadBalance ? (
              <Link
                to="/providers"
                data-testid="governance-upstream-balance-link"
                className="text-[length:var(--text-table)] text-primary hover:underline"
              >
                接入方余额 →
              </Link>
            ) : null}
          </div>
          <div className="flex justify-between">
            <p className="text-[length:var(--text-caption)] text-faint">{quotas?.note ?? ""}</p>
            <div className="flex gap-2">
              {canQuotaWrite ? (
                <Button variant="outline" className="h-8.5" onClick={runSync}>同步金额消耗到网关</Button>
              ) : null}
              {canQuotaWrite ? (
                <Button className="h-8.5 bg-primary" onClick={() => openQuota(null)}><Plus animated={false} className="size-3.5" /> 新建配额策略</Button>
              ) : null}
            </div>
          </div>
          {syncMessage ? <p className="text-[length:var(--text-table)] text-muted-foreground">{syncMessage}</p> : null}
          {quotas?.read_status === "unavailable" ? (
            <p className="text-[length:var(--text-table)] text-warn">配额暂时无法计算：{quotas.read_reason_text || "原因未知"}</p>
          ) : null}
          <div className="rounded-card border border-border bg-white/70">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="px-4.5">范围</TableHead>
                  <TableHead>周期</TableHead>
                  <TableHead>请求上限</TableHead>
                  <TableHead>令牌上限</TableHead>
                  <TableHead>金额上限</TableHead>
                  <TableHead>RPM / TPM / 并发</TableHead>
                  <TableHead>软硬限</TableHead>
                  <TableHead>当前用量</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {(quotas?.policies ?? []).map((row) => (
                  <TableRow key={row.scope_kind + row.scope_id}>
                    <TableCell className="px-4.5 py-3 font-mono text-[length:var(--text-table)]">{row.scope_kind}/{row.scope_id}</TableCell>
                    <TableCell>{row.period}</TableCell>
                    <TableCell className="font-mono">{formatNumber(row.max_requests)}</TableCell>
                    <TableCell className="font-mono">{formatNumber(row.max_tokens)}</TableCell>
                    <TableCell className="font-mono">
                      {row.max_amount_micros === null
                        ? "继承"
                        : row.max_amount_micros === -1
                          ? "不限"
                          : row.max_amount_micros === 0
                            ? "禁止"
                            : formatMicrosAmount(row.max_amount_micros, "USD")}
                    </TableCell>
                    <TableCell className="font-mono text-[length:var(--text-table)]">{formatNumber(row.rpm)} / {formatNumber(row.tpm)} / {formatNumber(row.concurrency)}</TableCell>
                    <TableCell>{row.limit_mode === "hard" ? "硬限" : "软限"} · {row.overage_action === "reject" ? "拒绝" : row.overage_action === "alert" ? "只告警" : "降级"}</TableCell>
                    <TableCell className="text-[length:var(--text-table)]">
                      {row.usage_status === "unavailable" || !row.usage ? (
                        <span className="text-warn">用量暂时无法计算：{row.usage_reason_text || "原因未知"}</span>
                      ) : (
                        <>
                          请求 {row.usage.requests} · 令牌 {row.usage.tokens} · 金额 {formatMicrosAmount(row.usage.spent_micros, "USD")}
                          {row.used_percent !== null ? <span className="ml-1 text-warn">{row.used_percent}%</span> : null}
                        </>
                      )}
                    </TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canQuotaWrite ? (
                        <>
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)]" onClick={() => openQuota(row)}>编辑</Button>
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-warn" onClick={() => setPending({ title: "移除配额 " + row.scope_kind + "/" + row.scope_id, ops: [{ op: "quota.remove", scope_kind: row.scope_kind, scope_id: row.scope_id }] })}>移除</Button>
                        </>
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {!quotas ? <TableState kind="loading" /> : quotas.read_status === "unavailable" ? null : quotas.policies.length === 0 ? <TableState kind="empty" title="还没有配额策略" /> : null}
          </div>
        </div>
      </TabsContent>

      <TabsContent value="routing">
        <div className="grid gap-4 lg:grid-cols-2">
          <div className="rounded-card border border-border bg-white/70 p-4">
            <div className="mb-3 flex items-center justify-between">
              <h2 className="text-[length:var(--text-sheet-title)] font-semibold">路由、超时与熔断策略</h2>
              {canConfigWrite ? <Button variant="outline" className="h-8" onClick={openRouting}>编辑策略</Button> : null}
            </div>
            {routing ? (
              <dl className="grid grid-cols-2 gap-y-2 text-[length:var(--text-table)]">
                <dt className="text-faint">故障转移</dt><dd>{routing.routing.failover_enabled ? "已打开" : "已关闭（只试首选）"}</dd>
                <dt className="text-faint">允许跨服务商</dt><dd>{routing.routing.allow_cross_provider ? "允许" : "不允许"}</dd>
                <dt className="text-faint">候选顺序</dt><dd className="font-mono">{routing.routing.candidate_order.join(" → ") || "按默认顺序"}</dd>
                <dt className="text-faint">连接 / 响应头超时</dt><dd className="font-mono">{routing.timing.connect_timeout_ms} / {routing.timing.headers_timeout_ms} ms</dd>
                <dt className="text-faint">最大重试次数</dt><dd>{routing.timing.max_retries}</dd>
                <dt className="text-faint">熔断阈值 / 冷却</dt><dd className="font-mono">{routing.circuit.failure_threshold} 次 / {routing.circuit.open_cooldown_ms} ms</dd>
                <dt className="text-faint">半开成功 / 探测名额</dt><dd className="font-mono">{routing.circuit.half_open_successes} / {routing.circuit.half_open_permits}</dd>
              </dl>
            ) : <p className="text-muted-foreground">读取中…</p>}
          </div>
          <div className="rounded-card border border-border bg-white/70 p-4">
            <h2 className="mb-3 text-[length:var(--text-sheet-title)] font-semibold">预演选路结果</h2>
            <div className="grid gap-2 sm:grid-cols-3">
              <Select value={previewForm.model} onValueChange={(v) => setPreviewForm({ ...previewForm, model: v })}>
                <SelectTrigger id="preview-model"><SelectValue placeholder="模型组" /></SelectTrigger>
                <SelectContent>
                  {(models?.model_groups ?? []).map((g) => <SelectItem key={g.id} value={g.id}>{g.id}</SelectItem>)}
                </SelectContent>
              </Select>
              <Select value={previewForm.org_id || "none"} onValueChange={(v) => setPreviewForm({ ...previewForm, org_id: v === "none" ? "" : v })}>
                <SelectTrigger id="preview-org"><SelectValue placeholder="组织（可选）" /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="none">不限组织</SelectItem>
                  {(models?.organizations ?? []).map((o) => <SelectItem key={o.id} value={o.id}>{o.name || o.id}</SelectItem>)}
                </SelectContent>
              </Select>
              <Select value={previewForm.entry_format} onValueChange={(v) => setPreviewForm({ ...previewForm, entry_format: v })}>
                <SelectTrigger id="preview-format"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="anthropic_messages">Anthropic Messages</SelectItem>
                  <SelectItem value="openai_chat">OpenAI Chat</SelectItem>
                  <SelectItem value="openai_responses">OpenAI Responses</SelectItem>
                </SelectContent>
              </Select>
              {previewKeys.length > 0 ? (
                <Select value={previewForm.key_id || "none"} onValueChange={(v) => setPreviewForm({ ...previewForm, key_id: v === "none" ? "" : v })}>
                  <SelectTrigger id="preview-key"><SelectValue placeholder="密钥（归属，可选）" /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="none">不使用密钥归属</SelectItem>
                    {previewKeys.map((k) => (
                      <SelectItem key={k.id} value={k.id}>{k.id}{k.key_prefix ? "（" + k.key_prefix + "）" : ""}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : null}
            </div>
            <Button className="mt-3 h-8.5 bg-primary" onClick={runPreview} disabled={!previewForm.model}>预演</Button>
            {previewError ? <p className="mt-2 text-destructive">{previewError}</p> : null}
            {preview ? (
              <div className="mt-3 space-y-2 text-[length:var(--text-table)]">
                {preview.snapshot?.needs_reload ? (
                  <p className="text-warn">
                    以网关当前已加载快照为准（加载于 {preview.snapshot.loaded_at ?? "未知"}），数据库有变更待重载
                  </p>
                ) : null}
                <p>命中：<b className="font-mono">{preview.selected_endpoint_id || "无"}</b>（原因：{preview.reason_text ?? preview.reason}）</p>
                <Table>
                  <TableHeader><TableRow><TableHead>接入点</TableHead><TableHead>服务商</TableHead><TableHead>协议</TableHead><TableHead>熔断</TableHead><TableHead>说明</TableHead></TableRow></TableHeader>
                  <TableBody>
                    {(preview.candidates ?? []).map((c) => (
                      <TableRow key={c.endpoint_id}>
                        <TableCell className="font-mono">{c.endpoint_id}</TableCell>
                        <TableCell>{c.provider}</TableCell>
                        <TableCell>{c.native_format}</TableCell>
                        <TableCell>{c.circuit_state}</TableCell>
                        <TableCell>{preview.selected_endpoint_id && c.selected ? "会命中" : (c.blocked_reason_text ?? c.blocked_reason ?? "备选")}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            ) : null}
          </div>
        </div>
      </TabsContent>

      <TabsContent value="mcp">
        <div className="grid gap-4 lg:grid-cols-2">
          <div className="rounded-card border border-border bg-white/70 p-4">
            <div className="mb-3 flex items-center justify-between">
              <h2 className="text-[length:var(--text-sheet-title)] font-semibold">MCP 桥接治理</h2>
              {canConfigWrite ? <Button variant="outline" className="h-8" onClick={openMcpPolicy}>编辑策略</Button> : null}
            </div>
            {mcpPolicy ? (
              <dl className="grid grid-cols-2 gap-y-2 text-[length:var(--text-table)]">
                <dt className="text-faint">允许来源</dt><dd className="font-mono">{mcpPolicy.policy.allowed_origins.join("、") || "不允许任何来源（失败关闭）"}</dd>
                <dt className="text-faint">最大工具调用轮数</dt><dd>{mcpPolicy.policy.max_tool_rounds}</dd>
                <dt className="text-faint">单次 MCP 请求超时</dt><dd className="font-mono">{mcpPolicy.policy.request_timeout_ms} ms</dd>
                <dt className="text-faint">最大重试次数</dt><dd>{mcpPolicy.policy.max_retries}</dd>
                <dt className="text-faint">熔断阈值 / 冷却</dt><dd className="font-mono">{mcpPolicy.policy.failure_threshold} 次 / {mcpPolicy.policy.open_cooldown_ms} ms</dd>
                <dt className="text-faint">半开成功 / 探测名额</dt><dd className="font-mono">{mcpPolicy.policy.half_open_successes} / {mcpPolicy.policy.half_open_permits}</dd>
              </dl>
            ) : <p className="text-muted-foreground">读取中…</p>}
          </div>
          <div className="rounded-card border border-border bg-white/70 p-4">
            <div className="mb-3 flex items-center justify-between">
              <h2 className="text-[length:var(--text-sheet-title)] font-semibold">MCP 凭证</h2>
              {canConfigWrite ? <Button className="h-8 bg-primary" onClick={() => openMcpSecret("")}><Plus animated={false} className="size-3.5" /> 设置凭证</Button> : null}
            </div>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>来源</TableHead>
                  <TableHead>掩码</TableHead>
                  <TableHead>指纹</TableHead>
                  <TableHead>更新时间</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {(mcpPolicy?.credentials ?? []).map((row) => (
                  <TableRow key={row.origin}>
                    <TableCell className="font-mono">{row.origin}</TableCell>
                    <TableCell className="font-mono">{row.hint}</TableCell>
                    <TableCell className="font-mono">{row.fingerprint}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-table)]">{row.updated_at}</TableCell>
                    <TableCell className="text-right">
                      {canConfigWrite ? (
                        <>
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)]" onClick={() => openMcpSecret(row.origin)}>设置 / 更换</Button>
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-warn" onClick={() => removeMcpSecret(row.origin)}>删除</Button>
                        </>
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {mcpPolicy && mcpPolicy.credentials.length === 0 ? <TableState kind="empty" title="还没有保存的 MCP 凭证" /> : null}
          </div>
        </div>
      </TabsContent>
      </Tabs>

      <Dialog open={groupOpen} onOpenChange={setGroupOpen}>
        <DialogContent className="max-h-[85vh] max-w-2xl overflow-y-auto">
          <DialogHeader><DialogTitle>{groupEditing ? "编辑模型组 " + groupEditing : "新建模型组属性"}</DialogTitle><DialogDescription>模型组属性与对外发布矩阵；保存需要重载网关生效。</DialogDescription></DialogHeader>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1 text-[length:var(--text-table)]">模型组名<input id="model-group-id" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={groupForm.id} disabled={groupEditing !== null} onChange={(e) => setGroupForm({ ...groupForm, id: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">展示名<input id="model-group-name" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={groupForm.display_name} onChange={(e) => setGroupForm({ ...groupForm, display_name: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">默认上下文<input id="model-group-ctx" type="number" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={groupForm.default_context_window} onChange={(e) => setGroupForm({ ...groupForm, default_context_window: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">默认输出上限<input id="model-group-out" type="number" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={groupForm.default_max_output_tokens} onChange={(e) => setGroupForm({ ...groupForm, default_max_output_tokens: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">对外发布<Select value={groupForm.published} onValueChange={(v) => setGroupForm({ ...groupForm, published: v })}><SelectTrigger id="model-group-published"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="1">已发布</SelectItem><SelectItem value="0">未发布（所有组织不可见）</SelectItem></SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">排序策略<Select value={groupForm.sort_strategy} onValueChange={(v) => setGroupForm({ ...groupForm, sort_strategy: v })}><SelectTrigger id="model-group-sort"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="priority">优先级降序</SelectItem><SelectItem value="alphabetical">按编号升序</SelectItem></SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">可见性<Select value={groupForm.visibility_mode} onValueChange={(v) => setGroupForm({ ...groupForm, visibility_mode: v })}><SelectTrigger id="model-group-visibility"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="all">所有组织可见</SelectItem><SelectItem value="selected">仅选定组织可见</SelectItem></SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">排序权重（数值小的排前面，留空按模型组名）<input id="model-group-order" type="number" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={groupForm.sort_order} onChange={(e) => setGroupForm({ ...groupForm, sort_order: e.target.value })} /></label>
          </div>
          {groupForm.visibility_mode === "selected" ? (
            <label className="mt-3 block space-y-1 text-[length:var(--text-table)]">可见组织编号（逗号分隔；从已有组织里选）
              <Input id="model-group-orgs" value={groupForm.visible_orgs} onChange={(e) => setGroupForm({ ...groupForm, visible_orgs: e.target.value })} placeholder={(models?.organizations ?? []).map((o) => o.id).join(",")} />
            </label>
          ) : null}
          <label className="mt-3 block space-y-1 text-[length:var(--text-table)]">简介<Textarea id="model-group-desc" value={groupForm.description} onChange={(e) => setGroupForm({ ...groupForm, description: e.target.value })} /></label>
          <DialogFooter><Button variant="outline" onClick={() => setGroupOpen(false)}>取消</Button><Button className="bg-primary" onClick={submitGroup} disabled={!groupForm.id.trim()}>预览变更</Button></DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={quotaOpen} onOpenChange={setQuotaOpen}>
        <DialogContent className="max-h-[85vh] max-w-2xl overflow-y-auto">
          <DialogHeader><DialogTitle>{quotaEditing ? "编辑配额策略" : "新建配额策略"}</DialogTitle><DialogDescription>金额按美元填写（最多 6 位小数）；留空 = 继承上级（组织是顶层，表示不设组织层限制），0 = 禁止使用，-1 = 不限。组织层与密钥层保存后立即生效、不需要重载，其他作用域确认后自动重载。硬限且超额行为为「拒绝」时网关返回 429。</DialogDescription></DialogHeader>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1 text-[length:var(--text-table)]">范围类型<Select value={quotaForm.scope_kind} onValueChange={(v) => setQuotaForm({ ...quotaForm, scope_kind: v })}><SelectTrigger id="quota-scope-kind"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="org">组织</SelectItem><SelectItem value="team">团队</SelectItem><SelectItem value="team_member">团队成员</SelectItem><SelectItem value="project">项目</SelectItem><SelectItem value="user">用户</SelectItem><SelectItem value="key">密钥</SelectItem><SelectItem value="agent">Agent</SelectItem></SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">范围对象编号<input id="quota-scope-id" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={quotaForm.scope_id} onChange={(e) => setQuotaForm({ ...quotaForm, scope_id: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">周期<Select value={quotaForm.period} onValueChange={(v) => setQuotaForm({ ...quotaForm, period: v })}><SelectTrigger id="quota-period"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="day">按日</SelectItem><SelectItem value="month">按月</SelectItem><SelectItem value="total">按总量</SelectItem></SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">软限 / 硬限<Select value={quotaForm.limit_mode} onValueChange={(v) => setQuotaForm({ ...quotaForm, limit_mode: v })}><SelectTrigger id="quota-mode"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="soft">软限（只告警）</SelectItem><SelectItem value="hard">硬限（拒绝请求）</SelectItem></SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">超额行为<Select value={quotaForm.overage_action} onValueChange={(v) => setQuotaForm({ ...quotaForm, overage_action: v })}><SelectTrigger id="quota-overage"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="alert">只告警</SelectItem><SelectItem value="reject">拒绝</SelectItem><SelectItem value="downgrade">降级（预留）</SelectItem></SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">请求上限<input id="quota-requests" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={quotaForm.max_requests} onChange={(e) => setQuotaForm({ ...quotaForm, max_requests: e.target.value })} />{quotaError("maxRequests")}</label>
            <label className="space-y-1 text-[length:var(--text-table)]">令牌上限<input id="quota-tokens" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={quotaForm.max_tokens} onChange={(e) => setQuotaForm({ ...quotaForm, max_tokens: e.target.value })} />{quotaError("maxTokens")}</label>
            <label className="space-y-1 text-[length:var(--text-table)]">金额上限（美元）<input id="quota-amount" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={quotaForm.max_amount} onChange={(e) => setQuotaForm({ ...quotaForm, max_amount: e.target.value })} />{quotaError("maxAmount")}</label>
            <label className="space-y-1 text-[length:var(--text-table)]">每分钟请求数<input id="quota-rpm" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={quotaForm.rpm} onChange={(e) => setQuotaForm({ ...quotaForm, rpm: e.target.value })} />{quotaError("rpm")}</label>
            <label className="space-y-1 text-[length:var(--text-table)]">每分钟令牌数<input id="quota-tpm" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={quotaForm.tpm} onChange={(e) => setQuotaForm({ ...quotaForm, tpm: e.target.value })} />{quotaError("tpm")}</label>
            <label className="space-y-1 text-[length:var(--text-table)]">并发上限<input id="quota-concurrency" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={quotaForm.concurrency} onChange={(e) => setQuotaForm({ ...quotaForm, concurrency: e.target.value })} />{quotaError("concurrency")}</label>
            <label className="space-y-1 text-[length:var(--text-table)]">理由<input id="quota-reason" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={quotaForm.reason} onChange={(e) => setQuotaForm({ ...quotaForm, reason: e.target.value })} />{quotaError("reason")}</label>
          </div>
          <DialogFooter><Button variant="outline" onClick={() => setQuotaOpen(false)}>取消</Button><Button className="bg-primary" onClick={submitQuota} disabled={!quotaForm.scope_id.trim()}>预览变更</Button></DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={routingOpen} onOpenChange={setRoutingOpen}>
        <DialogContent className="max-h-[85vh] max-w-2xl overflow-y-auto">
          <DialogHeader><DialogTitle>{routingSpec?.title ?? "编辑路由与超时策略"}</DialogTitle><DialogDescription>{routingSpec?.description ?? "集中配置故障转移、候选顺序、超时重试与熔断阈值；保存后需要重载网关。"}</DialogDescription></DialogHeader>
          {routingErrors.general ? <p role="alert" className="text-[length:var(--text-caption)] text-destructive">{routingErrors.general}</p> : null}
          <div className="grid gap-3 sm:grid-cols-2">
            {(routingSpec?.fields ?? []).map((field) => {
              const value = routingForm[field.name] ?? "";
              const error = routingErrors[field.name];
              const options = field.options ?? (field.enum ?? []).map((item) => ({ value: item, label: item }));
              if (options.length > 0) {
                return (
                  <FormField key={field.name} id={"routing-" + field.name} label={field.label} required={field.required} help={field.help} error={error}>
                    <Select value={value} onValueChange={(v) => setRoutingForm({ ...routingForm, [field.name]: v })}>
                      <SelectTrigger id={"routing-" + field.name}><SelectValue /></SelectTrigger>
                      <SelectContent>
                        {options.map((option) => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}
                      </SelectContent>
                    </Select>
                  </FormField>
                );
              }
              return (
                <FormField key={field.name} id={"routing-" + field.name} label={field.label} required={field.required} help={field.help} error={error}>
                  <Input id={"routing-" + field.name} value={value} placeholder={field.placeholder} onChange={(e) => setRoutingForm({ ...routingForm, [field.name]: e.target.value })} />
                </FormField>
              );
            })}
          </div>
          <DialogFooter><Button variant="outline" onClick={() => setRoutingOpen(false)}>取消</Button><Button className="bg-primary" onClick={() => { void submitRouting(); }}>{routingSpec?.submitLabel ?? "预览变更"}</Button></DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={mcpPolicyOpen} onOpenChange={setMcpPolicyOpen}>
        <DialogContent className="max-h-[85vh] max-w-2xl overflow-y-auto">
          <DialogHeader><DialogTitle>编辑 MCP 桥接治理策略</DialogTitle><DialogDescription>允许来源只接受 host 或 host:port（https），精确匹配；保存后需要重载网关。</DialogDescription></DialogHeader>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1 text-[length:var(--text-table)] sm:col-span-2">允许来源（每行一个）<Textarea id="mcp-allowed-origins" value={mcpPolicyForm.allowed_origins ?? ""} onChange={(e) => setMcpPolicyForm({ ...mcpPolicyForm, allowed_origins: e.target.value })} placeholder={"mcp.example.test\n127.0.0.1:8443"} /></label>
            {MCP_POLICY_FIELDS.map(([field, label]) => (
              <label key={field} className="space-y-1 text-[length:var(--text-table)]">{label}<Input id={"mcp-" + field} value={mcpPolicyForm[field] ?? ""} onChange={(e) => setMcpPolicyForm({ ...mcpPolicyForm, [field]: e.target.value })} /></label>
            ))}
          </div>
          <DialogFooter><Button variant="outline" onClick={() => setMcpPolicyOpen(false)}>取消</Button><Button className="bg-primary" onClick={submitMcpPolicy}>预览变更</Button></DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={mcpSecretOpen} onOpenChange={setMcpSecretOpen}>
        <DialogContent className="max-h-[85vh] max-w-lg overflow-y-auto">
          <DialogHeader><DialogTitle>设置 / 更换 MCP 凭证</DialogTitle><DialogDescription>明文只在提交时交给网关加密存库，界面与日志不回显；需要二次验证。</DialogDescription></DialogHeader>
          <div className="grid gap-3">
            <label className="space-y-1 text-[length:var(--text-table)]">MCP 来源<input id="mcp-credential-origin" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={mcpSecretForm.origin} disabled={Boolean(mcpSecretForm.origin) && mcpPolicy?.credentials.some((row) => row.origin === mcpSecretForm.origin)} onChange={(e) => setMcpSecretForm({ ...mcpSecretForm, origin: e.target.value })} placeholder="mcp.example.test" /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">凭证密钥（密码框，不回显）<Input id="mcp-credential-secret" type="password" autoComplete="new-password" value={mcpSecretForm.secret} onChange={(e) => setMcpSecretForm({ ...mcpSecretForm, secret: e.target.value })} placeholder="Bearer 令牌明文" /></label>
          </div>
          <DialogFooter><Button variant="outline" onClick={() => setMcpSecretOpen(false)}>取消</Button><Button className="bg-primary" onClick={submitMcpSecret} disabled={!mcpSecretForm.origin.trim() || !mcpSecretForm.secret.trim()}>预览变更</Button></DialogFooter>
        </DialogContent>
      </Dialog>

      <PlanApplyDialog open={pending !== null} onOpenChange={(open) => { if (!open) setPending(null); }} title={pending?.title ?? ""} ops={pending?.ops ?? null} form={pending?.form} onApplied={load} />
    </>
  );
}
