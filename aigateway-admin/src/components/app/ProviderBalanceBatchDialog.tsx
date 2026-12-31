import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, RefreshCw, Wallet } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { TableState } from "@/components/app/TableState";
import {
  BALANCE_TONE_DOT,
  batchItemSummary,
  batchSummaryText,
  computeBatchSummary,
  experimentalLabel,
  fetchProviderBalances,
  formatFetchedAt,
  formatTimestamp,
  type ProviderBalanceBatchItem,
  type ProviderBalanceBatchResponse,
} from "@/lib/providerBalance";
import { cn } from "@/lib/utils";

type BatchState =
  | { kind: "loading" }
  | { kind: "ok"; data: ProviderBalanceBatchResponse }
  | { kind: "error"; detail: string };

export type ProviderBalanceBatchDialogProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 省略表示登记库全部接入方。 */
  providerIds?: string[];
  /** 已加载的接入方清单（编号与名称）；传入后打开默认全选，可取消部分后查询所选，不额外请求列表接口。 */
  providers?: Array<{ id: string; name?: string | null }>;
  /** 批量查询成功后通知父级重新读取 latest 摘要（只读，不触发上游）。 */
  onCompleted?: () => void;
};

function BatchRow({ item, queriedAt }: { item: ProviderBalanceBatchItem; queriedAt: string }) {
  const summary = batchItemSummary(item);
  const statusText = item.status === "ok" ? "成功" : item.status === "unsupported" ? "不支持" : "失败";
  const statusClass =
    item.status === "ok" ? "text-ok" : item.status === "unsupported" ? "text-muted-foreground" : "text-destructive";
  const queriedText = queriedAt ? formatTimestamp(queriedAt) : "";
  const detail =
    item.status === "ok"
      ? [
          typeof item.fetched_at === "string" && item.fetched_at ? formatFetchedAt(item.fetched_at) : null,
          item.cached === true ? "缓存结果" : null,
          item.experimental === true ? experimentalLabel(true) : null,
        ]
          .filter(Boolean)
          .join(" · ")
      : item.status === "unsupported"
        ? [queriedText ? "最近查询：" + queriedText : null, "没有调用上游"].filter(Boolean).join(" · ")
        : [queriedText ? "最近查询：" + queriedText : null, "只展示可读错误，不显示上游原始内容"]
            .filter(Boolean)
            .join(" · ");

  return (
    <div
      data-testid="provider-balance-batch-row"
      data-provider-id={item.provider_id}
      data-status={item.status ?? ""}
      className={cn(
        "flex min-w-0 items-start gap-2.5 rounded-ctl border px-3 py-2",
        item.status === "error" ? "border-warn/35 bg-warn/6" : "border-border bg-white/50",
      )}
    >
      <span className={cn("mt-1.5 size-1.5 shrink-0 rounded-full", BALANCE_TONE_DOT[summary.tone])} />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
          <b className="text-[length:var(--text-table)] font-medium text-ink-2">
            {item.provider_name || item.provider_id}
          </b>
          <code className="rounded-chip bg-foreground/5 px-1 font-mono text-[length:var(--text-caption)] text-muted-foreground">
            {item.provider_id}
          </code>
          <span className={cn("ml-auto text-[length:var(--text-caption)]", statusClass)}>{statusText}</span>
        </div>
        <div
          className={cn(
            "mt-0.5 min-w-0 break-words text-[length:var(--text-table)]",
            item.status === "error" ? "text-destructive" : "text-ink-2",
          )}
        >
          {summary.text}
        </div>
        {detail ? (
          <small className="mt-0.5 block break-words text-[length:var(--text-caption)] text-faint">{detail}</small>
        ) : null}
      </div>
    </div>
  );
}

