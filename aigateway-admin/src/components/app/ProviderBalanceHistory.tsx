import { useCallback, useEffect, useRef, useState } from "react";
import { RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { TableState } from "@/components/app/TableState";
import {
  DEFAULT_HISTORY_RANGE,
  HISTORY_RANGE_OPTIONS,
  errorText,
  fetchProviderBalanceHistory,
  formatAmount,
  formatPercent,
  formatTimestamp,
  historyEmptyState,
  historyRangeLabel,
  historySnapshotBalanceText,
  historySnapshotQuotaText,
  historySnapshots,
  normalizeBalanceSeries,
  normalizeHistoryRange,
  normalizeQuotaSeries,
  poolUsedPercent,
  type BalanceTrendPoint,
  type ProviderBalanceHistory as ProviderBalanceHistoryData,
  type ProviderBalanceSnapshot,
  type QuotaTrendPoint,
  type HistoryRange,
} from "@/lib/providerBalance";
import { cn } from "@/lib/utils";

type LoadState =
  | { kind: "loading" }
  | { kind: "ok"; data: ProviderBalanceHistoryData }
  | { kind: "error"; detail: string };

export type ProviderBalanceHistoryProps = {
  providerId: string;
  /** 初始范围；之后由页签控制。 */
  initialRange?: HistoryRange;
  /** 外部查询完成后递增，触发重新读取历史。 */
  refreshKey?: number;
  className?: string;
};

const MAX_SNAPSHOT_ROWS = 20;
const MAX_TREND_ROWS = 20;

function snapshotStatus(snapshot: ProviderBalanceSnapshot): { text: string; className: string } {
  if (snapshot.status === "ok") return { text: "成功", className: "text-ok" };
  if (snapshot.status === "error") return { text: "失败", className: "text-destructive" };
  return { text: "未知", className: "text-faint" };
}

function toFinite(value: unknown): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string" && value.trim()) {
    const num = Number(value);
    return Number.isFinite(num) ? num : null;
  }
  return null;
}

function balanceBarWidth(point: BalanceTrendPoint): number {
  const remaining = toFinite(point.remaining);
  const total = toFinite(point.total);
  if (remaining === null || total === null || total <= 0) return 0;
  return Math.min(100, Math.max(0, (remaining / total) * 100));
}

function quotaBarPercent(point: QuotaTrendPoint, unit: string | null | undefined): number | null {
  return poolUsedPercent({
    unit: unit ?? null,
    used: point.used ?? null,
    remaining: point.remaining ?? null,
    limit: point.limit ?? null,
  });
}

