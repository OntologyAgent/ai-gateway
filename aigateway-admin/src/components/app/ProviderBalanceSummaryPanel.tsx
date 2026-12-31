import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { AlertTriangle, Info, Wallet } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { TableState } from "@/components/app/TableState";
import { ProviderBalanceHistory } from "@/components/app/ProviderBalanceHistory";
import { useCan } from "@/lib/permissions";
import {
  BALANCE_TONE_DOT,
  BALANCE_TONE_TEXT,
  POOL_STATE_TEXT,
  balanceItemPrimaryText,
  canReadProviderBalance,
  experimentalLabel,
  fetchProviderBalanceLatestWithAutoRefresh,
  formatAmount,
  formatFetchedAt,
  formatPercent,
  formatTimestamp,
  overviewBalanceSummary,
  overviewCountsText,
  poolRemainingPercent,
  poolState,
  poolUsageText,
  poolUsedPercent,
  providerBalanceSummary,
  type ProviderBalanceLatestEntry,
  type ProviderBalanceSummaryTone,
} from "@/lib/providerBalance";
import { cn } from "@/lib/utils";

type PanelState =
  | { kind: "loading" }
  | { kind: "ready"; entries: ProviderBalanceLatestEntry[] }
  | { kind: "error"; detail: string };

export type ProviderBalanceSummaryPanelProps = {
  variant?: "overview" | "compact";
  /** 可选限定接入方；省略表示登记库全部（接口按 provider_id 升序）。 */
  providerIds?: string[];
  title?: string;
  className?: string;
  refreshKey?: number;
};

const POOL_TONE: Record<string, { text: string; bar: string }> = {
  ok: { text: "text-ok", bar: "bg-ok" },
  high: { text: "text-warn", bar: "bg-warn" },
  exhausted: { text: "text-destructive", bar: "bg-destructive" },
  unlimited: { text: "text-muted-foreground", bar: "bg-primary/60" },
  unknown: { text: "text-faint", bar: "bg-off" },
};

function summaryDetail(summary: ReturnType<typeof providerBalanceSummary>, now?: number): string {
  if (summary.kind === "error") return summary.detail ?? "还没有成功记录";
  if (summary.kind === "ok" && summary.fetchedAt) return formatFetchedAt(summary.fetchedAt, now);
  if (summary.kind === "unsupported") return "未调用上游";
  return "";
}

/** 接入方卡片上的余额摘要行：纯展示，由列表页用一次 latest 请求的结果传入。 */
export function ProviderBalanceLine({
  entry,
  now,
  className,
}: {
  entry?: Partial<ProviderBalanceLatestEntry> | null;
  now?: number;
  className?: string;
}) {
  const summary = providerBalanceSummary(entry);
  const detail = summaryDetail(summary, now);
  const textClass =
    summary.kind === "error"
      ? "text-destructive"
      : summary.kind === "ok"
        ? summary.tone === "warn"
          ? "text-warn"
          : "text-ink-2"
        : "text-muted-foreground";
  return (
    <div
      data-testid="provider-balance-line"
      className={cn(
        "mt-1.5 flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[length:var(--text-table)]",
        className,
      )}
    >
      <span className={cn("size-1.5 shrink-0 rounded-full", BALANCE_TONE_DOT[summary.tone])} />
      <span className={cn("min-w-0 break-words", textClass)}>{summary.text}</span>
      {detail ? (
        <span className="min-w-0 break-words text-[length:var(--text-caption)] text-faint">{detail}</span>
      ) : null}
    </div>
  );
}

