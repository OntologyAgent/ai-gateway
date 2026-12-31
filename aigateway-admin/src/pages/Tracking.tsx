import { useCallback, useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Loader2, Play, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useCan } from "@/lib/permissions";
import { TrackingProposalDetailSheet } from "@/components/app/TrackingProposalDetailSheet";
import { TrackingProvidersPanel } from "@/components/app/tracking/TrackingProvidersPanel";
import { TrackingRunsPanel } from "@/components/app/tracking/TrackingRunsPanel";
import { TrackingProposalsPanel } from "@/components/app/tracking/TrackingProposalsPanel";
import { TrackingSourceFormSheet } from "@/components/app/TrackingSourceFormSheet";
import { PriceFormSheet } from "@/components/app/PriceFormSheet";
import { RuleFormSheet } from "@/components/app/RuleFormSheet";
import { ProviderFeeFormSheet } from "@/components/app/ProviderFeeFormSheet";
import { CreditPackFormSheet } from "@/components/app/CreditPackFormSheet";
import { BillingPlanFormSheet } from "@/components/app/BillingPlanFormSheet";
import { EndpointFormSheet } from "@/components/app/EndpointFormSheet";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { useWriteConfirm } from "@/hooks/use-write-confirm";
import type { ConfirmActionResult } from "@/lib/confirm";
import { fetchProviders, type Provider } from "@/lib/changes";
import {
  createTrackingSource,
  fetchTrackingOverview,
  fetchTrackingProposals,
  fetchTrackingProviders,
  fetchTrackingRuns,
  proposalPrefill,
  retryTrackingSource,
  runStatusLabel,
  setTrackingProvider,
  syntheticEndpoint,
  triggerLabel,
  triggerTrackingRun,
  updateTrackingSource,
  type TrackingOverview,
  type TrackingProposal,
  type TrackingProvider,
  type TrackingRun,
  type TrackingSource,
} from "@/lib/tracking";
import { formatTrackingRunNotice } from "@/lib/trackingChat";

type Tab = "providers" | "runs" | "proposals";
type Notice = { tone: "ok" | "warn"; text: string };
type SourceSheetState = { mode: "create" | "override"; source: TrackingSource | null };

