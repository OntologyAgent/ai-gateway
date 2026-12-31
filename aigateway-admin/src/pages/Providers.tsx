import { useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Loader2, MoreHorizontal, Plus, Wallet } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { useCan } from "@/lib/permissions";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { ProviderLogo } from "@/components/app/ProviderLogo";
import { ProviderWizard } from "@/components/app/ProviderWizard";
import { OfficialPricingDraftSheet } from "@/components/app/OfficialPricingDraftSheet";
import { ProviderEditSheet } from "@/components/app/ProviderEditSheet";
import { ProviderSecretSheet } from "@/components/app/ProviderSecretSheet";
import { ProviderProbeDialog } from "@/components/app/ProviderProbeDialog";
import { ProviderBalanceBatchDialog } from "@/components/app/ProviderBalanceBatchDialog";
import { ProviderBalanceLine } from "@/components/app/ProviderBalanceSummaryPanel";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { secondStageTitle } from "@/lib/providerWizardOps";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { fetchProviders, type Provider } from "@/lib/changes";
import { fetchEndpoints, type Endpoint } from "@/lib/endpoints";
import { fetchGatewayConfig } from "@/lib/gateway";
import { fetchPresets, presetName, type PresetsState } from "@/lib/presets";
import type { PricingDraft } from "@/lib/pricingDrafts";
import {
  canReadProviderBalance,
  fetchProviderBalanceLatestWithAutoRefresh,
  type ProviderBalanceLatestEntry,
} from "@/lib/providerBalance";
import {
  CREDENTIAL_TEXT,
  credentialDetail,
  credentialStateOf,
  skippedDiagnostic,
  skippedEndpointIds,
  sortProviders,
  type CredentialState,
} from "@/lib/providers";
import { useGatewayStatus } from "@/hooks/use-gateway-status";
import { cn } from "@/lib/utils";

type Pending = { title: string; ops: Record<string, unknown>[]; form?: { kind: string; values: Record<string, unknown> } };

type BalanceListState =
  | { kind: "idle" }
  | { kind: "loading" }
  | { kind: "ok"; entries: ProviderBalanceLatestEntry[] }
  | { kind: "error"; detail: string };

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

