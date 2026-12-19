import { useSyncExternalStore } from "react";
import { getGatewayRoutes, subscribeGatewayRoutes } from "@/lib/gateway-routes";

export function useGatewayRoutes() {
  return useSyncExternalStore(subscribeGatewayRoutes, getGatewayRoutes, getGatewayRoutes);
}
