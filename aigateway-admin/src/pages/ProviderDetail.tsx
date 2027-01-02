import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { ArrowLeft, Loader2, RefreshCw, Wallet, Wifi } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { ProviderLogo } from "@/components/app/ProviderLogo";
import { ProviderEditSheet } from "@/components/app/ProviderEditSheet";
import { ProviderSecretSheet } from "@/components/app/ProviderSecretSheet";
import { ProviderProbeDialog } from "@/components/app/ProviderProbeDialog";
import { ProviderModelSyncDialog } from "@/components/app/ProviderModelSyncDialog";
import { ProviderModelManageDialog } from "@/components/app/ProviderModelManageDialog";
import { ProviderBalanceDialog } from "@/components/app/ProviderBalanceDialog";
import { ProviderBalancePanel } from "@/components/app/ProviderBalanceSummaryPanel";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { StatusBadge } from "@/components/app/StatusBadge";
import { EndpointFormSheet } from "@/components/app/EndpointFormSheet";
import { OfficialPricingDraftSheet } from "@/components/app/OfficialPricingDraftSheet";
import { useCan } from "@/lib/permissions";
import { fetchDraftsForProvider, fetchOfficialDrafts, type PricingDraft } from "@/lib/pricingDrafts";
import { capabilitySummary, fetchEndpoints, probeEndpoint, probeVerdict, protocolLabel, type Endpoint, type ProbeResult } from "@/lib/endpoints";
import { fetchProviders, type Provider } from "@/lib/changes";
import { fetchGatewayConfig } from "@/lib/gateway";
import { fetchPresets, presetName, type PresetsState } from "@/lib/presets";
import { CREDENTIAL_TEXT, credentialDetail, credentialStateOf, skippedDiagnostic, skippedEndpointIds, type CredentialState } from "@/lib/providers";
import { canReadProviderBalance } from "@/lib/providerBalance";
import { useGatewayStatus } from "@/hooks/use-gateway-status";
import { cn } from "@/lib/utils";

type Pending = { title: string; ops: Record<string, unknown>[]; form?: { kind: string; values: Record<string, unknown> } };
type DraftQueryState = { provider_id: string; model: string; native_format: string };
type ProbeState = { state: "loading" } | { state: "done"; result: ProbeResult } | { state: "failed"; detail: string };

/** 启用是整行替换：漏带的字段会被清空，所以库里现有的值要一个不落地带回去。 */
function enableOp(provider: Provider): Record<string, unknown> {
  const op: Record<string, unknown> = {
    op: "provider.upsert",
    id: provider.id,
    name: provider.name,
    credential_ref: provider.credential_ref,
    enabled: true,
  };
  if (provider.logo) op.logo = provider.logo;
  if (provider.logo_color) op.logo_color = provider.logo_color;
  if (provider.type) op.type = provider.type;
  if (provider.website) op.website = provider.website;
  if (provider.api_key_url) op.api_key_url = provider.api_key_url;
  if (provider.sort_order !== null && provider.sort_order !== undefined) op.sort_order = provider.sort_order;
  return op;
}

