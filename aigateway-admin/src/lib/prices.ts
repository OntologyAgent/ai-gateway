/** 模型价格表（M5.4）：GET /api/prices 只读管理库 ADMIN_DB v5；写入走变更文档的 price.publish（管理面校验落库）。 */

import { formatMicrosAmount } from "@/lib/money";
import { utcStamp } from "@/lib/time";

export type PriceRow = {
  id: string;
  version: number;
  provider_id: string;
  provider_name?: string | null;
  model: string;
  native_format: string;
  currency: string;
  input_price_micros: number;
  output_price_micros: number;
  cache_read_price_micros: number;
  cache_write_price_micros?: number | null;
  effective_from: string;
  effective_to?: string | null;
  state: string;
  note?: string | null;
  created_at?: string;
  change_id?: string | null;
};

export type PricesPayload = { sampled_at: string; prices: PriceRow[] };

export const PRICE_STATE_LABEL: Record<string, string> = {
  active: "生效中",
  scheduled: "待生效",
  expired: "已过期",
};

export const PRICE_NATIVE_LABEL: Record<string, string> = {
  "": "不限协议",
  anthropic_messages: "Anthropic Messages",
  openai_chat: "OpenAI Chat",
  openai_responses: "OpenAI Responses",
};

export function nativeFormatLabel(value: string | null | undefined): string {
  return PRICE_NATIVE_LABEL[value ?? ""] ?? value ?? "";
}

export function providerLabel(providerId: string | null | undefined, providerName?: string | null): string {
  if (!providerId) return "通用";
  return providerName || providerId;
}

/** 微单位（1e-6 原币）/ 百万 token → 人读数字（最多 6 位小数）。 */
export function priceAmount(micros: number | null | undefined): string {
  if (micros === null || micros === undefined) return "—";
  return (micros / 1_000_000).toLocaleString("en-US", { maximumFractionDigits: 6 });
}

export function formatPrice(micros: number | null | undefined, currency: string | null | undefined): string {
  if (micros === null || micros === undefined) return "—";
  return formatMicrosAmount(micros, currency) + "/1M";
}

export function formatPeriod(from: string | null | undefined, to: string | null | undefined): string {
  const start = from ? utcStamp(from) : "—";
  const end = to ? utcStamp(to) : "长期";
  return start + " ~ " + end;
}

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

export async function fetchPrices(): Promise<PricesPayload> {
  const res = await fetch(BASE + "/api/prices", { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string };
    throw new Error(body.detail || body.error || `HTTP ${res.status}`);
  }
  return (await res.json()) as PricesPayload;
}

export type ModelAliasRow = {
  alias: string;
  actual_model: string;
  price_model: string;
  enabled: boolean;
  note?: string | null;
  created_at?: string;
  updated_at?: string;
  change_id?: string | null;
};

export type ModelAliasesPayload = { sampled_at: string; aliases: ModelAliasRow[] };

export type EndpointBindingEndpoint = {
  id: string;
  provider_id: string;
  provider_name?: string | null;
  model_name: string;
  native_format: string;
  upstream_model: string;
  enabled: boolean;
};

export type EndpointBindingPrice = {
  id: string;
  latest_version: number;
  model: string;
  provider_id: string;
  native_format: string;
  currency: string;
};

export type EndpointBindingRow = {
  endpoint_id: string;
  price_id: string;
  note?: string | null;
  created_at?: string;
  updated_at?: string;
  change_id?: string | null;
  endpoint: EndpointBindingEndpoint | null;
  stale: boolean;
  price: EndpointBindingPrice | null;
};

export type EndpointBindingsPayload = {
  sampled_at: string;
  registry_available: boolean;
  bindings: EndpointBindingRow[];
};

async function call<T>(path: string): Promise<T> {
  const res = await fetch(BASE + path, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string };
    throw new Error(body.detail || body.error || `HTTP ${res.status}`);
  }
  return (await res.json()) as T;
}

export function fetchModelAliases(): Promise<ModelAliasesPayload> {
  return call<ModelAliasesPayload>("/api/pricing/aliases");
}

export function fetchEndpointPriceBindings(): Promise<EndpointBindingsPayload> {
  return call<EndpointBindingsPayload>("/api/pricing/endpoint-bindings");
}
