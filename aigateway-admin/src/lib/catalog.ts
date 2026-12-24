/** 门户只读模型目录（M10.5）：接口字段与展示纯函数。 */

const BASE = (import.meta as unknown as { env?: Record<string, string | undefined> }).env?.VITE_ADMIN_API_BASE ?? "";

export type CatalogModel = {
  id: string;
  display_name: string;
  description: string;
  default_context_window: number | null;
  default_max_output_tokens: number | null;
  status: string;
  /** 现阶段未定义对外公开价格口径：接口恒为 null，不暴露成本价。 */
  public_price: null | Record<string, unknown>;
  metadata?: Record<string, unknown>;
};

export type CatalogPayload = {
  sampled_at: string;
  pricing_note?: string;
  models: CatalogModel[];
};

export async function fetchCatalogModels(): Promise<CatalogPayload> {
  let response: Response;
  try {
    response = await fetch(BASE + "/api/catalog/models", {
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
    const detail = body.detail ?? body.message ?? body.error;
    throw new Error(typeof detail === "string" && detail ? detail : "请求失败（HTTP " + response.status + "）");
  }
  const models = Array.isArray(body.models) ? body.models : [];
  return {
    sampled_at: typeof body.sampled_at === "string" ? body.sampled_at : "",
    pricing_note: typeof body.pricing_note === "string" ? body.pricing_note : undefined,
    models: models.filter(
      (item): item is CatalogModel =>
        !!item && typeof item === "object" && typeof (item as Record<string, unknown>).id === "string",
    ),
  };
}

export function catalogStatusText(status: string | null | undefined): string {
  if (status === "online") return "上线";
  if (status === "offline") return "下线";
  return status || "—";
}

export function catalogPriceText(price: unknown): string {
  if (price === null || price === undefined || price === "") return "暂未公开";
  if (typeof price === "number") return String(price);
  if (typeof price === "string") return price;
  return "暂未公开";
}

export function catalogTokenText(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  return Math.trunc(value).toLocaleString("en-US");
}
