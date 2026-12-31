import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, Info, RefreshCw, Wallet } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { TableState } from "@/components/app/TableState";
import {
  balanceEmptyState,
  balanceItemPrimaryText,
  balanceItemsOf,
  balanceTypeLabel,
  cacheLabel,
  errorText,
  experimentalLabel,
  fetchProviderBalance,
  formatAmount,
  formatPercent,
  formatTimestamp,
  poolRemainingPercent,
  poolState,
  poolWindowLabel,
  poolUsedPercent,
  POOL_STATE_TEXT,
  quotaPoolsOf,
  sortBalanceItems,
  sortQuotaPools,
  unsupportedReasonText,
  type ProviderBalanceItem,
  type ProviderBalanceResult,
  type ProviderQuotaPool,
} from "@/lib/providerBalance";
import { cn } from "@/lib/utils";

type LoadState =
  | { kind: "loading" }
  | { kind: "ok"; data: ProviderBalanceResult }
  | { kind: "error"; detail: string };

export type ProviderBalanceDialogProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  providerId: string;
  providerName?: string | null;
  /** 查询结束后通知父级重新读取最新快照（只读 latest，不触发上游）。 */
  onQueried?: () => void;
};

const POOL_TONE: Record<string, { text: string; bar: string }> = {
  ok: { text: "text-ok", bar: "bg-ok" },
  high: { text: "text-warn", bar: "bg-warn" },
  exhausted: { text: "text-destructive", bar: "bg-destructive" },
  unlimited: { text: "text-muted-foreground", bar: "bg-primary/60" },
  unknown: { text: "text-faint", bar: "bg-off" },
};

function itemHasPresentValue(value: string | number | null | undefined): boolean {
  return value !== null && value !== undefined && String(value).trim() !== "";
}

function isDepleted(item: ProviderBalanceItem): boolean {
  if (item.unlimited === true || item.available === false) return false;
  if (!itemHasPresentValue(item.remaining)) return false;
  const value = Number(item.remaining);
  return Number.isFinite(value) && value <= 0;
}