/** M2.6：接入方历史快照与趋势（7 / 30 / 90 天），纯表格与条形，不引入图表依赖。 */
export function ProviderBalanceHistory({
  providerId,
  initialRange = DEFAULT_HISTORY_RANGE,
  refreshKey = 0,
  className,
}: ProviderBalanceHistoryProps) {
  const [range, setRange] = useState<HistoryRange>(normalizeHistoryRange(initialRange));
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const requestId = useRef(0);

  const load = useCallback(async () => {
    const seq = ++requestId.current;
    setState({ kind: "loading" });
    const res = await fetchProviderBalanceHistory(providerId, range);
    if (seq !== requestId.current) return;
    if (res.kind === "error") setState({ kind: "error", detail: res.detail });
    else setState({ kind: "ok", data: res.data });
  }, [providerId, range]);

  useEffect(() => {
    void load();
    return () => {
      requestId.current += 1;
    };
  }, [load, refreshKey]);

  const data = state.kind === "ok" ? state.data : null;
  const snapshots = data ? historySnapshots(data) : [];
  const balanceSeries = data ? normalizeBalanceSeries(data) : [];
  const quotaSeries = data ? normalizeQuotaSeries(data) : [];
  const emptyState = data ? historyEmptyState(data) : null;
  const retention = data?.retention;
  const retentionDays = typeof retention?.days === "number" ? retention.days : 90;
  const retentionMax =
    typeof retention?.max_per_provider === "number" ? retention.max_per_provider : 2000;

  return (
    <div data-testid="provider-balance-history" className={cn("min-w-0", className)}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <div className="flex items-center gap-2">
          <span className="text-[length:var(--text-table)] font-medium text-ink-2">历史趋势</span>
          <Tabs value={range} onValueChange={(value) => setRange(normalizeHistoryRange(value))} className="contents">
            <TabsList aria-label="历史范围">
              {HISTORY_RANGE_OPTIONS.map((option) => (
                <TabsTrigger
                  key={option.value}
                  value={option.value}
                  data-testid={"provider-balance-history-range-" + option.value}
                >
                  {option.label}
                </TabsTrigger>
              ))}
            </TabsList>
          </Tabs>
        </div>
        <span className="text-[length:var(--text-caption)] text-faint">
          {historyRangeLabel(range)} · 保留 {retentionDays} 天，单接入方最多 {retentionMax} 条
        </span>
        {state.kind === "ok" ? (
          <Button
            data-testid="provider-balance-history-refresh"
            variant="ghost"
            className="ml-auto h-7 px-2 text-[length:var(--text-table)] text-muted-foreground"
            onClick={() => void load()}
          >
            <RefreshCw className="mr-1 size-3" /> 刷新
          </Button>
        ) : null}
      </div>

      <div className="mt-2.5">
        {state.kind === "loading" ? (
          <div data-testid="provider-balance-history-loading">
            <TableState kind="loading" title="正在读取历史快照…" compact />
          </div>
        ) : state.kind === "error" ? (
          <div data-testid="provider-balance-history-error">
            <TableState
              kind="error"
              title="历史快照读取失败"
              description={state.detail}
              onRetry={() => void load()}
              compact
            />
          </div>
        ) : emptyState?.empty ? (
          <div data-testid="provider-balance-history-empty">
            <TableState
              kind="empty"
              title="还没有历史快照"
              description="真实查询成功后按抓取时间保留快照；失败、缓存命中与不支持的查询不写历史。"
              compact
            />
          </div>
        ) : (
          <div data-testid="provider-balance-history-content" className="space-y-3">
            {data?.truncated ? (
              <p
                data-testid="provider-balance-history-truncated"
                className="rounded-ctl border border-warn/35 bg-warn/6 px-3 py-1.5 text-[length:var(--text-table)] text-warn"
              >
                快照较多，本次结果已截断；只显示范围内最近的部分记录。
              </p>
            ) : null}

            {snapshots.length > 0 ? (
              <div className="min-w-0">
                <div className="mb-1 flex items-baseline justify-between gap-2">
                  <span className="text-[length:var(--text-table)] font-medium text-ink-2">快照记录</span>
                  <span className="text-[length:var(--text-caption)] text-faint">
                    {snapshots.length > MAX_SNAPSHOT_ROWS
                      ? "仅显示最近 " + MAX_SNAPSHOT_ROWS + " 条，共 " + snapshots.length + " 条"
                      : "共 " + snapshots.length + " 条"}
                  </span>
                </div>
                <div data-testid="provider-balance-history-snapshots" className="overflow-x-auto rounded-ctl border border-border">
                  <Table className="text-[length:var(--text-table)]">
                    <TableHeader>
                      <TableRow className="border-border hover:bg-transparent">
                        <TableHead className="h-8 px-2.5">抓取时间</TableHead>
                        <TableHead className="h-8 px-2.5">状态</TableHead>
                        <TableHead className="h-8 px-2.5">余额</TableHead>
                        <TableHead className="h-8 px-2.5">额度窗口</TableHead>
                        <TableHead className="h-8 px-2.5">错误</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {snapshots.slice(0, MAX_SNAPSHOT_ROWS).map((snapshot, index) => {
                        const status = snapshotStatus(snapshot);
                        const errorValue =
                          snapshot.status === "error"
                            ? errorText(snapshot.error_code ?? "balance_error")
                            : "—";
                        return (
                          <TableRow
                            key={snapshot.id ?? snapshot.fetched_at ?? String(index)}
                            data-testid="provider-balance-history-snapshot"
                            data-status={snapshot.status ?? ""}
                            className="border-border/60 hover:bg-white/40"
                          >
                            <TableCell className="px-2.5 py-2 whitespace-nowrap font-mono text-[length:var(--text-caption)] text-muted-foreground">
                              {formatTimestamp(snapshot.fetched_at)}
                            </TableCell>
                            <TableCell className={cn("px-2.5 py-2 whitespace-nowrap", status.className)}>
                              {status.text}
                            </TableCell>
                            <TableCell className="px-2.5 py-2 whitespace-normal">
                              {historySnapshotBalanceText(snapshot)}
                            </TableCell>
                            <TableCell className="px-2.5 py-2 whitespace-normal">
                              {historySnapshotQuotaText(snapshot)}
                            </TableCell>
                            <TableCell className="px-2.5 py-2 whitespace-normal text-muted-foreground">
                              {errorValue}
                            </TableCell>
                          </TableRow>
                        );
                      })}
                    </TableBody>
                  </Table>
                </div>
              </div>
            ) : null}

            {balanceSeries.length > 0 ? (
              <div data-testid="provider-balance-balance-series" className="space-y-2">
                <div className="text-[length:var(--text-table)] font-medium text-ink-2">余额趋势</div>
                {balanceSeries.map((series) => {
                  const points = [...series.points].reverse();
                  const shown = points.slice(0, MAX_TREND_ROWS);
                  return (
                    <div
                      key={series.currency + ":" + series.type}
                      data-testid="provider-balance-balance-series-item"
                      className="min-w-0 rounded-ctl border border-border bg-white/50 px-3 py-2"
                    >
                      <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5">
                        <span className="text-[length:var(--text-table)] font-medium text-ink-2">{series.label}</span>
                        <span className="text-[length:var(--text-caption)] text-faint">
                          {points.length > MAX_TREND_ROWS
                            ? "最近 " + MAX_TREND_ROWS + " 个点，共 " + points.length + " 个"
                            : points.length + " 个点"}
                        </span>
                      </div>
                      {points.length === 0 ? (
                        <p className="mt-1.5 text-[length:var(--text-table)] text-faint">没有余额趋势点。</p>
                      ) : (
                        <div className="mt-1.5 space-y-1">
                          {shown.map((point, index) => {
                            const width = balanceBarWidth(point);
                            return (
                              <div
                                key={point.fetched_at + "-" + index}
                                data-testid="provider-balance-balance-point"
                                className="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[length:var(--text-table)]"
                              >
                                <span className="w-[132px] shrink-0 font-mono text-[length:var(--text-caption)] text-faint">
                                  {formatTimestamp(point.fetched_at)}
                                </span>
                                <span className="w-[86px] shrink-0 font-mono tabular-nums text-ink-2">
                                  {formatAmount(point.remaining, series.currency)}
                                </span>
                                <span className="w-[86px] shrink-0 font-mono text-[length:var(--text-caption)] tabular-nums text-faint">
                                  总额 {formatAmount(point.total, series.currency)}
                                </span>
                                <span className="h-1.5 min-w-[60px] flex-1 overflow-hidden rounded-full bg-muted">
                                  <span className="block h-full rounded-full bg-primary/70" style={{ width: width + "%" }} />
                                </span>
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            ) : null}

            {quotaSeries.length > 0 ? (
              <div data-testid="provider-balance-quota-series" className="space-y-2">
                <div className="text-[length:var(--text-table)] font-medium text-ink-2">额度池使用率趋势</div>
                {quotaSeries.map((series) => {
                  const points = [...series.points].reverse();
                  const shown = points.slice(0, MAX_TREND_ROWS);
                  return (
                    <div
                      key={series.pool_id + ":" + series.window}
                      data-testid="provider-balance-quota-series-item"
                      className="min-w-0 rounded-ctl border border-border bg-white/50 px-3 py-2"
                    >
                      <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5">
                        <span className="text-[length:var(--text-table)] font-medium text-ink-2">{series.label}</span>
                        <span className="text-[length:var(--text-caption)] text-faint">
                          {points.length > MAX_TREND_ROWS
                            ? "最近 " + MAX_TREND_ROWS + " 个点，共 " + points.length + " 个"
                            : points.length + " 个点"}
                        </span>
                      </div>
                      {points.length === 0 ? (
                        <p className="mt-1.5 text-[length:var(--text-table)] text-faint">没有额度趋势点。</p>
                      ) : (
                        <div className="mt-1.5 space-y-1">
                          {shown.map((point, index) => {
                            const used = quotaBarPercent(point, series.unit);
                            const width = used === null ? 0 : used;
                            return (
                              <div
                                key={point.fetched_at + "-" + index}
                                data-testid="provider-balance-quota-point"
                                className="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[length:var(--text-table)]"
                              >
                                <span className="w-[132px] shrink-0 font-mono text-[length:var(--text-caption)] text-faint">
                                  {formatTimestamp(point.fetched_at)}
                                </span>
                                <span className="w-[86px] shrink-0 font-mono tabular-nums text-ink-2">
                                  已用 {formatPercent(used)}
                                </span>
                                <span className="w-[86px] shrink-0 font-mono text-[length:var(--text-caption)] tabular-nums text-faint">
                                  剩余 {series.unit === "%" ? formatPercent(point.remaining) : toFinite(point.remaining) ?? "—"}
                                </span>
                                <span className="h-1.5 min-w-[60px] flex-1 overflow-hidden rounded-full bg-muted">
                                  <span
                                    className={cn(
                                      "block h-full rounded-full",
                                      width >= 100 ? "bg-destructive" : width >= 80 ? "bg-warn" : "bg-ok",
                                    )}
                                    style={{ width: Math.min(100, Math.max(0, width)) + "%" }}
                                  />
                                </span>
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            ) : null}

            {snapshots.length > 0 && balanceSeries.length === 0 && quotaSeries.length === 0 ? (
              <p className="text-[length:var(--text-table)] text-faint">
                只有失败快照：失败记录不进入趋势序列，只保留状态与错误码。
              </p>
            ) : null}
          </div>
        )}
      </div>
    </div>
  );
}
