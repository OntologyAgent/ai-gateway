import { useSyncExternalStore } from "react";
import { getGatewaySnapshot, refreshGateway, reloadGatewayState, subscribeGateway } from "@/lib/gateway-store";

export function useGatewayStatus() {
  const snapshot = useSyncExternalStore(subscribeGateway, getGatewaySnapshot, getGatewaySnapshot);
  return {
    state: snapshot.state,
    reloading: snapshot.reloading,
    reloadError: snapshot.reloadError,
    reload: reloadGatewayState,
    refresh: refreshGateway,
  };
}
