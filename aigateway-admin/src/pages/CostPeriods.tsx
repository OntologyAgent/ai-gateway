import { useCallback, useEffect, useState } from "react";
import { CalendarRange, Lock, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { useCan } from "@/lib/permissions";
import { utcStampOrDash } from "@/lib/time";
import {
  PERIOD_STATUS_TEXT,
  buildLockOp,
  buildRecomputeOp,
  fetchCostPeriods,
  fetchCostRecomputeRuns,
  formatMicros,
  type CostPeriod,
  type CostRecomputeDiffLine,
  type CostRecomputeRunsPayload,
} from "@/lib/subscriptions";
import {
  DIFF_BASELINE_TEXT,
  currencyAmounts,
  currencyDeltas,
  diffCountsText,
  periodBoundsText,
  timezoneOffsetLabel,
  unpricedRatioText,
  unpricedReasonText,
} from "@/lib/costPeriods";

type Pending = { title: string; ops: Record<string, unknown>[] };

function localPeriod(): string {
  const now = new Date();
  return now.getFullYear() + "-" + String(now.getMonth() + 1).padStart(2, "0");
}

function signedMoney(micros: number, currency: string): string {
  const sign = micros > 0 ? "+" : "";
  return sign + formatMicros(micros, currency || "USD");
}

function diffLineLabel(key: CostRecomputeDiffLine["key"]): string {
  const parts = [key.org_id || "无组织", key.project_id || "无项目", key.model || "无模型"];
  if (key.endpoint_id) parts.push(key.endpoint_id);
  return parts.join(" / ");
}

export function CostPeriods() {
  const can = useCan();
  const canWrite = can("price.write");
  const [period, setPeriod] = useState("");
  const [periodInput, setPeriodInput] = useState(localPeriod());
  const [periods, setPeriods] = useState<CostPeriod[]>([]);
  const [payload, setPayload] = useState<CostRecomputeRunsPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    if (!period) {
      fetchCostPeriods()
        .then((body) => {
          setPeriods(body.periods ?? []);
          const current = body.current_period || body.periods?.[0]?.period || localPeriod();
          setPeriod(current);
          setPeriodInput(current);
          setError(null);
        })
        .catch((e: Error) => {
          setError(e.message);
          setLoading(false);
        });
      return;
    }
    Promise.all([fetchCostPeriods(), fetchCostRecomputeRuns(period)])
      .then(([periodBody, runsBody]) => {
        setPeriods(periodBody.periods ?? []);
        setPayload(runsBody);
        setError(null);
      })
      .catch((e: Error) => {
        setError(e.message);
        setPayload(null);
      })
      .finally(() => setLoading(false));
  }, [period]);

  useEffect(() => {
    load();
  }, [load]);

  const applyPeriod = () => {
    const next = periodInput.trim();
    if (!/^\d{4}-\d{2}$/.test(next)) {
      setError("账期格式应为 YYYY-MM");
      return;
    }
    if (next === period) {
      load();
      return;
    }
    setPeriod(next);
  };

  const status = payload?.status ?? "open";
  const locked = status === "locked";
  const latest = payload?.latest ?? null;
  const timezoneLabel = payload?.timezone_label ?? timezoneOffsetLabel(payload?.timezone_offset_minutes ?? 0);
  const statusTone = locked ? "bg-primary/10 text-primary" : status === "draft" ? "bg-warn/10 text-warn" : "bg-foreground/6 text-faint";
  const amounts = currencyAmounts(latest?.totals);
  const deltas = currencyDeltas(latest?.diff);
  const diffLines = latest?.diff?.diff_lines ?? [];
  const reasonText = unpricedReasonText(latest?.totals?.by_reason);
  const periodMeta = periods.find((row) => row.period === period);

  const submitRecompute = () => {
    setPending({ title: "重算账期成本 " + period + "（按事件时间回放价格版本并保存差异快照）", ops: [buildRecomputeOp(period)] });
  };

  const submitLock = () => {
    setPending({ title: "锁定账期 " + period + "（冻结分摊与重算快照，锁定后只能开调整单）", ops: [buildLockOp(period)] });
  };

  return (
    <>
      <div className="mb-5.5 flex flex-wrap items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">账期与重算</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            用量事件按 UTC 存储，账期按部署统计时区的自然月切分（左闭右开）。成本重算逐事件回放模型别名、接入点绑价与价格版本，按接入点协议面区分令牌语义，生成不可变快照并保留与上一版本的差异；已锁定账期只能开调整单。
          </p>
        </div>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <Input
            aria-label="账期"
            value={periodInput}
            onChange={(e) => setPeriodInput(e.target.value)}
            placeholder="YYYY-MM"
            className="h-8.5 w-[100px] rounded-ctl font-mono text-[length:var(--text-control)]"
          />
          <Button variant="outline" className="h-8.5" onClick={applyPeriod}>切换账期</Button>
          {canWrite ? (
            <>
              <Button
                variant="outline"
                className="h-8.5"
                data-testid="cost-recompute-button"
                onClick={submitRecompute}
                disabled={locked || loading}
              >
                <RefreshCw className="mr-1.5 size-3.5" /> 重算成本
              </Button>
              <Button
                className="h-8.5 bg-primary"
                data-testid="cost-lock-button"
                onClick={submitLock}
                disabled={locked || loading}
              >
                <Lock className="mr-1.5 size-3.5" /> 锁定账期
              </Button>
            </>
          ) : null}
        </div>
      </div>

      {error ? <div className="mb-4 rounded-ctl border border-warn/30 bg-warn/8 px-4 py-2.5 text-[length:var(--text-section-title)] text-warn">{error}</div> : null}

      <div className="mb-4 flex flex-wrap items-center gap-2">
        <span className={"rounded-[7px] px-2 py-0.5 text-[length:var(--text-table)] font-medium " + statusTone}>
          {period || "—"} · {PERIOD_STATUS_TEXT[status] ?? status}
        </span>
        <span className="text-[length:var(--text-table)] text-faint">
          {locked
            ? "账期已锁定：重算与账单修正已禁用，只能开调整单。"
            : "账期进行中：可反复重算，每次保存独立版本快照。"}
        </span>
        {periods.length > 0 ? (
          <Tabs
            value={period}
            onValueChange={(value) => { setPeriodInput(value); setPeriod(value); }}
            className="contents"
          >
            <TabsList aria-label="账期" className="ml-auto">
              {periods.slice(0, 4).map((row) => (
                <TabsTrigger key={row.period} value={row.period} className="font-mono">
                  {row.period}（{PERIOD_STATUS_TEXT[row.status] ?? row.status}）
                </TabsTrigger>
              ))}
            </TabsList>
          </Tabs>
        ) : null}
      </div>

      {loading && !payload ? (
        <TableState kind="loading" title="正在读取账期与重算记录…" className="glass rounded-card" />
      ) : error && !payload ? (
        <TableState kind="error" title="读取账期与重算记录失败" description={error} detail={error} onRetry={load} className="glass rounded-card" />
      ) : (
        <>
          <div className="mb-4 grid gap-3 md:grid-cols-3">
            <div className="glass rounded-card px-4 py-3">
              <div className="flex items-center gap-1.5 text-[length:var(--text-table)] text-faint">
                <CalendarRange className="size-3.5" /> 统计时区与账期边界
              </div>
              <div className="mt-1 text-[length:var(--text-section-title)] font-medium">{timezoneLabel}</div>
              <div className="mt-1 text-[length:var(--text-table)] text-muted-foreground">
                {periodBoundsText(payload?.period_start ?? periodMeta?.period_start, payload?.period_end ?? periodMeta?.period_end)}
              </div>
              <div className="mt-1 text-[length:var(--text-caption)] text-faint">
                偏移 {payload?.timezone_offset_minutes ?? periodMeta?.timezone_offset_minutes ?? 0} 分钟
              </div>
            </div>
            <div className="glass rounded-card px-4 py-3">
              <div className="text-[length:var(--text-table)] text-faint">最新重算版本</div>
              <div className="mt-1 text-[length:var(--text-section-title)] font-medium">
                {latest ? "v" + latest.version : "尚未重算"}
              </div>
              <div className="mt-1 text-[length:var(--text-table)] text-muted-foreground">
                {latest
                  ? utcStampOrDash(latest.created_at) + " · " + (latest.actor || "—")
                  : "点击「重算成本」生成首个快照"}
              </div>
              {latest ? (
                <div className="mt-1 text-[length:var(--text-caption)] text-faint">
                  {latest.reason || "—"}{latest.note ? " · " + latest.note : ""}
                </div>
              ) : null}
            </div>
            <div className="glass rounded-card px-4 py-3">
              <div className="text-[length:var(--text-table)] text-faint">事件覆盖与未计价</div>
              <div className="mt-1 text-[length:var(--text-section-title)] font-medium">
                {latest ? latest.event_count + " 次事件" : "—"}
              </div>
              <div className="mt-1 text-[length:var(--text-table)] text-muted-foreground">
                {latest
                  ? "已计价 " + latest.priced_events + " · 未计价 " + latest.unpriced_events + " · 占比 " + unpricedRatioText(latest.totals.unpriced_ratio)
                  : "—"}
              </div>
              {reasonText ? (
                <div className="mt-1 text-[length:var(--text-caption)] text-warn">{reasonText}</div>
              ) : null}
            </div>
          </div>

          {latest ? (
            amounts.length > 0 ? (
              <div className="mb-4 grid gap-3 md:grid-cols-2 xl:grid-cols-4">
                {amounts.map((item) => (
                  <div key={item.currency} className="glass rounded-card px-4 py-3">
                    <div className="text-[length:var(--text-table)] text-faint">API 用量成本（{item.currency}）</div>
                    <div className="mt-1 text-[length:var(--text-section-title)] font-semibold tabular-nums" data-testid={"cost-total-" + item.currency}>
                      {formatMicros(item.amount_micros, item.currency)}
                    </div>
                    <div className="mt-1 text-[length:var(--text-table)] text-muted-foreground">
                      已计价 {item.calls} 次调用 · 输入 {item.tokens_in.toLocaleString()} / 输出 {item.tokens_out.toLocaleString()} tokens
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <div className="mb-4 rounded-ctl border border-warn/30 bg-warn/8 px-4 py-2.5 text-[length:var(--text-table)] text-warn">
                本账期没有命中价格的用量；请检查价格版本生效期、模型别名或接入点绑价。
              </div>
            )
          ) : null}

          <div className="glass mb-4 overflow-hidden rounded-card">
            <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
              <span className="text-[length:var(--text-section-title)] font-medium">重算历史</span>
              <span className="text-[length:var(--text-table)] text-faint">每次重算按账期递增版本，快照只读不可修改</span>
            </div>
            {loading ? (
              <TableState kind="loading" compact title="正在读取重算历史…" />
            ) : !payload || payload.runs.length === 0 ? (
              <TableState kind="empty" compact title="该账期还没有重算记录。" description="有写入权限的账号可点击「重算成本」生成首个快照。" />
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow className="border-border hover:bg-transparent">
                      <TableHead className="h-10 px-4.5">版本</TableHead>
                      <TableHead>时间</TableHead>
                      <TableHead>操作人 / 原因</TableHead>
                      <TableHead className="text-right">事件数</TableHead>
                      <TableHead className="text-right">已计价 / 未计价</TableHead>
                      <TableHead className="text-right">金额（按币种）</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {payload.runs.map((run) => {
                      const runAmounts = currencyAmounts(run.totals);
                      return (
                        <TableRow key={run.id}>
                          <TableCell className="align-top font-mono text-[length:var(--text-table)]">v{run.version}</TableCell>
                          <TableCell className="align-top text-[length:var(--text-table)] text-faint">{utcStampOrDash(run.created_at)}</TableCell>
                          <TableCell className="align-top text-[length:var(--text-table)]">
                            <div>{run.actor || "—"}</div>
                            <div className="text-[length:var(--text-caption)] text-faint">{run.reason || "—"}{run.note ? " · " + run.note : ""}</div>
                          </TableCell>
                          <TableCell className="align-top text-right tabular-nums">{run.event_count}</TableCell>
                          <TableCell className="align-top text-right tabular-nums">{run.priced_events} / {run.unpriced_events}</TableCell>
                          <TableCell className="align-top text-right tabular-nums">
                            {runAmounts.length === 0
                              ? "—"
                              : runAmounts.map((item) => (
                                  <div key={item.currency}>{formatMicros(item.amount_micros, item.currency)}</div>
                                ))}
                          </TableCell>
                        </TableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              </div>
            )}
          </div>

          {latest ? (
            <div className="glass overflow-hidden rounded-card">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4.5 py-3">
                <span className="text-[length:var(--text-section-title)] font-medium">与上一版本差异（v{latest.version}）</span>
                <span className="text-[length:var(--text-table)] text-faint">
                  {DIFF_BASELINE_TEXT[latest.diff?.baseline ?? "none"] ?? latest.diff?.baseline ?? "—"} · {diffCountsText(latest.diff)}
                </span>
              </div>
              {deltas.length > 0 ? (
                <div className="flex flex-wrap gap-2 border-b border-border px-4.5 py-2.5">
                  {deltas.map((item) => (
                    <span key={item.currency} className="rounded-ctl border border-border px-2.5 py-1 text-[length:var(--text-table)] tabular-nums">
                      {item.currency} 金额变化 {signedMoney(item.amount_delta_micros, item.currency)} · 调用 {item.calls_delta >= 0 ? "+" : ""}{item.calls_delta} · 令牌 {item.tokens_delta >= 0 ? "+" : ""}{item.tokens_delta}
                    </span>
                  ))}
                </div>
              ) : null}
              {latest.diff?.baseline === "none" ? (
                <TableState kind="empty" compact title="这是该账期首次重算，没有上一版本可对比。" />
              ) : diffLines.length === 0 ? (
                <TableState kind="empty" compact title="与上一版本相比没有聚合行变化。" />
              ) : (
                <div className="overflow-x-auto">
                  <Table>
                    <TableHeader>
                      <TableRow className="border-border hover:bg-transparent">
                        <TableHead className="h-10 px-4.5">聚合行（组织 / 项目 / 模型 / 接入点）</TableHead>
                        <TableHead>币种</TableHead>
                        <TableHead className="text-right">金额变化</TableHead>
                        <TableHead className="text-right">调用变化</TableHead>
                        <TableHead className="text-right">令牌变化</TableHead>
                        <TableHead className="text-right">未计价变化</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {diffLines.map((line, index) => {
                        const currency = line.key.currency || "";
                        const delta = line.delta ?? {};
                        return (
                          <TableRow key={index}>
                            <TableCell className="align-top text-[length:var(--text-table)]">
                              {diffLineLabel(line.key)}
                              <div className="text-[length:var(--text-caption)] text-faint">
                                {line.before === null ? "新增行" : line.after === null ? "消失行" : "金额变化"}
                                {line.key.priced ? "" : " · 未计价"}
                              </div>
                            </TableCell>
                            <TableCell className="align-top text-[length:var(--text-table)]">{currency || "—"}</TableCell>
                            <TableCell className="align-top text-right tabular-nums">
                              {line.key.priced ? signedMoney(Number(delta.cost_micros ?? 0), currency) : "—"}
                            </TableCell>
                            <TableCell className="align-top text-right tabular-nums">
                              {(Number(delta.calls ?? 0) >= 0 ? "+" : "") + Number(delta.calls ?? 0)}
                            </TableCell>
                            <TableCell className="align-top text-right tabular-nums">
                              {(Number(delta.tokens ?? 0) >= 0 ? "+" : "") + Number(delta.tokens ?? 0)}
                            </TableCell>
                            <TableCell className="align-top text-right tabular-nums">
                              {(Number(delta.unpriced_calls ?? 0) >= 0 ? "+" : "") + Number(delta.unpriced_calls ?? 0)}
                            </TableCell>
                          </TableRow>
                        );
                      })}
                    </TableBody>
                  </Table>
                </div>
              )}
              {reasonText ? (
                <div className="border-t border-border px-4.5 py-2.5 text-[length:var(--text-table)] text-faint">
                  未计价原因：{reasonText}（未计价不记 0，单独统计）
                </div>
              ) : null}
            </div>
          ) : null}
        </>
      )}

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={() => {
          load();
        }}
      />
    </>
  );
}
