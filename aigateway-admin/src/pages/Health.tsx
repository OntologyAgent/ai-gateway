import { useEffect, useState } from "react";
import { Loader2, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { fetchGatewayCircuits, type GatewayCircuitsState, type CircuitInfo } from "@/lib/gateway";
import { fetchUsageEvents, fetchUsageWindowSummary, type UsageEventPage, type UsageWindowSummary } from "@/lib/usage";
import { fmtTimeShort } from "@/lib/keys";
import { cn } from "@/lib/utils";

const USAGE_WHY: Record<string, string> = {
  usage_db_not_configured: "管理面没有接用量库",
  usage_db_unreadable: "用量库读不了",
  usage_summary_not_ready: "用量汇总表未建，请先运行 admin migrate --usage",
  usage_summary_rebuild_required: "统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建",
};

function usageWhy(code: string): string {
  return USAGE_WHY[code] ?? code;
}

function stateText(state: string): string {
  return state === "open" ? "熔断" : state === "half_open" ? "半开探测" : "正常";
}

function stateTone(state: string): { text: string; dot: string } {
  if (state === "open") return { text: "text-destructive", dot: "bg-destructive" };
  if (state === "half_open") return { text: "text-warn", dot: "bg-warn" };
  return { text: "text-ok", dot: "bg-ok" };
}

function severity(state: string): number {
  return state === "open" ? 0 : state === "half_open" ? 1 : 2;
}

function StateBadge({ state }: { state: string }) {
  const tone = stateTone(state);
  return (
    <span className={cn("inline-flex items-center gap-2 text-[length:var(--text-table)] whitespace-nowrap", tone.text)}>
      <span className={cn("size-1.5 shrink-0 rounded-full", tone.dot)} />
      {stateText(state)}
    </span>
  );
}

function seconds(ms: number): string {
  return Math.ceil(ms / 1000) + " 秒";
}

function circuitName(item: CircuitInfo): string {
  if (item.key === "::single-upstream::") return "单上游兜底";
  return item.model_name ?? item.key;
}

/** M1.4 / 7.4 熔断与失败：真实熔断状态（网关内存只读快照）+ 近 24 小时失败请求。只读，没有写操作。 */
export function Health() {
  const [circuits, setCircuits] = useState<GatewayCircuitsState | null>(null);
  const [summary, setSummary] = useState<UsageWindowSummary | null>(null);
  const [summaryError, setSummaryError] = useState<string | null>(null);
  const [failures, setFailures] = useState<UsageEventPage | null>(null);
  const [usageError, setUsageError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    fetchGatewayCircuits().then((state) => {
      if (!alive) return;
      setCircuits(state);
    });
    Promise.allSettled([
      fetchUsageWindowSummary({ hours: 24 }),
      fetchUsageEvents({ hours: 24, status: "5xx", limit: 20, offset: 0 }),
    ]).then(([sumResult, failResult]) => {
      if (!alive) return;
      if (sumResult.status === "fulfilled") {
        setSummary(sumResult.value);
        setSummaryError(null);
      } else {
        setSummary(null);
        setSummaryError(sumResult.reason instanceof Error ? sumResult.reason.message : "用量读不了");
      }
      if (failResult.status === "fulfilled") {
        setFailures(failResult.value);
        setUsageError(null);
      } else {
        setFailures(null);
        setUsageError(failResult.reason instanceof Error ? failResult.reason.message : "用量读不了");
      }
      setLoading(false);
    });
    return () => {
      alive = false;
    };
  }, [tick]);

  const info = circuits?.kind === "ok" ? circuits.info : null;
  const items = info ? [...info.circuits].sort((a, b) => severity(a.state) - severity(b.state) || a.key.localeCompare(b.key)) : [];
  const mcpItems = info?.mcp_circuits ? [...info.mcp_circuits].sort((a, b) => severity(a.state) - severity(b.state) || a.key.localeCompare(b.key)) : [];
  const mcpConfig = info?.mcp_config ?? info?.bridge_mcp_config;
  const openCount = items.filter((item) => item.state === "open").length;
  const halfCount = items.filter((item) => item.state === "half_open").length;
  const closedCount = items.filter((item) => item.state === "closed").length;
  const statusEntries = summary ? Object.entries(summary.by_status ?? {}).sort((a, b) => Number(a[0]) - Number(b[0])) : [];

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">熔断与失败</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            每条线路的真实熔断状态（网关内存里的只读快照）与最近失败。状态是进程内数据，网关重启后清零；本页只读，不改熔断器。
          </p>
        </div>
        <div className="ml-auto flex gap-2">
          <Button variant="outline" className="h-8.5" onClick={() => setTick((value) => value + 1)} disabled={loading}>
            {loading ? <Loader2 animated={false} className="mr-1.5 size-3.5 animate-spin" /> : <RefreshCw className="mr-1.5 size-3.5" />}
            刷新
          </Button>
        </div>
      </div>

      <div className="mb-4 grid grid-cols-2 gap-3 sm:grid-cols-4">
        <div className="glass rounded-card px-4 py-3.5">
          <span className="block text-[length:var(--text-table)] text-muted-foreground">熔断（打开中）</span>
          <b className={cn("mt-1.5 block text-[24px] leading-none font-semibold tabular-nums", openCount > 0 ? "text-destructive" : "text-foreground")}>{info ? openCount : "—"}</b>
        </div>
        <div className="glass rounded-card px-4 py-3.5">
          <span className="block text-[length:var(--text-table)] text-muted-foreground">半开探测</span>
          <b className={cn("mt-1.5 block text-[24px] leading-none font-semibold tabular-nums", halfCount > 0 ? "text-warn" : "text-foreground")}>{info ? halfCount : "—"}</b>
        </div>
        <div className="glass rounded-card px-4 py-3.5">
          <span className="block text-[length:var(--text-table)] text-muted-foreground">正常</span>
          <b className="mt-1.5 block text-[24px] leading-none font-semibold tabular-nums text-ok">{info ? closedCount : "—"}</b>
        </div>
        <div className="glass rounded-card px-4 py-3.5">
          <span className="block text-[length:var(--text-table)] text-muted-foreground">近 24 小时 5xx</span>
          <b className="mt-1.5 block text-[24px] leading-none font-semibold tabular-nums">{summary ? summary.failed : "—"}</b>
        </div>
      </div>

      {info ? (
        <p className="mb-3 text-[length:var(--text-table)] text-faint">
          阈值：连续失败 {info.config.failure_threshold} 次打开 · 冷却 {Math.round(info.config.open_cooldown_ms / 1000)} 秒 ·
          半开连续成功 {info.config.half_open_successes} 次关闭 · 同时允许 {info.config.half_open_permits} 个探测
          <span className="ml-2">采样于 {fmtTimeShort(info.sampled_at)}</span>
        </p>
      ) : null}

      <section className="glass mb-4 overflow-hidden rounded-card">
        {!circuits ? (
          <TableState kind="loading" title="读取熔断状态…" />
        ) : circuits.kind !== "ok" ? (
          <TableState
            kind="error"
            title={
              circuits.kind === "disabled" || circuits.kind === "unreachable" || circuits.kind === "unauthorized" || circuits.kind === "gateway_auth_failed"
                ? circuits.detail
                : "熔断状态读不了"
            }
          />
        ) : items.length === 0 ? (
          <TableState kind="empty" title="还没有可显示的线路：网关没有已加载的接入点，也还没有流量触发过熔断器。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">线路</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead>连续失败</TableHead>
                  <TableHead>打开 / 剩余冷却</TableHead>
                  <TableHead>最近失败</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((item) => (
                  <TableRow key={item.key} className="border-border/60 hover:bg-white/60">
                    <TableCell className="whitespace-normal break-words px-4.5 py-3 align-top">
                      <div className="text-[length:var(--text-page-desc)] font-medium">{circuitName(item)}</div>
                      <div className="break-all font-mono text-[length:var(--text-mono)] text-faint">
                        {item.key === "::single-upstream::" ? "单上游兜底" : item.key}
                        {item.model_name && item.model_name !== item.key ? " · " + item.model_name : ""}
                      </div>
                      <div className="text-[length:var(--text-table)] text-faint">
                        {item.provider ? "接入方 " + item.provider : "不在当前选路表 / 单上游模式"}
                        {item.upstream_model ? " · 上游模型 " + item.upstream_model : ""}
                        {!item.loaded ? " · 已不在已加载选路表" : ""}
                      </div>
                    </TableCell>
                    <TableCell className="py-3 align-top">
                      <StateBadge state={item.state} />
                    </TableCell>
                    <TableCell className="py-3 align-top font-mono text-[length:var(--text-mono)] tabular-nums">
                      {item.consecutive_failures}
                      {item.state === "half_open" ? <span className="ml-1 text-[length:var(--text-table)] text-faint">成功 {item.consecutive_successes} · 探测中 {item.half_open_in_flight}</span> : null}
                    </TableCell>
                    <TableCell className="py-3 align-top text-[length:var(--text-table)] text-ink-2">
                      {item.opened_at ? (
                        <div>
                          <span className="text-faint">打开 </span>
                          {fmtTimeShort(item.opened_at)}
                        </div>
                      ) : (
                        <span className="text-faint">—</span>
                      )}
                      {typeof item.cooldown_remaining_ms === "number" ? (
                        <div className="text-[length:var(--text-table)] text-warn">剩余冷却 {seconds(item.cooldown_remaining_ms)}</div>
                      ) : item.state === "open" ? (
                        <div className="text-[length:var(--text-table)] text-faint">冷却已过，等待探测</div>
                      ) : null}
                    </TableCell>
                    <TableCell className="py-3 align-top text-[length:var(--text-table)] text-ink-2">
                      {item.last_failure_at ? fmtTimeShort(item.last_failure_at) : <span className="text-faint">—</span>}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      <section className="glass mb-4 overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="shrink-0 whitespace-nowrap text-[length:var(--text-section-title)] font-medium">MCP 熔断（按来源）</span>
          <span className="min-w-0 pl-4 text-right text-[length:var(--text-table)] text-faint">
            {mcpConfig
              ? "阈值 " + mcpConfig.failure_threshold + " 次 · 冷却 " + Math.round(mcpConfig.open_cooldown_ms / 1000) + " 秒 · 半开成功 " + mcpConfig.half_open_successes + " 次"
              : "只读快照"}
          </span>
        </div>
        {mcpItems.length === 0 ? (
          <TableState kind="empty" title="还没有 MCP 桥接来源触发过熔断器。" compact />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">来源</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead>连续失败</TableHead>
                  <TableHead>打开 / 剩余冷却</TableHead>
                  <TableHead>最近失败</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {mcpItems.map((item) => (
                  <TableRow key={item.key} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-4.5 py-3 align-top font-mono text-[length:var(--text-mono)]">{item.key}</TableCell>
                    <TableCell className="py-3 align-top"><StateBadge state={item.state} /></TableCell>
                    <TableCell className="py-3 align-top font-mono text-[length:var(--text-mono)] tabular-nums">{item.consecutive_failures}</TableCell>
                    <TableCell className="py-3 align-top text-[length:var(--text-table)] text-ink-2">
                      {item.opened_at ? fmtTimeShort(item.opened_at) : "—"}
                      {typeof item.cooldown_remaining_ms === "number" ? <div className="text-[length:var(--text-table)] text-warn">剩余冷却 {seconds(item.cooldown_remaining_ms)}</div> : null}
                    </TableCell>
                    <TableCell className="py-3 align-top text-[length:var(--text-table)] text-ink-2">{item.last_failure_at ? fmtTimeShort(item.last_failure_at) : "—"}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      <section className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="shrink-0 whitespace-nowrap text-[length:var(--text-section-title)] font-medium">近 24 小时失败请求（5xx）</span>
          <span className="min-w-0 pl-4 text-right text-[length:var(--text-table)] text-faint">
            {summary
              ? "共 " + summary.total + " 次请求，失败 " + summary.failed + "，被拒 401/429 " + summary.rejected
              : summaryError
                ? "汇总读不了：走下面的原因"
                : "读取汇总…"}
          </span>
        </div>
        {summaryError ? (
          <TableState kind="error" title={`近 24 小时汇总读不了：${usageWhy(summaryError)}。熔断状态与失败列表不受影响。`} compact />
        ) : summary && statusEntries.length > 0 ? (
          <div className="flex flex-wrap gap-2 border-b border-border/60 px-4.5 py-2.5 text-[length:var(--text-table)] text-ink-2">
            {statusEntries.map(([code, count]) => (
              <span key={code} className="rounded-chip border border-border/70 px-1.5 py-0.5 font-mono tabular-nums">
                {code} × {count}
              </span>
            ))}
          </div>
        ) : null}
        {usageError ? (
          <TableState kind="error" title={`最近失败读不了：${usageWhy(usageError)}。熔断状态不受影响。`} compact />
        ) : !failures ? (
          <TableState kind="loading" title="读取失败请求…" compact />
        ) : failures.rows.length === 0 ? (
          <TableState kind="empty" title="近 24 小时没有 5xx 失败请求。" compact />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">时间</TableHead>
                  <TableHead>模型</TableHead>
                  <TableHead>状态码</TableHead>
                  <TableHead>组织 / 密钥</TableHead>
                  <TableHead>端点</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {failures.rows.map((row) => (
                  <TableRow key={row.request_id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-4.5 py-2.5 font-mono text-[length:var(--text-mono)] text-ink-2">{fmtTimeShort(row.ts)}</TableCell>
                    <TableCell className="py-2.5 font-mono text-[length:var(--text-mono)]">{row.model ?? "—"}</TableCell>
                    <TableCell className="py-2.5 font-mono text-[length:var(--text-mono)] font-medium text-destructive tabular-nums">{row.status_code ?? "—"}</TableCell>
                    <TableCell className="py-2.5 font-mono text-[length:var(--text-mono)] text-faint">{[row.org_id, row.virtual_key_id].filter(Boolean).join(" / ") || "—"}</TableCell>
                    <TableCell className="py-2.5 font-mono text-[length:var(--text-mono)] text-faint">{row.endpoint_id ?? "—"}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>
    </>
  );
}
