/** 写操作统一确认层（#235）前端客户端：只读预览三项信息与确认令牌请求头。 */

export type ConfirmInfo = {
  what: string;
  model_groups: string;
  reload: string;
  confirmable: boolean;
  missing: string[];
};

export type ConfirmPreview = {
  confirm: ConfirmInfo;
  confirm_token: string | null;
};

export type ConfirmRequest = {
  kind: string;
  target: string;
  params?: Record<string, unknown>;
};

export type ConfirmReloadInfo = {
  called?: boolean;
  ok?: boolean | null;
  detail?: string | null;
  endpoint_count?: number;
};

export type ConfirmActionResult = {
  ok: boolean;
  /** 成功提示；缺省按「已落库」展示。 */
  message?: string;
  /** 失败原因（保持确认卡在复核阶段，便于修改后重试）。 */
  failure?: string;
  reload?: ConfirmReloadInfo | null;
  /** 成功但需提示的警告（如重载成功但日汇总重建失败），结果卡单独展示并允许重试。 */
  warning?: string;
  /** 结果卡重试按钮文案（缺省「重试重载」）。 */
  retryLabel?: string;
  data?: Record<string, unknown>;
};

const BASE = import.meta.env?.VITE_ADMIN_API_BASE ?? "";

/** 调服务端只读预览：返回统一三项与服务端签发的一次性确认令牌（不可确认时为 null）。 */
export async function previewConfirm(
  kind: string,
  target: string,
  params: Record<string, unknown> = {},
): Promise<ConfirmPreview> {
  let res: Response;
  try {
    res = await fetch(BASE + "/api/confirm/preview", {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ kind, target, params }),
    });
  } catch (e) {
    throw new Error("管理面不可达：" + (e instanceof Error ? e.message : "network"));
  }
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  if (!res.ok) {
    const detail = body.detail ?? body.message ?? body.error;
    throw new Error(typeof detail === "string" && detail ? detail : "确认预览失败（HTTP " + res.status + "）");
  }
  const confirm = body.confirm as ConfirmInfo | undefined;
  if (!confirm) throw new Error("确认预览响应缺少 confirm");
  return {
    confirm,
    confirm_token: typeof body.confirm_token === "string" ? body.confirm_token : null,
  };
}

/** 执行写接口时附带的确认令牌请求头。 */
export function confirmHeaders(confirmToken?: string | null): Record<string, string> {
  return confirmToken ? { "X-Confirm-Token": confirmToken } : {};
}
