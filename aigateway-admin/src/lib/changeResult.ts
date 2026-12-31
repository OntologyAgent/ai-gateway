/** 确认结果卡的重载展示状态（纯函数）：apply 返回与重试返回统一归约，不依赖 React 与浏览器。 */

export type ReloadDisplay =
  | { status: "none" }
  | { status: "ok"; endpointCount: number | null }
  | { status: "failed"; detail: string };

type ApplyReloadLike = {
  called?: boolean;
  ok?: boolean | null;
  detail?: string | null;
  endpoint_count?: number;
} | null | undefined;

/** 重试调用 reloadGatewayState() 的返回形状（成功带加载接入点数，失败带原因）。 */
export type ReloadRetryResult =
  | { ok: true; loadedEndpointCount?: number }
  | { ok: false; detail?: string | null };

/** 首次 apply 返回的重载结果 → 卡片重载展示状态。不需要重载时不给重试入口。 */
export function reloadDisplayFromApply(reload: ApplyReloadLike): ReloadDisplay {
  if (!reload || reload.called !== true) return { status: "none" };
  if (reload.ok === true) {
    return { status: "ok", endpointCount: typeof reload.endpoint_count === "number" ? reload.endpoint_count : null };
  }
  return { status: "failed", detail: reload.detail || "重载失败" };
}

/** 重试重载的返回 → 回写卡片重载展示状态；失败但本次没给原因时保留原因。 */
export function reloadDisplayAfterRetry(current: ReloadDisplay, retry: ReloadRetryResult): ReloadDisplay {
  if (retry.ok) {
    return {
      status: "ok",
      endpointCount: typeof retry.loadedEndpointCount === "number" ? retry.loadedEndpointCount : null,
    };
  }
  const detail = typeof retry.detail === "string" ? retry.detail : "";
  if (detail.trim()) return { status: "failed", detail };
  return current.status === "failed" ? current : { status: "failed", detail: "重载失败" };
}

/** 结果卡上的重载说明文案；不需要重载时返回 null（不显示这一行）。 */
export function reloadDisplayText(display: ReloadDisplay): string | null {
  if (display.status === "ok") {
    return typeof display.endpointCount === "number" ? `网关已重载，当前加载 ${display.endpointCount} 个接入点。` : "网关已重载。";
  }
  if (display.status === "failed") {
    return `已落库、未重载：${display.detail}。网关仍在用旧快照。`;
  }
  return null;
}
