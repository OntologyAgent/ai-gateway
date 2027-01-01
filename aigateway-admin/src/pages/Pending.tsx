import { useState } from "react";
import { Link } from "react-router-dom";
import { Loader2, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { useWriteConfirm } from "@/hooks/use-write-confirm";
import { useCan } from "@/lib/permissions";
import { useGatewayStatus } from "@/hooks/use-gateway-status";
import { previewConfirm } from "@/lib/confirm";
import {
  dbErrorText,
  emptyEndpointsConfirm,
  pendingNotice,
  pendingReason,
  type EmptyEndpointsConfirm,
} from "@/lib/pendingNotice";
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
  const { state, reload, reloading, reloadOutcome, refresh } = useGatewayStatus();
  const snapshot = state?.kind === "ok" ? state.snapshot : null;
  const outOfSync = !!snapshot && snapshot.registry_loaded && !snapshot.in_sync;
  const probeFailed = !!snapshot?.db_error;
  const dbError = dbErrorText(snapshot);

  const status = !snapshot
    ? {
        text: "状态不可用",
        warn: true,
        hint: state && state.kind !== "ok" ? state.detail : "",
      }
    : outOfSync
      ? probeFailed
        ? { text: "库探测失败", warn: true, hint: dbError }
        : { text: "待重载", warn: true, hint: pendingReason(snapshot.changed_categories) }
      : { text: "已同步", warn: false, hint: "两边内容哈希一致，库里存的和网关加载的是同一份" };

  const notice = pendingNotice(state, reloadOutcome);

  // #188：清空启用接入点前的确认框；409 兜底时重新弹出，取消不发请求。
  const [emptyConfirm, setEmptyConfirm] = useState<EmptyEndpointsConfirm | null>(null);
  const [emptyConfirmError, setEmptyConfirmError] = useState<string | null>(null);
  const writer = useWriteConfirm();

  const finishReload = async (confirmEmptyEndpoints: boolean, token: string) => {
    const result = await reload({ confirmEmptyEndpoints, confirmToken: token });
    if (!result.ok && result.errorBody) {
      const retry = emptyEndpointsConfirm(state, result.errorBody);
      if (retry) setEmptyConfirm(retry);
      return { ok: false as const, failure: result.detail || "重载失败" };
    }
    if (!result.ok) return { ok: false as const, failure: result.detail || "重载失败" };
    return {
      ok: true as const,
      message:
        "网关已重载" +
        (typeof result.loadedEndpointCount === "number" ? "，当前加载 " + result.loadedEndpointCount + " 个接入点" : ""),
      reload: { called: true, ok: true, endpoint_count: result.loadedEndpointCount },
    };
  };

  const openReloadConfirm = (confirmEmptyEndpoints: boolean, prompt: EmptyEndpointsConfirm | null) => {
    writer.open({
      kind: "reload",
      target: "gateway",
      params: confirmEmptyEndpoints ? { confirm_empty_endpoints: true } : {},
      title: confirmEmptyEndpoints ? "确认清空启用接入点？" : "重载网关",
      description: confirmEmptyEndpoints
        ? prompt?.text ?? "这次重载会把网关当前加载的启用接入点清成 0 个，需要你确认后才会执行。"
        : "重新读取登记库并原子替换网关内存快照；失败时保留旧快照，成功或失败都会记一行重载审计。",
      confirmLabel: "确认重载",
      execute: async ({ token }) => finishReload(confirmEmptyEndpoints, token),
    });
  };

  const onReloadClick = () => {
    const prompt = emptyEndpointsConfirm(state);
    if (prompt) {
      openReloadConfirm(true, prompt);
      return;
    }
    openReloadConfirm(false, null);
  };

  const onConfirmEmptyEndpoints = async () => {
    const prompt = emptyConfirm;
    setEmptyConfirm(null);
    setEmptyConfirmError(null);
    try {
      const preview = await previewConfirm("reload", "gateway", prompt ? { confirm_empty_endpoints: true } : {});
      if (!preview.confirm.confirmable || !preview.confirm_token) {
        setEmptyConfirmError(preview.confirm.missing.join("；") || "确认信息不完整，不能重载");
        return;
      }
      const result = await finishReload(true, preview.confirm_token);
      if (!result.ok) setEmptyConfirmError(result.failure);
    } catch (e) {
      setEmptyConfirmError(e instanceof Error ? e.message : "重载失败");
    }
  };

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
            <Button className="h-8.5 bg-primary" onClick={onReloadClick} disabled={reloading || !outOfSync || probeFailed}>
              {reloading ? <Loader2 animated={false} className="mr-1.5 size-3.5 animate-spin" /> : <RefreshCw className="mr-1.5 size-3.5" />}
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
          title={dbError || undefined}
        />
        <CompareRow
          label="时间"
          compare={false}
          loaded={snapshot?.loaded_at ? "加载于 " + localTime(snapshot.loaded_at) : "—"}
          stored={snapshot?.db_sampled_at ? "采样于 " + localTime(snapshot.db_sampled_at) : "—"}
        />
        <p className="border-t border-border/60 px-4.5 py-2.5 text-[length:var(--text-table)] text-faint">
          指纹覆盖启用的接入点与接入方（含凭证来源）、模型组属性与可见性、配额策略、选路策略、超时重试设置、熔断阈值和统计时区；停用的接入点、非对话模型和不影响网关生效结果的展示字段不计入。组织层、密钥层与团队成员预算实时生效、不计入指纹。
        </p>
      </div>

      <div className="glass mt-4 rounded-card px-5 py-4 text-[length:var(--text-page-desc)] text-ink-2">
        <p className={cn(notice.tone === "ok" && "text-ok", notice.tone === "warn" && "text-warn", notice.tone === "muted" && "text-muted-foreground")}>
          {notice.text}
        </p>
        {notice.details && notice.details.length > 0 ? (
          <ul className="mt-2 list-disc space-y-1 pl-5 text-[length:var(--text-table)] text-warn">
            {notice.details.map((line, index) => (
              <li key={`${index}-${line}`}>{line}</li>
            ))}
          </ul>
        ) : null}
        <p className="mt-2 text-[length:var(--text-table)] text-faint">
          谁改的、改了什么，看 <Link to="/changes" className="text-primary underline-offset-2 hover:underline">变更记录</Link>。
        </p>
      </div>

      <Dialog
        open={emptyConfirm !== null}
        onOpenChange={(open) => {
          if (!open) setEmptyConfirm(null);
        }}
      >
        <DialogContent className="glass max-w-[520px] rounded-card border-border sm:max-w-[520px]">
          <DialogHeader>
            <DialogTitle className="text-[length:var(--text-dialog-title)]">确认清空启用接入点？</DialogTitle>
            <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
              这次重载会把网关当前加载的启用接入点清成 0 个，需要你确认后才会执行。
            </DialogDescription>
          </DialogHeader>
          <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-warn">
            {emptyConfirm?.text}
          </div>
          {emptyConfirmError ? (
            <div className="mt-2 rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
              {emptyConfirmError}
            </div>
          ) : null}
          <DialogFooter className="gap-2">
            <Button variant="outline" className="h-8.5" onClick={() => setEmptyConfirm(null)}>
              取消
            </Button>
            <Button className="h-8.5 bg-primary" onClick={() => void onConfirmEmptyEndpoints()}>
              确认重载
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <ActionConfirmDialog {...writer.dialogProps} />
    </>
  );
}