/** 余额卡：只展示投影后的币种 / 类型 / 金额 / 拆分明细，不碰上游地址与原始响应。 */
function BalanceCard({ item }: { item: ProviderBalanceItem }) {
  const currency = item.currency ?? null;
  const unlimited = item.unlimited === true;
  const unavailable = item.available === false;
  const depleted = isDepleted(item);
  const components = Array.isArray(item.components) ? item.components : [];
  const fields: Array<{ label: string; value: string | number | null | undefined }> = [
    { label: "总额", value: item.total },
    { label: "已用", value: item.used },
    { label: "赠金", value: item.granted },
    { label: "充值", value: item.topped_up },
  ].filter((field) => itemHasPresentValue(field.value));

  return (
    <div
      data-testid="provider-balance-card"
      data-currency={currency ?? ""}
      className={cn(
        "min-w-0 rounded-ctl border px-3.5 py-3",
        depleted ? "border-warn/45 bg-warn/6" : "border-border bg-white/60",
      )}
    >
      <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
        <span className="font-mono text-[length:var(--text-caption)] tracking-[0.06em] text-faint uppercase">
          {currency || "币种未知"}
        </span>
        <span className="text-[length:var(--text-caption)] text-muted-foreground">{balanceTypeLabel(item.type)}</span>
        {unlimited ? (
          <span className="rounded-chip border border-border/70 px-1 text-[length:var(--text-caption)] leading-4 text-muted-foreground">
            无限
          </span>
        ) : null}
        {unavailable ? (
          <span className="rounded-chip border border-warn/40 px-1 text-[length:var(--text-caption)] leading-4 text-warn">
            不可用
          </span>
        ) : null}
        {depleted ? (
          <span className="rounded-chip border border-warn/40 px-1 text-[length:var(--text-caption)] leading-4 text-warn">
            余额不足
          </span>
        ) : null}
      </div>
      <div
        className={cn(
          "mt-1.5 font-mono text-[length:var(--text-page-title)] leading-tight font-semibold tabular-nums",
          depleted ? "text-warn" : unavailable ? "text-muted-foreground" : "text-foreground",
        )}
      >
        {balanceItemPrimaryText(item)}
      </div>
      {fields.length > 0 ? (
        <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-[length:var(--text-table)] text-muted-foreground">
          {fields.map((field) => (
            <span key={field.label}>
              {field.label} <b className="font-mono font-medium text-ink-2 tabular-nums">{formatAmount(field.value, currency)}</b>
            </span>
          ))}
        </div>
      ) : null}
      {components.length > 0 ? (
        <div className="mt-2 space-y-0.5 border-t border-border/60 pt-2 text-[length:var(--text-table)]">
          {components.map((component, index) => (
            <div key={component.name ?? index} className="flex items-baseline justify-between gap-2">
              <span className="min-w-0 break-words text-muted-foreground">{component.name || "明细"}</span>
              <span className="shrink-0 font-mono tabular-nums text-ink-2">
                {formatAmount(component.amount, currency)}
              </span>
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}

/** 额度窗口进度条：窗口 / 已用 / 剩余 / 重置时间。 */
function QuotaPoolCard({ pool }: { pool: ProviderQuotaPool }) {
  const state = poolState(pool);
  const tone = POOL_TONE[state] ?? POOL_TONE.unknown;
  const used = poolUsedPercent(pool);
  const remaining = poolRemainingPercent(pool);
  const width = used === null ? 0 : Math.min(100, Math.max(0, used));
  const unlimited = pool.unlimited === true;
  const resetAt = typeof pool.reset_at === "string" && pool.reset_at ? pool.reset_at : null;

  return (
    <div data-testid="provider-balance-pool" className="min-w-0 rounded-ctl border border-border bg-white/60 px-3.5 py-3">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
        <b className="text-[length:var(--text-table)] font-medium text-ink-2">{poolWindowLabel(pool.window)}</b>
        <span className={cn("text-[length:var(--text-table)]", tone.text)}>{POOL_STATE_TEXT[state]}</span>
        <span className="ml-auto font-mono text-[length:var(--text-table)] tabular-nums text-ink-2">
          {unlimited ? "无限" : used === null ? "使用率 —" : "已用 " + formatPercent(used)}
        </span>
      </div>
      <div
        className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-muted"
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={unlimited ? undefined : used ?? undefined}
        aria-label="额度窗口使用率"
        data-testid="provider-balance-pool-bar"
      >
        <div className={cn("h-full rounded-full", tone.bar)} style={{ width: width + "%" }} />
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[length:var(--text-table)] text-muted-foreground">
        {!unlimited ? <span>剩余 {formatPercent(remaining)}</span> : null}
        <span data-testid="provider-balance-pool-reset" className="text-faint">
          {unlimited ? "不设重置" : resetAt ? "重置于 " + formatTimestamp(resetAt) : "重置时间未知"}
        </span>
      </div>
    </div>
  );
}

/** M2.6：单接入方余额与套餐额度查询对话框（手动触发，经网关出站）。 */
export function ProviderBalanceDialog({
  open,
  onOpenChange,
  providerId,
  providerName,
  onQueried,
}: ProviderBalanceDialogProps) {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [refreshing, setRefreshing] = useState(false);
  const requestId = useRef(0);
  const onQueriedRef = useRef(onQueried);

  useEffect(() => {
    onQueriedRef.current = onQueried;
  }, [onQueried]);

  const load = useCallback(
    async (refresh: boolean) => {
      const seq = ++requestId.current;
      setState({ kind: "loading" });
      setRefreshing(refresh);
      const res = await fetchProviderBalance(providerId, refresh);
      if (seq !== requestId.current) return;
      setRefreshing(false);
      if (res.kind === "error") {
        setState({ kind: "error", detail: res.detail });
      } else if (res.data.status !== "ok" && res.data.status !== "unsupported") {
        setState({ kind: "error", detail: errorText(res.data.error, res.data.upstream_status) });
      } else {
        setState({ kind: "ok", data: res.data });
      }
      onQueriedRef.current?.();
    },
    [providerId],
  );

  useEffect(() => {
    if (!open) {
      requestId.current += 1;
      return;
    }
    void load(false);
  }, [open, load]);

  const displayName = providerName && providerName.trim() ? providerName : providerId;
  const data = state.kind === "ok" ? state.data : null;
  const isUnsupported = data?.status === "unsupported";
  const items = data ? sortBalanceItems(balanceItemsOf(data)) : [];
  const pools = data ? sortQuotaPools(quotaPoolsOf(data)) : [];
  const empty = data ? balanceEmptyState(data) : null;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        data-testid="provider-balance-dialog"
        className="glass max-w-[700px] rounded-card border-border sm:max-w-[700px]"
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 text-[length:var(--text-dialog-title)]">
            <Wallet className="size-4 text-primary" /> 查询 {displayName} 的上游余额与额度
          </DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            经网关向接入方上游查询；这里只展示余额项、额度窗口与抓取时间，不显示上游地址、密钥或原始响应。
          </DialogDescription>
        </DialogHeader>

        <div className="max-h-[60vh] min-h-[160px] overflow-y-auto pr-1">
          {state.kind === "loading" ? (
            <div data-testid="provider-balance-loading">
              <TableState kind="loading" title={refreshing ? "正在刷新上游余额…" : "正在查询上游余额…"} compact />
            </div>
          ) : null}

          {state.kind === "error" ? (
            <div data-testid="provider-balance-error" className="px-6 py-8 text-center">
              <div className="flex items-center justify-center gap-1.5 text-[length:var(--text-body)] font-medium text-destructive">
                <AlertTriangle className="size-4" /> 查询失败
              </div>
              <p className="mt-1.5 text-[length:var(--text-section-title)] text-muted-foreground">{state.detail}</p>
              <p className="mt-0.5 text-[length:var(--text-caption)] text-faint">
                只展示可读错误，不显示上游返回的原始内容。
              </p>
              <Button
                data-testid="provider-balance-retry"
                variant="outline"
                className="mt-3 h-7.5"
                onClick={() => void load(false)}
              >
                <RefreshCw className="mr-1.5 size-3.5" /> 重试
              </Button>
            </div>
          ) : null}

          {data && isUnsupported ? (
            <div
              data-testid="provider-balance-unsupported"
              className="rounded-ctl border border-border bg-white/60 px-4 py-6 text-center"
            >
              <div className="flex items-center justify-center gap-1.5 text-[length:var(--text-body)] font-medium text-ink-2">
                <Info className="size-4 text-muted-foreground" /> 这个接入方不支持余额查询
              </div>
              <p className="mt-1.5 text-[length:var(--text-page-desc)] text-muted-foreground">
                {unsupportedReasonText(data.reason)}
              </p>
              <p className="mt-1 text-[length:var(--text-caption)] text-faint">没有调用上游，不算查询失败。</p>
            </div>
          ) : null}

          {data && !isUnsupported ? (
            <div data-testid="provider-balance-result" className="space-y-3">
              <div
                data-testid="provider-balance-meta"
                className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[length:var(--text-table)] text-muted-foreground"
              >
                <span data-testid="provider-balance-fetched-at">
                  抓取于 {formatTimestamp(data.fetched_at)}
                </span>
                <span
                  data-testid="provider-balance-cached"
                  data-cached={data.cached === true ? "true" : "false"}
                  className={cn(
                    "rounded-chip border px-1.5 py-px text-[length:var(--text-caption)]",
                    data.cached ? "border-warn/40 text-warn" : "border-ok/35 text-ok",
                  )}
                >
                  {cacheLabel(data.cached)}
                </span>
                {data.experimental ? (
                  <span data-testid="provider-balance-experimental" className="text-warn">
                    {experimentalLabel(true)}
                  </span>
                ) : null}
              </div>

              {empty === "all" ? (
                <div data-testid="provider-balance-empty">
                  <TableState
                    kind="empty"
                    title="上游没有返回余额或套餐额度"
                    description="查询成功，但结果里既没有余额项，也没有额度窗口。"
                    compact
                  />
                </div>
              ) : (
                <>
                  {items.length > 0 ? (
                    <div data-testid="provider-balance-balances" className="grid gap-2.5 sm:grid-cols-2">
                      {items.map((item, index) => (
                        <BalanceCard key={(item.currency ?? "c") + "-" + (item.type ?? "t") + "-" + index} item={item} />
                      ))}
                    </div>
                  ) : (
                    <p
                      data-testid="provider-balance-empty-balance"
                      className="rounded-ctl border border-border bg-white/50 px-3 py-2 text-[length:var(--text-table)] text-muted-foreground"
                    >
                      上游没有返回余额项，下面只有套餐额度窗口。
                    </p>
                  )}

                  {pools.length > 0 ? (
                    <div data-testid="provider-balance-pools" className="space-y-2">
                      <div className="text-[length:var(--text-table)] font-medium text-ink-2">套餐额度窗口</div>
                      {pools.map((pool, index) => (
                        <QuotaPoolCard key={(pool.id ?? "pool") + "-" + index} pool={pool} />
                      ))}
                    </div>
                  ) : (
                    <p
                      data-testid="provider-balance-empty-quota"
                      className="text-[length:var(--text-table)] text-faint"
                    >
                      这个接入方没有返回套餐额度窗口。
                    </p>
                  )}
                </>
              )}
            </div>
          ) : null}
        </div>

        <DialogFooter className="items-center justify-between gap-2 sm:justify-between">
          <span className="text-[length:var(--text-table)] text-muted-foreground">
            {state.kind === "loading"
              ? "正在经网关查询…"
              : isUnsupported
                ? "模板声明不支持，不会调用上游"
                : state.kind === "error"
                  ? "查询未成功，可重试"
                  : data
                    ? "结果为上游快照摘要，不显示原始响应"
                    : ""}
          </span>
          <span className="flex flex-wrap gap-2">
            {data && !isUnsupported ? (
              <Button
                data-testid="provider-balance-refresh"
                variant="outline"
                className="h-8.5"
                disabled={state.kind === "loading"}
                onClick={() => void load(true)}
                title="强制刷新，绕过网关缓存并重新访问上游"
              >
                <RefreshCw className="mr-1 size-3.5" /> 刷新
              </Button>
            ) : null}
            <Button
              data-testid="provider-balance-close"
              variant="outline"
              className="h-8.5"
              onClick={() => onOpenChange(false)}
              disabled={state.kind === "loading"}
            >
              关闭
            </Button>
          </span>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
