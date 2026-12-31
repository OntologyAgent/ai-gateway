import { Fragment, useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { ChevronDown, ChevronRight, ChevronUp, Loader2, Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { useCan } from "@/lib/permissions";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { MetricCard } from "@/components/app/MetricCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { EndpointFormSheet } from "@/components/app/EndpointFormSheet";
import { OfficialPricingDraftSheet } from "@/components/app/OfficialPricingDraftSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { fetchOfficialDrafts, type PricingDraft } from "@/lib/pricingDrafts";
import { fetchEndpoints, probeEndpoint, probeTimingText, protocolLabel, type Endpoint, type ProbeResult } from "@/lib/endpoints";
import { fetchProviders, type Provider } from "@/lib/changes";
import { useGatewayStatus } from "@/hooks/use-gateway-status";
import { useGatewayRoutes } from "@/hooks/use-gateway-routes";

type Pending = { title: string; ops: Record<string, unknown>[]; form?: { kind: string; values: Record<string, unknown> } };
type DraftQueryState = { provider_id: string; model: string; native_format: string };

/** endpoint.upsert 是整行替换：漏带的字段会被清空，所以库里现有的值要一个不落地带回去。
 *  启用/停用与组内上下移都走这一份，省得两处各写一遍再各自漏字段。 */
function endpointOp(endpoint: Endpoint, priority: number, enabled: boolean): Record<string, unknown> {
  const op: Record<string, unknown> = {
    op: "endpoint.upsert",
    id: endpoint.id,
    provider_id: endpoint.provider_id,
    model_name: endpoint.model_name,
    native_format: endpoint.native_format,
    upstream_model: endpoint.upstream_model,
    base_url: endpoint.base_url,
    model_kind: endpoint.model_kind,
    priority,
    enabled,
    model_version: endpoint.model_version ?? undefined,
    context_window: endpoint.context_window ?? undefined,
    max_output_tokens: endpoint.max_output_tokens ?? undefined,
  };
  // 展示字段有值才带。注意 [] 也是「有」：它表示登记过、这个模型不提供档位，省略就变成没登记了
  if (endpoint.input_modalities?.length) op.input_modalities = endpoint.input_modalities;
  if (endpoint.effort_levels) op.effort_levels = endpoint.effort_levels;
  if (endpoint.effort_default) op.effort_default = endpoint.effort_default;
  return op;
}

/** M3.1：网关**已加载**的尝试顺序。表里的行按库里的优先级排，待重载时两者可能不同——以这里为准。 */
function RouteOrder({ model }: { model: string }) {
  const routes = useGatewayRoutes();
  const { state } = useGatewayStatus();
  const snapshot = state?.kind === "ok" ? state.snapshot : null;
  const outOfSync = !!snapshot && snapshot.registry_loaded && !snapshot.in_sync;
  if (!routes) return null;
  if (routes.kind !== "ok") {
    return (
      <div className="mt-1 text-[length:var(--text-caption)] text-faint">
        网关{routes.kind === "unreachable" ? "不可达" : "管理接口未开启"}，实际的尝试顺序暂时确认不了。
      </div>
    );
  }
  const group = routes.info.groups.find((item) => item.model === model);
  if (!group) {
    return <div className="mt-1 text-[length:var(--text-caption)] text-warn">网关还没加载这个模型：要等重载之后它才会被用到。</div>;
  }
  return (
    <div className="mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-1 text-[length:var(--text-caption)] text-faint">
      <span>网关实际尝试顺序</span>
      {group.endpoints.map((entry, index) => (
        <span key={entry.id} className="inline-flex items-baseline gap-1.5">
          {index > 0 ? <span className="text-faint">→</span> : null}
          <span data-slot="route-chip" className="rounded-chip border border-border/70 px-1 font-mono text-[length:var(--text-caption)] text-ink-2">
            <span className="text-faint">{index + 1}</span> {entry.id}
          </span>
        </span>
      ))}
      {outOfSync ? (
        <span className="text-warn">（库已改、网关未重载：以上才是网关现在会用的顺序）</span>
      ) : null}
    </div>
  );
}

type ProbeState =
  | { state: "loading" }
  | { state: "done"; result: ProbeResult }
  | { state: "failed"; detail: string };

/** 探测失败只给类别，不回显地址；类别标签来自网关（UpstreamError::from_reqwest）。 */
const PROBE_ERROR_LABEL: Record<string, string> = {
  connect: "连不上（地址不可达或被拒绝）",
  timeout: "超时",
  request: "请求发不出去",
  body: "响应读不回来",
  decode: "响应解析失败",
  redirect: "被重定向（网关不跟随）",
};

function ProbeLine({ probe }: { probe: ProbeState | undefined }) {
  if (!probe) return null;
  if (probe.state === "loading") {
    return (
      <div className="mt-1 flex items-center gap-1.5 text-[length:var(--text-caption)] text-muted-foreground">
        <Loader2 animated={false} className="size-3 animate-spin" /> 测试中…
      </div>
    );
  }
  if (probe.state === "failed") {
    return <div className="mt-1 text-[length:var(--text-caption)] text-warn">{probe.detail}</div>;
  }
  const { result } = probe;
  if (!result.reachable) {
    return (
      <div className="mt-1 text-[length:var(--text-caption)] text-destructive">
        不可达 · {PROBE_ERROR_LABEL[result.error ?? ""] ?? "未知错误"} · {result.elapsed_ms} ms
      </div>
    );
  }
  // 探测发的是最小合法请求：2xx 才算这条线路真能跑；4xx 按原因分开说。
  const status = result.status ?? 0;
  const [lead, tone] =
    status >= 200 && status <= 299
      ? ["可达", "text-ok"]
      : status >= 300 && status <= 399
        ? ["可达，但被重定向（网关不跟随），不一定可用", "text-warn"]
        : status === 401 || status === 403
          ? ["可达，但凭证被拒", "text-warn"]
          : status === 400 || status === 422
            ? ["可达，但请求被拒（模型名或参数可能不对）", "text-warn"]
            : status === 404
              ? ["可达，但地址可能不对", "text-warn"]
              : ["可达，但上游报错", "text-destructive"];
  return (
    <div className={"mt-1 text-[length:var(--text-caption)] " + tone}>
      {lead} · HTTP {result.status} · {probeTimingText(result)}
    </div>
  );
}

export function Upstreams() {
  const can = useCan();
  const canWrite = can("config.write");
  const canProbe = can("probe.run");
  const [rows, setRows] = useState<Endpoint[]>([]);
  const [providers, setProviders] = useState<Provider[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<Endpoint | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [lineDraftQuery, setLineDraftQuery] = useState<DraftQueryState | null>(null);
  const [draftQueryAfterApply, setDraftQueryAfterApply] = useState<DraftQueryState | null>(null);
  const [draftSheetOpen, setDraftSheetOpen] = useState(false);
  const [draftSheetDrafts, setDraftSheetDrafts] = useState<PricingDraft[]>([]);
  // 设计 4.5：按客户端模型分组，默认全部折叠；展开状态只记在这一个页面里
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [probes, setProbes] = useState<Record<string, ProbeState>>({});

  const { state } = useGatewayStatus();

  const load = useCallback(() => {
    setLoading(true);
    // 数据变了，旧的探测结论就不再对应现状，一并清掉
    setProbes({});
    Promise.all([fetchEndpoints(), fetchProviders()])
      .then(([endpoints, providerList]) => {
        setRows(endpoints.endpoints);
        setProviders(providerList);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const groups = useMemo(() => {
    const map = new Map<string, Endpoint[]>();
    for (const row of rows) {
      const list = map.get(row.model_name) ?? [];
      list.push(row);
      map.set(row.model_name, list);
    }
    return [...map.entries()]
      .map(([name, list]) => [name, [...list].sort((a, b) => b.priority - a.priority || a.id.localeCompare(b.id))] as const)
      .sort((a, b) => (a[0] < b[0] ? -1 : 1));
  }, [rows]);

  const enabled = rows.filter((r) => r.enabled).length;
  // 登记库有没有展示列：列表接口缺列时不带这些键，所以只要有一行带了键，就说明列在。
  // 一行都没有时无从判断，先当它在——真不在，预览时网关会指名缺哪几列。
  const endpointDisplayColumns = rows.length === 0 || rows.some((row) => row.input_modalities !== undefined);
  const snapshot = state?.kind === "ok" ? state.snapshot : null;
  const outOfSync = !!snapshot && snapshot.registry_loaded && !snapshot.in_sync;

  const openNew = () => {
    setEditing(null);
    setFormOpen(true);
  };

  const openEdit = (endpoint: Endpoint) => {
    setEditing(endpoint);
    setFormOpen(true);
  };

  // 连通性测试（M2.4）：只回答能不能到达，不写熔断状态。结果只留在这一行，刷新即清。
  const runProbe = async (endpoint: Endpoint) => {
    setProbes((prev) => ({ ...prev, [endpoint.id]: { state: "loading" } }));
    try {
      const result = await probeEndpoint(endpoint.id);
      setProbes((prev) => ({ ...prev, [endpoint.id]: { state: "done", result } }));
    } catch (e) {
      setProbes((prev) => ({ ...prev, [endpoint.id]: { state: "failed", detail: e instanceof Error ? e.message : "测试失败" } }));
    }
  };

  /** 组内上下移（设计 4.5）：跟邻居换优先级，一次一份变更，跨组不拖。
   *  两条优先级相同时给当前行 +1，保证顺序真的换了。 */
  const moveEndpoint = (list: Endpoint[], index: number, delta: number) => {
    const current = list[index];
    const neighbor = list[index + delta];
    if (!current || !neighbor) return;
    const ahead = neighbor.priority === current.priority ? neighbor.priority + 1 : neighbor.priority;
    setPending({
      title: (delta < 0 ? "上移 " : "下移 ") + current.id,
      ops: [endpointOp(current, ahead, current.enabled), endpointOp(neighbor, current.priority, neighbor.enabled)],
    });
  };

  const toggleGroup = (model: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(model)) next.delete(model);
      else next.add(model);
      return next;
    });
  };
  const allExpanded = groups.length > 0 && groups.every(([model]) => expanded.has(model));
  const toggleAllGroups = () => setExpanded(allExpanded ? new Set() : new Set(groups.map(([model]) => model)));

  const toggleEndpoint = (endpoint: Endpoint) => {
    if (endpoint.enabled) {
      setPending({ title: "停用接入点 " + endpoint.id, ops: [{ op: "endpoint.disable", id: endpoint.id }] });
      return;
    }
    setPending({ title: "启用接入点 " + endpoint.id, ops: [endpointOp(endpoint, endpoint.priority, true)] });
  };

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">模型与路由</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">客户端写的 model 名映射到接入点，自上而下尝试。</p>
        </div>
        <div className="ml-auto flex gap-2">
          <Button variant="outline" className="h-8.5" asChild>
            <Link to="/providers">管理接入方</Link>
          </Button>
          {canWrite ? (
            <Button className="h-8.5 bg-primary" onClick={openNew}>
              <Plus animated={false} className="mr-1.5 size-3.5" /> 新增接入点
            </Button>
          ) : null}
        </div>
      </div>

      <section className="mb-5 grid grid-cols-3 gap-3.5">
        <MetricCard label="接入点" value={loading ? "—" : String(rows.length)} hint={"服务 " + groups.length + " 个客户端模型"} />
        <MetricCard label="启用中" value={loading ? "—" : String(enabled)} hint={"停用 " + (rows.length - enabled) + " 个"} />
        <MetricCard
          label="待重载"
          value={!snapshot ? "—" : outOfSync ? "待" : "0"}
          tone={outOfSync ? "warn" : "neutral"}
          hint={
            !snapshot
              ? "网关状态不可用"
              : outOfSync
                ? snapshot.db_endpoint_count !== snapshot.endpoint_count
                  ? "库 " + snapshot.db_endpoint_count + " / 网关 " + snapshot.endpoint_count
                  : "内容有改动，行数没变"
                : "配置已生效"
          }
        />
      </section>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">按客户端模型分组</span>
          <span className="flex items-center gap-3">
            <span className="text-[length:var(--text-table)] text-faint">地址、输入模态与思考档位去接入方详情页看；网关实际会用的顺序写在每个模型下面</span>
            {groups.length > 0 ? (
              <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground hover:text-primary" onClick={toggleAllGroups}>
                {allExpanded ? "全部收起" : "全部展开"}
              </Button>
            ) : null}
          </span>
        </div>

        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取登记库…" />
        ) : error ? (
          <TableState
            kind="error"
            title={`读取失败：${error}`}
            description="检查管理面的 GATEWAY_REGISTRY_SQLITE_PATH 是否指向登记库。"
          />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="登记库里没有接入点。" />
        ) : (
          <div className="m-0 overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 w-[52px] px-4.5">顺序</TableHead>
                  <TableHead>接入方</TableHead>
                  <TableHead className="w-[76px] pr-6.5 text-right">优先级</TableHead>
                  <TableHead className="w-[76px]">状态</TableHead>
                  <TableHead className="w-[172px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {groups.map(([model, list]) => (
                  <Fragment key={model}>
                    <TableRow className="border-border bg-white/45 hover:bg-white/45">
                      <TableCell colSpan={5} className="p-0">
                        <button
                          type="button"
                          aria-expanded={expanded.has(model)}
                          onClick={() => toggleGroup(model)}
                          className="flex w-full items-center gap-1.5 px-4.5 py-2.5 text-left text-[length:var(--text-table)] text-muted-foreground"
                        >
                          {expanded.has(model) ? <ChevronDown className="size-3.5 shrink-0" /> : <ChevronRight className="size-3.5 shrink-0" />}
                          <span className="mr-1 text-[length:var(--text-caption)] tracking-[0.08em] uppercase">客户端模型</span>
                          <b className="mr-2.5 font-mono text-[length:var(--text-mono)] font-medium text-foreground">{model}</b>
                          {list.length} 个接入点 · 来自 {new Set(list.map((item) => item.provider_id)).size} 家接入方
                          <RouteOrder model={model} />
                        </button>
                      </TableCell>
                    </TableRow>
                    {expanded.has(model) && list.map((ep, index) => (
                      <TableRow key={ep.id} className="border-border/60 hover:bg-white/60">
                        <TableCell className="px-4.5 py-3 align-top font-mono text-[length:var(--text-mono)] tabular-nums text-faint">{index + 1}</TableCell>
                        <TableCell className="py-3">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className={ep.enabled ? "size-1.5 rounded-full bg-ok" : "size-1.5 rounded-full bg-off"} />
                            <b className="text-[length:var(--text-section-title)] font-medium">{ep.provider_name}</b>
                            <code data-slot="endpoint-id" className="rounded-md bg-foreground/5 px-1.5 py-0.5 font-mono text-[length:var(--text-caption)] text-muted-foreground">
                              {ep.id}
                            </code>
                            <span className="inline-flex items-center rounded-chip border border-border/70 px-1 py-px text-[length:var(--text-caption)] text-ink-2">
                              {protocolLabel[ep.native_format] ?? ep.native_format}
                            </span>
                          </div>
                          <ProbeLine probe={probes[ep.id]} />
                        </TableCell>
                        <TableCell className="pr-6.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums">{ep.priority}</TableCell>
                        <TableCell>
                          <StatusBadge tone={ep.enabled ? "ok" : "off"} />
                        </TableCell>
                        <TableCell className="pr-4.5 text-right">
                          {canWrite ? (
                            <>
                              <Button
                                variant="ghost"
                                className="h-7 px-1 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                                disabled={index === 0}
                                aria-label={"上移 " + ep.id}
                                title="上移（提高优先级）"
                                onClick={() => moveEndpoint(list, index, -1)}
                              >
                                <ChevronUp className="size-3.5" />
                              </Button>
                              <Button
                                variant="ghost"
                                className="h-7 px-1 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                                disabled={index === list.length - 1}
                                aria-label={"下移 " + ep.id}
                                title="下移（降低优先级）"
                                onClick={() => moveEndpoint(list, index, 1)}
                              >
                                <ChevronDown className="size-3.5" />
                              </Button>
                            </>
                          ) : null}
                          {canProbe ? (
                            <Button
                              variant="ghost"
                              className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                              disabled={probes[ep.id]?.state === "loading"}
                              onClick={() => void runProbe(ep)}
                            >
                              测试
                            </Button>
                          ) : null}
                          {canWrite ? (
                            <>
                              <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary" onClick={() => openEdit(ep)}>
                                编辑
                              </Button>
                              <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-warn" onClick={() => toggleEndpoint(ep)}>
                                {ep.enabled ? "停用" : "启用"}
                              </Button>
                            </>
                          ) : null}
                        </TableCell>
                      </TableRow>
                    ))}
                  </Fragment>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <EndpointFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        endpoint={editing}
        providers={providers}
        displayColumns={endpointDisplayColumns}
        onSubmit={(ops, form) => {
          const title = editing ? "编辑接入点 " + editing.id : "新增接入点";
          const op = ops[0] ?? {};
          if (editing) {
            setLineDraftQuery(null);
          } else {
            const providerId = String(op.provider_id ?? "");
            const modelName = String(op.model_name ?? "");
            setLineDraftQuery(
              providerId && modelName
                ? { provider_id: providerId, model: modelName, native_format: String(op.native_format ?? "") }
                : null
            );
          }
          setFormOpen(false);
          setPending({ title, ops, form });
        }}
      />

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => {
          if (!open) {
            setPending(null);
            setLineDraftQuery(null);
            // 确认框关闭后再打开草案 Sheet（新增接入点成功且匹配到草案时）
            const query = draftQueryAfterApply;
            setDraftQueryAfterApply(null);
            if (query) {
              fetchOfficialDrafts(query)
                .then((list) => {
                  if (list.length === 0) return;
                  setDraftSheetDrafts(list);
                  setDraftSheetOpen(true);
                })
                .catch(() => undefined);
            }
          }
        }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        form={pending?.form ?? null}
        onApplied={() => {
          load();
          // 新增接入点成功：记下待查询的草案条件，等确认框关闭后再打开草案 Sheet（WP5D-1）
          if (lineDraftQuery) {
            setDraftQueryAfterApply(lineDraftQuery);
            setLineDraftQuery(null);
          }
        }}
      />

      <OfficialPricingDraftSheet
        open={draftSheetOpen}
        onOpenChange={(open) => {
          setDraftSheetOpen(open);
          if (!open) setDraftSheetDrafts([]);
        }}
        drafts={draftSheetDrafts}
        onApplied={load}
      />
    </>
  );
}
