import { useEffect, useState } from "react";
import { RotateCcw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { DatePicker } from "@/components/ui/date-picker";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { TableState } from "@/components/app/TableState";
import { ProviderBalanceSummaryPanel } from "@/components/app/ProviderBalanceSummaryPanel";
import {
  fetchUsageAggregate,
  fetchUsageSpend,
  fetchUsageUnpriced,
  type UsageAggregate,
  type UsageDimension,
  type UsageSpend,
  type UsageUnpriced,
} from "@/lib/usage";
import { formatMicrosAmount } from "@/lib/money";
import { fetchQuotas, type QuotaPolicyRow } from "@/lib/v12";
import { quotaExhaustText } from "@/lib/quotaDisplay";

type RangeValue = "1" | "7" | "30" | "custom";

const RANGES: { value: RangeValue; label: string }[] = [
  { value: "1", label: "今日" },
  { value: "7", label: "近 7 天" },
  { value: "30", label: "近 30 天" },
  { value: "custom", label: "自定义日期" },
];
const GROUPS: { value: UsageDimension; label: string }[] = [
  { value: "org", label: "组织" },
  { value: "project", label: "项目" },
  { value: "application", label: "应用" },
  { value: "key", label: "密钥" },
  { value: "user", label: "用户" },
  { value: "team", label: "团队" },
  { value: "agent", label: "Agent" },
  { value: "model", label: "模型" },
  { value: "provider", label: "服务商" },
];
const SCOPE_LABEL: Record<string, string> = {
  org: "组织", team: "团队", team_member: "团队成员", project: "项目", user: "用户", key: "密钥", agent: "Agent",
};
const SPEND_GROUPS: { value: string; label: string }[] = [
  { value: "agent", label: "Agent" },
  { value: "user", label: "用户" },
  { value: "team", label: "团队" },
  { value: "project", label: "项目" },
  { value: "key", label: "密钥" },
  { value: "org", label: "组织" },
  { value: "model", label: "模型" },
];
const UNPRICED_REASONS: { value: string; label: string }[] = [
  { value: "", label: "全部原因" },
  { value: "missing_price", label: "缺价格" },
  { value: "missing_tokens", label: "缺令牌数" },
  { value: "missing_endpoint", label: "无接入点" },
];
const REASON_LABEL: Record<string, string> = {
  missing_price: "缺价格",
  missing_tokens: "缺令牌数",
  missing_endpoint: "无接入点",
};
const rateText = (part: number, total: number): string =>
  total > 0 ? Math.round((part / total) * 1000) / 10 + "%" : "—";
const ratioText = (value: number | null): string => {
  if (value === null || value === undefined) return "—";
  const percent = Math.round(value * 1000) / 10;
  return (Number.isInteger(percent) ? String(percent) : percent.toFixed(1)) + "%";
};

const ERRORS: Record<string, string> = {
  usage_db_not_configured: "管理面没有接用量库",
  usage_summary_not_ready: "用量汇总表未建，请先运行 admin migrate --usage",
  usage_summary_rebuild_required: "统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建",
  usage_db_unreadable: "用量库读不了",
  invalid_parameters: "查询参数不合法",
};
const selectClass = "h-8 rounded-ctl text-[length:var(--text-section-title)]";

function clock(iso: string | null): string {
  if (!iso) return "—";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString("zh-CN", { hour12: false });
}

/** M5.2 / M5.3 用量汇总：按统计时区日汇总表查六维度交叉聚合，只读，不扫明细表。 */
export function UsageSummary() {
  const [range, setRange] = useState<RangeValue>("1");
  const [fromDay, setFromDay] = useState("");
  const [toDay, setToDay] = useState("");
  const [groupBy, setGroupBy] = useState<UsageDimension>("org");
  const [spendGroup, setSpendGroup] = useState("agent");
  const [spend, setSpend] = useState<UsageSpend | null>(null);
  const [spendError, setSpendError] = useState<string | null>(null);
  const [spendLoading, setSpendLoading] = useState(false);
  const [unpricedGroup, setUnpricedGroup] = useState("model");
  const [unpricedReason, setUnpricedReason] = useState("");
  const [unpriced, setUnpriced] = useState<UsageUnpriced | null>(null);
  const [unpricedError, setUnpricedError] = useState<string | null>(null);
  const [unpricedLoading, setUnpricedLoading] = useState(false);
  const [quotas, setQuotas] = useState<QuotaPolicyRow[]>([]);
  const [data, setData] = useState<UsageAggregate | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const customReady = range !== "custom" || (!!fromDay && !!toDay);

  useEffect(() => {
    fetchQuotas()
      .then((payload) => setQuotas(payload.policies))
      .catch(() => setQuotas([]));
  }, []);

  useEffect(() => {
    if (!customReady) {
      setLoading(false);
      return;
    }
    let alive = true;
    setLoading(true);
    fetchUsageAggregate(
      range === "custom"
        ? { fromDay, toDay, groupBy }
        : { windowDays: Number(range), groupBy },
    )
      .then((payload) => {
        if (!alive) return;
        setData(payload);
        setError(null);
      })
      .catch((e: Error) => {
        if (!alive) return;
        setError(ERRORS[e.message] ?? e.message);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [range, fromDay, toDay, groupBy, customReady]);

  useEffect(() => {
    if (!customReady) {
      setSpend(null);
      return;
    }
    let alive = true;
    setSpendLoading(true);
    setSpendError(null);
    const request = range === "custom"
      ? { fromDay, toDay, groupBy: spendGroup, limit: 10 }
      : { windowDays: Number(range), groupBy: spendGroup, limit: 10 };
    fetchUsageSpend(request)
      .then((payload) => { if (alive) setSpend(payload); })
      .catch((e: Error) => { if (alive) setSpendError(ERRORS[e.message] ?? e.message); })
      .finally(() => { if (alive) setSpendLoading(false); });
    return () => { alive = false; };
  }, [range, fromDay, toDay, spendGroup, customReady]);

  useEffect(() => {
    if (!customReady) {
      setUnpriced(null);
      return;
    }
    let alive = true;
    setUnpricedLoading(true);
    setUnpricedError(null);
    const request = {
      groupBy: unpricedGroup,
      reason: unpricedReason || undefined,
      limit: 20,
      ...(range === "custom" ? { fromDay, toDay } : { windowDays: Number(range) }),
    };
    fetchUsageUnpriced(request)
      .then((payload) => { if (alive) setUnpriced(payload); })
      .catch((e: Error) => { if (alive) setUnpricedError(ERRORS[e.message] ?? e.message); })
      .finally(() => { if (alive) setUnpricedLoading(false); });
    return () => { alive = false; };
  }, [range, fromDay, toDay, unpricedGroup, unpricedReason, customReady]);

  const reset = () => {
    setRange("1");
    setFromDay("");
    setToDay("");
    setGroupBy("org");
  };
  const groupLabel = GROUPS.find((item) => item.value === groupBy)?.label ?? groupBy;
  const tzLabel = data?.timezone_label ?? "UTC";
  const hasLimit = (policy: QuotaPolicyRow) =>
    [policy.max_requests, policy.max_tokens, policy.max_amount_micros].some(
      (value) => value !== null && value !== undefined && value >= 0,
    );
  const budgetRows = quotas
    .filter(hasLimit)
    .sort((a, b) => (b.used_percent ?? -1) - (a.used_percent ?? -1))
    .slice(0, 15);
  const remainingText = (limit: number | null, remaining: number | null | undefined) => {
    if (limit === null || limit === undefined) return "—";
    if (limit === -1) return "不限";
    if (remaining === null || remaining === undefined) return "—";
    return remaining < 0 ? "超支 " + Math.abs(remaining) : "余 " + remaining;
  };

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">用量汇总</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            按 {tzLabel} 自然日汇总，数据来自用量日汇总表；支持按组织、项目、应用、密钥、用户、团队、Agent、模型、服务商九个维度查看，不扫用量明细。
          </p>
        </div>
        <div className="ml-auto flex gap-2">
          <Button variant="outline" className="h-8.5" onClick={reset}>
            <RotateCcw className="mr-1.5 size-3.5" /> 重置
          </Button>
        </div>
      </div>

      <div className="glass mb-4 flex flex-wrap items-center gap-x-4 gap-y-2.5 rounded-card px-4.5 py-3">
        <div className="flex items-center gap-2 text-[length:var(--text-table)] text-muted-foreground">
          <span className="shrink-0">时间范围</span>
          <Select value={range} onValueChange={(v) => setRange(v as RangeValue)}>
            <SelectTrigger aria-label="时间范围" className={selectClass}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {RANGES.map((item) => (
                <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        {range === "custom" ? (
          <div className="flex items-center gap-2 text-[length:var(--text-table)] text-muted-foreground">
            <DatePicker
              aria-label="开始日期"
              value={fromDay}
              placeholder="开始日期"
              max={toDay || undefined}
              clearable
              onChange={setFromDay}
              className="h-8 w-[132px] text-[length:var(--text-control)]"
            />
            <span>~</span>
            <DatePicker
              aria-label="结束日期"
              value={toDay}
              placeholder="结束日期"
              min={fromDay || undefined}
              clearable
              onChange={setToDay}
              className="h-8 w-[132px] text-[length:var(--text-control)]"
            />
          </div>
        ) : null}
        <div className="flex items-center gap-2 text-[length:var(--text-table)] text-muted-foreground">
          <span className="shrink-0">汇总维度</span>
          <Select value={groupBy} onValueChange={(v) => setGroupBy(v as UsageDimension)}>
            <SelectTrigger aria-label="汇总维度" className={selectClass}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {GROUPS.map((item) => (
                <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <span className="rounded-tag border border-border/70 px-2 py-1 text-[length:var(--text-table)] text-muted-foreground">
          统计时区 <b className="font-mono text-ink-2">{tzLabel}</b>
        </span>
        {data ? (
          <span className="ml-auto text-[length:var(--text-table)] text-faint">
            {data.from_day} ~ {data.to_day} · 按{groupLabel}汇总 · 采样于 {data.sampled_at}
          </span>
        ) : null}
      </div>

      <div className="mb-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-[length:var(--text-section-title)] text-muted-foreground">
        {error ? (
          <span className="text-destructive">读取失败：{error}</span>
        ) : range === "custom" && !customReady ? (
          <span>请选择开始日期与结束日期（最多 366 天）。</span>
        ) : data ? (
          <>
            <span>共 <b className="font-mono tabular-nums text-foreground">{data.total_groups}</b> 组</span>
            <span>调用 <b className="font-mono tabular-nums text-foreground">{data.totals.calls}</b></span>
            <span className="text-destructive">5xx {data.totals.failed}</span>
            <span className="text-warn">被拒 401/429 {data.totals.rejected}</span>
            <span>可用率 <b className="font-mono tabular-nums text-foreground">{rateText(data.totals.calls - data.totals.failed, data.totals.calls)}</b></span>
            <span title="错误率 = (5xx + 被拒 401/429) / 总调用">错误率（5xx + 被拒） <b className="font-mono tabular-nums text-foreground">{rateText(data.totals.failed + data.totals.rejected, data.totals.calls)}</b></span>
            <span>
              输入 <b className="font-mono tabular-nums text-foreground">{data.totals.tokens_in}</b> / 输出{" "}
              <b className="font-mono tabular-nums text-foreground">{data.totals.tokens_out}</b> / 缓存{" "}
              <b className="font-mono tabular-nums text-foreground">{data.totals.cached_tokens}</b> 令牌
            </span>
            {data.truncated ? <span className="text-warn">仅显示前 {data.limit} 组</span> : null}
          </>
        ) : null}
      </div>

      <div className="glass overflow-hidden rounded-card">
        {loading && !data ? (
          <TableState kind="loading" title="读取中…" />
        ) : error ? (
          <TableState kind="error" title={error} />
        ) : range === "custom" && !customReady ? (
          <TableState kind="empty" title="选择起止日期后显示汇总。" />
        ) : !data || data.rows.length === 0 ? (
          <TableState kind="empty" title="所选时间范围没有用量汇总数据。" />
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-10 px-4.5">
                  {groupLabel}
                </TableHead>
                <TableHead className="w-[96px] text-right">调用次数</TableHead>
                <TableHead className="w-[80px] text-right">失败 5xx</TableHead>
                <TableHead className="w-[100px] text-right">被拒 401/429</TableHead>
                <TableHead className="w-[110px] text-right">输入令牌</TableHead>
                <TableHead className="w-[110px] text-right">输出令牌</TableHead>
                <TableHead className="w-[100px] text-right">缓存令牌</TableHead>
                <TableHead className="w-[80px] text-right">未采集</TableHead>
                <TableHead className="w-[170px] pr-4.5 text-right">最近调用</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.rows.map((row) => (
                <TableRow key={row.label} className="border-border/60 hover:bg-white/60">
                  <TableCell className="px-4.5 py-2.5 font-mono text-[length:var(--text-mono)] text-ink-2" title={row.label}>
                    <span className={row.label.includes("(未归属)") ? "text-faint" : ""}>{row.label}</span>
                  </TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{row.calls}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-destructive">{row.failed}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-warn">{row.rejected}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{row.tokens_in}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{row.tokens_out}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{row.cached_tokens}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{row.not_captured}</TableCell>
                  <TableCell className="py-2.5 pr-4.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{clock(row.last_event_at)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">预算执行情况</span>
          <span className="text-[length:var(--text-table)] text-faint">网关本地配额与估算花费（不是上游账户余额），按已用比例从高到低；软限只提醒不拦截；预计耗尽时间按当前周期已用速率估算</span>
        </div>
        {budgetRows.length === 0 ? (
          <div className="px-4.5 py-4 text-[length:var(--text-table)] text-faint">还没有设置任何配额上限。</div>
        ) : (
          <div className="divide-y divide-border/60">
            {budgetRows.map((policy) => (
              <div key={policy.scope_kind + ":" + policy.scope_id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4.5 py-2.5 text-[length:var(--text-table)]">
                <span className="font-medium text-ink-2">
                  {(SCOPE_LABEL[policy.scope_kind] ?? policy.scope_kind)} · <span className="font-mono">{policy.scope_id}</span>
                </span>
                <span className={"font-mono tabular-nums " + ((policy.used_percent ?? 0) >= 100 ? "text-destructive" : (policy.used_percent ?? 0) >= 80 ? "text-warn" : "text-ink-2")}>
                  {policy.used_percent === null ? "—" : "已用 " + policy.used_percent + "%"}
                </span>
                {policy.usage_status === "unavailable" || !policy.usage ? (
                  <span className="text-warn">用量暂时无法计算：{policy.usage_reason_text || "原因未知"}</span>
                ) : (
                  <>
                    <span className="text-muted-foreground">请求 {policy.usage.requests} / {policy.max_requests === null ? "继承" : policy.max_requests}（{remainingText(policy.max_requests, policy.remaining?.requests)}）</span>
                    <span className="text-muted-foreground">令牌 {policy.usage.tokens} / {policy.max_tokens === null ? "继承" : policy.max_tokens}（{remainingText(policy.max_tokens, policy.remaining?.tokens)}）</span>
                    <span className="text-muted-foreground">花费 {formatMicrosAmount(policy.usage.spent_micros, "USD")} / {policy.max_amount_micros === null ? "继承" : formatMicrosAmount(policy.max_amount_micros, "USD")}（{remainingText(policy.max_amount_micros, policy.remaining?.spent_micros)}）</span>
                  </>
                )}
                <span className="text-faint" data-testid="quota-expected-exhaust">
                  预计耗尽 {quotaExhaustText(policy.expected_exhaust_at, policy.expected_exhaust_dimension)}
                </span>
                <span className="text-faint">{policy.period === "day" ? "日" : policy.period === "total" ? "总量" : "月"} · {policy.limit_mode === "hard" ? "硬限" : "软限（只提醒）"} · {policy.overage_action}</span>
              </div>
            ))}
          </div>
        )}
        <div className="border-t border-border/60 px-4.5 py-2 text-[length:var(--text-table)] text-faint">
          余量 = 上限 - 当前周期已用；余量为负显示超支。预计耗尽时间由服务端按当前周期已用速率与剩余额度估算（无上限、零用量、周期为总量或本周期内不会用完时显示「—」），前端不自行外推。以上均为网关本地配额与估算花费，不是上游账户余额；配额计数为网关进程内近似值，金额按最新价格估算，用量以事件明细为准。上游账户余额与套餐额度见下方或接入方详情。
        </div>
      </div>

      <ProviderBalanceSummaryPanel variant="compact" title="上游余额与套餐额度" className="mt-4" />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">花费排行榜（Top 10）</span>
          <Tabs value={spendGroup} onValueChange={setSpendGroup} className="contents">
            <TabsList aria-label="花费维度" className="flex-wrap justify-start">
              {SPEND_GROUPS.map((item) => (
                <TabsTrigger key={item.value} value={item.value}>
                  {item.label}
                </TabsTrigger>
              ))}
            </TabsList>
          </Tabs>
        </div>
        {spendError ? (
          <div className="px-4.5 py-5 text-[length:var(--text-table)] text-destructive">花费估算读取失败：{spendError}</div>
        ) : spendLoading && !spend ? (
          <TableState kind="loading" title="读取花费估算…" />
        ) : !spend || spend.rows.length === 0 ? (
          <TableState kind="empty" title="所选时间范围没有可估算的用量。" />
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-10 px-4.5">对象</TableHead>
                <TableHead className="w-[100px] text-right">调用次数</TableHead>
                <TableHead className="w-[120px] text-right">令牌总数</TableHead>
                <TableHead className="w-[140px] text-right">估算花费（USD）</TableHead>
                <TableHead className="w-[140px] pr-4.5 text-right">未计价令牌</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {spend.rows.map((row) => (
                <TableRow key={row.id} className="border-border/60 hover:bg-white/60">
                  <TableCell className="px-4.5 py-2.5 font-mono text-[length:var(--text-mono)] text-ink-2">{row.id || "(未归属)"}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{row.calls}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{row.tokens}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{formatMicrosAmount(row.spent_micros, "USD")}</TableCell>
                  <TableCell className="py-2.5 pr-4.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-faint">{row.unpriced_tokens}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
        <div className="border-t border-border/60 px-4.5 py-2 text-[length:var(--text-table)] text-faint">
          按最新模型价格估算（micros 口径换算美元），未匹配价格的模型令牌计入「未计价令牌」；只读用量日汇总，不扫明细。
        </div>
      </div>

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4.5 py-3">
          <div className="flex items-center gap-2">
            <span className="text-[length:var(--text-section-title)] font-medium">未计价跟踪</span>
            <span className="text-[length:var(--text-table)] text-faint">缺价格 / 缺令牌数 / 无接入点的调用与占比，可按维度与原因下钻</span>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-[length:var(--text-table)] text-muted-foreground">
            <Select value={unpricedGroup} onValueChange={setUnpricedGroup}>
              <SelectTrigger aria-label="未计价维度" className={selectClass}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {SPEND_GROUPS.map((item) => (
                  <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>
                ))}
              </SelectContent>
            </Select>
            <Select value={unpricedReason || "all"} onValueChange={(value) => setUnpricedReason(value === "all" ? "" : value)}>
              <SelectTrigger aria-label="未计价原因" className={selectClass}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">全部原因</SelectItem>
                {UNPRICED_REASONS.filter((item) => item.value).map((item) => (
                  <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </div>
        {unpricedError ? (
          <div className="px-4.5 py-5 text-[length:var(--text-table)] text-destructive">未计价跟踪读取失败：{unpricedError}</div>
        ) : unpricedLoading && !unpriced ? (
          <TableState kind="loading" title="读取未计价跟踪…" />
        ) : !unpriced ? (
          <TableState kind="empty" title="所选时间范围没有未计价数据。" />
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-border/60 px-4.5 py-2.5 text-[length:var(--text-table)] text-ink-2">
              <span>未计价占比 <b className="font-mono text-warn tabular-nums">{ratioText(unpriced.totals.unpriced_ratio)}</b></span>
              <span>未计价令牌 {unpriced.totals.unpriced_tokens} / {unpriced.totals.tokens}</span>
              <span>未计价调用 {unpriced.totals.unpriced_calls} / {unpriced.totals.calls}</span>
              <span className="text-faint">缺价格 {unpriced.totals.by_reason.missing_price} 次 · 缺令牌数 {unpriced.totals.by_reason.missing_tokens} 条 · 无接入点 {unpriced.totals.by_reason.missing_endpoint} 次</span>
            </div>
            {unpriced.rows.length === 0 ? (
              <TableState kind="empty" title="窗口内没有未计价的调用。" />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow className="border-border hover:bg-transparent">
                    <TableHead className="h-10 px-4.5">对象</TableHead>
                    <TableHead className="w-[90px] text-right">调用</TableHead>
                    <TableHead className="w-[110px] text-right">令牌</TableHead>
                    <TableHead className="w-[110px] text-right">未计价调用</TableHead>
                    <TableHead className="w-[120px] text-right">未计价令牌</TableHead>
                    <TableHead className="w-[110px] text-right">未计价占比</TableHead>
                    <TableHead className="w-[180px] pr-4.5">原因</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {unpriced.rows.map((row) => (
                    <TableRow key={row.id} className="border-border/60 hover:bg-white/60">
                      <TableCell className="px-4.5 py-2.5 font-mono text-[length:var(--text-mono)] text-ink-2">{row.id || "(未归属)"}</TableCell>
                      <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{row.calls}</TableCell>
                      <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{row.tokens}</TableCell>
                      <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{row.unpriced_calls}</TableCell>
                      <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-warn">{row.unpriced_tokens}</TableCell>
                      <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{ratioText(row.unpriced_ratio)}</TableCell>
                      <TableCell className="py-2.5 pr-4.5 text-[length:var(--text-table)] text-muted-foreground">
                        {row.reasons.map((reason) => REASON_LABEL[reason] ?? reason).join("、") || "—"}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </>
        )}
        <div className="border-t border-border/60 px-4.5 py-2 text-[length:var(--text-table)] text-faint">
          缺价格 = 模型在管理库没有任何价格条目；缺令牌数 = 用量日汇总里未采集到的令牌计数；无接入点 = 接入点为空且状态码 ≥ 400 的失败调用；单上游兜底的 2xx 调用不算。只读用量日汇总，不扫明细。
        </div>
      </div>
    </>
  );
}