/** 接入方清单（M2.1，设计 4.2）：每张卡回答「这是谁、有没有密钥、开了几条线路」。 */
export function Providers() {
  const can = useCan();
  const canWrite = can("config.write");
  const canProbe = can("probe.run");
  const canReadBalance = canReadProviderBalance(can);
  const [providers, setProviders] = useState<Provider[]>([]);
  const [endpoints, setEndpoints] = useState<Endpoint[]>([]);
  const [presetsState, setPresetsState] = useState<PresetsState>({ kind: "unavailable", detail: "读取中…" });
  const [refConfigured, setRefConfigured] = useState<Map<string, boolean>>(new Map());
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [wizardOpen, setWizardOpen] = useState(false);
  const [editing, setEditing] = useState<Provider | null>(null);
  const [secretFor, setSecretFor] = useState<Provider | null>(null);
  const [probeFor, setProbeFor] = useState<Provider | null>(null);
  const [balanceOpen, setBalanceOpen] = useState(false);
  const [balanceRefreshKey, setBalanceRefreshKey] = useState(0);
  const [balanceLatest, setBalanceLatest] = useState<BalanceListState>({ kind: "idle" });
  // 新建接入方要两次确认：网关按「改动前状态」校验同一份文档里的每一条，
  // 所以「建接入方」与「给它配密钥、开线路」不能放同一份文档里（实测会被判「接入方不存在」）。
  const [queue, setQueue] = useState<Pending[]>([]);
  const pending = queue[0] ?? null;
  // #431：多段进度（已落库段数 / 总段数），用于第 K/N 段提示与未完成关闭确认
  const [appliedCount, setAppliedCount] = useState(0);
  const [segmentTotal, setSegmentTotal] = useState(0);
  const [confirmEndOpen, setConfirmEndOpen] = useState(false);
  const setPending = (next: Pending | null) => {
    setQueue(next ? [next] : []);
    setAppliedCount(0);
    setSegmentTotal(next ? 1 : 0);
  };
  // WP5D-1：向导里勾选的官方计价草案，等接入配置全部落库后再打开确认面板
  const [wizardDrafts, setWizardDrafts] = useState<PricingDraft[]>([]);
  const [draftQueue, setDraftQueue] = useState<PricingDraft[]>([]);
  const [draftSheetOpen, setDraftSheetOpen] = useState(false);
  const [draftSheetDrafts, setDraftSheetDrafts] = useState<PricingDraft[]>([]);

  const { state } = useGatewayStatus();
  const snapshot = state?.kind === "ok" ? state.snapshot : null;

  const load = useCallback(() => {
    setLoading(true);
    Promise.all([fetchProviders(), fetchEndpoints(), fetchPresets()])
      .then(([providerList, endpointPayload, presets]) => {
        setProviders(providerList);
        setEndpoints(endpointPayload.endpoints);
        setPresetsState(presets);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
    // 环境变量清单只用来判断老行（env 模式）到底有没有密钥；读不到不影响页面
    fetchGatewayConfig()
      .then((config) => {
        if (config.kind !== "ok") return;
        setRefConfigured(new Map(config.info.credential_refs.map((item) => [item.name, item.configured])));
      })
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  // 打开页面读取 latest 摘要，并对缺失 / 超过 5 分钟的支持类接入方自动批量刷新；无权限时不请求。
  useEffect(() => {
    if (!canReadBalance) {
      setBalanceLatest({ kind: "idle" });
      return;
    }
    let alive = true;
    setBalanceLatest({ kind: "loading" });
    fetchProviderBalanceLatestWithAutoRefresh(undefined, {
      onUpdate: (data) => {
        if (alive) setBalanceLatest({ kind: "ok", entries: data.providers });
      },
    }).then((res) => {
      if (!alive) return;
      if (res.kind === "error") setBalanceLatest({ kind: "error", detail: res.detail });
      else setBalanceLatest({ kind: "ok", entries: res.data.providers });
    });
    return () => {
      alive = false;
    };
  }, [canReadBalance, balanceRefreshKey]);

  const presets = presetsState.kind === "ok" ? presetsState.presets : [];
  const skipped = useMemo(() => skippedEndpointIds(snapshot?.diagnostics, endpoints), [snapshot?.diagnostics, endpoints]);
  const byProvider = useMemo(() => {
    const map = new Map<string, Endpoint[]>();
    for (const endpoint of endpoints) {
      const list = map.get(endpoint.provider_id) ?? [];
      list.push(endpoint);
      map.set(endpoint.provider_id, list);
    }
    return map;
  }, [endpoints]);

  const rows = useMemo(
    () =>
      sortProviders(providers).map((provider) => {
        const own = byProvider.get(provider.id) ?? [];
        const credential: CredentialState = credentialStateOf(provider, skipped, own, refConfigured);
        return { provider, own, credential, credentialDiagnostic: skippedDiagnostic(snapshot?.diagnostics, own) };
      }),
    [providers, byProvider, skipped, refConfigured, snapshot?.diagnostics],
  );

  const missing = rows.filter((row) => row.credential === "missing").length;

  // 关闭或结束多段流程：清空未确认段并刷新页面数据；已落库段保留（不撤销、不重试）。
  const finishQueue = () => {
    setQueue([]);
    setWizardDrafts([]);
    setAppliedCount(0);
    setSegmentTotal(0);
    setConfirmEndOpen(false);
    load();
    // 配置确认框关闭后再打开草案 Sheet，避免盖住确认框的「完成」按钮
    if (draftQueue.length > 0) {
      setDraftSheetDrafts(draftQueue);
      setDraftQueue([]);
      setDraftSheetOpen(true);
    }
  };

  const balanceById = useMemo(() => {
    const map = new Map<string, ProviderBalanceLatestEntry>();
    if (balanceLatest.kind === "ok") {
      for (const entry of balanceLatest.entries) map.set(entry.provider_id, entry);
    }
    return map;
  }, [balanceLatest]);

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div className="min-w-0">
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">接入方</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            谁提供 API：这家是官方还是云厂商、手里有没有密钥、开了几条线路。
            {missing > 0 ? <span className="ml-1.5 whitespace-nowrap text-warn">{missing} 家缺密钥（线路不会被加载）</span> : null}
          </p>
        </div>
        {/* 一条都没有时，空态里已经有主按钮，这里不再重复一个 */}
        {rows.length > 0 && (canWrite || canReadBalance) ? (
          <div className="ml-auto flex flex-wrap justify-end gap-2">
            {canReadBalance ? (
              <Button
                variant="outline"
                className="h-8.5"
                data-testid="provider-balance-batch"
                title="立即强制刷新全部接入方余额；打开页面已自动刷新过期快照"
                onClick={() => setBalanceOpen(true)}
              >
                <Wallet className="mr-1.5 size-3.5" /> 查询全部余额
              </Button>
            ) : null}
            {canWrite ? (
              <Button className="h-8.5 bg-primary" onClick={() => setWizardOpen(true)}>
                <Plus animated={false} className="mr-1.5 size-3.5" /> 新增接入方
              </Button>
            ) : null}
          </div>
        ) : null}
      </div>

      {canReadBalance && balanceLatest.kind === "error" ? (
        <div
          data-testid="provider-balance-list-error"
          className="mb-3 flex flex-wrap items-center gap-2 rounded-ctl border border-warn/35 bg-warn/6 px-3 py-2 text-[length:var(--text-table)] text-warn"
        >
          <span>上游余额摘要读取失败：{balanceLatest.detail}</span>
          <button
            type="button"
            className="text-primary underline underline-offset-2"
            onClick={() => setBalanceRefreshKey((value) => value + 1)}
          >
            重试
          </button>
        </div>
      ) : null}

      {loading && providers.length === 0 ? (
        <div className="glass flex items-center justify-center gap-2 rounded-card py-16 text-[length:var(--text-page-desc)] text-muted-foreground">
          <Loader2 animated={false} className="size-4 animate-spin" /> 读取登记库…
        </div>
      ) : error ? (
        <div className="glass rounded-card px-6 py-16 text-center">
          <div className="text-[length:var(--text-body)] font-medium text-destructive">读取失败：{error}</div>
          <p className="mt-1.5 text-[length:var(--text-section-title)] text-muted-foreground">检查管理面的 GATEWAY_REGISTRY_SQLITE_PATH 是否指向登记库。</p>
        </div>
      ) : rows.length === 0 ? (
        <div className="glass rounded-card px-6 py-16 text-center">
          <div className="text-[length:var(--text-body)] font-medium">还没登记任何接入方</div>
          <p className="mt-1.5 text-[length:var(--text-section-title)] text-muted-foreground">先选一个厂商模板，密钥和默认线路会一起带出来。</p>
          {canWrite ? (
            <Button className="mt-4 h-8.5 bg-primary" onClick={() => setWizardOpen(true)}>
              <Plus animated={false} className="mr-1.5 size-3.5" /> 新增接入方
            </Button>
          ) : null}
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-3.5 xl:grid-cols-2">
          {rows.map(({ provider, own, credential, credentialDiagnostic }) => {
            const enabledLines = own.filter((endpoint) => endpoint.enabled).length;
            const red = credential === "missing";
            return (
              <article
                key={provider.id}
                className={cn(
                  "glass rounded-card border px-4.5 py-4",
                  red ? "border-warn/45" : "border-border",
                )}
              >
                <div className="flex items-start gap-3">
                  <ProviderLogo
                    logo={provider.logo}
                    name={provider.name}
                    logoColor={provider.logo_color}
                    className="size-9 rounded-lg text-[length:var(--text-sheet-title)]"
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-baseline gap-2">
                      <Link to={"/providers/" + provider.id} className="truncate text-[length:var(--text-sheet-title)] font-semibold hover:text-primary">
                        {provider.name}
                      </Link>
                      <span className="rounded-chip border border-border/70 px-1 text-[length:var(--text-caption)] leading-4 text-faint">
                        {presetName(presets, provider.type)}
                      </span>
                      {provider.enabled ? null : (
                        <span className="rounded-chip border border-border/70 px-1 text-[length:var(--text-caption)] leading-4 text-faint">已停用</span>
                      )}
                    </div>
                    <div className="mt-0.5 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[length:var(--text-caption)] text-faint">
                      <code className="rounded-chip bg-foreground/5 px-1 py-px font-mono text-[length:var(--text-caption)] text-muted-foreground">{provider.id}</code>
                      <span>{own.length} 条线路</span>
                      {own.length === 0 ? <span className="text-warn">缺线路</span> : null}
                      <span>启用 {enabledLines} 条</span>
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
                    <div className="mt-1.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[length:var(--text-table)]">
                      <span
                        className={cn(
                          "size-1.5 rounded-full",
                          red ? "bg-warn" : credential === "unknown" ? "bg-off" : "bg-ok",
                        )}
                      />
                      {red && canWrite ? (
                        // 设计 4.2：缺密钥的红标点一下直接进换钥
                        <button type="button" onClick={() => setSecretFor(provider)} className="whitespace-nowrap text-warn underline-offset-2 hover:underline">
                          {CREDENTIAL_TEXT[credential]}
                        </button>
                      ) : (
                        <span className={cn(red ? "text-warn" : "text-ink-2")}>{CREDENTIAL_TEXT[credential]}</span>
                      )}
                      <span className="text-faint">{credentialDetail(provider, credential, credentialDiagnostic)}</span>
                    </div>
                    {canReadBalance && balanceLatest.kind === "ok" ? (
                      <ProviderBalanceLine
                        entry={
                          balanceById.get(provider.id) ?? {
                            provider_id: provider.id,
                            provider_name: provider.name,
                          }
                        }
                      />
                    ) : null}
                  </div>
                  {(canWrite || canProbe) ? <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button variant="ghost" size="icon" className="size-7 shrink-0 text-muted-foreground" aria-label={"更多操作 " + provider.id}>
                        <MoreHorizontal className="size-4" />
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end" className="w-40">
                      <DropdownMenuItem onSelect={() => setEditing(provider)}>编辑</DropdownMenuItem>
                      <DropdownMenuItem disabled={own.length === 0} onSelect={() => setProbeFor(provider)}>
                        测试全部线路
                      </DropdownMenuItem>
                      <DropdownMenuItem onSelect={() => setSecretFor(provider)}>{red ? "录入密钥" : "换密钥"}</DropdownMenuItem>
                      <DropdownMenuItem
                        onSelect={() =>
                          setPending(
                            provider.enabled
                              ? { title: "停用接入方 " + provider.name, ops: [{ op: "provider.disable", id: provider.id }] }
                              : { title: "启用接入方 " + provider.name, ops: [enableOp(provider)] },
                          )
                        }
                      >
                        {provider.enabled ? "停用" : "启用"}
                      </DropdownMenuItem>
                    </DropdownMenuContent>
                  </DropdownMenu> : null}
                </div>
              </article>
            );
          })}
        </div>
      )}

      <ProviderWizard
        open={wizardOpen}
        onOpenChange={setWizardOpen}
        presetsState={presetsState}
        providers={providers}
        endpoints={endpoints}
        onSubmit={(ops, title, pricingDrafts, postSteps) => {
          setWizardOpen(false);
          setWizardDrafts(pricingDrafts ?? []);
          const [create, ...rest] = ops;
          const steps: Pending[] = [{ title, ops: [create] }];
          // 次段标题按本次是否含线路生成：有线路为「给新建的接入方配密钥与线路（第 2 段）」，无线路只写「配密钥」
          if (rest.length > 0) steps.push({ title: secondStageTitle(rest), ops: rest });
          for (const step of postSteps ?? []) steps.push(step);
          setQueue(steps);
          setAppliedCount(0);
          setSegmentTotal(steps.length);
        }}
      />

      <ProviderEditSheet
        open={editing !== null}
        onOpenChange={(open) => {
          if (!open) setEditing(null);
        }}
        provider={editing}
        presets={presets}
        credentialState={editing ? credentialStateOf(editing, skipped, byProvider.get(editing.id) ?? [], refConfigured) : "unknown"}
        credentialDiagnostic={editing ? skippedDiagnostic(snapshot?.diagnostics, byProvider.get(editing.id) ?? []) : undefined}
        onSecret={() => {
          const target = editing;
          setEditing(null);
          setSecretFor(target);
        }}
        onSubmit={(ops, form) => {
          const title = "编辑接入方 " + (editing?.name ?? "");
          setEditing(null);
          setPending({ title, ops, form });
        }}
      />

      <ProviderSecretSheet
        open={secretFor !== null}
        onOpenChange={(open) => {
          if (!open) setSecretFor(null);
        }}
        provider={secretFor}
        onSubmit={(ops) => {
          const title = (secretFor?.credential_mode === "stored" ? "换密钥 " : "录入密钥 ") + (secretFor?.name ?? "");
          setSecretFor(null);
          setPending({ title, ops });
        }}
      />

      <ProviderProbeDialog
        open={probeFor !== null}
        onOpenChange={(open) => {
          if (!open) setProbeFor(null);
        }}
        title={"测试 " + (probeFor?.name ?? "") + " 的全部线路"}
        endpoints={probeFor ? (byProvider.get(probeFor.id) ?? []) : []}
      />

      {canReadBalance ? (
        <ProviderBalanceBatchDialog
          open={balanceOpen}
          onOpenChange={setBalanceOpen}
          providers={providers}
          onCompleted={() => setBalanceRefreshKey((value) => value + 1)}
        />
      ) : null}

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => {
          if (open) return;
          if (appliedCount === 0 || appliedCount >= segmentTotal) {
            finishQueue();
            return;
          }
          // 已有前段落库且当前段未确认：先显式确认，不静默丢弃后续段
          setConfirmEndOpen(true);
        }}
        title={
          pending
            ? pending.title +
              (segmentTotal > 1
                ? "（第 " + Math.min(appliedCount + 1, segmentTotal) + "/" + segmentTotal + " 段）"
                : "")
            : ""
        }
        ops={pending?.ops ?? null}
        followingOps={queue.slice(1).flatMap((step) => step.ops)}
        form={pending?.form ?? null}
        onApplied={() => {
          // 每段落库后立即刷新列表：首段落库后若次段取消，新建的接入方要立刻显示为缺密钥/缺线路
          load();
          if (queue.length > 1) {
            setAppliedCount((prev) => prev + 1);
            setQueue((prev) => prev.slice(1));
            return;
          }
          setAppliedCount((prev) => prev + 1);
          if (wizardDrafts.length > 0) {
            setDraftQueue(wizardDrafts);
            setWizardDrafts([]);
          }
        }}
      />

      <Dialog open={confirmEndOpen} onOpenChange={(next) => { if (!next) setConfirmEndOpen(false); }}>
        <DialogContent className="glass max-w-[560px] rounded-card border-border sm:max-w-[560px]">
          <DialogHeader>
            <DialogTitle className="text-[length:var(--text-dialog-title)]">还有未确认的分段</DialogTitle>
            <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
              已完成 {appliedCount} 段、第 {appliedCount + 1} 段及后续未确认；结束流程后已落库段保留，未确认段不执行。
            </DialogDescription>
          </DialogHeader>
          <DialogFooter className="gap-2">
            <Button variant="outline" className="h-8.5" onClick={() => setConfirmEndOpen(false)}>
              继续确认
            </Button>
            <Button className="h-8.5 bg-primary" onClick={finishQueue}>
              结束流程
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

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
