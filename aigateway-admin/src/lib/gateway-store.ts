import { fetchSnapshot, reloadRegistry, type GatewayState, type ReloadRegistryResult } from "@/lib/gateway";
import { previewConfirm } from "@/lib/confirm";
import { outcomeFromReload, type ReloadOutcome } from "@/lib/pendingNotice";
import { refreshGatewayRoutes } from "@/lib/gateway-routes";

type Snapshot = { state: GatewayState | null; reloading: boolean; reloadOutcome: ReloadOutcome | null };

let current: Snapshot = { state: null, reloading: false, reloadOutcome: null };
const listeners = new Set<() => void>();
let timer: number | undefined;

const emit = () => listeners.forEach((l) => l());
const set = (patch: Partial<Snapshot>) => {
  current = { ...current, ...patch };
  emit();
};

export async function refreshGateway(): Promise<void> {
  try {
    const state = await fetchSnapshot();
    set({ state });
  } catch {
    // fetchSnapshot 已把各类错误映射成 state，这里只兜网络异常
  }
}

export async function reloadGatewayState(
  options: { confirmEmptyEndpoints?: boolean; confirmToken?: string } = {},
): Promise<ReloadRegistryResult> {
  set({ reloading: true, reloadOutcome: null });
  const result = await reloadRegistry(options);
  await refreshGateway();
  // 失败提示绑定「重载返回后第一次刷新到的库侧指纹」；成功提示绑定重载返回的加载时间。
  set({ reloadOutcome: outcomeFromReload(result, current.state) });
  // 快照换了，选路表也跟着换了：一起刷新，界面上的「实际尝试顺序」才不会停在重载前
  await refreshGatewayRoutes();
  set({ reloading: false });
  return result;
}

/** 重载链路入口：先走共享只读预览拿一次性确认令牌，再带令牌调重载接口。 */
export async function requestReloadWithConfirm(confirmEmptyEndpoints = false): Promise<ReloadRegistryResult> {
  const params = confirmEmptyEndpoints ? { confirm_empty_endpoints: true } : {};
  const preview = await previewConfirm("reload", "gateway", params);
  if (!preview.confirm.confirmable || !preview.confirm_token) {
    return { ok: false, detail: preview.confirm.missing.join("；") || "确认信息不完整，不能重载" };
  }
  return reloadGatewayState({ confirmEmptyEndpoints, confirmToken: preview.confirm_token });
}

function ensurePolling() {
  if (timer !== undefined) return;
  void refreshGateway();
  timer = window.setInterval(() => void refreshGateway(), 15000);
}

export function subscribeGateway(listener: () => void): () => void {
  ensurePolling();
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0 && timer !== undefined) {
      window.clearInterval(timer);
      timer = undefined;
    }
  };
}

export const getGatewaySnapshot = () => current;
