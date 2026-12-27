/** 管理面网关代理错误的统一分类与文案，纯函数便于单测。 */

export type GatewayProxyErrorKind = "unauthorized" | "gateway_auth_failed" | "disabled" | "unreachable";

export type GatewayProxyError = { kind: GatewayProxyErrorKind; detail: string };

export const SESSION_EXPIRED_TEXT = "会话已失效，请重新登录";
export const GATEWAY_AUTH_FAILED_TEXT = "网关管理令牌错误：网关拒绝了管理面配置的令牌";
const DEFAULT_DISABLED_TEXT = "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 未配置）";

const GATEWAY_ERROR_TEXT: Record<string, string> = {
  gateway_auth_failed: GATEWAY_AUTH_FAILED_TEXT,
  admin_surface_disabled: "网关管理接口未开启",
  admin_token_not_configured: "管理面未配置网关令牌",
  gateway_unreachable: "网关不可达",
  registry_not_configured: "网关未配置登记库",
};

function bodyObject(body: unknown): Record<string, unknown> {
  return typeof body === "object" && body !== null ? (body as Record<string, unknown>) : {};
}

export function gatewayProxyError(status: number, body: unknown, disabledDetail = DEFAULT_DISABLED_TEXT): GatewayProxyError | null {
  if (status >= 200 && status < 300) return null;
  const data = bodyObject(body);
  const code = typeof data.error === "string" ? data.error : "";
  const detail = typeof data.detail === "string" ? data.detail : "";

  if (status === 401) return { kind: "unauthorized", detail: SESSION_EXPIRED_TEXT };
  if (status === 503) {
    if (code === "gateway_auth_failed") return { kind: "gateway_auth_failed", detail: GATEWAY_AUTH_FAILED_TEXT };
    if (code === "admin_token_not_configured") return { kind: "disabled", detail: "管理面未配置网关令牌" };
  }
  if (status === 404) {
    if (code === "registry_not_configured") return { kind: "disabled", detail: "网关未配置登记库" };
    return { kind: "disabled", detail: disabledDetail };
  }
  if (status === 502) {
    if (code === "gateway_invalid_json") {
      const upstream = typeof data.status === "number" ? data.status : status;
      return { kind: "unreachable", detail: `网关返回格式不对（HTTP ${upstream}）` };
    }
    return { kind: "unreachable", detail: `网关不可达（${detail || "connect failed"}）` };
  }
  return { kind: "unreachable", detail: `HTTP ${status}` };
}

export function gatewayReloadErrorText(status: number, body: unknown): string {
  const data = bodyObject(body);
  const reasonText = typeof data.reason_text === "string" ? data.reason_text : "";
  const reason = typeof data.reason === "string" ? data.reason : "";
  const code = typeof data.error === "string" ? data.error : "";
  const detail = typeof data.detail === "string" ? data.detail : "";

  const translateCode = (value: string): string => {
    if (value in GATEWAY_ERROR_TEXT) return GATEWAY_ERROR_TEXT[value];
    if (value.startsWith("gateway_unreachable:")) {
      const name = value.slice("gateway_unreachable:".length).trim();
      return name ? `网关不可达（${name}）` : "网关不可达";
    }
    return value;
  };

  if (reasonText) return reasonText;
  if (reason) return reason;
  if (code) {
    if (code === "gateway_unreachable") return detail ? `网关不可达（${detail}）` : "网关不可达";
    return translateCode(code);
  }
  if (detail) return translateCode(detail);
  return `HTTP ${status}`;
}
