import { useEffect, useSyncExternalStore } from "react";
import { fetchEndpoints, getEndpointCounts, subscribeEndpointCounts } from "@/lib/endpoints";

let bootstrapped = false;

/** 侧栏徽标读这里：初次订阅拉一次，之后由页面的 fetchEndpoints 顺带刷新，不额外轮询。 */
export function useEndpointCounts() {
  const counts = useSyncExternalStore(subscribeEndpointCounts, getEndpointCounts, getEndpointCounts);

  useEffect(() => {
    if (bootstrapped || counts.loaded) return;
    bootstrapped = true;
    void fetchEndpoints().catch(() => {
      bootstrapped = false;
    });
  }, [counts.loaded]);

  return counts;
}
