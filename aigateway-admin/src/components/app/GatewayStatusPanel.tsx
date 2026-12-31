import { LogOut, UserRound } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { useGatewayStatus } from "@/hooks/use-gateway-status";
import { useWriteConfirm } from "@/hooks/use-write-confirm";
import { logout, type Account } from "@/lib/auth";
import { useCan } from "@/lib/permissions";
import { activeReloadFailure, dbErrorText, type ReloadOutcome } from "@/lib/pendingNotice";
import type { GatewayState } from "@/lib/gateway";

type Tone = "ok" | "warn" | "bad" | "idle";

const DOT: Record<Tone, string> = {
  ok: "bg-ok shadow-[0_0_0_3px_rgba(44,122,90,.14)]",
  warn: "bg-warn shadow-[0_0_0_3px_rgba(169,118,42,.16)]",
  bad: "bg-destructive",
  idle: "bg-off animate-pulse",
};

const LABEL: Record<Tone, string> = {
  ok: "text-foreground",
  warn: "text-warn",
  bad: "text-destructive",
  idle: "text-muted-foreground",
};

const BUTTON: Record<"warn" | "bad", string> = {
  warn: "text-warn hover:bg-warn/15 hover:text-warn",
  bad: "text-destructive hover:bg-destructive/10 hover:text-destructive",
};

const BAD_LABEL: Record<Exclude<GatewayState["kind"], "ok">, string> = {
  unreachable: "不可达",
  unauthorized: "会话失效",
  gateway_auth_failed: "令牌错误",
  disabled: "管理接口未开启",
};

type View = { tone: Tone; label: string; action?: "重载" | "重连"; detail?: string };

/** 侧栏底部只回答两件事：网关现在怎么样，要不要我动手。细节留给「待重载」页。 */
function summarize(state: GatewayState | null, reloadOutcome: ReloadOutcome | null): View {
  if (!state) return { tone: "idle", label: "连接中" };
  if (state.kind !== "ok") return { tone: "bad", label: BAD_LABEL[state.kind], action: "重连", detail: state.detail };
  const snapshot = state.snapshot;
  if (snapshot.db_error) return { tone: "warn", label: "库异常", detail: dbErrorText(snapshot) };
  if (snapshot.registry_loaded && !snapshot.in_sync) {
    const failure = activeReloadFailure(state, reloadOutcome);
    return failure
      ? { tone: "warn", label: "重载失败", action: "重载", detail: failure + "（网关仍在用旧快照）" }
      : { tone: "warn", label: "待重载", action: "重载", detail: "库里的登记变了，网关还在用旧快照" };
  }
  return { tone: "ok", label: "在线" };
}

export function GatewayStatusPanel({ account }: { account?: Account | null }) {
  const { state, reloading, reloadOutcome, reload, refresh } = useGatewayStatus();
  const writer = useWriteConfirm();
  const can = useCan();
  const canStatus = can("system.read");
  const canReload = can("reload.run");
  const view = summarize(state, reloadOutcome);
  const label = reloading ? "重载中…" : view.label;

  const openReload = () => {
    writer.open({
      kind: "reload",
      target: "gateway",
      params: {},
      title: "重载网关",
      description: "重新读取登记库并原子替换网关内存快照；失败时保留旧快照，成功或失败都会记一行重载审计。",
      confirmLabel: "确认重载",
      execute: async ({ token }) => {
        const result = await reload({ confirmToken: token });
        if (!result.ok) return { ok: false, failure: result.detail || "重载失败" };
        return {
          ok: true,
          message:
            "网关已重载" +
            (typeof result.loadedEndpointCount === "number" ? "，当前加载 " + result.loadedEndpointCount + " 个接入点" : ""),
          reload: { called: true, ok: true, endpoint_count: result.loadedEndpointCount },
        };
      },
    });
  };

  return (
    <>
      <div className="group-data-[collapsible=icon]:hidden">
      {canStatus ? (
        <div className="flex h-8 items-center gap-2 px-1" title={view.detail}>
          <span className={cn("size-2 shrink-0 rounded-full", DOT[view.tone])} />
          <b className={cn("min-w-0 truncate text-[length:var(--text-table)] leading-none", LABEL[view.tone])}>{label}</b>
          {view.action && (view.action === "重连" || canReload) ? (
            <Button
              size="sm"
              variant="ghost"
              disabled={reloading}
              onClick={view.action === "重载" ? openReload : () => void refresh()}
              className={cn(
                "ml-auto h-6 rounded-md px-1.5 text-[length:var(--text-caption)] font-medium",
                view.tone === "bad" ? BUTTON.bad : BUTTON.warn,
              )}
            >
              {view.action}
            </Button>
          ) : null}
        </div>
      ) : null}
      <div className={cn("flex h-7 items-center gap-1.5 px-1", canStatus && "border-t border-border/60")}>
        <UserRound className="size-3 shrink-0 text-faint" />
        <span
          className="min-w-0 flex-1 truncate text-[length:var(--text-table)] text-muted-foreground"
          title={
            account
              ? "当前账号：" + (account.display_name || account.login_name) +
                (account.display_name && account.display_name !== account.login_name ? "（" + account.login_name + "）" : "") +
                " · " + (account.kind === "external" ? "外部账号" : "内部账号")
              : "当前未登录"
          }
        >
          {account
            ? account.display_name && account.display_name !== account.login_name
              ? account.display_name + "（" + account.login_name + "）"
              : account.login_name
            : "未登录"}
        </span>
        <button
          type="button"
          title="退出登录"
          onClick={async () => {
            await logout();
            window.location.reload();
          }}
          className="ml-auto grid size-5.5 place-items-center rounded-md text-faint transition hover:bg-foreground/5 hover:text-foreground"
        >
          <LogOut className="size-3" />
        </button>
      </div>
      </div>
      <ActionConfirmDialog {...writer.dialogProps} />
    </>
  );
}

/** 侧栏折叠成图标时只放得下一个点：它必须反映真实状态，不能是个写死的绿点。 */
export function GatewayStatusDot() {
  const { state, reloading, reloadOutcome } = useGatewayStatus();
  const view = summarize(state, reloadOutcome);
  return (
    <span
      className={cn("size-2 rounded-full", DOT[view.tone])}
      title={reloading ? "重载中…" : view.label}
    />
  );
}