function OverviewBody({
  entries,
  refreshing,
}: {
  entries: ProviderBalanceLatestEntry[];
  refreshing: boolean;
}) {
  const overview = useMemo(() => overviewBalanceSummary(entries), [entries]);
  if (entries.length === 0) {
    return (
      <div data-testid="provider-balance-overview-empty">
        <TableState
          kind="empty"
          title="还没有接入方"
          description="先到接入方页登记；打开页面会自动刷新支持余额且超过 5 分钟的快照。"
          compact
        />
      </div>
    );
  }
  if (overview.noQueries) {
    if (refreshing) {
      return (
        <div data-testid="provider-balance-overview-refreshing">
          <TableState kind="loading" title="正在自动查询上游余额…" compact />
        </div>
      );
    }
    return (
      <div
        data-testid="provider-balance-overview-empty"
        className="rounded-ctl border border-border bg-white/50 px-4 py-5 text-center"
      >
        <div className="text-[length:var(--text-body)] font-medium text-ink-2">还没有查询过上游余额</div>
        <p className="mt-1 text-[length:var(--text-section-title)] text-muted-foreground">
          页面打开会自动查询支持余额的接入方；也可到接入方详情页点「查询余额」立即刷新。
        </p>
      </div>
    );
  }
  const shown = overview.attention.slice(0, 5);
  const hidden = overview.attentionTotal - shown.length;
  return (
    <div data-testid="provider-balance-overview" className="space-y-2.5">
      <div
        data-testid="provider-balance-overview-counts"
        className="rounded-ctl border border-border bg-white/60 px-3 py-2 text-[length:var(--text-table)] text-ink-2"
      >
        {overviewCountsText(overview.counts)}
      </div>

      {overview.noAttention ? (
        <p
          data-testid="provider-balance-overview-no-attention"
          className="rounded-ctl border border-border bg-white/40 px-3 py-2 text-[length:var(--text-table)] text-muted-foreground"
        >
          暂无需关注
        </p>
      ) : (
        <>
          <ul data-testid="provider-balance-attention-list" className="space-y-1.5">
            {shown.map((item, index) => {
              const tone: ProviderBalanceSummaryTone = item.reason === "error" ? "bad" : "warn";
              return (
                <li
                  key={item.providerId + ":" + item.reason + ":" + index}
                  data-testid="provider-balance-attention-row"
                  data-provider-id={item.providerId}
                  data-reason={item.reason}
                  className="flex min-w-0 items-start gap-2 rounded-ctl border border-border bg-white/50 px-3 py-2"
                >
                  <span className={cn("mt-1.5 size-1.5 shrink-0 rounded-full", BALANCE_TONE_DOT[tone])} />
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                      <Link
                        to={"/providers/" + encodeURIComponent(item.providerId)}
                        className="text-[length:var(--text-table)] font-medium hover:text-primary"
                      >
                        {item.providerName || item.providerId}
                      </Link>
                      <span
                        className={cn(
                          "min-w-0 break-words text-[length:var(--text-table)]",
                          tone === "bad" ? "text-destructive" : "text-warn",
                        )}
                      >
                        {item.text}
                      </span>
                    </div>
                    {item.detail ? (
                      <small className="mt-0.5 block break-words text-[length:var(--text-caption)] text-faint">
                        {item.detail}
                      </small>
                    ) : item.fetchedAt ? (
                      <small className="mt-0.5 block text-[length:var(--text-caption)] text-faint">
                        {formatFetchedAt(item.fetchedAt)}
                      </small>
                    ) : null}
                  </div>
                </li>
              );
            })}
          </ul>
          {hidden > 0 ? (
            <p data-testid="provider-balance-attention-more" className="text-[length:var(--text-caption)] text-faint">
              另有 {hidden} 项需关注，到接入方页查看完整摘要。
            </p>
          ) : null}
        </>
      )}
    </div>
  );
}

function CompactBody({ entries }: { entries: ProviderBalanceLatestEntry[] }) {
  const sorted = useMemo(
    () => [...entries].sort((a, b) => (a.provider_id ?? "").localeCompare(b.provider_id ?? "")),
    [entries],
  );
  if (sorted.length === 0) {
    return (
      <div data-testid="provider-balance-compact-empty">
        <TableState kind="empty" title="还没有接入方" description="先到接入方页登记后再查看余额摘要。" compact />
      </div>
    );
  }
  return (
    <div data-testid="provider-balance-compact-list" className="space-y-1.5">
      {sorted.map((entry, index) => {
        const summary = providerBalanceSummary(entry);
        const id = summary.providerId || entry.provider_id || "provider-" + index;
        const name = summary.providerName || id;
        const detail = summaryDetail(summary);
        return (
          <div
            key={id}
            data-testid="provider-balance-compact-row"
            data-provider-id={id}
            className="flex min-w-0 items-start gap-2 rounded-ctl border border-border bg-white/50 px-3 py-2"
          >
            <span className={cn("mt-1.5 size-1.5 shrink-0 rounded-full", BALANCE_TONE_DOT[summary.tone])} />
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                <Link
                  to={"/providers/" + encodeURIComponent(id)}
                  data-testid="provider-balance-provider-link"
                  className="text-[length:var(--text-table)] font-medium hover:text-primary"
                >
                  {name}
                </Link>
                <span
                  className={cn(
                    "rounded-chip border border-border/70 px-1 text-[length:var(--text-caption)] leading-4",
                    BALANCE_TONE_TEXT[summary.tone],
                  )}
                >
                  {summary.statusText}
                </span>
                <span className="min-w-0 break-words text-[length:var(--text-table)] text-ink-2">{summary.text}</span>
              </div>
              {detail ? (
                <small className="mt-0.5 block break-words text-[length:var(--text-caption)] text-faint">{detail}</small>
              ) : null}
            </div>
          </div>
        );
      })}
    </div>
  );
}

