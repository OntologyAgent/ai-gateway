import { useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { protocolLabel, type Endpoint } from "@/lib/endpoints";
import {
  buildManageDiff,
  buildManageView,
  chunkChangeOps,
  groupProviderModels,
  managePendingHint,
  modelManagePreview,
  type ManageGroup,
  type ManagePendingSnapshot,
} from "@/lib/providerModelManage";
import { fetchProviderModelSync, modelSyncConflictText } from "@/lib/providerModelSync";
import type { Preset, ProviderModel } from "@/lib/presets";
import { cn } from "@/lib/utils";

type RemoteState =
  | { kind: "loading" }
  | { kind: "ready"; models: ProviderModel[] }
  | { kind: "error"; detail: string };

type SegmentRun = { chunks: Record<string, unknown>[][]; index: number };

type RunSummary = { completed: string[]; failed: string | null; totalSegments: number };

/** #353 已有接入方模型管理与线路移除：按模型勾选增减、单条删除（停用），复用现有计划卡/确认卡/结果卡。 */
export function ProviderModelManageDialog({
  open,
  onOpenChange,
  provider,
  preset,
  endpoints,
  snapshot,
  onRefresh,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  provider: { id: string; name: string; enabled: boolean };
  preset: Preset | null;
  endpoints: Endpoint[];
  snapshot: ManagePendingSnapshot | null;
  onRefresh: () => void | Promise<void>;
}) {
  const [remoteState, setRemoteState] = useState<RemoteState>({ kind: "loading" });
  const [reloadKey, setReloadKey] = useState(0);
  const [selectionOverrides, setSelectionOverrides] = useState<Map<string, boolean>>(new Map());
  const [selectedCandidates, setSelectedCandidates] = useState<Set<string>>(new Set());
  const [removedLineIds, setRemovedLineIds] = useState<Set<string>>(new Set());
  const [run, setRun] = useState<SegmentRun | null>(null);
  const [currentApplied, setCurrentApplied] = useState(false);
  const [summary, setSummary] = useState<RunSummary | null>(null);

  const own = useMemo(
    () => endpoints.filter((endpoint) => endpoint.provider_id === provider.id),
    [endpoints, provider.id],
  );
  const groups = useMemo(() => groupProviderModels(own), [own]);
  const needsRemote = Boolean(preset?.models_url);

  useEffect(() => {
    if (!open || !needsRemote) return;
    let cancelled = false;
    fetchProviderModelSync(provider.id).then((result) => {
      if (cancelled) return;
      if (result.kind === "error") {
        setRemoteState({ kind: "error", detail: result.detail });
        return;
      }
      setRemoteState({ kind: "ready", models: result.data.remote_models ?? [] });
    });
    return () => {
      cancelled = true;
    };
  }, [open, needsRemote, provider.id, reloadKey]);

  const remoteModels = needsRemote && remoteState.kind === "ready" ? remoteState.models : null;
  const view = useMemo(
    () => buildManageView({ providerId: provider.id, preset, endpoints, remoteModels }),
    [provider.id, preset, endpoints, remoteModels],
  );
  const candidates = view.candidates;

  const selectedModels = useMemo(() => {
    const next = new Set<string>();
    for (const group of groups) {
      const selected = selectionOverrides.has(group.modelName)
        ? selectionOverrides.get(group.modelName) === true
        : group.checked;
      if (selected) next.add(group.modelName);
    }
    for (const id of selectedCandidates) next.add(id);
    return next;
  }, [groups, selectionOverrides, selectedCandidates]);

  const diff = useMemo(
    () =>
      buildManageDiff({
        providerId: provider.id,
        preset,
        endpoints,
        remoteModels,
        selectedModels,
        removedLineIds,
      }),
    [provider.id, preset, endpoints, remoteModels, selectedModels, removedLineIds],
  );
  const chunks = useMemo(() => chunkChangeOps(diff.ops), [diff.ops]);
  const preview = modelManagePreview(diff);
  const pendingHint = managePendingHint(snapshot);

  const candidateHint = !preset
    ? "读不到模板或模板没有可选的模型清单，请关闭后用「添加线路」手动添加"
    : preset.models_url
      ? null
      : preset.default_models.length > 0
        ? "候选模型来自模板默认模型清单"
        : "这个模板没有可选的模型清单，请关闭后用「添加线路」手动添加";

  const retryRemote = useCallback(() => {
    setRemoteState({ kind: "loading" });
    setReloadKey((value) => value + 1);
  }, []);

  const toggleGroup = (group: ManageGroup) => {
    setSelectionOverrides((prev) => {
      const next = new Map(prev);
      const current = prev.has(group.modelName) ? prev.get(group.modelName) === true : group.checked;
      next.set(group.modelName, !current);
      return next;
    });
  };

  const toggleCandidate = (candidateId: string) => {
    setSelectedCandidates((prev) => {
      const next = new Set(prev);
      if (next.has(candidateId)) next.delete(candidateId);
      else next.add(candidateId);
      return next;
    });
  };

  const toggleRemovedLine = (endpointId: string) => {
    setRemovedLineIds((prev) => {
      const next = new Set(prev);
      if (next.has(endpointId)) next.delete(endpointId);
      else next.add(endpointId);
      return next;
    });
  };

  const startRun = () => {
    if (diff.ops.length === 0 || chunks.length === 0) return;
    setSummary(null);
    setCurrentApplied(false);
    setRun({ chunks, index: 0 });
  };

  const handlePlanApplied = () => {
    setCurrentApplied(true);
    void onRefresh();
  };

  const handlePlanOpenChange = (next: boolean) => {
    if (next || !run) return;
    if (!currentApplied) {
      const completed = run.chunks
        .slice(0, run.index)
        .map((chunk, index) => "第 " + (index + 1) + " 段（" + chunk.length + " 条）");
      setSummary({
        completed,
        failed: "第 " + (run.index + 1) + " 段（" + run.chunks[run.index].length + " 条）未应用",
        totalSegments: run.chunks.length,
      });
      setRun(null);
      setCurrentApplied(false);
      return;
    }
    const nextIndex = run.index + 1;
    if (nextIndex < run.chunks.length) {
      setRun({ chunks: run.chunks, index: nextIndex });
      setCurrentApplied(false);
      return;
    }
    setSummary({
      completed: run.chunks.map((chunk, index) => "第 " + (index + 1) + " 段（" + chunk.length + " 条）"),
      failed: null,
      totalSegments: run.chunks.length,
    });
    setRun(null);
    setCurrentApplied(false);
    setSelectionOverrides(new Map());
    setSelectedCandidates(new Set());
    setRemovedLineIds(new Set());
  };

  const activeChunk = run ? run.chunks[run.index] : null;
  const planTitle = run
    ? "管理 " + provider.name + " 的模型" +
      (run.chunks.length > 1 ? " · 第 " + (run.index + 1) + "/" + run.chunks.length + " 段" : "") +
      "（" + (activeChunk?.length ?? 0) + " 条操作）"
    : "";

  return (
    <>
      <Dialog
        open={open && run === null}
        onOpenChange={(next) => {
          if (!next) onOpenChange(false);
        }}
      >
        <DialogContent
          data-testid="provider-model-manage-dialog"
          className="glass max-w-[760px] rounded-card border-border sm:max-w-[760px]"
        >
          <DialogHeader>
            <DialogTitle className="text-[length:var(--text-dialog-title)]">管理 {provider.name} 的模型</DialogTitle>
            <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
              在这里按模型勾选增减线路，也可以单条删除线路；「删除」只把线路停用、不删行，历史用量与绑定仍归属原接入方与原线路。变更先预览再确认，应用后按现有流程重载。
            </DialogDescription>
          </DialogHeader>

          <div className="max-h-[56vh] min-h-[180px] space-y-3 overflow-y-auto pr-1">
            {!provider.enabled ? (
              <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
                接入方已停用：新增或重新启用的线路要等接入方启用并重载后才加载。
              </p>
            ) : null}

            {pendingHint ? (
              <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
                {pendingHint.text}{" "}
                <Link to="/pending" className="text-primary hover:underline">
                  去待重载页
                </Link>
              </p>
            ) : null}

            {summary ? (
              <div
                className={cn(
                  "space-y-1 rounded-ctl border px-3 py-2 text-[length:var(--text-table)]",
                  summary.failed ? "border-warn/30 bg-warn/8 text-warn" : "border-border bg-white/70 text-ink-2",
                )}
              >
                <div>已完成：{summary.completed.length > 0 ? summary.completed.join("、") : "无"}</div>
                {summary.failed ? <div>失败/未应用：{summary.failed}</div> : null}
                {!summary.failed && summary.totalSegments > 1 ? (
                  <div>全部 {summary.totalSegments} 段已应用。</div>
                ) : null}
              </div>
            ) : null}

            <div className="space-y-1.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[length:var(--text-table)] font-medium text-ink-2">已有模型与线路</span>
                <span className="text-[length:var(--text-caption)] text-faint">
                  取消勾选会停用该模型当前启用的全部线路；「删除」只停用该条线路
                </span>
              </div>
              {groups.length === 0 ? (
                <TableState
                  kind="empty"
                  title="这个接入方名下还没有线路"
                  description="可以在下方勾选模板候选模型开通，或关闭后点「添加线路」。"
                  compact
                />
              ) : (
                <div className="space-y-1.5 rounded-ctl border border-border bg-white/50 p-1.5">
                  {groups.map((group) => {
                    const selected = selectionOverrides.has(group.modelName)
                      ? selectionOverrides.get(group.modelName) === true
                      : group.checked;
                    return (
                      <div
                        key={group.modelName}
                        data-model-name={group.modelName}
                        className="rounded-ctl border border-border bg-white/70 px-2.5 py-2"
                      >
                        <div className="flex items-start gap-2">
                          <input
                            type="checkbox"
                            aria-label={group.modelName}
                            checked={selected}
                            onChange={() => toggleGroup(group)}
                            className="mt-0.5 size-3.5 shrink-0 accent-primary"
                          />
                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                              <b className="font-mono text-[length:var(--text-mono)] font-medium">{group.modelName}</b>
                              <span className="text-[length:var(--text-caption)] text-faint">
                                {group.lines.length} 条线路 · {group.lines.filter((line) => line.enabled).length} 条启用
                              </span>
                            </div>
                            <div className="mt-1 space-y-1">
                              {group.lines.map((line) => (
                                <div
                                  key={line.endpointId}
                                  data-endpoint-id={line.endpointId}
                                  className="flex flex-wrap items-center justify-between gap-2 rounded-ctl border border-border/60 bg-white/60 px-2 py-1"
                                >
                                  <span className="flex flex-wrap items-center gap-2 text-[length:var(--text-table)]">
                                    <span className="font-mono text-[length:var(--text-mono)]">{line.endpointId}</span>
                                    <span className="text-muted-foreground">
                                      {protocolLabel[line.nativeFormat] ?? line.nativeFormat}
                                    </span>
                                    {removedLineIds.has(line.endpointId) ? (
                                      <span className="text-[length:var(--text-caption)] text-warn">将删除（停用）</span>
                                    ) : null}
                                  </span>
                                  <span className="flex items-center gap-2">
                                    <StatusBadge tone={line.enabled ? "ok" : "off"} />
                                    {line.enabled ? (
                                      <Button
                                        variant="ghost"
                                        className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground hover:text-warn"
                                        onClick={() => toggleRemovedLine(line.endpointId)}
                                      >
                                        {removedLineIds.has(line.endpointId) ? "撤销删除" : "删除"}
                                      </Button>
                                    ) : null}
                                  </span>
                                </div>
                              ))}
                            </div>
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[length:var(--text-table)] font-medium text-ink-2">可新增模型</span>
                {needsRemote ? (
                  <Button
                    variant="ghost"
                    className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
                    onClick={retryRemote}
                    disabled={remoteState.kind === "loading"}
                  >
                    <RefreshCw className="mr-1 size-3.5" /> 重新检测
                  </Button>
                ) : null}
              </div>
              {candidateHint ? (
                <p className="rounded-ctl border border-border bg-white/60 px-3 py-2 text-[length:var(--text-table)] text-muted-foreground">
                  {candidateHint}
                </p>
              ) : null}
              {needsRemote && remoteState.kind === "loading" ? (
                <TableState kind="loading" title="正在检测上游模型清单…" compact />
              ) : needsRemote && remoteState.kind === "error" ? (
                <TableState
                  kind="error"
                  title="检测候选模型失败"
                  description={remoteState.detail}
                  onRetry={retryRemote}
                  compact
                />
              ) : candidates.length === 0 ? (
                needsRemote ? (
                  <TableState kind="empty" title="没有可新增的模型" description="模板候选都已开通，或本地已有匹配线路。" compact />
                ) : null
              ) : (
                <div className="space-y-1 rounded-ctl border border-border bg-white/50 p-1.5">
                  {candidates.map((candidate) => {
                    const checked = selectedCandidates.has(candidate.id);
                    const blocked = !candidate.selectable;
                    return (
                      <label
                        key={candidate.id}
                        data-candidate-id={candidate.id}
                        className={cn(
                          "flex items-start gap-2 rounded-ctl border px-2.5 py-2 transition",
                          blocked
                            ? "cursor-not-allowed border-warn/30 bg-warn/8"
                            : checked
                              ? "cursor-pointer border-primary/40 bg-primary/8"
                              : "cursor-pointer border-border bg-white/70 hover:bg-white",
                        )}
                      >
                        <input
                          type="checkbox"
                          aria-label={candidate.id}
                          checked={checked}
                          disabled={blocked}
                          onChange={() => toggleCandidate(candidate.id)}
                          className="mt-0.5 size-3.5 shrink-0 accent-primary"
                        />
                        <span className="min-w-0 flex-1">
                          <span className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                            <b className="font-mono text-[length:var(--text-mono)] font-medium">{candidate.id}</b>
                            {candidate.name ? (
                              <small className="text-[length:var(--text-caption)] text-faint">{candidate.name}</small>
                            ) : null}
                          </span>
                          {blocked ? (
                            <small className="mt-0.5 block text-[length:var(--text-caption)] text-warn">
                              {modelSyncConflictText(candidate.conflictReason)}，暂不可选
                            </small>
                          ) : (
                            <small className="mt-0.5 block text-[length:var(--text-caption)] text-faint">
                              将生成 {candidate.lines.length} 条线路：
                              {candidate.lines.map((line) => line.endpointId).join("、")}
                            </small>
                          )}
                        </span>
                      </label>
                    );
                  })}
                </div>
              )}
            </div>
          </div>

          <DialogFooter className="items-center justify-between gap-2 sm:justify-between">
            <span className="text-[length:var(--text-table)] text-muted-foreground">
              {preview}
              {chunks.length > 1 ? "（共 " + diff.ops.length + " 条操作，分 " + chunks.length + " 段依次预览确认）" : ""}
            </span>
            <span className="flex flex-wrap items-center gap-2">
              <Button variant="outline" className="h-8.5" onClick={() => onOpenChange(false)}>
                关闭
              </Button>
              <Button className="h-8.5 bg-primary" disabled={diff.ops.length === 0} onClick={startRun}>
                提交变更
              </Button>
            </span>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <PlanApplyDialog
        open={open && run !== null}
        onOpenChange={handlePlanOpenChange}
        title={planTitle}
        ops={activeChunk}
        onApplied={handlePlanApplied}
      />
    </>
  );
}