/** 接入方详情（M2.1，设计 4.4）：这台机器是什么、手里的密钥是哪把、名下每条线路通不通。 */
export function ProviderDetail() {
  const { id = "" } = useParams();
  const [providers, setProviders] = useState<Provider[]>([]);
  const [endpoints, setEndpoints] = useState<Endpoint[]>([]);
  const [presetsState, setPresetsState] = useState<PresetsState>({ kind: "unavailable", detail: "读取中…" });
  const [refConfigured, setRefConfigured] = useState<Map<string, boolean>>(new Map());
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [editOpen, setEditOpen] = useState(false);
  const [lineOpen, setLineOpen] = useState(false);
  const [secretOpen, setSecretOpen] = useState(false);
  const [probeOpen, setProbeOpen] = useState(false);
  const [syncOpen, setSyncOpen] = useState(false);
  const [manageOpen, setManageOpen] = useState(false);
  const [balanceOpen, setBalanceOpen] = useState(false);
  const [balanceRefreshKey, setBalanceRefreshKey] = useState(0);
  const [pending, setPending] = useState<Pending | null>(null);
  const [probes, setProbes] = useState<Record<string, ProbeState>>({});
  const can = useCan();
  const canReadPricing = can("config.read");
  const canWriteConfig = can("config.write");
  const canProbe = can("probe.run");
  const canReadBalance = canReadProviderBalance(can);
  const [loadedDrafts, setLoadedDrafts] = useState<{ key: string; list: PricingDraft[] }>({ key: "", list: [] });
  const [draftSheetOpen, setDraftSheetOpen] = useState(false);
  const [draftSheetDrafts, setDraftSheetDrafts] = useState<PricingDraft[]>([]);
  const [lineDraftQuery, setLineDraftQuery] = useState<DraftQueryState | null>(null);
  const [draftQueryAfterApply, setDraftQueryAfterApply] = useState<DraftQueryState | null>(null);

  const { state } = useGatewayStatus();
  const snapshot = state?.kind === "ok" ? state.snapshot : null;

  const fetchData = useCallback(() => {
    Promise.all([fetchProviders(), fetchEndpoints(), fetchPresets()])
      .then(([providerList, endpointPayload, presets]) => {
        setProviders(providerList);
        setEndpoints(endpointPayload.endpoints);
        setPresetsState(presets);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
    fetchGatewayConfig()
      .then((config) => {
        if (config.kind !== "ok") return;
        setRefConfigured(new Map(config.info.credential_refs.map((item) => [item.name, item.configured])));
      })
      .catch(() => undefined);
  }, []);

  const load = useCallback(() => {
    setLoading(true);
    setProbes({});
    fetchData();
  }, [fetchData]);

  useEffect(() => {
    fetchData();
  }, [fetchData]);

  const presets = presetsState.kind === "ok" ? presetsState.presets : [];
  const provider = providers.find((item) => item.id === id) ?? null;
  const providerPreset = provider ? presets.find((preset) => preset.preset_id === provider.type) : undefined;
  const canSyncModels =
    canProbe && Boolean(provider?.type) && (presetsState.kind !== "ok" || Boolean(providerPreset?.models_url));
  const own = useMemo(
    () =>
      endpoints
        .filter((endpoint) => endpoint.provider_id === id)
        .sort((a, b) => b.priority - a.priority || a.id.localeCompare(b.id)),
    [endpoints, id],
  );
  const skipped = useMemo(() => skippedEndpointIds(snapshot?.diagnostics, endpoints), [snapshot?.diagnostics, endpoints]);
  const credential: CredentialState = provider ? credentialStateOf(provider, skipped, own, refConfigured) : "unknown";
  const credentialDiagnostic = skippedDiagnostic(snapshot?.diagnostics, own);
  const modelNames = useMemo(() => [...new Set(own.map((endpoint) => endpoint.model_name))], [own]);
  const modelsKey = modelNames.join("|");
  const draftsKey = canReadPricing && provider?.id && modelNames.length > 0 ? provider.id + "|" + modelsKey : "";
  const pricingDrafts = draftsKey && loadedDrafts.key === draftsKey ? loadedDrafts.list : [];
  // 登记库有没有展示列：与 Upstreams 页同一口径（本页没有线路时先当它在，真不在由预览阶段指名缺列）。
  const endpointDisplayColumns = own.length === 0 || own.some((row) => row.input_modalities !== undefined);

  // 接入方详情页入口（WP5D-1）：按名下线路的模型查询匹配到的官方计价草案；没有匹配时不显示入口
  useEffect(() => {
    if (!draftsKey || !provider?.id) return;
    let cancelled = false;
    fetchDraftsForProvider(provider.id, modelNames)
      .then((list) => {
        if (!cancelled) setLoadedDrafts({ key: draftsKey, list });
      })
      .catch(() => {
        if (!cancelled) setLoadedDrafts({ key: draftsKey, list: [] });
      });
    return () => {
      cancelled = true;
    };
  }, [draftsKey]);

  const runProbe = async (endpoint: Endpoint) => {
    setProbes((prev) => ({ ...prev, [endpoint.id]: { state: "loading" } }));
    try {
      const result = await probeEndpoint(endpoint.id);
      setProbes((prev) => ({ ...prev, [endpoint.id]: { state: "done", result } }));
    } catch (e) {
      setProbes((prev) => ({ ...prev, [endpoint.id]: { state: "failed", detail: e instanceof Error ? e.message : "测试失败" } }));
    }
  };

  if (loading && !provider) {
    return (
      <div className="glass flex items-center justify-center gap-2 rounded-card py-16 text-[length:var(--text-page-desc)] text-muted-foreground">
        <Loader2 animated={false} className="size-4 animate-spin" /> 读取登记库…
      </div>
    );
  }

  if (!provider) {
    return (
      <div className="glass rounded-card px-6 py-16 text-center">
        <div className="text-[length:var(--text-body)] font-medium">{error ? "读取失败：" + error : "找不到这个接入方：" + id}</div>
        <p className="mt-1.5 text-[length:var(--text-section-title)] text-muted-foreground">可能刚被删掉，或者地址里的编号写错了。</p>
        <Link to="/providers" className="mt-4 inline-block text-[length:var(--text-page-desc)] text-primary hover:underline">
          回到接入方清单
        </Link>
      </div>
    );
  }

  const red = credential === "missing";

  return (
    <>
      <div className="mb-4">
        <Link to="/providers" className="inline-flex items-center gap-1 text-[length:var(--text-table)] text-muted-foreground hover:text-primary">
          <ArrowLeft className="size-3.5" /> 接入方
        </Link>
      </div>

      <section className={cn("glass mb-4 rounded-card border px-4.5 py-4", red ? "border-warn/45" : "border-border")}>
        <div className="flex items-start gap-3.5">
          <ProviderLogo
            logo={provider.logo}
            name={provider.name}
            logoColor={provider.logo_color}
            className="size-12 rounded-xl text-[18px]"
          />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-baseline gap-2">
              <h1 className="text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{provider.name}</h1>
              <span className="rounded-chip border border-border/70 px-1 text-[length:var(--text-caption)] leading-4 text-faint">
                {presetName(presets, provider.type)}
              </span>
              {provider.enabled ? null : (
                <span className="rounded-chip border border-border/70 px-1 text-[length:var(--text-caption)] leading-4 text-faint">已停用</span>
              )}
              <code className="rounded-chip bg-foreground/5 px-1.5 py-0.5 font-mono text-[length:var(--text-mono)] text-muted-foreground">{provider.id}</code>
            </div>
            <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[length:var(--text-table)] text-muted-foreground">
              <span>{own.length} 条线路，启用 {own.filter((endpoint) => endpoint.enabled).length} 条</span>
              {provider.website ? (
                <a href={provider.website} target="_blank" rel="noreferrer" className="text-primary hover:underline">
                  官网
                </a>
              ) : null}
              {provider.api_key_url ? (
                <a href={provider.api_key_url} target="_blank" rel="noreferrer" className="text-primary hover:underline">
                  去取密钥
                </a>
              ) : null}
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-2 text-[length:var(--text-table)]">
              <span className={cn("size-1.5 rounded-full", red ? "bg-warn" : credential === "unknown" ? "bg-off" : "bg-ok")} />
              <span className={red ? "text-warn" : "text-ink-2"}>{CREDENTIAL_TEXT[credential]}</span>
              <span className="text-faint">{credentialDetail(provider, credential, credentialDiagnostic)}</span>
              {provider.credential_fingerprint ? (
                <code className="rounded-chip bg-foreground/5 px-1 font-mono text-[length:var(--text-caption)] text-muted-foreground">
                  {provider.credential_fingerprint}
                </code>
              ) : null}
            </div>
          </div>
          <div className="flex shrink-0 flex-wrap items-center justify-end gap-1.5">
            {canReadBalance ? (
              <Button
                variant="outline"
                className="h-8"
                data-testid="provider-balance-query"
                onClick={() => setBalanceOpen(true)}
              >
                <Wallet className="mr-1 size-3.5" /> 查询余额
              </Button>
            ) : null}
            {canReadPricing && pricingDrafts.length > 0 ? (
              <Button
                variant="outline"
                className="h-8"
                data-testid="provider-pricing-drafts"
                onClick={() => {
                  setDraftSheetDrafts(pricingDrafts);
                  setDraftSheetOpen(true);
                }}
              >
                官方计价草案
              </Button>
            ) : null}
            <Button variant="outline" className="h-8" onClick={() => setEditOpen(true)}>
              编辑
            </Button>
            <Button variant={red ? "default" : "outline"} className={cn("h-8", red && "bg-warn text-white")} onClick={() => setSecretOpen(true)}>
              {red ? "录入密钥" : "换密钥"}
            </Button>
            <Button variant="outline" className="h-8" onClick={() => setProbeOpen(true)} disabled={own.length === 0}>
              <Wifi className="mr-1 size-3.5" /> 测试全部线路
            </Button>
            {canSyncModels ? (
              <Button variant="outline" className="h-8" data-testid="provider-model-sync" onClick={() => setSyncOpen(true)}>
                <RefreshCw className="mr-1 size-3.5" /> 同步模型
              </Button>
            ) : null}
            {canWriteConfig ? (
              <Button variant="outline" className="h-8" data-testid="provider-model-manage" onClick={() => setManageOpen(true)}>
                管理模型
              </Button>
            ) : null}
            <Button variant="outline" className="h-8" onClick={() => setLineOpen(true)}>
              添加线路
            </Button>
            <Button
              variant="ghost"
              className="h-8 text-[length:var(--text-table)] text-muted-foreground hover:text-warn"
              onClick={() =>
                setPending(
                  provider.enabled
                    ? { title: "停用接入方 " + provider.name, ops: [{ op: "provider.disable", id: provider.id }] }
                    : { title: "启用接入方 " + provider.name, ops: [enableOp(provider)] },
                )
              }
            >
              {provider.enabled ? "停用" : "启用"}
            </Button>
          </div>
        </div>
      </section>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">线路</span>
          <span className="text-[length:var(--text-table)] text-faint">改优先级、调顺序在模型与路由那一页；加线路可以直接点上面的「添加线路」</span>
        </div>

        {own.length === 0 ? (
          <TableState
            kind="empty"
            title={
              <>
                这台接入方名下还没有线路。
                <Link to="/upstreams" className="ml-1 text-primary hover:underline">
                  去开一条
                </Link>
              </>
            }
          />
        ) : (
          <div className="m-0 overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">线路</TableHead>
                  <TableHead className="w-[120px]">协议</TableHead>
                  <TableHead className="w-[76px] pr-6.5 text-right">优先级</TableHead>
                  <TableHead className="w-[76px]">状态</TableHead>
                  <TableHead className="w-[92px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {own.map((endpoint) => {
                  const probe = probes[endpoint.id];
                  const verdict = probe?.state === "done" ? probeVerdict(probe.result) : null;
                  return (
                    <TableRow key={endpoint.id} className="border-border/60 hover:bg-white/60">
                      <TableCell className="px-4.5 py-3">
                        <div className="flex items-center gap-2">
                          <span className={endpoint.enabled ? "size-1.5 rounded-full bg-ok" : "size-1.5 rounded-full bg-off"} />
                          <b className="font-mono text-[length:var(--text-section-title)] font-semibold">{endpoint.id}</b>
                          <code className="rounded-md bg-foreground/5 px-1.5 py-0.5 text-[length:var(--text-table)] text-muted-foreground">{endpoint.upstream_model}</code>
                        </div>
                        <small className="mt-0.5 block text-[length:var(--text-caption)] text-faint">
                          {endpoint.model_name} · {endpoint.base_url.replace(/^https?:\/\//, "")}
                          <span className="ml-2 inline-flex items-center rounded-chip border border-border/70 px-1 py-px font-sans text-[length:var(--text-caption)] text-ink-2">
                            {capabilitySummary(endpoint)}
                          </span>
                        </small>
                        {probe ? (
                          <small
                            className={cn(
                              "mt-1 block text-[length:var(--text-caption)]",
                              probe.state === "loading" ? "text-muted-foreground" : probe.state === "failed" ? "text-destructive" : verdict?.tone === "ok" ? "text-ok" : verdict?.tone === "warn" ? "text-warn" : "text-destructive",
                            )}
                          >
                            {probe.state === "loading" ? "测试中…" : probe.state === "failed" ? probe.detail : verdict?.text}
                          </small>
                        ) : null}
                      </TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">{protocolLabel[endpoint.native_format] ?? endpoint.native_format}</TableCell>
                      <TableCell className="pr-6.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums">{endpoint.priority}</TableCell>
                      <TableCell>
                        <StatusBadge tone={endpoint.enabled ? "ok" : "off"} />
                      </TableCell>
                      <TableCell className="pr-4.5 text-right">
                        <Button
                          variant="ghost"
                          className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                          disabled={probe?.state === "loading"}
                          onClick={() => void runProbe(endpoint)}
                        >
                          测试
                        </Button>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      {canReadBalance ? (
        <ProviderBalancePanel
          providerId={provider.id}
          providerName={provider.name}
          refreshKey={balanceRefreshKey}
          onQuery={() => setBalanceOpen(true)}
        />
      ) : null}

      <ProviderEditSheet
        open={editOpen}
        onOpenChange={setEditOpen}
        provider={provider}
        presets={presets}
        credentialState={credential}
        credentialDiagnostic={credentialDiagnostic}
        onSecret={() => {
          setEditOpen(false);
          setSecretOpen(true);
        }}
        onSubmit={(ops, form) => {
          setEditOpen(false);
          setPending({ title: "编辑接入方 " + provider.name, ops, form });
        }}
      />

      <ProviderSecretSheet
        open={secretOpen}
        onOpenChange={setSecretOpen}
        provider={provider}
        onSubmit={(ops) => {
          setSecretOpen(false);
          setPending({ title: (provider.credential_mode === "stored" ? "换密钥 " : "录入密钥 ") + provider.name, ops });
        }}
      />

      <EndpointFormSheet
        open={lineOpen}
        onOpenChange={setLineOpen}
        endpoint={null}
        providers={providers}
        displayColumns={endpointDisplayColumns}
        defaultProviderId={provider.id}
        onSubmit={(ops, form) => {
          setLineOpen(false);
          const op = ops[0] ?? {};
          const draftProvider = String(op.provider_id ?? "");
          const draftModel = String(op.model_name ?? "");
          setLineDraftQuery(
            draftProvider && draftModel
              ? { provider_id: draftProvider, model: draftModel, native_format: String(op.native_format ?? "") }
              : null
          );
          setPending({ title: "给 " + provider.name + " 加一条线路", ops, form });
        }}
      />

      <ProviderProbeDialog
        open={probeOpen}
        onOpenChange={setProbeOpen}
        title={"测试 " + provider.name + " 的全部线路"}
        endpoints={own}
      />

      <ProviderModelSyncDialog
        open={syncOpen}
        onOpenChange={setSyncOpen}
        providerId={provider.id}
        providerName={provider.name}
        onPropose={(title, ops) => {
          setSyncOpen(false);
          setPending({ title, ops });
        }}
      />

      {manageOpen ? (
        <ProviderModelManageDialog
          open={manageOpen}
          onOpenChange={setManageOpen}
          provider={{ id: provider.id, name: provider.name, enabled: provider.enabled }}
          preset={providerPreset ?? null}
          endpoints={endpoints}
          snapshot={snapshot}
          onRefresh={() => load()}
        />
      ) : null}

      {canReadBalance ? (
        <ProviderBalanceDialog
          open={balanceOpen}
          onOpenChange={setBalanceOpen}
          providerId={provider.id}
          providerName={provider.name}
          onQueried={() => setBalanceRefreshKey((value) => value + 1)}
        />
      ) : null}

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
        onApplied={() => {
          load();
          if (draftsKey) {
            fetchDraftsForProvider(provider.id, modelNames)
              .then((list) => setLoadedDrafts({ key: draftsKey, list }))
              .catch(() => undefined);
          }
        }}
      />
    </>
  );
}
