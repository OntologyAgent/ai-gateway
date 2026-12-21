import {
  describeFetchError,
  describeHttpError,
  getPlaygroundProtocol,
  parseModelsResponse,
  type BuiltRequest,
  type PlaygroundModel,
  type PlaygroundProtocolId,
  type PlaygroundRequestInput,
} from "./playgroundProtocols";
import type { PlaygroundCostEstimate, PlaygroundRejectedRecord } from "./playgroundTrace";

export type { PlaygroundCostEstimate, PlaygroundRejectedRecord } from "./playgroundTrace";

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

/** 直连网关拉当前密钥可见的模型。浏览器直连，不经管理面。 */
export async function fetchPlaygroundModels(
  gatewayUrl: string,
  apiKey: string,
  protocolId: PlaygroundProtocolId,
): Promise<PlaygroundModel[]> {
  const url = gatewayUrl.trim().replace(/\/+$/, "") + "/v1/models";
  const headers: Record<string, string> = {
    accept: "application/json",
    "anthropic-version": "2023-06-01",
  };
  if (protocolId === "anthropic_messages") headers["x-api-key"] = apiKey;
  else headers.authorization = "Bearer " + apiKey;
  let response: Response;
  try {
    response = await fetch(url, { method: "GET", headers });
  } catch (err) {
    throw new Error(describeFetchError(err, gatewayUrl));
  }
  if (!response.ok) {
    const bodyText = await response.text().catch(() => "");
    throw new Error(describeHttpError(response.status, bodyText));
  }
  const payload: unknown = await response.json().catch(() => null);
  return parseModelsResponse(payload);
}

/** 发一次模型请求。网络层错误统一转成可读文案；返回响应头里的 request_id 给追踪卡。 */
export async function executePlaygroundRequest(
  protocolId: PlaygroundProtocolId,
  input: PlaygroundRequestInput,
  signal: AbortSignal,
): Promise<{ response: Response; requestId: string | null; built: BuiltRequest }> {
  const built = getPlaygroundProtocol(protocolId).buildRequest(input);
  let response: Response;
  try {
    response = await fetch(built.url, {
      method: "POST",
      headers: built.headers,
      body: JSON.stringify(built.body),
      signal,
    });
  } catch (err) {
    throw new Error(describeFetchError(err, input.gatewayUrl));
  }
  return { response, requestId: response.headers.get("x-request-id"), built };
}

export type PlaygroundUsageEvent = Record<string, unknown>;

/** 管理面只读接口：按 request_id 查用量事件、被拒记录与费用估算。异步落库，查不到时为 null。 */
export async function fetchUsageEventByRequest(
  requestId: string,
): Promise<{
  sampled_at: string;
  event: PlaygroundUsageEvent | null;
  rejected: PlaygroundRejectedRecord | null;
  estimated_cost: PlaygroundCostEstimate | null;
}> {
  let response: Response;
  try {
    response = await fetch(BASE + "/api/usage/events/by-request/" + encodeURIComponent(requestId), {
      headers: { Accept: "application/json" },
      credentials: "same-origin",
    });
  } catch (err) {
    throw new Error("管理面不可达：" + (err instanceof Error ? err.message : "network"));
  }
  if (response.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok) {
    const server = typeof body.detail === "string" && body.detail ? body.detail : typeof body.error === "string" ? body.error : null;
    throw new Error(server ?? "HTTP " + response.status);
  }
  const rejectedRaw = body.rejected && typeof body.rejected === "object" ? (body.rejected as Record<string, unknown>) : null;
  const costRaw = body.estimated_cost && typeof body.estimated_cost === "object" ? (body.estimated_cost as Record<string, unknown>) : null;
  return {
    sampled_at: typeof body.sampled_at === "string" ? body.sampled_at : "",
    event: body.event && typeof body.event === "object" ? (body.event as PlaygroundUsageEvent) : null,
    rejected:
      rejectedRaw && typeof rejectedRaw.reason === "string"
        ? {
            ts: typeof rejectedRaw.ts === "string" ? rejectedRaw.ts : "",
            request_id: typeof rejectedRaw.request_id === "string" ? rejectedRaw.request_id : requestId,
            path: typeof rejectedRaw.path === "string" ? rejectedRaw.path : "",
            status_code: typeof rejectedRaw.status_code === "number" ? rejectedRaw.status_code : 0,
            reason: rejectedRaw.reason,
            key_prefix: typeof rejectedRaw.key_prefix === "string" ? rejectedRaw.key_prefix : null,
            detail: typeof rejectedRaw.detail === "string" ? rejectedRaw.detail : null,
          }
        : null,
    estimated_cost:
      costRaw &&
      typeof costRaw.estimated_cost_micros === "number" &&
      typeof costRaw.currency === "string"
        ? { estimated_cost_micros: costRaw.estimated_cost_micros, currency: costRaw.currency }
        : null,
  };
}