/** M2.6：批量查询上游余额 / 额度；逐项状态、汇总计数与部分失败提示，整体失败不清空其他项。 */
export function ProviderBalanceBatchDialog({
  open,
  onOpenChange,
  providerIds,
  providers,
  onCompleted,
}: ProviderBalanceBatchDialogProps) {
  const [state, setState] = useState<BatchState>({ kind: "loading" });
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const requestId = useRef(0);
  const onCompletedRef = useRef(onCompleted);
  const fixedIdsKey = Array.isArray(providerIds) ? providerIds.join(",") : "";
  const options = useMemo(() => {
    const list = Array.isArray(providers) ? providers : [];
    if (!fixedIdsKey) return list;
    const fixed = fixedIdsKey.split(",");
    if (list.length === 0) return fixed.map((id) => ({ id, name: id }));
    return list.filter((item) => fixed.includes(item.id));
  }, [providers, fixedIdsKey]);
  const optionKey = useMemo(() => options.map((item) => item.id).join(","), [options]);
  const optionIds = useMemo(() => (optionKey ? optionKey.split(",") : []), [optionKey]);
  const canSelect = optionIds.length > 0;

  useEffect(() => {
    onCompletedRef.current = onCompleted;
  }, [onCompleted]);

  const run = useCallback(async (refresh: boolean, targetIds?: string[]) => {
    const seq = ++requestId.current;
    setState({ kind: "loading" });
    const res = await fetchProviderBalances({ providerIds: targetIds, refresh });
    if (seq !== requestId.current) return;
    if (res.kind === "error") {
      setState({ kind: "error", detail: res.detail });
      return;
    }
    setState({ kind: "ok", data: res.data });
    onCompletedRef.current?.();
  }, []);

  useEffect(() => {
    if (!open) {
      requestId.current += 1;
      return;
    }
    // 打开默认全选并立即查询全部；勾选子集后由「查询所选」/「刷新」显式触发。
    const initialIds = optionKey ? optionKey.split(",") : [];
    setSelectedIds(initialIds);
    void run(false, initialIds.length > 0 ? initialIds : undefined);
  }, [open, optionKey, run]);

  const toggle = (id: string, checked: boolean) => {
    setSelectedIds((current) => {
      if (!checked) return current.filter((item) => item !== id);
      if (current.includes(id) || !optionIds.includes(id)) return current;
      return [...current, id];
    });
  };

  const selectionEmpty = canSelect && selectedIds.length === 0;
  const busy = state.kind === "loading";
  const executeDisabled = busy || selectionEmpty;
  const executeIds = canSelect ? selectedIds : undefined;

  const results = state.kind === "ok" ? state.data.results : [];
  const summary = computeBatchSummary(results);
  const partial = state.kind === "ok" && summary.error > 0;
  const allFailed = partial && summary.error === summary.total && summary.total > 0;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        data-testid="provider-balance-batch-dialog"
        className="glass max-w-[740px] rounded-card border-border sm:max-w-[740px]"
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 text-[length:var(--text-dialog-title)]">
            <Wallet className="size-4 text-primary" /> 查询接入方的上游余额
          </DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            逐个查询所选接入方中已声明余额能力且支持的上游；不支持的模板直接跳过。会访问真实上游，结果按快照记录；单项失败不影响其他项。
          </DialogDescription>
        </DialogHeader>

        {canSelect ? (
          <div
            data-testid="provider-balance-batch-options"
            className="flex max-h-24 flex-wrap gap-x-3 gap-y-1 overflow-y-auto rounded-ctl border border-border bg-white/50 px-3 py-2 text-[length:var(--text-table)]"
          >
            {options.map((item) => (
              <label key={item.id} className="inline-flex cursor-pointer items-center gap-1.5">
                <input
                  type="checkbox"
                  data-testid="provider-balance-batch-option"
                  data-provider-id={item.id}
                  checked={selectedIds.includes(item.id)}
                  onChange={(event) => toggle(item.id, event.target.checked)}
                />
                <span className="text-ink-2">{item.name || item.id}</span>
              </label>
            ))}
          </div>
        ) : null}

        <div className="max-h-[58vh] min-h-[170px] overflow-y-auto pr-1">
          {state.kind === "loading" ? (
            <div data-testid="provider-balance-batch-loading">
              <TableState kind="loading" title="正在查询接入方余额…" compact />
            </div>
          ) : state.kind === "error" ? (
            <div data-testid="provider-balance-batch-error">
              <TableState
                kind="error"
                title="批量查询失败"
                description={state.detail}
                onRetry={() => void run(false, executeIds)}
                compact
              />
            </div>
          ) : (
            <div className="space-y-3">
              <div data-testid="provider-balance-batch-summary" className="grid grid-cols-4 gap-2">
                {[
                  ["总数", summary.total],
                  ["成功", summary.ok],
                  ["不支持", summary.unsupported],
                  ["失败", summary.error],
                ].map(([label, value]) => (
                  <div key={label} className="rounded-ctl border border-border bg-white/60 px-3 py-2">
                    <div className="text-[length:var(--text-caption)] text-faint">{label}</div>
                    <div className="mt-0.5 font-mono text-[length:var(--text-page-title)] leading-tight font-semibold tabular-nums">
                      {value}
                    </div>
                  </div>
                ))}
              </div>

              {partial ? (
                <div
                  data-testid="provider-balance-batch-partial"
                  className="flex items-start gap-1.5 rounded-ctl border border-warn/35 bg-warn/6 px-3 py-2 text-[length:var(--text-table)] text-warn"
                >
                  <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
                  <span>
                    {allFailed
                      ? "全部接入方查询失败：失败 " + summary.error + " 项。"
                      : "部分接入方查询失败：失败 " +
                        summary.error +
                        " 项，其余 " +
                        (summary.total - summary.error) +
                        " 项已返回结果。"}
                  </span>
                </div>
              ) : null}

              {results.length === 0 ? (
                <TableState kind="empty" title="还没有可查询的接入方" description="先到接入方页登记后再查询。" compact />
              ) : (
                <div data-testid="provider-balance-batch-results" className="space-y-1.5">
                  {results.map((item) => (
                    <BatchRow key={item.provider_id} item={item} queriedAt={state.data.queried_at} />
                  ))}
                </div>
              )}
            </div>
          )}
        </div>

        <DialogFooter className="items-center justify-between gap-2 sm:justify-between">
          <span className="text-[length:var(--text-table)] text-muted-foreground">
            {selectionEmpty ? (
              <span data-testid="provider-balance-batch-empty-hint" className="text-warn">
                至少选择一个接入方
              </span>
            ) : state.kind === "loading" ? (
              "正在逐个查询，可能耗时较长…"
            ) : state.kind === "error" ? (
              "批量查询未成功，可重试"
            ) : (
              batchSummaryText(summary)
            )}
          </span>
          <span className="flex flex-wrap gap-2">
            <Button
              data-testid="provider-balance-batch-query-selected"
              variant="outline"
              className="h-8.5"
              disabled={executeDisabled}
              onClick={() => void run(false, executeIds)}
              title="按当前所选接入方查询（缓存优先）"
            >
              查询所选
            </Button>
            <Button
              data-testid="provider-balance-batch-refresh"
              variant="outline"
              className="h-8.5"
              disabled={executeDisabled}
              onClick={() => void run(true, executeIds)}
              title="对当前所选强制刷新，绕过网关缓存并重新访问上游"
            >
              <RefreshCw className="mr-1 size-3.5" /> 刷新
            </Button>
            <Button
              data-testid="provider-balance-batch-close"
              variant="outline"
              className="h-8.5"
              onClick={() => onOpenChange(false)}
              disabled={busy}
            >
              关闭
            </Button>
          </span>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
