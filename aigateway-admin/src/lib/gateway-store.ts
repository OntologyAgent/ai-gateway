import { fetchSnapshot, reloadRegistry, type GatewayState } from "@/lib/gateway";
import { refreshGatewayRoutes } from "@/lib/gateway-routes";

type Snapshot = { state: GatewayState | null; reloading: boolean; reloadError: string | null };

let current: Snapshot = { state: null, reloading: false, reloadError: null };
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

export async function reloadGatewayState(): Promise<void> {
  set({ reloading: true, reloadError: null });
  const result = await reloadRegistry();
  if (!result.ok) set({ reloadError: result.detail });
  await refreshGateway();
  // 快照换了，选路表也跟着换了：一起刷新，界面上的「实际尝试顺序」才不会停在重载前
  await refreshGatewayRoutes();
  set({ reloading: false });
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
