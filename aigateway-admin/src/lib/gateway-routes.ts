import { fetchGatewayRoutes, type GatewayRoutesState } from "@/lib/gateway";

/** 网关已加载的选路表（M3.1）：上游页每个模型组表头下方的「实际尝试顺序」读这里。 */
type Snapshot = GatewayRoutesState | null;

let current: Snapshot = null;
const listeners = new Set<() => void>();
let timer: number | undefined;

const emit = () => listeners.forEach((listener) => listener());

export async function refreshGatewayRoutes(): Promise<void> {
  try {
    current = await fetchGatewayRoutes();
  } catch {
    // fetchGatewayRoutes 已把各类错误映射成状态，这里只兜网络异常
  }
  emit();
}

function ensurePolling() {
  if (timer !== undefined) return;
  void refreshGatewayRoutes();
  timer = window.setInterval(() => void refreshGatewayRoutes(), 15000);
}

export function subscribeGatewayRoutes(listener: () => void): () => void {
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

export const getGatewayRoutes = (): Snapshot => current;
