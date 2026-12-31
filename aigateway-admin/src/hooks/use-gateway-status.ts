import { useSyncExternalStore } from "react";
import {
  getGatewaySnapshot,
  refreshGateway,
  reloadGatewayState,
  requestReloadWithConfirm,
  subscribeGateway,
} from "@/lib/gateway-store";
import { useCan } from "@/lib/permissions";

const noopSubscribe = () => () => {};

export function useGatewayStatus(enabled = true) {
  const can = useCan();
  // 没有 system.read 的绑定角色不能读 /api/gateway/status：跳过订阅与轮询，
  // 否则 403 会被误显示为“网关不可达”。账号信息与退出登录不依赖网关状态。
  const active = enabled && can("system.read");
  const snapshot = useSyncExternalStore(active ? subscribeGateway : noopSubscribe, getGatewaySnapshot, getGatewaySnapshot);
  return {
    state: snapshot.state,
    reloading: snapshot.reloading,
    reloadOutcome: snapshot.reloadOutcome,
    reload: reloadGatewayState,
    requestReload: requestReloadWithConfirm,
    refresh: refreshGateway,
  };
}
