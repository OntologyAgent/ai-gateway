import { Link } from "react-router-dom";
import { Loader2, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useCan } from "@/lib/permissions";
import { useGatewayStatus } from "@/hooks/use-gateway-status";
import { cn } from "@/lib/utils";

function localTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString("zh-CN", { hour12: false });
}

const cellClass = "px-4.5 py-3 font-mono text-[length:var(--text-mono)] leading-relaxed break-all tabular-nums";

/** 一行对比：指标名在左，两份值并排在右。两边都有值且不同时整行标黄（时间行不比）。 */
function CompareRow({
  label,
  loaded,
  stored,
  compare = true,
  title,
}: {
  label: string;
  loaded: string;
  stored: string;
  compare?: boolean;
  title?: string;
}) {
  const differ = compare && loaded !== "—" && stored !== "—" && loaded !== stored;
  return (
    <div className="grid grid-cols-[150px_1fr_1fr] items-baseline border-b border-border/60 last:border-0">
      <div className="px-4.5 py-3 text-[length:var(--text-table)] text-muted-foreground">{label}</div>
      <div className={cn(cellClass, differ ? "bg-warn/[0.07] text-warn" : "text-ink-2")}>{loaded}</div>
      <div className={cn(cellClass, differ ? "bg-warn/[0.07] text-warn" : "text-ink-2")} title={title}>
        {stored}
      </div>
    </div>
  );
}

export function Pending() {
  const can = useCan();
  const canReload = can("reload.run");
  const { state, reload, reloading, reloadError, refresh } = useGatewayStatus();
  const snapshot = state?.kind === "ok" ? state.snapshot : null;
  const outOfSync = !!snapshot && snapshot.registry_loaded && !snapshot.in_sync;
  const probeFailed = !!snapshot?.db_error;

  const status = !snapshot
    ? {
        text: "状态不可用",
        warn: true,
        hint: state && state.kind !== "ok" ? state.detail : "",
      }
    : outOfSync
      ? probeFailed
        ? { text: "库探测失败", warn: true, hint: snapshot.db_error ?? "" }
        : { text: "待重载", warn: true, hint: "两边内容哈希不同，网关还在用启动或上次重载时读进来的快照" }
      : { text: "已同步", warn: false, hint: "两边内容哈希一致，库里存的和网关加载的是同一份" };

  // 探测失败时库侧三格统一写「探测失败」，原因放在悬停提示里
  const stored = (value: string | number | null | undefined): string =>
    !snapshot ? "—" : String(value ?? (probeFailed ? "探测失败" : "—"));

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">待重载</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            登记快照只在启动和重载时加载。库里改了没重载，网关会继续用旧快照——这一页就是防这个。
          </p>
        </div>
        <div className="ml-auto flex gap-2">
          <Button variant="outline" className="h-8.5" onClick={() => void refresh()} disabled={!snapshot}>
            重新采样
          </Button>
          {canReload ? (
            <Button className="h-8.5 bg-primary" onClick={() => void reload()} disabled={reloading || !outOfSync || probeFailed}>
              {reloading ? <Loader2 className="mr-1.5 size-3.5 animate-spin" /> : <RefreshCw className="mr-1.5 size-3.5" />}
              {reloading ? "重载中…" : "立即重载"}
            </Button>
          ) : null}
        </div>
      </div>

      <div className="glass mb-4 flex items-center gap-3 rounded-card px-4.5 py-4">
        <span className={cn("size-2 shrink-0 rounded-full", status.warn ? "bg-warn" : "bg-ok")} />
        <div className="min-w-0">
          <b className={cn("text-[16px] font-semibold", status.warn ? "text-warn" : "text-ok")}>{status.text}</b>
          {status.hint ? <p className="mt-0.5 text-[length:var(--text-section-title)] text-muted-foreground">{status.hint}</p> : null}
        </div>
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="grid grid-cols-[150px_1fr_1fr] border-b border-border bg-white/45 text-[length:var(--text-table)] font-medium">
          <div className="px-4.5 py-3" />
          <div className="px-4.5 py-3">
            网关已加载 <span className="font-normal text-faint">内存快照，选路读的是它</span>
          </div>
          <div className="px-4.5 py-3">
            数据库当前登记 <span className="font-normal text-faint">只读探测</span>
          </div>
        </div>
        <CompareRow label="参与选路的行数" loaded={snapshot ? String(snapshot.endpoint_count) : "—"} stored={stored(snapshot?.db_endpoint_count)} />
        <CompareRow
          label="内容哈希"
          loaded={snapshot?.content_hash ?? "—"}
          stored={stored(snapshot?.db_content_hash)}
          title={snapshot?.db_error ?? undefined}
        />
        <CompareRow
          label="时间"
          compare={false}
          loaded={snapshot?.loaded_at ? "加载于 " + localTime(snapshot.loaded_at) : "—"}
          stored={snapshot?.db_sampled_at ? "采样于 " + localTime(snapshot.db_sampled_at) : "—"}
        />
        <p className="border-t border-border/60 px-4.5 py-2.5 text-[length:var(--text-table)] text-faint">
          哈希只覆盖真正参与选路的行（接入点与接入方均启用、模型类型为对话），所以改一条停用的配置不会误报。
        </p>
      </div>

      <div className="glass mt-4 rounded-card px-5 py-4 text-[length:var(--text-page-desc)] text-ink-2">
        {state?.kind === "disabled" ? (
          <p className="text-warn">网关管理接口没开：需要 GATEWAY_ADMIN_TOKEN 与登记库都配置好。</p>
        ) : state?.kind === "unreachable" ? (
          <p className="text-warn">{state.detail}</p>
        ) : reloadError ? (
          <p className="text-warn">重载失败：{reloadError}。网关仍在用旧快照。</p>
        ) : probeFailed ? (
          <p className="text-warn">先修好库（看上面「内容哈希」一行的悬停提示），再重载。重载失败会保留旧快照，不会半途而废。</p>
        ) : outOfSync ? (
          <p>点「立即重载」让网关换新快照。重载失败会保留旧快照并报错，不会半途而废。</p>
        ) : (
          <p className="text-muted-foreground">没有待重载的配置。改完配置后这一页会变成「待重载」。</p>
        )}
        <p className="mt-2 text-[length:var(--text-table)] text-faint">
          谁改的、改了什么，看 <Link to="/changes" className="text-primary underline-offset-2 hover:underline">变更记录</Link>。
        </p>
      </div>
    </>
  );
}