/**
 * 上游余额摘要面板（概览版 / 紧凑版）：读取 `GET /api/providers/balances/latest`，
 * 打开页面时对缺失或超过 5 分钟的支持类接入方自动批量刷新；无 `provider_balance.read`
 * 时整块不渲染也不请求；读取失败只影响本面板。
 */
export function ProviderBalanceSummaryPanel({
  variant = "overview",
  providerIds,
  title,
  className,
  refreshKey = 0,
}: ProviderBalanceSummaryPanelProps) {
  const can = useCan();
  const allowed = canReadProviderBalance(can);
  const [state, setState] = useState<PanelState>({ kind: "loading" });
  const [refreshing, setRefreshing] = useState(false);
  const [tick, setTick] = useState(0);
  const idsKey = Array.isArray(providerIds) ? providerIds.join(",") : "";
  const ids = useMemo(() => (idsKey ? idsKey.split(",") : undefined), [idsKey]);

  useEffect(() => {
    if (!allowed) return;
    let alive = true;
    setState({ kind: "loading" });
    setRefreshing(false);
    fetchProviderBalanceLatestWithAutoRefresh(ids, {
      onUpdate: (data) => {
        if (alive) setState({ kind: "ready", entries: data.providers });
      },
      onRefreshingChange: (value) => {
        if (alive) setRefreshing(value);
      },
    }).then((res) => {
      if (!alive) return;
      if (res.kind === "error") setState({ kind: "error", detail: res.detail });
      else setState({ kind: "ready", entries: res.data.providers });
    });
    return () => {
      alive = false;
    };
  }, [allowed, ids, tick, refreshKey]);

  if (!allowed) return null;

  const heading = title ?? "上游余额与额度";

  return (
    <section
      data-testid="provider-balance-summary-panel"
      data-variant={variant}
      className={cn("glass rounded-card border border-border px-4.5 py-4", className)}
    >
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-[length:var(--text-sheet-title)] font-semibold text-foreground">{heading}</h2>
        {refreshing ? (
          <span data-testid="provider-balance-summary-refreshing" className="text-[length:var(--text-caption)] text-faint">
            正在自动刷新过期余额…
          </span>
        ) : null}
        {variant === "overview" ? (
          <Link
            to="/providers"
            data-testid="provider-balance-overview-link"
            className="ml-auto text-[length:var(--text-table)] text-primary hover:underline"
          >
            查看接入方 →
          </Link>
        ) : null}
      </div>

      <div className="mt-2.5">
        {state.kind === "loading" ? (
          <div data-testid="provider-balance-summary-loading">
            <TableState kind="loading" title="正在读取最新余额摘要…" compact />
          </div>
        ) : state.kind === "error" ? (
          <div data-testid="provider-balance-summary-error">
            <TableState
              kind="error"
              title="上游余额摘要读取失败"
              description={state.detail}
              onRetry={() => setTick((value) => value + 1)}
              compact
            />
          </div>
        ) : variant === "compact" ? (
          <CompactBody entries={state.entries} />
        ) : (
          <OverviewBody entries={state.entries} refreshing={refreshing} />
        )}
      </div>
    </section>
  );
}

export type ProviderBalancePanelProps = {
  providerId: string;
  providerName?: string | null;
  onQuery: () => void;
  refreshKey?: number;
  className?: string;
};