export type PlaygroundModelCapability = {
  model_name: string;
  native_formats: string[];
  effort_levels: string[] | null;
  effort_default: string | null;
  context_window: number | null;
  max_output_tokens: number | null;
};

/** 管理面轻量只读接口：按模型组聚合的协议与思考档位元数据（只需 key.read）。 */
export async function fetchPlaygroundModelCapabilities(): Promise<PlaygroundModelCapability[]> {
  let response: Response;
  try {
    response = await fetch(BASE + "/api/playground/models", {
      headers: { Accept: "application/json" },
      credentials: "same-origin",
    });
  } catch (err) {
    throw new Error("管理面不可达：" + (err instanceof Error ? err.message : "network"));
  }
  if (response.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok) {
    const server = typeof body.detail === "string" && body.detail ? body.detail : typeof body.error === "string" ? body.error : null;
    throw new Error(server ?? "HTTP " + response.status);
  }
  const models = Array.isArray(body.models) ? body.models : [];
  return models.filter(
    (item): item is PlaygroundModelCapability =>
      !!item &&
      typeof item === "object" &&
      typeof (item as Record<string, unknown>).model_name === "string",
  );
}


/** 浏览器内计算密钥的 SHA-256（小写十六进制），与网关 key_hash 口径一致；明文不出页面。 */
export async function hashPlaygroundKey(apiKey: string): Promise<string | null> {
  if (!apiKey) return null;
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) return null;
  try {
    const digest = await subtle.digest("SHA-256", new TextEncoder().encode(apiKey));
    return Array.from(new Uint8Array(digest))
      .map((byte) => byte.toString(16).padStart(2, "0"))
      .join("");
  } catch {
    return null;
  }
}

export type PlaygroundPreflightQuota = {
  scope_kind: string;
  scope_id: string;
  period: string;
  max_requests: number | null;
  max_tokens: number | null;
  max_amount_micros: number | null;
  remaining: Record<string, number | null>;
  over_by: Record<string, number>;
  used_percent: number | null;
};

export type PlaygroundPreflight = {
  sampled_at: string;
  model: string;
  entry_format: string;
  key: { matched: boolean; id: string | null };
  route: Record<string, unknown> | null;
  route_error: string | null;
  quotas: PlaygroundPreflightQuota[];
};

/** 管理面发送前预检：路由预览 + 该密钥相关配额余量。密钥只传 SHA-256 哈希。 */
export async function fetchPlaygroundPreflight(input: {
  model: string;
  entry_format: PlaygroundProtocolId;
  key_hash?: string;
}): Promise<PlaygroundPreflight> {
  let response: Response;
  try {
    response = await fetch(BASE + "/api/playground/preflight", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(input),
    });
  } catch (err) {
    throw new Error("管理面不可达：" + (err instanceof Error ? err.message : "network"));
  }
  if (response.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok) {
    const server = typeof body.detail === "string" && body.detail ? body.detail : typeof body.error === "string" ? body.error : null;
    throw new Error(server ?? "HTTP " + response.status);
  }
  const key = body.key && typeof body.key === "object" ? (body.key as Record<string, unknown>) : {};
  return {
    sampled_at: typeof body.sampled_at === "string" ? body.sampled_at : "",
    model: typeof body.model === "string" ? body.model : input.model,
    entry_format: typeof body.entry_format === "string" ? body.entry_format : input.entry_format,
    key: {
      matched: key.matched === true,
      id: typeof key.id === "string" ? key.id : null,
    },
    route: body.route && typeof body.route === "object" ? (body.route as Record<string, unknown>) : null,
    route_error: typeof body.route_error === "string" ? body.route_error : null,
    quotas: Array.isArray(body.quotas) ? (body.quotas as PlaygroundPreflightQuota[]) : [],
  };
}
