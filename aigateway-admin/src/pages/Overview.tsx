import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Loader2, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { MetricCard } from "@/components/app/MetricCard";
import { ProviderBalanceSummaryPanel } from "@/components/app/ProviderBalanceSummaryPanel";
import { operationLabel } from "@/components/app/changeFormat";
import { fetchChanges, fetchProviders, type ChangeRecord, type Provider } from "@/lib/changes";
import { fetchEndpoints, type EndpointsPayload } from "@/lib/endpoints";
import { fetchKeys, fmtTimeShort, type KeysPayload } from "@/lib/keys";
import { fetchOverviewWindowSummary, usageWindowRates, type OverviewWindowSummary } from "@/lib/usage";
import {
  fetchGatewayCircuits,
  fetchGatewayVersion,
  fetchSnapshot,
  type GatewayCircuitsState,
  type GatewayState,
  type GatewayVersionState,
} from "@/lib/gateway";
import { cn } from "@/lib/utils";
import { useCan } from "@/lib/permissions";
import { dbErrorText } from "@/lib/pendingNotice";
import { changeTypeLabel, fetchTrackingOverview, type TrackingOverview } from "@/lib/tracking";

type Loaded<T> = { ok: true; value: T } | { ok: false; error: string };

async function settle<T>(promise: Promise<T>): Promise<Loaded<T>> {
  try {
    return { ok: true, value: await promise };
  } catch (e) {
    return { ok: false, error: e instanceof Error ? e.message : "读不了" };
  }
}

const USAGE_WHY: Record<string, string> = {
  usage_db_not_configured: "管理面没有接用量库",
  usage_db_unreadable: "用量库读不了",
  usage_summary_not_ready: "用量汇总表未建，请先运行 admin migrate --usage",
  usage_summary_rebuild_required: "统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建",
};

const LINKS: { to: string; label: string; hint: string }[] = [
  { to: "/providers", label: "接入方", hint: "模板、密钥与线路" },
  { to: "/upstreams", label: "模型与路由", hint: "模型组与尝试顺序" },
  { to: "/keys", label: "虚拟 Key", hint: "签发、轮换与吊销" },
  { to: "/organizations", label: "组织管理", hint: "内部 / 外部组织" },
  { to: "/users", label: "用户管理", hint: "内部用户与成员关系" },
  { to: "/changes", label: "变更记录", hint: "谁改了什么" },
  { to: "/pending", label: "待重载", hint: "库与网关快照对账" },
  { to: "/health", label: "熔断与失败", hint: "线路熔断与 5xx" },
  { to: "/usage", label: "用量事件", hint: "按条件检索调用" },
  { to: "/system", label: "系统信息", hint: "版本、库结构与配置" },
];

const RESULT_TEXT: Record<string, { label: string; tone: string }> = {
  applied: { label: "已应用", tone: "text-ok" },
  rejected: { label: "被拒绝", tone: "text-warn" },
  failed: { label: "失败", tone: "text-warn" },
  pending: { label: "未完成", tone: "text-warn" },
};

type OverviewData = {
  version: GatewayVersionState;
  snapshot: GatewayState;
  circuits: GatewayCircuitsState;
  providers: Loaded<Provider[]>;
  endpoints: Loaded<EndpointsPayload>;
  keys: Loaded<KeysPayload>;
  usage: Loaded<OverviewWindowSummary>;
  changes: Loaded<ChangeRecord[]>;
  tracking: Loaded<TrackingOverview>;
};

function usageWhy(code: string): string {
  return USAGE_WHY[code] ?? code;
}

function rateLabel(rate: number | null): string {
  return rate === null ? "—" : Math.round(rate * 1000) / 10 + "%";
}

function localTime(iso: string | null): string {
  if (!iso) return "—";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString("zh-CN", { hour12: false });
}

function uptimeLabel(seconds: number): string {
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (days > 0) return days + " 天 " + hours + " 小时";
  if (hours > 0) return hours + " 小时 " + minutes + " 分";
  if (minutes > 0) return minutes + " 分 " + (seconds % 60) + " 秒";
  return (seconds % 60) + " 秒";
}