function PanelLatest({
  entry,
  providerId,
  providerName,
  refreshing,
}: {
  entry: ProviderBalanceLatestEntry | null;
  providerId: string;
  providerName?: string | null;
  refreshing: boolean;
}) {
  const summary = providerBalanceSummary(entry ?? { provider_id: providerId, provider_name: providerName ?? providerId });

  if (summary.kind === "unsupported") {
    return (
      <div
        data-testid="provider-balance-panel-unsupported"
        className="rounded-ctl border border-border bg-white/60 px-3.5 py-3"
      >
        <div className="flex items-center gap-1.5 text-[length:var(--text-body)] font-medium text-ink-2">
          <Info className="size-4 text-muted-foreground" /> {summary.text}
        </div>
        <p className="mt-1 text-[length:var(--text-table)] text-muted-foreground">没有调用上游，不算查询失败。</p>
      </div>
    );
  }

  if (summary.kind === "never") {
    if (refreshing) {
      return (
        <div data-testid="provider-balance-panel-refreshing">
          <TableState kind="loading" title="正在自动查询上游余额…" compact />
        </div>
      );
    }
    return (
      <div
        data-testid="provider-balance-panel-never"
        className="rounded-ctl border border-border bg-white/60 px-3.5 py-4 text-center"
      >
        <div className="text-[length:var(--text-body)] font-medium text-ink-2">还没有查询过上游余额</div>
        <p className="mt-1 text-[length:var(--text-section-title)] text-muted-foreground">
          页面打开会自动查询；也可点「查询余额」经网关立即刷新。
        </p>
      </div>
    );
  }

  if (summary.kind === "error") {
    return (
      <div
        data-testid="provider-balance-panel-error-state"
        className="rounded-ctl border border-warn/35 bg-warn/6 px-3.5 py-3"
      >
        <div className="flex items-center gap-1.5 text-[length:var(--text-body)] font-medium text-destructive">
          <AlertTriangle className="size-4" /> {summary.text}
        </div>
        <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[length:var(--text-table)] text-muted-foreground">
          {summary.detail ? (
            <span data-testid="provider-balance-panel-last-success">{summary.detail}</span>
          ) : (
            <span>还没有成功记录</span>
          )}
          {summary.fetchedAt ? <span>最近尝试 {formatTimestamp(summary.fetchedAt)}</span> : null}
        </div>
      </div>
    );
  }

  const items = summary.balanceItems;
  const pools = summary.quotaPools;

  return (
    <div data-testid="provider-balance-panel-summary" className="space-y-2.5">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className={cn("size-1.5 shrink-0 rounded-full", BALANCE_TONE_DOT[summary.tone])} />
        <span
          className={cn(
            "text-[length:var(--text-body)] font-medium",
            summary.tone === "warn" ? "text-warn" : "text-ink-2",
          )}
        >
          {summary.text}
        </span>
        {summary.support === "experimental" ? (
          <span data-testid="provider-balance-panel-experimental" className="text-[length:var(--text-caption)] text-warn">
            {experimentalLabel(true)}
          </span>
        ) : null}
        {summary.fetchedAt ? (
          <span data-testid="provider-balance-panel-fetched-at" className="ml-auto text-[length:var(--text-caption)] text-faint">
            {formatFetchedAt(summary.fetchedAt)}
          </span>
        ) : null}
      </div>

      {summary.empty === "all" ? (
        <div
          data-testid="provider-balance-panel-empty"
          className="rounded-ctl border border-border bg-white/50 px-3 py-2 text-[length:var(--text-table)] text-muted-foreground"
        >
          最新快照里既没有余额项，也没有额度窗口。
        </div>
      ) : null}

      {items.length > 0 ? (
        <div data-testid="provider-balance-panel-items" className="grid gap-2 sm:grid-cols-2">
          {items.map((item, index) => (
            <div
              key={(item.currency ?? "c") + "-" + (item.type ?? "t") + "-" + index}
              data-testid="provider-balance-panel-item"
              className="min-w-0 rounded-ctl border border-border bg-white/60 px-3 py-2"
            >
              <div className="flex flex-wrap items-baseline gap-x-1.5">
                <span className="font-mono text-[length:var(--text-caption)] text-faint uppercase">
                  {item.currency || "币种未知"}
                </span>
                <span className="text-[length:var(--text-caption)] text-muted-foreground">
                  {item.available === false ? "不可用" : item.unlimited === true ? "无限" : ""}
                </span>
              </div>
              <div className="mt-0.5 font-mono text-[length:var(--text-body)] font-semibold tabular-nums text-ink-2">
                {balanceItemPrimaryText(item)}
              </div>
              {item.total !== null && item.total !== undefined && String(item.total).trim() !== "" ? (
                <small className="mt-0.5 block text-[length:var(--text-caption)] text-faint">
                  总额 {formatAmount(item.total, item.currency)}
                </small>
              ) : null}
            </div>
          ))}
        </div>
      ) : null}

      {pools.length > 0 ? (
        <div data-testid="provider-balance-panel-pools" className="space-y-1.5">
          {pools.map((pool, index) => {
            const state = poolState(pool);
            const tone = POOL_TONE[state] ?? POOL_TONE.unknown;
            const used = poolUsedPercent(pool);
            const width = used === null ? 0 : used;
            const resetAt = typeof pool.reset_at === "string" && pool.reset_at ? pool.reset_at : null;
            return (
              <div
                key={(pool.id ?? "pool") + "-" + index}
                data-testid="provider-balance-panel-pool"
                className="min-w-0 rounded-ctl border border-border bg-white/60 px-3 py-2"
              >
                <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[length:var(--text-table)]">
                  <b className="font-medium text-ink-2">{poolUsageText(pool)}</b>
                  <span className={cn(tone.text)}>{POOL_STATE_TEXT[state]}</span>
                  <span className="ml-auto text-[length:var(--text-caption)] text-faint">
                    {pool.unlimited === true
                      ? "不设重置"
                      : resetAt
                        ? "重置于 " + formatTimestamp(resetAt)
                        : "重置时间未知"}
                  </span>
                </div>
                <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-muted">
                  <div
                    className={cn("h-full rounded-full", tone.bar)}
                    style={{ width: Math.min(100, Math.max(0, width)) + "%" }}
                  />
                </div>
                {pool.unlimited !== true ? (
                  <div className="mt-1 text-[length:var(--text-caption)] text-faint">
                    剩余 {formatPercent(poolRemainingPercent(pool))}
                  </div>
                ) : null}
              </div>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

/**
 * 接入方详情页「上游余额与额度」面板：读取该接入方最新快照（打开页面自动刷新过期快照）
 * + 嵌入历史趋势。无权限时不渲染也不请求；最新摘要读取失败只影响本面板，不影响详情页其他区块。
 */
export function ProviderBalancePanel({
  providerId,
  providerName,
  onQuery,
  refreshKey = 0,
  className,
}: ProviderBalancePanelProps) {
  const can = useCan();
  const allowed = canReadProviderBalance(can);
  const [state, setState] = useState<PanelState>({ kind: "loading" });
  const [refreshing, setRefreshing] = useState(false);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    if (!allowed) return;
    let alive = true;
    setState({ kind: "loading" });
    setRefreshing(false);
    fetchProviderBalanceLatestWithAutoRefresh([providerId], {
      onUpdate: (data) => {
        if (alive) setState({ kind: "ready", entries: data.providers });
      },
      onRefreshingChange: (value) => {
        if (alive) setRefreshing(value);
      },
    }).then((res) => {
      if (!alive) return;
      if (res.kind === "error") setState({ kind: "error", detail: res.detail });
      else setState({ kind: "ready", entries: res.data.providers });
    });
    return () => {
      alive = false;
    };
  }, [allowed, providerId, tick, refreshKey]);

  if (!allowed) return null;

  const entry =
    state.kind === "ready"
      ? state.entries.find((item) => item.provider_id === providerId) ?? state.entries[0] ?? null
      : null;

  return (
    <section
      data-testid="provider-balance-panel"
      className={cn("glass mt-4 rounded-card border border-border", className)}
    >
      <div className="flex flex-wrap items-center gap-2 border-b border-border px-4.5 py-3">
        <span className="text-[length:var(--text-section-title)] font-medium">上游余额与额度</span>
        <span className="text-[length:var(--text-caption)] text-faint">
          打开页面自动刷新超过 5 分钟的余额；按钮可立即强制刷新
        </span>
        {refreshing ? (
          <span data-testid="provider-balance-panel-auto-refreshing" className="text-[length:var(--text-caption)] text-faint">
            正在自动刷新…
          </span>
        ) : null}
        <Button
          variant="outline"
          className="ml-auto h-7.5"
          data-testid="provider-balance-panel-query"
          onClick={onQuery}
        >
          <Wallet className="mr-1 size-3.5" /> 查询余额
        </Button>
      </div>
      <div className="px-4.5 py-3.5">
        {state.kind === "loading" ? (
          <div data-testid="provider-balance-panel-loading">
            <TableState kind="loading" title="正在读取最新快照…" compact />
          </div>
        ) : state.kind === "error" ? (
          <div data-testid="provider-balance-panel-error">
            <TableState
              kind="error"
              title="最新快照读取失败"
              description={state.detail}
              onRetry={() => setTick((value) => value + 1)}
              compact
            />
          </div>
        ) : (
          <PanelLatest
            entry={entry}
            providerId={providerId}
            providerName={providerName}
            refreshing={refreshing}
          />
        )}

        <div className="mt-4 border-t border-border pt-3.5">
          <ProviderBalanceHistory providerId={providerId} refreshKey={refreshKey} />
        </div>
      </div>
    </section>
  );
}
