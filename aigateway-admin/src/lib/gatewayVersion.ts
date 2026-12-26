/** M0.1：网关版本卡提示、错误映射与轮询的纯函数，便于单测。 */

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

export type GatewayVersionError =
  | { kind: "unauthorized"; detail: string }
  | { kind: "disabled"; detail: string }
  | { kind: "unreachable"; detail: string };

export function gatewayVersionError(status: number, body: unknown): GatewayVersionError | null {
  if (status >= 200 && status < 300) return null;
  const detail =
    typeof body === "object" && body !== null && "detail" in body && typeof body.detail === "string"
      ? body.detail
      : "connect failed";
  if (status === 401) return { kind: "unauthorized", detail: "会话已失效，请重新登录" };
  if (status === 404) return { kind: "disabled", detail: "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 未配置）" };
  if (status === 503) return { kind: "disabled", detail: "管理面未配置网关令牌" };
  if (status === 502) return { kind: "unreachable", detail: `网关不可达（${detail}）` };
  return { kind: "unreachable", detail: `HTTP ${status}` };
}