function shortCommit(commit: string): string {
  if (commit === "unknown") return "未知";
  if (commit.endsWith("-dirty")) return commit.slice(0, 7) + "-dirty";
  return commit.slice(0, 7);
}

function opsSummary(record: ChangeRecord): string {
  const labels = (record.ops ?? [])
    .slice(0, 3)
    .map((op) => operationLabel(String((op as { op?: unknown }).op ?? "")))
    .filter((label) => label !== "");
  if (labels.length === 0) return record.reason || "变更";
  return labels.join("、") + ((record.ops ?? []).length > 3 ? " 等" : "");
}

/** 首页概览：只读。并行调已有接口拼一屏；任一块读不了只影响那一块。 */
export function Overview() {
  const can = useCan();
  const canReadTracking = can("config.read");
  const [data, setData] = useState<OverviewData | null>(null);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    Promise.all([
      fetchGatewayVersion(),
      fetchSnapshot(),
      fetchGatewayCircuits(),
      settle(fetchProviders()),
      settle(fetchEndpoints()),
      settle(fetchKeys()),
      settle(fetchOverviewWindowSummary(24)),
      settle(fetchChanges(5)),
      settle(fetchTrackingOverview()),
    ]).then(([version, snapshot, circuits, providers, endpoints, keys, usage, changes, tracking]) => {
      if (!alive) return;
      setData({ version, snapshot, circuits, providers, endpoints, keys, usage, changes, tracking });
      setLoading(false);
    });
    return () => {
      alive = false;
    };
  }, [tick]);

  const version = data?.version.kind === "ok" ? data.version.info : null;
  const versionIssue = data && data.version.kind !== "ok" ? data.version.detail : null;
  const snapshot = data?.snapshot.kind === "ok" ? data.snapshot.snapshot : null;
  const snapshotIssue = data && data.snapshot.kind !== "ok" ? data.snapshot.detail : null;
  const circuits = data?.circuits.kind === "ok" ? data.circuits.info : null;
  const circuitsIssue = data && data.circuits.kind !== "ok" ? data.circuits.detail : null;
  const providers = data?.providers.ok ? data.providers.value : null;
  const endpoints = data?.endpoints.ok ? data.endpoints.value.endpoints : null;
  const keys = data?.keys.ok ? data.keys.value : null;
  const usage = data?.usage.ok ? data.usage.value : null;
  const usageIssue = data && !data.usage.ok ? usageWhy(data.usage.error) : null;
  const changes = data?.changes.ok ? data.changes.value : null;
  const changesIssue = data && !data.changes.ok ? data.changes.error : null;
  const tracking = data?.tracking.ok ? data.tracking.value : null;
  const trackingIssue = data && !data.tracking.ok ? data.tracking.error : null;

  const enabledEndpoints = endpoints ? endpoints.filter((endpoint) => endpoint.enabled).length : null;
  const activeKeys = keys ? keys.keys.filter((row) => row.status === "active").length : null;
  const openCount = circuits ? circuits.circuits.filter((item) => item.state === "open").length : null;
  const halfCount = circuits ? circuits.circuits.filter((item) => item.state === "half_open").length : null;
  const statusEntries = usage ? Object.entries(usage.by_status ?? {}).sort((a, b) => Number(a[0]) - Number(b[0])) : [];
  const rates = usage ? usageWindowRates(usage) : null;
  const maxStatusCount = statusEntries.reduce((max, [, count]) => Math.max(max, count), 0);

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">概览</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            网关现状、配置规模、近 24 小时成败与最近变更。全部只读，数据来自各页面同一套接口。
          </p>
        </div>
        <div className="ml-auto flex gap-2">
          <Button variant="outline" className="h-8.5" onClick={() => setTick((value) => value + 1)} disabled={loading}>
            {loading ? <Loader2 animated={false} className="mr-1.5 size-3.5 animate-spin" /> : <RefreshCw className="mr-1.5 size-3.5" />}
            刷新
          </Button>
        </div>
      </div>

      <section className="glass mb-4 rounded-card px-5 py-4">
        <div className="flex flex-wrap items-start gap-x-6 gap-y-2">
          <div className="min-w-0">
            <div className="text-[length:var(--text-table)] text-muted-foreground">网关</div>
            {version ? (
              <div className="mt-1 text-[length:var(--text-body)] font-medium">
                版本 {version.version}
                <span className="ml-2 font-mono text-[length:var(--text-mono)] font-normal text-faint">提交 {shortCommit(version.build_commit)}</span>
                {typeof version.uptime_seconds === "number" ? (
                  <span className="ml-2 text-[length:var(--text-table)] font-normal text-faint">已运行 {uptimeLabel(version.uptime_seconds)}</span>
                ) : null}
              </div>
            ) : (
              <div className="mt-1 text-[length:var(--text-page-desc)] text-warn">{versionIssue ?? "读取中…"}</div>
            )}
            {version?.started_at ? <div className="mt-0.5 text-[length:var(--text-table)] text-faint">启动于 {localTime(version.started_at)}</div> : null}
          </div>
          <div className="ml-auto min-w-[240px] text-right">
            {snapshot ? (
              snapshot.in_sync ? (
                <span className="text-[length:var(--text-page-desc)] text-ok">登记快照已同步（已加载 {snapshot.endpoint_count} 条线路）</span>
              ) : (
                <span className="text-[length:var(--text-page-desc)] text-warn">
                  {snapshot.db_error ? "库探测失败：" + dbErrorText(snapshot) : "待重载：库里改了，网关还在用旧快照"}{" "}
                  <Link to="/pending" className="underline underline-offset-2">
                    去待重载页
                  </Link>
                </span>
              )
            ) : (
              <span className="text-[length:var(--text-page-desc)] text-warn">{snapshotIssue ?? "快照状态读取中…"}</span>
            )}
            {snapshot && (snapshot.diagnostics?.length ?? 0) > 0 ? (
              <div className="mt-1 text-[length:var(--text-table)] text-warn">启动时跳过了 {snapshot.diagnostics?.length} 条线路（缺密钥等），到接入方页看红标</div>
            ) : null}
          </div>
        </div>
      </section>

      <div className="mb-4 grid grid-cols-2 gap-3 xl:grid-cols-4">
        <MetricCard
          label="线路 / 接入方"
          value={endpoints ? enabledEndpoints + "/" + endpoints.length : "—"}
          hint={
            endpoints
              ? "启用线路 / 共 " + endpoints.length + " 条" + (providers ? " · 接入方 " + providers.length + " 家" : "")
              : data && !data.endpoints.ok
                ? "登记库读不了：" + data.endpoints.error
                : "启用线路 / 共线路"
          }
          tone={data && !data.endpoints.ok ? "warn" : "neutral"}
        />
        <MetricCard
          label="启用中密钥"
          value={activeKeys === null ? "—" : String(activeKeys)}
          hint={keys ? "共 " + keys.keys.length + " 把（按当前能否通过认证）" : data && !data.keys.ok ? "身份库读不了：" + data.keys.error : "按当前能否通过认证"}
          tone={data && !data.keys.ok ? "warn" : "neutral"}
        />
        <MetricCard
          label="近 24 小时请求"
          value={usage ? String(usage.total) : "—"}
          hint={
            usage
              ? "可用率 " +
                rateLabel(rates?.availabilityRate ?? null) +
                " · 错误率（5xx + 被拒） " +
                rateLabel(rates?.errorRate ?? null) +
                " · 失败 5xx " +
                usage.failed +
                " · 被拒 401/429 " +
                usage.rejected
              : usageIssue ?? "用量事件"
          }
          tone={usageIssue ? "warn" : "neutral"}
        />
        <MetricCard
          label="待处理熔断"
          value={openCount === null ? "—" : String(openCount)}
          hint={circuits ? "打开中 " + openCount + " · 半开探测 " + halfCount + "（不计入） / 共 " + circuits.circuits.length + " 条线路" : circuitsIssue ?? "熔断快照"}
          tone={(openCount ?? 0) > 0 || circuitsIssue ? "warn" : "neutral"}
        />
      </div>

      {canReadTracking ? (
        <section className="glass mb-4 rounded-card px-5 py-4">
          <div className="mb-2 flex items-center">
            <h2 className="text-[length:var(--text-page-desc)] font-medium">待处理上游变更</h2>
            <Link to="/tracking?tab=proposals" className="ml-auto text-[length:var(--text-table)] text-primary underline-offset-2 hover:underline">
              进入上游跟踪 →
            </Link>
          </div>
          {trackingIssue ? (
            <p className="py-3 text-[length:var(--text-section-title)] text-warn">上游跟踪读不了：{trackingIssue}</p>
          ) : !tracking ? (
            <div className="flex items-center gap-2 py-3 text-[length:var(--text-section-title)] text-muted-foreground">
              <Loader2 animated={false} className="size-3.5 animate-spin" /> 读取中…
            </div>
          ) : tracking.pending.total === 0 ? (
            <p className="py-3 text-[length:var(--text-section-title)] text-muted-foreground">暂无待处理变更。</p>
          ) : (
            <div className="space-y-2">
              <div className="flex flex-wrap items-center gap-2 text-[length:var(--text-table)] text-ink-2">
                <span className="rounded-ctl bg-primary/10 px-2 py-0.5 font-medium text-primary">待处理 {tracking.pending.total}</span>
                {Object.entries(tracking.pending.by_type).map(([type, count]) => (
                  <span key={type} className="text-faint">
                    {changeTypeLabel(type)} {count}
                  </span>
                ))}
                {tracking.last_run ? (
                  <span className="ml-auto text-[length:var(--text-caption)] text-faint">
                    最近运行：{tracking.last_run.status} · 变化 {tracking.last_run.changed_count} · 失败 {tracking.last_run.failed_count}
                  </span>
                ) : null}
              </div>
              <div className="divide-y divide-border/50">
                {tracking.latest_proposals.slice(0, 5).map((item) => (
                  <Link
                    key={item.id}
                    to={"/tracking?tab=proposals&proposal=" + encodeURIComponent(item.id)}
                    className="flex items-baseline gap-2 py-1.5 text-[length:var(--text-table)] hover:text-primary"
                  >
                    <span className="rounded-tag border border-border px-1.5 py-0.5 text-[length:var(--text-caption)] text-faint">{changeTypeLabel(item.change_type)}</span>
                    <span className="min-w-0 flex-1 truncate text-ink-2">{item.title}</span>
                    {item.effective_from ? (
                      <span className="shrink-0 text-[length:var(--text-caption)] text-faint">生效 {String(item.effective_from).slice(0, 10)}</span>
                    ) : null}
                    {item.source_id || item.source_url ? (
                      <span className="shrink-0 max-w-[160px] truncate text-[length:var(--text-caption)] text-faint" title={item.source_url ?? item.source_id ?? ""}>
                        来源 {item.source_id || item.source_url}
                      </span>
                    ) : null}
                    <span className="shrink-0 font-mono text-[length:var(--text-caption)] text-faint">{item.provider_id}</span>
                    <span className="shrink-0 text-[length:var(--text-caption)] text-faint">×{item.merge_count}</span>
                  </Link>
                ))}
              </div>
            </div>
          )}
        </section>
      ) : null}

      <div className="mb-4 grid gap-4 lg:grid-cols-2">
        <section className="glass rounded-card px-5 py-4">
          <div className="mb-2 flex items-center">
            <h2 className="text-[length:var(--text-page-desc)] font-medium">近 24 小时状态码分布</h2>
            <span className="ml-auto text-[length:var(--text-table)] text-faint">
              {usage ? "共 " + usage.total + " 次 · 采样于 " + fmtTimeShort(usage.sampled_at) : "用量事件"}
            </span>
          </div>
          {usageIssue ? (
            <p className="py-4 text-[length:var(--text-section-title)] text-warn">用量读不了：{usageIssue}。其它块不受影响。</p>
          ) : !usage ? (
            <div className="flex items-center gap-2 py-4 text-[length:var(--text-section-title)] text-muted-foreground">
              <Loader2 animated={false} className="size-3.5 animate-spin" /> 读取中…
            </div>
          ) : statusEntries.length === 0 ? (
            <p className="py-4 text-[length:var(--text-section-title)] text-muted-foreground">近 24 小时没有用量事件。</p>
          ) : (
            <div className="space-y-1.5">
              {statusEntries.map(([code, count]) => {
                const numeric = Number(code);
                const tone = numeric >= 500 ? "bg-destructive" : numeric >= 400 ? "bg-warn" : "bg-primary";
                return (
                  <div key={code} className="flex items-center gap-2 text-[length:var(--text-table)]">
                    <span className="w-[42px] shrink-0 font-mono tabular-nums text-ink-2">{code}</span>
                    <div className="h-2 min-w-0 flex-1 overflow-hidden rounded-full bg-border/60">
                      <div className={cn("h-full rounded-full", tone)} style={{ width: Math.max(2, Math.round((count / Math.max(1, maxStatusCount)) * 100)) + "%" }} />
                    </div>
                    <span className="w-[48px] shrink-0 text-right font-mono tabular-nums text-faint">{count}</span>
                  </div>
                );
              })}
            </div>
          )}
          {usage && usage.by_status && statusEntries.length > 0 ? (
            <p className="mt-2 text-[length:var(--text-caption)] text-faint">2xx 正常 · 5xx 失败 · 401/429 被拒（状态码按用量汇总，不含未落库的拒绝）。</p>
          ) : null}
        </section>

        <section className="glass rounded-card px-5 py-4">
          <div className="mb-2 flex items-center">
            <h2 className="text-[length:var(--text-page-desc)] font-medium">最近变更</h2>
            <Link to="/changes" className="ml-auto text-[length:var(--text-table)] text-primary underline-offset-2 hover:underline">
              全部变更 →
            </Link>
          </div>
          {changesIssue ? (
            <p className="py-4 text-[length:var(--text-section-title)] text-warn">变更记录读不了：{changesIssue}</p>
          ) : !changes ? (
            <div className="flex items-center gap-2 py-4 text-[length:var(--text-section-title)] text-muted-foreground">
              <Loader2 animated={false} className="size-3.5 animate-spin" /> 读取中…
            </div>
          ) : changes.length === 0 ? (
            <p className="py-4 text-[length:var(--text-section-title)] text-muted-foreground">还没有变更记录。</p>
          ) : (
            <div className="divide-y divide-border/50">
              {changes.map((record) => {
                const result = RESULT_TEXT[record.result] ?? { label: record.result, tone: "text-faint" };
                return (
                  <div key={record.change_id} className="flex items-baseline gap-3 py-2 text-[length:var(--text-table)]">
                    <span className="shrink-0 font-mono text-[length:var(--text-mono)] text-faint tabular-nums">{fmtTimeShort(record.ts)}</span>
                    <span className="min-w-0 flex-1 truncate text-ink-2" title={record.reason ?? undefined}>
                      {opsSummary(record)}
                    </span>
                    <span className={cn("shrink-0 text-[length:var(--text-table)]", result.tone)}>{result.label}</span>
                  </div>
                );
              })}
            </div>
          )}
        </section>
      </div>

      <ProviderBalanceSummaryPanel variant="overview" className="mb-4" />

      <section className="glass rounded-card px-5 py-4">
        <h2 className="mb-2.5 text-[length:var(--text-page-desc)] font-medium">快捷入口</h2>
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-5">
          {LINKS.map((link) => (
            <Link
              key={link.to}
              to={link.to}
              className="rounded-ctl border border-border bg-white/60 px-3 py-2 text-[length:var(--text-section-title)] text-ink-2 transition-colors hover:border-primary/40 hover:text-primary"
            >
              {link.label}
              <span className="mt-0.5 block text-[length:var(--text-caption)] text-faint">{link.hint}</span>
            </Link>
          ))}
        </div>
      </section>
    </>
  );
}