/** 上游动态跟踪（V1.2 WP5A/5B）：接入方与数据源、运行记录与单源结果、提案确认生效。 */
export function Tracking() {
  const can = useCan();
  const canWrite = can("config.write");
  const canPrice = can("price.write");
  const [searchParams] = useSearchParams();
  const [tab, setTab] = useState<Tab>("providers");
  const [providers, setProviders] = useState<TrackingProvider[]>([]);
  const [runs, setRuns] = useState<TrackingRun[]>([]);
  const [proposals, setProposals] = useState<TrackingProposal[]>([]);
  const [overview, setOverview] = useState<TrackingOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [runsError, setRunsError] = useState<string | null>(null);
  const [proposalsError, setProposalsError] = useState<string | null>(null);
  const [selectedProviderId, setSelectedProviderId] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [running, setRunning] = useState(false);
  const [retryingKey, setRetryingKey] = useState<string | null>(null);
  const writer = useWriteConfirm();
  const [sourceSheet, setSourceSheet] = useState<SourceSheetState | null>(null);
  const [proposalFilter, setProposalFilter] = useState("pending");
  const [detailProposalId, setDetailProposalId] = useState<string | null>(null);
  const [detailRefresh, setDetailRefresh] = useState(0);
  const [targetForm, setTargetForm] = useState<{
    kind: string;
    entry: Record<string, unknown>;
    proposalId: string;
    proposalTitle: string;
    from: string | null;
    to: string | null;
  } | null>(null);
  const [plan, setPlan] = useState<{ ops: Record<string, unknown>[]; proposalId: string; title: string; form?: { kind: string; values: Record<string, unknown> } } | null>(null);
  const [providerList, setProviderList] = useState<Provider[]>([]);

  const load = useCallback(() => {
    setLoading(true);
    fetchTrackingProviders()
      .then((payload) => {
        setProviders(payload.providers);
        setSelectedProviderId((prev) => {
          if (prev && payload.providers.some((item) => item.provider_id === prev)) return prev;
          return (
            payload.providers.find((item) => item.tracking_enabled)?.provider_id ??
            payload.providers[0]?.provider_id ??
            null
          );
        });
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
    fetchTrackingRuns(50)
      .then((payload) => {
        setRuns(payload.runs);
        setRunsError(null);
      })
      .catch((e: Error) => setRunsError(e.message));
    fetchTrackingProposals({ status: proposalFilter === "all" ? undefined : proposalFilter, limit: 100 })
      .then((payload) => {
        setProposals(payload.proposals);
        setProposalsError(null);
      })
      .catch((e: Error) => setProposalsError(e.message));
    fetchTrackingOverview()
      .then(setOverview)
      .catch(() => setOverview(null));
  }, [proposalFilter]);

  useEffect(() => {
    load();
  }, [load]);

  const selectedProvider = useMemo(
    () => providers.find((item) => item.provider_id === selectedProviderId) ?? providers[0] ?? null,
    [providers, selectedProviderId]
  );

  const triggerRun = () => {
    writer.open({
      kind: "tracking_run",
      target: "all",
      params: {},
      title: "确认执行上游跟踪运行",
      confirmLabel: "确认运行",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        setRunning(true);
        try {
          const result = await triggerTrackingRun(undefined, token);
          return {
            ok: true,
            message:
              "运行完成：来源 " + String(result.source_count ?? 0) +
              " · 变化 " + String(result.changed_count ?? 0) +
              " · 失败 " + String(result.failed_count ?? 0) +
              " · 提案新建 " + String(result.proposals_created ?? 0) +
              " · 合并 " + String(result.proposals_merged ?? 0),
          };
        } catch (e) {
          return { ok: false, failure: e instanceof Error ? e.message : "触发运行失败" };
        } finally {
          setRunning(false);
        }
      },
      onDone: (res) => {
        setNotice({ tone: "ok", text: res.message ?? "运行完成" });
        load();
      },
    });
  };

  const retrySource = (providerId: string, sourceId: string) => {
    if (!canWrite) return;
    const key = providerId + "/" + sourceId;
    writer.open({
      kind: "tracking_run",
      target: key,
      params: {},
      title: "确认重试数据源 " + key,
      confirmLabel: "确认重试",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        setRetryingKey(key);
        try {
          const result = await retryTrackingSource(providerId, sourceId, token);
          return { ok: true, message: formatTrackingRunNotice(result, { providerId, sourceId }) };
        } catch (e) {
          return { ok: false, failure: e instanceof Error ? e.message : "重试数据源失败" };
        } finally {
          setRetryingKey(null);
        }
      },
      onDone: (res) => {
        setNotice({ tone: "ok", text: res.message ?? "重试完成" });
        load();
      },
    });
  };

  const toggleProvider = async (provider: TrackingProvider) => {
    if (!canWrite) return;
    setNotice(null);
    const next = provider.explicit_enabled === false;
    try {
      await setTrackingProvider(provider.provider_id, next);
      setSelectedProviderId(provider.provider_id);
      setNotice({ tone: "ok", text: (next ? "已显式开启：" : "已显式关闭：") + provider.provider_id });
      load();
    } catch (e) {
      setNotice({ tone: "warn", text: e instanceof Error ? e.message : "更新跟踪开关失败" });
    }
  };

  const toggleSource = async (source: TrackingSource) => {
    if (!canWrite || !selectedProvider) return;
    setNotice(null);
    try {
      await updateTrackingSource(selectedProvider.provider_id, source.source_id, { enabled: !source.enabled });
      setNotice({ tone: "ok", text: (source.enabled ? "已停用来源：" : "已启用来源：") + source.source_id });
      load();
    } catch (e) {
      setNotice({ tone: "warn", text: e instanceof Error ? e.message : "更新来源失败" });
    }
  };

  const submitSource = async (values: Record<string, unknown>): Promise<string | null> => {
    if (!selectedProvider || !sourceSheet) return "没有选中的接入方";
    try {
      if (sourceSheet.mode === "create") {
        await createTrackingSource(selectedProvider.provider_id, values);
      } else if (sourceSheet.source) {
        await updateTrackingSource(selectedProvider.provider_id, sourceSheet.source.source_id, values);
      }
      load();
      return null;
    } catch (e) {
      return e instanceof Error ? e.message : "保存数据源失败";
    }
  };

  useEffect(() => {
    const wantedTab = searchParams.get("tab");
    if (wantedTab === "providers" || wantedTab === "runs" || wantedTab === "proposals") setTab(wantedTab);
    const wantedProposal = searchParams.get("proposal");
    if (wantedProposal) {
      setTab("proposals");
      setDetailProposalId(wantedProposal);
    }
    // 只在进入页面时读取一次查询参数
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const openTargetForm = async (proposal: TrackingProposal) => {
    const op = proposal.target_op || "";
    const kindByOp: Record<string, string> = {
      "price.publish": "price",
      "price_rule.publish": "rule",
      "billing_plan.publish": "plan",
      "credit_pack.publish": "pack",
      "provider_fee.publish": "fee",
      "endpoint.upsert": "endpoint",
    };
    const kind = kindByOp[op];
    if (!kind) {
      setNotice({ tone: "warn", text: "该提案没有可用的发布操作，可以忽略或驳回。" });
      return;
    }
    if (kind === "endpoint" && providerList.length === 0) {
      try {
        setProviderList(await fetchProviders());
      } catch {
        setProviderList([]);
      }
    }
    setTargetForm({
      kind,
      entry: proposalPrefill(proposal),
      proposalId: proposal.id,
      proposalTitle: proposal.title,
      from: proposal.effective_from ?? null,
      to: proposal.effective_to ?? null,
    });
  };

  const submitTargetOps = (ops: Record<string, unknown>[], form?: { kind: string; values: Record<string, unknown> }) => {
    const current = targetForm;
    setTargetForm(null);
    if (!current) return;
    setPlan({ ops, proposalId: current.proposalId, title: "跟踪提案确认：" + current.proposalTitle, form });
  };

  const notReady = error === "tracking_not_ready" || Boolean(error && (error.includes("跟踪表") || error.includes("tracking")));

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">上游跟踪</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            跟踪已启用接入方的官方公开页面：同步模板数据源、按主机串行抓取并保存原文快照与内容哈希；内容变化才进入分析，模型不可用时退化为规则差异并标记人工核对。每日任务默认关闭，可手动触发单次运行。
          </p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex items-center gap-2">
            <Button variant="outline" className="h-8.5" onClick={load} disabled={loading || running}>
              <RefreshCw className={"mr-1.5 size-3.5 " + (loading ? "animate-spin" : "")} /> 刷新
            </Button>
            <Button className="h-8.5 bg-primary" onClick={triggerRun} disabled={running}>
              {running ? <Loader2 animated={false} className="mr-1.5 size-3.5 animate-spin" /> : <Play className="mr-1.5 size-3.5" />}
              {running ? "运行中…" : "手动触发运行"}
            </Button>
          </div>
        ) : null}
      </div>

      {notice ? (
        <div
          className={
            "mb-4 rounded-ctl border px-3 py-2 text-[length:var(--text-section-title)] " +
            (notice.tone === "ok" ? "border-ok/30 bg-ok/8 text-ok" : "border-warn/30 bg-warn/8 text-warn")
          }
        >
          {notice.text}
        </div>
      ) : null}

      <Tabs value={tab} onValueChange={(value) => setTab(value as Tab)} className="gap-0">
        <div className="mb-4 flex flex-wrap items-center gap-2">
          <TabsList aria-label="上游跟踪">
            {(
              [
                ["providers", "接入方与数据源", providers.length],
                ["runs", "运行记录", runs.length],
                ["proposals", proposalFilter === "pending" ? "待处理提案" : "提案", proposalFilter === "pending" ? overview?.pending.total ?? proposals.length : proposals.length],
              ] as [Tab, string, number][]
            ).map(([key, label, count]) => (
              <TabsTrigger key={key} value={key}>
                {label}
                <span className="font-mono text-[length:var(--text-caption)] tabular-nums opacity-70">{count}</span>
              </TabsTrigger>
            ))}
          </TabsList>
          {overview?.last_run ? (
            <span className="ml-auto text-[length:var(--text-table)] text-faint">
              最近运行：{triggerLabel(overview.last_run.trigger)} · {runStatusLabel(overview.last_run.status)} · 变化 {overview.last_run.changed_count} · 失败 {overview.last_run.failed_count}
            </span>
          ) : null}
        </div>

        <TabsContent value="providers">
        <TrackingProvidersPanel
          providers={providers}
          selectedProvider={selectedProvider}
          loading={loading}
          error={error}
          notReady={notReady}
          canWrite={canWrite}
          retryingKey={retryingKey}
          onSelectProvider={setSelectedProviderId}
          onToggleProvider={toggleProvider}
          onToggleSource={toggleSource}
          onRetrySource={(source) => {
            if (selectedProvider) void retrySource(selectedProvider.provider_id, source.source_id);
          }}
          onCreateSource={() => setSourceSheet({ mode: "create", source: null })}
          onEditSource={(source) => setSourceSheet({ mode: "override", source })}
        />
        </TabsContent>

        <TabsContent value="runs">
        <TrackingRunsPanel
          runs={runs}
          runsError={runsError}
          loading={loading}
          canWrite={canWrite}
          running={running}
          retryingKey={retryingKey}
          onTriggerRun={triggerRun}
          onRetryItem={(providerId, sourceId) => void retrySource(providerId, sourceId)}
        />
        </TabsContent>

        <TabsContent value="proposals">
        <TrackingProposalsPanel
          proposals={proposals}
          proposalsError={proposalsError}
          loading={loading}
          proposalFilter={proposalFilter}
          onFilterChange={setProposalFilter}
          onOpenProposal={setDetailProposalId}
        />
        </TabsContent>
      </Tabs>

      {sourceSheet && selectedProvider ? (
        <TrackingSourceFormSheet
          open={sourceSheet !== null}
          onOpenChange={(open) => {
            if (!open) setSourceSheet(null);
          }}
          mode={sourceSheet.mode}
          providerId={selectedProvider.provider_id}
          source={sourceSheet.source}
          onSubmit={submitSource}
        />
      ) : null}

      <TrackingProposalDetailSheet
        proposalId={detailProposalId}
        refreshToken={detailRefresh}
        canWrite={canWrite}
        canPrice={canPrice}
        onClose={() => setDetailProposalId(null)}
        onNotice={setNotice}
        onChanged={load}
        onPrefill={openTargetForm}
      />

      {targetForm?.kind === "price" ? (
        <PriceFormSheet
          open
          onOpenChange={(open) => {
            if (!open) setTargetForm(null);
          }}
          entry={null}
          initial={targetForm.entry}
          effectiveTimes={{ from: targetForm.from, to: targetForm.to }}
          onSubmit={submitTargetOps}
        />
      ) : null}
      {targetForm?.kind === "rule" ? (
        <RuleFormSheet
          open
          onOpenChange={(open) => {
            if (!open) setTargetForm(null);
          }}
          entry={null}
          initial={targetForm.entry}
          effectiveTimes={{ from: targetForm.from, to: targetForm.to }}
          onSubmit={submitTargetOps}
        />
      ) : null}
      {targetForm?.kind === "fee" ? (
        <ProviderFeeFormSheet
          open
          onOpenChange={(open) => {
            if (!open) setTargetForm(null);
          }}
          entry={null}
          initial={targetForm.entry}
          effectiveTimes={{ from: targetForm.from, to: targetForm.to }}
          onSubmit={submitTargetOps}
        />
      ) : null}
      {targetForm?.kind === "pack" ? (
        <CreditPackFormSheet
          open
          onOpenChange={(open) => {
            if (!open) setTargetForm(null);
          }}
          entry={null}
          initial={targetForm.entry}
          effectiveTimes={{ from: targetForm.from, to: targetForm.to }}
          onSubmit={submitTargetOps}
        />
      ) : null}
      {targetForm?.kind === "plan" ? (
        <BillingPlanFormSheet
          open
          onOpenChange={(open) => {
            if (!open) setTargetForm(null);
          }}
          entry={null}
          initial={targetForm.entry}
          effectiveTimes={{ from: targetForm.from, to: targetForm.to }}
          onSubmit={submitTargetOps}
        />
      ) : null}
      {targetForm?.kind === "endpoint" ? (
        <EndpointFormSheet
          open
          onOpenChange={(open) => {
            if (!open) setTargetForm(null);
          }}
          endpoint={syntheticEndpoint({
            id: targetForm.proposalId,
            provider_id: String(targetForm.entry.provider_id || ""),
            payload: { proposed_fields: targetForm.entry },
          } as unknown as TrackingProposal)}
          providers={providerList}
          defaultProviderId={targetForm.entry.provider_id ? String(targetForm.entry.provider_id) : undefined}
          onSubmit={submitTargetOps}
        />
      ) : null}

      <ActionConfirmDialog {...writer.dialogProps} />
      <PlanApplyDialog
        open={plan !== null}
        onOpenChange={(open) => {
          if (!open) setPlan(null);
        }}
        title={plan?.title ?? ""}
        ops={plan?.ops ?? null}
        proposalId={plan?.proposalId}
        form={plan?.form ?? null}
        onApplied={() => {
          const pid = plan?.proposalId;
          load();
          if (pid) {
            setDetailProposalId(pid);
            setDetailRefresh((value) => value + 1);
          }
        }}
      />
    </>
  );
}
