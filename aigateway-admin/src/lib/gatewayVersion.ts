/** M0.1：网关版本卡提示、错误映射与轮询的纯函数，便于单测。 */

import { gatewayProxyError, type GatewayProxyError } from "./gatewayErrors.ts";

export const VERSION_REFRESH_MS = 30_000;

export function startVersionPolling(
  load: () => void,
  schedule: (fn: () => void, ms: number) => number = (fn, ms) => window.setInterval(fn, ms),
  cancel: (id: number) => void = (id) => window.clearInterval(id),
): () => void {
  const timer = schedule(load, VERSION_REFRESH_MS);
  return () => cancel(timer);
}

export function commitNote(commit: string): { warn: boolean; hint?: string } {
  if (commit === "unknown") return { warn: true, hint: "构建时没有拿到提交号：容器构建要传 GATEWAY_BUILD_COMMIT。" };
  if (commit.endsWith("-dirty")) return { warn: true, hint: "带未提交的改动构建，这个提交号不完全代表跑着的代码。" };
  return { warn: false };
}

export type GatewayVersionError = GatewayProxyError;

export function gatewayVersionError(status: number, body: unknown): GatewayVersionError | null {
  return gatewayProxyError(status, body);
}
